"""Find the running server's FastAPI app without importing the server.

SDK runs do not start the HTTP server. Importing ``cuga.backend.server.main`` from
agent code would load the whole server (routes, storage, observability) on every
call, and the app it creates has no ``app_state`` anyway. These helpers return the
app only when the server module is already loaded in this process.
"""

from __future__ import annotations

import sys
from typing import Any

SERVER_MODULE = "cuga.backend.server.main"


def loaded_server_app() -> Any | None:
    """The FastAPI ``app`` if the server module is already imported, else None."""
    server_mod = sys.modules.get(SERVER_MODULE)
    if server_mod is None:
        return None
    return getattr(server_mod, "app", None)


def loaded_server_app_state() -> Any | None:
    """``app.state.app_state`` of the loaded server, or None."""
    app = loaded_server_app()
    if app is None:
        return None
    return getattr(getattr(app, "state", None), "app_state", None)
