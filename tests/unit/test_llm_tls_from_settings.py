"""LLM TLS options (disable SSL, CA bundle) come from model settings, then [connections].

``connections.disable_ssl`` and ``connections.ssl_ca_bundle`` are ``env://CUGA_DISABLE_SSL``
and ``env://CUGA_SSL_CA_BUNDLE`` references resolved when settings load. LLM client creation
(``LLMManager._get_ssl_verify``) and context-window discovery (``context_window._ssl_verify``)
read the settings, not the env vars.
"""

from __future__ import annotations

import textwrap
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import cuga.config as config
from cuga import config_refs
from cuga.backend.llm import context_window as cw
from cuga.backend.llm.models import LLMManager, set_current_llm_override

pytestmark = pytest.mark.unit

_TLS_ENV_NAMES = (
    "CUGA_DISABLE_SSL",
    "CUGA_SSL_CA_BUNDLE",
    "OPENAI_SSL_VERIFY",
    "DYNACONF_CONNECTIONS__DISABLE_SSL",
    "DYNACONF_CONNECTIONS__SSL_CA_BUNDLE",
)
_OPENAI_SETTINGS = {"platform": "openai", "model": "gpt-4o-mini", "max_tokens": 100, "temperature": 0.1}


@pytest.fixture
def reload_with(monkeypatch, tmp_path):
    """Reload settings from a clean cwd with the given env; reload again afterwards."""
    for name in _TLS_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_refs, "_logged", set())

    def _reload(local_toml: str | None = None, **env):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        if local_toml is not None:
            (tmp_path / "settings.local.toml").write_text(textwrap.dedent(local_toml))
        config.reload_settings()

    yield _reload
    monkeypatch.undo()
    config.reload_settings()


@pytest.fixture
def llm_state():
    mgr = LLMManager()
    mgr._models.clear()
    mgr._pre_instantiated_model = None
    set_current_llm_override(None)
    yield mgr
    mgr._models.clear()
    mgr._pre_instantiated_model = None
    set_current_llm_override(None)


def _both_verify(model_settings=None):
    """(LLM client verify, context-window discovery verify)."""
    return LLMManager()._get_ssl_verify(model_settings or {}), cw._ssl_verify()


# --- disable_ssl -------------------------------------------------------------


def test_defaults_verify(reload_with):
    reload_with()
    assert config.settings.connections.disable_ssl is None
    assert config.settings.connections.ssl_ca_bundle is None
    assert _both_verify() == (True, True)


@pytest.mark.parametrize("value", ["true", "TRUE", "1", "yes", " Yes "])
def test_env_disable_ssl_turns_verification_off(reload_with, value):
    reload_with(CUGA_DISABLE_SSL=value)
    assert _both_verify() == (False, False)


@pytest.mark.parametrize("value", ["false", "0", "no", "", "off"])
def test_env_disable_ssl_false_values_keep_verification(reload_with, value):
    reload_with(CUGA_DISABLE_SSL=value)
    assert _both_verify() == (True, True)


def test_disable_ssl_beats_ca_bundle(reload_with):
    reload_with(CUGA_DISABLE_SSL="true", CUGA_SSL_CA_BUNDLE="/certs/ca.pem")
    assert _both_verify({"ssl_ca_bundle": "/certs/model.pem"}) == (False, False)


def test_disable_ssl_from_local_settings_file(reload_with):
    reload_with(local_toml="[connections]\ndisable_ssl = true\n")
    assert _both_verify() == (False, False)


def test_raw_env_is_not_read_after_load(reload_with, monkeypatch):
    """The value is resolved at settings load; setting the env var later does nothing."""
    reload_with()
    monkeypatch.setenv("CUGA_DISABLE_SSL", "true")
    monkeypatch.setenv("CUGA_SSL_CA_BUNDLE", "/certs/late.pem")
    assert _both_verify() == (True, True)


def test_model_settings_disable_ssl_overrides_connections(reload_with):
    reload_with(CUGA_SSL_CA_BUNDLE="/certs/ca.pem")
    assert LLMManager()._get_ssl_verify({"disable_ssl": True}) is False
    assert LLMManager()._get_ssl_verify({"disable_ssl": "true"}) is False


def test_model_settings_disable_ssl_false_string_keeps_verification(reload_with):
    """A string "false" used to count as truthy and disable SSL."""
    reload_with()
    assert LLMManager()._get_ssl_verify({"disable_ssl": "false"}) is True


def test_model_settings_disable_ssl_false_does_not_override_connections(reload_with):
    """Published configs always carry disable_ssl (False by default); the machine's setting stays."""
    reload_with(CUGA_DISABLE_SSL="true")
    assert LLMManager()._get_ssl_verify({"disable_ssl": False}) is False


# --- ssl_ca_bundle -----------------------------------------------------------


def test_ca_bundle_from_env_reference(reload_with):
    reload_with(CUGA_SSL_CA_BUNDLE=" /certs/ca.pem ")
    assert _both_verify() == ("/certs/ca.pem", "/certs/ca.pem")


def test_ca_bundle_from_dynaconf_env(reload_with):
    reload_with(DYNACONF_CONNECTIONS__SSL_CA_BUNDLE="/certs/dyn.pem")
    assert _both_verify() == ("/certs/dyn.pem", "/certs/dyn.pem")


def test_ca_bundle_from_local_settings_file(reload_with):
    # A literal in a connection-class key is allowed (warning only).
    reload_with(local_toml='[connections]\nssl_ca_bundle = "/certs/local.pem"\n')
    assert _both_verify() == ("/certs/local.pem", "/certs/local.pem")


def test_model_settings_ca_bundle_beats_connections(reload_with):
    reload_with(CUGA_SSL_CA_BUNDLE="/certs/ca.pem")
    assert LLMManager()._get_ssl_verify({"ssl_ca_bundle": "/certs/model.pem"}) == "/certs/model.pem"
    assert LLMManager()._get_ssl_verify({"ssl_ca_bundle": "  "}) == "/certs/ca.pem"


def test_openai_ssl_verify_false_still_disables(reload_with):
    reload_with(OPENAI_SSL_VERIFY="false", CUGA_SSL_CA_BUNDLE="/certs/ca.pem")
    assert _both_verify() == (False, False)


def test_missing_connections_key_is_not_hidden():
    """The old code swallowed any error reading the TOML bundle; a broken settings object now raises."""
    with pytest.raises(AttributeError):
        cw.resolve_ssl_verify({}, SimpleNamespace(disable_ssl=None))


# --- the per-run override and real client creation --------------------------


def test_per_run_override_disable_ssl_reaches_the_http_client(reload_with, llm_state):
    reload_with()
    set_current_llm_override({"disable_ssl": True})
    with (
        patch("cuga.backend.llm.models._get_reasoning_chat_openai") as factory,
        patch("httpx.Client") as client,
        patch("httpx.AsyncClient") as async_client,
        patch.object(LLMManager, "_get_auth_headers", return_value={"Authorization": "Bearer x"}),
        patch.object(LLMManager, "_configure_context_window"),
    ):
        factory.return_value = MagicMock(return_value=MagicMock())
        llm_state.get_model(dict(_OPENAI_SETTINGS))
    client.assert_called_once_with(verify=False)
    async_client.assert_called_once_with(verify=False)


def test_env_disable_ssl_reaches_the_http_client(reload_with, llm_state):
    reload_with(CUGA_DISABLE_SSL="true")
    with (
        patch("cuga.backend.llm.models._get_reasoning_chat_openai") as factory,
        patch("httpx.Client") as client,
        patch("httpx.AsyncClient"),
        patch.object(LLMManager, "_get_auth_headers", return_value={"Authorization": "Bearer x"}),
        patch.object(LLMManager, "_configure_context_window"),
    ):
        factory.return_value = MagicMock(return_value=MagicMock())
        llm_state._create_llm_instance(dict(_OPENAI_SETTINGS))
    client.assert_called_once_with(verify=False)
