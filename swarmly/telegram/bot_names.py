"""One name per bot: resolve an alias or a Telegram handle, and compare two names (#1082).

A bot is known by its alias (``DeepSeek``) and by its Telegram handle (``DeepSeek_dd_bot``).
People and models write either one. The shared store keeps the alias, and every comparison of
two names goes through ``same_bot``: comparing the text made a bot take its own assignment
for another bot's and refuse its own work.
"""

from __future__ import annotations

from typing import Any, Dict, Tuple

from swarmly.state import keys as K


def norm(name: Any) -> str:
    return K.norm(str(name or "").strip().lstrip("@"))


def _profile_names(channel: Any, bare: str) -> Dict[str, str]:
    """The agents that publish *bare* as their alias or handle: ``{normalized: alias}``."""
    store = getattr(getattr(channel, "state_link", None), "store", None)
    if store is None or not bare:
        return {}
    found: Dict[str, str] = {}
    try:
        for key in list(store.keys("agent/")):
            if not str(key).endswith("/profile"):
                continue
            profile = store.read(key)
            if not isinstance(profile, dict):
                continue
            alias = str(profile.get("alias") or "").strip()
            if not alias or not K.valid(key) or K.owner(key) != K.norm(alias):
                continue                           # a body cannot claim another bot's alias
            if bare in (norm(alias), norm(profile.get("handle"))):
                found[K.norm(alias)] = alias
    except Exception:                              # noqa: BLE001 - no profiles: the config decides
        return {}
    return found


def resolve(channel: Any, name: Any) -> Tuple[str, str]:
    """``(alias, "")`` for a name that is one known bot, else ``("", why not)``.

    The alias a bot publishes in its profile wins over this bot's own name for a peer, so
    every bot resolves a name to the same alias.
    """
    raw = str(name or "").strip().lstrip("@")
    bare = norm(raw)
    if not bare:
        return "", "no bot is named"
    published = _profile_names(channel, bare)
    if len(published) > 1:
        return "", (f"{raw} fits more than one bot "
                    f"({', '.join(sorted(published.values()))}); use the bot's alias")
    if published:
        return next(iter(published.values())), ""
    config = getattr(channel, "config", None)
    identity = getattr(config, "identity", None)
    mine = str(getattr(identity, "alias", "") or "").strip()
    if mine and bare in {norm(mine), norm(getattr(identity, "name", "")),
                         norm(getattr(identity, "username", ""))}:
        return mine, ""
    for alias, target in (getattr(config, "peers", None) or {}).items():
        if bare not in (norm(alias), norm(target)):
            continue
        for other in (alias, target):              # the peer's own alias, when it has one
            published = _profile_names(channel, norm(other))
            if len(published) == 1:
                return next(iter(published.values())), ""
        return str(alias), ""
    return "", f"{raw} is not a bot this swarm knows"


def alias_of(channel: Any, name: Any) -> str:
    """The bot's alias, or *name* itself (without ``@``) when it is not one known bot."""
    return resolve(channel, name)[0] or str(name or "").strip().lstrip("@")


def same_bot(channel: Any, one: Any, other: Any) -> bool:
    """Whether two names, each an alias or a handle, are the same bot."""
    first, second = norm(one), norm(other)
    if not first or not second:
        return False
    return first == second or norm(alias_of(channel, one)) == norm(alias_of(channel, other))
