#!/bin/bash
# Run CyClaw's "E2E - MacBook Pro" workflow once, on this Mac.
#
# Nothing here starts by itself: no LaunchAgent, no login item, no service.
# Each time you run this script (or double-click start-cyclaw-runner.command,
# which calls it) it does one run and then stops being a runner:
#   1. checks the Mac: arm64, not root, gh logged in as a repository admin,
#      Python 3.12, and Ollama with the configured model (unless --mock);
#   2. downloads GitHub's runner application if it is missing or out of date,
#      and checks the SHA-256 GitHub publishes for it;
#   3. registers a one-job (just-in-time) runner under a random label;
#   4. dispatches .github/workflows/macbook-e2e.yml for that label;
#   5. takes that one job, prints the result, and unregisters.
# Closing the window or pressing Ctrl-C cancels the run and unregisters.
#
# Install (from a CyClaw clone), both files at once:
#   install -d ~/Github-Runners/cyclaw
#   install -m 755 macos/github-runner/start-cyclaw-runner.* ~/Github-Runners/cyclaw/
#
# Options:
#   --mock         use the test model server instead of this Mac's Ollama
#
# It runs main and nothing else. The job runs as you, and the throwaway home it
# uses is not a sandbox, so a branch nobody has merged must not get here: bots
# can push branches to this repository too. Pull requests run the same steps on
# GitHub's hosted Mac instead.
#
# WHY THE GUARD: CyClaw is a public repository, so a stranger's pull request
# can ask for a self-hosted runner, and that job would run as you. Two things
# stop it here. The label is random and new on every start, so no job can be
# queued in advance to wait for this Mac. And job-guard.sh, which the runner
# calls before a job's first step, accepts only the run id this script just
# dispatched. For any other job it kills the runner's worker process: a guard
# that only returned an error would not be enough, because the runner still
# runs a failed job's `if: always()` steps (actions/runner JobExtension.cs
# and StepsRunner.cs, read 2026-12-27).
#
# macOS's stock bash 3.2 runs this.
set -euo pipefail

REPO="cgfixit/CyClaw"
WORKFLOW="macbook-e2e.yml"
# Must match models.local_llm.model in config.yaml.
MODEL_TAG="qwen3.8:27b-mlx"
BASE="${CYCLAW_RUNNER_HOME:-$HOME/Github-Runners/cyclaw}"
RUNNER_DIR="$BASE/runner"
GUARD="$BASE/job-guard.sh"
REFUSED="$BASE/refused-run"
LOCK="$BASE/.running"

# Homebrew, for a shell that was opened without it.
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"

model="ollama"
while [ $# -gt 0 ]; do
  case "$1" in
    --mock) model="mock"; shift ;;
    -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
    *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
  esac
done

say() { printf '[cyclaw-runner] %s\n' "$1"; }
die() { printf '[cyclaw-runner] ERROR: %s\n' "$1" >&2; exit 1; }
api() { gh api -H "X-GitHub-Api-Version: 2022-11-28" "$@"; }

# ---------------------------------------------------------------- 1. checks
[ "$(uname -s) $(uname -m)" = "Darwin arm64" ] || die "this needs an Apple Silicon Mac."
[ "$(id -u)" != 0 ] || die "do not run this as root or with sudo."
command -v gh >/dev/null || die "GitHub CLI not found. Install it (brew install gh), then run: gh auth login"
command -v python3.12 >/dev/null || die "python3.12 not found. Install it: brew install python@3.12"
admin="$(api "repos/$REPO" --jq .permissions.admin 2>/dev/null)" \
  || die "gh cannot read $REPO. Run: gh auth login"
[ "$admin" = true ] || die "the account gh is logged in as is not an admin of $REPO."
if [ "$model" = ollama ]; then
  tags="$(curl -fsS --max-time 10 http://127.0.0.1:11434/api/tags 2>/dev/null)" \
    || die "Ollama is not answering on 127.0.0.1:11434. Start it, or use --mock."
  case "$tags" in
    *"\"$MODEL_TAG\""*) ;;
    *) die "Ollama does not have $MODEL_TAG. Run: ollama pull $MODEL_TAG   (or use --mock)" ;;
  esac
fi

mkdir -p "$BASE"
if ! mkdir "$LOCK" 2>/dev/null; then
  other="$(cat "$LOCK/pid" 2>/dev/null || true)"
  if [ -n "$other" ] && kill -0 "$other" 2>/dev/null; then
    die "already running in another window (pid $other)."
  fi
  say "clearing a lock left by an earlier window that closed"
  mkdir -p "$LOCK"
fi
echo "$$" > "$LOCK/pid"

# --------------------------------------------------- clean up, however we end
runner_id=""
run_id=""
finished=0
cleanup() {
  trap - EXIT INT TERM HUP
  if [ -n "$run_id" ] && [ "$finished" = 0 ]; then
    api -X POST "repos/$REPO/actions/runs/$run_id/cancel" >/dev/null 2>&1 || true
  fi
  # GitHub has already removed a runner that took its job, so a 404 is normal.
  if [ -n "$runner_id" ]; then
    api -X DELETE "repos/$REPO/actions/runners/$runner_id" >/dev/null 2>&1 || true
  fi
  rm -f "$RUNNER_DIR/.runner" "$RUNNER_DIR/.credentials" "$RUNNER_DIR/.credentials_rsaparams"
  rm -rf "$LOCK"
  say "this Mac is no longer a runner." 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

# ----------------------------------------------------- 2. runner application
release="$(api "repos/$REPO/actions/runners/downloads" \
  --jq '.[] | select(.os == "osx" and .architecture == "arm64") | [.filename, .download_url, .sha256_checksum // ""] | @tsv')" \
  || die "could not ask GitHub for the runner download."
IFS=$'\t' read -r file url sha <<< "$release"
if [ "$(cat "$RUNNER_DIR/.cyclaw-installed" 2>/dev/null || true)" != "$file" ]; then
  [ -n "$file" ] && [ -n "$url" ] || die "GitHub listed no arm64 macOS runner."
  [ -n "$sha" ] || die "GitHub published no SHA-256 for $file; not installing it unchecked."
  say "downloading $file"
  curl -fL --progress-bar -o "$BASE/$file" "$url"
  echo "$sha  $BASE/$file" | shasum -a 256 -c - >/dev/null \
    || { rm -f "$BASE/$file"; die "$file does not match its published SHA-256."; }
  rm -rf "$RUNNER_DIR"
  mkdir -p "$RUNNER_DIR"
  tar -xzf "$BASE/$file" -C "$RUNNER_DIR"
  rm -f "$BASE/$file"
  echo "$file" > "$RUNNER_DIR/.cyclaw-installed"
fi

# --------------------------------------------------- 3. register, 4. dispatch
label="cyclaw-mac-$(openssl rand -hex 8)"
registration="$(api -X POST "repos/$REPO/actions/runners/generate-jitconfig" \
  -f name="$label" -F runner_group_id=1 -f "labels[]=$label" -f work_folder=_work \
  --jq '[.runner.id, .encoded_jit_config] | @tsv')" \
  || die "could not register this Mac as a runner."
IFS=$'\t' read -r runner_id jit_config <<< "$registration"

dispatched="$(api -X POST "repos/$REPO/actions/workflows/$WORKFLOW/dispatches" \
  -f ref=main -F return_run_details=true \
  -f "inputs[runner_label]=$label" -f "inputs[model]=$model" \
  --jq '[.workflow_run_id, .html_url] | @tsv')" \
  || die "could not start $WORKFLOW. It has to be on main before GitHub will start it."
IFS=$'\t' read -r run_id run_url <<< "$dispatched"
case "$run_id" in ''|*[!0-9]*) run_id=""; die "GitHub returned no run id for the dispatch." ;; esac

rm -f "$REFUSED"
cat > "$GUARD" <<GUARD_EOF
#!/bin/bash
# Written by start-cyclaw-runner.sh on every start; edits are overwritten.
if [ "\${GITHUB_RUN_ID:-}" = "$run_id" ]; then
  echo "This is run $run_id, the one this Mac was started for."
  exit 0
fi
# The runner starts this with \`bash -e\`; nothing below may end it early.
set +e
echo "\${GITHUB_RUN_ID:-unknown}" > "$REFUSED"
# The parent is Runner.Worker, which runs the job's steps. Returning, even with
# an error, would let it go on to them, so never return while it is alive.
while kill -0 "\$PPID" 2>/dev/null; do
  kill -KILL "\$PPID" 2>/dev/null
  sleep 1
done
exit 1
GUARD_EOF
chmod 700 "$GUARD"

# --------------------------------------------------------------- 5. one job
say "run: $run_url"
say "model: $model   branch: main"
say "Keep this window open until the run ends. Closing it cancels the run."
(
  # Only these variables reach the job: not your tokens or API keys.
  for name in $(compgen -e); do
    case "$name" in
      HOME|USER|LOGNAME|SHELL|PATH|LANG|TMPDIR) ;;
      *) unset "$name" 2>/dev/null || true ;;
    esac
  done
  export ACTIONS_RUNNER_HOOK_JOB_STARTED="$GUARD"
  # In the environment, not an argument: arguments show in `ps`.
  export ACTIONS_RUNNER_INPUT_JITCONFIG="$jit_config"
  cd "$RUNNER_DIR"
  exec caffeinate -is ./run.sh
) || say "the runner application exited with an error"
if [ -f "$REFUSED" ]; then
  say "REFUSED a job this window did not start: https://github.com/$REPO/actions/runs/$(cat "$REFUSED")"
  die "none of its steps ran. Look at who started it, then start again."
fi

# The result reaches GitHub a few seconds after the runner exits.
result=""
for _ in 1 2 3 4 5 6 7 8 9 10; do
  result="$(api "repos/$REPO/actions/runs/$run_id" --jq '.conclusion // ""' 2>/dev/null || true)"
  [ -z "$result" ] || break
  sleep "${CYCLAW_RUNNER_POLL_SECONDS:-3}"
done
if [ -z "$result" ]; then
  die "the run did not finish; cancelling it. See $run_url"
fi
finished=1
say "result: $result   $run_url"
[ "$result" = success ]
