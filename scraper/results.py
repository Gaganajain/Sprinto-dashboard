"""Everything the Results page shows, gathered from the database in one go."""
from datetime import datetime

from .agent import LABELS
from .pipeline import PAGE_NAMES

LABEL_NAMES = {"interested": "Interested", "needs_more_info": "Needs more info", "hesitant": "Hesitant",
               "not_interested": "Not interested", "auto_reply": "Automatic reply"}
DOING = {"reply_and_ask": "Replied to {c} with an answer, and asked if they are free for a call",
         "follow_up_after_no": "Sent {c} one polite follow-up after their no",
         "propose_time": "Offered {c} {n}",
         "book_meeting": "Booked a call with {c}",
         "update_crm": "Wrote {c} to the CRM: {o}",
         "escalate_to_human": "Handed {c} to you: {r}"}


def label_of(reply):
    """The agent's label; older replies, read before labels existed, fall back to the simple reading."""
    return reply.get("label") or {"interested": "interested", "not_interested": "not_interested"}.get(
        reply.get("reply_status"), "auto_reply")


def seconds(a, b):
    try:
        return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()
    except (TypeError, ValueError):
        return None


def sources(lead):
    """Where the proof came from: each page once, and the news story."""
    kinds = {p["url"]: p["kind"] for p in lead["pages"]}
    seen, out = set(), []
    for e in lead["evidence"]:
        if e["url"] not in seen and not e["bad"]:
            seen.add(e["url"])
            out.append({"label": PAGE_NAMES.get(kinds.get(e["url"]), "website"), "url": e["url"]})
    if lead.get("news_url"):
        out.append({"label": "funding news", "url": lead["news_url"]})
    return out


def results(store, sender, recipients):
    leads = store.leads()
    by_domain = {x["domain"]: x for x in leads}
    # Only what went to the address in use: earlier tests to other addresses stay in the database, off this page
    drafts = [{**d, "sent": [s for s in d["sent"] if s["to"] in recipients]} for d in store.drafts()]
    cases = [c for c in store.cases() if c["sent_to"] in recipients]
    bookings = [b for b in store.bookings() if b["case_id"] in {c["id"] for c in cases}]
    by_draft = {d["id"]: d for d in drafts}

    companies = [{"name": x["name"], "domain": x["domain"], "why": x["reason"], "sources": sources(x),
                  "contact": x["contact_name"] or "", "title": x["contact_title"] or "", "email": x["email"] or "",
                  "found_by": x["contact_source"] or ""} for x in leads if x["status"] == "fit"]
    review = [{"id": d["id"], "domain": d["domain"], "company": d["company"], "subject": d["subject"], "body": d["body"]}
              for d in drafts if d["outcome"] == "open"]
    drafted = {d["domain"] for d in drafts if d["outcome"] == "open" or d["sent"]}
    never = store.suppressed(recipients)
    undrafted = [{"name": c["name"], "domain": c["domain"]} for c in companies if c["domain"] not in drafted | never]
    review = [d for d in review if d["domain"] not in never]
    edits = [d["change"] for d in drafts if d["sent"] and d["change"] is not None]

    log, conversations, readings, chart, waits = [], [], [], [], []
    for d in drafts:
        for s in d["sent"]:
            log.append({"at": s["at"], "text": f"Sent the first email to {d['company']}"})
    for case in cases:
        lead = by_domain.get(case["domain"], {})
        first = by_draft.get(case["draft_id"])
        sent = next((s for s in (first or {}).get("sent", []) if s["to"] == case["sent_to"]), None)
        chain = [{"who": "agent", "at": sent["at"], "subject": first["subject"], "body": first["body"]}] if sent else []
        last = None
        for turn in sorted({e["turn"] for e in case["events"]}):
            events = [e for e in case["events"] if e["turn"] == turn]
            reply = next((e for e in events if e["kind"] == "reply"), None)
            if reply:
                last = reply
                label = label_of(reply)
                chain.append({"who": "prospect", "at": reply.get("received") or reply["at"], "body": reply["text"]})
                log.append({"at": reply.get("at") or reply.get("received"),
                            "text": f"Read {case['company']}'s reply: {LABEL_NAMES[label]}"})
                if reply.get("disagreement") is not None:
                    chart.append({"value": reply["disagreement"], "company": case["company"], "agent": LABEL_NAMES[label],
                                  "second": LABEL_NAMES.get(reply.get("second_label"), ""), "same": label == reply.get("second_label"),
                                  "agent_interest": reply.get("interest"), "second_interest": reply.get("second_interest")})
            emails = [e for e in events if e.get("email")]
            for e in emails:
                chain.append({"who": "you" if e["kind"] == "human" else "agent", "at": e["at"], "subject": e["email"]["subject"], "body": e["email"]["body"]})
            if reply and emails:
                gap = seconds(reply.get("received"), emails[0]["at"])
                if gap is not None and gap >= 0:
                    waits.append(gap)
            for e in events:
                if e.get("kind") == "tool" and e.get("outcome") == "ok" and e["tool"] in DOING:
                    a = e.get("args") or {}
                    times = a.get("times") or []
                    log.append({"at": e.get("at"), "text": DOING[e["tool"]].format(
                        c=case["company"], n=f"{len(times)} time{'s' if len(times) != 1 else ''}", o=str(a.get("outcome", "")).replace("_", " "),
                        r=a.get("reason", ""))})
            if any(e["kind"] == "human" for e in events):
                log.append({"at": events[0]["at"], "text": f"You answered {case['company']}, and the agent took over again"})
            if reply and reply.get("handover"):
                log.append({"at": reply.get("at"), "bold": True, "text": f"Handed {case['company']} to you. {reply['handover']}"})
            elif reply and not emails:
                why = ("they asked to stop" if reply.get("opt_out") else "a clear no, after one follow-up"
                       if reply.get("reply_status") == "not_interested" else "an automatic reply"
                       if reply.get("reply_status") == "no_reply" else "nothing needed an answer")
                log.append({"at": reply.get("at"), "bold": True, "text": f"Deliberately did not reply to {case['company']} ({why})"})
        if last:
            label = label_of(last)
            readings.append({"case": case["id"], "label": LABEL_NAMES.get(label, label), "key": label,
                             "reason": last.get("label_reason") or last.get("summary", ""), "words": last.get("words", "")})
        conversations.append({"id": case["id"], "company": case["company"], "contact": lead.get("contact_name") or "",
                              "emails": len(chain), "status": case["status"], "chain": chain,
                              "to_check": [e["to_check"] for e in case["events"] if e.get("to_check")],
                              "needs_you": case["reason"] or "The agent stopped here." if case["status"] in ("needs_you", "stopped") else "",
                              "label": LABEL_NAMES[label_of(last)] if last else "Waiting for a reply",
                              "key": label_of(last) if last else "waiting"})

    meetings = [{"company": by_domain.get(b["domain"], {}).get("name", b["domain"]), "at": b["starts_at"],
                 "invite": "Sent" if b.get("event_id") or b.get("attendee") else "Not sent"} for b in bookings]
    replies = sum(1 for c in cases for e in c["events"] if e["kind"] == "reply")
    agent_emails = sum(1 for c in cases for e in c["events"] if e.get("email") and e["kind"] != "human")
    order = {id(x): i for i, x in enumerate(log)}            # same second: what happened later shows first
    log = sorted((x for x in log if x.get("at")), key=lambda x: (x["at"], order[id(x)]), reverse=True)
    interested = sum(1 for c in cases if any(label_of(e) in ("interested", "needs_more_info")
                                             for e in c["events"] if e["kind"] == "reply"))
    funnel = [("Companies checked", len(leads)), ("Good fits", len(companies)),
              ("Emailed", len({d["domain"] for d in drafts if d["sent"]})),
              ("Replied", sum(1 for c in cases if any(e["kind"] == "reply" for e in c["events"]))),
              ("Interested", interested), ("Meetings booked", len({b["case_id"] for b in bookings}))]
    return {"sender": sender, "funnel": [{"stage": a, "count": b} for a, b in funnel], "recipients": recipients, "companies": companies, "checked": len(leads),
            "review": review, "undrafted": undrafted,
            "counters": {"sent": sum(len(d["sent"]) for d in drafts) + agent_emails, "replies": replies,
                         "meetings": len(bookings), "reply_seconds": round(sum(waits) / len(waits)) if waits else None},
            "conversations": conversations, "readings": readings, "log": log[:60], "meetings": meetings,
            "disagreement": {"points": chart, "edits": round(sum(edits) / len(edits)) if edits else None, "edited": len(edits), "average": round(sum(p["value"] for p in chart) / len(chart), 2) if chart else None,
                             "review_line": 0.5}}
