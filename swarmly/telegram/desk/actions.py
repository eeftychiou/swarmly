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

import time
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from swarmly.telegram import authority
from swarmly.telegram import control as control_mod
from swarmly.telegram import control_press as press_mod
from swarmly.telegram.authority import Principal, PrincipalKind
from swarmly.telegram.snapshot import Snapshot

#: What the page is told when a control needs the admin's own Telegram account (§4.4).
RELEASE_IN_TELEGRAM = "Release in Telegram"
#: The parallel-turn choices the desk can offer a bot whose beat did not name them.
PARALLEL_CHOICES: Tuple[str, ...] = tuple(str(n) for n in range(1, 9))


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
        return {"ready": True, "self": "", "controls": rows}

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
        return target or ("*" if action.startswith("swarm.") else "")

    async def act(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        """Carry out one page press: refuse, ask again, or post the desk's CONTROL note."""
        action = str(request.get("action") or "").strip()
        target = str(request.get("target") or "").strip()
        value = str(request.get("value") or "").strip()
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
        if action and authority.tier_of(action) is authority.Tier.RELEASE:
            # §4.4: a security release is the admin's own account and a fresh code, never a
            # page press. The desk must not even put it on the wire.
            return self._answer(RELEASE_IN_TELEGRAM, refused=press_mod.ACTION_REFUSED,
                                action=action, target=target)
        quarantined = {str(name).strip().lower() for name in self.quarantine()}
        if action and not action.startswith("swarm.") and (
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
