# Security alert and dependency resync, 2026-12-26

Resync of `main@f49e009` against the open Dependabot alerts, the failing
security workflows, the open issues and the two open Dependabot pull requests.
One defect was fixed (the container image had stopped building), one pin pair
moved in the optional LoRA kit, and the rest is recorded here with the evidence
for an owner decision. Two
sets of runtime dependencies moved: `filelock` for its advisories, and the four
versions the owner had already chosen in issue #1776.

## Result at a glance

| Item | State on `main@f49e009` | Outcome of this resync |
|---|---|---|
| Container image build | **Broken since 2026-12-15/16.** `apt-get` could not find the pinned shadow version | **Fixed.** Base digest and shadow pins moved; image built and booted |
| glibc alerts fixed in `2.41-12+deb13u6` | Open against the last image that built | New base ships `deb13u6`; the next Trivy image scan should close them |
| `filelock` 4.2.4, 90 Dependabot alerts | Open | **Fixed.** 4.3.3, with the locks regenerated on a hosted arm64 Mac |
| `transformers` 5.20.2, CVE-2026-145808 (high), 3 lock alerts | Open | **Fixed.** 5.25.1, with `huggingface-hub` 2.4.0, `sentence-transformers` 6.2.0 and `fastembed` 0.10.0 |
| `transformers` 5.17.0 in the LoRA kit, 1 alert | Open | **Fixed.** 5.25.1, with `datasets` 5.1.0 so the pins still resolve together |
| `orjson` 3.13.0, 3 alerts | Open | No fixed release exists |
| `pillow` 13.0.0, 3 alerts | Open | No fixed release exists |
| Daily `pip-audit` on `main` | Red every day since at least 2026-12-21 | Green after this PR: `transformers` is fixed, and `orjson` and `pillow` are accepted until 2027-02-01 |

## Scope and what could not be read

- **Read:** the Dependabot alerts API (100 open alerts), workflow runs and job
  logs, open issues and pull requests, PyPI release and advisory metadata, the
  Docker Hub registry, and the Debian `trixie` and `trixie-security` package
  indexes.
- **Not readable from this session:** the code-scanning alerts API (HTTP 403)
  and the secret-scanning alerts API (blocked by the session proxy). Nothing in
  this report describes the current code-scanning alert list. Where a
  code-scanning alert number appears below, it is quoted from issue #1885.
- **Blocked host:** `api.osv.dev`. PyPI's per-release JSON carries the same OSV
  advisory records, and that is what the advisory counts below come from.
- **Not run:** a Trivy scan of the rebuilt image. No Trivy binary is installed
  here. CI's `trivy.yml` scans the image this PR builds.

## The image build was broken, and why

The runtime stage of the `Dockerfile` pins exact `trixie-security` package
versions. Debian removes a superseded version from the archive when it
publishes the next one. DSA-6714-1 replaced shadow `1:4.17.4-2+deb13u1` with
`1:4.17.5-0+deb13u1`, and from then on the build failed:

```text
E: Version '1:4.17.4-2+deb13u1' for 'login.defs' was not found
E: Version '1:4.17.4-2+deb13u1' for 'passwd' was not found
```

Timeline from the workflow runs:

| Run | When (UTC) | Result |
|---|---|---|
| Trivy schedule on `main`, run 49466373611 | 2026-12-15 04:51 | success, the last image that built |
| Trivy on a Dependabot actions PR, run 49805626141 | 2026-12-16 13:16 | failure, the error above |
| Trivy schedule on `main`, run 50975396841 | 2026-12-22 04:49 | failure, the same error, then `Path does not exist: trivy-image-results.sarif` |
| `ci.yml` `docker-build` on PR #1890, run 51341554024 | 2026-12-23 13:16 | failure, the same error |

The consequence is larger than one red job. With no image, the scheduled Trivy
image scan had nothing to scan, so the image findings on GitHub have described
the 2026-12-15 image ever since. The same failure is the only reason PR #1890
(GitHub Actions version bumps) is red.

## The fix: base digest and shadow pins

Both `FROM` lines move to the current `python:3.12-slim-trixie` index digest,
and the two shadow pins move to the version Debian now serves.

| | Old | New |
|---|---|---|
| Index digest | `sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016` | `sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76` |
| amd64 image created | 2026-11-24 | 2026-12-19 (manifest `sha256:c0f2c86b…`) |
| Python | 3.12.16 | 3.12.16 |

Installed versions, read from `/var/lib/dpkg/status` in each image's layers.
The arm64 image of the new digest carries the same versions.

| Package | Old base | New base | Runtime pin after this PR |
|---|---|---|---|
| `libc6`, `libc-bin` | `2.41-12+deb13u5` | `2.41-12+deb13u6` | not pinned |
| `login.defs`, `passwd` | `1:4.17.4-2` | `1:4.17.5-0+deb13u1` | `1:4.17.5-0+deb13u1` |
| `libssl3t64`, `openssl`, `openssl-provider-legacy` | `3.5.9-1~deb13u1` | `3.5.10-1~deb13u1` | `3.5.10-1~deb13u1` (unchanged) |
| `libzstd1` | `1.5.7+dfsg-1` | `1.5.7+dfsg-1+deb13u1` | `1.5.7+dfsg-1+deb13u1` (unchanged) |
| `ca-certificates` | `20250419+deb13u1` | `20250419+deb13u1` | `20250419+deb13u1` (unchanged) |
| `perl-base` | `5.40.1-6+deb13u1` | `5.40.1-6+deb13u1` | not pinned |

Issue #1885 recorded `sha256:d3483490…` for this tag on 2026-12-19. The
registry returned `sha256:df5f432e…` on 2026-12-26; its amd64 image was created
2026-12-19 03:04 UTC.

The new base already contains every pinned version, so the runtime
`apt-get install` now upgrades nothing. The pins stay as a floor.

glibc `2.41-12+deb13u6` is DSA-6693-1. The Debian tracker lists eight CVEs
under it: CVE-2026-84243, -100290, -115819, -121757, -121758, -124024, -126765
and -136270. Issue #1885 reports the last of these as the open HIGH glibc
alert on the image.

**What this does not fix.** Issue #1885 lists image findings with no Debian
fix: glibc CVE-2026-148716 and perl-base CVE-2026-148636, -151128 and -151129.
`perl-base` is the same version in both bases.

**The design is unchanged.** An exact `trixie-security` pin will fail the build
again the next time Debian supersedes one of these versions. That is the
intended fail-closed behaviour, and the `Dockerfile` and `SECURITY.md` now say
so, with the error text to look for.

## How the image fix was checked

A local Docker daemon was started in the session and used for all of this.

1. **Reproduced the failure.** The old digest with the old pins fails with the
   two `E: Version … was not found` lines above, exit code 100.
2. **Tested the changed lines alone.** The new digest with the new pins:
   every package `is already the newest version`, `0 upgraded, 0 newly
   installed`.
3. **Built the whole image** from the changed `Dockerfile`, amd64, against the
   unchanged hashed locks. Exit 0. `pip check` in the builder: `No broken
   requirements found.` The two build gates passed: no `pip` in the runtime
   image, and `python -m guardrails.verify_install`.
4. **Ran the checks `ci.yml` runs on the built image**, with no network:
   `guardrails.verify_install` passes its three assertions, `ca-certificates`
   is `20250419+deb13u1`, `pip` is absent, the process runs as uid 1000, and
   Python reports OpenSSL 3.5.10 and SQLite 3.46.1.
5. **Booted it.** `GET /health` 200 (`degraded`, which is normal without
   Ollama), `POST /query` 503 `INDEX_NOT_FOUND` (normal without an index),
   `GET /soul` 401 without the key and 200 with it.

One difference from CI: the local build used a copy of the `Dockerfile` with
three extra lines that make `pip` trust the session proxy's CA. Those lines are
not in the repository.

## filelock: one lock line, regenerated on a hosted Mac

All 90 `filelock` alerts (30 advisories in each of the three runtime locks, 5
medium and 25 low) are fixed in 4.3.0; one is already fixed in 4.2.12. PyPI
reports 30 advisories for 4.2.4 and none for 4.3.0, 4.3.3 or 4.7.0.

`filelock` is a transitive of `huggingface-hub` and `torch`. It appears only in
the three runtime locks, not in the test, CI or extra locks.

A scratch run of the `uv pip compile` call from
`scripts/refresh-runtime-lock.sh` (uv 0.11.32, Linux target):

- **Control:** with no input change, the output is byte-identical to the
  tracked `locks/requirements-lock-linux.txt`.
- **With `filelock==4.3.3` added to a copy of `constraints.txt` and
  `--upgrade-package filelock`:** the only pin that changes is
  `filelock==4.2.4` to `filelock==4.3.3`.

4.3.3 is the pick the owner recorded in issue #1776: the newest 4.3.x more
than a week old.

**Applied 2026-12-27.** `locks/README.md` restricts lock generation to an arm64
macOS host. The new `.github/workflows/refresh-locks.yml` runs both refresh
scripts, unmodified, on GitHub's hosted arm64 macOS runner (uv 0.13.17):

- **Control, run 52031315250:** with unchanged inputs, all 23 files in `locks/`
  came back byte-identical to the tracked ones.
- **With the `filelock==4.3.3` pin, run 52031592637:** only `filelock` moved, in
  the three runtime locks, plus the fingerprints in both `*-inputs.json` files.
  Its Linux lock is byte-identical to the scratch run above.

The locked 4.3.3 was installed by hash beside the pinned `torch`,
`huggingface-hub` and `sentence-transformers`: `pip check` is clean and the lock
excludes a second holder.

## The #1776 version picks, applied 2026-12-27

The owner chose these versions on 2026-11-14 and tied them to the trixie base
and one lock regeneration. Both conditions are now met.

| Package | Old | New |
|---|---|---|
| `langgraph` | 1.2.15 | 1.2.22 |
| `fastapi` | 0.143.3 | 0.162.2 |
| `pydantic` / `pydantic-core` | 2.13.5 / 2.46.5 | 2.14.3 / 2.50.4 |
| `langchain-core` | 1.6.12 | 1.7.6 |
| `langchain-protocol` (transitive) | 0.0.19 | 0.0.22 |

Nothing else moved in any lock (run 52069034847). None of them carries an
advisory on PyPI, and none fixes one: this is currency, not a security fix.

- **API behaviour.** 80 responses (nine POST routes with eight body shapes each,
  and eight GETs) were compared between the old and new versions. They differ
  only in random tokens and timestamps. The OpenAPI schema is identical.
- **FastAPI's breaking changes** from 0.144 to 0.162 concern form fields, file
  inputs, the `root_path` and `openapi_prefix` options, removed `**extra`
  arguments, and JSON `null` bodies. CyClaw uses none of the first four, and the
  `null` body was among the 80 compared.
- **Telemetry.** The new `langgraph` and `langchain-core` wheels still contain no
  telemetry code, and the tracing switches CyClaw sets are unchanged.
- **Tests.** Every test file passed against the new versions locally; the
  hosted platforms run them again in CI.

## transformers CVE-2026-145808: the fix needs huggingface-hub 2.x

**Applied 2026-12-27**, on the owner's instruction, as the minimum set below.
Tests for retrieval, embeddings, guardrails, the graph, MCP and the gateway pass
on it, as does the real NeMo engine check. The telemetry switches CyClaw sets
keep their names and effect. `kernels` has no telemetry and downloads code only
for a model loaded with `use_kernels`, which CyClaw never does. The analysis
that follows is from before the upgrade.

GHSA-p9cj-vqc4-6qf6, CVSS 7.5: the `transformers serve` command does not
enforce its `force_model` pin on two HTTP handlers, so an unauthenticated
client of that server can load arbitrary models. Fixed in 5.25.0.

**Reachability in CyClaw.** Nothing in the repository starts
`transformers serve`. Transformers is loaded in-process by
`sentence-transformers` (`retrieval/embeddings.py`, `retrieval/rerank.py`).
The vulnerable code is installed but has no caller, unless an operator runs
that command by hand from the same environment.

**Why it is not a lock bump.** `transformers>=5.25.0` requires
`huggingface-hub>=2.4.0`. Three current pins exclude hub 2.x:

| Pin | Its bound on `huggingface-hub` | First release that allows 2.x |
|---|---|---|
| `huggingface-hub==1.32.0` | itself | 2.4.0 |
| `sentence-transformers==6.1.0` | `<2.0.0` | 6.2.0 (`<3.0.0`) |
| `fastembed==0.9.1` | `<2.0` | 0.10.0 (`<3.0`), released 2026-12-14 |

Scratch resolver runs against the Linux target:

- `transformers>=5.25.0` under today's pins: **no solution**
  (`sentence-transformers==6.1.0` and `huggingface-hub==1.32.0` are
  unsatisfiable together with it).
- The same with `sentence-transformers==6.2.0` and `huggingface-hub==2.4.0`:
  **no solution**, blocked by `fastembed==0.9.1`.
- Adding `fastembed==0.10.0`: **resolves.** The full change to the lock:

| Package | Now | Minimum set that resolves |
|---|---|---|
| `transformers` | 5.20.2 | 5.25.1 |
| `huggingface-hub` | 1.32.0 | 2.4.0 |
| `sentence-transformers` | 6.1.0 | 6.2.0 |
| `fastembed` | 0.9.1 | 0.10.0 |
| `filelock` | 4.2.4 | 4.3.3 |
| `kernels` | absent | 0.19.3 (new transitive) |
| `tomlkit` | absent | 0.15.3 (new transitive) |

`nemoguardrails==0.24.1` requires only `fastembed>=0.2.2`, so it does not block
this.

This is a decision for the owner, not a routine bump: it is a major-version
move of a direct runtime dependency (`huggingface-hub`), it changes the
embedding and reranker stack that `tests/ci_rag_smoke.py` gates, and it adds
two packages to the runtime image. The new `kernels` transitive should get an
egress review under `/otel-hardening` before it ships. Nothing beyond
resolution was tested here: these versions were not installed or run.

## orjson and pillow: no fixed release

**Decided 2026-12-27:** the owner accepted the five advisories until 2027-02-01.
The ignore in `pip-audit.yml` expires on that date by itself (`SECURITY.md`).

| Package | Advisories on the pin | Newest release | Reachability |
|---|---|---|---|
| `orjson` 3.13.0 | CVE-2026-111182, -111186, -111189, -120506 | 3.13.0 (2026-10-07) | No first-party import. Arrives through `chromadb`, `langgraph-sdk` and `langsmith`. Tracked in #1887 |
| `pillow` 13.0.0 | CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9, published 2026-12-22) | 13.0.0 (2026-10-16) | No first-party `PIL` import. The flaw needs an `ImageMath` divide or modulo on attacker-supplied image data |

At the time of the resync no scanner ignore was added for either. Whether to add a time-boxed ignore so
the daily `pip-audit` job can go green before upstream ships a fix is an owner
decision under the review rule in `SECURITY.md`. An ignore for these two would
not turn the job green on its own: it also reports `transformers`.

## LoRA kit pins

`tools/lora_finetune/requirements.txt` is an optional operator file that no
CyClaw install surface reads. Its header keeps the pins on patched versions and
records that the training profile cannot be installed, because Unsloth caps
Transformers, TRL and Datasets below them.

- `transformers` 5.17.0 → 5.25.1, for CVE-2026-145808.
- `datasets` 5.0.1 → 5.1.0. This one is forced: Transformers 5.25 needs
  `huggingface-hub>=2.4.0` and Datasets 5.0.1 requires `<2.0`. Bumping
  Transformers alone, as Dependabot's PR #1889 does, would make the four
  non-Unsloth pins unresolvable.

Resolver runs: the four non-Unsloth pins resolve before the change and after
it; with Transformers moved alone they do not. With Unsloth included the
profile is unresolvable both before and after, for `unsloth==2026.9.4` and for
the newest release, 2026.12.16 (which requires `transformers<=5.18.0`,
`trl<=1.20.0`, `datasets<5.0.0`). PyPI reports no advisory for
`transformers` 5.25.1 or `datasets` 5.1.0.

## Open pull requests

| PR | What it is | State and recommendation |
|---|---|---|
| #1889 | Dependabot security update: `filelock` 4.3.0 and `transformers` 5.25.0 written straight into the three runtime locks, and `transformers` 5.25.0 in the LoRA kit | Cannot go green. The lock contract refuses hand-edited locks, and its `pip install` fails with a dependency conflict because of the hub bound above. Its LoRA half is covered by this PR, with the `datasets` move it lacks. Recommend closing it, as #1878 was |
| #1890 | Dependabot: `claude-code-action` 1.0.298, `codeql-action` 4.39.7, `codex-action` 1.15 | Its only failures are the two image jobs. It should pass once this PR is merged and it is rebased |

## Open issues

| Issue | State after this resync |
|---|---|
| #1885 dependency drift | Its suggested base-digest and shadow-pin refresh is done here. Its `filelock` suggestion is done too, with the locks regenerated on a hosted Mac |
| #1776 lock regeneration | `filelock` is done, and `refresh-locks.yml` removes the need for a Mac. Its version picks are applied too. `transformers` is fixed as well, so nothing in it is left open |
| #1887 `orjson` | Unchanged: 3.13.0 is still the newest release |
| #1816 residual scanner findings | The image it tracks has not built since 2026-12-16; the next scan after this PR is the first on a current base |
| #1841 scanner sweep items, #1874 index cleanup, #1746 Windows 10 | Not touched. No commit on `main` since their last update touches the files they name |
