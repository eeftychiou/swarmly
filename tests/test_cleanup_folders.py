"""#813 slice 8: scratch/worktree cleanup, limits.scratch_days, /cleanup folders, notes."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from swarmly.telegram import authority, control as ct
from swarmly.telegram.config import ProjectSettings
from tests.aio import run
from tests.gitenv import git
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config

REPO = "org/app"


def admin(text, *, thread_id=None, message_id=1):
    return event(text, author_id=ADMIN_ID, username="admin", is_bot=False,
                 thread_id=thread_id, message_id=message_id)


def real_repo(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    git(folder, "init", "-q")
    (folder / "README.md").write_text("app\n", encoding="utf-8")
    git(folder, "add", "README.md")
    git(folder, "commit", "-qm", "init")
    return folder


def make_worktree(repo: Path, thread_id: int = 12) -> Path:
    target = repo / ".swarmly-worktrees" / f"topic-{thread_id}"
    target.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "--detach", str(target), "HEAD")
    return target


class OrphanChannelCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "cwd"
        self.root.mkdir()
        self.channel = make_channel(make_config(adapter={"type": "echo", "cwd": str(self.root)}))
        self.channel.is_coordinator = lambda *a, **k: True
        self.channel._answers_for_swarm = lambda: True

    def tearDown(self):
        self._tmp.cleanup()

    def cleanup(self, *words):
        return run(self.channel.cleanup.handle_args(list(words), is_admin=True,
                                                    chat_id=GROUP))

    def scratch(self, thread_id=42) -> Path:
        folder = self.root / "_scratch" / f"topic-{thread_id}"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _git_repo(self, folder: Path, *, dirty: bool = False) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        git(folder, "init", "-q")
        git(folder, "config", "user.name", "Test")
        git(folder, "config", "user.email", "test@example.invalid")
        (folder / "tracked.txt").write_text("base\n", encoding="utf-8")
        git(folder, "add", "tracked.txt")
        git(folder, "commit", "-qm", "init")
        if dirty:
            (folder / "wip.txt").write_text("wip\n", encoding="utf-8")
        return folder

    def _age(self, folder: Path) -> None:
        old_time = time.time() - 20 * 86400
        os.utime(folder, (old_time, old_time))


class TestScratchAndWorktreeFolders(OrphanChannelCase):
    def test_preview_lists_both_kinds_with_sizes_and_deletes_nothing(self):
        scratch = self.scratch(42)
        (scratch / "work.txt").write_bytes(b"x" * 2048)
        old_time = time.time() - 20 * 86400
        os.utime(scratch, (old_time, old_time))
        repo = real_repo(self.root / "app")
        wt = make_worktree(repo, 12)
        (wt / "edit.txt").write_bytes(b"y" * 512)
        self.channel = make_channel(make_config(
            adapter={"type": "echo", "cwd": str(self.root)},
            projects={"app": {"repo": REPO, "cwd": str(repo), "topics": [12],
                              "worktrees": True,
                              "members": {"Hermes": {"roles": ["coordinator"]}}}}))
        reply = self.cleanup("preview")
        self.assertIn("Folders (2)", reply)
        # Relative to adapter.cwd, never an absolute host path (#868).
        self.assertIn("_scratch/topic-42", reply)
        self.assertIn("2.0 KB", reply)
        self.assertIn("app/.swarmly-worktrees/topic-12", reply)
        self.assertRegex(reply, r"worktree .*topic-12 \([0-9.]+ (?:B|KB)\)")
        self.assertIn("would delete", reply)          # the old scratch folder
        self.assertTrue(scratch.exists())
        self.assertTrue(wt.exists())

    def test_old_scratch_is_removed_after_scratch_days_but_recent_is_kept(self):
        old = self.scratch(42)
        recent = self.scratch(43)
        old_time = time.time() - 20 * 86400
        os.utime(old, (old_time, old_time))
        reply = self.cleanup()
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertIn("_scratch/topic-42", reply)
        self.assertIn("deleted", reply)
        self.assertIn("_scratch/topic-43", reply)

    def test_a_dirty_scratch_git_repo_is_kept_and_reported(self):
        repo = self.scratch(44)
        git(repo, "init", "-q")
        git(repo, "config", "user.name", "Test")
        git(repo, "config", "user.email", "test@example.invalid")
        (repo / "tracked.txt").write_text("kept\n", encoding="utf-8")
        # Untracked/uncommitted edits make it dirty.
        old_time = time.time() - 30 * 86400
        os.utime(repo, (old_time, old_time))
        preview = self.cleanup("preview")
        self.assertTrue(repo.exists())
        self.assertIn("kept: uncommitted changes", preview)
        reply = self.cleanup()
        self.assertTrue(repo.exists())
        self.assertIn("kept: uncommitted changes", reply)

    def test_a_scratch_repo_with_unpushed_commits_is_kept_and_reported(self):
        repo = self.scratch(45)
        git(repo, "init", "-q")
        git(repo, "config", "user.name", "Test")
        git(repo, "config", "user.email", "test@example.invalid")
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        git(repo, "add", "a.txt")
        git(repo, "commit", "-qm", "local")
        old_time = time.time() - 30 * 86400
        os.utime(repo, (old_time, old_time))
        reply = self.cleanup()
        self.assertTrue(repo.exists())
        self.assertIn("kept: unpushed commits", reply)

    def test_a_symlinked_scratch_is_never_followed(self):
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        victim = outside / "keep.txt"
        victim.write_text("do not delete\n", encoding="utf-8")
        (self.root / "_scratch").symlink_to(outside, target_is_directory=True)
        reply = self.cleanup()
        self.assertTrue(victim.exists())
        self.assertTrue((self.root / "_scratch").is_symlink())
        self.assertIn("symlink not followed", reply)

    def test_a_symlinked_topic_folder_is_never_followed(self):
        scratch_root = self.root / "_scratch"
        scratch_root.mkdir()
        outside = Path(self._tmp.name) / "victim"
        outside.mkdir()
        victim = outside / "keep.txt"
        victim.write_text("safe\n", encoding="utf-8")
        link = scratch_root / "topic-46"
        link.symlink_to(outside, target_is_directory=True)
        reply = self.cleanup()
        self.assertTrue(victim.exists())
        self.assertTrue(link.is_symlink())
        self.assertIn("symlink not followed", reply)

    def test_remove_folder_guard_keeps_dirty_scratch_and_refuses_symlink(self):
        from swarmly.telegram.cleanup import FolderEntry
        dirty = self.scratch(48)
        git(dirty, "init", "-q")
        (dirty / "wip.txt").write_text("wip\n", encoding="utf-8")
        entry = FolderEntry(kind="scratch", path=dirty, base=self.root / "_scratch")
        ok, why = run(self.channel.cleanup_remove_folder(entry))
        self.assertFalse(ok)
        self.assertIn("uncommitted changes", why)
        self.assertTrue(dirty.exists())
        outside = Path(self._tmp.name) / "outside-link"
        outside.mkdir()
        victim = outside / "keep.txt"
        victim.write_text("safe\n", encoding="utf-8")
        link = self.root / "_scratch" / "topic-49"
        link.symlink_to(outside, target_is_directory=True)
        entry = FolderEntry(kind="scratch", path=link, base=self.root / "_scratch")
        ok, why = run(self.channel.cleanup_remove_folder(entry))
        self.assertFalse(ok)
        self.assertEqual(why, "symlink not followed")
        self.assertTrue(victim.exists())
        self.assertTrue(link.is_symlink())

    def test_safe_remove_never_follows_a_nested_symlink(self):
        from swarmly.telegram.projects import remove_tree_no_follow
        scratch = self.scratch(47)
        outside = Path(self._tmp.name) / "outside-nested"
        outside.mkdir()
        victim = outside / "keep.txt"
        victim.write_text("safe\n", encoding="utf-8")
        (scratch / "link").symlink_to(outside, target_is_directory=True)
        remove_tree_no_follow(scratch, self.root / "_scratch")
        self.assertFalse(scratch.exists())
        self.assertTrue(victim.exists())

    def test_removal_deletes_a_readonly_file_inside_scratch(self):
        from stat import S_IREAD
        scratch = self.scratch(56)
        locked = scratch / "locked.txt"
        locked.write_text("x\n", encoding="utf-8")
        os.chmod(locked, S_IREAD)
        self._age(scratch)
        reply = self.cleanup()
        self.assertFalse(scratch.exists(), reply)
        self.assertIn("deleted", reply)

    def test_cleanup_replies_show_relative_paths_never_host_paths(self):
        old = self.scratch(42)
        (old / "work.txt").write_text("x\n", encoding="utf-8")
        self._age(old)
        repo = real_repo(self.root / "app")
        wt = make_worktree(repo, 12)
        self.channel = make_channel(make_config(
            adapter={"type": "echo", "cwd": str(self.root)},
            projects={"app": {"repo": REPO, "cwd": str(repo), "topics": [12],
                              "worktrees": True,
                              "members": {"Hermes": {"roles": ["coordinator"]}}}}))
        preview = self.cleanup("preview")
        reply = self.cleanup()
        for text in (preview, reply):
            self.assertNotIn(str(self.root), text)
            self.assertNotIn(str(Path(self._tmp.name)), text)
            self.assertIn("_scratch/topic-42", text)
            self.assertIn("app/.swarmly-worktrees/topic-12", text)
        self.assertFalse(old.exists())
        self.assertTrue(wt.exists())

    def test_worktree_outside_adapter_cwd_is_still_shown_without_a_host_path(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        repo = real_repo(self.root / "elsewhere" / "app")
        wt = make_worktree(repo, 12)
        self.channel = make_channel(make_config(
            adapter={"type": "echo", "cwd": str(workspace)},
            projects={"app": {"repo": REPO, "cwd": str(repo), "topics": [12],
                              "worktrees": True,
                              "members": {"Hermes": {"roles": ["coordinator"]}}}}))
        preview = self.cleanup("preview")
        self.assertTrue(wt.exists())
        self.assertNotIn(str(self.root), preview)
        self.assertNotIn(str(Path(self._tmp.name)), preview)
        self.assertIn("app/.swarmly-worktrees/topic-12", preview)

    def test_old_scratch_over_depth_cap_is_kept_not_deleted(self):
        scratch = self.scratch(42)
        deep = scratch
        for i in range(12):
            deep = deep / f"level-{i}"
        deep.mkdir(parents=True)
        (deep / "work.txt").write_text("x\n", encoding="utf-8")
        self._age(scratch)
        reply = self.cleanup()
        self.assertTrue(scratch.exists())
        self.assertIn("kept: walk limit reached", reply)
        self.assertIn("_scratch/topic-42", reply)
        self.assertNotIn(str(self.root), reply)

    def test_old_scratch_over_entry_cap_is_kept_not_deleted(self):
        scratch = self.scratch(42)
        bulk = scratch / "many"
        bulk.mkdir()
        for i in range(1100):
            (bulk / f"f{i}.txt").write_text("", encoding="utf-8")
        self._age(scratch)
        reply = self.cleanup()
        self.assertTrue(scratch.exists())
        self.assertIn("kept: walk limit reached", reply)
        self.assertIn("_scratch/topic-42", reply)
        self.assertNotIn(str(self.root), reply)

    def test_walk_skips_git_internals_and_enters_heavy_dirs_bounded(self):
        git_repo = self._git_repo(self.scratch(43))
        git(git_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        internals = git_repo / ".git" / "objects" / "many"
        internals.mkdir(parents=True)
        for i in range(1100):
            (internals / f"obj{i}").write_text("", encoding="utf-8")
        # The dirtiness walk now enters heavy dirs; bounded by the caps, a tree over the
        # depth cap is kept, never deleted (#877).
        scratch = self.scratch(42)
        deep = scratch / "node_modules"
        for i in range(12):
            deep = deep / f"level-{i}"
        deep.mkdir(parents=True)
        (deep / "work.txt").write_text("x\n", encoding="utf-8")
        self._age(scratch)
        self._age(git_repo)
        reply = self.cleanup()
        self.assertFalse(git_repo.exists(), reply)
        self.assertTrue(scratch.exists(), reply)
        self.assertIn("kept: walk limit reached", reply)

    def test_dirty_checkout_under_venv_src_is_kept_and_reported(self):
        scratch = self.scratch(54)
        clone = self._git_repo(scratch / ".venv" / "src" / "pkg", dirty=True)
        self._age(scratch)
        reply = self.cleanup()
        self.assertTrue(clone.exists(), reply)
        self.assertIn("kept: uncommitted changes in .venv/src/pkg", reply)
        self.assertIn("_scratch/topic-54", reply)
        self.assertNotIn(str(self.root), reply)

    def test_scandir_iteration_error_is_kept_and_does_not_crash(self):
        from swarmly.telegram import projects as projects_mod
        from swarmly.telegram.projects import folder_size, scratch_folder_problem

        scratch = self.scratch(55)
        (scratch / "work.txt").write_text("x\n", encoding="utf-8")
        (scratch / "more.txt").write_text("y\n", encoding="utf-8")
        self._age(scratch)
        real = projects_mod.os.scandir
        target = scratch.resolve()

        class Flaky:
            def __init__(self, inner):
                self.inner = inner

            def __iter__(self):
                count = 0
                for entry in self.inner:
                    if count:
                        raise OSError("readdir failed")
                    count += 1
                    yield entry

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()

            def close(self):
                close = getattr(self.inner, "close", None)
                if callable(close):
                    close()

        def flaky_scandir(path):
            inner = real(path)
            try:
                same = Path(path).resolve() == target
            except OSError:
                same = False
            return Flaky(inner) if same else inner

        with mock.patch.object(projects_mod.os, "scandir", flaky_scandir):
            try:
                self.assertTrue(scratch_folder_problem(scratch))
            except OSError as exc:
                self.fail(f"scratch_folder_problem propagated OSError: {exc}")
            try:
                self.assertGreaterEqual(folder_size(scratch), 0)
            except OSError as exc:
                self.fail(f"folder_size propagated OSError: {exc}")
        with mock.patch.object(projects_mod.os, "scandir", flaky_scandir):
            reply = self.cleanup()
        self.assertTrue(scratch.exists())
        self.assertIn("kept: could not read folder", reply)
        self.assertIn("_scratch/topic-55", reply)
        self.assertNotIn(str(self.root), reply)

    def test_scandir_open_error_is_kept_and_does_not_crash(self):
        from swarmly.telegram import projects as projects_mod
        from swarmly.telegram.projects import scratch_folder_problem

        scratch = self.scratch(56)
        (scratch / "work.txt").write_text("x\n", encoding="utf-8")
        self._age(scratch)
        real = projects_mod.os.scandir
        target = scratch.resolve()

        def failing(path):
            try:
                same = Path(path).resolve() == target
            except OSError:
                same = False
            if same:
                raise OSError("open failed")
            return real(path)

        with mock.patch.object(projects_mod.os, "scandir", failing):
            try:
                self.assertTrue(scratch_folder_problem(scratch))
            except OSError as exc:
                self.fail(f"scratch_folder_problem propagated OSError: {exc}")
        with mock.patch.object(projects_mod.os, "scandir", failing):
            reply = self.cleanup()
        self.assertTrue(scratch.exists())
        self.assertIn("kept: could not read folder", reply)
        self.assertIn("_scratch/topic-56", reply)

    def test_entry_stat_error_is_kept_and_does_not_crash(self):
        from swarmly.telegram import projects as projects_mod
        from swarmly.telegram.projects import scratch_folder_problem

        scratch = self.scratch(57)
        (scratch / "x.txt").write_text("x\n", encoding="utf-8")
        self._age(scratch)
        target = scratch.resolve()

        class BadEntry:
            name = "x.txt"
            path = str(scratch / "x.txt")

            def is_dir(self, *, follow_symlinks=True):
                raise OSError("stat failed")

            def stat(self, *, follow_symlinks=True):
                raise OSError("stat failed")

        class BadIterator:
            def __iter__(self):
                yield BadEntry()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()

            def close(self):
                pass

        real = projects_mod.os.scandir

        def bad_scandir(path):
            try:
                same = Path(path).resolve() == target
            except OSError:
                same = False
            return BadIterator() if same else real(path)

        with mock.patch.object(projects_mod.os, "scandir", bad_scandir), \
                mock.patch.object(projects_mod, "_is_link", return_value=False):
            try:
                self.assertTrue(scratch_folder_problem(scratch))
            except OSError as exc:
                self.fail(f"scratch_folder_problem propagated OSError: {exc}")

    def test_folder_size_skips_heavy_dirs_and_is_bounded(self):
        from swarmly.telegram.projects import folder_size
        folder = self.root / "sized"
        folder.mkdir()
        (folder / "keep.txt").write_bytes(b"x" * 10)
        for heavy in ("node_modules", ".venv", ".git"):
            (folder / heavy).mkdir()
            (folder / heavy / "big.bin").write_bytes(b"y" * 100000)
        self.assertEqual(folder_size(folder), 10)
        many = folder / "many"
        many.mkdir()
        for i in range(1100):
            (many / f"f{i}").write_bytes(b"z" * 10)
        self.assertLess(folder_size(folder), 10 + 1100 * 10)

    def test_age_cleanup_keeps_dirty_scratch_logs_and_lists_it(self):
        dirty = self._git_repo(self.scratch(44), dirty=True)
        self._age(dirty)
        with self.assertLogs("swarmly.telegram.cleanup", level="WARNING") as caught:
            reply = self.cleanup()
        self.assertTrue(dirty.exists())
        self.assertIn("kept: uncommitted changes", reply)
        self.assertIn("_scratch/topic-44", reply)
        self.assertNotIn(str(self.root), reply)
        self.assertTrue(any("uncommitted changes" in line for line in caught.output),
                        caught.output)

    def test_removal_failure_reply_never_leaks_host_paths(self):
        old = self.scratch(45)
        self._age(old)
        from swarmly.telegram import channel as channel_mod

        def boom(path, root):
            raise OSError(f"refusing to remove outside {Path(root).resolve()}: "
                          f"{Path(path).resolve()}")

        with mock.patch.object(channel_mod, "remove_tree_no_follow", boom):
            reply = self.cleanup()
        self.assertTrue(old.exists())
        self.assertIn("_scratch/topic-45", reply)
        self.assertNotIn(str(self.root), reply)
        self.assertNotIn(str(Path(self._tmp.name)), reply)

    def test_scratch_days_zero_disables_age_cleanup_and_negative_is_refused(self):
        old = self.scratch(42)
        old_time = time.time() - 30 * 86400
        os.utime(old, (old_time, old_time))
        self.channel._owed_overrides["scratch_days"] = 0.0
        self.cleanup()
        self.assertTrue(old.exists())
        from swarmly.telegram.config import ConfigError
        from tests.test_telegram_channel import make_config
        with self.assertRaises(ConfigError):
            make_config(limits={"scratch_days": -1})

    def test_scratch_days_command_and_dashboard_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(adapter={"type": "echo", "cwd": tmp},
                              limits={"scratch_days": 14})
            cfg.source_path = Path(tmp) / "config.yaml"
            from swarmly.telegram.commands import is_command_reply
            channel = make_channel(cfg)
            self.assertEqual(channel.scratch_days(), 14.0)
            run(channel.handle_event(admin("/scratch_days@HermesBot")))
            show = channel._test_sender.last
            self.assertIn("scratch_days=14", show)
            self.assertTrue(is_command_reply(show), show)
            run(channel.handle_event(admin("/scratch_days@HermesBot 3")))
            self.assertEqual(channel.scratch_days(), 3.0)
            set_text = next(m["text"] for m in reversed(channel._test_sender.sent)
                            if "scratch_days=3" in m["text"])
            self.assertTrue(is_command_reply(set_text), set_text)
            run(channel.handle_event(admin("/scratch_days@HermesBot -1")))
            bad = channel._test_sender.last
            self.assertIn("kept scratch_days=3", bad)
            self.assertTrue(is_command_reply(bad), bad)
            run(channel.handle_event(admin("/scratch_days@HermesBot 1 2")))
            usage = channel._test_sender.last
            self.assertIn("/scratch_days takes", usage)
            self.assertTrue(is_command_reply(usage), usage)
            refusal = channel._owed_setting_command(
                "scratch_days",
                event("/scratch_days@HermesBot 5", author_id=999999,
                      username="other", is_bot=False, thread_id=None, message_id=2))
            self.assertIn("only the admin can change scratch_days", refusal)
            self.assertTrue(is_command_reply(refusal), refusal)
            # Persisted across a restart, and 'default' returns to config.yaml.
            again = make_channel(cfg)
            self.assertEqual(again.scratch_days(), 3.0)
            run(again.handle_event(admin("/scratch_days@HermesBot default")))
            self.assertEqual(again.scratch_days(), 14.0)
            default_text = next(
                (m["text"] for m in reversed(again._test_sender.sent)
                 if "goes back to scratch_days=14" in m["text"]), "")
            self.assertIn("goes back to scratch_days=14", default_text)
            self.assertTrue(is_command_reply(default_text), default_text)
            # Dashboard parity: one control, one settings-form field.
            self.assertIsNotNone(ct.control("bot.scratch_days"))
            self.assertEqual(authority.tier_of("bot.scratch_days"), authority.Tier.TUNE)
            self.assertIn("bot.scratch_days", channel.control_actions())
            view = channel.web_controls()
            self.assertTrue(any(row["action"] == "bot.scratch_days"
                                for row in view["controls"]))
            form = next(row for row in again.web_controls()["controls"]
                        if row["action"] == "bot.settings")
            fields = {f["key"]: f for f in form["settings"]["Hermes"]}
            self.assertIn("scratch_days", fields)
            self.assertEqual(fields["scratch_days"]["value"], "14")
            self.assertEqual(fields["scratch_days"]["choices"],
                             [["7", "7"], ["14", "14"], ["30", "30"], ["0", "0"]])


    def test_desk_settings_form_reports_unknown_scratch_days_as_empty(self):
        from swarmly.telegram.desk.actions import DeskActions
        from swarmly.telegram.snapshot import Snapshot
        fields = {f["key"]: f for f in DeskActions._settings_fields(
            Snapshot(alias="Peer", state="idle"))}
        self.assertEqual(fields["scratch_days"]["value"], "")


class TestProjectWorktreesCleanup(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = real_repo(self.root / "app")
        self.state = self.root / "state"
        self.state.mkdir()
        self.channel = _make_store_channel(
            tmp_dir=self.state, alias="Hermes", bot_name="HermesBot",
            role="coordinator", group=FakeGroup(StoreClock()),
            projects={"app": {"repo": REPO, "cwd": str(self.repo), "topics": [12, 13],
                              "worktrees": True,
                              "members": {"Hermes": {"roles": ["coordinator"]}}}},
            fake_add_clone=False)
        self.channel.is_coordinator = lambda *a, **k: True
        run(self.channel.state_link.store.start())

    def tearDown(self):
        self._tmp.cleanup()

    def project(self, command, thread_id=12):
        return run(self.channel._handle_project(admin(command, thread_id=thread_id)))

    def test_unbind_removes_a_clean_worktree_and_keeps_a_dirty_one_reported(self):
        clean = make_worktree(self.repo, 12)
        dirty = make_worktree(self.repo, 13)
        # Bind topic 13 first so the config project is still present after topic 12 unbinds?
        # Both topics come from the config project; unbind one at a time.
        (dirty / "wip.txt").write_text("uncommitted\n", encoding="utf-8")
        reply = self.project("/project unbind app", thread_id=13)
        self.assertTrue(clean.exists())
        self.assertTrue(dirty.exists())
        self.assertIn("kept", reply)
        self.assertIn("uncommitted changes", reply)
        reply = self.project("/project unbind app", thread_id=12)
        self.assertFalse(clean.exists())
        self.assertNotIn(str(clean), git(self.repo, "worktree", "list").stdout)
        self.assertIn("Removed worktree", reply)

    def _deliver_peer_note(self, peer, text: str) -> None:
        from swarmly.telegram.channel import ChannelEvent
        run(peer.handle_event(ChannelEvent(
            text=text, chat_id=GROUP, author_id=999, author_username="HermesBot",
            author_is_bot=True, message_id=901)))

    def test_unbind_tells_peers_to_drop_their_own_worktrees(self):
        wt = make_worktree(self.repo, 12)
        peer_repo = real_repo(self.root / "peer-app")
        peer_wt = make_worktree(peer_repo, 12)
        peer = make_channel(make_config(
            adapter={"type": "echo", "cwd": str(self.root)},
            projects={"app": {"repo": REPO, "cwd": str(peer_repo), "topics": [12],
                              "worktrees": True,
                              "members": {"Hermes": {"roles": ["coordinator"]}}}}))
        reply = self.project("/project unbind app", thread_id=12)
        self.assertIn("Removed worktree", reply)
        self.assertFalse(wt.exists())
        notes = [m["text"] for m in self.channel._test_sender.sent
                 if "intent=WORKTREE_GONE" in m["text"]]
        self.assertEqual(len(notes), 1)
        self.assertIn("ref=app:12", notes[0])
        self.assertTrue(peer_wt.exists())
        self._deliver_peer_note(peer, notes[0])
        self.assertFalse(peer_wt.exists())
        self.assertNotIn(str(peer_wt), git(peer_repo, "worktree", "list").stdout)

    def test_archive_tells_peers_to_drop_clean_worktrees_and_keep_dirty_ones(self):
        make_worktree(self.repo, 12)
        make_worktree(self.repo, 13)
        peer_repo = real_repo(self.root / "peer-archive")
        peer_clean = make_worktree(peer_repo, 12)
        peer_dirty = make_worktree(peer_repo, 13)
        (peer_dirty / "wip.txt").write_text("wip\n", encoding="utf-8")
        peer = make_channel(make_config(
            adapter={"type": "echo", "cwd": str(self.root)},
            projects={"app": {"repo": REPO, "cwd": str(peer_repo), "topics": [12, 13],
                              "worktrees": True,
                              "members": {"Hermes": {"roles": ["coordinator"]}}}}))
        self.project("/project archive app")
        notes = [m["text"] for m in self.channel._test_sender.sent
                 if "intent=WORKTREE_GONE" in m["text"]]
        self.assertEqual(len(notes), 2)
        refs = sorted(n.split("ref=")[1].split()[0] for n in notes)
        self.assertEqual(refs, ["app:12", "app:13"])
        for note in notes:
            self._deliver_peer_note(peer, note)
        self.assertFalse(peer_clean.exists())
        self.assertTrue(peer_dirty.exists())

    def test_stale_or_wrong_worktree_gone_changes_nothing_and_logs(self):
        from swarmly.telegram.channel import ChannelEvent, Envelope, MessageType, format_message

        peer_repo = real_repo(self.root / "peer-app-stale")
        other_repo = real_repo(self.root / "peer-other")
        wt_app_12 = make_worktree(peer_repo, 12)
        wt_other = make_worktree(other_repo, 12)
        peer = make_channel(make_config(
            adapter={"type": "echo", "cwd": str(self.root)},
            projects={
                "app": {"repo": REPO, "cwd": str(peer_repo), "topics": [10],
                        "worktrees": True,
                        "members": {"Hermes": {"roles": ["coordinator"]}}},
                "other": {"repo": "eeftychiou/other", "cwd": str(other_repo), "topics": [12],
                          "worktrees": True,
                          "members": {"Hermes": {"roles": ["coordinator"]}}},
            }))

        def send_wg(ref: str, msg_id: int) -> None:
            line = format_message(Envelope(
                type=MessageType.NOTE, to="*", intent="WORKTREE_GONE", ref=ref))
            run(peer.handle_event(ChannelEvent(
                text=line, chat_id=GROUP, author_id=999, author_username="CodexBot",
                author_is_bot=True, message_id=msg_id)))

        with self.assertLogs("swarmly.telegram", level="INFO") as caught:
            send_wg("app:12", 911)
            send_wg("unknown:12", 912)
            send_wg("app:10", 913)
        self.assertTrue(wt_app_12.exists(), "app's topic-12 worktree must not be dropped when topic 12 is bound to other")
        self.assertTrue(wt_other.exists(), "worktree for another project must not be dropped")
        said = "\n".join(caught.output)
        self.assertIn("ignoring WORKTREE_GONE ref='app:12' from Codex: topic 12 is bound to other here", said)
        self.assertIn("ignoring WORKTREE_GONE ref='unknown:12' from Codex: unknown project", said)
        self.assertIn("ignoring WORKTREE_GONE ref='app:10' from Codex: no local worktree", said)

    def test_worktree_gone_drops_when_receiver_already_applied_unbind(self):
        from swarmly.telegram.channel import ChannelEvent, Envelope, MessageType, format_message

        peer_repo = real_repo(self.root / "peer-app-already-unbound")
        wt_unbound = make_worktree(peer_repo, 12)
        peer = make_channel(make_config(
            adapter={"type": "echo", "cwd": str(self.root)},
            projects={
                "app": {"repo": REPO, "cwd": str(peer_repo), "topics": [],
                        "worktrees": True,
                        "members": {"Hermes": {"roles": ["coordinator"]}}},
            }))
        line = format_message(Envelope(
            type=MessageType.NOTE, to="*", intent="WORKTREE_GONE", ref="app:12"))
        run(peer.handle_event(ChannelEvent(
            text=line, chat_id=GROUP, author_id=999, author_username="CodexBot",
            author_is_bot=True, message_id=914)))
        self.assertFalse(wt_unbound.exists())

    def test_a_dirty_active_worktree_is_kept_and_reported_in_cleanup_listing(self):
        wt = make_worktree(self.repo, 12)
        (wt / "wip.txt").write_text("uncommitted\n", encoding="utf-8")
        reply = run(self.channel.cleanup.handle_args(["preview"], is_admin=True,
                                                     chat_id=GROUP))
        self.assertTrue(wt.exists())
        self.assertIn("kept: uncommitted changes", reply)

    def test_deleting_a_project_topic_removes_its_worktree(self):
        class Bot:
            async def delete_forum_topic(self, chat_id, message_thread_id):
                return True

        wt = make_worktree(self.repo, 12)
        self.channel.bot = Bot()
        self.channel.topics.remember(GROUP, 12, "Project topic")
        reply = run(self.channel.cleanup.handle_args(
            ["topic", "12"], is_admin=True, chat_id=GROUP))
        self.assertFalse(wt.exists())
        self.assertNotIn(str(wt), git(self.repo, "worktree", "list").stdout)
        self.assertIn("deleted 1 topic(s)", reply)
        self.assertIn("worktree", reply)

    def test_archive_removes_clean_worktrees_and_reports_dirty_ones(self):
        clean = make_worktree(self.repo, 12)
        dirty = make_worktree(self.repo, 13)
        (dirty / "wip.txt").write_text("uncommitted\n", encoding="utf-8")
        reply = self.project("/project archive app")
        self.assertFalse(clean.exists())
        self.assertTrue(dirty.exists())
        self.assertIn("kept", reply)
        self.assertIn("uncommitted changes", reply)
        self.assertTrue(dirty.exists())


class TestDeletedTopicFolders(OrphanChannelCase):
    class Bot:
        async def delete_forum_topic(self, chat_id, message_thread_id):
            return True

    def test_deleting_a_topic_removes_its_scratch_folder(self):
        folder = self.scratch(42)
        self.channel.bot = self.Bot()
        self.channel.topics.remember(GROUP, 42, "Orphan")
        reply = self.cleanup("topic", "42")
        self.assertFalse(folder.exists())
        self.assertIn("deleted 1 topic(s)", reply)
        self.assertIn("scratch", reply)

    def test_deleting_a_topic_reports_its_scratch_folder_relative(self):
        folder = self.scratch(42)
        self.channel.bot = self.Bot()
        self.channel.topics.remember(GROUP, 42, "Orphan")
        reply = self.cleanup("topic", "42")
        self.assertFalse(folder.exists())
        self.assertIn("_scratch/topic-42", reply)
        self.assertNotIn(str(self.root), reply)
        self.assertNotIn(str(Path(self._tmp.name)), reply)

    def test_deleting_a_topic_keeps_a_dirty_scratch_folder_and_reports_it(self):
        folder = self.scratch(43)
        git(folder, "init", "-q")
        (folder / "wip.txt").write_text("wip\n", encoding="utf-8")
        self.channel.bot = self.Bot()
        self.channel.topics.remember(GROUP, 43, "Orphan dirty")
        reply = self.cleanup("topic", "43")
        self.assertTrue(folder.exists())
        self.assertIn("kept: uncommitted changes", reply)


    def test_nested_clone_with_uncommitted_work_is_kept_and_reported(self):
        scratch = self.scratch(51)
        clone = self._git_repo(scratch / "app", dirty=True)
        self._age(scratch)
        reply = self.cleanup()
        self.assertTrue(clone.exists())
        self.assertIn("kept: uncommitted changes in app", reply)

    def test_nested_clone_with_unpushed_commits_is_kept_and_reported(self):
        scratch = self.scratch(52)
        clone = self._git_repo(scratch / "app")
        self._age(scratch)
        reply = self.cleanup()
        self.assertTrue(clone.exists())
        self.assertIn("kept: unpushed commits in app", reply)

    def test_clean_nested_clone_is_removed(self):
        scratch = self.scratch(53)
        upstream = Path(self._tmp.name) / "upstream.git"
        seed = self.root / "seed"
        seed.mkdir()
        git(seed, "init", "-q")
        git(seed, "checkout", "-q", "-b", "main")
        git(seed, "config", "user.name", "Test")
        git(seed, "config", "user.email", "test@example.invalid")
        (seed / "a.txt").write_text("a\n", encoding="utf-8")
        git(seed, "add", "a.txt")
        git(seed, "commit", "-qm", "init")
        git(self.root, "init", "--bare", "-q", str(upstream))
        git(upstream, "symbolic-ref", "HEAD", "refs/heads/main")
        git(seed, "remote", "add", "origin", str(upstream))
        git(seed, "push", "-q", "-u", "origin", "main")
        git(scratch, "clone", "-q", str(upstream), "app")
        self.assertTrue((scratch / "app" / ".git").exists())
        self._age(scratch)
        reply = self.cleanup()
        self.assertFalse(scratch.exists(), reply)
        self.assertIn("deleted", reply)

    def test_nested_git_link_keeps_scratch_folder(self):
        scratch = self.scratch(54)
        clone = scratch / "app"
        clone.mkdir()
        outside = Path(self._tmp.name) / "outside-git"
        outside.mkdir()
        (clone / ".git").symlink_to(outside, target_is_directory=True)
        self._age(scratch)
        reply = self.cleanup()
        self.assertTrue(clone.exists())
        self.assertIn("kept: uncommitted changes in app", reply)

    def test_deleting_a_topic_keeps_a_nested_dirty_clone(self):
        folder = self.scratch(46)
        clone = self._git_repo(folder / "app", dirty=True)
        self.channel.bot = self.Bot()
        self.channel.topics.remember(GROUP, 46, "Orphan nested")
        reply = self.cleanup("topic", "46")
        self.assertTrue(clone.exists())
        self.assertIn("kept: uncommitted changes in app", reply)

    def test_reparse_point_stat_is_a_link(self):
        from types import SimpleNamespace
        from swarmly.telegram.projects import _stat_is_link
        self.assertTrue(_stat_is_link(SimpleNamespace(st_mode=0o120000)))
        self.assertTrue(_stat_is_link(
            SimpleNamespace(st_mode=0o040000, st_file_attributes=0x400)))
        self.assertFalse(_stat_is_link(
            SimpleNamespace(st_mode=0o040000, st_file_attributes=0)))
        self.assertFalse(_stat_is_link(SimpleNamespace(st_mode=0o100000)))

    def test_a_symlinked_worktrees_root_is_never_followed(self):
        outside = Path(self._tmp.name) / "outside-worktrees"
        victim = outside / "topic-12" / "keep.txt"
        victim.parent.mkdir(parents=True)
        victim.write_text("safe\n", encoding="utf-8")
        repo = real_repo(self.root / "app")
        link = repo / ".swarmly-worktrees"
        link.symlink_to(outside, target_is_directory=True)
        self.channel = make_channel(make_config(
            adapter={"type": "echo", "cwd": str(self.root)},
            projects={"app": {"repo": REPO, "cwd": str(repo), "topics": [12],
                              "worktrees": True,
                              "members": {"Hermes": {"roles": ["coordinator"]}}}}))
        reply = self.cleanup()
        self.assertTrue(victim.exists())
        self.assertIn("symlink not followed", reply)
        from swarmly.telegram.projects import remove_worktree_folder
        ok, why = remove_worktree_folder(repo, link / "topic-12")
        self.assertFalse(ok)
        self.assertEqual(why, "symlink not followed")
        self.assertTrue(victim.exists())


@unittest.skipUnless(os.name == "nt", "Windows directory junctions")
class TestWindowsJunctionCleanup(OrphanChannelCase):
    def _junction(self, target: Path, link: Path) -> None:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))

    def test_a_windows_junction_inside_scratch_is_never_followed(self):
        scratch = self.scratch(50)
        outside = Path(self._tmp.name) / "outside-junction"
        outside.mkdir()
        victim = outside / "keep.bin"
        victim.write_bytes(b"x" * 4096)
        link = scratch / "link"
        self._junction(outside, link)
        self._age(scratch)
        preview = self.cleanup("preview")
        self.assertTrue(victim.exists())
        self.assertIn("_scratch/topic-50", preview)
        self.assertNotIn("4.0 KB", preview)
        reply = self.cleanup()
        self.assertTrue(victim.exists())
        self.assertTrue(outside.exists())
        self.assertFalse(link.exists())
        self.assertFalse(scratch.exists())
        self.assertIn("deleted", reply)

    def test_a_windows_junctioned_scratch_root_is_never_followed(self):
        outside = Path(self._tmp.name) / "outside-root"
        outside.mkdir()
        victim = outside / "keep.txt"
        victim.write_text("safe\n", encoding="utf-8")
        scratch_root = self.root / "_scratch"
        self._junction(outside, scratch_root)
        reply = self.cleanup()
        self.assertTrue(victim.exists())
        self.assertTrue((scratch_root / "keep.txt").exists())
        self.assertIn("symlink not followed", reply)


class TestWhereDisabledProject(unittest.TestCase):
    def test_where_never_names_scratch_for_a_disabled_project_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir = root / "app"
            project_dir.mkdir()
            cfg = make_config(adapter={"type": "echo", "cwd": str(root)},
                              projects={"app": {"repo": REPO, "cwd": str(project_dir),
                                                "topics": [12], "enabled": False}})
            channel = make_channel(cfg)
            reply = channel._command_reply("where", admin("/where@HermesBot", thread_id=12))
            self.assertNotIn("_scratch", reply)
            self.assertIn(str(project_dir.resolve()), reply)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
