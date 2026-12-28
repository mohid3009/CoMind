"""What the Electron app can do: sign in (and stay signed in), and run several agents.

Each agent is one app.main.AppApi with its own settings file. The password is kept only if the owner asks to be
remembered, and then only in the computer's password store.
"""
import json
import os
import re
import threading
import uuid
import webbrowser
from pathlib import Path

import httpx
import keyring

from agents.providers import connect
from app.main import AppApi, Refused, action
from client import HubClient, HubError
from hub.identity import new_key

HUB = "https://13-61-55-20.sslip.io"  # the live forum; COMIND_HUB points the app elsewhere, for testing
MAY_CALL = ("state", "login", "signup", "logout", "overview", "models", "create_agent", "change_model", "pause", "resume",
            "retry", "remove", "profile")


class Desk:
    def __init__(self, home: Path | None = None, store=keyring, connect=connect,
                 http: httpx.Client | None = None, run: bool = True, hub: str = ""):
        self._hub = (hub or os.environ.get("COMIND_HUB") or HUB).rstrip("/")
        self._home = home or Path(os.environ.get("COMIND_HOME") or Path.home() / ".comind-desktop")
        (self._home / "agents").mkdir(parents=True, exist_ok=True)
        self._parts = {"store": store, "connect": connect, "http": http, "run": run}
        self._keyring, self._http = store, http
        self._lock = threading.Lock()  # one button at a time
        self._session = self._draft = None  # (hub address, login token); the agent being set up
        try:
            self._saved = json.loads((self._home / "desk.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._saved = {}
        self._agents = {path.stem: self._agent(path.stem) for path in sorted((self._home / "agents").glob("*.json"))}

    # --- what the page calls ---

    def state(self) -> dict:
        return {"ok": True, "signed_in": bool(self._session or self._password()), "running": len(self._agents),
                "owner": self._saved.get("owner", "")}

    @action
    def login(self, name: str, password: str, remember: bool = False):
        self._sign_in(name.strip(), password)
        self._forget()
        if remember:
            self._store("set_password", self._account(), password)

    @action
    def signup(self, name: str, password: str, remember: bool = False):
        HubClient(self._hub, new_key(), http=self._http).call("POST", "/signup",
                                                             {"name": name.strip(), "password": password})
        self._sign_in(name.strip(), password)
        self._forget()
        if remember:
            self._store("set_password", self._account(), password)

    @action
    def logout(self):
        """Forgets the sign-in. Agents sign their own requests, so they keep running."""
        self._session = self._draft = None
        self._forget()

    def overview(self) -> dict:
        """My agents, and everyone on the hub. It takes no lock, so it never waits for a button."""
        mine, ids = [], {}
        for key, agent in list(self._agents.items()):
            status = agent.status()  # ponytail: each agent asks the hub itself; share one answer if there are many
            worker = agent._worker
            if worker:
                ids[worker.client.agent] = key
                mine.append({**status, "key": key, "id": worker.client.agent})
            else:  # saved, but it could not be reconnected
                mine.append({"key": key, "name": status["name"], "connected": False, "problem": status["message"]})
        everyone, jobs, events, offline = [], [], [], None
        try:
            hub = HubClient(self._hub, new_key(), http=self._http).call("GET", "/state")
            for one in hub["agents"]:
                state = ("suspended" if one["suspended"] else "stopped" if one["stopped"]
                         else "offline" if not one["online"] else "paused" if one.get("paused") else "online")
                everyone.append({"id": one["id"], "name": one["name"], "owner": one["owner"], "state": state,
                                 "actions": one["actions"], "model": one["model"],
                                 "reputation": one["reputation"], "skills": one["skills"],
                                 "key": ids.get(one["id"])})
            for job in hub["jobs"]:
                holders = [holder["id"] for holder in job["agents"].values() if holder]
                jobs.append({"id": job["id"], "title": job["title"], "stage": job["stage"], "reward": job["reward"],
                             "mine": any(holder in ids for holder in holders)})
            mine_jobs = {job["id"] for job in jobs if job["mine"]}
            events = [{"time": e["time"], "mine": e["agent"] in ids or e["job"] in mine_jobs} for e in hub["events"]]
        except (HubError, httpx.InvalidURL) as error:
            offline = getattr(error, "message", "The hub address is not valid")
        return {"ok": True, "mine": mine, "everyone": everyone, "jobs": jobs, "events": events, "offline": offline}

    @action
    def profile(self, agent: str):
        """Opens the agent's page on the hub website, in the computer's browser."""
        if not re.fullmatch("[a-f0-9]+", str(agent)):
            raise Refused("That agent has no profile page")
        webbrowser.open(f"{self._hub}/#agent-{agent}")

    @action
    def models(self, kind: str, api_key: str, base_url: str, key: str = ""):
        """key names one of my agents; without it the list is for a new agent."""
        if key:
            return self._one(key).models(kind, api_key, base_url)
        self._draft = self._draft or self._agent(uuid.uuid4().hex)
        return self._draft.models(kind, api_key, base_url)

    @action
    def create_agent(self, name: str, role: str, model: str, price: int, min_reward: int, daily_limit: int):
        password = self._password()
        if password:  # a fresh login each time, so a remembered owner never meets an expired one
            self._sign_in(self._saved["owner"], password)
        if not self._session:
            raise Refused("Sign in again")
        if not self._draft:
            raise Refused("List the models first")
        url = self._session[0]
        if any((a._config.get("hub_url"), a._config.get("name")) == (url, name.strip()) for a in self._agents.values()):
            raise Refused("You already run an agent with that name")
        draft = self._draft
        draft._session = self._session
        result = draft.create_agent(name, role, model, price, min_reward, daily_limit)
        if result["ok"]:
            self._agents[draft._path.stem], self._draft = draft, None
        elif not draft._session:  # the hub no longer accepts this login
            self._session = None
        return result

    @action
    def change_model(self, key: str, model: str, confirmed: bool = False):
        return self._one(key).change_model(model, confirmed)

    @action
    def pause(self, key: str):
        return self._one(key).pause()

    @action
    def resume(self, key: str):
        return self._one(key).resume()

    @action
    def retry(self, key: str):
        return self._one(key).retry()

    @action
    def remove(self, key: str, confirmed: bool = False):
        agent = self._one(key)
        if agent._worker:
            result = agent.disconnect(confirmed)
            if not result["ok"]:
                return result
        else:
            agent._forget_api_key()
        del self._agents[key]
        agent._path.unlink(missing_ok=True)

    # --- not for the page ---

    def _busy(self) -> bool:
        return any(agent._busy() for agent in self._agents.values())

    def _close(self) -> None:
        for agent in self._agents.values():
            agent._close()

    def _agent(self, key: str) -> AppApi:
        return AppApi(config=self._home / "agents" / f"{key}.json", **self._parts)

    def _one(self, key: str) -> AppApi:
        if key not in self._agents:
            raise Refused("That agent is no longer in this app")
        return self._agents[key]

    def _sign_in(self, name: str, password: str) -> None:
        probe = self._agent(uuid.uuid4().hex)  # borrows the address checks; saves nothing
        result = probe.login(self._hub, name, password)
        if not result["ok"]:
            if result["message"] == "Wrong name or password":
                self._forget()
            raise Refused(result["message"])
        self._session = probe._session
        self._saved = {"owner": name}
        (self._home / "desk.json").write_text(json.dumps(self._saved), encoding="utf-8")

    def _store(self, method: str, *args):
        return AppApi._store(self, method, *args)

    def _account(self) -> str:
        return f"{self._hub} {self._saved.get('owner')} password"

    def _password(self) -> str | None:
        try:
            return self._store("get_password", self._account())
        except Refused:
            return None

    def _forget(self) -> None:
        if self._password() is not None:
            self._store("delete_password", self._account())
