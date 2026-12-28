"""Run every check at once: the tests, the demo and the three attacks.

    python validate.py      needs Docker; logs go to .run/
"""
import os
import signal
import subprocess
import sys
import time

from hub.checker import CheckerUnavailable, _require_docker
from launcher import ROOT

PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
SLOW_TESTS = ["tests/test_checker.py", "tests/test_skills.py"]  # they start the most containers
LEFT_BEHIND = "A check container may still be running; see: docker ps --filter name=hub-check-"


# Time limits in seconds. They only stop a hang, so they allow for a computer far slower than usual.
ATTACK_LIMITS = {"impersonation": 300, "fake_reviews": 600, "bad_work": 300}


def commands() -> list[tuple[str, str, list, int]]:
    """(line to report, log name, command, time limit in seconds). The tests run as two processes."""
    others = sorted({f"tests/{path.name}" for path in (ROOT / "tests").glob("test_*.py")} - set(SLOW_TESTS))
    return [("tests", "tests-1", PYTEST + SLOW_TESTS, 900),
            ("tests", "tests-2", PYTEST + others, 900),
            ("demo", "demo", [sys.executable, "demo.py", "--mode", "recorded"], 480),
            *[(name, name, [sys.executable, "-m", f"attacks.{name}"], limit)
              for name, limit in ATTACK_LIMITS.items()]]


def start(command: tuple) -> dict:
    name, log_name, arguments, limit = command
    log = ROOT / ".run" / f"{log_name}.log"
    with log.open("wb") as output:
        # Its own process group (not used on Windows), so that stop() can end everything it started.
        process = subprocess.Popen(arguments, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=output,
                                   stderr=subprocess.STDOUT, start_new_session=True)
    return {"name": name, "log": log, "limit": limit, "process": process, "began": time.monotonic()}


def stop(job: dict, why: str) -> None:
    """End the whole process tree, so no hub or agent is left running, and note why in its log."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(job["process"].pid)], capture_output=True)
    else:
        try:
            os.killpg(job["process"].pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # it had already ended
    job["process"].wait()
    with job["log"].open("ab") as output:
        output.write(f"\nStopped: {why}\n".encode())


def last_line(log: str) -> str:
    """The last line of a log that says something, so a failure explains itself on screen."""
    lines = [line.strip() for line in (ROOT / log).read_text(encoding="utf-8", errors="replace").splitlines()]
    telling = [line for line in lines
               if any(map(str.isalnum, line)) and not line.startswith("The hub's own messages:")]
    return telling[-1].encode("ascii", "replace").decode() if telling else "(the log is empty)"


def run_all(jobs: list[tuple]) -> int:
    """Run at most five at once and print each line as soon as it is known. Returns the exit code."""
    waiting, running, done, passed_all, interrupted = list(jobs), [], {}, True, []
    # Ctrl+C only raises a flag, so it can't land halfway through starting a process and lose track of it.
    before = signal.signal(signal.SIGINT, lambda *_: interrupted.append(True))
    try:
        while (waiting or running) and not interrupted:
            while waiting and len(running) < 5:
                running.append(start(waiting.pop(0)))
            time.sleep(0.2)
            for job in list(running):
                code = job["process"].poll()
                if interrupted:  # Ctrl+C also ends the children on Windows: that is not a failure of theirs
                    break
                if code is None:
                    if time.monotonic() - job["began"] <= job["limit"]:
                        continue
                    stop(job, f"over the {job['limit']} second limit")
                    print(f"{job['name']} was over its time limit. {LEFT_BEHIND}", flush=True)
                running.remove(job)
                parts = done.setdefault(job["name"], [])
                parts.append((code == 0, job["began"], time.monotonic(), job["log"].relative_to(ROOT).as_posix()))
                if len(parts) == sum(other[0] == job["name"] for other in jobs):  # the tests have two parts
                    passed = all(part[0] for part in parts)
                    passed_all &= passed
                    seconds = max(part[2] for part in parts) - min(part[1] for part in parts)
                    print(f"{'PASS' if passed else 'FAIL'}  {job['name']:<14} {seconds:6.1f}s  "
                          f"{', '.join(part[3] for part in parts)}", flush=True)
                    for part in parts:
                        if not part[0]:
                            print(f"      {last_line(part[3])}", flush=True)
    finally:
        for job in running:  # only after Ctrl+C or an error
            stop(job, "validate.py was interrupted")
        signal.signal(signal.SIGINT, before)
    if interrupted:
        print(f"Stopped. {LEFT_BEHIND}", flush=True)
        return 130
    return 0 if passed_all else 1


def main() -> int:
    try:
        _require_docker()
    except CheckerUnavailable as error:
        # On its own line end, so that a "docker pull" command in it can be copied.
        hint = " Start Docker and try again." if "not running" in str(error) else ""
        print(f"{error}{hint}")
        return 1
    (ROOT / ".run").mkdir(exist_ok=True)
    jobs = commands()
    print(f"Running {len(dict.fromkeys(job[0] for job in jobs))} checks, at most five processes at once. "
          "This takes a few minutes; each line appears when its check ends.", flush=True)
    return run_all(jobs)


if __name__ == "__main__":
    raise SystemExit(main())
