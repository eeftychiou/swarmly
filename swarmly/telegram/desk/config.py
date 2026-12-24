"""``desk.yaml``: the standalone desk's own configuration (dashboard v2 §3.3, slice 2.2, #577).

The desk is not a worker: it runs no agent and no model, so it does not read the worker
``config.yaml``. Its schema is deliberately small::

    desk:
      name: SwarmDeskBot            # the bot's Telegram username, without the @
      bot_token: "123456:ABC..."    # or bot_token_env: SWARM_DESK_BOT_TOKEN
      home_channel_id: -1001234567890
      admin_user_id: 1234567890     # the human the desk acts for
      state_dir: ~/.swarmly         # optional: the desk's own ledger (2.3)
      state_topic_id: 1234          # optional: the Swarm pulse topic the store is pinned in
      web_port: 8787                # optional: the loopback port the page is served on
      public_host: desk.example.ts.net  # optional: the name the Mini App is opened under
      github:                       # optional: the account the workers poll with
        login: efty-swarm-bot       # add refuses a repo this account cannot read (§5.4)
        token_env: GH_TOKEN

``bot_token_env`` names an environment variable (a ``.env`` beside the file is read too); with
neither, ``A2A_DESK_BOT_TOKEN`` is tried. Nothing here is a secret beyond the token, which is
why the token is never printed and a missing one is reported, not guessed.
"""

from __future__ import annotations

import difflib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from swarmly.telegram.config import ConfigError, load_env

try:                                       # checked on load, so a missing extra says why
    import yaml
    HAS_YAML = True
except ImportError:                        # pragma: no cover - the telegram extra has it
    yaml = None                            # type: ignore[assignment]
    HAS_YAML = False

#: The keys ``desk.yaml`` reads. Anything else is a typo until this list grows.
KNOWN_KEYS = ("name", "bot_token", "bot_token_env", "home_channel_id", "admin_user_id",
              "state_dir", "state_topic_id", "web_port", "public_host", "github",
              "admin_public_key")

#: A private group's message link, ``https://t.me/c/<id>/<topic>/<message>``.
_CHAT_LINK = re.compile(r"(?:https?://)?t\.me/c/(\d+)(?:/\d+)*/?")

#: The environment variable tried when neither ``bot_token`` nor ``bot_token_env`` is set.
TOKEN_ENV = "A2A_DESK_BOT_TOKEN"


def default_state_dir() -> Path:
    """Where the desk keeps its own ledger: ``~/.swarmly`` like the workers' state root."""
    return Path.home() / ".swarmly"


def _as_int(where: str, value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    text = str(value).strip()
    # An unfilled template placeholder is "not set yet": validate() names the field.
    if text.startswith("<") and text.endswith(">"):
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        raise ConfigError(f"desk.{where}: expected an integer id, got {value!r}")


def _chat_id(value: Any) -> Optional[int]:
    """A chat id, also accepted as a ``t.me/c/…`` link copied from the group."""
    text = str(value or "").strip()
    match = _CHAT_LINK.fullmatch(text)
    if match:
        return int("-100" + match.group(1))
    return _as_int("home_channel_id", value)


def _unknown_keys(data: Dict[str, Any], desk: Dict[str, Any]) -> List[str]:
    """One line per key the loader does not read, with the closest known key."""
    found: List[str] = []
    for key in data:
        if str(key) != "desk":
            found.append(f"{key}: unknown key, ignored (only 'desk' is read)")
    for key in desk:
        name = str(key)
        if name in KNOWN_KEYS:
            continue
        close = difflib.get_close_matches(name, KNOWN_KEYS, n=1)
        hint = f" (did you mean desk.{close[0]}?)" if close else ""
        found.append(f"desk.{name}: unknown key, ignored{hint}")
    github = desk.get("github")
    if isinstance(github, dict):
        for key in github:
            name = str(key)
            if name in ("login", "token_env"):
                continue
            close = difflib.get_close_matches(name, ("login", "token_env"), n=1)
            hint = f" (did you mean desk.github.{close[0]}?)" if close else ""
            found.append(f"desk.github.{name}: unknown key, ignored{hint}")
    return found


@dataclass
class DeskGitHub:
    """The GitHub identity the workers poll with (design §5.4), for add's reachability check.

    The desk runs no poller, but a project it adds is polled by a worker; so the account that
    will read the repo is named here, and ``project.add`` refuses one it cannot. Without this
    block the desk cannot check -- the same as a worker without a ``github`` section.
    """

    login: str = ""
    token_env: str = "GH_TOKEN"


@dataclass
class DeskConfig:
    """The desk's Telegram identity and where it keeps its own state."""

    name: str
    bot_token: str = ""
    home_channel_id: Optional[int] = None
    admin_user_id: Optional[int] = None
    state_dir: Path = field(default_factory=default_state_dir)
    #: The Swarm pulse topic the store's snapshot is pinned in. Unset: the desk learns it from
    #: the topic names in its updates (and a pin read at start needs it named).
    state_topic_id: Optional[int] = None
    #: The loopback port the read-only page is served on (design v2 §9: 8787).
    web_port: int = 8787
    #: The name the Mini App is opened under (Tailscale Funnel). Empty: a loopback page only,
    #: which needs no ``initData``; with a name, every state read needs the desk's own login.
    public_host: str = ""
    #: Optional Ed25519 public key for verifying quarantine release records (#951).
    admin_public_key: str = ""
    #: The account the workers poll with (optional): ``project.add`` checks readability.
    github: Optional[DeskGitHub] = None
    source_path: Optional[Path] = None
    #: Keys in the raw file that nothing reads (reported by ``check``, never fatal).
    unknown_keys: List[str] = field(default_factory=list, repr=False, compare=False)

    # -- construction ------------------------------------------------------------------
    @classmethod
    def from_dict(cls, data: Dict[str, Any],
                  source_path: Optional[Path] = None) -> "DeskConfig":
        if not isinstance(data, dict):
            raise ConfigError("desk config root must be a mapping")
        if source_path is not None:
            load_env([source_path.parent])
        else:
            load_env()

        raw = data.get("desk")
        if raw is None:
            raise ConfigError("'desk' section is required: name, bot_token, home_channel_id, "
                              "admin_user_id")
        if not isinstance(raw, dict):
            raise ConfigError("'desk' must be a mapping")

        token = str(raw.get("bot_token") or "").strip()
        token_env = str(raw.get("bot_token_env") or "").strip()
        if not token and token_env:
            token = str(os.environ.get(token_env, "")).strip()
        if not token:
            token = str(os.environ.get(TOKEN_ENV, "")).strip()

        state = raw.get("state_dir")
        state_dir = Path(str(state)).expanduser() if state else default_state_dir()

        github_raw = raw.get("github")
        github: Optional[DeskGitHub] = None
        if isinstance(github_raw, dict):
            github = DeskGitHub(
                login=str(github_raw.get("login") or "").strip(),
                token_env=str(github_raw.get("token_env") or "GH_TOKEN").strip() or "GH_TOKEN")
        elif github_raw is not None:
            raise ConfigError("'desk.github' must be a mapping (login, token_env)")

        port_raw = raw.get("web_port")
        web_port = 8787 if port_raw is None or str(port_raw).strip() == "" else \
            _as_int("web_port", port_raw)
        return cls(
            name=str(raw.get("name") or "").strip().lstrip("@"),
            bot_token=token,
            home_channel_id=_chat_id(raw.get("home_channel_id")),
            admin_user_id=_as_int("admin_user_id", raw.get("admin_user_id")),
            state_dir=state_dir,
            state_topic_id=_as_int("state_topic_id", raw.get("state_topic_id")),
            web_port=int(web_port if web_port is not None else 8787),
            public_host=str(raw.get("public_host") or "").strip().lower(),
            admin_public_key=str(raw.get("admin_public_key") or "").strip(),
            github=github,
            source_path=source_path,
            unknown_keys=_unknown_keys(data, raw),
        )

    @classmethod
    def load(cls, path: str | Path) -> "DeskConfig":
        config_path = Path(path).expanduser()
        if not config_path.exists():
            raise ConfigError(f"config not found: {config_path}")
        text = config_path.read_text(encoding="utf-8")
        if config_path.suffix in (".yaml", ".yml"):
            if not HAS_YAML:
                raise ConfigError("PyYAML is required to read desk.yaml "
                                  "(pip install pyyaml)")
            try:
                data = yaml.safe_load(text) or {}
            except yaml.YAMLError as exc:
                # Never str(exc): PyYAML quotes the offending line, which may be the token.
                # The parser's own problem and position are enough to find it.
                problem = str(getattr(exc, "problem", "") or "invalid YAML")
                mark = getattr(exc, "problem_mark", None)
                where = (f" at line {mark.line + 1}, column {mark.column + 1}"
                         if mark is not None else "")
                raise ConfigError(f"could not read {config_path}: {problem}{where}") from None
        else:
            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                # Same rule as YAML: the line's content can be the token.
                raise ConfigError(f"could not read {config_path}: {exc.msg} at line "
                                  f"{exc.lineno}, column {exc.colno}") from None
        return cls.from_dict(data, source_path=config_path)

    # -- reading -----------------------------------------------------------------------
    @property
    def username(self) -> str:
        return self.name if self.name.startswith("@") else f"@{self.name}"

    def token_is_present(self) -> bool:
        return bool(self.bot_token)

    # -- validation --------------------------------------------------------------------
    def validate(self, require_token: bool = True) -> List[str]:
        """Return human-readable problems; an empty list means the file is usable."""
        problems: List[str] = []
        if not self.name:
            problems.append("desk.name is required — the desk bot's Telegram username, "
                            "without the @ (from @BotFather)")
        if not self.home_channel_id:
            problems.append("desk.home_channel_id is required — the group the swarm talks in "
                            "(swarmly-telegram discover lists it)")
        if not self.admin_user_id:
            problems.append("desk.admin_user_id is required: the admin's Telegram user id, "
                            "not 0")
        if require_token and not self.token_is_present():
            problems.append("no desk bot token: set desk.bot_token, desk.bot_token_env, or "
                            f"{TOKEN_ENV} in the environment")
        if not 0 <= int(self.web_port or 0) <= 65535:
            problems.append(f"desk.web_port must be 0-65535 (got {self.web_port})")
        if "://" in self.public_host or "/" in self.public_host:
            problems.append("desk.public_host must be a host name, not a URL "
                            "(e.g. desk.example.ts.net)")
        if self.github is not None and not self.github.login:
            problems.append("desk.github.login is required when desk.github is set — "
                            "the GitHub account the workers poll with")
        problems.extend(self.unknown_keys)
        return problems
