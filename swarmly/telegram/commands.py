"""
Channel commands of the A2A Telegram channel protocol v1.1 (spec §6).

A peer cannot see whether another runtime is alive, cannot read channel history, and cannot ask
BotFather about Bot-to-Bot mode. These three commands answer what is answerable and label the
rest ``unknown`` — a diagnostics line that guesses is worse than one that admits a gap, because
the guess is what a peer debugs against.

Every line of a reply parses on its own, and replies stay inside the channel budget: they are
signalling, not reporting. ``/status`` answers with three lines (STATUS, WHERE, DIAG), and
``/where`` and ``/diag`` are other names for it.
"""

from __future__ import annotations

import datetime
import re
from typing import List, Optional, Tuple

#: ``/cmd`` or ``/cmd@username``, optionally with trailing arguments.
# A bot's own posts open with its "[Alias] " label, so a peer's /ping arrives as
# "[Codex] /ping@bot": the label is allowed before the command.
_COMMAND = re.compile(r"^\s*(?:\[[^\]\n]{1,40}\]\s*)?/(?P<cmd>[A-Za-z0-9_]+)"
                      r"(?:@(?P<target>[A-Za-z0-9_]+))?")

DIAG_COMMANDS = ("ping", "status", "diag", "where", "role")

#: The menu Telegram offers when someone types "/" (setMyCommands). Every transport registers
#: this list on start, replacing whatever an earlier program left on the same bot token
#: (live: one bot still offered another tool's /memory, /cron and /session). A group's menu
#: lists each command once per bot, so the rarer ones are left to docs/telegram/COMMANDS.md:
#: /where and /diag (other names for /status), /storetest, /link, /unlink, /phase, /wakes.
MENU_COMMANDS: Tuple[Tuple[str, str], ...] = (
    ("help", "Search the user guide: how to use the swarm (projects, topics, roles, commands)"),
    ("status", "This bot's state, peers, and where it runs"),
    ("usage", "What this bot spent today; add 'all' for the swarm"),
    ("price", "Admin: show or edit the price book (rows, windows, sources)"),
    ("account", "Admin: show or edit billing accounts and plan fees"),
    ("swarm", "The swarm: bus, coordinator and members"),
    ("round", "What the open round waits on"),
    ("owed", "What is owed right now: the open rows"),
    ("drift", "Rule violations this bot made, and its drift score"),
    ("state", "The shared state store as this bot sees it"),
    ("topics", "The topic registry: topics, their links, agents and sessions"),
    ("model", "Show or set the model for this topic"),
    ("reasoning", "Show or set the reasoning effort for this topic"),
    ("claude_reviews", "Show or set Claude reviews (on/off) and the reviewer model/effort"),
    ("parallel", "Admin: show or set max parallel turns"),
    ("monitor_turns", "Admin: show or set monitoring turns per hour"),
    ("adopt_max_age_hours", "Admin: show or set owed adoption max age in hours"),
    ("unreachable_checks", "Admin: show or set consecutive 404/unresolved checks to park"),
    ("max_age_days", "Admin: show or set owed row expiry in days"),
    ("max_lifetime_wakes", "Admin: show or set hard wake cap per owed row"),
    ("scratch_days", "Admin: show or set orphan scratch folder lifetime in days"),
    ("stall_seconds", "Admin: show or set adapter stall timeout in seconds"),
    ("memory", "Admin: show this bot's memory.md, or clear it"),
    ("role", "Show or set a bot's role"),
    ("ping", "Check that the bot answers"),
    ("stop", "Admin: stop this bot's running turn"),
    ("pause", "Admin: pause this bot"),
    ("resume", "Admin: resume a paused bot"),
    ("hold", "Admin: hold the swarm: answer, but start nothing"),
    ("release", "Admin: release a held swarm"),
    ("cli", "Admin: run a native CLI command, no tokens"),
    ("topic", "Admin: open a new topic, or pin these issues or PRs to this topic"),
    ("project", "Admin: list, new (with an optional URL), bind, enable/disable, assign "
                "roles, order, or import projects"),
    ("approve", "Admin: approve an issue (#N), or approve/revoke a PR head touching protected files"),
    ("inbox", "Admin: bind this topic as Admin inbox (or show it)"),
    ("schedule", "Admin: add, list or cancel timed bot schedules"),
    ("cleanup", "Admin: tidy finished topics"),
    ("admit", "Admin: admit a bot to the swarm"),
    ("remove", "Admin: remove a bot from the swarm"),
    ("sync", "Admin: resync the roster"),
)

#: Commands answered by the transport/membership that are intentionally omitted from the `/` menu.
HIDDEN_COMMANDS = frozenset({
    "diag", "effort", "bus", "where", "storetest", "link", "unlink", "phase", "wakes",
    "rotate", "unapprove", "instruct", "handover", "report",
})
EXTRA_KNOWN_COMMANDS = frozenset({"monitor", "monitor_turns_per_hour", "unquarantine"})
KNOWN_COMMANDS = (frozenset({name for name, _ in MENU_COMMANDS}) | HIDDEN_COMMANDS
                  | EXTRA_KNOWN_COMMANDS | frozenset(DIAG_COMMANDS))

#: A peer transport's built-in answer to one of those commands (or /model): machine traffic.
_COMMAND_REPLY = re.compile(r"^(?:@\w+[\s:,]*)*(?:\[[^\]\n]{1,40}\]\s*)?"
                            r"(?:(?:PONG|STATUS|DIAG|WHERE|ROLE|MODEL|SWARM)\s+\S"
                            # The /state, /storetest and /topics answers, by their exact shapes:
                            # a peer's "State store is wedged, Hermes ..." is still a hand-off.
                            r"|State store(?: \([^()\n]{1,40}\))?: "
                            r"(?:ready|not ready|off \(state\.backend|not started\.)"
                            r"|Store test \d+-[\w.-]{1,40}-[0-9a-f]{4}(?: started)?:"
                            r"|Topic registry(?: \(shadow\))?: the state store is not running"
                            r"|Topic registry: empty so far"
                            r"|Topic registry: no open topics\."
                            # #438: nothing matched the filters asked for (`/topics
                            # stage=review`), which is an answer, not a hand-off.
                            r"|Topic registry: no topic matches "
                            # A listing, by its first line (a topic or a count line), never a
                            # peer's "Topic registry: I pushed the phase 4 fix" (#435).
                            r"|Topic registry(?: \(shadow\))?:\n(?:[^\s]|\s{4})"
                            r"|Approved [A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+ head [0-9a-f]+"
                            r"|Revoked approval for [A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+"
                            r"|No approval was recorded for [A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+"
                            r"|No admin approvals recorded\."
                            r"|Admin approvals \(\d+\):"
                            r"|Swarmly user guide: "
                            r"|Projects \(\d+\):"
                            r"|No projects configured\."
                            r"|No projects in config\.yaml to import\."
                            r"|Project '[A-Za-z0-9_.-]+' (?:created|added|enabled|disabled|already exists)"
                            r"|(?:Bound|Unbound) topic -?\d+ (?:to|from) project "
                            r"|Topic -?\d+ (?:is already|was not) bound to project "
                            r"|Removed project '[A-Za-z0-9_.-]+'"
                            r"|No store record for project '[A-Za-z0-9_.-]+'"
                            r"|Unknown project '[A-Za-z0-9_.-]+'"
                            r"|Unknown role '[^']+'\. (?:Did you mean [A-Za-z0-9_-]+\? )?Roles: "
                            r"|Assigned [^\n]{1,80} to '[A-Za-z0-9_.-]+' as "
                            r"|Unassigned [^\n]{1,80} from '[A-Za-z0-9_.-]+'"
                            r"|Order for '[A-Za-z0-9_.-]+': "
                            r"|Cannot (?:add|create|assign|unassign|set the order) "
                            r"|Repository \S+ is already project "
                            r"|GitHub (?:answers 404 for|could not check) "
                            r"|Invalid (?:project name|project key|repo) "
                            r"|Imported \d+ project"
                            r"|All \d+ config\.yaml project"
                            r"|Usage: /project "
                            r"|⛔ only the admin can manage projects"
                            r"|only the admin can manage projects"
                            r"|Price book: \d+ account"
                            r"|Price row [A-Za-z0-9_./@*-]+:"
                            r"|Price row [A-Za-z0-9_./@*-]+ (?:saved|removed)\."
                            r"|Price: "
                            r"|Accounts \(\d+\):"
                            r"|Account [A-Za-z0-9_.-]+:"
                            r"|Account [A-Za-z0-9_.-]+ (?:saved|removed)\."
                            r"|Account: "
                            r"|Usage: /(?:price|account) "
                            r"|⛔ only the admin can edit accounts and prices"
                            r"|only the admin can edit accounts and prices"
                            r"|State store is (?:off|not ready)"
                            r"|Run /project (?:bind|unbind) "
                            r")")
# The /model, /reasoning and /parallel answers lead with the bot's alias ("Codex runs gpt-x here ...").
_SETTING_REPLY = re.compile(
    r"^(?:@\w+[\s:,]*)*(?:\[[^\]\n]{1,40}\])?[\w .-]{0,40}?"
    r"(?: (?:runs|reasons at|goes back to) [^\n]{1,60}? (?:here (?:\(|from the next turn)|parallel turn)"
    r"| (?:uses|goes back to) (?:adopt_max_age_hours|unreachable_checks|max_age_days|max_lifetime_wakes|monitor_turns_per_hour|scratch_days|stall_seconds)="
    r"| claude_reviews="
    r"|: claude reviews (?:on|off) from the next review"
    r"|: review (?:model|effort|timeout) (?:is|goes back to) "
    r"|: Claude reviews need a Claude adapter"
    r"| kept [^\n]{1,60}?: | cannot (?:switch models|set reasoning effort):"
    r"|: only the admin can (?:switch my model|set my reasoning effort|change (?:parallel turns|adopt_max_age_hours|unreachable_checks|max_age_days|max_lifetime_wakes|monitor_turns_per_hour|scratch_days|stall_seconds|claude_reviews))"
    r"|: /(?:model|reasoning|parallel|adopt_max_age_hours|unreachable_checks|max_age_days|max_lifetime_wakes|scratch_days|stall_seconds|monitor_turns|claude_reviews) takes)")


def is_command_reply(text: str) -> bool:
    """Whether ``text`` is a transport's built-in command answer (PONG, STATUS, ROLE, ...).
    Such answers go out as Telegram replies; the asking bot must not take them as a turn.
    The fixed speaker/severity prefix (#1098) is ignored; old formats still match."""
    from swarmly.telegram.speaker import strip_speaker_prefix
    text = strip_speaker_prefix((text or "").strip())
    return bool(_COMMAND_REPLY.match(text) or _SETTING_REPLY.match(text))


def parse_command(text: str) -> Optional[Tuple[str, Optional[str]]]:
    """Return ``(command, target_username)`` for ``/cmd`` and ``/cmd@bot``, else ``None``."""
    if not text:
        return None
    match = _COMMAND.match(text)
    if not match:
        return None
    return match.group("cmd").lower(), match.group("target")


def command_args(text: str, *, keep_handles: bool = False) -> List[str]:
    """The words after ``/cmd[@bot]`` (a sender's "[Alias]" banner is not one), without the
    @handles of other bots the message names.

    ``keep_handles`` is for the few commands where an ``@name`` *is* an argument rather than a
    bot the message names -- ``/owed close @Codex`` (bug #382): dropped there, the name came
    out empty and the command acted on every row.
    """
    match = _COMMAND.match(text or "")
    rest = (text or "")[match.end():] if match else ""
    words = rest.split()
    return words if keep_handles else [word for word in words if not word.startswith("@")]


def _utc(now: Optional[float] = None) -> str:
    moment = datetime.datetime.now(datetime.timezone.utc) if now is None \
        else datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean(value: Optional[object]) -> str:
    """Collapse whitespace so a reply stays one parseable line."""
    if value is None:
        return "unknown"
    text = " ".join(str(value).split())
    return text or "unknown"


def ping_reply(alias: str, state: str = "idle", now: Optional[float] = None) -> str:
    """Definitive liveness for the runtime behind the bot — not for the Telegram account."""
    return f"PONG {_clean(alias)} state={_clean(state)} t={_utc(now)}"


def status_reply(alias: str, task: str, result: str, blocker: str = "none") -> str:
    """One line: what it is doing, what it last produced, what is in the way."""
    return (f"STATUS {_clean(alias)} task={_clean(task)} "
            f"result={_clean(result)} blocker={_clean(blocker)}")


def diag_reply(alias: str, bot: str, node: str, transport: str,
               session: Optional[str], group: str, admin: Optional[bool], seen: int) -> str:
    """The facts a peer cannot otherwise discover.

    ``admin=None`` renders as ``admin=unknown``: group-admin rights cannot be observed from
    inside the process, and a guessed true/false would be worse than an admitted gap.
    ``b2b=unknown`` is permanent and correct for the Hermes side: Bot-to-Bot Communication Mode
    is a BotFather setting with no API. Peers must test delivery empirically instead of asking.
    """
    bot_name = _clean(bot)
    if not bot_name.startswith("@"):
        bot_name = "@" + bot_name
    admin_text = "unknown" if admin is None else ("true" if admin else "false")
    return (f"DIAG alias={_clean(alias)} bot={bot_name} node={_clean(node)} "
            f"transport={_clean(transport)} session={_clean(session)} group={_clean(group)} "
            f"admin={admin_text} b2b=unknown seen={int(seen)}")


def where_reply(alias: str, chat_id: int, thread_id: Optional[int],
                project: Optional[str] = None, repo: Optional[str] = None,
                workdir: Optional[str] = None,
                coordinator: Optional[str] = None) -> str:
    """Report the chat, topic id, bound project workspace and coordinator."""
    topic_str = str(thread_id) if thread_id is not None else "general"
    if project:
        parts = [
            f"chat={chat_id}",
            f"topic={topic_str}",
            f"project={_clean(project)}",
            f"repo={_clean(repo)}",
            f"workdir={_clean(workdir)}",
        ]
        if coordinator:
            parts.append(f"coordinator={_clean(coordinator)}")
        return f"WHERE {_clean(alias)} {' '.join(parts)}"
    line = f"WHERE {_clean(alias)} chat={chat_id} topic={topic_str} not bound: Telegram only"
    # #486: a topic with no project still works in a folder of its own above N=1, and that
    # folder is the thing a peer needs to know.
    if workdir:
        line += f" workdir={_clean(workdir)}"
    if coordinator:
        line += f" coordinator={_clean(coordinator)}"
    return line
