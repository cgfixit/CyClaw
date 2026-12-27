"""Classify a bot-authenticated merge diff. The blocking lock check runs separately."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .check_lock_contract import check

_MANIFESTS = {b"constraints.txt", b"pyproject.toml", b"requirements.txt", b"requirements-test.txt"}


def should_defer(root: Path, diff: bytes, file_count: str) -> bool:
    """Require a complete git --name-status -z diff of modified manifests and known lock drift."""
    # --no-renames gives exactly two fields per entry. Never split a filename on whitespace.
    if not diff.endswith(b"\0"):
        return False
    fields = diff[:-1].split(b"\0")
    paths = set(fields[1::2])
    if not paths or len(fields) != 2 * len(paths) or str(len(paths)) != file_count:
        return False
    if not paths <= _MANIFESTS or any(status != b"M" for status in fields[::2]):
        return False

    try:
        check(root)
    except ValueError as exc:
        # The checker is itself fingerprinted by the locks. Only recognize its
        # existing freshness diagnostics. New or malformed inputs keep full CI.
        message = str(exc)
        return message in {
            "runtime lock inputs/outputs changed; regenerate the entire runtime set",
            "ci lock inputs/outputs changed; regenerate the entire ci set",
        } or (
            message.startswith("requirements-")
            and (", input requires " in message or ", constraint requires " in message)
        )
    return False


if __name__ == "__main__":
    if should_defer(Path.cwd(), sys.stdin.buffer.read(), os.environ.get("FILE_COUNT", "")):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            print("defer=true", file=output)
        print("Stale locks. See dependency-readiness and the hosted lock refresh.")
