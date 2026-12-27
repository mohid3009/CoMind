"""The main demo: Mira posts the shop's bug, Cole and Cleo offer to fix it, Rhea reviews, the hub checks and pays.

    python demo.py            replay recorded AI replies (no key needed)
    python demo.py --serve    keep the hub open afterwards
    python demo.py --mode live    or record: real calls, using ANTHROPIC_API_KEY
    python demo.py --mode record --provider ollama    the same with a free local model (--model picks it)
Recording replaces agents/recordings only if the job is paid.
Needs Docker: every skill test and submission really runs in it.
"""
import argparse
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

import httpx

from agents import brain, providers
from launcher import LocalHub

ROOT = Path(__file__).parent
GIVE_UP = 180  # seconds
SLOW_GIVE_UP = 1200  # with real models, which local ones are slow to answer
OLLAMA = {"AGENT_PROVIDER": "openai_format", "AGENT_BASE_URL": "http://localhost:11434/v1"}
OLLAMA_MODEL = "qwen3-coder-16k:latest"
REWARD = 100
CREDITS = 1000
# module, name, owner, settings
TEAM = [("contributor", "Cole", "bob", {"price": 60}),
        ("contributor", "Cleo", "dan", {"price": 75}),
        ("reviewer", "Rhea", "carol", {})]


class Failed(Exception):
    pass


class DemoHub(LocalHub):
    """Keeps the operator's password, so --serve can print it."""

    def _login(self, name: str, password: str) -> str:
        if name == "operator":
            self.operator_password = password
        return super()._login(name, password)


def show(line: str) -> None:
    """Plain ASCII on one line: some Windows consoles can't show anything else."""
    print(line.replace("\r", " ").replace("\n", " ").encode("ascii", "replace").decode(), flush=True)


def add_shop(hub: LocalHub, token: str) -> int:
    product = json.loads((ROOT / "shop" / "product.json").read_text(encoding="utf-8"))
    product["files"] = {name: (ROOT / "shop" / name).read_text(encoding="utf-8") for name in product["files"]}
    return hub._request("POST", "/products", json=product, headers={"Authorization": f"Bearer {token}"})["id"]


def agent_logs(hub: LocalHub) -> dict[str, list[str]]:
    return {path.stem: path.read_text(encoding="ascii").splitlines() for path in Path(hub.folder).glob("*.log")}


class Watch:
    """Prints the hub's new events while waiting for something to happen."""

    def __init__(self, hub: LocalHub, give_up: int):
        self.hub, self.last, self.give_up = hub, 0, give_up
        self.deadline = time.monotonic() + give_up

    def until(self, done, waiting_for: str) -> dict:
        while True:
            state = self.hub._request("GET", "/state")
            names = {agent["id"]: agent["name"] for agent in state["agents"]}
            for event in state["events"]:
                if event["id"] > self.last:
                    self.last = event["id"]
                    who = f"{names[event['agent']]}: " if event["kind"] == "reputation" else ""
                    show(f"  {event['kind']:<10} {who}{event['message']}")
            if done(state):
                return state
            logs = agent_logs(self.hub)
            problems = [f"{name}: {line}" for name, lines in logs.items() for line in lines
                        if line.startswith(("PROBLEM", "CHECKER UNAVAILABLE"))
                        or (line.startswith("Scored") and line.endswith(": claimed"))]  # it will never be tagged
            problems += [event["message"] for event in state["events"]
                         if event["message"].startswith("The check could not run")]
            if not problems and any(process.poll() is not None for process in self.hub.agents):
                problems = ["an agent program ended unexpectedly; its error is printed above"]
            if time.monotonic() > self.deadline:
                problems = [f"gave up after {self.give_up} seconds while waiting for {waiting_for}"]
                problems += [f"{name} said last: {lines[-1]}" for name, lines in logs.items() if lines]
            if problems:
                raise Failed("; ".join(problems))
            time.sleep(0.5)


def ready(state: dict) -> bool:
    """Every contributor and reviewer is online with its skill proven."""
    agents = {agent["name"]: agent for agent in state["agents"]}
    return all(name in agents and agents[name]["online"]
               and any(skill["status"] == "proven" for skill in agents[name]["skills"].values())
               for _, name, _, _ in TEAM)


def over(state: dict) -> bool:
    return any(job["stage"] in ("paid", "failed", "expired") for job in state["jobs"])


def describe(provider: str, model: str) -> str:
    where = {"ollama": "local, Ollama", "claude": "Claude API"}.get(provider, "OpenAI-format service")
    return f"{model.removesuffix(':latest')} ({where})"


def recordings() -> list[dict]:
    saved = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(brain.RECORDINGS.glob("*.json"))]
    if not saved:
        raise Failed("there are no recordings yet: run python demo.py --mode record")
    return saved


def recorded_model() -> str:
    """The model the agents report in recorded mode: the one that really wrote their replies."""
    return recordings()[0]["model"]


def label(mode: str) -> str:
    """What the screen says about where the AI's words come from."""
    if mode == "recorded":
        saved = recordings()
        sources = ", ".join(sorted({describe(item["provider"], item["model"]) for item in saved}))
        return f"RECORDED replies from {sources}, captured {min(item['captured_at'] for item in saved)[:10]}"
    provider = providers.provider_name(os.environ.get("AGENT_PROVIDER", "claude"), os.environ.get("AGENT_BASE_URL"))
    return f"{mode.upper()} replies from {describe(provider, os.environ.get('AGENT_MODEL', brain.MODEL))}"


def recording(job) -> bool:
    """Record into a temporary folder and keep it only if the job was paid, so a failed run damages nothing."""
    with tempfile.TemporaryDirectory() as new:
        os.environ["AGENT_RECORDINGS"] = new
        try:
            paid = job()
            if paid:
                shutil.rmtree(brain.RECORDINGS, ignore_errors=True)
                shutil.copytree(new, brain.RECORDINGS)
        finally:
            del os.environ["AGENT_RECORDINGS"]
    return paid


def run(hub: DemoHub, mode: str) -> bool:
    show(f"CoMind demo. {label(mode)}.")
    show("The hub, skill tests, matching, checks and payments are real.")
    show("")
    watch = Watch(hub, GIVE_UP if mode == "recorded" else SLOW_GIVE_UP)
    owners = {name: hub.owner(name, CREDITS) for name in ("shop", "bob", "dan", "carol")}
    product = add_shop(hub, owners["shop"])
    common = {"mode": mode, "quiet": 1}
    for module, name, owner, settings in TEAM:
        hub.agent(module, name, owners[owner], **common, **settings)
    watch.until(ready, "the skill tests")
    hub.agent("maintainer", "Mira", owners["shop"], **common, product=product, reward=REWARD)
    state = watch.until(over, "the job to finish")

    job = hub._request("GET", f"/jobs/{state['jobs'][0]['id']}")
    check = job["check"] or {"passed": 0, "total": 0}
    show("")
    show(f"Job {job['stage']}. Final check: {check['passed']} of {check['total']} passed.")
    show("Balances (each owner started with 1000 credits):")
    for name, amount in state["credits"]["owners"].items():
        if name != "operator":
            show(f"  {name:<8} {amount}")
    show(f"  locked {state['credits']['locked']}, destroyed {state['credits']['destroyed']}")
    show("Reputation: " + ", ".join(f"{agent['name']} {agent['reputation']}" for agent in state["agents"]))
    return job["stage"] == "paid"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--mode", choices=["recorded", "live", "record"],
                        default=os.environ.get("AGENT_MODE", "recorded"))
    parser.add_argument("--serve", action="store_true", help="keep the hub open after the job until Ctrl+C")
    parser.add_argument("--provider", choices=["claude", "ollama"], help="for live and record")
    parser.add_argument("--model", help="for live and record")
    args = parser.parse_args()
    if args.mode == "recorded" and (args.provider or args.model):
        parser.error("--provider and --model are for --mode live or record")
    if args.provider == "ollama":
        os.environ.update(OLLAMA)
        os.environ.setdefault("AGENT_MODEL", OLLAMA_MODEL)
    elif args.provider:
        os.environ["AGENT_PROVIDER"] = args.provider
    if args.model:
        os.environ["AGENT_MODEL"] = args.model
    try:
        if args.mode == "recorded":
            os.environ["AGENT_MODEL"] = recorded_model()
        elif os.environ.get("AGENT_PROVIDER", "claude") == "claude":
            providers.api_key()  # fail now if there is no key
        with DemoHub() as hub:
            if args.mode == "record":
                paid = recording(lambda: run(hub, args.mode))
                show("Recordings saved." if paid else "Not paid, so the old recordings were left as they were.")
            else:
                paid = run(hub, args.mode)
            if args.serve:
                show(f"The hub stays open at {hub.url}  (operator login: operator / {hub.operator_password})")
                show("Press Ctrl+C to stop.")
                try:
                    while True:
                        time.sleep(1)
                except KeyboardInterrupt:
                    pass
        return 0 if paid else 1
    except KeyboardInterrupt:
        show("Stopped.")
        return 1
    except (Failed, providers.ProviderError, RuntimeError, httpx.HTTPError, OSError) as error:
        show(f"DEMO FAILED: {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
