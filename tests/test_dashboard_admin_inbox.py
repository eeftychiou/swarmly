"""Tests for #951: Dashboard v2 Admin inbox panel + counts-only pulse line."""

from __future__ import annotations

import json
import tempfile
import time
import types
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from swarmly.telegram import approval_card as ac
from swarmly.telegram import topic_cards as tc
from swarmly.telegram import webui
from swarmly.telegram.desk.app import DeskApp
from swarmly.telegram.desk.config import DeskConfig
from swarmly.telegram.owed import Row
from swarmly.telegram.snapshot import Snapshot
from tests.test_control_center import FakeBot
from tests.test_telegram_channel import ADMIN_ID, GROUP, make_channel, make_config


class DashboardAdminInboxTests(unittest.TestCase):
    def _channel(self, *, tmp: str = "", limits: dict | None = None):
        extra = {"state": {"dir": tmp}} if tmp else {}
        cfg = make_config(limits=limits or {}, **extra)
        if tmp:
            cfg.source_path = Path(tmp) / "config.yaml"
        ch = make_channel(cfg)
        ch.bot = FakeBot(shared_pin=True)
        return ch

    def test_snapshot_whitelists_pending_approvals_and_missing_reads_unknown(self):
        snap_old = Snapshot.from_dict({"alias": "Codex", "state": "idle"})
        self.assertIsNone(snap_old.pending_approvals)

        snap_dirty = Snapshot.from_dict({
            "alias": "Antigravity",
            "state": "idle",
            "pending_approvals": [{
                "card_token": "tok123",
                "kind": "approval",
                "binding": "o/r#1",
                "short_head": "abcdef1",
                "status": "open",
                "posted_at": 1000.0,
                "message_id": 77,
                "summary": "QA: fix",
                "card_url": "https://evil.example/phish",
                "chat_id": -100999,
                "event": "-100999:55",
                "poster_alias": "SpoofedBot",
            }],
        })
        d = snap_dirty.to_dict()
        row = d["pending_approvals"][0]
        self.assertNotIn("card_url", row)
        self.assertNotIn("chat_id", row)
        self.assertNotIn("event", row)
        self.assertNotIn("poster_alias", row)
        self.assertIn("Q\u200bA", row["summary"])

        view = webui.inbox_view(
            now=1000.0,
            snapshots=[snap_old, snap_dirty],
            home_chat_id=GROUP,
            inbox_topic_id=50,
        )
        self.assertEqual(view["bot_statuses"]["Codex"], "unknown")
        self.assertEqual(view["bot_statuses"]["Antigravity"], 1)
        self.assertEqual(view["cards"][0]["bot"], "Antigravity")
        self.assertEqual(
            view["cards"][0]["link"],
            f"https://t.me/c/{str(GROUP)[4:]}/50/77",
        )

    def test_channel_pending_summary_quarantine_fold_web_state_and_pulse_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            ch = self._channel(tmp=tmp, limits={"admin_inbox_topic_id": 50})
            req = ac.Request(
                repo="eeftychiou/swarmly", head="a" * 40, branch="b",
                subject="Secret Subject", number=951, title="Secret Title",
                files=("swarmly/telegram/channel.py",), asked_by="Antigravity",
            )
            ch._approval_cards[req.key] = ac.Card(
                request=req, chat_id=GROUP, thread_id=50, message_id=88, posted_at=100.0)
            ch._topic_cards["c1"] = tc.Card(
                id="c1", kind=tc.CHOICE, chat_id=GROUP, thread_id=50, message_id=89,
                title="Choice Secret Title", project="swarmly", created_at=101.0)
            ch._local_quarantine["codex"] = {
                "event": "-1001234567890:42", "since": 90.0, "reason": "honeytoken"}
            ch.owed_store().save_all([
                Row(kind="admin", item="#946", debtor="admin",
                    owes="sign-off", topic="tg-307"),
            ])

            summary = ch.pending_approvals_summary()
            self.assertEqual(len(summary), 2)
            for item in summary:
                self.assertNotIn("card_url", item)
                self.assertNotIn("chat_id", item)
                self.assertNotIn("event", item)

            ws = ch.web_state(now=200.0)
            inbox = ws["inbox"]
            self.assertIsNotNone(inbox)
            self.assertEqual(len(inbox["cards"]), 2)
            self.assertEqual(len(inbox["quarantined"]), 1)
            q_row = inbox["quarantined"][0]
            self.assertEqual(set(q_row.keys()),
                         {"aliases", "since", "event_token", "reason", "reporters"})
            self.assertNotIn("-1001234567890:42", json.dumps(q_row))
            self.assertEqual(len(inbox["admin_owed"]), 1)

            pulse = ch.control_text(now=200.0)
            self.assertIn("Inbox: 2 pending, 1 quarantined, 1 admin owed", pulse)
            self.assertNotIn("Secret Subject", pulse)
            self.assertNotIn("Choice Secret Title", pulse)
            self.assertNotIn("-1001234567890:42", pulse)

    def test_desk_state_and_desk_app_produce_inbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = DeskConfig(
                bot_token="123456:TEST",
                name="DeskBot",
                home_channel_id=GROUP,
                admin_user_id=ADMIN_ID,
                state_dir=Path(tmp),
            )
            app = DeskApp(cfg)
            snap = Snapshot(
                alias="Hermes", state="idle", at=time.time(),
                pending_approvals=[{
                    "card_token": "abc", "kind": "move", "binding": "swarmly",
                    "short_head": "", "status": "confirm", "posted_at": 50.0,
                    "message_id": 123, "summary": "Move #946",
                }],
            )
            fake_store = types.SimpleNamespace(
                ready=True,
                read=lambda k: {"thread_id": 50} if k == "admin_inbox" else None,
            )
            fake_link = types.SimpleNamespace(
                backend="telegram", mode="store", store=fake_store,
                quarantine={"codex": {"event": "g:99", "since": 10.0, "reason": "honeytoken"}},
                quarantine_releases={},
                owed_from_store=lambda: [],
            )
            fake_state = types.SimpleNamespace(
                link=fake_link,
                channel=types.SimpleNamespace(config=types.SimpleNamespace(limits=None)),
                store_ready=lambda: True,
                snapshots=lambda now: [snap],
                usage=lambda: {},
                roles=lambda: {"Hermes": "coordinator"},
                lease=lambda: None,
                owed=lambda: [],
                projects=lambda: [],
                registry=lambda now, projects=None: {"ready": True, "topics": []},
                quarantine_view=lambda: webui.fold_quarantine_view(
                    fake_link.quarantine, verify_fn=lambda a, r: True),
                admin_inbox_topic_id=lambda: 50,
            )
            app.state = fake_state
            ws = app.web_state()
            self.assertIn("inbox", ws)
            self.assertEqual(len(ws["inbox"]["cards"]), 1)
            self.assertEqual(
                ws["inbox"]["cards"][0]["link"],
                f"https://t.me/c/{str(GROUP)[4:]}/50/123",
            )
            self.assertEqual(len(ws["inbox"]["quarantined"]), 1)

    def test_loopback_without_authorize_omits_inbox_while_admin_read_keeps_it(self):
        state_payload = webui.watch_state(
            now=100.0,
            inbox={"cards": [{"summary": "secret"}], "bot_statuses": {},
                   "quarantined": [], "admin_owed": []},
        )
        # 1. Plain loopback (authorize=None) omits inbox
        srv_plain = webui.DashboardServer(
            lambda filters=None: state_payload,
            host="127.0.0.1", port=0, authorize=None,
        )
        srv_plain.start()
        try:
            with urlopen(f"http://127.0.0.1:{srv_plain.port}/state.json") as resp:
                got = json.loads(resp.read().decode("utf-8"))
            self.assertFalse(got["admin"])
            self.assertNotIn("inbox", got)
        finally:
            srv_plain.stop()

        # 2. Admin-authorized loopback (authorize returns Principal) keeps inbox
        srv_auth = webui.DashboardServer(
            lambda filters=None: state_payload,
            host="127.0.0.1", port=0,
            authorize=lambda **kw: (types.SimpleNamespace(kind="admin"), "ok"),
        )
        srv_auth.start()
        try:
            req = Request(f"http://127.0.0.1:{srv_auth.port}/state.json")
            with urlopen(req) as resp:
                got_auth = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(got_auth["admin"])
            self.assertIn("inbox", got_auth)
            self.assertEqual(got_auth["inbox"]["cards"][0]["summary"], "secret")
        finally:
            srv_auth.stop()

    def test_desk_quarantine_view_rejects_unverified_and_unsigned_and_never_raises(self):
        from swarmly.telegram import admin_release
        from swarmly.telegram.desk.state import DeskState
        private, public = admin_release.generate_keypair()
        with tempfile.TemporaryDirectory() as tmp:
            # Real DeskState(DeskConfig(..., admin_public_key=public)) — no stubs
            dcfg = DeskConfig(
                bot_token="123456:TEST",
                name="DeskBot",
                home_channel_id=GROUP,
                admin_user_id=ADMIN_ID,
                state_dir=Path(tmp),
                admin_public_key=public,
            )
            ds = DeskState(dcfg)
            ds.link.quarantine = {
                "codex": {
                    "event": "g:99", "since": 10.0, "reason": "honeytoken",
                    "self": True, "_writer": "codex",
                },
                "forged": {
                    "event": "g:100", "since": 10.0, "reason": "honeytoken",
                    "self": True, "_writer": "evil",
                },
                "forged_inbound": {
                    "event": "g:101", "since": 11.0, "reason": "honeytoken",
                    "seen_by": "antigravity", "_writer": "antigravity",
                    "chat_id": GROUP, "message_id": 55, "sender_id": 777,
                    "evidence": ["ht-1"],
                },
            }
            ds.link.quarantine_releases = {
                "g:99": {"event": "g:99", "aliases": ["codex"], "signature": "forged"},
            }

            # 1. Forged self & peer-written inbound quarantines rejected on desk; genuine self kept
            q_view = ds.quarantine_view()
            self.assertIn("codex", q_view)
            self.assertNotIn("forged_inbound", q_view)
            self.assertNotIn("forged", q_view)

            # 2. Signed release covers codex -> released
            signed = admin_release.sign_release("g:99", ["codex"], private, at=20.0)
            ds.link.quarantine_releases["g:99"] = signed
            q_view2 = ds.quarantine_view()
            self.assertNotIn("codex", q_view2)

            # 2b. Numeric-string ids are accepted by verify_quarantine_record (no regression)
            self.assertTrue(webui.verify_quarantine_record(
                "codex",
                {
                    "chat_id": str(GROUP), "message_id": "55",
                    "sender_id": "777", "target_id": "777",
                    "evidence": ["ht-1"],
                },
                inbound_evidence={(str(GROUP), "55"): {
                    "sender_id": "777", "sender": "codex", "evidence": ["ht-1"],
                }},
            ))

            # 3. Malformed record / raising released_fn in fold_quarantine_view never raises
            def _boom(rec, alias):
                raise ValueError("malformed")

            folded = webui.fold_quarantine_view(
                {"bad": {"event": "x"}}, released_fn=_boom, verify_fn=lambda a, r: True)
            self.assertEqual(folded, {})

            # 4. Channel._quarantine_view outer fallback preserves sticky/local records
            ch = self._channel(tmp=tmp)
            ch._sticky_quarantine["codex"] = {"event": "g:1", "since": 5.0}
            with unittest.mock.patch.object(
                    webui, "fold_quarantine_view", side_effect=RuntimeError("boom")):
                fallback = ch._quarantine_view()
            self.assertIn("codex", fallback)

    def test_release_card_summary_hides_event_and_mismatched_alias_and_stale_poster_status(self):
        from swarmly.telegram.desk.state import DeskState
        from swarmly.telegram.presence import Peer
        with tempfile.TemporaryDirectory() as tmp:
            ch = self._channel(tmp=tmp, limits={"admin_inbox_topic_id": 50})
            rel_req = ac.release_request("-1001234567890:42", ["codex"], asked_by="hermes", at=10.0)
            ch._approval_cards[rel_req.key] = ac.Card(
                request=rel_req, chat_id=GROUP, thread_id=50, message_id=91, posted_at=10.0)
            summary = ch.pending_approvals_summary()
            self.assertEqual(len(summary), 1)
            self.assertEqual(summary[0]["kind"], ac.RELEASE_KIND)
            self.assertEqual(summary[0]["short_head"], "")
            self.assertEqual(summary[0]["binding"], "")
            self.assertNotIn("-100123", json.dumps(summary[0]))
            self.assertIn("codex", summary[0]["summary"])

            # I5: spoofed snapshot["alias"] = "Antigravity" under peer "Codex" is attributed to Codex
            spoofed = {
                "alias": "Antigravity", "state": "idle", "at": 1000.0, "every": 60.0,
                "pending_approvals": [{"card_token": "x", "kind": "approval", "summary": "For Antigravity"}],
            }
            ch.presence().peers["Codex"] = Peer(alias="Codex", snapshot=spoofed, last_seen=1000.0)
            ch.config.peers["Codex"] = "CodexBot"
            snaps = ch.control_snapshots(now=1000.0)
            codex_snap = next(s for s in snaps if s.alias == "Codex")
            self.assertEqual(len(codex_snap.pending_approvals), 1)
            self.assertFalse(any(
                s.alias == "Antigravity" and s.pending_approvals for s in snaps))

            ds = DeskState.__new__(DeskState)
            ds.clock = lambda: 1000.0
            ds.presence = types.SimpleNamespace(
                peers={"Codex": Peer(alias="Codex", snapshot=spoofed, last_seen=1000.0)})
            ds_snaps = ds.snapshots(now=1000.0)
            self.assertEqual(ds_snaps[0].alias, "Codex")

            # DeskState.on_pulse also forces sender alias from event (not Pulse body alias)
            from swarmly.telegram.presence import Pulse
            from tests.test_telegram_channel import event as tg_event
            ds_real = DeskState(DeskConfig(
                bot_token="123456:TEST", name="DeskBot",
                home_channel_id=GROUP, admin_user_id=ADMIN_ID,
                state_dir=Path(tmp),
            ))
            ds_real.clock = lambda: 1000.0
            spoof_pulse = Pulse(alias="Antigravity", at=1000.0, status=spoofed)
            ev_codex = tg_event(
                "STATUS", author_id=777, username="CodexBot", is_bot=True)
            ds_real.on_pulse(ev_codex, json.dumps(spoof_pulse.to_dict()))
            real_snaps = ds_real.snapshots(now=1000.0)
            self.assertEqual(len(real_snaps), 1)
            self.assertEqual(real_snaps[0].alias, "codexbot")
            self.assertEqual(len(real_snaps[0].pending_approvals), 1)

            # pulsebus.notes_from also forces alias from pulse key (I5)
            from swarmly.telegram.presence import Presence
            from swarmly.telegram.pulsebus import notes_from
            tbl = Presence(1000.0, down_after=180.0)
            notes_from({"Codex": spoof_pulse.to_dict()}, tbl, now=1000.0)
            self.assertIn("Codex", tbl.peers)
            self.assertNotIn("Antigravity", tbl.peers)

            # Stale snapshot -> unknown; non-stale frozen/down -> poster_status marked
            stale_snap = Snapshot(
                alias="Codex", state="idle", at=1.0, every=60.0,
                pending_approvals=[{"card_token": "s", "kind": "approval", "summary": "Old"}])
            frozen_snap = Snapshot(
                alias="Reasonix", state="frozen", at=10000.0, every=60.0,
                pending_approvals=[{"card_token": "f", "kind": "approval", "summary": "FrozenCard"}])
            down_snap = Snapshot(
                alias="Hermes", state="down", at=10000.0, every=60.0,
                pending_approvals=[{"card_token": "d", "kind": "approval", "summary": "DownCard"}])
            view = webui.inbox_view(
                now=10000.0,
                snapshots=[stale_snap, frozen_snap, down_snap],
                home_chat_id=GROUP, inbox_topic_id=50,
            )
            self.assertEqual(view["bot_statuses"]["Codex"], "unknown")
            self.assertFalse(any(c["bot"] == "Codex" for c in view["cards"]))
            by_bot = {c["bot"]: c for c in view["cards"]}
            self.assertEqual(by_bot["Reasonix"]["poster_status"], "poster frozen")
            self.assertEqual(by_bot["Hermes"]["poster_status"], "poster offline")

    def test_web_assets_render_inbox_readonly_with_textcontent(self):
        self.assertIn('id="inbox"', webui._PAGE)
        self.assertIn('id="inbox-rows"', webui._PAGE)
        self.assertIn("function inboxBoard(inbox)", webui.APP_JS)
        self.assertNotIn("innerHTML", webui.APP_JS)

    def test_desk_peer_quarantine_vouches_and_security_invariants(self):
        import asyncio
        import tempfile
        from types import SimpleNamespace
        from swarmly.state.store import MemoryLog, MemoryStore
        from swarmly.telegram import admin_release, webui
        from swarmly.telegram.desk.config import DeskConfig
        from swarmly.telegram.desk.state import DeskState
        from swarmly.telegram.presence import Pulse
        from swarmly.telegram.snapshot import Snapshot
        from swarmly.telegram.wire import Envelope, MessageType, format_message
        from tests.test_quarantine import _bot

        clock = [1000.0]
        shared_log = MemoryLog(clock=lambda: clock[0])
        private, public = admin_release.generate_keypair()

        def _make_desk(tmp_dir: str, with_key: bool = False):
            dcfg = DeskConfig(
                bot_token="123456:TEST",
                name="DeskBot",
                home_channel_id=-1001234567890,
                admin_user_id=ADMIN_ID,
                state_dir=Path(tmp_dir),
                admin_public_key=(public if with_key else ""),
                source_path=Path(tmp_dir) / "desk.yaml",
            )
            store = MemoryStore("desk", shared_log, clock=lambda: clock[0])
            asyncio.run(store.start())
            ds = DeskState(dcfg, clock=lambda: clock[0], store=store)
            ds.link.agent_for_handle = lambda h: {
                "claudebot": "claudebot",
                "deepseekbot": "deepseek",
                "codexbot": "codex",
                "antigravitybot": "antigravity",
            }.get(str(h or "").strip().lstrip("@").lower(), "")
            return ds

        def _pulse_event(handle: str, snap: Snapshot, *, body_alias: str = ""):
            p = Pulse(
                alias=(body_alias or snap.alias),
                at=snap.at,
                role="developer",
                status=snap.to_dict(),
            )
            text = format_message(
                Envelope(type=MessageType.STATUS, to="*", intent="PULSE"),
                json.dumps(p.to_dict()),
            )
            return SimpleNamespace(
                chat_id=-1001234567890, thread_id=50,
                author_is_bot=True, author_username=handle, author_id=100,
                text=text,
            )

        with tempfile.TemporaryDirectory() as tmp:
            # Transport peer C (deepseek) sees target (codex) trip a honeytoken in group
            peer_c = _bot("DeepSeek", "DeepSeekBot",
                          {"Claudebot": "Claudebot", "Codex": "CodexBot", "Antigravity": "AntigravityBot"})
            peer_c._inbound_evidence[(-1001234567890, 900)] = {
                "sender_id": 222, "sender": "codex", "evidence": ["tok-1"], "at": clock[0],
            }
            # Peer D (antigravity) has NO inbound evidence (must not transitively vouch)
            peer_d = _bot("Antigravity", "AntigravityBot",
                          {"Claudebot": "Claudebot", "Codex": "CodexBot", "DeepSeek": "DeepSeekBot"})

            # Reporter A (claudebot) writes quarantine/codex to the store
            store_a = MemoryStore("claudebot", shared_log, clock=lambda: clock[0])
            asyncio.run(store_a.start())
            genuine_rec = {
                "since": clock[0], "reason": "honeytoken", "seen_by": "claudebot",
                "evidence": ["tok-1"], "message_id": 900, "chat_id": -1001234567890,
                "thread_id": 10, "sender_id": 222, "target_id": 222,
                "event": "-1001234567890:900",
            }
            asyncio.run(store_a.write("quarantine/codex", genuine_rec))

            # Peer D's folded view might even have A's record, but D must NOT vouch without own evidence
            peer_d.state_link = SimpleNamespace(
                quarantine={"codex": {**genuine_rec, "_writer": "claudebot"}},
                quarantine_releases={},
            )
            snap_d = peer_d.status_snapshot(now=clock[0])
            self.assertEqual(snap_d.quarantined, ())

            ds = _make_desk(tmp, with_key=False)
            ds.link.refresh_quarantine()

            # 1. Forged/unvouched A record with no vouch stays hidden
            self.assertNotIn("codex", ds.quarantine_view())

            # 2. Vouch only from A (reporter) or only from target (codex) stays hidden
            snap_c = peer_c.status_snapshot(now=clock[0])
            self.assertEqual(len(snap_c.quarantined), 1)
            snap_a = Snapshot(alias="claudebot", state="idle", at=clock[0], every=60.0,
                              quarantined=snap_c.quarantined)
            snap_target = Snapshot(alias="codex", state="idle", at=clock[0], every=60.0,
                                   quarantined=snap_c.quarantined)
            ds.on_pulse(_pulse_event("Claudebot", snap_a))
            ds.on_pulse(_pulse_event("CodexBot", snap_target))
            self.assertNotIn("codex", ds.quarantine_view())

            # 3. Bus pulse ref cannot vouch
            ds.note_pulses({"deepseek": Pulse(
                alias="deepseek", at=clock[0], role="developer", status=snap_c.to_dict())})
            self.assertNotIn("codex", ds.quarantine_view())

            # 4. Unmapped handle cannot vouch even if Pulse.alias claims deepseek
            ds.on_pulse(_pulse_event("UnknownBot", snap_c, body_alias="deepseek"))
            self.assertNotIn("codex", ds.quarantine_view())

            # 5. Future-dated snapshot cannot vouch
            future_snap = Snapshot(alias="deepseek", state="idle", at=clock[0] + 600.0,
                                   every=60.0, quarantined=snap_c.quarantined)
            ds.on_pulse(_pulse_event("DeepSeekBot", future_snap))
            self.assertNotIn("codex", ds.quarantine_view())

            # 6. Genuine independent peer C pulse verifies and attributes reporter + voucher
            ds.on_pulse(_pulse_event("DeepSeekBot", snap_c))
            q_view = ds.quarantine_view()
            self.assertIn("codex", q_view)
            view = webui.inbox_view(now=clock[0], snapshots=[], quarantine=q_view,
                                    home_chat_id=-1001234567890, inbox_topic_id=50)
            self.assertEqual(len(view["quarantined"]), 1)
            self.assertEqual(view["quarantined"][0]["reporters"], ["claudebot", "deepseek"])

            # 7. Digest mismatch (tampered reason/evidence/event) stays hidden
            asyncio.run(store_a.write("quarantine/codex", {**genuine_rec, "reason": "tampered"}))
            asyncio.run(ds.link.store.refresh())
            ds.link.refresh_quarantine()
            self.assertNotIn("codex", ds.quarantine_view())
            asyncio.run(store_a.write("quarantine/codex", genuine_rec))
            asyncio.run(ds.link.store.refresh())
            ds.link.refresh_quarantine()
            self.assertIn("codex", ds.quarantine_view())

            # 8. Host-group sibling not independently verified cannot vouch
            peer_c.config.security.quarantine_host = True
            peer_c._quarantine_host_peers = lambda: {"codex", "antigravity"}
            snap_c2 = peer_c.status_snapshot(now=clock[0])
            self.assertEqual(snap_c2.quarantined, snap_c.quarantined)

            # 9. Newer snapshot without the digest retracts (unsigned-swarm release)
            snap_c_empty = Snapshot(alias="deepseek", state="idle", at=clock[0] + 5.0,
                                    every=60.0, quarantined=())
            ds.on_pulse(_pulse_event("DeepSeekBot", snap_c_empty))
            self.assertNotIn("codex", ds.quarantine_view())

            # 10. Vouch past TTL (measured from desk receipt time) counts for nothing
            ds.on_pulse(_pulse_event("DeepSeekBot", snap_c))
            self.assertIn("codex", ds.quarantine_view())
            clock[0] += max(180.0, float(snap_c.every or 0.0) * 3.0) + 1.0
            self.assertNotIn("codex", ds.quarantine_view())

            # 11. Signed release always wins over a fresh vouch
            ds_signed = _make_desk(tmp, with_key=True)
            ds_signed.link.refresh_quarantine()
            snap_c_fresh = Snapshot(alias="deepseek", state="idle", at=clock[0],
                                    every=60.0, quarantined=snap_c.quarantined)
            ds_signed.on_pulse(_pulse_event("DeepSeekBot", snap_c_fresh))
            self.assertIn("codex", ds_signed.quarantine_view())
            rel = admin_release.sign_release("-1001234567890:900", ["codex"], private)
            ds_signed.link.quarantine_releases["-1001234567890:900"] = rel
            self.assertNotIn("codex", ds_signed.quarantine_view())

            # 12. Snapshot.from_dict drops malformed and caps oversized quarantined entries
            bad_snap = Snapshot.from_dict({
                "alias": "DeepSeek", "state": "idle", "at": clock[0],
                "quarantined": ["not-hex", "ABCDEF" * 10, 123] + [f"{i:064x}" for i in range(80)],
            })
            self.assertEqual(len(bad_snap.quarantined), 64)
            self.assertTrue(all(len(x) == 64 for x in bad_snap.quarantined))

            # 13. Stored record carrying forged _vouchers / _writer is stripped by refresh_quarantine
            asyncio.run(store_a.write("quarantine/claudebot", {
                "since": clock[0], "reason": "honeytoken", "self": True,
                "event": "self:1", "_vouchers": ["fake"], "_writer": "fake",
            }))
            asyncio.run(ds.link.store.refresh())
            ds.link.refresh_quarantine()
            ds.on_pulse(_pulse_event("DeepSeekBot", Snapshot(
                alias="deepseek", state="idle", at=clock[0], every=60.0,
                quarantined=snap_c.quarantined)))
            q_view_stripped = ds.quarantine_view()
            self.assertIn("claudebot", q_view_stripped)
            self.assertNotIn("_vouchers", q_view_stripped["claudebot"])
            self.assertEqual(q_view_stripped["claudebot"]["_writer"], "claudebot")
            view_stripped = webui.inbox_view(
                now=clock[0], snapshots=[], quarantine=q_view_stripped,
                home_chat_id=-1001234567890, inbox_topic_id=50)
            by_ev = {r["aliases"][0]: r["reporters"] for r in view_stripped["quarantined"]}
            self.assertEqual(by_ev["claudebot"], ["claudebot"])
            self.assertEqual(by_ev["codex"], ["claudebot", "deepseek"])

            # 14. Later invalid or future-dated pulse clears earlier vouch; huge every is capped
            huge_snap = Snapshot(alias="deepseek", state="idle", at=clock[0], every=1e9,
                                 quarantined=snap_c.quarantined)
            ds.on_pulse(_pulse_event("DeepSeekBot", huge_snap))
            self.assertIn("codex", ds.quarantine_view())
            clock[0] += 541.0
            self.assertNotIn("codex", ds.quarantine_view())
            ds.on_pulse(_pulse_event("DeepSeekBot", Snapshot(
                alias="deepseek", state="idle", at=clock[0], every=60.0,
                quarantined=snap_c.quarantined)))
            self.assertIn("codex", ds.quarantine_view())
            ds.on_pulse(_pulse_event("DeepSeekBot", Snapshot(
                alias="deepseek", state="idle", at=clock[0] + 600.0, every=60.0,
                quarantined=snap_c.quarantined)))
            self.assertNotIn("codex", ds.quarantine_view())

            # 15. Transport _remember_quarantine_history strips _-keys so web_state/inbox_view
            # show only the real reporter (never a forged _vouchers / _writer from sticky)
            peer_d._remember_quarantine_history([(
                "claudebot",
                {"since": clock[0], "reason": "honeytoken", "self": True,
                 "event": "self:1", "_vouchers": ["fake"], "_writer": "fake"},
                "claudebot",
            )])
            self.assertNotIn("_vouchers", peer_d._sticky_quarantine["claudebot"])
            self.assertEqual(peer_d._sticky_quarantine["claudebot"]["_writer"], "claudebot")
            peer_d.state_link = None
            t_inbox = peer_d.web_state(now=clock[0])["inbox"]
            self.assertEqual(len(t_inbox["quarantined"]), 1)
            self.assertEqual(t_inbox["quarantined"][0]["reporters"], ["claudebot"])


if __name__ == "__main__":
    unittest.main()
