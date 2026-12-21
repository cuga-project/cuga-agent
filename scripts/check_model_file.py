"""Report where CUGA's model file (``llm.model_file``) comes from, for ``make env-check``.

Stdlib only, so it runs with any Python 3.11+ without creating or syncing a project environment:

    python3 scripts/check_model_file.py [DOTENV_MODEL_FILE] [DOTENV_LOCAL_SETTINGS]

The two arguments are ``DYNACONF_LLM__MODEL_FILE`` and ``CUGA_LOCAL_SETTINGS`` as read from ``.env``;
the process environment wins over both, as in the loader. The lookup follows ``cuga/config.py``: the
env var, else ``[llm] model_file`` in the local settings file (``CUGA_LOCAL_SETTINGS``, ``none`` for
no file, else ``settings.local.toml`` in the current folder), else in the working-folder settings
file (``SETTINGS_TOML_PATH``, else ``settings.toml`` in the current folder). The packaged
settings.toml is not checked. Table and key names are case-insensitive.

Exit 0 and print the source when a model file is set, 1 when it is not, 2 when it cannot be checked.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ENV_NAME = "DYNACONF_LLM__MODEL_FILE"


def _lower(data: object) -> dict:
    return {str(k).lower(): v for k, v in data.items()} if isinstance(data, dict) else {}


def _local_settings(dotenv_value: str) -> Path | None:
    explicit = (os.environ.get("CUGA_LOCAL_SETTINGS") or dotenv_value).strip()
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


def _model_file_in(path: Path) -> int:
    """0 when ``path`` sets ``[llm] model_file``, 1 when it does not, 2 when it cannot be read."""
    try:
        import tomllib
    except ModuleNotFoundError:
        print(f"cannot read {path}: needs Python 3.11+")
        return 2
    try:
        with open(path, "rb") as fh:
            llm = _lower(_lower(tomllib.load(fh)).get("llm"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(f"cannot read {path}: {exc}")
        return 2
    if str(llm.get("model_file") or "").strip():
        print(f"llm.model_file ({path})")
        return 0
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
            if code != 1:
                return code
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
