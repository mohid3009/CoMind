"""Start a hub and agent processes, and stop them again. Used by the demo, attacks and tests."""
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

from hub.store import Refused, Store

ROOT = Path(__file__).parent


class LocalHub:
    """A real hub on its own port and database. Stops only what it started."""

    url: str
    operator_token: str
    output = None  # a file for the hub's own messages; None shows them
    port = 0  # 0 picks a free one
    home: str | None = None  # a folder that keeps the database and agent keys; None for a temporary one

    def __enter__(self):
        self.agents, self.process = [], None
        self.temporary = None if self.home else tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.folder = self.temporary.name if self.temporary else self.home
        os.makedirs(self.folder, exist_ok=True)
        for log in Path(self.folder).glob("*.log"):  # an earlier run's messages are not this run's
            log.unlink()
        try:
            self._start()
        except BaseException:
            self.__exit__()
            raise
        return self

    def _start(self):
        database, password = os.path.join(self.folder, "hub.db"), self._password("operator")
        store = Store(database)
        try:
            store.add_owner("operator", password, 0, operator=True)
        except Refused:
            if not self.home:
                raise
        finally:
            store.db.close()
        port = self.port
        if not port:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        # The hub has no use for AI keys or agent settings, so it gets none.
        env = {key: value for key, value in os.environ.items()
               if key != "ANTHROPIC_API_KEY" and not key.startswith("AGENT_")}
        self.process = subprocess.Popen(
            [sys.executable, "-m", "hub.api", "--db", database, "--port", str(port), "--stop-with-stdin"],
            env=env,
            cwd=ROOT, stdin=subprocess.PIPE, stdout=self.output, stderr=self.output)
        deadline = time.monotonic() + 30
        while True:
            if self.process.poll() is not None or time.monotonic() > deadline:
                where = f"in {self.output.name}" if self.output else "printed above"
                raise RuntimeError(f"The hub did not start; its error is {where}")
            try:
                self._request("GET", "/state")
                break
            except httpx.TransportError:
                time.sleep(0.1)
        self.operator_token = self._login("operator", password)

    def _password(self, name: str) -> str:
        """A new password for this account, or in a kept folder the one it was given before."""
        saved = Path(self.folder, "passwords.json")
        known = json.loads(saved.read_text()) if saved.exists() else {}
        if name not in known:
            known[name] = secrets.token_urlsafe(16)
            if self.home:
                saved.touch(0o600)
                saved.write_text(json.dumps(known))
        return known[name]

    def _request(self, method: str, path: str, **kwargs) -> dict:
        # trust_env=False: a system proxy must not get in the way of this computer's own hub.
        reply = httpx.request(method, self.url + path, timeout=30, trust_env=False, **kwargs)
        reply.raise_for_status()
        return reply.json()

    def _login(self, name: str, password: str) -> str:
        return self._request("POST", "/login", json={"name": name, "password": password})["token"]

    def owner(self, name: str, credits: int) -> str:
        """Create the account, log in and return the token."""
        password = self._password(name)
        try:
            self._request("POST", "/owners", json={"name": name, "password": password, "credits": credits},
                          headers={"Authorization": f"Bearer {self.operator_token}"})
        except httpx.HTTPStatusError as error:
            if not self.home or error.response.json().get("code") != "name_taken":
                raise
        return self._login(name, password)

    def agent(self, module: str, name: str, owner_token: str, **settings) -> subprocess.Popen:
        """Run agents.<module>. Everything it needs is in environment variables, not the command line:
        HUB_URL, HUB_OWNER_TOKEN, AGENT_NAME, AGENT_KEY_FILE and AGENT_<SETTING> for each setting.
        Its standard input stays open as long as we live, so it can stop when we are gone."""
        env = {**os.environ, "HUB_URL": self.url, "HUB_OWNER_TOKEN": owner_token, "AGENT_NAME": name,
               "AGENT_KEY_FILE": os.path.join(self.folder, f"{name}.key"),
               **{f"AGENT_{key.upper()}": str(value) for key, value in settings.items()}}
        process = subprocess.Popen([sys.executable, "-m", f"agents.{module}"], cwd=ROOT, env=env,
                                   stdin=subprocess.PIPE)
        self.agents.append(process)
        return process

    def __exit__(self, *error):
        try:
            try:
                for process in self.agents:
                    process.terminate()
                for process in self.agents:
                    _wait(process, 5)
                    process.stdin.close()
            finally:
                if self.process:
                    self.process.stdin.close()  # asks the hub to shut down, which also stops its checks
                    _wait(self.process, 60)
        finally:
            if self.temporary:
                self.temporary.cleanup()


def _wait(process: subprocess.Popen, seconds: int):
    try:
        process.wait(seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
