"""SQLite storage. Each call opens its own connection, so the server's threads can share it."""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY, started_at TEXT, finished_at TEXT, source TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS companies (
  id INTEGER PRIMARY KEY, domain TEXT UNIQUE NOT NULL, name TEXT, status TEXT NOT NULL, score INTEGER, reason TEXT,
  note TEXT, funding_round TEXT, news_title TEXT, news_url TEXT, other_emails TEXT, checked_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pages (company_id INTEGER, position INTEGER, kind TEXT, url TEXT);
CREATE TABLE IF NOT EXISTS evidence (company_id INTEGER, key TEXT, bad INTEGER, quote TEXT, url TEXT);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY, run_id INTEGER, company_id INTEGER, step INTEGER, page TEXT, status TEXT, score INTEGER, reason TEXT);
CREATE TABLE IF NOT EXISTS contacts (
  company_id INTEGER UNIQUE, name TEXT, title TEXT, email TEXT, source TEXT, confidence INTEGER, verification TEXT,
  found_at TEXT);
CREATE TABLE IF NOT EXISTS drafts (
  id INTEGER PRIMARY KEY, domain TEXT NOT NULL, company TEXT, subject TEXT, body TEXT,
  score INTEGER, checks TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sends (
  id INTEGER PRIMARY KEY, draft_id INTEGER, domain TEXT, sent_to TEXT, subject TEXT, body TEXT, sent_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cases (
  id INTEGER PRIMARY KEY, domain TEXT NOT NULL, company TEXT, draft_id INTEGER, sent_to TEXT, subject TEXT,
  state TEXT NOT NULL, status TEXT NOT NULL, reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS case_events (
  id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL, turn INTEGER NOT NULL, at TEXT NOT NULL, kind TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS bookings (
  id INTEGER PRIMARY KEY, case_id INTEGER, domain TEXT, starts_at TEXT NOT NULL UNIQUE, minutes INTEGER, attendee TEXT,
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS crm (
  id INTEGER PRIMARY KEY, case_id INTEGER, domain TEXT, outcome TEXT, note TEXT, state TEXT, logged_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ai_calls (
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, op TEXT, job TEXT, company TEXT, model TEXT, tokens_in INTEGER, tokens_out INTEGER);
CREATE TABLE IF NOT EXISTS ai_runs (id INTEGER PRIMARY KEY, op TEXT, at TEXT NOT NULL, seconds INTEGER, companies INTEGER);
"""


# Added after the first version of each table
ADDED = {"drafts": {"role": "TEXT", "ai_subject": "TEXT", "ai_body": "TEXT", "outcome": "TEXT", "reason": "TEXT",
                    "change": "INTEGER", "context": "TEXT", "vector": "TEXT", "learned_from": "TEXT", "decided_at": "TEXT"},
         "cases": {"seen": "TEXT", "thread": "TEXT", "last": "TEXT"}, "sends": {"message": "TEXT", "thread": "TEXT", "last": "TEXT"}, "bookings": {"event_id": "TEXT", "link": "TEXT"},
         "crm": {"external_id": "TEXT", "link": "TEXT"}}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def days_ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


class Store:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self._open() as db:
            db.executescript(SCHEMA)
            for table, columns in ADDED.items():
                have = {c["name"] for c in db.execute(f"PRAGMA table_info({table})")}
                for name, kind in columns.items():
                    if name not in have:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")

    @contextmanager
    def _open(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def save_ai_call(self, op, job, company, model, tokens_in, tokens_out):
        with self._open() as db:
            db.execute("INSERT INTO ai_calls (at, op, job, company, model, tokens_in, tokens_out) VALUES (?,?,?,?,?,?,?)",
                       (now(), op, job, company, model, tokens_in, tokens_out))

    def ai_calls(self):
        with self._open() as db:
            return [dict(r) for r in db.execute("SELECT * FROM ai_calls ORDER BY id")]

    def save_ai_run(self, op, at, seconds, companies):
        with self._open() as db:
            db.execute("INSERT INTO ai_runs (op, at, seconds, companies) VALUES (?,?,?,?)", (op, at, seconds, companies))

    def ai_runs(self):
        with self._open() as db:
            return [dict(r) for r in db.execute("SELECT op, at, seconds, companies FROM ai_runs ORDER BY id")]

    def start_run(self, source):
        with self._open() as db:
            return db.execute("INSERT INTO runs (started_at, source) VALUES (?, ?)", (now(), source)).lastrowid

    def finish_run(self, run_id, error=""):
        with self._open() as db:
            db.execute("UPDATE runs SET finished_at = ?, error = ? WHERE id = ?", (now(), error, run_id))

    def seen_recently(self, days, domain=None, name=None):
        with self._open() as db:
            return db.execute("SELECT 1 FROM companies WHERE (domain = ? OR lower(name) = lower(?)) AND checked_at >= ?",
                              (domain, name, days_ago(days))).fetchone() is not None

    def saved_person(self, domain, days):
        """A named person found recently, so checking again does not spend another Hunter search."""
        with self._open() as db:
            row = db.execute("""SELECT c.name, c.title, c.email, c.source, c.confidence, c.verification FROM contacts c
                                JOIN companies o ON o.id = c.company_id
                                WHERE o.domain = ? AND c.source = 'hunter' AND c.found_at >= ?""",
                             (domain, days_ago(days))).fetchone()
            return dict(row) if row else None

    def save(self, run_id, r):
        """Replace what we know about a company. Decisions from earlier runs are kept."""
        news = r.get("news") or {}
        row = {"domain": r["domain"], "name": r["name"], "status": r["status"], "score": r["score"],
               "reason": r["reason"], "note": r.get("note", ""), "funding_round": r.get("funding_round"),
               "news_title": news.get("title"), "news_url": news.get("url"),
               "other_emails": json.dumps(r["other_emails"]), "checked_at": now()}
        keep = ("funding_round", "news_title", "news_url")      # a pasted re-check does not know these
        sets = ", ".join(f"{k} = COALESCE(excluded.{k}, {k})" if k in keep else f"{k} = excluded.{k}" for k in row)
        with self._open() as db:
            db.execute(f"INSERT INTO companies ({', '.join(row)}) VALUES ({', '.join('?' * len(row))}) "
                       f"ON CONFLICT(domain) DO UPDATE SET {sets}", list(row.values()))
            cid = db.execute("SELECT id FROM companies WHERE domain = ?", (r["domain"],)).fetchone()[0]
            for table in ("pages", "evidence"):
                db.execute(f"DELETE FROM {table} WHERE company_id = ?", (cid,))
            db.executemany("INSERT INTO pages VALUES (?,?,?,?)",
                           [(cid, i, p["kind"], p["url"]) for i, p in enumerate(r["pages"])])
            db.executemany("INSERT INTO evidence VALUES (?,?,?,?,?)",
                           [(cid, e["key"], e["bad"], e["quote"], e["url"]) for e in r["evidence"]])
            db.executemany("INSERT INTO decisions (run_id, company_id, step, page, status, score, reason) VALUES (?,?,?,?,?,?,?)",
                           [(run_id, cid, i, d["page"], d["status"], d["score"], d["reason"])
                            for i, d in enumerate(r["decisions"], 1)])
            old = db.execute("SELECT email, found_at FROM contacts WHERE company_id = ?", (cid,)).fetchone()
            db.execute("DELETE FROM contacts WHERE company_id = ?", (cid,))
            c = r["contact"]
            if c:
                found_at = old["found_at"] if old and old["email"] == c["email"] else now()
                db.execute("INSERT INTO contacts VALUES (?,?,?,?,?,?,?,?)",
                           (cid, c["name"], c["title"], c["email"], c["source"], c["confidence"], c["verification"], found_at))

    def save_draft(self, lead, role, subject, body, context, vector, learned_from):
        """What Gemini wrote. ai_subject and ai_body never change; subject and body become your version."""
        with self._open() as db:
            return db.execute(
                "INSERT INTO drafts (domain, company, role, ai_subject, ai_body, subject, body, outcome, context, vector, "
                "learned_from, checks, created_at) VALUES (?,?,?,?,?,?,?,'open',?,?,?,'[]',?)",
                (lead["domain"], lead["name"], role, subject, body, subject, body, context, json.dumps(vector),
                 json.dumps(learned_from), now())).lastrowid

    def decide(self, draft_id, outcome, change, subject, body, reason=""):
        with self._open() as db:
            db.execute("UPDATE drafts SET outcome = ?, change = ?, subject = ?, body = ?, reason = ?, decided_at = ? "
                       "WHERE id = ? AND outcome = 'open'", (outcome, change, subject, body, reason, now(), draft_id))

    def update_sign_off(self, old, new):
        """Emails still waiting for you get the current sign-off. Sent and rejected ones stay as they were."""
        with self._open() as db:
            for d in db.execute("SELECT id, body, ai_body FROM drafts WHERE outcome = 'open'").fetchall():
                body, ai_body = [t[:-len(old)] + new if t and t.endswith("\n\n" + old) else t for t in (d["body"], d["ai_body"])]
                db.execute("UPDATE drafts SET body = ?, ai_body = ? WHERE id = ?", (body, ai_body, d["id"]))

    def set_score(self, draft_id, score, checks):
        with self._open() as db:
            db.execute("UPDATE drafts SET score = ?, checks = ? WHERE id = ?", (score, json.dumps(checks), draft_id))

    def drafts(self):
        """Every draft, oldest first, with the test addresses it was sent to."""
        with self._open() as db:
            sent = {}
            for s in db.execute("SELECT * FROM sends ORDER BY id"):
                sent.setdefault(s["draft_id"], []).append({"to": s["sent_to"], "at": s["sent_at"], "id": s["message"],
                                                           "thread": s["thread"], "last": s["last"]})
            return [{**dict(d), "checks": json.loads(d["checks"] or "[]"), "vector": json.loads(d["vector"] or "[]"),
                     "learned_from": json.loads(d["learned_from"] or "[]"), "sent": sent.get(d["id"], [])}
                    for d in db.execute("SELECT * FROM drafts ORDER BY id")]

    def save_send(self, draft_id, domain, to, subject, body, sent=None):
        sent = sent or {}
        with self._open() as db:
            db.execute("INSERT INTO sends (draft_id, domain, sent_to, subject, body, sent_at, message, thread, last) "
                       "VALUES (?,?,?,?,?,?,?,?,?)", (draft_id, domain, to, subject, body, now(), sent.get("id"),
                                                      sent.get("thread"), sent.get("last")))

    # ---------------------------------------------------------------- replies and meetings

    def save_case(self, lead, draft_id, sent_to, subject, state):
        """The case takes over the email's Gmail conversation, if it was sent from Gmail."""
        with self._open() as db:
            return db.execute(
                "INSERT INTO cases (domain, company, draft_id, sent_to, subject, state, status, reason, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,'waiting','',?,?)",
                (lead["domain"], lead["name"], draft_id, sent_to, subject, json.dumps(state), now(), now())).lastrowid

    def follow(self, case_id, sent=None, last=""):
        """Keeps the conversation going: our own message counts as seen, and the next reply answers the newest one."""
        with self._open() as db:
            if sent:
                seen = json.loads(db.execute("SELECT seen FROM cases WHERE id = ?", (case_id,)).fetchone()[0] or "[]")
                db.execute("UPDATE cases SET seen = ?, thread = ? WHERE id = ?",
                           (json.dumps(seen + [sent["id"]]), sent["thread"], case_id))
            db.execute("UPDATE cases SET last = ? WHERE id = ?", (last or (sent or {}).get("last", ""), case_id))

    def cases(self):
        """Every case, oldest first, with its state and everything the agent did."""
        with self._open() as db:
            events = {}
            for e in db.execute("SELECT * FROM case_events ORDER BY id"):
                events.setdefault(e["case_id"], []).append(
                    {"turn": e["turn"], "at": e["at"], "kind": e["kind"], **json.loads(e["detail"] or "{}")})
            return [{**dict(c), "state": json.loads(c["state"]), "events": events.get(c["id"], []),
                     "seen": json.loads(c["seen"] or "[]")}
                    for c in db.execute("SELECT * FROM cases ORDER BY id")]

    def suppressed(self, recipients):
        """Companies that asked not to be emailed again. They are never written to again, not even with a new email."""
        return {c["domain"] for c in self.cases() if c["sent_to"] in recipients
                and any(e["kind"] == "reply" and e.get("opt_out") for e in c["events"])}

    def save_turn(self, case_id, state, status, reason, events):
        """One reply handled: the new state, the new status, and every step the agent took."""
        with self._open() as db:
            turn = (db.execute("SELECT MAX(turn) FROM case_events WHERE case_id = ?", (case_id,)).fetchone()[0] or 0) + 1
            db.execute("UPDATE cases SET state = ?, status = ?, reason = ?, updated_at = ? WHERE id = ?",
                       (json.dumps(state), status, reason, now(), case_id))
            db.executemany("INSERT INTO case_events (case_id, turn, at, kind, detail) VALUES (?,?,?,?,?)",
                           [(case_id, turn, now(), e["kind"], json.dumps({k: v for k, v in e.items() if k != "kind"}))
                            for e in events])

    def set_case_status(self, case_id, status, reason=""):
        with self._open() as db:
            db.execute("UPDATE cases SET status = ?, reason = ?, updated_at = ? WHERE id = ?",
                       (status, reason, now(), case_id))

    def mark_seen(self, case_id, message_id):
        """Remembers an email already handled, so it is never read twice."""
        with self._open() as db:
            seen = json.loads(db.execute("SELECT seen FROM cases WHERE id = ?", (case_id,)).fetchone()[0] or "[]")
            db.execute("UPDATE cases SET seen = ? WHERE id = ?", (json.dumps(seen + [message_id]), case_id))

    def save_booking(self, case_id, domain, starts_at, minutes, attendee, event_id="", link="", replace=False):
        """False if another case already holds that exact time. replace: Google says it is free, so an old row is out of date."""
        with self._open() as db:
            taken = db.execute("SELECT case_id FROM bookings WHERE starts_at = ?", (starts_at,)).fetchone()
            if taken and replace and taken["case_id"] != case_id:
                db.execute("DELETE FROM bookings WHERE starts_at = ?", (starts_at,))
            elif taken:
                return taken["case_id"] == case_id
            db.execute("INSERT INTO bookings (case_id, domain, starts_at, minutes, attendee, created_at, event_id, link) "
                       "VALUES (?,?,?,?,?,?,?,?)", (case_id, domain, starts_at, minutes, attendee, now(), event_id, link))
            return True

    def bookings(self):
        with self._open() as db:
            return [dict(b) for b in db.execute("SELECT * FROM bookings ORDER BY starts_at")]

    def save_crm(self, case_id, domain, outcome, note, state, external_id="", link=""):
        with self._open() as db:
            db.execute("INSERT INTO crm (case_id, domain, outcome, note, state, logged_at, external_id, link) "
                       "VALUES (?,?,?,?,?,?,?,?)", (case_id, domain, outcome, note, json.dumps(state), now(), external_id, link))

    def crm_log(self):
        with self._open() as db:
            return [{**dict(c), "state": json.loads(c["state"] or "{}")}
                    for c in db.execute("SELECT * FROM crm ORDER BY id DESC")]

    def leads(self, domains=None):
        """Every company, most recently checked first, in the shape the dashboard uses."""
        with self._open() as db:
            out = []
            for c in db.execute("""SELECT o.*, c.name AS person, c.title, c.email, c.source, c.confidence, c.verification
                                   FROM companies o LEFT JOIN contacts c ON c.company_id = o.id
                                   ORDER BY o.checked_at DESC, o.id DESC""").fetchall():
                if domains is not None and c["domain"] not in domains:
                    continue
                pages = db.execute("SELECT kind, url FROM pages WHERE company_id = ? ORDER BY position", (c["id"],))
                proof = db.execute("SELECT key, bad, quote, url FROM evidence WHERE company_id = ?", (c["id"],))
                out.append({
                    "domain": c["domain"], "name": c["name"], "status": c["status"], "reason": c["reason"],
                    "score": c["score"], "funding_round": c["funding_round"],
                    "note": c["note"], "checked_at": c["checked_at"], "email": c["email"], "contact_name": c["person"],
                    "contact_title": c["title"], "contact_source": c["source"], "confidence": c["confidence"],
                    "verification": c["verification"], "other_emails": json.loads(c["other_emails"] or "[]"),
                    "pages": [dict(p) for p in pages],
                    "evidence": [{**dict(e), "bad": bool(e["bad"])} for e in proof],
                    "news_title": c["news_title"], "news_url": c["news_url"]})
            return out
