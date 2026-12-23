"""The dashboard's web server: python -m scraper.server, then open http://localhost:8765"""
import hashlib
import hmac
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import sqlite3
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import mail as mail_module
from .agent import ReplyAgent, Services, describe_tools, load_agent_rules, new_state
from . import costs
from .contacts import Hunter
from .claude import writer
from .costs import track
from .extract import SPARE_MODEL, WRITER_MODEL, Gemini, GeminiError
from .failures import Permanent, Transient
from .feedback import change_share, most_similar, role_of, weekly
from .google import Gmail, Google, GoogleCalendar
from .mail import (ADDRESS, MailError, check_recipient, clean_email, draft_email, facts_about, load_email_rules, score_email,
                   send_email, recipients)
from .pipeline import Pipeline
from .qualify import PHRASES, points
from .results import results
from .rules import ROOT, load_env, load_rules
from .schedule import DAYS, Calendar, CalendarError, load_calendar
from .sources import clean_list
from .store import Store
from .web import Web
from .zoho import Zoho

PORT = int(os.environ.get("PORT") or 8765)
DB = Path(os.environ.get("DATA_DIR") or ROOT / "data") / "leads.db"
PAGE = ROOT / "web" / "index.html"
EVALS = ROOT / "evals" / "results.json"     # written by: python -m evals.run
HOME = ROOT / "web" / "home.html"          # the main dashboard; PAGE is the detailed view behind "All details"


def log(message):
    print(message, flush=True)


def build_pipeline(store, ai=True):
    """Keys are read on every run, so editing .env does not need a restart."""
    env = load_env()
    hunter = Hunter(env["HUNTER_API_KEY"], log) if env["HUNTER_API_KEY"] else None
    gemini = Gemini(env["GEMINI_API_KEY"], env["GEMINI_MODEL"], timeout=25, tries=2) if ai and env["GEMINI_API_KEY"] else None     # a page read never holds up the run for long
    return Pipeline(Web(), load_rules(), store, hunter, gemini, log)


MIN_FITS, EXTRA_PASSES = 3, 2           # at least 3 good fits; at most 2 more passes to find them


class Runner:
    """Runs one batch at a time in the background and reports how far it is."""

    def __init__(self, store, build=build_pipeline, after=None):
        """after(domains, progress): what happens to the companies once they are checked."""
        self.store, self.build, self.after, self.lock = store, build, after, threading.Lock()
        self.state = {"running": False, "stage": "idle", "current": None, "total": 0, "error": ""}
        self.done, self.events = [], []

    def start(self, sites, news, limit, ai):
        with self.lock:
            if self.state["running"]:
                return False
            self.state = {"running": True, "stage": "starting", "current": None, "total": len(sites), "error": ""}
            self.done, self.events = [], []
        threading.Thread(target=self._work, args=(sites, news, limit, ai), daemon=True).start()
        return True

    def _progress(self, finished=None, event=None, **changes):
        with self.lock:
            if event:
                self.events.append({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **event})
            if finished:
                self.done.append(finished)
            self.state.update(changes)

    def _work(self, sites, news, limit, ai):
        error, found, began, at = "", [], time.time(), datetime.now(timezone.utc).isoformat(timespec="seconds")
        op = uuid.uuid4().hex                           # every AI call of this search is counted together

        def build():
            pipeline = self.build(self.store, ai)
            track(pipeline.gemini, self.store, "find", op=op)
            return pipeline
        try:
            found = build().run(sites, news, limit, self._progress)
            # The shortlist needs at least 3 good fits. With fewer, the agent checks more companies from the news by itself
            for again in range(2, 2 + EXTRA_PASSES):
                fits = len([x for x in self.store.leads(set(found)) if x["status"] == "fit"]) if news else \
                    len([x for x in self.store.leads() if x["status"] == "fit"])
                if fits >= MIN_FITS:
                    break
                self._progress(event={"step": "news", "text": f"{fits} good fit{'' if fits == 1 else 's'} so far, and the shortlist "
                                                              f"needs {MIN_FITS}. Checking more companies from the news (pass {again})."})
                try:
                    more = build().run((), True, limit, self._progress)
                except Exception as e:                  # the companies already found are kept
                    self._progress(event={"step": "news", "text": f"Could not check more companies: {e}"})
                    break
                if not more:
                    self._progress(event={"step": "news", "text": "No more new companies in the recent news to check."})
                    break
                found += more
            if self.after:
                self.after(found, self._progress)
        except Exception as e:
            log(f"Run failed: {e!r}")
            error = str(e)
        try:
            self.store.save_ai_run(op, at, round(time.time() - began), len(set(found)))
        except Exception as e:                      # counting must never leave the search looking unfinished
            log(f"The cost of this search was not saved: {e!r}")
        self._progress(running=False, stage="failed" if error else "done", current=None, error=error,
                       event={"step": "end", "text": error or "Finished."})

    def snapshot(self):
        with self.lock:
            state, done, events = dict(self.state), list(self.done), self.events[-400:]
        return {**state, "events": events, "results": self.store.leads(set(done)) if done else []}


class Mail:
    """Drafts, sends and scores emails, one at a time, and keeps what you decided."""

    def __init__(self, store, env=load_env, ai=None, send=send_email):
        self.store, self.env, self.send_mail, self.busy = store, env, send, threading.Lock()
        self.ai = ai or (lambda env: writer(env, env.get("GEMINI_WRITER_MODEL") or WRITER_MODEL, log))
        self.on_sent = lambda draft_id, to: None

    def past(self, but=None):
        """Every earlier email, as Gemini wrote it and as it was sent. A new email may not copy from them."""
        return [t for d in self.store.drafts() if d["id"] != but for t in {d["ai_body"] or "", d["body"] or ""} if t]

    def draft_for_fits(self, domains, progress=lambda **kw: None):
        """Writes a first draft for every new good fit, so it is waiting for you to read. It never sends anything."""
        had, failed = {d["domain"] for d in self.store.drafts()}, 0
        for lead in [x for x in self.store.leads(set(domains)) if x["status"] == "fit" and x["domain"] not in had]:
            progress(stage="drafting", current=lead["name"])
            try:
                with self.busy:
                    made = self.draft(lead, {})
                d = next(x for x in self.store.drafts() if x["id"] == made["id"])
                progress(event={"company": lead["name"], "domain": lead["domain"], "step": "draft",
                                "text": f"The agent wrote the email: \"{d['subject']}\". It waits in step 2 for you to read and send."})
            except MailError as e:
                log(f"No draft for {lead['name']} yet: {e}")
                failed += 1
                if failed == 2:                         # one slow answer is bad luck; two mean Gemini is busy
                    return

    def info(self):
        env, loop, drafts = self.env(), load_email_rules()["feedback_loop"], self.store.drafts()
        decided = [d for d in drafts if d["decided_at"]]
        return {"drafting": self.ai(env) is not None, "sending": Google.of(env).connected or bool(env["RESEND_API_KEY"]),
                "test_emails": recipients(env), "flag_above": loop["flag_above"],
                "weekly": weekly(decided, loop["min_outputs"], loop["flag_above"]),
                "drafts": [{k: v for k, v in d.items() if k not in ("vector", "context")} for d in drafts]}

    def do(self, action, body):
        if not self.busy.acquire(blocking=False):
            raise MailError("Another email is still being worked on. Wait for it to finish.")
        try:
            lead = next(iter(self.store.leads({body.get("domain")})), None)
            if not lead:
                raise MailError("Pick a company first.")
            if action in ("draft", "send") and lead["domain"] in self.store.suppressed(recipients(self.env())):
                raise MailError(f"{lead['name']} asked not to be emailed again, so the agent will not write to them.")
            return getattr(self, action)(lead, body)
        finally:
            self.busy.release()

    def draft(self, lead, body):
        env, rules, drafts = self.env(), load_email_rules(), self.store.drafts()
        if any(d["domain"] == lead["domain"] and d["outcome"] == "open" for d in drafts):
            raise MailError("Send or reject the draft you have first.")
        ai, role = track(self.ai(env), self.store, "draft", lead["name"]), role_of(lead, load_rules())
        context, vector = f"{role}\n{facts_about(lead)}", []
        try:
            vector = ai.embed(context) if ai else []
        except GeminiError as e:
            log(f"Could not compare past emails by meaning ({e}); compared them by words")
        past = most_similar(context, vector, [d for d in drafts if d["decided_at"]], rules["feedback_loop"]["examples"])
        subject, text = draft_email(ai, lead, role, rules, past, env["SENDER_NAME"], str(body.get("note") or ""), self.past())
        return {"id": self.store.save_draft(lead, role, subject, text, context, vector, [d["id"] for d in past])}

    def _draft(self, lead, body):
        draft = next((d for d in self.store.drafts()
                      if d["id"] == body.get("draft_id") and d["domain"] == lead["domain"]), None)
        if not draft or draft["outcome"] == "rejected":
            raise MailError("Write a new draft first.")
        return draft

    def reject(self, lead, body):
        draft = self._draft(lead, body)
        if draft["outcome"] != "open":
            raise MailError("This email was already sent.")
        self.store.decide(draft["id"], "rejected", 100, draft["ai_subject"], draft["ai_body"],
                          str(body.get("reason") or "").strip()[:500])
        return {"id": draft["id"]}

    def send(self, lead, body):
        draft = self._draft(lead, body)
        is_open = draft["outcome"] == "open"            # once sent, the text is final
        subject, text = (clean_email(body.get("subject"), body.get("body")) if is_open
                         else (draft["subject"], draft["body"]))
        to = str(body.get("to") or next(iter(recipients(self.env())), "")).strip().lower()
        if any(s["to"] == to for s in draft["sent"]):
            raise MailError("This email was already sent to that address.")
        made = self.send_mail(self.env(), to, subject, text, [x["domain"] for x in self.store.leads()])
        self.store.save_send(draft["id"], lead["domain"], to, subject, text, made)
        if is_open:
            change = change_share(f"{draft['ai_subject']}\n{draft['ai_body']}", f"{subject}\n{text}")
            self.store.decide(draft["id"], "edited" if change else "approved", change, subject, text)
        self.on_sent(draft["id"], to)
        answer = {"id": draft["id"], "sent": to}
        if draft["score"] is None:
            try:
                self.score(lead, body)
            except MailError as e:                      # it was sent; only the score is missing
                answer["warning"] = f"It was not scored. {e}"
        return answer

    def score(self, lead, body):
        draft = self._draft(lead, body)
        if draft["outcome"] == "open":
            raise MailError("The score appears after you send the email.")
        self.store.set_score(draft["id"], *score_email(track(self.ai(self.env()), self.store, "score", lead["name"]), lead, draft["subject"], draft["body"],
                                                       load_email_rules(), self.past(but=draft["id"])))
        return {"id": draft["id"]}


def build_services(env, domains):
    """Your real Google Calendar and Zoho CRM once you have signed in; the local ones until then."""
    google, calendar = Google.of(env), None
    if google.connected:
        try:
            config = load_calendar()
        except CalendarError:
            config = {}
        calendar = GoogleCalendar(google, env.get("GOOGLE_CALENDAR_ID"), config.get("timezone", "UTC"),
                                  str(config.get("utc_offset", "+00:00")))
    zoho = Zoho(env)
    return Services(calendar, lambda to: check_recipient(env, to, domains), zoho if zoho.connected else None)


def build_gmail(env):
    google = Google.of(env)
    return Gmail(google) if google.connected else None


class Cases:
    """Replies and meetings: one case for each email you sent, and the agent that handles each reply."""

    def __init__(self, store, env=load_env, ai=None, send=send_email, services=build_services, gmail=build_gmail, **options):
        self.store, self.env, self.send_mail, self.options, self.busy = store, env, send, options, threading.Lock()
        self.services, self.gmail = services, gmail
        self.watching = {"on": False, "at": None, "error": ""}
        self.looked = {"mark": None, "times": 0, "at": 0}
        self.ai = ai or (lambda env: writer(env, env["GEMINI_MODEL"], log))
        self.rules = load_agent_rules()

    def calendar_info(self):
        try:
            config = load_calendar(self.options.get("calendar_path", ROOT / "config" / "calendar.yaml"))
        except CalendarError as e:
            return {"ok": False, "text": str(e), "busy": []}
        busy = [f"{b['why']}: {', '.join(d for d in DAYS if d in b['days']) if 'days' in b else b['date']}, "
                f"{b['from']} to {b['to']}" for b in config["busy"] or []]
        return {"ok": True, "text": Calendar(config).rules_text(), "busy": busy}

    def info(self):
        env, cases = self.env(), self.store.cases()
        mine, used = recipients(env), {(c["draft_id"], c["sent_to"]) for c in cases}
        sendable = [{"draft_id": d["id"], "domain": d["domain"], "company": d["company"], "subject": d["subject"],
                     "to": s["to"]} for d in self.store.drafts() for s in d["sent"]
                    if s["to"] in mine and (d["id"], s["to"]) not in used]
        return {"ready": self.ai(env) is not None, "test_emails": mine, "cases": [{k: v for k, v in c.items() if k not in ("seen", "last")} for c in cases], "watching": self.watching,
                "sendable": sendable, "bookings": self.store.bookings(), "crm": self.store.crm_log(),
                "connections": {"calendar": Google.of(env).connected, "gmail": Google.of(env).connected,
                                "reply_to": bool(env.get("REPLY_TO")), "zoho": Zoho(env).connected},
                "tools": describe_tools(self.rules), "limits": self.rules["limits"], "calendar": self.calendar_info()}

    def do(self, action, body):
        if not self.busy.acquire(blocking=False):
            raise MailError("The agent is still working on a reply. Wait for it to finish.")
        try:
            return getattr(self, action)(body)
        finally:
            self.busy.release()

    def _case(self, body):
        case = next((c for c in self.store.cases() if c["id"] == body.get("case_id")), None)
        if not case:
            raise MailError("Pick a case first.")
        return case

    def start(self, body):
        to = str(body.get("to") or "").strip().lower()
        draft = next((d for d in self.store.drafts() if d["id"] == body.get("draft_id")), None)
        if not draft or not any(s["to"] == to for s in draft["sent"]):
            raise MailError("Pick an email you have sent.")
        if to not in recipients(self.env()):
            raise MailError("The agent may not write to that address.")
        if any(c["draft_id"] == draft["id"] and c["sent_to"] == to for c in self.store.cases()):
            raise MailError("That email already has a case.")
        lead = next(iter(self.store.leads({draft["domain"]})), None)
        if not lead:
            raise MailError("That company is no longer on your list.")
        case_id = self.store.save_case(lead, draft["id"], to, draft["subject"], new_state())
        sent = next(s for s in draft["sent"] if s["to"] == to)
        if sent["thread"]:
            self.store.follow(case_id, sent)
        return {"id": case_id}

    def reply(self, body):
        case, text = self._case(body), body.get("reply")
        if not isinstance(text, str) or not text.strip():
            raise MailError("Paste the prospect's reply first.")
        if len(text) > 4000:
            raise MailError("That reply is too long.")
        return self._run(case, text.strip())

    def answer(self, body):
        """The human in the loop: your own words go out in the same conversation, and then the agent carries on."""
        case, text = self._case(body), body.get("text")
        if case["status"] not in ("needs_you", "stopped"):
            raise MailError("This conversation is not waiting for you.")
        if not isinstance(text, str) or not text.strip():
            raise MailError("Write your answer first.")
        if len(text) > 4000:
            raise MailError("That answer is too long.")
        env, lead = self.env(), next(iter(self.store.leads({case["domain"]})), None)
        if not lead:
            raise MailError("That company is no longer on your list.")
        first = (lead.get("contact_name") or "there").split()[0]
        subject, mail = f"Re: {case['subject']}", f"Hi {first},\n\n{text.strip()}\n\n{mail_module.sign_off(env['SENDER_NAME'])}"
        self._sender(case, env, [x["domain"] for x in self.store.leads()])(case["sent_to"], subject, mail)
        state = {**case["state"], "crm_logged": False}
        if state["meeting_status"] == "unscheduled" and re.search(r"\b(call|talk|meet|chat)\b[^.!?]*\?", text, re.I):
            state["meeting_status"] = "asked_for_call"      # so a plain "yes" to your question is understood
        self.store.save_turn(case["id"], state, "waiting", "You answered. Waiting for their reply.",
                             [{"kind": "human", "email": {"subject": subject, "body": mail}}])
        return {"id": case["id"], "status": "waiting"}

    def _sender(self, case, env, domains):
        """Sends inside this conversation's own email thread."""
        def send(to, subject, mail):
            now = self._case({"case_id": case["id"]})
            thread = {"thread": {"id": now["thread"], "last": now["last"]}} if now["thread"] else {}
            made = self.send_mail(env, to, subject, mail, domains, **thread)
            if made:
                self.store.follow(case["id"], made)
        return send

    def _run(self, case, text, received=None):
        if case["status"] in ("booked", "closed"):
            raise MailError("This case is finished.")
        env = self.env()
        lead = next(iter(self.store.leads({case["domain"]})), None)
        if not lead:
            raise MailError("That company is no longer on your list.")
        domains = [x["domain"] for x in self.store.leads()]
        send = self._sender(case, env, domains)
        op = uuid.uuid4().hex                           # both models work on the same reply, so they are counted together
        count = lambda ai: track(ai, self.store, "reply", lead["name"], op)
        agent = ReplyAgent(self.store, count(self.ai(env)), send, env, self.rules, services=self.services(env, domains),
                           checker=count(Gemini(env["GEMINI_API_KEY"], SPARE_MODEL, timeout=20, tries=1)) if env.get("GEMINI_API_KEY") else None,
                           received=received, **self.options)
        done = agent.run(case, lead, text)
        self.store.save_turn(case["id"], done["state"], done["status"], done["reason"], done["events"])
        return {"id": case["id"], "status": done["status"]}

    def inbox(self, body):
        """Looks in Gmail for new replies to this email, and gives each one to the agent in the order they arrived."""
        case, env = self._case(body), self.env()
        if case["status"] in ("booked", "closed"):
            raise MailError("This case is finished.")
        gmail = self.gmail(env)
        if not gmail:
            raise MailError("Connect Google first: see the setup steps in the README.")
        draft = next((d for d in self.store.drafts() if d["id"] == case["draft_id"]), None)
        sent = next((x["at"] for x in (draft or {"sent": []})["sent"] if x["to"] == case["sent_to"]), case["created_at"])
        others = {c["thread"] for c in self.store.cases() if c["thread"]}
        try:
            new = gmail.thread_replies(case["thread"], case["seen"]) if case["thread"] else []
            new = new or gmail.replies(case["sent_to"], case["subject"], datetime.fromisoformat(sent).timestamp(), case["seen"], others)
        except (Transient, Permanent) as e:
            raise MailError(f"Gmail could not be read: {e}", transient=isinstance(e, Transient)) from None
        handled = 0
        for message in new:
            now = self._case(body)
            if now["status"] not in ("booked", "closed"):
                if message.get("last"):
                    self.store.follow(case["id"], last=message["last"])
                at = datetime.fromtimestamp(message["at"] / 1000, timezone.utc).isoformat(timespec="seconds") if message.get("at") else None
                self._run(now, message["text"], at)
                handled += 1
            self.store.mark_seen(case["id"], message["id"])
        return {"id": case["id"], "found": len(new), "handled": handled}

    def watch_once(self):
        """One look at every open conversation. This is what lets the agent answer by itself, with no page open.
        Reading them all is costly, so it is done when the mailbox has changed (twice, as Gmail's search can lag) and once a minute."""
        gmail, clock = self.gmail(self.env()), time.monotonic()
        if not gmail:
            self.watching = {"on": False, "at": None, "error": ""}
            return
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            mark = gmail.mark()                 # before reading, so a reply that lands meanwhile is seen next time
        except (Transient, Permanent) as e:
            self.watching = {"on": True, "at": now, "error": f"Gmail could not be read: {e}"}
            return
        if mark != self.looked["mark"]:
            self.looked = {"mark": mark, "times": 0, "at": 0}
        if self.looked["times"] >= 2 and clock - self.looked["at"] < 60:
            self.watching = {"on": True, "at": now, "error": ""}
            return
        error, old = "", datetime.now(timezone.utc) - timedelta(hours=self.rules["limits"]["silent_hours"])
        for case in self.store.cases():
            if case["status"] not in ("waiting", "needs_you", "stopped") or case["sent_to"] not in recipients(self.env()):
                continue                        # finished, or an old test to another address
            try:
                with self.busy:
                    found = self.inbox({"case_id": case["id"]})["found"]
                if not found and case["status"] == "waiting" and datetime.fromisoformat(case["updated_at"]) < old:
                    self.store.set_case_status(case["id"], "needs_you", f"No reply for {self.rules['limits']['silent_hours']} hours.")
            except MailError as e:
                error = str(e)
            except Exception as e:
                log(f"Case {case['id']}: {e!r}")
                error = "Something went wrong while answering a reply. It will be tried again."
        self.looked = {"mark": mark, "times": 0 if error else self.looked["times"] + 1, "at": clock}
        self.watching = {"on": True, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "error": error}

    def watch(self, every=4):
        while True:
            try:
                self.watch_once()
            except Exception as e:                      # the watcher must outlive any single problem
                log(f"Watching: {e!r}")
            time.sleep(every * 3 if self.watching["error"] else every)

    def results(self):
        env = self.env()
        google, sender = Google.of(env), env.get("RESEND_FROM") or "onboarding@resend.dev"
        try:
            sender = Gmail(google).address() if google.can_send() else sender
        except (Transient, Permanent):
            pass
        return results(self.store, sender, recipients(env))

    def close(self, body):
        case = self._case(body)
        if case["status"] not in ("booked", "closed"):
            self.store.set_case_status(case["id"], "closed", "Closed by you.")
        return {"id": case["id"]}


PUBLIC_HOST = (os.environ.get("RAILWAY_PUBLIC_DOMAIN") or os.environ.get("PUBLIC_HOST") or "").lower()
# On a public link anyone can press the buttons, so each kind of work has an hourly limit
HOURLY = {"/api/run": 6, "/api/draft": 30, "/api/send": 20, "/api/score": 30, "/api/reply": 0, "/api/inbox": 60, "/api/answer": 20, "/api/unlock": 20}


class Limits:
    def __init__(self, hourly, clock=time.time):
        self.hourly, self.clock, self.used, self.lock = hourly, clock, {}, threading.Lock()

    def allow(self, path):
        with self.lock:
            recent = [t for t in self.used.get(path, []) if t > self.clock() - 3600]
            ok = len(recent) < self.hourly.get(path, 60)
            self.used[path] = recent + [self.clock()] if ok else recent
            return ok


def hide(address):
    """'brad@tailscale.com' -> 'br•••@tailscale.com', for the public link."""
    if address.lower() == mail_module.RECIPIENT:
        return address                                  # not a person's address: it belongs to the demo
    name, _, domain = str(address).partition("@")
    return f"{name[:2]}•••@{domain}" if domain else address


def for_public(value):
    """The same data with every email address shortened, wherever it appears."""
    if isinstance(value, dict):
        return {k: for_public(v) for k, v in value.items()}
    if isinstance(value, list):
        return [for_public(v) for v in value]
    return ADDRESS.sub(lambda m: hide(m[0]), value) if isinstance(value, str) else value


def make_handler(store, runner, mail=None, cases=None, public=PUBLIC_HOST, limits=None):
    mail = mail or Mail(store)
    cases = cases or Cases(store)
    limits = limits or Limits(HOURLY)
    credits = costs.HunterCredits()
    icp = load_rules()
    names = {k: PHRASES.get(k, k.replace("_", " ")) for k in icp["signals"]}
    names["already_certified"] = "already has a certificate"
    mail.on_sent = lambda draft_id, to: cases.start({"draft_id": draft_id, "to": to})     # Send starts the conversation

    def leads():
        """Each company with the points every piece of proof earned, so the score can be checked by hand."""
        return [{**x, "evidence": [{**e, "points": points(e["key"], {e["key"]: e}, icp), "label": names.get(e["key"], e["key"])}
                                   for e in x["evidence"]]} for x in store.leads()]

    def owner_pass():
        """What the browser keeps after the right code: made from the code, so a new code locks every browser again."""
        code = cases.env().get("OWNER_CODE") or ""
        return hmac.new(code.encode(), b"owner", hashlib.sha256).hexdigest() if len(code) >= 8 else ""

    class Handler(BaseHTTPRequestHandler):
        def is_owner(self):
            """On the public link, only a browser that gave OWNER_CODE sees full email addresses."""
            kept, right = re.search(r"(?:^|;\s*)owner=([0-9a-f]{64})(?:;|$)", self.headers.get("Cookie") or ""), owner_pass()
            return bool(kept and right) and hmac.compare_digest(kept[1], right)

        def unlock(self, raw):
            right = cases.env().get("OWNER_CODE") or ""
            try:
                code = str(json.loads(raw).get("code") or "").strip()
            except (ValueError, AttributeError):
                code = ""
            if not owner_pass():
                return self.reply(400, {"error": "No code is set yet. Add OWNER_CODE (8 characters or more) in Railway's variables."})
            if not hmac.compare_digest(code.encode(), right.encode()):
                return self.reply(403, {"error": "That code is not right."})
            self.reply(200, {"owner": True}, cookie=f"owner={owner_pass()}; Path=/; Max-Age=2592000; HttpOnly; Secure; SameSite=Strict")

        def reply(self, status, body, kind="application/json", cookie=""):
            data = body if isinstance(body, bytes) else json.dumps(for_public(body) if public and not self.is_owner() else body).encode()
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(data)

        def is_local(self):
            """Stops other websites you visit from reading your leads through your browser."""
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].lower()
            return host in ("localhost", "127.0.0.1") or bool(public) and host in (public, "healthcheck.railway.app")

        def do_GET(self):
            path = self.path.split("?")[0]
            if not self.is_local():
                self.reply(403, {"error": "Open this page at localhost."})
            elif path in ("/", "/results", "/next"):
                self.reply(200, HOME.read_bytes(), "text/html")
            elif path == "/details":
                self.reply(200, PAGE.read_bytes(), "text/html")
            elif path == "/evals":
                self.reply(200, (ROOT / "web" / "evals.html").read_bytes(), "text/html")
            elif path == "/api/evals" and EVALS.exists():
                self.reply(200, json.loads(EVALS.read_text(encoding="utf-8")))
            elif path == "/api/state":
                self.reply(200, runner.snapshot())
            elif path == "/api/leads":
                self.reply(200, leads())
            elif path == "/api/mail":
                self.reply(200, {**mail.info(), "public": bool(public)})
            elif path == "/api/agent":
                self.reply(200, cases.info())
            elif path == "/api/costs":
                self.reply(200, {**costs.summary(store), "hunter": credits.left(cases.env().get("HUNTER_API_KEY"))})
            elif path == "/api/results":
                self.reply(200, {**cases.results(), "public": bool(public), "owner": not public or self.is_owner()})
            else:
                self.reply(404, {"error": "Not found."})

        def do_POST(self):
            # Read the request before any reply: Windows may cut the connection if it is left unread
            try:
                raw = self.rfile.read(max(0, min(int(self.headers.get("Content-Length") or 0), 1_000_000)))
            except ValueError:
                raw = b""
            if not self.is_local() or "application/json" not in (self.headers.get("Content-Type") or ""):
                return self.reply(403, {"error": "Not allowed."})
            if public and self.path in HOURLY and not limits.allow(self.path):
                return self.reply(429, {"error": "This public demo has reached its hourly limit for that. Try again later."
                                        if HOURLY[self.path] else "Replies are read from Gmail here, not pasted."})
            if self.path == "/api/unlock":
                return self.unlock(raw)
            apps = {"/api/draft": (mail, "draft"), "/api/reject": (mail, "reject"), "/api/send": (mail, "send"),
                    "/api/score": (mail, "score"), "/api/case": (cases, "start"), "/api/reply": (cases, "reply"),
                    "/api/close": (cases, "close"), "/api/inbox": (cases, "inbox"), "/api/answer": (cases, "answer")}
            if self.path in apps:
                app, action = apps[self.path]
                try:
                    body = json.loads(raw)
                    return self.reply(200, app.do(action, body if isinstance(body, dict) else {}))
                except ValueError:
                    return self.reply(400, {"error": "That request could not be read."})
                except MailError as e:
                    return self.reply(400, {"error": str(e)})
                except Exception as e:
                    log(f"Problem with {self.path}: {e!r}")
                    return self.reply(500, {"error": "Something went wrong. Try again."})
            if self.path != "/api/run":
                return self.reply(404, {"error": "Not found."})
            try:
                body = json.loads(raw)
                sites, news = clean_list(body.get("sites") or []), body.get("news") is True
                limit = max(1, min(50, int(body.get("limit") or 10)))
            except (ValueError, TypeError, AttributeError):
                return self.reply(400, {"error": "That request could not be read."})
            if not sites and not news:
                return self.reply(400, {"error": "Paste at least one website, like acme.com."})
            if not runner.start(sites, news, limit, body.get("ai") is not False):
                return self.reply(409, {"error": "A check is already running. Wait for it to finish."})
            self.reply(202, {"started": True})

        def log_message(self, *args):       # the page polls every 800 ms; do not print each one
            pass

    return Handler


class Server(ThreadingHTTPServer):
    # Windows would otherwise let a second copy share the port, and requests would go to either one
    allow_reuse_address = os.name != "nt"


def has_companies(path):
    try:
        with sqlite3.connect(path) as db:
            return db.execute("SELECT COUNT(*) FROM companies").fetchone()[0] > 0
    except sqlite3.Error:
        return False


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    load_rules()                            # fail now, not mid-run, if the Evidence Map has a mistake
    DB.parent.mkdir(parents=True, exist_ok=True)
    seed = next((p for p in (DB.parent / "seed.db", ROOT / "seed.db") if p.exists()), None)
    if seed and not has_companies(DB):                          # a new server starts with the companies already checked
        shutil.copy(seed, DB)
    store = Store(DB)
    env = load_env()
    if env["SENDER_NAME"]:
        store.update_sign_off(f"Best regards,\n{env['SENDER_NAME']}", mail_module.sign_off(env["SENDER_NAME"]))
    mail, cases = Mail(store), Cases(store)
    try:
        server = Server(("0.0.0.0" if PUBLIC_HOST or os.environ.get("PORT") else "127.0.0.1", PORT),     # a host gives PORT
                        make_handler(store, Runner(store, after=mail.draft_for_fits), mail, cases))
    except OSError:
        sys.exit(f"The dashboard is already running: http://localhost:{PORT}. To restart it, press Ctrl+C in its window first.")
    log(f"Hunter key: {'set' if env['HUNTER_API_KEY'] else 'not set'}. "
        f"Claude key: {'set' if env['ANTHROPIC_API_KEY'] else 'not set'}. "
        f"Gemini key: {'set' if env['GEMINI_API_KEY'] else 'not set'}. "
        f"Resend key: {'set' if env['RESEND_API_KEY'] else 'not set'}.")
    threading.Thread(target=cases.watch, daemon=True).start()
    log(f"Lead Dashboard is ready: http://localhost:{PORT}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
