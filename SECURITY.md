# CyClaw Security Policy

> **Two files, one policy.** This copy owns the **security model summary** and the **Accepted Dependency Risks** register below — the acceptances `requirements.txt`, `.trivyignore.yaml`, `.osv-scanner.toml`, and the `pip-audit` workflow all encode. The full reporting, triage, severity, and coordinated-disclosure process lives in [`.github/SECURITY.md`](.github/SECURITY.md), which is the copy GitHub displays (`.github/` wins the community-health precedence). Update the file that owns the section rather than copying it across.

## Reporting a Vulnerability

Open a private security advisory on GitHub ([cgfixit/CyClaw](https://github.com/cgfixit/CyClaw/security/advisories)) or contact the maintainer via [cgfixit.com](https://cgfixit.com). Do not open public issues for exploitable findings — on a public repository every issue is public the moment it is filed. Full process: [`.github/SECURITY.md`](.github/SECURITY.md).

## Security Model (Summary)

CyClaw is an **offline-first, loopback-only** local AI gateway. Items 1–6 are the pinned security invariants, each with its test in [`INVARIANTS.md`](INVARIANTS.md) and its history in [`docs/THREAT_MODEL.md`](docs/THREAT_MODEL.md); items 7–9 are supplementary controls that sit beside them, not invariants:

1. **RAG-first** — `retrieve` is the unconditional LangGraph entry node; no bypass edge exists.
2. **Topology = policy** — routing is done by score gates in graph edges, never by prompts.
3. **Triple-gated external access** — Grok/Claude require `app.mode=="hybrid"` AND `models.<provider>.enabled` AND per-query human confirmation. The shipped config satisfies the first two gates for both providers; the per-query confirmation cannot be pre-set, and a usable provider key is still required at the call site.
4. **Audit convergence** — every path terminates in `audit_logger` (keyed HMAC-SHA256 query fingerprints, PII + secret redaction, append-only JSONL).
5. **Soul governance** — identity evolution requires a human-authored reason; atomic writes; SHA-256 drift detection on startup.
6. **Out-of-band connectors** — `agentic/`, `sync/`, `guardrails/`, `telegram/`, and `opentweet/` are never imported by the core six (`gate.py`, `gate_ops.py`, `gate_auth.py`, `gate_memory.py`, `graph.py`, `mcp_hybrid_server.py`), and never import them. `sync/` and `agentic/` ship disabled and run via audited argv-list subprocess shims. Guardrails ships enabled with a required NeMo dependency. Missing or failed live NeMo checks run deterministic input and soul-leak checks on every answer route and record `guardrail_degraded`. Grounding remains local-only. A fallback refusal also records `guardrail_blocked`; an unexpected wrapper error ends generation without replay. These checks cannot grant a route. Explicit `guardrails.enabled: false`, or an absent block, leaves the graph guards as pass-through. The agentic verification executor, its process sandbox, the GitHub coding loop and the SQL connector were removed in October 2026; `agentic/` now holds only the filesystem and passive network connectors, neither of which executes repository code (`docs/THREAT_MODEL.md`, nineteenth amendment).
7. **No unsolicited secondary telemetry** — every vendor telemetry/analytics path is disabled before the dependency that reads it initializes: canonical env maps (`utils/telemetry_kill.py`) applied at import time by every Python entry point AND delivered as literal environment at every process boundary (Docker ENV, launchers, generated launchd plists / Windows tasks / cron lines, `/ops/*`, rclone and pre-action-hook children), plus the post-import ONNX Runtime API call at the load seams. `gate.py` prints a verification table at startup; the other appliers enforce silently and are pinned by tests + the `otel-hardening` checker. Stated precisely: these controls silence telemetry readers — they are **not** a general network kill switch, and CyClaw's *intentional* egress is governed by its own gates (see **Egress classification** below).
8. **Loopback binding** — `127.0.0.1:8787` (gateway) and `127.0.0.1:11434` (Ollama); request bodies capped at `security.max_request_body_bytes` (1 MiB, 413 above it); per-IP rate limiting; strict security headers + TrustedHost. Operator routes (`/soul/*`, `/ops/*`, `/audit/summary`, `/memory/*`, `/query/export/html`) need `require_api_key`'s credentials: Bearer `CYCLAW_API_KEY` or the console cookie, both of which fail closed while the key is unset, or (with `auth.enabled`) an enabled admin's login, the one credential that works without the key; `/query`, `/index/build` (loopback peer + same-origin + no forwarding header, plus the key once set), `/console/session`, and the session-governed `/auth/*` routes have their own gates ([`INVARIANTS.md`](INVARIANTS.md) Rule 6, threat-model amendments fourteen, fifteen, and eighteen).
9. **Commit-time gate** — the tracked `.githooks/` (`_security.sh` + `security.conf`, installed by `scripts/ensure-githooks.sh`) refuse commits that carry secrets, private data, or protected-path edits, and refuse pushes that carry secrets or private data or rewrite a protected branch, unless an explicit operator override is set; a protected-path edit that reaches `pre-push` without the pre-commit hook gets a reminder only ([`docs/GITHOOKS.md`](docs/GITHOOKS.md)). A speed bump for people and agents, not a boundary: `gitleaks.yml` and the `main` ruleset are the controls.

## Accepted Dependency Risks

These are tracked, deliberate exceptions — re-reviewed at every release.
Python exceptions are encoded in the relevant pip-audit/OSV/Trivy configuration;
Debian image exceptions, when there are any, are encoded only in `.trivyignore.yaml` for Trivy; none is active now.

### Debian container base — trixie, bookworm exceptions retired (#1816)

- **Status:** the image runs on `python:3.12-slim-trixie` (Debian 13), pinned by
  digest, since the #1816 D3 decision on 2026-12-07. There is no active Debian
  image exception and nothing here is a risk acceptance.
- **The retired bookworm exceptions.** Six time-limited exceptions **lapsed on
  2026-12-01 and were not renewed**, per the 2026-11-16 owner decision in
  [#1816](https://github.com/cgfixit/CyClaw/issues/1816) (D1). They covered:
  - GnuTLS CVE-2026-88647, -88648 and -67693;
  - krb5 CVE-2026-107708 and -107778;
  - libtirpc3 CVE-2026-85977.

  The trixie base ships none of GnuTLS, krb5 or libtirpc, so all six findings
  are gone from the image rather than accepted. Their `.trivyignore.yaml`
  entries were deleted on 2026-12-08, in a protected-path commit the
  operator authorized (`docs/GITHOOKS.md`). The four chromadb entries remain.
- **Evidence:** [2026-12-07 scanner refresh](docs/audits/2026-12-07-scanner-refresh-1816.md).
  It records:
  - the exact application image, built and scanned by Trivy v0.72.0 with
    suppressed records shown;
  - before and after counts for bookworm and trixie;
  - a live boot smoke of the final image.
- **Fixed in the image, not accepted:** the runtime stage of the `Dockerfile`
  pins exact `trixie-security` versions:
  - `libssl3t64`, `openssl` and `openssl-provider-legacy` `3.5.10-1~deb13u1`;
  - `libzstd1` `1.5.7+dfsg-1+deb13u1`;
  - `login.defs` and `passwd` `1:4.17.5-0+deb13u1`.

  `ca-certificates` is pinned at `20250419+deb13u1` in both stages. Refresh
  these pins with every base-digest bump; never `apt-get upgrade` the whole
  image.
- **Base digest re-pinned 2026-12-26** to the `3.12-slim-trixie` image built
  2026-12-19 (`sha256:df5f432e…`, [#1885](https://github.com/cgfixit/CyClaw/issues/1885)).
  That base already ships every version above, plus glibc `2.41-12+deb13u6`
  (DSA-6693-1), so the pins now hold a floor and the `apt-get install` upgrades
  nothing.
- **An exact pin fails the build when Debian supersedes it.** DSA-6714-1
  replaced shadow `1:4.17.4-2+deb13u1` with `1:4.17.5-0+deb13u1` between
  2026-12-15 and 2026-12-16. From then until the 2026-12-26 re-pin no image
  built, so the scheduled Trivy image scan had nothing to scan. A red
  `docker-build` or Trivy image job whose log says `Version '…' was not found`
  means the pins need moving, not that a finding appeared.
  Evidence: [2026-12-26 resync](docs/audits/2026-12-26-security-alert-resync.md).
- **No installer in the runtime image.** pip runs only in the builder stage,
  which runs `pip check` and then uninstalls pip. The runtime stage deletes the
  base image's own pip, its scripts and ensurepip's bundled pip wheel, and fails
  its own build if `pip` is importable. This retires the findings for pip's
  vendored `msgpack`, `urllib3` and `setuptools` copies, and the stale
  `pip-25.0.1.dist-info` ghost. CI asserts the same on the built image.
- **Review rule:** any new exception needs:
  - fresh image evidence;
  - an exact package/version scope;
  - an expiry;
  - an explicit owner decision recorded in #1816.

  Trivy's `--show-suppressed --format json` exposes ignored findings. A green
  SARIF upload proves neither that findings are absent nor that they are
  remediated.

### chromadb 1.5.9 — CVE-2026-45829 / [PYSEC-2026-311](https://osv.dev/vulnerability/PYSEC-2026-311) (Critical) and siblings CVE-2026-45830 / CVE-2026-45831 / CVE-2026-45833

- **What they are:** the Chroma **Python FastAPI server** (`chroma run` / `HttpClient` / `/api/v2`) surface. No upstream patch available for 1.5.9 as of 2026-08-26.
  - CVE-2026-45829: pre-auth RCE — embedding-function config is instantiated before the auth check (`trust_remote_code` passthrough).
  - CVE-2026-45830 ([GHSA-2wm9-hf6c-p5cr](https://github.com/advisories/GHSA-2wm9-hf6c-p5cr)): authenticated IDOR — any authenticated HTTP user can read/write/update/delete any collection.
  - CVE-2026-45831: SimpleRBACAuthorizationProvider evaluates permissions without verifying tenant/database/collection scope.
  - CVE-2026-45833: authenticated code injection via embedding-function config for a caller with `UPDATE_COLLECTION` (post-auth sibling of 45829).
- **Why accepted:** CyClaw never runs the Chroma server. It uses the **embedded `PersistentClient`** exclusively (path from `config.yaml`), in-process, with `anonymized_telemetry=False` and no `trust_remote_code`. There is no Chroma network listener, no SimpleRBAC, and no `/api/v2` to attack; the vulnerable code paths are unreachable in this deployment. pip-audit on main first reported 45830/45831/45833 on 2026-08-25; they share the already-accepted 45829 HTTP-server surface.
- **Last reviewed:** 2026-10-23 against the OSV API for `chromadb==1.5.9`; PyPI still publishes 1.5.9 as latest. All four advisories remain active with no fixed version, and the two `PersistentClient` sites in `retrieval/vector_store.py` remain embedded-only. OSV-Scanner and Trivy suppressions expire on 2027-02-01 under the standing acceptance. This also covers #1657 T1.
- **Telemetry at this pin:** chromadb 1.5.9's PostHog product-telemetry path is **dead code** (the `posthog` extra is no longer a dependency; `Settings(anonymized_telemetry=False)` is belt-and-suspenders). The live kill for Chroma's *separate* OTel exporter path is `CHROMA_OTEL_GRANULARITY=none` in `utils/telemetry_kill.py`. A chromadb bump that reintroduces a live PostHog SDK is an explicit re-review trigger, not "the flag is still false so we are fine."
- **Guardrails:** any future change introducing `chromadb.HttpClient` or a standalone Chroma server MUST be treated as a security regression and re-open this assessment.
- **Review date:** next chromadb release or 2027-02-01 (when the OSV-Scanner and Trivy suppressions expire), whichever comes first.

### nltk 3.10.4 — retires the PYSEC-2026-3740 acceptance

- **Pin:** `nltk==3.10.4` in the pip and conda manifests, with regenerated runtime and CI locks.
- **Evidence (2026-10-23):** the [OSV advisory](https://osv.dev/vulnerability/GHSA-8mgp-746c-j5xp) lists 3.10.3 as `last_affected`. Fresh OSV queries report the model-artifact finding for 3.10.3 and no advisories for 3.10.4. Both the pip-audit `PYSEC-2026-3740` ignore and OSV `GHSA-8mgp-746c-j5xp` ignore are removed; this is a version upgrade, not a renewed exception.
- **Reachable behavior:** `retrieval/stemmer.py` still uses only `PorterStemmer`, with regex tokenization and a 256-character token cap. The PorterStemmer DoS fix remains in the 3.10.3+ range. Never introduce `nltk.data.load()`, downloader/punkt or model-artifact APIs without a fresh assessment.

### pillow 13.0.0 — retires the pillow 12.3.0 acceptance

- **Pin:** `pillow==13.0.0` and `fastembed==0.9.1` in `constraints.txt`, the conda manifest, and the regenerated runtime locks.
- **Evidence (2026-10-29):** [FastEmbed 0.9.1](https://pypi.org/pypi/fastembed/0.9.1/json) requires `pillow<14.0,>=10.3.0` on Python 3.12. 0.9.0 required `pillow<13`. OSV records [PYSEC-2026-4327](https://osv.dev/vulnerability/PYSEC-2026-4327) and [PYSEC-2026-4332](https://osv.dev/vulnerability/PYSEC-2026-4332) as fixed in pillow 13.0.0, along with the image and Arrow advisories previously accepted at 12.3.0. The pip-audit `PILLOW_IGNORES` list is removed. Chromadb CVE-2026-45829 / 45830 / 45831 / 45833 ignores stay.
- **Prior block:** #1742 failed with `ResolutionImpossible` because fastembed 0.9.0 capped pillow below 13. That cap is gone in 0.9.1. `nemoguardrails==0.24.1` requires `fastembed>=0.2.2`, so 0.9.1 resolves.
- **What this is not:** a new exception. A pin below 13.0.0 reopens the assessment. The [text/RAG memo](docs/security-philosophy/pillow-risk-acceptance.md) is the historical record of the retired acceptance, not a live exception.

### Open advisories on the current pins — tracked, not accepted (2026-12-26)

Nothing in this subsection is a risk acceptance, and no scanner ignore was
added for any of it. The daily `pip-audit` job reports all four packages and
stays red on `main` until they are fixed or the owner decides otherwise.
Evidence and the resolver output: [2026-12-26 resync](docs/audits/2026-12-26-security-alert-resync.md).

| Package (pin) | Advisory | Fixed in | Status |
|---|---|---|---|
| `filelock` 4.2.4 (transitive) | 30 advisories, 5 medium and 25 low (CVE-2026-144333 … 144405) | 4.3.0 (one in 4.2.12) | A lock-only bump: pinning 4.3.3 moves that one line and nothing else. Waits for the lock regeneration in [#1776](https://github.com/cgfixit/CyClaw/issues/1776). |
| `transformers` 5.20.2 (transitive) | CVE-2026-145808 / GHSA-p9cj-vqc4-6qf6, high: the `transformers serve` command does not enforce its model pin | 5.25.0 | Not a lock-only bump. 5.25.0 requires `huggingface-hub>=2.4.0`; today's `huggingface-hub==1.32.0`, `sentence-transformers==6.1.0` and `fastembed==0.9.1` all exclude hub 2.x. CyClaw never starts `transformers serve`; Transformers is loaded in-process by `sentence-transformers` only. Owner decision in #1776. |
| `orjson` 3.13.0 (transitive) | CVE-2026-111182, -111186, -111189, -120506 | none released | No first-party import. Tracked in [#1887](https://github.com/cgfixit/CyClaw/issues/1887). |
| `pillow` 13.0.0 | CVE-2026-137940 / GHSA-rr9w-vmjp-9cg9, medium: `ImageMath` integer divide and modulo can crash the process | none released | No first-party `PIL` import; nothing in CyClaw calls `ImageMath`. 13.0.0 is still the newest release. |

## Accepted Workflow Risks

These are deliberate GitHub Actions exceptions — documented so a dismissed code-scanning alert is not the only record.

### Alert 1726 — `actions/untrusted-checkout` in `codex-apply-fixes.yml` (won't fix, 2026-10-04)

- **What it is:** CodeQL `actions/untrusted-checkout/high` on the candidate job's checkout of the approved PR head (`ref: needs.gate.outputs.head_sha`) inside a workflow that can later execute code on that tree. Trigger surface includes `issue_comment` / `pull_request_review_comment` (privileged relative to a plain `pull_request` workflow).
- **Why accepted:** Codex must run against the exact owner-approved head to apply fixes. The job cannot substitute the default branch for the candidate tree.
- **Mitigations in place:**
  - Owner-only + same-repo gates before any checkout (`github.actor == github.repository_owner`, head repo must equal `github.repository`).
  - Candidate checkout uses `persist-credentials: false` and a read-only `contents: read` job token.
  - Apply-fixes prompt is loaded from a **second** checkout of the default branch into `$RUNNER_TEMP`, never from the PR tree.
  - Publication runs on a **separate** job/runner and consumes only a data patch — never candidate `.git` state, hooks, or local action definitions (see workflow header).
  - The parent comment whose body steers Codex must come from an allowlisted `[bot]` login **and** an account GitHub reports as `type: "Bot"`; a user account cannot pass by name alone. Locked by `tests/test_codex_apply_fixes_bot_gate.py` (2026-12-08, closing a #1816 re-review residual).
  - `secrets.CODEX` in the candidate job: the action keeps the key in its Responses API proxy, which reads it from stdin, marks itself non-dumpable and mlocks it, and Codex runs after `drop-sudo`. The workflow adds three controls:
    - it enforces Yama `ptrace_scope >= 1` before Codex, so Codex cannot read the memory of the runner process that holds the job's secrets, and fails closed without Yama;
    - the publish job refuses a patch that adds an OpenAI- or GitHub-credential-shaped string;
    - the report job redacts such strings from Codex's posted summary.
    These are locked by `tests/test_codex_apply_fixes_secret_exposure.py` (2026-12-08, closing the second #1816 re-review residual). A transformed key, such as a base64 copy, is not caught by the pattern checks, so the isolation controls carry the weight.
- **Residual:** A future workflow edit that re-introduces credentialed checkout of untrusted code, drops the owner/same-repo gate, or executes PR-supplied actions/scripts under a write token voids this acceptance. Re-open alert 1726 (or a successor) rather than dismissing again without updating this section.
- **Related standing control:** `pr-review.yml` documents its `pull_request_target` trigger with an inline `zizmor: ignore[dangerous-triggers]` rationale (trusted base; owner-only same-repo; candidate code never executed).
- **Last reviewed:** 2026-12-08 against `codex-apply-fixes.yml` on main `b22c8fb6` (#1816 item 4). Changes since the `ae767ed9` review: action pin bumps (setup-python v7.1.0, codex-action v1.14) and a stricter publish path guard (`--no-renames`, case-folded paths, instruction directories and file names denied). Re-checked in the file, not inferred from alert state:
  - the `gate` job requires the owner as comment author, `actor` and `triggering_actor`; a same-repo, owner-authored, open PR that is not the default branch; and an approval bound to the full 40-character head SHA;
  - `candidate` holds only `contents: read`, checks out with `persist-credentials: false`, and reads its prompt from a default-branch sparse checkout moved to `$RUNNER_TEMP`; request context reaches scripts through `env`, never `${{ }}` interpolation;
  - `publish` re-verifies the PR identity and head and applies a size-capped data patch to a fresh checkout. Git runs with empty hooks, no fsmonitor, external diff, textconv or global/system config. The path and mode guard runs before the commit, the token exists only in the push step, and the push uses an exact `--force-with-lease`.
- **Residual noted in this review (not a regression):**
  - The parent-comment allowlist matches on login only and ignores `user.type`. It includes the bare `gitleaks` login, which is an ordinary user name, not a `[bot]` app identity. The owner still has to approve the exact SHA, so this is a prompt-steering path into Codex, not a write path. The publish deny-list still bounds where a patch can land. Fixed by [#1881](https://github.com/cgfixit/CyClaw/pull/1881), which also requires `type: "Bot"`.
  - `secrets.CODEX` is present in the `candidate` job beside the checked-out tree. The tree is owner-authored and same-repo, but it can include agent-written commits. The action keeps the key in a non-dumpable proxy; [#1881](https://github.com/cgfixit/CyClaw/pull/1881) adds same-user ptrace isolation, a credential-shaped-patch refusal and summary redaction.
- **Review date:** next change to the `codex-apply-fixes.yml` gate/candidate/publish jobs, or 2027-03-01, whichever comes first.

## Code-scanning dismissals

Effective 2026-11-07 (issue #1779), every code-scanning alert dismissed in this repository needs a dismissal reason **and** a one-sentence comment. The comment says what was checked, the scope or revision it was checked at, and any expiry or reopen trigger. Example: `False positive: graph.py@abc1234 passes a constant, not user input; reopen if the call site takes request data.` When an existing assessment covers the same finding and path, link it instead: a section of this file, `.github/SECURITY.md`, or an issue such as #1748.

- **Scope:** new dismissals only. Dismissals made before 2026-11-07 stay as they are. The 2026-11-05 count was 1,403 dismissed alerts, 1,269 of them without a comment. Re-review an old alert only for its own reasons, never just to add a comment.
- **Agents:** an agent that dismisses an alert writes the comment itself. An empty comment counts as a policy violation, not as a missing detail.
- **Enforcement is reporting, not a hard gate.** GitHub accepts a dismissal with no comment, and no repository setting here makes one required. [`dismissal-comments.yml`](.github/workflows/dismissal-comments.yml) runs [`scripts/check_dismissal_comments.py`](scripts/check_dismissal_comments.py) weekly or on demand. It uses a read-only `security-events: read` token. It lists every dismissal since the effective date whose comment is null, empty or whitespace-only, and it fails the run when it finds one. Exit `2` means an API or auth error, which is not the same as "no gaps". The job never dismisses, reopens or edits an alert.
- **What a missing comment means:** an auditability gap. It is not evidence that the dismissal was wrong. Whether a dismissal was correct still depends on the finding, the reachable path and the compensating controls.

## Verification

- `GROK_API_KEY=dummy python -m pytest tests/ -q` — full suite (mocked externals; no live services needed). CI runs it; agents verify per `CLAUDE.md` §5 instead
- `pip-audit -r requirements.txt -r requirements-test.txt` — dependency CVE sweep (also runs in CI)
- `python3 .claude/skills/invariant-guard/check_invariants.py`, `python3 .claude/skills/config-guard/check_config.py`, `python3 .claude/skills/dotenv-guard/check_dotenv.py` — static invariant, config, and secrets-handling checks; `tests/test_due_diligence_invariants.py` and `tests/test_terminal_contract.py` pin the gate, soul, scanner, and console contracts
- Network audit: zero non-loopback connections expected in offline mode (see telemetry kill-switch docs in `docs/security-philosophy/cyclaw_telemetry_kill.env`)
- `python3 .claude/skills/otel-hardening/check_otel.py --strict` — telemetry-kill value oracle, boundary delivery, and egress-classification sweep; `bash .claude/skills/otel-hardening/verify.sh` runs its mutation self-test

## Egress classification

Every component that can touch a network carries exactly one class — the full
machine-readable inventory (with official source URLs, affected versions, and
review dates) lives in `.claude/skills/otel-hardening/check_otel.py`, whose
strict mode fails when a new dependency, executable, connector, scheduled job,
or launcher lands unclassified:

1. **Unsolicited telemetry/analytics, disabled via an official control** —
   LangSmith/LangChain tracing, ChromaDB PostHog + legacy 1.5.9 `CHROMA_OTEL_*`
   OTel, huggingface_hub's telemetry ping, NeMo Guardrails usage stats,
   ONNX Runtime (env `ORT_DISABLE_TELEMETRY=1` pre-import for the
   non-Windows 1DS path added in v1.29.0, plus
   `onnxruntime.disable_telemetry_events()` at the load seams — on Windows the
   ETW path only leaves the box when an external trace session collects it,
   the API cannot undo an init-time event, and absolute suppression requires a
   `--no_telemetry` private build CyClaw does not claim), the generic OTel SDK
   (with `OTEL_CONFIG_FILE`/`OTEL_EXPERIMENTAL_CONFIG_FILE` removed outright
   because declarative config outranks the SDK-disable values), GitHub CLI
   usage telemetry (`GH_TELEMETRY=false` in every governed environment, so a
   `gh` the operator runs from one inherits it), and
   PowerShell host telemetry (`POWERSHELL_TELEMETRY_OPTOUT=1`, which pwsh
   reads once at its own startup — the installed cmd shim and generated task
   wrappers set it *before* the `powershell` line; setting it inside a running
   host cannot un-send that host's startup event).
2. **Ancillary update/version checks (egress, not telemetry)** — gh update
   notifiers, PowerShell update check, pip's version check, the hf CLI's
   update check and Homebrew analytics (both shell-only: no CyClaw code
   launches those programs; `macos/setup-from-clone.sh` exports
   `HOMEBREW_NO_ANALYTICS=1` before its own `brew` calls). Kept in a separate
   map (`UPDATE_CHECK_OPT_OUT`) so no report counts them as telemetry.
3. **Intentional, policy-gated feature traffic** — triple-gated Grok/Claude
   cloud fallbacks, Telegram and OpenTweet
   (first-party httpx clients performing intentional remote API operations;
   there is no installed vendor SDK and therefore no SDK telemetry key to
   set), rclone/Dropbox corpus sync, and
   the one-time embedding-model bootstrap fetch (`HF_HUB_OFFLINE`/`TRANSFORMERS_OFFLINE` stay conditional
   on the model being cached, or on the opt-in
   `models.embeddings.offline_after_index` flag plus a completed retrieval
   index already on disk — #1255 Phase B, default `false`). Never mislabeled
   as telemetry, never blocked by the kill maps.
4. **Local-only observability/storage** — `audit.jsonl`, `spend.jsonl`, and
   the Numbat projection (`logs/numbat-events.ndjsonl`): a **second sensitive
   local log**, not telemetry — every event carries hostname/username/uid
   endpoint metadata; it ships `numbat.enabled: true` and is disabled with
   `numbat.enabled: false`; no runtime HTTP sink exists or is implicitly
   configured, and it never belongs in the env kill map. Ollama traffic is
   loopback inference; the daemon's own cloud/web features are daemon policy —
   local-only mode requires `OLLAMA_NO_CLOUD=1` (or `disable_ollama_cloud`)
   set on the independently-running daemon, then a daemon restart.
5. **No mechanism found (negative findings, dated in the inventory)** — LM
   Studio (no documented telemetry env switch; its updater/model/cloud
   operations remain app-level policy), fastembed (no telemetry of its own;
   its first-use CDN model fetch is functional egress when a NeMo
   feature invokes that loader; active gateway check flows need no
   embedding fetch), git's local subcommands (documented out of the overlay:
   it reads none of the canonical names), and the core web/runtime/dev
   libraries. The operator install and setup
   surface's own fetches are category 3, not here: the installers' `git
   clone`/`pull` of the repository, `pip` and `uv` index access in the installers, the Dockerfile,
   the lock-refresh scripts and the cloud venv driver, the Dockerfile's
   build-stage `apt-get` install, the setup script's `gh auth` calls (gh's own
   telemetry and update checks stay in categories 1 and 2), the confirmed Homebrew
   Python install, the confirmed Ollama model pull and the Ollama
   installer/download page, and the loopback readiness probes (`curl`, the
   Windows smoke suite's PowerShell HTTP cmdlets) -- all operator- or
   sandbox-initiated, never telemetry, pinned to their spawn sites by the
   `otel-hardening` checker.

`CYCLAW_TELEMETRY_KILL` no longer exists: it was set in the Docker surfaces
but read by no code — a decorative marker advertising enforcement that
Python-side maps actually provided. The real canonical values now ride the
image ENV instead.

## Sensitive paths and hook limits

Sensitive paths are listed in `.github/CODEOWNERS`; changes there are review-requested automatically.

Bidi and tag-character checks in `.githooks/_security.sh` skip a hit only when the file name matches the media-only `SEC_MEDIA_GLOBS` list (raster images, audio/video, fonts and PDF), the line is invalid UTF-8, and `iconv` is available. Archives, Office documents and executables are not exempt; valid UTF-8 media-looking text is reported too. Filename colons are encoded as `%3A` in scan records so they cannot spoof a media suffix; tag messages and raw-blob refs never receive the media exception. Renames scan destination bytes, so an unchanged media blob renamed to an executable or archive is checked under its new name. Secret patterns still run on every file. These are raw-byte scans, not archive unpacking or media decoding. Hooks remain a speed bump; CI remains the enforcement layer.

## Issue #1526 residual decisions (2026-10-12)

This register records the closure scope of [#1526](https://github.com/cgfixit/CyClaw/issues/1526).
It is not a new exhaustive security scan. Merge the linked implementation drafts
and require their platform checks before closing the umbrella.

| Concern | Disposition and boundary |
|---|---|
| TLS cookie deletion and public paths | Correct secure deletion attributes; redact paths containing spaces and UNC paths; retain distinct Windows corpus-relative citations. Implemented by [#1635](https://github.com/cgfixit/CyClaw/pull/1635); see [authentication design](docs/AUTHENTICATION_DESIGN.md). |
| Git origin and helper lifetime | **Moot since 2026-10-18:** the agentic clone workspace this row covered was removed (`docs/THREAT_MODEL.md`, nineteenth amendment); kept as the closure record. Independent origin pin and bounded helper-tree lifetime are owned by [#1630](https://github.com/cgfixit/CyClaw/pull/1630) (including startup/cleanup corrections), linked to [#1558](https://github.com/cgfixit/CyClaw/issues/1558). Require its checks and review; this umbrella does not duplicate that implementation. Global/system Git config and credential helpers remain operator-trusted. |
| Lock and wheel truthfulness ([#1631](https://github.com/cgfixit/CyClaw/pull/1631)) | Validate every maintained runtime/CI lock against its inputs, constraints and recorded hashes; stage whole refresh groups before publication; compare base wheel metadata. This detects drift, not reproducibility against a changing package index. Abrupt host failure during multi-file publication is detected by the stamp; it is not a filesystem transaction. |
| Codex patch publication (#1631) | Bound the patch before upload and after download; require the exact approved old head at the remote update and a single child commit. Same-repository gating is already present. Workflow trust/ruleset governance and alert 1726 remain recorded in #1558 and the workflow-risk register above; accepted alert status is not remediation. |
| Encrypted scheduled sync ([#1632](https://github.com/cgfixit/CyClaw/pull/1632)) | Retrieve only `RCLONE_CONFIG_PASS` at execution time from macOS Keychain or Windows Credential Manager; never write it into a schedule. Missing interactive unlock, inaccessible credentials or unavailable rclone must fail noninteractively. Linux automatic keystore retrieval is unsupported; secure operator-managed environment injection remains available. See [sync setup](docs/SYNC_README.md). |
| Verification confinement | **Moot since 2026-10-18:** the verification executor was removed (nineteenth amendment); kept as the closure record. Accept host-readable files and detached macOS descendants as documented limits; use trusted worktrees. Windows verification remains refused. No native isolation parity or hostile multi-tenant execution claim. Mirror preparation's cooperative time/disk limitation was dispositioned in #1557. |
| MSSQL read-only behavior | **Moot since 2026-10-18:** the SQL connector was removed (nineteenth amendment); kept as the closure record. Least-privilege DB roles are mandatory. ODBC access-mode hints and SQL screening are defense in depth; no deployed MSSQL enforcement evidence is claimed. Native integration validation is follow-up before expanding deployment claims. |
| Windows TLS private keys | [#1635](https://github.com/cgfixit/CyClaw/pull/1635) applies an owner-only protected DACL to temporary outputs before writing secret bytes; fail if restriction fails. Native Windows CI must validate the descriptor before merge. Administrator/backup privileges and pre-existing copies are outside this per-file control. |
| Cookie transmission to other ports | Accepted browser limitation: cookies cannot be port-scoped. Use a dedicated hostname and TLS when other local services are untrusted. Origin-bound tokens do not prevent theft and replay. |
| `key_configured` / 401 setup-state disclosure | Accepted low-impact configuration-state disclosure for the single-operator loopback service; no key value is disclosed. Revisit for remote or multi-tenant deployments. |
| `GET /auth/whoami` CSRF rotation | Accepted session-local behavior; clients must use the latest returned token. Multi-tab token ergonomics are optional research, not a bypass of CSRF checks. |
| CSP `style-src 'unsafe-inline'` | Accepted styling compatibility; `script-src 'self'`, output escaping and other headers remain required. A style nonce/hash migration is optional hardening. |
| Chroma and scanner acceptances | Existing time-bounded dependency register above remains authoritative; [#1255](https://github.com/cgfixit/CyClaw/issues/1255) owns the Chroma replacement/retention decision. #1556's DevSkim and scanner work is already closed. Do not renew advisory dates without a new review. |

Original F1–F14 mitigations and the remaining low-severity fixes landed in the
preceding linked PRs: shared secret policy and redaction, Unicode/SQL guards,
proxy/cross-site checks, bounded auth/graph pools, current-password verification,
external attempt budgets, private audit logs and HMAC fingerprints, COOP/no-store,
nonblocking protected filesystem reads, corpus size caps, scheduled OpenTweet
screening, private curl headers and temporary launcher logs. These controls retain
their documented limits: pattern screening is heuristic; attempt ceilings do not
measure dollar spend; operator configuration and code review remain trust inputs.
Request bodies are counted while streaming, including absent/false Content-Length.

Optional follow-up research: idle/reboot keystore availability under real
service identities, CSP styling migration, and browser multi-tab CSRF
ergonomics. (Host-read isolation, a Windows verification sandbox and MSSQL role
verification left this list when the executor and SQL connector were removed.) A live-provider transfer or installed-service
reboot test is not implied by disposable local-config or hosted CI evidence.
