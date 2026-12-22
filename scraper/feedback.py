"""The feedback loop: what you did with past drafts shapes the next one.

Signal    send as it is, edit and send, or reject
Capture   Gemini's version, your version, your reason, and who it was for (the drafts table)
Retrieve  the past decisions most like this one, by meaning and by words
Apply     they go into Gemini's instructions after the fixed rules
Measure   the disagreement score: 0 = you changed nothing, 100 = you rejected everything
"""
import math
import re
from datetime import datetime, timedelta
from difflib import SequenceMatcher


def change_share(before, after):
    """How much of the text changed, from 0 to 100, compared word by word."""
    a, b = before.split(), after.split()
    if a == b:
        return 0
    return max(1, round(100 * (1 - SequenceMatcher(None, a, b, autojunk=False).ratio())))


def role_of(lead, rules):
    """The kind of person the email is for. Each kind is measured on its own."""
    if not lead.get("contact_name"):
        return "Team inbox"
    title = lead.get("contact_title") or ""
    return next((level["role"] for level in rules["poc_hierarchy"] if level["pattern"].search(title)), "Other role")


def _words(text):
    return set(re.findall(r"[a-z0-9]{3,}", text.lower()))


def similarity(words, vector, record):
    """Meaning counts for 70%, shared words for 30%. Words alone if there is no meaning to compare."""
    other = _words(record["context"] or "")
    shared = len(words & other) / len(words | other) if words | other else 0
    theirs = record["vector"]
    if not vector or len(vector) != len(theirs):
        return shared
    size = math.sqrt(sum(x * x for x in vector)) * math.sqrt(sum(x * x for x in theirs))
    return 0.7 * (sum(x * y for x, y in zip(vector, theirs)) / size if size else 0) + 0.3 * shared


def most_similar(context, vector, records, count):
    words = _words(context)
    return sorted(records, key=lambda r: (similarity(words, vector, r), r["id"]), reverse=True)[:count]


def as_examples(records):
    """Past decisions, written out for Gemini's instructions."""
    out = []
    for r in records:
        text = f"For: {r['role']} at {r['company']}\nYou wrote:\nSubject: {r['ai_subject']}\n{r['ai_body']}\n"
        if r["outcome"] == "rejected":
            text += f"The sender REJECTED this. Reason: {r['reason'] or 'not given'}"
        elif r["outcome"] == "edited":
            text += f"The sender CHANGED it to:\nSubject: {r['subject']}\n{r['body']}"
        else:
            text += "The sender APPROVED it without changes."
        out.append(f"<decision>\n{text}\n</decision>")
    return "\n".join(out)


def weekly(records, minimum, flag_above):
    """One number per role per week, newest week first. Hidden until there are enough drafts to mean something."""
    groups = {}
    for r in records:
        day = datetime.fromisoformat(r["decided_at"]).astimezone().date()
        groups.setdefault((str(day - timedelta(days=day.weekday())), r["role"]), []).append(r["change"])
    out = []
    for (week, role), changes in groups.items():
        score = round(sum(changes) / len(changes)) if len(changes) >= minimum else None
        out.append({"week": week, "role": role, "count": len(changes), "needed": minimum, "score": score,
                    "flag": score is not None and score > flag_above})
    return sorted(sorted(out, key=lambda g: g["role"]), key=lambda g: g["week"], reverse=True)
