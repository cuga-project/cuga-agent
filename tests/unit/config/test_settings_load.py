"""Loading settings: layers, settings.local.toml, references, classes, deprecated and removed env names."""

from __future__ import annotations

import os
import re
import tomllib
from collections import Counter
from pathlib import Path

import pytest

import cuga.config as config
from cuga import config_aliases, config_classes, config_refs
from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.backend.llm import context_window
from cuga.backend.llm.models import LLMManager
from cuga.cli.main import _opensandbox_host_port
from cuga.config_layers import LOCAL_SETTINGS_ENV, LoadedLayer, find_local_settings
from cuga.configurations.instructions_manager import InstructionsManager
from cuga.supervisor_utils.roster_seed import roster_path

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
    plain = {"auth.role_token_source": "auto", "secrets.vault_token_env": "VAULT_TOKEN"}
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
        (shipped, {"CUGA_MAX_INGEST_WORKERS": "2"}, [], True),
        *[(shipped, {"CUGA_MAX_INGEST_WORKERS": bad}, [], False) for bad in ("  ", "lots")],
        (shipped, {"CUGA_KNOWLEDGE_PORT": "9100"}, [], False),
    ]
    user = lambda layer: layer.name in ("local", "custom")  # noqa: E731
    for layers, env, live, by_op in rows:
        assert config_refs.winning_user_layers(layers, _KEY, user) == live
        assert config_refs.key_set_by_operator(_KEY, layers, env, current=2, user_layer=user) is by_op, env


def test_shipped_references_are_classified_and_alias_targets_exist():
    found: dict[str, str] = {}

    def walk(node, prefix):
        for key, value in node.items():
            walk(value, f"{prefix}{key}.") if isinstance(value, dict) else None
            found.update({f"{prefix}{key}": value} if config_refs.is_reference(value) else {})

    walk(tomllib.loads(PACKAGED.read_text()), "")
    assert found == {key: ref for key, (_kind, ref) in config_classes.SETTING_CLASSES.items()}
    assert {kind for kind, _ in config_classes.SETTING_CLASSES.values()} == {"secret", "connection"}
    assert all(config.settings.get(key) is not None for key in config_aliases.SETTING_ALIASES.values())


# Every deprecated env name -> (raw value, expected setting); None: loses to the name listed before it.
ALIASES = {
    "AGENT_SETTING_CONFIG": (f'"{GROQ}" # my model', GROQ),
    "MODEL_NAME": ("gpt-old", "gpt-old"),
    "REASONING_EFFORT": ("high", "high"),
    "CUGA_LLM_HTTP_TIMEOUT": ("90", 90),
    "LLM_HTTP_TIMEOUT": ("91.5", None),
    "STORAGE_EMBEDDING_PROVIDER": ("openai", "openai"),
    "POLICY_EMBEDDING_PROVIDER": ("auto", None),
    "STORAGE_EMBEDDING_MODEL": ("m-old", "m-old"),
    "POLICY_EMBEDDING_MODEL": ("m-other", None),
    "CUGA_MAX_INGEST_WORKERS": ("5", 5),
    "CUGA_KNOWLEDGE_PORT": ("9100", 9100),
    "CUGA_HOST": ("0.0.0.0", "0.0.0.0"),
    "CUGA_FOLDER": ("/tmp/old-cuga", "/tmp/old-cuga"),
    "USE_LEGACY_EXECUTION": ("true", True),
    "CUGA_EVOLVE_INHERIT_LLM": ("false", False),
    "CUGA_EVENTS_ENABLED": ("yes # comment", True),
    "CUGA_SUPERVISOR_ROSTER": ("/rosters/old.yaml # comment", "/rosters/old.yaml"),
    "INSTRUCTIONS_INSTRUCTION_SET": ("old-set", "old-set"),
    "INSTRUCTIONS_BASE_PATH": ("./old/instructions", "./old/instructions"),
}


def test_each_deprecated_env_name_sets_its_key_and_warns(cfg, logged):
    assert set(ALIASES) == set(config_aliases.SETTING_ALIASES)
    renamed = {"POLICY_EMBEDDING_API_KEY": "old-key", "POLICY_EMBEDDING_BASE_URL": "https://old.example"}
    not_aliases = {"CUGA_KNOWLEDGE_TRANSPORT": "stdio", "CUGA_PORT": "7999"}  # read by their own clients
    cfg.load(**{old: raw for old, (raw, _) in ALIASES.items()}, **renamed, **not_aliases)
    assert (config.settings.knowledge.mcp.transport, config.settings.server_ports.demo) == ("http", 7860)
    previous = None
    for old, (_raw, expected) in ALIASES.items():
        key = config_aliases.SETTING_ALIASES[old]
        if expected is None:
            assert any(f"{previous} and {old} are both set" in m for m in logged), old
            continue
        previous, value = old, config.settings.get(key)
        assert (value, type(value)) == (expected, type(expected)), old
        assert any(f"{old} is deprecated; set {key}" in m for m in logged), old
    model_layers = [layer.path for layer in config.settings_layers() if layer.name == "model"]
    assert config.default_llm == GROQ and model_layers == [config.models_file_path]
    assert config.models_file_path.endswith(os.path.join("models", GROQ))
    assert roster_path() == "/rosters/old.yaml"
    embedding = config.settings.storage.embedding
    assert (embedding.api_key, embedding.base_url) == ("old-key", "https://old.example")
    assert any("POLICY_EMBEDDING_API_KEY is deprecated; set STORAGE_EMBEDDING_API_KEY" in m for m in logged)
    assert not [m for m in logged if "removed and ignored" in m]


def test_precedence_dynaconf_then_user_file_then_old_name_then_shipped_files(cfg, logged, tmp_path):
    text = PACKAGED.read_text().replace('model_name = ""', 'model_name = "file"', 1)
    custom = _write(tmp_path / "custom.toml", text + "\n[knowledge.engine]\nmax_ingest_workers = 9\n")
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(custom))
    env = {"DYNACONF_SERVER__HOST": "10.1.2.3", "CUGA_HOST": "0.0.0.0", "MODEL_NAME": "env-model"}
    env |= {"AGENT_SETTING_CONFIG": "settings.openai.toml", "REASONING_EFFORT": "high"}
    env |= {"CUGA_MAX_INGEST_WORKERS": "2", "CUGA_KNOWLEDGE_PORT": "lots", "USE_LEGACY_EXECUTION": "  "}
    env |= {"STORAGE_EMBEDDING_API_KEY": "new-key", "POLICY_EMBEDDING_API_KEY": "old-key"}
    env |= {"DYNACONF_KNOWLEDGE__SEARCH__RAG_PROFILE": "max_quality"}
    cfg.load(f'[llm]\nmodel_file = "{GROQ}"\nreasoning_effort = "low"\n', **env)
    rows = [  # key, expected, words of the log line that explains it
        ("server.host", "10.1.2.3", ("Both DYNACONF_SERVER__HOST", "CUGA_HOST")),
        ("llm.reasoning_effort", "low", ("settings.local.toml", "REASONING_EFFORT")),
        ("llm.model_file", GROQ, ("settings.local.toml", "AGENT_SETTING_CONFIG")),
        ("llm.model_name", "file", (str(custom), "MODEL_NAME")),
        (_KEY, 2, ("CUGA_MAX_INGEST_WORKERS is deprecated",)),  # the file's 9 loses to a shipped file
        ("storage.embedding.api_key", "new-key", ("Both STORAGE_EMBEDDING_API_KEY", "POLICY_EMBEDDING")),
        ("knowledge.mcp.port", 8113, ("Ignoring deprecated CUGA_KNOWLEDGE_PORT",)),
        ("advanced_features.use_legacy_execution", False, ()),  # a blank old value is unset
    ]
    for key, expected, words in rows:
        assert config.settings.get(key) == expected, key
        assert not words or any(all(w in m for w in words) for m in logged), key
    assert config.default_llm == GROQ
    assert not any(str(custom) in m and "CUGA_MAX_INGEST_WORKERS" in m for m in logged)
    assert KnowledgeConfig.from_settings(config.settings).max_ingest_workers == 2  # beats the profile
    assert not config_refs.set_by_operator("knowledge.mcp.transport")
    cfg.mp.setenv("DYNACONF_KNOWLEDGE__MCP__TRANSPORT", "stdio")  # env is read when asked
    assert config_refs.set_by_operator("knowledge.mcp.transport")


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


@pytest.mark.parametrize(
    ("local", "env", "warned"),
    [(SECRET, {}, True), (None, {"DYNACONF_STORAGE__EMBEDDING__API_KEY": "sk-literal-value-0000"}, False)],
    ids=["in-file-warns", "in-env-allowed"],
)
def test_secret_literal(cfg, logged, local, env, warned):
    cfg.load(local, **env)
    assert config.settings.storage.embedding.api_key == "sk-literal-value-0000"
    hits = [m for m in logged if "storage.embedding.api_key holds a literal" in m]
    assert len(hits) == warned and not [m for m in logged if "sk-literal" in m]
    assert all("STORAGE_EMBEDDING_API_KEY" in m and "settings.local.toml" in m for m in hits)


_LOCAL = """
[advanced_features]
cuga_lite_max_steps = 40
execd_api_key = "plain-key-value"
[ui]
brand_name = "sk-abcdefghijklmnopqrstuvwx"
[a2a]
agent_url = "https://env://HOST/v1"
agent_description = "Xk9fQ2mZ7pL4rT8vW1nB6cY3hJ5sD0gA"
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
    assert s.storage.embedding.api_key is None  # empty: not a literal, falls back to its env var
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
    assert not [m for m in logged if "removed and ignored" in m]
    before = config.settings.as_dict()
    removed = {**config_aliases.REMOVED_ENV_NAMES, "INSTRUCTIONS_ANSWER__INSTRUCTIONS": "instruction_set"}
    removed["INSTRUCTIONS_plan__instructions"] = "final_answer.instructions_base_path"
    kept = ("MY_INSTRUCTIONS_ANSWER__INSTRUCTIONS", "INSTRUCTIONS_ANSWER__INSTRUCTIONS_X")
    cfg.load(**dict.fromkeys([*removed, *kept], "true"))
    config.reload_settings()
    for name, hint in removed.items():
        hits = [m for m in logged if f"{name} is removed and ignored" in m]
        assert len(hits) == 1 and hint in hits[0], name
    assert not [m for m in logged if any(f"{name} is removed" in m for name in kept)]
    assert config.settings.as_dict() == before


def test_an_older_settings_toml_still_gets_the_default_references(cfg, tmp_path):
    # As on main: no reference keys, and an empty embedding api_key.
    old = re.sub(r'^(?!api_key)\w+ = "env://\w+".*\n', "", PACKAGED.read_text(), flags=re.M)
    old = old.replace('api_key = "env://STORAGE_EMBEDDING_API_KEY"', 'api_key = ""')
    assert '= "env://' not in old
    cfg.mp.setattr(config, "SETTINGS_TOML_PATH", str(_write(tmp_path / "settings.toml", old)))
    env = {
        "STORAGE_EMBEDDING_API_KEY": "emb-key",
        "CUGA_API_BASE": "http://api",
        "CUGA_BACKEND_URL": "http://be",
    }
    cfg.load(**env, CUGA_DISABLE_SSL="true")
    s = config.settings
    assert (s.storage.embedding.api_key, s.service_urls.api_base, s.service_urls.backend_url) == tuple(
        env.values()
    )
    assert context_window.resolve_ssl_verify({}, s.connections) is False
    assert s.skills.opensandbox_domain is None and s.connections.ssl_ca_bundle is None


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


def test_dynaconf_model_file_beats_agent_setting_config_in_phase_one(cfg):
    cfg.load(DYNACONF_LLM__MODEL_FILE=GROQ, AGENT_SETTING_CONFIG="settings.watsonx.toml")
    assert config.default_llm == GROQ and config.models_file_path.endswith(os.path.join("models", GROQ))
    assert [layer.path for layer in config.settings_layers() if layer.name == "model"] == [
        config.models_file_path
    ]


@pytest.mark.parametrize(
    ("name", "raw", "key", "expected"),
    [
        ("LLM_HTTP_TIMEOUT", "91.5", "connections.llm_http_timeout", 91.5),  # float when not an int
        ("POLICY_EMBEDDING_PROVIDER", "openai", "storage.embedding.provider", "openai"),
        ("POLICY_EMBEDDING_MODEL", "m-other", "storage.embedding.model", "m-other"),
    ],
)
def test_second_deprecated_name_works_alone(cfg, name, raw, key, expected):
    cfg.load(**{name: raw})
    assert config.settings.get(key) == expected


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
    config._warn_unused_local_siblings()
    assert [m for m in logged if "no longer loaded" in m and str(sibling) in m]
    assert not [m for m in logged if "settings.local.toml is no longer loaded" in m]
