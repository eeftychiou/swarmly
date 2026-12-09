"""Generate the desk's service: a systemd unit or a Windows scheduled task (2.7, #582).

The command only *generates* and (with ``--write``) writes the unit or the task XML; the admin
enables it, because a service is an operating-system decision. The desk runs as its own OS user
(or its own container), so the systemd form is a **user** unit and the Windows form a logon
task; both restart the desk when it exits.

The unit holds the path to ``desk.yaml``, never the bot token: a service does not see a shell's
exports, so the token belongs in ``desk.yaml`` (mode 0600) or in ``bot_token_env`` with a
systemd ``EnvironmentFile`` / the task's environment.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

#: The service/task name used when the CLI is not given one.
DEFAULT_NAME = "swarmly-desk"
#: What the unit/task says it is, in one line.
DESCRIPTION = "Swarmly desk: the read-only dashboard (no agent, no model)"


def _systemd_quote(value: str) -> str:
    """A path as a systemd command-line argument, with ``%`` escaped (specifiers) and quotes
    when the path holds whitespace or a quote."""
    text = str(value).replace("%", "%%")
    if any(mark in text for mark in ' \t"'):
        text = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{text}"'
    return text


def systemd_unit(*, python: str, config: str, working_directory: str,
                 name: str = DEFAULT_NAME) -> str:
    """A systemd **user** unit that runs ``desk run`` and restarts it on failure."""
    command = " ".join((_systemd_quote(python), "-m swarmly.telegram.cli", "desk", "run",
                        "--config", _systemd_quote(config)))
    return f"""\
[Unit]
Description={DESCRIPTION}
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# The desk bot's token may live in bot_token_env instead of desk.yaml (0600).
EnvironmentFile=-%h/.a2a-desk.env
ExecStart={command}
WorkingDirectory={_systemd_quote(working_directory)}
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
"""


def windows_task(*, python: str, config: str, working_directory: str,
                 name: str = DEFAULT_NAME) -> str:
    """A Task Scheduler XML that starts ``desk run`` at logon and at boot, and restarts it."""
    arguments = subprocess.list2cmdline(
        ["-m", "swarmly.telegram.cli", "desk", "run", "--config", str(config)])
    return f"""\
<?xml version="1.0" encoding="UTF-8"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{_xml(DESCRIPTION)}</Description>
    <URI>\\{_xml(name)}</URI>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
    </LogonTrigger>
    <BootTrigger>
      <Enabled>true</Enabled>
      <Delay>PT1M</Delay>
    </BootTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{_xml(python)}</Command>
      <Arguments>{_xml(arguments)}</Arguments>
      <WorkingDirectory>{_xml(working_directory)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _xml(text: str) -> str:
    from xml.sax.saxutils import escape
    return escape(str(text))


def install_path(target: str, name: str = DEFAULT_NAME, *, home: Path | None = None,
                 environ: dict | None = None) -> Path:
    """Where ``--write`` puts the unit or the task on this platform."""
    home = Path(home) if home is not None else Path.home()
    environ = os.environ if environ is None else environ
    if target == "windows":
        base = environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local")
        return Path(base) / "swarmly" / f"{name}.xml"
    return home / ".config" / "systemd" / "user" / f"{name}.service"


def install_steps(target: str, name: str, path: Path) -> str:
    """The one screen of next steps printed after the unit/task."""
    if target == "windows":
        return (
            "Next:\n"
            f'  schtasks /Create /TN "{name}" /XML "{path}" /F\n'
            f'  schtasks /Run /TN "{name}"\n'
            "The task runs at logon; to run it whether or not the user is logged on, set the\n"
            "task's principal to S4U in Task Scheduler. Its log is the task's history."
        )
    return (
        "Next:\n"
        "  systemctl --user daemon-reload\n"
        f"  systemctl --user enable --now {name}\n"
        f"  journalctl --user -u {name} -f\n"
        "To start it at boot without the user logged in: loginctl enable-linger $USER"
    )
