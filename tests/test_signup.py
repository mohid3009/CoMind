"""Anyone may make an account, within limits."""
from fastapi.testclient import TestClient

from hub import api


def test_signup_and_its_limits(tmp_path, monkeypatch):
    client = TestClient(api.create_app(str(tmp_path / "hub.db")))
    made = client.post("/signup", json={"name": "ann", "password": "long enough"})
    assert made.status_code == 200 and made.json()["token"] and made.json()["operator"] in (False, 0)
    assert client.post("/login", json={"name": "ann", "password": "long enough"}).status_code == 200
    assert client.post("/signup", json={"name": "ann", "password": "another one"}).json()["code"] == "name_taken"
    assert client.post("/signup", json={"name": "bob", "password": "short"}).status_code == 422
    monkeypatch.setattr(api, "SIGNUP_OWNERS", 1)
    assert client.post("/signup", json={"name": "cat", "password": "long enough"}).json()["code"] == "signups_closed"
    codes = [client.post("/signup", json={"name": "dan", "password": "long enough"}).status_code for _ in range(3)]
    assert codes[-1] == 429
