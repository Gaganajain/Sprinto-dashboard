"""Fetching and reading pages: robots.txt respected, one request a second per site."""
import re
import threading
import time
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

USER_AGENT = "Mozilla/5.0 (compatible; LeadResearchBot/1.0)"
TIMEOUT = 15
PAGE_DEADLINE = 25          # give up on a page still trickling in after this many seconds
MAX_BYTES = 6_000_000
DELAY = 1.0


class Response:
    def __init__(self, url, status=0, body="", error=""):
        self.url, self.status, self.body, self.error = url, status, body, error

    @property
    def ok(self):
        return self.status == 200 and bool(self.body)


class Web:
    def __init__(self, delay=DELAY):
        self.delay = delay
        self._lock = threading.Lock()
        self._last = {}
        self._robots = {}

    def get(self, url, robots=True, headers=None):
        """Never raises for network trouble; the reason is in Response.error."""
        if robots:
            allowed, error = self._allowed(url)
            if not allowed:
                return Response(url, error=error)
        return self._fetch(url, headers)

    def _wait(self, host):
        with self._lock:
            now = time.monotonic()
            start = max(now, self._last.get(host, 0) + self.delay)
            self._last[host] = start
        time.sleep(start - now)

    def _fetch(self, url, headers=None):
        self._wait(urlsplit(url).netloc)
        started = time.monotonic()
        try:
            with requests.get(url, timeout=TIMEOUT, stream=True, headers={
                    "User-Agent": USER_AGENT, "Accept-Language": "en", **(headers or {})}) as r:
                data = bytearray()
                for chunk in r.iter_content(65536):
                    data += chunk
                    if len(data) > MAX_BYTES or time.monotonic() - started > PAGE_DEADLINE:
                        return Response(r.url, error="too large or too slow")
                charset = r.encoding if "charset" in r.headers.get("Content-Type", "").lower() else "utf-8"
                try:
                    body = data.decode(charset or "utf-8", "replace")
                except LookupError:
                    body = data.decode("utf-8", "replace")
                return Response(r.url, r.status_code, body, "" if r.status_code == 200 else f"HTTP {r.status_code}")
        except (requests.RequestException, UnicodeError) as e:
            return Response(url, error=type(e).__name__)

    def _allowed(self, url):
        parts = urlsplit(url)
        root = f"{parts.scheme}://{parts.netloc}"
        if root not in self._robots:
            r, rules = self._fetch(root + "/robots.txt"), None
            if r.ok and "<html" not in r.body[:500].lower():
                rules = RobotFileParser()
                rules.parse(r.body.splitlines())
            # A site that cannot be reached for robots.txt cannot be reached at all
            self._robots[root] = (rules, r.error if r.status == 0 else "")
        rules, dead = self._robots[root]
        if dead:
            return False, dead
        return (True, "") if rules is None or rules.can_fetch("LeadResearchBot", url) else (False, "robots.txt")


# ---------------------------------------------------------------- reading a page

_HIDDEN = re.compile(r"<!--.*?-->|<(script|style|svg|noscript|template|iframe)\b.*?</\1\s*>", re.I | re.S)
_LONG_ATTRIBUTE = re.compile(r"=\s*(\"[^\"]{1500,}\"|'[^']{1500,}')")
BLOCKS = ["p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "main",
          "tr", "table", "header", "footer", "nav", "blockquote", "dt", "dd", "br"]


def clean_html(html):
    """Drop code and embedded data first: Python's HTML parser can take minutes on them."""
    return _LONG_ATTRIBUTE.sub('=""', _HIDDEN.sub(" ", html))


class Page:
    """One page of a company's site, as readable text plus its links."""

    def __init__(self, kind, url, html="", text=None):
        self.kind, self.url, self.html, self.links, self.title = kind, url, html, [], ""
        if text is not None:
            self.text = text
            return
        soup = BeautifulSoup(clean_html(html), "html.parser")
        self.title = soup.title.get_text(" ", strip=True) if soup.title else ""
        meta = soup.find("meta", attrs={"name": "description"}) or soup.find("meta", property="og:description")
        about = " ".join(((meta.get("content") or "") if meta else "").split())
        for a in soup.find_all("a", href=True):
            try:
                url = urljoin(self.url, a["href"].strip()).split("#")[0]
            except ValueError:
                continue
            if url.startswith(("http://", "https://")):
                self.links.append((url, " ".join(a.get_text(" ").split())[:80]))
        self.body_text = _text(soup)
        self.text = "\n".join(filter(None, [self.title, about, self.body_text]))


def _text(soup):
    for tag in soup(["head"]):
        tag.decompose()
    for s in soup.find_all(string=True):
        s.replace_with(re.sub(r"\s+", " ", s))
    for tag in soup(BLOCKS):
        tag.insert_before("\n")
        tag.insert_after("\n")
    for tag in soup(["a", "button", "td", "th", "label"]):
        tag.append(" ")
    out, seen = [], set()
    for line in soup.get_text("").splitlines():
        line = " ".join(line.split())
        if line and line not in seen:       # desktop and mobile menus repeat
            seen.add(line)
            out.append(line)
    return "\n".join(out)
