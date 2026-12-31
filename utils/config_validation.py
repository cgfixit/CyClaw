"""Startup validation for config.yaml tunables.

Validates ``retrieval`` and ``personality`` blocks at boot so typos like
``min_score: 1.5`` or ``soul_max_chars: 0`` surface as a clear ``ConfigError``
instead of silent mis-routing or empty-prompt degradation at request time.

Mirrors the dataclass ``__post_init__`` validation that ``sync/config.py`` and
``agentic/fsconnect/config.py`` already perform for their blocks.
"""

from __future__ import annotations

import math
import threading
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from utils.errors import ConfigError

_REPO_ROOT = Path(__file__).resolve().parent.parent

# Tunables that must be positive integers (they index ranked result lists and
# appear in the RRF weight denominator ``1 / (rrf_k + rank)``).
_POSITIVE_INT_KEYS = ("top_k_semantic", "top_k_keyword", "rrf_k")

_DATABASE_URL_PATHS = (("indexing", "database_url"), ("personality", "database_url"),
                       ("api", "rate_limit", "database_url"), ("auth", "database_url"))


def validate_database_url_no_password(value: object, field: str) -> None:
    if value in (None, ""):
        return
    if not isinstance(value, str):
        raise ConfigError(f"{field} must be a string or null", details={"field": field})
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise ConfigError(f"{field} is not a valid URL", details={"field": field}) from exc
    if parsed.password is not None or any(
        key.lower() == "password" for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
    ):
        raise ConfigError(f"{field} must not contain a password; use its environment variable/keystore entry",
                          details={"field": field})


def validate_no_inline_credentials(cfg: dict[str, Any]) -> None:
    for path in _DATABASE_URL_PATHS:
        node: object = cfg
        for key in path:
            node = node.get(key) if isinstance(node, dict) else None
        validate_database_url_no_password(node, ".".join(path))
    models = cfg.get("models")
    local = models.get("local_llm") if isinstance(models, dict) else None
    if isinstance(local, dict):
        for label, block in (("models.local_llm", local), ("models.local_llm.fallback", local.get("fallback"))):
            if isinstance(block, dict) and str(block.get("api_key") or "").strip():
                raise ConfigError(f"{label}.api_key must be empty; use api_key_env and an OS keystore",
                                  details={"field": f"{label}.api_key"})


def _is_real_number(value: Any) -> bool:
    """True for int/float but NOT bool (bool is an int subclass in Python)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_retrieval_config(cfg: dict[str, Any]) -> None:
    """Validate ``cfg['retrieval']``. Raise ``ConfigError`` on any invalid value.

    Checks:
      * the ``retrieval`` block exists and is a mapping;
      * ``min_score`` is a number in ``[0, 1]`` (RRF-fused scores live there);
      * ``min_semantic_score``, when the key is present, is a number in
        ``[0, 1]`` (cosine). A present null or non-number is rejected;
      * ``min_rerank_score``, when present, is null (shadow mode: logits are
        audited, nothing is vetoed) or a finite number. It is a cross-encoder
        logit, so a negative value is legitimate;
      * ``top_k_semantic`` / ``top_k_keyword`` / ``rrf_k`` are positive integers;
      * ``max_context_tokens``, when the key is present, is a positive integer;
      * ``models.reranker``, when present, has a boolean ``enabled``, a
        non-empty ``model`` string when enabled, and a ``revision`` that is
        null or a non-empty string. It is checked here because its only job
        is the retrieval gate's veto.

    Valid configs (the shipped defaults: ``min_score: 0.028``,
    ``min_semantic_score: 0.30``, ``min_rerank_score: null``, ``top_k_*: 10``,
    ``rrf_k: 60``) pass unchanged -- this only rejects out-of-range typos.
    Absent ``min_semantic_score`` is allowed so partial test configs keep
    RRF-only routing, and an absent reranker block leaves the gate on cosine.
    """
    retrieval = cfg.get("retrieval")
    if not isinstance(retrieval, dict):
        raise ConfigError(
            "config.retrieval block is missing or not a mapping",
            details={"received_type": type(retrieval).__name__},
        )

    min_score = retrieval.get("min_score")
    if not _is_real_number(min_score) or not 0 <= min_score <= 1:
        raise ConfigError(
            f"retrieval.min_score must be a number in [0, 1], got: {min_score!r}",
            details={"received": min_score},
        )

    if "min_semantic_score" in retrieval:
        min_semantic = retrieval["min_semantic_score"]
        if not _is_real_number(min_semantic) or not 0 <= min_semantic <= 1:
            raise ConfigError(
                f"retrieval.min_semantic_score must be a number in [0, 1], got: {min_semantic!r}",
                details={"received": min_semantic},
            )

    if "min_rerank_score" in retrieval:
        min_rerank = retrieval["min_rerank_score"]
        # null is shadow mode (logits audited, nothing vetoed), so it is valid.
        if min_rerank is not None and (not _is_real_number(min_rerank) or not math.isfinite(min_rerank)):
            raise ConfigError(
                "retrieval.min_rerank_score must be null (shadow mode) or a finite number "
                f"(a cross-encoder logit), got: {min_rerank!r}",
                details={"received": min_rerank},
            )

    for key in _POSITIVE_INT_KEYS:
        val = retrieval.get(key)
        if not isinstance(val, int) or isinstance(val, bool) or val <= 0:
            raise ConfigError(
                f"retrieval.{key} must be a positive integer, got: {val!r}",
                details={"received": val, "key": key},
            )

    # Optional (graph.py falls back to its default), but a present value must be
    # a positive int: a quoted "16000" turns graph.py's budget into a str and
    # every query raises TypeError; 0 or a negative silently starves the context.
    if "max_context_tokens" in retrieval:
        budget = retrieval["max_context_tokens"]
        if not isinstance(budget, int) or isinstance(budget, bool) or budget <= 0:
            raise ConfigError(
                f"retrieval.max_context_tokens must be a positive integer, got: {budget!r}",
                details={"received": budget, "key": "max_context_tokens"},
            )

    models = cfg.get("models")
    reranker = models.get("reranker") if isinstance(models, dict) else None
    if reranker is None:
        return
    if not isinstance(reranker, dict):
        raise ConfigError(
            "models.reranker must be a mapping",
            details={"received_type": type(reranker).__name__},
        )
    enabled = reranker.get("enabled")
    if not isinstance(enabled, bool):
        raise ConfigError(
            f"models.reranker.enabled must be true or false, got: {enabled!r}",
            details={"received": enabled},
        )
    model = reranker.get("model")
    if enabled and (not isinstance(model, str) or not model.strip()):
        raise ConfigError(
            f"models.reranker.model must be a non-empty model id when enabled, got: {model!r}",
            details={"received": model},
        )
    revision = reranker.get("revision")
    if revision is not None and (not isinstance(revision, str) or not revision.strip()):
        raise ConfigError(
            f"models.reranker.revision must be null or a non-empty commit/branch, got: {revision!r}",
            details={"received": revision},
        )


# Documented in config.yaml: graph_timeout >= llm_timeout + 30 (retrieval +
# routing + cold embed headroom). Enforced as a boot hard-fail when both
# values are present.
_GRAPH_LLM_TIMEOUT_MARGIN_SEC = 30


def validate_boot_timeout_config(cfg: dict[str, Any]) -> None:
    """Validate ``api.graph_timeout_sec`` vs ``models.local_llm.timeout_sec``.

    Requires ``graph_timeout >= llm_timeout + 30`` when both are present
    (``config.yaml`` formula). A 1s headroom pair still makes the LLM timeout
    effectively unreachable under load.

    No-op when either value is absent or not a real number. gate.py's default
    applies only to an absent key; a present non-integer
    ``api.graph_timeout_sec`` is refused by ``validate_api_numeric_config``.
    """
    api = cfg.get("api")
    models = cfg.get("models")
    if not isinstance(api, dict) or not isinstance(models, dict):
        return
    local_llm = models.get("local_llm")
    if not isinstance(local_llm, dict):
        return
    graph_timeout = api.get("graph_timeout_sec")
    llm_timeout = local_llm.get("timeout_sec")
    if not _is_real_number(graph_timeout) or not _is_real_number(llm_timeout):
        return
    if llm_timeout >= graph_timeout:
        raise ConfigError(
            f"models.local_llm.timeout_sec ({llm_timeout}) must be less than "
            f"api.graph_timeout_sec ({graph_timeout}) -- otherwise the graph "
            "deadline fires first and the per-call LLM timeout is unreachable",
            details={"llm_timeout_sec": llm_timeout, "graph_timeout_sec": graph_timeout},
        )
    min_graph = llm_timeout + _GRAPH_LLM_TIMEOUT_MARGIN_SEC
    if graph_timeout < min_graph:
        raise ConfigError(
            f"api.graph_timeout_sec ({graph_timeout}) must be at least "
            f"models.local_llm.timeout_sec + {_GRAPH_LLM_TIMEOUT_MARGIN_SEC} "
            f"({min_graph}); formula: graph_timeout >= llm_timeout + "
            f"{_GRAPH_LLM_TIMEOUT_MARGIN_SEC}",
            details={
                "llm_timeout_sec": llm_timeout,
                "graph_timeout_sec": graph_timeout,
                "required_margin_sec": _GRAPH_LLM_TIMEOUT_MARGIN_SEC,
            },
        )


def validate_api_numeric_config(cfg: dict[str, Any]) -> None:
    """Refuse ``api`` timeout and rate-limit values gate.py cannot use, at boot.

    gate.py reads these raw: a quoted ``graph_timeout_sec`` failed every
    /query, a float one failed every /health (``HealthResponse`` takes a
    strict int), and a quoted ``rate_limit`` value failed every rate-limited
    route or the import itself with a bare TypeError. When the key is present:
      * ``api.graph_timeout_sec`` and ``api.rate_limit.max_requests`` are
        positive integers (bool is refused, since YAML ``true`` is an int);
      * ``api.rate_limit.window_seconds`` is a positive number (float is fine).

    No-op for an absent key (gate.py's default applies) or when ``api`` or
    ``api.rate_limit`` is not a mapping.
    """
    api = cfg.get("api")
    if not isinstance(api, dict):
        return
    rate_limit = api.get("rate_limit")
    rate_limit = rate_limit if isinstance(rate_limit, dict) else {}
    for field, block, key in (
        ("api.graph_timeout_sec", api, "graph_timeout_sec"),
        ("api.rate_limit.max_requests", rate_limit, "max_requests"),
    ):
        if key not in block:
            continue
        value = block[key]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ConfigError(
                f"{field} must be a positive integer, got: {value!r}",
                details={"field": field, "received": repr(value)},
            )
    if "window_seconds" in rate_limit:
        window = rate_limit["window_seconds"]
        # `not window > 0` rather than `window <= 0`: YAML's .nan fails every
        # comparison, so only this form refuses it. An .inf window never ages
        # a hit out, so a client would stay limited until restart.
        if not _is_real_number(window) or not window > 0 or not math.isfinite(window):
            raise ConfigError(
                f"api.rate_limit.window_seconds must be a positive number of seconds, got: {window!r}",
                details={"field": "api.rate_limit.window_seconds", "received": repr(window)},
            )


# Ollama's OpenAI-compatible /v1/chat/completions accepts reasoning_effort with
# exactly these five values; "none" is the one that disables thinking. The
# native /api/chat and /api/generate endpoints take `think` instead (a boolean
# or a level, with no "none" spelling), so a value resolved here must never be
# forwarded to a native endpoint -- the two vocabularies are not interchangeable.
_VALID_REASONING_EFFORTS = frozenset({"none", "low", "medium", "high", "max"})

# xAI grok-4.5 Chat Completions: low|medium|high. Omitted on the wire defaults
# to vendor "high". "none" is Ollama-only (Grok reasoning cannot be disabled).
# "xhigh" is grok-4.6-only; shipped model is grok-4.5, so reject it for now.
_VALID_GROK_REASONING_EFFORTS = frozenset({"low", "medium", "high"})
_DEFAULT_GROK_REASONING_EFFORT = "low"

# Anthropic Messages API output_config.effort. There is no "none": on
# claude-sonnet-5 thinking is on unless the request turns it off.
_VALID_CLAUDE_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


def resolve_reasoning_effort(llm_cfg: dict[str, Any]) -> str | None:
    """Normalized ``models.local_llm.reasoning_effort``, or None when unset.

    None means "omit the field", which preserves the behaviour that predates
    this key: Ollama auto-enables thinking on a capable model when no reasoning
    control is sent. An absent key and an empty/whitespace value are both
    treated as unset, matching the ``.strip() or <default>`` idiom
    ``llm.client.resolve_local_backend`` already uses for base_url/model/provider.

    A present-but-unrecognized value raises instead of falling back to a
    default. Ollama rejects an unknown value with an HTTP error of its own, so
    silently substituting one here would only hide a real misconfiguration
    until the first request.
    """
    if not isinstance(llm_cfg, dict):
        return None
    raw = llm_cfg.get("reasoning_effort")
    if raw is None:
        return None
    valid = sorted(_VALID_REASONING_EFFORTS)
    if not isinstance(raw, str):
        raise ConfigError(
            f"models.local_llm.reasoning_effort must be a string, got: {raw!r}",
            details={"received": raw, "valid": valid},
        )
    normalized = raw.strip().lower()
    if not normalized:
        return None
    if normalized not in _VALID_REASONING_EFFORTS:
        raise ConfigError(
            f"models.local_llm.reasoning_effort must be one of {valid}, got: {raw!r}",
            details={"received": raw, "valid": valid},
        )
    return normalized


def validate_local_llm_reasoning_effort(cfg: dict[str, Any]) -> None:
    """Reject an invalid ``models.local_llm.reasoning_effort`` at boot.

    Thin wrapper over :func:`resolve_reasoning_effort` so a typo fails before
    any socket opens, rather than at the first ``/query``. No-op when the
    ``models`` block, the ``local_llm`` block, or the key itself is absent.
    """
    models = cfg.get("models")
    if not isinstance(models, dict):
        return
    resolve_reasoning_effort(models.get("local_llm"))


def resolve_grok_reasoning_effort(grok_cfg: dict[str, Any]) -> str:
    """Normalized ``models.grok.reasoning_effort``; defaults to ``low`` when unset.

    Missing/blank fails closed to cheap, not to the vendor default of ``high``.
    ``none`` and ``xhigh`` raise: none is Ollama-only, xhigh is grok-4.6-only
    while this pin stays grok-4.5.
    """
    if not isinstance(grok_cfg, dict):
        return _DEFAULT_GROK_REASONING_EFFORT
    raw = grok_cfg.get("reasoning_effort")
    if raw is None:
        return _DEFAULT_GROK_REASONING_EFFORT
    valid = sorted(_VALID_GROK_REASONING_EFFORTS)
    if not isinstance(raw, str):
        raise ConfigError(
            f"models.grok.reasoning_effort must be a string, got: {raw!r}",
            details={"received": raw, "valid": valid},
        )
    normalized = raw.strip().lower()
    if not normalized:
        return _DEFAULT_GROK_REASONING_EFFORT
    if normalized not in _VALID_GROK_REASONING_EFFORTS:
        raise ConfigError(
            f"models.grok.reasoning_effort must be one of {valid}, got: {raw!r}",
            details={"received": raw, "valid": valid},
        )
    return normalized


def resolve_claude_effort(claude_cfg: dict[str, Any]) -> str | None:
    """Normalized ``models.claude.effort``, or None when unset.

    None omits the field, so the vendor default applies. Unlike Grok there is no
    built-in fallback level: a Claude model without effort support rejects the
    field, so an operator pinning one needs a way to leave it out.
    """
    if not isinstance(claude_cfg, dict):
        return None
    raw = claude_cfg.get("effort")
    if raw is None:
        return None
    valid = sorted(_VALID_CLAUDE_EFFORTS)
    normalized = raw.strip().lower() if isinstance(raw, str) else raw
    if normalized == "":
        return None
    if not isinstance(normalized, str) or normalized not in _VALID_CLAUDE_EFFORTS:
        raise ConfigError(
            f"models.claude.effort must be one of {valid}, got: {raw!r}",
            details={"received": raw, "valid": valid},
        )
    return normalized


def validate_fallback_confirm_placeholder(cfg: dict[str, Any]) -> None:
    """Reject a false ``policy.fallback.require_user_confirm`` placeholder.

    The key is **not wired** into graph routing (confirm pause is hardcoded).
    ``false`` would silently fail to skip confirmation — refuse it at boot so
    operators cannot believe the switch works. ``true`` or absent is fine.
    """
    policy = cfg.get("policy")
    if not isinstance(policy, dict):
        return
    fallback = policy.get("fallback")
    if not isinstance(fallback, dict):
        return
    if "require_user_confirm" not in fallback:
        return
    val = fallback["require_user_confirm"]
    if val is True:
        return
    raise ConfigError(
        "policy.fallback.require_user_confirm is not wired to the graph "
        "(confirmation is always enforced in user_gate_router). Only true "
        "is allowed; setting false has no effect and is rejected so it "
        "cannot be mistaken for a live safety switch.",
        details={"received": val, "hint": "Leave true or omit the key."},
    )


_HOOK_ENGINES = ("command", "numbat")


def _hook_error(message: str, **details: Any) -> ConfigError:
    return ConfigError(f"policy.fallback.pre_action_hook: {message}", details=details or None)


def validate_pre_action_hook_config(cfg: dict[str, Any]) -> None:
    """Reject a pre-action hook block that reads as armed but is not (#1458 Phase 1).

    The runtime already fails closed on a broken ENABLED hook (every external
    call is denied), but that is found only when someone clicks "Send to ...".
    The other direction is worse and silent: ``enabled: "true"`` (a string) or a
    non-mapping block leaves the hook OFF while the file says on. Same stance as
    ``validate_fallback_confirm_placeholder``: a switch that cannot do what it
    says is refused at boot.

    Always checked when present: the block is a mapping; ``enabled`` and
    ``emit_verdict`` are YAML booleans; ``engine`` is known; ``verdict_mode``
    (or its old name ``fail_mode``) is ``enforce``, the only mode that exists.
    Checked when ``enabled`` is true: the selected engine has something to run.
    Paths and binaries are not probed here -- /health's pre_action_hook entry
    reports whether they resolve.
    """
    policy = cfg.get("policy")
    fallback = policy.get("fallback") if isinstance(policy, dict) else None
    if not isinstance(fallback, dict) or "pre_action_hook" not in fallback:
        return
    block = fallback["pre_action_hook"]
    if not isinstance(block, dict):
        raise _hook_error("must be a mapping (a non-mapping value leaves the hook silently off)",
                          received=type(block).__name__)

    for key in ("enabled", "emit_verdict"):
        if key in block and not isinstance(block[key], bool):
            raise _hook_error(f"{key} must be true or false; {block[key]!r} would be read as off",
                              received=block[key])

    engine = block.get("engine", "command")
    if engine not in _HOOK_ENGINES:
        raise _hook_error(f"engine must be one of {list(_HOOK_ENGINES)}", received=engine)

    modes = {key: block[key] for key in ("verdict_mode", "fail_mode") if key in block}
    for key, value in modes.items():
        if value != "enforce":
            raise _hook_error(
                f"{key} must be 'enforce', the only verdict mode that exists; 'monitor' "
                "would loosen I3 and waits on a dual-run observation issue. For an "
                "observe-only trial, use a Numbat rule without enforce: true.",
                received=value,
            )

    if block.get("enabled") is not True:
        return
    if engine == "command":
        command = block.get("command")
        # Only command[0], the executable, must be non-empty: an empty string
        # later in argv is a valid argument, and the runner passes it through.
        if (not isinstance(command, list) or not command or not all(isinstance(c, str) for c in command)
                or not command[0]):
            raise _hook_error("enabled with engine 'command' needs command: a list of strings whose "
                              "first item, the executable, is non-empty", received=command)
        return
    numbat = block.get("numbat")
    if not isinstance(numbat, dict):
        raise _hook_error("enabled with engine 'numbat' needs a numbat: mapping with rules_dirs")
    dirs = numbat.get("rules_dirs")
    if not isinstance(dirs, list) or not dirs or not all(isinstance(d, str) and d.strip() for d in dirs):
        raise _hook_error("numbat.rules_dirs must be a non-empty list of directory paths", received=dirs)
    binary = numbat.get("binary", "numbat")
    if not isinstance(binary, str) or not binary.strip():
        raise _hook_error("numbat.binary must be a non-empty string", received=binary)


def validate_personality_config(cfg: dict[str, Any]) -> None:
    """Validate ``cfg['personality']`` when the subsystem is enabled.

    Checks:
      * ``soul_max_chars`` is a positive integer (0 silently truncates the soul
        to empty, dropping personality from every LLM prompt with no warning).

    No-op when ``personality.enabled`` is false or the block is absent.
    """
    personality = cfg.get("personality")
    if not isinstance(personality, dict) or not personality.get("enabled", False):
        return

    soul_max_chars = personality.get("soul_max_chars")
    if soul_max_chars is not None:
        if not isinstance(soul_max_chars, int) or isinstance(soul_max_chars, bool) or soul_max_chars <= 0:
            raise ConfigError(
                f"personality.soul_max_chars must be a positive integer, got: {soul_max_chars!r}",
                details={"received": soul_max_chars},
            )


def validate_auth_config(cfg: dict[str, Any]) -> None:
    """Validate ``cfg['auth']`` when the subsystem is enabled.

    Checks:
      * ``session.idle_timeout_sec`` / ``session.absolute_timeout_sec`` are
        positive numbers;
      * ``idle_timeout_sec <= absolute_timeout_sec`` -- otherwise the idle
        window can never be the one that expires a session first, which is a
        config mistake worth catching at boot rather than discovering that a
        "12h idle" setting silently never applies.

    No-op when ``auth.enabled`` is false or the block is absent (Stage 1/2's
    shipped-disabled default). A PRESENT but malformed ``auth`` block (not a
    mapping at all -- e.g. ``auth: "banana"``) always raises, even with
    enabled defaulting false, because gate.py's own ``cfg.get("auth",
    {}).get("enabled", False)`` has no isinstance guard: without this check
    running first, that construction crashes with an unhandled AttributeError
    instead of this module's own clear, typed ConfigError.
    """
    auth = cfg.get("auth")
    if auth is None:
        return
    if not isinstance(auth, dict):
        raise ConfigError(
            f"config.auth must be a mapping, got: {type(auth).__name__}",
            details={"received_type": type(auth).__name__},
        )
    # `is not True`, not truthy `not auth.get("enabled", False)`: gate.py
    # reads this same key strictly in two places (_boot_auth_enabled,
    # _flag_is_true via _auth_and_tls_enabled) specifically so a quoted
    # `enabled: "false"`/`"true"` string is never mistaken for the literal
    # boolean. A truthy read here disagreed with both: `"false"` (truthy)
    # would validate the session block for a config gate.py treats as OFF --
    # failing boot over a block that will never be read -- and `"true"`
    # (also truthy) would validate and pass clean for a config gate.py
    # treats as OFF too, signing off on a misconfiguration with no
    # diagnostic anywhere in the boot sequence.
    if auth.get("enabled") is not True:
        return

    session = auth.get("session", {})
    if not isinstance(session, dict):
        raise ConfigError(
            f"auth.session must be a mapping, got: {type(session).__name__}",
            details={"received_type": type(session).__name__},
        )

    idle = session.get("idle_timeout_sec", 3600)
    absolute = session.get("absolute_timeout_sec", 604800)
    for name, val in (("idle_timeout_sec", idle), ("absolute_timeout_sec", absolute)):
        # math.isfinite, not just `val <= 0`: NaN and +/-inf are real floats,
        # so _is_real_number accepts them, and EVERY comparison against NaN
        # is False -- `nan <= 0` is False, so a NaN timeout sailed through
        # this check silently. Downstream that is not cosmetic:
        # validate_session()'s idle-expiry comparison against a NaN idle
        # timeout is permanently False (sessions never idle-expire), a NaN
        # absolute timeout binds as SQL NULL into a NOT NULL column and
        # every login fails, and `int(manager.absolute_timeout_sec)` at
        # cookie-issuance time raises OverflowError for +inf.
        if not _is_real_number(val) or not math.isfinite(val) or val <= 0:
            raise ConfigError(
                f"auth.session.{name} must be a finite positive number, got: {val!r}",
                details={"received": val, "key": name},
            )
    if idle > absolute:
        raise ConfigError(
            f"auth.session.idle_timeout_sec ({idle}) must be <= "
            f"absolute_timeout_sec ({absolute}) -- otherwise the idle window "
            "can never be the one that expires a session",
            details={"idle_timeout_sec": idle, "absolute_timeout_sec": absolute},
        )


def validate_guardrails_config(cfg: dict[str, Any]) -> None:
    """Refuse a ``guardrails.enabled`` that is not a boolean, at boot.

    ``utils/guardrail_bridge.py`` arms the layer only on the literal boolean
    ``True``, so a quoted ``enabled: "true"`` (or ``1``, or ``yes`` in quotes)
    left all three guards off while the operator believed them on. The
    validation in ``guardrails.config`` never ran either, because the bridge
    stops before loading that package. ``"false"`` is refused too, because it
    is the same ambiguous config.

    No-op when the block is absent or empty (``guardrails:`` with nothing
    under it parses to None). A present block that is not a mapping raises,
    where the bridge's own ``.get`` would have crashed with AttributeError.
    The rest of the block (engine, rail names, paths) is validated by
    ``guardrails.config`` once the layer is enabled; gate.py must not import
    that package (I6).
    """
    block = cfg.get("guardrails")
    if block is None:
        return
    if not isinstance(block, dict):
        raise ConfigError(
            f"config.guardrails must be a mapping, got: {type(block).__name__}",
            details={"received_type": type(block).__name__},
        )
    enabled = block.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError(
            f"guardrails.enabled must be a boolean true/false, got: {enabled!r}",
            details={"field": "guardrails.enabled", "received": repr(enabled)},
        )


def validate_logging_config(cfg: dict[str, Any]) -> None:
    """Refuse application-log writer limits the logger would silently replace, at boot.

    ``utils/logger.py``'s ``_log_writer_settings`` falls back to its defaults
    on a value it cannot use, so without this a typo ("1000", 0, true) would
    run with a limit the operator never chose. ``drain_wait_sec`` also refuses
    YAML's .nan (it fails every comparison) and .inf or anything past
    threading.TIMEOUT_MAX, the longest timed wait the platform accepts. No-op
    when the block is absent or not a mapping; setup_logging reads the rest.
    """
    block = cfg.get("logging")
    if not isinstance(block, dict):
        return
    max_queued = block.get("max_queued_records")
    if max_queued is not None and (isinstance(max_queued, bool) or not isinstance(max_queued, int) or max_queued < 1):
        raise ConfigError(
            f"logging.max_queued_records must be a whole number of at least 1, got: {max_queued!r}",
            details={"field": "logging.max_queued_records", "received": repr(max_queued)},
        )
    drain = block.get("drain_wait_sec")
    if drain is not None and (not _is_real_number(drain) or not 0 < drain <= threading.TIMEOUT_MAX):
        raise ConfigError(
            f"logging.drain_wait_sec must be a positive number of seconds, at most {threading.TIMEOUT_MAX:.0f}, "
            f"got: {drain!r}",
            details={"field": "logging.drain_wait_sec", "received": repr(drain)},
        )


def validate_numbat_config(cfg: dict[str, Any]) -> None:
    """Refuse a ``numbat`` block whose switches would not do what they say, at boot.

    ``utils/numbat_emitter.py`` reads ``numbat.enabled`` by truthiness with a
    default of on, and treats a block that is not a mapping as absent. So
    ``numbat: false``, ``numbat: "off"`` and ``enabled: "false"`` all left the
    derived stream writing (every record carries the host name, user name and
    uid; SECURITY.md) while the operator believed it off. ``numbat.cel`` is the
    other direction: gate.py arms the CEL monitor only on a mapping whose
    ``enabled`` is the literal ``True``, so ``enabled: "true"`` left it
    silently off.

    No-op when the block is absent or empty (``numbat:`` with nothing under it
    parses to None): the stream's documented default is on. The emitter reads
    the rest of the block fail-soft.
    """
    block = cfg.get("numbat")
    if block is None:
        return
    if not isinstance(block, dict):
        raise ConfigError(
            f"config.numbat must be a mapping, got: {type(block).__name__} "
            "(a non-mapping value leaves the stream on; turn it off with numbat.enabled: false)",
            details={"received_type": type(block).__name__},
        )
    enabled = block.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(
            f"numbat.enabled must be a boolean true/false, got: {enabled!r}",
            details={"field": "numbat.enabled", "received": repr(enabled)},
        )
    # The stream writer's limits. The emitter falls back to its defaults on a
    # value it cannot use, so without this a typo ("1s", 0, true) would run
    # with a limit the operator never chose. The same test as the emitter's
    # _positive: the chained comparison also refuses YAML's .nan (it fails
    # every comparison, and a NaN wait makes the writer's wait loops spin),
    # and .inf or anything past threading.TIMEOUT_MAX, the longest timed wait
    # the platform accepts. math.isfinite would raise OverflowError on a huge
    # int, where an int comparison is exact.
    for key in ("write_wait_sec", "drop_log_interval_sec", "drain_wait_sec"):
        value = block.get(key)
        if value is not None and (not _is_real_number(value) or not 0 < value <= threading.TIMEOUT_MAX):
            raise ConfigError(
                f"numbat.{key} must be a positive number of seconds, at most {threading.TIMEOUT_MAX:.0f}, "
                f"got: {value!r}",
                details={"field": f"numbat.{key}", "received": repr(value)},
            )
    max_queued = block.get("max_queued_writes")
    if max_queued is not None and (isinstance(max_queued, bool) or not isinstance(max_queued, int) or max_queued < 1):
        raise ConfigError(
            f"numbat.max_queued_writes must be a whole number of at least 1, got: {max_queued!r}",
            details={"field": "numbat.max_queued_writes", "received": repr(max_queued)},
        )
    cel = block.get("cel")
    if cel is None:
        return
    if not isinstance(cel, dict):
        raise ConfigError(
            f"config.numbat.cel must be a mapping, got: {type(cel).__name__}",
            details={"received_type": type(cel).__name__},
        )
    cel_enabled = cel.get("enabled", False)
    if not isinstance(cel_enabled, bool):
        raise ConfigError(
            f"numbat.cel.enabled must be a boolean true/false, got: {cel_enabled!r}",
            details={"field": "numbat.cel.enabled", "received": repr(cel_enabled)},
        )


def validate_tls_config(cfg: dict[str, Any]) -> None:
    """Validate ``api.tls`` when TLS is the literal boolean True.

    Quoted ``"true"`` / ``"false"`` is OFF, matching ``_flag_is_true``.
    Missing block is a no-op (shipped default). When enabled, both
    ``certfile`` and ``keyfile`` must name existing readable files -- fail
    closed at boot rather than starting a plaintext socket with Secure
    cookies.
    """
    api = cfg.get("api")
    if api is None:
        return
    if not isinstance(api, dict):
        return
    tls = api.get("tls")
    if tls is None:
        return
    if not isinstance(tls, dict):
        raise ConfigError(
            f"api.tls must be a mapping, got: {type(tls).__name__}",
            details={"received_type": type(tls).__name__},
        )
    if tls.get("enabled") is not True:
        return
    for key in ("certfile", "keyfile"):
        raw = tls.get(key)
        if not isinstance(raw, str) or not raw.strip():
            raise ConfigError(
                f"api.tls.{key} must be a non-empty path when api.tls.enabled is true",
                details={"key": key, "received": raw},
            )
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = _REPO_ROOT / path
        if not path.is_file():
            raise ConfigError(
                f"api.tls.{key} does not exist or is not a file: {path}",
                details={"key": key, "path": str(path)},
            )
        try:
            with path.open("rb") as handle:
                handle.read(1)
        except OSError as exc:
            raise ConfigError(
                f"api.tls.{key} is not readable: {path}",
                details={"key": key, "path": str(path), "error": str(exc)},
            ) from exc


# Bounds for the console operator session (utils/console_session.py). A
# cookie cannot be revoked one at a time before it expires, so its lifetime
# is capped at a week; the pairing code only has to outlive a browser launch.
CONSOLE_SESSION_TTL_DEFAULT = 3600
CONSOLE_SESSION_TTL_BOUNDS = (60, 604800)
CONSOLE_PAIRING_TTL_DEFAULT = 300
CONSOLE_PAIRING_TTL_BOUNDS = (30, 3600)


def validate_console_session_config(cfg: dict[str, Any]) -> tuple[int, int]:
    """Validate and return ``(console_session_ttl_sec, console_pairing_ttl_sec)``.

    Both live under ``security`` and are optional; a missing key takes the
    default. A present value must be a whole number of seconds inside its
    bounds (bool is refused, since YAML ``true`` is an int in Python).
    """
    security = cfg.get("security")
    security = security if isinstance(security, dict) else {}
    resolved: list[int] = []
    for key, default, (low, high) in (
        ("console_session_ttl_sec", CONSOLE_SESSION_TTL_DEFAULT, CONSOLE_SESSION_TTL_BOUNDS),
        ("console_pairing_ttl_sec", CONSOLE_PAIRING_TTL_DEFAULT, CONSOLE_PAIRING_TTL_BOUNDS),
    ):
        raw = security.get(key, default)
        if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high:
            raise ConfigError(
                f"security.{key} must be a whole number of seconds from {low} to {high}",
                details={"key": key, "received": raw},
            )
        resolved.append(raw)
    return resolved[0], resolved[1]
