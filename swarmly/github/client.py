"""Typed wrapper around the GitHub CLI (gh) for durable coordination."""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("swarmly.github.client")

#: How near GitHub's ``closed_at`` a comment must be to count as the closing comment (#910).
CLOSING_COMMENT_WINDOW_SECONDS = 300.0


def _parse_iso(stamp: str) -> Optional[datetime.datetime]:
    """Parse a GitHub ISO-8601 UTC stamp, or ``None`` when it is absent/unreadable."""
    text = str(stamp or "").strip()
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _not_a_pull_request_error(err: str) -> bool:
    """gh's GraphQL answer when a number names an issue (or no PR exists): expected, not a
    failure to warn about (#721). Auth, network and rate-limit errors do not match."""
    text = str(err or "").lower()
    return ("could not resolve to a pullrequest" in text
            or "not a pull request" in text
            or "no pull requests found" in text)


class GitHubError(Exception):
    """A gh call that could not answer (missing CLI, not logged in, rate limit, bad JSON).
    Raised where an empty answer would read as "nothing to do"."""


@dataclass
class IssueComment:
    author: str
    body: str
    created_at: str


@dataclass
class IssueClose:
    """How an issue was closed (#910): who, why, when, and the closing comment."""
    actor: str = ""
    state_reason: str = ""
    closed_at: str = ""
    comment: str = ""


@dataclass
class RepoComment:
    """One issue/PR conversation comment read from the repo-wide comments endpoint (#875).

    ``id`` is GitHub's stable comment id, the event identity used to de-duplicate across
    polls; ``number`` is the issue or pull request the comment belongs to.
    """

    id: str
    repo: str
    number: int
    author: str
    body: str
    created_at: str
    updated_at: str
    url: str = ""


@dataclass
class Issue:
    number: int
    title: str
    body: str
    author: str
    state: str
    labels: List[str] = field(default_factory=list)
    assignees: List[str] = field(default_factory=list)
    comments: List[IssueComment] = field(default_factory=list)
    created_at: str = ""


@dataclass
class PR:
    number: int
    title: str
    body: str
    author: str
    state: str
    labels: List[str] = field(default_factory=list)
    reviewers: List[str] = field(default_factory=list)
    head_ref: str = ""
    mergeable: str = "UNKNOWN"
    #: The conversation, oldest first (#87): who *acted* on a pull request is its last
    #: commenter, not its author -- the author opened it once, and every later notification
    #: about it is somebody else speaking.
    comments: List["IssueComment"] = field(default_factory=list)
    #: The head commit, changed paths and URL an approval card binds/show (#774).
    head: str = ""
    files: Tuple[str, ...] = ()
    url: str = ""
    #: Formal review bodies (#853): a verdict can be posted as a review as well as a comment.
    reviews: List["IssueComment"] = field(default_factory=list)


@dataclass
class Notification:
    id: str
    reason: str
    repo: str
    subject_title: str
    subject_type: str
    subject_url: str
    number: Optional[int]
    updated_at: str
    unread: bool = True


@dataclass
class PRChecks:
    """The check runs of one pull request's current head commit (issue #24).

    ``state`` is ``pending`` while any check is still running, and ``success`` or ``failure``
    once all of them are done — the terminal states an agent waiting on CI is woken for.
    """

    number: int
    head_sha: str
    state: str                              # "pending" | "success" | "failure"
    url: str = ""
    title: str = ""
    total: int = 0
    passed: int = 0
    failed: List[str] = field(default_factory=list)
    pending: List[str] = field(default_factory=list)
    #: The pull request's own state: ``OPEN``, ``MERGED`` or ``CLOSED``, empty when gh did not
    #: say. A merged or closed PR is not waiting on anything, so its checks are not a wake.
    pr_state: str = ""

    @property
    def is_open(self) -> bool:
        """Whether the PR still waits on these checks. Unknown counts as open: waking on a
        guess is worse than one wake that the next poll corrects."""
        return self.pr_state.upper() in ("", "OPEN")

    @property
    def terminal(self) -> bool:
        return self.state != "pending"

    def summary(self) -> str:
        """One line for the wake turn: what finished, and what it said."""
        if self.total == 0:
            return "no check runs reported"
        if self.state == "success":
            return f"all {self.total} check(s) passed"
        if self.state == "failure":
            names = ", ".join(self.failed) if self.failed else "unrecorded checks"
            return f"{self.passed} of {self.total} check(s) passed; failing: {names}"
        running = ", ".join(self.pending) if self.pending else "checks"
        return f"{len(self.pending)} of {self.total} check(s) still running ({running})"


#: Conclusions that mean a check did not pass. ``NEUTRAL`` and ``SKIPPED`` do not.
FAILED_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED",
                                "STARTUP_FAILURE", "STALE"})
#: Check statuses/states that mean "not finished yet".
PENDING_STATES = frozenset({"QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED", "PENDING",
                            "EXPECTED"})


def checks_from_rollup(number: int, head_sha: str, url: str, title: str, rollup: Any,
                       pr_state: str = "") -> PRChecks:
    """Fold ``gh pr view --json statusCheckRollup`` into one :class:`PRChecks`.

    The rollup mixes ``CheckRun`` entries (``status``/``conclusion``) with ``StatusContext``
    entries (``state``); both are read here so a PR watched through either API answers the
    same. An entry the parser cannot read counts as pending: waking on a guess is worse than
    waiting for the next poll, and the watch's own lifetime bounds the wait. An empty rollup
    is pending too — a PR pushed a moment ago has no checks until GitHub materialises them,
    and a wake saying "no checks" would arrive before the run it is waiting for exists.
    ``pr_state`` is the pull request's own state (``OPEN``/``MERGED``/``CLOSED``): a merged
    PR's checks are not something to wake anyone for.
    """
    checks = PRChecks(number=number, head_sha=head_sha, state="pending", url=url, title=title,
                      pr_state=pr_state)
    for entry in rollup if isinstance(rollup, list) else []:
        if not isinstance(entry, dict):
            checks.pending.append("?")
            continue
        name = str(entry.get("name") or entry.get("context") or entry.get("__typename") or "?")
        conclusion = str(entry.get("conclusion") or "").upper()
        status = str(entry.get("status") or "").upper()
        state = str(entry.get("state") or "").upper()
        checks.total += 1
        if conclusion in FAILED_CONCLUSIONS or state in {"FAILURE", "ERROR"}:
            checks.failed.append(name)
        elif status in PENDING_STATES or state in PENDING_STATES or \
                (not conclusion and not state) or (status and status != "COMPLETED"):
            checks.pending.append(name)
        else:
            checks.passed += 1
    if checks.pending or checks.total == 0:
        # No checks at all is not "all good": a PR pushed a moment ago has none until GitHub
        # materialises them, so the run stays pending and the next poll asks again.
        checks.state = "pending"
    elif checks.failed:
        checks.state = "failure"
    else:
        checks.state = "success"
    return checks


class GitHubClient:
    """Thin wrapper around ``gh`` CLI with environment injection and safe fallbacks."""

    def __init__(self, token_env: str = "GH_TOKEN", alias: Optional[str] = None,
                 redact: Optional[Callable[[str], str]] = None) -> None:
        self.token_env = token_env
        self.alias = alias
        # Issue #22: everything this client writes to GitHub goes through the redactor, so a
        # comment cannot carry the maintainer's handle, a chat id or an absolute path by
        # accident. Without one the text is passed through unchanged.
        self.redact = redact or (lambda text: text)
        # #859: the authenticated login is read once and cached; None is a failed read too.
        self._login_checked = False
        self._login: Optional[str] = None

    def _env(self) -> Dict[str, str]:
        env = dict(os.environ)
        env["NO_COLOR"] = "1"
        token = os.environ.get(self.token_env)
        if token:
            env["GH_TOKEN"] = token
        return env

    def _run(self, args: List[str], timeout: float = 30.0) -> Tuple[int, str, str]:
        """Execute a ``gh`` command safely.

        Returns (returncode, stdout, stderr). Never raises on missing executable or non-zero exit.
        """
        gh_bin = shutil.which("gh")
        if not gh_bin:
            logger.warning("gh CLI not found on PATH; operations will fail cleanly")
            return 127, "", "gh CLI not found on PATH"
        try:
            res = subprocess.run(
                [gh_bin, *args],
                env=self._env(),
                capture_output=True,
                # gh writes UTF-8. Without this, Windows decodes with the ANSI code page, and an
                # issue body with a character outside it (live: byte 0x8f) kills the reader
                # thread: stdout comes back None and /cleanup never answered.
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
            return res.returncode, res.stdout or "", res.stderr or ""
        except subprocess.TimeoutExpired:
            logger.warning("gh command timed out after %ss: gh %s", timeout, " ".join(args[:4]))
            return 124, "", "command timed out"
        except Exception as exc:
            logger.warning("gh execution failed: %s", exc)
            return 1, "", str(exc)

    def authenticated_login(self) -> Optional[str]:
        """The GitHub login this client's token authenticates as, read once and cached (#859).

        Used as a trusted identity for owed verdict comments: a value that cannot be read is
        ``None``, never a guess. ``gh api user`` uses the same token environment as every other
        call, so a configured ``github.token_env`` is honoured.
        """
        if self._login_checked:
            return self._login
        self._login_checked = True
        code, out, err = self._run(["api", "user", "--jq", ".login"])
        if code != 0:
            logger.debug("authenticated_login failed (code %d): %s", code,
                         (err or "").strip()[:200])
            self._login = None
            return None
        lines = [line.strip() for line in (out or "").splitlines() if line.strip()]
        login = lines[-1].lstrip("@").lower() if lines else ""
        self._login = login or None
        return self._login

    def ref_state_or_404(self, repo: str, number: int) -> Optional[str]:
        """Like :meth:`ref_state`, but returns ``"404"`` when GitHub answers HTTP 404."""
        code, out, err = self._run(
            ["api", f"repos/{repo}/issues/{int(number)}",
             "--jq", '[.state, (.pull_request.merged_at // "")] | @tsv'], timeout=20.0)
        if code != 0:
            logger.warning("ref_state(%s, %s) failed (code %d): %s", repo, number, code,
                           err.strip())
            lowered = err.lower()
            if "404" in lowered or "not found" in lowered:
                return "404"
            return None
        state, _, merged = out.strip().partition("\t")
        state = state.strip().lower()
        if merged.strip():
            return "merged"
        return state if state in ("open", "closed") else None

    def ref_state(self, repo: str, number: int) -> Optional[str]:
        """``open``, ``closed`` or ``merged`` for an issue *or* a PR, in one call; None if unknown.

        GitHub's issues endpoint answers for both, and a PR carries ``pull_request.merged_at``.
        /cleanup asked ``pr view`` first and fell back to ``issue view``: two calls for every
        issue, one after another, and a dry run took most of a minute (live, 2026-10-22).
        """
        state = self.ref_state_or_404(repo, number)
        return None if state == "404" else state

    def repo_readable(self, repo: str) -> Tuple[bool, str]:
        """Whether this client's token can read *repo*; ``(False, why)`` with GitHub's words.

        One ``gh api repos/<repo>`` call. A 404 comes back as the tag ``not-found``: it is
        both "no such repo" and "a private repo this token cannot see", so the caller names
        the account instead of guessing which (#606).
        """
        code, out, err = self._run(["api", f"repos/{repo}", "--jq", ".full_name"],
                                   timeout=15.0)
        if code == 0:
            return True, ""
        text = (err or out or "").strip()
        if "404" in text or "not found" in text.lower():
            return False, "not-found"
        return False, text.splitlines()[-1].strip() if text else f"gh exited {code}"

    def ref_kind_state(self, repo: str, number: int) -> Optional[Tuple[str, bool]]:
        """(``open`` | ``closed`` | ``merged``, is a pull request) in one call; None if unknown.

        The registry links a PR by its short ref (``#30``) as often as by its URL, so whether
        it is a PR has to come from GitHub, not from how it was written."""
        code, out, err = self._run(
            ["api", f"repos/{repo}/issues/{int(number)}",
             "--jq", '[.state, (.pull_request.merged_at // ""), '
                     '(if .pull_request then "pr" else "issue" end)] | @tsv'], timeout=20.0)
        if code != 0:
            logger.warning("ref_kind_state(%s, %s) failed (code %d): %s", repo, number, code,
                           err.strip())
            return None
        parts = out.strip().split("\t")
        if len(parts) != 3:
            return None
        state, merged, kind = (part.strip().lower() for part in parts)
        if merged:
            state = "merged"
        if state not in ("open", "closed", "merged"):
            return None
        return state, kind == "pr"

    def item_meta(self, repo: str, number: int) -> Optional[Dict[str, Any]]:
        """``author``, ``body``, ``created_at``, ``is_pr`` and ``state`` for an issue or PR.

        One REST call answering for both kinds (#1014): the transport's link-time inheritance
        and admin-turn approval checks need the author's login and the creation time, and
        must fail closed (``None``) when GitHub cannot be read.
        """
        code, out, err = self._run(
            ["api", f"repos/{repo}/issues/{int(number)}", "--jq",
             '{author: (.user.login // ""), body: (.body // ""), '
             'created_at: (.created_at // ""), is_pr: (.pull_request != null), '
             'state: (.state // "")}'], timeout=20.0)
        if code != 0:
            logger.warning("item_meta(%s, %s) failed (code %d): %s", repo, number, code,
                           err.strip())
            return None
        try:
            data = json.loads(out)
        except Exception as exc:                       # noqa: BLE001 - fail closed
            logger.warning("failed to parse item_meta json: %s", exc)
            return None
        if not isinstance(data, dict):
            return None
        author = data.get("author")
        if isinstance(author, dict):
            author = author.get("login") or author.get("username") or ""
        return {
            "author": str(author or "").strip().lstrip("@").lower(),
            "body": str(data.get("body") or ""),
            "created_at": str(data.get("created_at") or ""),
            "is_pr": bool(data.get("is_pr")),
            "state": str(data.get("state") or ""),
        }

    def issue_view(self, repo: str, number: int) -> Optional[Issue]:
        """Get details of an issue."""
        fields = "number,title,body,author,state,labels,assignees,comments,createdAt"
        code, out, err = self._run(["issue", "view", str(number), "--repo", repo, "--json", fields])
        if code != 0:
            logger.warning("issue_view(%s, %s) failed (code %d): %s", repo, number, code, err.strip())
            return None
        try:
            data = json.loads(out)
            if not isinstance(data, dict):
                return None
            author_val = data.get("author")
            author = author_val.get("login", "") if isinstance(author_val, dict) else str(author_val or "")
            labels = [
                lb.get("name", "") if isinstance(lb, dict) else str(lb)
                for lb in (data.get("labels") or [])
            ]
            assignees = [
                a.get("login", "") if isinstance(a, dict) else str(a)
                for a in (data.get("assignees") or [])
            ]
            raw_comments = data.get("comments") or []
            comments: List[IssueComment] = []
            for c in raw_comments:
                if isinstance(c, dict):
                    c_auth = c.get("author")
                    c_login = c_auth.get("login", "") if isinstance(c_auth, dict) else str(c_auth or "")
                    comments.append(
                        IssueComment(
                            author=c_login,
                            body=str(c.get("body") or ""),
                            created_at=str(c.get("createdAt") or c.get("created_at") or ""),
                        )
                    )
            return Issue(
                number=int(data.get("number") or number),
                title=str(data.get("title") or ""),
                body=str(data.get("body") or ""),
                author=author,
                state=str(data.get("state") or ""),
                labels=labels,
                assignees=assignees,
                comments=comments,
                created_at=str(data.get("createdAt") or data.get("created_at") or ""),
            )
        except Exception as exc:
            logger.warning("failed to parse issue_view json: %s", exc)
            return None

    def pr_view(self, repo: str, number: int) -> Optional[PR]:
        """Get details of a pull request."""
        fields = ("number,title,body,author,state,labels,reviewRequests,headRefName,"
                  "mergeable,comments,reviews,headRefOid,files,url")
        code, out, err = self._run(["pr", "view", str(number), "--repo", repo, "--json", fields])
        if code != 0:
            if _not_a_pull_request_error(err):
                logger.debug("pr_view(%s, %s): not a pull request: %s", repo, number,
                             err.strip())
            else:
                logger.warning("pr_view(%s, %s) failed (code %d): %s", repo, number, code,
                               err.strip())
            return None
        try:
            data = json.loads(out)
            if not isinstance(data, dict):
                return None
            author_val = data.get("author")
            author = author_val.get("login", "") if isinstance(author_val, dict) else str(author_val or "")
            labels = [
                lb.get("name", "") if isinstance(lb, dict) else str(lb)
                for lb in (data.get("labels") or [])
            ]
            raw_reviewers = data.get("reviewRequests") or []
            reviewers: List[str] = []
            for r in raw_reviewers:
                if isinstance(r, dict):
                    r_login = r.get("login") or r.get("name") or ""
                    if r_login:
                        reviewers.append(str(r_login))
                elif isinstance(r, str):
                    reviewers.append(r)
            comments: List[IssueComment] = []
            for c in (data.get("comments") or []):
                if not isinstance(c, dict):
                    continue
                c_auth = c.get("author")
                c_login = c_auth.get("login", "") if isinstance(c_auth, dict) else str(
                    c_auth or "")
                comments.append(IssueComment(
                    author=c_login, body=str(c.get("body") or ""),
                    created_at=str(c.get("createdAt") or c.get("created_at") or "")))
            reviews: List[IssueComment] = []
            for c in (data.get("reviews") or []):
                if not isinstance(c, dict):
                    continue
                c_auth = c.get("author")
                c_login = c_auth.get("login", "") if isinstance(c_auth, dict) else str(
                    c_auth or "")
                reviews.append(IssueComment(
                    author=c_login, body=str(c.get("body") or ""),
                    created_at=str(c.get("submittedAt") or c.get("createdAt")
                                   or c.get("created_at") or "")))
            raw_files = data.get("files") or []
            files = tuple(
                str(item.get("path") or "") if isinstance(item, dict) else str(item or "")
                for item in raw_files if item)
            return PR(
                number=int(data.get("number") or number),
                title=str(data.get("title") or ""),
                body=str(data.get("body") or ""),
                author=author,
                state=str(data.get("state") or ""),
                labels=labels,
                reviewers=reviewers,
                head_ref=str(data.get("headRefName") or data.get("head_ref") or ""),
                mergeable=str(data.get("mergeable") or "UNKNOWN"),
                comments=comments,
                head=str(data.get("headRefOid") or ""),
                files=tuple(path for path in files if path),
                url=str(data.get("url") or ""),
                reviews=reviews,
            )
        except Exception as exc:
            logger.warning("failed to parse pr_view json: %s", exc)
            return None

    def pr_changed_files(self, repo: str, number: int) -> Optional[List[str]]:
        """The paths a pull request changed, paginated (#1019); None when unreadable."""
        code, out, err = self._run(
            ["api", f"repos/{repo}/pulls/{int(number)}/files", "--paginate",
             "--jq", ".[].filename"], timeout=30.0)
        if code != 0:
            logger.warning("pr_changed_files(%s, %s) failed (code %d): %s", repo, number,
                           code, err.strip())
            return None
        return [line.strip() for line in out.splitlines() if line.strip()]

    def pr_checks(self, repo: str, number: int) -> Optional[PRChecks]:
        """The check runs of a pull request's current head, or ``None`` when the number is
        not a pull request; raises :class:`GitHubError` when gh itself cannot answer.

        One call (``gh pr view --json headRefOid,statusCheckRollup,state``) gives the head sha,
        every check on it, and whether the PR is still open, which is what an agent waiting on
        CI needs to be woken once: the sha says *which* push the result belongs to, so a wake
        is never repeated for it, and a merged or closed PR wakes nobody.
        """
        fields = "number,title,url,headRefOid,statusCheckRollup,state"
        code, out, err = self._run(["pr", "view", str(number), "--repo", repo, "--json", fields])
        if code != 0:
            if _not_a_pull_request_error(err):
                logger.debug("pr_checks(%s, %s): not a pull request: %s", repo, number,
                             err.strip())
                return None
            logger.debug("pr_checks(%s, %s) failed (code %d): %s", repo, number, code,
                         err.strip())
            raise GitHubError(
                f"pr_checks({repo}, {number}) failed (code {code}): {err.strip()}")
        try:
            data = json.loads(out)
        except Exception as exc:
            logger.debug("failed to parse pr_checks json: %s", exc)
            raise GitHubError(
                f"pr_checks({repo}, {number}): unreadable answer ({exc})") from exc
        if not isinstance(data, dict):
            logger.debug("failed to parse pr_checks json: expected an object")
            raise GitHubError(f"pr_checks({repo}, {number}): unreadable answer")
        try:
            return checks_from_rollup(
                number=int(data.get("number") or number),
                head_sha=str(data.get("headRefOid") or ""),
                url=str(data.get("url") or ""),
                title=str(data.get("title") or ""),
                rollup=data.get("statusCheckRollup") or [],
                pr_state=str(data.get("state") or ""),
            )
        except Exception as exc:
            logger.debug("failed to parse pr_checks json: %s", exc)
            raise GitHubError(
                f"pr_checks({repo}, {number}): unreadable answer ({exc})") from exc

    def open_pr_checks(self, repo: str, limit: int = 30) -> Optional[List[PRChecks]]:
        """The checks of every open pull request's head in *repo*, in one call, or ``None``
        when gh cannot say (``gh pr list --json ...statusCheckRollup``)."""
        fields = "number,title,url,headRefOid,statusCheckRollup"
        code, out, err = self._run(["pr", "list", "--repo", repo, "--state", "open",
                                    "--limit", str(int(limit)), "--json", fields])
        if code != 0:
            logger.warning("open_pr_checks(%s) failed (code %d): %s", repo, code, err.strip())
            return None
        try:
            data = json.loads(out)
        except ValueError as exc:
            logger.warning("failed to parse open_pr_checks json: %s", exc)
            return None
        found: List[PRChecks] = []
        for entry in data if isinstance(data, list) else []:
            if not isinstance(entry, dict) or not entry.get("number"):
                continue
            found.append(checks_from_rollup(
                number=int(entry["number"]), head_sha=str(entry.get("headRefOid") or ""),
                url=str(entry.get("url") or ""), title=str(entry.get("title") or ""),
                rollup=entry.get("statusCheckRollup") or [], pr_state="OPEN"))
        return found

    def open_issues(self, repo: str, limit: int = 100) -> Optional[List[Dict[str, Any]]]:
        """Open issues of *repo* with number, title, body, author, labels and url (#827).

        Returns ``None`` when gh cannot answer: an empty list must mean "no open issues",
        never a missing or logged-out gh."""
        fields = "number,title,body,author,labels,url"
        code, out, err = self._run(["issue", "list", "--repo", repo, "--state", "open",
                                    "--limit", str(int(limit)), "--json", fields])
        if code != 0:
            logger.warning("open_issues(%s) failed (code %d): %s", repo, code, err.strip())
            return None
        try:
            data = json.loads(out)
        except ValueError:
            return None
        return [d for d in data if isinstance(d, dict) and d.get("number")] \
            if isinstance(data, list) else None

    def open_prs(self, repo: str, limit: int = 30) -> Optional[List[Dict[str, Any]]]:
        """Open pull requests with number, body, head, branch, author, files, mergeable and url,
        or None."""
        code, out, err = self._run(["pr", "list", "--repo", repo, "--state", "open",
                                    "--limit", str(int(limit)), "--json",
                                    "number,body,headRefOid,headRefName,author,title,"
                                    "files,url,mergeable"])
        if code != 0:
            logger.warning("open_prs(%s) failed (code %d): %s", repo, code, err.strip())
            return None
        try:
            data = json.loads(out)
        except ValueError:
            return None
        return [d for d in data if isinstance(d, dict) and d.get("number")] \
            if isinstance(data, list) else None

    def merged_reverts(self, repo: str, limit: int = 20) -> Optional[List[Dict[str, Any]]]:
        """Merged PRs whose body says ``Reverts``, newest first, with ``number``, ``body`` and
        ``mergedAt``; None when gh cannot say (#622)."""
        code, out, err = self._run(["pr", "list", "--repo", repo, "--state", "merged",
                                    "--search", "Reverts in:body sort:updated-desc",
                                    "--limit", str(int(limit)), "--json", "number,body,mergedAt"])
        if code != 0:
            logger.warning("merged_reverts(%s) failed (code %d): %s", repo, code, err.strip())
            return None
        try:
            data = json.loads(out)
        except ValueError:
            return None
        return [d for d in data if isinstance(d, dict) and d.get("number")] \
            if isinstance(data, list) else None

    def pr_diff(self, repo: str, number: int) -> str:
        """The PR's unified diff, or "" when gh cannot say."""
        code, out, _err = self._run(["pr", "diff", str(number), "--repo", repo], timeout=60.0)
        return out if code == 0 else ""

    def notifications(self, repo: Optional[str] = None) -> List[Notification]:
        """Fetch the token owner's unread notifications, optionally scoped to a repository.

        Raises :class:`GitHubError` when gh cannot answer: an empty list must mean "no
        notifications", never "gh is missing, logged out or rate-limited"."""
        endpoint = f"repos/{repo}/notifications" if repo else "notifications"
        code, out, err = self._run(["api", endpoint])
        if code != 0:
            logger.warning("notifications(%s) failed (code %d): %s", repo, code, err.strip())
            raise GitHubError(f"gh api {endpoint} failed (exit {code}): "
                              f"{(err.strip() or out.strip())[:300]}")
        try:
            data = json.loads(out)
            if not isinstance(data, list):
                raise GitHubError(f"gh api {endpoint}: expected a JSON list")
            result: List[Notification] = []
            for item in data:
                if not isinstance(item, dict):
                    continue
                nid = str(item.get("id") or "")
                reason = str(item.get("reason") or "")
                repo_dict = item.get("repository") or {}
                repo_name = repo_dict.get("full_name") or repo or ""
                subj = item.get("subject") or {}
                stitle = str(subj.get("title") or "")
                stype = str(subj.get("type") or "")
                surl = str(subj.get("url") or "")
                num: Optional[int] = None
                if surl:
                    last_seg = surl.rstrip("/").split("/")[-1]
                    if last_seg.isdigit():
                        num = int(last_seg)
                updated_at = str(item.get("updated_at") or "")
                unread = bool(item.get("unread", True))
                result.append(
                    Notification(
                        id=nid,
                        reason=reason,
                        repo=repo_name,
                        subject_title=stitle,
                        subject_type=stype,
                        subject_url=surl,
                        number=num,
                        updated_at=updated_at,
                        unread=unread,
                    )
                )
            return result
        except GitHubError:
            raise
        except Exception as exc:
            logger.warning("failed to parse notifications json: %s", exc)
            raise GitHubError(f"gh api {endpoint}: unreadable answer ({exc})") from exc

    def issues_with_label(self, repo: str, label: str, state: str = "all") -> List[Issue]:
        """List a repository's issues carrying *label*, in any state.

        Raises :class:`GitHubError` when gh cannot answer, so an empty list always means
        "no issue carries this label" and never "gh is missing or logged out" -- a closed
        tracking issue must not be missed because the poll could not run."""
        fields = "number,title,body,author,state,labels,assignees"
        code, out, err = self._run(
            ["issue", "list", "--repo", repo, "--label", label, "--state", state,
             "--json", fields, "--limit", "200"])
        if code != 0:
            logger.warning("issues_with_label(%s, %s) failed (code %d): %s",
                           repo, label, code, err.strip())
            raise GitHubError(f"gh issue list --repo {repo} --label {label} failed "
                              f"(exit {code}): {(err.strip() or out.strip())[:300]}")
        try:
            data = json.loads(out)
            if not isinstance(data, list):
                raise GitHubError(f"gh issue list --label {label}: expected a JSON list")
            result: List[Issue] = []
            for item in data:
                if not isinstance(item, dict):
                    continue
                author_val = item.get("author")
                author = (author_val.get("login", "") if isinstance(author_val, dict)
                          else str(author_val or ""))
                labels = [
                    lb.get("name", "") if isinstance(lb, dict) else str(lb)
                    for lb in (item.get("labels") or [])
                ]
                assignees = [
                    a.get("login", "") if isinstance(a, dict) else str(a)
                    for a in (item.get("assignees") or [])
                ]
                result.append(Issue(
                    number=int(item.get("number") or 0),
                    title=str(item.get("title") or ""),
                    body=str(item.get("body") or ""),
                    author=author,
                    state=str(item.get("state") or ""),
                    labels=labels,
                    assignees=assignees,
                ))
            return result
        except GitHubError:
            raise
        except Exception as exc:
            logger.warning("failed to parse issues json: %s", exc)
            raise GitHubError(f"gh issue list --label {label}: unreadable answer ({exc})") from exc

    def outside_voices(self, repo: str, number: int) -> Dict[str, Any]:
        """Who from outside wrote on ``repo#number``: ``{"author": login or "", "comments":
        [(login, last changed)], "body": text}``.

        Outside is GitHub's author association (``swarmly.telegram.outside``), and comments
        cover the conversation plus, on a pull request, its reviews and inline comments.
        Raises :class:`GitHubError` when gh cannot answer, so an empty answer always means
        nobody outside wrote there.
        """
        from swarmly.telegram import outside

        def read(path: str) -> List[Any]:
            code, out, err = self._run(["api", "--paginate", path], timeout=60.0)
            docs = outside.documents(out) if code == 0 else None
            if docs is None:
                raise GitHubError(f"gh api {path} failed (exit {code}): {err.strip()[:300]}")
            return docs

        base = f"repos/{repo}"
        item = read(f"{base}/issues/{int(number)}")[0]
        if not isinstance(item, dict):
            raise GitHubError(f"{repo}#{number}: unreadable answer")
        paths = [f"{base}/issues/{int(number)}/comments?per_page=100"]
        if item.get("pull_request"):
            paths += [f"{base}/pulls/{int(number)}/reviews?per_page=100",
                      f"{base}/pulls/{int(number)}/comments?per_page=100"]
        said: List[Tuple[str, str]] = []
        for path in paths:
            for page in read(path):
                for row in page if isinstance(page, list) else [page]:
                    if outside.is_outside(row):
                        at = row.get("updated_at") or row.get("submitted_at") or \
                            row.get("created_at") if isinstance(row, dict) else ""
                        said.append((outside.login(row) or "an unknown account", str(at or "")))
        return {"author": (outside.login(item) or "an unknown account")
                if outside.is_outside(item) else "",
                "comments": said, "body": str(item.get("body") or "")}

    def issue_comments(self, repo: str, since: Optional[str] = None,
                       limit: int = 100) -> List[RepoComment]:
        """Conversation comments on every issue and pull request of *repo* (#875).

        ``GET /repos/{repo}/issues/comments`` returns issue and PR conversation comments
        whether or not the bot's account is subscribed to the thread; ``since`` asks for
        comments updated at or after an ISO-8601 stamp. Raises :class:`GitHubError` when gh
        cannot answer, so an empty list always means "no comments", never a broken gh.
        """
        import urllib.parse
        params = {"per_page": str(int(limit)), "sort": "updated", "direction": "asc"}
        if since:
            params["since"] = str(since)
        endpoint = f"repos/{repo}/issues/comments?{urllib.parse.urlencode(params)}"
        code, out, err = self._run(["api", endpoint], timeout=30.0)
        if code != 0:
            logger.warning("issue_comments(%s) failed (code %d): %s", repo, code, err.strip())
            raise GitHubError(f"gh api {endpoint} failed (exit {code}): "
                              f"{(err.strip() or out.strip())[:300]}")
        try:
            data = json.loads(out)
        except Exception as exc:
            logger.warning("failed to parse issue_comments json: %s", exc)
            raise GitHubError(f"gh api {endpoint}: unreadable answer ({exc})") from exc
        if not isinstance(data, list):
            raise GitHubError(f"gh api {endpoint}: expected a JSON list")
        result: List[RepoComment] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("id") or "").strip()
            if not cid:
                continue
            issue_url = str(item.get("issue_url") or "")
            html_url = str(item.get("html_url") or "")
            match = re.search(r"/(?:issues|pull)/(\d+)(?:$|[?#])", issue_url) \
                or re.search(r"github\.com/[^/]+/[^/]+/(?:issues|pull)/(\d+)", html_url)
            if not match:
                continue
            user = item.get("user")
            author = (str(user.get("login") or "") if isinstance(user, dict)
                      else str(user or ""))
            result.append(RepoComment(
                id=cid,
                repo=repo,
                number=int(match.group(1)),
                author=author,
                body=str(item.get("body") or ""),
                created_at=str(item.get("created_at") or ""),
                updated_at=str(item.get("updated_at") or ""),
                url=html_url,
            ))
        return result

    def issue_close_info(self, repo: str, number: int) -> Optional[Tuple[str, str]]:
        """``(login, closed_at)`` for an issue, or ``None`` when it is not closed or unreadable.

        One REST call (#866): GitHub's issue object says which account closed it and when.
        ``None`` is never "not one of us" -- the caller keeps the round report on an unknown
        answer rather than suppressing it.
        """
        code, out, err = self._run(
            ["api", f"repos/{repo}/issues/{int(number)}",
             "--jq", '[((.closed_by.login) // ""), ((.closed_at) // "")] | @tsv'],
            timeout=20.0)
        if code != 0:
            logger.warning("issue_close_info(%s, %s) failed (code %d): %s", repo, number,
                           code, err.strip())
            return None
        parts = out.strip().split("\t")
        if len(parts) != 2:
            return None
        login, closed_at = parts[0].strip(), parts[1].strip()
        if not login and not closed_at:
            return None
        return login, closed_at

    def issue_close_details(self, repo: str, number: int) -> Optional[IssueClose]:
        """Who closed the issue, GitHub's ``state_reason``, when, and the closing comment (#910).

        Reads the issue object's ``closed_by``, ``closed_at`` and ``state_reason`` (the closed
        event's own ``state_reason`` is null in practice), then the last comment at or before
        the close. ``None`` when GitHub cannot answer or the issue is not closed: an unknown
        answer is never taken for a deliberate close.
        """
        code, out, err = self._run(
            ["api", f"repos/{repo}/issues/{int(number)}",
             "--jq", '[((.closed_by.login) // ""), ((.closed_at) // ""), '
                     '((.state_reason) // ""), ((.state) // "")] | @tsv'],
            timeout=20.0)
        if code != 0:
            logger.warning("issue_close_details(%s, %s) failed (code %d): %s", repo, number,
                           code, err.strip())
            return None
        parts = out.rstrip("\r\n").split("\t")
        if len(parts) < 4:
            return None
        actor, closed_at, reason, state = (part.strip() for part in parts[:4])
        if state.lower() != "closed" or (not actor and not closed_at):
            return None
        comment = ""
        if closed_at and actor:
            stamp = closed_at.replace('"', "")
            code, cout, cerr = self._run(
                ["api", f"repos/{repo}/issues/{int(number)}/comments", "--paginate",
                 "--jq", f'.[] | select((.created_at // "") <= "{stamp}") | '
                         f'{{author: (.user.login // ""), body: (.body // ""), '
                         f'created_at: (.created_at // "")}}'],
                timeout=20.0)
            if code != 0:
                logger.warning("issue_close_details(%s, %s): closing comment unreadable "
                               "(code %d): %s", repo, number, code, cerr.strip())
            else:
                closed_moment = _parse_iso(closed_at)
                closer = actor.strip().lstrip("@").lower()
                for line in reversed(cout.splitlines()):
                    if not line.strip():
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(item, dict):
                        continue
                    author = str(item.get("author") or "").strip().lstrip("@").lower()
                    if author != closer:
                        continue
                    created = str(item.get("created_at") or "").strip()
                    moment = _parse_iso(created)
                    if closed_moment is not None and moment is not None:
                        if abs((moment - closed_moment).total_seconds()) \
                                > CLOSING_COMMENT_WINDOW_SECONDS:
                            continue
                    elif not (created and closed_at and created == closed_at):
                        continue
                    comment = str(item.get("body") or "")
                    break
        return IssueClose(actor=actor, state_reason=reason, closed_at=closed_at,
                          comment=comment)

    def repo_owner(self, repo: str) -> str:
        """The login owning *repo* -- the admin's GitHub account on an owner-run repo (#910).

        ``""`` when GitHub cannot answer; the caller then treats the close as unexplained
        rather than silently suppressing the round-end wake.
        """
        code, out, err = self._run(["api", f"repos/{repo}", "--jq", ".owner.login"],
                                   timeout=15.0)
        if code != 0:
            logger.warning("repo_owner(%s) failed (code %d): %s", repo, code, err.strip())
            return ""
        lines = [line.strip() for line in out.splitlines() if line.strip()]
        return lines[0] if lines else ""

    def issue_reopen_actor(self, repo: str, number: int) -> str:
        """The login that last reopened the issue, or ``""`` when GitHub cannot answer (#910)."""
        code, out, err = self._run(
            ["api", f"repos/{repo}/issues/{int(number)}/events", "--paginate",
             "--jq", '.[] | select(.event == "reopened") | (.actor.login // "")'],
            timeout=20.0)
        if code != 0:
            logger.warning("issue_reopen_actor(%s, %s) failed (code %d): %s", repo, number,
                           code, err.strip())
            return ""
        lines = [line.strip() for line in out.splitlines() if line.strip()]
        return lines[-1] if lines else ""

    def comment(self, repo: str, number: int, body: str) -> bool:
        """Post a comment signed with the agent's identity."""
        body = self.redact(body)
        signed_body = body
        if self.alias:
            signature = f"— {self.alias}"
            if signature not in body:
                signed_body = f"{body.rstrip()}\n\n{signature}"
        code, _out, err = self._run(["issue", "comment", str(number), "--repo", repo, "--body", signed_body])
        if code != 0:
            logger.warning("comment(%s, %s) failed (code %d): %s", repo, number, code, err.strip())
            return False
        return True

    def close_issue(self, repo: str, number: int, comment: str = "") -> bool:
        """Close an issue, with the reason as a comment first (#227 item 2).

        A close is never silent: the comment names what landed, and it goes in before the
        close so a failed close leaves the reason behind rather than a closed issue nobody
        can account for.
        """
        if comment and not self.comment(repo, number, comment):
            return False
        code, _out, err = self._run(["issue", "close", str(number), "--repo", repo])
        if code != 0:
            logger.warning("close_issue(%s, %s) failed (code %d): %s", repo, number, code,
                           err.strip())
            return False
        return True

    def create_issue(
        self,
        repo: str,
        title: str,
        body: str,
        assignees: Optional[List[str]] = None,
        labels: Optional[List[str]] = None,
    ) -> Optional[int]:
        """Create a new issue and return its number."""
        title = self.redact(title)
        body = self.redact(body)
        signed_body = body
        if self.alias:
            signature = f"— {self.alias}"
            if signature not in body:
                signed_body = f"{body.rstrip()}\n\n{signature}"
        args = ["issue", "create", "--repo", repo, "--title", title, "--body", signed_body]
        for a in assignees or []:
            if a:
                args.extend(["--assignee", str(a)])
        for lb in labels or []:
            if lb:
                args.extend(["--label", str(lb)])
        code, out, err = self._run(args)
        if code != 0:
            logger.warning("create_issue(%s, %r) failed (code %d): %s", repo, title, code, err.strip())
            return None
        # gh issue create prints url like https://github.com/owner/repo/issues/123
        match = re.search(r"/issues/(\d+)", out)
        if match:
            return int(match.group(1))
        # fallback: find any digits
        digits = re.findall(r"\b(\d+)\b", out)
        if digits:
            return int(digits[-1])
        return None

    def mark_notification_read(self, thread_id: str) -> bool:
        """Mark a notification thread as read."""
        code, _out, err = self._run(["api", "-X", "PATCH", f"/notifications/threads/{thread_id}"])
        if code != 0:
            logger.warning("mark_notification_read(%s) failed (code %d): %s", thread_id, code, err.strip())
            return False
        return True
