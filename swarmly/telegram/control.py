"""The command centre's pinned dashboard -- the text (round 5 item 9, issue #117).

The coordinator's transport keeps one message pinned in a control topic and edits it in
place on every heartbeat. This module is the *text* half of that: alerts first, a swarm
header, the round board, and one line per bot. It is built from what the transport already
holds -- the #124 snapshots, the #125 ledger, the #86 round state -- so rendering it calls
no adapter and no network, and never costs a model turn.

Three rules decide the shape.

**One row per bot, and the alerts still survive.** The card opens with a header line -- the
round, the swarm's spend today and when that line was refreshed -- then one row per bot in a
fixed order: a status icon, the alias, its role, what it is doing and for how long, model and
effort, today's turns, tokens and cost (#241). "Who is doing what" is the question a card in a
chat answers first. Under the rows come the lease, then the alerts, then the round's open
items. When the message runs out of room it is the *detail* that is dropped -- the round board
first, then the lease -- never an alert.

**A dashboard is a status, not a leak.** Every field here is picked by name, so a record
carrying a chat id, a thread id, a token or a path shows nothing extra: a topic appears as
its discussion token (``tg-307``) and nothing else. The one 4096-character limit is
Telegram's, and it shapes the layout rather than being discovered in production.

**Unknown stays unknown.** A number the runtime did not report is ``unknown`` here too, and
a total says how many of its rows reported one -- the same rule the ``/usage`` ledger keeps
(#125), because a dashboard that silently reads a missing number as zero is worse than one
that admits it does not know.

The buttons under the message are :data:`CONTROLS`: a plain table of what the transport may
offer, whether the action needs a second tap (anything that stops or changes something),
and the one control that costs a turn. Wiring them to callbacks, and checking that the
presser is the admin, is the transport's job -- the table is here so a test can pin it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from swarmly.telegram.snapshot import (BUSY, DOWN, FROZEN, IDLE, PAUSED, STUCK, Snapshot)

#: Telegram's hard limit on one message. The dashboard is edited in place, so it has to fit.
MAX_CHARS = 4096

#: How many bot lines the compact view keeps before it says how many it dropped.
COMPACT_BOTS = 12

#: The first word of the message. A pinned message is recognised as the dashboard by this
#: marker alone (#117): change it and every pin on every host is orphaned.
MARKER = "SWARM"

#: What survives a full message, best first. `_fit` walks this order and stops taking lines
#: when the next one would not fit: the header and the alerts come before detail, and the
#: round board is the first thing to go (#241).
_FILL = ("head", "alerts", "bots", "lease", "board")

#: Where those sections are drawn: one row per bot first, then the lease, then the alerts,
#: then the round's open items (#241).
_SHOW = ("head", "bots", "lease", "alerts", "board")

#: One icon per state, so a row is recognised before it is read (#241).
_ICONS = {BUSY: "🔵", IDLE: "🟢", PAUSED: "⏸", FROZEN: "🧊", STUCK: "⚠️", DOWN: "🔴"}

#: What the row says the bot is doing, in the same order as :data:`_ICONS`.
_WORDS = {BUSY: "working", IDLE: "idle", PAUSED: "paused", FROZEN: "frozen",
          STUCK: "stuck", DOWN: "DOWN"}


# ------------------------------------------------------------------------------------
# The controls under the message
# ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Control:
    """One button the transport may offer. ``confirm`` means a second tap before it runs."""

    action: str
    label: str
    confirm: bool = False
    #: One short line saying what the press costs or does, shown before a confirm.
    note: str = ""
    #: A control that only *reports*: it changes nothing, so it is never confirmed and never
    #: leaves a CONTROL note (there is no "who stopped what" in reading a setting).
    report: bool = False
    #: A control whose value cannot be picked from a list because it names something the bot
    #: does not have yet (an ``/admit`` handle): the prompt the page shows beside its button,
    #: and empty for every control that either needs no value or picks one (#345).
    typed: str = ""
    #: A control the *dashboard page* offers and the chat keyboard does not (#451): one form
    #: of dropdowns and one Apply cannot be a keypad, and a chat button for it would carry no
    #: value and answer nothing. It is still wired, so a typed ``ctl:`` code runs it.
    page_only: bool = False
    #: A valued press that runs without a second tap (#451). #153's rule is that a picked
    #: value asks twice because it *changes* something -- and the admin's complaint was that
    #: setting a model took two presses. A settings form starts nothing and stops nothing, so
    #: it is one tap, with the same durable CONTROL line.
    one_tap: bool = False
    #: Values of a typed control that run on the first tap even though other values ask
    #: again (#827: turning monitoring off is the safe direction and is one tap).
    one_tap_values: Tuple[str, ...] = ()
    #: A control that exists only on a message of its own -- the approval card (#674): its
    #: `target` is a card key, which the dashboard and the chat keypad cannot mint. It is
    #: deliberately absent from `control_actions()`, so no pin, page or CONTROL note carries
    #: it; the card's Approve button is the only way to press it.
    card_only: bool = False


CONTROLS: Tuple[Control, ...] = (
    # per bot
    Control("bot.pause", "Pause"),
    Control("bot.resume", "Resume"),
    Control("bot.stop_turn", "Stop turn", confirm=True, note="keeps the message for replay"),
    Control("bot.restart", "Restart", confirm=True,
            note="waits for the queue to empty and no reply to be unsent"),
    # #437: the failover drill needs a bot that is really *off*, and a pause is not that --
    # a paused bot stays online and keeps the lease. This one gives the lease away, says
    # OFFLINE and exits; starting it again is the admin's job on the host.
    Control("bot.offline", "Stop", confirm=True,
            note="yields the lease, posts OFFLINE and exits; a unit with Restart=always "
                 "brings it back, so start it on the host"),
    Control("bot.model", "Model", report=True),
    Control("bot.effort", "Effort", report=True),
    Control("bot.claude_reviews", "Claude reviews", report=True,
            note="review PRs through Claude's pr-reviewer subagent; off by default"),
    Control("bot.review_model", "Review model", report=True,
            note="the reviewer subagent's model; unset follows the bot's own"),
    Control("bot.review_effort", "Review effort", report=True,
            note="the reviewer subagent's effort; unset follows the bot's own"),
    Control("bot.review_timeout_seconds", "Review timeout", report=True,
            note="the review turn's own longer timeout in seconds"),
    Control("bot.parallel", "Parallel turns", report=True),
    Control("bot.monitor_turns", "Monitoring turns", report=True),
    Control("bot.adopt_max_age_hours", "Adopt max age", report=True),
    Control("bot.unreachable_checks", "Unreachable checks", report=True),
    Control("bot.max_age_days", "Owed max age", report=True),
    Control("bot.max_lifetime_wakes", "Max lifetime wakes", report=True),
    Control("bot.scratch_days", "Scratch days", report=True),
    Control("bot.stall_seconds", "Stall seconds", report=True),
    # #451: the whole settings form as one press. Only the fields that changed are in the
    # value, so one Apply is one line -- and no second tap: setting a model or an effort
    # starts nothing, and the admin's complaint was that it took two presses.
    Control("bot.settings", "Apply", page_only=True, one_tap=True, report=True,
            note="only the fields you changed are sent"),
    Control("bot.cli", "CLI", note="read-only commands only", report=True),
    Control("bot.memory", "Memory", confirm=True,
            note="empties this bot's memory.md for good"),
    # the swarm
    Control("swarm.pause_all", "Pause all", confirm=True),
    Control("swarm.lease", "Hand lease", confirm=True),
    Control("swarm.failback", "Fail back", confirm=True),
    Control("swarm.role", "Reassign role", confirm=True),
    Control("swarm.cleanup", "Cleanup", report=True,
            note="a preview: nothing is deleted"),
    Control("swarm.sync", "Sync"),
    Control("swarm.hold", "Hold", confirm=True,
            note="every bot still answers, but starts nothing"),
    Control("swarm.release", "Release", confirm=True,
            note="every bot may start turns again"),
    Control("swarm.admit", "Admit", confirm=True, typed="a bot's @username",
            note="adds a bot whose HELLO has already reached this one"),
    Control("swarm.remove", "Remove", confirm=True,
            note="takes the bot out of this roster"),
    Control("item.nudge", "Nudge", note="costs the owner a turn"),
    # #820: opens a topic from the dashboard's Topics panel (a title with an optional project
    # is typed there). It counts against the hourly cap and asks a second tap like a change.
    Control("topic.new", "New topic", page_only=True,
            typed="title [project] [coordinator @bot]",
            note="opens a forum topic (bound to the named project, or an orphan), optionally with a chosen coordinator"),
    # #827 / #531: per-project GitHub monitoring. Value is ``on`` or ``off``; turning it on
    # widens what the swarm watches, so the press asks for a second tap.
    Control("project.monitor", "Monitoring", page_only=True, typed="on|off", confirm=True,
            one_tap_values=("off",),
            note="turns GitHub monitoring on or off for this project"),
    # #980: project setting; when on, an admin Approve opens a topic for the item.
    Control("project.home_coordination", "Home coordination", page_only=True,
            typed="on|off", confirm=True, one_tap_values=("off",),
            note="lets the home coordinator route approved issues and code open or reuse topics"),
    # #1096: clean written bot names into project members before they are stored.
    Control("project.clean_names", "Clean bot names", page_only=True,
            typed="on|off", confirm=True, one_tap_values=("on",),
            note="cleans written bot names into project members before storage, and "
                 "repairs old owed lines once"),
    # #1097: place item messages by repository and check before sending.
    Control("project.placement_guard", "Placement guard", page_only=True,
            typed="on|off", confirm=True, one_tap_values=("on",),
            note="places reminders, owed lines and item notices by repository and checks "
                 "the project before sending; off restores the old raw placement"),
    # #1095: per-project behaviour switch (on by default); turning it off restores the old
    # PR placement and ROUTE refusals.
    Control("project.home_placement", "Home placement", page_only=True,
            typed="on|off", confirm=True, one_tap_values=("off",),
            note="lets a swarm PR use its issue's placement and lets home move a placed "
                 "item with ROUTE"),
    # #1098: fixed speaker and severity icons on transport messages.
    Control("project.speaker_icons", "Speaker icons", page_only=True,
            typed="on|off", confirm=True, one_tap_values=("off",),
            note="puts fixed speaker and severity icons on transport messages and keeps "
                 "notices out of catch-up; off restores the old message formats"),
    # #1091: transport-owned approval requests for protected-path PRs.
    Control("project.approval_queue", "Approval queue", page_only=True,
            typed="on|off", confirm=True, one_tap_values=("off",),
            note="creates one shared approval request per PR and head, confirms card "
                 "delivery and reports readiness; off restores the older local cards"),
    # #1021: when the home coordinator may archive a closed/inactive topic.
    Control("project.archive_after", "Archive after", page_only=True,
            typed="<closed-hours> <inactive-days>", confirm=True,
            note="sets the quiet waiting times before a topic may be archived"),
    # #1070: the highest reasoning effort a coordinator may assign in this project.
    Control("project.effort_max", "Max effort", page_only=True,
            typed="<low|medium|high|xhigh|max> | clear", confirm=True,
            note="caps per-assignment reasoning effort for this project; clear caps at "
                 "each bot's current effort"),
    # #984: the admin's rules (up to 2,000 characters), loaded word for word in home.
    Control("project.rules", "Rules", page_only=True, typed="<text> | clear",
            note="sets the admin's rules for this project, loaded word for word in home"),
    # #984: the shared project memory and its last five versions.
    Control("project.memory", "Project memory", page_only=True,
            typed="show [version] | restore <version> | reject <id> ...",
            note="shows the shared project memory, restores a saved version, or rejects "
                 "named lesson candidates"),
    # #991: admin timed schedules; the desk Schedules panel and `/schedule` write the same
    # CONTROL line. Pause/offline and daily schedules ask for a second tap (policy-level,
    # because it depends on the value), so the table's own `confirm` stays false.
    Control("schedule.add", "Add schedule", page_only=True,
            typed="pause|resume|offline <target|*> daily HH:MM|once UTC [until ...] "
                  "[max_runs N]"),
    Control("schedule.cancel", "Cancel schedule", page_only=True, typed="schedule id"),
    # #674/#1025: the approval card's own button. Its target is the card key, one tap starts
    # a 15 second Undo window and records the same governance entry `/approve` writes for the
    # exact commit the card binds once the window ends.
    Control("approval", "approve this commit", card_only=True,
            note="records the admin's approval for the commit on that card after 15 seconds"),
    # #758: the other half of the card's decision pair -- close it without approving.
    Control("approval_dismiss", "dismiss this approval request", card_only=True,
            note="closes the card without approving it"),
    # #1025: take back a one-tap approval before its Undo window ends.
    Control("approval_undo", "undo this approval", card_only=True,
            note="cancels the pending approval before it takes effect"),
)

_CONTROLS = {control.action: control for control in CONTROLS}


#: Older/alternative spellings accepted when reading a control by name.
_CONTROL_ALIASES = {
    "project.monitoring": "project.monitor",
    "bot.monitor_turns_per_hour": "bot.monitor_turns",
}


def control(action: str) -> Optional[Control]:
    name = str(action)
    return _CONTROLS.get(_CONTROL_ALIASES.get(name, name))


def reports() -> Tuple[str, ...]:
    """The controls that only answer a question: pressing one changes nothing."""
    return tuple(row.action for row in CONTROLS if row.report)


def needs_confirm(action: str) -> bool:
    """Whether a press of *action* must be confirmed. Unknown actions are never run."""
    found = control(action)
    return bool(found and found.confirm)

def typed(action: str) -> str:
    """The prompt a page shows for a control whose value is typed, and ``""`` for the others."""
    found = control(action)
    return str(found.typed) if found else ""


#: The per-turn settings the dashboard's one form carries (#451), in the order it draws them:
#: the key a setting is stored under and the command that sets it. These are the adapter
#: knobs a *turn* takes a flag for (``config.EFFORT_FLAGS`` and ``config.MODEL_TYPES``);
#: everything else in ``adapter`` (cwd, command, permissions, timeout) is read when the CLI
#: is launched, not per turn, so a dashboard that offered it would be lying about when it
#: takes effect -- see docs/telegram/COMMANDS.md.
SETTING_ACTIONS: Tuple[Tuple[str, str], ...] = (("model", "bot.model"),
                                                ("effort", "bot.effort"),
                                                ("max_parallel_turns", "bot.parallel"),
                                                ("monitor_turns_per_hour", "bot.monitor_turns"),
                                                ("adopt_max_age_hours", "bot.adopt_max_age_hours"),
                                                ("unreachable_checks", "bot.unreachable_checks"),
                                                ("max_age_days", "bot.max_age_days"),
                                                ("max_lifetime_wakes", "bot.max_lifetime_wakes"),
                                                ("scratch_days", "bot.scratch_days"),
                                                ("stall_seconds", "bot.stall_seconds"),
                                                ("claude_reviews", "bot.claude_reviews"),
                                                ("review_model", "bot.review_model"),
                                                ("review_effort", "bot.review_effort"),
                                                ("review_timeout_seconds",
                                                 "bot.review_timeout_seconds"))

SETTING_KEYS: Tuple[str, ...] = tuple(key for key, _ in SETTING_ACTIONS)

#: What separates two ``key=value`` pairs in one press's value (#451): ``model=opus;effort=high``.
SETTINGS_SEPARATOR = ";"


def setting_action(key: str) -> str:
    """The control one setting is set through, or ``""`` for a key this build has not."""
    for name, action in SETTING_ACTIONS:
        if name == str(key):
            return action
    return ""


def settings_value(pairs: Iterable[Tuple[str, str]]) -> str:
    """``[("model", "opus")]`` -> ``model=opus``: the value one Apply carries."""
    return SETTINGS_SEPARATOR.join(f"{str(key)}={str(value)}" for key, value in pairs
                                  if str(value))


def parse_settings(value: str) -> List[Tuple[str, str]]:
    """``model=opus;effort=high`` -> ``[("model", "opus"), ("effort", "high")]`` (#451).

    Only what a form sent: a pair with no ``=`` or with nothing after it is not a setting and
    is dropped rather than guessed at. A key this build does not know is kept, so the answer
    can name it back instead of pretending the field was never sent.
    """
    out: List[Tuple[str, str]] = []
    for part in str(value or "").split(SETTINGS_SEPARATOR):
        key, sep, wanted = part.partition("=")
        key, wanted = key.strip(), wanted.strip()
        if not sep or not key or not wanted:
            continue
        out.append((key, wanted))
    return out


#: The controls that can only ever be answered by **this bot** -- its CLI allowlist and its
#: memory file. A press for another bot would answer about the wrong one (a report describes
#: the bot that answers) or empty the wrong file, so the page draws them on this bot's own card
#: only, and the transport refuses the press however it arrives (review, #345).
#:
#: Model and effort were here too until #373: a pick for a peer is now *forwarded* to that bot,
#: which applies it under its own rules -- see :data:`REMOTE_PICKS`.
SELF_ONLY: Tuple[str, ...] = ("bot.cli", "bot.memory")


def self_only(action: str) -> bool:
    """Whether *action* only makes sense on the bot it lands on, never addressed to a peer."""
    return str(action) in SELF_ONLY


def names_self(target: str, alias: str) -> bool:
    """Whether a press's *target* names the bot it lands on (or nobody at all)."""
    who = str(target or "").strip().lstrip("@").lower()
    return who in ("", "self", str(alias or "").strip().lower())


def peer_self_only(action: str, target: str, alias: str) -> str:
    """The words refusing a self-only press that names a peer, or ``""`` when it may run (#351).

    One place says it, because two do: the press *policy* refuses it before a confirm code is
    minted (#351 -- a bare ``ctl:bot.memory:<peer>`` used to reach the second tap and be refused
    only there, so the page was handed a code for something that could never run), and the
    transport refuses it again where it runs, for a code that was minted before this rule.
    """
    if not self_only(action) or not str(target or "").strip() or names_self(target, alias):
        return ""
    found = control(action)
    label = found.label if found else action
    return (f"{label} is {alias}'s own: a press for {target} would change the bot that "
            f"answers, not that one")


#: The controls the page may aim at **another bot**: its model and its reasoning effort (#373).
#: The press does not change anything where it lands -- it travels as one ``CONTROL`` note
#: naming that bot and the value, and only that bot applies it, through its own ``/model`` and
#: ``/reasoning`` rules (its adapter's allowed list, its own per-topic scope). So the answer
#: says *sent*, and the bot's card shows the new value only once its own beat reports it: a
#: forward is not a setting, and a page that claimed otherwise would be guessing.
REMOTE_PICKS: Tuple[str, ...] = ("bot.model", "bot.effort", "bot.parallel",
                                    "bot.monitor_turns",
                                    "bot.adopt_max_age_hours", "bot.unreachable_checks",
                                    "bot.max_age_days", "bot.max_lifetime_wakes",
                                    "bot.scratch_days", "bot.stall_seconds",
                                    "bot.claude_reviews", "bot.review_model",
                                    "bot.review_effort", "bot.review_timeout_seconds",
                                    "bot.settings")


def remote_pick(action: str) -> bool:
    """Whether *action* may be forwarded to the bot it names (#373)."""
    return str(action) in REMOTE_PICKS


def page_actions() -> Tuple[str, ...]:
    """Every control this module's own table offers on the page, in table order (#345).

    The page draws what is here, so a control that is added to :data:`CONTROLS` and forgotten
    nowhere else is a button; what keeps the *commands* in step is :data:`MENU_COVERAGE`.
    """
    return tuple(row.action for row in CONTROLS if not row.card_only)


# ------------------------------------------------------------------------------------
# Every admin command, and where it lives on the page (#345)
# ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Coverage:
    """One entry of ``commands.MENU_COMMANDS``, and what the page does with it.

    Either it is a page control (:attr:`actions`), or a panel answers it (``view``), or it is
    deliberately left to the chat and :attr:`why` says so in words. A row with none of the
    three is a gap, and :func:`menu_gaps` names it, so the suite fails rather than a command
    quietly disappearing from the control centre.
    """

    command: str
    actions: Tuple[str, ...] = ()
    view: str = ""
    why: str = ""


#: The whole menu, mapped. One table, read by one test: the page and the chat commands stay in
#: step because a command the bots take and the page does not offer has to be written *down*
#: here, with its reason, next to the ones that became buttons.
MENU_COVERAGE: Tuple[Coverage, ...] = (
    # The read commands: a panel of the page is their answer (slice 3, #344). /ping is the
    # pulse age on every bot card, which is what "is it there" asks.
    Coverage("help", why=(
        "answered in chat from the packaged user guide; the dashboard has no separate "
        "help form")),
    Coverage("status", view="swarm"),
    Coverage("usage", view="usage"),
    Coverage("swarm", view="swarm"),
    Coverage("round", view="round"),
    Coverage("owed", view="round"),
    Coverage("drift", view="drift"),
    Coverage("state", view="state"),
    Coverage("topics", view="topics"),
    Coverage("ping", view="swarm"),
    # The admin commands: one control each, so a press and a typed command meet the same
    # policy -- admin only, a second tap for anything that stops or changes, one CONTROL line.
    Coverage("model", actions=("bot.model",)),
    Coverage("reasoning", actions=("bot.effort",)),
    Coverage("parallel", actions=("bot.parallel",)),
    Coverage("monitor_turns", actions=("bot.monitor_turns",)),
    Coverage("adopt_max_age_hours", actions=("bot.adopt_max_age_hours",)),
    Coverage("unreachable_checks", actions=("bot.unreachable_checks",)),
    Coverage("max_age_days", actions=("bot.max_age_days",)),
    Coverage("max_lifetime_wakes", actions=("bot.max_lifetime_wakes",)),
    Coverage("scratch_days", actions=("bot.scratch_days",)),
    Coverage("stall_seconds", actions=("bot.stall_seconds",)),
    Coverage("claude_reviews", actions=("bot.claude_reviews", "bot.review_model",
                                        "bot.review_effort",
                                        "bot.review_timeout_seconds")),
    Coverage("memory", actions=("bot.memory",)),
    Coverage("role", actions=("swarm.role",)),
    Coverage("stop", actions=("bot.stop_turn",)),
    Coverage("pause", actions=("bot.pause",)),
    Coverage("resume", actions=("bot.resume",)),
    Coverage("hold", actions=("swarm.hold",)),
    Coverage("release", actions=("swarm.release",)),
    Coverage("cli", actions=("bot.cli",)),
    Coverage("cleanup", actions=("swarm.cleanup",)),
    Coverage("admit", actions=("swarm.admit",)),
    Coverage("remove", actions=("swarm.remove",)),
    Coverage("sync", actions=("swarm.sync",)),
    # And the one that is deliberately *not* a control.
    Coverage("topic", actions=("topic.new",), why=(
        "/topic new opens a topic through the page's New topic button. /topic link "
        "is /project bind; /topic #N binds items and /topic assign|unassign changes "
        "agents and roles in the topic they are "
        "typed in, and the page never publishes a topic's thread id -- the one identifier "
        "a record may not carry -- so those stay commands typed inside that topic; the "
        "Topics panel marks a role that differs from its project.")),
    Coverage("approve", why=(
        "the card's Approve button is the request (#674): it names the PR and binds the "
        "exact commit, and one tap starts a 15 second Undo window before the same entry "
        "`/approve` writes is recorded (#1025). The card also asks for Dismiss; its View PR "
        "link only opens the PR for inspection. The card is posted in the bot's topic, not "
        "on this page, so the controls are card-only; `/approve` stays typed for scripting "
        "and when no button can be delivered.")),
    Coverage("project", actions=("project.rules", "project.memory",
                                 "project.effort_max", "project.clean_names",
                                 "project.placement_guard", "project.home_placement",
                                 "project.speaker_icons", "project.approval_queue"), why=(
        "/project new/bind/unbind act on the Telegram topic they are typed in (a dashboard "
        "page never carries raw topic thread ids), and new/remove/import manage swarm-wide "
        "project records in the state store; rules and project memory are the Rules and "
        "Project memory controls on each project card.")),
    Coverage("price", why=(
        "the price book is edited from chat in slice 6.4; its rows, windows and source check "
        "reach the page with the Turns & costs panel in Phase 7 (#545).")),
    Coverage("account", why=(
        "billing accounts and plan fees are edited from chat in slice 6.4; their controls "
        "reach the page with the Turns & costs panel in Phase 7 (#545).")),
    Coverage("inbox", why=(
        "/inbox bind acts on the Telegram topic it is typed in (#950).")),
    Coverage("schedule", actions=("schedule.add", "schedule.cancel")),
)

_COVERAGE: Dict[str, Coverage] = {row.command: row for row in MENU_COVERAGE}


def coverage(command: str) -> Optional[Coverage]:
    """The page's answer for one menu command, or None when the table does not mention it."""
    return _COVERAGE.get(str(command))


def is_admin_command(description: str) -> bool:
    """Whether a menu line describes an admin-only command: the menu says so in one word."""
    return str(description).strip().lower().startswith("admin:")


def menu_gaps(commands: Iterable[str]) -> List[str]:
    """The menu entries with no control, no panel and no reason: empty when the table is whole.

    A read-only command is covered by the panel that answers it, so ``view`` counts. Stale
    rows (a command the menu no longer lists) are reported by :func:`stale_coverage`.
    """
    gaps: List[str] = []
    for name in commands:
        row = _COVERAGE.get(str(name))
        if row is None or not (row.actions or row.view or row.why):
            gaps.append(str(name))
    return gaps


def admin_gaps(menu: Iterable[Tuple[str, str]]) -> List[str]:
    """The admin-only menu entries that are neither a control nor a written exclusion.

    A read panel does not count here: a command only the admin may use has to be pressable
    from the page, or say in words why it is not (#345).
    """
    gaps: List[str] = []
    for name, description in menu:
        if not is_admin_command(description):
            continue
        row = _COVERAGE.get(str(name))
        if row is None or not (row.actions or row.why):
            gaps.append(str(name))
    return gaps


def stale_coverage(commands: Iterable[str]) -> List[str]:
    """The table's rows for commands the menu no longer has: they would hide a renaming."""
    listed = {str(name) for name in commands}
    return [row.command for row in MENU_COVERAGE if row.command not in listed]


#: How many buttons fit on one row of the keyboard.
PER_ROW = 3


def keyboard(actions: Iterable[str]) -> List[List[Dict[str, str]]]:
    """The keyboard under the message: one button per action, three to a row.

    Only actions the caller can actually carry out are offered, so a button that exists is a
    button that works. Plain dicts, which is what aiogram's ``InlineKeyboardMarkup`` takes --
    and what a test can read without importing aiogram.
    """
    from swarmly.telegram.control_press import callback_data
    buttons = []
    for action in actions:
        found = control(action)
        if found is None or found.page_only or found.card_only:
            continue      # a form for the page, or a card's own button (#451, #674)
        buttons.append({"text": found.label, "callback_data": callback_data(action)})
    return [buttons[index:index + PER_ROW] for index in range(0, len(buttons), PER_ROW)]


#: The controls that take a **picked value**: pressing one with no value offers the choices,
#: pressing one with a value sets it after the second tap (#153). The list is short on purpose
#: -- a control joins it when its choices can actually be read in code, with no model turn.
PICKERS: Tuple[str, ...] = ("bot.model", "bot.effort", "bot.parallel",
                           "bot.monitor_turns",
                           "bot.adopt_max_age_hours", "bot.unreachable_checks",
                           "bot.max_age_days", "bot.max_lifetime_wakes",
                           "bot.scratch_days", "bot.stall_seconds",
                           "swarm.role", "swarm.lease")


def is_picker(action: str) -> bool:
    """Whether a control takes a value from a list rather than being a plain button."""
    return str(action) in PICKERS


def picker(action: str, choices: Iterable[Tuple[str, str]],
           target: str = "", as_target: bool = False) -> List[List[Dict[str, str]]]:
    """The keyboard that carries a picked value: one button per choice, three to a row.

    The value rides the button's own callback data (``ctl:<action>:<target>:<value>``), not a
    conversation state, so a press made after a restart still means what it said, and nothing
    is kept on disk. ``choices`` are ``(label, value)`` pairs read from a live list.
    """
    from swarmly.telegram.control_press import MAX_VALUE_CHARS, callback_data
    buttons = []
    for label, value in choices:
        value = str(value)[:MAX_VALUE_CHARS]
        # ``as_target`` is for the controls that need *two* values (reassign a role: which bot,
        # then which role): the first choice goes in the target slot, and the second press
        # fills the value next to it, so the whole pick still arrives in one callback (#153).
        buttons.append({"text": str(label),
                        "callback_data": (callback_data(action, value)
                                          if as_target else
                                          callback_data(action, target, value))})
    return [buttons[index:index + PER_ROW] for index in range(0, len(buttons), PER_ROW)]


def picker_text(action: str, alias: str = "", target: str = "") -> str:
    """What a picker asks, in words -- a fixed line, so asking costs no model turn.

    It names the bot the press will *change*: the target of a two-value pick when there is one,
    and otherwise this bot. The role pick's first step changes nobody yet, so it must not name
    itself there -- a list of bots under "Reassign role for Hermes" reads as if Hermes were
    already chosen (review, #153).
    """
    found = control(action)
    label = found.label if found else action
    target = str(target or "").strip()
    if target:
        return (f"{label} for {target}: pick one below. "
                "Nothing changes until you tap again to confirm.")
    if action == "swarm.role":
        return f"{label}: which bot? pick one below, then its role."
    if action == "swarm.lease":
        # The hand-over names the *new* holder; nothing is given away until it is confirmed.
        return (f"{label}: which bot should coordinate? Nothing moves until you tap again "
                "to confirm.")
    who = f" for {alias}" if alias else ""
    return f"{label}{who}: pick one below. Nothing changes until you tap again to confirm."


def confirm_keyboard(action: str, code: str, value: str = "") -> List[List[Dict[str, str]]]:
    """The second tap, as a button: the only thing that can send ``ctl:confirm:<code>`` back.

    A confirmation the presser cannot deliver is not a confirmation. The words under a pick
    say "tap again", so the tap has to exist as a button whose data carries the minted code --
    pressing the *first* button again only mints a new one (review, #153).
    """
    from swarmly.telegram.control_press import confirm_data
    found = control(action)
    label = found.label if found else action
    said = f"Confirm {label}"
    if value:
        said += f" → {str(value)[:24]}"
    return [[{"text": said[:48], "callback_data": confirm_data(code)}]]


def available(*prefixes: str) -> List[Control]:
    """The controls under one message: by prefix (``bot`` for per-bot, ``swarm``, ``item``)."""
    wanted = tuple(prefixes) or ("bot", "swarm", "item")
    return [row for row in CONTROLS if row.action.split(".", 1)[0] in wanted]


# ------------------------------------------------------------------------------------
# Reading the records
# ------------------------------------------------------------------------------------


def _num(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


def _dur(seconds: Any) -> str:
    seconds = max(0.0, _num(seconds))
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 90 * 60:
        return f"{seconds / 60:.0f}m"
    if seconds < 48 * 3600:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def _count(value: Optional[float]) -> str:
    """A token count for a dashboard: short, and never a made-up zero."""
    if value is None:
        return "?"
    value = _num(value)
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return f"{value:.0f}"


def _cost(value: Any, known: Any = None, turns: Any = None) -> str:
    """Today's cost for a card: ``$22.33``, or ``?`` when the runtime never said."""
    if value is None:
        return "?"
    text = f"${_num(value):.2f}"
    if _partial(known, turns):
        text += f" ({int(_num(known))}/{int(_num(turns))})"
    return text


def _partial(known: Any, turns: Any) -> bool:
    """Whether a total is short of the turns it covers: it then says how short (#125)."""
    turns, known = int(_num(turns)), int(_num(known))
    return bool(turns and known < turns)


def _token_cell(usage: Optional[Mapping[str, Any]]) -> str:
    """A bot's tokens today: ``19.0M``, or ``900/?`` when one direction was not reported.

    The one-direction form is always ``<in>/<out>``, never ``<out>+<in>``: a cell stays the
    same shape whichever side is missing, so it is read the same way twice (review, #254).
    """
    if not usage or (usage.get("tokens_in") is None and usage.get("tokens_out") is None):
        return "?"
    tokens_in, tokens_out = usage.get("tokens_in"), usage.get("tokens_out")
    if tokens_in is None or tokens_out is None:
        # One direction was reported: showing it is the point, and the ``?`` beside it keeps
        # the cell from reading as a whole total (#125).
        return f"{_count(tokens_in)}/{_count(tokens_out)}"
    text = _count(_num(tokens_in) + _num(tokens_out))
    known = min(_num(usage.get("tokens_in_known")), _num(usage.get("tokens_out_known")))
    if _partial(known, usage.get("turns")):
        text += f" ({int(known)}/{int(_num(usage.get('turns')))})"
    return text


# ------------------------------------------------------------------------------------
# Alerts
# ------------------------------------------------------------------------------------


def alerts(*, now: Optional[float] = None, snapshots: Sequence[Snapshot] = (),
           round_state: Any = None,
           usage: Optional[Mapping[str, Mapping[str, Any]]] = None) -> List[str]:
    """What a reader must see first, worst first. One line each, ids never included."""
    moment = time.time() if now is None else float(now)
    usage = usage or {}
    found: List[Tuple[int, str]] = []
    for row in sorted(snapshots, key=lambda snap: str(snap.alias).lower()):
        alias = row.alias
        if row.state == DOWN:
            found.append((0, f"DOWN {alias}: reported down by a peer"))
            continue
        if row.is_stale(moment):
            found.append((0, f"DOWN {alias}: no beat for {_dur(row.age(moment))}"
                             f" (last {row.state} for {_dur(moment - row.since)})"
                          if row.since else f"DOWN {alias}: no beat for {_dur(row.age(moment))}"))
            continue
        if row.state == STUCK:
            over = f"{_dur(row.turn_elapsed)} over {_dur(row.turn_timeout)}" \
                if row.turn_timeout else f"turn {_dur(row.turn_elapsed)}"
            found.append((1, f"STUCK {alias}: {over}"))
        elif row.state == FROZEN:
            found.append((1, f"FROZEN {alias}: quota out, frozen {_dur(moment - row.since)}"))
        elif row.state == PAUSED:
            found.append((3, f"PAUSED {alias}: {_dur(moment - row.since)}"))
        elif row.state == BUSY and row.turn_timeout and row.turn_elapsed > row.turn_timeout:
            found.append((1, f"OVER LIMIT {alias}: turn {_dur(row.turn_elapsed)}"
                             f"/{_dur(row.turn_timeout)}"))
        mine = usage.get(alias) or {}
        if mine.get("quota_left") is not None and _num(mine.get("quota_left")) <= 0:
            when = ("resets " + time.strftime("%H:%MZ", time.gmtime(
                _num(mine.get("quota_resets_at"))))) if mine.get("quota_resets_at") else ""
            found.append((1, f"QUOTA {alias}: none left{' ' + when if when else ''}"))
    for key, item in _items(round_state):
        if item.get("waits_on"):
            found.append((2, f"HANDOFF #{key}: waits on {item.get('waits_on')}"))
    for blocker in list(getattr(round_state, "blockers", ()) or ()):
        found.append((2, f"BLOCKED round: {blocker}"))
    found.sort(key=lambda pair: (pair[0], pair[1]))
    seen: List[str] = []
    for _, line in found:
        if line not in seen:
            seen.append(line)
    return [f"! {line}" for line in seen]


# ------------------------------------------------------------------------------------
# The header, the round board and the bot lines
# ------------------------------------------------------------------------------------


def header(*, now: Optional[float] = None, round_state: Any = None,
           usage: Optional[Mapping[str, Any]] = None) -> str:
    """``SWARM · round=5 · items=6/9 · today 12 turns · 19.0M tok · $22.33 · refreshed 12:04Z``"""
    moment = time.time() if now is None else float(now)
    parts = [MARKER]
    round_name = str(getattr(round_state, "round", "") or "")
    status = str(getattr(round_state, "status", "") or "")
    items = _items(round_state)
    if round_name:
        parts.append(f"round={round_name}")
    if status and status != "ok":
        # Missing is not empty (#86): an unreadable round is never "no open items".
        parts.append(f"state={status}")
    elif items:
        done = sum(1 for _, item in items
                   if str(item.get("state") or "").lower() in ("merged", "closed", "done"))
        parts.append(f"items={done}/{len(items)}")
    parts.append(_spend(usage))
    parts.append("refreshed " + time.strftime("%H:%MZ", time.gmtime(moment)))
    return " · ".join(parts)


def _spend(usage: Optional[Mapping[str, Any]]) -> str:
    """The swarm's today, in one phrase: turns, tokens and cost, each ``?`` when unreported."""
    usage = usage or {}
    turns = usage.get("turns")
    turns_text = "?" if turns is None else str(int(_num(turns)))
    return (f"today {turns_text} turns · {_token_cell(usage)} tok"
            f" · {_cost(usage.get('cost_usd'), usage.get('cost_known'), turns)}")


def lease_line(*, now: Optional[float] = None, coordinator: str = "",
               lease: Optional[Snapshot] = None) -> str:
    """``lease: Claude · term=4 · 10m left`` -- who coordinates, and how long that holds."""
    moment = time.time() if now is None else float(now)
    holder = str(coordinator or getattr(lease, "alias", "") or "").strip()
    if not holder:
        return "lease: ?"
    term = int(_num(getattr(lease, "term", 0)))
    parts = [f"lease: {holder}", f"term={term or '?'}"]
    ends = _num(getattr(lease, "lease_ends", 0.0))
    if ends > moment:
        parts.append(f"{_dur(ends - moment)} left")
    return " · ".join(parts)


def _items(round_state: Any) -> List[Tuple[str, Dict[str, Any]]]:
    """The round's items in its own order, read by name so unknown keys never leak."""
    items = getattr(round_state, "items", None)
    if not isinstance(items, dict):
        return []
    order = [str(key) for key in (getattr(round_state, "order", None) or ())]
    keys = [key for key in order if key in items]
    keys += sorted(str(key) for key in items if str(key) not in keys)
    out: List[Tuple[str, Dict[str, Any]]] = []
    for key in keys:
        raw = items.get(key)
        if not isinstance(raw, dict):
            continue
        clean: Dict[str, Any] = {"state": str(raw.get("state") or "")}
        for name in ("owner", "waits_on", "ci", "note"):
            clean[name] = str(raw.get(name) or "")
        for name in ("issue", "pr"):
            value = raw.get(name)
            clean[name] = value if isinstance(value, int) and not isinstance(value, bool) else 0
        head = str(raw.get("head") or "")
        clean["head"] = head[:7]
        for kind in ("review", "qa"):
            verdict = raw.get(kind)
            clean[kind] = ""
            if isinstance(verdict, dict):
                text = str(verdict.get("verdict") or "")
                # A verdict is bound to a head (#86): one on another SHA is not a verdict.
                if text and str(verdict.get("sha") or "").lower() in ("", head.lower()):
                    clean[kind] = text
        out.append((key, clean))
    return out


def can_merge(item: Mapping[str, Any]) -> Tuple[bool, str]:
    """``(ready, why not)`` for one round-board row: CI, both verdicts, one head."""
    if str(item.get("state") or "").lower() in ("merged", "closed", "done"):
        return False, "merged"
    if not item.get("pr"):
        return False, "no PR"
    if not item.get("head"):
        return False, "no head"
    ci = str(item.get("ci") or "")
    if ci.lower() not in ("pass", "green", "ok", "7/7") and not ci.startswith("7/"):
        return False, f"ci {ci or 'unknown'}"
    review = str(item.get("review") or "")
    if review.lower() not in ("merge", "pass", "approved"):
        return False, f"review {review or 'open'}"
    qa = str(item.get("qa") or "")
    if qa.lower() not in ("pass", "passed", "ok"):
        return False, f"qa {qa or 'open'}"
    return True, ""


def board(round_state: Any) -> List[str]:
    """One line per item: owner, PR, head, CI, the two verdicts, and whether it can merge."""
    lines: List[str] = []
    for key, item in _items(round_state):
        parts = [f"#{key}"]
        if item.get("owner"):
            parts.append(str(item["owner"]))
        if item.get("pr"):
            parts.append(f"PR#{item['pr']}")
        if item.get("head"):
            parts.append(str(item["head"]))
        parts.append(f"ci={item['ci'] or 'unknown'}")
        parts.append(f"review={item['review'] or 'open'}")
        parts.append(f"qa={item['qa'] or 'open'}")
        if item.get("waits_on"):
            parts.append(f"waits={item['waits_on']}")
        ready, why = can_merge(item)
        parts.append("ready" if ready else f"blocked: {why}")
        lines.append(" ".join(parts))
    return lines


def bot_row(row: Snapshot, *, now: float, usage: Optional[Mapping[str, Any]] = None,
            role: str = "") -> str:
    """One fixed row: icon, alias, role, what it is doing, model/effort, turns, tokens, cost.

    The order never varies, so a reader learns where to look once (#241). A number the
    runtime did not report is ``?``, in the row as everywhere else: a made-up ``0`` would read
    as a bot that spent nothing, which is a different fact from one that said nothing.
    """
    moment = float(now)
    # A bot that stopped beating is DOWN however it last described itself (#124): its own
    # record cannot say it died, so the age of the record says it instead.
    state = DOWN if (row.state == DOWN or row.is_stale(moment)) else row.state
    since = _num(getattr(row, "since", 0.0))
    if state == DOWN:
        took = _dur(row.age(moment)) if row.at else "?"
        activity = f"{_WORDS[state]} {took}"
    elif since and since <= moment:
        activity = f"{_words(state)} {_dur(moment - since)}"
    else:
        activity = f"{_words(state)} ?"
    model = str(getattr(row, "model", "") or "").strip() or "?"
    effort = str(getattr(row, "effort", "") or "").strip()
    usage = usage or {}
    turns = usage.get("turns")
    return " · ".join([
        f"{_icon(state)} {row.alias}",
        str(role or "").strip() or "?",
        activity,
        f"{model}/{effort}" if effort else model,
        "? turns" if turns is None else f"{int(_num(turns))} turns",
        f"{_token_cell(usage)} tok",
        _cost(usage.get("cost_usd"), usage.get("cost_known"), turns),
    ])


def _icon(state: str) -> str:
    return _ICONS.get(state, "?")


def _words(state: str) -> str:
    return _WORDS.get(state, "?")


def bot_lines(*, now: Optional[float] = None, snapshots: Sequence[Snapshot] = (),
              usage: Optional[Mapping[str, Mapping[str, Any]]] = None,
              roles: Optional[Mapping[str, str]] = None) -> List[str]:
    """One row per bot, the newest record for each, in alias order: a fixed card (#241)."""
    moment = time.time() if now is None else float(now)
    usage = usage or {}
    roles = roles or {}
    newest: Dict[str, Snapshot] = {}
    for row in snapshots:
        key = str(row.alias).strip().lower()
        if key not in newest or row.at >= newest[key].at:
            newest[key] = row
    lines: List[str] = []
    for key in sorted(newest):
        row = newest[key]
        mine = usage.get(row.alias) or {}
        role = roles.get(row.alias) or roles.get(key) or ""
        lines.append(bot_row(row, now=moment, usage=mine, role=role))
    return lines


# ------------------------------------------------------------------------------------
# The message
# ------------------------------------------------------------------------------------


def _fit(sections: Mapping[str, Sequence[str]], order: Iterable[str],
         limit: int) -> Tuple[Dict[str, List[str]], int]:
    """Take whole lines in priority order until the message is full. Returns (kept, dropped)."""
    kept: Dict[str, List[str]] = {}
    used = 0
    dropped = 0
    for name in order:
        lines = list(sections.get(name) or ())
        if not lines:
            continue
        room: List[str] = []
        for index, line in enumerate(lines):
            # A newline inside a section, and a blank line before a section that follows one.
            cost = len(line) + (1 if room else (2 if kept else 0))
            if used + cost > limit:
                dropped += len(lines) - index
                break
            room.append(line)
            used += cost
        if room:
            kept[name] = room
    return kept, dropped


def _join(kept: Mapping[str, Sequence[str]], order: Iterable[str]) -> str:
    return "\n\n".join("\n".join(kept[name]) for name in order if kept.get(name))


def _render(kept: Dict[str, List[str]], dropped: int, limit: int) -> str:
    """The sections in reading order, plus how many lines did not fit (#117, #241).

    ``dropped`` is what ``_fit`` could not place. Making room for the note itself hides
    further lines, and those are counted too: a "3 more hidden" that is really six is the
    kind of number this module exists not to print (review, #254).
    """
    if not dropped:
        return _join(kept, _SHOW)
    hidden = dropped
    while True:
        note = f"... {hidden} more line(s) hidden; detail is one button away"
        text = _join(kept, _SHOW)
        if text and len(text) + 1 + len(note) <= limit:
            return text + "\n" + note
        # Make room for the note by dropping the least important line still drawn: the round
        # board first, then the lease, then a bot row -- an alert is the last thing to go.
        for name in ("board", "lease", "bots"):
            rows = kept.get(name) or []
            if rows:
                rows.pop()
                hidden += 1
                if not rows:
                    del kept[name]
                break
        else:
            # Only the header and the alerts are left and this limit cannot hold them. There
            # is no whole line left to drop that is not an alert, so the text keeps as many
            # whole lines as fit rather than returning the note alone: a clipped card still
            # says something, and a limit this small is a misconfiguration, not a reader's
            # day (review, #254).
            room = max(0, limit - 1 - len(note))
            whole = text[:room].rsplit("\n", 1)[0] if room else ""
            return (whole + "\n" + note) if whole else note[:limit]


def dashboard(*, now: Optional[float] = None, snapshots: Sequence[Snapshot] = (),
              round_state: Any = None, usage: Optional[Mapping[str, Mapping[str, Any]]] = None,
              coordinator: str = "", lease: Optional[Snapshot] = None,
              roles: Optional[Mapping[str, str]] = None,
              limit: int = MAX_CHARS) -> str:
    """The pinned card: a header, one row per bot, the lease, alerts, then round items.

    Anything that does not fit is dropped whole, the round board first and the alerts last:
    a bot that is down is worth more than a round-board row, and the compact view is one
    button away.
    """
    moment = time.time() if now is None else float(now)
    held = lease or _coordinator_snapshot(snapshots, coordinator)
    board_lines = board(round_state)
    sections = {
        "head": [header(now=moment, round_state=round_state, usage=_sum_usage(usage))],
        "alerts": alerts(now=moment, snapshots=snapshots, round_state=round_state,
                         usage=usage),
        "bots": bot_lines(now=moment, snapshots=snapshots, usage=usage, roles=roles),
        "lease": [lease_line(now=moment, coordinator=coordinator, lease=held)],
        "board": [f"round board ({len(board_lines)} items):"] + board_lines
        if board_lines else [],
    }
    kept, dropped = _fit(sections, _FILL, max(64, int(limit)))
    return _render(kept, dropped, max(64, int(limit)))


def _coordinator_snapshot(snapshots: Sequence[Snapshot],
                          coordinator: str) -> Optional[Snapshot]:
    """The coordinator's own snapshot: that is where the lease term and its expiry live (#83)."""
    if not coordinator:
        return None
    wanted = coordinator.strip().lower()
    mine = [row for row in snapshots if str(row.alias).strip().lower() == wanted]
    return max(mine, key=lambda row: row.at) if mine else None


def _sum_usage(usage: Optional[Mapping[str, Mapping[str, Any]]]) -> Optional[Dict[str, Any]]:
    """The swarm's own total: every bot's rows, with coverage summed the same way (#125)."""
    rows = [row for row in (usage or {}).values() if isinstance(row, Mapping)]
    if not rows:
        return None
    total: Dict[str, Any] = {"turns": 0, "tokens_in_known": 0, "tokens_out_known": 0,
                             "cost_known": 0}
    tokens_in: List[float] = []
    tokens_out: List[float] = []
    costs: List[float] = []
    for row in rows:
        total["turns"] += int(_num(row.get("turns")))
        total["tokens_in_known"] += int(_num(row.get("tokens_in_known")))
        total["tokens_out_known"] += int(_num(row.get("tokens_out_known")))
        total["cost_known"] += int(_num(row.get("cost_known")))
        if row.get("tokens_in") is not None:
            tokens_in.append(_num(row.get("tokens_in")))
        if row.get("tokens_out") is not None:
            tokens_out.append(_num(row.get("tokens_out")))
        if row.get("cost_usd") is not None:
            costs.append(_num(row.get("cost_usd")))
    total["tokens_in"] = sum(tokens_in) if tokens_in else None
    total["tokens_out"] = sum(tokens_out) if tokens_out else None
    total["cost_usd"] = round(sum(costs), 4) if costs else None
    return total
