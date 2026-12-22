"""Zoho CRM, over its web API, using a sign-in you did once with scripts/zoho_login.py.
Each outcome updates the company's Lead (it is created if it is not there yet) and adds a note to it."""
import time

import requests

from .failures import Permanent, Transient, from_status

SCOPES = "ZohoCRM.modules.leads.ALL,ZohoCRM.modules.notes.ALL"
# Zoho keeps each account in one country's data centre, and only that one knows your keys
ACCOUNTS = ("https://accounts.zoho.in", "https://accounts.zoho.com", "https://accounts.zoho.eu", "https://accounts.zoho.com.au",
            "https://accounts.zoho.jp", "https://accounts.zohocloud.ca", "https://accounts.zoho.sa")
STATUS = {"meeting_booked": "Pre-Qualified", "not_interested": "Lost Lead", "needs_human": "Contacted"}     # Zoho's own names


class Zoho:
    def __init__(self, env, call=requests.request, clock=time.time):
        self.env, self.call, self.clock = env, call, clock
        self.token, self.expires, self.api_domain, self.made = "", 0, env.get("ZOHO_API_DOMAIN") or "", {}

    @property
    def connected(self):
        return all(self.env.get(k) for k in ("ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET", "ZOHO_REFRESH_TOKEN", "ZOHO_ACCOUNTS_URL"))

    def _request(self, method, url, **kw):
        try:
            return self.call(method, url, timeout=30, **kw)
        except requests.RequestException as e:
            raise Transient(f"Zoho could not be reached ({type(e).__name__})") from None

    @staticmethod
    def _json(r):
        try:
            data = r.json()
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {}

    def _token(self):
        if self.token and self.clock() < self.expires - 60:
            return self.token
        if self.env.get("ZOHO_ACCOUNTS_URL") not in ACCOUNTS:           # the keys are only ever sent to Zoho itself
            raise Permanent("ZOHO_ACCOUNTS_URL is not a Zoho address. Run scripts/zoho_login.py again.")
        r = self._request("POST", f"{self.env['ZOHO_ACCOUNTS_URL']}/oauth/v2/token", data={
            "refresh_token": self.env["ZOHO_REFRESH_TOKEN"], "client_id": self.env["ZOHO_CLIENT_ID"],
            "client_secret": self.env["ZOHO_CLIENT_SECRET"], "grant_type": "refresh_token"})
        data = self._json(r)
        if not data.get("access_token"):                                # Zoho reports a refused sign-in in the body
            if r.status_code == 429 or r.status_code >= 500 or data.get("error") == "Access Denied":
                raise Transient("Zoho is busy and did not give access. Try again in a few minutes.")
            raise Permanent("Zoho no longer accepts the sign-in. Run scripts/zoho_login.py again.")
        self.token, self.expires = data["access_token"], self.clock() + int(data.get("expires_in") or 3600)
        self.api_domain = data.get("api_domain") or self.api_domain
        return self.token

    def api(self, method, path, **kw):
        token = self._token()
        r = self._request(method, f"{self.api_domain}/crm/v8/{path}", headers={"Authorization": f"Zoho-oauthtoken {token}"}, **kw)
        data = self._json(r)
        if r.status_code >= 400:
            raise from_status("Zoho", r.status_code, data.get("message") or data.get("code") or self._problem(data))
        return data

    @staticmethod
    def _problem(data):
        row = (data.get("data") or [{}])[0]
        field = (row.get("details") or {}).get("api_name")
        return f"{row.get('message') or row.get('code') or ''}{f' ({field})' if field else ''}".strip()

    def _save(self, method, path, row, **extra):
        """Sends one record and returns its id. Zoho can answer 200 and still refuse the record inside."""
        data = self.api(method, path, json={"data": [row], "trigger": [], **extra})     # no trigger: starts no Zoho automation
        first = (data.get("data") or [{}])[0]
        if first.get("status") != "success":
            raise Permanent(f"Zoho did not save it: {self._problem(data) or 'no reason given'}")
        return str(first["details"]["id"])

    def lead(self, lead, outcome, known=""):
        """Creates or updates the Lead. Zoho matches it by email; without an email, by the id saved last time."""
        first, _, last = (lead.get("contact_name") or "").strip().rpartition(" ")
        row = {"Company": lead["name"], "Last_Name": last or f"{lead['name']} team", "First_Name": first, "Email": lead.get("email"),
               "Designation": lead.get("contact_title"), "Website": f"https://{lead['domain']}", "Lead_Status": STATUS[outcome]}
        row = {k: v for k, v in row.items() if v}

        def send():
            if row.get("Email"):
                return self._save("POST", "Leads/upsert", row, duplicate_check_fields=["Email"])
            return self._save("PUT", f"Leads/{known}", row) if known else self._save("POST", "Leads", row)
        try:
            return send()
        except Permanent as e:
            if "Lead_Status" not in str(e):
                raise
            del row["Lead_Status"]                                      # your Zoho uses other status names; the note still says it
            return send()

    def log(self, lead, case, outcome, note, known=""):
        """Writes the outcome. Returns {id, link} of the Lead."""
        key = (case["id"], outcome)
        if key not in self.made:                                        # a retry goes on from the Lead it already saved
            self.made[key] = self.lead(lead, outcome, known)
        record = self.made[key]
        self._save("POST", f"Leads/{record}/Notes", {
            "Note_Title": f"Sprinto outreach: {outcome.replace('_', ' ')}",
            "Note_Content": f"{note}\nEmail subject: {case['subject']}\nWritten by the outreach agent (case {case['id']}).".strip(),
            "Parent_Id": {"module": {"api_name": "Leads"}, "id": record}})
        site = self.env["ZOHO_ACCOUNTS_URL"].replace("//accounts.", "//crm.")
        return {"id": record, "link": f"{site}/crm/tab/Leads/{record}"}


def sign_in(client_id, client_secret, code, call=requests.request):
    """Swaps the one-time code for a lasting sign-in, trying each data centre. Returns (settings, problem)."""
    problems = set()
    for url in ACCOUNTS:
        try:
            r = call("POST", f"{url}/oauth/v2/token", timeout=20, data={
                "grant_type": "authorization_code", "client_id": client_id, "client_secret": client_secret, "code": code})
            data = Zoho._json(r)
        except requests.RequestException:
            continue
        if data.get("refresh_token"):
            return {"ZOHO_REFRESH_TOKEN": data["refresh_token"], "ZOHO_ACCOUNTS_URL": url,
                    "ZOHO_API_DOMAIN": data.get("api_domain", "")}, ""
        problems.add(str(data.get("error") or r.status_code))
    if "invalid_code" in problems:
        return {}, "The code has expired or was already used. Generate a new one and paste it straight away."
    if "invalid_client" in problems:
        return {}, "Zoho does not know this client ID and secret. Copy both again from the Client Secret tab into .env."
    return {}, f"Zoho did not accept the sign-in ({', '.join(sorted(problems)) or 'no answer'})."
