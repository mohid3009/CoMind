"""Run a submission in a locked-down Docker container and compare its outputs out here.

The container gets the files and the inputs, never the expected answers.
"""
import json
import secrets
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

DOCKER = "docker"
IMAGE = "python:3.12-slim"
START_SECONDS = 30  # for Docker to get the runner going
SECONDS = 10  # for the submission, counted from then
OUTPUT_LIMIT = 64 * 1024
RUNNER = (Path(__file__).parent / "runner.py").read_text(encoding="utf-8")
PREFIX = secrets.token_hex(4)  # other hubs on this computer also have a job 1
_running: set[tuple[int, threading.Event]] = set()  # (job, set this to stop that check)


class CheckerUnavailable(Exception):
    """Docker itself failed, so the submission was not judged."""


@dataclass
class CheckResult:
    passed: int
    total: int
    reason: str  # shown to everyone: never put case data or the submission's text here

    @property
    def ok(self) -> bool:
        return self.passed == self.total and self.total > 0


def _require_docker():
    try:
        done = subprocess.run([DOCKER, "image", "inspect", IMAGE], capture_output=True, timeout=20)
    except FileNotFoundError:
        raise CheckerUnavailable("Docker is not installed.")
    except subprocess.TimeoutExpired:
        raise CheckerUnavailable("Docker is not responding.")
    if done.returncode:
        if b"no such image" in done.stderr.lower():
            raise CheckerUnavailable(f"The image {IMAGE} is missing. Run: docker pull {IMAGE}")
        raise CheckerUnavailable("Docker is not running.")


def _remove(name: str):
    try:
        subprocess.run([DOCKER, "rm", "-f", name], capture_output=True, timeout=20)
    except subprocess.TimeoutExpired:
        raise CheckerUnavailable("Docker is not responding.")


def _send(pipe, payload: bytes):
    try:
        pipe.write(payload)
        pipe.close()
    except OSError:
        pass  # the container ended without reading it all


def _run_container(name: str, payload: bytes, stop: threading.Event):
    """Return (stdout, flooded, timed_out). Output is counted while it is read."""
    proc = subprocess.Popen(
        [DOCKER, "run", "--rm", "-i", "--pull", "never", "--name", name,
         "--network", "none", "--read-only", "--cap-drop", "ALL",
         "--security-opt", "no-new-privileges", "--user", "65534:65534",
         "--memory", "128m", "--memory-swap", "128m", "--cpus", "1", "--pids-limit", "64",
         "--tmpfs", "/tmp:size=16m", IMAGE, "python", "-I", "-c", RUNNER],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = bytearray(), bytearray()
    flooded = threading.Event()

    def read(pipe, into):
        while chunk := pipe.read1(4096):
            into += chunk
            if len(out) + len(err) > OUTPUT_LIMIT:
                flooded.set()
                stop.set()
                return

    readers = [threading.Thread(target=read, args=args, daemon=True)
               for args in ((proc.stdout, out), (proc.stderr, err))]
    for thread in (*readers, threading.Thread(target=_send, args=(proc.stdin, payload), daemon=True)):
        thread.start()
    started, deadline = False, time.monotonic() + START_SECONDS
    try:
        while proc.poll() is None and time.monotonic() < deadline and not stop.wait(0.05):
            if not started and out.startswith(b"started"):
                started, deadline = True, time.monotonic() + SECONDS
        timed_out = proc.poll() is None and not stop.is_set()
    finally:
        # Client first: while a flood sits unread in its pipe, "docker rm -f" hangs.
        proc.kill()
        proc.wait()
        for thread in readers:
            thread.join(5)
        if not out.startswith(b"started"):
            time.sleep(1)  # Docker may still be creating the container; let it appear
        _remove(name)
    if timed_out and not started:
        raise CheckerUnavailable("Docker took too long to start the checking container.")
    return bytes(out), flooded.is_set(), timed_out


def run_check(job: int, files: dict[str, str], entry: str, cases: list[dict]) -> CheckResult:
    """entry is "module:function"; each case is {"args": [...], "expected": ...}."""
    payload = json.dumps({"files": files, "entry": entry, "cases": [c["args"] for c in cases]}).encode()
    # Unique per run, so checking the same job twice at once cannot remove the other's container.
    name = f"hub-check-{PREFIX}-{job}-{secrets.token_hex(3)}"
    stop = threading.Event()
    _running.add((job, stop))
    try:
        _require_docker()
        out, flooded, timed_out = _run_container(name, payload, stop)
    finally:
        _running.discard((job, stop))

    def failed(reason):
        return CheckResult(0, len(cases), reason)

    if flooded:
        return failed("too much output")
    if stop.is_set():
        return failed("stopped")
    started, _, body = out.partition(b"\n")
    if started.strip() != b"started":  # the submission never ran, so this is not its fault
        _require_docker()
        raise CheckerUnavailable("Docker could not run the checking container.")
    if timed_out:
        return failed("timed out")
    try:  # everything in the reply is untrusted
        outputs = json.loads(body)
        if len(outputs) != len(cases):
            raise ValueError
        passed = sum("value" in o and json.dumps(o["value"], sort_keys=True)
                     == json.dumps(c["expected"], sort_keys=True) for o, c in zip(outputs, cases))
    except (ValueError, TypeError, RecursionError):
        _require_docker()  # Docker stopping halfway also leaves no reply
        return failed("no result")
    return CheckResult(passed, len(cases), f"{passed} of {len(cases)} checks passed")


def kill_check(job: int) -> None:
    """Stop this process's running checks for the job, if there are any."""
    for running_job, stop in list(_running):
        if running_job == job:
            stop.set()
