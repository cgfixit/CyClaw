"""Contract for refresh-locks.yml, the hosted arm64 macOS lock regeneration job.

The job exists so the hashed locks can be regenerated without the operator's
Mac. These tests pin the properties that make that safe: it can only read the
repository, it runs the two refresh scripts unmodified on the host they
require, and it covers every input those scripts fingerprint.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOW = _ROOT / ".github" / "workflows" / "refresh-locks.yml"
_REFRESH_SCRIPTS = ("scripts/refresh-runtime-lock.sh", "scripts/refresh-ci-locks.sh")


def _text() -> str:
    return _WORKFLOW.read_text(encoding="utf-8")


def _code(text: str) -> str:
    """The workflow without comment-only lines, so prose cannot satisfy a rule."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def _pull_request_paths(text: str) -> set[str]:
    block = text.split("  pull_request:\n", 1)[1].split("  workflow_dispatch:", 1)[0]
    return set(re.findall(r"^\s+- '([^']+)'\s*$", block, flags=re.MULTILINE))


def test_job_can_only_read_the_repository() -> None:
    """A lock job that could push would let a PR rewrite hashes unreviewed."""
    code = _code(_text())
    assert "permissions: {}" in code
    assert re.findall(r"^\s+([a-z-]+): (read|write)\b", code, flags=re.MULTILINE) == [("contents", "read")]
    assert "persist-credentials: false" in code
    assert "pull_request_target" not in code
    assert "secrets." not in code
    assert not re.search(r"\bgit (push|commit)\b", code)


def test_runs_the_unmodified_scripts_on_the_host_they_require() -> None:
    """`macos-latest` is the arm64 runner both scripts' own host check accepts."""
    code = _code(_text())
    assert "runs-on: macos-latest" in code
    for script in _REFRESH_SCRIPTS:
        assert f"bash {script}" in code
        guard = (_ROOT / script).read_text(encoding="utf-8")
        assert '"$(uname -s)" != "Darwin"' in guard and '"$(uname -m)" != "arm64"' in guard
    assert "python-version: '3.12'" in code
    assert "scripts/check_lock_contract.py" in code


def test_every_fingerprinted_input_triggers_the_job() -> None:
    """A lock input missing from `paths` would change the locks' fingerprint
    without ever asking this job for the regenerated set."""
    paths = _pull_request_paths(_text())
    for record in ("runtime-inputs.json", "ci-inputs.json"):
        inputs = json.loads((_ROOT / "locks" / record).read_text(encoding="utf-8"))["inputs"]
        for name in inputs:
            covered = name in paths or (
                name.startswith("scripts/ci-lock-inputs/") and "scripts/ci-lock-inputs/**" in paths
            )
            assert covered, f"{name} ({record}) does not trigger refresh-locks.yml"
    assert ".github/workflows/refresh-locks.yml" in paths


def test_uv_is_pinned_by_version_and_hash() -> None:
    """The lock bytes depend on the uv release, and uv below 0.13.4 still
    trusts the distrusted emSign root (GHSA-hq85-5cpj-mr62)."""
    code = _code(_text())
    match = re.search(r"uv==(\d+)\.(\d+)\.(\d+) --hash=sha256:[0-9a-f]{64}", code)
    assert match, "uv must be installed from an exact version and wheel hash"
    assert tuple(int(part) for part in match.groups()) >= (0, 13, 4)
    assert "--require-hashes" in code


def test_workflow_input_never_reaches_the_shell_as_text() -> None:
    """`upgrade_packages` goes through the environment; the scripts validate it."""
    code = _code(_text())
    assert "UPGRADE_PACKAGES: ${{ inputs.upgrade_packages }}" in code
    run_blocks = re.findall(r"run: \|\n((?:\s{10,}.*\n?)+)", code)
    assert run_blocks, "expected multi-line run blocks"
    assert not any("${{" in block for block in run_blocks)


def test_a_difference_is_reported_and_published_not_failed() -> None:
    code = _code(_text())
    assert "git diff --binary -- locks/" in code
    assert "GITHUB_STEP_SUMMARY" in code
    assert "name: refreshed-locks" in code
    assert "if-no-files-found: error" in code
    assert "git diff --exit-code" not in code
