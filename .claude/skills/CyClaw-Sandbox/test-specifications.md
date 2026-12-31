# CyClaw Test Specifications

Detailed test case inventory for the CyClaw Swarm Verification skill. Covers
PR#441 (Claude fallback), post-merge commits (key redaction, shared fallback
node, metrics, due-diligence invariants), and all terminal console endpoints.

## Table of Contents
1. [Query Prompts](#query-prompts)
2. [Triple-Gate Online API Tests](#triple-gate-online-api-tests)
3. [API Key Redaction Tests](#api-key-redaction-tests)
4. [Due-Diligence Invariant Tests](#due-diligence-invariant-tests)
5. [Terminal Console Endpoint Tests](#terminal-console-endpoint-tests)
6. [Config Invariants](#config-invariants)
7. [macOS Realism Coverage](#macos-realism-coverage)

---

## Query Prompts

`run_full_verification.py` uses deterministic embedding, Chroma and local
client doubles. It requires the real LangGraph package but invokes selected
nodes directly; it does not prove the complete compiled graph or real model
inference. Its audit-integrity phase writes and reads synthetic audit records.
`CYCLAW_RESULTS_FILE` controls the query report; a checkout-relative copy is
retained for owned-clone cleanup. Use a prepared disposable checkout with
`CYCLAW_REPO` and `CYCLAW_SKIP_ENSURE=1`; install through the maintained locks,
not through the runner. Missing dependencies fail visibly.

### Q1 -- Vault Hit (CyClaw Overview)
- **Prompt**: `"what is CyClaw"`
- **Expected**: high score, `local_llm`, `answer_model="local"`
- **Corpus match**: `cyclaw_about.md`
- **Purpose**: Verifies retrieval works, score routing, answer generation

### Q2 -- Vault Hit (Security Doc)
- **Prompt**: `"explain CyClaw security"`
- **Expected**: high score, `local_llm`, `answer_model="local"`
- **Corpus match**: `cyclaw_security.md`
- **Purpose**: Multi-doc coverage, different vocabulary path

### Q3 -- Offline Best-Effort / Qwen Test
- **Prompt**: `"who wrote the theory of general relativity and when"`
- **Expected**: low score, `user_gate`, `needs_user_confirm=True`
- **On deny**: `offline_best_effort_node`, `answer_model="offline-best-effort"`
- **Corpus**: `general_knowledge.md` has NO relativity content (only speed of light)
- **Purpose**: Forces the deny path using a deterministic local-client double.
  Actual Qwen answer quality belongs to the separate real-inference lane.

### Q4 -- Grok API Connection-Only
- **Prompt**: `"what are the latest features in xAI Grok 4"`
- **Expected**: low score, `user_gate`, `needs_user_confirm=True`
- **On confirm + provider="grok"**: Verify GrokClient.generate() called
- **Mock HTTP**: Return `{choices:[{message:{content:"..."}}]}`
- **Verify request**: `Authorization: Bearer <key>`, `/chat/completions`,
  `model`, `messages`, `max_tokens`, `temperature`
- **Does NOT require**: `GROK_API_KEY` to be set (mock the HTTP layer)
- **Purpose**: Verifies Grok API integration without cost

### Q5 -- Claude API Connection-Only
- **Prompt**: `"explain quantum computing decoherence"`
- **Expected**: low score, `user_gate`, `needs_user_confirm=True`
- **On confirm + provider="claude"**: Verify ClaudeClient.generate() called
- **Mock HTTP**: Return `{content:[{type:"text",text:"..."}]}`
- **Verify request**: `x-api-key` header (NOT `Authorization: Bearer`),
  `anthropic-version: 2023-06-01`, `/messages` endpoint (NOT `/chat/completions`),
  `model`, `max_tokens`, `messages` (NO `temperature`)
- **Does NOT require**: `ANTHROPIC_API_KEY` to be set (mock the HTTP layer)
- **Purpose**: Verifies Claude API integration without cost

---

## Triple-Gate Online API Tests

### Architecture (Post-Refactor)

```
Query -> retrieve_node (N1) -> route_by_score_node (N2)
  miss -> user_gate_node (N3b)
    user_confirmed_online=None -> audit_logger, needs_confirm=True (UI shows buttons)
    user_confirmed_online=True + online_provider="grok" -> pre_action_hook_grok
      -> grok_fallback_node = _external_fallback_node(..., provider="grok", label="Grok")
    user_confirmed_online=True + online_provider="claude" -> pre_action_hook_claude
      -> claude_fallback_node = _external_fallback_node(..., provider="claude", label="Claude")
    a hook that denies -> audit_logger, answer_model="hook-denied"
    declined, or the selected provider unusable -> guardrail_input_node
      -> offline_best_effort_node
  hit -> guardrail_input_node -> local_llm_node (N3a)
A blocked guardrail_input_node -> audit_logger
All four answer nodes -> guardrail_output_node -> audit_logger
ALL paths -> audit_logger_node (N4) -> END
```

Twelve nodes in total. External answers skip `guardrail_input_node`; the triple
gate covers them.

### Gate 1: Score Gate
`route_by_score_node(state, cfg)` decides hit or miss (every number derives from
`config.yaml`'s `retrieval:` block):

- Any hit in the first `LOCAL_CONTEXT_CHUNKS` carries a cosine: the best one must
  reach `min_semantic_score`. RRF rank does not matter.
- `min_rerank_score` can then turn that hit into a miss, never the reverse. It
  ships `null`, so the logit is only audited.
- No cosine at all (keyword-only degrade): `top_score >= min_score`, on the RRF
  scale.

### Gate 2: User Gate (Hardcoded, NOT Config-Driven)
- `user_gate_router`: `confirmed is None` -> `audit_logger` (pause, show buttons)
- **IMPORTANT**: `policy.fallback.require_user_confirm` is UNWIRED: the pause is
  hardcoded in `user_gate_router`. Setting it false does not skip the pause;
  `utils/config_validation.py` refuses to boot on it.

### Gate 3: Availability + Pre-Action Hook Gate
- `user_gate_router(state, grok, claude)`: checks `online_provider` + `client.is_available()`
- confirmed available providers route through their provider-specific pre-action
  hook before generation; deny/timeout/error converges on audit without calling
  the external provider

### _external_fallback_node Shared Implementation

Extracted from the near-identical grok/claude fallback nodes. Parameterized on
`provider` and `label`. Both wrappers are thin 1-line calls.

**Config keys read dynamically**: `send_local_context_to_<provider>`,
`<provider>_max_prompt_chars`

**Audit event**: `<provider>_prompt_truncated` with `original_chars`,
`truncated_chars`, `query`

**Truncation edge case**: When context forwarding is ON, the trailing
"Answer the query..." instruction must survive the truncation. Budget the
variable context, not the framing.

**No fabricated sources**: `answer_sources` is always `[]` for external fallbacks.

### Grok Tests

#### G1: Connection-Only Test (Mock HTTP)
```python
def test_grok_connection_only():
    mock_resp = httpx.Response(200, json={
        "choices": [{"message": {"content": "mocked grok response"}}]
    })
    client = GrokClient(cfg=test_cfg)
    client.api_key = "test-grok-key"
    client._client.post = MagicMock(return_value=mock_resp)
    result = client.generate("test prompt")
    call = client._client.post.call_args
    assert call[0][0].endswith("/chat/completions")
    assert "Bearer test-grok-key" in call[1]["headers"]["Authorization"]
    assert call[1]["json"]["model"] == "grok-4.5"
    assert call[1]["json"]["max_tokens"] == 256
    assert call[1]["json"]["temperature"] == 0.2
```

#### G2: is_available() Contract
- `GROK_API_KEY` set and non-empty -> `True`
- `GROK_API_KEY` unset or empty -> `False`
- Key stripped of whitespace before check

#### G3: Retry Behavior
- 5xx and 429: retried (with backoff)
- 401/403: fail fast (no retry)
- Read timeout: NOT retried (`retry_on_timeout=False`)

#### Triple-Gate Integration, Deny Path, Unavailable
Runnable code: `phase_triple_gate()` in `run_full_verification.py` (its G2-G4).

### Claude Tests

#### C1: Connection-Only Test (Mock HTTP)
```python
def test_claude_connection_only():
    mock_resp = httpx.Response(200, json={
        "content": [{"type": "text", "text": "mocked claude response"}]
    })
    client = ClaudeClient(cfg=test_cfg)
    client.api_key = "test-anthropic-key"
    client._client.post = MagicMock(return_value=mock_resp)
    result = client.generate("test prompt")
    call = client._client.post.call_args
    assert call[0][0].endswith("/messages")  # NOT /chat/completions
    assert call[1]["headers"]["x-api-key"] == "test-anthropic-key"
    assert call[1]["headers"]["anthropic-version"] == "2023-06-01"
    assert "temperature" not in call[1]["json"]  # Claude doesn't send temp
    assert call[1]["json"]["messages"][0]["role"] == "user"
```

#### C2: is_available() Contract
- `ANTHROPIC_API_KEY` set and non-empty -> `True`
- `ANTHROPIC_API_KEY` unset or empty -> `False`

#### C3: Retry Behavior (Parity with Grok)
- 5xx and 429: retried
- 401/403: fail fast
- Malformed response: Claude-specific error mapping

#### Triple-Gate, Cross-Provider, Soul Privacy, Unavailable
Runnable code: `phase_triple_gate()` in `run_full_verification.py` (its C2-C5).

### Cross-Provider Tests

#### X1: Both Enabled, Provider Selects Correct One
```python
def test_online_provider_selects_correct_client():
    grok = MockGrokClient(response="Grok answer")
    claude = MockClaudeClient(response="Claude answer")
    graph = build_graph(retriever=r, llm=llm, grok=grok, claude=claude, cfg=cfg)
    result_g = graph.invoke({..., "online_provider": "grok"})
    assert result_g["answer_model"] == "grok"
    result_c = graph.invoke({..., "online_provider": "claude"})
    assert result_c["answer_model"] == "claude"
```

#### X2: Default Provider Behavior
When `online_provider` is not set, `user_gate_router` defaults to "grok"
(if available).

---

## API Key Redaction Tests

### Background
Commit `78515b0` added Anthropic key redaction with the same rigor as Grok:
- every `os.environ` value is redacted by `utils/logger.py::redact_sensitive`
  (so `ANTHROPIC_API_KEY` and `GROK_API_KEY` get the same treatment)
- `sk-ant-[A-Za-z0-9_-]{20,}` pattern in `utils/logger.py` `_MINIMUM_SECRET_PATTERNS`
- `sk-ant-*` pattern in `config.yaml` `policy.privacy.redact_secrets_like`
- HTTP error text reaches the client only through `utils/public_errors.public_error`
  (the redaction tuple that once lived in `gate.py` moved; R1/R2 grep the new home)

### Test Cases

#### R1: Env-Var Redaction
```python
def test_env_value_redaction():
    logger_src = Path("utils/logger.py").read_text()
    assert "def redact_sensitive" in logger_src
    assert "os.environ.items()" in logger_src
```

#### R2: Pattern Redaction in utils/logger.py
```python
def test_sk_ant_pattern_in_secret_patterns():
    logger_src = Path("utils/logger.py").read_text()
    assert "sk-ant-" in logger_src
```

#### R3: Pattern Redaction in config.yaml
```python
def test_sk_ant_in_privacy_config():
    cfg = yaml.safe_load(Path("config.yaml").read_text())
    patterns = cfg["policy"]["privacy"]["redact_secrets_like"]
    assert any("sk-ant" in str(p) for p in patterns)
```

#### R4: Functional Redaction Test
```python
def test_anthropic_key_redacted_in_errors():
    from gate import _sanitize_error
    raw = "Error: key sk-ant-api03-testkey123456789 failed"
    sanitized = _sanitize_error(raw)
    assert "sk-ant-api03" not in sanitized or "[REDACTED]" in sanitized
```

---

## Due-Diligence Invariant Tests

From `tests/test_due_diligence_invariants.py` (14 test classes):

### TestRagFirstEntry
- `retrieve` is the unconditional graph entry point
- `build_graph` -> `set_entry_point("retrieve")` is present

### TestExternalCallGateRuntimeHalf
- At run time the graph requires user confirmation, the selected
  `online_provider`, and an available client (API key set)
- It deliberately does not read `app.mode`; that half lives in `gate.py`
- Runtime gate fires for each provider independently

### TestExternalCallGateConstructionHalf
- `gate.py` constructs GrokClient/ClaudeClient only when mode=hybrid AND
  `models.<provider>.enabled`; `build_graph` just receives the result
- Offline mode: no external clients constructed

### TestAuditConvergence
- Every path reaches `audit_logger`
- `audit_logger` -> END (no further nodes)
- Audit log written on every path

### TestGuardrailInputAuditConvergence
- I4 extension (Phase 2): a query blocked by the offline `guardrail_input`
  node still converges at `audit_logger` with the blocked `answer_model`
  recorded -- the new node must not create a shortcut around audit logging
- See `docs/NeMo/phase2_implementation_plan.md` Decision 3

### TestSoulReasonGate
- `apply_evolution` refuses empty reason string
- Non-empty reason required for soul mutation

### TestSoulInjectionScanBoundary
- `apply_evolution` refuses injected soul content before any write
- The scan is write-path only: `reload()` adopts a directly edited or
  drift-recovered `soul.md` verbatim, unscanned. A test pins that half too, so
  adding a scan there is a deliberate change (`INVARIANTS.md`)

### TestAuditQueryPrivacy
- With `logging.audit_fields.include_query_hash: true` (shipped), the audit log
  holds a keyed HMAC-SHA256 fingerprint of the query, never its text
- With the flag off, the raw query is persisted (subject only to PII
  redaction). A test pins that leak, so the flag is a privacy control

### TestSanitizerCwdIndependence
- `check_input` and `sanitize_chunk` still filter when the process runs from a
  foreign working directory

### TestMcpNoLlmPath
- `mcp_hybrid_server.py` imports no LLM client and no graph; it calls the
  retriever directly
- Its capabilities declare `"sampling": None`

### TestCoreModuleIsolation
- `gate.py`, `gate_ops.py`, `graph.py` and `mcp_hybrid_server.py` never import
  `agentic`, `sync` or `guardrails`
- `invariant-guard` I6 is the wider check: all six core files, plus `telegram`
  and `opentweet`

### TestHealthEmbeddingsSignalIsStatic
- `/health` reports `embeddings_local` healthy unconditionally. It is a label,
  not a probe: a missing model still shows healthy. Read `index_ready` and
  `graph_ready` for retrieval readiness

### TestFallbackRequireUserConfirmIsUnwired
- **CRITICAL**: `policy.fallback.require_user_confirm` never reaches routing.
  Only `utils/config_validation.py` reads it, to reject any value but `true`
- `gate.py` and `graph.py` both grep-negative for the string
- `user_gate_router` hardcodes `confirmed is None` -> pause
- Config key kept for backward compat but documented as unwired
- Test will FAIL if someone wires it up (deliberate breakage signal)

### TestShippedCoreConfigContract
- Pins the SHIPPED `config.yaml`'s core posture keys
- The out-of-band `agentic:` block had its own shipped-file pin
  (`TestShippedAgenticConfigContract`, removed with that block on
  2026-10-18); the core request path had no equivalent, and the gap is not
  hypothetical -- the operator commit of
  2026-08-07 flipped `app.mode`, the since-removed `app.debug`, and BOTH `models.<provider>.enabled`
  in the shipped file and no test broke, because no test read those keys from it
- Matters specifically for I3: per `INVARIANTS.md`, two of the triple gate's
  three conditions (`mode == "hybrid"`, `<provider>.enabled`) are NOT enforced
  in `graph.py` at all -- they live in `gate.py`'s client construction, and
  `TestExternalCallGateConstructionHalf` above pins that the graph does not
  read them. So a change to these config values silently changes what the
  graph can reach, with the graph-side tests still green. This class is that
  tripwire
- These assertions pin the CURRENT posture, armed included -- not a claim that
  the armed values are the safe ones, only that changing them should be
  deliberate and visible in a diff
- Also pins `policy.fallback.send_local_context_to_grok`/`_claude` are both
  `false` (the load-bearing exfiltration guard) and that `/health` does not
  probe external providers by default

---

## Terminal Console Endpoint Tests

The Agentic (`AG-*`) and SQL (`SQL-*`) console cases were retired on
2026-10-18 with `/ops/agentic` and `/ops/sqlconnect`; both paths now answer
404 and the console no longer calls them.

### Soul Console (`/soul/*`)

All endpoints require `CYCLAW_API_KEY`.

| Test | Method | Endpoint | Body | Expected |
|------|--------|----------|------|----------|
| SC-1 | GET | `/soul` | - | 401 without API key |
| SC-2 | GET | `/soul` | `Authorization: Bearer <key>` | 200, `{soul, version, source}` |
| SC-3 | POST | `/soul/propose` | `{new_soul, reason}` | 200, `{current_sha, proposed_sha, ...}` |
| SC-4 | POST | `/soul/apply` | `{new_soul, reason}` | 200, `{status, version, sha256}` |
| SC-5 | POST | `/soul/apply` | `{new_soul}` (missing or empty reason) | 422, `VALIDATION_ERROR` |
| SC-5b | POST | `/soul/apply` | `{new_soul, reason: "  "}` | 400, `INVALID_REASON` |
| SC-5c | POST | `/soul/apply` | injected `new_soul` | 400, `PROMPT_INJECTION_BLOCKED` |
| SC-6 | POST | `/soul/reload` | - | 200, `{status: "reloaded", version}` |
| SC-7 | POST | `/soul/restore` | - | 200 or 404 (no .bak) |
| SC-8 | POST | `/soul/propose` | - | 429 when rate limited |

### Ops response shape

Every accepted `/ops/*` call returns 200 with one envelope: `{subsystem, action,
exit_code, ok, label, stdout, stderr, parsed, config}`. `config` is that
subsystem's configured switches, read by the gateway itself. A CLI that fails still answers
200, with `ok: false` and its exit code. `parsed` carries the JSON of a
successful fsconnect `list`, `read`, `stat`, `grep` or `glob`, and is null
otherwise. Both connectors ship disabled, and a disabled one answers `ok: true`
with "nothing to do" in `stdout`, so check `stdout` or `parsed`, not `ok` alone.

### Sync Console (`/ops/sync`)

| Test | Action | Body | Expected |
|------|--------|------|----------|
| SYNC-1 | `status` | `{action: "status"}` | Report in `stdout`; `config: {enabled, direction, max_delete, max_transfer, schedule}` |
| SYNC-2 | `sync` + dry_run | `{action: "sync", dry_run: true}` | Dry-run report, nothing copied |
| SYNC-3 | `sync` | `{action: "sync", dry_run: false}` | Full sync |
| SYNC-4 | `schedule` | `{action: "schedule"}` | Schedule enabled |
| SYNC-5 | `unschedule` | `{action: "unschedule"}` | Schedule disabled |
| SYNC-6 | unknown | `{action: "destroy"}` | 422 at the schema boundary |

### Filesystem Console (`/ops/fsconnect`)

| Test | Action | Body | Expected |
|------|--------|------|----------|
| FS-1 | `status` | `{action: "status"}` | Report in `stdout`; `config: {enabled, allowed_roots, writes_enabled, max_file_bytes}` |
| FS-2 | `list` | `{action: "list", root, path}` | `parsed: {entries: [...], count, ...}` |
| FS-3 | `read` | `{action: "read", root, path}` | `parsed: {content, size, injection_flags, ...}` |
| FS-4 | `stat` | `{action: "stat", root, path}` | `parsed: {name, type, size, mode, mtime, ...}` |
| FS-5 | `grep` | `{action: "grep", root, path, pattern}` | `parsed: {matches, match_count, ...}`; literal pattern only, `path` below the root |
| FS-6 | `glob` | `{action: "glob", root, pattern}` | `parsed: {matches, match_count, truncated, ...}` |
| FS-7 | unknown | `{action: "delete"}` | 422 at the schema boundary |

---

## Config Invariants

### Hybrid Mode (Default, shipped 2026-08-07)
```yaml
app:
  mode: "hybrid"
models:
  grok:
    enabled: true
  claude:
    enabled: true
policy:
  fallback:
    require_user_confirm: true  # UNWIRED; any other value refuses to boot
    send_local_context_to_grok: false
    send_local_context_to_claude: false
    grok_max_prompt_chars: 8000
    claude_max_prompt_chars: 8000
  privacy:
    redact_secrets_like:
      - "sk-[a-zA-Z0-9]{20,}"     # OpenAI-style
      - "sk-ant-[a-zA-Z0-9_-]{20,}"  # Anthropic (Claude)
```
- This is the SHIPPED posture: `app.mode: "hybrid"` and both
  `models.grok.enabled`/`models.claude.enabled` are `true` in the real
  `config.yaml`, satisfying two of I3's three gates by default (see
  `docs/THREAT_MODEL.md`'s eighth amendment). The third gate,
  `user_confirmed_online`, is per-request and cannot be pre-set by config.
- User confirmation still required (hardcoded, Gate 2)
- `is_available()` checks API keys (Gate 3)
- Pinned by `TestShippedCoreConfigContract` (see
  [Due-Diligence Invariant Tests](#due-diligence-invariant-tests)) so a future
  edit to these keys shows up as a visible diff, not a silent posture change

### Offline Mode (available via `app.mode: "offline"`)
```yaml
app:
  mode: "offline"
models:
  grok:
    enabled: false
  claude:
    enabled: false
```
- Not the shipped default -- an operator opts into this by editing
  `config.yaml`
- No external clients constructed at all (`TestExternalCallGateConstructionHalf`)
- A low-score query falls through to `offline_best_effort_node` instead of a
  provider fallback

---

## macOS Realism Coverage

Four test files touch macOS/fsconnect behavior, and only some of them exercise
real Darwin syscalls -- the rest are simulated (portable, run on any CI
runner) or purely static. Know which is which before treating a green run on
one of them as proof of real macOS behavior:

| File | Realism | Notes |
|------|---------|-------|
| `tests/test_fsconnect_macos_policy.py` | SIMULATED | `sys.platform`/`os.stat` monkeypatched, cross-platform. |
| `tests/test_macos_fsconnect_setup.py` | REAL | Real subprocess execution of the setup scripts, POSIX-generic. |
| `tests/test_macos_scripts.py` | STATIC | Static content/regex pins, no execution. |
| `tests/test_fsconnect_macos_real.py` | REAL, Darwin-only | Real Darwin syscalls (`/Volumes` gate, Apple-metadata filtering, case-insensitive-APFS overlap, real `EACCES` mapping). `SF_DATALESS`/iCloud-dataless is explicitly NOT made real (can't be created deterministically in CI) and stays covered only by the simulated file above. |
