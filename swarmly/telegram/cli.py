"""
Command line entry point for the Telegram home channel.

    python -m swarmly.telegram.cli --config agents/hermes/config.yaml check
    python -m swarmly.telegram.cli --config agents/hermes/config.yaml whoami
    python -m swarmly.telegram.cli --config agents/hermes/config.yaml send "hello from Hermes"
    python -m swarmly.telegram.cli --config agents/hermes/config.yaml run

``check`` is the useful one before anything else: it validates the config, resolves the
identity and the adapter's CLI, and prints the exact command line the adapter will run.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, MutableMapping, Optional

from swarmly import __version__
from swarmly.logsetup import configure as configure_logging
from swarmly.telegram.channel import AgentChannel, TopicGone, peer_web_ports
from swarmly.telegram.config import AgentConfig, ConfigError
from swarmly.telegram.roles import MAX_INSTRUCTIONS_CHARS
from swarmly.telegram.sandbox import UNSANDBOXABLE_TYPES


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="swarmly-telegram", description="A2A Telegram home channel")
    parser.add_argument("--config", default="config.yaml",
                        help="path to this agent's config.yaml (default: ./config.yaml)")
    parser.add_argument("--verbose", "-v", action="store_true", help="debug logging on the console")
    parser.add_argument("--log-dir", help="where the rotating debug log goes (default: "
                                          "$A2A_LOG_DIR or ~/.a2a/logs; 'off' disables it)")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="write a starter config.yaml (and, with --bus-repo, "
                                       "an empty signing-key registry in the bus checkout)")
    init.add_argument("--alias", default="Hermes",
                      help="the name the swarm calls this agent (default Hermes)")
    init.add_argument("--adapter", default="hermes",
                      help="agent CLI to drive: hermes, codex, claude, antigravity, dsh, reasonix, "
                           "their *_thread variants, echo or custom (default hermes)")
    init.add_argument("--bus-repo", type=Path,
                      help="the git checkout whose .agents/inbox/ is this project's bus")
    init.add_argument("--bus-branch", default="agents-bus",
                      help="the branch bus mail is committed to (default agents-bus; checked "
                           "out at .agents/bus when the bus checkout is on another branch). "
                           "'' keeps the checkout's current branch")
    init.add_argument("--cwd", type=Path,
                      help="the agent's working directory (default: --bus-repo, else here)")
    init.add_argument("--role", help="this agent's role: coordinator, developer, reviewer, "
                                     "qa-tester, researcher, or a role file (docs/ROLES.md)")
    init.add_argument("--from", dest="from_config", type=Path, metavar="OLD_CONFIG",
                      help="copy an existing agent's config to the project at --bus-repo: "
                           "the bus, working folder and (with --home-channel) group change, "
                           "the bot, peers and settings stay")
    init.add_argument("--home-channel", metavar="GROUP",
                      help="the group's id (-100...) or a message link copied from it: written "
                           "into a new config, and with --from the group the config moves to")
    init.add_argument("--honeytokens", action="store_true",
                      help="turn on security.honeytokens in the new config: decoy secrets "
                           "are planted on the first run, and a turn that reads one stops "
                           "the bot (docs/HONEYTOKENS.md)")
    init.add_argument("--force", action="store_true", help="overwrite an existing config")

    check = sub.add_parser("check", help="validate the config, resolve the adapter CLI, ask "
                                         "Telegram whether the bot is in the group, and print "
                                         "what the agent will do")
    check.add_argument("--offline", action="store_true",
                       help="skip the Telegram calls (token and group membership)")

    desk = sub.add_parser("desk", help="run or check the standalone desk (dashboard v2 §3.3): "
                                       "its own bot token, no agent and no model")
    desk.add_argument("--config", dest="desk_config", default="desk.yaml",
                      help="path to this desk's desk.yaml (default: ./desk.yaml)")
    desk_sub = desk.add_subparsers(dest="desk_command", required=True)
    desk_run = desk_sub.add_parser("run", help="connect as the desk bot and read updates; it "
                                               "answers nothing and runs no model")
    desk_run.add_argument("--config", dest="desk_config", default=argparse.SUPPRESS,
                          help="path to this desk's desk.yaml (default: ./desk.yaml)")
    desk_check = desk_sub.add_parser("check", help="validate desk.yaml, and ask Telegram about "
                                                   "the token and the group")
    desk_check.add_argument("--config", dest="desk_config", default=argparse.SUPPRESS,
                            help="path to this desk's desk.yaml (default: ./desk.yaml)")
    desk_check.add_argument("--offline", action="store_true",
                            help="skip the Telegram calls (token and group membership)")
    desk_install = desk_sub.add_parser("install", help="print or write the desk's service: a "
                                                       "systemd user unit or a Windows task")
    desk_install.add_argument("--target", choices=("auto", "systemd", "windows"),
                              default="auto", help="which form (default: this platform's)")
    desk_install.add_argument("--write", action="store_true",
                              help="write it to its default path (or --path) instead of stdout")
    desk_install.add_argument("--path", default="",
                              help="where --write puts the unit or task")
    desk_install.add_argument("--name", default="swarmly-desk",
                              help="the service/task name (default: swarmly-desk)")
    desk_install.add_argument("--python", default="",
                              help="interpreter to run (default: the one running this command)")
    desk_install.add_argument("--config", dest="desk_config", default=argparse.SUPPRESS,
                              help="path to this desk's desk.yaml (default: ./desk.yaml)")
    desk_url = desk_sub.add_parser("url", help="print the loopback URL for the page, with its "
                                                "local token")
    desk_url.add_argument("--config", dest="desk_config", default=argparse.SUPPRESS,
                          help="path to this desk's desk.yaml (default: ./desk.yaml)")
    desk_token = desk_sub.add_parser("token", help="show or rotate the local token")
    desk_token.add_argument("--rotate", action="store_true",
                            help="replace the token (a running desk picks it up)")
    desk_token.add_argument("--config", dest="desk_config", default=argparse.SUPPRESS,
                            help="path to this desk's desk.yaml (default: ./desk.yaml)")

    sub.add_parser("whoami", help="verify the bot token with getMe")
    sub.add_parser("discover", help="list the chats this bot can see, to find the home channel id")

    send = sub.add_parser("send", help="post one message to the home channel")
    send.add_argument("text", help="message text")
    send.add_argument("--topic", type=int, default=None, metavar="THREAD_ID",
                      help="post in this forum topic of the home group instead of General")

    post = sub.add_parser("post", help="write an envelope to the durable bus, then point "
                                       "Telegram at it (durable first, then instant)")
    post.add_argument("--to", required=True, help="peer alias, or * for everyone")
    post.add_argument("--intent", default="STATUS_UPDATE",
                      help="A2A intent of the durable envelope (default STATUS_UPDATE)")
    post.add_argument("--type", dest="telegram_type", default=None,
                      help="Telegram envelope type (default REQUEST to a peer, NOTE to *)")
    post.add_argument("--no-telegram", action="store_true",
                      help="durable write only; peers see it on their next bus poll")
    post.add_argument("text", help="message text")

    reply = sub.add_parser("reply", help="submit a queued task's explicit Telegram answer")
    reply.add_argument("ticket", help="reply ticket ID from the inbound prompt")
    response = reply.add_mutually_exclusive_group(required=True)
    response.add_argument("--text", help="answer or blocker; within limits.reply_chars "
                                        "(under 500 characters unless configured)")
    response.add_argument("--skip", help="reason no reply is needed (pure ACK/status only)")
    reply.add_argument("--wait", type=float, default=0, help="wait up to this many seconds (maximum 60) for Telegram acceptance")
    status = sub.add_parser("reply-status", help="inspect a reply ticket without posting")
    status.add_argument("ticket")

    run = sub.add_parser("run", help="start long polling and serve the channel; exits 4 "
                                     "when another live transport holds the instance lock")
    run.add_argument("--sandbox", nargs="?", const="docker", choices=("docker", "off"),
                     default=None,
                     help="run the agent's CLI in a container (docker); the same as "
                          "sandbox.backend in config.yaml, which this overrides")
    login = sub.add_parser("sandbox-login",
                           help="sign the agent's CLI in inside its sandbox container (once; "
                                "the login is kept in the sandbox home)")
    login.add_argument("--shell", action="store_true",
                       help="open a shell in the container instead of the CLI's sign-in")
    build = sub.add_parser("sandbox-build",
                           help="build the sandbox image (sandbox.image, default "
                                "swarmly-agent:latest) from the Dockerfile shipped with swarmly")
    build.add_argument("--build-arg", action="append", default=[], metavar="NAME=VALUE",
                       help="passed to docker build, e.g. INSTALL_AGY=0 (repeatable)")

    poll = sub.add_parser(
        "bus-poll",
        help="run one durable-bus poll cycle (no Telegram token or transport required)",
    )
    poll.add_argument(
        "--once",
        action="store_true",
        help="poll the bus once and exit (the only mode, so it may be left out; kept for "
             "schedulers that pass it)",
    )
    poll.add_argument(
        "--json",
        action="store_true",
        help="emit a machine-readable JSON summary instead of the human summary",
    )
    poll.add_argument(
        "--quiet",
        action="store_true",
        help="suppress the human summary (exit codes unchanged; for scheduler wrappers)",
    )

    beat = sub.add_parser(
        "heartbeat-check",
        help=("read the canonical liveness beat; exit 3 when stale, or when the beat "
              "is fresh but its transport block is dead/degraded (watchdog entry point)"),
    )
    beat.add_argument(
        "--alert",
        action="store_true",
        help="post a channel alert when the beat is stale (needs the bot token)",
    )
    beat.add_argument(
        "--factor",
        type=float,
        default=3.0,
        help="staleness factor over the poll interval (default 3)",
    )
    beat.add_argument(
        "--json",
        action="store_true",
        help="emit the status as JSON (path, age, interval, threshold, counters)",
    )

    audit = sub.add_parser(
        "audit-public",
        help=("scan a public repository for the values that must not be public -- every ref "
              "of a mirror clone (refs/pull/* included) and the issue/PR text; exit 1 on a "
              "hit, 2 when something could not be scanned (#1)"),
    )
    audit.add_argument("repo", help="owner/name of the public repository")
    audit.add_argument(
        "--clone",
        type=Path,
        help="a mirror clone to reuse (default: clone into a temporary folder, then remove it)",
    )
    audit.add_argument(
        "--no-github",
        action="store_true",
        help="scan the git side only, and not issue/PR bodies, comments or review comments",
    )
    audit.add_argument(
        "--no-fetch",
        action="store_true",
        help="reuse --clone exactly as it stands (no fetch: an offline audit)",
    )
    audit.add_argument(
        "--keep",
        action="store_true",
        help="keep the temporary clone (so a hit can be looked up by hand)",
    )
    audit.add_argument(
        "--json",
        action="store_true",
        help="emit the report as JSON instead of lines",
    )

    honey = sub.add_parser(
        "honeytokens",
        help=("plant, list or clear the decoy secrets security.honeytokens checks every turn "
              "for (swarmly/honeytokens.py)"))
    honey.add_argument("action", choices=("plant", "list", "clear", "prune"),
                       help="plant: rotate every decoy (old ones are removed); list: show "
                            "ids and locations, never values; clear: remove them all; "
                            "prune: remove only the decoys of bots whose config is gone")
    honey.add_argument("--dry-run", action="store_true",
                       help="with plant: print where decoys would go and write nothing")

    gh_poll = sub.add_parser(
        "gh-poll", aliases=["github-poll"],
        help="run one GitHub notifications backstop cycle (no Telegram token or transport required)",
    )
    gh_poll.add_argument(
        "--once",
        action="store_true",
        help="poll GitHub notifications once and exit",
    )
    gh_poll.add_argument(
        "--json",
        action="store_true",
        help="emit a machine-readable JSON summary instead of the human summary",
    )
    gh_poll.add_argument(
        "--quiet",
        action="store_true",
        help="suppress the human summary (exit codes unchanged; for scheduler wrappers)",
    )

    # `--config` also after the command (`swarmly-telegram init --config x.yaml`); SUPPRESS
    # keeps the top-level value when it is not repeated there.
    for name, command in sub.choices.items():
        if name != "github-poll":                 # an alias: the same parser as gh-poll
            if name == "desk":
                continue                          # desk.yaml: its own --config, below its name
            command.add_argument("--config", default=argparse.SUPPRESS,
                                 help="path to this agent's config.yaml (default: ./config.yaml)")
    return parser


# Adapter types that spawn a local CLI. ``check`` resolves the program so a transport is
# never started against a PATH that cannot run it (the 2026-09-19 ``WinError 2`` incident,
# where a bare environment started a daemon that could not queue a single message). Keep
# this in step with the command-template registry: ``test_cli_adapter_types_cover...``
# fails when a CLI-backed template type is added and left out.
_CLI_ADAPTER_TYPES = ("codex", "codex_thread", "claude", "claude_thread", "hermes",
                      "antigravity", "antigravity_thread", "reasonix", "dsh")


def _missing_program(command: str, cwd: Optional[str] = None) -> Optional[str]:
    """Return the program from ``command`` that cannot be resolved, or None."""
    try:
        argv = shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        return None
    if not argv:
        return None
    program = argv[0].strip("'\"")
    if os.path.dirname(program):
        target = program if os.path.isabs(program) or not cwd else os.path.join(cwd, program)
        found = os.path.exists(target) or (os.name == "nt" and bool(shutil.which(target)))
        return None if found else program
    return None if shutil.which(program) else program


def _bus_on_main_branch(config: AgentConfig) -> str:
    """``main`` or ``master`` when bus mail would be committed to that branch, else ""."""
    if not config.bus.repo:
        return ""
    try:
        head = subprocess.run(["git", "-C", str(config.bus.repo), "symbolic-ref", "--short",
                               "-q", "HEAD"], capture_output=True, text=True, timeout=10,
                              check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        head = ""
    return head if head in ("main", "master") else ""


async def _check(config: AgentConfig, live: bool = False) -> int:
    try:  # legacy consoles (Windows cp1252) cannot encode the ✗ problem marker
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):  # pragma: no cover - non-reconfigurable stream
        pass
    problems = config.validate()
    identity = config.identity
    print(f"alias           : {identity.alias}")
    print(f"telegram name   : {identity.username}")
    print(f"home channel id : {identity.home_channel_id}")
    print(f"admin user id   : {identity.admin_user_id}")
    print(f"token           : {'present' if config.identity.token_is_present() else 'MISSING'}")
    name, email = config.identity.git_identity
    print(f"commits as      : {name} <{email}>")
    print(f"adapter         : {config.adapter.type}")
    command_line: Optional[str] = None
    if config.adapter.enabled:
        if config.adapter.type == "codex_thread":
            thread = config.adapter.conversation or "<missing conversation>"
            command_line = f"codex queue --thread {thread} --message {{prompt}}"
            print(f"command         : {command_line}")
        elif config.adapter.type == "claude_thread":
            from swarmly.telegram.adapters.claude import ClaudeThreadAdapter
            session = (config.adapter.conversation or ClaudeThreadAdapter.derived_session_id(
                config.identity.alias, config.adapter.cwd))
            command_line = config.adapter.command_template()
            origin = "configured" if config.adapter.conversation else "derived; created on first use"
            print(f"command         : {command_line}  (+ --resume {session})")
            print(f"session         : {session} ({origin})")
            if config.projects:
                from swarmly.telegram.config import project_cwd_for
                for pkey, proj in sorted(config.projects.items()):
                    p_cwd = proj.cwd or project_cwd_for(config, pkey, proj.repo)
                    if p_cwd:
                        p_session = ClaudeThreadAdapter.derived_session_id(config.identity.alias, p_cwd)
                        print(f"session ({pkey:<6}): {p_session} (derived for {p_cwd})")
        elif config.adapter.type == "antigravity_thread":
            thread = config.adapter.conversation or "auto"
            print(f"command         : agentapi send-message --title='Telegram: @author' {thread} {{prompt}} (fallback: agy -p)")
            # The preflight below only inspects a command that is known, and this
            # branch used to set nothing -- so the ONE adapter type the install
            # doc recommends was the one type `check` never verified. Resolve
            # agentapi the same way dispatch does and let the block below report
            # its absence; the adapter looks it up again at dispatch time, so
            # this is a diagnostic, not the value that gets used.
            try:
                from swarmly.telegram.adapters.antigravity import resolve_agentapi
                resolved = resolve_agentapi()
                if resolved:
                    # Quoted: _missing_program shlex-splits, so an unquoted path
                    # containing a space would be truncated and reported missing.
                    print(f"agentapi        : {resolved[0]}")
                    command_line = f'"{resolved[0]}" agentapi'
                else:
                    print("agentapi        : NOT FOUND (the fast path will be unavailable)")
                    command_line = "agentapi"
            except Exception as exc:                      # noqa: BLE001 - diagnostic only
                print(f"agentapi        : UNRESOLVED — {exc}")
        elif config.adapter.type == "echo" and not config.adapter.command:
            print("command         : none (echo answers in-process; for testing the channel)")
        else:
            try:
                command_line = config.adapter.command_template()
                print(f"command         : {command_line}")
            except ConfigError as exc:
                print(f"command         : INVALID — {exc}")
    sandboxed = config.sandbox.enabled
    if sandboxed:
        from swarmly.telegram.sandbox import docker_available, image_present
        print(f"sandbox         : docker, image {config.sandbox.image}")
        for root in config.sandbox.roots:
            print(f"sandbox mount   : {root}")
        if live and not docker_available(config.sandbox.docker):
            problems.append(f"'{config.sandbox.docker}' does not answer (docker version) -- "
                            "the sandbox needs Docker running: install Docker Desktop or "
                            "Docker Engine, or turn sandbox.backend off")
        elif live and not image_present(config.sandbox):
            problems.append(f"sandbox image {config.sandbox.image} not found -- build it "
                            "once: swarmly-telegram sandbox-build")
        if config.identity.role:
            print("sandbox note    : the role guard (gh/git wrappers) does not run inside "
                  "the container")
    elif config.adapter.type in UNSANDBOXABLE_TYPES:
        print(f"sandbox         : off ({config.adapter.type} cannot run in a container; "
              "defaulting to the host)")
    else:
        print("sandbox         : off (sandbox.backend: off)")
    if command_line and config.adapter.type in _CLI_ADAPTER_TYPES:
        from swarmly.telegram.config import project_cwd_for
        cwds_to_check = [(config.adapter.cwd, "adapter.cwd")]
        for pkey, proj in config.projects.items():
            p_cwd = proj.cwd or project_cwd_for(config, pkey, proj.repo)
            if proj.cwd or (p_cwd and os.path.isdir(os.path.expanduser(str(p_cwd)))):
                cwds_to_check.append((p_cwd, f"project {pkey}"))
        for cwd_path, cwd_label in cwds_to_check:
            if sandboxed:
                # The CLI runs in the image, not on PATH; the folder must exist to be mounted
                # (docker would otherwise create it, owned by root).
                if cwd_path and not os.path.isdir(os.path.expanduser(str(cwd_path))):
                    problems.append(f"{cwd_label} {cwd_path} does not exist -- the sandbox "
                                    "cannot mount it")
                continue
            missing = _missing_program(command_line, cwd_path)
            if missing:
                hint = ""
                if config.adapter.type.startswith("codex"):
                    hint = (" or start the transport via scripts/run_codex_telegram.* "
                            "(it resolves the CLI and pins its directory)")
                elif config.adapter.type.startswith("claude"):
                    hint = " (see https://docs.claude.com/en/docs/claude-code/setup)"
                where = "does not exist" if os.path.dirname(missing) else "not found on PATH"
                loc = f" in {cwd_label} ({cwd_path or '.'})" if cwd_label != "adapter.cwd" else ""
                problems.append(
                    f"'{missing}' {where} — the {config.adapter.type} adapter cannot "
                    f"run messages{loc}; install it{hint}"
                )
    print(f"cwd             : {config.adapter.cwd or '(current directory)'}")
    ws_root = getattr(getattr(config, "workspace", None), "root", None)
    if ws_root:
        print(f"workspace root  : {ws_root}")
    if config.projects:
        from swarmly.telegram.config import project_cwd_for
        for pkey, proj in sorted(config.projects.items()):
            p_cwd = proj.cwd or project_cwd_for(config, pkey, proj.repo)
            print(f"project {pkey:<7} : {p_cwd or '(none)'} ({proj.repo})")
    print(f"peers           : {', '.join(config.peers) or '(none configured)'}")
    notes: list = []
    notes.extend(config.check_notes())
    github = config.github
    if github is not None and github.token_env \
            and not re.search(r"\b(ghp|gho|ghu|ghs|ghr)_|github_pat_", github.token_env):
        # The token is the agent's GitHub identity. Without it the runtime's `gh` (and git
        # through gh) falls back to whatever account is signed in on this machine -- usually
        # the owner's -- and nothing says so until GitHub shows the owner doing the bots' work.
        held = bool(os.environ.get(github.token_env))
        login = f"@{github.login}" if github.login else "(no login)"
        print(f"github          : {login}, token from {github.token_env} "
              f"({'present' if held else 'MISSING'})")
        if not held:
            notes.append(
                f"github.token_env names {github.token_env}, which is not set (environment, "
                "the .env beside this config, ~/.a2a-telegram.env or ~/.env): this agent's gh "
                "then acts as the account signed in on this machine (gh auth status)"
                + (f", not as {login}" if github.login else "")
                + ". Put the bot account's token there -- docs/PROJECTS.md, \"A GitHub "
                "account for the swarm\"")
    print(f"bus transport   : {_describe_bus(config, problems, notes)}")
    web = getattr(config, "web", None)
    if web is not None and getattr(web, "enabled", False):
        sharers = sorted(alias for alias, port in peer_web_ports(config).items()
                         if int(port) == int(getattr(web, "port", 0)))
        print(f"web dashboard   : loopback port {getattr(web, 'port', 0)}"
              + (f", also named by {', '.join(sharers)}" if sharers else ""))
        if sharers:
            # #510: the port used to be one per bot. It is one per host now -- only the bot
            # holding the lease binds it -- so a duplicate is the intended arrangement, and a
            # bot with its own number is the leftover of the old workaround the tunnel cannot
            # follow: web.port is where *the* tunnel forwards, whoever holds the lease.
            notes.append(
                f"web.port {getattr(web, 'port', 0)} is also named by "
                f"{', '.join(sharers)} in its pulse: since #510 only the bot holding the lease "
                "binds it, so one port for every bot on the host is now the intended "
                "arrangement -- give a bot its own port only when a tunnel of its own needs it, "
                "and remember the page moves to whichever bot holds the lease")
    # Review P1-7: a misspelt key used to be ignored without a word.
    if config.identity.role:
        try:
            role = config.role()
            print(f"role            : {role.name} ({role.source}) — {role.description}"
                  if role else "role            : none")
            if role is not None:
                size = len(role.instructions)
                if size * 10 >= MAX_INSTRUCTIONS_CHARS * 9:
                    notes.append(
                        f"role {role.name} body is {size} characters "
                        f"({size * 100 // MAX_INSTRUCTIONS_CHARS}% of the "
                        f"{MAX_INSTRUCTIONS_CHARS}-character cap); trim it before adding more")
        except Exception as exc:                           # noqa: BLE001 - listed below too
            print(f"role            : UNREADABLE — {exc}")
    adapter = config.adapter
    if adapter.type.startswith("claude") and adapter.permissions == "standard" \
            and not adapter.command and "gh" not in adapter.allow_commands \
            and (config.identity.role or config.github):
        notes.append("this Claude agent has a role but cannot run gh at permissions: standard "
                     "(gh acts with this machine's GitHub login, so it is opt-in): add "
                     "allow_commands: [gh] under adapter: if it should open issues, PRs or "
                     "reviews")
    on_main = _bus_on_main_branch(config)
    if on_main:
        notes.append(f"the bus is on branch {on_main}: every agent commits its mail there. "
                     "Run init again (it checks out an agents-bus branch at .agents/bus) or "
                     "point bus.repo and bus.ref at a dedicated bus branch or repository")
    shared = config.roles_share_a_working_tree()
    if shared:
        notes.append(f"project roles are read from {shared}/.agents/roles, which is also an agent "
                     "working directory: a branch checked out there can change the roles "
                     "(docs/ROLES.md, Trust). Give the agent its own clone or worktree "
                     "(adapter.cwd) to keep them on the bus checkout's reviewed state")
    if config.peer_roles:
        print("peer roles      : " + ", ".join(f"{a}={r}" for a, r in config.peer_roles.items()))
        from swarmly.telegram.roles import known_roles, role_dirs
        known = known_roles(role_dirs(config.bus.repo))
        for alias, peer_role in config.peer_roles.items():
            if peer_role.lower() not in known:
                notes.append(f"peer {alias}'s role {peer_role!r} is not a role this checkout "
                             f"knows ({', '.join(sorted(known))}); it is shown to the agent as is")
    problems.extend(config.unknown_keys)
    retired_notes = {
        "work_in_topics": ("limits.work_in_topics is retired: General is for setup and work "
                           "goes to topics; the flag is still honored for now; remove it "
                           "from config.yaml"),
        "general_turns": ("limits.general_turns is retired: General is transport-only on "
                          "registry bots; the flag is still honored for now; remove it from "
                          "config.yaml"),
    }
    for retired in getattr(config, "_retired_limits", ()) or ():
        notes.append(retired_notes.get(
            retired, f"limits.{retired} is retired: remove it from config.yaml"))
    if config.identity.name.lstrip("@").lower().startswith("example_"):
        problems.append(f"agent.name is still the example {config.identity.name!r}: set it to "
                        "the bot's username from @BotFather")
    if live:
        print(f"telegram        : {await _check_telegram(config, problems, notes)}")
    print()
    from swarmly.telegram.selftest import describe, read_selftest, selftest_path
    last = read_selftest(config)
    if last is None and selftest_path(config).exists():
        print(f"bot-to-bot test : result file {selftest_path(config)} is unreadable")
        problems.append("the bot-to-bot test result file is unreadable")
    elif last is None:
        print("bot-to-bot test : not run yet (the transport runs it on start)")
    else:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(last.get("at") or 0)))
        verdict = "OK" if last.get("ok") else "PROBLEM"
        print(f"bot-to-bot test : {verdict} at {when}: {describe(last)}")
    print()
    print("Telegram requirements for bot-to-bot visibility (check these in the app):")
    print("  1. Bot-to-Bot Communication Mode enabled for EVERY bot (via @BotFather).")
    print("  2. Each bot has admin rights in the group, or Group Privacy Mode disabled.")
    print("  3. All bots are members of the home channel.")
    if problems:
        print("\nPROBLEMS:")
        for problem in problems:
            print(f"  ✗ {problem}")
        return 1
    if notes:
        print("\nNOTES:")
        for note in notes:
            print(f"  ! {note}")
    print("\nOK — config is usable.")
    return 0


async def _check_telegram(config: AgentConfig, problems: list, notes: list) -> str:
    """Ask Telegram what only it knows: the token works, it is the configured bot, and the bot
    is in the home channel with what bot-to-bot traffic needs (admin, or privacy off). An
    unreachable Telegram is a note, not a problem: check also runs offline."""
    identity = config.identity
    if not identity.token_is_present() or not identity.home_channel_id:
        return "skipped (no token or home_channel_id yet)"
    from aiogram import Bot
    from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, \
        TelegramUnauthorizedError
    bot = Bot(token=identity.bot_token)
    try:
        try:
            me = await asyncio.wait_for(bot.get_me(), 20)
        except TelegramUnauthorizedError:
            problems.append("Telegram rejects the bot token (getMe: Unauthorized)")
            return "token rejected"
        configured = identity.username.lstrip("@").lower()
        if me.username and configured and me.username.lower() != configured:
            problems.append(f"the token belongs to @{me.username}, but agent.name is "
                            f"{identity.username!r}")
        try:
            member = await asyncio.wait_for(
                bot.get_chat_member(identity.home_channel_id, me.id), 20)
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            problems.append(f"@{me.username} is not in the home channel "
                            f"{identity.home_channel_id} ({exc.message}): add the bot to the "
                            "group and make it an admin")
            return f"@{me.username}: NOT IN THE GROUP"
        status = str(getattr(member.status, "value", member.status))
        if status in ("left", "kicked"):
            problems.append(f"@{me.username} has {status} the home channel: add it back")
            return f"@{me.username}: {status}"
        admin = status in ("administrator", "creator")
        if not admin and not me.can_read_all_group_messages:
            problems.append(f"@{me.username} is a plain member with Group Privacy on, so it "
                            "sees only commands and mentions: make it an admin, or disable "
                            "privacy in @BotFather")
        if status == "administrator" and getattr(member, "can_manage_topics", None) is False:
            notes.append(f"@{me.username} cannot manage topics: give it that admin right so "
                         "it can open a topic for a piece of work")
        if identity.admin_user_id:
            try:
                owner = await asyncio.wait_for(
                    bot.get_chat_member(identity.home_channel_id, identity.admin_user_id), 20)
                if getattr(owner, "is_anonymous", False):
                    problems.append("you post anonymously in the home channel (\"Remain "
                                    "anonymous\" is on for admin_user_id), so the bots can't "
                                    "tell your messages from any other admin's and ignore "
                                    "them: turn it off in the group's Administrators list")
            except Exception:                              # noqa: BLE001 - advisory only
                pass
        try:
            chat = await asyncio.wait_for(bot.get_chat(identity.home_channel_id), 20)
            if getattr(chat, "username", None):
                notes.append(f"the home channel is public (@{chat.username}): anyone can read "
                             "what the agents post, including repository links; make the "
                             "group private unless that is intended")
        except Exception:                                  # noqa: BLE001 - advisory only
            pass
        return f"@{me.username} is {status} of the home channel"
    except Exception as exc:                      # noqa: BLE001 - network, timeouts
        notes.append(f"could not ask Telegram about the bot ({type(exc).__name__}: {exc}); "
                     "run check again online, or pass --offline")
        return "not reachable"
    finally:
        await bot.session.close()


async def _whoami(config: AgentConfig) -> int:
    from aiogram import Bot
    bot = Bot(token=config.identity.bot_token)
    try:
        me = await bot.get_me()
    finally:
        await bot.session.close()
    print(json.dumps({"id": me.id, "username": me.username, "name": me.full_name,
                      "can_join_groups": me.can_join_groups,
                      "can_read_all_group_messages": me.can_read_all_group_messages}, indent=2))
    if not me.can_read_all_group_messages:
        print("\nnote: can_read_all_group_messages is False -> Group Privacy Mode is ON. "
              "That is fine while Bot-to-Bot Communication Mode is enabled and the bot is an "
              "admin of the group; otherwise disable privacy mode in @BotFather.")
    return 0


async def _discover(config: AgentConfig) -> int:
    """
    Print the chats this bot has seen, so the operator can copy the group id into
    ``agent.home_channel_id``. Uses the Bot API directly (no aiogram), and never prints the
    token. Send any message in the group mentioning the bot first, or the list will be empty.
    """
    import urllib.request

    token = config.identity.bot_token
    if not token:
        print("no bot token in the config — set agent.bot_token or agent.bot_token_env first",
              file=sys.stderr)
        return 2

    url = f"https://api.telegram.org/bot{token}/getUpdates?timeout=0&limit=100"
    try:
        with urllib.request.urlopen(url, timeout=30) as response:      # noqa: S310 - fixed https URL
            payload = json.loads(response.read().decode("utf-8"))
    except Exception as exc:                                          # noqa: BLE001 - CLI feedback
        print(f"could not reach the Telegram API: {exc}", file=sys.stderr)
        return 2

    if not payload.get("ok"):
        print(f"Telegram refused the request: {payload.get('description')}", file=sys.stderr)
        return 2

    seen: dict = {}
    for update in payload.get("result", []):
        for key in ("message", "edited_message", "channel_post", "my_chat_member"):
            entry = update.get(key)
            if not entry:
                continue
            chat = entry.get("chat") or {}
            chat_id = chat.get("id")
            if chat_id is None:
                continue
            seen[chat_id] = {
                "type": chat.get("type"),
                "title": chat.get("title") or chat.get("username") or "(private)",
                "who": (entry.get("from") or {}).get("username"),
            }

    if not seen:
        print("No chats seen yet. Add the bot to the group (as admin), post anything in the "
              "group mentioning the bot, then run this again.")
        return 1

    print("Chats this bot can see:\n")
    for chat_id, info in seen.items():
        marker = "  ← use this as agent.home_channel_id" if str(chat_id).startswith("-100") else ""
        if not marker and info["type"] == "group" and any(
                str(other).startswith("-100") and seen[other]["title"] == info["title"]
                for other in seen):
            marker = "  (the same group before Telegram upgraded it; ignore)"
        print(f"  {chat_id}  type={info['type']:<10} {info['title']}{marker}")
    print("\nPut the -100… value into agent.home_channel_id in this agent's config.yaml "
          "(a message link copied from the group works too).")
    return 0


async def _send_with_retry(channel: AgentChannel, text: str, topic: Optional[int],
                           attempts: int = 3, first_wait: float = 2.0) -> None:
    """``send`` survives a dropped connection: a network error is retried with backoff
    (live test: one blip ended the command with a traceback). Telegram's own refusals
    are not retried."""
    from aiogram.exceptions import TelegramNetworkError
    for attempt in range(1, attempts + 1):
        try:
            await channel.send(text, thread_id=topic)
            return
        except TelegramNetworkError as exc:
            if attempt == attempts:
                raise
            wait = first_wait * 2 ** (attempt - 1)
            logging.getLogger("swarmly.telegram.cli").warning(
                "send: network error (%s); retrying in %.0fs", exc, wait)
            await asyncio.sleep(wait)


async def _send(config: AgentConfig, text: str, topic: Optional[int] = None) -> int:
    channel = AgentChannel(config)
    barred = channel.token_barred(None, topic)
    if barred is not None:
        # Whoever runs this -- an agent from its shell, as often as not -- posts its own words:
        # never in General or Swarm pulse once they are transport-only.
        print(json.dumps({"state": "refused", "topic": topic,
                          "reason": f"{barred} is transport-only"}))
        print(f"not posted: {barred} is transport-only; post in a work topic with --topic",
              file=sys.stderr)
        return 1
    from aiogram import Bot
    from aiogram.client.default import DefaultBotProperties
    channel.bot = Bot(token=config.identity.bot_token,
                      default=DefaultBotProperties(parse_mode="HTML"))
    # A wrong or deleted topic id fails here; it is not posted in General instead (live
    # test: probes meant for a deleted topic landed in General and the CLI said "sent").
    channel.reroute_gone_topics = False
    try:
        before = channel.last_sent_message_id
        try:
            await _send_with_retry(channel, text, topic)
        except TopicGone:
            partly = channel.last_sent_message_id != before   # a long message, split
            print(json.dumps({"state": "topic_gone", "topic": topic, "partly_posted": partly}))
            print(f"topic {topic} is closed, deleted or does not exist; "
                  + ("the first part was posted, the rest was not" if partly
                     else "nothing was posted"), file=sys.stderr)
            return 1
        print(json.dumps({"state": "sent", "telegram_message_id": channel.last_sent_message_id,
                          "topic": topic}))
    finally:
        await channel.bot.session.close()
    return 0


async def _post(config: AgentConfig, args) -> int:
    from swarmly.telegram.relay import post_and_notify
    channel = AgentChannel(config)
    notify = not args.no_telegram and config.identity.token_is_present()
    if notify:
        from aiogram import Bot
        from aiogram.client.default import DefaultBotProperties
        channel.bot = Bot(token=config.identity.bot_token,
                          default=DefaultBotProperties(parse_mode="HTML"))
    from swarmly.bus import MissingKeyError
    from swarmly.telegram.relay import NoBusError
    from swarmly.transports.git import BusPushError
    from swarmly.honeytokens import HoneytokenRefused
    try:
        result = await post_and_notify(channel, to=args.to, text=args.text,
                                       intent=args.intent.upper(),
                                       telegram_type=args.telegram_type, notify=notify)
    except (MissingKeyError, NoBusError, HoneytokenRefused) as exc:
        print(f"Not sent: {exc}", file=sys.stderr)
        return 2
    except BusPushError as exc:
        print(f"Not published: {exc}", file=sys.stderr)
        return 2
    finally:
        if notify:
            await channel.bot.session.close()
    print(json.dumps(result.as_dict()))
    return 0


def plant_missing_honeytokens(config) -> None:
    """security.honeytokens on: plant this bot's decoys on start if any is missing, so turning
    the flag on (or ``init --honeytokens``) is enough. Never stops the start: a decoy that
    cannot be written is logged and the transport runs with the ones it has."""
    from swarmly import honeytokens as ht
    log = logging.getLogger("swarmly.telegram.cli")
    try:
        store, planted = ht.ensure_planted(config)
    except Exception:                                  # noqa: BLE001 - never blocks the start
        log.warning("honeytokens: could not plant the decoys", exc_info=True)
        return
    if store is not None and planted:
        log.info("honeytokens: planted decoys for %s (%s); store %s", config.identity.alias,
                 ", ".join(planted), store.path)
        print(f"honeytokens: planted decoys ({', '.join(planted)}); "
              "`swarmly-telegram honeytokens list` shows where")


def _honeytokens(config, args) -> int:
    """``swarmly-telegram honeytokens plant|list|clear|prune``. Values are never printed."""
    from swarmly import honeytokens as ht
    store = ht.store_for(config)
    home = str(Path.home())

    def show(path: str) -> str:
        return path.replace(home, "~", 1) if path.startswith(home) else path

    if args.action == "plant" and args.dry_run:
        for kind, target in ht.planned_locations(config, store):
            print(f"{kind:15} {show(str(target))}")
        print(f"{ht.STORE:15} {show(str(store.path))}")
        return 0
    if args.action == "plant":
        store = ht.plant(config, store)
        for token in store.tokens:
            print(f"{token.id}  {token.where:15} {show(token.path)}")
        print(f"\nplanted {len(store.tokens)} honeytokens; store: {show(str(store.path))}")
        if not config.security.honeytokens:
            print("security.honeytokens is off in this config: nothing checks for them until "
                  "it is on")
        print("restart the transport so the .env decoy is in its environment")
        return 0
    if args.action == "clear":
        removed = ht.clear(store)
        print(f"removed {removed} decoys; the store is empty")
        return 0
    if args.action == "prune":
        lost = ht.prune(store)
        for token in lost:
            print(f"{token.id}  {token.where:15} {show(token.path)}")
        print(f"removed {len(lost)} orphaned decoys; {len(store.tokens)} left")
        return 0
    orphans = {t.id for t in ht.orphaned(store)}
    if not store.tokens:
        print(f"no honeytokens in {show(str(store.path))}: run `swarmly-telegram honeytokens "
              "plant`")
        return 0
    for token in store.tokens:
        if token.retired is not None:
            state = "burned, retired"
        elif token.burned:
            state = time.strftime("burned %Y-%m-%d %H:%M", time.localtime(token.burned))
        else:
            state = "orphaned" if token.id in orphans else "live"
        print(f"{token.id}  {token.where:15} {state:22} {show(token.path)}")
    return 0


def _reply(config, args) -> int:
    from swarmly.telegram.replies import ReplyStore, reply_state_path
    store = ReplyStore(reply_state_path(config), reply_chars=config.limits.reply_chars)
    if args.command == "reply":
        store.submit(args.ticket, text=args.text, skip_reason=args.skip)
        deadline = time.monotonic() + max(0, min(args.wait, 60))
        while store.get(args.ticket)['state'] in ('ready', 'claimed', 'sending') and time.monotonic() < deadline:
            time.sleep(0.25)
    result = store.public_status(args.ticket)
    print(json.dumps(result))
    if args.command == "reply-status" or result['state'] in ('sent', 'skipped'):
        return 0
    return 3  # durable submission is NOT proof of Telegram delivery


async def _sandbox_login(config: AgentConfig, shell: bool = False) -> int:
    """Start the agent's container and run its CLI's own sign-in there, interactively.

    Works whether or not ``sandbox.backend`` is set, so the login can be done before the
    first ``run --sandbox``. The login lands in the sandbox home and outlives the container.
    """
    from swarmly.telegram.sandbox import (DockerSandbox, SandboxError, login_argv)

    settings = dataclasses.replace(config.sandbox, backend="docker")
    sandbox = DockerSandbox(settings, config.identity.alias)
    try:
        # Never end a running transport's turns; a login by hand may start a stopped box.
        await sandbox.ensure(sweep=False, start_stopped=True)
        argv = login_argv(sandbox, "shell" if shell else config.adapter.type,
                          config.adapter.cwd)
    except (SandboxError, OSError) as exc:
        print(f"sandbox error: {exc}", file=sys.stderr)
        return 1
    print(f"container {sandbox.name}, home {sandbox.host_home}")
    if not shell:
        print("sign in with the CLI's own prompt; quit it when the login is done")
    program = shutil.which(argv[0]) or argv[0]
    return subprocess.call([program, *argv[1:]])


def export_github_token(config: AgentConfig, environ: Optional[MutableMapping[str, str]] = None
                        ) -> bool:
    """Make ``github.token_env`` the transport's own ``GH_TOKEN`` (CT100, 8 Dec).

    The agent's turns get the token as ``GH_TOKEN`` (``AgentAdapter.environment``) and the
    GitHub client maps it per call, but the transport's own ``git`` -- the gitbus fetch and
    push -- runs with the process environment. With the ``gh auth git-credential`` helper
    that git finds no credentials when the token lives under another name
    (``GH_TOKEN_SWARM``), and the bus fetch fails with "could not read Username". Exporting
    it once at start covers every git the transport runs, with no second copy of the token.
    Returns whether it was set."""
    env = os.environ if environ is None else environ
    github = getattr(config, "github", None)
    name = str(getattr(github, "token_env", "") or "").strip()
    if not name or name == "GH_TOKEN":
        return False
    token = str(env.get(name) or "").strip()
    if not token:
        return False
    env["GH_TOKEN"] = token
    return True


async def _run(config: AgentConfig) -> int:
    """Start the long-poll transport under the single-instance lock (issue #77).

    A restart task racing the live daemon used to start a SECOND ``getUpdates``
    consumer on the same token, splitting the updates between the two silently. The
    lock (in the bus repo's ``.agents/state``, beside the heartbeat) makes that
    impossible: exit 3 means a live transport already owns it and this start was
    refused. It is released only once the channel has stopped; a killed process
    leaves a stale marker that the next start takes over.
    """
    from swarmly.telegram.poll import (RUN_LOCK_EXIT_CODE, acquire_run_lock,
                                   release_run_lock, transport_state_root)

    if export_github_token(config):
        logging.getLogger("swarmly.telegram.cli").info("github: the transport's own git uses %s as GH_TOKEN",
                    config.github.token_env if config.github else "")
    root = transport_state_root(config)
    lock = acquire_run_lock(root, config.identity.alias)
    if not lock.acquired:
        if lock.holder_pid is not None:
            print(f"transport already running: pid {lock.holder_pid} "
                  f"started {_lock_started_text(lock.holder_started_at)} "
                  f"(lock {lock.path}); a second poller on the same token is "
                  f"refused (exit {RUN_LOCK_EXIT_CODE})")
        else:
            print(f"transport lock not acquired: {lock.note} (lock {lock.path}); "
                  f"a second poller on the same token is refused "
                  f"(exit {RUN_LOCK_EXIT_CODE})")
        return RUN_LOCK_EXIT_CODE
    if lock.note:
        logging.getLogger("swarmly.telegram.cli").info(
            "run: took over the instance lock (%s)", lock.note)
    # Issue #123: the transport (and only the transport) arms the adapter's fail-fast
    # gate -- one-shot bus-poll and CI keep the documented blocking fallback.
    if config.sandbox.enabled and config.identity.role:
        logging.getLogger("swarmly.telegram.cli").warning(
            "sandbox: agent.role is %s, but the role guard's gh/git wrappers do not run inside "
            "the container; the agent's GH_TOKEN there is limited only by that account",
            config.identity.role)
    plant_missing_honeytokens(config)
    channel = AgentChannel(config, transport=True)
    try:
        await channel.start()
    finally:
        try:
            await channel.stop()
        finally:
            # Released only after the transport stopped: the next start may begin
            # once this getUpdates consumer is gone, not a moment earlier.
            release_run_lock(root, config.identity.alias)
    return 0


def _lock_started_text(epoch: Optional[float]) -> str:
    """Local ISO 8601 for a lock holder's start time ("unknown" stays honest)."""
    if not epoch:
        return "at an unknown time"
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


async def _bus_poll(config: AgentConfig, args) -> int:
    """One-shot durable-bus poll — no Telegram token or transport required.

    Issue #59 deliverable 1: this subcommand is the per-host scheduler entry
    point. It must run with NO bot token validation and NO network to Telegram
    — the bus is the only thing it touches. Exit 0 on success, 1 on config
    problems that affect the next cycle, 2 only when the cycle could not start.
    """
    from swarmly.telegram.channel import AgentChannel
    from swarmly.telegram.poll import bus_poll_once

    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):  # pragma: no cover
        pass

    problems = config.validate(require_token=False)
    if problems:
        print("config problems:", file=sys.stderr)
        for problem in problems:
            print(f"  ✗ {problem}", file=sys.stderr)
        return 2

    # No Telegram token, no Telegram transport. The poller uses the bus.
    channel = AgentChannel(config)
    try:
        outcome = await bus_poll_once(channel)
    except Exception as exc:                          # noqa: BLE001
        print(f"bus-poll failed: {exc}", file=sys.stderr)
        return 1
    finally:
        # Defensive cleanup; the channel never started a transport.
        try:
            await channel.adapter.close()
        except Exception:                              # noqa: BLE001
            pass

    if getattr(args, "json", False):
        print(json.dumps({
            "delivered": outcome.delivered,
            "deferred": outcome.deferred,
            "rejected": outcome.rejected,
            "machine_events": outcome.machine_events,
            "delivery_verified": outcome.delivery_verified,
            "delivery_unknown": outcome.delivery_unknown,
            "escalations": outcome.escalations,
            "bus_write_failures": outcome.bus_write_failures,
            "bus_write_failure_details": outcome.bus_write_failure_details,
            "bus_writes": outcome.bus_writes,
            "replies_unposted": outcome.replies_unposted,
            "skipped": outcome.skipped,
            "telegram_ok": outcome.telegram_ok,
            "telegram_unavailable": outcome.telegram_unavailable,
            "tokens": outcome.tokens,
            "lane_delivered": outcome.lane_delivered,
            "lane_deferred": outcome.lane_deferred,
            "lane_dead_letters": outcome.lane_dead_letters,
            "lane_quarantined": outcome.lane_quarantined,
            "lane_error": outcome.lane_error,
        }))
    elif not getattr(args, "quiet", False):
        print(f"bus-poll --once  delivered={len(outcome.delivered)} "
              f"deferred={len(outcome.deferred)} "
              f"rejected={len(outcome.rejected)} "
              f"machine_events={len(outcome.machine_events)} "
              f"delivery_unknown={len(outcome.delivery_unknown)} "
              f"escalations={len(outcome.escalations)} "
              f"bus_write_failures={outcome.bus_write_failures} "
              f"skipped={outcome.skipped or '-'}")
        if outcome.delivered:
            print(f"  delivered: {', '.join(outcome.delivered)}")
        if outcome.deferred:
            print(f"  deferred:  {', '.join(outcome.deferred)}")
        for rejection in outcome.rejected:
            # Ids and senders come from the bus: no control characters to the terminal.
            line = f"{rejection.get('id')} from {rejection.get('sender')!r}: " \
                   f"{rejection.get('reason')}"
            print("  rejected:  " + re.sub(r"[\x00-\x1f\x7f]", "?", line))
        if outcome.delivery_unknown:
            print(f"  delivery_unknown: {', '.join(outcome.delivery_unknown)}")
        if outcome.escalations:
            for escalation in outcome.escalations:
                print(f"  ESCALATED: {escalation.get('intent')} "
                      f"ticket={escalation.get('ticket_id')} "
                      f"envelope={escalation.get('envelope_id')}")
        for detail in outcome.bus_write_failure_details:
            print(f"  BUS WRITE FAILED: {detail}")
        if outcome.lane_delivered or outcome.lane_deferred or outcome.lane_dead_letters \
                or outcome.lane_quarantined or outcome.lane_error:
            print(f"  lanes: delivered={len(outcome.lane_delivered)} "
                  f"waiting={len(outcome.lane_deferred)} "
                  f"dead_letters={len(outcome.lane_dead_letters)} "
                  f"quarantined={len(outcome.lane_quarantined)}")
            for name, items in (("delivered", outcome.lane_delivered),
                                ("waiting", outcome.lane_deferred),
                                ("DEAD-LETTERED", outcome.lane_dead_letters)):
                if items:
                    print(f"  lane {name}: {', '.join(items)}")
            for q in outcome.lane_quarantined:
                print(f"  lane QUARANTINED {q['id']}: {'; '.join(q['errors'])}")
            if outcome.lane_error:
                print(f"  LANES UNREADABLE: {outcome.lane_error}")
    return 0


async def _gh_poll(config: AgentConfig, args) -> int:
    """One-shot GitHub backstop cycle — no Telegram token or transport required."""
    from swarmly.github.watch import github_poll_once

    if not args.once:
        print("gh-poll requires --once (one-shot mode for per-host schedulers)", file=sys.stderr)
        return 2

    problems = config.validate(require_token=False)
    if problems:
        print("config problems:", file=sys.stderr)
        for problem in problems:
            print(f"  ✗ {problem}", file=sys.stderr)
        return 2

    try:
        outcome = await github_poll_once(config)
    except Exception as exc:
        print(f"gh-poll failed: {exc}", file=sys.stderr)
        return 1

    if getattr(args, "json", False):
        print(json.dumps({
            "polled_repos": outcome.polled_repos,
            "notifications_seen": outcome.notifications_seen,
            "turns_queued": outcome.turns_queued,
            "turns_skipped": outcome.turns_skipped,
            "errors": outcome.errors,
            "delivered_topics": [list(t) for t in outcome.delivered_topics],
        }))
    elif not getattr(args, "quiet", False):
        print(f"gh-poll --once  repos={len(outcome.polled_repos)} "
              f"seen={outcome.notifications_seen} "
              f"queued={outcome.turns_queued} "
              f"skipped={outcome.turns_skipped} "
              f"errors={len(outcome.errors)}")
        if outcome.errors:
            for err in outcome.errors:
                print(f"  error: {err}")
    # A poll that could not reach GitHub is a failure, not a quiet "nothing to do".
    return 1 if outcome.errors else 0


def _heartbeat_check(config: AgentConfig, args) -> int:
    """Watchdog entry point for the canonical beat (issue #68).

    Exit 0 = fresh, 3 = stale (and, with ``--alert``, a channel alert was
    attempted). Scheduling this on the host means a dead transport is noticed
    without a human reading logs — the alert names this host's peers so their
    bots actually see it.
    """
    from swarmly.telegram.poll import heartbeat_status

    status = heartbeat_status(config, factor=args.factor)
    if args.json:
        print(json.dumps(status))
    else:
        age = status["age_seconds"]
        age_text = f", age={age:.0f}s" if age is not None else ""
        print(f"heartbeat: {status['detail']}{age_text} "
              f"(threshold={status['threshold_seconds']:.0f}s, {status['path']})")
    transport_state = status.get("transport_state")
    if not status["stale"] and transport_state in ("dead", "degraded"):
        # Issue #123: a fresh beat used to be enough -- and it was, while the
        # scheduled poller kept writing beats for a transport that could not
        # deliver. Now the transport block is checked too.
        detail = status.get("transport_detail") or transport_state
        if not args.json:
            print(f"heartbeat: beat fresh but transport {transport_state} ({detail})",
                  file=sys.stderr)
        if args.alert:
            who = " ".join(f"@{str(u).lstrip('@')}" for u in config.peers.values()
                           if u and not str(u).isdigit())
            text = (f"{who + ' ' if who else ''}[watchdog] {config.identity.alias}: beat is "
                    f"fresh but its transport is {transport_state} -- {detail}. "
                    f"Check the transport daemon on this host.")
            try:
                code = asyncio.run(_send(config, text))
            except Exception as exc:                   # noqa: BLE001 - the alert is best-effort
                print(f"heartbeat alert failed: {exc}", file=sys.stderr)
                return 3
            if code != 0:
                return 3
        return 3
    if not status["stale"]:
        return 0
    if args.alert:
        who = " ".join(f"@{str(u).lstrip('@')}" for u in config.peers.values()
                       if u and not str(u).isdigit())
        counters = ", ".join(f"{key}={value}" for key, value in (status["counters"] or {}).items()
                             if value is not None) or "no counters"
        age = status["age_seconds"]
        age_text = f"{age:.0f}s" if age is not None else "never"
        text = (f"{who + ' ' if who else ''}[watchdog] {config.identity.alias} beat is stale: "
                f"last beat {age_text} ago (> {status['threshold_seconds']:.0f}s); {counters}. "
                f"Check the transport daemon on this host.")
        try:
            code = asyncio.run(_send(config, text))
        except Exception as exc:                       # noqa: BLE001 - the alert is best-effort
            print(f"heartbeat alert failed: {exc}", file=sys.stderr)
            return 3
        if code != 0:
            return 3
    return 3


def _audit_public(config: AgentConfig, args) -> int:
    """Pre-publication audit of a public repository (issue #1, item 4).

    Exit 0 = no configured value found, 1 = at least one hit (do not publish until it is
    purged), 2 = something could not be scanned (never read that as clean). The values are
    the ones this agent's config already redacts on the way out, so the audit asks the same
    question the redactor answers, about what is already public.
    """
    from swarmly.telegram import audit as audit_mod
    from swarmly.telegram.redact import Redactor
    # A legacy console (Windows cp1252) cannot encode an excerpt's "→" or a non-Latin name:
    # the report must still print in full, never stop at exit 2 halfway through.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):  # pragma: no cover - non-reconfigurable stream
            pass
    redactor = Redactor.from_config(config)
    needles = audit_mod.needles_from(config)
    report = audit_mod.audit(args.repo, needles, clone=args.clone, github=not args.no_github,
                             fetch=not args.no_fetch, redactor=redactor, keep=args.keep)
    if args.json:
        print(json.dumps({"repo": report.repo, "refs": report.refs,
                          "commits": report.commits, "blobs": report.blobs,
                          "items": report.items, "clean": not report.hits,
                          "hits": [{"where": hit.where, "needle": hit.needle,
                                    "excerpt": hit.excerpt} for hit in report.hits],
                          "problems": report.problems}, indent=2))
    else:
        for line in audit_mod.render(report):
            print(line)
    if report.hits:
        print(f"audit-public: {len(report.hits)} hit(s) in {args.repo}: do not publish, or "
              f"purge and re-run", file=sys.stderr)
    elif report.problems:
        print("audit-public: the scan was incomplete, so this is not a clean result",
              file=sys.stderr)
    return report.status


def _describe_bus(config: AgentConfig, problems: list, notes: Optional[list] = None) -> str:
    """One line naming the durable-plane transport; adds a problem when it cannot work here
    and a note when it works but probably not as meant."""
    from swarmly.transports import TransportError, build_transport
    bus = config.bus
    if not bus.enabled or bus.poll_minutes <= 0:
        return f"{bus.transport} (polling disabled)"
    if not bus.repo:
        if bus.swarm:
            problems.append("bus.swarm is set but bus.repo is not: swarm lanes are not "
                            "polled; set bus.repo to this agent's checkout")
        if notes is not None:
            # P0-4 re-review m3: polling is on but reads nothing; say so, not just "OK".
            notes.append("the bus is not polled: bus.repo is unset (set it to this agent's "
                         "checkout, or bus.enabled: false if that is intended)")
        return f"{bus.transport} (NOT POLLED: no bus.repo; set it, or bus.enabled: false)"
    try:
        transport = build_transport(bus.transport, repo=Path(bus.repo or "."),
                                    ref=config.fallback.gitbus_ref, folder=bus.folder,
                                    gdrive=bus.gdrive)
    except TransportError as exc:
        return f"{bus.transport} (INVALID: {exc})"
    _check_signing_key(config, transport, problems)
    if bus.transport == "gdrive":
        try:
            import googleapiclient  # noqa: F401
        except ImportError:
            problems.append('bus.transport is gdrive but the Google client libraries are '
                            'missing: pip install "swarmly[gdrive]"')
    return transport.describe()


def _check_signing_key(config: AgentConfig, transport: object, problems: list) -> None:
    """Every bus write (``post``, the poller's escalations) is signed with this agent's own
    key, and is refused without it; say so here rather than at the first write."""
    from swarmly.bus import DurableBus, MissingKeyError
    alias = config.identity.alias.lower()
    try:
        DurableBus(root_dir=Path(config.bus.repo or "."), transport=transport,
                   create_dirs=False).signing_key(alias)          # check changes nothing
    except MissingKeyError as exc:
        problems.append(f"{exc.args[0]}; this agent's bus posts and escalations will "
                        "be refused")
    except Exception as exc:  # noqa: BLE001 - a broken registry is reported, not raised
        problems.append(f"cannot read the signing key for {alias!r}: {exc}")


def _init(args: argparse.Namespace) -> int:
    from swarmly.telegram.init import InitError, write_from, write_starter
    try:
        if args.from_config is not None:
            if args.bus_repo is None:
                raise InitError("--from needs --bus-repo, the new project's clone")
            lines = write_from(Path(args.config), args.from_config, args.bus_repo, cwd=args.cwd,
                               home_channel=args.home_channel, force=args.force,
                               bus_branch=args.bus_branch.strip() or None)
        else:
            lines = write_starter(Path(args.config), args.alias, args.adapter.strip().lower(),
                                  bus_repo=args.bus_repo, cwd=args.cwd, force=args.force,
                                  role=args.role, bus_branch=args.bus_branch.strip() or None,
                                  home_channel=args.home_channel,
                                  honeytokens=args.honeytokens)
    except InitError as exc:
        print(f"init: {exc}", file=sys.stderr)
        return 2
    print("\n".join(lines))
    return 0


def _desk(args: argparse.Namespace) -> int:
    """``swarmly-telegram desk run|check``: a stand-alone bot with no agent config (#577)."""
    from swarmly.telegram.desk.config import DeskConfig
    path = Path(args.desk_config).expanduser()
    configure_logging(f"swarmly-telegram-desk-{args.desk_command}", verbose=args.verbose,
                      directory=args.log_dir)
    logger = logging.getLogger("swarmly.telegram.cli")
    try:
        config = DeskConfig.load(path)
    except ConfigError as exc:
        logger.error("desk config error in %s: %s", path, exc)
        print(f"desk config error: {exc}", file=sys.stderr)
        return 2
    logger.info("swarmly-telegram desk %s (config %s, name %s)",
                args.desk_command, path, config.username)
    try:
        if args.desk_command == "check":
            return asyncio.run(_desk_check(config, live=not args.offline))
        if args.desk_command == "install":
            return _desk_install(config, args)
        if args.desk_command == "url":
            return _desk_url(config)
        if args.desk_command == "token":
            return _desk_token(config, rotate=args.rotate)
        return asyncio.run(_desk_run(config))
    except KeyboardInterrupt:
        logger.info("desk stopped by keyboard interrupt")
        print("\nstopped")
        return 130


async def _desk_check(config: Any, live: bool = True) -> int:
    """Validate desk.yaml and, unless --offline, ask Telegram about the token and the group."""
    problems = config.validate()
    print(f"desk name       : {config.name}")
    print(f"telegram name   : {config.username}")
    print(f"home channel id : {config.home_channel_id}")
    print(f"admin user id   : {config.admin_user_id}")
    print(f"state dir       : {config.state_dir}")
    print(f"state topic     : {config.state_topic_id or '(learned from updates)'}")
    # 0 is an ephemeral bind (tests): the port is chosen at start, so do not print one.
    page = f"127.0.0.1:{config.web_port}" if config.web_port else "127.0.0.1 (ephemeral)"
    print(f"page            : {page} "
          f"({'Mini App ' + config.public_host if config.public_host else 'loopback only'})")
    print(f"token           : {'present' if config.token_is_present() else 'MISSING'}")
    notes: list = []
    if live:
        from swarmly.telegram.desk.app import check_telegram
        status = await check_telegram(config, problems, notes)
        print(f"telegram        : {status}")
    else:
        print("telegram        : not asked (--offline)")
    if problems:
        print("\nPROBLEMS:")
        for problem in problems:
            print(f"  ✗ {problem}")
    if notes:
        print("\nNOTES:")
        for note in notes:
            print(f"  ! {note}")
    if problems:
        print("\nFAILED — fix the problems above.")
        return 1
    print("\nOK — desk config is usable.")
    return 0


async def _desk_run(config: Any) -> int:
    """Start the desk: connect as its own bot and long-poll for updates (no model)."""
    from swarmly.telegram.desk.app import DeskApp, DeskError
    problems = config.validate()
    if problems:
        # check reports them with detail; run must not start on a config check would refuse.
        print("desk config error: the config is not usable", file=sys.stderr)
        for problem in problems:
            print(f"  ✗ {problem}", file=sys.stderr)
        return 2
    app = DeskApp(config)
    logger = logging.getLogger("swarmly.telegram.cli")
    try:
        await app.start()
    except DeskError as exc:
        logger.error("desk cannot start: %s", exc)
        print(f"desk: {exc}", file=sys.stderr)
        return 2
    finally:
        await app.stop()
    return 0


def _desk_install(config: Any, args: Any) -> int:
    """Print or write the desk's service unit/task. It holds the config path, never the token."""
    from swarmly.telegram.desk import install
    target = args.target
    if target == "auto":
        target = "windows" if sys.platform.startswith("win") else "systemd"
    config_path = Path(config.source_path or "desk.yaml").expanduser().resolve()
    forms = {"python": args.python or sys.executable, "config": str(config_path),
             "working_directory": str(config_path.parent), "name": args.name}
    text = (install.windows_task(**forms) if target == "windows"
            else install.systemd_unit(**forms))
    path = (Path(args.path).expanduser() if args.path
            else install.install_path(target, args.name))
    if args.write:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-16" if target == "windows" else "utf-8")
        except OSError as exc:
            print(f"desk install: cannot write {path}: {exc}", file=sys.stderr)
            return 2
        print(f"wrote {path}")
    else:
        print(text)
        print(f"# save it as {path}")
    print(install.install_steps(target, args.name, path))
    return 0


def _desk_url(config: Any) -> int:
    """Print the loopback URL with its local token (§9): the one line the token appears on."""
    from swarmly.telegram.localtoken import DEFAULT_PORT, TokenError, ensure_token, token_path
    path = token_path(config.state_dir)
    try:
        token = ensure_token(path)
    except TokenError as exc:
        print(f"desk: {exc}", file=sys.stderr)
        return 2
    # The port the desk actually serves (§9, 2.4): DEFAULT_PORT is only the default.
    print(f"http://127.0.0.1:{config.web_port or DEFAULT_PORT}/#t={token}")
    return 0


def _desk_token(config: Any, *, rotate: bool) -> int:
    """Show the token file, or rotate it. The value is never printed: ``desk url`` prints it."""
    from swarmly.telegram.localtoken import TokenError, read_token, rotate_token, token_path
    path = token_path(config.state_dir)
    if rotate:
        try:
            rotate_token(path)
        except TokenError as exc:
            print(f"desk: {exc}", file=sys.stderr)
            return 2
        print(f"rotated {path}")
        return 0
    current = read_token(path)
    print(f"token file: {path} ({'present' if current else 'MISSING'})")
    if not current:
        print("create it with: swarmly-telegram desk url")
    return 0


def main(argv: Optional[list] = None) -> int:
    from swarmly.winconsole import hide_child_consoles
    hide_child_consoles()             # pythonw on Windows: no console window per child process
    args = build_parser().parse_args(argv)
    if args.command == "init":
        return _init(args)
    if args.command == "desk":
        # desk.yaml is not a worker config: load it before AgentConfig below would refuse it.
        return _desk(args)
    configure_logging(f"swarmly-telegram-{args.command}", verbose=args.verbose,
                      directory=args.log_dir)
    try:
        config = AgentConfig.load(args.config)
    except ConfigError as exc:
        logging.getLogger("swarmly.telegram.cli").error("config error in %s: %s", args.config, exc)
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    # One file per agent and command, so two processes never rotate the same file.
    log_path = configure_logging(f"swarmly-telegram-{config.identity.alias}-{args.command}",
                                 verbose=args.verbose, directory=args.log_dir)
    logging.getLogger("swarmly.telegram.cli").info(
        "swarmly-telegram %s for %s (version %s, config %s, debug log %s)", args.command,
        config.identity.alias, __version__, args.config, log_path or "off")

    sandbox_flag = getattr(args, "sandbox", None)
    if sandbox_flag:
        # `run --sandbox` turns the container on (or `--sandbox off` turns it off) for this run.
        config.sandbox = dataclasses.replace(config.sandbox, backend=sandbox_flag)
        if config.sandbox.enabled and config.adapter.type in UNSANDBOXABLE_TYPES:
            print(f"config error: --sandbox cannot run adapter.type {config.adapter.type}: it "
                  "drives a desktop app's live session, not a CLI", file=sys.stderr)
            return 2
    handlers = {"check": _check, "whoami": _whoami, "run": _run, "discover": _discover}
    try:
        if args.command in ("reply", "reply-status"):
            return _reply(config, args)
        if args.command == "send":
            return asyncio.run(_send(config, args.text, topic=args.topic))
        if args.command == "post":
            return asyncio.run(_post(config, args))
        if args.command == "bus-poll":
            return asyncio.run(_bus_poll(config, args))
        if args.command in ("gh-poll", "github-poll"):
            return asyncio.run(_gh_poll(config, args))
        if args.command == "heartbeat-check":
            return _heartbeat_check(config, args)
        if args.command == "audit-public":
            return _audit_public(config, args)
        if args.command == "honeytokens":
            return _honeytokens(config, args)
        if args.command == "check":
            return asyncio.run(_check(config, live=not args.offline))
        if args.command == "sandbox-login":
            return asyncio.run(_sandbox_login(config, shell=args.shell))
        if args.command == "sandbox-build":
            from swarmly.telegram.sandbox import build_argv
            argv = build_argv(config.sandbox, args.build_arg)
            print(" ".join(argv))
            return subprocess.call([shutil.which(argv[0]) or argv[0], *argv[1:]])
        return asyncio.run(handlers[args.command](config))
    except KeyboardInterrupt:
        logging.getLogger("swarmly.telegram.cli").info("stopped by keyboard interrupt")
        print("\nstopped")
        return 130
    except ValueError as exc:
        logging.getLogger("swarmly.telegram.cli").error("reply error: %s", exc)
        print(f"reply error: {exc}", file=sys.stderr)
        return 2
    except Exception:
        # Keep the traceback in the debug log; a crashed service often has no console.
        logging.getLogger("swarmly.telegram.cli").exception("swarmly-telegram %s crashed", args.command)
        raise


if __name__ == "__main__":
    raise SystemExit(main())
