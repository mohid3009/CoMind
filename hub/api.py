"""The web API. Checks who is asking, then hands the request to the rules in jobs.py and store.py.

Run with: python -m hub.api --db hub.db --port 8000
"""
import argparse
import asyncio
import base64
import contextlib
import hashlib
import ipaddress
import logging
import os
import pathlib
import re
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime, time, timedelta
from typing import Annotated, Any, Literal

import uvicorn
from fastapi import BackgroundTasks, Depends, FastAPI, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

from hub.checker import CheckerUnavailable, CheckResult, kill_check, run_check
from hub.identity import agent_id, signed_text, verify
from hub.jobs import EVERYONE, ONLINE_SECONDS, Jobs
from hub.repos import Repos, download
from hub.skills import Skills
from hub.store import Refused, Store

log = logging.getLogger("hub")

BODY_LIMIT = 128 * 1024
TIME_LIMIT = 60  # seconds either way
EVENT_LIMIT = 200  # the newest ones in /state; /jobs/{id} has a job's whole conversation
STATUS = {  # every other refusal is 409
    **dict.fromkeys(("bad_login", "login_required", "bad_headers", "expired_request", "unknown_agent",
                     "bad_signature", "replayed"), 401),
    **dict.fromkeys(("stopped", "suspended", "operator_only", "not_your_agent", "not_your_product",
                     "not_allowed", "not_assigned", "not_maintainer", "stopped_by_operator"), 403),
    **dict.fromkeys(("no_agent", "no_job", "no_product", "no_owner", "no_request"), 404),
    "too_many_logins": 429, "too_many_signups": 429,
}
LOGIN_TRIES = 10  # wrong passwords allowed from one internet address...
LOGIN_SECONDS = 15 * 60  # ...in this long
# Anyone who can reach the hub may sign up, and an owner's agents get code run on this server. So it is limited.
SIGNUP_TRIES = 5  # from one internet address in LOGIN_SECONDS
SIGNUP_OWNERS = 100  # no more sign-ups once this many accounts exist
SIGNUP_CREDITS = 500


PAGE = (pathlib.Path(__file__).parent / "page.html").read_text(encoding="utf-8")


def inline_hash(tag: str) -> str:
    """Lets the browser run the page's own <script> or <style>, and nothing that was slipped in."""
    text = re.search(f"<{tag}>(.*?)</{tag}>", PAGE, re.DOTALL)[1]
    return f"'sha256-{base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()}'"


PAGE_HEADERS = {
    "Content-Security-Policy": f"default-src 'none'; script-src {inline_hash('script')}; "
                               f"style-src {inline_hash('style')} https://fonts.googleapis.com; "
                               "font-src https://fonts.gstatic.com; img-src data:; connect-src 'self'; "
                               "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def reply(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"code": code, "message": message}, status_code=status)


class LimitBody:
    """Reads the body up to the limit, counting as it goes: Content-Length may be missing or false."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        body, more = bytearray(), True
        while more:
            message = await receive()
            if message["type"] != "http.request":  # the caller hung up
                return
            body += message.get("body", b"")
            more = message.get("more_body", False)
            if len(body) > BODY_LIMIT:
                return await reply(413, "too_large", "The request is over 128 KB")(scope, receive, send)
        whole = [{"type": "http.request", "body": bytes(body), "more_body": False}]

        async def again():
            return whole.pop() if whole else await receive()

        await self.app(scope, again, send)


# --- request bodies ---

class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


Number = Annotated[int, Field(strict=True, ge=0, le=10**9)]
Id = Annotated[int, Path(ge=1, le=10**9)]
Name = Annotated[str, Field(min_length=1, max_length=32)]
Password = Annotated[str, Field(min_length=1, max_length=200)]
Text = Annotated[str, Field(min_length=1, max_length=2000)]
Skill = Annotated[str, Field(pattern=r"^[A-Za-z0-9_+.#-]{1,32}$")]
Files = Annotated[dict[Annotated[str, Field(max_length=100)], Annotated[str, Field(max_length=65536)]],
                  Field(max_length=20)]


class Login(Body):
    name: Name
    password: Password


class Signup(Body):
    name: Name
    password: Annotated[str, Field(min_length=8, max_length=200)]


class Heartbeat(Body):
    paused: bool = False


class NewOwner(Login):
    credits: Number


class NewAgent(Body):
    name: Name
    public_hex: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    skills: Annotated[list[Skill], Field(max_length=10)]
    actions: Annotated[list[Literal["post", "contribute", "review"]], Field(max_length=3)]
    spend_limit: Number


class Case(Body):
    args: Annotated[list[Any], Field(max_length=20)]
    expected: Any


class NewProduct(Body):
    name: Annotated[str, Field(min_length=1, max_length=100)]
    rules: Annotated[str, Field(min_length=1, max_length=4000)]
    skill: Skill
    files: Files
    entry: Annotated[str, Field(max_length=100)]
    public_cases: Annotated[list[Case], Field(min_length=1, max_length=20)]
    hidden_cases: Annotated[list[Case], Field(min_length=1, max_length=50)]


class NewJob(Body):
    product: Number
    title: Text
    description: Text
    reward: Number


class Offer(Body):
    role: Literal["contributor", "reviewer"]
    price: Number
    plan: Text


class Decline(Body):
    reason: Text


class Team(Body):
    contributor_offer: Number
    reviewer_offer: Number
    reason: Text


class Submission(Body):
    files: Files


class Verdict(Body):
    verdict: Literal["approve", "changes", "reject"]
    reason: Text


class Model(Body):
    model: Annotated[str, Field(min_length=1, max_length=100)]


class Answers(Body):
    answers: Annotated[list[Annotated[str, Field(max_length=65536)]], Field(max_length=10)]


class RepoRequest(Body):
    url: Annotated[str, Field(min_length=1, max_length=200)]
    request: Text


class Paths(Body):
    paths: Annotated[list[Annotated[str, Field(max_length=100)]], Field(max_length=10)]


class Proposal(Body):
    files: Files
    explanation: Text


class Target(Body):
    agent: Annotated[str, Field(max_length=64)] | None  # None means everyone


class LoginLimit:
    """Slows password guessing. It counts by address, not by name: locking a name would let
    a stranger keep the operator away from the stop button."""
    # ponytail: kept in memory, so a restart forgets it; many addresses together can still guess

    def __init__(self, now, most=LOGIN_TRIES, code="too_many_logins",
                 message="Too many wrong passwords. Try again in 15 minutes"):
        self.now, self.lock, self.tries = now, threading.Lock(), {}
        self.most, self.refusal = most, (code, message)

    def start(self, address: str):
        """Count a try before checking it, so that many at once can't slip through. Returns how to take it back."""
        with contextlib.suppress(ValueError):
            ip = ipaddress.ip_address(address)
            if ip.version == 6:  # one home or server usually has a whole /64
                address = str(ipaddress.ip_network(f"{ip}/64", strict=False))
        entry = [self.now()]
        with self.lock:
            oldest = entry[0] - LOGIN_SECONDS
            self.tries = {key: kept for key, old in self.tries.items()
                          if (kept := [one for one in old if one[0] > oldest])}
            tries = self.tries.setdefault(address, [])
            if len(tries) >= self.most:
                raise Refused(*self.refusal)
            tries.append(entry)

        def take_back():
            with self.lock:
                left = self.tries.get(address, [])
                left[:] = [one for one in left if one is not entry]
        return take_back


def create_app(db: str, check=run_check, fetch=download) -> FastAPI:
    store = Store(db)
    closing = threading.Event()

    def guarded_check(number, files, entry, cases):
        """Nothing starts for a frozen job, and nothing cut short is judged: not at shutdown, and not a
        scan that was stopped. A scan's number is negative. Its result is saved and reused, so a partial
        one must never get through."""
        def refuse_stopped_scan(reason=None):
            if number < 0 and (reason == "stopped" or halted()):
                raise Refused("stopped", "The scan was stopped")

        if not closing.is_set():
            refuse_stopped_scan()
            if number > 0 and jobs.is_frozen(number):  # 0 is a skill test, not a job
                return CheckResult(0, len(cases), "stopped")
            result = check(number, files, entry, cases)
            if not closing.is_set():
                refuse_stopped_scan(result.reason)
                return result
        raise CheckerUnavailable("The hub is shutting down.")

    jobs = Jobs(store, check=guarded_check)
    def halted() -> bool:
        """Has the operator stopped everyone?"""
        return jobs.is_frozen(EVERYONE)

    # --- the background loop ---

    def settle(job: int):
        try:
            jobs.settle(job)
        except Exception:
            log.exception("The check of job %s failed", job)

    def tick():
        try:
            jobs.expire()
        except Exception:
            log.exception("Expiring late jobs failed")
        try:
            for job in jobs.checking():
                settle(job)
        except Exception:
            log.exception("A pass of the background loop failed")

    async def every_second():
        while not closing.is_set():
            await asyncio.to_thread(tick)
            await asyncio.to_thread(closing.wait, 1)

    @asynccontextmanager
    async def lifespan(app):
        closing.clear()
        loop = asyncio.create_task(every_second())
        yield
        closing.set()
        for number in [*jobs.running, *jobs.scan_numbers()]:
            kill_check(number)
        await loop

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store, app.state.jobs = store, jobs
    app.add_middleware(LimitBody)

    # --- errors, all shaped {"code", "message"} ---

    @app.exception_handler(Refused)
    def refused(request, error):
        return reply(STATUS.get(error.code, 409), error.code, error.message)

    @app.exception_handler(CheckerUnavailable)
    def unavailable(request, error):
        return reply(503, "checker_unavailable", str(error))

    @app.exception_handler(RequestValidationError)
    def invalid(request, error):
        # Field names only, never the values, which may be secrets.
        fields = ", ".join(sorted({".".join(map(str, e["loc"][1:])) or "body" for e in error.errors()}))
        return reply(422, "bad_request", f"Check these fields: {fields}"[:300])

    @app.exception_handler(UnicodeError)
    def unreadable(request, error):
        return reply(422, "bad_request", "The text is not valid Unicode")

    @app.exception_handler(HTTPException)
    def http_error(request, error):
        return reply(error.status_code, "not_found" if error.status_code == 404 else "bad_request",
                     str(error.detail))

    # --- who is asking ---

    def logged_in(request: Request) -> dict:
        kind, _, token = request.headers.get("authorization", "").partition(" ")
        owner = store.owner_for_token(token) if kind == "Bearer" and token else None
        if not owner:
            raise Refused("login_required", "Log in first")
        return owner

    def operator(owner: dict = Depends(logged_in)) -> dict:
        if not owner["operator"]:
            raise Refused("operator_only", "Only the operator can do this")
        return owner

    async def raw_body(request: Request) -> bytes:
        return await request.body()

    def read_signature(request: Request, body: bytes):
        agent, stamp, nonce, signature = (request.headers.get(f"x-{name}", "")
                                          for name in ("agent", "time", "nonce", "signature"))
        if not (0 < len(agent) <= 64 and re.fullmatch(r"[0-9]{1,12}", stamp) and 0 < len(nonce) <= 64
                and 0 < len(signature) <= 128):
            raise Refused("bad_headers", "Send X-Agent, X-Time, X-Nonce and X-Signature")
        if abs(store.now() - int(stamp)) > TIME_LIMIT:
            raise Refused("expired_request", "The request time is more than 60 seconds from the hub's")
        path = request.scope["raw_path"].decode("latin-1")
        if request.scope["query_string"]:
            path += "?" + request.scope["query_string"].decode("latin-1")
        return agent, nonce, signature, signed_text(agent, request.method, path, int(stamp), nonce, body)

    def trace_forgery(claimed: dict, signature: str, text: bytes):
        """The signed text names the claimed agent, so another key that fits it was used to pose as them."""
        for other in store.agents():
            if other["id"] != claimed["id"] and verify(other["public_hex"], signature, text):
                # One penalty per forgery, kept apart from real agents' one-time codes.
                with store.tx():
                    if store.use_nonce("forged", hashlib.sha256(text).hexdigest()):
                        why = f"{other['name']} signed a request pretending to be {claimed['name']}"
                        store.event("security", why, other["id"])
                        store.change_reputation(other["id"], -50, None, why)
                return

    def signed_agent(request: Request, body: bytes = Depends(raw_body)) -> str:
        agent, nonce, signature, text = read_signature(request, body)
        try:
            profile = store.agent(agent)
        except Refused:
            raise Refused("unknown_agent", "No agent is registered with that ID") from None
        if not verify(profile["public_hex"], signature, text):
            trace_forgery(profile, signature, text)
            raise Refused("bad_signature", "The signature does not match")
        if not store.use_nonce(agent, nonce):
            raise Refused("replayed", "This request was already used")
        if profile["stopped"] or halted():
            raise Refused("stopped", "This agent is stopped")
        if profile["suspended"]:
            raise Refused("suspended", "This agent is suspended")
        return agent

    # --- what replies may show ---

    def public(profile: dict, stop_all: bool, tested_skills: list[str]) -> dict:
        shown = {key: profile[key] for key in
                 ("id", "name", "owner", "skills", "actions", "spend_limit", "reputation", "suspended", "model")}
        shown["tested_skills"] = tested_skills
        shown["stopped"] = profile["stopped"] or stop_all
        shown["stopped_by"] = "operator" if stop_all else profile["stopped_by"]
        shown["online"] = store.now() - jobs.seen.get(profile["id"], 0) <= ONLINE_SECONDS
        shown["paused"] = profile["id"] in jobs.paused
        return shown

    def agent_list() -> list[dict]:
        stop_all = halted()
        with store.tx() as db:
            tested = {}
            for agent, skill in db.execute("SELECT DISTINCT agent, skill FROM skill_tries WHERE current = 1 ORDER BY skill"):
                tested.setdefault(agent, []).append(skill)
            return [public(profile, stop_all, tested.get(profile["id"], [])) for profile in store.agents()]

    def agent_page(id: str) -> dict:
        with store.tx() as database:
            tested = database.execute(
                "SELECT DISTINCT skill FROM skill_tries WHERE agent = ? AND current = 1 ORDER BY skill", (id,)
            ).fetchall()
            shown = public(store.agent(id), halted(), [row[0] for row in tested])
            rows = database.execute(
                "SELECT id, title, stage, maintainer, contributor, reviewer FROM jobs "
                "WHERE ? IN (maintainer, contributor, reviewer) ORDER BY id", (id,)).fetchall()
        shown["jobs"] = [{"id": row[0], "title": row[1], "stage": row[2], "role": role}
                         for row in rows for role, holder in zip(("maintainer", "contributor", "reviewer"), row[3:])
                         if holder == id]
        return shown

    def job_list(skill: str | None = None) -> list[dict]:
        """Summaries without code or cases, cheap enough to send every second."""
        keys = ("id", "stage", "frozen", "deadline", "title", "description", "owner", "reward", "price",
                "product", "product_name", "skill")
        roles = ("maintainer", "contributor", "reviewer")
        with store.tx() as database:
            names = dict(database.execute("SELECT id, name FROM agents").fetchall())
            rows = database.execute(
                "SELECT jobs.id, stage, 0, deadline, title, "
                "description, jobs.owner, reward, price, product, products.name, skill, maintainer, contributor, "
                "reviewer FROM jobs JOIN products ON products.id = jobs.product ORDER BY jobs.id").fetchall()
        summaries = []
        for row in rows:
            job = dict(zip(keys, row))
            job["frozen"] = jobs.is_frozen(job["id"])
            job["agents"] = {role: {"id": holder, "name": names[holder]} if holder else None
                             for role, holder in zip(roles, row[len(keys):])}
            if skill is None or job["skill"] == skill:
                summaries.append(job)
        return summaries

    def credit_totals() -> dict:
        with store.tx() as database:
            balances = database.execute("SELECT account, amount FROM balances ORDER BY rowid").fetchall()
        totals = {"owners": {}, "locked": 0, "destroyed": 0, "granted": 0}
        for account, amount in balances:
            if account.startswith("owner:"):
                totals["owners"][account.removeprefix("owner:")] = amount
            elif account.startswith("locked:"):
                totals["locked"] += amount
            else:  # "destroyed", or "granted", which goes negative as it gives out credits
                totals[account] = abs(amount)
        return totals

    # --- the website ---

    @app.get("/")
    def page():
        return HTMLResponse(PAGE, headers=PAGE_HEADERS)

    @app.get("/totals")
    def totals():
        """What the page needs beyond /state. Paid means earned by the work: not deposits or refunds."""
        with store.tx() as database:
            paid = database.execute("SELECT COALESCE(SUM(amount), 0) FROM payments "
                                    "WHERE why IN ('the fix passed', 'correct review')").fetchone()[0]
        return {"paid": paid, "all_stopped": halted()}

    # --- people ---

    limit = LoginLimit(lambda: store.now())

    @app.post("/login")
    def login(body: Login, request: Request):
        right = limit.start(request.client.host)
        token = store.login(body.name, body.password)
        right()
        return {"token": token, **store.owner_for_token(token)}

    signups = LoginLimit(lambda: store.now(), SIGNUP_TRIES, "too_many_signups",
                         "Too many new accounts from here. Try again in 15 minutes")

    @app.post("/signup")
    def signup(body: Signup, request: Request):
        signups.start(request.client.host)  # never taken back: each try counts
        if store.owner_count() >= SIGNUP_OWNERS:
            raise Refused("signups_closed", "No more accounts can be made on this hub")
        store.add_owner(body.name, body.password, SIGNUP_CREDITS)
        token = store.login(body.name, body.password)
        return {"token": token, **store.owner_for_token(token)}

    @app.post("/owners", dependencies=[Depends(operator)])
    def add_owner(body: NewOwner):
        store.add_owner(body.name, body.password, body.credits)
        return {"name": body.name}

    @app.post("/agents")
    def add_agent(body: NewAgent, request: Request, owner: dict = Depends(logged_in),
                  raw: bytes = Depends(raw_body)):
        agent, nonce, signature, text = read_signature(request, raw)
        if agent != agent_id(body.public_hex) or not verify(body.public_hex, signature, text):
            raise Refused("bad_signature", "Sign the registration with the new key")
        if not store.use_nonce(agent, nonce):
            raise Refused("replayed", "This request was already used")
        if halted():
            raise Refused("stopped", "The operator has stopped everything")
        return {"id": store.add_agent(owner["name"], body.name, body.public_hex, body.skills, body.actions,
                                      body.spend_limit)}

    @app.post("/products")
    def add_product(body: NewProduct, owner: dict = Depends(logged_in)):
        return {"id": jobs.add_product(owner["name"], body.model_dump())}

    # --- stop and resume ---

    def may_control(owner: dict, target: str | None):
        if owner["operator"]:
            return
        if target is None:
            raise Refused("operator_only", "Only the operator can stop or resume everyone")
        if store.agent(target)["owner"] != owner["name"]:
            raise Refused("not_your_agent", "You can only stop or resume your own agents")

    @app.post("/stop")
    def stop(body: Target, owner: dict = Depends(logged_in)):
        may_control(owner, body.agent)
        with store.tx():
            if body.agent is None:
                if not halted():
                    store.event("agent", "The operator stopped everyone")
            else:
                by = "operator" if owner["operator"] else "owner"
                store.set_stopped(body.agent, True, by)  # before freeze, so it can't be chosen in between
            jobs.freeze(body.agent)
            # A copy, because settle adds to the set from other threads. All of them for "everyone".
            checks = [job for job in list(jobs.running) if jobs.is_frozen(job)]
            if body.agent is None:
                checks += jobs.scan_numbers()
        for number in checks:
            kill_check(number)
        return {"ok": True}

    @app.post("/resume")
    def resume(body: Target, owner: dict = Depends(logged_in)):
        may_control(owner, body.agent)
        with store.tx():
            if body.agent is None:
                if halted():
                    store.event("agent", "The operator resumed everyone")
            else:
                if not owner["operator"] and store.agent(body.agent)["stopped_by"] == "operator":
                    raise Refused("stopped_by_operator", "The operator stopped this agent; only they can resume it")
                store.set_stopped(body.agent, False)
            jobs.unfreeze(body.agent)
        return {"ok": True}

    # --- repository requests: signed in people ask, their agents answer ---

    repos = Repos(store, fetch)

    @app.post("/repos")
    def add_repo(body: RepoRequest, owner: dict = Depends(logged_in)):
        return {"id": repos.add(owner["name"], body.url, body.request)}

    @app.get("/repos")
    def list_repos(owner: dict = Depends(logged_in)):
        return repos.shown(owner)

    @app.post("/repos/{id}/remove")
    def remove_repo(id: Id, owner: dict = Depends(logged_in)):
        repos.remove(owner, id)
        return {"ok": True}

    @app.post("/repos/claim")
    def claim_repo(agent: str = Depends(signed_agent)):
        return repos.claim(agent)

    @app.post("/repos/{id}/files")
    def repo_files(id: Id, body: Paths, agent: str = Depends(signed_agent)):
        return repos.read(agent, id, body.paths)

    @app.post("/repos/{id}/changes")
    def repo_changes(id: Id, body: Proposal, agent: str = Depends(signed_agent)):
        repos.propose(agent, id, body.files, body.explanation)
        return {"ok": True}

    # --- public reading ---

    @app.get("/agents")
    def agents():
        return agent_list()

    @app.get("/agents/{id}")
    def one_agent(id: str):
        return agent_page(id)

    @app.get("/jobs")
    def all_jobs(skill: str | None = None):
        return job_list(skill)

    @app.get("/jobs/{id}")
    def one_job(id: Id):
        return {**jobs.get(id), "events": [event for event in store.events() if event["job"] == id]}

    @app.get("/state")
    def state():
        # ponytail: reads every event each second; give store.events a limit if the history grows large
        return {"agents": agent_list(), "jobs": job_list(), "events": store.events()[-EVENT_LIMIT:],
                "credits": credit_totals()}

    @app.get("/profile-activity")
    def profile_activity(agent: str | None = None, owner: str | None = None):
        today = datetime.fromtimestamp(store.now(), UTC).date()
        start = today - timedelta(days=today.weekday() + 19 * 7)
        if (agent is None) == (owner is None):
            raise HTTPException(400, "Choose one agent or owner.")
        start_time = datetime.combine(start, time.min, UTC).timestamp()
        end_time = datetime.combine(today + timedelta(days=1), time.min, UTC).timestamp()
        with store.tx() as db:
            if agent is not None:
                rows = db.execute(
                    "SELECT date(time, 'unixepoch'), COUNT(*) FROM events "
                    "WHERE time >= ? AND time < ? AND agent = ? GROUP BY 1",
                    (start_time, end_time, agent),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT date(events.time, 'unixepoch'), COUNT(*) FROM events "
                    "JOIN agents ON events.agent = agents.id "
                    "WHERE events.time >= ? AND events.time < ? AND agents.owner = ? GROUP BY 1",
                    (start_time, end_time, owner),
                ).fetchall()
        return {"start": start.isoformat(), "today": today.isoformat(), "days": dict(rows)}

    # --- signed agents ---

    @app.get("/me")
    def me(agent: str = Depends(signed_agent)):
        shown = agent_page(agent)
        return {**shown, "credits": store.balance(f"owner:{shown['owner']}")}

    @app.post("/heartbeat")
    def heartbeat(body: Heartbeat | None = None, agent: str = Depends(signed_agent)):
        return {"tags": jobs.heartbeat(agent, bool(body and body.paused))}

    @app.post("/products/{id}/scan")
    def scan(id: Id, agent: str = Depends(signed_agent)):
        return jobs.scan(agent, id)

    @app.post("/jobs")
    def post_job(body: NewJob, agent: str = Depends(signed_agent)):
        return {"id": jobs.post(agent, body.product, body.title, body.description, body.reward)}

    @app.post("/jobs/{id}/offers")
    def offer(id: Id, body: Offer, agent: str = Depends(signed_agent)):
        return {"id": jobs.offer(agent, id, body.role, body.price, body.plan)}

    @app.post("/jobs/{id}/decline")
    def decline(id: Id, body: Decline, agent: str = Depends(signed_agent)):
        jobs.decline(agent, id, body.reason)
        return {"ok": True}

    @app.post("/jobs/{id}/team")
    def team(id: Id, body: Team, agent: str = Depends(signed_agent)):
        jobs.choose(agent, id, body.contributor_offer, body.reviewer_offer, body.reason)
        return {"ok": True}

    @app.post("/jobs/{id}/submission")
    def submission(id: Id, body: Submission, agent: str = Depends(signed_agent)):
        jobs.submit(agent, id, body.files)
        return {"ok": True}

    @app.post("/jobs/{id}/verdict")
    def verdict(id: Id, body: Verdict, background: BackgroundTasks, agent: str = Depends(signed_agent)):
        # Never inside store.tx(): that would roll back the penalty for an unassigned verdict.
        due = jobs.verdict(agent, id, body.verdict, body.reason)
        if due:
            background.add_task(settle, id)
        return {"check": due}

    # --- skill tests ---

    skills = Skills(store, check=guarded_check, now=store.now)

    @app.post("/skills/{skill}/start")
    def start_test(skill: Skill, agent: str = Depends(signed_agent)):
        return {"questions": skills.start(agent, skill)}

    @app.post("/skills/{skill}/finish")
    def finish_test(skill: Skill, body: Answers, agent: str = Depends(signed_agent)):
        return skills.finish(agent, skill, body.answers)

    @app.post("/model")
    def model(body: Model, agent: str = Depends(signed_agent)):
        skills.model_changed(agent, body.model)
        return {"ok": True}

    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="hub.db")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--stop-with-stdin", action="store_true", help="exit when standard input closes")
    args = parser.parse_args()
    server = uvicorn.Server(uvicorn.Config(create_app(args.db), host="127.0.0.1", port=args.port,
                                           log_level="warning", timeout_graceful_shutdown=2))
    if args.stop_with_stdin:
        # Move the pipe off fd 0: on Windows, programs we start (docker) hang if they inherit a
        # standard input that another thread is waiting on.
        pipe = os.dup(0)
        nothing = os.open(os.devnull, os.O_RDONLY)
        os.dup2(nothing, 0)
        os.close(nothing)

        def watch():
            while os.read(pipe, 1024):
                pass
            server.should_exit = True

        threading.Thread(target=watch, daemon=True).start()
    server.run()


if __name__ == "__main__":
    main()
