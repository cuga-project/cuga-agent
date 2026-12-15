"""Behavior switches are settings; the demo docs tool has its own command-line configuration.

Covers ``advanced_features.use_legacy_execution``, ``evolve.inherit_llm`` and
``events.enabled`` (config-simplification, "Behavior switches move to settings"): each reader
reads its setting, the deprecated env names (USE_LEGACY_EXECUTION, CUGA_EVOLVE_INHERIT_LLM,
CUGA_EVENTS_ENABLED) still work through the aliases at load, and the defaults are unchanged.
Also covers the docs MCP server's ``--large-page-chars`` / ``--timeout`` arguments and the
deprecated ``DOCSEARCH_*`` env fallback.

Reloading the real settings is slow, so only the alias tests reload.
"""

from __future__ import annotations

import os
import subprocess
import sys
from contextlib import contextmanager
from unittest.mock import AsyncMock, Mock

import pytest
from loguru import logger

import cuga.config as config
from cuga import config_aliases, config_classes, config_refs
from cuga.backend.server import events_bridge
from cuga.config_layers import LOCAL_SETTINGS_ENV
from cuga.demo_tools.docs_mcp import docs_mcp_server

_SWITCHES = {
    "advanced_features.use_legacy_execution": ("USE_LEGACY_EXECUTION", False),
    "evolve.inherit_llm": ("CUGA_EVOLVE_INHERIT_LLM", True),
    "events.enabled": ("CUGA_EVENTS_ENABLED", False),
}


def _managed_env_names() -> set[str]:
    names = set(config_aliases.SETTING_ALIASES) | set(config_aliases.ENV_NAME_ALIASES)
    names |= set(config_aliases.ENV_NAME_ALIASES.values())
    for _kind, ref in config_classes.SETTING_CLASSES.values():
        names.add(ref.split("://", 1)[1])
    return names | {LOCAL_SETTINGS_ENV}


@pytest.fixture
def reloaded(tmp_path):
    """Clean cwd and env (DYNACONF_*, aliased names); hand back a setter + reload; restore after."""
    mp = pytest.MonkeyPatch()
    work = tmp_path / "work"
    work.mkdir()
    managed = _managed_env_names()
    for name in list(os.environ):
        if name.startswith("DYNACONF_") or name in managed:
            mp.delenv(name)
    mp.chdir(work)
    mp.setattr(config_refs, "_logged", set())

    def load(**env: str) -> None:
        for name, value in env.items():
            mp.setenv(name, value)
        config.reload_settings()

    try:
        yield load
    finally:
        mp.undo()
        config.reload_settings()


@contextmanager
def _warnings():
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        yield messages
    finally:
        logger.remove(sink)


# --- settings load: defaults, new name, deprecated name ---------------------------------------


@pytest.mark.unit
def test_defaults_are_unchanged(reloaded):
    reloaded()
    for key, (_old, default) in _SWITCHES.items():
        assert config.settings.get(key) is default, key
    assert events_bridge.events_enabled() is False


@pytest.mark.unit
@pytest.mark.parametrize("key", sorted(_SWITCHES))
def test_deprecated_env_name_still_sets_the_switch(reloaded, key):
    old, default = _SWITCHES[key]
    flipped = not default
    with _warnings() as messages:
        reloaded(**{old: str(flipped).lower()})
    assert config.settings.get(key) is flipped
    assert any(old in m and "deprecated" in m for m in messages)


@pytest.mark.unit
@pytest.mark.parametrize("key", sorted(_SWITCHES))
def test_dynaconf_name_sets_the_switch(reloaded, key):
    _old, default = _SWITCHES[key]
    flipped = not default
    reloaded(**{config_refs.dynaconf_env_name(key): str(flipped).lower()})
    assert config.settings.get(key) is flipped


def _read_switch(key: str) -> bool:
    """The switch as its reader sees it."""
    from cuga.backend.utils.settings_flags import setting_flag

    if key == "events.enabled":
        return events_bridge.events_enabled()
    return setting_flag(key, _SWITCHES[key][1])


@pytest.mark.unit
@pytest.mark.parametrize("key", sorted(_SWITCHES))
@pytest.mark.parametrize(
    ("raw", "expected"), [("1", True), ("0", False), ("TRUE", True), ("off", False), (" Yes ", True)]
)
def test_dynaconf_common_bool_forms_reach_the_reader(reloaded, key, raw, expected):
    """Dynaconf turns `1`/`0` into ints and leaves `TRUE`/`off` as strings; readers accept all."""
    reloaded(**{config_refs.dynaconf_env_name(key): raw})
    assert _read_switch(key) is expected


@pytest.mark.unit
@pytest.mark.parametrize("key", sorted(_SWITCHES))
def test_unrecognised_dynaconf_value_falls_back_to_default(reloaded, key):
    reloaded(**{config_refs.dynaconf_env_name(key): "maybe"})
    assert _read_switch(key) is _SWITCHES[key][1]


@pytest.mark.unit
def test_events_switch_reads_settings_after_deprecated_name_loads(reloaded):
    reloaded(CUGA_EVENTS_ENABLED="true")
    assert events_bridge.events_enabled() is True


# --- readers: each switch is read from settings at use time ------------------------------------


class _Branch(BaseException):
    """Stops ChatAgent.setup at the branch it took (BaseException so setup cannot swallow it)."""


@pytest.fixture
def chat_agent_branches(monkeypatch):
    from cuga.backend.cuga_graph.nodes.chat.chat_agent import chat_agent as module

    def legacy(*_args, **_kwargs):
        raise _Branch("legacy")

    def mcp(*_args, **_kwargs):
        raise _Branch("mcp")

    monkeypatch.setattr(module, "check_sse_availability", AsyncMock(return_value=True))
    # Replace the module's LLMManager instance rather than patching the shared singleton.
    monkeypatch.setattr(module, "llm_manager", Mock(get_model=legacy))
    monkeypatch.setattr(module, "MCPAdapter", mcp)
    return module.ChatAgent


async def _branch(agent_class) -> str:
    with pytest.raises(_Branch) as taken:
        await agent_class().setup()
    return str(taken.value)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "branch"),
    [(True, "legacy"), (1, "legacy"), ("TRUE", "legacy"), (False, "mcp"), (0, "mcp"), ("maybe", "mcp")],
)
async def test_chat_agent_reads_legacy_execution_from_settings(
    monkeypatch, chat_agent_branches, value, branch
):
    """A recognised true value picks the legacy path; anything else keeps the default (off)."""
    monkeypatch.setitem(config.settings.advanced_features, "use_legacy_execution", value)
    assert await _branch(chat_agent_branches) == branch


@pytest.mark.unit
@pytest.mark.asyncio
async def test_chat_agent_ignores_old_env_name_at_runtime(monkeypatch, chat_agent_branches):
    """The env var is mapped at load only; setting it later does not flip the switch."""
    monkeypatch.setitem(config.settings.advanced_features, "use_legacy_execution", False)
    monkeypatch.setenv("USE_LEGACY_EXECUTION", "true")
    assert await _branch(chat_agent_branches) == "mcp"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "inherits"),
    [(True, True), (False, False), (0, False), ("FALSE", False), ("no", False), ("maybe", True)],
)
async def test_evolve_reads_inherit_llm_from_settings(monkeypatch, value, inherits):
    """A recognised false value stops inheritance; anything else keeps the default (on)."""
    from cuga.backend.evolve import llm_config
    from cuga.backend.server import config_store

    for name in llm_config._MODEL_OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CUGA_EVOLVE_INHERIT_LLM", "false")  # ignored at runtime
    load = AsyncMock(side_effect=_Branch("inherit"))
    monkeypatch.setattr(config_store, "load_config", load)
    monkeypatch.setitem(config.settings.evolve, "inherit_llm", value)
    if inherits:
        with pytest.raises(_Branch):
            await llm_config.configure_bundled_llm()
    else:
        await llm_config.configure_bundled_llm()
    assert load.called is inherits


@pytest.mark.unit
def test_events_switch_reads_settings_at_each_call(monkeypatch):
    monkeypatch.setitem(config.settings.events, "enabled", True)
    assert events_bridge.events_enabled() is True
    monkeypatch.setitem(config.settings.events, "enabled", False)
    assert events_bridge.events_enabled() is False


# --- docs MCP server: own configuration ---------------------------------------------------------


@pytest.fixture
def docs_config(monkeypatch):
    """Clear the deprecated env vars; restore the module's values after the test."""
    for name in ("DOCSEARCH_LARGE_PAGE_CHARS", "DOCSEARCH_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(docs_mcp_server, "LARGE_PAGE_CHARS", docs_mcp_server.DEFAULT_LARGE_PAGE_CHARS)
    monkeypatch.setattr(docs_mcp_server, "TIMEOUT_S", docs_mcp_server.DEFAULT_TIMEOUT_S)
    return monkeypatch


@pytest.mark.unit
def test_docs_defaults_are_unchanged(docs_config):
    assert docs_mcp_server.DEFAULT_LARGE_PAGE_CHARS == 100_000
    assert docs_mcp_server.DEFAULT_TIMEOUT_S == 15
    assert docs_mcp_server._large_page_chars_from_env() == 100_000
    assert docs_mcp_server._timeout_from_env() == 15


@pytest.mark.unit
def test_docs_arguments_set_the_values(docs_config):
    args = docs_mcp_server.parse_args(["--large-page-chars", "5000", "--timeout", "30"])
    docs_mcp_server.configure(large_page_chars=args.large_page_chars, timeout=args.timeout)
    assert docs_mcp_server.LARGE_PAGE_CHARS == 5000
    assert docs_mcp_server.TIMEOUT_S == 30


@pytest.mark.unit
def test_docs_omitted_arguments_keep_current_values(docs_config):
    docs_config.setattr(docs_mcp_server, "TIMEOUT_S", 42)
    args = docs_mcp_server.parse_args([])
    assert args.large_page_chars is None and args.timeout is None
    docs_mcp_server.configure(large_page_chars=args.large_page_chars, timeout=args.timeout)
    assert docs_mcp_server.LARGE_PAGE_CHARS == 100_000
    assert docs_mcp_server.TIMEOUT_S == 42


@pytest.mark.unit
@pytest.mark.parametrize("bad", ["0", "-3", "abc"])
def test_docs_arguments_reject_non_positive(docs_config, bad):
    with pytest.raises(SystemExit):
        docs_mcp_server.parse_args(["--timeout", bad])


@pytest.mark.unit
def test_docs_deprecated_env_names_still_work_with_a_warning(docs_config):
    docs_config.setenv("DOCSEARCH_LARGE_PAGE_CHARS", "2000")
    docs_config.setenv("DOCSEARCH_TIMEOUT", "7")
    with _warnings() as messages:
        assert docs_mcp_server._large_page_chars_from_env() == 2000
        assert docs_mcp_server._timeout_from_env() == 7
    assert any("DOCSEARCH_LARGE_PAGE_CHARS" in m and "--large-page-chars" in m for m in messages)
    assert any("DOCSEARCH_TIMEOUT" in m and "--timeout" in m for m in messages)


@pytest.mark.unit
def test_docs_invalid_deprecated_env_value_falls_back_to_default(docs_config):
    docs_config.setenv("DOCSEARCH_TIMEOUT", "soon")
    with _warnings() as messages:
        assert docs_mcp_server._timeout_from_env() == 15
    assert any("DOCSEARCH_TIMEOUT" in m and "Ignoring" in m for m in messages)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_docs_timeout_reaches_the_page_load(docs_config, monkeypatch):
    """The configured timeout (seconds) is what Playwright gets (milliseconds)."""
    docs_config.setattr(docs_mcp_server, "TIMEOUT_S", 9)
    page = Mock()
    page.goto = AsyncMock()
    page.content = AsyncMock(return_value="<html><body><p>hi</p></body></html>")
    context = Mock(new_page=AsyncMock(return_value=page))
    browser = Mock(new_context=AsyncMock(return_value=context), close=AsyncMock())
    chromium = Mock(launch=AsyncMock(return_value=browser))

    class _Playwright:
        async def __aenter__(self):
            return Mock(chromium=chromium)

        async def __aexit__(self, *_exc):
            return False

    import playwright.async_api

    monkeypatch.setattr(playwright.async_api, "async_playwright", lambda: _Playwright())
    assert await docs_mcp_server._fetch_single_page("https://example.test/x") == "hi"
    assert page.goto.await_args.kwargs["timeout"] == 9000


@pytest.mark.unit
def test_docs_server_runs_standalone_with_help():
    """The script starts on its own (as `cuga start` launches it) and lists its arguments."""
    result = subprocess.run(
        [sys.executable, docs_mcp_server.__file__, "--help"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "--large-page-chars" in result.stdout and "--timeout" in result.stdout
