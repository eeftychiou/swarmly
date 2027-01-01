"""Held hand-offs for refused LINK/ASSIGN lines (#1057).

A coordinator's reply decides its registry lines before its hand-offs reach peers. When a
LINE/ASSIGN is refused, the hand-off for that item is held in the shared store, stripped from
the posted reply (so no peer turn and no owed row starts), and the coordinator is told which
hand-off was held and why. Once the item is approved and assigned to that peer, the transport
posts the held hand-off once and removes the hold. A refusal for a peer that is already
building also ends that peer's build record and tells it to stop.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

from swarmly.state import keys as K
from swarmly.telegram import builds
from swarmly.telegram.handoff_split import handoff_blocks_indexed

logger = logging.getLogger("swarmly.telegram.handoff_holds")

_ASSIGN_AGENT = re.compile(r"^[ \t]*ASSIGN:[ \t]*@?([\w.-]+)", re.M)


def _norm(value: Any) -> str:
    return K.norm(str(value or "").strip().lstrip("@"))


def _wall(channel: Any) -> float:
    fn = getattr(channel, "_wall", None)
    if callable(fn):
        try:
            return float(fn())
        except Exception:                          # noqa: BLE001
            pass
    return time.time()


def peer_alias(channel: Any, handle: str) -> str:
    """The canonical alias for a hand-off handle, else the handle itself."""
    from swarmly.telegram.bot_names import canonical_alias
    raw = str(handle or "").strip().lstrip("@")
    if not raw:
        return ""
    store = getattr(getattr(channel, "state_link", None), "store", None)
    return canonical_alias(raw, store=store,
                           config=getattr(channel, "config", None))


def _admin_handles(channel: Any) -> Set[str]:
    """The admin's handles and ids, and any peer alias that is the owner (a person, #1120)."""
    config = getattr(channel, "config", None)
    identity = getattr(config, "identity", None)
    out: Set[str] = set()
    for raw in (getattr(identity, "maintainer_username", None),
                getattr(identity, "admin_user_id", None)):
        name = _norm(raw)
        if name:
            out.add(name)
    peers = getattr(config, "peers", {}) or {}
    try:
        owners = list(getattr(config, "owner_peers", lambda: [])() or [])
    except Exception:                              # noqa: BLE001 - unknown is not the admin
        owners = []
    for alias in owners:
        out.add(_norm(alias))
        target = peers.get(alias) if isinstance(peers, dict) else None
        if target:
            out.add(_norm(target))
    return {name for name in out if name}


def _handle_for(channel: Any, alias: str) -> str:
    target = (getattr(channel.config, "peers", {}) or {}).get(alias)
    if not target:
        for name, value in (getattr(channel.config, "peers", {}) or {}).items():
            if _norm(name) == _norm(alias):
                target = value
                break
    if target:
        return str(target).strip().lstrip("@")
    return str(alias or "").strip().lstrip("@")


async def _notice(channel: Any, chat_id: Any, thread_id: Any, text: str) -> None:
    send = getattr(channel, "send", None)
    if not callable(send):
        return
    try:
        await send(text, chat_id=int(chat_id) if chat_id else None,
                   thread_id=int(thread_id) if thread_id is not None else None,
                   silent=True, notice=True, allow_when_frozen=True, address_peers=False)
    except Exception:                              # noqa: BLE001 - a notice never fails a reply
        logger.warning("held hand-offs: could not post notice", exc_info=True)


def _topic_data(store: Any, thread_id: Optional[int]) -> Dict[str, Any]:
    if store is None or thread_id is None:
        return {}
    try:
        data = store.read(K.topic(int(thread_id)))
    except Exception:                              # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def _topic_ids(channel: Any) -> List[int]:
    entries = getattr(getattr(channel, "topics", None), "entries", None)
    if not callable(entries):
        return []
    try:
        return [int(tid) for _chat, tid, _name in entries()]
    except Exception:                              # noqa: BLE001
        return []


def refused_entries(channel: Any, decision: Dict[str, Any], thread_id: Optional[int]
                    ) -> List[Dict[str, Any]]:
    """The items/handles whose registry lines were refused in one reply."""
    from swarmly.state.links import AssignLine, PhaseLine
    store = getattr(getattr(channel, "state_link", None), "store", None)
    raw_topic = _topic_data(store, thread_id)
    links = [dict(row) for row in (raw_topic.get("links") or ())
             if isinstance(row, dict)]
    default_repo = str(decision.get("default_repo") or "").strip().lower()
    if not default_repo:
        for link in links:
            item = builds._link_item(link)
            if item:
                default_repo = item[0]
                break
    if not default_repo:
        try:
            default_repo = str(channel._message_default_repo(None) or "").strip().lower()
        except Exception:                          # noqa: BLE001
            default_repo = ""
    out: List[Dict[str, Any]] = []
    lines = list(decision.get("lines") or [])
    done = list(decision.get("done") or [])
    pending = bool(decision.get("pending_request"))
    pairs: List[Tuple[Any, str]] = []
    if pending:
        pairs = [(line, "") for line in lines]
    else:
        for line, said in zip(lines, done[:len(lines)] if done else []):
            if isinstance(said, str) and said.startswith("refused:"):
                pairs.append((line, said))
    for line, said in pairs:
        reason = ("awaiting the lease holder's decision" if pending
                  else said[len("refused:"):].strip())
        ref = str(getattr(line, "ref", "") or "")
        item = builds._resolve_ref(ref, links, default_repo) if ref else None
        agent = ""
        if isinstance(line, AssignLine):
            agent = _norm(builds._alias_for(channel, line.agent))
        out.append({
            "ref": ref, "repo": item[0] if item else default_repo,
            "number": item[1] if item else None, "reason": reason,
            "agent": agent,
            "kind": ("assign" if isinstance(line, AssignLine)
                     else "phase" if isinstance(line, PhaseLine) else "link"),
        })
    for text, reason in decision.get("refused_syntax") or []:
        refs = builds.github_refs(str(text), default_repo, _topic_ids(channel))
        agent = ""
        found = _ASSIGN_AGENT.match(str(text))
        if found:
            agent = _norm(builds._alias_for(channel, found.group(1)))
        if not refs:
            out.append({"ref": str(text), "repo": default_repo, "number": None,
                        "reason": str(reason), "agent": agent, "kind": "syntax"})
        for repo, number in refs:
            out.append({"ref": f"#{number}", "repo": repo, "number": number,
                        "reason": str(reason), "agent": agent, "kind": "syntax"})
    return out


def _entry_matches(entry: Dict[str, Any], refs: List[Tuple[str, int]]) -> bool:
    number = entry.get("number")
    if number is None:
        return False
    repo = str(entry.get("repo") or "").lower()
    for ref_repo, ref_num in refs:
        if int(ref_num) != int(number):
            continue
        if repo and ref_repo and repo != str(ref_repo).lower():
            continue
        return True
    return False


def _label(entry: Dict[str, Any]) -> str:
    repo = str(entry.get("repo") or "")
    number = entry.get("number")
    if number is not None:
        return f"{repo}#{number}" if repo else f"#{number}"
    return str(entry.get("ref") or "the item")


def _peer_matches(channel: Any, store: Any, peer: str, handle: str,
                  entry: Dict[str, Any]) -> bool:
    agent = str(entry.get("agent") or "")
    if not agent:
        return False
    from swarmly.telegram.bot_names import same_bot
    config = getattr(channel, "config", None)
    return any(same_bot(agent, name, store=store, config=config)
               for name in (peer, handle) if str(name or "").strip())


def tombstone_trusted(channel: Any, store: Any, alias: str, hold_id: str) -> bool:
    """Whether a ``held-closed`` tombstone was written by the lease holder/a coordinator (#1062).

    The key is also HOLDER-owned in ``keys.py``, so a foreign write is refused by the fold; this
    second check makes readers ignore a tombstone whose recorded writer is not trusted (for
    example one carried in an older snapshot or written under an earlier ownership rule).
    """
    key = K.held_closed(alias, hold_id)
    try:
        value = store.read(key)
    except Exception:                              # noqa: BLE001
        return False
    if value is None:
        return False
    entry = None
    log = getattr(store, "log", None)
    getter = getattr(log, "get", None)
    if callable(getter):
        try:
            entry = getter(key)
        except Exception:                          # noqa: BLE001
            entry = None
    writer = _norm(getattr(entry, "writer", "") or "")
    if not writer:
        return False
    if isinstance(value, dict) and value.get("by")             and _norm(value.get("by")) != writer:
        return False
    try:
        holder = _norm(store.holder() or "")
    except Exception:                              # noqa: BLE001
        holder = ""
    if holder and writer == holder:
        return True
    me = _norm(getattr(getattr(channel, "config", None), "identity", None).alias
               if getattr(getattr(channel, "config", None), "identity", None) else "")
    if writer == me:
        try:
            if callable(getattr(channel, "is_coordinator", None)) \
                    and channel.is_coordinator():
                return True
        except Exception:                          # noqa: BLE001
            pass
        role = str(getattr(getattr(getattr(channel, "config", None), "identity", None),
                           "role", "") or "").strip().lower()
        if role == "coordinator":
            return True
    config = getattr(channel, "config", None)
    membership = getattr(getattr(channel, "membership", None), "state", None)
    named = _norm(getattr(membership, "coordinator", "") or "")
    if named and writer == named:
        return True
    for alias, value in (getattr(config, "peer_roles", {}) or {}).items():
        if str(value or "").strip().lower() != "coordinator":
            continue
        target = (getattr(config, "peers", {}) or {}).get(alias, "")
        if writer in {_norm(alias), _norm(target)}:
            return True
    return False


def _drop_lines(text: str, indices: Set[int]) -> str:
    if not indices:
        return text
    lines = str(text or "").splitlines()
    kept = [line for i, line in enumerate(lines) if i not in indices]
    return "\n".join(kept).strip()


async def after_reply(channel: Any, event: Any, text: str,
                      decision: Dict[str, Any]) -> str:
    """Hold hand-offs for refused items, report one line per cause, filter the reply.

    #1057: a refused line holds its hand-off until the item is approved and assigned;
    #1120: all refusals and holds with one cause in this turn become one notice line.
    Reporting runs in ``finally`` so a failure while holding hand-offs never drops the
    refusal notice the reply path deferred to here (#1120 review S3)."""
    refusals = list(decision.get("refusals") or [])
    state_link = getattr(channel, "state_link", None)
    reporter = getattr(state_link, "report_refusals", None)
    held_info: List[Dict[str, Any]] = []
    reported = False

    async def report(held_items: List[Dict[str, Any]]) -> bool:
        nonlocal reported
        if reported or (not refusals and not held_items):
            return False
        if not callable(reporter):
            return False
        try:
            await reporter(int(event.chat_id), event.thread_id, refusals,
                           wake=bool(refusals), held=held_items)
            reported = True
            decision["_refusals_reported"] = True
            return True
        except Exception:                          # noqa: BLE001 - never fail the reply
            logger.warning("held hand-offs: could not report the refusals", exc_info=True)
            return False

    try:
        entries = refused_entries(channel, decision, event.thread_id)
        if not entries and not refusals:
            return text
        store = getattr(state_link, "store", None)
        if not entries or store is None or not getattr(store, "ready", False):
            await report([])
            return text
        try:
            await store.refresh()
        except Exception:                          # noqa: BLE001 - local view still works
            logger.debug("held hand-offs: refresh failed", exc_info=True)
        default_repo = str(decision.get("default_repo") or "")
        if not default_repo:
            for entry in entries:
                if entry.get("repo"):
                    default_repo = str(entry["repo"])
                    break
        topic_ids = _topic_ids(channel)
        held: List[Dict[str, Any]] = []
        drop: Set[int] = set()
        from swarmly.telegram.topic_open import issue_refs
        people = _admin_handles(channel)
        for handle, block, indices in handoff_blocks_indexed(text):
            if _norm(handle) in people:
                continue                           # addressed to the admin: never held (#1120)
            refs = builds.github_refs(block, default_repo, topic_ids)
            if not refs:
                refs = [(default_repo, int(ref.lstrip("#")))
                        for ref in issue_refs(block, topic_ids)
                        if ref.lstrip("#").isdigit()]
            peer = peer_alias(channel, handle)
            match = next((entry for entry in entries if _entry_matches(entry, refs)), None)
            if match is None:
                match = next((entry for entry in entries
                              if not refs and _peer_matches(channel, store, peer, handle,
                                                            entry)), None)
            if match is None:
                continue
            held.append({"handle": handle, "peer": peer, "block": block,
                         "indices": indices, "entry": match})
            drop.update(indices)
        if not held:
            await _stop_refused_turns(channel, store, event, entries, set())
            await report([])
            return text
        chat, thread = int(event.chat_id), event.thread_id
        for item in held:
            entry = item["entry"]
            hold_id = uuid.uuid4().hex[:12]
            record = {
                "id": hold_id, "chat": chat, "topic": thread,
                "peer": item["peer"], "handle": item["handle"],
                "text": item["block"], "repo": str(entry.get("repo") or "").lower(),
                "number": entry.get("number"), "ref": str(entry.get("ref") or ""),
                "reason": str(entry.get("reason") or ""),
                "by": str(channel.config.identity.alias or ""),
                "at": _wall(channel), "message_id": getattr(event, "message_id", None),
            }
            try:
                result = await store.write(
                    K.held_handoff(channel.config.identity.alias, hold_id), record)
                if not getattr(result, "applied", False):
                    logger.warning("held hand-offs: could not store hold %s", hold_id)
            except Exception:                      # noqa: BLE001 - never fail the reply
                logger.warning("held hand-offs: could not store hold %s", hold_id,
                               exc_info=True)
            held_info.append({
                "handle": item["handle"], "peer": item["peer"],
                "label": _label(entry), "ref": str(entry.get("ref") or ""),
                "reason": str(entry.get("reason") or "refused line"),
            })
        if not await report(held_info):
            from swarmly.telegram import refusal_notice
            try:
                fallback = refusal_notice.format_notice(
                    refusals, refusal_notice.held_summary(held_info))
            except Exception:                      # noqa: BLE001 - last-resort notice
                fallback = ""
                logger.warning("held hand-offs: could not format the fallback notice",
                               exc_info=True)
            if fallback:
                await _notice(channel, chat, thread, fallback)
            # One notice went out (or was attempted): never retry it in finally (#1120 S3).
            reported = True
            decision["_refusals_reported"] = True
        await _stop_refused_turns(channel, store, event, entries,
                                  {_norm(item["peer"]) for item in held}
                                  | {_norm(item["handle"]) for item in held})
        return _drop_lines(text, drop)
    finally:
        if not reported and refusals:
            await report(held_info)

async def _stop_refused_turns(channel: Any, store: Any, event: Any,
                              entries: List[Dict[str, Any]], peers: Set[str]) -> None:
    """A refusal for a peer already building the item ends its record and tells it to stop."""
    targets = set(peers)
    for entry in entries:
        if entry.get("agent"):
            targets.add(str(entry["agent"]))
    if not targets:
        return
    from swarmly.telegram.bot_names import same_bot
    config = getattr(channel, "config", None)
    seen: Set[Tuple[str, int]] = set()
    for entry in entries:
        repo = str(entry.get("repo") or "").lower()
        number = entry.get("number")
        if not repo or number is None:
            continue
        key = K.build(repo, int(number))
        if (repo, int(number)) in seen:
            continue
        rec = store.read(key)
        if not isinstance(rec, dict):
            continue
        owner = rec.get("agent")
        if not any(same_bot(owner, target, store=store, config=config)
                   for target in targets):
            continue
        label = _label(entry)
        reason = str(entry.get("reason") or "line refused")
        ended = await builds.end_record(channel, store, repo, int(number),
                                        reason="refused: " + reason)
        if not ended:
            continue
        seen.add((repo, int(number)))
        handle = _handle_for(channel, str(rec.get("agent") or ""))
        chat = rec.get("chat") or event.chat_id
        thread = rec.get("topic") if rec.get("topic") is not None else event.thread_id
        await _notice(channel, chat, thread,
                      f"Order for {label}: stop building — @{handle} ({reason}).")
        lead = builds._lead(channel)
        await _notice(channel, event.chat_id, event.thread_id,
                      f"⚠️ {lead}Stopped {handle} on {label}: {reason}.")


def _assigned_to(channel: Any, store: Any, record: Dict[str, Any]) -> bool:
    from swarmly.state import approvals as approvals_mod
    repo = str(record.get("repo") or "").strip().lower()
    number = record.get("number")
    if not repo or number is None:
        return False
    try:
        approved = bool(approvals_mod.is_approved(store, repo, int(number)))
    except Exception:                              # noqa: BLE001 - unknown is not ready
        approved = False
    try:
        denied = bool(approvals_mod.is_denied(store, repo, int(number)))
    except Exception:                              # noqa: BLE001 - unknown fails closed
        denied = True
    from swarmly.telegram.bot_names import same_bot
    config = getattr(channel, "config", None)
    names = [name for name in (record.get("peer"), record.get("handle"))
             if str(name or "").strip()]
    for key in store.keys("topic/"):
        place = K.topic_of(key)
        if place is None or place[1] is not None:
            continue
        data = store.read(key) or {}
        if str(data.get("status") or "open") == "closed" or data.get("archived"):
            continue
        record_topic = record.get("topic")
        if record_topic is not None and int(place[0]) != int(record_topic):
            continue
        record_chat = record.get("chat")
        if record_chat is not None and data.get("chat_id") is not None \
                and int(data.get("chat_id")) != int(record_chat):
            continue
        for link in data.get("links") or ():
            role = str(link.get("role") or "") if isinstance(link, dict) else ""
            if role not in ("work", "tracking", "reference") \
                    or str(link.get("status") or "open") != "open":
                continue
            if builds._link_item(link) != (repo, int(number)):
                continue
            if role == "work":
                if not approved:
                    continue
                rows = link.get("assignees") or ()
            else:
                if role == "reference":
                    if denied:
                        continue
                elif not approved:
                    continue
                rows = link.get("reviewers") or ()
            for row in rows:
                if not isinstance(row, dict):
                    continue
                agent = row.get("agent")
                if any(same_bot(agent, name, store=store, config=config)
                       for name in names):
                    return True
    return False


def _may_deliver(channel: Any, store: Any, record: Dict[str, Any]) -> bool:
    """Only the bot that authored the hold (its key owner) may post and delete it."""
    from swarmly.telegram.bot_names import same_bot
    return same_bot(channel.config.identity.alias, record.get("by"), store=store,
                    config=getattr(channel, "config", None))


async def deliver_ready(channel: Any, store: Any) -> int:
    """Deliver each held hand-off whose item is now approved and assigned to its peer."""
    if store is None or not getattr(store, "ready", False):
        return 0
    if not all(callable(getattr(store, name, None)) for name in ("keys", "read", "write")):
        return 0
    delivered = 0
    me = _norm(channel.config.identity.alias)
    try:
        await store.refresh()
    except Exception:                              # noqa: BLE001 - local view still works
        logger.debug("held hand-offs: refresh failed", exc_info=True)
    for key in list(store.keys(K.HELD_HANDOFF_PREFIX)):
        parsed = K.held_handoff_of(key)
        if parsed is None or _norm(parsed[0]) != me:
            continue
        if tombstone_trusted(channel, store, parsed[0], parsed[1]):
            continue                               # routed elsewhere: closed (#1062)
        # Capture the version before reading: the delete is a compare-and-set, so two
        # eligible deliverers (or a restart) cannot both post the same hold.
        version_fn = getattr(store, "version", None)
        base = version_fn(key) if callable(version_fn) else None
        record = store.read(key)
        if not isinstance(record, dict):
            continue
        if not _may_deliver(channel, store, record):
            continue
        if not _assigned_to(channel, store, record):
            continue
        try:
            result = await store.write(key, None, base=base, confirm=True)
        except TypeError:                          # a store double without confirm/base
            try:
                result = await store.write(key, None)
            except Exception:                      # noqa: BLE001 - next beat retries
                logger.warning("held hand-offs: could not claim %s", key, exc_info=True)
                continue
        except Exception:                          # noqa: BLE001 - next beat retries
            logger.warning("held hand-offs: could not claim %s", key, exc_info=True)
            continue
        if not getattr(result, "applied", False):
            continue
        chat = record.get("chat") or channel.config.identity.home_channel_id
        thread = record.get("topic")
        text = str(record.get("text") or "")
        if not text:
            continue
        try:
            await channel.send(text, chat_id=chat, thread_id=thread, token=True)
        except Exception:                          # noqa: BLE001 - already removed: no repeat
            logger.warning("held hand-offs: could not deliver %s", key, exc_info=True)
            continue
        log = getattr(channel, "_log_topic", None)
        if callable(log):
            try:
                log(chat, thread, channel.config.identity.alias, text,
                    getattr(channel, "last_first_message_id", None))
            except Exception:                      # noqa: BLE001
                pass
        mirror = getattr(channel, "_mirror_handoffs", None)
        if callable(mirror):
            try:
                mirror(text, chat, thread,
                       getattr(channel, "last_first_message_id", None))
            except Exception:                      # noqa: BLE001 - the post is the delivery
                logger.debug("held hand-offs: mirror failed", exc_info=True)
        delivered += 1
        logger.info("held hand-offs: delivered %s to %s", record.get("ref") or record.get("number"),
                    record.get("peer"))
    return delivered
