"""What the browser gets from the dashboard server, as one string, for the page's tests (#576).

2.1 split the page into ``web/index.html``, ``web/app.js`` and ``web/style.css``. Tests that
check markup, style and script together used to read them from ``page_html()`` alone; this
joins the three back together for those checks. It is a test helper, not a serving path: the
server sends the three files separately.
"""

from __future__ import annotations

from swarmly.telegram import webui


def page_source(*, title: str = "Swarm", every: float = 3.0) -> str:
    return "\n".join((webui.page_html(title=title, every=every),
                      webui.STYLE_CSS, webui.APP_JS))
