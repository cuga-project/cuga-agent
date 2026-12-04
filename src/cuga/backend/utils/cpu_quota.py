"""The CPU limit of the container this process runs in, to size ONNX Runtime's thread pools.

ONNX Runtime sizes its thread pool from the cores it can see. In a container limited to fewer
CPUs (``docker --cpus 2``, a Kubernetes CPU limit), it still sees every core of the node, starts a
thread per core, and the CPU limit throttles them: embedding ran 1.3-2.7 times slower than with
one thread per allowed CPU. The same happens to a process pinned to a few cores (taskset, a
cpuset, a batch-scheduler job): about 130 threads on 2 pinned cores embedded 35 times slower.

The limit is not always in the root cgroup file. In a nested cgroup (``docker run --cgroupns=host``,
a systemd slice, a Kubernetes pod, a job scheduler) the root has no limit and the quota sits in the
process's own cgroup directory or in one of its parents. The process's cgroup path comes from
``/proc/self/cgroup``; the limit is the smallest quota on the way from that directory up to the
root, because each level caps everything below it.
"""

from __future__ import annotations

import functools
import logging
import math
import os
from pathlib import Path

logger = logging.getLogger(__name__)

# cgroup v2: "<quota> <period>" or "max <period>". With a cgroup namespace (the default on v2),
# /sys/fs/cgroup is the container's own cgroup; its directory is the root of the walk below.
_CGROUP_V2_CPU_MAX = Path("/sys/fs/cgroup/cpu.max")
# cgroup v1: quota and period in microseconds; a quota of -1 means no limit.
_CGROUP_V1_DIRS = (Path("/sys/fs/cgroup/cpu"), Path("/sys/fs/cgroup/cpu,cpuacct"))
# The cgroup this process is in, one "<id>:<controllers>:<path>" line per hierarchy ("0::<path>" on v2).
_PROC_SELF_CGROUP = Path("/proc/self/cgroup")


def _read_words(path: Path) -> list[str] | None:
    try:
        return path.read_text().split()
    except (OSError, ValueError):
        return None


def _own_cgroup_paths() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The process's cgroup path, as its parts, on cgroup v2 and on the v1 cpu controller.

    Empty where it cannot be told (no /proc, an unreadable or odd file), and for a path that climbs
    out of the cgroup namespace (``/../..``): then only the root files count.
    """
    try:
        lines = _PROC_SELF_CGROUP.read_text().splitlines()
    except (OSError, ValueError):
        return (), ()
    v2: tuple[str, ...] = ()
    v1: tuple[str, ...] = ()
    for line in lines:
        fields = line.split(":", 2)
        if len(fields) != 3:
            continue
        _, controllers, path = fields
        parts = tuple(part for part in path.split("/") if part)
        if "." in parts or ".." in parts:
            continue
        if not controllers:
            v2 = parts
        elif "cpu" in controllers.split(","):
            v1 = parts
    return v2, v1


def _levels(root: Path, parts: tuple[str, ...]) -> list[Path]:
    """The directories from the cgroup at ``parts`` below ``root`` up to ``root`` itself."""
    return [root.joinpath(*parts[:depth]) for depth in range(len(parts), -1, -1)]


def _cpus(quota: str, period: str) -> float | None:
    """A quota and period in microseconds as a number of CPUs, or None for no limit or a bad value."""
    try:
        quota_us, period_us = int(quota), int(period)
    except ValueError:
        return None
    return quota_us / period_us if quota_us > 0 and period_us > 0 else None


def _v2_cpus(directory: Path) -> float | None:
    words = _read_words(directory / "cpu.max")
    if not words or len(words) < 2:
        return None
    return _cpus(words[0], words[1])


def _v1_cpus(directory: Path) -> float | None:
    quota_words = _read_words(directory / "cpu.cfs_quota_us")
    period_words = _read_words(directory / "cpu.cfs_period_us")
    if not quota_words or not period_words:
        return None
    return _cpus(quota_words[0], period_words[0])


def _quota_cpus() -> float | None:
    """The smallest CPU quota along the process's cgroup path, as a number of CPUs.

    None when there is no limit or no cgroup. Without a readable /proc/self/cgroup, or when the
    process's own directory is not visible (a container that mounts only its own cgroup), the walk
    covers the root files alone.
    """
    v2_parts, v1_parts = _own_cgroup_paths()
    limits = [_v2_cpus(directory) for directory in _levels(_CGROUP_V2_CPU_MAX.parent, v2_parts)]
    for root in _CGROUP_V1_DIRS:
        limits.extend(_v1_cpus(directory) for directory in _levels(root, v1_parts))
    finite = [cpus for cpus in limits if cpus is not None]
    return min(finite) if finite else None


def _affinity_cpus() -> int | None:
    """How many CPUs this process may run on, or None where the OS cannot tell (macOS, Windows)."""
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return None


@functools.lru_cache(maxsize=1)
def onnx_threads() -> int | None:
    """Threads for ONNX Runtime: the CPUs this process may use.

    That is the container's CPU quota rounded up, capped by the cores the process is pinned to
    and by ``os.cpu_count()``. None when there is neither a quota nor pinning (macOS, a VM, an
    unlimited container), so ONNX Runtime keeps its own default there. Read once per process.
    """
    visible = os.cpu_count()
    allowed = _affinity_cpus() or visible
    cpus = _quota_cpus()
    if cpus is None:
        if not allowed or not visible or allowed >= visible:
            return None
        logger.info(
            "ONNX Runtime uses %d thread(s): the process is pinned to %d of %d cores",
            allowed,
            allowed,
            visible,
        )
        return allowed
    threads = max(1, math.ceil(cpus))
    if allowed:
        threads = min(threads, allowed)
    logger.info("ONNX Runtime uses %d thread(s): the container's CPU limit is %.2f CPUs", threads, cpus)
    return threads
