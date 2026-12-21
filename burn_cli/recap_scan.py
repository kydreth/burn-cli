"""What `burn --recap` reads: the session logs and the local git history.

Both are read only. Git is never asked to fetch, so the main branch is as old
as the last fetch, and the recap says how old that is.
"""

import json
import os
import re
import subprocess
import tempfile
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import burn_cli as burn

MAX_WORKERS = 6

# ── Session logs ──────────────────────────────────────────────────────────────

# Text that arrives in a user record but that nobody typed.
_INJECTED = ("<scheduled-task", "<artifact-content-authored-by-", "<local-command-", "<system-reminder",
             "<task-notification", "[Request interrupted")


def _user_text(obj):
    content = (obj.get("message") or {}).get("content", "")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return next((b.get("text", "").strip() for b in content
                     if isinstance(b, dict) and b.get("type") == "text"), "")
    return ""


def typed_by_person(obj):
    """True: the person typed it. False: they didn't. None: the log doesn't say.

    Claude Code stamps each prompt with where it came from. Older versions
    didn't, and their prompts can't be told from another session's messages.
    """
    if any(obj.get(k) for k in ("isMeta", "isSidechain", "textNotTyped", "isCompactSummary")):
        return False
    text = _user_text(obj)
    if not text or text.startswith(_INJECTED):
        return False
    def kind(field):
        v = obj.get(field)
        return v.get("kind") if isinstance(v, dict) else v

    if kind("origin") is not None:
        return kind("origin") == "human"
    # What started the turn can rule a person out, but not in: text the app adds
    # to a person's turn carries the same mark.
    return None if kind("turnOrigin") in (None, "human") else False


def _epoch(ts):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


_unpriced_seen = set()


def scan_file(job):
    """Read one transcript. Returns plain tuples, cheap to send between processes."""
    path, since, is_agent = job
    burn._warn_unpriced = lambda model, reason=None: _unpriced_seen.add((model, reason))
    _unpriced_seen.clear()
    msgs, places, waits, unsure, links = {}, {}, [], [], {}
    first_ts = finished = None
    place = 0
    try:
        f = open(path, "rb")
    except OSError:
        return None
    with f:
        for lineno, raw in enumerate(f):
            is_assistant = b'"assistant"' in raw
            is_user = not is_assistant and b'"user"' in raw and b'"tool_result"' not in raw
            is_link = not is_assistant and not is_user and b'"pr-link"' in raw
            if not (is_assistant or is_user or is_link):
                continue
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            ts = _epoch(obj.get("timestamp"))
            if ts is None:
                continue
            if first_ts is None or ts < first_ts:
                first_ts = ts
            kind = obj.get("type")
            if kind == "pr-link":
                key = (str(obj.get("prRepository") or ""), str(obj.get("prNumber") or ""))
                links[key] = min(ts, links.get(key, ts))
                continue
            if kind not in ("assistant", "user"):
                continue
            if obj.get("cwd"):
                where = (burn._sanitize(obj["cwd"]), burn._sanitize(obj.get("gitBranch") or ""))
                place = places.setdefault(where, len(places))
            if kind == "user":
                if is_agent:
                    continue
                typed = typed_by_person(obj)
                if typed is None and ts >= since:
                    unsure.append(ts)
                elif typed:
                    if finished is not None and ts >= max(finished, since):
                        waits.append((finished, ts, place))
                    finished = None
                continue
            msg = obj.get("message") or {}
            if not is_agent and not obj.get("isSidechain"):
                reason = msg.get("stop_reason")
                if reason == "tool_use":
                    finished = None
                elif reason is not None:
                    finished = ts
            usage = msg.get("usage")
            if not usage or ts < since:
                continue
            key = (msg["id"], obj.get("requestId")) if msg.get("id") is not None else ("line", path, lineno)
            old = msgs.get(key)
            if old is None:
                msgs[key] = [ts, msg.get("model") or "", usage, place]
            else:
                old[2] = burn.merge_usage(old[2], usage)
    out = []
    for key, (ts, model, usage, where) in msgs.items():
        cost, _ = burn.price_message(model, usage)
        out.append((key, ts, usage.get("output_tokens", 0) or 0, burn.usage_total(usage), cost, where))
    return {"messages": out, "places": list(places), "waits": waits, "unsure": unsure,
            "links": links, "first_ts": first_ts, "unpriced": sorted(_unpriced_seen, key=str)}


def scan_logs(projects_dir, since):
    """Read every transcript touched since `since` and count each message once."""
    jobs, oldest = [], None
    for pattern, is_agent in (("*/*.jsonl", False), ("*/*/subagents/*.jsonl", True)):
        for p in Path(projects_dir).glob(pattern):
            try:
                st = p.stat()
            except OSError:
                continue
            oldest = st.st_mtime if oldest is None else min(oldest, st.st_mtime)
            if st.st_mtime >= since:
                jobs.append((st.st_size, str(p), is_agent))
    jobs = [(p, since, a) for _, p, a in sorted(jobs, reverse=True)]  # big files first

    workers = min(MAX_WORKERS, max(1, (os.cpu_count() or 2) - 2), len(jobs))
    if workers > 1 and len(jobs) >= 40:
        with ProcessPoolExecutor(workers) as pool:
            results = list(pool.map(scan_file, jobs, chunksize=2))
    else:
        real = burn._warn_unpriced
        try:
            results = [scan_file(j) for j in jobs]
        finally:
            burn._warn_unpriced = real

    messages, places, waits, links, unsure, warned = {}, {}, {}, {}, [], set()
    for r in results:
        if r is None:
            continue
        ids = [places.setdefault(p, len(places)) for p in r["places"]] or [places.setdefault(("", ""), len(places))]
        for key, ts, out, total, cost, where in r["messages"]:
            old = messages.get(key)
            # A resumed chat copies its history into the new file: keep one copy.
            if old is None or total > old[2]:
                messages[key] = (ts, out, total, cost, ids[where])
        for done, typed, where in r["waits"]:
            waits[(done, typed)] = ids[where]
        for key, ts in r["links"].items():
            links[key] = min(ts, links.get(key, ts))
        unsure.extend(r["unsure"])
        warned.update(r["unpriced"])
        if r["first_ts"] is not None:
            oldest = min(oldest, r["first_ts"])
    for model, reason in sorted(warned, key=str):
        burn._warn_unpriced(model, reason)
    return {
        "messages": sorted(messages.values(), key=lambda m: m[0]),
        "places": list(places),
        "waits": sorted((done, typed, where) for (done, typed), where in waits.items()),
        "unsure": sorted(set(unsure)),
        "links": links,
        "oldest": oldest,
        "files": len(jobs),
    }


# ── Git ───────────────────────────────────────────────────────────────────────

_WORKTREE_MARK = "/.claude/worktrees/"
_MERGED_INTO = re.compile(r"^Merge branch '([^']+)'(?: of \S+)?(?: into '?([^' ]+)'?)?$")
_PULL_REQUEST = re.compile(r"^Merge pull request #\d+ from [^/\s]+/(\S+)")
_MR_TRAILER = re.compile(r"^See merge request \S*!\d+", re.M)
_SQUASH_SUFFIX = re.compile(r"\(#\d+\)$")
REWORK = re.compile(r"^(?:fix(?:es|ed)?|revert(?:s|ed)?)\b", re.I)


# Read only and offline: no index refresh, no helper programs from a repository's
# config, and no download of missing objects in a partial clone.
_GIT = ("git", "-c", "core.fsmonitor=false", "-c", "log.showSignature=false", "-c", "protocol.allow=never")
_GIT_ENV = {"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"}


def git(root, *args, **env):
    """stdout of a git command, or None if it fails."""
    try:
        p = subprocess.run(_GIT + ("-C", str(root)) + args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, env=dict(os.environ, **dict(_GIT_ENV, **env)))
    except OSError:
        return None
    return p.stdout.decode("utf-8", "replace") if p.returncode == 0 else None


def checkout_of(cwd):
    """The checkout a folder belongs to, or None when that can't be told.

    A folder that is gone is not looked up through its parents: a deleted
    worktree beside a repository would be booked on whatever holds them both.
    """
    if not cwd:
        return None
    base = cwd.split(_WORKTREE_MARK)[0]
    path = Path(base)
    if not path.is_dir():
        return None
    for d in (path, *path.parents):
        if (d / ".git").exists():
            return str(d)
    return None


def common_dir(top):
    out = git(top, "rev-parse", "--git-common-dir")
    return str((Path(top) / out.strip()).resolve()) if out else None


def read_change(parents, subject, body, main):
    """(title, branch) if this commit on main records a merged change, else None."""
    if len(parents) > 1:
        m = _PULL_REQUEST.match(subject)
        branch = m.group(1) if m else None
        if not m:
            m = _MERGED_INTO.match(subject)
            if m and m.group(1) != main and m.group(2) in (None, main):
                branch = m.group(1)
        if not branch and not _MR_TRAILER.search(body):
            return None
        first = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
        if not first or first.startswith("See merge request"):
            first = branch or subject
        return first, branch
    if _MR_TRAILER.search(body) or _SQUASH_SUFFIX.search(subject):
        return subject, None
    return None


def read_repo(gitdir, since):
    """Changes that reached the local copy of the main branch since `since`."""
    root = str(Path(gitdir).parent) if Path(gitdir).name == ".git" else gitdir
    head = (git(root, "symbolic-ref", "-q", "refs/remotes/origin/HEAD") or "").strip()
    ref = next((r for r in (head, "refs/remotes/origin/main", "refs/remotes/origin/master",
                            "refs/heads/main", "refs/heads/master")
                if r and git(root, "rev-parse", "-q", "--verify", r + "^{commit}")), None)
    if ref is None:
        return None
    main = ref.split("/", 3)[3] if ref.startswith("refs/remotes/") else ref.split("/", 2)[2]
    me = (git(root, "config", "user.email") or "").strip().lower()
    url = (git(root, "config", "remote.origin.url") or "").strip()
    log = git(root, "log", "--first-parent", f"--since={int(since)}",
              "--format=%H%x1f%P%x1f%ct%x1f%ae%x1f%s%x1f%b%x1e", ref)
    if log is None:
        return None
    try:
        cut = set((Path(gitdir) / "shallow").read_text().split())
    except OSError:
        cut = set()
    changes, unmarked, others, history_from = [], [], [], None
    for rec in log.split("\x1e"):
        if not rec.strip():
            continue
        sha, parents, when, author, subject, body = rec.lstrip("\n").split("\x1f", 5)
        if sha in cut:
            # A shallow clone stops here. What came before is missing, not absent,
            # and this commit can't be read either: its parents are cut off.
            history_from = int(when)
            continue
        change = read_change(parents.split(), subject, body, main)
        if change:
            changes.append((int(when), change[0], change[1]))
        elif len(parents.split()) < 2:
            (unmarked if not me or author.lower() == me else others).append(int(when))
    updated = None
    if ref.startswith("refs/remotes/"):
        seen = [_reflog_time(root, ref)]
        try:
            seen.append((Path(gitdir) / "FETCH_HEAD").stat().st_mtime)
        except OSError:
            pass
        updated = max((t for t in seen if t), default=None)
    return {
        "root": root, "gitdir": gitdir, "ref": ref, "main": main, "updated": updated, "local_only": not ref.startswith("refs/remotes/"),
        "slug": re.sub(r"\.git$", "", re.split(r"[:/]", re.sub(r"^\w+://", "", url), maxsplit=1)[-1]) if url else "",
        "changes": changes, "unmarked": unmarked, "unmarked_by_others": others,
        "history_from": history_from,
        # Fast-forward merges leave no record, so a repository that mostly
        # works that way can't be counted in changes at all.
        "countable": bool(changes) and len(changes) >= len(unmarked),
    }


def _reflog_time(root, ref):
    m = re.search(r"@\{(\d+)", git(root, "reflog", "show", "-1", "--date=unix", "--format=%gd", ref) or "")
    return int(m.group(1)) if m else None


def branch_states(repo, names):
    """{branch: "shipped" | "open" | "unknown"} from local refs only.

    A merge commit names its branch. A squash or rebase doesn't, so those are
    recognised by content: merging the branch again would change nothing.
    """
    root, ref = repo["root"], repo["ref"]
    merged_at = {}
    for when, _, branch in repo["changes"]:
        if branch:
            merged_at[branch] = max(when, merged_at.get(branch, 0))
    tips = {}
    refs = git(root, "for-each-ref", "--format=%(refname)%09%(objectname)%09%(committerdate:unix)",
               "refs/heads", "refs/remotes/origin") or ""
    for line in refs.splitlines():
        name, sha, when = line.split("\t")
        short = name.split("/", 2)[2] if name.startswith("refs/heads/") else name.split("/", 3)[3]
        if short not in tips or name.startswith("refs/heads/"):
            tips[short] = (sha, int(when or 0))
    contained = set((git(root, "for-each-ref", "--format=%(objectname)", "--merged", ref,
                         "refs/heads", "refs/remotes/origin") or "").split())
    main_tree = (git(root, "rev-parse", ref + "^{tree}") or "").strip()

    def state(b, scratch):
        if b not in tips:
            return "shipped" if b in merged_at else "unknown"
        sha, when = tips[b]
        if sha in contained or merged_at.get(b, -1) >= when:
            return "shipped"
        # merge-tree stores the trees it makes; send them to a throwaway folder.
        tree = (git(root, "merge-tree", "--write-tree", ref, sha, GIT_OBJECT_DIRECTORY=scratch,
                    GIT_ALTERNATE_OBJECT_DIRECTORIES=str(Path(repo["gitdir"]) / "objects")) or "").strip()
        if tree and tree == main_tree:
            return "shipped"
        if git(root, "merge-base", ref, sha) is None:
            return "unknown"  # no common history here, as in a shallow clone
        left = git(root, "cherry", ref, sha)
        if left is not None and not any(ln.startswith("+") for ln in left.splitlines()):
            return "shipped"
        return "open"

    names = sorted(names)
    with tempfile.TemporaryDirectory(prefix="burn-") as scratch, ThreadPoolExecutor(4) as pool:
        return dict(zip(names, pool.map(lambda b: state(b, scratch), names)))


def scan_git(places, since):
    """Repositories behind the logged folders: ({place index: gitdir}, {gitdir: repo})."""
    cwds = {cwd for cwd, _ in places}
    tops = {cwd: checkout_of(cwd) for cwd in cwds}
    with ThreadPoolExecutor(8) as pool:
        distinct = sorted({t for t in tops.values() if t})
        dirs = dict(zip(distinct, pool.map(common_dir, distinct)))
        gitdirs = sorted({d for d in dirs.values() if d})
        repos = {d: r for d, r in zip(gitdirs, pool.map(lambda d: read_repo(d, since), gitdirs)) if r}
    where = {i: dirs.get(tops[cwd]) for i, (cwd, _) in enumerate(places)}
    return {i: d for i, d in where.items() if d in repos}, repos
