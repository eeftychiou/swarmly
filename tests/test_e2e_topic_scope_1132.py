"""End-to-end acceptance for #1132: one home approval runs topic work to merge.

The admin approves the root issue in home and a topic opens. The coordinator files three
slices with ordinary wording; LINK, ASSIGN and PHASE are accepted. A swarm PR closing the
slices links itself, a reviewer is assigned, review and QA pass at the head, the coordinator
merges and the tracking issue closes. After the first approval there are no admin messages,
approval cards, admin owed rows or refusals.
"""

from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from swarmly.github.client import Issue
from swarmly.github.watch import GitHubWatcher
from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.records import Topic
from swarmly.telegram.adapters import EchoAdapter
from swarmly.telegram.adapters.base import AdapterReply
from swarmly.telegram.config import GitHubSettings
from swarmly.telegram.merge_gate import evaluate
from swarmly.telegram.roles import load_role
from tests.aio import run
from tests.test_home_coordinator_983 import HOME, REPO, TOPIC, HomeCase
from tests.test_telegram_channel import GROUP

ROOT = 2000
SLICES = (2001, 2002, 2003)
PR = 2100
HEAD = "abc1234def5678abc1234def5678abc1234def56"
ROOT_URL = f"https://github.com/{REPO}/issues/{ROOT}"
PR_URL = f"https://github.com/{REPO}/pull/{PR}"

MEMBERS = {
    "Hermes": {"roles": ["coordinator"]},
    "Codex": {"roles": ["developer"]},
    "Antigravity": {"roles": ["developer"]},
    "Reasonix": {"roles": ["developer"]},
}
ROSTERS = {
    (None, HOME): {"Hermes": {"roles": ["coordinator"]},
                   "Codex": {"roles": ["developer", "reviewer", "qa-tester"]}},
    (None, TOPIC): {"Hermes": {"roles": ["coordinator"]},
                    "Antigravity": {"roles": ["developer"]},
                    "Reasonix": {"roles": ["developer", "reviewer", "qa-tester"]}},
}


def _role_comment(role: str, head: str, alias: str) -> str:
    text = load_role(role).instructions
    after = text.split("**Output contract:**", 1)[1]
    for span in after.split("`")[1::2]:
        if "<sha>" in span:
            return span.strip().replace("<sha>", head[:7]) + f"\n— {alias}"
    raise AssertionError(f"no output contract in {role}")


class E2EAdapter(EchoAdapter):
    def __init__(self, alias="Hermes"):
        super().__init__(alias)
        self.replies = []
        self.seen = []
        self.on_respond = None

    async def respond(self, message):
        self.seen.append(message.text or "")
        if self.on_respond is not None:
            hook, self.on_respond = self.on_respond, None
            hook(message)
        text = self.replies.pop(0) if self.replies else "NO_REPLY"
        return AdapterReply(text=text, ok=True)


class E2EClient:
    """A GitHub stand-in for the transport channel and the watcher."""

    def __init__(self):
        self.issues = {}
        self.prs = {}
        self.pr_state = {}
        self.items = {}
        self.closed = []

    def add_issue(self, number, *, title, body, author="test-bot", state="OPEN",
                  labels=()):
        self.issues[number] = {
            "number": number, "title": title, "body": body,
            "author": {"login": author}, "state": state,
            "labels": [{"name": label} for label in labels],
            "url": f"https://github.com/{REPO}/issues/{number}"}
        self.items[number] = ("issue", state)

    def add_pr(self, number, *, title, body, head=HEAD, branch="deepseek/2001-fix",
               author="test-bot", state="OPEN"):
        self.prs[number] = {
            "number": number, "title": title, "body": body,
            "author": {"login": author}, "headRefName": branch, "headRefOid": head,
            "url": f"https://github.com/{REPO}/pull/{number}",
            "head": head, "mergeable": "MERGEABLE", "files": []}
        self.pr_state[number] = state
        self.items[number] = ("pr", state)

    def item_meta(self, repo, number):
        number = int(number)
        if number in self.issues:
            raw = self.issues[number]
            return {"author": raw["author"]["login"], "body": raw["body"],
                    "created_at": "2026-12-30T00:00:00Z", "is_pr": False,
                    "state": str(raw["state"]).lower()}
        if number in self.prs:
            raw = self.prs[number]
            return {"author": raw["author"]["login"], "body": raw["body"],
                    "created_at": "2026-12-30T00:00:00Z", "is_pr": True,
                    "state": str(self.pr_state.get(number, "OPEN")).lower()}
        return None

    def open_issues(self, repo, limit=100):
        return [dict(raw) for num, raw in self.issues.items()
                if str(raw.get("state") or "OPEN").upper() == "OPEN"]

    def open_prs(self, repo, limit=30):
        return [dict(raw) for num, raw in self.prs.items()
                if str(self.pr_state.get(num, "OPEN")).upper() == "OPEN"]

    def open_pr_checks(self, repo, *args, **kwargs):
        return []

    def notifications(self, repo=None):
        return []

    def issue_comments(self, repo, since=None, limit=100):
        return []

    def issues_with_label(self, repo, label, state="all"):
        out = []
        for number, raw in self.issues.items():
            names = [row.get("name") for row in raw.get("labels") or ()]
            if label not in names:
                continue
            out.append(Issue(number=number, title=raw["title"], body=raw["body"],
                             author=raw["author"]["login"], state=raw["state"],
                             labels=list(names)))
        return out

    def issue_view(self, repo, number):
        raw = self.issues.get(int(number))
        if raw is None:
            return None
        return {"number": int(number), "title": raw["title"], "body": raw["body"],
                "author": raw["author"]["login"], "state": raw["state"],
                "labels": [row.get("name") for row in raw.get("labels") or ()]}

    def pr_view(self, repo, number):
        raw = self.prs.get(int(number))
        if raw is None:
            return None
        return {"number": int(number), "title": raw["title"], "body": raw["body"],
                "author": raw["author"]["login"], "state": self.pr_state.get(int(number), "OPEN"),
                "headRefOid": raw["headRefOid"], "headRefName": raw["headRefName"],
                "files": [], "mergeable": "MERGEABLE"}

    def ref_kind_state(self, repo, number):
        item = self.items.get(int(number))
        if item is None:
            return None
        kind, state = item
        if kind == "pr" and str(state).upper() == "MERGED":
            return "merged", True
        return str(state).lower(), kind == "pr"

    def ref_state(self, repo, number):
        answer = self.ref_kind_state(repo, number)
        return answer[0] if answer else None

    def issue_close_details(self, repo, number):
        return SimpleNamespace(actor="efty-swarm-bot", state_reason="completed",
                               closed_at="2027-01-01T11:00:00Z", comment="")

    def close_issue(self, repo, number, comment=""):
        self.closed.append((int(number), str(comment or "")))
        raw = self.issues.get(int(number))
        if raw is not None:
            raw["state"] = "CLOSED"
        self.items[int(number)] = ("issue", "CLOSED")
        return True

    def mark_notification_read(self, notif_id):
        return True


class E2ETopicScopeTests(HomeCase):
    def test_one_home_approval_runs_slices_pr_review_qa_merge_and_tracking_close(self):
        adapter = E2EAdapter()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)
        logs = []

        class Capture(logging.Handler):
            def emit(self, record):
                logs.append(record.getMessage())

        handler = Capture()
        handler.setLevel(logging.WARNING)
        logging.getLogger("swarmly.telegram").addHandler(handler)
        logging.getLogger("swarmly.github").addHandler(handler)
        self.addCleanup(logging.getLogger("swarmly.telegram").removeHandler, handler)
        self.addCleanup(logging.getLogger("swarmly.github").removeHandler, handler)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_project(store, members=MEMBERS, topic_members=ROSTERS)
            await store.refresh()
            for tid, title in ((HOME, "Home"), (TOPIC, "Login fixes")):
                await store.write(K.topic(tid), Topic(
                    topic_id=tid, chat_id=GROUP, title=title, status="open",
                    opened_by="admin", opened_at="2027-01-01T00:00:00Z",
                    last_activity="2027-01-01T00:00:00Z", links=[]).to_dict())
            await store.refresh()
            home._rebuild_router()

            client = E2EClient()
            home.config.github = GitHubSettings(
                login="test-bot", logins=["test-bot"], poll_minutes=5,
                backlog_hours=24, tracking_label="tracking")
            home._gh_client = client
            watcher = GitHubWatcher(
                home.config, client=client,
                state_path=Path(self._tmp.name) / "poll.json", channel=home)
            watcher._may_poll = lambda: True
            delivered = []

            async def deliver(project, incoming, chat_id, thread_id, router):
                delivered.append((thread_id, incoming.text))
                return AdapterReply(text="ok", ok=True)

            watcher._deliver = deliver
            await watcher.poll_once()                 # empty baseline

            # 1. The admin approves the tracking root in home; home routes it to a new topic.
            client.add_issue(ROOT, title="Root work",
                             body="\n".join(f"- [ ] #{n}" for n in SLICES),
                             labels=("tracking",))
            adapter.replies = ["Noted the approval."]
            await home.handle_event(self.admin("Approved #2000", thread_id=HOME,
                                               message_id=1))
            await self.drain(home)
            self.assertTrue(approvals_mod.is_approved(store, REPO, ROOT))
            tid = None
            for key in store.keys("topic/"):
                place = K.topic_of(key)
                if place is None or place[1] is not None:
                    continue
                data = store.read(key) or {}
                if any(str(lk.get("ref") or "") == ROOT_URL
                       for lk in data.get("links") or ()):
                    tid = int(place[0])
                    break
            self.assertIsNotNone(tid, "the approved root did not open a topic")
            self.assertNotIn(tid, (HOME, TOPIC))
            root_topic = store.read(K.topic(tid)) or {}
            self.assertIn(f"{REPO.lower()}#{ROOT}", root_topic.get("approved_roots") or [])
            after_approval = len(home._test_sender.sent)

            # 2. Coordinator files three slices with arbitrary wording; LINK/ASSIGN/PHASE accepted.
            def file_slices(_message):
                client.add_issue(SLICES[0], title="Slice A",
                                 body=f"Slice A of #{ROOT}, tracked in it")
                client.add_issue(SLICES[1], title="Slice B",
                                 body=f"Second piece, related to #{ROOT}")
                client.add_issue(SLICES[2], title="Slice C",
                                 body=f"Fixes #{ROOT}")

            adapter.on_respond = file_slices
            adapter.replies = [
                "\n".join(f"LINK: #{n} as work" for n in SLICES) + "\n"
                f"ASSIGN: @Antigravity #{SLICES[0]} as developer\n"
                f"ASSIGN: @Codex #{SLICES[1]} as developer\n"
                f"ASSIGN: @Antigravity #{SLICES[2]} as developer\n"
                + "\n".join(f"PHASE: #{n} development" for n in SLICES)]
            await home.handle_event(self.admin("file the slices", thread_id=tid,
                                               message_id=2))
            await self.drain(home)
            links = {str(lk.get("ref") or "").rsplit("/", 1)[-1]: lk
                     for lk in (store.read(K.topic(tid)) or {}).get("links") or []}
            for number in SLICES:
                link = links.get(str(number))
                self.assertIsInstance(link, dict, f"slice #{number} was not linked")
                self.assertEqual(link.get("role"), "work")
                self.assertEqual(link.get("phase"), "development")
                self.assertTrue(link.get("assignees"), link)
                self.assertTrue(approvals_mod.is_approved(store, REPO, number))
                self.assertIsNone(store.read(K.waiting(REPO, number)))
                self.assertIsNone(store.read(K.route(REPO, number)))

            # 3. The developer's PR links itself; reviewer is assigned on the work link.
            client.add_pr(PR, title="Slice A PR",
                          body="Closes #2001\nCloses #2002\nCloses #2003")
            outcome = await watcher.poll_once()
            await self.drain(home)
            pr_links = [lk for lk in (store.read(K.topic(tid)) or {}).get("links") or []
                        if str(lk.get("ref") or "") == PR_URL]
            self.assertEqual(len(pr_links), 1,
                             f"the swarm PR did not link itself: {outcome.errors}")
            self.assertEqual(pr_links[0].get("role"), "work")
            self.assertTrue(approvals_mod.is_approved(store, REPO, PR))
            self.assertIsNone(store.read(K.waiting(REPO, PR)))
            self.assertIsNone(store.read(K.route(REPO, PR)))
            adapter.replies = [f"ASSIGN: @Reasonix {PR_URL} as reviewer"]
            await home.handle_event(self.admin("assign reviewer", thread_id=tid,
                                               message_id=3))
            await self.drain(home)
            pr_links = [lk for lk in (store.read(K.topic(tid)) or {}).get("links") or []
                        if str(lk.get("ref") or "") == PR_URL]
            roles = [(a.get("agent"), a.get("as"))
                     for a in pr_links[0].get("assignees") or []]
            self.assertIn(("Reasonix", "reviewer"), roles, roles)

            # 4. Review and QA pass at the head; the coordinator merges; tracking closes.
            review = _role_comment("reviewer", HEAD, "Reasonix")
            qa = _role_comment("qa-tester", HEAD, "Antigravity")
            view = {
                "headRefOid": HEAD,
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                "commits": [{"authors": [{"name": "DeepSeek"}]}],
                "files": ["swarmly/telegram/channel.py"],
                "comments": [{"body": review}, {"body": qa}],
            }
            self.assertEqual(evaluate(view), [],
                             "review and QA pass did not satisfy the merge gate")
            client.pr_state[PR] = "MERGED"
            client.items[PR] = ("pr", "MERGED")
            for number in SLICES:
                client.issues[number]["state"] = "CLOSED"
                client.items[number] = ("issue", "CLOSED")
            final = await watcher.poll_once()
            await self.drain(home)
            self.assertIn(ROOT, [number for number, _comment in client.closed],
                          f"the tracking issue did not close: {client.closed}")
            close_comment = next(comment for number, comment in client.closed
                                 if number == ROOT)
            for number in SLICES:
                self.assertIn(f"#{number}", close_comment)
            self.assertTrue(delivered, "no round-end report was delivered")

            # 5. After the first approval: zero admin messages, cards, owed rows or refusals.
            texts = [row["text"] for row in home._test_sender.sent[after_approval:]]
            all_texts = [row["text"] for row in home._test_sender.sent]
            self.assertFalse(any("Registry refused" in text or "not approved" in text
                                 or "not placed" in text for text in all_texts),
                             all_texts)
            for text in texts:
                self.assertNotIn("Approve #", text, text)
                self.assertNotIn("approval card", text.lower(), text)
            approval_cards = [card for card in home._topic_cards.values()
                              if getattr(card, "kind", "") == "approval"]
            self.assertEqual(approval_cards, [],
                             f"an approval card was posted: {approval_cards}")
            admin_rows = [row for row in home.owed_store().load()
                          if row.is_open and str(row.debtor or "").lower() == "admin"]
            self.assertEqual(admin_rows, [], f"admin owed rows opened: {admin_rows}")
            refusals = [line for line in logs
                        if "refused control line" in line or " not approved" in line
                        or "not placed" in line]
            self.assertEqual(refusals, [], f"refusals were logged: {refusals}")

        run(go())


class RulebookAndGuideTests(unittest.TestCase):
    """Rule 8: the rulebooks and the user guide state the topic-scope rule and no longer
    describe per-item approvals or inheritance through exact body wording."""

    def test_rulebooks_and_guide_state_topic_approval_scope(self):
        from swarmly.telegram.guide import read_guide
        coord = " ".join(load_role("coordinator").instructions.replace("*", "").split())
        dev = " ".join(load_role("developer").instructions.replace("*", "").split())
        for text in (coord, dev):
            self.assertIn("Topic approval scope", text)
            self.assertIn("home", text)
        self.assertIn("One admin approval of the root in home starts the topic", coord)
        self.assertIn("runs to merge on its own", coord)
        self.assertIn("no per-item approval", coord)
        self.assertIn("admin owed/WAIT row", coord)
        self.assertIn("never ask per slice or merge", dev)
        self.assertIn("reviewers may use tracking/reference links", dev)
        self.assertIn("outside items need admin approval", dev)
        guide = read_guide()
        self.assertIn("One admin approval starts a topic", guide)
        self.assertIn("Everything swarm-authored inside that topic is in scope", guide)
        self.assertIn("no approval card, admin owed or WAIT row", guide)
        self.assertIn("outside (non-swarm) accounts", guide)
        self.assertNotIn("Only the admin approves a GitHub item's work", guide)
        self.assertNotIn("a child of an unapproved or dismissed parent", guide)


if __name__ == "__main__":
    unittest.main()
