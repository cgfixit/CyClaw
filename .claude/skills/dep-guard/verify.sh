#!/usr/bin/env bash
# dep-guard verify — clean-tree pass + mutation self-test.
# Pure stdlib (tomllib); safe to run before any pip install. Exit 0 = healthy.
# A checker that cannot fail proves nothing — the mutation tests keep it honest.
set -uo pipefail

if command -v python3 >/dev/null 2>&1 && python3 -c 'import sys' >/dev/null 2>&1; then
  :
elif command -v python >/dev/null 2>&1 && python -c 'import sys' >/dev/null 2>&1; then
  python3() { python "$@"; }
elif command -v py >/dev/null 2>&1 && py -3 -c 'import sys' >/dev/null 2>&1; then
  python3() { py -3 "$@"; }
else
  echo "a working Python 3 launcher (python3, python, or py -3) is required" >&2
  exit 1
fi

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "$here/../../.." && pwd)"
checker="$here/check_deps.py"

echo "== dep-guard verify =="

# 1. Clean tree must pass (exit 0).
if python3 "$checker" --repo-root "$repo_root" >/tmp/depguard_live.txt 2>&1; then
  echo "clean tree: PASS (exit 0)"
else
  echo "clean tree: FAIL — the shipped pins violate an invariant" >&2
  cat /tmp/depguard_live.txt >&2
  exit 1
fi

# Helper: fresh temp with both pin files, so the checker has what it needs.
_mktree() {
  local d; d="$(mktemp -d)"
  cp "$repo_root/pyproject.toml" "$repo_root/constraints.txt" "$repo_root/requirements.txt" "$repo_root/requirements-test.txt" "$repo_root/environment.yml" "$d/"
  echo "$d"
}

# 2a. D2 FAIL: float numpy to 2.x in BOTH files (keeps D6 consistent).
a="$(_mktree)"
sed -i.bak 's/numpy==1.26.4/numpy==2.0.0/' "$a/pyproject.toml" "$a/constraints.txt"
out="$(python3 "$checker" --repo-root "$a" 2>&1)"; rc=$?
rm -rf "$a"
if [ "$rc" -ne 2 ] || ! echo "$out" | grep -q "FAIL  \[D2\]"; then
  echo "mutation A (D2 numpy<2): FAIL — expected exit 2 + D2, got $rc" >&2; echo "$out" >&2; exit 1
fi
echo "mutation A (D2 numpy<2): PASS (exit 2, D2 reported)"

# 2b. D4 FAIL: give constraints.txt uvicorn a [standard] extra.
# Captures WHATEVER version is currently pinned, not a literal current one: a
# hardcoded 's/^uvicorn==0.51.0/.../' matched nothing the moment the pin moved
# (caught on the 0.51.0 -> 0.53.0 bump, 2026-09-21), so no extra was injected
# and the missing FAIL read as a checker regression instead of a stale fixture.
# Same pattern as mutation C's D1 fix above.
b="$(_mktree)"
sed -i.bak -E 's/^uvicorn==([0-9.]+)$/uvicorn[standard]==\1/' "$b/constraints.txt"
out="$(python3 "$checker" --repo-root "$b" 2>&1)"; rc=$?
rm -rf "$b"
if [ "$rc" -ne 2 ] || ! echo "$out" | grep -q "FAIL  \[D4\]"; then
  echo "mutation B (D4 uvicorn extra): FAIL — expected exit 2 + D4, got $rc" >&2; echo "$out" >&2; exit 1
fi
echo "mutation B (D4 uvicorn extra): PASS (exit 2, D4 reported)"

# 2c. D1 WARN: drift pydantic-core out of the documented lock-step.
# Rewrites WHATEVER pydantic-core version is pinned, not a literal current one:
# a hardcoded 's/pydantic-core==2.46.4/.../' matched nothing the moment the pair
# moved (caught on the 2.46.4 -> 2.46.5 bump, 2026-09-11), so no drift was
# introduced and the missing WARN read as a checker regression instead of a
# stale fixture. The replacement just has to differ from the real pin.
c="$(_mktree)"
sed -i.bak -E 's/^pydantic-core==.*/pydantic-core==99.99.99/' "$c/constraints.txt"
if ! python3 "$checker" --repo-root "$c" >/tmp/depguard_warn.txt 2>&1; then
  echo "mutation C (D1): FAIL — a WARN alone must not fail (expected exit 0)" >&2
  cat /tmp/depguard_warn.txt >&2; rm -rf "$c"; exit 1
fi
grep -q "WARN  \[D1\]" /tmp/depguard_warn.txt || { echo "mutation C: D1 warning not reported" >&2; rm -rf "$c"; exit 1; }
out="$(python3 "$checker" --repo-root "$c" --strict 2>&1)"; rc=$?
rm -rf "$c"
if [ "$rc" -ne 2 ]; then
  echo "mutation C (D1 --strict): FAIL — expected exit 2 under --strict, got $rc" >&2; echo "$out" >&2; exit 1
fi
echo "mutation C (D1 lock-step drift): PASS (WARN=exit 0, --strict=exit 2)"

# 2d. D8 FAIL: a CI workflow hardcodes a torch version that disagrees with the
# manifest pin (this is the real 2026-07-17 incident, reproduced synthetically).
d="$(_mktree)"
mkdir -p "$d/.github/workflows"
printf 'steps:\n  - run: pip install torch==9.9.9+cpu\n' > "$d/.github/workflows/ci.yml"
out="$(python3 "$checker" --repo-root "$d" 2>&1)"; rc=$?
rm -rf "$d"
if [ "$rc" -ne 2 ] || ! echo "$out" | grep -q "FAIL  \[D8\]"; then
  echo "mutation D (D8 CI torch drift): FAIL — expected exit 2 + D8, got $rc" >&2; echo "$out" >&2; exit 1
fi
echo "mutation D (D8 CI torch drift): PASS (exit 2, D8 reported)"

# 2e. D8 WARN: only .osv-scanner.toml's torch documentation is stale; every CI
# file agrees with the real pin. Comment-only drift never breaks CI -> WARN.
e="$(_mktree)"
mkdir -p "$e/.github/workflows"
real_pin="$(sed -nE 's/^torch==([0-9.]+)\+cpu.*/\1/p' "$repo_root/constraints.txt" | head -n 1)"
[ -n "$real_pin" ] || { echo "mutation E: could not read the torch pin" >&2; rm -rf "$e"; exit 1; }
printf 'steps:\n  - run: pip install torch==%s+cpu\n' "$real_pin" > "$e/.github/workflows/ci.yml"
printf 'reason = "torch 9.9.9+cpu -- stale doc only"\n' > "$e/.osv-scanner.toml"
if ! python3 "$checker" --repo-root "$e" >/tmp/depguard_d8warn.txt 2>&1; then
  echo "mutation E (D8 osv-scanner doc drift): FAIL — a WARN alone must not fail" >&2
  cat /tmp/depguard_d8warn.txt >&2; rm -rf "$e"; exit 1
fi
grep -q "WARN  \[D8\]" /tmp/depguard_d8warn.txt || {
  echo "mutation E: D8 warning not reported" >&2; cat /tmp/depguard_d8warn.txt >&2; rm -rf "$e"; exit 1
}
rm -rf "$e"
echo "mutation E (D8 osv-scanner doc drift): PASS (WARN, exit 0)"

# 2f. D9 FAIL: environment.yml pins a version the pip manifests moved past
# (the real nltk 3.9.4 -> 3.10.0 conda-lane drift, reproduced synthetically).
f="$(_mktree)"
printf 'dependencies:\n  - nltk=0.0.1\n' > "$f/environment.yml"
out="$(python3 "$checker" --repo-root "$f" 2>&1)"; rc=$?
rm -rf "$f"
if [ "$rc" -ne 2 ] || ! echo "$out" | grep -q "FAIL  \[D9\]"; then
  echo "mutation F (D9 environment.yml drift): FAIL — expected exit 2 + D9, got $rc" >&2; echo "$out" >&2; exit 1
fi
echo "mutation F (D9 environment.yml drift): PASS (exit 2, D9 reported)"

# 2g. D6 FAIL: a direct pyproject pin must not disappear from constraints.txt.
g="$(_mktree)"
sed -i.bak '/^httpx==/d' "$g/constraints.txt"
out="$(python3 "$checker" --repo-root "$g" 2>&1)"; rc=$?
rm -rf "$g"
if [ "$rc" -ne 2 ] || ! echo "$out" | grep -q "FAIL  \[D6\]"; then
  echo "mutation G (D6 missing constraint): FAIL - expected exit 2 + D6, got $rc" >&2; echo "$out" >&2; exit 1
fi
echo "mutation G (D6 missing constraint): PASS (exit 2, D6 reported)"

# 2h. D8 FAIL: Docker's fallback torch pin is as load-bearing as CI's copies.
h="$(_mktree)"
printf 'RUN pip install --no-cache-dir torch==9.9.9+cpu --index-url https://download.pytorch.org/whl/cpu\n' > "$h/Dockerfile"
out="$(python3 "$checker" --repo-root "$h" 2>&1)"; rc=$?
rm -rf "$h"
if [ "$rc" -ne 2 ] || ! echo "$out" | grep -q "FAIL  \[D8\]"; then
  echo "mutation H (D8 Docker torch drift): FAIL - expected exit 2 + D8, got $rc" >&2; echo "$out" >&2; exit 1
fi
echo "mutation H (D8 Docker torch drift): PASS (exit 2, D8 reported)"

for mutation in missing-metadata optional-only wrong-release missing-constraint plain-constraint other-tag metadata-tag; do
  i="$(_mktree)"
  case "$mutation" in
    missing-metadata) sed -i.bak '/"torch==/d' "$i/pyproject.toml" ;;
    optional-only)
      sed -i.bak '/"torch==/d' "$i/pyproject.toml"
      sed -i.bak '/^pgvector = \[/a\
    "torch=='"$real_pin"'",\
' "$i/pyproject.toml"
      ;;
    wrong-release) sed -i.bak -E 's/"torch==[^"]*"/"torch==99.0.0"/' "$i/pyproject.toml" ;;
    missing-constraint) sed -i.bak '/^torch==/d' "$i/constraints.txt" ;;
    plain-constraint) sed -i.bak 's/^\(torch==[^+]*\)+cpu$/\1/' "$i/constraints.txt" ;;
    other-tag) sed -i.bak 's/^\(torch==[^+]*\)+cpu$/\1+cu130/' "$i/constraints.txt" ;;
    metadata-tag) sed -i.bak -E 's/"torch==([^"]*)"/"torch==\1+cpu"/' "$i/pyproject.toml" ;;
  esac
  out="$(python3 "$checker" --repo-root "$i" 2>&1)"; rc=$?
  rm -rf "$i"
  if [ "$rc" -ne 2 ] || ! echo "$out" | grep -q "FAIL  \[D3\]"; then
    echo "mutation torch $mutation: FAIL - expected exit 2 + D3, got $rc" >&2
    echo "$out" >&2; exit 1
  fi
  if [ "$mutation" != missing-metadata ] && [ "$mutation" != optional-only ] && ! echo "$out" | grep -q "FAIL  \[D6\]"; then
    echo "mutation torch $mutation: FAIL - expected D6" >&2; echo "$out" >&2; exit 1
  fi
  echo "mutation torch $mutation: PASS"
done

for stale_pin in sentence-transformers=6.0.1 ruff=0.16.7; do
  i="$(_mktree)"
  printf 'dependencies:\n  - %s\n' "$stale_pin" > "$i/environment.yml"
  out="$(python3 "$checker" --repo-root "$i" 2>&1)"; rc=$?
  rm -rf "$i"
  if [ "$rc" -ne 2 ] || ! echo "$out" | grep -q "FAIL  \[D9\]"; then
    echo "mutation stale $stale_pin: FAIL - expected exit 2 + D9, got $rc" >&2
    echo "$out" >&2; exit 1
  fi
  echo "mutation stale $stale_pin: PASS"
done
for surface in pyproject.toml requirements.txt environment.yml; do
  d="$(_mktree)"
  sed -i.bak '/nemoguardrails==0.25.0/d' "$d/$surface"
  out="$(python3 "$checker" --repo-root "$d" 2>&1)"; rc=$?
  rm -rf "$d"
  if [ "$rc" -ne 2 ] || ! echo "$out" | grep -q 'FAIL  \[D11\]'; then
    echo "NeMo missing from $surface: FAIL" >&2; echo "$out" >&2; exit 1
  fi
  echo "NeMo missing from $surface: PASS (D11 rejects constraint-only installation)"
done

d="$(_mktree)"
printf '\nnemoguardrails==0.25.0\n' >> "$d/requirements-test.txt"
out="$(python3 "$checker" --repo-root "$d" 2>&1)"; rc=$?
rm -rf "$d"
if [ "$rc" -ne 2 ] || ! echo "$out" | grep -q 'FAIL  \[D11\]'; then
  echo 'NeMo in test-only requirements: FAIL' >&2; echo "$out" >&2; exit 1
fi
echo 'NeMo in test-only requirements: PASS (D11 rejects runtime dependency)'

d="$(_mktree)"
sed -i.bak "s/^nemoguardrails==0.25.0$/nemoguardrails==0.25.0; sys_platform == 'linux'/" "$d/requirements.txt"
out="$(python3 "$checker" --repo-root "$d" 2>&1)"; rc=$?
rm -rf "$d"
if [ "$rc" -ne 2 ] || ! echo "$out" | grep -q 'FAIL  \[D11\]'; then
  echo 'Conditional NeMo requirement: FAIL' >&2; echo "$out" >&2; exit 1
fi
echo 'Conditional NeMo requirement: PASS (D11 rejects a platform-only install)'

# D12: a live pin in any skill doc must be the manifest's; plain history is exempt.
d="$(_mktree)"
mkdir -p "$d/.claude/skills/probe"
printf 'Installs `torch==%s+cpu`. History: torch 0.0.1 was replaced.\n' "$real_pin" > "$d/.claude/skills/probe/SKILL.md"
python3 "$checker" --repo-root "$d" 2>&1 | grep -q 'WARN  \[D12\]' && {
  echo 'D12 current pin plus history: FAIL - flagged a clean doc' >&2; rm -rf "$d"; exit 1; }
for cite in 'torch==9.9.9+cpu' 'torch-cpu-9.9.9-' 'huggingface_hub (**pinned 9.9.9**' 'nemoguardrails==9.9.9'; do
  printf '%s\n' "$cite" > "$d/.claude/skills/probe/SKILL.md"
  out="$(python3 "$checker" --repo-root "$d" --strict 2>&1)"; rc=$?
  if [ "$rc" -ne 2 ] || ! echo "$out" | grep -q 'WARN  \[D12\]'; then
    echo "D12 stale $cite: FAIL - expected exit 2 + D12, got $rc" >&2; echo "$out" >&2; rm -rf "$d"; exit 1
  fi
done
rm -rf "$d"
echo 'Stale skill-doc pin: PASS (D12 flags four citation forms, ignores history)'
echo '== dep-guard verify: OK =='
