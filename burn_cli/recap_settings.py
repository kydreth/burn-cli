"""Settings for `burn --recap`: the presets, the config overrides, the calendar.

A preset is data. It is merged with the "recap" object of the config file into
one resolved settings dict, and nothing after resolve_settings() looks at which
preset was picked.
"""

import copy
import math
import re
from datetime import date, datetime, timedelta, timezone

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
SECTIONS = ("grid", "shipped", "rework", "waiting", "wip", "trend")

PRESETS = {
    "xp": {
        "name": "Continuous pull",
        "summary": "No sprints. Pull the next ready tasks and hand them to agents.",
        "period": "last 7 days",
        "iterations": None,
        "wip": {"per_assignee": 3, "doing_total": 6},
        "compare": 3,
    },
    "sprint": {
        "name": "Sprints",
        "summary": "Two-week sprints. Plan, open, run and close each one.",
        "period": "current sprint",
        "iterations": {"length_days": 10, "starts_on": "monday", "anchor": None},
        "wip": {"per_assignee": 3, "doing_total": 5},
        "compare": 2,
    },
    "flowwip": {
        "name": "WIP-limited flow",
        "summary": "No sprints. Strict column limits; pull only when a slot frees up.",
        "period": "last 100 shipped",
        "iterations": None,
        "wip": {"per_assignee": 1, "doing_total": 4},
        "compare": 3,
    },
}
DEFAULT_STYLE = "xp"

COMMON = {
    "time_zone": None,          # None = the computer's own zone
    "week_starts": "monday",
    "phases": {},
    "day_parts": 24,
    "sections": list(SECTIONS),
}

PERIOD_FORMS = '"last N days", "this week", "current sprint" or "last N shipped"'


class SettingsError(ValueError):
    """A recap setting that can't be used. The message starts with its key."""


def _bad(key, why):
    raise SettingsError(f"{key}: {why}")


def _whole(key, v, lo, hi=None):
    if isinstance(v, bool) or not isinstance(v, int) or v < lo or (hi is not None and v > hi):
        span = f"from {lo} to {hi}" if hi is not None else f"of {lo} or more"
        _bad(key, f"must be a whole number {span}, got {v!r}")
    return v


def _weekday(key, v):
    """Accept a full weekday name or its first three letters; return its index."""
    if isinstance(v, str):
        for i, name in enumerate(WEEKDAYS):
            if v.lower() in (name, name[:3]):
                return i
    _bad(key, f"must be a weekday name, got {v!r}")


def parse_date(key, v):
    try:
        return datetime.strptime(v, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        _bad(key, f"must be a date like 2026-01-05, got {v!r}")


def parse_period(v, key="recap.period"):
    """→ ("days", n) | ("week",) | ("sprint",) | ("shipped", n)"""
    text = v.strip().lower() if isinstance(v, str) else ""
    m = re.match(r"last (\d+) (days?|shipped)$", text)
    if m and 1 <= int(m.group(1)) <= 366:
        return ("shipped" if m.group(2) == "shipped" else "days", int(m.group(1)))
    if text == "this week":
        return ("week",)
    if text == "current sprint":
        return ("sprint",)
    _bad(key, f"must be {PERIOD_FORMS}, got {v!r}")


def parse_zone(v, key="recap.time_zone"):
    if v is None:
        return None
    if not isinstance(v, str):
        _bad(key, f"must be a zone name like \"Europe/Paris\" or \"UTC\", got {v!r}")
    m = re.match(r"UTC(?:([+-])(\d{1,2})(?::([0-5]\d))?)?$", v)
    if m:
        sign, hours, minutes = m.groups()
        delta = timedelta(hours=int(hours or 0), minutes=int(minutes or 0))
        if delta > timedelta(hours=14):
            _bad(key, f"offset is out of range: {v!r}")
        return timezone(-delta if sign == "-" else delta, v)
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        _bad(key, "zone names need Python 3.9 or newer; use an offset like \"UTC-5\", "
                  "or leave it out to use this computer's zone")
    try:
        return ZoneInfo(v)
    except Exception:  # ZoneInfoNotFoundError, ValueError, or OSError by platform
        _bad(key, f"unknown time zone {v!r}")


def _merge(base, over, allowed, prefix):
    """Shallow merge of `over` into `base`, refusing keys that aren't settings."""
    if not isinstance(over, dict):
        _bad(prefix, f"must be an object, got {over!r}")
    for k in over:
        if k not in allowed:
            _bad(f"{prefix}.{k}", f"unknown setting (known: {', '.join(allowed)})")
    return dict(base, **over)


def resolve_settings(overrides=None, style=None):
    """Preset + overrides → one validated settings dict. Raises SettingsError."""
    overrides = {} if overrides is None else overrides
    allowed = ("style", "period", "iterations", "wip", "compare") + tuple(COMMON)
    raw = _merge({}, overrides, allowed, "recap")
    key = "--style" if style is not None else "recap.style"
    style = style if style is not None else raw.get("style", DEFAULT_STYLE)
    if not isinstance(style, str) or style not in PRESETS:
        _bad(key, f"unknown style {style!r} (choose from {', '.join(PRESETS)})")
    s = copy.deepcopy(dict(COMMON, **PRESETS[style]))

    for k in ("period", "compare") + tuple(COMMON):
        if k in raw:
            s[k] = raw[k]
    if "wip" in raw:
        s["wip"] = _merge(s["wip"], raw["wip"], ("per_assignee", "doing_total"), "recap.wip")
    if "iterations" in raw:
        s["iterations"] = None if raw["iterations"] is None else _merge(
            s["iterations"] or {}, raw["iterations"],
            ("length_days", "starts_on", "anchor"), "recap.iterations")

    s["style"] = style
    s["_period"] = parse_period(s["period"])
    s["_tz"] = parse_zone(s["time_zone"])
    s["_week_starts"] = _weekday("recap.week_starts", s["week_starts"])
    _whole("recap.day_parts", s["day_parts"], 24, 96)
    _whole("recap.compare", s["compare"], 0, 12)
    for k, v in s["wip"].items():
        _whole(f"recap.wip.{k}", v, 1)

    it = s["iterations"]
    if it is not None:
        for k in ("length_days", "starts_on"):
            if k not in it:
                _bad(f"recap.iterations.{k}", "is needed when iterations is set")
        _whole("recap.iterations.length_days", it["length_days"], 1, 60)
        first = _weekday("recap.iterations.starts_on", it["starts_on"])
        if it.get("anchor") is None:
            _bad("recap.iterations.anchor", "sprints need a start date. Set it in the config file to the first day of any "
                                            "one sprint: {\"recap\": {\"iterations\": {\"anchor\": \"YYYY-MM-DD\"}}}")
        s["_anchor"] = parse_date("recap.iterations.anchor", it["anchor"])
        if s["_anchor"].weekday() != first:
            _bad("recap.iterations.anchor",
                 f"{it['anchor']} is a {WEEKDAYS[s['_anchor'].weekday()]}, but starts_on is {it['starts_on']}")
    elif s["_period"] == ("sprint",):
        _bad("recap.period", "\"current sprint\" needs recap.iterations")

    if not isinstance(s["phases"], dict):
        _bad("recap.phases", f"must be an object of name: [weekdays], got {s['phases']!r}")
    s["_phase_of"] = {}
    for name, days in s["phases"].items():
        pkey = f"recap.phases.{name}"
        if not isinstance(days, list) or not days:
            _bad(pkey, f"must be a list of weekdays, got {days!r}")
        for d in days:
            i = _weekday(pkey, d)
            if i in s["_phase_of"]:
                _bad(pkey, f"{WEEKDAYS[i]} is already in phase {s['_phase_of'][i]!r}")
            s["_phase_of"][i] = name

    secs = s["sections"]
    if not isinstance(secs, list) or not secs or len(set(map(str, secs))) != len(secs):
        _bad("recap.sections", f"must be a list without repeats, got {secs!r}")
    for x in secs:
        if x not in SECTIONS:
            _bad("recap.sections", f"unknown section {x!r} (known: {', '.join(SECTIONS)})")
    return s


# ── Calendar ──────────────────────────────────────────────────────────────────

class Zone:
    """Local days for one time zone. tz None = the computer's own zone."""

    def __init__(self, tz=None):
        self.tz = tz

    def local(self, epoch):
        return datetime.fromtimestamp(epoch, self.tz)

    def day(self, epoch):
        return self.local(epoch).date()

    def start(self, day):
        """Epoch of local midnight at the start of `day`."""
        return datetime(day.year, day.month, day.day, tzinfo=self.tz).timestamp()

    def label(self, epoch):
        name = getattr(self.tz, "key", None) or (self.tz and self.tz.tzname(None))
        return name or f"local time, {self.local(epoch).astimezone().strftime('%Z')}"


def sprint_span(length_days):
    """Calendar days from one sprint start to the next (whole weeks)."""
    return 7 * math.ceil(length_days / 5)


def sprint_at(settings, day):
    """The sprint that contains `day`, or None when sprints are off."""
    it = settings["iterations"]
    if it is None:
        return None
    span = sprint_span(it["length_days"])
    start = settings["_anchor"] + timedelta(days=(day - settings["_anchor"]).days // span * span)
    working = [d for d in (start + timedelta(days=i) for i in range(span)) if d.weekday() < 5]
    working = working[:it["length_days"]]
    return {
        "start": start,
        "last_working_day": working[-1],
        "next_start": start + timedelta(days=span),
        "length_days": it["length_days"],
        "working_day": sum(d <= day for d in working),
    }


def calendar_first(settings, zone, now):
    """(first day of the current period, its length in days, today)."""
    kind = settings["_period"]
    today = zone.day(now)
    if kind[0] == "days":
        return today - timedelta(days=kind[1] - 1), kind[1], today
    if kind[0] == "week":
        return today - timedelta(days=(today.weekday() - settings["_week_starts"]) % 7), 7, today
    return sprint_at(settings, today)["start"], sprint_span(settings["iterations"]["length_days"]), today


def calendar_periods(settings, zone, now):
    """[current, previous, ...] as (start, end) epochs, for calendar periods.

    The current period is still running, so each earlier one is cut at the same
    point: three days into this week is compared with three days of last week.
    """
    first, span, today = calendar_first(settings, zone, now)
    into_day = now - zone.start(today)
    out = []
    for i in range(settings["compare"] + 1):
        back = timedelta(days=i * span)
        out.append((zone.start(first - back), zone.start(today - back) + into_day))
    return out


def shipped_periods(settings, ship_times, now, floor):
    """Blocks of N shipped changes, newest first. Returns (periods, complete).

    A block runs from the change before its first one up to its last one, so it
    holds the work that led to exactly N changes. `floor` is how far back the
    logs were read; without N changes since then the block starts there.
    """
    n = settings["_period"][1]
    times = sorted(ship_times, reverse=True)
    if len(times) <= n:
        return [(floor, now)], False
    out, end = [], now
    for i in range(settings["compare"] + 1):
        cut = (i + 1) * n
        if cut >= len(times):
            break
        out.append((times[cut], end))
        end = times[cut]
    return out, True
