"""Run without the dashboard, for example from a schedule.

python -m scraper.run                      companies in this week's funding news
python -m scraper.run --input list.txt     a text file, or a CSV with a domain, website or url column
"""
import argparse
import csv
import json
import sys
from datetime import date

from .rules import ROOT
from .server import DB, PAGE, build_pipeline, log
from .sources import read_list
from .store import Store

STATUS = {"fit": "Good fit", "check": "Check yourself", "drop": "Not a fit"}


def safe_cell(value):
    """Stops a spreadsheet running scraped text as a formula."""
    value = str(value or "")
    return "'" + value if value[:1] in ("=", "+", "-", "@") else value


def write_record(leads, folder, day=None):
    folder.mkdir(parents=True, exist_ok=True)
    stem = folder / f"daily_record_{day or date.today().isoformat()}"
    with open(f"{stem}.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Company", "Website", "Status", "Email", "Contact", "Why", "Checked"])
        for r in leads:
            contact = ", ".join(filter(None, [r["contact_name"], r["contact_title"]]))
            w.writerow([safe_cell(v) for v in (r["name"], r["domain"], STATUS[r["status"]], r["email"], contact,
                                               r["reason"], r["checked_at"][:10])])
    # The same page as the dashboard, with the data inside it, so it opens without the server
    data = json.dumps(leads).replace("<", "\\u003c")
    html = PAGE.read_text(encoding="utf-8").replace("/*SAVED_LEADS*/null", data)
    with open(f"{stem}.html", "w", encoding="utf-8") as f:
        f.write(html)
    return stem


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="python -m scraper.run", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--input", metavar="FILE", help="websites to check, instead of funding news")
    p.add_argument("--limit", type=int, help="most companies to take from the news (default 10)")
    p.add_argument("--no-ai", action="store_true", help="use keywords even if a Gemini key is set")
    args = p.parse_args()

    sites = []
    if args.input:
        try:
            sites = read_list(args.input)
        except OSError as e:
            p.error(f"cannot read {args.input}: {e.strerror}")
        if not sites:
            p.error(f"no websites found in {args.input}")
    store = Store(DB)

    def progress(stage=None, current=None, finished=None, **_):
        if stage == "finding":
            log("Reading this week's funding news...")
        if finished:
            r = store.leads({finished})[0]
            log(f"{STATUS[r['status']]:<15}{r['domain']:<28}{r['email'] or '-':<34}{r['reason']}")

    try:
        done = build_pipeline(store, not args.no_ai).run(sites, not sites, args.limit, progress)
    except RuntimeError as e:
        log(str(e))
        return 1
    stem = write_record(store.leads(set(done)), ROOT / "output")
    log(f"{len(done)} companies checked. Saved {stem}.html and .csv")
    return 0


if __name__ == "__main__":
    sys.exit(main())
