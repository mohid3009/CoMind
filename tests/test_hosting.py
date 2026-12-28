"""The parts of the demo that only a public server uses."""
import socket

import demo
from launcher import LocalHub


class FakeHub:
    def __init__(self, *paused):
        self.paused = list(paused)  # one answer per look, in order

    def _request(self, method, path):
        assert path == "/state"
        stopped = self.paused.pop(0)
        return {"agents": [{"stopped": False}, {"stopped": stopped}]}


def test_a_new_round_waits_until_nothing_is_stopped(monkeypatch):
    monkeypatch.setattr(demo.time, "sleep", lambda seconds: None)
    hub = FakeHub(True, True, False)
    demo.stay_open(hub, 0)  # a restart would undo a person's stop
    assert hub.paused == []


def test_a_round_lasts_its_minutes(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(demo.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(demo.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + 30))
    hub = FakeHub(*[False] * 5)
    demo.stay_open(hub, 2)
    assert clock[0] == 120


def test_the_hub_can_use_a_fixed_port():
    hub = LocalHub()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        hub.port = probe.getsockname()[1]
    with hub:
        assert hub.url == f"http://127.0.0.1:{hub.port}"
