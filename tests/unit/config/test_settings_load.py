"""Loading settings: layers, settings.local.toml, references, classes and removed env names."""

from __future__ import annotations

import os
import tomllib
from collections import Counter
from pathlib import Path

import pytest
from loguru import logger

import cuga.config as config
from cuga import config_classes, config_layers, config_refs, config_removed
from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.backend.llm import context_window
from cuga.backend.llm.models import LLMManager
from cuga.cli.main import _opensandbox_host_port
from cuga.config_layers import LOCAL_SETTINGS_ENV, LoadedLayer, find_local_settings
from cuga.configurations.instructions_manager import InstructionsManager

pytestmark = pytest.mark.unit

GROQ = "settings.groq.toml"
PACKAGED = Path(config.PACKAGE_ROOT, "settings.toml")
SECRET = '[storage.embedding]\napi_key = "sk-literal-value-0000"\n'  # pragma: allowlist secret


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_find_local_settings(tmp_path, monkeypatch, logged):
    local = _write(tmp_path / "settings.local.toml", "")
    assert find_local_settings(tmp_path) is None  # tests/unit/conftest.py turns the local file off
    monkeypatch.delenv(LOCAL_SETTINGS_ENV, raising=False)
    assert find_local_settings(tmp_path) == local.resolve()
    repo = tmp_path / "repo"
    (repo / "a").mkdir(parents=True)
    (repo / ".git").mkdir()
    _write(repo / "settings.local.toml", "")
    assert find_local_settings(repo / "a") is None  # not the git root (another repo's file) nor any parent
    monkeypatch.setenv(LOCAL_SETTINGS_ENV, str(chosen := _write(tmp_path / "elsewhere" / "mine.toml", "")))
    assert find_local_settings(tmp_path) == chosen.resolve()
    for off in ("none", " None "):
        monkeypatch.setenv(LOCAL_SETTINGS_ENV, off)
        assert find_local_settings(tmp_path) is None and not logged  # quietly off
    monkeypatch.setenv(LOCAL_SETTINGS_ENV, str(tmp_path / "missing.toml"))
    assert find_local_settings(tmp_path) is None and "does not point to a file" in logged[0]


def test_parse_reference_and_looks_like_secret():
    refs = {"env://OPENAI_API_KEY": ("env", "OPENAI_API_KEY"), "  env://X  ": ("env", "X")}
    refs |= {"db://k": ("db", "k"), "vault://c/o#k": ("vault", "c/o#k"), "aws://c/o": ("aws", "c/o")}
    refs |= dict.fromkeys(["https://env://HOST", "env://not a name", "env://", "OPENAI_API_KEY", 5])
    assert {value: config_refs.parse_reference(value) for value in refs} == refs
    plain = {"auth.role_token_source": "auto", "secrets.vault_token_env": "VAULT_TOKEN"}
    plain |= {
        "x.api_key": "env://X",  # pragma: allowlist secret
        "x.name": "BAAI/bge-s",
        "x.url": "https://e.com/" + "long/path/" * 6,
    }
    assert not [key for key, value in plain.items() if config_refs.looks_like_secret(key, value)]
    assert config_refs.looks_like_secret("x.password", "hunter2")


_KEY = "knowledge.engine.max_ingest_workers"


def test_who_set_a_key():
    def layer(name, value=None):
        data = {"knowledge": {"engine": {"max_ingest_workers": value}}} if value else {}
        return LoadedLayer(name, f"/{name}.toml", data)

    shipped, custom = [layer("knowledge", 2)], [layer("custom", 9), layer("knowledge", 2)]
    rows = [  # layers, env, user layers whose value is live, set by the operator
        (custom, {}, [], False),  # a user file's value that a shipped file overrides
        ([*custom, layer("local", 2)], {}, ["/local.toml"], True),  # same value as shipped still counts
        ([layer("custom", 9), layer("model"), layer("local", 4)], {}, ["/custom.toml", "/local.toml"], True),
        (shipped, {"DYNACONF_KNOWLEDGE__ENGINE__MAX_INGEST_WORKERS": "2"}, [], True),
        (shipped, {"DYNACONF_KNOWLEDGE__ENGINE__MAX_INGEST_WORKERS": "  "}, [], False),
        (shipped, {"CUGA_MAX_INGEST_WORKERS": "2"}, [], False),  # a removed name never counts
        (
            shipped,
            {"DYNACONF_KNOWLEDGE__ENGINE": '@json {"max_ingest_workers": 1}'},
            [],
            True,
        ),  # parent table
        (shipped, {"DYNACONF_KNOWLEDGE__ENGINE": '@json {"other": 1}'}, [], False),  # parent without the key
        (shipped, {"DYNACONF_KNOWLEDGE__ENGINE": "@merge {max_ingest_workers=1}"}, [], True),  # @merge token
        (shipped, {"DYNACONF_KNOWLEDGE__ENGINE": '@json {"value": {}, "max_ingest_workers": 1}'}, [], True),
    ]
    user = lambda layer: layer.name in ("local", "custom")  # noqa: E731
    for layers, env, live, by_op in rows:
        assert config_refs.winning_user_layers(layers, _KEY, user) == live
        assert config_refs.key_set_by_operator(_KEY, layers, env, user_layer=user) is by_op, env


def test_shipped_references_are_classified():
    found: dict[str, str] = {}

    def walk(node, prefix):
        for key, value in node.items():
            walk(value, f"{prefix}{key}.") if isinstance(value, dict) else None
            found.update({f"{prefix}{key}": value} if config_refs.is_reference(value) else {})

    walk(tomllib.loads(PACKAGED.read_text()), "")
    assert found == {key: ref for key, (_kind, ref) in config_classes.SETTING_CLASSES.items()}
    assert {kind for kind, _ in config_classes.SETTING_CLASSES.values()} == {"secret", "connection"}


@pytest.mark.parametrize(
    ("local", "env", "error", "words"),
    [
        (None, {"DYNACONF_LLM__MODEL_FILE": "settings.missing.toml"}, FileNotFoundError, "llm.model_file"),
        ("[llm\nmodel_file = 1\n", {}, ValueError, "Invalid TOML settings.local.toml"),
    ],
    ids=["missing-model-file", "toml-syntax-error"],
)
def test_load_errors(cfg, local, env, error, words):
    with pytest.raises(error) as excinfo:
        cfg.load(local, **env)
    assert all(w in str(excinfo.value) for w in words.split())


def test_precedence_dynaconf_then_user_file_then_shipped_files(cfg, tmp_path):
    text = PACKAGED.read_text().replace('model_name = ""', 'model_name = "file"', 1)
    custom = _write(tmp_path / "custom.toml", text)
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(custom))
    cfg.load('[server]\nhost = "0.0.0.0"\n', DYNACONF_SERVER__HOST="10.1.2.3", MODEL_NAME="env-model")
    assert (config.settings.server.host, config.settings.llm.model_name) == ("10.1.2.3", "file")
    assert config_refs.set_by_operator("llm.model_name") and config_refs.set_by_operator("server.host")
    assert not config_refs.set_by_operator("knowledge.mcp.transport")
    cfg.mp.setenv("DYNACONF_KNOWLEDGE__MCP__TRANSPORT", "stdio")  # env is read when asked
    assert config_refs.set_by_operator("knowledge.mcp.transport")


@pytest.mark.parametrize("where", ["local", "local-uppercase", "cwd-settings"])
def test_a_literal_secret_in_a_settings_file_stops_the_load(cfg, logged, where):
    if where == "local":
        path = _write(cfg.work / "settings.local.toml", SECRET)
    elif where == "local-uppercase":  # Dynaconf reads nested keys in any case
        path = _write(
            cfg.work / "settings.local.toml", SECRET.replace("storage.embedding", "STORAGE.EMBEDDING").upper()
        )
    else:
        text = PACKAGED.read_text().replace('"env://STORAGE_EMBEDDING_API_KEY"', '"sk-literal-value-0000"')
        path = _write(cfg.work / "settings.toml", text)
        cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(path))
    with pytest.raises(config_refs.SecretLiteralError) as excinfo:
        cfg.load()
    message = str(excinfo.value)
    assert (
        "storage.embedding.api_key" in message
        and str(path) in message
        and "STORAGE_EMBEDDING_API_KEY" in message
    )
    assert "sk-literal" not in message and not [m for m in logged if "sk-literal" in m]


def test_a_secret_from_dynaconf_env_is_allowed(cfg, logged):
    cfg.load(DYNACONF_STORAGE__EMBEDDING__API_KEY="sk-literal-value-0000")  # pragma: allowlist secret
    assert config.settings.storage.embedding.api_key == "sk-literal-value-0000"
    assert not [m for m in logged if "storage.embedding.api_key" in m]


_LOCAL = """
[advanced_features]
cuga_lite_max_steps = 40
execd_api_key = "plain-key-value"  # pragma: allowlist secret
[ui]
brand_name = "sk-abcdefghijklmnopqrstuvwx"  # pragma: allowlist secret
[a2a]
agent_url = "https://env://HOST/v1"
agent_description = "Xk9fQ2mZ7pL4rT8vW1nB6cY3hJ5sD0gA"  # pragma: allowlist secret
[skills]
opensandbox_domain = "env://MY_SANDBOX"
[service_urls]
backend_url = "db://cuga-url"
cuga_url = "localhost:9999"
[refs]
vault = "vault://cuga/k#v"
aws = "aws://cuga/k"
listed = ["env://MY_API", "x"]
"""


def test_references_classes_and_defaults_on_a_clean_load(cfg, logged):
    secret = "sk-abcdefghijklmnopqrstuv"  # pragma: allowlist secret
    env = {"CUGA_SSL_CA_BUNDLE": "/certs/ca.pem", "STORAGE_EMBEDDING_API_KEY": secret, "HOST": "example.com"}
    env |= {"MY_SANDBOX": "sandbox.example:9000", "DYNACONF_SERVICE_URLS__API_BASE": "env://MY_API"}
    env |= {"MY_API": "http://api.example", "DYNACONF_KNOWLEDGE__SEARCH__RAG_PROFILE": "max_quality"}
    cfg.load(_LOCAL, **env)
    s, names = config.settings, set(config.referenced_env_names())
    # env:// references resolve at load, from any layer; unset is None; other schemes stay.
    assert s.connections.disable_ssl is None
    assert config.referenced_settings()["connections.ssl_ca_bundle"] == "env://CUGA_SSL_CA_BUNDLE"
    assert LLMManager()._get_ssl_verify({}) == context_window._ssl_verify() == "/certs/ca.pem"
    assert _opensandbox_host_port() == ("sandbox.example", 9000)
    assert {"MY_SANDBOX", "MY_API", "CUGA_DISABLE_SSL", "STORAGE_EMBEDDING_BASE_URL"} <= names
    assert (s.service_urls.api_base, s.service_urls.backend_url) == ("http://api.example", "db://cuga-url")
    assert "cuga-url" not in names
    kept = {
        "service_urls.backend_url": "db://cuga-url",
        "refs.vault": "vault://cuga/k#v",
        "refs.aws": "aws://cuga/k",
    }
    assert {key: s.get(key) for key in kept} == kept and kept.items() <= config.referenced_settings().items()
    assert list(s.refs.listed) == ["http://api.example", "x"]  # a reference in a list resolves too
    assert s.a2a.agent_url == "https://env://HOST/v1"
    assert any("a2a.agent_url" in m and "whole value" in m for m in logged)
    # A connection literal warns and is kept; secret-looking literals warn.
    assert s.service_urls.cuga_url == "localhost:9999"
    assert any("service_urls.cuga_url" in m and "CUGA_URL" in m for m in logged)
    flagged = " ".join(m for m in logged if "looks like a secret" in m)
    for key in ("advanced_features.execd_api_key", "ui.brand_name", "a2a.agent_description"):
        assert key in flagged
    assert "cuga_lite_max_steps" not in flagged
    # A fresh single-key get keeps the resolved secret and does not flag it.
    assert s.get("storage", fresh=True).embedding.api_key == s.storage.embedding.api_key == secret
    # Defaults are unchanged.
    assert s.get("server", fresh=True).host == "127.0.0.1"
    switches = [s.advanced_features.use_legacy_execution, s.evolve.inherit_llm, s.events.enabled]
    assert switches == [False, True, False]
    assert (s.storage.embedding.provider, s.storage.embedding.model) == ("local", "BAAI/bge-small-en-v1.5")
    assert s.policy.cuga_folder == ".cuga"
    knowledge = KnowledgeConfig.from_settings(s)
    assert (knowledge.max_ingest_workers, knowledge.mcp_transport, knowledge.mcp_port) == (4, "http", 8113)


def test_local_file_merges_over_every_shipped_layer(cfg):
    _write(cfg.work / "settings.local.toml", "[server_ports]\ndemo = 1111\n")
    local = _write(
        cfg.work.parent / "other.toml",
        '[features]\ncuga_mode = "fast"\ncode_generation = "from-local"\n'
        "[agent.planner.model]\ntemperature = 0.77\n"
        '[knowledge]\ncitation_check = "from-local"\n'
        '[advanced_features]\ncuga_lite_max_steps = 40\n[auth]\nmanage_roles = ["Only"]\n'
        '[server_ports]\ndemo = 2222\n[storage.embedding]\napi_key = ""\n',
    )
    cfg.load(CUGA_LOCAL_SETTINGS=str(local))
    s, names = config.settings, [layer.name for layer in config.settings_layers()]
    assert names[-1] == "local" and {"model", "mode", "knowledge"} <= set(names)
    assert (s.server_ports.demo, s.advanced_features.cuga_lite_max_steps) == (2222, 40)
    assert list(s.auth.manage_roles) == ["Only"]
    assert "sandbox_mode" in s.advanced_features and "enabled" in s.knowledge
    assert s.agent.planner.model.temperature == 0.77 and s.agent.planner.model.platform
    assert s.features.code_generation == s.knowledge.citation_check == "from-local"
    assert s.storage.embedding.api_key == ""  # empty: not a literal secret
    assert config.base_settings.features.cuga_mode == s.features.cuga_mode == "fast"
    assert config.modes_file_path.endswith(os.path.join("modes", "fast.toml"))
    cfg.mp.setenv("DYNACONF_KNOWLEDGE__CITATION_CHECK", "from-env")
    _write(local, local.read_text().replace("demo = 2222", "demo = 2223"))
    s.reload()
    assert (s.knowledge.citation_check, s.features.code_generation) == ("from-env", "from-local")
    assert s.server_ports.demo == 2223 and s.server_ports.registry


def test_nested_tables_and_keys_merge_without_regard_to_case(cfg):
    local = _write(
        cfg.work.parent / "upper.toml",
        '[storage.EMBEDDING]\nPROVIDER = "openai"\nmodel = "custom"\n[ADVANCED_FEATURES]\nCUGA_LITE_MAX_STEPS = 41\n',
    )
    cfg.load(CUGA_LOCAL_SETTINGS=str(local))
    s = config.settings
    assert (s.storage.embedding.provider, s.storage.embedding.model) == ("openai", "custom")
    assert s.advanced_features.cuga_lite_max_steps == 41
    merged = config_layers.deep_merge({"t": {"a": 1}}, {"T": {"A": 2, "b": 3}, "x": {"k": 1, "K": 2}})
    assert merged == {"t": {"a": 2, "b": 3}, "x": {"k": 1, "K": 2}}  # same-file keys stay apart


def test_cwd_settings_toml_is_merged_over_the_packaged_file(cfg, logged):
    assert config._resolve_settings_toml_path() == str(PACKAGED)
    assert not any("on top of the packaged" in m for m in logged)
    cwd_file = _write(cfg.work / "settings.toml", '[features]\ncuga_mode = "balanced"\n')
    resolved = config._resolve_settings_toml_path()
    assert Path(resolved).resolve() == cwd_file.resolve()
    assert any("settings.local.toml" in m and "on top of the packaged" in m for m in logged)
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", resolved)
    cfg.load()
    assert config.settings.features.cuga_mode == "balanced"
    assert config.settings.get("server_ports.demo") == 7860  # packaged defaults are kept
    assert [layer.path for layer in config.settings_layers()[:2]] == [str(PACKAGED), resolved]
    manager = LLMManager()
    assert manager._get_ssl_verify({}) is True and context_window._ssl_verify() is True
    assert manager._get_http_timeout({}) == 61


def test_a_previous_release_settings_toml_keeps_the_new_references(cfg, logged):
    """v0.4.7's settings.toml in the working folder: the env vars behind the new references still apply."""
    old = _write(
        cfg.work / "settings.toml", (Path(__file__).parent / "data" / "settings.v0.4.7.toml").read_text()
    )
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(old))
    env = {
        "CUGA_DISABLE_SSL": "true",
        "CUGA_SSL_CA_BUNDLE": "/ca.pem",
        "CUGA_BACKEND_URL": "https://backend.example",
        "CUGA_API_BASE": "https://api.example",
    }
    cfg.load(**env)
    assert context_window._ssl_verify() is False  # CUGA_DISABLE_SSL
    assert config.settings.connections.ssl_ca_bundle == "/ca.pem"
    assert config.settings.service_urls.backend_url == "https://backend.example"
    assert config.settings.service_urls.api_base == "https://api.example"
    # Its api_key = "" replaces the packaged reference, so STORAGE_EMBEDDING_API_KEY is not read: say so.
    assert any("storage.embedding.api_key is empty" in m and "STORAGE_EMBEDDING_API_KEY" in m for m in logged)


def test_native_sandbox_falls_back_off_macos_without_writing_env(cfg):
    env = "DYNACONF_ADVANCED_FEATURES__SANDBOX_MODE"
    cfg.mp.setattr(config, "platform", "linux")
    cfg.load('[advanced_features]\nsandbox_mode = "native"\n')
    assert config.settings.advanced_features.sandbox_mode == "local" and env not in os.environ
    for value, expected in (("opensandbox", "opensandbox"), ("native", "local")):
        cfg.mp.setenv(env, value)
        config.settings.reload()
        assert config.settings.advanced_features.sandbox_mode == expected and os.environ[env] == value
    cfg.mp.setattr(config, "platform", "darwin")
    config.settings.reload()
    assert config.settings.advanced_features.sandbox_mode == "native"


def test_native_sandbox_from_a_reference_falls_back_off_macos(cfg):
    cfg.mp.setattr(config, "platform", "linux")
    cfg.load('[advanced_features]\nsandbox_mode = "env://MY_SANDBOX"\n', MY_SANDBOX="native")
    assert config.settings.advanced_features.sandbox_mode == "local"


def test_a_fresh_table_load_drops_its_old_reference_records(cfg):
    cfg.load(
        '[storage.embedding]\napi_key = "env://MY_KEY"\n[skills]\nopensandbox_domain = "env://MY_SANDBOX"\n'  # pragma: allowlist secret
    )
    assert {"MY_KEY", "MY_SANDBOX"} <= set(config_refs.referenced_env_names())
    _write(cfg.work / "settings.local.toml", '[storage.embedding]\napi_key = ""\n')
    config.settings.get("storage", fresh=True)
    names = config_refs.referenced_env_names()
    assert "MY_KEY" not in names and "MY_SANDBOX" in names  # only the refreshed table's records change


def test_model_validators_are_registered_once_across_reloads(cfg):
    def validators():
        return Counter(n for v in config.settings.validators for n in v.names if n.endswith(".enable_format"))

    def default(platform):  # the validator's default for enable_format
        return any(name in platform for name in ("watsonx", "rits", "groq"))

    cfg.load()
    count, names = len(config.settings.validators), validators()
    assert names and set(names.values()) == {1}
    planner = config.settings.agent.planner.model
    assert planner.enable_format is default(planner.platform)
    new = "openai" if default(planner.platform) else "groq"
    cfg.load(f'[agent.planner.model]\nplatform = "{new}"\n[agent.code.model]\nenable_format = false\n')
    assert config.settings.agent.planner.model.enable_format is default(new)  # not the old platform's
    config.reload_settings()
    assert (len(config.settings.validators), validators()) == (count, names)
    assert config.settings.agent.code.model.enable_format is False


def test_removed_env_names_warn_once_and_change_nothing(cfg, logged):
    cfg.load()
    assert not [m for m in logged if "was removed" in m]
    before = config.settings.as_dict()
    removed = {
        name: f"{name} was removed; use {use}."
        for name, use in config_removed.REMOVED_ENV_NAMES.items()
        if name not in config_removed.FATAL_REMOVED_ENV_NAMES
    }
    removed |= {
        name: "answer.md" for name in ("INSTRUCTIONS_ANSWER__INSTRUCTIONS", "INSTRUCTIONS_plan__instructions")
    }
    kept = ("MY_INSTRUCTIONS_ANSWER__INSTRUCTIONS", "INSTRUCTIONS_ANSWER__INSTRUCTIONS_X")
    env = dict.fromkeys([*removed, *kept], "true") | {"AGENT_SETTING_CONFIG": GROQ, "CUGA_HOST": "0.0.0.0"}
    cfg.load(**env)
    config.reload_settings()
    for name, words in removed.items():
        hits = [m for m in logged if f" {name} was removed" in m]
        assert len(hits) == 1 and words in hits[0], name
    assert not [m for m in logged if any(f" {name} was removed" in m for name in kept)]
    assert config.settings.as_dict() == before and config.default_llm != GROQ


def test_secret_looking_values_in_a_working_folder_settings_toml_warn(cfg, logged):
    text = '[advanced_features]\nexecd_api_key = "plain-key-value"\n'  # pragma: allowlist secret
    cwd_file = _write(cfg.work / "settings.toml", text)
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(cwd_file))
    cfg.load()
    assert any("advanced_features.execd_api_key" in m and "looks like a secret" in m for m in logged)
    assert not any("looks like a secret" in m and str(PACKAGED) in m for m in logged)


def test_cuga_folder_stops_startup(cfg):
    with pytest.raises(
        config_refs.RemovedEnvNameError, match="CUGA_FOLDER was removed; use policy.cuga_folder"
    ):
        cfg.load(CUGA_FOLDER="/srv/policies")


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"CUGA_DISABLE_SSL": "true"}, False),
        (
            {"CUGA_SSL_CA_BUNDLE": "/env.pem", "DYNACONF_CONNECTIONS__SSL_CA_BUNDLE": "/dynaconf.pem"},
            "/dynaconf.pem",
        ),
    ],
)
def test_tls_settings_from_a_real_load(cfg, env, expected):
    cfg.load(**env)
    assert LLMManager()._get_ssl_verify({}) == context_window._ssl_verify() == expected


def test_packaged_answer_instructions_load_by_default(cfg, logged):
    cfg.load()
    manager = InstructionsManager()
    cfg.mp.setattr(manager, "_in_memory_cache", {})
    packaged = Path(config.PACKAGE_ROOT, "configurations", "instructions", "default", "answer.md")
    assert manager.get_instructions("FinalAnswerAgent") == packaged.read_text().strip()
    assert packaged.is_file() and not [m for m in logged if "not found" in m]


def test_unused_local_siblings_warn(cfg, logged, tmp_path):
    cfg.mp.setattr(config, "EVAL_CONFIG_TOML_PATH", str(_write(tmp_path / "eval_config.toml", "")))
    sibling = _write(tmp_path / "eval_config.local.toml", "")
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(_write(cfg.work / "settings.toml", "")))
    _write(cfg.work / "settings.local.toml", "")  # the chosen local file: no warning for it
    infos: list[str] = []
    sink = logger.add(lambda m: infos.append(str(m)), level="INFO")
    config._warn_unused_local_siblings()
    logger.remove(sink)
    assert not [m for m in infos if "Loaded local settings" in m]  # logged once, by the load itself
    assert [m for m in logged if "no longer loaded" in m and str(sibling) in m]
    assert not [m for m in logged if "settings.local.toml is no longer loaded" in m]
