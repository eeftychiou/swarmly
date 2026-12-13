"""Checks the pre-push hook runs on every push (admin, 24 Oct: the rulebook in transport space).

Three rules from the role prompts that a push can prove or disprove:

* **Never commit secrets.** The pushed commits' added lines are scanned for token shapes
  (Telegram bot tokens, GitHub tokens, API keys, private keys).
* **Never force-push or reset another agent's branch.** A push that would drop commits from a
  branch (not a fast-forward) is refused when that branch's tip was written by someone else.
* **The coordinator does not write product code.** A coordinator push carries merges only: to
  ``main``/``master``, and the pushed tip must be a merge commit.

Stdlib only: ``guard.py`` runs it with ``python -I -S``. Each refusal names the rule, and the
kind is what the drift ledger records.
"""

from __future__ import annotations

import re
import subprocess
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    from . import governance as gov
except ImportError:
    import governance as gov

ZERO = "0" * 40
PROTECTED = ("main", "master")

#: (label, pattern) for secrets that must never be pushed.
SECRETS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("a Telegram bot token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")),
    ("a GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b"
                                  r"|\bgithub_pat_[A-Za-z0-9_]{40,}\b")),
    ("an API key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{24,}\b")),
    ("an AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("a private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)

Git = Callable[..., str]


def default_git(real_git: str) -> Git:
    def run(*args: str) -> str:
        try:
            done = subprocess.run([real_git, *args], capture_output=True, text=True,
                                  timeout=60)
        except (OSError, subprocess.SubprocessError):
            return ""
        return done.stdout if done.returncode == 0 else ""
    return run


def secrets_in(added: str) -> List[str]:
    """The kinds of secret found in these added lines (a diff's ``+`` lines)."""
    found = []
    for label, pattern in SECRETS:
        if pattern.search(added):
            found.append(label)
    return found


def _added_lines(git: Git, local: str, remote: str) -> str:
    base = remote if remote != ZERO else (git("merge-base", local, "origin/main").strip()
                                          or git("merge-base", local, "origin/master").strip())
    span = f"{base}..{local}" if base else local
    diff = git("log", "-p", "--format=", "--no-color", span)
    return "\n".join(line[1:] for line in diff.splitlines()
                     if line.startswith("+") and not line.startswith("+++"))


def _base_ref(git: Git, local: str, remote: str) -> str:
    return remote if remote != ZERO else (
        git("merge-base", local, "origin/main").strip()
        or git("merge-base", local, "origin/master").strip()
    )


def _changed_files(git: Git, local: str, remote: str) -> List[str]:
    """Files touched by the new commits in ``remote..local`` (or merge-base when creating)."""
    base = _base_ref(git, local, remote)
    if not base:
        return []
    span = f"{base}..{local}"
    files = set()
    for cmd in (
        ("diff", "--no-renames", "--name-only", base, local),
        ("log", "--no-renames", "--name-only", "--format=", span),
    ):
        for line in git(*cmd).splitlines():
            path = line.strip()
            if path:
                files.add(path)
    return sorted(files)


def _unapproved_protected(
    git: Git,
    commit: str,
    base: str,
    hit: List[str],
    approvals: Any,
    protected_paths: Optional[Sequence[str]],
    seen: Optional[set] = None,
) -> Optional[Tuple[List[str], str]]:
    """Return ``(hit_files, head_hint)`` if *commit* carries unapproved protected-path changes."""
    if gov.has_approval(approvals, commit):
        return None
    seen = set() if seen is None else seen
    if commit in seen:
        return (hit, commit)
    seen.add(commit)
    parents = git("rev-list", "--parents", "-n", "1", commit).split()
    if len(parents) < 3:
        return (hit, commit)
    first_parent, merged_heads = parents[1], parents[2:]
    for head in merged_heads:
        if gov.has_approval(approvals, head):
            continue
        # Only a merged head that itself changes protected files needs an approval: merging an
        # ordinary PR on top of an earlier, approved governance merge must not be refused.
        fork = git("merge-base", first_parent, head).strip()
        own = gov.matching_protected_paths(
            _changed_files(git, head, fork) if fork else hit, protected_paths)
        if own:
            return (own, head)
    merge_edits = gov.matching_protected_paths(
        [
            line.strip()
            for line in git(
                "diff-tree", "--no-commit-id", "--no-renames", "--cc", "--name-only", "-r", commit
            ).splitlines()
            if line.strip()
        ],
        protected_paths,
    )
    if merge_edits:
        return (merge_edits, commit)
    if base and first_parent.lower() != base.lower():
        earlier_hit = gov.matching_protected_paths(
            _changed_files(git, first_parent, base), protected_paths
        )
        if earlier_hit:
            return _unapproved_protected(
                git, first_parent, base, earlier_hit, approvals, protected_paths, seen
            )
    return None


def check(
    lines: Sequence[str],
    role: str,
    me: str,
    git: Git,
    *,
    approvals: Any = None,
    protected_paths: Optional[Sequence[str]] = None,
    data: Optional[Dict[str, Any]] = None,
) -> Optional[Tuple[str, str]]:
    """``(drift kind, why)`` for the first rule these pre-push lines break, or None.

    ``lines`` are git's ``<local ref> <local sha> <remote ref> <remote sha>``; ``me`` is the
    pusher's git author name; ``git`` runs a git command and returns its stdout."""
    role = (role or "").strip().lower()
    for line in lines:
        parts = line.split()
        if len(parts) < 4:
            continue
        _local_ref, local, remote_ref, remote = parts[:4]
        if local == ZERO or local == remote:
            continue                                         # a delete or a no-op push
        branch = remote_ref.removeprefix("refs/heads/")
        found = secrets_in(_added_lines(git, local, remote))
        if found:
            return ("secret_in_push", f"the push to {branch} contains {', '.join(found)}; "
                    "remove it from the commits (and rotate it) before pushing")
        if remote != ZERO and not _is_ancestor(git, remote, local):
            author = git("log", "-1", "--format=%an", remote).strip()
            if author and me and author.lower() != me.lower():
                return ("foreign_force_push", f"{branch} was last written by {author}; a push "
                        "that drops their commits is not yours to make")
        if role == "coordinator":
            if branch.startswith("agents-"):
                continue                                     # the bus branch is state, not code
            if branch not in PROTECTED:
                return ("coordinator_code_push", f"the coordinator does not push branches "
                        f"({branch}); a developer writes the change")
            parents = git("rev-list", "--parents", "-n", "1", local).split()
            # Creating main on an empty remote has nothing to merge into: that first push is
            # how a new swarm's repository starts (#249 review).
            if remote != ZERO and len(parents) < 3:
                return ("coordinator_code_push", f"the coordinator pushes merges only; the tip "
                        f"of this push to {branch} is not a merge commit")
        if branch in PROTECTED:
            base = _base_ref(git, local, remote)
            hit = gov.matching_protected_paths(
                _changed_files(git, local, remote), protected_paths
            )
            if hit:
                bad = _unapproved_protected(
                    git, local, base, hit, approvals, protected_paths
                )
                if bad is not None:
                    bad_files, head_hint = bad
                    shown = ", ".join(bad_files[:5]) + (
                        f" (+{len(bad_files) - 5} more)" if len(bad_files) > 5 else ""
                    )
                    if isinstance(data, dict):
                        # #674: the transport turns this into an approval card. The head is
                        # the exact commit whose protected changes the guard refused -- a
                        # merged PR's head, not the push tip -- so the approval binds what
                        # the review saw and what `/approve` would name.
                        data.update({"branch": branch, "head": head_hint,
                                     "files": list(bad_files)})
                    return (
                        "protected_path_unapproved",
                        f"the push to {branch} changes protected file(s) ({shown}) without "
                        f"an admin approval for {head_hint[:7]}; an approval card is waiting "
                        f"above (or ask the admin for `/approve`)",
                    )
    return None


def _is_ancestor(git: Git, older: str, newer: str) -> bool:
    """``git merge-base --is-ancestor`` prints nothing either way: compare merge-base."""
    base = git("merge-base", older, newer).strip()
    return bool(base) and base == older
