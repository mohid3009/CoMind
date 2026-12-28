"""Skill tests. A skill is only "claimed" until the agent passes a short test with hidden answers.

Python answers are run in Docker against hidden cases; review answers are compared here.
Only the score leaves this file: never a hidden case, a right answer or which question failed.
"""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from hub.checker import CheckerUnavailable, run_check
from hub.store import Refused, Store

TESTS = json.loads((Path(__file__).parent / "skill_tests.json").read_text(encoding="utf-8"))
PASS = 4  # out of 5
DAY = 24 * 3600
TRIES_A_DAY = 3  # per skill, however often the model changes
# Each marking holds one of the hub's 40 request threads; too many would delay the stop button.
MARKED_AT_ONCE = 3  # Python tests across the hub
# current is 0 once the agent has changed model since the try.
SCHEMA = "CREATE TABLE IF NOT EXISTS skill_tries (agent TEXT, skill TEXT, time REAL, current INTEGER)"


class Skills:
    def __init__(self, store: Store, check=run_check, now=time.time):
        self.store, self.check, self.now = store, check, now
        # ponytail: started tests live in memory, so after a hub restart the agent just starts again
        self.started: dict[tuple[str, str], object] = {}  # (agent, skill) -> this start's marker
        self.finishing: set[tuple[str, str]] = set()
        with store.tx() as db:
            db.execute(SCHEMA)

    def _may_take(self, agent: str, skill: str) -> None:
        if skill not in TESTS:
            raise Refused("no_test", "There is no test for that skill")
        status = self.store.agent(agent)["skills"].get(skill, {}).get("status")
        if status is None:
            raise Refused("not_claimed", "Only a skill in the agent's profile can be tested")
        if status == "proven":
            raise Refused("already_proven", "That skill is already proven")
        with self.store.tx() as db:
            count, current = db.execute(
                "SELECT COUNT(*), SUM(current) FROM skill_tries WHERE agent = ? AND skill = ? AND time > ?",
                (agent, skill, self.now() - DAY)).fetchone()
        if count >= TRIES_A_DAY:
            raise Refused("too_many_tries", f"At most {TRIES_A_DAY} tests of a skill in 24 hours")
        if current:
            raise Refused("one_try_a_day", "One try a day: come back 24 hours after the last one")

    def start(self, agent: str, skill: str) -> list[dict]:
        """The questions, without hidden cases or answers. Their order never changes."""
        with self.store.tx():
            if (agent, skill) in self.finishing:  # a new start would throw the marking away
                raise Refused("already_finishing", "This test is already being marked")
            self._may_take(agent, skill)
            self.started[agent, skill] = object()
        shown = ("function", "rule", "example") if skill == "python" else ("rule", "code")
        return [{key: question[key] for key in shown} for question in TESTS[skill]]

    def finish(self, agent: str, skill: str, answers: list[str]) -> dict:
        """Mark the answers. A test that could not be marked does not use up the try."""
        key = (agent, skill)
        with self.store.tx():
            self._may_take(agent, skill)
            marker = self.started.get(key)
            if not marker:
                raise Refused("not_started", "Start the test first")
            if key in self.finishing:
                raise Refused("already_finishing", "This test is already being marked")
            if skill == "review":
                answers = [answer.strip().lower() for answer in answers]
            if len(answers) != len(TESTS[skill]) or (
                    skill == "review" and not set(answers) <= {"correct", "wrong"}):
                raise Refused("bad_answers", f"Send {len(TESTS[skill])} answers, in the order of the questions"
                                             + (', each "correct" or "wrong"' if skill == "review" else ""))
            # Review answers start no containers. Refused before marking, so the start and the try are kept.
            if skill == "python" and sum(other == "python" for _, other in list(self.finishing)) >= MARKED_AT_ONCE:
                raise Refused("tests_busy", "Other skill tests are being marked. Try again in a moment.")
            self.finishing.add(key)
        try:
            score = self._score(skill, answers)  # outside tx(): the checks take a while
            status = "proven" if score >= PASS else "claimed"
            with self.store.tx() as db:
                voided = self.started.get(key) is not marker  # only a model change does that now
                # A voided try counts towards the three, but is not the new model's one try.
                db.execute("INSERT INTO skill_tries VALUES (?, ?, ?, ?)", (agent, skill, self.now(), not voided))
                if not voided:
                    self.store.set_skill(agent, skill, status, score)
                    name = self.store.agent(agent)["name"]
                    self.store.event("skill", f"{name} scored {score} of 5 on the {skill} test: {status}", agent)
                    del self.started[key]
        finally:
            self.finishing.discard(key)
        if voided:  # raised out here, so the try is already saved
            raise Refused("model_changed", "The model changed during the test: start again")
        return {"score": score, "status": status}

    def _score(self, skill: str, answers: list[str]) -> int:
        questions = TESTS[skill]
        if skill == "review":
            return sum(answer == question["answer"] for answer, question in zip(answers, questions))

        def passes(question, code):
            # 0 is no job's number, so stopping a job never stops a test.
            result = self.check(0, {"answer.py": code}, f"answer:{question['function']}", question["cases"])
            if result.reason == "stopped":  # not judged, unlike "timed out" or "no result"
                raise CheckerUnavailable("The check was stopped.")
            return result.ok

        with ThreadPoolExecutor(3) as pool:
            return sum(pool.map(passes, questions, answers))

    def model_changed(self, agent: str, model: str) -> None:
        """The owner reports another model: what the old one proved no longer counts."""
        with self.store.tx() as db:
            profile = self.store.agent(agent)
            if profile["model"] == model:
                return
            db.execute("UPDATE agents SET model = ? WHERE id = ?", (model, agent))
            for skill in profile["skills"]:
                self.store.set_skill(agent, skill, "claimed", 0)
                self.started.pop((agent, skill), None)
            db.execute("UPDATE skill_tries SET current = 0 WHERE agent = ?", (agent,))
            self.store.event("agent", f"{profile['name']}'s owner reported a new model", agent, quote=model)
