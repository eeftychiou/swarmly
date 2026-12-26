"""#1028 slice 1: a conflicting PR wakes its topic coordinator and its card says so.

Replays the real case: #1023 merged at 13:05 CET, and #1024 (open in its own topic, with an
approval card for its protected-path files) started to conflict with main. GitHub first
reported ``UNKNOWN`` for the head and later ``CONFLICTING``; the coordinator was never told.
"""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

import unittest

from swarmly.github.client import PR as PRView
from swarmly.github.watch import GitHubPollOutcome, GitHubWatcher
from swarmly.telegram import approval_card as ac
from swarmly.telegram import control_press as cp
from swarmly.telegram import drift as dr
from tests.aio import run
from tests.test_approval_card_channel import flat
from tests.test_control_center import FakeBot
from tests.test_telegram_channel import ADMIN_ID, GROUP, make_channel, make_config
from tests.test_transport_enforcement import Recording

REPO = "eeftychiou/swarmly"
PR = 1024
TOPIC = 160622
HEAD = "0143ec0bc3af50ba13b6f3cf909c003e2519f40c"
NEW = "30561b6a320d48e0298f80c8a9069b5575b2e0cb"


def pr_row(head=HEAD, mergeable="MERGEABLE", *, number=PR):
    """One ``open_prs`` row after #1023 merged: only #1024 is still open."""
    return {
        "number": number,
        "headRefOid": head,
        "body": "Closes #1019",
        "title": "Home coordinator: routeable topic overview (#1019)",
        "author": {"login": "Reasonix"},
        "headRefName": "reasonix/1019-topic-overview",
        "url": f"https://github.com/{REPO}/pull/{number}",
        "files": [{"path": "docs/ROLES.md"}],
        "mergeable": mergeable,
    }


class ConflictCase(unittest.TestCase):
    def channel(self, tmp, adapter=None):
        config = make_config(agent={"role": "coordinator"},
                             control={"chat_id": GROUP, "topic_id": TOPIC},
                             github={"login": "bot", "poll_minutes": 5})
        config.source_path = Path(tmp) / "config.yaml"
        config.state.dir = tmp
        channel = make_channel(config, adapter=adapter)
        channel.bot = FakeBot(shared_pin=True)
        channel.control_round = lambda: None
        channel.is_coordinator = lambda *args, **kwargs: True
        channel.state_link.topic_for_refs = lambda refs, repo=None, **kw: (
            (GROUP, TOPIC) if any(str(PR) in str(r) for r in refs) else None)
        if adapter is None:
            channel._wakes = []

            async def record_wake(text, chat_id, thread_id, **kwargs):
                channel._wakes.append((text, chat_id, thread_id))
                return SimpleNamespace(ok=True, text="")

            channel.run_transport_turn = record_wake
        return channel

    def watcher(self, tmp, channel, rows):
        client = mock.MagicMock()
        client.open_prs.side_effect = lambda repo, limit=30: [dict(row) for row in rows]
        client.pr_diff.return_value = ""
        client.pr_view.return_value = rows[0] if rows else None
        watcher = GitHubWatcher(channel.config, client=client,
                                state_path=Path(tmp) / "gh.json", channel=channel)
        project = SimpleNamespace(repo=REPO, key="swarmly")
        return watcher, project

    def poll(self, watcher, project, rows):
        client = watcher.client
        client.open_prs.side_effect = lambda repo, limit=30: [dict(row) for row in rows]
        client.pr_view.return_value = rows[0] if rows else None
        run(watcher._check_new_prs(project, None, GitHubPollOutcome()))

    def cards_for_pr(self, channel):
        return [card for card in channel._approval_cards.values()
                if card.request.number == PR]


class ConflictWakeAndCardTests(ConflictCase):
    def test_1024_conflicting_after_1023_merged_wakes_once_and_posts_a_conflict_card(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            watcher, project = self.watcher(tmp, channel, [pr_row()])

            # Before #1023 merged: #1024 is mergeable and its card asks for approval.
            self.poll(watcher, project, [pr_row(mergeable="MERGEABLE")])
            cards = self.cards_for_pr(channel)
            self.assertEqual(len(cards), 1)
            card = cards[0]
            self.assertFalse(getattr(card.request, "conflict", False))
            labels = [b[0] for b in flat(channel.bot.sent[-1]["reply_markup"])]
            self.assertIn(ac.APPROVE_LABEL, labels)
            self.assertEqual(channel._wakes, [])

            # #1023 merged; GitHub still reports UNKNOWN for #1024's head for a while.
            self.poll(watcher, project, [pr_row(mergeable="UNKNOWN")])
            self.assertEqual(channel._wakes, [])
            self.assertEqual(len(channel.bot.sent), 1)     # not treated as clean, no re-post

            # Now GitHub reports the conflict: one wake to the linked topic, card updated.
            self.poll(watcher, project, [pr_row(mergeable="CONFLICTING")])
            self.assertEqual(len(channel._wakes), 1)
            text, chat_id, thread_id = channel._wakes[0]
            self.assertEqual((chat_id, thread_id), (GROUP, TOPIC))
            self.assertIn(f"{REPO}#{PR}", text)
            self.assertIn(HEAD, text)
            self.assertIn("conflict", text.lower())
            self.assertIn("developer", text.lower())
            self.assertIn("reviewers", text.lower())
            self.assertIn("new head", text.lower())
            self.assertEqual(len(channel.bot.sent), 1)     # edited in place, not re-posted
            self.assertTrue(channel.bot.edits)
            shown = channel.bot.edits[-1]["text"]
            self.assertIn("conflict", shown.lower())
            labels = [b[0] for b in flat(channel.bot.edits[-1]["reply_markup"])]
            self.assertNotIn(ac.APPROVE_LABEL, labels)
            self.assertIn(ac.DISMISS_LABEL, labels)
            self.assertNotIn("Approve asks", shown)
            self.assertNotIn("Tap Approve", shown)

            # The same conflicting head on later polls wakes nobody again.
            self.poll(watcher, project, [pr_row(mergeable="CONFLICTING")])
            self.poll(watcher, project, [pr_row(mergeable="CONFLICTING")])
            self.assertEqual(len(channel._wakes), 1)

            # A press of the old Approve callback is refused; nothing reaches the gate.
            asked = {}
            reply = run(channel.handle_control_press(
                cp.Press(user_id=ADMIN_ID, data=ac.callback_data(card.request), at=1000.0),
                observed=asked))
            self.assertEqual(asked.get("verdict"), cp.REFUSED)
            self.assertEqual(asked.get("reason"), cp.ACTION_REFUSED)
            self.assertIn("conflict", reply.lower())
            self.assertEqual(channel._approvals, {})

            # The updated head gets its own live card, with Approve offered again.
            self.poll(watcher, project, [pr_row(head=NEW, mergeable="MERGEABLE")])
            cards = self.cards_for_pr(channel)
            fresh = [c for c in cards if c.request.head == NEW]
            self.assertEqual(len(fresh), 1)
            self.assertFalse(fresh[0].request.conflict)
            self.assertTrue(card.stale)
            self.assertEqual(len(channel.bot.sent), 2)
            labels = [b[0] for b in flat(channel.bot.sent[-1]["reply_markup"])]
            self.assertIn(ac.APPROVE_LABEL, labels)
            self.assertIn("Superseded", channel.bot.edits[-1]["text"])

    def test_a_conflicting_new_head_wakes_again_once_and_stays_without_approve(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            watcher, project = self.watcher(tmp, channel, [pr_row(mergeable="CONFLICTING")])

            self.poll(watcher, project, [pr_row(mergeable="CONFLICTING")])
            self.assertEqual(len(channel._wakes), 1)
            self.assertEqual(len(self.cards_for_pr(channel)), 1)

            # A force-push to a new head that still conflicts: one more wake for that head.
            self.poll(watcher, project, [pr_row(head=NEW, mergeable="CONFLICTING")])
            self.assertEqual(len(channel._wakes), 2)
            self.assertIn(NEW, channel._wakes[-1][0])
            cards = self.cards_for_pr(channel)
            self.assertEqual(len(cards), 2)
            fresh = [c for c in cards if c.request.head == NEW][0]
            self.assertTrue(fresh.request.conflict)
            labels = [b[0] for b in flat(channel.bot.sent[-1]["reply_markup"])]
            self.assertNotIn(ac.APPROVE_LABEL, labels)

            self.poll(watcher, project, [pr_row(head=NEW, mergeable="CONFLICTING")])
            self.assertEqual(len(channel._wakes), 2)

    def test_unknown_is_retried_until_conflict_is_known_then_clears_on_same_head(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            watcher, project = self.watcher(tmp, channel, [pr_row(mergeable="UNKNOWN")])

            # GitHub has not computed mergeability yet: no wake, no approvable card, retry.
            self.poll(watcher, project, [pr_row(mergeable="UNKNOWN")])
            self.assertEqual(channel._wakes, [])
            self.assertEqual(self.cards_for_pr(channel), [])

            # The conflict becomes known: one wake, and the live card stops asking approval.
            self.poll(watcher, project, [pr_row(mergeable="CONFLICTING")])
            cards = self.cards_for_pr(channel)
            self.assertEqual(len(cards), 1)
            self.assertTrue(cards[0].request.conflict)
            self.assertEqual(len(channel._wakes), 1)
            labels = [b[0] for b in flat(channel.bot.sent[-1]["reply_markup"])]
            self.assertNotIn(ac.APPROVE_LABEL, labels)

            # A transient UNKNOWN after a known conflict must not clear the conflict flag or
            # re-offer Approve (security review of #1030).
            self.poll(watcher, project, [pr_row(mergeable="UNKNOWN")])
            self.assertTrue(self.cards_for_pr(channel)[0].request.conflict)
            asked = {}
            run(channel.handle_control_press(
                cp.Press(user_id=ADMIN_ID, data=ac.callback_data(cards[0].request), at=1006.0),
                observed=asked))
            self.assertEqual(asked.get("verdict"), cp.REFUSED)
            self.assertEqual(channel._approvals, {})

            # A conflict that clears on the same head (MERGEABLE) edits the card back to
            # approvable.
            self.poll(watcher, project, [pr_row(mergeable="MERGEABLE")])
            self.assertFalse(self.cards_for_pr(channel)[0].request.conflict)
            self.assertTrue(channel.bot.edits)
            labels = [b[0] for b in flat(channel.bot.edits[-1]["reply_markup"])]
            self.assertIn(ac.APPROVE_LABEL, labels)
            self.assertEqual(len(channel._wakes), 1)       # no extra wake on a resolved head

    def test_a_drift_replay_cannot_re_offer_approve_on_a_conflict_card(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.drift = dr.DriftLedger(Path(tmp) / "drift.json", clock=lambda: 1000.0)
            watcher, project = self.watcher(tmp, channel,
                                            [pr_row(mergeable="CONFLICTING")])
            self.poll(watcher, project, [pr_row(mergeable="CONFLICTING")])
            card = self.cards_for_pr(channel)[0]
            self.assertTrue(card.request.conflict)
            dr.append_inbox(
                str(channel.drift.path), "merge_gate_refused", "gh pr merge 1024",
                data={"repo": REPO, "branch": "reasonix/1019-topic-overview",
                      "head": HEAD, "number": PR,
                      "title": "Home coordinator: routeable topic overview (#1019)",
                      "author": "Reasonix", "files": ["docs/ROLES.md"]})
            posted = run(channel._approvals_tick(now=1001.0))
            self.assertEqual(posted, 1)                 # positive control: the row replayed
            self.assertTrue(card.request.conflict)
            labels = [b["text"] for row in ac.keyboard(card.request) for b in row
                      if "text" in b]
            self.assertNotIn(ac.APPROVE_LABEL, labels)
            if channel.bot.edits:
                shown = [b[0] for b in flat(channel.bot.edits[-1]["reply_markup"])]
                self.assertNotIn(ac.APPROVE_LABEL, shown)
            asked = {}
            run(channel.handle_control_press(
                cp.Press(user_id=ADMIN_ID, data=ac.callback_data(card.request), at=1002.0),
                observed=asked))
            self.assertEqual(asked.get("verdict"), cp.REFUSED)
            self.assertEqual(channel._approvals, {})

    def test_a_fresh_drift_card_for_a_conflicting_pr_does_not_offer_approve(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.drift = dr.DriftLedger(Path(tmp) / "drift.json", clock=lambda: 1000.0)
            view = {"number": PR, "title": "Home coordinator (#1019)",
                    "author": {"login": "Reasonix"}, "state": "OPEN",
                    "headRefOid": HEAD, "headRefName": "reasonix/1019-topic-overview",
                    "files": [{"path": "docs/ROLES.md"}], "mergeable": "CONFLICTING"}
            channel._gh_client = SimpleNamespace(pr_view=lambda repo, number: dict(view))
            dr.append_inbox(
                str(channel.drift.path), "merge_gate_refused", "gh pr merge 1024",
                data={"repo": REPO, "branch": "reasonix/1019-topic-overview",
                      "head": HEAD, "number": PR,
                      "title": "Home coordinator (#1019)", "author": "Reasonix",
                      "files": ["docs/ROLES.md"]})
            posted = run(channel._approvals_tick(now=1001.0))
            self.assertEqual(posted, 1)
            card = self.cards_for_pr(channel)[0]
            self.assertTrue(card.request.conflict)
            labels = [b["text"] for row in ac.keyboard(card.request) for b in row
                      if "text" in b]
            self.assertNotIn(ac.APPROVE_LABEL, labels)
            asked = {}
            run(channel.handle_control_press(
                cp.Press(user_id=ADMIN_ID, data=ac.callback_data(card.request), at=1002.0),
                observed=asked))
            self.assertEqual(asked.get("verdict"), cp.REFUSED)
            self.assertEqual(channel._approvals, {})

    def test_a_fresh_drift_pr_card_waits_for_known_mergeability(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.drift = dr.DriftLedger(Path(tmp) / "drift.json", clock=lambda: 1000.0)
            state = {"mergeable": "UNKNOWN"}

            def view(repo, number):
                return {"number": PR, "title": "Home coordinator (#1019)",
                        "author": {"login": "Reasonix"}, "state": "OPEN",
                        "headRefOid": HEAD, "headRefName": "reasonix/1019-topic-overview",
                        "files": [{"path": "docs/ROLES.md"}],
                        "mergeable": state["mergeable"]}

            channel._gh_client = SimpleNamespace(pr_view=view)
            dr.append_inbox(
                str(channel.drift.path), "merge_gate_refused", "gh pr merge 1024",
                data={"repo": REPO, "branch": "reasonix/1019-topic-overview",
                      "head": HEAD, "number": PR,
                      "title": "Home coordinator (#1019)", "author": "Reasonix",
                      "files": ["docs/ROLES.md"]})
            # Fail closed: no approvable card while GitHub says UNKNOWN.
            self.assertEqual(run(channel._approvals_tick(now=1001.0)), 0)
            self.assertEqual(self.cards_for_pr(channel), [])
            # Once known conflicting, the same row posts the conflict card.
            state["mergeable"] = "CONFLICTING"
            self.assertEqual(run(channel._approvals_tick(now=1061.0)), 1)
            card = self.cards_for_pr(channel)[0]
            self.assertTrue(card.request.conflict)

    def test_mergeability_read_is_bound_to_the_requested_head_and_open_state(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            state = {"view": {"headRefOid": NEW, "state": "OPEN",
                              "mergeable": "MERGEABLE"}}
            channel._gh_client = SimpleNamespace(
                pr_view=lambda repo, number: dict(state["view"]))
            # A view for another head says nothing about HEAD.
            self.assertEqual(
                run(channel._approval_mergeable_for(REPO, PR, HEAD, now=1000.0)), "")
            self.assertEqual(
                run(channel._approval_mergeable_for(REPO, PR, NEW, now=1000.0)),
                "MERGEABLE")
            state["view"] = {"headRefOid": NEW, "state": "MERGED",
                             "mergeable": "MERGEABLE"}
            channel._approval_mergeable_cache.clear()
            self.assertEqual(
                run(channel._approval_mergeable_for(REPO, PR, NEW, now=1001.0)), "")

    def test_a_cached_mergeable_read_cannot_clear_a_watcher_set_conflict(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.drift = dr.DriftLedger(Path(tmp) / "drift.json", clock=lambda: 1000.0)
            mergeable = {"state": "MERGEABLE"}

            def view(repo, number):
                return {"number": PR, "title": "Home coordinator (#1019)",
                        "author": {"login": "Reasonix"}, "state": "OPEN",
                        "headRefOid": HEAD, "headRefName": "reasonix/1019-topic-overview",
                        "files": [{"path": "docs/ROLES.md"}],
                        "mergeable": mergeable["state"]}

            channel._gh_client = SimpleNamespace(pr_view=view)
            dr.append_inbox(
                str(channel.drift.path), "merge_gate_refused", "gh pr merge 1024",
                data={"repo": REPO, "branch": "reasonix/1019-topic-overview",
                      "head": HEAD, "number": PR,
                      "title": "Home coordinator (#1019)", "author": "Reasonix",
                      "files": ["docs/ROLES.md"]})
            self.assertEqual(run(channel._approvals_tick(now=1000.0)), 1)
            card = self.cards_for_pr(channel)[0]
            self.assertFalse(card.request.conflict)
            watcher, project = self.watcher(tmp, channel,
                                            [pr_row(mergeable="MERGEABLE")])
            self.poll(watcher, project, [pr_row(mergeable="CONFLICTING")])
            self.assertTrue(card.request.conflict)
            # GitHub now reports CONFLICTING, but the tick's cache still holds MERGEABLE.
            mergeable["state"] = "CONFLICTING"
            run(channel._approvals_tick(now=1010.0))
            self.assertTrue(card.request.conflict)
            labels = [b["text"] for row in ac.keyboard(card.request) for b in row
                      if "text" in b]
            self.assertNotIn(ac.APPROVE_LABEL, labels)
            asked = {}
            run(channel.handle_control_press(
                cp.Press(user_id=ADMIN_ID, data=ac.callback_data(card.request), at=1011.0),
                observed=asked))
            self.assertEqual(asked.get("verdict"), cp.REFUSED)
            self.assertEqual(channel._approvals, {})

    def test_a_cached_view_mergeable_cannot_clear_a_conflict_on_a_fresh_check(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            state = {"mergeable": "MERGEABLE"}

            def view(repo, number):
                return {"number": PR, "title": "Home coordinator (#1019)",
                        "author": {"login": "Reasonix"}, "state": "OPEN",
                        "headRefOid": HEAD, "headRefName": "reasonix/1019-topic-overview",
                        "files": [{"path": "docs/ROLES.md"}],
                        "mergeable": state["mergeable"]}

            channel._gh_client = SimpleNamespace(pr_view=view)
            run(channel._approval_check_pr(REPO, PR, place=(GROUP, TOPIC), now=1000.0))
            card = self.cards_for_pr(channel)[0]
            self.assertFalse(card.request.conflict)
            watcher, project = self.watcher(tmp, channel,
                                            [pr_row(mergeable="CONFLICTING")])
            self.poll(watcher, project, [pr_row(mergeable="CONFLICTING")])
            self.assertTrue(card.request.conflict)
            state["mergeable"] = "CONFLICTING"
            run(channel._approval_check_pr(REPO, PR, place=(GROUP, TOPIC), now=1010.0))
            self.assertTrue(card.request.conflict)
            # A fresh, uncached MERGEABLE may clear it (the conflict-card cache is bypassed).
            state["mergeable"] = "MERGEABLE"
            run(channel._approval_check_pr(REPO, PR, place=(GROUP, TOPIC), now=1015.0))
            self.assertFalse(card.request.conflict)

    def test_post_card_needs_a_fresh_mergeable_flag_to_clear_a_conflict(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            data = dict(repo=REPO, head=HEAD, branch="reasonix/1019-topic-overview",
                        number=PR, title="Home coordinator (#1019)", author="Reasonix",
                        files=("docs/ROLES.md",))
            card = run(channel._post_approval_card(ac.Request(**data, conflict=True),
                                                   now=1000.0))
            self.assertTrue(card.request.conflict)
            # A cached MERGEABLE (not fresh) cannot clear the conflict.
            run(channel._post_approval_card(ac.Request(**data), now=1001.0,
                                            mergeable="MERGEABLE", mergeable_fresh=False))
            self.assertTrue(card.request.conflict)
            # Only a fresh uncached MERGEABLE may.
            run(channel._post_approval_card(ac.Request(**data), now=1002.0,
                                            mergeable="MERGEABLE", mergeable_fresh=True))
            self.assertFalse(card.request.conflict)

    def test_topic_for_text_fallback_is_repo_scoped_for_the_conflict_wake(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.state_link.topic_for_refs = lambda refs, repo=None, **kw: None
            seen = []

            def finder(text, repo=None):
                seen.append((text, repo))
                return (GROUP, TOPIC) if repo == REPO else None

            channel.topic_for_text = finder
            watcher, project = self.watcher(tmp, channel,
                                            [pr_row(mergeable="CONFLICTING")])
            self.poll(watcher, project, [pr_row(mergeable="CONFLICTING")])
            self.assertTrue(seen)
            self.assertEqual({repo for _text, repo in seen}, {REPO})
            self.assertEqual([text for text, _repo in seen], [f"{REPO}#{PR}"] * len(seen))
            self.assertEqual(len(channel._wakes), 1)

    def test_a_merged_pr_fetched_without_a_view_is_not_a_conflict_wake(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            merged = PRView(number=PR, title="Home coordinator", body="Closes #1019",
                            author="Reasonix", state="MERGED",
                            head_ref="reasonix/1019-topic-overview", head=HEAD,
                            files=("docs/ROLES.md",), mergeable="CONFLICTING",
                            url=f"https://github.com/{REPO}/pull/{PR}")
            channel._gh_client = SimpleNamespace(pr_view=lambda repo, number: merged)
            woke = run(channel._conflict_wake_check(REPO, PR, view=None, now=1000.0))
            self.assertFalse(woke)
            self.assertEqual(channel._wakes, [])

    def test_a_conflict_card_is_not_listed_as_a_live_approval(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            watcher, project = self.watcher(tmp, channel,
                                            [pr_row(mergeable="CONFLICTING")])
            self.poll(watcher, project, [pr_row(mergeable="CONFLICTING")])
            lines = channel._approval_waiting_lines(now=1000.0)
            self.assertEqual(len(lines), 1)
            self.assertIn("conflict card", lines[0])
            self.assertNotIn("live card", lines[0])


    def test_a_peer_topic_coordinator_gets_the_wake_queued_for_its_own_beat(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.config.peer_roles = {"Antigravity": "coordinator"}
            channel._wakes = []
            queued = []

            async def queue(target, text, chat_id, thread_id, **kwargs):
                queued.append((target, text, chat_id, thread_id, kwargs))
                return True

            channel._queue_transport_event = queue
            watcher, project = self.watcher(tmp, channel,
                                            [pr_row(mergeable="CONFLICTING")])
            self.poll(watcher, project, [pr_row(mergeable="CONFLICTING")])
            self.assertEqual(len(queued), 1)
            target, text, chat_id, thread_id, _kwargs = queued[0]
            self.assertEqual(target, "Antigravity")
            self.assertEqual((chat_id, thread_id), (GROUP, TOPIC))
            self.assertIn(f"{REPO}#{PR}", text)
            self.assertIn(HEAD, text)
            self.assertEqual(channel._wakes, [])
            self.poll(watcher, project, [pr_row(mergeable="CONFLICTING")])
            self.assertEqual(len(queued), 1)

    def test_the_wake_runs_one_coordinator_turn_in_the_linked_topic(self):
        with TemporaryDirectory() as tmp:
            adapter = Recording("on it")
            channel = self.channel(tmp, adapter=adapter)
            watcher, project = self.watcher(tmp, channel,
                                            [pr_row(mergeable="CONFLICTING")])
            self.poll(watcher, project, [pr_row(mergeable="CONFLICTING")])
            self.assertEqual(len(adapter.prompts), 1, adapter.prompts)
            prompt = adapter.prompts[0]
            self.assertIn(f"Conflicting PR: {REPO}#{PR}", prompt)
            self.assertIn(HEAD, prompt)
            self.assertIn("developer", prompt.lower())
            self.assertIn("reviewers", prompt.lower())
            self.assertIn("new head", prompt.lower())
            # The same head on the next poll starts no second turn.
            self.poll(watcher, project, [pr_row(mergeable="CONFLICTING")])
            self.assertEqual(len(adapter.prompts), 1, adapter.prompts)


    def test_a_card_becoming_conflicting_cancels_a_pending_undo_and_refuses(self):
        from swarmly.telegram.channel import ControlRefused
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            watcher, project = self.watcher(tmp, channel,
                                            [pr_row(mergeable="MERGEABLE")])
            self.poll(watcher, project, [pr_row(mergeable="MERGEABLE")])
            card = self.cards_for_pr(channel)[0]
            asked = {}
            run(channel.handle_control_press(
                cp.Press(user_id=ADMIN_ID, data=ac.callback_data(card.request), at=1000.0),
                observed=asked))
            self.assertNotEqual(asked.get("verdict"), cp.REFUSED)
            self.assertIsNotNone(channel._approval_pending(card))
            self.assertEqual(channel._approvals, {})

            # The PR becomes conflicting before the 15s Undo window ends.
            self.poll(watcher, project, [pr_row(mergeable="CONFLICTING")])
            self.assertTrue(card.request.conflict)
            self.assertIsNone(channel._approval_pending(card))
            labels = [b["text"] for row in ac.keyboard(card.request) for b in row
                      if "text" in b]
            self.assertNotIn(ac.APPROVE_LABEL, labels)
            self.assertNotIn(ac.UNDO_LABEL, labels)
            wakes = list(channel._wakes)               # the one conflict wake
            run(channel._approvals_tick(now=1020.0))
            self.assertEqual(channel._approvals, {})   # the window passed, nothing recorded
            self.assertEqual(channel._wakes, wakes)

            # Direct entry points also refuse a conflicting head.
            with self.assertRaises(ControlRefused):
                run(channel._start_approval_card(card.key))
            card.extra["approve_pending"] = {"at": 1000.0, "apply_at": 1001.0,
                                             "head": HEAD.lower(), "by": str(ADMIN_ID)}
            edits = len(channel.bot.edits)
            reply = run(channel._apply_pending_approval(card.key, now=1030.0))
            self.assertIn("conflict", reply.lower())
            self.assertEqual(len(channel.bot.edits), edits)   # no "did not take effect" edit
            self.assertIsNone(channel._approval_pending(card))
            self.assertEqual(channel._approvals, {})


class ConflictCardUnitTests(unittest.TestCase):
    def request(self, **kw):
        data = dict(repo=REPO, head=HEAD, branch="reasonix/1019-topic-overview",
                    number=PR, title="Home coordinator: routeable topic overview (#1019)",
                    author="Reasonix", files=("docs/ROLES.md",), conflict=True)
        data.update(kw)
        return ac.Request(**data)

    def test_conflict_card_text_buttons_live_and_round_trip(self):
        req = self.request()
        text = ac.render(req)
        self.assertIn("conflict", text.lower())
        self.assertIn("Approve is not offered", text)
        self.assertNotIn("Approval needed", text)
        self.assertNotIn("Approve asks", text)
        labels = [b["text"] for row in ac.keyboard(req) for b in row if "text" in b]
        self.assertNotIn(ac.APPROVE_LABEL, labels)
        self.assertIn(ac.DISMISS_LABEL, labels)
        self.assertTrue(ac.request_from_dict(ac.request_to_dict(req)).conflict)
        again = ac.card_from_dict(ac.card_to_dict(ac.Card(request=req)))
        self.assertTrue(again.request.conflict)
        channel = make_channel(make_config())
        self.assertFalse(channel._approval_card_live(ac.Card(request=req)))

    def test_a_conflict_card_without_a_deliverable_button_posts_no_approve_line(self):
        req = self.request()
        channel = make_channel(make_config())
        channel.bot = None
        run(channel._post_approval_card(req))
        fallback = channel._test_sender.sent[-1]["text"]
        self.assertIn("no approval is needed", fallback.lower())
        self.assertNotIn("/approve ", fallback)
        self.assertEqual(channel.pending_approvals_summary(), [])

    def test_a_pr_view_object_marks_the_card_conflicting_and_the_fetch_path_wakes(self):
        with TemporaryDirectory() as tmp:
            channel = ConflictCase().channel(tmp)
            view = PRView(number=PR, title="Home coordinator: routeable topic overview (#1019)",
                          body="Closes #1019", author="Reasonix", state="OPEN",
                          head_ref="reasonix/1019-topic-overview", head=HEAD,
                          files=("docs/ROLES.md",), mergeable="CONFLICTING",
                          url=f"https://github.com/{REPO}/pull/{PR}")
            channel._gh_client = SimpleNamespace(pr_view=lambda repo, number: view)
            card = run(channel._approval_check_pr(REPO, PR, place=(GROUP, TOPIC),
                                                 now=1000.0))
            self.assertIsNotNone(card)
            self.assertTrue(card.request.conflict)
            labels = [b[0] for b in flat(channel.bot.sent[-1]["reply_markup"])]
            self.assertNotIn(ac.APPROVE_LABEL, labels)
            woke = run(channel._conflict_wake_check(REPO, PR, view=None, now=1000.0))
            self.assertTrue(woke)
            self.assertEqual(len(channel._wakes), 1)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
