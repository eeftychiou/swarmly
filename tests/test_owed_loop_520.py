"""The 29 Nov showcase loop (#520): the work was merged at 20:26Z, and the bots went on
reminding each other about it until the admin stopped them.

Four things kept it going, one test class each:

1. a WAIT row's ``#N`` named no repo, so with two projects nothing could close it;
2. each new head opened another merge row for the same PR, each with its own timer;
3. the silent-end fallback had no notice prefix, so a peer answered it;
4. reminder turns did not count toward the loop brake, and "not acting, it is stale" reset it.
"""

import unittest
from types import SimpleNamespace

from swarmly.telegram.channel import (_NO_PROGRESS, AgentChannel, is_notice_prose,
                                      machine_prose)
from swarmly.telegram.owed import Row
from swarmly.telegram.wait_line import WaitError, extract_waits, parse_line, row_repo
from tests.aio import run
from tests.test_telegram_channel import event, make_channel, make_config

REPOS = ("eeftychiou/swarmly", "eeftychiou/swarmly-showcase")


class TestAWaitRowNamesItsRepo(unittest.TestCase):

    def test_two_repos_refuse_a_bare_number(self):
        with self.assertRaises(WaitError) as caught:
            parse_line("WAIT merge #15 head 010df70 from Reasonix", topic="tg-1", repos=REPOS)
        self.assertIn("owner/name#15", str(caught.exception))

    def test_an_owner_name_item_records_its_repo(self):
        row = parse_line("WAIT merge eeftychiou/swarmly-showcase#15 head 010df70 from Reasonix",
                         topic="tg-1", repos=REPOS)
        self.assertEqual((row.item, row_repo(row)), ("#15", "eeftychiou/swarmly-showcase"))
        self.assertEqual(row.owes, "a merge")

    def test_the_topics_repo_resolves_a_bare_number(self):
        row = parse_line("WAIT review #15 head 010df70 from Codex", topic="tg-1",
                         repo="eeftychiou/swarmly-showcase", repos=REPOS)
        self.assertEqual(row_repo(row), "eeftychiou/swarmly-showcase")

    def test_one_repo_needs_no_name_and_is_still_recorded(self):
        row = parse_line("WAIT merge #15 head 010df70 from Reasonix", repos=REPOS[:1])
        self.assertEqual(row_repo(row), "eeftychiou/swarmly")

    def test_a_repo_outside_the_swarm_is_refused(self):
        with self.assertRaises(WaitError):
            parse_line("WAIT merge other/repo#15 head 010df70 from Reasonix", repos=REPOS)

    def test_a_row_with_no_item_is_not_refused(self):
        row = parse_line("WAIT answer on the Drive credentials from admin", repos=REPOS)
        self.assertEqual(row_repo(row), "")

    def test_the_refusal_is_said_back_and_the_line_removed(self):
        body, rows, reasons = extract_waits("Done.\nWAIT merge #15 head 010df70 from Reasonix",
                                            topic="tg-1", repos=REPOS)
        self.assertEqual((body, rows), ("Done.", []))
        self.assertIn("names no repository", reasons[0])

    def test_the_owed_check_reads_the_recorded_repo(self):
        row = parse_line("WAIT merge eeftychiou/swarmly-showcase#15 head 010df70 from Reasonix",
                         topic="tg-1", repos=REPOS)
        # Nothing else is consulted: the row says where its item is.
        self.assertEqual(AgentChannel._owed_row_repo(SimpleNamespace(), row),
                         "eeftychiou/swarmly-showcase")


class FakeStore:
    def __init__(self, rows):
        self.rows = rows

    def open_rows(self):
        return [row for row in self.rows if row.is_open]


def merge_row(head, debtor="Reasonix", item="#15", topic="tg-1"):
    return Row(kind="merge", item=item, debtor=debtor, owes="a merge", head=head, topic=topic)


class TestANewHeadSupersedesTheOldOne(unittest.TestCase):

    def test_the_older_heads_rows_close(self):
        old = [merge_row("010df70"), merge_row("122b5b0", debtor="Antigravity")]
        new = merge_row("4c3df7e")
        closed = AgentChannel._superseded_by(FakeStore(old), [new])
        self.assertEqual([row.head for row in closed], ["010df70", "122b5b0"])
        self.assertTrue(all(row.closed_by == "superseded by head 4c3df7e" for row in closed))

    def test_another_item_kind_or_topic_stays_open(self):
        kept = [merge_row("010df70", item="#16"), merge_row("010df70", topic="tg-2"),
                Row(kind="verdict", item="#15", debtor="Codex", owes="a review verdict",
                    head="010df70", topic="tg-1")]
        self.assertEqual(AgentChannel._superseded_by(FakeStore(kept),
                                                        [merge_row("4c3df7e")]), [])

    def test_the_same_head_again_is_the_same_row(self):
        self.assertEqual(AgentChannel._superseded_by(FakeStore([merge_row("4c3df7e")]),
                                                        [merge_row("4c3df7e")]), [])


class TestTheSilentEndNoticeIsANotice(unittest.TestCase):

    def test_both_spellings_are_machine_traffic(self):
        for text in ("[Claudebot] ⚠️ Claudebot finished the turn without a reply; the request "
                     "was not answered.",
                     "[Claudebot] Claudebot finished the turn without a reply; the request was "
                     "not answered."):                        # a peer on 0.13.1 or older
            self.assertTrue(is_notice_prose(machine_prose(text)), text)

    def test_a_peer_takes_no_turn_on_it(self):
        channel = make_channel()
        reply = run(channel.handle_event(event(
            "[Claudebot] Claudebot finished the turn without a reply; the request was not "
            "answered.", replies_to_bot=True, thread_id=72888, message_id=73764)))
        self.assertIsNone(reply)

    def test_prose_that_quotes_it_is_not_a_notice(self):
        self.assertFalse(is_notice_prose("Why did you say Claudebot finished the turn without "
                                         "a reply; the request was not answered.?"))


class TestTheLoopBrakeCountsReminders(unittest.TestCase):

    def test_stale_row_replies_are_not_progress(self):
        for text in ("@Claude_obot: Not acting — #5 is CLOSED via merged PR #16 (ec9326d); "
                     "this bus entry is stale.",
                     "#10 is already merged, no action needed."):
            self.assertTrue(_NO_PROGRESS.search(text), text)
        for text in ("PR #16 merged at ec9326d.", "Review: PASS on #15 at 4c3df7e."):
            self.assertFalse(_NO_PROGRESS.search(text), text)

    def test_a_stale_reply_does_not_reset_the_count(self):
        channel = make_channel()
        key = (event("x").chat_id, 72888)
        channel._peer_turns[key] = 5
        channel._note_progress(event("Not acting — #5 is CLOSED via merged PR #16 (ec9326d); "
                                     "this bus entry is stale.", thread_id=72888))
        self.assertEqual(channel._peer_turns[key], 5)
        channel._note_progress(event("Merged #16 at ec9326d.", thread_id=72888))
        self.assertNotIn(key, channel._peer_turns)

    def test_an_owed_reminder_is_braked_like_a_peer(self):
        channel = make_channel(make_config(limits={"max_peer_turns_per_topic": 2}))
        reminder = event("Antigravity owes progress on #9. This is the reminder.",
                         is_bot=False, thread_id=72888)
        reminder.self_task = True
        key = (reminder.chat_id, 72888)
        channel._peer_turns[key] = 2
        self.assertFalse(channel._peer_turns_capped(reminder), "an ordinary own brief")
        reminder.__dict__["owed_turn"] = True
        self.assertTrue(channel._peer_turns_capped(reminder))

    def test_the_owed_wrapper_marks_the_brief(self):
        channel = make_channel()
        seen = []
        channel._run_own_task = lambda *args: seen.append(
            getattr(channel, "_next_own_task_owed", False))
        channel._run_owed_task("Reasonix still owes a merge on #13", 1, 72888, "showcase")
        self.assertEqual(seen, [True])
        self.assertFalse(channel._next_own_task_owed)


if __name__ == "__main__":
    unittest.main()
