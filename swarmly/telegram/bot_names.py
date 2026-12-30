"""One canonical alias per bot, resolved and compared in one place (#1082).

A bot is known by its published profile (``agent/<alias>/profile``) or this bot's config
(its own identity and its peers).  Both its alias and its Telegram handle name the same
bot; a name that fits no bot or more than one is not resolved.  Every comparison of two
bot names goes through :func:`same_bot`, and the registry resolves an ``ASSIGN`` line with
:func:`resolve_bot` before storing the canonical alias.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Tuple

from swarmly.state import keys as K


#: Punctuation a sentence or list wraps around a written bot name, never part of an alias.
_NAME_PUNCTUATION = " \t\r\n.,;:!?()[]{}<>\"'`\u2018\u2019\u201c\u201d\u2026"


def clean_bot_name(name: Any) -> str:
    """The written bot name without a leading ``@`` or punctuation around it (#1096).

    ``Antigravity,``, ``@antigravity.`` and ``ANTIGRAVITY`` all become ``antigravity``.
    """
    text = str(name or "").strip()
    while True:
        cleaned = text.strip(_NAME_PUNCTUATION)
        if cleaned.startswith("@"):
            cleaned = cleaned[1:]
        cleaned = cleaned.strip(_NAME_PUNCTUATION)
        if cleaned == text:
            return cleaned
        text = cleaned


def _bare(name: Any) -> str:
    return K.norm(clean_bot_name(name))


def _handle_name(value: Any) -> str:
    raw = str(value or "").strip().lstrip("@")
    if not raw or raw.isdigit():
        return ""                                  # a numeric Telegram id is not a name
    return raw


@dataclass(frozen=True)
class BotResolution:
    """What a name resolved to: one canonical alias, or why it did not."""

    alias: str = ""
    reason: str = ""
    candidates: Tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return bool(self.alias and not self.reason)

    @property
    def ambiguous(self) -> bool:
        return bool(self.candidates)


def _entry_names(*names: Any) -> set:
    out = set()
    for name in names:
        bare = _bare(_handle_name(name))
        if bare:
            out.add(bare)
    return out


def _add_new(bots: Dict[str, Dict[str, Any]], alias: Any, *names: Any) -> None:
    display = str(alias or "").strip().lstrip("@")
    key = _bare(display)
    if not key:
        return
    entry = bots.setdefault(key, {"alias": display, "names": set(), "source": "config"})
    if not entry["names"]:
        entry["names"] = _entry_names(display, *names)
    else:
        entry["names"] |= _entry_names(display, *names)


def _known_bots(store: Any, config: Any) -> Dict[str, Dict[str, Any]]:
    """Every known bot by normalized canonical alias, with the names that point at it.

    Published profiles come first: they name a bot by the alias it chose for itself, so a
    config peer spelling ("Claude" for "Claudebot") resolves to the published alias.
    """
    bots: Dict[str, Dict[str, Any]] = {}
    if store is not None:
        try:
            keys = list(store.keys("agent/"))
        except Exception:                          # noqa: BLE001 - an unreadable store has none
            keys = []
        for key in keys:
            if not str(key).endswith("/profile"):
                continue
            try:
                record = store.read(key)
            except Exception:                      # noqa: BLE001
                continue
            if not isinstance(record, dict):
                continue
            alias = str(record.get("alias") or "").strip().lstrip("@")
            if not alias:
                continue
            try:
                owned = K.valid(key) and K.owner(key) == K.norm(alias)
            except Exception:                      # noqa: BLE001 - malformed key
                owned = False
            if not owned:
                continue                           # a body cannot claim another bot's alias
            key_norm = _bare(alias)
            if key_norm in bots:
                bots[key_norm]["names"] |= _entry_names(alias, record.get("handle"))
            else:
                bots[key_norm] = {"alias": alias, "source": "profile",
                                  "names": _entry_names(alias, record.get("handle"))}

    def add_config(alias: Any, *names: Any, own: bool = False) -> None:
        display = str(alias or "").strip().lstrip("@")
        alias_key = _bare(display)
        handles = _entry_names(*names)
        tokens = _entry_names(display) | handles
        if not alias_key and not tokens:
            return
        # A profile that publishes this alias owns it (the bot's own chosen name wins).
        exact = bots.get(alias_key) if alias_key else None
        if exact is not None and exact.get("source") == "profile":
            exact["names"] |= tokens
            return
        # Another bot's profile may be this peer under a different spelling, but only its
        # Telegram handle can show that. A profile's handle is that bot's own claim, so one
        # that equals this *alias* proves nothing, and this bot is never another profile.
        profiles = [] if own else [e for e in bots.values()
                                   if e.get("source") == "profile" and e["names"] & handles]
        if len(profiles) == 1:
            profiles[0]["names"] |= tokens
            return
        if alias_key:
            entry = bots.get(alias_key)
            if entry is not None and entry.get("source") == "config":
                entry["names"] |= tokens
                return
        _add_new(bots, display, *names)

    identity = getattr(config, "identity", None)
    if identity is not None:
        add_config(getattr(identity, "alias", ""), getattr(identity, "name", ""),
                   getattr(identity, "username", ""), own=True)
    peers = getattr(config, "peers", None)
    if isinstance(peers, dict):
        for alias, target in peers.items():
            add_config(alias, target)
    return bots


def _legacy_alias(config: Any, name: Any) -> str:
    """The configured alias for a name when the config exposes only a lookup function."""
    for attr in ("bot_alias_for", "peer_alias_for"):
        fn = getattr(config, attr, None)
        if not callable(fn):
            continue
        raw = str(name or "").strip().lstrip("@")
        for candidate in dict.fromkeys((raw, raw.lower())):
            try:
                found = fn(candidate)
            except Exception:                      # noqa: BLE001 - try the next lookup
                continue
            if found:
                return str(found).strip().lstrip("@")
    return ""


def resolve_bot(name: Any, *, store: Any = None, config: Any = None) -> BotResolution:
    """Resolve an alias or handle to the bot's canonical alias, or say why it cannot."""
    label = str(name or "").strip().lstrip("@")
    token = _bare(label)
    if not token:
        return BotResolution(reason="an empty bot name cannot be resolved")
    bots = _known_bots(store, config)
    exact = bots.get(token)
    if exact is not None:
        # An alias is its owner's; another bot's published handle cannot take or blur it.
        return BotResolution(alias=str(exact["alias"]))
    matches: List[str] = []
    for entry in bots.values():
        if token in entry["names"]:
            alias = str(entry["alias"])
            if _bare(alias) not in {_bare(m) for m in matches}:
                matches.append(alias)
    if len(matches) == 1:
        return BotResolution(alias=matches[0])
    if len(matches) > 1:
        ordered = tuple(sorted(matches, key=_bare))
        return BotResolution(
            reason=(f"ambiguous bot @{label}: it fits more than one bot "
                    f"({', '.join(ordered)}); use its alias"),
            candidates=ordered)
    legacy = _legacy_alias(config, label)
    if legacy:
        canonical = next((str(entry["alias"]) for entry in bots.values()
                          if _bare(entry["alias"]) == _bare(legacy)), legacy)
        return BotResolution(alias=canonical)
    return BotResolution(
        reason=(f"unknown bot @{label}: no published profile or configured peer has "
                f"that alias or handle"))


def alias_map(store: Any = None, config: Any = None) -> Dict[str, str]:
    """Every known name of every bot mapped to its canonical alias (lower-case, @ stripped).

    For offline consumers (the merge gate) that must recognise a commit author written as
    ``Claude`` or a handle when the bot's alias is ``Claudebot``. Includes the bot's own
    ``git_name`` and the local part of its ``git_email``, so the identity it commits under
    resolves to its alias even when it differs from the alias (#1083).
    """
    out: Dict[str, str] = {}
    bots = _known_bots(store, config)
    for entry in bots.values():
        alias = _bare(entry.get("alias"))
        if not alias:
            continue
        out[alias] = alias
        for name in entry.get("names") or ():
            if name:
                out[name] = alias
    identity = getattr(config, "identity", None)
    if identity is not None:
        own = _bare(getattr(identity, "alias", ""))
        if own:
            git_name = _bare(_handle_name(getattr(identity, "git_name", "")))
            if git_name:
                out[git_name] = own
            email = str(getattr(identity, "git_email", "") or "").strip()
            if "@" in email:
                local = _bare(email.split("@", 1)[0])
                if local:
                    out[local] = own
            own_names = {own, _bare(_handle_name(getattr(identity, "name", ""))),
                         _bare(getattr(identity, "username", ""))}
            own_names.discard("")
            for alias, target in (getattr(config, "peers", None) or {}).items():
                if _bare(_handle_name(target)) in own_names:
                    key = _bare(alias)
                    if key:
                        out[key] = own
    return out


def canonical_alias(name: Any, *, store: Any = None, config: Any = None) -> str:
    """The canonical alias for *name*, or the stripped name when it is not known."""
    raw = str(name or "").strip().lstrip("@")
    if not raw:
        return ""
    found = resolve_bot(raw, store=store, config=config)
    return found.alias if found.ok else raw


def _project_members(project: Any) -> Dict[str, str]:
    """A project's member aliases keyed by their cleaned lower-case name."""
    members = getattr(project, "members", None)
    out: Dict[str, str] = {}
    if isinstance(members, dict):
        for alias in members:
            display = str(alias or "").strip().lstrip("@")
            key = clean_bot_name(display).lower()
            if key:
                out[key] = display
    return out


def resolve_member(name: Any, *, project: Any = None, store: Any = None,
                   config: Any = None) -> BotResolution:
    """Turn a written bot name into a member of *project* (#1096).

    Case, a leading ``@`` and punctuation around the name do not matter. A member's
    canonical alias is returned; a name that fits no member of the project is refused with
    the reason and the valid member names. A project with no explicit roster keeps the
    legacy reading (every known bot works, and a cleaned name stands as written).
    """
    cleaned = clean_bot_name(name)
    if not cleaned:
        return BotResolution(reason="an empty bot name cannot be resolved")
    members = _project_members(project)
    if members:
        direct = members.get(cleaned.lower())
        if direct is not None:
            return BotResolution(alias=direct)
        found = resolve_bot(cleaned, store=store, config=config)
        if found.ok:
            alias = members.get(_bare(found.alias))
            if alias is not None:
                return BotResolution(alias=alias)
            project_key = str(getattr(project, "key", "") or "").strip()
            where = f" of project {project_key}" if project_key else ""
            valid = ", ".join(sorted(members.values(), key=str.lower))
            return BotResolution(reason=(
                f"@{cleaned} is not a member{where}; valid names: {valid}"))
        valid = ", ".join(sorted(members.values(), key=str.lower))
        reason = found.reason or f"unknown bot @{cleaned}"
        return BotResolution(reason=f"{reason}; valid names: {valid}")
    found = resolve_bot(cleaned, store=store, config=config)
    if found.ok:
        return BotResolution(alias=found.alias)
    if project is not None:
        return BotResolution(alias=cleaned)
    return BotResolution(reason=found.reason or f"unknown bot @{cleaned}")


def same_bot(one: Any, other: Any, *, store: Any = None, config: Any = None) -> bool:
    """Whether two bot names are the same bot: aliases and handles resolve together.

    A name that fits more than one bot never matches either of them.  Two unresolved names
    match only when they are the same text (legacy records keep their literal equality).
    """
    left, right = _bare(one), _bare(other)
    if not left or not right:
        return False
    one_res = resolve_bot(one, store=store, config=config)
    other_res = resolve_bot(other, store=store, config=config)
    if one_res.ambiguous or other_res.ambiguous:
        return False
    if one_res.ok and other_res.ok:
        return _bare(one_res.alias) == _bare(other_res.alias)
    if one_res.ok or other_res.ok:
        return False
    return left == right
