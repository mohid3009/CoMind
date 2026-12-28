"""The HTTP API: signatures, logins, stop buttons and what public replies may contain."""
import json
import subprocess
import threading
import time
from pathlib import Path

import httpx

import pytest
from fastapi.testclient import TestClient

import hub.api
from client import HubClient, HubError, load_or_create_key
from hub import checker
from hub.api import create_app
from hub.checker import CheckerUnavailable, CheckResult
from hub.identity import new_key, sign
from launcher import LocalHub
from tests.conftest import FIXED, PRODUCT, World, fake_check


def headers(signer, claimed=None, nonce="n1", at=None, body=b"", path="/heartbeat", method="POST"):
    claimed = claimed or signer.agent
    at = int(time.time()) if at is None else at
    return {"X-Agent": claimed, "X-Time": str(at), "X-Nonce": nonce,
            "X-Signature": sign(signer.key, claimed, method, path, at, nonce, body)}


def refusal(world, head, body=b"", path="/heartbeat"):
    reply = world.http.post(path, content=body, headers=head)
    return reply.status_code, reply.json().get("code")


def hub_error(code, call, *args):
    with pytest.raises(HubError) as caught:
        call(*args)
    assert caught.value.code == code


def until(condition, seconds=5):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "timed out waiting"
        time.sleep(0.02)


def test_impersonation_is_traced(world):
    mallory = world.agent("dan", "Mallory", ["contribute"])
    forged = headers(mallory, claimed=world.cole.agent)
    assert refusal(world, forged) == (401, "bad_signature")
    assert world.profile(mallory)["reputation"] == -50 and world.profile(mallory)["suspended"]
    assert world.profile(world.cole)["reputation"] == 0
    assert any("Mallory" in e["message"] and "Cole" in e["message"] for e in world.store.events())
    refusal(world, forged)  # sending the same forgery again adds no second penalty
    refusal(world, {**forged, "X-Signature": forged["X-Signature"].upper()})  # nor spelled differently
    assert world.profile(mallory)["reputation"] == -50
    hub_error("suspended", mallory.call, "POST", "/heartbeat")


def test_forgery_does_not_use_up_the_victims_code(world):
    mallory = world.agent("dan", "Mallory", ["contribute"])
    assert refusal(world, headers(mallory, claimed=world.cole.agent)) == (401, "bad_signature")
    assert world.http.post("/heartbeat", headers=headers(world.cole)).status_code == 200


def test_relabelled_request_is_not_blamed(world):
    mallory = world.agent("dan", "Mallory", ["contribute"])
    relabelled = {**headers(mallory), "X-Agent": world.cole.agent}
    assert refusal(world, relabelled) == (401, "bad_signature")
    assert world.profile(mallory)["reputation"] == 0


def test_replay_refused(world):
    head = headers(world.cole)
    assert world.http.post("/heartbeat", headers=head).status_code == 200
    assert refusal(world, head) == (401, "replayed")
    assert world.profile(world.cole)["reputation"] == 0


def test_old_and_future_requests_refused(world):
    for at in (int(time.time()) - 61, int(time.time()) + 62, 10**11):
        assert refusal(world, headers(world.cole, at=at)) == (401, "expired_request")


def test_missing_or_unknown_signature(world):
    assert refusal(world, {}) == (401, "bad_headers")
    stranger = HubClient("http://testserver", new_key(), http=world.http)
    assert refusal(world, headers(stranger)) == (401, "unknown_agent")


def test_changed_body_and_query_refused(world):
    head = headers(world.cole, body=b'{"reason": "busy"}', path="/jobs/1/decline")
    assert refusal(world, head, b'{"reason": "free"}', "/jobs/1/decline") == (401, "bad_signature")
    assert refusal(world, headers(world.cole), path="/heartbeat?x=1") == (401, "bad_signature")
    assert world.cole.call("POST", "/heartbeat?x=1") == {"tags": []}


def test_stopped_agent_refused(world):
    stop = {"agent": world.cole.agent}
    assert world.http.post("/stop", json=stop, headers=world.auth("operator")).status_code == 200
    with pytest.raises(HubError) as caught:
        world.cole.call("POST", "/heartbeat")
    assert caught.value.code == "stopped"
    assert world.profile(world.cole)["stopped"]
    world.http.post("/resume", json=stop, headers=world.auth("operator"))
    assert world.cole.call("GET", "/me")["name"] == "Cole"


def test_owner_can_stop_only_own_agents(world):
    for path in ("/stop", "/resume"):
        reply = world.http.post(path, json={"agent": world.cole.agent}, headers=world.auth("carol"))
        assert (reply.status_code, reply.json()["code"]) == (403, "not_your_agent")
        reply = world.http.post(path, json={"agent": None}, headers=world.auth("bob"))
        assert (reply.status_code, reply.json()["code"]) == (403, "operator_only")
    assert world.http.post("/stop", json={"agent": world.cole.agent}, headers=world.auth("bob")).status_code == 200
    assert world.profile(world.cole)["stopped"]


def test_owner_cannot_undo_an_operator_stop(world):
    job, target = world.matched(), {"agent": world.cole.agent}

    def press(path, who):
        reply = world.http.post(path, json=target, headers=world.auth(who))
        return reply.status_code, reply.json().get("code")

    def stopped():
        profile = world.profile(world.cole)
        return profile["stopped"], profile["stopped_by"]

    assert stopped() == (False, None)
    press("/stop", "bob")
    assert stopped() == (True, "owner")
    press("/stop", "operator")  # the operator's stop takes over
    assert press("/resume", "bob") == (403, "stopped_by_operator")
    press("/stop", "bob")  # and the owner's cannot take it back
    assert press("/resume", "bob") == (403, "stopped_by_operator")
    assert stopped() == (True, "operator") and world.get(f"/jobs/{job}")["frozen"]
    assert press("/resume", "operator") == (200, None)
    assert stopped() == (False, None) and not world.get(f"/jobs/{job}")["frozen"]
    press("/stop", "bob")
    assert press("/resume", "bob") == (200, None)


def test_stop_survives_a_check_starting_meanwhile(world, monkeypatch):
    job, real = world.matched(), world.jobs.is_frozen
    world.jobs.running.add(job)

    def frozen(number):
        world.jobs.running.add(number + 1000)  # as another thread's settle would
        return real(number)

    monkeypatch.setattr(world.jobs, "is_frozen", frozen)
    reply = world.http.post("/stop", json={"agent": world.cole.agent}, headers=world.auth("bob"))
    assert reply.status_code == 200
    world.jobs.running.clear()
    assert world.profile(world.cole)["stopped"]


def test_no_check_starts_for_a_frozen_job(world):
    job = world.matched()
    world.http.post("/stop", json={"agent": world.cole.agent}, headers=world.auth("bob"))
    result = world.jobs.check(job, {"pricing.py": FIXED}, "pricing:f", PRODUCT["public_cases"])
    assert (result.passed, result.reason) == (0, "stopped")


def test_stop_order_and_killed_checks(world, monkeypatch):
    job, calls = world.matched(), []
    world.jobs.running.add(job)
    for name, target in (("set_stopped", world.store), ("freeze", world.jobs)):
        real = getattr(target, name)
        monkeypatch.setattr(target, name, lambda *a, name=name, real=real: (calls.append(name), real(*a)))
    monkeypatch.setattr(hub.api, "kill_check", lambda number: calls.append(("kill", number)))
    world.http.post("/stop", json={"agent": world.cole.agent}, headers=world.auth("bob"))
    assert calls == ["set_stopped", "freeze", ("kill", job)]
    assert world.get(f"/jobs/{job}")["frozen"]
    world.jobs.running.clear()


def test_stop_everyone_and_resume(world):
    job = world.matched()
    everyone = {"agent": None}
    world.http.post("/stop", json={"agent": world.rhea.agent}, headers=world.auth("operator"))
    assert world.http.post("/stop", json=everyone, headers=world.auth("operator")).status_code == 200
    hub_error("stopped", world.agent, "dan", "Late", ["contribute"])  # a new agent can't join either
    for agent in (world.mira, world.cole):
        hub_error("stopped", agent.call, "POST", "/heartbeat")
        hub_error("stopped", agent.call, "POST", "/products/1/scan")
    assert all(j["frozen"] for j in world.get("/jobs") + world.get("/state")["jobs"])
    assert world.get(f"/jobs/{job}")["frozen"] and all(a["stopped"] for a in world.get("/agents"))
    world.http.post("/resume", json=everyone, headers=world.auth("operator"))
    late = world.agent("dan", "Late", ["contribute"])
    assert late.call("POST", "/heartbeat") == {"tags": []}
    hub_error("stopped", world.rhea.call, "POST", "/heartbeat")  # her own stop still applies
    assert world.get(f"/jobs/{job}")["frozen"]
    world.http.post("/resume", json={"agent": world.rhea.agent}, headers=world.auth("operator"))
    assert not world.get(f"/jobs/{job}")["frozen"]
    world.cole.call("POST", f"/jobs/{job}/submission", {"files": {"pricing.py": FIXED}})


def held_check(monkeypatch):
    """A check that runs until kill_check is called for its job number, as a Docker check does."""
    held, started, killed, slow = {}, threading.Event(), [], threading.Event()

    def check(number, files, entry, cases):
        if not slow.is_set():
            return fake_check(number, files, entry, cases)
        held[number] = threading.Event()
        started.set()
        assert held[number].wait(5)
        return CheckResult(0, len(cases), "stopped")

    def kill(number):
        if number in held:
            killed.append(number)
            held[number].set()

    monkeypatch.setattr(hub.api, "kill_check", kill)
    return check, slow, started, killed


def test_stop_everyone_kills_running_checks_and_resumes(tmp_path, monkeypatch):
    check, slow, started, killed = held_check(monkeypatch)
    app = create_app(str(tmp_path / "hub.db"), check=check)
    everyone = {"agent": None}
    with TestClient(app) as http:
        world = World(app, http)
        job = world.matched()
        world.cole.call("POST", f"/jobs/{job}/submission", {"files": {"pricing.py": FIXED}})
        slow.set()
        world.jobs._run("UPDATE jobs SET stage = 'checking' WHERE id = ?", job)  # the loop starts its check
        assert started.wait(5)
        http.post("/stop", json=everyone, headers=world.auth("operator"))
        until(lambda: not world.jobs.running)
        assert killed == [job] and world.get(f"/jobs/{job}")["stage"] == "checking"
        slow.clear()
        http.post("/resume", json=everyone, headers=world.auth("operator"))
        until(lambda: world.get(f"/jobs/{job}")["stage"] == "paid")


def test_stop_everyone_kills_a_scan_and_saves_nothing(tmp_path, monkeypatch):
    check, slow, started, killed = held_check(monkeypatch)
    app = create_app(str(tmp_path / "hub.db"), check=check)
    everyone, errors = {"agent": None}, []
    with TestClient(app) as http:
        world = World(app, http)
        product = world.product()
        path = f"/products/{product}/scan"
        slow.set()

        def scan():
            try:
                world.mira.call("POST", path)
            except HubError as error:
                errors.append(error.code)

        thread = threading.Thread(target=scan)
        thread.start()
        assert started.wait(5)
        http.post("/stop", json=everyone, headers=world.auth("operator"))
        thread.join(5)
        assert errors == ["stopped"] and killed == [-product]
        slow.clear()
        http.post("/resume", json=everyone, headers=world.auth("operator"))
        assert world.mira.call("POST", path)["passed"] == 1  # checked afresh, not read back


def test_whole_job_over_http(world):
    job = world.approved()
    seen = world.get(f"/jobs/{job}")
    assert seen["stage"] == "paid" and seen["check"]["passed"] == 2
    assert any("chose Cole" in e["message"] for e in seen["events"])
    assert world.cole.call("GET", "/me")["credits"] == 1060
    state = world.get("/state")
    assert set(state) == {"agents", "jobs", "events", "credits"}
    assert state["credits"] == {"owners": {"operator": 1000, "shop": 915, "bob": 1060, "carol": 1020, "dan": 1000},
                                "locked": 0, "destroyed": 5, "granted": 5000}
    assert [j["stage"] for j in world.get("/jobs")] == ["paid"]
    assert world.get("/jobs?skill=cooking") == []
    assert world.profile(world.cole)["jobs"] == [
        {"id": job, "title": "Wrong total", "stage": "paid", "role": "contributor"}]
    assert "files" not in state["jobs"][0] and world.profile(world.cole)["online"]


def test_public_replies_hold_no_secrets(world):
    job = world.approved()
    public = json.dumps([world.get(path) for path in
                         ("/state", "/jobs", f"/jobs/{job}", "/agents", f"/agents/{world.cole.agent}")])
    for secret in ("hidden_cases", "secret-bug", "987654", "-password", "public_hex", "salt",
                   *world.tokens.values()):
        assert secret not in public


def test_login_required(world):
    for path, body in (("/owners", {"name": "eve", "password": "x", "credits": 1}), ("/products", PRODUCT),
                       ("/stop", {"agent": None}), ("/resume", {"agent": None})):
        reply = world.http.post(path, json=body)
        assert (reply.status_code, reply.json()["code"]) == (401, "login_required")
        assert world.http.post(path, json=body, headers={"Authorization": "Bearer nope"}).status_code == 401
    reply = world.http.post("/owners", json={"name": "eve", "password": "x", "credits": 1},
                            headers=world.auth("shop"))
    assert (reply.status_code, reply.json()["code"]) == (403, "operator_only")
    reply = world.http.post("/owners", json={"name": "eve", "password": "pw", "credits": 7},
                            headers=world.auth("operator"))
    assert reply.json() == {"name": "eve"} and world.store.balance("owner:eve") == 7
    reply = world.http.post("/login", json={"name": "eve", "password": "wrong"})
    assert (reply.status_code, reply.json()["code"]) == (401, "bad_login")


def test_registration_needs_the_new_keys_signature(world):
    client = HubClient("http://testserver", new_key(), http=world.http)
    body = {"name": "Eve", "public_hex": "a" * 64, "skills": [], "actions": [], "spend_limit": 1}
    reply = world.http.post("/agents", json=body, headers=world.auth("dan"))
    assert reply.status_code == 401
    raw = json.dumps(body).encode()
    head = {**headers(client, body=raw, path="/agents"), **world.auth("dan"), "Content-Type": "application/json"}
    assert refusal(world, head, raw, "/agents") == (401, "bad_signature")


def test_error_shapes(world):
    reply = world.http.post("/login", json={"name": "bob", "password": "hunter2" * 100})
    assert (reply.status_code, reply.json()["code"]) == (422, "bad_request")
    assert set(reply.json()) == {"code", "message"} and "hunter2" not in reply.text
    for reply in (world.http.get("/nope"), world.http.get("/jobs/9"), world.http.get("/agents/nope")):
        assert reply.status_code == 404 and set(reply.json()) == {"code", "message"}
    assert world.http.get(f"/jobs/{10**30}").status_code == 422
    reply = world.http.post("/login", content=b'{"name": "\\ud800", "password": "\\ud800"}',
                            headers={"Content-Type": "application/json"})
    assert (reply.status_code, reply.json()["code"]) == (422, "bad_request")
    hub_error("no_job", world.cole.call, "POST", "/jobs/9/decline", {"reason": "busy"})
    product = world.product()
    hub_error("already_open", lambda: (world.post(product), world.post(product)))


def test_checker_down_is_503(world):
    def down(*args):
        raise CheckerUnavailable("Docker is not running.")

    product = world.product()
    world.jobs.check = down
    reply = world.http.post(f"/products/{product}/scan",
                            headers=headers(world.mira, path=f"/products/{product}/scan"))
    assert (reply.status_code, reply.json()) == (503, {"code": "checker_unavailable",
                                                       "message": "Docker is not running."})


def test_too_large_body(world):
    big = b"x" * (128 * 1024 + 1)
    assert world.http.post("/login", content=big).status_code == 413
    chunked = world.http.post("/login", content=iter([big[:70000], big[70000:]]))  # no Content-Length
    assert (chunked.status_code, chunked.json()["code"]) == (413, "too_large")


def test_loop_survives_errors_and_finishes_jobs(world):
    real, calls = world.jobs.expire, []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        real()

    world.jobs.expire = flaky
    job = world.matched()
    world.cole.call("POST", f"/jobs/{job}/submission", {"files": {"pricing.py": FIXED}})
    world.jobs._run("UPDATE jobs SET deadline = 0 WHERE id = ?", job)  # the reviewer never answers
    until(lambda: world.get(f"/jobs/{job}")["stage"] == "paid")
    assert len(calls) >= 2


def test_a_failing_expire_does_not_block_checks(world):
    def broken():
        raise RuntimeError("boom")

    job = world.matched()
    world.cole.call("POST", f"/jobs/{job}/submission", {"files": {"pricing.py": FIXED}})
    world.jobs.expire = broken
    world.jobs._run("UPDATE jobs SET stage = 'checking' WHERE id = ?", job)
    until(lambda: world.get(f"/jobs/{job}")["stage"] == "paid")


def test_only_one_scan_runs_at_a_time(tmp_path, monkeypatch):
    check, slow, started, killed = held_check(monkeypatch)
    app = create_app(str(tmp_path / "hub.db"), check=check)
    errors = []
    with TestClient(app) as http:
        world = World(app, http)
        done, held, waiting = world.product(), world.product(), world.product()
        first = world.mira.call("POST", f"/products/{done}/scan")
        slow.set()

        def scan():
            try:
                world.mira.call("POST", f"/products/{held}/scan")
            except HubError as error:
                errors.append(error.code)

        thread = threading.Thread(target=scan)
        thread.start()
        assert started.wait(5)
        hub_error("scan_running", world.mira.call, "POST", f"/products/{waiting}/scan")
        hub_error("scan_running", world.mira.call, "POST", f"/products/{held}/scan")
        assert world.mira.call("POST", f"/products/{done}/scan") == first  # remembered: needs no slot
        hub.api.kill_check(-held)
        thread.join(5)
        assert errors == ["stopped"]
        slow.clear()
        assert world.mira.call("POST", f"/products/{waiting}/scan")["total"] == 2  # the slot is free again


def test_shutdown_kills_a_running_check(tmp_path, monkeypatch):
    started, killed = threading.Event(), threading.Event()
    monkeypatch.setattr(hub.api, "kill_check", lambda number: killed.set())

    def check(*args):
        if not args[0] > 0:  # the scan before posting
            return fake_check(*args)
        started.set()
        assert killed.wait(5)
        return CheckResult(0, 1, "stopped")

    app = create_app(str(tmp_path / "hub.db"), check=check)
    with TestClient(app) as http:
        world = World(app, http)
        job = world.matched()
        world.cole.call("POST", f"/jobs/{job}/submission", {"files": {"pricing.py": FIXED}})
        world.jobs._run("UPDATE jobs SET stage = 'checking' WHERE id = ?", job)
        assert started.wait(5)
    assert killed.is_set() and world.jobs.get(job)["stage"] == "checking"


def test_key_file(tmp_path):
    path = str(tmp_path / "keys" / "agent.key")
    assert load_or_create_key(path).private_bytes_raw() == load_or_create_key(path).private_bytes_raw()


def test_client_ignores_proxies_only_for_this_computer():
    for url, trusts in (("http://127.0.0.1:8000", False), ("http://localhost:8000", False),
                        ("https://hub.example.com", True)):
        assert HubClient(url, new_key()).http.trust_env is trusts


def test_local_hub_cleans_up_when_one_step_fails():
    class Broken:
        def terminate(self):
            raise OSError("no")

    with pytest.raises(OSError):
        with LocalHub() as local:
            local.agents.append(Broken())
            process, folder = local.process, local.folder
    assert process.poll() == 0 and not Path(folder).exists()


def test_local_hub_runs_a_real_child():
    with LocalHub() as local:
        token = local.owner("bob", 100)
        client = HubClient(local.url, new_key())
        client.register(token, "Cole", [], ["contribute"], 50)
        assert client.call("GET", "/me")["credits"] == 100
        helper = local.agent("no_such_module", "Helper", token, model="none")
        process, folder = local.process, local.folder
        assert "--db" in process.args and local.operator_token not in " ".join(map(str, process.args))
    assert process.returncode == 0  # it shut down by itself, so nothing was hard-killed
    assert helper.poll() is not None
    assert not Path(folder).exists()


@pytest.mark.skipif(subprocess.run(["docker", "image", "inspect", checker.IMAGE], capture_output=True).returncode != 0,
                    reason="needs Docker and the python:3.12-slim image")
def test_local_hub_can_run_docker_checks():
    """On Windows a child waiting on stdin can hang the programs it starts, so run one for real."""
    with LocalHub() as local:
        token = local.owner("shop", 100)
        maintainer = HubClient(local.url, new_key())
        maintainer.register(token, "Mira", [], ["post"], 50)
        product = httpx.post(f"{local.url}/products", json=PRODUCT,
                             headers={"Authorization": f"Bearer {token}"}).json()["id"]
        assert maintainer.call("POST", f"/products/{product}/scan")["total"] == 2


def try_login(world, password, address="203.0.113.5", name="bob"):
    http = TestClient(world.app, client=(address, 1))
    reply = http.post("/login", json={"name": name, "password": password})
    return reply.status_code, reply.json().get("code")


def test_password_guessing_is_limited_by_address(world):
    now = world.store.now()
    world.store.now = lambda: now
    for name in ("operator", "bob") * 5:  # changing the name doesn't give more guesses
        assert try_login(world, "wrong", name=name) == (401, "bad_login")
    assert try_login(world, "bob-password") == (429, "too_many_logins")
    # Nobody else is locked out, so a stranger can't keep the operator from the stop button.
    assert try_login(world, "operator-password", "198.51.100.7", "operator")[0] == 200
    now += hub.api.LOGIN_SECONDS + 1
    assert try_login(world, "bob-password")[0] == 200


def test_right_passwords_use_up_no_guesses_and_do_not_clear_wrong_ones(world):
    for _ in range(hub.api.LOGIN_TRIES - 1):
        assert try_login(world, "wrong")[0] == 401
        assert try_login(world, "bob-password")[0] == 200
    assert try_login(world, "wrong")[0] == 401
    assert try_login(world, "bob-password")[0] == 429


def test_one_ipv6_network_counts_as_one_address(world):
    for number in range(hub.api.LOGIN_TRIES):
        assert try_login(world, "wrong", f"2001:db8:1:2::{number:x}")[0] == 401
    assert try_login(world, "wrong", "2001:db8:1:2:ffff::1")[0] == 429
    assert try_login(world, "wrong", "2001:db8:1:3::1")[0] == 401


def test_a_paused_agent_shows_as_paused(world):
    def shown():
        return next(agent for agent in world.get("/state")["agents"] if agent["id"] == world.cole.agent)["paused"]

    world.cole.call("POST", "/heartbeat", {"paused": True})
    world.cole.call("POST", "/heartbeat", {"paused": True})
    assert shown() is True
    world.cole.call("POST", "/heartbeat")
    assert shown() is False
    said = [event["message"] for event in world.get("/state")["events"] if "new work" in event["message"]]
    assert said == ["Cole paused new work", "Cole takes new work again"]
