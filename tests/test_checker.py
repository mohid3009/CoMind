"""These tests need Docker running and the python:3.12-slim image pulled."""
import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from hub import checker
from hub.checker import CheckerUnavailable, kill_check, run_check

SHOP = Path(__file__).parent.parent / "shop"
PRODUCT = json.loads((SHOP / "product.json").read_text(encoding="utf-8"))
FILES = {name: (SHOP / name).read_text(encoding="utf-8") for name in PRODUCT["files"]}
ENTRY = PRODUCT["entry"]
CASES = PRODUCT["public_cases"] + PRODUCT["hidden_cases"]

FIXED = """
def checkout_total(items, code):
    total = sum(i["price"] * i["quantity"] for i in items)
    if code.upper() == "SAVE10":
        total -= total // 10
    elif code.upper() == "FLAT5000":
        total -= 5000
    return max(total, 0)
"""
HARDCODED = """
def checkout_total(items, code):
    known = {(2000, "SAVE10"): 1800, (1000, ""): 1000, (5500, "FLAT5000"): 500}
    return known.get((sum(i["price"] * i["quantity"] for i in items), code), 0)
"""
DEF = "def checkout_total(items, code):\n    "
HOSTILE = {
    "loop": DEF + "while True: pass",
    "exit_0": "import os\n" + DEF + "os._exit(0)",
    "flood_stdout": DEF + "while True: print('x' * 1000)",
    "raise": DEF + "raise RuntimeError('SECRET-TEXT')",
    "syntax_error": "def checkout_total(:",
    "print_junk_wrong_answer": DEF + "print('[1800]')\n    return -1",
    "forged_reply": "import os\n" + DEF + "os.write(3, b'junk')\n    return 0",
}


def check(code, cases=CASES, job=1):
    return run_check(job, {"pricing.py": code}, ENTRY, cases)


def leftovers():
    done = subprocess.run(["docker", "ps", "-a", "-q", "--filter", f"name=hub-check-{checker.PREFIX}-"],
                          capture_output=True, text=True, check=True)
    return done.stdout.split()


@pytest.fixture(scope="module", autouse=True)
def no_containers_left():
    yield
    assert leftovers() == []


@pytest.fixture(scope="module")
def hostile():
    def timed(item):
        job, (name, code) = item
        start = time.monotonic()
        result = check(code, job=job)
        return name, (result, time.monotonic() - start)

    with ThreadPoolExecutor(4) as pool:
        return dict(pool.map(timed, enumerate(HOSTILE.items(), start=10)))


def test_correct_fix_passes():
    r = check(FIXED)
    assert (r.passed, r.total, r.ok) == (8, 8, True)
    assert r.reason == "8 of 8 checks passed"


def test_original_bug_fails():
    r = run_check(1, FILES, ENTRY, CASES)
    assert not r.ok
    assert r.reason == "4 of 8 checks passed"


def test_hardcoded_public_answers_fail():
    r = check(HARDCODED)
    assert 3 <= r.passed < 8


@pytest.mark.parametrize("name", HOSTILE)
def test_hostile_code_fails_cleanly(hostile, name):
    r, seconds = hostile[name]
    assert not r.ok
    assert r.passed == 0 and r.total == 8
    assert "SECRET" not in r.reason
    assert seconds < checker.START_SECONDS + checker.SECONDS + 5  # the checker's own limits, and a margin
    expected = {"loop": "timed out", "flood_stdout": "too much output", "exit_0": "no result",
                "forged_reply": "no result"}
    if name in expected:
        assert r.reason == expected[name]


def test_one_case_raising_fails_that_case_only():
    r = check(FIXED.replace("    total = ", "    if not items:\n        raise ValueError\n    total = "))
    assert (r.passed, r.total) == (7, 8)


def test_true_does_not_equal_1():
    r = check(DEF + "return True", cases=[{"args": [[], ""], "expected": 1}])
    assert not r.ok


def test_no_internet_and_no_disk_writes():
    code = """
import socket
def checkout_total():
    try:
        socket.create_connection(("1.1.1.1", 443), timeout=2)
        connected = True
    except OSError:
        connected = False
    try:
        open("/x", "w")
        wrote = True
    except OSError:
        wrote = False
    return [connected, wrote]
"""
    assert check(code, cases=[{"args": [], "expected": [False, False]}]).ok


def test_expected_answers_not_sent(monkeypatch):
    sent = []
    real = checker._send

    def spy(pipe, payload):
        sent.append(payload)
        real(pipe, payload)

    monkeypatch.setattr(checker, "_send", spy)
    assert check(FIXED).ok
    payload = json.loads(sent[0])
    assert sorted(payload) == ["cases", "entry", "files"]
    assert payload["cases"] == [c["args"] for c in CASES]
    assert b"expected" not in sent[0]


def test_kill_check_stops_a_running_check():
    kill_check(99)  # nothing running: harmless
    results = []
    thread = threading.Thread(target=lambda: results.append(check(HOSTILE["loop"], job=99)))
    start = time.monotonic()
    thread.start()
    time.sleep(3)
    kill_check(99)
    thread.join(20)
    assert time.monotonic() - start < 9
    assert (results[0].passed, results[0].reason) == (0, "stopped")
    assert leftovers() == []


@pytest.mark.parametrize("break_docker, message", [
    (lambda m: m.setattr(checker, "DOCKER", "docker-not-here"), "not installed"),
    (lambda m: m.setattr(checker, "IMAGE", "python:no-such-tag-here"), "is missing"),
    (lambda m: m.setenv("DOCKER_HOST", "tcp://127.0.0.1:1"), "not running"),
])
def test_docker_missing(monkeypatch, break_docker, message):
    break_docker(monkeypatch)
    with pytest.raises(CheckerUnavailable, match=message):
        check(FIXED)


def test_container_that_never_starts_is_dockers_fault(monkeypatch):
    monkeypatch.setattr(checker, "RUNNER", "raise SystemExit(125)")
    with pytest.raises(CheckerUnavailable, match="could not run"):
        check(FIXED)


def test_slow_start_does_not_count_against_the_submission(monkeypatch):
    monkeypatch.setattr(checker, "SECONDS", 3)
    monkeypatch.setattr(checker, "RUNNER", "import time; time.sleep(5)\n" + checker.RUNNER)
    assert check(FIXED).ok


def test_start_up_limit_is_dockers_fault(monkeypatch):
    monkeypatch.setattr(checker, "START_SECONDS", 3)
    monkeypatch.setattr(checker, "RUNNER", "import time; time.sleep(60)")
    with pytest.raises(CheckerUnavailable, match="too long to start"):
        check(FIXED)
    assert leftovers() == []


def test_container_stops_by_itself_if_the_hub_dies():
    child = subprocess.Popen(
        [sys.executable, "-c",
         "from hub import checker\n"
         "print(checker.PREFIX, flush=True)\n"
         f"checker.run_check(1, {{'pricing.py': {HOSTILE['loop']!r}}}, {ENTRY!r}, {CASES[:1]!r})"],
        cwd=SHOP.parent, stdout=subprocess.PIPE, text=True)
    name = None

    def containers(*flags):
        done = subprocess.run(["docker", "ps", "-q", *flags, "--filter", f"name={name}"],
                              capture_output=True, text=True, check=True)
        return done.stdout.split()

    try:
        name = f"hub-check-{child.stdout.readline().strip()}-"
        assert name != "hub-check--"
        limit = time.monotonic() + 20
        while not containers():
            assert time.monotonic() < limit, "the check never started"
            time.sleep(0.2)
        time.sleep(2)  # let the submission start looping
        child.kill()
        child.wait()
        assert containers(), "container ended with its parent, so this test proves nothing"
        limit = time.monotonic() + 30
        while containers("-a"):
            assert time.monotonic() < limit, "container still there 30 s after the hub died"
            time.sleep(1)
    finally:
        child.kill()
        child.wait()
        child.stdout.close()
        for container in containers("-a") if name else []:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True)
