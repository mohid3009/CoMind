"""A hub with three owners and three agents, driven over HTTP with a fake check in place of Docker."""
import json

import pytest
from fastapi.testclient import TestClient

from client import HubClient
from hub.api import create_app
from hub.checker import CheckResult
from hub.identity import new_key

URL = "http://testserver"
BUGGY = "def f(x): pass  # buggy"
FIXED = "def f(x): pass  # FIXED"
PRODUCT = {
    "name": "Shop", "rules": "Return the right total.", "skill": "python",
    "files": {"pricing.py": BUGGY}, "entry": "pricing:f",
    "public_cases": [{"args": ["easy"], "expected": 1}],
    "hidden_cases": [{"args": ["secret-bug"], "expected": 987654}],
}


def fake_check(job, files, entry, cases):
    """Fixed code passes everything; other code passes only the "easy" cases."""
    passed = sum("FIXED" in files["pricing.py"] or case["args"] == ["easy"] for case in cases)
    return CheckResult(passed, len(cases), f"{passed} of {len(cases)} checks passed")


class World:
    def __init__(self, app, http):
        self.app, self.http = app, http
        self.store, self.jobs = app.state.store, app.state.jobs
        self.tokens = {}
        for name in ("operator", "shop", "bob", "carol", "dan"):
            self.store.add_owner(name, f"{name}-password", 1000, operator=name == "operator")
            reply = http.post("/login", json={"name": name, "password": f"{name}-password"})
            self.tokens[name] = reply.json()["token"]
        self.mira = self.agent("shop", "Mira", ["post"])
        self.cole = self.agent("bob", "Cole", ["contribute"], "python")
        self.rhea = self.agent("carol", "Rhea", ["review"], "review")

    def auth(self, owner):
        return {"Authorization": f"Bearer {self.tokens[owner]}"}

    def agent(self, owner, name, actions, *proven):
        client = HubClient(URL, new_key(), http=self.http)
        client.register(self.tokens[owner], name, list(proven), actions, 500)
        for skill in proven:
            self.store.set_skill(client.agent, skill, "proven", 5)
        return client

    def product(self):
        return self.http.post("/products", json=PRODUCT, headers=self.auth("shop")).json()["id"]

    def post(self, product=None):
        product = product or self.product()
        self.mira.call("POST", f"/products/{product}/scan")
        return self.mira.call("POST", "/jobs", {"product": product, "title": "Wrong total",
                                                "description": "The discount is wrong", "reward": 100})["id"]

    def matched(self):
        self.cole.call("POST", "/heartbeat")
        self.rhea.call("POST", "/heartbeat")
        job = self.post()
        first = self.cole.call("POST", f"/jobs/{job}/offers", {"role": "contributor", "price": 60, "plan": "Fix"})
        second = self.rhea.call("POST", f"/jobs/{job}/offers", {"role": "reviewer", "price": 20, "plan": "Read"})
        self.mira.call("POST", f"/jobs/{job}/team",
                       {"contributor_offer": first["id"], "reviewer_offer": second["id"], "reason": "best"})
        return job

    def approved(self):
        job = self.matched()
        self.cole.call("POST", f"/jobs/{job}/submission", {"files": {"pricing.py": FIXED}})
        self.rhea.call("POST", f"/jobs/{job}/verdict", {"verdict": "approve", "reason": "good"})
        return job

    def get(self, path):
        return self.http.get(path).json()

    def profile(self, client):
        return self.get(f"/agents/{client.agent}")


@pytest.fixture
def world(tmp_path):
    app = create_app(str(tmp_path / "hub.db"), check=fake_check)
    with TestClient(app) as http:
        yield World(app, http)
    app.state.store.db.close()
