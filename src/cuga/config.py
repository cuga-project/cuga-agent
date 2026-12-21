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
from cuga.config_refs import (  # noqa: F401 - referenced_* are public API
    env_reference_name,
    referenced_env_names,
    referenced_settings,
    resolve_references,
    stop_on_removed_isolation_settings,
    _warn_once,
    warn_removed_env_names,
    warn_removed_settings,
)

# Default HTTP timeout for OpenAI/Azure/OpenRouter LLM clients (seconds).
# One second above common 60s gateway limits so the client fails cleanly first.
DEFAULT_LLM_HTTP_TIMEOUT = 61
# Used when llm.model_file is empty.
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
    """Path of the base ``settings.toml``; warns when a working-directory copy replaces the packaged one."""
    path = _find_config_file("settings.toml", "SETTINGS_TOML_PATH")
    env_path = os.getenv("SETTINGS_TOML_PATH")
    from_env = bool(env_path) and os.path.exists(env_path)
    package_path = os.path.join(PACKAGE_ROOT, "settings.toml")
    if not from_env and os.path.abspath(path) != os.path.abspath(package_path):
        logger.warning(
            f"Using {path} from the working directory INSTEAD OF the packaged settings.toml: "
            "every packaged default it does not repeat is lost. Put only the values you want "
            f"to change in {LOCAL_SETTINGS_FILENAME} instead; it is merged on top of the packaged file."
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


def _one_of(*allowed: str, case_insensitive: bool = False, empty: bool = False):
    """A Validator condition: a string in ``allowed``; "" too when ``empty`` (the readers treat it as unset)."""
    choices = frozenset(a.lower() for a in allowed) if case_insensitive else frozenset(allowed)

    def condition(value) -> bool:
        if not isinstance(value, str):
            return False
        text = value.strip().lower() if case_insensitive else value
        return (empty and text == "") or text in choices

    return condition


def _one_of_message(key: str, *allowed: str) -> str:
    return f"{key} must be one of {', '.join(allowed)} but it is {{value!r}}"


_TRACING_MODES = ("off", "openlit", "langfuse")
_SECRETS_MODES = ("env", "local", "vault")
_SANDBOXES = ("native", "local", "opensandbox", "e2b", "execd")
_SHELL_BACKENDS = ("none", "sandbox", *_SANDBOXES)
_PYTHON_BACKENDS = ("local", "e2b", "execd")
_FILESYSTEM_BACKENDS = ("host", "sandbox_remote", "sandbox_execd", "none")
_E2B_LIFECYCLES = ("per-session", "single", "per-call")
# harmony_handling_enabled() reads true/false as booleans and these strings case-insensitively.
_HARMONY_MODES = ("auto", "true", "false", "on", "off", "yes", "no", "1", "0")
_MEMORY_SCOPES = ("conversation", "call")
_ADVANCED_MODES = ("api", "web", "hybrid")


def _bool_or_01(value) -> bool:
    # Dynaconf parses a DYNACONF_ value of 1 or 0 to an int.
    return isinstance(value, bool) or (isinstance(value, int) and value in (0, 1))


def _harmony_mode(value) -> bool:
    # harmony.py reads str(value), so the ints 1 and 0 work like "1" and "0".
    return _bool_or_01(value) or _one_of(*_HARMONY_MODES, case_insensitive=True)(value)


# Use PACKAGE_ROOT for all file paths to ensure they work regardless of where the app is started
validators = [
    Validator("eval_config.headless", default=False),
    Validator("features.local_sandbox", default=True),
    Validator("features.forced_apps", default=None),
    Validator("features.thoughts", default=True),
    Validator("features.code_generation", default="accurate"),
    Validator("advanced_features.registry", default=True),
    # Readers compare it exactly (settings.advanced_features.mode == "api").
    Validator("advanced_features.mode", default="api", is_in=list(_ADVANCED_MODES)),
    # One tracing backend at a time: off, openlit (OpenTelemetry/OTLP) or langfuse (LangChain callback).
    Validator(
        "observability.tracing",
        default="off",
        is_in=list(_TRACING_MODES),
        messages={"operations": _one_of_message("observability.tracing", *_TRACING_MODES)},
    ),
    Validator("observability.pricing_json", default=""),
    Validator("llm.litellm_local_model_cost_map", default=True),
    Validator(
        "browser.start_url",
        default="https://opensource-demo.orangehrmlive.com/web/index.php/auth/login",
    ),
    Validator("browser.use_vision", default=True),
    Validator("browser.use_extension", default=False),
    Validator("workspace.cuga_folder", default=".cuga"),
    Validator("evaluation.benchmark", default="default"),
    Validator("execution.enforce_code_security", default=True),
    Validator("evaluation.appworld_final_answer_plain", default=True),
    # No is_type_of here: strict validators raise at import time for malformed
    # DYNACONF_FINAL_ANSWER__* env values (outside the ValidationError catch
    # below). The consumers guard non-str values instead (answer_function.py).
    Validator("final_answer.instructions", default=""),
    Validator("final_answer.function", default=""),
    Validator("advanced_features.tracker_enabled", default=False),
    Validator("advanced_features.run_receipt", default=False),
    Validator("advanced_features.litellm_prompt_caching", default=False),
    # Defaults match the shipped values.
    Validator("advanced_features.message_window_limit", default=500),
    Validator("advanced_features.max_input_length", default=20000),
    Validator("advanced_features.enable_web_search", default=False),
    Validator("advanced_features.execution_output_max_length", default=70000),
    Validator("advanced_features.context_window_discovery", default=True),
    Validator("advanced_features.enable_filesystem_tools", default=False),
    # Where code, shell, filesystem tools and the workspace run; defaults match the shipped values.
    # Case-insensitive like the resolver; "" means native. A typo used to fall back to native silently.
    Validator(
        "execution.sandbox",
        default="native",
        condition=_one_of(*_SANDBOXES, case_insensitive=True, empty=True),
        messages={"condition": _one_of_message("execution.sandbox", *_SANDBOXES)},
    ),
    Validator("execution.sandbox_timeout", default=30, is_type_of=int, gt=0),
    Validator("execution.execd.url", default=""),
    Validator("execution.execd.api_key", default=""),
    Validator("execution.execd.secret_dir", default=""),
    Validator("execution.execd.verify_ssl", default=True),
    Validator("execution.execd.package_index", default=""),
    Validator("execution.execd.callback_url", default=""),
    Validator("execution.execd.execution_timeout", default=120, is_type_of=int, gte=0),
    Validator("execution.e2b.lifecycle", default="per-session", is_in=list(_E2B_LIFECYCLES)),
    Validator("execution.e2b.idle_ttl", default=600),
    Validator("execution.e2b.max_age", default=86400),
    Validator("execution.e2b.ttl_buffer", default=60),
    Validator("execution.opensandbox.image", default="opensandbox/code-interpreter:v1.0.2"),
    Validator("execution.opensandbox.entrypoint", default="/opt/opensandbox/code-interpreter.sh"),
    # cast=str: Dynaconf parses a nested "3.11" default to a float. An env value parses to a
    # float too, and cast=str then gives "3.1" for 3.10, so quote it:
    # DYNACONF_EXECUTION__OPENSANDBOX__PYTHON_VERSION='"3.10"'.
    Validator("execution.opensandbox.python_version", default="3.11", cast=str),
    Validator("execution.opensandbox.timeout_seconds", default=600),
    Validator("cuga_lite.nl_auto_continue", default=False),
    Validator("cuga_lite.max_steps", default=70),
    Validator("cuga_lite.force_autonomous_mode", default=False),
    Validator("cuga_lite.find_tools_compact", default=False),
    # Readers use settings.tool_calls directly, so the table must exist even when a
    # custom settings.toml has no [tool_calls]. Defaults match the shipped values.
    Validator("tool_calls.timeout", default=30),
    Validator("tool_calls.max_per_run", default=256),
    Validator("tool_calls.max_per_block", default=100),
    Validator("tool_calls.max_per_thread", default=2000),
    Validator("tool_calls.rejected_escalate_after", default=1),
    Validator("tool_calls.rejected_block_after", default=2),
    Validator("tool_calls.pagination_audit", default=True),
    # Readers use settings.reflection directly; defaults match the shipped values.
    Validator("reflection.enabled", default=False),
    Validator("reflection.verify", default=False),
    Validator("reflection.verify_timeout", default=60),
    Validator("reflection.context_fraction", default=0.70),
    Validator("reflection.verify_context_fraction", default=0.70),
    Validator(
        "advanced_features.strip_harmony_control_tokens",
        default="auto",
        condition=_harmony_mode,
        messages={
            "condition": _one_of_message("advanced_features.strip_harmony_control_tokens", *_HARMONY_MODES)
        },
    ),
    Validator("features.chat", default=True),
    Validator("playwright_args", default=[]),
    Validator("server_ports.registry_host", default=None),
    Validator("server_ports.apis_host", default=None),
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
    # env: env vars only (the shipped default); local: Vault, AWS, DB, then env; vault: Vault, then env.
    Validator(
        "secrets.mode",
        default="env",
        is_in=list(_SECRETS_MODES),
        messages={"operations": _one_of_message("secrets.mode", *_SECRETS_MODES)},
    ),
    Validator("secrets.vault_addr", default=""),
    Validator("secrets.vault_auth_method", default=""),
    Validator("secrets.vault_k8s_role", default=""),
    Validator("secrets.vault_k8s_mount_path", default="kubernetes"),
    Validator("secrets.vault_k8s_jwt_path", default="/var/run/secrets/kubernetes.io/serviceaccount/token"),
    Validator("secrets.vault_cacert", default=""),
    Validator("secrets.vault_skip_verify", default=False),
    Validator("secrets.vault_mount", default="secret"),
    Validator("secrets.vault_kv_version", default=""),
    Validator("secrets.vault_secret_path", default=""),
    Validator("secrets.personal_keys_enabled", default=False),
    Validator("secrets.personal_keys_vault_base", default=""),
    Validator("secrets.personal_keys_cache_seconds", default=60),
    Validator("secrets.personal_keys_owner_claim", default="sub"),
    Validator("secrets.aws_region", default=""),
    # References: resolved from the named env var at load (None when it is unset).
    Validator("secrets.db_encryption_key", default="env://CUGA_SECRET_KEY"),
    Validator("secrets.vault_token", default="env://VAULT_TOKEN"),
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
    # Explicit execution axes, read case-insensitively like the router; "" (shipped) means unset.
    # python_backend "": local, or execd when execution.sandbox = "execd".
    # shell_backend "none" (shipped) means no shell tools; "sandbox" follows execution.sandbox.
    Validator(
        "execution.python_backend",
        default="",
        condition=_one_of(*_PYTHON_BACKENDS, case_insensitive=True, empty=True),
        messages={"condition": _one_of_message("execution.python_backend", *_PYTHON_BACKENDS)},
    ),
    Validator(
        "execution.shell_backend",
        default="none",
        condition=_one_of(*_SHELL_BACKENDS, case_insensitive=True, empty=True),
        messages={"condition": _one_of_message("execution.shell_backend", *_SHELL_BACKENDS)},
    ),
    Validator(
        "execution.filesystem_backend",
        default="",
        condition=_one_of(*_FILESYSTEM_BACKENDS, case_insensitive=True, empty=True),
        messages={"condition": _one_of_message("execution.filesystem_backend", *_FILESYSTEM_BACKENDS)},
    ),
    Validator("execution.workspace_root", default=""),
    Validator("advanced_features.builtin_tools", default=["knowledge"]),
    Validator("cuga_lite.bind_tools.tool_names", default=[]),
    Validator("cuga_lite.bind_tools.max_count", default=128),
    Validator("cuga_lite.bind_tools.pad_to_cap", default=False),
    # Native function-calling execution mode + step discipline (both default off).
    Validator("cuga_lite.execution_mode", default="codeact"),
    Validator("cuga_lite.step_discipline", default="off"),
    Validator("cuga_lite.fc_prompt_fragments", default=[]),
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
    Validator("evolve.enabled", default=True),
    Validator("evolve.url", default="http://127.0.0.1:8201/sse"),
    Validator("evolve.mode", default="auto"),
    Validator("evolve.app_name", default="evolve"),
    Validator("evolve.save_on_success", default=True),
    Validator("evolve.save_on_failure", default=True),
    Validator("evolve.async_save", default=True),
    Validator("evolve.timeout", default=30.0),
    Validator("connections.llm_http_timeout", default=DEFAULT_LLM_HTTP_TIMEOUT),
    Validator("llm.model_file", default=DEFAULT_MODEL_FILE),
    Validator("llm.model_name", default=""),
    Validator("server.host", default="127.0.0.1"),
    Validator("server.ssl_keyfile", default="env://SSL_KEYFILE"),
    Validator("server.ssl_certfile", default="env://SSL_CERTFILE"),
    Validator("advanced_features.use_legacy_execution", default=False),
    Validator("evolve.inherit_llm", default=True),
    Validator("events.enabled", default=False),
    Validator("final_answer.instructions_file", default=""),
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
    Validator("supervisor.enabled", default=False),
    Validator("supervisor.delegation_execution_timeout", default=300, is_type_of=int, gt=0),
    Validator("supervisor.registry_enabled", default=False),
    Validator("supervisor.roster_path", default=""),
    # normalize_memory_scope() lowercases it; "" means conversation.
    Validator(
        "supervisor.sub_agent_memory_scope",
        default="conversation",
        condition=_one_of(*_MEMORY_SCOPES, case_insensitive=True, empty=True),
        messages={"condition": _one_of_message("supervisor.sub_agent_memory_scope", *_MEMORY_SCOPES)},
    ),
    Validator(
        "supervisor.pass_variables_a2a",
        default=False,
        condition=_bool_or_01,
        messages={"condition": "supervisor.pass_variables_a2a must be true or false but it is {value!r}"},
    ),
]

EVAL_CONFIG_TOML_PATH = _find_config_file("eval_config.toml", "EVAL_CONFIG_TOML_PATH")

# Knowledge configuration
KNOWLEDGE_DIR = os.path.join(CONFIGURATIONS_DIR, "knowledge")
knowledge_file_path = os.path.join(KNOWLEDGE_DIR, "knowledge_settings.toml")

# Layered load: phase one (settings, eval_config, local) picks the model and mode files;
# phase two merges settings, eval_config, model, mode, knowledge, local, then DYNACONF_* env.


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
    """settings.local.toml, or a settings.toml that is not the packaged one."""
    if layer.name == "local":
        return True
    packaged = os.path.join(PACKAGE_ROOT, "settings.toml")
    return layer.name == "settings" and os.path.abspath(layer.path) != os.path.abspath(packaged)


base_settings, _phase_one_state = make_layered_settings(
    _phase_one_layers,
    root_path=PACKAGE_ROOT,
    validators=validators,
)
logger.info("Running cuga in *{}* mode".format(base_settings.features.cuga_mode))
if base_settings.advanced_features.tracker_enabled:
    logger.info("✅ tracker enabled - logs and trajectory data will be saved")
else:
    logger.warning("tracker disabled - logs and trajectory data will not be saved")


def _clean_model_file_name(raw) -> str:
    # Empty means a missing CI secret.
    return str(raw or "").strip() or DEFAULT_MODEL_FILE


def _select_phase_two_files() -> tuple[str, str, str]:
    """Choose the model and mode files from phase one. Returns (model name, model path, mode path)."""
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
                f"{model_path}. Check llm.model_file (DYNACONF_LLM__MODEL_FILE); "
                "if you are on Windows and set it in CMD, do not include surrounding quotes."
            )
        if not os.path.isfile(mode_path):
            raise FileNotFoundError(f"Could not find mode configuration file: {mode_path}.")
    return llm_file, model_path, mode_path


default_llm, models_file_path, modes_file_path = _select_phase_two_files()


def _phase_two_layers(log: bool = True) -> list[Layer]:
    return [
        Layer("settings", SETTINGS_TOML_PATH),
        Layer("eval_config", EVAL_CONFIG_TOML_PATH),
        Layer("model", models_file_path),
        Layer("mode", modes_file_path),
        Layer("knowledge", knowledge_file_path),
        _local_settings_layer(log=log),
    ]


def _warn_unused_local_siblings() -> None:
    """Dynaconf used to load ``<file>.local.toml`` next to each settings file; CUGA no longer does."""
    chosen = find_local_settings()
    for layer in _phase_two_layers(log=False)[:-1]:
        if not layer.path:
            continue
        stem, ext = os.path.splitext(os.fspath(layer.path))
        sibling = f"{stem}.local{ext}"
        if os.path.isfile(sibling) and (chosen is None or os.path.abspath(sibling) != str(chosen)):
            logger.warning(
                f"{sibling} is no longer loaded. Move its values to {LOCAL_SETTINGS_FILENAME} in the "
                "current folder, or point CUGA_LOCAL_SETTINGS at it."
            )


def normalized_sandbox(value: object) -> str:
    """``execution.sandbox`` as ExecutionRouter reads it: stripped, lower case, unset or ``""`` = ``"native"``."""
    return (str(value).strip() if value is not None else "").lower() or "native"


def _apply_sandbox_platform_fallback(obj) -> None:
    """execution.sandbox="native" requires macOS (sandbox-exec); fall back to "local" elsewhere."""
    execution = obj.get("execution")
    configured = normalized_sandbox(execution.get("sandbox") if execution else None)
    if configured == "native" and platform != "darwin":
        logger.info(
            f"execution.sandbox='native' requires macOS; current platform is {platform!r}. "
            "Falling back to execution.sandbox='local'."
        )
        obj.set("execution.sandbox", "local")


_SECRETS_MODE_SOURCES = {
    "local": "Vault and AWS (when configured), the DB secrets store, then env vars",
    "vault": "Vault, then env vars",
}
_logged_secrets_mode: list[str] = []  # the mode seen by the last load


def _log_secrets_mode(obj) -> None:
    """Log the mode when ``secrets.mode`` is not ``env``; a settings file or env var may set it."""
    secrets = obj.get("secrets")
    mode = str((secrets.get("mode") if secrets else None) or "env").strip().lower()
    if _logged_secrets_mode[-1:] == [mode]:
        return  # reloads log again only when the mode changes
    _logged_secrets_mode[:] = [mode]
    source = _SECRETS_MODE_SOURCES.get(mode)
    if source is None:
        return
    logger.info(
        f"secrets.mode = {mode!r}: secrets are resolved from {source}. Set secrets.mode = 'env' for env vars only."
    )


POST_LOAD_STEPS = [
    warn_removed_env_names,
    functools.partial(warn_removed_settings, user_layer=_is_user_layer),
    functools.partial(stop_on_removed_isolation_settings, user_layer=_is_user_layer),
    _apply_sandbox_platform_fallback,
    resolve_references,
    _log_secrets_mode,
]

settings, _phase_two_state = make_layered_settings(
    _phase_two_layers,
    post_load=POST_LOAD_STEPS,
    root_path=PACKAGE_ROOT,
    validators=validators,
)


def settings_layers() -> list:
    """The files merged by the last phase-two load, in order."""
    return list(_phase_two_state.loaded)


def phase_one_state() -> LayerState:
    """Phase-one loader state; ``.merged`` holds the merged file data (before env vars)."""
    return _phase_one_state


# Tracked so reloads can remove them: Dynaconf's duplicate check misses validated validators.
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
    Bridge Dynaconf llm.litellm_local_model_cost_map to LiteLLM's native env.

    LiteLLM only treats LITELLM_LOCAL_MODEL_COST_MAP as local when its value.lower()
    == "true". Settings win over any pre-existing native env value.
    Override via DYNACONF_LLM__LITELLM_LOCAL_MODEL_COST_MAP.
    """
    if enabled:
        os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    else:
        os.environ.pop("LITELLM_LOCAL_MODEL_COST_MAP", None)


def _apply_cost_map_setting() -> None:
    try:
        apply_litellm_local_model_cost_map(
            bool(getattr(getattr(settings, "llm", None), "litellm_local_model_cost_map", True))
        )
    except Exception:
        pass


# Apply at config load so `import litellm` later sees the offline flag.
_apply_cost_map_setting()


def reload_settings() -> None:
    """Re-run the whole layered load; unlike ``settings.reload()``, also re-choose model and mode files."""
    global default_llm, models_file_path, modes_file_path
    base_settings.reload()
    try:
        base_settings.validators.validate_all()
    except dynaconf.ValidationError as e:
        logger.warning(e.details)
    default_llm, models_file_path, modes_file_path = _select_phase_two_files()
    # Drop the per-model validators first: their defaults were computed from the previous load's platforms.
    _unregister_model_validators()
    settings.reload()
    # reload() skips validators, and dotted lookups misbehave while defaults are missing.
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
    """Benchmark profile (e.g. ``appworld``, ``default``) from ``evaluation.benchmark``.

    Reads through :data:`settings`, so ``DYNACONF_EVALUATION__BENCHMARK`` and the
    settings files apply the usual way. A missing or blank value means ``default``.
    """
    val = getattr(getattr(settings, "evaluation", None), "benchmark", None)
    return str(val).strip() if val is not None and str(val).strip() else "default"


def _server_file_setting(key: str) -> str:
    """``server.<key>`` as a stripped path; an ``env://NAME`` value the load did not resolve is read from env."""
    value = getattr(getattr(settings, "server", None), key, None)
    text = str(value).strip() if value is not None else ""
    name = env_reference_name(text) if text else None
    return (os.environ.get(name) or "").strip() if name else text


def server_ssl_files() -> tuple[str, str] | None:
    """``(keyfile, certfile)`` when both ``server.ssl_keyfile`` and ``server.ssl_certfile`` are set, else ``None``.

    Shipped as ``env://SSL_KEYFILE`` / ``env://SSL_CERTFILE``; when both are set the CUGA servers serve HTTPS.
    """
    keyfile = _server_file_setting("ssl_keyfile")
    certfile = _server_file_setting("ssl_certfile")
    if keyfile and certfile:
        return keyfile, certfile
    if keyfile or certfile:
        missing = "server.ssl_certfile" if keyfile else "server.ssl_keyfile"
        _warn_once(f"Only one TLS file is set; {missing} is empty, so the CUGA servers serve plain HTTP.")
    return None


if __name__ == "__main__":
    print(settings.features.cuga_mode)
