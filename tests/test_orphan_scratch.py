"""Orphan topics run question/chat turns in ``<cwd>/_scratch/topic-<id>`` (#813 slice 6, #884).

Acceptance: a topic that belongs to no project answers questions and chat in its own
scratch folder under ``adapter.cwd``, created empty on the first turn and never in ``cwd``
itself; no dev environment is set up; a development turn, ``ASSIGN:`` or ``WAIT`` there is
refused with the ``/project bind <name>`` line and no scratch folder (#884); ``/project
bind`` and ``unbind`` switch the folder without copying files; and a topic id that is not a
plain integer can never escape ``_scratch``.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import (
    ADMIN_ID,
    GROUP,
    event,
    make_channel,
    make_config,
)


SCRATCH = "_scratch"


def admin_event(text: str, *, thread_id: int, message_id: int = 1):
    return event(text, author_id=ADMIN_ID, username="admin", is_bot=False,
                 thread_id=thread_id, message_id=message_id)


def orphan_channel(root: Path, **overrides):
    adapter = {"type": "echo", "cwd": str(root)}
    adapter.update(overrides.pop("adapter", {}))
    return make_channel(make_config(adapter=adapter, **overrides))


class TestOrphanScratchTurn(unittest.TestCase):
    def test_first_turn_creates_the_scratch_folder_and_never_uses_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel = orphan_channel(root)
            scratch = root / "_scratch" / "topic-42"
            self.assertFalse(scratch.exists())

            run(channel.handle_event(admin_event("@HermesBot hello", thread_id=42)))

            self.assertTrue(channel._test_sender.sent, "the turn did not run and answer")
            self.assertTrue(scratch.is_dir(), "the first turn did not create the scratch folder")
            self.assertEqual(list(scratch.iterdir()), [], "the scratch folder was not empty")
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["_scratch"],
                             "the turn wrote into adapter.cwd")
            self.assertEqual(channel._workdir_for(GROUP, 42), scratch.resolve())
            ad = channel._adapter_for(GROUP, 42)
            self.assertEqual(Path(ad.settings.cwd).resolve(), scratch.resolve())
            self.assertIsNot(ad, channel.adapter)
            # General keeps the shared cwd and the shared adapter.
            self.assertIs(channel._adapter_for(GROUP, None), channel.adapter)
            self.assertEqual(channel._workdir_for(GROUP, None), root.resolve())

    def test_no_dev_environment_is_set_up_for_orphans(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel = orphan_channel(root)
            calls = []
            original = channel._with_dev_env

            async def spy(incoming, workdir, event=None):
                calls.append(workdir)
                return await original(incoming, workdir, event=event)

            channel._with_dev_env = spy
            run(channel.handle_event(admin_event("@HermesBot hello", thread_id=42)))
            self.assertEqual(calls, [])

            # Positive control: the same spy sees a bound project topic's dev env setup.
            project = root / "project"
            project.mkdir()
            bound = orphan_channel(
                root, projects={"app": {"repo": "org/app", "cwd": str(project),
                                        "topics": [12], "worktrees": False,
                                        "members": {"Hermes": {"roles": ["coordinator"]}}}})
            bound._with_dev_env = spy
            run(bound.handle_event(admin_event("@HermesBot hello", thread_id=12,
                                               message_id=2)))
            self.assertEqual(calls, [str(project.resolve())])

    def test_an_orphan_developer_work_turn_is_refused_and_names_project_bind(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel = orphan_channel(
                root,
                agent={"role": "developer"},
                peers={"Codex": "CodexBot"},
                projects={"app": {"repo": "org/app", "topics": [12],
                                  "members": {"Claudebot": {"roles": ["coordinator"]}}}},
            )
            ev = admin_event("@HermesBot look at this", thread_id=42)
            self.assertEqual(channel._project_brief_note(ev), "")
            self.assertIn("developer", channel._role_brief(GROUP, 42) or "")
            self.assertEqual(channel._nonmember_topic(GROUP, 42), "")

            run(channel.handle_event(ev))
            scratch = (root / SCRATCH / "topic-42").resolve()
            self.assertFalse(scratch.exists())
            self.assertEqual(channel._project_adapters, {})
            sent = [m["text"] for m in channel._test_sender.sent]
            self.assertTrue(any("This topic isn't part of a project" in t for t in sent), sent)
            self.assertTrue(any("/project bind" in t for t in sent), sent)

    def test_a_non_integer_topic_id_stays_inside_scratch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel = orphan_channel(root)
            scratch_root = (root / SCRATCH).resolve()
            for bad in ("../escape", "12/../../escape", "-1", "12.5", "a/b"):
                with self.subTest(topic_id=bad):
                    path = channel._workdir_for(GROUP, bad, create=False)
                    self.assertTrue(path.resolve().is_relative_to(scratch_root),
                                    (bad, path))
                    self.assertNotIn("..", path.parts)
            self.assertEqual(channel._workdir_for(GROUP, "42", create=False),
                             (root / SCRATCH / "topic-42").resolve())


class TestBindUnbindSwitchFolders(unittest.TestCase):
    def test_bind_moves_to_the_project_and_unbind_moves_back_without_copying(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            project_dir = Path(tmp) / "project"
            state_dir = Path(tmp) / "state"
            root.mkdir()
            project_dir.mkdir()
            (project_dir / "README.md").write_text("project\n", encoding="utf-8")
            (state_dir).mkdir()
            channel = _make_store_channel(
                tmp_dir=state_dir, alias="Hermes", bot_name="HermesBot",
                role="developer", group=FakeGroup(StoreClock()),
                projects={"app": {"repo": "org/app", "cwd": str(project_dir), "topics": []}},
                fake_add_clone=False,
            )
            channel.config.adapter.cwd = str(root)
            channel.is_coordinator = lambda **_kw: True

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(admin_event("@HermesBot hi", thread_id=42,
                                                       message_id=1))
                scratch = root / SCRATCH / "topic-42"
                self.assertTrue(scratch.is_dir())
                (scratch / "keep.txt").write_text("scratch file\n", encoding="utf-8")

                await channel.handle_event(admin_event("/project bind app", thread_id=42,
                                                       message_id=2))
                self.assertEqual(channel._workdir_for(GROUP, 42), project_dir.resolve())
                channel.routing_coordinator = lambda *args: "Hermes"
                self.assertIn("Project brief for app",
                              channel._project_brief_note(
                                  admin_event("@HermesBot hi", thread_id=42,
                                              message_id=7)))
                self.assertEqual(
                    Path(channel._adapter_for(GROUP, 42).settings.cwd).resolve(),
                    project_dir.resolve())
                self.assertFalse((project_dir / "keep.txt").exists(),
                                 "binding copied files into the project folder")

                await channel.handle_event(admin_event("/project unbind app", thread_id=42,
                                                       message_id=3))
                self.assertEqual(channel._workdir_for(GROUP, 42), scratch.resolve())
                self.assertEqual(
                    Path(channel._adapter_for(GROUP, 42).settings.cwd).resolve(),
                    scratch.resolve())
                self.assertTrue((scratch / "keep.txt").exists(),
                                "the old scratch folder was removed before cleanup")
                self.assertFalse((project_dir / "keep.txt").exists())
                self.assertEqual(channel._project_brief_note(
                    admin_event("@HermesBot hi", thread_id=42, message_id=8)), "")

            run(go())


class TestScratchReservedName(unittest.TestCase):
    def test_scratch_is_reserved_as_a_project_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(projects={"_scratch": {"repo": "org/app", "cwd": tmp,
                                                     "topics": [12]}})
            problems = cfg.validate()
        self.assertTrue(any("_scratch" in p and "reserved" in p.lower() for p in problems),
                        problems)


if __name__ == "__main__":
    unittest.main()
