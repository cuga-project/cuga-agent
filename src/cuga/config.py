import functools
import os

# stdlib
from importlib import import_module
from pathlib import Path
from sys import platform
from urllib.parse import urlparse

# third-party imports
import dynaconf
from dotenv import find_dotenv, load_dotenv
from dynaconf import Validator
from loguru import logger

from cuga.config_layers import (
    LOCAL_SETTINGS_FILENAME,
    Layer,
    LayerState,
    find_local_settings,
    make_layered_settings,
)
from cuga.config_refs import (  # noqa: F401 - SecretLiteralError and referenced_* are public API
    SecretLiteralError,
    apply_setting_aliases,
    referenced_env_names,
    referenced_settings,
    resolve_references,
)

# Default HTTP timeout for OpenAI/Azure/OpenRouter LLM clients (seconds).
# One second above common 60s gateway limits so the client fails cleanly first.
DEFAULT_LLM_HTTP_TIMEOUT = 61
# Model file used when llm.model_file (or the deprecated AGENT_SETTING_CONFIG) is empty.
DEFAULT_MODEL_FILE = "settings.openai.toml"

# ---------------------------------------------------------------------------
# Package root & path helper (must be defined BEFORE first use)
# ---------------------------------------------------------------------------

# Get the package root from path_store
PACKAGE_ROOT = Path(os.environ.get("CUGA_PACKAGE_ROOT", Path(__file__).parent.resolve()))
DEMO_TOOLS_ROOT = (PACKAGE_ROOT / "demo_tools").resolve()
REPO_ROOT = PACKAGE_ROOT.parent.parent.resolve()
LOGGING_DIR = os.environ.get("CUGA_LOGGING_DIR", os.path.join(PACKAGE_ROOT, "./logging"))
TRAJECTORY_DATA_DIR = os.path.join(LOGGING_DIR, "trajectory_data")
TRACES_DIR = os.path.join(LOGGING_DIR, "traces")
# Databases directory (sibling to logging)
DBS_DIR = os.environ.get("CUGA_DBS_DIR", os.path.join(PACKAGE_ROOT, "./dbs"))
# Define all path variables at the top (with environment variable overrides)
ENV_FILE_PATH = os.getenv("ENV_FILE_PATH") or os.path.join(PACKAGE_ROOT, "..", "..", ".env")

# Embedding-model cache. Without this, fastembed falls back to
# ``tempfile.gettempdir()/fastembed_cache`` — on macOS that is /var/folders/...,
# which the OS periodically purges, silently deleting hundreds of MB of ONNX
# models. The next start then re-downloads them, and if that download is
# interrupted it leaves a dangling snapshot symlink that hard-fails with
# NoSuchFile on EVERY subsequent start (see _FastEmbedEmbeddings' self-heal).
# Container images already pin this via Dockerfile.ubi; this gives local
# installs the same durability.
#
# Deliberately NOT under PACKAGE_ROOT (where dbs/ and logging/ live): for a
# pip-installed CUGA that is site-packages, which is the wrong home for large
# model blobs and may be read-only.
FASTEMBED_CACHE_DIR = os.environ.get(
    "FASTEMBED_CACHE_PATH", os.path.join(os.path.expanduser("~"), ".cache", "cuga", "fastembed")
)
os.environ.setdefault("FASTEMBED_CACHE_PATH", FASTEMBED_CACHE_DIR)


# Helper function to find config files with existence check
def _find_config_file(filename: str, env_var_name: str) -> str:
    """Find config file, checking existence in getcwd first, then package root."""
    # First check environment variable
    env_path = os.getenv(env_var_name)
    if env_path and os.path.exists(env_path):
        return env_path

    # Check in current working directory
    cwd_path = os.path.join(os.getcwd(), filename)
    if os.path.exists(cwd_path):
        return cwd_path

    # Fall back to package root
    package_path = os.path.join(PACKAGE_ROOT, filename)
    return package_path  # Return even if it doesn't exist for consistency


def _resolve_settings_toml_path() -> str:
    """Path of the base ``settings.toml``.

    A ``settings.toml`` in the working directory still replaces the packaged one in
    this release (it will be merged on top of it later), so warn and point to
    ``settings.local.toml``. ``SETTINGS_TOML_PATH`` (env) is unchanged and silent.
    """
    path = _find_config_file("settings.toml", "SETTINGS_TOML_PATH")
    env_path = os.getenv("SETTINGS_TOML_PATH")
    from_env = bool(env_path) and os.path.exists(env_path)
    package_path = os.path.join(PACKAGE_ROOT, "settings.toml")
    if not from_env and os.path.abspath(path) != os.path.abspath(package_path):
        logger.warning(
            f"Using {path} from the working directory INSTEAD OF the packaged settings.toml: "
            "every packaged default it does not repeat is lost. Put only the values you want "
            f"to change in {LOCAL_SETTINGS_FILENAME} instead; it is merged on top of the packaged "
            "file. A working-directory settings.toml will be merged the same way in a later release."
        )
    return path


SETTINGS_TOML_PATH = _resolve_settings_toml_path()
CONFIGURATIONS_DIR = os.environ.get("CUGA_CONFIGURATIONS_DIR", os.path.join(PACKAGE_ROOT, "configurations"))
MODELS_DIR = os.path.join(CONFIGURATIONS_DIR, "models")
MODES_DIR = os.path.join(CONFIGURATIONS_DIR, "modes")
# from feature_flags import FeatureFlags as flags

# 1) Let users (or CI) force a path when needed
if os.getenv("ENV_FILE"):
    load_dotenv(os.getenv("ENV_FILE"), override=True)
else:
    # 2) Try to find it when working from a git clone (searches up from CWD)
    path = find_dotenv(filename=".env", usecwd=True)
    if not path:
        # 3) Try again when your code is used as an installed package
        #    (searches up from the module’s location)
        path = find_dotenv(filename=".env", usecwd=False)

    load_dotenv(path, override=False)

for key, value in os.environ.items():
    if key.startswith("WA_"):
        new_key = key[3:]
        os.environ[new_key] = value

app_mapping = {
    urlparse(os.getenv("WA_REDDIT")).netloc: "reddit",
    urlparse(os.getenv("WA_SHOPPING")).netloc: "shopping",
    urlparse(os.getenv("WA_SHOPPING_ADMIN")).netloc: "shopping_admin",
    urlparse(os.getenv("WA_GITLAB")).netloc: "gitlab",
    urlparse(os.getenv("WA_WIKIPEDIA")).netloc: "wikipedia",
    urlparse(os.getenv("WA_MAP")).netloc: "map",
    urlparse(os.getenv("WA_HOMEPAGE")).netloc: "homepage",
}


# Load your settings


def get_all_paths(config, parent_key=""):
    """
    Recursively traverse a nested dictionary and generate all paths with keys separated by dots.

    Args:
        nested_dict (dict): The nested dictionary to traverse.
        parent_key (str): The accumulated path of keys (used during recursion).

    Returns:
        list: A list of all paths as strings.
    """
    paths = []
    for key, value in config.items():
        current_path = f"{parent_key}.{key}" if parent_key else key
        if isinstance(value, dict):
            paths.extend(get_all_paths(value, current_path))
        else:
            paths.append(current_path)
    return paths


# Use PACKAGE_ROOT for all file paths to ensure they work regardless of where the app is started
validators = [
    Validator("eval_config.headless", default=False),
    Validator("features.local_sandbox", default=True),
    Validator("features.forced_apps", default=None),
    Validator("features.thoughts", default=True),
    Validator("features.code_generation", default="accurate"),
    Validator("advanced_features.registry", default=True),
    Validator("advanced_features.langfuse_tracing", default=False),
    Validator("observability.openlit", default=False),
    Validator("observability.pricing_json", default=""),
    Validator("observability.litellm_local_model_cost_map", default=True),
    Validator("advanced_features.benchmark", default="default"),
    Validator("execution.enforce_code_security", default=True),
    Validator("advanced_features.appworld_final_answer_plain", default=False),
    # No is_type_of here: strict validators raise at import time for malformed
    # DYNACONF_FINAL_ANSWER__* env values (outside the ValidationError catch
    # below). The consumers guard non-str values instead (answer_function.py).
    Validator("final_answer.instructions", default=""),
    Validator("final_answer.function", default=""),
    Validator("advanced_features.tracker_enabled", default=False),
    Validator("advanced_features.run_receipt", default=False),
    Validator("advanced_features.litellm_prompt_caching", default=False),
    Validator("advanced_features.local_sandbox", default=True),
    Validator("advanced_features.message_window_limit", default=20),
    Validator("advanced_features.max_input_length", default=50000),
    Validator("advanced_features.e2b_sandbox_mode", default="per-session"),
    Validator("advanced_features.e2b_sandbox_idle_ttl", default=600),
    Validator("advanced_features.e2b_sandbox_max_age", default=86400),
    Validator("advanced_features.e2b_sandbox_ttl_buffer", default=60),
    Validator("advanced_features.e2b_cleanup_on_create", default=True),
    Validator("advanced_features.e2b_cleanup_frequency", default=0),
    Validator("advanced_features.enable_web_search", default=False),
    Validator("advanced_features.execution_output_max_length", default=35000),
    Validator("advanced_features.reflection_context_fraction", default=0.70),
    Validator("advanced_features.pre_execute_verify_context_fraction", default=0.70),
    Validator("advanced_features.context_window_discovery", default=True),
    Validator("advanced_features.enable_shell_tool", default=False),
    Validator("advanced_features.enable_filesystem_tools", default=False),
    Validator("advanced_features.sandbox_mode", default="opensandbox"),
    Validator("advanced_features.execd_url", default=""),
    Validator("advanced_features.execd_api_key", default=""),
    Validator("advanced_features.sandbox_secret_dir", default=""),
    Validator("advanced_features.execd_verify_ssl", default=True),
    Validator("advanced_features.execd_package_index", default=""),
    Validator("advanced_features.sandbox_callback_url", default=""),
    Validator("advanced_features.execd_execution_timeout", default=120, is_type_of=int, gte=0),
    Validator("advanced_features.cuga_lite_nl_auto_continue", default=True),
    Validator("advanced_features.cuga_lite_find_tools_compact", default=False),
    Validator("advanced_features.strip_harmony_control_tokens", default="auto"),
    Validator("advanced_features.cuga_lite_warn_suspect_args", default=True),
    Validator("features.chat", default=True),
    Validator("playwright_args", default=[]),
    Validator("server_ports.registry_host", default=None),
    Validator("server_ports.apis_host", default=None),
    Validator("server_ports.demo_server_startup_max_retries", default=360),
    Validator("storage.mode", default="local"),
    Validator("storage.local_db_path", default=""),
    Validator("storage.postgres_url", default=""),
    Validator("storage.preserve_configs_on_startup", default="prod"),
    # Durable LangGraph checkpointer (issue #774). "memory" is the rollback switch.
    Validator("storage.checkpointer", default="memory", is_in=["durable", "memory"]),
    Validator("storage.checkpoint_db_path", default=""),
    Validator("storage.checkpoint_pool_min_size", default=1, gte=1),
    Validator("storage.checkpoint_pool_max_size", default=10, gte=1),
    Validator("storage.thread_lease_ttl_seconds", default=60, gte=1),
    Validator("storage.thread_lease_renew_seconds", default=20, gte=1),
    # Scheduled checkpoint retention (prod + durable only); 0 disables the sweep.
    Validator("storage.checkpoint_retention_days", default=90, gte=0),
    Validator("storage.checkpoint_prune_interval_minutes", default=60, gte=1),
    Validator("service.instance_id", default=""),
    Validator("service.tenant_id", default=""),
    Validator("secrets.mode", default="local"),
    Validator("secrets.force_env", default=False),
    Validator("secrets.db_encryption_key_env", default="CUGA_SECRET_KEY"),
    Validator("secrets.vault_addr", default=""),
    Validator("secrets.vault_token_env", default="VAULT_TOKEN"),
    Validator("secrets.vault_auth_method", default=""),
    Validator("secrets.vault_k8s_role", default=""),
    Validator("secrets.vault_k8s_mount_path", default="kubernetes"),
    Validator("secrets.vault_k8s_jwt_path", default="/var/run/secrets/kubernetes.io/serviceaccount/token"),
    Validator("secrets.vault_cacert", default=""),
    Validator("secrets.vault_skip_verify", default=False),
    Validator("secrets.vault_mount", default="secret"),
    Validator("secrets.vault_kv_version", default=""),
    Validator("secrets.vault_secret_path", default=""),
    Validator("secrets.vault_write_enabled", default=False),
    Validator("secrets.personal_keys_enabled", default=False),
    Validator("secrets.personal_keys_vault_base", default=""),
    Validator("secrets.personal_keys_cache_seconds", default=60),
    Validator("secrets.personal_keys_owner_claim", default="sub"),
    Validator("secrets.aws_region", default=""),
    Validator("auth.enabled", default=False),
    # Decision 1 / Option A: with auth off, same-machine callers may reach the secrets
    # and management APIs; remote callers may not. True keeps local/dev/demo installs
    # working on upgrade. With False and auth off, no caller can reach these APIs
    # (Decision 1 / Option B); turn on auth to use them.
    Validator("auth.allow_local_admin", default=True),
    Validator("auth.manage_roles", default=["ServiceOwner", "ServiceAdmin"]),
    Validator("auth.chat_roles", default=["ServiceOwner", "ServiceAdmin", "ServiceUser"]),
    Validator("auth.session_cookie_name", default="cuga_session"),
    Validator("auth.session_max_age", default=3600),
    Validator("auth.jwks_cache_ttl", default=3600),
    Validator("auth.require_https", default=False),
    Validator("auth.ssl_keyfile", default=""),
    Validator("auth.ssl_certfile", default=""),
    Validator("auth.oidc_skip_verify", default=False),
    Validator("auth.oidc_ca_bundle", default=""),
    Validator("auth.iam_proxy_url", default=""),
    Validator("auth.iam_proxy_skip_verify", default=False),
    Validator("auth.iam_proxy_ca_bundle", default=""),
    Validator("auth.role_token_source", default="auto"),
    Validator("mcp_gateway.skip_verify", default=False),
    Validator("mcp_gateway.ca_bundle", default=""),
    Validator("mcp_gateway.allowed_hosts", default=[]),
    Validator("skills.enabled", default=False),
    Validator("skills.root", default="cuga", is_in=["cuga", "agents", "global_agents", "global_cuga"]),
    # Phase 6: explicit execution axes — override advanced_features when set.
    # None (default) means "read from advanced_features" (full backward-compat).
    Validator("execution.python_backend", default=None),
    Validator("execution.shell_backend", default=None),
    Validator("execution.filesystem_backend", default=None),
    Validator("execution.workspace_root", default=None),
    Validator("advanced_features.builtin_tools", default=["knowledge"]),
    Validator("advanced_features.cuga_lite_bind_tools_tool_names", default=[]),
    Validator("advanced_features.cuga_lite_bind_tools_max_count", default=128),
    Validator("advanced_features.cuga_lite_bind_tools_pad_to_cap", default=False),
    # Native function-calling execution mode + step discipline (both default off).
    Validator("advanced_features.cuga_lite_execution_mode", default="codeact"),
    Validator("advanced_features.cuga_lite_step_discipline", default="off"),
    Validator("advanced_features.cuga_lite_fc_prompt_fragments", default=[]),
    # Read at prepare_node without a getattr guard; without this a settings.toml
    # missing the key raises AttributeError mid-run instead of using the default.
    Validator("advanced_features.shortlisting_tool_threshold", default=35),
    # Pluggable shortlister — see docs/design/pluggable-shortlister.md.
    # Defaults mirror shortlister/plan.py so a missing [shortlister] section is safe.
    Validator("shortlister.strategy", default="llm"),
    Validator("shortlister.fallback_strategy", default="llm"),
    Validator("shortlister.threshold", default=128, is_type_of=int),
    Validator("shortlister.top_k", default=128, is_type_of=int),
    Validator("shortlister.max_results", default=10, is_type_of=int),
    Validator("shortlister.min_score", default=0.15),
    Validator("shortlister.query_weight", default=0.7),
    Validator("shortlister.embedding_provider", default="local"),
    Validator("shortlister.embedding_model", default="BAAI/bge-small-en-v1.5"),
    # Evolve integration
    Validator("evolve.enabled", default=False),
    Validator("evolve.url", default="http://127.0.0.1:8201/sse"),
    Validator("evolve.mode", default="auto"),
    Validator("evolve.app_name", default="evolve"),
    Validator("evolve.save_on_success", default=True),
    Validator("evolve.save_on_failure", default=True),
    Validator("evolve.async_save", default=True),
    Validator("evolve.timeout", default=30.0),
    Validator("connections.llm_http_timeout", default=DEFAULT_LLM_HTTP_TIMEOUT),
    # Model choice (phase one picks the model file from llm.model_file).
    Validator("llm.model_file", default=DEFAULT_MODEL_FILE),
    Validator("llm.model_name", default=""),
    Validator("llm.reasoning_effort", default=""),
    Validator("server.host", default="127.0.0.1"),
    Validator("advanced_features.use_legacy_execution", default=False),
    Validator("evolve.inherit_llm", default=True),
    Validator("events.enabled", default=False),
    Validator("final_answer.instruction_set", default="default"),
    Validator("final_answer.instructions_base_path", default="./configurations/instructions"),
    # LiteLLM retry resilience
    Validator("llm.resilience.deadline_s", default=120, gt=0),
    Validator("llm.resilience.max_backoff_s", default=30, gt=0),
    Validator("llm.resilience.base_backoff_s", default=2, gt=0),
    # LiteLLM extended thinking (off by default)
    Validator("llm.thinking.enabled", default=False),
    Validator("llm.thinking.effort", default=""),
    Validator("llm.thinking.budget_tokens", default=0, gte=0),
    # Agent spawning
    Validator("agent_spawn.enabled", default=False),
    Validator("agent_spawn.max_spawn_depth", default=2, is_type_of=int, gt=0),
    Validator("agent_spawn.forward_sync_subagent_events", default=True),
    Validator("agent_spawn.max_task_chars", default=0, is_type_of=int, gte=0),
    Validator("agent_spawn.default_mode", default="sync", is_in=["sync", "async"]),
    Validator("agent_spawn.default_share_workspace", default=False),
    Validator(
        "advanced_features.sandbox_execution_timeout",
        default=30,
        is_type_of=int,
        gt=0,
    ),
    Validator("supervisor.enabled", default=False),
    Validator("supervisor.delegation_execution_timeout", default=300, is_type_of=int, gt=0),
    Validator("supervisor.registry_enabled", default=False),
    Validator("supervisor.sub_agent_memory_scope", default="conversation"),
]

EVAL_CONFIG_TOML_PATH = _find_config_file("eval_config.toml", "EVAL_CONFIG_TOML_PATH")

# Knowledge configuration
KNOWLEDGE_DIR = os.path.join(CONFIGURATIONS_DIR, "knowledge")
knowledge_file_path = os.path.join(KNOWLEDGE_DIR, "knowledge_settings.toml")

# ---------------------------------------------------------------------------
# Layered settings load
#
#   1. .env is copied into os.environ (above).
#   2. Phase one, to choose files:
#        settings.toml -> eval_config.toml -> settings.local.toml, then DYNACONF_* env
#   3. Phase two, the real settings:
#        settings.toml -> eval_config.toml -> model file -> mode file
#          -> knowledge_settings.toml -> settings.local.toml, then DYNACONF_* env,
#        then the POST_LOAD_STEPS.
#
# Tables merge key by key; scalar values and lists from a later file replace earlier
# ones (cuga.config_layers). The files are re-read on every settings.reload().
# The .env file is no longer passed to Dynaconf as a settings file: Dynaconf treated
# the extension-less path as a Python module name and never loaded anything from it.
# ---------------------------------------------------------------------------


def _local_settings_layer(log: bool = False) -> Layer:
    path = find_local_settings()
    if log and path is not None:
        logger.info(f"Loaded local settings from {path}")
    return Layer("local", path)


def _phase_one_layers() -> list[Layer]:
    return [
        Layer("settings", SETTINGS_TOML_PATH),
        Layer("eval_config", EVAL_CONFIG_TOML_PATH),
        _local_settings_layer(),
    ]


def _is_user_layer(layer) -> bool:
    """settings.local.toml, or a settings.toml that is not the packaged one (cwd / SETTINGS_TOML_PATH)."""
    if layer.name == "local":
        return True
    packaged = os.path.join(PACKAGE_ROOT, "settings.toml")
    return layer.name == "settings" and os.path.abspath(layer.path) != os.path.abspath(packaged)


# A value the user set in a file wins over a deprecated env name (see config_refs.apply_setting_aliases).
_apply_setting_aliases = functools.partial(apply_setting_aliases, user_layer=_is_user_layer)

base_settings, _phase_one_state = make_layered_settings(
    _phase_one_layers,
    # Deprecated env names apply in phase one too, so AGENT_SETTING_CONFIG still picks the model file.
    # Quietly: phase one does not see the later files, so phase two logs the warnings.
    post_load=[functools.partial(_apply_setting_aliases, quiet=True)],
    root_path=PACKAGE_ROOT,
    validators=validators,
)
logger.info("Running cuga in *{}* mode".format(base_settings.features.cuga_mode))
if base_settings.advanced_features.tracker_enabled:
    logger.info("✅ tracker enabled - logs and trajectory data will be saved")
else:
    logger.warning("tracker disabled - logs and trajectory data will not be saved")


def _clean_model_file_name(raw) -> str:
    # Remove inline comments (everything after #) and strip quotes/whitespace (Windows users
    # sometimes include quotes). Fall back to the default when empty (e.g. a missing CI secret).
    llm_file = str(raw or "").split('#')[0].strip().strip('"').strip("'").strip()
    return llm_file or DEFAULT_MODEL_FILE


def _select_phase_two_files() -> tuple[str, str, str]:
    """Choose the model and mode files from phase one. Returns (model name, model path, mode path).

    The model file is ``llm.model_file`` from the merged phase-one settings: settings.toml,
    settings.local.toml, ``DYNACONF_LLM__MODEL_FILE`` and the deprecated ``AGENT_SETTING_CONFIG``.
    """
    llm_file = _clean_model_file_name(base_settings.get("llm.model_file", DEFAULT_MODEL_FILE))
    logger.info("loaded llm settings *{}*".format(llm_file))

    # Resolve absolute config file paths
    model_path = os.path.join(MODELS_DIR, llm_file)
    mode_path = os.path.join(MODES_DIR, f"{base_settings.features.cuga_mode}.toml")

    logger.info(f"Models config path: {model_path}")
    logger.info(f"Mode config path:   {mode_path}")

    # Fail fast with clear error if files are missing (helps especially on Windows)
    if os.getenv("CUGA_STRICT_CONFIG", "1") == "1":
        if not os.path.isfile(model_path):
            raise FileNotFoundError(
                "Could not find models configuration file: "
                f"{model_path}. Check llm.model_file (or the deprecated AGENT_SETTING_CONFIG); "
                "if you are on Windows and set it in CMD, do not include surrounding quotes."
            )
        if not os.path.isfile(mode_path):
            raise FileNotFoundError(f"Could not find mode configuration file: {mode_path}.")
    return llm_file, model_path, mode_path


default_llm, models_file_path, modes_file_path = _select_phase_two_files()


def _phase_two_layers() -> list[Layer]:
    return [
        Layer("settings", SETTINGS_TOML_PATH),
        Layer("eval_config", EVAL_CONFIG_TOML_PATH),
        Layer("model", models_file_path),
        Layer("mode", modes_file_path),
        Layer("knowledge", knowledge_file_path),
        _local_settings_layer(log=True),
    ]


def _warn_unused_local_siblings() -> None:
    """Dynaconf used to load ``<file>.local.toml`` next to each settings file; CUGA no longer does."""
    chosen = find_local_settings()
    for layer in _phase_two_layers()[:-1]:
        if not layer.path:
            continue
        stem, ext = os.path.splitext(os.fspath(layer.path))
        sibling = f"{stem}.local{ext}"
        if os.path.isfile(sibling) and (chosen is None or os.path.abspath(sibling) != str(chosen)):
            logger.warning(
                f"{sibling} is no longer loaded. Move its values to {LOCAL_SETTINGS_FILENAME} in the "
                "current folder or the git repository root, or point CUGA_LOCAL_SETTINGS at it."
            )


def _apply_sandbox_platform_fallback(obj) -> None:
    """sandbox_mode="native" requires macOS (sandbox-exec); fall back to "local" elsewhere.

    Runs after the env vars, so it sees the final value from every layer including an
    explicit DYNACONF_ADVANCED_FEATURES__SANDBOX_MODE. Any non-"native" value is kept.
    """
    advanced = obj.get("advanced_features")
    configured = advanced.get("sandbox_mode", "opensandbox") if advanced else "opensandbox"
    if configured == "native" and platform != "darwin":
        logger.info(
            f"sandbox_mode='native' requires macOS; current platform is {platform!r}. "
            "Falling back to sandbox_mode='local'."
        )
        obj.set("advanced_features.sandbox_mode", "local")


# Steps run after every phase-two load (startup and reload), once the DYNACONF_* env
# vars are applied. Each receives the Dynaconf Settings object and may set values on it.
# Order: deprecated env names first, so references and checks see their values.
POST_LOAD_STEPS = [_apply_setting_aliases, _apply_sandbox_platform_fallback, resolve_references]

settings, _phase_two_state = make_layered_settings(
    _phase_two_layers,
    post_load=POST_LOAD_STEPS,
    root_path=PACKAGE_ROOT,
    validators=validators,
)


def settings_layers() -> list:
    """The files merged by the last phase-two load, in order (name, path, data)."""
    return list(_phase_two_state.loaded)


def phase_one_state() -> LayerState:
    """Phase-one loader state; ``.merged`` holds the merged file data (before env vars)."""
    return _phase_one_state


# The per-model enable_format validators added by _register_model_validators(). reload_settings()
# registers them again, and Dynaconf's own duplicate check does not catch a repeat (validate_all()
# fills in a validator's envs, so an equal new one compares unequal), so the old ones are removed first.
_model_validators: list[Validator] = []


def _unregister_model_validators() -> None:
    if not _model_validators:
        return
    registered = {id(v) for v in _model_validators}
    settings.validators[:] = [v for v in settings.validators if id(v) not in registered]
    _model_validators.clear()


def _register_model_validators() -> None:
    # Add default enable format in each model configuration
    _unregister_model_validators()
    paths = get_all_paths(settings, "")
    platform_paths = [k for k in paths if "model.platform" in k]
    for k in platform_paths:
        validator = Validator(
            k.lower().replace("platform", "enable_format"),
            default=True
            if "watsonx" in getattr(settings, k.lower())
            or "rits" in getattr(settings, k.lower())
            or "groq" in getattr(settings, k.lower())
            else False,
        )
        settings.validators.register(validator)
        _model_validators.append(validator)


def _validate_settings() -> None:
    _register_model_validators()
    # raises after all possible errors are evaluated
    try:
        settings.validators.validate_all()
    except dynaconf.ValidationError as e:
        accumulative_errors = e.details
        logger.warning(accumulative_errors)

    # Fail fast on misspelled [llm.request_params.<profile>] sections or malformed drop specs.
    validate_llm_request_params(settings)


from cuga.backend.llm.request_params import validate_llm_request_params  # noqa: E402


_warn_unused_local_siblings()
_validate_settings()


def apply_litellm_local_model_cost_map(enabled: bool) -> None:
    """
    Bridge Dynaconf observability.litellm_local_model_cost_map to LiteLLM's native env.

    LiteLLM only treats LITELLM_LOCAL_MODEL_COST_MAP as local when its value.lower()
    == "true". Settings win over any pre-existing native env value.
    Override via DYNACONF_OBSERVABILITY__LITELLM_LOCAL_MODEL_COST_MAP.
    """
    if enabled:
        os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    else:
        os.environ.pop("LITELLM_LOCAL_MODEL_COST_MAP", None)


def _apply_cost_map_setting() -> None:
    try:
        apply_litellm_local_model_cost_map(
            bool(getattr(getattr(settings, "observability", None), "litellm_local_model_cost_map", True))
        )
    except Exception:
        pass


# Apply at config load so `import litellm` later sees the offline flag.
_apply_cost_map_setting()


def reload_settings() -> None:
    """Re-run the whole layered load: phase one, file choice, phase two and validators.

    ``settings.reload()`` keeps working and re-reads the same model and mode files
    (re-discovering ``settings.local.toml``); this function also re-chooses them
    from phase one and re-applies validator defaults.
    """
    global default_llm, models_file_path, modes_file_path
    base_settings.reload()
    try:
        base_settings.validators.validate_all()
    except dynaconf.ValidationError as e:
        logger.warning(e.details)
    default_llm, models_file_path, modes_file_path = _select_phase_two_files()
    # Drop the per-model validators of the previous load before the first validate_all() below:
    # their defaults were chosen for the old platforms. _validate_settings() registers new ones.
    _unregister_model_validators()
    settings.reload()
    # Re-apply validator defaults before reading model paths: settings.reload() does not
    # run validators, and Dynaconf's dotted lookups misbehave while some tables are missing.
    try:
        settings.validators.validate_all()
    except dynaconf.ValidationError:
        pass
    _validate_settings()
    _apply_cost_map_setting()


def get_class(class_path):
    """Dynamically import and return a class by its full path."""
    module_name, class_name = class_path.rsplit(".", 1)
    module = import_module(module_name)
    return getattr(module, class_name)


# `envvar_prefix` = export envvars with `export DYNACONF_FOO=bar`.
# `settings_files` = Load these files in the order.
def get_user_data_path():
    if platform == "darwin":  # macOS
        return os.path.expanduser(os.getenv("MAC_USER_DATA_PATH", ""))
    elif platform == "win32":  # Windows
        return os.getenv("WINDOWS_USER_DATA_PATH", "")
    elif platform.startswith("linux"):  # Linux/Unix systems
        return os.path.expanduser(os.getenv("LINUX_USER_DATA_PATH", ""))
    else:
        raise Exception("Unsupported OS")


def get_app_name_from_url(curr_url):
    if not curr_url:
        return "N/A"
    parsed_url = urlparse(curr_url)
    host_with_port = f"{parsed_url.hostname}:{parsed_url.port}"
    return app_mapping.get(host_with_port, parsed_url.hostname)


def get_service_instance_id() -> str:
    """Service instance ID for multi-tenant/prod DB scoping. Set via DYNACONF_SERVICE__INSTANCE_ID."""
    val = os.environ.get("DYNACONF_SERVICE__INSTANCE_ID")
    if val is not None:
        return str(val)
    return str(getattr(getattr(settings, "service", None), "instance_id", "") or "")


def get_tenant_id() -> str:
    """Tenant ID for multi-tenant SaaS DB scoping. Set via DYNACONF_SERVICE__TENANT_ID."""
    val = os.environ.get("DYNACONF_SERVICE__TENANT_ID")
    if val is not None:
        return str(val)
    return str(getattr(getattr(settings, "service", None), "tenant_id", "") or "")


def resolved_benchmark() -> str:
    """Benchmark profile (e.g. ``appworld``, ``default``).

    Prefer ``DYNACONF_ADVANCED_FEATURES__BENCHMARK`` from the process environment so
    values set in the shell or via ``os.environ`` after ``cuga.config`` is imported
    still apply; then fall back to :attr:`settings.advanced_features.benchmark`.
    """
    val = os.environ.get("DYNACONF_ADVANCED_FEATURES__BENCHMARK")
    if val is not None and str(val).strip():
        return str(val).strip()
    return str(getattr(getattr(settings, "advanced_features", None), "benchmark", None) or "default")


if __name__ == "__main__":
    print(settings.features.cuga_mode)
