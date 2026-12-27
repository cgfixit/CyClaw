"""macos/github-runner/: the on-demand e2e runner for the operator's Mac.

The start script runs for real here, with `gh`, `curl`, `uname`, `caffeinate`
and GitHub's runner application replaced by stubs. The property that matters
most is the guard: this repository is public, so a job other than the one the
script dispatched must not get to run a single step on the Mac.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tarfile
from hashlib import sha256
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[1]
_DIR = _ROOT / "macos" / "github-runner"
_SCRIPT = _DIR / "start-cyclaw-runner.sh"
_COMMAND = _DIR / "start-cyclaw-runner.command"
_WORKFLOW = _ROOT / ".github" / "workflows" / "macbook-e2e.yml"

_posix_only = pytest.mark.skipif(sys.platform == "win32", reason="bash scripts for macOS")

_RUN_ID = "4242"

_GH = r"""#!/bin/bash
echo "$*" >> "$STUB/gh.log"
case "$*" in
  *permissions.admin*) echo "${STUB_ADMIN:-true}" ;;
  *runners/downloads*) printf 'runner-1.tar.gz\thttps://example.invalid/runner-1.tar.gz\t%s\n' "$(cat "$STUB/sha")" ;;
  *generate-jitconfig*) printf '77\tSklUQ09ORklH\n' ;;
  *dispatches*) printf '4242\thttps://example.invalid/runs/4242\n' ;;
  *runs/4242/cancel*) ;;
  *runs/4242*) echo "${STUB_RESULT-success}" ;;
  *"-X DELETE"*) ;;
  *) echo "unexpected gh call: $*" >&2; exit 1 ;;
esac
"""

_CURL = r"""#!/bin/bash
case "$*" in
  *api/tags*) [ -z "${STUB_NO_OLLAMA:-}" ] || exit 7; echo '{"models":[{"name":"qwen3.8:27b-mlx"}]}' ;;
  *) while [ $# -gt 0 ]; do [ "$1" = -o ] && cp "$STUB/runner-1.tar.gz" "$2"; shift; done ;;
esac
"""

# Behaves like the real worker: the guard's failure alone does not stop an
# `if: always()` step, so only killing this process keeps the step from running.
_WORKER = r"""#!/bin/bash
env > "$HOME/job-env.txt"
GITHUB_RUN_ID="$(cat "$HOME/job-run-id")" bash -e "$ACTIONS_RUNNER_HOOK_JOB_STARTED" > "$HOME/guard.txt" 2>&1 || true
echo ran > "$HOME/always-step.txt"
"""

_RUN_SH = '#!/bin/bash\ntouch .runner .credentials\nbash "$PWD/bin/Runner.Worker" spawnclient 1 2\nexit 0\n'


class Mac:
    def __init__(self, tmp: Path) -> None:
        self.home = tmp / "home"
        self.stub = tmp / "stub"
        self.base = self.home / "Github-Runners" / "cyclaw"
        bin_dir = tmp / "bin"
        for path in (self.home, self.stub, bin_dir):
            path.mkdir()
        payload = tmp / "payload"
        (payload / "bin").mkdir(parents=True)
        (payload / "run.sh").write_text(_RUN_SH)
        (payload / "bin" / "Runner.Worker").write_text(_WORKER)
        (payload / "run.sh").chmod(0o755)
        archive = self.stub / "runner-1.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for item in payload.iterdir():
                tar.add(item, arcname=item.name)
        (self.stub / "sha").write_text(sha256(archive.read_bytes()).hexdigest())
        stubs = {
            "gh": _GH,
            "curl": _CURL,
            "uname": '#!/bin/bash\n[ "$1" = -s ] && echo Darwin || echo arm64\n',
            "caffeinate": '#!/bin/bash\nshift\nexec "$@"\n',
            "python3.12": "#!/bin/bash\n",
            "id": "#!/bin/bash\necho 501\n",
        }
        for name, text in stubs.items():
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        self.job_run_id(_RUN_ID)
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "STUB": str(self.stub),
            "CYCLAW_RUNNER_POLL_SECONDS": "0",
            "GH_TOKEN": "operator-token",
            "CYCLAW_API_KEY": "operator-key",
        }

    def job_run_id(self, value: str) -> None:
        (self.home / "job-run-id").write_text(value)

    def start(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", str(_SCRIPT), *args], env=self.env | env, capture_output=True, text=True, timeout=60
        )

    def gh_calls(self) -> str:
        log = self.stub / "gh.log"
        return log.read_text() if log.exists() else ""


@pytest.fixture
def mac(tmp_path: Path) -> Mac:
    return Mac(tmp_path)


@_posix_only
def test_one_start_is_one_run_then_unregisters(mac: Mac) -> None:
    done = mac.start()
    assert done.returncode == 0, done.stdout + done.stderr
    calls = mac.gh_calls()
    label = re.search(r"labels\[\]=(cyclaw-mac-[0-9a-f]{16}) ", calls)
    assert label and f"inputs[runner_label]={label[1]}" in calls
    assert "ref=main" in calls and "inputs[model]=ollama" in calls
    assert calls.count("generate-jitconfig") == calls.count("dispatches") == 1
    assert "-X DELETE repos/cgfixit/CyClaw/actions/runners/77" in calls
    assert "/cancel" not in calls
    assert (mac.home / "always-step.txt").exists()
    assert not (mac.base / ".running").exists()
    assert not (mac.base / "runner" / ".credentials").exists()

    first = label[1]
    assert mac.start().returncode == 0
    assert len(set(re.findall(r"labels\[\]=(\S+)", mac.gh_calls())) - {first}) == 1, "the label must be new every start"


@_posix_only
def test_a_job_the_script_did_not_dispatch_never_runs_a_step(mac: Mac) -> None:
    mac.job_run_id("666")
    done = mac.start(STUB_RESULT="")
    assert "REFUSED a job" in done.stdout and "/actions/runs/666" in done.stdout
    assert not (mac.home / "always-step.txt").exists()
    assert done.returncode != 0
    assert "runs/4242/cancel" in mac.gh_calls()


@_posix_only
def test_the_job_does_not_inherit_the_operators_secrets(mac: Mac) -> None:
    assert mac.start().returncode == 0
    job_env = (mac.home / "job-env.txt").read_text()
    assert "operator-token" not in job_env and "operator-key" not in job_env
    assert "ACTIONS_RUNNER_HOOK_JOB_STARTED=" in job_env


@_posix_only
@pytest.mark.parametrize(
    ("env", "message"),
    [({"STUB_ADMIN": "false"}, "not an admin"), ({"STUB_NO_OLLAMA": "1"}, "Ollama is not answering")],
)
def test_a_failed_check_registers_nothing(mac: Mac, env: dict[str, str], message: str) -> None:
    done = mac.start(**env)
    assert done.returncode == 1 and message in done.stderr
    assert "generate-jitconfig" not in mac.gh_calls()


@_posix_only
def test_mock_works_without_ollama_and_a_failed_run_is_a_failed_exit(mac: Mac) -> None:
    done = mac.start("--mock", STUB_NO_OLLAMA="1", STUB_RESULT="failure")
    assert done.returncode == 1 and "result: failure" in done.stdout
    assert "inputs[model]=mock" in mac.gh_calls()


@_posix_only
def test_only_main_can_run_on_the_mac(mac: Mac) -> None:
    """The job runs as the operator, so an unmerged branch must not reach it."""
    done = mac.start("--ref", "claude/x")
    assert done.returncode == 2 and "unknown option" in done.stderr
    assert mac.gh_calls() == ""


@_posix_only
def test_a_runner_download_with_the_wrong_hash_is_not_installed(mac: Mac) -> None:
    (mac.stub / "sha").write_text("0" * 64)
    done = mac.start()
    assert done.returncode == 1 and "does not match" in done.stderr
    assert not (mac.base / "runner").exists()
    assert "generate-jitconfig" not in mac.gh_calls()


@_posix_only
def test_a_second_window_is_refused(mac: Mac) -> None:
    lock = mac.base / ".running"
    lock.mkdir(parents=True)
    (lock / "pid").write_text(str(os.getpid()))
    done = mac.start()
    assert done.returncode == 1 and "already running" in done.stderr
    assert (lock / "pid").exists(), "the first window's lock must survive"


@_posix_only
def test_the_command_file_calls_the_installed_script(mac: Mac) -> None:
    mac.base.mkdir(parents=True)
    (mac.base / _SCRIPT.name).write_text('#!/bin/bash\necho "called with $*"\nexit 3\n')
    done = subprocess.run(
        ["/bin/bash", str(_COMMAND), "--mock"],
        env=mac.env,
        capture_output=True,
        text=True,
        timeout=30,
        start_new_session=True,
    )
    assert done.returncode == 3 and "called with --mock" in done.stdout


def test_the_guard_does_not_look_its_target_up_by_name() -> None:
    """macOS's pkill and pgrep leave out their own ancestors, and the worker is
    one: matching by name stopped the job on Linux and did nothing on a Mac."""
    guard = _SCRIPT.read_text(encoding="utf-8").split("<<GUARD_EOF", 1)[1].split("\nGUARD_EOF", 1)[0]
    assert 'kill -KILL "\\$PPID"' in guard
    assert "pkill" not in guard and "pgrep" not in guard


def test_nothing_starts_at_login() -> None:
    for path in (_SCRIPT, _COMMAND):
        code = "\n".join(line for line in path.read_text(encoding="utf-8").splitlines() if not line.startswith("#"))
        assert not re.search(r"launchctl|LaunchAgents|svc\.sh|crontab|osascript|config\.sh", code), path.name


def test_script_checks_for_the_model_cyclaw_ships() -> None:
    config = yaml.safe_load((_ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert f'MODEL_TAG="{config["models"]["local_llm"]["model"]}"' in _SCRIPT.read_text(encoding="utf-8")


def test_workflow_never_sends_a_pull_request_to_the_mac_or_touches_its_install() -> None:
    text = _WORKFLOW.read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    workflow = yaml.safe_load(text)
    assert workflow["permissions"] == {}
    # `inputs` is empty on pull_request, so the label falls back to a hosted machine.
    assert workflow["jobs"]["e2e"]["runs-on"] == "${{ inputs.runner_label || 'macos-latest' }}"
    assert "pull_request_target" not in code and "secrets." not in code
    assert "persist-credentials: false" in code
    # uninstall unloads the operator's LaunchAgents and frees port 8787.
    assert "uninstall-cyclaw" not in code and "security " not in code
    assert "HOME=$RUNNER_TEMP/cyclaw-e2e-home" in code
    assert "--gateway-port 18787" in code
