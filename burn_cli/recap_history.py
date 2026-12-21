"""History for `burn --recap`: one small file per finished day.

Claude Code deletes a chat's log 30 days after its last activity (its
`cleanupPeriodDays` setting). Before that happens, the recap saves each day's
totals, so later pages can still compare with those days. A file holds counts
and totals only: no prompts, no message text, no file contents, no titles.
"""

import hashlib
import json
import os
import re
import statistics
from datetime import timedelta
from pathlib import Path

SCHEMA = 1
DEFAULT_CLEANUP_DAYS = 30


def data_dir():
    base = os.getenv("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "burn" / "history"


def cleanup_days():
    """How long Claude Code keeps logs, from its own settings."""
    try:
        v = json.loads((Path.home() / ".claude" / "settings.json").read_text()).get("cleanupPeriodDays")
    except (OSError, ValueError, AttributeError):
        v = None
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else DEFAULT_CLEANUP_DAYS


def zone_key(zone):
    """A folder name for the zone: day boundaries differ between zones."""
    name = getattr(zone.tz, "key", None) or (zone.tz and zone.tz.tzname(None))
    if not name:
        link = os.path.realpath("/etc/localtime")
        name = link.split("zoneinfo/", 1)[1] if "zoneinfo/" in link else os.getenv("TZ") or "local"
    return re.sub(r"[^A-Za-z0-9+_-]+", "_", name)


def repo_key(root):
    """Names a repository in a day file without writing its path there."""
    return hashlib.sha256(str(root).encode()).hexdigest()[:12]


def inside_git(path):
    for d in (Path(path), *Path(path).parents):
        if (d / ".git").exists():
            return d
    return None


def _usage_row():
    return {"output_tokens": 0, "total_tokens": 0, "cost_usd": 0.0, "unpriced_tokens": 0,
            "waits_same_day": [], "waits_overnight": []}


def day_record(data, zone, day, between, rework_re):
    """Totals for one finished day, from logs and local git. `data` is unfiltered."""
    start, end = zone.start(day), zone.start(day + timedelta(days=1))
    rows = {}

    def row(place):
        d = data.where.get(place)
        key = (data.project[place], repo_key(data.repos[d]["root"]) if d else None)
        return rows.setdefault(key, _usage_row())

    for ts, out, total, cost, place in between(data.messages, start, end):
        r = row(place)
        r["output_tokens"] += out
        r["total_tokens"] += total
        if cost is None:
            r["unpriced_tokens"] += total
        else:
            r["cost_usd"] += cost
    for done, typed, place in between(data.waits, start, end, when=lambda w: w[1]):
        same = zone.day(done) == zone.day(typed)
        row(place)["waits_same_day" if same else "waits_overnight"].append(int(round(typed - done)))
    repos = {}
    for d in data.used:
        r = data.repos[d]
        changes = between(r["changes"], start, end)
        counts = {"project": data.repo_project[d], "countable": r["countable"], "changes": len(changes),
                  "rework": sum(bool(rework_re.match(title)) for _, title, _ in changes),
                  "unmarked": len(between(r["unmarked"], start, end, when=lambda t: t)),
                  "unmarked_by_others": len(between(r["unmarked_by_others"], start, end, when=lambda t: t)),
                  "history_cut": (r["history_from"] or 0) > start}
        key = repo_key(r["root"])
        if counts["changes"] or counts["unmarked"] or counts["unmarked_by_others"] or counts["history_cut"] \
                or any(k[1] == key for k in rows):
            repos[key] = counts
    return {
        "schema": SCHEMA, "day": day.isoformat(), "zone": zone_key(zone),
        "unsure_messages": len(between(data.logs["unsure"], start, end, when=lambda t: t)),
        "rows": [dict(project=p, repo=root, **dict(v, cost_usd=round(v["cost_usd"], 6))) for (p, root), v in sorted(
            rows.items(), key=lambda kv: (kv[0][0], kv[0][1] or ""))],
        "repos": repos,
    }


class Store:
    """Day files under one folder, one subfolder per time zone."""

    def __init__(self, zone, root=None):
        self.dir = (Path(root) if root else data_dir()) / zone_key(zone)
        self.refused = inside_git(self.dir.parent)

    def path(self, day):
        return self.path_for(day.isoformat())

    def write(self, record):
        """Write a day unless the same totals are already there. Returns the path or None."""
        if self.refused:
            return None
        path = self.path_for(record["day"])
        text = json.dumps(record, separators=(",", ":"), sort_keys=True)
        try:
            if path.exists() and path.read_text() == text:
                return None
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(text)
            os.replace(tmp, path)
        except OSError:
            return None
        return path

    def path_for(self, iso_day):
        return self.dir / f"{iso_day}.json"

    def read(self, day):
        try:
            rec = json.loads(self.path(day).read_text())
        except (OSError, ValueError):
            return None
        return rec if isinstance(rec, dict) and rec.get("schema") == SCHEMA else None


def figures(records, basis, project, countable_root):
    """The trend's figures for a period rebuilt from day records.

    basis: repository roots the per-change figures use. countable_root(root)
    says whether a repository's changes could be counted over the whole scan.
    """
    want = (project or "").lower()
    rows = [r for rec in records for r in rec["rows"] if want in r["project"].lower()]
    repos = [(root, x) for rec in records for root, x in rec["repos"].items() if want in x["project"].lower()]
    usage = {k: sum(r[k] for r in rows) for k in ("output_tokens", "total_tokens", "cost_usd", "unpriced_tokens")}
    same, night = [w for r in rows for w in r["waits_same_day"]], [w for r in rows for w in r["waits_overnight"]]

    def summary(xs):
        return {"count": len(xs), "total_s": sum(xs), "median_s": statistics.median(xs) if xs else None}

    changes = sum(x["changes"] for _, x in repos)
    unmarked = sum(x["unmarked"] for _, x in repos)
    short = any(x["history_cut"] for _, x in repos)
    count = None if not repos or (not changes and (unmarked or short or any(x["unmarked_by_others"] for _, x in repos))) \
        else changes
    in_basis = [x for root, x in repos if root in basis]
    n = sum(x["changes"] for x in in_basis)
    rework = sum(x["rework"] for x in in_basis)
    b_rows = [r for r in rows if r["repo"] in basis]
    out, cost, unpriced = (sum(r[k] for r in b_rows) for k in ("output_tokens", "cost_usd", "unpriced_tokens"))
    return {
        "usage": usage, "days": len(records),
        "waiting": {"known": bool(same or night), "unsure_messages": sum(r["unsure_messages"] for r in records),
                    "same_day": summary(same) if same or night else None,
                    "overnight": summary(night) if same or night else None},
        "shipped": {"count": count, "is_lower_bound": bool(unmarked or short)},
        "same_repos": {"changes": (0 if count == 0 else n if basis else None),
                       "is_lower_bound": any(x["unmarked"] for x in in_basis), "output_tokens": out,
                       "rework": rework if n else None, "rework_share": rework / n if n else None,
                       "output_tokens_per_change": out / n if n else None,
                       "cost_per_change_usd": cost / n if n and (cost or not unpriced) else None,
                       "unpriced_tokens": unpriced},
    }


def countable(records, root, horizon):
    """Can every change of `root` in these days be counted?"""
    xs = [rec["repos"][root] for rec in records if root in rec["repos"]]
    return horizon(root) and not any(x["history_cut"] for x in xs) and \
        sum(x["changes"] for x in xs) >= sum(x["unmarked"] for x in xs)
