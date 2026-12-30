"""Claude-review settings for a bot: ``/claude_reviews`` and its model/effort (#1083).

The switch that lets a Claude coordinator review a pull request through the
``pr-reviewer`` subagent (``--agents``) is off by default. ``config.yaml`` is the
default; a live admin change is kept in the bot's ``.agents/state/`` beside the other
runtime overrides, so it survives a restart and can be reset with ``default``.

The reviewer's model and effort can be set apart from the coordinator's own. Unset, they
follow the bot's turn model/effort (Claude Code's ``inherit`` and no ``effort`` field).
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger("swarmly.telegram.claude_reviews")

#: The adapter types that can run the reviewer subagent.
CLAUDE_ADAPTER_TYPES = ("claude", "claude_thread")

#: Values accepted by ``/claude_reviews on|off``.
SWITCH_VALUES = ("on", "off", "default")


@dataclass(frozen=True)
class ClaudeReviewSettings:
    """The review behaviour in force for one bot and where each value came from."""

    enabled: bool = False
    model: str = ""
    effort: str = ""
    timeout_seconds: float = 0.0
    enabled_source: str = "config.yaml"
    model_source: str = "config.yaml"
    effort_source: str = "config.yaml"
    timeout_source: str = "config.yaml"


def settings_path(config: Any) -> Optional[Path]:
    """Where this bot keeps its live review overrides, or ``None`` without a state home."""
    if getattr(config, "source_path", None) is None:
        return None
    try:
        from swarmly.telegram.poll import state_dir
        alias = re.sub(r"[^a-z0-9_.-]+", "_",
                       str(config.identity.alias or "").lower()).strip("._") or "agent"
        return state_dir(config) / f"claude-reviews-{alias}.json"
    except Exception:                               # noqa: BLE001 - kept in memory only
        logger.warning("claude-review settings will not be kept across restarts",
                       exc_info=True)
        return None


def load_overrides(config: Any) -> Dict[str, Any]:
    """The live overrides written by ``/claude_reviews`` (a bad file means no overrides)."""
    path = settings_path(config)
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: Dict[str, Any] = {}
    if isinstance(data.get("enabled"), bool):
        out["enabled"] = data["enabled"]
    for key in ("model", "effort"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()
    timeout = data.get("timeout_seconds")
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0:
        out["timeout_seconds"] = float(timeout)
    return out


def save_overrides(config: Any, overrides: Dict[str, Any]) -> None:
    """Persist the live overrides; an unwritable home is logged, never fatal."""
    path = settings_path(config)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".tmp-{os.getpid()}")
        tmp.write_text(json.dumps(overrides, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        logger.warning("could not save claude-review settings to %s", path, exc_info=True)


def config_defaults(config: Any) -> ClaudeReviewSettings:
    """The values from ``config.yaml`` (all off/unset when the fields are absent)."""
    adapter = getattr(config, "adapter", None)
    enabled = bool(getattr(adapter, "claude_reviews", False))
    model = str(getattr(adapter, "review_model", "") or "").strip()
    effort = str(getattr(adapter, "review_effort", "") or "").strip()
    timeout = float(getattr(adapter, "review_timeout_seconds", 0) or 0.0)
    return ClaudeReviewSettings(enabled=enabled, model=model, effort=effort,
                                timeout_seconds=timeout)


def effective(config: Any,
              overrides: Optional[Dict[str, Any]] = None) -> ClaudeReviewSettings:
    """The review settings in force: live overrides over the config defaults."""
    defaults = config_defaults(config)
    live = load_overrides(config) if overrides is None else dict(overrides)
    enabled = bool(live["enabled"]) if "enabled" in live else defaults.enabled
    model = str(live["model"]) if "model" in live else defaults.model
    effort = str(live["effort"]) if "effort" in live else defaults.effort
    timeout = (float(live["timeout_seconds"]) if "timeout_seconds" in live
               else defaults.timeout_seconds)
    return ClaudeReviewSettings(
        enabled=enabled, model=model, effort=effort, timeout_seconds=timeout,
        enabled_source="/claude_reviews" if "enabled" in live else "config.yaml",
        model_source="/claude_reviews" if "model" in live else "config.yaml",
        effort_source="/claude_reviews" if "effort" in live else "config.yaml",
        timeout_source="/claude_reviews" if "timeout_seconds" in live else "config.yaml")


def supported(config: Any) -> bool:
    """Whether this bot runs a Claude adapter, the only kind that can review through a
    subagent."""
    adapter = getattr(config, "adapter", None)
    return str(getattr(adapter, "type", "") or "").strip().lower() in CLAUDE_ADAPTER_TYPES
