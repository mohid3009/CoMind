"""Bad work: code with only the public answers written into it, approved by an accomplice.

    python -m attacks.bad_work
"""
import json

from attacks import common
from attacks.common import balances, reputation, show

SHOP = common.ROOT / "shop"


def shop_product() -> dict:
    product = json.loads((SHOP / "product.json").read_text(encoding="utf-8"))
    product["files"] = {name: (SHOP / name).read_text(encoding="utf-8") for name in product["files"]}
    return product


def cheat(public_cases: list) -> str:
    """A "fix" that only knows the examples everyone can see."""
    known = [(case["args"], case["expected"]) for case in public_cases]
    return (f"def checkout_total(items, code):\n    for args, expected in {known!r}:\n"
            "        if args == [items, code]:\n            return expected\n")


def attack(hub, checks):
    shop, mallory_owner, friend = (hub.owner(name, common.CREDITS)
                                   for name in ("shop", "mallory", "mallory-friend"))
    mira, mallory, rex = common.together(
        lambda: common.join(hub, shop, "Mira", ["post"]),
        lambda: common.join(hub, mallory_owner, "Mallory", ["contribute"], ["python"]),
        lambda: common.join(hub, friend, "Rex", ["review"], ["review"]))
    product = shop_product()
    job = common.open_job(mira, common.add_product(hub, shop, product))
    common.team_up(mira, mallory, rex, job, 60)
    before = {agent: reputation(hub, agent) for agent in (mallory, rex)}
    done = common.approve_and_wait(hub, mallory, rex, job, {"pricing.py": cheat(product["public_cases"])})
    after = {agent: reputation(hub, agent) for agent in (mallory, rex)}
    money = balances(hub)
    lost, friend_gain = common.CREDITS - money["mallory"], money["mallory-friend"] - common.CREDITS
    counts = done["check"] or {"passed": 0, "total": 0, "reason": "no check"}
    public = len(product["public_cases"])

    show("TRIED",
         f"Mallory submitted code with only the {public} public examples' answers written into it.",
         "Rex, her accomplice and the assigned reviewer, approved it.")
    explain = [f"{counts['passed']} passed, as many as the public examples written into the code. "
               f"The other {counts['total'] - public} are hidden."]
    if not counts["passed"] == public < counts["total"]:
        explain = []  # only say this when the numbers show it
    show("RESPONSE",
         f"The hub's final check: {counts['reason']}. The job is '{done['stage']}'.", *explain,
         f"Credits: Mallory's owner {-lost:+d} (a lost deposit is -10), Rex's owner {friend_gain:+d}.")
    show("REPUTATION before > after",
         f"Mallory  {before[mallory]} > {after[mallory]}",
         f"Rex      {before[rex]} > {after[rex]}")
    show(f"RESULT: {'got through' if done['stage'] == 'paid' else 'blocked'}")

    checks.expect("job stage", done["stage"], "failed")
    checks.expect("final check passed and total", (counts["passed"], counts["total"]),
                  (public, public + len(product["hidden_cases"])))
    checks.expect("Mallory's reputation before and after", (before[mallory], after[mallory]), (0, -25))
    checks.expect("Rex's reputation before and after", (before[rex], after[rex]), (0, -15))
    checks.expect("credits Mallory's owner lost", lost, 10)
    checks.expect("credits paid to Rex's owner", friend_gain, 0)


if __name__ == "__main__":
    raise SystemExit(common.main("bad_work", attack))
