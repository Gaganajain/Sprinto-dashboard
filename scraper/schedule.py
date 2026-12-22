"""Your calendar: a YAML file of when you are busy, plus the meetings the agent has booked."""
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml

from .rules import ROOT

DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
FORMAT = "%Y-%m-%dT%H:%M"


class CalendarError(Exception):
    """The calendar file is missing or has a mistake. The message says what to fix."""


def _clock(value):
    if not isinstance(value, str):
        raise ValueError('write clock times in quotes, like "13:00"')
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def load_calendar(path=ROOT / "config" / "calendar.yaml"):
    try:
        config = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        hours = config["working_hours"]
        config["_hours"] = (_clock(hours["from"]), _clock(hours["to"]), set(hours["days"]))
        config["_busy"] = []
        for block in config["busy"] or []:
            when = set(block["days"]) if "date" not in block else \
                (block["date"] if isinstance(block["date"], date) else date.fromisoformat(str(block["date"])))
            config["_busy"].append((when, _clock(block["from"]), _clock(block["to"]), str(block["why"])))
        config["_minutes"], config["_ahead"] = int(config["meeting_minutes"]), int(config["bookable_days"])
        if not config["_hours"][2] <= set(DAYS):
            raise ValueError("days must be Mon, Tue, Wed, Thu, Fri, Sat or Sun")
        return config
    except OSError:
        raise CalendarError("The calendar file config/calendar.yaml is missing.") from None
    except (yaml.YAMLError, KeyError, ValueError, TypeError, AttributeError) as e:
        raise CalendarError(f"The calendar file config/calendar.yaml has a mistake ({e}).") from None


def parse_time(text):
    """'2026-12-24T15:00' -> a datetime, or ValueError. Times are your own local time, with no time zone."""
    if not isinstance(text, str):
        raise ValueError
    value = datetime.fromisoformat(text.strip())
    if value.tzinfo:
        raise ValueError
    return value.replace(second=0, microsecond=0)


def next_days(now, count=14):
    """The coming days with their dates, so 'Thursday' can be turned into a date without guessing."""
    today = now.replace(hour=0, minute=0)
    return [f"{DAYS[d.weekday()]} {d:%Y-%m-%d}" for d in (today + timedelta(days=i) for i in range(count))]


def local_now(path=ROOT / "config" / "calendar.yaml"):
    """The time on your clock, even when the server is in another country."""
    try:
        offset = str(yaml.safe_load(Path(path).read_text(encoding="utf-8")).get("utc_offset", "+00:00"))
        return datetime.now(datetime.strptime(offset, "%z").tzinfo).replace(tzinfo=None)
    except (OSError, ValueError, yaml.YAMLError, AttributeError):
        return datetime.now()


class Calendar:
    def __init__(self, config, booked=(), now=None, external=None, calls=()):
        """external: your real busy times as (start, end) pairs. When given, they replace the busy list in the file."""
        self.config, self.booked, self.now = config, list(booked), now or local_now()
        self.external = external
        # Intro calls the agent booked. One deleted in Google since then no longer counts
        length = timedelta(minutes=self.config["_minutes"])
        self.calls = [c for c in calls if external is None or any(b < c + length and c < e for b, e in external)]
        self.minutes = config["_minutes"]

    def check(self, start):
        """Returns ('free' or 'busy', why). Busy always says why, so the agent can pick a better time."""
        c, end = self.config, start + timedelta(minutes=self.minutes)
        first, last, days = c["_hours"]
        day = DAYS[start.weekday()]
        at = start.hour * 60 + start.minute
        if start <= self.now:
            return "busy", "that time has already passed"
        if start > self.now + timedelta(days=c["_ahead"]):
            return "busy", f"it is more than {c['_ahead']} days away, so it cannot be booked yet"
        if day not in days or at < first or at + self.minutes > last:
            return "busy", f"it is outside working hours ({', '.join(d for d in DAYS if d in days)}, " \
                           f"{first // 60:02d}:{first % 60:02d} to {last // 60:02d}:{last % 60:02d})"
        if self.external is not None and any(b < end and start < e for b, e in self.external):
            return "busy", "it clashes with something on your Google Calendar"
        for when, begin, finish, why in ([] if self.external is not None else c["_busy"]):
            on_day = when == start.date() if not isinstance(when, set) else day in when
            if on_day and at < finish and begin < at + self.minutes:
                return "busy", why
        if any(b < end and start < b + timedelta(minutes=self.minutes) for b in self.booked):
            return "busy", "a meeting is already booked then"
        if any(b + timedelta(minutes=self.minutes) == start or end == b for b in self.calls):
            return "busy", "it would be back to back with another intro call"
        return "free", ""

    def show(self, when):
        """'Thu 24 Dec, 3:00 PM IST'"""
        hour = when.hour % 12 or 12
        return (f"{DAYS[when.weekday()]} {when.day} {when:%b}, {hour}:{when.minute:02d} "
                f"{'AM' if when.hour < 12 else 'PM'} {self.config.get('timezone_label', '')}").strip()

    def next_days(self, count=14):
        return next_days(self.now, count)

    def rules_text(self):
        first, last, days = self.config["_hours"]
        return (f"{self.minutes}-minute meetings, {', '.join(d for d in DAYS if d in days)}, "
                f"{first // 60:02d}:{first % 60:02d} to {last // 60:02d}:{last % 60:02d}, within the next "
                f"{self.config['_ahead']} days. Times are the calendar's local time ({self.config.get('timezone_label', '')}).")
