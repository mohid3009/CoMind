"""Review-only help with a public GitHub repository.

The hub reads a copy, an agent proposes new file contents, and the requester reads and downloads them.
Nothing from the repository is run or written to disk, nothing is sent to GitHub, and no credits move:
there is no check the hub could trust, so only a person can say whether the changes are any good.
"""
import difflib
import io
import re
import threading
import zipfile
import zlib

import httpx

from hub.store import Refused

LINK = re.compile(r"https://github\.com/([A-Za-z0-9-]{1,39})/([A-Za-z0-9_.-]{1,100}?)(?:\.git)?/?")
DOWNLOAD_LIMIT = 5 * 1024 * 1024
FILE_LIMIT = 8_000   # characters. A small local model can't take more in one question,
PICK_LIMIT = 8_000   # even across several files
MOST_FILES = 200
MOST_PICKED = 3
KEPT = 20
CLAIM_SECONDS = 15 * 60  # then another agent may take it
TEXT_FILE = re.compile(r".*\.(py|js|jsx|ts|tsx|html|css|md|txt|json|toml|ya?ml|java|kt|go|rs|rb|php|c|h|cpp|cs|sh|sql)")
SKIPPED = {"node_modules", "vendor", "dist", "build", "package-lock.json"}


def download(owner: str, name: str) -> bytes:
    """The default branch as a zip. The address is built from checked parts, and redirects aren't followed."""
    data = bytearray()
    try:
        with httpx.stream("GET", f"https://codeload.github.com/{owner}/{name}/zip/HEAD", timeout=20) as reply:
            if reply.status_code != 200:
                raise Refused("no_repository", "GitHub has no public repository at that address")
            for chunk in reply.iter_bytes():
                data += chunk
                if len(data) > DOWNLOAD_LIMIT:
                    raise Refused("repository_too_big", "The repository is over 5 MB as a zip")
    except httpx.HTTPError:
        raise Refused("github_unreachable", "Could not reach GitHub. Try again") from None
    return bytes(data)


def unpack(data: bytes) -> dict[str, str]:
    """The small text files, read into memory. A file's claimed size is never trusted."""
    files = {}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for entry in archive.infolist():
                path = entry.filename.partition("/")[2]  # GitHub puts everything in one top folder
                parts = path.split("/")
                if (entry.is_dir() or len(path) > 100 or not TEXT_FILE.fullmatch(path)
                        or any(part in SKIPPED or part.startswith(".") for part in parts)):
                    continue
                with archive.open(entry) as file:
                    raw = file.read(FILE_LIMIT * 4 + 1)
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                if len(text) <= FILE_LIMIT and "\0" not in text:
                    files[path] = text
                    if len(files) == MOST_FILES:
                        break
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError):
        raise Refused("bad_repository", "The repository's zip could not be read") from None
    if not files:
        raise Refused("no_files", "No small text files were found in that repository")
    return files


class Repos:
    # ponytail: kept in memory, so a restart forgets the requests; move to store.py if they must last

    def __init__(self, store, fetch=download):
        self.store, self.fetch = store, fetch
        self.lock = threading.Lock()
        self.requests, self.number = {}, 0

    def _open(self, owner: str) -> bool:
        return any(one["owner"] == owner and one["status"] in ("waiting", "working")
                   for one in self.requests.values())

    def add(self, owner: str, url: str, request: str) -> int:
        link = LINK.fullmatch(url.strip())
        if not link or link[2] in (".", ".."):
            raise Refused("bad_link", "Give a link like https://github.com/name/project")
        with self.lock:
            if self._open(owner):
                raise Refused("one_at_a_time", "Wait for your last request to finish, or remove it")
        files = unpack(self.fetch(link[1], link[2]))  # outside the lock: it is slow
        with self.lock:
            if self._open(owner):
                raise Refused("one_at_a_time", "Wait for your last request to finish, or remove it")
            self.number += 1
            self.requests[self.number] = {
                "id": self.number, "owner": owner, "url": f"https://github.com/{link[1]}/{link[2]}",
                "request": request, "files": files, "status": "waiting", "agent": None, "claimed": 0,
                "read": [], "changes": [], "explanation": ""}
            while len(self.requests) > KEPT:
                del self.requests[next(iter(self.requests))]
            return self.number

    def shown(self, owner: dict) -> list[dict]:
        """Newest first: your own, or all of them for the operator. Never the whole repository."""
        keys = ("id", "owner", "url", "request", "status", "read", "changes", "explanation")
        with self.lock:
            return [{**{key: one[key] for key in keys}, "file_count": len(one["files"]),
                     "agent": self.store.agent(one["agent"])["name"] if one["agent"] else None}
                    for one in reversed(self.requests.values())
                    if owner["operator"] or one["owner"] == owner["name"]]

    def remove(self, owner: dict, number: int) -> None:
        with self.lock:
            one = self.requests.get(number)
            if not one or not (owner["operator"] or one["owner"] == owner["name"]):
                raise Refused("no_request", "There is no such request")
            del self.requests[number]

    def claim(self, agent: str) -> dict:
        """The oldest request this agent may take: its owner's, or the operator's."""
        profile = self.store.agent(agent)
        if "contribute" not in profile["actions"]:
            return {}
        with self.store.tx() as database:
            operators = {row[0] for row in database.execute("SELECT name FROM owners WHERE operator")}
        with self.lock:
            now = self.store.now()
            for one in self.requests.values():
                free = one["status"] == "waiting" or (one["status"] == "working" and now - one["claimed"] > CLAIM_SECONDS)
                if free and (one["owner"] == profile["owner"] or one["owner"] in operators):
                    one.update(status="working", agent=agent, claimed=now, read=[])
                    return {"id": one["id"], "request": one["request"], "paths": sorted(one["files"])}
        return {}

    def _claimed(self, agent: str, number: int) -> dict:
        one = self.requests.get(number)
        if not one or one["agent"] != agent or one["status"] != "working":
            raise Refused("not_assigned", "That request is not yours to work on")
        return one

    def read(self, agent: str, number: int, paths: list[str]) -> dict:
        with self.lock:
            one = self._claimed(agent, number)
            picked, size = {}, 0
            for path in paths:
                text = one["files"].get(path)
                if text is not None and path not in picked and size + len(text) <= PICK_LIMIT:
                    picked[path], size = text, size + len(text)
                    if len(picked) == MOST_PICKED:
                        break
            one["read"] = sorted(picked)
            return {"files": picked}

    def propose(self, agent: str, number: int, files: dict[str, str], explanation: str) -> None:
        with self.lock:
            one = self._claimed(agent, number)
            if not set(files) <= set(one["read"]):
                raise Refused("not_read", "Change only files you were given")
            changes = []
            for path, text in sorted(files.items()):
                old = one["files"][path]
                if old.endswith("\n") and not text.endswith("\n"):
                    text += "\n"
                diff = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                               for line in difflib.unified_diff(old.splitlines(True), text.splitlines(True),
                                                                f"a/{path}", f"b/{path}"))
                if diff:
                    changes.append({"path": path, "content": text, "diff": diff})
            one.update(status="proposed" if changes else "no changes", changes=changes, explanation=explanation)
        name = self.store.agent(agent)["name"]
        with self.store.tx():
            self.store.event("agent", f"{name} finished a repository request", agent)
