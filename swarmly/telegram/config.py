"""
Per-agent configuration for the Telegram home channel.

One ``config.yaml`` per agent:

    agent:
      name: example_hermes_bot       # the bot's Telegram username (from @BotFather)
      alias: Hermes                    # the alias used on GitHub, in A2A and in chat
      bot_token: "123456:ABC..."       # or bot_token_env: HERMES_TELEGRAM_BOT_TOKEN
      home_channel_id: -1001234567890  # the group every bot joins and talks in
      admin_user_id: 1234567890        # the human who controls everything
    peers:
      Codex: example_codex_bot              # alias -> Telegram username (no @ needed)
      Antigravity: example_agy_bot
    adapter:
      type: hermes                     # codex | codex_thread | claude | claude_thread | hermes | antigravity | dsh | reasonix | echo | custom
      cwd: /home/user/projects/your-project
      timeout_seconds: 900
    fallback:
      gitbus_poll_minutes: 10          # optional: poll the project's durable git bus every N minutes (0 disables)
      # gitbus_root: /path/to/project  # required for polling: the project whose bus is polled
      # gitbus_ref: origin/main        # ref read for the freshest view (refresh is fetch-only)
    bus:                               # optional: durable-plane transport (default: git)
      # transport: folder              # git | folder | gdrive (see docs/TRANSPORTS.md)
      # folder: ~/GoogleDrive/a2a-bus  # transport: folder -- a synced or shared directory
      # gdrive:                        # transport: gdrive -- the Drive API, no sync client
      #   folder_id: 1AbC...
      #   credentials: ~/.config/a2a/gdrive.json

Identity is the bot token: whoever holds the token *is* that bot in Telegram, so there is
no second authentication layer to configure. The alias is the name everyone else uses.
"""

from __future__ import annotations

import base64
import difflib
import logging
import math
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Tuple

from swarmly.telegram.devenv import DevenvSettings
from swarmly.telegram.devenv import parse_settings as parse_devenv
from swarmly.telegram.governance import DEFAULT_PROTECTED_PATHS, DEFAULT_SECURITY_REVIEW_PATHS
from swarmly.telegram.sandbox import UNSANDBOXABLE_TYPES, SandboxSettings
from swarmly.telegram.sandbox import parse_settings as parse_sandbox

if TYPE_CHECKING:
    from swarmly.telegram.roles import Role

try:                                    # optional dependency of the telegram extra
    import yaml
    HAS_YAML = True
except ImportError:                     # pragma: no cover - exercised on minimal installs
    HAS_YAML = False


logger = logging.getLogger("swarmly.telegram.config")


def load_env(search_paths: Optional[Sequence[Path | str]] = None) -> None:
    """Load variables from ``.env`` beside the config (*search_paths*), then
    ``~/.a2a-telegram.env`` and ``~/.env``, without overriding os.environ."""
    candidates: List[Path] = []
    if search_paths:
        for p in search_paths:
            if p:
                # A folder means its .env (the config's own folder is passed this way and
                # was silently skipped before, since only files were read).
                candidates.append(Path(p) / ".env" if Path(p).is_dir() else Path(p))
    # Review P0-6: never the working directory or its parent. A .env planted in whatever
    # folder the bot was started from (or an agent's workspace) must not set its secrets
    # or NODE_OPTIONS-style variables; the config's own folder and the home files are the
    # operator's.
    candidates.extend([
        Path.home() / ".a2a-telegram.env",
        Path.home() / ".env",
    ])
    seen = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except Exception:
            resolved = path
        if resolved in seen:
            continue
        seen.add(resolved)
        if path.is_file():
            try:
                # Issue #113: utf-8-sig -- a BOM (Notepad et al.) would otherwise turn
                # the first line's key into "\ufeffKEY" and silently drop that entry.
                for line in path.read_text(encoding="utf-8-sig").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("'").strip('"')
                        if k and k not in os.environ:
                            os.environ[k] = v
            except Exception:
                pass


class ConfigError(ValueError):
    """Raised when config.yaml is missing required fields or is internally inconsistent."""


_BOOL_LIMIT_WORDS: Dict[str, bool] = {
    "true": True, "yes": True, "on": True, "1": True,
    "false": False, "no": False, "off": False, "0": False,
}


def _parse_bool(where: str, value: Any) -> bool:
    """Parse a boolean config value explicitly (issue #109, review P1-7).

    ``bool("false")`` is ``True``, so a quoted value that reads as *off* would silently
    turn a switch ON. Accept real bools and the recognised words (true/false, yes/no,
    on/off, 1/0, case-insensitive); reject everything else with the key named.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value in (0, 1):
            return bool(value)
        raise ConfigError(f"{where} must be a boolean — one of true/false, "
                          f"yes/no, on/off, 1/0 (got {value!r})")
    if isinstance(value, str):
        word = value.strip().lower()
        if word in _BOOL_LIMIT_WORDS:
            return _BOOL_LIMIT_WORDS[word]
        raise ConfigError(f"{where} must be a boolean — one of true/false, "
                          f"yes/no, on/off, 1/0 (got {value!r})")
    raise ConfigError(f"{where} must be a boolean (got {value!r})")


def _coerce_bool_limit(key: str, value: Any) -> bool:
    """A bool-typed ``limits`` entry; see :func:`_parse_bool`."""
    return _parse_bool(f"limits.{key}", value)


def _coerce_int_list(key: str, value: Any) -> List[int]:
    """A list-of-integers ``limits`` entry (``limits.cleanup_keep``).

    A bare integer is accepted as a one-item list -- ``cleanup_keep: 42`` is a plausible
    thing to write -- but a string, a float or a bool is not: those are typos, and a silently
    mangled keep list would protect the wrong topic or none.
    """
    if isinstance(value, bool):
        raise ConfigError(f"limits.{key} must be a list of topic ids (got {value!r})")
    if isinstance(value, int):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise ConfigError(f"limits.{key} must be a list of topic ids (got {value!r})")
    ids: List[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ConfigError(f"limits.{key} must be a list of topic ids (got {item!r})")
        ids.append(int(item))
    return ids


def _parse_int(where: str, value: Any, default: int, *, positive: bool = False) -> int:
    """An integer config value, ``default`` when unset. A YAML ``true`` is not a number,
    and ``0`` stays ``0`` (it used to become the default through ``or``)."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ConfigError(f"{where} must be an integer (got {value!r})")
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise ConfigError(f"{where} must be an integer (got {value!r})") from None
    if positive and number <= 0:
        raise ConfigError(f"{where} must be a positive integer (got {value!r})")
    return number


def _parse_float(where: str, value: Any, default: float) -> float:
    """A float config value, ``default`` when unset. A YAML ``true`` is not a number, and
    ``0`` stays ``0`` -- the settings that use this read 0 as "off"."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ConfigError(f"{where} must be a number (got {value!r})")
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        raise ConfigError(f"{where} must be a number (got {value!r})") from None


def _project_setup(key: Any, value: Any) -> Optional[str]:
    """``projects.<key>.setup``: auto, off or a shell command; None when unset."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "auto" if value else "off"
    if not isinstance(value, str):
        raise ConfigError(f"projects.{key}.setup must be auto, off or a shell command")
    return value.strip() or "off"


#: Dashboard v2 §5.1: a project record's three states.
PROJECT_STATES: Tuple[str, ...] = ("active", "paused", "archived")


def _project_members(key: Any, value: Any) -> Dict[str, Dict[str, List[str]]]:
    """``projects.<key>.members``: alias -> ``{"roles": [...]}``, or ``{}`` when unset."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"projects.{key}.members must be a mapping of bot -> {{roles: [...]}}")
    members: Dict[str, Dict[str, List[str]]] = {}
    for alias, spec in value.items():
        name = str(alias or "").strip().lstrip("@")
        if not name:
            raise ConfigError(f"projects.{key}.members has an empty bot name")
        raw_roles = spec.get("roles") if isinstance(spec, dict) else None
        if isinstance(raw_roles, str):
            raw_roles = [raw_roles]
        if not isinstance(raw_roles, list) or not all(isinstance(r, str) for r in raw_roles) \
                or not [r for r in raw_roles if str(r).strip()]:
            raise ConfigError(
                f"projects.{key}.members.{name}.roles must be a list of role names")
        members[name] = {"roles": [str(r).strip() for r in raw_roles if str(r).strip()]}
    return members


#: Review P1-7: the keys each section of the transport config is read for. Anything else
#: is reported by :func:`unknown_keys` (and ``swarmly-telegram check``) instead of being
#: ignored without a word. ``peers`` maps free-form aliases and ``limits`` is checked
#: against :class:`ChannelLimits`.
KNOWN_KEYS: Dict[str, Tuple[str, ...]] = {
    "": ("agent", "peers", "adapter", "limits", "fallback", "bus", "projects", "workspace",
         "github", "control", "desk", "web", "public_redactions", "swarm", "state", "security",
         "sandbox", "owed", "governance", "devenv"),
    "agent": ("name", "alias", "bot_token", "bot_token_env", "home_channel_id",
              "admin_user_id", "maintainer_username", "allowed_users", "git_name",
              "git_email", "role"),
    "adapter": ("type", "cwd", "timeout_seconds", "stall_seconds", "command", "extra_env",
                "max_output_chars", "enabled", "conversation", "conversation_id",
                "reply_state_path", "reply_timeout_seconds", "permissions", "model",
                "allow_commands", "pass_env", "effort", "git_sync", "session_token_limit",
                "session_turn_limit", "claude_reviews", "review_model", "review_effort",
                "review_timeout_seconds"),
    "bus": ("repo", "ref", "poll_minutes", "enabled", "verify_settle_seconds", "transport",
            "folder", "gdrive", "swarm", "swarm_agent", "allow_unsigned", "senders",
            "mirror_handoffs"),
    "fallback": ("gitbus_root", "gitbus_ref", "gitbus_poll_minutes"),
    "projects": ("repo", "cwd", "topics", "worktrees", "reply_chars", "enabled", "state",
                 "members", "setup", "effort_max", "clean_names",
                 "placement_guard", "speaker_icons"),
    "devenv": ("setup", "timeout", "wait"),
    "workspace": ("root",),
    "owed": ("adopt_max_age_hours", "unreachable_checks", "max_age_days", "max_lifetime_wakes"),
    "governance": ("protected_paths",),
    "security": ("honeytokens", "honeytokens_file", "quarantine_host", "host_secret",
                 "review_paths", "admin_public_key", "admin_signing_key_env"),
    "sandbox": ("backend", "image", "home", "mounts", "env", "docker", "network", "memory",
                "cpus", "pids_limit", "ports", "user"),
    "github": ("login", "logins", "admin_logins", "trusted_logins", "token_env",
               "poll_minutes", "mark_read", "tracking_label", "backlog_hours"),
    # issue #117: where the pinned dashboard lives -- it rides the heartbeat, so no interval
    "control": ("chat_id", "topic_id"),
    # dashboard v2 §3.3: the standalone desk's Telegram identity
    "desk": ("user_id",),
    # issue #240: the local read-only web page, off unless the operator turns it on
    "web": ("enabled", "port", "public_host", "init_max_age", "read_max_age"),
    "swarm": ("succession",),
    # topic registry, phase 1: the shared state store, off unless the operator says.
    # #472: `lease`, `owed`, `links` and `routing` are accepted-and-ignored, so they stay listed
    # here rather than counting as unknown keys (config.py warns about each one it sees).
    "state": ("backend", "mode", "heartbeat_minutes", "lease", "links", "routing", "owed",
              "dir"),
}


def unknown_keys(data: Dict[str, Any]) -> List[str]:
    """One line per config key the loader does not read, with the closest known key."""
    found: List[str] = []

    def report(section: str, keys: Any, known: Tuple[str, ...]) -> None:
        for key in keys:
            if str(key) in known:
                continue
            where = f"{section}.{key}" if section else str(key)
            close = difflib.get_close_matches(str(key), known, n=1)
            hint = f" (did you mean {section + '.' if section else ''}{close[0]}?)" \
                if close else ""
            found.append(f"{where}: unknown key, ignored{hint}")

    report("", data, KNOWN_KEYS[""])
    for section in ("agent", "adapter", "bus", "fallback", "workspace", "github", "swarm",
                    "security", "sandbox", "owed", "governance", "desk"):
        raw = data.get(section)
        if isinstance(raw, dict):
            report(section, raw, KNOWN_KEYS[section])
    projects_raw = data.get("projects")
    if isinstance(projects_raw, dict):
        for proj_key, proj_dict in projects_raw.items():
            if isinstance(proj_dict, dict):
                report(f"projects.{proj_key}", proj_dict, KNOWN_KEYS["projects"])
    limits_raw = data.get("limits")
    if isinstance(limits_raw, dict):
        report("limits", limits_raw, tuple(f.name for f in fields(ChannelLimits)))
    return found


#: Headroom kept between agy's own ``--print-timeout`` and the adapter's outer
#: ``timeout_seconds``, so the CLI exits with its own result before the hard kill (#856).
ANTIGRAVITY_PRINT_MARGIN_SECONDS = 120


def antigravity_print_timeout(timeout_seconds: int) -> str:
    """The ``--print-timeout`` value for agy, derived from the turn's ``timeout_seconds``.

    It stays below the outer timeout with a margin (at most two minutes) so a print
    timeout exits cleanly with its error/task and partial answer instead of being killed
    by the outer cap (#856)."""
    total = max(1, int(timeout_seconds))
    margin = min(ANTIGRAVITY_PRINT_MARGIN_SECONDS, max(1, total // 10))
    limit = max(1, total - margin)
    if limit < 60:
        return f"{limit}s"
    return f"{limit // 60}m"


DEFAULT_COMMANDS: Dict[str, str] = {
    # {prompt} is substituted with the incoming message text; {permissions} with the
    # adapter.permissions flags below; {model} with adapter.model's flag and {effort} with
    # adapter.effort's flag, when set. {print_timeout} follows adapter.timeout_seconds
    # (antigravity: agy's own --print-timeout, kept under the outer timeout, #856).
    # --skip-git-repo-check: a bot's working folder need not be a git repository.
    "codex": "codex exec --skip-git-repo-check {model} {effort} {permissions} {prompt}",
    "hermes": "hermes -z {prompt}",
    "claude": "claude -p --output-format json {model} {effort} {permissions} -- {prompt}",
    # claude_thread adds --resume/--session-id itself (swarmly/telegram/adapters/claude.py).
    "claude_thread": "claude -p --output-format json {model} {effort} {permissions} -- {prompt}",
    "antigravity": "agy -p {prompt} {model} {effort} --print-timeout {print_timeout} "
                   "--dangerously-skip-permissions",
    # Reasonix (DeepSeek): '--' ends its flags, so a prompt starting with '-' stays the task.
    "reasonix": "reasonix run -p --output-format text {model} {effort} {permissions} -- "
                "{prompt}",
    # DeepSeek Harness: no --model flag; the dsh adapter turns {model} and {effort} into a
    # profile patch (swarmly/telegram/adapters/dsh.py). '--' keeps a '-' prompt the task.
    "dsh": "dsh --profile headless --json {model} {effort} {permissions} -- {prompt}",
    "echo": "",                          # in-process, never spawns anything
}

#: adapter.permissions: how much the agent may do without asking. Nobody can answer a
#: permission prompt in a headless run, so anything not allowed is silently refused.
#:   strict   - edit files in the working directory only; no shell (Claude), no network (Codex)
#:   standard - also git (including push/pull), Python, pytest, pip/uv, read-only shell
#:              commands and web fetches (Claude); network access in the sandbox (Codex).
#:              Python and pip run arbitrary code: this is code execution, not a boundary
#:   full     - no permission checks and no sandbox. Use on a dedicated machine, VM or
#:              container only: anyone who can message the bot can make it run anything.
#: Reasonix: strict lets edits through and refuses shell commands; standard (its ``auto``)
#: runs any command its own rules do not deny; full is ``bypassPermissions``. A headless
#: ``reasonix run`` refuses whatever would need approval rather than waiting.
#: Antigravity's default command skips approvals (agy -p cannot ask); an explicit
#: adapter.command decides for itself. Hermes has no flags.
PERMISSION_LEVELS = ("strict", "standard", "full")
#: The default is full, the owner's call: agents that can pull, commit, push and run gh out
#: of the box (a sandboxed Codex could neither pull, commit nor push: workspace-write keeps
#: .git read-only and cannot start git's credential helper). Anyone who can reach a bot can
#: then run anything on its host, so the docs require a private group and a private bus
#: repository. Set strict or standard per bot to narrow it.
DEFAULT_PERMISSIONS = "full"
#: Per-type defaults when adapter.permissions is not set (none differ today).
DEFAULT_PERMISSIONS_BY_TYPE: Dict[str, str] = {}


def default_permissions(adapter_type: str) -> str:
    """adapter.permissions when the config leaves it out."""
    return DEFAULT_PERMISSIONS_BY_TYPE.get(adapter_type, DEFAULT_PERMISSIONS)
_CLAUDE_STANDARD_TOOLS = ",".join(
    [f"{shell}({cmd}:*)" for shell in ("Bash", "PowerShell")
     for cmd in ("git", "python", "python3", "py", "pytest", "pip", "uv")]
    + [f"Bash({cmd}:*)" for cmd in ("ls", "cat", "head", "tail", "grep", "rg", "find", "wc",
                                    "diff")]
    + [f"PowerShell({cmd}:*)" for cmd in ("Get-ChildItem", "Get-Content", "Select-String",
                                          "Get-Location")]
    + ["WebFetch", "WebSearch"])
PERMISSION_FLAGS: Dict[str, Dict[str, str]] = {
    "codex": {
        "strict": "--sandbox workspace-write",
        "standard": "--sandbox workspace-write -c sandbox_workspace_write.network_access=true",
        "full": "--dangerously-bypass-approvals-and-sandbox",
    },
    "claude": {
        "strict": "--permission-mode acceptEdits",
        "standard": f"--permission-mode acceptEdits --allowedTools {_CLAUDE_STANDARD_TOOLS}",
        "full": "--permission-mode bypassPermissions",
    },
}
PERMISSION_FLAGS["claude_thread"] = PERMISSION_FLAGS["claude"]
# From Reasonix 2.35's source (internal/frontend/cli/cli.go, session/control/approval.go):
# a headless run never prompts; ``ask`` refuses, acceptEdits is ask plus the file-edit tools,
# auto allows what its rules do not deny, bypassPermissions skips approvals (its help says
# the OS sandbox, where the platform has one, and deny rules still apply).
PERMISSION_FLAGS["reasonix"] = {
    "strict": "--permission-mode acceptEdits",
    "standard": "--permission-mode auto",
    "full": "--permission-mode bypassPermissions",
}
# DeepSeek Harness 0.2.2's presets (dsh-permission-presets): read-only, workspace-write
# (writes in the working folder, commands in its own OS sandbox) and danger-full-access.
# Headless cannot answer an approval, so every level passes --approval-policy never: what
# would need one is refused. dsh has nothing between workspace-write and full access.
PERMISSION_FLAGS["dsh"] = {
    "strict": "--permission-mode workspace-write --approval-policy never",
    "standard": "--permission-mode workspace-write --approval-policy never",
    "full": "--permission-mode danger-full-access --approval-policy never",
}

#: adapter.model and ``/model``: one model name, never a flag or a second argument.
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\[\]/-]*")
#: An Antigravity engine name as ``agy models`` prints it -- ``Gemini 3.1 Pro (High)``
#: (docs/telegram/SETUP-ANTIGRAVITY.md): mixed case, digits, dots, parentheses and single
#: spaces between words. No leading dash (a flag), no quote, no shell metacharacter and no
#: control character: it reaches the command line as one argv token (issue #10).
#: One word of an engine name: letters, digits, dots, hyphens, ``+``, with an optional
#: trailing "(Qualifier)" -- never a leading dash (a flag), a quote or a metacharacter.
_AGY_WORD = r"[A-Za-z0-9][A-Za-z0-9._+-]*(?: \([A-Za-z0-9][A-Za-z0-9._+-]*\))?"
_AGY_MODEL = re.compile(rf"{_AGY_WORD}(?: {_AGY_WORD})*")
_AGY_MODEL_TYPES = ("antigravity", "antigravity_thread")
#: Adapter types whose default command takes a model.
MODEL_TYPES = ("codex", "claude", "claude_thread", "reasonix", "dsh", "antigravity")
#: adapter.effort: the reasoning effort, mapped onto each CLI's own flag. Codex has no max.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
EFFORT_FLAGS: Dict[str, str] = {
    "codex": "-c model_reasoning_effort={effort}",
    "claude": "--effort {effort}",
    "claude_thread": "--effort {effort}",
    "antigravity": "--effort {effort}",
    "reasonix": "--effort {effort}",
    # dsh has off|low|high|max: medium runs as high and xhigh as max (adapters/dsh.py).
    "dsh": "--effort {effort}",
}


def effort_problem(adapter_type: str, effort: str) -> Optional[str]:
    """Why ``effort`` cannot be set for this adapter, or None."""
    if adapter_type not in EFFORT_FLAGS:
        return f"the {adapter_type} adapter has no effort setting"
    if effort not in EFFORT_LEVELS:
        return f"effort must be one of {', '.join(EFFORT_LEVELS)} (got {effort!r})"
    if adapter_type.startswith("codex") and effort == "max":
        return "Codex has no max effort: use low, medium, high or xhigh"
    return None
_CLAUDE_MODEL_ALIASES = ("best", "opus", "sonnet", "haiku", "opusplan")


def model_name_ok(adapter_type: str, name: str) -> bool:
    """Whether ``name`` is one model name for this adapter's CLI.

    The generic form (``MODEL_NAME``) covers Claude, Codex and Reasonix ids. Antigravity
    also takes the engine names ``agy models`` prints, which carry spaces and parentheses
    (``Gemini 3.1 Pro (High)``) -- still one name, never a flag or a second argument.
    """
    if adapter_type in _AGY_MODEL_TYPES and _AGY_MODEL.fullmatch(name):
        return True
    return bool(MODEL_NAME.fullmatch(name))


def model_problem(adapter_type: str, name: str) -> Optional[str]:
    """Why ``name`` is not a model this adapter's CLI runs, or None when it is.

    A runtime ``/model`` only switches within the bot's own CLI: Claude Code takes its
    aliases (opus, sonnet, haiku, best, opusplan, optionally with [1m]) and claude-* names;
    Codex takes gpt-*, o<digit>* and codex-* names. A typo is refused here rather than
    failing every later turn.
    """
    if not model_name_ok(adapter_type, name):
        return f"{name!r} is not one model name"
    lower = name.lower()
    if adapter_type.startswith("claude"):
        base = lower[:-4] if lower.endswith("[1m]") else lower
        if base in _CLAUDE_MODEL_ALIASES or base.startswith("claude-"):
            return None
        return (f"{name!r} is not a Claude model: use {', '.join(_CLAUDE_MODEL_ALIASES)} "
                "or a claude-* name")
    if adapter_type.startswith("codex"):
        if re.match(r"(gpt-|o\d|codex-)", lower):
            return None
        return f"{name!r} is not a Codex model: use a gpt-*, o3/o4-* or codex-* name"
    if adapter_type in _AGY_MODEL_TYPES:
        # An id or an engine name from `agy models`: gemini-3.8-flash-high,
        # 'Gemini 3.1 Pro (High)'. Case, spaces and parentheses are part of the name there.
        if model_name_ok(adapter_type, name):
            return None
        return (f"{name!r} is not an Antigravity model: see `agy models` "
                f"(e.g. gemini-3.8-flash-high or 'Gemini 3.1 Pro (High)')")
    if adapter_type == "reasonix":
        # A provider name from reasonix.toml (deepseek-flash, deepseek-pro, ...). Reasonix
        # names are lowercase; this refuses the other CLIs' names and obvious typos of case.
        if re.fullmatch(r"[a-z0-9][a-z0-9._-]*", name) and not re.match(
                r"(claude-|gpt-|o\d|codex-)", name) and name not in _CLAUDE_MODEL_ALIASES:
            return None
        return (f"{name!r} is not a Reasonix provider name: use one from reasonix.toml, "
                "e.g. deepseek-flash or deepseek-pro")
    if adapter_type == "dsh":
        # A DeepSeek model id (deepseek-flash, deepseek-v4-pro): lowercase, deepseek-*.
        if re.fullmatch(r"deepseek-[a-z0-9][a-z0-9._-]*", name):
            return None
        return (f"{name!r} is not a DeepSeek model: use a deepseek-* id, "
                "e.g. deepseek-flash or deepseek-v4-pro")
    return f"the {adapter_type} adapter has no model setting"


@dataclass
class AgentIdentity:
    """Who this agent is, on Telegram and everywhere else."""

    alias: str
    name: str                            # Telegram bot username
    bot_token: str = ""
    home_channel_id: Optional[int] = None
    admin_user_id: Optional[int] = None
    maintainer_username: Optional[str] = None  # optional: the human's @handle, used in routing prompts
    allowed_users: List[str] = field(default_factory=list)   # other people who may start turns
    git_name: Optional[str] = None       # commits are authored by the agent
    git_email: Optional[str] = None
    role: Optional[str] = None           # coordinator, developer, ... or a role file (roles/)

    def __post_init__(self) -> None:
        if not self.alias:
            raise ConfigError("agent.alias is required (e.g. 'Hermes')")
        if not self.name:
            raise ConfigError("agent.name is required (the bot username from @BotFather)")

    @property
    def git_identity(self) -> "tuple":
        """``(name, email)`` every commit this agent makes should carry.

        An agent authors its own commits — the human is not the author of work an agent did.
        The default is the alias plus a non-routable address; set ``agent.git_email`` to a
        GitHub machine account's noreply address if the commits should link to that account.
        """
        name = self.git_name or self.alias
        email = self.git_email or f"{self.alias.strip().lower()}@a2a.local"
        return name, email

    @property
    def username(self) -> str:
        return self.name if self.name.startswith("@") else f"@{self.name}"

    def token_is_present(self) -> bool:
        return bool(self.bot_token)


@dataclass
class AdapterSettings:
    """How incoming chat text is handed to the underlying agent runtime."""

    type: str = "echo"
    cwd: Optional[str] = None
    timeout_seconds: int = 900
    stall_seconds: Optional[float] = None
    command: Optional[str] = None        # overrides the default template for the type
    extra_env: Dict[str, str] = field(default_factory=dict)
    max_output_chars: int = 3500
    enabled: bool = True
    conversation: Optional[str] = None   # optional conversation ID or title for stateful runtimes
    reply_state_path: Optional[str] = None  # codex_thread durable inbox/outbox; default beside config
    reply_timeout_seconds: int = 600
    permissions: Any = None              # strict | standard | full; None: default_permissions
    model: Optional[str] = None          # codex / claude: the model to run (-m / --model)
    effort: Optional[str] = None         # reasoning effort: low | medium | high | xhigh | max
    #: #1083: Claude reviews through the pr-reviewer subagent (default off); its own model
    #: and effort when set, else the bot's own turn model/effort.
    claude_reviews: bool = False
    review_model: Optional[str] = None
    review_effort: Optional[str] = None
    #: The review turn's own longer limit; None follows a default above timeout_seconds.
    review_timeout_seconds: Optional[int] = None
    allow_commands: List[str] = field(default_factory=list)  # claude standard: more commands
    #: Review P0-6: variables the runtime gets although their names look like secrets
    #: (see SECRET_ENV in adapters/base.py), e.g. a doorbell token Codex hands to its MCP server.
    pass_env: List[str] = field(default_factory=list)
    #: Fetch and fast-forward the checkout before each turn, from outside the agent's
    #: sandbox (git_sync.py). None: on for every runtime (agents rarely pull on their own).
    git_sync: Optional[bool] = None
    #: Input tokens a topic's resumed session may reach before the next turn starts a new
    #: one from the topic's recap (task, progress, latest). None: the runtime's default
    #: (Codex: 10M); 0: never.
    session_token_limit: Optional[int] = None
    session_turn_limit: Optional[int] = None

    def __post_init__(self) -> None:
        names = self.pass_env or []
        if isinstance(names, str) or not isinstance(names, (list, tuple)) or not all(
                isinstance(n, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", n.strip())
                for n in names):
            raise ConfigError("adapter.pass_env must be a list of environment variable names")
        self.pass_env = [n.strip() for n in names]
        commands = self.allow_commands or []
        if isinstance(commands, str) or not isinstance(commands, (list, tuple)):
            raise ConfigError("adapter.allow_commands must be a list of command names")
        for cmd in commands:
            if not isinstance(cmd, str):   # YAML null / 7 / true: not a command name
                raise ConfigError(f"adapter.allow_commands: {cmd!r} is not one command name")
        self.allow_commands = [cmd.strip() for cmd in commands if cmd.strip()]
        for cmd in self.allow_commands:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", cmd):
                raise ConfigError(f"adapter.allow_commands: {cmd!r} is not one command name")
        if self.effort is not None:
            self.effort = str(self.effort).strip().lower() or None
            problem = self.effort and effort_problem(self.type, self.effort)
            if problem:
                raise ConfigError(f"adapter.effort: {problem}")
        if self.model is not None:
            self.model = str(self.model).strip() or None
            if self.model and not model_name_ok(self.type, self.model):
                raise ConfigError(f"adapter.model must be one model name (got {self.model!r})")
        self.claude_reviews = bool(self.claude_reviews)
        if self.review_model is not None:
            self.review_model = str(self.review_model).strip() or None
            if self.review_model and not model_name_ok(self.type, self.review_model):
                raise ConfigError(
                    f"adapter.review_model must be one model name (got {self.review_model!r})")
        if self.review_effort is not None:
            self.review_effort = str(self.review_effort).strip().lower() or None
            problem = self.review_effort and effort_problem(self.type, self.review_effort)
            if problem:
                raise ConfigError(f"adapter.review_effort: {problem}")
        if self.review_timeout_seconds is not None:
            try:
                self.review_timeout_seconds = int(self.review_timeout_seconds)
            except (TypeError, ValueError):
                raise ConfigError("adapter.review_timeout_seconds must be a whole number "
                                  "of seconds") from None
            if self.review_timeout_seconds <= 0:
                raise ConfigError("adapter.review_timeout_seconds must be positive")
        # Only a missing key means the default: YAML reads off/no/false/0 as a bool or number,
        # and a config that reads "turn it off" must not silently get standard.
        if self.permissions is None:
            self.permissions = default_permissions(self.type)
        if not isinstance(self.permissions, str):
            raise ConfigError(f"adapter.permissions must be one of {', '.join(PERMISSION_LEVELS)} "
                              f"(got {self.permissions!r}; quote it in YAML)")
        self.permissions = self.permissions.strip().lower()
        if self.permissions not in PERMISSION_LEVELS:
            raise ConfigError(f"adapter.permissions must be one of {', '.join(PERMISSION_LEVELS)} "
                              f"(got {self.permissions!r})")

    @property
    def syncs_git(self) -> bool:
        """Whether the transport keeps this agent's checkout current (``git_sync``)."""
        if self.git_sync is not None:
            return bool(self.git_sync)
        return self.type != "echo" and not self.command

    @property
    def model_switchable(self) -> bool:
        """Whether the model is set by this config (codex, claude, claude_thread with the
        default command), so ``/model`` can change it; an explicit adapter.command wins."""
        return not self.command and self.type in MODEL_TYPES

    def command_template(self, model: Optional[str] = None,
                         effort: Optional[str] = None) -> str:
        """The command line to run, with ``model`` (a runtime ``/model`` choice) in place of
        adapter.model. An explicit adapter.command wins and ignores permissions and models."""
        if self.command:
            return self.command
        if self.type not in DEFAULT_COMMANDS:
            raise ConfigError(
                f"unknown adapter type '{self.type}'; known types: {sorted(DEFAULT_COMMANDS)}. "
                f"Provide adapter.command to use a custom command line.")
        template = DEFAULT_COMMANDS[self.type]
        if not template:
            raise ConfigError(f"adapter type '{self.type}' has no command template")
        flags = PERMISSION_FLAGS.get(self.type, {}).get(self.permissions, "")
        if self.allow_commands and self.permissions == "standard" \
                and self.type.startswith("claude"):
            extra = [f"{shell}({cmd}:*)" for cmd in self.allow_commands
                     for shell in ("Bash", "PowerShell")]
            flags = flags.replace(_CLAUDE_STANDARD_TOOLS,
                                  ",".join([_CLAUDE_STANDARD_TOOLS, *extra]))
        # A runtime choice comes from a state file the agent may be able to write: one that
        # is not a single model name must never reach the command line.
        if model is not None and not model_name_ok(self.type, model):
            model = None
        model = model or self.model
        model_flag = ""
        if model:
            if not MODEL_NAME.fullmatch(model):
                # Antigravity engine names carry spaces: 'Gemini 3.1 Pro (High)' must reach
                # `agy` as ONE argv token, not five (issue #10).
                model = f"'{model}'"
            model_flag = f"-m {model}" if self.type.startswith("codex") else f"--model {model}"
        # A runtime /reasoning choice comes from a state file too: only a known level.
        if effort is not None and effort_problem(self.type, effort):
            effort = None
        effort = effort or self.effort
        effort_flag = ""
        if effort and self.type in EFFORT_FLAGS:
            effort_flag = EFFORT_FLAGS[self.type].format(effort=effort)
        template = (template.replace("{permissions}", flags).replace("{model}", model_flag)
                    .replace("{effort}", effort_flag)
                    .replace("{print_timeout}", antigravity_print_timeout(self.timeout_seconds)))
        return " ".join(template.split())


BUSY_BEHAVIORS = ("queue", "drop", "notice")
MULTI_MENTIONS = ("first", "all")
#: ``limits.strangers``: whether a person other than the admin, the maintainer and
#: ``agent.allowed_users``, or a bot that is not a peer, can start a turn. A bot runs
#: commands on its machine (adapter.permissions), so by default they cannot.
STRANGERS = ("ignore", "answer")
#: ``limits.general_turns`` (topic registry, phase 4): "allow" keeps today's behaviour;
#: "never" makes General and Swarm pulse transport-only -- no model turn ever runs there,
#: work a person types in General gets a topic of its own, and an own brief with no topic
#: goes to the last work topic or nowhere.
GENERAL_TURNS = ("allow", "never")
#: Adapters whose every turn continues one shared conversation: no parallel topics.
#: ``antigravity`` is deliberately not here (#67): the adapter keeps one conversation per
#: topic (``_topic_conversations``), exactly as ``claude_thread`` and Reasonix do, so
#: ``max_parallel_turns > 1`` is safe for it -- unless a single conversation is *pinned*,
#: which :func:`pinned_conversation` catches below.
SINGLE_SESSION_ADAPTERS = ("antigravity_thread", "codex_thread")
#: Adapters that keep one conversation per topic, so parallel turns are safe while nothing
#: pins a single conversation.
PER_TOPIC_CONVERSATION_ADAPTERS = ("antigravity",)
#: Where an Antigravity/Claude adapter notes the conversation the CLI is working in.
ACTIVE_CONVERSATION_FILENAME = ".active_conversation"
#: The ways an ``agy`` command line names a conversation. ``-c`` is the short alias for
#: ``--continue`` and takes no value, so it is not one of the "next token is the id" forms.
#: Defined here, not in the adapter, so the loader can refuse parallel topics for a pinned
#: conversation without importing an adapter (which imports this module).
CONVERSATION_FLAGS = ("--conversation", "-c", "--continue")


def command_words(command: str) -> List[str]:
    """``adapter.command`` split the way the argv builder splits it: shlex, in non-POSIX
    mode on Windows (review R5-1), with the quotes that mode keeps removed."""
    try:
        words = shlex.split(command or "", posix=(os.name != "nt"))
    except ValueError:
        words = (command or "").split()
    return [word.strip("'\"") for word in words]


def names_a_conversation(words: Sequence[str]) -> bool:
    """Whether an ``agy`` argv/command already picks a conversation (by id or ``--continue``)."""
    return any(word in CONVERSATION_FLAGS or word.startswith("--conversation=")
               for word in words)


def pinned_conversation(adapter: "AdapterSettings") -> Optional[str]:
    """Why this adapter runs one conversation for everything, or None if it does not.

    An Antigravity-like adapter is per topic only while nothing pins a conversation:
    ``adapter.conversation``, an ``.active_conversation`` file in its working folder, or a
    ``-c``/``--continue``/``--conversation`` flag in ``adapter.command`` all make every topic
    continue the same context, where parallel turns would interleave.
    """
    if (adapter.conversation or "").strip():
        return "adapter.conversation is set"
    cwd = (adapter.cwd or "").strip()
    if cwd:
        try:
            if (Path(cwd) / ACTIVE_CONVERSATION_FILENAME).is_file():
                return f"{ACTIVE_CONVERSATION_FILENAME} is in {cwd}"
        except OSError:                            # unreadable folder: not a pin we can prove
            pass
    if names_a_conversation(command_words(adapter.command or "")):
        return "adapter.command names a conversation (-c/--continue/--conversation)"
    return None
#: Adapters that never touch the working directory: parallel topics are safe without
#: ``limits.allow_shared_cwd``.
NO_FILES_ADAPTERS = ("echo",)
MAX_PARALLEL_TURNS = 8
#: Most parts one reply may be split into, shared by the sender (`split_outgoing`) and the
#: receiver's reassembly (`split_part`), so whatever a transport emits, the other accepts. The
#: default is 4; a larger configured value is clamped here rather than refused at startup.
MAX_REPLY_PARTS = 20


def _is_git_checkout(folder: Optional[str]) -> bool:
    """Whether *folder* is inside a git working tree (#486: where a per-topic copy of it can
    be made). A folder that cannot be asked -- unset, missing, git absent -- is not one."""
    cwd = (folder or "").strip()
    if not cwd:
        return False
    try:
        res = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, check=False, timeout=10)
    except Exception:                              # noqa: BLE001 - no answer is not a checkout
        return False
    return res.returncode == 0 and res.stdout.strip() == "true"


#: How ``check`` finds the other bots on this host: the same ``~/.swarmly/*/config.yaml``
#: layout ``swarmly --cli`` (join.py) writes, one folder per bot.
SIBLING_CONFIG_GLOB = "~/.swarmly/*/config.yaml"
_DESIGN_POINTER = "docs/design/projects-and-topics.md"


def _cwd_key(path: Any) -> str:
    text = str(path or "").strip()
    if not text:
        return ""
    try:
        resolved = Path(text).expanduser().resolve()
    except Exception:                              # noqa: BLE001 - unreadable path: compare text
        resolved = Path(os.path.abspath(os.path.expanduser(text)))
    return os.path.normcase(str(resolved))


def _sibling_config_paths(home: Optional[Path] = None) -> List[Path]:
    root = Path(home).expanduser() if home is not None else Path("~/.swarmly").expanduser()
    try:
        return sorted(root.glob("*/config.yaml")) if root.is_dir() else []
    except OSError:
        return []


def _sibling_bot_config(path: Path) -> Optional[Tuple[str, str]]:
    """``(alias, adapter.cwd)`` from another bot's config.yaml, or None when unreadable."""
    if not HAS_YAML:
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:                              # noqa: BLE001 - a broken sibling is not ours
        return None
    if not isinstance(data, dict):
        return None
    agent = data.get("agent") or {}
    adapter = data.get("adapter") or {}
    if not isinstance(agent, dict) or not isinstance(adapter, dict):
        return None
    alias = str(agent.get("alias") or agent.get("name") or path.parent.name).strip().lstrip("@")
    cwd = str(adapter.get("cwd") or "").strip()
    if not alias or not cwd:
        return None
    return alias, cwd


def same_host_cwd_problems(config: Any, *, home: Optional[Path] = None) -> List[str]:
    """Problems with two bots on this host sharing one ``adapter.cwd`` (#819).

    Reads every ``~/.swarmly/*/config.yaml`` the way ``join.py`` finds sibling bots, plus
    the current config (skipped by its resolved source path or its alias/name).
    """
    my_cwd = str(getattr(getattr(config, "adapter", None), "cwd", "") or "").strip()
    if not my_cwd:
        return []
    my_key = _cwd_key(my_cwd)
    if not my_key:
        return []
    identity = getattr(config, "identity", None)
    me = str(getattr(identity, "alias", "") or getattr(identity, "name", "") or "this bot").strip()
    my_names = {
        str(getattr(identity, "alias", "") or "").strip().lstrip("@").lower(),
        str(getattr(identity, "name", "") or "").strip().lstrip("@").lower(),
    }
    my_names.discard("")
    source = getattr(config, "source_path", None)
    my_source: Optional[Path] = None
    if source is not None:
        try:
            my_source = Path(source).expanduser().resolve()
        except OSError:
            my_source = Path(source)
    problems: List[str] = []
    for path in _sibling_config_paths(home):
        try:
            resolved_path = path.expanduser().resolve()
        except OSError:
            resolved_path = path
        if my_source is not None and resolved_path == my_source:
            continue
        info = _sibling_bot_config(path)
        if info is None:
            continue
        other, other_cwd = info
        if other.lower() in my_names:
            continue
        if _cwd_key(other_cwd) != my_key:
            continue
        problems.append(
            f"adapter.cwd {my_cwd} of {me} is the same cwd as {other} on this host: each bot "
            f"on one host needs its own plain folder (found by reading "
            f"{SIBLING_CONFIG_GLOB}; see {_DESIGN_POINTER})")
    return problems


def cwd_checkout_warning(config: Any) -> Optional[str]:
    """The warning for a bot whose ``adapter.cwd`` is itself a git checkout (#819)."""
    cwd = str(getattr(getattr(config, "adapter", None), "cwd", "") or "").strip()
    if not cwd:
        return None
    path = Path(cwd).expanduser()
    try:
        checkout = (path / ".git").exists()
    except OSError:
        checkout = False
    if not checkout:
        return None
    return (f"adapter.cwd {cwd} is itself a git checkout: point adapter.cwd at a plain folder "
            f"(not a checkout); projects live in <cwd>/<name> (see {_DESIGN_POINTER})")


def parallel_problem(adapter: "AdapterSettings", limits: "ChannelLimits", n: Any) -> Optional[str]:
    """Why *n* cannot be used as ``limits.max_parallel_turns``, or None when it is valid (#491).

    The same checks for config.yaml and the live /parallel setting (AGENTS.md §6):
    - a positive whole number at most MAX_PARALLEL_TURNS (8);
    - above 1: needs an adapter that keeps one session per discussion (not single-session);
    - above 1: no pinned conversation;
    - above 1: adapter.cwd is a git checkout unless allow_shared_cwd is true.
    """
    if isinstance(n, bool) or not isinstance(n, int):
        try:
            val = int(str(n).strip())
        except (TypeError, ValueError):
            return f"limits.max_parallel_turns must be a whole number (got {n!r})"
    else:
        val = n
    if val < 1:
        return f"limits.max_parallel_turns must be at least 1 (got {val!r})"
    if val > MAX_PARALLEL_TURNS:
        return f"limits.max_parallel_turns must be at most {MAX_PARALLEL_TURNS} (got {val!r})."
    if val > 1 and adapter.type in SINGLE_SESSION_ADAPTERS:
        return (f"limits.max_parallel_turns > 1 needs an adapter that keeps one session per "
                f"discussion (or none); {adapter.type!r} keeps a single conversation, so "
                "parallel turns would interleave in it. Use 1.")
    if val > 1 and adapter.type in PER_TOPIC_CONVERSATION_ADAPTERS:
        pinned = pinned_conversation(adapter)
        if pinned:
            return (f"limits.max_parallel_turns > 1 needs one conversation per discussion, "
                    f"but this {adapter.type!r} adapter pins a single one ({pinned}), so "
                    "parallel turns would interleave in it. Use 1, or drop the pinned "
                    "conversation.")
    if (val > 1 and adapter.type not in NO_FILES_ADAPTERS
            and not getattr(limits, "allow_shared_cwd", False) and not _is_git_checkout(adapter.cwd)):
        return (f"limits.max_parallel_turns > 1 gives every topic its own working copy, but "
                f"{adapter.cwd or '.'} is not a git checkout, so no copy can be made there and "
                f"several {adapter.type!r} turns would run in the same directory, where they can "
                "overwrite each other's edits. Point adapter.cwd at a git checkout, set "
                "limits.allow_shared_cwd: true to accept the sharing, or use 1.")
    return None


@dataclass
class ChannelLimits:
    """Pacing and size limits — by default sends at least 3 s apart (per topic when topics
    run in parallel, with the whole bot under Telegram's group limit)."""

    max_message_chars: int = 4096
    min_seconds_between_messages: float = 3.0            # at least 3s apart (per topic at N>1)
    max_messages_per_minute: int = 18                   # max 18 msg/min (per topic at N>1)
    max_group_messages_per_minute: int = 1              # Backward-compatible alias
    max_agent_turns: int = 6                            # deprecated no-op: guard removed; loop safety is routing (PROTOCOL.md §8)
    respond_without_mention: bool = False
    require_admin_for_broadcast: bool = True
    min_seconds_between_agent_turns: float = 60.0       # bot-to-bot cooldown, General only (topics: peer cap)
    send_loop_notice: bool = False                      # Silently quiet by default; do not post alert to channel
    ack_ttl_seconds: float = 1800.0                     # v1.1 §5: REQUEST ack deadline before the escalation ladder
    commands_enabled: bool = True                       # v1.1 §6: answer /ping /status /diag without waking the adapter
    auto_freeze_on_quota: bool = True                   # #49: self-freeze after repeated quota-signature adapter failures
    quota_freeze_threshold: int = 3                     # consecutive quota failures before the auto-freeze
    quota_retry_minutes: float = 60.0                   # a quota freeze whose error gives no reset time ends after this
    overdue_alert_cap: int = 2                          # #49: max overdue alerts per ticket
    overdue_digest_threshold: int = 3                   # #49: one digest alert when this many tickets are open for one recipient
    busy_behavior: str = "queue"                        # addressed msg during an in-flight turn: "queue" (run it next), "drop" (silent) or "notice" (drop, one log line/window)
    busy_notice_window_seconds: float = 900.0           # #9: at most one busy-drop notice per window (15 min)
    busy_queue_max: int = 12                            # "queue": messages waiting behind the current turn; more are held
    #: #184: the held queue's own ceiling. Overflow past ``busy_queue_max`` is *held* rather than
    #: dropped, so it needs a second bound -- a transport stuck for hours must not grow its memory
    #: and its inbox without limit. At the ceiling the oldest are kept and the new arrival is the
    #: one dropped (with a word in the topic), which is the order the queue is drained in anyway.
    busy_held_max: int = 50                             # matches the inbox's own MAX_ENTRIES
    max_parallel_turns: int = 1                         # forum topics running a turn at once
    #: #827 / #531: monitoring wake turns one project may spend per hour (0 = no wakes).
    monitor_turns_per_hour: int = 4
    allow_shared_cwd: bool = False                      # opt in: parallel topics may share a folder
    max_peer_turns_per_topic: int = 8                   # peer turns in a row per forum topic
    work_in_topics: bool = True                         # General is for setup; work moves to a topic
    handoff_nudge_minutes: float = 10.0                 # a hand-off with no word from its bot: remind it, then the admin; 0 = off
    max_reply_parts: int = 4                            # a long reply is split into at most this many messages
    #: Issue #86: how large a coordinator's ``ROUND_STATE`` block may be, in characters. It
    #: is carried inside a reply but is not part of the reply budget, and it is stripped
    #: before posting. A six-item round with heads and verdicts is ~2,000 characters, so the
    #: ceiling is generous by design: too small a value silently refuses a real round.
    round_state_chars: int = 8000
    #: Round 5.5 (#215): how many `WAKE` lines one reply may carry. The lines no longer arm
    #: timers -- each becomes a row -- so this bounds the work one reply can add, not a timer
    #: count. `wake_max`, `wake_tick_seconds` and `wake_check_seconds` are gone with the timers.
    wake_max_per_reply: int = 3
    #: Round 5.5 (#161): a running turn whose CLI has written nothing for this many minutes is
    #: reported as `stuck (silent Nm)` by the snapshot and the pulse. Liveness only: 0 turns
    #: the report off, and nothing here ever starts a turn.
    turn_silence_minutes: float = 5.0
    #: ... and once it has been silent this many minutes the turn is killed through the /stop
    #: path, with one line in its topic. 0 (the default) never kills on silence.
    turn_silence_kill_minutes: float = 0.0
    #: Round 5.5 (#226): how often the transport asks a bot to update its ``memory.md`` — one
    #: instruction on every Nth turn, with a ``MEMORY:`` block in the reply that is stripped
    #: before posting. Each bot's lessons then ride in every turn's prompt.
    memory_every_turns: int = 10
    #: ... and the cap on that file, in UTF-8 bytes. A block past it is **refused** (the old
    #: memory stays and the bot is told the size), never truncated: a half-cut lesson reads
    #: as a whole one.
    memory_max_bytes: int = 2048
    #: #1116 S3: near this many bytes of a project's shared memory, home is prompted once
    #: per crossing to consolidate it with a PROJECT_MEMORY: block (default 80% of 6,144).
    project_memory_consolidate_bytes: int = 4915
    #: Round 5.5 (#164): how long an owed row may go without a fact changing it before its
    #: stall ladder starts -- a reminder to the debtor, then one coordinator turn, then the
    #: admin. 0 turns the ladder off.
    stall_minutes: float = 30.0
    #: ... and how many *coordinator* wakes one round may spend in a day. Reaching it pauses
    #: those wakes and tells the admin, rather than spending through the round. 0 is no cap.
    round_wake_budget: int = 20
    #: Issue #82: how often each transport publishes a liveness pulse. Liveness rides the
    #: ephemeral Telegram line, not a bus commit -- 6 bots at 2 min is ~180 commits an hour on
    #: the bus, forever, each a push race with real traffic. `heartbeat_minutes * peer_down_after`
    #: is therefore measured in minutes of Telegram silence, not bus commits.
    heartbeat_minutes: float = 2.0
    #: Where the pulse goes. "telegram": each bot keeps one status message in the home channel
    #: and edits it in place every beat; peers receive the edit, which is the heartbeat, and no
    #: notification or new line appears. "bus": the old per-bot git ref on the bus repository,
    #: a push and a fetch every beat (a heartbeat does not belong on GitHub, so off by default).
    heartbeat_plane: str = "telegram"
    #: The forum topic the pulse lives in. 0 (the default): the swarm's own "📡 Swarm pulse"
    #: topic, which the coordinator opens when there is none; -1: General; above 0: that topic.
    heartbeat_topic_id: int = 0
    #: On the Telegram plane: "edit" (the default) edits one status message in place, so peers
    #: receive an ``edited_message`` and no new line appears; it relies on Telegram delivering
    #: a bot's edits to the other bots. "repost" posts each beat as a new silent line and
    #: deletes the previous one, so peers receive an ordinary message.
    heartbeat_style: str = "edit"
    #: How many heartbeats a peer may miss before it is DOWN (advisory: the lease, not this,
    #: decides who coordinates).
    peer_down_after: float = 3.0
    #: How long a takeover claim is left to settle before the claimant re-folds and acts, so two
    #: bots claiming the next term do not both act (#83). 0 acts at once, which only a test wants.
    lease_settle_seconds: float = 30.0
    #: How long the folded coordinator lease is cached before the bus is read again (#83). 0
    #: reads on every question, which is what a test wants and what a bus under load does not.
    lease_cache_seconds: float = 5.0
    #: Issue #116: how long `/cli` may run one native command before it is killed. It exists so
    #: a passthrough cannot hold a topic's session open, not to give a long command more room.
    native_timeout_seconds: float = 20.0
    #: Issue #116: how often a running `/cli` session's screen is edited into its message, so a
    #: slash command that takes a few seconds is visibly working rather than silent.
    native_stream_seconds: float = 3.0
    #: Issue #83: how long without a renewal before successors take over the coordinator lease.
    takeover_minutes: float = 60.0
    #: How often the active coordinator renews its lease: every renewal is a commit pushed to
    #: the shared bus branch, so it is rare. Liveness is Telegram's job (presence), and a holder
    #: that goes DOWN loses the lease at once, whatever its expiry (admin, 2026-10-21).
    lease_renew_seconds: float = 1800.0
    #: Issue #126: how long the configured coordinator must be UP and idle while a successor
    #: holds a live lease before taking its role back.
    coordinator_reclaim_idle_seconds: float = 180.0
    #: Issue #31: the channel's reply budget, in characters (the swarm's 500-char convention).
    #: A project may override it per topic (``projects.<key>.reply_chars``); everything else
    #: -- General, unbound topics, the reply tickets -- uses this.
    reply_chars: int = 500
    typing_indicator: bool = True                       # show "typing…" in the chat while a turn runs
    ack_reaction: bool = True                           # 👀 on a person's message when a turn starts
    max_attachment_mb: float = 20.0                     # incoming files larger than this are not downloaded
    selftest_seconds: float = 180.0                     # startup check that bots see each other; 0 = off
    multi_mention: str = "first"                        # a person names several bots: "first" or "all" act
    strangers: str = "ignore"                           # outside the swarm: "ignore" or "answer"
    general_turns: str = "allow"                        # model turns in General/Swarm pulse: "allow" or "never"
    #: Put 💬 after the banner of every post a model wrote, so people and peers can tell it from
    #: the transport's own notices. Peers on 0.15.x or older do not strip it: turn it off in a
    #: swarm that mixes versions. config.yaml only, never a live override (AGENTS.md §6): it
    #: is a wire format every bot must agree on, not a per-bot operational knob.
    model_mark: bool = True
    #: Issue #63: ``/cleanup topics done`` deletes a topic whose linked issue or PR is closed
    #: or merged only once it has been idle this many hours. 0 offers it as soon as the item
    #: is done.
    cleanup_idle_hours: float = 24.0
    #: Topic ids ``/cleanup topics all`` must never delete (General is always kept).
    cleanup_keep: List[int] = field(default_factory=list)
    #: #950: Telegram thread id of the Admin inbox topic (0 = unbound; set via /inbox bind).
    admin_inbox_topic_id: int = 0
    #: Issue #64: this transport deletes its own machine notices in General (ONLINE, SEEN,
    #: busy, moved, reminders) once they are this many minutes old. The sweep is a timer of
    #: its own; 0 disables it and leaves the notices standing for /cleanup or the admin.
    ephemeral_notices_minutes: float = 60.0
    #: #813 slice 8: an orphan topic's scratch folder is removed after this many days
    #: without a turn (0 disables age-based cleanup; /scratch_days@bot overrides it).
    scratch_days: float = 14.0

    def __post_init__(self) -> None:
        if self.busy_behavior not in BUSY_BEHAVIORS:
            raise ConfigError(
                f"limits.busy_behavior must be one of {sorted(BUSY_BEHAVIORS)} "
                f"(got {self.busy_behavior!r}).")
        if self.strangers not in STRANGERS:
            raise ConfigError(
                f"limits.strangers must be one of {list(STRANGERS)} (got {self.strangers!r}).")
        if self.general_turns not in GENERAL_TURNS:
            raise ConfigError(
                f"limits.general_turns must be one of {list(GENERAL_TURNS)} "
                f"(got {self.general_turns!r}).")
        if self.multi_mention not in MULTI_MENTIONS:
            raise ConfigError(
                f"limits.multi_mention must be one of {list(MULTI_MENTIONS)} "
                f"(got {self.multi_mention!r}).")
        attachment_mb = self.max_attachment_mb
        if (isinstance(attachment_mb, bool) or not isinstance(attachment_mb, (int, float))
                or not math.isfinite(attachment_mb) or attachment_mb <= 0):
            raise ConfigError("limits.max_attachment_mb must be a positive number of megabytes "
                              f"(got {attachment_mb!r}).")
        for key in ("min_seconds_between_messages", "min_seconds_between_agent_turns",
                    "handoff_nudge_minutes", "cleanup_idle_hours",
                    "ephemeral_notices_minutes", "scratch_days",
                    "turn_silence_minutes", "turn_silence_kill_minutes",
                    "stall_minutes"):
            value = getattr(self, key)
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value < 0):
                unit = ("minutes" if key.endswith("_minutes")
                        else "hours" if key.endswith("_hours")
                        else "days" if key.endswith("_days") else "seconds")
                raise ConfigError(f"limits.{key} must be a number of {unit}, 0 or more "
                                  f"(got {value!r}).")
        rate = self.max_messages_per_minute     # 0: use max_group_messages_per_minute
        budget = self.round_wake_budget          # #164: 0 is no cap, like wake_max
        if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
            raise ConfigError("limits.round_wake_budget must be a whole number of coordinator "
                              f"wakes per round per day, 0 for no cap (got {budget!r}).")
        if isinstance(rate, bool) or not isinstance(rate, int) or rate < 0:
            raise ConfigError("limits.max_messages_per_minute must be a whole number, 0 for "
                              f"max_group_messages_per_minute (got {rate!r}).")
        for key in ("busy_queue_max", "busy_held_max", "max_reply_parts", "max_parallel_turns",
                    "reply_chars", "max_group_messages_per_minute", "round_state_chars",
                    "wake_max_per_reply", "project_memory_consolidate_bytes"):
            value = getattr(self, key)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ConfigError(f"limits.{key} must be a whole number of at least 1 "
                                  f"(got {value!r}).")
        if isinstance(self.monitor_turns_per_hour, bool) \
                or not isinstance(self.monitor_turns_per_hour, int) \
                or self.monitor_turns_per_hour < 0:
            raise ConfigError("limits.monitor_turns_per_hour must be a whole number of "
                              f"turns per hour, 0 or more (got {self.monitor_turns_per_hour!r}).")
        # Issue #31: a reply budget above one Telegram message cannot be delivered as one
        # message, so it is refused rather than promised to the agent and then split. The
        # *default* is not an operated setting: a host that lowered max_message_chars below
        # 500 keeps loading, with the budget clamped to what one message can hold (review).
        if self.reply_chars > self.max_message_chars:
            if self.reply_chars == ChannelLimits.__dataclass_fields__["reply_chars"].default:
                logger.warning("limits.reply_chars defaults to 500, above max_message_chars=%s; "
                               "using %s", self.max_message_chars, self.max_message_chars)
                self.reply_chars = self.max_message_chars
            else:
                raise ConfigError(f"limits.reply_chars must be at most max_message_chars "
                                  f"({self.max_message_chars}); got {self.reply_chars}")
        # #29 review: a reply is split into at most MAX_REPLY_PARTS parts, and the receiver
        # refuses a part header above that. Clamping here keeps the two ends agreeing: a larger
        # configured value loses the tail to the existing truncation instead of having every
        # part after the cap ignored by the receiver.
        if self.max_reply_parts > MAX_REPLY_PARTS:
            logger.warning("limits.max_reply_parts=%s is above the %s-part protocol cap; using %s",
                           self.max_reply_parts, MAX_REPLY_PARTS, MAX_REPLY_PARTS)
            self.max_reply_parts = MAX_REPLY_PARTS
        cap = self.max_peer_turns_per_topic
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 0:
            raise ConfigError("limits.max_peer_turns_per_topic must be a whole number, 0 for "
                              f"no cap (got {cap!r}).")
        if self.max_parallel_turns < 1:
            raise ConfigError(f"limits.max_parallel_turns must be at least 1 "
                              f"(got {self.max_parallel_turns!r}).")
        if self.max_parallel_turns > MAX_PARALLEL_TURNS:
            raise ConfigError(f"limits.max_parallel_turns must be at most {MAX_PARALLEL_TURNS} "
                              f"(got {self.max_parallel_turns!r}).")
        # #93(2): validate the notice window at load time. An unusable value used to be accepted
        # here and only fail at drop time, inside the inbound path *after* stats.ignored,
        # stats.busy_dropped and _busy_drops_since_notice had already been bumped -- so the drop
        # was counted, the handler raised instead of returning, and the notice never emitted.
        # A config that refuses to start must not also have half-recorded a drop.
        # The dataclass takes numbers: `from_dict` coerces the YAML value first, so a string
        # reaching here is a programming error, not an operator typo.
        window_raw = self.busy_notice_window_seconds
        if isinstance(window_raw, bool) or not isinstance(window_raw, (int, float)):
            raise ConfigError("limits.busy_notice_window_seconds must be a number of seconds "
                              f"(got {window_raw!r}).")
        window = float(window_raw)
        if not math.isfinite(window):
            # inf makes `elapsed >= window` never true (notice mode silently dead); nan makes
            # every comparison false (same). Both disable the feature from the inside.
            raise ConfigError("limits.busy_notice_window_seconds must be a finite number of "
                              f"seconds (got {window_raw!r}).")
        if window <= 0:
            # Correctness inversion, not a missing bound: with `now - last >= window` true on
            # every drop, N drops fire N notices -- the one-notice-per-drop flood this feature
            # exists to prevent.
            raise ConfigError("limits.busy_notice_window_seconds must be a positive number of "
                              f"seconds (got {window_raw!r}); a window <= 0 would notify on "
                              "every drop.")


@dataclass
class FallbackSettings:
    """Durable-plane fallback: poll the git bus for messages when Telegram delivery fails.

    ``FallbackSettings`` is the legacy name and is preserved so older configs continue to
    load unchanged. The first-class :class:`BusSettings` (``bus:`` config section) supersedes
    it as of issue #59; when both are present the ``bus:`` keys win, and the resolved values
    are mirrored back into ``fallback:`` so any code that still reaches for the legacy fields
    sees the same numbers.
    """

    gitbus_poll_minutes: int = 10        # 0 = disabled; otherwise poll every N minutes
    gitbus_root: Optional[str] = None    # checkout whose .agents/inbox is polled; unset: no polling
    gitbus_ref: str = "origin/main"      # ref read for the freshest pushed view (fetch-only refresh)


#: Issue #80: settle window (seconds) between an injection and the first
#: ``verify_delivery`` probe. Adapter sessions show a just-delivered message
#: asynchronously, so probing immediately after ``respond()`` races the session
#: and fabricates a clean negative. Config-declared under the poller's ``bus:``
#: section; the poller clamps the resolved value to ``MAX_VERIFY_SETTLE_SECONDS``.
DEFAULT_VERIFY_SETTLE_SECONDS = 3.0
MAX_VERIFY_SETTLE_SECONDS = 30.0


@dataclass
class BusSettings:
    """First-class bus poller configuration (issue #59).

    The durable-plane fallback is now expressed as a top-level ``bus:`` section; older
    ``fallback.gitbus_*`` keys remain accepted as aliases. ``enabled`` is the
    canonical disable switch (``false`` here is equivalent to ``poll_minutes=0``);
    the ``repo`` path is resolved at runtime against the configured checkout.
    """

    repo: Optional[str] = None           # checkout whose .agents/inbox is polled; unset: no polling
    ref: str = "origin/main"             # ref read for the freshest pushed view (fetch-only refresh)
    poll_minutes: int = 30               # 0 = disabled; otherwise poll every N minutes
    enabled: bool = True
    #: Settle window before the delivery-verify probe (issue #80); 0 disables it.
    verify_settle_seconds: float = DEFAULT_VERIFY_SETTLE_SECONDS
    #: Where envelope files live: ``git`` (default), ``folder`` or ``gdrive`` (see
    #: :mod:`swarmly.transports`), or ``telegram``: no files, the Telegram state store is the
    #: bus (needs ``state.backend: telegram``). Local state lives in ``state.dir``.
    transport: str = "git"
    folder: Optional[str] = None         # transport: folder -- the synced/shared bus folder
    gdrive: Dict[str, Any] = field(default_factory=dict)  # transport: gdrive -- folder_id, credentials
    #: a2a/2 swarm lanes: path to swarm.yaml. When set, each poll cycle also delivers
    #: the signed lane envelopes addressed to ``swarm_agent`` (default: the alias).
    swarm: Optional[str] = None
    #: The transport writes every hand-off (a reply whose line opens with a peer's @handle)
    #: to the bus too, so a peer that missed the Telegram copy still gets the work.
    mirror_handoffs: bool = True
    swarm_agent: Optional[str] = None
    #: Review P0-1: only bus messages whose signature verifies against a registered key
    #: reach the agent. ``true`` turns that off (a local demo bus without keys).
    allow_unsigned: bool = False
    #: Optional allowlist of bus sender ids; empty accepts every verified sender.
    senders: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {"repo": self.repo, "ref": self.ref,
                "poll_minutes": self.poll_minutes, "enabled": self.enabled,
                "verify_settle_seconds": self.verify_settle_seconds,
                "transport": self.transport, "folder": self.folder,
                "gdrive": dict(self.gdrive), "swarm": self.swarm,
                "swarm_agent": self.swarm_agent,
                "allow_unsigned": self.allow_unsigned, "senders": list(self.senders)}


@dataclass
class WorkspaceSettings:
    """Per-bot local workspace defaults for swarm-managed projects."""

    root: Optional[str] = None


def default_project_cwd(root: Optional[str], key: str, alias: str = "") -> str:
    """This bot's folder for project *key*: ``<root>/<key>`` (admin, 17 Dec: CWD/<name>)."""
    if not root:
        return ""
    return str(Path(root).expanduser() / str(key).strip())


_ORIGIN_REPO = re.compile(r"github\.com[:/]+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")


def checkout_repo(path: Optional[str]) -> str:
    """``owner/name`` of the GitHub ``origin`` of the checkout at *path*, or "" (lower case).

    Reads ``.git/config`` directly (a worktree's ``.git`` file is followed to its common
    dir), so it needs no git binary and never runs anything in the folder."""
    if not path:
        return ""
    try:
        git = Path(path).expanduser() / ".git"
        if git.is_file():
            text = git.read_text(encoding="utf-8", errors="replace").strip()
            if not text.startswith("gitdir:"):
                return ""
            gitdir = Path(text.split(":", 1)[1].strip())
            if not gitdir.is_absolute():
                gitdir = (git.parent / gitdir).resolve()
            common = gitdir / "commondir"
            if common.is_file():
                gitdir = (gitdir / common.read_text(encoding="utf-8").strip()).resolve()
            git = gitdir
        config_text = (git / "config").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    section = ""
    for raw in config_text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            section = line.lower().replace(" ", "")
            continue
        if section == '[remote"origin"]' and line.lower().startswith("url"):
            url = line.split("=", 1)[1].strip() if "=" in line else ""
            found = _ORIGIN_REPO.search(url)
            return found.group(1).lower() if found else ""
    return ""


def _project_workspace_root(config: Any, adapter_cwd: str) -> Optional[str]:
    """The folder this bot keeps project folders under, or ``None``.

    ``workspace.root`` when set, else ``adapter.cwd`` (admin, 17 Dec: every project lives at
    ``CWD/<name>``; each bot's cwd is its own plain folder). A sandbox mounts ``adapter.cwd``,
    so its project folders are inside the container too.
    """
    root = getattr(getattr(config, "workspace", None), "root", None) or adapter_cwd
    return str(Path(root).expanduser()) if root else None


def project_cwd_for(config: Any, key: str, repo: str) -> str:
    """Where this bot keeps project *key* when config.yaml names no ``projects.<key>.cwd``.

    The bot's own ``adapter.cwd`` when that checkout is already *repo* (no second clone of
    the repo the bot works in); else ``<root>/<key>``, the root being ``workspace.root`` or
    ``adapter.cwd`` (admin, 17 Dec: CWD/PROJECTNAME)."""
    adapter_cwd = str(getattr(getattr(config, "adapter", None), "cwd", None) or "").strip()
    alias = str(getattr(getattr(config, "identity", None), "alias", "") or "")
    if adapter_cwd and repo and checkout_repo(adapter_cwd) == str(repo).strip().lower():
        return adapter_cwd
    root = _project_workspace_root(config, adapter_cwd)
    return default_project_cwd(root, key, alias)


_FOLDER_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


def project_folder_name(record: Any, key: str) -> str:
    """The folder name a project record names for its checkout, never a path.

    ``folder`` when the record has one; else the project key. The old #805 ``cwd`` record
    field is not read (clean slate, #813 slice 8). Anything that is not one plain name
    (a ``..``, a separator) falls back to the key."""
    raw = ""
    if isinstance(record, Mapping):
        raw = str(record.get("folder") or "").strip()
    if raw and _FOLDER_NAME.fullmatch(raw) and raw not in (".", ".."):
        return raw
    return str(key).strip()


def stored_project_cwd(config: Any, folder: str, repo: str) -> str:
    """This bot's checkout of a store project: ``<root>/<folder>`` on this host.

    ``adapter.cwd`` when that checkout already is *repo* (no second clone). ``""`` when this
    bot has no root to put it under."""
    adapter_cwd = str(getattr(getattr(config, "adapter", None), "cwd", None) or "").strip()
    if adapter_cwd and repo and checkout_repo(adapter_cwd) == str(repo).strip().lower():
        return adapter_cwd
    root = _project_workspace_root(config, adapter_cwd)
    if not root or not folder:
        return ""
    return str(Path(root).expanduser() / folder)


def created_project_cwd(config: Any, key: str, repo: str) -> str:
    """This bot's folder for a project created with ``/project new``: ``<root>/<name>``.

    The root is ``workspace.root`` or ``adapter.cwd``. Reuses ``adapter.cwd`` when it already
    is *repo*. Returns ``""`` when there is no root."""
    adapter_cwd = str(getattr(getattr(config, "adapter", None), "cwd", None) or "").strip()
    if adapter_cwd and repo and checkout_repo(adapter_cwd) == str(repo).strip().lower():
        return adapter_cwd
    root = _project_workspace_root(config, adapter_cwd)
    if not root:
        return ""
    return str(Path(root).expanduser() / str(key).strip())


@dataclass
class ProjectSettings:
    key: str
    repo: str                       # "owner/name"
    cwd: str
    topics: List[Tuple[Optional[int], int]]   # (chat_id or None for home group, thread_id)
    worktrees: bool = False
    #: #827 / #531: GitHub monitoring for this project's repository (on by default).
    monitoring: bool = True
    #: #978 / #980: home coordination (an admin Approve opens a topic); off by default.
    home_coordination: bool = False
    #: #1096: clean written bot names before storing them; on by default.
    clean_names: bool = True
    #: #1097: place item messages by repository and check before sending; on by default.
    placement_guard: bool = True
    #: #1095: a swarm PR uses its issue's placement and home moves placed items with ROUTE;
    #: on by default, switched off per project to restore the old refusals.
    home_placement: bool = True
    #: #1098: fixed speaker/severity icons on transport messages; on by default.
    speaker_icons: bool = True
    #: #1091: the shared approval request queue (one request per PR and head, confirmed
    #: delivery); on by default, off restores the older per-bot card file behaviour.
    approval_queue: bool = True
    #: The project's home topic (thread id in the home group), or None.
    home_topic: Optional[int] = None
    #: #1021: when the home coordinator may archive a finished/inactive topic.
    archive_closed_hours: float = 24.0
    archive_inactive_days: float = 7.0
    #: #1070: the highest assignment effort a coordinator may pick; "" = unset (cap at the
    #: bot's current effort).
    effort_max: str = ""
    #: #984: the admin's rules for this project (up to 2,000 characters), word for word.
    rules: str = ""
    #: Issue #31: this project's topics get this reply budget instead of ``limits.reply_chars``.
    #: None (the default) keeps the global one, so a config without it behaves as before.
    reply_chars: Optional[int] = None
    enabled: bool = True
    #: Dashboard v2 §5.1: the record's state. Empty derives it from ``enabled`` (active or
    #: paused), so a config without it behaves exactly as before; a store record's own
    #: ``state`` wins over both (``projects.project_record_state``).
    state: str = ""
    #: alias -> ``{"roles": [...]}``, in coordinator-succession order (§5.1/§6.3).
    members: Dict[str, Dict[str, List[str]]] = field(default_factory=dict)
    #: ``devenv.setup`` for this project's folders only (auto, off or a shell command);
    #: None keeps the global one. Config-only, like ``devenv``.
    setup: Optional[str] = None
    #: Per-topic agent rosters copied from the project when a topic is created or bound
    #: (#824): ``(chat_id|None, thread_id) -> members`` (alias -> {"roles": [...]}). The
    #: project record owns them so ``/project unassign`` removes a bot from the project and
    #: every one of its topics in one compare-and-set write.
    topic_members: Dict[Tuple[Optional[int], int], Dict[str, Dict[str, List[str]]]] = \
        field(default_factory=dict)
    _worktrees_explicit: Optional[bool] = field(default=None, repr=False, compare=False)


OWED_SETTING_KEYS: Tuple[str, ...] = (
    "adopt_max_age_hours", "unreachable_checks", "max_age_days", "max_lifetime_wakes",
)


def owed_setting_problem(key: str, value: Any) -> Optional[str]:
    """Why *value* cannot be used as ``owed.<key>``, or None when it is valid."""
    if key not in OWED_SETTING_KEYS:
        return f"unknown owed setting {key!r}"
    if isinstance(value, bool):
        kind = "a whole number" if key in ("unreachable_checks", "max_lifetime_wakes") else "a number"
        return f"owed.{key} must be {kind} (got {value!r})"
    if key in ("unreachable_checks", "max_lifetime_wakes"):
        try:
            text = str(value).strip()
            if not text or (isinstance(value, float) and not value.is_integer()):
                raise ValueError(key)
            val = int(value) if isinstance(value, int) else int(text)
        except (TypeError, ValueError):
            return f"owed.{key} must be a whole number (got {value!r})"
        if val < 1:
            return f"owed.{key} must be at least 1 (got {val!r})"
        return None
    try:
        val_f = float(value)
    except (TypeError, ValueError):
        return f"owed.{key} must be a number (got {value!r})"
    if not math.isfinite(val_f) or val_f < 0:
        return f"owed.{key} must be a non-negative number (got {value!r})"
    return None


def scratch_days_problem(value: Any) -> Optional[str]:
    """Why *value* cannot be used as ``limits.scratch_days``, or None when it is valid."""
    if isinstance(value, bool):
        return f"limits.scratch_days must be a number of days (got {value!r})"
    try:
        days = float(value)
    except (TypeError, ValueError):
        return f"limits.scratch_days must be a number of days (got {value!r})"
    if not math.isfinite(days) or days < 0:
        return f"limits.scratch_days must be a non-negative number of days (got {value!r})"
    return None


def stall_seconds_problem(value: Any) -> Optional[str]:
    """Why *value* cannot be used as ``adapter.stall_seconds``, or None when it is valid."""
    if isinstance(value, bool):
        return f"adapter.stall_seconds must be a number of seconds (got {value!r})"
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return f"adapter.stall_seconds must be a number of seconds (got {value!r})"
    if not math.isfinite(seconds) or seconds < 0:
        return f"adapter.stall_seconds must be a non-negative number of seconds (got {value!r})"
    return None


@dataclass
class OwedSettings:
    """Bounds on owed-row adoption, unreachable parking, expiry, and lifetime wakes."""

    adopt_max_age_hours: float = 24.0
    unreachable_checks: int = 3
    max_age_days: float = 7.0
    max_lifetime_wakes: int = 3

    def __post_init__(self) -> None:
        for key in OWED_SETTING_KEYS:
            problem = owed_setting_problem(key, getattr(self, key))
            if problem:
                raise ConfigError(problem)
        self.adopt_max_age_hours = float(self.adopt_max_age_hours)
        self.unreachable_checks = int(self.unreachable_checks)
        self.max_age_days = float(self.max_age_days)
        self.max_lifetime_wakes = int(self.max_lifetime_wakes)


@dataclass
class GitHubSettings:
    login: str
    #: Extra GitHub logins the swarm owns, for swarms with more than one account (#859):
    #: identity stays config-only (AGENTS.md §6.5). Lower case, no leading ``@``.
    logins: List[str] = field(default_factory=list)
    #: The admin's own GitHub login(s) (#910): a tracking issue they close is a deliberate
    #: close, not an unexplained one. Config-only identity (AGENTS.md §6.5), lower case, no
    #: leading ``@``; default empty, with the repo owner as a weak fallback.
    admin_logins: List[str] = field(default_factory=list)
    token_env: str = "GH_TOKEN"
    poll_minutes: int = 5
    mark_read: bool = True
    #: The label that marks a tracking issue (round end): closing one wakes the coordinator
    #: to post the round report (issue #25). "" disables the watch.
    tracking_label: str = "tracking"
    #: Watch CI on every open PR of each project's repo on every poll, and wake the
    #: coordinator when a run finishes (admin, 23 Oct): what is watched never depends on a
    #: model having named the PR. Only the lease holder polls.
    watch_repo_ci: bool = True
    #: Issue #87: how old a notification may be and still get a turn. A fresh start -- first
    #: enable, a rebuilt state file, a poller that was down for a day -- otherwise works
    #: through the backlog answering each item as a chat reply ("@GitHub: a publish run from
    #: three days ago"). Anything older is marked read without a turn. 0 disables the rule:
    #: every notification is answered however old it is.
    backlog_hours: float = 24.0


@dataclass
class ControlSettings:
    """Where the pinned dashboard lives (issue #117). Absent means no dashboard is kept."""

    #: The chat that holds it: the admin's DM, or the group. ``None`` means the home channel.
    chat_id: Optional[int] = None
    #: The topic inside that chat. ``None`` means General.
    topic_id: Optional[int] = None
    #: ``topic_id: pulse``: the swarm's own 📡 Swarm pulse topic, whatever its id -- so a pulse
    #: topic the admin deleted and the coordinator reopened needs no config change.
    follow_pulse: bool = False


@dataclass
class DeskSettings:
    """The standalone desk's Telegram identity (dashboard v2 §3.3, #558).

    ``desk.user_id`` is the desk bot's Telegram user id: a CONTROL note from it may carry
    tiers 0 to 2, never a security release. Unset means no desk authority at all.
    """

    user_id: Optional[int] = None


@dataclass
class StateSettings:
    """The shared state store (``docs/design/topic-registry.md``). Off unless turned on."""

    #: ``off`` or ``telegram`` (the op log in Swarm pulse, the snapshot pinned there).
    backend: str = "off"
    #: ``shadow``, the only value: phase 1's name for the store, kept because configs carry it.
    #: The store is the record now -- /topics, the dashboard, routing and the lease read it.
    mode: str = "shadow"
    #: How often each bot writes its heartbeat key, and the registry sync's cadence.
    heartbeat_minutes: float = 10.0
    #: Where this bot keeps its own state files (``<dir>/.agents/state``): the store's cache,
    #: sessions, the topic map, its owed rows. Unset: the bus checkout when there is one, else
    #: the folder of config.yaml -- never a folder shared with other bots.
    dir: Optional[str] = None


#: Phase 9c (#472): these four flags are gone. The store's lease, its owed table, the topics'
#: links and the registry's routing are the only behaviour there is, so a config that still
#: names one loads -- with one warning naming the flag -- and the value is ignored. Never an
#: error: an upgrade must not need a config edit, and neither must a downgrade.
REMOVED_STATE_FLAGS: Tuple[str, ...] = ("lease", "owed", "links", "routing")


@dataclass
class WebSettings:
    """The local dashboard page (issue #240, slice 1). Off unless the operator turns it on.

    The page is served by the transport that holds the lease, on the loopback only: slice 1
    is local by design, and exposing it is slice 2's decision (the admin's, over HTTPS).
    """

    enabled: bool = False
    #: The port on ``127.0.0.1``. ``0`` asks the OS for a free one, which tests use.
    port: int = 8787
    #: Issue #240 slice 2: the name the page is reached under behind a tunnel, e.g.
    #: ``swarm.example.ts.net``. Setting it turns the page into a Telegram Mini App: that
    #: ``Host`` is allowed (and only that one, plus the loopback), ``initData`` is required for
    #: ``/state.json``, and the pinned card grows a button that opens the page. Empty keeps the
    #: local page exactly as slice 1 shipped it.
    public_host: str = ""
    #: How old a Mini App ``initData`` may be and still be accepted for a **write**, in
    #: seconds (must be positive). Telegram signs it when the app opens; a replayed one is
    #: refused after this window, which is why there is no "0 means forever".
    init_max_age: float = 300.0
    #: How old ``initData`` may be for a **read** -- the JSON state the page polls, its
    #: ``/memory`` and the admin flag (#445). Telegram stamps it once when the Mini App opens
    #: and never refreshes it, so a page left open would otherwise go dead after
    #: ``init_max_age``. A long read window is low risk: the payload is still signature-checked
    #: and admin-only, and writes keep the short ``init_max_age`` window.
    read_max_age: float = 86400.0


@dataclass
class SecuritySettings:
    """Tripwires the transport runs on every turn (``swarmly/honeytokens.py``). On by default.

    Config-only on purpose (AGENTS.md section 6, rule 5): a tripwire that could be switched
    off from a chat or the dashboard is one an agent with the admin's ear could talk off.
    """

    #: Check every turn's output, the CLI's session log and every message in and out for the
    #: decoys ``swarmly-telegram honeytokens plant`` wrote; freeze the bot on a hit.
    honeytokens: bool = True
    #: Where the token store is (default ``~/.swarmly/honeytokens.json``).
    honeytokens_file: Optional[str] = None
    #: Same-host quarantine (design v2 §4.3): a trip also stops every bot whose pulse carries
    #: the same host fingerprint. Config-only, on by default.
    quarantine_host: bool = True
    #: Paths that need a ``Security: pass`` in the merge gate (#648), as globs. Config-only:
    #: a boundary a chat could switch off is no boundary.
    review_paths: List[str] = field(
        default_factory=lambda: list(DEFAULT_SECURITY_REVIEW_PATHS))
    #: The secret every bot on one host shares, used to HMAC the hostname. One secret per
    #: host, never global: a shared global secret lets a bot on one host claim another
    #: host's fingerprint. Without it no fingerprint is published and same-host grouping is
    #: unavailable (never guessed). Never logged; must match on every bot of a host.
    host_secret: Optional[str] = field(default=None, repr=False)
    #: The admin's Ed25519 public key (base64) that verifies signed quarantine-release
    #: records (#676). Pinned on every bot; never the private key.
    admin_public_key: Optional[str] = field(default=None, repr=False)
    #: The environment variable holding the admin's Ed25519 private key. Read only when the
    #: admin releases a quarantine; the key itself is never in config.yaml, the repo or a chat.
    admin_signing_key_env: str = "SWARMLY_ADMIN_SIGNING_KEY"


@dataclass
class GovernanceSettings:
    """Paths requiring admin approval (a card's button, or ``/approve``) on a PR or push to main/master.

    Config-only (AGENTS.md §6): bots cannot widen or clear it from a chat.
    """

    protected_paths: List[str] = field(default_factory=lambda: list(DEFAULT_PROTECTED_PATHS))


@dataclass
class AgentConfig:
    """The whole per-agent configuration."""

    identity: AgentIdentity
    peers: Dict[str, str] = field(default_factory=dict)      # alias -> "username" | "user_id"
    peer_roles: Dict[str, str] = field(default_factory=dict)  # alias -> role name, when given
    adapter: AdapterSettings = field(default_factory=AdapterSettings)
    limits: ChannelLimits = field(default_factory=ChannelLimits)
    fallback: FallbackSettings = field(default_factory=FallbackSettings)
    bus: BusSettings = field(default_factory=BusSettings)
    projects: Dict[str, ProjectSettings] = field(default_factory=dict)
    workspace: WorkspaceSettings = field(default_factory=WorkspaceSettings)
    github: Optional[GitHubSettings] = None
    #: Issue #117: the pinned dashboard's home, when the operator wants one.
    control: Optional[ControlSettings] = None
    #: Dashboard v2 §3.3: the standalone desk's Telegram identity, when one runs.
    desk: DeskSettings = field(default_factory=DeskSettings)
    #: Issue #240: the local web page, when the operator wants one.
    web: Optional[WebSettings] = None
    #: The topic registry's shared state store (off by default).
    state: StateSettings = field(default_factory=StateSettings)
    #: Honeytokens and other tripwires (on by default; turn off with security.honeytokens: false).
    security: SecuritySettings = field(default_factory=SecuritySettings)
    #: Run the agent's CLI in a container (``sandbox.backend: docker``; on by default; off for
    #: adapters that cannot be sandboxed). Config-only, like ``security``: a boundary a chat
    #: could switch off is no boundary.
    sandbox: SandboxSettings = field(default_factory=SandboxSettings)
    owed: OwedSettings = field(default_factory=OwedSettings)
    #: Paths whose edits require admin approval before merging or pushing to main/master.
    governance: GovernanceSettings = field(default_factory=GovernanceSettings)
    #: A working dev environment in every folder a turn runs in (``devenv:``; auto by default).
    #: Config-only, like ``sandbox``: it names a command the transport runs.
    devenv: DevenvSettings = field(default_factory=DevenvSettings)
    #: Issue #22: literal -> replacement, applied to everything that leaves the host (bus
    #: payloads and GitHub-facing text). Empty by default: nothing is redacted until the
    #: operator names what is sensitive on this machine.
    public_redactions: Dict[str, str] = field(default_factory=dict)
    swarm: Dict[str, Any] = field(default_factory=dict)
    source_path: Optional[Path] = None
    # Whether ``bus.poll_minutes`` was explicitly present in the raw config.
    # Validation must name the key the operator actually wrote — the resolved
    # value is mirrored into ``fallback`` (review N1, PR #60 round 3).
    _bus_poll_minutes_explicit: bool = field(default=False, repr=False, compare=False)
    #: Retired sections present in the raw config (#819): ``check`` refuses both.
    _projects_section: bool = field(default=False, repr=False, compare=False)
    _workspace_section: bool = field(default=False, repr=False, compare=False)
    #: Retired ``limits`` keys present in the raw config (#813 slice 8); ``check`` warns.
    _retired_limits: Tuple[str, ...] = field(default_factory=tuple, repr=False, compare=False)
    #: Review P1-7: keys in the raw config that nothing reads (see :func:`unknown_keys`),
    #: and values that are read but ignored (P1-8: handles in ``allowed_users``).
    unknown_keys: List[str] = field(default_factory=list, repr=False, compare=False)

    # -- construction ------------------------------------------------------------------
    @classmethod
    def from_dict(cls, data: Dict[str, Any], source_path: Optional[Path] = None) -> "AgentConfig":
        if source_path:
            load_env([source_path.parent])
        else:
            load_env()

        agent = data.get("agent") or {}
        if not isinstance(agent, dict):
            raise ConfigError("'agent' must be a mapping")

        token = str(agent.get("bot_token") or "").strip()
        token_env = agent.get("bot_token_env")
        if not token and token_env:
            token = os.environ.get(str(token_env), "")
        if not token and not token_env:
            # fall back to a per-alias environment variable
            alias = str(agent.get("alias") or "").strip().upper()
            token = os.environ.get(f"A2A_TELEGRAM_BOT_TOKEN_{alias}", "") if alias else ""

        identity = AgentIdentity(
            alias=str(agent.get("alias") or "").strip(),
            name=str(agent.get("name") or "").strip(),
            bot_token=token,
            home_channel_id=_chat_id(agent.get("home_channel_id")),
            admin_user_id=_as_int(agent.get("admin_user_id")),
            maintainer_username=(agent.get("maintainer_username") or None),
            allowed_users=[str(u).strip().lstrip("@").lower()
                           for u in (agent.get("allowed_users") or []) if str(u).strip()],
            git_name=(str(agent.get("git_name")).strip() if agent.get("git_name") else None),
            git_email=(str(agent.get("git_email")).strip() if agent.get("git_email") else None),
            role=(str(agent.get("role")).strip() or None) if agent.get("role") else None,
        )

        adapter_raw = data.get("adapter") or {}
        adapter_type = str(adapter_raw.get("type") or "echo").strip().lower()
        raw_stall = adapter_raw.get("stall_seconds")
        if raw_stall is None:
            # #1063: above the longest tool wait (300 s) for adapters that cannot see open tool calls.
            stall_seconds = 360.0 if adapter_type in ("dsh", "reasonix") else 0.0
        else:
            stall_problem = stall_seconds_problem(raw_stall)
            if stall_problem:
                raise ConfigError(stall_problem)
            stall_seconds = float(raw_stall)
        adapter = AdapterSettings(
            type=adapter_type,
            cwd=adapter_raw.get("cwd"),
            timeout_seconds=_parse_int("adapter.timeout_seconds",
                                       adapter_raw.get("timeout_seconds"), 900, positive=True),
            stall_seconds=stall_seconds,
            command=adapter_raw.get("command"),
            extra_env={str(k): str(v) for k, v in (adapter_raw.get("extra_env") or {}).items()},
            max_output_chars=_parse_int("adapter.max_output_chars",
                                        adapter_raw.get("max_output_chars"), 3500, positive=True),
            enabled=_parse_bool("adapter.enabled", adapter_raw.get("enabled", True)),
            conversation=(str(adapter_raw.get("conversation") or adapter_raw.get("conversation_id") or "").strip() or None),
            reply_state_path=adapter_raw.get("reply_state_path"),
            reply_timeout_seconds=_parse_int("adapter.reply_timeout_seconds",
                                             adapter_raw.get("reply_timeout_seconds"), 600),
            permissions=adapter_raw.get("permissions"),
            model=adapter_raw.get("model"),
            effort=adapter_raw.get("effort"),
            claude_reviews=_parse_bool("adapter.claude_reviews",
                                       adapter_raw.get("claude_reviews", False)),
            review_model=adapter_raw.get("review_model"),
            review_effort=adapter_raw.get("review_effort"),
            review_timeout_seconds=(
                None if adapter_raw.get("review_timeout_seconds") is None else
                _parse_int("adapter.review_timeout_seconds",
                           adapter_raw.get("review_timeout_seconds"), 0, positive=True)),
            allow_commands=adapter_raw.get("allow_commands") or [],
            pass_env=adapter_raw.get("pass_env") or [],
            git_sync=(None if adapter_raw.get("git_sync") is None
                      else _parse_bool("adapter.git_sync", adapter_raw.get("git_sync"))),
            session_token_limit=(None if adapter_raw.get("session_token_limit") is None
                                 else _parse_int("adapter.session_token_limit",
                                                 adapter_raw.get("session_token_limit"), 0)),
            session_turn_limit=(None if adapter_raw.get("session_turn_limit") is None
                                else _parse_int("adapter.session_turn_limit",
                                                adapter_raw.get("session_turn_limit"), 0)),
        )

        limits_raw = data.get("limits") or {}
        retired_limits = tuple(
            key for key in ("work_in_topics", "general_turns")
            if isinstance(limits_raw, dict) and key in limits_raw)
        # #93(2): coerce each declared limit to its default's type, but name the offending key on
        # failure. The bare comprehension let `limits.busy_notice_window_seconds: abc` escape as
        # `ValueError: could not convert string to float: 'abc'` -- no key, no section, and only
        # at drop time. `ChannelLimits.__post_init__` then enforces the domain rules.
        _limit_defaults = ChannelLimits()
        _limits_coerced = {}
        for key, value in limits_raw.items():
            # #63 re-review: a field with `default_factory` (limits.cleanup_keep) has no class
            # attribute, so `hasattr(ChannelLimits, key)` dropped it silently -- the keep list an
            # operator configured was ignored and `topics all` deleted those topics.
            if key not in ChannelLimits.__dataclass_fields__:
                continue
            default = getattr(_limit_defaults, key)
            if isinstance(default, bool):
                # Issue #109: bool fields get an explicit parser; never bool(value).
                _limits_coerced[key] = _coerce_bool_limit(key, value)
                continue
            if isinstance(default, (list, tuple)):
                # Issue #63: limits.cleanup_keep is a list of topic ids, read as one.
                _limits_coerced[key] = _coerce_int_list(key, value)
                continue
            try:
                if isinstance(value, bool):          # review P1-7: YAML true is not 1
                    raise TypeError(key)
                _limits_coerced[key] = type(default)(value)
            except (TypeError, ValueError):
                # #110(nit 5): human words, not type-name jargon ("a int").
                if isinstance(default, int):
                    kind = "an integer"
                elif isinstance(default, float):
                    kind = "a number"
                else:
                    kind = f"a {type(default).__name__}"
                raise ConfigError(f"limits.{key} must be {kind} (got {value!r})")
        limits = ChannelLimits(**_limits_coerced)
        # Issue #31: the clamp above is for the *default* budget meeting a lowered
        # max_message_chars. A budget the operator wrote down is not clamped -- an explicit
        # number that cannot be delivered is a config error, not something to silently move.
        if "reply_chars" in limits_raw and limits.reply_chars != _limits_coerced.get("reply_chars"):
            raise ConfigError(f"limits.reply_chars must be at most max_message_chars "
                              f"({limits.max_message_chars}); got {limits_raw['reply_chars']}")

        # A peer is "username" (or a numeric user id), or {username: ..., role: ...}.
        peers: Dict[str, str] = {}
        peer_roles: Dict[str, str] = {}
        for alias, target in (data.get("peers") or {}).items():
            if isinstance(target, dict):
                extra = sorted(set(target) - {"username", "role"})
                if extra:
                    raise ConfigError(f"peers.{alias}: unknown keys {extra}; a peer takes "
                                      "username and role")
                peers[str(alias)] = str(target.get("username") or "").strip()
                if target.get("role"):
                    peer_roles[str(alias)] = str(target["role"]).strip()
            else:
                peers[str(alias)] = str(target)

        fallback_raw = data.get("fallback") or {}
        bus_raw = data.get("bus") or {}

        # Issue #59: ``bus:`` is the first-class section; ``fallback.gitbus_*`` is accepted as
        # an alias. ``bus:`` always wins when both are present. The resolved values are
        # mirrored back into ``fallback:`` so older code paths that still read it see the
        # same numbers.
        def _as_int_strict(value: Any, where: str) -> Optional[int]:
            if value is None or value == "":
                return None
            text = str(value).strip()
            if text.startswith("<") and text.endswith(">"):
                return None
            try:
                return int(text)
            except (TypeError, ValueError):
                raise ConfigError(f"{where} must be an integer (got {value!r})")

        repo = bus_raw.get("repo")
        if repo is None:
            repo = fallback_raw.get("gitbus_root")
        repo = (str(repo).strip() if repo not in (None, "") else None)

        ref_raw = bus_raw.get("ref")
        if ref_raw is None:
            ref_raw = fallback_raw.get("gitbus_ref")
        ref = (str(ref_raw or "origin/main").strip() or "origin/main")

        bus_poll_explicit = bus_raw.get("poll_minutes") is not None
        bus_poll_raw = bus_raw.get("poll_minutes")
        if bus_poll_raw is None:
            bus_poll_raw = fallback_raw.get("gitbus_poll_minutes")
        poll_minutes = _as_int_strict(
            bus_poll_raw if bus_poll_raw is not None else 30,
            "bus.poll_minutes",
        )
        if poll_minutes is None:
            poll_minutes = 30

        # Issue #80: settle window before the delivery-verify probe. Declared
        # under ``bus:``; the poller clamps it to MAX_VERIFY_SETTLE_SECONDS.
        settle_raw = bus_raw.get("verify_settle_seconds")
        if settle_raw in (None, ""):
            verify_settle_seconds = DEFAULT_VERIFY_SETTLE_SECONDS
        else:
            try:
                verify_settle_seconds = float(settle_raw)
            except (TypeError, ValueError):
                raise ConfigError("bus.verify_settle_seconds must be a number "
                                  f"of seconds (got {settle_raw!r})")

        bus_enabled_raw = bus_raw.get("enabled")
        if bus_enabled_raw is None:
            # No explicit flag in either section: enabled iff poll_minutes != 0.
            bus_enabled_raw = (poll_minutes != 0)

        transport_kind = str(bus_raw.get("transport") or "git").strip().lower()
        if transport_kind == "telegram":
            # The swarm's bus is the Telegram store: no checkout, no polling, no mirror files.
            # Said in one setting, not by leaving the section out (admin, 25 Oct).
            repo = None
            poll_minutes = 0
            bus_enabled_raw = False
        folder_raw = bus_raw.get("folder")
        bus_folder = (os.path.expandvars(os.path.expanduser(str(folder_raw).strip()))
                      if folder_raw not in (None, "") else None)
        gdrive_raw = bus_raw.get("gdrive") or {}
        if not isinstance(gdrive_raw, dict):
            raise ConfigError("bus.gdrive must be a mapping (folder_id, credentials)")
        bus_gdrive = {str(k): (str(v).strip() if v is not None else None)
                      for k, v in gdrive_raw.items()}

        swarm_raw = bus_raw.get("swarm")
        bus_swarm = (os.path.expandvars(os.path.expanduser(str(swarm_raw).strip()))
                     if swarm_raw not in (None, "") else None)
        swarm_agent_raw = bus_raw.get("swarm_agent")
        bus_swarm_agent = (str(swarm_agent_raw).strip().lower()
                           if swarm_agent_raw not in (None, "") else None)

        allow_unsigned = bus_raw.get("allow_unsigned", False)
        if not isinstance(allow_unsigned, bool):
            raise ConfigError("bus.allow_unsigned must be true or false "
                              f"(got {allow_unsigned!r})")
        senders_raw = bus_raw.get("senders") or []
        if not isinstance(senders_raw, list) or not all(
                isinstance(item, str) and item.strip() for item in senders_raw):
            raise ConfigError("bus.senders must be a list of agent ids")
        bus_senders = [item.strip().lower() for item in senders_raw]

        bus = BusSettings(
            repo=repo,
            ref=ref,
            poll_minutes=int(poll_minutes),
            enabled=_parse_bool("bus.enabled", bus_enabled_raw),
            verify_settle_seconds=verify_settle_seconds,
            transport=transport_kind,
            folder=bus_folder,
            gdrive=bus_gdrive,
            swarm=bus_swarm,
            swarm_agent=bus_swarm_agent,
            allow_unsigned=allow_unsigned,
            senders=bus_senders,
            mirror_handoffs=(transport_kind != "telegram" and _parse_bool(
                "bus.mirror_handoffs", bus_raw.get("mirror_handoffs", True))),
        )
        fallback = FallbackSettings(
            gitbus_poll_minutes=int(poll_minutes),
            gitbus_root=repo,
            gitbus_ref=ref,
        )

        problem = parallel_problem(adapter, limits, limits.max_parallel_turns)
        if problem:
            raise ConfigError(problem)
        projects_dict: Dict[str, ProjectSettings] = {}
        projects_present = "projects" in data and data.get("projects") is not None
        projects_raw = data.get("projects") or {}
        if not isinstance(projects_raw, dict):
            raise ConfigError("projects must be a mapping of project key -> settings "
                              f"(got {type(projects_raw).__name__})")
        if isinstance(projects_raw, dict):
            for pkey, pval in projects_raw.items():
                if not isinstance(pval, dict):
                    raise ConfigError(f"projects.{pkey} must be a mapping with repo, cwd "
                                      "and topics")
                repo = str(pval.get("repo") or "").strip()
                cwd_raw = pval.get("cwd")
                cwd = str(cwd_raw).strip() if cwd_raw is not None else ""
                worktrees_explicit = (
                    _parse_bool(f"projects.{pkey}.worktrees", pval["worktrees"])
                    if "worktrees" in pval and pval["worktrees"] is not None else None
                )
                worktrees = bool(worktrees_explicit) if worktrees_explicit is not None else False
                enabled = _parse_bool(f"projects.{pkey}.enabled", pval.get("enabled", True))
                home_coordination = (
                    _parse_bool(f"projects.{pkey}.home_coordination",
                                pval["home_coordination"])
                    if "home_coordination" in pval and pval["home_coordination"] is not None
                    else False
                )
                clean_names = (
                    _parse_bool(f"projects.{pkey}.clean_names", pval["clean_names"])
                    if "clean_names" in pval and pval["clean_names"] is not None
                    else True
                )
                placement_guard = (
                    _parse_bool(f"projects.{pkey}.placement_guard",
                                pval["placement_guard"])
                    if "placement_guard" in pval
                    and pval["placement_guard"] is not None
                    else True
                )
                home_placement = (
                    _parse_bool(f"projects.{pkey}.home_placement",
                                pval["home_placement"])
                    if "home_placement" in pval and pval["home_placement"] is not None
                    else True
                )
                speaker_icons = (
                    _parse_bool(f"projects.{pkey}.speaker_icons",
                                pval["speaker_icons"])
                    if "speaker_icons" in pval and pval["speaker_icons"] is not None
                    else True
                )
                approval_queue = (
                    _parse_bool(f"projects.{pkey}.approval_queue",
                                pval["approval_queue"])
                    if "approval_queue" in pval
                    and pval["approval_queue"] is not None
                    else True
                )
                effort_max = str(pval.get("effort_max") or "").strip().lower()
                if effort_max in ("clear", "unset", "default"):
                    effort_max = ""
                if effort_max and effort_max not in EFFORT_LEVELS:
                    raise ConfigError(
                        f"projects.{pkey}.effort_max must be one of "
                        f"{', '.join(EFFORT_LEVELS)} (got {effort_max!r})")
                archive_closed_hours = _parse_float(
                    f"projects.{pkey}.archive_closed_hours",
                    pval.get("archive_closed_hours"), 24.0)
                archive_inactive_days = _parse_float(
                    f"projects.{pkey}.archive_inactive_days",
                    pval.get("archive_inactive_days"), 7.0)
                if not math.isfinite(archive_closed_hours) or archive_closed_hours < 0:
                    raise ConfigError(
                        f"projects.{pkey}.archive_closed_hours must be a finite number "
                        f"0 or more (got {archive_closed_hours!r})")
                if not math.isfinite(archive_inactive_days) or archive_inactive_days < 0:
                    raise ConfigError(
                        f"projects.{pkey}.archive_inactive_days must be a finite number "
                        f"0 or more (got {archive_inactive_days!r})")
                state = str(pval.get("state") or "").strip().lower()
                if state and state not in PROJECT_STATES:
                    raise ConfigError(
                        f"projects.{pkey}.state must be one of {', '.join(PROJECT_STATES)}")
                reply_chars = None
                if pval.get("reply_chars") is not None and pval.get("reply_chars") != "":
                    reply_chars = _parse_int(f"projects.{pkey}.reply_chars",
                                             pval.get("reply_chars"), 0, positive=True)
                    if reply_chars > limits.max_message_chars:
                        raise ConfigError(
                            f"projects.{pkey}.reply_chars must be at most max_message_chars "
                            f"({limits.max_message_chars}); got {reply_chars}")
                raw_topics = pval.get("topics")
                parsed_topics: List[Tuple[Optional[int], Any]] = []
                if isinstance(raw_topics, list):
                    for item in raw_topics:
                        if isinstance(item, int) and not isinstance(item, bool):
                            parsed_topics.append((None, item))
                        elif isinstance(item, str):
                            item_str = item.strip()
                            if "/" in item_str:
                                parts = item_str.split("/", 1)
                                try:
                                    cid = int(parts[0].strip())
                                    tid = int(parts[1].strip())
                                    parsed_topics.append((cid, tid))
                                except ValueError:
                                    parsed_topics.append((None, item))
                            else:
                                try:
                                    tid = int(item_str)
                                    parsed_topics.append((None, tid))
                                except ValueError:
                                    parsed_topics.append((None, item))
                        else:
                            parsed_topics.append((None, item))
                elif raw_topics is not None:
                    parsed_topics.append((None, raw_topics))
                projects_dict[str(pkey)] = ProjectSettings(
                    key=str(pkey),
                    repo=repo,
                    cwd=cwd,
                    topics=parsed_topics,  # type: ignore[arg-type]
                    worktrees=bool(worktrees),
                    reply_chars=reply_chars,
                    enabled=bool(enabled),
                    state=state,
                    home_coordination=bool(home_coordination),
                    clean_names=bool(clean_names),
                    placement_guard=bool(placement_guard),
                    home_placement=bool(home_placement),
                    speaker_icons=bool(speaker_icons),
                    approval_queue=bool(approval_queue),
                    effort_max=effort_max,
                    archive_closed_hours=archive_closed_hours,
                    archive_inactive_days=archive_inactive_days,
                    members=_project_members(pkey, pval.get("members")),
                    setup=_project_setup(pkey, pval.get("setup")),
                    _worktrees_explicit=worktrees_explicit,
                )

        workspace_raw = data.get("workspace")
        workspace_present = "workspace" in data and workspace_raw is not None
        workspace = WorkspaceSettings()
        if isinstance(workspace_raw, dict):
            root_val = workspace_raw.get("root")
            if root_val is not None and not isinstance(root_val, str):
                raise ConfigError("workspace.root must be a string path")
            root_str = str(root_val).strip() if root_val is not None else ""
            workspace = WorkspaceSettings(root=root_str or None)
        elif workspace_raw is not None:
            raise ConfigError("'workspace' must be a mapping")

        github_raw = data.get("github")
        github: Optional[GitHubSettings] = None
        if isinstance(github_raw, dict):
            glogin = str(github_raw.get("login") or "").strip()
            raw_logins = github_raw.get("logins", github_raw.get("trusted_logins"))
            if raw_logins is None:
                raw_logins = []
            if isinstance(raw_logins, str) or not isinstance(raw_logins, (list, tuple)):
                raise ConfigError("github.logins must be a list of GitHub logins")
            glogins: List[str] = []
            for item in raw_logins:
                if not isinstance(item, str):
                    raise ConfigError("github.logins must be a list of GitHub logins")
                name = item.strip().lstrip("@").strip().lower()
                if name and name not in glogins:
                    glogins.append(name)
            raw_admins = github_raw.get("admin_logins")
            if raw_admins is None:
                raw_admins = []
            if isinstance(raw_admins, str) or not isinstance(raw_admins, (list, tuple)):
                raise ConfigError("github.admin_logins must be a list of GitHub logins")
            gadmin_logins: List[str] = []
            for item in raw_admins:
                if not isinstance(item, str):
                    raise ConfigError("github.admin_logins must be a list of GitHub logins")
                name = item.strip().lstrip("@").strip().lower()
                if name and name not in gadmin_logins:
                    gadmin_logins.append(name)
            gtoken_env = str(github_raw.get("token_env") or "GH_TOKEN").strip()
            gpoll = _parse_int("github.poll_minutes", github_raw.get("poll_minutes"), 5)
            gmark = _parse_bool("github.mark_read", github_raw.get("mark_read", True))
            glabel = str(github_raw.get("tracking_label", "tracking") or "").strip()
            grepo_ci = _parse_bool("github.watch_repo_ci", github_raw.get("watch_repo_ci", True))
            gbacklog = _parse_float("github.backlog_hours",
                                    github_raw.get("backlog_hours"), 24.0)
            github = GitHubSettings(
                login=glogin,
                logins=glogins,
                admin_logins=gadmin_logins,
                token_env=gtoken_env,
                poll_minutes=gpoll,
                mark_read=gmark,
                tracking_label=glabel,
                watch_repo_ci=grepo_ci,
                backlog_hours=gbacklog,
            )
        elif github_raw is not None:
            raise ConfigError("'github' must be a mapping")

        # Issue #117: the pinned dashboard. No section, no dashboard -- the transport keeps
        # nothing pinned unless the operator says which chat and topic it belongs in.
        control_raw = data.get("control")
        control: Optional[ControlSettings] = None
        if isinstance(control_raw, dict):
            follow = str(control_raw.get("topic_id") or "").strip().lower() == "pulse"
            control = ControlSettings(
                chat_id=(_parse_int("control.chat_id", control_raw.get("chat_id"), 0) or None),
                topic_id=None if follow else (
                    _parse_int("control.topic_id", control_raw.get("topic_id"), 0) or None),
                follow_pulse=follow,
            )
        elif control_raw is not None:
            raise ConfigError("'control' must be a mapping")

        # Dashboard v2 §3.3: the standalone desk's identity. No section, no desk authority.
        desk_raw = data.get("desk")
        desk = DeskSettings()
        if isinstance(desk_raw, dict):
            desk = DeskSettings(user_id=_as_int(desk_raw.get("user_id")))
        elif desk_raw is not None:
            raise ConfigError("'desk' must be a mapping")

        # The topic registry's shared state store: off unless the operator turns it on.
        state_raw = data.get("state")
        state = StateSettings()
        if isinstance(state_raw, dict):
            backend = str(state_raw.get("backend") or "off").strip().lower()
            if backend not in ("off", "telegram"):
                raise ConfigError(f"state.backend must be off or telegram (got {backend!r})")
            mode = str(state_raw.get("mode") or "shadow").strip().lower()
            if mode != "shadow":
                raise ConfigError(f"state.mode must be shadow for now (got {mode!r})")
            minutes = _parse_float("state.heartbeat_minutes",
                                   state_raw.get("heartbeat_minutes", 10.0), 10.0)
            if minutes <= 0:
                raise ConfigError("state.heartbeat_minutes must be more than 0")
            # #472: the four flags are names only now. One warning each, whatever the value
            # is -- a shadow side, a value from a newer build, a typo -- and never an error.
            for flag in REMOVED_STATE_FLAGS:
                if flag in state_raw:
                    logger.warning("config: state.%s is no longer a flag (%r ignored): the "
                                   "registry side is the only behaviour", flag,
                                   state_raw.get(flag))
            state_dir = str(state_raw.get("dir") or "").strip() or None
            state = StateSettings(backend=backend, mode=mode, heartbeat_minutes=minutes,
                                  dir=state_dir)
        elif state_raw is not None:
            raise ConfigError("'state' must be a mapping")
        if bus.transport == "telegram" and (state is None or state.backend != "telegram"):
            raise ConfigError("bus.transport: telegram needs state.backend: telegram "
                              "(the Telegram state store is the bus)")

        # Issue #240: the local read-only web page. No section, no server: nothing opens a
        # port unless the operator asked for one (and only the lease holder serves it).
        web_raw = data.get("web")
        web: Optional[WebSettings] = None
        if isinstance(web_raw, dict):
            public_host = str(web_raw.get("public_host") or "").strip().lower()
            if public_host.startswith(("http://", "https://", "/")):
                raise ConfigError(
                    "web.public_host is a host name and optional port, not a URL "
                    f"(got {public_host!r}): web.mini_app_url is built from it")
            web = WebSettings(
                enabled=_parse_bool("web.enabled", web_raw.get("enabled", False)),
                port=_parse_int("web.port", web_raw.get("port", 8787), 8787),
                public_host=public_host,
                init_max_age=_parse_float("web.init_max_age",
                                          web_raw.get("init_max_age", 300.0), 300.0),
                read_max_age=_parse_float("web.read_max_age",
                                          web_raw.get("read_max_age", 86400.0), 86400.0),
            )
            if web.init_max_age <= 0:
                # A zero window would silently accept a replayed payload forever; a window is
                # the point of asking for one (review, #258).
                raise ConfigError("web.init_max_age must be more than 0 seconds "
                                  f"(got {web.init_max_age:g})")
            if web.read_max_age <= 0:
                # The same rule for the read window (#445): a zero read window is no window,
                # and the state poll would be refused the moment the page opened.
                raise ConfigError("web.read_max_age must be more than 0 seconds "
                                  f"(got {web.read_max_age:g})")
            if web.port < 0 or web.port > 65535:
                raise ConfigError(f"web.port must be 0-65535 (got {web.port})")
        elif web_raw is not None:
            raise ConfigError("'web' must be a mapping")

        # Issue #22: what must not leave this host. The literal is the sensitive value
        # (a handle, a path); the replacement is what the bus and GitHub text carry instead.
        redactions_raw = data.get("public_redactions") or {}
        if not isinstance(redactions_raw, dict):
            raise ConfigError("'public_redactions' must be a mapping of literal -> replacement")
        public_redactions: Dict[str, str] = {}
        for literal, replacement in redactions_raw.items():
            text = str(literal)
            if not text.strip():
                raise ConfigError("public_redactions: an empty key cannot be redacted")
            public_redactions[text] = str(replacement)

        security_raw = data.get("security")
        security = SecuritySettings()
        if isinstance(security_raw, dict):
            file_raw = str(security_raw.get("honeytokens_file") or "").strip()
            secret_raw = security_raw.get("host_secret")
            if secret_raw is not None and not isinstance(secret_raw, str):
                raise ConfigError("security.host_secret must be a string")
            public_raw = security_raw.get("admin_public_key")
            if public_raw is not None and not isinstance(public_raw, str):
                raise ConfigError("security.admin_public_key must be a string")
            signing_env_raw = security_raw.get("admin_signing_key_env",
                                               "SWARMLY_ADMIN_SIGNING_KEY")
            if not isinstance(signing_env_raw, str) or not signing_env_raw.strip():
                raise ConfigError("security.admin_signing_key_env must be a non-empty string")
            review_raw = security_raw.get("review_paths")
            review_paths = list(DEFAULT_SECURITY_REVIEW_PATHS)
            if review_raw is not None:
                if (not isinstance(review_raw, list)
                        or not all(isinstance(item, str) for item in review_raw)):
                    raise ConfigError(
                        "security.review_paths must be a list of glob strings")
                review_paths = [item.strip() for item in review_raw if item.strip()]
            security = SecuritySettings(
                honeytokens=_parse_bool("security.honeytokens",
                                        security_raw.get("honeytokens", True)),
                honeytokens_file=file_raw or None,
                quarantine_host=_parse_bool(
                    "security.quarantine_host",
                    security_raw.get("quarantine_host", True)),
                review_paths=review_paths,
                host_secret=(str(secret_raw).strip() or None) if secret_raw else None,
                admin_public_key=(str(public_raw).strip() or None) if public_raw else None,
                admin_signing_key_env=str(signing_env_raw).strip())
        elif security_raw is not None:
            raise ConfigError("'security' must be a mapping")

        sandbox_default = "off" if adapter.type in UNSANDBOXABLE_TYPES else "docker"
        try:
            sandbox = parse_sandbox(
                data.get("sandbox"),
                roots=[adapter.cwd, *(p.cwd for p in projects_dict.values()),
                       *([workspace.root] if workspace.root else [])],
                default_backend=sandbox_default)
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        if sandbox.enabled and adapter.type in UNSANDBOXABLE_TYPES:
            raise ConfigError(
                f"sandbox.backend: docker cannot run adapter.type {adapter.type}: it drives a "
                "desktop app's live session, not a CLI; use "
                f"{adapter.type.replace('_thread', '')} instead")

        owed_raw = data.get("owed")
        owed_coerced: Dict[str, Any] = {}
        if owed_raw is not None:
            if not isinstance(owed_raw, dict):
                raise ConfigError("'owed' must be a mapping")
            _owed_defaults = OwedSettings()
            for key in OWED_SETTING_KEYS:
                if key not in owed_raw:
                    continue
                val = owed_raw[key]
                problem = owed_setting_problem(key, val)
                if problem:
                    raise ConfigError(problem)
                default = getattr(_owed_defaults, key)
                owed_coerced[key] = int(val) if isinstance(default, int) else float(val)
        owed = OwedSettings(**owed_coerced)

        governance_raw = data.get("governance")
        governance = GovernanceSettings()
        if isinstance(governance_raw, dict):
            if "protected_paths" in governance_raw and governance_raw["protected_paths"] is not None:
                raw_paths = governance_raw["protected_paths"]
                if not isinstance(raw_paths, list) or not all(
                    isinstance(p, str) and p.strip() for p in raw_paths
                ):
                    raise ConfigError(
                        "governance.protected_paths must be a list of path patterns"
                    )
                governance = GovernanceSettings(
                    protected_paths=[p.strip() for p in raw_paths]
                )
        elif governance_raw is not None:
            raise ConfigError("'governance' must be a mapping")

        try:
            devenv = parse_devenv(data.get("devenv"))
        except ValueError as exc:
            raise ConfigError(str(exc)) from None

        unknown = unknown_keys(data)
        # Review P1-8: only numeric user ids authorise a person.
        unknown += [f"agent.allowed_users: {name!r} is a handle, ignored: list the person's "
                    "numeric user id instead" for name in identity.allowed_users
                    if not name.lstrip("-").isdigit()]
        for line in unknown:
            logger.warning("config: %s", line)
        swarm_raw = data.get("swarm") or {}
        swarm = dict(swarm_raw) if isinstance(swarm_raw, dict) else {}
        return cls(identity=identity, peers=peers, peer_roles=peer_roles, adapter=adapter, limits=limits,
                   fallback=fallback, bus=bus, projects=projects_dict, workspace=workspace,
                   github=github, control=control, web=web, state=state, security=security,
                   sandbox=sandbox, owed=owed, governance=governance, devenv=devenv,
                   _retired_limits=retired_limits,
                   desk=desk,
                   public_redactions=public_redactions, swarm=swarm, source_path=source_path,
                   _bus_poll_minutes_explicit=bool(bus_poll_explicit),
                   _projects_section=projects_present,
                   _workspace_section=workspace_present,
                   unknown_keys=unknown)

    # -- loading -----------------------------------------------------------------------
    @classmethod
    def load(cls, path: str | Path) -> "AgentConfig":
        config_path = Path(path).expanduser()
        if not config_path.exists():
            raise ConfigError(f"config not found: {config_path}")
        text = config_path.read_text(encoding="utf-8")
        if config_path.suffix in (".yaml", ".yml"):
            if not HAS_YAML:
                raise ConfigError("PyYAML is required to read config.yaml (pip install pyyaml)")
            data = yaml.safe_load(text) or {}
        else:
            import json
            data = json.loads(text)
        if not isinstance(data, dict):
            raise ConfigError("config root must be a mapping")
        config = cls.from_dict(data, source_path=config_path)
        from swarmly.telegram.roster import apply_roster
        apply_roster(config)                 # bots the admin admitted at runtime (#152)
        from swarmly.telegram.membership import apply_swarm_state
        apply_swarm_state(config)            # the role and team the swarm agreed on
        return config

    # -- validation --------------------------------------------------------------------
    def validate(self, require_token: bool = True) -> List[str]:
        """Return a list of human-readable problems; empty means the config is usable."""
        problems: List[str] = []
        if not self.identity.home_channel_id:
            problems.append("agent.home_channel_id is required — the group all bots talk in "
                            "(`swarmly-telegram discover` lists it)")
        if not self.identity.admin_user_id:
            problems.append("agent.admin_user_id is required: your Telegram user id, not 0")
        if require_token and not self.identity.token_is_present():
            problems.append(
                f"no bot token: set agent.bot_token, agent.bot_token_env, or "
                f"A2A_TELEGRAM_BOT_TOKEN_{self.identity.alias.upper()} in the environment")
        if self.security.admin_public_key:
            try:
                raw_key = base64.b64decode(
                    self.security.admin_public_key.encode("ascii"), validate=True)
                valid_key = len(raw_key) == 32
            except Exception:                          # noqa: BLE001 - reported as invalid
                valid_key = False
            if not valid_key:
                problems.append(
                    "security.admin_public_key must be a base64 Ed25519 public key")
        signing_env = str(getattr(self.security, "admin_signing_key_env", "") or "").strip()
        if signing_env and signing_env in self.adapter.pass_env:
            problems.append(
                f"adapter.pass_env must not include security.admin_signing_key_env "
                f"({signing_env}): the admin signing key never reaches the agent runtime")
        if self.adapter.enabled and self.adapter.type in ("codex_thread", "antigravity_thread"):
            if self.adapter.type == "codex_thread" and self.adapter.reply_timeout_seconds <= 0:
                problems.append("adapter.reply_timeout_seconds must be positive")
            if self.adapter.type == "codex_thread" and not self.adapter.conversation:
                problems.append(
                    "adapter.type 'codex_thread' requires adapter.conversation containing "
                    "a Codex session UUID or exact session name"
                )
        elif self.adapter.enabled and self.adapter.type != "echo":
            try:
                self.adapter.command_template()
            except ConfigError as exc:
                problems.append(str(exc))
        for alias, target in self.peers.items():
            if not target:
                problems.append(f"peer '{alias}' has an empty target")
        if self.identity.role:
            try:
                self.role()
            except Exception as exc:                        # RoleError, or an unreadable file
                problems.append(f"agent.role: {exc}")
        if self.identity.alias.lower() in {a.lower() for a in self.peers}:
            problems.append(f"peer list contains this agent's own alias '{self.identity.alias}'")
        for alias in self.owner_peers():
            problems.append(f"peer '{alias}' is not a bot (it is the owner, or its username "
                            "does not end in 'bot'); peers are the other bots only, and the "
                            "owner is agent.admin_user_id")
        if self.fallback.gitbus_poll_minutes < 0 or self.fallback.gitbus_poll_minutes > 180:
            # Name the key the operator actually wrote (review N1, round 3):
            # the resolved value is mirrored into ``fallback``, so only when
            # ``bus.poll_minutes`` was NOT the explicit source may the legacy
            # branch claim the legacy name.
            if not self._bus_poll_minutes_explicit:
                problems.append("fallback.gitbus_poll_minutes must be 0 (disabled) or between 1 and 180")
        # Issue #59: validate the new first-class bus: section with the same ranges.
        if self.bus.poll_minutes < 0 or self.bus.poll_minutes > 180:
            if self._bus_poll_minutes_explicit:
                problems.append("bus.poll_minutes must be 0 (disabled) or between 1 and 180")
        if not isinstance(self.bus.enabled, bool):
            problems.append("bus.enabled must be a boolean")
        if self.bus.swarm and (self.bus.poll_minutes <= 0 or not self.bus.enabled):
            problems.append("bus.swarm is set but the bus poller is off (bus.poll_minutes 0 "
                            "or bus.enabled false), so swarm lane mail would never be "
                            "delivered; set bus.poll_minutes to 1-180")
        if not self.bus.ref or not isinstance(self.bus.ref, str):
            problems.append("bus.ref must be a non-empty string")
        if self.bus.repo is not None and not isinstance(self.bus.repo, str):
            problems.append("bus.repo must be a string path")
        from swarmly.transports import TRANSPORT_KINDS
        if self.bus.transport not in TRANSPORT_KINDS:
            problems.append(f"bus.transport must be one of {', '.join(TRANSPORT_KINDS)} "
                            f"(got {self.bus.transport!r})")
        elif self.bus.transport == "folder":
            if not self.bus.folder:
                problems.append("bus.folder is required when bus.transport is 'folder'")
            elif not Path(self.bus.folder).is_dir():
                problems.append(f"bus.folder {self.bus.folder} does not exist "
                                "(is the sync client running and the folder shared?)")
        elif self.bus.transport == "gdrive" and not (self.bus.gdrive or {}).get("folder_id"):
            problems.append("bus.gdrive.folder_id is required when bus.transport is 'gdrive'")

        if self._workspace_section or self.workspace.root:
            problems.append(
                f"workspace.root is retired: adapter.cwd is the only root; remove it and let "
                f"projects live at <cwd>/<name> (see {_DESIGN_POINTER})")
            if self.workspace.root:
                w_root = Path(self.workspace.root).expanduser()
                if w_root.exists() and not w_root.is_dir():
                    problems.append(f"workspace.root is not a directory: {self.workspace.root}")
        if self._projects_section:
            problems.append(
                f"`projects:` in config.yaml is retired: projects live in the state store now; "
                f"remove the section and create them with /project new (see {_DESIGN_POINTER})")

        _REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")
        seen_topics: Dict[Tuple[Optional[int], int], str] = {}
        for pkey, proj in self.projects.items():
            if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", pkey):
                # The key names state files and worktree branches.
                problems.append(f"projects.{pkey!r}: use letters, digits, '.', '-' or '_' "
                                "in a project key, not starting with '.'")
            if pkey.strip().lower() in ("_scratch", ".swarmly-worktrees"):
                problems.append(f"projects.{pkey}: the name {pkey!r} is reserved for the "
                                "per-topic folders under adapter.cwd")
            if not proj.repo:
                problems.append(f"projects.{pkey}.repo is required")
            elif not _REPO_RE.fullmatch(proj.repo):
                problems.append(f"projects.{pkey}.repo must match 'owner/name' (got {proj.repo!r})")
            if not proj.cwd:
                if not project_cwd_for(self, pkey, proj.repo):
                    problems.append(f"projects.{pkey}.cwd is required")
            else:
                p_cwd = Path(proj.cwd).expanduser()
                if not p_cwd.exists():
                    problems.append(f"projects.{pkey}.cwd does not exist: {proj.cwd}")
            for item in proj.topics:
                cid, tid = item
                if not isinstance(tid, int) or isinstance(tid, bool):
                    problems.append(f"projects.{pkey}.topics: topic id must be an integer (got {tid!r})")
                    continue
                if tid <= 0:
                    # Forum topic ids are positive; General has none (it is the default).
                    problems.append(f"projects.{pkey}.topics: topic id must be positive (got {tid})")
                    continue
                topic_key = (cid, tid)
                if topic_key in seen_topics:
                    problems.append(f"topic {tid} is listed under multiple projects: '{seen_topics[topic_key]}' and '{pkey}'")
                else:
                    seen_topics[topic_key] = pkey
                if cid is None and self.identity.home_channel_id is not None:
                    home_topic_key = (self.identity.home_channel_id, tid)
                    if home_topic_key in seen_topics and seen_topics[home_topic_key] != pkey:
                        problems.append(f"topic {tid} is listed under multiple projects: '{seen_topics[home_topic_key]}' and '{pkey}'")
                elif cid is not None and cid == self.identity.home_channel_id:
                    none_topic_key = (None, tid)
                    if none_topic_key in seen_topics and seen_topics[none_topic_key] != pkey:
                        problems.append(f"topic {tid} is listed under multiple projects: '{seen_topics[none_topic_key]}' and '{pkey}'")

        if self.limits.max_parallel_turns > 1 and not self.limits.allow_shared_cwd:
            projs_no_worktrees = [p for p in self.projects.values() if not p.worktrees and p.cwd]
            for i, p1 in enumerate(projs_no_worktrees):
                for p2 in projs_no_worktrees[i + 1:]:
                    try:
                        same = Path(p1.cwd).expanduser().resolve() == Path(p2.cwd).expanduser().resolve()
                    except Exception:
                        same = Path(p1.cwd).expanduser() == Path(p2.cwd).expanduser()
                    # #486: a git checkout gets one copy per topic, so two projects sharing it
                    # is fine; outside a checkout the turns really do share one folder.
                    if same and not _is_git_checkout(p1.cwd):
                        problems.append(
                            f"projects '{p1.key}' and '{p2.key}' share the same cwd ({p1.cwd}) with "
                            "worktrees: false while limits.max_parallel_turns > 1 and limits.allow_shared_cwd is false"
                        )
        if self.github is not None:
            # The login is what the backstop polls for; without polling it is not needed.
            if not self.github.login and self.github.poll_minutes != 0:
                problems.append("github.login is required (this agent's GitHub account), "
                                "or set github.poll_minutes: 0")
            if not isinstance(self.github.poll_minutes, int) or isinstance(self.github.poll_minutes, bool) or self.github.poll_minutes < 0:
                problems.append("github.poll_minutes must be an integer >= 0")
            if not self.github.token_env:
                problems.append("github.token_env must not be empty")
            elif re.search(r"\b(ghp|gho|ghu|ghs|ghr)_|github_pat_", self.github.token_env):
                # A pasted token where its variable's name belongs: it would be looked up as
                # a variable name, found nowhere, and the agent left on the machine's login.
                problems.append("github.token_env holds a GitHub token, not the name of the "
                                "variable that holds it: put the token in .env (e.g. "
                                "GH_TOKEN_SWARM=...), set token_env: GH_TOKEN_SWARM, and "
                                "revoke the token if this file was shared")
            elif re.search(r"^A2A_KEY_|BOT_TOKEN", self.github.token_env, re.I):
                # Its value reaches the agent's runtime as GH_TOKEN.
                problems.append(f"github.token_env {self.github.token_env!r} names a bus key or "
                                "bot token, not a GitHub token")
        problems.extend(same_host_cwd_problems(self))
        return problems

    def check_notes(self) -> List[str]:
        """Warnings ``check`` prints beside a usable config (not refusals) (#819)."""
        notes: List[str] = []
        warning = cwd_checkout_warning(self)
        if warning:
            notes.append(warning)
        if self.limits.max_parallel_turns <= 1:
            notes.append(
                "limits.max_parallel_turns is 1: with home coordination on, the home "
                "coordinator cannot answer while a topic is working; set it to at least 2 "
                "on every bot that can coordinate")
        return notes

    def is_admin(self, user_id: Optional[int]) -> bool:
        return user_id is not None and self.identity.admin_user_id is not None \
            and int(user_id) == int(self.identity.admin_user_id)

    def is_member(self, user_id: Optional[int], username: Optional[str], is_bot: bool) -> bool:
        """Whether the author belongs to the swarm: the admin, a person whose numeric user
        id is in ``agent.allowed_users``, or a peer bot.

        Review P1-8: people are matched by user id only. A handle can be given up and
        claimed by someone else, so ``maintainer_username`` and handles in
        ``allowed_users`` grant nothing (the maintainer handle is used for display).
        """
        if self.is_admin(user_id):
            return True
        if is_bot:
            return self.peer_alias_for(username, user_id) is not None
        return user_id is not None and str(user_id) in set(self.identity.allowed_users)

    def role(self) -> Optional["Role"]:
        """This agent's role (agent.role), resolved against .agents/roles/ of the bus checkout
        and the built-in roles; None when no role is set. Raises RoleError.

        Only the bus checkout is searched: like the signing-key registry, it is a tree swarmly
        never moves forward on its own, whereas agents edit their working directories and
        check out pull-request branches there, which must not rewrite a reviewer's role."""
        return self.role_named(self.identity.role)

    def role_named(self, name: Optional[str]) -> Optional["Role"]:
        """One role by name, resolved exactly like :meth:`role` (dashboard v2 §6.1).

        A turn in a project topic carries the roles the project assigned this bot, so the
        channel loads each by name here; the source path and bus checkout are the same ones
        ``agent.role`` uses, so a project role reads the same file the role command shows.
        """
        spec = str(name or "").strip()
        if not spec:
            return None
        from swarmly.telegram.roles import load_role, role_dirs
        base = self.source_path.parent if self.source_path else None
        return load_role(spec, role_dirs(self.bus.repo), base=base)

    def roles_share_a_working_tree(self) -> Optional[str]:
        """The bus checkout, when it has project roles and is also the adapter's or a
        project's working directory (so agents edit the tree the roles come from)."""
        if not self.bus.repo:
            return None
        bus = Path(self.bus.repo).expanduser().resolve()
        if not (bus / ".agents" / "roles").is_dir():
            return None
        cwds = [self.adapter.cwd] + [p.cwd for p in self.projects.values()]
        for cwd in cwds:
            if cwd and Path(cwd).expanduser().resolve() == bus:
                return str(bus)
        return None

    def owner_peers(self) -> List[str]:
        """Peer aliases that are, or may be, a human rather than a bot.

        That is the owner (admin id or maintainer handle), or any username that does not end
        in "bot": Telegram requires every bot username to.
        """
        owner = {str(self.identity.admin_user_id)} if self.identity.admin_user_id else set()
        if self.identity.maintainer_username:
            owner.add(self.identity.maintainer_username.lstrip("@").lower())
        found = []
        for alias, target in self.peers.items():
            bare = str(target).strip().lstrip("@").lower()
            if bare in owner or (bare and not bare.isdigit() and not bare.endswith("bot")):
                found.append(alias)
        return found

    def peer_alias_for(self, username: Optional[str], user_id: Optional[int] = None) -> Optional[str]:
        """Resolve an incoming author to a peer alias, by username or by numeric id."""
        if username:
            bare = username.lstrip("@").lower()
            for alias, target in self.peers.items():
                if target.lstrip("@").lower() == bare or alias.lower() == bare:
                    return alias
        if user_id is not None:
            for alias, target in self.peers.items():
                if str(target).strip() == str(user_id):
                    return alias
        return None

    def bot_alias_for(self, handle: Optional[str]) -> Optional[str]:
        """Resolve a bot named by its alias, @username or configured name to its alias.

        ``peer_alias_for`` knows only the other bots; a project roster also names this bot,
        and an admin assigning it by its own @username must store the alias every member
        check compares (#938). A bot's own username matches in any case, with or without a
        leading ``@``, the same way a peer's does. Returns None for a name this config does
        not know.
        """
        if not handle:
            return None
        text = str(handle).strip()
        bare = text.lstrip("@").lower()
        if not bare:
            return None
        me = str(self.identity.alias or "").strip()
        if me and bare == me.lstrip("@").lower():
            return me
        peer = self.peer_alias_for(text)
        if peer:
            return str(peer).strip()
        names = {str(self.identity.name or "").strip().lstrip("@").lower(),
                 str(self.identity.username or "").strip().lstrip("@").lower()}
        names.discard("")
        if bare in names:
            return me
        return None

    def peer_username_for(self, alias: Optional[str]) -> Optional[str]:
        """Resolve a peer alias to its Telegram username with leading @."""
        if not alias:
            return None
        for a, target in self.peers.items():
            if a.lower() == alias.lower():
                target_str = str(target).strip()
                return target_str if target_str.startswith("@") else f"@{target_str}"
        return None


#: A private group's message link, ``https://t.me/c/<id>/<topic>/<message>``: the group's
#: chat id is ``-100`` followed by ``<id>``.
_CHAT_LINK = re.compile(r"(?:https?://)?t\.me/c/(\d+)(?:/\d+)*/?")


def _chat_id(value: Any) -> Optional[int]:
    """A chat id, also accepted as a message link copied from the group."""
    match = _CHAT_LINK.fullmatch(str(value or "").strip())
    if match:
        return int("-100" + match.group(1))
    return _as_int(value)


def _as_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    text = str(value).strip()
    # An unfilled template placeholder ("<FILL IN>") is "not set yet", not a malformed id:
    # validate() then reports the field as required, which is the useful message.
    if text.startswith("<") and text.endswith(">"):
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        raise ConfigError(f"expected an integer id, got {value!r}")
