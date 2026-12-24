"""Which tracing backend this process uses (``[observability] tracing``).

``cuga.config`` records the value once, at import. That value holds until the process ends:
providers cannot be replaced in a running process, so a later change needs a restart.
"""

from __future__ import annotations

from typing import Any

from loguru import logger

TRACING_VALUES = ("off", "otel")

# Temporary: the settings that turn on the other backends. When ``tracing`` also selects OpenLit
# and Langfuse, remove this map and every check that uses it.
OLD_SWITCHES = {"openlit": "observability.openlit", "langfuse": "advanced_features.langfuse_tracing"}

_startup_tracing = "off"
_reported: set[str] = set()


class ObservabilityConfigError(ValueError):
    """The tracing settings are invalid or contradict each other."""


def read_setting(settings: Any, path: str, default: Any = None) -> Any:
    """Read a dotted settings path; a missing section gives ``default``."""
    for key in path.split("."):
        settings = getattr(settings, key, None)
    return default if settings is None else settings


def _tracing(settings: Any) -> Any:
    value = read_setting(settings, "observability.tracing", "off")
    return "off" if value == "" else value  # an empty variable, for example ${X:-} in a compose file


def _env_name(path: str) -> str:
    return "DYNACONF_" + path.upper().replace(".", "__")


def _old_switches_on(settings: Any) -> list[str]:
    return [path for path in OLD_SWITCHES.values() if read_setting(settings, path)]


def _unknown_value_message(value: Any) -> str | None:
    if value in TRACING_VALUES:
        return None
    message = f"Invalid setting observability.tracing = {value!r}: use 'off' or 'otel'."
    if isinstance(value, str) and value in OLD_SWITCHES:
        switch = OLD_SWITCHES[value]
        message += f" To use {value}, set {switch} = true ({_env_name(switch)}=true) and leave tracing 'off'."
    return message


def _conflict_message(switches: list[str]) -> str:
    names = " and ".join(f"{path} ({_env_name(path)}=false)" for path in switches)
    return (
        "observability.tracing = 'otel' cannot be combined with another tracing backend. "
        f"Turn off {names}, or set observability.tracing = 'off'."
    )


def record_startup_tracing(settings: Any) -> None:
    """Check the tracing settings and keep the value for this process. Called by ``cuga.config``."""
    global _startup_tracing
    tracing = _tracing(settings)
    message = _unknown_value_message(tracing)
    if message is None and tracing == "otel" and (switches := _old_switches_on(settings)):
        message = _conflict_message(switches)
    if message:
        raise ObservabilityConfigError(message)
    _startup_tracing = tracing


def startup_tracing() -> str:
    return _startup_tracing


def report_tracing_change(settings: Any, *, running: bool) -> bool:
    """Log, once per new value, settings that changed after startup (validators do not run again).

    Returns True when an old switch now conflicts with native OTel.
    """
    tracing = _tracing(settings)
    switches = _old_switches_on(settings) if _startup_tracing == "otel" else []
    if tracing == _startup_tracing and not switches:
        return False
    state = f"{tracing!r} {switches}"
    if state not in _reported:
        _reported.add(state)
        stays = f"Tracing stays {_startup_tracing!r}, the value at startup."
        if OLD_SWITCHES["langfuse"] in switches:
            stays = (
                "Native OTel stays on, and Langfuse then also traces, if its keys are set. Its spans then "
                "also go through native OTel. CUGA's exporter sends their prompts and answers only if "
                "observability.otel.capture_message_content was true at startup."
            )
        if switches and not running:
            logger.error(f"Native OTel does not start. {_conflict_message(switches)}")
        elif unknown := _unknown_value_message(tracing):
            logger.error(f"{unknown} {stays}")
        else:
            changed = ", ".join([f"observability.tracing = {tracing!r}", *(f"{s} = true" for s in switches)])
            logger.warning(
                f"Tracing settings changed after startup ({changed}). {stays} To change the backend, set it "
                f"in settings.toml or in the environment ({_env_name('observability.tracing')}) before CUGA "
                "is imported, and restart the process."
            )
    return bool(switches)
