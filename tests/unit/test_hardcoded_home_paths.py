"""Unit tests ensuring hard-coded home folder paths are not reintroduced (#1223)."""

import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.unit
def test_desktop_main_uses_os_homedir():
    src = (
        REPO_ROOT / "src" / "frontend_workspaces" / "frontend" / "electron_loader" / "desktop_main.cjs"
    ).read_text(encoding="utf-8")
    assert "os.homedir()" in src
    assert "/Users/" not in src


@pytest.mark.unit
def test_no_hardcoded_home_paths_in_registry_docs_and_fixture():
    fixture_path = REPO_ROOT / "src" / "cuga" / "sdk_core" / "tests" / "conversation_messages.json"
    fixture_text = fixture_path.read_text(encoding="utf-8")
    # Ensure fixture remains valid JSON after path sanitization.
    json.loads(fixture_text)
    assert "/Users/" not in fixture_text

    for rel in (
        "src/cuga/backend/tools_env/registry/README.md",
        "src/cuga/backend/tools_env/registry/QUICKSTART.md",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "/Users/" not in text, f"Found hard-coded /Users/ path in {rel}"
