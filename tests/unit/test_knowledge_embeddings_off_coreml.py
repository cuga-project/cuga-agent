"""fastembed embeddings never run on ONNX Runtime's CoreML provider.

On an Apple-silicon Mac (use_gpu defaults to true) the embedder got CoreML first. With the default
model (multilingual-e5-small, int8 ONNX) one batch of 32 passages took the process to 13 GB, against
2.4 GB flat on CPU for 1,280 passages; a 1,500-chunk upload went past 16 GB. PyTorch embeddings
(the huggingface provider) still use the Apple GPU through MPS.
"""

from __future__ import annotations

import sys
import tempfile
import types
from pathlib import Path

import pytest

from cuga.backend.knowledge import engine as engine_mod
from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.backend.knowledge.engine import KnowledgeEngine, _detect_accelerator

pytestmark = pytest.mark.unit


@pytest.fixture
def apple_silicon(monkeypatch):
    """onnxruntime offers CoreML, and torch reports MPS."""
    fake_ort = types.SimpleNamespace(
        get_available_providers=lambda: ["CoreMLExecutionProvider", "CPUExecutionProvider"]
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    import torch

    monkeypatch.setattr(torch.backends.mps, "is_available", lambda: True)


def test_onnx_providers_leave_out_coreml_on_apple_silicon(apple_silicon):
    device, providers = _detect_accelerator(True)
    assert providers == ["CPUExecutionProvider"]
    assert device == "mps", "PyTorch embeddings keep the Apple GPU"


def test_cuda_still_comes_first_when_present(monkeypatch):
    fake_ort = types.SimpleNamespace(
        get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"]
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    device, providers = _detect_accelerator(True)
    assert (device, providers) == ("cuda", ["CUDAExecutionProvider", "CPUExecutionProvider"])


def test_the_accelerator_status_says_cpu_for_fastembed_on_a_mac(apple_silicon, monkeypatch):
    eng = KnowledgeEngine(
        KnowledgeConfig(
            enabled=True,
            persist_dir=Path(tempfile.mkdtemp(prefix="cuga-coreml-")),
            embedding_provider="fastembed",
        )
    )
    eng._default_embeddings = types.SimpleNamespace(_active_providers=["CPUExecutionProvider"])
    monkeypatch.setattr(eng, "_resolve_key_source", lambda: "missing")
    try:
        status = eng.accelerator_status()
    finally:
        eng.shutdown()
    assert status["device"] == "cpu"
    assert "CoreML" not in status["device_label"] and "CPU" in status["device_label"]
    assert status["fallback_to_cpu"] is False, "CPU is what fastembed should use here, not a downgrade"


def test_huggingface_embeddings_still_report_the_apple_gpu(apple_silicon, monkeypatch):
    eng = KnowledgeEngine(
        KnowledgeConfig(
            enabled=True,
            persist_dir=Path(tempfile.mkdtemp(prefix="cuga-coreml-")),
            embedding_provider="huggingface",
            embedding_model="BAAI/bge-small-en-v1.5",
        )
    )
    monkeypatch.setattr(eng, "_resolve_key_source", lambda: "missing")
    try:
        status = eng.accelerator_status()
    finally:
        eng.shutdown()
    assert status["device"] == "mps"
    assert engine_mod  # module import kept for monkeypatch targets
