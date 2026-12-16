"""Configuration shared by the spawn prompt, schema, and tool dispatcher."""

from dataclasses import dataclass
from typing import Literal

from cuga.config import settings


@dataclass(frozen=True)
class SpawnAgentOptions:
    max_task_chars: int
    mode: Literal["sync", "async"]
    share_workspace: bool


def resolve_spawn_agent_options() -> SpawnAgentOptions:
    config = settings.agent_spawn
    raw_max_chars = getattr(config, "max_task_chars", 0)
    try:
        max_task_chars = max(0, int(raw_max_chars))
    except (TypeError, ValueError):
        max_task_chars = 0

    raw_mode = str(getattr(config, "default_mode", "sync") or "sync").strip().lower()
    mode = "async" if raw_mode == "async" else "sync"
    raw_share = getattr(config, "default_share_workspace", False)
    share_workspace = (
        raw_share.strip().lower() in ("1", "true", "yes", "on")
        if isinstance(raw_share, str)
        else bool(raw_share)
    )
    return SpawnAgentOptions(max_task_chars=max_task_chars, mode=mode, share_workspace=share_workspace)
