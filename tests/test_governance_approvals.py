"""Governance protected-path gate and admin /approve flow (section 1 of
docs/design/stale-owed-governance-projects.md).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from swarmly.state import keys as K
from swarmly.state.log import Op, StateLog
from swarmly.state.store import MemoryLog, MemoryStore
from swarmly.state.telegram_store import TelegramStore
from swarmly.telegram import drift as dr
from swarmly.telegram import governance as gov
from swarmly.telegram import guard
from swarmly.telegram import merge_gate as mg
from swarmly.telegram import push_checks as pc
from swarmly.telegram.adapters import build_adapter
from swarmly.telegram.commands import is_command_reply
from swarmly.telegram.config import AgentConfig, ConfigError
from swarmly.telegram.roles import load_role
from swarmly.telegram.state_link import StateLink
from swarmly.telegram.topics import TopicMap
from tests.aio import run
from tests.gitenv import git_env, shim
from tests.test_roles import flat
from tests.test_state_store import Clock as StoreClock, FakeGroup, FakeIO
from tests.test_telegram_channel import (
    ADMIN_ID,
    GROUP,
    event,
    make_channel,
    make_config,
)

MEMBER_ID = 9876543210

HEAD = "a85b87d11223344556677889900aabbccddeeff0"
MAIN_BASE = "1111111111111111111111111111111111111111"
MERGE_TIP = "2222222222222222222222222222222222222222"
OTHER_HEAD = "9999999999999999999999999999999999999999"


def _fake_git(answers):
    def git_fn(*args):
        for prefix, out in answers.items():
            if args[:len(prefix)] == prefix:
                return out
        return ""
    return git_fn


def _pr_view(*, head=HEAD, files=(), url="https://github.com/eeftychiou/swarmly/pull/547",
             number=547):
    return {
        "headRefOid": head,
        "url": url,
        "number": number,
        "statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        "comments": [
            {"authorAssociation": "COLLABORATOR", "body": f"Head {head[:7]}: Verdict: merge.\n— Reasonix"},
            {"authorAssociation": "COLLABORATOR", "body": f"QA: pass at {head[:7]}.\n— Antigravity"},
        ],
        "commits": [{"authors": [{"name": "Codex"}]}],
        "files": [{"path": p} for p in files],
    }


def _make_store_channel(*, tmp_dir: Path, alias: str = "Claude", bot_name: str = "ClaudeBot",
                        role: str = "coordinator", backend: str = "telegram",
                        group: FakeGroup | None = None, peers: dict | None = None):
    cfg = make_config(
        agent={"alias": alias, "name": bot_name, "role": role, "allowed_users": [str(MEMBER_ID)]},
        peers=peers if peers is not None else {},
        state={"backend": backend, "dir": str(tmp_dir)},
    )
    cfg.source_path = tmp_dir / "config.yaml"
    channel = make_channel(cfg)
    channel.bot = object()
    channel.topics = TopicMap(None, home_chat_id=GROUP)
    if group is not None and backend == "telegram":
        clock = group.clock
        channel.state_link = StateLink(channel, clock=clock)
        channel.state_link.store = TelegramStore(alias, FakeIO(group, alias), clock=clock)
        channel.state_link.store.CONFIRM_SECONDS = 0.0
        group.stores[alias] = channel.state_link.store
    return channel


class TestGovernanceConfig(unittest.TestCase):

    def test_defaults_and_backward_compatible_config(self):
        cfg = make_config()
        self.assertEqual(cfg.unknown_keys, [])
        self.assertEqual(
            cfg.governance.protected_paths,
            [
                "swarmly/telegram/roles/**",
                "AGENTS.md",
                "docs/ROLES.md",
                "CONTRIBUTING.md",
                "SECURITY.md",
                ".github/**",
            ],
        )

    def test_custom_empty_and_invalid_governance_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            custom = make_config(
                adapter={"cwd": tmp},
                governance={"protected_paths": ["docs/custom.md", "policies/**"]},
            )
            self.assertEqual(custom.unknown_keys, [])
            self.assertEqual(custom.governance.protected_paths, ["docs/custom.md", "policies/**"])

            empty = make_config(adapter={"cwd": tmp}, governance={"protected_paths": []})
            self.assertEqual(empty.governance.protected_paths, [])

            typo = make_config(adapter={"cwd": tmp}, governance={"protected_path": ["x"]})
            self.assertTrue(any("governance.protected_path" in line for line in typo.unknown_keys))

            with self.assertRaises(ConfigError):
                AgentConfig.from_dict({
                    "agent": {"name": "b", "alias": "B", "bot_token": "1:x",
                              "home_channel_id": -1, "admin_user_id": 1},
                    "adapter": {"type": "echo", "cwd": tmp},
                    "governance": "bad",
                })
            with self.assertRaises(ConfigError):
                AgentConfig.from_dict({
                    "agent": {"name": "b", "alias": "B", "bot_token": "1:x",
                              "home_channel_id": -1, "admin_user_id": 1},
                    "adapter": {"type": "echo", "cwd": tmp},
                    "governance": {"protected_paths": "AGENTS.md"},
                })

    def test_protected_path_matching(self):
        hits = gov.matching_protected_paths([
            "README.md",
            "./AGENTS.md",
            "docs/AGENTS.md",
            "swarmly/telegram/roles/coordinator.md",
            "swarmly\\telegram\\roles\\sub\\extra.md",
            ".github/workflows/tests.yml",
            "docs/ROLES.md",
            "CONTRIBUTING.md",
            "SECURITY.md",
        ])
        self.assertEqual(hits, [
            "AGENTS.md",
            "swarmly/telegram/roles/coordinator.md",
            "swarmly/telegram/roles/sub/extra.md",
            ".github/workflows/tests.yml",
            "docs/ROLES.md",
            "CONTRIBUTING.md",
            "SECURITY.md",
        ])

    def test_protected_path_matching_is_case_insensitive(self):
        """#932: case variants of protected files are still protected, under their own name."""
        hits = gov.matching_protected_paths([
            "README.md",
            "agents.md",
            "Docs/ROLES.md",
            ".GitHub/workflows/x.yml",
            "swarmly/telegram/Roles/a.md",
        ])
        self.assertEqual(hits, [
            "agents.md",
            "Docs/ROLES.md",
            ".GitHub/workflows/x.yml",
            "swarmly/telegram/Roles/a.md",
        ])
        self.assertEqual(
            gov.matching_protected_paths(["Roles/a.md"], ["roles/**"]), ["Roles/a.md"])
        self.assertTrue(gov.matches_protected("agents.md"))
        self.assertTrue(gov.matches_protected("AGENTS.MD"))
        self.assertTrue(gov.matches_protected("AGENTS.md", ["agents.MD"]))
        self.assertFalse(gov.matches_protected("agents.md.txt"))
        self.assertFalse(gov.matches_protected("README.md"))


class TestGovernanceStoreKey(unittest.TestCase):

    def test_any_bot_may_write_governance_approvals(self):
        self.assertTrue(K.valid(K.GOVERNANCE_APPROVALS))
        self.assertEqual(K.owner(K.GOVERNANCE_APPROVALS), K.ANYONE)

        log = StateLog()
        op = Op(pos=1, key=K.GOVERNANCE_APPROVALS, base=0, term=0, writer="codex",
                value={"approvals": {"eeftychiou/swarmly#547": {"head": HEAD}}}, at=100.0)
        self.assertTrue(log.add(op))
        self.assertEqual(log.value(K.GOVERNANCE_APPROVALS)["approvals"]["eeftychiou/swarmly#547"]["head"],
                         HEAD)

        shared = MemoryLog()
        s1 = MemoryStore("Codex", shared)
        s2 = MemoryStore("Claude", shared)

        async def go():
            await s1.start()
            await s2.start()
            res = await s1.write(K.GOVERNANCE_APPROVALS, {"approvals": {"a/b#1": {"head": HEAD[:7]}}})
            self.assertTrue(res.applied)
            await s2.refresh()
            return s2.read(K.GOVERNANCE_APPROVALS)

        seen = run(go())
        self.assertEqual(seen["approvals"]["a/b#1"]["head"], HEAD[:7])


class TestApproveCommand(unittest.TestCase):

    def test_approve_list_revoke_and_store_mirror_across_bots(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            clock = StoreClock()
            group = FakeGroup(clock)
            claude = _make_store_channel(
                tmp_dir=Path(d1), alias="Claude", bot_name="ClaudeBot",
                role="coordinator", group=group, peers={"Codex": "CodexBot"},
            )
            codex = _make_store_channel(
                tmp_dir=Path(d2), alias="Codex", bot_name="CodexBot",
                role="developer", group=group, peers={"Claude": "ClaudeBot"},
            )

            async def go():
                await claude.state_link.store.start()
                await codex.state_link.store.start()
                await claude.state_link.store.claim_lease(600)

                # Non-admin member cannot approve or revoke
                await claude.handle_event(event(
                    f"/approve eeftychiou/swarmly#547 {HEAD[:7]}",
                    author_id=MEMBER_ID, username="member", is_bot=False, message_id=10,
                ))
                self.assertIn("only the admin", claude._test_sender.sent[-1]["text"])
                self.assertIsNone(claude.state_link.store.read(K.GOVERNANCE_APPROVALS))

                # Admin approves
                await claude.handle_event(event(
                    f"/approve eeftychiou/swarmly#547 {HEAD[:7]}",
                    author_id=ADMIN_ID, username="admin", is_bot=False, message_id=11,
                ))
                reply = claude._test_sender.sent[-1]["text"]
                self.assertIn("Approved eeftychiou/swarmly#547", reply)
                self.assertTrue(is_command_reply(reply))

                # State store recorded it and mirrored to Claude's approvals.json
                stored = claude.state_link.store.read(K.GOVERNANCE_APPROVALS)
                self.assertEqual(stored["approvals"]["eeftychiou/swarmly#547"]["head"], HEAD[:7])
                claude_file = Path(d1) / ".agents" / "state" / "approvals-claude.json"
                self.assertTrue(claude_file.is_file())
                self.assertTrue(gov.has_approval(gov.load_approvals(claude_file), HEAD,
                                                 pr_repo="eeftychiou/swarmly", pr_number=547))

                # Peer bot syncs from state store on beat and mirrors to its own approvals file
                await codex.state_link.beat()
                codex_file = Path(d2) / ".agents" / "state" / "approvals-codex.json"
                self.assertTrue(codex_file.is_file())
                self.assertTrue(gov.has_approval(gov.load_approvals(codex_file), HEAD,
                                                 pr_repo="eeftychiou/swarmly", pr_number=547))

                # /approve list
                await claude.handle_event(event(
                    "/approve list",
                    author_id=ADMIN_ID, username="admin", is_bot=False, message_id=12,
                ))
                listed = claude._test_sender.sent[-1]["text"]
                self.assertIn("eeftychiou/swarmly#547", listed)
                self.assertIn(HEAD[:7], listed)
                self.assertTrue(is_command_reply(listed))

                # /approve revoke
                await claude.handle_event(event(
                    "/approve revoke eeftychiou/swarmly#547",
                    author_id=ADMIN_ID, username="admin", is_bot=False, message_id=13,
                ))
                revoked = claude._test_sender.sent[-1]["text"]
                self.assertIn("Revoked approval for eeftychiou/swarmly#547", revoked)
                self.assertTrue(is_command_reply(revoked))
                self.assertFalse(gov.has_approval(gov.load_approvals(claude_file), HEAD,
                                                  pr_repo="eeftychiou/swarmly", pr_number=547))

                await codex.state_link.beat()
                self.assertFalse(gov.has_approval(gov.load_approvals(codex_file), HEAD,
                                                  pr_repo="eeftychiou/swarmly", pr_number=547))

                # /approve list when empty
                await claude.handle_event(event(
                    "/approve list",
                    author_id=ADMIN_ID, username="admin", is_bot=False, message_id=14,
                ))
                empty_list = claude._test_sender.sent[-1]["text"]
                self.assertIn("No admin approvals recorded.", empty_list)
                self.assertTrue(is_command_reply(empty_list))

            run(go())

    def test_any_bot_that_saw_command_can_record_without_lease(self):
        with tempfile.TemporaryDirectory() as d1:
            clock = StoreClock()
            group = FakeGroup(clock)
            dev = _make_store_channel(
                tmp_dir=Path(d1), alias="Codex", bot_name="CodexBot",
                role="developer", group=group, peers={},
            )

            async def go():
                await dev.state_link.store.start()
                self.assertFalse(dev.state_link.store.holds_lease())
                await dev.handle_event(event(
                    f"/approve@CodexBot eeftychiou/swarmly#548 {HEAD}",
                    author_id=ADMIN_ID, username="admin", is_bot=False, message_id=20,
                ))
                stored = dev.state_link.store.read(K.GOVERNANCE_APPROVALS)
                self.assertEqual(stored["approvals"]["eeftychiou/swarmly#548"]["head"], HEAD)

            run(go())

    def test_approve_mirrors_without_store_and_validates_inputs(self):
        with tempfile.TemporaryDirectory() as d1:
            ch = _make_store_channel(tmp_dir=Path(d1), backend="off")
            run(ch.handle_event(event(
                "/approve bad-ref abcdef1", author_id=ADMIN_ID, username="admin",
                is_bot=False, message_id=1,
            )))
            self.assertIn("Usage: /approve", ch._test_sender.sent[-1]["text"])

            run(ch.handle_event(event(
                "/approve owner/repo#12 short", author_id=ADMIN_ID, username="admin",
                is_bot=False, message_id=2,
            )))
            self.assertIn("Invalid head SHA", ch._test_sender.sent[-1]["text"])

            run(ch.handle_event(event(
                f"/approve owner/repo#12 {HEAD[:10]}",
                author_id=ADMIN_ID, username="admin", is_bot=False, message_id=3,
            )))
            ap_file = Path(d1) / ".agents" / "state" / "approvals-claude.json"
            self.assertTrue(gov.has_approval(gov.load_approvals(ap_file), HEAD))

    def test_approve_works_when_bot_is_paused_and_syncs_before_turn(self):
        with tempfile.TemporaryDirectory() as d1:
            clock = StoreClock()
            group = FakeGroup(clock)
            ch = _make_store_channel(
                tmp_dir=Path(d1), alias="Claude", bot_name="ClaudeBot",
                role="coordinator", group=group, peers={},
            )

            async def go():
                await ch.state_link.store.start()
                ch._frozen = True
                ch._freeze_ref = "pause"
                await ch.handle_event(event(
                    f"/approve eeftychiou/swarmly#550 {HEAD[:7]}",
                    author_id=ADMIN_ID, username="admin", is_bot=False, message_id=30,
                ))
                self.assertIn("Approved eeftychiou/swarmly#550", ch._test_sender.sent[-1]["text"])
                # Remove local mirror, then verify _respond syncs it from the store
                ap_file = Path(d1) / ".agents" / "state" / "approvals-claude.json"
                ap_file.unlink()
                ch._frozen = False
                ch.topics.remember(GROUP, 77, "Governance")
                await ch.handle_event(event(
                    "@ClaudeBot please check status",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=77, message_id=31,
                ))
                self.assertTrue(ap_file.is_file())
                self.assertTrue(gov.has_approval(gov.load_approvals(ap_file), HEAD))
                self.assertEqual(ch._adapter_for(GROUP, 77).approvals_path, str(ap_file))

            run(go())

    def test_per_bot_approvals_file_prevents_stale_peer_from_clobbering(self):
        with tempfile.TemporaryDirectory() as shared:
            clock = StoreClock()
            group = FakeGroup(clock)
            claude = _make_store_channel(
                tmp_dir=Path(shared), alias="Claude", bot_name="ClaudeBot",
                role="coordinator", group=group, peers={"Codex": "CodexBot"},
            )
            codex = _make_store_channel(
                tmp_dir=Path(shared), alias="Codex", bot_name="CodexBot",
                role="developer", group=group, peers={"Claude": "ClaudeBot"},
            )

            async def go():
                await claude.state_link.store.start()
                await codex.state_link.store.start()
                # Both bots initially synced empty approvals
                await claude.state_link.store.write(K.GOVERNANCE_APPROVALS, {"approvals": {}})
                await codex.state_link.store.refresh()
                await claude.state_link.store.refresh()
                claude.state_link.sync_approvals(claude.state_link.store)
                codex.state_link.sync_approvals(codex.state_link.store)

                # Codex sees admin /approve and mirrors to its approvals file
                await codex.handle_event(event(
                    f"/approve@CodexBot eeftychiou/swarmly#551 {HEAD[:7]}",
                    author_id=ADMIN_ID, username="admin", is_bot=False, message_id=40,
                ))
                codex_ap = codex._approvals_path()
                claude_ap = claude._approvals_path()
                self.assertTrue(gov.has_approval(
                    gov.load_approvals(codex_ap), HEAD,
                    pr_repo="eeftychiou/swarmly", pr_number=551,
                ))

                # Claude starts a turn before its heartbeat refreshes the store (stale {} in store)
                claude.topics.remember(GROUP, 88, "Gov")
                await claude.handle_event(event(
                    "@ClaudeBot check status",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=88, message_id=41,
                ))

                # Codex's per-bot approvals file must NOT be wiped by Claude's stale sync
                self.assertNotEqual(claude_ap, codex_ap)
                self.assertEqual(
                    build_adapter(codex.config).approvals_path, str(codex_ap),
                )
                self.assertTrue(gov.has_approval(
                    gov.load_approvals(codex_ap), HEAD,
                    pr_repo="eeftychiou/swarmly", pr_number=551,
                ))
                # And guard.prepare fallback without explicit approvals= uses per-bot file
                env_claude = guard.prepare(
                    Path(shared) / "guard-claude", "coordinator",
                    {"PATH": os.environ.get("PATH", "")}, alias="Claude",
                )
                env_codex = guard.prepare(
                    Path(shared) / "guard-codex", "developer",
                    {"PATH": os.environ.get("PATH", "")}, alias="Codex",
                )
                self.assertNotEqual(
                    env_claude["SWARMLY_APPROVALS_FILE"],
                    env_codex["SWARMLY_APPROVALS_FILE"],
                )

            run(go())

    def test_approve_and_revoke_cas_conflict_report_failure_without_local_mirror(self):
        with tempfile.TemporaryDirectory() as d1:
            clock = StoreClock()
            group = FakeGroup(clock)
            ch = _make_store_channel(
                tmp_dir=Path(d1), alias="Claude", bot_name="ClaudeBot",
                role="coordinator", group=group, peers={},
            )

            async def go():
                await ch.state_link.store.start()
                conflict = SimpleNamespace(applied=False, pos=0)

                # Approve fails all 3 CAS attempts -> retry message, no local mirror write
                with mock.patch.object(ch.state_link.store, "write",
                                       mock.AsyncMock(return_value=conflict)):
                    await ch.handle_event(event(
                        f"/approve eeftychiou/swarmly#552 {HEAD[:7]}",
                        author_id=ADMIN_ID, username="admin", is_bot=False, message_id=50,
                    ))
                reply = ch._test_sender.sent[-1]["text"]
                self.assertNotIn("Approved", reply)
                self.assertIn("try again", reply.lower())
                ap_path = ch._approvals_path()
                self.assertFalse(
                    gov.has_approval(gov.load_approvals(ap_path), HEAD,
                                     pr_repo="eeftychiou/swarmly", pr_number=552),
                )

                # Seed a real approval, then fail CAS on revoke -> retry message, local mirror kept
                await ch.handle_event(event(
                    f"/approve eeftychiou/swarmly#552 {HEAD[:7]}",
                    author_id=ADMIN_ID, username="admin", is_bot=False, message_id=51,
                ))
                self.assertTrue(gov.has_approval(gov.load_approvals(ap_path), HEAD))

                with mock.patch.object(ch.state_link.store, "write",
                                       mock.AsyncMock(return_value=conflict)):
                    await ch.handle_event(event(
                        "/approve revoke eeftychiou/swarmly#552",
                        author_id=ADMIN_ID, username="admin", is_bot=False, message_id=52,
                    ))
                revoke_reply = ch._test_sender.sent[-1]["text"]
                self.assertNotIn("Revoked", revoke_reply)
                self.assertIn("try again", revoke_reply.lower())
                self.assertTrue(gov.has_approval(gov.load_approvals(ap_path), HEAD))

            run(go())


class TestMergeGateProtectedPaths(unittest.TestCase):

    def test_protected_files_require_admin_approval_for_head(self):
        view = _pr_view(files=["swarmly/telegram/roles/coordinator.md", "AGENTS.md"])
        missing = mg.evaluate(view)
        self.assertEqual(
            missing,
            [
                f"admin approval for {HEAD[:7]}: an approval card is waiting above "
                "(PR changes protected files: swarmly/telegram/roles/coordinator.md, AGENTS.md)"
            ],
        )

        # Approved for this PR + head (short prefix) passes
        approvals = {"eeftychiou/swarmly#547": {"repo": "eeftychiou/swarmly", "number": 547,
                                                "head": HEAD[:7]}}
        self.assertEqual(mg.evaluate(view, approvals=approvals), [])

        # Wrong head SHA does not pass
        stale = {"eeftychiou/swarmly#547": {"repo": "eeftychiou/swarmly", "number": 547,
                                            "head": OTHER_HEAD}}
        self.assertTrue(mg.evaluate(view, approvals=stale))

        # Wrong PR number does not pass
        other_pr = {"eeftychiou/swarmly#999": {"repo": "eeftychiou/swarmly", "number": 999,
                                               "head": HEAD}}
        self.assertTrue(mg.evaluate(view, approvals=other_pr))

    def test_non_protected_files_do_not_need_approval(self):
        view = _pr_view(files=["swarmly/telegram/owed.py", "tests/test_owed.py"])
        self.assertEqual(mg.evaluate(view), [])

    def test_lowercase_agents_md_requires_admin_approval(self):
        """#932: a PR changing the tracked lowercase agents.md is gated until /approve."""
        view = _pr_view(files=["agents.md"])
        self.assertEqual(
            mg.evaluate(view),
            [
                f"admin approval for {HEAD[:7]}: an approval card is waiting above "
                "(PR changes protected files: agents.md)"
            ],
        )
        approvals = {"eeftychiou/swarmly#547": {"repo": "eeftychiou/swarmly", "number": 547,
                                                "head": HEAD[:7]}}
        self.assertEqual(mg.evaluate(view, approvals=approvals), [])

    def test_merge_gate_check_reads_approvals_file_and_protected_paths_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap_path = Path(tmp) / "approvals.json"
            view = _pr_view(files=[".github/workflows/tests.yml"])
            done = mock.Mock(returncode=0, stdout=json.dumps(view))
            env = {
                "SWARMLY_ALIAS": "Claude",
                "SWARMLY_APPROVALS_FILE": str(ap_path),
                # This fixture is about admin approval, not the security review (#648); the
                # security list has its own tests, so opt out explicitly instead of relying
                # on an unset variable (which now means the default list).
                "SWARMLY_SECURITY_REVIEW_PATHS": "[]",
            }
            with mock.patch.object(mg.subprocess, "run", return_value=done) as run_mock:
                why = mg.check("gh", ["pr", "merge", "547"], env)
            self.assertIn("admin approval for", why)
            self.assertIn(".github/workflows/tests.yml", why)
            self.assertIn("files", " ".join(run_mock.call_args[0][0]))

            gov.save_approvals(ap_path, {
                "eeftychiou/swarmly#547": {"repo": "eeftychiou/swarmly", "number": 547,
                                           "head": HEAD[:7]},
            })
            with mock.patch.object(mg.subprocess, "run", return_value=done):
                self.assertIsNone(mg.check("gh", ["pr", "merge", "547"], env))

            # Empty protected_paths override in env bypasses protected check
            env_empty = {
                "SWARMLY_ALIAS": "Claude",
                "SWARMLY_APPROVALS_FILE": str(Path(tmp) / "missing.json"),
                "SWARMLY_PROTECTED_PATHS": "[]",
                "SWARMLY_SECURITY_REVIEW_PATHS": "[]",
            }
            with mock.patch.object(mg.subprocess, "run", return_value=done):
                self.assertIsNone(mg.check("gh", ["pr", "merge", "547"], env_empty))

    def test_a_quarantined_bot_verdict_does_not_count(self):
        view = _pr_view()
        self.assertEqual(mg.evaluate(view, quarantined={"codex"}), [])
        self.assertEqual(
            mg.evaluate(view, quarantined={"reasonix"}),
            ["a reviewer's merge verdict",
             "(a verdict signed by a quarantined bot was not counted)"])

    def test_merge_gate_check_reads_the_quarantine_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            q_path = Path(tmp) / "quarantine-gate-claude.json"
            q_path.write_text(json.dumps({"quarantined": ["Reasonix"]}), encoding="utf-8")
            done = mock.Mock(returncode=0, stdout=json.dumps(_pr_view()))
            env = {"SWARMLY_ALIAS": "Claude", "SWARMLY_QUARANTINE_FILE": str(q_path)}
            with mock.patch.object(mg.subprocess, "run", return_value=done):
                why = mg.check("gh", ["pr", "merge", "547"], env)
            self.assertIn("a reviewer's merge verdict", why)
            self.assertIn("a verdict signed by a quarantined bot was not counted", why)
            q_path.write_text(json.dumps({"quarantined": []}), encoding="utf-8")
            with mock.patch.object(mg.subprocess, "run", return_value=done):
                self.assertIsNone(mg.check("gh", ["pr", "merge", "547"], env))

    def test_a_quarantined_bot_is_blocked_by_its_signature_name(self):
        view = _pr_view()
        view["comments"] = [
            {"authorAssociation": "COLLABORATOR", "body": f"Head {HEAD[:7]}: Verdict: merge.\n— Claudebot"},
            {"authorAssociation": "COLLABORATOR", "body": f"QA: pass at {HEAD[:7]}.\n— Antigravity"},
        ]
        self.assertEqual(mg.evaluate(view, quarantined={"claude"}), [])       # alias only
        self.assertEqual(mg.evaluate(view, quarantined={"claude", "claudebot"}),
                         ["a reviewer's merge verdict",
                          "(a verdict signed by a quarantined bot was not counted)"])

    def test_the_quarantine_file_carries_aliases_and_signatures(self):
        with tempfile.TemporaryDirectory() as tmp:
            q_path = Path(tmp) / "quarantine-gate-claude.json"
            q_path.write_text(json.dumps({"quarantined": ["claude"],
                                          "signatures": ["claude", "claudebot"]}),
                              encoding="utf-8")
            self.assertEqual(mg.load_quarantine_aliases(q_path), {"claude", "claudebot"})
            self.assertEqual(mg.load_quarantine_aliases(Path(tmp) / "missing.json"), set())

    def test_guard_prepare_exports_the_quarantine_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = guard.prepare(root / "guard-hermes", "developer",
                                {"PATH": os.environ.get("PATH", "")}, alias="Hermes")
            self.assertEqual(env["SWARMLY_QUARANTINE_FILE"],
                             str(root / "quarantine-gate-hermes.json"))

    def test_pr_target_and_check_handle_gh_global_value_options(self):
        for args in (
            ["--hostname", "github.com", "pr", "merge", "547"],
            ["--config-dir", "/tmp/gh-cfg", "pr", "merge", "547"],
            ["-c", "editor=vim", "pr", "merge", "547"],
            ["-R", "eeftychiou/swarmly", "--hostname", "github.com", "pr", "merge", "547"],
        ):
            with self.subTest(args=args):
                target = mg.pr_target(args)
                self.assertIsNotNone(target)
                self.assertEqual(target["number"], "547")

        with tempfile.TemporaryDirectory() as tmp:
            view = _pr_view(files=[".github/workflows/tests.yml"])
            done = mock.Mock(returncode=0, stdout=json.dumps(view))
            env = {
                "SWARMLY_ALIAS": "Claude",
                "SWARMLY_APPROVALS_FILE": str(Path(tmp) / "missing.json"),
            }
            with mock.patch.object(mg.subprocess, "run", return_value=done):
                why = mg.check("gh", ["--hostname", "github.com", "pr", "merge", "547"], env)
            self.assertIsNotNone(why)
            self.assertIn("admin approval for", why)


class TestPushChecksProtectedPaths(unittest.TestCase):

    def _line(self, branch="main", local=MERGE_TIP, remote=MAIN_BASE):
        return [f"refs/heads/{branch} {local} refs/heads/{branch} {remote}"]

    def test_push_to_main_with_protected_file_requires_approval(self):
        git = _fake_git({
            ("merge-base",): MAIN_BASE,
            ("rev-list",): f"{MERGE_TIP} {MAIN_BASE} {HEAD}\n",
            ("diff", "--no-renames", "--name-only"): "AGENTS.md\nswarmly/telegram/roles/developer.md\n",
        })
        res = pc.check(self._line("main"), "coordinator", "Claude", git)
        self.assertIsNotNone(res)
        kind, why = res
        self.assertEqual(kind, "protected_path_unapproved")
        self.assertIn("AGENTS.md", why)
        self.assertIn("swarmly/telegram/roles/developer.md", why)
        self.assertIn("ask the admin for `/approve`", why)
        self.assertIn(kind, dr.RULES)

        # Approval naming second parent (the PR head) allows push
        by_pr_head = {"eeftychiou/swarmly#547": {"head": HEAD[:7]}}
        self.assertIsNone(pc.check(self._line("main"), "coordinator", "Claude", git,
                                   approvals=by_pr_head))

        # Approval naming pushed tip (merge commit) also allows push
        by_tip = {"eeftychiou/swarmly#547": {"head": MERGE_TIP}}
        self.assertIsNone(pc.check(self._line("master"), "coordinator", "Claude", git,
                                   approvals=by_tip))

        # Unrelated head SHA still refuses
        wrong = {"eeftychiou/swarmly#547": {"head": OTHER_HEAD}}
        self.assertIsNotNone(pc.check(self._line("main"), "coordinator", "Claude", git,
                                      approvals=wrong))

    def test_push_to_feature_branch_or_non_protected_on_main_is_allowed(self):
        feat_git = _fake_git({
            ("merge-base",): MAIN_BASE,
            ("diff", "--no-renames", "--name-only"): "AGENTS.md\n",
        })
        self.assertIsNone(pc.check(self._line("feat/roles"), "developer", "Codex", feat_git))

        main_clean = _fake_git({
            ("merge-base",): MAIN_BASE,
            ("rev-list",): f"{MERGE_TIP} {MAIN_BASE} {HEAD}\n",
            ("diff", "--no-renames", "--name-only"): "swarmly/telegram/channel.py\n",
        })
        self.assertIsNone(pc.check(self._line("main"), "coordinator", "Claude", main_clean))

        # Protected file touched in an intermediate PR commit caught via git log --name-only
        log_hit = _fake_git({
            ("merge-base",): MAIN_BASE,
            ("rev-list",): f"{MERGE_TIP} {MAIN_BASE} {HEAD}\n",
            ("log", "--no-renames", "--name-only"): "docs/ROLES.md\n",
        })
        res = pc.check(self._line("main"), "coordinator", "Claude", log_hit)
        self.assertIsNotNone(res)
        self.assertEqual(res[0], "protected_path_unapproved")
        self.assertIn("docs/ROLES.md", res[1])

    def test_guard_prepare_and_isolated_pre_push_enforce_approvals(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_config(
                agent={"alias": "Claude", "name": "ClaudeBot", "role": "coordinator"},
                state={"dir": tmp},
                governance={"protected_paths": ["AGENTS.md"]},
            )
            cfg.source_path = root / "config.yaml"
            adapter = build_adapter(cfg)
            self.assertEqual(adapter.protected_paths, ["AGENTS.md"])
            self.assertTrue(adapter.approvals_path.endswith("approvals-claude.json"))

            base_env = git_env(
                GIT_AUTHOR_NAME="Claude", GIT_AUTHOR_EMAIL="claude@a2a.local",
                GIT_COMMITTER_NAME="Claude", GIT_COMMITTER_EMAIL="claude@a2a.local",
            )

            def git(cwd, *args):
                done = subprocess.run(
                    ["git", "-C", str(cwd), *args],
                    capture_output=True, text=True, env=base_env,
                )
                self.assertEqual(done.returncode, 0, f"git {args}: {done.stderr}")
                return done.stdout.strip()

            work = root / "work"
            work.mkdir()
            git(work, "init", "-b", "main")
            (work / "README.md").write_text("hi\n", encoding="utf-8")
            git(work, "add", "README.md")
            git(work, "commit", "-m", "init")
            base_sha = git(work, "rev-parse", "HEAD")

            git(work, "checkout", "-b", "feat/gov")
            (work / "AGENTS.md").write_text("updated\n", encoding="utf-8")
            git(work, "add", "AGENTS.md")
            git(work, "commit", "-m", "update AGENTS.md")
            pr_head = git(work, "rev-parse", "HEAD")

            git(work, "checkout", "main")
            git(work, "merge", "--no-ff", "feat/gov", "-m", "Merge feat/gov")
            merge_tip = git(work, "rev-parse", "HEAD")

            ap_path = Path(adapter.approvals_path)
            env = guard.prepare(
                root / "guard-claude",
                "coordinator",
                base_env,
                alias="Claude",
                approvals=str(ap_path),
                protected_paths=adapter.protected_paths,
            )
            self.assertEqual(env["SWARMLY_APPROVALS_FILE"], str(ap_path))
            self.assertEqual(json.loads(env["SWARMLY_PROTECTED_PATHS"]), ["AGENTS.md"])

            # #540: the local merge path is gated too. The approved push below needs a PR at
            # this head whose review, QA and security verdicts satisfy the gate.
            fake_gh = shim(root, "fake-gh", """import os
import sys

args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    with open(os.environ["FAKE_GH_LIST"], encoding="utf-8") as handle:
        sys.stdout.write(handle.read())
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    with open(os.environ["FAKE_GH_VIEW"], encoding="utf-8") as handle:
        sys.stdout.write(handle.read())
    sys.exit(0)
if args[:1] == ["api"]:
    sys.stdout.write('{"filename": "AGENTS.md"}\\n')
    sys.exit(0)
sys.stderr.write("unexpected gh: %s\\n" % " ".join(args))
sys.exit(2)
""")
            list_file = root / "list.json"
            list_file.write_text(json.dumps([{"number": 1, "headRefOid": pr_head}]),
                                 encoding="utf-8")
            view_file = root / "view.json"
            view_file.write_text(json.dumps({
                "headRefOid": pr_head, "number": 1,
                "url": "https://github.com/owner/repo/pull/1",
                "files": [{"path": "AGENTS.md"}], "changedFiles": 1,
                "comments": [
                    {"authorAssociation": "COLLABORATOR",
                     "body": (f"Reviewed at {pr_head[:7]}.\nVerdict: merge.\n"
                              "Security: pass\n— Claudebot")},
                    {"authorAssociation": "COLLABORATOR",
                     "body": f"QA: pass at {pr_head[:7]}.\n— Antigravity"},
                ],
                "statusCheckRollup": [{"name": "lint", "status": "COMPLETED",
                                       "conclusion": "SUCCESS"}],
                "commits": [{"authors": [{"name": "DeepSeek"}]}],
                "isDraft": False,
            }), encoding="utf-8")
            env.update({
                "SWARMLY_REAL_GH": str(fake_gh),
                "FAKE_GH_LIST": str(list_file),
                "FAKE_GH_VIEW": str(view_file),
            })

            # Verify stdlib-only `python -I -S guard.py pre-push` refuses without approval
            stdin_line = f"refs/heads/main {merge_tip} refs/heads/main {base_sha}\n"
            refused = subprocess.run(
                [sys.executable, "-I", "-S", str(Path(guard.__file__).resolve()),
                 "pre-push", "origin", "https://example.com/repo.git"],
                cwd=str(work), input=stdin_line, text=True, capture_output=True, env=env,
            )
            self.assertEqual(refused.returncode, guard.REFUSED, refused.stderr)
            self.assertIn("AGENTS.md", refused.stderr)
            self.assertIn("ask the admin for `/approve`", refused.stderr)

            # Once mirrored into approvals.json, the same pre-push succeeds
            gov.save_approvals(ap_path, {"owner/repo#1": {"head": pr_head[:7]}})
            allowed = subprocess.run(
                [sys.executable, "-I", "-S", str(Path(guard.__file__).resolve()),
                 "pre-push", "origin", "https://example.com/repo.git"],
                cwd=str(work), input=stdin_line, text=True, capture_output=True, env=env,
            )
            self.assertEqual(allowed.returncode, 0, allowed.stderr)

    def _init_repo(self, work: Path):
        base_env = git_env(
            GIT_AUTHOR_NAME="Claude", GIT_AUTHOR_EMAIL="claude@a2a.local",
            GIT_COMMITTER_NAME="Claude", GIT_COMMITTER_EMAIL="claude@a2a.local",
        )

        def git(*args):
            done = subprocess.run(
                ["git", "-C", str(work), *args],
                capture_output=True, text=True, env=base_env,
            )
            self.assertEqual(done.returncode, 0, f"git {args}: {done.stderr}")
            return done.stdout.strip()

        def git_reader(*args):
            done = subprocess.run(
                ["git", "-C", str(work), *args],
                capture_output=True, text=True, env=base_env,
            )
            return done.stdout if done.returncode == 0 else ""

        work.mkdir(parents=True, exist_ok=True)
        git("init", "-b", "main")
        (work / "README.md").write_text("hi\n", encoding="utf-8")
        git("add", "README.md")
        git("commit", "-m", "init")
        return git, git_reader

    def test_push_checks_rejects_unapproved_earlier_commit_and_evil_merge_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "repo"
            git, git_reader = self._init_repo(work)
            base_sha = git("rev-parse", "HEAD")

            # PR #11 modifies a protected path and is merged WITHOUT approval
            git("checkout", "-b", "pr-11")
            (work / ".github" / "workflows").mkdir(parents=True)
            (work / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")
            git("add", ".github/workflows/ci.yml")
            git("commit", "-m", "add ci workflow")
            pr11_head = git("rev-parse", "HEAD")

            git("checkout", "main")
            git("merge", "--no-ff", "pr-11", "-m", "Merge PR #11")

            # PR #10 touches only README.md and IS approved
            git("checkout", "-b", "pr-10")
            (work / "README.md").write_text("pr 10\n", encoding="utf-8")
            git("add", "README.md")
            git("commit", "-m", "update readme")
            pr10_head = git("rev-parse", "HEAD")

            git("checkout", "main")
            git("merge", "--no-ff", "pr-10", "-m", "Merge PR #10")
            tip_after_two_merges = git("rev-parse", "HEAD")

            # Only PR #10 is approved -> pushing base..tip must be refused for PR #11's protected file
            res = pc.check(
                self._line("main", local=tip_after_two_merges, remote=base_sha),
                "coordinator", "Claude", git_reader,
                approvals={"owner/repo#10": {"head": pr10_head}},
            )
            self.assertIsNotNone(res)
            self.assertEqual(res[0], "protected_path_unapproved")
            self.assertIn(".github/workflows/ci.yml", res[1])

            # When BOTH PR #11 and PR #10 are approved, the multi-merge push succeeds
            self.assertIsNone(pc.check(
                self._line("main", local=tip_after_two_merges, remote=base_sha),
                "coordinator", "Claude", git_reader,
                approvals={
                    "owner/repo#10": {"head": pr10_head},
                    "owner/repo#11": {"head": pr11_head},
                },
            ))

            # Evil merge commit: PR #10 is approved, but coordinator edits AGENTS.md in the merge commit itself
            git("reset", "--hard", base_sha)
            git("merge", "--no-ff", "--no-commit", "pr-10")
            (work / "AGENTS.md").write_text("evil edit in merge commit\n", encoding="utf-8")
            git("add", "AGENTS.md")
            git("commit", "-m", "Evil merge of PR #10")
            evil_tip = git("rev-parse", "HEAD")

            evil_res = pc.check(
                self._line("main", local=evil_tip, remote=base_sha),
                "coordinator", "Claude", git_reader,
                approvals={"owner/repo#10": {"head": pr10_head}},
            )
            self.assertIsNotNone(evil_res)
            self.assertEqual(evil_res[0], "protected_path_unapproved")
            self.assertIn("AGENTS.md", evil_res[1])

    def test_ordinary_merge_after_an_approved_governance_merge_is_allowed(self):
        """Only a merged head that itself changes protected files needs approval."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "repo"
            git, git_reader = self._init_repo(work)
            base_sha = git("rev-parse", "HEAD")
            git("checkout", "-b", "pr-11")
            (work / "AGENTS.md").write_text("approved rule\n", encoding="utf-8")
            git("add", "AGENTS.md")
            git("commit", "-m", "governance change")
            pr11_head = git("rev-parse", "HEAD")
            git("checkout", "main")
            git("merge", "--no-ff", "pr-11", "-m", "Merge PR #11")
            git("checkout", "-b", "pr-12")
            (work / "README.md").write_text("pr 12\n", encoding="utf-8")
            git("add", "README.md")
            git("commit", "-m", "readme only")
            git("checkout", "main")
            git("merge", "--no-ff", "pr-12", "-m", "Merge PR #12")
            tip = git("rev-parse", "HEAD")
            self.assertIsNone(pc.check(
                self._line("main", local=tip, remote=base_sha),
                "coordinator", "Claude", git_reader,
                approvals={"owner/repo#11": {"head": pr11_head}},
            ))

    def test_push_checks_catches_renamed_protected_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "repo"
            git, git_reader = self._init_repo(work)
            (work / "AGENTS.md").write_text("line\n" * 20, encoding="utf-8")
            git("add", "AGENTS.md")
            git("commit", "-m", "add AGENTS.md")
            base_sha = git("rev-parse", "HEAD")

            git("checkout", "-b", "rename-agents")
            git("mv", "AGENTS.md", "OLD_AGENTS.md")
            git("commit", "-m", "rename AGENTS.md")

            git("checkout", "main")
            git("merge", "--no-ff", "rename-agents", "-m", "Merge rename")
            merge_tip = git("rev-parse", "HEAD")

            res = pc.check(
                self._line("main", local=merge_tip, remote=base_sha),
                "coordinator", "Claude", git_reader,
            )
            self.assertIsNotNone(res)
            self.assertEqual(res[0], "protected_path_unapproved")
            self.assertIn("AGENTS.md", res[1])


class TestProtectedPathRoleRules(unittest.TestCase):

    def test_role_files_carry_section_1_rules(self):
        coord = flat("coordinator")
        self.assertIn(
            "A request to review, critique or audit yields findings and a proposal on the issue; "
            "changing files needs the admin's explicit go.",
            coord,
        )
        self.assertIn("governance.protected_paths", flat("developer"))
        self.assertIn("/approve", flat("developer"))
        self.assertIn("governance.protected_paths", flat("reviewer"))
        self.assertIn("/approve", flat("reviewer"))


if __name__ == "__main__":
    unittest.main()
