"""
Adapter for **DeepSeek Harness** (``dsh``), DeepSeek's own open-source agent
(github.com/deepseek-ai/deepseek-harness, npm ``@deepseek-ai/dsh``). It replaces Reasonix,
which was archived upstream on 2026-11-12.

Verified surface (``@deepseek-ai/dsh`` 0.2.2-rc.5, a developer preview, 2026-12-05):

* ``dsh --profile headless [options] [task...]`` answers one task and exits: the answer on
  stdout, diagnostics on stderr. ``-`` (or no task, with stdin not a terminal) reads the task
  from stdin. Exit 0 only when the turn completed.
* ``--json`` prints newline-delimited events instead: ``session`` (with ``sessionId``)
  first, then ``status`` / ``text`` / ``thinking`` / ``tool_call`` / ``tool_result``, and a
  closing ``final`` with ``sessionId``, ``reason`` (``{"kind": "completed"}`` on success)
  and the lossless ``text`` of the answer. ``status`` events with ``phase: step_end`` carry
  that step's ``usage``.
* ``--session-id <id>`` resumes a saved session; an unknown id fails before anything runs
  (``session "<id>" does not exist; omit --session-id to start a new Session``).
* ``--permission-mode read-only|workspace-write|danger-full-access`` selects a preset and
  ``--approval-policy ask|never`` follows it. Headless has no way to answer an approval, so
  the default command always passes ``never``: whatever needs approval is refused.
* There is no ``--model`` flag. The launcher's ``--patch <file>`` overlays profile rows, so
  the adapter writes one with the ``agent-default-model`` row (provider ``deepseek-official``,
  the model, and ``reasoningEffort`` off|low|high|max) and passes it.
* The API key comes from ``DEEPSEEK_API_KEY``, then ``<cwd>/.env``, then ``$DSH_HOME/.env``
  (``~/.dsh``). Headless ignores keys saved by the GUI.
* Sessions are written to ``$DSH_HOME/sessions/<cwd slug>/<id>/session.v4.jsonl.zstd``:
  Zstandard by default, which a byte scan cannot read. The same patch therefore points
  the JSONL store at ``$DSH_HOME/swarmly-sessions`` with ``compression: none``: a separate
  root, because one root holds one encoding. The honeytoken transcript scan reads it.

The patch also turns off the extra model call dsh makes to title a new session.

Each discussion keeps its own dsh session, exactly as with Reasonix: the first turn's
``session`` event gives the id, later turns there add ``--session-id``. Default command::

    dsh --profile headless --json {model} {effort} {permissions} -- {prompt}

``{model}`` and ``{effort}`` render as ``--model``/``--effort`` like every other CLI; this
adapter takes them off the command line and puts them in the patch instead.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import stat
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from swarmly.telegram.adapters.base import (
    AdapterReply,
    SubprocessAdapter,
    usage_tokens,
)
from swarmly.telegram.adapters.reasonix import ReasonixAdapter

logger = logging.getLogger(__name__)

#: The provider route DeepSeek's API key reaches (dsh-agent-default-model's default).
PROVIDER = "deepseek-official"
#: The model dsh runs when none is chosen, and the ones its bundled catalog lists.
DEFAULT_MODEL = "deepseek-flash"
KNOWN_MODELS = ("deepseek-flash", "deepseek-v4-pro")
#: Where the plain-text session logs go, under the dsh home.
SESSION_ROOT = "swarmly-sessions"
#: Swarmly's effort levels on dsh's (off | low | high | max): dsh has no medium or xhigh.
EFFORTS = {"low": "low", "medium": "high", "high": "high", "xhigh": "max", "max": "max"}

_PATCH_NAME = re.compile(r"[^A-Za-z0-9._-]+")

#: dsh's refusal when a session exists but belongs to another working folder:
#: ``session "<id>" was recorded in "<folder>", not "<folder>"`` (#883). The tail is not
#: matched because ``failure_summary`` caps the line at 200 characters.
_WRONG_FOLDER = re.compile(r'session ".+?" was recorded in "', re.I)

#: dsh's bash tool runs every command with the variables named like
#: ``/KEY|PASSWORD|SECRET|TOKEN/i`` removed (@deepseek-ai/dsh-subprocess, scrubbedParentEnv),
#: and has no setting to keep one. Every name gh reads its token from contains TOKEN, so the
#: agent's GH_TOKEN (github.token_env) also travels as this name, which survives, and a ``gh``
#: wrapper first on the shell's PATH puts it back. git pushes through ``gh auth
#: git-credential`` (the sandbox image's helper), so they find the wrapper too.
GH_AUTH_ENV = "SWARMLY_GH_AUTH"
#: Where gh is in the sandbox image (Debian's package).
SANDBOX_GH = "/usr/bin/gh"
#: The same scrub drops ``GIT_CONFIG_KEY_<n>`` but keeps ``GIT_CONFIG_COUNT``, so with the
#: role guard's ``core.hooksPath`` (set that way) every git in dsh's shell failed with
#: "missing config key GIT_CONFIG_KEY_0". The adapter moves the whole set to these names
#: and a ``git`` wrapper beside the gh one puts it back.
GIT_CFG_COUNT = "SWARMLY_GIT_CFG_COUNT"
GIT_CFG_NAME = "SWARMLY_GIT_CFG_NAME_"
GIT_CFG_VALUE = "SWARMLY_GIT_CFG_VALUE_"


def git_wrapper(real_git: str) -> str:
    """The POSIX ``git`` wrapper that restores ``GIT_CONFIG_*`` from :data:`GIT_CFG_COUNT`.
    A caller that sets GIT_CONFIG_COUNT itself (the guard's hooks use ``=0`` to read the
    repository's own settings) is left alone. Values are read through the shell's own
    expansion, never pasted into the eval'd text."""
    return ("#!/bin/sh\n"
            "# Written by swarmly's dsh adapter: dsh's shell drops GIT_CONFIG_KEY_*, so the\n"
            f"# role guard's git settings arrive as {GIT_CFG_COUNT}/... and go back here.\n"
            f'n="${{{GIT_CFG_COUNT}:-}}"\n'
            'case "$n" in ""|*[!0-9]*) n="" ;; esac\n'
            'if [ -n "$n" ] && [ -z "${GIT_CONFIG_COUNT:-}" ]; then\n'
            "  i=0\n"
            '  while [ "$i" -lt "$n" ]; do\n'
            f'    eval "GIT_CONFIG_KEY_$i=\\"\\${{{GIT_CFG_NAME}$i}}\\"; '
            f'GIT_CONFIG_VALUE_$i=\\"\\${{{GIT_CFG_VALUE}$i}}\\"; '
            'export GIT_CONFIG_KEY_$i GIT_CONFIG_VALUE_$i"\n'
            "    i=$((i + 1))\n"
            "  done\n"
            '  GIT_CONFIG_COUNT="$n"; export GIT_CONFIG_COUNT\n'
            "fi\n"
            f"exec {shlex.quote(real_git)} \"$@\"\n")


def gh_wrapper(real_gh: str) -> str:
    """The POSIX ``gh`` wrapper that restores GH_TOKEN from :data:`GH_AUTH_ENV`."""
    return ("#!/bin/sh\n"
            "# Written by swarmly's dsh adapter: dsh's shell drops variables named *TOKEN*,\n"
            f"# so the agent's GitHub token arrives as {GH_AUTH_ENV} and goes back here.\n"
            f'if [ -z "${{GH_TOKEN:-}}" ] && [ -n "${{{GH_AUTH_ENV}:-}}" ]; then\n'
            f'  GH_TOKEN="${{{GH_AUTH_ENV}}}"; export GH_TOKEN\n'
            "fi\n"
            f"exec {shlex.quote(real_gh)} \"$@\"\n")


def dsh_home(env: Dict[str, str]) -> Path:
    """``$DSH_HOME``, else ``~/.dsh`` (dsh-home-paths)."""
    return Path(env.get("DSH_HOME") or "~/.dsh").expanduser()


def patch_text(model: Optional[str], effort: Optional[str]) -> str:
    """The ``--patch`` overlay for one run: plain-text sessions, no titling call, and the
    model and effort when chosen. Each row's config replaces the row's whole config, so the
    store's root is given again."""
    lines = [
        "# Written by swarmly for its DeepSeek Harness bot; rewritten on every turn.",
        "- id: session-persistence-jsonl",
        "  config:",
        f"    root: !!js dshHomePath('{SESSION_ROOT}')",
        "    compression: none",
        "- id: session-title-llm",
        "  disabled: true",
    ]
    if model or effort:
        lines += ["- id: agent-default-model", "  config:",
                  f"    provider: {PROVIDER}",
                  f"    model: {json.dumps(model or DEFAULT_MODEL)}"]
        if effort:
            lines.append(f"    reasoningEffort: {effort}")
    return "\n".join(lines) + "\n"


def parse_events(out: str) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Every JSON event in ``--json`` output, and the ``final`` one (or None)."""
    events: List[Dict[str, Any]] = []
    final: Optional[Dict[str, Any]] = None
    for line in (out or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and isinstance(event.get("type"), str):
            events.append(event)
            if event["type"] == "final":
                final = event
    return events, final


def _reason_text(reason: Any) -> str:
    if not isinstance(reason, dict):
        return "the run ended without a result"
    error = reason.get("error")
    if isinstance(error, dict):
        code, message = error.get("code"), error.get("message")
        return ": ".join(str(part) for part in (code, message) if part) or str(reason.get("kind"))
    return str(reason.get("kind") or "unknown")


class DshAdapter(ReasonixAdapter):
    """Drive DeepSeek Harness headless, one process per message, resuming the topic's
    session. The session bookkeeping (resume, hand-over, lost sessions) is Reasonix's."""

    TYPE = "dsh"
    TOKEN_KINDS = ("tokens_fresh_in", "tokens_cache_read", "tokens_cache_write",
                   "tokens_out", "tokens_reasoning")
    SESSIONS_STATE = "dsh-sessions"
    RUNTIME = "DeepSeek Harness"
    LOST_SESSION = "omit --session-id to start a new Session"
    #: ``dsh --profile headless`` reads the task from stdin when argv carries none.
    STDIN_PROMPT = True
    #: dsh's launcher runs only where Node sets ``import.meta.main`` (22.18 and later; dsh
    #: declares 24.9): on an older Node it exits 0 having printed nothing (live, Node 22.16).
    EMPTY_OUTPUT_HINT = ("dsh prints nothing on a Node.js older than 22.18 (it asks for "
                         "24.9 or later): check `node --version`")

    # -- where things live ------------------------------------------------------------
    def _env(self) -> Dict[str, str]:
        return {**os.environ, **self.settings.extra_env}

    def transcript_roots(self) -> List[Path]:
        """``<dsh home>/swarmly-sessions``: the plain-text JSONL logs the patch asks for.
        The default ``sessions`` store is Zstandard and cannot be scanned, but a run that
        wrote there was not started by this adapter."""
        if self.sandbox is not None:
            return [self.sandbox.home_path(".dsh", SESSION_ROOT)]
        return [dsh_home(self._env()) / SESSION_ROOT]

    def _wrapper_folder(self) -> Path:
        return dsh_home(self._env()) / "swarmly" / "bin"

    def environment(self, base: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        source = dict(base if base is not None else os.environ)
        if source.get("PATH") and os.name != "nt" and self.sandbox is None:
            # Our gh wrapper is put first again below. Left in here, the role guard (run by
            # super()) would take it for the real gh, and the two wrappers would exec each other.
            folder = self._wrapper_folder()
            source["PATH"] = os.pathsep.join(part for part in source["PATH"].split(os.pathsep)
                                             if part and Path(part) != folder)
        env = super().environment(source)
        # dsh sends session telemetry to DeepSeek when feedback is given; a bot never
        # gives any, and the owner can still turn it on with extra_env.
        env.setdefault("DSH_TELEMETRY_DISABLED", "1")
        if env.get("GH_TOKEN"):
            self._carry_gh_token(env)
        if env.get("GIT_CONFIG_COUNT") and self.sandbox is None and os.name != "nt":
            self._carry_git_config(env)
        return env

    def _carry_git_config(self, env: Dict[str, str]) -> None:
        """Move ``GIT_CONFIG_COUNT``/``KEY_n``/``VALUE_n`` (the role guard's hooks path) to
        names dsh's shell keeps, with a ``git`` first on its PATH that restores them."""
        try:
            count = int(env["GIT_CONFIG_COUNT"])
        except ValueError:
            return
        folder = self._wrapper_folder()
        rest = [part for part in env.get("PATH", "").split(os.pathsep)
                if part and Path(part) != folder]
        real = shutil.which("git", path=os.pathsep.join(rest)) if rest else None
        if not real:
            return
        try:
            self._write_executable(folder, "git", git_wrapper(real))
        except OSError as exc:
            logger.warning("%s: could not write the git wrapper for dsh (%s); git in its "
                           "shell fails, because dsh strips the role guard's settings", self.alias, exc)
            return
        for i in range(count):
            env[f"{GIT_CFG_NAME}{i}"] = env.pop(f"GIT_CONFIG_KEY_{i}", "")
            env[f"{GIT_CFG_VALUE}{i}"] = env.pop(f"GIT_CONFIG_VALUE_{i}", "")
        env[GIT_CFG_COUNT] = env.pop("GIT_CONFIG_COUNT")
        if not env.get("PATH", "").startswith(str(folder) + os.pathsep):
            env["PATH"] = os.pathsep.join([str(folder), *rest])

    def _carry_gh_token(self, env: Dict[str, str]) -> None:
        """Give the agent's GitHub token a name dsh's shell keeps, and put a ``gh`` that
        reads it first on that shell's PATH (see :data:`GH_AUTH_ENV`)."""
        try:
            if self.sandbox is not None:
                # The image's PATH starts with ~/.local/bin; the home is the agent's own.
                self._write_wrapper_in_sandbox()
            elif os.name != "nt":
                folder = self._wrapper_folder()
                # The real gh is looked up without our own folder, so a PATH that already
                # starts with it (a run whose env came from an earlier one) still finds it.
                rest = [part for part in env.get("PATH", "").split(os.pathsep)
                        if part and Path(part) != folder]
                # which(path="") would search the working directory: no PATH, no gh.
                real = shutil.which("gh", path=os.pathsep.join(rest)) if rest else None
                if not real:
                    return                       # no gh to wrap: nothing for it to use
                self._write_executable(folder, "gh", gh_wrapper(real))
                env["PATH"] = os.pathsep.join([str(folder), *rest])
            else:
                return                           # a Windows host shell: no wrapper yet
        except OSError as exc:
            logger.warning("%s: could not write the gh wrapper for dsh (%s); gh in its "
                           "shell will not see the GitHub token", self.alias, exc)
            return
        env[GH_AUTH_ENV] = env["GH_TOKEN"]

    def _write_wrapper_in_sandbox(self) -> None:
        text = gh_wrapper(SANDBOX_GH)
        target = self.sandbox.home_path(".local", "bin", "gh")
        # Bytes, not text: a CRLF copy (an older Windows write) must count as different.
        if not (target.is_file() and not target.is_symlink()
                and target.read_bytes() == text.encode("utf-8")):
            self.sandbox.write_home_file(".local/bin", "gh", text)
            target = self.sandbox.home_path(".local", "bin", "gh")
        if target.is_file():
            target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    @staticmethod
    def _write_executable(folder: Path, name: str, text: str) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / name
        if not (target.is_file() and not target.is_symlink()
                and target.read_bytes() == text.encode("utf-8")):
            temp = folder / f".{name}.{uuid.uuid4().hex}.tmp"
            with open(temp, "x", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
            os.replace(temp, target)
        target.chmod(0o755)

    def _write_patch(self, model: Optional[str], effort: Optional[str]) -> str:
        """Write this run's overlay and return the path the CLI sees it at."""
        text = patch_text(model, effort)
        digest = hashlib.sha256(text.encode()).hexdigest()[:12]
        name = f"{_PATCH_NAME.sub('_', self.alias)[:40] or 'bot'}-{digest}.yml"
        if self.sandbox is not None:
            return self.sandbox.write_home_file(".dsh/swarmly", name, text)
        folder = dsh_home(self._env()) / "swarmly"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / name
        if not (target.is_file() and not target.is_symlink()
                and target.read_text(encoding="utf-8") == text):
            temp = folder / f".{name}.{uuid.uuid4().hex}.tmp"
            with open(temp, "x", encoding="utf-8") as handle:
                handle.write(text)
            os.replace(temp, target)
        return str(target)

    # -- command line -----------------------------------------------------------------
    def _is_headless(self, argv: List[str]) -> bool:
        return (bool(argv) and Path(argv[0].strip("'\"")).stem.lower() == "dsh"
                and "--profile" in argv and argv.index("--profile") + 1 < len(argv)
                and argv[argv.index("--profile") + 1] == "headless")

    def _sessions_supported(self) -> bool:
        """Only the headless profile can be resumed (not a custom wrapper)."""
        template = shlex.split(self.settings.command_template(), posix=(os.name != "nt"))
        return self._is_headless(template) and "--session-id" not in template

    def build_argv(self, prompt: str) -> List[str]:
        argv = SubprocessAdapter.build_argv(self, prompt)
        if not self._is_headless(argv):
            return argv
        at = argv.index("--") if "--" in argv else len(argv) - 1
        head, tail = argv[:at], argv[at:]
        model = effort = None
        for flag in ("--model", "--effort"):
            while flag in head:
                index = head.index(flag)
                value = head[index + 1] if index + 1 < len(head) else None
                del head[index:index + 2]
                if flag == "--model":
                    model = value
                else:
                    effort = EFFORTS.get(str(value or "").lower())
        profile = head.index("--profile") + 2
        head[profile:profile] = ["--patch", self._write_patch(model, effort)]
        session = self._turn_session.get()
        if session is not None and "--json" not in head:
            head.append("--json")
        if session:
            head += ["--session-id", session]
        return head + tail

    # -- output -----------------------------------------------------------------------
    def _is_lost_session_line(self, line: str) -> bool:
        return super()._is_lost_session_line(line) or bool(_WRONG_FOLDER.search(line))

    def failure_summary(self, out: str, err: str, returncode: int) -> str:
        # The folder refusal is a dsh diagnostic, on stderr; stdout can carry the model's
        # own text and tool output, which may quote this wording. The base failure_meta
        # only marks a lost session from this stderr scan (#891).
        for line in err.splitlines():
            if self._is_lost_session_line(line):
                return line.strip()[:200]
        events, final = parse_events(out)
        if final is not None and final.get("reason"):
            return _reason_text(final.get("reason"))[:200]
        for event in reversed(events):
            if event.get("type") == "error" and event.get("message"):
                return str(event["message"])[:200]
        return SubprocessAdapter.failure_summary(self, out, err, returncode)

    def partial_meta(self, out: str, err: str) -> Dict[str, Any]:
        events, final = parse_events(out)
        if not events:
            return {}
        meta: Dict[str, Any] = {}
        session = (final or {}).get("sessionId") or next(
            (e.get("sessionId") for e in events if e.get("type") == "session"), None)
        if session:
            meta["session_id"] = str(session)
        totals: Dict[str, int] = {}
        steps = 0
        last_step: Dict[str, int] = {}
        for event in events:
            if event.get("type") == "status" and event.get("phase") == "step_end":
                steps += 1
                step_usage = usage_tokens(event)
                last_step = step_usage
                for key, value in step_usage.items():
                    totals[key] = totals.get(key, 0) + value
        meta.update(totals)
        input_keys = ("tokens_fresh_in", "tokens_cache_read", "tokens_cache_write")
        if any(isinstance(last_step.get(key), int) for key in input_keys):
            meta["last_input_tokens"] = sum(last_step.get(key, 0) for key in input_keys
                                            if isinstance(last_step.get(key), int))
        if steps:
            meta["num_turns"] = steps
        return meta

    def partial_text(self, out: str) -> str:
        events, final = parse_events(out)
        if final is not None and final.get("text"):
            return str(final["text"]).strip()
        chunks: List[str] = []
        for event in events:
            if event.get("type") == "text":
                piece = event.get("text") or event.get("delta") or event.get("content") or ""
                if piece:
                    chunks.append(str(piece))
        return "".join(chunks).strip()

    def parse_output(self, out: str, duration: float) -> AdapterReply:
        events, final = parse_events(out)
        if not events:
            return AdapterReply(text=self.trim(out.strip()), duration_seconds=duration) \
                if out.strip() else AdapterReply(ok=False, duration_seconds=duration,
                                                 error=f"{self.alias} produced an empty result")
        if final is None:
            return AdapterReply(ok=False, duration_seconds=duration,
                                error=f"{self.alias} streamed no result (the run ended before "
                                      "its final event)")
        meta: Dict[str, Any] = {}
        session = final.get("sessionId") or next(
            (e.get("sessionId") for e in events if e.get("type") == "session"), None)
        if session:
            meta["session_id"] = str(session)
        totals: Dict[str, int] = {}
        steps = 0
        last_step: Dict[str, int] = {}
        for event in events:
            if event.get("type") == "status" and event.get("phase") == "step_end":
                steps += 1
                step_usage = usage_tokens(event)
                last_step = step_usage
                for key, value in step_usage.items():
                    totals[key] = totals.get(key, 0) + value
        meta.update(totals)
        input_keys = ("tokens_fresh_in", "tokens_cache_read", "tokens_cache_write")
        if any(isinstance(last_step.get(key), int) for key in input_keys):
            meta["last_input_tokens"] = sum(last_step.get(key, 0) for key in input_keys
                                            if isinstance(last_step.get(key), int))
        if steps:
            meta["num_turns"] = steps
        reason = final.get("reason")
        if not (isinstance(reason, dict) and reason.get("kind") == "completed"):
            return AdapterReply(ok=False, duration_seconds=duration, meta=meta,
                                error=f"{self.alias} failed: {_reason_text(reason)}")
        text = str(final.get("text") or "").strip()
        if not text:
            return AdapterReply(ok=False, error=f"{self.alias} produced an empty result",
                                duration_seconds=duration, meta=meta)
        return AdapterReply(text=self.trim(text), duration_seconds=duration, meta=meta)
