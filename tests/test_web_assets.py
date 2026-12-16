"""Dashboard v2 2.1: the page's own files are served and shipped (#576).

The page used to be one string in ``webui.py``: styles, markup and script inline. 2.1 splits
it into ``web/index.html``, ``web/app.js`` and ``web/style.css``, served from ``/``,
``/app.js`` and ``/style.css``, without a visible change -- and puts them in the wheel, so an
installed transport still serves them.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from swarmly.telegram import webui

REPO = Path(webui.__file__).resolve().parents[2]
WEB = REPO / "swarmly" / "telegram" / "web"


def app_js() -> str:
    return getattr(webui, "APP_JS", "")


def style_css() -> str:
    return getattr(webui, "STYLE_CSS", "")


def get(url: str) -> tuple[int, str, bytes]:
    """(status, content type, body), so a missing route is an assertion, not an exception."""
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, response.headers.get("Content-Type", ""), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), exc.read()


class TestTheSplitPage(unittest.TestCase):
    def test_the_page_links_its_own_two_files_and_carries_no_inline_code(self):
        page = webui.page_html(title="Swarm", every=3.0)
        self.assertIn('<link rel="stylesheet" href="/style.css">', page)
        self.assertIn('<script src="/app.js"></script>', page)
        self.assertNotIn("<style>", page)
        self.assertNotIn("<script>", page)

    def test_what_the_script_needs_from_the_server_comes_through_the_markup(self):
        page = webui.page_html(title="Swarm", every=7.0)
        for marker in ('data-state="/state.json"', 'data-memory="/memory.json"',
                       'data-action="/api/action"', 'data-every="7000"'):
            self.assertIn(marker, page)
        script = app_js()
        self.assertIn("const STATE = CFG.state;", script)
        self.assertIn("const MEMORY = CFG.memory;", script)
        self.assertIn("const ACTION = CFG.action;", script)
        self.assertIn("const EVERY = Number(CFG.every)", script)

    def test_the_files_exist_and_hold_the_old_sections(self):
        for name in ("index.html", "app.js", "style.css"):
            self.assertTrue((WEB / name).is_file(), name)
        self.assertIn("function tick()", app_js())
        self.assertIn("--bg:", style_css())

    def test_the_page_still_fetches_nothing_from_another_origin(self):
        page = webui.page_html(title="Swarm")
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)
        self.assertNotIn("//cdn", page)


class TestTheServerServesThem(unittest.TestCase):
    def test_root_and_both_files_have_their_content_types(self):
        server = webui.DashboardServer(lambda: {"bots": []}, port=0)
        try:
            base = server.start().rstrip("/")
            for path, content_type in (
                    ("/", "text/html; charset=utf-8"),
                    ("/app.js", "text/javascript; charset=utf-8"),
                    ("/style.css", "text/css; charset=utf-8")):
                status, got_type, body = get(base + path)
                self.assertEqual(status, 200, path)
                self.assertEqual(got_type, content_type, path)
                self.assertTrue(body, path)
        finally:
            server.stop()


class TestTheWheelContainsThem(unittest.TestCase):
    def test_a_built_wheel_ships_the_page_and_its_files(self):
        out = tempfile.mkdtemp(prefix="swarmly-wheel-")
        uv = shutil.which("uv")
        if uv:
            command = [uv, "build", "--wheel", "--out-dir", out]
        else:
            command = [sys.executable, "-m", "pip", "wheel", "--no-deps",
                       "--wheel-dir", out, "."]
        try:
            built = subprocess.run(command, cwd=str(REPO), capture_output=True, text=True,
                                   timeout=300)
        except FileNotFoundError as exc:                # no builder from this interpreter
            self.skipTest(f"no wheel builder: {exc}")
        self.assertEqual(built.returncode, 0, built.stderr[-2000:])
        wheels = sorted(Path(out).glob("*.whl"))
        self.assertEqual(len(wheels), 1, built.stdout[-1000:])
        with zipfile.ZipFile(wheels[0]) as archive:
            names = set(archive.namelist())
        for name in ("swarmly/telegram/web/index.html", "swarmly/telegram/web/app.js",
                     "swarmly/telegram/web/style.css"):
            self.assertIn(name, names)
