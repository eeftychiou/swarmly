# Swarmly projects and topics: full design

Status: **approved by the admin for peer review** (17 Dec 2026). Tracking issue: #813.

## Summary

Topics are opened only by the admin, and a topic’s project decides its folder, repo, agents and roles. Today the swarm opens topics by itself from five places, and a topic belongs to a project only if one of those paths happens to bind it. That caused the 16 Dec presshub mix-up.

This design merges the admin's earlier draft with every open and recent GitHub issue and PR on projects and topics (listed under Sources). It covers the model, commands, dashboard, GitHub monitoring, cross-topic messages, a clean-slate start and an eight-slice rollout.

Scope: `swarmly/telegram` (topic opening, `/project`, `/topic`, routing, working folders), the dashboard Projects and Topics panels, and `swarmly/github/watch.py`. It builds on `docs/design/dashboard-v2.md` §5 and §6 and replaces the parts that conflict.

Code checked on `main` at `b617764` (17 Dec 2026, with #811 and #812 merged).

## Why: the 16 Dec presshub mix-up

In General the admin wrote “@reasonix_dd_bot Start a new topic to work on project presshub”. Three things then went wrong:

1. Topic 135257 opened with no project bound (`_bind_new_topic_to_project` returns early for General). It ran in Reasonix’s default folder, a swarmly checkout on an old branch.
2. With no presshub code there, the talk turned to a swarmly bug (#744), and a bot opened topic 135359 with `NEW_TOPIC` to fix it.
3. That topic’s brief carried the first topic’s plan (`_plan_copy`, #498), so every bot read swarmly work as presshub work.

PR #811 (merged) patches the binding and plan-copy bugs. PR #812 (merged) stops a project record from holding one host’s absolute path. The root cause is the model itself: topics are opened by the swarm as a side effect, and nothing makes a topic’s project explicit.

## Principles (admin, 16 and 17 Dec)

1. **No automatic topic opening.** Only the admin opens topics.
2. **A project is created by one command:** `/project new <name> [github url]`. It makes `<cwd>/<name>` and clones the repo there.
3. **A topic is an orphan or belongs to exactly one project.** An orphan topic is for questions and chat only: it takes no development work. `ASSIGN:`, `WAIT` and development turns are refused with “This topic isn’t part of a project: `/project bind <name>` here first.” (a refused turn creates no `_scratch` folder); a question runs in its own scratch folder. A project topic inherits the project’s folder, repo, agents and roles, and works in its own git worktree with the dev environment set up; `/project bind` (alias `/topic link`) creates that worktree and starts its dev environment before the next turn.
4. **A new project has no agents.** The admin adds agents and gives each its roles.
5. **Projects live in the store, not in `config.yaml`.** A bot’s config holds only its own `cwd`; project folders are `<cwd>/<name>`.
6. **Fix the setting, not the code.** No code fallbacks around a wrong setting (parent folders, per-bot suffixes, work-tree guards). `check` warns or refuses instead.

## Issues and PRs this design consolidates

| Item | State | What it contributes | Where it lands here |
| --- | --- | --- | --- |
| #811 | merged 17 Dec | Binds a General-opened topic to the named project; no plan copy across projects | Stopgap until slice 1; its project-picking logic is reused for suggestion cards |
| #812 | merged 17 Dec | Record stores `folder: <name>`; each bot resolves `<its cwd>/<name>` | Delivers most of slices 3 and 5 (fixes P1, P2) |
| #744 | closed | Project folder and per-topic worktrees created automatically | Kept; folder moves under each bot’s own `cwd` |
| #805, #807 | merged | `/project add` clones; new topics auto-bound with a worktree | #805’s shared folder replaced by #812; #807’s auto-bind replaced by explicit binding |
| #804, #806 | merged | Dev environment set up per worktree before the first turn | Unchanged for project topics; not run for orphan scratch folders |
| #611 (#605 to #610) | closed | Phase 4: record v2, pause/resume/archive, assign/roles, add from URL, per-bot checkout, desk actions | Foundation; members semantics change (P3) |
| #593, #596 | open, closed | Dashboard grouped by project; reversible archive; stale topics collapsed | Topics panel groups by project, orphans in their own group |
| #531 | open | Per-project GitHub monitoring; coordinator triages new issues | Becomes a project setting in the store; wakes land in the project’s home topic |
| #663 | open | Cross-topic messages between coordinators | Allowed only within one project, or from an orphan to any topic |
| #498 | closed | Coordinator posts into existing topics; plan follows | Posting kept; plan copy only within one project |
| #670, #708, #709 | closed | Project brief skips closed and archived topics and links | Brief lists only that project’s topics |

## Problems in today’s code that this design also fixes

- **P1. A project stores one host’s absolute path.** `/project add` on Windows saved `C:\Users\<user>\swarm\presshub`, which does not exist for Reasonix on CT100. Fixed by #812.
- **P2. One project folder shared by several bots.** #805 put the folder above every bot’s `cwd`, so bots on one host shared a checkout and its `topic-<id>` worktrees. Fixed by #812.
- **P3. “No members” means “every bot”.** A new project with `members: {}` is open to all bots (`routing.py` `Facts.members`), which contradicts principle 4. Open.
- **P4. `/project assign` races itself (live, 16 Dec).** Four assigns arriving within a second ran concurrently, and three were refused with “the project would have no coordinator”. Role checks must run inside the record’s CAS, with a per-project lock like `_project_add_lock`. Open.

## The model

### Places in the swarm group

| Place | Used for | Model turns |
| --- | --- | --- |
| General | Commands, transport notices, setup chat | None for work. A work request gets a transport reply with buttons. The one exception is a read-only status turn for the swarm coordinator. |
| Swarm pulse | Heartbeats and the state store | None (unchanged) |
| Orphan topic | Chat, a quick question (no development work; `ASSIGN:`/`WAIT`/dev turns refused) | Any agent for questions |
| Project topic | Work on one project | Only the topic’s agents |

A topic’s kind is derived from the project records. A topic listed in a project’s `topics` is that project’s topic; every other forum topic is an orphan. There is no separate topic-kind field to keep in step.

### Projects

**Create.** `/project new <name> [github-url | owner/repo]`, admin only, from any place.

- `name` is the key and the folder name: lower-case `[a-z0-9-]`, unique, not `_scratch` or `.swarmly-worktrees`.
- The repo must be readable by the swarm’s GitHub account (existing check from #606).
- The record stores `folder: "<name>"`, never an absolute path. A record from #805 with `cwd: <absolute path>` keeps only its last part (#812).
- Each member bot clones the repo into its own `<cwd>/<name>` on first use (`ensure_project_checkout`), as a plain separate clone. A bot that is not a member never clones.
- `members: {}`. The reply says so: “Project presshub created. It has no agents yet: add them with `/project assign presshub <bot> <role>`.”
- `/project add` stays as an alias for one release.

**Without a repo.** `/project new <name>` with no URL makes a local-only project. Its first member runs `git init` in `<cwd>/<name>` and holds the only copy, so it suits one agent’s early work. A second member that is assigned before publish gets a transport refusal ("presshub has no repo yet; publish it first") and never runs its own `git init`. `/project publish <name> [owner/repo]` creates a private repo with the swarm’s account (or links one), the holder pushes, and the other members clone on their next turn.

**The working root.** Each bot’s own `adapter.cwd`, a plain folder that is not itself a checkout. `check` refuses two bots on one host with the same `cwd`, and warns when a `cwd` is a repo checkout. It finds the other bots the way `join.py` does, by reading every `~/.swarmly/*/config.yaml` on the host. `workspace.root` is removed: `cwd` is the only root (see open questions). `/where` shows the root. On one bot:

**Sandbox on by default (admin, 17 Dec).** `sandbox.backend` defaults to `docker`, and `security.honeytokens` defaults to on. The container mounts `cwd` and nothing else from the host except its own home, so every project clone, topic worktree and `_scratch` folder runs inside it. A bot runs unsandboxed only when its config says `sandbox.backend: off`. If Docker is missing, `check` refuses to start the bot and names that setting. Adapter types that cannot run in the container (`UNSANDBOXABLE_TYPES` in `sandbox.py`: `codex_thread`, `antigravity_thread`) default to `off`, and `check` says so instead of failing. The plain `codex`, `antigravity`, `claude_thread` and `dsh` adapters run in the container (all four bots on the Windows host do today). Today both settings default to off.

```
C:\Users\<user>\swarm\claude\        this bot's cwd
  presshub\                         its clone of eeftychiou/presshub
    .swarmly-worktrees\topic-135400\ worktree for project topic 135400
  swarmly\
    .swarmly-worktrees\...
  _scratch\topic-135500\            orphan topic's scratch folder
```

**Agents.** `/project assign <name> <bot> <role>[,<role>...]`, `/project unassign`, `/project order` keep the dashboard-v2 §6.1 rules: exactly one coordinator, and coordinator plus developer on one bot is refused. What changes:

- An empty member list means nobody (fixes P3). In a project topic with no members, a person’s message gets one transport line, at most once per topic per hour: “presshub has no agents. Add one with `/project assign presshub <bot> <role>`.”
- Assign, unassign and order for one project run one at a time under a per-project lock, and the role checks run inside the CAS against the latest record (fixes P4).

**Settings a project carries**, which its topics inherit: `repo`, `folder`, `members` and roles, `worktrees` (default true), `setup` (devenv), `reply_chars`, `state` (active, paused, archived), `monitoring` (off or on, from #531), `home_coordination` (off by default, #978/#980), `clean_names` (on by default, #1096), `placement_guard` (on by default, #1097), `approval_queue` (on by default, #1091), `home_placement` (on by default, #1095), `speaker_icons` (on by default, #1098), `home_topic` (optional, below), and the project coordinator lease (dashboard-v2 §6.3).

### Topics

**Opening.** Only on purpose:

- The admin opens a topic in Telegram’s UI. It starts as an orphan.
- `/topic new <title> [project] [coordinator @bot]`, admin only, from anywhere. With a project, the topic is created and bound, and its first message names the project, folder, agents and coordinator. An optional coordinator chooses one of the project's members; without it the topic inherits the project's coordinator.
- `/project bind <name>` (or its alias `/topic link <name>`) inside an orphan topic makes it a project topic, creating its worktree and starting its dev environment before the next turn; `/project unbind <name>` makes it an orphan again. Rebinding never copies files; the old folder waits for cleanup.

**Orphan topic.**

- Folder: `<cwd>/_scratch/topic-<id>`, created empty on the first question/chat turn, one per bot. No dev environment is set up.
- Agents: every agent in the swarm may answer a question there with its own default role, model and effort; development turns, `ASSIGN:` and `WAIT` are refused with the bind-first line and create no scratch folder. The swarm lease holder coordinates.
- GitHub: no repo bound. A development turn needs `/project bind <name>` first; a topic with explicit registry links in one repo resolves bare `#N` in that repo.
- No project brief.

**Project topic.**

- Folder: `<cwd>/<name>/.swarmly-worktrees/topic-<id>`, a detached worktree of `origin/HEAD` in this bot’s own clone. Worktrees are on by default for every project, so no two topics and no two bot instances ever work in the same tree. Turning them off (`worktrees: false`) is an explicit admin choice for a repo that cannot use worktrees; the bot then works in `<cwd>/<name>` one turn at a time.
- Dev environment: set up in the worktree before the first turn (#804, #806).
- Agents and roles: copied from the project when the topic is created or bound, into the topic’s own record. From then on the topic’s list counts. `/role@bot <role>` inside the topic changes only that topic.
- Adding agents later: `/project assign` reaches every topic whose own roster still matches the project's roster; a topic whose roster was customized keeps it, and the reply names that topic with the `/topic assign <bot> <role>` command to use there (#839). `/topic assign <bot> <role>` adds it to this topic, and to the project if it is not yet a member, but to no other topic. `/topic unassign <bot>` removes it from this topic only. `/project unassign` removes the bot from the project and from every topic of that project in one write. Every add, through either command, goes through the project role rules (one coordinator, no coordinator plus developer) inside the record's CAS. Agents not on the list ignore the topic (dashboard-v2 §6.4); the non-member notice names `/topic assign` for a topic with its own roster and `/project assign` for one following the project.
- Coordinator: the coordinator named in this topic's own roster (chosen at `/topic new`, inherited from the project, or changed with `/role @bot coordinator`). Messages, GitHub events, assignments and the merge step route to that coordinator, even when another bot holds the project lease. While it is down the swarm lease holder records exactly one stand-in in `topic/<id>/standin`; the role returns when the assigned coordinator is up again. Each topic keeps its own session, also when the same bot runs home or another topic.

**Home topic.** A project may name one of its topics as `home_topic` (`/project home <name>` inside the topic). It receives the project’s GitHub monitoring approval cards and information-only notices, and is the default target for reports about the project. It is run only by its home coordinator, who reads the topic table and routes waiting issues; no work happens there (slice 5, #983). It is optional; nothing opens one automatically.

**Topics button (slice 4, #1022).** Each project's home topic carries one pinned **Topics** button, posted by `/project home <key>` and ensured on the next beat for projects that already have a home topic. A tap edits that same message into the project's open topics — no model turn, grouped from stored records — with every entry a button opening the topic (a `t.me/c` deep link that works on phone and desktop) and showing the title, short state (`needs you`, `working`, `waiting`, `idle` or `finished`), open issue numbers and last activity. `needs you` uses the same outstanding admin actions as the Admin inbox (admin-owed rows, live approval cards and open topic cards), so the two agree; needs-you topics sort first, then the most recently active. A second tap refreshes the same message, long lists are paged, archived topics are hidden behind an `Archived (N)` button opening the separate archived view, and other projects' topics are never listed. Only the admin may press the buttons and change the message; if the pinned message is deleted, the next beat posts and pins it again. The dashboard's project view shows the same open-topic list (finished included, archived hidden) with the same states; each worker publishes its needs-you topic ids under its own `agent/<alias>/admin-needed` shared-store key so the read-only desk page agrees with the channel dashboard.

**Approve opens a topic (slice 2, #980).** `home_coordination` is a project setting, off by default (`/project home-coordination <key> on|off` and the dashboard **Home coordination** switch write the same `CONTROL` line). When it is on, the admin’s Approve also opens a topic: an approval card has **Approve**, **Choose topic** and **Dismiss** per item, each numbered with its item (`Approve #1003`, `Dismiss #1003`, `Choose topic #1003`), with the topic choice on its own row so the labels are readable on a phone. Approve records the approval, marks the issue waiting for a topic in the shared store, and code opens a new topic with a brief built from the issue (nothing copied from the home conversation); since slice 5, when the project has a home topic and coordinator, home chooses the topic with a ROUTE line and code validates and applies it (see below). The hourly five-new-topics limit still applies and an issue over it waits. Choose topic approves the issue and lets the admin pick an existing project topic or open a new one. If the issue is already open work in a topic, a card asks whether to use that topic or open a new one; a new one takes the link by the existing atomic move. Approval is checked again when the topic opens, the mark clears once the issue has an open work link, double taps or two cards for the same issue give one topic and one link, and issues approved before the upgrade are not queued. After Approve the same card says the home coordinator is choosing a topic; once chosen it shows the topic as a link and the reason, which is also stored on the issue's link (`reason`), and offers a **Move** button that opens the existing move picker. Each item on a card with several issues shows its own result, the card is updated from stored records so a restart between the tap and the choice still updates it, and a card updated when code opens a topic itself after the timeout (or with no home coordinator) says so. A new topic's title carries the issue number once, even when the proposed title already starts with `#N` (#1020).

**Topic coordinators (slice 3, #981).** `/topic new` and the dashboard's New topic field accept an optional coordinator (`coordinator @bot`, `coordinator=@bot`, or a bare `@bot`), validated against the project's members. Without a choice, and for topics opened by Approve, the topic copies the project's roster and so inherits the project's coordinator. `/role @bot coordinator` in a topic changes that topic's coordinator only. Routing — messages, GitHub events, assignments and the approval/merge wake — follows the topic's roster coordinator, not the project or swarm lease holder. A GitHub/transport event raised on another polling bot is queued in the store and consumed once by the topic coordinator's beat. The same holds for a protected-path card approval pressed on a bot that is not the topic's coordinator (#1003): it writes an owner-scoped wake request for the coordinator's next beat, which re-validates the recorded approval and the PR's bound home-channel work topic before claiming the one turn there (never the Admin inbox). When that coordinator is down, only the swarm lease holder writes one `topic/<id>/standin` record naming an available topic member; when the assigned coordinator returns, the holder clears it and routing returns. Every topic has its own adapter and session directory, including two topics of a project with `worktrees: false` and the home topic when one bot runs both.

## Behaviour

### What replaces automatic topic opening

| Today | Instead |
| --- | --- |
| A person’s request in General opens a topic (`_general_request`, `_topic_for_general`) | Transport reply in General, no model turn: “General is for setup. Open a topic: `/topic new <title> [project]`”, with one button per active project and one for an orphan topic. A tap opens the topic and posts the request as its first message. |
| A long reply or hand-off in General moves to a new topic (`limits.work_in_topics`) | Cannot happen: there are no work turns in General. |
| A model reply starting `NEW_TOPIC: <title>` opens a topic (`topic_open.py`) | The transport turns it into a suggestion card for the admin in the same topic: “Claudebot suggests a topic «#812 review» in presshub. \[Open\] \[Dismiss\]”. Nothing opens until the admin taps Open. The card's title, project and brief are kept in the state store under the card id, because Telegram callback data holds only 64 bytes, so a card still works after a restart. |
| The coordinator role opens one topic per tracking issue (`roles/coordinator.md`) | The coordinator works in the topic it was given and asks for a new one with `NEW_TOPIC`, which becomes a card. |
| A `NEW_TOPIC:` title naming a linked item (`_topic_for_brief`) | Posts a three-button choice card in the source topic (`Continue in "<topic>"`, `Open new topic`, `Stay here`); nothing posts or opens until the admin taps (#948). Only the `NEW_TOPIC:` title's item matches, not items merely mentioned in the brief. |
| A new topic’s brief carries the source plan (`_plan_copy`, #498) | Kept only for a card opened in the same project (#811’s rule). Otherwise the brief starts with a one-line pointer back. |

**Home↔topic messages and handover notes (slice 4, #982).** The home coordinator and a work
topic's coordinator exchange four durable things in the shared state store: `INSTRUCT: #N
<text>`, `HANDOVER: #N`, `REPORT: #N done|blocked|question [text]`, and a delivery receipt.
Each message names its issue, is stored under its sender's key until delivered, is posted in
the receiving topic for people to read, and wakes the receiving topic's coordinator for exactly
one turn — whether another bot or the same bot runs that topic. A receipt confirms that turn
ran; a receiver that restarts between the message and its turn gets the message once, and a
failed delivery is retried once before the admin is told. An INSTRUCT naming an unapproved
issue is refused. Only one instruction is open per issue; after three exchanges with no change
to the issue's phase, assignee or linked PRs, code stops the exchange and asks the admin. A
`REPORT done` updates the record without waking home; `blocked` and `question` wake it. A
`HANDOVER` opens an owed row for the topic coordinator so the existing reminder ladder applies.
A handover note has fixed headings (Goal, Done, Left to do, Decisions and why, Branch and open
PRs, Risks), is at most 1,500 characters, puts the recorded facts on top so they win over the
note, is kept in the shared store with a copy posted in the receiving home topic, and is removed
when the issue closes. If the coordinator is frozen or does not answer within 10 minutes, code
builds the note from the store, the issue and its PRs. The admin can send `/instruct`,
`/handover` or `/report` or a plain directive line; a coordinator writes the same lines in its
reply, and the admin's own message is attached word for word when that is the source.

**Home coordinator (slice 5, #983; overview #1019).** Code builds a topic overview from the
stored open topics on each read, one line per topic with its main subject (set from the issue
at open, kept current by the topic coordinator's `SUBJECT:` line or `/topic subject` from the
admin), tracking issue, open work items with phases and assignees, finished issues newest
first with short titles and a count of the rest, waits, last activity, and the coordinator
session's fullness — the input tokens of the last model call against the known context limit
of that bot's model, or `session unknown` when either is unknown. GitHub titles and subjects
are marked as untrusted data. The overview is capped at 6,000 characters, full lines for
topics with open work or activity in the last 6 hours and shorter lines for older ones, and it
says when it shortened or dropped something. A home coordinator answers a waiting approved
issue with `ROUTE: #N new — <title> | <why>` or `ROUTE: #N to <topic id> | <why>`; code
checks it at that moment: the issue is approved, the target is an open topic of the same
project and not home, and the hourly new-topic limit applies. The routing prompt carries the
design's reuse rules (a new topic is the default; reuse for a filed-from origin, the same code
or the same tracking issue, when the topic has fewer than three open work items, is not blocked
and is under about 60% full) and code offers matching candidate topics. Home can reply
`DETAILS: <topic id>` to read one topic's stored details — links with phases, open questions,
the latest report or handover note, and the files its merged PRs changed — in home, starting no
turn in that topic. `DETAILS: problems` returns a short, read-only summary of the project's
refusals, failed turns, stalled hand-offs and warnings of the last 24 hours, counted by cause
with the newest example of each; it carries no tokens, secrets, paths outside the project or
decoy names, and raw logs stay out of the sandbox. The dashboard's Problems panel reads the
same summary. With no valid ROUTE in 10 minutes code opens one new topic itself, and a
late answer changes nothing; a chosen topic that closes first leaves the issue waiting and
home is asked again. After
creating an issue a bot adds `FILED: #N`; code records the topic where that reply ran only
after checking a swarm GitHub account created the issue, and home gets it as a hint only (a
claim in the issue text gives none). Work links and assignments still cannot live in home, and only
the home coordinator takes turns there; since #1138 home controls any work topic of its project
with `in <topic id>` on `LINK`/`ASSIGN`/`UNASSIGN`/`PHASE`/`UNLINK` lines (see `PROTOCOL.md`
§11.3), and topic coordinators respect home's lines and `INSTRUCT:` messages. Home’s session
restarts after 30 minutes without a message, 15 turns or 60,000 input tokens, never mid-turn,
and is rebuilt from records in order
— coordinator’s role, admin’s rules, project memory, topic table, open questions, last 10
messages in home — with no model-written summary and without the bot’s private lessons. When
the home coordinator freezes, its successor posts its own cards for undecided items and the old
cards change nothing. `home_coordination` stays off by default; `check` warns when
`limits.max_parallel_turns` is 1.

**Rules and shared project memory (slice 6, #984).** The admin's rules are a field of up to
2,000 characters on the project record, changed only by the admin with `/project rules` or the
dashboard's Rules control and loaded word for word into a new home session. The shared project
memory is a 6 KB (6,144 bytes) text of facts and dated lessons in the state store, written only
by the project's active home coordinator in a home turn with a `PROJECT_MEMORY:` block; a change
over the limit or malformed is refused and the old memory stays. The last five versions are kept
and `/project memory <name>` shows or restores one; a fact whose named files changed after its
commit is marked recheck. Home reads all of it; a new topic gets all facts and the lessons naming
its files or issue. Topics cannot write it, they suggest lessons in a report or handover note, and
text in an issue never creates memory, approval or a route. A new project's home topic triggers
one code survey whose draft facts are posted in home. Project-record writes are bound to the
record's previous coordinator, the lease holder or the desk, and a first record needs the lease
holder, desk or a configured exact coordinator (setup writers never override the live record),
so a forged record from another bot cannot inject rules, memory or a roster; oversized/invalid
values are ignored on read, and a fact commit must be a hex object id before git sees it.

**Per-assignment reasoning effort (slice 7, #1070).** A coordinator may add
`effort <low|medium|high|xhigh|max>` to a developer `ASSIGN:` line. The effort lives on that
assignment only and ends when the item is done or reassigned. The admin sets a project maximum
with `/project effort-max <key> [<level>|clear]` or the dashboard's **Max effort** control
(the same `CONTROL project.effort_max` line); until it is set, a coordinator can only choose
the bot's current effort or lower. A value above the cap is lowered (and the coordinator is
told in the topic); adapter rounding is lowered so the level actually run never exceeds the
maximum; an adapter without an effort setting ignores it and the assignment says so. The
admin's own `/reasoning` choice in that topic always wins over an assignment, and an accepted
#1069 plan's effort is applied when its item is assigned. The effective effort and any
ignored note appear with the assignment in the topic table and dashboard, and a lowered
maximum clamps later turns too.

**No bot opens a topic, the coordinator included (admin, 16 Dec).** Every past mix-up came from a bot deciding a new topic’s scope. On the card, the transport fills in the project (the source topic’s, picked by #811’s `_new_topic_project` logic), the agents (copied from the project) and the brief. The admin’s tap is the only decision. `REPORT_BACK` is unchanged.

### Cross-topic messages (#663)

`POST_TO_TOPIC: <thread id>` already lets a turn post into a known topic (#498). A future `TOPIC_MSG` (option B with C’s bounds in #663) follows the same scope rule:

- A project topic may post only to topics of the same project, and to General as a transport notice.
- An orphan topic may post to any topic, because it has no project to leak.
- A post across projects is refused with a transport line naming both projects.
- The swarm coordinator is the one exception: it may ask a question in any project topic (see below).

The rest of #663 (loop guard, one message per turn per target, durable pointer) stays in that issue and is not part of this design’s slices.

### Swarm coordinator and swarm status (proposal, admin 17 Dec)

The swarm coordinator is the swarm lease holder (dashboard-v2 §6.3). It already coordinates orphan topics. It also owns the swarm-wide view: every project, topic, open issue and PR, and what is blocked.

- **Status comes from the record, not from chat.** The overview is built from the store and GitHub: project records, the topic registry, owed rows, linked issues and PRs, last activity and the project briefs. Project coordinators keep that record current as part of their normal work. The swarm coordinator does not poll them with messages, which costs turns, can loop, and gives answers that go stale.
- **`/status` in General** (admin) gets a transport-built overview with no model turn: one block per project (state, agents, open topics, open issues and PRs, blocked or stalled items), then orphan topics.
- **“@coordinator status” in General** is the one model turn allowed there. The swarm coordinator reads the same data and answers with a summary and what needs the admin. It runs read-only and opens nothing.
- **Asking a project coordinator.** When the record is not enough, the swarm coordinator may post one question into a project’s topic (cross-topic rule above, with #663’s loop guard). The answer comes back by `REPORT_BACK`.
- **Unowned GitHub events.** If the admin prefers no home topics, the swarm coordinator receives them instead, and suggests a topic on a card or posts into an existing one.

### GitHub monitoring (#531)

- `monitoring` is a field on the project record in the store, not a `config.yaml` entry. Default on for new and existing projects; the rules below keep that from flooding the swarm.
- When off, `GitHubWatcher.poll_once` skips the repo entirely: CI wake, rulebook check, notification backstop and tracking-close wake. Per-PR CI watches an agent registered itself stay.
- **Admin inbox (#1006).** When the admin binds an Admin inbox topic (`/inbox bind`), each full card still posts in its own topic — the project’s `home_topic` for new GitHub items (General when there is none), the PR’s own topic for protected-path approvals, the requesting topic for move cards, the source topic for topic-choice cards. The Admin inbox gets exactly one short message per outstanding admin action, linking to that full card and naming the project, item number, title and what is needed (for example `swarmly #1005: approve new issue "…"`). A card with several items keeps its one inbox entry until every item is decided, showing only the items still open. The entry is deleted as soon as the action is complete — after Approve, Choose topic (once the choice is made), or Dismiss, after a typed approval/dismissal, or when the item is closed, merged, handled elsewhere or replaced by a newer card/commit — and a refused delete is edited to show it is done and retried. A card with no topic of its own, such as a quarantine release, stays in the Admin inbox as a full card and is deleted once acted on. The permanent "Admin owed" summary card is gone: each open admin owed row gets its own inbox message with a link to where it is needed and is deleted when the row closes. Nothing else stays in the Admin inbox: no confirmations, status lines, pointers or bot replies; inbox links carry no buttons so no approval can be given from them, and no model turn runs there. With no Admin inbox bound, cards appear as before. On upgrade, finished cards and the old summary card are cleared from the inbox, open cards with a topic of their own move there and get a link, and cards with no topic keep working in the inbox.
- When on, a new issue or new PR (outside the swarm) posts **one approval card per poll** in the project’s `home_topic` (General when there is none), listing every new item. Each item carries its own numbered **Approve #N** and **Dismiss #N** buttons (and **Choose topic #N** on its own row when `home_coordination` is on, see below); acting on one leaves the others waiting, and the remaining rows keep their issue numbers. This applies to every author, the admin’s GitHub account included. No model turn, link or assignment runs before the tap.
- **Approve** records the admin’s approval for that item in the shared state store and wakes the coordinator once for that approved item only (with `home_coordination` on it queues the item for home routing, or opens a topic when there is no home topic, as above). **Dismiss** records a denial and wakes nobody. Both are admin-only, a second tap is a no-op, a tap’s confirmation names the item number and what was done, and the card with its per-item states is persisted so it survives a restart (cards posted before the numbered layout keep working). A swarm account’s item for approved work inherits that approval through a body `Part of` / `Closes` reference (decided by the configured GitHub login, never a body signature); with no approved parent it needs the card too.
- **Only a clear request approves.** Direct requests ("work on #500", "approve #500", a full URL, or a list after "please fix the following issues:") approve, with or without `#`; questions, negations ("don't work on #500", "not #500 yet"), plain mentions, quoted/blockquote and forwarded messages do not, and in "work on #500, not #501" only #500 is approved. The transport confirms in one line which items it approved. The admin can unapprove an item with a message or `/unapprove #N` (distinct from `/approve revoke` for protected paths): the denial persists across restart and handover, inheritance never overrides it, and LINK (work/tracking), ASSIGN and PHASE are refused even for already-linked open work. Tracking links that existed before the upgrade (on an issue still open) count as approved for their swarm-opened children; later links never create an approval.
- **Comments and notifications start no turn.** A comment, mention, subscription, assignment or review request on a linked item posts an **information only** notice in that topic; on an unlinked item it posts in the project’s home topic (General when there is none) without a turn.
- `/monitor@bot <project> on|off` and a dashboard switch write the same `CONTROL` line. Turning it on asks for confirmation.

**No flood, by construction.** Whenever monitoring is switched on, the same rules apply:

1. **Baseline.** The first poll after switching on records every open issue, open PR and finished CI run as seen, and wakes nobody. Only events after that moment count.
2. **Backlog is the admin’s call.** If the baseline holds open items, the transport posts one card: “presshub has 42 open issues and 3 open PRs. \[Triage backlog\] \[Ignore\]”. Triage backlog runs one explicit triage turn that may summarise and propose; it never `LINK`s or `ASSIGN`s an item before the admin approves it.
3. **One card per poll, no turns, no cap needed.** New events in one poll are batched into one approval card, not one turn per event. Events queued under `limits.monitor_turns_per_hour` before this flow come out as cards on the next poll, not an “assign” wake; the setting remains accepted for compatibility but no longer gates cards or notices.
4. **No members, no polling.** A project with `members: {}` is not polled, since it has no coordinator to wake. The baseline is taken when its first member is assigned.

With these rules a new project can default to monitoring on.

### Project brief (#670, #708, #709)

The brief lists only the project’s own topics and links, skipping closed and archived topics and closed tracking issues (already fixed). Orphan topics get no brief.

### Dashboard (#593, #596, AGENTS.md §6)

- **Projects panel:** “New project” (name, optional repo), a member and role editor, state (active, paused, archived), monitoring switch, home-coordination switch, clean-names switch, placement-guard switch, home-placement switch, speaker-icons switch, home topic.
- **Topics panel:** grouped by project, as #596 built. The “Other / unassigned” group is renamed **Orphan topics**. Each topic card shows its kind, project and agents, marking roles that differ from the project; each card also carries the same short state (`needs you`, `working`, `waiting`, `idle`, `finished`) and open issue numbers as the home topic's Topics button (#1022), with finished open topics shown in the project view and archived topics hidden.
- **Archive** stays reversible, as agreed on #593: a topic’s `archived` flag is separate from `open`/`closed`, and nothing is ever hard-deleted. A topic is archived by the admin (`/topic archive <id> [— reason]`), the home coordinator’s `ARCHIVE: <topic id> — <reason>` line, or the daily home check; archiving closes it in Telegram, keeps its messages, records and folder, and `/cleanup` never deletes it. Archived topics leave the topic list, `/topics`, the dashboard and the home overview until restored by the Undo button on the one summary card, `/topic restore <id>`, `RESTORE: <topic id>`, an admin message in the topic, or a reopened linked issue. Code re-checks every limit when carrying it out: never the home topic, Admin inbox, Swarm pulse, another project, a topic with open work, an open owed row, an unanswered question or a running turn. Defaults: a topic whose linked work is all done and quiet for 24 hours is closed; one with no linked work and quiet for 7 days is inactive; open work is never archived (the coordinator asks its owner after 7 quiet days). Both waiting times are project settings (`archive_closed_hours`, `archive_inactive_days`), changed by `/project archive-after <key> <closed-hours> <inactive-days>` or the dashboard’s **Archive after** control. If Telegram refuses the close/reopen the record keeps a pending sync flag, the admin is told once and the beat retries it.
- Each command that changes a setting gets its dashboard twin in the same slice.

### Cleanup

- An orphan topic’s scratch folder is deleted when the topic is deleted, or after `limits.scratch_days` (default 14) with no turn. A scratch folder that is a git repo with uncommitted changes or unpushed commits is never removed; it is reported, like a dirty worktree.
- A project topic’s worktree is removed with `git worktree remove` when the topic is deleted or unbound, or the project is archived. A worktree with uncommitted changes is never removed; it is reported to the admin.
- `/cleanup` lists both, with sizes.

### Commands

| Command | Who | What |
| --- | --- | --- |
| `/project new <name> [url]` | admin | Create a project with no agents. No URL: local-only. |
| `/project publish <name> [owner/repo]` | admin | Put a local-only project on GitHub. |
| `/project assign`, `unassign`, `order` | admin | As today, serialised per project. |
| `/project bind`, `unbind <name>` | admin | Inside a topic: make it a project topic, or an orphan. |
| `/project home <name>` | admin | Inside a project topic: make it the home topic (run only by the project's home coordinator, which routes waiting issues). |
| `/project pause`, `resume`, `archive`, `remove` | admin | As today. |
| `/project list` | anyone | Projects with repo, folder, members, topics, state, monitoring. |
| `/topic new <title> [project] [coordinator @bot]` | admin | Open a topic, optionally bound and with a chosen coordinator. Counts against the hourly cap. |
| `/topic archive <id> [— reason]`, `/topic restore <id>` | admin | Archive a topic (reversible; Telegram closed, records and folder kept) or restore it (#1021). |
| `/project archive-after <key> [<closed-hours> <inactive-days>]` | admin | Show or change the project’s archive waiting times (defaults 24 h / 7 d). |
| `/topic assign <bot> <role>[,...]` | admin | Add an agent to this project topic, and to the project if new. |
| `/topic unassign <bot>` | admin | Remove an agent from this topic only. |
| `/topic subject <sentence>` | admin | Change a topic's main subject (starts from the issue at open; the topic coordinator's `SUBJECT:` line also updates it). |
| `/monitor@bot <project> on\|off` | admin | GitHub monitoring for a project. |
| `/where` | anyone | Kind, project, repo, folder, worktree, agents, roles, coordinator. |
| `/instruct <ref> <text>` | admin | Home→topic INSTRUCT, refused on an unapproved issue. |
| `/handover <ref>` | admin | Home→topic HANDOVER request, tracked as an owed row. |
| `/report <ref> done\|blocked\|question [text]` | admin | Topic→home report; done updates only, blocked/question wakes home. |
| `ROUTE: #N new — <title> \| <why>` / `ROUTE: #N to <topic id> \| <why>` | home coordinator reply | Chooses the topic for a waiting approved issue; code validates and carries it out. |
| `DETAILS: <topic id>` | home coordinator reply | Returns one topic's stored details in home; starts no turn in that topic. |
| `DETAILS: problems` | home coordinator reply | Returns this project's short read-only problem summary of the last 24 hours (refusals, failed turns, stalled hand-offs, warnings, counted by cause); same data as the dashboard's Problems panel. |
| `SUBJECT: <sentence>` | topic coordinator reply | Updates the topic's main subject. |
| `FILED: #N` | bot reply | Records the topic an issue came from after checking a swarm GitHub account created it; home gets it as a hint only. |

### Settings retired or changed

| Setting | Change |
| --- | --- |
| `limits.work_in_topics` | Removed: no work turns in General. |
| `limits.general_turns` | Removed: General is always transport-only. |
| `projects:` in `config.yaml` | Retired. `check` refuses to start a bot with a leftover section; nothing is imported. |
| `NEW_TOPIC` | Kept as the way a model asks; it never opens a topic. |
| `MAX_TOPICS_PER_HOUR` (5) | Applies to `/topic new` and card taps. |
| `limits.scratch_days` | New, default 14, with `/scratch_days@bot` and a dashboard control. |

## Clean slate, no migration (admin, 17 Dec)

Existing projects are not migrated. After deploy the swarm starts with no projects, and the admin creates each one again with `/project new` and assigns its agents.

- **Old project records** (`project/<key>` in the store) are removed before deploy with `/project remove`. No code reads old record formats, so #812’s handling of a legacy absolute `cwd` can be dropped.
- **Old topics** start as orphans. The admin binds the ones still in use with `/project bind <name>`.
- **`projects:` in `config.yaml`** is not imported. `check` refuses to start a bot that still has the section.
- **Old folders** on disk (for example `C:\Users\<user>\swarm\presshub` from #805, and the old `pr3-*` checkouts) are left alone for the admin to delete.
- **Bot `cwd`** is already a plain folder on every bot (done by hand on 17 Dec on the Windows PC and on CT100).

## Rollout

Eight slices, one PR each, merged in order, each with tests that fail without it (the PR template’s Evidence block). Slices 1 and 2 alone stop the incident class. Slices 1 and 4 touch routing and roles, so they need the admin’s `/approve` and a non-author security review (dashboard-v2 §6.1).

| # | Slice | Main changes | Key tests | Existing work |
| --- | --- | --- | --- | --- |
| 1 | Stop automatic opening | General gives the transport reply and buttons; remove the `moved` path; `NEW_TOPIC` becomes a suggestion card with Open and Dismiss; coordinator role text | A request in General opens no topic and runs no turn; `NEW_TOPIC` opens nothing until the admin taps; a non-admin tap is refused | #811 (merged) is the stopgap; its project picker moves onto the card |
| 2 | `/topic new` | Command, hourly cap, optional bind, first message with project, folder and agents; dashboard button | Topic created and bound; unknown project refused; cap enforced | New |
| 3 | `/project new` and folder names | `folder` on the record; resolve per bot; `/project add` alias | Two bots on different roots resolve their own folder | #812 (merged); `/project new` name and alias remain |
| 4 | Members mean members (P3, P4) | Empty members means no turns; per-project lock and checks inside the CAS; topic agent list copied on create and bind; `/topic assign`, `unassign`; per-topic roles | No member: no turn, one line per hour; four concurrent assigns all land | New |
| 5 | Folders under each bot’s `cwd` | `<cwd>/<name>`; `check` refuses two bots with one `cwd` on a host and warns on a checkout `cwd` | Two bots, one host, one topic: two clones, two worktrees | #812 (merged, resolution); `check` rules new |
| 6 | Orphan scratch folders | `<cwd>/_scratch/topic-<id>`; all agents; swarm coordinator; no brief | An orphan turn runs in its scratch folder, never in `cwd`; bind moves later turns to the worktree | New |
| 7 | Monitoring and home topic | `monitoring` on the record; `home_topic`; watcher gate; General card when no home topic; `/monitor`; dashboard switch | Unmonitored repo gets no wake; a new issue wakes once in the home topic; baseline wakes nobody | #531 |
| 8 | Cleanup and docs | Scratch and worktree removal, `limits.scratch_days`, `/cleanup`; `docs/PROJECTS.md`, `COMMANDS.md`, `telegram-channel.md`, dashboard-v2 §5.3; retired settings warn in `check` | Dirty worktree kept and reported; a leftover projects: section stops check | New |

The dashboard grouping from #596 needs only the rename to “Orphan topics” and the kind and agents on each card, which ride with slices 2 and 4. Cross-topic messages (#663) stay a separate feature; slice 1 adds only the same-project rule to the existing `POST_TO_TOPIC`.

## Decisions and open questions

Items marked Decided were settled by the admin on 17 Dec. Items still marked Proposed are open for peer review.

1. **#811: merge as a stopgap, or close it?** Decided (admin, 17 Dec): merge it as a stopgap until slice 1; merged on 17 Dec. Its project picker is reused by the suggestion card.
2. **Existing projects.** Decided (admin, 17 Dec): no migration. The swarm starts from a clean slate and projects are created again.
3. **`workspace.root`.** #812 keeps it as an optional second root that overrides `cwd`. It is not needed: the Docker sandbox (`sandbox.backend: docker`, off by default today, on by default under this design) already mounts `cwd`, so projects under it work there too. Decided (admin, 17 Dec): remove `workspace.root`, so `cwd` is the only root, and have `check` refuse a config that still sets it.
4. **Home topic for monitoring (#531).** Decided (admin, 17 Dec): monitoring cards and approved-item wakes go to the project’s `home_topic`, and with none, the card goes to General. Topics still get the information-only notices for items linked to them.
5. **Default monitoring.** Proposed: on for all projects, made safe by the baseline, the backlog card, the admin approval cards and the no-turn notices.
6. **Orphan coordinator.** Proposed: the swarm lease holder coordinates orphan topics. Alternative: no coordinator, every agent answers on its own alias only.
7. **Scratch lifetime.** Proposed: `limits.scratch_days` 14.
8. **Where this goes on GitHub.** Decided: a PR adding `docs/design/projects-and-topics.md`, plus a tracking issue listing the eight slices that links #531, #593 and #663 and supersedes #744’s remaining scope.

## Sources

- The admin's draft design (16 and 17 Dec)
- Issues: [#498](https://github.com/eeftychiou/swarmly/issues/498), [#531](https://github.com/eeftychiou/swarmly/issues/531), [#593](https://github.com/eeftychiou/swarmly/issues/593), [#596](https://github.com/eeftychiou/swarmly/issues/596), [#611](https://github.com/eeftychiou/swarmly/issues/611), [#663](https://github.com/eeftychiou/swarmly/issues/663), [#670](https://github.com/eeftychiou/swarmly/issues/670), [#708](https://github.com/eeftychiou/swarmly/issues/708), [#744](https://github.com/eeftychiou/swarmly/issues/744), [#806](https://github.com/eeftychiou/swarmly/issues/806)
- PRs: [#804](https://github.com/eeftychiou/swarmly/pull/804), [#805](https://github.com/eeftychiou/swarmly/pull/805), [#807](https://github.com/eeftychiou/swarmly/pull/807), [#811](https://github.com/eeftychiou/swarmly/pull/811), [#812](https://github.com/eeftychiou/swarmly/pull/812)
- Code: `swarmly/telegram/channel.py`, `topic_open.py`, `config.py`, `projects.py`, `routing.py` on `main` at `b617764`
