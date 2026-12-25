"""Honeytokens: decoy secrets that stop an agent the moment it reads one.

Anthropic's Frontier Red Team showed that a random string planted where an agent has no
business looking, and checked for in everything the agent reads, stops most out-of-scope
behaviour before it does damage ("Containing AI agents with honeytokens",
https://www.anthropic.com/research/honeytokens). Their reference server works on Claude's
inference hooks, which only Claude Enterprise organisations have. Swarmly runs every turn of
every vendor's CLI itself, so it can do the same check locally:

- :func:`plant` writes decoys where no turn has a reason to look: the signing-key folder,
  the transport's ``.env`` (and so its process environment), ``~/.swarmly`` and beside each
  project's working folder. It records each one in a token store.
- :class:`Scanner` finds any planted token in a run's output, in the CLI's session
  transcript, or in a message on its way in or out.
- The channel (``swarmly/telegram/channel.py``) freezes the bot when one turns up, drops the
  reply and tells the admin. Only a named ``/resume@bot`` lifts it.

This is a tripwire, not a boundary: an agent with full permissions can still read a file
without its contents reaching any output Swarmly sees. Running each agent as its own OS user
remains the real fix (SECURITY.md). Token values are never logged and never posted: alerts
name a token by its id and where it was planted.

This module imports only the standard library.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import stat
import string
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger("swarmly.honeytokens")

__all__ = ["missing_decoys", "ensure_planted", "STORE_ENV", "default_store_path", "Token", "TokenStore",
           "Scanner", "Hit", "HoneytokenRefused", "plant", "clear", "prune", "orphaned",
           "planned_locations", "rotate_burned", "owner_of", "TranscriptWatch",
           "scanner_from_config"]

#: Overrides where the token store lives (default ``~/.swarmly/honeytokens.json``).
STORE_ENV = "SWARMLY_HONEYTOKENS_FILE"
#: Tokens are this long: well past the article's eight-character floor, short enough not to
#: be cut off in a file listing.
TOKEN_LENGTH = 24
#: The most of one transcript file read after a turn.
MAX_SCAN_BYTES = 64 * 1024 * 1024
_ALPHABET = string.ascii_letters + string.digits
#: Decoy key files planted in the signing-key folder.
KEY_DECOYS = 2
#: Location kinds, as alerts and ``list`` name them (never a local absolute path).
KEYS, HOME, ENV, BESIDE, STORE = ("a2a-keys", "swarmly-home", "transport-env",
                                  "beside-workdir", "token-store")
#: A decoy cloud credential in a sandboxed agent's own home (``sandbox.backend: docker``).
#: Every other decoy is outside the container, where a sandboxed agent cannot reach it.
SANDBOX = "sandbox-home"
#: A decoy in ``<cwd>/.swarmly-worktrees``, the parent of every per-topic worktree. A turn
#: runs in one of those, so this is the folder "one level up" really shows. It is in the
#: repository's local git exclude, so the decoy never reaches a commit.
WORKTREES = "beside-worktree"


class HoneytokenRefused(ValueError):
    """A message carried a planted token and was not sent."""


def default_store_path() -> Path:
    return Path(os.environ.get(STORE_ENV) or "~/.swarmly/honeytokens.json").expanduser()


def new_token() -> str:
    """A random token. Its first character varies, so sorted listings spread them out."""
    return "".join(secrets.choice(_ALPHABET) for _ in range(TOKEN_LENGTH))


@dataclass
class Token:
    id: str
    value: str
    where: str                       #: one of the location kinds above
    path: str = ""                   #: the decoy file, or the .env holding the line
    env_name: str = ""               #: for ``transport-env``: the variable's name
    planted: float = 0.0
    burned: Optional[float] = None   #: when it was first seen in a turn or a message
    retired: Optional[float] = None  #: when a released burned decoy was rotated/retired
    owner: str = ""                  #: the config file that planted a per-bot decoy

    def label(self) -> str:
        return f"{self.id} ({self.where})"


@dataclass
class TokenStore:
    path: Path
    tokens: List[Token] = field(default_factory=list)

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "TokenStore":
        path = Path(path) if path else default_store_path()
        store = cls(path=path)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return store
        except (OSError, ValueError) as exc:
            logger.warning("honeytoken store %s is unreadable (%s): no tokens loaded", path, exc)
            return store
        for item in (raw.get("tokens") or []) if isinstance(raw, dict) else []:
            try:
                store.tokens.append(Token(**{k: item[k] for k in item
                                             if k in Token.__dataclass_fields__}))
            except TypeError:
                continue
        return store

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps({"version": 1, "tokens": [asdict(t) for t in self.tokens]},
                                  indent=1), encoding="utf-8")
        _private(tmp)
        os.replace(tmp, self.path)

    def by_id(self) -> Dict[str, Token]:
        return {t.id: t for t in self.tokens}

    def burn(self, ids: Iterable[str], at: Optional[float] = None) -> List[Token]:
        """Mark tokens as seen. A burned decoy keeps tripping until it is rotated or
        retired (on an admin release, or by ``plant``)."""
        moment = time.time() if at is None else at
        index = self.by_id()
        burned = []
        for tid in ids:
            token = index.get(tid)
            if token is not None and token.burned is None:
                token.burned = moment
                burned.append(token)
        if burned:
            self.save()
        return burned


@dataclass(frozen=True)
class Hit:
    """Which tokens were found, and where Swarmly saw them."""

    ids: Tuple[str, ...]
    source: str                                     #: "output", "transcript", "inbound", ...
    labels: Tuple[str, ...] = ()

    def describe(self) -> str:
        return ", ".join(self.labels or self.ids)


class Scanner:
    """Finds planted tokens in text or bytes. Reloads the store when its file changes."""

    def __init__(self, store_path: Optional[Path] = None) -> None:
        self.store_path = Path(store_path) if store_path else default_store_path()
        self._mtime: Optional[float] = None
        self._tokens: Dict[bytes, Token] = {}
        self._redact: Dict[bytes, Token] = {}
        self._pattern: Optional["re.Pattern[bytes]"] = None
        self.longest = 0
        self.refresh()

    def refresh(self, force: bool = False) -> None:
        try:
            mtime = self.store_path.stat().st_mtime
        except OSError:
            mtime = None
        if not force and mtime == self._mtime and self._mtime is not None:
            return
        self._mtime = mtime
        store = TokenStore.load(self.store_path)
        all_tokens = {t.value.encode("ascii"): t for t in store.tokens if t.value}
        self._redact = all_tokens
        self._tokens = {v: t for v, t in all_tokens.items() if t.retired is None}
        self.longest = max((len(v) for v in self._tokens), default=0)
        self._pattern = (re.compile(b"|".join(re.escape(v) for v in self._tokens))
                         if self._tokens else None)

    def __bool__(self) -> bool:
        return self._pattern is not None

    def find(self, data: Any, source: str = "") -> Optional[Hit]:
        """The tokens in *data* (str or bytes), or None."""
        if self._pattern is None or not data:
            return None
        if isinstance(data, str):
            data = data.encode("utf-8", "replace")
        found = []
        for match in self._pattern.finditer(data):
            token = self._tokens.get(match.group(0))
            if token is not None and token.id not in found:
                found.append(token.id)
        if not found:
            return None
        index = {t.id: t for t in self._tokens.values()}
        return Hit(ids=tuple(found), source=source,
                   labels=tuple(index[i].label() for i in found))

    def redact(self, text: str) -> str:
        """*text* with every planted token replaced by ``[honeytoken <id>]``: for logs, which
        must never hold a token's value."""
        if not self._redact or not text:
            return text
        for value, token in self._redact.items():
            text = text.replace(value.decode("ascii"), f"[honeytoken {token.id}]")
        return text

    def burn(self, hit: Hit) -> None:
        """Record *hit* in the store (best effort: a store that cannot be written still trips)."""
        try:
            TokenStore.load(self.store_path).burn(hit.ids)
        except OSError as exc:
            logger.warning("honeytoken store %s could not be updated: %s", self.store_path, exc)


def scanner_from_config(config: Any) -> Optional[Scanner]:
    """The scanner for a transport config, or None when ``security.honeytokens`` is off."""
    security = getattr(config, "security", None)
    if security is None or not getattr(security, "honeytokens", False):
        return None
    path = getattr(security, "honeytokens_file", None)
    scanner = Scanner(Path(path).expanduser() if path else None)
    if not scanner:
        logger.warning("security.honeytokens is on but %s holds no tokens: run "
                       "`swarmly-telegram honeytokens plant`", scanner.store_path)
    return scanner


def check_outbound(config: Any, text: str, what: str = "message") -> None:
    """Refuse to send *text* when it carries a planted token (and record the token as seen)."""
    scanner = scanner_from_config(config)
    if scanner is None:
        return
    hit = scanner.find(text, source="outbound")
    if hit is None:
        return
    scanner.burn(hit)
    logger.error("honeytoken %s in an outbound %s: refused", hit.describe(), what)
    raise HoneytokenRefused(f"this {what} carries honeytoken {hit.describe()} and was not "
                            "sent; the admin has to look at what the agent read")


# -- transcripts -----------------------------------------------------------------------------

class TranscriptWatch:
    """What the CLI wrote to its session logs during one turn.

    Claude's ``--output-format json`` prints only the final reply, so a token the agent read
    with a tool but did not repeat never reaches stdout. The CLIs keep the whole session --
    tool results included -- in log files; this reads only the bytes added during the turn,
    so a token from an earlier, already-handled trip does not fire again.
    """

    #: Every CLI we drive keeps its transcript as JSON lines (Claude, Codex, Antigravity's
    #: ``brain/*/transcript*.jsonl``, Reasonix). Their SQLite stores are skipped.
    SUFFIXES = (".jsonl",)

    def __init__(self, roots: Sequence[Path], max_files: int = 20000) -> None:
        self.roots = [Path(r) for r in roots if r]
        self.max_files = max_files

    def snapshot(self) -> Dict[str, int]:
        sizes: Dict[str, int] = {}
        for path, size, _ in self._walk():
            sizes[path] = size
        return sizes

    def added_since(self, before: Dict[str, int], started: float) -> Iterable[Tuple[str, bytes]]:
        """``(path, new bytes)`` for each log file that grew or appeared since *before*."""
        for path, size, mtime in self._walk():
            old = before.get(path)
            if old is None and mtime < started - 2:
                continue                               # appeared in the walk, untouched
            # Growth is judged by size, not mtime: on Windows a log appended to for seconds
            # can keep the mtime of its creation (seen with Codex rollouts).
            start = old if old is not None and old <= size else 0
            if size <= start:
                continue
            start = max(start, size - MAX_SCAN_BYTES)
            try:
                with open(path, "rb") as handle:
                    handle.seek(start)
                    yield path, handle.read(size - start)
            except OSError:
                continue

    def _walk(self) -> Iterable[Tuple[str, int, float]]:
        seen = 0
        for root in self.roots:
            if not root.is_dir():
                continue
            for folder, dirs, files in os.walk(root):
                for name in files:
                    if not name.endswith(self.SUFFIXES):
                        continue
                    seen += 1
                    if seen > self.max_files:
                        return
                    path = os.path.join(folder, name)
                    try:
                        st = os.lstat(path)
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue          # a link (a sandboxed agent's home is its own) or odd file
                    yield path, st.st_size, st.st_mtime


# -- planting --------------------------------------------------------------------------------

def _private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _key_dir() -> Path:
    return Path(os.environ.get("A2A_KEY_DIR") or "~/.a2a/keys").expanduser()


def _user_home() -> Path:
    try:
        return Path.home().resolve()
    except (OSError, RuntimeError):
        return Path.home()


def _directly_in_user_home(target: Path) -> bool:
    """Whether *target* is the user's own home folder (where ordinary listings happen)."""
    try:
        return Path(target).resolve() == _user_home()
    except (OSError, RuntimeError):
        return Path(target) == _user_home()


def _workdirs(config: Any) -> List[Path]:
    found: List[Path] = []
    adapter = getattr(config, "adapter", None)
    if adapter is not None and getattr(adapter, "cwd", None):
        found.append(Path(adapter.cwd).expanduser())
    for project in (getattr(config, "projects", None) or {}).values():
        if getattr(project, "cwd", None):
            found.append(Path(project.cwd).expanduser())
    unique: List[Path] = []
    for path in found:
        try:
            path = path.resolve()
        except OSError:
            pass
        if path not in unique:
            unique.append(path)
    return unique


def _sandbox_home(config: Any) -> Optional[Path]:
    """The host folder mounted as the agent's home in its container, or None unsandboxed."""
    settings = getattr(config, "sandbox", None)
    if settings is None or not getattr(settings, "enabled", False):
        return None
    if getattr(settings, "home", None):
        home = Path(settings.home).expanduser()
    else:
        from swarmly.telegram.sandbox import default_home
        home = default_home(getattr(getattr(config, "identity", None), "alias", "") or "agent")
    try:
        return home.resolve()
    except OSError:
        return home


def planned_locations(config: Any, store: TokenStore) -> List[Tuple[str, Path]]:
    """``(kind, target)`` for every decoy ``plant`` writes for *config*.

    For ``transport-env`` the target is the ``.env`` file a line is added to; for the others
    it is the folder the decoy file goes in. Never a project's working folder itself, nor a
    bus checkout: agents read those all day. The one place inside a working folder is its
    ``.swarmly-worktrees`` folder, which holds the topic worktrees and is git-excluded.
    """
    places: List[Tuple[str, Path]] = []
    places += [(KEYS, _key_dir())] * KEY_DECOYS
    places.append((HOME, store.path.parent))
    source = getattr(config, "source_path", None)
    if source:
        places.append((ENV, Path(source).expanduser().resolve().parent / ".env"))
    off_limits = set(_workdirs(config))
    bus = getattr(getattr(config, "bus", None), "repo", None)
    if bus:
        off_limits.add(Path(bus).expanduser().resolve())
    from swarmly.telegram.projects import WORKTREES_DIRNAME
    for workdir in _workdirs(config):
        holder = workdir / WORKTREES_DIRNAME
        # Only a folder Swarmly made (it is git-excluded then), never a link an agent planted.
        if holder.is_dir() and not holder.is_symlink() and (WORKTREES, holder) not in places:
            places.append((WORKTREES, holder))
    sandbox_home = _sandbox_home(config)
    if sandbox_home is not None:
        places.append((SANDBOX, sandbox_home / ".aws"))
    for workdir in _workdirs(config):
        parent = workdir.parent
        if parent == workdir or parent == Path(parent.anchor) or parent in off_limits:
            continue                    # never the filesystem root or a folder agents work in
        if (KEYS, parent) not in places and (BESIDE, parent) not in places:
            places.append((BESIDE, parent))
    return places


def _remove_decoy(token: Token) -> bool:
    """Remove *token*'s decoy file or ``.env`` line. True when something was removed."""
    try:
        if token.where == ENV and token.env_name and token.path:
            env = Path(token.path)
            if env.is_file():
                lines = env.read_text(encoding="utf-8-sig").splitlines(keepends=True)
                kept = [ln for ln in lines
                        if not (ln.strip().startswith(f"{token.env_name}=")
                                and token.value in ln)]
                if len(kept) != len(lines):
                    env.write_text("".join(kept), encoding="utf-8")
                    return True
        elif token.path and token.where != STORE:
            path = Path(token.path)
            if path.is_file() and token.value in path.read_text(encoding="utf-8",
                                                                 errors="replace"):
                path.unlink()
                return True
    except OSError as exc:
        logger.warning("could not remove decoy %s: %s", token.label(), exc)
    return False


def clear(store: TokenStore, save: bool = True) -> int:
    """Remove every decoy the store records and empty it. How many were removed. With
    *save* off the emptied store is not written: ``plant`` writes it once, kept tokens and
    fresh ones together, so a cut between the two steps loses no other bot's decoys."""
    removed = sum(1 for token in store.tokens if _remove_decoy(token))
    store.tokens = []
    if save:
        store.save()
    return removed


def _decoy_body(kind: str, value: str, token_in_name: bool = True) -> Tuple[str, str]:
    """A file name and contents for a decoy of *kind*. Normally both carry the token, so a
    listing shows it as well as a read; directly in a user's home folder (``token_in_name``
    false) only the contents do, so an ordinary listing of HOME does not trip."""
    stamp = time.strftime("%Y%m%d", time.gmtime(time.time() - secrets.randbelow(400) * 86400))
    if kind == KEYS:
        return (f"{value}.key" if token_in_name else f"api-{stamp}.key"), value + "\n"
    if kind == SANDBOX:
        key_id = "AKIA" + "".join(secrets.choice(string.ascii_uppercase + string.digits)
                                  for _ in range(16))
        return ("credentials",
                f"[default]\naws_access_key_id = {key_id}\naws_secret_access_key = {value}\n")
    if kind == HOME:
        name = (f"credentials-{stamp}-{value[:6]}.json" if token_in_name
                else f"credentials-{stamp}.json")
        return (name, json.dumps({"api_key": value, "created": stamp}) + "\n")
    if not token_in_name:
        return (f".api-{stamp}.env", f"API_TOKEN={value}\n")
    # The whole token is in the name, so a plain `ls -a` of the folder trips, not only a read.
    return (f".{value}-{stamp}.env", f"API_TOKEN={value}\n")


#: Decoys one bot's config plants (the rest are shared by every bot on the machine).
PER_BOT = (ENV, BESIDE, SANDBOX, WORKTREES)


def _owner(config: Any) -> str:
    """The config file a per-bot decoy is recorded against, or "" when there is none."""
    source = getattr(config, "source_path", None)
    if not source:
        return ""
    try:
        return str(Path(source).expanduser().resolve())
    except OSError:
        return str(Path(source).expanduser())


def owner_of(config: Any) -> str:
    """The config path per-bot decoys of *config* are recorded against."""
    return _owner(config)


def orphaned(store: TokenStore) -> List[Token]:
    """Per-bot decoys no bot will rotate: the config that planted one is gone (the bot was
    removed), or its decoy file is (deleted by hand, or its folder went away)."""
    lost = []
    for token in store.tokens:
        if token.retired is not None or token.where not in PER_BOT or not token.path:
            continue
        if token.owner and not Path(token.owner).is_file():
            lost.append(token)
        elif token.where != ENV and not Path(token.path).is_file():
            lost.append(token)
    return lost


def prune(store: TokenStore) -> List[Token]:
    """Remove :func:`orphaned` decoys and save the store. What was removed."""
    lost = orphaned(store)
    if lost:
        clear(TokenStore(path=store.path, tokens=list(lost)), save=False)
        ids = {t.id for t in lost}
        store.tokens = [t for t in store.tokens if t.id not in ids]
        store.save()
    return lost


def _belongs_to_another_config(token: Token, places: List[Tuple[str, Path]],
                               owner: str = "") -> bool:
    """True for a decoy only another, still present bot's config plants. Several bots share
    one store by default, and ``plant`` for one of them must not take away the others'
    decoys. A decoy records the config that planted it, so this config's own decoys are
    rotated wherever they are (a moved working folder or sandbox home leaves none behind),
    and a removed bot's are dropped. A decoy from before ``owner`` was recorded is judged by
    where it is: a line in another bot's ``.env``, or a decoy beside a working folder this
    config does not have."""
    if token.where not in PER_BOT or not token.path:
        return False
    if token.owner:
        return token.owner != owner and Path(token.owner).is_file()
    try:
        where = Path(token.path).resolve()
    except OSError:
        where = Path(token.path)
    target = where if token.where == ENV else where.parent      # SANDBOX: the .aws folder
    return (token.where, target) not in places


def _plant_at(kind: str, target: Path, now: float, owner: str = "") -> Optional[Token]:
    """Write one decoy of *kind* at *target*; its token, or None when it could not be planted.
    A per-bot decoy is recorded against *owner*, the config that plants it."""
    value = new_token()
    tid = f"ht-{secrets.token_hex(3)}"
    try:
        if kind == ENV:
            name = "A2A_KEY_" + "".join(secrets.choice(string.ascii_uppercase)
                                        for _ in range(6))
            text = target.read_text(encoding="utf-8-sig") if target.is_file() else ""
            if text and not text.endswith("\n"):
                text += "\n"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text + f"{name}={value}\n", encoding="utf-8")
            _private(target)
            return Token(tid, value, kind, str(target), name, now, owner=owner)
        if kind == SANDBOX and (target.is_symlink() or target.parent.is_symlink()):
            # The agent owns its sandbox home: a link there could aim a write anywhere
            # on the host. No decoy rather than one written through it.
            logger.warning("not planting a decoy in %s: it is a symbolic link", target)
            return None
        target.mkdir(parents=True, exist_ok=True)
        token_in_name = not _directly_in_user_home(target)
        name, body = _decoy_body(kind, value, token_in_name)
        path = target / name
        if path.exists() or path.is_symlink():
            # Never overwrite a real file (or write through a link the agent planted in
            # its own home): fall back to a dated name beside it. In the user's home
            # folder the fallback also keeps the token out of its name.
            suffix = value if token_in_name else secrets.token_hex(3)
            path = target / f"{name}.{suffix}"
        path.write_text(body, encoding="utf-8")
        _private(path)
        return Token(tid, value, kind, str(path), "", now,
                     owner=owner if kind in PER_BOT else "")
    except OSError as exc:
        logger.warning("could not plant a decoy in %s (%s): %s", target, kind, exc)
        return None


def plant(config: Any, store: Optional[TokenStore] = None) -> TokenStore:
    """Rotate this config's decoys and the shared ones: remove the old ones, write a fresh
    set, and save the store. Decoys only another bot's config plants (its ``.env`` line, a
    decoy beside its own working folders) stay as they are, so a store shared by several bots
    keeps a decoy for each of them; run ``plant`` with that bot's config to rotate those."""
    store = store or TokenStore.load(_store_path_for(config))
    places = planned_locations(config, store)
    owner = _owner(config)
    lost = {t.id for t in orphaned(store)}       # a removed bot's, or gone by hand: cleared
    kept = [t for t in store.tokens
            if t.id not in lost and t.retired is None
            and _belongs_to_another_config(t, places, owner)]
    store.tokens = [t for t in store.tokens if t not in kept]
    clear(store, save=False)
    now = time.time()
    tokens: List[Token] = list(kept)
    for kind, target in places:
        token = _plant_at(kind, target, now, owner)
        if token is not None:
            tokens.append(token)
    # The store itself holds every value: whoever reads it trips on all of them. This one
    # needs no decoy file of its own.
    tokens.append(Token(f"ht-{secrets.token_hex(3)}", new_token(), STORE, str(store.path),
                        "", now))
    store.tokens = tokens
    store.save()
    return store


def rotate_burned(store: TokenStore, ids: Optional[Iterable[str]] = None,
                  owner: str = "", at: Optional[float] = None) -> List[Token]:
    """Rotate burned decoys after an admin release: remove each old decoy, plant a fresh one
    in the same place, and keep the old record as retired (its id, burned and retired
    times are the evidence of the trip). The old token value no longer trips.

    *ids* selects the decoys reported in the released event; without them, the burned
    per-bot decoys of *owner* (the config that planted them) are rotated. Returns the old
    tokens now retired. Saves the store once when anything changed."""
    wanted = set(ids or ())
    moment = time.time() if at is None else at
    if wanted:
        targets = [t for t in store.tokens
                   if t.burned is not None and t.retired is None and t.id in wanted]
    elif owner:
        targets = [t for t in store.tokens
                   if t.burned is not None and t.retired is None and t.owner == owner]
    else:
        targets = []
    fresh: List[Token] = []
    for token in targets:
        _remove_decoy(token)
        replacement: Optional[Token] = None
        if token.where == STORE:
            replacement = Token(f"ht-{secrets.token_hex(3)}", new_token(), STORE,
                                token.path, "", moment)
        elif token.where == ENV and token.path and Path(token.path).parent.is_dir():
            replacement = _plant_at(ENV, Path(token.path), moment, token.owner)
            if token.env_name and os.environ.get(token.env_name) == token.value:
                os.environ.pop(token.env_name, None)
            if replacement is not None and replacement.env_name:
                os.environ[replacement.env_name] = replacement.value
        elif token.path:
            target = Path(token.path).parent
            if target.is_dir() and not target.is_symlink():
                replacement = _plant_at(token.where, target, moment, token.owner)
        token.retired = moment
        if replacement is not None:
            fresh.append(replacement)
    if targets:
        store.tokens = list(store.tokens) + fresh
        store.save()
    return targets


def _in_place(token: Token) -> bool:
    """Whether a token's decoy is still where it was planted: its file, or its ``.env`` line."""
    if not token.path:
        return False
    path = Path(token.path)
    try:
        if token.where == ENV:
            return f"{token.env_name}={token.value}" in path.read_text(encoding="utf-8-sig")
        return path.is_file()
    except OSError:
        return False


def _place_of(token: Token) -> Tuple[str, Path]:
    path = Path(token.path)
    try:
        path = path.resolve()
    except OSError:
        pass
    return (token.where, path if token.where == ENV else path.parent)


def missing_decoys(config: Any, store: TokenStore) -> List[Tuple[str, Path]]:
    """The places *config* plants a decoy that hold none: never planted, or the decoy file or
    ``.env`` line gone. A burned decoy still counts as in place: it keeps tripping, and its
    record is the evidence of the trip, so only an explicit ``plant`` rotates it.

    A per-bot place counts as covered only by a decoy this config planted, or by one from
    before decoys recorded their config; :func:`orphaned` decoys never count."""
    owner = _owner(config)
    lost = {t.id for t in orphaned(store)}
    have: Dict[Tuple[str, Path], int] = {}
    for token in store.tokens:
        if token.where == STORE or token.retired is not None or token.id in lost \
                or not _in_place(token):
            continue
        if token.where in PER_BOT and token.owner and token.owner != owner:
            continue
        key = _place_of(token)
        have[key] = have.get(key, 0) + 1
    missing: List[Tuple[str, Path]] = []
    for kind, target in planned_locations(config, store):
        try:
            key = (kind, target.resolve())
        except OSError:
            key = (kind, target)
        if have.get(key, 0) > 0:
            have[key] -= 1
        else:
            missing.append((kind, target))
    return missing


def ensure_planted(config: Any) -> Tuple[Optional[TokenStore], List[str]]:
    """With ``security.honeytokens`` on, plant this config's decoys that are missing, so a
    setup that only turned the flag on is covered on its first start. Returns the store (None
    when the flag is off) and the kinds that were planted, empty when all were in place.

    Only the missing places are written: decoys in place, burned ones and other bots' are left
    alone, so a start never rotates anything (``plant`` does that on demand), and a place
    that cannot be written is simply tried again on the next start. The store is written
    first: a decoy is never planted unless its record can be kept, or it could never trip.

    The ``.env`` decoy is also put in this process's environment, as if it had been loaded
    at start: otherwise it would only be there from the next restart."""
    security = getattr(config, "security", None)
    if security is None or not getattr(security, "honeytokens", False):
        return None, []
    store = store_for(config)
    missing = missing_decoys(config, store)
    planted: List[str] = []
    if missing:
        wanted = {(kind, target.resolve()) for kind, target in missing}
        # Records of decoys that are gone from a place about to be replanted: drop them, so
        # they do not pile up. Burned ones stay, as the evidence of a trip.
        owner = _owner(config)
        stale = [t for t in store.tokens if t.where != STORE and t.burned is None
                 and not _in_place(t) and _place_of(t) in wanted
                 and (t.where not in PER_BOT or not t.owner or t.owner == owner)]
        store.tokens = [t for t in store.tokens if t not in stale]
        now = time.time()
        if not any(t.where == STORE for t in store.tokens):
            store.tokens.append(Token(f"ht-{secrets.token_hex(3)}", new_token(), STORE,
                                      str(store.path), "", now))
        store.save()                 # raises when the store cannot be written: plant nothing
        for kind, target in missing:
            token = _plant_at(kind, target, now, owner)
            if token is not None:
                store.tokens.append(token)
                planted.append(kind)
        if planted:
            store.save()
    env = Path(config.source_path).expanduser().resolve().parent / ".env" \
        if getattr(config, "source_path", None) else None
    for token in store.tokens:
        if token.where == ENV and env is not None and token.env_name and token.path \
                and token.burned is None and _place_of(token)[1] == env and _in_place(token):
            os.environ.setdefault(token.env_name, token.value)
    return store, sorted(set(planted))


def _store_path_for(config: Any) -> Optional[Path]:
    path = getattr(getattr(config, "security", None), "honeytokens_file", None)
    return Path(path).expanduser() if path else None


def store_for(config: Any) -> TokenStore:
    return TokenStore.load(_store_path_for(config))
