# locks/

Hashed dependency closures for Docker, setup, and CI. `pip install
--require-hashes -r locks/<file>` rejects changed artifacts. Regenerate locks
and fingerprint records; never edit them manually.

## What each family is for

| Files | Installs | Owned by |
|---|---|---|
| `requirements-lock-{linux,macos,windows}.txt` | the runtime closure (`requirements.txt` under `constraints.txt`) | `scripts/refresh-runtime-lock.sh` |
| `requirements-torch-lock-{linux,macos,windows}.txt` | torch alone, installed first | `scripts/refresh-runtime-lock.sh` |
| `requirements-test-lock-{linux,macos,windows}.txt` | the test tools (`requirements-test.txt`) | `scripts/refresh-ci-locks.sh` |
| `requirements-ci-*-lock-*.txt` | one lock per CI job's tool set (smoke, yaml, ruff, cel, numbat, numbat-contract, postgres, bandit) | `scripts/refresh-ci-locks.sh` |
| `requirements-extra-lock-*.txt` | optional extras (postgres, pgvector, dev) | `scripts/refresh-ci-locks.sh` |
| `runtime-inputs.json`, `ci-inputs.json` | SHA-256 of every input and output of the two refresh scripts | written by the refresh scripts |

The CI job inputs live in `scripts/ci-lock-inputs/*.txt`.

## Install order

Torch goes first and on its own (`--no-deps`), then the runtime lock, then the
test lock. Linux and Windows take the CPU build from the PyTorch CPU index
(`torch==X+cpu`); macOS takes plain `torch` with no `--index-url`, because
there is no `+cpu` wheel for it. Use the macOS block of the setup guide on
macOS and do not "fix" the pin. The exact commands are in `CLAUDE.md` §8 and
`setup-guide.md`.

## Changing a pin

1. Edit the input (`constraints.txt`, `pyproject.toml`, `requirements*.txt`,
   or a file under `scripts/ci-lock-inputs/`). The torch pin also lives in
   `environment.yml`; change it in the same commit.
2. Run every affected refresh script. A `constraints.txt` change affects both
   groups, even if one group's resolved versions stay the same. Both refuse
   to run anywhere except an arm64
   macOS host (`lock generation requires the supported arm64 macOS host`), so
   lock regeneration cannot be done from a Linux container. Regenerate; never
   hand-merge a lock. Without a Mac, let the hosted runner do it (next
   section).
3. Run the checks below before pushing.

The refresh scripts seed their staging directory with the tracked locks, so
existing transitive pins are kept as preferences. Only the pins you changed
(and what they force) should move.

To deliberately refresh selected transitives, pass a repeated
`--upgrade-package NAME` to either script; put exact version bounds in
`constraints.txt`. For example:

```bash
scripts/refresh-runtime-lock.sh --upgrade-package certifi --upgrade-package opentelemetry-api --upgrade-package aiohttp
scripts/refresh-ci-locks.sh --upgrade-package certifi --upgrade-package opentelemetry-api --upgrade-package aiohttp
```

Targets affect non-Torch compiles; Torch retains its separate contract.
Untargeted pins remain preferred unless resolution requires changes. Global
upgrades and arbitrary compiler options are rejected.

Both groups fingerprint `constraints.txt`; refresh both after any edit.
Requirements/input files normalize CRLF before hashing, but even comments
change their fingerprints. Refresh scripts and the checker are also hashed.
For `pyproject.toml`, only Python/dependency metadata participates.

Run from the repository root with Python 3.12 and `uv` available:

```bash
bash scripts/refresh-runtime-lock.sh
bash scripts/refresh-ci-locks.sh
```

`PYTHON_BIN`, `UV_BIN`, and `UV_CACHE_DIR` select the interpreter, compiler,
and cache. Linux/Windows locks target x86_64; macOS locks target the native
arm64 host. Successful cross-platform resolution is not proof of installation
on every platform; the hosted install matrix supplies that separate evidence.

## Regenerating without a Mac

`.github/workflows/refresh-locks.yml` runs both refresh scripts, unmodified,
on GitHub's hosted Apple Silicon runner (`macos-latest`), which passes their
host check. It runs on any pull request that changes a fingerprinted input and
uploads a `refreshed-locks` artifact:

- `locks/`: the regenerated locks and both `*-inputs.json` records;
- `lock-refresh.patch`: `git diff` of `locks/` against the PR head.

The job summary lists the pins that moved. The job only reads the repository:
it never commits or pushes, and a difference does not fail it. To use the
result, download the artifact, read the patch, apply it on the PR branch
(`git apply lock-refresh.patch`), run the checks below and push. The next run
on that push should report the locks as byte-identical.

Three limits:

- **It is a proposal, not a verdict.** The patch is what the scripts produced
  on a runner the operator does not control. Review it like any diff, and
  treat a fork PR's artifact as untrusted. The hosted install matrix is still
  the proof that the locks install.
- **`--upgrade-package` needs a manual run.** A pull request passes no
  arguments, so a transitive moves only when an input forces it. An exact pin
  in `constraints.txt` does that on its own (adding `filelock==4.3.3` moved
  that one line). `workflow_dispatch` takes an `upgrade_packages` input, and
  like any manual run it needs the workflow on the default branch.
- **uv is pinned there, by version and wheel hash.** The lock bytes depend on
  the uv release. With unchanged inputs the job is a control: its output must
  be byte-identical to the tracked locks. Re-run that control whenever the uv
  pin moves.

## Dependabot

The monthly [pip configuration](../.github/dependabot.yml) excludes `locks/**`
and groups major updates separately. Security updates skip the seven-day
cooldown. Torch and the Pydantic pair stay under manual control.

When **dependency-readiness** fails on a [manifest-only proposal](../.github/workflows/README.md#dependabot-checks),
check `environment.yml` and the matching `scripts/ci-lock-inputs/` files
before refreshing. A resolver conflict needs a pin decision. A successful
hosted refresh only produces a patch. Review it against the same inputs,
or regenerate both affected sets on your Mac. Commit the locks and their
input records together with the reconciled pins. That update restores the
full CI checks, including wheel, Conda and editable installs.

## Checks

```bash
python3 scripts/check_lock_contract.py           # offline: inputs, pins, hashes, output set
python3 .claude/skills/dep-guard/check_deps.py   # pins agree across pyproject, constraints, environment.yml
python3 .claude/skills/verify-deps/check_env_drift.py
```

`scripts/check_lock_contract.py` detects changed inputs, pins, hashes and
output sets against the two JSON records. It does not claim that a fresh
resolver run against today's index would choose the same versions. CI runs it
in `.github/workflows/ci.yml`, including a pass over the built wheel.
