"""The decision: plain arithmetic on the evidence, never AI. Also the one-line reason people read."""
import re

PHRASES = {
    "team_size": "has about 50 to 200 people",
    "b2b_software": "sells software to businesses",
    "compliance_gap": "is working towards SOC 2 / ISO 27001",
    "compliance_mentioned": "talks about SOC 2, ISO or GDPR",
    "trust_page": "has a security page",
    "enterprise_motion": "sells to large companies",
    "security_hiring": "is hiring for security",
    "enterprise_sales_hiring": "is hiring enterprise sales",
}
DROP_REASONS = {
    "already_certified": "Already has SOC 2 or ISO 27001, which is what Sprinto would sell.",
    "size": "Its team is far outside 50 to 200 people.",
    "too_large": "Too big: a public or late-stage company.",
    "consumer_only": "Sells to consumers, not businesses.",
    "not_software": "Not a software company.",
    "compliance_vendor": "Sells compliance software itself (a competitor).",
    "funding": "Wrong funding stage (not Series A–C).",
}
TOO_LITTLE_TEXT = "Its website shows too little text to judge."
NOT_ENOUGH_PROOF = "Not enough proof on the website."
MAYBE_ANOTHER = "This may be a different company with the same name."
TRUST_UNREADABLE = "Looks like a fit, but its trust page could not be read. Look there for a certificate first."
UNREACHABLE = "Its website could not be opened."


def team_size(evidence):
    """The number of people in the quote, or None if the website does not say."""
    quote = (evidence.get("team_size") or {}).get("quote", "")
    m = re.search(r"\d[\d,]*", quote)
    return int(m[0].replace(",", "")) if m else None


def points(key, evidence, rules):
    """What a signal is worth. The team size counts only inside the band."""
    rule = rules["signals"].get(key)
    if not rule:
        return 0
    size = team_size(evidence) if key == "team_size" else None
    return rule["weight"] if key != "team_size" or size is not None and rule["band"][0] <= size <= rule["band"][1] else 0


def qualify(evidence, funding_round, rules):
    """Returns (status, score, reason). status is 'fit', 'drop' or 'more'.

    funding_round is None when unknown, which neither helps nor hurts.
    """
    signals = rules["signals"]
    found = [k for k in signals if k in evidence and points(k, evidence, rules)]
    size = team_size(evidence)
    gates = [k for k, r in signals.items() if r.get("gate")]
    has_gate = all(g in evidence for g in gates)
    in_range = funding_round in rules["stage1"]["funding_rounds_allowed"]
    score = sum(points(k, evidence, rules) for k in found) + (rules["decision"]["funding_in_range_weight"] if in_range else 0)

    for key, rule in rules["disqualifiers"].items():
        if key in evidence and not (rule.get("unless_gate") and has_gate):
            return "drop", score, DROP_REASONS.get(key, rule["description"] + ".")
    if funding_round and not in_range:
        return "drop", score, DROP_REASONS["funding"]
    if size is not None and "team_size" in signals and not signals["team_size"]["far"][0] <= size <= signals["team_size"]["far"][1]:
        return "drop", score, DROP_REASONS["size"]
    if size is not None and "team_size" in signals and not signals["team_size"]["near"][0] <= size <= signals["team_size"]["near"][1]:
        return "more", score, "Its team size needs a second look."
    if has_gate and score >= rules["decision"]["fit_score"] and len([k for k in found if k != "team_size"]) >= rules["decision"]["min_signals"]:
        # "Working towards SOC 2" already says they talk about it
        said = [k for k in found if not (k == "compliance_mentioned" and "compliance_gap" in found)]
        return "fit", score, "It " + ", ".join(PHRASES.get(k, signals[k]["description"].lower()) for k in said) + "."
    return "more", score, NOT_ENOUGH_PROOF


def page_value(kind, evidence, rules):
    """How much a page of this kind could still add: the weight of missing signals it may show."""
    return sum(r["weight"] for k, r in rules["signals"].items() if k not in evidence and kind in r["look_on"])
