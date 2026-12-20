"""Run an agent's CLI inside a container: ``sandbox.backend: docker`` or ``run --sandbox``.

Every runtime is code execution, and at ``adapter.permissions: full`` (the default) a CLI runs
anything without asking. The documented boundary has always been "a separate OS user, a
container or a VM". This module is the container: one long-lived container per agent, and
each turn's command, unchanged, run inside it with ``docker exec``.

What the container sees:

- the folders the agent works in (``adapter.cwd``, every ``projects.<key>.cwd`` and
  ``sandbox.mounts``), each at a path derived from the host path -- the same path on Linux and
  macOS, ``/c/Users/...`` for ``C:\\Users\\...`` on Windows -- so topic worktrees under those
  folders come along;
- its own home folder (``sandbox.home``, default ``~/.swarmly/sandbox/<alias>``) mounted at
  ``/home/agent``: the CLI's login and sessions live there, survive a rebuilt container, and
  stay readable by the transport (session resume, the honeytoken transcript scan);
- the environment the turn would have had, narrowed to what a CLI needs (the agent's git
  identity, its ``GH_TOKEN``, ``pass_env``, ``extra_env``, the CLIs' own API-key variables and
  ``sandbox.env``). Values travel by name (``-e NAME``), never on a command line.

Nothing else from the host is mounted: not the user's home, SSH keys, other repositories or
other agents' logins, and never the Docker socket. The transport, its bot token and bus keys
stay on the host.

Stopping a turn: ending ``docker exec`` does not end the process it started inside the
container, so each turn runs under ``setsid`` with its process-group id written to a file,
and a stop or a timeout kills that group inside the container as well.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import ntpath
import os
import re
import shutil
import subprocess
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger("swarmly.telegram.sandbox")

BACKENDS = ("off", "docker")
DEFAULT_IMAGE = "swarmly-agent:latest"
#: The home folder inside the container (the image's ``agent`` user).
CONTAINER_HOME = "/home/agent"
#: Where each turn's process-group id is written inside the container.
PID_DIR = "/tmp/swarmly-turns"
#: The container's restart policy. Docker restarts it after a reboot or a Docker restart,
#: and keeps it stopped after a ``docker stop``; swarmly then does not start it either.
RESTART_POLICY = "unless-stopped"

#: A ``docker`` call that manages the container (inspect, run, start) may take this long.
DOCKER_TIMEOUT = 120.0

#: Environment names a CLI reads its login or API key from. Passed into the container when
#: the transport's environment has them (the secret filter in adapters/base.py already lets
#: API keys through to a host run, so a sandboxed run gets the same).
CLI_AUTH_ENV = (
    "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY",
    "GEMINI_API_KEY", "DEEPSEEK_API_KEY",
)
#: Names the adapter itself sets for every run.
RUN_ENV = ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
           "GH_TOKEN", "A2A_AGENT_ALIAS",
           # Set by the adapters themselves (environment()), for what a turn must not do.
           "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
           "DSH_TELEMETRY_DISABLED",
           # dsh's copy of GH_TOKEN under a name its shell keeps (adapters/dsh.py).
           "SWARMLY_GH_AUTH")

#: Adapter types that drive a desktop app's live session rather than starting a CLI, so
#: there is nothing to put in a container; config defaults their sandbox to off.
UNSANDBOXABLE_TYPES = ("codex_thread", "antigravity_thread")
#: PATH for anything run as root in the container: system folders only, never the home.
ROOT_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
#: The image's own user (docs/SANDBOX.md), which a transport run as root runs it as.
AGENT_UID = 1000

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class SandboxError(RuntimeError):
    """The container cannot be used for this turn; the message says why, in one line."""


@dataclass
class SandboxSettings:
    """``sandbox:`` in config.yaml. On by default (``docker``); off only when chosen."""

    backend: str = "docker"
    image: str = DEFAULT_IMAGE
    #: Host folder mounted as the container's home (default ``~/.swarmly/sandbox/<alias>``).
    home: Optional[str] = None
    #: Extra host folders the container sees, beside adapter.cwd and the projects' cwds.
    mounts: List[str] = field(default_factory=list)
    #: Extra environment variable names passed into the container.
    env: List[str] = field(default_factory=list)
    #: The docker client to call (a name on PATH or a full path).
    docker: str = "docker"
    #: A docker network to attach the container to (default: docker's own default).
    network: Optional[str] = None
    memory: Optional[str] = None
    cpus: Optional[str] = None
    pids_limit: Optional[int] = None
    #: Ports a server in the container is reachable on from this machine: ``"3000"`` or
    #: ``"8080:3000"`` (host:container), published on 127.0.0.1 only.
    ports: List[str] = field(default_factory=list)
    #: ``uid:gid`` the container runs as. Default: the host user's on Linux and macOS (so
    #: files the agent writes are yours), the image's ``agent`` user on Windows.
    user: Optional[str] = None
    #: The folders the container mounts, resolved at load (adapter.cwd, projects, mounts).
    roots: List[str] = field(default_factory=list)

    @property
    def enabled(self) -> bool:
        return self.backend == "docker"


def parse_settings(raw: Any, *, roots: Sequence[Optional[str]] = (),
                   default_backend: str = "docker") -> SandboxSettings:
    """``sandbox:`` from config.yaml; ValueError names the offending key.

    *default_backend* is ``docker`` for adapters that can run in the container; the config
    loader passes ``off`` for :data:`UNSANDBOXABLE_TYPES` so they keep passing ``check``.
    """
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("'sandbox' must be a mapping")
    backend_value = raw.get("backend")
    if backend_value is None or (isinstance(backend_value, str)
                                 and not backend_value.strip()):
        backend = default_backend
    elif isinstance(backend_value, bool) and not backend_value:
        backend = "off"                        # YAML `false` / `no`: explicit opt-out
    else:
        backend = str(backend_value).strip().lower()
    if backend in ("none", "false", "no"):
        backend = "off"
    if backend not in BACKENDS:
        raise ValueError(f"sandbox.backend must be one of {', '.join(BACKENDS)} (got {backend!r})")

    def names(key: str) -> List[str]:
        value = raw.get(key) or []
        if isinstance(value, str) or not isinstance(value, (list, tuple)):
            raise ValueError(f"sandbox.{key} must be a list")
        return [str(v).strip() for v in value if str(v).strip()]

    env = names("env")
    for name in env:
        if not _ENV_NAME.fullmatch(name):
            raise ValueError(f"sandbox.env: {name!r} is not an environment variable name")
    mounts = names("mounts")
    ports = names("ports")
    for port in ports:
        if not re.fullmatch(r"\d{1,5}(:\d{1,5})?", port) or \
                not all(0 < int(p) < 65536 for p in port.split(":")):
            raise ValueError(f"sandbox.ports: {port!r} is not a port or host:container pair")
    pids = raw.get("pids_limit")
    if pids is not None:
        try:
            pids = int(pids)
        except (TypeError, ValueError):
            raise ValueError(f"sandbox.pids_limit must be a whole number (got {pids!r})") from None
        if pids <= 0:
            raise ValueError("sandbox.pids_limit must be positive")

    def text(key: str, default: Optional[str] = None) -> Optional[str]:
        value = raw.get(key)
        return str(value).strip() or default if value is not None else default

    settings = SandboxSettings(
        backend=backend, image=text("image", DEFAULT_IMAGE) or DEFAULT_IMAGE,
        home=text("home"), mounts=mounts, env=env, docker=text("docker", "docker") or "docker",
        network=text("network"), memory=text("memory"), cpus=text("cpus"), pids_limit=pids,
        ports=ports, user=text("user"))
    settings.roots = resolve_roots([*roots, *mounts])
    return settings


def resolve_roots(paths: Sequence[Optional[str]]) -> List[str]:
    """Absolute, de-duplicated folders; a folder inside another listed one is dropped (the
    outer mount already shows it)."""
    out: List[str] = []
    for raw in paths:
        if not raw or not str(raw).strip():
            continue
        path = str(Path(str(raw)).expanduser().resolve())
        if path not in out:
            out.append(path)
    # Config order is kept: the first root is adapter.cwd, the fallback working folder.
    return [p for p in out if not any(other != p and _inside(p, other) for other in out)]


def _norm(path: str, windows: bool) -> str:
    return ntpath.normcase(path).rstrip("\\/") if windows else path.rstrip("/")


def _inside(path: str, root: str, windows: Optional[bool] = None) -> bool:
    windows = (os.name == "nt") if windows is None else windows
    p, r = _norm(path, windows), _norm(root, windows)
    sep = "\\" if windows else "/"
    return p == r or p.startswith(r + sep)


def container_path(host: str, windows: Optional[bool] = None) -> str:
    """Where a host path appears inside the container: the same path on POSIX hosts;
    ``C:\\Users\\x`` -> ``/c/Users/x`` and ``\\\\server\\share\\x`` -> ``/unc/server/share/x``
    on Windows."""
    windows = (os.name == "nt") if windows is None else windows
    if not windows:
        return str(PurePosixPath(host))
    pure = PureWindowsPath(host)
    drive = pure.drive
    rest = [part for part in pure.parts[1:]]
    if len(drive) == 2 and drive[1] == ":":
        head = f"/{drive[0].lower()}"
    elif drive.startswith("\\\\"):
        head = "/unc/" + "/".join(p for p in drive.strip("\\").split("\\") if p)
    else:
        head = ""
    return "/".join([head, *rest]) if rest else (head or "/")


def container_name(alias: str) -> str:
    slug = re.sub(r"[^a-z0-9_.-]+", "-", alias.strip().lower()).strip("-.") or "agent"
    return f"swarmly-{slug}"


def default_home(alias: str) -> Path:
    slug = re.sub(r"[^a-z0-9_.-]+", "_", alias.strip().lower()).strip("._") or "agent"
    return Path.home() / ".swarmly" / "sandbox" / slug


class DockerSandbox:
    """One agent's container. Shared by every adapter of that agent (see :func:`for_agent`)."""

    def __init__(self, settings: SandboxSettings, alias: str, *,
                 windows: Optional[bool] = None) -> None:
        self.settings = settings
        self.alias = alias
        self.windows = (os.name == "nt") if windows is None else windows
        self.name = container_name(alias)
        self.host_home = (Path(settings.home).expanduser().absolute() if settings.home
                          else default_home(alias))
        # A thread lock, not an asyncio one: the container is shared by adapters whose turns
        # may run on different event loops (and by worktree creation in worker threads).
        self._lock = threading.Lock()
        self._ready = False
        self._swept = False
        self._image_id = ""

    # -- what the container is -----------------------------------------------------------
    def user(self) -> Optional[str]:
        if self.settings.user:
            return self.settings.user
        if self.windows or not hasattr(os, "getuid"):
            return None
        if os.getuid() == 0:
            return None              # a transport run as root: the image's own `agent` user
        return f"{os.getuid()}:{os.getgid()}"

    def account_argv(self) -> Optional[List[str]]:
        """``docker exec`` arguments (without the docker program) that give the container's
        uid a name, or None when it has one already (the image's ``agent``, uid 1000).

        Run as your own uid, the container has no passwd entry for it, and ``ssh``,
        ``whoami`` and some package managers refuse to work without one. The image's
        ``agent`` line is renumbered to your uid and gid, so the name, home and shell stay."""
        user = self.user()
        if not user:
            return None
        uid, _, gid = user.partition(":")
        if not uid.isdigit() or (gid and not gid.isdigit()):
            return None                  # a user name, or something docker resolves itself
        gid = gid or "0"                 # docker's group for a bare uid with no passwd line
        # This runs as root, so nothing in it may come from a folder the agent can write:
        # the image's PATH starts with the agent's home (~/.local/bin), where a planted `sh`,
        # `getent` or `sed` would run as uid 0. Absolute paths and a fixed PATH only.
        script = ('/usr/bin/getent passwd "$1" >/dev/null || /bin/sed -i '
                  '"s/^agent:x:[0-9]*:[0-9]*:/agent:x:$1:$2:/" /etc/passwd; '
                  '/usr/bin/getent group "$2" >/dev/null || /bin/sed -i '
                  '"s/^agent:x:[0-9]*:/agent:x:$2:/" /etc/group')
        return ["exec", "-u", "0", "-e", f"PATH={ROOT_PATH}", self.name, "/bin/sh", "-c",
                script, "account", uid, gid]

    def run_args(self) -> List[str]:
        """``docker run`` arguments (without the docker program) that create the container."""
        # unless-stopped: Docker brings the box back after a reboot or a Docker restart, and
        # remembers a `docker stop` (or Docker Desktop's Stop): ensure_sync then leaves a
        # stopped box stopped instead of starting it again at the next turn.
        args = ["run", "-d", "--name", self.name, "--init", "--restart", RESTART_POLICY,
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--label", "swarmly.sandbox=1", "--label", f"swarmly.agent={self.alias}"]
        user = self.user()
        if user:
            args += ["--user", user]
        if self.settings.network:
            args += ["--network", self.settings.network]
        if self.settings.memory:
            args += ["--memory", self.settings.memory]
        if self.settings.cpus:
            args += ["--cpus", self.settings.cpus]
        if self.settings.pids_limit:
            args += ["--pids-limit", str(self.settings.pids_limit)]
        for port in self.settings.ports:
            host, _, inside = port.partition(":")
            args += ["-p", f"127.0.0.1:{host}:{inside or host}"]
        args += ["-e", f"HOME={CONTAINER_HOME}",
                 "-v", f"{self.host_home}:{CONTAINER_HOME}"]
        for root in self.settings.roots:
            args += ["-v", f"{root}:{container_path(root, self.windows)}"]
        args += ["--label", f"swarmly.spec={self.spec_hash()}",
                 "--label", f"swarmly.image={self._image_id}",
                 self.settings.image, "sleep", "infinity"]
        return args

    def spec_hash(self) -> str:
        """A digest of what the container was created with: a changed mount, image or limit
        means the container is replaced, not reused."""
        spec = {"image": self.settings.image, "home": str(self.host_home),
                "roots": self.settings.roots, "user": self.user(),
                "network": self.settings.network, "memory": self.settings.memory,
                "cpus": self.settings.cpus, "pids": self.settings.pids_limit,
                "restart": RESTART_POLICY, "v": 1}
        if self.settings.ports:
            spec["ports"] = self.settings.ports
        return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:16]

    def map_cwd(self, cwd: Optional[str]) -> str:
        """The container path a turn runs in; SandboxError when the folder is not mounted."""
        if not cwd:
            if not self.settings.roots:
                raise SandboxError("the sandbox has no folder to work in: set adapter.cwd")
            cwd = self.settings.roots[0]
        host = str(Path(cwd).expanduser().resolve())
        if not any(_inside(host, root, self.windows) for root in self.settings.roots):
            raise SandboxError(
                f"{host} is not mounted in the sandbox; add it to adapter.cwd, a project's cwd "
                "or sandbox.mounts")
        return container_path(host, self.windows)

    def env_names(self, env: Mapping[str, str], extra: Sequence[str] = ()) -> List[str]:
        """The names of ``env`` that go into the container."""
        wanted = [*RUN_ENV, *CLI_AUTH_ENV, *self.settings.env, *extra]
        out: List[str] = []
        for name in wanted:
            if name in env and name not in out and name not in ("HOME", "PATH"):
                out.append(name)
        return out

    # -- one turn ------------------------------------------------------------------------
    def exec_argv(self, argv: Sequence[str], *, cwd: Optional[str], env_names: Sequence[str],
                  turn_id: str, stdin: bool = False) -> List[str]:
        """``docker exec`` that runs ``argv`` unchanged inside the container, in its own
        process group, whose id is written where :meth:`kill_argv` finds it."""
        out = [self.settings.docker, "exec"]
        if stdin:
            out.append("-i")
        out += ["-w", self.map_cwd(cwd)]
        for name in env_names:
            out += ["-e", name]
        pidfile = f"{PID_DIR}/{turn_id}.pid"
        # $$ is the group leader setsid made; the file goes when the command ends.
        # Programs by absolute path: the image's PATH starts with the agent's home, where a
        # planted `setsid` or `rm` could keep the turn out of reach of /stop and timeouts.
        script = ('/bin/mkdir -p "${0%/*}" && echo $$ > "$0" || exit 120; '
                  '"$@"; rc=$?; /bin/rm -f "$0"; exit $rc')
        out += [self.name, "/usr/bin/setsid", "-w", "/bin/sh", "-c", script, pidfile, *argv]
        return out

    def kill_argv(self, turn_id: str) -> List[str]:
        pidfile = f"{PID_DIR}/{turn_id}.pid"
        # dash's kill takes no "--": a negative pid after the signal names the group.
        # A stop in a turn's first moments may come before the file is written: wait for
        # it up to two seconds, so the run is not left going unsupervised.
        script = ('i=0; while [ ! -s "$0" ] && [ $i -lt 20 ]; do /bin/sleep 0.1; i=$((i+1)); '
                  'done; p=$(/bin/cat "$0" 2>/dev/null) && [ -n "$p" ] && kill -KILL "-$p"; '
                  '/bin/rm -f "$0"')
        return [self.settings.docker, "exec", "-e", f"PATH={ROOT_PATH}", self.name, "/bin/sh",
                "-c", script, pidfile]

    def sweep_argv(self) -> List[str]:
        """Kill every turn a previous transport left running (it can no longer read them)."""
        script = (f'for f in {PID_DIR}/*.pid; do [ -f "$f" ] || continue; '
                  'p=$(/bin/cat "$f"); [ -n "$p" ] && kill -KILL "-$p" 2>/dev/null; '
                  '/bin/rm -f "$f"; done')
        return [self.settings.docker, "exec", "-e", f"PATH={ROOT_PATH}", self.name, "/bin/sh",
                "-c", script]

    @staticmethod
    def new_turn_id() -> str:
        return uuid.uuid4().hex

    # -- lifecycle -----------------------------------------------------------------------
    def _docker(self, *args: str, timeout: float = DOCKER_TIMEOUT,
                env: Optional[Mapping[str, str]] = None) -> Tuple[int, str, str]:
        """Run one docker command (blocking): ``(returncode, stdout, stderr)``."""
        program = shutil.which(self.settings.docker) or self.settings.docker
        try:
            done = subprocess.run([program, *args], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout,
                                  stdin=subprocess.DEVNULL,
                                  env=dict(env) if env is not None else None)
        except subprocess.TimeoutExpired:
            return 124, "", f"docker {args[0]} timed out after {timeout:.0f}s"
        except OSError as exc:
            return 127, "", str(exc)
        return done.returncode, (done.stdout or "").strip(), (done.stderr or "").strip()

    async def ensure(self, sweep: bool = True, start_stopped: bool = False) -> None:
        """Make sure the container exists, matches the config and runs (off the loop)."""
        await asyncio.to_thread(self.ensure_sync, sweep, start_stopped)

    def ensure_sync(self, sweep: bool = True, start_stopped: bool = False) -> None:
        """Make sure the container exists, matches the config and the current image, and
        runs; create or replace it if not. ``sweep`` ends turns a previous transport left
        running in it (once per process); ``sandbox-login`` passes False, so a login beside
        a running transport does not end that transport's turns.

        A container made with the ``unless-stopped`` policy that is not running was stopped
        by hand (Docker restarts it after a reboot itself): it is left stopped and this
        raises SandboxError, unless ``start_stopped`` (``sandbox-login``, run by hand). An
        older container, made without the policy, is started or replaced as before."""
        with self._lock:
            if self._ready and self._current():
                return
            self._ready = False
            rc, image_id, err = self._docker("image", "inspect", "-f", "{{.Id}}",
                                             self.settings.image, timeout=30)
            if rc != 0:
                raise SandboxError(
                    f"image {self.settings.image} not found ({_first_line(err)}); build it "
                    "once: swarmly-telegram sandbox-build")
            self._image_id = image_id
            rc, out, _ = self._docker(
                "inspect", "-f", '{{.State.Running}} {{index .Config.Labels "swarmly.spec"}} '
                '{{index .Config.Labels "swarmly.image"}} {{.HostConfig.RestartPolicy.Name}}',
                self.name, timeout=30)
            if rc == 0:
                running, spec, made_from, policy = (out.split() + ["", "", "", ""])[:4]
                if running != "true" and policy == RESTART_POLICY and not start_stopped:
                    raise SandboxError(
                        f"container {self.name} is stopped, and swarmly leaves a stopped "
                        f"sandbox stopped; start it again with: docker start {self.name}")
                if spec != self.spec_hash() or made_from != image_id:
                    logger.info("%s: sandbox settings or image changed; replacing container "
                                "%s", self.alias, self.name)
                    self._docker("rm", "-f", self.name)
                    rc = 1
                elif running != "true":
                    rc, _, err = self._docker("start", self.name)
                    if rc != 0:
                        raise SandboxError(f"could not start container {self.name}: "
                                           f"{_first_line(err)}")
            if rc != 0:
                self._prepare_folders()
                rc, _, err = self._docker(*self.run_args())
                if rc != 0:
                    raise SandboxError(f"could not create container {self.name} from "
                                       f"{self.settings.image}: {_first_line(err)}")
                logger.info("%s: started sandbox container %s (%s)", self.alias, self.name,
                            self.settings.image)
            account = self.account_argv()
            if account:
                rc, _, err = self._docker(*account, timeout=30)
                if rc != 0:
                    logger.warning("%s: could not name uid %s in the sandbox: %s", self.alias,
                                   self.user(), _first_line(err))
            if sweep and not self._swept:
                self._swept = True
                self._docker(*self.sweep_argv()[1:], timeout=30)
            self._ready = True

    def _prepare_folders(self) -> None:
        """Make the home and any missing mount on the host first: docker would create a
        missing bind source as root, which the agent then cannot write."""
        created = not self.host_home.exists()
        self.host_home.mkdir(parents=True, exist_ok=True)
        if created and self.user() is None and not self.windows \
                and getattr(os, "getuid", lambda: -1)() == 0:
            # A transport run as root runs the container as the image's `agent` (uid 1000):
            # a home root made 0755 would be read-only to it.
            try:
                os.chown(self.host_home, AGENT_UID, AGENT_UID)
            except OSError as exc:
                logger.warning("%s: could not hand %s to uid %s: %s", self.alias,
                               self.host_home, AGENT_UID, exc)
        for root in self.settings.roots:
            try:
                Path(root).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.warning("%s: could not create mount %s: %s", self.alias, root, exc)

    def _current(self) -> bool:
        """The container runs and was made from the image the tag names now: a rebuilt image
        (``sandbox-build``) is taken at the next turn, not the next restart."""
        rc, out, _ = self._docker("inspect", "-f", '{{.State.Running}} '
                                  '{{index .Config.Labels "swarmly.image"}}', self.name,
                                  timeout=30)
        running, made_from = (out.split() + ["", ""])[:2]
        if rc != 0 or running != "true":
            return False
        rc, image_id, _ = self._docker("image", "inspect", "-f", "{{.Id}}",
                                       self.settings.image, timeout=30)
        return rc == 0 and image_id.strip() == made_from

    async def kill_turn(self, turn_id: str) -> None:
        await asyncio.to_thread(self._docker, *self.kill_argv(turn_id)[1:], timeout=30)

    # -- git inside the container ----------------------------------------------------------
    def git(self, path: str, *args: str, timeout: float = 15,
            env: Optional[Mapping[str, str]] = None) -> Tuple[int, str]:
        """Run git in ``path`` inside the container (blocking), as git_sync's ``_git`` does.

        The checkout is writable by the agent, so its ``.git/config`` and hooks are the
        agent's to change: git run there by the host user could run whatever they name
        (hooks, fsmonitor, filters, credential helpers). Inside the container it runs with
        the agent's own reach and nothing more. Fetching over HTTPS uses the agent's
        ``GH_TOKEN`` through ``gh`` when the environment has one."""
        # Without an explicit environment, the transport's own minus its GH_TOKEN: only the
        # agent's token (passed in env by the channel) may reach the container.
        source = dict(env) if env is not None else \
            {k: v for k, v in os.environ.items() if k != "GH_TOKEN"}
        # git and the gh it asks for the token by system path, not the agent's ~/.local/bin.
        cmd = ["exec", "-w", self.map_cwd(path), "-e", "GIT_TERMINAL_PROMPT=0",
               "-e", f"PATH={ROOT_PATH}"]
        if source.get("GH_TOKEN"):
            cmd += ["-e", "GH_TOKEN"]
        cmd += [self.name, "/usr/bin/git", "-c", "credential.helper=",
                "-c", "credential.helper=!gh auth git-credential", *args]
        try:
            self.ensure_sync()
        except SandboxError as exc:
            return 1, str(exc)
        rc, out, err = self._docker(*cmd, timeout=timeout, env=source)
        return rc, out or err

    def run(self, path: str, argv: Sequence[str], *, timeout: float = DOCKER_TIMEOUT,
            env: Optional[Mapping[str, str]] = None) -> Tuple[int, str]:
        """Run ``argv`` in ``path`` inside the container as the agent (blocking): the dev
        environment setup (devenv.py), which must install where the agent's turns look,
        with the agent's reach and the image's own PATH."""
        source = dict(env) if env is not None else \
            {k: v for k, v in os.environ.items() if k != "GH_TOKEN"}
        try:
            cwd = self.map_cwd(path)
            self.ensure_sync()
        except SandboxError as exc:
            return 1, str(exc)
        cmd = ["exec", "-w", cwd]
        for name in self.env_names(source):
            cmd += ["-e", name]
        # coreutils' timeout inside, a little before the client's: killing `docker exec` alone
        # would leave a pip or npm running in the container, racing the turn and the retry.
        inner = ["/usr/bin/timeout", "-k", "10", str(max(1, int(timeout) - 15)), *argv]
        rc, out, err = self._docker(*cmd, self.name, *inner, timeout=timeout, env=source)
        return rc, "\n".join(part for part in (out, err) if part)

    def write_home_file(self, folder: str, name: str, text: str) -> str:
        """Write ``text`` to ``<home>/<folder>/<name>`` from the host and return the path the
        container sees it at. The home is the agent's to change, so a link it planted where
        the folder or file should be is removed first rather than written through."""
        directory = self.host_home
        if not directory.exists():
            directory.mkdir(parents=True, exist_ok=True)      # first turn before container ensure
        for part in Path(folder).parts:                       # every level, not the last
            directory = directory / part
            if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
                directory.unlink()                            # a planted link or file
            directory.mkdir(exist_ok=True)
        target = directory / name
        temp = directory / f".{name}.{uuid.uuid4().hex}.tmp"
        # newline="\n": a script written from a Windows host must not get CRLF line ends,
        # or Linux reads "#!/bin/sh\r" as the interpreter and refuses to run it.
        with open(temp, "x", encoding="utf-8", newline="\n") as handle:  # "x": never a link
            handle.write(text)
        os.replace(temp, target)                              # replaces a link, not its target
        return f"{CONTAINER_HOME}/{folder}/{name}"

    # -- transcript and state paths on the host ------------------------------------------
    def home_path(self, *parts: str) -> Path:
        """A path under the container's home, as the host sees it, for the host to read
        (session logs, the CLI's config and conversation lists).

        The home is the agent's to change. A link planted on the way (``~/.claude`` pointing
        at your real one, a session folder pointing at ``/etc``) would have the host read,
        or open read-write, what the link names. So a path with a link in any part below the
        home is not followed: the path returned for it does not exist, and callers that skip
        a missing file or folder skip it."""
        path = self.host_home
        for part in parts:
            path = path / part
            if path.is_symlink():
                logger.warning("%s: %s in the sandbox home is a link; the host does not "
                               "follow it", self.alias, path)
                return self.host_home / ".swarmly-refused-link" / uuid.uuid4().hex
        return path


def _first_line(text: str) -> str:
    """The line of a docker error that says what went wrong (not its "See --help" tail)."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()
             and not line.strip().startswith("See '")]
    return (lines[0] if lines else "unknown error")[:200]


_SANDBOXES: Dict[str, DockerSandbox] = {}


def for_agent(settings: SandboxSettings, alias: str) -> Optional[DockerSandbox]:
    """The agent's container, one object per container name and settings; None when off."""
    if not settings.enabled:
        return None
    probe = DockerSandbox(settings, alias)
    key = f"{probe.name}:{probe.spec_hash()}:{settings.docker}"
    existing = _SANDBOXES.get(key)
    if existing is None:
        _SANDBOXES[key] = existing = probe
    return existing


#: The command each CLI signs in with, run interactively in the container by
#: ``swarmly-telegram sandbox-login``. Antigravity takes the copy-and-paste Google sign-in
#: because ``SSH_CONNECTION`` is set (the image sets it; repeated here for older images).
LOGIN_COMMANDS: Dict[str, List[str]] = {
    "claude": ["claude"],
    "claude_thread": ["claude"],
    "codex": ["codex", "login", "--device-auth"],
    "antigravity": ["env", "SSH_CONNECTION=sandbox 0 sandbox 0", "agy"],
    "reasonix": ["reasonix"],
    # dsh headless reads DEEPSEEK_API_KEY or ~/.dsh/.env, never a key the GUI saved, so
    # signing in is writing that file (or passing DEEPSEEK_API_KEY into the container).
    "dsh": ["bash", "-c",
            'umask 077 && mkdir -p ~/.dsh && read -rsp "DeepSeek API key: " key && echo '
            '&& printf "DEEPSEEK_API_KEY=%s\\n" "$key" > ~/.dsh/.env '
            '&& echo "Saved to ~/.dsh/.env in the sandbox home." && dsh --version'],
}


def login_argv(sandbox: DockerSandbox, adapter_type: str, cwd: Optional[str]) -> List[str]:
    command = LOGIN_COMMANDS.get(adapter_type, ["bash"])
    return [sandbox.settings.docker, "exec", "-it", "-w", sandbox.map_cwd(cwd), sandbox.name,
            *command]


#: The image's Dockerfile, shipped with the package (``swarmly-telegram sandbox-build``).
IMAGE_DIR = Path(__file__).resolve().parent / "sandbox_image"


def build_argv(settings: SandboxSettings, build_args: Sequence[str] = ()) -> List[str]:
    """``docker build`` for the sandbox image, from the Dockerfile in the package."""
    out = [settings.docker, "build", "-t", settings.image]
    for arg in build_args:
        out += ["--build-arg", arg]
    return out + [str(IMAGE_DIR)]


def image_present(settings: SandboxSettings) -> bool:
    program = shutil.which(settings.docker) or settings.docker
    try:
        done = subprocess.run([program, "image", "inspect", settings.image],
                              capture_output=True, timeout=20, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def docker_available(docker: str = "docker") -> bool:
    """Whether the docker client answers (``docker version``); used by ``check``."""
    program = shutil.which(docker) or docker
    try:
        done = subprocess.run([program, "version", "--format", "{{.Server.Version}}"],
                              capture_output=True, text=True, timeout=20,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and bool(done.stdout.strip())
