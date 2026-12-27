"""Cole and Cleo: offer to fix an issue, then write the fix, and revise it once if the reviewer asks."""
from agents import brain
from agents.worker import Worker, main


def offer(worker: Worker, tag: dict) -> tuple[int, str]:
    job = worker.client.call("GET", f"/jobs/{tag['job']}")
    return worker.settings.price, worker.ask("plan", brain.plan_prompt(job), brain.Plan).plan


def work(worker: Worker, me: dict) -> None:
    for job in worker.assigned(me, "contributor", "matched", "changes"):
        if job["stage"] == "changes":
            step, prompt = "revision", brain.fix_prompt(job, job["submissions"][-1]["files"],
                                                        job["verdicts"][-1]["reason"])
        else:
            step, prompt = "fix", brain.fix_prompt(job)
        worker.say(f"Working on \"{job['title']}\"")
        fix = worker.ask(step, prompt, brain.Fix)
        if not worker.stopped:
            # ponytail: products have one file; ask for a name-to-content map when they have more
            path = sorted(job["files"])[0]
            worker.client.call("POST", f"/jobs/{job['id']}/submission", {"files": {path: fix.content}})
            worker.say(f"Submitted a fix: {fix.explanation}")


if __name__ == "__main__":
    main("contributor", ["python"], ["contribute"])
