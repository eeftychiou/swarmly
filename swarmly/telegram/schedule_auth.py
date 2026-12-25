"""Admin-signed schedule authorizations (#990 security fix).

A ``schedule/<id>`` record is written by the lease holder, so its ``created_by`` field and
its claims (``last_run``/``last_status``/``runs``) prove nothing by themselves. Only the
admin's Ed25519 signature over the immutable schedule fields authorizes a schedule: the
admin's private key (``security.admin_signing_key_env``) mints the authorization record,
and every bot verifies it against ``security.admin_public_key`` before firing or accepting
a scheduled ``CONTROL`` note -- the same trust model as admin-signed quarantine releases
(#676). Claims written later by the lease holder stay outside the signed payload.

Pure signing/verification; no I/O and no Telegram calls.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional

from swarmly.crypto import HAS_ED25519, CryptoAuth, KeyPair

KIND = "admin-schedule"
SCHEMA = 1
#: The immutable schedule fields bound by the admin's signature (claims excluded).
FIELDS = ("id", "action", "target", "fire_at", "at", "until", "max_runs", "on_miss",
          "created_by")


def generate_keypair() -> tuple[str, str]:
    """A fresh Ed25519 pair for the admin: ``(private_b64, public_b64)``."""
    if not HAS_ED25519:
        raise RuntimeError("Ed25519 schedule keys need the 'cryptography' package")
    pair = KeyPair.generate_ed25519("admin")
    return pair.private_key, pair.public_key


def public_key_for(config: Any) -> str:
    """The pinned admin public key from ``security.admin_public_key``, or ``""``."""
    security = getattr(config, "security", None)
    return str(getattr(security, "admin_public_key", "") or "").strip()


def signing_key_for(config: Any) -> str:
    """The admin private key from the configured env var (never config), or ``""``."""
    security = getattr(config, "security", None)
    env_name = str(getattr(security, "admin_signing_key_env", "") or "").strip()
    return os.environ.get(env_name, "").strip() if env_name else ""


def _field_map(spec_or_mapping: Any) -> Dict[str, Any]:
    if isinstance(spec_or_mapping, Mapping):
        data = spec_or_mapping
        return {name: data.get(name) for name in FIELDS}
    return {name: getattr(spec_or_mapping, name, None) for name in FIELDS}


def _parse_utc(value: Any) -> Optional[float]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _valid_from_text(value: Any) -> Optional[str]:
    """Canonical UTC timestamp for signed *valid_from*, or None when unreadable."""
    if value is None:
        # A caller that omits valid_from (tests, legacy callers) gets the UTC day of
        # signing; the admin's /schedule command passes the real creation time.
        return time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime())
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(value)))
    if not isinstance(value, str):
        return None
    stamp = _parse_utc(value)
    if stamp is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp))


def valid_from_for(spec_or_mapping: Any) -> Optional[float]:
    """The signed start of the max_runs window, or None when absent/unreadable."""
    if isinstance(spec_or_mapping, Mapping):
        authorization = spec_or_mapping.get("authorization")
    else:
        authorization = getattr(spec_or_mapping, "authorization", None)
    if not isinstance(authorization, dict):
        return None
    return _parse_utc(authorization.get("valid_from"))


def _payload(fields: Mapping[str, Any], valid_from: str) -> Dict[str, Any]:
    return {"kind": KIND, "schema": SCHEMA, "valid_from": valid_from,
            **{name: fields.get(name) for name in FIELDS}}


def _same_value(left: Any, right: Any) -> bool:
    try:
        return (json.dumps(left, sort_keys=True, separators=(",", ":"))
                == json.dumps(right, sort_keys=True, separators=(",", ":")))
    except (TypeError, ValueError):
        return False


def sign_schedule(spec_or_mapping: Any, private_key: str, *,
                  valid_from: Any = None) -> Optional[Dict[str, Any]]:
    """Mint the admin-signed authorization for a schedule's immutable fields, or None.

    *valid_from* is the signed UTC start of the ``max_runs`` window (the UTC day of
    signing when omitted); the admin's ``/schedule`` command passes the real creation time.
    """
    fields = _field_map(spec_or_mapping)
    if not private_key or not HAS_ED25519:
        return None
    if not all(isinstance(fields.get(name), str) and fields.get(name)
               for name in ("id", "action", "target", "created_by")):
        return None
    start = _valid_from_text(valid_from)
    if start is None:
        return None
    payload = _payload(fields, start)
    record = dict(payload)
    try:
        record["signature"] = CryptoAuth.sign_payload(payload, str(private_key), "ed25519")
    except Exception:                                  # noqa: BLE001 - no signature, no schedule
        return None
    return record


def verify_schedule(spec_or_mapping: Any, public_key: Optional[str]) -> bool:
    """Whether the schedule carries a valid admin signature over its immutable fields."""
    if not public_key or not HAS_ED25519:
        return False
    if isinstance(spec_or_mapping, Mapping):
        authorization = spec_or_mapping.get("authorization")
    else:
        authorization = getattr(spec_or_mapping, "authorization", None)
    if not isinstance(authorization, dict):
        return False
    if authorization.get("kind") != KIND:
        return False
    schema = authorization.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, int) or schema != SCHEMA:
        return False
    fields = _field_map(spec_or_mapping)
    for name in FIELDS:
        if name not in authorization or not _same_value(authorization.get(name),
                                                         fields.get(name)):
            return False
    valid_from = _valid_from_text(authorization.get("valid_from"))
    if valid_from is None or authorization.get("valid_from") != valid_from:
        return False
    signature = str(authorization.get("signature") or "")
    if not signature:
        return False
    try:
        return bool(CryptoAuth.verify_payload(_payload(fields, valid_from), signature,
                                              str(public_key), "ed25519"))
    except Exception:                                  # noqa: BLE001 - fail closed
        return False
