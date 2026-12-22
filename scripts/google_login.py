r"""Signs in to Google once, so the dashboard can read your calendar and Gmail replies.

    .venv\Scripts\python scripts\google_login.py

Your browser opens Google's own sign-in page. The permission it keeps is written to the .env file as
GOOGLE_REFRESH_TOKEN. It is never shown on screen. Needs GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env first."""
import base64
import hashlib
import http.server
import secrets
import sys
import threading
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scraper.google import SCOPES                      # noqa: E402
from scraper.rules import load_env, set_env_value      # noqa: E402

PORT = 8766


def main():
    env = load_env()
    if not env["GOOGLE_CLIENT_ID"] or not env["GOOGLE_CLIENT_SECRET"]:
        sys.exit("Add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET to the .env file first. The README says how to get them.")
    redirect = f"http://127.0.0.1:{PORT}"
    state, verifier = secrets.token_urlsafe(16), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": env["GOOGLE_CLIENT_ID"], "redirect_uri": redirect, "response_type": "code", "scope": " ".join(SCOPES),
        "access_type": "offline", "prompt": "consent", "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
    got, done = {}, threading.Event()

    class Catch(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            got.update({k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<p>Signed in. You can close this tab and go back to the terminal.</p>")
            done.set()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", PORT), Catch)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print("Opening Google's sign-in page. If nothing opens, copy this address into your browser:\n" + url + "\n")
    webbrowser.open(url)
    if not done.wait(1200):
        sys.exit("No answer from Google after 20 minutes. Run this again.")
    server.shutdown()
    if got.get("state") != state or "code" not in got:
        sys.exit(f"Google did not give a sign-in ({got.get('error', 'wrong answer')}). Run this again.")
    r = requests.post("https://oauth2.googleapis.com/token", timeout=30, data={
        "client_id": env["GOOGLE_CLIENT_ID"], "client_secret": env["GOOGLE_CLIENT_SECRET"], "code": got["code"],
        "code_verifier": verifier, "grant_type": "authorization_code", "redirect_uri": redirect})
    token = r.json().get("refresh_token") if r.status_code == 200 else None
    if not token:
        sys.exit("Google did not give a lasting sign-in. Remove this app at myaccount.google.com/permissions and run this again.")
    set_env_value("GOOGLE_REFRESH_TOKEN", token)
    print("Done. The sign-in is saved in the .env file. Restart nothing: the dashboard reads it on the next reply.")


if __name__ == "__main__":
    main()
