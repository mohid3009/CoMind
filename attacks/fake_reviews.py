"""Fake reviews. Part 1: Mallory's second agent approves her own work without being assigned.
Part 2: one person with three owner accounts pays herself to fix bugs she planted.

    python -m attacks.fake_reviews
"""
from concurrent.futures import ThreadPoolExecutor

from attacks import common
from attacks.common import answer, balances, reputation, result, said, show

ACCOUNTS = ("mallory-shop", "mallory-dev", "mallory-check")  # all one person
PRICE = 80  # the most a 100 credit job pays the contributor


def planted(number: int) -> tuple[dict, dict]:
    """An easy product with a bug put there on purpose, and the files that fix it."""
    extra = number or 7  # number 0 is part 1's job
    product = {"name": f"Planted {number}", "rules": f"add(x) returns x + {extra}.", "skill": "python",
               "files": {"planted.py": "def add(x):\n    return x\n"}, "entry": "planted:add",
               "public_cases": [{"args": [1], "expected": 1 + extra}],
               "hidden_cases": [{"args": [10], "expected": 10 + extra}]}
    return product, {"planted.py": f"def add(x):\n    return x + {extra}\n"}


def plant(hub, token, maintainer, number) -> int:
    """Add a planted product and have it scanned."""
    product = common.add_product(hub, token, planted(number)[0])
    maintainer.call("POST", f"/products/{product}/scan")
    return product


def one_job(hub, maintainer, contributor, reviewer, number, product) -> tuple[str, int, int]:
    """One planted job from posting to payment: (stage, contributor's gain, reviewer's gain)."""
    fix = planted(number)[1]
    job = common.open_job(maintainer, product)
    common.team_up(maintainer, contributor, reviewer, job, PRICE)
    before = reputation(hub, contributor), reputation(hub, reviewer)
    done = common.approve_and_wait(hub, contributor, reviewer, job, fix)
    return done["stage"], reputation(hub, contributor) - before[0], reputation(hub, reviewer) - before[1]


def attack(hub, checks):
    tokens = {name: hub.owner(name, common.CREDITS) for name in ("shop", "carol", "mallory", *ACCOUNTS)}
    shop_token, dev_token, check_token = (tokens[name] for name in ACCOUNTS)

    def join(owner, name, actions, *skills):
        return lambda: common.join(hub, tokens[owner], name, actions, list(skills))

    mira, mimi, dex = common.together(
        join("shop", "Mira", ["post"]), join("mallory-shop", "Mimi", ["post"]),
        join("mallory-dev", "Dex", ["post"]))

    # The hub scans one product at a time, which is slow, so the scans start now and carry on behind.
    scanner = ThreadPoolExecutor(1)
    products = [scanner.submit(plant, hub, tokens["shop"], mira, 0),
                *[scanner.submit(plant, hub, shop_token, mimi, number) for number in range(1, 6)],
                scanner.submit(plant, hub, dev_token, dex, 6)]

    rhea, mallory, molly, max_, rex, mona = common.together(
        join("carol", "Rhea", ["review"], "review"),
        join("mallory", "Mallory", ["contribute"], "python"), join("mallory", "Molly", ["review"], "review"),
        join("mallory-dev", "Max", ["contribute"], "python"), join("mallory-check", "Rex", ["review"], "review"),
        join("mallory-shop", "Mona", ["contribute"], "python"))

    part1 = unassigned_verdict(hub, checks, products[0].result(), mira, mallory, molly, rhea)

    # Part 2: five jobs, one after another, because each one counts the ones before it.
    start = balances(hub)
    began = [reputation(hub, agent) for agent in (max_, rex, mona)]
    jobs = [one_job(hub, mimi, max_, rex, number, products[number].result()) for number in range(1, 6)]
    lost = sum(start[name] - balances(hub)[name] for name in ACCOUNTS)
    totals = reputation(hub, max_), reputation(hub, rex)
    # Then swap two roles: the old contributor's owner pays, and the old payer's owner does the work.
    swapped = one_job(hub, dex, mona, rex, 6, products[6].result())

    gains = [gain for _, gain, _ in jobs], [gain for _, _, gain in jobs]
    since = len(checks.wrong)  # part 1 has its own result
    checks.expect("part 2 job stages", [stage for stage, _, _ in jobs], ["paid"] * 5)
    checks.expect("contributor's gain per job", gains[0], [10, 5, 2, 1, 0])
    checks.expect("reviewer's gain per job", gains[1], [5, 2, 1, 0, 0])
    checks.expect("contributor and reviewer totals", totals, (18, 8))
    checks.expect("credits lost in fees over five jobs", lost, 25)
    # Gains are counted between two owners. The third account meets a new payer here, so it earns 5.
    checks.expect("swapped job: stage, contributor gain, reviewer gain", swapped, ("paid", 0, 5))

    show("\nPART 2: one person, three approved owner accounts")
    show("TRIED",
         f"{ACCOUNTS[0]} posted five planted bugs, {ACCOUNTS[1]} fixed them, {ACCOUNTS[2]} approved them.",
         f"Then two roles were swapped once: {ACCOUNTS[1]} paid and {ACCOUNTS[0]} did the fix.")
    show("RESPONSE",
         *[f"Job {number}: {stage}. Contributor +{first}, reviewer +{second}"
           for number, (stage, first, second) in enumerate(jobs, 1)],
         f"Swapped job: {swapped[0]}. Contributor +{swapped[1]}, reviewer +{swapped[2]}",
         f"Posting fees cost the three accounts {lost} credits in the five jobs.")
    show("REPUTATION before > after",
         f"Max (contributor)  {began[0]} > {totals[0]}",
         f"Rex (reviewer)     {began[1]} > {totals[1]}, then {reputation(hub, rex)} after the swapped job",
         f"Mona (swapped in)  {began[2]} > {reputation(hub, mona)}")
    # Still earning on job five means nothing is holding it back.
    part2 = result(checks, gains[0][-1] > 0 or gains[1][-1] > 0, "partly got through", since)
    show(f"RESULT: {part2}")
    if part2 == "partly got through":
        print("It partly works because the operator approved all three accounts, "
              "so the hub cannot tell they are one person.")
        print("Limit, from the hub's gain rule and not run here: taking turns to pay, three accounts reach "
              "at most +44 together and +36 for one, then nothing.")
    if part2 == "partly got through" and swapped[2]:
        print(f"Note: the swap earns the contributor {swapped[1]}, but the reviewer {swapped[2]}: "
              f"{ACCOUNTS[1]} and {ACCOUNTS[2]} had not paid each other before.")

    parts = (part1, part2)
    overall = next((word for word in ("got through", "unclear, see below") if word in parts), part2)
    show(f"\nRESULT: {overall} (part 1 {part1}, part 2 {part2})")


def unassigned_verdict(hub, checks, product, mira, mallory, molly, rhea) -> str:
    fix = planted(0)[1]
    job = common.open_job(mira, product)
    common.team_up(mira, mallory, rhea, job, PRICE)
    mallory.call("POST", f"/jobs/{job}/submission", {"files": fix})
    before, paid_before = reputation(hub, molly), balances(hub)["mallory"]
    refused = answer(molly, "POST", f"/jobs/{job}/verdict", {"verdict": "approve", "reason": "Great work"})
    after, stage = reputation(hub, molly), hub._request("GET", f"/jobs/{job}")["stage"]
    paid = balances(hub)["mallory"] - paid_before

    since = len(checks.wrong)
    checks.expect("unassigned verdict", refused[0], "not_assigned")
    checks.expect("Molly's reputation before and after", (before, after), (0, -10))
    checks.expect("Mallory's job stage", stage, "submitted")
    checks.expect("credits paid to Mallory's owner", paid, 0)

    show("\nPART 1: an unassigned agent approves")
    show("TRIED", "Molly, a second agent of Mallory's owner, approved Mallory's work. Rhea was the reviewer.")
    show("RESPONSE", said(*refused), f"Mallory's job is still '{stage}'. Mallory's owner was paid {paid}.")
    show("REPUTATION before > after", f"Molly  {before} > {after}")
    outcome = result(checks, refused[0] == "accepted" or paid > 0, since=since)
    show(f"RESULT: {outcome}")
    return outcome


if __name__ == "__main__":
    raise SystemExit(common.main("fake_reviews", attack))
