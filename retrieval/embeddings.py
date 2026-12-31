"""Local embedding service using sentence-transformers.

No Ollama. No external service required. The embedding model's device is
hardcoded to CPU -- see EMBED_DEVICE below for why this is pinned rather than
auto-selected.
Builds and readers capture their embedding settings once. Model and query
caches can then be shared without rereading config on the retrieval path.

Security note (2026-06):
- We delegate model loading to sentence-transformers.
- Prefer safetensors format for any custom or local models.
- Historical: CVE-2025-32434 showed that torch.load(..., weights_only=True) was bypassable for RCE on torch<2.6.0. DevSkim: ignore DS425050 - historical advisory text, not a loader call
- We now pin torch==2.14.1+cpu (see pyproject.toml) and treat untrusted .pth/.bin files as high risk.
- Model weights should come from verified/trusted sources only (HF official or local hashed files).
"""

import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from utils.errors import EmbeddingServiceError

if TYPE_CHECKING:
    # Type-only: the real import stays inside _load_model so importing this
    # module never drags in sentence-transformers (and torch) at startup.
    from sentence_transformers import SentenceTransformer

log = logging.getLogger("cyclaw.retrieval.embeddings")

os.environ["TOKENIZERS_PARALLELISM"] = "false"

# On a cache miss, loading the model fetches it from HuggingFace (see
# _load_model below) -- a transient network hiccup during that one-time fetch
# would otherwise raise straight out of the first query or index build.
# Bounded retry matches the pattern already used for LLM calls
# (llm/client.py's _post_with_retry); no config knob for this one since it is
# a one-time load, not a hot path (see also CI's own actions/cache step for
# .emb_cache, which avoids the fetch entirely on a cache hit).
_MODEL_LOAD_MAX_ATTEMPTS = 3
_MODEL_LOAD_RETRY_DELAY_SEC = 2.0

_MINILM_NAME = "all-MiniLM-L6-v2"
_MINILM_REPO = f"sentence-transformers/{_MINILM_NAME}"
# The Hub may cache config.json before downloading the weights. An interrupted
# install still needs to fetch the missing files on the next attempt.
_MINILM_PROBES = (
    ("config.json",), ("modules.json",), ("sentence_bert_config.json",), ("1_Pooling/config.json",),
    ("model.safetensors", "pytorch_model.bin"),
    ("tokenizer.json", "vocab.txt"),
)

# sentence-transformers auto-selects a device via its own get_device_name()
# ladder (cuda -> mps -> npu -> xpu -> hpu -> cpu) whenever SentenceTransformer(...)
# is constructed with no explicit device=. On Apple Silicon that lands on "mps"
# (confirmed via macOS CI: get_device_name() == "mps", and the loaded model's own
# .device == device(type="mps", index=0)) -- and that measurably shifts retrieval
# rankings vs. the CPU path Linux/Windows take, not mere floating-point noise (a
# query's expected top hit moved from rank 3 to outside the top 30 semantic
# candidates; PR #734). Pinned to CPU so every platform embeds identically.
# This is the ~22M-parameter embedding model ONLY -- it has no effect on the
# local LLM (Ollama, configured separately under models.local_llm), which keeps
# using whatever GPU/Metal acceleration is available to it.
EMBED_DEVICE = "cpu"


def _model_offline_eligible(model_name: str, cache_dir: str, revision: str | None = None) -> bool:
    """True if huggingface_hub's own on-disk cache index already has this model.

    ``revision`` (a pinned commit, as retrieval/rerank.py passes) probes that
    exact snapshot. None probes the ``main`` ref, which is how the embedder,
    loaded unpinned, finds its copy.

    Scopes HF_HUB_OFFLINE/TRANSFORMERS_OFFLINE (set by the caller below) to runs
    where they cannot break anything: forcing offline mode unconditionally would
    turn the documented cache-miss bootstrap fetch above into a guaranteed
    failure on any machine that has never run CyClaw before, since
    huggingface_hub.constants freezes HF_HUB_OFFLINE at its own import time --
    once set, no retry in this process can undo it.

    Uses ``try_to_load_from_cache`` -- huggingface_hub's own public, disk-only
    cache lookup (it makes no network call) -- rather than re-deriving the
    blobs/snapshots cache layout by hand. ``cache_folder`` (this module's
    parameter) flows straight through SentenceTransformer -> Transformer as
    huggingface_hub's own ``cache_dir``, so the same helper that library uses
    internally applies here unchanged.

    Check the shipped embedder's weights, tokenizer and module configuration.
    Other repositories retain the generic config.json probe because their
    layouts can differ. These checks establish presence, not file integrity.

    Any ambiguity -- huggingface_hub not importable yet, an unexpected return
    shape, a probe error -- resolves to False (not cached). That is the
    direction that preserves the existing online-fetch-on-cache-miss behavior;
    the alternative (assume cached on doubt) risks silently forcing offline
    mode on a machine that actually needs the network fetch to succeed.
    """
    try:
        from huggingface_hub import try_to_load_from_cache
    except ImportError:
        return False
    try:
        def cached(filename: str) -> bool:
            hit = try_to_load_from_cache(
                repo_id=model_name, filename=filename, cache_dir=cache_dir or None, revision=revision
            )
            # None and the Hub's negative-cache sentinel both mean unavailable.
            return isinstance(hit, str)

        if model_name != _MINILM_REPO:
            return cached("config.json")
        return all(any(cached(name) for name in alternatives) for alternatives in _MINILM_PROBES)
    except Exception:  # noqa: BLE001 -- a probe failure must never block model load
        return False


def resolve_cache_dir(config_path: str, cache_dir: str | None) -> str:
    """Resolve a configured embedding cache path relative to its config file."""
    if not cache_dir:
        return ""
    if cache_dir.startswith(("/", "\\")):
        return cache_dir
    path = Path(cache_dir).expanduser()
    if path.is_absolute():
        return str(path)
    return str((Path(config_path).expanduser().resolve().parent / path).resolve())


def _index_or_bm25_present(config_path: str) -> bool:
    """Check the reranker's offline_after_index policy against the BM25 manifest.

    The embedder captures this path when opening a reader or starting a build.
    Only the manifest is written after all batches finish. Chroma creates its
    directory before the first model load, when bootstrap still needs to work.
    """
    try:
        with open(config_path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        indexing_cfg = cfg["indexing"]
        bm25_path = resolve_cache_dir(config_path, indexing_cfg.get("bm25_path", ""))
    except Exception:  # noqa: BLE001 -- a config-read failure must never force offline mode
        return False
    return bool(bm25_path) and Path(bm25_path).is_file()


# Serialize model initialization because it also sets process-wide offline flags.
_MODEL_LOAD_LOCK = threading.Lock()
# Register arrivals separately so callers can join a load during its retries.
_FLIGHTS_LOCK = threading.Lock()
_flights: dict[tuple[str, str, bool, str], Future["SentenceTransformer"]] = {}


# Keep the serving and rebuilding models warm while their readers overlap.
@lru_cache(maxsize=2)
def _load_model(model_name: str, cache_dir: str, offline_after_index: bool, bm25_path: str) -> "SentenceTransformer":
    """Load SentenceTransformer with security-conscious defaults.

    Note: sentence-transformers will use safetensors when available.
    If a .pth or .bin file is explicitly provided via model_name, it may still
    hit torch.load paths. Treat such cases as requiring extra scrutiny.

    Retries a bounded number of times on OSError/RuntimeError: on a cache miss
    this call fetches the model over the network, and huggingface_hub surfaces
    a transient connection failure as one of those two types. lru_cache does
    not memoize a raised exception, so a still-failing final attempt propagates
    normally and the next call retries from scratch.

    Sets HF_HUB_OFFLINE/TRANSFORMERS_OFFLINE when _model_offline_eligible finds
    this model already on disk, OR when ``offline_after_index`` is true and a
    completed BM25 manifest already exists. Deliberately only ever SETS these to
    "1" here; it never clears or overrides them when the model is not yet
    cached, so an operator who has already opted into full lockdown by
    sourcing docs/security-philosophy/cyclaw_telemetry_kill.env by hand keeps
    that explicit, stricter choice regardless of what this probe finds.

    The env vars alone do NOT make this process offline: huggingface_hub.
    constants.HF_HUB_OFFLINE is read from os.environ once, at huggingface_hub's
    own import time, and _model_offline_eligible's own `from huggingface_hub
    import try_to_load_from_cache` above has already forced that import (and
    latched the constant to whatever the environment said BEFORE this
    function ran) -- so setting os.environ here, after the probe, is too late
    to change huggingface_hub's in-process is_offline_mode() for this run.
    (Verified 2026-07-30: a fresh interpreter that imports huggingface_hub via
    the probe, then sets HF_HUB_OFFLINE=1, still reports is_offline_mode() ==
    False.) The env vars are kept anyway -- for subprocess inheritance, and so
    an operator's own pre-set stricter value (present before this process
    started, i.e. before the latch) is honored, which still works correctly.
    What actually enforces offline behavior IN this process is the
    `local_files_only` argument below, passed straight through by
    sentence-transformers to huggingface_hub's download path, which gates
    independently of the (broken-for-this-purpose) is_offline_mode() global.
    """
    # SentenceTransformer expands the shipped short name unless it is a local
    # path. Qualify only this probe. CrossEncoder uses a different namespace.
    cache_id = model_name
    if model_name == _MINILM_NAME and not os.path.exists(model_name):
        cache_id = _MINILM_REPO
    eligible = _model_offline_eligible(cache_id, cache_dir) or (
        offline_after_index and Path(bm25_path).is_file()
    )
    if eligible:
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"
        if cache_id == _MINILM_REPO:
            # Transformers may check the Hub in a conversion thread for .bin
            # weights even with local_files_only if it imported the Hub earlier.
            os.environ["DISABLE_SAFETENSORS_CONVERSION"] = "1"

    from sentence_transformers import SentenceTransformer

    for attempt in range(_MODEL_LOAD_MAX_ATTEMPTS):
        try:
            return SentenceTransformer(
                model_name,
                cache_folder=cache_dir or None,
                local_files_only=eligible,
                device=EMBED_DEVICE,
            )
        except (OSError, RuntimeError):
            if attempt == _MODEL_LOAD_MAX_ATTEMPTS - 1:
                raise
            time.sleep(_MODEL_LOAD_RETRY_DELAY_SEC)
    # Unreachable: the final attempt either returns or re-raises. Spelled out
    # rather than left to fall off the end, mirroring llm/client.py's retry
    # helper -- an implicit `return None` here would reach callers as
    # `None.encode(...)`, and AttributeError is NOT in get_embedding's
    # catch tuple, so it would escape the documented degrade-to-keyword path.
    log.error("embedding model load loop exited without return or raise -- this is a bug")  # pragma: no cover
    raise EmbeddingServiceError(  # pragma: no cover
        "embedding model load loop exited without return/raise",
        details={"model": model_name},
    )


def _load_model_single_flight(
    model_name: str, cache_dir: str, offline_after_index: bool, bm25_path: str
) -> "SentenceTransformer":
    """Only concurrent callers loading the same model share its result or failure."""
    key = (model_name, cache_dir, offline_after_index, bm25_path)
    request: Future[SentenceTransformer] = Future()
    with _FLIGHTS_LOCK:
        flight = _flights.setdefault(key, request)
    if flight is not request:
        return flight.result()

    try:
        with _MODEL_LOAD_LOCK:
            model = _load_model(*key)
        flight.set_result(model)
        return model
    except BaseException as exc:
        flight.set_exception(exc)
        raise
    finally:
        # A saved exception's traceback would keep the reader and its pin alive.
        with _FLIGHTS_LOCK:
            del _flights[key]


@dataclass(frozen=True, slots=True)
class EmbeddingSettings:
    model: str
    dim: str
    cache_dir: str
    offline_after_index: bool
    bm25_path: str

    @classmethod
    def from_config(cls, cfg: dict, config_path: str) -> "EmbeddingSettings":
        """Capture the selection from the same config that names the generation."""
        emb = (cfg.get("models") or {}).get("embeddings") or {}
        return cls(
            model=emb.get("model", ""),
            dim=str(emb.get("dim", "")),
            cache_dir=resolve_cache_dir(config_path, emb.get("cache_dir")),
            offline_after_index=emb.get("offline_after_index") is True,
            bm25_path=resolve_cache_dir(config_path, cfg.get("indexing", {}).get("bm25_path")),
        )

    def fingerprint(self) -> dict[str, str]:
        return embedding_fingerprint({"model": self.model, "dim": self.dim})

    def load(self) -> "SentenceTransformer":
        if not self.model:
            raise ValueError("models.embeddings.model is required for semantic retrieval")
        try:
            return _load_model_single_flight(self.model, self.cache_dir, self.offline_after_index, self.bm25_path)
        except FileNotFoundError as exc:
            raise FileNotFoundError(
                "Embedding files missing. Check models.embeddings.model and models.embeddings.cache_dir."
            ) from exc


def _settings(config_path: str | EmbeddingSettings) -> EmbeddingSettings:
    """Standalone path callers get the current file. Builds and readers already have a snapshot."""
    if isinstance(config_path, EmbeddingSettings):
        return config_path
    with open(config_path, encoding="utf-8") as f:
        return EmbeddingSettings.from_config(yaml.safe_load(f), config_path)


def embedding_fingerprint(embeddings_cfg: dict) -> dict[str, str]:
    """Build the {model, dim, device} stamp recorded on a freshly built index.

    Read back at query time (via the vector store's own ``fingerprint()``) to
    detect an index built under a different embedding model, dimension, or
    device than the one currently configured -- most notably an index built
    before EMBED_DEVICE existed, while sentence-transformers auto-selected
    mps/cuda. ``embeddings_cfg`` is the raw ``models.embeddings`` config
    section. Callers can pass just ``{"model": name}``. Values are stringified for
    ChromaDB collection metadata, which only stores str/int/float/bool.
    """
    return {
        "model": str(embeddings_cfg.get("model", "")),
        "dim": str(embeddings_cfg.get("dim", "")),
        "device": EMBED_DEVICE,
    }


def _default_query_cache_size() -> int:
    """Resolve the query-embedding LRU cache size from CYCLAW_EMBED_CACHE_SIZE.

    functools.lru_cache fixes maxsize at decoration time -- config.yaml isn't
    parsed until the first call, so the size can't be read from it directly.
    An env var lets operators tune the cache (memory footprint vs. hit rate)
    per deployment without a code change; falls back to the prior hardcoded
    2048 when unset or invalid.
    """
    raw = os.environ.get("CYCLAW_EMBED_CACHE_SIZE", "")
    if raw:
        try:
            size = int(raw)
        except ValueError:
            size = 0
        if size > 0:
            return size
    return 2048


@lru_cache(maxsize=_default_query_cache_size())
def _cached_embedding(text: str, settings: EmbeddingSettings) -> tuple[float, ...]:
    """Share immutable vectors across matching settings without retaining reader pins."""
    return tuple(settings.load().encode(text, normalize_embeddings=True).tolist())


def get_embedding(text: str, config_path: str | EmbeddingSettings = "config.yaml") -> list[float]:
    """Allow hybrid search to fall back to keywords on a transient model failure."""
    try:
        return list(_cached_embedding(text, _settings(config_path)))
    except EmbeddingServiceError:
        raise
    except (ImportError, OSError, RuntimeError, ValueError) as e:
        raise EmbeddingServiceError(
            f"query embedding failed: {e}",
            details={"error_type": type(e).__name__},
        ) from e


def reset_embedding_cache() -> None:
    """Evict vectors and loaded weights without changing a live reader's settings."""
    for cache in (_cached_embedding, _load_model):
        clear = getattr(cache, "cache_clear", None)
        if clear is not None:
            clear()


def get_token_counter(
    config_path: str | EmbeddingSettings = "config.yaml",
) -> tuple[Callable[[list[str]], list[int]], int, int]:
    """Return ``(count, max_seq_length, special_tokens)`` for the embedding model.

    ``count(texts)`` gives each text's length in the model's own word pieces,
    without the special tokens (e.g. [CLS]/[SEP]) the model adds around every
    input. The model silently truncates any input longer than
    ``max_seq_length`` including those special tokens, so the indexer sizes
    chunks with this rather than guessing from word counts. Like
    get_embeddings_batch, this is the build path: a load failure aborts.
    """
    model = _settings(config_path).load()
    tokenizer = model.tokenizer

    def count(texts: list[str]) -> list[int]:
        encoded = tokenizer(list(texts), add_special_tokens=False, truncation=False)
        return [len(ids) for ids in encoded["input_ids"]]

    return count, int(model.max_seq_length), int(tokenizer.num_special_tokens_to_add(pair=False))


def get_embeddings_batch(
    texts: list[str], config_path: str | EmbeddingSettings = "config.yaml",
) -> list[list[float]]:
    """Abort publication if the encoder fails or disagrees with the declared width."""
    settings = _settings(config_path)
    vectors = settings.load().encode(texts, normalize_embeddings=True, show_progress_bar=True).tolist()
    if settings.dim and vectors and len(vectors[0]) != int(settings.dim):
        raise ValueError(f"models.embeddings.dim is {settings.dim} but the model produced {len(vectors[0])} values")
    return vectors
