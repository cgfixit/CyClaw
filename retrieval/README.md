# `retrieval/` — hybrid search and indexing

CyClaw combines semantic results from ChromaDB or pgvector with BM25 keyword
results via Reciprocal Rank Fusion. Retrieval precedes every LLM call (I1).

## Modules

| Module | Role |
|---|---|
| `results.py` | `SearchResult` shared by retrieval/memory fusion without importing Chroma/BM25 into memory. Re-exported from `hybrid_search.py`. |
| `hybrid_search.py` | `HybridRetriever`: ChromaDB semantic leg + BM25Okapi keyword leg → RRF fusion (`retrieval.rrf_k`, shipped 60). Uses normalized per-leg scores to settle exact RRF ties. Caches BM25 score arrays per instance under a 32 MiB budget sized from the corpus (`_bm25_score_cache_entries`, #1818): up to 256 entries for corpora up to 16,384 chunks, proportionally fewer above that, never fewer than 1. Keeps semantic retrieval available when the corpus has no BM25 vocabulary and degrades to one leg when the other fails. |
| `indexer.py` | Recursively ingests `data/corpus/`; `corpus.extensions` defaults to case-insensitive `.md`/`.txt`. Chunks by embedder tokens (`indexing.chunk_size`/`chunk_overlap`, shipped `chunk_unit: tokens`), sanitizes, and writes both indices. Run `python -m retrieval.indexer` or `cyclaw-index`. Startup and queries never build automatically; a missing index gives 503 `INDEX_NOT_FOUND`. `POST /index/build` runs a background build with progress at `GET /index/status`; it requires loopback, same origin, no forwarding headers, and operator credentials once `CYCLAW_API_KEY` exists. |
| `embeddings.py` | Each build and reader captures its own `EmbeddingSettings`. The CPU model cache holds up to two loads so a rebuild can overlap a serving reader. Query vectors are cached by text and settings. The default MiniLM cache probe uses the full Hub ID while the fingerprint keeps the configured name. See [offline setup](../setup-guide.md#telemetry). |
| `rerank.py` | Local cross-encoder (`models.reranker`, shipped `cross-encoder/ms-marco-MiniLM-L6-v2`, CPU) behind the vault-hit gate's veto. `graph.retrieve_node` scores the chunks the model will see via `HybridRetriever.rerank_scores`; `hybrid_search` never calls it, so MCP never pays for it. Loads like the embedder (shared `cache_dir`, offline once cached, `offline_after_index` honoured), in float32, and is fail-soft: off or unavailable, the cosine rule decides alone. |
| `vector_store.py` | Pluggable semantic backend: embedded ChromaDB `PersistentClient` (default, offline-first) or pgvector (`indexing.vector_backend: "pgvector"` + Postgres DSN). Applies the telemetry kill. Boot's `verify_telemetry_contract()` AST check refuses any `PersistentClient(...)` site missing `Settings(anonymized_telemetry=False)`. RRF and BM25 are backend-agnostic. |
| `stemmer.py` | Porter-based stemmer with custom AI/DevOps/CyClaw vocabulary; avoids NLTK punkt (CVE surface). Pins `nltk==3.10.4` (3.10.3 closed a `PorterStemmer` DoS cluster) and caps every token at 256 chars before stemming as defense in depth (CVE-2026-81722). |
| `clear_cache.py` | Dry-run-by-default embedding-cache cleaner (`--apply` to delete). Invalid config encoding, section shapes, or cache-path types return config/environment exit `3` before deletion; an empty or null cache path remains a no-op. The cache is a regenerable artifact; index/audit/soul are untouched. |

Corpus reads accept regular UTF-8 files within the corpus root and enforce
`corpus.max_file_bytes` before and during each read. Escaping links,
unreadable/undecodable files, and oversized files are skipped with warnings.
An empty chunk set raises `CorpusEmptyError` before vector-writer creation,
preserving the existing index. Non-ASCII chunks retain semantic indexing
when the ASCII BM25 tokenizer finds no tokens; the build warns about missing
keyword signal.

## Numbers that trip people

- `retrieval.min_score` (shipped **0.028**) is on the **RRF scale**, not
  cosine. Ranks are zero-based: dual rank-0 with `rrf_k=60` is
  `2/60 ≈ 0.0333` (the two-leg hybrid ceiling).
  It only gates when no hit carries a cosine (the keyword-only degrade).
  Hybrid queries are decided by `retrieval.min_semantic_score` (shipped
  **0.30**, cosine on the **best** semantic hit within the first
  `LOCAL_CONTEXT_CHUNKS` fused results that the local answer node uses).
- `retrieval.min_rerank_score` (shipped **null**: shadow mode, logits are
  audited and nothing is vetoed) is a cross-encoder **logit** when set, not a
  cosine or a probability (0.0 is sigmoid 0.5). A number is a veto on a
  cosine vault hit: the best logit among the context-window chunks must reach
  it, and it can never turn a miss into a hit. The pre-registered 0.0 was
  rejected when measured (PR #1463): it also vetoed answerable questions. A
  five-model bake-off (PR #1464) found no model and threshold that passed its
  held-out probes either; see `docs/audits/2026-09-26-reranker-bakeoff.md`.
- `indexing.chunk_overlap` must stay `< chunk_size`. With `chunk_unit:
  tokens` (shipped: 256/32) both count the embedder's word pieces, and
  `chunk_size` includes its 2 special tokens, so 256 is exactly
  all-MiniLM-L6-v2's window; a larger value is capped to it. Without the key,
  both count whitespace words, and a 512-word chunk can exceed the model's
  window. Changing the unit or window size requires a rebuild. In token mode,
  overlap must be less than the content window after special tokens are
  reserved, which is 254 tokens for the shipped embedder.
- The BM25 store is **JSON** (`index/bm25.json`), never pickle. Each build
  writes a new Chroma collection or pgvector table and records its name as
  `vector_collection` in the atomically replaced BM25 file. Each retriever
  therefore pairs keyword data with its own vector generation. A gateway
  rebuild keeps the old retriever serving until the new one is ready.
  The gateway, CLI and sync indexer share one build lock beside the BM25 file.
  An overlapping writer receives a busy error. Standalone indexing requires a server restart to load the new index.
- Give each library its own BM25 path. Keep its SQLite `.lock` database and
  sibling `.cyclaw-*.pin` files together. A reader holds a shared lock on its
  generation until close or exit. A later build skips busy or missing pins.
  It checks the recorded store, manifest path and collection UUID or table
  marker before deleting retired data. Names alone grant no cleanup rights.
- For a new Chroma index with fewer than 1,000 chunks, the last batch
  writes the vector index to disk before the BM25 manifest is published.
  This keeps a small library readable when another collection evicts it
  from Chroma's cache. Rebuild an affected older index to get this behavior.
  Larger builds retain Chroma's usual checkpoint interval.
- ChromaDB drops a collection but leaves its vector folder on disk. The build
  removes the folder that Chroma's own catalog assigned to the retired
  collection, and only once the catalog no longer lists it. Folders leaked by
  earlier versions have no owner on record, so they stay until the store is cleared.
  On Windows, a rebuild started from the console can also leave the folder: the
  gateway still has its files open, and the build logs a warning. A rebuild with
  `cyclaw-index` in its own process does not have that problem.
- The writer records ownership before embedding and keeps the exclusive build
  lock through the atomic rename. After a stopped process, the next build
  checks the recorded temporary file's name and file identity before removing
  it. An interrupted generation can be reclaimed once this library has a
  recognized live pointer. A crash before registration can leave an untracked
  object. Missing records, pre-upgrade objects and ambiguous ownership require
  manual review.
- Upgrade all readers and writers together. Old readers do not hold pins and
  old writers can delete by name pattern. Reader protection requires the same
  manifest directory with working SQLite locks. A copied manifest or a separate
  host with its own copy does not protect the original generation. Build a
  separate index for an independent library. Restart standalone readers to
  see updates. A failed gateway reload leaves its previous graph available.
- All values live in `config.yaml`, with one deliberate exception: the
  query-embedding LRU cache size is fixed at import time by `functools.lru_cache`
  (default `2048` in `embeddings.py`), so it is overridable only via the
  `CYCLAW_EMBED_CACHE_SIZE` env var, not `config.yaml`.

## Changing embedding models

1. Set `models.embeddings.model` and `dim` together. Give different weights
   distinct names or versioned paths. The fingerprint records the configured
   model, dimension and CPU device. It cannot detect weights replaced in place.
   Keep both models available while old readers finish.
2. Rebuild even when the dimensions match. For a running gateway, call
   `POST /index/build` and wait for `GET /index/status` to report `state: done`
   before editing the config again. A missing model or a width mismatch stops
   publication. Check `error` even if `index_ready` is true, since the previous
   reader can still be serving.
3. Restart other readers to pick up the new generation. Check the semantic
   rank of a known document before and after restarting. Chroma stores the
   fingerprint on its collection. pgvector uses the BM25 manifest and requires
   one rebuild for older indexes without a fingerprint.

**Recovery after a model switch on an older release (#1908).** A warm build
could label old vectors with the new model. If you switched models this way,
select the intended model, run `python -m retrieval.indexer` in a fresh
process and restart all readers. Restarting alone preserves the incorrect vectors.

## Answer grounding

After retrieval and generation, the default-enabled guardrails compare a
retrieved local answer against its `answer_sources` using token overlap
(`guardrails.hallucination_threshold: 0.18`). This is a separate output check
from the retrieval scores above. It can replace an answer with the refusal
message even when retrieval cleared the vault-hit gate. Best-effort and
external answers skip grounding but retain input and soul-leak checks. MCP
remains retrieval-only. See the [NeMo reference](../docs/NeMo/README.md).

## Related

- Corpus location and rules: [`data/README.md`](../data/README.md)
- Retrieval-only MCP surface: `mcp_hybrid_server.py` (no LLM path,
  `sampling: None`). Live search stays on `POST /query` or a Claude Desktop
  MCP client.
- Index health tooling: `.claude/skills/index-doctor/`

## Clear a library

An empty corpus or a corpus that yields no chunks stops a rebuild before publication. The last usable index still contains the previous documents. To intentionally remove a library from search:

1. Stop the gateway and all MCP processes serving this library. Stop scheduled sync, index builds and other writers for this library.
2. Resolve the configured `indexing.bm25_path` and vector storage paths relative to the configuration file. Confirm ownership before deleting any data. Delete this library’s BM25 file and check for interrupted staging files that can contain corpus text.
3. For Chroma, remove the configured `indexing.chroma_path` directory only when the entire directory belongs to this library. For a shared store, use Chroma’s collection administration to delete only this library’s verified collections, including retired generations. For pgvector, inspect the configured database and schema and remove only tables verified to belong to this library, including retired generations. A shared name prefix alone does not establish ownership. Remove only this library’s verified pin files and lock database after retiring its vectors.
4. Remove any unwanted source documents before re-enabling writers. Restart the gateway. With no BM25 file, the gateway reports `index_ready: false` and queries return `503 INDEX_NOT_FOUND`; the MCP process requires a built index to start. After a replacement library is indexed, start fresh readers and check that a distinctive phrase from the old library yields no old source.

This procedure clears search data. Embedding caches, backups and exported copies have separate lifecycles.
