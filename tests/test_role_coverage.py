"""Role coverage: lend uncovered roles, derived auto-pause (dashboard v2 §6.2, 5.8 / #649).

Each project needs a coordinator, developer, reviewer, QA-tester and (while the security
review is on) a security-reviewer. A needed role no online member holds is lent to the first
online member, in project order, that may hold it beside its own roles under the §6.1 table.
The two- and three-bot layouts come out as §6.2's table. One bot online (or no member able to
coordinate) auto-pauses the project, derived: no store write, and the next beat with enough
bots up clears it. The pulse shows both the lent roles and the auto-pause reason.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from swarmly.state import keys as K
from swarmly.telegram.presence import Presence, Pulse
from tests.aio import run
from tests.test_state_store import Clock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event
from tests.test_transport_enforcement import Recording

PROJECT = "app"
TOPIC = 9400

TWO = {"Reasonix": {"roles": ["coordinator"]},
       "Hermes": {"roles": ["developer"]}}
THREE = {"Reasonix": {"roles": ["coordinator"]},
         "Hermes": {"roles": ["developer"]},
         "Codex": {"roles": ["reviewer", "developer"]}}


class CoverageCase(unittest.TestCase):
    def setUp(self):
        self.loop = __import__("asyncio").new_event_loop()
        self.addCleanup(self.loop.close)
        self.server = Clock()
        self.group = FakeGroup(self.server)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self._workspace.cleanup)

    def channel(self, alias, members, *, up=(), adapter=None):
        channel = _make_store_channel(
            tmp_dir=Path(self._tmp.name), alias=alias, bot_name=f"{alias}Bot",
            peers={}, group=self.group,
            projects={"app": {"repo": "org/app", "topics": [TOPIC],
                              "cwd": self._workspace.name, "members": dict(members)}},
            workspace={"root": self._workspace.name})
        if adapter is not None:
            channel.adapter = adapter
            channel._topic_adapter = lambda workdir, suffix: adapter
        run(channel.state_link.store.start())
        channel._lease_clock = self.server
        channel.presence_clock = self.server
        channel.__dict__["_loop"] = self.loop
        table = Presence(self.server(), down_after=60.0, grace=0.0)
        channel._presence = table
        for who in up:
            table.note(Pulse(alias=who, at=self.server()))
        channel.control_round = lambda: None
        return channel, channel.state_link.store

    def roles(self, channel):
        return set(channel._project_roles(GROUP, TOPIC))

    def turn(self, channel, message_id=11):
        run(channel.handle_event(event(
            f"@{channel.config.identity.name} build it", author_id=ADMIN_ID,
            username="admin", is_bot=False, thread_id=TOPIC, message_id=message_id)))


class LayoutTests(CoverageCase):
    def test_the_two_bot_layout_covers_every_needed_role(self):
        up = ("Reasonix", "Hermes")
        reasonix, _ = self.channel("Reasonix", TWO, up=up)
        hermes, _ = self.channel("Hermes", TWO, up=up)
        self.assertEqual(self.roles(reasonix),
                         {"coordinator", "reviewer", "qa-tester", "security-reviewer"})
        self.assertEqual(self.roles(hermes), {"developer", "architect", "researcher"})
        self.assertFalse({"coordinator", "developer"} <= self.roles(reasonix))

    def test_the_three_bot_layout_covers_every_needed_role(self):
        up = ("Reasonix", "Hermes", "Codex")
        reasonix, _ = self.channel("Reasonix", THREE, up=up)
        hermes, _ = self.channel("Hermes", THREE, up=up)
        codex, _ = self.channel("Codex", THREE, up=up)
        self.assertEqual(self.roles(reasonix),
                         {"coordinator", "qa-tester", "security-reviewer"})
        self.assertEqual(self.roles(hermes), {"developer", "architect"})
        self.assertEqual(self.roles(codex), {"reviewer", "developer", "researcher"})
        self.assertFalse({"coordinator", "developer"} <= self.roles(reasonix))

    def test_the_lent_role_rides_the_turn_brief(self):
        up = ("Reasonix", "Hermes")
        hermes, _ = self.channel("Hermes", TWO, up=up)
        brief = hermes._role_brief(GROUP, TOPIC)
        self.assertIn("developer", brief)
        self.assertIn("architect", brief)


class R3PauseTests(CoverageCase):
    """The case both §6.2 and the §5 gate name: two bots up, the coordinator down."""

    def test_two_developers_online_pause_and_nobody_is_lent_coordinator(self):
        members = {"Reasonix": {"roles": ["coordinator"]},
                   "Hermes": {"roles": ["developer"]},
                   "Codex": {"roles": ["developer", "reviewer"]}}
        channel, _ = self.channel("Hermes", members, up=("Hermes", "Codex"))
        plan = channel.project_coverage(PROJECT)
        self.assertIn("coordinator + developer", plan.paused)
        for alias in ("Hermes", "Codex"):
            self.assertNotIn("coordinator", plan.roles[alias])
            self.assertNotIn("coordinator", plan.acting.get(alias, []))

    def test_with_the_coordinator_down_a_reviewer_takes_the_coordinator_role(self):
        members = {"Reasonix": {"roles": ["coordinator"]},
                   "Hermes": {"roles": ["developer"]},
                   "Codex": {"roles": ["reviewer"]}}
        channel, _ = self.channel("Hermes", members, up=("Hermes", "Codex"))
        plan = channel.project_coverage(PROJECT)
        self.assertEqual(plan.paused, "")
        self.assertEqual(plan.acting.get("Codex"), ["coordinator"])
        self.assertNotIn("coordinator", plan.roles["Hermes"])
        self.assertIn("coordinator", plan.roles["Codex"])


class LentRoleBoundaryTests(CoverageCase):
    """#685: a lent role returns at the lease-renewal round boundary, not on the next read."""

    MEMBERS = {"Reasonix": {"roles": ["coordinator"]},
               "Hermes": {"roles": ["developer"]},
               "Codex": {"roles": ["reviewer"]}}

    def test_a_lent_role_survives_the_regular_holders_mid_round_return(self):
        channel, store = self.channel("Reasonix", self.MEMBERS,
                                      up=("Reasonix", "Hermes"))
        claims = channel.check_project_leases(now=self.server())
        self.assertEqual([claim.alias for claim in claims], ["Reasonix"])
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertIn("reviewer", plan.acting["Reasonix"])
        ops = len(store.log.ops)
        # The regular reviewer comes back mid-round: reads keep the lent reviewer on Reasonix.
        channel._presence.note(Pulse(alias="Codex", at=self.server()))
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertIn("reviewer", plan.acting["Reasonix"])
        self.assertIn("reviewer", plan.roles["Reasonix"])
        self.assertIn("reviewer", plan.roles["Codex"])      # regular holder keeps own too
        self.assertIn("researcher", plan.acting["Hermes"])  # optional lent role stays too
        self.assertEqual(len(store.log.ops), ops)      # no role state was written
        # A transient pause inside the round does not lose the carried roles either.
        peers = channel._presence.peers
        behind = self.server() - 120.0
        peers["Hermes"].last_seen = peers["Codex"].last_seen = behind
        paused = channel.project_coverage(PROJECT, now=self.server())
        self.assertIn("only one bot online", paused.paused)
        peers["Hermes"].last_seen = peers["Codex"].last_seen = self.server()
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertIn("reviewer", plan.acting["Reasonix"])
        self.assertIn("researcher", plan.acting["Hermes"])
        # The lease holder renews at the next boundary: the round token changes and the role
        # returns to its regular holder; the read itself writes nothing.
        self.server.t += int(channel.config.limits.lease_renew_seconds) + 1
        for alias in ("Hermes", "Codex"):
            channel._presence.note(Pulse(alias=alias, at=self.server()))
        self.assertEqual([claim.alias
                          for claim in channel.check_project_leases(now=self.server())],
                         ["Reasonix"])
        ops = len(store.log.ops)
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertNotIn("reviewer", plan.acting.get("Reasonix", []))
        self.assertIn("reviewer", plan.roles["Codex"])
        self.assertNotIn("researcher", plan.acting.get("Hermes", []))
        self.assertIn("researcher", plan.acting.get("Codex", []))
        self.assertEqual(len(store.log.ops), ops)


    MEMBERS4 = {"Reasonix": {"roles": ["coordinator"]},
                "Hermes": {"roles": ["developer"]},
                "Codex": {"roles": ["reviewer"]},
                "Claudebot": {"roles": ["researcher"]}}

    def test_a_carried_role_that_would_break_the_ban_is_dropped_and_re_lent(self):
        """Blocker 1: a mid-round role change cannot keep an incompatible carried role."""
        channel, store = self.channel("Codex", self.MEMBERS4,
                                      up=("Hermes", "Codex", "Claudebot"))
        claims = channel.check_project_leases(now=self.server())
        self.assertEqual([claim.alias for claim in claims], ["Codex"])
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertIn("coordinator", plan.acting["Codex"])
        # Set the members record? Use the store record so the change is shared and effective.
        project = channel.effective_projects()[PROJECT]
        record = channel.config.projects[PROJECT]
        record.members["Codex"]["roles"] = ["reviewer", "developer"]
        ops = len(store.log.ops)
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertEqual(plan.paused, "")
        self.assertNotIn("coordinator", plan.acting.get("Codex", []))
        self.assertNotIn("coordinator", plan.roles["Codex"])
        self.assertIn("coordinator", plan.acting["Claudebot"])   # re-lent fresh
        self.assertEqual(len(store.log.ops), ops)

    def test_an_acting_bot_going_offline_mid_round_re_lends_its_roles(self):
        """Blocker 2 + should-fix 3: offline carry is skipped and an ex-lender loses optional."""
        channel, store = self.channel("Reasonix", self.MEMBERS4,
                                      up=("Reasonix", "Hermes", "Claudebot"))
        claims = channel.check_project_leases(now=self.server())
        self.assertEqual([claim.alias for claim in claims], ["Reasonix"])
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertIn("reviewer", plan.acting["Reasonix"])
        self.assertIn("researcher", plan.acting["Claudebot"])
        ops = len(store.log.ops)
        channel._frozen = True                             # the acting bot drops offline
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertEqual(plan.paused, "")
        self.assertFalse(plan.acting.get("Reasonix"))
        self.assertIn("reviewer", plan.acting["Hermes"])
        self.assertIn("coordinator", plan.acting["Claudebot"])
        # Claudebot now holds coordinator (not a lender): its carried optional role returns.
        self.assertNotIn("researcher", plan.acting.get("Claudebot", []))
        self.assertIn("researcher", plan.acting["Hermes"])
        self.assertEqual(len(store.log.ops), ops)

    def test_the_regular_holders_own_role_still_reads_during_the_carry(self):
        """Should-fix 5: no mid-round swap -- both briefs show the role until the boundary."""
        channel, _ = self.channel("Reasonix", self.MEMBERS,
                                  up=("Reasonix", "Hermes"))
        channel.check_project_leases(now=self.server())
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertIn("reviewer", plan.acting["Reasonix"])
        channel._presence.note(Pulse(alias="Codex", at=self.server()))
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertIn("reviewer", plan.acting["Reasonix"])
        self.assertIn("reviewer", plan.roles["Reasonix"])
        self.assertIn("reviewer", plan.roles["Codex"])

    def test_a_lapsed_lease_drops_the_carry(self):
        """Should-fix 4: no live round token, no carry (fresh coverage from presence)."""
        channel, store = self.channel("Reasonix", self.MEMBERS,
                                      up=("Reasonix", "Hermes"))
        channel.check_project_leases(now=self.server())
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertIn("reviewer", plan.acting["Reasonix"])
        channel._presence.note(Pulse(alias="Codex", at=self.server()))
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertIn("reviewer", plan.acting["Reasonix"])
        state = channel.project_lease(PROJECT).state(now=self.server())
        self.server.t = state.expires_at + 1.0
        for alias in ("Reasonix", "Hermes", "Codex"):
            channel._presence.note(Pulse(alias=alias, at=self.server()))
        ops = len(store.log.ops)
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertNotIn("reviewer", plan.acting.get("Reasonix", []))
        self.assertIn("reviewer", plan.roles["Codex"])
        self.assertEqual(len(store.log.ops), ops)

    def test_a_store_blip_drops_the_carry_cache_for_the_next_round(self):
        """Should-fix 4: a None token clears the cached carry, not resumes it later."""
        channel, store = self.channel("Reasonix", self.MEMBERS,
                                      up=("Reasonix", "Hermes"))
        channel.check_project_leases(now=self.server())
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertIn("reviewer", plan.acting["Reasonix"])
        channel._presence.note(Pulse(alias="Codex", at=self.server()))
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertIn("reviewer", plan.acting["Reasonix"])
        store.ready = False
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertNotIn("reviewer", plan.acting.get("Reasonix", []))
        store.ready = True
        ops = len(store.log.ops)
        plan = channel.project_coverage(PROJECT, now=self.server())
        self.assertNotIn("reviewer", plan.acting.get("Reasonix", []))
        self.assertEqual(len(store.log.ops), ops)


class AutoPauseTests(CoverageCase):
    def test_one_bot_online_auto_pauses_without_a_store_write(self):
        channel, store = self.channel("Reasonix", TWO)
        ops = len(store.log.ops)
        self.assertTrue(channel.project_auto_paused(PROJECT, now=self.server()))
        self.assertIsNone(store.read(K.lease(PROJECT)))
        self.assertEqual(len(store.log.ops), ops)      # the derived pause wrote nothing
        text = channel.control_text()
        self.assertIn("Auto-paused: app", text)
        self.assertIn("only one bot online", text)

    def test_an_auto_paused_project_runs_no_turn(self):
        adapter = Recording("on it")
        channel, store = self.channel("Reasonix", TWO, adapter=adapter)
        self.turn(channel)
        self.assertEqual(adapter.prompts, [])
        self.assertIsNone(store.read(K.lease(PROJECT)))

    def test_an_auto_paused_project_tells_the_admin_once(self):
        adapter = Recording("on it")
        channel, _ = self.channel("Reasonix", TWO, adapter=adapter)
        self.turn(channel)
        self.turn(channel, message_id=12)
        notices = [said["text"] for said in channel._test_sender.sent
                   if "auto-paused" in said["text"]]
        self.assertEqual(len(notices), 1, channel._test_sender.sent)
        self.assertIn("project app is auto-paused", notices[0])
        self.assertIn("only one bot online", notices[0])
        self.assertEqual(adapter.prompts, [])

    def test_a_second_bot_returning_clears_it_and_the_turn_runs(self):
        adapter = Recording("on it")
        channel, _ = self.channel("Reasonix", TWO, adapter=adapter)   # Hermes is down
        self.assertTrue(channel.project_auto_paused(PROJECT, now=self.server()))
        self.turn(channel)
        self.assertEqual(adapter.prompts, [])          # paused: no turn before the return
        channel._presence.note(Pulse(alias="Hermes", at=self.server()))
        self.assertFalse(channel.project_auto_paused(PROJECT, now=self.server()))
        self.turn(channel, message_id=12)
        self.assertEqual(len(adapter.prompts), 1)

    def test_a_second_auto_pause_in_the_same_topic_notifies_again(self):
        adapter = Recording("on it")
        channel, _ = self.channel("Reasonix", TWO, adapter=adapter)
        self.turn(channel)                              # pause notice 1
        channel._presence.note(Pulse(alias="Hermes", at=self.server()))
        self.turn(channel, message_id=12)               # recovered: turn runs, notice key cleared
        self.assertEqual(len(adapter.prompts), 1)
        self.server.t += 120.0                          # Hermes goes silent again
        self.assertTrue(channel.project_auto_paused(PROJECT, now=self.server()))
        self.turn(channel, message_id=13)
        notices = [said["text"] for said in channel._test_sender.sent
                   if "auto-paused" in said["text"]]
        self.assertEqual(len(notices), 2, channel._test_sender.sent)
        self.assertEqual(len(adapter.prompts), 1)

    def test_the_pulse_names_who_acts_which_role(self):
        channel, _ = self.channel("Reasonix", TWO, up=("Hermes",))
        text = channel.control_text()
        self.assertIn("Acting: app", text)
        self.assertIn("reviewer", text)
        self.assertIn("qa-tester", text)


class TurnContextTests(CoverageCase):
    """#699: the role recorded for a turn includes the roles lent to it at turn time."""

    def test_a_lent_role_is_recorded_on_the_turn(self):
        adapter = Recording("on it")
        channel, _ = self.channel("Hermes", TWO, up=("Reasonix", "Hermes"), adapter=adapter)
        self.turn(channel)
        rows = channel.usage_ledger().entries
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].project, PROJECT)
        self.assertEqual(set(rows[0].role.split(",")),
                         {"developer", "architect", "researcher"})


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
