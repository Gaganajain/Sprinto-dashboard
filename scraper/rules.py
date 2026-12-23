"""Loads the Evidence Map and the .env keys, and holds small helpers about domains."""
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import yaml

ROOT = Path(__file__).resolve().parent.parent
FLAGS = re.I | re.M


def load_rules(path=ROOT / "config" / "evidence_map.yaml"):
    """The Evidence Map with its patterns compiled, so a typo in the file fails at start-up."""
    rules = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    for group in ("signals", "disqualifiers"):
        for rule in rules[group].values():
            rule["patterns"] = [re.compile(k, FLAGS) for k in rule["keywords"]]
            rule["quote_needs"] = re.compile(rule.get("quote_needs", ""), FLAGS)
    for level in rules["poc_hierarchy"]:
        level["pattern"] = re.compile(level["title"], FLAGS)
    rules["poc_exclude"] = re.compile(rules["poc_exclude"], FLAGS)
    loop = rules["loop"]
    loop["link_patterns"] = {k: re.compile(v, FLAGS) for k, v in loop["link_patterns"].items()}
    return rules


def load_env(path=ROOT / ".env"):
    """Keys from .env; a real environment variable wins."""
    found = {}
    if Path(path).exists():
        for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
            name, sep, value = line.partition("=")
            value = value.strip().strip("\"'")
            if sep and value and not name.strip().startswith("#"):      # an empty repeat does not erase a filled line
                found[name.strip()] = value
    names = ("HUNTER_API_KEY", "GEMINI_API_KEY", "GEMINI_MODEL", "GEMINI_WRITER_MODEL", "ANTHROPIC_API_KEY", "CLAUDE_MODEL",
             "OWNER_CODE", "RESEND_API_KEY", "RESEND_FROM", "SENDER_NAME", "TEST_EMAILS", "REPLY_TO",
             "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN", "GOOGLE_CALENDAR_ID",
             "ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET", "ZOHO_REFRESH_TOKEN", "ZOHO_ACCOUNTS_URL", "ZOHO_API_DOMAIN")
    typed = {k.upper(): v.strip() for k, v in os.environ.items() if v.strip()}     # Anthropic_API_Key is found too
    return {n: os.environ.get(n, "").strip() or typed.get(n, "") or found.get(n, "") for n in names}


def set_env_value(name, value, path=ROOT / ".env"):
    """Writes one line of the .env file and leaves every other line as it was."""
    lines = Path(path).read_text(encoding="utf-8-sig").splitlines() if Path(path).exists() else []
    line, done = f"{name}={value}", False
    for i, old in enumerate(lines):
        if old.partition("=")[0].strip() == name and not old.lstrip().startswith("#"):
            lines[i], done = (line, True) if not done else (old, True)
    if not done:
        lines.append(line)
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def host_of(url):
    try:
        return (urlsplit(url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def clean_domain(text):
    """'https://www.Acme.com/pricing' -> 'acme.com'. None if it is not a public domain name."""
    text = text.strip().strip("\"'<>,;").lower()
    host = host_of(text if "//" in text else "https://" + text)
    return host if re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}", host) else None


def is_under(host, domain):
    return host == domain or host.endswith("." + domain)
