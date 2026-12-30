"""Code limits for the Claude reviewer subagent (#1083).

Claude Code runs a subagent with its parent's rights, so the reviewer's boundaries are
enforced here as well as in its prompt. The Claude adapter puts this module on the
subagent's ``--agents`` definition as a ``PreToolUse`` hook (``python3 review_limits.py``):
it reads the hook's JSON on stdin and exits 2 to refuse a tool call.

Refused: file edits (``Edit``/``Write``/``NotebookEdit``/``MultiEdit``), merging a PR
(``gh pr merge`` and a mutating ``gh api`` call), pushing (``git push``), other commands
that change the change or the branch (``git commit/merge/rebase/cherry-pick/am/tag``,
``gh pr edit/close/reopen``), nested agents, and control lines in a command or payload.
Posting a review comment (``gh pr comment``) and read-only commands stay allowed.

Stdlib only: it runs as a standalone script in the sandbox and on the host.
"""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Any, Dict, Optional, Sequence

#: Tool names that change a file.
EDIT_TOOLS = frozenset({"Edit", "Write", "NotebookEdit", "MultiEdit", "mcp__edit",
                        "str_replace_editor"})
#: Tool names that would spawn another agent or message one, with the parent's rights.
AGENT_TOOLS = frozenset({"Agent", "Task", "SendMessage", "TeamCreate", "TeamDelete"})
#: Shell tool names; their command text is inspected.
SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
#: ``git`` subcommands the reviewer may not run.
GIT_FORBIDDEN = frozenset({"push", "commit", "merge", "rebase", "cherry-pick", "am", "tag",
                           "update-ref"})
#: ``gh`` subcommands the reviewer may not run: merging, or editing/closing the PR.
GH_PR_FORBIDDEN = frozenset({"merge", "edit", "close", "reopen", "ready", "review"})
#: Token prefixes of swarm control lines a subagent must never write.
CONTROL_LINE = re.compile(
    r"(?i)(?:^|[\s'\"`;|&()])(?:NEW_TOPIC|LINK|ASSIGN|PHASE|SUBJECT|DETAILS|ARCHIVE|"
    r"RESTORE|WAIT|NEXT_STEP|ROLE|ROUTE|FILED|OWED CLOSE|REPORT_BACK|PLAN OK|PLAN)\s*:")
#: Options taking a value for git / gh, so a subcommand is not mistaken for one.
_GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace",
                                "--exec-path"})
_GH_GLOBAL_VALUE_OPTIONS = frozenset({"-R", "--repo", "--hostname", "--config-dir", "-c"})
_API_VALUE_FLAGS = frozenset({"-X", "--method", "-f", "--raw-field", "-F", "--field",
                              "-H", "--header", "--input", "--hostname", "-q", "--jq",
                              "-t", "--template", "-p", "--preview", "-R", "--repo",
                              "-c", "--config-dir"})
#: Tools whose arguments may carry a control line.
TEXT_TOOLS = EDIT_TOOLS | SHELL_TOOLS


def _words(command: str) -> list:
    """A shell command's words, split without invoking a shell (quotes stripped)."""
    import shlex
    try:
        return shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        return str(command or "").split()


def _basename(word: str) -> str:
    return str(word or "").replace("\\", "/").rsplit("/", 1)[-1].lower()


def _git_problem(words: Sequence[str]) -> Optional[str]:
    """A forbidden ``git`` subcommand in *words*, or None."""
    for index, word in enumerate(words):
        if _basename(str(word).strip("'\"")) != "git":
            continue
        rest = list(words[index + 1:])
        at = 0
        while at < len(rest) and str(rest[at]).startswith("-"):
            option = str(rest[at])
            at += 2 if option in _GIT_VALUE_OPTIONS else 1
        if at < len(rest) and str(rest[at]).lower() in GIT_FORBIDDEN:
            return f"the reviewer may not run git {rest[at]}"
    return None


def _gh_problem(words: Sequence[str]) -> Optional[str]:
    """A forbidden ``gh`` call in *words*, or None."""
    for index, word in enumerate(words):
        if _basename(str(word).strip("'\"")) != "gh":
            continue
        rest = list(words[index + 1:])
        at = 0
        while at < len(rest) and str(rest[at]).startswith("-"):
            option = str(rest[at])
            at += 2 if option in _GH_GLOBAL_VALUE_OPTIONS else 1
        tail = [str(item).lower() for item in rest[at:]]
        if tail[:2] == ["pr", "merge"]:
            return "the reviewer does not merge pull requests; the coordinator merges"
        if len(tail) >= 2 and tail[0] == "pr" and tail[1] in GH_PR_FORBIDDEN:
            return f"the reviewer may not run gh pr {tail[1]} on the PR"
        if tail[:1] == ["api"]:
            api = [str(item) for item in rest[at + 1:]]
            method = ""
            writes = False
            i = 0
            while i < len(api):
                token = api[i]
                if token in ("-X", "--method") and i + 1 < len(api):
                    method = str(api[i + 1]).upper()
                    i += 2
                    continue
                if token.startswith("--method="):
                    method = token.split("=", 1)[1].upper()
                    i += 1
                    continue
                if token in ("-f", "--raw-field", "-F", "--field", "--input"):
                    writes = True
                i += 1
            if method and method != "GET":
                return "the reviewer may not change anything through gh api"
            if writes:
                return "the reviewer may not change anything through gh api"
            if any("/merge" in item for item in api):
                return "the reviewer does not merge pull requests"
    return None


def _shell_problem(command: str, depth: int = 0) -> Optional[str]:
    """A forbidden git/gh call in *command*, including inside ``sh -c``/``bash -c``."""
    words = _words(command)
    found = _git_problem(words) or _gh_problem(words)
    if found or depth > 4:
        return found
    if words and _basename(str(words[0])) in ("sh", "bash", "zsh", "dash", "cmd",
                                              "powershell", "pwsh"):
        for index, word in enumerate(words):
            if str(word).lower() in ("-c", "/c", "-command") and index + 1 < len(words):
                nested = _shell_problem(str(words[index + 1]), depth + 1)
                if nested:
                    return nested
    return None


def refusal(tool_name: Any, tool_input: Any) -> Optional[str]:
    """Why the reviewer may not make this tool call, or None when it may."""
    name = str(tool_name or "").strip()
    if name in EDIT_TOOLS:
        return "a reviewer may not edit files; report findings in its verdict instead"
    if name in AGENT_TOOLS:
        return "a reviewer may not start or message another agent"
    payload = tool_input if isinstance(tool_input, dict) else {}
    if name in SHELL_TOOLS:
        command = str(payload.get("command") or "")
        if CONTROL_LINE.search(command):
            return "a reviewer may not write swarm control lines"
        return _shell_problem(command)
    if name in TEXT_TOOLS:
        for value in payload.values():
            if isinstance(value, str) and CONTROL_LINE.search(value):
                return "a reviewer may not write swarm control lines"
    return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    del argv
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        print("Blocked: unreadable reviewer hook input", file=sys.stderr)
        return 2
    if not isinstance(data, dict):
        print("Blocked: unreadable reviewer hook input", file=sys.stderr)
        return 2
    why = refusal(data.get("tool_name"), data.get("tool_input"))
    if why:
        print(f"Blocked: {why}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
