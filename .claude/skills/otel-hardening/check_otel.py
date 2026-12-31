#!/usr/bin/env python3
"""check_otel.py - static validation of CyClaw's telemetry-kill contract.

Usage:
    python3 .claude/skills/otel-hardening/check_otel.py [--repo-root PATH]
                                                        [--strict] [--json]
                                                        [--as-of YYYY-MM-DD]

CyClaw's security contract (issue #1135): unsolicited secondary telemetry and
analytics are disabled before every supported process or telemetry-capable
dependency initializes; intentional policy-gated feature traffic is documented
separately and never mislabeled as telemetry; and no environment variable is
sold as a general network kill switch. The runtime half of that contract is
utils/telemetry_kill.py (canonical maps + build_telemetry_safe_env) plus the
process-boundary delivery surfaces (Docker ENV, launchers, generated
plists/tasks/cron). This checker proves the STATIC half:

  * the production constants still carry EXACTLY the expected name -> value
    pairs (an INDEPENDENT oracle below -- never derived from the production
    module, so deleting or reversing a production value fails here);
  * the scrubbed credential/config names are still all removed;
  * the reference .env, the Docker surfaces, and the launchers still deliver
    the same values;
  * no code path programmatically re-enables what the env pins off;
  * every dependency, provider, executable, connector, scheduled job, and
    process launcher carries an explicit egress classification (category 1-5
    below), so a NEW component cannot land unclassified.

It cannot prove a vendor did not change its telemetry contract in a newer
release -- pin drift and stale review dates surface as WARN, which is the
prompt to re-run the live vendor-doc half (SKILL.md Step 2).

Zero third-party imports (tomllib is stdlib on 3.12) and it NEVER imports
utils.telemetry_kill (AST-parse only), so running it has zero os.environ side
effects and works in a fresh clone before any pip install.

Severity:
    FAIL  a kill-switch invariant actually broke (exit 2).
    WARN  re-verification due (pin drift, stale review date, unclassified
          component, unbounded telemetry-capable transitive) -- exit 0;
          --strict escalates every WARN to a failure.
    INFO  advisory; never affects the exit code.

Exit codes (repo convention):
    0  contract holds (warnings may be present without --strict)
    2  a FAIL check tripped (or a WARN under --strict)
    3  env/config error (a required file missing or unparseable)
"""
from __future__ import annotations

import argparse
import ast
import json
import posixpath
import re
import sys
from datetime import date
from importlib import metadata
from pathlib import Path

# ---------------------------------------------------------------------------
# INDEPENDENT ORACLES -- the second copy of the contract. Never import or
# derive these from utils/telemetry_kill.py: the whole point is that a hostile
# or careless edit to the production constants (delete a key, flip
# OTEL_SDK_DISABLED to "false", change exporter "none" -> "otlp", "1" -> "0")
# disagrees with THIS copy and fails T2/T3. Update both sides in the same
# commit for a deliberate change, exactly like dep-guard's baselines.
# ---------------------------------------------------------------------------

EXPECTED_TELEMETRY_KILL: dict[str, str] = {
    "LANGSMITH_TRACING_V2": "false",
    "LANGCHAIN_TRACING_V2": "false",
    "LANGSMITH_TRACING": "false",
    "LANGCHAIN_TRACING": "false",
    "LANGSMITH_OTEL_ENABLED": "false",
    "LANGGRAPH_CLI_NO_ANALYTICS": "1",
    "NEMO_GUARDRAILS_NO_USAGE_STATS": "1",
    "ANONYMIZED_TELEMETRY": "False",
    "HF_HUB_DISABLE_TELEMETRY": "1",
    "DO_NOT_TRACK": "1",
    "ORT_DISABLE_TELEMETRY": "1",
    "ORT_TELEMETRY_OPT_OUT": "1",
    "GH_TELEMETRY": "false",
    "POWERSHELL_TELEMETRY_OPTOUT": "1",
    "CHROMA_OTEL_GRANULARITY": "none",
    "CHROMA_OTEL_COLLECTION_ENDPOINT": "",
    "CHROMA_OTEL_SERVICE_NAME": "",
    "OTEL_SDK_DISABLED": "true",
    "OTEL_TRACES_EXPORTER": "none",
    "OTEL_METRICS_EXPORTER": "none",
    "OTEL_LOGS_EXPORTER": "none",
}

EXPECTED_UPDATE_CHECK: dict[str, str] = {
    "GH_NO_UPDATE_NOTIFIER": "1",
    "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1",
    "POWERSHELL_UPDATECHECK": "Off",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
}

# Names REMOVED from the environment outright (popped, never blanked):
# five tracing credentials/destinations + the two declarative-OTel config
# pointers, whose presence outranks the OTEL_SDK_DISABLED/exporter values.
EXPECTED_SCRUBBED: frozenset[str] = frozenset({
    "LANGCHAIN_API_KEY", "LANGSMITH_API_KEY", "LANGCHAIN_ENDPOINT",
    "LANGSMITH_ENDPOINT", "LANGSMITH_RUNS_ENDPOINTS",
    "OTEL_CONFIG_FILE", "OTEL_EXPERIMENTAL_CONFIG_FILE",
})

# Present in the kill dict for reference-.env parity but READ BY NOTHING --
# never count these toward vendor coverage. (ORT's real controls are
# ORT_DISABLE_TELEMETRY + the runtime API in utils/onnx_telemetry.py.)
INERT_LEGACY_MARKERS: frozenset[str] = frozenset({"ORT_TELEMETRY_OPT_OUT"})

# Documented in cyclaw_telemetry_kill.env but deliberately NOT applied by
# Python, for two different reasons that must not be conflated:
#   conditional -- CyClaw sets these itself, only after confirming the
#   embedding model is already cached (retrieval/embeddings.py).
#   shell-only -- they govern programs CyClaw never launches (brew, the hf
#   CLI); an unread key in the Python dict advertises protection the process
#   cannot deliver (the ORT_TELEMETRY_OPT_OUT lesson).
CONDITIONAL_OFFLINE_PAIR: frozenset[str] = frozenset({"HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"})
SHELL_ONLY_ENV_KEYS: frozenset[str] = frozenset({"HOMEBREW_NO_ANALYTICS", "HF_HUB_DISABLE_UPDATE_CHECK"})

# Vendor pins whose telemetry surface the maps target, and the version last
# verified against that vendor's actual source (not just docs). A drifted pin
# WARNs: not a proven leak, but the prompt to re-run the live-search half.
LAST_VERIFIED_VENDOR_PINS = {
    # 2026-10-23 bump (redo of #1717) re-verified against the downloaded
    # wheels, diffed old -> new: langchain-core 1.6.3 -> 1.6.12 and langgraph
    # 1.2.11 -> 1.2.15 still have zero telemetry|analytics|usage_stat|posthog|
    # segment.io|mixpanel hits; nemoguardrails 0.24.1 telemetry.py:372-374
    # still honors NEMO_GUARDRAILS_NO_USAGE_STATS and DO_NOT_TRACK; langsmith
    # 0.14.11 tracing_is_enabled() keeps the TRACING_V2 > TRACING precedence
    # (utils.py:139) and OTEL_ENABLED (client.py:300), with only new opt-in
    # sandbox/agent env names; onnxruntime 1.31.0 still exports
    # disable_telemetry_events (__init__.py:54) and ORT_DISABLE_TELEMETRY.
    "chromadb": "1.5.9",
    # 1.3.14 -> 1.4.2 / langchain-core 1.5.0 -> 1.6.3 / langgraph 1.2.9 -> 1.2.11
    # re-verified 2026-09-21 against the installed sources, not just docs: a
    # recursive grep of langchain/, langchain_core/, and langgraph/ for
    # telemetry|analytics|usage_stat|posthog|segment.io|mixpanel turns up
    # zero real hits (the one langchain match is a docstring table row in
    # agents/middleware/pii.py labeling a PII-redaction *output mode* as
    # useful "for Analytics, debugging" -- not a telemetry call). langgraph's
    # own package carries no telemetry mechanism, matching the pre-existing
    # "langgraph-cli analytics" inventory row's own note.
    # langchain itself left the manifests with the agentic-deepagents extra
    # (October 2026); langchain-core, a base dependency, is what stays.
    # 2026-12-27, wheels diffed old -> new: langchain-core 1.6.12 -> 1.7.6 and
    # langgraph 1.2.15 -> 1.2.22 still have zero hits for the same terms; the
    # tracing env names are unchanged, and the one new env read is
    # LANGGRAPH_DEFAULT_RECURSION_LIMIT.
    # 2026-12-27 bump of #1893, installed old and new diffed: langchain-core 1.9.5 and
    # langgraph 1.3.5 add no telemetry; langsmith 0.18.0 keeps the tracing precedence;
    # nemoguardrails 0.25.0 adds a server metrics exporter that is off unless its own
    # NEMO_GUARDRAILS_SERVER_METRICS_* names are set; huggingface-hub 2.8.0 also turns
    # hf-xet telemetry off under the same opt-outs.
    "langchain-core": "1.9.5",
    "langgraph": "1.3.5",
    # 0.23.0 -> 0.24.0 re-verified 2026-08-27 against the installed 0.24.0
    # source: nemoguardrails/telemetry.py:372-374 still honors
    # NEMO_GUARDRAILS_NO_USAGE_STATS and DO_NOT_TRACK (1/true); the usage
    # stats sink is https://events.telemetry.data.nvidia.com/v1.1/events/json.
    "nemoguardrails": "0.25.0",
    # 6.0.1 -> 6.1.0 re-verified 2026-09-21 against the installed 6.1.0
    # source, not just the docs: zero matches for telemetry/analytics/
    # usage_stats/posthog/segment/mixpanel, and every hardcoded non-hub URL
    # is still an academic citation in a docstring (loss-function papers) or
    # https://hf.co/ (the hub's own short domain, already covered below).
    # The one new thing since 6.0.1: base/trainer.py:298-303 gained a
    # `os.environ.setdefault("TRACKIO_PROJECT", ...)` alongside the
    # pre-existing WANDB_PROJECT default, but both sit behind
    # `any(isinstance(callback, {Wandb,Trackio}Callback) ...)` guards on the
    # HF Trainer's own callback list -- same inert shape as the codecarbon
    # finding below: CyClaw never imports SentenceTransformerTrainer (only
    # SentenceTransformer(...).encode() for inference), and neither wandb nor
    # trackio is a CyClaw dependency, so the isinstance check can never match.
    # LOCAL_RANK and the CODECARBON_LOG_LEVEL guard are otherwise unchanged.
    # Category 5 therefore still holds -- all hub traffic flows through
    # huggingface-hub, which carries its own category-1 and category-3 rows.
    # 6.1.0 -> 6.2.0, 2026-12-27, wheels diffed: telemetry and offline names unchanged.
    "sentence-transformers": "6.3.0",
    # Not a pyproject direct pin -- lives in constraints.txt (a runtime
    # transitive of langchain-core). Tracked here because the whole 4-name LANGSMITH_/LANGCHAIN_
    # tracing block defends against exactly this package; verified 2026-08-15
    # (precedence in utils.py:141/get_env_var), re-confirmed 2026-08-27, and
    # re-verified again 0.10.15 -> 0.13.0 (2026-09-21) against the installed
    # 0.13.0 source: the flat env-var check moved into a generic
    # get_env_var(name, namespaces=("LANGSMITH","LANGCHAIN")) helper
    # (utils.py, now a functools.lru_cache'd function rather than an inline
    # check), but tracing_is_enabled() still resolves the exact same
    # LANGSMITH_TRACING_V2 > LANGCHAIN_TRACING_V2 > LANGSMITH_TRACING >
    # LANGCHAIN_TRACING precedence CyClaw's kill map forces to "false". 0.13.0
    # also adds a new LANGSMITH_TRACING_MODE env var (client.py
    # _resolve_tracing_mode) that only chooses between the langsmith-native
    # and OTEL *backends* for a trace -- CyClaw never sets it, so it falls
    # through to the legacy LANGSMITH_OTEL_ENABLED check (still honored via
    # the same get_env_var helper), and moot either way since tracing itself
    # stays off. All 5 scrubbed credential/destination names are untouched.
    "langsmith": "0.18.0",
    # Direct pyproject pin since 2026-08-02 (retrieval/embeddings.py imports
    # it). 1.26.0 -> 1.32.0 re-verified 2026-09-28 against the v1.32.0 tag's
    # src/huggingface_hub/constants.py (the GitHub source, not an installed
    # package): HF_HUB_DISABLE_TELEMETRY is still
    #   _is_true(HF_HUB_DISABLE_TELEMETRY) or _is_true(DISABLE_TELEMETRY)
    #   or _is_true(DO_NOT_TRACK)
    # and HF_HUB_OFFLINE is still HF_HUB_OFFLINE-or-TRANSFORMERS_OFFLINE, so
    # both the category-1 ping control and the conditional offline pair keep
    # their names and value semantics. HF_HUB_DISABLE_UPDATE_CHECK (shell-only
    # here) is likewise unchanged.
    # 1.32.0 -> 2.4.0, 2026-12-27, wheels diffed: the same names, and importing it
    # under the kill map still reports HF_HUB_DISABLE_TELEMETRY true.
    "huggingface-hub": "2.8.0",
    # Direct pyproject pin (floor for the ORT_DISABLE_TELEMETRY env control,
    # see the pyproject comment). 1.30.0 verified 2026-09-11 on the bump from
    # 1.29.0: disable_telemetry_events() still callable. Listed here so the
    # next bump WARNs instead of silently trusting a getattr-guarded API.
    "onnxruntime": "1.32.0",
}

# Vendors whose INSTALLED version is worth printing for the live-search step.
# huggingface_hub and onnxruntime are direct pyproject pins now (T5 tracks
# their drift); opentelemetry-sdk, fastembed and transformers are still
# transitive-only. Best-effort INFO context; a fresh clone legitimately has
# none installed.
TRANSITIVE_VENDORS_TO_REPORT = ("huggingface_hub", "onnxruntime", "opentelemetry-sdk", "fastembed", "transformers")

# Telemetry-capable dependencies whose version bound is checked per install
# surface. fastembed and transformers arrive with NO bound anywhere in the
# manifests -- a standing INFO finding (issue #1135): an unbounded vendor can
# change its telemetry contract under CyClaw silently. onnxruntime is bounded
# on the pip and wheel surfaces since its direct pin landed; it stays in this
# tuple because its entry is what drives the per-surface ORT floor check.
UNBOUNDED_TELEMETRY_CAPABLE = ("onnxruntime", "fastembed", "transformers")

# ORT_DISABLE_TELEMETRY only governs onnxruntime's non-Windows 1DS path from
# this release onward (v1.29.0, PRs #27379/#29872). A resolve below it leaves
# the env half of the ONNX control inert on macOS and Linux, so a bound that
# merely exists is not enough -- it has to clear this floor.
ORT_TELEMETRY_ENV_FLOOR = (1, 29, 0)

STALE_AFTER_DAYS = 120

_VERIFIED_DATE_RE = re.compile(r"[Vv]erified\s+(\d{4}-\d{2}-\d{2})")

# ---------------------------------------------------------------------------
# Egress classification inventory (issue #1135 workstream 5). Every component
# that can touch a network -- dependency, provider, executable, connector,
# scheduled job, launcher -- carries exactly one category:
#   1  unsolicited telemetry/analytics WITH an official control (the control
#      pairs must exist in the oracles above -- never invent one);
#   2  ancillary update/version-check egress (NOT telemetry);
#   3  intentional, policy-gated functional egress (controls stay EMPTY here:
#      the gate is CyClaw policy, not an env var, and listing one would
#      mislabel feature traffic as telemetry);
#   4  local-only observability/storage (no network sink);
#   5  absent / no mechanism found (controls stay EMPTY; evidence records the
#      negative finding and its date).
# `reviewed` is the date the evidence was last checked; T4 flags stale rows.
# ---------------------------------------------------------------------------

INVENTORY: tuple[dict[str, object], ...] = (
    {
        "name": "chromadb", "category": 1,
        "controls": {"ANONYMIZED_TELEMETRY": "False", "CHROMA_OTEL_GRANULARITY": "none",
                     "CHROMA_OTEL_COLLECTION_ENDPOINT": "", "CHROMA_OTEL_SERVICE_NAME": ""},
        "url": "https://docs.trychroma.com/docs/overview/telemetry",
        "versions": "==1.5.9 (pinned; the CHROMA_OTEL_* names are this version's "
                    "legacy surface -- current Chroma docs use different names; record by version)",
        "enforcement": "env before import (PostHog + OTel latch at import/construction); "
                       "Settings(anonymized_telemetry=False) hardcoded at both PersistentClient sites",
        "scope": "gate / mcp / indexer / clear_cache via retrieval/vector_store.py chokepoint",
        "reviewed": "2026-10-13",
        "evidence": "otel_init() early-return on granularity none confirmed in installed 1.5.9 "
                    "(telemetry/opentelemetry/__init__.py); OTEL_SDK_DISABLED is the outer layer. "
                    "Re-read at the 1.5.9 tag 2026-10-13: Settings is a pydantic-settings BaseSettings with "
                    "no env_prefix (field name == env name, case-insensitive) and env_file='.env' -- "
                    "os.environ outranks the dotenv, so the pre-import overlay still wins; names unchanged",
    },
    {
        "name": "langchain/langsmith tracing", "category": 1,
        "controls": {"LANGSMITH_TRACING_V2": "false", "LANGCHAIN_TRACING_V2": "false",
                     "LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING": "false",
                     "LANGSMITH_OTEL_ENABLED": "false"},
        "url": "https://docs.smith.langchain.com/observability/how_to_guides/trace_with_langchain",
        "versions": "langchain-core==1.9.5, langgraph==1.3.5, langsmith==0.18.0",
        "enforcement": "env before import (get_env_var lru_cache latches); 5 credential/destination "
                       "names popped; upload attempted even with no API key, so the pop alone is not enough",
        "scope": "every graph invocation",
        "reviewed": "2026-10-23",
        "evidence": "precedence LANGSMITH_TRACING_V2 > LANGCHAIN_TRACING_V2 > LANGSMITH_TRACING > "
                    "LANGCHAIN_TRACING re-confirmed in installed langsmith 0.13.0 (tracing_is_enabled() "
                    "-> get_env_var(\"TRACING_V2\", default=get_env_var(\"TRACING\")) in utils.py, refactored "
                    "from the old flat check but identical env-var precedence); langchain/langchain-core/"
                    "langgraph carry no telemetry of their own (see LAST_VERIFIED_VENDOR_PINS comment). "
                    "2026-10-13 re-read of installed 0.13.0: the newer LANGSMITH_TRACING_MODE / legacy "
                    "OTEL_ENABLED / OTEL_ONLY names (client.py _resolve_tracing_mode) only pick a destination "
                    "for runs that tracing_is_enabled() already admits (run_helpers.py and "
                    "langchain_core/tracers/context.py gate on it first), so no new kill pair is owed; "
                    "LANGSMITH_RUNS_ENDPOINTS is now parsed as write replicas in run_trees.py -- still a "
                    "fan-out destination, still scrubbed. 2026-10-23 re-read of the pinned langsmith "
                    "0.14.11 and langchain-core 1.6.12 wheels after #1744: the same precedence and "
                    "lru_cache latch, the same _resolve_tracing_mode names, both tracing_is_enabled() "
                    "gates, and the RUNS_ENDPOINTS write-replica parse, all unchanged",
    },
    {
        "name": "langgraph-cli analytics", "category": 1,
        "controls": {"LANGGRAPH_CLI_NO_ANALYTICS": "1"},
        "url": "https://github.com/langchain-ai/langgraph/tree/main/libs/cli",
        "versions": "langgraph==1.3.5 family", "enforcement": "env before any CLI use",
        "scope": "dev tooling only (no runtime path invokes the CLI)",
        "reviewed": "2026-12-31",
        "evidence": "belt-and-suspenders; runtime langgraph carries no own telemetry. langgraph-cli 0.5.2 wheel "
                    "read 2026-12-31: analytics.py still returns early when LANGGRAPH_CLI_NO_ANALYTICS == \"1\"",
    },
    {
        "name": "huggingface-hub telemetry ping", "category": 1,
        "controls": {"HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1"},
        "url": "https://huggingface.co/docs/huggingface_hub/package_reference/environment_variables",
        "versions": "==2.8.0 (direct pyproject pin; also imported by sentence-transformers/transformers)",
        "enforcement": "env before import; constants.py ORs HF_HUB_DISABLE_TELEMETRY / DISABLE_TELEMETRY / "
                       "DO_NOT_TRACK. Distinct from the CONDITIONAL offline pair (first-run bootstrap fetch "
                       "is category 3, below)",
        "scope": "embeddings + reranker model handling", "reviewed": "2026-12-31",
        "evidence": "installed 2.8.0 read 2026-12-31: send_telemetry() returns before queueing its HEAD request "
                    "when the flag is set, and constants.py ORs the same three names with the same _is_true "
                    "semantics. The vendor docs add that the flag also stops hf_xet transfer reports",
    },
    {
        "name": "nemoguardrails usage stats", "category": 1,
        "controls": {"NEMO_GUARDRAILS_NO_USAGE_STATS": "1", "DO_NOT_TRACK": "1"},
        "url": "https://github.com/NVIDIA-NeMo/Guardrails",
        "versions": "==0.24.0 (required base dependency; layer enabled by default)",
        "enforcement": "env before import (guardrails/__init__.py and guardrails/integration.py both apply "
                       "ahead of the soft nemoguardrails import)",
        "scope": "required guardrails engine", "reviewed": "2026-10-13",
        "evidence": "telemetry.py:372-374 in installed 0.24.0 honors both names ('1'/'true', case-insensitive); "
                    "sink is events.telemetry.data.nvidia.com (re-read at the v0.24.0 tag and in the installed "
                    "package 2026-10-13: unchanged)",
    },
    {
        "name": "onnxruntime", "category": 1,
        "controls": {"ORT_DISABLE_TELEMETRY": "1"},
        "url": "https://github.com/microsoft/onnxruntime/blob/main/docs/Privacy.md",
        "versions": "transitive (chromadb, which asks only for >=1.14.1; fastembed under the "
                    "base NeMo dependency) -- bounded at ==1.30.0 in constraints.txt, at or above "
                    "the v1.29.0 release that introduced the env control, so it cannot resolve below it",
        "enforcement": "env before import (process-lifetime control for the non-Windows 1DS path added in "
                       "v1.29.0, PRs #27379/#29872) + onnxruntime.disable_telemetry_events() at the load "
                       "seams (utils/onnx_telemetry.py) before session construction. Windows is "
                       "ETW/TraceLogging: collected only by an external trace session; the API cannot undo "
                       "an init-time event, and absolute suppression needs a --no_telemetry private build. "
                       "ORT_TELEMETRY_OPT_OUT is an inert legacy marker, not protection.",
        "scope": "chromadb default-EF path (never invoked -- precomputed vectors) + fastembed under live NeMo",
        "reviewed": "2026-10-13",
        "evidence": "disable_telemetry_events verified callable in installed 1.30.0 (2026-09-11, on the pin bump "
                    "from 1.29.0, and again 2026-10-13); v1.29.0 release notes + Privacy.md, re-read 2026-10-13: "
                    "ORT_DISABLE_TELEMETRY=1 set ahead of runtime initialization is still the documented "
                    "process-lifetime control for every 1DS build, the legacy Windows TraceLogging backend still "
                    "ignores it, and the doc still warns a minimal init event may precede the API call. "
                    "Re-verify on every onnxruntime bump -- the API half of this control is only a getattr "
                    "away from silently disappearing.",
    },
    {
        "name": "opentelemetry sdk", "category": 1,
        "controls": {"OTEL_SDK_DISABLED": "true", "OTEL_TRACES_EXPORTER": "none",
                     "OTEL_METRICS_EXPORTER": "none", "OTEL_LOGS_EXPORTER": "none"},
        "url": "https://opentelemetry.io/docs/languages/sdk-configuration/general/",
        "versions": "transitive (chromadb); environment.yml pip: pins api==1.46.2, "
                    "sdk==1.46.2, semantic-conventions==0.67b2, exporter-otlp-proto-grpc==1.46.2",
        "enforcement": "env before import; OTEL_CONFIG_FILE / OTEL_EXPERIMENTAL_CONFIG_FILE are REMOVED "
                       "outright because declarative configuration outranks these values",
        "scope": "any OTel-instrumented dependency", "reviewed": "2026-12-31",
        "evidence": "installed sdk 1.46.2 read 2026-12-31: the tracer, meter and logger providers read "
                    "OTEL_SDK_DISABLED, an exporter list of \"none\" yields no exporters, and _configure() "
                    "takes OTEL_CONFIG_FILE before any of them. OTEL_EXPERIMENTAL_CONFIG_FILE has no reader left "
                    "at this version; the scrub keeps it for older SDKs",
    },
    {
        "name": "github cli (gh)", "category": 1,
        "controls": {"GH_TELEMETRY": "false"},
        "url": "https://cli.github.com/manual/gh_help_environment",
        "versions": "external binary; telemetry shipped in 2.83",
        "enforcement": "CyClaw's Python gh spawn sites (agentic/gh_client.py, agentic/writer.py) were removed "
                       "in October 2026. The one remaining site, the shell site macos/setup-from-clone.sh's `gh auth status`/`gh auth login` (step 6), "
                       "evals the canonical `--export shell` block first since PR #1637, the same way "
                       "invoke-cyclaw.sh does, and FAILS CLOSED: when that export cannot be produced the "
                       "script skips step 6 entirely rather than run gh under the ambient environment. "
                       "Both the eval line and the skip guard are FIXED_LAUNCHER_SITES markers",
        "scope": "macOS setup step 6 (gh auth)", "reviewed": "2026-10-18",
        "evidence": "gh help environment documents GH_TELEMETRY true/false/log; re-read from cli/cli "
                    "pkg/cmd/root/help_topic.go 2026-10-13: 'false' or '0' disables, 'log' prints to stderr "
                    "instead of sending, and GH_TELEMETRY takes precedence over DO_NOT_TRACK (which the map "
                    "also sets to 1), so the pair is doubly covered",
    },
    {
        "name": "powershell host telemetry", "category": 1,
        "controls": {"POWERSHELL_TELEMETRY_OPTOUT": "1"},
        "url": "https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.core/about/about_telemetry",
        "versions": "pwsh 7+ (powershell.exe 5.1 sends none)",
        "enforcement": "read ONCE at pwsh startup: the parent must carry it first. Delivered by the installed "
                       "cmd shim + profile function (before powershell launches) and by generated task .cmd "
                       "set-lines; setting it inside a running host cannot undo that host's startup event",
        "scope": "CredMan task wrappers; operator launchers", "reviewed": "2026-10-13",
        "evidence": "about_Telemetry documents startup-read semantics (the variable has to exist before the "
                    "pwsh process starts; values true/yes/1). Re-read 2026-10-13 (PowerShell-Docs 7.5 "
                    "about_Telemetry): unchanged; new since the last read is only that 7.5.7+ on Windows also "
                    "honors the OS Diagnostics & feedback setting -- an additional opt-out, not a replacement",
    },
    {
        "name": "gh update notifiers", "category": 2,
        "controls": {"GH_NO_UPDATE_NOTIFIER": "1", "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1"},
        "url": "https://cli.github.com/manual/gh_help_environment",
        "versions": "external binary", "enforcement": "same env delivery as GH_TELEMETRY",
        "scope": "macOS setup gh children", "reviewed": "2026-10-18",
        "evidence": "version-check egress to the release endpoint; reports nothing about usage",
    },
    {
        "name": "powershell update check", "category": 2,
        "controls": {"POWERSHELL_UPDATECHECK": "Off"},
        "url": "https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.core/about/about_update_notifications",
        "versions": "pwsh 7+", "enforcement": "same boundaries as POWERSHELL_TELEMETRY_OPTOUT",
        "scope": "task wrappers / launchers", "reviewed": "2026-12-31",
        "evidence": "about_Update_Notifications (7.6) re-read 2026-12-31: Off still turns the feature off, and the "
                    "variable must be set before PowerShell starts",
    },
    {
        "name": "pip version check", "category": 2,
        "controls": {"PIP_DISABLE_PIP_VERSION_CHECK": "1"},
        "url": "https://pip.pypa.io/en/stable/cli/pip/#cmdoption-disable-pip-version-check",
        "versions": "any", "enforcement": "canonical env",
        "scope": "installer pip calls that export the canonical block first", "reviewed": "2026-10-18",
        "evidence": "documented pip option",
    },
    {
        "name": "hf cli update check", "category": 2,
        "controls": {},
        "url": "https://huggingface.co/docs/huggingface_hub/package_reference/environment_variables",
        "versions": "hf CLI (never spawned by CyClaw)",
        "enforcement": "shell-only: HF_HUB_DISABLE_UPDATE_CHECK=1 documented in the reference .env for "
                       "operators who run the CLI by hand; a Python-side key would sit unread",
        "scope": "operator shell only", "reviewed": "2026-12-31",
        "evidence": "no CyClaw code path launches the hf CLI (repo grep 2026-12-31). The vendor docs keep the name; it "
                    "now also skips the GitHub check for installed CLI extensions",
    },
    {
        "name": "homebrew analytics", "category": 2,
        "controls": {},
        "url": "https://docs.brew.sh/Analytics",
        "versions": "external binary",
        "enforcement": "shell-only: macos/setup-from-clone.sh exports HOMEBREW_NO_ANALYTICS=1 and runs "
                       "`brew analytics off` before its own brew calls; no other CyClaw code spawns brew",
        "scope": "macOS setup script + operator shell", "reviewed": "2026-12-31",
        "evidence": "setup-from-clone.sh step 2 (the opt-out) and its confirmed `brew install python@3.12` are the "
                    "only brew invocations (repo grep 2026-12-31); the vendor page documents both opt-outs unchanged",
    },
    {
        "name": "grok/claude cloud fallback", "category": 3, "controls": {},
        "url": "docs/THREAT_MODEL.md",
        "versions": "grok-4.5 / claude-sonnet-5 endpoints",
        "enforcement": "triple gate (mode==hybrid AND provider.enabled AND per-request user_confirmed_online); "
                       "never mislabel as telemetry, never block with the kill map",
        "scope": "graph user-gate path only", "reviewed": "2026-12-31",
        "evidence": "I3; llm/client.py; trust_env=False on all four httpx clients (re-read 2026-12-31)",
    },
    {
        "name": "telegram channel", "category": 3, "controls": {},
        "url": "docs/channels/TELEGRAM_DESIGN.md",
        "versions": "first-party httpx client (no vendor SDK; no SDK telemetry key exists)",
        "enforcement": "shipped enabled:false; loopback POST /query only; T3 consent for online",
        "scope": "out-of-band channel", "reviewed": "2026-12-31",
        "evidence": "telegram/ imports httpx directly; intentional remote API operations; ships enabled: false "
                    "(re-read 2026-12-31)",
    },
    {
        "name": "opentweet channel", "category": 3, "controls": {},
        "url": "docs/channels/OPENTWEET_DESIGN.md",
        "versions": "first-party httpx client (no vendor SDK; no SDK telemetry key exists)",
        "enforcement": "shipped enabled:false; generate-don't-load scheduling; public-write human gate",
        "scope": "out-of-band channel", "reviewed": "2026-12-31",
        "evidence": "opentweet/ imports httpx directly; intentional remote API operations; ships enabled: false "
                    "and always sends user_confirmed_online: false (re-read 2026-12-31)",
    },
    {
        "name": "rclone/dropbox sync", "category": 3, "controls": {},
        "url": "https://rclone.org/docs/",
        "versions": "external rclone binary",
        "enforcement": "out-of-band python -m sync.cli; the corpus mirror IS the feature traffic",
        "scope": "sync/ only", "reviewed": "2026-12-31",
        "evidence": "intentional data-plane traffic; every rclone child gets child_environment(\"sync\") and "
                    "generated jobs carry scheduler_env_overlay() (re-read 2026-12-31)",
    },
    {
        "name": "postgres drivers (pgvector/psycopg)", "category": 3, "controls": {},
        "url": "docs/POSTGRES_BACKEND.md",
        "versions": "postgres extra: psycopg==3.3.10 + psycopg-binary==3.3.10; pgvector extra: pgvector==0.5.1",
        "enforcement": "operator-configured database endpoints (the pgvector store and the Postgres "
                       "soul/auth/rate-limit backends); the mssql extra (pyodbc) was dropped with "
                       "agentic/sqlconnect in October 2026",
        "scope": "vector-store and Postgres backends", "reviewed": "2026-10-18",
        "evidence": "database traffic is the feature; no vendor telemetry mechanism in these drivers",
    },
    {
        "name": "hf model bootstrap fetch", "category": 3, "controls": {},
        "url": "https://huggingface.co/docs/huggingface_hub/package_reference/environment_variables",
        "versions": "sentence-transformers==6.3.0 / huggingface-hub==2.8.0",
        "enforcement": "one-time cache-miss download; HF_HUB_OFFLINE/TRANSFORMERS_OFFLINE stay CONDITIONAL "
                       "(set only once the model is confirmed cached -- retrieval/embeddings.py; the real "
                       "in-process gate is local_files_only). Never made unconditional",
        "scope": "first run only", "reviewed": "2026-09-21",
        "evidence": "functional egress, not telemetry; the telemetry ping is the separate category-1 row",
    },
    {
        "name": "ollama daemon", "category": 4, "controls": {},
        "url": "https://docs.ollama.com",
        "versions": "external daemon on 127.0.0.1:11434. Never spawned by a runtime path; the interactive "
                    "macos/setup-from-clone.sh may start `ollama serve` in the background (FIXED_LAUNCHER_SITES "
                    "pins that line) under the canonical block that script evals first. The model pull the "
                    "same script can run is registry egress and has its own category-3 row below",
        "enforcement": "CyClaw's own traffic is loopback inference only. The daemon's cloud/web features are "
                       "DAEMON policy CyClaw cannot set: local-only mode requires OLLAMA_NO_CLOUD=1 (or "
                       "disable_ollama_cloud) in the independently-running daemon's environment, then a "
                       "daemon restart -- document, don't claim",
        "scope": "local LLM path", "reviewed": "2026-10-13",
        "evidence": "no CyClaw-side switch exists for a foreign daemon; noted in SECURITY.md classification. "
                    "Setup-script spawn site found 2026-10-13 (Codex P2 on PR #1637): `ollama serve` at "
                    "setup-from-clone.sh step 7, operator-interactive. Since PR #1637 that whole step exports "
                    "OLLAMA_HOST=127.0.0.1:11434 first, so the convenience daemon binds loopback and every client "
                    "call in the step (`ollama list`, `ollama --version`, the confirmed `ollama pull`) talks to "
                    "that same endpoint whatever the operator's shell carried; a daemon the operator runs "
                    "themselves binds wherever their own OLLAMA_HOST says, which is the daemon-policy caveat above",
    },
    {
        "name": "lm studio", "category": 5, "controls": {},
        "url": "https://lmstudio.ai/docs",
        "versions": "external app (optional local provider)",
        "enforcement": "operationally separate; NO documented telemetry environment switch was found -- its "
                       "updater/model-catalog/cloud operations remain app-level policy the operator controls "
                       "in the app itself. Do not invent a control. LM Link (`lms link disable` turns it off) "
                       "lets the localhost server answer from a linked remote device, which CyClaw's loopback "
                       "check cannot see",
        "scope": "optional local inference (models.local_llm.fallback ships enabled: false)",
        "reviewed": "2026-12-31",
        "evidence": "negative finding of issue #1135 re-checked 2026-12-31: llms-full.txt names no telemetry or "
                    "update switch, and the app privacy policy (updated 2026-10-19) says the app includes no "
                    "telemetry, only update checks, model search/downloads and opt-in cloud features",
    },
    {
        "name": "numbat projection (+ cel-python)", "category": 4, "controls": {},
        "url": "docs/security-philosophy/numbat_secondary_evaluator.md",
        "versions": "numbat CLI 0.2.0 (CI, and the default-off pre-action gate engine "
                    "policy.fallback.pre_action_hook.engine: numbat, which runs only `numbat version`, "
                    "`rules test` and `rules check` -- never an HTTP sink or `ship`; Numbat's SECURITY.md: "
                    "no outbound request unless one of those is configured); cel-python==0.5.0 optional "
                    "extra, default-off, with its "
                    "exclusive transitives google-re2==1.1.20261208 / jmespath==1.1.0 / lark==1.3.1 / "
                    "pendulum==3.3.0 pinned in constraints.txt (issue #1458) -- a regex engine binding, a JSON "
                    "query library, a parser, and a datetime library, none of which imports a network "
                    "module. cel-python itself ships celpy/c7nlib.py, which imports urllib.request, but nothing "
                    "in celpy or CyClaw loads it: a compile and evaluate left socket, http.client and "
                    "urllib.request unimported (run 2026-12-31)",
        "enforcement": "local NDJSON file only (logs/numbat-events.ndjsonl); numbat.enabled: false disables. "
                       "Every event carries hostname/username/uid endpoint metadata -- a second sensitive "
                       "LOCAL log, not a privacy improvement. No runtime HTTP sink exists or is implicitly "
                       "configured. NEVER added to the env kill map",
        "scope": "every audit record when enabled (ships enabled: true)", "reviewed": "2026-12-31",
        "evidence": "build_endpoint() in utils/numbat_emitter.py; file sink only",
    },
    {
        "name": "netconnect passive LAN inventory", "category": 4, "controls": {},
        "url": "docs/THREAT_MODEL.md",
        "versions": "agentic/netconnect/ (stdlib-only, no new dependency)",
        "enforcement": "reads the local host + the OS's EXISTING neighbor cache only, inside explicit "
                       "RFC1918/loopback allowed_cidrs; allowed_net_ops ships (self, arp) -- no ping, port "
                       "probe, subnet sweep, or packet send exists in the code. Ships enabled: false and "
                       "refuses to run with an empty allowed_cidrs",
        "scope": "out-of-band python -m agentic.netconnect.cli only (I6: never imported by core)",
        "reviewed": "2026-12-31",
        "evidence": "scope.py CIDR gate + client.py neighbor-cache read; zero socket sends in the package "
                    "(re-read 2026-12-31: gethostname/if_nameindex and one fixed-argv ip/arp call)",
    },
    {
        "name": "falco rules", "category": 4, "controls": {},
        "url": "docs/plans/NUMBAT_AND_ALWAYS_ON_ROADMAP.md",
        "versions": "detection-only, default-off deploy asset",
        "enforcement": "local detection; no sink configured by CyClaw", "scope": "optional deploy",
        "reviewed": "2026-12-31", "evidence": "no egress mechanism in-repo (no output sink in falco_rules.yaml or compose)",
    },
    {
        "name": "fastembed", "category": 5, "controls": {},
        "url": "https://github.com/qdrant/fastembed",
        "versions": "transitive of nemoguardrails; pinned fastembed==0.10.0 in constraints.txt and "
                    "environment.yml. The wheel metadata (pyproject.toml) still leaves it unbounded, "
                    "which is the T13 info, not a missing classification",
        "enforcement": "no telemetry mechanism found; its documented first-use remote-CDN model fetch is "
                       "functional egress under the base guardrails dependency, not telemetry. "
                       "Do not invent a control",
        "scope": "live NeMo only", "reviewed": "2026-12-27",
        "evidence": "negative finding; 0.10.0 itself sets ORT_DISABLE_TELEMETRY and calls "
                    "disable_telemetry_events(); ONNX sessions it builds are covered by the onnxruntime row",
    },
    {
        "name": "git", "category": 5, "controls": {},
        "url": "scripts/cyclaw-eval-dogfood.py",
        "versions": "external binary",
        "enforcement": "local-only subcommands at the remaining sites (the eval dogfood script, the git-hook "
                       "installers); reads none of "
                       "the canonical names, so the overlay is deliberately NOT applied there (documented "
                       "in-module). The installers' `git clone` / `git pull` and the sandbox audit's clone "
                       "are network operations and sit on their own "
                       "category-3 row (git-remote), not here. The cloud venv driver's inventory runs "
                       "rev-parse / rev-list / status against the local clone only",
        "scope": "eval dogfood + git-hook installers; the cloud sandbox driver's local inventory",
        "reviewed": "2026-10-18",
        "evidence": "documented exclusion, not an oversight; driver.sh cmd_inventory sited 2026-10-13 "
                    "(Codex P2 on PR #1637, eleventh round)",
    },
    {
        "name": "sentence-transformers/transformers/torch stack", "category": 5, "controls": {},
        "url": "https://huggingface.co/docs/huggingface_hub/package_reference/environment_variables",
        "versions": "sentence-transformers==6.3.0; torch==2.14.1+cpu; transformers==5.27.1 in constraints.txt and "
                    "environment.yml, still unbounded on the wheel surface (T13 info). It brings kernels "
                    "(+tomlkit): no telemetry, and it fetches kernel code from the Hub only when a model is "
                    "loaded with use_kernels, which CyClaw never does",
        "enforcement": "no own telemetry mechanism; all hub traffic flows through huggingface-hub (its "
                       "category-1 ping row + category-3 bootstrap row)", "scope": "embeddings",
        "reviewed": "2026-12-27",
        "evidence": "negative finding; torch OSS wheels carry no telemetry. Re-checked on the "
                    "sentence-transformers 6.0.1 -> 6.1.0 bump: the only new surface is a "
                    "TRACKIO_PROJECT env default alongside the existing WANDB_PROJECT one, both gated "
                    "behind HF Trainer callback-instance checks CyClaw's inference-only usage never "
                    "reaches (see LAST_VERIFIED_VENDOR_PINS comment) -- hub traffic shape unchanged",
    },
    {
        "name": "sqlite-vec", "category": 5, "controls": {},
        "url": "https://github.com/asg017/sqlite-vec",
        "versions": "==0.1.9 (requirements-test.txt / constraints.txt / pyproject.toml test extra; "
                    "test-only -- #1255 Phase C spike, tests/test_sqlite_vec_extension_loading.py)",
        "enforcement": "no telemetry/update-check mechanism found; a pure computational SQLite loadable "
                       "extension (vec0 virtual tables) with no network imports in its published wheel -- "
                       "no control to invent",
        "scope": "test-only; not imported by any of the core six or a production code path",
        "reviewed": "2026-09-21",
        "evidence": "negative finding; source is a single compiled extension binary, no HTTP client linked in",
    },
    {
        "name": "operator/caller-configured launchers", "category": 3, "controls": {},
        "url": "docs/security-philosophy/numbat_pre_action_gate.md",
        "versions": "no fixed binary -- the executable is chosen at run time: (a) the pre-action hook's "
                    "`command` engine (utils/external_pre_hook.py::_run_command) runs "
                    "policy.fallback.pre_action_hook.command verbatim, JSON on stdin, exit 0 allow / 2 deny; "
                    "(b) the secret-injecting "
                    "exec wrappers macos/cyclaw-keychain-env.sh (`exec \"$@\"`) and "
                    "powershell/CyClaw-CredMan-Env.ps1 (`& $exe @exeArgs`) run whatever command follows "
                    "their `--`: one OS-store secret into one env var, then exec",
        "enforcement": "(a) ships off (hook enabled: false with command: []) and can only deny, never widen "
                       "an external call; it uses an explicit capability environment through "
                       "child_environment and build_telemetry_safe_env (T12). (b) adds one variable and execs: the wrapped argv is written by "
                       "CyClaw's own scheduler registrars (utils/launchd_plist.py, utils/win_schtasks.py, the "
                       "telegram/opentweet/sync job generators put the wrapper in front of the venv python) "
                       "or typed by the operator, so the wrapped command's egress is that caller's own row "
                       "(the scheduled jobs carry the canonical overlay, T12). Whatever the operator's "
                       "command does on the network is that operator's policy, not "
                       "CyClaw telemetry: the static sweep cannot name the binary, so T13 checks the three "
                       "spawn sites still exist instead and this row documents the surface. Never a "
                       "kill-map entry",
        "scope": "confirmed Grok/Claude calls when the hook is on; "
                 "every launchd/Task Scheduler job that needs an OS-store secret",
        "reviewed": "2026-10-18",
        "evidence": "_run_command reads block['command'] and passes it to subprocess.run (Codex P2 on PR "
                    "#1502: a dynamic launcher no row could name; the executor's run_verification, the "
                    "other site then, was removed in October 2026); cyclaw-keychain-env.sh:115 and CyClaw-CredMan-Env.ps1:126 exec "
                    "the caller's argv after the secret export (Codex P2 on PR #1637, eleventh round)",
    },
    {
        "name": "local OS process tooling", "category": 4, "controls": {},
        "url": "docs/THREAT_MODEL.md",
        "versions": "host binaries, never pinned: launchctl + crontab + schtasks + cmd.exe (sync/scheduler.py, "
                    "utils/launchd_plist.py, utils/win_schtasks.py -- job registration/unregistration and the "
                    "generated .cmd launchers), xdg-open + open + explorer "
                    "(agentic/fsconnect/osutil.py reveal -- launches the desktop file manager on a "
                    "containment-checked local path), security (the macOS Keychain CLI: sync/scheduled.py "
                    "reads the scheduled rclone credential with /usr/bin/security find-generic-password at "
                    "execution time since PR #1632, and macos/cyclaw-keychain-*.sh + setup-cyclaw-keys.sh "
                    "read/write the same Keychain items), expect (/usr/bin/expect in setup-cyclaw-keys.sh "
                    "types a Keychain password from a file into security's TTY prompt, log_user 0), "
                    "osascript (setup-cyclaw.sh and setup-cyclaw-keys.sh run the repo's own AppleScript to "
                    "fill the API-key field of loopback console tabs over Apple Events), pbcopy + pbpaste "
                    "(the same two scripts copy the key to the pasteboard and clear it afterwards), lsof "
                    "(setup-cyclaw-keys.sh and uninstall-cyclaw.sh list the loopback port's listener PIDs), "
                    "sw_vers (macOS version read in three setup scripts), secret-tool (the libsecret CLI "
                    "macos/cyclaw-linux-key.sh uses on Linux for lookup / store / clear of the API key; "
                    "CYCLAW_SECRET_TOOL is a path override of the same binary, the UV_BIN shape, not a "
                    "caller-chosen command), and groupadd + useradd (the Dockerfile's build-stage non-root "
                    "user)",
        "enforcement": "every one is a local OS control-plane or GUI tool with no network sink of its own; "
                       "the scheduler wrappers are exactly the boundaries that deliver the canonical env to "
                       "the children they start (T11/T12). Nothing here has, or needs, a telemetry switch",
        "scope": "out-of-band scheduling, fsconnect reveal, macOS setup and "
                 "uninstall helpers, the Linux keyring CLI, the container build user, scheduled-sync "
                 "credential read",
        "reviewed": "2026-10-13",
        "evidence": "spawn-site sweep of every non-test subprocess call 2026-09-28: these were the only "
                    "binaries the manifests and KNOWN_EXTERNAL_COMPONENTS did not already name. AST re-sweep "
                    "2026-10-13 found one new fixed binary since then, /usr/bin/security (sync/scheduled.py:63, "
                    "PR #1632, 2026-10-12): a local Keychain read under child_environment('filesystem'), "
                    "fixed absolute path, no network sink",
    },
    {
        "name": "uv (lock refresh + cloud venv driver)", "category": 3, "controls": {},
        "url": "https://github.com/astral-sh/uv/blob/main/crates/uv-static/src/env_vars.rs",
        "versions": "external binary, pinned in one place only: scripts/refresh-runtime-lock.sh and "
                    "scripts/refresh-ci-locks.sh (arm64 macOS only, `uv pip compile` into a staged lock "
                    "dir; run by the operator with their own uv, or by .github/workflows/refresh-locks.yml "
                    "on the hosted runner with uv==0.13.17 installed by wheel hash, added 2026-12-26) "
                    "and .claude/skills/cyclaw-gotchas/driver.sh (cloud sandbox venv, "
                    "`uv pip install` when uv is on PATH, pip otherwise). The Dockerfile's uv stage was "
                    "removed 2026-09-11 and has not returned; no runtime code path spawns uv. The lock "
                    "scripts' UV_BIN (like their PYTHON_BIN) is the operator's path to their own uv install, "
                    "the same operator-resolved-binary shape as shutil.which(); it is not a second launcher",
        "enforcement": "category 3 because every invocation CyClaw makes (`uv pip compile`, `uv pip install`) "
                       "resolves or downloads from a package index on a cold cache: intentional, operator- or "
                       "sandbox-initiated install egress, the same class as the installers' git clone and the "
                       "first-run embedding fetch, never a kill-map entry. The binary itself carries no telemetry, "
                       "analytics or crash-reporting mechanism to switch off; self-update runs only on an explicit "
                       "`uv self update`, and the post-`uv sync` OSV malware check is opt-in (UV_MALWARE_CHECK=1) "
                       "and never reached by `uv pip`",
        "scope": "dev tooling only (lock regeneration, cloud test venv)",
        "reviewed": "2026-10-13",
        "evidence": "telemetry negative finding: crates/uv-static/src/env_vars.rs read 2026-10-13 (installed uv "
                    "0.11.32) defines no telemetry/analytics/tracking/update-check variable -- the only "
                    "TRACK/UPDATE matches are local tracing-duration files and the schema dev helper. Moved "
                    "from category 5 to 3 on 2026-10-13 (Codex P2 on PR #1637, ninth round): the row describes "
                    "what the invocations do on the network, and index access is functional egress. uv "
                    "returned via PR #1572 (2026-10-07) after the 2026-09-11 retirement",
    },
    {
        "name": "ollama model pull (setup)", "category": 3, "controls": {},
        "url": "setup-guide.md",
        "versions": "`ollama pull \"$OLLAMA_MODEL\"` in macos/setup-from-clone.sh step 7 only; no runtime path "
                    "pulls a model (the gateway fails soft when the tag is absent)",
        "enforcement": "reached only when the selected tag is missing locally and the operator confirms the "
                       "pull at an interactive prompt (or passed --small-model / the pull flag); the tag is "
                       "validated as name:tag before it can reach argv. Destination is Ollama's model registry: "
                       "intentional operator-initiated functional egress, the same class as the first-run "
                       "embedding fetch, never a kill-map entry. The daemon itself stays the category-4 row above",
        "scope": "interactive macOS setup only",
        "reviewed": "2026-10-13",
        "evidence": "setup-from-clone.sh:540-546 (_confirm gate + `ollama pull`); split out of the daemon row "
                    "2026-10-13 because category 4 means local-only and a registry pull is not (Codex P2 on "
                    "PR #1637, fourth round)",
    },
    {
        "name": "gh functional calls (setup auth)", "category": 3, "controls": {},
        "url": "setup-guide.md",
        "versions": "external binary. macos/setup-from-clone.sh step 6: `gh auth status` tests the stored "
                    "account against github.com and `gh auth login --with-token` (token on stdin, never argv) "
                    "authenticates it, both only after the canonical block was exported and skipped otherwise. "
                    "The agentic GitHub context reads and PR writer that also spawned gh were removed in "
                    "October 2026",
        "enforcement": "GitHub API traffic that is the point of the call: intentional functional egress, the "
                       "same class as git-remote. gh's own telemetry and update checks are the category-1 "
                       "GH_TELEMETRY row and the category-2 update-notifier row, both delivered through the "
                       "setup script's export eval; this row exists so the auth flow is reported as the "
                       "GitHub call it is and not solely as suppressed telemetry",
        "scope": "operator setup step 6",
        "reviewed": "2026-10-18",
        "evidence": "setup-from-clone.sh gh auth status / login --with-token "
                    "(Codex P2 on PR #1637, eleventh round); split from the telemetry row by call kind, the "
                    "git-remote precedent",
    },
    {
        "name": "apt package install (container build)", "category": 3, "controls": {},
        "url": "Dockerfile",
        "versions": "`apt-get update` + `apt-get install --no-install-recommends` of exact trixie (deb13) "
                    "builds: ca-certificates in both stages, plus the runtime stage's trixie-security pins; "
                    "list files removed in the same layer; no apt at runtime (the final verify step runs "
                    "with --network=none)",
        "enforcement": "Debian mirror access at image-build time, version-pinned: intentional functional "
                       "egress, the same class as the pip-install row's build-stage pip. apt has no telemetry "
                       "mechanism (popularity-contest is not installed); nothing here reads the canonical "
                       "names",
        "scope": "the container build only",
        "reviewed": "2026-12-08",
        "evidence": "Dockerfile apt-get update / install lines (own sweep on PR #1637, eleventh round: the "
                    "Dockerfile's pip was sited, its apt was not)",
    },
    {
        "name": "git remote operations (installers)", "category": 3, "controls": {},
        "url": "setup-guide.md",
        "versions": "`git clone` / `git pull` of the CyClaw repository in the operator installers "
                    "(macos/setup-cyclaw.sh, macos/install-cyclaw.sh, powershell/Install-CyClaw.ps1) and in "
                    "the sandbox audit's checkout (.claude/skills/CyClaw-Sandbox/run_full_verification.py, "
                    "a fixed URL and branch). No runtime path runs network git since the agentic workspace "
                    "push was removed in October 2026",
        "enforcement": "repository acquisition from github.com at install time, run by the operator by hand: "
                       "intentional functional egress, "
                       "the same class as the uv/pip index access and the confirmed Ollama pull. git itself "
                       "carries no telemetry mechanism (the category-5 git row); this row exists because "
                       "clone/pull are network operations and the local row's 'local-only subcommands' "
                       "claim must stay true",
        "scope": "operator install scripts and the sandbox audit",
        "reviewed": "2026-10-13",
        "evidence": "setup-cyclaw.sh:252, install-cyclaw.sh:113 and the pull beside it, Install-CyClaw.ps1:134/139 "
                    "(Codex P2 on PR #1637, ninth round); "
                    "run_full_verification.py clone argv (eleventh round); split from the local git row by "
                    "call kind, the ollama-pull precedent",
    },
    {
        "name": "pip index access (installers)", "category": 3, "controls": {},
        "url": "setup-guide.md",
        "versions": "`pip install` of the hashed locks (and the pinned pip itself) in macos/install-cyclaw.sh, "
                    "powershell/Install-CyClaw.ps1, the Dockerfile and the sandbox audit's "
                    ".claude/skills/CyClaw-Sandbox/verify.sh, plus the venv driver's pip fallback when uv is "
                    "absent and its torch retry. No runtime path runs pip",
        "enforcement": "package-index downloads (PyPI and, for torch, the CPU wheel index) at install time, "
                       "hash-pinned by the locks so the content is fixed even though the transfer is network: "
                       "intentional functional egress, the same class as uv's index access. pip itself has only "
                       "the category-2 version check (PIP_DISABLE_PIP_VERSION_CHECK in the canonical map) and no "
                       "telemetry; the library row stays category 5. That map reaches pip only where the "
                       "calling shell exported it first: both operator installers eval the canonical block "
                       "(`-m utils.telemetry_kill --export shell|powershell`) immediately before their pip "
                       "calls, which also covers setup-from-clone.sh's step 4, and warn-and-continue when "
                       "the block cannot be rendered (a category-2 check is not worth aborting an install). "
                       "The Dockerfile's build-stage pip runs before its runtime ENV block, and the sandbox "
                       "verify.sh and the venv driver run pip under the agent sandbox's ambient environment: "
                       "on those three the version check can fire, and this row says so rather than claim "
                       "the map covers them",
        "scope": "operator installers, the container build and the cloud sandbox venv",
        "reviewed": "2026-10-13",
        "evidence": "install-cyclaw.sh and Install-CyClaw.ps1 export-then-install blocks, Dockerfile:63-65, "
                    "CyClaw-Sandbox/verify.sh:92-95, driver.sh inst() and its torch retry (Codex P2 on PR #1637, "
                    "tenth and eleventh rounds); split from the core-libs row by call kind",
    },
    {
        "name": "homebrew package install (setup)", "category": 3, "controls": {},
        "url": "setup-guide.md",
        "versions": "`brew install python@3.12` in macos/setup-from-clone.sh, offered only when no Python 3.12 is "
                    "found and the operator confirms",
        "enforcement": "a Homebrew bottle download at setup time: intentional functional egress behind an "
                       "interactive confirm. Homebrew's own analytics are the category-2 row (HOMEBREW_NO_ANALYTICS "
                       "exported and `brew analytics off` run before this install can happen)",
        "scope": "interactive macOS setup only",
        "reviewed": "2026-10-13",
        "evidence": "setup-from-clone.sh:360-362 (_confirm gate + brew install; Codex P2 on PR #1637, tenth round)",
    },
    {
        "name": "browser launch (open URL)", "category": 3, "controls": {},
        "url": "setup-guide.md",
        "versions": "macOS `open <url>` (and invoke-cyclaw.sh's `xdg-open` fallback) in the operator scripts: "
                    "setup-from-clone.sh opens the signed Ollama download page once the operator declines the "
                    "installer pipe; setup-cyclaw.sh, setup-cyclaw-keys.sh and invoke-cyclaw.sh open the "
                    "loopback console; powershell/Invoke-CyClaw.ps1 does the same with Start-Process. No "
                    "runtime code path opens a URL",
        "enforcement": "hands a URL to the operator's default browser; whatever that browser then does is the "
                       "browser's egress, not CyClaw's. The one remote target is the Ollama download page, "
                       "reached only at an interactive setup prompt. Distinct from the local file-manager "
                       "reveal (`open <path>`, category 4 under local OS process tooling): same binary, "
                       "different kind of call, so its own component and row",
        "scope": "interactive macOS setup and launch scripts only",
        "reviewed": "2026-10-13",
        "evidence": "setup-from-clone.sh:524 (remote), setup-cyclaw.sh:497, setup-cyclaw-keys.sh:1056, "
                    "invoke-cyclaw.sh:321-323 (loopback); split from the reveal row 2026-10-13 (Codex P2 on "
                    "PR #1637, seventh round)",
    },
    {
        "name": "powershell http probes (sandbox smoke)", "category": 3, "controls": {},
        "url": ".claude/skills/CyClaw-Sandbox/SKILL.md",
        "versions": "Invoke-RestMethod / Invoke-WebRequest in .claude/skills/CyClaw-Sandbox/windows-smoke.ps1, "
                    "the Windows half of the sandbox smoke suite. The operator PowerShell under powershell/ and "
                    "windows/ makes no HTTP call at all",
        "enforcement": "every call targets the loopback gateway under test ($Base/health, /query, /soul); the "
                       "cmdlets are the PowerShell counterpart of the curl probes in smoke.sh and carry no "
                       "telemetry of their own (pwsh's own telemetry is the category-1 host row). Functional "
                       "probe traffic on a swept sandbox surface, never a kill-map entry",
        "scope": "agent sandbox smoke on Windows only",
        "reviewed": "2026-10-13",
        "evidence": "windows-smoke.ps1:37-87 (Codex P2 on PR #1637, eighth round: the curl row had claimed "
                    "no PowerShell HTTP call existed, which was true of powershell/ and windows/ but not of "
                    "this swept sandbox script)",
    },
    {
        "name": "curl (setup + sandbox probes)", "category": 3, "controls": {},
        "url": "setup-guide.md",
        "versions": "host binary, never pinned: macos/setup-from-clone.sh, macos/setup-cyclaw.sh, "
                    "macos/invoke-cyclaw.sh (operator setup/launch scripts), "
                    ".claude/skills/cyclaw-gotchas/driver.sh and .claude/skills/CyClaw-Sandbox/{verify,smoke,"
                    "macos-smoke}.sh (agent sandbox drivers and smoke suites), and the launchd / Task "
                    "Scheduler health jobs telegram/cli.py GENERATES (a loopback /health probe that notifies "
                    "only on failure; the job runs under the scheduler overlay, never under the gateway). No "
                    "runtime code path spawns curl directly; the Dockerfile and the operator PowerShell under "
                    "powershell/ and windows/ run no curl or HTTP cmdlet (the sandbox's windows-smoke.ps1 "
                    "probes are the separate pwsh-http row)",
        "enforcement": "every call but one targets loopback (the gateway's /health, /query, /soul, "
                       "/static and Ollama's /api/tags on 127.0.0.1) or the cloud sandbox's own agent-proxy "
                       "status endpoint. The one outbound fetch is `curl -fsSL https://ollama.com/install.sh "
                       "| sh` in setup-from-clone.sh, reached only after an explicit interactive confirm "
                       "that defaults to no (the signed .app download is the preferred path). curl itself "
                       "carries no telemetry or update check; what it fetches is the operator's decision at "
                       "the prompt, so this is intentional functional egress, never a kill-map entry",
        "scope": "operator setup/launch scripts and agent sandbox drivers only",
        "reviewed": "2026-10-13",
        "evidence": "grep of macos/, scripts/, powershell/, windows/, Dockerfile, docker-compose.yml and "
                    "the skill drivers 2026-10-13 for curl/wget/Invoke-WebRequest/Invoke-RestMethod: the "
                    "sites above are all of them; the installer pipe sits behind _confirm(..., \"n\") with "
                    "OLLAMA_INSTALL_SCRIPT=1 required (setup-from-clone.sh:496-498)",
    },
    {
        "name": "core web/runtime libs", "category": 5, "controls": {},
        "url": "pyproject.toml",
        "versions": "fastapi/starlette/uvicorn/httpx/pydantic (+pydantic-core/pydantic-settings)/numpy/nltk/"
                    "pyyaml/rank-bm25/pygments/websockets/tzdata/pillow==13.0.0/oauthlib==4.0.1 and the dev/test/build tools "
                    "(pytest*/ruff/mypy/bandit/pip/python/packaging==26.4/setuptools==84.2.1; hatchling==1.33.0 is the "
                    "[build-system] backend, swept from build-system.requires, never installed at "
                    "runtime). psycopg-binary and cel-python have their own rows above",
        "enforcement": "no telemetry/analytics mechanism in any of them; httpx is a transport whose egress "
                       "is caller policy (all CyClaw clients set trust_env=False); nltk data downloads are "
                       "avoided by design (local Porter stemmer, no punkt; the sandbox audit's leftover "
                       "punkt download step was removed 2026-10-13, Codex P2 on PR #1637). pip's index access at install time "
                       "is the category-3 pip-install row, not this one",
        "scope": "runtime + dev", "reviewed": "2026-10-29",
        "evidence": "bulk negative classification -- a NEW dependency outside every row here trips T13. "
                    "Membership re-read against pyproject.toml/constraints.txt/requirements*.txt/"
                    "environment.yml 2026-09-28: no pinned name is unaccounted for and no aliased name has "
                    "left the manifests. packaging==26.3 added 2026-10-12: local requirement/version/marker "
                    "parsing for the wheel metadata checker; no network or analytics API is invoked. "
                    "pillow==13.0.0 added 2026-10-29: local image codec pulled by fastembed and "
                    "sentence-transformers; no telemetry or update-check client of its own. "
                    "oauthlib==4.0.1 added 2026-11-06: installed source implements local OAuth signing/validation; "
                    "no telemetry, analytics or network transport. requests-oauthlib owns HTTP delivery",
    },
)

# Maps a normalized dependency/executable name to its INVENTORY row. Every
# name any manifest declares MUST resolve here (or be an exact row name);
# a new unmapped component is the strict-mode finding the issue demands.
INVENTORY_ALIASES: dict[str, str] = {
    "chromadb": "chromadb",
    "langchain-core": "langchain/langsmith tracing",
    "langgraph": "langchain/langsmith tracing",
    "langsmith": "langchain/langsmith tracing",
    "huggingface-hub": "huggingface-hub telemetry ping",
    "nemoguardrails": "nemoguardrails usage stats",
    "onnxruntime": "onnxruntime",
    "opentelemetry-exporter-otlp-proto-grpc": "opentelemetry sdk",
    "opentelemetry-api": "opentelemetry sdk",
    "opentelemetry-sdk": "opentelemetry sdk",
    "opentelemetry-semantic-conventions": "opentelemetry sdk",
    "pgvector": "postgres drivers (pgvector/psycopg)",
    "psycopg": "postgres drivers (pgvector/psycopg)",
    "psycopg-binary": "postgres drivers (pgvector/psycopg)",
    "sentence-transformers": "sentence-transformers/transformers/torch stack",
    "transformers": "sentence-transformers/transformers/torch stack",
    "torch": "sentence-transformers/transformers/torch stack",
    # conda-forge name for the same torch (environment.yml pin) -- same row
    "pytorch": "sentence-transformers/transformers/torch stack",
    "fastembed": "fastembed",
    "gh": "github cli (gh)",
    "rclone": "rclone/dropbox sync",
    "powershell": "powershell host telemetry",
    "pwsh": "powershell host telemetry",
    "brew": "homebrew analytics",
    "git": "git",
    "ollama": "ollama daemon",
    "openssl": "core web/runtime libs",
    "cel-python": "numbat projection (+ cel-python)",
    # the external numbat binary, spawned by utils/numbat_gate.py when enabled
    "numbat": "numbat projection (+ cel-python)",
    # cel-python's own requirements (numbat-cel extra), pinned in constraints.txt
    "google-re2": "numbat projection (+ cel-python)",
    "jmespath": "numbat projection (+ cel-python)",
    "lark": "numbat projection (+ cel-python)",
    "pendulum": "numbat projection (+ cel-python)",
    "netconnect": "netconnect passive LAN inventory",
    # the fixed absolute neighbor-cache readers netconnect spawns (ip neigh
    # show / arp -an / arp.exe -a): the same passive read, no probe
    "ip": "netconnect passive LAN inventory",
    "arp": "netconnect passive LAN inventory",
    # scheduler registration and the fsconnect reveal launcher -- local
    # control-plane/GUI binaries, one category-4 row
    "launchctl": "local OS process tooling",
    "crontab": "local OS process tooling",
    "schtasks": "local OS process tooling",
    "cmd.exe": "local OS process tooling",
    "xdg-open": "local OS process tooling",
    "open": "local OS process tooling",
    "explorer": "local OS process tooling",
    # the macOS Keychain CLI (sync/scheduled.py + macos/cyclaw-keychain-*.sh):
    # a local credential read, same category-4 row (2026-10-13 sweep)
    "security": "local OS process tooling",
    # back since PR #1572 (lock refresh scripts + the cloud venv driver)
    "uv": "uv (lock refresh + cloud venv driver)",
    # the setup scripts' and sandbox drivers' HTTP probe tool (Codex P2 on
    # PR #1637: a swept shell surface must classify every binary it runs)
    "curl": "curl (setup + sandbox probes)",
    # `ollama pull` in the setup script: registry egress, not the local daemon
    "ollama-pull": "ollama model pull (setup)",
    # `open <url>` / `xdg-open <url>` in the operator scripts: the browser,
    # not the file-manager reveal the local-tooling row covers
    "open-url": "browser launch (open URL)",
    # Invoke-RestMethod / Invoke-WebRequest in the Windows sandbox smoke suite
    "pwsh-http": "powershell http probes (sandbox smoke)",
    # the installers' git clone / pull: network git, split from the local git row
    "git-remote": "git remote operations (installers)",
    # `pip install` in the installers, the Dockerfile and the venv driver, and
    # `brew install` in the setup script: package-index downloads, category 3
    "pip-install": "pip index access (installers)",
    "brew-install": "homebrew package install (setup)",
    "apt-install": "apt package install (container build)",
    # gh's functional GitHub traffic, split from its telemetry row by call kind
    "gh-api": "gh functional calls (setup auth)",
    # macOS setup/uninstall helpers, the Linux keyring CLI, the Docker build user
    "expect": "local OS process tooling", "osascript": "local OS process tooling",
    "pbcopy": "local OS process tooling", "pbpaste": "local OS process tooling",
    "lsof": "local OS process tooling", "sw_vers": "local OS process tooling",
    "secret-tool": "local OS process tooling",
    "groupadd": "local OS process tooling", "useradd": "local OS process tooling",
    # dynamic-executable surfaces (DYNAMIC_LAUNCHER_SITES): the binary is
    # operator/caller-chosen at run time, so the surface itself is the component
    "pre-action-hook-command": "operator/caller-configured launchers",
    "secret-env-wrapper": "operator/caller-configured launchers",
    "sqlite-vec": "sqlite-vec",
    # bulk category-5 members
    "fastapi": "core web/runtime libs", "starlette": "core web/runtime libs",
    "uvicorn": "core web/runtime libs", "httpx": "core web/runtime libs",
    "aiohttp": "core web/runtime libs",  # transitive HTTP client (nemoguardrails, chromadb)
    "pillow": "core web/runtime libs",  # local image codec (fastembed, sentence-transformers); no telemetry
    "certifi": "core web/runtime libs",  # local CA bundle (httpx/requests), no telemetry
    # File locks (huggingface_hub, torch), no telemetry. 4.3.3 source read 2026-12-27: no
    # HTTP client or URL; its one `socket` use is gethostname(), written into lock files.
    "filelock": "core web/runtime libs",
    "oauthlib": "core web/runtime libs",  # local OAuth signing/validation (requests-oauthlib); no transport
    "pydantic": "core web/runtime libs", "numpy": "core web/runtime libs",
    "nltk": "core web/runtime libs", "pyyaml": "core web/runtime libs",
    "rank-bm25": "core web/runtime libs", "pygments": "core web/runtime libs",
    "websockets": "core web/runtime libs", "tzdata": "core web/runtime libs",
    "python-tzdata": "core web/runtime libs", "pytest": "core web/runtime libs",
    "pytest-cov": "core web/runtime libs",
    "ruff": "core web/runtime libs", "mypy": "core web/runtime libs",
    "bandit": "core web/runtime libs", "pip": "core web/runtime libs",
    "python": "core web/runtime libs",
    "packaging": "core web/runtime libs",
    "pydantic-core": "core web/runtime libs",
    "pydantic-settings": "core web/runtime libs",
    # [build-system].requires -- swept since 2026-09-28
    "hatchling": "core web/runtime libs",
    # constraints.txt-only pin (torch's transitive setuptools>=77.0.3 floor,
    # hardened to 84.1.0 for PYSEC-2026-3447): a build backend, no own
    # telemetry mechanism, same bucket as pip/wheel/python above.
    "setuptools": "core web/runtime libs",
}

# External executables/services CyClaw spawns or fronts -- swept by T13 along
# with the manifests so a NEW launcher/binary needs a classification too.
# uv was retired 2026-09-11 when the Dockerfile's uv line (its only spawn
# site then, classified "Docker build stage only") was replaced with plain
# pip: a classification for a binary that is no longer invoked is the same
# stale documentation this checker exists to prevent. It is back since PR
# #1572 (2026-10-07) through scripts/refresh-*-lock.sh and the cloud venv
# driver, so its row is back too (category 5, no mechanism).
# The second line (2026-09-28) is every other binary a sweep of the non-test
# subprocess call sites found: the scheduler registrars, the fsconnect reveal
# launcher and netconnect's neighbor-cache readers (the executor's bwrap /
# sandbox-exec wrappers were on it too until their October 2026 removal).
# None has a network sink; they are listed so a future spawn site that adds
# a NEW binary still needs a row.
# The third line (2026-10-13 AST re-sweep): the macOS Keychain CLI that
# sync/scheduled.py started spawning in PR #1632, and uv as above.
# Every name here must also appear in FIXED_LAUNCHER_SITES, DYNAMIC_LAUNCHER_SITES
# or FRONTED_SERVICES below, so T13 can tell when its spawn site is gone
# (Codex P2 on PR #1637: a binary named only here stays "classified" forever).
KNOWN_EXTERNAL_COMPONENTS = ("gh", "rclone", "powershell", "brew", "git", "ollama", "openssl", "numbat",
                             "launchctl", "crontab", "schtasks", "cmd.exe",
                             "xdg-open", "open", "explorer", "ip", "arp",
                             "security", "uv", "curl", "ollama-pull", "open-url", "pwsh-http", "git-remote",
                             "pip-install", "brew-install", "apt-install", "gh-api",
                             "expect", "osascript", "pbcopy", "pbpaste", "lsof", "sw_vers", "secret-tool",
                             "groupadd", "useradd",
                             "pre-action-hook-command", "secret-env-wrapper")

# Spawn sites whose executable is NOT fixed in the code -- the operator's
# configured hook command, the exec wrappers' wrapped argv. No static sweep
# can name the binary, so the surface is the component: each entry must
# resolve to an INVENTORY row (via KNOWN_EXTERNAL_COMPONENTS above) AND the
# file must still carry the marker that proves it spawns. A site that stops
# spawning turns its row into the stale documentation this checker exists to
# prevent, so that is reported too (Codex P2 on PR #1502, 2026-09-28).
DYNAMIC_LAUNCHER_SITES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("pre-action-hook-command", "utils/external_pre_hook.py", ("def _run_command", "subprocess.run(")),
    # the OS-secret-store exec wrappers: the command after `--` is the
    # caller's (a generated launchd/Task Scheduler job or the operator), so
    # the wrapper is the surface (Codex P2 on PR #1637, eleventh round)
    ("secret-env-wrapper", "macos/cyclaw-keychain-env.sh", ('export "$VAR_NAME=$SECRET"', 'exec "$@"')),
    ("secret-env-wrapper", "powershell/CyClaw-CredMan-Env.ps1", ('Set-Item -Path "Env:$EnvVar" -Value $secret',
                                                                  "& $exe @exeArgs")),
)

# Components CyClaw fronts over the network but never spawns: there is no
# spawn site whose marker could prove or disprove them, so they are exempt
# from FIXED_LAUNCHER_SITES by name, with the reason.
FRONTED_SERVICES: dict[str, str] = {
    # Empty since 2026-10-13: ollama lived here until the setup-script sweep
    # found `ollama serve` / `ollama pull` in macos/setup-from-clone.sh (Codex
    # P2 on PR #1637, third round), so it is a FIXED_LAUNCHER_SITES row now.
    # The mechanism stays for the next genuinely never-spawned service.
}

# Spawn sites for every FIXED external binary in KNOWN_EXTERNAL_COMPONENTS:
# (component, repo-relative file, source markers that only exist while that
# file still launches it). T13 warns when a marker disappears, exactly as it
# does for DYNAMIC_LAUNCHER_SITES, and FAILS when a known component has no
# site at all -- the uv retirement of 2026-09-11 was caught by a human, and
# the security(1) site of PR #1632 was missed for a day, because until
# PR #1637 the fixed list was never checked against the tree. Shell and
# PowerShell launchers count: a marker is a text match, not a Python one.
# Every row carries the INVOCATION (the argv literal or the shell command
# line), not only the name's declaration: a default parameter, a
# shutil.which() lookup or an env override survives the removal of the
# call that spawns (Codex P2s on PR #1637, rounds two and three).
# One row per line so verify.sh can delete a row with a line mutation.
FIXED_LAUNCHER_SITES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    # the operator setup script's own gh calls carry the canonical block via the
    # same --export eval the launcher uses; the third marker pins that eval
    ("gh", "macos/setup-from-clone.sh", ("gh auth status >/dev/null", "gh auth login --with-token",
                                         "-m utils.telemetry_kill --export shell",
                                         '[ "$_TELEMETRY_EXPORTED" -eq 1 ]')),
    # gh's functional GitHub calls (category 3), same file, split by call kind
    ("gh-api", "macos/setup-from-clone.sh", ("gh auth status >/dev/null", "gh auth login --with-token")),
    # macOS setup/uninstall helpers (own token-level sweep on PR #1637, eleventh
    # round, after Codex named expect/osascript/pbcopy/pbpaste/secret-tool)
    ("expect", "macos/setup-cyclaw-keys.sh", ("/usr/bin/expect <<EXPECT_EOF",
                                              "spawn -noecho /usr/bin/security add-generic-password")),
    ("osascript", "macos/setup-cyclaw-keys.sh", ('osascript "$scpt" "$secret_file" "$GATE_PORT"',)),
    ("osascript", "macos/setup-cyclaw.sh", ('osascript "$script_file" "$secret_file" "$GATE_PORT"',)),
    ("pbcopy", "macos/setup-cyclaw-keys.sh", ('pbcopy < "$tmp"', "printf '' | pbcopy")),
    ("pbcopy", "macos/setup-cyclaw.sh", ("printf '%s' \"$CYCLAW_API_KEY\" | pbcopy", "printf '' | pbcopy")),
    ("pbpaste", "macos/setup-cyclaw-keys.sh", ('current="$(pbpaste 2>/dev/null || true)"',)),
    ("pbpaste", "macos/setup-cyclaw.sh", ('current="$(pbpaste 2>/dev/null || true)"',)),
    ("lsof", "macos/setup-cyclaw-keys.sh", ('lsof -nP -t -iTCP:"$port" -sTCP:LISTEN',)),
    ("lsof", "macos/uninstall-cyclaw.sh", ('lsof -nP -t -iTCP:"$port" -sTCP:LISTEN',)),
    ("sw_vers", "macos/setup-cyclaw-keys.sh", ("sw_vers -productVersion",)),
    ("sw_vers", "macos/setup-cyclaw.sh", ("sw_vers -productVersion",)),
    ("sw_vers", "macos/setup-from-clone.sh", ("sw_vers -productVersion",)),
    ("secret-tool", "macos/cyclaw-linux-key.sh", ("command -v secret-tool",
                                                  '"$1" lookup service "$_CYCLAW_LINUX_KEY_SERVICE"',
                                                  '"$tool" store --label="$_CYCLAW_LINUX_KEY_LABEL"',
                                                  '"$tool" clear service "$_CYCLAW_LINUX_KEY_SERVICE"')),
    # the container build's package install and non-root user
    ("apt-install", "Dockerfile", ("RUN apt-get update", "apt-get install -y --no-install-recommends")),
    ("groupadd", "Dockerfile", ("RUN groupadd --gid 1000 cyclaw",)),
    ("useradd", "Dockerfile", ("useradd --create-home --uid 1000 --gid cyclaw cyclaw",)),
    ("rclone", "sync/runner.py", ('rclone_bin: str = "rclone"', 'rclone_bin, "copy",', 'rclone_bin, "bisync",')),
    ("rclone", "sync/scheduled.py", ('shutil.which("rclone")', '[binary, "listremotes"]')),
    # the export is the pre-execution protection the Homebrew row claims; it
    # matters when `brew analytics off` fails before the later `brew install`
    ("brew", "macos/setup-from-clone.sh", ("export HOMEBREW_NO_ANALYTICS=1", "brew analytics off >/dev/null")),
    ("git", "scripts/cyclaw-eval-dogfood.py", ('[git, "rev-parse", "HEAD"]',)),
    ("git", "scripts/ensure-githooks.sh", ("git rev-parse --show-toplevel", "git config --local core.hooksPath")),
    ("git", "scripts/install-githooks.sh", ("git config core.hooksPath .githooks",)),
    ("git-remote", ".claude/skills/CyClaw-Sandbox/run_full_verification.py",
     ('[git, "clone", "--depth", "1", "--branch", BRANCH, REPO_URL, "."]',)),
    ("git", ".claude/skills/cyclaw-gotchas/driver.sh", ("git rev-parse --verify -q origin/main",
                                                       "git rev-list --left-right --count origin/main...HEAD")),
    # package-index downloads at install time
    # the installers' export-then-install markers pin the claim that the
    # canonical block reaches pip there (Codex P2 on PR #1637, eleventh round)
    ("pip-install", "macos/install-cyclaw.sh", ('"$VENV_PY" -S -E -m utils.telemetry_kill --export shell',
                                                '"$VENV_PY" -m pip install --upgrade "pip==26.2.2"',
                                                '"$VENV_PY" -m pip install --require-hashes -r')),
    ("pip-install", "powershell/Install-CyClaw.ps1", ('& $VenvPy -S -E -m utils.telemetry_kill --export powershell',
                                                      '& $VenvPy -m pip install --upgrade "pip==26.2.2"',
                                                      '& $VenvPy -m pip install --require-hashes -r')),
    ("pip-install", "Dockerfile", ('pip install --no-cache-dir --upgrade "pip==26.2.2"',
                                   'pip install --no-cache-dir --require-hashes -r locks/requirements-lock-linux.txt')),
    ("pip-install", ".claude/skills/cyclaw-gotchas/driver.sh", ('"$pip" install -q "$@"',
                                                                '"$pip" install -q --retries 1 --timeout 15 "torch==2.14.1+cpu"')),
    ("pip-install", ".claude/skills/CyClaw-Sandbox/verify.sh", ('"$VPY" -m pip install --quiet --upgrade "pip==26.2.2"',
                                                                '"$VPY" -m pip install --quiet --require-hashes -r "locks/requirements-lock-${LOCK_PLATFORM}.txt"')),
    ("brew-install", "macos/setup-from-clone.sh", ("brew install python@3.12",)),
    # the installers' repository acquisition: network git, its own component
    ("git-remote", "macos/setup-cyclaw.sh", ("git clone --branch main --single-branch https://github.com/CGFixIT/CyClaw.git",)),
    ("git-remote", "macos/install-cyclaw.sh", ('git clone --depth 1 "$REPO_URL" "$REPO_DIR"', 'git -C "$REPO_DIR" pull --ff-only --autostash')),
    ("git-remote", "powershell/Install-CyClaw.ps1", ("& git clone --depth 1 $RepoUrl $Repo",
                                                     "& git -C $Repo pull --ff-only")),
    ("openssl", "utils/gen_cert.py", ('shutil.which("openssl")', '"req",')),
    ("openssl", "macos/setup-cyclaw-keys.sh", ('_api_value="$(openssl rand -hex 20)"',)),
    ("openssl", "macos/cyclaw-linux-key.sh", ("openssl rand -hex 20",)),
    ("numbat", "utils/numbat_gate.py", ('DEFAULT_BINARY = "numbat"', 'argv = [binary, "rules", "check"')),
    # the daemon is independent at runtime, but the interactive setup script
    # starts it and pulls the model when the operator says yes
    ("ollama", "macos/setup-from-clone.sh", ("export OLLAMA_HOST=127.0.0.1:11434",
                                             'ollama serve >"$OLLAMA_LOG" 2>&1 &',
                                             "ollama list 2>/dev/null", "ollama --version")),
    # the model pull is registry egress, so it is its own category-3 component
    ("ollama-pull", "macos/setup-from-clone.sh", ('ollama pull "$OLLAMA_MODEL"',)),
    ("launchctl", "sync/scheduler.py", ('[launchctl, "bootout"', '[launchctl, "print"')),
    ("launchctl", "macos/setup-cyclaw-keys.sh", ('launchctl bootout "gui/${uid}/${ROTATE_LABEL}"',
                                                 'launchctl bootout "gui/${uid}/${label}"')),
    ("launchctl", "macos/uninstall-cyclaw.sh", ('launchctl bootout "gui/${uid}/${label}"',)),
    ("crontab", "sync/scheduler.py", ('shutil.which("crontab")', '[crontab, "-l"]', '[crontab, "-"]')),
    ("schtasks", "sync/scheduler.py", ('shutil.which("schtasks")', '[self._schtasks(), "/Delete"')),
    # the generated Task Scheduler job's command is built here: COMSPEC names the
    # interpreter path (the OS-owned variable for cmd.exe, a path resolution like
    # UV_BIN, not a caller-chosen command) and the .cmd launcher is its argument
    ("cmd.exe", "utils/win_schtasks.py", ('command=os.environ.get("COMSPEC", "cmd.exe")',
                                          'arguments=f"/c {bat_quote(str(launcher))}"')),
    ("cmd.exe", "powershell/Uninstall-CyClaw.ps1", ('cmd.exe /c "schtasks.exe /Query', 'cmd.exe /c "schtasks.exe /Delete')),
    ("schtasks", "powershell/Uninstall-CyClaw.ps1", ("Get-Command schtasks.exe", "schtasks.exe /Delete /TN")),
    ("powershell", "utils/win_schtasks.py", ('shutil.which("powershell") or shutil.which("pwsh")',
                                             "ps = powershell or powershell_executable()",
                                             '"-File",\n            wrapper_path,')),
    ("powershell", "powershell/Install-CyClaw.ps1", ('powershell -NoProfile -ExecutionPolicy Bypass -File "%USERPROFILE%',
                                                     '& powershell -NoProfile -ExecutionPolicy Bypass -File')),
    ("xdg-open", "agentic/fsconnect/osutil.py", ('["xdg-open", path]',)),
    ("open", "agentic/fsconnect/osutil.py", ('["open", path]',)),
    ("explorer", "agentic/fsconnect/osutil.py", ('["explorer", path]',)),
    ("ip", "agentic/netconnect/client.py", ("def _neighbor_command(", '"/usr/sbin/ip"')),
    ("arp", "agentic/netconnect/client.py", ("def _neighbor_command(", '"arp.exe"')),
    ("security", "sync/scheduled.py", ('["/usr/bin/security", "find-generic-password"',)),
    ("security", "macos/cyclaw-keychain-env.sh", ('SECURITY_BIN="/usr/bin/security"',
                                                  '"$SECURITY_BIN" find-generic-password')),
    ("security", "macos/cyclaw-keychain-set.sh", ('"$SECURITY_BIN" add-generic-password',)),
    ("security", "macos/setup-cyclaw-keys.sh", ('"$_SECURITY_BIN" find-generic-password',
                                                '"$_SECURITY_BIN" add-generic-password')),
    ("security", "macos/cyclaw-keychain-load.sh", ('"$bin" find-generic-password',)),
    ("security", "macos/uninstall-cyclaw.sh", ('"$SECURITY_BIN" delete-generic-password',)),
    ("uv", "scripts/refresh-runtime-lock.sh", ('uv_bin="${UV_BIN:-uv}"', '"$uv_bin" pip compile')),
    ("uv", "scripts/refresh-ci-locks.sh", ('uv_bin="${UV_BIN:-uv}"', '"$uv_bin" pip compile')),
    ("uv", ".claude/skills/cyclaw-gotchas/driver.sh", ("uv pip install",)),
    # curl: loopback readiness/smoke probes everywhere but one operator-confirmed
    # installer fetch (setup-from-clone.sh); the marker is the call, not a comment
    ("curl", "macos/setup-from-clone.sh", ("curl -fsSL https://ollama.com/install.sh | sh",
                                           "curl -sf --max-time 2 http://127.0.0.1:11434/api/tags")),
    ("curl", "macos/setup-cyclaw.sh", ('curl "${curl_args[@]}" --max-time 2 "$url"',)),
    ("curl", "macos/invoke-cyclaw.sh", ('curl -sf --max-time 2 "$CONSOLE_URL/health"',)),
    ("curl", ".claude/skills/cyclaw-gotchas/driver.sh", ('curl -s --max-time 5 "$BASE/health"',
                                                         'curl -sS --max-time 5 "$HTTPS_PROXY/__agentproxy/status"')),
    ("curl", ".claude/skills/CyClaw-Sandbox/verify.sh", ('curl -sf "$BASE/health"',)),
    ("curl", ".claude/skills/CyClaw-Sandbox/smoke.sh", ('curl -sf "$BASE/health"',)),
    ("curl", ".claude/skills/CyClaw-Sandbox/macos-smoke.sh", ('HTTP_CODE=$(curl -sS -o "$tmp" -w "%{http_code}"',)),
    # the Telegram channel's generated launchd / Task Scheduler health jobs
    ("curl", "telegram/cli.py", ("curl -sf --max-time 5 {health_url} >/dev/null",
                                 'curl.exe -sf --max-time 5 "{health_url}" >nul')),
    # the desktop URL handler: one remote page (the signed Ollama download,
    # offered after the installer pipe is declined) and the loopback console
    ("open-url", "macos/setup-from-clone.sh", ('open "https://ollama.com/download/mac"',)),
    ("open-url", "macos/setup-cyclaw.sh", ('open "$CONSOLE_URL"',)),
    ("open-url", "macos/setup-cyclaw-keys.sh", ('open "$gate"',)),
    ("open-url", "macos/invoke-cyclaw.sh", ('open "$OPEN_URL"', 'xdg-open "$OPEN_URL"')),
    ("open-url", "powershell/Invoke-CyClaw.ps1", ("Start-Process $using:OpenUrl",)),
    # the Windows sandbox smoke suite's HTTP probes (cmdlets, not a binary)
    ("pwsh-http", ".claude/skills/CyClaw-Sandbox/windows-smoke.ps1", ('Invoke-RestMethod -Uri "$Base/health"',
                                                                      'Invoke-WebRequest -Uri "$Base/query"')),
)

# Inventory boundary for agent tooling (owner decision on PR #1637,
# 2026-10-13). The inventory covers CyClaw's runtime, the operator setup and
# launch surfaces (macos/, powershell/, windows/, scripts/, the Dockerfile and
# compose file) and the two sandbox surfaces below, which exercise the gateway
# itself. Every other script under .claude/ -- the session hooks, the skills'
# verify/bootstrap helpers, the babysit-github-pr gh wrappers -- is agent
# tooling that runs on the agent's own machine or sandbox, outside the
# gateway's process tree, and is OUT of this inventory by decision, not by
# oversight: their gh/git calls are not findings and get no rows. T13 fails a
# FIXED_LAUNCHER_SITES row under .claude/ that is not inside one of these
# prefixes, so widening the boundary is a deliberate edit here, never a row
# slipped in during a review round. An entry ending in "/" is a directory
# prefix; any other entry is matched exactly (so "driver.sh.backup" is not
# "driver.sh"). Fixed and dynamic rows are both checked.
SWEPT_AGENT_SURFACES: tuple[str, ...] = (
    ".claude/skills/cyclaw-gotchas/driver.sh",
    ".claude/skills/CyClaw-Sandbox/",
)


def _inside_agent_boundary(rel: str) -> bool:
    """True when a .claude/ site path is one of the swept sandbox surfaces."""
    for allowed in SWEPT_AGENT_SURFACES:
        if allowed.endswith("/"):
            if rel.startswith(allowed):
                return True
        elif rel == allowed:
            return True
    return False


def _repo_relative_problem(root: Path, rel: str) -> str | None:
    """Why *rel* is not a clean repository-relative path, or None when it is.

    Shared by the evidence-url schema and the site-row check: a path is only
    trusted after it is known to be relative, free of '.'/'..' components and
    redundant separators (so prefix matching against SWEPT_AGENT_SURFACES
    cannot be fooled by `.claude/skills/CyClaw-Sandbox/../../hooks/x`), and
    resolved (symlinks followed) to somewhere under the repository root
    (Codex P2 on PR #1637, tenth and eleventh rounds).
    """
    if rel.startswith("/") or "\\" in rel or rel != posixpath.normpath(rel) or ".." in rel.split("/"):
        return "must be a repository-relative path (no absolute path, no '.'/'..' component, no redundant separator)"
    try:
        inside = (root / rel).resolve().is_relative_to(root.resolve())
    except OSError:
        inside = False
    if not inside:
        return "resolves outside the repository"
    return None

_fails: list[dict[str, str]] = []
_warns: list[dict[str, str]] = []


def fail(check: str, detail: str) -> None:
    _fails.append({"check": check, "detail": detail})
    print(f"  FAIL  [{check}] {detail}")


def warn(check: str, detail: str) -> None:
    _warns.append({"check": check, "detail": detail})
    print(f"  WARN  [{check}] {detail}")


def ok(check: str, detail: str) -> None:
    print(f"  ok    [{check}] {detail}")


def info(check: str, detail: str) -> None:
    print(f"  info  [{check}] {detail}")


def _assign_targets(node: ast.stmt) -> list[ast.expr]:
    """Uniform target list for both ``x = ...`` and annotated ``x: T = ...``."""
    if isinstance(node, ast.Assign):
        return node.targets
    if isinstance(node, ast.AnnAssign) and node.value is not None:
        return [node.target]
    return []


def _load_literal(path: Path, name: str):
    """AST-parse one module-level literal without importing the module.

    Never imports utils.telemetry_kill (whose import mutates os.environ);
    handles both plain and annotated assignments.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            for tgt in _assign_targets(node):
                if isinstance(tgt, ast.Name) and tgt.id == name:
                    return ast.literal_eval(node.value)
    raise ValueError(f"{name} assignment not found in {path}")


def _diff_mapping(check: str, label: str, actual: dict, expected: dict) -> bool:
    """FAIL on any missing / extra / value-mismatched pair; True when exact."""
    problems: list[str] = []
    for key, want in expected.items():
        if key not in actual:
            problems.append(f"missing {key}")
        elif actual[key] != want:
            problems.append(f"{key}: expected {want!r}, production has {actual[key]!r}")
    for key in actual.keys() - expected.keys():
        problems.append(f"unexpected extra key {key} (classify it here AND in the inventory)")
    if problems:
        fail(check, f"{label} disagrees with the independent oracle -- " + "; ".join(sorted(problems)))
        return False
    return True


def check_shapes(kill, update, creds, otel_cfg) -> None:
    bad = []
    if not isinstance(kill, dict) or not kill or any(not isinstance(v, str) for v in kill.values()):
        bad.append("TELEMETRY_KILL must be a non-empty dict[str, str]")
    if not isinstance(update, dict) or any(not isinstance(v, str) for v in update.values()):
        bad.append("UPDATE_CHECK_OPT_OUT must be a dict[str, str]")
    if not isinstance(creds, tuple) or not isinstance(otel_cfg, tuple):
        bad.append("_TRACING_CREDENTIALS / _OTEL_DECLARATIVE_CONFIG must be tuples")
    if bad:
        fail("T1", "; ".join(bad))
    else:
        ok("T1", f"production structures parse ({len(kill)} telemetry, {len(update)} update-check, "
                 f"{len(creds) + len(otel_cfg)} scrubbed)")


def check_value_oracle(kill: dict[str, str], update: dict[str, str]) -> None:
    good = _diff_mapping("T2", "TELEMETRY_KILL", kill, EXPECTED_TELEMETRY_KILL)
    good &= _diff_mapping("T2", "UPDATE_CHECK_OPT_OUT", update, EXPECTED_UPDATE_CHECK)
    if good:
        ok("T2", f"every name -> value pair matches the independent oracle "
                 f"({len(EXPECTED_TELEMETRY_KILL)} + {len(EXPECTED_UPDATE_CHECK)} pairs; "
                 f"{sorted(INERT_LEGACY_MARKERS)} counted as inert markers, not protection)")


def check_scrub_oracle(creds: tuple[str, ...], otel_cfg: tuple[str, ...]) -> None:
    actual = set(creds) | set(otel_cfg)
    missing = EXPECTED_SCRUBBED - actual
    extra = actual - EXPECTED_SCRUBBED
    if missing or extra:
        fail("T3", f"scrub set disagrees with oracle -- missing: {sorted(missing)}; extra: {sorted(extra)}")
        return
    declarative = {"OTEL_CONFIG_FILE", "OTEL_EXPERIMENTAL_CONFIG_FILE"}
    if not declarative <= set(otel_cfg):
        fail("T3", "the two declarative-OTel config names must live in _OTEL_DECLARATIVE_CONFIG "
                   f"(found {sorted(otel_cfg)}) -- they outrank the SDK-disable values")
        return
    ok("T3", f"all {len(EXPECTED_SCRUBBED)} scrubbed names present, declarative-config pair included")


def check_staleness(source: str, today: date) -> None:
    dates = sorted({date.fromisoformat(d) for d in _VERIFIED_DATE_RE.findall(source)})
    if not dates:
        warn("T4", "no 'Verified YYYY-MM-DD' stamp found in utils/telemetry_kill.py")
    else:
        oldest = dates[0]
        age = (today - oldest).days
        if age > STALE_AFTER_DAYS:
            warn("T4", f"oldest 'Verified' stamp {oldest.isoformat()} is {age}d old "
                       f"(threshold {STALE_AFTER_DAYS}d) -- re-run the live vendor sweep")
        else:
            ok("T4", f"oldest 'Verified' stamp {oldest.isoformat()} ({age}d old, within {STALE_AFTER_DAYS}d)")
    stale_rows = []
    for row in INVENTORY:
        reviewed = date.fromisoformat(str(row["reviewed"]))
        if (today - reviewed).days > STALE_AFTER_DAYS:
            stale_rows.append(f"{row['name']} ({row['reviewed']})")
    if stale_rows:
        warn("T4", f"inventory row(s) past the {STALE_AFTER_DAYS}d review window: {', '.join(stale_rows)}")
    else:
        ok("T4", f"all {len(INVENTORY)} inventory rows reviewed within {STALE_AFTER_DAYS}d")


def _parse_requirement_names(lines: list[str]) -> dict[str, str]:
    req_re = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*==\s*([^\s;,#]+)")
    out: dict[str, str] = {}
    for line in lines:
        m = req_re.match(line)
        if m:
            out[re.sub(r"[-_.]+", "-", m.group(1)).lower()] = m.group(2)
    return out


def _load_pyproject_deps(pyproject_path: Path) -> dict[str, str]:
    import tomllib

    with pyproject_path.open("rb") as fh:
        data = tomllib.load(fh)
    groups: list[list[str]] = [data.get("project", {}).get("dependencies", [])]
    groups.extend(data.get("project", {}).get("optional-dependencies", {}).values())
    # [build-system].requires is an install surface too: `pip install -e .`
    # and every wheel build resolve it. Until 2026-09-28 (Codex P2 on PR
    # #1502) this loader skipped it, so replacing hatchling with an
    # unclassified backend left strict T13 green.
    groups.append(data.get("build-system", {}).get("requires", []))
    return _parse_requirement_names([e for g in groups for e in g])


def check_vendor_pin_drift(root: Path) -> None:
    pyproject = root / "pyproject.toml"
    constraints = root / "constraints.txt"
    if not pyproject.exists():
        warn("T5", f"{pyproject} not found -- skipped")
        return
    try:
        current = _load_pyproject_deps(pyproject)
    except Exception as exc:  # noqa: BLE001 -- report, don't crash the checker
        warn("T5", f"could not parse {pyproject}: {exc}")
        return
    if constraints.exists():
        # constraints-only pins (e.g. langsmith, a deepagents transitive) are
        # part of the verified surface too -- pyproject alone missed the one
        # package the whole tracing block defends against.
        for name, ver in _parse_requirement_names(constraints.read_text(encoding="utf-8").splitlines()).items():
            current.setdefault(name, ver)
    drifted = []
    for vendor, baseline in LAST_VERIFIED_VENDOR_PINS.items():
        pin = current.get(vendor)
        if pin is None:
            info("T5", f"{vendor} not pinned in pyproject/constraints (transitive or removed) -- skipped")
        elif pin != baseline:
            drifted.append(f"{vendor}: verified {baseline} -> now pinned {pin}")
    if drifted:
        for d in drifted:
            warn("T5", f"vendor pin drifted since last verification -- {d}; re-check its telemetry docs")
    else:
        ok("T5", f"all {len(LAST_VERIFIED_VENDOR_PINS)} verified vendors unchanged")


def report_transitive_vendor_versions() -> None:
    for name in TRANSITIVE_VENDORS_TO_REPORT:
        try:
            version = metadata.version(name)
        except metadata.PackageNotFoundError:
            info("T6", f"{name} not installed here -- skipped (normal in a fresh clone)")
            continue
        info("T6", f"{name} installed version: {version} -- cross-check against the last live-search notes")


def check_embeddings_conditional_wiring(embeddings_path: Path) -> None:
    if not embeddings_path.exists():
        fail("T7", f"{embeddings_path} not found")
        return
    source = embeddings_path.read_text(encoding="utf-8")
    needed = ("_model_offline_eligible", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "try_to_load_from_cache")
    missing = [n for n in needed if n not in source]
    if missing:
        fail("T7", f"retrieval/embeddings.py lost conditional-offline symbol(s): {missing}")
        return
    ok("T7", "retrieval/embeddings.py still wires the conditional HF Hub offline check")


_EXPORT_LINE_RE = re.compile(r"^export ([A-Z][A-Z0-9_]*)=(.*)$")
_SECTION_MARKERS = ("--- 1. Unconditional telemetry kill",
                    "--- 2. Ancillary update-check opt-outs",
                    "--- 3. Conditional strict-offline")


def check_reference_env_file(env_path: Path) -> None:
    """Format + value contract for the reference .env -- FAIL class, not WARN.

    Every non-comment line must be exactly ``export NAME=value`` (no bare
    KEY=value -- a sourced bare assignment never reaches a child process);
    duplicates and malformed lines are rejected; the three section markers
    must exist; and every documented value must match the oracles exactly.
    """
    if not env_path.exists():
        fail("T8", f"{env_path} not found")
        return
    text = env_path.read_text(encoding="utf-8")
    for marker in _SECTION_MARKERS:
        if marker not in text:
            fail("T8", f"section marker missing from {env_path.name}: {marker!r}")
            return
    documented: dict[str, str] = {}
    problems: list[str] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _EXPORT_LINE_RE.match(line)
        if not m:
            problems.append(f"line {lineno} is not `export NAME=value`: {raw!r}")
            continue
        name, value = m.group(1), m.group(2)
        if name in documented:
            problems.append(f"duplicate export of {name} (line {lineno})")
            continue
        documented[name] = value
    if problems:
        fail("T8", f"{env_path.name} format violations -- " + "; ".join(problems))
        return
    # The shell-only names come from their named set above -- the set IS the
    # contract for section 2's tail, not documentation beside it. Both
    # shell-only names are "1"-valued by their vendors' conventions. The
    # conditional strict-offline pair is different: it must appear COMMENTED
    # ("# export NAME=1"), never active -- `source` cannot pick sections, so
    # an active pair would break a fresh install's one-time bootstrap
    # download (Codex P2).
    expected_values = {
        **EXPECTED_TELEMETRY_KILL,
        **EXPECTED_UPDATE_CHECK,
        **dict.fromkeys(sorted(SHELL_ONLY_ENV_KEYS), "1"),
    }
    for name in sorted(CONDITIONAL_OFFLINE_PAIR):
        if f"# export {name}=1" not in text:
            fail("T8", f"{env_path.name} must ship the strict-offline pair commented "
                       f"('# export {name}=1'); an active export breaks first-run bootstrap")
            return
        if name in documented:
            fail("T8", f"{env_path.name} exports {name} actively -- the strict-offline "
                       "pair must stay commented (source cannot pick sections)")
            return
    mismatched = [f"{k}: doc has {documented[k]!r}, oracle says {v!r}"
                  for k, v in expected_values.items() if k in documented and documented[k] != v]
    missing = sorted(set(expected_values) - set(documented))
    extra = sorted(set(documented) - set(expected_values))
    if mismatched or missing or extra:
        fail("T8", f"{env_path.name} drifted -- missing: {missing}; extra: {extra}; " + "; ".join(mismatched))
        return
    ok("T8", f"{env_path.name}: export-format, no duplicates, all {len(expected_values)} values exact")


def check_helper_wiring(kill_source: str) -> None:
    """The pure builder exists and both enforcement paths share one core."""
    tree = ast.parse(kill_source)
    funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    missing = [n for n in ("build_telemetry_safe_env", "apply_telemetry_kill",
                           "scheduler_env_overlay", "_enforce") if n not in funcs]
    if missing:
        fail("T9", f"utils/telemetry_kill.py is missing function(s): {missing}")
        return
    def calls_enforce(fn: ast.FunctionDef) -> bool:
        return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_enforce"
                   for n in ast.walk(fn))
    drifting = [n for n in ("build_telemetry_safe_env", "apply_telemetry_kill")
                if not calls_enforce(funcs[n])]
    if drifting:
        fail("T9", f"parent/child enforcement can drift: {drifting} no longer call the shared _enforce core")
        return
    ok("T9", "build_telemetry_safe_env + apply_telemetry_kill share the _enforce core; "
             "scheduler_env_overlay present")


def _parse_dockerfile_env(text: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    # join line continuations, then pull KEY=value / KEY="value" tokens from ENV lines
    joined = text.replace("\\\n", " ")
    for line in joined.splitlines():
        line = line.strip()
        if not line.startswith("ENV "):
            continue
        for m in re.finditer(r'([A-Za-z_][A-Za-z0-9_]*)=("(?:[^"]*)"|\S*)', line[4:]):
            value = m.group(2)
            if value.startswith('"') and value.endswith('"'):
                value = value[1:-1]
            pairs[m.group(1)] = value
    return pairs


def _parse_compose_environment(text: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    in_env = False
    base_indent = None
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("environment:"):
            in_env = True
            base_indent = len(raw) - len(raw.lstrip())
            continue
        if in_env:
            indent = len(raw) - len(raw.lstrip())
            if stripped and indent <= (base_indent or 0):
                in_env = False
                continue
            if stripped.startswith("- ") and "=" in stripped:
                name, _, value = stripped[2:].partition("=")
                pairs[name.strip()] = value
    return pairs


# Env markers that no code reads. Each was removed because it implied a control
# the process does not have; setting one again would bring back that false signal.
_RETIRED_DOCKER_MARKERS = {
    "CYCLAW_TELEMETRY_KILL": "removed by issue #1135; the real canonical values replace it",
    "CYCLAW_OFFLINE": "removed by issue #1853; offline posture is app.mode plus user_confirmed_online",
}


def check_docker_delivery(root: Path) -> None:
    for label, path, parser in (("Dockerfile", root / "Dockerfile", _parse_dockerfile_env),
                                ("docker-compose.yml", root / "docker-compose.yml", _parse_compose_environment)):
        if not path.exists():
            warn("T10", f"{label} not found -- skipped")
            continue
        pairs = parser(path.read_text(encoding="utf-8"))
        retired = [name for name in _RETIRED_DOCKER_MARKERS if name in pairs]
        if retired:
            for name in retired:
                fail("T10", f"{label} still sets {name} -- read by no code, {_RETIRED_DOCKER_MARKERS[name]}")
            continue
        wrong = [f"{k}: {label} has {pairs.get(k)!r}, oracle says {v!r}"
                 for k, v in {**EXPECTED_TELEMETRY_KILL, **EXPECTED_UPDATE_CHECK}.items()
                 if pairs.get(k) != v]
        if wrong:
            fail("T10", f"{label} does not deliver the canonical env -- " + "; ".join(sorted(wrong)[:6])
                 + (f" (+{len(wrong) - 6} more)" if len(wrong) > 6 else ""))
        else:
            ok("T10", f"{label} delivers every canonical pair before interpreter start")


def check_launcher_delivery(root: Path) -> None:
    # The -S -E flags are part of the contract: the helper interpreter must
    # not run site init (a venv sitecustomize/.pth hook would fire before the
    # module emits the safe values) and must ignore ambient PYTHONPATH.
    expectations = (
        ("macos/invoke-cyclaw.sh", ("-S -E -m utils.telemetry_kill --export shell",)),
        ("powershell/Invoke-CyClaw.ps1", ("-S -E -m utils.telemetry_kill --export powershell",)),
        ("powershell/Install-CyClaw.ps1", ('set "POWERSHELL_TELEMETRY_OPTOUT=1"',
                                           'set "POWERSHELL_UPDATECHECK=Off"')),
    )
    all_ok = True
    for rel, needles in expectations:
        path = root / rel
        if not path.exists():
            warn("T11", f"{rel} not found -- skipped")
            all_ok = False
            continue
        text = path.read_text(encoding="utf-8")
        for needle in needles:
            if needle not in text:
                fail("T11", f"{rel} no longer carries {needle!r} -- launcher env delivery regressed")
                all_ok = False
    if all_ok:
        ok("T11", "launchers export the canonical block; cmd shim sets the pwsh opt-outs pre-launch")


# Source patterns that programmatically re-enable what the env pins off.
# Swept over first-party runtime code only -- tests, docs, skills, and the
# vendored tree legitimately mention these names.
_BYPASS_PATTERNS = (
    "enable_telemetry_events",
    "set_tracer_provider(",
    "OTLPSpanExporter(",
    "TracerProvider(",
    "LangChainTracer(",
)
_BYPASS_SKIP_PARTS = ("tests", ".claude", ".codex", "docs", "vendor", "__pycache__")
# Files that must keep referencing the safe-env builders -- the "subprocess
# env= that drops the canonical map" half of the sweep, expressed positively
# so it cannot false-positive on unrelated env= usage.
_MUST_REFERENCE = (
    ("utils/child_environment.py", "build_telemetry_safe_env"),
    ("sync/cli.py", "child_environment"),
    ("sync/scheduler.py", "scheduler_env_overlay"),
    ("telegram/cli.py", "scheduler_env_overlay"),
    ("opentweet/cli.py", "scheduler_env_overlay"),
    ("agentic/fsconnect/cli.py", "scheduler_env_overlay"),
    ("macos/generate_service_plist.py", "scheduler_env_overlay"),
    ("windows/generate_service_task.py", "scheduler_env_overlay"),
)


def check_programmatic_bypasses(root: Path) -> None:
    hits: list[str] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if any(part in _BYPASS_SKIP_PARTS for part in rel.parts):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for pattern in _BYPASS_PATTERNS:
            for lineno, line in enumerate(text.splitlines(), start=1):
                stripped = line.strip()
                if pattern in stripped and not stripped.startswith("#"):
                    hits.append(f"{rel}:{lineno} {pattern}")
    if hits:
        fail("T12", "programmatic telemetry re-enable found in runtime code: " + "; ".join(hits))
    else:
        ok("T12", f"no programmatic bypass patterns in runtime code ({len(_BYPASS_PATTERNS)} patterns swept)")
    dropped = []
    for rel, symbol in _MUST_REFERENCE:
        path = root / rel
        if path.exists() and symbol not in path.read_text(encoding="utf-8"):
            dropped.append(f"{rel} no longer references {symbol}")
    if dropped:
        fail("T12", "a child-env builder dropped the canonical map: " + "; ".join(dropped))
    else:
        ok("T12", f"all {len(_MUST_REFERENCE)} child-env builders still route through the canonical helpers")


def _parse_environment_yml_names(path: Path) -> set[str]:
    names: set[str] = set()
    if not path.exists():
        return names
    req_re = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")
    for raw in path.read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if s.startswith("- ") and not s.startswith("- pip:") and "=" in s:
            # channel entries ("- conda-forge") carry no version spec -- skip
            m = req_re.match(s[2:])
            if m:
                names.add(re.sub(r"[-_.]+", "-", m.group(1)).lower())
    return names


def check_classification_inventory(root: Path, strict: bool) -> None:
    # -- schema validation -------------------------------------------------
    schema_problems: list[str] = []
    known_controls = {**EXPECTED_TELEMETRY_KILL, **EXPECTED_UPDATE_CHECK}
    names = set()
    for row in INVENTORY:
        name = str(row.get("name"))
        names.add(name)
        cat = row.get("category")
        if cat not in (1, 2, 3, 4, 5):
            schema_problems.append(f"{name}: category must be 1-5, got {cat!r}")
            continue
        controls = row.get("controls")
        if not isinstance(controls, dict):
            schema_problems.append(f"{name}: controls must be a dict")
            continue
        if cat in (3, 4, 5) and controls:
            schema_problems.append(f"{name}: category-{cat} rows must not invent controls, got {sorted(controls)}")
        if cat in (1, 2):
            for key, value in controls.items():
                if key in INERT_LEGACY_MARKERS:
                    schema_problems.append(f"{name}: {key} is an inert legacy marker and cannot "
                                           "be counted as a control")
                elif known_controls.get(key) != value:
                    schema_problems.append(f"{name}: control {key}={value!r} is not in the canonical oracles")
        for field in ("url", "versions", "enforcement", "scope", "reviewed", "evidence"):
            if not str(row.get(field, "")).strip():
                schema_problems.append(f"{name}: missing field {field}")
        # a repo-relative evidence source must exist: a row pointing at a file
        # nobody can open is the stale documentation this checker exists to
        # prevent (Codex P2 on PR #1637, fourth round: docs/setup-guide.md)
        url = str(row.get("url", "")).strip()
        if url and not url.startswith(("http://", "https://")):
            # repository-relative only (shape + resolved location, see
            # _repo_relative_problem), then it must exist
            problem = _repo_relative_problem(root, url)
            if problem:
                schema_problems.append(f"{name}: url {url!r} {problem}")
            elif not (root / url).exists():
                schema_problems.append(f"{name}: url {url!r} is a repo path that does not exist")
    # category-2 rows with EMPTY controls are the documented shell-only pair;
    # they must say so in their enforcement text.
    for row in INVENTORY:
        if row["category"] == 2 and not row["controls"] and "shell-only" not in str(row["enforcement"]):
            schema_problems.append(f"{row['name']}: control-less category-2 row must document shell-only delivery")
    if schema_problems:
        fail("T13", "inventory schema violations -- " + "; ".join(schema_problems))
    else:
        by_cat = {c: sum(1 for r in INVENTORY if r["category"] == c) for c in (1, 2, 3, 4, 5)}
        ok("T13", f"inventory schema valid: {len(INVENTORY)} rows "
                  f"(cat1={by_cat[1]} cat2={by_cat[2]} cat3={by_cat[3]} cat4={by_cat[4]} cat5={by_cat[5]})")

    # -- surface sweep: every declared component must resolve to a row -----
    components: set[str] = set()
    try:
        components |= set(_load_pyproject_deps(root / "pyproject.toml"))
    except Exception as exc:  # noqa: BLE001
        warn("T13", f"could not parse pyproject.toml for the sweep: {exc}")
    for manifest in ("requirements.txt", "constraints.txt"):
        path = root / manifest
        if path.exists():
            components |= set(_parse_requirement_names(path.read_text(encoding="utf-8").splitlines()))
    components |= _parse_environment_yml_names(root / "environment.yml")
    components |= set(KNOWN_EXTERNAL_COMPONENTS)
    components.discard("cyclaw")
    # an alias is only a classification if its target row exists: a typo in
    # the target must not read as "classified" (Codex P2 on PR #1637)
    bad_aliases = sorted(f"{k} -> {v!r}" for k, v in INVENTORY_ALIASES.items() if v not in names)
    if bad_aliases:
        fail("T13", f"alias target(s) name no inventory row: {bad_aliases}")
    unclassified = sorted(
        c for c in components
        if INVENTORY_ALIASES.get(c, c) not in names
    )
    if unclassified:
        msg = (f"unclassified component(s) -- every dependency/executable needs an egress category: "
               f"{unclassified}")
        if strict:
            fail("T13", msg)
        else:
            warn("T13", msg)
    else:
        ok("T13", f"all {len(components)} declared components resolve to a classification row")
    # -- dynamic launchers: the surface must still exist for its row to be true
    for component, rel, markers in DYNAMIC_LAUNCHER_SITES:
        if _repo_relative_problem(root, rel):
            continue  # reported as a FAIL below; never read a path that could escape the root
        path = root / rel
        if not path.exists():
            warn("T13", f"dynamic launcher {component!r}: {rel} is missing -- if the launcher was removed, "
                        "retire its alias and inventory row; if it moved, update DYNAMIC_LAUNCHER_SITES")
            continue
        text = path.read_text(encoding="utf-8")
        gone = [m for m in markers if m not in text]
        if gone:
            warn("T13", f"dynamic launcher {component!r}: {rel} no longer carries {gone} -- the site may "
                        "have stopped spawning, so its inventory row would document a surface that no "
                        "longer exists; retire or re-point it")
        else:
            ok("T13", f"dynamic launcher {component!r} still spawns from {rel} (row present)")
    # -- fixed launchers: every known binary must name a site, and the site
    #    must still carry its marker (Codex P2 on PR #1637)
    dynamic_names = {component for component, _rel, _markers in DYNAMIC_LAUNCHER_SITES}
    fixed_names = {component for component, _rel, _markers in FIXED_LAUNCHER_SITES}
    unsited = sorted(
        c for c in KNOWN_EXTERNAL_COMPONENTS
        if c not in fixed_names and c not in dynamic_names and c not in FRONTED_SERVICES
    )
    if unsited:
        fail("T13", f"known external component(s) with no spawn-site row: {unsited} -- add a "
                    "FIXED_LAUNCHER_SITES row (or FRONTED_SERVICES with the reason), else the "
                    "classification can never go stale")
    stray = sorted(c for c in fixed_names | dynamic_names | set(FRONTED_SERVICES)
                   if c not in KNOWN_EXTERNAL_COMPONENTS)
    if stray:
        fail("T13", f"spawn-site row(s) for a component KNOWN_EXTERNAL_COMPONENTS does not name: {stray} -- "
                    "a site row alone never enters the classification sweep")
    # -- site paths must be clean repository-relative paths BEFORE the
    #    boundary prefix test or the marker read trusts them: a '..' hop or an
    #    absolute path would otherwise pass `startswith` and then read a file
    #    outside the surface (Codex P2 on PR #1637, eleventh round)
    bad_sites = sorted({f"{rel} ({problem})" for _c, rel, _m in (*FIXED_LAUNCHER_SITES, *DYNAMIC_LAUNCHER_SITES)
                        if (problem := _repo_relative_problem(root, rel))})
    if bad_sites:
        fail("T13", f"site row path(s) that are not clean repository-relative paths: {bad_sites} -- the "
                    "boundary and marker checks only run on paths that cannot escape the repository")
    # -- agent-tooling boundary: a .claude/ site must be one of the swept
    #    sandbox surfaces (owner decision, PR #1637); anything else under
    #    .claude/ is out of the inventory and the row itself is the error
    outside = sorted({rel for _c, rel, _m in (*FIXED_LAUNCHER_SITES, *DYNAMIC_LAUNCHER_SITES)
                      if rel.startswith(".claude/") and not _inside_agent_boundary(rel)})
    if outside:
        fail("T13", f"site row(s) under .claude/ outside the agent-tooling boundary: {outside} -- agent "
                    "tooling is out of this inventory by owner decision; widen SWEPT_AGENT_SURFACES "
                    "deliberately or drop the row")
    fixed_missing = 0
    for component, rel, markers in FIXED_LAUNCHER_SITES:
        if _repo_relative_problem(root, rel):
            fixed_missing += 1
            continue  # already a FAIL above; never read a path that could escape the root
        path = root / rel
        if not path.exists():
            fixed_missing += 1
            warn("T13", f"fixed launcher {component!r}: {rel} is missing -- if the spawn site was removed, "
                        "drop this row (and, when it was the last one, the alias and KNOWN_EXTERNAL_COMPONENTS "
                        "entry); if it moved, re-point it")
            continue
        text = path.read_text(encoding="utf-8")
        gone = [m for m in markers if m not in text]
        if gone:
            fixed_missing += 1
            warn("T13", f"fixed launcher {component!r}: {rel} no longer carries {gone} -- the site may have "
                        "stopped spawning it, so the classification would describe a binary nobody runs; "
                        "retire or re-point the row")
    if not fixed_missing:
        ok("T13", f"all {len(FIXED_LAUNCHER_SITES)} fixed launcher sites still carry their spawn markers "
                  f"({len(fixed_names)} binaries; {sorted(FRONTED_SERVICES)} fronted, never spawned)")
    for name in UNBOUNDED_TELEMETRY_CAPABLE:
        # Recorded review findings (issue #1135): bounding these is a
        # dependency decision, not a checker fix, so an unbound one is
        # reported every run rather than failing it. Consulting the manifests
        # instead of asserting the list is what keeps this honest in both
        # directions -- a name that gains a bound stops being reported, and
        # one that loses it starts again. A NEW unclassified name still trips
        # the sweep above.
        if name == "onnxruntime":
            _check_ort_floor(root)
            continue
        _report_transitive_bound(name, _pins_by_surface(root, name))


# Install surfaces with independent resolvers. A pin on one says nothing about
# the others, so every pin question is asked per surface. REQUIRED surfaces are
# the ones CyClaw ships and CI exercises; conda is tracked but its gap is a
# standing acknowledgement rather than a per-run failure.
_PIP_SURFACE = "pip (requirements/constraints)"
_WHEEL_SURFACE = "wheel / `pip install -e .` (pyproject.toml metadata)"
_CONDA_SURFACE = "conda (environment.yml)"
_REQUIRED_PIN_SURFACES = (_PIP_SURFACE, _WHEEL_SURFACE)


def _unconditional_pin(entries: list[str], name: str) -> str | None:
    """Exact pin for ``name`` in ``entries``, or None if absent OR marker-scoped.

    The single place that answers "does this entry actually bind the version
    everywhere we care about?". It exists because the marker hole was fixed for
    pyproject.toml first and left open on the pip manifests -- constraints and
    requirements files use requirement-specifier syntax too, so they carry
    markers just the same. Two copies of this rule meant only one of them got
    fixed.

    ``_parse_requirement_names`` stops the version at the ``;`` and discards
    the rest, so ``onnxruntime==1.29.0; sys_platform == 'win32'`` looks global
    while pip skips it entirely on macOS and Linux -- the platforms the ONNX
    floor exists to protect. Markers are not evaluated (this checker is
    deliberately stdlib-only and runs before install); any marker at all
    disqualifies the pin as unconditional coverage.
    """
    for entry in entries:
        if not isinstance(entry, str):
            continue
        head, _, marker = entry.partition(";")
        found = _parse_requirement_names([head]).get(name)
        if found is None:
            continue
        return None if marker.strip() else found
    return None


def _base_dependency_pin(pyproject: Path, name: str) -> str | None:
    """Exact, UNCONDITIONAL pin for ``name`` in ``project.dependencies``.

    Two things a naive lookup gets wrong, both of which read as coverage the
    default wheel install does not have:

    * Optional-dependency groups are not installed by a bare ``pip install``,
      so a pin that lives only in an extra is not wheel coverage.
    * An environment marker scopes the pin. ``_parse_requirement_names`` stops
      the version at the ``;`` and discards the rest, so
      ``onnxruntime==1.29.0; sys_platform == 'win32'`` looked global -- while
      macOS and Linux, the platforms this floor exists to protect, would get
      only chromadb's ``>=1.14.1``. Markers are not evaluated here (this
      checker is deliberately stdlib-only and runs before install); any marker
      at all disqualifies the pin as unconditional coverage.
    """
    try:
        import tomllib

        with pyproject.open("rb") as fh:
            data = tomllib.load(fh)
    except Exception:  # noqa: BLE001 - an unparseable manifest is not a bound
        return None
    entries = data.get("project", {}).get("dependencies", [])
    if not isinstance(entries, list):
        return None
    return _unconditional_pin(entries, name)


def _pins_by_surface(root: Path, name: str) -> dict[str, str | None]:
    """Exact pinned version of ``name`` on each install surface, independently.

    Returning the first match found anywhere is what the ONNX path was split
    up to avoid: a pin on one surface then vouches for surfaces its resolver
    never touches. The conda environment can pin a package with either conda's
    single equals sign or pip's double equals sign in its pip subsection.
    """
    pip_pin: str | None = None
    for manifest in ("constraints.txt", "requirements.txt"):
        path = root / manifest
        if path.exists() and pip_pin is None:
            # Same rule as the wheel surface: constraints and requirements
            # files use requirement-specifier syntax, so a marker-scoped pin
            # here binds nothing on the platforms this floor protects.
            pip_pin = _unconditional_pin(path.read_text(encoding="utf-8").splitlines(), name)

    wheel_pin: str | None = None
    pyproject = root / "pyproject.toml"
    if pyproject.exists():
        # BASE dependencies only. _load_pyproject_deps merges project.dependencies
        # with every optional-dependencies group, so a pin living only in an extra
        # (say `guardrails`) read as wheel coverage -- but a default wheel install
        # selects no extras, leaving chromadb's loose >=1.14.1 authoritative.
        wheel_pin = _base_dependency_pin(pyproject, name)

    conda_pin: str | None = None
    env_path = root / "environment.yml"
    if env_path.exists():
        match = re.search(
            rf"^[ \t]*-[ \t]*{re.escape(name)}[ \t]*={{1,2}}[ \t]*([0-9][^ \t#;\r\n]*)[ \t]*(?:#.*)?$",
            env_path.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        conda_pin = match.group(1) if match else None

    return {_PIP_SURFACE: pip_pin, _WHEEL_SURFACE: wheel_pin, _CONDA_SURFACE: conda_pin}


def _ort_floor_verdict(surface: str, pinned: str | None) -> None:
    """Report one install surface against the ONNX telemetry-control floor.

    A missing pin on a REQUIRED surface fails: this floor is a security
    control, and reporting its removal as info() left the checker silent while
    both shipped surfaces could resolve below it. The conda gap stays info --
    it is acknowledged and unbounded upstream, not a regression to catch.
    """
    floor = ".".join(str(part) for part in ORT_TELEMETRY_ENV_FLOOR)
    if pinned is None:
        message = (f"{surface}: no onnxruntime floor -- chromadb asks only for >=1.14.1, so this "
                   f"surface can resolve below {floor} where ORT_DISABLE_TELEMETRY does not yet "
                   "govern the non-Windows 1DS path")
        if surface in _REQUIRED_PIN_SURFACES:
            fail("T13", message)
        else:
            info("T13", message)
        return
    try:
        parts = [int(part) for part in pinned.split(".")[:3]]
        # Pad to three components: a two-part pin like "1.29" would otherwise
        # compare as (1, 29) < (1, 29, 0) and fail a version that clears the floor.
        parsed = tuple(parts + [0] * (3 - len(parts)))
    except ValueError:
        warn("T13", f"{surface}: onnxruntime pin {pinned!r} is not a parseable version")
        return
    if parsed < ORT_TELEMETRY_ENV_FLOOR:
        fail("T13", f"{surface}: onnxruntime pinned {pinned}, below the {floor} floor where "
                    "ORT_DISABLE_TELEMETRY starts governing the non-Windows 1DS path -- "
                    "the env half of the ONNX control is inert on macOS/Linux at this pin")
        return
    ok("T13", f"{surface}: onnxruntime pinned {pinned} (>= {floor})")


def _check_ort_floor(root: Path) -> None:
    """Verify the ONNX floor on EACH install surface independently."""
    for surface, pinned in _pins_by_surface(root, "onnxruntime").items():
        _ort_floor_verdict(surface, pinned)


def _report_transitive_bound(name: str, pins: dict[str, str | None]) -> None:
    """Report a telemetry-capable transitive's bound, per surface.

    A pin on one surface must not read as coverage everywhere: naming the
    surfaces that remain unbounded is the difference between "pinned" and
    "pinned where it happens to be looked for".
    """
    unbounded = [surface for surface, pinned in pins.items() if pinned is None]
    if len(unbounded) == len(pins):
        info("T13", f"telemetry-capable transitive {name!r} has no version bound in any manifest -- "
                    "standing review finding (its telemetry contract can change under CyClaw silently)")
        return
    pinned_desc = ", ".join(f"{s}={v}" for s, v in pins.items() if v is not None)
    if unbounded:
        info("T13", f"telemetry-capable transitive {name!r} is pinned on some surfaces only "
                    f"({pinned_desc}); still unbounded on: {', '.join(unbounded)}")
        return
    ok("T13", f"telemetry-capable transitive {name!r} pinned on every surface ({pinned_desc})")


def check_onnx_seams(root: Path) -> None:
    helper = root / "utils" / "onnx_telemetry.py"
    if not helper.exists():
        fail("T14", "utils/onnx_telemetry.py missing -- the ONNX API half of the suppression is gone")
        return
    text = helper.read_text(encoding="utf-8")
    if "disable_telemetry_events" not in text or "getattr" not in text:
        fail("T14", "utils/onnx_telemetry.py no longer performs the getattr-guarded "
                    "disable_telemetry_events call")
        return
    missing = [rel for rel in ("retrieval/vector_store.py", "guardrails/integration.py")
               if "suppress_onnx_telemetry" not in (root / rel).read_text(encoding="utf-8")]
    if missing:
        fail("T14", f"ONNX load seam(s) no longer call suppress_onnx_telemetry: {missing}")
        return
    ok("T14", "ONNX env+API suppression wired at both load seams")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--repo-root", type=Path, default=None)
    p.add_argument("--strict", action="store_true",
                   help="treat WARN as failure (exit 2 on any warning)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--as-of", type=date.fromisoformat, default=None, metavar="YYYY-MM-DD",
                   help="staleness anchor (default: today); lets tests pin a deterministic date")
    args = p.parse_args(argv)
    today = args.as_of or date.today()

    root = args.repo_root or Path(__file__).resolve().parents[3]
    kill_path = root / "utils" / "telemetry_kill.py"
    if not kill_path.exists():
        print(f"env error: not found: {kill_path}", file=sys.stderr)
        return 3

    try:
        source = kill_path.read_text(encoding="utf-8")
        kill = _load_literal(kill_path, "TELEMETRY_KILL")
        update = _load_literal(kill_path, "UPDATE_CHECK_OPT_OUT")
        creds = tuple(_load_literal(kill_path, "_TRACING_CREDENTIALS"))
        otel_cfg = tuple(_load_literal(kill_path, "_OTEL_DECLARATIVE_CONFIG"))
    except (OSError, SyntaxError, ValueError) as exc:
        print(f"env error: could not parse {kill_path}: {exc}", file=sys.stderr)
        return 3

    print(f"== otel-hardening: telemetry-kill contract (as of {today.isoformat()}) ==")
    check_shapes(kill, update, creds, otel_cfg)
    check_value_oracle(kill, update)
    check_scrub_oracle(creds, otel_cfg)
    check_staleness(source, today)
    check_vendor_pin_drift(root)
    report_transitive_vendor_versions()
    check_embeddings_conditional_wiring(root / "retrieval" / "embeddings.py")
    check_reference_env_file(root / "docs" / "security-philosophy" / "cyclaw_telemetry_kill.env")
    check_helper_wiring(source)
    check_docker_delivery(root)
    check_launcher_delivery(root)
    check_programmatic_bypasses(root)
    check_classification_inventory(root, strict=args.strict)
    check_onnx_seams(root)

    strict_fail = args.strict and _warns
    print(f"\n{len(_fails)} failure(s), {len(_warns)} warning(s)"
          + (" (--strict: warnings count as failures)" if args.strict else ""))
    if args.json:
        print(json.dumps({"fails": _fails, "warns": _warns, "strict": args.strict,
                          "as_of": today.isoformat()}, indent=2))
    return 2 if (_fails or strict_fail) else 0


if __name__ == "__main__":
    sys.exit(main())
