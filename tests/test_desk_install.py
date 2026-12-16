"""``desk install``: the systemd unit and the Windows scheduled task (slice 2.7, #582).

The install is generating the unit/task, not enabling it: the desk runs as its own OS user (or
container), and the admin enables the unit with the systemd or schtasks command the CLI prints.
"""

from __future__ import annotations

import contextlib
import io
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory

from swarmly.telegram import cli

NAMESPACE = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
DESK = """\
desk:
  name: SwarmDeskBot
  bot_token: "123:token"
  home_channel_id: -1001234567890
  admin_user_id: 42
  state_dir: %s
"""


def cli_run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(["--log-dir", "off", *argv])
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


class TestTheSystemdUnit(unittest.TestCase):
    def unit(self, **overrides):
        from swarmly.telegram.desk.install import systemd_unit
        fields = {"python": "/opt/swarmly/.venv/bin/python",
                  "config": "/srv/desk/desk.yaml", "working_directory": "/srv/desk",
                  "name": "swarmly-desk"}
        fields.update(overrides)
        return systemd_unit(**fields)

    def test_it_runs_the_desk_and_restarts_it(self):
        unit = self.unit()
        for section in ("[Unit]", "[Service]", "[Install]"):
            self.assertIn(section, unit)
        self.assertIn("ExecStart=/opt/swarmly/.venv/bin/python -m swarmly.telegram.cli "
                      "desk run --config /srv/desk/desk.yaml", unit)
        self.assertIn("WorkingDirectory=/srv/desk", unit)
        self.assertIn("Restart=on-failure", unit)
        self.assertIn("WantedBy=default.target", unit)

    def test_a_path_with_spaces_is_quoted(self):
        unit = self.unit(config="/srv/my desk/desk.yaml",
                         working_directory="/srv/my desk")
        self.assertIn('--config "/srv/my desk/desk.yaml"', unit)
        self.assertIn('WorkingDirectory="/srv/my desk"', unit)

    def test_a_percent_is_escaped_as_a_systemd_specifier(self):
        unit = self.unit(config="/srv/100%/desk.yaml")
        self.assertIn("/srv/100%%/desk.yaml", unit)

    def test_the_unit_holds_no_token(self):
        self.assertNotIn("123:token", self.unit())


class TestTheWindowsTask(unittest.TestCase):
    def task(self, **overrides):
        from swarmly.telegram.desk.install import windows_task
        fields = {"python": r"C:\Python312\python.exe",
                  "config": r"C:\Swarmly\desk.yaml",
                  "working_directory": r"C:\Swarmly",
                  "name": "swarmly-desk"}
        fields.update(overrides)
        return windows_task(**fields)

    def test_it_is_a_valid_task_that_runs_the_desk_at_logon(self):
        root = ET.fromstring(self.task())
        self.assertEqual(root.find(".//t:Command", NAMESPACE).text,
                         r"C:\Python312\python.exe")
        arguments = root.find(".//t:Arguments", NAMESPACE).text
        self.assertIn("-m swarmly.telegram.cli desk run --config", arguments)
        self.assertIn(r"C:\Swarmly\desk.yaml", arguments)
        self.assertEqual(root.find(".//t:WorkingDirectory", NAMESPACE).text, r"C:\Swarmly")
        self.assertIsNotNone(root.find(".//t:LogonTrigger", NAMESPACE))
        self.assertIsNotNone(root.find(".//t:RestartOnFailure", NAMESPACE))
        self.assertIsNotNone(root.find(".//t:BootTrigger", NAMESPACE))

    def test_markup_in_a_path_does_not_break_the_xml(self):
        root = ET.fromstring(self.task(config=r"C:\a&b <desk>.yaml"))
        self.assertIn(r"C:\a&b <desk>.yaml", root.find(".//t:Arguments", NAMESPACE).text)

    def test_the_task_holds_no_token(self):
        self.assertNotIn("123:token", self.task())


class TestTheCommand(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.config = self.root / "desk.yaml"
        self.config.write_text(DESK % (self.root / "state"), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_a_systemd_install_prints_the_unit_and_the_enable_steps(self):
        code, out, err = cli_run(["desk", "install", "--target", "systemd",
                                  "--config", str(self.config)])
        self.assertEqual(code, 0, err)
        self.assertIn("[Service]", out)
        self.assertIn("ExecStart=", out)
        self.assertIn(str(self.config.resolve()), out)
        self.assertIn("systemctl --user enable --now swarmly-desk", out)

    def test_a_windows_install_prints_the_task_and_the_schtasks_step(self):
        code, out, err = cli_run(["desk", "install", "--target", "windows",
                                  "--config", str(self.config)])
        self.assertEqual(code, 0, err)
        self.assertIn("<Task ", out)
        self.assertIn("schtasks /Create", out)
        self.assertIn("desk run --config", out)

    def test_write_puts_the_unit_at_the_given_path(self):
        target = self.root / "units" / "swarmly-desk.service"
        code, out, err = cli_run(["desk", "install", "--target", "systemd", "--write",
                                  "--path", str(target), "--config", str(self.config)])
        self.assertEqual(code, 0, err)
        self.assertTrue(target.is_file(), err)
        self.assertIn("[Service]", target.read_text(encoding="utf-8"))
        self.assertIn(str(target), out)

    def test_write_a_windows_task_in_utf16_for_schtasks(self):
        target = self.root / "tasks" / "swarmly-desk.xml"
        code, out, err = cli_run(["desk", "install", "--target", "windows", "--write",
                                  "--path", str(target), "--config", str(self.config)])
        self.assertEqual(code, 0, err)
        self.assertIn("<Task ", target.read_text(encoding="utf-16"))

    def test_auto_uses_systemd_off_windows(self):
        if sys.platform.startswith("win"):
            self.skipTest("the other platform's branch")
        code, out, err = cli_run(["desk", "install", "--config", str(self.config)])
        self.assertEqual(code, 0, err)
        self.assertIn("[Service]", out)

    def test_neither_form_prints_the_bot_token(self):
        for target in ("systemd", "windows"):
            _code, out, err = cli_run(["desk", "install", "--target", target,
                                       "--config", str(self.config)])
            self.assertNotIn("123:token", out + err)


if __name__ == "__main__":
    unittest.main()
