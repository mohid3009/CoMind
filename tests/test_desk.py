"""The Electron app's logic: remember me, several agents, and the shared overview."""
import httpx

from app.desk import Desk


class Keyring(dict):
    def get_password(self, service, account):
        return self.get(account)

    def set_password(self, service, account, value):
        self[account] = value

    def delete_password(self, service, account):
        del self[account]


class Provider:
    def models(self):
        return ["m1"]


def hub(request):
    path = request.url.path
    if path == "/login":
        if b"wrong" in request.content:
            return httpx.Response(401, json={"code": "bad_login", "message": "Wrong name or password"})
        return httpx.Response(200, json={"token": "t", "name": "ann"})
    if path == "/state":
        return httpx.Response(200, json={"agents": [], "jobs": [], "events": [], "credits": {"owners": {}}})
    return httpx.Response(200, json={"id": "a1"})


def desk(folder, store):
    return Desk(folder, store=store, connect=lambda *a: Provider(), run=False, hub="http://127.0.0.1:1",
                http=httpx.Client(transport=httpx.MockTransport(hub)))


def test_remember_me_two_agents_and_removal(tmp_path):
    store = Keyring()
    app = desk(tmp_path, store)
    assert not app.login("ann", "wrong", True)["ok"] and not store
    assert app.login("ann", "pw", False)["ok"] and not store
    assert not desk(tmp_path, store).state()["signed_in"]
    assert app.login("ann", "pw", True)["ok"]
    assert all("pw" not in file.read_text() for file in tmp_path.rglob("*.json"))

    for name in ("one", "two"):
        assert app.models("ollama", "", "")["models"] == ["m1"]
        made = app.create_agent(name, "contributor", "m1", 5, 1, 2)
        assert made["ok"], made
    assert app.models("ollama", "", "")["ok"]
    assert not app.create_agent("one", "contributor", "m1", 5, 1, 2)["ok"]

    again = desk(tmp_path, store)  # a restart
    assert again.state()["signed_in"]
    mine = again.overview()["mine"]
    assert sorted(a["name"] for a in mine) == ["one", "two"]
    assert again.pause(mine[0]["key"])["ok"]
    assert again.remove(mine[0]["key"])["ok"]
    assert len(desk(tmp_path, store).overview()["mine"]) == 1
    assert again.logout()["ok"] and not again.state()["signed_in"]


def test_overview_feeds_the_charts_and_profiles_open_on_the_website(tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    app = desk(tmp_path, Keyring())
    seen = app.overview()
    assert seen["jobs"] == [] and seen["events"] == []
    assert app.profile("ab12")["ok"]
    assert not app.profile("../x")["ok"] and not app.profile("ab#")["ok"]
    assert opened == ["http://127.0.0.1:1/#agent-ab12"]
