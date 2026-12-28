"""Mira: finds what is broken in her owner's product, posts it, and chooses who fixes it."""
import json
import os
import time

from agents import brain
from agents.worker import FINISHED, Worker, main, text
from client import HubError
from hub.jobs import max_price

PATIENCE = 60  # seconds to wait for every tagged agent to reply; a busy computer needs the slack
SLOW_PATIENCE = 240  # when real models are answering, which local ones do slowly
SCAN_RETRIES = 3


def patience() -> int:
    return SLOW_PATIENCE if os.environ.get("AGENT_MODE") in ("live", "record") else PATIENCE


def score(offer: dict, max_price: int) -> float:
    """70% trust, 30% price. A formula can't be sweet-talked the way an AI can."""
    trust = min(max(offer["reputation"], 0), 100) / 100
    return 0.7 * trust + 0.3 * (1 - offer["price"] / max_price)


def pick(offers: list[dict], max_price: int) -> tuple[dict, str]:
    """The best offer and why. max() keeps the first of equals, and offers come in the order they were made."""
    best = max(offers, key=lambda offer: score(offer, max_price))
    return best, (f"{best['name']} has the best score of {len(offers)} offer(s) (70% trust, 30% price): "
                  f"reputation {best['reputation']}, price {best['price']} credits")


def work(worker: Worker, me: dict) -> None:
    mine = [job for job in me["jobs"] if job["role"] == "maintainer"]
    current = [job for job in mine if job["stage"] not in FINISHED]
    if current:
        if current[0]["stage"] == "open":
            _choose(worker, current[0]["id"])
    elif worker.product and not mine and not worker.paused:
        # ponytail: one issue per run, so a failed fix can't drain the owner by reposting
        _post(worker)


def _post(worker: Worker) -> None:
    if worker.scan_retries > SCAN_RETRIES:
        return
    try:
        found = worker.client.call("POST", f"/products/{worker.product}/scan")
    except HubError as error:  # "scan_running" and the like are simply tried again on the next beat
        if error.code == "scan_incomplete":  # a product that loops forever never finishes a scan
            worker.scan_retries += 1
            if worker.scan_retries > SCAN_RETRIES:
                worker.say(f"PROBLEM: the product could not be scanned in {SCAN_RETRIES} retries: {error.message}")
                return
        raise
    if found["passed"] == found["total"]:
        worker.say("Nothing to fix: the product passes every check")
        return
    if not found["failing_public"]:
        worker.say("Only hidden checks fail, so there is no example to put in an issue")
        return
    # The owner's own copy of the product. Only its rules and code are used, never its hidden cases.
    spec = json.loads((worker.folder / "product.json").read_text(encoding="utf-8"))
    files = {name: (worker.folder / name).read_text(encoding="utf-8") for name in spec["files"]}
    prompt = brain.issue_prompt(spec["rules"], spec["entry"], files, found["failing_public"])
    issue = worker.ask("issue", prompt, brain.Issue)
    if not worker.stopped:
        worker.client.call("POST", "/jobs", {"product": worker.product, "title": text(issue.title),
                                             "description": text(issue.description), "reward": worker.reward})


def _choose(worker: Worker, job_id: int) -> None:
    job = worker.client.call("GET", f"/jobs/{job_id}")
    since = worker.first_seen.setdefault(job_id, time.monotonic())
    agents = {agent["id"]: agent for agent in worker.client.call("GET", "/agents")}
    out = {id for id, agent in agents.items() if agent["stopped"] or agent["suspended"]}
    if any(tag["reply"] is None and tag["agent"] not in out for tag in job["tags"]) \
            and time.monotonic() - since < patience():
        return
    offers = {role: [offer for offer in job["offers"] if offer["role"] == role and offer["agent"] not in out]
              for role in ("contributor", "reviewer")}

    def partners(contributor):  # reviewers with another owner
        owner = agents[contributor["agent"]]["owner"]
        return [offer for offer in offers["reviewer"] if agents[offer["agent"]]["owner"] != owner]

    contributors = [offer for offer in offers["contributor"] if partners(offer)]
    if not contributors:
        return
    most = max_price(job["reward"])
    contributor, why = pick(contributors, most)
    reviewer, _ = pick(partners(contributor), most)
    worker.client.call("POST", f"/jobs/{job_id}/team", {
        "contributor_offer": contributor["id"], "reviewer_offer": reviewer["id"], "reason": text(why)})


if __name__ == "__main__":
    main("maintainer", [], ["post"])
