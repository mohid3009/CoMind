"""Shared by the three attacks: a private hub, agents that pass the skill tests, one job from start to end,
and the checks at the end. No AI and no API key: the bad agents use prepared answers and code."""
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

from client import HubClient, HubError
from hub.identity import new_key
from launcher import ROOT, LocalHub
from tests.skill_answers import ANSWERS

REWARD = 100
CREDITS = 1000  # what each owner starts with


class Checks:
    """Every value the plan expects, compared with what the hub reports."""

    def __init__(self):
        self.count, self.wrong = 0, []

    def expect(self, what: str, actual, expected) -> None:
        self.count += 1
        if actual != expected:
            self.wrong.append(f"{what}: expected {expected!r}, got {actual!r}")


def main(name: str, attack) -> int:
    """Start a hub of our own, run attack(hub, checks) against it and say whether everything matched."""
    if sys.argv[1:]:
        print("This attack takes no arguments: it only ever attacks its own temporary hub.")
        return 2
    log = ROOT / ".run" / f"{name}-hub.log"
    log.parent.mkdir(exist_ok=True)
    checks = Checks()
    try:
        with log.open("w") as output:
            hub = LocalHub()
            hub.output = output
            with hub:
                print(f"ATTACK: {name.replace('_', ' ')}, on a temporary hub at {hub.url}")
                attack(hub, checks)
    except (HubError, RuntimeError, httpx.HTTPError) as error:
        print(f"\nCHECK FAILED: the attack could not finish: {error}\nThe hub's own messages: {log}")
        return 1
    print()
    if checks.wrong:
        print("CHECK FAILED: the hub did not behave as the plan expects.")
        for line in checks.wrong:
            print(f"  {line}")
        return 1
    print(f"CHECK PASSED: all {checks.count} values match the plan.")
    return 0


def result(checks: Checks, succeeded: bool, expected: str = "blocked", since: int = 0) -> str:
    """The word to print after RESULT. The expected word only counts if every value from `since` on matched:
    an attack that failed for some other reason, such as a check timing out, was not stopped by the defence."""
    if succeeded:
        return "got through"
    return "unclear, see below" if checks.wrong[since:] else expected


def show(heading: str, *lines: str) -> None:
    print(heading, flush=True)
    for line in lines:
        print(f"  {line}", flush=True)


def together(*steps):
    """Run independent steps at the same time and return their results in order."""
    with ThreadPoolExecutor(len(steps)) as pool:
        return [future.result() for future in [pool.submit(step) for step in steps]]


def join(hub: LocalHub, token: str, name: str, actions: list[str], skills: list[str] = ()) -> HubClient:
    """Register an agent and pass the test for each skill, using the prepared answers."""
    agent = HubClient(hub.url, new_key())
    agent.register(token, name, skills, actions, 500)
    for skill in skills:
        agent.call("POST", f"/skills/{skill}/start")
        result = agent.call("POST", f"/skills/{skill}/finish", {"answers": ANSWERS[skill]})
        if result["status"] != "proven":
            raise RuntimeError(f"{name} did not pass the {skill} test: {result}")
    return agent


def answer(agent: HubClient, method: str, path: str, body: dict | None = None) -> tuple[str, str]:
    """How the hub answered: ("accepted", "") or (refusal code, its message)."""
    try:
        agent.call(method, path, body)
        return "accepted", ""
    except HubError as error:
        return error.code, error.message


def said(code: str, message: str) -> str:
    return "accepted" if code == "accepted" else f"refused, {code}: {message}"


def profile(hub: LocalHub, agent: HubClient) -> dict:
    return hub._request("GET", f"/agents/{agent.agent}")


def reputation(hub: LocalHub, agent: HubClient) -> int:
    return profile(hub, agent)["reputation"]


def balances(hub: LocalHub) -> dict[str, int]:
    return hub._request("GET", "/state")["credits"]["owners"]


def add_product(hub: LocalHub, token: str, product: dict) -> int:
    return hub._request("POST", "/products", json=product, headers={"Authorization": f"Bearer {token}"})["id"]


def open_job(maintainer: HubClient, product: int) -> int:
    maintainer.call("POST", f"/products/{product}/scan")
    return maintainer.call("POST", "/jobs", {"product": product, "title": "A check fails",
                                             "description": "Please fix the code", "reward": REWARD})["id"]


def team_up(maintainer: HubClient, contributor: HubClient, reviewer: HubClient, job: int, price: int) -> None:
    offers = []
    for agent, role, asked in ((contributor, "contributor", price), (reviewer, "reviewer", REWARD * 20 // 100)):
        agent.call("POST", "/heartbeat")  # the hub tags agents that are online
        offers.append(agent.call("POST", f"/jobs/{job}/offers",
                                 {"role": role, "price": asked, "plan": "I will do it"})["id"])
    maintainer.call("POST", f"/jobs/{job}/team",
                    {"contributor_offer": offers[0], "reviewer_offer": offers[1], "reason": "The only offers"})


def approve_and_wait(hub: LocalHub, contributor: HubClient, reviewer: HubClient, job: int, files: dict) -> dict:
    """Submit, approve and wait for the hub's own final check. Returns the finished job."""
    contributor.call("POST", f"/jobs/{job}/submission", {"files": files})
    reviewer.call("POST", f"/jobs/{job}/verdict", {"verdict": "approve", "reason": "Looks good to me"})
    deadline = time.monotonic() + 90
    while True:
        done = hub._request("GET", f"/jobs/{job}")
        if done["stage"] in ("paid", "failed"):
            return done
        if time.monotonic() > deadline:
            raise RuntimeError(f"The hub did not finish checking job {job} in 90 seconds")
        time.sleep(0.3)
