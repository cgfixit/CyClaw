# CyClaw Dockerfile - Production-grade, zero-trust, reproducible
# Python 3.12, installed with pip from the generated Linux hash lock; the
# runtime image ships without pip (#1816).
# Seccomp/AppArmor ready. Non-root.
# Aligns with v1.9.0 pyproject + constraints; CI uses the same runtime locks.

# Pinned to the multi-arch OCI index digest of the 3.12-slim-trixie tag
# (Python 3.12.16 on debian:trixie-slim, image built 2026-12-19, pinned
# 2026-12-26): a bare tag is mutable, so a re-tagged/compromised base image
# would silently enter every build. The tag is kept alongside the digest for
# human readability; re-pin on any base-image bump, and move the exact apt
# pins below with it. This digest carries glibc 2.41-12+deb13u6 (DSA-6693-1);
# the 2026-11-24 one it replaced had deb13u5 (#1885).
# Trixie replaced bookworm (Debian LTS) under #1816 D3:
# the trixie base ships no GnuTLS, krb5 or libtirpc, and carries no CRITICAL
# image findings (docs/audits/2026-12-07-scanner-refresh-1816.md).
FROM python:3.12-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS builder

WORKDIR /app

# DLA-4845-1 (emSign ECC Root CA - G3): trixie's 20250419+deb13u1 trust
# bundle is byte-identical to the fixed bookworm 20250419~deb12u2 one, and the
# pin keeps a stale bundle from ever reaching dependency downloads.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      'ca-certificates=20250419+deb13u1' \
 && rm -rf /var/lib/apt/lists/*

# Dependency files first for layer caching
COPY pyproject.toml constraints.txt requirements.txt ./
COPY locks/requirements-lock-linux.txt locks/requirements-torch-lock-linux.txt locks/

# Install with plain pip against the generated runtime lock, not pyproject.toml/-e .:
# this build stage hasn't COPYed the actual source yet (the COPY above takes
# manifests only), so `-e .` could not build the cyclaw wheel here regardless.
#
# This line used to lead with `uv pip install ... 2>/dev/null || ( pip ... )`,
# uv being the fast resolver and pip the fallback. The uv half is gone because
# it could not succeed: constraints.txt pins setuptools (a torch transitive),
# the PyTorch CPU index mirrors setuptools but not that version, and uv's
# DEFAULT first-index strategy then refuses to consult PyPI for a package it
# already found on an earlier index -- a deliberate dependency-confusion
# guard, not a bug. So uv reported "no version of setuptools==<pin>" and every
# build fell through to pip, with `2>/dev/null` swallowing the reason.
# Reproduced 2026-09-11 against Python 3.12 with BOTH uv 0.7.22 (the
# generation this file used to pin) and uv 0.8.17, for the old requirements path
# and `-e .` alike. `--index-strategy unsafe-best-match` does resolve, but it
# would hand EVERY package to whichever index has the best version -- the
# exact guard the manifest comment relied on -- so the honest fix is
# to run the path that was already doing the work. uv is referenced nowhere
# else in this repo (no workflow, no documented command).
#
# Step 1 pins pip itself. Step 2 installs the CPU Torch wheel from its exclusive
# index. Step 3 installs the remaining fully resolved graph with hashes from
# PyPI only.
# The torch pre-install MUST match the constraints.txt torch pin exactly --
# when constraints moved 2.12.1 -> 2.13.0 this line stayed behind, so the
# build installed 2.12.1 and then immediately failed the constrained resolve
# (verify-deps E5 and tests/test_isolation_deploy.py both pin the pair).
# Keep the two in lock-step on any bump.
# No stderr redirect and no `||` on this RUN: a dependency install that fails
# must fail the build loudly rather than silently take another path.
#
# pip's own defaults are a 15s socket timeout and 5 retries. A `docker build`
# RUN receives only ARG/ENV declared in this stage; the workflow env pair
# (PIP_DEFAULT_TIMEOUT=60, PIP_RETRIES=10) stays on the runner. That gap
# surfaced on 2026-09-28 as `Read timed out. (read timeout=15)` while
# reading https://pypi.org/simple/python-dateutil/ inside the docker-build
# job (run 36409708059, job 108886754079), reported as a chromadb
# ResolutionImpossible. These ARG defaults match the workflow pair so a
# local `docker build` / `docker compose build` gets the same budget with
# no --build-arg. ENV publishes them into the pip process. ARG scope resets
# at the runtime FROM below, so the final image does not carry either name.
ARG PIP_DEFAULT_TIMEOUT=60
ARG PIP_RETRIES=10
ENV PIP_DEFAULT_TIMEOUT=${PIP_DEFAULT_TIMEOUT} \
    PIP_RETRIES=${PIP_RETRIES}
# Bootstrap with the refreshed system bundle only; base pip still vendors stale roots.
RUN pip install --no-cache-dir --upgrade "pip==26.2.2" \
      --use-deprecated=legacy-certs --cert=/etc/ssl/certs/ca-certificates.crt && \
    pip install --no-cache-dir --require-hashes --no-deps -r locks/requirements-torch-lock-linux.txt --index-url https://download.pytorch.org/whl/cpu && \
    pip install --no-cache-dir --require-hashes -r locks/requirements-lock-linux.txt

# Check the resolved set here, while pip exists, then remove pip: the runtime
# copies this exact site-packages and has no use for an installer. pip also
# vendors its own msgpack, urllib3 and setuptools, which image scanners report
# separately from the locked packages (#1816).
RUN --network=none python -m pip check && \
    python -m pip uninstall --yes pip

# Runtime stage
# Same digest as the builder stage above (both MUST match — they are meant to
# be the identical image); see the builder FROM line for the pin rationale.
FROM python:3.12-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

WORKDIR /app

# Drop the base image's own pip, its scripts and ensurepip's bundled pip wheel
# first. COPY merges into these directories and never deletes, so without this
# the base pip would survive beside the builder's pip-free site-packages, and
# `python -m ensurepip` could reinstall an old pip (#1816).
RUN rm -rf /usr/local/lib/python3.12/site-packages/pip \
           /usr/local/lib/python3.12/site-packages/pip-*.dist-info \
           /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.* \
           /usr/local/lib/python3.12/ensurepip/_bundled/pip-*.whl

# Copy site-packages and bins from builder
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# App code
COPY . .

# DLA-4845-1: refresh runtime trust too; the builder system bundle is not copied.
# The other pins are trixie-security fixes (#1816): OpenSSL 3.5.10 (libssl3t64,
# openssl, openssl-provider-legacy), zstd and shadow (login.defs, passwd). The
# base digest above already ships every one of them, so today this RUN upgrades
# nothing; it holds the floor if the base is ever re-pinned to an older image.
# Exact versions, the same as ca-certificates: refresh them on a base-digest
# bump, never by upgrading all.
# An exact pin on a trixie-security version stops resolving the day Debian
# publishes its successor, and that fails this build on purpose. It happened
# between 2026-12-15 and 2026-12-16: DSA-6714-1 replaced shadow
# 1:4.17.4-2+deb13u1 with 1:4.17.5-0+deb13u1, and every image build was red
# until the pins moved (#1885). The fix is to re-pin the digest and these
# versions together.
# Only the runtime stage needs them; the builder's system libraries are not copied.
# Root only; must run before USER cyclaw.
# Quoted so /bin/sh does not treat ~ as home-dir expansion. Do not apt-get upgrade.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      'ca-certificates=20250419+deb13u1' \
      'libssl3t64=3.5.10-1~deb13u1' \
      'openssl=3.5.10-1~deb13u1' \
      'openssl-provider-legacy=3.5.10-1~deb13u1' \
      'libzstd1=1.5.7+dfsg-1+deb13u1' \
      'login.defs=1:4.17.5-0+deb13u1' \
      'passwd=1:4.17.5-0+deb13u1' \
 && rm -rf /var/lib/apt/lists/*

# Non-root user (Veeam-style least privilege)
# mkdir /app/.emb_cache before the chown below: .dockerignore excludes
# .emb_cache/ from the build context (it's a regenerable cache, mounted as a
# named volume in docker-compose.yml), so the path does not exist in the
# image. A Docker named volume only inherits the image path's ownership when
# that path already exists at image-build time -- otherwise the volume root
# is root:root 0755 and uid 1000 (below) cannot write into the very directory
# config.yaml's models.embeddings.cache_dir names, silently losing the
# semantic retrieval leg (retrieval/embeddings.py's EACCES -> BM25-only
# degradation) under read_only:true + cap_drop:ALL.
RUN groupadd --gid 1000 cyclaw && \
    useradd --create-home --uid 1000 --gid cyclaw cyclaw && \
    mkdir -p /app/.emb_cache /app/data /app/index /app/logs && \
    chown cyclaw:cyclaw /app/.emb_cache /app/data /app/index /app/logs
USER cyclaw

# Interpreter env. (A CYCLAW_OFFLINE=1 marker once sat here; no code read it,
# so it implied an offline posture the image does not enforce -- config.yaml
# ships app.mode hybrid. Offline is app.mode plus the per-request
# user_confirmed_online gate. Removed in #1853; check_otel T10 refuses it.)
# The canonical telemetry-kill and update-check
# values below are REAL delivery: Docker sets them before the interpreter
# starts, so bare `uvicorn gate:app` (the CMD), the HEALTHCHECK's python -c
# child, and any `docker exec` all begin inside the canonical environment --
# earlier than any Python-level apply could run. They must stay in exact
# agreement with utils/telemetry_kill.py (TELEMETRY_KILL /
# UPDATE_CHECK_OPT_OUT); the otel-hardening checker pins both files.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Canonical telemetry kill (unsolicited vendor telemetry/analytics).
ENV LANGSMITH_TRACING_V2=false \
    LANGCHAIN_TRACING_V2=false \
    LANGSMITH_TRACING=false \
    LANGCHAIN_TRACING=false \
    LANGSMITH_OTEL_ENABLED=false \
    LANGGRAPH_CLI_NO_ANALYTICS=1 \
    NEMO_GUARDRAILS_NO_USAGE_STATS=1 \
    ANONYMIZED_TELEMETRY=False \
    HF_HUB_DISABLE_TELEMETRY=1 \
    DO_NOT_TRACK=1 \
    ORT_DISABLE_TELEMETRY=1 \
    ORT_TELEMETRY_OPT_OUT=1 \
    GH_TELEMETRY=false \
    POWERSHELL_TELEMETRY_OPTOUT=1 \
    CHROMA_OTEL_GRANULARITY=none \
    CHROMA_OTEL_COLLECTION_ENDPOINT="" \
    CHROMA_OTEL_SERVICE_NAME="" \
    OTEL_SDK_DISABLED=true \
    OTEL_TRACES_EXPORTER=none \
    OTEL_METRICS_EXPORTER=none \
    OTEL_LOGS_EXPORTER=none

# Ancillary update-check opt-outs (version-check egress, NOT telemetry).
ENV GH_NO_UPDATE_NOTIFIER=1 \
    GH_NO_EXTENSION_UPDATE_NOTIFIER=1 \
    POWERSHELL_UPDATECHECK=Off \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# pip check ran in the builder against this same site-packages. Fail the build
# if an installer ever reappears in the runtime image (#1816).
RUN --network=none python -c "import importlib.util, sys; sys.exit(importlib.util.find_spec('pip') is not None)" && \
    python -m guardrails.verify_install

EXPOSE 8787

# Simple healthcheck (assumes /health in gate.py)
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import httpx; response = httpx.get('http://127.0.0.1:8787/health', timeout=4); response.raise_for_status()" || exit 1

# In-container bind is 0.0.0.0 so docker-compose's port publish can reach
# uvicorn. Binding 127.0.0.1 here is the CONTAINER's private loopback: under
# default bridge networking docker-proxy forwards the published port to the
# container's eth0, where nothing would be listening — the host-side
# 127.0.0.1:8787 publish is dead while the in-container healthcheck stays
# green. Host exposure remains loopback-only via docker-compose.yml's
# "127.0.0.1:8787:8787" publish (the loopback invariant lives at the host
# boundary); TrustedHostMiddleware additionally rejects non-allow-listed
# Host headers. Port 8787 matches config.yaml api.port.
# --no-proxy-headers mirrors gate.py's uvicorn.run(proxy_headers=False): without
# it a spoofed X-Forwarded-For rewrites the client IP the rate limiter keys on.
CMD ["uvicorn", "gate:app", "--host", "0.0.0.0", "--port", "8787", "--no-proxy-headers", "--log-level", "info"]
