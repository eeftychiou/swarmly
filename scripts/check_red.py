#!/usr/bin/env python3
"""Replay a pull request's ``Red:`` block at the parent commit (W8, #633).

A quoted failing test proves a claim; it does not prove the test still fails on the code the
claim was made against. This script copies the PR's test files onto a detached worktree at the
parent sha (``--parent`` or the one its ``Red:`` block names), runs those test ids there, and
requires a real failure:

* an ``AssertionError`` from a test body always counts;
* another exception from a test body counts only when the PR says ``new API`` (a test for a
  helper that does not exist yet fails with ``TypeError``/``AttributeError``, not an assertion);
* a pytest ``ERROR`` (collection: ``ImportError``, ``AttributeError`` on import) counts only
  with that same label;
* a skip counts as skipped, never as proof, and names the platform the PR records.

The test files are copied from the PR head, the package code is the parent's (``PYTHONPATH``
puts the worktree first), so a green head cannot make the parent pass.

Usage::

    python scripts/check_red.py --pr 633
    python scripts/check_red.py --body-file /tmp/body.md --head <head-sha> [--root .]
    python scripts/check_red.py --pr 633 --advisory     # always exits 0 (CI advisory job)

Exits 0 when the red replayed, 1 when it did not, 2 when it was skipped; ``--advisory`` always
exits 0 after printing the decision.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

RED_HEADING = re.compile(r"(?im)^\s*(?:#+\s*)?Red\b\s*:?\s*$")
RED_LINE = re.compile(r"(?im)^\s*Red\s*:\s*")
SECTION_END = re.compile(r"(?im)^\s*(?:#+\s*)?(?:Verified|Scope|Notes)\b")
PARENT_EXPLICIT = re.compile(r"(?i)\bparent\b[^0-9a-f]{0,24}([0-9a-f]{7,40})")
PARENT_AT = re.compile(r"(?i)\bat\s+`?([0-9a-f]{7,40})`?")
HEX = re.compile(r"\b([0-9a-f]{7,40})\b", re.I)
TEST_ID = re.compile(r"tests/[\w./-]+\.py(?:::[A-Za-z0-9_\[\].-]+)*")
PLATFORM = re.compile(r"(?im)^\s*(?:platform(?:-gated)?(?:\s+test)?)\s*:\s*(.+)$")
NEW_API = re.compile(r"(?i)\bnew[- ]?api\b")
FAILED = re.compile(r"(?m)^FAILED\s+(\S+)(?:\s+-\s+(.*))?$")
ERROR = re.compile(r"(?m)^ERROR\s+(\S+)(?:\s+-\s+(.*))?$")
SKIPPED = re.compile(r"(?m)^SKIPPED\s+(?:\[\d+\]\s+)?(\S+)")


class CheckRedError(Exception):
    """The claim or the worktree cannot be read; the reason is the message."""


@dataclass
class Claim:
    parent: str = ""
    tests: List[str] = field(default_factory=list)
    files: List[str] = field(default_factory=list)
    platform: str = ""
    new_api: bool = False
    problem: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.parent and self.tests and not self.problem)


@dataclass(frozen=True)
class Decision:
    ok: bool
    kind: str                  # assertion | exception | collection | skipped | failed
    reason: str


@dataclass(frozen=True)
class Replay:
    code: int
    output: str


def red_section(body: str) -> str:
    """The text between the ``Red:`` heading/line and ``Verified:``/the next section."""
    match = RED_HEADING.search(body or "") or RED_LINE.search(body or "")
    if not match:
        return ""
    rest = (body or "")[match.end():]
    end = SECTION_END.search(rest)
    return rest[:end.start()] if end else rest


def parse_claim(body: str) -> Claim:
    """The parent, test ids, platform and new-API label a PR body claims for its red."""
    text = red_section(body)
    if not text.strip():
        return Claim(problem="no Red: block (write one, or say why none applies)")
    parent = ""
    for pattern in (PARENT_EXPLICIT, PARENT_AT):
        found = pattern.search(text)
        if found:
            parent = found.group(1).lower()
            break
    if not parent:
        found = HEX.search(text)
        parent = found.group(1).lower() if found else ""
    tests: List[str] = []
    for found in TEST_ID.findall(text):
        found = found.rstrip(".,;:)")
        if found not in tests:
            tests.append(found)
    files: List[str] = []
    for test in tests:
        path = test.split("::", 1)[0]
        if path not in files:
            files.append(path)
    platform = ""
    found = PLATFORM.search(body or "")
    if found:
        value = found.group(1).strip()
        if value and not re.match(r"(?i)^(?:n/?a|not applicable|none)\b", value):
            platform = value
    problem = ""
    if not parent:
        problem = "the Red: block names no parent sha"
    elif not tests:
        problem = "the Red: block names no tests/... test id"
    return Claim(parent=parent, tests=tests, files=files, platform=platform,
                 new_api=bool(NEW_API.search(body or "")), problem=problem)


def classify(output: str, code: int, claim: Claim) -> Decision:
    """Whether *output* is a real replay of *claim*: assertion, labelled exception, or refusal."""
    output = output or ""
    failed = [(name, why or "") for name, why in FAILED.findall(output)]
    errors = [(name, why or "") for name, why in ERROR.findall(output)]
    skipped = SKIPPED.findall(output)
    assertions = [name for name, why in failed
                  if "assertionerror" in why.lower() or re.search(r"\bassert\b", why, re.I)]
    if failed and not assertions and not any(why for _, why in failed):
        # pytest's short summary can omit the reason; the --tb=line row still says it.
        if re.search(r"(?m)^\S+\.py:\d+: (?:assert\b|AssertionError)", output):
            assertions = [failed[0][0]]
    if assertions:
        return Decision(True, "assertion", f"assertion failure in {assertions[0]}")
    if failed:
        first, why = failed[0]
        if claim.new_api:
            return Decision(True, "exception",
                            f"exception (new API labelled) in {first}: {why[:80]}")
        return Decision(False, "failed",
                        f"{first} failed with {why[:80] or 'a non-assertion error'} and the PR "
                        f"does not name the new API")
    if errors:
        first, why = errors[0]
        if claim.new_api:
            return Decision(True, "collection",
                            f"collection error (new API labelled): {first}: {why[:80]}")
        return Decision(False, "collection",
                        f"collection error without a new-API label: {first}: {why[:80]}")
    if skipped:
        if claim.platform:
            return Decision(False, "skipped",
                            f"skipped here ({skipped[0]}); first real run on {claim.platform}")
        return Decision(False, "skipped",
                        f"skipped here ({skipped[0]}) and the PR names no platform")
    if code == 5:
        return Decision(False, "failed", "pytest collected no tests (exit 5)")
    if code == 0:
        return Decision(False, "failed", "the red did not replay: the tests passed at the parent")
    return Decision(False, "failed", f"pytest exited {code} without a FAILED/ERROR line")


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True,
                          timeout=120)


def _head_file(root: Path, head: str, name: str) -> str:
    done = _git(root, "show", f"{head}:{name}")
    if done.returncode != 0:
        raise CheckRedError(f"{name} is not in head {head}: {done.stderr.strip()}")
    return done.stdout


def replay(claim: Claim, *, head: str, root: Path, timeout: int = 600) -> Replay:
    """Copy the claim's test files onto the parent and run them there; return pytest's result."""
    if not claim.parent:
        raise CheckRedError("no parent sha to replay against")
    top = _git(root, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise CheckRedError(f"{root} is not a git checkout")
    repo = Path(top.stdout.strip())
    if _git(repo, "cat-file", "-e", f"{claim.parent}^{{commit}}").returncode != 0:
        raise CheckRedError(f"parent {claim.parent} is not in this checkout (fetch the history)")
    worktree = Path(tempfile.mkdtemp(prefix="check-red-"))
    added = False
    try:
        done = _git(repo, "worktree", "add", "--detach", str(worktree), claim.parent)
        if done.returncode != 0:
            raise CheckRedError(f"cannot check out parent {claim.parent}: {done.stderr.strip()}")
        added = True
        for name in claim.files:
            target = (worktree / name).resolve()
            if not str(target).startswith(str(worktree.resolve()) + os.sep):
                raise CheckRedError(f"refusing a test path outside the worktree: {name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(_head_file(repo, head, name), encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(worktree) + os.pathsep + env.get("PYTHONPATH", "")
        try:
            run = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "--tb=line", *claim.tests],
                cwd=str(worktree), capture_output=True, text=True, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            raise CheckRedError(f"pytest timed out after {timeout}s at {claim.parent}") from None
        return Replay(run.returncode, (run.stdout or "") + (run.stderr or ""))
    finally:
        if added:
            _git(repo, "worktree", "remove", "--force", str(worktree))
        shutil.rmtree(worktree, ignore_errors=True)


def _claim_from_pr(number: str) -> Tuple[str, str]:
    try:
        done = subprocess.run(
            ["gh", "pr", "view", str(number), "--json", "body,headRefOid"],
            capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CheckRedError(f"cannot read PR #{number}: {exc}") from exc
    if done.returncode != 0:
        raise CheckRedError(f"cannot read PR #{number}: {done.stderr.strip()}")
    try:
        data = json.loads(done.stdout)
    except ValueError as exc:
        raise CheckRedError(f"PR #{number} returned no JSON") from exc
    return str(data.get("body") or ""), str(data.get("headRefOid") or "").strip()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Replay a PR's Red: block at its parent sha.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--pr", help="PR number: read its body and head with gh")
    source.add_argument("--body-file", help="a saved PR body (CI uses this, no gh needed)")
    parser.add_argument("--head", help="head sha the test files come from (with --body-file)")
    parser.add_argument("--root", default=".", help="the git checkout to work in")
    parser.add_argument("--advisory", action="store_true",
                        help="print the decision and exit 0 regardless (the CI advisory job)")
    parser.add_argument("--json", action="store_true", help="print one JSON object")
    args = parser.parse_args(argv)
    root = Path(args.root)
    try:
        if args.pr:
            body, head = _claim_from_pr(args.pr)
        else:
            body = Path(args.body_file).read_text(encoding="utf-8")
            head = (args.head or "").strip()
            if not head:
                raise CheckRedError("--body-file needs --head <sha>")
        claim = parse_claim(body)
        if not claim.ok:
            raise CheckRedError(claim.problem)
        result = replay(claim, head=head, root=root)
        decision = classify(result.output, result.code, claim)
    except CheckRedError as exc:
        print(f"RED NOT REPLAYED: {exc}")
        return 0 if args.advisory else 1
    label = "RED REPLAYED" if decision.ok else (
        "RED SKIPPED" if decision.kind == "skipped" else "RED NOT REPLAYED")
    if args.json:
        print(json.dumps({"decision": decision.ok, "kind": decision.kind,
                          "reason": decision.reason, "parent": claim.parent,
                          "tests": claim.tests, "exit": result.code}))
    else:
        print(f"{label}: {decision.reason}")
        if not decision.ok:
            tail = "\n".join(result.output.strip().splitlines()[-12:])
            print(f"--- pytest output (parent {claim.parent}) ---\n{tail}")
    if args.advisory:
        return 0
    if decision.ok:
        return 0
    return 2 if decision.kind == "skipped" else 1


if __name__ == "__main__":
    sys.exit(main())
