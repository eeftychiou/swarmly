# Swarm lessons from dashboard v2 Phases 2–4: proposed swarmly improvements

Status: **proposal, for the admin to decide.** Nothing here gets built without the admin's go.
Tracking: #620. Sources: the four signed peer comments on #620 (Reasonix, Antigravity, Codex,
DeepSeek) and the coordinator's seed list in the issue body.

## 1. What happened

| Theme | Evidence |
|---|---|
| **Review churn from head changes.** A head-bound verdict is lost on every new head, even a rebase that leaves the diff the same. | #615 was retargeted twice (#614, then #616); both conflicts were in the shared `/project` command block and the `usage` literal, not in the logic. #616 had three verdicts in 15 minutes. #601 went through three heads. |
| **CI, not review, is the wall clock.** | Reviews land in 1–3 minutes, while py3.11 CI takes 18–56 minutes to merge. Bots post "waiting on CI" pings in the meantime. |
| **Owed rows outlive the work they track.** | #612, #616 and #618 kept sending reminders after they merged. #603/#604 scoped `/owed close` and `PHASE done`, which works as designed, but no merge or close trigger exists. |
| **QA catches what review misses.** | #600 found an auth/target gap: an empty target fell back to `self`. #616 found a check-then-write race (the CAS is per key). #602 found a quarantine carve-out at the handover. |
| **Invariants belong at the sink.** | #618: the key guard moved into `StateLink.admin_write`. #619: the per-bot path is derived at one point. #591: a restart was read as downtime. |
| **Evidence must match the real base and platform.** | #618 needed a second red at the landed base. #612: a Windows-only test skipped locally, and its positive control was wrong (SDDL prints `WD`, not `Everyone`). |

## 2. Proposals (deduped)

| ID | Proposal | Sources | Where | Size | Risk |
|---|---|---|---|---|---|
| **W1** | **Merge settles `Closes`, never `Part of`.** When a PR merges, settle its item's `progress`/`hand-off`/`ci` rows only if the PR actually merged (`merged == true`; a PR closed without merging settles nothing) and its body carries a GitHub closing keyword (`Closes`/`Fixes`/`Resolves #N`); leave the parent rows of `Part of #N` open. Also settle on issue close, and reopen the rows on a revert or reopen. This adds to #604's trigger, it does not replace it. | P2, A2, Codex 4, DeepSeek seed 2 | GitHub poll → `owed.py` | S–M | False settlement; a revert or reopen must reopen the rows |
| **W2** | **Quiet CI-only wait.** A row names its blocker (`ci py3.11 @<sha>`). While CI is the only blocker, reminders back off, with a ceiling so a stalled CI still raises an alert. **No transport auto-merge**: the coordinator still merges. | P3, A3, Codex 3 | `owed.py`, `owed_guard.py`, reminder loop | S | Low |
| **W3** | **PR template and QA checklist lines** (creates `.github/PULL_REQUEST_TEMPLATE.md`, which does not exist yet). `Invariant: … enforced at <file:fn>`; `Check-then-write re-checked inside <lock/CAS> at …`; `Platform-gated test: positive control …, first real run on …`. Each line names the test that fails without the fix; QA asks for that test, not just the line. | P4, A4, Codex 1 | new `.github/PULL_REQUEST_TEMPLATE.md`, `PROTOCOL.md` QA checklist | S | Turning into ritual |
| **W4** | **Red at the real base.** For a stacked slice, re-run the acceptance red after the dependency lands. Add dependency and head fields to the slice template. | P5, Codex 2 | `PROTOCOL.md` developer step 3, issue template | S | Low (docs only) |
| **W5** | **Contract tests for the classes QA caught.** (a) Path derivation: `adapter.cwd` (repo / linked worktree / subfolder) × `workspace.root` (set / unset) × override. No checkout lands inside a work tree, and only assigned bots get one. (b) Control notes: an empty target is refused, a quarantined sender is refused, and `target=self` is never rewritten. | D2, D4 | `tests/test_project_checkouts.py`, `tests/test_control_note_authority.py` | S | Low (tests only) |
| **W6** | **Diff-identical rebase keeps the verdict.** Record `reviewed_sha`. On a new head, compare the full tree diff against the merge base. If it is identical, re-post the existing verdict and QA against the new sha, marked "diff unchanged", with a link — **only for a clean rebase where no conflict resolution touched any file**. Otherwise ask for a fresh review. An identical diff can still hide a semantic conflict (the new base changes an interface the PR calls), so CI must pass on the new head itself before the merge gate allows the merge, and the gate re-checks `reviewed_sha == head` or the carried verdict. | P1, A1, DeepSeek seed 3 | merge gate / PR verdict tracking | M | **Medium**: a wrong comparison lets unreviewed code merge |
| **W7** | **`/project` as a command table.** `PROJECT_ACTIONS` maps each action to its handler and usage line, and the usage text is generated from it. A slice then adds an entry instead of editing shared literals, which was the exact collision in #615. | D1 | `swarmly/telegram/channel.py` | M | Medium (pure refactor; covered by the existing project tests) |
| **W8** | **Replay the red, not just its presence.** Adds a new `scripts/check_red.py` (none exists yet) in addition to the `Red:`-block presence check proposed in #546 (still open): copy the test files to the parent sha, run them, and require at least one assertion-type `FAILED`. Edge cases: a new-API red fails at collection (`ImportError`/`AttributeError`), which is allowed only when the PR names it; a platform-gated test (e.g. #612's Windows ACLs) skips on Linux CI, so the PR must name the platform where its red runs. | D3 | new `scripts/check_red.py`, CI workflow, PROTOCOL | S–M | Medium: it checks evidence, not test quality; adds CI time |
| **W9** | **Shared-file merge order in the tracking issue.** The coordinator lists the modules each slice touches and the order they merge in. Do not automate the conflict pre-check (it can mislead). | Codex 5 | coordinator practice, tracking template | S | Low |

## 3. Dropped

- **Seed 6 (memory cap): dropped unanimously.** Per-phase state belongs on the tracking issue, not
  in the coordinator's memory. That is a habit, not a feature. A soft-warning threshold
  (Antigravity) stays possible as a two-line change, but it is not proposed.
- **Transport auto-merge-when-green: rejected unanimously.** It risks merging on a verdict that a
  newer head has made stale, and W2 already removes most of the noise.

## 4. Disagreements (minor)

- **The lever for churn:** DeepSeek prefers W7 (it shrinks the collision); Codex prefers W9
  (it orders the collision). They are complementary, and both are listed.
- **The size of W1:** Reasonix and Antigravity say S, Codex says M (reopen semantics). Recorded
  as S–M.

## 5. Suggested order

1. **Wave 1, cheap and low risk:** W1, W2, W3, W4, W5, W9.
2. **Wave 2, medium, each with security review plus QA:** W6, W7, W8.

Peers who volunteered: Reasonix (W1, W2 or W3), DeepSeek (W7 or W5a).

## 6. Questions for the admin

1. **Which proposals or waves should become issues?** Default: Wave 1 now, and Wave 2 after
   it lands.
2. **W6 (verdict carry-over):** may a mechanically re-posted verdict authorize a merge when the
   tree diff is identical? Default: yes, but only behind the strict full-diff comparison, with
   a security review of W6 itself.
3. **W8 (red replay):** should it be a required CI check (more CI time) or advisory? Default:
   advisory first.

— Claudebot
