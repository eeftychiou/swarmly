"""Changing a topic's links, work items and agents (topic registry, phase 5).

The lease holder applies the coordinator's ``LINK:`` / ``ASSIGN:`` / ``PHASE:`` lines and the
admin's ``/link``, ``/unlink`` and ``/phase`` to the topic record (``topic/<id>``), which it
alone writes. Every change also goes into the topic's ``history``. Nothing routes by these
links yet: phase 5 records them, a later flag lets GitHub notices follow them.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from swarmly.state import keys as K
from swarmly.state.approvals import is_approved, parse_github_item
from swarmly.state.links import (SUBJECT_CAP, AssignLine, LinkLine, PhaseLine,
                                 SubjectLine, UnassignLine, UnlinkLine, clean_subject,
                                 parse_ref)
from swarmly.state.records import (PHASES, Assignment, Binding, Change, Link, RecordError,
                                   Topic, clean_reason, now_iso)

if TYPE_CHECKING:  # pragma: no cover
    from swarmly.state.store import StateStore

logger = logging.getLogger("swarmly.telegram.registry")

_GH_REPO = re.compile(r"^https://github\.com/([^/\s]+/[^/\s]+)/(?:issues|pull)/\d+")

#: A new work item starts here unless a PHASE line says otherwise.
DEFAULT_PHASE = "development"


class RegistryOps:
    def __init__(self, store: "StateStore", *, home: int, repo: Optional[str],
                 clock: Any,
                 duplicate_owner: Optional[Callable[[str], Optional[int]]] = None,
                 is_home_topic: Optional[Callable[[int], bool]] = None,
                 thread_id: Optional[int] = None,
                 effort_resolver: Optional[Callable[[int, str, str], Tuple[str, str]]] = None,
                 config: Any = None,
                 project_resolver: Optional[Callable[[], Optional[Any]]] = None,
                 approval_reasons: Optional[Dict[Tuple[str, int], str]] = None,
                 ) -> None:
        self.store = store
        self.home = int(home)
        self.repo = repo
        self.clock = clock
        self.duplicate_owner = duplicate_owner
        self._is_home_topic = is_home_topic
        self.thread_id = thread_id
        self.effort_resolver = effort_resolver
        self.config = config
        self.project_resolver = project_resolver
        self.approval_reasons = dict(approval_reasons or {})

    def is_home(self, thread_id: int) -> bool:
        """Whether *thread_id* is its project's home topic (#983): no work happens there."""
        if self._is_home_topic is None:
            return False
        try:
            return bool(self._is_home_topic(int(thread_id)))
        except Exception:                              # noqa: BLE001 - unknown is not home
            return False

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
              enforce_approval: bool = True) -> List[str]:
        """Apply LINK/ASSIGN/PHASE lines to ``topic`` (in memory); returns what was done."""
        done: List[str] = []
        for line in lines:
            try:
                target = int(getattr(line, "target", 0) or 0)
                if target and target != int(topic.topic_id):
                    raise ValueError(
                        f"this line names topic {target}, not topic {topic.topic_id}; "
                        "only the home coordinator changes another topic")
                if isinstance(line, LinkLine):
                    done.append(self._link(topic, line, by,
                                           enforce_approval=enforce_approval))
                elif isinstance(line, AssignLine):
                    done.append(self._assign(topic, line, by))
                elif isinstance(line, UnassignLine):
                    done.append(self._unassign(topic, line, by))
                elif isinstance(line, PhaseLine):
                    done.append(self._phase(topic, line.ref, line.phase, by,
                                            getattr(line, "reason", "")))
                elif isinstance(line, UnlinkLine):
                    done.append(self._unlink(topic, line, by))
                elif isinstance(line, SubjectLine):
                    done.append(self._subject(topic, line, by))
            except (RecordError, ValueError) as exc:
                done.append(f"refused: {exc}")
        return done

    def _stamp(self) -> str:
        return now_iso(self.clock)

    def _subject(self, topic: Topic, line: SubjectLine, by: str) -> str:
        """Set the topic's main subject, kept as untrusted unless the admin wrote it."""
        if self.is_home(topic.topic_id):
            raise ValueError("the home topic has no subject")
        text = clean_subject(line.text)
        if not text:
            raise ValueError("SUBJECT needs one short sentence")
        if len(text) > SUBJECT_CAP:
            raise ValueError(f"subject is longer than {SUBJECT_CAP} characters")
        by_text = str(by or "").strip().lower()
        source = "admin" if by_text == "admin" or by_text.startswith("admin:") \
            else "coordinator"
        old = topic.subject
        if old == text and topic.subject_source == source:
            return "subject unchanged"
        topic.history.append(Change(at=self._stamp(), field="subject", old=old or None,
                                    to=text, by=by))
        topic.subject, topic.subject_source = text, source
        return f"subject: {text[:80]}"

    def _require_approval(self, repo: str, number: int, *, label: str = "") -> None:
        """Refuse an unapproved GitHub item (#967): LINK work/tracking, ASSIGN, PHASE."""
        if is_approved(self.store, repo, number):
            return
        repo_s = str(repo).strip().lower()
        num = int(number)
        name = f"{repo_s}#{num}"
        if label and label not in (name, f"#{num}", f"{repo}#{num}"):
            name += f" ({label})"
        why = self.approval_reasons.get((repo_s, num))
        if why:
            raise ValueError(f"{name} is not approved: {why}")
        raise ValueError(
            f"{name} is not approved by the admin; only the admin's approval card or a "
            f"Telegram message naming it approves an item")

    def _require_parsed_approval(self, parsed: Any) -> None:
        if parsed.provider != "github":
            return
        item = parse_github_item(parsed.ref)
        if item is None:
            return
        self._require_approval(item[0], item[1], label=parsed.title or "")

    def _require_link_approval(self, link: Link) -> None:
        if link.provider != "github":
            return
        item = parse_github_item(link.ref)
        if item is None:
            return
        self._require_approval(item[0], item[1], label=link.title or "")

    def _link(self, topic: Topic, line: LinkLine, by: str, *,
              enforce_approval: bool = True) -> str:
        if line.role == "work" and self.is_home(topic.topic_id):
            raise ValueError(
                "work cannot be linked in the home topic; name the work topic with "
                "`in <topic id>`")
        parsed = parse_ref(line.ref, repo=self.repo_for(topic))
        if parsed is None:
            if line.ref.lstrip().startswith("#"):
                raise ValueError(f"{line.ref} names no repository here: write "
                                 f"owner/name{line.ref.strip()} or the full URL")
            raise ValueError(f"{line.ref} is not a reference this swarm knows")
        if enforce_approval and line.role in ("work", "tracking"):
            self._require_parsed_approval(parsed)
        existing = self.find(topic, line.ref)
        if (existing is None or existing.role != "work") and line.role == "work" \
                and self.duplicate_owner is not None:
            owner_topic = self.duplicate_owner(parsed.ref)
            if owner_topic is not None:
                raise ValueError(f"{parsed.title or parsed.ref} is tracked in topic {owner_topic}")
        stamp = self._stamp()
        if existing is not None:
            if existing.role != line.role:
                old_role = existing.role
                topic.history.append(Change(at=stamp, field="status", old=existing.role,
                                            to=line.role, by=by, link=existing.id))
                existing.role = line.role
                if line.role == "work":
                    existing.status = existing.status or "open"
                    existing.phase = existing.phase or DEFAULT_PHASE
                    existing.phase_at = existing.phase_at or stamp
                    # A work link carries role assignments in ``assignees`` (#1120);
                    # tracking/reference reviewers move there instead of being dropped.
                    existing.assignees.extend(existing.reviewers)
                    existing.reviewers = []
                else:
                    existing.status = existing.phase = existing.phase_at = None
                    # #1132: a non-work link keeps its reviewers across tracking<->reference
                    # switches; a reviewer on a work link moves from assignees to reviewers.
                    moved = [a for a in existing.assignees if a.role == "reviewer"]
                    kept = list(existing.reviewers)
                    if old_role == "work":
                        kept.extend(moved)
                    existing.reviewers = kept
                    existing.assignees = []
                existing.updated_by, existing.updated_at = by, stamp
            if line.title:
                existing.title = line.title
            if existing.added_by == "legacy":
                existing.added_by = by                   # an explicit link now
            return f"{existing.id} {existing.title or existing.ref} ({existing.role})"
        link = Link(id=topic.next_link_id(), provider=parsed.provider, kind=parsed.kind,
                    ref=parsed.ref, role=line.role, title=line.title or parsed.title,
                    added_by=by, added_at=stamp, updated_by=by, updated_at=stamp)
        if line.role == "work":
            link.status, link.phase, link.phase_at = "open", DEFAULT_PHASE, stamp
            if str(by or "").strip().lower() in ("admin",) \
                    or str(by or "").strip().lower().startswith("admin:"):
                link.placement = "admin"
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

    def _review_link(self, topic: Topic, ref: str) -> Link:
        """#1120: a reviewer may be assigned to a work, tracking or reference link."""
        link = self.find(topic, ref)
        if link is None:
            raise ValueError(f"{ref} is not linked to this topic (LINK: it first)")
        return link

    def _require_review_approval(self, link: Link) -> None:
        """#1120: work/tracking links need approval; reference links refuse a denial."""
        if link.provider != "github":
            return
        item = parse_github_item(link.ref)
        if item is None:
            return
        repo, number = item
        if link.role in ("work", "tracking"):
            self._require_approval(repo, number, label=link.title or "")
            return
        from swarmly.state import approvals as approvals_mod
        try:
            denied = approvals_mod.is_denied(self.store, repo, number)
        except Exception:                              # noqa: BLE001 - fail closed
            denied = True
        if not denied:
            return
        name = f"{str(repo).strip().lower()}#{int(number)}"
        if link.title and link.title not in (
                name, f"#{int(number)}", f"{repo}#{int(number)}"):
            name += f" ({link.title})"
        raise ValueError(
            f"{name} is not approved by the admin; only the admin's approval card or a "
            f"Telegram message naming it approves an item")

    def _same_agent(self, one: Any, other: Any) -> bool:
        """#1082: one shared comparison for aliases and handles."""
        from swarmly.telegram.bot_names import same_bot
        return same_bot(one, other, store=self.store, config=self.config)

    def _plan_effort(self, thread_id: Optional[int], link: Link,
                     agent: str) -> str:
        """#1070: the effort of an accepted plan item assigned to *agent*, or ""."""
        if thread_id is None:
            return ""
        item = parse_github_item(link.ref)
        if item is None:
            return ""
        want = (item[0].lower(), int(item[1]))
        try:
            keys = list(self.store.keys(K.PLAN_PREFIX))
        except Exception:                          # noqa: BLE001 - no plan, no effort
            return ""
        from swarmly.telegram.effort_policy import LEVELS
        for key in keys:
            rec = self.store.read(key)
            if not isinstance(rec, dict):
                continue
            try:
                if int(rec.get("topic_thread") or 0) != int(thread_id):
                    continue
            except (TypeError, ValueError):
                continue
            accepted = rec.get("accepted_items")
            if isinstance(accepted, list) and accepted:
                items = accepted
            elif str(rec.get("status") or "") == "accepted":
                items = rec.get("items") or ()
            else:
                continue
            for planned in items:
                if not isinstance(planned, dict):
                    continue
                try:
                    key_i = (str(planned.get("repo") or "").lower(),
                             int(planned.get("number") or 0))
                except (TypeError, ValueError):
                    continue
                if key_i != want:
                    continue
                if str(planned.get("role") or "developer").lower() != "developer":
                    continue
                if not self._same_agent(str(planned.get("agent") or ""), agent):
                    continue
                effort = str(planned.get("effort") or "default").strip().lower()
                if effort in LEVELS:
                    return effort
        return ""

    def _resolve_effort(self, agent: str, requested: str) -> Tuple[str, str]:
        """#1070: apply the project maximum/current effort and adapter rounding."""
        from swarmly.telegram import effort_policy
        thread_id = self.thread_id
        if self.effort_resolver is not None and thread_id is not None:
            try:
                return self.effort_resolver(int(thread_id), agent, requested)
            except Exception:                      # noqa: BLE001 - fail closed
                logger.warning("registry: effort policy lookup failed for %s", agent,
                               exc_info=True)
                return "", (f"effort {requested} ignored: the effort policy could not "
                            "be checked")
        profile = self.store.read(K.agent(agent, "profile")) or {}
        runtime = str(profile.get("runtime") or "").strip().lower()
        supported = profile.get("efforts") if isinstance(profile.get("efforts"), list) else None
        if supported is None:
            known = effort_policy.supported_efforts(runtime) if runtime and runtime != "unknown" \
                else list(effort_policy.LEVELS)
            supported = known
        current = str(profile.get("default_effort") or "").strip().lower()
        return effort_policy.resolve_effort(runtime or "unknown", requested,
                                            maximum="", current=current,
                                            supported=supported)

    def _project(self) -> Optional[Any]:
        if self.project_resolver is None:
            return None
        try:
            return self.project_resolver()
        except Exception:                          # noqa: BLE001 - unknown is no roster
            return None

    def _resolve_agent(self, raw: str, project: Optional[Any]) -> str:
        """#1096: clean a written bot name to a project member; old resolution when off."""
        from swarmly.telegram.bot_names import resolve_bot, resolve_member
        if project is not None:
            from swarmly.telegram.projects import project_clean_names
            if project_clean_names(project):
                found = resolve_member(raw, project=project, store=self.store,
                                       config=self.config)
                if not found.ok:
                    raise ValueError(found.reason)
                return found.alias
        resolved = resolve_bot(raw, store=self.store, config=self.config)
        if not resolved.ok:
            raise ValueError(resolved.reason)
        return resolved.alias

    def _assign(self, topic: Topic, line: AssignLine, by: str) -> str:
        if line.role == "coordinator":
            raise ValueError("the coordinator role follows the lease; it is not assigned")
        if self.is_home(topic.topic_id):
            raise ValueError(
                "assignments are refused in the home topic; name the work topic with "
                "`in <topic id>`")
        if str(line.role).lower() == "reviewer":
            link = self._review_link(topic, line.ref)
            self._require_review_approval(link)
        else:
            link = self._work(topic, line.ref)
            self._require_link_approval(link)
        agent = self._resolve_agent(line.agent, self._project())
        requested = str(getattr(line, "effort", "") or "").strip().lower()
        if requested and line.role != "developer":
            raise ValueError("effort applies only to a developer assignment")
        if line.role == "developer":
            taken = next((a for a in link.assignees
                          if a.role == "developer"
                          and not self._same_agent(a.agent, agent)), None)
            if taken is not None:
                raise ValueError(
                    f"{link.title or link.ref} already has a developer "
                    f"({taken.agent}); no second developer is assigned")
        stamp = self._stamp()
        rows = link.reviewers if link.role != "work" else link.assignees
        before = [a.agent for a in rows]
        existing = next((a for a in rows
                         if self._same_agent(a.agent, agent) and a.role == line.role),
                        None)
        wanted = requested
        if line.role == "developer" and not wanted:
            # Without an explicit effort, an accepted plan's effort for this item applies
            # when its assignment is recorded (or when the existing one had none yet).
            if existing is None or not str(getattr(existing, "effort", "") or "").strip():
                planned = self._plan_effort(self.thread_id, link, agent)
                if planned and planned != "default":
                    wanted = planned
        effort, note = "", ""
        if wanted:
            effort, note = self._resolve_effort(agent, wanted)
        if existing is not None and existing.agent != agent:
            existing.agent = agent                     # a record stored with the handle (#1082)
        if existing is None:
            rows.append(Assignment(
                agent=agent, role=line.role, assigned_by=by, assigned_at=stamp,
                effort=effort, effort_note=note))
            # The history field stays "assignees": an older reader knows that name (#1120).
            topic.history.append(Change(at=stamp, field="assignees", old=before,
                                        to=[a.agent for a in rows], by=by,
                                        link=link.id))
        elif wanted and (str(existing.effort or "") != effort
                         or str(existing.effort_note or "") != note):
            old_effort = existing.effort or None
            existing.effort, existing.effort_note = effort, note
            topic.history.append(Change(at=stamp, field="effort", old=old_effort,
                                        to=effort or None, by=by, agent=agent,
                                        link=link.id))
        self.link_agent(topic, agent, by, role=line.role)
        link.updated_by, link.updated_at = by, stamp
        done = f"{agent} on {link.id} as {line.role}"
        if note:
            done += f" — {note}"
        return done

    def _unassign(self, topic: Topic, line: UnassignLine, by: str) -> str:
        if self.is_home(topic.topic_id):
            raise ValueError(
                "assignments are refused in the home topic; name the work topic with "
                "`in <topic id>`")
        if line.role == "coordinator":
            raise ValueError("the coordinator role follows the lease; it is not assigned")
        link = self._review_link(topic, line.ref)
        if link.role == "work" and line.role != "reviewer":
            self._require_link_approval(link)
        else:
            self._require_review_approval(link)
        agent = self._resolve_agent(line.agent, self._project())
        rows = link.assignees if link.role == "work" else link.reviewers
        before = [a.agent for a in rows]
        kept = [a for a in rows
                if not (self._same_agent(a.agent, agent)
                        and (not line.role or a.role == line.role))]
        if len(kept) == len(rows):
            role_text = f" as {line.role}" if line.role else ""
            raise ValueError(f"{agent} is not assigned to {link.id}{role_text}")
        if link.role == "work":
            link.assignees = kept
        else:
            link.reviewers = kept
        stamp = self._stamp()
        topic.history.append(Change(at=stamp, field="assignees", old=before,
                                    to=[a.agent for a in kept], by=by, link=link.id))
        link.updated_by, link.updated_at = by, stamp
        role_text = f" as {line.role}" if line.role else ""
        return f"{agent} unassigned from {link.id}{role_text}"

    def _unlink(self, topic: Topic, line: UnlinkLine, by: str) -> str:
        link = self.find(topic, line.ref)
        if link is None:
            raise ValueError(f"{line.ref} is not linked to this topic")
        topic.links = [item for item in topic.links if item.id != link.id]
        topic.history.append(Change(at=self._stamp(), field="status", old=link.role,
                                    to="unlinked", by=by, link=link.id))
        return f"{link.id} {link.title or link.ref} unlinked"

    def _designer(self, reason: str) -> str:
        """The canonical designer alias from ``PHASE ... design — designer @<alias>``."""
        from swarmly.telegram.bot_names import resolve_bot
        raw = str(reason or "").strip()
        if not raw:
            return ""
        raw = re.sub(r"^designer\s+", "", raw, flags=re.I).strip()
        if not raw or any(ch.isspace() for ch in raw):
            raise ValueError("PHASE design needs `designer @<alias>`")
        known = resolve_bot(raw, store=self.store, config=self.config)
        if not known.ok:
            raise ValueError(known.reason or f"unknown designer {raw!r}")
        return K.norm(known.alias)

    def _phase(self, topic: Topic, ref: str, phase: str, by: str, reason: str = "") -> str:
        if phase not in PHASES:
            raise ValueError(f"unknown phase {phase!r}; expected one of: "
                             f"{', '.join(PHASES)}")
        link = self._work(topic, ref)
        self._require_link_approval(link)
        text = clean_reason(reason) if phase == "blocked" and str(reason or "").strip() else ""
        designer = self._designer(reason) if phase == "design" else ""
        if link.phase == phase:
            if phase == "blocked" and text and link.blocked_on != text:
                link.blocked_on = text
                link.updated_by, link.updated_at = by, self._stamp()
                return f"{link.id} {phase} — {text}"
            if phase == "design" and designer and link.designer != designer:
                link.designer = designer
                link.updated_by, link.updated_at = by, self._stamp()
                return f"{link.id} {phase} — {designer}"
            return f"{link.id} already {phase}"
        stamp = self._stamp()
        topic.history.append(Change(at=stamp, field="phase", old=link.phase, to=phase, by=by,
                                    link=link.id))
        link.phase, link.phase_at = phase, stamp
        if phase == "blocked":
            if text:
                link.blocked_on = text
        else:
            link.blocked_on = None
        if phase == "design":
            link.designer = designer
        else:
            link.designer = ""
        if phase == "done" and link.status == "open":
            topic.history.append(Change(at=stamp, field="status", old="open", to="closed",
                                        by=by, link=link.id))
            link.status = "closed"
        if phase == "done":
            # #1070: an assignment effort ends when its item is done.
            for assignment in link.assignees:
                assignment.effort = ""
                assignment.effort_note = ""
        link.updated_by, link.updated_at = by, stamp
        return f"{link.id} {phase}" + (f" — {link.blocked_on}" if phase == "blocked"
                                        and link.blocked_on else "")

    def _agent_key(self, topic: Topic, alias: str) -> Optional[str]:
        """The topic's own key for a bot: its alias, or the handle an old record holds."""
        exact = next((a for a in topic.agents if K.norm(a) == K.norm(alias)), None)
        if exact is not None:
            return exact
        return next((a for a in topic.agents if self._same_agent(a, alias)), None)

    def link_agent(self, topic: Topic, alias: str, by: str, *, role: str = "") -> str:
        """Link an agent to the topic, with a binding from its published profile."""
        from swarmly.telegram.bot_names import clean_bot_name, resolve_bot
        project = self._project()
        if project is not None:
            from swarmly.telegram.projects import project_clean_names
            if project_clean_names(project):
                alias = clean_bot_name(alias)
        known = resolve_bot(alias, store=self.store, config=self.config)
        if known.ambiguous:
            raise ValueError(known.reason)
        alias = known.alias if known.ok else str(alias or "").strip().lstrip("@")
        key = self._agent_key(topic, alias)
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
        from swarmly.telegram.bot_names import resolve_bot
        known = resolve_bot(alias, store=self.store, config=self.config)
        if known.ambiguous:
            raise ValueError(known.reason)
        alias = known.alias if known.ok else str(alias or "").strip().lstrip("@")
        key = self._agent_key(topic, alias)
        if key is None:
            return f"{alias} was not linked"
        if topic.agents[key].role == "coordinator":
            raise ValueError("the coordinator follows the lease; it is not unlinked")
        topic.history.append(Change(at=self._stamp(), field="role",
                                    old=topic.agents[key].role, to="unlinked", by=by, agent=key))
        for name in [a for a in topic.agents if self._same_agent(a, alias)]:
            del topic.agents[name]
        for link in topic.links:
            link.assignees = [a for a in link.assignees
                              if not self._same_agent(a.agent, alias)]
            link.reviewers = [a for a in link.reviewers
                              if not self._same_agent(a.agent, alias)]
        return f"{alias} unlinked"

    @staticmethod
    def _save_data(topic: Topic) -> Dict[str, Any]:
        # A full round trip validates every nested record, not just the topic's own fields:
        # a bad link written here would make the record unreadable for everyone after.
        return Topic.from_dict(topic.to_dict()).to_dict()

    async def _clear_waiting_for_topic(self, topic: Topic) -> None:
        # #980: an open work link satisfies an approved item's waiting-for-topic mark.
        from swarmly.state import approvals as approvals_mod
        for link in topic.links:
            if link.role != "work" or (link.status or "open") != "open":
                continue
            item = parse_github_item(link.ref)
            if item is not None:
                await approvals_mod.clear_waiting(self.store, item[0], item[1])

    async def save(self, thread: int, topic: Topic) -> bool:
        data = self._save_data(topic)
        result = await self.store.write(K.topic(thread), data)
        if not result.applied:
            logger.info("registry: topic/%s not written: %s", thread, result.reason)
            return False
        await self._clear_waiting_for_topic(topic)
        return True

    async def save_many(self, topics: List[Tuple[int, Topic]]) -> List[bool]:
        """Save several topic records together as one batched store write (#1038)."""
        if not topics:
            return []
        items = [(K.topic(int(thread)), self._save_data(topic))
                 for thread, topic in topics]
        results = await self.store.write_many(items)
        saved: List[bool] = []
        for (thread, topic), result in zip(topics, results):
            if not result.applied:
                logger.info("registry: topic/%s not written: %s", thread, result.reason)
                saved.append(False)
                continue
            saved.append(True)
            await self._clear_waiting_for_topic(topic)
        return saved
