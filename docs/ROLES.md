# Agent roles

A role says what an agent is for: who plans, who builds, who checks. Give each agent one, and
every turn it takes carries the role's instructions, while its peers know whom to hand work to.

Roles follow the shape of [Claude Code subagents](https://docs.claude.com/en/docs/claude-code/sub-agents):
one Markdown file per role, YAML front matter with a `name` and a one-line `description` of
what the role is for, and the role's standing instructions as the body. The practices behind
the built-in roles are the ones that make subagents work well: one clear responsibility per
role, an explicit workflow, a definition of done, and stated boundaries (what the role must
not do), so agents check each other instead of overlapping.

## Built-in roles

| Role | What it does | Must not |
|---|---|---|
| `coordinator` | dispatches without doing the work itself (never reads a diff, files, docs or CI logs in the topic session; runs a review only through the reviewer subagent — or asks a peer when Claude reviews are off — and acts on its short result; does not change or overrule the subagent's verdict — if it disagrees, it asks Antigravity; its long-lived topic session stays small), turns a goal into a tracking issue and small issues (or slices) with acceptance criteria, assigns them via `ASSIGN:` (holding blocked slices) — the only role that briefs or hands work to a bot, keeps status, is the only one who nudges a stalled peer (once, before reassigning or escalating; escalates after two reassignments or >2 `fix-first`/`QA: fail` loops), merges PRs once reviewed (`Verdict: merge`), QA-passed (`QA: pass`) and green in the same turn the last missing piece arrives, posts the round-end report in the round's topic when the tracking issue closes (`github.tracking_label`), escalates to the human | write product code, approve PRs, merge before review and QA, decide what only the human can, tell a peer to install/upgrade/pull/switch swarmly — the admin deploys |
| `architect` | turns a goal into a design document and a phased plan of small slices (acceptance, files, size, dependencies, merge order) before any code, asks the peers to review the design, and stops at the admin's go | write product code, open implementation PRs, start a phase without the admin's go |
| `developer` | implements assigned issues as tested pull requests (acceptance-test-first with `Red:` / `Verified:`), posts PR + head SHA in the topic, answers review with fix SHAs | merge its own PR, widen scope, skip tests, push `WAIT ci` on a deliberately red head |
| `reviewer` | reviews pull requests in one pass with every blocker listed, severities, head SHA, and a signed `Verdict: merge` / `Verdict: fix-first` PR comment (never formal GitHub review); as Claude's `pr-reviewer` subagent it starts fresh in its own checkout with the PR, head SHA, design pointer and last reviewed SHA — never the coordinator's opinion — posts the verdict itself and returns ≤~1,500 chars; its verdict is the one review verdict on that head | push to the author's branch, approve its own work, report blockers one review at a time, write QA's verdict unless transport-declared stand-in |
| `security-reviewer` | threat-models designs and reviews changes for security (auth and authority, secrets, injection, sandbox, supply chain), names the trust boundary, and gives a signed `Security: pass` / `Security: block` for the head | push to the PR branch, merge, waive its own block, write a `Verdict:` or `QA:` word |
| `qa-tester` | tests a PR's acceptance criteria and regressions end-to-end, reports head SHA, commands, and `QA: pass` / `QA: fail` signed PR comment (unrun checks marked "not run"), files bugs; by default QAs DeepSeek/Reasonix PRs and puts findings in the QA verdict when Claude's subagent gave the review (never a second review verdict) | fix product code, push commits to the PR branch under test, report checks it did not run, write reviewer's verdict |
| `researcher` | answers technical questions within a stated time box using primary sources (version + date), naming the decision and owner in a signed issue comment | change the project's code or commit scratch files |

The full text of each is in [`swarmly/telegram/roles/`](../swarmly/telegram/roles/).

## Who checks what

Default when both are available (Claude and Antigravity; not fixed identities; frozen/offline
stand-in rules apply):

| Built or designed by | Review verdict | QA verdict | Security verdict, when needed |
|---|---|---|---|
| DeepSeek or Reasonix | Claude (subagent) | Antigravity | Antigravity |
| Antigravity | Claude (subagent) | DeepSeek or Reasonix | Claude (subagent) or the other builder |
| Claude, in any session | Antigravity | DeepSeek or Reasonix | Antigravity |

- **Claude's reviews run through a fresh `pr-reviewer` subagent.** The coordinator must
  never read a diff in the topic session: it must run a review only through the reviewer subagent
  (or asks a peer when Claude reviews are off), and only the subagent's short result
  (verdict, blockers, comment link) enters the session. The subagent starts fresh in its
  own checkout with the PR number, head SHA, design pointer and last reviewed SHA — never
  the coordinator's opinion — posts the signed verdict itself, and is held to the reviewer's
  limits in code (no edits, push, merge or control lines). It starts the review once CI is
  green on the head, once per head; a failed, timed-out or empty review counts for nothing: retry
  once, then give the review to Antigravity with a different bot for QA and say so in the
  topic. The coordinator does not change or overrule the subagent's verdict — if it
  disagrees, it asks Antigravity. With `/claude_reviews` off or a non-Claude adapter,
  nothing changes.
- **One bot owns the review verdict on a head.** The gate takes the latest review verdict,
  so a second review verdict could hide a `fix-first`; Antigravity's findings on these PRs
  go in its QA verdict, where `QA: fail` blocks.
- **Designs and plans:** Claude's go to Antigravity, Antigravity's go to Claude, and
  everyone else's go to both; findings are posted on the issue before anything is built.
- **Not fixed identities:** if Claude or Antigravity is frozen or offline, the transport's
  stand-in rules apply.

**Docs-only PRs.** A PR whose changed files (including a rename's old path) are all under
`docs/**` or markdown (`*.md`, `AGENTS.md`) is QA-satisfied without a QA pass, and QA may write
`QA: n/a`; the reviewer's `Verdict: merge`, green CI, Security where required and admin approval
for protected paths still apply.

Two cross-role rules. A reviewer reads the whole diff and lists **every** blocker in one pass,
so the author fixes them in one push instead of a round per finding. And only the coordinator
nudges a peer that has gone quiet: it asks once, then reassigns or escalates. Every other role
reports the stall to the coordinator rather than chasing the peer itself, so a stalled agent is
not pinged by three bots at once.

**Only the lease holder dispatches (#227).** The coordinator — whoever holds the lease, the
configured one or the acting coordinator after a failover — is the one that briefs, assigns and
hands work to a bot. Each role carries a one-line statement of the dispatcher, nudge, and
admin-deploys rules; the full rules, escalation ladder, and control-line syntax (`LINK:`,
`ASSIGN:`, `PHASE:`, `WAIT`, `NEXT_STEP:`, `ROLE:`) live in
[`telegram/PROTOCOL.md`](telegram/PROTOCOL.md). A reviewer's "Codex should review #170", or
a developer's message naming three bots, is a second dispatcher the round does not have.

**A parent issue closes with its last slice (#227).** When an issue lists sub-issues or pull
requests — a checklist, or a line that says what the list is ("split into #a, #b", "slices:
#a, #b") — the transport reads those refs, and once every one of them is merged (a pull
request) or closed (an issue) it closes the parent itself, with one line naming the slices. The
refs have to be **stated, not mentioned**: a body that only names numbers in prose closes from
nobody, so `#189`'s "see #117, #133, #153, #154" is a mention and its parent waits for the
coordinator. The state of each slice decides, never a ticked box, so a checklist ticked over an
unmerged PR keeps the parent open. And the transport closes a parent once: the line goes out on
the first attempt, and a close that keeps failing is retried without re-posting it. The close is
a round end like a hand close: the coordinator gets the report turn. This is why #117 no longer
sits open after #133, #153 and #154 all merged.

**The coordinator's registry lines (#260).** The coordinator records the topic's work in the
registry from its own reply, and the transport records the lines without posting them:
`LINK: <ref> [as work|reference|tracking] [— title]` adds an item to the topic,
`ASSIGN: @bot <ref|L1> as <role>` gives one to an agent, and `PHASE: <ref|L1> <phase>` says where
it stands (`research`, `design`, `development`, `review`, `qa`, `done`, `blocked`). A link is
added explicitly and never guessed from what was said in the chat: ref-learning is gone
(#472), and nothing a message merely mentions becomes a link. Only the coordinator writes these lines; the admin does the same with `/topic #N`,
`/link`, `/unlink` and `/phase`, and a developer whose PR opens from the topic asks the
coordinator to link it rather than linking it itself; no other role writes the registry.
The section is [`telegram/PROTOCOL.md` §11](telegram/PROTOCOL.md#11-the-topic-registry-phases-38-landed-behind-flags).

**The admin deploys.** No agent tells another to install, upgrade, pull or switch the
swarmly it runs on; a post-merge notice says what landed (PR, merge commit) and stops
there. [`telegram/UPGRADE.md`](telegram/UPGRADE.md) is the admin's path, not a peer task.

Chasing a stalled owner is not the same thing as retrying a delivery. The escalation ladder in
[PROTOCOL.md](telegram/PROTOCOL.md#escalation-ladder) — at `ttl`, re-sending the REQUEST with
`/ping`, mirroring it to the bus, escalating to the human — belongs to whoever sent that
REQUEST, whichever role it has: a retry is not a nudge.

## Acting coordinator and succession (issue #83)

**Per project (dashboard v2 §6.3).** Each project has its own lease, `lease/<key>` in the
state store (it needs `state.lease: store`). Only the project's members may hold it, and
succession is the project's **member order**: the regular coordinator first, then the members
after it. A candidate must be up, and must be allowed to hold `coordinator` beside its own
roles (`coordinator` + `developer` never is), so a developer does not become the project's
coordinator. When the regular coordinator returns, the acting coordinator hands the lease back
at its next renewal boundary — never mid-turn — and the transport posts the hand-over into the
project's topic: the brief, the last round when the topic has recorded round state, and, when
the project has an open tracking issue, a pointer to its living plan in that issue. When no
member qualifies, or only one member is online (nobody could check its work), the project is
**auto-paused**: a derived condition, not a store write, so its topics get no turns and the
next beat with enough members clears it. The pulse shows `auto-paused: <reason>`. The
**swarm** lease keeps General and swarm-wide duties (the pinned card, the store,
cross-project notices) and does not dispatch project work.

The coordinator role can also be held by an **acting coordinator** under an append-only bus
lease (`.agents/leases/<term>-<alias>-<nonce>.json`), for a swarm with no store lease.

- When the appointed coordinator is offline, frozen, or its lease lapses past `takeover_minutes`,
  the first eligible successor in succession order (`reviewer` -> `qa-tester` -> `developer`)
  takes over as acting coordinator at term `N+1`.
- The acting coordinator inherits coordinator duties: merging reviewed, QA-passed, green PRs in
  the same turn, nudging stalled peers, declaring `WAIT` rows, and posting round reports.
- An acting coordinator does **not** inherit owner or admin powers (`/role`, `/admit`, `/remove`).
- A demoted or returning coordinator yields the lease and steps down to peer.

## How an agent gets its role

Roles are not written in any config. An agent started with `swarmly --cli ...` asks the swarm
for one when it joins ([JOIN.md](JOIN.md)): the coordinator's agent picks the role that fills
the team's gap and answers `ROLE: @bot <role>`, which every agent records. The first agent
of a swarm coordinates. The maintainer overrides any role at any time:

```
/role @codex_bot reviewer
```

**The swarm fills its own gaps.** The coordinator also switches a peer's role later, with a
`ROLE: @bot <role> <reason>` line in any of its replies: when a role the round needs has no
working bot (frozen, paused, out of quota or down) or a bot keeps failing at its role. Every
agent records the change, the group sees it with the reason, and the line itself is not
posted. The coordinator cannot give or take the coordinator role; only you move it.

The role's instructions reach the agent at once: its next turn introduces the role in full
and asks it to request its first task from the coordinator, and from then on they ride in
every turn. Every agent also knows the team's roles, so it knows whom to hand work to.

A config written by hand can still start an agent with a role and list its peers' roles
(`swarmly-telegram init --role developer` writes the `role:` line):

```yaml
agent:
  alias: Codex
  role: developer                  # where it starts; a role the swarm gives later wins

peers:
  Antigravity: {username: agy_bot, role: qa-tester}
```

`check` prints the resolved role and the peers' roles, and fails on a role it cannot find.

## Project roles

A project overrides a built-in role, or adds its own, with a file in
`.agents/roles/<name>.md` of its bus checkout (`bus.repo`), looked up before the built-ins:

```markdown
---
name: data-engineer
description: Owns the ingestion pipelines and their tests.
---
You are the swarm's data engineer. ...

Boundaries: ...
```

The name must match the file name, use lowercase letters, digits, `-` or `_`, and the body
stays under 6000 characters, since it rides in every turn.

**Trust.** Project role files are read only from the bus checkout (or from an explicit path
in `agent.role`), never from a per-topic worktree or a separate `adapter.cwd`: agents edit
those and check out pull-request branches there, and a branch must not be able to rewrite
the reviewer's instructions. That protection holds only when the agent works somewhere other
than the bus checkout. `swarmly-telegram init --bus-repo X` without `--cwd` makes the bus
checkout the working directory too; then a branch checked out there can change the roles,
just as it can change the `AGENTS.md` or `CLAUDE.md` the CLI loads, and `check` says so.
For reviewer and QA agents, give the agent its own clone or worktree (`--cwd`). Swarmly never
moves the bus checkout forward on its own, so a role change takes effect when you pull it
there; the role is read when an adapter is built, so restart the agent to be sure every
turn uses it. If a role file breaks after startup, the agent logs a
warning and runs without its role rather than failing every turn; `check` names the
problem.

## Where the role shows

- **Every turn:** the role's instructions and the team's roles follow the channel rules, in
  the system prompt for CLIs that take one (Claude Code, Codex) and in the message otherwise.
- **`/role`** answers with this agent's role and the team's; **`/status`** includes
  `role=<name>`; the online notice says `role: <name>`.

- **Every turn's framing line** ends with a short card that repeats the role in one line, so
  it holds deep into a long session.

**The role guard.** Instructions fade over a long session, so the transport also enforces a
built-in role's hard limits. A `gh` wrapper goes first on the agent's `PATH`, and a git
`pre-push` hook is set through `GIT_CONFIG_*` in the agent's environment, so it holds
whichever `git` runs (Git Bash puts its own first on `PATH`). Both live in
`.agents/state/guard-<alias>/`; the repository's own hooks still run. A refusal comes with a
one-line reason the agent reads back:

| Role | Refused |
|---|---|
| coordinator | nothing |
| developer, qa-tester | `gh pr merge`; a push to `main`/`master` |
| reviewer | `gh pr merge`; any push |
| security-reviewer | `gh pr merge`; any push |
| researcher | `gh pr merge`; `gh pr create`; any push |

The guard's limits key on `agent.role`, the bot's primary role; a project's additional roles
are instructions, not guard state. `architect` is deliberately developer-like — it has to
push the design-doc branch -- so it is refused only `gh pr merge` and pushes to
`main`/`master`. Any role the table does not list gets those same limits.

The guard keeps an agent from drifting out of its role; it is not a security boundary (an
agent can call a program by its full path). Limit what an agent may run with
`adapter.permissions` (for example `strict` for a researcher) and, for GitHub, with what its
own account may do.
