"""Report where CUGA's model file (``llm.model_file``) comes from, for ``make env-check``.

Stdlib only, so it runs with any Python 3.11+ without creating or syncing a project environment:

    python3 scripts/check_model_file.py [DOTENV_MODEL_FILE] [DOTENV_LOCAL_SETTINGS]

The two arguments are ``DYNACONF_LLM__MODEL_FILE`` and ``CUGA_LOCAL_SETTINGS`` as read from ``.env``;
the process environment wins over both, as in the loader. The lookup follows ``cuga/config.py``: the
env var, else ``[llm] model_file`` in the local settings file (``CUGA_LOCAL_SETTINGS``, ``none`` for
no file, else ``settings.local.toml`` in the current folder), else in the working-folder settings
file (``SETTINGS_TOML_PATH``, else ``settings.toml`` in the current folder). The packaged
settings.toml is not checked. Table and key names are case-insensitive.

The first layer that has the key decides, so an empty value in the local file hides the one below.

Exit 0 and print the source when a model file is set, 1 when it is not (or is set to an empty value),
2 when a settings file cannot be read, 3 when this Python cannot parse TOML (nothing checked).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ENV_NAME = "DYNACONF_LLM__MODEL_FILE"


def _lower(data: object) -> dict:
    return {str(k).lower(): v for k, v in data.items()} if isinstance(data, dict) else {}


def _local_settings(dotenv_value: str) -> Path | None:
    # An exported value wins even when empty: the loader reads .env without overriding the environment.
    process_value = os.environ.get("CUGA_LOCAL_SETTINGS")
    explicit = (process_value if process_value is not None else dotenv_value).strip()
    if explicit.lower() == "none":
        return None
    path = Path(explicit).expanduser() if explicit else Path("settings.local.toml")
    return path if path.is_file() else None


def _working_settings() -> Path | None:
    explicit = os.environ.get("SETTINGS_TOML_PATH", "").strip()
    if explicit and Path(explicit).expanduser().is_file():
        return Path(explicit).expanduser()
    path = Path("settings.toml")
    return path if path.is_file() else None


def _model_file_in(path: Path) -> int | None:
    """Exit code for the ``[llm] model_file`` of ``path``, or ``None`` when the file does not set the key.

    0: set. 1: set to an empty value, which replaces the layers below. 2: the file cannot be read
    (startup would fail on it too). 3: this Python cannot parse TOML, so nothing was checked.
    """
    try:
        import tomllib
    except ModuleNotFoundError:
        print(f"cannot read {path}: needs Python 3.11+")
        return 3
    try:
        with open(path, "rb") as fh:
            llm = _lower(_lower(tomllib.load(fh)).get("llm"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(f"cannot read {path}: {exc}")
        return 2
    if "model_file" not in llm:
        return None
    if str(llm["model_file"] or "").strip():
        print(f"llm.model_file ({path})")
        return 0
    print(f"llm.model_file is empty in {path}")
    return 1


def main(argv: list[str]) -> int:
    if os.environ.get(ENV_NAME, "").strip():
        print(f"{ENV_NAME} (environment)")
        return 0
    if argv and argv[0].strip():
        print(f"{ENV_NAME} (.env)")
        return 0
    # Highest layer first: the local settings file is merged over the working-folder settings file.
    for path in (_local_settings(argv[1] if len(argv) > 1 else ""), _working_settings()):
        if path is not None:
            code = _model_file_in(path)
            if code is not None:
                return code
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
