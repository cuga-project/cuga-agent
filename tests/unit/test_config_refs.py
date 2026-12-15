"""env:// references, secret/connection classes and deprecated env names in settings."""

from __future__ import annotations

import os
import re
import textwrap
import tomllib
from contextlib import contextmanager
from pathlib import Path

import pytest
from loguru import logger

import cuga.config as config
from cuga import config_aliases, config_classes, config_refs
from cuga.config_layers import LOCAL_SETTINGS_ENV, Layer, make_layered_settings

_OTHER_MODEL_FILE = "settings.groq.toml"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))
    return path


def _managed_env_names() -> set[str]:
    names = set(config_aliases.SETTING_ALIASES) | set(config_aliases.ENV_NAME_ALIASES)
    names |= set(config_aliases.ENV_NAME_ALIASES.values())
    for _kind, ref in config_classes.SETTING_CLASSES.values():
        names.add(ref.split("://", 1)[1])
    names |= set(config_aliases.REMOVED_ENV_NAMES)
    return names | {LOCAL_SETTINGS_ENV}


def _matches_removed_pattern(name: str) -> bool:
    return any(re.fullmatch(p, name) for p in config_aliases.REMOVED_ENV_PATTERNS)


@pytest.fixture
def isolated(tmp_path):
    """Clean cwd and env (DYNACONF_*, every aliased or referenced name); restore settings after."""
    mp = pytest.MonkeyPatch()
    work = tmp_path / "work"
    work.mkdir()
    managed = _managed_env_names()
    for name in list(os.environ):
        if name.startswith("DYNACONF_") or name in managed or _matches_removed_pattern(name):
            mp.delenv(name)
    mp.chdir(work)
    mp.setattr(config_refs, "_logged", set())
    try:
        yield mp, work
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


# --- references -------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("env://OPENAI_API_KEY", ("env", "OPENAI_API_KEY")),
        ("  env://X  ", ("env", "X")),
        ("db://openai-key", ("db", "openai-key")),
        ("vault://cuga/openai#api_key", ("vault", "cuga/openai#api_key")),
        ("aws://cuga/openai", ("aws", "cuga/openai")),
        ("https://env://HOST", None),
        ("env://not a name", None),
        ("env://", None),
        ("OPENAI_API_KEY", None),
        (5, None),
    ],
)
def test_parse_reference(value, expected):
    assert config_refs.parse_reference(value) == expected


@pytest.mark.unit
def test_packaged_env_reference_resolves_and_unset_is_none(isolated):
    mp, _ = isolated
    config.reload_settings()
    assert config.settings.connections.ssl_ca_bundle is None
    assert config.settings.skills.opensandbox_domain is None
    mp.setenv("CUGA_SSL_CA_BUNDLE", "/certs/ca.pem")
    config.reload_settings()
    assert config.settings.connections.ssl_ca_bundle == "/certs/ca.pem"
    assert config.referenced_settings()["connections.ssl_ca_bundle"] == "env://CUGA_SSL_CA_BUNDLE"


@pytest.mark.unit
def test_local_file_repoints_a_reference(isolated):
    mp, work = isolated
    mp.setenv("CUGA_SSL_CA_BUNDLE", "/certs/default.pem")
    mp.setenv("MY_BUNDLE", "/certs/mine.pem")
    _write(work / "settings.local.toml", '[connections]\nssl_ca_bundle = "env://MY_BUNDLE"\n')
    config.reload_settings()
    assert config.settings.connections.ssl_ca_bundle == "/certs/mine.pem"
    assert config.referenced_settings()["connections.ssl_ca_bundle"] == "env://MY_BUNDLE"
    assert "MY_BUNDLE" in config.referenced_env_names()


@pytest.mark.unit
def test_dynaconf_env_can_set_a_reference(isolated):
    mp, _ = isolated
    mp.setenv("DYNACONF_SKILLS__OPENSANDBOX_DOMAIN", "env://MY_SANDBOX")
    mp.setenv("MY_SANDBOX", "sandbox:9000")
    config.reload_settings()
    assert config.settings.skills.opensandbox_domain == "sandbox:9000"


@pytest.mark.unit
def test_reference_in_any_layer_resolves_after_merge(tmp_path, monkeypatch):
    first = _write(tmp_path / "a.toml", '[s]\nurl = "env://FIRST_URL"\nkeep = "env://KEEP"\n')
    second = _write(tmp_path / "b.toml", '[s]\nurl = "env://SECOND_URL"\nlist = ["env://KEEP", "x"]\n')
    monkeypatch.setenv("FIRST_URL", "first")
    monkeypatch.setenv("SECOND_URL", "second")
    monkeypatch.setenv("KEEP", "kept")
    layered, _ = make_layered_settings(
        lambda: [Layer("a", first), Layer("b", second)], post_load=[config_refs.resolve_references]
    )
    try:
        assert layered.s.url == "second"
        assert layered.s.keep == "kept"
        assert list(layered.s["list"]) == ["kept", "x"]
    finally:
        config.reload_settings()  # the registry is module-wide; rebuild it from the real settings


@pytest.mark.unit
def test_non_env_references_are_left_intact(isolated):
    _, work = isolated
    _write(
        work / "settings.local.toml",
        '[storage.embedding]\napi_key = "vault://cuga/embed#api_key"\n'
        '[service_urls]\ncuga_url = "db://cuga-url"\n',
    )
    config.reload_settings()
    assert config.settings.storage.embedding.api_key == "vault://cuga/embed#api_key"
    assert config.settings.service_urls.cuga_url == "db://cuga-url"
    refs = config.referenced_settings()
    assert refs["storage.embedding.api_key"] == "vault://cuga/embed#api_key"
    assert "cuga-url" not in config.referenced_env_names()


@pytest.mark.unit
def test_env_reference_inside_a_longer_string_is_not_resolved(isolated):
    mp, work = isolated
    mp.setenv("HOST", "example.com")
    _write(work / "settings.local.toml", '[a2a]\nagent_url = "https://env://HOST/v1"\n')
    with _warnings() as messages:
        config.reload_settings()
    assert config.settings.a2a.agent_url == "https://env://HOST/v1"
    assert any("a2a.agent_url" in m and "whole value" in m for m in messages)


@pytest.mark.unit
def test_referenced_env_names_lists_packaged_references(isolated):
    config.reload_settings()
    names = config.referenced_env_names()
    for _kind, ref in config_classes.SETTING_CLASSES.values():
        assert ref.split("://", 1)[1] in names


# --- classes ----------------------------------------------------------------


def _packaged_references() -> dict[str, str]:
    data = tomllib.loads(Path(config.PACKAGE_ROOT, "settings.toml").read_text())
    found: dict[str, str] = {}

    def walk(node, prefix):
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                walk(value, path)
            elif config_refs.is_reference(value):
                found[path] = value

    walk(data, "")
    return found


@pytest.mark.unit
def test_every_reference_default_in_settings_toml_is_classified():
    refs = _packaged_references()
    assert refs, "settings.toml should ship reference defaults"
    assert set(refs) == set(config_classes.SETTING_CLASSES)
    for key, ref in refs.items():
        kind, default_ref = config_classes.SETTING_CLASSES[key]
        assert kind in (config_classes.SECRET, config_classes.CONNECTION)
        assert default_ref == ref


@pytest.mark.unit
def test_secret_literal_in_local_file_is_an_error_naming_the_env_var(isolated):
    _, work = isolated
    _write(work / "settings.local.toml", '[storage.embedding]\napi_key = "sk-literal-value-0000"\n')
    with pytest.raises(config.SecretLiteralError) as excinfo:
        config.reload_settings()
    message = str(excinfo.value)
    assert "storage.embedding.api_key" in message
    assert "env://STORAGE_EMBEDDING_API_KEY" in message
    assert "settings.local.toml" in message


@pytest.mark.unit
def test_secret_literal_from_dynaconf_env_is_an_error(isolated):
    mp, _ = isolated
    mp.setenv("DYNACONF_STORAGE__EMBEDDING__API_KEY", "literal-key")
    with pytest.raises(config.SecretLiteralError, match="DYNACONF_STORAGE__EMBEDDING__API_KEY"):
        config.reload_settings()


@pytest.mark.unit
def test_secret_class_rule_with_a_test_only_entry(isolated):
    mp, work = isolated
    mp.setitem(config_classes.SETTING_CLASSES, "test_only.token", (config_classes.SECRET, "env://TEST_TOKEN"))
    _write(work / "settings.local.toml", '[test_only]\ntoken = "abc"\n')
    with pytest.raises(config.SecretLiteralError, match="env://TEST_TOKEN"):
        config.reload_settings()
    _write(work / "settings.local.toml", '[test_only]\ntoken = "env://TEST_TOKEN"\n')
    mp.setenv("TEST_TOKEN", "from-env")
    config.reload_settings()
    assert config.settings.test_only.token == "from-env"


@pytest.mark.unit
def test_empty_secret_value_is_allowed(isolated):
    _, work = isolated
    _write(work / "settings.local.toml", '[storage.embedding]\napi_key = ""\n')
    config.reload_settings()
    assert config.settings.storage.embedding.api_key == ""


@pytest.mark.unit
def test_connection_literal_warns_and_is_kept(isolated):
    _, work = isolated
    _write(work / "settings.local.toml", '[skills]\nopensandbox_domain = "localhost:9999"\n')
    with _warnings() as messages:
        config.reload_settings()
    assert config.settings.skills.opensandbox_domain == "localhost:9999"
    assert any("skills.opensandbox_domain" in m and "OPEN_SANDBOX_DOMAIN" in m for m in messages)


@pytest.mark.unit
def test_local_file_secret_looking_values_warn(isolated):
    _, work = isolated
    _write(
        work / "settings.local.toml",
        """
        [advanced_features]
        execd_api_key = "plain-key-value"
        cuga_lite_max_steps = 40

        [ui]
        brand_name = "sk-abcdefghijklmnopqrstuvwx"

        [a2a]
        agent_description = "Xk9fQ2mZ7pL4rT8vW1nB6cY3hJ5sD0gA"
        """,
    )
    with _warnings() as messages:
        config.reload_settings()
    flagged = " ".join(m for m in messages if "looks like a secret" in m)
    assert "advanced_features.execd_api_key" in flagged
    assert "ui.brand_name" in flagged
    assert "a2a.agent_description" in flagged
    assert "cuga_lite_max_steps" not in flagged


@pytest.mark.unit
@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("auth.role_token_source", "auto", False),
        ("secrets.vault_token_env", "VAULT_TOKEN", False),
        ("x.api_key", "env://X", False),
        ("x.password", "hunter2", True),
        ("x.url", "https://example.com/a/very/long/path/that/is/not/a/secret/at/all", False),
        ("x.name", "BAAI/bge-small-en-v1.5", False),
    ],
)
def test_looks_like_secret(key, value, expected):
    assert config_refs.looks_like_secret(key, value) is expected


# --- deprecated env names ---------------------------------------------------

# OLD_ENV -> (old value, expected setting, DYNACONF value, expected when both are set)
_ALIAS_SAMPLES = {
    "AGENT_SETTING_CONFIG": (
        _OTHER_MODEL_FILE,
        _OTHER_MODEL_FILE,
        "settings.openai.toml",
        "settings.openai.toml",
    ),
    "MODEL_NAME": ("gpt-old", "gpt-old", "gpt-new", "gpt-new"),
    "REASONING_EFFORT": ("high", "high", "low", "low"),
    "CUGA_LLM_HTTP_TIMEOUT": ("90", 90, "120", 120),
    "LLM_HTTP_TIMEOUT": ("90.5", 90.5, "120", 120),
    "STORAGE_EMBEDDING_PROVIDER": ("openai", "openai", "auto", "auto"),
    "POLICY_EMBEDDING_PROVIDER": ("openai", "openai", "auto", "auto"),
    "STORAGE_EMBEDDING_MODEL": ("m-old", "m-old", "m-new", "m-new"),
    "POLICY_EMBEDDING_MODEL": ("m-old", "m-old", "m-new", "m-new"),
    "CUGA_MAX_INGEST_WORKERS": ("5", 5, "7", 7),
    "CUGA_KNOWLEDGE_PORT": ("9100", 9100, "9200", 9200),
    "CUGA_KNOWLEDGE_TRANSPORT": ("stdio", "stdio", "http", "http"),
    "CUGA_HOST": ("0.0.0.0", "0.0.0.0", "10.0.0.1", "10.0.0.1"),
    "CUGA_PORT": ("7999", 7999, "7998", 7998),
    "CUGA_FOLDER": ("/tmp/old-cuga", "/tmp/old-cuga", "/tmp/new-cuga", "/tmp/new-cuga"),
    "USE_LEGACY_EXECUTION": ("true", True, "false", False),
    "CUGA_EVOLVE_INHERIT_LLM": ("false", False, "true", True),
    "CUGA_EVENTS_ENABLED": ("yes # comment", True, "false", False),
    "CUGA_SUPERVISOR_ROSTER": ("old.yaml", "old.yaml", "new.yaml", "new.yaml"),
    "INSTRUCTIONS_INSTRUCTION_SET": ("old-set", "old-set", "new-set", "new-set"),
    "INSTRUCTIONS_BASE_PATH": ("./old/instructions", "./old/instructions", "./new/i", "./new/i"),
}


@pytest.mark.unit
def test_every_alias_has_a_sample():
    assert set(_ALIAS_SAMPLES) == set(config_aliases.SETTING_ALIASES)


@pytest.mark.unit
@pytest.mark.parametrize("old", sorted(config_aliases.SETTING_ALIASES))
def test_old_env_name_alone_applies_with_deprecation_warning(isolated, old):
    mp, _ = isolated
    key = config_aliases.SETTING_ALIASES[old]
    old_value, expected, _new, _both = _ALIAS_SAMPLES[old]
    mp.setenv(old, old_value)
    with _warnings() as messages:
        config.reload_settings()
    value = config.settings.get(key)
    assert value == expected
    assert type(value) is type(expected)
    assert any(old in m and "deprecated" in m and key in m for m in messages)


@pytest.mark.unit
@pytest.mark.parametrize("old", sorted(config_aliases.SETTING_ALIASES))
def test_new_name_wins_over_old_and_conflict_is_logged(isolated, old):
    mp, _ = isolated
    key = config_aliases.SETTING_ALIASES[old]
    old_value, _expected, new_value, both = _ALIAS_SAMPLES[old]
    new_env = config_refs.dynaconf_env_name(key)
    mp.setenv(old, old_value)
    mp.setenv(new_env, new_value)
    with _warnings() as messages:
        config.reload_settings()
    assert config.settings.get(key) == both
    assert any(new_env in m and old in m and "Both" in m for m in messages)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("first", "second", "key"),
    [
        ("CUGA_LLM_HTTP_TIMEOUT", "LLM_HTTP_TIMEOUT", "connections.llm_http_timeout"),
        ("STORAGE_EMBEDDING_PROVIDER", "POLICY_EMBEDDING_PROVIDER", "storage.embedding.provider"),
        ("STORAGE_EMBEDDING_MODEL", "POLICY_EMBEDDING_MODEL", "storage.embedding.model"),
    ],
)
def test_first_listed_old_name_wins(isolated, first, second, key):
    mp, _ = isolated
    mp.setenv(first, "11")
    mp.setenv(second, "22")
    config.reload_settings()
    assert str(config.settings.get(key)) == "11"


@pytest.mark.unit
def test_bad_old_value_is_ignored_with_a_warning(isolated):
    mp, _ = isolated
    mp.setenv("CUGA_EVENTS_ENABLED", "maybe")
    mp.setenv("CUGA_MAX_INGEST_WORKERS", "lots")
    with _warnings() as messages:
        config.reload_settings()
    assert config.settings.events.enabled is False
    assert config.settings.knowledge.engine.max_ingest_workers == 2
    assert any("CUGA_EVENTS_ENABLED" in m and "Ignoring" in m for m in messages)


@pytest.mark.unit
def test_empty_old_value_is_treated_as_unset(isolated):
    mp, _ = isolated
    mp.setenv("AGENT_SETTING_CONFIG", "")
    mp.setenv("MODEL_NAME", "  ")
    config.reload_settings()
    assert config.default_llm == "settings.openai.toml"
    assert config.settings.llm.model_name == ""


# --- model file in phase one ------------------------------------------------


@pytest.mark.unit
def test_agent_setting_config_selects_model_file_with_comment_and_quotes(isolated):
    mp, _ = isolated
    mp.setenv("AGENT_SETTING_CONFIG", f'"{_OTHER_MODEL_FILE}" # my model')
    config.reload_settings()
    assert config.default_llm == _OTHER_MODEL_FILE
    assert config.models_file_path.endswith(os.path.join("models", _OTHER_MODEL_FILE))
    assert [layer.path for layer in config.settings_layers() if layer.name == "model"] == [
        config.models_file_path
    ]


@pytest.mark.unit
def test_local_file_model_file_selects_model_file(isolated):
    _, work = isolated
    _write(work / "settings.local.toml", f'[llm]\nmodel_file = "{_OTHER_MODEL_FILE}"\n')
    config.reload_settings()
    assert config.default_llm == _OTHER_MODEL_FILE
    assert config.settings.llm.model_file == _OTHER_MODEL_FILE


@pytest.mark.unit
def test_dynaconf_model_file_selects_model_file_and_beats_old_name(isolated):
    mp, _ = isolated
    mp.setenv("AGENT_SETTING_CONFIG", "settings.azure.toml")
    mp.setenv("DYNACONF_LLM__MODEL_FILE", _OTHER_MODEL_FILE)
    config.reload_settings()
    assert config.default_llm == _OTHER_MODEL_FILE


@pytest.mark.unit
def test_missing_model_file_still_fails_in_strict_mode(isolated):
    mp, _ = isolated
    mp.setenv("DYNACONF_LLM__MODEL_FILE", "settings.does-not-exist.toml")
    with pytest.raises(FileNotFoundError, match="llm.model_file"):
        config.reload_settings()


# --- env -> env aliases -----------------------------------------------------


@pytest.mark.unit
def test_old_env_name_resolves_the_renamed_reference(isolated):
    mp, _ = isolated
    mp.setenv("POLICY_EMBEDDING_API_KEY", "old-key")
    mp.setenv("POLICY_EMBEDDING_BASE_URL", "https://old.example.com")
    with _warnings() as messages:
        config.reload_settings()
    assert config.settings.storage.embedding.api_key == "old-key"
    assert config.settings.storage.embedding.base_url == "https://old.example.com"
    assert any("POLICY_EMBEDDING_API_KEY" in m and "STORAGE_EMBEDDING_API_KEY" in m for m in messages)


@pytest.mark.unit
def test_new_env_name_wins_over_renamed_old_one(isolated):
    mp, _ = isolated
    mp.setenv("POLICY_EMBEDDING_API_KEY", "old-key")
    mp.setenv("STORAGE_EMBEDDING_API_KEY", "new-key")
    with _warnings() as messages:
        config.reload_settings()
    assert config.settings.storage.embedding.api_key == "new-key"
    assert any("Both STORAGE_EMBEDDING_API_KEY" in m for m in messages)


# --- user files beat deprecated env names -----------------------------------


@pytest.mark.unit
def test_local_file_value_beats_old_env_name_with_conflict_log(isolated):
    mp, work = isolated
    _write(
        work / "settings.local.toml",
        f'[llm]\nmodel_file = "{_OTHER_MODEL_FILE}"\nmodel_name = "local-model"\n',
    )
    mp.setenv("AGENT_SETTING_CONFIG", "settings.openai.toml")
    mp.setenv("MODEL_NAME", "env-model")
    with _warnings() as messages:
        config.reload_settings()
    # Phase one: the model file comes from the local file, not AGENT_SETTING_CONFIG.
    assert config.default_llm == _OTHER_MODEL_FILE
    assert config.base_settings.llm.model_file == _OTHER_MODEL_FILE
    # Phase two.
    assert config.settings.llm.model_file == _OTHER_MODEL_FILE
    assert config.settings.llm.model_name == "local-model"
    conflicts = [m for m in messages if "settings.local.toml" in m and "deprecated" in m]
    assert any("AGENT_SETTING_CONFIG" in m and "llm.model_file" in m for m in conflicts)
    assert any("MODEL_NAME" in m and "llm.model_name" in m for m in conflicts)


@pytest.mark.unit
def test_non_packaged_settings_toml_value_beats_old_env_name(isolated, tmp_path):
    mp, _ = isolated
    packaged = Path(config.PACKAGE_ROOT, "settings.toml").read_text()
    assert 'model_name = ""' in packaged
    custom = _write(
        tmp_path / "custom" / "settings.toml", packaged.replace('model_name = ""', 'model_name = "file"', 1)
    )
    mp.setattr(config, "SETTINGS_TOML_PATH", str(custom))
    mp.setenv("MODEL_NAME", "env-model")
    with _warnings() as messages:
        config.reload_settings()
    assert config.settings.llm.model_name == "file"
    assert any("MODEL_NAME" in m and str(custom) in m for m in messages)


@pytest.mark.unit
def test_old_env_name_still_beats_shipped_files(isolated):
    mp, _ = isolated
    mp.setenv("CUGA_MAX_INGEST_WORKERS", "6")  # knowledge_settings.toml is a shipped layer
    mp.setenv("MODEL_NAME", "env-model")  # packaged settings.toml
    config.reload_settings()
    assert config.settings.knowledge.engine.max_ingest_workers == 6
    assert config.settings.llm.model_name == "env-model"


@pytest.mark.unit
def test_cuga_load_policies_is_not_an_alias(isolated):
    mp, _ = isolated
    mp.setenv("CUGA_LOAD_POLICIES", "false")
    config.reload_settings()
    assert "CUGA_LOAD_POLICIES" not in config_aliases.SETTING_ALIASES
    assert config.settings.policy.auto_load_policies is True


# --- single-key loads -------------------------------------------------------


@pytest.mark.unit
def test_single_key_load_does_not_flag_resolved_secret(isolated):
    mp, _ = isolated
    mp.setenv("STORAGE_EMBEDDING_API_KEY", "sk-abcdefghijklmnopqrstuv")
    mp.setenv("CUGA_SSL_CA_BUNDLE", "/certs/ca.pem")
    config.reload_settings()
    assert config.settings.storage.embedding.api_key == "sk-abcdefghijklmnopqrstuv"
    # Top-level keys only: a nested fresh get (``get("a.b.c", fresh=True)``) makes Dynaconf
    # unset and remember the inner key names ("B", "C") as deleted for the whole process.
    assert config.settings.get("server", fresh=True).host == "127.0.0.1"
    assert config.settings.get("storage", fresh=True).embedding.api_key == "sk-abcdefghijklmnopqrstuv"
    assert config.settings.storage.embedding.api_key == "sk-abcdefghijklmnopqrstuv"
    assert config.settings.connections.ssl_ca_bundle == "/certs/ca.pem"
    assert {"CUGA_SSL_CA_BUNDLE", "STORAGE_EMBEDDING_API_KEY"} <= set(config.referenced_env_names())


# --- item-4 keys ------------------------------------------------------------

_NEW_KEYS = [
    "llm.model_file",
    "llm.model_name",
    "llm.reasoning_effort",
    "connections.disable_ssl",
    "connections.ssl_ca_bundle",
    "connections.llm_http_timeout",
    "storage.embedding.provider",
    "storage.embedding.model",
    "storage.embedding.api_key",
    "storage.embedding.base_url",
    "skills.opensandbox_domain",
    "server.host",
    "service_urls.cuga_url",
    "service_urls.backend_url",
    "service_urls.api_base",
    "advanced_features.use_legacy_execution",
    "evolve.inherit_llm",
    "events.enabled",
    "final_answer.instruction_set",
    "final_answer.instructions_base_path",
]


@pytest.mark.unit
@pytest.mark.parametrize("key", _NEW_KEYS)
def test_new_key_is_in_packaged_settings_toml(key):
    node = tomllib.loads(Path(config.PACKAGE_ROOT, "settings.toml").read_text())
    for part in key.split("."):
        assert isinstance(node, dict) and part in node, key
        node = node[part]


@pytest.mark.unit
def test_alias_targets_exist_in_shipped_settings(isolated):
    config.reload_settings()
    for old, key in config_aliases.SETTING_ALIASES.items():
        assert config.settings.get(key) is not None, (old, key)


# --- who set a key: user layers that are live, set_by_operator ---------------

_WORKERS = "knowledge.engine.max_ingest_workers"


def _layer(name: str, data: dict, path: str | None = None):
    from cuga.config_layers import LoadedLayer

    return LoadedLayer(name=name, path=path or f"/{name}.toml", data=data)


def _workers(value: int) -> dict:
    return {"knowledge": {"engine": {"max_ingest_workers": value}}}


def _user(layer) -> bool:
    return layer.name in ("local", "custom_settings")


@pytest.mark.unit
def test_user_layer_overridden_by_a_later_shipped_layer_is_not_live():
    layers = [_layer("custom_settings", _workers(9)), _layer("knowledge", _workers(2))]
    assert config_refs.winning_user_layers(layers, _WORKERS, _user) == []
    assert not config_refs.key_set_by_operator(_WORKERS, layers, {}, current=2, user_layer=_user)


@pytest.mark.unit
def test_user_layer_after_the_shipped_layer_is_live():
    layers = [
        _layer("custom_settings", _workers(9)),
        _layer("knowledge", _workers(2)),
        _layer("local", _workers(4)),
    ]
    assert config_refs.winning_user_layers(layers, _WORKERS, _user) == ["/local.toml"]
    assert config_refs.key_set_by_operator(_WORKERS, layers, {}, current=4, user_layer=_user)


@pytest.mark.unit
def test_user_layers_with_no_shipped_value_are_all_live():
    layers = [_layer("custom_settings", _workers(9)), _layer("model", {}), _layer("local", _workers(4))]
    assert config_refs.winning_user_layers(layers, _WORKERS, _user) == [
        "/custom_settings.toml",
        "/local.toml",
    ]


@pytest.mark.unit
def test_shipped_value_only_is_not_set_by_operator():
    layers = [_layer("settings", {}), _layer("knowledge", _workers(2))]
    assert not config_refs.key_set_by_operator(_WORKERS, layers, {}, current=2, user_layer=_user)
    assert config_refs.key_set_by_operator(
        _WORKERS, layers, {"DYNACONF_KNOWLEDGE__ENGINE__MAX_INGEST_WORKERS": "2"}, current=2
    )
    assert config_refs.key_set_by_operator(_WORKERS, layers, {"CUGA_MAX_INGEST_WORKERS": "3"}, current=2)


@pytest.mark.unit
def test_old_env_name_applies_when_a_shipped_layer_overrides_the_user_settings_toml(isolated, tmp_path):
    # A non-packaged settings.toml is a user layer, but knowledge_settings.toml loads after it and
    # sets the same key. The file value is not live, so it must not suppress the old env name.
    mp, _ = isolated
    packaged = Path(config.PACKAGE_ROOT, "settings.toml").read_text()
    custom = _write(
        tmp_path / "custom" / "settings.toml", packaged + "\n[knowledge.engine]\nmax_ingest_workers = 9\n"
    )
    mp.setattr(config, "SETTINGS_TOML_PATH", str(custom))
    mp.setenv("CUGA_MAX_INGEST_WORKERS", "6")
    with _warnings() as messages:
        config.reload_settings()
    assert config.settings.knowledge.engine.max_ingest_workers == 6
    assert not any(str(custom) in m and "CUGA_MAX_INGEST_WORKERS" in m for m in messages)
    assert config_refs.set_by_operator(_WORKERS)


@pytest.mark.unit
def test_set_by_operator_on_live_settings(isolated):
    mp, work = isolated
    config.reload_settings()
    assert not config_refs.set_by_operator("supervisor.config_path")
    mp.setenv("DYNACONF_SUPERVISOR__CONFIG_PATH", "/rosters/a.yaml")
    assert config_refs.set_by_operator("supervisor.config_path")
    mp.delenv("DYNACONF_SUPERVISOR__CONFIG_PATH")
    _write(work / "settings.local.toml", '[supervisor]\nconfig_path = "/rosters/b.yaml"\n')
    config.reload_settings()
    assert config_refs.set_by_operator("supervisor.config_path")


# --- removed env names ------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("old", sorted(config_aliases.REMOVED_ENV_NAMES))
def test_removed_env_name_warns_once_and_is_ignored(isolated, old):
    mp, _ = isolated
    config.reload_settings()
    before = config.settings.as_dict()
    mp.setenv(old, "true")
    with _warnings() as messages:
        config.reload_settings()
        config.reload_settings()
    hits = [m for m in messages if old in m and "removed and ignored" in m]
    assert len(hits) == 1
    assert config_aliases.REMOVED_ENV_NAMES[old] in hits[0]
    if old in {"CUGA_POLICIES_CONTENT", "CUGA_LOAD_POLICIES"}:
        assert ".cuga" in hits[0]
    assert old not in config_aliases.SETTING_ALIASES
    assert config.settings.as_dict() == before


@pytest.mark.unit
def test_removed_internal_names_say_what_replaces_them():
    hints = config_aliases.REMOVED_ENV_NAMES
    assert "cuga start manager" in hints["CUGA_MANAGER_MODE"]
    assert "no longer used" in hints["CUGA_AGENT_NAME"]
    assert "no longer used" in hints["CUGA_AGENT_DESCRIPTION"]


@pytest.mark.unit
@pytest.mark.parametrize("name", ["INSTRUCTIONS_ANSWER__INSTRUCTIONS", "INSTRUCTIONS_PLAN__INSTRUCTIONS"])
def test_old_instructions_section_override_warns_once_and_is_ignored(isolated, name):
    mp, _ = isolated
    config.reload_settings()
    before = config.settings.as_dict()
    mp.setenv(name, "./somewhere/answer.md")
    with _warnings() as messages:
        config.reload_settings()
        config.reload_settings()
    hits = [m for m in messages if name in m and "removed and ignored" in m]
    assert len(hits) == 1
    assert "final_answer.instruction_set" in hits[0]
    assert "final_answer.instructions_base_path" in hits[0]
    assert config.settings.as_dict() == before


@pytest.mark.unit
@pytest.mark.parametrize("name", ["INSTRUCTIONS_INSTRUCTION_SET", "INSTRUCTIONS_BASE_PATH"])
def test_instructions_aliases_are_not_reported_as_removed(isolated, name):
    mp, _ = isolated
    mp.setenv(name, "custom")
    with _warnings() as messages:
        config.reload_settings()
    assert not [m for m in messages if "removed and ignored" in m]
    assert name in config_aliases.SETTING_ALIASES


@pytest.mark.unit
def test_nothing_warns_about_removed_names_when_none_is_set(isolated):
    with _warnings() as messages:
        config.reload_settings()
    assert not [m for m in messages if "removed and ignored" in m]


@pytest.mark.unit
def test_removed_env_name_pattern_matches_only_whole_section_overrides():
    (pattern,) = [p for p in config_aliases.REMOVED_ENV_PATTERNS if p.startswith("INSTRUCTIONS_")]
    assert re.fullmatch(pattern, "INSTRUCTIONS_ANSWER__INSTRUCTIONS")
    assert re.fullmatch(pattern, "INSTRUCTIONS_answer__instructions")
    for name in (
        "INSTRUCTIONS_INSTRUCTION_SET",
        "INSTRUCTIONS_BASE_PATH",
        "MY_INSTRUCTIONS_ANSWER__INSTRUCTIONS",
        "INSTRUCTIONS_ANSWER__INSTRUCTIONS_X",
        "DYNACONF_FINAL_ANSWER__INSTRUCTIONS",
    ):
        assert not re.fullmatch(pattern, name), name
