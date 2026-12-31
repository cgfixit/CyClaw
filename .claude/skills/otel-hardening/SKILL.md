---
name: otel-hardening
description: >
  Statically re-verify CyClaw's telemetry-kill contract: the canonical env
  maps in utils/telemetry_kill.py, ONNX Runtime suppression, and
  process-boundary delivery (Docker, launchers, scheduled jobs) via an
  independent oracle and a category-1-5 egress classification of every
  dependency/executable/connector/launcher, then a vendor-doc drift sweep.
  Use when asked to audit/harden telemetry, check for phone-home leaks,
  after bumping a telemetry vendor pin, or when adding or removing a
  dependency, spawned binary, or launcher. Not for network policy, the
  sanitizer, or dependency pins -- see invariant-guard, injection-redteam,
  dep-guard.
---

# otel-hardening

Re-verify CyClaw's telemetry-kill contract: static half first (deterministic,
offline), live vendor half second (network; propose-then-apply).

**The contract, stated precisely (issue #1135).** CyClaw disables unsolicited
secondary telemetry and analytics before every supported process or
telemetry-capable dependency initializes. Intentional, policy-gated feature
traffic — triple-gated cloud models, Telegram, OpenTweet, rclone/Dropbox,
databases, the one-time embedding bootstrap — is documented separately
(SECURITY.md egress classification) and is never mislabeled or blocked as
telemetry. **No environment variable here is a general network kill switch**:
these values silence vendor telemetry readers; they do not close sockets.

## Where the contract lives

| Piece | File | What |
|---|---|---|
| Canonical maps | `utils/telemetry_kill.py` | `TELEMETRY_KILL` (21) + `UPDATE_CHECK_OPT_OUT` (4, ancillary — never counted as telemetry) + `SCRUBBED_ENV_KEYS` (5 tracing credentials/destinations + `OTEL_CONFIG_FILE`/`OTEL_EXPERIMENTAL_CONFIG_FILE`, removed outright because declarative OTel config outranks the SDK-disable values). `CONTRACT_DIGEST` pins the SHA-256 of all three; `verify_telemetry_contract()` runs at `gate.py` import and refuses to boot on a mismatch (issue #1255) |
| Pure child builder | same | `build_telemetry_safe_env(base)` — copy, overlay, scrub; shares the `_enforce` core with `apply_telemetry_kill()` so parent/child cannot drift; `scheduler_env_overlay()` for generated jobs; `python -m utils.telemetry_kill --export {shell,powershell}` for launchers |
| ONNX API half | `utils/onnx_telemetry.py` | `suppress_onnx_telemetry()` — getattr-guarded, idempotent, absent-safe; called at `retrieval/vector_store.py` (both chromadb client sites) and `guardrails/integration.py` (`force_import=True` before `LLMRails`) |
| Conditional HF pair | `retrieval/embeddings.py` | `HF_HUB_OFFLINE`/`TRANSFORMERS_OFFLINE` only once the model is confirmed cached — never unconditional |
| Delivery surfaces | Dockerfile + docker-compose, `macos/invoke-cyclaw.sh`, `powershell/Invoke-CyClaw.ps1` + `Install-CyClaw.ps1` shim, all plist/task/cron generators, gh spawn sites, `sync/cli.py` | canonical env exists BEFORE the interpreter/tool starts |
| Independent oracle + inventory | `.claude/skills/otel-hardening/check_otel.py` | the second copy of every name→value pair, and the category 1–5 classification of every component |
| Reference doc | `docs/security-philosophy/cyclaw_telemetry_kill.env` | `export KEY=value`, three sections (unconditional / ancillary / conditional), checker- and pytest-enforced |

## Steps

1. **Static contract check** (offline, no side effects — the checker AST-parses
   and never imports the production module):

   ```bash
   python3 .claude/skills/otel-hardening/check_otel.py --strict --as-of $(date +%F)
   ```

   T1 shapes · T2 exact value oracle (telemetry + update-check; missing /
   extra / mismatched all FAIL) · T3 scrub oracle · T4 staleness (code stamps
   + per-inventory-row `reviewed` dates, 120d window; `--as-of` makes it
   deterministic for tests) · T5 vendor pin drift (pyproject + constraints;
   includes langsmith) · T6 installed-transitive info · T7 conditional HF
   wiring · T8 reference-.env format+values · T9 helper wiring (`_enforce`
   shared core) · T10 Docker delivery · T11 launcher delivery · T12
   programmatic-bypass sweep + child-env builders still route through the
   canonical helpers · T13 classification inventory (schema + every declared
   component resolves to a category; unclassified ⇒ WARN, FAIL under
   `--strict`; unbounded telemetry-capable transitives are standing INFO
   findings) · T14 ONNX seams.

2. **Mutation self-test** — a checker that cannot fail proves nothing:

   ```bash
   bash .claude/skills/otel-hardening/verify.sh
   ```

   The scenarios cover every rule that can fail or warn (T1–T5, T7–T14; T6 is
   info-only) with a mutation that must flip it, and each mutation asserts it
   actually changed the file (two historical silent-no-op sed bugs are why).
   T9's scenario rewrites `apply_telemetry_kill` to bypass `_enforce` while
   still setting every telemetry pair, so only the wiring check can catch it.

3. **Live vendor sweep** (network) — for each category-1 row in
   `check_otel.py`'s `INVENTORY` whose `reviewed` date is old, or whose pin
   drifted (T5), re-read the official source URL recorded on the row and
   confirm the control still exists with the same name, value semantics, and
   enforcement timing. Current per-vendor questions:

   | Vendor | Re-verify |
   |---|---|
   | chromadb (**pinned 1.5.9**) | The `CHROMA_OTEL_*` names are this version's legacy surface and `otel_init()` early-returns on granularity `none`. Current Chroma docs use different names — record by version; do NOT blindly replace the legacy names while the pin stays 1.5.9. `Settings(anonymized_telemetry=False)` still governs only the PostHog path. |
   | langsmith/langchain | 4-name precedence (`get_env_var` lru_cache latch) unchanged? Upload-without-API-key still only warns? `LANGSMITH_RUNS_ENDPOINTS` still a fan-out destination? |
   | onnxruntime | `ORT_DISABLE_TELEMETRY` still the documented pre-init env control (Privacy.md)? `disable_telemetry_events()` still the API? Any new event class before init that the env var misses? |
   | huggingface_hub (**pinned 2.8.0**, direct) | `HF_HUB_DISABLE_TELEMETRY` OR `DISABLE_TELEMETRY` OR `DO_NOT_TRACK` still computed in `constants.py`? (Re-read in the installed 2.8.0 on 2026-12-31: yes. The same flag now also silences `hf_xet` transfer reports.) |
   | nemoguardrails | `NEMO_GUARDRAILS_NO_USAGE_STATS` / `DO_NOT_TRACK` still honored (0.25.0: `telemetry.py`)? Sink still `events.telemetry.data.nvidia.com`? |
   | gh / PowerShell | `GH_TELEMETRY` value set unchanged? `POWERSHELL_TELEMETRY_OPTOUT` still read once at startup? |

4. **Close a real gap** (additive, low-risk only): update BOTH copies of the
   contract — `utils/telemetry_kill.py` AND `check_otel.py`'s oracles — plus
   the reference `.env`, `tests/test_telemetry_kill.py`'s independent
   `_EXPECTED_*` literals (including `_EXPECTED_CONTRACT_DIGEST`),
   Dockerfile/compose, and the inventory row (`reviewed` date, evidence) in
   the SAME commit. Any map change also needs `CONTRACT_DIGEST` recomputed
   (`python -c "from utils.telemetry_kill import contract_digest; print(contract_digest())"`),
   or the gateway refuses to boot. Add a verify.sh mutation for any new rule.
   Then re-run steps 1–2 and
   `GROK_API_KEY=dummy pytest tests/test_telemetry_kill.py tests/test_telemetry_env_delivery.py tests/test_onnx_telemetry.py tests/test_reference_env.py -q`.

5. **Classify anything new; retire anything gone.** A new dependency,
   provider, executable, connector, scheduled job, or process launcher gets
   an `INVENTORY` row (or an alias to one) with exactly one category. T13
   discovers Python dependencies from the four manifests on its own, but an
   external binary is only swept if it is named in
   `KNOWN_EXTERNAL_COMPONENTS` — so a new `subprocess` spawn site must add
   its binary there AND alias it (the 2026-09-28 sweep found nine spawned
   binaries — `launchctl`, `crontab`, `schtasks`, `cmd.exe`, `unshare`,
   `sandbox-exec`, `xdg-open`/`open`/`explorer` — that had never been listed;
   the 2026-10-13 re-sweep found `security`, the macOS Keychain CLI that
   `sync/scheduled.py` began spawning in PR #1632 two weeks after that sweep —
   a grep for literal first-argv strings misses a site like it, so sweep with
   an AST walk over every `subprocess.*` call and resolve each non-literal
   first element by hand — and then sweep the non-Python launch surfaces the
   AST cannot see: the maintained `macos/*.sh`, `scripts/*.sh`,
   `powershell/*.ps1`, the Dockerfile/compose command lines and the
   `.claude/skills/*/driver.sh` helpers, grepping each for executed binaries.
   `brew`, two of the three `uv` sites and the Keychain scripts' `security`
   live only there). Every fixed binary in `KNOWN_EXTERNAL_COMPONENTS` also
   needs a `FIXED_LAUNCHER_SITES` row naming its file and a source marker
   that exists only while that file still launches it: the invocation line
   itself (the argv literal or the shell command), never only a default
   parameter, a `shutil.which()` lookup or an env override, all of which
   outlive the call (a shell or PowerShell file is a fine site: the marker
   is a text match); a service CyClaw fronts but never spawns goes in
   `FRONTED_SERVICES` with the reason, and "never spawned" has to survive
   the shell sweep too (`ollama serve` in the setup script took it out of
   that table). A shell site that runs a telemetry-capable binary must
   also eval the canonical `--export shell` block first, as
   `invoke-cyclaw.sh` and `setup-from-clone.sh` do; pin that eval line as
   one of the site's markers.
   T13 warns when a marker disappears and fails when a known binary has no
   site row at all, so a retired binary can no longer stay "classified".
   Python dependencies are read from `project.dependencies`, every
   `optional-dependencies` group, AND `[build-system].requires` (the build
   backend is an install surface too; it was skipped until PR #1502). A spawn
   site whose executable is chosen at run time (the pre-action hook's
   `command` engine, the secret-injecting exec wrappers
   `cyclaw-keychain-env.sh` and `CyClaw-CredMan-Env.ps1` that run whatever
   follows their `--`) cannot be
   named by a static sweep: it goes in `DYNAMIC_LAUNCHER_SITES` with the
   source marker that proves it spawns (the `exec "$@"` / `& $exe @exeArgs`
   line, not the usage text), and its row describes the surface and who
   supplies the argv, never a binary. The reverse holds too: when a pin or spawn
   site is removed, delete its site row, alias and inventory row (the `uv`
   precedent — T13 now warns when a fixed or dynamic site loses its marker;
   and when the binary comes back, as `uv` did in PR #1572, the rows come
   back with it), and keep each row's `versions` text
   in step with the pins so T13's "classified" never means "classified
   against a version nobody ships". Categories:
   **Boundary (owner decision, PR #1637):** agent tooling under `.claude/`
   is out of the inventory. The session hooks, the skills' verify and
   bootstrap helpers and the `babysit-github-pr` gh wrappers run on the
   agent's machine or sandbox, outside the gateway's process tree; their
   gh/git calls are not findings and get no rows. The two exceptions are
   the sandbox surfaces that exercise the gateway itself, listed in
   `SWEPT_AGENT_SURFACES` (`cyclaw-gotchas/driver.sh` and
   `CyClaw-Sandbox/`); T13 fails a `.claude/` site row outside them.
   A row's `url` is its evidence source: an `https://` vendor page, or a
   repo-relative path that must exist (T13 fails the schema otherwise).
   Every site row path and every repo-relative `url` must be a clean
   relative path (no leading `/`, no `.`/`..` component, no doubled
   separator) that resolves inside the repository; T13 fails the row
   before the boundary prefix test or any marker read trusts it, so
   `.claude/skills/CyClaw-Sandbox/../../hooks/x` cannot smuggle a hook in.
   A pip call site is classified `pip-install` and its row says per site
   whether the calling shell exported the canonical block first (the two
   operator installers do, immediately before their pip calls) or runs pip
   ambient (the Dockerfile build stage, the sandbox and venv driver).
   The shell sweep is token-level, not name-level: take the first word of
   every command position (after `if`, `!`, `command -v`, `|`, `&&`, `$(`
   and leading `VAR=value` assignments) in every in-boundary `.sh`, the
   Dockerfile's `RUN` lines and the compose file, drop shell builtins,
   coreutils and the file's own functions, and classify what is left.
   `expect`, `osascript`, `pbcopy`, `lsof`, `sw_vers`, `secret-tool` and the
   Dockerfile's `apt-get` / `useradd` were all missed by name-level greps
   until PR #1637's eleventh round. A binary whose *path* an environment
   variable overrides (`UV_BIN`, `COMSPEC`, `CYCLAW_SECRET_TOOL`) is still a
   fixed component: the operator picks where the same program lives, not
   which program runs (owner decision on `UV_BIN`, PR #1637). Only a site
   that execs a caller-supplied *command* is dynamic. When one binary's
   calls differ in kind (gh's telemetry versus its `auth` / `pr` traffic,
   git's local subcommands versus clone/pull/push), each kind gets its own
   row and component, sited on the same files.
   One binary can need two rows when its calls differ in kind: `ollama
   serve` is the category-4 daemon, `ollama pull` is category-3 registry
   egress, so the pull is its own `ollama-pull` component and site.
   1 unsolicited telemetry with an official control (control pairs must exist
   in the oracles — never invent one) · 2 ancillary update/version-check
   egress · 3 intentional policy-gated functional egress (controls stay
   empty) · 4 local-only observability/storage · 5 absent/no mechanism found
   (evidence + date for the negative finding). Categories 3–5 never get
   controls invented for them.
   Worked example: `agentic/netconnect/` (passive LAN inventory, 2026-08) is
   category 4 — stdlib-only, so T13's dependency discovery never sees it; a
   first-party connector like this needs its row added by hand.

## Guardrails

- `utils/telemetry_kill.py` stays **stdlib-only** — never import onnxruntime
  (or anything heavy) there; the API half lives in `utils/onnx_telemetry.py`
  at the seams. Its `_TELEMETRY_KILL =` anchor in `gate.py` and the G1
  ordering are `invariant-guard`'s to check (CLAUDE.md §3), and the kill
  module never imports an out-of-band package (I6).
- **I3 and the egress classification**: category-3 traffic (cloud fallbacks,
  channels, sync) is gated by CyClaw policy — never "fix" it with the kill
  map, and never weaken a gate to make a kill var simpler.
- The checker must keep **zero side effects**: AST-parse, never import the
  production module; no network in the static half or any test.

## Gotchas

- **`ORT_TELEMETRY_OPT_OUT` is an inert legacy marker** — read by nothing,
  kept only for reference-.env parity. Tests and the checker must never count
  it as ONNX protection; the real pair is `ORT_DISABLE_TELEMETRY` (pre-init
  env, effective for the non-Windows 1DS path since v1.29.0) + the runtime
  API. **Windows caveat**: ETW telemetry is collected only by an external
  trace session, the API cannot undo an init-time event, and absolute
  suppression needs a `--no_telemetry` private build — never claim it.
- **pwsh reads `POWERSHELL_TELEMETRY_OPTOUT` once, at its own startup.** The
  parent must carry it first — that is why the cmd shim and the generated
  task `.cmd`s set it before the `powershell` line; setting it inside a
  running host silences nothing already sent.
- **`HF_HUB_OFFLINE`/`TRANSFORMERS_OFFLINE` stay conditional.** Unconditional
  breaks first-run bootstrap (huggingface_hub latches at import; the real
  in-process gate is `local_files_only`). Do not "complete" the dict.
- **Do not add speculative vendor variables.** Undocumented names are the
  advertise-false-protection anti-pattern; every control needs an official
  source URL on its inventory row.
- **Numbat / Telegram / OpenTweet / rclone never enter the kill map.** Numbat
  is local NDJSON (disable via `numbat.enabled: false`; every event carries
  hostname/username/uid — a second sensitive LOCAL log); the channels are
  first-party httpx feature traffic with no vendor-SDK telemetry key to set.
- **cmd.exe cannot express an empty env var**: `set "NAME="` deletes it. The
  two blank `CHROMA_OTEL_*` values ride generated `.cmd`s as deliberate
  deletion directives (see `utils/win_schtasks.py`); do not "fix" by skipping
  them.
- **`NO_PROXY="*"` bypasses proxies — it does not fail-close networking.**
  The child-environment allowlist (`utils/child_environment.py`) limits
  inheritance and is not isolation (its own docstring), and that allowlist
  is exactly why the canonical overlay must be re-applied there
  (`build_telemetry_safe_env`), or children run telemetry-live.
- **verify-skills CI is `continue-on-error`** — a red check_otel/verify.sh leg
  does not block a merge; the blocking skill jobs are `invariant-guard`,
  `doc-sync` and `dotenv-guard`. Treat a red leg as real work anyway.
- The `--export` eval in the launchers is positioned AFTER the `.env`
  sourcing on purpose: canonical values must overwrite a hostile dotenv, the
  same overwrite semantics `apply_telemetry_kill()` has in-process.
