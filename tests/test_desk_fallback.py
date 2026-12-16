"""Desk health and the workers' read-only fallback (dashboard v2 §3.3/§12, 2.6, #581).

The desk says it is alive with a pulse from its own Telegram user id. When no pulse has been
seen for three minutes the lease holder serves the same page on ``web.port``, read-only and
with a banner; when the desk comes back the fallback stops and the port is free again.
"""

from __future__ import annotations

import json
import socket
import unittest
import urllib.error
import urllib.request
from types import SimpleNamespace
from typing import Any
from unittest import mock

from swarmly.telegram import webui
from swarmly.telegram.presence import Pulse
from swarmly.telegram.wire import Envelope, MessageType, format_message, parse_message
from tests.test_telegram_channel import GROUP, event, make_channel, make_config

#: The desk bot's Telegram user id, as every worker's ``desk.user_id`` names it.
DESK_ID = 424242


def desk_worker(**overrides):
    web = {"enabled": True, "port": 0}
    web.update(overrides.pop("web", {}))
    return make_channel(make_config(desk={"user_id": DESK_ID}, web=web, **overrides))


def desk_pulse(now: float = 1000.0) -> str:
    pulse = Pulse(alias="SwarmDeskBot", at=now, role="desk",
                  status={"alias": "SwarmDeskBot", "state": "idle", "at": now,
                          "every": 60.0})
    return format_message(Envelope(type=MessageType.STATUS, to="*", intent="PULSE",
                                   ref="@SwarmDeskBot"),
                          json.dumps(pulse.to_dict(), sort_keys=True))


def desk_event(line: str, message_id: int = 1):
    return event(line, author_id=DESK_ID, username="SwarmDeskBot", is_bot=True,
                 chat_id=GROUP, message_id=message_id,
                 raw=SimpleNamespace(chat=SimpleNamespace(type="group")))


def read_state(server: Any) -> dict:
    url = f"http://127.0.0.1:{server.port}{webui.STATE_PATH}"
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def post(server: Any, path: str, body: bytes = b"{}"):
    url = f"http://127.0.0.1:{server.port}{path}"
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class TestTheDeskPulse(unittest.TestCase):
    def test_a_pulse_from_the_desks_user_id_marks_the_desk_up(self):
        worker = desk_worker()
        worker.presence_clock = lambda: 1000.0
        line = desk_pulse(1000.0)
        envelope, _body = parse_message(line)
        worker._note_peer_liveness(envelope, desk_event(line))
        self.assertIn("desk", worker.presence().peers)
        self.assertTrue(worker.desk_health(now=1000.0)["up"])
        self.assertTrue(worker.desk_health(now=1179.0)["up"])
        self.assertFalse(worker.desk_health(now=1181.0)["up"])
        self.assertEqual(worker.desk_health(now=1181.0)["silent_for"], 181.0)

    def test_a_desk_never_heard_is_given_one_window_before_it_counts_as_down(self):
        worker = desk_worker()
        worker.presence_clock = lambda: 1000.0
        self.assertTrue(worker.desk_health(now=1000.0)["up"])
        self.assertFalse(worker.desk_health(now=1181.0)["up"])

    def test_a_restored_presence_file_does_not_make_a_healthy_desk_look_down(self):
        """A worker that restarts long after the desk last pulsed gets the fresh window."""
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "presence.json"
            first = desk_worker()
            first._presence_state_path = lambda: path
            first.presence_clock = lambda: 1000.0
            line = desk_pulse(1000.0)
            envelope, _body = parse_message(line)
            first._note_peer_liveness(envelope, desk_event(line))
            self.assertTrue(path.exists())
            second = desk_worker()
            second._presence_state_path = lambda: path
            second.presence_clock = lambda: 5000.0
            second.presence()                    # restore: the desk's old last_seen comes back
            self.assertTrue(second.desk_health(now=5000.0)["up"])
            self.assertFalse(second.desk_health(now=5181.0)["up"])

    def test_the_pinned_card_says_the_desk_is_down(self):
        worker = desk_worker()
        worker.presence_clock = lambda: 1000.0
        worker.presence()                        # the table starts now, as a fresh boot does
        worker.presence_clock = lambda: 1181.0
        self.assertIn("Desk: down since 3m", worker.control_text(now=1181.0))

    def test_a_worker_with_no_desk_configured_has_no_desk_health(self):
        worker = make_channel(make_config(web={"enabled": True, "port": 0}))
        self.assertFalse(worker.desk_health(now=1000.0)["configured"])


class TestTheReadOnlyFallback(unittest.TestCase):
    def worker(self) -> Any:
        worker = desk_worker()
        worker.presence_clock = lambda: 1000.0
        worker.is_coordinator = lambda now=None: True
        return worker

    def test_a_silent_desk_makes_the_lease_holder_serve_read_only(self):
        worker = self.worker()
        # Inside the first window the desk is presumed up: the worker binds nothing.
        self.assertEqual(worker._sync_web_dashboard(now=1000.0), "off: the desk is serving")
        self.assertIsNone(getattr(worker, "_web_server", None))
        worker.presence_clock = lambda: 1181.0    # three minutes with no pulse
        said = worker._sync_web_dashboard(now=1181.0)
        self.assertTrue(said.startswith("serving http://127.0.0.1:"), said)
        try:
            payload = read_state(worker._web_server)
            self.assertTrue(payload["desk"]["configured"])
            self.assertFalse(payload["desk"]["up"])
            self.assertEqual(payload["desk"]["served_by"], "Hermes")
            self.assertIsNone(payload["controls"])     # nothing to press on a fallback
            # Every write is refused: the fallback reuses the page without #555's write path.
            for path in (webui.ACTION_PATH, webui.STATE_PATH, webui.MEMORY_PATH, "/nope"):
                status, body = post(worker._web_server, path)
                self.assertEqual(status, 405, (path, body))
                self.assertEqual(json.loads(body)["error"], "read-only")
        finally:
            worker._web_server.stop()
            worker._web_server = None

    def test_the_fallback_never_pretends_to_be_the_desks_mini_app(self):
        """The public name is the desk's; the fallback answers on the loopback alone."""
        worker = self.worker()
        worker.presence()                        # the table starts now, as a fresh boot does
        worker.config.web.public_host = "swarm.example.ts.net"
        worker.presence_clock = lambda: 1181.0
        worker._sync_web_dashboard(now=1181.0)
        try:
            self.assertEqual(worker._web_server.public_host, "")
            self.assertTrue(read_state(worker._web_server))       # loopback reads
            url = (f"http://127.0.0.1:{worker._web_server.port}{webui.STATE_PATH}")
            request = urllib.request.Request(url, headers={"Host": "swarm.example.ts.net"})
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(caught.exception.code, 404)
        finally:
            worker._web_server.stop()
            worker._web_server = None

    def test_the_fallback_needs_no_token_and_never_reads_one(self):
        """#592 decision: the worker fallback is anonymous, read-only and tokenless.

        ``dashboard.token`` is the desk user's credential; a worker must not read it. The
        fallback has no write path, so there is no authority for a token to grant.
        """
        worker = self.worker()
        worker.presence()                        # the table starts now, as a fresh boot does
        worker.presence_clock = lambda: 1181.0
        with mock.patch("swarmly.telegram.localtoken.read_token") as read:
            worker._sync_web_dashboard(now=1181.0)
            try:
                server = worker._web_server
                self.assertIsNone(server.action)      # no write path at all
                self.assertIsNone(server.memory)      # a bot's notes are not on a fallback
                self.assertEqual(server.public_host, "")
                payload = read_state(server)          # no Authorization header is sent
                self.assertTrue(payload["desk"]["configured"])
                self.assertFalse(payload["desk"]["up"])
            finally:
                worker._web_server.stop()
                worker._web_server = None
        read.assert_not_called()

    def test_a_non_holder_never_serves_the_fallback(self):
        """#592 decision: one port per host, and it follows the lease — holder only."""
        worker = desk_worker()
        worker.presence_clock = lambda: 1000.0
        worker.presence()                        # the table starts at 1000, a fresh boot
        worker.presence_clock = lambda: 1181.0
        worker.is_coordinator = lambda now=None: False
        started: list = []
        original = webui.DashboardServer.start
        webui.DashboardServer.start = lambda server: started.append(server.requested_port) \
            or "http://127.0.0.1:1/"
        try:
            said = worker._sync_web_dashboard(now=1181.0)
        finally:
            webui.DashboardServer.start = original
        self.assertIn("not the lease holder", said)
        self.assertEqual(started, [])
        self.assertIsNone(getattr(worker, "_web_server", None))

    def test_the_desk_coming_back_stops_the_fallback_and_frees_the_port(self):
        worker = self.worker()
        worker._sync_web_dashboard(now=1181.0)
        port = worker._web_server.port
        line = desk_pulse(1200.0)
        envelope, _body = parse_message(line)
        worker.presence_clock = lambda: 1200.0
        worker._note_peer_liveness(envelope, desk_event(line))
        self.assertIn("stopped: the desk is serving", worker._sync_web_dashboard(now=1201.0))
        self.assertIsNone(getattr(worker, "_web_server", None))
        probe = socket.socket()                       # the port is free for the desk again
        try:
            probe.bind(("127.0.0.1", port))
        finally:
            probe.close()


class TestThePageSaysTheDeskIsDown(unittest.TestCase):
    def test_the_state_carries_the_desk_health(self):
        health = {"configured": True, "up": False, "silent_for": 200.0,
                  "served_by": "Hermes"}
        rendered = webui.watch_state(now=1000.0, desk=health)
        self.assertFalse(rendered["desk"]["up"])
        self.assertEqual(rendered["desk"]["served_by"], "Hermes")
        self.assertIsNone(webui.watch_state(now=1000.0)["desk"])

    def test_the_page_draws_the_banner_only_when_the_desk_is_down(self):
        page = webui.page_html(title="Swarm") + webui.APP_JS
        self.assertTrue('id="desk-down"' in page)
        self.assertTrue("Desk is down: read-only view" in page)
        self.assertTrue("desk && desk.configured && !desk.up" in page)
        self.assertTrue("deskBanner(state.desk);" in page)   # the call, not only the function

    def test_the_hash_is_stripped_even_when_session_storage_is_blocked(self):
        js = webui.APP_JS
        # The token's hash is dropped whatever the storage said: a blocked sessionStorage
        # must not leave it in the address bar or the history.
        self.assertTrue("if (match) history.replaceState" in js)
        self.assertTrue("if (token && match) history.replaceState" not in js)

    def test_a_malformed_hash_token_is_ignored_not_thrown(self):
        js = webui.APP_JS
        # decodeURIComponent("...%") throws; the page must come up without a token instead.
        self.assertTrue('catch (err) {\n    token = "";' in js)


if __name__ == "__main__":
    unittest.main()
