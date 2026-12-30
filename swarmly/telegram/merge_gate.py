"""The merge gate the role guard runs before ``gh pr merge`` (admin, 24 Oct), and on the
permitted local ``git merge --no-ff`` push to main (the pre-push hook, #540).

The rulebook says a PR merges only when a reviewer's **merge** verdict, a QA **pass** and green
CI are all on its current head. A docs-only PR (every changed file under ``docs/**`` or a
markdown file, renames included) is QA-satisfied without a pass and accepts ``QA: n/a`` (#539);
its files are read from the paginated REST list, failing closed when that list is unreadable or
incomplete. That is checkable, so it is checked: the guard reads the PR's head, its checks, files
and comments, and refuses the merge with the list of what is missing. The coordinator still
decides to merge; the gate only stops a merge the rulebook rules out.

Verdicts are comments (the bots share one GitHub login, so formal reviews are refused): a
verdict counts only in a comment that **names the head** (7+ characters of its sha) and is
**signed** with a ``— <alias>`` line, as the rulebook asks. A verdict signed by one of the PR's
own commit authors does not count, so a developer cannot pass its own PR. The latest counted
comment wins, so a fix-first after a merge verdict on the same head blocks again.

A single bot may give both the review verdict and the QA pass only when the transport
posted a QA stand-in declaration on the PR bound to its repo, head and alias (never the PR
author) and the eligibility snapshot is readable (#541); a missing or malformed declaration
fails closed.

A head change does not always throw the verdicts away (W6, #624): the gate records the
signature of the commits a verdict was made on (one patch-id per commit), and a comment on an
older head still counts when that signature equals the current head's -- a clean rebase keeps
the patches, an edited or extra commit does not. CI is still checked on the current head, and a
head the gate never recorded (or cannot read) gets a fresh review, never a carried one.

The gate checks words and signatures, not identity: the shared login means anyone can type
any signature. It stops a merge the rulebook rules out by mistake or drift; it is not a
security boundary.

A ``gh pr merge`` the gate cannot place (no number, a branch, a URL) is looked up with
``gh pr view``; if that fails too, the merge is refused and the bot is asked to name the PR.

Stdlib only: ``guard.py`` runs it with ``python -I -S``. ``SWARMLY_MERGE_GATE=off`` turns it
off for one command; the guard records each such bypass in the drift ledger.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Mapping
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from . import governance as gov
except ImportError:
    import governance as gov

_PR_URL_RE = re.compile(r"https?://[^/]+/([^/]+/[^/]+)/pull/(\d+)")

_REVIEW_MERGE = re.compile(
    r"(?i)\b(?:verdict|review)\b\W{0,6}(?:\*\*)?\s*merge\b(?!\s+(?:it\s+)?(?:once|when|after))")
_REVIEW_FIX = re.compile(r"(?i)\b(?:verdict|review)\b\W{0,6}(?:\*\*)?\s*fix[\s-]?first\b")
_QA_PASS = re.compile(r"(?i)\bQA\b\W{0,6}(?:\*\*)?\s*pass(?:es|ed)?\b")
_QA_FAIL = re.compile(r"(?i)\bQA\b\W{0,6}(?:\*\*)?\s*fail(?:s|ed)?\b")
#: #659: a *withheld* pass ("not a QA pass", "no QA pass", "did not mark QA pass") is not a
#: pass. The negation has to sit in the same clause -- no comma, stop or newline between it
#: and "QA" -- so "not sure, but QA: pass" still counts as the pass it is.
_QA_PASS_NEGATED = re.compile(
    r"(?i)\b(?:not|never|no|without|cannot|can't|didn't|doesn't|isn't|wasn't|aren't|"
    r"weren't|don't|nor)\b(?:[ \t*_`]+\w+){0,3}?[ \t*_`]+QA\b\W{0,6}(?:\*\*)?\s*"
    r"pass(?:es|ed)?\b")


#: #659 review: the negation can *follow* the phrase too -- "QA pass was not given", "QA pass
#: is never recorded". Only a negated auxiliary ("was not", "is never", "didn't", "hasn't")
#: counts, and a comma, stop or newline in between breaks the link.
_QA_PASS_POSTPONED = re.compile(
    r"(?i)\bQA\b\W{0,6}(?:\*\*)?\s*pass(?:es|ed)?\b"
    r"(?:[ \t*_`]+\w+){0,4}?[ \t*_`]+"
    r"(?:(?:was|were|is|are|has|have|had|did|does|do|been|be)\b[ \t*_`]+)?"
    r"(?:not|never|hasn't|haven't|hadn't|isn't|wasn't|weren't|aren't|didn't|doesn't|don't)\b")

#: #667: a pass is the gate's own *line*, not a mention. ``QA: pass`` (a bullet marker and
#: bold allowed), optionally naming the head -- ``QA: pass at 850bcdf`` -- and nothing else
#: on that line. "QA: pass pending CI" and every "awaiting a QA pass" phrasing is not a pass.
_QA_PASS_LINE = re.compile(
    r"(?im)^[ \t]*(?:[>*+-][ \t]*)?(?:\*\*)?[ \t]*QA[ \t]*:[ \t]*(?:\*\*)?[ \t]*"
    r"pass(?:es|ed)?\b(?P<tail>[^\n]*)")
_QA_PASS_TAIL = re.compile(
    r"(?i)^[ \t*_]*(?:[.!;,)\]]*[ \t]*)?(?:at[ \t]+|on[ \t]+|head[ \t]+)?"
    r"(?:[0-9a-f]{7,40})?[ \t*_`.:,;!)\]—-]*$")

#: #539: the docs-only waiver is its own gate line, ``QA: n/a``, optionally followed by the
#: head or a short reason. The gate accepts it only when every changed file is documentation.
_QA_NA_LINE = re.compile(
    r"(?im)^[ \t]*(?:[>*+-][ \t]*)?(?:\*\*)?[ \t]*QA[ \t]*:[ \t]*(?:\*\*)?[ \t]*"
    r"n/?a\b[^\n]*")

#: #667: a statement that the pass is still to come. It never opens the gate, and when it is
#: the latest QA statement it withdraws an earlier pass, exactly as a negation does (#659).
_QA_PASS_PENDING = re.compile(
    r"(?i)(?:\b(?:awaiting|waiting(?:\s+(?:on|for))?|requesting|requested|pending)\b"
    r"[^.\n]{0,40}?\bQA\b\W{0,6}(?:pass|review)\b)"
    r"|(?:\bQA\b\W{0,6}(?:pass|review)\b[^.\n]{0,40}?"
    r"\b(?:pending|awaiting|once|when|after|will\s+follow|to\s+follow|not\s+yet)\b)")


def qa_statement(body: str) -> Optional[str]:
    """The latest QA statement in *body*: ``"pass"``, ``"fail"``, ``"n/a"``, ``"withheld"`` or None.

    Within one comment the **latest** statement decides (#667): a pass line followed by
    "Awaiting CI before QA pass" is withdrawn, and a pass after a fail or a pending line wins.
    Withheld means a negation, a postponed "was not given", or a still-pending statement
    (#659). "n/a" is the explicit docs-only waiver (#539); the gate accepts it only when the PR
    is docs-only. None means the body says nothing about QA, so an earlier comment's word stands.
    """
    text = body or ""
    found: List[Tuple[int, str]] = []
    for match in _QA_FAIL.finditer(text):
        found.append((match.start(), "fail"))
    for match in _QA_PASS_LINE.finditer(text):
        if _QA_PASS_TAIL.match(match.group("tail")):
            found.append((match.start(), "pass"))
    for match in _QA_NA_LINE.finditer(text):
        found.append((match.start(), "n/a"))
    for pattern in (_QA_PASS_NEGATED, _QA_PASS_POSTPONED, _QA_PASS_PENDING):
        for match in pattern.finditer(text):
            found.append((match.start(), "withheld"))
    if not found:
        return None
    return max(found, key=lambda item: item[0])[1]


def qa_passes(body: str) -> bool:
    """Whether *body*'s latest QA statement is a pass (#667, #659)."""
    return qa_statement(body) == "pass"


#: A security verdict (#648): its own line, ``Security: pass`` or ``Security: block``.
_SECURITY = re.compile(
    r"(?im)^[ \t]*(?:[>*+-][ \t]*)?(?:\*\*)?[ \t]*Security[ \t]*:[ \t]*(?:\*\*)?[ \t]*"
    r"(?P<said>pass|block|fail)\b")


def security_statement(body: str) -> Optional[str]:
    """The latest security statement in *body*: ``"pass"``, ``"block"`` or None (#648)."""
    found = [match.group("said").lower() for match in _SECURITY.finditer(body or "")]
    return found[-1] if found else None

_DONE_OK = {"SUCCESS", "NEUTRAL", "SKIPPED"}

#: The signature line a verdict ends with: ``— Reasonix``, ``-- Codex (reviewer)``.
_SIGNATURE = re.compile(r"(?m)^\s*(?:—|–|--)\s*([A-Za-z][\w.-]*)")

#: gh options before the subcommand that take a separate value.
_GH_GLOBAL_VALUE_OPTIONS = ("--hostname", "--config-dir", "-c")

#: gh pr merge's options that take a separate value, so their value is not read as the PR.
_VALUE_OPTIONS = ("--match-head-commit", "-t", "--subject", "-b", "--body", "-F",
                  "--body-file", "-A", "--author-email")


def signer(body: str) -> Optional[str]:
    """The alias a comment is signed with (its last signature line), or None."""
    found = _SIGNATURE.findall(body or "")
    return found[-1] if found else None


def load_quarantine_aliases(path: Any) -> set:
    """The aliases a transport wrote as quarantined (``SWARMLY_QUARANTINE_FILE``).

    The file is ``{"quarantined": ["codex", ...], "signatures": ["codex", "codexbot"]}``,
    written by the running transport (the signature names matter because a comment is
    matched by its ``— Name`` line, not by the alias); a
    missing or malformed file means "none", so a gate on a host with no transport still
    checks the rest. A quarantined bot's verdict is not counted (#560).
    """
    if not path:
        return set()
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return set()
    if not isinstance(data, dict):
        return set()
    names: set = set()
    for field in ("quarantined", "signatures"):
        values = data.get(field)
        if isinstance(values, list):
            names |= {str(value).strip().lower() for value in values
                      if isinstance(value, str)}
    return names


def _authors(view: Dict[str, Any]) -> set:
    """Commit author names, emails (and local parts), logins: every spelling we can match."""
    names = set()
    for commit in view.get("commits") or []:
        if not isinstance(commit, dict):
            continue
        authors = list(commit.get("authors") or [])
        if isinstance(commit.get("author"), dict):
            authors.append(commit["author"])
        for author in authors:
            if not isinstance(author, dict):
                continue
            user = author.get("user") if isinstance(author.get("user"), dict) else {}
            values = (author.get("name"), author.get("email"), author.get("login"),
                      user.get("login"))
            for value in values:
                text = str(value or "").strip().lower()
                if not text:
                    continue
                names.add(text)
                if "@" in text:
                    local = text.split("@", 1)[0].strip()
                    if local:
                        names.add(local)
    return names


def _names_head(body: str, head: str) -> bool:
    head = (head or "").lower()
    if len(head) < 7:
        return False
    text = body.lower()
    return any(head[:n] in text for n in (40, 12, 10, 8, 7))


# -- W6 (#624): a verdict carries across a head change only on the identical patch ----------

_PATCH_FILE_ENV = "SWARMLY_MERGE_PATCH_FILE"
_PATCH_FILE_DEFAULT = "merge-patches.json"

#: #647: the online project members and their roles, written by the transport's beat. The
#: guard freezes the snapshot at the first verdict comment for a head, so a peer going offline
#: later never flips a PR's result; the gate reads the frozen copy, else this live one.
_ELIGIBLE_FILE_ENV = "SWARMLY_MERGE_ELIGIBLE_FILE"
_ELIGIBLE_FILE_DEFAULT = "merge-eligible.json"
_HEADS_KEPT_PER_PR = 20
_HEAD_TOKEN = re.compile(r"\b([0-9a-f]{7,40})\b", re.IGNORECASE)


def _git(args: Sequence[str], *, cwd: Optional[str] = None,
         env: Optional[Dict[str, str]] = None) -> Optional[str]:
    try:
        done = subprocess.run(["git", *args], capture_output=True, text=True, timeout=30,
                              cwd=cwd, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def patch_evidence(base: str, head: str, *, cwd: Optional[str] = None,
                   env: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
    """What the commits in ``base..head`` actually change, as three independent checks.

    ``tree`` is the full diff against the merge base with git's volatile ``index`` lines
    dropped (their blob ids change on every rebase even when the content does not), so a
    whitespace or content edit changes it. ``patches`` is one ``git patch-id --stable`` per
    commit, which pins the commit series: the same total diff split differently is refused.
    ``commits`` is the ordered subject list, so a rewritten or re-ordered series is refused.
    A range with no commits or no diff has no evidence and never carries.
    """
    base, head = str(base or "").strip(), str(head or "").strip()
    if not base or not head:
        return None
    diff = _git(["diff", "--binary", "--no-color", f"{base}...{head}"], cwd=cwd, env=env)
    if diff is None or not diff.strip():
        return None
    tree = hashlib.sha256(
        "\n".join(line for line in diff.splitlines()
                  if not line.startswith("index ")).encode("utf-8", "surrogateescape")
    ).hexdigest()
    log = _git(["log", "--no-merges", "--binary", "-p", f"{base}..{head}"], cwd=cwd, env=env)
    if not log:
        return None
    try:
        done = subprocess.run(["git", "patch-id", "--stable"], input=log, capture_output=True,
                              text=True, timeout=30, cwd=cwd, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    ids = [line.split()[0] for line in done.stdout.splitlines() if line.strip()]
    subjects = _git(["log", "--reverse", "--format=%s", f"{base}..{head}"], cwd=cwd, env=env)
    if not ids or subjects is None:
        return None
    commits = [line for line in subjects.splitlines() if line.strip()]
    if not commits:
        return None
    return {"tree": tree, "patches": "\n".join(ids), "commits": "\n".join(commits)}


def _signature_of(evidence: Mapping[str, str]) -> str:
    material = "\n".join([str(evidence.get("tree") or ""), str(evidence.get("patches") or ""),
                          str(evidence.get("commits") or "")])
    return "sha256:" + hashlib.sha256(material.encode("utf-8", "surrogateescape")).hexdigest()


def patch_signature(base: str, head: str, *, cwd: Optional[str] = None,
                    env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """The composite of :func:`patch_evidence`: equal only for the identical reviewed change."""
    evidence = patch_evidence(base, head, cwd=cwd, env=env)
    return _signature_of(evidence) if evidence else None


def _clean_rebase(old_base: str, old_head: str, base: str, head: str, *,
                  cwd: Optional[str] = None,
                  env: Optional[Dict[str, str]]) -> Optional[bool]:
    """``git range-diff`` all ``=`` when both histories are present; None when it cannot tell.

    ``None`` is not evidence: the caller refuses the carry unless this returns True. After a
    force-push the old commit is often gone, so the honest outcome there is a fresh review.
    """
    if not old_base or not old_head:
        return None
    if _git(["cat-file", "-e", f"{old_head}^{{commit}}"], cwd=cwd, env=env) is None:
        return None
    done = _git(["range-diff", "--no-color", f"{old_base}..{old_head}", f"{base}..{head}"],
                cwd=cwd, env=env)
    if done is None:
        return None
    markers = re.findall(r"(?m)^\s*\d+:\s+\S+\s+([=!<>])\s+\d+:", done)
    if not markers:
        return None
    return all(marker == "=" for marker in markers)


def _patch_path(env: Optional[Dict[str, str]]) -> Optional[str]:
    """Where reviewed-head signatures are kept; beside the approvals file when it is known."""
    env = env or {}
    path = str(env.get(_PATCH_FILE_ENV) or "").strip()
    if path:
        return path
    approvals = str(env.get("SWARMLY_APPROVALS_FILE") or "").strip()
    if approvals:
        return os.path.join(os.path.dirname(approvals) or ".", _PATCH_FILE_DEFAULT)
    return None


def _load_records(path: Optional[str]) -> Dict[str, Any]:
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_records(path: Optional[str], data: Dict[str, Any]) -> None:
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except OSError:
        pass


def _record_key(view: Dict[str, Any]) -> str:
    repo, number = _pr_identity(view)
    return f"{repo.lower()}#{number}" if repo and number else ""


def eligible_path(env: Optional[Mapping[str, str]]) -> Optional[str]:
    """Where the transport publishes the online project members (#647)."""
    values = dict(env or {})
    path = str(values.get(_ELIGIBLE_FILE_ENV) or "").strip()
    if path:
        return path
    approvals = str(values.get("SWARMLY_APPROVALS_FILE") or "").strip()
    if approvals:
        return os.path.join(os.path.dirname(approvals) or ".", _ELIGIBLE_FILE_DEFAULT)
    return None


def load_eligibility(env: Optional[Mapping[str, str]]) -> Dict[str, List[str]]:
    """``alias -> roles`` for the online project members, or {} when the file is absent.

    A missing file means "unknown", not "nobody": the gate then keeps the old behaviour
    instead of inventing a separation rule from data it never read.
    """
    path = eligible_path(env)
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    bots = data.get("bots") if isinstance(data, dict) else data
    if not isinstance(bots, dict):
        return {}
    out: Dict[str, List[str]] = {}
    for alias, roles in bots.items():
        name = str(alias).strip().lstrip("@")
        if not name:
            continue
        if isinstance(roles, dict):
            if roles.get("online") is False:
                continue
            roles = roles.get("roles") or []
        if isinstance(roles, str):
            roles = [part.strip() for part in roles.split(",") if part.strip()]
        out[name] = [str(role) for role in (roles or []) if str(role).strip()]
    return out


def _canon_map(aliases: Optional[Mapping[str, str]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for name, alias in (aliases or {}).items():
        key = str(name or "").strip().lstrip("@").lower()
        value = str(alias or "").strip().lstrip("@").lower()
        if key and value:
            out[key] = value
    return out


def _canon(name: Any, aliases: Optional[Mapping[str, str]] = None) -> str:
    """The canonical lower-case bot name for *name*, or its own lower-case form."""
    text = str(name or "").strip().lstrip("@").lower()
    if not text:
        return ""
    mapping = _canon_map(aliases) if aliases else {}
    return mapping.get(text, text)


def load_aliases(env: Optional[Mapping[str, str]]) -> Dict[str, str]:
    """The transport's bot-name alias map (``name -> canonical alias``), or {}.

    Read from the same ``merge-eligible.json`` snapshot the eligibility and stand-in
    records use. A missing or malformed map means plain name equality, as before (#1083).
    """
    path = eligible_path(env)
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    raw = data.get("aliases") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return {}
    return _canon_map(raw)


def load_standins(env: Optional[Mapping[str, str]]) -> Dict[str, List[Dict[str, str]]]:
    """``stand-in alias -> [{"frozen": alias, "role": role}]`` from the transport snapshot.

    The snapshot is the same ``merge-eligible.json`` file the channel writes for #647, under
    its ``stand_ins`` list. A missing or malformed file means none, so no declaration is
    posted and a shared signer fails closed (#541).
    """
    path = eligible_path(env)
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    rows = data.get("stand_ins") if isinstance(data, dict) else None
    out: Dict[str, List[Dict[str, str]]] = {}
    if not isinstance(rows, list):
        return out
    for row in rows:
        if not isinstance(row, dict):
            continue
        who = str(row.get("stand_in") or "").strip().lstrip("@").lower()
        role = str(row.get("role") or "").strip()
        if not who or not role:
            continue
        out.setdefault(who, []).append({"frozen": str(row.get("frozen") or "").strip(),
                                       "role": role})
    return out


#: #647: the eligibility record rides one machine comment on the PR, so the reviewer's bot
#: writes it and the merger's bot reads it — a per-bot ledger would never cross.
ELIGIBLE_MARKER = "<!-- swarmly-eligibility:"
ELIGIBLE_END = "-->"

#: #541: the transport's QA stand-in declaration rides a machine comment on the PR too,
#: bound to repo#PR + head + alias and never the PR author.
QA_STANDIN_MARKER = "<!-- swarmly-qa-standin:"
QA_STANDIN_END = "-->"

#: The roles that may verify a PR: the separation rule counts these holders, never the author.
VERIFY_ROLES = frozenset({"reviewer", "qa-tester", "qa", "security-reviewer"})

_HEAD_HEX = re.compile(r"^[0-9a-f]{7,40}$")


def _head_matches(current: str, held: str) -> bool:
    """Whether *held* names *current*: 7+ hex characters, equal or a prefix either way."""
    wanted = str(current or "").strip().lower()
    other = str(held or "").strip().lower()
    if not _HEAD_HEX.match(wanted) or not _HEAD_HEX.match(other):
        return False
    return wanted.startswith(other) or other.startswith(wanted)

#: Roles whose holder a QA stand-in declaration may cover (#541).
QA_ROLES = frozenset({"qa-tester", "qa"})


def eligible_verifiers(eligible: Any, authors: Any = ()) -> set:
    """Lower-case aliases of non-author project members holding a verifying role (#647)."""
    blocked = {str(name).strip().lower() for name in (authors or ())
               if str(name).strip()}
    return {
        str(name).strip().lower()
        for name, roles in (eligible or {}).items()
        if str(name).strip() and str(name).strip().lower() not in blocked
        and VERIFY_ROLES & {str(role).strip().lower() for role in (roles or [])}
    }


def eligibility_record(head: str, bots: Mapping[str, Sequence[str]]) -> str:
    """The PR comment that freezes who was eligible when the head was first reviewed."""
    payload = json.dumps({"head": str(head), "bots": {str(name): list(roles)
                                                       for name, roles in bots.items()},
                          "at": time.time()}, sort_keys=True)
    return (f"{ELIGIBLE_MARKER} {payload} {ELIGIBLE_END}\n"
            f"Eligibility snapshot for `{str(head)[:7]}`: {len(bots)} role-holder(s).")


def _counted_verdict(body: str, head: str, authors: set,
                     aliases: Optional[Mapping[str, str]] = None) -> bool:
    """Whether *body* is a signed verdict on *head* from a non-author (#647, #1083)."""
    if not _names_head(body, head):
        return False
    if not any(rx.search(body) for rx in (_REVIEW_MERGE, _REVIEW_FIX,
                                          _QA_PASS, _QA_FAIL, _QA_NA_LINE)):
        return False
    who = signer(body)
    return bool(who) and _canon(who, aliases) not in authors


def qa_standin_record(head: str, alias: str, *, repo: str = "", pr: int = 0,
                      covers: Sequence[str] = (), reason: str = "stand-in") -> str:
    """The PR comment where the transport declares *alias* as QA stand-in (#541)."""
    payload = json.dumps(
        {"head": str(head), "alias": str(alias), "repo": str(repo), "pr": int(pr or 0),
         "covers": list(covers), "reason": str(reason), "at": time.time()},
        sort_keys=True)
    return (f"{QA_STANDIN_MARKER} {payload} {QA_STANDIN_END}\n"
            f"QA stand-in declaration for `{str(head)[:7]}`: `{str(alias)}` is the "
            "declared QA stand-in for this PR and head.")


def qa_standins_from_view(view: Mapping[str, Any], head: str, *,
                          authors: Any = (), pr_repo: str = "",
                          pr_number: Optional[int] = None,
                          aliases: Optional[Mapping[str, str]] = None) -> set:
    """Declared QA stand-in aliases (lower-case) for *head* on this PR (#541).

    A declaration counts only after a counted verdict on that head, like the eligibility
    record (#681 review), only when it names this head and this repo#PR, and never for an
    author of the PR. A missing tail, malformed JSON, or anything unreadable is ignored, so
    the caller fails closed instead of guessing.
    """
    wanted = str(head).strip().lower()
    if not wanted:
        return set()
    blocked = {_canon(name, aliases) for name in (authors or ())
               if str(name).strip()}
    repo, number = _pr_identity(view, pr_repo=pr_repo, pr_number=pr_number)
    seen_verdict = False
    out: set = set()
    for comment in view.get("comments") or []:
        body = str((comment or {}).get("body") or "")
        if not seen_verdict:
            seen_verdict = _counted_verdict(body, wanted, blocked, aliases)
            continue
        start = body.find(QA_STANDIN_MARKER)
        if start < 0:
            continue
        end = body.find(QA_STANDIN_END, start)
        if end < 0:
            continue
        try:
            row = json.loads(body[start + len(QA_STANDIN_MARKER):end].strip())
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        held = str(row.get("head") or "").strip().lower()
        if not _head_matches(wanted, held):
            continue
        alias = str(row.get("alias") or "").strip().lstrip("@").lower()
        if not alias or _canon(alias, aliases) in blocked:
            continue
        row_repo = str(row.get("repo") or "").strip().lower()
        try:
            row_pr = int(row.get("pr") or 0)
        except (TypeError, ValueError):
            continue
        if not row_repo or not row_pr or not repo or number is None:
            continue
        if row_repo != repo.lower() or row_pr != int(number):
            continue
        out.add(alias)
    return out


def eligibility_from_view(view: Mapping[str, Any], head: str, *,
                          authors: Any = (),
                          aliases: Optional[Mapping[str, str]] = None) -> Dict[str, List[str]]:
    """The first eligibility record on the PR for *head* that follows a counted verdict.

    A record is only trusted after the first signed, non-author verdict on that head: a
    hand-written marker posted before anyone reviewed must not decide how many bots were up
    (#681 review). The guard's real record is posted just after that verdict, so it always
    qualifies.
    """
    wanted = str(head).strip().lower()
    if not wanted:
        return {}
    blocked = {_canon(name, aliases) for name in (authors or ()) if str(name).strip()}
    seen_verdict = False
    for comment in view.get("comments") or []:
        body = str((comment or {}).get("body") or "")
        if not seen_verdict:
            seen_verdict = _counted_verdict(body, wanted, blocked, aliases)
            continue
        start = body.find(ELIGIBLE_MARKER)
        if start < 0:
            continue
        end = body.find(ELIGIBLE_END, start)
        if end < 0:
            continue
        try:
            row = json.loads(body[start + len(ELIGIBLE_MARKER):end].strip())
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue                            # a malformed record changes nothing
        held = str(row.get("head") or "").strip().lower()
        if not _head_matches(wanted, held):
            continue
        bots = row.get("bots")
        if not isinstance(bots, dict):
            continue
        out: Dict[str, List[str]] = {}
        for alias, roles in bots.items():
            name = str(alias).strip().lstrip("@")
            if name:
                out[name] = [str(role) for role in (roles or []) if str(role).strip()]
        return out
    return {}


def head_in_body(body: str, current_head: str) -> str:
    """The head a comment names: a hex token that is a prefix of *current_head* (or "").

    Comment ids, run ids and plain numbers are hex-shaped too, so the gate's own head is the
    anchor: only a token that matches it can be the head the review was made on (#681 review).
    """
    current = str(current_head or "").strip().lower()
    if not current:
        return ""
    for token in re.findall(r"\b[0-9a-fA-F]{7,40}\b", body or ""):
        token = token.lower()
        if current.startswith(token) or token.startswith(current):
            return token
    return ""


def verdict_comment(body: str) -> bool:
    """Whether *body* carries a review verdict, a QA word or a security verdict (#647)."""
    text = body or ""
    return bool(_REVIEW_MERGE.search(text) or _REVIEW_FIX.search(text)
                or _QA_PASS.search(text) or _QA_FAIL.search(text)
                or _QA_NA_LINE.search(text)
                or re.search(r"(?i)\bsecurity\b\W{0,6}(?:pass|fail)", text))


def _mentioned_heads(view: Dict[str, Any]) -> List[str]:
    """The head-looking tokens in verdict comments, in first-seen order."""
    found: List[str] = []
    for comment in view.get("comments") or []:
        body = str((comment or {}).get("body") or "")
        if not any(rx.search(body) for rx in (_REVIEW_FIX, _REVIEW_MERGE, _QA_FAIL,
                                              _QA_PASS, _QA_NA_LINE, _SECURITY)):
            continue
        for token in _HEAD_TOKEN.findall(body):
            token = token.lower()
            if token not in found:
                found.append(token)
    return found[:20]


def reviewed_patches(view: Dict[str, Any], *, cwd: Optional[str] = None,
                     env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """``{head: signature}`` for the current head and every reviewed older head we recorded.

    The current head's signature is computed now and remembered, so a later head change can be
    compared with what the reviewer actually saw. An older head is used only from the record:
    after a force-push the commit may be gone, and recomputing it against a new base would
    sign a different range. A recorded signature is offered only when the current signature is
    exactly equal and ``git range-diff`` pairs every commit as unchanged. A range-diff that
    cannot run (old history gone, git error) proves nothing and is treated as no carry.
    Anything unreadable or contradictory is absent -- no entry means a fresh review, never a
    free pass.
    """
    head = str(view.get("headRefOid") or "").strip().lower()
    base = str(view.get("baseRefOid") or "").strip()
    out: Dict[str, str] = {}
    if not head or not base:
        return out
    key = _record_key(view)
    path = _patch_path(env)
    records = _load_records(path)
    per_pr = records.get(key) if isinstance(records.get(key), dict) else {}
    evidence = patch_evidence(base, head, cwd=cwd, env=env)
    current = _signature_of(evidence) if evidence else ""
    if not current:
        stored = per_pr.get(head)
        current = str((stored or {}).get("patch") or "") if isinstance(stored, dict) else ""
    if current:
        out[head] = current
        per_pr[head] = {"base": base, "patch": current, "at": time.time(),
                        "tree": (evidence or {}).get("tree", ""),
                        "patches": (evidence or {}).get("patches", ""),
                        "commits": (evidence or {}).get("commits", "")}
        if len(per_pr) > _HEADS_KEPT_PER_PR:
            kept = sorted(per_pr.items(),
                          key=lambda item: float((item[1] or {}).get("at") or 0.0))[-_HEADS_KEPT_PER_PR:]
            per_pr = dict(kept)
        records[key] = per_pr
        _save_records(path, records)
    for token in _mentioned_heads(view):
        for sha, rec in per_pr.items():
            if sha == head or not isinstance(rec, dict):
                continue
            patch = str(rec.get("patch") or "")
            if not patch or patch != current or not sha.startswith(token):
                continue
            clean = _clean_rebase(str(rec.get("base") or ""), sha, base, head,
                                  cwd=cwd, env=env)
            if clean is not True:
                # Not proven clean is not clean: no old history, a failed range-diff or any
                # `!` pair means a fresh review. The recorded signature only *permits* the
                # check; it is not a substitute for it.
                continue
            out[sha] = patch
    return out


def _named_head(body: str, head: str, patches: Optional[Mapping[str, str]]) -> Optional[str]:
    """The head a verdict comment names: the current one, else a reviewed older one."""
    if head and _names_head(body, head):
        return head
    for sha in patches or {}:
        if sha and sha != head and _names_head(body, sha):
            return sha
    return None


def _ci(rollup: Any) -> str:
    """``green``, ``pending`` or ``red`` for a ``statusCheckRollup``."""
    entries = rollup if isinstance(rollup, list) else []
    if not entries:
        return "pending"
    state = "green"
    for entry in entries:
        if not isinstance(entry, dict):
            return "pending"
        conclusion = str(entry.get("conclusion") or "").upper()
        status = str(entry.get("status") or "").upper()
        ctx_state = str(entry.get("state") or "").upper()
        if conclusion and conclusion not in _DONE_OK or ctx_state in {"FAILURE", "ERROR"}:
            return "red"
        if (status and status != "COMPLETED") or (not conclusion and ctx_state not in
                                                  ("SUCCESS",)):
            state = "pending"
    return state


def _authored_by(view: Dict[str, Any], alias: str,
                 aliases: Optional[Mapping[str, str]] = None) -> bool:
    """Whether *alias* wrote a commit on this PR (the PR's author, in the swarm's terms)."""
    who = _canon(alias, aliases)
    return bool(who) and who in {_canon(name, aliases) for name in _authors(view)}


def _pr_files(view: Dict[str, Any]) -> List[str]:
    files: List[str] = []
    for item in view.get("files") or []:
        if isinstance(item, str):
            path = item.strip()
            previous = ""
        elif isinstance(item, dict):
            path = str(item.get("path") or item.get("filename") or "").strip()
            previous = str(item.get("previous_filename") or "").strip()
        else:
            path = previous = ""
        if path:
            files.append(path)
        if previous:
            files.append(previous)
    return files


#: #539: a PR whose changed files are all under ``docs/**`` or markdown (``*.md``, ``AGENTS.md``)
#: is docs-only; QA is waived on it.
_DOCS_ONLY_PATHS: Tuple[str, ...] = ("docs/**", "**/*.md", "AGENTS.md")


def _docs_path(path: Any) -> bool:
    norm = gov.norm_path(str(path or "").strip())
    return bool(norm) and bool(gov.matches_protected(norm.lower(), _DOCS_ONLY_PATHS))


def is_docs_only(files: Sequence[Any]) -> bool:
    """Whether *files* is a non-empty list of documentation paths only (#539).

    Each entry is a path string or a changed-file object (``path``/``filename``, and
    ``previous_filename`` for a rename). Every path, including the old path of a rename, must
    be under ``docs/`` or a markdown file (``*.md``, ``AGENTS.md``). An absent, empty or
    malformed list is not docs-only: the gate cannot tell, so QA stays required.
    """
    entries = list(files or ())
    if not entries:
        return False
    for entry in entries:
        if isinstance(entry, dict):
            path = str(entry.get("filename") or entry.get("path") or "").strip()
            previous = str(entry.get("previous_filename") or "").strip()
        elif isinstance(entry, str):
            path = entry.strip()
            previous = ""
        else:
            return False
        if not path or not _docs_path(path):
            return False
        if previous and not _docs_path(previous):
            return False
    return True


def _view_docs_only(view: Mapping[str, Any]) -> bool:
    """Whether *view*'s own file list proves the PR docs-only (#539).

    A ``changedFiles`` count that disagrees with the listed files is truncated or partial
    (gh's ``pr view`` stops at 100 files), so it is never docs-only.
    """
    entries = view.get("files")
    if not isinstance(entries, list) or not entries:
        return False
    if "changedFiles" in view:
        total = view.get("changedFiles")
        if isinstance(total, bool) or not isinstance(total, int) or total != len(entries):
            return False
    return is_docs_only(entries)


def _complete_rest_files(view: Mapping[str, Any],
                         files: Optional[List[Dict[str, Any]]]) -> Optional[List[Dict[str, Any]]]:
    """The paginated REST file list when it is complete, else None (fail closed)."""
    if not isinstance(files, list) or not files:
        return None
    total = view.get("changedFiles")
    if isinstance(total, bool) or not isinstance(total, int) or total != len(files):
        return None
    return files


def _rest_pr_files(real_gh: str, repo: str, number: int, env: Dict[str, str],
                   cwd: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    """Every changed file of the PR from the paginated REST endpoint, or None on any failure."""
    try:
        done = subprocess.run(
            [real_gh, "api", f"repos/{repo}/pulls/{int(number)}/files",
             "--paginate", "--jq", ".[]"],
            capture_output=True, text=True, timeout=60, env=env, cwd=cwd)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if done.returncode != 0:
        return None
    files: List[Dict[str, Any]] = []
    for line in (done.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            return None
        if not isinstance(item, dict) or not str(item.get("filename") or "").strip():
            return None
        files.append(item)
    return files


def _pr_identity(
    view: Dict[str, Any], pr_repo: str = "", pr_number: Optional[int] = None,
) -> Tuple[str, Optional[int]]:
    repo = str(pr_repo or "").strip()
    number = pr_number
    url = str(view.get("url") or "").strip()
    match = _PR_URL_RE.match(url)
    if match:
        if not repo:
            repo = match.group(1)
        if number is None:
            number = int(match.group(2))
    if not repo:
        base_repo = view.get("baseRepository")
        if isinstance(base_repo, dict):
            repo = str(base_repo.get("nameWithOwner") or "").strip()
    if number is None and view.get("number") is not None:
        try:
            number = int(view["number"])
        except (TypeError, ValueError):
            pass
    return repo, number


def _repo_from_args(repo_args: Sequence[str]) -> str:
    args = list(repo_args)
    for idx, arg in enumerate(args):
        if arg in ("-R", "--repo") and idx + 1 < len(args):
            return str(args[idx + 1]).strip()
        if arg.startswith("--repo="):
            return arg.split("=", 1)[1].strip()
    return ""


def evaluate(
    view: Dict[str, Any],
    *,
    alias: str = "",
    approvals: Any = None,
    quarantined: Any = None,
    protected_paths: Optional[Sequence[str]] = None,
    pr_repo: str = "",
    pr_number: Optional[int] = None,
    patches: Optional[Mapping[str, str]] = None,
    eligible: Optional[Mapping[str, Sequence[str]]] = None,
    single: Optional[Dict[str, Any]] = None,
    security_paths: Optional[Sequence[str]] = None,
    docs_only: Optional[bool] = None,
    aliases: Optional[Mapping[str, str]] = None,
) -> List[str]:
    """What the PR still lacks on its head; empty when the gate is met.

    *alias* is the bot the guard speaks for (``SWARMLY_ALIAS``): it may not merge a PR it
    authored itself (#549 review) -- the rulebook's author check was only applied to verdict
    comments, not to who runs ``gh pr merge``.

    *patches* (W6, #624) maps heads to the signature of the commits they carried. A verdict
    comment that names an older head counts only when that head's signature equals the current
    head's, so a clean rebase carries the review and an edited patch does not. Anything absent
    means the comment does not count.

    *eligible* (#647, #541) maps the project members to their roles, frozen at the PR's first
    verdict. A QA pass from the merge verdict's signer counts only when the transport posted
    a QA stand-in declaration for this PR and head naming that alias (never the PR author)
    and *eligible* is readable; otherwise the gate fails closed. With a declaration, or one
    bot holding a verifying role, *single* is filled with ``single_verifier``/``who`` so the
    merge line can say the PR had only one checker.

    *docs_only* (#539) is the checked docs-only decision from the PR's complete paginated file
    list; None means derive it from *view*'s own list (embedded callers and tests).
    """
    head = str(view.get("headRefOid") or "")
    files = _pr_files(view)
    if docs_only is None:
        docs_only = _view_docs_only(view)
    missing: List[str] = []
    # #542: a draft PR is not ready to merge. An absent field is not a draft, so views and
    # fixtures written before isDraft was queried keep their old result.
    if view.get("isDraft"):
        missing.append("a non-draft PR (it is still a draft)")
    ci = _ci(view.get("statusCheckRollup"))
    if ci != "green":
        missing.append(f"green CI (it is {ci})")
    alias_map = _canon_map(aliases)
    authors = {_canon(name, alias_map) for name in _authors(view)}
    blocked = {_canon(name, alias_map) for name in (quarantined or ())}
    present = patches if isinstance(patches, Mapping) else {}
    current_patch = present.get(head) if head else None
    review = qa = security = None
    review_by = qa_by = security_by = None
    unsigned = own = quarantined_hit = False
    for comment in view.get("comments") or []:
        body = str((comment or {}).get("body") or "")
        named = _named_head(body, head, present)
        if named is None:
            continue
        if named != head:
            # W6: an older head's verdict counts only on the identical patch now at the head.
            # Either side missing its signature is a fresh review, never a free pass.
            if not current_patch or present.get(named) != current_patch:
                continue
        if not any(rx.search(body) for rx in (_REVIEW_FIX, _REVIEW_MERGE, _QA_FAIL,
                                              _QA_PASS, _QA_NA_LINE, _SECURITY)):
            continue
        who = signer(body)
        if who is None:
            unsigned = True
            continue
        if _canon(who, alias_map) in blocked or who.lower() in blocked:
            quarantined_hit = True
            continue
        if _canon(who, alias_map) in authors:
            own = True
            continue
        if _REVIEW_FIX.search(body):
            review = "fix-first"
            review_by = who
        elif _REVIEW_MERGE.search(body):
            review = "merge"
            review_by = who
        said = qa_statement(body)
        if said == "fail":
            qa = "fail"
            qa_by = who
        elif said == "pass":
            qa = "pass"
            qa_by = who
        elif said == "n/a":
            qa = "n/a"
            qa_by = who
        elif said == "withheld":
            # A later withheld or still-pending pass withdraws an earlier one: "latest
            # verdict wins" has to mean the latest *QA statement*, not only the latest one
            # that says pass (#659, #667).
            qa = None
            qa_by = None
        said = security_statement(body)
        if said:
            # Security is its own verdict line: the latest one wins, and only a counted
            # (signed, non-author) comment reaches here (#648).
            security = "pass" if said == "pass" else "block"
            security_by = who
    if review != "merge":
        missing.append("a reviewer's merge verdict" + (" (the latest says fix-first)"
                                                        if review == "fix-first" else ""))
    # #539: a docs-only PR is QA-satisfied without a pass, and ``QA: n/a`` is its waiver;
    # an explicit fail still blocks, and a code PR still needs a pass.
    qa_ok = qa == "pass" or (docs_only and qa != "fail")
    if not qa_ok:
        if qa == "fail":
            missing.append("a QA pass (the latest says fail)")
        elif qa == "n/a":
            missing.append("a QA pass (QA: n/a only applies to a docs-only PR)")
        else:
            missing.append("a QA pass")
    # check() fills in the default list when the environment does not carry one; a caller that
    # passes None itself (tests, embedded callers) asked for no security paths: off.
    security_hit = (gov.matching_protected_paths(files, security_paths)
                    if security_paths else [])
    if security_hit and security != "pass":
        if security == "block":
            missing.append("a security review (`Security: block` on this head)")
        else:
            shown = ", ".join(security_hit[:3]) + (
                f" (+{len(security_hit) - 3} more)" if len(security_hit) > 3 else "")
            missing.append(
                f"a security review (`Security: pass`) for the listed path(s): {shown}")
    # Eligible = a non-author project member holding a verifying role (#647, §6.1). The
    # snapshot is frozen at the first verdict, so a peer going offline later cannot shrink it.
    canon_eligible: Dict[str, List[str]] = {}
    for name, roles in (eligible or {}).items():
        key = _canon(name, alias_map)
        if key:
            canon_eligible[key] = list(roles or [])
    eligible_aliases = eligible_verifiers(canon_eligible, authors)
    if review == "merge" and qa == "pass" and not docs_only and review_by and qa_by:
        same = _canon(review_by, alias_map) == _canon(qa_by, alias_map)
        if same:
            declared = qa_standins_from_view(
                view, head, authors=authors, pr_repo=pr_repo, pr_number=pr_number,
                aliases=alias_map)
            declared_canon = {_canon(name, alias_map) for name in declared}
            if _canon(qa_by, alias_map) not in declared_canon:
                # #541: a shared signer fails closed unless the transport declared the QA
                # stand-in for this PR and head.
                missing.append("a reviewer and a QA from different bots (or a transport "
                               "QA stand-in declaration for this PR and head)")
            elif not eligible_aliases:
                missing.append("a readable eligibility snapshot for the QA stand-in "
                               "declaration (it is missing)")
            elif single is not None:
                # One bot did both halves (declared stand-in or the sole verifier): the
                # merge line says so, so the admin can see the PR had only one checker.
                single["single_verifier"] = True
                single["who"] = review_by
    if _authored_by(view, alias, alias_map):
        missing.append(f"a coordinator other than the PR's author ({str(alias).strip()})")
    hit = gov.matching_protected_paths(files, protected_paths)
    if hit:
        repo, num = _pr_identity(view, pr_repo=pr_repo, pr_number=pr_number)
        if not gov.has_approval(approvals, head, pr_repo=repo, pr_number=num):
            head_short = head[:7] if head else "unknown"
            shown = ", ".join(hit[:5]) + (f" (+{len(hit) - 5} more)" if len(hit) > 5 else "")
            missing.append(
                f"admin approval for {head_short}: an approval card is waiting above "
                f"(PR changes protected files: {shown})"
            )
    if missing and unsigned:
        missing.append("(an unsigned verdict on this head was not counted: sign it `— <alias>`)")
    if missing and own:
        missing.append("(a verdict signed by one of the PR's own authors was not counted)")
    if missing and quarantined_hit:
        missing.append("(a verdict signed by a quarantined bot was not counted)")
    return missing


def pr_target(args: Sequence[str]) -> Optional[Dict[str, Any]]:
    """``gh [opts] pr merge [<n>|<url>|<branch>] [opts]`` -> ``{"number", "repo_args"}``, or
    None when *args* is not a merge. ``number`` is the PR as written (a number, a URL or a
    branch), or None when the merge names none (gh then merges the current branch's PR)."""
    args = list(args)
    repo_args: List[str] = []
    words: List[str] = []
    i = 0
    while i < len(args):
        word = args[i]
        if word in ("-R", "--repo") and i + 1 < len(args):
            repo_args = [word, args[i + 1]]
            i += 2
            continue
        if (word in _VALUE_OPTIONS or word in _GH_GLOBAL_VALUE_OPTIONS) and i + 1 < len(args):
            i += 2                                         # an option's value, not the PR
            continue
        if word.startswith("--repo="):
            repo_args = [word]
        elif not word.startswith("-"):
            words.append(word)
        i += 1
    if [w.lower() for w in words[:2]] != ["pr", "merge"]:
        return None
    number = words[2] if len(words) > 2 else None
    return {"number": number, "repo_args": repo_args}


def _off(env: Mapping[str, str]) -> bool:
    return str(env.get("SWARMLY_MERGE_GATE", "")).lower() in ("off", "0", "false", "no")


def gate_off(env: Mapping[str, str]) -> bool:
    """Whether ``SWARMLY_MERGE_GATE`` explicitly switches the gate off (#540)."""
    return _off(env)


def bypassed(args: Sequence[str], env: Any) -> bool:
    """True when *args* is a merge the caller ran with the gate switched off."""
    return _off(dict(env)) and pr_target(args) is not None


def check(real_gh: str, args: Sequence[str], env: Dict[str, str], *,
          view: Optional[Dict[str, Any]] = None, cwd: Optional[str] = None,
          report: Optional[Dict[str, Any]] = None,
          outcome: Optional[Dict[str, Any]] = None,
          require_view: bool = False) -> Optional[str]:
    """Why the merge in *args* is refused, or None to let it run (also when the gate cannot
    read the PR: an unreadable PR is gh's to report, not the gate's to invent).

    *view* and *cwd* are for tests and embedded callers: a view is the ``gh pr merge`` JSON,
    and *cwd* is the checkout whose git object store can answer for the heads in it.

    *report*, when given, is filled with the card's structured detail when the refusal is
    ``missing admin approval`` (#674): the guard writes it on the drift inbox, so a refused
    `gh pr merge` posts the same kind of card a refused protected push does.

    *outcome*, when given, is filled on a passing gate with ``single_verifier`` (and who gave
    both verdicts) when one bot gave both halves, declared QA stand-in or sole verifier
    (#647, #541), so the merge line can say the PR had only one checker.

    *require_view* (#540) is for the local merge path: there is no ``gh pr merge`` that will
    report an unreadable PR itself, so an unreadable view refuses instead of passing.
    """
    if _off(env):
        return None
    target = pr_target(args)
    if target is None:
        return None
    number = target["number"]
    view_was_fetched = view is None
    if view is None:
        try:
            done = subprocess.run(
                [real_gh, "pr", "view", *([number] if number else []), *target["repo_args"],
                 "--json",
                 "headRefOid,baseRefOid,statusCheckRollup,comments,commits,files,url,number,"
                 "title,author,headRefName,isDraft,changedFiles"],
                capture_output=True, text=True, timeout=60, env=env, cwd=cwd)
            view = json.loads(done.stdout) if done.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            view = None
    if not isinstance(view, dict):
        if require_view:
            return (f"the merge gate cannot read pull request {number or 'this merge'}; "
                    "refusing until it can")
        if number and number.isdigit():
            return None            # gh reports an unreadable PR itself when the merge runs
        return ("the merge gate cannot tell which pull request this merges; "
                "run `gh pr merge <number>`")
    approvals = gov.load_approvals(env.get("SWARMLY_APPROVALS_FILE"))
    quarantined = load_quarantine_aliases(env.get("SWARMLY_QUARANTINE_FILE"))
    protected_paths = gov.parse_protected_paths_env(env.get("SWARMLY_PROTECTED_PATHS"))
    security_paths = gov.parse_protected_paths_env(env.get("SWARMLY_SECURITY_REVIEW_PATHS"))
    if security_paths is None:
        # An unset variable means the default list (#648 review): a guard whose caller does not
        # know the setting is not a reason to drop the requirement. Only an explicit ``[]``
        # turns it off.
        security_paths = list(gov.DEFAULT_SECURITY_REVIEW_PATHS)
    repo_arg = _repo_from_args(target["repo_args"])
    pr_num = int(number) if number and number.isdigit() else None
    docs_only: Optional[bool] = None
    if view_was_fetched:
        # #539 security review: gh pr view's files list stops at 100 and hides the old path of
        # a rename. Check the waiver against the paginated REST list and fail closed when it
        # cannot be read or disagrees with the PR's changed-file count.
        file_repo, file_num = _pr_identity(view, pr_repo=repo_arg, pr_number=pr_num)
        if not is_docs_only(view.get("files") or []):
            docs_only = False
        elif not file_repo or file_num is None:
            docs_only = False
        else:
            rest_files = _rest_pr_files(real_gh, file_repo, file_num, env, cwd)
            complete = _complete_rest_files(view, rest_files)
            docs_only = bool(complete) and is_docs_only(complete)
            if complete is not None:
                view = {**view, "files": complete}
    patches = reviewed_patches(view, cwd=cwd, env=env)
    head_full = str(view.get("headRefOid") or "")
    aliases = load_aliases(env)
    eligible = (eligibility_from_view(view, head_full, authors=_authors(view),
                                      aliases=aliases)
                or load_eligibility(env))
    single: Dict[str, Any] = {}
    missing = evaluate(
        view,
        alias=str(env.get("SWARMLY_ALIAS") or ""),
        approvals=approvals,
        quarantined=quarantined,
        protected_paths=protected_paths,
        pr_repo=repo_arg,
        pr_number=pr_num,
        patches=patches,
        eligible=eligible,
        single=single,
        security_paths=security_paths,
        docs_only=docs_only,
        aliases=aliases,
    )
    if report is not None:
        full_head = str(view.get("headRefOid") or "")
        hit = gov.matching_protected_paths(_pr_files(view), protected_paths)
        repo, num = _pr_identity(view, pr_repo=repo_arg, pr_number=pr_num)
        if hit and full_head and repo and not gov.has_approval(
                approvals, full_head, pr_repo=repo, pr_number=num):
            author = view.get("author") if isinstance(view.get("author"), dict) else {}
            report.update({
                "repo": repo, "number": int(num or 0), "head": full_head,
                "files": list(hit), "branch": str(view.get("headRefName") or ""),
                "title": str(view.get("title") or ""),
                "author": str(author.get("login") or ""),
            })
    if not missing:
        if outcome is not None:
            outcome.update(single)
        return None
    head = str(view.get("headRefOid") or "")[:7]
    said = (f"the merge gate is not met on head {head}: missing " + "; ".join(missing)
            + ". A verdict counts only in a comment that names this head.")
    if any(str(item).startswith("admin approval for") for item in missing):
        # The card carries the literal line, but the refusal is the only text a bot sees if
        # the button could not be delivered, so the fallback stays here too (#677).
        said += " Or ask the admin for `/approve`."
    return said


def pr_number_for_head(real_gh: str, head: str, env: Dict[str, str], *,
                       cwd: Optional[str] = None) -> Optional[int]:
    """The open PR whose head is exactly *head*, or None when that cannot be resolved (#540)."""
    sha = str(head or "").strip()
    if not sha:
        return None
    try:
        done = subprocess.run(
            [real_gh, "pr", "list", "--search", sha, "--state", "open",
             "--json", "number,headRefOid", "--limit", "50"],
            capture_output=True, text=True, timeout=60, env=env, cwd=cwd)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if done.returncode != 0:
        return None
    try:
        rows = json.loads(done.stdout or "[]")
    except ValueError:
        return None
    if not isinstance(rows, list):
        return None
    matches: List[int] = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        if str(row.get("headRefOid") or "").lower() != sha.lower():
            continue
        number = row.get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            return None
        matches.append(number)
    return matches[0] if len(matches) == 1 else None


def local_merge_check(real_gh: str, head: str, env: Dict[str, str], *,
                      cwd: Optional[str] = None,
                      report: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Why the local ``git merge --no-ff`` of *head* is refused, or None (#540).

    The gate runs on the permitted local merge path too: the PR of the merged head must
    resolve and read, and pass :func:`evaluate` on that head. A missing gh or an unreadable
    PR is a refusal, never a free pass; only the empty-remote first push never gets here.
    """
    if gate_off(env):
        return None
    sha = str(head or "").strip()
    number = pr_number_for_head(real_gh, sha, env, cwd=cwd)
    if number is None:
        short = sha[:7] if sha else "unknown"
        return ("the merge gate cannot resolve the pull request of the merged head "
                f"{short}; refusing the local merge until it can")
    return check(real_gh, ["pr", "merge", str(number)], dict(env), cwd=cwd,
                 report=report, require_view=True)
