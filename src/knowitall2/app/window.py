"""Open the app in a tab of the user's own browser, where it can be bookmarked.

Windows opens the default browser; Linux opens it only when there is a
display. Nothing is installed.
"""

from __future__ import annotations

import os
import sys
import webbrowser


def open_window(url: str) -> bool:
    """Open ``url`` in a new tab of the default browser; False if that did not work."""

    if not _has_display():
        return False
    try:
        return webbrowser.open(url, new=2)
    except webbrowser.Error:
        return False


def _has_display() -> bool:
    if sys.platform == "win32":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
