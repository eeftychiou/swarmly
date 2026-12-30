"""Acceptance tests for #979 (slice 1 of #978): one open work link per issue.

The tests drive the public transport paths: admin commands, coordinator control lines,
the lease-holder beat and the duplicate-link card. No new helper is imported before it
exists, so the parent-commit run fails on behaviour.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from swarmly.state import keys as K
from swarmly.state.records import Assignment, Link, Topic, now_iso
from swarmly.telegram import topic_cards as cards_mod
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event

REPO = "o/r"
ISSUE = "https://github.com/o/r/issues/946"
ISSUE_URL = "https://github.com/o/r/issues/946"


def _channel(tmp: Path, alias: str, group: FakeGroup, *, role: str = "coordinator",
             topics=(41, 42, 43)):
    ch = _make_store_channel(
        tmp_dir=tmp, alias=alias, bot_name=f"{alias}Bot", role=role, group=group,
        projects={"app": {
            "repo": REPO, "topics": list(topics),
            "members": {alias: {"roles": [role]}},
        }},
        workspace={"root": str(tmp)},
        fake_add_clone=False,
    )
    for tid, title in ((41, "Alpha"), (42, "Beta"), (43, "Gamma")):
        ch.topics.remember(GROUP, tid, title)
    return ch


def _capture(ch):
    sent = []
    original = ch.send

    async def capture(text, **kw):
        sent.append((kw.get("thread_id"), str(text), kw))
        return await original(text, **kw)

    ch.send = capture
    return sent


def _work(link_id="L1", ref=ISSUE, *, kind="issue", title="#946",
          assignee="DeepSeek", pr_issue=""):
    link = Link(
        id=link_id, provider="github", kind=kind, ref=ref, role="work",
        title=title, status="open", phase="development",
        phase_at="2026-12-24T00:00:00Z",
        assignees=([Assignment(agent=assignee, role="developer",
                               assigned_by="Claudebot",
                               assigned_at="2026-12-24T00:00:00Z")]
                   if assignee else []),
        added_by="Claudebot", added_at="2026-12-24T00:00:00Z",
        updated_by="Claudebot", updated_at="2026-12-24T00:00:00Z",
    )
    if pr_issue:
        data = link.to_dict()
        data["issue"] = pr_issue
        link = Link.from_dict(data)
    return link


def _seed(store, tid, title, links=()):
    stamp = now_iso()
    topic = Topic(topic_id=tid, chat_id=GROUP, title=title, status="open",
                  opened_by="admin", opened_at=stamp, last_activity=stamp,
                  links=list(links))
    run(store.write(K.topic(tid), topic.to_dict()))
    return topic


def _grant_coordinator(channel, alias):
    projects = list(channel.router.all_projects())
    configured = getattr(getattr(channel, "config", None), "projects", None)
    if isinstance(configured, dict):
        projects.extend(configured.values())
    for project in projects:
        if hasattr(project, "members") and isinstance(project.members, dict):
            # A project has one coordinator: promote *alias* and demote any other, matching
            # the role rules (#981 routing follows that sole coordinator).
            for other, spec in list(project.members.items()):
                if other.lower() == alias.lower() or not isinstance(spec, dict):
                    continue
                roles = list(spec.get("roles") or [])
                if "coordinator" in [str(r).lower() for r in roles]:
                    project.members[other] = {"roles": [
                        "developer" if str(r).lower() == "coordinator" else r
                        for r in roles if str(r).lower() != "coordinator"] or ["developer"]}
            project.members[alias] = {"roles": ["coordinator"]}
    effective = getattr(channel, "_effective_projects", None)
    if isinstance(effective, dict):
        for project in effective.values():
            if hasattr(project, "members") and isinstance(project.members, dict):
                for other, spec in list(project.members.items()):
                    if other.lower() == alias.lower() or not isinstance(spec, dict):
                        continue
                    roles = list(spec.get("roles") or [])
                    if "coordinator" in [str(r).lower() for r in roles]:
                        project.members[other] = {"roles": [
                            "developer" if str(r).lower() == "coordinator" else r
                            for r in roles if str(r).lower() != "coordinator"] or ["developer"]}
                project.members[alias] = {"roles": ["coordinator"]}


def _request_payload(alias, topic, lines, at):
    return {"id": at, "at": at, "chat": GROUP, "topic": topic, "by": alias,
            "lines": lines, "handles": [], "refused": []}


async def _drain(link):
    tasks = list(getattr(link, "_tasks", ()))
    if tasks:
        await asyncio.gather(*tasks)
    await asyncio.sleep(0)


def _open_work(store, ref_suffix="/issues/946"):
    found = []
    for key in store.keys("topic/"):
        if K.topic_of(key)[1] is not None:
            continue
        data = store.read(key) or {}
        for link in data.get("links") or []:
            if link.get("role") == "work" and (link.get("status") or "open") == "open" \
                    and str(link.get("ref") or "").endswith(ref_suffix):
                found.append((int(K.topic_of(key)[0]), link))
    return found


class OneWorkLinkTests(unittest.TestCase):
    def _holder(self, tmp: Path, group: FakeGroup, alias="Claudebot"):
        ch = _channel(tmp, alias, group)
        run(ch.state_link.store.start())
        run(ch.state_link.store.claim_lease(10 ** 6))
        return ch

    def test_admin_link_request_moves_open_work_and_notifies_both_topics(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = FakeGroup(StoreClock())
            ch = self._holder(Path(tmp), group)
            sent = _capture(ch)
            _seed(ch.state_link.store, 41, "Alpha", [
                _work(),
                _work("L2", "https://github.com/o/r/pull/955", kind="pr",
                      title="Fix #946 slice 3", assignee=None),
            ])
            _seed(ch.state_link.store, 42, "Beta")

            run(ch.handle_event(event("/link #946 as work", author_id=ADMIN_ID,
                                      username="admin", is_bot=False,
                                      thread_id=42, message_id=10)))
            run(_drain(ch.state_link))

            self.assertEqual(len(_open_work(ch.state_link.store)), 1,
                             "an admin /link left two open work links")
            moved = _open_work(ch.state_link.store)[0]
            self.assertEqual(moved[0], 42, "the item was not moved to the requesting topic")
            self.assertEqual([a.get("agent") for a in moved[1].get("assignees") or []],
                             ["DeepSeek"], "the mid-task assignee was lost or duplicated")
            old = Topic.from_dict(ch.state_link.store.read(K.topic(41)))
            self.assertEqual(next(l for l in old.links if l.kind == "issue").role,
                             "reference")
            self.assertEqual(next(l for l in old.links if l.kind == "pr").role,
                             "reference", "the issue's PR did not follow it")
            self.assertTrue(any(tid == 41 and "Moved" in text for tid, text, _ in sent),
                            f"source topic got no move notice: {sent}")
            self.assertTrue(any(tid == 42 and "Moved" in text for tid, text, _ in sent),
                            f"requesting topic got no move notice: {sent}")

            # /topic #N is the same request: it moves the item back, not a second link.
            run(ch.handle_event(event("/topic #946", author_id=ADMIN_ID,
                                      username="admin", is_bot=False,
                                      thread_id=41, message_id=11)))
            run(_drain(ch.state_link))
            self.assertEqual([(tid) for tid, _ in _open_work(ch.state_link.store)], [41],
                             "an admin /topic left two open work links")

    def test_two_close_admin_requests_leave_exactly_one_open_work_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = FakeGroup(StoreClock())
            ch = self._holder(Path(tmp), group)
            _seed(ch.state_link.store, 41, "Alpha", [_work()])
            _seed(ch.state_link.store, 42, "Beta")
            _seed(ch.state_link.store, 43, "Gamma")

            async def go():
                await asyncio.gather(
                    ch.handle_event(event("/link #946 as work", author_id=ADMIN_ID,
                                          username="admin", is_bot=False,
                                          thread_id=42, message_id=12)),
                    ch.handle_event(event("/topic #946", author_id=ADMIN_ID,
                                          username="admin", is_bot=False,
                                          thread_id=43, message_id=13)),
                )
                await _drain(ch.state_link)

            run(go())
            self.assertEqual(len(_open_work(ch.state_link.store)), 1,
                             "concurrent admin requests left two open work links")
            self.assertEqual(_open_work(ch.state_link.store)[0][0], 43,
                             "the later admin request did not win")

    def test_admin_typed_work_on_moves_open_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = FakeGroup(StoreClock())
            ch = self._holder(Path(tmp), group)
            _seed(ch.state_link.store, 41, "Alpha", [_work()])
            _seed(ch.state_link.store, 42, "Beta")
            run(ch.handle_event(event("work on #946", author_id=ADMIN_ID,
                                      username="admin", is_bot=False,
                                      thread_id=42, message_id=14)))
            run(_drain(ch.state_link))
            self.assertEqual([(tid) for tid, _ in _open_work(ch.state_link.store)], [42],
                             "an admin work-on request did not move the open work link")

    def test_a_second_developer_is_refused_after_a_mid_task_move(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = FakeGroup(StoreClock())
            ch = self._holder(Path(tmp), group)
            _seed(ch.state_link.store, 41, "Alpha", [_work()])
            _seed(ch.state_link.store, 42, "Beta")
            run(ch.handle_event(event("/link #946 as work", author_id=ADMIN_ID,
                                      username="admin", is_bot=False,
                                      thread_id=42, message_id=15)))
            run(_drain(ch.state_link))
            self.assertEqual([(tid) for tid, _ in _open_work(ch.state_link.store)], [42],
                             "the item did not move before the assignment")
            async def assign():
                ch.state_link.note_reply(GROUP, 42,
                                         "ASSIGN: @Reasonix #946 as developer")
                await _drain(ch.state_link)

            run(assign())
            link = _open_work(ch.state_link.store)[0][1]
            self.assertEqual([a.get("agent") for a in link.get("assignees") or []],
                             ["DeepSeek"],
                             "a second developer was assigned after the move")

    def test_non_lease_coordinator_request_is_written_and_applied_by_holder(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = FakeGroup(StoreClock())
            holder = self._holder(Path(tmp) / "holder", group, alias="Claudebot")
            holder.config.peers = {"DeepSeek": "DeepSeekBot"}
            (Path(tmp) / "requester").mkdir()
            requester = _channel(Path(tmp) / "requester", "Reasonix", group)
            requester.is_coordinator = lambda **_kw: True
            requester.named_coordinator = lambda: "Reasonix"
            run(requester.state_link.store.start())
            _grant_coordinator(holder, "Reasonix")
            run(holder.state_link.approve_item(REPO, 12, by="admin:1"))
            run(requester.state_link.store.refresh())

            async def request():
                requester.state_link.note_reply(
                    GROUP, 42,
                    "LINK: #12 as work\nASSIGN: @DeepSeek #12 as developer\n"
                    "PHASE: #12 review")
                await _drain(requester.state_link)

            run(request())
            self.assertTrue(any(k.startswith("request/")
                                for k in requester.state_link.store.keys()),
                            "a coordinator without the lease wrote no request to the store")

            run(holder.state_link.beat())
            data = holder.state_link.store.read(K.topic(42)) or {}
            links = data.get("links") or []
            self.assertTrue(links, "the lease holder did not apply the request")
            link = links[0]
            self.assertEqual(link.get("phase"), "review")
            self.assertEqual([a.get("agent") for a in link.get("assignees") or []],
                             ["DeepSeek"])

    def test_pr_links_record_their_issue_and_only_that_issues_prs_move(self):
        from tests.test_home_monitoring_pr_routing import _FakeClient, TestHomeMonitoringPrRouting
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            client = _FakeClient()
            helper = TestHomeMonitoringPrRouting()
            channel, watcher, delivered = helper._setup_watcher(
                Path(d1), Path(ws), client)
            store = channel.state_link.store
            _seed(store, 160599, "Round", [
                _work("L1", "https://github.com/eeftychiou/swarmly/issues/885",
                      title="#885", assignee="DeepSeek"),
                _work("L2", "https://github.com/eeftychiou/swarmly/issues/886",
                      title="#886", assignee="DeepSeek"),
            ])
            _seed(store, 160622, "Other")
            run(watcher.poll_once())
            client.prs = [
                {"number": 895, "title": "slice one", "body": "Closes #885",
                 "headRefName": "x/one", "headRefOid": "aaa1111",
                 "author": {"login": "efty-swarm-bot"},
                 "url": "https://github.com/eeftychiou/swarmly/pull/895"},
                {"number": 896, "title": "slice two", "body": "Part of #886",
                 "headRefName": "x/two", "headRefOid": "bbb2222",
                 "author": {"login": "efty-swarm-bot"},
                 "url": "https://github.com/eeftychiou/swarmly/pull/896"},
            ]
            run(watcher.poll_once())
            raw = Topic.from_dict(store.read(K.topic(160599))).to_dict()
            prs = {l["ref"].rsplit("/", 1)[-1]: l for l in raw["links"]
                   if l.get("kind") == "pr"}
            self.assertEqual(prs["895"].get("issue"),
                             "https://github.com/eeftychiou/swarmly/issues/885")
            self.assertEqual(prs["896"].get("issue"),
                             "https://github.com/eeftychiou/swarmly/issues/886")

            # #983 refuses moving work into a project's home topic; this test is about the
            # moved issue's PRs, so treat 160622 as an ordinary work topic here.
            channel.config.projects["swarmly"].home_topic = None
            ok, msg, _ = run(channel.state_link.move_work_item(
                160599, 160622,
                "https://github.com/eeftychiou/swarmly/issues/885", by="admin"))
            self.assertTrue(ok, msg)
            src = Topic.from_dict(store.read(K.topic(160599)))
            tgt = Topic.from_dict(store.read(K.topic(160622)))
            src_prs = {l.ref.rsplit("/", 1)[-1]: l.role for l in src.links
                       if l.kind == "pr"}
            tgt_prs = {l.ref.rsplit("/", 1)[-1]: l.role for l in tgt.links
                       if l.kind == "pr"}
            self.assertEqual(tgt_prs, {"895": "work"},
                             "only the moved issue's PR should move")
            self.assertEqual(src_prs.get("896"), "work",
                             "the other issue's PR moved with the wrong issue")

    def test_non_lease_duplicate_link_request_is_refused_with_move_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = FakeGroup(StoreClock())
            holder = self._holder(Path(tmp) / "holder", group, alias="Claudebot")
            holder.config.peers = {"DeepSeek": "DeepSeekBot"}
            (Path(tmp) / "requester").mkdir()
            requester = _channel(Path(tmp) / "requester", "Reasonix", group)
            requester.is_coordinator = lambda **_kw: True
            requester.named_coordinator = lambda: "Reasonix"
            run(requester.state_link.store.start())
            _grant_coordinator(holder, "Reasonix")
            _seed(holder.state_link.store, 41, "Alpha", [_work()])
            _seed(holder.state_link.store, 42, "Beta")
            run(holder.state_link.store.refresh())

            async def request():
                requester.state_link.note_reply(
                    GROUP, 42, "LINK: #946 as work")
                await _drain(requester.state_link)

            run(request())
            run(holder.state_link.beat())
            self.assertEqual([tid for tid, _ in _open_work(holder.state_link.store)],
                             [41], "a bot's duplicate link request was not refused")
            cards = [c for c in holder._topic_cards.values()
                     if c.kind == cards_mod.MOVE and c.is_open]
            self.assertEqual(len(cards), 1, "no move card for the refused request")
            self.assertEqual((cards[0].source_thread_id, cards[0].target_thread_id),
                             (41, 42))

    def test_request_from_a_non_coordinator_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = FakeGroup(StoreClock())
            holder = self._holder(Path(tmp) / "holder", group, alias="Claudebot")
            holder.config.peers = {"DeepSeek": "DeepSeekBot"}
            (Path(tmp) / "requester").mkdir()
            requester = _channel(Path(tmp) / "requester", "Reasonix", group,
                                 role="developer")
            run(requester.state_link.store.start())
            run(holder.state_link.approve_item(REPO, 12, by="admin:1"))
            _seed(holder.state_link.store, 42, "Beta")

            payload = _request_payload(
                "reasonix", 42,
                [{"kind": "link", "ref": "#12", "role": "work", "title": "#12"}],
                "2026-12-24T00:00:00Z")
            run(requester.state_link.store.write(K.request("Reasonix", "bad1"),
                                                 payload))
            run(holder.state_link.beat())
            self.assertEqual(_open_work(holder.state_link.store, "/issues/12"), [],
                             "a non-coordinator's request changed the topic record")

    def test_applied_requests_are_not_replayed_after_ack_pressure(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = FakeGroup(StoreClock())
            holder = self._holder(Path(tmp) / "holder", group, alias="Claudebot")
            holder.config.peers = {"DeepSeek": "DeepSeekBot"}
            (Path(tmp) / "requester").mkdir()
            requester = _channel(Path(tmp) / "requester", "Reasonix", group)
            run(requester.state_link.store.start())
            _grant_coordinator(holder, "Reasonix")
            run(holder.state_link.approve_item(REPO, 12, by="admin:1"))
            _seed(holder.state_link.store, 42, "Beta", [
                _work("L1", "https://github.com/o/r/issues/12", title="#12"),
            ])

            async def seed_requests():
                for i in range(501):
                    phase = "research" if i == 0 else "review"
                    at = f"2026-12-24T00:{i // 60:02d}:{i % 60:02d}Z"
                    payload = _request_payload(
                        "reasonix", 42,
                        [{"kind": "phase", "ref": "#12", "phase": phase}], at)
                    await requester.state_link.store.write(
                        K.request("Reasonix", f"r{i:04d}"), payload)
            run(seed_requests())
            run(holder.state_link.beat())
            data = holder.state_link.store.read(K.topic(42)) or {}
            self.assertEqual((data.get("links") or [])[0].get("phase"), "review")
            run(holder.handle_event(event("/phase #12 qa", author_id=ADMIN_ID,
                                          username="admin", is_bot=False,
                                          thread_id=42, message_id=21)))
            self.assertEqual(
                (holder.state_link.store.read(K.topic(42)) or {})["links"][0]["phase"],
                "qa")
            run(holder.state_link.beat())
            data = holder.state_link.store.read(K.topic(42)) or {}
            self.assertEqual((data.get("links") or [])[0].get("phase"), "qa",
                             "an old request was re-applied after its ack was evicted")

    def test_many_requests_are_cleaned_and_acks_stay_under_the_line_limit(self):
        import json
        from swarmly.state.telegram_store import MAX_LINE_CHARS
        with tempfile.TemporaryDirectory() as tmp:
            group = FakeGroup(StoreClock())
            holder = _channel(Path(tmp) / "holder", "Claudebot", group)
            (Path(tmp) / "requester").mkdir()
            requester = _channel(Path(tmp) / "requester", "Reasonix", group)
            run(requester.state_link.store.start())
            run(holder.state_link.store.start())
            run(holder.state_link.store.claim_lease(10 ** 6))
            _grant_coordinator(holder, "Reasonix")
            run(holder.state_link.approve_item(REPO, 12, by="admin:1"))
            _seed(holder.state_link.store, 42, "Beta", [
                _work("L1", "https://github.com/o/r/issues/12", title="#12"),
            ])

            async def one_request(i):
                at = f"2026-12-24T01:{i // 60:02d}:{i % 60:02d}Z"
                payload = _request_payload(
                    "reasonix", 42,
                    [{"kind": "phase", "ref": "#12", "phase": "review"}], at)
                await requester.state_link.store.write(
                    K.request("Reasonix", f"g{i:04d}"), payload)
                await holder.state_link.beat()
                await requester.state_link.beat()
                await holder.state_link.beat()

            async def go():
                for i in range(101):
                    await one_request(i)
                    ack = holder.state_link.store.read(K.REQUEST_ACKS) or {}
                    self.assertLess(
                        len(json.dumps(ack, separators=(",", ":"))), MAX_LINE_CHARS,
                        f"request-acks exceeded MAX_LINE_CHARS at request {i}")
                await holder.handle_event(event("/phase #12 qa", author_id=ADMIN_ID,
                                                username="admin", is_bot=False,
                                                thread_id=42, message_id=22))
                await holder.state_link.beat()
                await requester.state_link.beat()
                await holder.state_link.beat()
                data = holder.state_link.store.read(K.topic(42)) or {}
                self.assertEqual((data.get("links") or [])[0].get("phase"), "qa",
                                 "an old request replayed after cleanup")
                self.assertFalse(any(k.startswith(K.REQUEST_PREFIX)
                                     for k in holder.state_link.store.keys()),
                                 "acknowledged request keys were not deleted")
                spilled = [cap for cap, _data in group.files.values()
                           if "ref=request-acks" in str(cap)]
                self.assertEqual(spilled, [], "request-acks spilled to a file upload")

            run(go())

    def test_duplicate_open_work_links_are_listed_and_admin_picks_the_keeper(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = FakeGroup(StoreClock())
            ch = self._holder(Path(tmp), group)
            _seed(ch.state_link.store, 41, "Alpha", [_work()])
            _seed(ch.state_link.store, 42, "Beta", [_work()])
            run(ch.state_link.beat())

            card = next((c for c in ch._topic_cards.values()
                         if c.is_open and (
                             getattr(c, "dupes", None)
                             or "#946" in f"{c.title} {c.text} {' '.join(c.items)}")), None)
            self.assertIsNotNone(card, "two open work links were not listed on one card")
            loaded = cards_mod.card_from_dict(cards_mod.card_to_dict(card))
            self.assertIsNotNone(loaded, "the duplicate card did not survive a restart")
            self.assertEqual(loaded.kind, card.kind)
            self.assertEqual(len(loaded.dupes), 1)
            buttons = []
            for row in cards_mod.keyboard(card):
                for button in row:
                    buttons.append(button)
            pick = next((b for b in buttons if "Alpha" in str(b.get("text") or "")), None)
            self.assertIsNotNone(pick, f"no choice for topic Alpha on {buttons}")
            result = run(ch.handle_topic_card_press(
                str(pick["callback_data"]), ADMIN_ID))
            self.assertIn("Alpha", str(result))
            open_links = _open_work(ch.state_link.store)
            self.assertEqual([tid for tid, _ in open_links], [41],
                             "picking a topic did not leave exactly one open work link")
            beta = Topic.from_dict(ch.state_link.store.read(K.topic(42)))
            self.assertTrue(all(l.role == "reference" for l in beta.links))
