"""Regression contract for codex-apply-fixes.yml's controls around secrets.CODEX.

The candidate job holds the Codex API key (behind the action's non-dumpable
proxy) while Codex works on the PR tree, so the workflow adds three controls:
same-user ptrace isolation before Codex runs, a refusal to publish a patch that
adds a credential-shaped string, and redaction of credential-shaped strings in
the final message posted to the PR. These tests run each control's own code,
extracted from the workflow, against synthetic input. Fake credentials are built
at runtime so no token-shaped literal sits in this file.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

_WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "codex-apply-fixes.yml"

_OPENAI_PROJECT = "sk-" + "proj-" + "Ab1_" * 8
_OPENAI_LEGACY = "sk-" + "Z9" * 20
_GITHUB_APP = "gh" + "s_" + "q" * 36
_GITHUB_PAT = "github" + "_pat_" + "x" * 50
_CREDENTIALS = [_OPENAI_PROJECT, _OPENAI_LEGACY, _GITHUB_APP, _GITHUB_PAT]
_BENIGN = ["sk-ant-api03-testkey", "risk-assessment-notes", "ghs_short", "the github_pat_ prefix"]


def _jobs() -> dict:
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _publish_regex() -> str:
    run = next(step for step in _jobs()["publish"]["steps"] if step.get("id") == "prepare")["run"]
    line = next(line for line in run.splitlines() if "if grep -E -q" in line)
    return line.split("'")[1]


def _staged_diff_argv() -> list[str]:
    run = next(step for step in _jobs()["publish"]["steps"] if step.get("id") == "prepare")["run"]
    line = next(line.strip() for line in run.splitlines() if '> "$RUNNER_TEMP/staged.diff"' in line)
    argv = shlex.split(line.split(">", 1)[0])
    assert argv[0] == "git_safe"
    return argv[1:]


def _redaction_source() -> str:
    step = _jobs()["report"]["steps"][0]
    script = step["with"]["script"]
    start = script.index("const credentialShaped")
    end = script.index(".trim();", start) + len(".trim();")
    return script[start:end]


def test_ptrace_isolation_runs_before_codex() -> None:
    steps = _jobs()["candidate"]["steps"]
    names = [step.get("name", "") for step in steps]
    guard = names.index("Enforce same-user ptrace isolation before Codex")
    codex = next(i for i, step in enumerate(steps) if step.get("id") == "run_codex")
    assert guard < codex
    run = steps[guard]["run"]
    assert "set -euo pipefail" in run
    assert '[ -r "$scope_file" ]' in run  # fail closed without Yama
    assert '[ "$(cat "$scope_file")" -ge 1 ]' in run


def test_codex_keeps_the_drop_sudo_strategy() -> None:
    codex = next(step for step in _jobs()["candidate"]["steps"] if step.get("id") == "run_codex")
    assert codex["with"]["safety-strategy"] == "drop-sudo"


@pytest.mark.parametrize("credential", _CREDENTIALS)
def test_publish_regex_matches_added_credentials(credential: str) -> None:
    pattern = re.compile(_publish_regex())
    assert pattern.search(f"+API_KEY = '{credential}'")
    # Context and removed lines are not what the patch adds.
    assert not pattern.search(f"-API_KEY = '{credential}'")


@pytest.mark.parametrize("text", _BENIGN)
def test_publish_regex_ignores_ordinary_text(text: str) -> None:
    assert not re.search(_publish_regex(), f"+{text}")


@pytest.mark.skipif(shutil.which("grep") is None, reason="grep is not installed")
def test_publish_refusal_under_real_grep(tmp_path: Path) -> None:
    grep = shutil.which("grep") or "grep"
    # Hand grep the pattern in a file. Git for Windows ships an MSYS grep, and
    # MSYS brace-expands argv from native callers, so "{20,}" would be mangled.
    patterns = tmp_path / "patterns.txt"
    patterns.write_text(_publish_regex() + "\n", encoding="utf-8")
    clean = tmp_path / "clean.diff"
    clean.write_text("+++ b/gate.py\n+value = 1\n", encoding="utf-8")
    leaked = tmp_path / "leaked.diff"
    leaked.write_text(f"+++ b/gate.py\n+value = '{_GITHUB_APP}'\n", encoding="utf-8")
    for path, expected in ((clean, 1), (leaked, 0)):
        result = subprocess.run(  # noqa: S603 -- the workflow's own pattern on synthetic input
            [grep, "-E", "-q", "-f", str(patterns), str(path)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == expected, (path.name, result.stderr)


def test_publish_scan_reads_binary_files_as_text() -> None:
    assert "--text" in _staged_diff_argv()


@pytest.mark.skipif(shutil.which("git") is None or shutil.which("grep") is None, reason="git and grep are required")
def test_publish_refuses_a_credential_inside_a_binary_file(tmp_path: Path) -> None:
    # A NUL byte makes git treat the file as binary. Without --text the diff
    # says only "Binary files ... differ" and the credential goes unseen.
    git = shutil.which("git") or "git"
    grep = shutil.which("grep") or "grep"
    repo = tmp_path / "repo"
    repo.mkdir()

    def run(*argv: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(  # noqa: S603 -- fixed git/grep argv on a scratch repo
            list(argv), cwd=repo, capture_output=True, timeout=30, check=False
        )

    assert run(git, "init", "-q").returncode == 0
    assert (
        run(
            git,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "base",
        ).returncode
        == 0
    )
    (repo / "sample.bin").write_bytes(b"header\0\0\n" + _GITHUB_APP.encode() + b"\n")
    assert run(git, "add", "sample.bin").returncode == 0
    patterns = tmp_path / "patterns.txt"
    patterns.write_text(_publish_regex() + "\n", encoding="utf-8")

    def refused(argv: list[str]) -> bool:
        diff = run(git, *argv)
        assert diff.returncode == 0, diff.stderr
        staged = tmp_path / "staged.diff"
        staged.write_bytes(diff.stdout)
        return run(grep, "-E", "-q", "-f", str(patterns), str(staged)).returncode == 0

    argv = _staged_diff_argv()
    assert refused(argv)
    assert not refused([arg for arg in argv if arg != "--text"])


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_final_message_redaction_under_node(tmp_path: Path) -> None:
    program = tmp_path / "redact.js"
    program.write_text(
        "process.env.CODEX_FINAL_MESSAGE = process.argv[2];\n"
        + _redaction_source()
        + "\nconsole.log(JSON.stringify(agentText));\n",
        encoding="utf-8",
    )
    message = "Done. " + " ".join(_CREDENTIALS) + " " + " ".join(_BENIGN)
    result = subprocess.run(  # noqa: S603 -- the workflow's own JS on synthetic input
        [shutil.which("node") or "node", str(program), message],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    redacted = json.loads(result.stdout)
    for credential in _CREDENTIALS:
        assert credential not in redacted
    assert redacted.count("[redacted credential-shaped string]") == len(_CREDENTIALS)
    for text in _BENIGN:
        assert text in redacted
