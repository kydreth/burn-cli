# burn-cli

Terminal dashboard for Claude Code token usage and cost. It reads the session
logs Claude Code already writes on your machine and shows what each project,
session, model, task and day cost, how fast you are spending right now, and
how much prompt caching is saving you. No network calls, no API keys, nothing
leaves your computer.

## Requirements

- Python 3.8+ (no third-party dependencies)
- Claude Code, with session logs under `~/.claude/projects/`

## Installation

```bash
pipx install burn-cli              # or: pip install burn-cli
```

From a checkout:

```bash
pip install .                      # installs the `burn` command
# or run without installing:
python -m burn_cli
ln -sf "$PWD/bin/burn" ~/.local/bin/burn
```

## Usage

```
burn [options]
```

| Flag | Default | Description |
|---|---|---|
| `--days N` | 7 | Window for the daily chart, MODELS, CACHE and BY TASK sections |
| `--since YYYY-MM-DD` | 30 days ago | Only count turns on/after this UTC date |
| `--all-time` | off | No time window at all |
| `--sessions` | off | Per-session breakdown sorted by cost |
| `--limit N` | 30 | Max sessions shown with `--sessions` |
| `--by-task` | off | Group cost by task id parsed from branch names |
| `--tasks` | off | Show each session's first prompt in TOP RUNS (private text, off by default) |
| `--redact` | off | Replace prompt text and branch names with short hashes |
| `--split-subagents` | off | List subagent transcripts as their own rows instead of rolling them up |
| `--budget USD` | — | Exit 1 and print a warning when today's spend exceeds USD |
| `--json` | off | Machine-readable report instead of the dashboard |
| `--watch` / `-w` | off | Auto-refresh the dashboard |
| `--interval N` | 15 | Refresh interval in seconds (with `--watch`) |
| `--project NAME` | all | Only sessions whose project name contains NAME |
| `--recap` | off | One work period: day grid, shipped changes, waiting, open work, trend (see [Recap](#recap)) |
| `--style NAME` | `xp` | With `--recap`: preset `xp`, `sprint` or `flowwip` |
| `--day YYYY-MM-DD` | none | With `--recap`: zoom the grid into one day |
| `--html PATH` | none | With `--recap`: write one self-contained page instead of printing |
| `--config PATH` | `~/.config/burn/config.json` | Optional config file (see below) |

### Examples

```bash
burn                              # last 7 days
burn --watch --interval 10        # live dashboard
burn --sessions --since 2026-10-01
burn --project flutter --by-task  # one project, grouped by task id
burn --redact --tasks             # safe to screenshot
NO_COLOR=1 burn | less            # plain text; stdout is the only data stream
burn --json | jq '.today'         # scripting
burn --budget 50 >/dev/null || notify "Claude spend over $50 today"
```

Before sharing a screenshot, run with `--redact`: branch names and prompt text
(if you enabled `--tasks`) are replaced with stable hashes.

## Output sections

**ACTIVE** — sessions whose log changed in the last 10 minutes: project,
branch, cumulative cost, burn rate over the last 60 minutes, age, model.

**TODAY** — per-project cost bars for the current UTC day with total tokens,
cache hit rate and output tokens, then a `BURN RATE` line with the combined
$/hour over the last 60 minutes and a projected end-of-day total (today so far
+ current rate × hours left). If any model had no pricing, a `⚠` line names
it with the unpriced share of today's tokens, and every figure that leaves
those tokens out says how many: `$240.23 + 576K unpriced` (or `— + 3K
unpriced` when nothing in the row could be priced). Burn rates that skip
unpriced turns read `≥$x/h`. A figure with no marker is complete.

**MODELS** — messages, tokens, cost and share of spend per model id, with an
`unpriced` row for anything missing from the price table.

**CACHE** — cache hit rate, the 5-minute vs 1-hour split of cache writes, and
what the same work would have cost with no prompt cache. With unpriced
turns, both dollar figures carry the unpriced count and `saved` is marked
`on priced turns`, since it compares only turns that have a price.

**BY TASK** — with `--by-task`: cost grouped by task id (see below).

**TOP RUNS** — most expensive sessions in the last 7 days and in the window.

**LAST N DAYS** — daily cost bars. Green < $1, yellow < $5, orange < $20,
red ≥ $20.

**ALL SESSIONS** — with `--sessions`: date, project, branch, cost, turns
(`+Nag` = rolled-up subagents), cache hit rate, model.

## Recap

```bash
burn --recap                                # the last 7 days
burn --recap --style flowwip                # since the last 100 shipped changes
burn --recap --day 2026-01-14               # one day, by the hour
burn --recap --redact --html recap.html     # a page to share; --json also works
```

Three presets ship with it. A preset is only a set of defaults: any setting
can be changed in the config file, under `recap`.

| Style | Period | Sprints | Limits (per assignee / open) | Earlier periods |
|---|---|---|---|---|
| `xp` Continuous pull | `last 7 days` | none | 3 / 6 | 3 |
| `sprint` Sprints | `current sprint` | 10 working days from Monday | 3 / 5 | 2 |
| `flowwip` WIP-limited flow | `last 100 shipped` | none | 1 / 4 | 3 |

```json
{
  "recap": {
    "style": "sprint",
    "iterations": { "length_days": 10, "starts_on": "monday", "anchor": "2026-01-05" },
    "phases": { "build": ["sat", "sun", "mon"], "review": ["tue", "wed", "thu", "fri"] }
  }
}
```

| Setting | Values |
|---|---|
| `style` | `xp`, `sprint`, `flowwip`. `--style` wins over the file |
| `period` | `last N days`, `this week`, `current sprint`, `last N shipped` |
| `time_zone` | `UTC`, `UTC-5`, or a name like `Europe/Paris` (names need Python 3.9). Default: this computer's zone. The rest of burn uses UTC days |
| `week_starts` | First day of `this week` |
| `iterations` | `length_days` (working days), `starts_on`, and `anchor`, the first day of any one sprint. `null` turns sprints off. The `sprint` style needs an `anchor` |
| `wip` | `per_assignee`, `doing_total` |
| `phases` | Names for groups of weekdays, shown over the grid with their totals |
| `day_parts` | 24 to 96 columns for `--day` |
| `compare` | 0 to 12 earlier periods |
| `sections` | Any of `grid`, `shipped`, `rework`, `waiting`, `wip`, `trend` |

An unknown setting or a bad value stops the run with an error that names it.

What the figures mean, and where they stop:

- **Shipped changes** come from the first-parent history of each repository's
  main branch: merge commits, and squash commits marked `(#12)` or `See merge
  request`. All authors count. burn never fetches, and the recap says how old
  the oldest local copy is. A fast-forward merge leaves no record, so those
  commits are reported apart and the count reads `127+`.
- **Per-change figures and fix or revert titles** use only repositories whose
  changes can be counted in the period: at least half of what you put on main
  has a merge record, and the local history reaches back to the start of the
  period (a shallow clone may not). The page says how many repositories that
  is and how many it leaves out. The title share counts changes whose title
  starts with "fix" or "revert". It is not a count of defects.
- **Waiting on you** runs from a chat finishing its turn to the next message
  you typed in it. Messages from other sessions, hooks and scheduled tasks
  don't count. A wait that crosses midnight is listed as overnight. Older
  Claude Code versions didn't log who sent a message; those are left out.
- **Open work** is branches used in the period whose work is not on main. A
  squash or rebase is recognised by content, so a squashed branch can still
  look open if main later changed the same lines. A branch that is gone and
  that no merge commit names is unknown. The per-assignee limit is not
  checked, because the logs don't name an assignee.
- **Trend** compares with the median of earlier periods, each cut at the same
  point as the running one. With fewer than two it says so. When an earlier
  period comes from day files (below), the trend compares whole days up to
  yesterday instead, and says so. A table lists each period compared and
  where its figures came from. Shipped changes,
  per-change figures and the title share are compared only over repositories
  that can be counted in every one of those periods, so they can differ from
  the figures at the top of the page.
- **The grid** has a column per day, or per hour when the period is shorter
  than two days.

Anything that can't be measured prints as `unknown`, never as 0.

### History

Claude Code deletes a chat's log 30 days after its last activity (its
`cleanupPeriodDays` setting, which burn reads). So that a page can still
compare with older periods, each `--recap` run saves one file per finished
day whose logs are still whole, in `$XDG_DATA_HOME/burn/history/<zone>/`
(by default `~/.local/share/burn/history/`), one folder per time zone. A day
file holds totals and counts only: tokens and cost per project, the wait
times in seconds, and per repository the number of changes, fix or revert
titles and commits without a merge record. A repository is named by a hash
of its path. No prompt, message text, change title, branch name or path is
saved. A day is a few kilobytes; the busiest seen so far was 9 KB. burn rewrites a day only when its
totals changed, and refuses to save inside a git repository.

Day files start on the day of the oldest log, so days before you used Claude
Code here stay unknown rather than counting as quiet days. An earlier period
is read from day files only when every one of its days has one; otherwise it
is left out, and the page says how many were. Delete the folder to start
over.

## How costs are calculated

Claude Code logs one JSONL line per content block of an assistant message
and repeats the message's `usage` on each line; while a reply streams, an
early line can carry a partial `output_tokens`. burn counts each message
once, keyed on `message.id` + `requestId`, keeping the largest value of each
field across its lines. When a session is resumed or forked, Claude Code
copies its history into a new file; a message found in several files is
counted once, in the earliest session. Each message is priced in five
buckets:

| Bucket | Field in log | Rate |
|---|---|---|
| Fresh input | `input_tokens` | `input` |
| Cache write, 5 min | `cache_creation.ephemeral_5m_input_tokens` | `cache_write` |
| Cache write, 1 hour | `cache_creation.ephemeral_1h_input_tokens` | `cache_write_1h` |
| Cache read | `cache_read_input_tokens` | `cache_read` |
| Output | `output_tokens` | `output` |

Three official modifiers apply when the log shows them:

- **Long prompts.** Claude Haiku 5.5 bills every bucket at higher rates when
  the prompt (input + cache reads + cache writes) is over 100,000 tokens
  (`long_prompt` in the entry).
- **Fast mode.** `usage.speed == "fast"` multiplies by the entry's
  `fast_multiplier`.
- **US-only inference.** `usage.inference_geo == "us"` multiplies by
  `_modifiers.inference_geo_us` (1.1).

Every turn is attributed to the UTC day it happened and to the model that
produced it, so a session that runs past midnight is split correctly.

There is **no fallback rate**. A model missing from the table, an entry
without a rate the message needs (for example `cache_write_1h`), or fast
mode on a model with no `fast_multiplier` makes that message *unpriced*: its
tokens are counted, a one-time warning goes to stderr, and every figure that
leaves them out says how many. A dollar figure is never silently wrong. The
pseudo-model `<synthetic>` that Claude Code logs for local turns is
zero-cost.

### Known gap

Claude Code also logs its own running cost per session (`cost-state`). Over
the 30 days before 2026-12-20, 328 of 855 comparable sessions matched burn to
the cent. In 517 burn was lower, by 3.2% in total; in the other 10 Claude
Code's own figure was lower, mostly in long-lived sessions. The rates agree
(within 0.2% on the same tokens). The missing part is tokens, mostly fresh
input, that never appear in the transcript. The likely cause, not confirmed,
is calls Claude Code makes without logging them. Treat burn's totals as
slightly low.

## Updating prices

Rates live in `burn_cli/pricing.json` ($ per million tokens). Every entry
records its `source`, and `_sources` records where and when each source was
read.

```bash
./update-pricing            # official page, diff, confirm, then check the logs
./update-pricing --litellm  # also fill models the official page does not list
```

1. **Official rates first.** The script reads Anthropic's pricing page
   (<https://platform.claude.com/docs/en/about-claude/pricing>, as Markdown):
   input, output, 5-minute and 1-hour cache writes and cache reads for every
   model, plus the Haiku long-prompt tier, fast-mode and US-inference
   multipliers. These replace any other entry for the same model. If the page
   format is not recognised, the script stops and writes nothing.
2. **Third-party table, optional.** With `--litellm` it also reads LiteLLM's
   price table at a commit pinned on a recorded date (`LITELLM_COMMIT`,
   `LITELLM_COMMIT_DATE` in the script; `--litellm-ref` to choose another).
   It only adds models the official page does not list and never overrides
   an official or `"source": "manual"` entry.
3. **Review.** Only rate changes are listed; unchanged entries are one count
   line. Dated aliases (`claude-x-20250101`) that would shadow an official
   base entry are removed. You are asked before anything is written
   (`--yes` to skip; off a TTY it refuses without `--yes`). Nothing is
   written when no rate changed.
4. **Log check.** It then scans `~/.claude/projects` (`--logs`, `--days 30`)
   and exits **3** with an `ERROR` line if a model seen there is still
   unpriced. Add that entry by hand (`"source": "manual"`) or try
   `--litellm`.

Exit codes: 0 ok, 1 fetch or parse error, 2 declined, 3 unpriced models
remain. `--official-file PATH` reads a saved copy of the page instead of
fetching it.

### Subagents

Subagent transcripts (`<project>/<session-id>/subagents/agent-*.jsonl`) are
rolled into the parent session by default. `--split-subagents` lists them as
their own rows, prefixed `↳`.

### Task ids

A task id is taken from branch names of the form
`feat|fix|docs|chore|refactor/<id>-slug`, where `<id>` is a word, a hyphen
and a segment containing a digit (`ABC-123`, `gitops-szr45`). Override the
regex (first capture group = id) with `task_id_pattern` in the config file.

## Config file

`~/.config/burn/config.json` (or `--config PATH`) is optional:

```json
{
  "project_map": [
    { "pattern": "^org/(.*)-feature-.*$", "replace": "org/\\1" }
  ],
  "task_id_pattern": "^[a-z]+/([A-Z]+-\\d+)"
}
```

`project_map` rules are regexes applied to the derived project name
(`<parent-dir>/<repo>`); the first rule that changes the name wins. Claude
Code's `.claude/worktrees/<name>` directories and sibling worktrees named
`<repo>-<id>-wt` are folded into their parent project automatically.

A repository nested inside another one (its own `.git`, for example
`workspace/flutter`) is its own project, and its worktrees fold into it. To
report it under the outer repository, add a rule such as
`{"pattern": "^workspace/flutter$", "replace": "git/workspace"}`.

## JSON output

`--json` prints one object: `pricing` (source and date of the rates),
`unpriced_models` (non-empty means every cost is a lower bound; each bucket
has `unpriced_tokens`), `today` (cost, unpriced tokens, burn rate,
projection, budget status), `cache`, and arrays `sessions`, `projects`,
`days`, `models`, `tasks`, all restricted to the active window. `first_task`
is included only with `--tasks`; `--redact` applies to JSON too.

## Colour and streams

Colours are disabled when stdout is not a TTY or `NO_COLOR` is set
([no-color.org](https://no-color.org)). The dashboard and the JSON report are
written to stdout only; warnings go to stderr.

## Data source and privacy

Session logs live at `~/.claude/projects/<project-slug>/<session-id>.jsonl`.
burn reads metadata fields only (`timestamp`, `usage`, `model`, `cwd`,
`gitBranch`, message and request ids) plus, when `--tasks` is given, the first
user prompt. `--recap` also looks at how each user message begins, to tell what
you typed from what the app added, and runs read-only `git` commands in the
repositories named in the logs. It never shows message text or change titles.
It stores the day files described under [History](#history), and the page you
ask for with `--html`. Nothing is transmitted.

## Development

```bash
python3 -m unittest -q
```

Tests use hand-built synthetic fixtures in `tests/`. Never commit a real
session log.

## License

MIT — see [LICENSE](LICENSE).
