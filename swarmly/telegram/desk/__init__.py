"""The standalone desk (dashboard v2 §3.3): a Telegram bot with no agent and no model.

The desk owns the Mini App's bot token, reads the group and the state store, and (from Phase 2)
serves the page. This package is the process, its ``desk.yaml`` and, later, the store reader and
the web app.

Entry points: ``swarmly-telegram desk run`` and ``swarmly-telegram desk check``.
"""

from __future__ import annotations

from swarmly.telegram.desk.app import DeskApp, DeskError
from swarmly.telegram.desk.config import DeskConfig

__all__ = ["DeskApp", "DeskConfig", "DeskError"]
