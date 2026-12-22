r"""Signs in to Zoho CRM once, so the agent can write outcomes to it.

    .venv\Scripts\python scripts\zoho_login.py

Needs ZOHO_CLIENT_ID and ZOHO_CLIENT_SECRET in .env first. It asks for the one-time code from the Zoho API console,
and saves the lasting sign-in to the .env file without showing it."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scraper.failures import Permanent, Transient      # noqa: E402
from scraper.rules import load_env, set_env_value      # noqa: E402
from scraper.zoho import SCOPES, Zoho, sign_in         # noqa: E402


def main():
    env = load_env()
    if not env["ZOHO_CLIENT_ID"] or not env["ZOHO_CLIENT_SECRET"]:
        sys.exit("Add ZOHO_CLIENT_ID and ZOHO_CLIENT_SECRET to the .env file first, and save it.")
    print("In the Zoho API console, open your Self Client, then Generate Code. Use this as the scope:\n\n"
          f"{SCOPES}\n\nChoose 10 minutes, type any description, click Create, and copy the code.\n")
    code = input("Paste the code here and press Enter: ").strip()
    if not code:
        sys.exit("No code was pasted. Run this again.")
    settings, problem = sign_in(env["ZOHO_CLIENT_ID"], env["ZOHO_CLIENT_SECRET"], code)
    if problem:
        sys.exit(problem)
    for name, value in settings.items():
        set_env_value(name, value)
    try:
        Zoho({**env, **settings}).api("GET", "Leads", params={"fields": "Last_Name", "per_page": 1})
    except (Permanent, Transient) as e:
        sys.exit(f"The sign-in is saved, but Zoho CRM did not answer properly: {e}")
    print("Done. Zoho CRM is connected, and the sign-in is saved in the .env file.")


if __name__ == "__main__":
    main()
