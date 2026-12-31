"""Parsed text and metadata must not carry NUL (#1270).

Postgres text and jsonb reject ``\\x00`` while SQLite stores it, so a PDF whose
parser emits NUL for unmapped glyphs failed to index only on Postgres. The
engine strips NUL right after parsing, so both backends see the same chunks.
"""

from __future__ import annotations

import sys
import tempfile
import types
from pathlib import Path

import pytest
from langchain_core.documents import Document

from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.backend.knowledge.engine import KnowledgeEngine

pytestmark = pytest.mark.unit


def _make_engine() -> KnowledgeEngine:
    tmp = tempfile.mkdtemp(prefix="cuga-strip-nul-test-")
    cfg = KnowledgeConfig(
        enabled=True,
        persist_dir=Path(tmp),
        embedding_provider="openai",
        embedding_model="text-embedding-3-small",
    )
    return KnowledgeEngine(cfg)


def _assert_no_nul(docs: list[Document]) -> None:
    def walk(value):
        if isinstance(value, str):
            assert "\x00" not in value
        elif isinstance(value, dict):
            for k, v in value.items():
                walk(k)
                walk(v)
        elif isinstance(value, (list, tuple)):
            for v in value:
                walk(v)

    for doc in docs:
        walk(doc.page_content)
        walk(doc.metadata)


def test_plain_text_nul_is_stripped(tmp_path):
    eng = _make_engine()
    path = tmp_path / "glyphs.txt"
    path.write_text("Quarterly re\x00port\x00 with unmapped glyphs.\n")

    docs = eng._load_document(path)

    assert docs
    _assert_no_nul(docs)
    assert "Quarterly report with unmapped glyphs." in docs[0].page_content


def test_docling_text_and_nested_metadata_nul_is_stripped(tmp_path, monkeypatch):
    nested_meta = {
        "dl_meta": {
            "doc_items": [{"label": "te\x00xt", "prov": [{"page_no": 1}]}],
            "headings": ["Intro\x00duction"],
            "origin": {"filename": "r\x00eport.pdf"},
        },
        "source": "report\x00.pdf",
        "page": 3,
    }

    class _FakeLoader:
        def __init__(self, **kwargs):
            pass

        def load(self):
            return [Document(page_content="Heading\x00\nBody te\x00xt", metadata=nested_meta)]

    loader_mod = types.ModuleType("langchain_docling.loader")
    loader_mod.ExportType = types.SimpleNamespace(DOC_CHUNKS="doc_chunks")
    pkg = types.ModuleType("langchain_docling")
    pkg.DoclingLoader = _FakeLoader
    pkg.loader = loader_mod
    monkeypatch.setitem(sys.modules, "langchain_docling", pkg)
    monkeypatch.setitem(sys.modules, "langchain_docling.loader", loader_mod)

    eng = _make_engine()
    monkeypatch.setattr(eng, "_get_docling_converter", lambda: object())
    monkeypatch.setattr(eng, "_build_docling_chunker", lambda *a, **k: None)
    path = tmp_path / "report.pdf"
    path.write_bytes(b"%PDF-1.4 stub")

    docs = eng._load_document(path)

    assert docs
    _assert_no_nul(docs)
    assert docs[0].metadata["dl_meta"]["headings"] == ["Introduction"]
    assert docs[0].metadata["source"] == "report.pdf"
    assert docs[0].metadata["page"] == 3
    assert "Body text" in docs[0].page_content
