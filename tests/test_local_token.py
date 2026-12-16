"""The desk's loopback token (dashboard v2 §9, slice 2.5, #580).

The token is the desktop's way into the page without Telegram: a 32-byte secret in
``<state_dir>/dashboard.token`` (mode 0600), accepted only from a loopback peer whose ``Host``
is a loopback name, sent as ``Authorization: Bearer``, and rotated by ``desk token --rotate``
(the running desk re-reads it). It grants tiers 0 to 2, never tier 3.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import stat
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from swarmly.telegram import cli

HOME = -1001234567890
GOOD = """\
desk:
  name: SwarmDeskBot
  bot_token: "123:token"
  home_channel_id: %d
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


class TestTheTokenFile(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.config = self.root / "desk.yaml"
        self.config.write_text(GOOD % (HOME, self.root / "state"), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def token_file(self):
        return self.root / "state" / "dashboard.token"

    def test_desk_url_prints_the_loopback_url_and_creates_a_private_token(self):
        code, out, err = cli_run(["desk", "url", "--config", str(self.config)])
        self.assertEqual(code, 0, err)
        url = out.strip().splitlines()[-1]
        match = re.fullmatch(r"http://127\.0\.0\.1:8787/#t=([A-Za-z0-9_-]{40,})", url)
        self.assertIsNotNone(match, url)
        self.assertEqual(self.token_file().read_text().strip(), match.group(1))
        if os.name != "nt":           # Windows reports synthetic mode bits for every file
            self.assertEqual(stat.S_IMODE(self.token_file().stat().st_mode), 0o600)

    def test_desk_url_uses_the_configured_page_port(self):
        """2.4 made the port configurable; the link must point at the page that is served."""
        self.config.write_text(GOOD % (HOME, self.root / "state") + "  web_port: 9100\n",
                               encoding="utf-8")
        code, out, err = cli_run(["desk", "url", "--config", str(self.config)])
        self.assertEqual(code, 0, err)
        url = out.strip().splitlines()[-1]
        self.assertTrue(url.startswith("http://127.0.0.1:9100/#t="), url)

    def test_desk_url_keeps_the_same_token_on_the_second_run(self):
        first = cli_run(["desk", "url", "--config", str(self.config)])
        second = cli_run(["desk", "url", "--config", str(self.config)])
        self.assertEqual(first[0], 0, first[2])
        self.assertEqual(second[0], 0, second[2])
        self.assertEqual(first[1], second[1])

    def test_rotate_replaces_the_token_and_prints_neither(self):
        code, _out, err = cli_run(["desk", "url", "--config", str(self.config)])
        self.assertEqual(code, 0, err)
        old = self.token_file().read_text().strip()
        code, out, err = cli_run(["desk", "token", "--rotate", "--config", str(self.config)])
        self.assertEqual(code, 0, err)
        new = self.token_file().read_text().strip()
        self.assertNotEqual(old, new)
        self.assertNotIn(old, out + err)
        self.assertNotIn(new, out + err)
        self.assertIn(str(self.token_file()), out)

    @unittest.skipIf(os.name == "nt", "POSIX file modes; Windows uses the profile's ACLs")
    def test_a_loose_token_file_is_tightened_to_owner_only(self):
        from swarmly.telegram.localtoken import ensure_token
        path = self.token_file()
        path.parent.mkdir(parents=True)
        path.write_text("loose-token\n", encoding="utf-8")
        path.chmod(0o644)
        self.assertEqual(ensure_token(path), "loose-token")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_token_without_rotate_reports_presence_without_the_value(self):
        cli_run(["desk", "url", "--config", str(self.config)])
        value = self.token_file().read_text().strip()
        code, out, _err = cli_run(["desk", "token", "--config", str(self.config)])
        self.assertEqual(code, 0)
        self.assertIn("present", out)
        self.assertNotIn(value, out)


class TestTheAuthorization(unittest.TestCase):
    def setUp(self):
        from swarmly.telegram.localtoken import ensure_token, token_path
        self._tmp = TemporaryDirectory()
        self.path = token_path(Path(self._tmp.name))
        self.token = ensure_token(self.path)

    def tearDown(self):
        self._tmp.cleanup()

    def decide(self, **fields):
        from swarmly.telegram.localtoken import authorize
        base = {"token": self.token, "peer": "127.0.0.1", "host": "127.0.0.1:8787",
                "authorization": "Bearer " + self.token}
        base.update(fields)
        return authorize(**base)

    def test_a_loopback_peer_with_a_loopback_host_gets_desk_authority(self):
        from swarmly.telegram.authority import PrincipalKind, may_command
        principal, why = self.decide()
        self.assertEqual(why, "")
        self.assertIsNotNone(principal)
        self.assertEqual(principal.kind, PrincipalKind.DESK)
        self.assertTrue(may_command(principal, "bot.model"))
        self.assertFalse(may_command(principal, "bot.unquarantine"))

    def test_a_rewritten_host_is_refused_even_with_the_token(self):
        principal, why = self.decide(host="evil.example:8787")
        self.assertIsNone(principal)
        self.assertIn("host", why.lower())

    def test_a_non_loopback_peer_is_refused(self):
        principal, why = self.decide(peer="10.0.0.7")
        self.assertIsNone(principal)
        self.assertIn("loopback", why.lower())

    def test_a_cross_origin_write_is_refused(self):
        principal, why = self.decide(write=True, origin="https://evil.example")
        self.assertIsNone(principal)
        self.assertIn("origin", why.lower())

    def test_a_write_from_the_loopback_page_is_allowed(self):
        principal, _why = self.decide(write=True, origin="http://127.0.0.1:8787")
        self.assertIsNotNone(principal)
        principal, _why = self.decide(write=True, origin="")
        self.assertIsNotNone(principal)

    def test_a_wrong_or_missing_bearer_is_refused(self):
        for header in ("", "Bearer wrong", "Basic " + self.token, "Bearer", self.token):
            principal, _why = self.decide(authorization=header)
            self.assertIsNone(principal, header)

    def test_a_non_ascii_bearer_is_refused_not_an_exception(self):
        principal, _why = self.decide(authorization="Bearer tok\u00e9n")
        self.assertIsNone(principal)

    def test_a_malformed_host_port_is_refused(self):
        # Review of #586: .hostname alone accepts "localhost:garbage"; the port must parse.
        for host in ("localhost:garbage", "127.0.0.1:99999", "127.0.0.1:80:90",
                     "localhost:", "[::1]:garbage", "[::1]:"):
            principal, _why = self.decide(host=host)
            self.assertIsNone(principal, host)

    def test_localhost_and_ipv6_loopback_hosts_are_accepted(self):
        for host in ("localhost:8787", "[::1]:8787", "127.0.0.1"):
            principal, why = self.decide(host=host)
            self.assertIsNotNone(principal, (host, why))


class TestRotationIsPickedUp(unittest.TestCase):
    def test_the_running_desk_reads_the_new_token_after_a_rotation(self):
        from swarmly.telegram.desk.app import DeskApp
        from swarmly.telegram.desk.config import DeskConfig
        from swarmly.telegram.localtoken import rotate_token, token_path
        with TemporaryDirectory() as tmp:
            config = DeskConfig.from_dict({"desk": {
                "name": "SwarmDeskBot", "bot_token": "1:x",
                "home_channel_id": HOME, "admin_user_id": 42, "state_dir": tmp}})
            app = DeskApp(config)
            old = app.ensure_local_token()
            ok, _why = app.authorize_local(peer="127.0.0.1", host="127.0.0.1:8787",
                                           authorization="Bearer " + old)
            self.assertIsNotNone(ok)
            new = rotate_token(token_path(Path(tmp)))
            self.assertNotEqual(old, new)
            stale, _why = app.authorize_local(peer="127.0.0.1", host="127.0.0.1:8787",
                                              authorization="Bearer " + old)
            self.assertIsNone(stale)
            fresh, _why = app.authorize_local(peer="127.0.0.1", host="127.0.0.1:8787",
                                              authorization="Bearer " + new)
            self.assertIsNotNone(fresh)


class TestTheOwnerOnlyAcl(unittest.TestCase):
    """#589: 0600 is a POSIX mode; on Windows the token still has to be owner-only."""

    def test_a_new_token_is_tightened_after_it_is_created(self):
        from swarmly.telegram import localtoken
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "dashboard.token"
            with mock.patch.object(localtoken, "_private",
                                   wraps=localtoken._private) as private:
                token = localtoken.ensure_token(path)
            self.assertTrue(token)
            private.assert_any_call(path)

    def test_rotation_tightens_the_replacement_before_it_lands(self):
        from swarmly.telegram import localtoken
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "dashboard.token"
            localtoken.ensure_token(path)
            with mock.patch.object(localtoken, "_private",
                                   wraps=localtoken._private) as private:
                localtoken.rotate_token(path)
            self.assertEqual(private.call_count, 1)
            checked = Path(private.call_args.args[0])
            self.assertEqual(checked.parent, path.parent)      # the replacement...
            self.assertNotEqual(checked, path)                 # ...before it replaces

    def test_windows_resets_existing_aces_then_grants_only_the_owner(self):
        from swarmly.telegram import localtoken
        done = SimpleNamespace(returncode=0, stdout="", stderr="")
        path = Path("C:/state/dashboard.token")
        with mock.patch.dict(os.environ, {"USERNAME": "DeskUser"}, clear=False):
            with mock.patch("swarmly.telegram.localtoken.subprocess.run",
                            return_value=done) as run:
                localtoken._private(path, windows=True)
        calls = [call.args[0] for call in run.call_args_list]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][:2], ["icacls", str(path)])   # Windows-native separators
        self.assertEqual(calls[0][2:], ["/reset"])        # a pre-existing explicit ACE goes
        self.assertIn("/inheritance:r", calls[1])         # the folder's inherited one too
        self.assertIn("/grant:r", calls[1])
        self.assertEqual(calls[1][-1], "DeskUser:(F)")    # and one ACE remains: the owner's

    def test_a_refused_acl_is_an_error_not_a_loose_token(self):
        from swarmly.telegram import localtoken
        failed = SimpleNamespace(returncode=1, stdout="", stderr="Access is denied.\n")
        with mock.patch.dict(os.environ, {"USERNAME": "DeskUser"}, clear=False):
            with mock.patch("swarmly.telegram.localtoken.subprocess.run",
                            return_value=failed):
                with self.assertRaises(localtoken.TokenError) as caught:
                    localtoken._private(Path("C:/state/dashboard.token"), windows=True)
        self.assertIn("owner-only", str(caught.exception))
        self.assertIn("Access is denied.", str(caught.exception))

    def test_a_refused_grant_after_the_reset_is_an_error(self):
        from swarmly.telegram import localtoken
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        failed = SimpleNamespace(returncode=1, stdout="", stderr="Access is denied.\n")
        with mock.patch.dict(os.environ, {"USERNAME": "DeskUser"}, clear=False):
            with mock.patch("swarmly.telegram.localtoken.subprocess.run",
                            side_effect=[ok, failed]):
                with self.assertRaises(localtoken.TokenError) as caught:
                    localtoken._private(Path("C:/state/dashboard.token"), windows=True)
        self.assertIn("owner-only", str(caught.exception))

    @unittest.skipUnless(os.name == "nt", "a real ACL and PowerShell exist only on Windows")
    def test_a_preexisting_foreign_ace_does_not_survive(self):
        from swarmly.telegram import localtoken
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "dashboard.token"
            path.write_text("token\n", encoding="utf-8")
            added = subprocess.run(["icacls", str(path), "/grant", "*S-1-1-0:(R)"],
                                   capture_output=True, text=True)
            self.assertEqual(added.returncode, 0, added.stderr or added.stdout)
            # SDDL prints Everyone as its well-known alias ``WD`` (S-1-1-0), not the SID.
            self.assertIn("WD", self.sddl(path))        # positive control: Everyone is there
            localtoken._private(path)
            after = self.sddl(path)
            self.assertNotIn("WD", after)               # the explicit foreign ACE is gone
            self.assertEqual(after.count("(A;"), 1)     # exactly one allow ACE: the owner

    @staticmethod
    def sddl(path):
        done = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"(Get-Acl -LiteralPath '{path}').Sddl"],
            capture_output=True, text=True)
        return (done.stdout or "").strip()

    def test_windows_without_a_username_is_refused(self):
        from swarmly.telegram import localtoken
        with mock.patch.dict(os.environ, {"USERNAME": ""}, clear=False):
            with mock.patch("swarmly.telegram.localtoken.subprocess.run") as run:
                with self.assertRaises(localtoken.TokenError):
                    localtoken._private(Path("C:/state/dashboard.token"), windows=True)
        run.assert_not_called()               # refused, not "grant to some other account"

    @unittest.skipIf(os.name == "nt", "POSIX modes; Windows reports synthetic 0666 bits")
    def test_posix_still_tightens_when_asked_explicitly(self):
        from swarmly.telegram import localtoken
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "dashboard.token"
            path.write_text("loose\n", encoding="utf-8")
            path.chmod(0o644)
            localtoken._private(path, windows=False)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
