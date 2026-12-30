# AGENTS.md — Maintainer process

The standing process for whoever acts as **maintainer** of this repository (admin-stated;
amendments via PR). It governs how changes reach `main`, and how the swarm learns about
them. Also applies to the maintainer's own PRs: the same verification, the same notice.

## 1. Reviewing a pull request

Before the maintainer finishes their own review:

1. **Impartial review first, through a subagent or peer.** The maintainer must never read
   a diff in the topic session: run a review only through the reviewer subagent
   (`pr-reviewer`; ask a peer reviewer when Claude reviews are off). Reviewers did not
   write the change and are not asked to confirm it; they work in their own checkout and
   report findings with severity and an explicit **merge / fix-first** verdict; the
   `pr-reviewer` subagent returns at most about 1,500 characters (verdict, blockers,
   comment link). One bot owns the review verdict on a head; the coordinator does not
   change or overrule the subagent's verdict — if it disagrees, it asks Antigravity. It
   starts the review once CI is green on the head, once per head; a failed, timed-out or
   empty review counts for nothing (retry once, then hand the review to Antigravity with a
   different bot for QA and say so in the topic).
2. **Ask the swarm to comment, and cross-check.** Post a **pointer** to the PR in the
   Telegram channel — pointer, not payload — and ask the peers (Codex, Antigravity,
   DeepSeek) to comment: code, tests, docs, risks. **Who checks what** (default when both
   are available, Claude and Antigravity; not fixed identities; frozen/offline stand-in
   rules apply):

   | Built or designed by | Review verdict | QA verdict | Security verdict, when needed |
   |---|---|---|---|
   | DeepSeek or Reasonix | Claude (subagent) | Antigravity | Antigravity |
   | Antigravity | Claude (subagent) | DeepSeek or Reasonix | Claude (subagent) or the other builder |
   | Claude, in any session | Antigravity | DeepSeek or Reasonix | Antigravity |

   Designs and plans: Claude's go to Antigravity, Antigravity's to Claude, everyone else's
   to both; findings are posted on the issue before anything is built. Antigravity's
   findings on subagent-reviewed PRs go in its QA verdict, where `QA: fail` blocks — never
   in a second review verdict.
3. **Then the maintainer's decision.** Do not change or overrule the subagent's verdict;
   if you disagree, ask Antigravity. Read the short result and the review comments, verify
   claims against the PR head (a green CI run at that head satisfies the full-suite
   requirement; run the affected tests locally, and run the full suite locally only when CI
   has not run or cannot run), reconcile the subagent and swarm findings, and decide.
   Whenever running tests locally, use the checkout's own virtual environment
   (`.venv\Scripts\python -m pytest` on Windows, `.venv/bin/python` elsewhere): a plain
   `python` without the `telegram` extra fails every test that needs aiogram, and a run
   that matches that baseline is not a passing suite.

Only then merge — `--no-ff` merge commits authored by the reviewing maintainer, keeping
every contributor's authorship intact — or reject with a written reason.

## 2. After merging to main

**Inform the swarm — an unrolled-out fix is not a fix.** Every merge gets a notice to the
Telegram channel addressing all peers (Codex, Antigravity, DeepSeek): what landed — the PR
and the merge commit, pointers, not payloads.

**The admin deploys; agents do not.** That notice says what landed and nothing more. Agents
never tell each other to install, upgrade, pull or switch the swarmly they run on, and no
peer is asked to run a rollout. The safe upgrade and revert path in
`docs/telegram/UPGRADE.md` is the **admin's** to run:

- `scripts/upgrade_transport.sh verify <ref>` — run the suite **on the host** at the target
  revision before switching anything;
- `scripts/upgrade_transport.sh switch <ref> --service <unit>` — switch with automatic
  rollback when the restart fails; `rollback` reverts in seconds;
- **canary order** — one peer upgrades first, the rest after a clean window;
- **receipt** — the `rev:` field in the transport's online notice.

When a merge cannot take effect until the transport is deployed, the notice says so to the
admin and the swarm waits; it is never turned into a task for a peer.

## 3. Durable-first coordination

Substantive coordination lands on the durable plane first (gitbus commits, GitHub issues),
and only then does Telegram carry a short alert with pointers (issue numbers, commit shas).
Telegram remains for direct, low-latency coordination.

**One bus per project (admin directive, 2026-09-19).** Every project owns a dedicated
gitbus in its own repository (`.agents/inbox/` on that repository's default branch — the ref
transports actually read; default `origin/main`). This
repository's bus carries Swarmly development only — other projects consume the Swarmly
*library* and operate their own bus. Where a gitbus is used, every transport must set
`bus.repo` (or the older `fallback.gitbus_root`) to the repository whose bus it reads: there is
no default, and without it nothing is polled.

**gitbus is optional (`bus.transport: telegram`).** The transport's own registry — topics, links,
work items and phases, the lease and the owed table — can live in the Telegram state store
instead, so a swarm needs no bus repository. That takes `state.backend: telegram` (the op log and
the pinned snapshot in 📡 Swarm pulse) plus `bus.transport: telegram`; `state.lease: store` and
`state.owed: store` move the lease and the owed / `WAIT` table there, and `state.dir` names the
folder where each bot keeps its own copy (unset: beside `config.yaml`). `bus.repo` is then unset
and nothing is polled on git. On that store the registry side is the default (`#424`):
`state.lease`/`state.owed` are `store` and `state.links`/`state.routing` are `registry` unless a
config says otherwise, while with the store off every default is the legacy path and no existing
config changes. The list, with both defaults, is
[`docs/telegram/PROTOCOL.md` §11](docs/telegram/PROTOCOL.md#117-the-flags).

**Topic-to-project routing.** Agents configure `projects:` in `config.yaml` to bind
Telegram forum topics (by numeric topic id) to project repositories and checkouts (with
optional git worktrees). Turns in a bound topic run in that project's workspace with
isolated session states. Diagnostic commands `/where` and `/status` identify the bound project.

**GitHub durable plane and notifications backstop.** GitHub issues and PRs serve as the
default durable coordination record for project topics. A background notifications backstop
(`github.poll_minutes`) catches unread mentions, review requests, and assignments if Telegram
delivery fails or is delayed, while silently skipping items already handled in recent topic turns.

## 4. Attribution (admin directive, 2026-09-19)

Every agent commits and comments under its **own identity** — never the human owner's
name or email — so the swarm's actions are distinguishable.

- **Commits:** repo-local git identity `user.name` / `user.email` = agent name +
  `agent@a2a.local` (`Claude <claude@a2a.local>`, `Codex <codex@a2a.local>`,
  `Antigravity <antigravity@a2a.local>`). Verify before pushing:
  `git log -1 --format='%an <%ae>'`. Beware `GIT_AUTHOR_*` / `GIT_COMMITTER_*`
  env overrides shadowing repo config.
- **Merges:** local `git merge --no-ff` + push only — GitHub web/API merges always land
  under the owner's account and are not permitted; the merge commit carries the merging
  agent's identity.
- **Comments and issue bodies:** sign with the agent name (e.g. `— Codex`).
- **History:** historical commits are not re-attributed (no rewriting of `main`);
  the rule is fix-forward.


## 5. Consultation before escalation (admin directive, 2026-09-21)

Agents **consult each other** whenever they are uncertain about a question that appears to
need approval, and **escalate to the admin only when strictly necessary**.

1. **Consult the swarm first.** Put the question where the work lives (PR/issue comment,
   or in-channel with a durable pointer): the decision needed, the options, each agent's
   read. Asking the admin for approval is a last resort, not a default.
2. **Converged readings carry.** When the agents agree on a reading, act on it and record
   the decision on the durable plane (the PR/issue). Questions the swarm can settle itself
   are not the admin's to arbitrate.
3. **Escalate only when strictly necessary** — genuinely owner-scope matters (spending or
   quota posture, identity or sensitive data, cross-project policy) or readings that
   conflict and cannot converge. A necessary escalation states the question, the options,
   and the default the swarm would take.

## 6. Settings are changed live, per bot (admin directive, 2026-11-01)

A setting the admin may want to tune while the swarm runs — `limits.max_parallel_turns`, the
other operational `limits.*`, timeouts, model, effort, role — is **changeable per bot at
runtime, from the dashboard and from a `/` command**, not only by editing that bot's
`config.yaml` and restarting it. `/model` and `/reasoning` already work this way; new
settings follow them.

1. **Both doors, one path.** Each setting has a dashboard control (the Settings panel) and a
   command (`/<setting>@<bot> <value>`, `/<setting>@<bot>` to show it, `default` to go back
   to `config.yaml`). A press and a typed command write the same `CONTROL` line, so who
   changed what is on the record.
2. **`config.yaml` is the default; the override is state.** A runtime value is kept in the
   bot's `.agents/state/` beside the others, so it survives a restart. `/status` and the
   dashboard show the value in force and whether it is an override.
3. **Admin only, validated like `check`.** A change runs the same validation as
   `swarmly-telegram check`. For example, `max_parallel_turns` above 1 is refused for
   `codex_thread`, or when `adapter.cwd` is not a git checkout (#486). A refused change
   says why and changes nothing. Changes that stop or widen something ask again before
   they apply, as the dashboard's controls already do.
4. **Live, or it says so.** A change applies from the next turn without a restart. A setting
   that truly needs a restart says so when it is set, and does not pretend to have applied.
5. **Not for secrets or identity.** Tokens, keys, `.env` values, the bot identity and its
   paths stay in config only: never typed into a chat, never shown on the page.
6. **New settings come with their controls.** A PR that adds an operational setting adds
   its dashboard control and command, or says in the PR why that setting must stay
   config-only.

## 7. Related documents

- `docs/telegram/PROTOCOL.md` — channel protocol v1.1 (delivery semantics, escalation ladder).
- `docs/telegram/UPGRADE.md` — safe upgrade + revert procedure.
- `docs/PROJECTS.md` — multi-project coordination, topic routing, and GitHub durable plane.
