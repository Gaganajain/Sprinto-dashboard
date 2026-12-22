"""Finds who to email: a named person from Hunter.io, or an address printed on the company's site."""
import re
from html import unescape
from urllib.parse import quote, unquote

import requests

from .rules import is_under

EMAIL = re.compile(r"(?<![\w.+%/-])[a-z0-9][\w.+-]{0,63}@(?:[a-z0-9-]+\.)+[a-z]{2,24}\b", re.I)
PLACEHOLDERS = {"you", "your", "name", "your.name", "yourname", "email", "example", "user", "username", "test",
                "john", "jane", "john.doe", "jane.doe", "johndoe", "janedoe", "first.last", "firstname.lastname"}
NO_REPLY = re.compile(r"^(?:no-?reply|do-?not-?reply|bounce|mailer-daemon)")
INBOX_ORDER = [r"^(?:security|infosec|ciso)", r"^(?:compliance|grc|trust)", r"^(?:privacy|dpo|gdpr)",
               r"^(?:hello|hey|hi|contact|info|team|founders?)$", r"^(?:sales|partner)"]
LAST = r"^(?:jobs?|careers?|recruit|hiring|press|media|abuse|billing)"


def emails_on_pages(pages, domains):
    """Company addresses printed on the pages read, most useful inbox first."""
    found = {}
    for page in pages:
        html = page.html or page.text
        html = re.sub(r"\\u00[0-9a-f]{2}|\\[nrt]", " ", html, flags=re.I)      # codes inside embedded data
        text = unescape(html) + " " + " ".join(unquote(m) for m in re.findall(r"mailto:([^\"'?>\s]+)", html, re.I))
        for address in EMAIL.findall(text):
            address = address.lower()
            local, host = address.split("@")
            if any(is_under(host, d) for d in domains) and local not in PLACEHOLDERS and not NO_REPLY.match(local):
                found.setdefault(address, page.url)

    def rank(address):
        local = address.split("@")[0]
        if re.match(LAST, local):
            return len(INBOX_ORDER) + 1
        return next((i for i, p in enumerate(INBOX_ORDER) if re.match(p, local)), len(INBOX_ORDER))
    return sorted(found, key=lambda a: (rank(a), len(a), a))


def role_rank(title, rules):
    """0 is the best person to email. None means not someone to email about compliance."""
    if not title or rules["poc_exclude"].search(title):
        return None
    return next((i for i, level in enumerate(rules["poc_hierarchy"]) if level["pattern"].search(title)), None)


def best_person(people, rules):
    ranked = [(role_rank(p.get("position"), rules), -(p.get("confidence") or 0), i)
              for i, p in enumerate(people) if p.get("value")]
    ranked = [r for r in ranked if r[0] is not None]
    if not ranked:
        return None
    p = people[min(ranked)[2]]
    return {"name": " ".join(filter(None, [p.get("first_name"), p.get("last_name")])), "title": p["position"],
            "email": p["value"].lower(), "confidence": p.get("confidence"),
            "verification": (p.get("verification") or {}).get("status"), "source": "hunter"}


class Hunter:
    """Each search uses the account's monthly quota, so answers are reused within a run."""
    URL = "https://api.hunter.io/v2/domain-search"

    def __init__(self, key, log=lambda m: None):
        self.key, self.log, self.stopped, self._seen = key, log, "", {}

    def _search(self, query):
        if self.stopped:
            return {}
        try:
            r = requests.get(f"{self.URL}?{query}&limit=10", headers={"X-API-KEY": self.key}, timeout=20)
            reply = r.json()
        except (requests.RequestException, ValueError) as e:
            self.log(f"Hunter did not answer: {type(e).__name__}")
            return {}
        if r.status_code in (401, 402, 403, 429):       # bad key or no searches left: stop asking
            self.stopped = "; ".join(e.get("details", "") for e in reply.get("errors", [])) or f"HTTP {r.status_code}"
            self.log(f"Hunter stopped: {self.stopped}")
            return {}
        return (reply.get("data") or {}) if r.status_code == 200 else {}

    def find_domain(self, company):
        data = self._search("company=" + quote(company))
        if data.get("domain"):
            self._seen[data["domain"]] = data.get("emails") or []
        return data.get("domain")

    def people(self, domain):
        """Yields lists of people to consider, stopping as soon as the caller is satisfied."""
        if domain in self._seen:
            yield self._seen[domain]
        people = self._search(f"domain={quote(domain)}&department=executive,it,legal,management").get("emails") or []
        yield people
        if not people:
            yield self._search(f"domain={quote(domain)}").get("emails") or []


def find_contact(domain, pages, rules, hunter=None, other_domain=None):
    """Returns (contact or None, other emails printed on the site)."""
    printed = emails_on_pages(pages, {domain, other_domain or domain})
    contact = None
    if hunter:
        for people in hunter.people(domain):
            contact = best_person(people, rules)
            if contact:
                break
            if people:
                titles = sorted({p.get("position") or "no title" for p in people})
                hunter.log(f"{domain}: Hunter found nobody in the right role, only {', '.join(titles)}")
    if not contact and printed:
        contact = {"name": "", "title": "", "email": printed[0], "confidence": None, "verification": None,
                   "source": "website"}
    return contact, [e for e in printed if not contact or e != contact["email"]]
