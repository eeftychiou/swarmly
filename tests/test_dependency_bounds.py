"""Dependency bounds and the collection-time guard for the aiogram/pydantic pair (#743).

aiogram 3.33+ builds RichTextUnion with pydantic's FailFast(), which is unhashable; Python's
typing.Union dedupe hashes it and `import aiogram` raises ``TypeError: unhashable type:
'FailFast'`` before any test runs. pyproject bounds aiogram to the known-good uv.lock pair, and
the test package turns a drifted environment into a clear collection error.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

try:
    import tomllib
except ImportError:                                     # Python 3.10
    import tomli as tomllib

from packaging.specifiers import SpecifierSet

ROOT = Path(__file__).resolve().parents[1]
BROKEN_VERSIONS = ("3.33.0", "3.34.0")
KNOWN_GOOD_PAIR = ("3.31.0", "2.13.5")


def pyproject():
    return tomllib.loads(Path(ROOT, "pyproject.toml").read_text(encoding="utf-8"))


def aiogram_requirements():
    data = pyproject()
    base = [item for item in data["project"]["dependencies"] if item.startswith("aiogram")]
    extra = [item for item in data["project"]["optional-dependencies"]["telegram"]
             if item.startswith("aiogram")]
    return base + extra


class DependencyBoundsTests(unittest.TestCase):
    def test_aiogram_is_bounded_away_from_the_broken_failfast_versions(self):
        requirements = aiogram_requirements()
        self.assertEqual(len(requirements), 2, requirements)
        for requirement in requirements:
            spec = SpecifierSet(requirement.split(";", 1)[0].removeprefix("aiogram"))
            with self.subTest(requirement=requirement):
                self.assertIn(KNOWN_GOOD_PAIR[0], spec)
                self.assertIn("3.32.0", spec)            # 3.32 works; the cap allows it
                for version in BROKEN_VERSIONS:
                    self.assertNotIn(version, spec)

    def test_the_lock_keeps_the_known_good_pair_and_matches_the_bounds(self):
        lock = tomllib.loads(Path(ROOT, "uv.lock").read_text(encoding="utf-8"))
        packages = {package["name"]: package for package in lock["package"]}
        self.assertEqual((packages["aiogram"]["version"], packages["pydantic"]["version"]),
                         KNOWN_GOOD_PAIR)
        declared = sorted(item.removeprefix("aiogram") for item in aiogram_requirements())
        locked = sorted(entry["specifier"] for entry in
                        packages["swarmly"]["metadata"]["requires-dist"]
                        if entry["name"] == "aiogram")
        self.assertEqual(locked, declared)


class CollectionGuardTests(unittest.TestCase):
    def deps(self):
        try:
            return importlib.import_module("tests.deps")
        except ImportError:
            self.fail("tests.deps collection guard is missing")

    def test_failfast_import_error_becomes_a_clear_collection_error(self):
        deps = self.deps()
        cause = TypeError("unhashable type: 'FailFast'")
        with self.assertRaises(RuntimeError) as caught:
            deps.check_aiogram_import_error(cause)
        message = str(caught.exception)
        self.assertIn("aiogram/pydantic dependency mismatch", message)
        self.assertIn("FailFast", message)
        self.assertIn("uv sync --frozen", message)
        self.assertIn("pydantic 2.13.5", message)
        self.assertIs(caught.exception.__cause__, cause)

    def test_a_missing_aiogram_stays_optional(self):
        deps = self.deps()
        self.assertIsNone(deps.check_aiogram_import_error(
            ImportError("No module named 'aiogram'")))

    def test_an_unrelated_type_error_is_not_reworded(self):
        deps = self.deps()
        error = TypeError("something else")
        with self.assertRaises(TypeError) as caught:
            deps.check_aiogram_import_error(error)
        self.assertIs(caught.exception, error)

    def test_pytest_collection_fails_with_the_clear_message_in_a_broken_env(self):
        self.deps()
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp, "aiogram")
            fake.mkdir()
            (fake / "__init__.py").write_text(
                'raise TypeError("unhashable type: \'FailFast\'")\n', encoding="utf-8")
            env = dict(os.environ)
            env["PYTHONPATH"] = tmp + os.pathsep + env.get("PYTHONPATH", "")
            result = subprocess.run(
                [sys.executable, "-m", "pytest", "--collect-only", "-q",
                 "tests/test_cost_estimate.py"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120)
        output = (result.stdout or "") + (result.stderr or "")
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("aiogram/pydantic dependency mismatch", output)
        self.assertIn("uv sync --frozen", output)

    def test_the_aiogram_pytest_autoload_plugin_is_disabled_before_the_guard(self):
        """#754: `-p no:aiogram` keeps aiogram 3.33+'s pytest11 plugin from importing it first.

        The fake distribution registers a pytest11 entry point named ``aiogram`` whose
        import raises the unhashable-FailFast TypeError. With pyproject's ``-p no:aiogram``
        pytest does not load it, so tests/__init__'s guard can print the clear message; the
        positive control (`-o addopts=`) lets the plugin load and shows the raw crash.
        """
        self.deps()
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp, "aiogram")
            fake.mkdir()
            (fake / "__init__.py").write_text(
                'raise TypeError("unhashable type: \'FailFast\'")\n', encoding="utf-8")
            dist = Path(tmp, "fake_aiogram-0.1.dist-info")
            dist.mkdir()
            (dist / "METADATA").write_text(
                "Metadata-Version: 2.1\nName: fake-aiogram\nVersion: 0.1\n",
                encoding="utf-8")
            (dist / "entry_points.txt").write_text(
                "[pytest11]\naiogram = aiogram\n", encoding="utf-8")
            env = dict(os.environ)
            env["PYTHONPATH"] = tmp + os.pathsep + env.get("PYTHONPATH", "")
            guarded = subprocess.run(
                [sys.executable, "-m", "pytest", "--collect-only", "-q",
                 "tests/test_cost_estimate.py"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120)
            exposed = subprocess.run(
                [sys.executable, "-m", "pytest", "-o", "addopts=", "--collect-only", "-q",
                 "tests/test_cost_estimate.py"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120)
        guarded_out = (guarded.stdout or "") + (guarded.stderr or "")
        exposed_out = (exposed.stdout or "") + (exposed.stderr or "")
        self.assertNotEqual(guarded.returncode, 0, guarded_out)
        self.assertIn("aiogram/pydantic dependency mismatch", guarded_out)
        self.assertIn("unhashable type: 'FailFast'", exposed_out)
        self.assertNotIn("aiogram/pydantic dependency mismatch", exposed_out)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
