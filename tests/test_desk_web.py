"""The desk serves the read-only page (dashboard v2 §3.3/§9, slice 2.4, #579).

The page must render from the desk with every worker stopped, and the Mini App's ``initData``
is checked against the desk's own bot token -- not a worker's. Since 3.1 the desk carries the
admin's presses as its own CONTROL notes, so a write needs the token or the login; the press
path itself is ``test_desk_actions.py``.
"""

from __future__ import annotations

import asyncio
import json
import time
import unittest
import urllib.error
import urllib.request
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from swarmly.telegram import webui
from swarmly.telegram.desk.app import DeskApp
from swarmly.telegram.desk.config import DeskConfig
from swarmly.telegram.snapshot import Snapshot
from tests.test_desk import FakeBot, FakeDispatcher
from tests.test_telegram_channel import GROUP
from tests.test_web_dashboard import ADMIN_ID, TOKEN, init_data


def desk_config(tmp, **overrides):
    desk = {"name": "SwarmDeskBot", "bot_token": TOKEN, "home_channel_id": GROUP,
            "admin_user_id": ADMIN_ID, "state_dir": tmp, "web_port": 0}
    desk.update(overrides)
    return DeskConfig.from_dict({"desk": desk})


def real_state(tmp):
    """The 2.3 reader with one peer's pulse and an empty-but-ready store: no worker runs."""
    from swarmly.state.telegram_store import TelegramStore
    from swarmly.telegram.desk.state import DeskState
    from swarmly.telegram.presence import Pulse
    from tests.test_state_store import Clock, FakeGroup, FakeIO

    clock = Clock()
    group = FakeGroup(clock)
    state = DeskState(desk_config(tmp), clock=clock,
                      store=TelegramStore("desk", FakeIO(group, "desk"), clock=clock))
    now = clock()
    status = Snapshot(alias="Claudebot", state="idle", at=now, every=60.0,
                      model="claude", rev="abc123").to_dict()
    status["usage"] = {"today": {"turns": 2, "tokens_in": 10, "tokens_out": 5,
                                 "cost_usd": 0.25}}
    state.presence.note(Pulse(alias="Claudebot", at=now, rev="abc123",
                              role="coordinator", status=status), seen_at=now)
    return state


class DeskPageCase(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def app(self, **overrides):
        return DeskApp(desk_config(self.tmp.name, **overrides), bot=FakeBot(),
                       dispatcher=FakeDispatcher(), state=real_state(self.tmp.name),
                       serve_page=True)

    def get(self, url, path="", *, host="", init="", bearer="", origin="", data=None,
            method="GET"):
        headers = {}
        if host:
            headers["Host"] = host
        if init:
            headers[webui.INIT_HEADER] = init
        if bearer:
            headers["Authorization"] = "Bearer " + bearer
        if origin:
            headers["Origin"] = origin
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url.rstrip("/") + path, headers=headers,
                                         data=data, method=method)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()


class TestThePageRenders(DeskPageCase):
    def test_the_page_and_state_render_with_no_worker_running(self):
        app = self.app()
        asyncio.run(app.start())
        try:
            self.assertTrue(app.server.running)
            status, body = self.get(app.server.url)
            self.assertEqual(status, 200)
            self.assertIn(b"Swarm desk", body)
            status, body = self.get(app.server.url, webui.STATE_PATH,
                                    bearer=app.ensure_local_token())
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertEqual([bot["alias"] for bot in payload["bots"]], ["Claudebot"])
            self.assertEqual(payload["bots"][0]["role"], "coordinator")
            self.assertEqual(payload["bots"][0]["turns"], 2)
            # 3.1: the desk's page offers the admin's presses as the desk's own notes.
            actions = {row["action"] for row in payload["controls"]["controls"]}
            self.assertIn("bot.pause", actions)
            self.assertNotIn("bot.unquarantine", actions)   # tier 3 never leaves Telegram
        finally:
            asyncio.run(app.stop())

    def test_the_desk_page_refuses_a_write_without_its_token(self):
        app = self.app()
        asyncio.run(app.start())
        try:
            status, body = self.get(app.server.url, webui.ACTION_PATH, data=b"{}",
                                    method="POST")
            self.assertEqual(status, 403)
            self.assertEqual(json.loads(body)["refused"], "auth")
            self.assertEqual(
                [sent for sent in app.bot.sent if "intent=CONTROL" in sent["text"]], [])
        finally:
            asyncio.run(app.stop())


class TestTheMiniAppLogin(DeskPageCase):
    def app(self):
        return super().app(public_host="desk.example.ts.net")

    def test_a_public_state_read_needs_the_desks_own_login(self):
        app = self.app()
        asyncio.run(app.start())
        try:
            host = "desk.example.ts.net"
            self.assertEqual(self.get(app.server.url, webui.STATE_PATH, host=host)[0], 403)
            minted = init_data(token=TOKEN, admin=ADMIN_ID, auth_date=time.time())
            status, body = self.get(app.server.url, webui.STATE_PATH, host=host, init=minted)
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body)["bots"][0]["alias"], "Claudebot")
            # A login signed for another bot's token is not this desk's.
            other = init_data(token="999:NOT-THE-DESK", admin=ADMIN_ID,
                              auth_date=time.time())
            self.assertEqual(self.get(app.server.url, webui.STATE_PATH, host=host,
                                      init=other)[0], 403)
            # A name the desk does not answer for is a 404, not a login prompt.
            self.assertEqual(self.get(app.server.url, webui.STATE_PATH,
                                      host="evil.example")[0], 404)
        finally:
            asyncio.run(app.stop())

    def test_the_page_itself_loads_before_the_login(self):
        app = self.app()
        asyncio.run(app.start())
        try:
            status, body = self.get(app.server.url, host="desk.example.ts.net")
            self.assertEqual(status, 200)
            self.assertIn(b"<script", body)
        finally:
            asyncio.run(app.stop())




class TestTheLocalToken(DeskPageCase):
    """§9 (2.5): the desktop page is the admin's, with the token ``desk url`` prints."""

    def test_a_loopback_read_with_the_desk_token_is_the_admin(self):
        app = self.app()
        asyncio.run(app.start())
        try:
            token = app.ensure_local_token()
            # The page loads before the token; what is locked is the data behind it.
            self.assertEqual(self.get(app.server.url)[0], 200)
            self.assertEqual(self.get(app.server.url, webui.STATE_PATH)[0], 403)
            status, body = self.get(app.server.url, webui.STATE_PATH, bearer=token)
            self.assertEqual(status, 200, body)
            self.assertTrue(json.loads(body)["admin"])
            # Another token is not this desk's, loopback or not.
            self.assertEqual(self.get(app.server.url, webui.STATE_PATH,
                                      bearer=token + "x")[0], 403)
        finally:
            asyncio.run(app.stop())

    def test_a_rewritten_host_is_refused_even_with_the_token(self):
        app = self.app(public_host="desk.example.ts.net")
        asyncio.run(app.start())
        try:
            token = app.ensure_local_token()
            status, body = self.get(app.server.url, webui.STATE_PATH,
                                    host="desk.example.ts.net", bearer=token)
            self.assertEqual(status, 403, body)
            self.assertIn("loopback", json.loads(body).get("text", ""))
            # The same token still answers on the loopback Host.
            self.assertEqual(self.get(app.server.url, webui.STATE_PATH,
                                      bearer=token)[0], 200)
        finally:
            asyncio.run(app.stop())

    def test_the_served_page_takes_the_token_from_the_url_hash(self):
        """The other half of the door: `desk url` puts the token in the hash, and the page
        keeps it for the tab and sends it as a Bearer on every read."""
        app = self.app()
        asyncio.run(app.start())
        try:
            status, body = self.get(app.server.url, webui.SCRIPT_PATH)
            self.assertEqual(status, 200)
            script = body.decode("utf-8")
            self.assertIn("location.hash.match(/(?:^|[#&])t=([^&]*)/)", script)
            self.assertIn('sessionStorage.setItem("dashboard-token"', script)
            self.assertIn('headers["Authorization"] = "Bearer " + LOCAL', script)
        finally:
            asyncio.run(app.stop())

    def test_a_cross_origin_write_is_refused(self):
        app = self.app(public_host="desk.example.ts.net")
        asyncio.run(app.start())
        try:
            token = app.ensure_local_token()
            asked = []
            # 2.6 wires the write path; the desk is read-only today, so this test installs
            # one to prove the local token guards writes, not only reads (§9's CSRF rule).
            app.server.action = lambda body: asked.append(body) or {"ok": True, "text": "ran"}
            status, body = self.get(
                app.server.url, webui.ACTION_PATH,
                data=json.dumps({"action": "x"}).encode(), method="POST",
                bearer=token, origin="https://desk.example.ts.net")
            self.assertEqual(status, 403, body)
            self.assertIn("Origin", json.loads(body).get("text", ""))
            self.assertEqual(asked, [])              # nothing ran
            # The loopback page's own origin writes, with the same token.
            status, body = self.get(
                app.server.url, webui.ACTION_PATH,
                data=json.dumps({"action": "x"}).encode(), method="POST", bearer=token,
                origin="http://127.0.0.1:%d" % app.server.port)
            self.assertEqual(status, 200, body)
            self.assertEqual(asked, [{"action": "x"}])
        finally:
            asyncio.run(app.stop())


if __name__ == "__main__":
    unittest.main()
