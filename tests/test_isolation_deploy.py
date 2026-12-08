"""Static regression guards for the container-isolation deploy contract.

Native seccomp, AppArmor, and eBPF validation still requires a Linux host; this
test prevents the repository from silently rewiring an untraced custom policy.
"""

import re
import subprocess  # noqa: S404 - executes repo-owned healthcheck payloads only
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parent.parent
WRITABLE_ROOTS = (
    "/app/data",
    "/app/index",
    "/app/logs",
    "/app/checkpoints",
    "/app/.emb_cache",
    "/tmp",
)


class _HealthHandler(BaseHTTPRequestHandler):
    status_code = 200

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
        self.send_response(self.status_code)
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        return


def test_dockerfile_dependency_install_fails_loudly() -> None:
    """The builder stage's dependency install must be ONE path that fails the
    build when it fails.

    It used to read ``uv pip install ... 2>/dev/null || ( pip ... )``. uv could
    not resolve that line at all -- constraints.txt pins setuptools, the
    PyTorch CPU index carries a different setuptools, and uv's default
    first-index strategy then refuses to consult PyPI for it -- so every build
    silently took the pip branch while the stderr redirect hid the reason
    (reproduced 2026-09-11 on uv 0.7.22 and 0.8.17). A swallowed install is
    how a container ends up with a different tree than the one reviewed.
    """
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    # Join continuations so a multi-line RUN is inspected as the single shell
    # command Docker actually executes.
    joined = dockerfile.replace("\\\n", " ")
    install_runs = [
        line for line in joined.splitlines()
        if line.startswith("RUN ") and "locks/requirements-lock-linux.txt" in line
    ]
    assert len(install_runs) == 1, f"expected exactly one dependency-install RUN, got {install_runs}"
    run = install_runs[0]
    assert "2>/dev/null" not in run and "2> /dev/null" not in run, (
        "the dependency-install RUN discards stderr; a failing install must fail the build visibly"
    )
    assert "||" not in run, (
        "the dependency-install RUN branches on '||'; a fallback resolver installs a different "
        "tree than the reviewed one, and the build stays green while it happens"
    )
    assert "pip install --no-cache-dir --require-hashes -r locks/requirements-lock-linux.txt" in run, (
        "the image must install the hashed Linux runtime lock"
    )


def test_dockerfile_builder_declares_pip_socket_budget() -> None:
    """The builder stage must widen pip's socket timeout itself.

    Workflow ``env:`` is visible to job steps and invisible to a ``docker
    build`` RUN. pip's default is a 15s read timeout; that is what failed
    the docker-build job (run 36409708059, job 108886754079) on
    ``https://pypi.org/simple/python-dateutil/``. The ARG defaults match
    ci.yml's ``PIP_DEFAULT_TIMEOUT`` / ``PIP_RETRIES`` pair, ENV publishes
    them to the pip process, and the runtime stage starts from its own
    FROM so those names stay out of the shipped image.
    """
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    stages = re.split(r"(?m)^FROM ", dockerfile)
    assert len(stages) == 3, "expected a preamble plus builder and runtime stages"
    builder, runtime = stages[1], stages[2]
    assert " AS builder" in builder.splitlines()[0]

    timeout_at = builder.index("ARG PIP_DEFAULT_TIMEOUT=60\n")
    retries_at = builder.index("ARG PIP_RETRIES=10\n")
    env_at = builder.index("ENV PIP_DEFAULT_TIMEOUT=${PIP_DEFAULT_TIMEOUT}")
    run_at = builder.index("\nRUN pip install ")
    assert "PIP_RETRIES=${PIP_RETRIES}" in builder[env_at:run_at]
    assert max(timeout_at, retries_at, env_at) < run_at

    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    ci_timeout = re.search(r'(?m)^  PIP_DEFAULT_TIMEOUT:\s*"(\d+)"\s*$', ci)
    ci_retries = re.search(r'(?m)^  PIP_RETRIES:\s*"(\d+)"\s*$', ci)
    assert ci_timeout and ci_timeout.group(1) == "60"
    assert ci_retries and ci_retries.group(1) == "10"

    assert "PIP_DEFAULT_TIMEOUT" not in runtime
    assert "PIP_RETRIES" not in runtime


def test_dockerfile_torch_preinstall_matches_constraints_pin() -> None:
    """The explicit CPU-torch pre-install and constraints.txt must move together.

    When constraints moved 2.12.1 -> 2.13.0 this line stayed behind, the build
    installed the old wheel, and the constrained resolve then failed. Asserting
    only that *some* torch== is present is exactly the assertion that passed
    that tree.
    """
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    # The torch wheel now comes from the hashed, exclusive-index Torch lock, so
    # the version lives in that lock file rather than inline in the Dockerfile.
    in_docker = re.search(
        r"pip install --no-cache-dir --require-hashes --no-deps "
        r"-r locks/requirements-torch-lock-linux\.txt --index-url "
        r"https://download\.pytorch\.org/whl/cpu",
        dockerfile,
    )
    assert in_docker, "Dockerfile must install the hashed CPU torch lock from the PyTorch CPU index"
    lock = re.search(r"(?m)^torch==(\S+)", (REPO_ROOT / "locks/requirements-torch-lock-linux.txt").read_text(encoding="utf-8"))
    assert lock, "locks/requirements-torch-lock-linux.txt carries no torch== pin"
    pinned = re.search(r"(?m)^torch==(\S+)", (REPO_ROOT / "constraints.txt").read_text(encoding="utf-8"))
    assert pinned, "constraints.txt carries no torch== pin"
    assert lock.group(1) == pinned.group(1), (
        f"locks/requirements-torch-lock-linux.txt pins torch=={lock.group(1)} but constraints.txt pins "
        f"torch=={pinned.group(1)}; keep the two in lock-step on every torch bump"
    )


def test_dockerfile_refreshes_ca_certificates_before_nonroot_user() -> None:
    """Both stages must remove the compromised root before using TLS or dropping root."""
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    _, builder, runtime = re.split(r"(?m)^FROM ", dockerfile)
    pin = "'ca-certificates=20250419+deb13u1'"
    assert builder.index(pin) < builder.index("\nRUN pip install ")
    assert runtime.index(pin) < runtime.index("\nUSER cyclaw")
    # --cert alone would still add base pip's stale vendored roots to truststore.
    bootstrap = builder[builder.index("\nRUN pip install "):].split("&&", 1)[0]
    assert "--use-deprecated=legacy-certs" in bootstrap
    assert "--cert=/etc/ssl/certs/ca-certificates.crt" in bootstrap
    for line in dockerfile.splitlines():
        if line.lstrip().startswith("#"):
            continue
        assert "apt-get upgrade" not in line
    from_lines = [
        line.strip()
        for line in dockerfile.splitlines()
        if line.startswith("FROM python:3.12-slim-trixie@sha256:")
    ]
    assert len(from_lines) == 2
    builder, runtime = from_lines
    assert builder.split(" AS ")[0] == runtime


def test_runtime_image_ships_without_pip() -> None:
    """pip runs only in the builder; the runtime image must not regain an installer (#1816)."""
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    _, builder, runtime = re.split(r"(?m)^FROM ", dockerfile)
    # The builder checks the resolved set while pip exists, then removes pip
    # before its site-packages is copied into the runtime stage.
    assert builder.index("python -m pip check") < builder.index("python -m pip uninstall --yes pip")
    # The base image's own pip, scripts and ensurepip wheel go before that copy.
    purge = runtime.index("/usr/local/lib/python3.12/ensurepip/_bundled/pip-*.whl")
    assert purge < runtime.index("COPY --from=builder /usr/local/lib/python3.12/site-packages")
    assert "/usr/local/bin/pip3" in runtime[:purge]
    # The runtime stage fails its own build if pip is importable again.
    assert "find_spec('pip') is not None" in runtime
    assert "python -m pip check" not in runtime


def test_compose_forces_builtin_seccomp_and_stage_one_baseline() -> None:
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    service = compose["services"]["cyclaw"]

    assert service["ports"] == ["127.0.0.1:8787:8787"]
    assert service["user"] == "1000:1000"
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert service["security_opt"] == ["no-new-privileges:true", "seccomp:builtin"]
    assert not list((REPO_ROOT / "deploy" / "seccomp").glob("*.json"))


def test_compose_requires_prepared_writable_bind_sources() -> None:
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    volumes = compose["services"]["cyclaw"]["volumes"]
    binds = {volume["target"]: volume for volume in volumes if isinstance(volume, dict)}
    for name in ("data", "index", "logs", "checkpoints"):
        mount = binds[f"/app/{name}"]
        assert mount["type"] == "bind"
        assert mount["source"] == f"./{name}"
        assert mount.get("read_only", False) is False
        assert mount["bind"]["create_host_path"] is False


def test_container_healthchecks_reject_http_error_statuses() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    compose_probe = compose["services"]["cyclaw"]["healthcheck"]["test"]

    docker_match = re.search(r'^\s*CMD python -c "([^"]+)" \|\| exit 1$', dockerfile, re.MULTILINE)
    assert docker_match, "Dockerfile healthcheck Python payload not found"
    assert compose_probe[:3] == ["CMD", "python", "-c"]
    probes = (docker_match.group(1), compose_probe[3])

    server = HTTPServer(("127.0.0.1", 0), _HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    probe_url = f"http://127.0.0.1:{server.server_address[1]}/health"
    try:
        for status_code, expected_success in ((200, True), (500, False)):
            _HealthHandler.status_code = status_code
            for probe in probes:
                local_probe = probe.replace("http://127.0.0.1:8787/health", probe_url)
                result = subprocess.run(  # noqa: S603 - fixed interpreter and repo-owned payload
                    [sys.executable, "-c", local_probe],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                assert (result.returncode == 0) is expected_success, result.stderr
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_apparmor_candidate_matches_writable_carveouts() -> None:
    profile = (REPO_ROOT / "deploy" / "apparmor" / "cyclaw-gate").read_text(
        encoding="utf-8"
    )
    overlay = yaml.safe_load(
        (REPO_ROOT / "deploy" / "apparmor" / "docker-compose.apparmor.yml").read_text(
            encoding="utf-8"
        )
    )

    assert overlay["services"]["cyclaw"]["security_opt"] == [
        "no-new-privileges:true",
        "apparmor:cyclaw-gate",
    ]
    for root in WRITABLE_ROOTS:
        assert f"{root}/** rwkl," in profile
    assert "/** r," in profile
    assert not any(line.strip().startswith("/** w") for line in profile.splitlines())
    assert "abstractions/base" not in profile
    assert "network netlink raw," in profile
    assert "deny network inet raw," in profile
    assert "deny network inet6 raw," in profile
    assert "deny network raw," not in profile
    assert "deny network packet," in profile
    assert "deny network alg," in profile
    assert "\n  signal,\n" not in profile
    assert "deny /sys/firmware/** rwklx," in profile
    assert "deny /sys/devices/virtual/powercap/** rwklx," in profile
    assert "deny /sys/kernel/security/** rwklx," in profile


def test_falco_models_index_writes_and_optional_tool_egress() -> None:
    rules = yaml.safe_load(
        (REPO_ROOT / "deploy" / "falco" / "falco_rules.yaml").read_text(encoding="utf-8")
    )
    entries = {
        entry.get("macro") or entry.get("list") or entry.get("rule"): entry
        for entry in rules
    }

    assert '/app/index/' in entries["cyclaw_expected_write_dir"]["condition"]
    assert "git" in entries["cyclaw_expected_exes"]["items"]
    assert "git-remote-http" in entries["cyclaw_expected_exes"]["items"]
    assert "git-remote-https" in entries["cyclaw_optional_network_exes"]["items"]
    assert entries["CyClaw optional tool outbound connection"]["priority"] == "NOTICE"
