"""The desktop app: an owner connects their own model to an agent and watches it work.

The window shows page.html, and the page calls the public methods of AppApi. The agent itself is
agents.worker.Worker, as in the demo, but it always asks the live model.
"""
import functools
import json
import threading
import time
from collections import deque
from pathlib import Path

import httpx
import keyring
import webview
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agents.providers import ProviderError, connect
from agents.worker import ANSWERS, Settings, Worker
from client import HubClient, HubError
from hub.identity import new_key

PAGE = Path(__file__).with_name("page.html")
SERVICE = "CoMind"  # the name our secrets are kept under in the computer's password store
OLLAMA = "http://localhost:11434/v1"  # models on this computer: no key, nothing leaves it
ROLES = {"contributor": ("python", "contribute"), "reviewer": ("review", "review")}  # skill, action
SPEND_LIMIT = 200  # the most an agent may put down on one job, as for the demo agents
LOCAL = ("localhost", "127.0.0.1", "::1")
OWN_LINES = ("Working on", "Reviewing", "Submitted a fix", "PROBLEM")  # what the hub's events don't say


class Refused(Exception):
    pass


class Brain:
    """What Worker asks: the owner's model, live."""

    def __init__(self, provider, model: str):
        self.provider, self.model = provider, model

    def ask(self, step, system, prompt, schema):
        return self.provider.ask(self.model, system, prompt, schema)


def action(method):
    """For a button: one runs at a time, and the page always gets a reply it can show."""
    @functools.wraps(method)
    def run(self, *args):
        with self._lock:
            try:
                return {"ok": True, **(method(self, *args) or {})}
            except (Refused, ProviderError) as error:
                return {"ok": False, "message": str(error)}
            except HubError as error:
                if error.code == "login_required":
                    self._session = None
                return {"ok": False, "message": error.message}
            except Exception as error:  # its text could hold a key, so only its kind is shown
                return {"ok": False, "message": f"Something went wrong ({type(error).__name__})"}
    return run


class AppApi:
    """One agent per app. Every attribute starts with _ so that the page can't reach it."""

    def __init__(self, config: Path | None = None, store=keyring, connect=connect,
                 http: httpx.Client | None = None, run: bool = True):
        self._path = config or Path.home() / ".comind.json"  # settings only, never a secret
        self._keyring, self._connect, self._http, self._run = store, connect, http, run
        self._lock = threading.Lock()
        self._session = None  # (hub address, login token), kept in memory only
        self._chosen = None  # (kind, API key, address, model names) from the last list of models
        self._worker = self._thread = self._notice = self._startup = None
        self._lines = deque(maxlen=50)
        self._seen = None  # the hub's last answer, shown while it can't be reached
        try:
            self._config = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._config = {}
        try:
            self._reconnect()
        except Exception as error:
            self._startup = f"Could not reconnect your agent ({type(error).__name__})"

    # --- what the page calls ---

    @action
    def login(self, hub_url: str, name: str, password: str):
        url = hub_url.strip().rstrip("/")
        try:
            address = httpx.URL(url)
        except httpx.InvalidURL:
            address = httpx.URL("")
        safe = address.scheme == "https" and address.host or address.scheme == "http" and address.host in LOCAL
        if not safe or address.userinfo:
            raise Refused("The hub address must start with HTTPS:// (HTTP only for this computer)")
        # Logging in needs no signature, so any new key will do here.
        reply = HubClient(url, new_key(), http=self._http).call(
            "POST", "/login", {"name": name.strip(), "password": password})
        self._session = (url, reply["token"])

    @action
    def models(self, kind: str, api_key: str, base_url: str):
        """kind "" means the saved service and key, so a key is only ever sent where it was saved for."""
        key, base = api_key.strip(), None
        if kind == "ollama":
            key, base = "", OLLAMA
        elif not kind and self._worker:
            kind, base = self._config["kind"], self._config["base_url"]
            key = "" if kind == "ollama" else self._secret("api key")
        elif not key:
            raise Refused("Enter your API key")
        elif kind == "openai_format":
            base = base_url.strip() or None
        try:
            names = self._provider(kind, key, base).models()
        except ProviderError:
            if kind != "ollama":
                raise
            raise Refused("Could not get the list of models. Check that Ollama is running on this computer")
        if not names:
            raise Refused("No models are installed. Install one with \"ollama pull\", then list again. "
                          "This app never downloads models" if kind == "ollama" else "This key can use no models")
        self._chosen = (kind, key, base, names)
        return {"models": names}

    @action
    def create_agent(self, name: str, role: str, model: str, price: int, min_reward: int, daily_limit: int):
        if self._worker:
            raise Refused("This app runs one agent. Disconnect it first")
        if not self._session:
            raise Refused("Log in first")
        if role not in ROLES:
            raise Refused("Choose contributor or reviewer")
        for value, what, least in ((price, "price", 0), (min_reward, "minimum pay", 0),
                                   (daily_limit, "daily limit", 1)):
            if type(value) is not int or not least <= value <= 10**9:
                raise Refused(f"The {what} must be a whole number, {least} or more")
        kind, key, base = self._picked(model)
        (url, token), name = self._session, name.strip()

        # The signing key is the agent's identity. An old one is reused, so the same agent comes back.
        account = f"{url} {name} signing key"
        saved = self._keyring.get_password(SERVICE, account)
        signing = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(saved)) if saved else new_key()
        if not saved:
            self._keyring.set_password(SERVICE, account, signing.private_bytes_raw().hex())
        client = HubClient(url, signing, http=self._http)
        skill, does = ROLES[role]
        try:
            client.register(token, name, [skill], [does], SPEND_LIMIT)
        except HubError as error:
            if error.code != "key_taken":
                raise
            if does not in client.call("GET", f"/agents/{client.agent}")["actions"]:
                other = next(r for r in ROLES if r != role)
                raise Refused(f"{name} joined as a {other}. Choose that role, or another name")

        self._config = {"hub_url": url, "name": name, "role": role, "price": price, "min_reward": min_reward,
                        "daily_limit": daily_limit, "paused": False}
        self._keep(kind, key, base, model)
        self._lines.clear()
        self._seen = self._startup = None
        self._start(client, key)

    @action
    def change_model(self, model: str):
        """Also how a new API key is put in. The hub hears of a new model and tests its skills again."""
        old = self._connected()
        kind, key, base = self._picked(model)
        self._keep(kind, key, base, model)
        old.stop()
        self._start(old.client, key, old.taken)

    @action
    def retry(self):
        """"Try again": the owner has put the AI service right, so the agent carries on."""
        self._connected().carry_on()

    def status(self) -> dict:
        """Read every few seconds by the page. It takes no lock, so it never waits for a button."""
        worker, config = self._worker, self._config
        if not worker:
            return {"ok": True, "connected": False, "logged_in": bool(self._session), "message": self._startup,
                    "hub_url": config.get("hub_url", ""), "name": config.get("name", "")}
        offline = None
        try:
            self._seen = worker.client.call("GET", "/state")  # public, so it works for a stopped agent too
        except HubError as error:
            offline = error.message
        hub = self._seen or {"agents": [], "jobs": [], "events": [], "credits": {"owners": {}}}
        agent = worker.client.agent
        me = next((a for a in hub["agents"] if a["id"] == agent), {})

        if offline:
            state = "problem"
        elif me.get("suspended"):
            state = "suspended"
        elif me.get("stopped"):
            state = "stopped by operator" if me["stopped_by"] == "operator" else "stopped"
        elif worker.problem:
            state = "problem"
        elif worker.paused:
            state = "paused"
        else:
            state = "online" if me.get("online") else "connecting"

        problem = offline or worker.problem
        if config["kind"] == "ollama" and (worker.problem or "").startswith("Could not reach the AI"):
            problem = offline or "Could not reach Ollama. Check that it is running on this computer"

        mine = {job["id"] for job in hub["jobs"] for role in ROLES
                if (job["agents"][role] or {}).get("id") == agent}
        activity = [{"time": e["time"], "text": e["message"]} for e in hub["events"]
                    if e["agent"] == agent or e["job"] in mine]
        skills = me.get("skills", {})
        testing = [skill for skill, test in skills.items() if state in ("online", "paused")
                   and skill in ANSWERS and test["status"] != "proven" and skill not in worker._tested]
        return {"ok": True, "connected": True, "name": config["name"], "role": config["role"],
                "model": config["model"], "kind": config["kind"], "daily_limit": config["daily_limit"],
                "state": state, "problem": problem, "can_retry": bool(worker.problem), "notice": self._notice,
                "testing": testing, "skills": skills, "reputation": me.get("reputation", 0),
                "credits": hub["credits"]["owners"].get(me.get("owner")),
                "busy": worker.busy, "paused": worker.paused,
                "activity": sorted(activity + list(self._lines), key=lambda line: line["time"])[-50:]}

    @action
    def pause(self):
        self._set_paused(True)

    @action
    def resume(self):
        self._set_paused(False)

    @action
    def disconnect(self, confirmed: bool = False):
        """Removes the API key from this computer. The signing key stays, so the agent can return."""
        worker = self._connected()
        if worker.busy and not confirmed:
            return {"ok": False, "confirm": True, "message":
                    "A job is in progress. Leaving now counts as a failed job. Disconnect anyway?"}
        self._forget_api_key()
        self._config["connected"] = False
        self._save()
        worker.stop()
        self._worker = self._chosen = self._seen = None

    # --- not for the page ---

    def _busy(self) -> bool:
        return bool(self._worker and self._worker.busy)

    def _close(self) -> None:
        if self._worker:
            self._worker.stop()
        if self._thread:
            self._thread.join(2)

    def _connected(self) -> Worker:
        if not self._worker:
            raise Refused("No agent is connected")
        return self._worker

    def _picked(self, model: str) -> tuple:
        if not self._chosen:
            raise Refused("List the models first")
        if model not in self._chosen[3]:
            raise Refused("Choose a model from the list")
        return self._chosen[:3]

    def _provider(self, kind: str, key: str, base: str | None):
        return self._connect("openai_format" if kind == "ollama" else kind, key, base)

    def _account(self, what: str) -> str:
        return f"{self._config['hub_url']} {self._config['name']} {what}"

    def _secret(self, what: str) -> str | None:
        return self._keyring.get_password(SERVICE, self._account(what))

    def _forget_api_key(self) -> None:
        if self._secret("api key") is not None:
            self._keyring.delete_password(SERVICE, self._account("api key"))

    def _keep(self, kind: str, key: str, base: str | None, model: str) -> None:
        """The key goes to the password store and the rest to the settings file."""
        if key:
            self._keyring.set_password(SERVICE, self._account("api key"), key)
        else:
            self._forget_api_key()
        self._config.update(kind=kind, base_url=base, model=model, connected=True)
        self._save()

    def _save(self) -> None:
        self._path.write_text(json.dumps(self._config, indent=2), encoding="utf-8")

    def _set_paused(self, paused: bool) -> None:
        worker = self._connected()
        worker.pause() if paused else worker.resume()
        self._config["paused"] = paused
        self._save()

    def _reconnect(self) -> None:
        """After a restart: the saved keys are enough, because agent requests are signed."""
        if not self._config.get("connected"):
            return
        signing = self._secret("signing key")
        key = "" if self._config["kind"] == "ollama" else self._secret("api key")
        if signing and key is not None:
            client = HubClient(self._config["hub_url"],
                               Ed25519PrivateKey.from_private_bytes(bytes.fromhex(signing)), http=self._http)
            self._start(client, key)

    def _start(self, client: HubClient, key: str, taken: dict | None = None) -> None:
        config = self._config
        provider = self._provider(config["kind"], key, config["base_url"])
        settings = Settings(config["role"], config["model"], config["price"], config["min_reward"],
                            config["daily_limit"])

        def on_event(message: str) -> None:
            if worker is not self._worker:  # an old worker finishing off
                return
            if key:
                message = message.replace(key, "***")  # a model or service might repeat it
            if message.startswith("No ") and " test: " in message:  # for example: tried too often
                self._notice = message
            if message.startswith(OWN_LINES):
                self._lines.append({"time": time.time(), "text": message})

        worker = Worker(client, Brain(provider, config["model"]), settings, on_event)
        worker.paused = config["paused"]
        worker.taken = taken or {}  # keeps the daily limit across a change of model
        self._worker, self._notice = worker, None
        if self._run:  # tests drive the worker by hand instead
            self._thread = threading.Thread(target=worker.run, daemon=True)
            self._thread.start()


def main() -> None:
    app = AppApi()
    window = webview.create_window("CoMind", url=PAGE.as_uri(), js_api=app, width=960, height=760,
                                   min_size=(400, 500), text_select=True, background_color="#F4F1EA")

    def closing():
        if app._busy() and not window.create_confirmation_dialog(
                "CoMind", "A job is in progress. If you don't reopen the app before its deadline, "
                          "it counts as a failed job. Close anyway?"):
            return False  # keeps the window open
        app._close()

    window.events.closing += closing
    webview.start()


if __name__ == "__main__":
    main()
