# Dashboard v2: projects, turns and costs, desktop access (design, rev 4, 8 Dec)

Status: **draft for the admin's review**. Nothing here is built yet. Rev 2 folded in the admin's
answers to D1 to D6 and split the plan into phases (§12). Rev 3 answers Q1 to Q4: desk on CT100,
same-host quarantine on, multi-role bots with any member able to coordinate, fees split by tokens,
and a swarm that keeps working with two bots online (§6.2). Rev 4 applies the swarm's review of
rev 3 on #555 and the admin's answers to R1 to R6 (§11): a wider Phase 1 hole, a renamed release
command, evidence-bound quarantine, a derived auto-pause, a lossless ledger, and smaller slices.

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
   Telegram user id, which Telegram itself sets, is the only identity. A note carried on gitbus has
   no such id, so its sender alias carries at most tier 0 (plus the temporary relay row, §4.2).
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
- **Placement (Q1, decided):** on **CT100**, the always-on Linux host, in **its own container**
  (or at least its own OS user), so an agent that escapes its sandbox as a bot's user cannot read
  the desk's token. Tailscale Funnel on CT100 points at it, so the public host moves from the
  Windows PC to CT100. The Windows PC can then be off without the page going down.
- **Health:** the desk posts its own pulse; workers show "desk: down since …" on the pinned card
  when it stops, so the admin learns it from Telegram.

**Fallback (B, reduced):** when no desk pulse has been seen for 3 minutes, the **lease holder**
(the named coordinator, or the acting holder) serves the same page **read-only** on `web.port`;
no other worker binds it. This is the 2.6 decision on #592: the original "or failing that any
worker" was narrowed because the port, the tunnel and the pinned link follow the lease — the
holder is the one deterministic server, and the port hand-over already assumes it (the old
holder releases on the first beat that sees itself replaced, the new one binds). Any-worker
would race several snapshots for one port and leave two release paths. The fallback never
accepts writes, so it needs none of the "any peer may command" trust that made #555 risky, and
it needs no local token (§9). The page shows a banner: "Desk is down: read-only view from
<bot>". When the desk returns, the fallback releases the port.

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
today the coordinator bot, or anything that can post as it, can unfreeze a honeytoken stop.

It is wider than the note path: a Resume pressed on the frozen bot's **own** page or Mini App
reaches the same `_run_control_now("bot.resume")` from `_run_control`, and `_apply_remote_pick` /
`_control_event` build synthetic events with `author_id=admin_user_id`. The fix therefore lives in
`_resume_self` itself: a security-ref freeze lifts only through the typed, admin-verified command
path, whatever the caller. Phase 1 closes this first.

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
  **Until Phase 3 (3.2)** there is no desk, so the table carries a temporary row: the coordinator's
  relay of an admin press is accepted for tiers 1 and 2 (never tier 3). 3.2 deletes the row.
- **Principals, not raw ids, per carrier.** The check is `may_command(principal, action)`, with
  the principal (admin, desk, coordinator, peer, quarantined) resolved by how the message arrived:
  - **Telegram-carried** (a typed command, a press, or a CONTROL note posted in the group): from
    `event.author_id`, which Telegram sets. `admin_user_id` → admin; `desk.user_id` → desk (tiers
    0 to 2); a known peer's id → peer or coordinator. The admin test reuses `_bot_account_post`
    (`sender_chat`, forwards, `via_bot`). `desk.user_id` unset means no desk authority.
  - **Gitbus-carried** (a note read from `.agents/inbox/`): only a sender alias, which any bot can
    write, so tier 0 plus the temporary relay row, never more. The desk's actions therefore always
    go on Telegram.
- `by=` stays in notes for the record, and is checked as well, but never grants anything by itself,
  and neither does a synthetic `author_id`.

### 4.3 Quarantine: peers isolate a stopped bot, whatever it does

A honeytoken stop today relies on the stopped bot's own transport honouring its freeze. A bot whose
host was compromised may not. So the stop becomes swarm-wide:

- **Evidence-bound writes (R5).** A bot that trips a honeytoken quarantines **itself**. A peer that
  refuses a message carrying one (`_honeytoken_inbound`) may quarantine **the sender only**, and
  only with the honeytoken id it saw in that message: `quarantine/<alias>` =
  `{since, reason, seen_by, evidence: <honeytoken id>, event}`. A record without evidence from the
  writer's own inbound is ignored. A peer-written record names the offending Telegram `message_id`
  and its sender id, and each peer checks it against its own copy of that message (every bot
  receives the group's messages) before acting; a record that does not match is ignored. A
  self-written record (a bot quarantining itself) needs no message. A hit in a **DM** has no copy on
  other peers: the observer quarantines the sender in its own view only, and the record becomes
  swarm-wide when a second writer or the desk corroborates it. A bot already quarantined cannot
  write quarantines. Nobody but tier 3 may clear one. Same-host quarantine (below) is not a second
  write: every peer **derives** the host group from the fingerprint of the bot named in the
  evidence-bearing record.
- **The desk is never quarantined** by a record: it runs no agent and no model, as its own OS user,
  so a decoy it reads cannot mean an agent read it. If the admin suspects the desk, the kill path is
  to stop its service or remove `desk.user_id` from the workers' configs (then nothing it sends
  carries desk authority); workers show "desk: no authority" on the pulse.
- **Residual risk, accepted:** an escaped agent can still trip its own decoy on purpose, or post a
  decoy as a bot whose token it holds, and so stop bots on its host. It cannot name a bot on
  another host without a real message from that bot. Stopping is the safe direction; it cannot
  release.
- Every transport, **in code before routing**, then ignores the quarantined bot: its messages, its
  CONTROL notes, its STATE writes, its lease claims, its ASSIGN lines and its PR verdicts. **One
  exception:** the release card of the bot elected under §4.4 when no non-quarantined bot is
  online. Peers parse only its event id and code, never route it or hand it to an agent, and ignore
  any other card from a quarantined bot. Its owed rows are reassigned by the coordinator. The merge gate runs offline (`guard.py`, `gh` JSON
  only), so the transport also writes the quarantine set to a local file the gate reads, the way
  `SWARMLY_APPROVALS_FILE` works.
- The pinned card and the page show it in red, with the reason and the time.
- **Same-host quarantine (Q2, decided: on).** An agent that escaped its sandbox on a machine can
  read every bot token on that machine and post as any of those bots. So when one bot trips, every
  bot on the **same machine** is quarantined too (each pulse carries a host fingerprint: an HMAC of
  the hostname under a host-held secret, so a bot cannot claim another host's fingerprint by hashing
  its name). `security.quarantine_host` (config-only) defaults to `true`; the cost is that one trip
  on the Windows PC stops all four bots there until the admin releases them. Limits: bots in
  containers that share a hostname and secret count as one host; the desk's own container is out of
  scope.

### 4.4 Lifting a quarantine

1. **Who posts the release card.** The desk when it runs. Else (Phase 1) a deterministic
   election: among the bots that have held the quarantine event for 30 seconds, the lowest in
   `peers:` order that is **not** quarantined; if every bot is quarantined (a one-host swarm with
   `security.quarantine_host` on), the lowest quarantined bot. Cards carry the event id and peers
   keep only the first card per event, so a near-simultaneous second card is ignored. A quarantined
   poster knowing its own code is harmless: the code grants nothing by itself. **One card per
   quarantine event**: a same-host event gets one card listing every alias it releases. The card
   has the reason, the time and a 6-digit one-time code, valid 10 minutes.
2. The admin types `/unquarantine@<bot> <code>` in Telegram, from their own account (`/release` is
   taken: it lifts `/hold`). No button: a typed command with a code that only appeared in the chat
   proves a person read it. The code grants nothing by itself; `from.id == admin_user_id` is the
   gate.
3. Every peer checks `from.id == admin_user_id` and the code against the event's elected card,
   then clears every alias of that event in its own view. The code is
   **single-use**: the clear is recorded against the event, and a replayed or older code is refused.
   The quarantined bot unfreezes only when it sees the same.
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
  "members": {                            // order = coordinator succession (§6.3)
    "Claudebot": {"roles": ["coordinator", "reviewer"]},
    "Hydrogen":  {"roles": ["architect", "security-reviewer"]},
    "Codex":     {"roles": ["developer"]},
    "Reasonix":  {"roles": ["developer", "qa-tester"]}
  },
  "updated_by": "SwarmDesk", "updated_at": 1765200000
}
```

- **Compatibility.** A record with `enabled` but no `state` reads as active or paused. When both
  are present, `state` wins; config `enabled` applies only when the store record has no `state`.
  `/project enable|disable` write `state`. Writers write both for one release. This retires the
  config-file `enabled: false` kill switch for projects that have a store record: the admin pauses
  them with `/project pause`, swarm-wide.
- **Key.** From the repo name, lower-case `[a-z0-9-]`, unique; the admin may override it.
- **Members:** alias → `{roles: [...]}`, one or more roles per bot (§6.1). Exactly one member holds
  `coordinator`. A combination the compatibility table forbids is refused when assigned. Member
  order is the coordinator succession.

### 5.2 States

| State | Routed? | GitHub poll | Owed rows | Checkouts |
|---|---|---|---|---|
| `active` | yes | yes | normal | kept |
| `paused` | no; one transport reply "project X is paused" | skipped | closed `project paused`, never wake | kept |
| `archived` | no; hidden from the default view | skipped | closed | kept on disk, never deleted by a bot |

### 5.3 Checkouts (D4, agreed; revised #813 slice 8)

- Path: each bot's only root is its own `adapter.cwd`. A project created with `/project new`
  stores only its folder *name* (`folder: <name>`) on the record, never a path; each bot keeps
  its own checkout at `<adapter.cwd>/<name>` (CWD/PROJECTNAME). `workspace.root` is retired
  and refused by `check`; `projects:` in `config.yaml` is retired and refused too. A legacy
  absolute `cwd` on an old record is not read (clean slate: old records are removed before
  deploy). `projects.<key>.cwd` stays a local override; `adapter.cwd` is reused when it already
  is the project's repo. Each bot's `cwd` is its own plain folder, so no two bots share one
  checkout and no bot gets another host's path.
- For projects without a stored `folder`, a bot clones on the first beat after it is assigned,
  never at add time; an unassigned bot never clones.
- Worktrees: `/project new` records `worktrees: true` for new projects; a project topic runs in
  `<project folder>/.swarmly-worktrees/topic-<thread_id>` (chat variant for another chat),
  created on first use. Orphan topics run in `<adapter.cwd>/_scratch/topic-<thread_id>`,
  created empty on their first turn and never in `adapter.cwd` itself; `_scratch` is a
  reserved project name.
- Cleanup (#813 slice 8): a project topic's worktree is removed with `git worktree remove`
  when its topic is deleted or unbound, or when its project is archived; a worktree with
  uncommitted changes is never removed and is reported to the admin. An orphan scratch folder
  is removed when its topic is deleted or after `limits.scratch_days` (default 14,
  `/scratch_days@bot` and a dashboard control; 0 disables age cleanup) days without a turn; a
  scratch folder that is a git repo with uncommitted changes or unpushed commits is never
  removed and is reported. Removal never follows symlinks (`_scratch` or `topic-*` links are
  reported and left alone). `/cleanup` lists both kinds of folder with sizes; `/cleanup
  preview` lists without deleting. Unassigning a member leaves the checkout.
### 5.4 Commands (Telegram twins of the page)

Existing `/project list|add|bind|unbind|enable|disable|remove|import` stay. Added: `/project add
<github-url|owner/repo> [key] [here]` (accepts `https://github.com/o/r`, `.git`, `git@github.com:o/r.git`,
`o/r`), `/project pause|resume|archive <key>`, `/project assign <key> <bot> <role>[,<role>...]`,
`/project unassign <key> <bot>`, `/project order <key> <bot> <bot> ...` (succession). Admin only, any topic. Adding checks the swarm's GitHub token can
read the repo (a 404 names the account that needs access) and that key and repo are new.

---

## 6. Roles and per-project coordination (D3, D5, Q3)

### 6.1 Roles: one bot, several compatible roles

The role set follows Claude Code's own agent design: a read-only explorer (**Explore** →
`researcher`), a read-only planner (**Plan** → `architect`), a builder with full tools
(**general-purpose** → `developer`), and read-only checkers (the **code-reviewer** example and the
`/code-review` and `/security-review` commands → `reviewer`, `security-reviewer`). Each role has one
responsibility, a definition of done, and tool limits that match it (checkers never push).

| Role | Exists? | What it does | Must not |
|---|---|---|---|
| `coordinator` | yes | dispatches, keeps status, merges when the gate passes | write product code |
| `architect` | **new** | turns a goal into a design doc and a phased plan with slices, before any code (the process this document follows) | write product code; start a phase without the admin's go |
| `developer` | yes | implements a slice as a tested PR | merge; review or QA its own PR |
| `reviewer` | yes | correctness review, one pass, `Verdict:` | push to the PR branch |
| `security-reviewer` | **new** | threat-models designs and reviews PRs for security (auth, secrets, sandbox, injection, supply chain), `Security: pass/block` | push to the PR branch; waive its own block |
| `qa-tester` | yes | tests acceptance criteria end to end, `QA:` | fix product code under test |
| `researcher` | yes | time-boxed answers from primary sources | change code |

Considered and not added: a separate *debugger* (a developer's job on its own PR), a *docs writer*
(each slice updates its docs), a *release manager* (the admin deploys, AGENTS.md §2).

**Which roles one bot may hold together** (in one project):

| | coordinator | architect | developer | reviewer | security-reviewer | qa-tester | researcher |
|---|---|---|---|---|---|---|---|
| **coordinator** | – | ✓ | ✗ | ✓ | ✓ | ✓ | ✓ |
| **architect** | ✓ | – | ✓ | ✓ | ✓ | ✓ | ✓ |
| **developer** | ✗ | ✓ | – | ✓* | ✓* | ✓* | ✓ |
| **reviewer** | ✓ | ✓ | ✓* | – | ✓ | ✓* | ✓ |
| **security-reviewer** | ✓ | ✓ | ✓* | ✓ | – | ✓ | ✓ |

(The table is symmetric: `qa-tester` and `researcher` rows mirror their columns.)

✗ coordinator + developer: the coordinator merges, so it would merge its own code, and it would
assign work to itself. ✓\* allowed as standing roles, but never on the same PR (below).

**A bot holds all its roles at once.** Roles are not switched one at a time: every turn a bot takes
in a project carries the combined brief of all its roles there, and it acts in whichever role the
work in front of it needs (write the fix, then review a peer's PR, then run QA on another).

**Per-PR separation, enforced by the merge gate, not by trust.** For every PR the **author** may
not give any verdict on it (`Verdict:`, `QA:`, `Security:`), and the **merger** may not be the
author. That is the whole hard rule, and two bots always satisfy it: one writes, the other checks
and merges.

When three or more eligible bots are up, the gate also wants the reviewer and the QA to be
**different** bots. With fewer, one bot may give both, and the gate marks the PR *single verifier*
in its merge line and on the page, so the admin can see which merges had only one checker.
`merge_gate.evaluate()` checks the signatures. A bot acting as coordinator after a failover inherits
these rules, so it can never merge its own PR. **Eligible** means an online project member holding
that role, snapshotted when the head is first reviewed and kept in the merge ledger, so a peer
going offline later never flips a PR's result. (The swarm shares one GitHub account, so the
`— <alias>` signature is an **attestation, not authentication**, as `merge_gate.py` already says.
Binding a verdict to a Telegram sender id is not part of the gate (R6); if wanted later it is its
own optional slice with its own record, and never decides whether a verdict counts.)

**When a security review is required:** a PR touching `governance.protected_paths`, auth, the
guard, the sandbox, honeytokens, `webui.py`/`desk/`, or anything that handles tokens. The list is
config (`security.review_paths`), with that default.

### 6.2 Role coverage: the swarm works with two bots

Each project lists the roles it needs (default: coordinator, developer, reviewer, qa-tester; plus
security-reviewer when `security.review_paths` is set; architect and researcher optional). On every
beat the transport checks, in code, which needed roles have **no member online**. Each uncovered
role is lent to the first online member, in project order, that may hold it alongside its own roles
under the compatibility table. The bot becomes *acting <role>*, its turn brief gains that role, and
the page shows the lent role in amber. When the regular holder comes back, the lent role returns at
the next round boundary.

Coordinator + developer stays banned even when lending, so with two bots online the layout always
comes out as:

| Bots online | Bot 1 | Bot 2 | Bot 3 |
|---|---|---|---|
| 2 | coordinator, reviewer, qa-tester, security-reviewer | developer, architect, researcher | – |
| 3 | coordinator, qa-tester, security-reviewer | developer, architect | reviewer, developer, researcher |

With two bots every PR is *single verifier*, and every rule still holds: the developer never checks
or merges its own work. With one bot online, or with two when the coordinator is down and the
survivor would have to hold coordinator + developer, the project is **auto-paused** and the admin
told, because nobody could check that bot's work (R3). Auto-pause is a **derived** condition, not a
store write (project writes are admin-only): routing is suppressed and the page and pulse show
"auto-paused: <reason>". It clears by itself on the first beat with enough eligible bots.

### 6.3 One coordinator per project, with its own context

- **Project lease.** `lease/<key>` in the store, same mechanics as today's swarm lease (term, TTL,
  renew on beat), held only by members. It needs the store lease (`state.lease: store`); a
  gitbus-lease swarm keeps one coordinator for all projects. The fold caps the TTL at 7200 s
  (twice the 60-minute default takeover) and refuses a claim above it, so one member cannot lock a
  project's routing for years with a single write.
- **Any member can coordinate (Q3).** Normally the member with the `coordinator` role holds it.
  When that bot is down, paused, frozen or quarantined past the TTL, the **next member in the
  project's order** that is up and may hold `coordinator` beside its roles (coordinator +
  developer stays banned, §6.2) takes the lease as *acting coordinator*. When no member qualifies,
  the project is auto-paused (§6.2). The per-PR rule (§6.1) keeps that safe. When the coordinator returns, the lease hands back at the
  next round boundary (no mid-round swap).
- **The swarm lease stays** for swarm-wide duties only: the pinned card, General, store compaction,
  cross-project notices. It does not dispatch project work.
- **Context.** The project coordinator's sessions are per topic, as today. The transport also
  prepends a short **project brief** to coordinator turns in the project's topics, built in code from
  the store: repo, state, members and roles, open tracking issues and owed rows. Capped at 1,500
  characters and sent once per session (and again only when it changes), so it costs a few hundred
  tokens per session, not per turn. Project memory (`lessons`) is kept per project.
- **Hand-over.** When the lease moves, the transport posts the brief into the topic, plus the
  last round when the topic has recorded round state and, when the project has an open tracking
  issue, a pointer to the living plan in that issue; the acting coordinator's first turn
  carries the same plan pointer and round state, so it starts with the same context.
- Routing's `Facts.coordinator` becomes the topic roster's coordinator (or its recorded stand-in while that coordinator is down) for a project's topics (#981; the project lease holder was the earlier rule).

### 6.4 Non-members ignore a project, in the transport (D5, confirmed)

Checked in code: routing is already a pure transport decision taken before any adapter runs
(`swarmly/telegram/routing.py`, `decide(facts, message)`), and the paused-project check already
drops a message before a turn (`router.disabled_project_for`, `channel.py`). So:

- `Facts` gains `members: FrozenSet[str]` for the topic's project (empty for General and unbound).
- `decide()` gains one rule ahead of the others: **if the topic belongs to a project and this bot
  is not a member, `IGNORE`**, whoever wrote the message (peer bot, coordinator or `ASSIGN:`).
  No turn, no reply, no notice, zero tokens.
- One exception: the **admin** naming a non-member gets a single transport line (no model): "I'm
  not assigned to project X. `/topic assign <bot> <role>` in this topic adds me (or
  `/project assign X <bot> <role>` where the topic has no own roster)." Rate-limited to once per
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
| `turn_id` | new | a uuid made at turn start; the de-dup key (§7.4) |
| `cost_usd` | exists | **reported** cost only |
| `cost_kind` | new | `spend` (metered money) or `api_equivalent` (what a plan runtime reports) |
| `cost_est_usd`, `price_id` | new | computed (§7.3), with the price row used |

Splitting the kinds is a rewrite, not a rename: `base.usage_tokens()` sums cache into `tokens_in`
and never returns the parts, Antigravity folds cache and thinking, and the OpenAI/DeepSeek cached
and reasoning details are not read at all. Each adapter declares which kinds it can report (a
capability table with recorded-JSON tests). A kind the adapter does not report is `None`, never
`0`; a reported zero stays `0`.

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
- **Computation:** `Σ tokens_kind × usd_per_mtok[kind] × window.multiplier / 1e6`. A needed kind
  the adapter **reports** but is missing from the row makes the estimate `None`, not a partial sum;
  a kind the adapter cannot report is priced at its folded total and the row is marked *approx.*
  Spend sums only rows with `cost_kind: spend` on a metered account.
- **Updating prices.** Shipped defaults come with `source` and `as_of` on every row. On demand
  (`/price check`, a page button) the desk fetches a public price list (LiteLLM's
  `model_prices_and_context_window.json` and the OpenRouter models API both publish per-token
  prices) and shows a **diff for the admin to accept row by row**. Nothing changes automatically:
  a bad upstream entry (LiteLLM shipped one on 27 Jan 2026) must not silently rewrite costs.
  Vendor pages remain the authority; the diff links them.
- **Splitting a plan fee across projects (Q4, decided: by tokens).** Example: Claudebot's plan
  costs a fixed fee a month and Claudebot works on two projects. If 70% of its tokens this month
  went to project A, project A is charged 70% of the fee and project B 30%. Shown as "allocated",
  recomputed live as the month goes. The first month, and any month with rows written before the
  ledger v2 fields, is marked *partial*.

### 7.4 Getting every bot's turns to the desk

Each bot keeps its own `usage.jsonl` as a durable **spool**. Each pulse carries the bot's spool
cursor, today's per-project totals and up to 10 rows after the desk's last acknowledged cursor. The
desk acks in **its own pulse** (a per-alias cursor map), never by writing the store (§3.3); the bot
sends the next rows on its next beat, so a burst is delayed, never lost. With no desk, bots keep
their spool and the backlog is sent when it returns. The desk de-duplicates by `turn_id`. Only then does it have the full history of every
bot on every host across restarts. The pulse stays under 1,500 characters.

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

**Per-host local token, loopback only**, served by the desk:

- The desk **must** run as its own OS user. `~/.swarmly/dashboard.token` (32 random bytes,
  URL-safe), created on first start with mode `0600` (an owner-only ACL on Windows, where a
  shared `state_dir` must not expose it; #589). `swarmly-telegram desk url` prints
  `http://127.0.0.1:8787/#t=<token>`. The token never goes to Telegram or the logs beyond that
  one line.
- The page moves the token from the URL fragment to `sessionStorage`, strips `#t=` with
  `history.replaceState` (so it does not stay in browser history), and sends it as
  `Authorization: Bearer <token>`.
- Accepted only when the TCP peer address (`client_address`, not the `Host` header) is loopback
  **and** `Host` is a loopback name, so a proxy rewriting `Host` cannot make a remote request look
  local (review risk 5).
- A token request is the admin for tiers 0 to 2 and for project, account and price actions. Never
  tier 3.
- CSRF: writes need the `Authorization` header and a loopback or absent `Origin`. No cookies.
- `desk token --rotate` replaces it; the desk re-reads on change.

**The fallback does not require the token (2.6 decision, #592).** The worker-served read-only
fallback (§3.3) answers on the loopback **without** `dashboard.token`: it has no write path
(a POST to `/api/action`, `/state.json` or `/memory` is 405), carries no controls and no memory
view, and a worker must not read the desk user's credential — copying it to every worker
would widen the one secret §9 keeps on the desk's own user. The fallback ignores any
`Authorization` header rather than verifying what it cannot hold. If reads must be gated, the
desk must be up; the fallback's residual is an anonymous, redacted, read-only page on the
loopback.

---

## 10. API (served by the desk)

| Method | Path | Returns / does |
|---|---|---|
| GET | `/state.json` | today's state, plus `projects`, `quarantine`, `turns_running`, `costs` |
| GET | `/turns.json?project=&bot=&model=&from=&to=&limit=` | turns from the desk ledger |
| GET | `/prices.json` | accounts and price book, with history and sources |
| POST | `/api/action` | existing actions, plus `project.add|pause|resume|archive|assign|unassign`, `price.set|accept_diff`, `account.set` |

Project, account and price actions are swarm-wide store writes executed by the desk for a verified
admin (the #551 owner rule). Per-bot actions go out as the desk's CONTROL notes under §4.2. Since
4.6 the project half is implemented: add, assign, unassign, order, pause, resume and archive are
the desk's own writes of `project/<key>` records, through the same CAS the workers use
(`StateLink.admin_write`), while its reader stays read-only for every other key. `add` keeps the
§5.4 reachability check when `desk.github` names the workers' account; without that block the
desk cannot probe, as a worker without a `github` section cannot.

---

## 11. Decisions

| # | Rev 1 question | Admin's answer | Rev 2 |
|---|---|---|---|
| D1 | Keep the page inside the bots? | Yes, but solve "coordinator offline"; consider standalone | **Standalone desk** (§3.3) with a read-only fallback in the workers |
| D2 | Per-bot notes from any peer? | No: bots are all group admins; a stopped bot must not be released by a peer | **Tiers by Telegram sender id; quarantine; release only by the admin on Telegram with a code** (§4) |
| D3 | Project coordinator? | Yes, each with its own context | **Project lease, succession by member order, project brief** (§6.3) |
| D4 | Checkout path | Yes | as rev 1 (§5.3) |
| D5 | Non-members ignore a project? | Yes, in the transport, no tokens | **`IGNORE` rule in `routing.decide`**, confirmed feasible (§6.4) |
| D6 | Cost presentation | AGY, Claude, Codex on plans; DeepSeek and Reasonix metered; prices flexible | **Two billing modes, price book with history and windows, accepted diffs** (§7) |

**Rev 2 questions, answered (rev 3):**

| # | Question | Answer |
|---|---|---|
| Q1 | Where does the desk run? | CT100, the always-on Linux host, in its own container (§3.3) |
| Q2 | Quarantine every bot on a machine when one trips? | On by default (§4.3) |
| Q3 | Who coordinates when the coordinator is away? | Any member, by project order; bots hold several compatible roles; per-PR separation keeps it safe (§6.1 to §6.3) |
| Q4 | How is a plan's monthly fee split across projects? | By each project's share of that bot's tokens (§7.3) |

**Rev 3 review on #555 (all five bots: Plan: changes), answered by the admin (rev 4):**

| # | Question | Answer |
|---|---|---|
| R1 | Name of the release command (`/release` lifts `/hold`) | `/unquarantine@<bot> <code>` (§4.4) |
| R2 | Checkout path | Keep #551's `<key>-<alias>` and the `adapter.cwd` reuse (§5.3) |
| R3 | Auto-pause with one bot, or two with the coordinator down | Derived condition, never a store write; clears itself (§6.2) |
| R4 | Phase 1 order | 1.1 → 1.2 → 1.3a ∥ 1.5 → 1.3b → 1.4 (§12) |
| R5 | Who may write a quarantine | Evidence-bound: self, or a peer with the honeytoken id it saw; desk never (§4.3) |
| R6 | Telegram identity cross-check in the merge gate | Dropped; signatures are attestation; optional later slice (§6.1) |

Rev 4 re-review (Reasonix) found two contradictions, both fixed within these answers: the release
card in a one-host swarm (§4.4) and principals per carrier (§4.2).

No questions are open.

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
Admin reviews this document; this PR merged. **Gate:** merged.

### Phase 1: security baseline (§4)

Order: **1.1 → 1.2 → 1.3a ∥ 1.5 → 1.3b → 1.4** (1.4 needs the record from 1.3a and the check from
1.2). 1.3a and 1.5 both touch `channel.py`: 1.5 owns only the pulse fingerprint and the host-group
derivation, tested against a stub record, and rebases on 1.3a, whichever lands first. Every slice touches auth, freeze or quarantine code, so each needs a review from a bot that is
not its author.

| # | Slice | Files | Size | Done when |
|---|---|---|---|---|
| 1.1 | **Close the honeytoken hole.** A security-ref freeze lifts only through the typed, admin-verified command path, for every caller of `_resume_self`: CONTROL note, the bot's own page or Mini App press, synthetic events. | `channel.py` (`_resume_self`, `_run_control_now`, `_run_control`) | S | Tests: a coordinator's `bot.resume` note, a local `/api/action` Resume, and a typed `/resume@bot` from a non-admin each leave a honeytoken stop in place; admin `/resume@bot` still lifts it until 1.4 replaces it; pause and quota resumes unchanged. |
| 1.2 | **Authority tiers.** One table of action → tier; principal resolution per carrier (Telegram `author_id`; gitbus alias); one check `may_command(principal, action)`; admin test reuses `_bot_account_post`; temporary coordinator-relay row for tiers 1–2 (never 3) until 3.2. | new `swarmly/telegram/authority.py`, `channel.py` (call sites), `config.py` (`desk.user_id`) | M | Table-driven tests for every tier × principal; `by=` and a synthetic `author_id` never grant; `sender_chat`/forward never the admin; today's dashboard Pause and settings still work through the coordinator; `desk.user_id` unset grants no desk authority; a Telegram note from `desk.user_id` gets tiers 0–2; a gitbus-carried note never exceeds tier 0 plus the relay row, whatever alias it claims. |
| 1.3a | **Quarantine record and ingress drop.** Evidence-bound `quarantine/<alias>` (self on trip; a peer on an inbound hit, with the honeytoken id); a quarantined bot's messages, notes, STATE writes and lease claims dropped before any side effect. | `channel.py`, `state_link.py`, `routing.py` | M | Tests: each ingress kind from a quarantined bot ignored; a record without the writer's own evidence, or whose `message_id`/sender does not match the peer's copy, ignored; a self-written record is accepted without a message; a DM-borne hit stays local until corroborated; the elected release card of a quarantined bot is the only message parsed (event id and code only, no route, no agent), any other card from it ignored; a quarantined bot cannot write quarantines; the desk cannot be quarantined. |
| 1.3b | **Quarantine in the gate and owed rows.** Quarantined bots' ASSIGN lines and PR verdicts ignored; the transport writes the quarantine set to a local file the offline gate reads; owed rows reassigned by the coordinator. | `merge_gate.py`, `guard.py`, `channel.py`, `owed.py` | M | Tests: a verdict signed by a quarantined bot does not count; an ASSIGN from one is ignored; its owed rows move. |
| 1.4 | **Unquarantine with a code.** One release card per quarantine event, by the §4.4 election (a quarantined bot only when no other is online); first card per event wins; `/unquarantine@bot <code>`; single-use, replay-safe; peers verify sender id and code. | `channel.py`, `commands.py` | M | Tests: wrong, expired, replayed code; non-admin; anonymous admin; peer bot: all refused; a quarantined bot's card is ignored while a non-quarantined bot is online, and used when none is; two peers posting at once leave one card in force; end to end on a one-host swarm (every bot quarantined), the elected quarantined bot's card is verified by its peers and the admin's code clears them all. The admin with the code releases every alias of the event everywhere; `/release` still lifts `/hold`. |
| 1.5 | **Same-host quarantine** (`security.quarantine_host`). Pulse carries an HMAC host fingerprint. | `channel.py`, `config.py` | S | Tests: one trip quarantines every bot with the same fingerprint when on, none when off; a fingerprint not made with the host secret does not match. |

**Gate:** a drill on the real swarm: plant-and-trip a honeytoken on one bot; its host peers are
quarantined and the others ignore them; a dashboard Resume (the coordinator's page **and** the frozen
bot's own page) is refused; no bot and no page can release it; the admin's
`/unquarantine@bot <code>` does, once. Then a **single-host** case: trip a bot with every online
bot on that host (quarantine_host on), a card still appears, and the admin's code releases them.

### Phase 2: the desk, read-only (§3, §9)

| # | Slice | Files | Size | Done when |
|---|---|---|---|---|
| 2.1 | **Split the page into static files** (`swarmly/telegram/web/`), no visible change. | `webui.py`, new `web/`, `pyproject.toml` | M | `/`, `/app.js`, `/style.css` served with the right types; a test builds the wheel and finds them. |
| 2.2 | **Desk process skeleton.** `swarmly-telegram desk run`, `desk.yaml` schema, own bot token, connects, reads updates. | new `swarmly/telegram/desk/{__init__,config,app}.py`, `cli.py` | M | Starts with a fake bot; `check` validates `desk.yaml`. |
| 2.3 | **Desk reads the store and pulses** (state_link read-only, rebuild from pin; pulses from Telegram or refs). | `desk/state.py`, `state_link.py` (read-only flag) | M | With recorded updates, the desk's view equals a worker's. |
| 2.4 | **Desk serves the page read-only**, Mini App `initData` with its own token. | `desk/app.py`, `webui.py` | S | Page renders from the desk with every worker stopped. |
| 2.5 | **Local token.** | new `swarmly/telegram/localtoken.py`, `desk/app.py`, `cli.py` (`desk url`, `desk token --rotate`) | M | Tests from §9: loopback peer + Host → admin; rewritten Host → refused; cross-origin → refused; rotation. |
| 2.6 | **Desk health and worker fallback.** Desk pulse; workers note "desk down"; read-only fallback served by the lease holder only (no local token — #592), with banner; port released when the desk returns. Reuses #555's serving code, without its write changes. | `channel.py`, `webui.py` | M | Tests: desk silent 3 min → fallback serves read-only; desk back → fallback stops; fallback refuses every POST; a non-holder never binds. |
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
| 4.1 | Record v2 (`state`, `members`), compatibility, `state` vs `enabled` precedence. | `projects.py`, `config.py`, `commands.py` | S | Round-trips; old records read correctly; `state` wins when both disagree; `/project enable|disable` write `state`. |
| 4.2 | Add from URL, key, reachability check. | `projects.py`, `commands.py` | S | URL shapes, duplicates, 404 message. |
| 4.3 | Pause, resume, archive and their effects. | `channel.py`, `projects.py` | M | Paused reply, poll skip, owed closed, archive hidden. |
| 4.4 | Assign, unassign, change roles, set order. Compatibility table enforced. | `commands.py`, `channel.py`, new `swarmly/telegram/role_rules.py` | S | Admin only; exactly one coordinator; coordinator + developer refused; table-driven tests. |
| 4.5 | Per-bot checkout on assignment (§5.3). | `config.py`, `projects.py`, `channel.py` | M | Unassigned never clones; `<key>-<alias>` kept; `adapter.cwd` reused when it is the repo; the fallback never resolves inside a work tree; override wins. |
| 4.6 | Desk actions for projects. | `desk/actions.py` | S | Each project action from the page writes the store. |

**Gate:** add a real project from the page, assign two bots, see both clone, pause it, resume it.

### Phase 5: per-project coordination (§6)

| # | Slice | Files | Size | Done when |
|---|---|---|---|---|
| 5.1 | **Non-member IGNORE** in `routing.decide`; membership in owed/WAIT/poll. | `routing.py`, `channel.py` | M | Tests: peer, coordinator and ASSIGN to a non-member all ignored with zero adapter calls; admin gets the one line. |
| 5.2 | **Roles per project at turn time.** A turn's role brief combines the bot's roles in that project. | `channel.py` (`_role`, `_role_brief`), `config.py` | S | Turn carries every project role; General uses `agent.role`. |
| 5.3a | **Project lease** `lease/<key>`, store only (`state.lease: store` precondition). | `store_lease.py`, `channel.py` | S | Members only; claim, renew and expire; refused without the store lease. |
| 5.3b | **Succession and hand-back** by member order, at the round boundary. | `store_lease.py`, `channel.py` | S | Failover to the next member up; hand-back when the coordinator returns; derived auto-pause when the survivor would hold coordinator + developer. |
| 5.3c | **Swarm lease stops dispatching projects.** | `lease.py`, `channel.py`, `routing.py` | S | Project topics route by the project lease; General by the swarm lease. |
| 5.4 | **Project brief** prepended in code, session-cached, capped. | new `swarmly/telegram/project_brief.py`, `channel.py` | S | Brief built from store; sent once per session; under the cap. |
| 5.5 | **Hand-over post** to the acting coordinator; per-project `lessons`. | `channel.py`, `topic_memory.py` | S | Acting coordinator's first turn sees the brief and round state. |
| 5.6 | **Per-PR separation in the merge gate** (author gives no verdict, merger is not the author; distinct reviewer and QA when 3+ eligible bots are up, else *single verifier*). Eligibility read from the snapshot taken at first review, written by the transport to a local file the gate reads. No Telegram cross-check (R6). | `merge_gate.py`, `push_checks.py`, `guard.py`, `channel.py` | M | Tests: author's own verdict refused; acting coordinator cannot merge its own PR; two-bot PR merges marked single verifier; with three bots eligible, same reviewer and QA refused; a peer going offline after review does not change the result. |
| 5.7 | **Security review required** for `security.review_paths`; `Security: pass/block` read by the gate. | `merge_gate.py`, `config.py` | S | PR touching a listed path cannot merge without a pass from a bot that is not the author. |
| 5.8 | **Role coverage**: needed roles per project, lend uncovered roles to online members by order and compatibility, return at round boundary, derived auto-pause (§6.2). | new `swarmly/telegram/role_rules.py` (shared with 4.4), `channel.py` | M | Tests: the two-bot and three-bot layouts of §6.2; one bot online auto-pauses without a store write and clears when a second returns; lent roles shown in the pulse. |
| 5.9 | **New role files** `architect.md`, `security-reviewer.md`; coordinator text for project coordination and acting coordinators; docs/ROLES.md. Protected: needs `/approve`. | `roles/*.md`, `docs/ROLES.md` | M | Admin-approved. |

**Gate:** two projects run at once with different coordinators; stopping one coordinator moves
only its project to the next member; a non-member bot spends zero tokens on either; the gate refuses a PR whose author also gave its verdict; with only two bots online (coordinator up) a project still runs a slice from issue to merge, and with the coordinator down it shows auto-paused.

### Phase 6: turns and costs (§7)

| # | Slice | Files | Size | Done when |
|---|---|---|---|---|
| 6.1 | Ledger v2 fields (incl. `turn_id`, `cost_kind`); old rows load. | `usage.py` | S | Round-trip; `tokens_in` still the sum; a missing kind stays `None`. |
| 6.2 | Adapters keep token kinds apart: rewrite `usage_tokens`, per-adapter capability table. | `adapters/*.py` | M | Per-adapter tests on recorded JSON; "not reported" (`None`) distinct from a reported `0`. |
| 6.3 | Record project, role, adapter, account at turn time. | `channel.py` | S | A project turn records them. |
| 6.4 | **Price book**: accounts, prices with `valid_from` and windows, matching, `/price`, `/account`. Shipped defaults each cite `source` and `as_of`. | new `swarmly/telegram/prices.py`, `prices.yaml`, `commands.py` | M | Matching (exact, glob, history, window) tests; a test fails any default row without a source, and a fixture test checks each shipped row against the page its `source`/`as_of` cites. |
| 6.5 | Cost estimate per turn. | `usage.py`, `channel.py` | S | Arithmetic incl. off-peak; unknown → `None`; a Claude-on-plan turn never lands in Spend. |
| 6.6 | Spool cursor in the pulse, desk ack in the desk's pulse (per-alias cursor map) and backfill; desk ledger de-duplicates by `turn_id`. | `channel.py`, `desk/ledger.py` | M | A burst of more than 10 turns arrives whole over later beats; restart-safe de-dup. |
| 6.7 | Plan-fee allocation and plan use. | `desk/costs.py` | S | Month allocation tests; first month marked partial; quota shown where reported. |
| 6.8 | "Check prices" diff from LiteLLM/OpenRouter, accepted row by row. | `desk/price_check.py` | M | Diff from a recorded fixture; nothing applied without acceptance; a malformed upstream is refused. |

**Gate:** a week of real turns, from the desk's spool-backed ledger, shows spend for the DeepSeek
and Reasonix bots matching their provider dashboards within 5%, and plan use for the subscription
bots.

### Phase 7: the page (§8)

| # | Slice | Files | Size | Done when |
|---|---|---|---|---|
| 7.0 | **Browser test harness** (Playwright in an optional test extra and a CI job), or, if the admin prefers no browser in CI, server-rendered HTML assertions instead. | `pyproject.toml`, `.github/**` (protected: `/approve`), tests | S | One smoke test runs in CI against a fake provider. |
| 7.1 | API endpoints (§10). | `desk/app.py` | M | Auth tests; no identifiers in output. |
| 7.2 | Tabs and Overview. | `web/*` | M | Smoke test on the 7.0 harness. |
| 7.3 | Projects tab. | `web/*` | M | Each action calls the right endpoint. |
| 7.4 | Turns & costs tab. | `web/*` | M | Filters; reported / est. / API-eq. labels; three totals. |
| 7.5 | Bots tab (incl. quarantine and "Release in Telegram") and Settings (accounts, price book, diff). | `web/*` | M | Smoke tests on the 7.0 harness. |
| 7.6 | Docs: dashboard, desk, projects, commands, honeytokens (`/unquarantine` flow). | docs | S | Every new command and endpoint documented. |

**Gate:** the admin runs the swarm for a day from the page alone.

**Parallel work.** Within a phase, slices without a file in common may run in parallel (e.g. 2.1
beside 2.2; 6.1, 6.2 and 6.4 beside each other). Phases 4 and 6 may overlap once Phase 3's gate is
passed, except for their `channel.py` slices, which run in one lane (4.3 → 4.4 → 4.5 → 6.3 → 6.5 → 6.6) because
the file is ~16k lines and parallel PRs on it conflict; Phase 5 needs 4.
