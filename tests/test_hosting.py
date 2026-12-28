"""The parts of the demo that only a public server uses."""
import socket

import httpx
import pytest

import demo
from launcher import LocalHub


class FakeHub:
    def __init__(self, *looks, exit_code=None):
        self.looks = list(looks)  # what is stopped at each look: "one", "all", None, or an error
        self.process = self
        self.poll = lambda: exit_code

    def _request(self, method, path):
        if path == "/totals":
            return {"all_stopped": self.look == "all"}
        assert path == "/state"
        self.look = self.looks.pop(0)
        if isinstance(self.look, Exception):
            raise self.look
        return {"agents": [{"stopped": False}, {"stopped": True}] if self.look == "one" else []}


def test_a_new_round_waits_until_nothing_is_stopped(monkeypatch):
    monkeypatch.setattr(demo.time, "sleep", lambda seconds: None)
    # "all" can be stopped before any agent has joined, and a slow hub doesn't mean nothing is stopped.
    hub = FakeHub("one", "all", httpx.ReadTimeout("slow"), "one", None)
    demo.stay_open(hub, 0)  # a restart would undo a person's stop
    assert hub.looks == []


def test_a_round_ends_when_its_hub_has_died():
    with pytest.raises(httpx.HTTPError):
        demo.stay_open(FakeHub(httpx.ConnectError("gone"), exit_code=1), 0)


@pytest.mark.parametrize("error", [demo.Failed("no"), httpx.ReadTimeout("slow")])
def test_a_failed_round_also_waits(monkeypatch, error):
    def fail(*args):
        raise error

    waited = []
    monkeypatch.setattr(demo, "run", fail)
    monkeypatch.setattr(demo, "stay_open", lambda hub, minutes: waited.append(minutes))
    monkeypatch.setattr(demo.DemoHub, "__enter__", lambda self: self)
    monkeypatch.setattr(demo.DemoHub, "__exit__", lambda self, *error: None)
    monkeypatch.setattr(demo.DemoHub, "url", "x", raising=False)
    monkeypatch.setattr(demo.DemoHub, "operator_password", "x", raising=False)
    monkeypatch.setattr(demo.sys, "argv", ["demo.py", "--serve", "--minutes", "30"])
    monkeypatch.setattr(demo.sys.stdin, "isatty", lambda: False, raising=False)
    monkeypatch.setenv("AGENT_MODEL", "x")
    assert demo.main() == 1 and waited == [0]


def test_a_round_lasts_its_minutes(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(demo.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(demo.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + 30))
    hub = FakeHub(*[None] * 5)
    demo.stay_open(hub, 2)
    assert clock[0] == 120


def test_the_hub_can_use_a_fixed_port():
    hub = LocalHub()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        hub.port = probe.getsockname()[1]
    with hub:
        assert hub.url == f"http://127.0.0.1:{hub.port}"
