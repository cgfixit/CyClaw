"""Regression contract for codex-apply-fixes.yml's parent-comment bot check.

The gate job accepts an owner's "apply fixes" reply only when the parent comment
came from an allowlisted bot, because that comment's body becomes Codex's
instructions. A login string alone is not an identity, so the check must also
require GitHub's own ``type: "Bot"``. These tests extract the workflow's
``knownBots`` set and ``isBotAuthor`` function and run them under Node, so a
change that drops the type check or re-adds a plain user login fails here.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

_WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "codex-apply-fixes.yml"


def _gate_script() -> str:
    steps = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["gate"]["steps"]
    return next(step for step in steps if step.get("id") == "gate")["with"]["script"]


def _bot_check_source() -> str:
    script = _gate_script()
    start = script.index("const knownBots = new Set([")
    end = script.index("let prNumber;", start)
    return script[start:end]


def _known_bots() -> list[str]:
    source = _bot_check_source()
    body = source[source.index("[") + 1 : source.index("]);")]
    return re.findall(r'"([^"]+)"', body)


def test_allowlist_holds_only_reserved_bot_logins() -> None:
    # "[bot]" logins are reserved for GitHub Apps; a plain name such as the
    # former "gitleaks" entry is an ordinary user account anyone could hold.
    bots = _known_bots()
    assert bots, "knownBots set not found"
    assert all(login.endswith("[bot]") for login in bots), bots
    assert all(login == login.lower() for login in bots), bots


def test_is_bot_author_requires_the_bot_account_type() -> None:
    assert 'user.type !== "Bot"' in _bot_check_source()


def test_both_parent_paths_carry_the_account_type_to_the_final_check() -> None:
    # Both parent lookups must record GitHub's account type, and the final gate
    # must check it. Losing it would fail closed (every approval refused), so
    # this guards availability as well as the type check itself.
    script = _gate_script()
    assert 'author_type: data.user?.type || ""' in script  # review-comment parent
    assert 'author_type: prior.user?.type || ""' in script  # issue-comment fallback
    assert ".find((c) => isBotAuthor(c.user))" in script
    assert "isBotAuthor({ login: parent.author, type: parent.author_type })" in script


_CASES = [
    ({"login": "chatgpt-codex-connector[bot]", "type": "Bot"}, True),
    ({"login": "github-actions[bot]", "type": "Bot"}, True),
    ({"login": "Dependabot[bot]", "type": "Bot"}, True),
    ({"login": "chatgpt-codex-connector[bot]", "type": "User"}, False),
    ({"login": "chatgpt-codex-connector[bot]"}, False),
    ({"login": "gitleaks", "type": "User"}, False),
    ({"login": "gitleaks", "type": "Bot"}, False),
    ({"login": "cgfixit", "type": "User"}, False),
    ({"login": "some-other[bot]", "type": "Bot"}, False),
    (None, False),
]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_is_bot_author_behaviour_under_node(tmp_path: Path) -> None:
    program = tmp_path / "check.js"
    program.write_text(
        _bot_check_source()
        + "\nconst cases = JSON.parse(process.argv[2]);\n"
        + "console.log(JSON.stringify(cases.map(([user]) => isBotAuthor(user))));\n",
        encoding="utf-8",
    )
    result = subprocess.run(  # noqa: S603 -- the workflow's own JS on synthetic input
        [shutil.which("node") or "node", str(program), json.dumps(_CASES)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [expected for _, expected in _CASES]
