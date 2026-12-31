# GitHub Actions workflow guide

Open each workflow for path filters, matrix, pins, and permissions. `name:`
is its Actions label; job names become PR check contexts. Non-advisory
failures turn workflows red; [rulesets](https://github.com/cgfixit/CyClaw/settings/rules)
separately govern merge blocking. Preserve required job names.

## CI and contracts

| File | What it checks | When it runs |
| --- | --- | --- |
| [ci.yml](ci.yml) | Python 3.12 tests and coverage on Ubuntu 26.04 (`ubuntu-latest`, #1811), Ubuntu 22.04, Windows and Apple Silicon macOS. Also checks workflow security, invariants, dotenv, docs, lock readiness, wheels, Docker, the Windows installer, retrieval, mock-model HTTP and Postgres. Skill smoke checks are advisory. | Main pushes and PRs. Dependency review runs on PRs. |
| [dependabot-preflight.yml](dependabot-preflight.yml) | Identifies stale, manifest-only pip proposals. See [Dependabot checks](#dependabot-checks). | Called by CI, Conda and pip-audit with read-only access. |
| [conda-ci.yml](conda-ci.yml) | Distinct Conda install surface from root [`environment.yml`](../../environment.yml), dependency consistency, pytest coverage. Final sandbox smoke is advisory. | Main pushes and PRs. |
| [lint.yml](lint.yml) | Ruff F/B/S blocks; broader Ruff and changed-file flake8/WPS report advisory findings. | Main/vendor branch pushes and PRs to `main` or `cc`. |
| [script-lint.yml](script-lint.yml) | ShellCheck for every tracked `*.sh` and the `.githooks` bash hooks; Windows PowerShell PSScriptAnalyzer for every tracked `*.ps1`. Findings fail the jobs. | Main/vendor branch pushes and PRs to `main` or `cc`. |
| [codex-skills.yml](codex-skills.yml) | Repository skill metadata, inventory, references, and Python/shell syntax. It does not invoke a coding assistant. | Relevant main pushes/PRs, or manual dispatch. |
| [nemo-guardrails.yml](nemo-guardrails.yml) | Real pinned NeMo actions and Numbat/CEL gateway acceptance; generation-call inventory is advisory. | Main pushes and PRs, excluding changes only to `docs/` or `.claude/`. |
| [numbat-rules.yml](numbat-rules.yml) | Known-bad/clean fixtures, emitted stream schema, pre-action rules, and CEL evaluation. | Main pushes/PRs, excluding changes only to `docs/` or `.claude/`. |
| [lora-finetune.yml](lora-finetune.yml) | The separate fine-tune kit's mocked tests and dry-run control flow; no GPU or training. | Kit/workflow changes on main/vendor branches and PRs to `main` or `cc`. |
| [pr-template-check.yml](pr-template-check.yml) | PR title/branch/body structure, including merge-order note and final ELI5 timestamp. | PR lifecycle/body edits targeting `main` or `cc`; Dependabot is exempt. |

## Dependabot checks

The PR template check exempts Dependabot. Actions and container updates
still get their normal CI. Only a same-repository `dependabot/pip/` PR
authored and triggered by GitHub's Dependabot account can defer work.
The preflight matches both merge parents and the file count to the event.
It accepts only modifications to `constraints.txt`, `pyproject.toml`,
`requirements.txt` and `requirements-test.txt` with confirmed lock drift.
Missing evidence, a human update or rerun, additional files or current
locks keep the full job set.

For an incomplete proposal, **dependency-readiness** fails with the lock
error and checks the other pins with dep-guard. CI defers wheel packaging,
Conda, editable installs and the duplicate sandbox and dep-guard self-tests.
All four required platform tests, invariant and dotenv guards, dependency
review, NeMo, telemetry checks and security scans keep their coverage.
The platform tests can still fail on stale locks. Follow the
[lock refresh instructions](../../locks/README.md#dependabot) before merging.

## Security scans

A successful SARIF upload establishes delivery, not zero vulnerabilities.
Accepted dependency risks live in root [`SECURITY.md`](../../SECURITY.md).

| File | What it checks | When it runs / findings policy |
| --- | --- | --- |
| [codeql.yml](codeql.yml) | Python and GitHub Actions analysis. | Main pushes, PRs to main, weekly, or manual. Findings go to code scanning. |
| [defender-for-devops.yml](defender-for-devops.yml) | **Bandit Python SAST**, on Linux/macOS, with hashed scanner dependencies. No Microsoft Defender service runs. | Main pushes/PRs, weekly, or manual. Findings are advisory; install/scan/SARIF failures fail. |
| [devskim.yml](devskim.yml) | Microsoft DevSkim source-pattern scan. | Main pushes/PRs, weekly, or manual. Findings are uploaded and retained as SARIF artifacts. |
| [gitleaks.yml](gitleaks.yml) | Secrets in Git history/PR changes. | Main pushes/PRs, weekly, or manual. Detected secrets fail. |
| [osv-scanner.yml](osv-scanner.yml) | Resolved dependency locks via Google's reusable OSV workflows. | Main pushes/PRs, weekly, or manual. PR-introduced vulnerabilities block; full scans report. |
| [pip-audit.yml](pip-audit.yml) | Three OSes with locked and editable installs, then base/test and optional-extra CVE audits. [Stale pip proposals](#dependabot-checks) retain the locked installs and run both audit jobs even if those installs fail. | Dependency/config/workflow changes, daily, or manual. Install failures and unaccepted findings fail. |
| [semgrep.yml](semgrep.yml) | Python/OWASP source-rule scans. | Main pushes, PRs to main, weekly, or manual. Findings go to code scanning. |
| [trivy.yml](trivy.yml) | Filesystem dependencies and a built Docker image. | Main pushes, PRs to main, weekly, or manual. Findings go to code scanning; image builds are conditional on changed paths for PRs. |
| [dismissal-comments.yml](dismissal-comments.yml) | New code-scanning dismissals that have no written rationale (root `SECURITY.md`, issue #1779). Read-only `security-events: read`. | Weekly or manual. It reports gaps but does not block dismissals. Gaps fail the run, and an API/auth error is reported separately. |

## Coding assistants

| File | What it does | Authorization |
| --- | --- | --- |
| [pr-review.yml](pr-review.yml) | Automatic Codex advisory review and comment, using the trusted base and candidate as data. | Owner-authored, same-repository PRs and owner-triggered events; opens can review drafts, later updates require a non-draft PR. |
| [codex.yml](codex.yml) | Answers an owner's `@codex` PR comment without editing the PR. | Owner-only, open same-repository PR; read-only sandbox. |
| [codex-apply-fixes.yml](codex-apply-fixes.yml) | Produces a candidate patch on one runner, then validates and publishes it on a separate runner. | Owner-approved bot-comment fix on an owner-authored same-repository PR. Approval binds to the exact head SHA. Protected paths remain refused. |
| [claude.yml](claude.yml) | Answers `@claude` PR comments; defaults to review/explanation. | Owner-only, open same-repository PR. Write mode requires `write access approved for this PR` as the comment's last line. |

Assistant workflows can incur provider charges. All three Codex workflows use
the SHA-pinned Codex Action v1.16 with `drop-sudo` on hosted Ubuntu. If the
advisory action fails or returns no result, the Review PR job adds a warning
and a run summary. Check the run and reviewed SHA before relying on a review.

## Publishing and manual tools

| File | What it does | Trigger / boundary |
| --- | --- | --- |
| [python-publish.yml](python-publish.yml) | Builds wheel/sdist, then publishes to **PyPI** with OIDC. | Published GitHub Release; `pypi` environment. Preserve this filename unless the PyPI trusted-publisher configuration is updated with it. |
| [publish-ghcr.yml](publish-ghcr.yml) | Builds the Linux amd64 runtime image and pushes to **GitHub Container Registry**. | `v*` tag pushes publish version/latest tags; manual dispatch publishes SHA/edge tags. Uses the `ghcr` environment. |
| [refresh-locks.yml](refresh-locks.yml) | Runs `scripts/refresh-runtime-lock.sh` and `scripts/refresh-ci-locks.sh` unmodified on the hosted arm64 macOS runner and uploads the regenerated `locks/` plus a patch as the `refreshed-locks` artifact. Read-only token; never commits or pushes. | PRs that change a lock input, or manual dispatch with optional `upgrade_packages`. A difference is reported in the job summary and does not fail the job; a script or lock-contract failure does. See [`locks/README.md`](../../locks/README.md). |
| [native-e2e-hosted.yml](native-e2e-hosted.yml) | Hosted macOS/Windows install, uninstall/reinstall, native credential-store, and gateway API checks with a mock model. | Manual only; does not prove desktop GUI or live-provider acceptance. |
| [macbook-e2e.yml](macbook-e2e.yml) | Installs CyClaw into a throwaway home on the operator's own Mac and drives it against its real Ollama (or a mock). | Started from the Mac by `macos/github-runner/start-cyclaw-runner.sh`, never by hand ([`macos/README.md`](../../macos/README.md)). PRs that change its steps run them on hosted `macos-latest` with the mock, never on the Mac. |
| [copilot-setup-steps.yml](copilot-setup-steps.yml) | Installs dependencies and tracked hooks for Copilot's coding environment. | Its own file changes, manual dispatch, and Copilot setup. The filename/job ID are integration conventions. |
| [environment.yml](environment.yml) | Historical no-op workflow that explains the relocated Conda spec. | Manual-only placeholder; root [`environment.yml`](../../environment.yml) is the real spec. |

Verify restrictions in [environment settings](https://github.com/cgfixit/CyClaw/settings/environments);
environment names alone never require approval.

Renaming `defender-for-devops.yml` changes Bandit's scanning identity;
check for stale results. Conda moved to `conda-ci.yml` without changing
jobs, coverage, dependencies, or permissions.

Filename-sensitive integrations: [PyPI trusted publishers](https://docs.pypi.org/trusted-publishers/adding-a-publisher/),
[Copilot setup steps](https://docs.github.com/en/copilot/how-tos/use-copilot-agents/coding-agent/customize-the-agent-environment),
and [code-scanning configuration identity](https://docs.github.com/en/code-security/reference/code-scanning/workflow-configuration-options).
