Closes #

## Evidence

<!--
Three lines, one per class of fix. Each names the test that fails without the fix; a line left
blank needs its reason on it ("not applicable — docs only"). A line without a test is not
evidence, and QA will ask for the test rather than accept the claim.
-->

Invariant: <what> enforced at <file:function>; test: <tests/...::...> (fails without it)
Check-then-write re-checked inside <lock/CAS> at <file:function>; interleaving test: <tests/...::...>
Platform-gated test: positive control <...>, first real run on <...>; test: <tests/...::...>

## Red / Verified

Red: <parent sha, test id, command, failing assertion — or why no red step applies>
Verified: <exact commands with .venv and results>

## Scope

- [ ] No secrets; no skipped, disabled or deleted tests
- [ ] Protected paths: the admin's `/approve` for this head is named, when the PR touches them
