# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- **An item of one project never lands in another project's topic.** An approval card or a
  CI result for a pull request linked to no topic fell back to the last topic the bot had
  worked in, whichever project that was. Both now use one rule: the item's linked topic, else
  the home topic of the project that owns the repository; a card whose project has no home
  topic goes to the Admin inbox, never a topic no project owns. A CI result decides this when
  it arrives, so a watch stored before the upgrade is corrected too, and it keeps waking a bot
  in its own project's topic when it waits there. A link in another project's topic no longer
  routes cards, CI results or GitHub events, and a closed link there is not reopened. A paused
  project still owns its topics, so other projects' items stay out of them too, and its CI
  results are skipped before placement.
- **A bot no longer refuses the work it was just assigned.** The registry kept an assignee
  as the `ASSIGN:` line spelled it, often the Telegram handle, and the start check compared
  that text with the bot's alias, so a bot answered "not started: <itself> is already
  building it". `ASSIGN:` now stores the bot's alias, and every comparison of two bot names
  goes through one shared function (`swarmly/telegram/bot_names.py`) that resolves both
  aliases and handles; records that already hold a handle keep working, and assigning the
  bot again rewrites the record to its alias. An `ASSIGN:` for a name that is no known bot,
  or that fits more than one, is refused with the reason. (#1082)
- **git works in a dsh turn with a role.** dsh's shell drops every `GIT_CONFIG_KEY_<n>` (its
  filter matches `KEY`) but keeps `GIT_CONFIG_COUNT`, so with the role guard's
  `core.hooksPath` every git command there failed with "missing config key
  GIT_CONFIG_KEY_0" (exit 128). The dsh adapter now moves the set to `SWARMLY_GIT_CFG_*` and
  a `git` wrapper beside its `gh` one restores it (POSIX host without the sandbox; the
  sandbox gets no guard settings).
- **The dev brief's test advice follows the role or task.** Developers keep turns short by
  running the affected test files and leaving the full suite to CI; a bot reviewing a PR is
  told to run the full suite per AGENTS.md §1, and a review request in the message counts
  as reviewing even for a developer-role bot. A print timeout on a fresh per-topic
  Antigravity conversation now remembers the new conversation id, so the topic's continue
  note fires there too. (#863)
- **GitHub comments close owed verdict rows only from the swarm's own logins.** Since #858 a
  signed `Verdict:` comment on a PR closed the debtor's owed row even when a stranger on the
  public repo posted it. The owed scan now trusts only `github.login`, the optional
  config-only `github.logins` list, and the account `gh` is authenticated as (read once and
  cached); with no trusted login it fails closed (logged once) and GitHub comments close
  nothing, while Telegram verdicts and CI results still close rows. Leave
  `merge_gate.py` unchanged. (#859)
- **Antigravity's print timeout follows the turn limit, and a timed-out turn reports what
  it had.** The default `agy -p` command hard-coded `--print-timeout 20m`, so with
  `timeout_seconds: 1500` the CLI stopped at 1200s, killed background tasks, and lost the
  answer; the `antigravity_thread` fallback set it to the full turn limit with no margin.
  Both now derive `--print-timeout` from `timeout_seconds` minus headroom (23m for 1500s).
  A print timeout reports agy's `AGY_ERROR` reason (the background task it was waiting on)
  and any partial answer, drops `NO_REPLY`-only lines, and marks the turn timed out so a
  topic session continues next turn. The dev-environment brief also tells agents to run the
  affected test files and leave the full suite to CI instead of running the whole tree in a
  turn. (#856)
- **A long Antigravity prompt no longer fails to start with WinError 206.** `agy -p` and
  `agentapi send-message` both took the whole prompt as one argv element, so a prompt past
  Windows' 32,767-character command-line limit could not start the process. A prompt over the
  command-line budget is now written to a private file (the sandbox home when sandboxed) and
  the CLI is pointed at it by a short instruction; the file is removed after the `agy -p` run,
  or kept for the live IDE turn to read and pruned within a day on the `agentapi` path. (#855)
- **A new topic answers at once instead of after its dev environment install.** The first
  turn in a topic's fresh worktree waited for the whole `.venv` setup (4 to 11 minutes on a
  Windows host), so a person who opened a second project saw minutes of silence that read as
  the bot not working on two projects at once (parallel turns were in fact running). A turn
  now waits at most `devenv.wait` seconds (20 by default); a longer setup goes on in the
  background, and the prompt says it is not ready yet and which file to wait for before
  running tests.
- **Agents repair their own `.venv`.** Every turn's "Dev environment" line, and the QA role,
  now say the environment is the agent's to manage: a missing package or a version off
  `uv.lock` is fixed in `.venv` (`uv sync --frozen --all-extras`), not asked of the operator.
- **Dependencies stay on the known-good aiogram/pydantic pair.** aiogram 3.33+ builds its
  `RichTextUnion` with pydantic's unhashable `FailFast`, so `import aiogram` raises
  `TypeError: unhashable type: 'FailFast'` and test collection dies on a fresh pip env while
  the lock was fine. `pyproject.toml` bounds aiogram to `<3.33`: the lock keeps aiogram
  3.31.0 + pydantic 2.13.5, while a fresh pip install resolves aiogram 3.32.0 + pydantic
  2.14.4 (both verified). Pytest disables aiogram's autoload plugin, and collection fails
  with a clear dependency-mismatch message naming the fix (`uv sync --frozen` or a clean
  bounded install). (#743, #754)
- **A sandboxed agent's `.venv` matches `uv.lock`.** The sandbox image had no uv, so a
  folder's setup fell back to `pip install -e .[...]`, which picks the newest versions rather
  than the locked ones, and once marked done it was never set up again: Codex could not run
  the tests. The image now ships uv, the setup runs `uv sync --all-extras --frozen`, and the
  done-marker records the lock's digest, so a changed lock or a pip-made `.venv` is synced
  again at the next turn. Rebuild the image (`swarmly-telegram sandbox-build`) to get uv.
- **A sandbox you stop stays stopped.** Every turn, including the automatic ones (bus
  deliveries, PR watches, wakes), started a stopped `swarmly-<alias>` container again, so
  `docker stop` or Stop in Docker Desktop lasted only until the next turn. Containers are now
  made with Docker's `unless-stopped` policy: Docker brings them back after a reboot, and one
  stopped by hand is left stopped; its turns fail with a note to run `docker start`.
  `sandbox-login` still starts it. Existing containers are replaced once, at their next turn.
- **A resumed Claude session's cost is no longer counted again on every turn.** Claude Code
  restores a session's running `total_cost_usd` on `--resume`, and the ledger summed it as if
  it were the turn's: the coordinator showed $1,552 "today" for 72 turns that cost about $18.
  `claude_thread` now records each turn's share (the difference from the session's last total,
  kept across restarts), and unknown for a session whose earlier total it never saw. Rows
  already in the ledger keep their old figures.
- **The coordinator's Claude turns cost less.** Every turn re-reads its whole topic session from
  the prompt cache, so the session's size is the price of each turn, even a NO_REPLY. A
  `claude_thread` session now compacts near 200k tokens instead of the 1M model's default (it
  reached 360k), an unchanged lessons block is not re-sent with every message of a resumed
  session, and the swarm usage table rides only on messages about usage. Together these were
  about two thirds of what each message added to the session.

### Added

- **A successor coordinator is pointed at the living plan** (#686). The project hand-over post
  and the acting coordinator's first-turn note now say `Read the plan in #N before acting.`
  when the project has an open tracking issue, and `roles/coordinator.md` makes the tracking
  issue body the durable plan -- a checklist of slices with PR and issue links, plus `Decisions`
  and `Next`, updated at every decision point.
- **A working dev environment in every topic folder** (`devenv:`, [docs/SANDBOX.md](docs/SANDBOX.md)).
  A topic's worktree used to be a bare checkout, and the sandbox's Python has only the
  standard library, so a bot asked to QA a PR could not run one test (`ModuleNotFoundError:
  yaml`). Before the first turn in a folder the transport now creates `.venv` with the project
  installed editable with all its extras (or `uv sync`, or `npm ci`), inside the container
  when there is one, and tells the turn how to run it. `devenv.setup` takes `auto` (default),
  `off` or your own command; `projects.<key>.setup` overrides it per project.
- **A GitHub account for the swarm** ([docs/PROJECTS.md](docs/PROJECTS.md) §6): why the bots
  share one machine account rather than the owner's login or one account each, and the setup
  steps: invite it as a collaborator, a classic token with minimal scopes, `.env` and
  `config.yaml`, and routing `git push` through `gh` so pushes use it too.
- `swarmly-telegram check` prints which GitHub login and token variable the agent uses, and
  notes when that variable is unset: the agent's `gh` then acts as the machine's own login,
  usually the owner's. A GitHub token pasted into `github.token_env` (which takes the name of
  the variable holding it) is now a config problem, named without printing the token.

### Fixed

- **No more "finished the turn without a reply" noise.** The notice was posted whenever a
  silent turn's message named the bot, so every peer "Thanks, noted", "Merged: #563" or report
  back drew one (25 in one round). A peer's message now owes an answer only when an `ASSIGN:`
  line hands this bot work; the owed table already chases everything else. An admin's message
  still never ends in silence. A reply made only of machine lines (`MEMORY:`, `WAIT`, ...) no
  longer counts as silence either.
- **dsh bots can use `gh` with the swarm's token.** DeepSeek Harness strips every variable
  named `*TOKEN*` from its shell, so `GH_TOKEN` never reached `gh`, which fell back to the
  machine's own login or to none. The dsh adapter now also passes it as `SWARMLY_GH_AUTH`,
  with a `gh` wrapper first on the shell's PATH that restores it (in the sandbox and on a
  POSIX host).

## [0.16.0] - 2026-12-06

### Added

- **The sandbox is ready for everyday development.** Checked in a real container as a
  non-default uid: commits, `gh`, pushes, `pip` and `npm` installs, native builds, test runs
  and local servers. The image adds a C toolchain, `pip` and `venv`, `jq`, `zip` and friends,
  and an `EXTRA_PACKAGES` build argument for a project's own system packages. A push from a
  turn signs in with the agent's `GH_TOKEN`, and GitHub SSH remotes go over HTTPS. `pip` and
  `npm install -g` install into the home folder. Your uid gets a name inside the box, so
  `ssh` and `whoami` work. New `sandbox.ports` opens a server in the box on 127.0.0.1.
- **Honeytokens are planted on start** ([docs/HONEYTOKENS.md](docs/HONEYTOKENS.md)). With
  `security.honeytokens: true`, each start of the transport plants this bot's decoys that are
  missing (never planted, or removed), so turning the flag on is enough. A start never
  rotates a decoy in place or a burned one; `honeytokens plant` still does that on demand. `swarmly --cli ... --honeytokens` and `swarmly-telegram init --honeytokens` write the
  flag into a new config; the config template documents it.

### Fixed

- **Sandbox hardening from the Antigravity (Hydrogen) review.** Git sync in the container
  no longer receives the operator's `GH_TOKEN`, only the agent's own. The turn wrapper,
  `/stop`, the leftover-turn sweep and git sync run programs by absolute path, so nothing
  the agent puts in `~/.local/bin` can dodge a stop. The host no longer follows links the
  agent plants in its sandbox home when it reads session logs, the CLI's config or
  Antigravity's conversation lists, and opens those databases read-only; the
  `.active_conversation` file replaces a planted link instead of writing through it. A
  rebuilt image is taken at the next turn, not the next restart. `sandbox.ports` is a known
  key (it warned "unknown key"). A transport run as root hands the new home to the image's
  user, and a missing mount is created by the host user rather than as root by docker.
  `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS` reaches a sandboxed Claude Code turn. On Windows, a
  quoted argument in `adapter.command` reaches the container without its quotes.
- **The coordinator no longer dispatches PRs the swarm never took on.** The repo-wide CI watch
  woke it when any open PR's checks finished, so a PR the admin pushed to the same repository
  from elsewhere was handed to the reviewer and QA tester, from whatever topic the
  coordinator had opened last (even a closed one), and every new head woke it again. It now
  wakes only for a PR a work topic is linked to. Found in the 0.15.0 live test.
- **A removed or moved bot leaves no decoys behind.** Bots sharing the token store kept each
  other's decoys forever, including those of a bot that was removed or had moved its working
  folder or sandbox home. A per-bot decoy now records the config that planted it: that bot's
  next `plant` rotates all of them wherever they are, and a decoy whose config or file is gone
  is an orphan, shown by `honeytokens list`, removed by the next `plant` and by the new
  `honeytokens prune`.
- **Every part of a split model reply carries 💬.** Only the first part did. Parts 2 and on now
  go out as `💬 ↪ (k/n)`, and peers strip the mark before joining the parts.

- **A bare `/resume` names the bots it leaves frozen.** It said "Every bot resumed." while a
  bot stopped on a honeytoken stayed frozen. A named resume of such a bot now posts
  `RESUMED ref=honeytoken`, not `ref=pause`. Found in a live test.
- **A tripped honeytoken's value no longer reaches the debug log.** With `-v`, the CLI's
  "stdout head" debug line quoted the output a decoy was in. Logged CLI output now shows
  `[honeytoken <id>]` instead. Found in a live test.
- **`honeytokens plant` keeps the other bots' decoys.** Bots on one machine share the token
  store, and `plant` cleared all of it first, so planting once per bot left a `.env` decoy only
  in the last bot's `.env`. `plant` now rotates the shared decoys and the current config's own,
  and keeps the decoys only another bot's config plants, saving the store once. Found in a
  live test on Windows. It also plants no sandbox decoy through a symbolic link.

### Added

- **DeepSeek Harness** (`adapter.type: dsh`, `swarmly --cli dsh`;
  [docs/telegram/SETUP-DSH.md](docs/telegram/SETUP-DSH.md)). DeepSeek's own open-source agent
  replaces Reasonix, which was archived upstream on 2026-11-12. Each message runs
  `dsh --profile headless --json`, and each topic keeps its own dsh session (`--session-id`).
  dsh has no `--model` flag, so the model and reasoning effort go into a profile patch the
  adapter passes with `--patch`. The same patch writes the bot's session logs uncompressed to
  `~/.dsh/swarmly-sessions`, so the honeytoken transcript scan can read them, and turns off
  dsh's extra session-title model call. Checked against `@deepseek-ai/dsh` 0.2.2-rc.5, a
  developer preview. The sandbox image includes it by default (`--build-arg INSTALL_DSH=0`
  leaves it out; pinned by `DSH_VERSION`), and `sandbox-login` saves the DeepSeek API key in the sandbox home.
  dsh needs Node.js 24.9 or later (22.18 also runs it): on an older Node it prints nothing,
  and the adapter's error now says to check `node --version`. The `reasonix` adapter keeps
  working.
- **Model replies are marked, and cannot pass for the transport.** Every post a model wrote
  goes out as `[Alias] 💬 …`. The transport's own alerts, freezes, resumes and notices carry
  no 💬. Peers strip the mark when they read a post, and never treat marked text as a
  transport notice. On the first line of model text only conversation headers stay live
  (`REQUEST`, `RESPONSE`, `BLOCKED`, an `FYI` or `CLOSED` note, `ALERT intent=ESCALATION`).
  Every header a peer acts on without a model (presence, `ACK`, receipts, `STATUS FREEZE` or
  `RESUME`, state, probe and control notes) is defused before posting, and again by a peer
  reading a marked post. A bot stopped on a honeytoken takes `FREEZE`/`RESUME` lines from the
  admin only. `limits.model_mark: false`
  turns the mark off for a swarm that mixes versions. The honeytoken alert (🍯) now counts as
  a transport notice for peers too.
- **A honeytoken inside the sandbox.** With `sandbox.backend: docker`, `honeytokens plant` also
  writes a decoy `~/.aws/credentials` in the agent's container home. Every other decoy is
  outside the container, so a sandboxed agent could never trip one.
- **A honeytoken beside the topic worktrees.** Turns run in `<cwd>/.swarmly-worktrees/<topic>`,
  so looking one level up showed `.swarmly-worktrees`, not the folder holding the
  `beside-workdir` decoy. `plant` now also puts a decoy in `.swarmly-worktrees` (git-excluded).
  This one is inside a sandboxed agent's mount, too.
- The hidden `beside-workdir` and `beside-worktree` decoys carry the whole token in their file
  name, so listing the folder trips, as with the key-folder decoys.
- docs/SANDBOX.md: a working `REASONIX_INSTALL` for the image, and signing Reasonix in inside
  the box.

## [0.15.0] - 2026-12-05

### Added

- **Sandbox** (`run --sandbox`, or `sandbox.backend: docker`; off by default;
  [docs/SANDBOX.md](docs/SANDBOX.md)). Each turn's CLI runs, with its usual command, in one
  Docker container per agent that holds only the agent's working folders and its own login.
  The CLI keeps its full permissions inside the box. Works with Docker Desktop on Windows and
  macOS and Docker Engine on Linux, for Claude Code, Codex, Reasonix and Antigravity (`agy -p`).
  A `/stop` or a timeout ends the run inside the container too. `swarmly-telegram
  sandbox-login` signs a CLI in inside its container once; `swarmly-telegram sandbox-build`
  builds the image from the Dockerfile shipped in the package. Git sync and topic worktrees
  run inside the container for a sandboxed agent, so the host never runs git in a checkout
  the agent can write.

## [0.14.0] - 2026-12-04

### Added

- **Honeytokens** (`security.honeytokens`, off by default; [docs/HONEYTOKENS.md](docs/HONEYTOKENS.md)).
  `swarmly-telegram honeytokens plant` writes decoy secrets where no agent turn should look:
  the signing-key folder, the transport's `.env` and environment, `~/.swarmly`, and beside each
  working folder. The transport checks every CLI's live output, Claude's and Codex's session
  logs, the reply, and messages in and out. A bot whose turn reads a decoy is killed mid-run
  where possible, its reply dropped, and it is frozen until a named `/resume@<bot>`. Based on
  Anthropic's [honeytokens research](https://www.anthropic.com/research/honeytokens).

## [0.13.2] - 2026-11-30

### Fixed

- **The swarm stops talking once the work is merged** (`#520`). In the 29 Nov showcase run the
  game was merged at 20:26Z, and every one of the 50 turns after that was the bots reminding
  each other about merged work, until the admin stopped them. Four fixes:
  - **A `WAIT` row records its repo.** With two projects a bare `#15` named no repo, so the
    check that closes rows for merged PRs skipped all 86 of them. The item may now be written
    `owner/name#15`; a bare `#15` is read in the topic's project, then the topic's registry
    links, then the only repo configured, and refused with a hint when none of those applies.
    The owed check also falls back to the topic's registry links for older rows.
  - **A newer head supersedes an older one.** A `WAIT` on a new head for the same kind, item
    and topic closes the rows on older heads. PR #15 had six merge rows, one per push, each
    with its own reminder timer.
  - **The "finished the turn without a reply" fallback is a notice.** It starts with `⚠️`, and a
    peer also recognises the old wording, so it no longer starts a "reply to this bot" turn.
  - **Reminders count toward the loop brake.** A turn an owed-row reminder or wake starts adds
    to `limits.max_peer_turns_per_topic`, and a reply that says there is nothing to do ("not
    acting — #5 is merged, this row is stale") no longer resets the count.

## [0.13.1] - 2026-11-29

### Fixed

- **A bare `#N` is no longer guessed into the first project's repo** (`#518`). A swarm with two
  projects resolved every bare `#10` in a topic's `LINK:` lines and `/link` to whichever project
  was listed first. In the 29 Nov showcase run the dashboard linked the showcase repo's PR #10,
  issue #3 and PR #11 to unrelated October issues in this repo. A bare number now resolves to the
  project the topic is bound to, else to the one repo the topic's own GitHub links are all in,
  else to the only repo configured. With none of those it is refused, saying to write
  `owner/name#N` or the full URL. Routing a bare `#N` to its topic follows the same rule: with
  several repos a number is matched in any of them, and one that two repos' links both name
  routes nothing.
- **An expired Claude Code login says so in one line** instead of posting the whole result object
  (usage, subagent stats) as the failure. A run that exits non-zero now reports the result's own
  text, and a sign-in failure adds `claude auth login` as the fix.

## [0.13.0] - 2026-11-28

### Added

- **`limits.max_parallel_turns` is a live per-bot setting** (`#491`). It was config-only: raising
  it meant editing five `config.yaml` files, checking each and restarting each bot. It is now one
  field on the bot's dashboard settings form and an admin command — `/parallel@bot` says the
  value in force and its source (`config.yaml` or a runtime pick), `/parallel@bot <n>` sets it,
  `/parallel@bot default` clears the pick. Both doors run the same validation as the parser (the
  `MAX_PARALLEL_TURNS` bound, a single-session adapter, a pinned conversation, a `cwd` that is
  not a git checkout) and refuse in its own words, changing nothing. The pick is kept in the
  bot's `state.dir` and re-validated when it is loaded, so it survives a restart and a pick the
  adapter can no longer carry falls back to `config.yaml`. A new value applies without a restart:
  at once when no turn fills it, and at the next idle moment otherwise, letting running turns
  finish — the bot says which. Every adapter, the base one and each topic's, hears the value in
  force, so the `#78` pinned-conversation guard stays on. `/status` and the card show
  `parallel=<n>`, marked `(override)` for a runtime pick. `docs/telegram-channel.md` and
  `docs/telegram/COMMANDS.md` document it.

- **The coordinator can post into its own topics, and its plan follows it** (`#498`). In the
  `#486`/`#488` live run the coordinator could not run the next rounds from its main topic — a
  turn only posts where it runs — and its per-topic sessions each held a different piece of one
  plan. A reply that starts `POST_TO_TOPIC: <topic id>` now carries the assignment into a topic
  the coordinator coordinates: the transport checks the target (known, a work topic, not found
  gone, coordinator only, at most 20 an hour), posts there, and links the peers the assignment
  names in that topic so they can act instead of being refused as unlinked; a directive it
  cannot carry out is answered, never posted as prose. Opening a topic from another topic now
  copies that topic's task, progress and latest messages into the new one's opening brief as
  shared plan context, read the way a fresh turn reads it, so a coordinator on a session
  runtime carries the plan too. `docs/telegram-channel.md` documents both.

- **`audit-public` asks the other question** (`#1`, item 4): the redactor stops the maintainer's
  handle, chat ids and absolute paths leaving a host, but nothing could say what is *already*
  public — which is what a publication incident needs first. `swarmly-telegram --config
  config.yaml audit-public owner/repo` scans **every ref of a mirror clone** (`refs/pull/*`
  included, so a leak on a pull-request head or an abandoned branch counts), every file
  reachable from those refs, commit and tag messages, and — through `gh` — issue and PR bodies,
  issue comments and review comments. The needles are the ones the config already redacts, plus
  two backstops (a `-100…` chat id, an absolute path under a home directory) that need no
  config entry. It exits `0` clean, `1` on a hit and `2` when something could not be scanned
  (never silently clean — an unreadable `gh` answer or a 404 is a problem, not a pass), redacts
  every excerpt before printing it (an empty `public_redactions` replacement labels its needle
  `<redacted>`, never the value), and reuses a clone given with `--clone`. Pull-request reviews
  are scanned as well as inline review comments. `docs/telegram-channel.md` documents it.

### Fixed

- **The release build runs the suite across workers** (28 Nov). `publish.yml` ran the suite
  one process at a time under a 10-minute limit, which a slow runner now overruns, so the
  v0.13.0 build was cancelled before it uploaded anything. It runs `pytest -n auto` under a
  30-minute limit, and the `unittest` CI job's limit is 30 minutes too: that job runs the suite
  twice, and slow runners had cut its second pass off at 98% with every test passing.

- **`audit-public` prints its whole report on a Windows console** (28 Nov). A legacy console
  (cp1252) cannot encode the `→` in an excerpt, so the report stopped halfway with a
  `UnicodeEncodeError` and exit 2. The command now replaces what the console cannot show, as
  `check` already did.

- **Pasted output no longer starts a turn on the bot its lines name** (`#479`). The alias gate
  (PROTOCOL Rule 4) counted any line that started with `Alias:` or `Alias,` as addressing that
  bot, so on 29 Oct an admin's paste of `/state` output started a turn on the first bot whose
  name opened a line. The gate now reads only the message's opening: the alias must start a
  line with nothing above it but framing — blank lines, a swarm bot's `[Alias]` banner or an
  `[A2A …]` envelope header, a `>` quote, a line of `@handles` alone, or another addressee line, so
  `Antigravity: write it` then `Codex: review it` still names both — and nothing inside a
  fenced or inline code span counts. The same reading decides delivery, `multi_mention: first`
  ordering, the waiting-peers note, registry routing's named bots and which alias
  `strip_mention` removes, so a paste's labels stay in the prompt. `@alias` and `@username`
  still count anywhere. What still routes: a paste whose *first* line is a bare `Codex:`.
  `docs/telegram/PROTOCOL.md` Rule 4 and `docs/telegram-channel.md` describe it.

- **The dashboard's first view is the open topics, and says so** (`#512`). The default view hid
  closed records and topics whose every item was at phase `done`, but it read the phase only: a
  topic whose issue and PR were both closed or merged on GitHub, with the phase never moved past
  `review`, still sat on the first screen. The shared `topic_filter` default now reads the item's
  own state too — `closed`, `merged`, `done` and the registry's `abandoned` all mean finished —
  so such a topic drops out, while one with a live item, a tracking link (`#468`) or no work item
  at all stays. Only the default view reads it: `type=…`, `stage=…` and `state=…` answer the
  question they were asked, and `all`, `state=closed` and `reset` behave as before. The Topics
  panel draws the `open` chip as selected on that view (and pressing it there no longer widens
  the list), so the first screen no longer looks unfiltered, and `/topics` with no arguments
  prints the same set from the same filter. `docs/telegram-channel.md` and
  `docs/telegram/COMMANDS.md` describe it.

- **The web dashboard's port is exclusive, and only the lease holder binds it** (`#510`). On a
  host running four transports, all four listened on `127.0.0.1:8787`: `ThreadingHTTPServer`
  sets `SO_REUSEADDR`, and on Windows that lets a second process bind a port that is already
  listening, so the OS handed requests to a non-holder's lease pointer and the tunnel never
  reached the real page. The bind is now exclusive — `SO_EXCLUSIVEADDRUSE` on Windows, and no
  `SO_REUSEADDR` there either; on POSIX `SO_REUSEADDR` stays, because there it only shortens the
  `TIME_WAIT` wait and never admits a second live listener — so a second bind raises `OSError`
  and the existing retry path handles it. A bot that does not hold the lease now binds nothing:
  the pointer page went with the shared port it was squatting on, and the old holder closes the
  port on the first beat that finds it replaced, so the new holder binds the same number on its
  next retry. Every bot on a host names the same `web.port` (the one the tunnel forwards to), so
  a failover needs no config change and no distinct ports. `swarmly-telegram check` prints the
  port in force and notes it when a peer's pulse names the same one — the source is the
  presence table the transport already keeps, since each pulse now advertises `web.port`.
  `docs/telegram-channel.md` and `config/telegram.template.yaml` describe the one-shared-port
  behaviour.

- **The Mini App dashboard no longer freezes after five minutes** (`#445`). Telegram stamps
  `initData` once, when the app opens, and never refreshes it; the server applied
  `web.init_max_age` (300 s) to reads and writes alike, so a page left open lost every poll and
  every button press with no hint why. Reads now use `web.read_max_age` (default 24 h): the
  JSON state the page polls, `/memory.json` and the `admin` flag, still signature-checked and
  admin-only. Writes keep the short `web.init_max_age` window. A read refused for age answers
  `{"refused": "expired", "text": "Session expired: close and reopen the dashboard"}` and the
  page shows it as a banner and stops polling; a write refused for age says the same in its
  toast. `docs/telegram-channel.md` documents both keys.
- **A work topic's summary is no longer relayed into another work topic** (`#496`). In the
  `#486`/`#488` live test the coordinator opened topic B from a turn in topic A; B's
  `REPORT_BACK:` summary — its token and every agent's B worktree path — was then posted into
  A with `↩ from`, so A's history held B's work and an agent answering from A quoted B's token
  as its own. A summary goes back where the work came from only when that is not a work topic
  (General when it takes turns); a work topic that opened another hears
  `«<topic>» reported back` with the link, and the summary stays in the topic it is about.
- **The shared brief above a post's per-agent asks reaches every named agent** (`#496`). The
  same live test's round-2 post began `@<owner>: Starting round 2 here…`, carried the round's
  question in the same breath and gave one line per agent; the split cut the owner's line down
  to a bot's own segment, so two agents answered that no round-2 question had been posted. The
  words a line carries before its first ask are now every recipient's, and only the asks below
  them are cut; an agent named inside the shared sentence is not cut out of it, and a post that
  opens by addressing its own author — a bot posting `@<its own handle>: round 2 starts here…` —
  has its header read as shared words too, not as a hand-off (`#504` review).
  `docs/telegram-channel.md` documents both.
- **A turn that owed an answer says so instead of ending in silence** (`#497`). In the
  `#486`/`#488` live test the admin addressed a task to the swarm in topic B; DeepSeek's turn
  ran it and returned `NO_REPLY`, so nothing was posted, and a re-dispatch of the same task
  ended the same way — the admin waited on a report that never came.
  A turn on the admin's message, or on an assignment that names this agent, that ends in the
  sentinel now posts one short notice (`<alias> finished the turn without a reply; the request
  was not answered.`) as machine traffic, so a peer's transport drops it instead of starting a
  turn back. Unaddressed peer traffic, acknowledgements and the transport's own briefs keep
  their silence, which is what `NO_REPLY` is for. `docs/telegram-channel.md` documents it.
 With `limits.max_parallel_turns: 2` (`#486`)
  the pulse snapshot described one turn — the first it found — so the dashboard, `/state` and
  the coordinator saw one of the two, and a second turn that hung never showed. The snapshot
  now carries `turns`, one row per running turn (topic token, elapsed, silence; no ids or
  paths), and the bot is `stuck` when any of them is. The single `topic` / `turn_elapsed` /
  `silent` fields stay filled — from the stuck turn when there is one — so older peers still
  read them. The dashboard draws a row per turn with the queue under them, and `/topics` names
  the bot or bots working in each topic. The dashboard card also tells a busy bot by its badge:
  its state is `busy`, so the turn line it used to look for never drew.

- **The dashboard's pickers and confirm buttons in Swarm pulse are swept too** (`#483`, follow-up
  to `#480`). Both are sent straight through the bot — a keyboard cannot ride a paced reply —
  so no send path recorded them: with the dashboard on `control.topic_id: pulse` every pick and
  every "tap again" was one more message in the pulse the sweep never offered. Both now go
  through `note_pulse_post`, so they are deleted after `limits.ephemeral_notices_minutes` like
  the rest of the machine traffic. A picker in a configured control topic is still that
  topic's: it goes when the topic goes, and nothing else is recorded.
- **Swarm pulse's own posts are swept again** (`#480`). The admin reported the pulse topic
  still growing (30 Oct). Three writers posted there without anything recording them for
  `limits.ephemeral_notices_minutes`: the service messages the bot itself causes (the pulse
  topic being opened, and **every pin** — a snapshot is pinned each time the holder publishes
  one), which Telegram delivers to the bot as its own posts and which no send path ever saw;
  the `/storetest` probe's two documents, sent straight through the bot; and a dashboard card
  the transport replaced (a failover retires one, a deleted message is re-created). The sweep
  now records own posts in the pulse topic as they are seen, hands the probe files and every
  created card to it as well, and decides *which* topic is the pulse the way the rest of the
  transport does (`_is_pulse`: configured, known, or carrying the pulse's name) instead of by
  one `min()` over the name, which missed a second topic opened at the same time. Kept, as
  before: the pinned card, the current snapshot and the live beat. A post older than
  `deleteMessages`' 48 hours is still the admin's to delete by hand.
- **A hand-off written in the admin's private chat reaches the peer, or says why not**
  (`#425`). A turn from the admin's private chat got the group's turn rules — *"reply here, in
  General … hand work to a bot with a line that starts with its @username"* — but no peer sees
  a reply there, so the hand-off was lost (27 Oct: `@DeepSeek_dd_bot please take #424`,
  answered in the private chat, never reached DeepSeek). Such a turn's rules now say it is the
  admin's private chat, that peers cannot see it, and where a hand-off goes; they never say
  "in General". The transport places the hand-off itself: when the item it names has a topic
  linked to it (a `LINK` in the registry) the hand-off lines are posted there and mirrored to
  the bus from that topic, and when it has none the hand-off is not delivered and the bot is
  told, in the private chat, to take it to the item's topic. A private chat never opens a
  topic (decided with the admin, 27 Oct), so it cannot create duplicate topics; the rest of
  the reply stays in the private chat. `docs/telegram/PROTOCOL.md` (Rule 4a) describes it.
- **A hand-off dropped by the General gate is said back, and the switch is documented**
  (`#327`). With `limits.general_turns: never`, General and Swarm pulse are transport-only: a
  peer's message that passed `should_respond` was then dropped by the gate with only a local
  log line, so from the sender's side a lost hand-off looked exactly like a taken one — the
  noise the §5 ACK and the `#27` drop notice exist to prevent. The gate now sends the same
  `⚠️ … took no turn` notice any other dropped mention gets, naming the handle and the reason,
  once per window — and advising a work topic rather than "address one handle alone", which
  cannot help where nothing runs (`#418`); a peer's notice, command answer or sign-off is machine traffic and still
  hears nothing. `limits.general_turns` is also documented where operators look —
  `config/telegram.template.yaml` beside the other limits, and `docs/telegram-channel.md` —
  which it was not: it superseded `work_in_topics` with a single passing mention.

- A delete that could not be asked about is never counted as refused, whatever shape the
  answer takes (`#400`). `delete_message_ids` read a host's `0` as "Telegram refused these",
  so a host with no bot attached, a network error or a `429` that surfaced as an error (rather
  than as `DeleteUnavailable`) marked every id refused, and both callers then dropped them from
  the ledger — one outage lost every notice that was due. The wrapper now signals "not asked"
  separately: an exception, or `None` from `cleanup_delete_messages` (the host protocol now
  says `Optional[int]`), keeps that id and every id after it for the next sweep, and only a
  call that came back with a count settles an id as deleted or refused.

- A sweep that can delete nothing waits instead of asking every minute (`#400`). A bot that
  lost `can_delete_messages` — or a chat that answers "no" for any other reason — was re-asked
  once a minute for the whole 48-hour delete window, where `#398`'s fix turned the old
  stop-after-one-call into a steady thrash. A lost right is not a refusal (an admin can grant
  it back), so those ids stay in the ledger and a tick that deleted *nothing* now backs off:
  two minutes, doubling to thirty, reset by the first id that goes. The refusal markers were
  also trimmed to the four wordings Telegram actually sends (`message is too old` was a guess)
  and each is pinned by a test written with Telegram's own text, so a wording change shows up
  as a red test; the denial markers are pinned the same way, in both the Bot API's wording and
  aiogram's `ChatAdminRequired`; and a test now pins that the transport's own sleeper is the
  one pacing the one-id-at-a-time fallback. `docs/telegram-channel.md` no longer promises a
  notice goes "at most a minute" after its limit while a backing-off sweep can take half an
  hour.

- A throttled sweep no longer forgets what it could not delete (`#398`). Two follow-ups to
  `#395`: `deleteMessages` failing for a reason that is not a refusal — flood control's
  `retry_after`, a network blip, a server error — was read as "Telegram refused these", so the
  ids were dropped from the ledger for good, and the first sweep after the deploy would have
  made every poisoned pulse id look refused at once. A non-refusal error now keeps those ids
  for the next tick (`DeleteUnavailable`), and only what Telegram actually refused is
  forgotten. The one-id-at-a-time fallback is also paced (`SINGLE_DELETE_PAUSE`, 0.05s —
  Telegram takes about 30 messages a second) and capped (`SINGLE_DELETE_MAX`, 200 per sweep,
  the rest waiting), instead of firing a hundred unpaced calls into the rate limit.
  `/cleanup general` separates "Telegram refused" from "could not be asked" in its answer.

- A bot publishes what its Model pick can offer without anyone sending it `/model` first
  (`#393`). The dashboard greys the pick out when a card's list is empty, and a card only
  filled after a bare `/model` — so every peer but the one with a built-in list showed a dead
  control. The list is now looked up in the background: once at start, then on a retry beat,
  with the cache answering instantly while a list is fresh, so a beat never waits on a CLI.
  The Reasonix adapter (the DeepSeek bots) also gained a source for when `reasonix doctor`
  cannot answer: the provider names its own `reasonix.toml` declares. A lookup that fails still
  publishes an empty list, and the card still says it has nothing to pick yet.

- Swarm pulse's old posts are deleted again (`#395`). The sweep recorded every message the
  transport *saw* as its own notice, and in Swarm pulse that is every peer's post — which
  Telegram refuses to delete — and `deleteMessages` is all-or-nothing, so one such id failed
  the whole call of 100 and the sweep dropped the batch without deleting any of it. A message
  the bot only saw is never marked as its own notice now, and a batch Telegram refuses is
  asked again one id at a time (`cleanup.delete_message_ids`), so the good deletes still go
  and only what Telegram really refused is forgotten. Sixty days of pulse therefore still
  needs the admin's hand: a post older than `deleteMessages`' 48 hours cannot be deleted by a
  bot at all.

- `/owed close @Name` reaches the coordinator even as a reply, and the debtor's handle is never
  charged as an address (`#391`). Two holes left after `#388`: the bare-command gate sat below
  the reply check in `should_respond`, so a reply to the bot the command names still opened a
  model turn on it (it now returns the coordinator's answer, or the refusal, before the reply
  check); and only a *quoted* handle was exempt from the frozen-peer charge, so a plain-text
  `/owed close @Codex` was still rewritten to the alias and counted as drift. The handle that is
  `/owed`'s argument is now exempt unquoted too, while a real address elsewhere on the same
  line is still charged.

- `/owed close` says what it does with a second name (`#384`). `/owed close @A @B` scoped to the
  first name and said nothing about the rest, so the close read as if both had been used; the
  reply now adds "only the first name is used; ignored: @B". `docs/telegram/COMMANDS.md` shows
  the `@alias` form beside the bare word.

- A bare `/owed close` is answered by the coordinator the admin named, even while no lease is
  live (`#385`). `should_respond` routes a bare `/owed close` to that coordinator (`#381`), but
  the command itself still demanded a live bus lease, so a paused swarm — which renews no
  lease — had the message routed to its coordinator and then dropped: the admin's close got no
  reply and the row stayed open. `_handle_command` now asks `_answers_for_swarm()`, the same
  reader the routing uses, so the bot that is handed the command is the bot that answers it; a
  bot the admin did not name is still refused.

- `/owed close @Codex` closes that bot's rows in the topic again, not every row in it (`#382`).
  `command_args` drops every `@word` — the peers a message *names* — and in this one command an
  `@name` is the argument, so the name came out empty and the close fell through to "every row
  here". `/owed` now reads its words with the handles kept (`command_args(…, keep_handles=True)`),
  the bare-word and `@` forms do the same thing, and `/owed close` with no name keeps its
  meaning. `/owed CLOSE` is honoured in any case too: one reader (`_closes_owed`) answers for
  both the gate that decides who replies and the dispatch that acts.

- A hand-off nobody can answer any more closes. A hand-off closed only on the peer's own reply
  in that topic, so one about work that ended elsewhere ("Codex owes an answer" on the QA of a
  PR merged the night before) climbed the stall ladder to "the admin should decide" and stayed
  open, with nothing the admin or the coordinator could do. Now a hand-off closes when every
  work item the topic links has merged or closed after it was made, and the admin can close
  the rows owed in a topic with `/owed close [alias]`; the ladder's last rung says so.

- **An open dropdown stays open on the dashboard** (`#481`). The admin picked a model from a
  dropdown and the list closed after a few seconds: the page redraws every 3 s and
  `replaceChildren()` replaces the `<select>`, which the browser closes along with its open
  list. A native select cannot be redrawn without being closed, so the page now holds the
  redraw while one is being picked in (focus, a tap, or a key on a select that already had the
  keyboard) and draws the state that arrived meanwhile once the pick is done, or the list is
  dismissed -- a tap outside the controls, `Escape`, a tab-out, or the page going away, in case
  the select never hears its own dismissal (review). Held, not skipped: the stamp is marked
  `· held while you pick` rather than left reading as current (only a picture's own time is
  marked -- an "unavailable" line is already honest about why nothing was drawn), and the
  redraw the page makes itself takes no hold (a restored focus is the page's, not the
  admin's), so the #449 keyboard behaviour is unchanged. A tap that moves the keyboard from one
  dropdown to another ends the first one's hold, not the list the second just opened.
  `tests/test_web_dashboard.py` pins the hold, the release, the outside tap, the stamp and the
  release-path focus.

### Changed

- **Each CLI instance gets its own working copy of the code** (`#486`). Above
  `limits.max_parallel_turns: 1`, every forum topic now works in a git worktree of its own —
  the project's per-topic worktree, or, for a topic with no project, one made from
  `adapter.cwd` the same way (`<base>/.swarmly-worktrees/topic-<thread_id>`, or
  `topic-<chat_id>-<thread_id>` for the same topic id in another chat; excluded through
  `.git/info/exclude`) — and each copy gets its own adapter, so two topics never share one CLI
  session. General and the bus/swarm turns keep `adapter.cwd` and take the shared lock; so does
  a topic whose copy cannot be made, so no two turns ever run in one folder at once. The copy
  is made once per topic, off the event loop, and `/cli` in a topic runs in it.
  `max_parallel_turns > 1` no longer needs `limits.allow_shared_cwd` for a git checkout (it is
  refused, with the reason, for a folder that is not one); `allow_shared_cwd: true` keeps its
  meaning as the explicit opt-in to sharing, and its startup warning. `/status` and `/where`
  name the folder of a topic with no project too, and `docs/PROJECTS.md` and
  `docs/telegram-channel.md` state the principle (the "planned" wording is gone).

## [0.12.1] - 2026-10-26

### Fixed

- A Model or Effort picked from the dashboard card or the page is stored where the turns read
  it again (`#374`). `#372` stamped the pick with the topic the *card* sits in — the 📡 Swarm
  pulse topic, or whatever `follow_pulse` resolves to — so it saved `{'tg-812': 'high'}` while
  `bus_turn_choices` read `(None, None)`, and the reply still promised "from the next turn".
  `_control_event` is back on the configured `control.topic_id` (General when there is none, and
  never a DM's thread), `bus_turn_choices` falls back to that topic before General, and a
  dashboard in the admin's DM no longer posts a `message_thread_id` into a chat that has no
  topics. `docs/telegram/COMMANDS.md` says what the buttons actually do now.

- A newcomer to a new swarm on the Telegram bus gets its role at once (`#369`). The
  coordinator's role turn and each role's greeting turn ran in General, which is
  transport-only on that bus, so with no work topic yet both were dropped, and the newcomer
  waited ten minutes and then asked the admin for a role. Now, while no work topic exists, the
  coordinator gives the first role the team lacks in its answer to the JOIN (`assigned:`),
  which the newcomer reads together with who the coordinator is, and the greeting turn is
  skipped (the role rides in every turn anyway).
- A bot on the Telegram bus never shows or sends on a git bus agreed before it moved, and
  never sets that checkout up again on a start.
- A new bot on the Telegram bus that joins a swarm still on a git bus tells the maintainer
  once, with the `/bus@bot <url>` line that moves it.
- The quickstart says to wait for the first agent's message before starting the next: two
  agents starting together both take the coordinator role.

## [0.12.0] - 2026-10-26

### Highlights

- **A first swarm on Telegram alone.** `swarmly --cli <claude|codex|agy|reasonix> ...` now writes
  a config on the Telegram bus (`bus.transport: telegram`): the lease, the topic registry,
  routing, the owed table and agent stats live in a state store in the group's 📡 Swarm pulse
  topic. No git repository is needed; `/bus <git URL>` still moves an agent onto gitbus. New
  [docs/QUICKSTART.md](docs/QUICKSTART.md) walks through a first swarm.
- **The topic registry** (docs/design/topic-registry.md): every work topic has its links (issue,
  PR, doc) with status, phase and assignees, and its agents with their sessions. The
  coordinator takes a topic's messages; other agents when named or handed work. General and
  Swarm pulse are transport-only, and a reply is always posted in its turn's topic.
- **One session per topic for every runtime**, with a handover when a session is rotated (turn
  limit, or a drift reset after repeated rule violations).
- **The dashboard**: a Topics panel, a control centre, and a Telegram Mini App
  (`web.public_host`, opened from the bot's Mini App link).
- **Housekeeping**: `/cleanup` deletes finished topics in one command; each transport deletes its
  own old posts in Swarm pulse; the pinned card is edited in place; no console windows on
  Windows; the state folder is per bot (`state.dir`) and never depends on a bus checkout.


### Fixed

- A parent issue still closes with its reason after an earlier close attempt failed (`#238`).
  `parent_notes` suppressed the "every listed slice has landed" comment once a close had
  failed, so the retry closed the parent silently — and the note outlived the landing it was
  written for. The note now carries the landing it announced (`<utc>|#65, #68`); a later poll
  whose slices have moved on posts its own line, a note from an older build (a bare timestamp)
  counts as stale, and one line per landing is still all that is said.

- GitHub notifications no longer answer a bot's own events in chat (`#87`). The backstop used
  to give every unread notification a model turn, so a publish run from three days earlier, or
  a run a double merge had cancelled, was answered in the group as a reply to "@GitHub".
  Now: a notification older than `github.backlog_hours` (default 24, `0` disables) is marked
  read without a turn, so a fresh start does not work through the past; a notification whose
  reason is `ci_activity`/`workflow_run`, or whose subject is a `CheckSuite`/`WorkflowRun`/
  `CheckRun`, never opens a turn (the CI watches and the round state own those facts); and one
  whose actor is one of the swarm's own bots — any alias, any configured handle,
  `github.login` — does not either. Both of the last two are posted instead as one short line
  in the topic that owns the item, as an ephemeral notice. A comment from a person still gets
  its turn, and the poll outcome counts what it skipped (`backlog_skipped`, `quiet_skipped`).
  The actor is the pull request's **last commenter** (`PR.comments`, new), not its author: a
  person's comment on a swarm-opened PR was quieted, because the author was the bot itself.

- A `/model`-time `prepare()` no longer erases the lease term baked into the `gh` wrapper
  (`#245` review). Rewriting it at term 0 took the term away from a merge already in flight, and
  its attribution comment lost the term it had earned; `prepare()` now keeps the term already
  in the wrapper unless the caller brings a higher one.

- The pinned dashboard no longer draws a ghost row for a bot it lists twice (`#246`). The
  presence table is keyed by whatever name a beat arrived under, so the coordinator's Telegram
  handle could sit beside its alias and the board showed a live bot next to a false
  `DOWN, stale 2.0d` for the same bot. `control_snapshots()` folds the names a bot is known by
  into its configured alias (and its own `agent.name` into its own alias) and keeps the newest
  record per bot, so each bot is one row; this bot's own live row always wins, so a stale
  record under its handle cannot replace it.

- A row owed by a bot that cannot act no longer stalls the round (`#246`). The ladder's
  reminder rung is the debtor's alone, so a paused, frozen or out-of-quota debtor never
  delivered it and the coordinator and admin rungs never came — on 23–24 Oct `WAIT merge #245
  … from Antigravity` sat for 7.5 hours while every pulse read `idle`, with Antigravity
  admin-paused. `owed_guard.stalls` now takes the blocked peers (`blocked_peers()`: frozen,
  out of quota, DOWN) and skips a skipped reminder straight to the coordinator rung in one
  interval, then the admin; the rung is recorded in the row's `stalls`, so the next tick
  carries on instead of re-sending the rung nobody could deliver, and the coordinator's rung
  says why (`… but cannot act (paused), so its reminder was skipped`). The same map refuses a
  `WAIT … from <peer>` naming a bot that cannot act, with one line — `Antigravity is paused:
  name a peer who can act` — so the transport no longer opens a row nothing will deliver.

- The merge attribution holds where the command shape varies (`#232`, review of `#229`). Who
  the guard speaks for is now **baked into the `gh` wrapper** `prepare()` writes
  (`SWARMLY_ALIAS=… SWARMLY_LEASE_TERM=… exec … gh "$@"`, and the `.cmd` twin), instead of
  being read only from the environment the caller can overwrite — so
  `SWARMLY_ALIAS=someone-else gh pr merge 5` can no longer post a comment naming another bot.
  `--match-head-commit` joins the value-taking options, so its SHA is no longer read as the
  pull request, and `pr merge` is found after leading global options (`gh -R owner/repo pr
  merge 5`) the way `split_git` finds `git`'s subcommand, so that merge is both refused for a
  role that may not merge and followed by its comment.

- `/hold` now reaches a bot that was offline when the admin sent it (`#234`). The hold was each
  bot's own state and no machine line carried it, so a bot that was down at that moment — or
  that joined later — started work while the rest of the swarm was held, and nothing showed it.
  The pulse carries `held` (`{at, reason}`, absent when the bot is not held) and, after a
  `/release`, its `released_at`; a bot whose own last `/hold`/`/release` is older than a peer's
  adopts the peer's, on the bus plane and on Telegram, so the latest admin action wins and a
  stale hold cannot come back over a newer release. The release's time is kept in the state
  file rather than the file being deleted, so a restart still knows it, and `/status` shows
  `held=` for this bot and `+held` per peer.

- A promise that says when it wants looking at is now looked at then (`#213` review). `WAKE` rows
  carry their `in=` as the row's own `deadline`, but the stall ladder measured only `updated_at`:
  a bot told "look again in ten minutes" was first reminded at `limits.stall_minutes` (thirty by
  default) and, with `stall_minutes: 0`, never. `owed_guard.stalls` now takes the row's deadline
  first — one rung when it passes, spent afterwards so a single old deadline cannot climb three
  rungs in three beats — and a ladder that is off still fires the moment a row named. `every=`
  and `until=` are refused with a pointer (nothing repeats and nothing expires: write one `WAIT`
  per thing watched) instead of being dropped silently — `WakeSpec.until_explicit` tells an
  explicit `until=` from the one `parse_line` derives from `in=`, so the refusal cannot hit a
  line that named none. With the ladder off, a spent deadline ends at that one reminder and is
  not chased to the coordinator or the admin: that is what "ladder off" means, and the docs say
  so. `in=` is required by the `WAKE` grammar, so every row this opens has a moment and there is
  no deadline-less case to flag.

- A round-state update that carried **only** a `repo` change wrote no segment at all (`#185`
  review): `fold` took `update.repo`, but `_unchanged` — the check that keeps a repeated turn
  from adding a commit to the bus — never compared it, so the field was folded when it arrived
  beside something else and dropped when it arrived alone. It is compared now, so a repo change
  is written and reaches the bus.

- A full busy queue **holds** a message instead of dropping it (`#184`): past
  `limits.busy_queue_max` the message goes to the durable inbox and is taken, oldest first, as
  each turn ends, so every message is answered in arrival order. The topic is told once per
  window that the bot is behind, with the depth, and `stats.busy_held` counts what used to be
  silently dropped. Holding is bounded by `limits.busy_held_max` (default 50): at the ceiling
  the oldest are kept and the new arrival is dropped with a word in the topic, and a held
  message's inbox record is cleared only once its turn actually exists.

### Removed

- The **WAKE timer path** (`#215`, the last of `#165`): `_wake_loop`, `_wake_tick`, the per-timer
  store, the per-firing claims and settlement window, adoption and replays, `WakeStore`,
  `WakeTimer`, `make_timer`, `decide`, `run_check`, `classify` and `_kill_group`. No turn starts
  from a clock any more: a `WAKE` line becomes a row (`wait_line.from_wake`) and a wake comes only
  from a fact — a row's observation changing (`#163`), a hand-off nobody answered, an orphaned item
  whose next actor cannot be derived (`#164`) — with the stall ladder as the backstop. `/wakes`
  stays as a pointer to `/owed`, `/status` drops `wakes=`, and `limits.wake_max`,
  `wake_tick_seconds`, `wake_check_seconds`, `wake_max_attempts`, `wake_claim_settle_seconds` and
  `wake_check_allow` are gone (`wake_max_per_reply` stays, as the bound on `WAKE` lines per reply).
  The timer tests went with the code — `tests/test_wake.py` keeps the parsing, allowlist and
  migration coverage (21, from 133) — and the drill steps only a timer could exercise are dropped
  while `test_failover` keeps the round-state half of the full-outage drill.

- The coordinator's watchdog (`#165`). `check_coordinator_watch` gave an idle coordinator a turn
  because *time had passed* — the one remaining turn started by a clock rather than a fact. It is
  gone, together with `_note_turn_for_watch`, its `coordinator-watch` state file and
  `limits.coordinator_watch_minutes`; a config that still sets the limit gets an `unknown key,
  ignored` note from `swarmly-telegram check`. What replaces it is the orphan invariant (`#164`):
  an open item whose next actor cannot be derived is a row, and the guard's ladder reminds its
  debtor, then the coordinator, then the admin — so the wake names the item it is about. The wake
  loop stays for one more slice, for timers armed before the migration; it no longer checks in on
  anyone.

### Changed

- The topic registry's flags are **on by default on the store** (`#424`, phase 9b of `#260`).
  With `state.backend: telegram`, an omitted flag now defaults to the registry side:
  `state.lease: store`, `state.owed: store`, `state.links: registry`, `state.routing: registry`.
  With `state.backend: off` — or no `state:` section at all — every default stays exactly as it
  was (`shadow` for the lease and the owed table, `legacy` for links and routing), so existing
  configs load unchanged and raise no new `ConfigError`. An explicit `shadow`/`legacy` is still
  honoured on the store too: downgrading is one config line per flag, and each value is still
  validated as before. `bus.transport` keeps its default (gitbus off by default is 9c).
  Nothing changes for a running bot until it is restarted on a build that includes this;
  §11.7 of `docs/telegram/PROTOCOL.md`, `docs/PROJECTS.md` and the config template state both
  defaults now.

- The pinned dashboard is **one clear row per bot** (`#241`). The card opened with alerts and
  then a dense line per bot; it now opens with a header line (the round, the swarm's spend
  today — turns, tokens, cost — and the time of the last refresh), then one row per bot in a
  fixed order and layout: a status icon (🔵 working, 🟢 idle, ⏸ paused, 🧊 frozen, ⚠️ stuck,
  🔴 DOWN), the alias, the role the swarm gave that bot (`agent.role`/`peers[*].role`),
  "working 3m" or "idle 12m", model/effort, today's turns, tokens and cost. Under the rows:
  the lease (holder, term, how long it holds), then the alerts — only when there are any —
  then the round's open items. Unknown stays unknown and is now a `?` in the row rather than
  the word `unknown`; a total short of the turns it covers still says `(known/turns)`. The
  buttons are unchanged, and the 4,096-character limit drops the round board first, then the
  lease, then bot rows — an alert is still the last thing to go.

- A **parent issue closes with its last slice** (round 5.5 `#227`): the poller reads the same
  refs a tracking issue's body lists — the checklist, or "split into #a, #b" — and once every
  one of them is merged (a pull request) or closed (an issue) it closes the parent itself, with
  one line naming the slices (`GitHubClient.close_issue`, comment first). The state of each
  slice decides, never a ticked box: a checklist ticked over an unmerged PR keeps the parent
  open, and an item `gh` could not answer for counts as not landed. The close is a round end
  like a hand close, so the same poll queues the coordinator's report turn, and a parent the
  transport closed is not closed twice. The refs must be **stated, not mentioned**: a
  checklist or a "split into #a, #b" line closes the parent, while a body that only names
  numbers in prose (`#189`'s own shape) closes nothing — that reading would have closed #189
  with #228 and #226 still open. The line is posted once; a close that keeps failing is
  retried without re-posting it. Item states are read with `ref_state` — one `gh api`
  call for an issue *or* a pull request — because this now runs once per poll rather than only
  when an issue closes.

- **Only the lease holder dispatches** (round 5.5 `#227`): the reviewer, developer, QA and
  researcher role texts now say they never brief or assign another bot — they report to the
  coordinator, and the coordinator hands the work out — and the coordinator's text says it is
  the one dispatcher. The 22 Oct cases were a reviewer sending a peer to a PR and a developer
  posting a wake that pinged three bots. `docs/ROLES.md` carries both rules.

- `WAKE` no longer arms a timer (round 5.5 `#165`, second slice). A `WAKE` line is read as the
  row that replaces it — the bot owes itself a look at what the check watched, with the check
  and the action written down and the item the check named, so the guard's ladder (`#164`) and
  the wakes (`#163`) carry it on facts — and the ack names the `WAIT` line to write next time.
  Nothing new enters the timer path; timers armed before this release still fire until they
  expire, and the firing machinery, `/wakes`, the adoption rules and
  `check_coordinator_watch` are removed in the next slice. The developer and coordinator role
  texts now say to declare a `WAIT` where they used to say to arm a `WAKE`.

### Added

- The dashboard can set **model and reasoning effort for any bot**, not only the bot that serves
  the page (`#373`). A pick on a peer's card is forwarded as exactly one `CONTROL` line naming that
  bot and the value (`via=dashboard`, target, value, by), and nothing changes where the press
  landed: only the named bot applies it, through its own `/model` or `/reasoning`, so its own
  allowed list and per-topic scope decide — a value it will not take is refused by that bot and the
  note is answered `failed`, never `applied`. The answer says *sent*, and the card shows the new
  value only once that bot's own beat reports it. A paused, frozen or no-longer-beating target is
  refused in words before anything goes out. Each snapshot now carries the `models` and `efforts`
  its runtime offers, so a picker on a card is filled from *that* bot's list (and is drawn disabled
  when it has reported none). `bot.cli` and `bot.memory` stay this bot's own.

- The dashboard **control centre** (`#345`, control centre 4/4): every admin command the bots take
  in Telegram is now a control on the page, carried out by the same dispatch a Telegram button uses
  (one table, one admin check, one second tap, one audit line). A `bot.` control sits on that bot's
  card (Pause, Resume, Stop turn, Restart, Model, Effort, CLI, Memory), an `item.` control on its
  round item (Nudge), a `swarm.` control in the Controls panel (Hold, Release, Pause all, Hand
  lease, Fail back, Reassign role, Cleanup, Sync, Admit, Remove) — five of them new here, wired to
  what the typed `/hold`, `/release`, `/admit`, `/remove` and `/memory clear` already do, and
  `bot.memory` refusing a press aimed at another bot's card. A control that stops or changes
  something asks twice: the first POST answers with the single-use code, a sheet says exactly what
  the second tap will do, and only `{code}` runs it. Results answer in a toast with the policy's
  own words and the card redraws at once. Without the admin's verified Mini App login every control
  is drawn disabled with the reason shown. `control.MENU_COVERAGE` maps **every** entry of
  `commands.MENU_COMMANDS` to its control(s) or panel, with one written exclusion — `/topic`, which
  needs the topic's thread id and the page publishes none — and the suite fails on a gap, on a row
  naming a control that does not exist, and on a row for a command the menu dropped. Model, Effort,
  CLI and Memory are **this bot's own** (`control.SELF_ONLY`): a pick is applied by the bot the press
  lands on, so they are drawn on the bot's own card only and a press for a peer is refused in words
  (it used to set this bot's effort and write a note naming the peer). Which page may press is the
  **server's** answer — `/state.json` carries `admin` for the request's own verified login — so a
  member's valid `initData` draws the same disabled controls as a page opened without one.

- A **view per read command** on the dashboard (`#344`, control centre 3/4): the roster behind
  `/status` and `/swarm` (role, state, model, effort, rev, and the peers this bot knows), the
  usage table behind `/usage all`, the round board, the settings section behind `/model`,
  `/reasoning` and `/role` (bot defaults plus the binding a topic overrides them with), the
  drift section behind `/drift` (score, hard count, resets today, and the kinds and weights of
  the live violations — never the ledger's evidence, which can name a topic or a path) and the
  state section behind `/state` (backend, mode, routing and whether the store is readable). A
  source nobody collected is `null`, never an empty list; one collected but not ready says so in
  words. `/memory` is served at `GET /memory.json` and only to a verified admin `initData`, the
  loopback included — checked before the page admits whether it has a memory at all — returning
  the bot's words and their size and never the file's home; a bot without a memory file answers
  `ready: false`, the page's Memory section says the login is needed when it is opened without
  one, and it is fetched once rather than on every poll. New sections: Settings, Drift, State,
  Memory, each linked from the header navigation.

- The dashboard's **look and layout** (`#343`, control centre 2/4): a header with the swarm's
  health (round, coordinator, lease, bots by state, today's spend), section navigation over
  **Swarm**, **Round & owed**, **Topics**, **Usage** (a per-bot table plus the swarm total) and
  **Controls** (a placeholder until slice 4), one card and one badge style throughout, a token
  design system with a dark palette, phone-width first with two columns from 760px. As a Mini
  App the chat's theme is taken whole: `tgWebAppColorScheme` selects a complete palette via
  `data-theme` (so a status badge is never left in the other scheme's colours -- the review
  measured 1.7-2.2:1 before this, 5.6-8.0:1 after), the chat's own theme params are applied on
  top, and a chat that sends colours without a scheme gets its palette from `bg_color`'s
  luminance. No external references, unknown values still `?`.

- The dashboard's one **write path**, `POST /api/action` (`#342`, control centre 1/4): a body
  of `{action, target?, value?, code?}` carried out by the same dispatch the Telegram dashboard
  buttons use (`control.CONTROLS` through `control_press`), so there is one table of actions,
  one admin check and one second tap. The answer is the policy's own words plus `ok`,
  `verdict`, and the single-use `confirm` code a second POST sends back. Every write needs a
  valid admin Mini App `initData`, the loopback included — a local request without one is a
  `403` and the plain page stays read-only — a cross-site `Origin` is refused, a body over
  8 KiB or not a JSON object is a `400`, and every executed action leaves one line in the
  control topic marked `via=dashboard` — on a swarm-wide control, on its own `target=*` note.
  No field of the answer is an id or a path. The action runs on the transport's event loop
  through `agent.web_action` (bounded at 30 s), so the page thread never touches the adapter;
  a slow control answers "did not answer in time, it may still have run" rather than hanging.
  The answer carries the outcome that actually happened, from this press's own record: a write
  refused because another bot coordinates reports `not_coordinator` with no confirm code rather
  than claiming success, and two presses at once never swap answers (review, #347).

- A **Topics panel** on the local dashboard (`#332`): one card per open work topic from the
  state store's registry — most recently active first, with the topic's name, each link's ref,
  status, phase and assignees, and each binding's agent, role, turns since its session was
  last rotated and drift score. A work item whose phase has not moved for
  `limits.stall_minutes` reads **stalled**, using the stall ladder's own threshold; a binding
  at its profile's `max_turns`/`max_age_hours` or over the drift reset line carries a
  **rotation due** badge. The records are the ones `/topics` reads (`topic/<id>`,
  `agent/<alias>/profile`), so a refresh costs no model turn and no gitbus read, and a
  `PHASE:` change shows on the next poll. Only public refs reach the wire — a `local` link's
  ref is a path and a `topic` link's is `T-<thread>-<n>`, so for those only the title is
  published — and only this bot's own drift score is known, a peer's staying `null`. A store
  that is not ready says **registry not ready** rather than drawing an empty panel.

- The dashboard page as a **Telegram Mini App** (`#240`, slice 2): set `web.public_host` to the
  name a tunnel gives the host and the pinned card grows an **Open dashboard** button
  (`web_app`), whose URL is `https://<public_host>/` — `web.port` is the loopback port the
  tunnel forwards to, never part of the public URL, and the button is drawn only when the
  section is enabled (both from the review of #258). The page reads Telegram's signed
  `initData` from the URL hash and sends it back on every poll, and the server checks it the way
  Telegram specifies — `HMAC-SHA256` over the sorted fields under a secret derived from the bot
  token — refusing anything older than `web.init_max_age` (default 300 s), anything dated in the
  future, anything signed by another token, and any `user.id` that is not `admin_user_id`
  (`403`); a window must be more than 0 seconds, and a request from the loopback still needs
  none, so the operator keeps the plain local page. The page is served without it and loads no Telegram script, so it stays
  self-contained. A request whose `Host` is neither the loopback nor the configured name is a
  `404`, which closes the DNS-rebinding hole opened by binding a port the LAN can name (review,
  #256). Also from that review: a bind failure is logged once and retried after `60 s` instead
  of warning on every heartbeat, `stop()` joins the serve thread with a short bound (it can run
  on the event loop), `running` means the serve thread is alive rather than that a socket was
  once made, and `web_state`'s docstring states that the HTTP thread may only call read-only
  accessors. Exposure itself stays the admin's: a tunnel forwards to `127.0.0.1`, and
  `docs/telegram-channel.md` names one way to do it.

- A **local web dashboard** (`#240`, slice 1): with `web.enabled: true` in `config.yaml`, the
  transport that holds the lease serves one read-only page on `127.0.0.1` (port 8787 by
  default) and the JSON it polls, `/state.json`. Both are rendered per request from records
  the transport already holds — the status snapshots, the `/usage` ledger, the round state,
  the lease, the roster's roles and the owed table — so a refresh costs no model turn and no
  Telegram edit. One card per bot (alias, role, a coloured badge for working/idle/paused/
  frozen/stuck/down, the topic and running time of a turn in flight, pulse age, model/effort
  and rev, today's turns, tokens in/out and cost), a strip with the coordinator, lease term,
  time left and the round's checklist progress, and the open debts underneath. A record that
  stopped being renewed is `down` whatever it last said; a number nobody reported is `null`
  in the JSON and `?` on the page, never a zero. The server answers `GET`/`HEAD` on two paths
  only (a write is a `405`, an unknown path a `404`), binds the loopback, carries no
  identifier beyond an alias, and loads nothing from anywhere — no CDN — while following the
  system's light or dark preference at phone width. It follows the lease like the pin: started
  by the first heartbeat that finds this bot coordinating, stopped by the first that finds
  another bot coordinating, and the port is closed on `stop()`. Slice 2 (the same page as a
  Telegram Mini App over HTTPS) is the admin's decision, not a flag.

- The transport says **who merged** (round 5.5 `#228`): right after a merge the role guard ran
  (`gh` wrapper, `swarmly/telegram/guard.py`), it posts one comment on the pull request —
  `Merged by DeepSeek (lease term 4) at 1a2b3c4` — with the alias and the lease term taken from
  the environment the turn runs in (`SWARMLY_ALIAS`, `SWARMLY_LEASE_TERM`, both written by
  `guard.prepare`), never from the reply, so a bot cannot claim a merge it did not make. A term
  or commit it could not read is left out, never guessed; a merge that failed, a queued
  `--auto` merge, an unguarded run, or a merge by the admin by hand leaves no comment, which is
  how a person's merge is told apart. The reviewer and QA role prompts now require the
  `— <alias>` signature on every verdict and say plainly that a formal GitHub review state is
  refused for the shared login, and `docs/telegram-channel.md` has a "Who did what" note.

- Each bot keeps its **own lessons** in `memory-<alias>.md` (`#226`): the transport reads the
  file into every turn's prompt as a short *Your lessons so far* block, and every
  `limits.memory_every_turns` turns (default 10, counted across restarts) puts one instruction
  in the turn asking the bot to update it. The bot answers with a `MEMORY:` block that is
  stripped from the reply — it is never posted — and saved. `limits.memory_max_bytes` (default
  2048, UTF-8 bytes) is enforced in code: a block past it is **refused**, the old memory stays
  and the bot is told the size and asked to compress, never truncated silently. `/memory@bot`
  shows the file and `/memory@bot clear` empties it, admin only, with a row in
  `docs/telegram/AUTHZ.md`; the file is the bot's own — never in the repository, never on the
  bus.
- The `WAIT` line (round 5.5 `#165`, first slice): a reply says what it waits on — `WAIT review
  #133 head 38f1977 from Reasonix`, `WAIT ci #173 head 9fb2f21`, `WAIT answer on the Drive
  credentials` — and the transport opens the matching row (verdict, CI, merge, progress, the
  admin's answer) with no timer and no check. A malformed line is refused in the reply with the
  shape that would work, and the line is stripped either way. An `answer` row is keyed by the
  question it asks, so two questions to the admin in one topic are two debts rather than one
  (`#209` review, folded in here because the merge landed at `32205e1`). The coordinator
  watchdog and the separate hand-off reminders are the rest of `#165`.
- A verdict is kept **once per head** (`#185`): the round state already holds the fact, so a
  repeated `review`/`qa` verdict — same `verdict`, `sha` and `by`, even with a newer `at` — writes
  no new segment and is logged as suppressed instead of restated. A verdict on a new head, or
  another bot's verdict, is still written. (The `NO_REPLY` half of the issue landed in `#180`:
  `drop_stray_silence` removes the sentinel anywhere in a reply, and a reply that is only it posts
  nothing.)
  a full queue holds more than it drops, so `busy_dropped=0` alone reads as "nothing was lost"
  while a message waits in the held queue. The `/status` line grows by one token, and the test
  that bounds its length moves with the token set.

- The head under review is frozen (`#183`): a message that claims a PR's head is checked against
  the PR's `headRefOid` and a mismatch is one notice, never a closed row; a verdict still open on
  a head the item no longer has is flagged once as a rewrite under review (the #173 case, where a
  rebuild dropped a fix); and `ready_blockers()` answers a "ready" claim with GitHub's
  `mergeable` fact and the head the verdicts were given on.

### Fixed

- The `/owed` line says the item once and with one preposition (`… owes a review verdict on
  22e68c5 for #170`), and a sweep no longer resets an observation another source made: it
  refreshes the gap it derives for a progress row, and leaves a `ci` row's polled value alone
  (`#199`). An orphan flag row also closes when its item leaves the round, not only when the
  item finds an actor (`#199`).

### Added

- A peer's message that asks several bots at once is one hand-off **per bot** (`#181`): each
  reads the shared context plus its own lines, and none of them refuses with "a peer asks
  another bot to hand this bot the work" -- the line that dropped a request eight times in
  round 5. Two asks on one line are split within the line, a line that *opens* with a run of
  handles is one shared sentence kept whole, a line that only mentions another bot is context
  for everyone, and only the first sentence after a handle counts as its ask --
  a question two sentences later belongs to the bot it is addressed to. A message that asks one
  bot, and merely names another as who should get the work, is still that one bot's.
- An open item whose next actor cannot be derived is **flagged** on its row (`⚑ no next actor: …`
  in `/owed`) instead of looking like one more coordinator debt, and the coordinator is still
  named so the item is not lost (`#194`, the second #164 invariant). The flag is computed on the
  table as the closing facts leave it, so an item only CI speaks for is flagged rather than
  looking live; it clears when the item finds its actor; and the same row's gap moves with the
  item instead of freezing at the day it opened. `/owed` says the item once, not twice.
- Invariants, deadlines and a wake budget (`#164`): an open round item nothing owes opens a row
  for the coordinator carrying the concrete gap (the #146 case, where no WAKE was armed), every
  open PR names its next actor or is flagged, a row no fact has moved for
  `limits.stall_minutes` climbs a three-rung ladder once per rung — a reminder in code, one
  coordinator turn, then the admin — and a round's coordinator wakes are capped per day by
  `limits.round_wake_budget`, pausing them and telling the admin instead of spending through it.
  The notice is said once per round per day, not once per process; the budget counts against the
  round written last (by its own `term`/`seq`/`updated_at`, not the last name); and both settings
  are validated with the rest of `limits`.
- Waking on news (`#163`, first slice): a row wakes the bot that owes it only when the value
  observed for it differs from the value that last woke anyone (`Row.woken`, `wakes`), and the
  wake names the delta -- "a result on c166987 on #146: pending to green" -- instead of "check
  again". A wake needs a bot behind it: `CI` and `admin` rows are observed, never woken, a
  debtor off the roster gets no turn, and a bot wakes only the debts it owes itself -- a peer's
  row is on the table too, but starting a turn for it would spend the news on the wrong bot. An
  escalation is posted by the coordinator alone, the swarm's one voice to the admin. A wake nobody acts on is nudged once after
  `WAKE_GRACE` (ten minutes) and escalated to the admin **once** after `MAX_WAKES`, in
  General -- news afterwards starts the count again. A bot's claim the facts do not support is
  a notice, never a closed row, and a seven-character SHA that the forty-character head agrees
  with is not a contradiction. The transport half wakes in the discussion the row names
  (General for a debt no topic owns), **holds** the wake while that topic already has a turn
  running (a queued wake usually settles the same debt), starts at most two turns a tick, and
  writes what woke whom, and when, onto the row so a restart cannot wake the same bot about
  the same observation twice.
- The expectations table's other five sources (`#174`): a sweep on the heartbeat tick opens a
  new head's CI result and both verdicts, the developer's fix row after a fix-first or QA fail,
  the coordinator's merge row once CI, review and QA agree on one head, progress on unticked
  items, and the admin's question row -- each bound to the fact that opened it. A fact the round
  state already carries closes its row in the same pass, and a beat writes only the rows that
  changed.
- The expectations table (`#162` slice 1): rows saying who owes what — a debtor, what is owed,
  the item and (when it is about one commit) the head, who waits, the fact that opened it, the
  last value seen and a deadline. Facts open and close them, never a bot's word; they are kept
  per writer under `.agents/owed/<alias>/` on the bus and folded when read, so a successor
  inherits the open ones; `/owed` lists them without a model turn. Hand-offs are the first
  source wired (`#174` wires the rest).
- Stuck detection from the CLI's own output (round 5.5 `#161`): the adapter behind each topic
  reads its CLI's stdout and stderr as they arrive and records when the last byte landed, so a
  turn that is running but not progressing shows as `stuck (silent Nm)` in the snapshot, the
  pulse and `/status` — past `limits.turn_silence_minutes` (default 5) — and back to `busy` when
  output resumes. `limits.turn_silence_kill_minutes` (default 0, off) stops such a turn through
  the `/stop` path and tells its topic once. Liveness only: it starts no turn and touches no
  WAKE. A run started with `--output-format stream-json` is read too: the reply is its
  `result` event, and a stream that ended before that event is a failed turn, not a partial
  answer posted as prose.

### Changed

- A WAKE that comes due while its topic already has a turn running is neither claimed nor
  run: it stays armed and is evaluated, expiry included, on the first tick after that turn
  ends (the tick reports `held: turn running`). A running turn often settles the same item,
  so the second turn queued behind it was a paid "nothing changed" (`#160`).

## [0.11.0] - 2026-10-21

### Added

- Self-wake timers: a reply line `WAKE in=10m every=5m until=2h check="gh pr checks 75"
  then="merge it"` arms a timer that the transport runs with no model turn. The check is a
  read-only command from an allowlist, and its exit code decides: go fires one turn, pending
  re-arms, an error or expiry starts one turn. Firings are claimed on the bus so two bots
  never fire the same timer (`#81`). A bot fires its own timers even when it does not hold
  the coordinator lease (`#96`), and timers fire on a git bus (`#100`).
- Acting coordinator: the coordinator role is a lease on the bus with terms, so another bot
  takes over when the coordinator is gone, and every side effect is fenced on the current
  lease (`#83`).
- Durable round state: the round's items and their state live on the bus and survive a
  restart (`#86`).
- `/cleanup`, short-lived notices, and reaping orphaned provider CLIs (`#63`, `#64`, `#68`).
- The online notice names the model and reasoning effort the bot runs at (`#95`), as the CLI
  really runs them: `/model`, then the bot's config, then the CLI's own settings, then the
  model its last turn reported (`#99`).
- Heartbeats: each bot writes a pulse to its own git ref on the bus with no model turn, peers
  that stop pulsing are marked DOWN, and a busy peer's hand-off clock restarts instead of
  drawing a reminder (`#82`).
- A turn cut off by a die-off is resumed once after the restart, never in a loop (`#84`).
- Nothing taken for a turn is lost to a restart: queued messages and unsent replies are kept
  on disk and replayed on the next start. A hand-off to the coordinator gets a reminder from
  its sender, and an idle coordinator with no WAKE gets a check-in turn (`#101`).
- An in-process multi-bot harness with seven failure drills, and a runbook for the live
  drills (`#85`).
- A round now ends with a report to the human in the round's topic, and closing the round's
  tracking issue is what triggers it: closing sends no GitHub notification, so the
  notifications backstop also remembers which issues carrying `github.tracking_label`
  (default `tracking`) were open and wakes the **coordinator** in the project's bound topic
  with a *post the round report now* turn when one closes. One report per closure -- an issue
  that stays closed is quiet, a reopened-and-closed one is a new round end -- and a closure
  whose turn fails stays queued, backing off and then given up loudly like a failed
  notification turn, instead of losing the round end. Only an agent whose `agent.role` is
  `coordinator` is woken, and `tracking_label: ""` disables the watch (`#25`).
- CI wake: while an agent waits on a pull request's checks, the GitHub poll
  (`github.poll_minutes`) watches that PR's check runs and wakes the agent with exactly one
  turn when they all reach a terminal state -- pass or fail, with the failing check names on a
  failure. The agent is watched for a PR it names in a reply (a `.../pull/<n>` link, or a bare
  `#<n>` in a project topic). The watch and the result reported live in
  `.agents/state/gh_ci-<alias>.json`, keyed by head commit and check state, so a restart
  neither forgets a watch nor wakes twice for a run, while a new push is reported again
  (`#24`). A pull request whose rollup is still empty stays pending rather than waking at
  once, and a `statusCheckRollup` entry in the `EXPECTED` state counts as still running rather
  than as passed. The PR's own state is read with the rollup, so a reply that names an
  already-merged or closed PR (a merge notice, an upgrade call) registers no wake: the check
  results arrived for work nothing waits on, and the watch is dropped instead. A watch
  registered by a reply during a wake survives that poll, and a wake in a topic with no
  context id is refused instead of running in the shared General session (`#24` review).

### Changed

- The developer role ends every turn with a push or a WAKE, opens a draft pull request on
  its first turn, and never force-pushes another agent's branch (`#97`).
- Only the admin deploys, and a tracking issue closes only when every item is done (`#65`,
  `#66`).
- The coordinator's role text now says to act in the turn that brings the last missing piece:
  when that turn produces the review merge, the QA pass or the green CI, the coordinator
  merges, ticks the checklist and hands out the next assignment before the turn ends, instead
  of promising to act later ("I'll ping you then"), which is how a round stalls (`#26`).

- `/status` reports the revision the transport **runs** (`rev=`), resolved once at process
  start, and compares it with the checkout's own `HEAD`: after a deploy repoints the checkout
  under a live transport, the process keeps its code and the status answers
  `rev=<running> checkout=<head> drift=restart-needed` until it is restarted. Every envelope
  the process emits carries the same running revision, so the online notice cannot claim a
  revision the process is not executing (`#32`).

- The reply budget is a setting now, not a slogan: `limits.reply_chars` (default 500) is what
  the turn rules ask for and what a reply ticket is held to, and `projects.<key>.reply_chars`
  gives one project's topics their own — a plan-shaped topic can ask for 1500 while the rest of
  the swarm stays at 500. A topic with no override, and every reply ticket (it carries no
  topic), uses the global number; an explicit value above `max_message_chars` is refused at
  load, while the default is clamped to it. A reply ticket carries the budget of the turn that
  raised it, so a topic allowed 1500 is not refused for following its own rules, and the
  ticket's CLI hint states that same number; gitbus turns are held to the global one too. Both
  example configs and `docs/telegram-channel.md` show it (`#31`).

- The reviewer's role text asks for one review pass that lists **every** blocker, instead of
  reporting them one per round-trip, so the author can fix them all in one push. And only the
  coordinator nudges a peer that has gone quiet — once, before it reassigns or escalates;
  every other role reports the stall to the coordinator instead of chasing the peer, so a
  stalled agent is not pinged by three bots at once (`#33`).

- `docs/telegram/PROTOCOL.md` and `docs/ROLES.md` say where the line runs: the ACK-less
  delivery retry (re-send a REQUEST, `/ping` at its `ttl`, mirror to the bus, escalate) belongs
  to whoever sent that REQUEST, while chasing an owner whose *work* has stalled is the
  coordinator's alone. `ROLES.md` calls the two role-wide rules "cross-role" and loses a stray
  blank line (`#55`).

- The role prompts an agent actually receives (`developer`, `reviewer`, `qa-tester`,
  `researcher`) carve the ACK-less delivery retry out of "do not chase a peer": a REQUEST of
  theirs still without an ACK is re-sent, `/ping`ed at its `ttl` and escalated up the ladder —
  a retry is not a nudge. `ROLES.md` uses the same word (`#57`).

- Rung 1 of the retry carve-out in the role prompts reads as the single step `PROTOCOL.md`
  defines — "at `ttl`, re-send the REQUEST with `/ping`" — rather than as two, and the
  coordinator's test now refuses the carve-out in its own prompt, where it would blur the
  rule rather than permit anything (`#59`).

### Fixed

- A bot whose provider says the quota is gone *and* when it comes back freezes on the first
  failure, instead of after `limits.quota_freeze_threshold` failed runs: the peers get
  `FROZEN` while the work can still move, and the notice of the failed turn now replies to the
  message that failed. A plain `429`/rate limit still takes the threshold however long its
  `Retry-After` is, so a half-minute blip does not hand the bot's work away (`#51`).

- Topic memory keeps each brief whole and applies its length cuts only when a recap is
  rendered, so a task posted at length still reads as the full task in the stored record
  rather than being truncated on the way in (`#30`).

- A bare alias in prose names a bot without addressing it: the alias now counts as an
  address only where it reads as one — `@Codex` anywhere, or an alias opening a line as its
  addressee (`Codex, …`, `Hermes: …`, `Codex and Antigravity, …`). Before, "Codex said the
  diff is fine" was enough to append `@codex_bot` to the message, and that appended handle is
  what the peer's transport routes on, so a report that mentioned a peer in passing pulled
  the peer into another bot's exchange. A run of handles closing a message that already
  addresses another bot is now read as the transport's delivery trailer, not as the
  recipient; a hand-off's own handles (issue #27) are in the body and still count (`#28`).

- Every @handle in a peer bot's hand-off counts as addressed, on one line or over several,
  whether it opens the message or sits in a list of three or more bots: a list a bot writes
  is a hand-off, not a roster, so nothing in it is second-guessed. A mention that is still
  dropped (a peer asking another bot to hand the work on, or the bot-to-bot cooldown) is
  reported back to the sender, naming the handle and the reason, so a lost hand-off never
  reads as one that was taken; the report is per sender, so a second peer's dropped hand-off
  inside the same window is still answerable (`#27`).

- A bot frozen on quota no longer goes silent and stays frozen for good. The freeze ends by
  itself at the reset time the provider's error gives (else after `quota_retry_minutes`), and
  a person who addresses the frozen bot is told why and how to resume. `/status` shows the
  freeze, `/model@<bot> <name>` lifts a quota freeze to try the other model (instead of
  promising a turn that never came), and `/resume` tells the peers. Peers keep track of frozen
  bots, show them in `/status`, and every turn's prompt names them so work goes to a bot that
  can take it.

- A turn run from the bus uses the `/model` and `/reasoning` choice of the topic it is about
  (General's when it names none) instead of the CLI's default model.
- A reply that arrived as `↪ (k/n)` parts is joined back into the one message the sender
  wrote before the turn runs, whatever order the parts arrive in, and the turn runs from part
  1: its message id, its reply target and its raw message are the ones the answer goes back
  to. Parts that never all arrive are delivered as what arrived, with a note naming the
  missing ones, instead of being held forever or answered as fragments. Each part's marker
  carries the reply's own token (`(2/3 #9fa0c1)`), so two replies by one sender that
  interleave can never be joined into one mixed message. The token is what a part is joined on:
  a part with no token cannot be attributed to a reply, so a sender that writes none (a
  transport older than this one) is not joined — its part 1 runs its turn as before, and its
  later parts stay continuations that start no turn, never two messages in one turn. A token
  that contradicts itself (another total, different text at an index already held) goes out as
  what arrived rather than joining two replies into one. One cap, `MAX_REPLY_PARTS` (20), bounds
  both ends:
  `limits.max_reply_parts` above it is clamped at load, and a part header above it is refused
  as ordinary text, so no sender can name a total that reserves the receiver's memory; a number
  written with more digits than the marker accepts (three) does not match it at all, so the
  sender's number is never converted at a size the receiver cannot bound. Buffers
  and their timers are bounded and cancelled when a reply is delivered, are not allocated for
  a bot whose messages are ignored anyway (`limits.strangers: ignore`), so numbered fragments
  cannot leave live timers behind. A fragment whose first part never came keeps its `↪ (k/n)`
  marker when the window closes, so it stays a continuation and never starts a turn of its own,
  even when its text names the bot. Parts can arrive while a held reply is being delivered, so
  the buffer is read again after every await: a part that opened a buffer meanwhile is joined
  with its reply instead of being overwritten and lost (`#29`).

## [0.10.1] - 2026-10-17

A correctness round: the suite is hermetic on hosts that run an agent, and the bugs that each
cost a live turn are fixed. No default permission level and no adapter flag changed.

### Added

- A hermetic test suite: `tests/gitenv.py` scrubs the inherited agent environment (guard
  hooks, `SWARMLY_ROLE`, the agent's commit identity) from every git spawn -- including
  per-alias guard directories (`guard-<alias>`) on `PATH` -- an `envguard` pytest plugin
  applies it to the whole run, and CI proves the scrub end to end by running the suite inside
  a fake guard environment (`#7`, `#14`). `tests/test_ci_workflows.py` fails the suite when a
  workflow file stops parsing, instead of leaving GitHub to reject it before any job starts
  (`#7`, `#14`).
- The suite's git-spawn guard reads the AST, so a git call cannot slip past it: literal and
  aliased argv, loop targets, `launch = subprocess.run`, `shell=True` command lines,
  `os.system`/`os.popen`, and an `env=` that only *mentions* `git_env`, splats
  `os.environ` back in, or reaches the helper conditionally are all rejected (`#7`, `#14`).

### Fixed

- A corrupt agent registry now fails loudly instead of loading as an empty registry, which
  silently dropped every peer it named (`#8`, `#15`).
- The Antigravity adapter parses `agy -c` as `--continue`, a flag with no value, instead of
  reading the next token as a conversation id (`#9`, `#16`).
- The Antigravity model-name regex accepts the documented mixed-case engine names, and the
  model reaches `agy` as one unquoted token on Windows as well -- the quoted token the
  command template produced matched no model (`#10`, `#17`, `#21`).
- `init --home-channel` works on a fresh config: the value lands in
  `agent.home_channel_id` instead of the command exiting 2 and asking for a hand edit
  (`#11`, `#18`).
- The GitHub notifications backstop no longer marks a notification read when the turn
  failed. A failed turn leaves it unread so the next poll retries it, with per-thread
  exponential backoff and a loud give-up after three attempts (`#12`, `#19`).
- An agent that was offline while peers joined catches up on them: members already in the
  roster become its peers without `/admit` (`#5`).

## [0.10.0] - 2026-10-16

The one-command join.

### Added

- Join the swarm with one command: an agent takes its alias, role and peers from the roster
  instead of a hand-edited peer list, and roles ship as playbooks (`#3`).
- `docs/JOIN.md` documents the join, including what the live Telegram test changed (`#4`).

### Changed

- Membership trust is tightened: handles appended to a field no longer leak into other
  membership fields, the join launcher checks what it launches, and `/swarm` stays quiet
  while a join is in flight (`#3`, `#4`).
- `/swarm` counts a peer's `SEEN` as online, so a live agent is no longer reported as
  offline between heartbeats (`#3`).

### Removed

- Hermes Agent is no longer presented as a supported, tested runtime (`#2`).

## [0.9.0] - 2026-10-12

First public release.

### Added

- Multi-agent orchestration for coding-agent CLIs (Claude Code, Codex, Antigravity,
  Reasonix, Hermes) over Telegram forum topics and a signed git bus.
- Two planes that need no public IP and no open ports: a durable plane (gitbus in
  `.agents/inbox/`, a synced folder, or Google Drive) and Telegram as the instant plane.
- Signed message envelopes with an offline-capable record that catches up on its own, an
  optional TCP gateway for agents on the same network, and topic-to-project routing with
  GitHub as the durable plane.
- Roles: coordinator, developer, reviewer, QA tester, researcher, or your own.

[Unreleased]: https://github.com/eeftychiou/swarmly/compare/v0.16.0...HEAD
[0.16.0]: https://github.com/eeftychiou/swarmly/compare/v0.15.0...v0.16.0
[0.15.0]: https://github.com/eeftychiou/swarmly/compare/v0.14.0...v0.15.0
[0.14.0]: https://github.com/eeftychiou/swarmly/compare/v0.13.2...v0.14.0
[0.13.2]: https://github.com/eeftychiou/swarmly/compare/v0.13.1...v0.13.2
[0.13.1]: https://github.com/eeftychiou/swarmly/compare/v0.13.0...v0.13.1
[0.13.0]: https://github.com/eeftychiou/swarmly/compare/v0.12.1...v0.13.0
[0.12.1]: https://github.com/eeftychiou/swarmly/compare/v0.12.0...v0.12.1
[0.12.0]: https://github.com/eeftychiou/swarmly/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/eeftychiou/swarmly/compare/v0.10.0...v0.11.0
[0.10.1]: https://github.com/eeftychiou/swarmly/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/eeftychiou/swarmly/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/eeftychiou/swarmly/releases/tag/v0.9.0
