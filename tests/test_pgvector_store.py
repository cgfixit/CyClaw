"""Live pgvector-backend tests for retrieval.vector_store.

Exercises the pgvector write (`_PgVectorWriter`) and query (`_PgVectorReader`)
paths against a real Postgres+pgvector service. SKIPPED unless CYCLAW_DB_URL points
at a reachable Postgres with the ``vector`` extension available — so the default
ChromaDB suite stays green with zero extra deps, and the `postgres-backend` CI job
runs these for real.

Uses hand-built unit embeddings (no sentence-transformers model needed) so the test
is fast and deterministic: it verifies the cosine ORDER BY and the `1 - distance`
score mapping reproduce ChromaDB's ranking, plus metadata round-trip. The
model-swap case runs the same indexer and retriever checks as ChromaDB.
"""

import json
import math
import os
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

import pytest

from retrieval.vector_store import get_vector_reader, get_vector_writer, register_generation
from utils.errors import IndexNotFoundError

DSN = os.environ.get("CYCLAW_DB_URL")
pytestmark = pytest.mark.skipif(
    not (DSN and DSN.startswith("postgres")),
    reason="CYCLAW_DB_URL not set to a Postgres DSN; skipping live pgvector tests",
)

DIM = 384


def test_pgvector_warm_model_swap(fresh_store, test_config, tmp_path, monkeypatch):
    from tests.test_embeddings import check_warm_model_swap

    check_warm_model_swap(test_config, tmp_path, monkeypatch, "pgvector")


def _unit(vec):
    n = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / n for x in vec]


def _vec(*nonzero):
    """Build a DIM-length vector from (index, value) pairs, then L2-normalize."""
    v = [0.0] * DIM
    for i, val in nonzero:
        v[i] = val
    return _unit(v)


def _cfg(bm25_path=None):
    cfg = {
        "models": {"embeddings": {"dim": DIM}},
        "indexing": {"vector_backend": "pgvector", "database_url": None},
    }
    if bm25_path is not None:
        cfg["indexing"]["bm25_path"] = str(bm25_path)
    return cfg


@pytest.fixture
def fresh_store(monkeypatch):
    """Use a private schema even if the configured database already contains libraries."""
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from utils.personality_db import _harden_pg_conninfo

    schema = "cyclaw_test_" + uuid.uuid4().hex
    with psycopg.connect(_harden_pg_conninfo(DSN), autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            options = conninfo_to_dict(DSN).get("options", "")
            scoped = make_conninfo(DSN, options=f"{options} -c search_path={schema},public")
            monkeypatch.setenv("CYCLAW_VECTOR_DB_URL", scoped)
            yield scoped
        finally:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def _build(cfg, text):
    """One build, the way retrieval.indexer.build_index drives the writer."""
    writer = get_vector_writer(cfg)
    try:
        writer.reset()
        if "bm25_path" in cfg["indexing"]:
            with closing(sqlite3.connect(cfg["indexing"]["bm25_path"] + ".lock")) as lock, lock:
                register_generation(lock, cfg, writer)
        writer.add(["chunk_0"], [text], [_vec((0, 1.0))], [{"source": "x.md", "chunk_id": 0, "stem_tags": "[]"}])
        writer.finalize()
    finally:
        writer.close()
    return writer.generation


def _publish(cfg, generation):
    """What build_index's atomic bm25.json replace does for the vector leg."""
    Path(cfg["indexing"]["bm25_path"]).write_text(json.dumps({"vector_collection": generation}), encoding="utf-8")


def _texts(reader):
    return [h["text"] for h in reader.query(_vec((0, 1.0)), k=10)]


def test_pgvector_index_and_rank(fresh_store):
    cfg = _cfg()
    # Three chunks at increasing cosine distance from the query direction e0.
    near = _vec((0, 1.0))                 # cos = 1.0 with query
    mid = _vec((0, 0.6), (1, 0.8))        # cos ~ 0.6
    far = _vec((1, 1.0))                  # cos = 0.0
    docs = ["near doc", "mid doc", "far doc"]
    embeddings = [near, mid, far]
    metadatas = [
        {"source": "a.md", "chunk_id": 0, "source_sha256": "a" * 64, "stem_tags": '["near"]'},
        {"source": "b.md", "chunk_id": 1, "source_sha256": "b" * 64, "stem_tags": '["mid"]'},
        {"source": "c.md", "chunk_id": 2, "source_sha256": "c" * 64, "stem_tags": '["far"]'},
    ]

    writer = get_vector_writer(cfg)
    try:
        writer.reset()
        writer.add(["chunk_0", "chunk_1", "chunk_2"], docs, embeddings, metadatas)
        writer.finalize()
    finally:
        writer.close()

    reader = get_vector_reader(cfg, writer.generation)
    try:
        hits = reader.query(_vec((0, 1.0)), k=3)
    finally:
        reader.close()

    assert [h["text"] for h in hits] == ["near doc", "mid doc", "far doc"], "cosine ranking order"
    # score = 1 - cosine_distance = cosine similarity; descending.
    scores = [h["score"] for h in hits]
    assert scores == sorted(scores, reverse=True)
    assert math.isclose(scores[0], 1.0, abs_tol=1e-4), "identical direction → score ~1.0"
    # metadata round-trips (stem_tags parsed back to a list).
    assert hits[0]["source"] == "a.md" and hits[0]["chunk_id"] == 0
    assert hits[0]["source_sha256"] == "a" * 64
    assert hits[0]["stem_tags"] == ["near"]


def test_pgvector_reader_missing_table_raises(fresh_store):
    from utils.errors import IndexNotFoundError

    with pytest.raises(IndexNotFoundError):
        get_vector_reader(_cfg(), "kb_chunks_g" + uuid.uuid4().hex[:12])


def test_pgvector_reader_missing_table_does_not_leak_the_connection(fresh_store):
    """__init__ raises before returning, so nothing else can reach self.close()
    to release the connection self._connection() opened -- it must close it
    itself before raising. Verified against pg_stat_activity, not by inspecting
    a private attribute, so this catches a regression even if the internal
    close-before-raise call is refactored away."""
    import psycopg

    from utils.errors import IndexNotFoundError
    from utils.personality_db import _harden_pg_conninfo

    def _cyclaw_connection_count():
        with psycopg.connect(_harden_pg_conninfo(DSN), autocommit=True) as conn:
            return conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE application_name = 'cyclaw'"
            ).fetchone()[0]

    baseline = _cyclaw_connection_count()
    for _ in range(5):
        with pytest.raises(IndexNotFoundError):
            get_vector_reader(_cfg(), "kb_chunks_g" + uuid.uuid4().hex[:12])
    assert _cyclaw_connection_count() <= baseline


def test_pgvector_reader_handles_legacy_rows_without_source_hash(fresh_store, tmp_path):
    import psycopg
    from pgvector.psycopg import register_vector

    from utils.personality_db import _harden_pg_conninfo

    with psycopg.connect(_harden_pg_conninfo(fresh_store), autocommit=True) as conn:
        register_vector(conn)
        conn.execute(
            "CREATE TABLE kb_chunks ("
            "id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,"
            "source TEXT NOT NULL,"
            "chunk_id INT NOT NULL,"
            "content TEXT NOT NULL,"
            "stem_tags TEXT NOT NULL DEFAULT '[]',"
            f"embedding vector({DIM}) NOT NULL"
            ")"
        )
        conn.execute(
            "INSERT INTO kb_chunks (source, chunk_id, content, stem_tags, embedding) "
            "VALUES (%s, %s, %s, %s, %s)",
            ("legacy.md", 0, "legacy doc", "[]", _vec((0, 1.0))),
        )

    cfg = _cfg(tmp_path / "bm25.json")
    _publish(cfg, _build(cfg, "first"))
    _publish(cfg, _build(cfg, "second"))
    _build(cfg, "third")
    reader = get_vector_reader(cfg)
    try:
        hits = reader.query(_vec((0, 1.0)), k=1)
    finally:
        reader.close()

    assert hits[0]["source"] == "legacy.md"
    assert hits[0]["source_sha256"] == ""


def test_pgvector_reset_accepts_and_ignores_fingerprint(fresh_store):
    # pgvector has no per-collection metadata slot to stamp a fingerprint into
    # (unlike _ChromaWriter) -- reset() must still accept the same optional
    # `fingerprint` argument indexer.py now always passes, and simply ignore it.
    cfg = _cfg()
    md = [{"source": "x.md", "chunk_id": 0, "stem_tags": "[]"}]
    writer = get_vector_writer(cfg)
    try:
        writer.reset({"model": "all-MiniLM-L6-v2", "dim": "384", "device": "cpu"})
        writer.add(["chunk_0"], ["first"], [_vec((0, 1.0))], md)
        writer.finalize()
    finally:
        writer.close()

    reader = get_vector_reader(cfg, writer.generation)
    try:
        hits = reader.query(_vec((0, 1.0)), k=10)
    finally:
        reader.close()
    assert len(hits) == 1 and hits[0]["text"] == "first"
    assert not hasattr(reader, "fingerprint")


def test_pgvector_failed_reset_leaves_no_partial_table(fresh_store, monkeypatch):
    import psycopg

    from utils.personality_db import _harden_pg_conninfo

    monkeypatch.setattr("retrieval.vector_store._generation_token", lambda: "123456789abc")
    with psycopg.connect(_harden_pg_conninfo(fresh_store), autocommit=True) as conn:
        conn.execute("CREATE TABLE kb_chunks_g123456789abc_src (id int)")
        with closing(get_vector_writer(_cfg())) as writer, pytest.raises(psycopg.errors.DuplicateTable):
            writer.reset()
        assert conn.execute("SELECT to_regclass('kb_chunks_g123456789abc')").fetchone()[0] is None
        assert conn.execute("SELECT to_regclass('kb_chunks_g123456789abc_src')").fetchone()[0] is not None


def test_pgvector_rebuild_writes_a_fresh_generation(fresh_store, tmp_path):
    """The next build reclaims its own retired tables in a shared schema."""
    cfg = _cfg(tmp_path / "bm25.json")
    other = _cfg(tmp_path / "other.json")
    foreign = _build(other, "other library")
    _publish(other, foreign)
    unowned = _build(_cfg(), "pre-upgrade generation")
    first = _build(cfg, "first")
    _publish(cfg, first)
    second = _build(cfg, "second")
    assert first != second
    reader = get_vector_reader(cfg, second)
    try:
        assert _texts(reader) == ["second"]
    finally:
        reader.close()
    _publish(cfg, second)
    _build(cfg, "third")
    with pytest.raises(IndexNotFoundError):
        get_vector_reader(cfg, first)
    with closing(get_vector_reader(other, foreign)) as reader:
        assert _texts(reader) == ["other library"]
    with closing(get_vector_reader(cfg, unowned)) as reader:
        assert _texts(reader) == ["pre-upgrade generation"]


def test_pgvector_live_reader_stays_on_its_generation(fresh_store, tmp_path):
    """POST /index/build rebuilds inside the serving process. A live reader
    must keep querying the vectors built with its BM25 leg: the #1450
    staging swap re-pointed it at the new table mid-build (Codex P1)."""
    cfg = _cfg(tmp_path / "bm25.json")
    old = _build(cfg, "old")
    _publish(cfg, old)
    live = get_vector_reader(cfg, old)
    try:
        new = _build(cfg, "new")
        assert _texts(live) == ["old"]
        _publish(cfg, new)
        assert _texts(live) == ["old"]
        fresh = get_vector_reader(cfg, new)
        try:
            assert _texts(fresh) == ["new"]
        finally:
            fresh.close()
        # Every generation owns its constraint/index names, so repeated
        # builds never reuse one (the #1450 rename left the live table with
        # the staging table's primary-key name).
        _build(cfg, "third")
        assert _texts(live) == ["old"]
    finally:
        live.close()
    _build(cfg, "fourth")
    with pytest.raises(IndexNotFoundError):
        get_vector_reader(cfg, old)


def test_pgvector_recreated_table_is_not_the_one_we_owned(fresh_store, tmp_path):
    import psycopg
    from psycopg import sql

    from utils.personality_db import _harden_pg_conninfo

    cfg = _cfg(tmp_path / "bm25.json")
    first = _build(cfg, "old")
    _publish(cfg, first)
    _publish(cfg, _build(cfg, "new"))
    name = sql.Identifier(first)
    with psycopg.connect(_harden_pg_conninfo(fresh_store), autocommit=True) as conn:
        conn.execute(sql.SQL("DROP TABLE {}").format(name))
        conn.execute(sql.SQL("CREATE TABLE {} (sentinel int)").format(name))
        _build(cfg, "third")
        assert conn.execute("SELECT to_regclass(%s)", (first,)).fetchone()[0] is not None


def test_pgvector_reader_rejects_a_table_name_it_did_not_write(fresh_store):
    with pytest.raises(IndexNotFoundError, match="not one this indexer writes"):
        get_vector_reader(_cfg(), "kb_chunks; DROP TABLE users")


def test_pgvector_reader_reconnects_after_the_server_drops_the_connection(fresh_store):
    """A connection the server dropped used to stay cached, so every later
    query failed and retrieval stayed keyword-only until the process restarted.
    Only the query that finds the dropped connection fails now."""
    import psycopg

    from utils.personality_db import _harden_pg_conninfo

    cfg = _cfg()
    generation = _build(cfg, "survives a reconnect")
    reader = get_vector_reader(cfg, generation)
    try:
        assert _texts(reader) == ["survives a reconnect"]
        pid = reader._connection().info.backend_pid
        with psycopg.connect(_harden_pg_conninfo(DSN), autocommit=True) as admin:
            # The 5000 ms timeout makes the call wait until the backend is gone.
            admin.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
        with pytest.raises(psycopg.OperationalError):
            _texts(reader)
        assert _texts(reader) == ["survives a reconnect"]
        assert reader._connection().info.backend_pid != pid
    finally:
        reader.close()
