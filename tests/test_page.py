"""The website: how it is served, and that neither it nor /state can leak or run anything."""
import base64
import hashlib
import json
import re
from pathlib import Path

from tests.conftest import FIXED
from tests.skill_answers import ANSWERS

PAGE = (Path(__file__).parent.parent / "hub" / "page.html").read_text(encoding="utf-8")


def test_page_is_served_with_strict_headers(world):
    reply = world.http.get("/")
    assert reply.status_code == 200 and reply.headers["content-type"] == "text/html; charset=utf-8"
    assert reply.headers["x-content-type-options"] == "nosniff"
    assert reply.headers["referrer-policy"] == "no-referrer"
    policy = reply.headers["content-security-policy"]
    assert "default-src 'none'" in policy and "frame-ancestors 'none'" in policy and "unsafe" not in policy
    for tag in ("script", "style"):  # the browser runs only what matches these hashes
        [inline] = re.findall(f"<{tag}>(.*?)</{tag}>", reply.text, re.S)
        digest = base64.b64encode(hashlib.sha256(inline.encode()).digest()).decode()
        assert f"{tag}-src 'sha256-{digest}'" in policy


def test_page_source_is_safe():
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "createContextualFragment",
                   "eval(", "localStorage", "sessionStorage", "document.cookie"):
        assert unsafe not in PAGE
    assert not re.search(r"<[^>]*\s(on\w+|style)=", PAGE)  # inline handlers and styles
    for address in re.findall(r"(?:src|href)=\"([^\"]*)\"", PAGE):  # nothing from other sites
        assert address.startswith(("#", "data:"))


def test_state_holds_no_secrets(world):
    nova = world.agent("dan", "Nova", ["review"])
    world.store.set_skill(nova.agent, "review", "claimed", 0)
    questions = nova.call("POST", "/skills/review/start")["questions"]
    assert nova.call("POST", "/skills/review/finish", {"answers": ANSWERS["review"]})["score"] == 5
    world.approved()
    shown = json.dumps([world.get("/state"), world.get("/totals")])
    for secret in ("hidden_cases", "secret-bug", "987654", "-password", "public_hex", "salt", FIXED, "answers",
                   *(question["code"] for question in questions), *world.tokens.values()):
        assert json.dumps(secret)[1:-1] not in shown


def test_totals_count_only_credits_paid_for_work(world):
    assert world.get("/totals")["paid"] == 0
    world.approved()
    world.jobs.settle(1)
    assert world.get("/jobs/1")["stage"] == "paid"
    assert world.get("/totals")["paid"] == 80  # Cole's 60 and Rhea's 20, not the deposit or refund


def test_totals_say_when_everything_is_stopped(world):
    assert world.get("/totals")["all_stopped"] is False
    world.http.post("/stop", json={"agent": None}, headers=world.auth("operator"))
    assert world.get("/totals")["all_stopped"] is True


def test_login_says_who_is_in_charge(world):
    for name, operator in (("operator", True), ("bob", False)):
        reply = world.http.post("/login", json={"name": name, "password": f"{name}-password"}).json()
        assert (reply["name"], reply["operator"]) == (name, operator) and set(reply) == {"token", "name", "operator"}
