"""
Hybrid retrieval: semantic (ChromaDB) + keyword (BM25) with RRF fusion.

Uses sentence-transformers directly for query embeddings (no Ollama).
Degrades gracefully if one retrieval path fails.
"""

import heapq
import json
import logging
import math
import weakref
from collections.abc import Iterable, Sequence
from functools import lru_cache
from pathlib import Path

import numpy as np
import yaml
from rank_bm25 import BM25Okapi

from utils.errors import EmbeddingServiceError, IndexNotFoundError
from utils.logger import audit_log

from .embeddings import embedding_fingerprint, get_embedding
from .indexer import _anchor_index_paths, _resolve_config_path
from .rerank import rerank_scores
from .results import SearchResult
from .stemmer import tokenize_and_stem
from .vector_store import _published_generation, get_vector_reader, parse_stem_tags, vector_backend

logger = logging.getLogger(__name__)


def _mps_risk_present() -> bool:
    """True if this process could plausibly have built a pre-fix index on MPS.

    Deferred import matches retrieval/embeddings.py's own pattern for
    ``sentence_transformers`` -- avoids pulling torch into every module that
    imports retrieval.hybrid_search. Any failure here (torch not installed, an
    unexpected shape on ``backends.mps``) resolves to False -- the safer
    direction is to warn rather than to spuriously refuse serving on an
    environment this probe cannot read cleanly.
    """
    try:
        import torch

        return bool(torch.backends.mps.is_available())
    except Exception:  # noqa: BLE001 -- probe failure must default to "not at risk"
        return False


# Sizing for the per-instance BM25 score cache built in HybridRetriever.__init__.
# Each cached entry is the full float64 array BM25Okapi.get_scores() returns --
# one float per corpus chunk -- so a fixed entry count makes the cache's memory
# grow linearly with the corpus: measured at 256 entries, a 50,000-chunk corpus
# held 102 MB of score arrays in the long-lived gate.py / MCP process. The byte
# budget is what 256 entries cost at 16,384 chunks, so any corpus up to that
# size (the shipped corpus is far below it) keeps all 256 entries exactly as
# before, and a larger corpus gets proportionally fewer.
_BM25_SCORE_CACHE_MAX_ENTRIES = 256
_BM25_SCORE_CACHE_BUDGET_BYTES = 32 * 1024 * 1024
_BM25_SCORE_BYTES = 8


def _bm25_score_cache_entries(corpus_size: int) -> int:
    """How many BM25 score arrays to cache for a corpus of ``corpus_size`` chunks.

    Never below 1: the most valuable hit is the same query retrieved twice in a
    row (a /query that pauses at user_gate and is re-sent with a confirmation),
    and one entry is enough to serve it however large the corpus is.
    """
    per_entry = max(1, corpus_size) * _BM25_SCORE_BYTES
    return max(1, min(_BM25_SCORE_CACHE_MAX_ENTRIES, _BM25_SCORE_CACHE_BUDGET_BYTES // per_entry))


def _best_finite(scores: Iterable[float]) -> float:
    """The largest finite raw score of one retrieval leg, or 0.0 if it has none."""
    return max((s for s in scores if math.isfinite(s)), default=0.0)


def _share_of_best(score: float, best: float) -> float:
    """``score`` as a fraction of its leg's best raw score.

    0.0 when the score is not finite or the leg has no positive best, so a
    NaN or an all-negative leg can never decide an ordering.
    """
    if best <= 0 or not math.isfinite(score):
        return 0.0
    return score / best


class HybridRetriever:
    def __init__(self, config_path: str = "config.yaml"):
        resolved_config_path = _resolve_config_path(config_path)
        with open(resolved_config_path, encoding="utf-8") as f:
            self.cfg = _anchor_index_paths(yaml.safe_load(f), resolved_config_path)

        self.config_path = str(resolved_config_path)
        self._open_snapshot(retry=True)

        # A queued or timed-out worker can retain the previous graph. Keep its
        # pin and PostgreSQL connection alive until the last user lets go.
        self._release = weakref.finalize(self, self._vector_reader.close)
        try:
            self._check_embedding_fingerprint()
        except BaseException:
            self.close()
            raise

        self.top_k_semantic = self.cfg["retrieval"]["top_k_semantic"]
        self.top_k_keyword = self.cfg["retrieval"]["top_k_keyword"]
        self.rrf_k = self.cfg["retrieval"]["rrf_k"]

        # Per-instance BM25 score cache: repeated identical queries (common on
        # the retrieval hot path) previously re-ran get_scores() -- an
        # O(corpus size) computation over the full BM25 term/document matrix
        # -- on every single call. Built as an lru_cache-wrapped closure over
        # this instance's own bound self.bm25.get_scores and stored as an
        # instance attribute, NOT a bare @lru_cache decorating the method
        # itself: the latter would be one cache shared by the whole class,
        # pinning every HybridRetriever instance ever passed to it alive for
        # the life of the process (a real leak across the many short-lived
        # instances tests construct). This way the cache dies with the
        # instance. Caches only the raw, never-mutated scores array returned
        # by BM25Okapi -- NOT the SearchResult objects keyword_search() builds
        # from it below, since downstream RRF fusion mutates those objects in
        # place (hit.score / hit.rrf_score in _normalize_single_path and
        # hybrid_search) and returning shared instances across calls would
        # leak one query's fusion state into the next identical query.
        # The entry count is sized from the corpus (_bm25_score_cache_entries)
        # so the arrays this cache pins stay inside a fixed byte budget.
        self._bm25_scores = (
            lru_cache(maxsize=_bm25_score_cache_entries(len(self.bm25_chunks)))(self.bm25.get_scores)
            if self.bm25 is not None
            else None
        )

    def _open_snapshot(self, *, retry: bool) -> None:
        bm25_path = self.cfg["indexing"]["bm25_path"]

        # Semantic backend is pluggable (ChromaDB default, or pgvector). The reader
        # validates its own index/collection existence and raises IndexNotFoundError.
        # BM25 stays file-based regardless of the vector backend.
        if not Path(bm25_path).exists():
            raise IndexNotFoundError(
                f"BM25 index not found at {bm25_path}. Run: python -m retrieval.indexer"
            )

        # Validate path is a regular file before deserializing. The BM25 index is
        # project-generated (retrieval/indexer.py) and read from a config-controlled
        # path — not from user-supplied input.
        resolved = Path(bm25_path).resolve()
        # Pin next to the file we actually read, including absolute aliases.
        self.cfg["indexing"]["bm25_path"] = str(resolved)
        if not resolved.is_file():
            raise IndexNotFoundError(f"BM25 index path is not a regular file: {bm25_path}")
        with open(resolved, encoding="utf-8") as f:  # DevSkim: ignore DS161085 - project-generated index
            bm25_data = json.load(f)
            tokenized = bm25_data["tokenized_corpus"]
            chunks = bm25_data["chunks"]
            metadata = bm25_data["metadata"]
            # Length parity is load-bearing: keyword_search indexes into all three
            # by the same rank. Mismatch or empty corpus raises IndexError /
            # ZeroDivisionError on the hot path and is NOT covered by the
            # hybrid_search degrade except list — surface as IndexNotFoundError
            # so gate boot soft-fails like a missing index.
            n_tok, n_chunks, n_meta = len(tokenized), len(chunks), len(metadata)
            if n_tok == 0 or n_tok != n_chunks or n_tok != n_meta:
                raise IndexNotFoundError(
                    f"BM25 index corrupt or empty at {bm25_path} "
                    f"(tokenized={n_tok}, chunks={n_chunks}, metadata={n_meta}). "
                    f"Run: python -m retrieval.indexer"
                )
            # Non-Latin/symbol-only corpora can have chunks but no keyword vocabulary.
            # BM25Okapi divides by zero there; keep the semantic leg usable.
            self.bm25 = BM25Okapi(tokenized) if any(tokenized) else None
            self.bm25_chunks = chunks
            self.bm25_metadata = metadata

        # Open the vector generation this bm25.json was built with (see
        # retrieval/vector_store.py), so both legs come from one build even
        # while a later build is writing, or has written, another generation.
        if vector_backend(self.cfg) == "pgvector":
            expected = embedding_fingerprint(self.cfg.get("models", {}).get("embeddings", {}))
            if bm25_data.get("embedding_fingerprint") != expected:
                raise IndexNotFoundError(
                    "pgvector index has a missing or mismatched embedding fingerprint. "
                    "Rebuild with python -m retrieval.indexer."
                )
        vector_name = bm25_data.get("vector_collection")
        try:
            self._vector_reader = get_vector_reader(
                self.cfg, vector_name if isinstance(vector_name, str) else None
            )
        except IndexNotFoundError:
            # Publication and retirement may both finish while BM25 is loading.
            # Retry the entire pair once, never just the semantic half.
            if not retry or _published_generation(resolved) == vector_name:
                raise
            self._open_snapshot(retry=False)

    def _check_embedding_fingerprint(self) -> None:
        """Guard against serving a semantic index built on a different
        embedding device than the one currently configured.

        ``fingerprint()`` only exists on ``_ChromaReader`` (checked via
        ``getattr``, not isinstance -- ``_PgVectorReader`` and every test mock
        that stands in for the reader deliberately have no such method, and
        that must stay a silent no-op, not an error).

        A present-but-MISMATCHED fingerprint is unambiguous evidence the index
        does not match the current config (different model, dim, or device) --
        serving it would compare vectors from different embedding spaces, so
        this is always fatal, on any platform: raises IndexNotFoundError, which
        callers (gate.py's boot path) already handle as the documented
        fail-soft 503 INDEX_NOT_FOUND -- the same mechanism corrupt-BM25
        already uses above.

        An ABSENT fingerprint (an index built before this check existed) is
        only fatal when this process could plausibly have built that index on
        MPS instead of CPU -- i.e. only where MPS is available now. This
        repo's Linux/Windows torch pin (torch==X+cpu) has never had MPS/CUDA
        kernels compiled in, so an absent fingerprint there provably means the
        old index was already CPU-built; only Apple Silicon (which has no
        separate CPU/CUDA torch build to pin -- see macos/install-cyclaw.sh)
        could have auto-selected MPS pre-fix. Warn-and-continue everywhere
        else, per the original design.

        Any OTHER failure here (a bad ``fingerprint_fn()`` call, a torch import
        error inside ``_mps_risk_present``) degrades to a warning -- this
        check's own plumbing must never block retrieval; only a POSITIVE
        finding of staleness does.
        """
        fingerprint_fn = getattr(self._vector_reader, "fingerprint", None)
        if fingerprint_fn is None:
            return

        try:
            actual = fingerprint_fn()
            embeddings_cfg = (self.cfg.get("models") or {}).get("embeddings") or {}
            expected = embedding_fingerprint(embeddings_cfg)
        except Exception as e:  # noqa: BLE001 -- observability only, must never block retrieval
            logger.warning("Embedding fingerprint check failed (non-fatal): %s", e)
            return

        if actual is None:
            fatal = _mps_risk_present()
            logger.warning(
                "Vector index has no embedding fingerprint recorded (built before "
                "this check existed) -- rebuild with `python -m retrieval.indexer` "
                "to confirm it matches the configured model/dim/device."
            )
            audit_log(
                {"event": "embedding_fingerprint_absent", "expected": expected, "fatal": fatal},
                config_path=self.config_path,
            )
            if fatal:
                raise IndexNotFoundError(
                    "Vector index has no embedding fingerprint, and MPS is available on "
                    "this machine -- the index may have been built on a different device "
                    "than the one now configured. Rebuild with `python -m retrieval.indexer`."
                )
        elif actual != expected:
            logger.warning(
                "Vector index embedding fingerprint mismatch (index=%r, configured=%r) "
                "-- rebuild with `python -m retrieval.indexer`.", actual, expected,
            )
            audit_log(
                {"event": "embedding_fingerprint_mismatch", "index": actual, "expected": expected},
                config_path=self.config_path,
            )
            raise IndexNotFoundError(
                f"Vector index embedding fingerprint mismatch (index={actual!r}, "
                f"configured={expected!r}) -- rebuild with `python -m retrieval.indexer`."
            )

    def close(self) -> None:
        """Release the generation pin and backend connection when no longer used."""
        self._release()

    def semantic_search(self, query: str, k: int | None = None) -> list[SearchResult]:
        if k is None:
            k = self.top_k_semantic
        emb = get_embedding(query, self.config_path)
        # The vector reader returns normalized hits (text/score/source/chunk_id/
        # stem_tags) for whichever backend is configured; score is already the
        # cosine similarity (1 - distance), identical across ChromaDB and pgvector.
        try:
            raw = self._vector_reader.query(emb, k)
        except Exception as exc:  # noqa: BLE001 -- retrieve_node's designed
            # fail-soft degrade (score 0.0, retrieval_mode "none", routed to
            # user_gate) only triggers on EmbeddingServiceError/RAGError. The
            # reader's query() is a raw backend call (chromadb / psycopg), so an
            # unguarded backend exception here would propagate past this
            # method's own caller (hybrid_search()'s except EmbeddingServiceError
            # below) and out of retrieve_node entirely -- turning a designed
            # degrade into an unhandled 500 that also skips audit_logger (I4).
            raise EmbeddingServiceError(
                f"vector backend query failed ({type(exc).__name__})",
                details={"error_type": type(exc).__name__},
            ) from exc
        hits = []
        for i, r in enumerate(raw):
            score = r["score"]
            hits.append(SearchResult(
                text=r["text"], score=score, source=r["source"],
                chunk_id=r["chunk_id"], stem_tags=r["stem_tags"],
                source_sha256=r.get("source_sha256", ""),
                retrieval_mode="semantic", semantic_score=score, semantic_rank=i,
            ))
        return hits

    def keyword_search(self, query: str, k: int | None = None) -> list[SearchResult]:
        """BM25 keyword leg. Returns UP TO ``k`` hits, but only those with a
        positive score — chunks the query tokens don't appear in (score 0) are
        dropped. So a query with few keyword matches yields fewer than ``k`` hits,
        which is intentional: zero-score docs carry no keyword signal and would
        add noise to the RRF fusion. The semantic leg fills the rank space the
        keyword leg leaves empty; RRF (hybrid_search) tolerates asymmetric leg
        sizes by design.
        """
        if self._bm25_scores is None:
            return []
        if k is None:
            k = self.top_k_keyword
        query_tokens = tokenize_and_stem(query)
        # lru_cache requires hashable args -- tokenize_and_stem() returns a
        # list (its public contract; callers elsewhere may hold/extend it),
        # so convert to a tuple only for the cache key. This tuple() call is
        # O(number of query tokens), trivial next to the O(corpus size)
        # get_scores() computation it lets repeated identical queries skip.
        scores = self._bm25_scores(tuple(query_tokens))
        if isinstance(scores, np.ndarray) and 0 < k < len(scores) and np.isfinite(scores).all():
            cutoff = scores[np.argpartition(scores, -k)[-k]]
            above = np.flatnonzero(scores > cutoff)
            # Partition is unstable; take cutoff ties in corpus order before sorting.
            tied = np.flatnonzero(scores == cutoff)[:k - len(above)]
            selected = np.concatenate((above, tied))
            top_indices = selected[np.lexsort((selected, -scores[selected]))]
        else:
            top_indices = heapq.nlargest(k, range(len(scores)), key=scores.__getitem__)
        hits = []
        for idx in top_indices:
            if scores[idx] > 0:
                meta = self.bm25_metadata[idx]
                stem_tags = parse_stem_tags(meta.get("stem_tags", "[]"))
                hits.append(SearchResult(
                    text=self.bm25_chunks[idx], score=scores[idx],
                    source=meta["source"], chunk_id=meta["chunk_id"],
                    stem_tags=stem_tags, retrieval_mode="keyword",
                    source_sha256=meta.get("source_sha256", ""),
                    keyword_score=scores[idx], keyword_rank=len(hits),
                ))
        return hits

    def _normalize_single_path(self, hits: list[SearchResult]) -> list[SearchResult]:
        """Re-score a BM25-only fallback result list into the RRF range.

        Raw BM25 scores are unbounded positive floats (a hit can score 2.7) and
        are not comparable to the fused ``rrf_score`` the downstream
        ``min_score`` gate is calibrated against. Returning them made
        ``min_score`` misfire: a high raw BM25 score trivially cleared the gate
        (false high-confidence, skipping escalation), while a low one escalated
        even on a relevant hit.

        Reusing the same ``1 / (rrf_k + rank)`` weight the fused path uses keeps
        these scores on one scale. Because a single path contributes only one
        term (vs. two when both paths agree), even the top BM25-only hit stays
        below the fusion-agreement threshold — a degraded retrieval is correctly
        treated as lower confidence rather than silently trusted.

        The semantic-only fallback is intentionally NOT routed here: its raw
        ``1 - distance`` score is already bounded and is the value the gate is
        tuned to admit, so it is returned unchanged by ``hybrid_search``.
        """
        normalized: list[SearchResult] = []
        for rank, hit in enumerate(hits):
            contrib = 1 / (self.rrf_k + rank)
            hit.score = contrib
            hit.rrf_score = contrib
            if hit.retrieval_mode == "semantic":
                hit.rrf_semantic_contrib = contrib
            elif hit.retrieval_mode == "keyword":
                hit.rrf_keyword_contrib = contrib
            normalized.append(hit)
        return normalized

    def _maybe_fuse_memory(self, query: str, hits: list[SearchResult]) -> list[SearchResult]:
        """Optionally fuse memory FTS hits. Never raises; defaults off."""
        try:
            mem_cfg = (self.cfg.get("memory") or {})
            fusion_cfg = mem_cfg.get("retrieval_fusion") or {}
            if mem_cfg.get("enabled") is not True or fusion_cfg.get("enabled") is not True:
                return hits
            # Lazy on purpose: tests/test_memory_isolation.py forbids a
            # top-level memory import here. Reaching this line already means
            # memory is on, so the fuse_memory_hits import below would load the
            # package anyway -- resolving the flag through the shared helper
            # costs nothing extra and keeps this gate from drifting from
            # retrieval_adapter's.
            from memory.flags import facts_retrieval_enabled  # lazy
            if not facts_retrieval_enabled(mem_cfg):
                return hits
            from memory.retrieval_adapter import fuse_memory_hits  # lazy
            return fuse_memory_hits(query, hits, self.cfg)
        except Exception as exc:  # noqa: BLE001 — memory must never fail retrieval
            try:
                audit_log(
                    {"event": "memory_fusion_error", "path": "hybrid_search", "error": str(exc)},
                    config_path=self.config_path,
                )
            except Exception:  # noqa: BLE001, S110 — audit best-effort only
                logger.debug("memory fusion error audit failed", exc_info=True)
            return hits

    def hybrid_search(self, query: str) -> list[SearchResult]:

        semantic_hits: list[SearchResult] = []
        keyword_hits: list[SearchResult] = []
        try:
            semantic_hits = self.semantic_search(query)
        except EmbeddingServiceError as e:
            audit_log(
                {"event": "retrieval_degraded", "path": "semantic", "error": str(e)}, config_path=self.config_path,
            )
        try:
            keyword_hits = self.keyword_search(query)
        except (json.JSONDecodeError, KeyError, AttributeError, IndexError, TypeError, ValueError) as e:
            # IndexError/TypeError: corrupt metadata shape after a partial write
            # or manual edit; ValueError: BM25 edge cases. Soft-degrade like the
            # semantic EmbeddingServiceError path so hybrid still answers.
            audit_log(
                {"event": "retrieval_degraded", "path": "keyword", "error": str(e)}, config_path=self.config_path,
            )

        if not semantic_hits and not keyword_hits:
            return self._maybe_fuse_memory(query, [])
        if not semantic_hits:
            # BM25-only fallback: raw BM25 scores are unbounded positive floats
            # and are NOT comparable to the fused rrf_score the min_score gate is
            # calibrated against (a raw 2.7 would trivially clear 0.028 as false
            # high-confidence). Rebase them into the RRF range.
            return self._maybe_fuse_memory(query, self._normalize_single_path(keyword_hits))
        if not keyword_hits:
            # Semantic-only fallback: raw `1 - distance` already lies in a
            # bounded, comparable range and is what the min_score gate is tuned
            # to admit (a strong cosine hit clears 0.028 — this is the path the
            # CI RAG smoke exercises on the single-chunk corpus, where BM25 IDF
            # degenerates to <=0 and the keyword path is empty). Leave it as-is:
            # re-basing to 1/(k+rank) would discard the similarity magnitude and
            # sink genuine hits below the gate.
            return self._maybe_fuse_memory(query, semantic_hits)

        scores = {}
        semantic_meta = {}
        keyword_meta = {}

        # No "text" in the per-leg meta dicts below: the merged SearchResult
        # already carries the chunk text (text=hit.text from all_hits). These
        # dicts only feed the merged result's semantic_*/keyword_* fields below.
        for rank, hit in enumerate(semantic_hits):
            key = (hit.source, hit.chunk_id)
            contrib = 1 / (self.rrf_k + rank)
            scores[key] = scores.get(key, 0) + contrib
            semantic_meta[key] = {"rank": rank, "score": hit.score, "rrf_contrib": contrib,
                                   "stem_tags": hit.stem_tags}

        for rank, hit in enumerate(keyword_hits):
            key = (hit.source, hit.chunk_id)
            contrib = 1 / (self.rrf_k + rank)
            scores[key] = scores.get(key, 0) + contrib
            keyword_meta[key] = {"rank": rank, "score": hit.score, "rrf_contrib": contrib,
                                  "stem_tags": hit.stem_tags}

        all_hits = {(h.source, h.chunk_id): h for h in semantic_hits + keyword_hits}

        # Exact RRF ties are structural, not rare: two chunks at mirrored ranks
        # (semantic 0 + keyword 1 vs semantic 1 + keyword 0) both sum to
        # 1/60 + 1/61, and so do a semantic-only and a keyword-only hit at the
        # same rank. A plain stable sort settled every tie by insertion order,
        # i.e. always for the semantic leg's pick. Tied candidates are ordered
        # instead by how close they came to each leg's best raw score (cosine /
        # best cosine + BM25 / best BM25), the magnitude RRF itself discards.
        # Only exactly tied candidates move; every RRF score is unchanged, and a
        # tie that survives this too keeps the old semantic-first order.
        best_semantic = _best_finite(m["score"] for m in semantic_meta.values())
        best_keyword = _best_finite(m["score"] for m in keyword_meta.values())

        def tie_break(key: tuple) -> float:
            share = 0.0
            if key in semantic_meta:
                share += _share_of_best(semantic_meta[key]["score"], best_semantic)
            if key in keyword_meta:
                share += _share_of_best(keyword_meta[key]["score"], best_keyword)
            return share

        ranked = sorted(scores.items(), key=lambda x: (x[1], tie_break(x[0])), reverse=True)

        merged = []
        for (source, chunk_id), score in ranked:
            hit = all_hits[(source, chunk_id)]
            sm = semantic_meta.get((source, chunk_id))
            km = keyword_meta.get((source, chunk_id))
            merged.append(SearchResult(
                text=hit.text, score=score, source=source, chunk_id=chunk_id,
                stem_tags=hit.stem_tags, retrieval_mode="hybrid",
                source_sha256=hit.source_sha256,
                semantic_score=sm["score"] if sm else None,
                semantic_rank=sm["rank"] if sm else None,
                keyword_score=km["score"] if km else None,
                keyword_rank=km["rank"] if km else None,
                rrf_score=score,
                rrf_semantic_contrib=sm["rrf_contrib"] if sm else None,
                rrf_keyword_contrib=km["rrf_contrib"] if km else None,
            ))

        # Return the full RRF-fused union. The previous
        # ``merged[:max(top_k_semantic, top_k_keyword)]`` cap was both redundant
        # and lossy: every caller already slices to its own budget --
        # graph.py via ``_format_context_chunks(limit=...)`` / ``docs[:5]`` and
        # mcp_hybrid_server via ``hybrid_search(query)[:top_k]``. Capping here to
        # 5 silently overrode an MCP caller asking for ``top_k > 5`` (the fused
        # union can hold up to top_k_semantic + top_k_keyword distinct chunks),
        # dropping chunks the caller explicitly requested before they ever saw
        # them. Slicing is the caller's responsibility, not the fuser's.
        return self._maybe_fuse_memory(query, merged)

    def rerank_scores(self, query: str, texts: Sequence[str]) -> list[float] | None:
        """Cross-encoder logits for (query, text) pairs; None when models.reranker is off.

        Raises RerankerError when the reranker is on but unavailable. Kept out
        of hybrid_search on purpose: only the vault-hit gate needs these scores,
        so MCP hybrid_search and every other retrieval caller never pay for them.
        """
        return rerank_scores(query, texts, self.cfg, self.config_path)
