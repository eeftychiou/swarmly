"""The desk's page actions (dashboard v2 §4.2/§10, slice 3.1, #594).

Acceptance: pause, settings and resume-from-pause work from the desk's page, and a
quarantined bot's resume is refused with "Release in Telegram". The page's press must leave
the desk as one CONTROL note from the desk's own account, which a worker then applies by the
sender's Telegram id.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from tempfile import TemporaryDirectory
from typing import Any

from swarmly.telegram import webui
from swarmly.telegram.control_press import TARGET, PressPolicy, parse_note
from swarmly.telegram.desk.app import DeskApp
from swarmly.telegram.presence import Pulse
from swarmly.telegram.snapshot import Snapshot
from swarmly.telegram.wire import parse_message
from tests.test_desk import FakeBot, FakeDispatcher
from tests.test_desk_web import ADMIN_ID, desk_config, real_state
from tests.test_telegram_channel import make_channel, make_config

#: The desk bot's Telegram id: its FakeBot is id 9, and workers name it in desk.user_id.
DESK_ID = 9


def state_with_a_snapshot(tmp: str) -> Any:
    """The 2.3 reader with one peer that reports what it can run (choices, settings)."""
    state = real_state(tmp)
    now = float(state.clock()) + 1.0
    status = Snapshot(alias="Claudebot", state="idle", at=now, every=60.0,
                      model="claude-opus", effort="high",
                      models=("claude-opus", "claude-sonnet"),
                      efforts=("low", "medium", "high"), max_parallel_turns=2).to_dict()
    state.presence.note(Pulse(alias="Claudebot", at=now, status=status), seen_at=now)
    return state


class RunningDesk:
    """A desk whose event loop stays alive in a thread, as it does in production."""

    def __init__(self, app: DeskApp):
        self.app = app
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)

    def __enter__(self) -> DeskApp:
        self.thread.start()
        asyncio.run_coroutine_threadsafe(self.app.start(), self.loop).result(20)
        return self.app

    def __exit__(self, *exc: Any) -> None:
        try:
            asyncio.run_coroutine_threadsafe(self.app.stop(), self.loop).result(10)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(5)
            self.loop.close()


class DeskPageCase(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = state_with_a_snapshot(self.tmp.name)

    def running(self) -> RunningDesk:
        app = DeskApp(desk_config(self.tmp.name), bot=FakeBot(),
                      dispatcher=FakeDispatcher(), state=self.state, serve_page=True)
        return RunningDesk(app)

    def token(self, app: DeskApp) -> str:
        return app.ensure_local_token()

    def read(self, app: DeskApp, token: str) -> dict:
        url = f"http://127.0.0.1:{app.server.port}{webui.STATE_PATH}"
        request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))

    def post(self, app: DeskApp, token: str, body: dict) -> tuple[int, dict]:
        url = f"http://127.0.0.1:{app.server.port}{webui.ACTION_PATH}"
        request = urllib.request.Request(
            url, data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + token})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def notes(self, app: DeskApp) -> list:
        out = []
        for sent in getattr(app.bot, "sent", []):
            text = str(sent.get("text") or "")
            if "intent=CONTROL" not in text:
                continue
            _envelope, body = parse_message(text)
            note = parse_note(body)
            if note is not None:
                out.append(note)
        return out

    def worker(self) -> Any:
        # The card the page names is "Claudebot", so the receiving worker is that bot.
        return make_channel(make_config(
            agent={"alias": "Claudebot", "name": "ClaudeBot", "admin_user_id": ADMIN_ID},
            desk={"user_id": DESK_ID}))


class TestThePageCarriesTheDesksTiers(DeskPageCase):
    def test_the_page_offers_pause_settings_and_resume_with_each_bots_choices(self):
        with self.running() as app:
            payload = self.read(app, self.token(app))
        by_action = {row["action"]: row for row in payload["controls"]["controls"]}
        for action in ("bot.pause", "bot.resume", "bot.settings"):
            self.assertIn(action, by_action)
        self.assertNotIn("bot.unquarantine", by_action)      # tier 3 is Team's, not the page's
        self.assertEqual(
            by_action["bot.model"]["per_bot"]["Claudebot"],
            [{"label": "claude-opus", "value": "claude-opus"},
             {"label": "claude-sonnet", "value": "claude-sonnet"}])
        fields = {row["key"]: row for row in
                  by_action["bot.settings"]["settings"]["Claudebot"]}
        self.assertEqual(fields["model"]["value"], "claude-opus")
        self.assertEqual(fields["effort"]["choices"],
                         [{"label": "low", "value": "low"},
                          {"label": "medium", "value": "medium"},
                          {"label": "high", "value": "high"}])

    def test_a_tier_3_release_never_leaves_the_desk(self):
        with self.running() as app:
            status, answer = self.post(app, self.token(app),
                                       {"action": "bot.unquarantine", "target": "Claudebot"})
            self.assertEqual(answer["text"], "Release in Telegram")
            self.assertFalse(answer["ok"])
            self.assertEqual(self.notes(app), [])

    def test_no_page_control_reaches_a_quarantined_bot(self):
        """§4.3/§4.4: a quarantined bot is released on Telegram, not from the page.

        Pause and settings are refused with the resume, not only the two release-shaped
        actions: the page cannot command an isolated bot at all, and a setting applied on
        release would be a staged change nobody approved in Telegram.
        """
        with self.running() as app:
            # What the desk last read from the store: the link refreshes at start and then
            # follows the store's quarantine records.
            self.state.link.quarantine = {"Claudebot": {"reason": "honeytoken", "since": 1.0}}
            token = self.token(app)
            for body in ({"action": "bot.resume", "target": "Claudebot"},
                         {"action": "bot.restart", "target": "Claudebot"},
                         {"action": "bot.pause", "target": "Claudebot"},
                         {"action": "bot.settings", "target": "Claudebot",
                          "value": "model=opus"}):
                status, answer = self.post(app, token, body)
                self.assertFalse(answer["ok"], body)
                self.assertEqual(answer["text"], "Release in Telegram", body)
            self.assertEqual(self.notes(app), [])

    def test_a_bot_control_without_a_target_is_refused_not_sent_as_self(self):
        with self.running() as app:
            token = self.token(app)
            for body in ({"action": "bot.pause"},
                         {"action": "bot.pause", "target": "self"},
                         {"action": "bot.settings", "value": "model=opus"}):
                status, answer = self.post(app, token, body)
                self.assertFalse(answer["ok"], body)
                self.assertEqual(answer["refused"], TARGET, body)
            self.assertEqual(self.notes(app), [])


class TestPauseAndResumeFromThePage(DeskPageCase):
    def test_pause_then_resume_are_notes_a_worker_applies(self):
        worker = self.worker()
        with self.running() as app:
            status, answer = self.post(app, self.token(app),
                                       {"action": "bot.pause", "target": "Claudebot"})
            self.assertEqual(status, 200)
            self.assertTrue(answer["ok"], answer)
            notes = self.notes(app)
            self.assertEqual(len(notes), 1)
            self.assertEqual((notes[0].action, notes[0].target), ("bot.pause", "Claudebot"))
            self.assertEqual(notes[0].by, str(app.config.admin_user_id))
            applied = worker.apply_control_note(
                PressPolicy.log_line(notes[0].action, notes[0].target, notes[0].by,
                                     time.time(), done=True),
                sender="SwarmDeskBot", author_id=DESK_ID)
            self.assertNotIn("refused", applied)
            self.assertTrue(worker._frozen)
            self.assertEqual(worker._freeze_ref, "pause")
            status, answer = self.post(app, self.token(app),
                                       {"action": "bot.resume", "target": "Claudebot"})
            self.assertTrue(answer["ok"], answer)
            notes = self.notes(app)
            self.assertEqual((notes[-1].action, notes[-1].target), ("bot.resume", "Claudebot"))
            worker.apply_control_note(
                PressPolicy.log_line(notes[-1].action, notes[-1].target, notes[-1].by,
                                     time.time(), done=True),
                sender="SwarmDeskBot", author_id=DESK_ID)
            self.assertFalse(worker._frozen)

    def test_settings_from_the_page_are_a_forwarded_note(self):
        with self.running() as app:
            status, answer = self.post(
                app, self.token(app),
                {"action": "bot.settings", "target": "Claudebot", "value": "model=opus"})
            self.assertEqual(status, 200, answer)
            self.assertTrue(answer["ok"], answer)
            notes = self.notes(app)
            self.assertEqual(len(notes), 1)
            self.assertEqual(notes[0].action, "bot.settings")
            self.assertEqual(notes[0].target, "Claudebot")
            self.assertEqual(notes[0].value, "model=opus")

    def test_a_restart_takes_the_second_tap_before_its_note(self):
        with self.running() as app:
            token = self.token(app)
            status, answer = self.post(app, token,
                                       {"action": "bot.restart", "target": "Claudebot"})
            self.assertEqual(answer["verdict"], "confirm", answer)
            self.assertTrue(answer["confirm"])
            self.assertEqual(self.notes(app), [])
            status, answer = self.post(app, token, {"code": answer["confirm"]})
            self.assertTrue(answer["ok"], answer)
            self.assertEqual([note.action for note in self.notes(app)], ["bot.restart"])


if __name__ == "__main__":
    unittest.main()
