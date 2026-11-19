"""Collection names that a backend cannot use as a table name map to one it can."""

from __future__ import annotations

import hashlib
import re
import sqlite3

import pytest
from langchain_core.documents import Document

from cuga.backend.knowledge.session_provider import SessionProvider, session_collection_name
from cuga.backend.knowledge.storage.adapter import StorageBackedKnowledgeVectorStore, _table_name

pytestmark = pytest.mark.unit

_TABLE = re.compile(r"[a-z][a-z0-9_]{0,62}")
_LOOKALIKE_WORDS = ["harbor", "glacier", "invoice"]
_WORDS = [*_LOOKALIKE_WORDS, "refund", "office"]


class _Embeddings:
    def embed_documents(self, texts):
        return [self.embed_query(t) for t in texts]

    def embed_query(self, text):
        return [1.0 + text.count(word) for word in _WORDS]


def _earlier_mapping(collection: str) -> str:
    """The table the first version of the mapping gave a name it could not use as it is."""
    return f"{collection.lower()[:50]}_{hashlib.sha256(collection.encode()).hexdigest()[:12]}"


def test_valid_names_are_unchanged():
    # Existing tables keep their names, so no data moves.
    assert _table_name("kb_agent_cuga_default_0123456789ab") == "kb_agent_cuga_default_0123456789ab"


def test_mixed_case_maps_to_a_lower_case_table():
    table = _table_name("kb_agent_RunG_0123456789ab")
    assert _TABLE.fullmatch(table)
    assert table.startswith("kbh_kb_agent_rung_0123456789ab_")


def test_long_names_fit_in_63_characters():
    collection = "kb_agent_" + "a_very_long_agent_identifier_" * 3 + "0123456789ab"
    table = _table_name(collection)
    assert len(table) <= 63
    assert table == _table_name(collection)  # same table every time


def test_names_that_differ_only_in_case_get_different_tables():
    # PostgreSQL folds unquoted names to lower case and SQLite matches them without case.
    assert _table_name("kb_agent_RunG_x") != _table_name("kb_agent_runG_x")
    assert _table_name("kb_agent_RunG_x").lower() != _table_name("kb_agent_rung_x").lower()


def test_a_name_that_starts_with_a_digit_gets_a_letter():
    assert _TABLE.fullmatch(_table_name("9lives"))


@pytest.mark.parametrize(
    "collection",
    ["kb_sess_SupportChat42", "kb_sess_" + "long_thread_id_" * 4],
    ids=["upper-case", "too-long"],
)
def test_a_mapped_table_is_never_the_table_of_a_name_used_as_it_is(collection):
    mapped = _table_name(collection)
    # The table the first version mapped to is a valid name, so it now belongs to that name only ...
    earlier = _earlier_mapping(collection)
    assert _table_name(earlier) == earlier != mapped
    # ... and a collection named like the mapped table is mapped too, away from it.
    assert _table_name(mapped) != mapped


def test_no_name_used_as_it_is_starts_with_the_mapped_prefix():
    for name in ("kbh_kb_agent_x", "KBH_kb_agent_x", "kbh_"):
        assert _table_name(name) != name


def test_two_owners_in_one_tenant_get_different_tables():
    # Session ids from the review: the second was the table the first version gave the first.
    first = "SupportChat42"
    second = _earlier_mapping(session_collection_name(first)).removeprefix("kb_sess_")
    provider = SessionProvider()

    assert provider.claim_session(first, "alice", "tenant-1")
    assert provider.claim_session(second, "bob", "tenant-1")
    assert _table_name(session_collection_name(first)) != _table_name(session_collection_name(second))
    assert not provider.check_session_access(first, "bob", "tenant-1")
    assert not provider.check_session_access(second, "alice", "tenant-1")


@pytest.mark.parametrize("bad", ["kb agent", "kb;drop", "kb-agent", ""])
def test_unsafe_characters_are_still_rejected(bad):
    with pytest.raises(ValueError):
        StorageBackedKnowledgeVectorStore(bad, _Embeddings(), local_db_path="/tmp/unused.db")


@pytest.mark.parametrize("backend", ["postgres", "sqlite"])
def test_the_adapter_uses_the_mapped_table(backend):
    where = (
        {"postgres_url": "postgresql://unused"}
        if backend == "postgres"
        else {"local_db_path": "/tmp/unused.db"}
    )
    adapter = StorageBackedKnowledgeVectorStore("kb_agent_RunG_0123456789ab", _Embeddings(), **where)
    assert _TABLE.fullmatch(adapter._collection)


def test_lookalike_collections_on_sqlite_search_and_drop_separately(tmp_path):
    """An over-length name, the table the first version gave it, and a name like its new table."""
    db = str(tmp_path / "knowledge.db")
    long_name = "kb_sess_" + "long_thread_id_" * 4
    names = [long_name, _earlier_mapping(long_name), _table_name(long_name)]
    adapters = [StorageBackedKnowledgeVectorStore(n, _Embeddings(), local_db_path=db) for n in names]
    assert len({a._collection for a in adapters}) == 3
    for adapter, word in zip(adapters, _LOOKALIKE_WORDS):
        adapter.add_documents([Document(page_content=f"{word} notes", metadata={"source": word})])

    def texts(adapter):
        return [doc.page_content for doc, _ in adapter.search("notes", k=10)]

    assert [texts(a) for a in adapters] == [[f"{w} notes"] for w in _LOOKALIKE_WORDS]
    adapters[0].drop()
    assert [texts(a) for a in adapters[1:]] == [["glacier notes"], ["invoice notes"]]
    adapters[1].drop()
    assert texts(adapters[2]) == ["invoice notes"]


# --- SQLite tables of earlier versions ----------------------------------------------------------

OLD = "kb_agent_SupportBot"
TEXTS = ["the refund window is 30 days", "the office opens at nine"]


def _adapter(db, collection=OLD):
    return StorageBackedKnowledgeVectorStore(collection, _Embeddings(), local_db_path=db)


def _store_like_an_earlier_version(db):
    """Write rows the way versions before this rule did: into a table named after the collection."""
    old = _adapter(db)
    old._collection, old._old_sqlite_table = OLD, ""
    for i, text in enumerate(TEXTS):
        old.add_documents(
            [Document(page_content=text, metadata={"source": f"s{i}", "filename": f"f{i}.txt"})]
        )


def _tables(db):
    with sqlite3.connect(db) as conn:
        return {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _texts(results):
    return sorted(doc.page_content for doc, _ in results)


def test_rows_in_an_old_mixed_case_table_move_to_the_new_table(tmp_path):
    db = str(tmp_path / "knowledge.db")
    _store_like_an_earlier_version(db)
    assert {OLD, f"{OLD}__fts"} <= _tables(db)

    adapter = _adapter(db)

    assert _texts(adapter.search("refund", k=10)) == sorted(TEXTS)
    assert _texts(adapter.search_lexical("refund", k=10)) == [TEXTS[0]]
    assert {OLD, f"{OLD}__fts"}.isdisjoint(_tables(db))
    assert {adapter._collection, f"{adapter._collection}__fts"} <= _tables(db)
    # The next start finds nothing to move, so nothing doubles.
    assert _texts(_adapter(db).search("refund", k=10)) == sorted(TEXTS)
    # The same name in lower case no longer shares the table.
    assert _adapter(db, "kb_agent_supportbot").search("refund", k=10) == []


def test_keyword_search_moves_the_rows_when_it_runs_first(tmp_path):
    db = str(tmp_path / "knowledge.db")
    _store_like_an_earlier_version(db)

    assert _texts(_adapter(db).search_lexical("office", k=10)) == [TEXTS[1]]


def test_a_failed_move_leaves_the_old_table_as_it_was(tmp_path):
    db = str(tmp_path / "knowledge.db")
    _store_like_an_earlier_version(db)
    with sqlite3.connect(db) as conn:  # an FTS table the copy cannot read
        conn.execute(f"DROP TABLE {OLD}__fts")
        conn.execute(f"CREATE VIRTUAL TABLE {OLD}__fts USING fts5(chunk_text)")

    with pytest.raises(sqlite3.OperationalError):
        _adapter(db).search("refund", k=10)

    assert {OLD, f"{OLD}__fts"} <= _tables(db)
    old = _adapter(db)
    old._collection, old._old_sqlite_table = OLD, ""
    assert _texts(old.search("refund", k=10)) == sorted(TEXTS)


def test_drop_removes_an_old_table_whose_rows_never_moved(tmp_path):
    db = str(tmp_path / "knowledge.db")
    _store_like_an_earlier_version(db)

    _adapter(db).drop()

    assert not any(name.lower().startswith(OLD.lower()) for name in _tables(db))
