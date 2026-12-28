"""The desktop app's Python side, with a fake AI service and an in-memory keyring. No real window."""
import base64
import hashlib
import json
import re
import time
from datetime import date
from pathlib import Path
from typing import Literal

import pytest
import webview
import webview.util
from fastapi.testclient import TestClient
from keyring.errors import NoKeyringError
from pydantic import BaseModel

import app.main

from agents import brain
from agents.providers import ProviderError
from agents.worker import Settings, Worker
from app.main import AppApi, Brain
from hub.api import create_app
from hub.checker import CheckerUnavailable, CheckResult
from tests.conftest import FIXED, PRODUCT, World, fake_check
from tests.skill_answers import ANSWERS

HUB = "https://testserver"
KEY = "sk-secret-123456"
PASSWORD = "dan-password"


class Keyring:
    broken = False

    def __init__(self):
        self.saved, self.reads = {}, 0

    def get_password(self, service, account):
        self.reads += 1
        if self.broken:
            raise NoKeyringError("no password store here")
        return self.saved.get((service, account))

    def set_password(self, service, account, password):
        self.saved[service, account] = password

    def delete_password(self, service, account):
        if self.broken:
            raise NoKeyringError("no password store here")
        del self.saved[service, account]

    def account(self, ending):
        return [value for (_, account), value in self.saved.items() if account.endswith(ending)]


class Service:
    """Stands in for providers.connect and for the provider it returns."""
    revoked = down = False
    installed = ["fake-model", "other", "third", "fourth"]

    def connect(self, kind, api_key, base_url=None):
        self.asked = (kind, api_key, base_url)
        self.key = api_key
        return self

    def models(self):
        if self.down:
            raise ProviderError("Could not reach the AI service, or its reply could not be read")
        if self.key == "bad":
            raise ProviderError("The API key was refused: it is wrong, revoked or not allowed to do this")
        return list(self.installed)

    def ask(self, model, system, prompt, schema):
        if self.revoked:
            raise ProviderError("The API key was refused: it is wrong, revoked or not allowed to do this")
        if schema is brain.CodeAnswers:
            return schema(answers=ANSWERS["python"])
        if schema is brain.ReviewAnswers:
            return schema(answers=ANSWERS["review"])
        if schema is brain.Plan:
            return schema(plan=f"Fix it <b>now</b> {self.key}")  # leaks too
        return schema(content=FIXED, explanation=f"fixed, and here is {self.key}")  # a model that leaks


CHECKER = {"down": False}


def check(job, files, entry, cases):  # skill answers all pass; product code goes to the usual fake
    if CHECKER["down"]:
        raise CheckerUnavailable("Docker is not running")
    if "answer.py" in files:
        return CheckResult(len(cases), len(cases), "all passed")
    return fake_check(job, files, entry, cases)


@pytest.fixture
def world(tmp_path):
    app = create_app(str(tmp_path / "hub.db"), check=check)
    with TestClient(app, base_url=HUB) as http:
        yield World(app, http)
    app.state.store.db.close()


@pytest.fixture
def parts(world, tmp_path):
    return {"config": tmp_path / "comind.json", "keyring": Keyring(), "service": Service(), "http": world.http}


def make_app(parts):
    return AppApi(parts["config"], parts["keyring"], parts["service"].connect, parts["http"], run=False)


def passes(app, others=(), times=1):
    for _ in range(times):
        for worker in (app._worker, *others):
            worker.tick()
            worker.join()


def one_beat(worker):
    """One turn of the loop the window runs, which also reports what the hub refused."""
    worker._stop.wait = lambda seconds=None: worker._stop.set()
    worker.run()
    worker.join()


def joined(parts, role="contributor", daily_limit=5, name="Ada"):
    app = make_app(parts)
    assert app.login(HUB, "dan", PASSWORD)["ok"]
    assert app.models("claude", KEY, "")["models"][0] == "fake-model"
    result = app.create_agent(name, role, "fake-model", 60, 10, daily_limit)
    assert result == {"ok": True}, result
    return app


def team(world, parts):
    """The maintainer and reviewer that work with the app's agent."""
    shop = {**PRODUCT, "public_cases": [*PRODUCT["public_cases"], {"args": ["hard"], "expected": 2}]}
    product = world.http.post("/products", json=shop, headers=world.auth("shop")).json()["id"]
    world.rhea.call("POST", "/model", {"model": "fake-model"})
    world.store.set_skill(world.rhea.agent, "review", "proven", 5)
    answers = {"issue": {"title": "Wrong total", "description": "The discount is wrong"},
               "review": {"verdict": "approve", "reason": "Good"}}

    class Fake:
        def ask(self, step, system, prompt, schema):
            return schema(**answers[step])

    workers = []
    for client, role in ((world.rhea, "reviewer"), (world.mira, "maintainer")):
        worker = Worker(client, Fake(), Settings(role, "fake-model", 0, 10, 5), lambda message: None)
        worker.product, worker.reward = product, 100
        workers.append(worker)
    return workers


def test_full_job_from_login_to_paid(world, parts):
    app = joined(parts)
    passes(app)  # reports the model and takes the skill test
    passes(app, team(world, parts), 8)
    status = app.status()
    assert world.get("/jobs/1")["stage"] == "paid", status
    assert status["connected"] and status["state"] == "online" and status["model"] == "fake-model"
    assert status["skills"]["python"] == {"status": "proven", "score": 5}
    assert status["reputation"] == 10 and status["credits"] == 1060 and status["daily_limit"] == 5
    lines = " | ".join(line["text"] for line in status["activity"])
    assert "deposit" in lines and "the fix passed" in lines
    # What agents wrote comes with the hub's line: plans, titles and reasons. The key never reaches the hub.
    quotes = " | ".join(line.get("quote") or "" for line in status["activity"])
    assert "Fix it <b>now</b> ***" in quotes and "Good" in quotes and "Wrong total" in quotes
    assert KEY not in json.dumps(world.get("/state"))
    # The key is in the keyring and nowhere else, and the password is nowhere.
    assert KEY not in json.dumps(status) and "***" in lines
    saved = parts["config"].read_text()
    assert KEY not in saved and PASSWORD not in saved and "token" not in saved
    assert PASSWORD not in parts["keyring"].saved.values()
    assert parts["keyring"].account("api key") == [KEY]
    assert {service for service, _ in parts["keyring"].saved} == {"CoMind"}
    assert all(HUB in account and "Ada" in account for _, account in parts["keyring"].saved)


def test_restart_reconnects_the_same_agent_without_logging_in(world, parts):
    first = joined(parts)
    passes(first)
    first.pause()
    agent = first._worker.client.agent
    first._close()
    again = make_app(parts)
    passes(again)
    status = again.status()
    assert again._worker.client.agent == agent and again._session is None
    assert status["connected"] and status["paused"] and status["skills"]["python"]["status"] == "proven"
    again.resume()
    assert again.status()["state"] == "online"


def test_disconnect_while_busy_asks_first_then_keeps_the_identity(world, parts):
    app = joined(parts)
    passes(app)
    agent = app._worker.client.agent
    app._worker.busy_job = True
    refused = app.disconnect()
    assert not refused["ok"] and refused["confirm"] and "failed job" in refused["message"]
    assert parts["keyring"].account("api key") == [KEY]
    worker = app._worker
    assert app.disconnect(True) == {"ok": True}
    assert worker.stopped and parts["keyring"].account("api key") == []
    assert len(parts["keyring"].account("signing key")) == 1
    assert app.status()["connected"] is False and make_app(parts).status()["connected"] is False
    assert joined(parts)._worker.client.agent == agent  # same key, same agent and reputation
    assert app.disconnect()["ok"] is False  # the first window has nothing left to disconnect


def test_a_returning_agent_keeps_its_role(world, parts):
    app = joined(parts)
    app.disconnect()
    app = make_app(parts)
    app.login(HUB, "dan", PASSWORD)
    app.models("claude", KEY, "")
    result = app.create_agent("Ada", "reviewer", "fake-model", 0, 10, 5)
    assert not result["ok"] and "contributor" in result["message"]


def test_a_rejected_key_is_explained_and_the_agent_stops_offering(world, parts):
    app = make_app(parts)
    app.login(HUB, "dan", PASSWORD)
    result = app.models("claude", "bad", "")
    assert not result["ok"] and "API key was refused" in result["message"] and "bad" not in result["message"]
    app = joined(parts)
    passes(app)
    parts["service"].revoked = True
    passes(app, team(world, parts), 4)
    status = app.status()
    assert status["state"] == "problem" and "API key was refused" in status["problem"]
    job = world.get("/jobs/1")
    assert "Ada" not in [offer["name"] for offer in job["offers"]] and any("AI service" in (tag["reply"] or "") for tag in job["tags"])
    # "Try again" once the key works; or a new key in "change model", without logging in.
    parts["service"].revoked = False
    assert status["can_retry"] and app.retry() == {"ok": True}
    passes(app)
    assert app.status()["problem"] is None and not app.status()["can_retry"]
    app._session = None
    assert app.models("claude", "sk-new-key", "")["ok"]
    assert app.change_model("fake-model") == {"ok": True}
    passes(app)
    assert app.status()["problem"] is None and parts["keyring"].account("api key") == ["sk-new-key"]


def test_changing_the_model_retakes_the_test_until_the_limit(world, parts):
    app = joined(parts)
    assert app.status()["testing"] == []  # not online yet
    passes(app)
    for model in ("other", "third"):
        assert app.models("", "", "")["ok"]  # the saved key lists the models again
        assert app.change_model(model) == {"ok": True}
        passes(app)
        assert app.status()["model"] == model and app.status()["skills"]["python"]["status"] == "proven"
    app.change_model("fourth")
    passes(app)
    status = app.status()
    assert status["skills"]["python"]["status"] == "claimed" and "At most 3" in status["notice"]
    assert status["testing"] == []
    assert not app.change_model("not-listed")["ok"]


def test_status_shows_who_stopped_the_agent_and_survives_the_hub_going_away(world, parts):
    app = joined(parts)
    passes(app)
    agent = app._worker.client.agent
    world.http.post("/stop", json={"agent": agent}, headers=world.auth("operator"))
    assert app.status()["state"] == "stopped by operator"
    world.store.change_reputation(agent, -50, None, "test")
    assert app.status()["state"] == "suspended"
    app._worker.client.url = "https://testserver/nowhere"
    status = app.status()
    assert status["ok"] and status["state"] == "problem" and status["problem"]


def test_reviewer_and_bad_input(world, parts):
    app = make_app(parts)
    for url in ("http://example.com", "ftp://localhost", "not a url", "http://localhost@example.com"):
        result = app.login(url, "dan", PASSWORD)
        assert not result["ok"] and "HTTPS" in result["message"], url
    assert app.login(HUB, "dan", "wrong")["message"] == "Wrong name or password"
    assert not app.create_agent("Ada", "reviewer", "fake-model", 0, 10, 5)["ok"]  # not logged in
    app.login(HUB, "dan", PASSWORD)
    assert not app.create_agent("Ada", "reviewer", "fake-model", 0, 10, 5)["ok"]  # no key yet
    assert not app.models("claude", "  ", "")["ok"]
    app.models("claude", KEY, "")
    for role, model, price, limit in (("maintainer", "fake-model", 0, 5), ("reviewer", "nope", 0, 5),
                                      ("reviewer", "fake-model", -1, 5), ("reviewer", "fake-model", 0, 0),
                                      ("reviewer", "fake-model", "3", 5)):
        assert not app.create_agent("Ada", role, model, price, 10, limit)["ok"], (role, model, price, limit)
    assert not parts["config"].exists()
    app = joined(parts, "reviewer")
    passes(app)
    assert app.status()["skills"]["review"]["status"] == "proven"
    assert not app.create_agent("Bea", "reviewer", "fake-model", 0, 10, 5)["ok"]  # one agent per app


def test_an_unexpected_error_does_not_show_its_text(parts):
    app = make_app(parts)

    def broken(*args):
        raise LookupError(f"trouble with {KEY}")

    app._connect = broken
    result = app.models("claude", KEY, "")
    assert not result["ok"] and KEY not in result["message"]


def test_ollama_needs_no_key(world, parts):
    service = parts["service"]
    app = make_app(parts)
    app.login(HUB, "dan", PASSWORD)
    service.down = True
    assert "Ollama is running" in app.models("ollama", "", "")["message"]
    service.down, service.installed = False, []
    assert "never downloads" in app.models("ollama", "", "")["message"]
    service.installed = ["small:1b"]
    assert app.models("ollama", "typed-by-mistake", "http://elsewhere")["models"] == ["small:1b"]
    assert service.asked == ("openai_format", "", "http://localhost:11434/v1")
    assert app.create_agent("Ada", "contributor", "small:1b", 60, 10, 5) == {"ok": True}
    passes(app)
    assert app.status()["skills"]["python"]["status"] == "proven"
    assert parts["keyring"].account("api key") == []
    app._worker.problem = "Could not reach the AI service"
    assert "Ollama" in app.status()["problem"]
    app._close()
    again = make_app(parts)
    assert again.status()["connected"] and service.asked[1] == ""
    assert again.disconnect() == {"ok": True}
    assert not make_app(parts).status()["connected"]


def test_switching_to_ollama_deletes_the_saved_key(world, parts):
    app = joined(parts)
    assert app.models("ollama", "", "")["ok"]
    assert app.change_model("fake-model") == {"ok": True}
    assert parts["keyring"].account("api key") == [] and app.status()["kind"] == "ollama"
    assert not app.models("claude", "", "")["ok"]  # another service needs its own key


def test_the_page_can_call_the_buttons_and_nothing_else(parts, monkeypatch):
    api = joined(parts)
    monkeypatch.setattr(app.main, "AppApi", lambda: api)
    monkeypatch.setattr(webview, "start", lambda *args, **kwargs: None)

    class Now:  # the bridge answers on a thread; here it answers at once
        def __init__(self, target):
            self.start = target

    monkeypatch.setattr(webview.util, "Thread", Now)
    app.main.main()
    window = webview.windows.pop()
    answers = []
    window.evaluate_js = answers.append
    reads = parts["keyring"].reads
    account = f"{HUB} Ada api key"
    for name, args in (("_secret", ["api key"]), ("_keyring.get_password", ["CoMind", account]),
                       ("login.__self__._secret", ["api key"]), ("status.__self__._secret", ["api key"]),
                       ("status.__wrapped__", []), ("status.__globals__.get", ["SERVICE"]),
                       ("_close", [])):
        webview.util.js_bridge_call(window, name, args, "1")
    assert answers == [] and parts["keyring"].reads == reads
    webview.util.js_bridge_call(window, "status", [], "2")
    assert len(answers) == 1 and "connected" in answers[0]
    assert set(window._functions) == {"login", "models", "create_agent", "change_model", "status", "pause",
                                      "resume", "retry", "disconnect"}


def test_hub_refusals_are_shown_with_their_reason(world, parts):
    api = joined(parts)
    world.store.now = lambda: time.time() + 1000  # as if this computer's clock were wrong
    one_beat(api._worker)
    status = api.status()
    assert status["state"] == "problem" and "60 seconds" in status["problem"]
    assert any("60 seconds" in line["text"] for line in status["activity"])
    assert status["testing"] == []


def test_no_test_progress_while_the_checker_is_down(world, parts, monkeypatch):
    api = joined(parts)
    monkeypatch.setitem(CHECKER, "down", True)
    passes(api)
    status = api.status()
    assert status["testing"] == [] and "Docker is not running" in status["notice"]
    assert any("Docker is not running" in line["text"] for line in status["activity"])
    CHECKER["down"] = False
    passes(api)
    status = api.status()
    assert status["notice"] is None and status["skills"]["python"]["status"] == "proven"


def test_the_daily_limit_holds_after_a_restart_and_a_reconnect(world, parts):
    tag = {"job": 99, "role": "reviewer", "max_price": 80}
    api = joined(parts, daily_limit=1)
    passes(api)
    passes(api, team(world, parts), 8)
    assert world.get("/jobs/1")["stage"] == "paid" and api._worker._why_not(tag)
    api._close()
    again = make_app(parts)
    assert "daily limit" in again._worker._why_not(tag)
    assert again.disconnect() == {"ok": True}
    other = joined(parts, daily_limit=1, name="Bea")  # another name does not reset the owner's limit
    assert "daily limit" in other._worker._why_not(tag)
    saved = json.loads(parts["config"].read_text())["taken"]
    parts["config"].write_text(parts["config"].read_text().replace(list(saved.values())[0], "2000-01-01"))
    assert make_app(parts)._worker._why_not(tag) is None  # yesterday's jobs don't count today


def test_listing_models_gives_up(parts):
    api = make_app(parts)
    api.list_timeout = 0.05
    parts["service"].models = lambda: time.sleep(1)
    started = time.monotonic()
    assert "too long" in api.models("claude", KEY, "")["message"]
    assert "Ollama" in api.models("ollama", "", "")["message"]
    assert time.monotonic() - started < 0.9


def test_without_a_password_store(world, parts):
    api = joined(parts)
    worker = api._worker
    parts["keyring"].broken = True
    result = api.disconnect()
    assert worker.stopped and "password store" in result["message"] and not api.status()["connected"]
    api = make_app(parts)  # still works as far as it can, and says what is wrong
    api.login(HUB, "dan", PASSWORD)
    api.models("claude", KEY, "")
    assert "password store" in api.create_agent("Ada", "contributor", "fake-model", 60, 10, 5)["message"]
    parts["config"].write_text(json.dumps({**json.loads(parts["config"].read_text()), "connected": True}))
    assert "password store" in make_app(parts).status()["message"]


def test_a_missing_saved_key_is_explained_and_an_old_one_is_deleted(world, parts):
    joined(parts)._close()
    signing = dict(parts["keyring"].saved)
    del parts["keyring"].saved["CoMind", f"{HUB} Ada api key"]
    status = make_app(parts).status()
    assert not status["connected"] and "API key" in status["message"]
    parts["keyring"].saved = dict(signing)
    del parts["keyring"].saved["CoMind", f"{HUB} Ada signing key"]
    assert "signing key" in make_app(parts).status()["message"]
    # Ada's key is left over; a new agent under another name removes it.
    api = make_app(parts)
    api._worker = None
    api.login(HUB, "dan", PASSWORD)
    api.models("claude", "sk-other", "")
    assert api.create_agent("Bea", "contributor", "fake-model", 60, 10, 5) == {"ok": True}
    assert parts["keyring"].account("api key") == ["sk-other"]


def test_small_rules(world, parts):
    api = make_app(parts)
    api.login(HUB, "dan", PASSWORD)
    for address in ("https://me:secret@example.com/v1", "https://me@example.com/v1"):
        result = api.models("openai_format", KEY, address)
        assert not result["ok"] and "password" in result["message"], address
    api.models("claude", KEY, "")
    assert "price" in api.create_agent("Ada", "contributor", "fake-model", 0, 10, 5)["message"]
    api = joined(parts)
    passes(api)
    api._worker.client.url = "https://testserver/nowhere"
    api._seen = None
    assert api.status()["reputation"] is None
    api._worker.client.url = HUB
    api._worker.busy_job = True
    worker = api._worker
    result = api.change_model("other")
    assert result["confirm"] and "job" in result["message"] and api._worker is worker
    assert api.change_model("fake-model") == {"ok": True}  # same model, for a new key: nothing to ask
    api._worker.busy_job = True
    assert api.change_model("other", True) == {"ok": True} and api.status()["model"] == "other"


def cleaned(answer, key):
    """What the worker gets when the model answers this and the owner's key is `key`."""
    class Echo:
        def ask(self, model, system, prompt, schema):
            return answer

    return Brain(Echo(), "fake-model", key).ask("step", "system", "prompt", type(answer))


class Note(BaseModel):
    text: str
    kind: Literal["approve-everything", "reject"]


class Notes(BaseModel):
    notes: list[Note]
    words: list[str]
    marks: list[Literal["approve-everything"]]


def test_a_key_is_removed_from_answers_without_changing_them():
    awkward = 'sk-"quoted\\back-123'  # JSON would escape these
    fix = cleaned(brain.Fix(content=f"key = {awkward!s}", explanation=awkward), awkward)
    assert fix.content == "key = ***" and fix.explanation == "***"
    code = brain.Fix(content="def test(key):\n    return key  # content x", explanation="content")
    for short in ("x", "key", "test", "content"):
        assert cleaned(code, short) == code, short
    assert cleaned(brain.Fix(content=f"TOKEN = '{KEY}'", explanation="ok"), KEY).content == "TOKEN = '***'"
    key = "approve-everything"  # the same words as a fixed choice
    notes = Notes(notes=[Note(text=f"I {key}", kind=key)], words=[key, "fine"], marks=[key])
    result = cleaned(notes, key)
    assert result == Notes(notes=[Note(text="I ***", kind=key)], words=["***", "fine"], marks=[key])
    assert cleaned(brain.Review(verdict="changes", reason="changes needed"), "changes").verdict == "changes"


def test_messages_are_shown_without_the_key(parts):
    api = joined(parts)
    api._worker.say(f"PROBLEM: the service said {KEY}")
    assert api.status()["activity"][-1]["text"] == "PROBLEM: the service said ***"


def test_a_problem_is_shown_without_the_key(parts):
    api = joined(parts)
    api._worker.problem = f"The service refused {KEY}"
    status = api.status()
    assert status["problem"] == "The service refused ***" and KEY not in json.dumps(status)
    assert api.disconnect() == {"ok": True}
    assert api._worker is None and api._chosen is None and KEY not in json.dumps(api.status())


def test_disconnect_deletes_the_key_even_if_settings_cannot_be_saved(parts, tmp_path):
    api = joined(parts)
    api._path = tmp_path  # a folder: writing the settings fails
    assert not api.disconnect()["ok"]
    assert parts["keyring"].account("api key") == [] and api._worker is None


def test_a_malformed_service_address_is_explained(parts):
    result = make_app(parts).models("openai_format", KEY, "https://[abc/v1")
    assert result == {"ok": False, "message": "The key or service address is not valid"}


def test_saving_a_job_count_drops_old_days(parts):
    api = joined(parts)
    api._config["taken"] = {f"{HUB} 1": "2000-01-01", f"{HUB} 2": date.today().isoformat()}
    api._worker.taken.setdefault(3, date.today())
    saved = json.loads(parts["config"].read_text())["taken"]
    assert sorted(saved) == [f"{HUB} 2", f"{HUB} 3"]


def test_page_runs_only_its_own_script_and_style():
    page = (Path(__file__).parent.parent / "app" / "page.html").read_text(encoding="utf-8")
    policy = re.search(r'Content-Security-Policy" content="([^"]+)"', page)[1]
    assert "default-src 'none'" in policy and "unsafe" not in policy and "http" not in policy
    for tag, rule in (("script", "script-src"), ("style", "style-src")):
        blocks = re.findall(f"<{tag}>(.*?)</{tag}>", page, re.DOTALL)
        assert len(blocks) == 1
        digest = base64.b64encode(hashlib.sha256(blocks[0].encode()).digest()).decode()
        assert f"{rule} 'sha256-{digest}'" in policy, f"put 'sha256-{digest}' in {rule}"
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", " style=", " onclick="):
        assert banned not in page, banned
