"""Acceptance tests for #1098: fixed speaker and severity icons.

Fails on the parent commit: the transport added no ⚙️/severity icon, refusals used ⚠️/⛔,
transport notices appeared in catch-up and there was no per-project switch.
"""

from __future__ import annotations

import dataclasses
import re
import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from tests.aio import run
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel
from tests.test_project_topic_routing import A_WORK, ALPHA, B_WORK, RoutingCase
from swarmly.telegram import control as control_mod
from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram.builds import block_line
from swarmly.telegram.channel import MODEL_MARK, is_notice_prose, split_part
from tests.test_bot_names_1082 import BotNameCase
from tests.test_build_record_1067 import T1, T2, work_link

INFO = "ℹ️"
ORDER = "📌"
DECISION = "🔑"
WARNING = "⚠️"
ERROR = "❌"
TRANSPORT = "⚙️"
HANDLER = re.compile(
    r"(?i)\b(?:handled by|dealt with by|admin|home|coordinator|sender|owner|operator)\b|@\w+")


def _posted(channel):
    return [m["text"] for m in channel._test_sender.sent]


def _bot_text(row) -> str:
    text = str(row.get("text") or "")
    return re.sub(r"^<b>\[[^\]]+\]</b>\s*", "", text)


class SendingPathTests(unittest.TestCase):
    """Every sending path puts a speaker icon first."""

    def test_send_paths_add_the_fixed_icons(self):
        channel = make_channel()
        run(channel.send("hello"))
        self.assertTrue(_posted(channel)[-1].startswith(f"{TRANSPORT} {INFO} "),
                        _posted(channel)[-1])
        run(channel.send("hello", token=True))
        self.assertTrue(_posted(channel)[-1].startswith(f"{MODEL_MARK} "),
                        _posted(channel)[-1])
        run(channel.send("late"))
        self.assertTrue(_posted(channel)[-1].startswith(f"{TRANSPORT} {INFO} "),
                        _posted(channel)[-1])
        run(channel.send("resolved", token=True))
        self.assertTrue(_posted(channel)[-1].startswith(f"{MODEL_MARK} "),
                        _posted(channel)[-1])

    def test_a_callable_send_is_iconed_once_it_resolves(self):
        channel = make_channel()
        run(channel.send(lambda: "resolved later"))
        self.assertTrue(_posted(channel)[-1].startswith(f"{TRANSPORT} {INFO} "),
                        _posted(channel)[-1])
        run(channel.send(lambda: "resolved model", token=True))
        self.assertTrue(_posted(channel)[-1].startswith(f"{MODEL_MARK} "),
                        _posted(channel)[-1])

    def test_every_part_of_a_split_transport_message_has_the_icon(self):
        channel = make_channel()
        run(channel.send("word " * 2400))
        parts = _posted(channel)
        self.assertGreaterEqual(len(parts), 2)
        for part in parts:
            self.assertTrue(part.startswith(f"{TRANSPORT} {INFO} "), part[:40])

    def test_severity_follows_the_kind_of_message(self):
        channel = make_channel()
        cases = [
            ("something may go wrong; work continues", f"{TRANSPORT} {INFO} "),
            ("⚠️ something may go wrong; work continues", f"{TRANSPORT} {WARNING} "),
            ("▶ Every bot resumed.", f"{TRANSPORT} {ORDER} "),
            ("🔐 Approval needed — o/r#1", f"{TRANSPORT} {DECISION} "),
            ("⛔ only the admin can use /stop", f"{TRANSPORT} {ERROR} "),
        ]
        for text, prefix in cases:
            with self.subTest(text=text):
                run(channel.send(text))
                self.assertTrue(_posted(channel)[-1].startswith(prefix),
                                _posted(channel)[-1])

    def test_refusal_or_failure_uses_error_and_names_who_deals_with_it(self):
        channel = make_channel()
        cases = [
            "⚠️ #42 not started: home has not placed it in this topic.",
            "⚠️ #42 not started: its `Depends on:` is unresolved (missing).",
            "⚠️ WAKE refused: a reply may carry at most 3 of them",
            "⚠️ POST_TO_TOPIC refused: no project.",
            "⚠️ ROUTE skipped: o/r#42 — already in a topic.",
            "⚠️ Could not open a topic: limit reached.",
            "⛔ Not delivered to Claudebot: out of quota.",
            "⚠️ #42 is linked here but cannot start: dependency open.",
            "⚠️ hand-off to @Codex not recorded: no link.",
            "⚠️ PLAN #42 refused: four messages already.",
            "⚠️ PLAN #42 is not in this project (o/r).",
            "⛔ only the admin can close owed rows",
            "Refused: #42 is not approved by the admin.",
            "Unknown project 'app'.",
            "Invalid project name 'App'.",
            "State store conflict for 'app'; try again.",
            "This bot is quarantined and cannot act on approval cards.",
        ]
        for text in cases:
            with self.subTest(text=text):
                run(channel.send(text))
                got = _posted(channel)[-1]
                self.assertTrue(got.startswith(f"{TRANSPORT} {ERROR} "), got)
                self.assertNotIn("⚠️", got)
                self.assertNotIn("⛔", got)
                self.assertRegex(got, HANDLER)

    def test_a_notice_never_starts_with_another_bots_name(self):
        channel = make_channel()
        channel.current_coordinator = lambda *a, **k: "Claudebot"
        text = block_line(channel, "o/r", 42)
        run(channel.send(text))
        got = _posted(channel)[-1]
        self.assertTrue(got.startswith(f"{TRANSPORT} {ERROR} "), got)
        self.assertFalse(got.startswith(f"{TRANSPORT} {ERROR} Claudebot"), got)
        self.assertNotIn("Claudebot: ", got[:40])
        self.assertRegex(got, HANDLER)


class DirectSendingPathTests(RoutingCase):
    """The bot.send_message paths carry the icon too, and the project switch turns it off."""

    def test_approval_card_topic_card_and_inbox_messages_carry_the_icons(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            card = cards_mod.Card(
                id="card-1", kind=cards_mod.SUGGESTION, chat_id=GROUP,
                thread_id=A_WORK, title="Pick", project="alpha",
                items=[f"{ALPHA}#42 Fix"], created_at=1.0, text="Choose")
            run(channel._send_topic_card(card, "Choose a topic"))
            card_row = [r for r in channel.bot.sent if r.get("reply_markup")][-1]
            self.assertTrue(_bot_text(card_row).startswith(f"{TRANSPORT} {DECISION} "),
                            _bot_text(card_row)[:60])
            run(channel._send_inbox_message("alpha: CI failed"))
            inbox_row = [r for r in channel.bot.sent if "CI failed" in str(r.get("text"))][-1]
            self.assertTrue(_bot_text(inbox_row).startswith(f"{TRANSPORT} "),
                            _bot_text(inbox_row)[:60])

    def test_approval_card_is_a_decision_icon(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            self.say(channel, f"Open PR: {ALPHA}#42", A_WORK)
            cards = [r for r in channel.bot.sent
                     if str(r.get("text", "")).find("Approval needed") >= 0]
            self.assertTrue(cards, channel.bot.sent)
            got = _bot_text(cards[-1])
            self.assertTrue(got.startswith(f"{TRANSPORT} {DECISION} "), got[:80])

    def test_switching_speaker_icons_off_per_project_restores_the_old_messages(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            base = channel.effective_projects
            channel.effective_projects = lambda: {
                key: dataclasses.replace(proj, speaker_icons=(key != "alpha"))
                for key, proj in base().items()}
            channel._sender = None
            run(channel.send("⚠️ #42 not started: no placement.", chat_id=GROUP,
                             thread_id=A_WORK, notice=True))
            alpha = _bot_text(channel.bot.sent[-1])
            self.assertTrue(alpha.startswith("⚠️ "), alpha[:80])
            self.assertNotIn(TRANSPORT, alpha)
            run(channel.send("⚠️ #42 not started: no placement.", chat_id=GROUP,
                             thread_id=B_WORK, notice=True))
            beta = _bot_text(channel.bot.sent[-1])
            self.assertTrue(beta.startswith(f"{TRANSPORT} {ERROR} "), beta[:80])


class RecognitionTests(unittest.TestCase):

    def test_old_and_new_notice_formats_are_recognised(self):
        for old in ("⚠️ paused here", "⛔ only the admin can", "↪ moved this",
                    "❌ failed", "⏳ busy", "🧊 frozen"):
            with self.subTest(old=old):
                self.assertTrue(is_notice_prose(old))
        for new in (f"{TRANSPORT} {INFO} paused here",
                    f"{TRANSPORT} {ORDER} moved this",
                    f"{TRANSPORT} {DECISION} approval needed",
                    f"{TRANSPORT} {WARNING} waiting",
                    f"{TRANSPORT} {ERROR} failed"):
            with self.subTest(new=new):
                self.assertTrue(is_notice_prose(new))

    def test_old_and_new_notices_do_not_start_a_turn(self):
        channel = make_channel()
        for text in ("[Codex] ⚠️ paused here: a person needs to post",
                     f"[Codex] {TRANSPORT} {INFO} paused here: a person needs to post",
                     f"[Codex] {TRANSPORT} {ERROR} #42 not started: no placement."):
            with self.subTest(text=text):
                self.assertFalse(channel.should_respond(
                    event(text, username="CodexBot", author_id=202, is_bot=True))[0])

    def test_new_split_continuation_is_recognised(self):
        part = split_part(f"[Hermes] {TRANSPORT} {INFO} ↪ (2/2 #abc123) tail")
        self.assertIsNotNone(part)
        self.assertEqual((part.index, part.total, part.body), (2, 2, "tail"))
        old = split_part("[Hermes] ↪ (2/2 #abc123) tail")
        self.assertIsNotNone(old)
        self.assertEqual(old.body, "tail")


class CatchUpTests(unittest.TestCase):

    def test_catch_up_contains_no_transport_notice(self):
        from swarmly.telegram.adapters import EchoAdapter

        class Recording(EchoAdapter):
            WANTS_TOPIC_RECAP = True

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.prompts = []

            async def respond(self, message):
                self.prompts.append(message.text)
                return await super().respond(message)

        adapter = Recording("Hermes")
        channel = make_channel(adapter=adapter)
        channel._topic_memory.record(
            GROUP, 536, "Codex",
            "[Codex] ⚠️ paused here: a person needs to post in this topic", 3)
        channel._topic_memory.record(
            GROUP, 536, "Codex",
            f"[Codex] {TRANSPORT} {WARNING} still paused here: a person needs to post", 4)
        channel._topic_memory.record(GROUP, 536, "Claudebot", "Review the PR please", 5)

        def say(text, **kw):
            kw.setdefault("author_id", ADMIN_ID)
            kw.setdefault("username", "alice")
            kw.setdefault("is_bot", False)
            run(channel.handle_event(event(text, thread_id=536, **kw)))

        say("the task", message_id=2)
        say("@HermesBot go", message_id=6)
        recap = adapter.prompts[-1]
        self.assertIn("Review the PR please", recap)
        self.assertNotIn("paused here", recap)
        self.assertNotIn("still paused here", recap)
        # a new transport notice arriving live is not kept for the next turn either
        say(f"[Codex] {TRANSPORT} {INFO} moved this to topic 9",
            username="CodexBot", author_id=202, is_bot=True, message_id=7)
        say("@HermesBot go", message_id=8)
        recap = adapter.prompts[-1]
        self.assertNotIn("moved this to topic", recap)


class RefusalNoteTests(unittest.TestCase):

    def test_a_refusal_note_appended_to_a_bots_reply_uses_error_and_names_who_deals(self):
        channel = make_channel()
        out = channel.apply_wake_lines(
            "hello\nWAKE progress o/r#1 from Hermes every=1", event("hi"))
        run(channel.send(out, token=True))
        posted = _posted(channel)[-1]
        self.assertIn("❌ WAKE refused:", posted)
        self.assertNotIn("⚠️", posted)
        self.assertIn("Handled by Hermes.", posted)


class MoreSendingPathTests(RoutingCase):

    def test_notice_pointer_and_plan_sends_carry_the_icon(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            run(channel._send_message_notice("a notice", chat_id=GROUP,
                                             thread_id=A_WORK))
            self.assertTrue(_posted(channel)[-1].startswith("⚙️ "),
                            _posted(channel)[-1][:40])
            run(channel._post_inbox_pointer(GROUP, 999, "see the card"))
            row = [r for r in channel.bot.sent if "see the card" in str(r.get("text"))][-1]
            self.assertTrue(_bot_text(row).startswith("⚙️ "), _bot_text(row)[:40])

    def test_dashboard_card_carries_the_transport_info_icon(self):
        from tests.test_control_center import FakeBot
        from tests.test_telegram_channel import make_config
        channel = make_channel(make_config(control={"chat_id": GROUP}))
        channel.bot = FakeBot()
        run(channel.refresh_control_center())
        self.assertTrue(any(str(row.get("text", "")).startswith("⚙️ ℹ️ SWARM")
                            for row in channel.bot.sent), channel.bot.sent)

    def test_switching_off_also_restores_direct_card_messages(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            base = channel.effective_projects
            channel.effective_projects = lambda: {
                key: dataclasses.replace(proj, speaker_icons=(key != "alpha"))
                for key, proj in base().items()}
            self.say(channel, f"Open PR: {ALPHA}#42", A_WORK)
            cards = [r for r in channel.bot.sent if "Approval needed" in str(r.get("text"))]
            self.assertTrue(cards, channel.bot.sent)
            self.assertTrue(_bot_text(cards[-1]).startswith("🔐 Approval needed"),
                            _bot_text(cards[-1])[:60])


class EverySendingPathTests(RoutingCase):

    def test_every_direct_sending_path_carries_the_icon(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            seen = []

            def note(label, text):
                seen.append((label, str(text or "")))

            run(channel._offer_picker("bot.effort"))
            note("control picker", _bot_text(channel.bot.sent[-1]))
            run(channel._offer_confirm(SimpleNamespace(
                code="123456", action="bot.pause", value="on",
                text="Confirm pause?")))
            note("control confirm", _bot_text(channel.bot.sent[-1]))

            plan = {"repo": ALPHA, "number": 42, "topic_chat": GROUP,
                    "topic_thread": A_WORK, "items": [], "status": "pending_home",
                    "topic_title": "alpha work"}
            run(channel._post_or_edit_plan_post(plan))
            note("plan post", _bot_text(channel.bot.sent[-1]))
            plan["status"] = "accepted"
            run(channel._edit_plan_post(plan))
            note("plan edit", _bot_text(channel.bot.edits[-1]))

            rows = [[{"text": "Open", "callback_data": "ctl:x"}]]
            run(channel._post_topics_board("alpha", GROUP, A_WORK,
                                           text="Topics board", rows=rows))
            note("topics board post", _bot_text(channel.bot.sent[-1]))
            board = channel._topics_boards()["alpha"]
            run(channel._edit_topics_board("alpha", board, "Topics board v2", rows))
            note("topics board edit", _bot_text(channel.bot.edits[-1]))

            run(channel._edit_approval_card(
                SimpleNamespace(chat_id=GROUP, thread_id=A_WORK, message_id=123),
                "Approval needed — o/r#1", []))
            note("approval card edit", _bot_text(channel.bot.edits[-1]))

            card = cards_mod.Card(
                id="t1", kind=cards_mod.SUGGESTION, chat_id=GROUP,
                thread_id=A_WORK, title="Pick", project="alpha", items=[],
                text="Choose", created_at=1.0)
            card.message_id = 55
            run(channel._edit_topic_card(card, "Choose a topic"))
            note("topic card edit", _bot_text(channel.bot.edits[-1]))

            run(channel._send_inbox_message("alpha: CI failed"))
            note("inbox message", _bot_text(channel.bot.sent[-1]))
            run(channel._post_inbox_pointer(GROUP, 999, "see the card"))
            note("inbox pointer", _bot_text(channel.bot.sent[-1]))

            run(channel._post_in_general("x" * 4096, None, True, GROUP, 999,
                                         silent=True))
            note("General note", _bot_text([r for r in channel.bot.sent
                                            if "meant for topic" in str(r.get("text"))][-1]))

            for label, text in seen:
                with self.subTest(path=label):
                    self.assertTrue(text.startswith("⚙️ "), f"{label}: {text[:80]}")

    def test_quarantine_release_card_is_a_decision(self):
        from tests.test_quarantine import _bot
        from tests.test_unquarantine import quarantined
        ch = _bot("Antigravity", "AntigravityBot",
                  {"Hermes": "HermesBot", "Codex": "CodexBot"})
        quarantined(ch)
        run(ch._maybe_post_release_card(now=1_800_000_000.0))
        text = ch._test_sender.sent[-1]["text"]
        self.assertTrue(text.startswith("⚙️ 🔑 RELEASE "), text[:80])
        self.assertIsNotNone(ch._RELEASE_CARD.match(text), text[:80])

    def test_desk_status_reply_carries_the_info_icon(self):
        from tests.test_desk import FakeBot, FakeDispatcher
        from swarmly.telegram.desk.app import DeskApp
        from swarmly.telegram.desk.config import DeskConfig
        with TemporaryDirectory() as tmp:
            bot = FakeBot()
            app = DeskApp(DeskConfig.from_dict({"desk": {
                "name": "SwarmDeskBot", "bot_token": "1:x",
                "home_channel_id": GROUP, "admin_user_id": 42,
                "state_dir": tmp}}), bot=bot, dispatcher=FakeDispatcher(),
                serve_page=False)
            run(app.on_message(SimpleNamespace(
                message_id=6, chat=SimpleNamespace(id=GROUP),
                from_user=SimpleNamespace(id=42), text="/status@SwarmDeskBot")))
        self.assertTrue(bot.sent, "the desk did not answer /status")
        self.assertTrue(bot.sent[-1]["text"].startswith("⚙️ ℹ️ STATUS"),
                        bot.sent[-1]["text"][:80])

    def test_route_stop_notice_starts_with_the_order_not_another_bot(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            builder = {"topic": A_WORK, "agent": "Hermes", "handle": "HermesBot",
                       "chat": GROUP}
            run(channel._close_earlier_build(
                channel.effective_projects().get("alpha"), ALPHA, 42, builder, B_WORK))
            text = _posted(channel)[-1]
            self.assertTrue(text.startswith("⚙️ 📌 Order for #42: stop building"),
                            text[:80])
            self.assertNotIn("@HermesBot: stop building", text)
            self.assertIn("@HermesBot", text)

    def test_switching_off_restores_card_and_board_edits(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            base = channel.effective_projects
            channel.effective_projects = lambda: {
                key: dataclasses.replace(proj, speaker_icons=(key != "alpha"))
                for key, proj in base().items()}
            run(channel._edit_approval_card(
                SimpleNamespace(chat_id=GROUP, thread_id=A_WORK, message_id=123),
                "Approval needed — o/r#1", []))
            self.assertNotIn("⚙️", str(channel.bot.edits[-1]["text"]))
            card = cards_mod.Card(
                id="t2", kind=cards_mod.SUGGESTION, chat_id=GROUP,
                thread_id=A_WORK, title="Pick", project="alpha", items=[],
                text="Choose", created_at=1.0)
            card.message_id = 56
            run(channel._edit_topic_card(card, "Choose a topic"))
            self.assertNotIn("⚙️", str(channel.bot.edits[-1]["text"]))


class HeuristicBoundaryTests(unittest.TestCase):

    def test_a_bots_own_warning_lines_are_not_rewritten(self):
        channel = make_channel()
        run(channel.send("Heads up:\n⚠️ Cannot reproduce the bug yet.", token=True))
        posted = _posted(channel)[-1]
        self.assertIn("⚠️ Cannot reproduce the bug yet.", posted)
        self.assertNotIn("Handled by", posted)

    def test_an_info_notice_mentioning_missing_or_expired_stays_info(self):
        channel = make_channel()
        for text in ("the cache is missing an entry",
                     "the old row has expired already",
                     "head no longer needs approval"):
            with self.subTest(text=text):
                run(channel.send(text))
                got = _posted(channel)[-1]
                self.assertTrue(got.startswith(f"{TRANSPORT} {INFO} "), got)
                self.assertNotIn("handled by", got.lower())


class ConfigTests(unittest.TestCase):

    def test_speaker_icons_is_a_project_setting_in_config_and_records(self):
        from tests.test_telegram_channel import make_config
        from swarmly.telegram.projects import (project_speaker_icons, project_to_record)
        cfg = make_config(projects={"app": {
            "repo": "org/app", "cwd": "/tmp", "topics": [1],
            "members": {"Hermes": {"roles": ["coordinator"]}},
            "speaker_icons": False}})
        project = cfg.projects["app"]
        self.assertIs(project.speaker_icons, False)
        record = project_to_record(project, updated_by="Hermes", updated_at="now")
        self.assertIs(record["speaker_icons"], False)
        self.assertIs(project_speaker_icons(record), False)
        self.assertIs(project_speaker_icons({"speaker_icons": True}), True)


class ProjectCommandSwitchTests(BotNameCase):

    def test_project_command_switches_speaker_icons_off(self):
        from swarmly.state import keys as K
        with TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=()),)),
                (T2, "Other work", ())))
            coord = self.channels["Claudebot"]

            async def go():
                await coord.handle_event(event(
                    "/project speaker-icons app off", author_id=ADMIN_ID,
                    username="admin", is_bot=False, thread_id=T2, message_id=900))
                for task in list(getattr(coord.state_link, "_tasks", ())):
                    if not task.done():
                        await task
                await coord.state_link.store.refresh()

            run(go())
            record = coord.state_link.store.read(K.project("app")) or {}
            self.assertIs(record.get("speaker_icons"), False,
                          "the command did not write the project switch")


class DashboardSwitchTests(unittest.TestCase):

    def test_dashboard_control_exists_and_writes_the_same_line(self):
        from swarmly.telegram.desk.actions import DeskActions
        from tests.test_desk_web import desk_config, real_state

        self.assertIsNotNone(control_mod.control("project.speaker_icons"))
        with TemporaryDirectory() as tmp:
            state = real_state(tmp)
            run(state.link.store.start())
            notes = []

            async def send_note(text):
                notes.append(text)

            actions = DeskActions(desk_config(tmp), state=state, send_note=send_note)
            rows = {row["action"]: row for row in actions.controls()["controls"]}
            self.assertIn("project.speaker_icons", rows)
            self.assertEqual(rows["project.speaker_icons"]["where"], "project")

            async def seed():
                await state.link.admin_write("project/app", {
                    "repo": "org/app", "state": "active", "enabled": True,
                    "members": {}, "topics": [], "monitoring": True,
                    "home_coordination": False, "clean_names": True,
                    "placement_guard": True, "home_placement": True,
                    "speaker_icons": True, "home_topic": None})

            run(seed())
            off = run(actions.act({"action": "project.speaker_icons",
                                   "target": "app", "value": "off"}))
            self.assertTrue(off.get("ok"), off)
            self.assertTrue(any("CONTROL project.speaker_icons" in n
                                and "target=app" in n and "value=off" in n
                                for n in notes), notes)
            notes.clear()
            on = run(actions.act({"action": "project.speaker_icons",
                                  "target": "app", "value": "on"}))
            self.assertTrue(on.get("confirm"), on)
            done = run(actions.act({"code": on["confirm"]}))
            self.assertTrue(done.get("ok"), done)
            self.assertTrue(any("CONTROL project.speaker_icons" in n
                                and "value=on" in n for n in notes), notes)


if __name__ == "__main__":
    unittest.main()
