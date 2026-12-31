"""
Per-topic project routing and workspace management.

Maps Telegram forum topics to project repositories and checkouts.
"""

from __future__ import annotations

import os
import logging
import re
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from swarmly.telegram import role_rules
from swarmly.telegram.config import (AgentConfig, ProjectSettings, project_cwd_for,
                                     project_folder_name, stored_project_cwd)

logger = logging.getLogger("swarmly.telegram.projects")

#: Where per-topic working copies live, under the checkout they are made from.
WORKTREES_DIRNAME = ".swarmly-worktrees"
#: Where orphan topics keep their per-bot scratch folder: ``<cwd>/_scratch/topic-<id>``.
SCRATCH_DIRNAME = "_scratch"
#: Bounds on the scratch walk that decides staleness/dirtiness (#868): a tree deeper than
#: this many directory levels or with more entries than this is kept, never deleted.
SCRATCH_WALK_MAX_DEPTH = 6
SCRATCH_WALK_MAX_ENTRIES = 1000
#: Dependency/checkout internals skipped by the folder size walk (#868); the dirtiness walk
#: enters heavy dirs (bounded by the caps) so nested dirty checkouts are found (#877).
WALK_SKIP_DIRS = frozenset({"node_modules", ".venv", ".git"})
#: The keep reason reported when a scratch folder exceeds a walk bound (#868).
SCRATCH_WALK_LIMIT_REASON = "walk limit reached"
#: The keep reason reported when a scratch walk cannot read a folder (#877).
SCRATCH_READ_ERROR_REASON = "could not read folder"
_PLAIN_TOPIC_ID = re.compile(r"^[0-9]+$")
#: A project key is the record's path segment: never starts with a dot (``.``/``..``/
#: ``.hidden`` must never derive a checkout path, #844).
PROJECT_KEY_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")


def valid_project_key(key: Any) -> bool:
    """Whether *key* is a safe project record/path segment (#844)."""
    return isinstance(key, str) and bool(PROJECT_KEY_RE.fullmatch(key))


def orphan_scratch_dir(base_cwd: Union[str, Path], thread_id: Any, *,
                       chat_id: Optional[int] = None,
                       home_chat_id: Optional[int] = None) -> Optional[Path]:
    """``<base_cwd>/_scratch/topic-<id>`` for an orphan topic (#813 slice 6).

    ``None`` when *thread_id* is not a plain integer: a malformed id is never used as a
    path segment, so it cannot escape ``_scratch``. A topic in another chat gets
    ``topic-<chat>-<id>`` like the per-topic worktrees, so two chats' topic 12 are two
    folders.
    """
    if isinstance(thread_id, bool) or thread_id is None:
        return None
    text = str(thread_id)
    if not _PLAIN_TOPIC_ID.fullmatch(text):
        return None
    leaf = f"topic-{int(text)}"
    if chat_id is not None and home_chat_id is not None:
        try:
            if int(chat_id) != int(home_chat_id):
                leaf = f"topic-{int(chat_id)}-{int(text)}"
        except (TypeError, ValueError):
            pass
    return Path(base_cwd).expanduser().resolve() / SCRATCH_DIRNAME / leaf


#: The add command's short form and the two GitHub spellings it accepts (#606).
_REPO_TEXT = re.compile(r"^[\w.-]+/[\w.-]+$")
_GITHUB_URL = re.compile(r"^(?:https?://)?(?:www\.)?github\.com/(.+)$", re.I)
_GITHUB_SSH = re.compile(r"^(?:ssh://)?git@github\.com[:/](.+)$", re.I)


def repo_owner_name(value: Any) -> Optional[str]:
    """``owner/name`` from a shape ``/project new`` accepts, else ``None`` (#606).

    Accepts ``https://github.com/o/r`` (with ``.git``, a trailing slash, a query), the SSH
    form ``git@github.com:o/r.git`` (and ``ssh://``), and the short ``o/r``. A URL for another
    host is refused rather than guessed: the key and the checkout are for GitHub projects.
    """
    text = str(value or "").strip().strip("<>")
    if not text:
        return None
    from_url = False
    found = _GITHUB_SSH.match(text)
    if found:
        text, from_url = found.group(1), True
    else:
        found = _GITHUB_URL.match(text)
        if found:
            text, from_url = found.group(1), True
        elif "://" in text or "@" in text or ":" in text:
            return None
    if from_url:
        text = text.split("?", 1)[0].split("#", 1)[0]   # ?tab=readme, #readme
    text = text.rstrip("/")
    if text.lower().endswith(".git"):
        text = text[:-4]
    parts = [part for part in text.split("/") if part]
    if len(parts) != 2:
        return None
    repo = f"{parts[0]}/{parts[1]}"
    return repo if _REPO_TEXT.fullmatch(repo) else None


def project_key_for(repo: str) -> str:
    """A project key from the repo name: lower-case ``[a-z0-9-]``, never empty (#606)."""
    name = str(repo or "").strip().rstrip("/").split("/")[-1]
    key = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")
    key = re.sub(r"-{2,}", "-", key)
    return key or "project"


def repo_readable(repo: str, *, token_env: str = "GH_TOKEN",
                  login: str = "") -> Optional[str]:
    """``None`` when the swarm's GitHub token can read *repo*, else a one-line reason (#606).

    A 404 is what an admin sees most (a private repo the bot was never added to), so the
    reason names the account whose token answered: the fix is one invite, not a guess.
    """
    from swarmly.github.client import GitHubClient
    ok, why = GitHubClient(token_env=token_env or "GH_TOKEN").repo_readable(repo)
    if ok:
        return None
    who = f"the GitHub token for @{login}" if login else "the swarm's GitHub token"
    if why == "not-found":
        return (f"GitHub answers 404 for {repo}: {who} cannot read it. Add that account "
                f"to the repo, or check the URL.")
    return f"GitHub could not check {repo}: {why}"


def topic_worktree_path(base_cwd: Union[str, Path], name: str) -> Path:
    """One topic's working copy: ``<base_cwd>/.swarmly-worktrees/<name>``."""
    return Path(base_cwd).expanduser().resolve() / WORKTREES_DIRNAME / name


#: Runs one git command in a folder: ``git(path, *args, timeout=...) -> (code, output)``.
GitRunner = Callable[..., Tuple[int, str]]


def _ensure_git_exclude(base_cwd: Path, git: Optional[GitRunner] = None) -> None:
    """Ensure ``.swarmly-worktrees/`` is listed in the repository's local exclude file,
    never in tracked ``.gitignore``.

    With ``git`` (a sandboxed agent's checkout) the host writes only a plain
    ``.git/info/exclude``: the agent can plant links in its ``.git``, and the host user must
    not be led to write through one."""
    if git is not None:
        exclude_file = base_cwd / ".git" / "info" / "exclude"
        try:
            if any(part.is_symlink() for part in (base_cwd / ".git", exclude_file.parent,
                                                  exclude_file)) \
                    or not (base_cwd / ".git").is_dir():
                return
            existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
            if ".swarmly-worktrees/" not in [line.strip() for line in existing.splitlines()]:
                exclude_file.parent.mkdir(parents=True, exist_ok=True)
                flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                with os.fdopen(os.open(exclude_file, flags, 0o644), "a",
                               encoding="utf-8") as handle:
                    if existing and not existing.endswith("\n"):
                        handle.write("\n")
                    handle.write(".swarmly-worktrees/\n")
        except OSError as exc:
            logger.warning("could not add .swarmly-worktrees/ to git exclude in %s: %s",
                           base_cwd, exc)
        return
    try:
        res = subprocess.run(
            ["git", "-C", str(base_cwd), "rev-parse", "--git-path", "info/exclude"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            exclude_file = Path(res.stdout.strip())
            if not exclude_file.is_absolute():
                exclude_file = base_cwd / exclude_file
        else:
            exclude_file = base_cwd / ".git" / "info" / "exclude"

        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
        lines = [line.strip() for line in existing.splitlines()]
        if ".swarmly-worktrees/" not in lines and ".swarmly-worktrees" not in lines:
            with open(exclude_file, "a", encoding="utf-8") as handle:
                if existing and not existing.endswith("\n"):
                    handle.write("\n")
                handle.write(".swarmly-worktrees/\n")
    except Exception as exc:
        logger.warning("could not add .swarmly-worktrees/ to git exclude in %s: %s", base_cwd, exc)


def ensure_topic_worktree(base_cwd: Union[str, Path], name: str, *,
                          create: bool = True, git: Optional[GitRunner] = None
                          ) -> Optional[Path]:
    """One topic's own working copy of ``base_cwd`` (#486).

    ``<base_cwd>/.swarmly-worktrees/<name>``, created on first use: a fetch, then
    a detached worktree of ``origin/HEAD`` (falling back to ``HEAD``), with
    ``.swarmly-worktrees/`` added to ``.git/info/exclude`` rather than the tracked
    ``.gitignore``. ``create=False`` only names the folder (for /status and /where): no
    fetch, no worktree.

    ``git`` runs the git commands somewhere else: a sandboxed agent's container, where the
    checkout's own hooks and config can do no more than the agent already can, and where the
    worktree's link to its repository is a path the container can follow.

    Returns ``None`` when the copy cannot be made. The caller then knows ``base_cwd`` is
    shared: a turn there must run **alone** (the shared lock), never beside another turn.
    """
    base = Path(base_cwd).expanduser().resolve()
    target = topic_worktree_path(base, name)
    if target.exists() or not create:
        return target
    if not (base / ".git").exists():
        return None
    _ensure_git_exclude(base, git)
    if git is not None:
        return _sandboxed_worktree(base, target, name, git)
    try:
        subprocess.run(
            ["git", "-C", str(base), "fetch", "origin"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        res = subprocess.run(
            ["git", "-C", str(base), "worktree", "add", str(target), "origin/HEAD", "--detach"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if res.returncode != 0:
            res = subprocess.run(
                ["git", "-C", str(base), "worktree", "add", str(target), "HEAD", "--detach"],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        if res.returncode == 0 and target.exists():
            return target
        logger.warning(
            "worktree add failed in %s for %s: %s (a turn there must run alone in %s)",
            base,
            name,
            res.stderr.strip() or res.stdout.strip(),
            base,
        )
    except Exception as exc:                                  # noqa: BLE001 - no copy, not no turn
        logger.warning(
            "failed to create worktree for %s in %s: %s (a turn there must run alone "
            "in %s)",
            name,
            base,
            exc,
            base,
        )
    return None


def _sandboxed_worktree(base: Path, target: Path, name: str, git: GitRunner) -> Optional[Path]:
    """The worktree made inside the agent's container (see :func:`ensure_topic_worktree`)."""
    relative = f"{WORKTREES_DIRNAME}/{name}"
    git(str(base), "fetch", "origin", timeout=30)
    code, out = git(str(base), "worktree", "add", relative, "origin/HEAD", "--detach",
                    timeout=30)
    if code != 0:
        code, out = git(str(base), "worktree", "add", relative, "HEAD", "--detach", timeout=30)
    if code == 0 and target.exists():
        return target
    logger.warning("worktree add (in the sandbox) failed in %s for %s: %s (a turn there must "
                   "run alone in %s)", base, name, out.strip()[:300], base)
    return None


#: Windows ``FILE_ATTRIBUTE_REPARSE_POINT``. On Python 3.11 a directory junction has this
#: bit but ``Path.is_symlink()`` is False and ``is_dir(follow_symlinks=False)`` is True, so
#: checking only ``is_symlink()`` would follow a junction and delete outside the tree (#830).
_REPARSE_POINT = 0x400


def _stat_is_link(st: Any) -> bool:
    """Whether an lstat result is a symlink, junction, or another Windows reparse point."""
    try:
        mode = int(getattr(st, "st_mode", 0) or 0)
    except (TypeError, ValueError):
        mode = 0
    if stat.S_ISLNK(mode):
        return True
    try:
        attrs = int(getattr(st, "st_file_attributes", 0) or 0)
    except (TypeError, ValueError):
        attrs = 0
    return bool(attrs & _REPARSE_POINT)


def _is_link(path_or_entry: Union[str, Path, "os.DirEntry[str]"]) -> bool:
    """True for a symlink, junction or reparse point, without following it."""
    isjunction = getattr(os.path, "isjunction", None)
    if callable(isjunction):
        try:
            if isjunction(path_or_entry):
                return True
        except (OSError, TypeError, ValueError):
            pass
    try:
        if isinstance(path_or_entry, os.DirEntry):
            st = path_or_entry.stat(follow_symlinks=False)
        else:
            st = os.lstat(path_or_entry)
    except OSError:
        return False
    return _stat_is_link(st)


def _unlink_link(path: Path) -> None:
    """Remove a link itself, never its target (``rmdir`` for a Windows directory junction)."""
    try:
        os.unlink(path)
    except OSError:
        os.rmdir(path)


def _unlink_file(path: Path) -> None:
    """Delete a file, clearing a Windows read-only bit (git object files carry it)."""
    try:
        os.unlink(path)
    except PermissionError:
        if os.name != "nt":
            raise
        os.chmod(path, stat.S_IWRITE)
        os.unlink(path)


def _rmdir_force(path: Path) -> None:
    """Remove an empty directory, clearing a Windows read-only bit on the folder."""
    try:
        os.rmdir(path)
    except PermissionError:
        if os.name != "nt":
            raise
        os.chmod(path, stat.S_IWRITE)
        os.rmdir(path)


def folder_size(path: Union[str, Path], *,
                max_depth: int = SCRATCH_WALK_MAX_DEPTH,
                max_entries: int = SCRATCH_WALK_MAX_ENTRIES) -> int:
    """Total bytes under *path*, never following symlinks or Windows junctions.

    The walk is bounded (#868): it skips heavy dependency/checkout internals and stops at
    ``max_depth``/``max_entries``, returning what it counted so far rather than scanning a
    huge tree (a size listing never needs an exact byte count).
    """
    total = 0
    seen = 0
    stack: List[Tuple[Path, int]] = [(Path(path), 0)]
    while stack:
        current, depth = stack.pop()
        try:
            raw = os.scandir(current)
        except OSError:
            continue
        try:
            for entry in raw:
                seen += 1
                if seen > max_entries:
                    return total
                if entry.name in WALK_SKIP_DIRS:
                    continue
                try:
                    if _is_link(entry):
                        total += entry.stat(follow_symlinks=False).st_size
                    elif entry.is_dir(follow_symlinks=False):
                        if depth + 1 <= max_depth:
                            stack.append((Path(entry.path), depth + 1))
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
        except OSError:
            continue
        finally:
            try:
                raw.close()
            except OSError:
                pass
    return total


def remove_tree_no_follow(path: Union[str, Path], root: Union[str, Path]) -> None:
    """Remove *path* under *root* without following any symlink or Windows junction.

    A link *path* itself is refused, not unlinked; links *inside* the tree are unlinked
    (junctions removed with rmdir), never followed. *path* must be a direct child of *root*
    and *root* must be a real directory, so a linked `_scratch` or `topic-*` can never
    delete elsewhere.
    """
    target = Path(path)
    base = Path(root)
    if _is_link(base):
        raise OSError(f"refusing to remove through symlinked root {base}")
    base_resolved = base.resolve()
    if _is_link(target):
        raise OSError(f"refusing to follow symlink {target}")
    if not target.exists():
        return
    if target.resolve().parent != base_resolved:
        raise OSError(f"refusing to remove outside {base_resolved}: {target}")
    if not target.is_dir():
        raise OSError(f"not a directory: {target}")

    def _remove(folder: Path) -> None:
        with os.scandir(folder) as entries:
            for entry in entries:
                child = Path(entry.path)
                if _is_link(entry):
                    _unlink_link(child)
                elif entry.is_dir(follow_symlinks=False):
                    _remove(child)
                else:
                    _unlink_file(child)
        _rmdir_force(folder)

    _remove(target)


def _run_git_folder(path: Union[str, Path], *args: str,
                    git: Optional["GitRunner"] = None,
                    timeout: float = 30.0) -> Tuple[int, str]:
    if git is not None:
        try:
            return git(str(path), *args)
        except Exception as exc:                       # noqa: BLE001 - caller keeps the folder
            return 1, str(exc)
    try:
        res = subprocess.run(
            ["git", "-C", str(path), *args], capture_output=True, text=True,
            check=False, timeout=timeout,
        )
        return res.returncode, (res.stdout or "") + (res.stderr or "")
    except Exception as exc:                           # noqa: BLE001 - caller keeps the folder
        return 1, str(exc)


def _git_folder_problem(path: Union[str, Path], *,
                        git: Optional["GitRunner"] = None,
                        unpushed: bool) -> str:
    """A reason to keep a git folder (``"uncommitted changes"``/``"unpushed commits"``), or ``""``."""
    folder = Path(path)
    dot_git = folder / ".git"
    if _is_link(dot_git):
        return "uncommitted changes"                   # never follow a linked .git
    if not dot_git.exists():
        return ""
    # The repo may be written by an agent: its .git/config must not run a hook/fsmonitor.
    code, out = _run_git_folder(
        folder, "-c", "core.fsmonitor=false", "status", "--porcelain", git=git)
    if code != 0 or out.strip():
        return "uncommitted changes"
    if unpushed:
        code, out = _run_git_folder(
            folder, "-c", "core.fsmonitor=false",
            "rev-list", "--count", "--all", "--not", "--remotes", git=git)
        try:
            count = int(out.strip().splitlines()[-1]) if code == 0 and out.strip() else 0
        except (IndexError, ValueError):
            count = 1
        if code != 0 or count > 0:
            return "unpushed commits"
    return ""


def _nested_git_problem(folder: Path, *,
                        git: Optional["GitRunner"], unpushed: bool,
                        max_depth: int = SCRATCH_WALK_MAX_DEPTH,
                        max_entries: int = SCRATCH_WALK_MAX_ENTRIES) -> str:
    """A nested checkout with work to lose, as ``"<reason> in <relative path>"``.

    Bounded (#868): ``.git`` internals are skipped, heavy dependency dirs are entered so a
    checkout under e.g. ``.venv/src`` is inspected, and a tree over the depth/entry cap
    returns :data:`SCRATCH_WALK_LIMIT_REASON` so the folder is kept, never treated as clean.
    An unreadable folder returns :data:`SCRATCH_READ_ERROR_REASON` (unknown -> keep, #877).
    """
    stack: List[Tuple[Path, str, int]] = [(folder, "", 0)]
    seen = 0
    while stack:
        current, rel, depth = stack.pop()
        try:
            raw = os.scandir(current)
        except OSError:
            return SCRATCH_READ_ERROR_REASON
        try:
            try:
                for entry in raw:
                    seen += 1
                    if seen > max_entries:
                        return SCRATCH_WALK_LIMIT_REASON
                    if entry.name == ".git" or _is_link(entry):
                        continue
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        return SCRATCH_READ_ERROR_REASON
                    if not is_dir:
                        continue
                    if depth + 1 > max_depth:
                        return SCRATCH_WALK_LIMIT_REASON
                    child = Path(entry.path)
                    child_rel = f"{rel}/{entry.name}" if rel else entry.name
                    child_git = child / ".git"
                    if _is_link(child_git) or child_git.exists():
                        trouble = _git_folder_problem(child, git=git, unpushed=unpushed)
                        if trouble:
                            return f"{trouble} in {child_rel}"
                    stack.append((child, child_rel, depth + 1))
            except OSError:
                return SCRATCH_READ_ERROR_REASON
        finally:
            try:
                raw.close()
            except OSError:
                pass
    return ""


def scratch_folder_problem(path: Union[str, Path],
                           git: Optional["GitRunner"] = None) -> str:
    """Why an orphan scratch folder must be kept, or ``""`` when it is clean.

    Agents often clone *into* their scratch folder, so nested git checkouts are inspected
    too: uncommitted or unpushed work anywhere in the tree keeps the whole folder (#830).
    """
    folder = Path(path)
    trouble = _git_folder_problem(folder, git=git, unpushed=True)
    if trouble:
        return trouble
    return _nested_git_problem(folder, git=git, unpushed=True)


def worktree_folder_problem(path: Union[str, Path],
                            git: Optional["GitRunner"] = None) -> str:
    """Why a project topic worktree must be kept, or ``""`` when it is clean."""
    return _git_folder_problem(path, git=git, unpushed=False)


def remove_worktree_folder(base_cwd: Union[str, Path], path: Union[str, Path],
                           git: Optional["GitRunner"] = None) -> Tuple[bool, str]:
    """Remove one clean worktree with ``git worktree remove``; return (removed, reason)."""
    base = Path(base_cwd).expanduser()
    target = Path(path).expanduser()
    if _is_link(target):
        return False, "symlink not followed"
    if not target.exists():
        return True, ""
    root = base / WORKTREES_DIRNAME
    if _is_link(root):
        return False, "symlink not followed"
    if target.resolve().parent != root.resolve():
        return False, "outside the worktrees folder"
    trouble = worktree_folder_problem(target, git=git)
    if trouble:
        return False, trouble
    code, out = _run_git_folder(base, "worktree", "remove", str(target), git=git)
    if code != 0:
        text = out.strip().splitlines()[-1] if out.strip() else "git worktree remove failed"
        return False, text[:200]
    if target.exists():
        # git reported success but left the folder (or a fake runner did): remove the clean
        # tree safely without following symlinks.
        try:
            remove_tree_no_follow(target, root)
        except OSError as exc:
            return False, str(exc) or "worktree folder still present"
    return True, ""


_CLONE_LOCK = threading.Lock()


def parse_store_topics(raw: Any) -> List[Tuple[Optional[int], int]]:
    """Parse ``topics`` from a store ``project/<key>`` record into ``(chat_id|None, thread_id)``."""
    if not isinstance(raw, list):
        return []
    out: List[Tuple[Optional[int], int]] = []
    seen = set()
    for item in raw:
        cid: Optional[int] = None
        tid: Optional[int] = None
        if isinstance(item, int) and not isinstance(item, bool):
            tid = item
        elif isinstance(item, str):
            text = item.strip()
            if "/" in text:
                p0, p1 = text.split("/", 1)
                try:
                    cid = int(p0.strip())
                    tid = int(p1.strip())
                except ValueError:
                    continue
            else:
                try:
                    tid = int(text)
                except ValueError:
                    continue
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            try:
                cid = int(item[0]) if item[0] is not None else None
                tid = int(item[1])
            except (TypeError, ValueError):
                continue
        if tid is None or tid <= 0:
            continue
        pair = (cid, tid)
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
    return out


def format_store_topics(
    topics: Sequence[Tuple[Optional[int], int]],
    home_chat_id: Optional[int] = None,
) -> List[Union[int, str]]:
    """Serialize ``(chat_id|None, thread_id)`` entries for a store ``project/<key>`` record."""
    out: List[Union[int, str]] = []
    seen = set()
    for cid, tid in topics:
        tid_int = int(tid)
        if tid_int <= 0:
            continue
        if cid is None or (home_chat_id is not None and int(cid) == int(home_chat_id)):
            val: Union[int, str] = tid_int
        else:
            val = f"{int(cid)}/{tid_int}"
        if val not in seen:
            seen.add(val)
            out.append(val)
    return out


def normalize_topic_pair(
    chat_id: Optional[int], thread_id: int, home_chat_id: Optional[int] = None,
) -> Tuple[Optional[int], int]:
    """The canonical key for a per-topic roster: home-group chat is ``None``."""
    cid = None
    if chat_id is not None and not (
            home_chat_id is not None and int(chat_id) == int(home_chat_id)):
        cid = int(chat_id)
    return cid, int(thread_id)


def parse_topic_members(
    raw: Any, home_chat_id: Optional[int] = None,
) -> Dict[Tuple[Optional[int], int], Dict[str, Dict[str, List[str]]]]:
    """Parse ``topic_members`` from a ``project/<key>`` record.

    Keys use the same shape as ``topics`` (``50`` or ``<chat>/<thread>``). A key present
    with an empty mapping is a topic with **no agents**, distinct from a missing key (a
    topic that has not had its roster copied yet, which falls back to the project's members).
    """
    if not isinstance(raw, Mapping):
        return {}
    out: Dict[Tuple[Optional[int], int], Dict[str, Dict[str, List[str]]]] = {}
    for key, value in raw.items():
        pairs = parse_store_topics([key])
        if not pairs or not isinstance(value, Mapping):
            continue
        pair = normalize_topic_pair(pairs[0][0], pairs[0][1], home_chat_id)
        out[pair] = project_members({"members": value})
    return out


def format_topic_members(
    mapping: Any, home_chat_id: Optional[int] = None,
) -> Dict[str, Dict[str, Dict[str, List[str]]]]:
    """Serialize per-topic rosters for a store ``project/<key>`` record."""
    out: Dict[str, Dict[str, Dict[str, List[str]]]] = {}
    if not isinstance(mapping, Mapping):
        return out
    for pair, members in mapping.items():
        try:
            cid, tid = pair
            pair = normalize_topic_pair(cid, int(tid), home_chat_id)
        except (TypeError, ValueError):
            continue
        if pair[1] <= 0:
            continue
        key = str(pair[1]) if pair[0] is None else f"{pair[0]}/{pair[1]}"
        out[key] = project_members({"members": members})
    return out


def topic_members_for(
    project: Any, chat_id: int, thread_id: Optional[int],
    home_chat_id: Optional[int] = None,
) -> Optional[Dict[str, Dict[str, List[str]]]]:
    """A topic's own agent roster, or None when it was never copied (use project members).

    An empty dict is a real answer: copied from a project with no agents, it means nobody.
    """
    if thread_id is None:
        return None
    mapping = getattr(project, "topic_members", None)
    if not isinstance(mapping, Mapping) or not mapping:
        return None
    pair = normalize_topic_pair(chat_id, thread_id, home_chat_id)
    if pair in mapping:
        return project_members({"members": mapping[pair]})
    return None


def project_to_record(
    project: ProjectSettings,
    *,
    updated_by: str,
    updated_at: str,
    home_chat_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Convert a :class:`ProjectSettings` into a ``project/<key>`` store payload.

    §5.1 record v2: ``state`` is the record's word and ``enabled`` is written beside it for
    one release, so an older reader still understands the record. ``members`` keeps its
    order (coordinator succession).
    """
    state = project_state(project)
    return {
        "repo": str(project.repo or "").strip(),
        "topics": format_store_topics(project.topics, home_chat_id),
        "state": state,
        "enabled": state == "active",
        "members": project_members(None, getattr(project, "members", None)),
        "worktrees": bool(project.worktrees),
        "reply_chars": project.reply_chars,
        **({"topic_members": format_topic_members(
            getattr(project, "topic_members", None), home_chat_id)}
           if getattr(project, "topic_members", None) else {}),
        "monitoring": project_monitoring(project),
        "home_coordination": project_home_coordination(project),
        "clean_names": project_clean_names(project),
        "placement_guard": project_placement_guard(project),
        "home_placement": project_home_placement(project),
        "speaker_icons": project_speaker_icons(project),
        "approval_queue": project_approval_queue(project),
        "home_topic": project_home_topic(project),
        "archive_closed_hours": project_archive_closed_hours(project),
        "archive_inactive_days": project_archive_inactive_days(project),
        "effort_max": project_effort_max(project),
        "rules": project_rules(project),
        "updated_by": str(updated_by or "").strip(),
        "updated_at": str(updated_at or "").strip(),
    }


def project_monitoring(record: Any, default: bool = True) -> bool:
    """``monitoring`` off a project record / project, defaulting **on** (#827 / #531)."""
    raw = record.get("monitoring") if isinstance(record, Mapping) else getattr(
        record, "monitoring", None)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    word = str(raw).strip().lower()
    if word in ("off", "false", "no", "0", "disabled"):
        return False
    if word in ("on", "true", "yes", "1", "enabled"):
        return True
    return default


def project_home_coordination(record: Any, default: bool = False) -> bool:
    """``home_coordination`` off a project record / project, defaulting **off** (#978)."""
    raw = record.get("home_coordination") if isinstance(record, Mapping) else getattr(
        record, "home_coordination", None)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    word = str(raw).strip().lower()
    if word in ("off", "false", "no", "0", "disabled"):
        return False
    if word in ("on", "true", "yes", "1", "enabled"):
        return True
    return default


def project_clean_names(record: Any, default: bool = True) -> bool:
    """Whether written bot names are cleaned before storage in this project (#1096).

    On by default: turning it off restores the old raw-name behaviour for one project.
    """
    raw = record.get("clean_names") if isinstance(record, Mapping) else getattr(
        record, "clean_names", None)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    word = str(raw).strip().lower()
    if word in ("off", "false", "no", "0", "disabled"):
        return False
    if word in ("on", "true", "yes", "1", "enabled"):
        return True
    return default




_PLACEMENT_GUARD_FIELDS = ("placement_guard",)


def project_placement_guard(record: Any, default: bool = True) -> bool:
    """Whether item messages are placed by repository and checked before sending (#1097).

    On by default; ``placement_guard`` is the one written field.
    """
    if isinstance(record, Mapping):
        raw = record.get("placement_guard")
    else:
        raw = getattr(record, "placement_guard", None)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    word = str(raw).strip().lower()
    if word in ("off", "false", "no", "0", "disabled"):
        return False
    if word in ("on", "true", "yes", "1", "enabled"):
        return True
    return default


def project_home_placement(record: Any, default: bool = True) -> bool:
    """``home_placement`` off a project record / project, defaulting **on** (#1095)."""
    raw = record.get("home_placement") if isinstance(record, Mapping) else getattr(
        record, "home_placement", None)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    word = str(raw).strip().lower()
    if word in ("off", "false", "no", "0", "disabled"):
        return False
    if word in ("on", "true", "yes", "1", "enabled"):
        return True
    return default


def project_speaker_icons(record: Any, default: bool = True) -> bool:
    """Whether transport messages carry the fixed speaker/severity icons (#1098).

    On by default; turning it off per project restores the old raw message formats and
    leaves transport notices in the catch-up again.
    """
    raw = record.get("speaker_icons") if isinstance(record, Mapping) else getattr(
        record, "speaker_icons", None)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    word = str(raw).strip().lower()
    if word in ("off", "false", "no", "0", "disabled"):
        return False
    if word in ("on", "true", "yes", "1", "enabled"):
        return True
    return default


def project_approval_queue(record: Any, default: bool = True) -> bool:
    """Whether the shared approval request queue is on for this project (#1091).

    On by default: the transport creates one request per PR and head in the shared store,
    queues and confirms its card, and reports readiness. Turning it off restores the older
    per-bot card file and immediate post behaviour for this project.
    """
    raw = record.get("approval_queue") if isinstance(record, Mapping) else getattr(
        record, "approval_queue", None)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    word = str(raw).strip().lower()
    if word in ("off", "false", "no", "0", "disabled"):
        return False
    if word in ("on", "true", "yes", "1", "enabled"):
        return True
    return default


def project_rules(record: Any) -> str:
    """The admin's rules for the project (#984); "" by default, up to 2,000 characters.

    A value over the cap is ignored on read as well as refused on write (#984 security).
    """
    from swarmly.telegram.project_memory import RULES_MAX_CHARS
    raw = record.get("rules") if isinstance(record, Mapping) else getattr(record, "rules", "")
    if not isinstance(raw, str) or len(raw) > RULES_MAX_CHARS:
        return ""
    return raw


EFFORT_MAX_LEVELS = ("low", "medium", "high", "xhigh", "max")


def project_effort_max(record: Any) -> str:
    """#1070: the admin's maximum assignment effort for a project; "" when unset/invalid."""
    raw = record.get("effort_max") if isinstance(record, Mapping) else getattr(
        record, "effort_max", "")
    level = str(raw or "").strip().lower()
    return level if level in EFFORT_MAX_LEVELS else ""


def normalize_effort_max(raw: Any) -> Tuple[str, str]:
    """``(level_or_empty, problem)`` for a command/dashboard value; clear = empty."""
    text = str(raw or "").strip().lower()
    if text in ("", "clear", "unset", "default"):
        return "", ""
    if text not in EFFORT_MAX_LEVELS:
        return "", (f"max effort must be one of {', '.join(EFFORT_MAX_LEVELS)} "
                    f"(got {text!r})")
    return text, ""


def project_home_topic(record: Any) -> Optional[int]:
    """The project's home-topic thread id from a record/project, or None."""
    raw = record.get("home_topic") if isinstance(record, Mapping) else getattr(
        record, "home_topic", None)
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    pairs = parse_store_topics([raw])
    if pairs and pairs[0][1] > 0:
        return int(pairs[0][1])
    return None


#: #1021 proposed defaults for topic archiving (admin-changeable project settings).
DEFAULT_ARCHIVE_CLOSED_HOURS = 24.0
DEFAULT_ARCHIVE_INACTIVE_DAYS = 7.0
MAX_ARCHIVE_CLOSED_HOURS = 24.0 * 365 * 5
MAX_ARCHIVE_INACTIVE_DAYS = 365.0 * 5


def _archive_number(record: Any, field: str, default: float, maximum: float) -> float:
    raw = record.get(field) if isinstance(record, Mapping) else getattr(record, field, None)
    if raw is None or raw == "":
        return float(default)
    if isinstance(raw, bool):
        return float(default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(default)
    if value != value or value < 0 or value > maximum:
        return float(default)
    return value


def project_archive_closed_hours(record: Any) -> float:
    """Hours of quiet after all linked work is done before a topic is closed-eligible."""
    return _archive_number(record, "archive_closed_hours",
                           DEFAULT_ARCHIVE_CLOSED_HOURS, MAX_ARCHIVE_CLOSED_HOURS)


def project_archive_inactive_days(record: Any) -> float:
    """Days of quiet with no linked work before a topic is inactive-eligible."""
    return _archive_number(record, "archive_inactive_days",
                           DEFAULT_ARCHIVE_INACTIVE_DAYS, MAX_ARCHIVE_INACTIVE_DAYS)


def archive_after_problem(raw: str) -> str:
    """Why a typed ``<closed-hours> <inactive-days>`` value is invalid, or ''."""
    words = str(raw or "").split()
    if len(words) != 2:
        return "Usage: /project archive-after <key> <closed-hours> <inactive-days>"
    try:
        hours, days = float(words[0]), float(words[1])
    except ValueError:
        return "Both waiting times must be numbers."
    if hours != hours or days != days or hours < 0 or days < 0:
        return "Both waiting times must be 0 or more."
    if hours > MAX_ARCHIVE_CLOSED_HOURS or days > MAX_ARCHIVE_INACTIVE_DAYS:
        return "Those waiting times are too large."
    return ""


def project_fallback_topic(project: Any,
                           home_chat_id: Optional[int]) -> Optional[Tuple[int, int]]:
    """Where an event for *project* goes when no topic links its item (#886).

    The project's home topic; else its own topic when it has exactly one; else None (the
    caller falls back to General). Only this project's own topics are ever returned.
    """
    home_thread = project_home_topic(project)
    if home_thread is not None and home_chat_id is not None:
        return int(home_chat_id), int(home_thread)
    topics = list(getattr(project, "topics", None) or [])
    if len(topics) != 1:
        return None
    entry_chat, entry_thread = topics[0]
    if entry_thread is None:
        return None
    chat = entry_chat if entry_chat is not None else home_chat_id
    if chat is None:
        return None
    return int(chat), int(entry_thread)


def project_state(project: Any) -> str:
    """The effective state of one :class:`ProjectSettings`.

    A valid ``state`` is the record's word; without one the state derives from ``enabled``
    (active or paused), which is exactly what a record older than §5.1 carries.
    """
    raw = str(getattr(project, "state", "") or "").strip().lower()
    if raw in PROJECT_STATES:
        return raw
    return "active" if getattr(project, "enabled", True) else "paused"


def project_members(record: Any = None, fallback: Any = None) -> Dict[str, Dict[str, List[str]]]:
    """``members`` off a record (or *fallback*), normalized: alias -> ``{"roles": [...]}``.

    Malformed entries are dropped rather than raised: a store record is written by peers,
    and one bad member must not take the whole project's routing down. Order is kept.
    """
    raw = record.get("members") if isinstance(record, Mapping) else None
    if not isinstance(raw, Mapping):
        raw = fallback if isinstance(fallback, Mapping) else None
    if not isinstance(raw, Mapping):
        return {}
    out: Dict[str, Dict[str, List[str]]] = {}
    for alias, spec in raw.items():
        name = str(alias or "").strip().lstrip("@")
        roles = spec.get("roles") if isinstance(spec, Mapping) else None
        if isinstance(roles, str):
            roles = [roles]
        if not name or not isinstance(roles, list):
            continue
        clean = [str(role).strip() for role in roles
                 if isinstance(role, str) and str(role).strip()]
        if clean:
            out[name] = {"roles": clean}
    return out


def _merge_member_roles(existing: List[str], incoming: List[str]) -> List[str]:
    """Combine two spellings' roles, keeping the result within the role table (§6.3).

    Only ``coordinator`` + ``developer`` is forbidden. If a merge would hold both on one bot,
    the coordinator role wins (a project needs one) and the developer role is dropped. Returns
    a list in first-seen order without duplicates.
    """
    merged = list(existing)
    for role in incoming:
        if any(str(seen).lower() == str(role).lower() for seen in merged):
            continue
        trial = merged + [role]
        if role_rules.check_roles(trial) is None:
            merged = trial
            continue
        if str(role).strip().lower() == "coordinator":
            merged = [seen for seen in merged
                      if str(seen).strip().lower() != "developer"] + [role]
    return merged


def resolve_member_names(members: Any, config: Any) -> Dict[str, Dict[str, List[str]]]:
    """Member map with every name resolved to the bot's canonical alias (#938).

    A record written before #938 can hold a bot's Telegram username (``Claude_obot``) where
    the lease and role checks compare aliases (``Claudebot``). Names the config does not
    recognize, and configs without a resolver, pass through unchanged; two spellings of one
    bot merge into its first position, with a coordinator/dev pair resolved by keeping the
    coordinator role (§6.3) rather than producing the forbidden combination.
    """
    if not isinstance(members, Mapping):
        return {}
    resolve = getattr(config, "bot_alias_for", None)
    out: Dict[str, Dict[str, List[str]]] = {}
    for name, spec in members.items():
        text = str(name or "").strip()
        if not text or not text.lstrip("@"):
            continue
        alias = resolve(text) if callable(resolve) else None
        canonical = str(alias if alias is not None else text).strip().lstrip("@")
        roles = [str(role).strip() for role in ((spec or {}).get("roles") or [])
                 if str(role).strip()] if isinstance(spec, Mapping) else []
        if canonical in out:
            before = list(out[canonical]["roles"])
            merged = _merge_member_roles(before, roles)
            if len(merged) < len({str(role).lower() for role in [*before, *roles]}):
                logger.warning(
                    "projects: merging spellings of %s would combine coordinator and "
                    "developer; keeping a valid role set", canonical)
            out[canonical]["roles"] = merged
        else:
            out[canonical] = {"roles": roles}
    return out


def resolve_topic_members(mapping: Any, config: Any) -> Dict[Any, Dict[str, Dict[str, List[str]]]]:
    """Canonicalize every roster in a ``topic_members`` mapping (#938)."""
    if not isinstance(mapping, Mapping):
        return {}
    return {pair: resolve_member_names(roster, config) for pair, roster in mapping.items()}


def project_assigns(project: Any, alias: str, config: Any = None) -> bool:
    """Whether *alias* is assigned to *project* (§5.3).

    A record that carries ``members`` assigns its work: an alias outside them is not
    assigned, so it gets no ``<key>-<alias>`` checkout and never clones. A project with no
    members (a config-only project, or a record older than 4.4) keeps the legacy reading:
    every bot bound to its topics works in it. With *config*, a member stored as a bot's
    username counts as its alias (#938).
    """
    members = project_members(project, getattr(project, "members", None))
    if config is not None:
        members = resolve_member_names(members, config)
    if not members:
        return True
    name = str(alias or "").strip().lstrip("@").lower()
    if config is not None:
        resolve = getattr(config, "bot_alias_for", None)
        if callable(resolve):
            name = str(resolve(name) or name).strip().lower()
    return any(str(member).strip().lower() == name for member in members)


def read_store_projects(store: Any) -> Dict[str, Dict[str, Any]]:
    """Read all ``project/<key>`` records from *store*, or ``{}`` when unavailable."""
    if store is None or not getattr(store, "ready", False):
        return {}
    from swarmly.state import keys as K
    out: Dict[str, Dict[str, Any]] = {}
    for store_key in store.keys("project/"):
        pkey = K.project_of(store_key)
        if not pkey or not valid_project_key(pkey):
            if pkey:
                logger.warning("projects: ignoring record with invalid key %r", pkey)
            continue
        val = store.read(store_key)
        if isinstance(val, dict):
            out[pkey] = val
    return out


#: The three states a project record may carry (dashboard v2 §5.2). ``state`` is the
#: store's word; a record without it reads from ``enabled`` (active/paused), which is also
#: what a config-only project does. Since 4.1 the merge turns the effective state back into
#: ``enabled``, so routing and the page agree on one word.
PROJECT_STATES: Tuple[str, ...] = ("active", "paused", "archived")

#: Group order on the page: live work first, then paused, then archived.
_PROJECT_STATE_ORDER = {"active": 0, "paused": 1, "archived": 2}


def project_record_state(record: Any, *, fallback_enabled: bool = True) -> str:
    """The effective state of one ``project/<key>`` record.

    A valid ``state`` wins over ``enabled``; without one, ``enabled: false`` reads as paused
    and anything else as active. Unknown values fall back the same way rather than inventing
    a fourth state the page would not know how to draw.
    """
    raw = str((record or {}).get("state") if isinstance(record, Mapping) else "").strip().lower()
    if raw in PROJECT_STATES:
        return raw
    enabled = (record or {}).get("enabled") if isinstance(record, Mapping) else None
    if enabled is None:
        enabled = fallback_enabled
    return "active" if enabled else "paused"


def effective_project_views(
    config: Any,
    store_records: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """The merged projects as read-only rows for the page (#596, #593 slice 1).

    Returns, per project, its key, repo, effective ``state``, ``enabled`` and the internal
    ``topics`` bindings ``(chat_id|None, thread_id)``. The web layer groups cards with the
    bindings and strips them before the wire: a thread id must not reach a page.

    ``merge_projects`` is the one owner of the merge (store records over config, config-only
    projects kept, store ``enabled: false`` winning). This function adds only the state the
    proposal needs: a store record's ``state`` is authoritative over ``config.yaml``, so an
    archived record cannot reappear as active because the local file still says enabled.
    """
    backend = str(getattr(getattr(config, "state", None), "backend", "off") or "off").lower()
    records: Dict[str, Mapping[str, Any]] = {}
    if backend == "telegram" and store_records is not None:
        records = {str(key): value for key, value in store_records.items()
                   if isinstance(value, Mapping)}
    merged = merge_projects(config, records)
    out: List[Dict[str, Any]] = []
    for key, project in merged.items():
        out.append({
            "key": key,
            "repo": str(project.repo or "").strip(),
            "state": project_state(project),
            "enabled": bool(project.enabled),
            "members": dict(project.members),
            "topic_members": format_topic_members(
                getattr(project, "topic_members", None),
                getattr(getattr(config, "identity", None), "home_channel_id", None)),
            "monitoring": project_monitoring(project),
            "home_coordination": project_home_coordination(project),
            "clean_names": project_clean_names(project),
            "placement_guard": project_placement_guard(project),
            "home_placement": project_home_placement(project),
            "speaker_icons": project_speaker_icons(project),
            "approval_queue": project_approval_queue(project),
            "home_topic": project_home_topic(project),
            "archive_closed_hours": project_archive_closed_hours(project),
            "archive_inactive_days": project_archive_inactive_days(project),
            "effort_max": project_effort_max(project),
            "rules": project_rules(project),
            "topics": [(cid, int(tid)) for cid, tid in project.topics],
        })
    out.sort(key=lambda row: (_PROJECT_STATE_ORDER.get(str(row["state"]), 9), row["key"]))
    return out


def merge_projects(
    config: AgentConfig,
    store_records: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, ProjectSettings]:
    """Merge store ``project/<key>`` records with local config overrides.

    When ``state.backend != 'telegram'``, *store_records* is ignored and ``config.projects``
    is the only source (backward compatible). Otherwise the effective list is the store's
    records overlaid with local ``projects.<key>.cwd`` / ``projects.<key>.worktrees``
    overrides, plus any config-only projects. A store record with ``enabled: false`` wins
    over config. A local ``projects.<key>.cwd`` override wins; otherwise the record's
    ``folder`` (the checkout ``/project new`` created, #744) is used; with neither, the
    derived default is ``<workspace.root>/<key>-<alias>`` for assigned bots.
    """
    state_backend = str(getattr(getattr(config, "state", None), "backend", "off") or "off").lower()
    use_store = state_backend == "telegram" and store_records is not None
    config_projects = getattr(config, "projects", None) or {}
    root = getattr(getattr(config, "workspace", None), "root", None)
    alias = getattr(getattr(config, "identity", None), "alias", "")
    home = getattr(getattr(config, "identity", None), "home_channel_id", None)
    merged: Dict[str, ProjectSettings] = {}

    if use_store:
        for pkey, rec in store_records.items():
            if not isinstance(rec, Mapping) or not valid_project_key(pkey):
                logger.warning("projects: ignoring record with invalid key %r", pkey)
                continue
            local = config_projects.get(pkey)
            repo = str(rec.get("repo") or (local.repo if local else "") or "").strip()
            # §5.3: a local override stands for every bot. Else a record that names its
            # folder (``folder`` only; the old #805 absolute ``cwd`` field is not read,
            # clean slate #813 slice 8) is ``<this bot's root>/<folder>``, so each bot has
            # its own checkout on its own host. Else only an assigned bot gets the derived
            # per-bot checkout.
            named = bool(str(rec.get("folder") or "").strip())
            local_cwd = local.cwd if local and local.cwd else ""
            # A local-only project (``/project new <name>`` with no URL) has no repo yet,
            # but its folder name still makes it a project here, with no repo to poll.
            if not repo and not named and not local_cwd:
                continue
            if "topics" in rec and rec.get("topics") is not None:
                topics = parse_store_topics(rec.get("topics"))
            else:
                topics = list(local.topics) if local else []
            # §5.1: a valid ``state`` wins; without one, ``enabled`` reads as before.
            project_state_ = project_record_state(
                rec, fallback_enabled=bool(local.enabled) if local else True)
            enabled = project_state_ == "active"
            cwd = local_cwd or (
                stored_project_cwd(config, project_folder_name(rec, pkey), repo)
                if named else "") or (
                project_cwd_for(config, pkey, repo)
                if project_assigns(rec, alias, config) else "")
            if local is not None and local._worktrees_explicit is not None:
                worktrees = bool(local._worktrees_explicit)
                wt_explicit: Optional[bool] = local._worktrees_explicit
            elif local is not None and local.worktrees:
                worktrees = True
                wt_explicit = None
            elif "worktrees" in rec and rec.get("worktrees") is not None:
                worktrees = bool(rec.get("worktrees"))
                wt_explicit = None
            else:
                worktrees = False
                wt_explicit = None
            if "reply_chars" in rec:
                raw_rc = rec.get("reply_chars")
                reply_chars = (
                    int(raw_rc)
                    if isinstance(raw_rc, int) and not isinstance(raw_rc, bool) and raw_rc > 0
                    else None
                )
            else:
                reply_chars = local.reply_chars if local else None
            merged[pkey] = ProjectSettings(
                key=pkey,
                repo=repo,
                cwd=cwd,
                topics=topics,
                worktrees=worktrees,
                reply_chars=reply_chars,
                enabled=enabled,
                state=project_state_,
                members=resolve_member_names(
                    project_members(rec, local.members if local else None), config),
                topic_members=resolve_topic_members(
                    parse_topic_members(rec.get("topic_members"), home), config),
                monitoring=project_monitoring(rec),
                home_coordination=(project_home_coordination(rec)
                                   if "home_coordination" in rec
                                   else project_home_coordination(local)),
                clean_names=(project_clean_names(rec)
                             if "clean_names" in rec
                             else project_clean_names(local)),
                placement_guard=(project_placement_guard(rec)
                                 if any(k in rec for k in _PLACEMENT_GUARD_FIELDS)
                                 else project_placement_guard(local)),
                home_placement=(project_home_placement(rec)
                                if "home_placement" in rec
                                else project_home_placement(local)),
                speaker_icons=(project_speaker_icons(rec)
                               if "speaker_icons" in rec
                               else project_speaker_icons(local)),
                approval_queue=(project_approval_queue(rec)
                                if "approval_queue" in rec
                                else project_approval_queue(local)),
                home_topic=(project_home_topic(rec) if "home_topic" in rec
                            else project_home_topic(local)),
                archive_closed_hours=(
                    project_archive_closed_hours(rec)
                    if "archive_closed_hours" in rec
                    else project_archive_closed_hours(local)),
                archive_inactive_days=(
                    project_archive_inactive_days(rec)
                    if "archive_inactive_days" in rec
                    else project_archive_inactive_days(local)),
                effort_max=(project_effort_max(rec) if "effort_max" in rec
                            else project_effort_max(local)),
                rules=(project_rules(rec) if "rules" in rec
                       else project_rules(local)),
                _worktrees_explicit=wt_explicit,
            )

    for pkey, local in config_projects.items():
        if pkey in merged or not valid_project_key(pkey):
            continue
        cwd = local.cwd or (project_cwd_for(config, pkey, local.repo)
                            if project_assigns(local, alias, config) else "")
        state_ = project_state(local)
        merged[pkey] = ProjectSettings(
            key=local.key,
            repo=local.repo,
            cwd=cwd,
            topics=list(local.topics),
            worktrees=bool(local.worktrees),
            reply_chars=local.reply_chars,
            enabled=state_ == "active",
            state=state_,
            members=resolve_member_names(
                project_members(None, local.members), config),
            topic_members=resolve_topic_members(
                parse_topic_members(getattr(local, "topic_members", None), home), config),
            monitoring=project_monitoring(local),
            home_coordination=project_home_coordination(local),
            clean_names=project_clean_names(local),
            placement_guard=project_placement_guard(local),
            home_placement=project_home_placement(local),
            speaker_icons=project_speaker_icons(local),
            approval_queue=project_approval_queue(local),
            home_topic=project_home_topic(local),
            archive_closed_hours=project_archive_closed_hours(local),
            archive_inactive_days=project_archive_inactive_days(local),
            effort_max=project_effort_max(local),
            rules=project_rules(local),
            _worktrees_explicit=local._worktrees_explicit,
        )
    return merged


def ensure_project_checkout(
    project: ProjectSettings,
    *,
    create: bool = True,
    git: Optional[GitRunner] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Path]:
    """Ensure ``project.cwd`` exists, cloning ``https://github.com/<repo>`` on first use.

    Runs through *git* (the sandbox runner) when provided, otherwise via the transport's own
    ``git`` under the role guard (``guard.py``) when active. Returns ``None`` when no cwd is
    configured or cloning fails.
    """
    if not project.cwd:
        return None
    target = Path(project.cwd).expanduser().resolve()
    if not create:
        return target
    with _CLONE_LOCK:
        if target.exists():
            if (target / ".git").exists() or target.is_file() or (
                target.is_dir() and any(target.iterdir())
            ):
                return target
        if not project.repo:
            if target.is_file():
                logger.warning("projects: %s exists as a file; cannot create folder", target)
                return None
            try:
                target.mkdir(parents=True, exist_ok=True)
                return target
            except OSError as exc:
                logger.warning("projects: could not create folder %s: %s", target, exc)
                return None
        url = f"https://github.com/{project.repo}"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if git is not None:
                code, out = git(str(target.parent), "clone", url, target.name, timeout=600)
            else:
                run_env = dict(env if env is not None else os.environ)
                run_env["GIT_TERMINAL_PROMPT"] = "0"
                real_git = run_env.get("SWARMLY_REAL_GIT")
                guard_path = Path(__file__).resolve().with_name("guard.py")
                if real_git and Path(real_git).exists() and guard_path.is_file():
                    cmd = [
                        sys.executable, "-I", "-S", str(guard_path),
                        "git", "clone", url, str(target),
                    ]
                else:
                    cmd = ["git", "clone", url, str(target)]
                done = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=600,
                    check=False, env=run_env, stdin=subprocess.DEVNULL,
                )
                code = done.returncode
                out = (done.stderr or "").strip() or (done.stdout or "").strip()
            if code == 0 and target.exists():
                logger.info("projects: cloned %s into %s", url, target)
                return target
            logger.warning("projects: git clone %s into %s failed: %s", url, target, out[:300])
        except Exception as exc:  # noqa: BLE001 - never crash transport on clone failure
            logger.warning("projects: git clone %s into %s failed: %s", url, target, exc)
    return None


class ProjectRouter:
    """Routes messages in Telegram topics to project repositories and workspaces."""

    def __init__(
        self,
        projects: Union[Sequence[ProjectSettings], Dict[str, ProjectSettings]],
        home_chat_id: Optional[int] = None,
        git: Optional[GitRunner] = None,
        clone_env: Optional[Union[Mapping[str, str], Callable[[], Mapping[str, str]]]] = None,
    ):
        self._projects: List[ProjectSettings] = (
            list(projects.values()) if isinstance(projects, dict) else list(projects)
        )
        self._home_chat_id: Optional[int] = home_chat_id
        self._git = git
        self._clone_env = clone_env

    def all_projects(self) -> List[ProjectSettings]:
        """Return all known projects (enabled and disabled)."""
        return list(self._projects)

    def enabled_projects(self) -> List[ProjectSettings]:
        """Return only enabled projects."""
        return [p for p in self._projects if getattr(p, "enabled", True)]

    def project_for(
        self,
        chat_id: int,
        thread_id: Optional[int],
        *,
        include_disabled: bool = False,
    ) -> Optional[ProjectSettings]:
        """Return the ProjectSettings bound to (chat_id, thread_id), or None for General / unbound."""
        if thread_id is None:
            return None
        for project in self._projects:
            if not include_disabled and not getattr(project, "enabled", True):
                continue
            for entry_chat_id, entry_thread_id in project.topics:
                if entry_thread_id == thread_id:
                    if entry_chat_id is None:
                        if self._home_chat_id is None or chat_id == self._home_chat_id:
                            return project
                    elif entry_chat_id == chat_id:
                        return project
        return None

    def project_named(self, text: str, *, repo_only: bool = False) -> Optional[ProjectSettings]:
        """The one enabled project *text* names, or None when it names none or several.

        A project is named by its full repository (``owner/name``, also in a ref such as
        ``owner/name#12``) and, unless *repo_only*, by its key or the repository's short
        name as a whole word ("work on project presshub"). Several projects named at once
        decide nothing: the caller keeps its default rather than guess.
        """
        body = text or ""
        found: List[ProjectSettings] = []
        for project in self.enabled_projects():
            names = []
            repo = (project.repo or "").strip()
            if repo:
                names.append(repo)
            if not repo_only:
                names.append(project.key)
                if "/" in repo:
                    names.append(repo.split("/", 1)[1])
            for name in names:
                if not name:
                    continue
                pattern = r"(?<![\w./-])" + re.escape(name) + r"(?![\w/-]|\.\w)"
                if re.search(pattern, body, re.IGNORECASE):
                    found.append(project)
                    break
        return found[0] if len(found) == 1 else None

    def disabled_project_for(self, chat_id: int, thread_id: Optional[int]) -> Optional[ProjectSettings]:
        """Return the disabled ProjectSettings bound to (chat_id, thread_id), if any."""
        if self.project_for(chat_id, thread_id) is not None:
            return None
        proj = self.project_for(chat_id, thread_id, include_disabled=True)
        return proj if proj is not None and not getattr(proj, "enabled", True) else None

    def topics_of(self, key: str) -> List[Tuple[int, int]]:
        """Return resolved (chat_id, thread_id) tuples for project ``key``."""
        for project in self._projects:
            if project.key == key:
                out: List[Tuple[int, int]] = []
                for entry_chat_id, entry_thread_id in project.topics:
                    cid = entry_chat_id if entry_chat_id is not None else (self._home_chat_id or 0)
                    out.append((cid, entry_thread_id))
                return out
        return []

    def workdir_for(self, project: ProjectSettings, thread_id: int, *,
                    create: bool = True) -> Path:
        """Return the working directory for this project and thread.
        Returns ``cwd`` when worktrees is false, or ``<cwd>/.swarmly-worktrees/topic-<thread_id>``
        when worktrees is true (created on first use). Clones ``https://github.com/<repo>`` on
        first use when ``create=True`` and ``cwd`` does not yet exist. A failed creation falls
        back to ``cwd`` -- the caller must then hold the shared lock so no two turns run there
        at once (#486); :func:`ensure_topic_worktree` says which case it was. ``create=False``
        only names the folder (for /status): no fetch, no clone, no worktree.
        """
        if not project.cwd:
            return Path(".").expanduser().resolve()
        if create:
            env = self._clone_env() if callable(self._clone_env) else self._clone_env
            ensured = ensure_project_checkout(project, create=True, git=self._git, env=env)
            base_cwd = ensured if ensured is not None else Path(project.cwd).expanduser().resolve()
        else:
            base_cwd = Path(project.cwd).expanduser().resolve()
        if not project.worktrees:
            return base_cwd
        extra = {"git": self._git} if self._git is not None else {}
        target = ensure_topic_worktree(base_cwd, f"topic-{thread_id}", create=create, **extra)
        return base_cwd if target is None else target
