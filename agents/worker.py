"""The loop every agent runs: stay online, pass skill tests, answer tags and do assigned work.

A heartbeat goes out every second. Everything slow (model calls, tests) happens in a second thread, so the
agent stays online and stop() is quick. Used by the demo agents and the desktop app.
"""
import importlib
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from agents import brain as prompts
from agents.providers import ProviderError
from client import HubClient, HubError, load_or_create_key

FINISHED = ("paid", "failed", "expired")
SHOP = Path(__file__).parent.parent / "shop"
ANSWERS = {"python": prompts.CodeAnswers, "review": prompts.ReviewAnswers}


@dataclass
class Settings:
    role: str  # "maintainer", "contributor" or "reviewer"
    model: str
    price: int
    min_reward: int
    daily_limit: int


class Worker:
    beat = 1.0
    pause_after_error = 2.0
    retry_pause = 5.0  # between tries when the AI service is busy or unreachable
    retries = 3

    def __init__(self, client: HubClient, brain, settings: Settings, on_event: Callable[[str], None]):
        """brain is anything with ask(step, system, prompt, schema), such as the agents.brain module."""
        self.client, self.brain, self.settings, self.on_event = client, brain, settings, on_event
        self.role = importlib.import_module(f"agents.{settings.role}")
        self.paused = self.busy_job = False
        self.problem = None  # why the AI stopped working
        self.taken = {}  # job -> the day it was given to us. ponytail: forgotten on restart
        self.product = self.reward = None  # what a maintainer looks after,
        self.folder = SHOP  # and where the owner keeps its files
        self.scan_retries = 0
        self.first_seen = {}  # job -> when a maintainer first saw it open
        self._answers = {}  # prompt -> answer, so a retry never pays for the same question twice
        self._reported = False  # has the hub been told our model?
        self._tested = set()
        self._last = None
        self._stop = threading.Event()
        self._thread = None

    # --- what the owner controls ---

    def run(self) -> None:
        while not self._stop.is_set():
            wait = self.beat
            try:
                self.tick()
            except HubError as error:  # an outage, or this agent is stopped or suspended: wait it out
                self.say(error.message)
                wait = self.pause_after_error
            self._stop.wait(wait)

    def pause(self) -> None:
        self.paused = True

    def resume(self) -> None:
        self.paused = False

    def stop(self) -> None:
        self._stop.set()

    def carry_on(self, brain=None) -> None:
        """The owner fixed the key or the service: start working again, with a new brain if given."""
        if brain:
            model = getattr(brain, "model", self.settings.model)
            if model != self.settings.model:  # the hub puts skills back to claimed, so test them again
                self.settings = replace(self.settings, model=model)
                self._reported = False
                self._tested.clear()
            self._answers.clear()  # what the old brain said no longer counts
            self.brain = brain
        self.problem = self._last = None  # so that the same failure is shown again

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    @property
    def busy(self) -> bool:
        return self.busy_job

    # --- one beat ---

    def tick(self) -> None:
        tags = self.client.call("POST", "/heartbeat", {"paused": True} if self.paused else None)["tags"]
        if not (self._thread and self._thread.is_alive()):
            self._thread = threading.Thread(target=self._pass, args=(tags,), daemon=True)
            self._thread.start()

    def join(self) -> None:
        if self._thread:
            self._thread.join()

    def _pass(self, tags: list) -> None:
        try:
            if not self.problem:
                self._get_ready()
            me = self.client.call("GET", "/me")
            mine = [job["id"] for job in me["jobs"]
                    if job["role"] != "maintainer" and job["stage"] not in ("open", *FINISHED)]
            self.busy_job = bool(mine)
            for job in mine:
                self.taken.setdefault(job, self.today())
            for tag in tags:
                if not self.stopped:
                    try:
                        self.reply(tag)
                    except HubError as error:  # one refused reply must not hold up the work
                        self._hub_said(error)
            if not self.problem and not self.stopped:
                self.role.work(self, me)
                if not mine and not self.paused:
                    self._help_with_repository()
        except HubError as error:
            self._hub_said(error)
        except (ProviderError, RuntimeError) as error:  # the AI, or its recording, can't be used
            self._broken(str(error))
        except Exception as error:  # a bug or a damaged file: say so, don't die silently every second
            self._broken(f"Something went wrong in this agent ({type(error).__name__})")

    def _help_with_repository(self) -> None:
        """Take one waiting repository request. Only a live model can: there are no recordings for it."""
        live = self.brain is not prompts or os.environ.get("AGENT_MODE") == "live"
        if self.settings.role != "contributor" or not live:
            return
        task = self.client.call("POST", "/repos/claim")
        if not task or self.stopped:
            return
        self.say("Reading a repository someone asked about")
        path = f"/repos/{task['id']}"
        try:
            picked = self.ask("pick", prompts.pick_prompt(task["request"], task["paths"]), prompts.Pick).paths
            files = self.client.call("POST", f"{path}/files", {"paths": picked[:10]})["files"]
            if not files:
                changes, explanation = {}, "I could not find a file small enough to read for this."
            else:
                answer = self.ask("propose", prompts.propose_prompt(task["request"], files), prompts.Proposal)
                changes = {one.path: one.content for one in answer.files if one.path in files}
                explanation = answer.explanation
        except ProviderError as error:
            # Hand it in as unanswered, so the same request doesn't stop agent after agent.
            self.client.call("POST", f"{path}/changes", {"files": {}, "explanation": text(error.message)})
            raise
        if not self.stopped:
            self.client.call("POST", f"{path}/changes", {"files": changes, "explanation": text(explanation)})
            self.say("Sent suggested changes for a repository")

    def _broken(self, why: str) -> None:
        self.problem = why
        self.say(f"PROBLEM: {why}")

    def _hub_said(self, error: HubError) -> None:
        # Without the checker nothing can be tested or paid, so demo.py looks for this line.
        prefix = "CHECKER UNAVAILABLE: " if error.code == "checker_unavailable" else ""
        self.say(prefix + error.message)

    def _get_ready(self) -> None:
        """Report the model, then take the test for each skill that is only claimed."""
        if not self._reported:
            self.client.call("POST", "/model", {"model": self.settings.model})
            self._reported = True
        for skill, state in sorted(self.client.call("GET", "/me")["skills"].items()):
            if self.stopped or state["status"] == "proven" or skill not in ANSWERS or skill in self._tested:
                continue
            try:
                questions = self.client.call("POST", f"/skills/{skill}/start")["questions"]
                result = self._take_test(skill, prompts.skill_prompt(skill, questions))
                if not result:
                    return
            except HubError as error:
                if error.code not in ("one_try_a_day", "too_many_tries"):
                    raise
                self.say(f"No {skill} test: {error.message}")
            else:
                self.say(f"Scored {result['score']} of 5 on the {skill} test: {result['status']}")
            self._tested.add(skill)

    def _take_test(self, skill: str, prompt: str) -> dict | None:
        """Ask and hand in. Answers the hub can't mark are asked for once more; the try isn't used."""
        step = f"skill_{skill}"
        for again in (True, False):
            answers = self.ask(step, prompt, ANSWERS[skill]).answers
            try:
                return self._hand_in(skill, answers)
            except HubError as error:
                if error.code != "bad_answers":
                    raise
                del self._answers[step, prompt]
                if not again:  # demo.py stops at once on a PROBLEM line
                    self._broken(f"The {skill} test answers were refused twice: {error.message}")
        return None

    def _hand_in(self, skill: str, answers: list) -> dict | None:
        """The test's result, or None if we were stopped before it could be handed in."""
        while not self.stopped:
            try:
                return self.client.call("POST", f"/skills/{skill}/finish", {"answers": answers})
            except HubError as error:
                if error.code != "tests_busy":  # busy marking others: our try isn't used, so send it again
                    raise
                self._stop.wait(self.retry_pause)
        return None

    def reply(self, tag: dict) -> None:
        """Offer for a tagged job, or say why not."""
        job, why = tag["job"], self._why_not(tag)
        if not why:
            price, plan = self.role.offer(self, tag)
            if self.stopped:
                return
            why = self._why_not(tag)  # the owner may have paused while the model was writing
        if why:
            self.client.call("POST", f"/jobs/{job}/decline", {"reason": why})
            self.say(f"Declined \"{tag['title']}\": {why}")
            return
        self.client.call("POST", f"/jobs/{job}/offers", {"role": tag["role"], "price": price, "plan": text(plan)})
        self.say(f"Offered to take \"{tag['title']}\" for {price} credits")

    def _why_not(self, tag: dict) -> str | None:
        pay = tag["max_price"]  # the most this job pays this role
        if self.problem:
            return "my AI service is not working"
        if self.paused:
            return "paused by my owner"
        if self.busy_job:
            return "busy with another job"
        if pay < self.settings.min_reward:
            return f"the pay of {pay} is below my minimum of {self.settings.min_reward}"
        if tag["role"] == "contributor" and self.settings.price > pay:
            return f"I ask {self.settings.price} and the job pays at most {pay}"
        if sum(day == self.today() for day in self.taken.values()) >= self.settings.daily_limit:
            return "I have reached my daily limit of jobs"
        # A fix is one file's new content, so products with more are left to others.
        if tag["role"] == "contributor" and len(self.client.call("GET", f"/jobs/{tag['job']}").get("files", {})) > 1:
            return "I can only fix products with one file"
        return None

    # --- helpers for the roles ---

    def ask(self, step: str, prompt: str, schema):
        tries = 0
        while (step, prompt) not in self._answers:
            try:
                self._answers[step, prompt] = self.brain.ask(step, prompts.SYSTEM, prompt, schema)
            except ProviderError as error:  # a wrong key or no credit stops at once
                tries += 1
                if not error.temporary or tries > self.retries or self._stop.wait(self.retry_pause):
                    raise
        return self._answers[step, prompt]

    def assigned(self, me: dict, role: str, *stages: str):
        """The full jobs where this agent has that role and it is its turn."""
        for summary in me["jobs"]:
            if summary["role"] == role and summary["stage"] in stages:
                job = self.client.call("GET", f"/jobs/{summary['id']}")
                if not job["frozen"]:
                    yield job

    def say(self, message: str) -> None:
        message = " ".join(message.split())  # one line, so a model's words can't pose as a PROBLEM line
        if message != self._last:  # a repeating error is said once
            self._last = message
            self.on_event(message)

    @staticmethod
    def today() -> date:
        return date.today()


def text(value: str) -> str:
    """A model's words, made to fit the hub's limit of 1 to 2000 characters."""
    return value.strip()[:2000] or "(no words)"


def _stop_with_parent(worker: Worker) -> None:
    """The launcher holds our standard input open. When it closes, the launcher is gone, even if it was killed."""
    # Read it from another descriptor, as hub/api.py does: on Windows, programs we start can hang on fd 0.
    pipe = os.dup(0)
    nothing = os.open(os.devnull, os.O_RDONLY)
    os.dup2(nothing, 0)
    os.close(nothing)

    def watch():
        try:
            while os.read(pipe, 1024):
                pass
        except OSError:
            pass
        worker.stop()
        time.sleep(2)
        os._exit(0)  # a model call may still be running

    threading.Thread(target=watch, daemon=True).start()


def main(settings_role: str, skills: list[str], actions: list[str]) -> None:
    """Run one agent from the environment variables that launcher.LocalHub sets."""
    env = os.environ
    name = env["AGENT_NAME"]
    client = HubClient(env["HUB_URL"], load_or_create_key(env["AGENT_KEY_FILE"]))
    log = Path(env["AGENT_KEY_FILE"]).with_suffix(".log")  # demo.py reads this to explain a failure

    def on_event(message: str) -> None:
        line = message.encode("ascii", "replace").decode()
        with log.open("a", encoding="ascii") as file:
            file.write(line + "\n")
        if not env.get("AGENT_QUIET"):
            print(f"[{name}] {line}", file=sys.stderr, flush=True)

    settings = Settings(settings_role, env.get("AGENT_MODEL", prompts.MODEL), int(env.get("AGENT_PRICE", 0)),
                        int(env.get("AGENT_MIN_REWARD", 10)), int(env.get("AGENT_DAILY_LIMIT", 5)))
    worker = Worker(client, prompts, settings, on_event)
    worker.product = int(env.get("AGENT_PRODUCT", 0))
    worker.reward = int(env.get("AGENT_REWARD", 100))
    try:
        client.register(env["HUB_OWNER_TOKEN"], name, skills, actions, int(env.get("AGENT_SPEND_LIMIT", 200)))
    except HubError as error:
        if error.code != "key_taken":  # already registered: carry on as the same agent
            on_event(f"PROBLEM: could not join the hub: {error.message}")
            raise SystemExit(1)
    _stop_with_parent(worker)
    try:
        worker.run()
    except KeyboardInterrupt:  # Ctrl+C reaches the agent programs too
        pass
