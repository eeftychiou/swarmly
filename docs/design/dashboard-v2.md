# Dashboard v2: projects, turns and costs, desktop access (design, rev 2, 8 Dec)

Status: **draft for the admin's review**. Nothing here is built yet. Rev 2 folds in the admin's
answers to rev 1's decisions D1 to D6 and splits the plan into phases with exit gates (§12).

Builds on the Hydrogen design review of the v0.16 dashboard (lease coupling, Options A to D),
the swarm-managed projects merged in #551/#552
([stale-owed-governance-projects.md §3](stale-owed-governance-projects.md#3-projects-are-hardcoded-in-each-bots-configyaml)),
and the honeytoken stop ([HONEYTOKENS.md](../HONEYTOKENS.md)).

---

## 1. Goal and scope

The dashboard becomes the admin's one place to run the swarm: which projects it works on, who
works on each and in which role, what every bot is doing now, and what the work costs. It must be
reachable whatever state the bots are in.

**In scope**
1. **Always reachable.** The page stays up when the coordinator, or every bot, is offline (§3).
2. **Safe control.** Who may command a bot, and above all who may lift a security stop (§4).
3. **Projects.** Add from a GitHub URL; active, paused, archived; bots assigned per project with
   a role per project; one checkout per bot (§5).
4. **Per-project coordination.** Each project has its own coordinator with its own context; bots
   outside a project ignore it at the transport, at zero tokens (§6).
5. **Turns and costs.** Running turns, turn history, tokens and money by project, bot and model,
   for both subscription and pay-per-token agents, with prices the admin can change (§7).
6. **Desktop access.** `http://127.0.0.1:8787/` works in a normal browser on the host (§9).

**Out of scope (for now):** chatting with bots from the page; multi-user access.

---

## 2. Design principles

1. **Always reachable.** No worker bot's state (paused, frozen, offline, coordinating or not)
   decides whether the page is up.
2. **Authority comes from who Telegram says sent a message, never from what the message says.**
   A `by=` field, a name in the text, or a claim of being the coordinator is data. The sender's
   Telegram user id, which Telegram itself sets, is the only identity.
3. **A security stop is lifted by the human, on Telegram, and nowhere else.** Not by a bot, not by
   the page, not by anything that runs on a host an agent might have escaped to.
4. **The store is the swarm's truth; the page only reads it.** Projects, assignments, roles,
   leases and prices live in the Telegram state store.
5. **The admin decides, the bots execute.** Every write the page makes is an admin command with
   the same effect and checks as its Telegram twin. There is no page-only power.
6. **The transport decides who works, before any model runs.** Routing, membership and
   quarantine are decided in code, at zero tokens.
7. **Reported beats estimated, and the page says which.** Missing numbers show as *unknown*,
   never zero (#117, #125). Prices are data with a source and a date, never constants in code.
8. **Per-bot settings change live** (AGENTS.md §6, #490).
9. **Small files, small slices,** so cheap developer agents can each change one thing.

---

## 3. Who serves the page (D1)

### 3.1 What went wrong

The page is served by the coordinator only. When the coordinator went offline (and when every
Windows bot was paused) nothing served it. Draft PR #555 lets any bot on the host serve, which
fixes "coordinator offline" but not "every bot on the host offline", and the Mini App still
depends on which bot happens to serve, because Telegram signs `initData` with one bot's token.

### 3.2 Options

| | Option | Survives coordinator offline | Survives every worker offline | Mini App stable | Control authority | Effort |
|---|---|---|---|---|---|---|
| A | Coordinator serves (today) | no | no | no | coordinator | – |
| B | Any worker on the host serves (#555) | yes | no | no (follows the server) | needs "any peer" trust (the D2 problem) | S |
| C | **Standalone desk service** with its own Telegram bot, no agent | yes | yes | yes (one token, forever) | one known, agent-free identity | M–L |
| D | C, with B as a fallback when the desk is down | yes | yes, while either runs | yes, while the desk runs | desk; fallback is read-only | L |
| E | Hosted in the cloud (a worker reading Telegram) | yes | yes | yes | as C | L, plus hosting and a second place for secrets |

### 3.3 Proposal: C, the desk, with a read-only fallback

**The desk** is a new long-running service, `swarmly-telegram desk --config desk.yaml`:

- **Its own Telegram bot** (e.g. `@SwarmDeskBot`), a member of the group, privacy mode off so it
  sees machine lines. It runs **no agent CLI and no model**, so it has nothing to escape from.
  Its token is the one BotFather's Mini App is wired to, so `initData` never changes.
- **Reads** everything the page needs from Telegram, the way a worker does: the pinned state
  snapshot plus the op log (`state_link`, read-only mode, #477 rebuild-from-pin on start), the
  peers' pulses (Telegram `STATUS PULSE` lines, or `refs/pulse/*` when a bus is on), and per-turn
  usage rows carried in pulses (§7.4). It keeps its own durable ledger of every bot's turns.
- **Writes** nothing to the store except what an admin action asks for (§10), and sends CONTROL
  notes as itself. Peers recognise it by its Telegram user id (`desk.user_id` in each worker's
  config), not by anything it writes (§4).
- **Runs as a service** with automatic restart: a Windows scheduled task or NSSM service, a
  systemd unit on Linux. `swarmly-telegram desk install` writes the unit.
- **Placement:** on the host with the fewest agents, **under its own OS user**, so an agent that
  escapes its sandbox as the bots' user cannot read the desk's token. Tailscale Funnel points at
  it wherever it runs.
- **Health:** the desk posts its own pulse; workers show "desk: down since …" on the pinned card
  when it stops, so the admin learns it from Telegram.

**Fallback (B, reduced):** when no desk pulse has been seen for 3 minutes, the named coordinator,
or failing that any worker on a host with `web.enabled`, serves the same page **read-only**
on `web.port`. It never accepts writes, so it needs none of the "any peer may command" trust that
made #555 risky. The page shows a banner: "Desk is down: read-only view from <bot>". When the
desk returns, the fallback releases the port.

Why not B alone: it keeps the Mini App tied to whichever bot serves, and it needs every peer to be
trusted to command every other peer, which D2 rules out. Why not E: a second place holding the
bot token and a second deploy target, for no gain over C.

#555's code is reused for the fallback's "serve whatever the lease" part; its write-path changes
(per-bot actions from any peer) are dropped.

---

## 4. Control authority and quarantine (D2)

### 4.1 The problem, and a hole found today

Every bot in the group is a Telegram admin, so "group admin" proves nothing. CONTROL notes carry
`by=<admin id>` as free text. Rev 1's idea of accepting per-bot notes from any peer would let a bot
that escaped its sandbox, or tripped a honeytoken, ask a peer to resume it.

**Existing hole on `main`:** a typed `/resume@Bot` from a peer is already refused for a honeytoken
stop (`_handle_freeze_status` checks `event.author_id`), but a dashboard `bot.resume` arrives as a
CONTROL note from the coordinator and calls `_resume_self()` with `named=True`, which **does** lift
a honeytoken stop (`channel.py`, `apply_control_note` → `_run_control_now("bot.resume")`). So
today the coordinator bot, or anything that can post as it, can unfreeze a honeytoken stop. Phase 1
closes this first.

### 4.2 The rule: tiers of actions, authority by Telegram sender id

| Tier | Actions | Accepted from |
|---|---|---|
| 0, stop | pause, stop turn, freeze, offline | the admin; the desk; the coordinator; any known peer (stopping is the safe direction) |
| 1, tune | model, effort, parallel turns, other live settings, project role | the admin; the desk |
| 2, restart | resume from a **pause or quota** freeze, restart | the admin; the desk |
| 3, release | lift a **security** stop (honeytoken, guard violation, quarantine) | **only the admin's own Telegram account**, with a fresh code (§4.4) |

- "The admin" means a message or button press whose Telegram `from.id` equals `admin_user_id`.
  Messages that carry `sender_chat` (anonymous admin, or posted as the group or a channel) never
  count as the admin.
- "The desk" means a message whose `from.id` equals the configured `desk.user_id`. Tiers 0 to 2
  only.
- The coordinator keeps tier 0 only. It no longer relays the admin's presses: the desk does.
- `by=` stays in notes for the record, and is checked as well, but never grants anything by itself.

### 4.3 Quarantine: peers isolate a stopped bot, whatever it does

A honeytoken stop today relies on the stopped bot's own transport honouring its freeze. A bot whose
host was compromised may not. So the stop becomes swarm-wide:

- When a bot trips a honeytoken, or a peer refuses a message carrying one (`_honeytoken_inbound`),
  the bot that saw it writes `quarantine/<alias>` to the store: `{since, reason, seen_by}`. Any
  bot may write it; nobody but tier 3 may clear it.
- Every transport, **in code before routing**, then ignores the quarantined bot: its messages, its
  CONTROL notes, its STATE writes, its lease claims, its ASSIGN lines and its PR verdicts. Its
  owed rows are reassigned by the coordinator.
- The pinned card and the page show it in red, with the reason and the time.
- **Same-host caution:** an agent that escaped on a host can read every bot token on that host.
  `security.quarantine_host: true` (config-only) quarantines every bot whose pulse names the same
  host. Off by default; recommended on.

### 4.4 Lifting a quarantine

1. The quarantined bot's transport (or, if it is silent, the desk) posts a release card: reason,
   time, and a 6-digit one-time code, valid 10 minutes.
2. The admin types `/release@<bot> <code>` in Telegram, from their own account. No button: a typed
   command with a code that only appeared in the chat proves a person read it.
3. Every peer checks `from.id == admin_user_id` and the code against the card itself, then clears
   `quarantine/<alias>` in its own view. The quarantined bot unfreezes only when it sees the same.
4. The page shows "Release in Telegram" with a link to the card. It has no release button, and
   the local token (§9) cannot release, because both live on hosts an agent might reach.

---

## 5. Projects

### 5.1 Record (state store, swarm-wide)

`project/<key>` already holds `{repo, topics, enabled, worktrees, reply_chars, updated_by,
updated_at}` (#551). Extend it:

```jsonc
{
  "repo": "eeftychiou/swarmly",          // owner/name, parsed from the URL the admin gave
  "state": "active",                      // active | paused | archived  (replaces "enabled")
  "topics": [312, 315],
  "worktrees": false,
  "reply_chars": null,
  "members": {
    "Claudebot": {"role": "coordinator"},
    "Codex":     {"role": "developer"},
    "Hydrogen":  {"role": "reviewer"},
    "Reasonix":  {"role": "developer", "backup_coordinator": true}
  },
  "updated_by": "SwarmDesk", "updated_at": 1765200000
}
```

- **Compatibility.** A record with `enabled` but no `state` reads as active or paused. Writers
  write both for one release.
- **Key.** From the repo name, lower-case `[a-z0-9-]`, unique; the admin may override it.
- **Members:** alias → `{role, backup_coordinator?}`. A role is any role `config.role()` can load.
  Exactly one member may be `coordinator`; at most one may be `backup_coordinator`.

### 5.2 States

| State | Routed? | GitHub poll | Owed rows | Checkouts |
|---|---|---|---|---|
| `active` | yes | yes | normal | kept |
| `paused` | no; one transport reply "project X is paused" | skipped | closed `project paused`, never wake | kept |
| `archived` | no; hidden from the default view | skipped | closed | kept on disk, never deleted by a bot |

### 5.3 Checkouts (D4, agreed)

- Path: `<workspace.root>/<key>/<alias>`. `workspace.root` defaults to `<launch dir>/projects`,
  never inside a git checkout.
- A bot clones on the first beat after it is assigned, never at add time. An unassigned bot never
  clones. `projects.<key>.cwd` stays a local override.
- Unassigning or archiving leaves the checkout; the page shows its path and size.

### 5.4 Commands (Telegram twins of the page)

Existing `/project list|add|bind|unbind|enable|disable|remove|import` stay. Added: `/project add
<github-url|owner/repo> [key] [here]` (accepts `https://github.com/o/r`, `.git`, `git@github.com:o/r.git`,
`o/r`), `/project pause|resume|archive <key>`, `/project assign <key> <bot> <role> [backup]`,
`/project unassign <key> <bot>`. Admin only, any topic. Adding checks the swarm's GitHub token can
read the repo (a 404 names the account that needs access) and that key and repo are new.

---

## 6. Per-project coordination (D3, D5)

### 6.1 One coordinator per project, with its own context

- **Project lease.** `lease/<key>` in the store, same mechanics as today's swarm lease (term, TTL,
  renew on beat), but only members may hold it: the `coordinator` member normally, the
  `backup_coordinator` when the coordinator is down, paused, frozen or quarantined past the TTL.
  With neither available the project's work waits, and the pinned card and page say "project X has
  no coordinator". The swarm coordinator does **not** step into a project it is not a member of.
- **The swarm lease stays** for swarm-wide duties only: the pinned card, General, store
  compaction, cross-project notices. It no longer dispatches project work.
- **Context.** The project coordinator's sessions are per topic, as today. In addition the
  transport prepends a short **project brief** to its turns in the project's topics, built in code
  from the store: repo, state, members and roles, open tracking issues and owed rows for the
  project. Capped at 1,500 characters, refreshed only when it changes (session-cached), so it costs
  a few hundred tokens once per session, not per turn. Project memory (`lessons`) is kept per
  project, not per bot.
- **Hand-over.** When the lease moves to the backup, the transport posts the brief plus the last
  round state into the topic so the backup starts with the same context.
- Routing's `Facts.coordinator` becomes the **project** lease holder for a project's topics.

### 6.2 Non-members ignore a project, in the transport (D5, confirmed)

Checked in code: routing is already a pure transport decision taken before any adapter runs
(`swarmly/telegram/routing.py`, `decide(facts, message)`), and the paused-project check already
drops a message before a turn (`router.disabled_project_for`, `channel.py`). So:

- `Facts` gains `members: FrozenSet[str]` for the topic's project (empty for General and unbound).
- `decide()` gains one rule ahead of the others: **if the topic belongs to a project and this bot
  is not a member, `IGNORE`**, whoever wrote the message (peer bot, coordinator or `ASSIGN:`).
  No turn, no reply, no notice, zero tokens.
- One exception: the **admin** naming a non-member gets a single transport line (no model): "I'm
  not assigned to project X. `/project assign X <bot> <role>` adds me." Rate-limited to once per
  topic per hour.
- The bot still receives the Telegram update (Telegram delivers every group message to every bot
  with privacy mode off); it is dropped on arrival. Membership is also enforced for owed rows,
  WAIT lines and the GitHub poll: a non-member never adopts or wakes on the project's items.

---

## 7. Turns and costs (D6)

### 7.1 Two billing modes, shown differently

Today Antigravity, Claude and Codex bots run on **subscriptions**; DeepSeek Harness and Reasonix
bots pay **per token**. One number cannot honestly describe both.

| | Pay per token (`metered`) | Subscription (`plan`) |
|---|---|---|
| Real money | tokens × the price in force at that time | the plan's monthly fee, fixed |
| Headline on the page | **Spend** in USD | **Plan use**: share of the plan's limit used, from the runtime's quota report where available |
| Per project | sum of its turns' cost | the month's fee **allocated** by each project's share of that account's tokens |
| Secondary | – | **API-equivalent** (what the same tokens would cost metered), labelled as such, never added to spend |

Totals on the page: **Spend** (metered, real), **Plan fees** (allocated, real), and
**API-equivalent** (subscription value, not money spent), always in separate columns.

### 7.2 Ledger row (per bot, `usage.jsonl`)

Extend `usage.Entry`, written at the time of the turn:

| Field | New? | Meaning |
|---|---|---|
| `project`, `role` | new | project key and role at turn time (`""` for General) |
| `adapter`, `account` | new | adapter type, and the billing account (§7.3) |
| `model` | exists | as reported |
| `tokens_fresh_in`, `tokens_cache_read`, `tokens_cache_write`, `tokens_out`, `tokens_reasoning` | new (split) | kept apart; `tokens_in` stays as their sum for older readers |
| `cost_usd` | exists | **reported** cost only |
| `cost_est_usd`, `price_id` | new | computed (§7.3), with the price row used |

Adapters already parse these numbers and then sum them; they keep them apart instead
(`adapters/base.py`, `antigravity.py`, `codex.py`, `claude.py`, `dsh.py`, `reasonix.py`).

### 7.3 The price book

Prices change (DeepSeek, for example, publishes peak and off-peak rates by UTC hour and changes
them without notice), so prices are **data with history**, kept in the store and edited by the
admin.

```yaml
accounts:                       # who pays, and how
  claude-max:   {billing: plan,    fee_usd_month: …, bots: [Claudebot]}
  chatgpt-pro:  {billing: plan,    fee_usd_month: …, bots: [Codex]}
  google-ultra: {billing: plan,    fee_usd_month: …, bots: [Antigravity, Hydrogen]}
  deepseek-api: {billing: metered, bots: [Reasonix, DeepSeek]}

prices:                         # per adapter + model; history kept, never overwritten
  - id: dsh/deepseek-v4-pro
    adapter: dsh
    model: deepseek-v4-pro      # exact, or a glob
    valid_from: 2026-12-01      # a new row with a later date supersedes; old turns keep old prices
    usd_per_mtok: {in: …, cache_read: …, cache_write: …, out: …}
    windows:                    # optional time-of-day pricing, UTC
      - {name: peak, days: Mon-Fri, hours: ["01:00-04:00", "06:00-10:00"], multiplier: 1.0}
      - {name: off-peak, default: true, multiplier: 0.5}
    source: https://api-docs.deepseek.com/quick_start/pricing
    as_of: 2026-12-08
```

- **Where it lives.** `accounts/<id>` and `prices/<id>@<valid_from>` in the store. Fees and
  prices are not secrets, so they may be edited from the page and from `/price` and `/account`
  commands (admin only).
- **Matching** a turn: the account from the bot; the price row by adapter + model (exact, then
  longest glob), the latest `valid_from` not after the turn's start; the window by the turn's start
  time. No match: `cost_est_usd = None`, and the page shows "no price for <model>".
- **Computation:** `Σ tokens_kind × usd_per_mtok[kind] × window.multiplier / 1e6`. Unknown tokens of
  a needed kind make the estimate `None`, not a partial sum.
- **Updating prices.** Shipped defaults come with `source` and `as_of` on every row. On demand
  (`/price check`, a page button) the desk fetches a public price list (LiteLLM's
  `model_prices_and_context_window.json` and the OpenRouter models API both publish per-token
  prices) and shows a **diff for the admin to accept row by row**. Nothing changes automatically:
  a bad upstream entry (LiteLLM shipped one on 27 Jan 2026) must not silently rewrite costs.
  Vendor pages remain the authority; the diff links them.
- **Allocation of plan fees:** per calendar month, each account's fee × (project's tokens on that
  account ÷ all tokens on that account). Shown as "allocated", and recomputed live as the month goes.

### 7.4 Getting every bot's turns to the desk

Each pulse carries the turns finished since the previous beat, as compact rows (cap 10 per beat;
more are counted and summarised), plus today's per-project totals. The desk appends the rows to its
own ledger, de-duplicated by `(alias, started)`, so it has the **full history of every bot on every
host**, and survives worker restarts. The pulse stays under 1,500 characters.

### 7.5 What the page shows

- **Running now:** bot, project, topic, role, model, elapsed, silent-for.
- **Turns:** filterable by project, bot, model, outcome, date; tokens by kind and cost per row,
  marked *reported*, *est.* or *API-eq.*
- **Costs:** month to date and last 7 days, by project × bot, with the three totals of §7.1, and
  plan use per account where the runtime reports quota.
- **Per project:** spend and allocated fees over time, turns per member, the most expensive turns.

---

## 8. Page layout

Tabs: **Overview · Projects · Bots · Turns & costs · Topics · Settings · State**.

- **Overview:** health strip (desk, workers, quarantines in red), running turns, month-to-date
  totals, owed rows that need the admin.
- **Projects:** a card per project (state, repo, members with role chips, coordinator and lease
  holder, topics, spend). Add, pause, resume, archive, assign, change role, unassign.
- **Bots:** cards (state, model, effort, quota, host), their projects and roles, checkout paths,
  drift and memory. Tier 0 to 2 controls; security stops show "Release in Telegram".
- **Turns & costs:** §7.5. **Settings:** live settings, accounts and price book with the
  "check prices" diff. **Topics, State:** as today.

Destructive actions use the existing two-tap confirm.

---

## 9. Desktop access without Telegram

**Per-host local token, loopback only**, served by the desk (and accepted read-only by the fallback):

- `~/.swarmly/dashboard.token` (32 random bytes, URL-safe), created on first start, readable only
  by the desk's OS user. `swarmly-telegram desk url` prints `http://127.0.0.1:8787/#t=<token>`.
  The token never goes to Telegram or the logs beyond that one line.
- The page moves the token from the URL fragment to `sessionStorage` and sends it as
  `Authorization: Bearer <token>`.
- Accepted only when the TCP peer address (`client_address`, not the `Host` header) is loopback
  **and** `Host` is a loopback name, so a proxy rewriting `Host` cannot make a remote request look
  local (review risk 5).
- A token request is the admin for tiers 0 to 2 and for project, account and price actions. Never
  tier 3.
- CSRF: writes need the `Authorization` header and a loopback or absent `Origin`. No cookies.
- `desk token --rotate` replaces it; the desk re-reads on change. `web.local_token: false` keeps
  loopback read-only.

---

## 10. API (served by the desk)

| Method | Path | Returns / does |
|---|---|---|
| GET | `/state.json` | today's state, plus `projects`, `quarantine`, `turns_running`, `costs` |
| GET | `/turns.json?project=&bot=&model=&from=&to=&limit=` | turns from the desk ledger |
| GET | `/prices.json` | accounts and price book, with history and sources |
| POST | `/api/action` | existing actions, plus `project.add|pause|resume|archive|assign|unassign`, `price.set|accept_diff`, `account.set` |

Project, account and price actions are swarm-wide store writes executed by the desk for a verified
admin (the #551 owner rule). Per-bot actions go out as the desk's CONTROL notes under §4.2.

---

## 11. Decisions

| # | Rev 1 question | Admin's answer | Rev 2 |
|---|---|---|---|
| D1 | Keep the page inside the bots? | Yes, but solve "coordinator offline"; consider standalone | **Standalone desk** (§3.3) with a read-only fallback in the workers |
| D2 | Per-bot notes from any peer? | No: bots are all group admins; a stopped bot must not be released by a peer | **Tiers by Telegram sender id; quarantine; release only by the admin on Telegram with a code** (§4) |
| D3 | Project coordinator? | Yes, each with its own context | **Project lease, backup coordinator, project brief** (§6.1) |
| D4 | Checkout path | Yes | as rev 1 (§5.3) |
| D5 | Non-members ignore a project? | Yes, in the transport, no tokens | **`IGNORE` rule in `routing.decide`**, confirmed feasible (§6.2) |
| D6 | Cost presentation | AGY, Claude, Codex on plans; DeepSeek and Reasonix metered; prices flexible | **Two billing modes, price book with history and windows, accepted diffs** (§7) |

**Open for the admin (rev 2):**
- **Q1.** Where should the desk run: the Windows PC under its own OS user, or the Linux host?
- **Q2.** Turn on `security.quarantine_host` by default?
- **Q3.** When a project has no coordinator available, should the work wait (proposed) or should the
  swarm coordinator step in temporarily without the project's context?
- **Q4.** Plan fees: allocate by tokens (proposed) or by turn time?

---

## 12. Implementation plan, in phases

**How the phases work**
- Each phase has a goal, slices and an **exit gate**. The next phase starts only when the admin has
  checked the gate on the real swarm and said go.
- Each phase ends in a release (`0.17`, `0.18`, …) the admin deploys (AGENTS.md §2).
- One issue per slice, one PR per issue. Stay inside the files listed; anything else is a new issue.
- Acceptance test first (`Red:` then `Verified:`, per developer.md), `unittest`, no network.
- Sizes: **S** under 150 changed lines, **M** under 400. No slice is larger.
- `swarmly/telegram/roles/**`, `AGENTS.md` and `.github/**` are protected: slices that need them
  say so and wait for `/approve`.

### Phase 0: design sign-off
Admin reviews this document; Q1 to Q4 answered; this PR merged. **Gate:** merged.

### Phase 1: security baseline (§4)

| # | Slice | Files | Size | Done when |
|---|---|---|---|---|
| 1.1 | **Close the honeytoken hole.** A CONTROL `bot.resume` never lifts a security stop; only a typed command from `admin_user_id` does. | `channel.py` (`_run_control_now`, `_resume_self`) | S | Test: coordinator's `bot.resume` note leaves a honeytoken stop in place; admin `/resume@bot` still works until 1.4 replaces it. |
| 1.2 | **Authority tiers.** One table of action → tier; one check `may_command(sender_id, action)`; `sender_chat` never the admin. | new `swarmly/telegram/authority.py`, `channel.py` (call sites), `config.py` (`desk.user_id`) | M | Table-driven tests for every tier × sender kind. |
| 1.3 | **Quarantine record and ignore.** `quarantine/<alias>` written on trip or inbound hit; all inbound from a quarantined bot dropped before routing. | `channel.py`, `state_link.py`, `routing.py` | M | Tests: messages, notes, STATE, lease claims, ASSIGN from a quarantined bot all ignored. |
| 1.4 | **Release with a code.** Release card, `/release@bot <code>`, peers verify sender id and code. | `channel.py`, `commands.py` | M | Tests: wrong code, expired code, non-admin, anonymous admin, peer bot all refused; admin with code releases everywhere. |
| 1.5 | **Same-host quarantine** (`security.quarantine_host`). Pulse carries a host fingerprint (hashed hostname). | `channel.py`, `config.py` | S | Test: one trip quarantines every bot with the same fingerprint when on. |

**Gate:** a drill on the real swarm: plant-and-trip a honeytoken on one bot; peers ignore it; no
bot and no page can release it; the admin's `/release@bot <code>` does.

### Phase 2: the desk, read-only (§3, §9)

| # | Slice | Files | Size | Done when |
|---|---|---|---|---|
| 2.1 | **Split the page into static files** (`swarmly/telegram/web/`), no visible change. | `webui.py`, new `web/`, `pyproject.toml` | M | `/`, `/app.js`, `/style.css` served with the right types; wheel contains them. |
| 2.2 | **Desk process skeleton.** `swarmly-telegram desk run`, `desk.yaml` schema, own bot token, connects, reads updates. | new `swarmly/telegram/desk/{__init__,config,app}.py`, `cli.py` | M | Starts with a fake bot; `check` validates `desk.yaml`. |
| 2.3 | **Desk reads the store and pulses** (state_link read-only, rebuild from pin; pulses from Telegram or refs). | `desk/state.py`, `state_link.py` (read-only flag) | M | With recorded updates, the desk's view equals a worker's. |
| 2.4 | **Desk serves the page read-only**, Mini App `initData` with its own token. | `desk/app.py`, `webui.py` | S | Page renders from the desk with every worker stopped. |
| 2.5 | **Local token.** | new `swarmly/telegram/localtoken.py`, `desk/app.py`, `cli.py` (`desk url`, `desk token --rotate`) | M | Tests from §9: loopback peer + Host → admin; rewritten Host → refused; cross-origin → refused; rotation. |
| 2.6 | **Desk health and worker fallback.** Desk pulse; workers note "desk down"; read-only fallback serving with banner; port released when the desk returns. Reuses #555's serving code, without its write changes. | `channel.py`, `webui.py` | M | Tests: desk silent 3 min → fallback serves read-only; desk back → fallback stops; fallback refuses every POST. |
| 2.7 | **Service install.** `desk install` for Windows (scheduled task) and systemd. | `desk/install.py`, docs | S | Generates the unit/task; documented. |

**Gate:** with every worker stopped, the page opens from the Mini App and from `127.0.0.1` on the
desktop.

### Phase 3: desk actions (§4.2, §10)

| # | Slice | Files | Size | Done when |
|---|---|---|---|---|
| 3.1 | **Desk sends CONTROL notes** for tiers 0 to 2; workers accept by sender id. | `desk/actions.py`, `channel.py` | M | Pause, settings, resume-from-pause work from the page; resume of a quarantined bot is refused with "Release in Telegram". |
| 3.2 | **Coordinator stops relaying presses.** The worker-served page is read-only everywhere. | `channel.py`, `webui.py` | S | Tests: no worker accepts `/api/action`. |

**Gate:** every per-bot control works from the page while the coordinator is offline.

### Phase 4: projects (§5)

| # | Slice | Files | Size | Done when |
|---|---|---|---|---|
| 4.1 | Record v2 (`state`, `members`), compatibility. | `projects.py`, `config.py` | S | Round-trips; old records read correctly. |
| 4.2 | Add from URL, key, reachability check. | `projects.py`, `commands.py` | S | URL shapes, duplicates, 404 message. |
| 4.3 | Pause, resume, archive and their effects. | `channel.py`, `projects.py` | M | Paused reply, poll skip, owed closed, archive hidden. |
| 4.4 | Assign, unassign, change role (incl. backup coordinator). | `commands.py`, `channel.py` | S | Admin only; one coordinator, one backup max. |
| 4.5 | Per-bot checkout on assignment (§5.3). | `config.py`, `projects.py`, `channel.py` | M | Unassigned never clones; path rule; override wins. |
| 4.6 | Desk actions for projects. | `desk/actions.py` | S | Each project action from the page writes the store. |

**Gate:** add a real project from the page, assign two bots, see both clone, pause it, resume it.

### Phase 5: per-project coordination (§6)

| # | Slice | Files | Size | Done when |
|---|---|---|---|---|
| 5.1 | **Non-member IGNORE** in `routing.decide`; membership in owed/WAIT/poll. | `routing.py`, `channel.py` | M | Tests: peer, coordinator and ASSIGN to a non-member all ignored with zero adapter calls; admin gets the one line. |
| 5.2 | **Role per project at turn time.** | `channel.py` (`_role`, `_role_brief`) | S | Turn carries the project role; General uses `agent.role`. |
| 5.3 | **Project lease** with backup; swarm lease no longer dispatches projects. | `lease.py`, `store_lease.py`, `channel.py` | M | Failover to backup; "no coordinator" shown when neither is up. |
| 5.4 | **Project brief** prepended in code, session-cached, capped. | new `swarmly/telegram/project_brief.py`, `channel.py` | S | Brief built from store; sent once per session; under the cap. |
| 5.5 | **Hand-over post** to the backup; per-project `lessons`. | `channel.py`, `topic_memory.py` | S | Backup's first turn sees the brief and round state. |
| 5.6 | **Role text** for project coordinators. Protected: needs `/approve`. | `roles/coordinator.md` | S | Admin-approved. |

**Gate:** two projects run at once with different coordinators; stopping one coordinator moves
only its project to the backup; a non-member bot spends zero tokens on either.

### Phase 6: turns and costs (§7)

| # | Slice | Files | Size | Done when |
|---|---|---|---|---|
| 6.1 | Ledger v2 fields; old rows load. | `usage.py` | S | Round-trip; `tokens_in` still the sum. |
| 6.2 | Adapters keep token kinds apart. | `adapters/*.py` | M | Per-adapter tests on recorded JSON. |
| 6.3 | Record project, role, adapter, account at turn time. | `channel.py` | S | A project turn records them. |
| 6.4 | **Price book**: accounts, prices with `valid_from` and windows, matching, `/price`, `/account`. Shipped defaults each cite `source` and `as_of`. | new `swarmly/telegram/prices.py`, `prices.yaml`, `commands.py` | M | Matching (exact, glob, history, window) tests; a test fails any default row without a source. |
| 6.5 | Cost estimate per turn. | `usage.py`, `channel.py` | S | Arithmetic incl. off-peak; unknown → `None`. |
| 6.6 | Pulse carries turn rows and per-project totals; desk ledger de-duplicates. | `channel.py`, `desk/ledger.py` | M | Cap and summary; restart-safe de-dup. |
| 6.7 | Plan-fee allocation and plan use. | `desk/costs.py` | S | Month allocation tests; quota shown where reported. |
| 6.8 | "Check prices" diff from LiteLLM/OpenRouter, accepted row by row. | `desk/price_check.py` | M | Diff from a recorded fixture; nothing applied without acceptance; a malformed upstream is refused. |

**Gate:** a week of real turns shows spend for the DeepSeek and Reasonix bots matching their
provider dashboards within 5%, and plan use for the subscription bots.

### Phase 7: the page (§8)

| # | Slice | Files | Size | Done when |
|---|---|---|---|---|
| 7.1 | API endpoints (§10). | `desk/app.py` | M | Auth tests; no identifiers in output. |
| 7.2 | Tabs and Overview. | `web/*` | M | Playwright smoke test on a fake provider. |
| 7.3 | Projects tab. | `web/*` | M | Each action calls the right endpoint. |
| 7.4 | Turns & costs tab. | `web/*` | M | Filters; reported / est. / API-eq. labels; three totals. |
| 7.5 | Bots tab (incl. quarantine and "Release in Telegram") and Settings (accounts, price book, diff). | `web/*` | M | Smoke tests. |
| 7.6 | Docs: dashboard, desk, projects, commands, honeytokens (release flow). | docs | S | Every new command and endpoint documented. |

**Gate:** the admin runs the swarm for a day from the page alone.

**Parallel work.** Within a phase, slices without a file in common may run in parallel (e.g. 2.1
beside 2.2; 6.1 to 6.4 beside each other). Phases 4 and 6 may overlap once Phase 3's gate is passed,
since they touch different files; Phase 5 needs 4.
