"""The owed-row probe the repo CI poll asks before it baselines a head (#655).

The repo poll wakes nobody for a head it first sees terminal, so a restart does not replay old
results. An open owed row on that head is the exception: the result is the news the waiting bot
asked for, and the row's own discussion is where the wake goes.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from swarmly.telegram import owed as ow
from tests.test_telegram_channel import GROUP, make_channel, make_config

TOPIC = 9400
REPO = "example-org/webapp"
BOT = "Hermes"


def channel_with_table(*, members=None):
    project = {"repo": REPO, "topics": [TOPIC]}
    if members is not None:
        project["members"] = members
    channel = make_channel(make_config(projects={"app": project}))
    channel.bot = object()
    directory = TemporaryDirectory()
    store = ow.OwedStore(BOT, state_dir=Path(directory.name), clock=lambda: 1000.0)
    channel.owed_store = lambda: store
    channel._test_table = (directory, store)
    channel.topics.remember(GROUP, TOPIC, "app")
    return channel


def ci_row(topic, **fields):
    fields.setdefault("kind", "ci")
    fields.setdefault("item", "#654")
    fields.setdefault("debtor", BOT)
    fields.setdefault("owes", "a CI result on 1468e2a")
    fields.setdefault("head", "1468e2a")
    return ow.Row(topic=topic, **fields)


class OwedHeadWakeTests(unittest.TestCase):
    def channel(self, **kw):
        channel = channel_with_table(**kw)
        self.addCleanup(channel._test_table[0].cleanup)
        return channel

    def test_the_table_decides_whether_a_terminal_head_wakes(self):
        channel = self.channel()
        # The probe the repo CI poll asks; without it nothing can be an exception.
        self.assertTrue(callable(getattr(channel, "owed_head_wake", None)))
        token = channel.topics.context(GROUP, TOPIC)
        default = (GROUP, None)
        self.assertIsNone(channel.owed_head_wake(REPO, 654, "1468e2a91d9d5", default))

        row = ci_row(token)
        channel._test_table[1].save_all([row])
        # The row's short head matches the full sha the poll reports, and the wake goes to the
        # row's own discussion.
        self.assertEqual(channel.owed_head_wake(REPO, 654, "1468e2a91d9d5", default),
                         (GROUP, TOPIC))
        # A different head, issue or repo is not this row.
        self.assertIsNone(channel.owed_head_wake(REPO, 654, "ffffffffffff", default))
        self.assertIsNone(channel.owed_head_wake(REPO, 655, "1468e2a91d9d5", default))
        self.assertIsNone(channel.owed_head_wake("other-org/repo", 654, "1468e2a91d9d5",
                                                 default))
        # A row whose token this transport cannot place wakes in the default discussion.
        stray = ci_row("tg-999999", item="#655")
        channel._test_table[1].save_all([stray])
        self.assertEqual(channel.owed_head_wake(REPO, 655, "1468e2a91d9d5", default), default)
        # A closed row is not news.
        closed = ci_row(token, item="#656")
        closed.state = ow.CLOSED
        channel._test_table[1].save_all([closed])
        self.assertIsNone(channel.owed_head_wake(REPO, 656, "1468e2a91d9d5", default))

    def test_a_matching_non_ci_row_keeps_the_baseline(self):
        """#655 review: a verdict row names the same head but waits on a reviewer, not CI.

        A merge row is the same: it opens only once CI is already green, so a first-seen green
        on it is exactly the replay the baseline exists to swallow.
        """
        channel = self.channel()
        token = channel.topics.context(GROUP, TOPIC)
        default = (GROUP, None)
        for kind, item in (("verdict", "#657"), ("merge", "#658"), ("fix", "#659")):
            row = ci_row(token, item=item, kind=kind, owes=f"a {kind} on 1468e2a")
            channel._test_table[1].save_all([row])
            self.assertIsNone(
                channel.owed_head_wake(REPO, int(item[1:]), "1468e2a91d9d5", default), kind)
        # A ``ci`` row on the same head still wakes: the filter must not drop the debt.
        channel._test_table[1].save_all([ci_row(token, item="#660")])
        self.assertEqual(channel.owed_head_wake(REPO, 660, "1468e2a91d9d5", default),
                         (GROUP, TOPIC))


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
