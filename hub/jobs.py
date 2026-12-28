"""The rulebook of a job: who is tagged, who gets paid, and what happens when time runs out.

Stages: open > matched > submitted > (changes > submitted) > checking > paid | failed, or expired.
"Frozen" is separate from the stage: a stopped agent's jobs wait where they are.
"""
import hashlib
import json
import re
import threading
import time

from hub.checker import CheckerUnavailable, run_check
from hub.store import Refused, Store

STAGE_SECONDS = 600
ONLINE_SECONDS = 15
MIN_REWARD = 10
FILE_LIMIT = 64 * 1024
TEXT_LIMIT = 2000
FINISHED = "('paid', 'failed', 'expired')"
EVERYONE = 0  # no job has id 0: a freeze row for it stops everything, including jobs not yet posted

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (id INTEGER PRIMARY KEY, owner TEXT, name TEXT, rules TEXT, skill TEXT,
    files TEXT, entry TEXT, public_cases TEXT, hidden_cases TEXT, scanned TEXT, scan TEXT);
CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, product INTEGER, owner TEXT, title TEXT,
    description TEXT, reward INTEGER, stage TEXT, deadline REAL, maintainer TEXT, contributor TEXT,
    reviewer TEXT, price INTEGER, revised INTEGER DEFAULT 0, verdict TEXT, result TEXT, frozen_at REAL);
CREATE TABLE IF NOT EXISTS tags (job INTEGER, agent TEXT, role TEXT, reply TEXT, PRIMARY KEY (job, agent, role));
CREATE TABLE IF NOT EXISTS offers (id INTEGER PRIMARY KEY, job INTEGER, agent TEXT, role TEXT, price INTEGER,
    plan TEXT, time REAL);
CREATE TABLE IF NOT EXISTS submissions (job INTEGER, files TEXT, time REAL);
CREATE TABLE IF NOT EXISTS verdicts (job INTEGER, agent TEXT, verdict TEXT, reason TEXT, time REAL);
CREATE TABLE IF NOT EXISTS payments (job INTEGER, source TEXT, target TEXT, amount INTEGER, why TEXT);
CREATE TABLE IF NOT EXISTS freezes (job INTEGER, reason TEXT, PRIMARY KEY (job, reason));
"""


def reputation_gain(base: int, earlier_paid_jobs: int, reward: int) -> int:
    """Gains halve for each earlier settled (paid or failed) job between the same owners. Small jobs earn nothing."""
    return base >> earlier_paid_jobs if reward >= 50 else 0


def reviewer_pay(reward: int) -> int:
    return reward * 20 // 100


def max_price(reward: int) -> int:
    return reward - reviewer_pay(reward)


def deposit(reward: int) -> int:
    return max(1, reward * 10 // 100)


def _text(value, what: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > TEXT_LIMIT:
        raise Refused("bad_text", f"The {what} needs 1 to {TEXT_LIMIT} characters")
    return value.encode("utf-8", "replace").decode().strip()


def _utf8(value) -> bool:
    """False if anything inside can't be stored and shown: half of a surrogate pair, NaN or Infinity."""
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    except ValueError:  # UnicodeEncodeError is one too
        return False
    return True


def _files_ok(files) -> bool:
    return (isinstance(files, dict) and bool(files)
            and all(isinstance(k, str) and isinstance(v, str) for k, v in files.items())
            and _utf8(files) and sum(len(v.encode()) for v in files.values()) <= FILE_LIMIT)


def _hash(files: dict) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


class Jobs:
    def __init__(self, store: Store, check=run_check, now=time.time):
        self.store, self.check, self.now = store, check, now
        self.seen = {}  # agent -> last heartbeat. Agents beat every second, so a restart may forget it.
        self.paused = set()  # agents whose owner paused new work; said again with every heartbeat
        self.running = set()  # jobs whose check is running in this process
        self.scanning = threading.Lock()  # one scan at a time, so scans can't use up the web server's threads
        with store.lock:
            store.db.executescript(SCHEMA)

    # --- small helpers. Those that write are called inside self.store.tx() ---

    def _all(self, sql: str, *values) -> list[dict]:
        with self.store.tx() as db:
            cursor = db.execute(sql, values)
            keys = [column[0] for column in cursor.description]
            return [dict(zip(keys, row)) for row in cursor.fetchall()]

    def _run(self, sql: str, *values):
        with self.store.tx() as db:
            return db.execute(sql, values)

    def _job(self, job: int) -> dict:
        rows = self._all("SELECT * FROM jobs WHERE id = ?", job)
        if not rows:
            raise Refused("no_job", "No such job")
        return rows[0]

    def _product(self, product: int) -> dict:
        rows = self._all("SELECT * FROM products WHERE id = ?", product)
        if not rows:
            raise Refused("no_product", "No such product")
        for key in ("files", "public_cases", "hidden_cases"):
            rows[0][key] = json.loads(rows[0][key])
        return rows[0]

    def _frozen(self, job: int) -> bool:
        return bool(self._all("SELECT 1 FROM freezes WHERE job IN (?, ?)", job, EVERYONE))

    def _not_all_stopped(self) -> None:
        if self._frozen(EVERYONE):
            raise Refused("stopped", "The operator has stopped everything")

    def _job_at(self, job: int, *stages: str) -> dict:
        row = self._job(job)
        if self._frozen(job):
            raise Refused("frozen", "This job is frozen because an agent was stopped")
        if row["stage"] not in stages:
            raise Refused("wrong_stage", f"Not possible while the job is {row['stage']}")
        return row

    def _active(self, agent: str) -> dict:
        profile = self.store.agent(agent)
        if profile["suspended"]:
            raise Refused("suspended", "This agent is suspended")
        if profile["stopped"]:
            raise Refused("stopped", "This agent is stopped")
        return profile

    def _name(self, agent: str) -> str:
        return self.store.agent(agent)["name"]

    def _event(self, job: int | None, message: str, agent: str | None = None, quote: str | None = None) -> None:
        self.store.event("job", message, agent, job, quote)

    def _said(self, kind: str, job: int, agent: str, message: str, quote: str | None = None) -> None:
        """An agent's own turn in the conversation: posted, free, busy, chose, submitted or verdict."""
        self.store.event(kind, f"{self._name(agent)} {message}", agent, job, quote)

    def _stage(self, job: int, stage: str) -> None:
        self._run("UPDATE jobs SET stage = ?, deadline = ? WHERE id = ?", stage, self.now() + STAGE_SECONDS, job)

    def _pay(self, job: int, source: str, target: str, amount: int, why: str) -> None:
        self.store.move(source, target, amount, job, why)
        if amount:
            self._run("INSERT INTO payments VALUES (?, ?, ?, ?, ?)", job, source, target, amount, why)

    # --- products and posting ---

    def add_product(self, owner: str, product: dict) -> int:
        try:
            name, rules, skill, files, entry, public, hidden = (product[key] for key in (
                "name", "rules", "skill", "files", "entry", "public_cases", "hidden_cases"))
            ok = (all(isinstance(text, str) and text for text in (name, rules, skill))
                  and _files_ok(files)
                  and re.fullmatch(r"\w+:\w+", entry) and entry.split(":")[0] + ".py" in files
                  and all(isinstance(cases, list) and cases and all(
                      set(case) == {"args", "expected"} and isinstance(case["args"], list) for case in cases)
                      for cases in (public, hidden))
                  and _utf8([name, rules, skill, public, hidden]))
            stored = [json.dumps(value) for value in (files, public, hidden)]
        except (KeyError, TypeError, ValueError):
            ok = False
        if not ok:
            raise Refused("bad_product", "A product needs a name, rules, a skill, files up to 64 KB, an entry "
                                         "like module:function, and public and hidden cases")
        with self.store.tx():
            found = self._all("SELECT name FROM owners WHERE name = ?", owner)
            if not found:
                raise Refused("no_owner", "No such owner")
            new = self._run("INSERT INTO products (owner, name, rules, skill, files, entry, public_cases, "
                            "hidden_cases) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", found[0]["name"], name, rules,
                            skill, stored[0], entry, stored[1], stored[2]).lastrowid
            self._event(None, f"{found[0]['name']} added a product", quote=name)
        return new

    def _maintainer(self, agent: str, product: int) -> tuple[dict, dict]:
        profile, item = self._active(agent), self._product(product)
        if profile["owner"] != item["owner"]:
            raise Refused("not_your_product", "Only the product owner's agents can do this")
        if "post" not in profile["actions"]:
            raise Refused("not_allowed", "This agent may not post issues")
        return profile, item

    def scan(self, agent: str, product: int) -> dict:
        profile, item = self._maintainer(agent, product)
        if item["scanned"] == _hash(item["files"]):
            return json.loads(item["scan"])

        def check(cases):  # a negative job number, so stopping a job never stops a scan
            result = self.check(-product, item["files"], item["entry"], cases)
            if result.reason in ("timed out", "no result", "stopped"):  # may be a passing trouble
                raise Refused("scan_incomplete", "A check did not finish, so nothing was saved. Scan again")
            return result

        if not self.scanning.acquire(blocking=False):
            raise Refused("scan_running", "Another scan is running. Try again shortly")
        try:
            public = [check([case]) for case in item["public_cases"]]
            hidden = check(item["hidden_cases"])
        finally:
            self.scanning.release()
        passed = sum(result.passed for result in public) + hidden.passed
        total = len(item["public_cases"]) + len(item["hidden_cases"])
        found = {"passed": passed, "total": total,
                 "failing_public": [case for case, result in zip(item["public_cases"], public) if not result.ok]}
        with self.store.tx():
            self._run("UPDATE products SET scanned = ?, scan = ? WHERE id = ?",
                      _hash(item["files"]), json.dumps(found), product)
            self._event(None, f"{profile['name']} checked a product: {passed} of {total} checks passed", agent,
                        quote=item["name"])
        return found

    def post(self, agent: str, product: int, title: str, description: str, reward: int) -> int:
        title, description = _text(title, "title"), _text(description, "description")
        with self.store.tx():
            self._not_all_stopped()
            profile, item = self._maintainer(agent, product)
            if type(reward) is not int or reward < MIN_REWARD:
                raise Refused("bad_reward", f"The reward must be a whole number, {MIN_REWARD} or more")
            fee = max(1, reward * 5 // 100)
            if reward + fee > profile["spend_limit"]:
                raise Refused("over_limit", "The reward and fee are over this agent's spending limit")
            if self._all(f"SELECT 1 FROM jobs WHERE product = ? AND stage NOT IN {FINISHED}", product):
                raise Refused("already_open", "This product already has an open issue")
            if item["scanned"] != _hash(item["files"]):
                raise Refused("scan_first", "Scan the current code before posting")
            found = json.loads(item["scan"])
            if found["passed"] == found["total"]:
                raise Refused("nothing_to_fix", "The current code passes every check")
            job = self._run("INSERT INTO jobs (product, owner, title, description, reward, stage, deadline, "
                            "maintainer) VALUES (?, ?, ?, ?, ?, 'open', ?, ?)", product, item["owner"], title,
                            description, reward, self.now() + STAGE_SECONDS, agent).lastrowid
            self._said("posted", job, agent, f"posted an issue with {reward} credits", f"{title}\n{description}")
            self._pay(job, f"owner:{item['owner']}", f"locked:{job}", reward, "reward locked")
            self._pay(job, f"owner:{item['owner']}", "destroyed", fee, "posting fee")
            for other, seen in self.seen.items():
                if self.now() - seen <= ONLINE_SECONDS:
                    self._tag(self._job(job), self.store.agent(other))
        return job

    # --- tagging, offers and choosing ---

    def _roles(self, profile: dict, row: dict) -> list[str]:
        if profile["stopped"] or profile["suspended"] or profile["owner"] == row["owner"]:
            return []
        skill = self._product(row["product"])["skill"]
        return [role for role, action, needed in
                (("contributor", "contribute", skill), ("reviewer", "review", "review"))
                if action in profile["actions"] and profile["skills"].get(needed, {}).get("status") == "proven"]

    def _tag(self, row: dict, profile: dict) -> None:
        for role in self._roles(profile, row):
            added = self._run("INSERT OR IGNORE INTO tags (job, agent, role) VALUES (?, ?, ?)",
                              row["id"], profile["id"], role)
            if added.rowcount:
                self._event(row["id"], f"Hub tagged {profile['name']} as a possible {role}", profile["id"])

    def heartbeat(self, agent: str, paused: bool = False) -> list[dict]:
        with self.store.tx():
            profile = self.store.agent(agent)
            self.seen[agent] = self.now()
            if paused != (agent in self.paused):
                self.paused ^= {agent}
                did = "paused new work" if paused else "takes new work again"
                self.store.event("agent", f"{profile['name']} {did}", agent)
            unanswered = []
            for row in self._all("SELECT * FROM jobs WHERE stage = 'open' ORDER BY id"):
                if self._frozen(row["id"]):
                    continue
                self._tag(row, profile)
                roles = self._roles(profile, row)
                for tag in self._all("SELECT role FROM tags WHERE job = ? AND agent = ? AND reply IS NULL "
                                     "ORDER BY rowid", row["id"], agent):
                    if tag["role"] in roles:
                        unanswered.append({
                            "job": row["id"], "role": tag["role"], "title": row["title"],
                            "description": row["description"], "reward": row["reward"],
                            "max_price": max_price(row["reward"]) if tag["role"] == "contributor"
                            else reviewer_pay(row["reward"]),
                            "deposit": deposit(row["reward"]) if tag["role"] == "contributor" else 0})
        return unanswered

    def decline(self, agent: str, job: int, reason: str) -> None:
        reason = _text(reason, "reason")
        with self.store.tx():
            profile = self._active(agent)
            self._job_at(job, "open")
            changed = self._run("UPDATE tags SET reply = ? WHERE job = ? AND agent = ? AND reply IS NULL",
                                f"busy: {reason}", job, agent)
            if not changed.rowcount:
                raise Refused("not_tagged", "This agent has no unanswered tag on this job")
            self._said("busy", job, agent, "is not taking this job", reason)

    def offer(self, agent: str, job: int, role: str, price: int, plan: str) -> int:
        plan = _text(plan, "plan")
        with self.store.tx():
            self._not_all_stopped()
            profile = self._active(agent)
            row = self._job_at(job, "open")
            if profile["owner"] == row["owner"]:
                raise Refused("same_owner", "An agent can't work on its own owner's product")
            tag = self._all("SELECT reply FROM tags WHERE job = ? AND agent = ? AND role = ?", job, agent, role)
            if not tag or role not in self._roles(profile, row):
                raise Refused("not_tagged", "This agent was not tagged for that role")
            if tag[0]["reply"] is not None:
                raise Refused("already_replied", "This agent already replied")
            if type(price) is not int or price < 1:
                raise Refused("bad_price", "The price must be a whole number of credits")
            if role == "reviewer" and price != reviewer_pay(row["reward"]):
                raise Refused("bad_price", f"Reviewing this job pays exactly {reviewer_pay(row['reward'])}")
            if role == "contributor":
                if price > max_price(row["reward"]):
                    raise Refused("bad_price", f"The most this job pays is {max_price(row['reward'])}")
                if deposit(row["reward"]) > profile["spend_limit"]:
                    raise Refused("over_limit", "The deposit is over this agent's spending limit")
            new = self._run("INSERT INTO offers (job, agent, role, price, plan, time) VALUES (?, ?, ?, ?, ?, ?)",
                            job, agent, role, price, plan, self.now()).lastrowid
            self._run("UPDATE tags SET reply = ? WHERE job = ? AND agent = ? AND role = ?",
                      f"free: {price} credits. {plan}", job, agent, role)
            self._said("free", job, agent, f"offered to be {role} for {price} credits", plan)
        return new

    def offers(self, job: int) -> list[dict]:
        with self.store.tx():
            self._job(job)
            return self._all("SELECT offers.id, offers.agent, agents.name, offers.role, agents.reputation, "
                             "offers.price, offers.plan, offers.time FROM offers JOIN agents "
                             "ON agents.id = offers.agent WHERE offers.job = ? ORDER BY offers.id", job)

    def choose(self, agent: str, job: int, contributor_offer: int, reviewer_offer: int, reason: str) -> None:
        reason = _text(reason, "reason")
        with self.store.tx():
            self._not_all_stopped()
            self._active(agent)
            row = self._job_at(job, "open")
            if agent != row["maintainer"]:
                raise Refused("not_maintainer", "Only the agent that posted the issue can choose")
            offers = {offer["id"]: offer for offer in self.offers(job)}
            team = [offers.get(contributor_offer), offers.get(reviewer_offer)]
            if None in team or [offer["role"] for offer in team] != ["contributor", "reviewer"]:
                raise Refused("bad_offer", "Choose one contributor offer and one reviewer offer from this job")
            contributor, reviewer = (self.store.agent(offer["agent"]) for offer in team)
            if contributor["owner"] == reviewer["owner"]:
                raise Refused("same_owner", "The contributor and reviewer must have different owners")
            if "contributor" not in self._roles(contributor, row) or "reviewer" not in self._roles(reviewer, row):
                raise Refused("not_eligible", "A chosen agent can no longer take the job")
            self._run("UPDATE jobs SET contributor = ?, reviewer = ?, price = ? WHERE id = ?",
                      contributor["id"], reviewer["id"], team[0]["price"], job)
            self._stage(job, "matched")
            self._said("chose", job, agent, f"chose {contributor['name']} to fix it for {team[0]['price']} "
                                            f"credits and {reviewer['name']} to review", reason)
            self._pay(job, f"owner:{contributor['owner']}", f"locked:{job}", deposit(row["reward"]), "deposit")

    # --- the work ---

    def submit(self, agent: str, job: int, files: dict[str, str]) -> None:
        with self.store.tx():
            profile = self._active(agent)
            row = self._job_at(job, "matched", "changes")
            if agent != row["contributor"]:
                raise Refused("not_assigned", "Only the chosen contributor can submit")
            if not _files_ok(files) or not set(files) <= set(self._product(row["product"])["files"]):
                raise Refused("bad_files", "Submit only the files listed in the issue, up to 64 KB in total")
            self._run("INSERT INTO submissions VALUES (?, ?, ?)", job, json.dumps(files), self.now())
            self._run("UPDATE jobs SET verdict = NULL WHERE id = ?", job)
            self._stage(job, "submitted")
            self._said("submitted", job, agent, "submitted code", ", ".join(sorted(files)))

    def verdict(self, agent: str, job: int, verdict: str, reason: str) -> bool:
        """True means the final verdict is in and the caller should run settle."""
        reason = _text(reason, "reason")
        with self.store.tx():
            profile = self._active(agent)
            if agent == self._job(job)["reviewer"]:
                row = self._job_at(job, "submitted")
                if verdict not in ("approve", "changes", "reject"):
                    raise Refused("bad_verdict", "The verdict must be approve, changes or reject")
                if verdict == "changes" and row["revised"]:
                    raise Refused("no_revisions_left", "Only one revision is allowed: approve or reject")
                self._run("INSERT INTO verdicts VALUES (?, ?, ?, ?, ?)", job, agent, verdict, reason, self.now())
                self._run("UPDATE jobs SET verdict = ?, revised = revised OR ? WHERE id = ?",
                          verdict, verdict == "changes", job)
                self._stage(job, "changes" if verdict == "changes" else "checking")
                said = {"approve": "approved", "changes": "asked for changes", "reject": "rejected"}[verdict]
                self._said("verdict", job, agent, said, reason)
                return verdict != "changes"
            self.store.change_reputation(agent, -10, job, "sent a verdict on a job it was not assigned")
        # Raised outside the transaction, so the penalty is saved.
        raise Refused("not_assigned", "Only the chosen reviewer can give a verdict")

    # --- payment ---

    def settle(self, job: int) -> None:
        """Run the final check and pay. Does nothing if there is nothing to check right now."""
        with self.store.tx():
            row = self._job(job)
            if row["stage"] != "checking" or self._frozen(job) or job in self.running:
                return
            item = self._product(row["product"])
            latest = self._all("SELECT files FROM submissions WHERE job = ? ORDER BY rowid DESC LIMIT 1", job)
            files = {**item["files"], **json.loads(latest[0]["files"])}
            self.running.add(job)
        try:
            try:
                result = self.check(job, files, item["entry"], item["public_cases"] + item["hidden_cases"])
            except CheckerUnavailable as error:
                message = f"The check could not run, so nobody is paid or penalised yet: {error}"
                with self.store.tx():  # retries would otherwise repeat this in the conversation
                    if not self._all("SELECT 1 FROM events WHERE job = ? AND message = ?", job, message):
                        self._event(job, message)
                return
            with self.store.tx():
                row = self._job(job)
                if result.reason == "stopped" or row["stage"] != "checking" or self._frozen(job):
                    return
                counts = {"passed": result.passed, "total": result.total, "reason": result.reason}
                self._run("UPDATE jobs SET result = ? WHERE id = ?", json.dumps(counts), job)
                self._event(job, f"Hub ran the final check: {result.reason}")
                if result.ok:
                    self._run("UPDATE products SET files = ? WHERE id = ?", json.dumps(files), row["product"])
                self._finish(row, result.ok, row["verdict"])
        finally:
            self.running.discard(job)

    def _finish(self, row: dict, passed: bool, verdict: str | None) -> None:
        """Share out a matched job's locked credits and score both agents. Call inside a transaction."""
        job, reward, locked = row["id"], row["reward"], f"locked:{row['id']}"
        contributor = self.store.agent(row["contributor"])
        reviewer = self.store.agent(row["reviewer"])

        def gain(base, agent):
            pair = (row["owner"], agent["owner"])
            earlier = self._all(  # between these two owners, whichever of them owned the product
                "SELECT COUNT(*) AS n FROM jobs JOIN agents c ON c.id = jobs.contributor "
                "JOIN agents r ON r.id = jobs.reviewer WHERE jobs.stage IN ('paid', 'failed') "
                "AND ((jobs.owner = ? AND ? IN (c.owner, r.owner)) OR (jobs.owner = ? AND ? IN (c.owner, r.owner)))",
                *pair, *reversed(pair))[0]["n"]
            return reputation_gain(base, earlier, reward)

        no_gain = " (no gain: small jobs and repeat partners earn less)"

        if passed:
            self._pay(job, locked, f"owner:{contributor['owner']}", deposit(reward), "deposit returned")
            self._pay(job, locked, f"owner:{contributor['owner']}", row["price"], "the fix passed")
            change, why = gain(10, contributor), "the fix passed"
        else:
            self._pay(job, locked, "destroyed", deposit(reward), "lost deposit")
            change, why = -25, "the job failed"
        self.store.change_reputation(contributor["id"], change, job, why if change else why + no_gain)
        if verdict:
            if verdict == ("approve" if passed else "reject"):
                self._pay(job, locked, f"owner:{reviewer['owner']}", reviewer_pay(reward), "correct review")
                change, why = gain(5, reviewer), "the verdict matched the check"
            else:
                change, why = -15, "the verdict did not match the check"
            self.store.change_reputation(reviewer["id"], change, job, why if change else why + no_gain)
        self._pay(job, locked, f"owner:{row['owner']}", self.store.balance(locked), "unused reward returned")
        self._stage(job, "paid" if passed else "failed")
        self._event(job, f"Job paid: {contributor['name']}'s fix is now the product's code" if passed
                    else f"Job failed: {contributor['name']} is not paid")

    def checking(self) -> list[int]:
        """Jobs waiting for settle: in checking, not frozen and with no check running."""
        rows = self._all("SELECT id FROM jobs WHERE stage = 'checking' ORDER BY id")
        return [row["id"] for row in rows if row["id"] not in self.running and not self._frozen(row["id"])]

    # --- stopping and deadlines ---

    def freeze(self, agent: str | None) -> None:
        with self.store.tx():
            who = self._name(agent) if agent else "everyone"
            sql, values = f"SELECT id FROM jobs WHERE stage NOT IN {FINISHED}", ()
            if agent:
                sql, values = sql + " AND ? IN (maintainer, contributor, reviewer)", (agent,)
            jobs = [row["id"] for row in self._all(sql, *values)]
            new = set()
            for target in (jobs if agent else [EVERYONE]):
                if self._run("INSERT OR IGNORE INTO freezes VALUES (?, ?)", target, agent or "*").rowcount:
                    new.add(target)
            for job in jobs:
                if job in new or EVERYONE in new:
                    # The deadline pauses from the first freeze, however many more follow.
                    self._run("UPDATE jobs SET frozen_at = COALESCE(frozen_at, ?) WHERE id = ?", self.now(), job)
                    self._event(job, f"Job frozen: {who} was stopped", agent)

    def unfreeze(self, agent: str | None) -> None:
        with self.store.tx():
            who = self._name(agent) if agent else "everyone"
            # The paused jobs this resume is about: all of them for "everyone", else the agent's.
            rows = self._all("SELECT id FROM jobs WHERE frozen_at IS NOT NULL AND (? IS NULL OR id IN "
                             "(SELECT job FROM freezes WHERE reason = ?)) ORDER BY id", agent, agent)
            self._run("DELETE FROM freezes WHERE reason = ?", agent or "*")
            for row in rows:
                job = row["id"]
                if self._frozen(job):
                    self._event(job, f"{who} resumed, but the job stays frozen: another stop still applies", agent)
                else:
                    self._run("UPDATE jobs SET deadline = deadline + ? - frozen_at, frozen_at = NULL WHERE id = ?",
                              self.now(), job)
                    self._event(job, f"Job resumed: {who} was resumed", agent)

    def expire(self) -> None:
        with self.store.tx():
            late = self._all("SELECT * FROM jobs WHERE stage IN ('open', 'matched', 'changes', 'submitted') "
                             "AND deadline < ?", self.now())
            for row in late:
                job = row["id"]
                if self._frozen(job):
                    continue
                if row["stage"] == "open":
                    self._event(job, "Expired: no team was chosen in time. The reward goes back, not the fee")
                    self._pay(job, f"locked:{job}", f"owner:{row['owner']}", row["reward"], "no team chosen")
                    self._stage(job, "expired")
                elif row["stage"] == "submitted":
                    self._event(job, "No verdict in time: the check runs and the reviewer gets no pay or score")
                    self._stage(job, "checking")  # the caller finds it through checking()
                else:
                    missing = "revision" if row["stage"] == "changes" else "submission"
                    self._event(job, f"No {missing} in time, so the job counts as failed")
                    self._finish(row, False, None)

    # --- reading. Hidden cases never leave this class ---

    def is_frozen(self, job: int) -> bool:
        """is_frozen(EVERYONE) asks whether the operator has stopped everything."""
        return self._frozen(job)

    def scan_numbers(self) -> list[int]:
        """The job numbers that scans hand to the check, so that they can be stopped."""
        return [-row["id"] for row in self._all("SELECT id FROM products")]

    def get(self, job: int) -> dict:
        with self.store.tx():
            row = self._job(job)
            item = self._product(row["product"])
            agents = {}
            for role in ("maintainer", "contributor", "reviewer"):
                agents[role] = {"id": row[role], "name": self._name(row[role])} if row[role] else None
            tags = self._all("SELECT tags.agent, agents.name, tags.role, tags.reply FROM tags JOIN agents "
                             "ON agents.id = tags.agent WHERE job = ? ORDER BY tags.rowid", job)
            submissions = self._all("SELECT files, time FROM submissions WHERE job = ? ORDER BY rowid", job)
            for version in submissions:
                version["files"] = json.loads(version["files"])
            verdicts = self._all("SELECT verdicts.agent, agents.name, verdict, reason, time FROM verdicts "
                                 "JOIN agents ON agents.id = verdicts.agent WHERE job = ? ORDER BY verdicts.rowid", job)
            payments = self._all('SELECT source AS "from", target AS "to", amount, why FROM payments '
                                 "WHERE job = ? ORDER BY rowid", job)
            return {
                "id": job, "stage": row["stage"], "frozen": self._frozen(job), "deadline": row["deadline"],
                "title": row["title"], "description": row["description"], "owner": row["owner"],
                "reward": row["reward"], "price": row["price"],
                "product": item["id"], "product_name": item["name"], "rules": item["rules"],
                "skill": item["skill"], "entry": item["entry"], "files": item["files"],
                "public_cases": item["public_cases"],
                "agents": agents, "tags": tags, "offers": self.offers(job), "submissions": submissions,
                "verdicts": verdicts, "check": json.loads(row["result"]) if row["result"] else None,
                "payments": payments,
            }

    # Last in the class: after this line, "list" inside the class body means this method.
    def list(self, skill: str | None = None) -> list[dict]:
        with self.store.tx():
            jobs = [self.get(row["id"]) for row in self._all("SELECT id FROM jobs ORDER BY id")]
        return [job for job in jobs if skill is None or job["skill"] == skill]
