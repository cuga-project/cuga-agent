"""Report where CUGA's model file (``llm.model_file``) comes from, for ``make env-check``.

Stdlib only, so it runs with any Python 3.11+ without creating or syncing a project environment:

    python3 scripts/check_model_file.py [DOTENV_VALUE]

``DOTENV_VALUE`` is ``DYNACONF_LLM__MODEL_FILE`` as read from ``.env``. The lookup follows the
loader in ``cuga/config_layers.py``: the env var (process env, then ``.env``), else ``[llm]
model_file`` in the local settings file (``CUGA_LOCAL_SETTINGS``, ``none`` for no file, else
``settings.local.toml`` in the current folder). Table and key names are case-insensitive.

Exit 0 and print the source when a model file is set, 1 when it is not, 2 when it cannot be checked.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ENV_NAME = "DYNACONF_LLM__MODEL_FILE"


def _lower(data: object) -> dict:
    return {str(k).lower(): v for k, v in data.items()} if isinstance(data, dict) else {}


def _local_settings() -> Path | None:
    explicit = os.environ.get("CUGA_LOCAL_SETTINGS", "").strip()
    if explicit.lower() == "none":
        return None
    path = Path(explicit).expanduser() if explicit else Path("settings.local.toml")
    return path if path.is_file() else None


def main(argv: list[str]) -> int:
    if os.environ.get(ENV_NAME, "").strip():
        print(f"{ENV_NAME} (environment)")
        return 0
    if argv and argv[0].strip():
        print(f"{ENV_NAME} (.env)")
        return 0
    path = _local_settings()
    if path is None:
        return 1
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


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
