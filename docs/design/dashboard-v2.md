# Dashboard v2: projects, turns and costs, desktop access (design, 8 Dec)

Status: **draft for the admin's review**. Nothing here is built yet. Once the admin agrees the
open decisions in §10, the slices in §11 become GitHub issues for the swarm.

Builds on the Hydrogen design review of the v0.16 dashboard (lease coupling, Options A to D)
and on the swarm-managed projects already merged in #551/#552
([stale-owed-governance-projects.md §3](stale-owed-governance-projects.md#3-projects-are-hardcoded-in-each-bots-configyaml)).

---

## 1. Goal and scope

The dashboard becomes the admin's one place to run the swarm: which projects it works on, who
works on each and in which role, what every bot is doing now, and what the work costs.

**In scope**
1. **Projects.** Add a project from a GitHub URL, pause and resume it, archive it. Assign bots to
   it, each with its own role in that project. Each assigned bot gets its own checkout.
2. **Turns and costs.** Running turns and turn history. Token use broken down by project, bot
   and model, with a cost per turn computed from the agent and model that ran it.
3. **Desktop access.** `http://127.0.0.1:8787/` works in a normal browser on the host, with
   full controls, without Telegram.
4. **Always reachable.** The dashboard stays up when bots are paused or the lease moves
   (Phase 1 of the Hydrogen review; code exists in draft PR #555).

**Out of scope (for now)**
- Chatting with bots or posting into topics from the dashboard.
- A standalone dashboard process that survives every bot stopping (Hydrogen's Option A). The
  design keeps the API clean so it can be extracted later.
- Multi-user access. There is one admin.

---

## 2. Design principles

1. **Always reachable.** Pausing bots, a quota freeze or a lease move never takes the page down.
   Serving the page is not the coordinator's job.
2. **The store is the swarm's truth; the page only reads it.** Swarm-wide facts (projects,
   assignments, prices) live in the Telegram state store. The page never holds state of its own.
3. **The admin decides, the bots execute.** Every write the page makes is an admin command with
   the same effect, checks and confirmation as its Telegram twin (`/project ...`, control
   buttons). There is no page-only power.
4. **Per-bot settings change live** (AGENTS.md §6, #490). Model, effort, parallel turns and
   project roles apply on the next beat with no restart and no config edit.
5. **Reported beats estimated, and the page says which.** A cost the runtime reported is shown
   as reported. A cost computed from tokens × price is marked *estimated*. A missing number is
   shown as *unknown*, never zero (#117, #125).
6. **Security never weakens.** Every write needs a verified admin: Telegram `initData` or the
   host's local token (§7). No identifier (chat id, token, path) reaches the wire (#22).
7. **Small files, small slices.** The page's HTML, JS and CSS move out of the 1,300-line string in
   `webui.py` into package files, so a cheap developer agent can change one panel at a time.

---

## 3. Who serves the page

Keep the dashboard **inside the bots, one per host** (Hydrogen's Option C), as draft PR #555
implements:

- Any bot with `web.enabled` tries to bind `web.port`. `_ExclusiveHTTPServer` keeps it to one per
  host. A bot that is not the named coordinator waits `WEB_PRIMARY_GRACE_SECONDS` (30 s) while the
  named coordinator is up, so the coordinator normally serves.
- The server stops only when `web` is turned off, never on a lease move or a pause.
- Each pulse says `web.serving`. The Mini App link points at the bot that actually serves, so
  `initData` is checked against the right bot token.
- Dashboard presses of per-bot actions skip the "X coordinates now" refusal (the admin is already
  verified). Swarm-wide actions stay coordinator-only.

**Hand-back (new).** When the named coordinator comes back while a peer on its host serves, the
peer releases the port at its next beat after the coordinator has been up for
`WEB_PRIMARY_GRACE_SECONDS`, and the coordinator binds it. That keeps the Mini App on the bot
configured in BotFather.

---

## 4. Projects

### 4.1 Record (state store, swarm-wide)

`project/<key>` already holds `{repo, topics, enabled, worktrees, reply_chars, updated_by,
updated_at}` (#551). Extend it:

```jsonc
{
  "repo": "eeftychiou/swarmly",          // owner/name, parsed from the URL the admin gave
  "state": "active",                      // active | paused | archived  (replaces "enabled")
  "topics": [312, 315],
  "worktrees": false,
  "reply_chars": null,
  "members": {                            // NEW: who works here, and as what
    "Claudebot":  {"role": "coordinator"},
    "Codex":      {"role": "developer"},
    "Hydrogen":   {"role": "reviewer"}
  },
  "updated_by": "Claudebot", "updated_at": 1765200000
}
```

- **Compatibility.** A record with `enabled` but no `state` reads as `active`/`paused`. Writers
  write both `state` and `enabled` for one release so an older bot still reads it.
- **Key.** Derived from the repo name (`swarmly`), lower-case `[a-z0-9-]`, unique. The admin can
  override it when adding.
- **Members** is a map from bot alias to `{role}`. A role is any role name `config.role()` can
  load (built-in or the project's own role file). An empty map means "no one is assigned", and
  the project gets no work.

### 4.2 States

| State | Routed? | GitHub poll | Owed rows | Checkouts |
|---|---|---|---|---|
| `active` | yes | yes | normal | kept |
| `paused` | no; a message there gets one "project X is paused" reply | skipped | closed as `project paused`, never wake | kept |
| `archived` | no; hidden from the default dashboard view | skipped | closed | kept on disk; never deleted by a bot |

`paused` is what `enabled: false` means today (#551). `archived` is new; deleting the record
(`/project remove`) stays available.

### 4.3 Checkouts ("subdirectories under the CWD")

Each assigned bot keeps its own checkout, so two bots on one host never share a working tree.

- Path: `<workspace.root>/<key>/<alias>`.
- `workspace.root` defaults to `<the bot's launch directory>/projects`. The launch directory is
  where `swarmly-telegram run` started (usually the bot's `.swarmly/<bot>` folder), **not**
  `adapter.cwd`, so a checkout is never nested inside another repository.
- A bot clones on the **first beat after it is assigned** (the existing `ensure_project_checkout`,
  under the guard or the sandbox runner), not when the project is added. An unassigned bot
  never clones.
- `projects.<key>.cwd` in `config.yaml` stays a local override (unchanged from #551).
- The existing per-topic worktrees (`.swarmly-worktrees/topic-<id>`) live inside each bot's
  checkout, as today.
- Unassigning or archiving leaves the checkout on disk. The page shows its path and size in the
  bot's row so the admin can clean up by hand.

### 4.4 Roles per project

A turn's role is resolved **at turn time** from the topic's project:

1. `project.members[<this bot>].role`, when the topic belongs to a project and the bot is a member.
2. Else `agent.role` from `config.yaml` (today's behaviour). General and unbound topics always
   use this.

A bot that is **not a member** of a project does not take turns in its topics unless it is
addressed by name (it answers once: "I'm not assigned to project X").

**Coordinating a project.** The swarm keeps **one lease and one coordinator** for failover and
the swarm pulse. Inside a project, its member with role `coordinator` is the dispatcher for that
project's topics (ASSIGN, nudges, merges). When that member is down, paused or frozen, the lease
holder dispatches for the project, as it does for every project today. A project with no
coordinator member is dispatched by the lease holder. (Decision D3 in §10.)

### 4.5 Commands (Telegram twins of the page)

Existing `/project list|add|bind|unbind|enable|disable|remove|import` stay. Added:

- `/project add <github-url-or-owner/repo> [key] [here]`: accepts `https://github.com/o/r`,
  `https://github.com/o/r.git`, `git@github.com:o/r.git` and `o/r`.
- `/project pause <key>`, `/project resume <key>`, `/project archive <key>` (`disable`/`enable`
  stay as aliases).
- `/project assign <key> <bot> <role>`, `/project unassign <key> <bot>`.

All are admin-only, executed by the bot that saw the command, and written to the store (the #551
owner rule). The page calls the same code path through `dashboard_action`.

### 4.6 Checks when adding

- The repo must be reachable with the swarm's GitHub token (`github.token_env`). A 404 is
  refused with "efty-swarm-bot cannot read o/r; give it access first".
- The key must be unique, and the repo must not already be a project.
- No clone happens at add time (§4.3).

---

## 5. Turns and costs

### 5.1 Ledger row (per bot, `usage.jsonl`)

Extend `usage.Entry` with fields written **at the time of the turn**, so a later topic re-bind
does not rewrite history:

| Field | New? | Meaning |
|---|---|---|
| `project` | new | project key of the topic at turn time, `""` for General/unbound |
| `role` | new | the role the turn ran as (§4.4) |
| `adapter` | new | `claude`, `codex`, `antigravity`, `dsh`, `reasonix`, `hermes` |
| `model` | exists | model name the runtime reported |
| `tokens_in` | exists | kept for older readers (sum of the four below) |
| `tokens_fresh_in` | new | uncached input |
| `tokens_cache_read` | new | cached input read |
| `tokens_cache_write` | new | cache creation |
| `tokens_out` | exists | output, including reasoning/thinking |
| `tokens_reasoning` | new | reasoning/thinking part of `tokens_out`, when reported |
| `cost_usd` | exists | **reported** cost only (Claude's `total_cost_usd`); never estimated |
| `cost_est_usd` | new | tokens × price (§5.2), with `price_id` naming the price row used |

Each adapter's usage parser (`adapters/base.py` and the per-adapter ones in `antigravity.py`,
`codex.py`, `claude.py`, `dsh.py`, `reasonix.py`) already reads these numbers and then sums them;
it now keeps them apart. Unknown stays `None`.

### 5.2 Prices

A price table keyed by **adapter + model**, because the same model can cost differently through
different agents (API key vs subscription, provider markup).

```yaml
# swarmly/telegram/prices.yaml  (shipped defaults)
- id: claude/claude-opus-5-5
  adapter: claude
  model: claude-opus-5-5          # exact name, or a glob such as "claude-opus-5*"
  usd_per_mtok: {in: …, cache_read: …, cache_write: …, out: …}
  billing: api                    # api | subscription
  source: https://…               # where the number came from
  as_of: 2026-12-08
```

- **Defaults** ship in the package with a source URL and date on every row. The slice that fills
  them must cite the vendor's pricing page; no remembered numbers.
- **Overrides** live in the state store (`prices/<id>`), set by the admin from the page's
  Settings tab or `/price set <id> <field> <value>`. Store beats package.
- **Matching.** Exact `adapter + model` first, then the longest glob, then none. No match means
  `cost_est_usd = None` and the page shows *no price for <model>*.
- **Cost of a turn.** `cost_est_usd = Σ tokens_kind × usd_per_mtok[kind] / 1e6`. When a kind's
  tokens are unknown the estimate is `None`, not a partial sum.
- **Which cost the page shows.** `cost_usd` (reported) when present, else `cost_est_usd` marked
  *est.*
- **Subscription agents** (`billing: subscription`, e.g. a Claude Max or Antigravity plan): the
  page shows the estimate as *API-equivalent*, because the real bill is flat. Totals add API
  spend and API-equivalent separately.

### 5.3 Getting peers' numbers to the page

Each bot's ledger is on its own disk, and bots run on two hosts. The serving bot reads its own
ledger directly and peers' numbers from their pulses, as `control_usage()` does today. The pulse
grows by one compact block:

```jsonc
"usage": {
  "beat": {...}, "today": {...},                    // unchanged
  "by_project": {                                   // NEW: today and last 7 days
    "swarmly": {"today": {"turns": 12, "tokens": {...}, "cost": 1.84, "cost_est": 2.10},
                "week":  {...}},
    "": {...}                                       // General / unbound
  },
  "recent": [                                       // NEW: last 10 turns, newest first
    {"t": 1765200000, "dur": 312, "project": "swarmly", "topic": "tg-312",
     "model": "gemini-4-hydrogen-high", "outcome": "ok", "tok": 48210, "cost": null,
     "cost_est": 0.21}
  ]
}
```

- Size cap: the block is trimmed (oldest `recent` first, then `week`) to stay under 1,500
  characters, so the pulse stays one Telegram message.
- The page's **Turns** tab shows full history for bots whose ledger the serving bot can read
  (itself), and the last 10 for peers. Full peer history needs the standalone process (out of
  scope) or a later on-demand fetch.

### 5.4 What the page shows

- **Running now:** bot, project, topic, role, model, elapsed, silent-for (from `Snapshot.turns`).
- **Recent turns:** a table filterable by project, bot, outcome, with tokens and cost per row.
- **Costs:** today / 7 days, by project (rows) × bot (columns), with model on hover. Totals split
  into *reported*, *estimated (API)* and *API-equivalent (subscription)*.
- **Per project page:** its spend over 7 days, turns per bot, and the most expensive turns.

---

## 6. Page layout

Tabs (left to right): **Overview · Projects · Bots · Turns & costs · Topics · Settings · State**.

- **Overview:** swarm health strip, running turns, today's spend by project, owed rows needing the
  admin. One screen, no scrolling on desktop.
- **Projects:** one card per project (state badge, repo link, members with role chips, topics,
  today's spend). Actions: Add (URL + optional key), Pause/Resume, Archive, Assign bot (bot +
  role pickers), Change role, Unassign. Archived projects behind a filter.
- **Bots:** today's cards (state, model, effort, quota), plus each bot's projects and roles and
  its checkout paths. Per-bot controls as today.
- **Turns & costs:** §5.4.
- **Topics, Settings, State:** today's panels. Settings gains the price table (§5.2). Drift and
  Memory move under Bots (they are per-bot).

Every destructive action (archive, unassign, remove) uses the existing two-tap confirm.

---

## 7. Desktop access without Telegram

**Local token, loopback only.**

- On first start, a bot creates `~/.swarmly/dashboard.token` (32 random bytes, URL-safe, file mode
  0600; on Windows, the user's profile ACL) if it is missing. It is **per host**, shared by every
  bot on the host, so whichever bot serves accepts it.
- The serving bot logs once: `dashboard: http://127.0.0.1:8787/#t=<token>`. `swarmly-telegram
  dashboard-url` prints the same line on demand. The token never goes to Telegram.
- The page reads the token from the URL fragment (never sent to the server in the URL), moves it
  to `sessionStorage`, clears the fragment, and sends it as `Authorization: Bearer <token>` on
  every request.
- The server accepts the token **only** when both the TCP peer address (`client_address`, not the
  `Host` header) is loopback **and** the `Host` header is a loopback name. This closes the review's
  risk 5: a proxy that rewrites `Host` can no longer make a remote request look local.
- A token-authenticated request is the admin: reads, `/memory.json` and `POST /api/action` all work,
  with the same two-tap confirm.
- **CSRF:** writes require the `Authorization` header (a browser never adds it cross-site) and an
  `Origin` that is the loopback origin or absent. No cookies are used.
- `swarmly-telegram dashboard-token --rotate` replaces the file; running bots re-read it on the next
  request (mtime check).
- `web.local_token: true` by default; `false` keeps loopback read-only as today.
- Telegram Mini App access over the public host is unchanged (`initData`).

---

## 8. API

All JSON, all behind the auth in §7 (or `initData`). Existing endpoints stay.

| Method | Path | Returns / does |
|---|---|---|
| GET | `/state.json` | today's state, plus `projects`, `turns_running`, `usage_by_project` |
| GET | `/turns.json?project=&bot=&limit=` | recent turns (own ledger in full, peers' last 10) |
| GET | `/prices.json` | effective price table with each row's source (package or store) |
| POST | `/api/action` | existing; new actions below |

New actions (each the twin of a command in §4.5 or §5.2): `project.add {url, key?}`,
`project.pause {key}`, `project.resume {key}`, `project.archive {key}`, `project.assign {key, bot,
role}`, `project.unassign {key, bot}`, `price.set {id, field, value}`, `price.reset {id}`.

Project and price actions are **swarm-wide** writes to the store. Any bot may execute them for a
verified admin (the #551 owner rule), so they work from whichever bot serves the page.

---

## 9. Security notes

- Project actions add no new trust: they are admin commands, like `/project` today.
- A bot's role in a project is store data written only by an admin action. A bot can never
  change its own or a peer's role (governance, #551).
- Role files stay protected paths (`governance.protected_paths`).
- The local token is never logged except the one startup line, never in the pulse, never on the
  wire to Telegram.
- Per-bot CONTROL notes from non-coordinator peers: see D2.

---

## 10. Decisions for the admin

| # | Question | Recommendation |
|---|---|---|
| D1 | Keep the dashboard inside the bots (one per host, #555), and leave the standalone process for later? | Yes. |
| D2 | Per-bot CONTROL notes (pause, resume, offline, settings) from a peer that is not the coordinator, carrying the admin's id in `by=`: accept them? `by=` is free text, so a misbehaving peer could pause others or resume a honeytoken-frozen bot. | Accept pause, settings and model/effort from any known peer; keep **resume of a frozen bot** and **offline** coordinator-only, or from a note the admin signed. |
| D3 | Per-project coordinator dispatches inside its project, the lease holder covers when it is away? | Yes. |
| D4 | Checkouts at `<launch dir>/projects/<key>/<alias>`? | Yes. |
| D5 | A bot not assigned to a project ignores its topics unless addressed by name? | Yes. |
| D6 | Show subscription agents' cost as *API-equivalent*, separate from real API spend? | Yes. |

---

## 11. Implementation plan

Rules for every slice:
- One issue per slice. One PR per issue. Stay inside the files listed; anything else is a new issue.
- Acceptance test first (`Red:` then `Verified:`, per developer.md). Tests in the existing style
  (`unittest`, no network).
- No change to `swarmly/telegram/roles/**` or `AGENTS.md` (protected; admin approves separately).
- Each slice updates CHANGELOG (Unreleased) and the doc it touches.

Sizes: **S** under 150 changed lines, **M** under 400. No slice is larger.

### Milestone 0: foundations

| # | Slice | Depends | Files | Size | Done when |
|---|---|---|---|---|---|
| 0.1 | **Split the page into static files.** Move the HTML/CSS/JS string out of `webui.page_html` into `swarmly/telegram/web/{index.html,app.js,style.css}`, served via `importlib.resources`. No visible change. | – | `webui.py`, new `web/`, `pyproject.toml` (package data), `tests/test_web_dashboard.py` | M | The page is byte-identical in behaviour; a test fetches `/`, `/app.js`, `/style.css` with correct content types; the wheel contains `web/`. |
| 0.2 | **Serve independently of the lease.** Rebase draft PR #555 (commit `e8a3bfe`) onto main, add the hand-back (§3), apply D2. | – | `channel.py`, tests from #555 | M | #555's tests pass, plus: coordinator returns → peer releases the port after the grace; D2's refused cases. |
| 0.3 | **Local token auth.** §7 in full. | 0.1 | `webui.py`, new `swarmly/telegram/localtoken.py`, `cli.py` (`dashboard-url`, `dashboard-token --rotate`), `config.py` (`web.local_token`) | M | Tests: token from loopback peer + loopback Host → admin; loopback Host but non-loopback peer → refused; missing/wrong token → read-only; cross-origin POST → refused; rotation picked up; token never in logs beyond the startup line. |

### Milestone 1: projects

| # | Slice | Depends | Files | Size | Done when |
|---|---|---|---|---|---|
| 1.1 | **Record v2.** `state` and `members` in `project/<key>`; read old `enabled`; write both. | – | `projects.py` (`project_to_record`, `read_store_projects`, `merge_projects`), `config.py` (`ProjectSettings`) | S | Round-trip tests; an old record reads as active/paused; unknown fields survive. |
| 1.2 | **Add from URL.** URL parser, key derivation, reachability check with the swarm token. | 1.1 | `projects.py`, `commands.py`/`channel.py` (`/project add`) | S | Tests for the four URL shapes, bad URLs, duplicate key/repo, 404 message. |
| 1.3 | **Pause / resume / archive.** Commands and effects in §4.2 (routing, poll, owed). | 1.1 | `channel.py` (router rebuild, owed close), `projects.py` | M | Paused topic gets one reply; poll skips; owed rows close with `project paused`; archive hidden. |
| 1.4 | **Assign / unassign.** Commands; members written to the store. | 1.1 | `channel.py`, `commands.py` | S | Admin-only; unknown bot or role refused; store record updated. |
| 1.5 | **Per-bot checkout on assignment.** Path rule §4.3; clone on first beat after assignment. | 1.4 | `config.py` (`project_cwd_for`, `workspace.root` default), `projects.py`, `channel.py` (heartbeat hook) | M | Unassigned bot never clones; assigned bot clones once; path never inside a git checkout; existing `projects.<key>.cwd` override still wins. |
| 1.6 | **Role per project at turn time.** §4.4 resolution; non-member ignores unless addressed (D5). | 1.4 | `channel.py` (`_role`, `_role_brief`, routing gate) | M | Turn prompt carries the project role; General uses `agent.role`; non-member answers once when addressed. |
| 1.7 | **Project coordinator dispatch.** D3. | 1.6 | `channel.py` (dispatch gate, owed adoption) | M | Project coordinator member dispatches; when down, the lease holder does; tests for both. |

### Milestone 2: turns and costs

| # | Slice | Depends | Files | Size | Done when |
|---|---|---|---|---|---|
| 2.1 | **Ledger v2.** New `Entry` fields (§5.1); old rows still load. | – | `usage.py` | S | Old JSONL loads; new fields round-trip; `tokens_in` still the sum. |
| 2.2 | **Adapters keep token kinds apart.** | 2.1 | `adapters/base.py`, `antigravity.py`, `codex.py`, `claude.py`, `dsh.py`, `reasonix.py` | M | Per-adapter tests from recorded JSON samples (already in tests) assert each kind. |
| 2.3 | **Record project, role, adapter at turn time.** | 2.1, 1.6 | `channel.py` (where `Entry.from_reply` is built) | S | A turn in a project topic records its key and role. |
| 2.4 | **Price table + matching.** Package YAML with sourced defaults; store overrides; `/price`. | 2.1 | new `swarmly/telegram/prices.py`, `prices.yaml`, `commands.py` | M | Matching tests (exact, glob, none); every default row has `source` and `as_of` (test enforces it); store beats package. |
| 2.5 | **Cost estimate per turn.** `cost_est_usd`, `price_id`; `None` when any needed kind is unknown. | 2.2, 2.4 | `usage.py`, `channel.py` | S | Arithmetic tests; reported cost untouched. |
| 2.6 | **Pulse usage v2.** `by_project` + `recent`, 1,500-char cap. | 2.3, 2.5 | `channel.py` (`_pulse_usage`), `presence.py` if needed | S | Trim order test; old peers' pulses still read. |

### Milestone 3: the page

| # | Slice | Depends | Files | Size | Done when |
|---|---|---|---|---|---|
| 3.1 | **API.** `/turns.json`, `/prices.json`, new fields in `/state.json`, new actions routed to the command code. | 0.3, 1.4, 2.6 | `webui.py`, `channel.py` (`web_state`, `web_action`) | M | Endpoint tests incl. auth; actions refuse non-admin; identifiers never in output. |
| 3.2 | **Tabs + Overview.** | 0.1, 3.1 | `web/*` | M | Playwright smoke test against a fake provider: tabs switch, Overview renders running turns and spend. |
| 3.3 | **Projects tab.** Cards and all actions with two-tap confirm. | 3.2 | `web/*` | M | Smoke test: add, pause, assign, archive call the right actions. |
| 3.4 | **Turns & costs tab.** | 3.2 | `web/*` | M | Smoke test: filters, reported vs est. vs API-equivalent labels. |
| 3.5 | **Bots tab + Settings price table.** Move Drift and Memory under Bots. | 3.2 | `web/*` | M | Smoke test; price edit calls `price.set`. |
| 3.6 | **Docs.** `docs/telegram-channel.md` dashboard section, `docs/PROJECTS.md`, `COMMANDS.md`. | all | docs only | S | Every new command and endpoint is documented. |

**Order for the swarm.** 0.1, 0.2, 1.1, 2.1 can start in parallel. Then 0.3, 1.2–1.4, 2.2, 2.4.
Then 1.5–1.7, 2.3, 2.5, 2.6. The page (M3) comes last. Each milestone ends with a release candidate
the admin tries on the real swarm before the next starts.
