"""The topic registry: what each bot publishes, and what ``/topics`` reads back.

The registry *is* the record now (the phases of #260 landed): ``/topics``, the dashboard and the
routing read it, and the shadow mode that only proved the data is gone (#472). Each beat of the
state store (``state_link.py``) calls :meth:`RegistryShadow.sync`:

* **The lease holder** writes ``topic/<id>`` for every forum topic its transport knows: the
  title, the coordinator's binding (runtime, model, effort, where they come from), and the
  topic's links -- the explicit ones; the guesses an earlier build learned from text are
  dropped here (``added_by: legacy``).
* **Every bot** writes its own ``topic/<id>/agent/<alias>`` (the CLI session its adapter keeps
  for that topic, the turns since that session began, how often it was replaced) and its
  ``agent/<alias>/profile`` from ``config.yaml``.

A key is written only when its content changed, and ``last_activity`` only moves in steps of
``ACTIVITY_STEP_SECONDS``, so a quiet swarm writes nothing at all. ``/topics@bot`` shows the
registry as this bot sees it.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Type

from swarmly.state import keys as K
from swarmly.telegram import snapshot as snapshot_mod
from swarmly.telegram import topic_filter
from swarmly.state.records import (AgentInTopic, Binding, Link, Profile, Record, RecordError,
                                   Topic, now_iso, same_modulo_new_defaults)

if TYPE_CHECKING:  # pragma: no cover
    from swarmly.state.store import StateStore
    from swarmly.telegram.topic_filter import Filters
    from swarmly.telegram.channel import AgentChannel

logger = logging.getLogger("swarmly.telegram.registry")

#: ``last_activity`` is a coarse field: a topic busy all afternoon is one write an hour.
ACTIVITY_STEP_SECONDS = 3600.0
#: Topics quiet for longer than this are not written (they are history, not the registry).
ACTIVE_DAYS = 14
EFFORTS = ("low", "medium", "high", "xhigh", "max")


def session_of(adapter: Any, context_id: Optional[str]) -> Optional[str]:
    """The CLI session ``adapter`` keeps for a topic, whichever runtime it is."""
    found = session_and_kind(adapter, context_id)
    return found[0] if found else None


def session_and_kind(adapter: Any, context_id: Optional[str]) -> Optional[tuple]:
    """(session id, derived) -- derived ids (claude_thread) exist for every topic, whether the
    bot ever ran a turn there or not."""
    sid = _session(adapter, context_id)
    if sid is None:
        return None
    return sid, bool(getattr(adapter, "KEEPS_TOPIC_SESSION", False)
                     and hasattr(adapter, "derived_session_id")
                     and not callable(getattr(adapter, "thread_for", None))
                     and not callable(getattr(adapter, "conversation_for", None)))


def _session(adapter: Any, context_id: Optional[str]) -> Optional[str]:
    if not context_id or adapter is None:
        return None
    current = getattr(adapter, "topic_session", None)
    if callable(current) and getattr(adapter, "KEEPS_TOPIC_SESSION", False):
        try:
            return str(current(context_id))           # claude_thread: with its generation
        except Exception:                              # noqa: BLE001
            pass
    for name in ("thread_for", "conversation_for"):
        method = getattr(adapter, name, None)
        if callable(method):
            try:
                found = method(context_id)
            except Exception:                          # noqa: BLE001
                found = None
            if found:
                return str(found)
    reader = getattr(adapter, "session_for", None)
    if callable(reader) and getattr(adapter, "TYPE", "") in ("reasonix", "dsh"):
        found = reader(context_id)
        return str(found) if found else None
    if getattr(adapter, "KEEPS_TOPIC_SESSION", False) and hasattr(adapter, "derived_session_id"):
        return adapter.derived_session_id(adapter.alias, adapter.settings.cwd, context_id)
    return None


class RegistryShadow:
    def __init__(self, channel: "AgentChannel", *, clock: Any = time.time) -> None:
        self.channel = channel
        self.clock = clock
        #: context id -> turns run since the last write that recorded them. The total lives
        #: in the store (so a restart keeps it); this is only what is not written yet.
        self.turns: Dict[str, int] = {}
        #: context id / topic -> input tokens of the last turn (#983).
        self.last_tokens: Dict[str, int] = {}

    # -- small readers ---------------------------------------------------------------------
    @property
    def alias(self) -> str:
        return K.norm(self.channel.config.identity.alias)

    def _home(self) -> int:
        return int(self.channel.config.identity.home_channel_id or 0)

    def _repo(self, thread_id: Optional[int] = None) -> Optional[str]:
        """The repo a bare ``#N`` means: the project the topic is bound to, else the one repo
        every configured project shares, else None (#518). With two projects and an unbound
        topic, the first project's repo was a guess, and the dashboard linked another repo's
        PR #10 to this repo's unrelated issue #10."""
        if thread_id is not None:
            router = getattr(self.channel, "router", None)
            project = router.project_for(self._home(), thread_id) if router is not None \
                else None
            repo = getattr(project, "repo", None)
            if repo:
                return str(repo)
        repos: Dict[str, str] = {}
        eff = getattr(self.channel, "effective_projects", None)
        projects = eff() if callable(eff) else (getattr(self.channel.config, "projects", None) or {})
        for project in projects.values():
            if not getattr(project, "enabled", True):
                continue
            repo = getattr(project, "repo", None)
            if repo:
                repos.setdefault(str(repo).lower(), str(repo))
        return next(iter(repos.values())) if len(repos) == 1 else None

    def _topics(self) -> List[tuple]:
        """(thread id, name, context id, last seen) of the forum topics this bot knows."""
        topics = self.channel.topics
        out = []
        horizon = self.clock() - ACTIVE_DAYS * 86400
        for chat, thread, name in topics.entries():
            if chat != self._home() or thread is None:
                continue
            seen = topics.last_seen(chat, thread)
            if seen is None or seen < horizon:
                continue                                # never active, or quiet too long
            out.append((thread, name, topics.context(chat, thread), seen))
        return out

    def _choice(self, table: str, context: Optional[str]) -> Optional[str]:
        return (getattr(self.channel, table, {}) or {}).get(context or "general")

    def binding(self, context: Optional[str], role: str) -> Binding:
        adapter = self.channel.config.adapter
        model = self._choice("_models", context)
        effort = self._choice("_efforts", context)
        source = "topic" if (model or effort) else "profile"
        effort = effort or getattr(adapter, "effort", None) or "default"
        return Binding(role=role, runtime=str(adapter.type),
                       model=str(model or getattr(adapter, "model", None) or "default"),
                       effort=effort if effort in EFFORTS else "default",
                       linked_by="transport", linked_at=now_iso(self.clock),
                       model_source=source)

    # -- the beat --------------------------------------------------------------------------
    async def sync(self, store: "StateStore") -> List[str]:
        """Write what changed, in one batch (§1b); returns the keys written."""
        await store.refresh()
        changes: Dict[str, Dict[str, Any]] = {}
        self._changed(store, K.agent(self.alias, "profile"), self.profile().to_dict(), changes,
                      Profile)
        counted: Dict[str, tuple] = {}
        for thread, _name, context, _seen in self._topics():
            key = K.topic_agent(thread, self.alias)
            self._changed(store, key, self._agent_in_topic(store, thread, context), changes,
                          AgentInTopic)
            pending = self.turns.get(context or str(thread), 0)
            if pending:
                counted[key] = (context or str(thread), pending)
        if store.holds_lease():
            for thread, name, context, seen in self._topics():
                self._changed(store, K.topic(thread),
                              self._topic(store, thread, name, context, seen), changes, Topic)
        if not changes:
            return []
        written = []
        for result in await store.write_many(list(changes.items())):
            if result.applied:
                written.append(result.key)
                if result.key in counted:              # those turns are in the store now
                    name, pending = counted[result.key]
                    self.turns[name] = max(0, self.turns.get(name, 0) - pending)
            else:
                logger.info("registry: %s not written: %s", result.key, result.reason)
        return written

    @staticmethod
    def _changed(store: "StateStore", key: str, value: Optional[Dict[str, Any]],
                 changes: Dict[str, Dict[str, Any]], record_cls: Type[Record]) -> None:
        if value is None:
            return
        current = store.read(key)
        if current == value:
            return
        if current is not None and same_modulo_new_defaults(record_cls, current, value):
            return
        changes[key] = value

    def profile(self) -> Profile:
        from swarmly.telegram import effort_policy
        config = self.channel.config
        adapter = config.adapter
        effort = getattr(adapter, "effort", None) or "default"
        limit = getattr(adapter, "session_turn_limit", None)
        levels = effort_policy.supported_efforts(
            str(adapter.type), has_command=bool(getattr(adapter, "command", "")))
        return Profile(alias=config.identity.alias,
                       handle="@" + str(config.identity.name or "").lstrip("@"),
                       runtime=str(adapter.type),
                       default_model=str(getattr(adapter, "model", None) or "default"),
                       default_effort=effort if effort in EFFORTS else "default",
                       efforts=levels,
                       capabilities=[], role_preference=getattr(config.identity, "role", None),
                       max_turns=int(limit) if isinstance(limit, int) and limit > 0 else None)

    def _agent_in_topic(self, store: "StateStore", thread: int,
                        context: Optional[str]) -> Optional[Dict[str, Any]]:
        """The agent's record for a topic, compared with what the store holds -- so a restart
        keeps the turn count and still sees a session that changed while it was down."""
        found = session_and_kind(getattr(self.channel, "adapter", None), context)
        session, derived = found if found else (None, False)
        pending = self.turns.get(context or str(thread), 0)
        current = store.read(K.topic_agent(thread, self.alias))
        try:
            record = AgentInTopic.from_dict(current) if current else AgentInTopic()
        except RecordError:
            record = AgentInTopic()
        if current is None and pending == 0 and (session is None or derived):
            # Nothing to say yet: no turn here, and (for a derived id) no session either --
            # claude_thread has an id for every topic, used or not (review).
            return None
        key = context or str(thread)
        if record.session_id is not None and session is not None \
                and session != record.session_id:
            record.rotations += 1                       # a new session replaced the old one
            record.started_at = now_iso(self.clock)
            record.turns = 0                            # this beat's turns ran on the new one
            record.input_tokens = self.last_tokens.get(key)
        elif record.session_id is None and session is not None:
            record.started_at = record.started_at or now_iso(self.clock)
        record.session_id = session if session is not None else record.session_id
        record.turns += pending
        if key in self.last_tokens:
            record.input_tokens = self.last_tokens[key]
        return record.to_dict()

    def _topic(self, store: "StateStore", thread: int, name: Optional[str],
               context: Optional[str], seen: Optional[float]) -> Optional[Dict[str, Any]]:
        current = store.read(K.topic(thread))
        try:
            topic = Topic.from_dict(current) if current else None
        except RecordError:
            topic = None
        stamp = now_iso(lambda: (seen or self.clock()) // ACTIVITY_STEP_SECONDS
                        * ACTIVITY_STEP_SECONDS)
        if topic is None:
            topic = Topic(topic_id=thread, chat_id=self._home(), title=str(name or thread),
                          status="open", opened_by="legacy", opened_at=stamp)
        topic.title = str(name or topic.title)
        topic.last_activity = stamp
        holder = self.channel.config.identity.alias
        coordinator = holder
        resolver = getattr(self.channel, "_topic_roster_coordinator", None)
        routing = getattr(self.channel, "routing_coordinator", None)
        if callable(resolver):
            try:
                owning = getattr(self.channel, "_project_owning_topic", None)
                if callable(owning):
                    project = owning(self._home(), thread)
                else:
                    project = self.channel.router.project_for(
                        self._home(), thread, include_disabled=True)
                found = resolver(project, self._home(), thread) if project is not None else ""
                if found:
                    coordinator = str(found)
            except Exception:                      # noqa: BLE001 - keep the holder fallback
                coordinator = holder
        # While the topic coordinator is down, the registry names the recorded stand-in
        # (#981) if there is one; otherwise the roster coordinator.
        if callable(routing):
            try:
                active = str(routing(self._home(), thread) or "").strip()
                if active:
                    coordinator = active
            except Exception:                      # noqa: BLE001
                pass
        binding = self.binding(context, "coordinator")
        old = topic.agents.get(coordinator)
        if old is not None:
            binding.linked_at = old.linked_at           # linking is an event, not a beat
        topic.agents = {alias: b for alias, b in topic.agents.items()
                        if b.role != "coordinator" or alias == coordinator}
        topic.agents[coordinator] = binding
        self._drop_guessed_links(topic)
        return topic.to_dict()

    def _drop_guessed_links(self, topic: Topic) -> None:
        """``added_by: legacy`` links are the guesses an earlier build learned from message
        text; they are dropped here (#472, design §6 phase 9c). A topic's links are the
        explicit ones -- ``LINK:``/``ASSIGN:`` lines, ``/link`` and a GitHub event on an
        item already linked -- and a number seen in text is not a link. Keeping the drop is
        what took the live phantom links (`#42`, a topic id, a truncated title) off `/topics`.
        """
        topic.links = [link for link in topic.links if link.added_by != "legacy"]

    def turn_done(self, context: Optional[str], thread: Optional[int],
                  tokens: Optional[int] = None) -> None:
        """A turn ended in a topic: count it and keep its input tokens (#983)."""
        if thread is None:
            return
        key = context or str(thread)
        self.turns[key] = self.turns.get(key, 0) + 1
        if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0:
            self.last_tokens[key] = int(tokens)

    # -- /topics ---------------------------------------------------------------------------
    @staticmethod
    def _link_text(link: Dict[str, Any]) -> str:
        """``L2 #256 review [DeepSeek developer]`` for a work item, the title otherwise."""
        name = f"{link.get('id', '?')} {link.get('title') or link.get('ref', '?')}"
        if link.get("role") != "work":
            if link.get("added_by") == "legacy":
                return str(link.get("title") or name)
            who = ", ".join(
                f"{a.get('agent')} {a.get('as')}"
                for a in link.get("reviewers") or [])
            return f"{name} [{who}]" if who else name
        who = ", ".join(
            f"{a.get('agent')} {a.get('as')}"
            + (f" effort {a.get('effort')}" if a.get("effort") else
               (" effort ignored" if "ignored" in str(a.get("effort_note") or "").lower()
                else ""))
            for a in link.get("assignees") or [])
        phase = topic_filter.display_phase(link)
        return f"{name} {phase}" + (f" [{who}]" if who else "")
    def describe(self, store: Optional["StateStore"], *, show_all: bool = False,
                 filters: Optional["Filters"] = None) -> str:
        """``/topics``: the **open** topics, plus how many closed ones are left out (#435).

        ``show_all`` (``/topics all``) lists the closed records too, marked as such. A closed
        record is a topic that is gone (``/cleanup`` deleted it) or one closed by hand; the
        registry keeps it, so a listing that ignored ``status`` grew a page per cleanup.

        *filters* are the dashboard's own (#438) -- type, state and stage, read by
        :mod:`swarmly.telegram.topic_filter` -- so a typed filter and a pressed one answer
        the same. With none, the default view holds: open topics that still have something
        to do, with the items already ``done`` left out.
        """
        if store is None or not store.ready:
            return "Topic registry: the state store is not running (state.backend)."
        chosen = filters if filters is not None else (
            topic_filter.Filters(show_closed=True) if show_all else topic_filter.DEFAULT)
        if show_all and filters is not None:
            chosen = topic_filter.Filters(types=filters.types, states=filters.states,
                                          stages=filters.stages, show_closed=True,
                                          search=filters.search, unknown=filters.unknown)
        records, closed = [], 0
        for key in store.keys("topic/"):
            place = K.topic_of(key)
            if place is None or place[1] is not None:
                continue
            data = store.read(key) or {}
            status = str(data.get("status") or "open").strip().lower()
            archived = bool(data.get("archived")) or status == "archived"
            if status != "open" or archived:
                closed += 1
            records.append((place[0], status, archived, data))
        from swarmly.telegram import builds as builds_mod
        building = self._building_by_topic(store)
        lines, hidden = [], 0
        working = self._working_by_topic()
        for thread, status, archived, data in records:
            is_open = status == "open" and not archived
            links = list(data.get("links") or ())
            if not (chosen.topic_ok(status, links, archived=archived) and chosen.search_ok(data)):
                # Counted only when the state rule would have listed it: a closed/archived
                # record the admin did not ask for is the "+N closed" line, not a filter's doing.
                in_state = (not archived or chosen.show_closed) and (
                    (archived and chosen.show_closed and not chosen.states)
                    or status in chosen.topic_states
                )
                if in_state:
                    hidden += 1
                continue
            place = (thread, None)
            bindings = {K.norm(a): b for a, b in (data.get("agents") or {}).items()}
            sessions = {k.rsplit("/", 1)[1] for k in store.keys(f"topic/{place[0]}/agent/")}
            agents = self._agent_rows(sorted(set(bindings) | sessions), bindings, store,
                                      place[0])
            links = ", ".join(self._link_text(link) for link in data.get("links") or [])
            busy = working.get(f"tg-{place[0]}") or []
            b_text = ", ".join(building.get(place[0]) or [])
            lines.append(f"• {data.get('title')} ({place[0]})"
                         + ("" if is_open else (" archived" if archived else " closed"))
                         + (f" — {links}" if links else "")
                         + (f" — building: {b_text}" if b_text else "")
                         + (f" — working: {', '.join(busy)}" if busy else "")
                         + ("".join(f"\n    {a}" for a in agents)))
        suffix = ""
        if closed:
            # "state=closed lists them" only where they are not already listed: an admin who
            # asked for the closed ones is not told to ask again (#438 review).
            listed = "closed" in chosen.topic_states
            suffix = (f"\n+{closed} closed (listed above)" if listed
                      else f"\n+{closed} closed (state=closed lists them)")
        if chosen.unknown:
            suffix += "\nunknown filter: " + " ".join(chosen.unknown)
        said = []
        if chosen.asked:
            said.append(f"{len(lines)} topic(s) for {chosen.describe()}")
        if hidden:
            said.append(f"{hidden} hidden by the filters")
        if said:
            suffix += "\n" + " · ".join(said)
        if not lines:
            if chosen.asked:
                return f"Topic registry: no topic matches {chosen.describe()}." + suffix
            # Every record closed by /cleanup: the registry still holds them, so "empty so
            # far" would be a lie -- the count line says what is left out (#435 review).
            if closed:
                return "Topic registry: no open topics." + suffix
            return "Topic registry: empty so far (the lease holder fills it on its beat)."
        return f"Topic registry:\n" + "\n".join(lines) + suffix

    def _building_by_topic(self, store: Any) -> Dict[int, List[str]]:
        """Topic id -> the build records shown for it, even with no LINK line (#1067)."""
        from swarmly.telegram import builds as builds_mod
        out: Dict[int, List[str]] = {}
        if store is None or not getattr(store, "ready", False):
            return out
        for key in store.keys(K.BUILD_PREFIX):
            if K.build_of(key) is None:
                continue
            rec = store.read(key)
            if not isinstance(rec, dict) or rec.get("topic") is None:
                continue
            try:
                out.setdefault(int(rec["topic"]), []).append(
                    builds_mod.describe_record(rec))
            except (TypeError, ValueError):
                continue
        return out

    def _working_by_topic(self) -> Dict[str, List[str]]:
        """Topic token -> the bots running a turn there now, from every bot's pulse (#488).

        A bot with two parallel turns is named under both topics; a stale record names none.
        Read defensively: a listing never fails for want of the pulses.
        """
        out: Dict[str, List[str]] = {}
        try:
            clock = getattr(self.channel, "presence_clock", None)
            now = float(clock()) if callable(clock) else time.time()
            for row in self.channel.control_snapshots(now):
                if row.is_stale(now) or row.state not in (snapshot_mod.BUSY,
                                                          snapshot_mod.STUCK):
                    continue
                topics = [topic for topic, _, _ in row.turns] or [row.topic]
                for topic in dict.fromkeys(topics):
                    out.setdefault(str(topic), []).append(str(row.alias))
        except Exception:                               # noqa: BLE001 - names, not facts
            logger.debug("topics: no pulses to name the working bots", exc_info=True)
            return {}
        return {topic: sorted(names, key=str.lower) for topic, names in out.items()}

    def _canonical(self, alias: str, aliases) -> str:
        """The alias this name belongs to: an agent's Telegram handle is one agent (#435).

        An ``ASSIGN:`` line written with a ``@handle`` recorded ``<handle>`` beside the alias,
        and a bot username is not always prefixed by its alias (``Claudebot`` / ``claude_obot``,
        ``Antigravity`` / ``agy_dd_bot``), so the handle is resolved rather than prefix-matched:
        the profile the agent published, then this bot's own ``peers`` map.
        """
        bare = K.norm(alias)
        resolver = getattr(getattr(self.channel, "state_link", None), "agent_for_handle", None)
        if callable(resolver):
            try:
                found = resolver(bare)
            except Exception:                           # noqa: BLE001 - a listing never fails
                found = None
            if found:
                return str(found)
        config = getattr(self.channel, "config", None)
        for name, handle in (getattr(config, "peers", None) or {}).items():
            if K.norm(handle) == bare:
                return str(name)
        for other in aliases:
            if other != alias and bare.endswith("_bot") and bare.startswith(K.norm(other)):
                return other                            # a handle beside its own alias
        return alias

    def _agent_rows(self, aliases, bindings: Dict[str, Any], store: Any,
                    thread: int) -> List[str]:
        """The rows under one topic: no silence, and no agent printed twice (#423, #435).

        An agent with no binding and no turn in the topic is noise (``not linked … t=0``). An
        agent written under both its alias and its handle gets **one** row: the names are
        grouped, and the binding and the busiest session of the group are what the row shows
        -- dropping one name could drop the one carrying ``s=``/``t=``.
        """
        groups: Dict[str, List[str]] = {}
        for alias in aliases:
            groups.setdefault(K.norm(self._canonical(alias, aliases)), []).append(alias)
        rows = []
        for names in groups.values():
            binding: Dict[str, Any] = {}
            session: Dict[str, Any] = {}
            turns = 0
            for alias in names:
                if not binding:
                    binding = bindings.get(alias) or {}
                found = store.read(K.topic_agent(thread, alias)) or {}
                if int(found.get("turns") or 0) > turns:
                    session, turns = found, int(found.get("turns") or 0)
            if not binding and not turns:
                continue                                # linked to nothing, never spoke
            name = self._canonical(names[0], aliases)
            sid = str(session.get("session_id") or "-")[:10]
            what = (f"{binding.get('role')} {binding.get('model')}/{binding.get('effort')}"
                    if binding else "not linked")
            rows.append(f"{name} {what} s={sid} t={turns}")
        return rows
