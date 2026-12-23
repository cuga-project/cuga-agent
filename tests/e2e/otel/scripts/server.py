"""Run the whole startup and shutdown of the CUGA server, and send the probe in between."""

from fastapi.testclient import TestClient
from probe import emit_probe

from cuga.backend.server.main import app

with TestClient(app):
    emit_probe()
    print("SERVER READY")
