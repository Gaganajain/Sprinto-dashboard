"""The scraping loop: read a page, judge the evidence, and read another only if it could change the answer."""
import json
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlsplit

from .contacts import find_contact
from .extract import extract
from .qualify import MAYBE_ANOTHER, NOT_ENOUGH_PROOF, TOO_LITTLE_TEXT, TRUST_UNREADABLE, UNREACHABLE, page_value, points, qualify
from .rules import clean_domain, host_of, is_under
from .sources import find_website, funding_news, headline_matches, open_home
from .web import Page

BOARDS = {
    "greenhouse": r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([A-Za-z0-9_-]+)",
    "lever": r"jobs\.lever\.co/([A-Za-z0-9_-]+)",
    "ashby": r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)",
}
BOARD_API = {
    "greenhouse": ("https://boards-api.greenhouse.io/v1/boards/{}/jobs", "https://boards.greenhouse.io/{}"),
    "lever": ("https://api.lever.co/v0/postings/{}?mode=json", "https://jobs.lever.co/{}"),
    "ashby": ("https://api.ashbyhq.com/posting-api/job-board/{}", "https://jobs.ashbyhq.com/{}"),
}


def find_board(html):
    for name, pattern in BOARDS.items():
        for slug in re.findall(pattern, html.replace("\\/", "/")):
            if slug not in ("embed", "api", "v1"):
                return name, slug
    return None


def read_board(web, name, slug):
    """Open roles as a page with one job title per line."""
    api, public = (u.format(slug) for u in BOARD_API[name])
    r = web.get(api, robots=False)          # a public API, made for programs
    try:
        data = json.loads(r.body) if r.ok else None
    except ValueError:
        data = None
    if not data:
        return None
    jobs = data if isinstance(data, list) else data.get("jobs") or []
    titles = [(j.get("title") or j.get("text") or "").strip() for j in jobs]
    return Page("jobs", public, text="\n".join(dict.fromkeys(filter(None, titles)))) if any(titles) else None


MIN_TRUST_TEXT = 60       # a trust page with less text than this draws itself with code, so nothing on it could be read

class Candidates:
    """Pages we could read next: links found so far, then the usual addresses."""

    def __init__(self, home, rules):
        self.loop, self.home, self.site = rules["loop"], home, host_of(home.url)
        self.rules, self.tried = rules, {home.url.rstrip("/")}
        self.links, self.board = {k: [] for k in self.loop["page_priority"]}, None
        self.add_links(home)

    def add_links(self, page):
        for url, text in page.links:
            parts, host = urlsplit(url), host_of(url)
            on_trust_host = any(t in host or t in parts.path for t in self.loop["trust_hosts"])
            if on_trust_host:
                kind = "trust"
            elif is_under(host, self.site) and len(parts.path.strip("/").split("/")) <= 2 \
                    and not re.search(r"/(?:blog|news|docs|changelog)/", parts.path):
                where = f"{host.removesuffix(self.site)}{parts.path} {text}"
                kind = next((k for k in self.loop["page_priority"]
                             if self.loop["link_patterns"][k].search(where)), None)
            else:
                kind = None
            if kind and url not in self.links[kind]:
                self.links[kind].append(url)
        if page.kind in ("careers", "jobs", "home") and not self.board:
            self.board = find_board(page.html)

    def next(self, evidence, read_kinds):
        """(kind, url, guessed) of the page most likely to show something still missing."""
        options = []
        for order, kind in enumerate(self.loop["page_priority"]):
            value = page_value(kind, evidence, self.rules)
            if not value or kind in read_kinds:
                continue
            if kind == "jobs" and self.board:
                options.append((-value, order, kind, "board", False))
                continue
            linked = [u for u in sorted(self.links[kind], key=len)[:2] if u.rstrip("/") not in self.tried]
            guesses = [u for u in (urljoin(self.home.url, p) for p in self.loop["path_guesses"].get(kind, []))
                       if u.rstrip("/") not in self.tried]
            if linked:
                options.append((-value, order, kind, linked[0], False))
            elif guesses:
                options.append((-value, order, kind, guesses[0], True))
        # A page the site links to beats a guessed address
        options.sort(key=lambda o: (o[4], o[0], o[1]))
        return options[0][2:] if options else None


PAGE_NAMES = {"home": "homepage", "trust": "trust page", "security": "security page", "careers": "careers page",
              "jobs": "list of open jobs", "pricing": "pricing page", "about": "about page"}
ROUNDS = {"series_a": "Series A", "series_b": "Series B", "series_c": "Series C"}


class Pipeline:
    def __init__(self, web, rules, store, hunter=None, gemini=None, log=lambda m: None):
        self.web, self.rules, self.store = web, rules, store
        self.hunter, self.gemini, self.log = hunter, gemini, log
        self.say = lambda **event: None             # what the dashboard shows while it works

    def open_page(self, kind, url, candidates, pages):
        """A useful new page, or None. Many sites answer any address with their homepage."""
        if url == "board":
            found, candidates.board = candidates.board, None
            return read_board(self.web, *found)
        candidates.tried.add(url.rstrip("/"))
        r = self.web.get(url)
        if not r.ok:
            return None
        candidates.tried.add(r.url.rstrip("/"))
        home = candidates.home
        if r.url.split("#")[0].rstrip("/") in {p.url.split("#")[0].rstrip("/") for p in pages}:
            return None
        page = Page(kind, r.url, r.body)
        if page.body_text == home.body_text or re.search(r"\b404\b|not found", page.title, re.I):
            return None
        return page

    def proof_page(self, candidates, pages, evidence):
        """What a good fit is confirmed on: the trust or security page (a certificate?), then the About page (its size?)."""
        read = {p.kind for p in pages}
        kinds = () if read & {"trust", "security"} else ("trust", "security")
        for kind in (*kinds, *(() if "about" in read or "team_size" in evidence else ("about",))):
            guesses = [urljoin(candidates.home.url, p) for p in self.rules["loop"]["path_guesses"].get(kind, [])]
            for url in [*sorted(candidates.links[kind], key=len)[:1], *guesses]:
                page = self.open_page(kind, url, candidates, pages) if url.rstrip("/") not in candidates.tried else None
                if page:
                    return page
        return None

    def check(self, domain, name=None, home=None, funding_round=None, news=None, note="", unsure=False):
        """Everything about one company, ready to store."""
        result = {"domain": domain, "name": name or domain.split(".")[0].capitalize(), "status": "check", "score": 0,
                  "reason": "", "note": note, "funding_round": funding_round, "news": news, "pages": [],
                  "evidence": [], "decisions": [], "contact": None, "other_emails": []}

        def decide(page, status, score, reason):
            result["decisions"].append({"page": page, "status": status, "score": score, "reason": reason})
            result.update(status=status, score=score, reason=reason)

        say = lambda step, text, **more: self.say(company=result["name"], domain=domain, step=step, text=text, **more)
        say("start", f"Checking {domain}" + (f", which raised a {ROUNDS.get(funding_round, funding_round)}" if funding_round else ""))
        if home is None:
            home, error = open_home(self.web, domain)
            if home is None:
                say("decision", "Its website could not be opened.", status="check")
                self.log(f"{domain}: {error}")
                decide("home", "check", 0, UNREACHABLE)
                return result
        if not name:
            result["name"] = site_name(home, domain)
        pages, evidence = [home], {}
        candidates = Candidates(home, self.rules)
        thin = len(home.body_text) < self.rules["loop"]["min_homepage_chars"]
        if thin:
            decide("home", "check", 0, TOO_LITTLE_TEXT)
        while not thin:
            page = pages[-1]
            say("page", f"Read the {PAGE_NAMES.get(page.kind, page.kind)}. Gemini looks for proof and quotes it; "
                        "each quote is checked against the page", url=page.url)
            new = {}
            for key, proof in extract(page, self.rules, self.gemini, self.log).items():
                if key not in evidence:
                    new[key] = proof
                evidence.setdefault(key, proof)
            signals, bad = self.rules["signals"], self.rules["disqualifiers"]
            for key, proof in new.items():
                rule = signals.get(key) or bad.get(key)
                say("proof", rule["description"], quote=proof["quote"], url=proof["url"],
                    points=None if key in bad else points(key, evidence, self.rules), bad=key in bad)
            if not new:
                say("proof", "Nothing new on this page.", quiet=True)
            status, score, reason = qualify(evidence, funding_round, self.rules)
            decide(page.kind, status, score, reason)
            need = self.rules["decision"]["fit_score"]
            say("score", f"Score {score} of the {need} needed" + ("" if status != "more" else ", so it reads another page"),
                score=score, needed=need)
            proof_page = self.proof_page(candidates, pages, evidence) if status == "fit" else None
            if proof_page:
                say("page", f"It looks like a fit, so its {PAGE_NAMES.get(proof_page.kind, proof_page.kind)} is checked before deciding.", quiet=True)
                pages.append(proof_page)
                candidates.add_links(proof_page)
                continue
            if status != "more":
                break
            page = None
            while len(pages) <= self.rules["loop"]["max_extra_pages"] and not page:
                option = candidates.next(evidence, {p.kind for p in pages})
                if not option:
                    break
                page = self.open_page(option[0], option[1], candidates, pages)
            if not page:            # nothing left to read, or the limit is reached
                fallback = "check" if self.rules["loop"]["fallback_at_limit"] == "flag" else "drop"
                decide("end", fallback, score, NOT_ENOUGH_PROOF)
                break
            pages.append(page)
            candidates.add_links(page)

        if not thin and result["status"] == "check" and result["decisions"][-1]["page"] == "end":
            say("page", "No more useful pages to read.", quiet=True)
        if result["status"] == "fit" and any(p.kind == "trust" and len(p.body_text) < MIN_TRUST_TEXT for p in pages):
            decide("end", "check", result["score"], TRUST_UNREADABLE)
        if result["status"] == "fit":
            result["reason"] += " No SOC 2 or ISO 27001 certificate found on its website."
        if unsure and result["status"] in ("fit", "drop"):
            decide("end", "check", result["score"], MAYBE_ANOTHER)
        bad = self.rules["disqualifiers"]
        result["pages"] = [{"kind": p.kind, "url": p.url} for p in pages]
        result["evidence"] = [{"key": k, "bad": k in bad, **v} for k, v in evidence.items()]
        verdict = {"fit": "Good fit", "check": "Check yourself", "drop": "Not a fit"}[result["status"]]
        say("decision", f"{verdict}: {result['reason']}", status=result["status"], score=result["score"])
        if result["status"] == "fit":
            saved = self.store.saved_person(domain, self.rules["stage1"]["dedupe_window_days"])
            if saved:
                say("hunter", "Found this person in the last 60 days, so no new Hunter.io search is spent.")
            elif self.hunter:
                say("hunter", f"Asking Hunter.io for people at {domain}, looking for the security or compliance owner first")
            else:
                say("hunter", "No Hunter.io key, so only addresses printed on the website are used.")
            contact, others = find_contact(domain, pages, self.rules, None if saved else self.hunter, host_of(home.url))
            if saved:
                others = list(dict.fromkeys(filter(None, [contact and contact["email"], *others])))
                contact = saved
            result["contact"], result["other_emails"] = contact, others
            if contact and contact["source"] == "hunter":
                sure = f", {contact['confidence']}% sure" if contact.get("confidence") is not None else ""
                say("contact", f"{contact['name'] or 'Name not given'}, {contact['title'] or 'no title'}: {contact['email']}"
                               f"{' (confirmed)' if contact.get('verification') == 'valid' else sure}", found=True)
            elif contact:
                say("contact", f"No named person, so the address on their website is used: {contact['email']}", found=True)
            else:
                say("contact", "No email address found.", found=False)
        return result

    def run(self, sites=(), news=False, limit=None, progress=lambda **kw: None):
        """Check every company, saving each as it finishes. Returns the domains checked."""
        run_id, done, error = self.store.start_run("news" if news else "list"), [], ""
        self.say = lambda **event: progress(event=event)
        try:
            if news:
                progress(stage="finding")
                jobs = self.from_news(limit or self.rules["stage1"]["shortlist_size"], progress)
            else:
                jobs = [{"domain": d} for d in sites]
                self.say(step="news", text=f"Checking the {len(jobs)} website{'s' if len(jobs) > 1 else ''} you pasted.")
            progress(stage="checking", total=len(jobs), current=None)
            for job in jobs:
                progress(current=job["domain"])
                try:
                    result = self.check(**job)
                except Exception as e:      # one odd website must not lose the rest
                    self.log(f"{job['domain']}: {e!r}")
                    result = {"domain": job["domain"], "name": job.get("name") or job["domain"], "status": "check",
                              "score": 0, "reason": UNREACHABLE, "news": job.get("news"), "pages": [], "evidence": [],
                              "decisions": [], "contact": None, "other_emails": []}
                self.store.save(run_id, result)
                done.append(job["domain"])
                progress(finished=job["domain"])
            return done
        except Exception as e:
            error = str(e)
            raise
        finally:
            self.store.finish_run(run_id, error)

    def websites(self, companies, needed):
        """Each company with its website, looked up side by side. Never more at once than still needed, so no Hunter search is wasted."""
        waiting = list(companies)
        with ThreadPoolExecutor(6) as pool:
            while waiting and needed() > 0:
                size = needed()
                batch, waiting = waiting[:size], waiting[size:]
                yield from zip(batch, pool.map(
                    lambda c: find_website(self.web, c, self.hunter, self.rules["loop"]["min_homepage_chars"]), batch))

    def from_news(self, limit, progress):
        days, jobs = self.rules["stage1"]["dedupe_window_days"], []
        self.say(step="news", text="Searching the last 30 days of funding news for software companies.")
        companies = funding_news(self.web, self.rules, self.store, self.gemini, self.log, self.say)
        for c, (domain, home, note) in self.websites(companies, lambda: limit - len(jobs)):
            progress(current=c["name"])
            if not domain:
                self.say(company=c["name"], step="found", text=f"{c['name']} ({ROUNDS.get(c['funding_round'])}): {note}, so it is skipped.")
                self.log(f"{c['name']}: {note}")
            elif domain not in {j["domain"] for j in jobs} and not self.store.seen_recently(days, domain=domain):
                self.say(company=c["name"], domain=domain, step="found", url=c["news"]["url"],
                         text=f"{c['name']} raised a {ROUNDS.get(c['funding_round'])}. Its website: {domain}" + (f" ({note})" if note else ""))
                jobs.append({"domain": domain, "name": c["name"], "home": home, "note": note,
                             "unsure": domain != clean_domain(c.get("link") or "") and not headline_matches(c["news"]["title"], c["name"], home),
                             "funding_round": c["funding_round"], "news": c["news"]})
        return jobs


def site_name(home, domain):
    """The company's own spelling of its name, if the page title contains it."""
    stem = domain.split(".")[0]
    for part in re.split(r"\s[|–—:·-]\s|[:|·]", home.title):
        if re.sub(r"[^a-z0-9]", "", part.lower()) in (stem.replace("-", ""), domain.replace(".", "")):
            return part.strip()
    return stem.capitalize()
