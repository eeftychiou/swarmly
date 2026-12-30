"""Work items and links (topic registry, phase 5)."""

import asyncio
import unittest
from types import SimpleNamespace

from swarmly.state import keys as K
from swarmly.state.links import AssignLine, LinkLine, PhaseLine, parse_lines, parse_ref
from swarmly.state.records import Topic
from swarmly.state.store import MemoryLog, MemoryStore
from swarmly.telegram.registry_ops import RegistryOps
from tests.test_registry_shadow import HOME, Clock, channel_for, seen


class ParseRefTests(unittest.TestCase):
    def test_each_provider(self):
        cases = {
            "#12": ("github", "issue", "https://github.com/o/r/issues/12", "#12"),
            "x/y#7": ("github", "issue", "https://github.com/x/y/issues/7", "#7"),
            "https://github.com/o/r/pull/256": ("github", "pr",
                                               "https://github.com/o/r/pull/256", "#256"),
            "https://github.com/o/r/issues/3.": ("github", "issue",
                                                "https://github.com/o/r/issues/3", "#3"),
            "https://gitlab.com/g/p/-/merge_requests/9": ("gitlab", "pr",
                                                         "https://gitlab.com/g/p/-/merge_requests/9",
                                                         "!9"),
            "https://drive.google.com/drive/folders/abc": ("gdrive", "folder",
                                                          "https://drive.google.com/drive/folders/abc",
                                                          ""),
            "https://docs.google.com/document/d/x": ("gdrive", "doc",
                                                    "https://docs.google.com/document/d/x", ""),
            "https://example.org/spec.pdf": ("cloud", "doc", "https://example.org/spec.pdf", ""),
            "T-10134-1": ("topic", "task", "T-10134-1", ""),
            "C:\\data\\run1\\": ("local", "folder", "C:\\data\\run1\\", ""),
            "./notes.md": ("local", "file", "./notes.md", ""),
        }
        for text, want in cases.items():
            ref = parse_ref(text, repo="o/r")
            self.assertEqual((ref.provider, ref.kind, ref.ref, ref.title), want, text)
        self.assertIsNone(parse_ref("#12"))                  # no repo to resolve it
        self.assertIsNone(parse_ref("hello"))

    def test_lines(self):
        text = ("Plan for the round.\nLINK: #256 as work — dashboard slice 2\n"
                "ASSIGN: @DeepSeek #256 as developer\nPHASE: L1 review\n"
                "LINK: https://docs.google.com/document/d/x as reference\n"
                "PHASE: L1 dreaming\nLINK: #9 as nonsense")
        self.assertEqual(parse_lines(text), [
            LinkLine("#256", "work", "dashboard slice 2"),
            AssignLine("DeepSeek", "#256", "developer"),
            PhaseLine("L1", "review"),
            LinkLine("https://docs.google.com/document/d/x", "reference", ""),
        ])


class ProseIsNotALineTests(unittest.TestCase):
    def test_prose_and_code_blocks(self):
        self.assertEqual(parse_lines("Link: https://docs.google.com/document/d/abc"), [])
        self.assertEqual(parse_lines("Phase: design review"), [])
        self.assertEqual(parse_lines("LINK: #12\n- fixed the login"), [LinkLine("#12")])
        self.assertEqual(parse_lines("Example:\n```\nLINK: #99\nPHASE: #99 qa\n```\nLINK: #5"),
                         [LinkLine("#5")])

    def test_malformed_and_unknown_control_lines_are_reported(self):
        from swarmly.state import links as links_mod
        parser = getattr(links_mod, "parse_lines_with_refusals", None)
        self.assertIsNotNone(parser, "swarmly.state.links lacks parse_lines_with_refusals")
        text = ("Plan for the round.\nLINK: #256 as work — slice\n"
                "ASSIGN: @DeepSeek #256 as developer\nPHASE: L1 dreaming\n"
                "LINK: #9 as nonsense\nASSIGN: @DeepSeek #256\nPHASE: L1\nLINK:\n"
                "PHASE: L1 qa")
        lines, refused = parser(text)
        self.assertEqual(lines, [
            LinkLine("#256", "work", "slice"),
            AssignLine("DeepSeek", "#256", "developer"),
            PhaseLine("L1", "qa"),
        ])
        self.assertEqual([line for line, _ in refused], [
            "PHASE: L1 dreaming", "LINK: #9 as nonsense", "ASSIGN: @DeepSeek #256",
            "PHASE: L1", "LINK:",
        ])
        reasons = dict(refused)
        self.assertIn("unknown phase 'dreaming'", reasons["PHASE: L1 dreaming"])
        self.assertIn("unknown link role 'nonsense'", reasons["LINK: #9 as nonsense"])
        self.assertIn("malformed ASSIGN", reasons["ASSIGN: @DeepSeek #256"])
        self.assertIn("malformed PHASE", reasons["PHASE: L1"])
        self.assertIn("malformed LINK", reasons["LINK:"])

    def test_control_lines_in_a_code_block_are_not_reported(self):
        from swarmly.state import links as links_mod
        parser = getattr(links_mod, "parse_lines_with_refusals", None)
        self.assertIsNotNone(parser, "swarmly.state.links lacks parse_lines_with_refusals")
        lines, refused = parser(
            "Example:\n```\nPHASE: L1 dreaming\nLINK:\nASSIGN: @x #1\n```\nLINK: #5")
        self.assertEqual(lines, [LinkLine("#5")])
        self.assertEqual(refused, [])


class RegistryOpsTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.shared = MemoryLog(clock=self.clock)
        self.store = MemoryStore("Claudebot", self.shared, clock=self.clock)
        asyncio.run(self.store.start())
        asyncio.run(self.store.claim_lease(10 ** 6))
        asyncio.run(self.store.write(K.agent("Claudebot", "profile"), {"x": 1}))
        deepseek = MemoryStore("DeepSeek", self.shared, clock=self.clock)
        asyncio.run(deepseek.start())
        asyncio.run(deepseek.write(K.agent("DeepSeek", "profile"), {
            "alias": "DeepSeek", "handle": "@d", "runtime": "reasonix",
            "default_model": "deepseek-flash", "default_effort": "low"}))
        asyncio.run(self.store.refresh())
        self.ops = RegistryOps(self.store, home=HOME, repo="o/r", clock=self.clock)

    def approve(self, *numbers):
        from swarmly.state import approvals as approvals_mod
        for number in numbers:
            asyncio.run(approvals_mod.record_approval(
                self.store, "o/r", number, by="admin:1"))

    def test_a_round_of_lines(self):
        self.approve(237, 256)
        topic = self.ops.topic(10134, "Stability round")
        done = self.ops.apply(topic, parse_lines(
            "LINK: #237 as tracking\nLINK: https://github.com/o/r/pull/256\n"
            "ASSIGN: @DeepSeek #256 as developer\nPHASE: #256 review"), "claudebot")
        self.assertEqual(len(done), 4, done)
        tracking, work = topic.links
        self.assertEqual((tracking.role, tracking.status), ("tracking", None))
        self.assertEqual((work.id, work.kind, work.status, work.phase), ("L2", "pr", "open",
                                                                        "review"))
        self.assertEqual([(a.agent, a.role) for a in work.assignees], [("DeepSeek", "developer")])
        binding = topic.agents["DeepSeek"]
        self.assertEqual((binding.role, binding.runtime, binding.model, binding.effort),
                         ("developer", "reasonix", "deepseek-flash", "low"))
        self.assertEqual([c.field for c in topic.history], ["assignees", "role", "phase"])
        self.assertTrue(asyncio.run(self.ops.save(10134, topic)))
        again = Topic.from_dict(self.store.read("topic/10134"))
        self.assertEqual(again.link("L2").phase, "review")

    def test_done_closes_the_item_and_bad_lines_are_refused(self):
        self.approve(5)
        topic = self.ops.topic(7)
        self.ops.apply(topic, parse_lines("LINK: #5"), "claudebot")
        self.ops.apply(topic, [PhaseLine("L1", "done")], "claudebot")
        self.assertEqual(topic.link("L1").status, "closed")
        done = self.ops.apply(topic, [PhaseLine("#99", "qa"),
                                      AssignLine("DeepSeek", "L9", "qa-tester")], "claudebot")
        self.assertTrue(all(d.startswith("refused") for d in done), done)

    def test_a_legacy_link_becomes_explicit(self):
        self.approve(5)
        topic = self.ops.topic(7)
        topic.links.append(__import__("swarmly.state.records", fromlist=["Link"]).Link(
            id="L1", provider="github", kind="issue", ref="https://github.com/o/r/issues/5",
            role="reference", title="#5", added_by="legacy", added_at="t"))
        self.ops.apply(topic, parse_lines("LINK: #5 as work"), "claudebot")
        link = topic.link("L1")
        self.assertEqual((link.role, link.added_by, link.status), ("work", "claudebot", "open"))
        self.assertEqual(len(topic.links), 1)

    def test_the_coordinator_role_is_not_assigned(self):
        self.approve(5)
        topic = self.ops.topic(7)
        self.ops.apply(topic, parse_lines("LINK: #5"), "claudebot")
        done = self.ops.apply(topic, [AssignLine("DeepSeek", "L1", "coordinator")], "claudebot")
        self.assertTrue(done[0].startswith("refused"))
        self.assertIn("coordinator", done[0])

    def test_an_unknown_phase_is_refused_without_changing_the_link(self):
        self.approve(5)
        topic = self.ops.topic(7)
        self.ops.apply(topic, parse_lines("LINK: #5"), "claudebot")
        done = self.ops.apply(topic, [PhaseLine("L1", "dreaming")], "claudebot")
        self.assertTrue(done[0].startswith("refused"), done)
        self.assertIn("unknown phase", done[0])
        self.assertEqual(topic.link("L1").phase, "development")

    def test_unlink_keeps_the_coordinator(self):
        topic = self.ops.topic(7)
        self.ops.link_agent(topic, "DeepSeek", "admin")
        self.assertIn("DeepSeek", topic.agents)
        self.ops.unlink_agent(topic, "deepseek", "admin")
        self.assertNotIn("DeepSeek", topic.agents)
        self.ops.link_agent(topic, "Claudebot", "admin", role="coordinator")
        with self.assertRaises(ValueError):
            self.ops.unlink_agent(topic, "Claudebot", "admin")


class LinkFlowTests(unittest.TestCase):
    """Through the state link: the coordinator's reply, and the admin's commands."""

    def link(self, holder=True):
        from tests.test_state_link import FakeGroup, link_for
        from tests.test_state_store import Clock as StoreClock
        clock = StoreClock()
        group = FakeGroup(clock)
        link = link_for(group, "Claudebot", clock, coordinator=True)
        link.channel.config.projects = {"p": SimpleNamespace(repo="o/r")}
        link.channel.config.is_admin = lambda author: author == 1
        link.channel.config.identity.name = "Claude_obot"
        link.channel.config.peers = {"DeepSeek": "DeepSeek_dd_bot"}

        async def start():
            await link.store.start()
            if holder:
                await link.store.claim_lease(10 ** 6)
        asyncio.run(start())
        return link

    def approve(self, link, *numbers):
        async def go():
            for number in numbers:
                await link.approve_item("o/r", number, by="admin:1")
        asyncio.run(go())

    def test_the_coordinators_lines_are_recorded(self):
        link = self.link()
        self.approve(link, 12)

        async def go():
            link.note_reply(-100, 55, "Opening the round.\nLINK: #12\nPHASE: #12 research")
            await asyncio.gather(*list(link._tasks))
        asyncio.run(go())
        topic = Topic.from_dict(link.store.read("topic/55"))
        self.assertEqual((topic.links[0].title, topic.links[0].phase), ("#12", "research"))

    def test_a_bot_without_the_lease_writes_a_request(self):
        """#979: a coordinator without the lease leaves a request for the lease holder."""
        link = self.link(holder=False)

        async def go():
            link.note_reply(-100, 55, "LINK: #12")
            await asyncio.gather(*list(getattr(link, "_tasks", ())))

        asyncio.run(go())
        self.assertTrue(any(key.startswith("request/") for key in link.store.keys()),
                        "a coordinator without the lease wrote no request")

    @staticmethod
    def _record(link):
        link.channel.sent = []
        link.channel.briefs = []

        async def send(text, **kwargs):
            link.channel.sent.append((text, kwargs))

        link.channel.send = send
        link.channel._run_own_task = (
            lambda text, chat, thread, name: link.channel.briefs.append(text))

    def test_refused_coordinator_lines_are_logged_and_reported_back(self):
        link = self.link()
        self._record(link)

        async def go():
            link.note_reply(-100, 55,
                            "ASSIGN: @DeepSeek #700 as developer\nPHASE: #699 done\n"
                            "PHASE: #699 dreaming\nLINK: #9 as nonsense\n"
                            "ASSIGN: @DeepSeek #699")
            await asyncio.gather(*list(link._tasks))

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            asyncio.run(go())
        logs = "\n".join(record.getMessage() for record in captured.records)
        for line in ("ASSIGN: @DeepSeek #700 as developer", "PHASE: #699 done",
                     "PHASE: #699 dreaming", "LINK: #9 as nonsense",
                     "ASSIGN: @DeepSeek #699"):
            self.assertIn(line, logs)
        self.assertIn("#700 is not linked to this topic (LINK: it first)", logs)
        self.assertIn("#699 is not linked to this topic (LINK: it first)", logs)
        self.assertIn("unknown phase 'dreaming'", logs)
        self.assertIn("unknown link role 'nonsense'", logs)
        self.assertIn("malformed ASSIGN", logs)

        self.assertEqual(len(link.channel.sent), 1, link.channel.sent)
        notice, kwargs = link.channel.sent[0]
        self.assertIn("Registry refused", notice)
        for line in ("ASSIGN: @DeepSeek #700 as developer", "#700 is not linked to this topic",
                     "PHASE: #699 done", "PHASE: #699 dreaming", "LINK: #9 as nonsense"):
            self.assertIn(line, notice)
        self.assertEqual((kwargs.get("chat_id"), kwargs.get("thread_id")), (-100, 55))
        self.assertTrue(kwargs.get("notice"))
        self.assertTrue(kwargs.get("silent"))
        self.assertIs(kwargs.get("address_peers"), False)
        self.assertEqual(len(link.channel.briefs), 1)
        brief = link.channel.briefs[0]
        self.assertIn("[Transport notice]", brief)
        self.assertIn("#700 is not linked to this topic", brief)
        self.assertIn("PHASE: #699 dreaming", brief)
        self.assertIn("changed nothing", brief)
        data = link.store.read("topic/55") or {}
        self.assertEqual(data.get("links", []), [])

    def test_a_repeated_refusal_is_logged_every_time_but_reported_once(self):
        link = self.link()
        self._record(link)

        async def go():
            for _ in range(2):
                link.note_reply(-100, 55, "PHASE: #700 done")
                await asyncio.gather(*list(link._tasks))

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            asyncio.run(go())
        refused_logs = [r.getMessage() for r in captured.records
                        if "refused control line" in r.getMessage()]
        self.assertEqual(len(refused_logs), 2, refused_logs)
        self.assertEqual(len(link.channel.sent), 1)
        self.assertEqual(len(link.channel.briefs), 1)
        link.clock.t += link.REFUSAL_REPEAT_SECONDS

        async def again():
            link.note_reply(-100, 55, "PHASE: #700 done")
            await asyncio.gather(*list(link._tasks))

        with self.assertLogs("swarmly.telegram", level="WARNING"):
            asyncio.run(again())
        self.assertEqual(len(link.channel.sent), 2)
        self.assertEqual(len(link.channel.briefs), 2)

    def test_a_failed_notice_send_still_wakes_the_sender(self):
        link = self.link()
        briefs = []
        link.channel.briefs = briefs

        async def fail(*args, **kwargs):
            raise RuntimeError("telegram down")

        link.channel.send = fail
        link.channel._run_own_task = (
            lambda text, chat, thread, name: briefs.append(text))

        async def go():
            link.note_reply(-100, 55, "ASSIGN: @DeepSeek #700 as developer")
            await asyncio.gather(*list(link._tasks))

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            asyncio.run(go())
        logs = "\n".join(record.getMessage() for record in captured.records)
        self.assertIn("refused control line", logs)
        self.assertIn("could not post the refusal notice", logs)
        self.assertEqual(len(briefs), 1)
        self.assertIn("#700 is not linked to this topic", briefs[0])

    def test_a_failed_sender_wake_is_logged_and_the_notice_still_goes_out(self):
        link = self.link()
        self._record(link)

        def boom(*args, **kwargs):
            raise RuntimeError("no loop")

        link.channel._run_own_task = boom

        async def go():
            link.note_reply(-100, 55, "ASSIGN: @DeepSeek #700 as developer")
            await asyncio.gather(*list(link._tasks))

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            asyncio.run(go())
        logs = "\n".join(record.getMessage() for record in captured.records)
        self.assertIn("could not wake the sender", logs)
        self.assertEqual(len(link.channel.sent), 1)

    def test_a_channel_without_notice_hooks_still_logs_the_refusal(self):
        link = self.link(holder=True)
        self.assertFalse(hasattr(link.channel, "send"))
        self.assertFalse(hasattr(link.channel, "_run_own_task"))

        async def go():
            link.note_reply(-100, 55, "PHASE: #700 done")
            await asyncio.gather(*list(link._tasks))

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            asyncio.run(go())
        self.assertTrue(any("PHASE: #700 done" in record.getMessage()
                            and "#700 is not linked" in record.getMessage()
                            for record in captured.records), captured.output)

    def test_accepted_lines_are_recorded_without_a_refusal_notice(self):
        link = self.link()
        self._record(link)

        self.approve(link, 12)

        async def go():
            link.note_reply(-100, 55,
                            "LINK: #12\nASSIGN: @DeepSeek #12 as developer\n"
                            "PHASE: #12 research")
            await asyncio.gather(*list(link._tasks))

        asyncio.run(go())
        self.assertEqual(link.channel.sent, [])
        self.assertEqual(link.channel.briefs, [])
        topic = Topic.from_dict(link.store.read("topic/55"))
        self.assertEqual((topic.link("L1").title, topic.link("L1").phase), ("#12", "research"))
        self.assertEqual([(a.agent, a.role) for a in topic.link("L1").assignees],
                         [("DeepSeek", "developer")])

    def test_a_reply_with_only_a_malformed_line_is_still_reported(self):
        link = self.link()
        self._record(link)

        async def go():
            link.note_reply(-100, 55, "PHASE: #700 dreaming")
            await asyncio.gather(*list(link._tasks))

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            asyncio.run(go())
        logs = "\n".join(record.getMessage() for record in captured.records)
        self.assertIn("PHASE: #700 dreaming", logs)
        self.assertIn("unknown phase 'dreaming'", logs)
        self.assertEqual(len(link.channel.sent), 1)
        self.assertIn("PHASE: #700 dreaming", link.channel.sent[0][0])
        self.assertEqual(len(link.channel.briefs), 1)
        self.assertIn("unknown phase 'dreaming'", link.channel.briefs[0])

    def test_a_malformed_line_is_reported_when_every_named_peer_is_linked(self):
        link = self.link()
        self.approve(link, 12)
        self._record(link)
        link.channel.config.peer_alias_for = (
            lambda handle, uid=None: "DeepSeek" if handle == "deepseekbot" else None)

        async def go():
            link.note_reply(-100, 55, "LINK: #12\n@DeepSeek take it", ["deepseekbot"])
            await asyncio.gather(*list(link._tasks))

        asyncio.run(go())
        self.assertEqual(link.channel.sent, [])
        self.assertEqual(link.channel.briefs, [])
        topic = Topic.from_dict(link.store.read("topic/55"))
        self.assertIn("DeepSeek", topic.agents)

        async def again():
            link.note_reply(-100, 55, "PHASE: #12 dreaming\n@DeepSeek again", ["deepseekbot"])
            await asyncio.gather(*list(link._tasks))

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            asyncio.run(again())
        self.assertIn("PHASE: #12 dreaming",
                      "\n".join(record.getMessage() for record in captured.records))
        self.assertEqual(len(link.channel.sent), 1)
        self.assertEqual(len(link.channel.briefs), 1)

    def test_a_refused_pin_is_logged_and_reported_without_waking_the_coordinator(self):
        link = self.link()
        link.channel.config.projects = {}
        self._record(link)

        async def go():
            link.note_pin(-100, 55, ["#12"], 1)
            await asyncio.gather(*list(link._tasks))

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            asyncio.run(go())
        logs = "\n".join(record.getMessage() for record in captured.records)
        self.assertIn("LINK: #12", logs)
        self.assertIn("names no repository", logs)
        self.assertEqual(len(link.channel.sent), 1)
        self.assertIn("names no repository", link.channel.sent[0][0])
        self.assertEqual(link.channel.briefs, [])

    def test_a_refused_pin_does_not_use_the_topic_wake_slot(self):
        link = self.link()
        link.channel.config.projects = {}
        self._record(link)

        async def go():
            link.note_pin(-100, 55, ["#12"], 1)
            await asyncio.gather(*list(link._tasks))
            link.clock.t += 1
            link.note_reply(-100, 55, "PHASE: #700 done")
            await asyncio.gather(*list(link._tasks))

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            asyncio.run(go())
        logs = "\n".join(record.getMessage() for record in captured.records)
        self.assertIn("names no repository", logs)
        self.assertIn("PHASE: #700 done", logs)
        self.assertEqual(len(link.channel.sent), 2)
        self.assertEqual(len(link.channel.briefs), 1)
        self.assertIn("#700 is not linked", link.channel.briefs[0])

    def test_the_sender_wake_throttle_is_per_topic(self):
        link = self.link()
        self._record(link)

        async def go():
            link.note_reply(-100, 55, "PHASE: #700 done")
            await asyncio.gather(*list(link._tasks))
            link.clock.t += 1
            link.note_reply(-100, 56, "PHASE: #701 done")
            await asyncio.gather(*list(link._tasks))

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            asyncio.run(go())
        logs = "\n".join(record.getMessage() for record in captured.records)
        self.assertIn("PHASE: #700 done", logs)
        self.assertIn("PHASE: #701 done", logs)
        self.assertEqual(len(link.channel.sent), 2)
        self.assertEqual(len(link.channel.briefs), 2)
        self.assertIn("#700 is not linked", link.channel.briefs[0])
        self.assertIn("#701 is not linked", link.channel.briefs[1])

    def test_a_new_refusal_line_in_one_topic_posts_a_notice_but_wakes_once_per_window(self):
        link = self.link()
        self._record(link)

        async def go():
            link.note_reply(-100, 55, "PHASE: #700 done")
            await asyncio.gather(*list(link._tasks))
            link.clock.t += 1
            link.note_reply(-100, 55, "PHASE: #701 done")
            await asyncio.gather(*list(link._tasks))

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            asyncio.run(go())
        logs = "\n".join(record.getMessage() for record in captured.records)
        self.assertIn("PHASE: #700 done", logs)
        self.assertIn("PHASE: #701 done", logs)
        self.assertEqual(len(link.channel.sent), 2)
        self.assertEqual(len(link.channel.briefs), 1)
        self.assertIn("#700 is not linked", link.channel.briefs[0])
        self.assertEqual(len(link._refusal_told), 2)
        self.assertEqual(len(link._refusal_wake_told), 1)

        link.clock.t += link.REFUSAL_REPEAT_SECONDS

        async def third():
            link.note_reply(-100, 55, "PHASE: #702 done")
            await asyncio.gather(*list(link._tasks))

        with self.assertLogs("swarmly.telegram", level="WARNING"):
            asyncio.run(third())
        self.assertEqual(len(link.channel.sent), 3)
        self.assertEqual(len(link.channel.briefs), 2)
        self.assertEqual(len(link._refusal_told), 1)
        self.assertEqual(len(link._refusal_wake_told), 1)

    def test_a_wrong_phase_command_is_refused_and_reported(self):
        link = self.link()

        def command(text):
            return asyncio.run(link.registry_command(SimpleNamespace(
                text=text, author_id=1, author_is_bot=False, chat_id=-100,
                thread_id=55)))

        self.assertIn("Recorded", command("/link #12 as work"))
        reply = command("/phase L1 dreaming")
        self.assertIn("Not changed", reply)
        self.assertIn("unknown phase", reply)
        reply = command("/link #12 as nonsense")
        self.assertIn("Not changed", reply)
        self.assertIn("unknown link role", reply)
        topic = Topic.from_dict(link.store.read("topic/55"))
        self.assertEqual(topic.link("L1").phase, "development")

    def test_a_store_refusal_on_a_command_is_reported_to_the_admin(self):
        from unittest import mock
        from swarmly.state.records import RecordError
        from swarmly.telegram.registry_ops import RegistryOps
        link = self.link()
        with mock.patch.object(RegistryOps, "save", side_effect=RecordError("bad record")):
            reply = asyncio.run(link.registry_command(SimpleNamespace(
                text="/link #12 as work", author_id=1, author_is_bot=False,
                chat_id=-100, thread_id=55)))
        self.assertIn("Not changed", reply)
        self.assertIn("bad record", reply)

    def test_a_beat_and_a_recorded_line_do_not_lose_each_others_change(self):
        """Review: both rebuilt topic/<id> from one read; the later write dropped the link."""
        link = self.link()
        self.approve(link, 12)
        link.channel.topics.remember(-100, 55, "round")
        link.channel.topics.touch(-100, 55, when=link.clock())

        async def go():
            link.note_reply(-100, 55, "LINK: #12")
            await asyncio.gather(self._sync(link), *list(link._tasks))
            await self._sync(link)
        asyncio.run(go())
        topic = Topic.from_dict(link.store.read("topic/55"))
        self.assertIn("#12", [l.title for l in topic.links])

    @staticmethod
    async def _sync(link):
        async with link.topic_lock:
            await link.registry.sync(link.store)

    def test_a_bare_command_reaching_a_bot_without_the_lease_is_silent(self):
        link = self.link(holder=False)
        reply = asyncio.run(link.registry_command(SimpleNamespace(
            text="/link #12", author_id=1, author_is_bot=False, chat_id=-100, thread_id=55)))
        self.assertEqual(reply, "")

    def test_admin_commands(self):
        link = self.link()

        def command(text, author=1, thread=55):
            return asyncio.run(link.registry_command(SimpleNamespace(
                text=text, author_id=author, author_is_bot=False, chat_id=-100,
                thread_id=thread)))
        self.assertIn("Recorded", command("/link #12 as work"))
        self.assertIn("Recorded", command("/phase L1 qa"))
        self.assertIn("Recorded", command("/link @DeepSeek"))
        self.assertIn("Only the admin", command("/phase L1 done", author=2))
        self.assertIn("inside a topic", command("/phase L1 done", thread=None))
        self.assertEqual(command("/phase@OtherBot L1 done"), "")
        self.assertIsNone(command("/ping"))
        topic = Topic.from_dict(link.store.read("topic/55"))
        self.assertEqual(topic.link("L1").phase, "qa")
        self.assertIn("DeepSeek", topic.agents)


class RoutingAndGitHubTests(unittest.TestCase):
    """Phase 5, part 2: notices follow the links, GitHub moves the items."""

    def link_with_topics(self):
        flow = LinkFlowTests()
        link = flow.link()

        def command(text, thread):
            return asyncio.run(link.registry_command(SimpleNamespace(
                text=text, author_id=1, author_is_bot=False, chat_id=-100, thread_id=thread)))
        command("/link #12 as work", 55)
        command("/link #12 as reference", 66)
        command("/link https://github.com/o/r/pull/40 as work", 66)
        command("/link https://github.com/x/other/pull/41 as work", 66)
        command("/link #13 as work — the login fix", 88)
        command("/link #7 as work", 77)
        command("/phase #7 done", 77)
        return link

    def test_a_ref_finds_the_topic_whose_work_item_it_is(self):
        link = self.link_with_topics()
        self.assertEqual(link.topic_for_refs(["#12"]), (-100, 55))
        self.assertEqual(link.topic_for_refs(["#40"]), (-100, 66))
        self.assertIsNone(link.topic_for_refs(["#999"]))
        self.assertEqual(link.topic_for_refs(["#13"]), (-100, 88), "a titled link routes")
        self.assertIsNone(link.topic_for_refs(["#41"]), "another repo's #41 is not ours")
        self.assertEqual(link.topic_for_refs(["#12"], role="work"), (-100, 55))
        self.assertIsNone(link.topic_for_refs(["#12"], role="tracking"),
                          "a work link is not a tracking link")
        # #886: synchronous topic_for_refs stays open-only; the watcher asks
        # closed_topic_for_refs only after checking GitHub says the item is open.
        self.assertIsNone(link.topic_for_refs(["#7"]), "closed links are not open links")
        self.assertEqual(link.closed_topic_for_refs(["#7"]), (-100, 77))
        # #979: /link moves an open item instead of making a second work link, so a
        # pre-upgrade duplicate is seeded directly to keep the open/closed lookup covered.
        from swarmly.state.records import Link
        stamp = "2026-12-18T10:00:00Z"
        legacy = Topic(
            topic_id=33, chat_id=-100, title="closed copy", status="open",
            opened_by="admin", opened_at=stamp, last_activity=stamp,
            links=[Link(id="L1", provider="github", kind="issue",
                        ref="https://github.com/o/r/issues/12", role="work",
                        title="#12", status="open", phase="development",
                        phase_at=stamp, added_by="admin", added_at=stamp,
                        updated_by="admin", updated_at=stamp)]).to_dict()
        asyncio.run(link.store.write("topic/33", legacy))
        asyncio.run(link.registry_command(SimpleNamespace(
            text="/phase #12 done", author_id=1, author_is_bot=False, chat_id=-100,
            thread_id=33)))
        self.assertEqual(link.open_topic_for_refs(["#12"]), (-100, 55),
                         "the open link outranks the closed one")
        self.assertEqual(link.closed_topic_for_refs(["#12"]), (-100, 33))
        # A tracking link lives in topic 99: the tracking role finds it and only it.
        flow = LinkFlowTests()
        link = flow.link()

        def command(text, thread):
            return asyncio.run(link.registry_command(SimpleNamespace(
                text=text, author_id=1, author_is_bot=False, chat_id=-100, thread_id=thread)))
        command("/link #34 as tracking", 99)
        command("/link #34 as reference", 88)
        self.assertEqual(link.topic_for_refs(["#34"], role="tracking"), (-100, 99))
        self.assertEqual(link.topic_for_refs(["#34"], role="reference"), (-100, 88))
        self.assertIsNone(link.topic_for_refs(["#34"], role="work"))

    def test_closed_link_lookup_matches_work_links_only(self):
        """#886 review: only a work link can be closed and reopened; a stray status on a
        tracking/reference link is never a closed-link route."""
        link = self.link_with_topics()
        data = link.store.read("topic/55")
        data["links"].append({
            "id": "L9", "provider": "github", "kind": "issue",
            "ref": "https://github.com/o/r/issues/77", "role": "tracking",
            "added_by": "Claudebot", "added_at": "2026-12-18T10:00:00Z",
            "status": "closed",
        })
        asyncio.run(link.store.write("topic/55", data))
        self.assertIsNone(link.closed_topic_for_refs(["#77"], repo="o/r"))

    def test_two_repos_never_guess_a_bare_number_518(self):
        """#518: with two projects, a bare #N in an unbound topic went to the first project's
        repo, and the dashboard linked showcase PR #10 to swarmly's unrelated #10."""
        from swarmly.telegram.config import ProjectSettings
        from swarmly.telegram.projects import ProjectRouter
        link = LinkFlowTests().link()
        projects = {"swarmly": ProjectSettings("swarmly", "o/r", ".", []),
                    "show": ProjectSettings("show", "x/show", ".", [(None, 77)])}
        link.channel.config.projects = projects
        link.channel.router = ProjectRouter(list(projects.values()), -100)

        def command(text, thread):
            return asyncio.run(link.registry_command(SimpleNamespace(
                text=text, author_id=1, author_is_bot=False, chat_id=-100, thread_id=thread)))

        def refs(thread):
            data = link.store.read(f"topic/{thread}") or {}
            return [item["ref"] for item in data.get("links") or []]

        reply = command("/link #10 as work", 55)
        self.assertIn("names no repository", reply)
        self.assertEqual(refs(55), [], "an unbound topic does not guess the first repo")
        command("/link https://github.com/x/show/pull/10 as work", 55)
        command("/link #11 as work", 55)
        self.assertEqual(refs(55), ["https://github.com/x/show/pull/10",
                                    "https://github.com/x/show/issues/11"],
                         "the topic's own links name its repo")
        command("/link #3 as work", 77)
        self.assertEqual(refs(77), ["https://github.com/x/show/issues/3"],
                         "a bound topic uses its project's repo")
        self.assertEqual(link.topic_for_refs(["#11"]), (-100, 55))
        command("/link o/r#11 as work", 66)
        self.assertIsNone(link.topic_for_refs(["#11"]), "two repos' #11: no guess")
        self.assertEqual(link.topic_for_refs(["#11"], repo="x/show"), (-100, 55))

    def test_one_repo_still_resolves_a_bare_number(self):
        link = LinkFlowTests().link()
        asyncio.run(link.registry_command(SimpleNamespace(
            text="/link #12 as work", author_id=1, author_is_bot=False, chat_id=-100,
            thread_id=55)))
        data = link.store.read("topic/55")
        self.assertEqual(data["links"][0]["ref"], "https://github.com/o/r/issues/12")

    def test_the_coordinator_gets_the_registry_note_and_no_one_else(self):
        link = self.link_with_topics()
        note = link.registry_note(-100, 66)
        self.assertIn("LINK:", note)
        self.assertIn("L2 #40 not started", note)
        self.assertEqual(link.registry_note(-100, None), "")
        flow = LinkFlowTests()
        other = flow.link(holder=False)
        self.assertEqual(other.registry_note(-100, 66), "")

    def test_github_moves_the_items(self):
        from unittest import mock
        from swarmly.github.client import GitHubClient
        link = self.link_with_topics()
        states = {12: ("closed", False), 40: ("open", True), 13: ("closed", True),
                  41: None}
        with mock.patch.object(GitHubClient, "ref_kind_state",
                               lambda self, repo, number: states.get(number)):
            moved = asyncio.run(link.reconcile_github(link.store))
        self.assertEqual(moved, 3)
        t88 = Topic.from_dict(link.store.read("topic/88"))
        self.assertEqual((t88.link("L1").kind, t88.link("L1").phase, t88.link("L1").status),
                         ("pr", "development", "closed"), "a closed, unmerged PR is not done")
        t55 = Topic.from_dict(link.store.read("topic/55"))
        t66 = Topic.from_dict(link.store.read("topic/66"))
        self.assertEqual((t55.link("L1").phase, t55.link("L1").status), ("done", "closed"))
        self.assertEqual(t66.link("L2").phase, "review")
        self.assertEqual(t55.history[-1].by, "github")
        with mock.patch.object(GitHubClient, "ref_kind_state",
                               lambda self, repo, number: states.get(number)):
            self.assertEqual(asyncio.run(link.reconcile_github(link.store)), 0, "settled")

    def test_a_new_done_is_carried_after_an_older_done_and_development(self):
        link = self.link_with_topics()

        def command(text, thread):
            return asyncio.run(link.registry_command(SimpleNamespace(
                text=text, author_id=1, author_is_bot=False, chat_id=-100, thread_id=thread)))
        command("/link #34 as tracking", 99)
        command("/link #34 as work", 33)
        data = link.store.read("topic/99")
        data["history"] = [
            {"at": "2026-12-18T10:00:00Z", "field": "phase", "to": "done",
             "by": "Claudebot", "link": "L1"},
            {"at": "2026-12-18T10:05:00Z", "field": "phase", "to": "development",
             "by": "Claudebot", "link": "L1"},
        ]
        asyncio.run(link.store.write("topic/99", data))
        command("/phase #34 done", 33)
        history = [c for c in (link.store.read("topic/99").get("history") or [])
                   if c.get("field") == "phase" and c.get("link") == "L1"]
        self.assertEqual(history[-1].get("to"), "done", history)
        self.assertNotIn(history[-1].get("by"), ("", "github"))

    def test_a_done_decision_is_carried_to_a_tracking_link_in_another_topic(self):
        link = self.link_with_topics()

        def command(text, thread):
            return asyncio.run(link.registry_command(SimpleNamespace(
                text=text, author_id=1, author_is_bot=False, chat_id=-100, thread_id=thread)))
        command("/link #34 as tracking", 99)
        command("/link #34 as work", 33)
        command("/phase #34 done", 33)
        data = link.store.read("topic/99")
        history = data.get("history") or []
        self.assertTrue(any(c.get("field") == "phase" and c.get("to") == "done"
                            and c.get("by") not in ("", "github") for c in history),
                        history)
        self.assertEqual(Topic.from_dict(data).link("L1").role, "tracking")

    def test_the_channel_asks_the_registry_and_nothing_else(self):
        """#472: there is no second answer, so a config still naming ``links: legacy`` reads
        the registry like every other one."""
        from tests.test_telegram_channel import make_channel, make_config
        for named in ("registry", "legacy"):
            channel = make_channel(make_config(state={"backend": "telegram",
                                                      "links": named}))
            channel.state_link.topic_for_refs =                 lambda refs: (-100, 55) if "#12" in refs else None
            self.assertEqual(channel.topic_for_text("CI went red on #12"), (-100, 55), named)
            self.assertIsNone(channel.topic_for_text("CI went red on #99"), named)

    def test_the_links_flag_is_gone_and_never_an_error(self):
        """#472: `state.links` no longer switches anything, so it cannot be a config error."""
        from tests.test_telegram_channel import make_config
        with self.assertLogs("swarmly.telegram.config", level="WARNING") as said:
            config = make_config(state={"links": "registry"})
        self.assertEqual(sum("state.links" in line for line in said.output), 1, said.output)
        self.assertFalse(hasattr(config.state, "links"))


class ReviewFixesTests(unittest.TestCase):
    """#279 review: gone topics, the admin's /topic, and the GitHub check's cap."""

    def link(self):
        return RoutingAndGitHubTests().link_with_topics()

    def run_spawned(self, link, call):
        async def go():
            call()
            await asyncio.gather(*getattr(link, "_tasks", set()))
        asyncio.run(go())

    def test_a_deleted_topic_routes_nothing_and_its_record_closes(self):
        link = self.link()
        self.run_spawned(link, lambda: link.topic_gone(55, deleted=True))
        self.assertEqual(link.topic_for_refs(["#12"]), (-100, 66), "the next topic's link")
        record = link.store.read("topic/55")
        self.assertEqual((record["status"], bool(record["closed_at"])), ("closed", True))
        self.assertEqual(record["history"][-1]["to"], "closed")

    def test_a_closed_topic_is_skipped_here_but_its_record_stays(self):
        link = self.link()
        self.run_spawned(link, lambda: link.topic_gone(55, deleted=False))
        self.assertEqual(link.topic_for_refs(["#12"]), (-100, 66))
        self.assertEqual(link.store.read("topic/55")["status"], "open")

    def test_a_closed_topic_is_routed_again_once_a_message_is_seen_there(self):
        link = self.link()
        link.topic_gone(55, deleted=False)
        link.topic_seen(55)
        self.assertEqual(link.topic_for_refs(["#12"]), (-100, 55))

    def test_a_closed_topics_items_are_still_checked_on_github(self):
        from unittest import mock
        from swarmly.github.client import GitHubClient
        link = self.link()
        link.topic_gone(55, deleted=False)
        with mock.patch.object(GitHubClient, "ref_kind_state",
                               lambda self, repo, number: ("closed", False) if number == 12
                               else None):
            self.assertEqual(asyncio.run(link.reconcile_github(link.store)), 1)
        self.assertEqual(Topic.from_dict(link.store.read("topic/55")).link("L1").status,
                         "closed")

    def test_only_a_refusal_that_says_deleted_means_deleted(self):
        from swarmly.telegram.channel import _is_topic_deleted
        self.assertFalse(_is_topic_deleted(Exception("Bad Request: TOPIC_CLOSED")))
        self.assertTrue(_is_topic_deleted(Exception("Bad Request: message thread not found")))
        self.assertTrue(_is_topic_deleted(Exception("Bad Request: TOPIC_DELETED")))
        self.assertFalse(_is_topic_deleted(None))

    def test_the_channel_tells_the_registry_a_topic_is_gone(self):
        from tests.test_telegram_channel import GROUP, make_channel, make_config
        channel = make_channel(make_config(state={"backend": "telegram"}))
        told = []
        channel.state_link.topic_gone = lambda thread, deleted: told.append((thread, deleted))
        channel.forget_topic_state(GROUP, 55)
        self.assertEqual(told, [(55, True)])

    def test_the_admins_topic_pin_outranks_an_older_work_link(self):
        link = self.link()
        link.clock.t += 60                              # the pin comes after the /link above
        self.run_spawned(link, lambda: link.note_pin(-100, 44, ["#12"], 1))
        self.assertEqual(link.topic_for_refs(["#12"]), (-100, 44))
        pinned = Topic.from_dict(link.store.read("topic/44")).link("L1")
        self.assertEqual((pinned.role, pinned.added_by), ("work", "admin:1"))

    def test_the_newest_work_link_wins_and_a_pin_re_adds_an_existing_one(self):
        link = self.link()

        async def admin_links():
            await link.registry_command(SimpleNamespace(
                text="/link #12 as work", author_id=1, author_is_bot=False,
                chat_id=-100, thread_id=33))
        link.clock.t += 60
        asyncio.run(admin_links())
        self.assertEqual(Topic.from_dict(link.store.read("topic/33")).link("L1").added_by,
                         "admin:1")
        self.assertEqual(link.topic_for_refs(["#12"]), (-100, 33), "work moved to topic 33")
        link.clock.t += 60
        self.run_spawned(link, lambda: link.note_pin(-100, 55, ["#12"], 1))
        self.assertEqual(link.topic_for_refs(["#12"]), (-100, 55), "the admin moved it back")
        link.clock.t += 60
        self.run_spawned(link, lambda: link.note_pin(-100, 33, ["#12"], 1))
        pinned = Topic.from_dict(link.store.read("topic/33")).link("L1")
        self.assertEqual((pinned.added_by, len(Topic.from_dict(
            link.store.read("topic/33")).links)), ("admin:1", 1), "re-added, not duplicated")
        self.assertEqual(link.topic_for_refs(["#12"]), (-100, 33))

    def test_the_channel_records_the_pin(self):
        from tests.test_telegram_channel import ADMIN_ID, GROUP, make_channel, make_config
        channel = make_channel(make_config(state={"backend": "telegram"}))
        pins = []
        channel.state_link.note_pin = lambda *args: pins.append(args)
        channel._handle_topic_pin(SimpleNamespace(
            text="/topic #164", author_is_bot=False, author_id=ADMIN_ID, chat_id=GROUP,
            thread_id=55))
        self.assertEqual(pins, [(GROUP, 55, ["#164"], ADMIN_ID)])

    def test_the_cap_goes_to_the_links_asked_about_longest_ago(self):
        from unittest import mock
        from swarmly.github.client import GitHubClient
        link = self.link()
        link.GITHUB_MAX_ITEMS = 2
        asked = []

        def state(_self, repo, number):
            asked.append((repo, number))
            return None
        with mock.patch.object(GitHubClient, "ref_kind_state", state):
            asyncio.run(link.reconcile_github(link.store))
            first = list(asked)
            asyncio.run(link.reconcile_github(link.store))
        self.assertEqual(len(first), 2)
        self.assertEqual(sorted(asked), [("o/r", 12), ("o/r", 13), ("o/r", 40),
                                         ("x/other", 41)], "each link once, in its own repo")

    def test_an_item_linked_in_two_topics_is_asked_about_once_for_both(self):
        from unittest import mock
        from swarmly.github.client import GitHubClient
        from swarmly.state.records import Link
        link = self.link()
        # A pre-upgrade duplicate: #979 now moves instead of adding another work link.
        stamp = "2026-12-18T10:00:00Z"
        legacy = Topic(
            topic_id=99, chat_id=-100, title="legacy copy", status="open",
            opened_by="admin", opened_at=stamp, last_activity=stamp,
            links=[Link(id="L1", provider="github", kind="issue",
                        ref="https://github.com/o/r/issues/12", role="work",
                        title="#12", status="open", phase="development",
                        phase_at=stamp, added_by="admin", added_at=stamp,
                        updated_by="admin", updated_at=stamp)]).to_dict()
        asyncio.run(link.store.write("topic/99", legacy))
        link.GITHUB_MAX_ITEMS = 1
        asked = []

        def state(_self, repo, number):
            asked.append(number)
            return ("closed", False) if number == 12 else None
        with mock.patch.object(GitHubClient, "ref_kind_state", state):
            asyncio.run(link.reconcile_github(link.store))
        self.assertEqual(asked, [12])
        for topic in ("topic/55", "topic/99"):
            work = [item for item in Topic.from_dict(link.store.read(topic)).links
                    if item.ref.endswith("/12")]
            self.assertEqual(work[0].status, "closed", topic)

    def test_a_pr_found_by_its_short_ref_is_relabelled_even_when_nothing_moves(self):
        from unittest import mock
        from swarmly.github.client import GitHubClient
        link = self.link()
        asyncio.run(link.registry_command(SimpleNamespace(
            text="/phase #13 review", author_id=1, author_is_bot=False, chat_id=-100,
            thread_id=88)))
        with mock.patch.object(GitHubClient, "ref_kind_state",
                               lambda self, repo, number: ("open", True) if number == 13
                               else None):
            self.assertEqual(asyncio.run(link.reconcile_github(link.store)), 0, "nothing moved")
        self.assertEqual(Topic.from_dict(link.store.read("topic/88")).link("L1").kind, "pr")

    def test_an_unreadable_topic_record_does_not_stop_the_check(self):
        from unittest import mock
        from swarmly.github.client import GitHubClient
        link = self.link()
        bad = dict(link.store.read("topic/55"), topic_id=11, status="bogus")
        asyncio.run(link.store.write("topic/11", bad))
        with mock.patch.object(GitHubClient, "ref_kind_state",
                               lambda self, repo, number: ("closed", False) if number == 12
                               else None):
            moved = asyncio.run(link.reconcile_github(link.store))
        self.assertEqual(moved, 1)
        t55 = Topic.from_dict(link.store.read("topic/55"))
        self.assertEqual(t55.link("L1").status, "closed")


class TopicsShowWorkItemsTests(unittest.TestCase):
    def test_describe(self):
        from swarmly.telegram.registry_shadow import RegistryShadow
        clock = Clock()
        claude = channel_for("Claudebot", clock)
        seen(claude, 7, "t")
        text = RegistryShadow._link_text({"id": "L2", "title": "#256", "role": "work",
                                          "phase": "review",
                                          "assignees": [{"agent": "DeepSeek",
                                                         "as": "developer"}]})
        self.assertEqual(text, "L2 #256 review [DeepSeek developer]")


if __name__ == "__main__":
    unittest.main()
