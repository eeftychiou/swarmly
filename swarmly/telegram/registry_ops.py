"""Changing a topic's links, work items and agents (topic registry, phase 5).

The lease holder applies the coordinator's ``LINK:`` / ``ASSIGN:`` / ``PHASE:`` lines and the
admin's ``/link``, ``/unlink`` and ``/phase`` to the topic record (``topic/<id>``), which it
alone writes. Every change also goes into the topic's ``history``. Nothing routes by these
links yet: phase 5 records them, a later flag lets GitHub notices follow them.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any, List, Optional

from swarmly.state import keys as K
from swarmly.state.links import AssignLine, LinkLine, PhaseLine, parse_ref
from swarmly.state.records import (PHASES, Assignment, Binding, Change, Link, RecordError,
                                   Topic, now_iso)

if TYPE_CHECKING:  # pragma: no cover
    from swarmly.state.store import StateStore

logger = logging.getLogger("swarmly.telegram.registry")

_GH_REPO = re.compile(r"^https://github\.com/([^/\s]+/[^/\s]+)/(?:issues|pull)/\d+")

#: A new work item starts here unless a PHASE line says otherwise.
DEFAULT_PHASE = "development"


class RegistryOps:
    def __init__(self, store: "StateStore", *, home: int, repo: Optional[str],
                 clock: Any) -> None:
        self.store = store
        self.home = int(home)
        self.repo = repo
        self.clock = clock

    # -- reading ---------------------------------------------------------------------------
    def topic(self, thread: int, title: str = "") -> Topic:
        data = self.store.read(K.topic(thread))
        try:
            if data:
                return Topic.from_dict(data)
        except RecordError:
            logger.warning("registry: topic/%s unreadable; starting it again", thread)
        stamp = now_iso(self.clock)
        return Topic(topic_id=int(thread), chat_id=self.home, title=title or str(thread),
                     status="open", opened_by="transport", opened_at=stamp,
                     last_activity=stamp)

    def find(self, topic: Topic, ref: str) -> Optional[Link]:
        """A link by its id (``L2``), its URL/path, or its title (``#256``)."""
        token = str(ref or "").strip()
        if token.upper().startswith("L") and token[1:].isdigit():
            return topic.link(token.upper())
        parsed = parse_ref(token, repo=self.repo_for(topic))
        for link in topic.links:
            if parsed is not None and (link.ref == parsed.ref or
                                       (parsed.title and link.title == parsed.title
                                        and link.provider == parsed.provider)):
                return link
            if parsed is None and link.title and link.title == token:
                return link                             # a title only when it is no ref
        return None

    def repo_for(self, topic: Topic) -> Optional[str]:
        """The repo a bare ``#N`` means in ``topic``: the one this swarm resolved for it (its
        project, or the only repo configured), else the one repo the topic's own GitHub links
        are all in, else None -- a bare number is then not guessed into some repo (#518)."""
        if self.repo:
            return self.repo
        repos = {}
        for link in topic.links:
            found = _GH_REPO.match(str(link.ref or "")) if link.provider == "github" else None
            if found:
                repos.setdefault(found.group(1).lower(), found.group(1))
        return next(iter(repos.values())) if len(repos) == 1 else None

    # -- changes ---------------------------------------------------------------------------
    def apply(self, topic: Topic, lines: List[object], by: str, *,
              allow_duplicate: bool = False) -> List[str]:
        """Apply LINK/ASSIGN/PHASE lines to ``topic`` (in memory); returns what was done."""
        done: List[str] = []
        for line in lines:
            try:
                if isinstance(line, LinkLine):
                    done.append(self._link(topic, line, by,
                                           allow_duplicate=allow_duplicate))
                elif isinstance(line, AssignLine):
                    done.append(self._assign(topic, line, by))
                elif isinstance(line, PhaseLine):
                    done.append(self._phase(topic, line.ref, line.phase, by))
            except (RecordError, ValueError) as exc:
                done.append(f"refused: {exc}")
        return done

    def _open_in_other_topic(self, own_tid: int, ref: str) -> Optional[int]:
        """Return another open topic id already tracking *ref* as open work/tracking (#894)."""
        target = ref.strip().lower()
        for key in self.store.keys("topic/"):
            parsed_key = K.topic_of(key)
            if parsed_key is None or parsed_key[1] is not None:
                continue
            other_tid = int(parsed_key[0])
            if other_tid == int(own_tid):
                continue
            record = self.store.read(key)
            if not isinstance(record, dict) or record.get("archived"):
                continue
            if record.get("status") in ("closed", "abandoned"):
                continue
            for item in record.get("links") or ():
                if not isinstance(item, dict):
                    continue
                if item.get("role") not in ("work", "tracking"):
                    continue
                if item.get("status") == "closed":
                    continue
                if str(item.get("ref") or "").strip().lower() == target:
                    return other_tid
        return None

    def _stamp(self) -> str:
        return now_iso(self.clock)

    def _link(self, topic: Topic, line: LinkLine, by: str, *,
              allow_duplicate: bool = False) -> str:
        parsed = parse_ref(line.ref, repo=self.repo_for(topic))
        if parsed is None:
            if line.ref.lstrip().startswith("#"):
                raise ValueError(f"{line.ref} names no repository here: write "
                                 f"owner/name{line.ref.strip()} or the full URL")
            raise ValueError(f"{line.ref} is not a reference this swarm knows")
        existing = self.find(topic, line.ref)
        stamp = self._stamp()
        if existing is not None:
            if existing.role != line.role:
                topic.history.append(Change(at=stamp, field="status", old=existing.role,
                                            to=line.role, by=by, link=existing.id))
                existing.role = line.role
                if line.role == "work":
                    existing.status = existing.status or "open"
                    existing.phase = existing.phase or DEFAULT_PHASE
                    existing.phase_at = existing.phase_at or stamp
                else:
                    existing.status = existing.phase = existing.phase_at = None
                    existing.assignees = []
                existing.updated_by, existing.updated_at = by, stamp
            if line.title:
                existing.title = line.title
            if existing.added_by == "legacy":
                existing.added_by = by                   # an explicit link now
            return f"{existing.id} {existing.title or existing.ref} ({existing.role})"
        if not allow_duplicate and line.role in ("work", "tracking"):
            other_tid = self._open_in_other_topic(topic.topic_id, parsed.ref)
            if other_tid is not None:
                import re as _re
                match = _re.search(r"/(\d+)$", parsed.ref)
                label = f"#{match.group(1)}" if match else parsed.ref
                raise ValueError(f"{label} is tracked in topic {other_tid}")
        link = Link(id=topic.next_link_id(), provider=parsed.provider, kind=parsed.kind,
                    ref=parsed.ref, role=line.role, title=line.title or parsed.title,
                    added_by=by, added_at=stamp, updated_by=by, updated_at=stamp)
        if line.role == "work":
            link.status, link.phase, link.phase_at = "open", DEFAULT_PHASE, stamp
        link.validate()
        topic.links.append(link)
        return f"{link.id} {link.title or link.ref} ({link.role})"

    def _work(self, topic: Topic, ref: str) -> Link:
        link = self.find(topic, ref)
        if link is None:
            raise ValueError(f"{ref} is not linked to this topic (LINK: it first)")
        if link.role != "work":
            raise ValueError(f"{link.id} is a {link.role} link, not a work item")
        return link

    def _assign(self, topic: Topic, line: AssignLine, by: str) -> str:
        if line.role == "coordinator":
            raise ValueError("the coordinator role follows the lease; it is not assigned")
        link = self._work(topic, line.ref)
        agent = line.agent.lstrip("@")
        stamp = self._stamp()
        before = [a.agent for a in link.assignees]
        if not any(K.norm(a.agent) == K.norm(agent) and a.role == line.role
                   for a in link.assignees):
            link.assignees.append(Assignment(agent=agent, role=line.role, assigned_by=by,
                                             assigned_at=stamp))
            topic.history.append(Change(at=stamp, field="assignees", old=before,
                                        to=[a.agent for a in link.assignees], by=by,
                                        link=link.id))
        self.link_agent(topic, agent, by, role=line.role)
        link.updated_by, link.updated_at = by, stamp
        return f"{agent} on {link.id} as {line.role}"

    def _phase(self, topic: Topic, ref: str, phase: str, by: str) -> str:
        if phase not in PHASES:
            raise ValueError(f"unknown phase {phase!r}; expected one of: "
                             f"{', '.join(PHASES)}")
        link = self._work(topic, ref)
        if link.phase == phase:
            return f"{link.id} already {phase}"
        stamp = self._stamp()
        topic.history.append(Change(at=stamp, field="phase", old=link.phase, to=phase, by=by,
                                    link=link.id))
        link.phase, link.phase_at = phase, stamp
        if phase == "done" and link.status == "open":
            topic.history.append(Change(at=stamp, field="status", old="open", to="closed",
                                        by=by, link=link.id))
            link.status = "closed"
        link.updated_by, link.updated_at = by, stamp
        return f"{link.id} {phase}"

    def link_agent(self, topic: Topic, alias: str, by: str, *, role: str = "") -> str:
        """Link an agent to the topic, with a binding from its published profile."""
        key = next((a for a in topic.agents if K.norm(a) == K.norm(alias)), None)
        profile = self.store.read(K.agent(alias, "profile")) or {}
        if key is not None:
            binding = topic.agents[key]
            if role and binding.role != role and binding.role != "coordinator":
                topic.history.append(Change(at=self._stamp(), field="role", old=binding.role,
                                            to=role, by=by, agent=key))
                binding.role = role
            return f"{key} already linked"
        effort = profile.get("default_effort") or "default"
        name = str(profile.get("alias") or alias)
        topic.history.append(Change(at=self._stamp(), field="role", old=None,
                                    to=role or "linked", by=by, agent=name))
        topic.agents[name] = Binding(
            role=role or str(profile.get("role_preference") or "developer"),
            runtime=str(profile.get("runtime") or "unknown"),
            model=str(profile.get("default_model") or "default"),
            effort=effort, linked_by=by, linked_at=self._stamp())
        return f"{alias} linked"

    def unlink_agent(self, topic: Topic, alias: str, by: str) -> str:
        key = next((a for a in topic.agents if K.norm(a) == K.norm(alias)), None)
        if key is None:
            return f"{alias} was not linked"
        if topic.agents[key].role == "coordinator":
            raise ValueError("the coordinator follows the lease; it is not unlinked")
        topic.history.append(Change(at=self._stamp(), field="role",
                                    old=topic.agents[key].role, to="unlinked", by=by, agent=key))
        del topic.agents[key]
        for link in topic.links:
            link.assignees = [a for a in link.assignees if K.norm(a.agent) != K.norm(alias)]
        return f"{alias} unlinked"

    async def save(self, thread: int, topic: Topic) -> bool:
        # A full round trip validates every nested record, not just the topic's own fields:
        # a bad link written here would make the record unreadable for everyone after.
        data = Topic.from_dict(topic.to_dict()).to_dict()
        result = await self.store.write(K.topic(thread), data)
        if not result.applied:
            logger.info("registry: topic/%s not written: %s", thread, result.reason)
        return bool(result.applied)
