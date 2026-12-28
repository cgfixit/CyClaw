"""Unit tests for retrieval.indexer chunking and config validation.

Covers chunk_document edge cases and the build_index fail-fast guards that
reject chunking misconfiguration before a corrupt index can be written.
"""

import hashlib
import json
import os
from unittest.mock import MagicMock, patch

import pytest
import yaml

from retrieval import indexer
from retrieval.indexer import chunk_document, build_index, load_corpus


class TestChunkDocument:
    def test_empty_text_returns_no_chunks(self):
        assert chunk_document("") == []
        assert chunk_document("   ") == []

    def test_single_window_when_text_fits(self):
        text = "alpha beta gamma"
        chunks = chunk_document(text, chunk_size=512, overlap=50)
        assert chunks == ["alpha beta gamma"]

    def test_normal_chunk_count_and_overlap(self):
        # 10 words, size=4, overlap=2 -> stride 2 -> starts at 0,2,4,6 = 4 chunks.
        # (A naive start-at-8 window would be "w8 w9", a strict subset of the
        # w6..w9 window before it -- chunk_document stops once a window
        # already reaches the end rather than emitting that duplicate tail.)
        words = [f"w{i}" for i in range(10)]
        chunks = chunk_document(" ".join(words), chunk_size=4, overlap=2)
        assert len(chunks) == 4
        assert chunks[0] == "w0 w1 w2 w3"
        # Overlap: each chunk shares its first two words with the previous tail.
        assert chunks[1] == "w2 w3 w4 w5"
        assert chunks[-1] == "w6 w7 w8 w9"

    def test_final_window_reaching_document_end_is_not_duplicated(self):
        """Regression: len(words) % step landing within `overlap` of a step
        boundary used to emit a trailing chunk that is a strict subset of the
        chunk before it -- same chunk_id-worthy content indexed twice (its own
        embedding, its own BM25 document). A window already reaching the end
        of the document must be the last one emitted."""
        words = [f"w{i}" for i in range(512)]  # shipped chunk_size, exact boundary
        chunks = chunk_document(" ".join(words), chunk_size=512, overlap=50)
        assert len(chunks) == 1
        assert chunks[0] == " ".join(words)

    def test_no_overlap_partitions_exactly(self):
        words = [f"w{i}" for i in range(6)]
        chunks = chunk_document(" ".join(words), chunk_size=3, overlap=0)
        assert chunks == ["w0 w1 w2", "w3 w4 w5"]

    def test_rejects_overlap_ge_chunk_size_when_called_directly(self):
        # Direct callers (not just build_index) must fail loudly rather than
        # silently degrade to a one-word stride and explode the corpus.
        with pytest.raises(ValueError, match="overlap .* must be < chunk_size"):
            chunk_document("a b c d", chunk_size=4, overlap=4)
        with pytest.raises(ValueError, match="overlap .* must be < chunk_size"):
            chunk_document("a b c d", chunk_size=4, overlap=10)

    def test_rejects_chunk_size_below_one(self):
        with pytest.raises(ValueError, match="chunk_size must be >= 1"):
            chunk_document("a b c", chunk_size=0, overlap=0)

    def test_rejects_negative_overlap_when_called_directly(self):
        # step = chunk_size - overlap > chunk_size, so windows skip words silently.
        with pytest.raises(ValueError, match="overlap must be >= 0"):
            chunk_document("a b c d e", chunk_size=3, overlap=-2)


class TestBuildIndexValidation:
    def _write_config(self, tmp_path, chunk_size, chunk_overlap, batch_size=10):
        cfg = {
            "corpus": {"path": str(tmp_path / "corpus"), "extensions": [".md"]},
            "indexing": {
                "chroma_path": str(tmp_path / "chroma"),
                "bm25_path": str(tmp_path / "bm25.json"),
                "collection_name": "test_kb",
                "chunk_size": chunk_size,
                "chunk_overlap": chunk_overlap,
                "batch_size": batch_size,
            },
        }
        config_file = tmp_path / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(cfg, f)
        return str(config_file)

    def test_rejects_zero_chunk_size(self, tmp_path):
        config_path = self._write_config(tmp_path, chunk_size=0, chunk_overlap=0)
        with pytest.raises(ValueError, match="chunk_size must be >= 1"):
            build_index(config_path)

    def test_rejects_overlap_equal_to_chunk_size(self, tmp_path):
        config_path = self._write_config(tmp_path, chunk_size=512, chunk_overlap=512)
        with pytest.raises(ValueError, match="chunk_overlap .* must be < chunk_size"):
            build_index(config_path)

    def test_rejects_overlap_greater_than_chunk_size(self, tmp_path):
        config_path = self._write_config(tmp_path, chunk_size=100, chunk_overlap=200)
        with pytest.raises(ValueError, match="chunk_overlap .* must be < chunk_size"):
            build_index(config_path)

    def test_rejects_negative_chunk_overlap(self, tmp_path):
        # A sign-typo'd overlap silently drops words from both indices — fail fast.
        config_path = self._write_config(tmp_path, chunk_size=512, chunk_overlap=-50)
        with pytest.raises(ValueError, match="chunk_overlap must be >= 0"):
            build_index(config_path)

    def test_rejects_non_positive_batch_size(self, tmp_path):
        # A negative batch_size yields an empty semantic index (BM25-only fallback,
        # every query fails the confidence gate); 0 crashes range() mid-build.
        config_path = self._write_config(tmp_path, chunk_size=512, chunk_overlap=50, batch_size=-1)
        with pytest.raises(ValueError, match="batch_size must be >= 1"):
            build_index(config_path)


class TestBuildIndexConfigPropagation:
    """build_index must build the semantic index with the embedding model from
    the SAME config it was called with — not the default config.yaml.

    Query-time embeddings already honour config_path
    (HybridRetriever.semantic_search -> get_embedding(query, self.config_path)).
    If build_index embeds the corpus with a different model/dimension, the index
    and the query vectors disagree and semantic retrieval silently breaks. This
    test pins the contract that the config_path reaches get_embeddings_batch.
    """

    def test_config_path_reaches_embeddings(self, tmp_path):
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / "a.md").write_text("hello world cyclaw retrieval fusion", encoding="utf-8")
        cfg = {
            "corpus": {"path": str(corpus), "extensions": [".md"]},
            "indexing": {
                "chroma_path": str(tmp_path / "chroma"),
                "bm25_path": str(tmp_path / "bm25.json"),
                "collection_name": "test_kb",
                "chunk_size": 512,
                "chunk_overlap": 50,
                "batch_size": 10,
            },
        }
        config_path = tmp_path / "config.yaml"
        with open(config_path, "w", encoding="utf-8") as f:
            yaml.dump(cfg, f)

        fake_embeddings = MagicMock(return_value=[[0.1, 0.2, 0.3]])
        # Stub the vector writer so build_index runs without a real ChromaDB/pgvector
        # store; the assertion below verifies config_path forwarding to embeddings.
        with (
            patch("retrieval.indexer.get_embeddings_batch", fake_embeddings),
            patch("retrieval.indexer.get_vector_writer") as mock_get_writer,
        ):
            mock_get_writer.return_value = MagicMock()
            build_index(str(config_path))

        assert fake_embeddings.called, "get_embeddings_batch was never called"
        args, kwargs = fake_embeddings.call_args
        passed_config = args[1] if len(args) > 1 else kwargs.get("config_path")
        assert passed_config == str(config_path), (
            f"build_index did not forward its config_path to get_embeddings_batch; got {passed_config!r}"
        )

    def test_build_index_stores_source_sha256_metadata(self, tmp_path):
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        content = "hello world cyclaw retrieval fusion"
        (corpus / "a.md").write_text(content, encoding="utf-8")
        cfg = {
            "corpus": {"path": str(corpus), "extensions": [".md"]},
            "indexing": {
                "chroma_path": str(tmp_path / "chroma"),
                "bm25_path": str(tmp_path / "bm25.json"),
                "collection_name": "test_kb",
                "chunk_size": 512,
                "chunk_overlap": 50,
                "batch_size": 10,
            },
        }
        config_path = tmp_path / "config.yaml"
        with open(config_path, "w", encoding="utf-8") as f:
            yaml.dump(cfg, f)

        fake_writer = MagicMock()
        with (
            patch("retrieval.indexer.get_embeddings_batch", return_value=[[0.1, 0.2, 0.3]]),
            patch("retrieval.indexer.get_vector_writer", return_value=fake_writer),
        ):
            build_index(str(config_path))

        expected = hashlib.sha256(content.encode("utf-8")).hexdigest()
        added_metadata = fake_writer.add.call_args.args[3]
        assert added_metadata[0]["source_sha256"] == expected

        bm25_data = json.loads((tmp_path / "bm25.json").read_text(encoding="utf-8"))
        assert bm25_data["metadata"][0]["source_sha256"] == expected

    def test_default_config_anchors_relative_paths_to_repo_root(self, tmp_path, monkeypatch):
        repo_root = tmp_path / "repo"
        launch_dir = tmp_path / "elsewhere"
        corpus = repo_root / "data" / "corpus"
        corpus.mkdir(parents=True)
        launch_dir.mkdir()
        (corpus / "a.md").write_text("hello world cyclaw retrieval fusion", encoding="utf-8")
        cfg = {
            "corpus": {"path": "data/corpus", "extensions": [".md"]},
            "indexing": {
                "chroma_path": "data/chroma",
                "bm25_path": "data/index/bm25.json",
                "collection_name": "test_kb",
                "chunk_size": 512,
                "chunk_overlap": 50,
                "batch_size": 10,
            },
        }
        (repo_root / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
        monkeypatch.setattr(indexer, "_REPO_ROOT", repo_root)
        monkeypatch.chdir(launch_dir)

        fake_writer = MagicMock()
        with (
            patch("retrieval.indexer.get_embeddings_batch", return_value=[[0.1, 0.2, 0.3]]) as embeddings,
            patch("retrieval.indexer.get_vector_writer", return_value=fake_writer) as get_writer,
        ):
            build_index()

        resolved_config = str((repo_root / "config.yaml").resolve())
        assert embeddings.call_args.args[1] == resolved_config
        writer_cfg = get_writer.call_args.args[0]
        assert writer_cfg["indexing"]["chroma_path"] == str((repo_root / "data" / "chroma").resolve())
        assert (repo_root / "data" / "index" / "bm25.json").exists()
        assert not (launch_dir / "data" / "index" / "bm25.json").exists()


class TestBuildIndexFingerprint:
    """build_index() must stamp the embedding fingerprint (model/dim/device) into
    the vector store at reset time, so HybridRetriever can detect a stale/
    mismatched index later (see retrieval/hybrid_search.py's
    _check_embedding_fingerprint). writer.reset() is a MagicMock in every one
    of these tests, which accepts any call signature -- confirming the added
    optional `fingerprint` parameter cannot break an existing caller.
    """

    def _write_config(self, tmp_path, corpus, models=None):
        cfg = {
            "corpus": {"path": str(corpus), "extensions": [".md"]},
            "indexing": {
                "chroma_path": str(tmp_path / "chroma"),
                "bm25_path": str(tmp_path / "bm25.json"),
                "collection_name": "test_kb",
                "chunk_size": 512,
                "chunk_overlap": 50,
                "batch_size": 10,
            },
        }
        if models is not None:
            cfg["models"] = models
        config_path = tmp_path / "config.yaml"
        with open(config_path, "w", encoding="utf-8") as f:
            yaml.dump(cfg, f)
        return str(config_path)

    def _build_with_mock_writer(self, config_path):
        fake_writer = MagicMock()
        with (
            patch("retrieval.indexer.get_embeddings_batch", return_value=[[0.1, 0.2, 0.3]]),
            patch("retrieval.indexer.get_vector_writer", return_value=fake_writer),
        ):
            build_index(config_path)
        return fake_writer

    def test_reset_receives_fingerprint_from_configured_embeddings(self, tmp_path):
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / "a.md").write_text("hello world cyclaw retrieval fusion", encoding="utf-8")
        config_path = self._write_config(
            tmp_path, corpus, models={"embeddings": {"model": "all-MiniLM-L6-v2", "dim": 384}}
        )

        fake_writer = self._build_with_mock_writer(config_path)

        fake_writer.reset.assert_called_once_with(
            {"model": "all-MiniLM-L6-v2", "dim": "384", "device": "cpu"}
        )

    def test_reset_receives_empty_fingerprint_when_models_section_absent(self, tmp_path):
        # No `models:` key at all -- the config fixtures elsewhere in this file
        # omit it entirely; build_index must not KeyError on a missing section.
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / "a.md").write_text("hello world cyclaw retrieval fusion", encoding="utf-8")
        config_path = self._write_config(tmp_path, corpus, models=None)

        fake_writer = self._build_with_mock_writer(config_path)

        fake_writer.reset.assert_called_once_with({"model": "", "dim": "", "device": "cpu"})


class TestBuildIndexBm25Atomicity:
    """build_index writes bm25.json via a sibling temp file + os.replace rather
    than truncating the live file in place, so a failure mid-write (disk full,
    a SIGTERM/OOM kill on the background index-build thread) leaves the
    previous, still-loadable index intact instead of a half-written file that
    fails to parse on the server's next boot."""

    def _write_config(self, tmp_path, corpus):
        cfg = {
            "corpus": {"path": str(corpus), "extensions": [".md"]},
            "indexing": {
                "chroma_path": str(tmp_path / "chroma"),
                "bm25_path": str(tmp_path / "bm25.json"),
                "collection_name": "test_kb",
                "chunk_size": 512,
                "chunk_overlap": 50,
                "batch_size": 10,
            },
        }
        config_path = tmp_path / "config.yaml"
        with open(config_path, "w", encoding="utf-8") as f:
            yaml.dump(cfg, f)
        return str(config_path)

    def _build(self, config_path):
        with (
            patch("retrieval.indexer.get_embeddings_batch", return_value=[[0.1, 0.2, 0.3]]),
            patch("retrieval.indexer.get_vector_writer", return_value=MagicMock()),
        ):
            build_index(config_path)

    def test_second_builder_is_refused_before_vector_cleanup(self, tmp_path):
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / "a.md").write_text("synthetic library", encoding="utf-8")
        config_path = self._write_config(tmp_path, corpus)

        def open_writer(_cfg):
            with pytest.raises(RuntimeError, match="Another index build"):
                build_index(config_path)
            return MagicMock()

        with (
            patch("retrieval.indexer.get_vector_writer", side_effect=open_writer) as writer,
            patch("retrieval.indexer.get_embeddings_batch", return_value=[[0.1]]),
        ):
            build_index(config_path)
            writer.assert_called_once()
        self._build(config_path)
        assert json.loads((tmp_path / "bm25.json").read_text())["chunks"] == ["synthetic library"]

    @pytest.mark.parametrize("replace_stage", [False, True])
    def test_recovery_only_unlinks_the_interrupted_builds_file(self, tmp_path, replace_stage):
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / "a.md").write_text("synthetic library", encoding="utf-8")
        config_path = self._write_config(tmp_path, corpus)
        # Leave the staged manifest behind as a hard process stop would.
        with (
            patch("retrieval.indexer.os.replace", side_effect=OSError("interrupted")),
            patch("retrieval.indexer.Path.unlink"),
            pytest.raises(OSError, match="interrupted"),
        ):
            self._build(config_path)
        stage, = tmp_path.glob(".bm25.json.*.tmp")
        other = tmp_path / ".bm25.json.unrelated.tmp"
        other.write_text("unrelated", encoding="utf-8")
        if replace_stage:
            stage.rename(tmp_path / "original")
            stage.write_text("replacement", encoding="utf-8")
        self._build(config_path)
        assert other.read_text(encoding="utf-8") == "unrelated"
        if replace_stage:
            assert stage.read_text(encoding="utf-8") == "replacement"
        else:
            assert not stage.exists()

    def test_successful_build_leaves_no_tmp_sibling(self, tmp_path):
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / "a.md").write_text("hello world cyclaw retrieval fusion", encoding="utf-8")
        config_path = self._write_config(tmp_path, corpus)

        self._build(config_path)

        bm25_path = tmp_path / "bm25.json"
        assert bm25_path.exists()
        assert not list(tmp_path.glob("*.tmp"))

    @pytest.mark.parametrize("empty_content", ["", " \n\t "])
    def test_zero_chunks_preserves_previous_index(self, tmp_path, empty_content):
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        document = corpus / "a.md"
        document.write_text("hello world cyclaw retrieval fusion", encoding="utf-8")
        config_path = self._write_config(tmp_path, corpus)
        self._build(config_path)
        bm25_path = tmp_path / "bm25.json"
        previous_content = bm25_path.read_bytes()
        document.write_text(empty_content, encoding="utf-8")

        with patch("retrieval.indexer.get_vector_writer") as get_writer:
            with pytest.raises(indexer.CorpusEmptyError):
                build_index(config_path)

        get_writer.assert_not_called()
        assert bm25_path.read_bytes() == previous_content
        assert not list(tmp_path.glob("*.tmp"))

    def test_failure_mid_write_leaves_previous_bm25_json_intact(self, tmp_path):
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / "a.md").write_text("hello world cyclaw retrieval fusion", encoding="utf-8")
        config_path = self._write_config(tmp_path, corpus)

        bm25_path = tmp_path / "bm25.json"
        previous_content = '{"tokenized_corpus": [], "chunks": [], "metadata": []}'
        bm25_path.write_text(previous_content, encoding="utf-8")

        with pytest.raises(OSError):
            with patch("retrieval.indexer.json.dump", side_effect=OSError("disk full")):
                self._build(config_path)

        # The live index file must be exactly what it was before the failed
        # build -- never truncated, never a half-written document.
        assert bm25_path.read_text(encoding="utf-8") == previous_content


class TestLoadCorpusCaseInsensitive:
    """load_corpus must match file extensions case-insensitively.

    On Linux/CI rglob(f"*{ext}") was case-sensitive; files with .MD or .TXT
    would be silently skipped if config specified [".md", ".txt"].
    This test validates case-insensitive extension matching on all platforms.
    """

    def test_config_uppercase_matches_lowercase_files(self, tmp_path):
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        # Create files with lowercase extensions
        (corpus / "doc.md").write_text("content", encoding="utf-8")
        (corpus / "notes.txt").write_text("content", encoding="utf-8")
        # Config specifies UPPERCASE extensions (tests reverse case matching)
        docs = load_corpus(str(corpus), extensions=[".MD", ".TXT"])
        # Both files should be loaded despite config using uppercase extensions
        assert len(docs) == 2
        sources = {source for source, _ in docs}
        assert any("doc.md" in s for s in sources)
        assert any("notes.txt" in s for s in sources)

    def test_config_lowercase_matches_uppercase_files(self, tmp_path):
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        # Create files with uppercase extensions (separate base names to avoid
        # Windows case-insensitivity collisions on NTFS)
        (corpus / "first.MD").write_text("content", encoding="utf-8")
        (corpus / "second.TXT").write_text("content", encoding="utf-8")
        # Config specifies lowercase extensions
        docs = load_corpus(str(corpus), extensions=[".md", ".txt"])
        # Both files should be loaded (extension match is case-insensitive)
        assert len(docs) == 2
        sources = {source for source, _ in docs}
        assert any("first.MD" in s for s in sources)
        assert any("second.TXT" in s for s in sources)

    def test_unmatched_extensions_still_skipped(self, tmp_path):
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / "doc.md").write_text("match", encoding="utf-8")
        (corpus / "other.json").write_text("skip", encoding="utf-8")
        docs = load_corpus(str(corpus), extensions=[".md"])
        # Only .md should be loaded; .json should be skipped
        assert len(docs) == 1
        assert "doc.md" in docs[0][0]


class TestLoadCorpusSymlinkGuard:
    """Test-spec tier 1.2: a corpus entry resolving OUTSIDE the corpus dir must
    be refused (retrieval/indexer.py:71-76). rglob follows symlinks, so without
    this guard a planted link could pull arbitrary filesystem content into the
    index. Symlink creation needs privileges on Windows — skip only if creation
    itself is denied."""

    def test_symlink_escaping_corpus_is_skipped(self, tmp_path, caplog):
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / "real.md").write_text("real corpus content", encoding="utf-8")
        outside = tmp_path / "secret.md"
        outside.write_text("outside-the-corpus secret", encoding="utf-8")
        link = corpus / "linked.md"
        try:
            os.symlink(outside, link)
        except OSError as e:
            pytest.skip(f"symlink creation denied on this platform: {e}")

        with caplog.at_level("WARNING", logger="retrieval.indexer"):
            docs = load_corpus(str(corpus), extensions=[".md"])

        sources = [source for source, _ in docs]
        assert any("real.md" in s for s in sources)
        assert not any("linked.md" in s for s in sources)
        assert all("outside-the-corpus secret" not in content for _, content in docs)
        assert any(
            "linked.md" in rec.getMessage() and "outside corpus" in rec.getMessage()
            for rec in caplog.records
        ), f"no symlink-skip warning in: {[r.getMessage() for r in caplog.records]}"

    def test_symlink_staying_inside_corpus_is_allowed(self, tmp_path):
        # The guard rejects escapes, not symlinks per se: a link that resolves
        # back inside the corpus must still be indexed.
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / "real.md").write_text("real corpus content", encoding="utf-8")
        link = corpus / "alias.md"
        try:
            os.symlink(corpus / "real.md", link)
        except OSError as e:
            pytest.skip(f"symlink creation denied on this platform: {e}")

        docs = load_corpus(str(corpus), extensions=[".md"])
        sources = [source for source, _ in docs]
        assert any("real.md" in s for s in sources)
        assert any("alias.md" in s for s in sources)

    def test_guard_branch_skips_entry_resolving_outside(self, tmp_path, monkeypatch, caplog):
        """Platform-independent guard-branch check: Windows hosts without the
        symlink privilege skip the tests above, so drive the guard's condition
        directly — make a real corpus file's resolve() land outside the corpus
        (exactly what an escaping symlink produces) and assert it is refused."""
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / "real.md").write_text("real corpus content", encoding="utf-8")
        planted = corpus / "planted.md"
        planted.write_text("planted content", encoding="utf-8")
        outside = tmp_path / "outside.md"

        real_resolve = indexer.Path.resolve

        def fake_resolve(self, *args, **kwargs):
            if self == planted:
                return outside
            return real_resolve(self, *args, **kwargs)

        monkeypatch.setattr(indexer.Path, "resolve", fake_resolve)
        with caplog.at_level("WARNING", logger="retrieval.indexer"):
            docs = load_corpus(str(corpus), extensions=[".md"])

        sources = [source for source, _ in docs]
        assert any("real.md" in s for s in sources)
        assert not any("planted.md" in s for s in sources)
        assert any(
            "planted.md" in rec.getMessage() and "outside corpus" in rec.getMessage()
            for rec in caplog.records
        ), f"no guard warning in: {[r.getMessage() for r in caplog.records]}"


class TestBuildIndexObservability:
    """Silent-drop and silent-degradation paths must leave a build-log trace."""

    def _cfg(self, tmp_path, corpus):
        cfg = {
            "corpus": {"path": str(corpus), "extensions": [".md"]},
            "indexing": {
                "chroma_path": str(tmp_path / "chroma"),
                "bm25_path": str(tmp_path / "bm25.json"),
                "collection_name": "test_kb",
                "chunk_size": 512,
                "chunk_overlap": 50,
                "batch_size": 10,
            },
        }
        config_path = tmp_path / "config.yaml"
        with open(config_path, "w", encoding="utf-8") as f:
            yaml.dump(cfg, f)
        return str(config_path)

    def test_zero_chunk_document_is_skipped_with_warning(self, tmp_path, caplog):
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / "real.md").write_text("hello world cyclaw retrieval fusion", encoding="utf-8")
        (corpus / "empty.md").write_text("   \n\n  ", encoding="utf-8")
        config_path = self._cfg(tmp_path, corpus)

        fake_embeddings = MagicMock(return_value=[[0.1, 0.2, 0.3]])
        with (
            patch("retrieval.indexer.get_embeddings_batch", fake_embeddings),
            patch("retrieval.indexer.get_vector_writer") as mock_get_writer,
            caplog.at_level("WARNING", logger="retrieval.indexer"),
        ):
            mock_get_writer.return_value = MagicMock()
            build_index(config_path)

        assert any(
            "empty.md" in rec.getMessage() and "0 chunks" in rec.getMessage()
            for rec in caplog.records
        ), f"no zero-chunk warning for empty.md in: {[r.getMessage() for r in caplog.records]}"
        # Only the real document's single chunk reaches the embedding batch.
        embedded_texts = fake_embeddings.call_args.args[0]
        assert len(embedded_texts) == 1

    def test_non_ascii_document_warns_about_bm25_blindness(self, tmp_path, caplog):
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        # Entirely non-Latin content: chunks exist (words split fine) but the
        # ASCII-only tokenizer yields zero BM25 tokens for every chunk.
        (corpus / "cyrillic.md").write_text("Привет мир это тест поиска", encoding="utf-8")
        config_path = self._cfg(tmp_path, corpus)

        fake_embeddings = MagicMock(return_value=[[0.1, 0.2, 0.3]])
        with (
            patch("retrieval.indexer.get_embeddings_batch", fake_embeddings),
            patch("retrieval.indexer.get_vector_writer") as mock_get_writer,
            caplog.at_level("WARNING", logger="retrieval.indexer"),
        ):
            mock_get_writer.return_value = MagicMock()
            build_index(config_path)

        assert any("no BM25 tokens" in rec.getMessage() for rec in caplog.records), (
            f"no BM25-blindness warning in: {[r.getMessage() for r in caplog.records]}"
        )
        # The document is still embedded (semantic leg keeps covering it).
        embedded_texts = fake_embeddings.call_args.args[0]
        assert len(embedded_texts) == 1


class TestMainConfigArg:
    """cyclaw-index CLI: --config is parsed and forwarded to build_index.

    Patches build_index so the argparse wiring is verified without the heavy
    embedding/vector-store path (codex #592: the sync auto-reindex passes
    --config so a non-default config's index is rebuilt from THAT config).
    """

    def test_main_defaults_to_config_yaml(self, monkeypatch):
        seen: dict[str, str] = {}
        monkeypatch.setattr(indexer, "build_index", lambda cp="config.yaml": seen.setdefault("cp", cp))
        indexer.main([])
        assert seen["cp"] == "config.yaml"

    def test_main_forwards_custom_config(self, monkeypatch):
        seen: dict[str, str] = {}
        monkeypatch.setattr(indexer, "build_index", lambda cp="config.yaml": seen.setdefault("cp", cp))
        indexer.main(["--config", "/alt/cfg.yaml"])
        assert seen["cp"] == "/alt/cfg.yaml"


def _one_per_word(texts):
    """Token counter where every whitespace word is exactly one token."""
    return [len(t.split()) for t in texts]


class TestChunkDocumentByTokens:
    """indexing.chunk_unit: tokens -- windows sized in the embedder's own tokens."""

    def test_windows_fit_and_overlap_by_tokens(self):
        text = " ".join(f"w{i}" for i in range(10))
        chunks = indexer.chunk_document_by_tokens(text, _one_per_word, max_tokens=4, overlap=1)
        assert chunks == ["w0 w1 w2 w3", "w3 w4 w5 w6", "w6 w7 w8 w9"]

    def test_every_word_is_covered_in_order(self):
        words = [f"w{i}" for i in range(97)]
        chunks = indexer.chunk_document_by_tokens(" ".join(words), _one_per_word, max_tokens=8, overlap=3)
        assert all(len(c.split()) <= 8 for c in chunks)
        seen = [w for c in chunks for w in c.split()]
        assert sorted(set(seen), key=words.index) == words

    def test_word_costs_come_from_the_counter(self):
        # "long" costs 3 tokens, everything else 1: a 5-token window holds
        # "a long b" (5) but not "a long b c" (6).
        def count(texts):
            return [sum(3 if w == "long" else 1 for w in t.split()) for t in texts]

        chunks = indexer.chunk_document_by_tokens("a long b c d", count, max_tokens=5, overlap=0)
        assert chunks == ["a long b", "c d"]

    def test_joined_text_is_remeasured(self):
        # A tokenizer that is not whitespace-separable can count a joined
        # window higher than the sum of its words; the window must shrink.
        def count(texts):
            return [len(t.split()) + t.count(" ") for t in texts]

        text = " ".join(f"w{i}" for i in range(6))
        chunks = indexer.chunk_document_by_tokens(text, count, max_tokens=4, overlap=0)
        assert all(count([c])[0] <= 4 for c in chunks)
        assert " ".join(chunks).split() == text.split()

    def test_oversize_word_is_its_own_window_and_progress_continues(self):
        def count(texts):
            return [sum(10 if w == "blob" else 1 for w in t.split()) for t in texts]

        chunks = indexer.chunk_document_by_tokens("a blob b", count, max_tokens=4, overlap=2)
        assert chunks == ["a", "blob", "b"]

    def test_large_overlap_still_advances(self):
        text = " ".join(f"w{i}" for i in range(6))
        chunks = indexer.chunk_document_by_tokens(text, _one_per_word, max_tokens=3, overlap=2)
        assert chunks == ["w0 w1 w2", "w1 w2 w3", "w2 w3 w4", "w3 w4 w5"]

    def test_empty_text_returns_no_chunks(self):
        assert indexer.chunk_document_by_tokens("  \n ", _one_per_word, max_tokens=4, overlap=1) == []

    @pytest.mark.parametrize(
        ("max_tokens", "overlap", "match"),
        [(0, 0, "max_tokens must be >= 1"), (4, -1, "overlap must be >= 0"), (4, 4, "overlap .* must be < max_tokens")],
    )
    def test_rejects_bad_sizes(self, max_tokens, overlap, match):
        with pytest.raises(ValueError, match=match):
            indexer.chunk_document_by_tokens("a b c", _one_per_word, max_tokens=max_tokens, overlap=overlap)


class TestMakeChunker:
    """make_chunker reads indexing.chunk_unit and sizes token windows to the model."""

    @staticmethod
    def _cfg(**indexing):
        return {"indexing": {"chunk_size": 6, "chunk_overlap": 1, **indexing}}

    def test_words_is_the_default(self):
        chunk = indexer.make_chunker(self._cfg(), "config.yaml")
        text = " ".join(f"w{i}" for i in range(10))
        assert chunk(text) == chunk_document(text, 6, 1)

    def test_rejects_an_unknown_unit(self):
        with pytest.raises(ValueError, match="chunk_unit must be 'words' or 'tokens'"):
            indexer.make_chunker(self._cfg(chunk_unit="sentences"), "config.yaml")

    def test_tokens_subtract_the_special_tokens(self, monkeypatch):
        monkeypatch.setattr(indexer, "get_token_counter", lambda _cp: (_one_per_word, 256, 2))
        chunk = indexer.make_chunker(self._cfg(chunk_unit="tokens"), "config.yaml")
        # chunk_size 6 includes the model's 2 special tokens: 4 words per window.
        assert chunk(" ".join(f"w{i}" for i in range(7))) == ["w0 w1 w2 w3", "w3 w4 w5 w6"]

    def test_tokens_are_capped_at_the_model_window(self, monkeypatch, caplog):
        monkeypatch.setattr(indexer, "get_token_counter", lambda _cp: (_one_per_word, 5, 2))
        with caplog.at_level("WARNING", logger="retrieval.indexer"):
            chunk = indexer.make_chunker(self._cfg(chunk_unit="tokens", chunk_size=512), "config.yaml")
        assert any("exceeds the embedding model's max_seq_length" in r.getMessage() for r in caplog.records)
        assert chunk("a b c d e") == ["a b c", "c d e"]

    def test_overlap_must_fit_the_capped_window(self, monkeypatch):
        monkeypatch.setattr(indexer, "get_token_counter", lambda _cp: (_one_per_word, 5, 2))
        with pytest.raises(ValueError, match=r"chunk_overlap \(3\) must be < the 3 content tokens"):
            indexer.make_chunker(self._cfg(chunk_unit="tokens", chunk_size=512, chunk_overlap=3), "config.yaml")

    def test_build_index_chunks_by_tokens(self, tmp_path, monkeypatch):
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / "a.md").write_text(" ".join(f"w{i}" for i in range(10)), encoding="utf-8")
        (corpus / "b.md").write_text("x0 x1 x2", encoding="utf-8")
        cfg = {
            "corpus": {"path": str(corpus), "extensions": [".md"]},
            "indexing": {
                "chroma_path": str(tmp_path / "chroma"),
                "bm25_path": str(tmp_path / "bm25.json"),
                "collection_name": "test_kb",
                "chunk_unit": "tokens",
                "chunk_size": 6,
                "chunk_overlap": 1,
                "batch_size": 10,
            },
        }
        config_path = tmp_path / "config.yaml"
        config_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        seen: list[str] = []
        monkeypatch.setattr(indexer, "get_token_counter", lambda cp: seen.append(cp) or (_one_per_word, 256, 2))
        with (
            patch("retrieval.indexer.get_embeddings_batch", side_effect=lambda texts, _cp: [[0.1]] * len(texts)),
            patch("retrieval.indexer.get_vector_writer", return_value=MagicMock()),
        ):
            build_index(str(config_path))

        chunks = json.loads((tmp_path / "bm25.json").read_text(encoding="utf-8"))["chunks"]
        # Every document goes through the same chunker (two, so the per-chunk
        # loop cannot shadow it), and the model's tokenizer is loaded once.
        assert sorted(chunks) == ["w0 w1 w2 w3", "w3 w4 w5 w6", "w6 w7 w8 w9", "x0 x1 x2"]
        assert seen == [str(config_path)]
