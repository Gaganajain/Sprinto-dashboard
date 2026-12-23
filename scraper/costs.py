"""What the AI costs. Every answer reports its own token count; this file saves it and turns it into money."""
import threading
import time
import uuid

import requests
import yaml

from .rules import ROOT

JOBS = {"find": ("Find and check a company", "Reads the news, then the company's website, for proof", "company checked"),
        "draft": ("Write an email", "Writes the first email and compares it with past ones", "email written"),
        "score": ("Score a sent email", "Marks the email out of 100", "email scored"),
        "reply": ("Answer a customer's reply", "Reads it, decides, writes back; a second model reads it too", "reply handled"),
        "test": ("Test bot answer", "The same agent, plus the convincing score", "practice reply")}


def track(ai, store, job, company="", op=None):
    """Makes this model write down the tokens of every answer. op groups the calls that belong to one piece of work."""
    op = op or uuid.uuid4().hex

    def note(model, tokens_in, tokens_out):
        try:
            store.save_ai_call(op, job, company, model, int(tokens_in or 0), int(tokens_out or 0))
        except Exception as e:                      # counting must never stop the work itself
            print(f"An AI call was not counted: {e!r}", flush=True)
    for model in (ai, getattr(ai, "backup", None)):
        if model is not None:
            model.note = note
    return ai


def load_prices(path=ROOT / "config" / "prices.yaml"):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def dollars(call, prices):
    """None when the model has no price in config/prices.yaml, so a missing price never looks like a free call."""
    price = prices["models"].get(call["model"])
    return None if price is None else (call["tokens_in"] * price["input"] + call["tokens_out"] * price["output"]) / 1_000_000


def summary(store, prices=None, recent=60):
    prices = prices or load_prices()
    rate, runs = prices["rupees_per_dollar"], store.ai_runs()
    calls = [{**c, "usd": dollars(c, prices), "name": prices["models"].get(c["model"], {}).get("name", c["model"])} for c in store.ai_calls()]

    def add(rows):
        return {"calls": len(rows), "tokens_in": sum(c["tokens_in"] for c in rows), "tokens_out": sum(c["tokens_out"] for c in rows),
                "rupees": sum(c["usd"] or 0 for c in rows) * rate}

    done, jobs = {r["op"]: r for r in runs}, []
    for key, (name, what, unit) in JOBS.items():
        rows = [c for c in calls if c["job"] == key]
        if key == "find":                           # a search that is still running has no company count yet
            rows = [c for c in rows if c["op"] in done]
            count = sum(done[op]["companies"] for op in {c["op"] for c in rows})
        else:
            count = len({c["op"] for c in rows})
        total = add(rows)
        jobs.append({"key": key, "name": name, "what": what, "unit": unit, "count": count, **total,
                     "models": sorted({c["name"] for c in rows}), "each": total["rupees"] / count if count else None,
                     "tokens_each": round((total["tokens_in"] + total["tokens_out"]) / count) if count else None})
    return {"total": add(calls), "since": calls[0]["at"] if calls else None, "jobs": jobs,
            "models": [{"name": n, **add([c for c in calls if c["name"] == n])} for n in sorted({c["name"] for c in calls})],
            "runs": [{**r, **add([c for c in calls if c["op"] == r["op"]])} for r in reversed(runs)][:10],
            "recent": [{"at": c["at"], "job": JOBS.get(c["job"], (c["job"],))[0], "company": c["company"], "model": c["name"],
                        "tokens_in": c["tokens_in"], "tokens_out": c["tokens_out"], "rupees": None if c["usd"] is None else c["usd"] * rate}
                       for c in reversed(calls[-recent:])],
            "unpriced": sorted({c["model"] for c in calls if c["usd"] is None}),
            "prices": [{"name": p["name"], "input": p["input"], "output": p["output"]} for p in prices["models"].values()],
            "rate": rate, "checked": prices["checked"]}


class HunterCredits:
    """How many Hunter.io credits are left. Asking is free; it is asked at most once every 5 minutes."""

    def __init__(self, get=requests.get, clock=time.time):
        self.get, self.clock, self.at, self.last, self.lock = get, clock, None, None, threading.Lock()

    def left(self, key):
        if not key:
            return None
        with self.lock:
            if self.at is None or self.clock() - self.at > 300:
                self.at = self.clock()
                try:
                    data = self.get("https://api.hunter.io/v2/account", headers={"X-API-KEY": key}, timeout=8).json()["data"]
                    credits = data["requests"]["credits"]
                    self.last = {"used": credits["used"], "total": credits["available"], "left": credits["remaining"], "resets": data.get("reset_date")}
                except (requests.RequestException, ValueError, KeyError, TypeError):
                    pass                            # keep the last known number
            return self.last
