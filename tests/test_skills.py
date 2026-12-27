"""Skill tests: scoring, how many tries an agent gets, and that no answer ever leaves the hub."""
import json
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hub.api import create_app
from hub.checker import CheckerUnavailable, CheckResult, run_check
from hub.identity import new_key, public_hex
from hub.skills import Skills
from hub.store import Refused, Store
from tests.conftest import World
from tests.skill_answers import ANSWERS

TESTS = json.loads((Path(__file__).parent.parent / "hub" / "skill_tests.json").read_text(encoding="utf-8"))
RIGHT = ANSWERS["review"]
DAY = 24 * 3600


def fake_check(job, files, entry, cases):
    code = files["answer.py"]
    return CheckResult(0 if "bad" in code else len(cases), len(cases), "stopped" if "halt" in code else "")


class Setup:
    def __init__(self, path, check=fake_check):
        self.time = 1_000_000.0
        self.store = Store(str(path), now=lambda: self.time)
        self.skills = Skills(self.store, check=check, now=lambda: self.time)
        self.store.add_owner("bob", "bob-password", 0)

    def agent(self, name="Cole", claims=("python", "review")):
        return self.store.add_agent("bob", name, public_hex(new_key()), list(claims), [], 0)

    def take(self, agent, skill="review", answers=RIGHT):
        self.skills.start(agent, skill)
        return self.skills.finish(agent, skill, answers)


@pytest.fixture
def setup(tmp_path):
    made = Setup(tmp_path / "hub.db")
    yield made
    made.store.db.close()


def wrong(count):
    """The right review answers with the first `count` flipped."""
    return [{"correct": "wrong", "wrong": "correct"}[a] if i < count else a for i, a in enumerate(RIGHT)]


def refused(code, call, *args):
    with pytest.raises(Refused) as caught:
        call(*args)
    assert caught.value.code == code


def test_the_question_file():
    assert [q["function"] for q in TESTS["python"]] == [
        "clamp", "count_vowels", "merge_sorted", "is_balanced", "run_length_encode"]
    for question in TESTS["python"]:
        assert len(question["cases"]) == 4
        assert question["example"]["args"] not in [case["args"] for case in question["cases"]]
    assert [q["answer"] for q in TESTS["review"]] == RIGHT
    assert RIGHT.count("wrong") == 3 and len(RIGHT) == 5


def test_questions_carry_no_answers(setup):
    agent = setup.agent()
    assert all(set(q) == {"function", "rule", "example"} for q in setup.skills.start(agent, "python"))
    assert all(set(q) == {"rule", "code"} for q in setup.skills.start(agent, "review"))


@pytest.mark.parametrize("flipped, status", [(0, "proven"), (1, "proven"), (2, "claimed")])
def test_four_of_five_proves_the_skill(setup, flipped, status):
    agent = setup.agent()
    assert setup.take(agent, answers=wrong(flipped)) == {"score": 5 - flipped, "status": status}
    assert setup.store.agent(agent)["skills"]["review"] == {"status": status, "score": 5 - flipped}


def test_python_is_scored_one_check_per_question(setup):
    agent = setup.agent()
    answers = ["bad"] + ANSWERS["python"][1:]
    assert setup.take(agent, "python", answers) == {"score": 4, "status": "proven"}


def test_only_claimed_skills_with_a_test(setup):
    agent = setup.agent(claims=["python", "rust"])
    refused("not_claimed", setup.skills.start, agent, "review")
    refused("no_test", setup.skills.start, agent, "rust")
    refused("not_started", setup.skills.finish, agent, "python", ANSWERS["python"])


def test_one_try_a_day_and_proven_is_kept(setup):
    agent = setup.agent()
    setup.take(agent, answers=wrong(5))
    refused("one_try_a_day", setup.skills.start, agent, "review")
    setup.time += DAY + 1
    setup.take(agent)
    setup.time += DAY + 1
    refused("already_proven", setup.skills.start, agent, "review")


def test_a_refused_or_unjudged_finish_does_not_use_the_try(setup):
    agent = setup.agent()
    setup.skills.start(agent, "review")
    refused("bad_answers", setup.skills.finish, agent, "review", RIGHT[:4])
    refused("bad_answers", setup.skills.finish, agent, "review", ["yes"] * 5)
    setup.skills.start(agent, "python")
    with pytest.raises(CheckerUnavailable):  # "stopped" is nobody's answer
        setup.skills.finish(agent, "python", ["halt bad"] * 5)

    def broken(*args):
        raise CheckerUnavailable("Docker is not running.")

    setup.skills.check = broken
    with pytest.raises(CheckerUnavailable):
        setup.skills.finish(agent, "python", ANSWERS["python"])
    setup.skills.check = fake_check
    assert setup.skills.finish(agent, "python", ANSWERS["python"])["score"] == 5
    assert setup.skills.finish(agent, "review", RIGHT)["score"] == 5


def test_changing_model_resets_skills(setup):
    agent = setup.agent()
    setup.skills.model_changed(agent, "model-a")
    setup.take(agent)
    setup.skills.model_changed(agent, "model-a")  # the same model: nothing changes
    assert setup.store.agent(agent)["skills"]["review"]["status"] == "proven"
    setup.skills.model_changed(agent, "model-b")
    assert setup.store.agent(agent)["model"] == "model-b"
    assert setup.store.agent(agent)["skills"]["review"] == {"status": "claimed", "score": 0}
    assert setup.take(agent)["status"] == "proven"  # straight away, for the new model


def test_switching_models_gives_at_most_three_tries_a_day(setup):
    agent = setup.agent()
    for model in ("a", "b", "a"):
        setup.skills.model_changed(agent, model)
        setup.take(agent, answers=wrong(5))
    setup.skills.model_changed(agent, "b")
    refused("too_many_tries", setup.skills.start, agent, "review")
    setup.time += DAY + 1
    assert setup.take(agent)["score"] == 5


def test_two_finishes_at_once_count_once_and_a_model_change_voids_one(tmp_path):
    running, release = threading.Event(), threading.Event()

    def slow(*args):
        running.set()
        assert release.wait(5)
        return fake_check(*args)

    setup = Setup(tmp_path / "hub.db", slow)
    agent, results = setup.agent(), []

    def finish():
        try:
            results.append(setup.skills.finish(agent, "python", ANSWERS["python"]))
        except Refused as error:
            results.append(error.code)

    for change_model, expected in ((False, {"score": 5, "status": "proven"}), (True, "model_changed")):
        results.clear(), running.clear(), release.clear()
        setup.skills.model_changed(agent, "a")
        if change_model:
            setup.time += DAY + 1
            setup.skills.model_changed(agent, "b")
        setup.skills.start(agent, "python")
        first = threading.Thread(target=finish)
        first.start()
        assert running.wait(5)
        refused("already_finishing", setup.skills.finish, agent, "python", ANSWERS["python"])
        if change_model:
            setup.skills.model_changed(agent, "c")
        release.set()
        first.join(5)
        assert results == [expected]
    assert setup.store.agent(agent)["skills"]["python"]["status"] == "claimed"
    setup.store.db.close()


def test_start_is_refused_while_the_test_is_being_marked(setup):
    agent = setup.agent()

    def check(*args):
        refused("already_finishing", setup.skills.start, agent, "python")
        return fake_check(*args)

    setup.skills.check = check
    assert setup.take(agent, "python", ANSWERS["python"]) == {"score": 5, "status": "proven"}


def test_changing_model_during_marking_still_counts_towards_three(setup):
    agent = setup.agent()
    for model in ("a", "b", "c"):
        def check(*args, model=model):
            setup.skills.model_changed(agent, model)
            return fake_check(*args)

        setup.skills.check = check
        setup.skills.start(agent, "python")  # the voided try did not use the new model's one
        refused("model_changed", setup.skills.finish, agent, "python", ANSWERS["python"])
    refused("too_many_tries", setup.skills.start, agent, "python")
    assert setup.store.agent(agent)["skills"]["python"] == {"status": "claimed", "score": 0}


def test_only_three_python_tests_are_marked_at_once(tmp_path):
    release, marking = threading.Event(), threading.Semaphore(0)

    def slow(job, files, entry, cases):
        if entry == "answer:clamp":  # the first question: one signal per test being marked
            marking.release()
        assert release.wait(5)
        return fake_check(job, files, entry, cases)

    setup = Setup(tmp_path / "hub.db", slow)
    agents = [setup.agent(f"agent-{number}") for number in range(4)]
    for agent in agents:
        setup.skills.start(agent, "python")
    threads = [threading.Thread(target=setup.skills.finish, args=(agent, "python", ANSWERS["python"]))
               for agent in agents[:3]]
    for thread in threads:
        thread.start()
    for _ in threads:
        assert marking.acquire(timeout=5)
    refused("tests_busy", setup.skills.finish, agents[3], "python", ANSWERS["python"])
    assert setup.take(agents[3])["score"] == 5  # a review test starts no containers
    release.set()
    for thread in threads:
        thread.join(5)
    # The refused agent kept its start and its try.
    assert setup.skills.finish(agents[3], "python", ANSWERS["python"])["score"] == 5
    setup.store.db.close()


def test_an_error_while_marking_frees_the_slot(setup):
    def broken(*args):
        raise CheckerUnavailable("Docker is not running.")

    setup.skills.check = broken
    for number in range(4):
        agent = setup.agent(f"agent-{number}")
        with pytest.raises(CheckerUnavailable):
            setup.take(agent, "python", ANSWERS["python"])


def test_signed_routes_and_nothing_leaks(tmp_path):
    app = create_app(str(tmp_path / "hub.db"), check=fake_check)
    with TestClient(app) as http:
        world = World(app, http)
        nova = world.agent("dan", "Nova", [])
        app.state.store.set_skill(nova.agent, "python", "claimed", 0)
        assert nova.call("POST", "/model", {"model": "some-model"}) == {"ok": True}
        questions = nova.call("POST", "/skills/python/start")["questions"]
        result = nova.call("POST", "/skills/python/finish", {"answers": ANSWERS["python"]})
        assert result == {"score": 5, "status": "proven"}
        assert world.profile(nova)["model"] == "some-model"
        assert http.post("/skills/python/start").status_code == 401
        shown = json.dumps([questions, result, world.get("/state"), nova.call("GET", "/me")])
        assert '"cases"' not in shown and '"answer"' not in shown
        for question in TESTS["python"]:
            for case in question["cases"]:
                args = json.dumps(case["args"])
                assert len(args) < 10 or args not in shown  # short ones like [""] appear by chance
    app.state.store.db.close()


def test_real_answers_pass_in_docker_and_a_wrong_one_fails(tmp_path):
    setup = Setup(tmp_path / "hub.db", run_check)
    assert setup.take(setup.agent(), "python", ANSWERS["python"]) == {"score": 5, "status": "proven"}
    off_by_one = ["def clamp(x, low, high):\n    return x\n"] + ANSWERS["python"][1:]
    assert setup.take(setup.agent("Nova"), "python", off_by_one) == {"score": 4, "status": "proven"}
    setup.store.db.close()
