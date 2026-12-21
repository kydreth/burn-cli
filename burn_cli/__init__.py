"""burn — terminal dashboard for Claude Code token usage and cost.

Reads the session logs Claude Code writes under ~/.claude/projects and
renders cost per project, session, model and day. No network, no API keys.
"""

__version__ = "0.1.0"

import hashlib
import json
import os
import re
import sys
import time
import argparse
from datetime import datetime, timezone, timedelta
from pathlib import Path
from collections import defaultdict

# ── Pricing ($/million tokens) ────────────────────────────────────────────────
_PRICING_FILE = Path(__file__).resolve().parent / "pricing.json"

# Pseudo-model Claude Code logs for locally generated turns (no API call).
_ZERO_COST_MODELS = {"<synthetic>"}

# Per-turn (timestamp, cost) pairs are kept this far back for burn-rate maths.
RECENT_TURNS_SECONDS = 25 * 3600


def _now():
    """Current UTC time. The one clock read in the tool, so tests can pin it."""
    return datetime.now(tz=timezone.utc)

def _load_pricing_file():
    """Return (models, meta): rate entries and the "_"-prefixed metadata keys."""
    if not _PRICING_FILE.exists():
        print(
            f"warning: {_PRICING_FILE} not found — every model will be reported as unpriced.\n"
            f"  Run ./update-pricing to fetch current rates.",
            file=sys.stderr,
        )
        return {}, {}
    try:
        raw = json.loads(_PRICING_FILE.read_text())
    except (json.JSONDecodeError, OSError) as e:
        print(f"warning: could not load {_PRICING_FILE}: {e}", file=sys.stderr)
        return {}, {}
    models = {k: v for k, v in raw.items() if not k.startswith("_")}
    meta = {k: v for k, v in raw.items() if k.startswith("_")}
    return models, meta

PRICING, PRICING_META = _load_pricing_file()

def lookup_in(table, model):
    """Exact match → strip 8-digit date suffix → None (unpriced).

    There is deliberately no fallback rate: a wrong dollar figure is worse
    than an explicit "unpriced" bucket.
    """
    if model in table:
        return table[model]
    # Strip trailing date: claude-haiku-4-5-20251001 → claude-haiku-4-5
    base = re.sub(r"-\d{8}$", "", model)
    if base in table:
        return table[base]
    return None

def _lookup_pricing(model):
    return lookup_in(PRICING, model)


_warned = set()
_warned_models = _warned  # kept for tests and callers that clear it

def _warn_unpriced(model, reason=None):
    """Warn once per process for each (model, reason) that leaves tokens unpriced."""
    key = (model, reason)
    if key in _warned:
        return
    _warned.add(key)
    if reason is None:
        msg = f"warning: no pricing for model {model!r} — its tokens are counted but shown as unpriced."
    else:
        msg = f"warning: {model!r} turns are unpriced: {reason}."
    print(f"{msg}\n  Run ./update-pricing or add an entry to {_PRICING_FILE.name}.", file=sys.stderr)


_CTRL_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]|\x1b[^[]|[\x00-\x1f\x7f]")

def _sanitize(s):
    """Strip ANSI escape sequences and control characters from untrusted strings."""
    return _CTRL_RE.sub("", s) if s else s

# ── Redaction ─────────────────────────────────────────────────────────────────
REDACT = False  # set by --redact: replace prompt text and branch names with hashes

def redact(text):
    """Stable 8-hex-digit stand-in for a private string (same input → same hash)."""
    if not text:
        return text
    return "#" + hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:8]

def display_branch(s):
    b = s.get("git_branch")
    return redact(b) if (REDACT and b) else b

def display_task(s):
    t = s.get("first_task")
    return redact(t) if (REDACT and t) else t

def display_task_id(s):
    t = s.get("task_id")
    return redact(t) if (REDACT and t) else t

# ── ANSI colours ──────────────────────────────────────────────────────────────
RESET  = "\033[0m"
BOLD   = "\033[1m"
RED    = "\033[38;5;196m"
ORANGE = "\033[38;5;208m"
YELLOW = "\033[38;5;220m"
GREEN  = "\033[38;5;82m"
CYAN   = "\033[38;5;51m"
BLUE   = "\033[38;5;75m"
PURPLE = "\033[38;5;141m"
WHITE  = "\033[38;5;255m"
GRAY   = "\033[38;5;245m"

NO_COLOR = not sys.stdout.isatty() or os.getenv("NO_COLOR")

def c(color, text):
    return text if NO_COLOR else f"{color}{text}{RESET}"

def bar(value, max_value, width=20):
    if max_value == 0:
        filled = 0
    else:
        filled = round(value / max_value * width)
    return "█" * filled + "░" * (width - filled)

# ── Data model ────────────────────────────────────────────────────────────────
def cache_write_split(usage):
    """Return (5m_tokens, 1h_tokens) for a message's cache writes.

    Newer logs carry usage.cache_creation = {ephemeral_5m_input_tokens,
    ephemeral_1h_input_tokens}; older ones only have the total, which is
    assumed to be 5-minute writes.
    """
    total = usage.get("cache_creation_input_tokens", 0) or 0
    breakdown = usage.get("cache_creation") or {}
    one_hour = breakdown.get("ephemeral_1h_input_tokens", 0) or 0
    one_hour = min(one_hour, total)
    return total - one_hour, one_hour

RATE_FIELDS = ("input", "output", "cache_write", "cache_write_1h", "cache_read")

def prompt_tokens(usage):
    """Prompt length as billing counts it: fresh input plus cache reads and writes."""
    return (usage.get("input_tokens", 0) + usage.get("cache_read_input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0))

def resolve_rates(model, usage):
    """Rates ($/MTok) and multiplier that apply to one message.

    Returns (rates, multiplier, None) or (None, None, reason) when the message
    cannot be priced. Handles the long-prompt tier (Claude Haiku 5.5 above
    100K prompt tokens), fast mode and US-only inference. Never borrows
    another model's rate.
    """
    p = _lookup_pricing(model)
    if p is None:
        return None, None, None
    rates = {f: p.get(f) for f in RATE_FIELDS}
    tier = p.get("long_prompt")
    if tier and prompt_tokens(usage) > tier["above_tokens"]:
        rates = {f: tier.get(f) for f in RATE_FIELDS}
    mult = 1.0
    if usage.get("speed") == "fast":
        fm = p.get("fast_multiplier")
        if fm is None:
            return None, None, "fast mode used but pricing.json has no fast_multiplier for it"
        mult *= fm
    if usage.get("inference_geo") == "us":
        gm = (PRICING_META.get("_modifiers") or {}).get("inference_geo_us")
        if gm is None:
            return None, None, "US-only inference used but pricing.json has no _modifiers.inference_geo_us"
        mult *= gm
    return rates, mult, None

def price_message(model, usage):
    """(cost, uncached_cost) of one message in USD, or (None, None) if unpriced.

    uncached_cost is what the same message would have cost with no prompt
    cache: every context token billed as fresh input.
    """
    if model in _ZERO_COST_MODELS:
        return 0.0, 0.0
    rates, mult, reason = resolve_rates(model, usage)
    if rates is None:
        _warn_unpriced(model, reason)
        return None, None
    write_5m, write_1h = cache_write_split(usage)
    tokens = {
        "input": usage.get("input_tokens", 0) or 0,
        "output": usage.get("output_tokens", 0) or 0,
        "cache_write": write_5m,
        "cache_write_1h": write_1h,
        "cache_read": usage.get("cache_read_input_tokens", 0) or 0,
    }
    cost = 0.0
    for field, n in tokens.items():
        if not n:
            continue
        rate = rates.get(field)
        if rate is None:
            # A missing rate is never guessed (no 0, no multiple of another field).
            _warn_unpriced(model, f"pricing.json entry has no {field!r} rate")
            return None, None
        cost += n / 1_000_000 * rate
    if rates.get("input") is None or rates.get("output") is None:
        _warn_unpriced(model, "pricing.json entry lacks input/output rates")
        return None, None
    ctx = tokens["input"] + tokens["cache_write"] + tokens["cache_write_1h"] + tokens["cache_read"]
    uncached = ctx / 1_000_000 * rates["input"] + tokens["output"] / 1_000_000 * rates["output"]
    return cost * mult, uncached * mult

def calc_cost(model, usage):
    """Return the USD cost of one message, or None if the model is unpriced."""
    return price_message(model, usage)[0]

def usage_total(usage):
    return (usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0)
            + usage.get("cache_read_input_tokens", 0))

def calc_uncached_cost(model, usage):
    """What the message would have cost with no prompt cache. None if unpriced."""
    return price_message(model, usage)[1]

BUCKET_KEYS = ("input", "output", "cache_create", "cache_create_1h", "cache_read",
               "cost", "uncached_cost", "unpriced", "messages")

def new_bucket():
    return {k: 0 for k in BUCKET_KEYS}

def bucket_add_usage(b, usage, msg_cost, uncached_cost):
    """Accumulate one (deduplicated) message into a bucket."""
    b["input"]        += usage.get("input_tokens", 0)
    b["output"]       += usage.get("output_tokens", 0)
    b["cache_create"] += usage.get("cache_creation_input_tokens", 0)
    b["cache_create_1h"] += cache_write_split(usage)[1]
    b["cache_read"]   += usage.get("cache_read_input_tokens", 0)
    b["messages"]     += 1
    if msg_cost is None:
        b["unpriced"] += usage_total(usage)
    else:
        b["cost"] += msg_cost
        b["uncached_cost"] += uncached_cost or 0.0

def bucket_merge(dst, src):
    for k in BUCKET_KEYS:
        dst[k] += src[k]
    return dst

def bucket_tokens(b):
    return b["input"] + b["output"] + b["cache_create"] + b["cache_read"]

# ── Config ────────────────────────────────────────────────────────────────────
def default_config_path():
    base = os.getenv("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "burn" / "config.json"

def load_config(path=None):
    """Optional user config. Currently:

      {"project_map": [{"pattern": "<regex>", "replace": "<repl>"}, ...]}

    Each rule is applied to the derived project name with re.sub; the first
    rule that changes the name wins. Missing file → empty config.
    """
    path = Path(path) if path else default_config_path()
    if not path.exists():
        return {}
    try:
        cfg = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as e:
        print(f"warning: could not read config {path}: {e}", file=sys.stderr)
        return {}
    rules = []
    for rule in cfg.get("project_map", []) or []:
        try:
            rules.append((re.compile(rule["pattern"]), rule.get("replace", "")))
        except (re.error, KeyError, TypeError) as e:
            print(f"warning: ignoring bad project_map rule {rule!r}: {e}", file=sys.stderr)
    cfg["_project_rules"] = rules
    cfg["_task_re"] = None
    if cfg.get("task_id_pattern"):
        try:
            cfg["_task_re"] = re.compile(cfg["task_id_pattern"])
        except re.error as e:
            print(f"warning: ignoring bad task_id_pattern: {e}", file=sys.stderr)
    return cfg

CONFIG = {}

# Task id in a branch name: <type>/<word>-<segment with a digit>[-slug]
# e.g. feat/ABC-123-login → ABC-123, fix/gitops-szr45-retry → gitops-szr45.
# Override with "task_id_pattern" in the config (first capture group = id).
DEFAULT_TASK_ID_RE = re.compile(
    r"^(?:feat|feature|fix|bug|docs|chore|refactor|perf|test)/"
    r"([A-Za-z]+-[A-Za-z0-9]*\d[A-Za-z0-9]*)(?:[-/]|$)"
)

def task_id_from_branch(branch):
    if not branch:
        return None
    pattern = CONFIG.get("_task_re") or DEFAULT_TASK_ID_RE
    m = pattern.search(branch)
    if not m:
        return None
    return m.group(1) if m.groups() else m.group(0)

# Sibling-directory worktree convention: <repo>-<task-id>-wt or <repo>-wt
_WT_SUFFIX_RE = re.compile(r"^(.+?)(?:-[A-Za-z0-9]+)?-wt$")

def _strip_worktree_suffix(name):
    m = _WT_SUFFIX_RE.match(name)
    return m.group(1) if m else name

def _apply_project_map(name):
    for pattern, repl in CONFIG.get("_project_rules", ()):
        new = pattern.sub(repl, name)
        if new != name:
            return new
    return name

def project_name(cwd, slug):
    """Derive a readable project name from cwd path or slug."""
    name = _raw_project_name(cwd, slug)
    head, sep, tail = name.rpartition("/")
    name = head + sep + _strip_worktree_suffix(tail)
    return _apply_project_map(name)

def _raw_project_name(cwd, slug):
    if cwd:
        parts = cwd.rstrip("/").split("/")
        # Worktree: strip 'worktrees/NAME' suffix (and Claude Code's '.claude' parent)
        if "worktrees" in parts:
            wt_idx = parts.index("worktrees")
            proj_parts = parts[:wt_idx]
            # Claude Code stores worktrees under .claude/worktrees — drop the .claude component
            if proj_parts and proj_parts[-1] == ".claude":
                proj_parts = proj_parts[:-1]
            if len(proj_parts) >= 2:
                return "/".join(proj_parts[-2:])
            elif proj_parts:
                return proj_parts[-1]
        # Normal: last 2 path components (e.g. git/my-workspace)
        if len(parts) >= 2:
            return "/".join(parts[-2:])
        return parts[-1] if parts else slug
    # Fallback: slug is like -Users-foo-git-my-project — not reliable for hyphenated names
    # so just take last segment after common anchors
    parts = [p for p in slug.split("-") if p]
    for anchor in ("git", "projects", "src", "code", "dev"):
        try:
            idx = parts.index(anchor)
            return "-".join(parts[idx+1:]) if idx + 1 < len(parts) else slug
        except ValueError:
            continue
    return "-".join(parts[-3:]) if len(parts) >= 3 else slug

def parse_sessions(projects_dir, since=None, cache=None, split_subagents=False):
    """
    Returns list of session dicts (see _parse_jsonl for the keys).

    Subagent transcripts live at <project>/<session-id>/subagents/agent-*.jsonl.
    By default their usage is rolled into the parent session; with
    split_subagents=True they are returned as their own entries (id
    "<parent>/<agent>", parent_id set, project inherited from the parent).

    An API message that appears in more than one file (Claude Code copies the
    history into the new file when a session is resumed or forked) is counted
    once, in the earliest session that holds it.

    cache: optional dict mapping (path_str, mtime_float) -> session dict.
    Pass the same dict across calls in watch mode to avoid re-parsing unchanged files.
    """
    def load(path, slug):
        if cache is None:
            return _parse_jsonl(path, slug, since)
        key = (str(path), path.stat().st_mtime)
        if key not in cache:
            cache[key] = _parse_jsonl(path, slug, since)
        return cache[key]

    loaded = []  # (session, agent_path or None)
    for proj_dir in sorted(projects_dir.iterdir()):
        if not proj_dir.is_dir():
            continue
        for jsonl_path in sorted(proj_dir.glob("*.jsonl")):
            session = load(jsonl_path, proj_dir.name)
            if session:
                loaded.append((session, None))
        for agent_path in sorted(proj_dir.glob("*/subagents/*.jsonl")):
            child = load(agent_path, proj_dir.name)
            if child:
                loaded.append((child, agent_path))

    deduped = dedupe_across_files([sess for sess, _ in loaded])

    sessions = []
    by_id = {}
    for (_, agent_path), session in zip(loaded, deduped):
        if session is None or agent_path is not None:
            continue
        # copy so subagent merges never mutate the cached object
        session = dict(session, subagents=0, subagent_cost=0.0)
        by_id[(session["project_slug"], session["id"])] = session
        sessions.append(session)
    for (_, agent_path), child in zip(loaded, deduped):
        if child is None or agent_path is None:
            continue
        parent_id = agent_path.parent.parent.name
        parent = by_id.get((child["project_slug"], parent_id))
        if split_subagents or parent is None:
            child = dict(child, id=f"{parent_id}/{agent_path.stem}", parent_id=parent_id,
                         sidechain=True, subagents=0, subagent_cost=0.0)
            if parent is not None:
                child["project"] = parent["project"]
            sessions.append(child)
        else:
            merge_subagent(parent, child)
    return sessions

def dedupe_across_files(sessions):
    """Count each API message once across all files.

    Returns a list parallel to `sessions`: the session unchanged, a rebuilt
    copy without the messages an earlier session already holds, or None if
    nothing of its own is left. The earliest session owns a shared message:
    by first timestamp, then by file mtime (a copy made on resume starts with
    the same line and timestamp, but the original stopped growing first),
    then by path so the result never depends on directory order.
    """
    order = sorted(range(len(sessions)),
                   key=lambda i: (sessions[i]["start_ts"] or sessions[i]["mtime"],
                                  sessions[i]["mtime"], sessions[i]["path"]))
    owned = set()
    out = [None] * len(sessions)
    for i in order:
        s = sessions[i]
        keys = s["msg_keys"]
        dup = keys & owned
        if not dup:
            out[i] = s
        elif len(dup) < len(keys):
            kept = [m for m in s["msgs"] if m["key"] not in dup]
            out[i] = _finalize(s, kept)
        owned |= keys
    return out

def _recompute_totals(s):
    """Refresh session totals, days and models from s["day_models"]."""
    total, days, models = new_bucket(), defaultdict(new_bucket), defaultdict(new_bucket)
    for (day, model), b in s["day_models"].items():
        bucket_merge(total, b)
        bucket_merge(days[day], b)
        bucket_merge(models[model], b)
    s.update({
        "days": dict(days), "models": dict(models),
        "messages": total["messages"],
        "input_tokens": total["input"], "output_tokens": total["output"],
        "cache_creation_tokens": total["cache_create"],
        "cache_creation_1h_tokens": total["cache_create_1h"],
        "cache_read_tokens": total["cache_read"],
        "cost": total["cost"], "uncached_cost": total["uncached_cost"],
        "unpriced_tokens": total["unpriced"],
        "unpriced_models": sorted(m for m, b in models.items() if b["unpriced"]),
    })
    return s

def merge_subagent(parent, child):
    """Fold a subagent transcript into its parent session (in place)."""
    merged = {k: dict(b) for k, b in parent["day_models"].items()}
    for k, b in child["day_models"].items():
        bucket_merge(merged.setdefault(k, new_bucket()), b)
    parent["day_models"] = merged
    parent["turns"] = parent["turns"] + child["turns"]
    parent["subagents"] += 1
    parent["subagent_cost"] += child["cost"]
    if child["mtime"] > parent["mtime"]:
        parent["mtime"] = child["mtime"]
    if child["last_ts"] > parent["last_ts"]:
        parent["last_ts"] = child["last_ts"]
    if child["start_ts"] and (parent["start_ts"] is None or child["start_ts"] < parent["start_ts"]):
        parent["start_ts"] = child["start_ts"]
    return _recompute_totals(parent)

_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens",
                 "cache_read_input_tokens")
_CACHE_CREATION_FIELDS = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")

def merge_usage(a, b):
    """Combine two copies of one message's usage, field by field (max).

    Claude Code writes a line per content block while the reply streams, so
    an early line can carry a partial output_tokens count and a later line
    the final one. Taking the max per field keeps the final figures.
    """
    out = dict(a)
    out.update({k: v for k, v in b.items() if k not in _TOKEN_FIELDS and k != "cache_creation"})
    for k in _TOKEN_FIELDS:
        out[k] = max(a.get(k, 0) or 0, b.get(k, 0) or 0)
    ca, cb_ = a.get("cache_creation") or {}, b.get("cache_creation") or {}
    if ca or cb_:
        cc = dict(ca)
        for k in _CACHE_CREATION_FIELDS:
            cc[k] = max(ca.get(k, 0) or 0, cb_.get(k, 0) or 0)
        out["cache_creation"] = cc
    return out

def _parse_jsonl(path, proj_slug, since):
    session_id = path.stem
    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)

    # Quick reject: if the file hasn't been touched since `since`, skip reading it.
    # mtime is always >= the last appended line's timestamp, so this is safe.
    if since and mtime < since:
        return None

    start_ts = last_ts = None
    sidechain = False
    git_branch = cwd = first_task = None
    # Claude Code writes one JSONL line per content block (text, tool_use, ...)
    # of an assistant message and repeats message.id, requestId and usage on
    # every one of them. Count each API message exactly once.
    msgs = {}  # key -> {"key", "model", "usage", "ts"}

    try:
        with open(path, "r", errors="replace") as f:
            for lineno, raw in enumerate(f):
                raw = raw.strip()
                if not raw:
                    continue
                # Cheap pre-filter: only user/assistant records carry anything we
                # use. Attachments, hook summaries, snapshots etc. are skipped
                # before the (expensive) JSON parse. Once the first prompt is
                # known, user records (often huge tool results) are skipped too;
                # assistant records carry the same timestamp/cwd/branch fields.
                is_assistant = '"assistant"' in raw
                is_user = (not is_assistant) and '"user"' in raw
                if not (is_assistant or is_user):
                    continue
                if is_user and first_task is not None:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                ts = None
                ts_str = obj.get("timestamp")
                if ts_str:
                    try:
                        ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                        if start_ts is None:
                            start_ts = ts
                        last_ts = ts
                    except ValueError:
                        pass
                if obj.get("isSidechain"):
                    sidechain = True

                if obj.get("gitBranch"):
                    git_branch = _sanitize(obj["gitBranch"])
                if obj.get("cwd"):
                    cwd = _sanitize(obj["cwd"])

                if first_task is None and obj.get("type") == "user":
                    content = obj.get("message", {}).get("content", "")
                    if isinstance(content, str):
                        text = content.strip()
                        if text.startswith("<"):
                            text = ""
                    elif isinstance(content, list):
                        # Skip injected context blocks (ide_opened_file, system tags)
                        text = next(
                            (b.get("text", "").strip() for b in content
                             if isinstance(b, dict) and b.get("type") == "text"
                             and b.get("text", "").strip()
                             and not b["text"].lstrip().startswith("<")),
                            "",
                        )
                    else:
                        text = ""
                    # Skip if it looks like pasted shell output (user@host: prompt)
                    if text and re.match(r"\w+@\w+[^:]*:", text):
                        text = ""
                    if text:
                        first_task = _sanitize(" ".join(text.split()))  # collapse whitespace

                if obj.get("type") == "assistant":
                    msg = obj.get("message", {})
                    usage = msg.get("usage", {})
                    if not usage:
                        continue
                    msg_id = msg.get("id")
                    if msg_id is not None:
                        key = (msg_id, obj.get("requestId"))
                    else:
                        # No API message id (older logs): nothing to dedupe on,
                        # count every line (keyed by file and line, so unique).
                        key = ("line", str(path), lineno)
                    prev = msgs.get(key)
                    if prev is not None:
                        prev["usage"] = merge_usage(prev["usage"], usage)
                        continue
                    msgs[key] = {"key": key, "model": msg.get("model") or "",
                                 "usage": usage, "ts": ts or last_ts}
    except (OSError, PermissionError):
        return None

    if not msgs:
        return None  # no assistant turns — skip

    effective_ts = last_ts or mtime
    if since and effective_ts < since:
        return None

    meta = {
        "id":                   session_id,
        "path":                 str(path),
        "project":              project_name(cwd, proj_slug),
        "project_slug":         proj_slug,
        "git_branch":           git_branch,
        "task_id":              task_id_from_branch(git_branch),
        "first_task":           first_task,
        "cwd":                  cwd,
        "start_ts":             start_ts,
        "last_ts":              last_ts or mtime,
        "mtime":                mtime,
        "sidechain":            sidechain,
    }
    return _finalize(meta, list(msgs.values()))

def _finalize(meta, msgs):
    """Build a session dict from its metadata and its (deduplicated) messages."""
    if not msgs:
        return None
    mtime = meta["mtime"]
    day_models = defaultdict(new_bucket)  # ("YYYY-MM-DD", model) -> bucket, per turn
    turns = []                        # (epoch, cost, unpriced tokens) for recent turns
    turns_cutoff = _now().timestamp() - RECENT_TURNS_SECONDS
    model_turns = defaultdict(int)  # model -> turn count, to find dominant model
    for m in msgs:
        model, usage = m["model"], m["usage"]
        msg_cost, uncached = price_message(model, usage)
        day_ts = m["ts"] or mtime
        bucket_add_usage(day_models[(day_ts.strftime("%Y-%m-%d"), model)], usage, msg_cost, uncached)
        epoch = day_ts.timestamp()
        if epoch >= turns_cutoff:
            turns.append((epoch, msg_cost or 0.0, usage_total(usage) if msg_cost is None else 0))
        if model not in _ZERO_COST_MODELS:
            model_turns[model] += 1

    # Dominant model = whichever had the most turns (most representative for display)
    dominant_model = max(model_turns, key=model_turns.__getitem__) if model_turns else "unknown"
    s = dict(meta, model=dominant_model, msgs=msgs, msg_keys=frozenset(m["key"] for m in msgs),
             day_models=dict(day_models), turns=turns)
    return _recompute_totals(s)

def restrict_sessions(sessions, since):
    """Drop turns before `since` (day granularity) so every figure describes the
    requested window, even for long-lived sessions that started earlier."""
    if since is None:
        return sessions
    cutoff = since.strftime("%Y-%m-%d")
    out = []
    for s in sessions:
        if all(day >= cutoff for day, _ in s["day_models"]):
            out.append(s)
            continue
        kept = {k: b for k, b in s["day_models"].items() if k[0] >= cutoff}
        if not kept:
            continue
        r = dict(s, day_models=kept, turns=[t for t in s["turns"] if t[0] >= since.timestamp()])
        out.append(_recompute_totals(r))
    return out

# ── Display helpers ───────────────────────────────────────────────────────────
COST_W = 9  # width of a right-aligned cost column ("$1234.56")

def unpriced_mark(unpriced_tokens):
    """Suffix for a figure that is a lower bound: how many tokens it leaves out."""
    return f" + {fmt_tokens(unpriced_tokens)} unpriced" if unpriced_tokens else ""

def mark_width(unpriced_counts):
    """Column width that fits the widest unpriced suffix (0 when all are priced)."""
    return max((len(unpriced_mark(n)) for n in unpriced_counts), default=0)

def fmt_cost(d, unpriced=0, width=COST_W, mark_w=None):
    """Format a dollar figure, right-aligned to `width` (0 = no padding).

    `unpriced` is the number of tokens the figure leaves out because their
    model had no price. When non-zero the figure is a lower bound and says so:
    "$240.23 + 576K unpriced" ("—" if nothing at all was priced). `mark_w`
    pads the suffix so later table columns stay aligned.
    """
    if unpriced and d == 0:
        color, text = GRAY, "—"
    elif d < 0.01:
        color, text = GRAY, "<$0.01"
    elif d < 1.0:
        color, text = GREEN, f"${d:.3f}"
    elif d < 5.0:
        color, text = YELLOW, f"${d:.2f}"
    else:
        color, text = (ORANGE if d < 20 else RED), f"${d:.2f}"
    mark = unpriced_mark(unpriced)
    pad = " " * max(0, width - len(text))
    tail = " " * max(0, (mark_w or 0) - len(mark))
    return pad + c(color, text) + (c(RED, mark) if mark else "") + tail

def fmt_rate(rate, unpriced=0):
    """Burn rate in $/h; "≥" marks a rate that leaves unpriced turns out."""
    return ("≥" if unpriced else "") + f"${rate:,.2f}/h"

def display_project(s):
    return ("↳ " + s["project"]) if s.get("parent_id") else s["project"]

def session_cost(s, width=COST_W, mark_w=None):
    return fmt_cost(s["cost"], s.get("unpriced_tokens", 0), width, mark_w)

def fmt_tokens(n):
    if n >= 1_000_000_000:
        return f"{n/1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n/1_000:.0f}K"
    return str(n)

def fmt_age(dt):
    now = _now()
    delta = now - dt
    s = int(delta.total_seconds())
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        return f"{s//60}m ago"
    if s < 86400:
        return f"{s//3600}h ago"
    return f"{s//86400}d ago"

def header(label):
    print(c(BOLD + CYAN, f"\n  {label}"))
    print(c(GRAY, "  " + "─" * 64))

def _model_color(m):
    if "fable" in m or "mythos" in m:
        return RED
    if "opus" in m:
        return PURPLE
    if "sonnet" in m:
        return BLUE
    if "haiku" in m:
        return GREEN
    return GRAY

def model_badge(m, width=None):
    """Short family badge ("opus") or, with `width`, the padded full model id."""
    if width:
        return c(_model_color(m), m[:width].ljust(width))
    for family in ("fable", "mythos", "opus", "sonnet", "haiku"):
        if family in m:
            return c(_model_color(m), family)
    return c(GRAY, m[:10])

def _render_top_run(s, show_tasks, mark_w=None):
    day = s["last_ts"].strftime("%m-%d")
    proj = c(WHITE, display_project(s)[:24].ljust(25))
    if show_tasks:
        detail = display_task(s) or ""
    else:
        b = display_branch(s)
        detail = f"[{b}]" if b else ""
    detail_str = c(GRAY, (detail[:46] + "…" if len(detail) > 47 else detail.ljust(47)))
    turns = c(GRAY, f"{s['messages']}t".rjust(5))
    print(f"  {c(GRAY, day)}  {proj}  {detail_str}  {session_cost(s, mark_w=mark_w)}  {turns}  {model_badge(s['model'])}")


def burn_rate(sessions, now, minutes=60):
    """USD spent in the last `minutes` across `sessions`, expressed per hour."""
    cutoff = now.timestamp() - minutes * 60
    spent = sum(t[1] for s in sessions for t in s["turns"] if t[0] >= cutoff)
    return spent * 60.0 / minutes

def burn_rate_unpriced(sessions, now, minutes=60):
    """Unpriced tokens in the same window as burn_rate (0 = the rate is complete)."""
    cutoff = now.timestamp() - minutes * 60
    return sum(t[2] for s in sessions for t in s["turns"] if t[0] >= cutoff)

def projected_end_of_day(today_total, rate_per_hour, now):
    """Today's spend so far plus the current burn rate for the rest of the UTC day."""
    end = now.replace(hour=23, minute=59, second=59, microsecond=0)
    hours_left = max(0.0, (end - now).total_seconds() / 3600.0)
    return today_total + rate_per_hour * hours_left

def today_total_cost(sessions, today_str):
    return sum(s["days"][today_str]["cost"] for s in sessions if today_str in s["days"])

def cache_stats(b):
    """Cache efficiency for a bucket: hit rate, 1h share of writes, savings vs no cache."""
    ctx = b["input"] + b["cache_create"] + b["cache_read"]
    writes = b["cache_create"]
    return {
        "hit_rate": (b["cache_read"] / ctx) if ctx else 0.0,
        "write_1h_share": (b["cache_create_1h"] / writes) if writes else 0.0,
        "write_5m_share": ((writes - b["cache_create_1h"]) / writes) if writes else 0.0,
        "cost": b["cost"],
        "uncached_cost": b["uncached_cost"],
        "savings": b["uncached_cost"] - b["cost"],
    }

def session_bucket(s):
    """The session's totals as a bucket (sum of its day/model buckets)."""
    b = new_bucket()
    for part in s["day_models"].values():
        bucket_merge(b, part)
    return b

def window_bucket(sessions, now, days):
    cutoff = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    b = new_bucket()
    for s in sessions:
        for (day, _model), part in s["day_models"].items():
            if day >= cutoff:
                bucket_merge(b, part)
    return b

def render_cache_section(sessions, now, days):
    b = window_bucket(sessions, now, days)
    if not (b["cache_read"] or b["cache_create"]):
        return
    st = cache_stats(b)
    header(f"CACHE — LAST {days} DAYS")
    hit = f"{st['hit_rate'] * 100:.0f}%"
    split = f"{st['write_5m_share'] * 100:.0f}% 5m / {st['write_1h_share'] * 100:.0f}% 1h"
    print(f"  hit rate {c(GREEN, hit)} of context tokens served from cache"
          f"   ·   writes {c(GRAY, split)}")
    pct = (st["savings"] / st["uncached_cost"] * 100) if st["uncached_cost"] else 0.0
    saved = f"${st['savings']:,.2f}"
    # Both figures leave the same unpriced turns out, so "saved" compares like
    # with like but covers priced turns only; say so instead of marking it.
    scope = c(GRAY, " on priced turns") if b["unpriced"] else ""
    print(f"  actual {fmt_cost(st['cost'], b['unpriced'], 0)}   without caching ≈ "
          f"{fmt_cost(st['uncached_cost'], b['unpriced'], 0)}   saved {c(GREEN, saved)} ({pct:.0f}%){scope}")

NO_TASK = "(no task id)"

def tasks_in_window(sessions, now, days):
    """{task_id: (bucket, session_count)} over turns in the last `days` UTC days."""
    cutoff = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    out, counts = defaultdict(new_bucket), defaultdict(int)
    for s in sessions:
        tid = display_task_id(s) or NO_TASK
        seen = False
        for (day, _model), b in s["day_models"].items():
            if day >= cutoff:
                bucket_merge(out[tid], b)
                seen = True
        if seen:
            counts[tid] += 1
    return {t: (b, counts[t]) for t, b in out.items()}

def render_task_table(by_task):
    rows = sorted(by_task.items(), key=lambda kv: (kv[0] == NO_TASK, -kv[1][0]["cost"]))
    max_cost = max((b["cost"] for b, _ in by_task.values()), default=1) or 1
    mw = mark_width(b["unpriced"] for b, _ in by_task.values())
    print(c(GRAY, f"  {'task':24}  {'sess':>4}  {'msgs':>6}  {'cost':>{COST_W}}"))
    for tid, (b, n) in rows:
        label = c(GRAY if tid == NO_TASK else WHITE, tid[:24].ljust(24))
        print(f"  {label}  {c(GRAY, str(n).rjust(4))}  {c(GRAY, str(b['messages']).rjust(6))}"
              f"  {fmt_cost(b['cost'], b['unpriced'], mark_w=mw)}  {c(CYAN, bar(b['cost'], max_cost, 14))}")

def models_in_window(sessions, now, days):
    """Aggregate per-model buckets over turns in the last `days` UTC days."""
    cutoff = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    out = defaultdict(new_bucket)
    for s in sessions:
        for (day, model), b in s["day_models"].items():
            if day >= cutoff:
                bucket_merge(out[model], b)
    return dict(out)

def render_model_table(by_model):
    priced = {m: b for m, b in by_model.items()
              if (not b["unpriced"] or b["cost"]) and m not in _ZERO_COST_MODELS}
    unpriced_models = sorted(m for m, b in by_model.items() if b["unpriced"])
    total_cost = sum(b["cost"] for b in by_model.values()) or 1.0
    print(c(GRAY, f"  {'model':26}  {'msgs':>6}  {'tokens':>7}  {'cost':>{COST_W}}  share"))
    for m, b in sorted(priced.items(), key=lambda kv: -kv[1]["cost"]):
        share = b["cost"] / total_cost * 100
        print(f"  {model_badge(m, width=26)}  {c(GRAY, str(b['messages']).rjust(6))}"
              f"  {c(GRAY, fmt_tokens(bucket_tokens(b)).rjust(7))}  {fmt_cost(b['cost'])}"
              f"  {c(PURPLE, bar(b['cost'], total_cost, 12))} {share:3.0f}%")
    if unpriced_models:
        toks = sum(by_model[m]["unpriced"] for m in unpriced_models)
        msgs = sum(by_model[m]["messages"] for m in unpriced_models)
        print(f"  {c(RED, 'unpriced'.ljust(26))}  {c(GRAY, str(msgs).rjust(6))}"
              f"  {c(GRAY, fmt_tokens(toks).rjust(7))}  {c(RED, '—'.rjust(COST_W))}"
              f"  {c(GRAY, ', '.join(unpriced_models))}")


# ── Render functions ──────────────────────────────────────────────────────────
def render(sessions, args):
    now = _now()
    today_str = now.strftime("%Y-%m-%d")
    ten_min_ago = now - timedelta(minutes=10)
    seven_days_ago = now - timedelta(days=7)

    MAX_ACTIVE = 8   # rows shown in ACTIVE before truncation
    MAX_TODAY  = 12  # project rows shown in TODAY before truncation
    TOP_RUNS   = 5   # rows in each TOP RUNS section

    # ── Title bar ─────────────────────────────────────────────────────────────
    if not NO_COLOR:
        print("\033[H\033[2J", end="")  # clear screen
    title = f"  🔥 BURN — Claude Code usage monitor   {today_str}"
    print(c(BOLD + WHITE, title))
    print(c(GRAY, "  " + "═" * 64))

    # ── Active sessions ───────────────────────────────────────────────────────
    active = sorted(
        [s for s in sessions if s["mtime"] >= ten_min_ago],
        key=lambda x: x["mtime"], reverse=True,
    )
    if active:
        header("ACTIVE  (last 10 min)")
        mw = mark_width(s["unpriced_tokens"] for s in active[:MAX_ACTIVE])
        for s in active[:MAX_ACTIVE]:
            b = display_branch(s)
            branch = f" [{b}]" if b else ""
            age = fmt_age(s["mtime"])
            proj_str = c(WHITE, display_project(s)[:35].ljust(36))
            branch_str = c(GRAY, branch[:20].ljust(21))
            rate = burn_rate([s], now)
            rate_str = c(ORANGE if rate >= 20 else GRAY,
                         fmt_rate(rate, burn_rate_unpriced([s], now)).rjust(11))
            print(f"  {proj_str}{branch_str}  {session_cost(s, mark_w=mw)}  {rate_str}  {c(GRAY, age.rjust(7))}  {model_badge(s['model'])}")
        hidden = len(active) - MAX_ACTIVE
        if hidden > 0:
            print(c(GRAY, f"  + {hidden} more active"))

    # ── Today ─────────────────────────────────────────────────────────────────
    today_sessions = [s for s in sessions if today_str in s["days"]]
    if today_sessions:
        by_proj = defaultdict(new_bucket)
        for s in today_sessions:
            bucket_merge(by_proj[s["project"]], s["days"][today_str])

        sorted_projs = sorted(by_proj.items(), key=lambda x: -x[1]["cost"])
        max_cost = max((v["cost"] for v in by_proj.values()), default=1)
        total_cost = sum(v["cost"] for v in by_proj.values())
        total_in   = sum(v["input"] for v in by_proj.values())
        total_out  = sum(v["output"] for v in by_proj.values())
        total_cc   = sum(v["cache_create"] for v in by_proj.values())
        total_cr   = sum(v["cache_read"] for v in by_proj.values())
        total_unpriced = sum(v["unpriced"] for v in by_proj.values())

        header(f"TODAY  {today_str}")
        rest = sorted_projs[MAX_TODAY:]
        rest_cost = sum(v["cost"] for _, v in rest)
        rest_unpriced = sum(v["unpriced"] for _, v in rest)
        mw = mark_width([v["unpriced"] for _, v in sorted_projs[:MAX_TODAY]] + [rest_unpriced])
        for proj, v in sorted_projs[:MAX_TODAY]:
            b = c(ORANGE, bar(v["cost"], max_cost, 18))
            print(f"  {c(WHITE, proj[:35].ljust(36))}  {fmt_cost(v['cost'], v['unpriced'], mark_w=mw)}"
                  f"  {b}  {c(GRAY, fmt_tokens(bucket_tokens(v)))}")
        if rest:
            print(f"  {c(GRAY, f'+ {len(rest)} more'.ljust(36))}  {fmt_cost(rest_cost, rest_unpriced, mark_w=mw)}")

        print()
        total_ctx = total_in + total_cc + total_cr
        pct_cached = (total_cr / (total_ctx + 0.001)) * 100
        print(f"  {c(BOLD, 'TOTAL TODAY:')}  {fmt_cost(total_cost, total_unpriced, 0)}"
              f"   {c(GRAY, fmt_tokens(total_ctx + total_out))} tokens"
              f"   {c(GREEN, fmt_tokens(total_cr))} cached ({pct_cached:.0f}%)"
              f"   {c(GRAY, fmt_tokens(total_out))} output")
        if total_unpriced:
            models = sorted({m for s in today_sessions for (d, m), b in s["day_models"].items()
                             if d == today_str and b["unpriced"]})
            share = total_unpriced / (total_ctx + total_out) * 100 if (total_ctx + total_out) else 100.0
            print(c(RED, f"  ⚠ {fmt_tokens(total_unpriced)} of today's tokens ({share:.1f}%) have no price "
                         f"({', '.join(models)}) — dollar totals are lower bounds; run ./update-pricing"))
        rate = burn_rate(sessions, now)
        rate_unpriced = burn_rate_unpriced(sessions, now)
        projected = projected_end_of_day(total_cost, rate, now)
        print(f"  {c(BOLD, 'BURN RATE:')}   {c(ORANGE if rate >= 20 else WHITE, fmt_rate(rate, rate_unpriced))} "
              f"{c(GRAY, '(last 60 min)')}   projected end of day: {fmt_cost(projected, total_unpriced, 0)}")

    # ── Per-model table (same window as LAST N DAYS) ──────────────────────────
    by_model = models_in_window(sessions, now, args.days)
    if by_model:
        header(f"MODELS — LAST {args.days} DAYS")
        render_model_table(by_model)

    # ── Cache efficiency ──────────────────────────────────────────────────────
    render_cache_section(sessions, now, args.days)

    # ── By task id ────────────────────────────────────────────────────────────
    if getattr(args, "by_task", False):
        by_task = tasks_in_window(sessions, now, args.days)
        if by_task:
            header(f"BY TASK — LAST {args.days} DAYS")
            render_task_table(by_task)

    # ── Top runs — last 7 days ─────────────────────────────────────────────────
    week_sessions = [s for s in sessions if s["last_ts"] >= seven_days_ago]
    if week_sessions:
        top_week = sorted(week_sessions, key=lambda s: -s["cost"])[:TOP_RUNS]
        header("TOP RUNS — LAST 7 DAYS")
        mw = mark_width(s["unpriced_tokens"] for s in top_week)
        for s in top_week:
            _render_top_run(s, args.tasks, mw)

    # ── Top runs — all scanned ─────────────────────────────────────────────────
    if sessions:
        top_all = sorted(sessions, key=lambda s: -s["cost"])[:TOP_RUNS]
        if getattr(args, "since", None):
            window_label = f"SINCE {args.since}"
        elif args.all_time:
            window_label = "ALL TIME"
        else:
            window_label = "ALL SCANNED (30d)"
        header(f"TOP RUNS — {window_label}")
        mw = mark_width(s["unpriced_tokens"] for s in top_all)
        for s in top_all:
            _render_top_run(s, args.tasks, mw)

    # ── Daily breakdown (last N days) ─────────────────────────────────────────
    days = args.days
    header(f"LAST {days} DAYS")
    by_day = defaultdict(new_bucket)
    for s in sessions:
        for day, b in s["days"].items():
            bucket_merge(by_day[day], b)

    recent_days = sorted(by_day.keys(), reverse=True)[:days]
    max_day_cost = max((by_day[d]["cost"] for d in recent_days), default=1)
    mw = mark_width(by_day[d]["unpriced"] for d in recent_days)
    for day in recent_days:
        v = by_day[day]
        b = c(BLUE, bar(v["cost"], max_day_cost, 20))
        suffix = "  ← today" if day == today_str else ""
        padding = " " * (21 - len(day) - len(suffix))
        print(f"  {c(WHITE, day)}{c(CYAN, suffix)}{padding}  {fmt_cost(v['cost'], v['unpriced'], mark_w=mw)}  {b}")

    # ── Per-session detail ─────────────────────────────────────────────────────
    if args.sessions:
        limit = args.limit
        ranked = sorted(sessions, key=lambda s: -s["cost"])
        top = ranked[:limit]
        label = "ALL SESSIONS  (most expensive first)"
        if len(ranked) > limit:
            label += f"  — showing {limit} of {len(ranked)}"
        header(label)
        mw = mark_width(s["unpriced_tokens"] for s in top)
        for s in top:
            day = s["last_ts"].strftime("%m-%d")
            b = display_branch(s)
            branch = f"[{b}]" if b else ""
            turns = f"{s['messages']}t"
            if s.get("subagents"):
                turns += f" +{s['subagents']}ag"
            hit = cache_stats(session_bucket(s))["hit_rate"] * 100
            print(f"  {c(GRAY, day)}  {c(WHITE, display_project(s)[:28].ljust(29))}"
                  f"  {c(GRAY, branch[:20].ljust(21))}"
                  f"  {session_cost(s, mark_w=mw)}  {c(GRAY, turns.ljust(10))}  {c(GRAY, f'{hit:3.0f}% cached')}"
                  f"  {model_badge(s['model'])}")

    # ── Footer ────────────────────────────────────────────────────────────────
    total_all = sum(s["cost"] for s in sessions)
    unpriced_all = sum(s["unpriced_tokens"] for s in sessions)
    print()
    if getattr(args, "since", None):
        window = f"since {args.since}"
    elif args.all_time:
        window = "all time"
    else:
        window = f"last {max(args.days, 30)}d"
    print(c(GRAY, f"  {len(sessions)} sessions scanned ({window})  ·  total: ") + fmt_cost(total_all, unpriced_all, 0))
    if args.watch:
        print(c(GRAY, f"  Refreshing every {args.interval}s  ·  Ctrl+C to quit"))
    print()

    return budget_status(sessions, args, today_str)


def budget_status(sessions, args, today_str, quiet=False):
    """Return 1 (and print a red line unless quiet) when today's spend exceeds --budget."""
    budget = getattr(args, "budget", None)
    if budget is None:
        return 0
    today = today_total_cost(sessions, today_str)
    if today > budget:
        if not quiet:
            print(c(RED + BOLD, f"  ⚠ BUDGET EXCEEDED: ${today:,.2f} spent today, budget is ${budget:,.2f}"))
            print()
        return 1
    return 0


# ── JSON report ───────────────────────────────────────────────────────────────
def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None

def _bucket_out(b):
    out = {
        "input_tokens": b["input"], "output_tokens": b["output"],
        "cache_write_tokens": b["cache_create"], "cache_write_1h_tokens": b["cache_create_1h"],
        "cache_read_tokens": b["cache_read"], "messages": b["messages"],
        "cost": round(b["cost"], 6), "uncached_cost": round(b["uncached_cost"], 6),
        "unpriced_tokens": b["unpriced"],
    }
    return out

def _cache_out(b):
    st = cache_stats(b)
    return {"hit_rate": round(st["hit_rate"], 4),
            "write_5m_share": round(st["write_5m_share"], 4),
            "write_1h_share": round(st["write_1h_share"], 4),
            "uncached_cost": round(st["uncached_cost"], 6),
            "savings": round(st["savings"], 6)}

def session_out(s, show_tasks):
    out = {
        "id": s["id"],
        "project": s["project"],
        "branch": display_branch(s),
        "task_id": display_task_id(s),
        "model": s["model"],
        "start": _iso(s["start_ts"]),
        "last": _iso(s["last_ts"]),
        "messages": s["messages"],
        "input_tokens": s["input_tokens"],
        "output_tokens": s["output_tokens"],
        "cache_write_tokens": s["cache_creation_tokens"],
        "cache_write_1h_tokens": s["cache_creation_1h_tokens"],
        "cache_read_tokens": s["cache_read_tokens"],
        "cost": round(s["cost"], 6),
        "uncached_cost": round(s["uncached_cost"], 6),
        "unpriced_tokens": s["unpriced_tokens"],
        "unpriced_models": s["unpriced_models"],
        "subagents": s.get("subagents", 0),
        "subagent_cost": round(s.get("subagent_cost", 0.0), 6),
        "cache": _cache_out(session_bucket(s)),
        "parent_id": s.get("parent_id"),
        "models": {m: _bucket_out(b) for m, b in sorted(s["models"].items())},
    }
    if show_tasks:
        out["first_task"] = display_task(s)
    return out

def build_report(sessions, args, now=None, since=None):
    """Machine-readable equivalent of the dashboard (per session, project, day, model)."""
    now = now or _now()
    today_str = now.strftime("%Y-%m-%d")

    by_proj, by_day, by_model = defaultdict(new_bucket), defaultdict(new_bucket), defaultdict(new_bucket)
    proj_sessions = defaultdict(int)
    for s in sessions:
        proj_sessions[s["project"]] += 1
        for (day, model), b in s["day_models"].items():
            bucket_merge(by_proj[s["project"]], b)
            bucket_merge(by_day[day], b)
            bucket_merge(by_model[model], b)

    today_cost = today_total_cost(sessions, today_str)
    rate = burn_rate(sessions, now)
    budget = getattr(args, "budget", None)
    return {
        "generated_at": _iso(now),
        "pricing": {"updated": PRICING_META.get("_updated"),
                    "sources": PRICING_META.get("_sources")},
        # Non-empty means every cost below is a lower bound: see unpriced_tokens.
        "unpriced_models": sorted({m for s in sessions for m in s["unpriced_models"]}),
        "window": {"since": _iso(since), "days": args.days, "all_time": bool(args.all_time)},
        "today": {
            "date": today_str,
            "cost": round(today_cost, 6),
            "unpriced_tokens": sum(s["days"][today_str]["unpriced"] for s in sessions if today_str in s["days"]),
            "burn_rate_per_hour": round(rate, 6),
            "projected_end_of_day": round(projected_end_of_day(today_cost, rate, now), 6),
            "budget": budget,
            "budget_exceeded": bool(budget is not None and today_cost > budget),
        },
        "cache": _cache_out(window_bucket(sessions, now, args.days)),
        "sessions": [session_out(s, args.tasks) for s in sorted(sessions, key=lambda x: -x["cost"])],
        "projects": [dict(project=p, sessions=proj_sessions[p], **_bucket_out(b))
                     for p, b in sorted(by_proj.items(), key=lambda kv: -kv[1]["cost"])],
        "days": [dict(date=d, **_bucket_out(b)) for d, b in sorted(by_day.items())],
        "models": [dict(model=m, **_bucket_out(b))
                   for m, b in sorted(by_model.items(), key=lambda kv: -kv[1]["cost"])],
        "tasks": [dict(task_id=(None if t == NO_TASK else t), sessions=n, **_bucket_out(b))
                  for t, (b, n) in sorted(tasks_in_window(sessions, now, args.days).items(),
                                          key=lambda kv: -kv[1][0]["cost"])],
    }

def render_json(sessions, args, since=None):
    report = build_report(sessions, args, since=since)
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 1 if report["today"]["budget_exceeded"] else 0


# ── Entry point ───────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(
        description="burn — Claude Code token usage and cost dashboard",
        prog="burn",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--version",  action="version", version=f"%(prog)s {__version__}")
    ap.add_argument("--days",     type=int, default=7,   help="Days of history (default: 7)")
    ap.add_argument("--sessions", action="store_true",   help="Show per-session breakdown")
    ap.add_argument("--limit",    type=int, default=30,  help="Max sessions shown with --sessions (default: 30)")
    ap.add_argument("--watch",  "-w", action="store_true", help="Auto-refresh dashboard")
    ap.add_argument("--interval", type=int, default=15,  help="Refresh interval in seconds (default: 15)")
    ap.add_argument("--project",  type=str, default=None, help="Filter to project substring")
    ap.add_argument("--all-time", action="store_true",   help="Include all sessions (not just last 30 days)")
    ap.add_argument("--since",    type=str, default=None, metavar="YYYY-MM-DD",
                    help="Only sessions active on/after this UTC date (overrides the 30-day window)")
    ap.add_argument("--json",     action="store_true",   help="Print a JSON report instead of the dashboard")
    ap.add_argument("--by-task",  action="store_true",
                    help="Group cost by task id parsed from branch names (feat|fix|…/<id>-slug)")
    ap.add_argument("--split-subagents", action="store_true",
                    help="List subagent transcripts as their own rows instead of rolling them into the parent session")
    ap.add_argument("--tasks",    action="store_true",
                    help="Show each session's first prompt in TOP RUNS (off by default: it is private text)")
    ap.add_argument("--redact",   action="store_true",
                    help="Replace prompt text and branch names with short hashes (for screenshots)")
    ap.add_argument("--budget",   type=float, default=None, metavar="USD",
                    help="Exit 1 and print a warning when today's spend exceeds USD (for cron/launchd)")
    ap.add_argument("--config",   type=str, default=None,
                    help=f"Config file (default: {default_config_path()})")
    ap.add_argument("--recap",    action="store_true",
                    help="Show one work period: a day grid, what shipped, waiting, open work and the trend")
    ap.add_argument("--style",    type=str, default=None, metavar="NAME",
                    help="Recap preset: xp, sprint or flowwip (default: the config file's, else xp)")
    ap.add_argument("--day",      type=str, default=None, metavar="YYYY-MM-DD",
                    help="With --recap: zoom the grid into one day")
    ap.add_argument("--html",     type=str, default=None, metavar="PATH",
                    help="With --recap: write the recap to PATH as one self-contained page")
    args = ap.parse_args()

    if not args.recap and (args.style or args.day or args.html):
        ap.error("--style, --day and --html need --recap")
    if args.recap and (args.watch or args.since or args.all_time):
        ap.error("--recap takes its period from the config, not from --watch, --since or --all-time")

    global CONFIG, REDACT
    CONFIG = load_config(args.config)
    REDACT = args.redact

    projects_dir = Path.home() / ".claude" / "projects"
    if not projects_dir.exists():
        print(f"No Claude projects directory found at {projects_dir}", file=sys.stderr)
        sys.exit(1)

    if args.recap:
        from burn_cli import recap
        sys.exit(recap.run(args, projects_dir))

    if args.since:
        try:
            since = datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            ap.error("--since expects YYYY-MM-DD")
    elif args.all_time:
        since = None
    else:
        since = _now() - timedelta(days=max(args.days, 30))

    if args.json and args.watch:
        ap.error("--json cannot be combined with --watch")

    if args.interval != 15 and not args.watch:
        print("warning: --interval has no effect without --watch", file=sys.stderr)

    session_cache = {} if args.watch else None

    def load_and_render():
        sessions = restrict_sessions(
            parse_sessions(projects_dir, since=since, cache=session_cache,
                           split_subagents=args.split_subagents),
            since)
        if args.project:
            sessions = [s for s in sessions if args.project.lower() in s["project"].lower()]
        if args.json:
            return render_json(sessions, args, since=since)
        return render(sessions, args)

    if args.watch:
        try:
            while True:
                load_and_render()
                time.sleep(args.interval)
        except KeyboardInterrupt:
            print()
    else:
        sys.exit(load_and_render())


if __name__ == "__main__":
    main()
