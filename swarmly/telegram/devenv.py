"""A working development environment in every folder an agent works in.

Live, 8 Dec: Antigravity was asked to QA a PR in its topic's worktree and could not run a
single test: a new ``.swarmly-worktrees/topic-<id>`` copy is a bare checkout, with no
``.venv`` and none of the project's packages, and the sandbox image's Python has only the
standard library (``ModuleNotFoundError: yaml``). Each bot then either guessed at a fix or
said it was blocked.

So before a turn runs in a folder, the transport makes sure the folder has its dependencies
installed, once, and tells the turn where they are:

- ``devenv.setup: auto`` (the default) looks at the folder: a ``uv.lock`` with ``uv`` on the
  path runs ``uv sync --all-extras --frozen``, so the ``.venv`` holds exactly the locked
  versions (the sandbox image has uv); otherwise a ``pyproject.toml``/``setup.py`` gets a
  ``.venv`` with the project installed editable with **all** its extras (the swarm develops
  the project, so its test and optional dependencies are wanted), plus any
  ``requirements*.txt``; a ``package.json`` without ``node_modules`` gets ``npm ci`` (or
  ``npm install`` without a lock file).
- ``devenv.setup: "<command>"`` runs that shell command instead, once per folder per run;
  ``projects.<key>.setup`` does the same for one project's folders.
- ``devenv.setup: off`` does nothing.

A sandboxed agent's setup runs inside its container, as the agent, like every other command
of its turns; an unsandboxed one runs on the host as the transport's user, which is who the
agent's own commands run as. A finished Python setup leaves ``.venv/.swarmly-devenv-ok``, so
a restart does not reinstall. In a folder with a ``uv.lock`` the marker names the lock's
digest and how it was installed: a changed lock (a pull, a rebased worktree), or uv being
there now where pip was used before, sets the folder up again; a failed one is retried after :data:`RETRY_SECONDS`. A failed
or slow setup never stops the turn: the turn is told what failed and can finish it itself.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger("swarmly.telegram.devenv")

#: Written into ``.venv`` when a Python setup finished, so it is not run again.
MARKER = ".swarmly-devenv-ok"
#: Written into ``.venv`` as soon as the transport made it: a ``.venv`` without it is someone
#: else's (the operator's, or the one the transport itself runs from) and is never touched.
STARTED = ".swarmly-devenv-started"
#: The default limit for a folder's whole setup (an editable install with all extras, or
#: ``uv sync``). It holds the topic's turn, so it is one budget for all steps, not per step.
DEFAULT_TIMEOUT = 900.0
#: How long a turn waits for its folder's setup before it starts anyway. Live, 16 Dec:
#: a person's first message in a new project topic waited 270s in silence for its worktree's
#: install, which read as "the bot cannot work on two projects at once". A first setup takes
#: minutes (4-11 on a Windows host's bind mount), so past this the setup goes on in the
#: background and the turn is told it is not ready yet.
DEFAULT_WAIT = 20.0
#: How long a turn may wait, whatever ``devenv.wait`` says, for the setup to decide *whether*
#: the folder needs anything (a file check, at most a ``uv --version``): a folder with nothing
#: to set up says nothing, not "still setting up", even with a zero wait.
PLAN_WAIT = 30.0
#: Said after every "Dev environment" line (#747): the environment is the agent's to fix. Live,
#: 15 Dec: Codex found .venv's versions off uv.lock and asked the operator to fix its env.
SELF_REPAIR = ("The environment is yours to manage: if an import fails or a version is not "
               "the locked one, repair .venv yourself (with a uv.lock: uv sync --frozen "
               "--all-extras, or .venv/bin/python -m pip install uv first if uv is missing; "
               "otherwise .venv/bin/python -m pip install ...) and carry on. Do not ask the "
               "operator to fix it, and never install outside .venv.")
#: How long a failed setup waits before the next turn in that folder tries again.
RETRY_SECONDS = 1800.0
#: Test-scope advice in the dev brief (#863). Developers keep turns short and leave the
#: full suite to CI; a bot reviewing a PR runs affected tests locally and relies on green
#: CI at the PR head (running the full suite locally only when CI cannot run, AGENTS.md §1).
DEVELOPER_TEST_SCOPE = ("run the affected test files, not the whole tree (`pytest -n auto "
                        "tests`), and leave the full suite to CI")
REVIEWER_TEST_SCOPE = ("a bot reviewing a PR runs the affected test files locally and checks "
                       "green CI at the PR head (full `pytest -n auto tests` locally only "
                       "when CI cannot run) per AGENTS.md §1")
_REVIEW_TASK = re.compile(
    r"(?i)\b(?:please\s+)?review\s+(?:and\s+(?:qa|security)\s+)?(?:the\s+)?"
    r"(?:(?:PR|pull request)\s*)?#?\d+\b"
    r"|\breview\s+(?:and\s+(?:qa|security)\s+)?(?:the\s+)?(?:PR|pull request)\b")


def is_review_turn(text: str) -> bool:
    """Whether a turn's message asks for a PR review (AGENTS.md §1)."""
    return bool(_REVIEW_TASK.search(text or ""))


def test_scope_note(role: str = "", reviewing: bool = False) -> str:
    """The test-run advice for this turn's role or task (#863)."""
    if reviewing or "reviewer" in str(role or "").lower():
        return REVIEWER_TEST_SCOPE
    return DEVELOPER_TEST_SCOPE
#: The requirement files a Python setup installs when they are present.
REQUIREMENT_FILES = ("requirements.txt", "requirements-dev.txt", "requirements-test.txt",
                     "dev-requirements.txt", "test-requirements.txt")

#: Runs one command in a folder: ``run(folder, argv, timeout) -> (returncode, output)``.
#: ``argv`` with a single string and ``shell=True`` semantics is never used: a custom setup
#: command is passed as ``["/bin/sh", "-c", cmd]`` (or the host shell) by the caller.
Runner = Callable[[str, Sequence[str], float], Tuple[int, str]]


@dataclass
class DevenvSettings:
    """``devenv:`` in config.yaml."""

    #: ``auto`` (default), ``off``, or a shell command to run in each folder.
    setup: str = "auto"
    timeout: float = DEFAULT_TIMEOUT
    #: Seconds a turn waits for the setup before it runs without it (0: never waits).
    wait: float = DEFAULT_WAIT

    @property
    def enabled(self) -> bool:
        return self.setup.strip().lower() not in ("off", "none", "false", "no", "")


def parse_settings(raw: object) -> DevenvSettings:
    """``devenv:`` from config.yaml; ValueError names the offending key."""
    if raw is None:
        return DevenvSettings()
    if isinstance(raw, bool):
        return DevenvSettings(setup="auto" if raw else "off")
    if isinstance(raw, str):
        return DevenvSettings(setup=raw.strip() or "off")
    if not isinstance(raw, dict):
        raise ValueError("'devenv' must be a mapping (setup, timeout, wait)")
    setup = raw.get("setup", "auto")
    if isinstance(setup, bool):
        setup = "auto" if setup else "off"
    if setup is None:
        setup = "auto"
    if not isinstance(setup, str):
        raise ValueError("devenv.setup must be auto, off or a shell command")
    timeout = raw.get("timeout", DEFAULT_TIMEOUT)
    if isinstance(timeout, bool):
        raise ValueError(f"devenv.timeout must be a number of seconds (got {timeout!r})")
    try:
        seconds = float(timeout)
    except (TypeError, ValueError):
        raise ValueError(f"devenv.timeout must be a number of seconds (got {timeout!r})") \
            from None
    if seconds <= 0:
        raise ValueError("devenv.timeout must be positive")
    wait = raw.get("wait", DEFAULT_WAIT)
    if wait is None:
        wait = DEFAULT_WAIT
    if isinstance(wait, bool):
        raise ValueError(f"devenv.wait must be a number of seconds (got {wait!r})")
    try:
        wait_seconds = float(wait)
    except (TypeError, ValueError):
        raise ValueError(f"devenv.wait must be a number of seconds (got {wait!r})") from None
    if not 0 <= wait_seconds < float("inf"):
        raise ValueError("devenv.wait must be zero or a positive number of seconds")
    return DevenvSettings(setup=setup.strip() or "off", timeout=seconds, wait=wait_seconds)


@dataclass
class Plan:
    """What a folder needs: the steps to run and how to tell the turn about the result."""

    steps: List[List[str]] = field(default_factory=list)
    #: What the turn is told on success, e.g. "run Python as .venv/bin/python".
    ready: str = ""
    #: The environment facts before the test-scope advice (cached; the advice varies by
    #: the turn's role/task, #863).
    ready_base: str = ""
    #: Whether the ready brief carries test-scope advice (a Python project's tests).
    test_scope: bool = False
    #: True when a marker records a finished setup (Python), so a restart skips it.
    marked: bool = False
    #: Index in ``steps`` of the claim step that removes any stale marker before installing.
    claim_step: Optional[int] = None


def _venv_python(posix: bool) -> str:
    return ".venv/bin/python" if posix else str(Path(".venv") / "Scripts" / "python.exe")


def _extras(folder: Path) -> List[str]:
    """Every optional-dependency group ``pyproject.toml`` names, in file order."""
    path = folder / "pyproject.toml"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    try:
        if sys.version_info >= (3, 11):
            import tomllib
        else:                                       # pragma: no cover - py3.10 only
            import tomli as tomllib  # type: ignore[no-redef]
        data = tomllib.loads(text)
        groups = (data.get("project") or {}).get("optional-dependencies") or {}
        return [str(name) for name in groups if re.fullmatch(r"[A-Za-z0-9._-]+", str(name))]
    except Exception:                               # noqa: BLE001 - no extras, still a setup
        return []


def _lock_digest(folder: Path) -> Optional[str]:
    """A short digest of ``uv.lock``, or None when the folder has none (or it is unreadable)."""
    try:
        return hashlib.sha256((folder / "uv.lock").read_bytes()).hexdigest()[:16]
    except OSError:
        return None


def _marker_text(folder: Path) -> Optional[str]:
    try:
        return (folder / ".venv" / MARKER).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def synced_with_uv(folder: Path) -> bool:
    """The ``.venv`` was synced by uv to the ``uv.lock`` the folder has now."""
    digest = _lock_digest(folder)
    return digest is not None and _marker_text(folder) == f"uv {digest}"


def _setup_current(folder: Path, has_uv: bool) -> bool:
    """A finished setup that still fits the folder: any finished one without a ``uv.lock``;
    with one, a uv sync of this very lock, or a pip install of it while uv is not there."""
    marker = _marker_text(folder)
    if marker is None:
        return False
    digest = _lock_digest(folder)
    if digest is None:
        return True
    return marker == f"uv {digest}" or (not has_uv and marker == f"pip {digest}")


def _foreign_venv(folder: Path) -> bool:
    """A ``.venv`` the transport did not make: the operator's own, or the one this very
    process runs from. Its packages are its owner's business, so auto setup leaves it be."""
    venv = folder / ".venv"
    if not (venv / "pyvenv.cfg").is_file() and not venv.is_symlink():
        return False
    try:
        if venv.resolve() == Path(sys.prefix).resolve():
            return True
    except OSError:
        return True
    return not (venv / STARTED).is_file() and not (venv / MARKER).is_file()


def auto_plan(folder: Path, *, posix: bool, python: str, has_uv: bool,
              role: str = "", reviewing: bool = False) -> Optional[Plan]:
    """The steps ``devenv.setup: auto`` takes in *folder*, or None when it needs nothing (or
    has nothing it knows how to set up)."""
    plan = Plan()
    notes: List[str] = []
    python_test_scope = False
    venv_py = _venv_python(posix)
    pyproject = (folder / "pyproject.toml").is_file()
    setup_py = (folder / "setup.py").is_file()
    requirements = [name for name in REQUIREMENT_FILES if (folder / name).is_file()]
    python_project = pyproject or setup_py or bool(requirements)
    foreign = python_project and _foreign_venv(folder)
    digest = _lock_digest(folder)
    with_uv = has_uv and digest is not None
    if python_project and not foreign and not _setup_current(folder, has_uv):
        if not (folder / ".venv" / "pyvenv.cfg").is_file():
            plan.steps.append(["uv", "venv", "--quiet", ".venv"] if with_uv
                              else [python, "-m", "venv", ".venv"])
        # Claimed at once, so a setup cut short is finished next time, not taken for
        # the operator's own venv. A re-sync's old marker goes too: a turn that started while
        # the setup runs is told to wait for that file, so it must mean *this* setup is done.
        plan.steps.append([venv_py, "-c",
                           f"import pathlib; d = pathlib.Path('.venv'); "
                           f"(d / '{STARTED}').write_text(''); "
                           f"m = d / '{MARKER}'; m.exists() and m.unlink()"])
        plan.claim_step = len(plan.steps) - 1
        if with_uv:
            # --frozen: install the lock as it is, never rewrite uv.lock in the checkout.
            # A sync is exact, so packages a pip install left that the lock does not name go.
            plan.steps.append(["uv", "sync", "--all-extras", "--frozen", "--quiet"])
        else:
            if pyproject or setup_py:
                extras = _extras(folder)
                target = f".[{','.join(extras)}]" if extras else "."
                plan.steps.append([venv_py, "-m", "pip", "install", "--quiet",
                                   "--disable-pip-version-check", "-e", target])
            for name in requirements:
                plan.steps.append([venv_py, "-m", "pip", "install", "--quiet",
                                   "--disable-pip-version-check", "-r", name])
        stamp = "ok" if digest is None else f"{'uv' if with_uv else 'pip'} {digest}"
        # The marker, and a .gitignore so the venv never shows in `git status` (Python 3.13's
        # venv writes one itself; older ones do not). Written by the venv's own Python, in
        # the same place the steps ran, so a sandboxed setup writes nothing from the host.
        plan.steps.append([venv_py, "-c",
                           "import pathlib; d = pathlib.Path('.venv'); "
                           "g = d / '.gitignore'; g.exists() or g.write_text('*\\n'); "
                           f"(d / '{MARKER}').write_text('{stamp}\\n')"])
        plan.marked = True
    if foreign:
        notes.append(f"this folder has its own .venv (not set up by the transport): run "
                     f"{venv_py} -m pytest, and install into it what is missing")
        python_test_scope = True
    elif python_project:
        notes.append(f"Python deps are installed in .venv: run {venv_py} -m pytest "
                     f"(or {venv_py} -m <tool>), not the system python")
        python_test_scope = True
        if digest is not None and not has_uv and not synced_with_uv(folder):
            notes.append("uv is not installed here, so .venv was installed with pip and may "
                         "not match uv.lock's versions (rebuild the sandbox image to get uv)")
    if (folder / "package.json").is_file():
        if not (folder / "node_modules").is_dir():
            lock = (folder / "package-lock.json").is_file() or \
                (folder / "npm-shrinkwrap.json").is_file()
            plan.steps.append(["npm", "ci" if lock else "install", "--no-audit", "--no-fund"])
        notes.append("node_modules is installed (npm)")
    if not notes:
        return None
    plan.ready_base = "; ".join(notes)
    plan.test_scope = python_test_scope
    if python_test_scope:
        notes.append(test_scope_note(role, reviewing))
    plan.ready = "; ".join(notes)
    return plan


def custom_plan(command: str, *, posix: bool) -> Plan:
    shell = ["/bin/sh", "-c", command] if posix else \
        [os.environ.get("COMSPEC") or "cmd.exe", "/d", "/s", "/c", command]
    ready = "the project's configured setup command ran"
    return Plan(steps=[shell], ready=ready, ready_base=ready)


def host_runner(env: Optional[Mapping[str, str]] = None) -> Runner:
    """Run each step on this machine, in the folder."""

    def run(folder: str, argv: Sequence[str], timeout: float) -> Tuple[int, str]:
        args = list(argv)
        # Windows resolves a relative program against the parent's folder, not cwd=, and
        # finds npm.cmd or uv.exe only through PATHEXT: name the program by its full path.
        if os.sep in args[0] or (os.altsep and os.altsep in args[0]):
            if not os.path.isabs(args[0]):
                args[0] = os.path.join(folder, args[0])
        else:
            found = shutil.which(args[0], path=(env or os.environ).get("PATH"))
            if found:
                args[0] = found
        try:
            done = subprocess.run(args, cwd=folder, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout,
                                  stdin=subprocess.DEVNULL,
                                  env=dict(env) if env is not None else None)
        except subprocess.TimeoutExpired:
            return 124, f"timed out after {timeout:.0f}s"
        except OSError as exc:
            return 127, str(exc)
        return done.returncode, ((done.stdout or "") + (done.stderr or "")).strip()
    return run


def _last_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return (lines[-1] if lines else "")[:300]


class DevenvManager:
    """Sets up each folder once and remembers the line its turns are told."""

    def __init__(self, settings: DevenvSettings, runner: Runner, *, posix: bool,
                 python: str, project_setup: Optional[Callable[[str], Optional[str]]] = None,
                 can_run: Optional[Callable[[str], bool]] = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.settings = settings
        self.runner = runner
        self.posix = posix
        self.python = python
        self.project_setup = project_setup
        #: Whether a folder is somewhere setup can run (a sandbox runs only in its mounts).
        self.can_run = can_run
        self._clock = clock
        self._lock = threading.Lock()
        self._folder_locks: Dict[str, threading.Lock] = {}
        #: folder -> (base line, ok, when, test-scope advice applies)
        self._done: Dict[str, Tuple[str, bool, float, bool]] = {}
        self._has_uv: Optional[bool] = None
        #: folder -> (the thread setting it up, when it started), for :meth:`ensure_within`.
        self._jobs: Dict[str, Tuple[threading.Thread, float, threading.Event,
                                    Dict[str, str]]] = {}
        #: folder -> whether the setup running there ends by writing MARKER (a Python auto
        #: setup) -- what a turn that does not wait for it can be told to look for.
        self._marked: Dict[str, bool] = {}

    @staticmethod
    def _key(folder: str) -> str:
        path = Path(folder).expanduser()
        try:
            return str(path.resolve())
        except OSError:
            return str(path)

    @staticmethod
    def _render(cached: Tuple[str, bool, float, bool], role: str, reviewing: bool) -> str:
        """The cached line with this turn's test-scope advice (#863)."""
        line, _ok, _when, scoped = cached
        if not scoped:
            return line
        return (f"Dev environment: ready ({line}; {test_scope_note(role, reviewing)}). "
                f"{SELF_REPAIR}")

    def ensure_within(self, folder: str, wait: float, *, role: str = "",
                      reviewing: bool = False) -> str:
        """:meth:`ensure`, but a turn waits at most *wait* seconds for it.

        The setup runs in a thread of its own; when it is not done in time it goes on there
        and the turn is told so, instead of holding the topic's turn (and one of the bot's
        parallel slots) for the minutes a first install takes. The next turn in the folder
        picks up the finished line. Blocking: worker threads only."""
        key = self._key(folder)
        with self._lock:
            # A folder already set up (or failed, inside its retry window) answers at once:
            # no thread, so even a zero wait gets the real line, not "still setting up".
            done = self._done.get(key)
            if done is not None and (done[1] or self._clock() - done[2] < RETRY_SECONDS):
                return self._render(done, role, reviewing)
            job = self._jobs.get(key)
            if job is None or not job[0].is_alive():
                decided, box = threading.Event(), {}
                thread = threading.Thread(
                    target=self._job, args=(folder, decided, box, role, reviewing),
                    daemon=True, name=f"devenv-{Path(key).name}")
                job = self._jobs[key] = (thread, self._clock(), decided, box)
                thread.start()
        thread, started, decided, box = job
        began = time.monotonic()
        # First whether there is anything to install (quick), then the install itself, for
        # what is left of *wait*.
        decided.wait(max(wait, PLAN_WAIT))
        thread.join(max(wait - (time.monotonic() - began), 0.0))
        if "line" in box:                  # finished (the thread may still be exiting)
            with self._lock:
                cached = self._done.get(key)
            return self._render(cached, role, reviewing) if cached is not None else box["line"]
        elapsed = max(self._clock() - started, 0.0)
        logger.info("dev environment in %s is still being set up (%.0fs so far); the turn "
                    "starts without waiting for it", key, elapsed)
        with self._lock:
            marked = self._marked.get(key, False)
        return pending_line(self.posix, elapsed, self.settings.timeout, marked=marked)

    def _job(self, folder: str, decided: threading.Event, box: Dict[str, str],
             role: str = "", reviewing: bool = False) -> None:
        try:
            box["line"] = self._ensure(folder, decided, role=role, reviewing=reviewing)
        except Exception:                                  # noqa: BLE001 - logged, not fatal
            logger.warning("dev environment setup in %s failed", folder, exc_info=True)
            box["line"] = ""
        finally:
            decided.set()                  # after the result: a waiting turn reads it

    def _folder_lock(self, key: str) -> threading.Lock:
        with self._lock:
            return self._folder_locks.setdefault(key, threading.Lock())

    def _uv(self, folder: str) -> bool:
        if self._has_uv is None:
            code, _ = self.runner(folder, ["uv", "--version"], 30)
            self._has_uv = code == 0
        return self._has_uv

    def plan(self, folder: Path, *, role: str = "", reviewing: bool = False) -> Optional[Plan]:
        command = self.project_setup(str(folder)) if self.project_setup else None
        setup = (command or self.settings.setup or "").strip()
        if setup.lower() in ("off", "none", "false", "no", ""):
            return None
        if setup.lower() != "auto":
            return custom_plan(setup, posix=self.posix)
        needs_uv = (folder / "uv.lock").is_file() and not synced_with_uv(folder)
        return auto_plan(folder, posix=self.posix, python=self.python,
                         has_uv=needs_uv and self._uv(str(folder)),
                         role=role, reviewing=reviewing)

    def ensure(self, folder: str, *, role: str = "", reviewing: bool = False) -> str:
        """Set *folder* up if it needs it (blocking: worker threads only) and return the line
        for the turn's prompt, or "" when there is nothing to say."""
        return self._ensure(folder, None, role=role, reviewing=reviewing)

    def _ready(self, plan: Plan, key: str, role: str, reviewing: bool) -> str:
        if plan.test_scope:
            cached = (plan.ready_base, True, self._clock(), True)
            self._done[key] = cached
            return self._render(cached, role, reviewing)
        line = f"Dev environment: ready ({plan.ready}). {SELF_REPAIR}"
        self._done[key] = (line, True, self._clock(), False)
        return line

    def _ensure(self, folder: str, decided: Optional[threading.Event], *,
                role: str = "", reviewing: bool = False) -> str:
        """:meth:`ensure`; *decided* is set as the install steps start, once it is known what
        a turn that does not wait for them is told."""
        if not self.settings.enabled and not self.project_setup:
            return ""
        path = Path(folder).expanduser()
        key = self._key(folder)
        with self._folder_lock(key):
            cached = self._done.get(key)
            if cached is not None and (cached[1] or self._clock() - cached[2] < RETRY_SECONDS):
                return self._render(cached, role, reviewing)
            if not path.is_dir() or (self.can_run is not None and not self.can_run(key)):
                self._done[key] = ("", True, self._clock(), False)
                return ""
            plan = self.plan(Path(key), role=role, reviewing=reviewing)
            if plan is None:
                self._done[key] = ("", True, self._clock(), False)
                return ""
            if not plan.steps:
                return self._ready(plan, key, role, reviewing)
            claim_step = plan.claim_step
            with self._lock:
                self._marked[key] = plan.marked and claim_step is None
            if decided is not None:
                decided.set()
            started = self._clock()
            logger.info("setting up the dev environment in %s (%d step(s))", key,
                        len(plan.steps))
            deadline = started + self.settings.timeout
            for idx, argv in enumerate(plan.steps):
                left = deadline - self._clock()
                code, out = self.runner(key, argv, left) if left > 0 else \
                    (124, f"the setup ran out of its {self.settings.timeout:.0f}s budget")
                if code != 0:
                    shown = " ".join(argv)
                    reason = _last_line(out) or f"exit {code}"
                    logger.warning("dev environment setup in %s failed at `%s`: %s", key,
                                   shown, reason)
                    line = (f"Dev environment: the transport's setup failed at `{shown}` "
                            f"({reason}). Finish it yourself before running tests, e.g. "
                            "create .venv and install the project with its test extras. "
                            f"{SELF_REPAIR}")
                    self._done[key] = (line, False, self._clock(), False)
                    return line
                if claim_step is not None and idx == claim_step:
                    with self._lock:
                        self._marked[key] = plan.marked
            logger.info("dev environment in %s is ready (%.0fs)", key,
                        self._clock() - started)
            return self._ready(plan, key, role, reviewing)


def pending_line(posix: bool, elapsed: float, timeout: float, *, marked: bool) -> str:
    """What a turn is told while its folder's setup is still running in the background.

    *marked*: the setup ends by writing ``.venv/MARKER`` (a Python auto setup, which removes
    any old one first), so the turn can wait for that file. A custom command or ``npm`` writes
    none: the turn is told to leave the project's tools alone until a later turn says ready."""
    head = (f"Dev environment: the transport is still setting up this folder in the "
            f"background (started {elapsed:.0f}s ago; a first setup takes a few minutes). "
            f"You do not need it to read, plan or edit code. ")
    if not marked:
        return head + ("Until a later turn's prompt says it is ready, do not run the "
                       "project's install yourself (it would race the setup), and expect "
                       "its tests and tools to be missing or incomplete.")
    venv_py = _venv_python(posix)
    return head + (f"It is ready when .venv/{MARKER} exists. Before running tests or tools "
                   f"from .venv, wait for that file (e.g. check every 30s) rather than "
                   f"installing into .venv yourself, which would race the setup. If it is "
                   f"still missing after {timeout:.0f}s, the setup failed: then create .venv "
                   f"and install the project yourself and run {venv_py} -m pytest.")


def default_python(sandboxed: bool) -> str:
    """The interpreter that creates a venv: the container's ``python3``, or on the host the
    first ``python3``/``python`` on PATH, falling back to the transport's own."""
    if sandboxed:
        return "python3"
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found and "WindowsApps" not in found:     # the Microsoft Store stub opens a shop
            return found
    return sys.executable
