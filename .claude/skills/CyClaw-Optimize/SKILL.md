---
name: CyClaw-Optimize
description: Methodically scan the CyClaw main branch for code, CI, security, financial-risk, and maintainability optimization opportunities, then open a small set of focused, reviewable pull requests only when each chunk earns its keep (not a fixed PR quota). Use when asked to optimize CyClaw, harden CI, audit for risk, propose improvements, or open optimization PRs against main. Not auto-invocable — it opens PRs against main, so it only runs when explicitly asked.
disable-model-invocation: true
---

# CyClaw-Optimize

Find real defects and worthwhile improvements on `origin/main`, prove each one
by running the code, and open one focused draft PR per concern. The reader of
those PRs is the owner, who reviews and merges alone, so a small diff with
evidence is worth more than a long list. Zero PRs is a correct result when
nothing earns one; one to four is typical.

macOS is the primary platform and Windows a close second. `CLAUDE.md` holds the
architecture, invariants, commands and conventions; this file covers only what
is specific to the sweep.

## 1. Start from main

```bash
bash .claude/skills/CyClaw-Optimize/bootstrap.sh "claude/cyclaw-optimize-<topic>"
```

It reports the commit identity, fetches `origin/main`, creates the branch if it
does not exist, and prints an inventory (largest files, workflows, manifests,
recent commits). Without an argument it changes no branch. Use the driver's
prefix from `CLAUDE.md` §10. For several chunks, a `git worktree` per branch
keeps them apart.

## 2. List what is already covered

```bash
gh api "repos/{owner}/{repo}/pulls?state=open&per_page=100" \
  --jq '.[] | "\(.number) \(.head.ref) \(.title)"'
gh api "repos/{owner}/{repo}/pulls/<n>/files?per_page=100" --jq '.[].filename'
```

Only the REST form works in a cloud session: `gh pr` and other GraphQL-backed
commands are refused there. Where a session has GitHub MCP tools instead, ask
for number, title and head only. Drop any candidate an open PR already covers.

## 3. Scan

Honor a focus the user gave; otherwise cover the request path (`gate.py`,
`graph.py`, `retrieval/`, `llm/`, `utils/`), the out-of-band packages,
`.github/workflows/`, `tests/`, `config.yaml`, the dependency manifests, and
code changed in the last few weeks. Look for wrong behavior, lost audit events,
unbounded cost or time, provider API drift, platform gaps, and tests that
cannot fail.

Read the code yourself when the focus is narrow. For a wide sweep, one
read-only subagent can gather leads; the owner's cap on subagents is in
`CLAUDE.md`'s Reference section. Ask it for every candidate with
file:line, the trigger, the impact and its confidence, and filter afterwards.
Treat what it returns as leads.

Confirm each lead before choosing it: run a probe that shows the failure on
`main`. A finding you could not reproduce is reported as unverified, not
shipped as a fix.

These have been examined and are not findings:

- `EMBED_DEVICE = "cpu"` in `retrieval/embeddings.py`. Automatic `mps`
  selection changed the ranking on Apple Silicon (PR #734).
- Null allowed origins in `config.yaml`.
- fsconnect writes refused on Windows, a tracked deferral ("Windows write
  authority" in `docs/work/FSCONNECT_SQL_ROADMAP.md`).
- A large file with no concrete defect. `utils/_unicode_confusables.py` is a
  generated table.
- The six invariants. No gate or edge is relaxed to make something faster.
- Workflow ideas that need a license, secret or key.

New capabilities need the owner's explicit justification (`CLAUDE.md` §7), as
does anything else in the High tier. Report those with a recommendation.

## 4. Choose chunks and plan their topology

Tell the user in one line each which PRs you will open and why. One chunk is one
concern that can be reverted alone.

Map file → chunks before branching. When two chunks edit the same file, either
**consolidate** (one chunk owns every edit to it) or **stack** (cut the later
branch from the earlier one):

| Topology | Cut branch from | PR base |
|---|---|---|
| Independent, or consolidated | `origin/main` | `main` |
| Stacked | the earlier chunk's branch | that branch, until the parent merges |

Merge order is lowest PR number first, parents before children.

## 5. Change, prove, publish

For each chunk:

1. Make the smallest complete change, with a regression test for new logic.
2. Verify in `CLAUDE.md` §5's order. Show the probe failing on `main` and
   passing on the branch. Run ruff on the touched files, and
   `check_invariants.py` for any core file. If the change reaches the console,
   drive it in a browser against a real `gate.py`. Leave the suites to CI.
3. Commit as `[prefix] - Sentence` and `git push -u origin <branch>`.
4. Trial-merge it with this run's other branches and with open PRs that share
   files. `merge-tree` creates no commit and leaves the checkout alone:

   ```bash
   git merge-tree --write-tree --name-only <branch-A> <branch-B>   # exit 0 = clean, 1 = conflict
   ```

   For three or more, fold each clean tree into a throwaway commit with
   `git commit-tree <tree> -p <A> -p <B> -m trial` and merge the next into that.
5. Fill in `.github/PULL_REQUEST_TEMPLATE.md`, state the topology on the
   `Impact:` line, and check it with the script CI uses:

   ```bash
   bash scripts/check-pr-template.sh --title "<title>" --branch "<branch>" body.md
   gh api repos/{owner}/{repo}/pulls -f title="<title>" -f head="<branch>" \
     -f base=main -F draft=true -F body=@body.md --jq '.number, .html_url'
   ```
6. Call `subscribe_pr_activity` where the runtime has it, then drive the PR to
   green (`CLAUDE.md` §4 "Git & PR").

**Branch permission.** Invoking this skill pre-authorizes creating and pushing
`<driver-prefix>/cyclaw-optimize-<topic>` branches, also when the session was
started on another designated branch. It authorizes nothing else: no push to
`main`, no force-push, no merge. If the runtime refuses a push, tell the user
and do not look for another way.

Finish with the PR links, the evidence for each, the findings you did not
implement and why, and what was not checked.

## Merge situations seen here

| Situation | What to do |
|---|---|
| Stacked child, parent was squash-merged | The child still carries the parent's commits and conflicts (reproduced with #1612 on #1608). Merge the parent with a merge commit, or with the owner's OK `git rebase --onto origin/main <parent-tip> <child>` and `--force-with-lease`. |
| Stacked child shows fewer checks | A base other than `main` skips CodeQL, Semgrep, Trivy, osv-scanner, secrets and the template check. Retarget to `main` and wait for the full set. |
| `main` moved after the trial merge | Repeat the trial merge and update the note in the PR body. |
| Red CI | Check whether `main` is red first; a red `main` poisons every branch cut from it. |
| Shared lockfile or generated file | Regenerate it; do not merge it by hand. |
| Diff much larger than the change | Compare `git diff --numstat` with `git diff --numstat --ignore-cr-at-eol`. The repo has CRLF files; restore the original endings (#1610 showed 742 lines for a 3-line change). |

## Guardrails

- The guardrails of `CLAUDE.md` §3, §4 and §7 apply unchanged; `soul.md` is
  governed (I5).
- Never pass `--no-verify` or set a hook override, on throwaway branches too.
- One concern per PR. Unrelated fixes found on the way go in the final report.

## Gotchas

- A fresh container has no Python packages. The SessionStart hook builds the
  venv; `bash .claude/skills/cyclaw-gotchas/driver.sh venv` waits for it.
- `gate.py` started from the shipped config downloads the reranker on the first
  query. Fake `retrieval.rerank._load_cross_encoder` in a probe that is not
  about reranking.
- The template check needs all eight sections, `## ELI5` as the last heading and
  the `Last updated:` stamp as the last line.
