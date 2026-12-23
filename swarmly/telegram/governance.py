"""Protected-path governance and admin approvals (``docs/design/stale-owed-governance-projects.md`` §1).

Stdlib only: ``guard.py`` imports this via ``merge_gate.py`` and ``push_checks.py`` under
``python -I -S``, so it must never depend on third-party packages or ``swarmly`` submodules.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

DEFAULT_PROTECTED_PATHS: Tuple[str, ...] = (
    "swarmly/telegram/roles/**",
    "AGENTS.md",
    "docs/ROLES.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    ".github/**",
)

#: Paths whose change needs a ``Security: pass`` as well as the normal review (#648, design
#: §6.1): the protected paths, the guard, the gate itself, auth/membership, the sandbox, the
#: tripwires, token handling and the pages that render them. Workflow changes (``.github/**``)
#: are the supply chain and come with the protected list. ``security.review_paths`` replaces
#: this list; an explicit empty list is the only off switch. It lives here, not in ``config.py``,
#: because the gate runs under ``python -I -S`` and can import only stdlib modules and its own
#: ``governance``.
DEFAULT_SECURITY_REVIEW_PATHS: Tuple[str, ...] = DEFAULT_PROTECTED_PATHS + (
    "swarmly/telegram/guard.py",
    "swarmly/telegram/push_checks.py",
    "swarmly/telegram/merge_gate.py",
    "swarmly/telegram/authority.py",
    "swarmly/telegram/membership.py",
    "swarmly/telegram/config.py",
    "swarmly/telegram/sandbox.py",
    "swarmly/telegram/honeytokens.py",
    "swarmly/telegram/redact.py",
    "swarmly/telegram/local_token.py",
    "swarmly/telegram/endpoint.py",
    "swarmly/telegram/audit.py",
    "swarmly/telegram/webui.py",
    "swarmly/telegram/desk/**",
    "swarmly/telegram/adapters/**",
)

_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_PR_REF_RE = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)$")


def norm_path(path: str) -> str:
    """Normalize a repository-relative path to POSIX forward slashes."""
    p = str(path or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _compile_glob(pattern: str) -> "re.Pattern[str]":
    pat = norm_path(pattern).lower()
    if pat.endswith("/"):
        pat += "**"
    parts: List[str] = ["^"]
    i = 0
    n = len(pat)
    while i < n:
        if pat[i:i + 3] == "**/":
            parts.append("(?:.+/)?")
            i += 3
        elif pat[i:i + 2] == "**":
            parts.append(".*")
            i += 2
        elif pat[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(pat[i]))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def matches_protected(path: str, patterns: Optional[Sequence[str]] = None) -> bool:
    """Whether *path* matches any glob in *patterns* (default :data:`DEFAULT_PROTECTED_PATHS`).

    Matching is case-insensitive (#932): both the pattern and the path are lower-cased.
    """
    active = DEFAULT_PROTECTED_PATHS if patterns is None else patterns
    normalized = norm_path(path).lower()
    if not normalized:
        return False
    for pat in active:
        if not str(pat or "").strip():
            continue
        if _compile_glob(str(pat)).match(normalized):
            return True
    return False


def matching_protected_paths(
    files: Sequence[str], patterns: Optional[Sequence[str]] = None,
) -> List[str]:
    """Deduplicated list of paths in *files* matching *patterns*, preserving order.

    Matching is case-insensitive (#932); the matched paths keep their original case.
    """
    active = DEFAULT_PROTECTED_PATHS if patterns is None else patterns
    if not active:
        return []
    compiled = [_compile_glob(str(p)) for p in active if str(p or "").strip()]
    if not compiled:
        return []
    seen = set()
    matched: List[str] = []
    for raw in files:
        norm = norm_path(raw)
        if not norm or norm in seen:
            continue
        if any(rx.match(norm.lower()) for rx in compiled):
            seen.add(norm)
            matched.append(norm)
    return matched


def parse_protected_paths_env(raw: Optional[str]) -> Optional[List[str]]:
    """Decode ``SWARMLY_PROTECTED_PATHS`` JSON list, or None when unset/invalid."""
    if raw is None or not str(raw).strip():
        return None
    try:
        loaded = json.loads(raw)
    except ValueError:
        return None
    if isinstance(loaded, list) and all(isinstance(p, str) for p in loaded):
        return [p.strip() for p in loaded if p.strip()]
    return None


def is_valid_sha(sha: str) -> bool:
    """Whether *sha* looks like a 7-to-40 hex commit SHA."""
    return bool(_SHA_RE.fullmatch(str(sha or "").strip()))


def sha_matches(approved_head: str, target_head: str) -> bool:
    """Whether two 7+ hex SHAs denote the same commit (prefix match in either direction)."""
    a = str(approved_head or "").strip().lower()
    b = str(target_head or "").strip().lower()
    if not _SHA_RE.fullmatch(a) or not _SHA_RE.fullmatch(b):
        return False
    return a.startswith(b) or b.startswith(a)


def parse_pr_ref(text: str) -> Optional[Tuple[str, int]]:
    """Parse ``owner/repo#N`` -> ``(repo, number)``, or None when invalid."""
    match = _PR_REF_RE.fullmatch(str(text or "").strip())
    if not match:
        return None
    number = int(match.group(2))
    if number <= 0:
        return None
    return match.group(1), number


def pr_key(repo: str, number: int) -> str:
    """Canonical lowercase key ``owner/repo#N`` for approval dicts."""
    return f"{str(repo).strip().lower()}#{int(number)}"


def approvals_file(config: Any) -> Optional[Path]:
    """``<state_dir>/approvals-<alias>.json`` when *config* has a configured state home, else None."""
    explicit_dir = getattr(getattr(config, "state", None), "dir", None)
    bus_repo = getattr(getattr(config, "bus", None), "repo", None) \
        or getattr(getattr(config, "fallback", None), "gitbus_root", None)
    if getattr(config, "source_path", None) is None and not explicit_dir and not bus_repo:
        return None
    from swarmly.telegram.poll import state_dir
    raw_alias = str(getattr(getattr(config, "identity", None), "alias", "") or "")
    alias = re.sub(r"[^a-z0-9_.-]+", "_", raw_alias.lower()).strip("._") or "agent"
    return state_dir(config) / f"approvals-{alias}.json"


def normalize_approvals(raw: Any) -> Dict[str, Dict[str, Any]]:
    """Coerce an ``approvals.json`` / ``governance/approvals`` payload into ``key -> entry``."""
    if not isinstance(raw, Mapping):
        return {}
    mapping = raw.get("approvals") if isinstance(raw.get("approvals"), Mapping) else raw
    out: Dict[str, Dict[str, Any]] = {}
    for key, val in mapping.items():
        if isinstance(val, Mapping) and val.get("head"):
            out[str(key).strip().lower()] = dict(val)
    return out


def load_approvals(path: Optional[Union[str, Path]]) -> Dict[str, Dict[str, Any]]:
    """Load approvals from ``<state.dir>/approvals.json``; empty dict if absent/invalid."""
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return normalize_approvals(data)


def save_approvals(
    path: Optional[Union[str, Path]], approvals: Mapping[str, Mapping[str, Any]],
) -> None:
    """Atomically write ``{"approvals": ...}`` to ``approvals.json``."""
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"approvals": {str(k).lower(): dict(v) for k, v in approvals.items()}}
    tmp = p.with_suffix(f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def has_approval(
    approvals: Any,
    head: str,
    *,
    pr_repo: str = "",
    pr_number: Optional[int] = None,
) -> bool:
    """Whether *approvals* grants an admin approval for *head* (and PR identity when known)."""
    if not approvals or not is_valid_sha(head):
        return False
    if isinstance(approvals, (list, tuple, set, frozenset)):
        return any(sha_matches(str(item), head) for item in approvals)
    if not isinstance(approvals, Mapping):
        return False
    entries = approvals.get("approvals") if isinstance(approvals.get("approvals"), Mapping) else approvals
    want_repo = str(pr_repo or "").strip().lower()
    for key, entry in entries.items():
        if isinstance(entry, str):
            if sha_matches(entry, head):
                return True
            continue
        if not isinstance(entry, Mapping):
            continue
        entry_head = str(entry.get("head") or "")
        if not sha_matches(entry_head, head):
            continue
        parsed_key = parse_pr_ref(str(key))
        entry_repo = str(entry.get("repo") or (parsed_key[0] if parsed_key else "")).strip().lower()
        entry_num_raw = entry.get("number") if entry.get("number") is not None else (
            parsed_key[1] if parsed_key else None)
        try:
            entry_num = int(entry_num_raw) if entry_num_raw is not None else None
        except (TypeError, ValueError):
            entry_num = None
        if want_repo and entry_repo and entry_repo != want_repo:
            continue
        if pr_number is not None and entry_num is not None and entry_num != int(pr_number):
            continue
        return True
    return False
