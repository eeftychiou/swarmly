"""Agents may not write the transport's merge-gate marker comments (#541 security).

The bots share one GitHub login, so the gate cannot tell who posted a comment. The guard
must therefore refuse any agent write whose payload carries the eligibility or QA stand-in
marker; only the guard's own ``_gh_run`` post (straight to the real gh) may write them.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from swarmly.telegram import guard
from swarmly.telegram import merge_gate as mg
from swarmly.telegram.guard import REFUSED, prepare, refusal

HEAD = "95de3e0bc3af50ba13b6f3cf909c003e2519f40c"
REPO = "eeftychiou/swarmly"
PR = 547
TWO = {"Claudebot": ["coordinator", "reviewer", "qa-tester"],
       "DeepSeek": ["developer"]}


def marker_body(marker=mg.QA_STANDIN_MARKER, alias="Claudebot", head=HEAD, pr=PR):
    payload = {"alias": alias, "covers": [], "head": head, "pr": pr,
               "reason": "stand-in", "repo": REPO}
    return f"{marker} {json.dumps(payload, sort_keys=True)} -->\nrecord"


def view(*comments):
    return {
        "headRefOid": HEAD, "number": PR,
        "url": f"https://github.com/{REPO}/pull/{PR}",
        "files": [],
        "comments": [{"body": body} for body in comments],
        "statusCheckRollup": [{"name": "lint", "status": "COMPLETED",
                               "conclusion": "SUCCESS"}],
        "commits": [{"authors": [{"name": "Antigravity"}]}],
    }


def verdict():
    return (f"Reviewed at {HEAD[:7]}.\n**Verdict: merge.**\n"
            f"QA: pass at {HEAD[:7]}.\n— Claudebot")


class MarkerRefusalTests(unittest.TestCase):
    def test_writes_carrying_either_marker_are_refused_for_every_role(self):
        for marker in (mg.QA_STANDIN_MARKER, mg.ELIGIBLE_MARKER):
            body = marker_body(marker)
            commands = [
                ("pr comment", ["pr", "comment", str(PR), "--body", body]),
                ("pr comment edit-last", ["pr", "comment", str(PR), "--edit-last",
                                          "--body", body]),
                ("issue comment", ["issue", "comment", str(PR), "--body", body]),
                ("pr review", ["pr", "review", str(PR), "--body", body]),
                ("pr edit", ["pr", "edit", str(PR), "--body", body]),
                ("inline body=", ["pr", "comment", str(PR), f"--body={body}"]),
                ("api field", ["api", "-X", "POST",
                               f"repos/eeftychiou/swarmly/issues/{PR}/comments",
                               "-f", f"body={body}"]),
                ("api raw-field", ["api", "-X", "POST",
                                   f"repos/eeftychiou/swarmly/issues/{PR}/comments",
                                   "--raw-field", f"body={body}"]),
                ("api field inline", ["api", "-X", "POST",
                                      f"repos/eeftychiou/swarmly/issues/{PR}/comments",
                                      f"--field=body={body}"]),
            ]
            for role in ("developer", "reviewer", "qa-tester", "coordinator"):
                for label, args in commands:
                    with self.subTest(marker=marker[:20], role=role, command=label):
                        why = refusal(role, "gh", args)
                        self.assertIsNotNone(why, (role, label))
                        self.assertIn("marker", why)

    def test_body_file_and_api_file_payloads_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "body.md"
            path.write_text(marker_body(), encoding="utf-8")
            cases = [
                ("pr comment --body-file", ["pr", "comment", str(PR),
                                            "--body-file", str(path)]),
                ("pr comment -F", ["pr", "comment", str(PR), "-F", str(path)]),
                ("pr comment -F attached", ["pr", "comment", str(PR), f"-F{path}"]),
                ("pr comment --body-file=", ["pr", "comment", str(PR),
                                             f"--body-file={path}"]),
                ("issue comment --body-file", ["issue", "comment", str(PR),
                                               "--body-file", str(path)]),
                ("pr review --body-file", ["pr", "review", str(PR),
                                           "--body-file", str(path)]),
                ("pr edit --body-file", ["pr", "edit", str(PR),
                                         "--body-file", str(path)]),
                ("api -F body=@file", ["api", "-X", "POST",
                                       f"repos/eeftychiou/swarmly/issues/{PR}/comments",
                                       "-F", f"body=@{path}"]),
                ("api -Fbody=@file", ["api", "-X", "POST",
                                      f"repos/eeftychiou/swarmly/issues/{PR}/comments",
                                      f"-Fbody=@{path}"]),
                ("api --field body=@file", ["api", "-X", "POST",
                                            f"repos/eeftychiou/swarmly/issues/{PR}/comments",
                                            "--field", f"body=@{path}"]),
                ("api --input", ["api", "-X", "POST",
                                 f"repos/eeftychiou/swarmly/issues/{PR}/comments",
                                 "--input", str(path)]),
            ]
            for label, args in cases:
                with self.subTest(command=label):
                    why = refusal("developer", "gh", args)
                    self.assertIsNotNone(why, label)
                    self.assertIn("marker", why)

    def test_unreadable_stdin_payload_sources_are_refused(self):
        cases = [
            ["pr", "comment", str(PR), "--body-file", "-"],
            ["api", "-X", "POST", "repos/eeftychiou/swarmly/issues/547/comments",
             "-F", "body=@-"],
            ["api", "-X", "POST", "repos/eeftychiou/swarmly/issues/547/comments",
             "--input", "-"],
        ]
        for args in cases:
            with self.subTest(args=args):
                why = refusal("developer", "gh", args)
                self.assertIsNotNone(why, args)

    def test_ordinary_comments_are_not_refused(self):
        cases = [
            ("developer", ["pr", "comment", str(PR), "--body", "Looks good — DeepSeek"]),
            ("reviewer", ["pr", "review", str(PR),
                          "--body", f"Verdict: merge at {HEAD[:7]}\n— Reasonix"]),
            ("coordinator", ["pr", "comment", str(PR), "--body", "Merged by Claudebot"]),
        ]
        for role, args in cases:
            with self.subTest(role=role):
                self.assertIsNone(refusal(role, "gh", args))


class ShortHeadHardeningTests(unittest.TestCase):
    def test_a_short_declaration_head_does_not_match(self):
        for short in ("9", HEAD[:6], "not-hex"):
            payload = {"alias": "Claudebot", "covers": [], "head": short, "pr": PR,
                       "reason": "stand-in", "repo": REPO}
            marker = f"{mg.QA_STANDIN_MARKER} {json.dumps(payload, sort_keys=True)} -->"
            missing = mg.evaluate(view(verdict(), marker), eligible=TWO)
            with self.subTest(head=short):
                self.assertTrue(any("different bots" in item for item in missing), missing)

    def test_a_seven_character_declaration_head_still_counts(self):
        payload = {"alias": "Claudebot", "covers": [], "head": HEAD[:7], "pr": PR,
                   "reason": "stand-in", "repo": REPO}
        marker = f"{mg.QA_STANDIN_MARKER} {json.dumps(payload, sort_keys=True)} -->"
        single = {}
        missing = mg.evaluate(view(verdict(), marker), eligible=TWO, single=single)
        self.assertEqual(missing, [])
        self.assertTrue(single.get("single_verifier"))

    def test_a_short_eligibility_head_does_not_freeze_a_roster(self):
        record = mg.eligibility_record("9", TWO)
        rows = {"comments": [{"body": verdict()}, {"body": record}]}
        self.assertEqual(mg.eligibility_from_view(rows, HEAD, authors=()), {})


class EscapedMarkerTests(unittest.TestCase):
    """#922: JSON ``--input`` files and GraphQL string escapes are decoded before matching."""

    @staticmethod
    def escaped_body(marker, escape="\\u003c"):
        raw = marker_body(marker)
        escaped = raw.replace("<!--", f"{escape}!--")
        return raw, escaped

    def test_json_input_with_unicode_escaped_marker_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            for index, marker in enumerate((mg.QA_STANDIN_MARKER, mg.ELIGIBLE_MARKER)):
                raw, escaped = self.escaped_body(marker)
                for label, payload in (
                    ("flat", {"body": raw}),
                    ("nested", {"outer": [{"body": raw}]}),
                    ("key", {raw: "value"}),
                ):
                    with self.subTest(marker=marker[:20], payload=label):
                        path = Path(tmp) / f"marker{index}_{label}.json"
                        text = json.dumps(payload).replace("<", "\\u003c")
                        self.assertNotIn(marker, text)
                        path.write_text(text, encoding="utf-8")
                        why = refusal("developer", "gh", [
                            "api", "-X", "POST",
                            "repos/eeftychiou/swarmly/issues/547/comments",
                            "--input", str(path)])
                        self.assertIsNotNone(why, label)
                        self.assertIn("marker", why)

    def test_graphql_string_escaped_marker_is_refused(self):
        for marker in (mg.QA_STANDIN_MARKER, mg.ELIGIBLE_MARKER):
            for escape in ("\\u003c", "\\u{3c}"):
                raw, escaped = self.escaped_body(marker, escape=escape)
                query = f'mutation{{addComment(input:{{body:"{escaped}"}}){{clientMutationId}}}}'
                self.assertNotIn(marker, query)
                shapes = [
                    ["api", "graphql", "-f", f"query={query}"],
                    ["api", "graphql", "--raw-field", f"query={query}"],
                    ["api", "graphql", "--field", f"query={query}"],
                    ["api", "graphql", "-F", f"query={query}"],
                    ["api", "graphql", f"--raw-field=query={query}"],
                    ["api", "graphql", f"--field=query={query}"],
                    ["api", "graphql", f"-fquery={query}"],
                    ["api", "graphql", f"-Fquery={query}"],
                    ["api", "-X", "POST", "graphql", "-f", f"query={query}"],
                    ["--repo", "eeftychiou/swarmly", "api", "graphql", "-f",
                     f"query={query}"],
                ]
                for args in shapes:
                    with self.subTest(marker=marker[:20], escape=escape, args=args[:4]):
                        why = refusal("developer", "gh", args)
                        self.assertIsNotNone(why, args)
                        self.assertIn("marker", why)

    def test_graphql_escaped_marker_letters_beyond_the_opening_are_refused(self):
        marker = mg.QA_STANDIN_MARKER
        raw = marker_body(marker)
        for escaped in (
            raw.replace("<!--", "<\\u0021\\u002d\\u002d"),
            raw.replace("warmly", "w\\u0061rmly"),
            raw.replace("<!--", "\\u003c\\u0021\\u002d\\u002d"),
        ):
            query = f'mutation{{addComment(input:{{body:"{escaped}"}}){{clientMutationId}}}}'
            self.assertNotIn(marker, query)
            with self.subTest(escaped=escaped[:20]):
                why = refusal("developer", "gh",
                              ["api", "graphql", "-f", f"query={query}"])
                self.assertIsNotNone(why)
                self.assertIn("marker", why)

    def test_unreadable_graphql_query_file_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.graphql"
            why = refusal("developer", "gh",
                          ["api", "graphql", "-F", f"query=@{missing}"])
            self.assertIsNotNone(why)
            self.assertIn("marker", why)

    def test_non_utf8_json_input_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_bytes(b'{"body": "\xff\xfe"}')
            why = refusal("developer", "gh", [
                "api", "-X", "POST",
                "repos/eeftychiou/swarmly/issues/547/comments", "--input", str(path)])
            self.assertIsNotNone(why)
            self.assertIn("marker", why)

    def test_graphql_query_file_with_escaped_marker_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            for marker in (mg.QA_STANDIN_MARKER, mg.ELIGIBLE_MARKER):
                raw, escaped = self.escaped_body(marker)
                query = f'mutation{{addComment(input:{{body:"{escaped}"}}){{clientMutationId}}}}'
                path = Path(tmp) / "query.graphql"
                path.write_text(query, encoding="utf-8")
                for args in (
                    ["api", "graphql", "-F", f"query=@{path}"],
                    ["api", "graphql", f"-Fquery=@{path}"],
                ):
                    with self.subTest(marker=marker[:20], args=args[-1]):
                        why = refusal("developer", "gh", args)
                        self.assertIsNotNone(why)
                        self.assertIn("marker", why)

    def test_graphql_query_in_json_input_double_escape_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            for marker in (mg.QA_STANDIN_MARKER, mg.ELIGIBLE_MARKER):
                raw, escaped = self.escaped_body(marker)
                query = (f'mutation{{addComment(input:{{body:"{escaped}"}})'
                         "{clientMutationId}}")
                path = Path(tmp) / "graphql.json"
                path.write_text(json.dumps({"query": query}), encoding="utf-8")
                with self.subTest(marker=marker[:20]):
                    why = refusal("developer", "gh", [
                        "api", "graphql", "--input", str(path)])
                    self.assertIsNotNone(why)
                    self.assertIn("marker", why)

    def test_unparseable_json_input_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            for text in ("{not json", "[] trailing", '{"body": NaN}'):
                path = Path(tmp) / "bad.json"
                path.write_text(text, encoding="utf-8")
                with self.subTest(text=text):
                    why = refusal("developer", "gh", [
                        "api", "-X", "POST",
                        "repos/eeftychiou/swarmly/issues/547/comments",
                        "--input", str(path)])
                    self.assertIsNotNone(why)
                    self.assertIn("marker", why)

    def test_unreadable_input_file_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.json"
            why = refusal("developer", "gh", [
                "api", "-X", "POST",
                "repos/eeftychiou/swarmly/issues/547/comments",
                "--input", str(missing)])
            self.assertIsNotNone(why)
            self.assertIn("marker", why)

    def test_malformed_graphql_escape_fails_closed(self):
        for bad in ('mutation{addComment(input:{body:"\\u12"})}',
                    'mutation{addComment(input:{body:"\\q"})}'):
            with self.subTest(query=bad):
                why = refusal("developer", "gh",
                              ["api", "graphql", "-f", f"query={bad}"])
                self.assertIsNotNone(why)
                self.assertIn("marker", why)

    def test_benign_escaped_inputs_are_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "body.json"
            path.write_text(
                '{"body": "\\u003c!-- not a marker --\\u003e", "n": 1}',
                encoding="utf-8")
            why = refusal("developer", "gh", [
                "api", "-X", "POST",
                "repos/eeftychiou/swarmly/issues/547/comments","--input", str(path)])
            self.assertIsNone(why, why)
        query = 'mutation{addComment(input:{body:"\\u003c-- not a marker"}){clientMutationId}}'
        why = refusal("developer", "gh", ["api", "graphql", "-f", f"query={query}"])
        self.assertIsNone(why, why)


@unittest.skipIf(os.name == "nt", "the POSIX wrapper is tested here")
class MarkerRefusalThroughGuardTests(unittest.TestCase):
    def test_the_wrapper_refuses_escaped_json_and_graphql_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            log = Path(tmp) / "calls.log"
            fake = bin_dir / "gh"
            fake.write_text(
                "#!/bin/sh\n"
                'printf "%s\\n" "$*" >> "$GH_LOG"\n'
                "exit 0\n")
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            env = prepare(Path(tmp) / "guard", "developer",
                          {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
                          alias="Claudebot")
            env = {**env, "GH_LOG": str(log)}
            path = Path(tmp) / "body.json"
            text = json.dumps({"body": marker_body()}).replace("<", "\\u003c")
            path.write_text(text, encoding="utf-8")
            runs = [
                ["api", "-X", "POST",
                 "repos/eeftychiou/swarmly/issues/547/comments", "--input", str(path)],
                ["api", "graphql", "-f",
                 'query=mutation{addComment(input:{body:"\\u003c!-- swarmly-qa-standin: x'
                 ' -->"}){clientMutationId}}'],
            ]
            for args in runs:
                with self.subTest(args=args[:3]):
                    done = subprocess.run(["gh", *args], env=env,
                                          capture_output=True, text=True)
                    self.assertEqual(done.returncode, REFUSED, done.stderr)
                    self.assertIn("marker", done.stderr)
            self.assertFalse(log.exists(), "the fake gh was called despite escaped markers")

    def test_the_wrapper_refuses_the_marker_and_the_shared_signer_stays_blocked(self):
        for marker in (mg.QA_STANDIN_MARKER, mg.ELIGIBLE_MARKER):
            with self.subTest(marker=marker[:20]), tempfile.TemporaryDirectory() as tmp:
                bin_dir = Path(tmp) / "bin"
                bin_dir.mkdir()
                log = Path(tmp) / "calls.log"
                fake = bin_dir / "gh"
                fake.write_text(
                    "#!/bin/sh\n"
                    'printf "%s\\n" "$*" >> "$GH_LOG"\n'
                    "exit 0\n")
                fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
                env = prepare(Path(tmp) / "guard", "developer",
                              {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
                              alias="Claudebot")
                env = {**env, "GH_LOG": str(log)}
                done = subprocess.run(
                    ["gh", "pr", "comment", str(PR), "--body", marker_body(marker)],
                    env=env, capture_output=True, text=True)
                self.assertEqual(done.returncode, REFUSED, done.stderr)
                self.assertIn("marker", done.stderr)
                self.assertFalse(log.exists(), "the fake gh was called despite the marker")
                # Nothing was posted, so the shared signer is still blocked by the gate.
                missing = mg.evaluate(view(verdict()), eligible=TWO)
                self.assertTrue(any("different bots" in item for item in missing), missing)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
