"""Google Calendar and Gmail, over their plain web APIs, using a sign-in you did once with scripts/google_login.py."""
import base64
import hashlib
import re
import time
from email.message import EmailMessage
from email.utils import formataddr
from datetime import datetime, timedelta, timezone

import requests

from .failures import Permanent, Transient, from_status

CALENDAR = "https://www.googleapis.com/calendar/v3"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
SCOPES = ("https://www.googleapis.com/auth/calendar.events", "https://www.googleapis.com/auth/calendar.freebusy",
          "https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/gmail.send")
_open = {}                 # one connection per sign-in, so its short-lived access is reused


class Google:
    def __init__(self, env, call=requests.request, clock=time.time):
        self.env, self.call, self.clock = env, call, clock
        self.token, self.expires, self.scopes, self.address = "", 0, (), ""

    @classmethod
    def of(cls, env):
        key = tuple(env.get(k) or "" for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN"))
        return _open.setdefault(key, cls(dict(env)))

    def can_send(self):
        """True once you have signed in with the permission to send. Older sign-ins can only read."""
        if not self.connected:
            return False
        self._token()
        return SCOPES[-1] in self.scopes

    @property
    def connected(self):
        return all(self.env.get(k) for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN"))

    def _token(self):
        if self.token and self.clock() < self.expires - 60:
            return self.token
        try:
            r = self.call("POST", "https://oauth2.googleapis.com/token", timeout=30, data={
                "client_id": self.env["GOOGLE_CLIENT_ID"], "client_secret": self.env["GOOGLE_CLIENT_SECRET"],
                "refresh_token": self.env["GOOGLE_REFRESH_TOKEN"], "grant_type": "refresh_token"})
        except requests.RequestException as e:
            raise Transient(f"Google could not be reached ({type(e).__name__})") from None
        if r.status_code != 200:
            if r.status_code in (400, 401):
                raise Permanent("Google no longer accepts the sign-in. Run scripts/google_login.py again.")
            raise from_status("Google sign-in", r.status_code)
        data = r.json()
        self.token, self.expires = data["access_token"], self.clock() + int(data.get("expires_in", 3600))
        self.scopes = tuple(str(data.get("scope", "")).split())
        return self.token

    def api(self, method, url, ok=(200,), **kw):
        try:
            r = self.call(method, url, timeout=30, headers={"Authorization": f"Bearer {self._token()}"}, **kw)
        except requests.RequestException as e:
            raise Transient(f"Google could not be reached ({type(e).__name__})") from None
        if r.status_code in ok:
            return r
        try:
            why = r.json()["error"]["message"]
        except (ValueError, KeyError, TypeError):
            why = ""
        if "has not been used" in why or "is disabled" in why:
            name = "Gmail API" if "gmail" in url else "Google Calendar API"
            raise Permanent(f"The {name} is switched off in your Google Cloud project. Open it there and click Enable, then wait a minute.")
        if r.status_code == 429 or r.status_code == 403 and re.search(r"quota|rate limit", why, re.I):
            raise OverLimit("Google's limit for this minute is used up, so nothing was sent or changed. Try again in a minute")
        raise from_status("Google", r.status_code, why)


class OverLimit(Transient):
    """Google turned the request away before doing anything, so it is safe to ask again later."""


class GoogleCalendar:
    def __init__(self, google, calendar_id="primary", zone="UTC", offset="+00:00"):
        self.g, self.id, self.zone = google, calendar_id or "primary", zone
        sign, hours, minutes = (-1 if offset.startswith("-") else 1), *map(int, offset.lstrip("+-").split(":"))
        self.tz = timezone(sign * timedelta(hours=hours, minutes=minutes))

    def local(self, text):
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(self.tz).replace(tzinfo=None)

    def busy(self, start, end):
        """When you are not free between two local times: a list of (start, end) local times."""
        def at(value):
            return value.replace(tzinfo=self.tz).isoformat()
        r = self.g.api("POST", f"{CALENDAR}/freeBusy", json={"timeMin": at(start), "timeMax": at(end),
                                                             "timeZone": self.zone, "items": [{"id": self.id}]})
        try:
            blocks = next(iter(r.json()["calendars"].values()))["busy"]
            return [(self.local(b["start"]), self.local(b["end"])) for b in blocks]
        except (KeyError, StopIteration, TypeError, ValueError):
            raise Permanent("Google's calendar answer could not be read") from None

    def add(self, key, start, minutes, summary, attendee, note=""):
        """Creates the event and Google emails the invite. The same key never creates a second event."""
        event_id = hashlib.sha1(key.encode()).hexdigest()           # 0-9 and a-f are allowed in an event id
        end = start + timedelta(minutes=minutes)
        body = {"id": event_id, "summary": summary, "description": note, "attendees": [{"email": attendee}],
                "start": {"dateTime": start.replace(tzinfo=self.tz).isoformat(), "timeZone": self.zone},
                "end": {"dateTime": end.replace(tzinfo=self.tz).isoformat(), "timeZone": self.zone},
                "conferenceData": {"createRequest": {"requestId": event_id,
                                                     "conferenceSolutionKey": {"type": "hangoutsMeet"}}}}
        r = self.g.api("POST", f"{CALENDAR}/calendars/{self.id}/events", ok=(200, 201, 409),
                       params={"sendUpdates": "all", "conferenceDataVersion": 1}, json=body)
        if r.status_code == 409:                        # an earlier try already made this very event
            r = self.g.api("GET", f"{CALENDAR}/calendars/{self.id}/events/{event_id}")
        made = r.json() or {}
        return {"id": event_id, "link": made.get("htmlLink", ""), "meet": made.get("hangoutLink", "")}


# ---------------------------------------------------------------- Gmail

def clean_reply(text):
    """Only what the person wrote: without the quoted email under it."""
    kept = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if re.match(r"^\s*(On .{5,120} wrote:|-{2,}\s*(Original Message|Forwarded)|From:\s.+@)", line, re.I) \
                or line.startswith("________________"):
            break
        if not line.lstrip().startswith(">"):
            kept.append(line)
    return "\n".join(kept).strip()


def _plain(part):
    """The first text/plain part of a Gmail message, decoded."""
    if part.get("mimeType") == "text/plain" and part.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(part["body"]["data"] + "==").decode("utf-8", "replace")
    for sub in part.get("parts") or []:
        found = _plain(sub)
        if found:
            return found
    return ""


class Gmail:
    def __init__(self, google):
        self.g = google

    def address(self):
        """Your own Gmail address: the one every email is sent from."""
        if not self.g.address:
            self.g.address = self.g.api("GET", f"{GMAIL}/profile").json()["emailAddress"].lower()
        return self.g.address

    def mark(self):
        """A number that changes whenever anything in the mailbox changes. Asking is the cheapest call Gmail has."""
        return self.g.api("GET", f"{GMAIL}/profile").json().get("historyId")

    def send(self, to, subject, body, name="", thread=None):
        """Sends one email. thread: {id, last} of the conversation it belongs to. Returns {id, thread, last}."""
        mail = EmailMessage()
        mail["From"], mail["To"], mail["Subject"] = formataddr((" ".join(name.split()), self.address())), to, subject
        if thread and thread.get("last"):
            mail["In-Reply-To"] = mail["References"] = thread["last"]
        mail.set_content(body)
        packed = {"raw": base64.urlsafe_b64encode(mail.as_bytes()).decode()}
        if thread and thread.get("id"):
            packed["threadId"] = thread["id"]
        started = time.time()
        try:
            made = self.g.api("POST", f"{GMAIL}/messages/send", json=packed).json()
        except OverLimit:
            raise
        except Transient:                               # it may have gone out all the same: look before anyone tries again
            made = self._find_sent(to, subject, body, started)
            if not made:
                raise
        head = self._heads(self._message(made["id"]))
        return {"id": made["id"], "thread": made["threadId"], "last": head.get("message-id", "")}

    def _find_sent(self, to, subject, body, started):
        q = f'in:sent to:{to} subject:"{subject.replace(chr(34), "")}" after:{int(started) - 60}'
        try:
            for item in self.g.api("GET", f"{GMAIL}/messages", params={"q": q, "maxResults": 5}).json().get("messages") or []:
                if _plain(self._message(item["id"])["payload"]).split() == body.split():
                    return item
        except Transient as e:
            raise Permanent(f"Gmail stopped answering, so it is not certain this email was sent. Check your Sent folder ({e}).") from None
        return None

    def _message(self, message_id):
        return self.g.api("GET", f"{GMAIL}/messages/{message_id}", params={"format": "full"}).json()

    @staticmethod
    def _heads(msg):
        return {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}

    def _reply(self, msg):
        text = clean_reply(_plain(msg.get("payload", {})) or msg.get("snippet", ""))
        return {"id": msg["id"], "text": text[:4000], "at": int(msg.get("internalDate", 0)),
                "last": self._heads(msg).get("message-id", "")} if text else None

    def thread_replies(self, thread, seen=()):
        """Every new message in this conversation that we did not send, oldest first."""
        msgs = self.g.api("GET", f"{GMAIL}/threads/{thread}", params={"format": "full"}).json().get("messages") or []
        new = [self._reply(m) for m in msgs if m["id"] not in seen and "DRAFT" not in (m.get("labelIds") or [])]
        return sorted(filter(None, new), key=lambda m: m["at"])

    def replies(self, sent_to, subject, since, seen=(), other_threads=()):
        """New replies from sent_to with this subject that started a conversation of their own, oldest first."""
        q = f'from:{sent_to} subject:"{subject.replace(chr(34), "")}" after:{int(since)}'
        listed = self.g.api("GET", f"{GMAIL}/messages", params={"q": q, "maxResults": 10, "includeSpamTrash": "true"}).json().get("messages") or []
        found = []
        for item in listed:
            if item["id"] in seen or item.get("threadId") in other_threads:
                continue
            msg = self._message(item["id"])
            head = self._heads(msg)
            if sent_to.lower() in head.get("from", "").lower() and subject.lower() in head.get("subject", "").lower():
                found.append(self._reply({"id": item["id"], **msg}))
        return sorted(filter(None, found), key=lambda m: m["at"])
