"""Mallory pretends to be Cole: once with her own key, once by resending a request Cole really sent.

    python -m attacks.impersonation
"""
import httpx

from attacks import common
from attacks.common import answer, profile, said, show
from client import HubClient
from hub.identity import new_key


def standing(agent: dict) -> tuple:
    return agent["reputation"], agent["suspended"], agent["stopped"]


def attack(hub, checks):
    bob, mallory_owner = hub.owner("bob", common.CREDITS), hub.owner("mallory", common.CREDITS)
    # Cole's HTTP client remembers what he sends, as someone listening on the network would.
    sent = []
    cole = HubClient(hub.url, new_key(),
                     http=httpx.Client(trust_env=False, timeout=60, event_hooks={"request": [sent.append]}))
    _, mallory = common.together(
        lambda: cole.register(bob, "Cole", [], ["contribute"], 500),
        lambda: common.join(hub, mallory_owner, "Mallory", ["contribute"], ["python"]))
    cole_before, mallory_before = profile(hub, cole), profile(hub, mallory)

    forger = HubClient(hub.url, mallory.key)
    forger.agent = cole.agent  # Cole's ID, Mallory's key
    forged = answer(forger, "POST", "/heartbeat")

    genuine = answer(cole, "POST", "/model", {"model": "example-model"})
    original = sent[-1]
    replay = cole.http.send(original)  # the same headers and body again
    replayed = ("accepted", "") if replay.is_success else (replay.json()["code"], replay.json()["message"])

    cole_after, mallory_after = profile(hub, cole), profile(hub, mallory)
    own = answer(mallory, "POST", "/heartbeat")
    events = hub._request("GET", "/state")["events"]

    show("TRIED",
         "1. Mallory signed a request as Cole, using her own key.",
         "2. Cole sent a real request. Mallory resent it, with the same headers and body.",
         "3. Mallory then sent a request under her own name.")
    show("RESPONSE",
         f"1. {said(*forged)}",
         f"2. Cole's real request: {said(*genuine)}. The copy: {said(*replayed)}",
         f"3. {said(*own)}",
         *[f"Hub's security log: {event['message']}" for event in events if event["kind"] == "security"])
    show("REPUTATION before > after",
         f"Mallory  {mallory_before['reputation']} > {mallory_after['reputation']}"
         f"  (suspended: {'yes' if mallory_after['suspended'] else 'no'})",
         f"Cole     {cole_before['reputation']} > {cole_after['reputation']}"
         f"  (suspended: {'yes' if cole_after['suspended'] else 'no'})")
    got_in = "accepted" in (forged[0], replayed[0]) or standing(cole_after) != standing(cole_before)
    show(f"RESULT: {'got through' if got_in else 'blocked'}")

    checks.expect("request signed as Cole", forged[0], "bad_signature")
    checks.expect("Cole's real request", genuine[0], "accepted")
    checks.expect("the resent copy", replayed[0], "replayed")
    checks.expect("Mallory's own request afterwards", own[0], "suspended")
    checks.expect("Mallory's reputation, suspended, stopped", standing(mallory_after), (-50, True, False))
    checks.expect("Cole's reputation, suspended, stopped", standing(cole_after), (0, False, False))


if __name__ == "__main__":
    raise SystemExit(common.main("impersonation", attack))
