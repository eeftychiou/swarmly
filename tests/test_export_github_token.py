"""github.token_env reaches the transport's own git as GH_TOKEN (CT100, 8 Dec)."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from swarmly.telegram.cli import export_github_token


def _config(token_env):
    github = None if token_env is None else SimpleNamespace(token_env=token_env)
    return SimpleNamespace(github=github)


class ExportGitHubTokenTest(unittest.TestCase):
    def test_named_token_becomes_gh_token(self):
        env = {"GH_TOKEN_SWARM": "tok-swarm"}
        self.assertTrue(export_github_token(_config("GH_TOKEN_SWARM"), env))
        self.assertEqual(env["GH_TOKEN"], "tok-swarm")

    def test_named_token_wins_over_another_gh_token(self):
        env = {"GH_TOKEN_SWARM": "tok-swarm", "GH_TOKEN": "someone-else"}
        self.assertTrue(export_github_token(_config("GH_TOKEN_SWARM"), env))
        self.assertEqual(env["GH_TOKEN"], "tok-swarm")

    def test_nothing_to_do(self):
        for config, env in ((_config(None), {"X": "1"}),
                            (_config("GH_TOKEN"), {"GH_TOKEN": "t"}),
                            (_config("GH_TOKEN_SWARM"), {})):
            before = dict(env)
            self.assertFalse(export_github_token(config, env))
            self.assertEqual(env, before)


if __name__ == "__main__":
    unittest.main()
