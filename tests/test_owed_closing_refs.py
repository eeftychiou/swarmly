"""W4 (#631) worked example: the W1 closing-keyword rule, pinned without the telegram extra.

``tests/test_owed_merge_closes.py`` covers the whole settlement path, but it imports
``tests.test_telegram_channel`` and therefore needs the ``telegram`` extra at collection. A
stacked slice's red-at-the-landed-base proof must run on a host without that extra, so the
parser rule itself lives here too: a merged PR closes only what its body names with a closing
keyword, and ``Part of #620`` closes nothing.
"""

from __future__ import annotations

import unittest

from swarmly.telegram.owed import closing_refs


class TestPartOfIsNotAClosingKeyword(unittest.TestCase):

    def test_part_of_and_bare_mentions_close_nothing(self):
        self.assertEqual(
            closing_refs("Part of #620. Follows #618 and closes nothing."), [])
        self.assertEqual(closing_refs(""), [])
        self.assertEqual(closing_refs(None), [])

    def test_a_closing_keyword_names_the_item(self):
        self.assertEqual(closing_refs("Closes #610. Fixes #11"), ["#610", "#11"])


if __name__ == "__main__":
    unittest.main()
