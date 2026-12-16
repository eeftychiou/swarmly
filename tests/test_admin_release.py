"""Admin-signed quarantine release records (#676)."""

from __future__ import annotations

import base64
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from swarmly.state import keys as K
from swarmly.telegram import admin_release as ar
from swarmly.telegram.config import ConfigError
from swarmly.telegram.state_link import StateLink
from tests.test_telegram_channel import make_channel, make_config

ROOT = Path(__file__).resolve().parent.parent
EVENT = "g:1"


class SignatureTests(unittest.TestCase):
    def setUp(self):
        self.private, self.public = ar.generate_keypair()
        self.record = ar.sign_release(EVENT, ["Codex", "hermes"], self.private, at=1000.0)

    def test_a_signed_release_verifies_only_for_its_event_and_aliases(self):
        self.assertTrue(ar.verify_release(self.record, EVENT, self.public))
        self.assertTrue(ar.verify_release(self.record, EVENT, self.public, alias="codex"))
        self.assertEqual(self.record["aliases"], ["codex", "hermes"])
        self.assertFalse(ar.verify_release(self.record, EVENT, self.public, alias="other"))
        self.assertFalse(ar.verify_release(self.record, "g:2", self.public))
        self.assertFalse(ar.verify_release(self.record, EVENT, None))

    def test_a_forged_or_tampered_record_is_refused(self):
        forged = dict(self.record, signature="ed25519:AAAA")
        unsigned = {k: v for k, v in self.record.items() if k != "signature"}
        other_private, other_public = ar.generate_keypair()
        wrong_key = ar.sign_release(EVENT, ["codex"], other_private, at=1000.0)
        self.assertFalse(ar.verify_release(forged, EVENT, self.public))
        self.assertFalse(ar.verify_release(unsigned, EVENT, self.public))
        self.assertFalse(ar.verify_release(wrong_key, EVENT, self.public))
        tampered = dict(self.record, aliases=["hermes"])
        self.assertFalse(ar.verify_release(tampered, EVENT, self.public))
        tampered = dict(self.record, event="g:2")
        self.assertFalse(ar.verify_release(tampered, EVENT, self.public))
        self.assertFalse(ar.verify_release(tampered, "g:2", self.public))
        # A valid signature under the wrong record kind/schema is still refused.
        self.assertFalse(ar.verify_release(dict(self.record, kind="other"), EVENT, self.public))
        self.assertFalse(ar.verify_release(dict(self.record, schema=2), EVENT, self.public))

    def test_a_signed_record_cannot_be_replayed_for_another_event(self):
        # The record was minted for g:1; a reader checking g:2 refuses it even if stored at
        # release/g:2 by copying the value.
        self.assertFalse(ar.verify_release(self.record, "g:2", self.public))
        self.assertFalse(ar.verify_release({"aliases": ["codex"], "event": EVENT},
                                           EVENT, self.public))

    def test_signing_requires_a_key_and_aliases(self):
        self.assertIsNone(ar.sign_release(EVENT, ["codex"], ""))
        self.assertIsNone(ar.sign_release("", ["codex"], self.private))
        self.assertIsNone(ar.sign_release(EVENT, [], self.private))
        self.assertIsNone(ar.sign_release(EVENT, ["  "], self.private))


class StoreFoldTests(unittest.TestCase):
    def channel(self, public_key):
        ch = make_channel(make_config(security={"admin_public_key": public_key}))
        return ch

    def test_the_state_fold_keeps_only_valid_event_scoped_release_records(self):
        private, public = ar.generate_keypair()
        ch = self.channel(public)
        link = StateLink(ch)
        signed = ar.sign_release(EVENT, ["codex"], private, at=1000.0)
        unsigned = {"kind": ar.KIND, "schema": ar.SCHEMA, "event": EVENT,
                    "aliases": ["codex"], "at": 1000.0}
        entries = {
            "release/g:1": NS(value=unsigned, writer="codex"),
            "release/g:2": NS(value=dict(signed, event="g:2"), writer="codex"),
            "release/g:3": NS(value=ar.sign_release("g:3", ["codex"], private, at=1.0),
                              writer="codex"),
            "release/g:4": NS(value=ar.sign_release("g:4", ["codex"], private, at=1.0),
                              writer="codex"),
        }

        class Store:
            ready = True
            base = {}
            log = NS(get=lambda key: entries.get(key))

            def keys(self, prefix=""):
                return sorted(k for k in entries if k.startswith(prefix))

            def read(self, key):
                return None

        link.store = Store()
        link.refresh_quarantine()
        # unsigned ignored; a signed g:1 record copied under g:2 has the wrong event; the
        # lease holder's writer name grants nothing; only the exact signed g:3/g:4 pass.
        self.assertEqual(sorted(link.quarantine_releases), ["g:3", "g:4"])

    def test_config_carries_the_public_key_and_signing_env_name(self):
        private, public = ar.generate_keypair()
        cfg = make_config(security={"admin_public_key": public,
                                    "admin_signing_key_env": "CUSTOM_ADMIN_KEY"})
        self.assertEqual(cfg.security.admin_public_key, public)
        self.assertEqual(cfg.security.admin_signing_key_env, "CUSTOM_ADMIN_KEY")
        with self.assertRaises(ConfigError):
            make_config(security={"admin_public_key": 42})
        with self.assertRaises(ConfigError):
            make_config(security={"admin_signing_key_env": "  "})
        self.assertEqual(
            make_config(security={"admin_public_key": public}).security.admin_signing_key_env,
            "SWARMLY_ADMIN_SIGNING_KEY")
        bad = make_config(security={"admin_public_key": "not-a-key"})
        self.assertTrue(any("admin_public_key" in item
                            for item in bad.validate(require_token=False)))
        # Valid base64 of the wrong length must be refused too (length check pinned).
        short = base64.b64encode(b"short").decode("ascii")
        bad_len = make_config(security={"admin_public_key": short})
        self.assertTrue(any("admin_public_key" in item
                            for item in bad_len.validate(require_token=False)), short)

    def test_key_setup_and_rotation_are_documented(self):
        text = (ROOT / "docs" / "HONEYTOKENS.md").read_text(encoding="utf-8")
        self.assertIn("admin_public_key", text)
        self.assertIn("SWARMLY_ADMIN_SIGNING_KEY", text)
        self.assertIn("rotat", text.lower())


if __name__ == "__main__":
    unittest.main()
