"""`burn --recap`: one work period, from the logs and local git.

build() turns settings and scanned data into one plain dict. The terminal, JSON
and HTML outputs only read that dict. A figure that can't be measured is None
and prints as "unknown"; it is never 0.
"""

import html
import json
import statistics
import sys
from bisect import bisect_right
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import burn_cli as burn
from burn_cli import recap_scan as scan
from burn_cli.recap_settings import (SettingsError, Zone, calendar_periods, parse_date, resolve_settings,
                                     shipped_periods, sprint_at, sprint_span)

MAX_ROWS = 10
# How far back "last N shipped" looks for its changes, in days.
SHIPPED_LOOKBACK_DAYS = 30
# A period shorter than this is shown by the hour: by the day it is one or two columns.
HOURS_BELOW_DAYS = 2
# More columns than this are drawn as plain shades, without a number in each cell.
MAX_NUMBERED_COLUMNS = 16

# ── Figures ───────────────────────────────────────────────────────────────────

def _usage(messages):
    """Sum (ts, output, total, cost, place) tuples; unpriced = tokens with no price."""
    out = total = unpriced = 0
    cost = 0.0
    for _, o, t, c, _ in messages:
        out += o
        total += t
        if c is None:
            unpriced += t
        else:
            cost += c
    return {"output_tokens": out, "total_tokens": total, "cost_usd": cost, "unpriced_tokens": unpriced}


def _between(items, start, end, when=lambda x: x[0]):
    return [x for x in items if start < when(x) <= end]


def _summary(seconds):
    return {"count": len(seconds), "total_s": sum(seconds),
            "median_s": statistics.median(seconds) if seconds else None}


class Data:
    """Scanned logs and git, narrowed to the selected projects."""

    def __init__(self, logs, where, repos, project=None):
        self.logs, self.where, self.repos = logs, where, repos
        self.repo_project = {d: burn.project_name(r["root"], "") for d, r in repos.items()}
        # Named after the repository, so a `cd` into a subfolder isn't a new row.
        self.project = [self.repo_project.get(where.get(i)) or burn.project_name(cwd or None, "(unknown folder)")
                        for i, (cwd, _) in enumerate(logs["places"])]
        want = (project or "").lower()
        keep = [want in name.lower() for name in self.project]
        self.messages = [m for m in logs["messages"] if keep[m[4]]]
        self.waits = [w for w in logs["waits"] if keep[w[2]]]
        self.used = {d for i, d in where.items() if keep[i]}
        self.changes = sorted((when, title, d) for d in self.used for when, title, _ in repos[d]["changes"])
        self.countable = {d for d in self.used if repos[d]["countable"]}


def countable_in(data, d, start, end):
    """Can every change this repository shipped in the period be counted?"""
    r = data.repos[d]
    if d not in data.countable or (r["history_from"] or 0) > start:
        return False
    return len(_between(r["changes"], start, end)) >= len(_between(r["unmarked"], start, end, when=lambda t: t))


def per_change_figures(data, start, end, messages, basis):
    """Tokens, cost and fix share per change, all taken from the same repositories."""
    changes = [c for c in _between(data.changes, start, end) if c[2] in basis]
    u = _usage(m for m in messages if data.where.get(m[4]) in basis)
    rework = sum(bool(scan.REWORK.match(title)) for _, title, _ in changes)
    n = len(changes)
    priced = u["cost_usd"] or not u["unpriced_tokens"]
    unmarked = sum(len(_between(data.repos[d]["unmarked"], start, end, when=lambda t: t)) for d in basis)
    return {"changes": n if basis else None, "is_lower_bound": bool(unmarked), "output_tokens": u["output_tokens"], "rework": rework if n else None,
            "rework_share": rework / n if n else None,
            "output_tokens_per_change": u["output_tokens"] / n if n else None,
            "cost_per_change_usd": u["cost_usd"] / n if n and priced else None,
            "unpriced_tokens": u["unpriced_tokens"]}


def coverage(data, periods, basis):
    """How many repositories that moved in these periods the basis holds, and how many it leaves out."""
    moved = set()
    for d in data.used:
        r = data.repos[d]
        for start, end in periods:
            if (_between(r["changes"], start, end)
                    or _between(r["unmarked"] + r["unmarked_by_others"], start, end, when=lambda t: t)
                    or (r["history_from"] or 0) > start):
                moved.add(d)
    # Commits by others alone are not a change of yours in a repository that is counted.
    held = {d for d in basis if any(_between(data.repos[d]["changes"], *p) for p in periods)}
    return {"repos": len(held), "left_out": len(moved - basis)}


def shipped_figures(data, start, end, messages):
    """Changes that reached main in the period, whichever repository they are in."""
    changes = _between(data.changes, start, end)
    unmarked = {d: n for d in data.used
                for n in [len(_between(data.repos[d]["unmarked"], start, end, when=lambda t: t))] if n}
    slugs = {data.repos[d]["slug"] for d in data.used - data.countable} - {""}
    linked = sum(1 for (slug, _), ts in data.logs["links"].items() if slug in slugs and start < ts <= end)
    others = sum(len(_between(data.repos[d]["unmarked_by_others"], start, end, when=lambda t: t)) for d in data.used)
    short = any((data.repos[d]["history_from"] or 0) > start for d in data.used)
    out = {"count": None, "is_lower_bound": bool(unmarked or short),
           "commits_without_record": sum(unmarked.values()), "repos_without_record": len(unmarked),
           "commits_by_others": others, "requests_linked_there": linked, "by_project": {}}
    if not data.used or (not changes and (unmarked or others or short)):
        return out  # nothing that could be counted: unknown, not zero
    out["count"] = len(changes)
    for _, title, d in changes:
        row = out["by_project"].setdefault(data.repo_project[d], {"count": 0, "rework": 0})
        row["count"] += 1
        row["rework"] += bool(scan.REWORK.match(title))
    return out


def waiting_figures(data, zone, start, end):
    """Finished turn → next message the person typed, booked when they typed it."""
    waits = _between(data.waits, start, end, when=lambda w: w[1])
    unsure = _between(data.logs["unsure"], start, end, when=lambda t: t)
    if not waits:
        return {"known": False, "unsure_messages": len(unsure), "same_day": None, "overnight": None}
    same, night = [], []
    for done, typed, _ in waits:
        (same if zone.day(done) == zone.day(typed) else night).append(typed - done)
    return {"known": True, "unsure_messages": len(unsure), "same_day": _summary(same), "overnight": _summary(night)}


def grid(data, messages, edges, labels):
    """Output tokens per project and column. `edges` are the column start times."""
    rows = defaultdict(list)
    for m in messages:
        rows[data.project[m[4]]].append(m)
    ranked = sorted(rows, key=lambda n: (-sum(m[1] for m in rows[n]), n))
    named, rest = ranked[:MAX_ROWS], ranked[MAX_ROWS:]

    def row(name, msgs, extra=None):
        cells = [0] * len(edges)
        for m in msgs:
            cells[min(max(bisect_right(edges, m[0]) - 1, 0), len(edges) - 1)] += m[1]
        return dict({"project": name, "cells": cells}, **_usage(msgs), **(extra or {}))

    out = [row(n, rows[n]) for n in named]
    if rest:
        out.append(row("other", [m for n in rest for m in rows[n]], {"projects": len(rest)}))
    return {"columns": labels, "rows": out, "total": row("total", messages)}


def day_grid(data, zone, start, end, phase_of):
    first, last = zone.day(start + 0.001), zone.day(end)
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    labels = [{"date": d.isoformat(), "label": f"{d:%a} {d.day}", "phase": phase_of.get(d.weekday())} for d in days]
    return grid(data, _between(data.messages, start, end), [zone.start(d) for d in days], labels)


def hour_grid(data, zone, start, end, phase_of):
    first = zone.local(start).replace(minute=0, second=0, microsecond=0).timestamp()
    edges = [first + 3600 * i for i in range(int((end - first) // 3600) + 1)]
    labels = [{"date": f"{t:%Y-%m-%d}", "label": f"{t:%a} {t:%H:%M}", "phase": phase_of.get(t.weekday())}
              for t in map(zone.local, edges)]
    return grid(data, _between(data.messages, start, end), edges, labels)


def zoom_grid(data, zone, day, parts, now):
    start, end = zone.start(day), zone.start(day + timedelta(days=1))
    edges = [start + (end - start) * i / parts for i in range(parts)]
    labels = [{"label": f"{zone.local(e):%H:%M}", "future": e > now} for e in edges]
    return grid(data, _between(data.messages, start, min(end, now)), edges, labels)


def open_work(data, start, end):
    """Branches used in the period, by whether they have reached main."""
    used = defaultdict(set)
    for m in _between(data.messages, start, end):
        d, branch = data.where.get(m[4]), data.logs["places"][m[4]][1]
        if d and branch and branch not in ("HEAD", data.repos[d]["main"], "main", "master"):
            used[d].add(branch)
    if not used:
        return {"known": bool(data.used), "open": [], "shipped": 0, "unknown": 0}
    out = {"known": True, "open": [], "shipped": 0, "unknown": 0}
    with ThreadPoolExecutor(3) as pool:
        states = list(pool.map(lambda d: scan.branch_states(data.repos[d], used[d]), used))
    for d, by_branch in zip(used, states):
        for branch, state in by_branch.items():
            if state == "open":
                out["open"].append({"project": data.repo_project[d], "branch": branch})
            else:
                out[state] += 1
    out["open"].sort(key=lambda b: (b["project"], b["branch"]))
    return out


# key, label, format, how to read it from a period's figures.
TREND = (
    ("output_tokens", "Output tokens", "tokens", lambda f: f["usage"]["output_tokens"]),
    ("cost", "Cost", "usd", lambda f: f["usage"]["cost_usd"]),
    ("days", "Days in the period", "days", lambda f: f["days"]),
    ("wait_same_day", "Waiting on you, same day (median)", "time",
     lambda f: (f["waiting"]["same_day"] or {}).get("median_s")),
    ("wait_overnight", "Waiting on you, overnight (median)", "time",
     lambda f: (f["waiting"]["overnight"] or {}).get("median_s")),
)
# These only mean something over the same repositories in every period.
TREND_SAME_REPOS = (
    ("shipped", "Shipped changes", "count", lambda f: f["same_repos"]["changes"]),
    ("output_per_change", "Output tokens per change", "tokens", lambda f: f["same_repos"]["output_tokens_per_change"]),
    ("cost_per_change", "Cost per change", "usd", lambda f: f["same_repos"]["cost_per_change_usd"]),
    ("rework_share", "Titles starting with fix or revert", "share", lambda f: f["same_repos"]["rework_share"]),
)
_UNPRICED = {"cost": lambda f: f["usage"]["unpriced_tokens"],
             "cost_per_change": lambda f: f["same_repos"]["unpriced_tokens"]}


def trend(current, earlier, by_changes):
    out = []
    for key, label, fmt, read in TREND + TREND_SAME_REPOS:
        if key == ("shipped" if by_changes else "days"):
            continue  # fixed by the way the period is cut
        past = [read(f) for f in earlier]
        past = [v for v in past if v is not None]
        value = read(current)
        median = statistics.median(past) if len(past) >= 2 else None
        unpriced = _UNPRICED.get(key, lambda f: 0)
        out.append({"key": key, "label": label, "format": fmt, "value": value, "median": median,
                    "earlier": past, "change": (value - median) / median if value is not None and median else None,
                    "same_repos": any(key == t[0] for t in TREND_SAME_REPOS),
                    "unpriced_tokens": unpriced(current),
                    "is_lower_bound": key == "shipped" and current["same_repos"]["is_lower_bound"],
                    "median_is_lower_bound": any(map(unpriced, earlier)) or (
                        key == "shipped" and any(f["same_repos"]["is_lower_bound"] for f in earlier)),
                    "none": value is None and bool(current["waiting"]["known"] if key.startswith("wait_")
                                                   else current["same_repos"]["changes"] == 0 and key != "cost")})
    return out


def build(settings, data, zone, now, floor, day=None):
    by_changes = settings["_period"][0] == "shipped"
    complete = True
    if by_changes:
        periods, complete = shipped_periods(settings, [w for w, _, _ in data.changes], now, floor)
    else:
        periods = calendar_periods(settings, zone, now)

    oldest = data.logs["oldest"]
    kept = [periods[0]] + [p for p in periods[1:] if oldest is not None and oldest <= p[0]]
    here = {d for d in data.used if countable_in(data, d, *periods[0])}
    same = {d for d in here if all(countable_in(data, d, *p) for p in kept)}

    def figures(start, end):
        msgs = _between(data.messages, start, end)
        shipped = shipped_figures(data, start, end, msgs)
        by_basis = [per_change_figures(data, start, end, msgs, basis) for basis in (here, same)]
        if shipped["count"] == 0:
            for b in by_basis:
                b["changes"] = 0  # known to be none, even with no repository to count in
        return {"start": zone.local(start).isoformat(timespec="minutes"),
                "end": zone.local(end).isoformat(timespec="minutes"),
                "days": (end - start) / 86400, "usage": _usage(msgs),
                "shipped": shipped, "counted": by_basis[0], "same_repos": by_basis[1],
                "waiting": waiting_figures(data, zone, start, end)}

    start, end = periods[0]
    current = figures(start, end)
    earlier = [figures(*p) for p in kept[1:]]
    counted = dict(current["counted"], **coverage(data, kept[:1], here))
    want = settings["sections"]
    sprint = sprint_at(settings, zone.day(now))
    day = parse_date("--day", day) if day else None
    if day and day > zone.day(now):
        raise SettingsError(f"--day: {day} is in the future")

    g = None
    if day:
        g = dict(zoom_grid(data, zone, day, settings["day_parts"], now), unit="part")
    elif "grid" in want:
        unit = "hour" if end - start < HOURS_BELOW_DAYS * 86400 else "day"
        g = (hour_grid if unit == "hour" else day_grid)(data, zone, start, end, settings["_phase_of"])
        g["unit"] = unit
    phases = None
    if settings["phases"] and not day:
        phases = {name: _usage(m for m in _between(data.messages, start, end)
                               if settings["_phase_of"].get(zone.day(m[0]).weekday()) == name)
                  for name in settings["phases"]}
    active = {data.where.get(m[4]) for m in _between(data.messages, start, end)}
    ages = [{"project": data.repo_project[d], "ref": r["ref"], "updated": r["updated"],
             "age_s": now - r["updated"] if r["updated"] else None}
            for d, r in data.repos.items() if d in active and not r["local_only"] and (r["changes"] or r["unmarked"])]
    lost = _usage(m for m in _between(data.messages, start, end) if m[4] not in data.where)
    return {
        "style": settings["style"], "style_name": settings["name"], "summary": settings["summary"],
        "settings": {k: v for k, v in settings.items() if not k.startswith("_") and k not in ("style", "name", "summary")},
        "time_zone": zone.label(now), "generated": zone.local(now).isoformat(timespec="minutes"),
        "period": dict({k: current[k] for k in ("start", "end", "days")}, name=settings["period"], complete=complete),
        "sprint": sprint and {k: v.isoformat() if hasattr(v, "isoformat") else v for k, v in sprint.items()},
        "day": day.isoformat() if day else None,
        "usage": current["usage"], "grid": g, "phases": phases,
        "shipped": current["shipped"], "counted": counted, "waiting": current["waiting"],
        "wip": dict(open_work(data, start, end), limits=settings["wip"]) if "wip" in want and not day else None,
        "trend": {"earlier_periods": len(earlier), "asked_for": settings["compare"],
                  "same_repos": coverage(data, kept, same), "rows": trend(current, earlier, by_changes)} if "trend" in want else None,
        "main_branches": sorted(ages, key=lambda a: -(a["age_s"] or 0)),
        "short_histories": [{"project": data.repo_project[d], "from": zone.day(data.repos[d]["history_from"]).isoformat()}
                            for d in sorted(data.used) if (data.repos[d]["history_from"] or 0) > kept[-1][0]],
        "output_tokens_without_repo": lost["output_tokens"],
        "sections": [] if day else want,
    }


def apply_redaction(report):
    """Hash every project and branch name in the finished report."""
    def names(rows):
        for r in rows:
            for k in ("project", "branch"):
                if k in r and r.get(k) not in ("other", "total"):
                    r[k] = burn.redact(r[k])
    if report["grid"]:
        names(report["grid"]["rows"])
    if report["wip"]:
        names(report["wip"]["open"])
    names(report["main_branches"])
    names(report["short_histories"])
    for r in report["main_branches"]:
        r["ref"] = burn.redact(r["ref"])
    by = report["shipped"]["by_project"]
    report["shipped"]["by_project"] = {burn.redact(k): v for k, v in by.items()}
    return report


# ── Words shared by the terminal and the page ─────────────────────────────────

def span(seconds):
    if seconds is None:
        return "unknown"
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 600:
        return f"{seconds / 60:.1f}m"
    if seconds < 90 * 60:
        return f"{seconds / 60:.0f}m"
    if seconds < 48 * 3600:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def usd(v, unpriced=0):
    if v is None or (v == 0 and unpriced):
        return "unknown" if not unpriced else f"unknown, {burn.fmt_tokens(unpriced)} unpriced"
    text = f"${v:,.2f}" if v < 1000 else f"${v:,.0f}"
    return text + burn.unpriced_mark(unpriced)


def fmt(v, kind, unpriced=0):
    if kind == "usd":
        return usd(v, unpriced)
    if v is None:
        return "unknown"
    return {"tokens": lambda: burn.fmt_tokens(int(round(v))), "count": lambda: f"{v:g}", "days": lambda: f"{v:.1f}",
            "share": lambda: f"{v:.0%}", "time": lambda: span(v)}[kind]()


def date_words(iso):
    d = parse_date("date", iso[:10])
    return f"{d:%a} {d:%b} {d.day}"


def period_words(r):
    p = r["period"]
    text = f"{date_words(p['start'])} to {date_words(p['end'])}"
    if p["name"].endswith("shipped"):
        text = f"{date_words(p['start'])} {p['start'][11:16]} to {date_words(p['end'])} {p['end'][11:16]}"
    return text


def sprint_words(s):
    return (f"Sprint {date_words(s['start'])} to {date_words(s['last_working_day'])}: "
            f"working day {s['working_day']} of {s['length_days']}")


def shipped_count(sh):
    if sh["count"] is None:
        return "unknown"
    return f"{sh['count']}+" if sh["is_lower_bound"] else str(sh["count"])


def per_change(counted, key):
    if counted[key] is None and counted["changes"] == 0:
        return "none shipped"
    kind = "usd" if "cost" in key else "tokens"
    return fmt(counted[key], kind, counted["unpriced_tokens"] if kind == "usd" else 0)


def basis_words(b):
    return plural(b["repos"], "repository", "repositories") + (f", {b['left_out']} left out" if b["left_out"] else "")


def same_repos_words(b):
    if not b["repos"]:
        return "No repository's changes can be counted in every period" + (f" ({b['left_out']} left out)" if b["left_out"] else "")
    return (f"In the {plural(b['repos'], 'repository', 'repositories')} whose changes can be counted in every period"
            + (f" ({b['left_out']} left out)" if b["left_out"] else ""))


def plural(n, one, many=None):
    return f"{n} {one if n == 1 else many or one + 's'}"


def notes(r):
    """What the figures leave out, in the order the sections show them."""
    out, want, sh = [], r["sections"], r["shipped"]
    if not r["period"]["complete"]:
        out.append(f"Fewer changes than \"{r['period']['name']}\" asks for were found in the last "
                   f"{SHIPPED_LOOKBACK_DAYS} days, so the period starts there.")
    if "shipped" in want or "rework" in want:
        if sh["commits_without_record"]:
            text = (f"{plural(sh['commits_without_record'], 'commit')} of yours in "
                    f"{plural(sh['repos_without_record'], 'repository', 'repositories')} reached main with no merge record "
                    "(fast-forward merge or direct push). Git can't say how many changes they are, so they are not counted.")
            if sh["requests_linked_there"]:
                text += (f" The logs first link {plural(sh['requests_linked_there'], 'merge request')} there in this period, "
                         "merged or not.")
            out.append(text)
        for x in r["short_histories"]:
            out.append(f"The local history of {x['project']} starts on {date_words(x['from'])} (a shallow clone). "
                       "What it shipped before that is unknown, so it is left out of any figure that reaches further back.")
        c = r["counted"]
        if c["changes"] and (c["left_out"] or c["output_tokens"] != r["usage"]["output_tokens"]):
            out.append(f"Per-change figures and the fix or revert share use only repositories whose changes can be counted: "
                       f"{burn.fmt_tokens(c['output_tokens'])} of the {burn.fmt_tokens(r['usage']['output_tokens'])} output "
                       f"tokens and {c['changes']} of the {shipped_count(sh)} changes.")
        if sh["count"] is None and sh["commits_by_others"] and not sh["commits_without_record"]:
            out.append(f"Main only moved through {plural(sh['commits_by_others'], 'commit')} with no merge record, "
                       "under another address than your git user.email.")
        old = next((a for a in r["main_branches"] if a["age_s"] is not None), None)
        if old:
            out.append(f"Shipped changes come from local copies of main, which burn never fetches. The oldest copy, "
                       f"{old['project']}, was last updated {span(old['age_s'])} ago.")
        if r["output_tokens_without_repo"]:
            out.append(f"{burn.fmt_tokens(r['output_tokens_without_repo'])} output tokens came from folders that are gone "
                       "or are not in a repository.")
    if "waiting" in want and r["waiting"]["unsure_messages"]:
        out.append(f"{plural(r['waiting']['unsure_messages'], 'message')} carried no sign of who sent them and "
                   "are left out of waiting.")
    if "wip" in want and r["wip"]:
        if r["wip"]["unknown"]:
            out.append(f"{plural(r['wip']['unknown'], 'branch', 'branches')} used in this period no longer "
                       "exist here and no merge commit names them: shipped under another name, or dropped.")
        out.append(f"The limit of {r['wip']['limits']['per_assignee']} per assignee is not checked: "
                   "the logs don't say who a branch is assigned to.")
    return out


def waiting_rows(w):
    return [("Same day", w["same_day"]), ("Overnight", w["overnight"])] if w["known"] else []


def wip_words(w):
    n, limit = len(w["open"]), w["limits"]["doing_total"]
    if not w["known"]:
        return "unknown"
    side = f"{n - limit} over the limit" if n > limit else "at the limit" if n == limit else f"{limit - n} under the limit"
    return f"{n} open, limit {limit}: {side}"


def value_words(row):
    if row["none"]:
        return "none"
    text = fmt(row["value"], row["format"], row["unpriced_tokens"])
    return text + "+" if row["is_lower_bound"] and row["value"] is not None else text


def trend_words(row):
    if row["median"] is None:
        return "not enough history"
    text = fmt(row["median"], row["format"]) + ("+" if row["median_is_lower_bound"] else "")
    return text


def change_words(row):
    if row["format"] == "share" and row["value"] is not None and row["median"] is not None:
        points = round((row["value"] - row["median"]) * 100)
        return f"{points:+d} points" if points else "0 points"
    if row["change"] is None:
        return ""
    return f"{row['change']:+.0%}" if abs(row["change"]) >= 0.005 else "0%"


# ── Terminal ──────────────────────────────────────────────────────────────────

_SHADES = " ░▒▓█"


def _pad(text, width):
    text = str(text)
    return text[:width - 2] + "… " if len(text) >= width else text.ljust(width)


def render_text(r):
    c, B, G = burn.c, burn.BOLD, burn.GRAY
    out = ["", c(B, f"{r['style_name']}  ·  {period_words(r)}") if not r["day"] else c(B, date_words(r["day"])),
           c(G, f"{r['summary']}  Period: {r['period']['name']}. Times in {r['time_zone']}.")]
    if r["sprint"]:
        out.append(sprint_words(r["sprint"]))

    def head(title):
        out.extend(["", c(burn.CYAN, title)])

    g = r["grid"]
    numbered = g and g["unit"] != "part" and len(g["columns"]) <= MAX_NUMBERED_COLUMNS
    if g and not numbered:
        head("OUTPUT TOKENS THROUGH THE DAY" if r["day"] else f"OUTPUT TOKENS BY {g['unit'].upper()}")
        top = max([x for row in g["rows"] for x in row["cells"]] or [0])
        cols = g["columns"]
        step = max(1, len(cols) // (8 if g["unit"] == "part" else 4))
        ruler = "".join(cols[i]["label"].ljust(step) for i in range(0, len(cols), step))[:len(cols) + 5]
        out.append(" " * 26 + c(G, ruler))
        for row in g["rows"] + [g["total"]]:
            high = top if row is not g["total"] else max(row["cells"] or [0])
            marks = "".join(_SHADES[0 if not v else 1 + min(3, int(4 * v / (high + 1)))] for v in row["cells"])
            out.append(f"  {_pad(row['project'], 22)}  {marks}  {burn.fmt_tokens(row['output_tokens']):>7}")
    elif g and g["rows"]:
        head(f"OUTPUT TOKENS BY {g['unit'].upper()}")
        if any(x["phase"] for x in g["columns"]):
            out.append(" " * 26 + "".join(_pad(x["phase"] or "", 6).rjust(8) for x in g["columns"]))
        out.append(" " * 26 + c(G, "".join((x["label"][-5:] if g["unit"] == "hour" else x["label"]).rjust(8)
                                           for x in g["columns"]) + "   total  cost"))
        for row in g["rows"] + [g["total"]]:
            name = f"other ({row['projects']})" if "projects" in row else row["project"]
            cells = "".join((burn.fmt_tokens(v) if v else "·").rjust(8) for v in row["cells"])
            out.append(f"  {_pad(name, 24)}{cells}{burn.fmt_tokens(row['output_tokens']):>8}  "
                       f"{usd(row['cost_usd'], row['unpriced_tokens'])}")
    if g and not g["rows"]:
        out.append("  No tokens logged.")
    if r["phases"]:
        for name, u in r["phases"].items():
            out.append(f"  {_pad(name, 24)}{burn.fmt_tokens(u['output_tokens']):>8}  {usd(u['cost_usd'], u['unpriced_tokens'])}")

    sh = r["shipped"]
    for section in r["sections"]:
        if section == "shipped":
            head("SHIPPED CHANGES")
            out.append(f"  {shipped_count(sh)} shipped")
            out.append(f"  {per_change(r['counted'], 'output_tokens_per_change')} output tokens and "
                       f"{per_change(r['counted'], 'cost_per_change_usd')} per change ({basis_words(r['counted'])})")
            for name, v in sorted(sh["by_project"].items(), key=lambda kv: -kv[1]["count"])[:MAX_ROWS]:
                out.append(f"  {_pad(name, 24)}{v['count']:>8}")
        elif section == "rework":
            head("TITLES STARTING WITH FIX OR REVERT")
            k = r["counted"]
            out.append(f"  {per_change(k, 'rework_share') if k['rework_share'] is None else fmt(k['rework_share'], 'share')}"
                       + (f" ({k['rework']} of {k['changes']}; {basis_words(k)})" if k["changes"] else ""))
        elif section == "waiting":
            head("WAITING ON YOU")
            for label, w in waiting_rows(r["waiting"]):
                out.append(f"  {label:<12}{plural(w['count'], 'reply', 'replies'):>12}   "
                           + (f"median {span(w['median_s'])}   total {span(w['total_s'])}" if w["count"] else ""))
            if not r["waiting"]["known"]:
                out.append("  unknown")
        elif section == "wip":
            head("OPEN WORK")
            out.append(f"  {wip_words(r['wip'])}")
            for b in r["wip"]["open"][:MAX_ROWS]:
                out.append(f"  {_pad(b['project'], 24)}{b['branch']}")
            if len(r["wip"]["open"]) > MAX_ROWS:
                out.append(c(G, f"  and {len(r['wip']['open']) - MAX_ROWS} more"))
        elif section == "trend":
            t = r["trend"]
            head(f"AGAINST THE MEDIAN OF {plural(t['earlier_periods'], 'earlier period').upper()}")
            for i, row in enumerate(t["rows"]):
                if row["same_repos"] and not t["rows"][i - 1]["same_repos"]:
                    out.append(c(G, f"  {same_repos_words(t['same_repos'])}:"))
                out.append(f"  {_pad(row['label'], 38)}{value_words(row):>12}"
                           f"{trend_words(row):>20}{change_words(row):>12}")
    n = notes(r)
    if n:
        head("NOT IN THESE FIGURES")
        out.extend(f"  {x}" for x in n)
    return "\n".join(out) + "\n"


# ── HTML ──────────────────────────────────────────────────────────────────────

_RAMP = ("#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e")
_CSS = """
:root{color-scheme:light;--page:#f9f9f9;--card:#fff;--ink:#191919;--soft:#666;--line:#e7e7e7;--accent:#257de0;--over:#dc3c3d}
RAMP_LIGHT
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--page:#0b0b0b;--card:#191919;--ink:#efefef;--soft:#9c9c9c;--line:#303030;--accent:#338ced}
RAMP_DARK
}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1240px;margin:0 auto;padding:32px 24px 48px}
h1{font-size:28px;line-height:1.2;margin:0 0 4px}
h2{font-size:16px;margin:0 0 12px}
p{margin:0}.soft{color:var(--soft)}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:20px;margin-top:16px;overflow-x:auto}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:16px;margin-top:20px}
.tiles .card{margin:0;padding:16px 20px}
.big{font-size:26px;font-weight:600;line-height:1.25}
.pair{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:16px;margin-top:16px;align-items:start}
.pair .card{margin:0}
@media (min-width:1000px){.pair.narrow-first{grid-template-columns:minmax(330px,1fr) 2fr}}
.pair.narrow-first .card:only-child{grid-column:1/-1}
th.group{padding-top:18px;white-space:normal}
table{border-collapse:collapse;width:100%}
th,td{text-align:right;padding:6px 8px;font-variant-numeric:tabular-nums;white-space:nowrap}
th{font-weight:500;color:var(--soft);font-size:13px}
th:first-child,td:first-child{text-align:left;padding-left:0}
tbody tr+tr td,tbody tr+tr th{border-top:1px solid var(--line)}
.grid{border-collapse:separate;border-spacing:2px}
.grid tbody tr+tr td{border-top:0}
.grid td.c{text-align:center;border-radius:4px;font-size:13px;padding:7px 2px}
.grid th.d{text-align:center;padding:4px 2px;line-height:1.3}
.grid td.none{color:var(--soft)}
.grid.zoom td.c{padding:0;height:26px;min-width:7px;border-radius:2px}
.grid.zoom th{text-align:left;padding-left:0;font-size:12px}
.grid tr.sum td{font-weight:600}
.track{position:relative;height:10px;border-radius:4px;background:var(--line);margin:12px 0 16px}
.track i{position:absolute;inset:0 auto 0 0;border-radius:4px;background:var(--accent)}
.track.over i{background:var(--over)}
.track b{position:absolute;top:-4px;bottom:-4px;width:2px;background:var(--ink)}
ul{margin:0;padding-left:18px}li+li{margin-top:6px}
code{font:13px ui-monospace,Menlo,monospace;overflow-wrap:anywhere;white-space:normal}
"""


def _css():
    light = "".join(f".s{i + 1}{{background:{x};color:{'#191919' if i < 4 else '#fff'}}}" for i, x in enumerate(_RAMP))
    dark = "".join(f".s{i + 1}{{background:{x};color:{'#fff' if i < 3 else '#191919'}}}" for i, x in enumerate(reversed(_RAMP)))
    return _CSS.replace("RAMP_LIGHT", light).replace("RAMP_DARK", dark)


def _step(v, top):
    return 1 + min(len(_RAMP) - 1, int(len(_RAMP) * v / (top * 1.0001))) if v and top else 0


def _cell(v, top, text, tip):
    step = _step(v, top)
    return f'<td class="c {f"s{step}" if step else "none"}" title="{html.escape(tip)}">{text}</td>'


def _html_grid(r):
    e, g = html.escape, r["grid"]
    zoom = g["unit"] == "part" or len(g["columns"]) > MAX_NUMBERED_COLUMNS
    if not g["rows"]:
        return '<section class="card"><h2>Output tokens</h2><p>No tokens logged.</p></section>'
    cols, out = g["columns"], []
    out.append(f'<section class="card"><h2>Output tokens by {"time of day" if r["day"] else g["unit"]}</h2>'
               f'<table class="grid{" zoom" if zoom else ""}"><thead>')
    if not zoom and g["unit"] == "day" and any(x["phase"] for x in cols):
        out.append("<tr><th>Phase</th>" + "".join(f'<th class="d">{e(x["phase"] or "")}</th>' for x in cols)
                   + "<th></th><th></th></tr>")
    if zoom:
        step = max(1, len(cols) // 8)
        heads = "".join(f'<th colspan="{min(step, len(cols) - i)}">{cols[i]["label"]}</th>' for i in range(0, len(cols), step))
    else:
        heads = "".join(f'<th class="d">{e(x["label"]).replace(" ", "<br>")}</th>' for x in cols)
    out.append(f"<tr><th>Project</th>{heads}<th>Output</th><th>Cost</th></tr></thead><tbody>")
    top = max(v for row in g["rows"] for v in row["cells"])
    for row in g["rows"]:
        name = f"other ({plural(row['projects'], 'project')})" if "projects" in row else row["project"]
        cells = "".join(_cell(v, top, "" if zoom else (burn.fmt_tokens(v) if v else "·"),
                              f"{name}, {x['label']}: {burn.fmt_tokens(v)} output tokens") for v, x in zip(row["cells"], cols))
        out.append(f"<tr><td>{e(name)}</td>{cells}<td>{burn.fmt_tokens(row['output_tokens'])}</td>"
                   f"<td>{e(usd(row['cost_usd'], row['unpriced_tokens']))}</td></tr>")
    t = g["total"]
    cells = "".join(f'<td class="c">{"" if zoom else burn.fmt_tokens(v) if v else "·"}</td>' for v in t["cells"])
    out.append(f'<tr class="sum"><td>Total</td>{cells}<td>{burn.fmt_tokens(t["output_tokens"])}</td>'
               f'<td>{e(usd(t["cost_usd"], t["unpriced_tokens"]))}</td></tr></tbody></table>')
    if r["phases"]:
        out.append('<p class="soft" style="margin-top:12px">' + " · ".join(
            f"{e(n)}: {burn.fmt_tokens(u['output_tokens'])} output, {e(usd(u['cost_usd'], u['unpriced_tokens']))}"
            for n, u in r["phases"].items()) + "</p>")
    return "".join(out) + "</section>"


def render_html(r):
    e, sh = html.escape, r["shipped"]
    k = r["counted"]
    tile = lambda label, big, *small: (f'<div class="card"><p class="soft">{e(label)}</p><p class="big">{e(big)}</p>'
                                       + "".join(f'<p class="soft">{e(x)}</p>' for x in small if x) + "</div>")
    title = date_words(r["day"]) if r["day"] else r["style_name"]
    out = [f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
           f"<title>{e(title)} recap</title><style>{_css()}</style></head><body><main><header><h1>{e(title)}</h1>"]
    if not r["day"]:
        out.append(f"<p>{e(period_words(r))}</p>")
        if r["sprint"]:
            out.append(f"<p>{e(sprint_words(r['sprint']))}</p>")
    out.append(f'<p class="soft">{e(r["summary"])} Times in {e(r["time_zone"])}.</p></header>')
    if not r["day"]:
        u, tiles = r["usage"], []
        tiles.append(tile("Output tokens", burn.fmt_tokens(u["output_tokens"]), usd(u["cost_usd"], u["unpriced_tokens"])))
        if "shipped" in r["sections"]:
            tiles.append(tile("Shipped changes", shipped_count(sh), "not all can be counted" if sh["is_lower_bound"] else ""))
            tiles.append(tile("Per shipped change", per_change(k, "output_tokens_per_change"),
                              *((f"output tokens, {per_change(k, 'cost_per_change_usd')}", basis_words(k)) if k["changes"] else ())))
        if "rework" in r["sections"]:
            tiles.append(tile("Fix or revert titles", "none shipped" if k["changes"] == 0 else fmt(k["rework_share"], "share"),
                              *((f"{k['rework']} of {k['changes']} changes", basis_words(k)) if k["changes"] else ())))
        out.append(f'<div class="tiles">{"".join(tiles)}</div>')
    if r["grid"]:
        out.append(_html_grid(r))
    lists, side = [], []
    for section in r["sections"]:
        if section == "shipped" and sh["by_project"]:
            rows = "".join(f"<tr><td>{e(n)}</td><td>{v['count']}</td><td>{v['rework']}</td></tr>" for n, v in
                           sorted(sh["by_project"].items(), key=lambda kv: -kv[1]["count"])[:MAX_ROWS])
            lists.append('<section class="card"><h2>What shipped</h2><table><thead><tr><th>Project</th><th>Changes</th>'
                         f"<th>Fix or revert</th></tr></thead><tbody>{rows}</tbody></table></section>")
        elif section == "waiting":
            rows = "".join(f"<tr><td>{label}</td><td>{w['count']}</td><td>{span(w['median_s']) if w['count'] else ''}</td>"
                           f"<td>{span(w['total_s']) if w['count'] else ''}</td></tr>" for label, w in waiting_rows(r["waiting"]))
            body = ("<table><thead><tr><th></th><th>Replies</th><th>Median</th><th>Total</th></tr></thead>"
                    f'<tbody>{rows}</tbody></table><p class="soft" style="margin-top:12px">From a chat finishing its turn to '
                    "the next message you typed there. Overnight waits cross midnight. Totals add up chats that waited "
                    "at the same time.</p>") if rows else "<p>unknown</p>"
            side.insert(0, f'<section class="card"><h2>Waiting on you</h2>{body}</section>')
        elif section == "wip":
            w, body = r["wip"], ""
            n, limit = len(w["open"]), w["limits"]["doing_total"]
            if w["known"]:
                full = max(n, limit) * 1.1
                body = (f'<div class="track{" over" if n > limit else ""}"><i style="width:{100 * n / full:.1f}%"></i>'
                        f'<b style="left:{100 * limit / full:.1f}%"></b></div>')
            shown = "".join(f"<tr><td>{e(b['project'])}</td><td><code>{e(b['branch'])}</code></td></tr>" for b in w["open"][:MAX_ROWS])
            more = f'<p class="soft" style="margin-top:8px">and {n - MAX_ROWS} more</p>' if n > MAX_ROWS else ""
            lists.append(f'<section class="card"><h2>Open work</h2><p>{e(wip_words(w))}</p>{body}<table><tbody>{shown}</tbody>'
                         f"</table>{more}</section>")
        elif section == "trend":
            t = r["trend"]
            rows = ""
            for i, x in enumerate(t["rows"]):
                if x["same_repos"] and not t["rows"][i - 1]["same_repos"]:
                    rows += f'<tr><th class="group" colspan="4">{e(same_repos_words(t["same_repos"]))}</th></tr>'
                rows += (f"<tr><td>{e(x['label'])}</td><td>{e(value_words(x))}</td>"
                         f"<td>{e(trend_words(x))}</td><td>{e(change_words(x))}</td></tr>")
            side.append(f'<section class="card"><h2>Against earlier periods</h2><table><thead><tr><th></th><th>This period</th>'
                         f"<th>Median of {t['earlier_periods']}</th><th>Change</th></tr></thead><tbody>{rows}</tbody></table></section>")
    if lists:
        out.append(f'<div class="pair">{"".join(lists)}</div>')
    if side:
        out.append(f'<div class="pair{" narrow-first" if "waiting" in r["sections"] else ""}">{"".join(side)}</div>')
    n = notes(r)
    if n:
        out.append('<section class="card"><h2>Not in these figures</h2><ul>' + "".join(f"<li>{e(x)}</li>" for x in n) + "</ul></section>")
    return "".join(out) + "</main></body></html>\n"


# ── Entry point ───────────────────────────────────────────────────────────────

def recap_config(path):
    """The "recap" object of the config file. A file that can't be read is an error here."""
    given = path is not None
    path = Path(path) if given else burn.default_config_path()
    if not path.exists():
        if given:
            raise SettingsError(f"--config: no such file: {path}")
        return {}
    try:
        cfg = json.loads(path.read_text())
    except (ValueError, OSError) as e:
        raise SettingsError(f"config {path}: {e}")
    if not isinstance(cfg, dict):
        raise SettingsError(f"config {path}: must hold one JSON object")
    return cfg.get("recap", {})


def make_report(settings, projects_dir, project=None, day=None):
    zone, now = Zone(settings["_tz"]), burn._now().timestamp()
    if settings["_period"][0] == "shipped":
        floor = now - SHIPPED_LOOKBACK_DAYS * 86400
    else:
        floor = calendar_periods(settings, zone, now)[-1][0]
    if day:
        floor = min(floor, zone.start(parse_date("--day", day)))
    logs = scan.scan_logs(projects_dir, floor)
    where, repos = scan.scan_git(logs["places"], floor)
    return build(settings, Data(logs, where, repos, project), zone, now, floor, day)


def run(args, projects_dir):
    try:
        settings = resolve_settings(recap_config(args.config), args.style)
        report = make_report(settings, projects_dir, args.project, args.day)
    except SettingsError as e:
        print(f"burn: {e}", file=sys.stderr)
        return 2
    if args.redact:
        apply_redaction(report)
    if args.html:
        Path(args.html).write_text(render_html(report), encoding="utf-8")
        print(f"wrote {args.html}", file=sys.stderr)
    if args.json:
        print(json.dumps(report, indent=2))
    elif not args.html:
        print(render_text(report))
    return 0
