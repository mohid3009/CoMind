"""The hub's database: owners, agents, credits, reputation and events."""
import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager

from hub.identity import agent_id

NAME = re.compile(r"[A-Za-z0-9-]{2,32}")
TOKEN_SECONDS = 12 * 3600
NONCE_SECONDS = 120
SUSPEND_AT = -50

SCHEMA = """
CREATE TABLE IF NOT EXISTS owners (name TEXT PRIMARY KEY COLLATE NOCASE, salt BLOB, hash BLOB, operator INTEGER);
CREATE TABLE IF NOT EXISTS tokens (hash TEXT PRIMARY KEY, owner TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS agents (id TEXT PRIMARY KEY, name TEXT UNIQUE COLLATE NOCASE, owner TEXT,
    public_hex TEXT, actions TEXT, spend_limit INTEGER, reputation INTEGER DEFAULT 0,
    suspended INTEGER DEFAULT 0, stopped INTEGER DEFAULT 0, model TEXT, stopped_by TEXT);
CREATE TABLE IF NOT EXISTS skills (agent TEXT, skill TEXT, status TEXT, score INTEGER, PRIMARY KEY (agent, skill));
CREATE TABLE IF NOT EXISTS balances (account TEXT PRIMARY KEY COLLATE NOCASE, amount INTEGER);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, time REAL, kind TEXT, message TEXT,
    agent TEXT, job INTEGER, quote TEXT);
CREATE TABLE IF NOT EXISTS nonces (agent TEXT, nonce TEXT, time REAL, PRIMARY KEY (agent, nonce));
"""


class Refused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _hash_password(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _check_name(name: str) -> None:
    if not NAME.fullmatch(name):
        raise Refused("bad_name", "Names use 2 to 32 letters, digits or hyphens")


class Store:
    def __init__(self, path: str, now=time.time):
        self.now = now
        # isolation_level=None: we start and end transactions ourselves, in tx().
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()
        self.depth = 0

    @contextmanager
    def tx(self):
        """All writes inside are saved together or not at all. Only the outermost tx() saves."""
        with self.lock:
            if self.depth == 0:
                self.db.execute("BEGIN")
            self.depth += 1
            try:
                yield self.db
                if self.depth == 1:
                    self.db.execute("COMMIT")
            except BaseException:
                if self.depth == 1 and self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                raise
            finally:
                self.depth -= 1

    def add_owner(self, name: str, password: str, credits: int, operator: bool = False) -> None:
        _check_name(name)
        salt = secrets.token_bytes(16)
        hashed = _hash_password(password, salt)
        with self.tx() as db:
            try:
                db.execute("INSERT INTO owners VALUES (?, ?, ?, ?)", (name, salt, hashed, operator))
            except sqlite3.IntegrityError:
                raise Refused("name_taken", "That name is taken") from None
            self.move("granted", f"owner:{name}", credits, None, "starting credits")

    def owner_count(self) -> int:
        with self.tx() as db:
            return db.execute("SELECT COUNT(*) FROM owners").fetchone()[0]

    def login(self, name: str, password: str) -> str:
        with self.tx() as db:
            row = db.execute("SELECT name, salt, hash FROM owners WHERE name = ?", (name,)).fetchone()
        # Hash even for an unknown name, so the reply time does not reveal which names exist.
        owner, salt, hashed = row or (None, b"no such owner", b"")
        if not secrets.compare_digest(_hash_password(password, salt), hashed):
            raise Refused("bad_login", "Wrong name or password")
        token = secrets.token_urlsafe(32)
        with self.tx() as db:
            db.execute("INSERT INTO tokens VALUES (?, ?, ?)",
                       (_hash_token(token), owner, self.now() + TOKEN_SECONDS))
        return token

    def owner_for_token(self, token: str) -> dict | None:
        with self.tx() as db:
            row = db.execute(
                "SELECT owners.name, owners.operator FROM tokens JOIN owners ON owners.name = tokens.owner "
                "WHERE tokens.hash = ? AND tokens.expires > ?", (_hash_token(token), self.now())).fetchone()
        return {"name": row[0], "operator": bool(row[1])} if row else None

    def add_agent(self, owner, name, public_hex, skills: list[str], actions: list[str], spend_limit: int) -> str:
        _check_name(name)
        if name.lower() == "hub":  # the website shows the hub as a speaker with this name
            raise Refused("bad_name", "That name is reserved")
        if not re.fullmatch(r"[0-9a-f]{64}", public_hex):
            raise Refused("bad_key", "The public key must be 64 lowercase hex characters")
        if not isinstance(spend_limit, int) or spend_limit < 0:
            raise Refused("bad_limit", "The spend limit must be a whole number, 0 or more")
        new_id = agent_id(public_hex)
        with self.tx() as db:
            row = db.execute("SELECT name FROM owners WHERE name = ?", (owner,)).fetchone()
            if not row:
                raise Refused("no_owner", "No such owner")
            if db.execute("SELECT 1 FROM agents WHERE id = ?", (new_id,)).fetchone():
                raise Refused("key_taken", "That key is already registered")
            try:
                db.execute("INSERT INTO agents (id, name, owner, public_hex, actions, spend_limit) "
                           "VALUES (?, ?, ?, ?, ?, ?)",
                           (new_id, name, row[0], public_hex, json.dumps(actions), spend_limit))
            except sqlite3.IntegrityError:
                raise Refused("name_taken", "That name is taken") from None
            for skill in skills:
                self.set_skill(new_id, skill, "claimed", 0)
            self.event("agent", f"{name} joined, owned by {row[0]}", new_id)
        return new_id

    def set_skill(self, agent: str, skill: str, status: str, score: int) -> None:
        with self.tx() as db:
            self.agent(agent)  # refuses an unknown agent
            db.execute("INSERT OR REPLACE INTO skills VALUES (?, ?, ?, ?)", (agent, skill, status, score))

    def set_stopped(self, agent: str, stopped: bool, by: str = "owner") -> None:
        """by is "owner" or "operator". An operator's stop stays the operator's until it is lifted."""
        with self.tx() as db:
            profile = self.agent(agent)
            name = profile["name"]
            if profile["stopped_by"] == "operator":
                by = "operator"
            db.execute("UPDATE agents SET stopped = ?, stopped_by = ? WHERE id = ?",
                       (stopped, by if stopped else None, agent))
            self.event("agent", f"{name} was {'stopped' if stopped else 'resumed'}", agent)

    def agent(self, id: str) -> dict:
        with self.tx() as db:
            row = db.execute(
                "SELECT id, name, owner, public_hex, actions, spend_limit, reputation, suspended, stopped, model, "
                "stopped_by "
                "FROM agents WHERE id = ?", (id,)).fetchone()
            if not row:
                raise Refused("no_agent", "No such agent")
            skills = db.execute("SELECT skill, status, score FROM skills WHERE agent = ?", (id,)).fetchall()
        return {
            "id": row[0], "name": row[1], "owner": row[2], "public_hex": row[3],
            "skills": {skill: {"status": status, "score": score} for skill, status, score in skills},
            "actions": json.loads(row[4]), "spend_limit": row[5], "reputation": row[6],
            "suspended": bool(row[7]), "stopped": bool(row[8]), "model": row[9], "stopped_by": row[10],
        }

    def agents(self) -> list[dict]:
        with self.tx() as db:
            return [self.agent(row[0]) for row in db.execute("SELECT id FROM agents ORDER BY rowid").fetchall()]

    def move(self, source: str, target: str, amount: int, job: int | None, why: str) -> None:
        if not isinstance(amount, int) or amount < 0:
            raise Refused("bad_amount", "Credits must be a whole number, 0 or more")
        if amount == 0:  # for example a 5% fee that rounds down to nothing
            return
        with self.tx() as db:
            # "granted" is where credits come from, so it is the one account allowed below zero.
            if source != "granted" and self.balance(source) < amount:
                raise Refused("insufficient_credits", "Not enough credits")
            for account, change in ((source, -amount), (target, amount)):
                db.execute("INSERT INTO balances VALUES (?, ?) "
                           "ON CONFLICT (account) DO UPDATE SET amount = amount + excluded.amount",
                           (account, change))
            self.event("credits", f"{amount} credits from {source} to {target}: {why}", job=job)

    def balance(self, account: str) -> int:
        with self.tx() as db:
            row = db.execute("SELECT amount FROM balances WHERE account = ?", (account,)).fetchone()
        return row[0] if row else 0

    def change_reputation(self, agent: str, delta: int, job: int | None, why: str) -> int:
        with self.tx() as db:
            new = self.agent(agent)["reputation"] + delta
            # A single penalty of 50 (proven impersonation) suspends at any score. Suspension stays.
            suspend = new <= SUSPEND_AT or delta <= SUSPEND_AT
            db.execute("UPDATE agents SET reputation = ?, suspended = suspended OR ? WHERE id = ?",
                       (new, suspend, agent))
            self.event("reputation", f"reputation {delta:+d}, now {new}: {why}", agent, job)
        return new

    def event(self, kind: str, message: str, agent: str | None = None, job: int | None = None,
              quote: str | None = None) -> None:
        """message is always the hub's own words. Anything an agent wrote goes in quote."""
        with self.tx() as db:
            db.execute("INSERT INTO events (time, kind, message, agent, job, quote) VALUES (?, ?, ?, ?, ?, ?)",
                       (self.now(), kind, message, agent, job, quote))

    def events(self) -> list[dict]:
        keys = ("id", "time", "kind", "message", "agent", "job", "quote")
        with self.tx() as db:
            rows = db.execute("SELECT id, time, kind, message, agent, job, quote FROM events ORDER BY id").fetchall()
        return [dict(zip(keys, row)) for row in rows]

    def use_nonce(self, agent: str, nonce: str) -> bool:
        with self.tx() as db:
            db.execute("DELETE FROM nonces WHERE time < ?", (self.now() - NONCE_SECONDS,))
            added = db.execute("INSERT OR IGNORE INTO nonces VALUES (?, ?, ?)", (agent, nonce, self.now()))
            return added.rowcount == 1
