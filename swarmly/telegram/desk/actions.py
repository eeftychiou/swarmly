"""The desk's page actions (dashboard v2 §4.2/§10, slice 3.1, #594).

The page is the admin's, but the desk is not a bot the workers can command: it is the
*carrier*. A press leaves the desk as one ``CONTROL`` note from the desk's own Telegram
account, and each worker applies it under its own rules (Phase 1's table: a note whose
``from.id`` is ``desk.user_id`` may carry tiers 0 to 2, never 3). So the desk needs no
per-bot channel, and the note is the record of who pressed what.

Three rules:

* **Tiers 0 to 2 leave, tier 3 never does.** ``bot.unquarantine`` and anything aimed at a
  quarantined bot is refused with "Release in Telegram": the release lives on the admin's
  own Telegram account and a fresh code (§4.4), which this page cannot produce.
* **A second tap is the same two-tap policy** the pinned keyboard uses: the desk keeps the
  ``PressPolicy``'s one-use codes, so a restart still asks again.
* **The note names the admin, and never ``self``.** A worker reads ``target=self`` as the
  *sender*, so the desk always sends an explicit alias (or ``*`` for a swarm-wide control).

The controls the page draws come from :mod:`swarmly.telegram.control` filtered to the desk's
tiers, with each bot's own choices and settings from the pulse snapshot it published -- the
desk runs no agent, so there is no "self" to configure.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from swarmly.state import keys as K
from swarmly.state.records import now_iso
from swarmly.telegram import authority
from swarmly.telegram import control as control_mod
from swarmly.telegram import control_press as press_mod
from swarmly.telegram import project_memory as pm
from swarmly.telegram import lesson_inbox
from swarmly.telegram import role_rules
from swarmly.telegram.authority import Principal, PrincipalKind
from swarmly.telegram.projects import (archive_after_problem, normalize_effort_max,
                                       project_key_for, project_members, project_rules,
                                       read_store_projects, repo_owner_name,
                                       repo_readable)
from swarmly.telegram.snapshot import Snapshot

logger = logging.getLogger("swarmly.telegram.desk.actions")

#: What the page is told when a control needs the admin's own Telegram account (§4.4).
RELEASE_IN_TELEGRAM = "Release in Telegram"
#: The parallel-turn choices the desk can offer a bot whose beat did not name them.
PARALLEL_CHOICES: Tuple[str, ...] = tuple(str(n) for n in range(1, 9))

#: 4.6: the project actions the desk performs itself. They are **store writes**, not CONTROL
#: notes (§10): the desk carries the admin's project records, and no worker has to be awake.
PROJECT_ACTIONS: Tuple[str, ...] = (
    "project.add", "project.assign", "project.unassign", "project.order",
    "project.pause", "project.resume", "project.archive")
PROJECT_KEY_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")
#: What the page draws for a project: one typed field per action, pressed with the key as
#: its target. The add row is drawn once in the Projects panel, the rest on each card.
PROJECT_ROWS: Tuple[Tuple[str, str, str, str, str], ...] = (
    ("project.add", "Add project", "projects", "owner/repo or URL [key]",
     "Adds the project to the store; the key comes from the repo unless given."),
    ("project.assign", "Assign", "project", "bot role[,role]",
     "Writes the member's roles; one coordinator and the role table apply."),
    ("project.unassign", "Unassign", "project", "bot",
     "Removes the member; the checkout stays on disk."),
    ("project.order", "Set order", "project", "bot bot ...",
     "Succession order: name every member once."),
    ("project.pause", "Pause", "project", "",
     "Stops work in the project; its owed rows close as paused."),
    ("project.resume", "Resume", "project", "",
     "Back to active; this also reopens an archived project."),
    ("project.archive", "Archive", "project", "",
     "Hides the project from routing; resume brings it back."),
)


def _pairs(values: Sequence[str]) -> List[List[str]]:
    return [[str(value), str(value)] for value in values][:12]


class DeskActions:
    """Turns one page request into a CONTROL note from the desk, or a refusal to the page."""

    def __init__(self, config: Any, *, state: Any = None,
                 send_note: Optional[Callable[[str], Awaitable[None]]] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.config = config
        self.state = state
        self.send_note = send_note
        self.clock = clock
        self.admin_id = int(getattr(config, "admin_user_id", 0) or 0)
        # 4.6: two add presses must not both pass the repo-duplicate check before either
        # writes; the store's CAS is per key, so the desk serialises its own project writes.
        self._project_lock = asyncio.Lock()
        self.available = self.available_actions()
        self.policy = press_mod.PressPolicy(
            admin_id=self.admin_id, clock=clock, available=self.available,
            alias="desk")
        #: The desk is a desk for every tier the page may carry -- never a coordinator.
        self.principal = Principal(PrincipalKind.DESK, alias="desk", carrier="telegram")

    # -- what the page may offer --------------------------------------------------------
    @staticmethod
    def available_actions() -> Tuple[str, ...]:
        """The controls a desk note may carry: tiers 0 to 2, never the release (tier 3)."""
        found = []
        for row in control_mod.CONTROLS:
            tier = authority.tier_of(row.action)
            if tier is not None and tier <= authority.Tier.RESTART:
                found.append(row.action)
        return tuple(found)

    def _snapshots(self, *, now: Optional[float] = None) -> Dict[str, Snapshot]:
        state = self.state
        if state is None:
            return {}
        try:
            rows = state.snapshots(self.clock() if now is None else float(now))
        except Exception:                          # noqa: BLE001 - a page without controls
            return {}
        newest: Dict[str, Snapshot] = {}
        for row in rows:
            alias = str(getattr(row, "alias", "") or "").strip()
            if alias and (alias not in newest or row.at >= newest[alias].at):
                newest[alias] = row
        return newest

    def quarantine(self) -> Mapping[str, Any]:
        """The quarantine records this desk last read, by alias (§4.3)."""
        link = getattr(self.state, "link", None)
        return dict(getattr(link, "quarantine", None) or {})

    @staticmethod
    def _settings_fields(row: Snapshot) -> List[Dict[str, Any]]:
        """One bot's form, from the beat it published -- no config, no guess."""
        return [
            {"key": "model", "label": "Model", "value": str(row.model or ""),
             "choices": _pairs(row.models)},
            {"key": "effort", "label": "Effort", "value": str(row.effort or ""),
             "choices": _pairs(row.efforts)},
            {"key": "max_parallel_turns", "label": "Max parallel turns",
             "value": str(row.max_parallel_turns or ""),
             "choices": _pairs(PARALLEL_CHOICES)},
            {"key": "monitor_turns_per_hour", "label": "Monitoring turns per hour",
             "value": ("" if getattr(row, "monitor_turns_per_hour", None) is None
                       else str(row.monitor_turns_per_hour)),
             "choices": _pairs(("0", "1", "2", "3", "4", "5", "6", "8", "10", "12", "24"))},
            {"key": "scratch_days", "label": "Scratch days",
             "value": ("" if getattr(row, "scratch_days", None) is None
                       else str(row.scratch_days)),
             "choices": _pairs(("7", "14", "30", "0"))},
            {"key": "stall_seconds", "label": "Stall seconds",
             "value": ("" if getattr(row, "stall_seconds", None) is None
                       else str(row.stall_seconds)),
             "choices": _pairs(("0", "60", "120", "300", "600"))},
            {"key": "claude_reviews", "label": "Claude reviews",
             "value": ("" if getattr(row, "claude_reviews", None) is None
                       else ("on" if row.claude_reviews else "off")),
             "choices": _pairs(("on", "off", "default"))},
            {"key": "review_model", "label": "Review model",
             "value": str(getattr(row, "review_model", "") or ""),
             "choices": _pairs(("default",) + tuple(row.models or ()))},
            {"key": "review_effort", "label": "Review effort",
             "value": str(getattr(row, "review_effort", "") or ""),
             "choices": _pairs(("default",) + tuple(row.efforts or ()))},
            {"key": "review_timeout_seconds", "label": "Review timeout",
             "value": ("" if getattr(row, "review_timeout_seconds", None) is None
                       else str(int(row.review_timeout_seconds))),
             "choices": _pairs(("default", "1800", "2400", "3600"))},
        ]

    def _per_bot_choices(self, action: str,
                         snapshots: Mapping[str, Snapshot]) -> Dict[str, List[List[str]]]:
        out: Dict[str, List[List[str]]] = {}
        for alias, row in sorted(snapshots.items()):
            if action == "bot.model":
                out[alias] = _pairs(row.models)
            elif action == "bot.effort":
                out[alias] = _pairs(row.efforts)
            elif action == "bot.parallel":
                out[alias] = _pairs(PARALLEL_CHOICES)
            elif action == "bot.monitor_turns":
                out[alias] = _pairs(("0", "1", "2", "3", "4", "5", "6", "8", "10", "12", "24"))
            elif action == "bot.scratch_days":
                out[alias] = _pairs(("7", "14", "30", "0"))
            elif action == "bot.stall_seconds":
                out[alias] = _pairs(("0", "60", "120", "300", "600"))
            elif action == "bot.claude_reviews":
                out[alias] = _pairs(("on", "off", "default"))
            elif action == "bot.review_model":
                out[alias] = _pairs(("default",) + tuple(row.models or ()))
            elif action == "bot.review_effort":
                out[alias] = _pairs(("default",) + tuple(row.efforts or ()))
            elif action == "bot.review_timeout_seconds":
                out[alias] = _pairs(("default", "1800", "2400", "3600"))
            else:
                out[alias] = []
        return out

    def controls(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        """The page's controls: the desk's tiers, with each bot's own picks (3.1)."""
        snapshots = self._snapshots(now=now)
        rows: List[Dict[str, Any]] = []
        for found in control_mod.CONTROLS:
            if found.action not in self.available:
                continue
            row: Dict[str, Any] = {
                "action": found.action, "label": found.label,
                "confirm": bool(found.confirm), "report": bool(found.report),
                "note": found.note, "typed": control_mod.typed(found.action),
                "where": found.action.split(".", 1)[0],
                "self_only": control_mod.self_only(found.action), "choices": [],
            }
            if control_mod.remote_pick(found.action):
                row["per_bot"] = self._per_bot_choices(found.action, snapshots)
            if found.action == "bot.settings":
                row["settings"] = {alias: self._settings_fields(snap)
                                   for alias, snap in sorted(snapshots.items())}
            if found.action in ("swarm.lease", "swarm.role"):
                row["choices"] = [[alias, alias] for alias in sorted(snapshots)]
            if found.action == "swarm.role":
                from swarmly.telegram.roles import known_roles
                row["then"] = _pairs(list(known_roles()))
            rows.append(row)
        for action, label, where, typed, note in PROJECT_ROWS:
            rows.append({"action": action, "label": label, "confirm": False, "report": False,
                         "note": note, "typed": typed, "where": where, "self_only": False,
                         "choices": []})
        return {"ready": True, "self": "", "controls": rows}

    # -- project actions (4.6, #610) ------------------------------------------------------
    async def _project_action(self, action: str, target: str, value: str) -> Dict[str, Any]:
        """One project press: validate it like the command, then write ``project/<key>``."""
        link = getattr(self.state, "link", None)
        store = getattr(link, "store", None)
        if link is None or store is None or not getattr(store, "ready", False):
            return self._answer("the desk's store is not readable just now",
                                refused="not_ready", action=action, target=target)
        try:
            text, ok, result_target = await self._run_project_action(action, target, value)
        except Exception:                          # noqa: BLE001 - a page, not a traceback
            logger.warning("desk: %s failed", action, exc_info=True)
            return self._answer("the project action failed; the log has the reason",
                                refused="failed", action=action, target=target)
        return self._answer(text, action=action, target=result_target or target, ok=ok,
                            refused="" if ok else press_mod.ACTION_REFUSED)

    async def _run_project_action(self, action: str, target: str,
                                  value: str) -> Tuple[str, bool, str]:
        if action == "project.add":
            return await self._project_add(value)
        key = str(target or "").strip()
        if not PROJECT_KEY_RE.fullmatch(key):
            return f"Unknown project '{key}'.", False, key
        if action == "project.assign":
            return await self._project_assign(key, value)
        if action == "project.unassign":
            return await self._project_unassign(key, value)
        if action in ("project.pause", "project.resume", "project.archive"):
            return await self._project_state(key, action.split(".", 1)[1])
        return await self._project_order(key, value)

    async def _project_setting_action(self, action: str, target: str,
                                      raw_value: str) -> Dict[str, Any]:
        """``project.rules`` / ``project.memory`` from the page: validate, then write/read."""
        link = getattr(self.state, "link", None)
        store = getattr(link, "store", None)
        if link is None or store is None or not getattr(store, "ready", False):
            return self._answer("the desk's store is not readable just now",
                                refused="not_ready", action=action, target=target)
        key = str(target or "").strip()
        if not PROJECT_KEY_RE.fullmatch(key):
            return self._answer(f"Unknown project '{key}'.",
                                refused=press_mod.ACTION_REFUSED, action=action, target=key)
        keys = {str(row.get("key") or "") for row in
                (self.state.projects() if self.state is not None else [])}
        if key not in keys:
            return self._answer(f"Unknown project '{key}'.",
                                refused=press_mod.ACTION_REFUSED, action=action, target=key)
        if action == "project.rules":
            return await self._project_rules_action(key, raw_value)
        return await self._project_memory_action(key, raw_value)

    async def _send_setting_note(self, action: str, key: str, value: str) -> None:
        if self.send_note is None:
            return
        line = press_mod.PressPolicy.log_line(
            action, key, str(self.admin_id), self.clock(), done=True, value=value)
        try:
            await self.send_note(line)
        except Exception:                              # noqa: BLE001 - the record is written
            logger.warning("desk: could not post the %s audit note", action, exc_info=True)

    async def _project_rules_action(self, key: str, raw_value: str) -> Dict[str, Any]:
        if not str(raw_value or "").strip():
            return self._answer("Usage: /project rules <key> [<text>|clear]",
                                refused=press_mod.ACTION_REFUSED,
                                action="project.rules", target=key)
        text = "" if str(raw_value).strip().lower() == "clear" else str(raw_value)
        problem = pm.rules_problem(text)
        if problem:
            return self._answer(problem, refused=press_mod.ACTION_REFUSED,
                                action="project.rules", target=key)

        def build(current: Optional[Dict[str, Any]]
                  ) -> Tuple[bool, Optional[Dict[str, Any]], str]:
            if current is None:
                return False, None, f"Unknown project '{key}'."
            if project_rules(current) == text:
                return False, None, f"Rules for '{key}' are already that text."
            payload = dict(current)
            payload["rules"] = text
            return True, self._stamped(payload), (
                f"Rules for '{key}' cleared." if not text
                else f"Rules for '{key}' updated ({len(text)}/{pm.RULES_MAX_CHARS} "
                     f"characters).")

        async with self._project_lock:
            message, ok, _ = await self._project_write(key, build)
        if ok:
            await self._send_setting_note("project.rules", key, "clear" if not text else "set")
        return self._answer(message, action="project.rules", target=key, ok=ok,
                            refused="" if ok else press_mod.ACTION_REFUSED)

    @staticmethod
    def _memory_version(record: Mapping[str, Any], raw: Any) -> Optional[Dict[str, Any]]:
        try:
            number = int(str(raw).strip())
        except (TypeError, ValueError):
            return None
        for item in pm.versions_of(record):
            try:
                if int(item.get("version") or 0) == number:
                    return item
            except (TypeError, ValueError):
                continue
        return None

    def _memory_show_text(self, key: str, record: Mapping[str, Any],
                          version: Any = None) -> str:
        # The desk holds no checkout, so named files cannot be diffed here: show a
        # conservative recheck mark on them instead of silently saying they are fresh.
        display_project = SimpleNamespace(cwd="")
        if version is not None:
            item = self._memory_version(record, version)
            if item is None:
                return f"Unknown project memory version '{version}' for '{key}'."
            shown = pm.display_memory(None, display_project, str(item.get("text") or ""))
            return (f"Project memory for '{key}' version {item.get('version')} "
                    f"({item.get('at', '')}, {item.get('by', '')}):\n{shown}")
        memory = pm.memory_text_for_record(record)
        shown = pm.display_memory(None, display_project, memory) if memory else ""
        size = pm.memory_size(memory)
        fill = int(round(size * 100.0 / pm.MEMORY_MAX_BYTES))
        store = getattr(getattr(self.state, "link", None), "store", None)
        now = lesson_inbox.now_for(store, None) if store is not None else self.clock()
        inbox = store.read(K.memory_inbox(key)) if store is not None else None
        pending = lesson_inbox.count_pending(inbox, now)
        summary = f"{size}/{pm.MEMORY_MAX_BYTES} bytes, {fill}% full"
        updated_at = str(record.get("memory_updated_at") or "").strip()
        updated_by = str(record.get("memory_updated_by") or "").strip()
        if updated_at:
            summary += f", last write {updated_at}"
            if updated_by:
                summary += f" by {updated_by}"
        summary += f", {lesson_inbox.pending_phrase(pending)}"
        lines = [
            f"Project memory for '{key}' ({summary}):",
            shown or "(empty)",
        ]
        candidates = lesson_inbox.render_pending(inbox, now)
        if candidates:
            lines.append(candidates)
        versions = pm.versions_of(record)
        if versions:
            lines.append("Versions: " + "; ".join(
                f"{item.get('version')} at {item.get('at', '')} by {item.get('by', '')} "
                f"({pm.memory_size(str(item.get('text') or ''))} bytes)"
                for item in versions))
        else:
            lines.append("Versions: none")
        return "\n".join(lines)

    async def _project_memory_action(self, key: str, raw_value: str) -> Dict[str, Any]:
        usage = "Usage: /project memory <key> [show <n>|restore <n>|reject <L1> ...]"
        parts = str(raw_value or "").strip().split()
        if not parts:
            return self._answer(usage, refused=press_mod.ACTION_REFUSED,
                                action="project.memory", target=key)
        await self.state.link.store.refresh()
        record = self.state.link.store.read(K.project(key))
        if not isinstance(record, Mapping):
            return self._answer(f"Unknown project '{key}'.",
                                refused=press_mod.ACTION_REFUSED,
                                action="project.memory", target=key)
        verb = parts[0].lower()
        if verb in ("show", "view"):
            if len(parts) > 2:
                return self._answer(usage, refused=press_mod.ACTION_REFUSED,
                                    action="project.memory", target=key)
            version = parts[1] if len(parts) == 2 else None
            text = self._memory_show_text(key, record, version)
            ok = not text.startswith("Unknown project memory version")
            return self._answer(text, action="project.memory", target=key, ok=ok,
                                refused="" if ok else press_mod.ACTION_REFUSED)
        if verb == "restore":
            if len(parts) != 2:
                return self._answer(usage, refused=press_mod.ACTION_REFUSED,
                                    action="project.memory", target=key)
            version = parts[1]

            def build(current: Optional[Dict[str, Any]]
                      ) -> Tuple[bool, Optional[Dict[str, Any]], str]:
                if current is None:
                    return False, None, f"Unknown project '{key}'."
                item = self._memory_version(current, version)
                if item is None:
                    return False, None, (
                        f"Unknown project memory version '{version}' for '{key}'.")
                canonical, error = pm.normalize_memory(str(item.get("text") or ""))
                if canonical is None:
                    return False, None, error
                payload = pm.with_new_version(
                    current, canonical,
                    by=str(getattr(self.config, "name", "") or "desk"),
                    at=now_iso())
                payload = self._stamped(payload)
                payload = pm.clear_consolidation_state(
                    payload, canonical,
                    pm.consolidate_threshold(getattr(self.config, "limits", None)))
                return True, payload, (
                    f"Project memory for '{key}' restored to version "
                    f"{item.get('version')}.")

            async with self._project_lock:
                message, ok, _ = await self._project_write(key, build)
            if ok:
                await self._send_setting_note("project.memory", key, f"restore:{version}")
            return self._answer(message, action="project.memory", target=key, ok=ok,
                                refused="" if ok else press_mod.ACTION_REFUSED)
        if verb == "reject":
            ids = lesson_inbox.parse_ids(" ".join(parts[1:]))
            if not ids:
                return self._answer(
                    "Usage: /project memory <key> reject <L1> [<L2> ...]",
                    refused=press_mod.ACTION_REFUSED, action="project.memory", target=key)
            store = self.state.link.store
            if store is None or not getattr(store, "ready", False):
                return self._answer("State store is not ready yet; try again in a moment.",
                                    refused=press_mod.ACTION_REFUSED,
                                    action="project.memory", target=key)
            now = lesson_inbox.now_for(store, None) or self.clock()
            outcome: Dict[str, Any] = {}
            applied = False
            for _ in range(8):
                await store.refresh()
                current = store.read(K.memory_inbox(key))
                updated, _folded, rejected, unknown = lesson_inbox.apply_inbox(
                    current, [("reject", ids)], now=now)
                outcome.update(rejected=rejected, unknown=unknown)
                if not rejected:
                    break
                result = await store.write(K.memory_inbox(key), updated)
                if result.applied:
                    applied = True
                    break
            rejected = outcome.get("rejected") or []
            unknown = outcome.get("unknown") or []
            if unknown and not rejected:
                return self._answer(
                    "No pending candidate id(s): " + ", ".join(unknown) + ".",
                    refused=press_mod.ACTION_REFUSED, action="project.memory", target=key)
            if not applied:
                return self._answer(
                    f"State store conflict for the lesson inbox of '{key}'; try again.",
                    refused=press_mod.ACTION_REFUSED, action="project.memory", target=key)
            parts_out: List[str] = []
            if rejected:
                parts_out.append("Rejected " + ", ".join(rejected) + ".")
            if unknown:
                parts_out.append("Unknown candidate id(s): " + ", ".join(unknown) + ".")
            pending = lesson_inbox.count_pending(store.read(K.memory_inbox(key)), now)
            parts_out.append(f"{lesson_inbox.pending_phrase(pending)}.")
            await self._send_setting_note("project.memory", key,
                                          "reject:" + ",".join(rejected))
            return self._answer(" ".join(parts_out), action="project.memory", target=key,
                                ok=True)
        return self._answer(usage, refused=press_mod.ACTION_REFUSED,
                            action="project.memory", target=key)

    def _stamped(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        payload["updated_by"] = str(getattr(self.config, "name", "") or "desk")
        payload["updated_at"] = now_iso()
        return payload

    async def _project_write(self, key: str, build: Any) -> Tuple[str, bool, str]:
        """CAS one project record like the command does, through the desk's admin door."""
        link = self.state.link
        for _ in range(8):
            await link.store.refresh()
            current = link.store.read(K.project(key))
            ok, payload, message = build(current)
            if not ok:
                return message, False, key
            result = await link.admin_write(K.project(key), payload)
            if result.applied:
                return message, True, key
        return f"Project '{key}' changed under the press; try again.", False, key

    @staticmethod
    def _coordinator_reason(members: Mapping[str, Any], key: str, alias: str,
                            action: str) -> str:
        """The same exactly-one-coordinator invariant the command enforces (#608)."""
        holders = [name for name, spec in members.items()
                   if any(str(role).strip().lower() == "coordinator"
                          for role in (spec or {}).get("roles", []))]
        if len(holders) > 1:
            return (f"Cannot assign coordinator to {alias}: {holders[0]} already holds it "
                    f"in '{key}'.")
        if not holders:
            if action == "unassign":
                return f"Cannot unassign {alias}: it is the only coordinator of '{key}'."
            return (f"Cannot assign {alias} to '{key}': the project would have no "
                    f"coordinator.")
        return ""

    def _duplicate_project(self, key: str, repo: str,
                           current: Optional[Dict[str, Any]]) -> str:
        """The command's duplicate rule: one record per key, one per repo (#606)."""
        if current is not None:
            return f"Project '{key}' already exists; pass a different name."
        for other_key, record in read_store_projects(self.state.link.store).items():
            if other_key != key and str(record.get("repo") or "").strip().lower() \
                    == repo.lower():
                return f"Repository {repo} is already project '{other_key}'."
        return ""

    async def _project_add(self, value: str) -> Tuple[str, bool, str]:
        tokens = value.split()
        if not tokens or len(tokens) > 2:
            return "Usage: add <owner/repo or GitHub URL> [key]", False, ""
        repo = repo_owner_name(tokens[0])
        if repo is None:
            return (f"Invalid repo {tokens[0]!r}: expected a GitHub URL or 'owner/name'.",
                    False, "")
        key = tokens[1] if len(tokens) == 2 else project_key_for(repo)
        if not PROJECT_KEY_RE.fullmatch(key):
            return (f"Invalid project key {key!r}: use letters, digits, '.', '-' or '_' "
                    "and do not start with '.'.", False, key)

        def build(current: Optional[Dict[str, Any]]) -> Tuple[bool, Optional[Dict[str, Any]], str]:
            duplicate = self._duplicate_project(key, repo, current)
            if duplicate:
                return False, None, duplicate
            payload = self._stamped({
                "repo": repo, "topics": [], "state": "active", "enabled": True,
                "members": {}, "worktrees": False, "reply_chars": None,
                "monitoring": True, "home_coordination": False,
                "clean_names": True, "placement_guard": True, "home_placement": True,
                "speaker_icons": True, "approval_queue": True, "home_topic": None})
            return True, payload, f"Project '{key}' added (repo={repo}, state=active)."

        # §5.4 parity with ``/project new``: check duplicates and readability first, then
        # re-check the duplicate under the lock inside the CAS (the store CAS is per key,
        # so two adds of one repo under different keys need this lock).
        await self.state.link.store.refresh()
        duplicate = self._duplicate_project(
            key, repo, self.state.link.store.read(K.project(key)))
        if duplicate:
            return duplicate, False, key
        github = getattr(self.config, "github", None)
        if github is not None and getattr(github, "login", ""):
            problem = await asyncio.to_thread(
                repo_readable, repo, token_env=github.token_env, login=github.login)
            if problem:
                return problem, False, key
        async with self._project_lock:
            return await self._project_write(key, build)

    async def _project_assign(self, key: str, value: str) -> Tuple[str, bool, str]:
        tokens = value.split()
        if len(tokens) < 2:
            return "Usage: assign <bot> <role>[,<role>...]", False, key
        bot = tokens[0].lstrip("@").strip()
        try:
            roles = role_rules.normalize_roles(tokens[1:])
        except role_rules.UnknownRole as exc:
            return (role_rules.unknown_role_line(str(exc), role_rules.ROLES),
                    False, key)
        if not roles:
            return "Usage: assign <bot> <role>[,<role>...]", False, key
        def build(current: Optional[Dict[str, Any]]) -> Tuple[bool, Optional[Dict[str, Any]], str]:
            if current is None:
                return False, None, f"Unknown project '{key}'."
            members = project_members(current)
            alias = next((name for name in members if name.lower() == bot.lower()), bot)
            reason = role_rules.check_roles(roles)
            if reason:
                return False, None, f"Cannot assign {alias} to '{key}': {reason}."
            ordered = dict(members)
            ordered[alias] = {"roles": list(roles)}
            refusal = self._coordinator_reason(ordered, key, alias, "assign")
            if refusal:
                return False, None, refusal
            payload = self._stamped({**current, "members": ordered})
            return True, payload, f"Assigned {alias} to '{key}' as {', '.join(roles)}."

        async with self._project_lock:
            return await self._project_write(key, build)

    async def _project_unassign(self, key: str, value: str) -> Tuple[str, bool, str]:
        tokens = value.split()
        if len(tokens) != 1:
            return "Usage: unassign <bot>", False, key
        bot = tokens[0].lstrip("@").strip()

        def build(current: Optional[Dict[str, Any]]) -> Tuple[bool, Optional[Dict[str, Any]], str]:
            if current is None:
                return False, None, f"Unknown project '{key}'."
            members = project_members(current)
            alias = next((name for name in members if name.lower() == bot.lower()), None)
            if alias is None:
                return False, None, f"Cannot unassign {bot}: not a member of '{key}'."
            ordered = dict(members)
            del ordered[alias]
            refusal = self._coordinator_reason(ordered, key, alias, "unassign")
            if refusal:
                return False, None, refusal
            # #824: remove the bot from every per-topic roster too, in the same write.
            mapping = dict(current.get("topic_members") or {}) \
                if isinstance(current.get("topic_members"), dict) else {}
            if mapping:
                cleaned = {}
                for topic_key, roster in mapping.items():
                    if not isinstance(roster, dict):
                        cleaned[topic_key] = roster
                        continue
                    cleaned[topic_key] = {
                        name: spec for name, spec in roster.items()
                        if name.lower() != alias.lower()}
                payload = {**current, "members": ordered, "topic_members": cleaned}
            else:
                payload = {**current, "members": ordered}
            payload = self._stamped(payload)
            return True, payload, f"Unassigned {alias} from '{key}'."

        async with self._project_lock:
            return await self._project_write(key, build)

    async def _project_order(self, key: str, value: str) -> Tuple[str, bool, str]:
        names = value.split()
        if not names:
            return "Usage: order <bot> <bot> ...", False, key

        def build(current: Optional[Dict[str, Any]]) -> Tuple[bool, Optional[Dict[str, Any]], str]:
            if current is None:
                return False, None, f"Unknown project '{key}'."
            members = project_members(current)
            if not members:
                return False, None, f"Cannot set the order: '{key}' has no members."
            wanted: List[str] = []
            for raw in names:
                name = raw.lstrip("@").strip()
                match = next((member for member in members
                              if member.lower() == name.lower()), None)
                if match is None:
                    return False, None, (f"Cannot set the order: {name} is not a member "
                                         f"of '{key}'.")
                if match in wanted:
                    return False, None, f"Cannot set the order: {match} appears twice."
                wanted.append(match)
            missing = [member for member in members if member not in wanted]
            if missing:
                return False, None, ("Cannot set the order: missing "
                                     + ", ".join(missing) + ".")
            ordered = {member: members[member] for member in wanted}
            payload = self._stamped({**current, "members": ordered})
            return True, payload, f"Order for '{key}': " + " \u2192 ".join(ordered) + "."

        async with self._project_lock:
            return await self._project_write(key, build)

    async def _project_state(self, key: str, action: str) -> Tuple[str, bool, str]:
        """#607's states (§5.1): ``state`` is the record's word, ``enabled`` rides beside it."""
        wanted = {"pause": "paused", "resume": "active", "archive": "archived"}[action]
        word = {"pause": "paused", "resume": "resumed", "archive": "archived"}[action]

        def build(current: Optional[Dict[str, Any]]) -> Tuple[bool, Optional[Dict[str, Any]], str]:
            if current is None:
                return False, None, f"Unknown project '{key}'."
            payload = self._stamped({**current, "state": wanted,
                                     "enabled": wanted == "active"})
            return True, payload, f"Project '{key}' {word}."

        return await self._project_write(key, build)

    # -- one press ----------------------------------------------------------------------
    @staticmethod
    def _answer(text: str, *, refused: str = "", action: str = "", target: str = "",
                confirm: str = "", ok: bool = False, verdict: str = "") -> Dict[str, Any]:
        answer: Dict[str, Any] = {"ok": ok, "action": action, "target": target,
                                  "text": text}
        if verdict:
            answer["verdict"] = verdict
        if refused:
            answer["refused"] = refused
        if confirm:
            answer["confirm"] = confirm
        return answer

    def _note_target(self, action: str, target: str) -> str:
        """The note's target: an explicit alias, or ``*`` for a swarm-wide control.

        Never ``self``: a worker reads ``target=self`` as *the sender's* bot, and the sender
        here is the desk, which has no agent to pause. A per-bot action without a target is
        refused before this is reached (see :meth:`act`).
        """
        return target or ("*" if action.startswith("swarm.") or action == "topic.new"
                          else "")

    def _topic_new_problem(self, value: str) -> str:
        """Why a ``topic.new`` form value cannot be sent, or ``""``; nothing is recorded."""
        from swarmly.telegram.topic_open import (TOPIC_NEW_USAGE,
                                                 parse_topic_new_with_coordinator)
        rows = self.state.projects() if self.state is not None else []
        names: set = set()
        bots: set = set()
        for row in rows:
            names.add(str(row.get("key") or "").strip().lower())
            repo = str(row.get("repo") or "").strip().lower()
            if repo:
                names.add(repo)
                if "/" in repo:
                    names.add(repo.split("/", 1)[1])
            members = row.get("members") or {}
            if isinstance(members, Mapping):
                for alias in members:
                    bots.add(str(alias).strip().lstrip("@").lower())
        try:
            for snapshot in self._snapshots():
                bots.add(str(snapshot or "").strip().lstrip("@").lower())
        except Exception:                          # noqa: BLE001 - no pulse list available
            pass
        names.discard("")
        bots.discard("")
        title, project_token, coordinator_token = parse_topic_new_with_coordinator(
            value, names, bots)
        if not title.strip():
            return TOPIC_NEW_USAGE
        if coordinator_token and not project_token:
            if bots and str(coordinator_token).strip().lstrip("@").lower() not in bots:
                return f"'{coordinator_token}' is not a known bot."
            return ""
        if not project_token:
            return ""
        wanted = project_token.strip().lstrip("@").lower()
        matches = []
        for row in rows:
            names = {str(row.get("key") or "").strip().lower()}
            repo = str(row.get("repo") or "").strip().lower()
            if repo:
                names.add(repo)
                if "/" in repo:
                    names.add(repo.split("/", 1)[1])
            if wanted in names:
                matches.append(row)
        if not matches:
            return (f"Unknown project '{project_token}'. Create it with "
                    "/project new <name> [url] first.")
        if len(matches) > 1:
            return f"'{project_token}' names more than one project; type the project key."
        row = matches[0]
        if not row.get("enabled", True):
            state = str(row.get("state") or "paused")
            return f"Project '{row.get('key')}' is {state}, not active."
        if coordinator_token:
            raw = str(coordinator_token).strip().lstrip("@")
            members = row.get("members") or {}
            aliases = []
            if isinstance(members, Mapping):
                for alias in members:
                    aliases.append(str(alias).strip().lstrip("@"))
            if not any(alias.lower() == raw.lower() for alias in aliases):
                return (f"'{coordinator_token}' is not an agent of project "
                        f"'{row.get('key')}'. Add them with /project assign "
                        f"{row.get('key')} {raw} coordinator first.")
        return ""

    def _lease_holder(self) -> str:
        """The live lease holder alias in the shared store, or ``""`` when there is none."""
        state = self.state
        link = getattr(state, "link", None) if state is not None else None
        store = getattr(link, "store", None) if link is not None else None
        if store is not None and getattr(store, "ready", False):
            try:
                holder = store.holder()
            except Exception:                      # noqa: BLE001 - unreadable is no holder
                holder = None
            return str(holder or "").strip()
        try:
            lease = state.lease() if state is not None else None
        except Exception:                          # noqa: BLE001 - no lease view
            lease = None
        holder = str(getattr(lease, "holder", "") or "").strip()
        expires = float(getattr(lease, "expires_at", 0.0) or 0.0)
        return holder if holder and expires > self.clock() else ""

    def _known_aliases(self) -> set:
        """Bot aliases the desk has seen pulse, plus the live lease holder.

        Keyed case-insensitively so a target resolves to one canonical spelling even when
        the lease holder (lower-case) and its pulse (alias case) are both present.
        """
        names = {}
        holder = self._lease_holder()
        if holder:
            names[holder.lower()] = holder
        for row in self._snapshots().values():
            alias = str(getattr(row, "alias", "") or "").strip()
            if alias:
                names[alias.lower()] = alias
        return set(names.values())

    async def act(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        """Carry out one page press: refuse, ask again, or post the desk's CONTROL note."""
        action = str(request.get("action") or "").strip()
        target = str(request.get("target") or "").strip()
        raw_value = str(request.get("value") or "")
        value = raw_value.strip()
        code = str(request.get("code") or "").strip()
        if not action and not code:
            return self._answer("a write needs an action or a confirm code",
                                refused=press_mod.UNKNOWN)
        if action and (":" in action or any(ch.isspace() for ch in action)):
            return self._answer("there is no control by that name",
                                refused=press_mod.UNKNOWN, action=action)
        if ":" in target or any(ch.isspace() for ch in target):
            return self._answer("that target is not one this page can name",
                                refused=press_mod.TARGET, action=action)
        if any(ch.isspace() for ch in code):
            return self._answer("that confirmation expired or was already used",
                                refused=press_mod.EXPIRED, action=action)
        if action in ("schedule.add", "schedule.cancel"):
            holder = self._lease_holder()
            if not holder:
                return self._answer("no live lease holder holds the state store; try again",
                                    refused=press_mod.ACTION_REFUSED, action=action)
            from swarmly.telegram import schedule_commands
            try:
                if action == "schedule.add":
                    requested = schedule_commands.validate_add_value(
                        value, known_targets=self._known_aliases())
                    value = schedule_commands.encode(requested)
                else:
                    rows = self.state.schedules() if self.state is not None else []
                    ids = [str(getattr(row, "id", "") or "") for row in rows or []]
                    schedule_id = schedule_commands.validate_cancel_value(
                        value, existing_ids=ids)
                    value = schedule_commands.encode_cancel(schedule_id)
            except schedule_commands.ScheduleCommandError as exc:
                return self._answer(str(exc), refused=press_mod.ACTION_REFUSED,
                                    action=action, target=holder)
            target = holder
        if action in ("project.rules", "project.memory"):
            # #984: the rule text can be 2,000 characters (and non-ASCII) and memory show
            # must return its words; both are direct project-record actions like §10's
            # project actions, so the value never has to survive a CONTROL token.
            return await self._project_setting_action(action, target, raw_value)
        if action in PROJECT_ACTIONS:
            # 4.6: a project action is the desk's own store write, not a CONTROL note.
            return await self._project_action(action, target, value)
        if action and authority.tier_of(action) is authority.Tier.RELEASE:
            # §4.4: a security release is the admin's own account and a fresh code, never a
            # page press. The desk must not even put it on the wire.
            return self._answer(RELEASE_IN_TELEGRAM, refused=press_mod.ACTION_REFUSED,
                                action=action, target=target)
        if action == "topic.new":
            problem = self._topic_new_problem(value)
            if problem:
                return self._answer(problem, refused=press_mod.ACTION_REFUSED,
                                    action=action, target=target)
        if action in ("project.monitor", "project.home_coordination",
                      "project.clean_names", "project.placement_guard", "project.home_placement",
                      "project.speaker_icons", "project.approval_queue",
                      "project.archive_after", "project.effort_max"):
            if not target or target.strip().lower() == "self":
                return self._answer("that control needs a project; pick one from its card",
                                    refused=press_mod.TARGET, action=action, target=target)
            if action == "project.archive_after":
                problem = archive_after_problem(value)
                if problem:
                    return self._answer(problem, refused=press_mod.ACTION_REFUSED,
                                        action=action, target=target)
            elif action == "project.effort_max":
                _level, problem = normalize_effort_max(value)
                if problem:
                    return self._answer(problem, refused=press_mod.ACTION_REFUSED,
                                        action=action, target=target)
            elif value not in ("on", "off"):
                usage = {
                    "project.monitor": "Usage: /monitor@<bot> <project> on|off",
                    "project.home_coordination":
                        "Usage: /project home-coordination <key> on|off",
                    "project.clean_names": "Usage: /project clean-names <key> on|off",
                    "project.clean_names": "Usage: /project clean-names <key> on|off",
                    "project.placement_guard":
                        "Usage: /project placement-guard <key> on|off",
                    "project.home_placement":
                        "Usage: /project home-placement <key> on|off",
                    "project.speaker_icons":
                        "Usage: /project speaker-icons <key> on|off",
                    "project.approval_queue":
                        "Usage: /project approval-queue <key> on|off",
                }.get(action, "Usage: /project <setting> <key> on|off")
                return self._answer(usage, refused=press_mod.ACTION_REFUSED,
                                    action=action, target=target)
            keys = {str(row.get("key") or "") for row in
                    (self.state.projects() if self.state is not None else [])}
            if target not in keys:
                return self._answer(f"Unknown project '{target}'.",
                                    refused=press_mod.ACTION_REFUSED, action=action,
                                    target=target)
        quarantined = {str(name).strip().lower() for name in self.quarantine()}
        if action and not action.startswith("swarm.") and action != "topic.new" and (
                not target or target.strip().lower() == "self"):
            # A per-bot control needs the bot it names. "self" would be read by the worker as
            # the *sender's* bot -- the desk, which has no agent -- so a targetless press would
            # be a silent no-op answered "done" (QA, #600).
            return self._answer("that control needs a bot; pick one from its card",
                                refused=press_mod.TARGET, action=action, target=target)
        if action and action.startswith("bot.") and target.strip().lower() in quarantined:
            # Before a confirm code is minted: a quarantined bot is released on Telegram
            # (§4.4), so neither its pause nor a staged setting goes out from this page.
            return self._answer(RELEASE_IN_TELEGRAM, refused=press_mod.ACTION_REFUSED,
                                action=action, target=target)
        data = (press_mod.confirm_data(code) if code
                else press_mod.callback_data(action, target, value))
        press = press_mod.Press(user_id=self.admin_id, data=data, at=self.clock())
        decision = self.policy.decide(press, actor=str(self.admin_id))
        verdict = str(decision.verdict)
        if verdict == press_mod.REFUSED:
            return self._answer(decision.text, refused=str(decision.reason or press_mod.REFUSED),
                                action=action or str(getattr(decision, "action", "") or ""),
                                target=target)
        if verdict == press_mod.CONFIRM:
            return self._answer(decision.text, action=str(decision.action or action),
                                target=str(decision.target or target),
                                confirm=str(decision.code or ""), verdict=press_mod.CONFIRM)
        done_action = str(decision.action or action)
        done_target = str(decision.target or target)
        done_value = str(decision.value or value)
        if done_action in ("schedule.add", "schedule.cancel"):
            holder = self._lease_holder()
            if not holder:
                return self._answer("no live lease holder holds the state store; try again",
                                    refused=press_mod.ACTION_REFUSED, action=done_action)
            done_target = holder
        if authority.tier_of(done_action) is authority.Tier.RELEASE or not \
                authority.may_command(self.principal, done_action):
            return self._answer(RELEASE_IN_TELEGRAM, refused=press_mod.ACTION_REFUSED,
                                action=done_action, target=done_target)
        alias = done_target.strip().lower()
        if done_action.startswith("bot.") and (
                not done_target or alias == "self"):
            # The confirm path carries no action of its own: the decision's pending action
            # could have been minted before this rule existed. Refuse it all the same.
            return self._answer("that control needs a bot; pick one from its card",
                                refused=press_mod.TARGET, action=done_action,
                                target=done_target)
        if done_action.startswith("bot.") and alias in quarantined:
            # A quarantined bot's release is tier 3: the typed command with the card's code.
            return self._answer(RELEASE_IN_TELEGRAM, refused=press_mod.ACTION_REFUSED,
                                action=done_action, target=done_target)
        note = press_mod.PressPolicy.log_line(
            done_action, self._note_target(done_action, done_target), str(self.admin_id),
            self.clock(), done=True, value=done_value)
        if self.send_note is None:
            return self._answer("the desk cannot post a CONTROL note just now",
                                refused="not_running", action=done_action,
                                target=done_target)
        try:
            await self.send_note(note)
        except Exception:                          # noqa: BLE001 - a page, not a traceback
            return self._answer("the desk could not post the CONTROL note",
                                refused="failed", action=done_action, target=done_target)
        logger_text = f"{decision.text} (sent as the desk)"
        return self._answer(logger_text, action=done_action, target=done_target,
                            ok=True, verdict=press_mod.RUN)
