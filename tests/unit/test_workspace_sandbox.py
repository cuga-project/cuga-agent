import pytest

from cuga.backend.server.workspace_sandbox import (
    NATIVE_DISPLAY_ROOT,
    NATIVE_WORKSPACE_ROOT,
    SANDBOX_WORKSPACE_ROOT,
    fetch_native_workspace_tree,
    native_workspace_text_preview,
    public_path_to_sandbox_abs,
    read_native_workspace_bytes,
    sandbox_paths_to_tree,
)


def _settings(
    *,
    sandbox: str,
    enable_shell_tool: bool = False,
    enable_filesystem_tools: bool = False,
):
    class Adv:
        pass

    adv = Adv()
    adv.enable_shell_tool = enable_shell_tool
    adv.enable_filesystem_tools = enable_filesystem_tools

    class Settings:
        advanced_features = adv
        execution = type(
            "Exec",
            (),
            {
                "sandbox": sandbox,
                "shell_backend": None,
                "filesystem_backend": "",
                "python_backend": "",
                "workspace_root": "",
            },
        )()

    return Settings()


@pytest.fixture(autouse=True)
def _factory_follows_patched_settings(monkeypatch):
    """workspace_is_sandbox_backed lives in the filesystem factory and reads its own ``settings``.

    The tests patch ``workspace_sandbox.settings``; point the factory at the same object.
    """
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.filesystem import factory
    from cuga.backend.server import workspace_sandbox as ws

    class _Follow:
        def __getattr__(self, name):
            return getattr(ws.settings, name)

    monkeypatch.setattr(factory, "settings", _Follow())


@pytest.mark.unit
def test_workspace_tree_is_native_backed_when_host_shell(monkeypatch) -> None:
    from cuga.backend.server import workspace_sandbox as ws

    monkeypatch.setattr(
        ws,
        "settings",
        _settings(
            enable_shell_tool=True,
            sandbox="native",
            enable_filesystem_tools=True,
        ),
    )
    assert ws.workspace_tree_is_native_backed() is True
    assert ws.workspace_tree_is_sandbox_backed() is False


@pytest.mark.unit
def test_workspace_tree_is_not_native_when_opensandbox_shell_only(monkeypatch) -> None:
    from cuga.backend.server import workspace_sandbox as ws

    monkeypatch.setattr(
        ws,
        "settings",
        _settings(
            enable_shell_tool=True,
            sandbox="opensandbox",
            enable_filesystem_tools=True,
        ),
    )
    assert ws.workspace_tree_is_native_backed() is False
    assert ws.workspace_tree_is_sandbox_backed() is True


@pytest.mark.unit
def test_workspace_tree_uses_native_when_sandbox_native_without_shell_tools(monkeypatch) -> None:
    """Default settings: execution.sandbox = native, shell tools off."""
    from cuga.backend.server import workspace_sandbox as ws

    monkeypatch.setattr(
        ws,
        "settings",
        _settings(sandbox="native"),
    )
    assert ws.workspace_tree_is_native_backed() is True
    assert ws.workspace_tree_is_sandbox_backed() is False


@pytest.mark.unit
def test_workspace_tree_uses_native_when_sandbox_local(monkeypatch) -> None:
    from cuga.backend.server import workspace_sandbox as ws

    monkeypatch.setattr(
        ws,
        "settings",
        _settings(sandbox="local"),
    )
    assert ws.workspace_tree_is_native_backed() is True
    assert ws.workspace_tree_is_sandbox_backed() is False


@pytest.mark.unit
@pytest.mark.parametrize("shell", [False, True])
def test_e2b_sandbox_keeps_the_workspace_off_opensandbox(monkeypatch, shell) -> None:
    """execution.sandbox = "e2b" used to give an OpenSandbox workspace (the OpenSandbox flag was on by default)."""
    from cuga.backend.server import workspace_sandbox as ws

    monkeypatch.setattr(
        ws, "settings", _settings(sandbox="e2b", enable_shell_tool=shell, enable_filesystem_tools=True)
    )
    assert ws.workspace_tree_is_sandbox_backed() is False
    assert ws.workspace_tree_is_native_backed() is True


def test_sandbox_workspace_root() -> None:
    assert SANDBOX_WORKSPACE_ROOT == "/workspace"


def test_native_workspace_root_is_virtual_workspace_for_native_mode() -> None:
    assert NATIVE_WORKSPACE_ROOT == "/workspace"
    assert NATIVE_DISPLAY_ROOT == "workspace"


@pytest.mark.parametrize(
    ("public_path", "expected"),
    [
        ("workspace/foo.txt", "/workspace/foo.txt"),
        ("/workspace/foo.txt", "/workspace/foo.txt"),
        ("cuga_workspace/foo.txt", "/workspace/foo.txt"),
        ("/tmp/cuga_workspace/foo.txt", "/workspace/foo.txt"),
        ("tmp/foo.txt", "/workspace/foo.txt"),
        ("tmp/nested/foo.txt", "/workspace/nested/foo.txt"),
        ("/workspace", "/workspace"),
        ("workspace", "/workspace"),
    ],
)
def test_public_path_to_sandbox_abs_accepts_workspace_and_legacy_paths(
    public_path: str, expected: str
) -> None:
    assert public_path_to_sandbox_abs(public_path) == expected


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "foo.txt",
        "tmp/../foo.txt",
        "tmp/.venv/bin/python",
        "/tmp/.venv/bin/python",
        "cuga_workspace/.secret",
        "/var/tmp/foo.txt",
    ],
)
def test_public_path_to_sandbox_abs_rejects_paths_outside_public_workspace(bad_path: str) -> None:
    with pytest.raises(ValueError):
        public_path_to_sandbox_abs(bad_path)


def test_sandbox_paths_to_tree_uses_workspace_public_paths_and_hides_dotfiles() -> None:
    tree = sandbox_paths_to_tree(
        [
            "/workspace",
            "/workspace/reports",
            "/workspace/.venv",
        ],
        [
            "/workspace/reports/deck.pptx",
            "/workspace/notes.txt",
            "/workspace/.venv/pyvenv.cfg",
        ],
    )

    assert tree == [
        {
            "name": "reports",
            "path": "workspace/reports",
            "type": "directory",
            "children": [{"name": "deck.pptx", "path": "workspace/reports/deck.pptx", "type": "file"}],
        },
        {"name": "notes.txt", "path": "workspace/notes.txt", "type": "file"},
    ]


def test_sandbox_paths_to_tree_can_render_native_workspace_public_paths() -> None:
    tree = sandbox_paths_to_tree(
        [
            "/workspace",
            "/workspace/reports",
            "/workspace/.cache",
        ],
        [
            "/workspace/reports/result.json",
            "/workspace/app.js",
            "/workspace/.cache/index",
        ],
        sandbox_root=NATIVE_WORKSPACE_ROOT,
        display_root=NATIVE_DISPLAY_ROOT,
    )

    assert tree == [
        {
            "name": "reports",
            "path": "workspace/reports",
            "type": "directory",
            "children": [{"name": "result.json", "path": "workspace/reports/result.json", "type": "file"}],
        },
        {"name": "app.js", "path": "workspace/app.js", "type": "file"},
    ]


def test_fetch_native_workspace_tree_is_per_thread_and_public_workspace(monkeypatch, tmp_path) -> None:
    from cuga.backend.server import workspace_sandbox as ws

    def fake_workspace_root(thread_id: str | None):
        return tmp_path / (thread_id or "_default") / "workspace"

    monkeypatch.setattr(ws, "_host_workspace_root", fake_workspace_root)

    thread_a_root = fake_workspace_root("thread-a")
    thread_b_root = fake_workspace_root("thread-b")
    (thread_a_root / "reports").mkdir(parents=True)
    (thread_b_root / "reports").mkdir(parents=True)
    (thread_a_root / "reports" / "a.txt").write_text("a", encoding="utf-8")
    (thread_b_root / "reports" / "b.txt").write_text("b", encoding="utf-8")
    (thread_a_root / ".uv-cache").mkdir()
    (thread_a_root / ".uv-cache" / "hidden").write_text("hidden", encoding="utf-8")

    assert fetch_native_workspace_tree("thread-a") == [
        {
            "name": "reports",
            "path": "workspace/reports",
            "type": "directory",
            "children": [{"name": "a.txt", "path": "workspace/reports/a.txt", "type": "file"}],
        }
    ]
    assert fetch_native_workspace_tree("thread-b") == [
        {
            "name": "reports",
            "path": "workspace/reports",
            "type": "directory",
            "children": [{"name": "b.txt", "path": "workspace/reports/b.txt", "type": "file"}],
        }
    ]


def test_native_workspace_file_access_maps_workspace_to_thread_root(monkeypatch, tmp_path) -> None:
    from cuga.backend.server import workspace_sandbox as ws

    def fake_workspace_root(thread_id: str | None):
        return tmp_path / (thread_id or "_default") / "workspace"

    monkeypatch.setattr(ws, "_host_workspace_root", fake_workspace_root)

    root = fake_workspace_root("thread-a")
    (root / "nested").mkdir(parents=True)
    (root / "nested" / "note.txt").write_text("hello", encoding="utf-8")

    assert native_workspace_text_preview("thread-a", "/workspace/nested/note.txt") == "hello"
    assert native_workspace_text_preview("thread-a", "workspace/nested/note.txt") == "hello"
    assert native_workspace_text_preview("thread-a", "/tmp/nested/note.txt") == "hello"
    assert read_native_workspace_bytes("thread-a", "workspace/nested/note.txt") == (b"hello", "note.txt")

    with pytest.raises(FileNotFoundError):
        native_workspace_text_preview("thread-b", "/workspace/nested/note.txt")


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "outside.txt",
        "/var/tmp/outside.txt",
        "workspace/../outside.txt",
        "workspace/.secret",
        "/workspace/.cache/file",
    ],
)
def test_native_workspace_file_access_rejects_paths_outside_public_workspace(
    monkeypatch, tmp_path, bad_path: str
) -> None:
    from cuga.backend.server import workspace_sandbox as ws

    def fake_workspace_root(thread_id: str | None):
        return tmp_path / (thread_id or "_default") / "workspace"

    monkeypatch.setattr(ws, "_host_workspace_root", fake_workspace_root)

    with pytest.raises(ValueError):
        native_workspace_text_preview("thread-a", bad_path)
