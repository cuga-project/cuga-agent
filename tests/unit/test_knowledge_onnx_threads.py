"""ONNX Runtime gets one thread per CPU the container may use.

Without it, ONNX Runtime starts a thread per core of the node, and a container's CPU limit
throttles them: embedding in a 2-CPU container ran 1.3-2.7 times slower.
"""

from __future__ import annotations

import sys
import types

import pytest

from cuga.backend.utils import cpu_quota
from cuga.backend.knowledge import engine as engine_mod

pytestmark = pytest.mark.unit


@pytest.fixture
def cgroup(monkeypatch, tmp_path):
    """Point the helper at a fake cgroup tree; returns a writer for its files."""
    v2 = tmp_path / "cpu.max"
    v1 = tmp_path / "cpu"
    monkeypatch.setattr(cpu_quota, "_CGROUP_V2_CPU_MAX", v2)
    monkeypatch.setattr(cpu_quota, "_CGROUP_V1_DIRS", (v1,))
    # The process's own cgroup path (/proc/self/cgroup): absent until a test writes it, never the real one.
    proc = tmp_path / "proc_self_cgroup"
    monkeypatch.setattr(cpu_quota, "_PROC_SELF_CGROUP", proc)
    monkeypatch.setattr(cpu_quota.os, "cpu_count", lambda: 10)
    # Not pinned: the process may run on every core (tests must not depend on the runner's own pinning).
    monkeypatch.setattr(cpu_quota, "_affinity_cpus", lambda: None)
    cpu_quota.onnx_threads.cache_clear()

    def write(cpu_max=None, cfs_quota=None, cfs_period=None, proc_cgroup=None):
        if proc_cgroup is not None:
            proc.write_text(proc_cgroup + "\n")
        if cpu_max is not None:
            v2.write_text(cpu_max + "\n")
        if cfs_quota is not None:
            v1.mkdir(exist_ok=True)
            (v1 / "cpu.cfs_quota_us").write_text(f"{cfs_quota}\n")
            (v1 / "cpu.cfs_period_us").write_text(f"{cfs_period}\n")

    yield write
    cpu_quota.onnx_threads.cache_clear()


@pytest.mark.parametrize(
    ("cpu_max", "threads"),
    [("200000 100000", 2), ("150000 100000", 2), ("50000 100000", 1), ("max 100000", None)],
)
def test_cgroup_v2_quota(cgroup, cpu_max, threads):
    cgroup(cpu_max=cpu_max)
    assert cpu_quota.onnx_threads() == threads


@pytest.mark.parametrize(("quota", "period", "threads"), [(400000, 100000, 4), (-1, 100000, None)])
def test_cgroup_v1_quota(cgroup, quota, period, threads):
    cgroup(cfs_quota=quota, cfs_period=period)
    assert cpu_quota.onnx_threads() == threads


def _put(path, text):
    """Write one fake cgroup file, with the directories above it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n")


def test_cgroup_v2_limit_in_the_process_own_cgroup(cgroup, tmp_path):
    """--cgroupns=host, a systemd slice, a job scheduler: the root has no limit, the process's own
    cgroup does (ONNX Runtime started a thread per core of the node and was throttled)."""
    cgroup(cpu_max="max 100000", proc_cgroup="0::/kubepods/pod1/ctr")
    _put(tmp_path / "kubepods/pod1/ctr/cpu.max", "200000 100000")
    assert cpu_quota.onnx_threads() == 2


def test_cgroup_v2_limit_on_a_parent_of_the_process_cgroup(cgroup, tmp_path):
    """A Kubernetes pod limit sits on the pod's directory; the container's own is unlimited."""
    cgroup(proc_cgroup="0::/kubepods/pod1/ctr")
    _put(tmp_path / "kubepods/pod1/cpu.max", "300000 100000")
    _put(tmp_path / "kubepods/pod1/ctr/cpu.max", "max 100000")
    assert cpu_quota.onnx_threads() == 3


def test_cgroup_v2_smallest_limit_along_the_path_applies(cgroup, tmp_path):
    cgroup(cpu_max="800000 100000", proc_cgroup="0::/kubepods/pod1/ctr")
    _put(tmp_path / "kubepods/cpu.max", "300000 100000")
    _put(tmp_path / "kubepods/pod1/cpu.max", "200000 100000")
    _put(tmp_path / "kubepods/pod1/ctr/cpu.max", "400000 100000")
    assert cpu_quota.onnx_threads() == 2


def test_cgroup_v2_the_limit_of_a_sibling_cgroup_does_not_apply(cgroup, tmp_path):
    cgroup(proc_cgroup="0::/kubepods/pod1/ctr")
    _put(tmp_path / "kubepods/pod1/other/cpu.max", "100000 100000")
    assert cpu_quota.onnx_threads() is None


def test_cgroup_v2_no_limit_anywhere_along_the_path(cgroup, tmp_path):
    cgroup(cpu_max="max 100000", proc_cgroup="0::/kubepods/pod1/ctr")
    _put(tmp_path / "kubepods/pod1/ctr/cpu.max", "max 100000")
    assert cpu_quota.onnx_threads() is None


def test_cgroup_v2_a_level_that_cannot_be_parsed_means_no_limit_there(cgroup, tmp_path):
    cgroup(proc_cgroup="0::/kubepods/pod1/ctr")
    _put(tmp_path / "kubepods/pod1/cpu.max", "200000 100000")
    _put(tmp_path / "kubepods/pod1/ctr/cpu.max", "garbage")
    assert cpu_quota.onnx_threads() == 2


def test_cgroup_v1_limit_in_the_process_own_cgroup(cgroup, tmp_path):
    cgroup(proc_cgroup="4:cpu,cpuacct:/docker/abc")
    _put(tmp_path / "cpu/docker/abc/cpu.cfs_quota_us", "300000")
    _put(tmp_path / "cpu/docker/abc/cpu.cfs_period_us", "100000")
    assert cpu_quota.onnx_threads() == 3


def test_cgroup_v1_smallest_limit_along_the_path_applies(cgroup, tmp_path):
    cgroup(cfs_quota=-1, cfs_period=100000, proc_cgroup="4:cpu,cpuacct:/kubepods/pod1/ctr")
    _put(tmp_path / "cpu/kubepods/pod1/cpu.cfs_quota_us", "200000")
    _put(tmp_path / "cpu/kubepods/pod1/cpu.cfs_period_us", "100000")
    _put(tmp_path / "cpu/kubepods/pod1/ctr/cpu.cfs_quota_us", "-1")
    _put(tmp_path / "cpu/kubepods/pod1/ctr/cpu.cfs_period_us", "100000")
    assert cpu_quota.onnx_threads() == 2


def test_cgroup_v1_picks_the_cpu_controller_line(cgroup, tmp_path):
    """The cpuset line names another cgroup; only the cpu controller's path carries the quota."""
    cgroup(
        proc_cgroup="\n".join(
            [
                "12:cpuset:/other",
                "4:cpu,cpuacct:/docker/abc",
                "1:name=systemd:/docker/abc",
            ]
        )
    )
    _put(tmp_path / "cpu/other/cpu.cfs_quota_us", "100000")
    _put(tmp_path / "cpu/other/cpu.cfs_period_us", "100000")
    _put(tmp_path / "cpu/docker/abc/cpu.cfs_quota_us", "400000")
    _put(tmp_path / "cpu/docker/abc/cpu.cfs_period_us", "100000")
    assert cpu_quota.onnx_threads() == 4


def test_a_nested_limit_is_capped_by_the_pinned_cores(cgroup, monkeypatch, tmp_path):
    cgroup(proc_cgroup="0::/kubepods/pod1/ctr")
    _put(tmp_path / "kubepods/pod1/ctr/cpu.max", "400000 100000")
    monkeypatch.setattr(cpu_quota, "_affinity_cpus", lambda: 2)
    assert cpu_quota.onnx_threads() == 2


def test_the_root_limit_applies_when_the_process_path_is_not_visible(cgroup):
    """A container that sees only its own cgroup at /sys/fs/cgroup: /proc/self/cgroup names a path that
    does not exist below it, and the root file holds the limit."""
    cgroup(cpu_max="200000 100000", proc_cgroup="0::/kubepods/pod1/ctr")
    assert cpu_quota.onnx_threads() == 2


def test_the_root_limit_still_applies_below_a_nested_cgroup_without_one(cgroup, tmp_path):
    cgroup(cpu_max="200000 100000", proc_cgroup="0::/system.slice/job.scope")
    _put(tmp_path / "system.slice/job.scope/cpu.max", "max 100000")
    assert cpu_quota.onnx_threads() == 2


def test_a_missing_proc_cgroup_file_keeps_the_root_behaviour(cgroup):
    """No /proc/self/cgroup (macOS, Windows): only the root files count, as before."""
    cgroup(cpu_max="200000 100000")
    assert cpu_quota.onnx_threads() == 2


def test_an_unreadable_proc_cgroup_file_keeps_the_root_behaviour(cgroup, monkeypatch, tmp_path):
    cgroup(cpu_max="200000 100000")
    directory = tmp_path / "a_directory"
    directory.mkdir()
    monkeypatch.setattr(cpu_quota, "_PROC_SELF_CGROUP", directory)
    assert cpu_quota.onnx_threads() == 2


@pytest.mark.parametrize(
    "content",
    ["", "garbage", "0::", "0:/no/controller/field", "x:y:z:/w", "0::/a/../escape", "0::/a/./b"],
)
def test_an_unparsable_proc_cgroup_file_keeps_the_root_behaviour(cgroup, tmp_path, content):
    """Never raises, and a path that climbs out of the cgroup namespace ('..') is not followed."""
    cgroup(cpu_max="200000 100000", proc_cgroup=content)
    _put(tmp_path / "a/b/cpu.max", "100000 100000")
    _put(tmp_path / "escape/cpu.max", "100000 100000")
    assert cpu_quota.onnx_threads() == 2


def test_no_cgroup_files_means_no_quota(cgroup):
    """macOS, Windows, a VM: ONNX Runtime keeps its own default."""
    assert cpu_quota.onnx_threads() is None


def test_never_more_threads_than_visible_cores(cgroup):
    cgroup(cpu_max="1600000 100000")
    assert cpu_quota.onnx_threads() == 10


@pytest.mark.parametrize(("pinned", "threads"), [(2, 2), (10, None)])
def test_pinned_cores_without_a_quota(cgroup, monkeypatch, pinned, threads):
    """taskset, a cpuset or a batch-scheduler job: ONNX Runtime still starts a thread per core of
    the node (about 130 on 2 pinned cores ran 35 times slower than 2 threads)."""
    monkeypatch.setattr(cpu_quota, "_affinity_cpus", lambda: pinned)
    assert cpu_quota.onnx_threads() == threads


def test_pinned_cores_cap_the_quota(cgroup, monkeypatch):
    cgroup(cpu_max="400000 100000")
    monkeypatch.setattr(cpu_quota, "_affinity_cpus", lambda: 2)
    assert cpu_quota.onnx_threads() == 2


def test_affinity_reads_the_process_cpu_set(monkeypatch):
    monkeypatch.setattr(cpu_quota.os, "sched_getaffinity", lambda pid: {0, 3, 5}, raising=False)
    assert cpu_quota._affinity_cpus() == 3
    monkeypatch.delattr(cpu_quota.os, "sched_getaffinity")
    assert cpu_quota._affinity_cpus() is None


def _fake_text_embedding(monkeypatch, tmp_path) -> list[dict]:
    created: list[dict] = []

    class FakeTextEmbedding:
        def __init__(self, model_name, **kwargs):
            created.append(kwargs)

    fake = types.ModuleType("fastembed")
    fake.TextEmbedding = FakeTextEmbedding
    monkeypatch.setitem(sys.modules, "fastembed", fake)
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path))
    monkeypatch.setattr(engine_mod._FastEmbedEmbeddings, "_detect_active_providers", lambda self: [])
    return created


def _fake_cross_encoder(monkeypatch, tmp_path) -> list[dict]:
    created: list[dict] = []

    class FakeTextCrossEncoder:
        def __init__(self, model_name, **kwargs):
            created.append(kwargs)

    fake = types.ModuleType("fastembed.rerank.cross_encoder")
    fake.TextCrossEncoder = FakeTextCrossEncoder
    monkeypatch.setitem(sys.modules, "fastembed.rerank.cross_encoder", fake)
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path))
    return created


def test_the_embedder_uses_one_thread_per_allowed_cpu(cgroup, monkeypatch, tmp_path):
    cgroup(cpu_max="200000 100000")
    created = _fake_text_embedding(monkeypatch, tmp_path)

    engine_mod._FastEmbedEmbeddings("BAAI/bge-small-en-v1.5")

    assert created[0]["threads"] == 2


def test_the_embedder_keeps_onnx_defaults_without_a_cpu_limit(cgroup, monkeypatch, tmp_path):
    created = _fake_text_embedding(monkeypatch, tmp_path)

    engine_mod._FastEmbedEmbeddings("BAAI/bge-small-en-v1.5")

    assert "threads" not in created[0]


def test_the_reranker_uses_one_thread_per_allowed_cpu(cgroup, monkeypatch, tmp_path):
    from cuga.backend.knowledge import reranker

    cgroup(cpu_max="200000 100000")
    created = _fake_cross_encoder(monkeypatch, tmp_path)

    reranker._build_encoder("BAAI/bge-reranker-base")

    assert created[0]["threads"] == 2


def test_the_reranker_keeps_onnx_defaults_without_a_cpu_limit(cgroup, monkeypatch, tmp_path):
    from cuga.backend.knowledge import reranker

    created = _fake_cross_encoder(monkeypatch, tmp_path)

    reranker._build_encoder("BAAI/bge-reranker-base")

    assert "threads" not in created[0]


def _shared_session(monkeypatch, tmp_path):
    from cuga.backend.storage.embedding import embedding_service

    created = _fake_text_embedding(monkeypatch, tmp_path)
    monkeypatch.setattr(embedding_service, "_embedding_model_cache", {})
    embedding_service.get_shared_text_embedding("BAAI/bge-small-en-v1.5")
    return created


@pytest.mark.unit
def test_the_shared_embedding_session_uses_one_thread_per_allowed_cpu(cgroup, monkeypatch, tmp_path):
    """The process-wide fastembed session (tool shortlisting, policy) runs in the same container."""
    cgroup(cpu_max="200000 100000")

    created = _shared_session(monkeypatch, tmp_path)

    assert created[0]["threads"] == 2


@pytest.mark.unit
def test_the_shared_embedding_session_keeps_onnx_defaults_without_a_cpu_limit(cgroup, monkeypatch, tmp_path):
    created = _shared_session(monkeypatch, tmp_path)

    assert "threads" not in created[0]
