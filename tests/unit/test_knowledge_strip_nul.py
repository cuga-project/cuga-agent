"""NUL characters are removed from parsed text before it is chunked, indexed and stored.

Postgres ``text`` and ``jsonb`` columns reject NUL (``invalid byte sequence for encoding "UTF8":
0x00``) while SQLite stores it, so a document that holds one fails to upload on Postgres only.
Docling and other parsers do emit NUL, for example for a glyph a PDF font cannot map. NUL carries
no meaning in text, so ``_load_document`` removes it from every chunk and from the chunk
metadata (headings, from which the section path is built) on both backends.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.documents import Document

from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.backend.knowledge.engine import KnowledgeEngine, _extract_section_path

pytestmark = pytest.mark.unit


def _make_engine() -> KnowledgeEngine:
    # provider="openai" chunks with tiktoken: no model download, deterministic.
    tmp = tempfile.mkdtemp(prefix="cuga-strip-nul-test-")
    return KnowledgeEngine(
        KnowledgeConfig(
            enabled=True,
            persist_dir=Path(tmp),
            embedding_provider="openai",
            embedding_model="text-embedding-3-small",
        )
    )


def _load_with_docling_output(tmp_path: Path, docs: list[Document]) -> list[Document]:
    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(b"%PDF-1.4 stand-in, the loader is mocked\n")
    loader = MagicMock()
    loader.load.return_value = docs
    eng = _make_engine()
    with (
        patch("langchain_docling.DoclingLoader", return_value=loader),
        patch.object(eng, "_get_docling_converter", return_value=MagicMock()),
        patch.object(eng, "_build_docling_chunker", return_value=None),
    ):
        return eng._load_document(pdf)


def test_plain_text_chunks_have_no_nul(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("Quarterly of\x00fice report.\x00 Revenue grew.\x00", encoding="utf-8")

    docs = _make_engine()._load_document(path)

    assert "".join(d.page_content for d in docs) == "Quarterly office report. Revenue grew."


def test_docling_chunk_text_has_no_nul(tmp_path):
    docs = _load_with_docling_output(
        tmp_path,
        [
            Document(page_content="Total \x00revenue\x00 grew.", metadata={"source": "report.pdf"}),
            Document(page_content="Costs fell.", metadata={"source": "report.pdf"}),
        ],
    )

    assert [d.page_content for d in docs] == ["Total revenue grew.", "Costs fell."]


def test_docling_metadata_has_no_nul_so_the_section_path_is_clean(tmp_path):
    dl_meta = {
        "headings": ["Annual\x00 report", "\x00", "Fin\x00ancials"],
        "origin": {"filename": "report.pdf", "mimetype": "application/pdf"},
        "doc_items": [{"label": "text", "prov": [{"page_no": 3}]}],
    }
    docs = _load_with_docling_output(
        tmp_path, [Document(page_content="Revenue grew.", metadata={"dl_meta": dl_meta})]
    )

    kept = docs[0].metadata["dl_meta"]
    assert kept["headings"] == ["Annual report", "", "Financials"]
    assert _extract_section_path(kept) == "Annual report › Financials"
    # Everything else in the metadata is kept as it was.
    assert kept["origin"] == dl_meta["origin"]
    assert kept["doc_items"] == dl_meta["doc_items"]


def test_chunk_that_was_only_nul_is_dropped(tmp_path):
    docs = _load_with_docling_output(
        tmp_path,
        [
            Document(page_content="\x00\x00", metadata={}),
            Document(page_content="Real text.", metadata={}),
        ],
    )

    assert [d.page_content for d in docs] == ["Real text."]


def test_text_without_nul_is_left_as_it_was(tmp_path):
    original = [
        Document(page_content="  Plain text, kept as is.\n", metadata={"dl_meta": {"headings": ["A"]}}),
        Document(page_content="", metadata={}),
    ]

    docs = _load_with_docling_output(tmp_path, original)

    assert [d.page_content for d in docs] == ["  Plain text, kept as is.\n", ""]
    assert docs[0].metadata == {"dl_meta": {"headings": ["A"]}}
