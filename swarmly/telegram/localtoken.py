"""The desk's loopback token (dashboard v2 §9, slice 2.5, #580).

The page is the admin's, but the desktop has no Telegram login: the desk writes a 32-byte
secret to ``<state_dir>/dashboard.token`` (mode 0600 on POSIX, an owner-only ACL on Windows:
``state_dir`` may be shared, and a file's POSIX mode means nothing to NTFS — #589), ``desk
url`` prints ``http://127.0.0.1:8787/#t=<token>``, and the page sends it back as
``Authorization: Bearer <token>``.

One function decides every local request, :func:`authorize`:

* the **peer** must be loopback (``client_address``, never the ``Host`` header);
* the **Host** must be a loopback name, so a name that resolves to ``127.0.0.1`` cannot be
  made same-origin with the page (the DNS-rebinding rule of #256);
* the **Bearer token** must match, compared with :func:`hmac.compare_digest`;
* a **write** needs a loopback or absent ``Origin`` (CSRF: no cookies, and a cross-origin
  page cannot set ``Authorization`` without a preflight).

A pass returns a :class:`~swarmly.telegram.authority.Principal` of kind ``DESK``: the table in
:mod:`swarmly.telegram.authority` gives it tiers 0 to 2 and never tier 3, as §9 says.
"""

from __future__ import annotations

import contextlib
import hmac
import ipaddress
import os
import secrets
import subprocess
import tempfile
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import urlsplit

from swarmly.telegram.authority import Principal, PrincipalKind

#: The token's file name inside the desk's ``state_dir`` (``~/.swarmly`` by default).
TOKEN_FILE = "dashboard.token"
#: 32 random bytes, URL-safe: 43 characters of ``[A-Za-z0-9_-]``.
TOKEN_BYTES = 32
#: Where the desk serves the page on the loopback (§9), until 2.4 makes it configurable.
DEFAULT_PORT = 8787

#: Names a ``Host`` header may carry. A name that merely resolves to 127.0.0.1 is not one:
#: it would be same-origin with the page and could read its responses.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class TokenError(RuntimeError):
    """The token file could not be created, read or replaced."""


def token_path(state_dir: str | Path) -> Path:
    """``<state_dir>/dashboard.token``."""
    return Path(state_dir).expanduser() / TOKEN_FILE


def read_token(path: str | Path) -> Optional[str]:
    """The token in *path*, or None when the file is absent or empty."""
    try:
        text = Path(path).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise TokenError(f"cannot read {path}: {exc}") from exc
    return text or None


def ensure_token(path: str | Path) -> str:
    """Read the token, creating it owner-only when it does not exist yet."""
    path = Path(path)
    existing = read_token(path)
    if existing:
        _private(path)
        return existing
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        token = secrets.token_urlsafe(TOKEN_BYTES)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        # Another process won the race: its token is the one in force.
        raced = read_token(path)
        if raced:
            _private(path)
            return raced
        raise TokenError(f"{path} exists but holds no token; rotate it") from None
    except OSError as exc:
        raise TokenError(f"cannot create {path}: {exc}") from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(token + "\n")
        _private(path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            path.unlink()
        raise TokenError(f"cannot write {path}: {exc}") from exc
    except TokenError:
        with contextlib.suppress(OSError):
            path.unlink()
        raise
    return token


def _private(path: Path, *, windows: Optional[bool] = None) -> None:
    """A token file readable by others is tightened to its owner, or refused.

    POSIX: a file the group or the world may read is chmodded to 0600. Windows: ``0600``
    means nothing to NTFS (every file reports synthetic 0666 bits), so the ACL is the control
    — the file gets an owner-only ACL, and a shared ``state_dir`` no longer leaves the token
    readable by its other users (#589).
    """
    on_windows = (os.name == "nt") if windows is None else bool(windows)
    if on_windows:
        _private_windows(path)
        return
    try:
        mode = path.stat().st_mode
    except OSError as exc:
        raise TokenError(f"cannot read {path}: {exc}") from exc
    if mode & 0o077:
        try:
            os.chmod(path, 0o600)
        except OSError as exc:
            raise TokenError(f"{path} is readable by others and cannot be restricted "
                             f"to 0600: {exc}") from exc


def _private_windows(path: Path) -> None:
    """Give *path* an owner-only ACL with ``icacls``, or refuse it (#589).

    ``icacls`` ships with Windows, so this needs no extra dependency. Two steps, because
    each clears a different leak:

    1. ``/reset`` discards every **explicit** ACE already on the file — an earlier build, a
       copy, or an admin may have granted another account; ``/inheritance:r`` alone keeps
       those, which is the review finding on #612.
    2. ``/inheritance:r /grant:r <user>:(F)`` then drops what the folder grants (the leak
       when ``state_dir`` is shared) and leaves exactly one ACE: this user's.

    A refusal is an error, never a token others may read; the desk then says why instead of
    serving it.
    """
    user = str(os.environ.get("USERNAME") or "").strip()
    if not user:
        raise TokenError(f"{path} cannot be restricted to its owner: USERNAME is not set")
    _icacls(path, "/reset")
    _icacls(path, "/inheritance:r", "/grant:r", f"{user}:(F)")


def _icacls(path: Path, *args: str) -> None:
    """Run one ``icacls`` change on *path*, or refuse the token with the tool's own words."""
    try:
        done = subprocess.run(
            ["icacls", str(path), *args],
            capture_output=True, text=True, errors="replace")
    except OSError as exc:
        raise TokenError(f"{path} cannot be restricted to its owner: {exc}") from exc
    if done.returncode != 0:
        lines = (done.stderr or done.stdout or "").strip().splitlines()
        reason = lines[-1].strip() if lines else f"icacls exited {done.returncode}"
        raise TokenError(f"{path} is readable by others and its ACL could not be made "
                         f"owner-only: {reason}")


def rotate_token(path: str | Path) -> str:
    """Replace the token atomically, owner-only. A running desk reads the new one next call."""
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor, temporary = tempfile.mkstemp(prefix=".dashboard.token-",
                                                 dir=str(path.parent))
    except OSError as exc:
        raise TokenError(f"cannot rotate {path}: {exc}") from exc
    token = secrets.token_urlsafe(TOKEN_BYTES)
    try:
        os.chmod(temporary, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(token + "\n")
        # The replacement is private before it lands, so the live path never inherits the
        # folder's ACL and there is no window where the new token is readable by others.
        _private(Path(temporary))
        os.replace(temporary, path)
    except TokenError:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise TokenError(f"cannot rotate {path}: {exc}") from exc
    return token


def _bearer(header: str) -> Optional[str]:
    """The token in ``Authorization: Bearer <token>``, or None for any other shape."""
    parts = str(header or "").strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
        return None
    return parts[1]


def _has_port(text: str) -> bool:
    """Whether a Host value carries a port, bracket-aware for IPv6 literals."""
    if text.startswith("["):
        end = text.find("]")
        return end != -1 and text[end + 1:].startswith(":")
    return ":" in text


def _loopback_host(host: str) -> bool:
    """Whether a ``Host`` header names the loopback, with a well-formed port if one is given.

    ``urlsplit(...).hostname`` alone accepts ``localhost:garbage``: the name parses and only
    ``.port`` raises, so the port has to be parsed too (#586 review).
    """
    text = str(host or "").strip().lower()
    if not text or any(mark in text for mark in "@/\\"):
        return False
    if text in ("::1", "[::1]"):
        return True
    try:
        parsed = urlsplit("//" + text)
        name = parsed.hostname
        port = parsed.port                # raises ValueError on "garbage" or out of range
    except ValueError:                    # an unbracketed IPv6 literal, junk, or a bad port
        return False
    if _has_port(text) and port is None:
        return False                      # "localhost:" is malformed, not a portless Host
    return bool(name) and name.lower() in LOOPBACK_HOSTS


def _loopback_origin(origin: str) -> bool:
    """Whether an ``Origin`` is absent or a loopback page (a write's CSRF check)."""
    text = str(origin or "").strip()
    if not text:
        return True
    try:
        parsed = urlsplit(text)
    except ValueError:
        return False
    return (parsed.scheme in ("http", "https")
            and bool(parsed.hostname)
            and parsed.hostname.lower() in LOOPBACK_HOSTS)


def _loopback_peer(peer: str) -> bool:
    try:
        return ipaddress.ip_address(str(peer or "").strip().strip("[]")).is_loopback
    except ValueError:
        return False


def authorize(*, token: Optional[str], peer: str, host: str, origin: str = "",
              authorization: str = "", write: bool = False
              ) -> Tuple[Optional[Principal], str]:
    """``(principal, why not)`` for one local request: DESK authority, or None and a reason."""
    if not token:
        return None, "no local token has been created yet (run: swarmly-telegram desk url)"
    if not _loopback_peer(peer):
        return None, "the local token is accepted only from the loopback"
    if not _loopback_host(host):
        return None, f"Host {str(host or '')!r} is not a loopback name"
    presented = _bearer(authorization)
    if presented is None:
        return None, "the request carries no Bearer token"
    # Bytes, not str: a non-ASCII header must be refused, not raise in compare_digest.
    if not hmac.compare_digest(presented.encode("utf-8", "surrogateescape"),
                               str(token).encode("utf-8", "surrogateescape")):
        return None, "the Bearer token is not this desk's"
    if write and not _loopback_origin(origin):
        return None, f"a write needs a loopback or absent Origin, not {str(origin)!r}"
    return Principal(kind=PrincipalKind.DESK, alias="desk", carrier="loopback"), ""
