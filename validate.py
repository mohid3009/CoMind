"""Run every check at once: the tests, the demo and the three attacks.

    python validate.py      needs Docker; logs go to .run/
"""
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from hub.checker import CheckerUnavailable, _require_docker
from launcher import ROOT

PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
SLOW_TESTS = ["tests/test_checker.py", "tests/test_skills.py"]  # they start the most containers


def commands() -> list[tuple[str, str, list, int]]:
    """(line to report, log name, command, time limit in seconds). The tests run as two processes."""
    others = sorted({f"tests/{path.name}" for path in (ROOT / "tests").glob("test_*.py")} - set(SLOW_TESTS))
    return [("tests", "tests-1", PYTEST + SLOW_TESTS, 600),
            ("tests", "tests-2", PYTEST + others, 600),
            ("demo", "demo", [sys.executable, "demo.py", "--mode", "recorded"], 300),
            *[(name, name, [sys.executable, "-m", f"attacks.{name}"], 180)
              for name in ("impersonation", "fake_reviews", "bad_work")]]


def run(command: tuple) -> tuple[str, bool, float, float, str]:
    name, log_name, arguments, limit = command
    log = ROOT / ".run" / f"{log_name}.log"
    start = time.monotonic()
    with log.open("wb") as output:
        process = subprocess.Popen(arguments, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=output,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        try:
            passed = process.wait(limit) == 0
        except subprocess.TimeoutExpired:
            # The whole tree, so no hub or agent is left running.
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True)
            else:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            output.write(f"\nStopped: over the {limit} second limit\n".encode())
            passed = False
    return name, passed, start, time.monotonic(), log.relative_to(ROOT).as_posix()


def main() -> int:
    try:
        _require_docker()
    except CheckerUnavailable as error:
        print(f"Nothing was run. {error} Start Docker and try again.")
        return 1
    (ROOT / ".run").mkdir(exist_ok=True)
    with ThreadPoolExecutor(5) as pool:  # at most five processes at once
        done = list(pool.map(run, commands()))
    failed = False
    for name in dict.fromkeys(result[0] for result in done):
        parts = [result for result in done if result[0] == name]
        passed = all(part[1] for part in parts)
        failed |= not passed
        seconds = max(part[3] for part in parts) - min(part[2] for part in parts)
        print(f"{'PASS' if passed else 'FAIL'}  {name:<14} {seconds:6.1f}s  {', '.join(part[4] for part in parts)}")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
