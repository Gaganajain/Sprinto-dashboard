#!/usr/bin/env bash
# Checks this week's funding news and writes output/daily_record_<date>.html and .csv
# 8 AM on weekdays, India time. Add both lines with: crontab -e
#   CRON_TZ=Asia/Kolkata
#   0 8 * * 1-5 /path/to/lead-dashboard/scripts/run_daily.sh >> /path/to/lead-dashboard/data/daily.log 2>&1
# CRON_TZ works on Linux. On a Mac, or if your computer is already on India time, leave it out.
set -euo pipefail
cd "$(dirname "$0")/.."
for python in .venv/bin/python .venv/Scripts/python.exe python3; do
  if command -v "$python" >/dev/null; then exec "$python" -m scraper.run "$@"; fi
done
echo "Python was not found" >&2
exit 1
