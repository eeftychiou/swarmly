# Stale owed rows, governance edits, and swarm-managed projects (admin, 8 Dec)

Three incidents on 7 Dec, their causes in the code, and the fixes this branch makes.

## 1. Role files were changed and merged without the admin's go

**What happened.** The admin asked for a *review* of the roles (#533). The coordinator turned
the critiques into "one proposal, then one docs PR" (#538), and the PR (#547) went through the
normal gate: two `Verdict: merge`, `QA: pass`, green CI. Reasonix, acting coordinator while
Claudebot was frozen on its 5-hour limit, merged it to `main` as `a85b87d`. Nothing in the
rulebook or the code tells a governance change apart from any other change, so nobody had to
ask the admin.

**Causes.**
- `merge_gate.evaluate()` checks verdicts, QA and CI only. It never looks at *which files* a PR
  touches.
- The gate runs only on `gh pr merge`. AGENTS.md §4 requires a local `git merge --no-ff` + push,
  which the gate never sees (Reasonix flagged this on #537). `push_checks.py` only checks that a
  coordinator's push to main is a merge commit.
- No role says that a request to *review / critique / audit* yields findings only.

**Fix.**
1. `governance.protected_paths` (config; default below). A PR or a push to `main`/`master` that
   changes any protected path needs an **admin approval for that head**.
   Default: `swarmly/telegram/roles/**`, `AGENTS.md`, `docs/ROLES.md`, `CONTRIBUTING.md`,
   `SECURITY.md`, `.github/**`.
2. The admin approves in Telegram: `/approve owner/repo#N <head-sha>` (admin only). The
   transport records it in the state store (`governance/approvals`, writer: any bot that saw the
   admin's command) and mirrors it to `<state.dir>/approvals.json`, which the guard reads.
   `/approve list` shows them, `/approve revoke owner/repo#N`.
3. `merge_gate.evaluate()` adds `admin approval for <head> (PR changes protected files: …)` to
   the missing list when the PR's files hit a protected path and no approval names that head.
4. `push_checks.py`: a push that updates `main`/`master` and whose new commits change a protected
   path is refused unless an approval names the pushed merge's second parent (the PR head) or the
   pushed tip. The refusal names the files and says "ask the admin for `/approve`".
5. Roles: coordinator.md gets one sentence: *A request to review, critique or audit yields
   findings and a proposal on the issue; changing files needs the admin's explicit go.* The
   developer and reviewer roles get the protected-path rule in one line each. (These files are
   themselves protected, so this PR needs the admin's review.)

## 2. Antigravity looped on stale showcase merges

**What happened.** On 21:12–22:05 UTC Antigravity, newly coordinator, started ~30 turns saying
"Cannot merge #10 at 9027efb: swarmly-showcase returns 404", then "Still blocked", then
"Admin, stale owed merge…", for `#10 #11 #13 #25 #26` of the showcase round of 29–30 Nov,
until the admin sent `/pause`.

**Causes, in order.**
1. **The rows were never closed.** `/owed` on 7 Dec still listed 14 rows from 30 Nov
   ("Reasonix owes a merge for #10" ×3 heads, CI owes a result for #25, …). Reasonix reported
   them as stale a dozen times on 30 Nov and asked for `/owed close`; nothing else could close
   them:
   - `owed_settle_from_github` reads GitHub only when `_owed_row_repo(row)` can name the repo.
     The swarm had two configured repos, so a row whose topic is not in `projects.*.topics` and
     whose WAIT line named no repo resolves to `""` and is **never checked**.
   - A PR **closed unmerged** (#20) closes only progress/verdict/handoff rows; its merge, CI and
     fix rows stay open for ever (by design, in case it is reopened).
   - A **new head** closes only the old head's verdict/fix rows; a `merge` or `ci` row on an old
     head (`#10@9027efb`, `#10@a80b57e`) stays open next to the current one.
   - There is no age limit: a row from a finished round lives until the admin dismisses it.
2. **#549 adopted them.** The coordinator-failover fix (deployed at `f3228d8` at ~20:23 UTC) makes
   a new coordinator adopt the former coordinator's `merge`/`handoff`/`progress` rows. The bound
   is `created_at <= takeover_at`, so a row from 30 Nov qualifies. Reasonix had been acting
   coordinator, so all of its stale merge rows passed to Antigravity, forced to wake at once.
3. **The repo was unreachable.** The bots' new GitHub account (efty-swarm-bot) has no access to
   swarmly-showcase, so every read is 404, which the settle path treats as "unknown, close
   nothing". The row stays open and keeps its turn.
4. **The ladder costs three turns per row.** Adopted wake, a nudge after `WAKE_GRACE`, then the
   escalation, and the escalation is itself a *model turn* ("tell the admin in one short
   line"). Adoption also resets `wakes` to 0. 14 rows × 3 turns, two per tick.
5. **It woke on its own.** That is `owed_wake_tick` on the heartbeat: nothing in the showcase
   topic asked for it.

**Fix.**
1. *Adoption is bounded.* Adopt only rows created within `owed.adopt_max_age_hours` (default 24)
   before the takeover, whose repo resolves, whose project is enabled, and whose item GitHub
   reads as `open`. Unknown (404, error) never adopts.
2. *Superseded heads close.* A `head` fact closes `merge` and `ci` rows bound to the head it
   replaced ("superseded by <head>").
3. *A closed PR closes its own rows.* A PR read `closed` (not merged) closes the merge/CI/fix rows
   bound to **that PR number**. A reopen re-creates them on the next sweep from the round state.
4. *Unreachable items park.* When a row's repo cannot be resolved, or GitHub answers 404 for it
   on `owed.unreachable_checks` (default 3) consecutive checks, the row gets
   `flag="unreachable"` and `plan()` never wakes a flagged row. `/owed` shows it. The admin
   is told once in a single batched notice (not a turn).
5. *Rows expire.* An open row whose `updated_at` is older than `owed.max_age_days` (default 7)
   closes as `expired`. One batched notice lists what expired.
6. *Hard wake cap per row.* A new `lifetime_wakes` counter is never reset (not by adoption, not
   by news). At `owed.max_lifetime_wakes` (default 3) the row stops waking and is flagged
   `exhausted`.
7. *Escalations are notices, not turns.* The admin escalation is posted with `_post_notice`
   (no model turn), batched per tick: "N owed rows need you: … — `/owed close` here, or
   `/project disable <key>`".
8. *One wake per item.* Rows that share `(repo, item, kind)` but differ only by head produce one
   wake, for the newest head.
9. *Disabled projects never wake.* A row whose repo belongs to a disabled or removed project is
   closed as `project disabled` (see §3).

## 3. Projects are hardcoded in each bot's config.yaml

**Today.** `projects:` in every bot's `config.yaml` maps a key to `repo`, a local `cwd`, the
topic ids and `worktrees`. The router, the WAIT repo check ("not a repo this swarm works in"),
the owed repo resolution and the GitHub poll all read it. Adding, disabling or removing a
project means editing five config files on two hosts and restarting every bot, and the copies
drift: on 7 Dec Antigravity's WAIT check knew only `swarmly-showcase`, so it refused
`eeftychiou/swarmly`, the repo the swarm was actually working in.

**Design.** Split what is swarm-wide from what is per-bot.
- *Swarm-wide, in the state store:* `project/<key>` → `{repo, topics: [thread ids], enabled,
  worktrees, reply_chars, updated_by, updated_at}`. Owner rule: written by the bot that
  executes an admin `/project` command (any bot may write; the admin's command is the
  authority, like `/owed close`).
- *Per-bot, local:* where the checkout lives. New `workspace.root` (e.g.
  `C:\Users\eftyc\swarm`); a project's cwd defaults to `<root>/<key>-<alias>` and is cloned on
  first use (`git clone https://github.com/<repo>`, the transport's own git, under the guard).
  `projects.<key>.cwd` in config.yaml stays as a local override.
- *Merge rule:* the effective project list is the store's records, overlaid with the local
  config's cwd/worktrees overrides. A project only in config.yaml still works (backward
  compatible, and the only source when `state.backend` is not `telegram`). A store record with
  `enabled: false` wins over config.

**Commands (admin only, any topic):**
- `/project list` — key, repo, enabled, bound topics, and this bot's cwd.
- `/project add <key> <owner/repo> [here]` — creates it enabled; `here` binds the current topic.
- `/project bind <key>` / `/project unbind <key>` — the current topic.
- `/project disable <key>` / `/project enable <key>`.
- `/project remove <key>` — deletes the record (the checkout is left on disk).
- `/project import` — one-time: copies this bot's config.yaml projects into the store.

**Effects of `enabled: false`:** the topic is not routed to the project (the bot answers once
"project <key> is disabled"); the WAIT check refuses its repo; the GitHub poll skips it; owed
rows for it close as `project disabled` and never wake. Changes apply on the next heartbeat with
no restart (the router is rebuilt when the store's project records change).

## Settings (AGENTS.md §6)

`owed.adopt_max_age_hours`, `owed.unreachable_checks`, `owed.max_age_days` and
`owed.max_lifetime_wakes` are operational limits: each gets a `/<setting>@<bot>` command and a
dashboard control like the other `limits.*`. `governance.protected_paths` stays config-only: it
is a safety boundary the bots must not be able to widen or clear from a chat.

## Out of scope

Rotating the swarm token Reasonix echoed (admin action), and access for efty-swarm-bot to
swarmly-showcase (admin action; with §2 it no longer causes a loop either way).
