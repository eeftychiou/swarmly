"""Admin-signed quarantine release records (#676).

A release record lives in the shared state store under ``release/<event>``. Any bot may write
that key, so the writer field proves nothing: the record counts only when it carries an Ed25519
signature, made with the admin's private key, over the record's event, target aliases and
timestamp. Every reader verifies against the pinned public key in ``security.admin_public_key``
and ignores unsigned, forged or differently-scoped records -- including a quarantined bot's
own writes, even while it holds the swarm lease.

The admin's private key is never in this repository or in a chat: it lives in the transport's
environment under the variable named by ``security.admin_signing_key_env`` (default
``SWARMLY_ADMIN_SIGNING_KEY``), read only when the admin's own Telegram action (the release
card's code via ``/unquarantine`` or typed ``/approve release <event> <code>``) mints a
record; the quarantine approval-card press signing path is a recorded scope cut (#776).
Rotation is the admin's: generate a
new key pair, put the new public key in every bot's config, restart them, then replace the
private key in the environment. Old records fail verification under the new key and a fresh
release is required for any event still quarantined.

Pure signing/verification; no I/O and no Telegram calls.
"""

from __future__ import annotations

import math
import time
from typing import Any, Dict, Iterable, Optional, Tuple

from swarmly.crypto import HAS_ED25519, CryptoAuth, KeyPair

KIND = "quarantine-release"
SCHEMA = 1


def generate_keypair() -> Tuple[str, str]:
    """A fresh Ed25519 pair for the admin: ``(private_b64, public_b64)``."""
    if not HAS_ED25519:
        raise RuntimeError("Ed25519 release keys need the 'cryptography' package")
    pair = KeyPair.generate_ed25519("admin")
    return pair.private_key, pair.public_key


def _record_payload(record: Dict[str, Any]) -> Dict[str, Any]:
    return {"kind": KIND, "schema": SCHEMA, "event": record["event"],
            "aliases": record["aliases"], "at": record["at"]}


def sign_release(event: str, aliases: Iterable[str], private_key: str, *,
                 at: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Mint a signed release record for *event* and its *aliases*, or None."""
    event = str(event or "").strip()
    names = sorted({str(alias).strip().lower() for alias in aliases or ()
                    if str(alias).strip()})
    if not event or not names or not private_key or not HAS_ED25519:
        return None
    moment = time.time() if at is None else float(at)
    if not math.isfinite(moment):
        return None
    record: Dict[str, Any] = {"kind": KIND, "schema": SCHEMA, "event": event,
                              "aliases": names, "at": moment}
    try:
        record["signature"] = CryptoAuth.sign_payload(
            _record_payload(record), str(private_key), "ed25519")
    except Exception:                                  # noqa: BLE001 - no record, no release
        return None
    return record


def verify_release(record: Any, event: str, public_key: Optional[str], *,
                   alias: Optional[str] = None) -> bool:
    """Whether *record* is the admin's signature for exactly *event* (and *alias*, if given)."""
    if not isinstance(record, dict) or not public_key or not HAS_ED25519:
        return False
    try:
        if record.get("kind") != KIND or record.get("schema") != SCHEMA:
            return False
        wanted_event = str(event or "").strip()
        if not wanted_event or str(record.get("event") or "") != wanted_event:
            return False
        aliases = record.get("aliases")
        if not isinstance(aliases, list) or not aliases:
            return False
        if not all(isinstance(item, str) and item == item.strip().lower() and item
                   for item in aliases):
            return False
        if aliases != sorted(set(aliases)):
            return False
        at = record.get("at")
        if isinstance(at, bool) or not isinstance(at, (int, float)) \
                or not math.isfinite(float(at)):
            return False
        if alias is not None and str(alias).strip().lower() not in aliases:
            return False
        signature = str(record.get("signature") or "")
        return bool(CryptoAuth.verify_payload(
            _record_payload(record), signature, str(public_key), "ed25519"))
    except Exception:                                  # noqa: BLE001 - fail closed
        return False
