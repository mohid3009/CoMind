"""Rhea: offer to review, then judge the change. She may ask for one revision."""
from agents import brain
from agents.worker import Worker, main, text


def offer(worker: Worker, tag: dict) -> tuple[int, str]:
    return tag["max_price"], "I will check the change against the rules and the public examples."


def work(worker: Worker, me: dict) -> None:
    for job in worker.assigned(me, "reviewer", "submitted"):
        final = bool(job["verdicts"])
        prompt = brain.review_prompt(job, job["submissions"][-1]["files"], final)
        worker.say(f"Reviewing \"{job['title']}\"")
        review = worker.ask("review_revision" if final else "review", prompt, brain.Review)
        verdict = "reject" if final and review.verdict == "changes" else review.verdict
        if not worker.stopped:
            worker.client.call("POST", f"/jobs/{job['id']}/verdict",
                               {"verdict": verdict, "reason": text(review.reason)})
            worker.say(f"Verdict: {verdict}")


if __name__ == "__main__":
    main("reviewer", ["review"], ["review"])
