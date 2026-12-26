"""Admin ``/approve`` starts the coordinator's merge turn (#691).

Observed on #690: ``/approve`` was recorded and answered by the transport, and the handler
returned before routing, so no coordinator turn ran and the already-approved PR waited until
the admin asked why. Now the recorded approval starts a coordinator turn in the same topic
through the normal turn path (``run_transport_turn``); the coordinator still runs the merge
gate itself, so a missing verdict or red CI fails the merge cleanly.

The wake goes to the topic's coordinator -- the topic roster's coordinator for a project's
topic (#981), else the swarm lease holder, else the coordinator the admin named -- never to
every bot that records the approval, and never into a project topic from a bot that cannot
merge there.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path

from swarmly.state import keys as K
from swarmly.state.telegram_store import TelegramStore
from swarmly.telegram import approval_card as ac
from swarmly.telegram import control_press as cp
from swarmly.telegram.channel import PULSE_TOPIC_NAME
from swarmly.telegram.presence import Presence, Pulse
from tests.test_state_store import Clock, FakeGroup, FakeIO
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config
from tests.test_transport_enforcement import Recording

TOPIC = 9411
APP_KEY = "app"
APPROVE = f"/approve eeftychiou/swarmly#547 "
CARD_PR = 547
CARD_REPO = "eeftychiou/swarmly"
INBOX = 999
HEAD = "a85b87d11223344556677889900aabbccddeeff0"


class WakeCase(unittest.TestCase):
    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)
        self.server = Clock()
        self.group = FakeGroup(self.server)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self._workspace.cleanup)

    def channel(self, alias="Reasonix", role="coordinator", *, peers=None, projects=None,
                up=(), adapter=None):
        overrides = {
            "agent": {"alias": alias, "name": f"{alias}Bot", "role": role},
            "state": {"backend": "telegram"},
            "peers": peers if peers is not None else {},
        }
        if projects is not None:
            overrides["projects"] = projects
        config = make_config(**overrides)
        if not peers:
            config.peers, config.peer_roles = {}, {}
        adapter = adapter or Recording("on it")
        channel = make_channel(config, adapter=adapter)
        store = TelegramStore(alias, FakeIO(self.group, alias), clock=self.server)
        store.CONFIRM_SECONDS = 0.0
        self.group.stores[alias] = store
        channel.state_link.store = store
        channel._lease_clock = self.server
        channel.presence_clock = self.server
        channel.__dict__["_loop"] = self.loop
        table = Presence(self.server(), down_after=600.0, grace=0.0)
        channel._presence = table
        for who in up:
            table.note(Pulse(alias=who, at=self.server()))
        channel._adapter_for = lambda chat_id, thread_id: adapter
        channel._wakes = []
        original = channel._wake_for_approval

        def spy(channel_event, repo, number, sha):
            channel._wakes.append((repo, number, sha))
            return original(channel_event, repo, number, sha)
        channel._wake_for_approval = spy
        return channel

    def project(self, members):
        return {APP_KEY: {"repo": "org/app", "topics": [TOPIC],
                          "cwd": self._workspace.name, "members": dict(members)}}

    def start(self, *channels):
        async def go():
            for channel in channels:
                await channel.state_link.store.start()
        self.loop.run_until_complete(go())

    def approve(self, channel, *, chat_id=GROUP, thread=TOPIC, message_id=21,
                sha=HEAD):
        payload = event(f"{APPROVE}{sha}", author_id=ADMIN_ID, username="admin",
                        is_bot=False, thread_id=thread, chat_id=chat_id,
                        message_id=message_id)

        async def go():
            await channel.handle_event(payload)
            pending = [t for t in channel._self_tasks if not t.done()]
            if pending:
                await asyncio.gather(*pending)

        self.loop.run_until_complete(go())

    def sent(self, channel):
        return [entry["text"] for entry in channel._test_sender.sent]



class CoordinatorWakeTests(WakeCase):
    def test_an_admin_approval_wakes_the_coordinator_turn(self):
        channel = self.channel()
        self.start(channel)
        self.loop.run_until_complete(channel.state_link.store.claim_lease(600))

        self.approve(channel)

        self.assertEqual(len(channel._wakes), 1)
        self.assertEqual(channel._wakes[0], ("eeftychiou/swarmly", 547, HEAD))
        prompts = channel.adapter.prompts
        self.assertEqual(len(prompts), 1, prompts)
        self.assertIn("Admin approval recorded", prompts[0])
        self.assertIn("eeftychiou/swarmly#547", prompts[0])
        self.assertIn(HEAD, prompts[0])             # the full head the admin approved
        self.assertIn("merge gate", prompts[0])     # the gate stays the coordinator's job
        self.assertTrue(any("Approved eeftychiou/swarmly#547" in said
                            for said in self.sent(channel)), self.sent(channel))

    def test_a_non_coordinator_that_speaks_wakes_nothing(self):
        """A bot that answers the command but is not the coordinator wakes nobody."""
        adapter = Recording("on it")
        reasonix = self.channel(alias="Reasonix", peers={"Codex": "CodexBot"})
        # No peers configured: Codex answers a bare /approve as a single-bot transport would,
        # so `speaks` is true for it -- and it still must not wake itself.
        codex = self.channel(alias="Codex", role="developer", peers={}, adapter=adapter)
        self.start(reasonix, codex)
        self.loop.run_until_complete(reasonix.state_link.store.claim_lease(600))

        self.approve(codex)

        # The positive control: Codex did answer the command, so `speaks` was true.
        self.assertTrue(any("Approved eeftychiou/swarmly#547" in said
                            for said in self.sent(codex)), self.sent(codex))
        self.assertEqual(codex._wakes, [])          # ... and still scheduled no wake
        self.assertEqual(adapter.prompts, [])
        self.assertEqual([t for t in codex._self_tasks if not t.done()], [])

    def test_with_no_mapping_only_the_bot_that_answered_wakes(self):
        """No lease and no named coordinator: the bot the admin addressed (the speaker) wakes."""
        channel = self.channel(alias="Codex", role="developer", peers={})
        self.start(channel)

        self.approve(channel)

        self.assertEqual(len(channel._wakes), 1)
        self.assertEqual(len(channel.adapter.prompts), 1, channel.adapter.prompts)
        self.assertIn(HEAD, channel.adapter.prompts[0])

    def test_a_named_coordinator_holds_the_wake_even_when_a_peer_speaks(self):
        """No lease, but a coordinator is named: the speaker does not wake itself."""
        channel = self.channel(alias="Codex", role="developer", peers={})
        channel.config.peer_roles = {"Reasonix": "coordinator"}
        self.start(channel)

        self.approve(channel)

        # Positive control: Codex answered the command (single-bot speaker), so `speaks` held.
        self.assertTrue(any("Approved eeftychiou/swarmly#547" in said
                            for said in self.sent(channel)), self.sent(channel))
        self.assertEqual(channel._wakes, [])        # the named coordinator is the target
        self.assertEqual(channel.adapter.prompts, [])

    def test_a_short_approval_asks_the_coordinator_to_resolve_the_full_head(self):
        channel = self.channel()
        self.start(channel)
        self.loop.run_until_complete(channel.state_link.store.claim_lease(600))

        self.approve(channel, sha=HEAD[:7])

        self.assertEqual(len(channel._wakes), 1)
        prompt = channel.adapter.prompts[0]
        self.assertIn(HEAD[:7], prompt)
        self.assertIn("gh pr view", prompt)     # a 7-char head is resolved before the gate

    def test_a_private_chat_approval_wakes_nothing(self):
        """A DM has no topic for a merge turn; the approval is recorded and answered."""
        channel = self.channel(alias="Reasonix")
        self.start(channel)
        self.loop.run_until_complete(channel.state_link.store.claim_lease(600))

        self.approve(channel, chat_id=ADMIN_ID, thread=None)

        self.assertEqual(channel._wakes, [])
        self.assertTrue(any("Approved eeftychiou/swarmly#547" in said
                            for said in self.sent(channel)), self.sent(channel))
        self.assertEqual(channel.adapter.prompts, [])

    def test_a_store_conflict_schedules_no_wake(self):
        channel = self.channel()
        self.start(channel)
        self.loop.run_until_complete(channel.state_link.store.claim_lease(600))

        async def conflict(_mutator):
            return None
        channel._write_approval_change = conflict

        self.approve(channel)

        self.assertEqual(channel._wakes, [])
        self.assertTrue(any("try again" in said for said in self.sent(channel)),
                        self.sent(channel))
        self.assertEqual(channel.adapter.prompts, [])


class ProjectTopicWakeTests(WakeCase):
    MEMBERS = {"Reasonix": {"roles": ["coordinator"]},
               "Codex": {"roles": ["reviewer"]}}

    def pair(self, *, project, up=("Reasonix", "Codex")):
        reasonix = self.channel(alias="Reasonix", peers={"Codex": "CodexBot"},
                                projects=project, up=up)
        codex = self.channel(alias="Codex", role="reviewer",
                             peers={"Reasonix": "ReasonixBot"}, projects=project, up=up)
        self.start(reasonix, codex)
        self.loop.run_until_complete(reasonix.state_link.store.claim_lease(600))
        return reasonix, codex

    def test_the_topic_coordinator_wakes_not_the_project_lease_holder(self):
        reasonix, codex = self.pair(project=self.project(self.MEMBERS))
        codex.project_lease(APP_KEY).claim("Codex", now=self.server())

        # #981: routing follows the topic's roster coordinator (Reasonix), not the holder of
        # the project's lease (Codex). The admin's command reaches both transports; only
        # Reasonix takes the merge turn and runs the gate.
        self.approve(reasonix)
        self.approve(codex, message_id=22)

        self.assertTrue(any("Approved eeftychiou/swarmly#547" in said
                            for said in self.sent(reasonix)), self.sent(reasonix))
        self.assertEqual(len(reasonix._wakes), 1)
        self.assertEqual(len(reasonix.adapter.prompts), 1, reasonix.adapter.prompts)
        self.assertIn("eeftychiou/swarmly#547", reasonix.adapter.prompts[0])
        self.assertIn(HEAD, reasonix.adapter.prompts[0])
        self.assertEqual(codex._wakes, [])
        self.assertEqual(codex.adapter.prompts, [])

    def test_in_a_project_topic_the_project_coordinator_member_wakes_not_the_holder(self):
        """No live project lease: the project's own coordinator member takes the wake."""
        members = {"Codex": {"roles": ["coordinator"]},
                   "Hermes": {"roles": ["developer"]}}
        project = self.project(members)
        reasonix = self.channel(alias="Reasonix", peers={"Codex": "CodexBot"},
                                projects=project, up=("Reasonix",))
        codex = self.channel(alias="Codex", peers={"Hermes": "HermesBot", "Reasonix": "ReasonixBot"},
                             projects=project, up=("Codex", "Hermes"))
        self.start(reasonix, codex)
        self.loop.run_until_complete(reasonix.state_link.store.claim_lease(600))

        # Reasonix holds the swarm lease but is not a member of project app: no wake.
        self.approve(reasonix)
        self.assertEqual(reasonix._wakes, [])
        # Codex is the project's coordinator member: it wakes, and its turn runs.
        self.approve(codex, message_id=22)
        self.assertEqual(len(codex._wakes), 1)
        self.assertEqual(len(codex.adapter.prompts), 1, codex.adapter.prompts)
        self.assertIn(HEAD, codex.adapter.prompts[0])
        self.assertFalse(any("not assigned to project" in said
                             for said in self.sent(codex)), self.sent(codex))

    def test_a_project_topic_with_no_coordinator_member_wakes_nobody(self):
        """No live lease and no member holding `coordinator`: no bot wakes itself."""
        members = {"Codex": {"roles": ["reviewer"]},
                   "Hermes": {"roles": ["developer"]}}
        project = self.project(members)
        codex = self.channel(alias="Codex", role="reviewer", peers={}, projects=project,
                             up=("Codex", "Hermes"))
        self.start(codex)

        self.approve(codex)

        self.assertEqual(codex._wakes, [])
        self.assertEqual(codex.adapter.prompts, [])
        replied = [said for said in self.sent(codex) if "Approved" in said]
        self.assertTrue(replied, self.sent(codex))       # the admin still gets an answer
        self.assertIn("Nobody coordinates project app", replied[-1])

    def test_an_auto_paused_project_does_not_run_the_approval_turn(self):
        members = {"Codex": {"roles": ["coordinator"]},
                   "Hermes": {"roles": ["developer"]}}
        project = self.project(members)
        codex = self.channel(alias="Codex",
                             peers={"Hermes": "HermesBot", "Reasonix": "ReasonixBot"},
                             projects=project, up=("Codex",))     # Hermes is down: paused
        self.start(codex)

        self.approve(codex)

        self.assertEqual(len(codex._wakes), 1)      # the coordinator member was chosen
        self.assertEqual(codex.adapter.prompts, [])  # but the paused project runs no turn
        self.assertTrue(any("auto-paused" in said for said in self.sent(codex)),
                        self.sent(codex))


class CardApprovalWakeTests(WakeCase):
    """#1003: approving a protected-path card wakes the coordinator exactly once."""

    MEMBERS = {"Reasonix": {"roles": ["coordinator"]},
               "Codex": {"roles": ["developer"]}}

    def project(self, members):
        return {APP_KEY: {"repo": CARD_REPO, "topics": [TOPIC],
                          "cwd": self._workspace.name,
                          "members": dict(members)}}

    def request(self, **kw):
        data = dict(repo=CARD_REPO, head=HEAD, branch="deepseek/547-gate",
                    subject="547: protected path change", number=CARD_PR,
                    title="547: protected path change", author="DeepSeek",
                    files=("swarmly/telegram/roles/qa-tester.md",),
                    asked_by="DeepSeek")
        data.update(kw)
        return ac.Request(**data)

    def post_card(self, channel, req, place=(GROUP, TOPIC)):
        return self.loop.run_until_complete(
            channel._post_approval_card(req, place=place))

    def tap_card(self, channel, req):
        """One tap on Approve, then let the 15 second Undo window end."""
        async def go():
            asked = {}
            reply = await channel.handle_control_press(
                cp.Press(user_id=ADMIN_ID, data=ac.callback_data(req), at=1000.0),
                observed=asked)
            if asked.get("verdict") == cp.RUN:
                final = await channel._apply_pending_approval(
                    req.key, now=1000.0 + ac.UNDO_SECONDS + 1.0)
                if final:
                    reply = final
            pending = [t for t in channel._self_tasks if not t.done()]
            if pending:
                await asyncio.gather(*pending)
            return reply, asked
        return self.loop.run_until_complete(go())

    def coordinator_channel(self, alias="Reasonix", **kw):
        kw.setdefault("up", ("Reasonix", "Codex"))
        channel = self.channel(alias=alias, projects=self.project(self.MEMBERS), **kw)
        self.start(channel)
        self.loop.run_until_complete(channel.state_link.store.claim_lease(600))
        return channel

    def test_a_pr_bound_card_approval_wakes_the_topic_coordinator_once(self):
        channel = self.coordinator_channel()
        req = self.request()
        self.post_card(channel, req)

        reply, asked = self.tap_card(channel, req)

        self.assertEqual(asked.get("verdict"), cp.RUN, reply)
        self.assertIn("Approved", reply)
        self.assertEqual(len(channel._wakes), 1)
        self.assertEqual(channel._wakes[0], (CARD_REPO, CARD_PR, HEAD))
        self.assertEqual(len(channel.adapter.prompts), 1, channel.adapter.prompts)
        prompt = channel.adapter.prompts[0]
        self.assertIn("Admin approval recorded", prompt)
        self.assertIn(f"{CARD_REPO}#{CARD_PR}", prompt)
        self.assertIn(HEAD, prompt)
        self.assertIn("merge gate", prompt)
        # The same approval is not replayed by the coordinator's next beat.
        self.loop.run_until_complete(channel.state_link.beat(now=self.server()))
        self.assertEqual(len(channel.adapter.prompts), 1, channel.adapter.prompts)

    def test_with_the_admin_inbox_bound_the_turn_runs_in_the_pr_topic(self):
        channel = self.coordinator_channel()
        channel._admin_inbox_thread_id = INBOX
        req = self.request()
        card = self.post_card(channel, req)
        # #1006: the full card stays in the PR's own topic when the Admin inbox is bound
        # (the inbox gets only a short link); the approval turn still runs in the PR topic.
        self.assertEqual((card.chat_id, card.thread_id), (GROUP, TOPIC))
        seen = []
        original = channel.run_transport_turn

        async def record(text, chat_id, thread_id, **kw):
            seen.append((text, chat_id, thread_id))
            return await original(text, chat_id, thread_id, **kw)

        channel.run_transport_turn = record

        self.tap_card(channel, req)

        self.assertEqual(len(seen), 1, seen)
        self.assertEqual((seen[0][1], seen[0][2]), (GROUP, TOPIC))
        self.assertEqual(len(channel.adapter.prompts), 1, channel.adapter.prompts)
        self.assertIn(HEAD, channel.adapter.prompts[0])

    def test_a_non_coordinator_that_handles_the_tap_wakes_the_topic_coordinator(self):
        project = self.project(self.MEMBERS)
        reasonix = self.channel(alias="Reasonix", peers={"Codex": "CodexBot"},
                                projects=project, up=("Reasonix", "Codex"))
        codex = self.channel(alias="Codex", role="developer",
                             peers={"Reasonix": "ReasonixBot"}, projects=project,
                             up=("Reasonix", "Codex"))
        self.start(reasonix, codex)
        self.loop.run_until_complete(reasonix.state_link.store.claim_lease(600))
        req = self.request()
        self.post_card(codex, req)

        self.tap_card(codex, req)

        self.assertEqual(codex._wakes, [])
        self.assertEqual(codex.adapter.prompts, [])
        self.assertEqual(reasonix.adapter.prompts, [])
        # The card owner is not the coordinator and not the lease holder: the wake waits in
        # the shared store for the topic coordinator's next beat and runs once there.
        self.loop.run_until_complete(reasonix.state_link.beat(now=self.server()))
        self.assertEqual(len(reasonix.adapter.prompts), 1, reasonix.adapter.prompts)
        self.assertIn(HEAD, reasonix.adapter.prompts[0])
        self.assertEqual(codex.adapter.prompts, [])

        self.loop.run_until_complete(reasonix.state_link.beat(now=self.server() + 1))
        self.assertEqual(len(reasonix.adapter.prompts), 1,
                         "a queued approval wake replayed")

    def test_a_double_tap_or_a_typed_approve_after_it_starts_no_second_turn(self):
        channel = self.coordinator_channel()
        req = self.request()
        self.post_card(channel, req)
        self.tap_card(channel, req)
        self.assertEqual(len(channel.adapter.prompts), 1)

        refused, asked = self.tap_card(channel, req)
        self.assertEqual(asked.get("verdict"), cp.REFUSED, refused)
        self.assertEqual(len(channel.adapter.prompts), 1)

        # The typed /approve for the same head writes nothing new and wakes nobody.
        self.approve(channel)
        self.assertEqual(len(channel._wakes), 1)
        self.assertEqual(len(channel.adapter.prompts), 1)
        self.assertTrue(any("Approved eeftychiou/swarmly#547" in said
                            for said in self.sent(channel)), self.sent(channel))

    def test_a_repeated_approve_tap_inside_the_window_starts_one_turn(self):
        channel = self.coordinator_channel()
        req = self.request()
        self.post_card(channel, req)

        async def go():
            asked = {}
            first = await channel.handle_control_press(
                cp.Press(user_id=ADMIN_ID, data=ac.callback_data(req), at=1000.0),
                observed=asked)
            again = {}
            second = await channel.handle_control_press(
                cp.Press(user_id=ADMIN_ID, data=ac.callback_data(req), at=1001.0),
                observed=again)
            self.assertEqual(asked.get("verdict"), cp.RUN, first)
            self.assertEqual(again.get("verdict"), cp.RUN, second)
            self.assertEqual(channel._wakes, [])
            await channel._apply_due_approvals(now=1000.0 + ac.UNDO_SECONDS + 1.0)
            pending = [t for t in channel._self_tasks if not t.done()]
            if pending:
                await asyncio.gather(*pending)

        self.loop.run_until_complete(go())
        self.assertEqual(len(channel._wakes), 1)
        self.assertEqual(len(channel.adapter.prompts), 1, channel.adapter.prompts)

    def test_a_card_tap_after_a_typed_approve_starts_no_second_turn(self):
        channel = self.coordinator_channel()
        req = self.request()
        self.post_card(channel, req)

        self.approve(channel)
        self.assertEqual(len(channel.adapter.prompts), 1)
        self.tap_card(channel, req)
        self.assertEqual(len(channel._wakes), 1)
        self.assertEqual(len(channel.adapter.prompts), 1, channel.adapter.prompts)

    def test_a_local_only_card_starts_no_merge_turn(self):
        channel = self.coordinator_channel()
        req = self.request(number=0, title="", author="")
        self.post_card(channel, req)

        reply, asked = self.tap_card(channel, req)

        self.assertEqual(asked.get("verdict"), cp.RUN, reply)
        self.assertEqual(channel._wakes, [])
        self.assertEqual(channel.adapter.prompts, [])
        self.assertIn(f"{CARD_REPO}@{HEAD}", channel._approvals)

    def test_a_release_card_starts_no_merge_turn(self):
        channel = self.coordinator_channel()
        req = ac.release_request("evt-1003", ["Reasonix"])
        card = ac.Card(request=req, chat_id=GROUP, thread_id=TOPIC, posted_at=1.0)
        channel._approval_cards[req.key] = card
        channel._quarantine_cards["evt-1003"] = {
            "code_hash": channel._code_hash("123456"), "alias": "Reasonix",
            "at": time.time(), "message_id": 1}

        async def released(card, *, presser=""):
            return "✅ Released evt-1003."

        channel._can_publish_signed_release = lambda: True
        channel._sync_approval_confirm(card)
        channel._approve_release_card = released
        reply, asked = self.tap_card(channel, req)

        self.assertEqual(asked.get("verdict"), cp.RUN, reply)
        self.assertIn("Released", reply)
        self.assertEqual(channel._wakes, [])
        self.assertEqual(channel.adapter.prompts, [])

    def test_a_card_in_a_project_topic_with_no_coordinator_wakes_nobody(self):
        project = self.project({"Codex": {"roles": ["reviewer"]},
                                "Hermes": {"roles": ["developer"]}})
        codex = self.channel(alias="Codex", role="reviewer", peers={},
                             projects=project, up=("Codex", "Hermes"))
        self.start(codex)
        req = self.request()
        self.post_card(codex, req)
        reply, asked = self.tap_card(codex, req)
        # Positive control: the card press itself succeeded and recorded the approval.
        self.assertEqual(asked.get("verdict"), cp.RUN, reply)
        self.assertIn("Approved", reply)
        self.assertIn(f"{CARD_REPO}#{CARD_PR}", codex._approvals)
        self.assertEqual(codex._wakes, [])
        self.assertEqual(codex.adapter.prompts, [])

    def test_an_unbound_topic_card_wakes_nobody(self):
        channel = self.channel(alias="Codex", role="developer", peers={})
        self.start(channel)
        req = self.request()
        self.post_card(channel, req, place=(GROUP, TOPIC))
        reply, asked = self.tap_card(channel, req)
        self.assertEqual(asked.get("verdict"), cp.RUN, reply)
        self.assertIn("Approved", reply)
        self.assertEqual(channel._wakes, [])
        self.assertEqual(channel.adapter.prompts, [])

    def test_a_stray_wake_request_without_a_matching_approval_runs_no_turn(self):
        channel = self.coordinator_channel()
        key = K.approval_wake_request("Reasonix", CARD_REPO, CARD_PR, HEAD)
        record = {"repo": CARD_REPO, "number": CARD_PR, "head": HEAD,
                  "approved_at": "2026-12-25T00:00:00Z", "chat_id": GROUP,
                  "thread_id": TOPIC, "target": "Reasonix", "by": "Reasonix"}
        result = self.loop.run_until_complete(
            channel.state_link.store.write(key, record))
        self.assertTrue(result.applied, result)
        self.loop.run_until_complete(channel.state_link.beat(now=self.server()))
        self.assertEqual(channel.adapter.prompts, [])

    def test_a_wake_request_for_a_pulse_topic_runs_no_turn(self):
        project = {APP_KEY: {"repo": CARD_REPO, "topics": [TOPIC, 5555],
                             "cwd": self._workspace.name,
                             "members": dict(self.MEMBERS)}}
        channel = self.channel(alias="Reasonix", projects=project,
                               up=("Reasonix", "Codex"))
        self.start(channel)
        self.loop.run_until_complete(channel.state_link.store.claim_lease(600))
        channel.topics.remember(GROUP, 5555, PULSE_TOPIC_NAME, current=True)
        approved_at = "2026-12-25T00:00:00Z"

        async def forge() -> None:
            store = channel.state_link.store
            result = await store.write(K.GOVERNANCE_APPROVALS, {"approvals": {
                f"{CARD_REPO}#{CARD_PR}": {
                    "repo": CARD_REPO, "number": CARD_PR, "head": HEAD,
                    "approved_at": approved_at, "by": 1, "recorded_by": "Reasonix"}}})
            self.assertTrue(result.applied, result)
            key = K.approval_wake_request("Reasonix", CARD_REPO, CARD_PR, HEAD)
            result = await store.write(key, {
                "repo": CARD_REPO, "number": CARD_PR, "head": HEAD,
                "approved_at": approved_at, "chat_id": GROUP, "thread_id": 5555,
                "target": "Reasonix", "by": "Reasonix"})
            self.assertTrue(result.applied, result)

        seen = []
        original = channel.run_transport_turn

        async def record(text, chat_id, thread_id, **kw):
            seen.append((chat_id, thread_id))
            return await original(text, chat_id, thread_id, **kw)

        channel.run_transport_turn = record
        self.loop.run_until_complete(forge())
        self.loop.run_until_complete(channel.state_link.beat(now=self.server()))
        self.assertEqual(seen, [])
        self.assertEqual(channel.adapter.prompts, [])

    def test_a_peer_cannot_overwrite_the_coordinators_wake_claim(self):
        project = self.project(self.MEMBERS)
        reasonix = self.channel(alias="Reasonix", peers={"Codex": "CodexBot"},
                                projects=project, up=("Reasonix", "Codex"))
        codex = self.channel(alias="Codex", role="developer",
                             peers={"Reasonix": "ReasonixBot"}, projects=project,
                             up=("Reasonix", "Codex"))
        self.start(reasonix, codex)
        self.loop.run_until_complete(reasonix.state_link.store.claim_lease(600))
        req = self.request()
        self.post_card(reasonix, req)
        self.tap_card(reasonix, req)
        self.assertEqual(len(reasonix.adapter.prompts), 1)
        key = K.approval_wake("Reasonix", CARD_REPO, CARD_PR, HEAD)
        raw = reasonix.state_link.store.read(key)
        self.assertIsInstance(raw, dict)

        async def tamper() -> None:
            await codex.state_link.store.refresh()
            for value in ({**raw, "status": "delivered"}, None):
                result = await codex.state_link.store.write(key, value)
                self.assertFalse(result.applied, result)

        self.loop.run_until_complete(tamper())
        self.loop.run_until_complete(reasonix.state_link.beat(now=self.server()))
        self.assertEqual(len(reasonix.adapter.prompts), 1)

    def test_a_peer_cannot_suppress_a_card_owners_wake_request(self):
        project = self.project(self.MEMBERS)
        reasonix = self.channel(alias="Reasonix", peers={"Codex": "CodexBot"},
                                projects=project, up=("Reasonix", "Codex"))
        codex = self.channel(alias="Codex", role="developer",
                             peers={"Reasonix": "ReasonixBot"}, projects=project,
                             up=("Reasonix", "Codex"))
        self.start(reasonix, codex)
        self.loop.run_until_complete(reasonix.state_link.store.claim_lease(600))
        req = self.request()
        self.post_card(codex, req)
        self.tap_card(codex, req)
        key = K.approval_wake_request("Codex", CARD_REPO, CARD_PR, HEAD)
        raw = codex.state_link.store.read(key)
        self.assertIsInstance(raw, dict)

        async def tamper() -> None:
            await reasonix.state_link.store.refresh()
            result = await reasonix.state_link.store.write(
                key, {**raw, "target": "Other", "chat_id": 1})
            self.assertFalse(result.applied, result)

        self.loop.run_until_complete(tamper())
        self.loop.run_until_complete(reasonix.state_link.beat(now=self.server()))
        self.assertEqual(len(reasonix.adapter.prompts), 1, reasonix.adapter.prompts)
        self.assertIn(HEAD, reasonix.adapter.prompts[0])

    def test_concurrent_wake_claims_start_only_one_turn(self):
        channel = self.coordinator_channel()
        store = channel.state_link.store
        original_write = store.write
        waiting = []
        loop = self.loop

        async def gated_write(key, value, **kw):
            if str(key).startswith(K.APPROVAL_WAKE_PREFIX):
                fut = loop.create_future()
                waiting.append(fut)
                if len(waiting) == 2:
                    for item in waiting:
                        item.set_result(None)
                await fut
            return await original_write(key, value, **kw)

        store.write = gated_write
        approved_at = "2026-12-25T00:00:00Z"

        async def claim_twice():
            return await asyncio.gather(
                channel._claim_approval_wake(CARD_REPO, CARD_PR, HEAD, approved_at),
                channel._claim_approval_wake(CARD_REPO, CARD_PR, HEAD, approved_at))

        results = loop.run_until_complete(claim_twice())
        self.assertEqual(sorted(results), [False, True], results)

    def test_a_card_approval_without_a_shared_store_wakes_once(self):
        channel = self.channel(alias="Reasonix", projects=self.project(self.MEMBERS),
                               up=("Reasonix", "Codex"))
        # Store intentionally not started: the approval and wake-claim use the local fallback.
        req = self.request()
        self.post_card(channel, req)
        self.tap_card(channel, req)
        self.assertEqual(len(channel.adapter.prompts), 1, channel.adapter.prompts)
        self.approve(channel)
        self.assertEqual(len(channel.adapter.prompts), 1, channel.adapter.prompts)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
