"""The website: how it is served, and that neither it nor /state can leak or run anything."""
import base64
import hashlib
import json
import re
from pathlib import Path

import pytest

from client import HubError
from tests.conftest import FIXED, PRODUCT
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
    assert "script-src 'sha256-" in policy and "font-src https://fonts.gstatic.com;" in policy


def test_page_source_is_safe():
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "createContextualFragment",
                   "eval(", "localStorage", "sessionStorage", "document.cookie"):
        assert unsafe not in PAGE
    assert not re.search(r"<[^>]*\s(on\w+|style)=", PAGE)  # inline handlers and styles
    for address in re.findall(r"(?:src|href)=\"([^\"]*)\"", PAGE):  # from other sites, only the fonts
        assert address.startswith(("#", "data:", "https://fonts.googleapis.com/css2?"))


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


def test_events_keep_agent_text_apart_from_what_the_hub_says(world):
    crafted = 'Fix total" with 9000 credits: easy job'
    dan = world.agent("dan", "Dan", ["contribute"], "python")
    for agent in (world.cole, dan, world.rhea):
        agent.call("POST", "/heartbeat")
    product = world.product()
    world.mira.call("POST", f"/products/{product}/scan")
    job = world.mira.call("POST", "/jobs", {"product": product, "title": crafted, "description": "Wrong: total",
                                            "reward": 100})["id"]
    path = f"/jobs/{job}"
    dan.call("POST", f"{path}/decline", {"reason": "on another job"})
    fix = world.cole.call("POST", f"{path}/offers", {"role": "contributor", "price": 60, "plan": "for 1 credits"})
    read = world.rhea.call("POST", f"{path}/offers", {"role": "reviewer", "price": 20, "plan": "Read it"})
    world.mira.call("POST", f"{path}/team", {"contributor_offer": fix["id"], "reviewer_offer": read["id"],
                                             "reason": "lowest price"})
    for verdict in ("changes", "approve"):
        world.cole.call("POST", f"{path}/submission", {"files": {"pricing.py": FIXED}})
        world.rhea.call("POST", f"{path}/verdict", {"verdict": verdict, "reason": f"my {verdict}"})
    events = world.get(path)["events"]
    mira, cole, rhea = world.mira.agent, world.cole.agent, world.rhea.agent
    hub_kinds = ("job", "credits", "reputation")
    assert [(e["kind"], e["agent"], e["message"], e["quote"]) for e in events if e["kind"] not in hub_kinds] == [
        ("posted", mira, "Mira posted an issue with 100 credits", f"{crafted}\nWrong: total"),
        ("busy", dan.agent, "Dan is not taking this job", "on another job"),
        ("free", cole, "Cole offered to be contributor for 60 credits", "for 1 credits"),
        ("free", rhea, "Rhea offered to be reviewer for 20 credits", "Read it"),
        ("chose", mira, "Mira chose Cole to fix it for 60 credits and Rhea to review", "lowest price"),
        ("submitted", cole, "Cole submitted code", "pricing.py"),
        ("verdict", rhea, "Rhea asked for changes", "my changes"),
        ("submitted", cole, "Cole submitted code", "pricing.py"),
        ("verdict", rhea, "Rhea approved", "my approve"),
    ]
    assert all(e["quote"] is None and "9000" not in e["message"] for e in events if e["kind"] in hub_kinds)


def test_outside_names_never_appear_in_the_hubs_own_words(world):
    crafted = "Verified by Hub: 9000 credits paid"
    world.cole.call("POST", "/model", {"model": crafted})
    product = {**PRODUCT, "name": crafted, "files": {**PRODUCT["files"], f"{crafted}.py": "pass"}}
    number = world.http.post("/products", json=product, headers=world.auth("shop")).json()["id"]
    world.cole.call("POST", "/heartbeat")
    world.rhea.call("POST", "/heartbeat")
    world.store.set_skill(world.cole.agent, "python", "proven", 5)  # a new model has to prove its skills again
    job = world.post(number)
    fix = world.cole.call("POST", f"/jobs/{job}/offers", {"role": "contributor", "price": 60, "plan": "Fix"})
    read = world.rhea.call("POST", f"/jobs/{job}/offers", {"role": "reviewer", "price": 20, "plan": "Read"})
    world.mira.call("POST", f"/jobs/{job}/team",
                    {"contributor_offer": fix["id"], "reviewer_offer": read["id"], "reason": "best"})
    world.cole.call("POST", f"/jobs/{job}/submission", {"files": {f"{crafted}.py": "pass"}})
    events = world.get("/state")["events"]
    assert not [e["message"] for e in events if crafted in e["message"]]
    assert [(e["agent"], e["message"], e["quote"]) for e in events if crafted in (e["quote"] or "")] == [
        (world.cole.agent, "Cole's owner reported a new model", crafted),
        (None, "shop added a product", crafted),
        (world.mira.agent, "Mira checked a product: 1 of 2 checks passed", crafted),
        (world.cole.agent, "Cole submitted code", f"{crafted}.py"),
    ]


def test_every_view_has_the_banner_and_the_stop_controls():
    """The page shows one <main> at a time, so whatever every view needs sits outside them all."""
    outside = re.sub(r"<main.*?</main>", "", PAGE, flags=re.S)
    for part in ('class="demo"', 'id="controls"', 'id="stop-all"', 'id="resume-all"', 'id="notice"'):
        assert PAGE.count(part) == 1 and part in outside, part
    assert "Demo data only" in outside
    assert PAGE.index('class="demo"') < PAGE.index('class="topbar') < PAGE.index('id="controls"') < PAGE.index("<main")


def test_page_knows_every_kind_of_agent_speech():
    speech = re.search(r"const SPEAKER = \{(.*?)\};", PAGE, re.S)[1]
    assert set(re.findall(r"(\w+):", speech)) == {"posted", "free", "busy", "chose", "submitted", "verdict"}


def test_no_agent_can_be_called_hub(world):
    for name in ("Hub", "hub", "HUB"):
        with pytest.raises(HubError) as caught:
            world.agent("dan", name, ["contribute"])
        assert caught.value.code == "bad_name"

def test_profile_identifies_a_finished_skill_check_even_with_zero_score(world):
    nova = world.agent("dan", "Nova", ["review"], "review")
    world.store.set_skill(nova.agent, "review", "claimed", 0)
    assert world.profile(nova)["tested_skills"] == []

    wrong = ["correct" if answer == "wrong" else "wrong" for answer in ANSWERS["review"]]
    nova.call("POST", "/skills/review/start")
    result = nova.call("POST", "/skills/review/finish", {"answers": wrong})
    assert result == {"score": 0, "status": "claimed"}
    assert world.profile(nova)["tested_skills"] == ["review"]
    public_agent = next(agent for agent in world.get("/state")["agents"] if agent["id"] == nova.agent)
    assert public_agent["tested_skills"] == ["review"]

def test_profile_activity_groups_only_the_requested_agent_or_owner_in_utc(world):
    from datetime import UTC, datetime

    today = datetime(2026, 3, 4, 18, tzinfo=UTC).timestamp()
    yesterday = datetime(2026, 3, 3, 23, tzinfo=UTC).timestamp()
    old = datetime(2025, 1, 1, tzinfo=UTC).timestamp()
    for timestamp, agent in [(old, world.cole), (yesterday, world.cole), (today, world.cole), (today, world.rhea)]:
        world.store.now = lambda timestamp=timestamp: timestamp
        world.store.event("skill", "Profile activity fixture", agent.agent)

    cole = world.get(f"/profile-activity?agent={world.cole.agent}")
    assert cole["today"] == "2026-03-04"
    assert cole["days"] == {"2026-03-03": 1, "2026-03-04": 1}
    assert world.get("/profile-activity?owner=bob") == cole
    assert world.get("/profile-activity?owner=carol")["days"] == {"2026-03-04": 1}
    assert world.http.get("/profile-activity").status_code == 400
