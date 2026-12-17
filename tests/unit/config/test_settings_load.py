"""Loading settings: layers, settings.local.toml, references, classes and removed env names."""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path

import pytest

import cuga.config as config
from cuga import config_classes, config_refs, config_removed
from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.backend.llm import context_window
from cuga.backend.llm.models import LLMManager
from cuga.cli.main import _opensandbox_host_port
from cuga.config_layers import LOCAL_SETTINGS_ENV, LoadedLayer, find_local_settings
from cuga.configurations.instructions_manager import InstructionsManager

pytestmark = pytest.mark.unit

GROQ = "settings.groq.toml"
PACKAGED = Path(config.PACKAGE_ROOT, "settings.toml")
SECRET = '[storage.embedding]\napi_key = "sk-literal-value-0000"\n'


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
    plain = {"auth.role_token_source": "auto", "secrets.vault_auth_method": "token"}
    plain |= {"x.api_key": "env://X", "x.name": "BAAI/bge-s", "x.url": "https://e.com/" + "long/path/" * 6}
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


@pytest.mark.parametrize("where", ["local", "cwd-settings"])
def test_a_literal_secret_in_a_settings_file_stops_the_load(cfg, logged, where):
    if where == "local":
        path = _write(cfg.work / "settings.local.toml", SECRET)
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
    cfg.load(DYNACONF_STORAGE__EMBEDDING__API_KEY="sk-literal-value-0000")
    assert config.settings.storage.embedding.api_key == "sk-literal-value-0000"
    assert not [m for m in logged if "storage.embedding.api_key" in m]


_LOCAL = """
[cuga_lite]
max_steps = 40
[execution.execd]
api_key = "plain-key-value"
[ui]
brand_name = "sk-abcdefghijklmnopqrstuvwx"
[a2a]
agent_url = "https://env://HOST/v1"
agent_description = "Xk9fQ2mZ7pL4rT8vW1nB6cY3hJ5sD0gA"
[execution.opensandbox]
domain = "env://MY_SANDBOX"
[service_urls]
backend_url = "db://cuga-url"
cuga_url = "localhost:9999"
[refs]
vault = "vault://cuga/k#v"
aws = "aws://cuga/k"
listed = ["env://MY_API", "x"]
"""


def test_references_classes_and_defaults_on_a_clean_load(cfg, logged):
    secret = "sk-abcdefghijklmnopqrstuv"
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
    for key in ("execution.execd.api_key", "ui.brand_name", "a2a.agent_description"):
        assert key in flagged
    assert "cuga_lite.max_steps" not in flagged
    # A fresh single-key get keeps the resolved secret and does not flag it.
    assert s.get("storage", fresh=True).embedding.api_key == s.storage.embedding.api_key == secret
    # Defaults are unchanged.
    assert s.get("server", fresh=True).host == "127.0.0.1"
    switches = [s.advanced_features.use_legacy_execution, s.evolve.inherit_llm, s.events.enabled]
    assert switches == [False, True, False]
    assert (s.storage.embedding.provider, s.storage.embedding.model) == ("local", "BAAI/bge-small-en-v1.5")
    assert s.workspace.cuga_folder == ".cuga"
    knowledge = KnowledgeConfig.from_settings(s)
    assert (knowledge.max_ingest_workers, knowledge.mcp_transport, knowledge.mcp_port) == (4, "http", 8113)


def test_local_file_merges_over_every_shipped_layer(cfg):
    _write(cfg.work / "settings.local.toml", "[server_ports]\ndemo = 1111\n")
    local = _write(
        cfg.work.parent / "other.toml",
        '[features]\ncuga_mode = "fast"\ncode_generation = "from-local"\n'
        "[agent.planner.model]\ntemperature = 0.77\n"
        '[knowledge]\ncitation_check = "from-local"\n'
        '[cuga_lite]\nmax_steps = 40\n[auth]\nmanage_roles = ["Only"]\n'
        '[server_ports]\ndemo = 2222\n[storage.embedding]\napi_key = ""\n',
    )
    cfg.load(CUGA_LOCAL_SETTINGS=str(local))
    s, names = config.settings, [layer.name for layer in config.settings_layers()]
    assert names[-1] == "local" and {"model", "mode", "knowledge"} <= set(names)
    assert (s.server_ports.demo, s.cuga_lite.max_steps) == (2222, 40)
    assert list(s.auth.manage_roles) == ["Only"]
    assert "sandbox" in s.execution and "enabled" in s.knowledge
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


def test_cwd_settings_toml_warns_and_replaces_the_packaged_file(cfg, logged):
    assert config._resolve_settings_toml_path() == str(PACKAGED)
    assert not any("INSTEAD OF" in m for m in logged)
    cwd_file = _write(cfg.work / "settings.toml", '[features]\ncuga_mode = "balanced"\n')
    resolved = config._resolve_settings_toml_path()
    assert Path(resolved).resolve() == cwd_file.resolve()
    assert any("settings.local.toml" in m and "INSTEAD OF" in m for m in logged)
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", resolved)
    cfg.load()
    assert config.settings.get("server_ports.demo") is None
    assert config.settings_layers()[0].path == resolved


def test_native_sandbox_falls_back_off_macos_without_writing_env(cfg):
    env = "DYNACONF_EXECUTION__SANDBOX"
    cfg.mp.setattr(config, "platform", "linux")
    cfg.load('[execution]\nsandbox = "native"\n')
    assert config.settings.execution.sandbox == "local" and env not in os.environ
    for value, expected in (("opensandbox", "opensandbox"), ("native", "local")):
        cfg.mp.setenv(env, value)
        config.settings.reload()
        assert config.settings.execution.sandbox == expected and os.environ[env] == value
    cfg.mp.setattr(config, "platform", "darwin")
    config.settings.reload()
    assert config.settings.execution.sandbox == "native"


@pytest.mark.unit
@pytest.mark.parametrize("value", ["native", "Native", " NATIVE ", ""])
def test_native_sandbox_fallback_matches_the_resolver_spelling(cfg, value):
    cfg.mp.setattr(config, "platform", "linux")
    cfg.load(f'[execution]\nsandbox = "{value}"\n')
    assert config.settings.execution.sandbox == "local"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "native"),
        ("", "native"),
        ("  ", "native"),
        ("Native", "native"),
        (" E2B ", "e2b"),
        ("local", "local"),
    ],
)
def test_normalized_sandbox(value, expected):
    assert config.normalized_sandbox(value) == expected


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
        name: f"{name} was removed; use {use}." for name, use in config_removed.REMOVED_ENV_NAMES.items()
    }
    removed |= {
        name: "answer.md" for name in ("INSTRUCTIONS_ANSWER__INSTRUCTIONS", "INSTRUCTIONS_plan__instructions")
    }
    assert (
        "workspace.cuga_folder" in removed["CUGA_FOLDER"]
        and "DYNACONF_WORKSPACE__CUGA_FOLDER" in removed["CUGA_FOLDER"]
    )
    for name in ("CUGA_POLICIES_CONTENT", "CUGA_LOAD_POLICIES"):
        assert "workspace.cuga_folder" in removed[name] and "policy.cuga_folder" not in removed[name]
    kept = ("MY_INSTRUCTIONS_ANSWER__INSTRUCTIONS", "INSTRUCTIONS_ANSWER__INSTRUCTIONS_X")
    env = dict.fromkeys([*removed, *kept], "true") | {"AGENT_SETTING_CONFIG": GROQ, "CUGA_HOST": "0.0.0.0"}
    cfg.load(**env)
    config.reload_settings()
    for name, words in removed.items():
        hits = [m for m in logged if f" {name} was removed" in m]
        assert len(hits) == 1 and words in hits[0], name
    assert not [m for m in logged if any(f" {name} was removed" in m for name in kept)]
    assert config.settings.as_dict() == before and config.default_llm != GROQ


OLD_KEY = "removed_t01.old_knob"  # its own table: a cwd settings.toml can append it
SHIPPED_KEY = "server_ports.demo"  # in the packaged settings.toml


def _removed_warnings(logged: list[str]) -> list[str]:
    return [m for m in logged if " was removed; use " in m]


def _without(data: dict, key: str) -> dict:
    """``data`` (a Settings.as_dict()) without ``key``; Dynaconf keeps env-set nested keys upper-case."""
    table, leaf = key.split(".")
    result = {k: v for k, v in data.items() if k.lower() != table}
    if table.upper() in data:
        result[table.upper()] = {k: v for k, v in data[table.upper()].items() if k.lower() != leaf}
        if not result[table.upper()]:
            del result[table.upper()]
    return result


@pytest.mark.parametrize(
    ("key", "local", "env", "settings_toml"),
    [
        (OLD_KEY, "[removed_t01]\nold_knob = true\n", {}, None),
        (SHIPPED_KEY, "[server_ports]\ndemo = 1234\n", {}, None),  # a local file overriding a shipped key
        (OLD_KEY, None, {"DYNACONF_REMOVED_T01__OLD_KNOB": "true"}, None),
        (SHIPPED_KEY, None, {"DYNACONF_SERVER_PORTS__DEMO": "1234"}, None),
        (OLD_KEY, None, {}, "\n[removed_t01]\nold_knob = true\n"),  # a cwd settings.toml
    ],
    ids=["local", "local-over-shipped", "env", "env-over-shipped", "cwd-settings"],
)
def test_removed_settings_warn_once_and_change_nothing(cfg, logged, key, local, env, settings_toml):
    cfg.mp.setattr(config_removed, "REMOVED_SETTINGS", {key: "new.knob instead"})
    cfg.load()
    assert not _removed_warnings(logged)
    before = config.settings.as_dict()
    if settings_toml is not None:
        path = _write(cfg.work / "settings.toml", PACKAGED.read_text() + settings_toml)
        cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(path))
    cfg.load(local, **env)
    config.settings.reload()
    config.reload_settings()
    assert _removed_warnings(logged) == [
        m for m in logged if f"{key} was removed; use new.knob instead." in m
    ]
    assert len(_removed_warnings(logged)) == 1
    assert _without(config.settings.as_dict(), key) == _without(before, key)  # nothing else changed


@pytest.mark.parametrize("value", ["", "  "])
def test_removed_settings_ignore_an_empty_env_var(cfg, logged, value):
    cfg.mp.setattr(config_removed, "REMOVED_SETTINGS", {OLD_KEY: "new.knob"})
    cfg.load(DYNACONF_REMOVED_T01__OLD_KNOB=value)
    config.reload_settings()
    assert not _removed_warnings(logged)


def _first_leaf(data: dict, prefix: str = "") -> str:
    for k, v in data.items():
        path = f"{prefix}.{k}" if prefix else str(k).lower()
        return _first_leaf(v, path) if isinstance(v, dict) and v else path
    raise AssertionError("empty layer")


def test_removed_settings_in_shipped_layers_do_not_warn(cfg, logged):
    cfg.load()
    layers = {layer.name: layer for layer in config.settings_layers()}
    assert {"settings", "model", "mode"} <= set(layers)
    keys = {_first_leaf(layers[name].data) for name in ("settings", "model", "mode", "knowledge")}
    cfg.mp.setattr(config_removed, "REMOVED_SETTINGS", dict.fromkeys(keys, "new.knob"))
    cfg.load()
    config.reload_settings()
    assert len(keys) >= 3 and not _removed_warnings(logged)


def _shipped_tomls() -> list[Path]:
    root = Path(config.PACKAGE_ROOT)
    return [root / "settings.toml", *sorted((root / "configurations").rglob("*.toml"))]


def _dotted_keys(data: dict, prefix: str = "") -> set[str]:
    keys: set[str] = set()
    for k, v in data.items():
        path = f"{prefix}.{k}" if prefix else str(k).lower()
        keys.add(path)
        if isinstance(v, dict):
            keys |= _dotted_keys(v, path)
    return keys


def _shipped_removed_keys() -> list[str]:
    return [
        f"{path}: {key}"
        for path in _shipped_tomls()
        for key in sorted(_dotted_keys(tomllib.loads(path.read_text())))
        if key in config_removed.REMOVED_SETTINGS
    ]


def test_no_shipped_toml_uses_a_removed_setting(monkeypatch):
    paths = {path.relative_to(config.PACKAGE_ROOT).as_posix() for path in _shipped_tomls()}
    assert {"settings.toml", "configurations/models/settings.openai.toml"} <= paths
    assert "configurations/modes/fast.toml" in paths
    assert _shipped_removed_keys() == []
    # The guard catches a row that names a shipped key: in settings.toml, a model profile, a mode overlay.
    shipped = {SHIPPED_KEY, "agent.planner.model", "features.code_generation"}
    monkeypatch.setattr(config_removed, "REMOVED_SETTINGS", dict.fromkeys(shipped, "x"))
    found = _shipped_removed_keys()
    assert any(f.startswith(str(PACKAGED)) and f.endswith(SHIPPED_KEY) for f in found)
    assert any("settings.openai.toml: agent.planner.model" in f for f in found)
    assert any("fast.toml: features.code_generation" in f for f in found)


_GONE = "nothing; the setting is gone"


@pytest.mark.parametrize(
    ("key", "use_instead"),
    [
        ("page_understanding.demo_nocodeui_pu", _GONE),
        ("advanced_features.web_arena_eval", _GONE),
        ("supervisor.agent_approval", _GONE),
        ("secrets.vault_write_enabled", _GONE),
        ("server_ports.mcp_server", _GONE),
        ("a2a.auto_approve", _GONE),
        ("advanced_features.e2b_cleanup_on_create", "nothing; hardcode true"),
        ("advanced_features.e2b_cleanup_frequency", "nothing; hardcode 0"),
        ("advanced_features.code_executor_keep_last_n", "nothing; hardcode -1 (keep all)"),
        ("advanced_features.cuga_lite_warn_suspect_args", "nothing; hardcode true"),
        ("advanced_features.cuga_lite_blocked_claim_retry", "nothing; hardcode true"),
        ("server_ports.demo_server_startup_max_retries", "nothing; hardcode 420 (the TOML value)"),
        ("server_ports.graph_visualization", "nothing; hardcode 8080 in the dev script"),
    ],
)
def test_dead_and_hardcoded_settings_are_removed(key, use_instead):
    assert config_removed.REMOVED_SETTINGS[key] == use_instead
    table, name = key.split(".")
    assert name not in tomllib.loads(PACKAGED.read_text()).get(table, {})


_CUGA_LITE_MOVES = {
    "cuga_lite_enable_few_shots": "cuga_lite.few_shots",
    "cuga_lite_max_steps": "cuga_lite.max_steps",
    "cuga_lite_find_tools_compact": "cuga_lite.find_tools_compact",
    "cuga_lite_execution_mode": "cuga_lite.execution_mode",
    "cuga_lite_step_discipline": "cuga_lite.step_discipline",
    "cuga_lite_fc_prompt_fragments": "cuga_lite.fc_prompt_fragments",
    "cuga_lite_nl_auto_continue": "cuga_lite.nl_auto_continue",
    "force_autonomous_mode": "cuga_lite.force_autonomous_mode",
    **{
        f"cuga_lite_bind_tools_{name}": f"cuga_lite.bind_tools.{name}"
        for name in ("mode", "apps", "tool_names", "include_find_tools", "max_count", "pad_to_cap")
    },
}


@pytest.mark.parametrize(("old", "new"), sorted(_CUGA_LITE_MOVES.items()))
def test_agent_loop_settings_moved_to_cuga_lite(old, new):
    assert config_removed.REMOVED_SETTINGS[f"advanced_features.{old}"] == new
    shipped = tomllib.loads(PACKAGED.read_text())
    assert old not in shipped["advanced_features"]
    assert new in _dotted_keys(shipped)


def test_cuga_lite_defaults_and_nested_env(cfg, logged, tmp_path):
    shipped = PACKAGED.read_text()
    text = shipped.replace("\nnl_auto_continue = false", "\n", 1)
    assert text != shipped
    custom = _write(tmp_path / "settings.toml", text)
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(custom))
    cfg.load(
        DYNACONF_CUGA_LITE__BIND_TOOLS__MAX_COUNT="7",
        DYNACONF_ADVANCED_FEATURES__CUGA_LITE_NL_AUTO_CONTINUE="true",
    )
    s = config.settings
    # Validator default for an absent key matches the shipped value (the old code default was True).
    assert s.cuga_lite.nl_auto_continue is False
    assert s.cuga_lite.bind_tools.max_count == 7 and s.cuga_lite.bind_tools.tool_names == []
    assert "cuga_lite_nl_auto_continue" not in s.advanced_features
    assert [m for m in _removed_warnings(logged) if "cuga_lite.nl_auto_continue" in m]


_TOOL_CALLS_MOVES = {
    "tool_call_timeout": ("tool_calls.timeout", 30),
    "max_tool_calls_per_run": ("tool_calls.max_per_run", 256),
    "max_tool_calls_per_block": ("tool_calls.max_per_block", 100),
    "max_tool_calls_per_thread": ("tool_calls.max_per_thread", 2000),
    "rejected_call_escalate_after": ("tool_calls.rejected_escalate_after", 1),
    "rejected_call_block_after": ("tool_calls.rejected_block_after", 2),
    "pagination_audit_enabled": ("tool_calls.pagination_audit", True),
}


@pytest.mark.parametrize(
    ("old", "new", "value"), [(o, n, v) for o, (n, v) in sorted(_TOOL_CALLS_MOVES.items())]
)
def test_tool_call_settings_moved_to_tool_calls(old, new, value):
    assert config_removed.REMOVED_SETTINGS[f"advanced_features.{old}"] == new
    shipped = tomllib.loads(PACKAGED.read_text())
    assert old not in shipped["advanced_features"]
    assert shipped["tool_calls"][new.split(".")[1]] == value


def test_tool_calls_defaults_and_env(cfg, logged, tmp_path):
    shipped = PACKAGED.read_text()
    start = shipped.index("\n[tool_calls]\n")
    end = shipped.index("\n[", start + 1)
    custom = _write(tmp_path / "settings.toml", shipped[:start] + shipped[end:])
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(custom))
    cfg.load(
        DYNACONF_TOOL_CALLS__MAX_PER_RUN="7",
        DYNACONF_ADVANCED_FEATURES__MAX_TOOL_CALLS_PER_BLOCK="3",
    )
    s = config.settings
    # Validator defaults for a missing [tool_calls] table match the shipped values.
    for new, value in _TOOL_CALLS_MOVES.values():
        if new != "tool_calls.max_per_run":
            assert s.tool_calls[new.split(".")[1]] == value
    assert s.tool_calls.max_per_run == 7
    assert "max_tool_calls_per_block" not in s.advanced_features
    assert [m for m in _removed_warnings(logged) if "tool_calls.max_per_block" in m]


_REFLECTION_MOVES = {
    "reflection_enabled": ("reflection.enabled", False),
    "pre_execute_verify_enabled": ("reflection.verify", False),
    "reflection_context_fraction": ("reflection.context_fraction", 0.70),
    "pre_execute_verify_context_fraction": ("reflection.verify_context_fraction", 0.70),
    # Read by the code and named in a shipped TOML comment, but never declared.
    "pre_execute_verify_timeout": ("reflection.verify_timeout", 60),
}


@pytest.mark.parametrize(
    ("old", "new", "value"), [(o, n, v) for o, (n, v) in sorted(_REFLECTION_MOVES.items())]
)
def test_reflection_settings_moved_to_reflection(old, new, value):
    assert config_removed.REMOVED_SETTINGS[f"advanced_features.{old}"] == new
    shipped = tomllib.loads(PACKAGED.read_text())
    assert old not in shipped["advanced_features"]
    assert shipped["reflection"][new.split(".")[1]] == value


def test_reflection_defaults_and_env(cfg, logged, tmp_path):
    shipped = PACKAGED.read_text()
    start = shipped.index("\n[reflection]\n")
    end = shipped.index("\n[", start + 1)
    custom = _write(tmp_path / "settings.toml", shipped[:start] + shipped[end:])
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(custom))
    cfg.load(
        DYNACONF_REFLECTION__VERIFY_TIMEOUT="90",
        DYNACONF_ADVANCED_FEATURES__REFLECTION_ENABLED="true",
        DYNACONF_ADVANCED_FEATURES__PRE_EXECUTE_VERIFY_TIMEOUT="5",
    )
    s = config.settings
    # Validator defaults for a missing [reflection] table match the shipped values.
    for new, value in _REFLECTION_MOVES.values():
        if new != "reflection.verify_timeout":
            assert s.reflection[new.split(".")[1]] == value
    # The old timeout name is ignored; only the new key applies.
    assert s.reflection.verify_timeout == 90
    assert "reflection_enabled" not in s.advanced_features
    assert "pre_execute_verify_timeout" not in s.advanced_features
    assert [m for m in _removed_warnings(logged) if "reflection.enabled" in m]
    assert [m for m in _removed_warnings(logged) if "reflection.verify_timeout" in m]

    from cuga.backend.cuga_graph.nodes.cuga_lite.reflection import pre_execute as pe

    assert pe.verify_timeout_seconds() == 90.0


_EVALUATION_MOVES = {
    "benchmark": ("evaluation.benchmark", "default"),
    "appworld_final_answer_plain": ("evaluation.appworld_final_answer_plain", True),
}


@pytest.mark.parametrize(
    ("old", "new", "value"), [(o, n, v) for o, (n, v) in sorted(_EVALUATION_MOVES.items())]
)
def test_benchmark_settings_moved_to_evaluation(old, new, value):
    assert config_removed.REMOVED_SETTINGS[f"advanced_features.{old}"] == new
    shipped = tomllib.loads(PACKAGED.read_text())
    assert old not in shipped["advanced_features"]
    assert shipped["evaluation"][new.split(".")[1]] == value


def test_evaluation_defaults_and_env(cfg, logged, tmp_path):
    shipped = PACKAGED.read_text()
    without = "\n".join(
        line
        for line in shipped.splitlines()
        if not line.startswith(("benchmark =", "appworld_final_answer_plain ="))
    )
    assert "benchmark =" not in without
    custom = _write(tmp_path / "settings.toml", without + "\n")
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(custom))
    cfg.load(
        DYNACONF_ADVANCED_FEATURES__BENCHMARK="appworld",
        DYNACONF_ADVANCED_FEATURES__APPWORLD_FINAL_ANSWER_PLAIN="false",
    )
    s = config.settings
    # Validator defaults for the missing keys match the shipped values.
    for new, value in _EVALUATION_MOVES.values():
        assert s.evaluation[new.split(".")[1]] == value
    # The old names are ignored, with a warning naming the new ones.
    assert config.resolved_benchmark() == "default"
    assert "benchmark" not in s.advanced_features
    assert [m for m in _removed_warnings(logged) if "evaluation.benchmark" in m]
    assert [m for m in _removed_warnings(logged) if "evaluation.appworld_final_answer_plain" in m]


@pytest.mark.parametrize(
    ("local", "env", "expected"),
    [
        (None, {}, "default"),
        (None, {"DYNACONF_EVALUATION__BENCHMARK": "appworld"}, "appworld"),
        (None, {"DYNACONF_EVALUATION__BENCHMARK": "  appworld  "}, "appworld"),
        (None, {"DYNACONF_EVALUATION__BENCHMARK": ""}, "default"),
        ('[evaluation]\nbenchmark = "appworld"\n', {}, "appworld"),
        ('[evaluation]\nbenchmark = "appworld"\n', {"DYNACONF_EVALUATION__BENCHMARK": "bpo"}, "bpo"),
    ],
    ids=["shipped", "env", "env-padded", "env-blank", "local-file", "env-over-local-file"],
)
def test_resolved_benchmark_reads_settings(cfg, local, env, expected):
    cfg.load(local, **env)
    assert config.resolved_benchmark() == expected
    # Not a raw env read: a variable set after the load does not apply until a reload.
    cfg.mp.setenv("DYNACONF_EVALUATION__BENCHMARK", "late")
    assert config.resolved_benchmark() == expected


_START_URL = "https://opensource-demo.orangehrmlive.com/web/index.php/auth/login"
# old dotted key -> (new dotted key, shipped value, DYNACONF value for the old name, its parsed value)
_T07_MOVES = {
    "demo_mode.start_url": ("browser.start_url", _START_URL, "https://old.example", "https://old.example"),
    "advanced_features.use_vision": ("browser.use_vision", True, "false", False),
    "advanced_features.use_extension": ("browser.use_extension", False, "true", True),
    "policy.cuga_folder": ("workspace.cuga_folder", ".cuga", "/old/cuga", "/old/cuga"),
    "observability.litellm_local_model_cost_map": ("llm.litellm_local_model_cost_map", True, "false", False),
}


def _dynaconf_name(key: str) -> str:
    return "DYNACONF_" + key.upper().replace(".", "__")


@pytest.mark.parametrize(
    ("old", "new", "value"), [(o, n, v) for o, (n, v, _, _) in sorted(_T07_MOVES.items())]
)
def test_browser_workspace_and_cost_map_settings_moved(old, new, value):
    assert config_removed.REMOVED_SETTINGS[old] == new
    shipped = tomllib.loads(PACKAGED.read_text())
    old_table, old_leaf = old.split(".")
    assert old_leaf not in shipped.get(old_table, {})
    new_table, new_leaf = new.split(".")
    assert shipped[new_table][new_leaf] == value
    assert "demo_mode" not in shipped
    assert next(iter(shipped)) == "browser"  # TARGET puts [browser] first


def test_browser_workspace_and_cost_map_defaults_and_env(cfg, logged, tmp_path):
    leaves = tuple(f"{new.split('.')[1]} =" for new, *_ in _T07_MOVES.values())
    without = "\n".join(line for line in PACKAGED.read_text().splitlines() if not line.startswith(leaves))
    custom = _write(tmp_path / "settings.toml", without + "\n")
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(custom))
    cfg.mp.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "unset")  # restored on teardown
    cfg.load(**{_dynaconf_name(old): env for old, (_, _, env, _) in _T07_MOVES.items()})
    s = config.settings
    # Validator defaults for the missing keys match the shipped values; the old names are ignored.
    for new, value, *_ in _T07_MOVES.values():
        assert s.get(new) == value, new
        assert [m for m in _removed_warnings(logged) if new in m], new
    assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "True"
    # The new names apply, and the cost map is bridged to LiteLLM's env at config load.
    cfg.load(**{_dynaconf_name(new): env for new, _, env, _ in _T07_MOVES.values()})
    for new, _, _, parsed in _T07_MOVES.values():
        assert config.settings.get(new) == parsed, new
    assert "LITELLM_LOCAL_MODEL_COST_MAP" not in os.environ


_OPENSANDBOX_IMAGE = "opensandbox/code-interpreter:v1.0.2"
# old dotted key -> (new dotted key, shipped value, DYNACONF value for either name, its parsed value)
_T08_MOVES = {
    "advanced_features.execd_url": (
        "execution.execd.url",
        "",
        "http://execd.example",
        "http://execd.example",
    ),
    "advanced_features.execd_api_key": ("execution.execd.api_key", "", "k-1", "k-1"),
    "advanced_features.sandbox_secret_dir": ("execution.execd.secret_dir", "", "/bindings/x", "/bindings/x"),
    "advanced_features.execd_verify_ssl": ("execution.execd.verify_ssl", True, "false", False),
    "advanced_features.execd_package_index": (
        "execution.execd.package_index",
        "",
        "https://pypi.x",
        "https://pypi.x",
    ),
    "advanced_features.sandbox_callback_url": (
        "execution.execd.callback_url",
        "",
        "http://cuga:7860",
        "http://cuga:7860",
    ),
    "advanced_features.execd_execution_timeout": ("execution.execd.execution_timeout", 120, "7", 7),
    "advanced_features.e2b_sandbox_mode": ("execution.e2b.lifecycle", "per-session", "single", "single"),
    "advanced_features.e2b_sandbox_idle_ttl": ("execution.e2b.idle_ttl", 600, "5", 5),
    "advanced_features.e2b_sandbox_max_age": ("execution.e2b.max_age", 86400, "6", 6),
    "advanced_features.e2b_sandbox_ttl_buffer": ("execution.e2b.ttl_buffer", 60, "8", 8),
    "advanced_features.sandbox_execution_timeout": ("execution.sandbox_timeout", 30, "9", 9),
    "skills.opensandbox_image": ("execution.opensandbox.image", _OPENSANDBOX_IMAGE, "img:2", "img:2"),
    "skills.opensandbox_entrypoint": (
        "execution.opensandbox.entrypoint",
        "/opt/opensandbox/code-interpreter.sh",
        "/e.sh",
        "/e.sh",
    ),
    "skills.opensandbox_python_version": ("execution.opensandbox.python_version", "3.11", "3.12", "3.12"),
    "skills.opensandbox_timeout_seconds": ("execution.opensandbox.timeout_seconds", 600, "11", 11),
}
_T08_MERGED = {
    "advanced_features.sandbox_mode": "execution.sandbox (same value)",
    "advanced_features.e2b_sandbox": 'execution.python_backend = "e2b" (true) or nothing (false)',
    "advanced_features.opensandbox_sandbox": 'execution.sandbox = "opensandbox" (true); nothing (false)',
}
# Declared for the first time; "" means unset.
_T08_DECLARED = {
    "execution.sandbox": "native",
    "execution.python_backend": "",
    "execution.filesystem_backend": "",
    "execution.workspace_root": "",
}


def _shipped_value(data: dict, key: str):
    for part in key.split("."):
        data = data[part]
    return data


def test_sandbox_settings_have_twenty_removed_rows():
    moved = {**{old: new for old, (new, *_) in _T08_MOVES.items()}, "skills.opensandbox_domain": ""}
    rows = {k: v for k, v in config_removed.REMOVED_SETTINGS.items() if k in {*moved, *_T08_MERGED}}
    assert len(rows) == 20
    assert rows["skills.opensandbox_domain"] == "execution.opensandbox.domain"
    assert {k: rows[k] for k in _T08_MERGED} == _T08_MERGED


@pytest.mark.parametrize(
    ("old", "new", "value"),
    [(o, n, v) for o, (n, v, _, _) in sorted(_T08_MOVES.items())]
    + [("skills.opensandbox_domain", "execution.opensandbox.domain", "env://OPEN_SANDBOX_DOMAIN")],
)
def test_sandbox_backend_settings_moved_to_execution(old, new, value):
    assert config_removed.REMOVED_SETTINGS[old] == new
    shipped = tomllib.loads(PACKAGED.read_text())
    old_table, old_leaf = old.split(".")
    assert old_leaf not in shipped[old_table]
    assert _shipped_value(shipped, new) == value


def test_sandbox_choice_is_one_setting():
    shipped = tomllib.loads(PACKAGED.read_text())
    for old in _T08_MERGED:
        assert old.split(".")[1] not in shipped["advanced_features"]
    for key, value in _T08_DECLARED.items():
        assert _shipped_value(shipped, key) == value, key
    # execd_url / execd_api_key stay as file names inside the mounted secret.
    old_names = (
        "sandbox_mode",
        "e2b_sandbox",
        "opensandbox_sandbox",
        "sandbox_execution_timeout",
        "sandbox_secret_dir",
    )
    comments = [line for line in PACKAGED.read_text().splitlines() if line.lstrip().startswith("#")]
    for name in old_names:
        assert not [c for c in comments if name in c and "Replaces" not in c], name


def test_sandbox_defaults_and_env(cfg, logged, tmp_path):
    shipped = PACKAGED.read_text()
    start, end = shipped.index("[execution.execd]"), shipped.index("[shortlister]")
    leaves = (
        "python_backend =",
        "filesystem_backend =",
        "workspace_root =",
        "sandbox =",
        "sandbox_timeout =",
    )
    text = "\n".join(
        line for line in (shipped[:start] + shipped[end:]).splitlines() if not line.startswith(leaves)
    )
    custom = _write(tmp_path / "settings.toml", text + "\n")
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(custom))
    cfg.mp.setattr(config, "platform", "darwin")  # keep "native" (the off-macOS fallback is tested above)
    old_env = {_dynaconf_name(old): env for old, (_, _, env, _) in _T08_MOVES.items()}
    old_env |= {
        "DYNACONF_ADVANCED_FEATURES__SANDBOX_MODE": "opensandbox",
        "DYNACONF_ADVANCED_FEATURES__E2B_SANDBOX": "true",
        "DYNACONF_ADVANCED_FEATURES__OPENSANDBOX_SANDBOX": "false",
    }
    cfg.load(**old_env)
    s = config.settings
    # Validator defaults for the missing keys match the shipped values; the old names are ignored.
    for new, value, *_ in _T08_MOVES.values():
        assert s.get(new) == value, new
        assert [m for m in _removed_warnings(logged) if new in m], new
    for key, value in _T08_DECLARED.items():
        assert s.get(key) == value, key
    for old in _T08_MERGED:
        assert [m for m in _removed_warnings(logged) if old in m], old
    # The new names apply.
    new_env = {_dynaconf_name(new): env for new, _, env, _ in _T08_MOVES.values()}
    new_env |= {"DYNACONF_EXECUTION__SANDBOX": "opensandbox", "DYNACONF_EXECUTION__PYTHON_BACKEND": "e2b"}
    cfg.load(**new_env)
    for new, _, _, parsed in _T08_MOVES.values():
        assert config.settings.get(new) == parsed, new
    assert (config.settings.execution.sandbox, config.settings.execution.python_backend) == (
        "opensandbox",
        "e2b",
    )


def test_cli_passes_the_sandbox_on_as_execution_sandbox(monkeypatch):
    from cuga.cli import main as cli_main

    names = ("DYNACONF_EXECUTION__SANDBOX", "DYNACONF_ADVANCED_FEATURES__OPENSANDBOX_SANDBOX")
    names += ("DYNACONF_ADVANCED_FEATURES__SANDBOX_MODE", "DYNACONF_SKILLS__ENABLED")
    names += ("DYNACONF_ADVANCED_FEATURES__ENABLE_SHELL_TOOL", "DYNACONF_REFLECTION__ENABLED")
    names += ("DYNACONF_EXECUTION__SHELL_BACKEND",)
    for name in names:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config.settings.execution, "sandbox", "opensandbox")
    cli_main._apply_demo_skills_env()
    assert os.environ["DYNACONF_EXECUTION__SANDBOX"] == "opensandbox"
    assert os.environ["DYNACONF_EXECUTION__SHELL_BACKEND"] == "sandbox"
    cli_main._apply_local_demo_workspace_env()
    assert os.environ["DYNACONF_EXECUTION__SANDBOX"] == "local"  # these demos never start OpenSandbox
    assert os.environ["DYNACONF_EXECUTION__SHELL_BACKEND"] == "none"
    for name in (
        "DYNACONF_ADVANCED_FEATURES__OPENSANDBOX_SANDBOX",
        "DYNACONF_ADVANCED_FEATURES__SANDBOX_MODE",
        "DYNACONF_ADVANCED_FEATURES__ENABLE_SHELL_TOOL",
    ):
        assert name not in os.environ


_SHELL_USE_INSTEAD = 'execution.shell_backend = "sandbox" (true) or "none" (false)'


def test_shell_tools_are_one_execution_setting():
    assert config_removed.REMOVED_SETTINGS["advanced_features.enable_shell_tool"] == _SHELL_USE_INSTEAD
    shipped = tomllib.loads(PACKAGED.read_text())
    assert "enable_shell_tool" not in shipped["advanced_features"]
    assert shipped["execution"]["shell_backend"] == "none"
    keys = list(shipped["execution"])
    assert keys.index("workspace_root") + 1 == keys.index("shell_backend") == keys.index("sandbox") - 1


def test_shell_backend_default_and_env(cfg, logged, tmp_path):
    text = "\n".join(
        line for line in PACKAGED.read_text().splitlines() if not line.startswith("shell_backend =")
    )
    custom = _write(tmp_path / "settings.toml", text + "\n")
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(custom))
    # The old name is ignored (with a warning); the Validator default matches the shipped value.
    cfg.load(DYNACONF_ADVANCED_FEATURES__ENABLE_SHELL_TOOL="true")
    assert config.settings.execution.shell_backend == "none"
    assert [m for m in _removed_warnings(logged) if "execution.shell_backend" in m]
    cfg.load(DYNACONF_EXECUTION__SHELL_BACKEND="sandbox")
    assert config.settings.execution.shell_backend == "sandbox"


def test_hardcoded_demo_startup_retries_keep_the_shipped_value():
    from cuga.cli import main as cli_main

    assert cli_main._DEMO_SERVER_STARTUP_MAX_RETRIES == 420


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


def test_no_answer_instructions_by_default(cfg, logged):
    cfg.load()
    assert config.settings.final_answer.instructions_file == ""
    manager = InstructionsManager()
    cfg.mp.setattr(manager, "_in_memory_cache", {})
    assert manager.get_instructions("FinalAnswerAgent") == ""
    assert not [m for m in logged if "not found" in m]


_INSTRUCTIONS_FILE_USE = (
    "final_answer.instructions_file = <instructions_base_path>/<instruction_set>/answer.md"
)


@pytest.mark.parametrize(
    ("key", "value"),
    [("instruction_set", "concise"), ("instructions_base_path", "./configurations/instructions")],
)
def test_instruction_set_and_base_path_are_instructions_file(cfg, logged, key, value):
    assert config_removed.REMOVED_SETTINGS[f"final_answer.{key}"] == _INSTRUCTIONS_FILE_USE
    shipped = tomllib.loads(PACKAGED.read_text())["final_answer"]
    assert key not in shipped and shipped["instructions_file"] == ""
    for old in ("INSTRUCTIONS_INSTRUCTION_SET", "INSTRUCTIONS_BASE_PATH"):
        assert "DYNACONF_FINAL_ANSWER__INSTRUCTIONS_FILE" in config_removed.REMOVED_ENV_NAMES[old]
    assert all(
        "final_answer.instructions_file" in use for use in config_removed.REMOVED_ENV_PATTERNS.values()
    )
    # The old key is ignored (with a warning); the new key is read.
    cfg.load(**{f"DYNACONF_FINAL_ANSWER__{key.upper()}": value})
    assert config.settings.final_answer.instructions_file == ""
    assert [
        m
        for m in _removed_warnings(logged)
        if f"final_answer.{key}" in m and "final_answer.instructions_file" in m
    ]
    cfg.load(DYNACONF_FINAL_ANSWER__INSTRUCTIONS_FILE="./answer.md")
    assert config.settings.final_answer.instructions_file == "./answer.md"


def test_unused_local_siblings_warn(cfg, logged, tmp_path):
    cfg.mp.setattr(config, "EVAL_CONFIG_TOML_PATH", str(_write(tmp_path / "eval_config.toml", "")))
    sibling = _write(tmp_path / "eval_config.local.toml", "")
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(_write(cfg.work / "settings.toml", "")))
    _write(cfg.work / "settings.local.toml", "")  # the chosen local file: no warning for it
    config._warn_unused_local_siblings()
    assert [m for m in logged if "no longer loaded" in m and str(sibling) in m]
    assert not [m for m in logged if "settings.local.toml is no longer loaded" in m]


_SECRETS_MOVES = {
    "secrets.force_env": 'secrets.mode = "env" (true) or keep secrets.mode (false)',
    "secrets.db_encryption_key_env": "secrets.db_encryption_key",
    "secrets.vault_token_env": "secrets.vault_token",
}


@pytest.mark.parametrize(("key", "use_instead"), _SECRETS_MOVES.items())
def test_secrets_settings_are_mode_and_two_references(key, use_instead):
    assert config_removed.REMOVED_SETTINGS[key] == use_instead
    shipped = tomllib.loads(PACKAGED.read_text())["secrets"]
    assert key.split(".")[1] not in shipped
    assert shipped["mode"] == "env"
    assert shipped["db_encryption_key"] == "env://CUGA_SECRET_KEY"
    assert shipped["vault_token"] == "env://VAULT_TOKEN"
    assert list(shipped)[-2:] == ["db_encryption_key", "vault_token"]


def test_secrets_mode_default_and_env(cfg, logged, tmp_path):
    text = "\n".join(
        line for line in PACKAGED.read_text().splitlines() if not line.startswith('mode = "env"')
    )
    assert text != PACKAGED.read_text()
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(_write(tmp_path / "settings.toml", text + "\n")))
    # The old names are ignored (with a warning); the Validator default matches the shipped value.
    cfg.load(DYNACONF_SECRETS__FORCE_ENV="false", DYNACONF_SECRETS__VAULT_TOKEN_ENV="MY_TOKEN")
    assert config.settings.secrets.mode == "env"
    warned = _removed_warnings(logged)
    assert [m for m in warned if "secrets.force_env" in m and 'secrets.mode = "env"' in m]
    assert [m for m in warned if "secrets.vault_token_env" in m and "use secrets.vault_token" in m]
    for mode in ("local", "vault"):
        cfg.load(DYNACONF_SECRETS__MODE=mode)
        assert config.settings.secrets.mode == mode


def test_encryption_key_and_vault_token_are_references(cfg, logged):
    key, token = "k" * 44, "t" * 20
    cfg.load(CUGA_SECRET_KEY=key, VAULT_TOKEN=token)
    assert (config.settings.secrets.db_encryption_key, config.settings.secrets.vault_token) == (key, token)
    assert {"CUGA_SECRET_KEY", "VAULT_TOKEN"} <= set(config_refs.referenced_env_names())
    # A deployment that used another env name points the reference at it.
    cfg.load('[secrets]\ndb_encryption_key = "env://OTHER_KEY"\n', OTHER_KEY="o" * 44)
    assert config.settings.secrets.db_encryption_key == "o" * 44
    cfg.mp.delenv("CUGA_SECRET_KEY")
    cfg.mp.delenv("VAULT_TOKEN")
    cfg.load("")
    assert config.settings.secrets.db_encryption_key is None and config.settings.secrets.vault_token is None
    # The old name-setting is ignored: the key still comes from secrets.db_encryption_key.
    cfg.load(DYNACONF_SECRETS__DB_ENCRYPTION_KEY_ENV="OTHER_KEY")
    assert config.settings.secrets.db_encryption_key is None
    assert [m for m in _removed_warnings(logged) if "use secrets.db_encryption_key" in m]
    assert not [m for m in logged if key in m or token in m or "o" * 44 in m]


def test_a_literal_encryption_key_in_a_file_stops_startup(cfg):
    with pytest.raises(config_refs.SecretLiteralError) as excinfo:
        cfg.load('[secrets]\ndb_encryption_key = "literal-fernet-key-value-0000"\n')
    message = str(excinfo.value)
    assert "secrets.db_encryption_key" in message and "CUGA_SECRET_KEY" in message
    assert "literal-fernet-key-value-0000" not in message


_TRACING_MOVES = {
    "advanced_features.langfuse_tracing": 'observability.tracing = "langfuse"',
    "observability.openlit": 'observability.tracing = "openlit"',
}


@pytest.mark.parametrize(("key", "use_instead"), _TRACING_MOVES.items())
def test_tracing_is_one_observability_setting(key, use_instead):
    assert config_removed.REMOVED_SETTINGS[key] == use_instead
    shipped = tomllib.loads(PACKAGED.read_text())
    table, name = key.split(".")
    assert name not in shipped[table]
    assert shipped["observability"]["tracing"] == "off"
    assert list(shipped["observability"]) == ["tracing", "pricing_json"]


def test_tracing_default_and_env(cfg, logged, tmp_path):
    from cuga.backend.observability import tracing_backend, tracing_is

    text = "\n".join(line for line in PACKAGED.read_text().splitlines() if not line.startswith("tracing ="))
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(_write(tmp_path / "settings.toml", text + "\n")))
    # The old names are ignored (with a warning); the Validator default matches the shipped value.
    cfg.load(DYNACONF_OBSERVABILITY__OPENLIT="true", DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING="true")
    assert config.settings.observability.tracing == "off"
    assert tracing_backend() == "off" and not tracing_is("openlit") and not tracing_is("langfuse")
    warned = _removed_warnings(logged)
    assert [m for m in warned if "observability.openlit" in m and 'observability.tracing = "openlit"' in m]
    assert [m for m in warned if "advanced_features.langfuse_tracing" in m and '"langfuse"' in m]
    # One backend at a time: exactly one gate is open for each value.
    for backend in ("openlit", "langfuse"):
        cfg.load(DYNACONF_OBSERVABILITY__TRACING=backend)
        assert config.settings.observability.tracing == backend
        assert [b for b in ("openlit", "langfuse") if tracing_is(b)] == [backend]


def test_reasoning_effort_is_llm_thinking_effort(cfg, logged):
    assert config_removed.REMOVED_SETTINGS["llm.reasoning_effort"] == "llm.thinking.effort (same value)"
    assert config_removed.REMOVED_ENV_NAMES["REASONING_EFFORT"].startswith("llm.thinking.effort ")
    assert "DYNACONF_LLM__THINKING__EFFORT" in config_removed.REMOVED_ENV_NAMES["REASONING_EFFORT"]
    shipped = tomllib.loads(PACKAGED.read_text())
    assert "reasoning_effort" not in shipped["llm"]
    assert shipped["llm"]["thinking"]["effort"] == ""
    # The old key is ignored (with a warning); the new key is read.
    cfg.load(DYNACONF_LLM__REASONING_EFFORT="high")
    assert config.settings.llm.thinking.effort == ""
    assert [
        m for m in _removed_warnings(logged) if "llm.reasoning_effort" in m and "llm.thinking.effort" in m
    ]
    cfg.load(DYNACONF_LLM__THINKING__EFFORT="high")
    assert config.settings.llm.thinking.effort == "high"


@pytest.mark.parametrize("value", ["both", "true", "OpenLit", ""])
def test_an_invalid_tracing_backend_fails_validation(cfg, logged, value):
    from dynaconf.validator import ValidationError

    from cuga.backend.observability import tracing_backend, tracing_is

    cfg.load(f'[observability]\ntracing = "{value}"\n')
    # The load reports the failed validator; a direct validation raises.
    assert [m for m in logged if "observability.tracing must is_in" in m]
    with pytest.raises(ValidationError, match="observability.tracing"):
        config.settings.validators.validate(only=["observability.tracing"])
    # An invalid value turns every backend off; it never enables both.
    assert tracing_backend() == "off" and not tracing_is("openlit") and not tracing_is("langfuse")


@pytest.mark.unit
def test_an_invalid_tracing_backend_stops_a_cold_start(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("DYNACONF_")}
    env["DYNACONF_OBSERVABILITY__TRACING"] = "bogus"
    env.pop(LOCAL_SETTINGS_ENV, None)
    result = subprocess.run(
        [sys.executable, "-c", "import cuga.config"], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "ValidationError" in result.stderr and "observability.tracing" in result.stderr


@pytest.mark.unit
@pytest.mark.parametrize("key", ["ssl_keyfile", "ssl_certfile"])
def test_server_tls_files_moved_from_auth(key):
    assert config_removed.REMOVED_SETTINGS[f"auth.{key}"] == f"server.{key}"
    shipped = tomllib.loads(PACKAGED.read_text())
    assert key not in shipped["auth"]
    assert shipped["server"][key] == f"env://{key.upper()}"
    assert list(shipped["server"]) == ["host", "ssl_keyfile", "ssl_certfile"]


@pytest.mark.unit
def test_server_tls_files_from_a_real_load(cfg, logged):
    cfg.load()
    assert (config.settings.server.ssl_keyfile, config.settings.server.ssl_certfile) == (None, None)
    assert config.server_ssl_files() is None
    cfg.load(SSL_KEYFILE=" /certs/k.key ", SSL_CERTFILE="/certs/c.crt")
    assert config.server_ssl_files() == ("/certs/k.key", "/certs/c.crt")
    assert {"SSL_KEYFILE", "SSL_CERTFILE"} <= set(config_refs.referenced_env_names())
    # Both files are needed; a blank one turns HTTPS off.
    cfg.load(SSL_CERTFILE="  ")
    assert config.server_ssl_files() is None
    # The old auth.* keys are ignored with a warning.
    cfg.mp.delenv("SSL_KEYFILE")
    cfg.mp.delenv("SSL_CERTFILE")
    cfg.load('[auth]\nssl_keyfile = "/old.key"\nssl_certfile = "/old.crt"\n')
    assert config.server_ssl_files() is None
    warned = _removed_warnings(logged)
    assert [m for m in warned if "auth.ssl_keyfile" in m and "use server.ssl_keyfile" in m]
    assert [m for m in warned if "auth.ssl_certfile" in m and "use server.ssl_certfile" in m]
    # A literal path in a settings file is used, with the connection-literal warning.
    cfg.load('[server]\nssl_keyfile = "/l.key"\nssl_certfile = "/l.crt"\n')
    assert config.server_ssl_files() == ("/l.key", "/l.crt")
    assert any("server.ssl_keyfile" in m and "SSL_KEYFILE" in m for m in logged)


# --- Small fixes: code defaults match the TOML, enum Validators, dead Validator ---


def _validator(key: str):
    return next(v for v in config.validators if key in v.names)


_SHIPPED_DEFAULTS = [
    "advanced_features.message_window_limit",
    "advanced_features.max_input_length",
    "advanced_features.execution_output_max_length",
    "advanced_features.mode",
    "advanced_features.strip_harmony_control_tokens",
    "evolve.enabled",
    "secrets.mode",
    "execution.sandbox",
    "execution.shell_backend",
    "execution.e2b.lifecycle",
    "supervisor.sub_agent_memory_scope",
    "supervisor.pass_variables_a2a",
]


def _shipped(key: str):
    value = tomllib.loads(PACKAGED.read_text())
    for part in key.split("."):
        value = value[part]
    return value


@pytest.mark.unit
@pytest.mark.parametrize("key", _SHIPPED_DEFAULTS)
def test_code_default_matches_the_shipped_value(key):
    assert _validator(key).default == _shipped(key)


@pytest.mark.unit
def test_a_removed_line_reads_the_shipped_value(cfg, tmp_path):
    changed = {
        "message_window_limit": 500,
        "max_input_length": 20000,
        "execution_output_max_length": 70000,
    }
    lines = PACKAGED.read_text().splitlines()
    kept = [line for line in lines if line.split("=")[0].strip() not in changed]
    # evolve.enabled is the first "enabled =" line after [evolve].
    evolve = kept.index("[evolve]")
    assert kept[evolve + 1].startswith("enabled = true")
    del kept[evolve + 1]
    cfg.mp.setattr(
        config, "SETTINGS_TOML_PATH", str(_write(tmp_path / "settings.toml", "\n".join(kept) + "\n"))
    )
    cfg.load()
    for key, value in changed.items():
        assert config.settings.advanced_features[key] == value
    assert config.settings.evolve.enabled is True


_ENUMS = [
    (
        "execution.sandbox",
        ["native", "local", "opensandbox", "e2b", "execd", "Native", ""],
        ["natve", "docker"],
    ),
    (
        "execution.shell_backend",
        ["none", "sandbox", "local", "native", "opensandbox", "e2b", "execd", "LOCAL", ""],
        ["shell", "true"],
    ),
    ("advanced_features.mode", ["api", "web", "hybrid"], ["API", "browser", ""]),
    ("execution.e2b.lifecycle", ["per-session", "single", "per-call"], ["ephemeral", "per_session"]),
    (
        "advanced_features.strip_harmony_control_tokens",
        ["auto", "true", "false", "on", "off", "Auto", True, False, 1, 0],
        ["sometimes", 2, -1],
    ),
    ("supervisor.sub_agent_memory_scope", ["conversation", "call", "Call", ""], ["thread", "session"]),
    ("supervisor.pass_variables_a2a", [True, False], ["yes", 1]),
]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("key", "value", "valid"),
    [(key, v, True) for key, ok, _ in _ENUMS for v in ok]
    + [(key, v, False) for key, _, bad in _ENUMS for v in bad],
)
def test_enum_validator(key, value, valid):
    from dynaconf import Dynaconf
    from dynaconf.validator import ValidationError

    settings = Dynaconf()
    settings.set(key, value)
    if valid:
        _validator(key).validate(settings)
    else:
        with pytest.raises(ValidationError, match=key.replace(".", r"\.")):
            _validator(key).validate(settings)


@pytest.mark.unit
def test_the_load_reports_an_invalid_sandbox(cfg, logged):
    cfg.load(DYNACONF_EXECUTION__SANDBOX="natve")
    assert [m for m in logged if "execution.sandbox must be one of" in m and "'natve'" in m]


@pytest.mark.unit
def test_the_dead_advanced_features_local_sandbox_validator_is_gone():
    assert not [v for v in config.validators if "advanced_features.local_sandbox" in v.names]
    assert [v for v in config.validators if "features.local_sandbox" in v.names]
    assert config_removed.REMOVED_SETTINGS["advanced_features.local_sandbox"] == "features.local_sandbox"
