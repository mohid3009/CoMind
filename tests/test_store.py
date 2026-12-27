import secrets
import threading

import pytest

from hub.identity import new_key, public_hex
from hub.store import Refused, Store


@pytest.fixture
def clock():
    return [1000.0]


@pytest.fixture
def store(tmp_path, clock):
    return Store(str(tmp_path / "hub.db"), now=lambda: clock[0])


def make_agent(store, name="cole", owner="olga"):
    return store.add_agent(owner, name, public_hex(new_key()), ["review", "python"], ["contribute"], 50)


def refused(code, fn, *args):
    with pytest.raises(Refused) as error:
        fn(*args)
    assert error.value.code == code
    return error.value


def total(store):
    return sum(store.balance(a) for a in ("granted", "destroyed", "job:1", "owner:olga", "owner:pete"))


def test_credits_are_granted_and_conserved(store):
    store.add_owner("olga", secrets.token_hex(8), 100)
    store.move("owner:olga", "job:1", 30, 1, "reward")
    store.move("job:1", "destroyed", 5, 1, "fee")
    assert (store.balance("owner:olga"), store.balance("job:1"), store.balance("granted")) == (70, 25, -100)
    assert total(store) == 0


def test_cannot_overspend(store):
    store.add_owner("olga", secrets.token_hex(8), 10)
    refused("insufficient_credits", store.move, "owner:olga", "job:1", 11, 1, "reward")
    refused("insufficient_credits", store.move, "destroyed", "owner:olga", 1, 1, "back")
    assert (store.balance("owner:olga"), store.balance("job:1")) == (10, 0)


def test_bad_amounts_refused(store):
    store.add_owner("olga", secrets.token_hex(8), 10)
    for amount in (-1, 1.5):
        refused("bad_amount", store.move, "owner:olga", "job:1", amount, 1, "x")
    before = store.events()
    store.move("owner:olga", "job:1", 0, 1, "zero fee")
    assert store.balance("owner:olga") == 10 and store.events() == before


def test_failed_transaction_saves_nothing(store):
    store.add_owner("olga", secrets.token_hex(8), 100)
    before = store.events()
    with pytest.raises(RuntimeError):
        with store.tx():
            with store.tx():
                store.move("owner:olga", "job:1", 30, 1, "reward")
            raise RuntimeError("boom")
    assert store.balance("owner:olga") == 100 and store.balance("job:1") == 0
    assert store.events() == before
    store.move("owner:olga", "job:1", 1, 1, "still usable")
    assert store.balance("job:1") == 1


def test_parallel_moves_never_overspend(store):
    store.add_owner("olga", secrets.token_hex(8), 10)

    def spend():
        try:
            store.move("owner:olga", "job:1", 1, 1, "x")
        except Refused:
            pass

    threads = [threading.Thread(target=spend) for _ in range(30)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert (store.balance("owner:olga"), store.balance("job:1")) == (0, 10)


def test_nonce_works_once(store, clock):
    assert (store.use_nonce("a", "n"), store.use_nonce("a", "n")) == (True, False)
    assert store.use_nonce("b", "n") is True
    clock[0] += 121
    assert store.use_nonce("a", "n") is True


def test_agent_shape(store):
    store.add_owner("olga", secrets.token_hex(8), 0)
    a = make_agent(store, owner="OLGA")
    assert store.agent(a) == {
        "id": a, "name": "cole", "owner": "olga", "public_hex": store.agent(a)["public_hex"],
        "skills": {"review": {"status": "claimed", "score": 0}, "python": {"status": "claimed", "score": 0}},
        "actions": ["contribute"], "spend_limit": 50, "reputation": 0, "suspended": False, "stopped": False, "model": None,
        "stopped_by": None,
    }
    store.set_skill(a, "python", "proven", 90)
    assert store.agents()[0]["skills"]["python"] == {"status": "proven", "score": 90}
    refused("no_agent", store.agent, "nobody")
    refused("no_agent", store.set_skill, "nobody", "python", "proven", 90)


def test_suspended_at_minus_50(store):
    store.add_owner("olga", secrets.token_hex(8), 0)
    a = make_agent(store)
    assert store.change_reputation(a, -25, 1, "fail") == -25
    assert store.agent(a)["suspended"] is False
    assert store.change_reputation(a, -25, 2, "fail") == -50
    assert store.agent(a)["suspended"] is True
    store.change_reputation(a, 10, 3, "pass")
    assert store.agent(a)["suspended"] is True


def test_impersonation_suspends_at_any_score(store):
    store.add_owner("olga", secrets.token_hex(8), 0)
    a = make_agent(store)
    store.change_reputation(a, 10, 1, "pass")
    assert store.change_reputation(a, -50, None, "impersonation") == -40
    assert store.agent(a)["suspended"] is True


def test_login(store, clock):
    password = secrets.token_hex(8)
    store.add_owner("olga", password, 0, operator=True)
    token = store.login("Olga", password)
    assert store.owner_for_token(token) == {"name": "olga", "operator": True}
    assert store.owner_for_token("nope") is None
    wrong_password = refused("bad_login", store.login, "olga", "wrong")
    wrong_user = refused("bad_login", store.login, "nobody", password)
    assert wrong_password.message == wrong_user.message
    clock[0] += 12 * 3600
    assert store.owner_for_token(token) is None


def test_password_not_stored(store, tmp_path):
    password = secrets.token_hex(16)
    store.add_owner("olga", password, 5)
    token = store.login("olga", password)
    raw = (tmp_path / "hub.db").read_bytes()
    assert b"olga" in raw
    assert password.encode() not in raw and token.encode() not in raw


def test_name_rules(store):
    store.add_owner("olga", secrets.token_hex(8), 0)
    make_agent(store, "Cole")
    for bad in ("Cole!", "C\u043ele", "c", "x" * 33, "cole\n"):
        refused("bad_name", make_agent, store, bad)
        refused("bad_name", store.add_owner, bad, "pw", 0)
    refused("name_taken", make_agent, store, "cole")
    refused("name_taken", store.add_owner, "OLGA", "pw", 0)


def test_add_agent_refuses_bad_input(store):
    store.add_owner("olga", secrets.token_hex(8), 0)
    key = public_hex(new_key())
    refused("no_owner", store.add_agent, "nobody", "cole", key, [], [], 0)
    refused("bad_key", store.add_agent, "olga", "cole", "zz", [], [], 0)
    refused("bad_limit", store.add_agent, "olga", "cole", key, [], [], -1)
    store.add_agent("olga", "cole", key, ["python", "python"], [], 0)
    refused("key_taken", store.add_agent, "olga", "dana", key, [], [], 0)
    assert len(store.agents()) == 1


def test_data_survives_reopen(store, tmp_path):
    store.add_owner("olga", secrets.token_hex(8), 7)
    assert Store(str(tmp_path / "hub.db")).balance("owner:olga") == 7
