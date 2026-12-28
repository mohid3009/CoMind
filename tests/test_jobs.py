"""Rules of a job: tagging, payment, deadlines. A fake check stands in for Docker, except at the end."""
import json
import secrets
import threading
from pathlib import Path

import pytest

from hub import checker
from hub.checker import CheckerUnavailable, CheckResult
from hub.jobs import Jobs, reputation_gain
from hub.store import Refused, Store

BUGGY = "def f(x): pass  # buggy"
FIXED = "def f(x): pass  # FIXED"
PRODUCT = {
    "name": "Shop", "rules": "Return the right total.", "skill": "python",
    "files": {"pricing.py": BUGGY}, "entry": "pricing:f",
    "public_cases": [{"args": ["easy"], "expected": 1}, {"args": ["public-bug"], "expected": 2}],
    "hidden_cases": [{"args": ["secret-bug"], "expected": 987654}],
}


def fake_check(job, files, entry, cases):
    """Fixed code passes everything; other code passes only the "easy" cases."""
    passed = sum("FIXED" in files["pricing.py"] or case["args"] == ["easy"] for case in cases)
    return CheckResult(passed, len(cases), f"{passed} of {len(cases)} checks passed")


class World:
    def __init__(self, check=fake_check):
        self.time = 1000.0
        self.store = Store(":memory:", now=lambda: self.time)
        self.jobs = Jobs(self.store, check=check, now=lambda: self.time)
        for owner in ("shop", "bob", "carol", "dan"):
            self.store.add_owner(owner, "pw", 1000)
        self.mira = self.agent("shop", "Mira", ["post"])
        self.cole = self.agent("bob", "Cole", ["contribute"], "python")
        self.rhea = self.agent("carol", "Rhea", ["review"], "review")
        self.product = self.jobs.add_product("shop", PRODUCT)

    def agent(self, owner, name, actions, *proven, limit=500):
        new = self.store.add_agent(owner, name, secrets.token_hex(32), [], actions, limit)
        for skill in proven:
            self.store.set_skill(new, skill, "proven", 5)
        return new

    def post(self, reward=100):
        self.jobs.scan(self.mira, self.product)
        return self.jobs.post(self.mira, self.product, "Wrong total", "The discount is wrong", reward)

    def matched(self, reward=100, price=60):
        for agent in (self.cole, self.rhea):
            self.jobs.heartbeat(agent)
        job = self.post(reward)
        first = self.jobs.offer(self.cole, job, "contributor", price, "Fix it")
        second = self.jobs.offer(self.rhea, job, "reviewer", reward * 20 // 100, "Review it")
        self.jobs.choose(self.mira, job, first, second, "best offers")
        return job

    def submitted(self, code=FIXED, **kwargs):
        job = self.matched(**kwargs)
        self.jobs.submit(self.cole, job, {"pricing.py": code})
        return job

    def finish(self, code, verdict):
        job = self.submitted(code)
        assert self.jobs.verdict(self.rhea, job, verdict, "because") is True
        self.jobs.settle(job)
        return job

    def change(self, owner):
        return self.store.balance(f"owner:{owner}") - 1000

    def reputation(self, agent):
        return self.store.agent(agent)["reputation"]

    def stage(self, job):
        return self.jobs.get(job)["stage"]

    def assert_balanced(self):
        # "granted" is negative, so this is balances + locked + destroyed == granted.
        assert self.store.db.execute("SELECT SUM(amount) FROM balances").fetchone()[0] == 0
        for job in self.jobs.list():
            if job["stage"] in ("paid", "failed", "expired"):
                assert self.store.balance(f"locked:{job['id']}") == 0


@pytest.fixture
def world():
    built = World()
    yield built
    built.assert_balanced()


def refused(code, call, *args):
    with pytest.raises(Refused) as caught:
        call(*args)
    assert caught.value.code == code


def test_successful_payment(world):
    job = world.finish(FIXED, "approve")
    assert world.stage(job) == "paid"
    assert [world.change(o) for o in ("bob", "carol", "shop")] == [60, 20, -85]
    assert world.store.balance("destroyed") == 5
    assert (world.reputation(world.cole), world.reputation(world.rhea)) == (10, 5)
    assert world.jobs.get(job)["check"] == {"passed": 3, "total": 3, "reason": "3 of 3 checks passed"}


def test_failed_payment(world):
    job = world.finish(BUGGY, "reject")
    assert world.stage(job) == "failed"
    assert [world.change(o) for o in ("bob", "carol", "shop")] == [-10, 20, -25]
    assert world.store.balance("destroyed") == 15
    assert (world.reputation(world.cole), world.reputation(world.rhea)) == (-25, 5)


def test_wrong_approval(world):
    world.finish(BUGGY, "approve")
    assert (world.reputation(world.cole), world.reputation(world.rhea)) == (-25, -15)
    assert world.change("carol") == 0
    assert world.change("shop") == -5


def test_credits_always_balance(world):
    job = world.matched()
    assert world.store.balance(f"locked:{job}") == 110
    world.assert_balanced()


def test_repeat_gain():
    assert [reputation_gain(10, n, 100) for n in range(5)] == [10, 5, 2, 1, 0]


def test_small_job_gain():
    assert reputation_gain(10, 0, 49) == 0


def test_repeat_jobs_between_owners_earn_less(world):
    world.finish(FIXED, "approve")
    second = world.jobs.add_product("shop", PRODUCT)
    world.product = second
    world.finish(FIXED, "approve")
    assert (world.reputation(world.cole), world.reputation(world.rhea)) == (15, 7)


def test_five_paid_jobs_earn_less_each_time(world):
    for _ in range(5):
        world.product = world.jobs.add_product("shop", PRODUCT)
        world.finish(FIXED, "approve")
    assert (world.reputation(world.cole), world.reputation(world.rhea)) == (18, 8)


def test_swapping_roles_earns_no_extra(world):
    world.finish(FIXED, "approve")
    # Now bob owns the product and the shop's agent does the work.
    world.mira = world.agent("bob", "Bea", ["post"])
    world.cole = world.agent("shop", "Sam", ["contribute"], "python")
    world.rhea = world.agent("dan", "Dee", ["review"], "review")
    world.product = world.jobs.add_product("bob", PRODUCT)
    world.finish(FIXED, "approve")
    assert world.reputation(world.cole) == 5


@pytest.mark.parametrize("reason", ["timed out", "no result", "stopped"])
def test_unfinished_scan_is_not_remembered(world, reason):
    world.jobs.check = lambda number, files, entry, cases: CheckResult(0, len(cases), reason)
    refused("scan_incomplete", world.jobs.scan, world.mira, world.product)
    refused("scan_first", world.jobs.post, world.mira, world.product, "t", "d", 100)
    world.jobs.check = fake_check
    assert world.jobs.scan(world.mira, world.product)["passed"] == 1


def test_scan_hides_hidden_cases(world):
    result = world.jobs.scan(world.mira, world.product)
    assert result == {"passed": 1, "total": 3, "failing_public": [PRODUCT["public_cases"][1]]}
    refused("not_your_product", world.jobs.scan, world.cole, world.product)


def test_post_needs_failing_scan(world):
    post = world.jobs.post
    refused("scan_first", post, world.mira, world.product, "t", "d", 100)
    clean = world.jobs.add_product("shop", {**PRODUCT, "files": {"pricing.py": FIXED}})
    world.jobs.scan(world.mira, clean)
    refused("nothing_to_fix", post, world.mira, clean, "t", "d", 100)
    world.post()
    refused("already_open", post, world.mira, world.product, "t", "d", 100)


def test_bad_product_and_reward(world):
    for bad in ({}, {**PRODUCT, "files": {"pricing.py": "x" * 70000}}, {**PRODUCT, "entry": "other:f"},
                {**PRODUCT, "hidden_cases": []}, {**PRODUCT, "public_cases": [{"args": 1}]}):
        refused("bad_product", world.jobs.add_product, "shop", bad)
    world.jobs.scan(world.mira, world.product)
    for reward in (9, 10.5, True):
        refused("bad_reward", world.jobs.post, world.mira, world.product, "t", "d", reward)


def test_numbers_that_json_cannot_hold_are_refused(world):
    for bad in (float("nan"), float("inf"), float("-inf")):
        for change in ({"public_cases": [{"args": [bad], "expected": 1}]},
                       {"hidden_cases": [{"args": [], "expected": {"total": bad}}]}):
            refused("bad_product", world.jobs.add_product, "shop", {**PRODUCT, **change})


def test_tags_only_relevant(world):
    offline = world.agent("dan", "Offline", ["contribute"], "python")
    claimed = world.agent("dan", "Claimed", ["contribute"])
    world.store.set_skill(claimed, "python", "claimed", 0)
    wrong = world.agent("dan", "Wrong", ["post"], "python")
    stopped = world.agent("dan", "Stopped", ["contribute"], "python")
    world.store.set_stopped(stopped, True)
    suspended = world.agent("dan", "Suspended", ["contribute"], "python")
    world.store.change_reputation(suspended, -50, None, "test")
    insider = world.agent("shop", "Insider", ["contribute"], "python")
    for agent in (world.cole, world.rhea, claimed, wrong, stopped, suspended, insider, offline):
        world.jobs.heartbeat(agent)
    world.time += 16  # everyone goes offline
    for agent in (world.cole, world.rhea, claimed, wrong, stopped, suspended, insider):
        world.jobs.heartbeat(agent)
    job = world.post()
    assert [(t["name"], t["role"]) for t in world.jobs.get(job)["tags"]] == [
        ("Cole", "contributor"), ("Rhea", "reviewer")]


def test_late_agent_is_tagged(world):
    job = world.post()
    assert world.jobs.get(job)["tags"] == []
    first = world.jobs.heartbeat(world.cole)
    assert [(t["job"], t["role"], t["max_price"], t["deposit"]) for t in first] == [(job, "contributor", 80, 10)]
    assert world.jobs.heartbeat(world.cole) == first
    assert len(world.jobs.get(job)["tags"]) == 1
    world.jobs.decline(world.cole, job, "busy")
    assert world.jobs.heartbeat(world.cole) == []
    assert world.jobs.get(job)["tags"][0]["reply"] == "busy: busy"
    refused("already_replied", world.jobs.offer, world.cole, job, "contributor", 60, "plan")


def test_untagged_offer_refused(world):
    job = world.post()
    refused("not_tagged", world.jobs.offer, world.cole, job, "contributor", 60, "plan")
    refused("not_tagged", world.jobs.decline, world.cole, job, "busy")


def test_paid_fix_updates_product(world):
    job = world.finish(BUGGY + " still", "reject")
    assert world.jobs.get(job)["files"]["pricing.py"] == BUGGY
    job = world.finish(FIXED, "approve")
    assert world.jobs.get(job)["files"]["pricing.py"] == FIXED
    refused("nothing_to_fix", world.post)


def test_same_owner_refused(world):
    insider = world.agent("shop", "Insider", ["contribute", "review"], "python", "review")
    both = world.agent("bob", "Both", ["review"], "review")
    for agent in (world.cole, world.rhea, both):
        world.jobs.heartbeat(agent)
    job = world.post()
    # product owner and contributor, then product owner and reviewer
    refused("same_owner", world.jobs.offer, insider, job, "contributor", 60, "plan")
    refused("same_owner", world.jobs.offer, insider, job, "reviewer", 20, "plan")
    # contributor and reviewer
    first = world.jobs.offer(world.cole, job, "contributor", 60, "plan")
    second = world.jobs.offer(both, job, "reviewer", 20, "plan")
    refused("same_owner", world.jobs.choose, world.mira, job, first, second, "why")


def test_permissions(world):
    world.jobs.scan(world.mira, world.product)
    refused("not_allowed", world.jobs.scan, world.agent("shop", "Helper", ["contribute"]), world.product)
    poor = world.agent("shop", "Poor", ["post"], limit=104)
    refused("over_limit", world.jobs.post, poor, world.product, "t", "d", 100)
    cheap = world.agent("dan", "Cheap", ["contribute"], "python", limit=9)
    for agent in (cheap, world.cole, world.rhea):
        world.jobs.heartbeat(agent)
    job = world.post()
    offer = world.jobs.offer
    refused("over_limit", offer, cheap, job, "contributor", 60, "plan")
    refused("bad_price", offer, world.cole, job, "contributor", 81, "plan")
    refused("bad_price", offer, world.rhea, job, "reviewer", 19, "plan")
    refused("not_tagged", offer, world.cole, job, "reviewer", 20, "plan")  # no review skill
    first = offer(world.cole, job, "contributor", 80, "plan")
    second = offer(world.rhea, job, "reviewer", 20, "plan")
    refused("not_maintainer", world.jobs.choose, world.cole, job, first, second, "why")
    refused("bad_offer", world.jobs.choose, world.mira, job, second, first, "why")
    world.jobs.choose(world.mira, job, first, second, "why")
    submit = world.jobs.submit
    refused("not_assigned", submit, world.rhea, job, {"pricing.py": FIXED})
    refused("bad_files", submit, world.cole, job, {"other.py": FIXED})
    refused("bad_files", submit, world.cole, job, {"pricing.py": "x" * 65537})
    refused("bad_files", submit, world.cole, job, {})


def test_unassigned_verdict(world):
    job = world.submitted()
    mallory = world.agent("dan", "Mallory", ["review"], "review")
    refused("not_assigned", world.jobs.verdict, mallory, job, "approve", "trust me")
    assert world.reputation(mallory) == -10
    assert world.stage(job) == "submitted"


def test_one_revision_only(world):
    job = world.submitted()
    assert world.jobs.verdict(world.rhea, job, "changes", "tidy up") is False
    assert world.stage(job) == "changes"
    world.jobs.submit(world.cole, job, {"pricing.py": FIXED + " v2"})
    refused("no_revisions_left", world.jobs.verdict, world.rhea, job, "changes", "again")
    assert world.jobs.verdict(world.rhea, job, "approve", "good") is True
    world.jobs.settle(job)
    seen = world.jobs.get(job)
    assert [v["files"]["pricing.py"] for v in seen["submissions"]] == [FIXED, FIXED + " v2"]
    assert [v["verdict"] for v in seen["verdicts"]] == ["changes", "approve"]
    assert [p["amount"] for p in seen["payments"]][-4:] == [10, 60, 20, 20]


def test_two_verdicts_pay_once(world):
    job = world.submitted()
    results = []
    barrier = threading.Barrier(2)

    def send():
        barrier.wait()
        try:
            if world.jobs.verdict(world.rhea, job, "approve", "good"):
                world.jobs.settle(job)
            results.append("ok")
        except Refused as error:
            results.append(error.code)

    threads = [threading.Thread(target=send) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ["ok", "wrong_stage"]
    world.jobs.settle(job)
    assert world.change("bob") == 60


def test_only_one_check_at_a_time(world):
    job = world.submitted()
    world.jobs.verdict(world.rhea, job, "approve", "good")
    runs = []

    def check(*args):
        runs.append(1)
        world.jobs.settle(job)  # a second settle while this one is running does nothing
        assert world.jobs.checking() == []
        return fake_check(*args)

    world.jobs.check = check
    assert world.jobs.checking() == [job]
    world.jobs.settle(job)
    assert runs == [1] and world.stage(job) == "paid"


def test_stop_during_check(world):
    job = world.submitted()
    world.jobs.verdict(world.rhea, job, "approve", "good")

    def check(*args):
        world.jobs.freeze(world.cole)
        world.jobs.freeze(world.rhea)
        return fake_check(*args)

    world.jobs.check = check
    world.jobs.settle(job)
    assert world.jobs.get(job)["frozen"] and world.stage(job) == "checking"
    assert world.change("bob") == -10 and world.reputation(world.cole) == 0
    world.jobs.unfreeze(world.cole)
    assert world.jobs.get(job)["frozen"] and world.jobs.checking() == []
    world.jobs.unfreeze(world.rhea)
    assert world.jobs.checking() == [job]
    world.jobs.check = lambda *args: CheckResult(0, 3, "stopped")
    world.jobs.settle(job)
    assert world.stage(job) == "checking" and world.reputation(world.cole) == 0
    world.jobs.check = fake_check
    world.jobs.settle(job)
    assert world.stage(job) == "paid"


def test_freeze_pauses_the_deadline(world):
    job = world.matched()
    for _ in range(3):  # stopping and resuming again and again must not keep the job alive
        world.time += 250
        world.jobs.freeze(world.cole)
        world.time += 10_000
        world.jobs.expire()
        assert world.stage(job) == "matched"
        world.jobs.unfreeze(world.cole)
        world.jobs.expire()
    assert world.stage(job) == "failed" and world.reputation(world.cole) == -25


def test_pause_runs_from_the_first_freeze(world):
    job = world.matched()
    deadline = world.jobs.get(job)["deadline"]
    world.jobs.freeze(world.cole)
    world.time += 100
    world.jobs.freeze(None)
    world.jobs.freeze(world.cole)  # repeating a stop changes nothing
    world.time += 100
    world.jobs.unfreeze(world.cole)
    assert world.jobs.get(job)["frozen"]
    world.time += 100
    world.jobs.unfreeze(None)
    assert not world.jobs.get(job)["frozen"]
    assert world.jobs.get(job)["deadline"] == deadline + 300
    world.jobs.unfreeze(None)  # resuming what is not stopped adds no time
    assert world.jobs.get(job)["deadline"] == deadline + 300


def test_stop_everything_covers_new_work(world):
    job = world.matched()
    world.jobs.freeze(None)
    refused("frozen", world.jobs.submit, world.cole, job, {"pricing.py": FIXED})
    world.product = world.jobs.add_product("shop", PRODUCT)
    refused("stopped", world.post)
    world.time += 10_000
    world.jobs.expire()
    assert world.stage(job) == "matched"
    world.jobs.freeze(world.cole)
    world.jobs.unfreeze(None)
    assert world.jobs.get(job)["frozen"]  # Cole is still stopped
    world.post()
    world.jobs.unfreeze(world.cole)
    assert not world.jobs.get(job)["frozen"]


def test_stop_everything_blocks_offers_choosing_and_tags(world):
    for agent in (world.cole, world.rhea):
        world.jobs.heartbeat(agent)
    job = world.post()
    first = world.jobs.offer(world.cole, job, "contributor", 60, "Fix it")
    second = world.jobs.offer(world.rhea, job, "reviewer", 20, "Review it")
    world.jobs.freeze(None)
    refused("stopped", world.jobs.offer, world.rhea, job, "reviewer", 20, "again")
    refused("stopped", world.jobs.choose, world.mira, job, first, second, "why")
    late = world.agent("dan", "Late", ["contribute"], "python")
    assert world.jobs.heartbeat(late) == [] and len(world.jobs.get(job)["tags"]) == 2
    assert world.jobs.get(job)["frozen"]
    world.jobs.unfreeze(None)
    assert [tag["job"] for tag in world.jobs.heartbeat(late)] == [job]


def test_stop_everything_holds_checking_jobs(world):
    job = world.submitted()
    world.jobs.verdict(world.rhea, job, "approve", "good")
    world.jobs.freeze(None)
    assert world.jobs.checking() == []
    world.jobs.settle(job)
    assert world.stage(job) == "checking"
    world.jobs.unfreeze(None)
    assert world.jobs.checking() == [job]


def test_text_that_is_not_utf8_is_refused(world):
    bad = "\ud800"
    case = {"args": [bad], "expected": 1}
    for change in ({"name": bad}, {"rules": bad}, {"skill": bad}, {"files": {"pricing.py": bad}},
                   {"files": {"pricing.py": "x", bad: "x"}}, {"public_cases": [case]},
                   {"hidden_cases": [{"args": [], "expected": {bad: 1}}]}):
        refused("bad_product", world.jobs.add_product, "shop", {**PRODUCT, **change})
    job = world.matched()
    refused("bad_files", world.jobs.submit, world.cole, job, {"pricing.py": bad})
    refused("bad_files", world.jobs.submit, world.cole, job, {bad: "x"})
    json.dumps(world.jobs.list(), ensure_ascii=False).encode()


def test_failed_jobs_count_as_repeats(world):
    world.finish(BUGGY, "reject")
    assert world.reputation(world.rhea) == 5
    world.finish(FIXED, "approve")
    assert (world.reputation(world.cole), world.reputation(world.rhea)) == (-25 + 5, 5 + 2)


def test_five_paid_jobs_shrink_the_gain(world):
    gains = []
    for _ in range(5):
        world.product = world.jobs.add_product("shop", PRODUCT)
        before = world.reputation(world.cole)
        world.finish(FIXED, "approve")
        gains.append(world.reputation(world.cole) - before)
    assert gains == [10, 5, 2, 1, 0]


def test_scan_is_remembered_until_the_code_changes(world):
    runs = []

    def check(*args):
        runs.append(1)
        return fake_check(*args)

    world.jobs.check = check
    first = world.jobs.scan(world.mira, world.product)
    containers = len(runs)
    assert world.jobs.scan(world.mira, world.product) == first and len(runs) == containers
    assert first == {"passed": 1, "total": 3, "failing_public": [PRODUCT["public_cases"][1]]}
    refused("not_your_product", world.jobs.scan, world.cole, world.product)
    world.finish(FIXED, "approve")
    before = len(runs)
    assert world.jobs.scan(world.mira, world.product) == {"passed": 3, "total": 3, "failing_public": []}
    assert len(runs) > before


def test_deadlines():
    def late(world):
        world.time += 601
        world.jobs.expire()
        world.assert_balanced()

    world = World()  # nobody chosen: reward back, not the fee
    job = world.post()
    late(world)
    assert world.stage(job) == "expired" and world.change("shop") == -5

    for revision in (False, True):  # nothing submitted, or the revision abandoned
        world = World()
        job = world.matched()
        if revision:
            world.jobs.submit(world.cole, job, {"pricing.py": FIXED})
            world.jobs.verdict(world.rhea, job, "changes", "tidy up")
        late(world)
        assert world.stage(job) == "failed"
        assert [world.change(o) for o in ("bob", "carol", "shop")] == [-10, 0, -5]
        assert (world.reputation(world.cole), world.reputation(world.rhea)) == (-25, 0)

    world = World()  # no verdict: the check runs, the reviewer gets nothing
    job = world.submitted()
    late(world)
    assert world.stage(job) == "checking" and world.jobs.checking() == [job]
    world.jobs.settle(job)
    assert world.stage(job) == "paid"
    assert [world.change(o) for o in ("bob", "carol", "shop")] == [60, 0, -65]
    assert world.reputation(world.rhea) == 0
    world.assert_balanced()


def test_checker_down(world):
    job = world.submitted()
    world.jobs.verdict(world.rhea, job, "approve", "good")

    def down(*args):
        raise CheckerUnavailable("Docker is not running.")

    world.jobs.check = down
    world.jobs.settle(job)
    world.jobs.settle(job)
    assert world.stage(job) == "checking" and world.reputation(world.cole) == 0
    messages = [e["message"] for e in world.store.events()]
    assert sum("Docker is not running." in m for m in messages) == 1
    world.jobs.check = fake_check
    world.jobs.settle(job)
    assert world.stage(job) == "paid"


def test_hidden_cases_private(world):
    job = world.finish(FIXED, "approve")
    public = json.dumps([world.jobs.get(job), world.jobs.list("python"), world.store.events()])
    assert "hidden_cases" not in public and "987654" not in public and "secret-bug" not in public
    assert world.jobs.list("cooking") == []


def docker_ready():
    try:
        checker._require_docker()
    except CheckerUnavailable:
        return False
    return True


@pytest.mark.skipif(not docker_ready(), reason="needs Docker and the python:3.12-slim image")
def test_real_shop_fix():
    shop = Path(__file__).parent.parent / "shop"
    product = json.loads((shop / "product.json").read_text(encoding="utf-8"))
    product["files"] = {name: (shop / name).read_text(encoding="utf-8") for name in product["files"]}
    fix = product["files"]["pricing.py"].replace(
        'sum(item["price"] for item in items) // 10', "total // 10").replace("return total", "return max(total, 0)")
    world = World(check=checker.run_check)
    world.product = world.jobs.add_product("shop", product)
    scan = world.jobs.scan(world.mira, world.product)
    assert scan["total"] == 8 and scan["passed"] < 8 and scan["failing_public"]
    job = world.finish(fix, "approve")
    assert world.stage(job) == "paid"
    assert world.jobs.get(job)["check"]["passed"] == 8
    world.assert_balanced()
