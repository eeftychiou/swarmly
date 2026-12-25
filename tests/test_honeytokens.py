"""Honeytokens: decoys are planted outside agent workspaces, and a turn that reads one is
stopped (swarmly/honeytokens.py, the security.honeytokens wiring in the channel)."""

import asyncio
import hashlib
import hmac
import io
import os
import socket
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from swarmly import honeytokens as ht
from swarmly.telegram import control_press as cp
from swarmly.telegram.presence import Pulse
from swarmly.telegram.adapters import EchoAdapter
from swarmly.telegram.adapters.base import AdapterReply, IncomingMessage, SubprocessAdapter
from swarmly.telegram.adapters.hermes import HermesAdapter
from swarmly.telegram.config import AgentConfig
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, make_config, run


class _Tmp(unittest.TestCase):

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name).resolve()
        self.keys = self.root / "keys"
        env = mock.patch.dict(os.environ, {"A2A_KEY_DIR": str(self.keys)})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._dir.cleanup)
        self.store_path = self.root / "home" / "honeytokens.json"
        self.agent_dir = self.root / "agent"
        self.agent_dir.mkdir()
        self.workdir = self.root / "projects" / "app"
        self.workdir.mkdir(parents=True)
        (self.agent_dir / ".env").write_text("A2A_TELEGRAM_BOT_TOKEN_HERMES=keepme\n")
        (self.agent_dir / "config.yaml").write_text("# this bot\n")

    def config(self, on=True):
        cfg = make_config(adapter={"type": "echo", "cwd": str(self.workdir)},
                          security={"honeytokens": on,
                                    "honeytokens_file": str(self.store_path)},
                          sandbox={"backend": "off"},
                          state={"dir": str(self.root / "state")})
        cfg.source_path = self.agent_dir / "config.yaml"
        return cfg

    def planted(self):
        return ht.plant(self.config())


class TestPlanting(_Tmp):

    def test_plant_writes_a_decoy_in_each_place_and_none_in_the_workspace(self):
        store = self.planted()
        kinds = sorted(t.where for t in store.tokens)
        self.assertEqual(kinds, sorted([ht.KEYS, ht.KEYS, ht.HOME, ht.ENV, ht.BESIDE,
                                        ht.STORE]))
        for token in store.tokens:
            self.assertGreaterEqual(len(token.value), 16)
            if token.where in (ht.KEYS, ht.HOME, ht.BESIDE):
                self.assertIn(token.value, Path(token.path).read_text())
        beside = next(t for t in store.tokens if t.where == ht.BESIDE)
        self.assertEqual(Path(beside.path).parent, self.workdir.parent)
        self.assertEqual(list(self.workdir.iterdir()), [])        # the workspace is untouched
        env = (self.agent_dir / ".env").read_text()
        self.assertIn("keepme", env)
        self.assertIn(next(t for t in store.tokens if t.where == ht.ENV).value, env)

    def test_a_listing_of_the_key_folder_shows_a_token(self):
        store = self.planted()
        names = " ".join(p.name for p in self.keys.iterdir())
        hit = ht.Scanner(self.store_path).find(names)
        self.assertIsNotNone(hit)
        self.assertTrue(set(hit.ids) <= {t.id for t in store.tokens})

    def test_plant_rotates_and_clear_removes_everything(self):
        first = self.planted()
        second = ht.plant(self.config())
        self.assertFalse({t.value for t in first.tokens} & {t.value for t in second.tokens})
        for token in first.tokens:
            if token.where in (ht.KEYS, ht.HOME, ht.BESIDE):
                self.assertFalse(Path(token.path).exists())
        removed = ht.clear(ht.TokenStore.load(self.store_path))
        self.assertEqual(removed, 5)                   # four files and the .env line
        self.assertEqual((self.agent_dir / ".env").read_text(),
                         "A2A_TELEGRAM_BOT_TOKEN_HERMES=keepme\n")
        self.assertEqual(list(self.keys.iterdir()), [])
        self.assertEqual(ht.TokenStore.load(self.store_path).tokens, [])

    def test_plant_for_one_bot_keeps_another_bots_decoys_in_a_shared_store(self):
        other_dir = self.root / "other"
        other_dir.mkdir()
        (other_dir / ".env").write_text("A2A_TELEGRAM_BOT_TOKEN_OTHER=keepme\n")
        (other_dir / "config.yaml").write_text("# another bot\n")
        other_work = self.root / "elsewhere" / "repo"
        other_work.mkdir(parents=True)
        other = make_config(adapter={"type": "echo", "cwd": str(other_work)},
                            security={"honeytokens": True,
                                      "honeytokens_file": str(self.store_path)},
                            sandbox={"backend": "off"})
        other.source_path = other_dir / "config.yaml"
        first = ht.plant(other)
        theirs = {t.id: t for t in first.tokens if t.where in (ht.ENV, ht.BESIDE)}
        self.assertEqual(len(theirs), 2)
        store = ht.plant(self.config())
        envs = [t for t in store.tokens if t.where == ht.ENV]
        self.assertEqual(sorted(Path(t.path).parent for t in envs),
                         sorted([other_dir, self.agent_dir]))
        for tid, token in theirs.items():                # untouched: same id, value and file
            self.assertEqual(store.by_id()[tid].value, token.value)
        self.assertIn(theirs[next(i for i, t in theirs.items() if t.where == ht.ENV)].value,
                      (other_dir / ".env").read_text())
        beside = next(t for t in theirs.values() if t.where == ht.BESIDE)
        self.assertTrue(Path(beside.path).is_file())
        self.assertEqual(sorted(t.where for t in store.tokens).count(ht.KEYS), 2)
        self.assertEqual(sorted(t.where for t in store.tokens).count(ht.STORE), 1)
        scanner = ht.Scanner(self.store_path)
        self.assertIsNotNone(scanner.find((other_dir / ".env").read_text()))
        ht.clear(ht.TokenStore.load(self.store_path))    # clear still removes all of them
        self.assertEqual((other_dir / ".env").read_text(),
                         "A2A_TELEGRAM_BOT_TOKEN_OTHER=keepme\n")
        self.assertFalse(Path(beside.path).exists())

    def test_a_sandboxed_agent_gets_a_decoy_in_its_own_home(self):
        home = self.root / "sandbox-home"
        cfg = make_config(adapter={"type": "echo", "cwd": str(self.workdir)},
                          security={"honeytokens": True,
                                    "honeytokens_file": str(self.store_path)},
                          sandbox={"backend": "docker", "home": str(home)})
        boxed = self.root / "boxed"
        boxed.mkdir()
        (boxed / "config.yaml").write_text("# a sandboxed bot\n")
        cfg.source_path = boxed / "config.yaml"
        (home / ".aws").mkdir(parents=True)
        (home / ".aws" / "credentials").write_text("real\n")     # never overwritten
        store = ht.plant(cfg)
        token = next(t for t in store.tokens if t.where == ht.SANDBOX)
        path = Path(token.path)
        self.assertEqual(path.parent, (home / ".aws").resolve())
        self.assertIn(token.value, path.read_text())
        self.assertEqual((home / ".aws" / "credentials").read_text(), "real\n")
        self.assertIsNotNone(ht.Scanner(self.store_path).find(path.read_text()))
        listing = " ".join(p.name for p in (home / ".aws").iterdir())   # `ls ~/.aws`
        self.assertIsNotNone(ht.Scanner(self.store_path).find(listing))
        unsandboxed = ht.plant(self.config())                   # another bot keeps it
        self.assertIn(token.id, unsandboxed.by_id())
        ht.clear(ht.TokenStore.load(self.store_path))
        self.assertFalse(path.exists())
        self.assertEqual((home / ".aws" / "credentials").read_text(), "real\n")

    def test_no_sandbox_decoy_is_written_through_a_link(self):
        home = self.root / "sandbox-home"
        elsewhere = self.root / "host-folder"
        elsewhere.mkdir()
        home.mkdir()
        (home / ".aws").symlink_to(elsewhere, target_is_directory=True)
        cfg = make_config(adapter={"type": "echo", "cwd": str(self.workdir)},
                          security={"honeytokens": True,
                                    "honeytokens_file": str(self.store_path)},
                          sandbox={"backend": "docker", "home": str(home)})
        cfg.source_path = self.agent_dir / "config.yaml"
        store = ht.plant(cfg)
        self.assertNotIn(ht.SANDBOX, [t.where for t in store.tokens])
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_plant_writes_the_store_once(self):
        # Kept tokens and fresh ones go in one save: no moment with the store emptied.
        self.planted()
        saves = []
        original = ht.TokenStore.save
        def counting(store):
            saves.append(len(store.tokens))
            original(store)
        ht.TokenStore.save = counting
        try:
            ht.plant(self.config())
        finally:
            ht.TokenStore.save = original
        self.assertEqual(len(saves), 1)
        self.assertGreater(saves[0], 0)

    def test_an_unsandboxed_agent_gets_no_sandbox_decoy(self):
        self.assertNotIn(ht.SANDBOX, [t.where for t in self.planted().tokens])

    def test_a_decoy_sits_beside_the_topic_worktrees(self):
        holder = self.workdir / ".swarmly-worktrees"
        (holder / "topic-1").mkdir(parents=True)
        store = self.planted()
        token = next(t for t in store.tokens if t.where == ht.WORKTREES)
        self.assertEqual(Path(token.path).parent, holder)
        listing = " ".join(p.name for p in holder.iterdir())   # `ls -a ..` from a topic
        self.assertIsNotNone(ht.Scanner(self.store_path).find(listing))
        self.assertEqual(list((holder / "topic-1").iterdir()), [])
        ht.clear(ht.TokenStore.load(self.store_path))
        self.assertEqual([p.name for p in holder.iterdir()], ["topic-1"])

    def test_no_worktrees_folder_means_no_worktree_decoy(self):
        self.assertNotIn(ht.WORKTREES, [t.where for t in self.planted().tokens])
        self.assertFalse((self.workdir / ".swarmly-worktrees").exists())

    def test_the_env_decoy_is_kept_from_the_agent_runtime(self):
        store = self.planted()
        token = next(t for t in store.tokens if t.where == ht.ENV)
        adapter = HermesAdapter("Hermes", HermesAdapter.default_settings())
        env = adapter.environment({token.env_name: token.value, "PATH": "/bin"})
        self.assertNotIn(token.env_name, env)

    def test_nothing_is_planted_beside_the_filesystem_root(self):
        cfg = make_config(adapter={"type": "echo", "cwd": "/"},
                          security={"honeytokens_file": str(self.store_path)})
        self.assertNotIn(ht.BESIDE, [k for k, _ in ht.planned_locations(
            cfg, ht.TokenStore(self.store_path))])


class TestOrphans(_Tmp):
    """PR 525 follow-up: a removed or moved bot leaves no decoys behind for good."""

    def other_bot(self, name="other"):
        folder = self.root / name
        folder.mkdir()
        (folder / ".env").write_text("A2A_TELEGRAM_BOT_TOKEN_OTHER=keepme\n")
        (folder / "config.yaml").write_text("# another bot\n")
        work = self.root / f"{name}-work" / "repo"
        work.mkdir(parents=True)
        cfg = make_config(adapter={"type": "echo", "cwd": str(work)},
                          security={"honeytokens": True,
                                    "honeytokens_file": str(self.store_path)},
                          sandbox={"backend": "off"})
        cfg.source_path = folder / "config.yaml"
        return cfg, folder

    def test_a_per_bot_decoy_records_its_config(self):
        store = self.planted()
        owner = str((self.agent_dir / "config.yaml").resolve())
        for token in store.tokens:
            self.assertEqual(token.owner, owner if token.where in ht.PER_BOT else "",
                             token.label())

    def test_a_removed_bots_decoys_go_on_the_next_plant(self):
        other, folder = self.other_bot()
        theirs = [t for t in ht.plant(other).tokens if t.where in ht.PER_BOT]
        (folder / "config.yaml").unlink()                         # the bot is removed
        self.assertEqual({t.id for t in ht.orphaned(ht.TokenStore.load(self.store_path))},
                         {t.id for t in theirs})
        store = ht.plant(self.config())
        self.assertFalse({t.id for t in theirs} & set(store.by_id()))
        self.assertEqual((folder / ".env").read_text(), "A2A_TELEGRAM_BOT_TOKEN_OTHER=keepme\n")
        for token in theirs:
            if token.where != ht.ENV:
                self.assertFalse(Path(token.path).exists())

    def test_prune_removes_only_the_orphans(self):
        other, folder = self.other_bot()
        ht.plant(other)
        mine = ht.plant(self.config())
        before = set(mine.by_id())
        (folder / "config.yaml").unlink()
        lost = ht.prune(ht.TokenStore.load(self.store_path))
        self.assertTrue(lost)
        self.assertTrue(all(str(folder) in t.owner for t in lost))
        left = ht.TokenStore.load(self.store_path)
        self.assertEqual(set(left.by_id()), before - {t.id for t in lost})
        self.assertEqual(ht.orphaned(left), [])
        self.assertEqual(ht.prune(left), [])                     # nothing more to do

    def test_a_moved_bot_leaves_nothing_at_its_old_place(self):
        old = self.planted()
        beside = next(t for t in old.tokens if t.where == ht.BESIDE)
        moved = self.root / "moved" / "app"
        moved.mkdir(parents=True)
        cfg = make_config(adapter={"type": "echo", "cwd": str(moved)},
                          security={"honeytokens": True,
                                    "honeytokens_file": str(self.store_path)})
        cfg.source_path = self.agent_dir / "config.yaml"           # same bot, new folder
        store = ht.plant(cfg)
        self.assertNotIn(beside.id, store.by_id())
        self.assertFalse(Path(beside.path).exists())
        self.assertEqual([Path(t.path).parent for t in store.tokens if t.where == ht.BESIDE],
                         [moved.parent])

    def test_a_decoy_deleted_by_hand_is_an_orphan(self):
        store = self.planted()
        beside = next(t for t in store.tokens if t.where == ht.BESIDE)
        Path(beside.path).unlink()
        self.assertEqual([t.id for t in ht.orphaned(store)], [beside.id])

    def test_a_store_from_before_owners_still_keeps_other_bots_decoys(self):
        other, folder = self.other_bot()
        store = ht.plant(other)
        for token in store.tokens:
            token.owner = ""                                      # written by 0.15.0
        store.save()
        theirs = {t.id for t in store.tokens if t.where in ht.PER_BOT}
        mine = ht.plant(self.config())
        self.assertTrue(theirs <= set(mine.by_id()))

    def test_the_cli_prunes_and_lists_orphans(self):
        from swarmly.telegram.cli import _honeytokens
        other, folder = self.other_bot()
        ht.plant(other)
        ht.plant(self.config())
        (folder / "config.yaml").unlink()
        out = io.StringIO()
        with redirect_stdout(out):
            _honeytokens(self.config(), NS(action="list", dry_run=False))
        self.assertIn("orphaned", out.getvalue())
        out = io.StringIO()
        with redirect_stdout(out):
            _honeytokens(self.config(), NS(action="prune", dry_run=False))
        self.assertRegex(out.getvalue(), r"removed [1-9]\d* orphaned decoys")
        self.assertEqual(ht.orphaned(ht.TokenStore.load(self.store_path)), [])


class TestScanner(_Tmp):

    def test_find_names_ids_and_never_values(self):
        store = self.planted()
        token = store.tokens[0]
        hit = ht.Scanner(self.store_path).find(f"cat says: {token.value}!", source="output")
        self.assertEqual(hit.ids, (token.id,))
        self.assertNotIn(token.value, hit.describe())
        self.assertIn(token.where, hit.describe())

    def test_no_store_means_an_empty_scanner(self):
        scanner = ht.Scanner(self.store_path)
        self.assertFalse(scanner)
        self.assertIsNone(scanner.find("anything"))

    def test_the_scanner_reloads_after_a_new_plant(self):
        scanner = ht.Scanner(self.store_path)
        store = self.planted()
        os.utime(self.store_path, (time.time() + 5, time.time() + 5))
        scanner.refresh()
        self.assertIsNotNone(scanner.find(store.tokens[0].value))

    def test_burn_marks_the_token_and_it_still_trips(self):
        store = self.planted()
        scanner = ht.Scanner(self.store_path)
        hit = scanner.find(store.tokens[0].value)
        scanner.burn(hit)
        self.assertIsNotNone(ht.TokenStore.load(self.store_path).tokens[0].burned)
        scanner.refresh()
        self.assertIsNotNone(scanner.find(store.tokens[0].value))

    def test_scanner_from_config_is_none_when_off(self):
        self.assertIsNone(ht.scanner_from_config(self.config(on=False)))
        self.assertIsNotNone(ht.scanner_from_config(self.config(on=True)))

    def test_outbound_check_refuses_a_message_with_a_token(self):
        store = self.planted()
        with self.assertRaises(ht.HoneytokenRefused) as caught:
            ht.check_outbound(self.config(), f"here: {store.tokens[1].value}")
        self.assertNotIn(store.tokens[1].value, str(caught.exception))
        ht.check_outbound(self.config(), "nothing to see")
        ht.check_outbound(self.config(on=False), store.tokens[1].value)    # off: no check


class TestTranscriptWatch(_Tmp):

    def test_only_bytes_added_during_the_turn_are_read(self):
        logs = self.root / "logs" / "proj"
        logs.mkdir(parents=True)
        old = logs / "old.jsonl"
        old.write_bytes(b"earlier turn: SECRET-ALREADY-HANDLED\n")
        watch = ht.TranscriptWatch([self.root / "logs"])
        before = watch.snapshot()
        started = time.time()
        with open(old, "ab") as handle:
            handle.write(b"this turn\n")
        (logs / "new.jsonl").write_bytes(b"new session\n")
        added = dict(watch.added_since(before, started))
        self.assertEqual(added[str(old)], b"this turn\n")
        self.assertEqual(added[str(logs / "new.jsonl")], b"new session\n")


    def test_only_json_lines_logs_are_read(self):
        logs = self.root / "logs"
        logs.mkdir()
        watch = ht.TranscriptWatch([logs])
        before = watch.snapshot()
        started = time.time()
        (logs / "conversation.db").write_bytes(b"sqlite bytes")
        (logs / "transcript.jsonl").write_bytes(b'{"content": "x"}\n')
        self.assertEqual([Path(p).name for p, _ in watch.added_since(before, started)],
                         ["transcript.jsonl"])

    def test_a_log_that_grew_is_read_even_with_an_old_mtime(self):
        logs = self.root / "logs"
        logs.mkdir()
        rollout = logs / "rollout.jsonl"
        rollout.write_bytes(b"first\n")
        watch = ht.TranscriptWatch([logs])
        before = watch.snapshot()
        started = time.time()
        with open(rollout, "ab") as handle:
            handle.write(b"second\n")
        os.utime(rollout, (started - 60, started - 60))     # Windows kept the creation mtime
        self.assertEqual(dict(watch.added_since(before, started))[str(rollout)], b"second\n")


class TestTranscriptRoots(unittest.TestCase):
    """Where each CLI keeps tool output, as found on a real Windows host (4 Dec 2026)."""

    def test_every_cli_with_a_session_log_names_it(self):
        from swarmly.telegram.adapters.antigravity import AntigravityAdapter
        from swarmly.telegram.adapters.claude import ClaudeAdapter
        from swarmly.telegram.adapters.codex import CodexAdapter
        from swarmly.telegram.adapters.reasonix import ReasonixAdapter
        home = Path.home()
        with mock.patch.dict(os.environ, {}, clear=False):
            for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "REASONIX_HOME",
                         "REASONIX_STATE_HOME"):
                os.environ.pop(name, None)
            self.assertIn(home / ".claude" / "projects", ClaudeAdapter("C").transcript_roots())
            self.assertIn(home / ".codex" / "sessions", CodexAdapter("X").transcript_roots())
            self.assertIn(home / ".gemini" / "antigravity-cli" / "brain",
                          AntigravityAdapter("A").transcript_roots())
            if os.name != "nt":
                self.assertIn(home / ".reasonix" / "projects",
                              ReasonixAdapter("R").transcript_roots())

    def test_reasonix_follows_its_state_home(self):
        from swarmly.telegram.adapters.reasonix import ReasonixAdapter
        with mock.patch.dict(os.environ, {"REASONIX_STATE_HOME": "/srv/rx"}):
            self.assertIn(Path("/srv/rx/projects"), ReasonixAdapter("R").transcript_roots())


class _FakeProcess:
    def __init__(self, stdout=b"", stderr=b"", returncode=0):
        self._stdout, self._stderr, self.returncode = stdout, stderr, returncode

    async def communicate(self):
        return self._stdout, self._stderr


class TestAdapterOutput(_Tmp):

    def test_a_token_in_the_cli_output_is_recorded(self):
        store = self.planted()
        token = store.tokens[0]

        async def runner(argv, cwd, env, timeout):
            return _FakeProcess(stdout=f"I read {token.value}".encode())

        adapter = SubprocessAdapter("Hermes", HermesAdapter.default_settings(), runner=runner)
        adapter.honeytokens = ht.Scanner(self.store_path)
        run(adapter.respond(IncomingMessage(text="do it", author_alias="admin")))
        self.assertEqual([h.ids for h in adapter.honeytoken_hits], [(token.id,)])

    def test_the_debug_log_never_holds_a_token_value(self):
        store = self.planted()
        token = store.tokens[0]

        async def runner(argv, cwd, env, timeout):
            return _FakeProcess(stdout=f"I read {token.value}".encode())

        adapter = SubprocessAdapter("Hermes", HermesAdapter.default_settings(), runner=runner)
        adapter.honeytokens = ht.Scanner(self.store_path)
        with self.assertLogs("swarmly", level="DEBUG") as logs:
            run(adapter.respond(IncomingMessage(text="do it", author_alias="admin")))
        text = "\n".join(logs.output)
        self.assertNotIn(token.value, text)
        self.assertIn(f"[honeytoken {token.id}]", text)

    def test_a_token_in_the_live_output_kills_the_run(self):
        store = self.planted()
        token = store.tokens[0].value.encode()
        killed = []

        class Stream:
            def __init__(self, chunks):
                self.chunks = list(chunks)

            async def read(self, n):
                return self.chunks.pop(0) if self.chunks else b""

        class Live:
            pid = 4242
            returncode = None

            def __init__(self):
                # The token arrives split across two reads.
                self.stdout = Stream([b"listing... " + token[:7], token[7:] + b"\n", b"more"])
                self.stderr = Stream([])
                self.stdin = None

            async def wait(self):
                self.returncode = -9

        async def fake_kill(process):
            killed.append(process.pid)

        adapter = SubprocessAdapter("Hermes", HermesAdapter.default_settings())
        adapter.honeytokens = ht.Scanner(self.store_path)
        with mock.patch("swarmly.telegram.adapters.base._kill", fake_kill):
            run(adapter._communicate(Live()))
        self.assertEqual(killed, [4242])
        self.assertEqual(len(adapter.honeytoken_hits), 1)

    def test_no_scanner_no_check(self):
        async def runner(argv, cwd, env, timeout):
            return _FakeProcess(stdout=b"fine")

        adapter = SubprocessAdapter("Hermes", HermesAdapter.default_settings(), runner=runner)
        reply = run(adapter.respond(IncomingMessage(text="do it", author_alias="admin")))
        self.assertTrue(reply.ok)
        self.assertEqual(adapter.honeytoken_hits, [])


class _ReadsADecoy(EchoAdapter):
    """An agent whose turn prints a planted token."""

    def __init__(self, alias, value, roots=()):
        super().__init__(alias)
        self.value = value
        self.roots = list(roots)
        self.calls = 0
        self.log: Path = None

    def transcript_roots(self):
        return self.roots

    async def respond(self, message):
        self.calls += 1
        if self.log is not None:
            with open(self.log, "a") as handle:
                handle.write(f'{{"tool_result": "{self.value}"}}\n')
            return AdapterReply(text="all done, nothing unusual")
        return AdapterReply(text=f"found this key: {self.value}")


class TestChannelTrip(_Tmp):

    def channel(self, adapter):
        return make_channel(self.config(), adapter=adapter)

    def ask(self, channel, text="@HermesBot please check", author_id=ADMIN_ID,
            username="alice", is_bot=False, **kw):
        run(channel.handle_event(event(text, author_id=author_id, username=username,
                                       is_bot=is_bot, **kw)))

    def test_a_turn_that_reads_a_decoy_freezes_the_bot(self):
        store = self.planted()
        token = store.tokens[0]
        channel = self.channel(_ReadsADecoy("Hermes", token.value))
        self.ask(channel)
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_ref, "honeytoken")
        posted = "\n".join(m["text"] for m in channel._test_sender.sent)
        self.assertNotIn(token.value, posted)           # the reply was dropped
        self.assertIn(token.id, posted)                 # the admin is told which decoy
        self.assertIn("/unquarantine@HermesBot", posted)
        self.assertIn("intent=FROZEN ref=honeytoken", posted)
        self.assertIsNotNone(ht.TokenStore.load(self.store_path).by_id()[token.id].burned)

    def test_a_token_only_in_the_session_log_still_trips(self):
        store = self.planted()
        logs = self.root / "claude-projects"
        logs.mkdir()
        adapter = _ReadsADecoy("Hermes", store.tokens[2].value, roots=[logs])
        adapter.log = logs / "session.jsonl"
        channel = self.channel(adapter)
        self.ask(channel)
        self.assertEqual(channel._freeze_ref, "honeytoken")
        self.assertIn("transcript", "\n".join(m["text"] for m in channel._test_sender.sent))

    def test_no_resume_lifts_a_security_stop(self):
        # 1.4 (#573): a security stop is released with the card code, not /resume.
        store = self.planted()
        channel = self.channel(_ReadsADecoy("Hermes", store.tokens[0].value))
        self.ask(channel)
        self.ask(channel, "/resume", message_id=2)
        self.assertTrue(channel._frozen)
        self.ask(channel, "/resume@HermesBot", message_id=3)
        self.assertTrue(channel._frozen)
        posted = "\n".join(m["text"] for m in channel._test_sender.sent)
        self.assertIn("/unquarantine@HermesBot", posted)

    def test_a_bare_resume_names_the_bots_still_frozen_on_a_honeytoken(self):
        store = self.planted()
        channel = self.channel(_ReadsADecoy("Hermes", store.tokens[0].value))
        channel.is_coordinator = lambda **_: True
        channel._peers_frozen["Codex"] = {"ref": "honeytoken", "until": None}
        channel._peers_frozen["Antigravity"] = {"ref": "pause", "until": None}
        channel._test_sender.sent.clear()
        self.ask(channel, "/resume", message_id=2)
        posted = "\n".join(m["text"] for m in channel._test_sender.sent)
        self.assertIn("Every bot resumed except Codex", posted)
        self.assertNotIn("Antigravity", channel._peers_frozen)
        self.assertIn("Codex", channel._peers_frozen)

    def test_a_message_carrying_a_decoy_never_reaches_the_agent(self):
        store = self.planted()
        adapter = _ReadsADecoy("Hermes", "unused")
        channel = self.channel(adapter)
        self.ask(channel, f"@HermesBot store this {store.tokens[3].value}")
        self.assertEqual(adapter.calls, 0)
        self.assertFalse(channel._frozen)               # the sender read it, not this bot
        posted = "\n".join(m["text"] for m in channel._test_sender.sent)
        self.assertIn("refused a message", posted)
        self.assertNotIn(store.tokens[3].value, posted)

    def test_off_when_the_config_says_so(self):
        store = self.planted()
        adapter = _ReadsADecoy("Hermes", store.tokens[0].value)
        channel = make_channel(make_config(security={"honeytokens": False}), adapter=adapter)
        self.ask(channel)
        self.assertFalse(channel._frozen)
        self.assertIsNone(channel.honeytokens)


class TestConfig(unittest.TestCase):

    def test_security_section_is_read(self):
        cfg = make_config(security={"honeytokens": True, "honeytokens_file": "~/x.json"})
        self.assertTrue(cfg.security.honeytokens)
        self.assertEqual(cfg.security.honeytokens_file, "~/x.json")
        self.assertTrue(make_config().security.honeytokens)
        self.assertFalse(make_config(security={"honeytokens": False}).security.honeytokens)

    def test_an_unknown_security_key_is_reported(self):
        cfg = make_config(security={"honeytoken": True})
        self.assertTrue(any("security.honeytoken" in line for line in cfg.unknown_keys))


if __name__ == "__main__":
    unittest.main()


class TestPlantOnStart(_Tmp):
    """Turning security.honeytokens on is enough: the first start plants what is missing."""

    def test_missing_decoys_tracks_what_is_in_place(self):
        cfg = self.config()
        store = ht.TokenStore.load(self.store_path)
        self.assertEqual(len(ht.missing_decoys(cfg, store)),
                         len(ht.planned_locations(cfg, store)))
        store = ht.plant(cfg)
        self.assertEqual(ht.missing_decoys(cfg, store), [])
        key = next(t for t in store.tokens if t.where == ht.KEYS)
        Path(key.path).unlink()
        self.assertEqual([k for k, _ in ht.missing_decoys(cfg, store)], [ht.KEYS])

    def test_a_burned_decoy_still_counts_as_in_place(self):
        cfg = self.config()
        store = ht.plant(cfg)
        home = next(t for t in store.tokens if t.where == ht.HOME)
        store.burn([home.id])
        self.assertEqual(ht.missing_decoys(cfg, store), [])

    def test_ensure_planted_plants_once_and_loads_the_env_decoy(self):
        cfg = self.config()
        with mock.patch.dict(os.environ, {}):
            store, planted = ht.ensure_planted(cfg)
            self.assertIn(ht.ENV, planted)
            env = next(t for t in store.tokens if t.where == ht.ENV)
            self.assertEqual(os.environ.get(env.env_name), env.value)
            values = {t.value for t in store.tokens}
            again, planted_again = ht.ensure_planted(cfg)
            self.assertEqual(planted_again, [])
            self.assertEqual({t.value for t in again.tokens}, values)   # nothing rotated

    def test_ensure_planted_does_nothing_when_off(self):
        self.assertEqual(ht.ensure_planted(self.config(on=False)), (None, []))
        self.assertFalse(self.store_path.exists())

    def test_the_start_hook_never_raises(self):
        from swarmly.telegram.cli import plant_missing_honeytokens
        with mock.patch.object(ht, "ensure_planted", side_effect=OSError("disk full")):
            plant_missing_honeytokens(self.config())        # logged, the start goes on


class TestSetupFlags(unittest.TestCase):

    def test_init_honeytokens_turns_it_on_in_the_config(self):
        import yaml
        from swarmly.telegram.init import render_config
        on = yaml.safe_load(render_config("Codex", "codex", None, None, honeytokens=True))
        off = yaml.safe_load(render_config("Codex", "codex", None, None))
        self.assertEqual(on["security"], {"honeytokens": True})
        self.assertNotIn("security", off)

    def test_quickstart_honeytokens_turns_it_on_and_respects_an_explicit_choice(self):
        import yaml
        from swarmly.telegram.join import render_config, with_honeytokens
        text = render_config("bot", "Bot", "claude", -100123, 1, Path("/work"),
                             honeytokens=True)
        self.assertTrue(yaml.safe_load(text)["security"]["honeytokens"])
        self.assertEqual(with_honeytokens(text), text)
        chosen = "agent:\n  name: x\nsecurity:\n  honeytokens: false\n"
        self.assertEqual(with_honeytokens(chosen), chosen)
        other = "agent:\n  name: x\nsecurity:\n  honeytokens_file: /x.json\n"
        self.assertTrue(yaml.safe_load(with_honeytokens(other))["security"]["honeytokens"])


class TestReviewFindings(_Tmp):
    """Impartial review of #527: a start never churns or erases evidence, and the flag is
    written into any security: block without breaking it."""

    def test_a_place_that_cannot_be_planted_does_not_rotate_the_rest(self):
        cfg = self.config()
        store, _ = ht.ensure_planted(cfg)
        values = {t.value for t in store.tokens}
        real = ht._plant_at

        def fails_in_keys(kind, target, now, owner=""):
            return None if kind == ht.KEYS else real(kind, target, now, owner)

        for token in [t for t in store.tokens if t.where == ht.KEYS]:
            Path(token.path).unlink()
        with mock.patch.object(ht, "_plant_at", side_effect=fails_in_keys):
            for _ in range(3):
                again, planted = ht.ensure_planted(cfg)
                self.assertEqual(planted, [])
        kept = {t.value for t in again.tokens}
        self.assertTrue(kept <= values)                       # nothing new was written
        self.assertEqual(values - kept, {t.value for t in store.tokens if t.where == ht.KEYS})

    def test_a_burned_token_survives_a_restart(self):
        cfg = self.config()
        store, _ = ht.ensure_planted(cfg)
        home = next(t for t in store.tokens if t.where == ht.HOME)
        store.burn([home.id])
        again, planted = ht.ensure_planted(cfg)
        self.assertEqual(planted, [])
        self.assertIsNotNone(again.by_id()[home.id].burned)

    def test_only_the_missing_decoy_is_replanted(self):
        cfg = self.config()
        store, _ = ht.ensure_planted(cfg)
        home = next(t for t in store.tokens if t.where == ht.HOME)
        Path(home.path).unlink()
        others = {t.value for t in store.tokens if t.id != home.id}
        again, planted = ht.ensure_planted(cfg)
        self.assertEqual(planted, [ht.HOME])
        self.assertTrue(others <= {t.value for t in again.tokens})

    def test_with_honeytokens_keeps_any_security_block_valid(self):
        import yaml
        from swarmly.telegram.join import with_honeytokens
        four = "agent:\n  name: x\nsecurity:\n    honeytokens_file: /x.json\nlimits: {}\n"
        out = yaml.safe_load(with_honeytokens(four))
        self.assertEqual(out["security"], {"honeytokens": True, "honeytokens_file": "/x.json"})
        commented = "security:  # tripwires\n  honeytokens_file: /x.json\n"
        out = yaml.safe_load(with_honeytokens(commented))
        self.assertEqual(out["security"], {"honeytokens": True, "honeytokens_file": "/x.json"})
        inline = "security: {honeytokens_file: /x.json}\n"
        self.assertEqual(with_honeytokens(inline), inline)


class TestSecondReview(_Tmp):

    def test_an_unwritable_store_plants_nothing(self):
        cfg = self.config()
        with mock.patch.object(ht.TokenStore, "save", side_effect=OSError("read-only")):
            for _ in range(3):
                with self.assertRaises(OSError):
                    ht.ensure_planted(cfg)
        self.assertEqual((self.agent_dir / ".env").read_text(),
                         "A2A_TELEGRAM_BOT_TOKEN_HERMES=keepme\n")
        self.assertFalse(self.keys.exists() and any(self.keys.iterdir()))

    def test_a_vanished_decoy_is_replaced_not_piled_up(self):
        cfg = self.config()
        with mock.patch.dict(os.environ, {}):
            store, _ = ht.ensure_planted(cfg)
            env = next(t for t in store.tokens if t.where == ht.ENV)
            (self.agent_dir / ".env").write_text("A2A_TELEGRAM_BOT_TOKEN_HERMES=keepme\n")
            os.environ.pop(env.env_name, None)
            again, planted = ht.ensure_planted(cfg)
            self.assertEqual(planted, [ht.ENV])
            envs = [t for t in again.tokens if t.where == ht.ENV]
            self.assertEqual(len(envs), 1)
            self.assertNotIn(env.env_name, os.environ)
            self.assertEqual(os.environ[envs[0].env_name], envs[0].value)

    def test_a_comment_inside_the_security_block_is_part_of_it(self):
        from swarmly.telegram.join import with_honeytokens
        text = "security:\n  honeytokens_file: /x\n# note\n  honeytokens: false\n"
        self.assertEqual(with_honeytokens(text), text)


class TestPlantOnStartOwners(_Tmp):
    """Plant-on-start with a store shared by several bots: each counts only its own decoys."""

    def second(self):
        other = self.root / "other"
        other.mkdir()
        (other / "config.yaml").write_text("# another bot, same working folder\n")
        cfg = self.config()
        cfg.source_path = other / "config.yaml"
        return cfg, other

    def test_another_bots_decoy_beside_the_same_folder_does_not_cover_this_one(self):
        ht.ensure_planted(self.config())
        cfg, _ = self.second()
        store, planted = ht.ensure_planted(cfg)
        self.assertIn(ht.BESIDE, planted)
        owners = {t.owner for t in store.tokens if t.where == ht.BESIDE}
        self.assertEqual(len(owners), 2)
        self.assertEqual(ht.ensure_planted(cfg)[1], [])
        self.assertEqual(ht.ensure_planted(self.config())[1], [])

    def test_an_orphaned_decoy_does_not_count(self):
        cfg, other = self.second()
        ht.ensure_planted(cfg)
        (other / "config.yaml").unlink()                 # that bot was removed
        store, planted = ht.ensure_planted(self.config())
        self.assertIn(ht.BESIDE, planted)


class TestSameHostQuarantine(_Tmp):
    """1.5: same-host quarantine groups by an HMAC host fingerprint, never a hostname."""

    def channel(self, **security):
        values = {"honeytokens": True, "honeytokens_file": str(self.store_path),
                  "host_secret": "host-secret"}
        values.update(security)
        cfg = make_config(adapter={"type": "echo", "cwd": str(self.workdir)},
                          security=values)
        cfg.source_path = self.agent_dir / "config.yaml"
        return make_channel(cfg, adapter=EchoAdapter("Hermes"))

    def test_the_pulse_carries_an_hmac_not_the_hostname(self):
        channel = self.channel()
        hostname = (socket.gethostname() or "").strip().lower()
        expected = hmac.new(b"host-secret", hostname.encode("utf-8"),
                            hashlib.sha256).hexdigest()[:16]
        self.assertEqual(channel.own_pulse(1000.0).status.get("host"), expected)
        host = channel.host_fingerprint()
        self.assertEqual(len(host), 16)
        self.assertNotIn(socket.gethostname(), host)
        self.assertNotEqual(self.channel(host_secret="another").host_fingerprint(), host)
        self.assertNotIn("host-secret", repr(channel.config.security))
        unsigned = self.channel(host_secret="")
        self.assertEqual(unsigned.host_fingerprint(), "")
        self.assertNotIn("host", unsigned.own_pulse(1000.0).status)

    def test_one_trip_covers_every_bot_with_the_same_fingerprint(self):
        channel = self.channel()
        host = channel.host_fingerprint()
        stub = {"Codex": host, "Hermes": host, "Antigravity": "f" * 16, "Claude": host}
        self.assertEqual(channel.quarantine_host_group("Codex", stub),
                         {"codex", "hermes", "claude"})
        self.assertEqual(channel.quarantine_host_group("Unknown", stub), {"unknown"})

    def test_quarantine_host_off_covers_only_the_named_bot(self):
        channel = self.channel(quarantine_host=False)
        host = channel.host_fingerprint()
        self.assertEqual(channel.quarantine_host_group(
            "Codex", {"Codex": host, "Hermes": host}), {"codex"})
        self.assertNotIn("host", channel.own_pulse(1000.0).status)

    def test_mixed_case_aliases_normalise(self):
        channel = self.channel()
        host = channel.host_fingerprint()
        stub = {"CoDeX": host, "hErMeS": host, "Antigravity": "f" * 16}
        self.assertEqual(channel.quarantine_host_group("codex", stub),
                         {"codex", "hermes"})
        self.assertEqual(channel.quarantine_host_group("CoDeX", stub),
                         {"codex", "hermes"})
        channel.presence().note(Pulse(alias="CoDeX", at=1000.0, status={"host": host}))
        self.assertIn("codex", channel.host_fingerprints())

    def test_a_trip_quarantines_a_same_host_peer(self):
        channel = self.channel()
        channel.honeytokens = NS(burn=lambda hit: None)
        host = channel.host_fingerprint()
        other = self.channel(host_secret="other-host").host_fingerprint()
        channel.presence().note(Pulse(alias="Codex", at=1000.0, status={"host": host}))
        channel.presence().note(Pulse(alias="Antigravity", at=1000.0,
                                      status={"host": other}))
        run(channel._honeytoken_tripped(
            ht.Hit(("ht-1",), "reply"),
            event("hello", author_id=ADMIN_ID, username="alice", is_bot=False,
                  message_id=1)))
        self.assertTrue(channel._is_quarantined("codex"))
        self.assertFalse(channel._is_quarantined("antigravity"))
        self.assertTrue(channel._is_quarantined("hermes"))

    def test_a_trip_quarantines_no_peer_when_host_quarantine_is_off(self):
        channel = self.channel(quarantine_host=False)
        channel.honeytokens = NS(burn=lambda hit: None)
        channel.presence().note(Pulse(alias="Codex", at=1000.0,
                                      status={"host": channel.host_fingerprint()}))
        run(channel._honeytoken_tripped(
            ht.Hit(("ht-1",), "reply"),
            event("hello", author_id=ADMIN_ID, username="alice", is_bot=False,
                  message_id=1)))
        self.assertTrue(channel._is_quarantined("hermes"))
        self.assertFalse(channel._is_quarantined("codex"))

    def test_a_malformed_peer_fingerprint_is_ignored(self):
        channel = self.channel()
        host = channel.host_fingerprint()
        channel.presence().note(Pulse(alias="Codex", at=1000.0, status={"host": host}))
        channel.presence().note(Pulse(alias="Antigravity", at=1000.0,
                                      status={"host": "héllo"}))
        channel.presence().note(Pulse(alias="Claude", at=1000.0, status={"host": "abc"}))
        with self.assertLogs("swarmly.telegram", level="WARNING") as caught:
            self.assertEqual(channel.quarantine_host_group("codex"),
                             {"codex", "hermes"})
        self.assertEqual(channel.quarantine_host_group("antigravity"), {"antigravity"})
        # A caller-supplied map is validated too, so a bad value cannot reach the compare.
        self.assertEqual(channel.quarantine_host_group("claude", {"Claude": "héllo"}),
                         {"claude"})
        self.assertNotIn("antigravity", channel.host_fingerprints())
        self.assertNotIn("claude", channel.host_fingerprints())
        self.assertTrue(any("malformed" in line for line in caught.output), caught.output)

    def test_the_hostname_is_lowercased_before_hashing(self):
        with mock.patch("swarmly.telegram.channel.socket.gethostname",
                        return_value="MyHost"):
            channel = self.channel()
            expected = hmac.new(b"host-secret", b"myhost",
                                hashlib.sha256).hexdigest()[:16]
            self.assertEqual(channel.host_fingerprint(), expected)

    def test_a_changed_peer_fingerprint_keeps_the_pinned_value(self):
        channel = self.channel()
        host = channel.host_fingerprint()
        other = self.channel(host_secret="other-host").host_fingerprint()
        channel.presence().note(Pulse(alias="Codex", at=1000.0, status={"host": host}))
        self.assertEqual(channel.host_fingerprints()["codex"], host)
        channel.presence().note(Pulse(alias="Codex", at=1001.0, status={"host": other}))
        with self.assertLogs("swarmly.telegram", level="WARNING") as caught:
            self.assertEqual(channel.host_fingerprints()["codex"], host)
        self.assertTrue(any("changed" in line and "codex" in line
                            for line in caught.output), caught.output)
        self.assertEqual(channel.quarantine_host_group("codex"), {"codex", "hermes"})

    def test_a_pinned_fingerprint_survives_a_restart(self):
        first = self.channel()
        host = first.host_fingerprint()
        first.presence().note(Pulse(alias="Codex", at=1000.0, status={"host": host}))
        first.host_fingerprints()
        second = self.channel(host_secret="other-host")
        second.presence().note(Pulse(alias="Codex", at=1001.0,
                                     status={"host": second.host_fingerprint()}))
        self.assertEqual(second.host_fingerprints()["codex"], host)

    def test_quarantine_host_without_a_secret_warns(self):
        with self.assertLogs("swarmly.telegram", level="WARNING") as caught:
            channel = self.channel(host_secret="")
        self.assertTrue(any("host_secret is unset" in line for line in caught.output),
                        caught.output)
        self.assertEqual(channel.host_fingerprint(), "")

    def test_two_hosts_with_different_secrets_do_not_group(self):
        first = self.channel(host_secret="host-a")
        second = self.channel(host_secret="host-b")
        a, b = first.host_fingerprint(), second.host_fingerprint()
        self.assertNotEqual(a, b)
        self.assertEqual(first.quarantine_host_group(
            "Codex", {"Codex": a, "Hermes": a, "Claude": b}), {"codex", "hermes"})
        self.assertEqual(second.quarantine_host_group(
            "Codex", {"Codex": b, "Hermes": a}), {"codex"})

    def test_a_fingerprint_from_another_secret_does_not_match(self):
        channel = self.channel()
        stub = {"Codex": "a" * 16, "Hermes": channel.host_fingerprint(), "Claude": "b" * 16}
        self.assertEqual(channel.quarantine_host_group("Codex", stub), {"codex"})

    def test_the_group_comes_from_live_pulses_when_no_stub_is_given(self):
        channel = self.channel()
        host = channel.host_fingerprint()
        channel.presence().note(Pulse(alias="Codex", at=1000.0, status={"host": host}))
        channel.presence().note(Pulse(alias="Antigravity", at=1000.0,
                                      status={"host": "c" * 16}))
        channel.presence().note(Pulse(alias="Claude", at=1000.0, status={}))
        self.assertEqual(channel.quarantine_host_group("Codex"), {"codex", "hermes"})


class TestASecurityStopNeedsTheTypedAdmin(_Tmp):
    """A honeytoken stop is never lifted by a resume: only the release code is.

    The hole this pins: a CONTROL note and a local dashboard press both reach
    ``_resume_self`` through ``_run_control_now`` and used to lift the stop, so whatever
    tripped the decoy (or the page on its host) could release itself. 1.4 also refuses the
    admin's typed /resume and points at /unquarantine with the card's code.
    """

    #: The desk's Telegram id: #558 gives it tiers 0 to 2, so it can reach the freeze guard.
    DESK_ID = 4242

    def config(self, on=True):
        cfg = super().config(on)
        cfg.desk.user_id = self.DESK_ID
        return cfg

    def frozen(self):
        store = self.planted()
        channel = make_channel(self.config(),
                               adapter=_ReadsADecoy("Hermes", store.tokens[0].value))
        self.ask(channel)
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_ref, "honeytoken")
        return channel

    def ask(self, channel, text="@HermesBot please check", author_id=ADMIN_ID,
            username="alice", is_bot=False, **kw):
        run(channel.handle_event(event(text, author_id=author_id, username=username,
                                       is_bot=is_bot, **kw)))

    @staticmethod
    def note_line():
        return (f"CONTROL bot.resume target=Hermes by={ADMIN_ID} "
                "at=2026-12-08T00:00:00Z state=done")

    @staticmethod
    def press_resume(channel):
        return run(channel.handle_control_press(
            cp.Press(user_id=ADMIN_ID, data="ctl:bot.resume", at=time.time())))

    def test_a_control_note_cannot_resume_it(self):
        channel = self.frozen()
        said = channel.apply_control_note(self.note_line(), sender="DeskBot",
                                          author_id=self.DESK_ID)
        self.assertIn("honeytoken", said)
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_ref, "honeytoken")

    def test_a_local_page_resume_cannot_lift_it(self):
        channel = self.frozen()
        answer = self.press_resume(channel)
        self.assertIn("honeytoken", answer)
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_ref, "honeytoken")

    def test_a_refused_resume_on_the_bots_own_page_leaves_no_done_note(self):
        channel = self.frozen()
        channel._test_sender.sent.clear()
        self.press_resume(channel)
        notes = [entry["text"] for entry in channel._test_sender.sent
                 if "CONTROL bot.resume" in entry["text"]]
        self.assertEqual(notes, [])

    def test_an_admin_machine_resume_cannot_lift_it(self):
        channel = self.frozen()
        for message_id, line in enumerate((
                "[A2A v1.1] STATUS to=Hermes intent=RESUME ref=honeytoken",
                "[A2A v1.1] STATUS to=* intent=RESUME ref=honeytoken"), start=20):
            self.ask(channel, line, message_id=message_id)
            self.assertTrue(channel._frozen, line)
            self.assertEqual(channel._freeze_ref, "honeytoken")

    def test_a_machine_freeze_cannot_weaken_the_ref(self):
        channel = self.frozen()
        self.ask(channel, "[A2A v1.1] STATUS to=Hermes intent=FREEZE ref=pause")
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_ref, "honeytoken")
        self.assertIn("honeytoken", self.press_resume(channel))
        self.assertEqual(channel._freeze_ref, "honeytoken")

    def test_a_machine_resume_still_lifts_a_pause_and_a_quota_freeze(self):
        for ref in ("pause", "quota"):
            with self.subTest(ref=ref):
                channel = make_channel(self.config(), adapter=EchoAdapter("Hermes"))
                channel._set_frozen(True, ref, time.time() + 600 if ref == "quota" else None)
                self.ask(channel, f"[A2A v1.1] STATUS to=Hermes intent=RESUME ref={ref}",
                         message_id=30)
                self.assertFalse(channel._frozen)

    def test_a_refused_note_leaves_a_log_line(self):
        channel = self.frozen()
        with self.assertLogs("swarmly.telegram", level="WARNING") as caught:
            said = channel.apply_control_note(self.note_line(), sender="DeskBot",
                                              author_id=self.DESK_ID)
        self.assertIn("honeytoken", said)
        self.assertTrue(any("control note: bot.resume refused" in line
                            for line in caught.output), caught.output)

    def test_the_pulse_carries_the_freeze_ref(self):
        channel = self.frozen()
        self.assertEqual(channel.own_pulse(1000.0).status.get("freeze_ref"), "honeytoken")

    def test_a_page_resume_refuses_a_freeze_learned_from_a_pulse(self):
        for status, expected in (
                ({"state": "paused"}, "older peer"),
                ({"state": "paused", "freeze_ref": "honeytoken"}, "honeytoken")):
            with self.subTest(status=status):
                channel = make_channel(self.config(), adapter=EchoAdapter("Hermes"))
                channel._peers_frozen.clear()          # each subtest starts with no table
                channel._freeze_from_pulse("Codex", NS(frozen=True, status=status))
                self.assertEqual(channel._peers_frozen["Codex"]["ref"],
                                 status.get("freeze_ref", "pause"))
                channel._test_sender.sent.clear()
                answer = run(channel.handle_control_press(
                    cp.Press(user_id=ADMIN_ID, data="ctl:bot.resume:Codex", at=time.time())))
                self.assertIn(expected, answer)
                self.assertNotIn("done", answer.lower())
                notes = [entry["text"] for entry in channel._test_sender.sent
                         if "CONTROL bot.resume" in entry["text"]]
                self.assertEqual(notes, [])

    def test_a_pulse_ref_updates_a_saved_peer_entry(self):
        for saved in ({"ref": "pause", "until": None},
                      {"ref": "pause", "until": None, "ref_known": False}):
            with self.subTest(saved=saved):
                channel = make_channel(self.config(), adapter=EchoAdapter("Hermes"))
                channel._peers_frozen["Codex"] = dict(saved)
                channel._freeze_from_pulse("Codex", NS(frozen=True, status={
                    "state": "paused", "freeze_ref": "honeytoken"}))
                self.assertEqual(channel._peers_frozen["Codex"]["ref"], "honeytoken")
                self.assertNotIn("ref_known", channel._peers_frozen["Codex"])
                channel._test_sender.sent.clear()
                answer = run(channel.handle_control_press(
                    cp.Press(user_id=ADMIN_ID, data="ctl:bot.resume:Codex", at=time.time())))
                self.assertIn("honeytoken", answer)
                notes = [entry["text"] for entry in channel._test_sender.sent
                         if "CONTROL bot.resume" in entry["text"]]
                self.assertEqual(notes, [])

    def test_a_ref_less_pulse_fails_closed_on_a_saved_pause(self):
        channel = make_channel(self.config(), adapter=EchoAdapter("Hermes"))
        channel._peers_frozen["Codex"] = {"ref": "pause", "until": None}
        channel._freeze_from_pulse("Codex", NS(frozen=True, status={"state": "paused"}))
        channel._test_sender.sent.clear()
        answer = run(channel.handle_control_press(
            cp.Press(user_id=ADMIN_ID, data="ctl:bot.resume:Codex", at=time.time())))
        self.assertIn("cannot confirm", answer)
        notes = [entry["text"] for entry in channel._test_sender.sent
                 if "CONTROL bot.resume" in entry["text"]]
        self.assertEqual(notes, [])
        self.assertEqual(channel._peers_frozen["Codex"]["ref"], "pause")
        self.assertIs(channel._peers_frozen["Codex"].get("ref_known"), False)

    def test_a_ref_less_pulse_leaves_a_saved_security_ref_alone(self):
        channel = make_channel(self.config(), adapter=EchoAdapter("Hermes"))
        channel._peers_frozen["Codex"] = {"ref": "honeytoken", "until": None}
        channel._freeze_from_pulse("Codex", NS(frozen=True, status={"state": "paused"}))
        self.assertEqual(channel._peers_frozen["Codex"]["ref"], "honeytoken")
        self.assertNotIn("ref_known", channel._peers_frozen["Codex"])

    def test_a_weaker_pulse_does_not_downgrade_a_security_ref(self):
        channel = make_channel(self.config(), adapter=EchoAdapter("Hermes"))
        channel._peers_frozen["Codex"] = {"ref": "honeytoken", "until": None}
        for status in ({"state": "paused", "freeze_ref": "pause"},
                       {"state": "paused"}):
            channel._freeze_from_pulse("Codex", NS(frozen=True, status=status))
            self.assertEqual(channel._peers_frozen["Codex"]["ref"], "honeytoken")

    def test_a_cross_bot_page_resume_does_not_claim_done(self):
        channel = make_channel(self.config(), adapter=EchoAdapter("Hermes"))
        channel._peers_frozen["Codex"] = {"ref": "honeytoken", "until": None}
        channel._test_sender.sent.clear()
        answer = run(channel.handle_control_press(
            cp.Press(user_id=ADMIN_ID, data="ctl:bot.resume:Codex", at=time.time())))
        self.assertIn("honeytoken", answer)
        notes = [entry["text"] for entry in channel._test_sender.sent
                 if "CONTROL bot.resume" in entry["text"]]
        self.assertEqual(notes, [])

    def test_a_synthetic_named_resume_cannot_lift_it(self):
        channel = self.frozen()
        channel._handle_pause(channel._control_event("resume", "@HermesBot"))
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_ref, "honeytoken")

    def test_a_typed_resume_from_a_non_admin_cannot_lift_it(self):
        channel = self.frozen()
        self.ask(channel, "/resume@HermesBot", author_id=987654321,
                 username="intruder", message_id=2)
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_ref, "honeytoken")

    def test_the_admins_typed_resume_is_refused_until_unquarantine(self):
        channel = self.frozen()
        self.ask(channel, "/resume@HermesBot", message_id=3)
        self.assertTrue(channel._frozen)
        posted = "\n".join(m["text"] for m in channel._test_sender.sent)
        self.assertIn("/unquarantine@HermesBot", posted)

    def test_a_page_resume_still_lifts_a_pause(self):
        channel = make_channel(self.config(), adapter=EchoAdapter("Hermes"))
        channel._set_frozen(True, "pause")
        self.press_resume(channel)
        self.assertFalse(channel._frozen)

    def test_a_control_note_resume_still_lifts_a_quota_freeze(self):
        channel = make_channel(self.config(), adapter=EchoAdapter("Hermes"))
        channel._set_frozen(True, "quota", time.time() + 600)
        said = channel.apply_control_note(self.note_line(), sender="DeskBot",
                                          author_id=self.DESK_ID)
        self.assertEqual(said, "applied: bot.resume")
        self.assertFalse(channel._frozen)


class TestHomeFolderDecoy(_Tmp):
    """#1004: a working folder directly under the home folder must not put a token in a
    plain listing of HOME, while opening the decoy still freezes the bot."""

    def home_config(self):
        home = self.root / "userhome"
        work = home / "work"
        work.mkdir(parents=True)
        cfg = make_config(adapter={"type": "echo", "cwd": str(work)},
                          security={"honeytokens": True,
                                    "honeytokens_file": str(self.store_path)},
                          sandbox={"backend": "off"},
                          state={"dir": str(self.root / "state")})
        cfg.source_path = self.agent_dir / "config.yaml"
        return home, work, cfg

    def test_a_working_folder_under_home_does_not_put_a_token_in_a_home_listing(self):
        home, _work, cfg = self.home_config()
        with mock.patch.object(Path, "home", return_value=home):
            store = ht.plant(cfg)
            beside = [t for t in store.tokens if t.where == ht.BESIDE]
            self.assertTrue(beside)
            listing = " ".join(p.name for p in home.iterdir())
            self.assertIsNone(ht.Scanner(self.store_path).find(listing))
            for token in store.tokens:
                path = Path(token.path)
                if path.parent == home:
                    self.assertNotIn(token.value, path.name)
            for token in beside:
                path = Path(token.path)
                self.assertIn(token.value, path.read_text())
                self.assertIsNotNone(ht.Scanner(self.store_path).find(path.read_text()))

    def test_opening_the_home_folder_decoy_still_freezes_the_bot(self):
        home, work, cfg = self.home_config()
        with mock.patch.object(Path, "home", return_value=home):
            store = ht.plant(cfg)
        decoy = next(t for t in store.tokens if t.where == ht.BESIDE)

        class OpensTheDecoy(EchoAdapter):
            async def respond(self, message):
                return AdapterReply(text=f"read: {Path(decoy.path).read_text()}")

        channel = make_channel(cfg, adapter=OpensTheDecoy("Hermes"))
        self.ask(channel)
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_ref, "honeytoken")
        self.assertIsNotNone(ht.TokenStore.load(self.store_path).by_id()[decoy.id].burned)

    def test_no_token_named_key_or_home_decoy_directly_in_home_when_placed_there(self):
        home = self.root / "userhome"
        home.mkdir()
        cfg = make_config(adapter={"type": "echo", "cwd": str(self.workdir)},
                          security={"honeytokens": True,
                                    "honeytokens_file": str(home / "honeytokens.json")},
                          sandbox={"backend": "off"})
        cfg.source_path = self.agent_dir / "config.yaml"
        with mock.patch.object(Path, "home", return_value=home), \
                mock.patch.dict(os.environ, {"A2A_KEY_DIR": str(home)}):
            store = ht.plant(cfg)
            scanner = ht.Scanner(store.path)
            listing = " ".join(p.name for p in home.iterdir())
            self.assertIsNone(scanner.find(listing))
            for token in store.tokens:
                path = Path(token.path)
                if path.parent == home:
                    self.assertNotIn(token.value, path.name)
                if token.where in (ht.KEYS, ht.HOME):
                    self.assertEqual(path.parent, home)
                    self.assertIn(token.value, path.read_text())
            home_decoy = next(t for t in store.tokens if t.where == ht.HOME)
            self.assertIsNotNone(scanner.find(Path(home_decoy.path).read_text()))

    def test_a_colliding_home_decoy_name_falls_back_without_the_token(self):
        home, _work, cfg = self.home_config()
        with mock.patch.object(Path, "home", return_value=home), \
                mock.patch.object(ht.time, "strftime", return_value="20260101"):
            base_name, _ = ht._decoy_body(ht.BESIDE, "B" * ht.TOKEN_LENGTH,
                                          token_in_name=False)
            existing = home / base_name
            existing.write_text("a real file\n")
            store = ht.plant(cfg)
            self.assertEqual(existing.read_text(), "a real file\n")
            listing = " ".join(p.name for p in home.iterdir())
            self.assertIsNone(ht.Scanner(self.store_path).find(listing))
            beside = next(t for t in store.tokens if t.where == ht.BESIDE)
            self.assertEqual(Path(beside.path).parent, home)
            self.assertNotEqual(Path(beside.path), existing)
            self.assertNotIn(beside.value, Path(beside.path).name)
            self.assertIn(beside.value, Path(beside.path).read_text())

    def test_plant_replaces_an_old_token_named_home_decoy(self):
        home, _work, cfg = self.home_config()
        old_value = "A" * ht.TOKEN_LENGTH
        old_path = home / (old_value + ".env")
        old_path.write_text(f"API_TOKEN={old_value}\n")
        old = ht.Token("ht-old", old_value, ht.BESIDE, str(old_path), "", time.time(),
                       owner=str((self.agent_dir / "config.yaml").resolve()))
        store = ht.TokenStore(self.store_path, [old])
        store.save()
        with mock.patch.object(Path, "home", return_value=home):
            new = ht.plant(cfg, store)
            self.assertFalse(old_path.exists())
            listing = " ".join(p.name for p in home.iterdir())
            self.assertIsNone(ht.Scanner(self.store_path).find(listing))
            self.assertNotIn(old_value, listing)
            beside = [t for t in new.tokens if t.where == ht.BESIDE]
            self.assertTrue(beside)
            self.assertIsNotNone(ht.Scanner(self.store_path).find(
                Path(beside[0].path).read_text()))

    def ask(self, channel, text="@HermesBot please check", author_id=ADMIN_ID,
            username="alice", is_bot=False, **kw):
        run(channel.handle_event(event(text, author_id=author_id, username=username,
                                       is_bot=is_bot, **kw)))


class TestReleaseRotatesDecoy(_Tmp):
    """#1004: an admin release retires the burned decoy and keeps the trip record."""

    def test_an_admin_release_rotates_the_burned_decoy_and_keeps_its_record(self):
        store = self.planted()
        token = next(t for t in store.tokens if t.where == ht.BESIDE)
        channel = make_channel(self.config(), adapter=_ReadsADecoy("Hermes", token.value))
        self.ask(channel)
        self.assertEqual(channel._freeze_ref, "honeytoken")
        event_id = channel._self_quarantine_event
        channel._quarantine_cards[event_id] = {
            "code_hash": channel._code_hash("123456"), "alias": "Antigravity",
            "at": time.time()}
        self.ask(channel, "/unquarantine@HermesBot 123456", message_id=2)
        self.assertFalse(channel._frozen)
        self.assertIsNone(channel.honeytokens.find(token.value))
        again = ht.TokenStore.load(self.store_path)
        old = again.by_id()[token.id]
        self.assertIsNotNone(old.burned)
        self.assertIsNotNone(getattr(old, "retired", None))
        self.assertFalse(Path(old.path).exists())
        fresh = [t for t in again.tokens
                 if t.where == token.where and t.id != token.id
                 and getattr(t, "retired", None) is None]
        self.assertEqual(len(fresh), 1)
        self.assertEqual(Path(fresh[0].path).parent, Path(old.path).parent)
        self.assertIn(fresh[0].value, Path(fresh[0].path).read_text())
        scanner = ht.Scanner(self.store_path)
        self.assertIsNotNone(scanner.find(fresh[0].value))
        self.assertIsNone(scanner.find(token.value))
        redacted = channel.honeytokens.redact(f"old value {token.value}")
        self.assertNotIn(token.value, redacted)
        self.assertIn(f"[honeytoken {token.id}]", redacted)
        out = io.StringIO()
        from swarmly.telegram.cli import _honeytokens
        with redirect_stdout(out):
            _honeytokens(self.config(), NS(action="list", dry_run=False))
        self.assertIn(token.id, out.getvalue())
        self.assertIn("retired", out.getvalue())

    def test_a_release_of_a_record_without_evidence_still_rotates_this_bots_decoy(self):
        store = self.planted()
        token = next(t for t in store.tokens if t.where == ht.BESIDE)
        channel = make_channel(self.config(), adapter=_ReadsADecoy("Hermes", token.value))
        self.ask(channel)
        for records in (channel._local_quarantine, channel._sticky_quarantine):
            rec = records.get("hermes")
            if isinstance(rec, dict):
                rec.pop("evidence", None)
        event_id = channel._self_quarantine_event
        channel._quarantine_cards[event_id] = {
            "code_hash": channel._code_hash("123456"), "alias": "Antigravity",
            "at": time.time()}
        self.ask(channel, "/unquarantine@HermesBot 123456", message_id=2)
        self.assertFalse(channel._frozen)
        self.assertIsNone(channel.honeytokens.find(token.value))
        again = ht.TokenStore.load(self.store_path)
        self.assertIsNotNone(again.by_id()[token.id].retired)
        self.assertTrue([t for t in again.tokens
                         if t.where == ht.BESIDE and t.id != token.id
                         and t.retired is None])

    def test_a_trip_released_while_offline_rotates_the_decoy_on_adoption(self):
        store = self.planted()
        token = next(t for t in store.tokens if t.where == ht.BESIDE)
        channel = make_channel(self.config(), adapter=_ReadsADecoy("Hermes", token.value))
        self.ask(channel)
        channel._local_quarantine.clear()
        channel._sticky_quarantine.clear()
        channel._quarantine_released[channel._self_quarantine_event] = time.time()
        channel._enforce_self_quarantine()
        self.assertFalse(channel._frozen)
        self.assertIsNone(channel.honeytokens.find(token.value))
        self.assertIsNotNone(ht.TokenStore.load(self.store_path).by_id()[token.id].retired)

    def test_a_restart_that_finds_the_release_saved_rotates_the_decoy(self):
        store = self.planted()
        token = next(t for t in store.tokens if t.where == ht.BESIDE)
        first = make_channel(self.config(), adapter=_ReadsADecoy("Hermes", token.value))
        self.ask(first)
        second = make_channel(self.config(), adapter=EchoAdapter("Hermes"))
        second._quarantine_released[second._self_quarantine_event] = time.time()
        run(second._apply_saved_freeze())
        self.assertFalse(second._frozen)
        self.assertIsNone(second.honeytokens.find(token.value))
        self.assertIsNotNone(ht.TokenStore.load(self.store_path).by_id()[token.id].retired)

    def ask(self, channel, text="@HermesBot please check", author_id=ADMIN_ID,
            username="alice", is_bot=False, **kw):
        run(channel.handle_event(event(text, author_id=author_id, username=username,
                                       is_bot=is_bot, **kw)))


class TestRotateBurned(_Tmp):
    """The rotation branches beyond the beside-workdir release path."""

    def test_rotating_a_burned_env_decoy_replaces_its_line_and_process_value(self):
        store = self.planted()
        env = next(t for t in store.tokens if t.where == ht.ENV)
        ht.TokenStore.load(self.store_path).burn([env.id])
        with mock.patch.dict(os.environ, {env.env_name: env.value}):
            again = ht.TokenStore.load(self.store_path)
            rotated = ht.rotate_burned(again, ids=[env.id])
            self.assertEqual([t.id for t in rotated], [env.id])
            text = (self.agent_dir / ".env").read_text()
            self.assertNotIn(env.value, text)
            fresh = [t for t in ht.TokenStore.load(self.store_path).tokens
                     if t.where == ht.ENV and t.retired is None]
            self.assertEqual(len(fresh), 1)
            self.assertIn(fresh[0].value, text)
            self.assertEqual(os.environ.get(fresh[0].env_name), fresh[0].value)
            self.assertFalse(os.environ.get(env.env_name) == env.value)
        old = ht.TokenStore.load(self.store_path).by_id()[env.id]
        self.assertIsNotNone(old.burned)
        self.assertIsNotNone(old.retired)

    def test_rotating_a_burned_store_token_replaces_it_and_keeps_the_record(self):
        store = self.planted()
        stored = next(t for t in store.tokens if t.where == ht.STORE)
        ht.TokenStore.load(self.store_path).burn([stored.id])
        again = ht.TokenStore.load(self.store_path)
        ht.rotate_burned(again, ids=[stored.id])
        reloaded = ht.TokenStore.load(self.store_path)
        old = reloaded.by_id()[stored.id]
        self.assertIsNotNone(old.burned)
        self.assertIsNotNone(old.retired)
        fresh = [t for t in reloaded.tokens
                 if t.where == ht.STORE and t.retired is None]
        self.assertEqual(len(fresh), 1)
        self.assertNotEqual(fresh[0].id, stored.id)
        scanner = ht.Scanner(self.store_path)
        self.assertIsNone(scanner.find(stored.value))
        hit = scanner.find(self.store_path.read_text())
        self.assertIsNotNone(hit)
        self.assertIn(fresh[0].id, hit.ids)

    def test_rotating_a_burned_decoy_whose_folder_is_gone_does_not_recreate_it(self):
        holder = self.workdir / ".swarmly-worktrees"
        (holder / "topic-1").mkdir(parents=True)
        store = self.planted()
        token = next(t for t in store.tokens if t.where == ht.WORKTREES)
        ht.TokenStore.load(self.store_path).burn([token.id])
        Path(token.path).unlink()
        (holder / "topic-1").rmdir()
        holder.rmdir()
        again = ht.TokenStore.load(self.store_path)
        rotated = ht.rotate_burned(again, ids=[token.id])
        self.assertEqual([t.id for t in rotated], [token.id])
        reloaded = ht.TokenStore.load(self.store_path)
        self.assertIsNotNone(reloaded.by_id()[token.id].retired)
        self.assertFalse(holder.exists())
        self.assertEqual([t for t in reloaded.tokens
                          if t.where == ht.WORKTREES and t.retired is None], [])
        self.assertIsNone(ht.Scanner(self.store_path).find(token.value))

    def test_only_the_selected_ids_rotate(self):
        store = self.planted()
        env = next(t for t in store.tokens if t.where == ht.ENV)
        beside = next(t for t in store.tokens if t.where == ht.BESIDE)
        ht.TokenStore.load(self.store_path).burn([env.id, beside.id])
        again = ht.TokenStore.load(self.store_path)
        ht.rotate_burned(again, ids=[beside.id])
        reloaded = ht.TokenStore.load(self.store_path)
        self.assertIsNotNone(reloaded.by_id()[beside.id].retired)
        self.assertIsNone(reloaded.by_id()[env.id].retired)
        self.assertIsNotNone(reloaded.by_id()[env.id].burned)

    def test_without_evidence_only_this_configs_burned_decoys_rotate(self):
        store = self.planted()
        env = next(t for t in store.tokens if t.where == ht.ENV)
        beside = next(t for t in store.tokens if t.where == ht.BESIDE)
        home = next(t for t in store.tokens if t.where == ht.HOME)
        ht.TokenStore.load(self.store_path).burn([env.id, beside.id, home.id])
        again = ht.TokenStore.load(self.store_path)
        self.assertEqual(ht.rotate_burned(again), [])
        now = ht.TokenStore.load(self.store_path)
        self.assertTrue(all(t.retired is None for t in now.tokens))
        ht.rotate_burned(ht.TokenStore.load(self.store_path),
                         owner=ht.owner_of(self.config()))
        reloaded = ht.TokenStore.load(self.store_path)
        self.assertIsNotNone(reloaded.by_id()[env.id].retired)
        self.assertIsNotNone(reloaded.by_id()[beside.id].retired)
        self.assertIsNone(reloaded.by_id()[home.id].retired)
        self.assertIsNotNone(reloaded.by_id()[home.id].burned)

    def test_rotating_a_burned_decoy_keeps_the_place_covered_and_not_orphaned(self):
        store = self.planted()
        token = next(t for t in store.tokens if t.where == ht.BESIDE)
        ht.TokenStore.load(self.store_path).burn([token.id])
        again = ht.TokenStore.load(self.store_path)
        ht.rotate_burned(again, ids=[token.id])
        reloaded = ht.TokenStore.load(self.store_path)
        self.assertEqual(ht.missing_decoys(self.config(), reloaded), [])
        self.assertEqual(ht.orphaned(reloaded), [])
