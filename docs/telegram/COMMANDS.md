# Commands — one page

Every command below is answered by the bot's **transport**, never by a model turn, so none of
them costs tokens (the dashboard's Nudge is the one exception: it wakes a bot). Details live in
[`docs/telegram-channel.md`](../telegram-channel.md); this page is the overview.

**Who answers.** `/cmd@bot` is answered by that bot, and so is `/cmd @bot`, a command sent as a
reply to one of its messages, or a command in the admin's private chat with it. The command has
to come first: `@bot /status` is an ordinary message, and starts a turn. Most commands need the
bot named that way, and a bare `/status`, `/ping` or `/stop` in the group gets no answer.

A bare `/pause`, `/resume`, `/hold`, `/release`, `/topic`, `/admit`, `/remove`, `/sync` or
`/role @bot <role>` reaches **every** bot, and so does a bare `/bus` (every bot that has no bus
yet). Each bot applies it. The coordinator answers a bare `/pause`, `/resume`, `/hold`,
`/release`, `/topic` or role change, once for the swarm; after a long pause, when no lease is
live, the coordinator you named answers `/pause`, `/resume`, `/hold` and `/release`. `/sync` has
every bot post its peer list, `/admit` has every bot welcome the newcomer, and `/remove` gets no
answer. `/swarm` is answered by the coordinator, or by every bot while no coordinator is
recorded. The topic-registry commands (`/link`, `/unlink`, `/phase`) are answered by the bot
holding the state store's lease, which writes them. `/swarm`, `/admit`, `/remove`, `/sync`,
`/bus` and setting a role work in the home group only.

"Admin" means only `agent.admin_user_id` may use it. Any other member of the swarm (people in
`agent.allowed_users`, and peer bots) may use the rest; strangers are ignored unless
`limits.strangers` lets them in. Anyone else who names a bot with an admin command gets a
one-line "⛔ only the admin" refusal from it.

**The `/` menu adds the bot.** In a group with several bots, Telegram sends a command picked
from the menu as `/cmd@thatbot`. That is right for the commands below that name a bot, but
`/pause@bot` and `/resume@bot` reach only that bot: type a bare `/pause` to pause them all. The
menu lists each command once per bot, so it leaves the rarer ones out: `/where`, `/diag`,
`/storetest`, `/link`, `/unlink`, `/phase` and `/wakes` are typed.

## Stopping and starting work

These are easy to mix up. In short: **stop** cancels what runs now; **pause** stops one bot (or
all) taking turns; **hold** keeps everyone answering but starting nothing new.

| Command | Admin | What it does | Undo |
|---|---|---|---|
| `/stop@bot` | yes | Cancels the bot's running turn, ends its CLI process and drops the messages queued behind it: in a topic, that topic's only; in General or with `/stop@bot all`, everything. Messages held past the queue's limit still run afterwards. A paused bot ignores it. | — (one-off) |
| `/pause` / `/pause@bot` | yes | The bot (bare: every bot) finishes the turn in flight, then takes **no more turns**, from Telegram or the bus. `/pause@bot` (or `/pause @bot`) gets that bot's "paused" line; a bare `/pause` gets one line from the coordinator for the whole swarm. Messages already queued behind that turn are dropped. A person's addressed messages sent while the pause is pending or active are queued for up to 24 h and delivered when it resumes, and the sender gets one line saying the message is queued. Peer-bot messages are not queued: the frozen-peer stand-in rule applies. A bot out of quota is paused too, so it stays paused when its quota comes back. A paused coordinator stops renewing its lease, so another bot takes over coordinating. The pause survives a restart once the running turn has ended. | `/resume` / `/resume@bot` |
| `/resume` / `/resume@bot` | yes | Lifts a pause and delivers the messages queued while paused (oldest first; queued turns in different topics run concurrently). Also ends a quota freeze early (or switch model with `/model@bot`). A bare `/resume` resumes every bot, and the coordinator answers once. | — |
| `/hold [reason]` | yes | Holds the **whole swarm** (`/hold@bot` only picks who answers). Bots still take turns for what they are asked, GitHub notices included, but every turn is told to start no new work, merge nothing, open no pull request and hand nothing off. The timers that wake bots stop: owed wakes, the stall ladder, hand-off reminders. Survives restarts, and reaches a bot that was down within one pulse. | `/release` |
| `/release` | yes | Lifts the hold, swarm-wide. The latest of hold/release always wins. | — |

## Looking at the swarm

Any member may use these.

| Command | What it shows |
|---|---|
| `/help@bot [words]` | Searches the user guide shipped in the package (`swarmly/telegram/guide/user-guide.md`): lists the entries whose title or keywords match, with each entry's command lines; a bare `/help` is answered once by the coordinator. The transport answers from the guide, no model turn. |
| `/ping@bot` | That the bot answers (PONG). |
| `/status@bot` | Three lines. The bot's state, running revision, model, effort and peers (up/held/frozen/DOWN), with the messages it held or dropped, plus the measured Telegram API line `api since <HH:00Z>: ...` (calls in the current UTC clock hour by method, topic and kind, 429s, conflicts). Then where it runs: the chat and topic ids, and the project, repository and working folder bound to this topic. Then transport facts for debugging: host, session, messages seen. |
| `/where@bot`, `/diag@bot` | Other names for `/status`, with the same answer. Not in the `/` menu. |
| `/status@<desk>` | The standalone desk bot (no model, no agent) answers `/status@<desk>` in its home channel with its own state and the same measured API line; `/diag@<desk>` and `/where@<desk>` are aliases. |
| `/swarm` | The bus, the coordinator, and every member with its role and whether it is online. Home group only. |
| `/usage@bot` (`/usage@bot all`) | What the bot spent today from its turn ledger: turns, tokens, cost where the CLI reports it; `all` lists every bot. |
| `/round@bot` | What the open round waits on. |
| `/owed@bot` | The open "owed" rows: who owes what to whom (reviews, merges, CI, hand-offs). Rows close themselves from facts (verdicts, CI, merges, GitHub's own state, a topic whose linked work has all finished, and a `PHASE: #N done` for every row naming that item, even an unlinked PR). The topic's coordinator manages the list with a line in its reply, giving a reason and leaving the item's phase alone: `OWED CLOSE: #N @<debtor> — <reason>` (or `owner/repo#N` for the repository) closes that bot's rows on the item, and `OWED CLOSE: question <name> — <reason>` closes a question to the admin after the admin has written in that topic since it was asked. Only the coordinator may use the line, only for rows in that topic; closing never counts as an approval. The admin never has to send a command; manual fallback inside a topic: bare `/owed close` clears only the discussion's own rows and says how many item rows it kept; `/owed close #N` clears that item's rows (optionally one debtor's); `/owed close --all` clears the whole discussion. A named debtor and the `@alias` form work the same way, a second name is ignored and the reply says so. The coordinator answers a bare `/owed` or `/owed close` — the one the admin named, while no lease is live. |
| `/drift@bot` | Rule violations the transport recorded for this bot, and its drift score (reminder at 3, session reset at 6). |
| `/state@bot` | The shared state store as this bot sees it: its running `rev:` (the value the online notice carries, so a deploy can be verified from a bot), position, lease holder and term, snapshot, whether every bot agrees, owed rows in the store. The header names the backend only (`State store (telegram): ready`); `state.mode` is still accepted in a config but nothing runs beside the store any more. |
| `/topics@bot [all]` | The topic registry: the **open** topics, their links (work items with phase and assignees), linked bots and each bot's CLI session and turn count. An agent holds one row, whether it was recorded under its alias or its `@handle`. Closed records (`/cleanup`, a closed topic) are counted on a last line, `+N closed`; `/topics all` lists them too, marked `closed`, and closes with the same count. A registry whose topics are all closed answers `no open topics` with the count, not `empty so far`. Filters, combinable: `type=issue\|pr\|other\|none`, `state=open\|closed`, `stage=research\|design\|development\|review\|qa\|done\|blocked` — e.g. `/topics stage=review`, `/topics type=pr state=open`. The default view is open topics with work left: a topic whose every *work* item is finished — phase `done`, or closed/merged on GitHub, or the registry's `abandoned` — is left out, even when nobody set its phase, unless it holds a tracking link — a *reference* link does not count, and the topic leaves the view when it is closed or its tracking link removed — and its links still print with their phase, so nothing is hidden from a topic you can see; a line under the list counts what the filters left out, and an unknown word is said rather than ignored. The dashboard's Topics panel uses the same filter, kept in its URL. |
| `/storetest@bot [-Alias]` (admin) | A one-minute check of the Telegram facts the state store relies on; `-Alias` leaves a bot out. Not in the `/` menu. |

## Per-topic settings

| Command | What it does |
|---|---|
| `/model@bot` (admin to set) | Show the model this bot runs in this topic; `/model@bot <name>` switches it from the next turn (`default` goes back). |
| `/reasoning@bot` (admin to set) | The same for reasoning effort (`low` … `max`, `default`). `/effort@bot` is the same command. |
| `/parallel@bot` (admin to set) | Show max parallel turns (`config` or `runtime pick`); `/parallel@bot <n>` switches it live (`default` returns to config.yaml). |
| `/monitor_turns@bot` (admin to set) | Show or set `limits.monitor_turns_per_hour` (retained monitoring wake-turn cap setting, default 4; `default` returns to config.yaml). New GitHub items now post an Approve/Dismiss card and comments/notifications post information-only notices, so neither spends a turn. Also accepted as `/monitor_turns_per_hour@bot`. |
| `/monitor@bot <project> on\|off` (admin) | Turn GitHub monitoring on or off for one project in the store. When on, new issues/PRs post one card in the project's home topic (General when none) with per-item numbered **Approve #N**/**Dismiss #N** buttons (plus **Choose topic #N** on its own row when home coordination is on; every button names its issue, also after another item is handled, and cards posted before the numbered layout keep working), waiting for the admin before any link, assignment or model turn; with home coordination off (the default) approving an item wakes the coordinator once for that item only and dismissing it wakes nobody; with it on, Approve queues the issue for home routing, or opens a topic itself when the project has no home topic (see `/project home-coordination`). Only a clear admin request in Telegram approves an item (questions, negations, plain mentions and quotes/forwards do not); a new tracking issue with no approved parent is on the card too, and approving it lets its swarm children inherit. A clear admin work request in a project topic also approves the issues a swarm account files in that topic's project repo during the turn that answers it (the record names the admin message; peer/wake/own/GitHub text, quotes, forwards, questions, discussions and declarative statements/status lines like "Plan looks good", "Design done", "Fix pending" or "Build green" do not — only an imperative request with an object counts; existing issues and other authors/repos do not; only the issue is approved, and no card or inbox link is posted for it). On `LINK:` work/tracking, `ASSIGN:` or `PHASE:` for an item with no approval record, the transport checks the item on GitHub (author login, `Part of`/`Closes`) and records an approved parent's inheritance before any poll runs; a child of an unapproved/dismissed parent or an unreadable GitHub read stays refused. `/unapprove #N` or a message such as "unapprove #N" records a denial that blocks later LINK/ASSIGN/PHASE even on linked open work and beats inheritance and turn approvals; it is separate from `/approve revoke`. Pre-upgrade tracking links on open issues count as approved for swarm children. Comments and notifications on linked items are posted as **information only** notices (unlinked: in the home topic) with no turn. The dashboard's Monitoring switch writes the same `CONTROL project.monitor` line. |
| `/project home <key>` (admin, inside a project topic) | Make this topic the project's home topic: monitoring approval cards and information-only notices land here, round reports when no topic links the tracking issue (otherwise the linked topic), and the project's home coordinator routes waiting issues from here. Only the home coordinator takes turns in home; work links and assignments there are refused. A pinned **Topics** button is posted here (and added to existing home topics on the next beat): one tap opens the project's open topics in place, each entry a button linking to the topic and showing its title, short state (`needs you`, `working`, `waiting`, `idle`, `finished`), open issue numbers and last activity; needs-you topics come first, then most recently active; long lists are paged, archived topics are hidden behind `Archived (N)` which opens a separate archived view, and the dashboard's project view shows the same list and states. The list is built from stored records with no model turn; `needs you` uses the same Admin inbox actions, only the admin's taps change the message, and a deleted pinned message is posted again. |
| `/project home-placement <key> on\|off` (admin) | Turns **home placement** on or off for one project in the store (on by default). When on, a pull request opened by a swarm GitHub account that says `Closes`/`Part of` an issue uses that issue's placement and approval in every start check (an outside account inherits nothing from its text), home can move an item that is already in a topic with `ROUTE: #N to <topic>` or `ROUTE: #N new — <title>` using the existing atomic move (links, phase, developer, pull requests and owed rows move together, with a notice in both topics), and a linked but unplaced item keeps its request to home. An unapproved item or a target topic of another project is still refused with the reason. Turning it off restores the old PR placement and already-in-a-topic refusals. The dashboard's **Home placement** switch writes the same `CONTROL project.home_placement` line, and turning it on asks for a second tap. |
| `/project archive-after <key> [<closed-hours> <inactive-days>]` (admin) | Show or change one project's archive waiting times in the store (defaults: closed after 24 h quiet when all linked work is done; inactive after 7 days quiet with no linked work). Both values are floats ≥ 0 and can also be set from the dashboard's **Archive after** control (writing the same `CONTROL project.archive_after` line). The home coordinator's daily check uses them; a topic with open work is never archived. |
| `/project placement-guard <key> on\|off` (admin) | Turns **placement guard** on or off for one project in the store (on by default). When on, reminders, owed lines, item notices and CI results are placed by repository: an item's linked topic, else its project's home topic, else a topic that project owns when the bot waits there, else the Admin inbox (with the project's name); a number alone never selects a topic, and new owed rows store `repo`. A last check in `send` redirects any message for an item to the right home topic (or Admin inbox) and logs an error when it was sent to another project's topic. Turning it off restores the old raw placement. The dashboard's **Placement guard** switch writes the same `CONTROL project.placement_guard` line, and turning it off asks for a second tap. |
| `/project clean-names <key> on\|off` (admin) | Turns bot-name cleaning on or off for one project in the store (on by default). When on, `WAIT`, `ASSIGN`, `PLAN`, hand-off and owed-line writers turn a written bot name into a project member before storing it (case, a leading `@` and surrounding punctuation do not matter), refuse an unknown name and list the valid members, and once repair owed rows already stored with a broken name (reopening a member under its canonical alias and closing one that fits nobody). Turning it off restores the raw-name behaviour for that project and skips the repair. The dashboard's **Clean bot names** switch writes the same `CONTROL project.clean_names` line. |
| `/project home-coordination <key> on\|off` (admin) | Turns **home coordination** on or off for one project in the store (off by default). When on, approval cards carry numbered **Approve #N**, **Dismiss #N** and **Choose topic #N** buttons per item (the topic choice on its own row, readable on a phone): Approve marks the item waiting for a topic in the shared store and the same card then says the home coordinator is choosing a topic; when the project has a home topic and home coordinator, home answers with `ROUTE: #N new — <title> \| <why>` or `ROUTE: #N to <topic id> \| <why>`, and code checks it at that moment (issue still approved, target an open topic of the same project and not home, hourly cap of 5 new topics) before opening or linking one topic. Once chosen, the card shows the topic as a link and the reason (stored on the issue's link as `reason`) and a **Move** button opens the existing move picker; each item on a card with several issues shows its own result, including when a new topic's title already starts with `#N` (the number appears once); the card updates from stored records after a restart. With no valid answer in 10 minutes code opens a new topic itself and the card says so (likewise when no home coordinator is available); a late answer to that route request changes nothing, though with home placement on (the default, see `/project home-placement`) a later typed ROUTE from home moves the already placed item. A chosen topic that closes first leaves the issue waiting and home is asked again. Without a home topic code opens a new topic from the issue (brief built from the issue, nothing copied from the home conversation; over-limit items wait). A bot's `FILED: #N` reply records the topic an issue came from only after code checks a swarm GitHub account created it, and home gets that as a hint only. Home's session restarts after 30 minutes idle, 15 turns or 60,000 input tokens from records (role, rules, project memory, topic table, open questions, last 10 home messages), without a model-written summary or the bot's private lessons; the admin's rules are loaded word for word, and after a new project gets its home topic one bot surveys the code once and posts a facts draft in home. When the home coordinator freezes, its successor posts its own cards for undecided items and old cards change nothing. `check` warns when `limits.max_parallel_turns` is 1. Choose topic approves the item and lets the admin pick an existing project topic or open a new one; an item already open work asks whether to use that topic or open a new one (a new one moves the link). Approval is checked again when the topic opens, double taps/two cards give one topic and one link, and approvals from before the upgrade are not queued. The dashboard's **Home coordination** switch writes the same `CONTROL project.home_coordination` line. |
| `/project effort-max <key> [<level>\|clear]` (admin) | Shows or sets the maximum reasoning effort a coordinator may assign to a developer in one project (`low`, `medium`, `high`, `xhigh` or `max`; `clear` unsets it). Until it is set, a coordinator can only choose the bot's current effort or a lower one. A value above the maximum is lowered to it and the coordinator is told; adapter rounding never runs above the maximum; an adapter without an effort setting ignores it and the assignment says so. Stored on the project record as `effort_max`; the dashboard's **Max effort** control validates the same levels and writes the same `CONTROL project.effort_max` line. |
| `/project rules <key> [<text>\|clear]` (admin) | Shows or sets the admin's rules for one project, up to 2,000 characters, stored word for word on the project record and loaded unchanged into every new home session (also in the record's `rules` field). Only the admin can change them; the dashboard's **Rules** control validates the same 2,000-character cap, preserves the text word for word and writes the same project-record field directly (posting a short `CONTROL project.rules` audit line, never the rule text, so non-ASCII rules fit Telegram). |
| `/project memory <key> [show <n>\|restore <n>]` (admin) | Shows the shared project memory (a 6 KB cap, 6,144 UTF-8 bytes) and its last five versions, shows one version, or restores one (restoring records a new version too). Facts carry the files and commit they were written at and are marked **recheck** when those files changed after that commit. Only the project's active home coordinator writes it, in a home turn, with a `PROJECT_MEMORY:` block (`Facts:` and dated `Lessons:` lines, then `END PROJECT_MEMORY`); an over-limit or malformed block is refused and the old memory stays. Home reads all of it; a new topic gets all facts and the lessons naming its files or issue. Topics cannot write it — they suggest lessons in a report or handover note. The dashboard's **Project memory** control shows the memory or a version in its answer and restores a version through the same project-record CAS (posting a short audit line). |
| `/adopt_max_age_hours@bot` (admin to set) | Show or set `owed.adopt_max_age_hours` (max row age in hours at failover; `default` returns to config.yaml). |
| `/unreachable_checks@bot` (admin to set) | Show or set `owed.unreachable_checks` (consecutive 404 or unresolved checks before parking; `default` returns to config.yaml). |
| `/max_age_days@bot` (admin to set) | Show or set `owed.max_age_days` (days before an unchanged open owed row expires; `default` returns to config.yaml). |
| `/max_lifetime_wakes@bot` (admin to set) | Show or set `owed.max_lifetime_wakes` (hard wake cap per owed row; `default` returns to config.yaml). |
| `/scratch_days@bot` (admin to set) | Show or set `limits.scratch_days` (days without a turn before an orphan topic's scratch folder is removed; default 14, 0 disables age-based cleanup; `default` returns to config.yaml). |
| `/stall_seconds@bot` (admin to set) | Show or set `adapter.stall_seconds` (seconds of silent CLI output before a streaming turn is stopped and resumed; default 300 for `dsh`/`reasonix`, 0 otherwise; `default` returns to config.yaml). |
| `/claude_reviews@bot` (admin to set) | Claude adapters only. Show whether Claude reviews run through the `pr-reviewer` subagent (`on`/`off`, default off from `adapter.claude_reviews`), the reviewer's own model and effort (unset: the bot's own), the review timeout and where each value comes from. `/claude_reviews@bot on`/`off`/`default` switches it; `/claude_reviews@bot model <name>`/`default`, `/claude_reviews@bot effort <level>`/`default` and `/claude_reviews@bot timeout <seconds>`/`default` set the reviewer's model, effort and longer turn timeout apart from the coordinator's. With it off, or on a non-Claude adapter, nothing changes; a review turn's usage is recorded under the reviewer role. |
| `/role@bot` | Show a bot's role and the team's. The admin sets one with `/role@bot <role>` (or `/role @bot <role>`); every bot applies it, and the bot named (or, for `/role @bot`, the coordinator) confirms it. `/role @bot coordinator` names a new coordinator, which announces itself, and the old one becomes a developer. Role names are case-insensitive; `qa` and `security` are accepted as short forms for `qa-tester` and `security-reviewer`, and a close typo gets a suggested real role. Inside a project topic it changes only that topic's agent roster and roles; the project's members and other topics keep theirs, and the topic routes messages, GitHub events, assignments and its merge step to the coordinator named there. |
| `/rotate@bot` (admin) | Retires this topic's CLI session now: the old one writes its handover, and the next turn starts a **new** session from the rulebook, the registry's facts and that handover — the retired id is never resumed, and `/topics` shows the new one. Answered by the transport, no model turn. |

## Prices and accounts (admin)

The price book (dashboard v2 §7.3) is data with history: shipped defaults live in
`swarmly/telegram/prices.yaml`, each citing its `source` page and `as_of` date, and admin
edits live in the shared state store under `accounts/<id>` and `prices/<id>@<valid_from>`.
A store record overrides the default with the same key; removing a shipped default writes a
tombstone that hides it. Window days and hours are UTC; the last window marked `default: true`
applies outside explicit windows. Both commands are admin-only and answered by the transport.

| Command | Admin | What it does |
|---|---|---|
| `/price@bot` | yes | Lists the effective accounts and price rows (with rates, windows, source and as_of). `/price show <id>[@<date>]` shows one row in detail. `/price set <id> adapter=<type> model=<name\|glob> valid_from=<YYYY-MM-DD> in=<usd/Mtok> [cache_read=<usd/Mtok>] [cache_write=<usd/Mtok>] out=<usd/Mtok> [windows=<json>] [source=<url>] [as_of=<YYYY-MM-DD>]` validates and stores a row; `<id>` is `<adapter>/<model>` so adapter and model can be omitted, and `windows` is a compact JSON list such as `[{"name":"peak","days":"Mon-Fri","hours":["01:00-04:00"],"multiplier":1.0},{"name":"off-peak","default":true,"multiplier":0.5}]`. A later `valid_from` supersedes older rows for turns from that date; older rows stay for older turns. `/price remove <id>@<date>` writes a tombstone, hiding a default or a stored row. |
| `/account@bot` | yes | Lists billing accounts (`billing`, bots, plan fee, source). `/account show <id>` shows one. `/account set <id> billing=<plan\|metered> bots=<A,B> [fee_usd_month=<usd>] [source=<url>] [as_of=<YYYY-MM-DD>]` validates and stores an account (a `plan` needs `fee_usd_month`; a `metered` account has none; omitted fields keep an existing account's values). `/account remove <id>` hides a default or stored account. |

## Topics and work items (the topic registry)

| Command | Admin | What it does |
|---|---|---|
| `/link @bot` | yes | Links a bot to this topic (with a binding from its profile). |
| `/link <ref> [as work\|tracking\|reference] [— title]` | yes | Links an issue, PR, document or path to this topic. A work item starts in phase `development`. `<ref>`: `#12`, a GitHub/GitLab/Drive URL, a local path, or `T-<topic>-<n>`. Work links are refused in a project's home topic. An issue or PR linked as work (the default) also lives in this topic from now on, as with `/topic`, even where the state store is off. If the item is already open work in another topic, the request **moves** it here atomically (phase, assignees, its PRs and owed rows; the old topic keeps a `reference` link) with a one-line notice in both topics instead of adding a second open work link. |
| `/unlink @bot` | yes | Unlinks a bot (the coordinator is never unlinked). |
| `/phase <ref\|L1> <phase>` | yes | Moves a work item: `research`, `design`, `development`, `review`, `qa`, `done`, `blocked`. GitHub also moves linked items by itself (open PR → review, merged → done). |
| `/topic new <title> [project] [coordinator @bot]` | yes | Opens a new topic, admin only, from anywhere: an orphan without a project, or bound to the named active project (its key, repository or short repository name). It uses the same open path as the Open button on a card: the new topic gets the project's worktree and dev environment and a first message naming the project, folder, agents and coordinator, and no model turn; counts against the hourly cap of 5. With a project, an optional coordinator chooses the topic's coordinator from the project's members (`coordinator @bot`, `coordinator=@bot`, or a bare `@bot`); without one the topic inherits the project's coordinator, and topics opened by Approve inherit it too. The topic routes messages, GitHub events, assignments and its merge step to that coordinator even when another bot holds the project lease; if it is down the swarm lease holder records one stand-in and the role returns when it comes back. A multi-word title works as written; quote it when its last word could read as a project (`/topic new "Fix the CI"`). The last argument names the project when it matches one (key, repository or short repository name) or looks like a repository (`o/r`). Unknown or inactive projects, an unknown/non-member coordinator, a missing title and non-admins are refused with the reason and change nothing. |
| `/topic #N …` | yes | The same as `/link #N` for each item: these issues/PRs live in this topic, and replies about them are posted here. When an item is already open work in another topic, `/topic #N` moves it here atomically with a one-line notice in both topics. Inside a work topic with open work items, bare `/topic` or `/topics@bot` also posts an interactive move card (pick item → pick target topic by title → **Confirm move**), and a refused bot `LINK: #N as work` posts a **Move here** / **Link as reference** / **Leave it there** card in the requesting topic (with a link in Admin inbox when bound) that atomically moves the item, its phase, assignees, its PRs, and owed rows while leaving a `reference` link in the old topic. If an existing record already holds two open work links for one item, the lease holder lists them on one card and the admin picks the topic that keeps each (every button names its issue number and topic); other topics become references. |
| `/topic archive <id> [— reason]` (admin) | yes | Archive a topic of the project (reversible): closes it in Telegram, keeps its messages, records and folder, hides it from `/topics`, the dashboard and the home overview, and keeps it from `/cleanup`. Code re-checks every limit: never the home topic, Admin inbox, Swarm pulse, another project, a topic with open work, an open owed row, an unanswered question or a running turn. The home coordinator posts one summary message with an Undo button per topic; `/topic restore <id>` (or `RESTORE: <topic id>` from the home coordinator, an admin message in the topic, or a reopened linked issue) restores it. |
| `/topic restore <id>` (admin) | yes | Restore an archived topic of the project: reopens it in Telegram and in the lists/dashboard/overview. |
| `/topic subject <one short sentence>` | yes | Changes this topic's main subject (one line, up to 240 characters): the admin sets it here, and the topic's coordinator keeps it current with a `SUBJECT: <sentence>` reply line. When a topic is opened for an issue the subject starts from the issue title; subjects copied from GitHub are shown as untrusted data. Writes go through the store lease holder, so a non-holder coordinator's admin command is applied on the holder's next beat. |
| `/topic link <key>` | yes | Inside an orphan topic: an alias of `/project bind <key>`; creates the topic's project worktree and dev environment before the next turn. |
| `/topic assign <bot> <role>[,…]` | yes | Inside a project topic: adds the bot to this topic's agent roster with those roles (and to the project if it is not yet a member, but to no other topic). The role rules (one coordinator, no coordinator + developer) are checked inside the project record's CAS. |
| `/topic unassign <bot>` | yes | Inside a project topic: removes the bot from this topic's agent roster only; the project still lists it. |

These work inside a topic, and only `/topic` is in the `/` menu. The coordinator records the
same things with lines in its replies: `LINK: …`, `ASSIGN: @bot <ref|L1> as <role>`,
`PHASE: <ref|L1> <phase>`, and `SUBJECT: <one short sentence>` (the topic's coordinator or the
admin, never a developer's line). A coordinator that does not hold the state store's lease writes
those lines as a request under that bot's own store key; the lease holder checks and applies
them on its beat, reporting refusals in the topic. A work item has at most one open work link;
a second developer is refused while one is already assigned, and a PR link records the issue
it closes or is part of so a move carries only that issue's PRs.

## Home and topic messages (#982)

The project's home coordinator and a work topic's coordinator exchange durable messages in the
shared state store (`state.backend: telegram`). Each message is stored under its sender's key
until delivered, posted in the receiving topic for people to read, and starts one turn there
(same-bot or another bot). A delivery receipt records whether the turn ran; a failed turn is
retried once and then the admin is told. A message names its issue (`#12`, `owner/repo#12` or
the issue URL) and an INSTRUCT on an unapproved issue is refused. Three exchanges on an issue
with no change to its phase, assignee or PR stop the conversation and ask the admin. A HANDOVER
is tracked as an owed row; its note has the fixed headings Goal, Done, Left to do, Decisions and
why, Branch and open PRs, Risks, is at most 1,500 characters, is stored in the shared store with
a copy posted in the home topic, and is removed when the issue closes. If the topic coordinator
is frozen or does not answer within 10 minutes, code builds the note from the store, the issue
and its PRs.

| Command | Admin | What it does |
|---|---|---|
| `/instruct <issue-ref> <text>` | yes | Sends INSTRUCT to the issue's work topic coordinator: one open instruction at a time, refused if the issue is not approved. The admin's message is attached word for word when the source is the admin. |
| `/handover <issue-ref>` | yes | Asks the issue's work topic coordinator for a handover note (also valid as `HANDOVER: #N` in the home coordinator's reply); tracked as an owed row until the note is stored. |
| `/report <issue-ref> done\|blocked\|question [text]` | yes | Sends REPORT to the project's home coordinator; `done` updates the record without waking home, while `blocked` and `question` wake it. |

The coordinator can also write `INSTRUCT: <ref> <text>`, `HANDOVER: <ref>` and
`REPORT: <ref> done|blocked|question [text]` as lines of its own reply. A plain admin message
with those lines is accepted as the source too. Unknown or malformed lines, a missing issue
reference, and an unapproved INSTRUCT are refused with the reason and change nothing.

## Home coordinator (#983)

Code builds a **topic overview** from the shared state store on each read, one line per open
topic of the project: title and id; its main subject (set from the issue when the topic opens,
kept current by the topic coordinator's `SUBJECT:` line, changeable by the admin with
`/topic subject`); its tracking issue; open work items with phase and assignee; its finished
issues, newest first with short titles and a count of the rest; waits; last activity; and the
coordinator session's fullness. Fullness is the input tokens of the session at its **last
model call**, measured against the known context window of that bot's model — if the size or
the model's limit is not known it says `session unknown`, never a guess. GitHub titles and
subjects are marked as untrusted data. The overview is capped at 6,000 characters: topics with
open work or activity in the last 6 hours get full lines, older ones get shorter lines, and
the block says when it shortened or dropped anything. `check` warns when
`limits.max_parallel_turns` is 1, because home cannot answer while its bot is busy in a topic.

The **home coordinator** replies to a waiting approved issue with one line:
`ROUTE: #N new — <topic title> | <why>` or `ROUTE: #N to <topic id> | <why>`. Code checks it at
that moment (approved, open same-project topic, not home, topic limit) and carries it out; no
valid line in 10 minutes opens one new topic and a late answer to that request changes
nothing (with home placement on, a later ROUTE may move the placed item); a chosen topic
that closes first leaves the issue waiting and home is asked again. The routing prompt carries
the reuse rules: a new topic is the default; reuse an existing topic only when the issue came
out of it (filed from it), touches the same code, or belongs to the same tracking issue, and
that topic has fewer than three open work items, is not blocked and is less than about 60%
full; a complicated issue gets its own topic even when related. Code also offers matching
topics as candidates with the reason. Before deciding, home can reply `DETAILS: <topic id>` to
read one topic's stored details — links with phases, open questions, the latest report or
handover note, and the files its merged PRs changed — returned in home without waking that
topic. After creating an issue a bot writes `FILED: #N`; code records the topic where that reply
ran only after checking a swarm GitHub account created the issue, and home gets it as a hint
only — a claim in the issue text gives no hint. Only the home coordinator takes turns in home,
and work links and assignments there are refused. Home's session restarts after 30 minutes
without a message, 15 turns or 60,000 input tokens, never mid-turn, rebuilt from
records in order (role, admin rules, project memory, topic table, open questions, last 10 home
messages) with no model-written summary and without the bot's private lessons. When the home
coordinator freezes, its successor posts its own cards for undecided items and the old cards
change nothing.

## Membership and tools

| Command | Admin | What it does |
|---|---|---|
| `/admit @bot` | yes | Admits a bot to the swarm. A bot you made a group admin joins by itself. |
| `/remove @bot` | yes | Removes a bot from the swarm until you `/admit` it again. A bot listed under `peers:` in a config stays. |
| `/sync` | yes | Every bot re-introduces itself, so their peer lists match again. |
| `/bus <location>` | yes | Sets the bus of a bot that has none yet; `/bus@bot <location>` moves that bot to another bus. Bots set up by hand keep their configured bus. |
| `/project list` (`new <name> [url]` (`add` alias), `bind <key>`, `unbind <key>`, `disable <key>`, `enable <key>`, `assign <key> <bot> <role>[,<role>...]`, `unassign <key> <bot>`, `order <key> <bot> <bot> ...`, `remove <key>`, `import`) | yes | Manage swarm-wide projects in the state store (`project/<key>`). `new` takes a lower-case name (`[a-z0-9-]`) as the key and folder name, and an optional URL (`https://github.com/o/r`, with `.git`, a trailing slash or a query; `git@github.com:o/r.git`; or `o/r`); without a URL the project is local-only with no repo yet, and a new project has no agents (`members: {}`) until one is assigned. An existing name or repo is refused. When the swarm has a GitHub account (`github.login`), `new` first asks GitHub whether that account can read the repo: a 404 says which account needs access. `add` stays as an alias of `new` for one release. `new` creates and clones the folder `<adapter.cwd>/<name>` on the bot that handles it (new projects default to `worktrees: true`) and records only the folder's name, so every bot keeps its own checkout at `<its adapter.cwd>/<name>` (CWD/PROJECTNAME; `workspace.root` is retired and refused by `check`); `adapter.cwd` is reused when it already is the repo, and `projects.<key>.cwd` stays a local override. A legacy absolute `cwd` on an old record is not read (clean slate). Local checkouts without that stored folder default to `adapter.cwd` when it already is the project's repo, else `<adapter.cwd>/<key>-<alias>`, cloned on first use; disabling stops routing, WAIT repos, GitHub polling, and owed wakes on the next heartbeat. `assign` replaces that bot's roles and keeps its place in the member order (role names are case-insensitive; `qa` and `security` expand to `qa-tester` and `security-reviewer`, and a close typo gets a did-you-mean suggestion); it reaches the project topics whose own agent roster still matches the project's roster, and a topic whose roster was customized keeps it — the reply names that topic with the `/topic assign <bot> <role>` command to run inside it; `unassign` removes it from the project and every topic roster in one write; `order` rewrites the succession order and must name every member once. A project with agents needs exactly one `coordinator`, and `coordinator` + `developer` on one bot is refused (§6.1); an empty project has no agents until one is assigned. The member order is the coordinator succession. `/project unbind` and `/project archive` remove clean topic worktrees and report any dirty one kept; `/project unassign` leaves checkouts. |
| `/unapprove <ref>` (admin) | Take back an item's work approval (distinct from `/approve revoke`, which revokes a protected-path PR approval). A plain admin message such as "unapprove #N" does the same. The denial is stored per repo and number, survives restart and handover, is never overridden by inherited approval or a turn's admin request approval (#1014), and later `LINK:` (work/tracking), `ASSIGN:` and `PHASE:` are refused even when the item is already linked as open work; the admin can approve it again. |
| `/approve owner/repo#N <head-sha>` | yes | **Fallback** for scripts and for a card whose button could not be delivered. The normal path is automatic: on a protected-path push, or as soon as an open/linked PR touching a protected path is seen with its head known, the transport posts an **approval card** in the PR's linked work topic, whichever message triggered the check (never Swarm pulse; with no linked topic the home topic of the PR's own project, then the no-topic fallback; never another project's topic), with one decision pair -- one-tap ✅ Approve and ✖️ Dismiss -- plus a secondary 🔗 View PR on GitHub link that only opens the PR for inspection. One tap on Approve is enough: the card changes in place to "Approved. Takes effect in 15 seconds" with one ↩️ Undo button, and nothing is written, signed or woken during the window; Undo returns the card to open, and a moved head, dismissal or restart inside the window records nothing (a restart resumes the pending approval once). When the window ends the approval is recorded for that exact head and the card no longer accepts presses. While open, the card stays valid across restarts and long delays; a move supersedes it, and a dismiss closes it until a newer push of the same commit posts it again. Protected-path merges remain an admin sign-off: bot gates verify the change and the admin approves the exact head independently, so no bot can approve a protected path alone. `/approve` authorises a PR head that changes files matching `governance.protected_paths`; `list` shows recorded approvals and every pending card with its short head and age (`revoke owner/repo#N` removes an approval). Recorded in `governance/approvals` and mirrored to `<state.dir>/approvals.json`. A card's Approve (when its Undo window ends) or a typed `/approve` starts the topic coordinator's merge turn once per approved head, in the PR's linked work topic wherever the card was posted (with the Admin inbox bound, its origin topic, never the inbox or Swarm pulse); if no merge turn can start the approval is still recorded and the card says why and what is needed; a repeated tap or a repeated `/approve` for the same head starts no second turn, and a release card or a local-only commit starts no merge turn. The Admin inbox link clears once the approval takes effect. Cards already armed for a confirmation at upgrade go back to open and their old "Tap again" messages are removed; they are not approved automatically. |
| `/inbox` / `/inbox bind` | yes | Shows the bound **Admin inbox** topic or binds the current topic as Admin inbox (`limits.admin_inbox_topic_id`). Refuses General, Swarm pulse, and project-bound topics. Once bound, the inbox holds **only** one short message per outstanding admin action, linking to the full card in its own topic (project home topic for new GitHub items, the PR topic for protected-path approvals, the requesting topic for move cards, the source topic for topic-choice cards): it names the project, item number, title and what is needed, and shows only the items still open. The link is deleted once the action is done (Approve, a made topic choice, Dismiss, a typed decision, or the item closing/merging/being replaced); if Telegram refuses the delete the message is edited as done and the delete is retried. A card with no topic of its own (a quarantine release) stays in the inbox as a full card and is deleted once acted on. The old permanent "Admin owed" summary card is gone: each open admin owed row gets its own inbox message linking to where it is needed, deleted when the row closes. No confirmation, status line, pointer or bot reply stays there; no buttons are on inbox links, no model turns run there, and `/cleanup` keeps it. With no Admin inbox bound, cards appear as before. The upgrade clears finished cards and the old summary card and links what is still open. |
| `/cleanup` | yes | Deletes every finished topic at once and lists what it deleted and what it kept. Finished means: not Swarm pulse or a `limits.cleanup_keep` topic, not archived (an archived topic is kept until restored), no open work (an open registry work item, an open owed row, a turn running) and no activity in the last hour. It also lists both kinds of per-bot folder with their sizes — orphan scratch folders (`<cwd>/_scratch/topic-<id>`) and project worktrees (`<project cwd>/.swarmly-worktrees/topic-<id>`) — and removes old scratch folders (older than `limits.scratch_days`, default 14) and unbound/deleted-topic/archived-project worktrees. A scratch git repo — at the folder root or nested inside it — with uncommitted changes or unpushed commits, or a dirty worktree, is never removed; a symlinked or junctioned `_scratch`/`topic-*` is never followed. Both are reported instead. The coordinator answers a bare `/cleanup`. Also `preview` (lists both kinds and deletes nothing), `topic <id>`, `general` (General messages under 48h). |
| `/schedule` (`add`, `list`, `cancel`, `confirm`) | yes | Admin-only timed bot schedules in the state store, answered by the lease holder (no model turn): `/schedule add <pause\|resume\|offline> <target\|*> <daily HH:MM \| once YYYY-MM-DDTHH:MM:SSZ> [until <date\|UTC time>] [max_runs <N>]` (UTC; daily needs `until` or `max_runs`), `/schedule list`, `/schedule cancel <id>`, and `/schedule confirm <code>` for the second tap. Pause/offline and daily schedules ask again before they apply; one-off resume is one tap. Schedules are admin-signed (Ed25519) and fired once per slot by the lease holder with a 5-minute grace window: a missed slot is skipped and the admin told in the control topic, and a daily schedule moves to its next day. Invalid or unsigned requests are refused with the reason and change nothing. The dashboard's Schedules panel writes the same `CONTROL schedule.add` / `CONTROL schedule.cancel` line. |
| `/memory@bot` (`clear`) | yes | Shows (or empties) the bot's `memory.md` of lessons. |
| `/cli@bot <command>` | yes | Runs a native CLI command with no model turn: e.g. `/cli@bot --version`, `/cli@bot /cost`, `/cli@bot /context`. Commands that change something need `/cli!@bot`. |
| `/wakes` | — | Retired; see `/owed`. Not in the `/` menu. |

## Dashboard buttons

With `control:` set, the coordinator keeps a pinned dashboard in the chat it names (or in
📡 Swarm pulse). Its buttons are admin only, and some ask for a second tap. A per-bot button
names its bot: Pause, Resume, Stop turn, Restart and Stop travel as the `CONTROL` note that bot
applies to itself, and Model, Effort and Parallel turns are forwarded to it as well — it applies
them under its own rules,
and its card shows the new value once its own beat reports it. CLI and Memory act on the
coordinator only. A typed `ctl:` code reaches every bot, so the others answer that the
coordinator has the dashboard: pressing the button is quieter.

| Button | What it does |
|---|---|
| Pause, Resume | Pause is `/pause@bot` for the coordinator: a turn already running finishes and posts, then it holds, and its "paused" line goes out. Resume lifts it. |
| Stop turn | Stops the coordinator's turns and drops its queue, like `/stop@bot all`. |
| Restart | Restarts the coordinator now; a turn it cuts off is replayed when it starts again. The `swarmly --cli` launcher starts it again; `swarmly-telegram run` just exits. |
| Stop | Stops the bot for good, after a second tap: it yields the coordinator lease (so a peer takes over at once, not after `limits.takeover_minutes`), posts its OFFLINE line, and exits **0**. A pause is not this — a paused bot stays online and keeps the lease. Starting it again is the admin's job on the host: a unit with `Restart=always` brings it back after `RestartSec`, one with `Restart=on-failure` leaves it down ([`SETUP-ADMIN.md`](SETUP-ADMIN.md#stopping-a-bot-from-the-dashboard)). Its card then goes DOWN, because the bot's pulse has stopped. |
| Model, Effort, Parallel turns | Picks the coordinator's model, effort or max parallel turns, for the dashboard's own topic only. A parallel value is refused in `/parallel`'s own words when this bot's adapter, its pinned conversation or its `cwd` cannot carry it, and lowering below the turns running now lets those finish. |
| Claude reviews, Review model, Review effort, Review timeout | For a Claude adapter: switches Claude reviews (`on`/`off`/`default`, off by default) and sets the `pr-reviewer` subagent's model, effort or review-turn timeout apart from the coordinator's (`default` follows the bot's own / the computed default), writing the same `/claude_reviews` settings and `CONTROL bot.claude_reviews` line. |
| Adopt max age, Unreachable checks, Owed max age, Max lifetime wakes, Scratch days, Stall seconds | Sets `owed.adopt_max_age_hours`, `owed.unreachable_checks`, `owed.max_age_days`, `owed.max_lifetime_wakes`, `limits.scratch_days` or `adapter.stall_seconds` live (`default` goes back to `config.yaml`). |
| Monitoring turns | Sets `limits.monitor_turns_per_hour` live (`default` goes back to `config.yaml`); retained for compatibility, while new items are approval cards and comments/notifications are information-only notices. |
| Monitoring | Turns GitHub monitoring on or off for one project in the store; turning it on asks for a second tap and it writes the same `CONTROL project.monitor` line as `/monitor@bot`. |
| Home coordination | Turns home coordination on or off for one project in the store (off by default): on, the home coordinator routes approved issues and code opens or reuses topics (see `/project home-coordination`). Turning it on asks for a second tap and it writes the same `CONTROL project.home_coordination` line. |
| Clean bot names | Cleans written bot names into project members before storage and repairs old owed rows for one project (on by default): turning it off asks for a second tap and writes the same `CONTROL project.clean_names` line as `/project clean-names`. |
| Placement guard | Places reminders, owed lines and item notices by repository and checks the project before sending for one project (on by default): turning it off asks for a second tap and writes the same `CONTROL project.placement_guard` line as `/project placement-guard`. |
| Home placement | Turns home placement on or off for one project in the store (on by default): on, a swarm PR uses its issue's placement and approval and home can move a placed item with `ROUTE` (see `/project home-placement`). Turning it on asks for a second tap and it writes the same `CONTROL project.home_placement` line. |
| Archive after | Show or change a project's archive waiting times `<closed-hours> <inactive-days>` (defaults 24 h / 7 d): writes the same `CONTROL project.archive_after` line as `/project archive-after`; values must be numbers ≥ 0. |
| Max effort | Caps assignment effort for one project at `low`, `medium`, `high`, `xhigh` or `max` (or type `clear` to unset): writes the same `CONTROL project.effort_max` line as `/project effort-max`; a change asks for a second tap. |
| Rules | Sets the admin's rules for one project (up to 2,000 characters, or `clear`), loaded word for word into a new home session; validates the cap and preserves whitespace, writes the project record directly and posts a short `CONTROL project.rules` audit line. |
| Project memory | Shows the shared project memory or one of its last five versions in the answer, or restores one (type `show`, `show <n>` or `restore <n>`); invalid actions are refused and restores write the project record directly with a short audit line. |
| Apply | The live page's one settings form (#451): a dropdown per setting, prefilled with what the card's bot runs now, and one **Apply** for all of them. Only the fields you changed are sent, so one Apply is one `CONTROL` line and no second tap. Not on the chat keyboard, because a keypad cannot carry a form. |
| CLI | Lists the `/cli` commands the coordinator may run; it runs nothing. |
| Memory | `clear`: empties the coordinator's own `memory.md`, after a second tap. It is that bot's own file, so a press aimed at another bot's card is refused. |
| Pause all | Pauses every bot, the way a bare `/pause` does, after a second tap. |
| Hold, Release | `/hold` and `/release`: held, every bot still answers but starts nothing. Both ask for a second tap, and the hold rides the pulse to the peers as a typed one does. |
| Hand lease, Fail back | Hands the coordinator lease to another bot, or back to the named coordinator. |
| Reassign role | Like `/role @bot <role>`, but it never gives or takes the coordinator role. |
| Cleanup | `/cleanup preview`: what `/cleanup` would delete; a press deletes nothing. |
| Sync | The coordinator re-posts its peer list. A bare `/sync` makes every bot do it. |
| Admit, Remove | `/admit @name` and `/remove @name`: admit adds a bot whose HELLO has already reached this one (the `@username` is typed), remove takes a bot out of the roster. Both ask for a second tap — Admit came back to the table in #345, wired for the first time, and a control that changes the roster is confirmed. |
| Nudge | On a round item's line, or typed as `ctl:item.nudge:<issue>`: wakes the bot that owes that item, which costs it a turn. |
| Add schedule, Cancel schedule | The desk Schedules panel: add a pause/resume/offline schedule (same syntax as `/schedule add`; pause/offline and daily ask for a second tap) or cancel one by id; both write the same `CONTROL schedule.add` / `CONTROL schedule.cancel` line as the command. |
| New topic | On the live page's Topics panel: type `<title> [project] [coordinator @bot]` and press it to run `/topic new <title> [project] [coordinator @bot]` through the same open path; it asks a second tap, records a `CONTROL topic.new` note and counts against the hourly cap. |

The live page (#345) draws the same controls from the same table — a `bot.` button on that bot's
card, an `item.` button on its round item, the `swarm.` ones in its Controls panel — and each press
takes the same route and leaves the same `via=dashboard` line.

### The settings form, and what each adapter exposes (#451)

One form per card: a dropdown per setting, prefilled with what that bot's own beat says it
runs, and one **Apply**. Only the fields that differ from the reported value are sent, as
`model=opus;effort=high;max_parallel_turns=2`, and the bot's own `/model`, `/reasoning` and `/parallel` decide each one — so a
value its runtime refuses is answered in that command's words, and the answer names every
field that changed, every field already at that value, and every field that was refused. A
form for a peer is forwarded to that peer (`sent ... to Codex`); nothing is set on the bot the
page is served by.

A setting is offered when the adapter maps it to a flag for a **turn**:

| Adapter | Model | Effort | Why nothing else |
|---|---|---|---|
| `claude`, `claude_thread` | yes (`--model`) | yes (`--effort low…max`) | `cwd`, `command`, `permissions` and `timeout` are read when the CLI is launched, so a dropdown for them would take effect on the next restart, not the next turn. |
| `codex` | yes (`-m`) | yes (`-c model_reasoning_effort=…`), not `max` | Same: the rest of `adapter` is launch-time. Codex has no `max`, and the command says so rather than the form hiding it. |
| `antigravity` | yes, an engine name as `agy models` prints it | yes (`--effort`) | Same. An engine name carries its tier (`Gemini 3.1 Pro (High)`), so the model also sets the effort. |
| `reasonix` | yes (`--model`) | yes (`--effort`) | Same. |
| `dsh` | yes, a `deepseek-*` id (written into the run's profile patch; dsh has no `--model`) | yes (`low`, `high`, `max`; `medium` runs as `high`, `xhigh` as `max`) | Same. |
| `echo` and the other test adapters | no list | no list | It reports no runtime settings, so the form offers none: an empty dropdown, not a guess. |

What is *not* on the form, and why: `adapter.command`, `adapter.cwd`, `adapter.permissions`,
`adapter.timeout_seconds` and most `limits.*` are launch-time or transport-wide, not per
turn. The live runtime limits (`owed.*` and `limits.scratch_days`) are on the form beside
model/effort/parallel because they take effect on the next beat/turn without a restart. A
topic may carry its own `/model` and `/reasoning` (#374): the form shows the value the
pick's own key holds, which is what that bot's next turn reads (#450).
