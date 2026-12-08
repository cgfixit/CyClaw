# 2026-12-07 scanner refresh for #1816: exact image, lapsed exceptions, move to trixie

Phase 0 and Phase 1 evidence for
[#1816](https://github.com/cgfixit/CyClaw/issues/1816), gathered against
`main@b22c8fb` on 2026-12-07 (ET), plus the owner decisions executed on
2026-12-08 (UTC). This is a dated record, not a live inventory. `SECURITY.md`
owns the current exception register.

## Outcome

The owner chose, on 2026-12-07, the options that favour security and
function:
- **D3:** move the base to trixie.
- **Installer:** remove pip from the runtime image after `pip check`.
- **Ignorefile:** delete the six lapsed `.trivyignore.yaml` entries.
- **Workflow:** re-review `codex-apply-fixes.yml` and set a new date.

All four are in the PR that carries this record. The ignorefile deletion is
its own protected-path commit, made with the operator's override
(`docs/GITHOOKS.md`).

| Application image | Open records | Unique CVEs | CRITICAL / HIGH | Records with a fixed version |
|---|---|---|---|---|
| main as built (bookworm) | 428 | 221 | 2 / 89 | 55 |
| **final (trixie, pinned, no pip)** | **225** | **123** | **0 / 47** | **30, all `filelock` (#1776)** |

In the final image:
- none of the six lapsed IDs is present, and no record comes from pip or its
  vendored packages;
- the 4 chromadb suppressions are unchanged, and the image has no other
  suppression.
- the live smoke matched the bookworm image (see "Live smoke");
- CI's runtime-image verify step, run verbatim against this image, passed. It
  checks the trust bundle, the absence of pip, and certifi.

## Scope, artifact and method

- **Source:** `main@b22c8fb6`. Base image
  `python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df`
  (linux/amd64), Debian 12.15, Python 3.12.16.
- **Image:** the repository `Dockerfile` built locally with Docker 29.9.3
  BuildKit. A build-only copy changed two things, neither of which changes
  what is installed:
  - both `FROM` lines pulled the same digest through `mirror.gcr.io`, because
    Docker Hub returned 429 to anonymous pulls;
  - the sandbox's egress-proxy CA was passed to pip as a build secret
    (`--mount=type=secret`), so it never entered a layer.
  Every pip install still ran with `--require-hashes` against the committed
  locks.
- **Scanner:** Trivy v0.72.0, the same version CI pins in `trivy.yml`. The
  release tarball was checked against its published SHA-256. Vulnerability DB
  updated 2026-12-07 13:03 UTC. Flags: `--scanners vuln
  --ignorefile .trivyignore.yaml --show-suppressed --format json`.
- **Not available from this session:** the GitHub code-scanning API returned
  403, so this record maps findings to CVE, package and version, not to
  GitHub alert IDs. Alert-ID mapping happens after the first scheduled main
  scan following the lapse, on Tuesday 2026-12-08 at 04:45 UTC.

## Phase 0: the six 2026-12-01 exceptions lapsed

`.trivyignore.yaml` still carries the six entries, with `expired_at:
2026-12-01`. Trivy skips an expired entry, so all six now report as open. The
scan suppressed only the four chromadb entries, which expire 2027-02-01.

| CVE | Package(s) | Severity | Debian status |
|---|---|---|---|
| CVE-2026-88647, -88648, -67693 | `libgnutls30 3.7.9-2+deb12u7` | LOW | affected, no fix |
| CVE-2026-107708, -107778 | four krb5 libraries `1.20.1-2+deb12u5` | MEDIUM | fix deferred |
| CVE-2026-85977 | `libtirpc3`, `libtirpc-common 1.3.3+ds-1` | MEDIUM | affected, no fix |

None of the six has a bookworm fix. None exists on the trixie base: that base
does not ship GnuTLS, krb5 or libtirpc.

## Phase 1: findings in the application image, before and after

Counts are Trivy finding records: one CVE on one installed package. They are
not proven-reachable vulnerabilities.

| Image | Open records | Unique CVEs | CRITICAL / HIGH | Records with a fixed version | Suppressed |
|---|---|---|---|---|---|
| main as built | 428 | 221 | 2 / 89 | 55 | 4 (chromadb) |
| bookworm with security pins (first revision of this PR) | 411 | 210 | 2 / 83 | 38 | 4 (chromadb) |
| final: trixie, security pins, no pip | 225 | 123 | 0 / 47 | 30 | 4 (chromadb) |

The bookworm revision cleared 17 records and added 0. The table below is that
revision's ledger; the trixie move superseded its pins.

| Fixed by this PR | Was | Now | CVEs cleared |
|---|---|---|---|
| PAM: `libpam0g`, `libpam-modules`, `libpam-modules-bin`, `libpam-runtime` | `1.5.2-6+deb12u2` | `1.5.2-6+deb12u3` | CVE-2025-6020 (HIGH), CVE-2024-22365 |
| `zlib1g` | `1:1.2.13.dfsg-1` | `1:1.2.13.dfsg-1+deb12u1` | CVE-2026-85091 (HIGH), CVE-2026-27171 |
| `libzstd1` | `1.5.4+dfsg2-5` | `1.5.4+dfsg2-5+deb12u1` | CVE-2026-124851 (HIGH) |
| stale `pip-25.0.1.dist-info` | present | removed | CVE-2025-8869, CVE-2026-13346, -1703, -3219, -6357, -8643 |

- **Debian packages.** All three fixes come from `bookworm-security`. The newest
  upstream `python:3.12-slim-bookworm` (built 2026-11-24) still ships the
  unpatched versions, so a digest bump alone would not pick them up.
  - The runtime `apt-get install` now pins the exact versions, as it already
    did for `ca-certificates`.
  - APT reported `6 upgraded, 0 newly installed, 0 to remove`.
- **The pip finding was a ghost.** The runtime stage copies the builder's
  site-packages over the base image's. `COPY` merges and never deletes, so the
  base's `pip-25.0.1.dist-info` stayed beside the real `pip-26.2.2.dist-info`.
  Trivy then reported six CVEs for a pip that was not installed. The runtime
  stage now deletes the base pip before the copy. `pip --version` reports
  26.2.2 and `pip check` is clean.

## Remaining findings that have a fix, with owners

| Finding | Where it lives | Owner and next step |
|---|---|---|
| `filelock 4.2.4`, 30 records (5 MEDIUM, 25 LOW), fixed in 4.3.0 | runtime lock | #1776's single lock regeneration. Dependabot's lock-only bump #1878 was closed: CI refuses a partial runtime-lock edit ("regenerate the entire runtime set") |
| `msgpack 1.1.2` (HIGH ×2), `urllib3 2.7.0` (HIGH ×2, MEDIUM), `setuptools 70.3.0` (HIGH, MEDIUM, LOW) | **vendored inside pip 26.2.2** (`pip/_vendor/vendor.txt`), not the installed packages: site-packages has `urllib3 2.8.0` and `setuptools 84.1.0` | Owner decision, see below |

This settles where `msgpack 1.1.2` comes from. Earlier drift reports called it
"in no lock file, source unknown" (alert #2112). It is pip's vendored copy,
and it is reachable only when pip itself runs. The image runs pip once, at
build time, for the network-free `pip check`.

The options for the vendored set were:
- (a) remove pip from the runtime stage after `pip check`;
- (b) wait for a pip release that vendors fixed versions;
- (c) dismiss the vendored set with reasons.

**Decided: (a).** The builder runs `pip check` and then uninstalls pip. The
runtime stage deletes the base image's pip, its scripts and ensurepip's
bundled `pip-25.0.1` wheel before the site-packages copy, and its last build
step fails if `pip` is importable. Operators lose in-container pip, which a
`read_only` container could not use to install anything anyway.

## The groups named in the issue, as of this scan

| Group | Records in the image after this PR | Status |
|---|---|---|
| GCC runtime (`gcc-12-base`, `libgcc-s1`, `libstdc++6`) | 7 CVEs, none HIGH | no bookworm fix (affected or deferred) |
| SQLite (`libsqlite3-0 3.40.1-2+deb12u2`) | 20 CVEs, 6 HIGH/CRITICAL | no bookworm fix; Phase 2 must trace CyClaw's SQLite inputs (personality, rate limit, auth, memory stores) |
| glibc (`libc6`, `libc-bin 2.36-9+deb12u14`) | 30 CVEs, none HIGH | no bookworm fix |
| msgpack | see the previous section | pip-vendored |
| zlib CVE-2026-76844 (alert #2195) | **absent** with the 2026-12-07 DB, on both bookworm and trixie | the next main scan should close #2195 on its own; confirm on the 2026-12-08 run before acting on D2 |
| zlib CVE-2023-45853 (minizip) | 1, CRITICAL | Debian `will_not_fix`; zlib1g does not ship minizip |
| krb5 | 23 CVEs, 14 HIGH | no fix (deferred); six of these were the lapsed exceptions |
| Bandit 2170–2172 | not re-run here | #1841 F2–F4 owns the false-positive suppressions |

## D3: trixie base, spike then adoption

The scratch build used `python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`
(built 2026-11-24, Debian 13.8, Python 3.12.16). It took the same `Dockerfile`
with `ca-certificates=20250419+deb13u1` and without the bookworm-only pins.
The image built cleanly against the same hashed locks.

Base comparison by unique CVE, OS packages only (the Python layer is the same
on both):

| | bookworm base | trixie base |
|---|---|---|
| Open records / unique CVEs | 390 / 183 | 243 / 114 |
| CRITICAL / HIGH records | 2 / 84 | 0 / 54 |
| CVE IDs only on this base | 84 (2 CRITICAL, 20 HIGH) | 15 (6 HIGH) |
| Records with a Debian fix not yet in the image | 17 | 48 |
| The six lapsed IDs | all present | none (packages absent) |

Trixie clears the lapsed set and most of the HIGH/CRITICAL Debian load. It is
still a base change, with its own blast radius:
- interpreter linkage;
- the `ca-certificates` pin, which differs per release;
- the hashed locks, which resolved unchanged here;
- 48 trixie-security fixes it would also need pinned.

The owner chose trixie. The final image pins those fixes exactly, in the
runtime `apt-get install`:
- `libssl3t64`, `openssl` and `openssl-provider-legacy` `3.5.10-1~deb13u1`;
- `libzstd1` `1.5.7+dfsg-1+deb13u1`;
- `login.defs` and `passwd` `1:4.17.4-2+deb13u1`;
- `ca-certificates` `20250419+deb13u1`.

APT reported `6 upgraded, 0 newly installed`. The trixie `ca-certificates`
bundle is byte-identical to the bookworm `deb12u2` one: 148 roots, without
emSign ECC Root CA – G3. After the pins, the only fixable records left in the
image are `filelock`'s.

| Full application image | patched bookworm (this PR) | trixie spike |
|---|---|---|
| Open records / unique CVEs | 411 / 210 | 275 / 146 |
| CRITICAL / HIGH records | 2 / 83 | 0 / 59 |
| Records with a fixed version | 38 | 80 before its security pins; 30 (all `filelock`) in the final image |
| zlib / SQLite / OpenSSL loaded by Python | 1.2.13 / 3.40.1 / 3.0.22 | 1.3.1 / 3.46.1 / 3.5.9 |

## Live smoke on both images

Each image ran `uvicorn gate:app` on a loopback port, with `GROK_API_KEY=dummy`
and no Ollama. Results were identical on the bookworm image, the trixie spike and
the final trixie image:

- **Boot:** `/health` answered 200 with `status: degraded`, which is normal
  without Ollama.
- **`/query`:** reached the gate and returned the documented fail-soft
  `503 INDEX_NOT_FOUND`.
- **Imports:** `gate`, `graph`, the retrieval modules, `chromadb`, `torch`,
  `onnxruntime`, `sentence_transformers`, `nemoguardrails` and `langgraph`
  imported.
- **zlib:** zlib and gzip round-trips passed.
- **Build checks:** `pip check` was clean (in the builder for the final image),
  and the build-time `guardrails.verify_install` step passed. In the final image
  `python -m ensurepip` fails because its wheel is gone, and no `pip` script
  exists.

**Not exercised: a real-index `/query`.** The index build downloads
`all-MiniLM-L6-v2`. This session's egress proxy refused Hugging Face's Xet
CDN (`cas-bridge.xethub.hf.co`, `cas-server.xethub.hf.co`,
`transfer.xethub.hf.co`) and returned 403 for `cdn-lfs*.hf.co`. CI's RAG smoke
and container jobs cover that path.

**Linkage facts for Phase 2:**
- About 36 native extensions in site-packages link the **system** `libz.so.1`,
  so the zlib fix covers code that runs inside the CyClaw process.
- In the Python layer, the only zstd is Pillow's bundled `libzstd 1.5.7`. On
  bookworm, the system `libzstd1` serves system tools, not the CyClaw process.
- Python's `_sqlite3` and `_ssl` modules load the system `libsqlite3` and
  `libssl3`. SQLite and OpenSSL findings are therefore in-process, and their
  inputs must be traced in Phase 2.
- On trixie, `libssl3` links the system `libzstd1`, so the zstd pin also
  covers code loaded into the CyClaw process. Final image versions: zlib 1.3.1,
  SQLite 3.46.1, OpenSSL 3.5.10.

## What was not done

- Phase 2 applicability tracing for the SQLite, glibc, GCC, krb5 and OpenSSL
  groups.
- Alert-ID mapping and GitHub alert state (the API returned 403).
- An arm64 image scan.
- Any dismissal, exception or risk acceptance. The `.trivyignore.yaml` change
  only deletes the six lapsed entries; it adds nothing.
