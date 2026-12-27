"""Only a complete manifest-only Dependabot proposal can defer duplicate work."""

import json
from pathlib import Path

import pytest
import yaml

from scripts.check_lock_contract import catalog, contract
from scripts.dependabot_preflight import should_defer

_WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
_DIFF = b"M\0constraints.txt\0M\0requirements.txt\0"


@pytest.fixture
def proposal(tmp_path: Path) -> Path:
    """Build both lock families with one fixture package, independent of the PR's real pin state."""
    locks = tmp_path / "locks"
    locks.mkdir()
    (tmp_path / "pyproject.toml").write_text("[project]\n")
    (tmp_path / "constraints.txt").write_text("probe==1\n")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/check_lock_contract.py").touch()
    for group, script in (("runtime", "refresh-runtime-lock.sh"), ("ci", "refresh-ci-locks.sh")):
        for name, source in catalog(group).items():
            path = tmp_path / source
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("probe==1\n")
            (locks / name).write_text("probe==1 \\\n    --hash=sha256:" + "1" * 64 + "\n")
        (tmp_path / "scripts" / script).touch()
        record = contract(tmp_path, group, locks)
        (locks / f"{group}-inputs.json").write_text(json.dumps(record))
    return tmp_path


def test_only_known_lock_drift_defers(proposal: Path) -> None:
    assert not should_defer(proposal, _DIFF, "2")
    manifest = proposal / "requirements.txt"
    manifest.write_text("probe==2\n")
    assert should_defer(proposal, _DIFF, "2")
    manifest.write_text("probe==1\n")
    assert not should_defer(proposal, _DIFF, "2")
    manifest.write_text("invalid requirement\n")
    assert not should_defer(proposal, _DIFF, "2")


def test_both_lock_fingerprints_and_constraints(proposal: Path) -> None:
    for name in ("requirements.txt", "requirements-test.txt", "constraints.txt"):
        path = proposal / name
        original = path.read_text()
        diff = b"M\0" + name.encode() + b"\0"
        path.write_text(original + "# changed\n")
        assert should_defer(proposal, diff, "1")
        path.write_text(original)
    (proposal / "constraints.txt").write_text("probe==2\n")
    assert should_defer(proposal, b"M\0constraints.txt\0", "1")


def test_only_dependency_tables_in_pyproject_trigger_a_refresh(proposal: Path) -> None:
    path = proposal / "pyproject.toml"
    diff = b"M\0pyproject.toml\0"
    path.write_text('[project]\nversion = "2.0"\n')
    assert not should_defer(proposal, diff, "1")
    path.write_text('[project]\ndependencies = ["probe==2"]\n')
    assert should_defer(proposal, diff, "1")
    path.write_text("[project\n")
    assert not should_defer(proposal, diff, "1")


def test_partial_or_mixed_diff_never_defers(proposal: Path) -> None:
    (proposal / "requirements.txt").write_text("probe==2\n")
    for diff, count in (
        (b"", "0"),
        (_DIFF, ""),
        (_DIFF, "3"),
        (_DIFF[:-1], "2"),
        (_DIFF + _DIFF, "4"),
        (_DIFF + b"M\0locks/runtime-inputs.json\0", "3"),
        (_DIFF + b"M\0environment.yml\0", "3"),
        (_DIFF + b"M\0gate.py\0", "3"),
        (b"M\0requirements.txt\nM\tconstraints.txt\0", "1"),
        (b"D\0requirements.txt\0", "1"),
    ):
        assert not should_defer(proposal, diff, count), (diff, count)


def test_required_jobs_are_independent_of_the_preflight() -> None:
    jobs = yaml.safe_load((_WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    for name in ("test", "invariant-guard", "dotenv-guard"):
        job = jobs[name]
        assert "needs" not in job and "if" not in job and not job.get("continue-on-error")
    assert set(jobs["test"]["strategy"]["matrix"]["os"]) == {
        "ubuntu-latest",
        "ubuntu-22.04",
        "windows-latest",
        "macos-latest",
    }
