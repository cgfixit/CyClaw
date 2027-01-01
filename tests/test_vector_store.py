"""Unit tests for retrieval.vector_store's ChromaDB reader (_ChromaReader).

Uses a real ChromaDB PersistentClient in a tmp_path (no mocking of chromadb
itself) so these tests exercise the actual exception types the library raises,
not an assumed shape.
"""

from __future__ import annotations

import gc
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from utils.errors import IndexNotFoundError


def _cfg(chroma_path, collection_name="cyclaw_kb"):
    return {"indexing": {"chroma_path": str(chroma_path), "collection_name": collection_name}}


class TestChromaReaderMissingCollection:
    def test_missing_collection_raises_index_not_found(self, tmp_path):
        import chromadb
        from chromadb.config import Settings

        from retrieval.vector_store import get_vector_reader

        chroma_path = tmp_path / "chroma"
        # A real PersistentClient must have touched the path (chromadb creates
        # its sqlite file lazily) so _ChromaReader's Path(...).exists() check
        # passes and execution reaches the get_collection() call this test
        # targets, rather than failing earlier on a missing directory.
        chromadb.PersistentClient(path=str(chroma_path), settings=Settings(anonymized_telemetry=False))

        with pytest.raises(IndexNotFoundError, match="not found in ChromaDB"):
            get_vector_reader(_cfg(chroma_path))

    def test_unrelated_construction_error_is_not_reported_as_index_not_found(self, tmp_path, monkeypatch):
        """Narrowing the except clause to chromadb.errors.NotFoundError must not
        mask a genuinely different failure (e.g. a corrupted client) as though
        it were an ordinary missing-collection case."""
        import chromadb
        from chromadb.config import Settings

        from retrieval.vector_store import get_vector_reader

        chroma_path = tmp_path / "chroma"
        chromadb.PersistentClient(path=str(chroma_path), settings=Settings(anonymized_telemetry=False))

        def _boom(self, name):
            raise RuntimeError("simulated corrupt client state")

        # chromadb.PersistentClient is a factory function, not a class -- patch
        # the actual client class it returns.
        import chromadb.api.client

        monkeypatch.setattr(chromadb.api.client.Client, "get_collection", _boom)

        with pytest.raises(RuntimeError, match="simulated corrupt client state"):
            get_vector_reader(_cfg(chroma_path))


def _gen_cfg(tmp_path, collection_name="cyclaw_kb"):
    """A config whose bm25.json (the generation pointer) lives in tmp_path."""
    cfg = _cfg(tmp_path / "chroma", collection_name)
    cfg["indexing"]["bm25_path"] = str(tmp_path / "bm25.json")
    return cfg


def _build(cfg, rows, *, finalize=True):
    """Drive the real writer the way retrieval.indexer.build_index does; return
    the generation it wrote."""
    from retrieval.vector_store import get_vector_writer, register_generation

    writer = get_vector_writer(cfg)
    writer.reset({"model": "m", "dim": "2", "device": "cpu"})
    with closing(sqlite3.connect(cfg["indexing"]["bm25_path"] + ".lock")) as lock, lock:
        register_generation(lock, cfg, writer)
    writer.add(
        [f"chunk_{i}" for i in range(len(rows))],
        list(rows),
        [[1.0, 0.0]] * len(rows),
        [{"source": "s.md", "chunk_id": i} for i in range(len(rows))],
    )
    if finalize:
        writer.finalize()
    writer.close()
    return writer.generation


def _publish(cfg, generation):
    """What build_index's atomic bm25.json replace does for the vector leg."""
    Path(cfg["indexing"]["bm25_path"]).write_text(json.dumps({"vector_collection": generation}), encoding="utf-8")


def _texts(reader):
    return [hit["text"] for hit in reader.query([1.0, 0.0], 5)]


def _collections(cfg):
    import chromadb
    from chromadb.config import Settings

    client = chromadb.PersistentClient(
        path=cfg["indexing"]["chroma_path"], settings=Settings(anonymized_telemetry=False)
    )
    return {c.name for c in client.list_collections()}


class TestChromaGenerations:
    """POST /index/build rebuilds inside the serving process. Each build writes
    its own generation and bm25.json names the one it was built with, so a
    reader always queries the vectors that match its BM25 leg."""

    def test_live_reader_stays_on_its_generation_through_a_rebuild(self, tmp_path):
        from retrieval.vector_store import get_vector_reader

        cfg = _gen_cfg(tmp_path)
        old = _build(cfg, ["old"])
        _publish(cfg, old)
        live = get_vector_reader(cfg, old)

        new = _build(cfg, ["new"])
        assert new != old
        # Codex P1 on #1450: the staging swap re-pointed this reader at the new
        # vectors while its retriever still held the old BM25 leg.
        assert _texts(live) == ["old"]
        _publish(cfg, new)
        assert _texts(live) == ["old"]
        assert _texts(get_vector_reader(cfg, new)) == ["new"]

    def test_unpublished_build_never_goes_live(self, tmp_path):
        """A build that fails after its vectors are written (the BM25 write)
        leaves the previous pair live, and the next build retires the orphan."""
        from retrieval.vector_store import get_vector_reader

        cfg = _gen_cfg(tmp_path)
        live = _build(cfg, ["v1"])
        _publish(cfg, live)
        orphan = _build(cfg, ["v2"])
        assert _texts(get_vector_reader(cfg, live)) == ["v1"]

        building = _build(cfg, ["v3"], finalize=False)
        assert _collections(cfg) == {live, building}
        assert orphan not in _collections(cfg)

    def test_retirement_waits_for_the_last_reader(self, tmp_path):
        from retrieval.vector_store import get_vector_reader

        cfg = _gen_cfg(tmp_path)
        first = _build(cfg, ["v1"])
        _publish(cfg, first)
        stale_reader = get_vector_reader(cfg, first)
        another_reader = get_vector_reader(cfg, first)
        second = _build(cfg, ["v2"])
        _publish(cfg, second)
        third = _build(cfg, ["v3"])
        assert _texts(stale_reader) == ["v1"]
        assert _collections(cfg) == {first, second, third}
        stale_reader.close()
        _publish(cfg, third)
        fourth = _build(cfg, ["v4"])
        assert _texts(another_reader) == ["v1"]
        assert _collections(cfg) == {first, third, fourth}
        another_reader.close()
        _publish(cfg, fourth)
        fifth = _build(cfg, ["v5"])
        assert _collections(cfg) == {fourth, fifth}

    def test_recreated_collection_is_not_the_one_we_owned(self, tmp_path):
        import chromadb
        from chromadb.config import Settings

        cfg = _gen_cfg(tmp_path)
        original = _build(cfg, ["v1"])
        _publish(cfg, original)
        _publish(cfg, _build(cfg, ["v2"]))
        client = chromadb.PersistentClient(
            path=cfg["indexing"]["chroma_path"], settings=Settings(anonymized_telemetry=False)
        )
        client.delete_collection(original)
        replacement = client.create_collection(original)
        _build(cfg, ["v3"])
        assert client.get_collection(original).id == replacement.id

    def test_interrupted_collection_retirement_is_retried(self, tmp_path):
        import chromadb
        from chromadb.config import Settings

        cfg = _gen_cfg(tmp_path)
        _publish(cfg, _build(cfg, ["old"]))
        second = _build(cfg, ["current"])
        _publish(cfg, second)
        client = chromadb.PersistentClient(
            path=cfg["indexing"]["chroma_path"], settings=Settings(anonymized_telemetry=False)
        )
        with patch.object(type(client), "delete_collection", side_effect=RuntimeError("interrupted")):
            third = _build(cfg, ["third"])
        assert len(_collections(cfg)) == 3
        _publish(cfg, third)
        fourth = _build(cfg, ["fourth"])
        assert _collections(cfg) == {third, fourth}

    @pytest.mark.parametrize("failing_read", [None, 1, 2])
    def test_retirement_removes_only_its_own_vector_folder(self, tmp_path, monkeypatch, failing_read):
        """Chroma drops a collection's catalog rows but leaves its HNSW folder, so
        every rebuild leaked one. A catalog that cannot be read, before or after
        the drop, must not authorize any deletion."""
        import chromadb
        from chromadb.api.shared_system_client import SharedSystemClient
        from chromadb.config import Settings

        from retrieval.vector_store import _ChromaWriter, get_vector_reader

        rows = [f"r{i}" for i in range(1100)]  # Chroma flushes a folder's data at 1000.
        cfg = _gen_cfg(tmp_path)
        root = Path(cfg["indexing"]["chroma_path"])
        client = chromadb.PersistentClient(path=str(root), settings=Settings(anonymized_telemetry=False))
        neighbour = client.create_collection("neighbour")
        neighbour.add(ids=rows, embeddings=[[1.0, 0.0]] * len(rows))
        (root / "not-ours").mkdir()
        foreign = {p for p in root.iterdir() if p.is_dir()}

        _publish(cfg, _build(cfg, rows))
        retired_folder = {p for p in root.iterdir() if p.is_dir()} - foreign
        assert len(retired_folder) == 1
        live = _build(cfg, rows)
        _publish(cfg, live)

        real, reads = _ChromaWriter._segment_dirs, []

        def _read(self, identity):
            reads.append(identity)
            return None if len(reads) == failing_read else real(self, identity)

        monkeypatch.setattr(_ChromaWriter, "_segment_dirs", _read)
        # Stand in for a fresh cyclaw-index process: Chroma keeps folders this
        # process used open, and Windows refuses to delete open files.
        del client, neighbour
        SharedSystemClient.clear_system_cache()
        gc.collect()
        _build(cfg, rows)

        left = {p for p in root.iterdir() if p.is_dir()}
        assert (retired_folder <= left) is (failing_read is not None)
        assert foreign <= left
        assert len(_texts(get_vector_reader(cfg, live))) == 5
        client = chromadb.PersistentClient(path=str(root), settings=Settings(anonymized_telemetry=False))
        assert client.get_collection("neighbour").count() == len(rows)

    def test_interrupted_build_does_not_restore_retired_ownership(self, tmp_path):
        """A killed embedder cannot restore a stale row after removing the reader pin."""
        from retrieval.vector_store import get_vector_writer, register_generation

        cfg = _gen_cfg(tmp_path)
        old = _build(cfg, ["old"])
        _publish(cfg, old)
        current = _build(cfg, ["current"])
        _publish(cfg, current)
        database = cfg["indexing"]["bm25_path"] + ".lock"
        with closing(get_vector_writer(cfg)) as writer, closing(sqlite3.connect(database)) as lock:
            writer.reset()
            register_generation(lock, cfg, writer)
            candidate = writer.generation
            # Closing without a commit rolls back any pending bookkeeping.
        assert _collections(cfg) == {current, candidate}
        with closing(sqlite3.connect(database)) as lock:
            assert {row[0] for row in lock.execute("SELECT name FROM vector_ownership")} == {current, candidate}

    def test_existing_pin_cannot_be_removed_by_failed_registration(self, tmp_path):
        from retrieval.vector_store import _pin_path, discard_unpublished, get_vector_writer, register_generation

        cfg = _gen_cfg(tmp_path)
        manifest = Path(cfg["indexing"]["bm25_path"])
        with closing(get_vector_writer(cfg)) as writer, closing(sqlite3.connect(str(manifest) + ".lock")) as lock:
            writer.reset()
            pin = _pin_path(manifest, writer.generation)
            pin.touch()
            with pytest.raises(FileExistsError):
                register_generation(lock, cfg, writer)
            discard_unpublished(lock, manifest, writer)
            assert pin.exists()

    def test_unreadable_bm25_keeps_every_generation(self, tmp_path):
        cfg = _gen_cfg(tmp_path)
        first = _build(cfg, ["v1"])
        _publish(cfg, first)
        (tmp_path / "bm25.json").write_text("{not json", encoding="utf-8")
        second = _build(cfg, ["v2"])
        assert _collections(cfg) == {first, second}

    def test_unowned_legacy_and_generated_collections_survive_rebuilds(self, tmp_path):
        import chromadb
        from chromadb.config import Settings

        from retrieval.vector_store import get_vector_reader

        cfg = _gen_cfg(tmp_path)
        client = chromadb.PersistentClient(
            path=cfg["indexing"]["chroma_path"], settings=Settings(anonymized_telemetry=False)
        )
        client.create_collection("cyclaw_kb").add(
            ids=["a"], documents=["legacy"], embeddings=[[1.0, 0.0]],
            metadatas=[{"source": "s.md", "chunk_id": 0}],
        )
        client.create_collection("cyclaw_kb_staging")
        client.create_collection("cyclaw_kb__gen_123456789abc")
        unowned = _collections(cfg)
        (tmp_path / "bm25.json").write_text(json.dumps({"chunks": []}), encoding="utf-8")

        first = _build(cfg, ["v1"])
        # A bm25.json without the key was built with the fixed name, so that
        # collection is live and a reader with no name still opens it.
        assert _collections(cfg) == unowned | {first}
        assert _texts(get_vector_reader(cfg)) == ["legacy"]

        _publish(cfg, first)
        second = _build(cfg, ["v2"])
        _publish(cfg, second)
        third = _build(cfg, ["v3"])
        assert _collections(cfg) == unowned | {second, third}
        assert _texts(get_vector_reader(cfg)) == ["legacy"]

    def test_generation_carries_the_fingerprint(self, tmp_path):
        from retrieval.vector_store import get_vector_reader

        cfg = _gen_cfg(tmp_path)
        generation = _build(cfg, ["only"])
        assert get_vector_reader(cfg, generation).fingerprint() == {"model": "m", "dim": "2", "device": "cpu"}

    def test_longest_valid_collection_name_still_builds(self, tmp_path):
        """Codex P2 on #1450: a 505-512 char name is valid, and a fixed suffix
        pushed the build collection past Chroma's 512-char limit."""
        from retrieval.vector_store import get_vector_reader

        cfg = _gen_cfg(tmp_path, collection_name="k" * 512)
        first = _build(cfg, ["v1"])
        assert len(first) <= 512
        _publish(cfg, first)
        second = _build(cfg, ["v2"])
        assert _collections(cfg) == {first, second}
        assert _texts(get_vector_reader(cfg, second)) == ["v2"]


@pytest.mark.parametrize("rows", [1, 3])
def test_small_chroma_build_persists_before_publication(test_config, tmp_path, rows):
    """An in-memory query can pass until another collection evicts this HNSW index."""
    from retrieval import indexer

    cfg, config_path = test_config
    corpus = tmp_path / "tiny"
    corpus.mkdir()
    for i in range(rows):
        (corpus / f"{i}.md").write_text(f"document {i}", encoding="utf-8")
    cfg["corpus"]["path"] = str(corpus)
    cfg["indexing"]["batch_size"] = 1
    Path(config_path).write_text(json.dumps(cfg), encoding="utf-8")
    root = Path(cfg["indexing"]["chroma_path"])
    publish = indexer._publish_manifest

    def check_snapshot(path, payload, lock):
        assert len(payload["chunks"]) == rows
        # Fresh store, one generation. Check presence only; never deserialize it.
        snapshots = list(root.glob("*/index_metadata.pickle"))
        assert len(snapshots) == 1 and snapshots[0].stat().st_size > 0
        return publish(path, payload, lock)

    with (
        patch("retrieval.indexer.get_embeddings_batch", return_value=[[1.0, 0.0]]),
        patch("retrieval.indexer._publish_manifest", side_effect=check_snapshot) as checked,
    ):
        indexer.build_index(config_path)
    checked.assert_called_once()


def test_builds_sharing_a_chroma_namespace_only_retire_their_own_vectors(test_config, tmp_path):
    """Even an unsuccessful second build must leave both kinds of reader working."""
    from retrieval.hybrid_search import HybridRetriever
    from retrieval.indexer import build_index

    cfg, _ = test_config
    manifest = Path(cfg["indexing"]["bm25_path"])

    def library(name, target):
        corpus = tmp_path / name
        corpus.mkdir()
        (corpus / "a.md").write_text(name, encoding="utf-8")
        cfg["corpus"]["path"] = str(corpus)
        cfg["indexing"]["bm25_path"] = str(target)
        path = tmp_path / f"{name}.yaml"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return str(path)

    with (
        patch("retrieval.indexer.get_embeddings_batch", return_value=[[1.0, 0.0]]) as embed,
        patch("retrieval.hybrid_search.get_embedding", return_value=[1.0, 0.0]),
    ):
        original = library("alpha", manifest)
        build_index(original)
        before = manifest.read_bytes()
        with closing(HybridRetriever(original)) as serving:
            other = tmp_path / "other.json"
            cfg["indexing"]["batch_size"] = 1
            path = library("beta", other)
            (tmp_path / "beta" / "b.md").write_text("another document", encoding="utf-8")
            original_names = _collections(cfg)
            for _ in range(2):
                embed.side_effect = [[[1.0, 0.0]], RuntimeError("embedding failed")]
                with pytest.raises(RuntimeError, match="embedding failed"):
                    build_index(path)
                assert _collections(cfg) == original_names
            assert not other.exists()
            assert [h.text for h in serving.semantic_search("alpha")] == ["alpha"]
            with closing(HybridRetriever(original)) as fresh:
                assert [h.text for h in fresh.semantic_search("alpha")] == ["alpha"]
            embed.side_effect = None
            build_index(path)
            build_index(path)
            assert manifest.read_bytes() == before
            assert [h.text for h in serving.semantic_search("alpha")] == ["alpha"]
            with closing(HybridRetriever(original)) as fresh, closing(HybridRetriever(path)) as second:
                assert [h.text for h in fresh.semantic_search("alpha")] == ["alpha"]
                assert {h.text for h in second.semantic_search("beta")} == {"beta", "another document"}
            assert len(_collections(cfg)) == 3  # A, B and the generation B just replaced


def test_reader_using_manifest_alias_pins_the_original(test_config, tmp_path):
    from retrieval.hybrid_search import HybridRetriever
    from retrieval.indexer import build_index

    cfg, path = test_config
    corpus = tmp_path / "content"
    corpus.mkdir()
    doc = corpus / "one.md"
    doc.write_text("old", encoding="utf-8")
    cfg["corpus"]["path"] = str(corpus)
    Path(path).write_text(json.dumps(cfg), encoding="utf-8")
    with (
        patch("retrieval.indexer.get_embeddings_batch", return_value=[[1.0, 0.0]]),
        patch("retrieval.hybrid_search.get_embedding", return_value=[1.0, 0.0]),
    ):
        build_index(path)
        alias = tmp_path / "links" / "current.json"
        alias.parent.mkdir()
        try:
            alias.symlink_to(cfg["indexing"]["bm25_path"])
        except OSError:
            pytest.skip("file symlinks unavailable")
        cfg["indexing"]["bm25_path"] = str(alias)
        alias_cfg = tmp_path / "alias.yaml"
        alias_cfg.write_text(json.dumps(cfg), encoding="utf-8")
        with closing(HybridRetriever(str(alias_cfg))) as reader:
            doc.write_text("new", encoding="utf-8")
            build_index(path)
            build_index(path)
            assert [h.text for h in reader.semantic_search("old")] == ["old"]


def test_reader_reopens_both_legs_if_retired_during_open(test_config, tmp_path):
    from retrieval.hybrid_search import HybridRetriever
    from retrieval.indexer import build_index
    from retrieval.vector_store import get_vector_reader

    cfg, path = test_config
    corpus = tmp_path / "changing"
    corpus.mkdir()
    doc = corpus / "file.md"
    cfg["corpus"]["path"] = str(corpus)
    Path(path).write_text(json.dumps(cfg), encoding="utf-8")
    doc.write_text("first", encoding="utf-8")

    def pause_before_pin(config, name):
        if name != original:
            return get_vector_reader(config, name)
        for value in ("second", "third"):
            doc.write_text(value, encoding="utf-8")
            build_index(path)
        return get_vector_reader(config, name)

    with (
        patch("retrieval.indexer.get_embeddings_batch", return_value=[[1.0, 0.0]]),
        patch("retrieval.hybrid_search.get_embedding", return_value=[1.0, 0.0]),
    ):
        build_index(path)
        original = json.loads(Path(cfg["indexing"]["bm25_path"]).read_bytes())["vector_collection"]
        with (
            patch("retrieval.hybrid_search.get_vector_reader", side_effect=pause_before_pin),
            closing(HybridRetriever(path)) as reader,
        ):
            assert reader.bm25_chunks == ["third"]
            assert [h.text for h in reader.semantic_search("third")] == ["third"]


def test_busy_ownership_database_cannot_publish_or_unlock_early(test_config, tmp_path):
    import os

    from retrieval.indexer import build_index

    cfg, path = test_config
    manifest = Path(cfg["indexing"]["bm25_path"])
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    doc = corpus / "one.md"
    doc.write_text("first", encoding="utf-8")
    cfg["corpus"]["path"] = str(corpus)
    Path(path).write_text(json.dumps(cfg), encoding="utf-8")
    replace = os.replace

    def race_at_publication(src, dst):
        with pytest.raises(RuntimeError, match="Another index build"):
            build_index(path)
        replace(src, dst)

    with patch("retrieval.indexer.get_embeddings_batch", return_value=[[1.0, 0.0]]):
        build_index(path)
        before = manifest.read_bytes()
        doc.write_text("second", encoding="utf-8")
        with closing(sqlite3.connect(str(manifest) + ".lock")) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM sqlite_master").fetchall()
            with pytest.raises(RuntimeError, match="Another index build"):
                build_index(path)
            assert manifest.read_bytes() == before
        with patch("retrieval.indexer.os.replace", side_effect=race_at_publication):
            build_index(path)
        assert json.loads(manifest.read_bytes())["chunks"] == ["second"]


def test_copying_a_manifest_and_its_lock_cannot_transfer_cleanup_rights(tmp_path):
    from retrieval.vector_store import get_vector_reader

    cfg = _gen_cfg(tmp_path)
    first = _build(cfg, ["old"])
    _publish(cfg, first)
    second = _build(cfg, ["active"])
    # A copy taken before publication names the previous generation. Its
    # stale view must never authorize deleting the original's new one.
    other = _gen_cfg(tmp_path)
    other["indexing"]["bm25_path"] = str(tmp_path / "copy.json")
    for suffix in ("", ".lock"):
        shutil.copyfile(cfg["indexing"]["bm25_path"] + suffix, other["indexing"]["bm25_path"] + suffix)
    _publish(cfg, second)
    _build(other, ["copy"])
    assert _texts(get_vector_reader(cfg, second)) == ["active"]


def test_failed_bm25_write_keeps_both_legs_on_one_build(test_config, tmp_path):
    """Codex P1 on #1450, end to end: a rebuild that fails after its vectors
    are written (the BM25 write) must not leave a retriever, serving or fresh,
    fusing the new vectors with the old BM25 leg."""
    from retrieval.hybrid_search import HybridRetriever
    from retrieval.indexer import build_index

    cfg, config_path = test_config
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    cfg["corpus"]["path"] = str(corpus)
    Path(config_path).write_text(json.dumps(cfg), encoding="utf-8")
    doc = corpus / "a.md"

    embed = patch("retrieval.indexer.get_embeddings_batch", side_effect=lambda chunks, _p: [[1.0, 0.0]] * len(chunks))
    query = patch("retrieval.hybrid_search.get_embedding", return_value=[1.0, 0.0])
    with embed, query:
        doc.write_text("alpha old", encoding="utf-8")
        build_index(config_path)
        serving = HybridRetriever(config_path)

        doc.write_text("alpha new", encoding="utf-8")
        with (
            patch("retrieval.indexer.os.replace", side_effect=OSError("disk full")),
            pytest.raises(OSError, match="disk full"),
        ):
            build_index(config_path)

        assert [h.text for h in serving.semantic_search("alpha")] == ["alpha old"]
        assert [h.text for h in HybridRetriever(config_path).semantic_search("alpha")] == ["alpha old"]
