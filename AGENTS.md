# Repository Guidelines

For any AI agent working in CyClaw. Explicit user instructions govern scope. Load a skill or a long document only when the task needs it.

## Sources of truth

Running code and `config.yaml` determine behavior. `CLAUDE.md` is the detailed contract (routes, traps, commands). `INVARIANTS.md`, `docs/THREAT_MODEL.md` and `SECURITY.md` cover security, `setup-guide.md` installation, active workflows CI. Dated audits, memory, issues and draft PRs are leads, not guarantees.

Before GitHub work, check the branch, dirty state and open-PR overlap, then fetch `origin/main`. Preserve unrelated edits. Use an isolated checkout for divergent or dirty work. Never reset an unknown checkout.

## Structure and shipped behavior

- `gate.py` is the FastAPI gateway; `gate_ops.py`, `gate_auth.py` and `gate_memory.py` register its route groups. `graph.py` owns routing, `retrieval/` hybrid search and indexing, `llm/` model clients, `utils/` and `schemas/` shared contracts.
- `mcp_hybrid_server.py` is sanitized, retrieval-only MCP with no generation or sampling path.
- `agentic/` (`fsconnect`, `netconnect`), `sync/`, `guardrails/`, `telegram/` and `opentweet/` are out of band. `memory/` is a separate default-off subsystem.
- `retrieval.min_rerank_score: null` only audits the reranker's best logit. A number may turn a hit into a miss, never the reverse. BM25 stays JSON, never pickle.

Read live switches before calling a feature active. Shipped mode is hybrid with Grok and Claude enabled, but each external answer needs per-request confirmation and an available client. Guardrails (NeMo, with deterministic checks when it degrades) and Numbat's NDJSON projection ship on. Numbat's pre-action hook and CEL monitor, auth, memory, sync, both connectors and both channels ship off.

Local generation accepts only loopback or an exact host in `models.local_llm.trusted_hosts` (ships `[]`); anything else fails with `ENDPOINT_TRUST`. That is operator trust, not cloud consent.

`/query` always enforces same-origin and needs a session or device token only when `auth.enabled` is literal true. API-key routes fail closed while `CYCLAW_API_KEY` is unset; only an enabled admin login also passes. Cookies are refused cross-site and need their CSRF token on writes. `security.api_key_optional` (ships false) needs a loopback socket peer, no forwarding headers and a non-cross-site request. `/index/build` always needs those same three, plus the key once one exists.

## Six security invariants

1. Retrieval is the unconditional graph entry.
2. Graph edges decide routing, never a model.
3. External fallback needs hybrid mode, literal provider enablement, and confirmation of the selected, available provider. Destination checks and hooks can only narrow access.
4. Every path converges on `audit_logger`, then END.
5. `POST /soul/apply` needs a human reason, an injection scan and atomic replacement. Restore, startup drift recovery and `/soul/reload` do not enforce that scan. Read-only checks must not rewrite the soul.
6. `gate.py`, `gate_ops.py`, `gate_auth.py`, `gate_memory.py`, `graph.py` and `mcp_hybrid_server.py` never import out-of-band modules, or the reverse. Use the existing bridges or subprocesses.

Telemetry suppression runs before heavy imports; it is not a network firewall. `audit.jsonl` is synchronous and authoritative. Keep private corpus, raw queries, credentials, indexes, logs and local databases out of commits and reports.

## Build, verify, style

Use Python 3.12 and an existing environment if there is one. Otherwise install the platform's hashed `locks/` per `setup-guide.md`: plain Torch on macOS, `+cpu` on Linux and Windows. `constraints.txt` caps editable installs. Do not invent extras or copy pins from memory. Run `bash scripts/ensure-githooks.sh` once per clone. From the root:

    python -m retrieval.indexer
    python gate.py
    python mcp_hybrid_server.py
    python -m ruff check --select F,B,S .
    python .claude/skills/invariant-guard/check_invariants.py
    python .claude/skills/dotenv-guard/check_dotenv.py
    python .claude/skills/doc-sync/doc_sync.py

Verify in this order: run the changed code and read its output and side effects, lint (`actionlint` for workflows), then let draft-PR Actions run the suites, the 80% coverage gate and the four platform test legs. Ruff F/B/S blocks; broader Ruff, WPS and mypy are advisory. Run one focused test file only when nothing else exercises the risk. Never run the full suite, coverage or LoRA tests routinely. Set `GROK_API_KEY=dummy`, spend no provider tokens, and use disposable soul, index and log paths. Say whether evidence is local, mocked, live-provider or CI.

A moderate or larger PR also updates the README, `docs/*.md` and dependency files it touches and deletes stale statements there.

Style: four spaces, typed Python, snake_case, 120 columns, named logging, tunables in config. Docstrings only at the top of a file or function, `#` elsewhere.

## Skills

Codex selects from `.agents/skills/` through the [inventory](.codex/README.md) and follows the [workflow overlay](.codex/Codex_instructions.md). Other drivers use `.claude/skills/`. A skill does not widen authorization. Live memory belongs in `docs/memories/`.

## Git, reviews, completion

Branch as `<driver>/<topic>` (`claude/`, `codex/`, `grok/`, `kimi/`, `agent/`, `CyClaw/`, `cyclaw/`). Commit as `[prefix] - subject` under the runtime's own identity, never `CyClaw Agent`. Keep an existing PR's branch when fixing it. Without explicit authorization, never commit or push `main`, merge, rewrite published history, comment, or request reviews. An authorized rewrite uses an exact-SHA `--force-with-lease`. Never pass `--no-verify` or set a hook's operator override.

Consolidate or stack PRs that share files, and trial-merge them in order. Refresh `origin/main` and the PR head before claiming readiness.

Check review findings against the actual head; a bot's claim is not evidence. Drafts follow `.github/PULL_REQUEST_TEMPLATE.md`. Report pending, skipped and failed checks separately, on the exact pushed head. Flag workflows, Dockerfile, locks, hooks, guardrails, security docs, agent instructions and hosted prompts for human review.
