"""Shared set-up for the tests that need a real browser.

These tests live outside ``tests/unit`` because they need a Chromium that
Playwright can start, and CI runs them in a job of their own. The two fixtures
below do for them what ``tests/unit/conftest.py`` does for the unit tests.
"""

import os

import pytest


@pytest.fixture(autouse=True)
def _isolate_local_storage_db(tmp_path, monkeypatch):
    """Point the local SQLite storage at a database of this test, never at the real ``cuga.db``."""
    import cuga.backend.storage.facade as facade

    db_path = str(tmp_path / "cuga.db")
    monkeypatch.setattr(facade, "_local_db_path", lambda: db_path)
    monkeypatch.setattr(facade, "_storage_mode", lambda: "local")
    try:
        facade.get_storage().invalidate_relational_stores()
    except Exception:
        pass
    yield
    try:
        facade.get_storage().invalidate_relational_stores()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _dummy_openai_key(monkeypatch):
    """An agent builds a default model client that these tests never call. A real key is left as it is."""
    if not os.environ.get("OPENAI_API_KEY"):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
