"""Code limits for the Claude reviewer subagent (#1083).

Claude Code runs a subagent with its parent's rights, so the reviewer's boundaries are
enforced here as well as in its prompt. The Claude adapter puts this module on the
subagent's ``--agents`` definition as a ``PreToolUse`` hook (``python3 review_limits.py``):
it reads the hook's JSON on stdin and exits 2 to refuse a tool call.

Refused: file edits (``Edit``/``Write``/``NotebookEdit``/``MultiEdit``), merging a PR
(``gh pr merge`` and a mutating ``gh api`` call), pushing (``git push``), other commands
that change the change or the branch (``git commit/merge/rebase/cherry-pick/am/tag``,
``gh pr edit/close/reopen``, ``gh issue edit/close``), shell writes and network fetches
(redirection, ``tee``, ``sed -i``, ``python -c``, ``curl``...), nested agents, and control
lines in a command or payload. Posting a review comment (``gh pr comment``) and read-only
commands and test runs stay allowed.

Stdlib only: it runs as a standalone script in the sandbox and on the host.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any, Optional, Sequence

#: Tool names that change a file.
EDIT_TOOLS = frozenset({"Edit", "Write", "NotebookEdit", "MultiEdit", "mcp__edit",
                        "str_replace_editor"})
#: Tool names that would spawn another agent or message one, with the parent's rights.
AGENT_TOOLS = frozenset({"Agent", "Task", "SendMessage", "TeamCreate", "TeamDelete"})
#: Shell tool names; their command text is inspected.
SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
#: ``git`` subcommands the reviewer may not run.
GIT_FORBIDDEN = frozenset({"push", "commit", "merge", "rebase", "cherry-pick", "am", "tag",
                           "update-ref", "config"})
#: ``gh pr`` subcommands the reviewer may not run: merging, or editing/closing the PR.
GH_PR_FORBIDDEN = frozenset({"merge", "edit", "close", "reopen", "ready", "review"})
#: ``gh issue`` subcommands that change an issue.
GH_ISSUE_FORBIDDEN = frozenset({"edit", "close", "reopen", "delete", "lock", "unlock"})
#: Shell commands that write files, and network tools that could change state elsewhere.
WRITE_COMMANDS = frozenset({"tee", "rm", "mv", "cp", "install", "chmod", "chown", "ln",
                            "touch", "mkdir", "rmdir", "truncate", "dd", "mkfifo",
                            "curl", "wget", "nc", "netcat", "ssh", "scp", "rsync",
                            "ftp", "telnet"})
#: Interpreters that can run code from ``-e``/``-c``/stdin instead of a script file.
INTERPRETER_COMMANDS = frozenset({"python", "python3", "python2", "node", "nodejs",
                                  "perl", "ruby", "php", "lua", "tclsh"})
#: PowerShell writers that could edit files.
PS_WRITERS = re.compile(
    r"(?i)(?:Set-Content|Add-Content|Out-File|New-Item|Remove-Item|Clear-Content|"
    r"Rename-Item|Move-Item|Copy-Item)\b")
#: Token prefixes of swarm control lines a subagent must never write. Control lines need
#: their colon; ``WAIT <kind> ...`` is the one form whose kind is its own delimiter.
CONTROL_LINE = re.compile(
    r"(?i)(?:^|[\s'\"`;|&()])(?:(?:NEW_TOPIC|LINK|ASSIGN|PHASE|SUBJECT|DETAILS|ARCHIVE|"
    r"RESTORE|NEXT_STEP|ROLE|ROUTE|FILED|OWED CLOSE|REPORT_BACK|PLAN OK|PLAN)\s*:|"
    r"WAIT\s+(?:ci|review|qa|merge|progress|handoff|answer)\b)")
#: Options taking a value for git / gh, so a subcommand is not mistaken for one.
_GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace",
                                "--exec-path"})
_GH_GLOBAL_VALUE_OPTIONS = frozenset({"-R", "--repo", "--hostname", "--config-dir", "-c"})
#: Shell operators that split commands even without spaces.
_SHELL_OPERATORS = ";&|()<>`"
#: Shell wrappers whose ``-c`` argument is itself a command.
_SHELL_WRAPPERS = frozenset({"sh", "bash", "zsh", "dash", "cmd", "powershell", "pwsh",
                             "eval"})


def _words(command: str) -> list:
    """A shell command's words, split without running a shell.

    Always POSIX-style so Windows and Linux parse a command the same way, and with shell
    operators as their own tokens so ``echo ok;git push`` cannot hide the command.
    """
    import shlex
    try:
        lex = shlex.shlex(str(command or ""), posix=True,
                          punctuation_chars=_SHELL_OPERATORS)
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError:
        # Malformed quotes: split on every shell operator and whitespace so no command
        # hides behind one token.
        text = re.sub(r"(&&|\|\||>>|<<|>\||<>|&>|[;&|()<>`])", r" \1 ", str(command or ""))
        return [part for part in text.split() if part]


def _basename(word: str) -> str:
    return str(word or "").replace("\\", "/").rsplit("/", 1)[-1].lower()


def _after_command(words: Sequence[str], index: int,
                   value_options: frozenset) -> list:
    """Words after a program token at *index*, skipping its leading options and values."""
    rest = list(words[index + 1:])
    at = 0
    while at < len(rest) and str(rest[at]).startswith("-"):
        option = str(rest[at])
        at += 2 if option in value_options and at + 1 < len(rest) else 1
    return rest[at:]


def _git_problem(words: Sequence[str]) -> Optional[str]:
    """A forbidden ``git`` subcommand in *words*, or None."""
    for index, word in enumerate(words):
        if _basename(str(word).strip("'\"")) != "git":
            continue
        tail = _after_command(words, index, _GIT_VALUE_OPTIONS)
        if tail and str(tail[0]).lower() in GIT_FORBIDDEN:
            return f"the reviewer may not run git {tail[0]}"
    return None


def _gh_problem(words: Sequence[str]) -> Optional[str]:
    """A forbidden ``gh`` call in *words*, or None."""
    for index, word in enumerate(words):
        if _basename(str(word).strip("'\"")) != "gh":
            continue
        tail_raw = _after_command(words, index, _GH_GLOBAL_VALUE_OPTIONS)
        tail = [str(item).lower() for item in tail_raw]
        if tail[:2] == ["pr", "merge"]:
            return "the reviewer does not merge pull requests; the coordinator merges"
        if len(tail) >= 2 and tail[0] == "pr" and tail[1] in GH_PR_FORBIDDEN:
            return f"the reviewer may not run gh pr {tail[1]} on the PR"
        if len(tail) >= 2 and tail[0] == "issue" and tail[1] in GH_ISSUE_FORBIDDEN:
            return f"the reviewer may not run gh issue {tail[1]}"
        if tail[:2] == ["auth", "token"]:
            return "the reviewer may not print the GitHub token"
        if tail[:1] == ["api"]:
            api = [str(item) for item in tail_raw[1:]]
            method = ""
            writes = False
            i = 0
            while i < len(api):
                token = api[i]
                low = token.lower()
                if low in ("-x", "--method") and i + 1 < len(api):
                    method = str(api[i + 1]).upper()
                    i += 2
                    continue
                if low.startswith("-x") and len(token) > 2:
                    method = token[2:].lstrip("=").upper()
                    i += 1
                    continue
                if low.startswith("--method="):
                    method = token.split("=", 1)[1].upper()
                    i += 1
                    continue
                if low in ("-f", "--raw-field", "-F", "--field", "--input") \
                        or low.startswith(("--field=", "--raw-field=", "--input=")) \
                        or (token.startswith("-f") and len(token) > 2) \
                        or (token.startswith("-F") and len(token) > 2):
                    writes = True
                i += 1
            if method and method != "GET":
                return "the reviewer may not change anything through gh api"
            if writes:
                return "the reviewer may not change anything through gh api"
            if any("/merge" in item for item in api):
                return "the reviewer does not merge pull requests"
    return None


def _short_flags(token: str) -> str:
    """The short option letters of *token* (``-uc`` -> ``uc``), or ``""``."""
    return token[1:] if token.startswith("-") and not token.startswith("--") else ""


def _write_problem(words: Sequence[str], command: str) -> Optional[str]:
    """A shell write, mutation of the tree or network fetch, or None."""
    if not words:
        return None
    joined = " ".join(str(word) for word in words)
    if PS_WRITERS.search(command) or PS_WRITERS.search(joined):
        return "a reviewer may not write files through the shell"
    for index, token in enumerate(words):
        text = str(token)
        low = text.lower()
        if text in (">", ">>", ">|", "<>", "&>", "<<", "<<<"):
            return "a reviewer may not redirect output or write files through the shell"
        base = _basename(text)
        if base in WRITE_COMMANDS:
            return f"the reviewer may not run {base}: no shell writes or network fetches"
        if base in ("sed", "perl") and any(
                str(item) == "--in-place" or str(item).startswith("--in-place=")
                or "i" in _short_flags(str(item)) for item in words):
            return f"the reviewer may not edit files with {base} -i"
        if base.startswith("python"):
            if any("c" in _short_flags(str(item)) for item in words):
                return "a reviewer may not write files with python -c"
            if any(str(item) in ("-",) for item in words) or index > 0 \
                    and str(words[index - 1]) == "|":
                return "a reviewer may not feed a script into python on stdin"
        if base in ("node", "nodejs", "perl", "ruby", "php", "lua", "tclsh"):
            if any(low in ("-e", "--eval", "-r") or
                   (low.startswith("-e") and len(low) > 2) or
                   (low.startswith("--eval=")) for low in
                   (str(item).lower() for item in words)):
                return f"a reviewer may not run inline code with {base}"
        if low == "|" and index + 1 < len(words):
            nxt = _basename(str(words[index + 1]))
            if nxt in INTERPRETER_COMMANDS or nxt in _SHELL_WRAPPERS:
                return "a reviewer may not pipe a script into an interpreter"
    return None


def _command_problem(command: str, depth: int = 0) -> Optional[str]:
    """A forbidden shell command, including inside ``sh -c``/``bash -c``/``eval``."""
    if CONTROL_LINE.search(command or ""):
        return "a reviewer may not write swarm control lines"
    words = _words(command)
    found = (_write_problem(words, command) or _git_problem(words) or _gh_problem(words))
    if found or depth > 4:
        return found
    for index, word in enumerate(words):
        base = _basename(str(word).strip("'\""))
        if base not in _SHELL_WRAPPERS:
            continue
        for at in range(index + 1, len(words)):
            option = str(words[at]).lower()
            is_c = option in ("-c", "/c", "-command") or (
                base in ("sh", "bash", "zsh", "dash") and option.startswith("-")
                and not option.startswith("--") and "c" in option[1:])
            if (is_c or base == "eval") and at + 1 < len(words):
                nested = _command_problem(str(words[at + 1]), depth + 1)
                if nested:
                    return nested
                if base == "eval":
                    break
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
        return _command_problem(str(payload.get("command") or ""))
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
