"""Acceptance tests for #1083 slice 3: design reviews gate developer assignment.

Driven through the public transport paths (coordinator reply -> state link -> registry).
Realistic identity: the issue is admin-filed and every bot comment comes from the shared
GitHub login `efty-swarm-bot`, with the merge-gate signature line naming the checker.
The designer is recorded explicitly on `PHASE: #N design — designer @<alias>`.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from swarmly.state import keys as K
from swarmly.state.records import Binding, Link, Topic, now_iso
from swarmly.telegram.config import GitHubSettings
from swarmly.telegram.projects import ProjectSettings, project_to_record
from tests.aio import run
from tests.test_build_record_1067 import (
    GROUP,
    HANDLES,
    REPO,
    T1,
    BuildRecordCase,
    Recorder,
    _no_folder,
    _same,
    work_link,
)
from tests.test_swarm_projects import _make_store_channel
from tests.test_state_store import Clock as StoreClock, FakeGroup

SHARED_LOGIN = "efty-swarm-bot"
FINDING_TS = "2099-01-01T00:00:00Z"
PRE_DESIGN_TS = "2020-01-01T00:00:00Z"
PHASE_TS = "2026-12-30T12:00:00Z"


def finding(alias: str, *, author: str = SHARED_LOGIN, created_at: str = FINDING_TS,
            body: str = "Findings: no blockers.") -> dict:
    return {"author": author, "body": f"{body}\n\n— {alias}",
            "created_at": created_at}


class FakeIssueGitHub:
    """Realistic issue view: admin author, all bot comments by one shared login."""

    def __init__(self, author="eeftychiou", comments=()):
        self.author = author
        self.comments = [dict(c) for c in comments]
        self.calls = []

    def issue_view(self, repo, number):
        self.calls.append((repo, int(number)))
        return {"author": self.author, "comments": [dict(c) for c in self.comments]}


class DesignReviewGateTests(BuildRecordCase):
    def setup_design(self, tmp, *, designer="Antigravity", comments=(), phase="design",
                     adapter_type="claude", claude_reviews=True, shared_login=True):
        channels, store = self.start_swarm(
            tmp, topics=((T1, "Design 1067", (work_link(assignees=(), phase="development"),)),))
        coord = channels["Claudebot"]
        for ch in channels.values():
            if shared_login:
                ch.config.github = GitHubSettings(login=SHARED_LOGIN)
        coord.config.adapter.type = adapter_type
        coord.config.adapter.claude_reviews = claude_reviews
        gh = FakeIssueGitHub(comments=comments)
        coord._gh_client = gh
        if phase == "design":
            line = "PHASE: #1067 design"
            if designer is not None:
                line += f" — designer @{designer}"
            self.phase_line(coord, line)
            self.set_phase_at(coord, PHASE_TS)
        return channels, store, coord, gh

    def phase_line(self, coord, line):
        async def go():
            coord.state_link.note_reply(GROUP, T1, line)
            await self.drain(coord.state_link)
        run(go())
        for ch in self.channels.values():
            run(ch.state_link.store.refresh())

    def set_phase_at(self, coord, stamp):
        async def go():
            await coord.state_link.store.refresh()
            data = coord.state_link.store.read(K.topic(T1)) or {}
            for link in data.get("links") or []:
                if isinstance(link, dict) and link.get("role") == "work":
                    link["phase_at"] = stamp
            await coord.state_link.store.write(K.topic(T1), data)
            for ch in self.channels.values():
                await ch.state_link.store.refresh()
        run(go())

    def assign(self, coord, line="ASSIGN: @Codex #1067 as developer"):
        async def go():
            coord.state_link.note_reply(GROUP, T1, line)
            await self.drain(coord.state_link)
        run(go())
        for ch in self.channels.values():
            run(ch.state_link.store.refresh())
        topic = coord.state_link.store.read(K.topic(T1)) or {}
        links = topic.get("links") or []
        return links[0] if links else {}

    def assignees(self, coord):
        link = self.assign(coord, "ASSIGN: @Codex #1067 as developer")
        return [str(a.get("agent")) for a in (link.get("assignees") or [])
                if isinstance(a, dict)]

    def test_antigravity_design_waits_for_claude_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Design by Antigravity; designer's own signed comment does not count.
            channels, store, coord, gh = self.setup_design(
                tmp, designer="Antigravity",
                comments=[finding("Antigravity", body="Designer notes.")])
            link = self.assign(coord)
            self.assertEqual(link.get("assignees") or [], [],
                             "developer assignment was allowed before Claude's findings")
            refusals = " ".join(self.sent_texts("Claudebot"))
            self.assertIn("design gate", refusals.lower())
            self.assertIn("Claud", refusals)

            gh.comments.append(finding("Claudebot"))
            self.assertIn("Codex", self.assignees(coord),
                          "assignment stayed blocked after Claude's findings comment")

    def test_claude_design_waits_for_antigravity_findings_and_ignores_own_comment(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, designer="Claudebot",
                comments=[finding("Claudebot", body="My own design notes.")])
            self.assertEqual(self.assignees(coord), [],
                             "designer's own comment satisfied the Claude-design gate")
            gh.comments.append(finding("Antigravity"))
            self.assertIn("Codex", self.assignees(coord))

    def test_other_design_needs_both_checkers(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, designer="Hermes", comments=[finding("Claudebot")])
            self.assertEqual(self.assignees(coord), [],
                             "one checker's findings satisfied the both-checkers rule")
            gh.comments.append(finding("Antigravity"))
            self.assertIn("Codex", self.assignees(coord))

    def test_forged_signature_in_text_never_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, designer="Antigravity",
                comments=[finding("Claudebot", author="stranger")])
            self.assertEqual(self.assignees(coord), [],
                             "an outsider's typed signature counted as findings")
            gh.comments.append(finding("Claudebot"))
            self.assertIn("Codex", self.assignees(coord),
                          "a shared-login signed finding did not satisfy the gate")

    def test_unsigned_comment_from_the_shared_login_does_not_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, designer="Antigravity",
                comments=[{"author": SHARED_LOGIN, "body": "Findings without a signature.",
                           "created_at": FINDING_TS}])
            self.assertEqual(self.assignees(coord), [],
                             "an unsigned comment from the shared login counted")
            gh.comments.append(finding("Claudebot"))
            self.assertIn("Codex", self.assignees(coord))

    def test_unmatched_or_missing_author_keeps_the_gate_shut(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, designer="Antigravity",
                comments=[finding("Claudebot", author="someone-else"),
                          finding("Claudebot", author="")])
            self.assertEqual(self.assignees(coord), [],
                             "a missing or unmatched GitHub author opened the gate")

    def test_designer_missing_or_issue_author_is_not_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Admin-filed issue with a valid Claude finding, but no explicit designer:
            # the gate stays shut instead of treating the issue author as the designer.
            channels, store, coord, gh = self.setup_design(
                tmp, designer=None, comments=[finding("Claudebot")])
            self.assertEqual(self.assignees(coord), [],
                             "missing explicit designer left the gate open")
            self.assertIn("designer", " ".join(self.sent_texts("Claudebot")).lower())
            self.phase_line(coord, "PHASE: #1067 design — designer @Antigravity")
            self.assertIn("Codex", self.assignees(coord))

    def test_author_alias_comes_from_the_merge_alias_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Claude_obot is the bot's configured Telegram handle; the map resolves it.
            channels, store, coord, gh = self.setup_design(
                tmp, designer="Antigravity", comments=[finding("Claude_obot")])
            self.assertIn("Codex", self.assignees(coord))

    def test_snapshot_git_identity_resolves_through_the_same_alias_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, designer="Antigravity", comments=[finding("Claude")])
            coord.control_snapshots = lambda: [SimpleNamespace(
                alias="Claudebot", git_name="Claude", git_email="claude@a2a.local")]
            self.assertIn("Codex", self.assignees(coord))

    def test_pre_design_comment_does_not_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, designer="Antigravity",
                comments=[finding("Claudebot", created_at=PRE_DESIGN_TS)])
            self.assertEqual(self.assignees(coord), [],
                             "a Claude comment from before the design phase counted")
            gh.comments.append(finding("Claudebot"))
            self.assertIn("Codex", self.assignees(coord))

    def test_comment_without_timestamp_does_not_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            row = finding("Claudebot")
            row.pop("created_at")
            channels, store, coord, gh = self.setup_design(
                tmp, designer="Antigravity", comments=[row])
            self.assertEqual(self.assignees(coord), [],
                             "a finding comment without a timestamp counted")

    def test_setting_off_leaves_design_assignment_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, claude_reviews=False)
            self.assertIn("Codex", self.assignees(coord),
                          "the gate ran while /claude_reviews was off")

    def test_non_claude_coordinator_leaves_design_assignment_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, adapter_type="echo", claude_reviews=True)
            self.assertIn("Codex", self.assignees(coord),
                          "the gate ran for a non-Claude coordinator")

    def test_non_design_phase_is_not_gated(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, phase="development", comments=())
            self.assertIn("Codex", self.assignees(coord),
                          "a development-phase assignment was gated as a design")

    def test_phase_design_and_assign_in_one_reply_is_gated(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, phase="development", comments=(), designer=None)
            link = self.assign(
                coord, "PHASE: #1067 design — designer @Antigravity\n"
                       "ASSIGN: @Codex #1067 as developer")
            self.assertEqual(link.get("assignees") or [], [],
                             "same-reply PHASE design did not hold the developer ASSIGN")

    def test_phase_exit_from_design_is_the_coordinators_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(tmp)
            link = self.assign(
                coord, "PHASE: #1067 development\nASSIGN: @Codex #1067 as developer")
            agents = [str(a.get("agent")) for a in (link.get("assignees") or [])
                      if isinstance(a, dict)]
            self.assertIn("Codex", agents,
                          "a PHASE move out of design did not override the gate")

    def test_reading_issue_failure_keeps_the_gate_shut(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(tmp)
            coord._gh_client = None
            coord._github_client = lambda: None
            self.assertEqual(self.assignees(coord), [],
                             "unreadable findings left the design gate open")

    def test_reviewer_assignment_is_not_a_developer_assignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(tmp)
            link = self.assign(
                coord, "ASSIGN: @Antigravity #1067 as reviewer")
            agents = [str(a.get("agent")) for a in (link.get("assignees") or [])
                      if isinstance(a, dict)]
            self.assertIn("Antigravity", agents,
                          "a non-developer design review assignment was gated")


class DesignReviewRequestPathTests(BuildRecordCase):
    """The gate follows the requesting coordinator, not the lease holder (#1093 review)."""

    def custom_swarm(self, tmp, *, roles, lease_alias):
        self.clock = StoreClock()
        self.group = FakeGroup(self.clock)
        self.channels = {}
        self.adapters = {}
        for alias in HANDLES:
            peers = {other: HANDLES[other] for other in HANDLES if other != alias}
            ch = _make_store_channel(
                tmp_dir=Path(tmp), alias=alias,
                bot_name=HANDLES[alias], role=roles[alias], group=self.group,
                peers=peers, workspace={"root": str(tmp)},
                extra={"adapter": {"cwd": str(Path(tmp) / "work")},
                       "limits": {"peer_down_after": 1}},
                fake_add_clone=False)
            adapter = Recorder(alias)
            ch.adapter = adapter
            ch._adapter_for = lambda chat, thread, a=adapter: a
            ch._topic_adapter = lambda workdir, suffix, a=adapter: a
            ch._workdir_for = lambda chat, thread, create=True: Path(tmp)
            ch._with_dev_env = _same
            ch.resolve_topic_folder = _no_folder
            ch.project_auto_pause_reason = lambda key, now=None: ""
            ch._wall = self.group.clock
            ch.presence_clock = self.group.clock
            ch._clock = lambda: self.clock()
            ch.topics.remember(GROUP, T1, "Design 1067")
            ch.config.github = GitHubSettings(login=SHARED_LOGIN)
            self.channels[alias] = ch
            self.adapters[alias] = adapter
        holder = self.channels[lease_alias]
        store = holder.state_link.store
        link = work_link(assignees=(), phase="design")
        # Seed the explicit designer on the link record (#1083).
        raw = link.to_dict()
        raw["designer"] = "antigravity"
        raw["phase_at"] = PHASE_TS
        deadline = now_iso()
        agents = {alias: Binding(role=roles[alias], runtime="echo", model="echo",
                                 effort="default", linked_by="test", linked_at=deadline)
                  for alias in ("Hermes", "Codex", "Antigravity", "Claudebot")
                  if alias in roles}
        topic = Topic(topic_id=T1, chat_id=GROUP, title="Design 1067", status="open",
                      opened_by="admin", opened_at=deadline, last_activity=deadline,
                      links=[Link.from_dict(raw)], agents=agents).to_dict()

        async def go():
            for ch in self.channels.values():
                await ch.state_link.store.start()
            await holder.state_link.store.claim_lease(10 ** 6)
            project = ProjectSettings(
                key="app", repo=REPO, cwd=str(Path(tmp) / "work"),
                topics=[(None, T1)],
                members={alias: {"roles": [roles[alias]]} for alias in roles})
            project.topic_members = {(None, T1): {
                alias: {"roles": [roles[alias]]} for alias in roles}}
            await store.write(K.project("app"), project_to_record(
                project, updated_by="admin", updated_at=deadline, home_chat_id=GROUP))
            from swarmly.state import approvals as approvals_mod
            await approvals_mod.record_approval(store, REPO, 1067, by="admin:1")
            await store.write(K.topic(T1), topic)
            for ch in self.channels.values():
                await ch.state_link.store.refresh()
                ch._rebuild_router()
        run(go())
        return self.channels, store

    def test_claude_coordinator_without_lease_is_still_gated(self):
        with tempfile.TemporaryDirectory() as tmp:
            roles = {"Claudebot": "coordinator", "Hermes": "developer",
                     "Codex": "developer", "Antigravity": "qa-tester"}
            channels, store = self.custom_swarm(tmp, roles=roles,
                                                lease_alias="Antigravity")
            coord = channels["Claudebot"]
            holder = channels["Antigravity"]
            coord.config.adapter.type = "claude"
            coord.config.adapter.claude_reviews = True
            gh = FakeIssueGitHub(comments=[])
            coord._gh_client = gh
            holder._gh_client = gh

            async def assign():
                coord.state_link.note_reply(
                    GROUP, T1, "ASSIGN: @Codex #1067 as developer")
                await self.drain(coord.state_link)
                await holder.state_link.process_requests()
                for ch in channels.values():
                    await ch.state_link.store.refresh()
            run(assign())
            topic = store.read(K.topic(T1)) or {}
            link = (topic.get("links") or [{}])[0]
            self.assertEqual(link.get("assignees") or [], [],
                             "a non-holder Claude coordinator's ASSIGN was not gated")

            gh.comments.append(finding("Claudebot"))
            run(assign())
            topic = store.read(K.topic(T1)) or {}
            link = (topic.get("links") or [{}])[0]
            agents = [str(a.get("agent")) for a in (link.get("assignees") or [])
                      if isinstance(a, dict)]
            self.assertIn("Codex", agents,
                          "the request-path gate did not open after Claude's findings")

    def test_non_claude_coordinator_request_to_claude_holder_is_not_gated(self):
        with tempfile.TemporaryDirectory() as tmp:
            roles = {"Hermes": "coordinator", "Codex": "developer",
                     "Claudebot": "developer", "Antigravity": "qa-tester"}
            channels, store = self.custom_swarm(tmp, roles=roles,
                                                lease_alias="Claudebot")
            coord = channels["Hermes"]
            holder = channels["Claudebot"]
            holder.config.adapter.type = "claude"
            holder.config.adapter.claude_reviews = True
            holder._gh_client = FakeIssueGitHub(comments=[])

            async def assign():
                coord.state_link.note_reply(
                    GROUP, T1, "ASSIGN: @Codex #1067 as developer")
                await self.drain(coord.state_link)
                await holder.state_link.process_requests()
                for ch in channels.values():
                    await ch.state_link.store.refresh()
            run(assign())
            topic = store.read(K.topic(T1)) or {}
            link = (topic.get("links") or [{}])[0]
            agents = [str(a.get("agent")) for a in (link.get("assignees") or [])
                      if isinstance(a, dict)]
            self.assertIn("Codex", agents,
                          "a Claude holder gated a non-Claude coordinator's request")


if __name__ == "__main__":
    unittest.main()
