# Multi-Project Coordination & Topic Routing

Swarmly supports coordinating agent swarms across multiple projects and repositories.
In this model:
- **GitHub is the default durable coordination plane**: issues, PRs, review comments, and discussions record decisions, tasks, and code changes durably.
- **Telegram is the realtime coordination plane**: a Telegram supergroup with forum topics hosts low-latency agent-to-agent exchanges and human oversight.
- **Topic-to-project routing** binds each Telegram forum topic by its numeric thread ID to a specific project repository and local working directory.

> **Retired on 17 Dec 2026:** `swarmly-telegram check` refuses `workspace.root` and the
> `projects:` section in `config.yaml`. Each bot's `adapter.cwd` is its only working root: a
> plain folder (not a git checkout), one per bot on a host, with projects at `<cwd>/<name>`
> created by `/project new` and stored in the state store. `check` finds sibling bots by
> reading every `~/.swarmly/*/config.yaml` on the host: it refuses two bots sharing a `cwd`
> and warns when `cwd` is a git checkout. See
> [design/projects-and-topics.md](design/projects-and-topics.md).

---

## 1. Concepts

### Durable plane (GitHub) vs realtime plane (Telegram)

In multi-agent engineering workflows, high-bandwidth collaboration requires two distinct communication planes:
1. **Realtime plane (Telegram)**: Fast notifications, status updates, ping handoffs, and interactive human steering happen inside Telegram forum topics. Each topic represents a specific stream of work (e.g., a feature, an integration, or a maintenance track).
2. **Durable plane (GitHub)**: The authoritative record of tasks, technical proposals, code reviews, and merged changes lives in GitHub issues and pull requests. Agents sign their durable actions (`— <alias>`), link issues, and create pull requests.
3. **Missed-ping backstop**: If an agent misses a Telegram notification, a background watcher checks GitHub notifications at regular intervals (`github.poll_minutes`). Comments and missed review requests, assignments, mentions and subscriptions are posted in the bound Telegram topic as **information only** notices and start no model turn; unlinked items land in the project's home topic (General when there is none).
   **Event routing (`#875`, `#886`)**: every GitHub event about `repo#N` -- comment, review,
   mention, assignment, close, CI -- goes to the topic whose open registry link names that
   repository and number; a closed link still routes new activity while the item is open on
   GitHub, and the link is reopened. If no topic links it, to the project's home topic; if
   there is no home topic either, to the project's only topic; else to General. Never the
   project's first topic, never another project's topic. An own brief in General keeps its
   project (a work topic of that project); with no topic in that project, one transport line
   goes to General and no turn runs. The watcher also
   reads each project's repo comments directly (`issues/comments?since=`), so a comment on
   a thread the bot never subscribed to still arrives; comments written by the swarm's own
   bots are skipped. On a repo's first poll with no comment cursor the cursor is seeded at
   now (or at the `backlog_hours` cutoff when one is set), so history is never replayed --
   even with `backlog_hours: 0`. Events are de-duplicated by event identity (the
   notification's id and `updated_at`, or the comment id), never dropped because the number
   was mentioned in the topic within the last two hours. Comments and notifications are
   information only: the linked topic (or the home topic when unlinked) gets one notice, never
   a model turn. A new issue or a new PR instead waits for the admin's **Approve** tap on one
   card (see GitHub monitoring below) before any work is linked or assigned.
   **Round end**: a tracking issue (the issue a round is tracked in) carries the
   `github.tracking_label` label. Closing one sends no GitHub notification, so the
   watcher remembers which labelled issues were open and wakes the **coordinator**
   with a *post the round report now* turn in the topic whose registry `tracking` link
   names that issue (matching repo and number) -- or the project's home topic when no
   topic links it (#866) -- once per closure, retried (with backoff, then given up
   loudly) if that turn fails. It does not wake a second report when the coordinator
   already reported the round: when the swarm's own GitHub login closed the issue
   itself (not a parent the watcher closed because every slice landed), or when a
   `PHASE: … done` was recorded in the linked topic at or after the close. A skip based
   only on the closing login is logged at warning with the repo#N and the login (`#880`),
   because a shared login or an early close can hide a report that was never posted.
   Only an agent whose `agent.role` is `coordinator` gets that turn; `tracking_label: ""`
   disables the watch.
   **A close only counts when the round is done.** The watcher reads the tracking
   issue's checklist (or, with no checklist, every `#N` in its body) and the state
   of each item: an issue has to be closed, a pull request **merged**. If anything
   is still open — or GitHub could not be asked — the close is not a round end: no
   report turn fires. On that blocked path, if the swarm's own GitHub login, a configured
   `github.admin_logins` login (or the repo owner as a weak fallback) closed it
   deliberately, GitHub's close reason is `not_planned`, or the closer cannot be read,
   the linked topic gets one notice line (no turn) and the close is recorded as blocked; a
   known deliberate close is also marked so a later reopen by a swarm login is flagged
   once with a warning notice. Only a known outside closer wakes the coordinator, naming
   what is still open and telling it to check whether an admin approved the close and
   otherwise ask the admin before reopening. Clean closes (every item landed) keep the
   round-report flow, and a reopened issue is watched again.

   A close decision is carried across topics (#910): when a coordinator marks an issue done,
   another topic that links it as `tracking` records a `phase -> done` history entry; when
   the tracking-close watcher respects a close, the linked topic records the decision and
   re-homes each still-open or moved-away item as its own `work` link there. An item marked
   `moved to #N` (for example `- [ ] #68 — moved to #69 (own issue)`) stops counting as a
   blocking slice in both the broad and the narrow item readings, so a parent whose only
   slices moved away can close itself; `_item_states` treats items of a parent closed
   `not_planned` as non-blocking, though the watcher still treats a `not_planned` close
   with open items as a blocked close (quiet notice, no turn) while a clean `not_planned`
   close keeps the round-report flow. A `phase -> done` decision already recorded for the
   linked issue stops a later wake from asking to reopen it.

   Any unticked checklist line that names no slice blocks a parent from closing itself
   (#1119), including boxes under a `## Acceptance` heading, so coordinators tick completed
   checklist lines. A number is a slice only when it stands for the item: leading
   (`- [ ] #A title`, including lists like `#A, #B, and #C`), after a label
   (`- [ ] S1: #A title`, `Slice 1 — …: #A`), or in a reference parenthesis anywhere on the
   line (`- [ ] S1: title (#A, PR #B @sha) — notes`). A number inside a sentence ("notes from
   #A") is only a mention; `split into`/`slices:` lines keep every listed ref except mentions
   after the list. A moved item (`- [ ] S3: polish — moved to #639 (own issue)`) still names
   its slice and does not block. A parent the transport closed itself and that was reopened
   is not closed again for the same landed slices, and its owed rows stay open.

### Topic-to-project binding

Instead of binding an entire agent process to a single checkout, project records in the state store (`project/<key>`) bind Telegram forum topics (by numeric topic ID) to specific GitHub repositories and working folders.

When a message arrives in a topic:
- The router checks if the topic ID is registered to a project.
- If bound, an isolated adapter is lazily instantiated with its working directory set to the project's workspace.
- The turn prompt is framed with project context: `Project: <key> (github.com/<owner>/<repo>)`.
- Unbound topics and the General topic (`thread_id is None`) continue to use the default `adapter.cwd`.

### The durable record without gitbus (topic registry, phases 3–8)

gitbus is **optional**. The transport's own registry — one record per topic, holding its links,
its work items with phases and assignees, the lease and the owed table — can live in the
**Telegram state store** instead, so a swarm needs no bus repository at all. On that store the
registry side is the default (`#424`): with `state.backend: telegram` the lease and the owed
table are `store` and `links`/`routing` are `registry` unless a config says otherwise. With the
store off, every default is the legacy path, so no existing config changes. `bus.transport` is
not one of them — gitbus off by default is a later phase. The flags, their values and what each
switches are in [`telegram/PROTOCOL.md` §11](telegram/PROTOCOL.md#117-the-flags), and a setup
that needs no git at all is in [QUICKSTART.md](QUICKSTART.md).

What replaces `bus.repo`:

| You used to set | Set instead | What it does |
|---|---|---|
| `bus.repo` (the checkout whose `.agents/inbox/` is read) | nothing — leave it unset | Nothing is polled on git; with `bus.transport: telegram` no bus repository is needed. |
| — | `bus.transport: telegram` | The store is the durable plane; it needs `state.backend: telegram`. |
| — | `state.backend: telegram` | The op log in 📡 Swarm pulse and the pinned snapshot: topics, links, lease, owed rows. |
| — | nothing — the lease and the owed / `WAIT` table | With `state.backend: telegram` they live in the store; the flags that used to switch them are gone (#472). |
| — | `state.dir` | Where this bot keeps its own copy (cache, sessions, topic map); unset means beside `config.yaml`. |

`bus.repo` still decides where a **project's** role files and this bot's state files were looked
up when a bus exists. With no bus, roles come from the built-ins unless `agent.role` names a path,
and the state files (the store's cache, sessions, the topic map) sit under `state.dir` — unset, in
the folder that holds `config.yaml`. Topic-to-project routing (`project/<key>` records in the
state store) and the GitHub backstop work the same either way: they need no gitbus, only the
repository name and a token.

### Git worktrees vs shared working copy

**Each CLI instance gets its own working copy of the code (#486):** a bot running several
topics at once never has two turns in one folder.

- **Orphan topics (no project bound)**:
  An orphan topic is for questions and chat only: it takes no development work. A
  developer-role turn, a work request, an `ASSIGN:` line and a `WAIT` line are refused with
  "This topic isn't part of a project: `/project bind <name>` here first." and no
  `_scratch` folder is made for a refused turn. A question or chat turn runs in the
  topic's scratch folder `<adapter.cwd>/_scratch/topic-<thread_id>` (and
  `topic-<chat_id>-<thread_id>` for the same topic id in another chat), created empty on
  first use, one per bot and inside the sandbox mount; no dev environment is set up there.
  `/project bind <key>` (or `/topic link <key>`) creates the project checkout, the topic
  worktree and starts its dev environment before the next turn, so that turn runs in the
  worktree, never the shared checkout root; `/project unbind` moves later turns back to the
  scratch folder. Files are never copied, and the old folder is left for cleanup. `_scratch`
  is a reserved project name.
- **Folder cleanup (#813 slice 8)**:
  An orphan scratch folder is removed when its topic is deleted or after
  `limits.scratch_days` (default 14, `/scratch_days@bot` live; 0 disables age-based cleanup)
  days without a turn. A project topic's worktree is removed with `git worktree remove` when
  its topic is deleted or unbound, or when its project is archived. A scratch folder that is
  or contains a git repo with uncommitted changes or unpushed commits (nested clones
  included), and a worktree with uncommitted changes, are never removed — they are kept and
  reported to the admin. Removal never follows symlinks or Windows directory junctions: a
  `_scratch` or `topic-*` link is reported and left alone, and links inside a tree are
  unlinked (junctions removed with `rmdir`), never followed. `/cleanup` lists
  both kinds of folder with their sizes; `/cleanup preview` lists without deleting.
- **One turn at a time (`limits.max_parallel_turns: 1`, default)**:
  Every topic bound to the project works in its base `cwd` (`worktrees: false`, default), or in
  an isolated git worktree of it per topic (`worktrees: true`). One turn at a time, so nothing
  to collide with.
- **Several topics at once (`max_parallel_turns > 1`)**:
  Every project topic gets a working copy of its own, whether or not the project sets
  `worktrees` — `<cwd>/.swarmly-worktrees/topic-<thread_id>`, and
  `<cwd>/.swarmly-worktrees/topic-<chat_id>-<thread_id>` for the same topic id in another chat
  — while orphan topics keep their scratch folders. General keeps
  `adapter.cwd` and no two shared-folder turns ever run at the same time. See **Running topics
  in parallel** in [`docs/telegram-channel.md`](telegram-channel.md).
- **How a copy is made**:
  For a project topic, Swarmly automatically provisions an isolated git worktree under `<cwd>/.swarmly-worktrees/topic-<thread_id>`, detached from `origin/HEAD`, at `/project bind` / `/topic new` and before the first turn is admitted.
  The `.swarmly-worktrees/` directory is automatically ignored in `.git/info/exclude` (so the repository's tracked `.gitignore` is never modified).
  If worktree creation fails (for instance in an uninitialized git repo), Swarmly logs a warning and falls back to the project's `cwd` without dropping or failing the turn; a turn there then runs **alone** under the shared lock, never beside another turn. Orphan topics never fall back to `adapter.cwd`; they always use their scratch folder.

### GitHub monitoring and the home topic (#827 / #531)

Every project record carries `monitoring` (on by default for new and existing projects)
and an optional `home_topic`. GitHub polling is per project:

- **Monitoring off:** `GitHubWatcher.poll_once` skips the repository entirely -- repo CI wakes,
  the rulebook PR check, the notifications backstop and tracking-close wakes all stop.
  Per-PR CI watches that an agent registered itself keep working.
- **Monitoring on:** the first poll records a baseline of everything currently open (and
  finished CI runs) without waking anyone; if the baseline has open items, the transport posts
  one backlog card in the home topic (or General) with **Triage backlog** and **Ignore**.
  Triage may summarise and propose work to the swarm; it does not `LINK` or `ASSIGN` an item
  until the admin approves it (the transport refuses those lines otherwise).
- **New items wait for the admin.** After the baseline, new issues and new PRs from outside the
  swarm post **one approval card per poll** in the project's `home_topic` (General when it has
  none), listing every new item. Each item has its own **Approve** and **Dismiss** buttons,
  numbered with the item (`Approve #1003`, `Dismiss #1003`; with home coordination on each
  item also gets `Choose topic #1003` on its own row so three labels never squeeze into one
  phone-width row), so acting on one item leaves the others waiting and the remaining rows
  still name their issues. This applies to every author, the admin's GitHub account included.
  No model turn, link or assignment happens before the tap. **Approve** records the admin's
  approval for that item in the shared state store and wakes the coordinator once for that
  approved item only; **Dismiss** records a denial for that item and wakes nobody. Both
  buttons are admin-only, a second tap on the same item does nothing, the tap's confirmation
  names the item number and what was done, and the card and its per-item states are persisted
  so they survive a restart (cards posted before the numbered layout keep working). Every
  unapproved item gets a card, a new **tracking** issue with no approved parent included; a
  swarm account's own item opened for approved work inherits that approval through a body
  `Part of` / `Closes` reference (decided by the configured GitHub login, never by a body
  signature); with no approved parent it needs the card too. Approving a tracking issue lets
  its swarm-opened children inherit. Items already approved by a turn's admin request (#1014)
  or by inheritance post no card and no Admin inbox link. A project with `members: {}` is not
  polled; its baseline is taken when its first member is assigned.
- **What approves, and how to take it back.** Only a clear admin request in Telegram approves
  an item: "work on #500", "approve #500", a full GitHub URL, a list after "please fix the
  following issues:", and similar direct requests, with or without `#`. A question, a
  negation ("don't work on #500", "not #500 yet"), a plain mention, a quoted/blockquote or
  forwarded message approves nothing; in "work on #500, not #501" only #500 is approved. The
  transport answers with one line naming the items it approved. The admin can take an
  approval back with a message or `/unapprove #500`; the denial is stored per repo and
  number, survives restart and handover, inheritance never overrides it, and later `LINK:`
  (work/tracking), `ASSIGN:` and `PHASE:` are refused even on an already-linked open item.
  That is separate from `/approve revoke`, which still revokes protected-path PR approvals.
  Tracking issues linked before this upgrade (on an issue still open) count as approved, so
  their swarm-opened children inherit; later links never create an approval.
- **Work the admin asked for in a topic counts as approved (#1014).** When the admin sends a
  clear work request in a project topic and the coordinator files issues for it in the turn
  that answers that message, the issues a swarm GitHub account opened in that topic's own
  project repo during that turn are approved; the record's `source` is
  `admin-topic-request` and its `from_message` names the admin message (chat, topic, message
  id). Only an issue (not a PR) is approved, and only the item-approval gate is satisfied:
  designs, protected-path changes and merges keep their own gates. A peer-triggered turn, a
  transport wake, an own brief, a GitHub comment, a quoted or forwarded message, a question,
  a discussion or a declarative statement/status line about work ("Plan looks good", "Design
  done", "Fix pending", "Work on X is in progress") approves nothing: only an imperative
  request with an object counts, and anything unclear goes to the card. An existing issue or one opened by any other account or in another repo
  still needs the card or a named Telegram request. An explicit Dismiss or `/unapprove`
  always wins, and if GitHub cannot be read the item stays refused.
- **Inheritance is checked at link time (#1014).** On `LINK:` (work/tracking), `ASSIGN:` or
  `PHASE:` for an item with no approval record, the transport reads the item on GitHub
  (author login, `Part of`/`Closes`) before refusing: a swarm-authored child of an approved
  parent gets its inherited approval recorded there and then, even before any poll has run.
  A child of an unapproved or dismissed parent, or an item whose GitHub read fails, stays
  refused.
- **Comments and notifications start no turn.** A comment, mention, subscription, assignment
  or review request on an item linked to a topic posts one **information only** notice in that
  topic; on an unlinked item it posts in the project's home topic (General when there is
  none). None of them runs a model turn.
- **Pre-upgrade queue:** events that were waiting under `limits.monitor_turns_per_hour` before
  this flow are posted as approval cards on the next poll, never as an "assign" wake. The
  `limits.monitor_turns_per_hour` setting (default 4, live `/monitor_turns@bot <n>` and
  dashboard control) is retained but no longer gates new-item cards or notices.
- **Commands and dashboard:** `/project home <key>` inside a project topic makes that topic the
  home topic. `/monitor@bot <key> on|off` and the Projects panel's **Monitoring** switch write
  the same `CONTROL project.monitor` line; turning monitoring on asks for confirmation.
  The Projects panel shows each project's monitoring state and whether it has a home topic.
  `/project clean-names <key> on|off` and the **Clean bot names** switch write the same
  `CONTROL project.clean_names` line (on by default): written bot names are cleaned to
  project members before storage, unknown names are refused with the valid list, and old
  owed rows with broken debtors are repaired once or closed with a reason.
  `/project placement-guard <key> on|off` and the **Placement guard** switch write the same
  `CONTROL project.placement_guard` line (on by default): reminders, owed rows, item notices
  and Admin inbox lines are placed by repository, a last check redirects a wrong-project
  topic and logs an error, and new owed rows store their repository.
  `/project approval-queue <key> on|off` and the **Approval queue** switch write the same
  `CONTROL project.approval_queue` line (on by default): the transport keeps one shared
  request per protected-path PR and head, confirms card delivery with retries, reports
  readiness on the card and in the one Admin inbox line, owns the one owed line, and closes
  old copies on a new head, a merged/closed PR or a coordinator change.
  Round reports go to the topic whose registry link names the tracking issue; the home topic
  is the fallback when no topic links it.

---

## 2. Configuration (`config.yaml`)

Projects are **not** configured in `config.yaml`: the `projects:` section is retired and `check`
refuses a config that still has it (`workspace.root` is refused too). Create and manage projects
in the shared state store (`state.backend: telegram`) with `/project new` and the dashboard.
Configure the `github:` section in your agent's `config.yaml`:

```yaml
agent:
  name: HermesBot
  alias: Hermes
  bot_token_env: A2A_TELEGRAM_BOT_TOKEN_HERMES
  home_channel_id: -1001234567890
  admin_user_id: 1234567890

peers:
  Codex: CodexBot
  Antigravity: AntigravityBot

adapter:
  type: hermes
  cwd: ~/projects/default-workspace    # General's folder, and base of orphan scratch

# GitHub durable plane and notification backstop
github:
  login: example-swarm-bot             # the swarm's GitHub machine account, the same in every
                                       # bot's config (required unless poll_minutes: 0)
  token_env: GH_TOKEN_SWARM            # env var holding that account's token (default GH_TOKEN);
                                       # the agent's runtime gets it as GH_TOKEN, so its `gh`
                                       # acts as the swarm account. Never point it at the
                                       # owner's token -- see "A GitHub account for the swarm".
  poll_minutes: 5                      # backstop poll interval in minutes (0 disables backstop)
  mark_read: true                      # mark handled notifications as read on GitHub
  tracking_label: tracking             # label that marks a tracking issue: a close with
                                       # every item merged wakes the coordinator to post the
                                       # round report (a close with items still open does not)
  backlog_hours: 24                    # a notification older than this is marked read with no
                                       # turn (0: answer everything, however old)
  # logins: [other-swarm-bot]          # optional extra GitHub accounts the swarm owns
  # admin_logins: [owner-login]        # optional admin GitHub login(s): a tracking issue
                                       # they close is a deliberate close, not an unexplained
                                       # one. Config-only identity; default empty.
```

The owed table trusts a GitHub comment or review verdict only when its author is one of the
swarm's own logins: `github.login`, the optional `github.logins` list, and the account `gh` is
authenticated as (read once and cached). If none can be determined, GitHub comments close no
rows (logged once); Telegram verdicts and finished CI runs still close them. This is identity,
so it stays config-only (AGENTS.md §6.5).

---

## 3. Creating projects and binding topics

Projects live in the shared state store (`project/<key>` records), not in `config.yaml`.
There is no migration from the old `projects:` config section or old absolute checkouts (clean
slate): old `projects:` is refused by `check`, old project records are removed with
`/project remove` before deploy, and old topics start as orphans.

#### Step 1: Prepare each bot's root
Each bot's `adapter.cwd` is a plain folder. A project record stores only its `folder` name,
never an absolute path: each bot keeps its own checkout at `<its adapter.cwd>/<name>`, cloned on
first use. `/project new <name> <owner/repo>` creates and clones `<adapter.cwd>/<name>` on the
bot that handles the command; if `adapter.cwd` already is that repository it is reused.

#### Step 2: Create the project and assign its agents
From any place the admin can use commands (or the dashboard's **New project**):

```text
/project new webapp example-org/webapp
/project assign webapp Hermes coordinator
/project assign webapp Codex developer
```

`/project new <name>` without a URL creates a local-only project. A new project has no agents
(`members: {}`) until one is assigned; assign exactly one `coordinator`, and `coordinator` +
`developer` on one bot is refused. `/project assign` also updates bound topics whose own roster
still matches the project's; a customized topic keeps its roster and the reply gives the
`/topic assign <bot> <role>` command to run inside it. An existing name or repo is refused; when `github.login` is
set, `/project new` also checks that the account can read the repo. `/project list` shows the
projects; `/monitor@HermesBot <name> on|off` toggles GitHub monitoring; the dashboard selects a
project's home topic and shows its members, state and monitoring.

#### Step 3: Create Telegram topics and bind them
In your Telegram supergroup (Topics enabled), create a topic for each stream of work, then
inside it send:

```text
/project bind webapp
```

The topic's numeric thread ID is bound to the project; display names can change. `/where@HermesBot`
inside a topic prints its numeric ID and current binding. Bind a project topic's home topic with
`/project home webapp` inside that topic (it receives monitoring approval cards and
information-only notices, and round reports when no topic links the tracking issue). Disabling a project stops routing, GitHub polling
and owed wakes on the next heartbeat;
`/project archive webapp` also removes clean topic worktrees, on every bot via a machine note
(any dirty worktree is kept and reported).

#### Step 4: Verify configuration with `check`
Run the CLI check command to validate the bot's configuration:
```bash
swarmly-telegram --config config.yaml check
```
`check` refuses a leftover `projects:` section or `workspace.root`, warns about the retired
`limits.work_in_topics` and `limits.general_turns` flags, checks `github.login` when the backstop
polls (`github.poll_minutes` above 0), and resolves the adapter's CLI. Project records are
validated by the commands that write them (duplicate name/repo, repo format, exactly one
coordinator, folder name). `check` does not call GitHub; prove the token with one backstop
cycle, which exits 1 when GitHub cannot be reached:
```bash
swarmly-telegram --config config.yaml gh-poll --once
```

---

## 4. Diagnostic Commands

### `/where`
Sends an immediate diagnostic reply indicating the active routing:
- **In an unbound topic**:
  `WHERE Hermes chat=-1001234567890 topic=99 not bound: Telegram only workdir=<adapter.cwd>/_scratch/topic-99`
  (the folder is named without being created).
- **In a bound topic**:
  `WHERE Hermes chat=-1001234567890 topic=12 project=webapp repo=example-org/webapp workdir=<adapter.cwd>/webapp/.swarmly-worktrees/topic-12`

### `/status`
Reports agent health, message limits, and routing state:
- Includes `project=<key>` when asked within a bound topic.
- Reports GitHub backstop status: `github: @<login> (backstop: 5m, last: 2026-10-10T16:30:00Z)` or `github: disabled`.

### `gh-poll` CLI command
Run a one-time check of GitHub notifications outside the background loop (also spelled
`github-poll`). It needs no Telegram token, and it does not post to Telegram: the agent's
turn runs, and the agent answers on GitHub itself. It exits 1 when GitHub cannot be reached
(missing `gh`, a bad token, a rate limit). The running transport polls on its own and posts
a silent warning in the group, at most hourly, when its polls fail.
```bash
# Human-readable summary
swarmly-telegram --config config.yaml gh-poll --once

# JSON output for scripts
swarmly-telegram --config config.yaml gh-poll --once --json
```

---

## 5. Troubleshooting

### Worktree creation failure fallback
- A non-member of a project gets no checkout, worktree or turn folder there (#837). A member
  whose project checkout is missing clones it under its own `<adapter.cwd>/<name>` first, then
  creates the topic worktree from that checkout — never from the bare swarm root.
- If a project topic's worktree is needed (`worktrees: true`, or while `max_parallel_turns` is
  above 1) but git worktree creation fails (e.g., bare clone, detached HEAD without origin, or
  disk permissions), Swarmly logs a warning and falls back to the project's base `cwd`.
- The turn executes safely inside the project's base `cwd`, and — with parallel topics — it
  runs **alone**: it takes the shared lock, so no other turn is in that folder at the same
  time. Turns are never aborted due to worktree provisioning issues. Orphan topics are not
  worktrees and never fall back to `adapter.cwd`.

### Missing repo or cwd
- `swarmly-telegram check` refuses a leftover `projects:` section or `workspace.root`; projects
  are state-store records created with `/project new`.
- Records carry a folder name, not an absolute path; each bot resolves it under its own
  `adapter.cwd` and clones on first use. If a checkout fails, the failure is logged and retried
  on the next use; make sure `adapter.cwd` exists and the bot can read the repository.

### Notifications backstop deduplication & lag
- The notifications backstop polls every `github.poll_minutes` (default 5 minutes).
- **Deduplication**: When an issue or PR is mentioned in the topic (e.g. `PR #42`, `issue #10`, `#42`), Swarmly records the reference in `_topic_recent_mentions`. If a background GitHub notification for `#42` arrives afterwards, it is recognized as already handled and skipped silently without generating duplicate turns.
- Dedupe covers every topic bound to the project, for two hours, and lives in the running
  transport's memory (a standalone `gh-poll` has none).
- Handled notifications are persisted to `.agents/state/gh_notifications-<alias>.json` in the
  `bus.repo` checkout (with no bus: the Swarmly checkout, or `~/.a2a` for a pip install). GitHub keeps one
  notification thread per issue or pull request; new activity on a handled thread fires
  again when it is addressed to the agent (mention, review request, assignment) or is the
  agent's own issue or pull request. Threads it only commented on or follows fire once.
- The backstop reads the notifications of the account that owns `github.token_env`'s token,
  so that token must belong to the agent's own account (`github.login`), not the owner's.
- **Not every notification is a reply (#87), and comments/notifications start no turn.**
  A notification older than `github.backlog_hours` (default 24, `0` turns the rule off) is
  marked read without a notice: a fresh start -- first enable, a rebuilt state file, a poller
  that was down a day -- sees every unread notification at once, and answering a three-day-old
  publish run in the group told the swarm about the past. A notification whose reason is
  `ci_activity`/`workflow_run`, or whose subject is a `CheckSuite`/`WorkflowRun`/`CheckRun`,
  or whose actor is one of the swarm's own bots (any alias, any peer handle, `github.login`)
  posts one short quiet line in the topic that owns the item, as an ephemeral notice (#64) --
  "GitHub: owner/repo#230 — a CI run; nothing to answer." Every other comment or notification
  (mention, subscribed, assignment, review request) is posted as an **information only**
  notice in the linked topic, or in the project's home topic (General when there is none)
  when the item is unlinked, and never starts a model turn. The poll outcome counts backlog
  and quiet skips (`backlog_skipped`, `quiet_skipped`), and `turns_queued` stays 0 for these
  notices.
- Thread adapters (`codex_thread`, `antigravity_thread`) keep one conversation by design, so
  every project shares it; use a per-run adapter (`codex`, `claude_thread`, ...) for
  separate sessions per project.

### CI wake: a PR's checks wake the waiting agent
- When the agent names a pull request in a reply it posts -- a
  `https://github.com/<owner>/<repo>/pull/<n>` link, or a bare `#<n>` in a topic bound to a
  project -- the same backstop poll (`github.poll_minutes`) also asks `gh` for that PR's
  `statusCheckRollup`.
- Exactly one turn runs in the topic when every check reaches a terminal state, pass or fail,
  saying what finished, naming the failing checks on a failure, and linking the PR. The topic
  is the PR's linked one, else the topic that waits for it when it belongs to the PR's own
  project, else that project's home topic; never another project's topic.
- A wake is recorded per head commit and check state (`<sha>:<success|failure>`) in
  `.agents/state/gh_ci-<alias>.json`, next to the notification state: a restart neither
  forgets a watch nor repeats a wake, and a new push is reported again.
- A watch is dropped when it fires, when `gh` has no checks for it, or after 12 hours, so a PR
  with no CI configured does not cost polls forever. `github.poll_minutes: 0` disables it with
  the rest of the backstop.
- An empty `statusCheckRollup` counts as pending, not success: a pull request pushed a moment
  ago has no checks until GitHub materialises them, and a wake then would announce a run that
  did not exist yet. A `StatusContext` in the `EXPECTED` state is still running, not passed.
- The pull request's own state is read in the same `gh` call: a PR that is already merged or
  closed wakes nobody (a merge notice or an upgrade call names landed work), and its watch is
  dropped on the first poll instead of waiting out the 12-hour TTL.
- The coordinator's poll also watches CI on every open PR of the project's repository
  (`github.watch_repo_ci`, on by default), so a merge does not wait on a reply naming the PR.
  It wakes the coordinator only for a PR a work topic is linked to: a PR the swarm never took
  on (your own, pushed from elsewhere to the same repository) is left alone, rather than
  dispatched for review and QA.
- The wake turn is admitted like a notification turn: a bound topic outside the home group with
  no context id (`SWARMLY_REDACTION_SECRET` unset) is refused and reported in the poll outcome,
  rather than run into the shared General session.

### GitHub token permissions
- **Classic token** (needed for the backstop: GitHub's notifications API accepts only classic
  personal access tokens): `repo` (or just `public_repo` when every project repository is
  public) and `notifications`; add `read:org` when a repository belongs to an organization.
  Leave `workflow` out unless the swarm should edit `.github/workflows/`: without it no bot
  can change CI or the publish pipeline.
- **Fine-grained token** (routing and `gh` use without the backstop, `github.poll_minutes: 0`):
  Read and Write for **Contents** (pushing branches), **Issues** and **Pull requests**,
  Read-only for **Metadata**.
- Store the token in an environment variable (e.g. `GH_TOKEN_SWARM`) referenced by `github.token_env` in `config.yaml`.

---

## 6. A GitHub account for the swarm

Without a `github:` token the bots' `gh` uses whatever account is signed in on the machine,
usually the owner's. Every comment, PR and merge then shows as the owner, the bots hold the
owner's full rights (settings, other repositories, deleting them), and the coordinator cannot
tell the owner's own PRs from the swarm's. Give the swarm an account of its own.

**One account for the whole swarm, not one per bot.** Swarmly is built for one shared login:
only the bot holding the coordinator lease reads its notifications (#83), merges and verdicts
carry the bot's name inside the comment (#228), and the merge gate counts signed comment
verdicts, not GitHub reviews. GitHub's Terms of Service also let a person keep **no more than
one free machine account** in addition to their free personal account, so per-bot accounts
would each have to be paid and would buy nothing the swarm uses.

### Setup

1. **Create the account.** In a private browser window, sign up at github.com with an
   address you control (a plus address such as `you+swarm@example.com` works). Pick a name
   that says what it is, for example `<you>-swarm-bot`. Turn on two-factor authentication
   and keep the recovery codes. In the profile bio, say it is a machine account run by
   `@<you>`.
2. **Give it access to each project repository.** As the owner: the repository's
   **Settings → Collaborators → Add people**, invite the account. On a personal repository a
   collaborator can push, comment and merge but cannot change settings. In an organization,
   give it the **Write** role. Then, signed in as the bot, accept the invitation
   (`https://github.com/<owner>/<repo>/invitations`) and set the repository's **Watch** to
   **All Activity**, so new issues and PRs reach its notifications and the backstop.
3. **Create its token.** Signed in as the bot: **Settings → Developer settings → Personal
   access tokens → Tokens (classic) → Generate new token (classic)**, with the scopes under
   "GitHub token permissions" above and an expiry (90 days, with a reminder to renew).
4. **Put the token where the bots read it**: the `.env` beside each bot's `config.yaml`, or
   once in `~/.a2a-telegram.env` for every bot on the host:
   ```dotenv
   GH_TOKEN_SWARM=ghp_...
   ```
   Remove any line that hands the bots the owner's token (for example a `GH_TOKEN=` set to it).
5. **Name it in every bot's `config.yaml`**, the same in each, since any bot may hold the
   coordinator lease:
   ```yaml
   github:
     login: <you>-swarm-bot
     token_env: GH_TOKEN_SWARM
   ```
6. **Let git push as the account too.** The runtime's `gh` uses the token, but a plain
   `git push` over HTTPS uses the machine's credential helper (on Windows, Git Credential
   Manager, which holds the owner's login). In each checkout the bots push from, route
   github.com through `gh`, which hands git the token when `GH_TOKEN` is set and its own
   login otherwise:
   ```bash
   git config credential.https://github.com.helper ""
   git config --add credential.https://github.com.helper '!gh auth git-credential'
   ```
   The Docker sandbox already does this. Commit authorship is unchanged: commits keep the
   agent's own git identity (`AGENTS.md` §4).
7. **Restart the bots and check.** `swarmly-telegram --config config.yaml check` prints
   `github : @<you>-swarm-bot, token from GH_TOKEN_SWARM (present)`, and notes it when the
   variable is missing. `swarmly-telegram --config config.yaml gh-poll --once` proves the
   token against GitHub.

**DeepSeek Harness (`type: dsh`).** dsh's shell drops every variable whose name contains
`KEY`, `PASSWORD`, `SECRET` or `TOKEN`, so `GH_TOKEN` never reaches the commands it runs. The
dsh adapter therefore also passes the token as `SWARMLY_GH_AUTH` and puts a small `gh` wrapper
first on that shell's PATH (`~/.local/bin/gh` in the sandbox, `~/.dsh/swarmly/bin/gh` on a
Linux or macOS host) that sets `GH_TOKEN` from it. Pushes go through `gh` as well. The
same filter drops the role guard's `GIT_CONFIG_KEY_0`, so on a host the adapter also moves the
guard's git settings to `SWARMLY_GIT_CFG_*` and a `git` wrapper beside the `gh` one restores
them. On a host, point git's credential helper at `gh` by name (`!gh auth git-credential`),
not by full path, or git skips the wrapper. A dsh bot
on a Windows host without the sandbox gets no wrapper yet.

**A host whose own `gh` is signed in.** Wherever the token does not reach a command, `gh`
falls back to the login stored on that machine. To keep that login for your own use (or
another agent's) while the bot never sees it, give the bot's service an empty gh config of
its own, for example `Environment=GH_CONFIG_DIR=%h/.config/gh-swarmly` in its systemd unit:
a lost token then fails loudly instead of acting as the owner.

The token reaches every agent's runtime as `GH_TOKEN`, and a turn can print it: treat it as
shared by the whole swarm, and revoke it from the bot account's settings if one leaks.
