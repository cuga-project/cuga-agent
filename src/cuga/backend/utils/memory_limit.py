"""The memory limit of the container this process runs in, for sizing memory-heavy concurrency.

A container's memory limit (``docker --memory 6g``, a Kubernetes memory limit) is enforced by the
kernel: when the processes in it use more, the kernel kills one of them, and the pod can still show
Running. Code that runs several memory-heavy jobs at once (such as embedding files with a local
model) sizes itself from this limit instead of from the host's RAM.
"""

from __future__ import annotations

import functools
import os
from pathlib import Path

# cgroup v2: a number of bytes, or "max". With a cgroup namespace (the default), /sys/fs/cgroup is the
# container's own cgroup.
_CGROUP_V2_MEMORY_MAX = Path("/sys/fs/cgroup/memory.max")
# cgroup v1: a number of bytes; no limit reads as a huge number (about 2^63).
_CGROUP_V1_MEMORY_LIMIT = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")


def _read_bytes(path: Path) -> int | None:
    try:
        text = path.read_text().strip()
    except (OSError, ValueError):
        return None
    if not text or text == "max":
        return None
    try:
        value = int(text)
    except ValueError:
        return None
    return value if value > 0 else None


def _host_memory_bytes() -> int | None:
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (AttributeError, OSError, ValueError):
        return None


@functools.lru_cache(maxsize=1)
def memory_limit_bytes() -> int | None:
    """The container's memory limit in bytes, or None when there is none (no cgroup, an unlimited
    container, macOS). A limit at or above the host's RAM counts as none. Read once per process."""
    limit = _read_bytes(_CGROUP_V2_MEMORY_MAX) or _read_bytes(_CGROUP_V1_MEMORY_LIMIT)
    if limit is None:
        return None
    host = _host_memory_bytes()
    if host is not None and limit >= host:
        return None
    return limit
