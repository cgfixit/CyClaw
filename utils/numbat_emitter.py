"""Numbat NDJSON dual-write emitter — I6-clean forensic projection.

Two planes feed one stream, written to ``logs/numbat-events.ndjsonl``
alongside the authoritative ``audit.jsonl``:

* ACTION plane — CyClaw's existing action records (ops_runner subprocess
  invocations, fsconnect operations) emitted directly at the call site via
  ``emit_numbat_event`` / ``emit_numbat_command``.
* MAINLINE plane — every redacted ``audit.jsonl`` record, projected by
  ``project_audit_record`` (PR #1033). Events whose own code path already
  emitted directly are skipped here; see ``_AUDIT_ACTION_PLANE_EVENTS``.

Never imported at module scope by ``gate.py`` / ``graph.py`` /
``mcp_hybrid_server.py`` (I6). The mainline projection means this module is
lazy-imported and executed *inside* those processes on every ``audit_log``
call — utils/ is shared, so that is allowed, but it is why every entry point
here must stay fail-soft and stdlib-only.
Never raises — degrades to ``logger.warning`` on any failure.
The audit log stays authoritative; this is a projection, not a replacement.

Wire contract (Numbat CLI 0.2.0, which evaluates schema 0.3.0):

* ``schema_version`` is the constant ``\"0.3.0\"``.
* ``source_agent`` must be ``\"unknown\"`` — ``\"cyclaw\"`` is not a legal enum.
* Identify CyClaw via ``tags: [\"cyclaw\", ...]``.
* ``additionalProperties: false`` on the event and the ``endpoint`` object.
* ``rules test`` uses per-type allowlists stricter than the published JSON
  schema (Numbat v0.2.0 ``docs/rules.md`` Event-type fields table). Action
  fields not listed for a type are stripped — e.g. ``command.exec`` may not
  carry ``exit_code`` / ``file_path`` / ``duration_ms``.
* ``content_preview`` is at most 200 characters (the schema's ``maxLength``;
  ``rules test`` rejects a longer one as "content_preview exceeds 200
  runes"). ``build_event`` truncates anything longer and sets
  ``content_preview_truncated`` (issue #1458 Phase 4).
* No hash chain — CyClaw hashes query text only (Rule 7).
"""

from __future__ import annotations

import atexit
import getpass
import json
import logging
import os
import platform
import shlex
import socket
import threading
import time
import uuid
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple, TextIO
from urllib.parse import urlsplit, urlunsplit

from utils.logger import _anchor, _audit_handle_is_current, _get_config

logger = logging.getLogger("cyclaw.numbat_emitter")

SCHEMA_VERSION = "0.3.0"
RECORD_TYPE = "event"
DEFAULT_SOURCE_AGENT = "unknown"
DEFAULT_SOURCE_TYPE = "hook"
DEFAULT_OUTPUT_PATH = "logs/numbat-events.ndjsonl"
CYCLAW_TAG = "cyclaw"
# The schema-0.3.0 event record caps content_preview at 200 characters
# ("maxLength": 200 in docs/schema/v0.3.0/event-record.schema.json, shipped in
# the pinned Numbat 0.2.0 release), and `numbat rules test` enforces it. The
# audit preview used to allow 2000, so a typical rag_query projection (~700
# characters) made the pinned CLI reject the live stream at its first /query
# line. The CLI fixture job stayed green because it scored committed fixtures
# and one live executor-jail run, never a mainline or /ops/* event (issue #1458
# Phase 4).
CONTENT_PREVIEW_MAX_CHARS = 200

_EVENT_TYPES = frozenset({
    "session.start",
    "session.end",
    "prompt.user",
    "message.assistant",
    "tool.call",
    "tool.result",
    "command.exec",
    "command.result",
    "file.read",
    "file.write",
    "file.delete",
    "permission.requested",
    "permission.approved",
    "permission.denied",
    "config.agent",
    "config.mcp",
    "network.indicator",
    "message.reasoning",
})
_SOURCE_TYPES = frozenset({"artifact", "hook", "otel"})
_CONFIDENCE = frozenset({"high", "medium", "low"})
_DECISIONS = frozenset({"allowed", "denied", "asked"})
_ACTORS = frozenset({"user", "assistant", "system", "tool"})
_KNOWN_FIELDS = frozenset({
    "schema_version",
    "record_type",
    "run_id",
    "endpoint",
    "case_id",
    "event_id",
    "source_agent",
    "source_type",
    "timestamp",
    "project_path",
    "session_id",
    "actor",
    "event_type",
    "tool_name",
    "command",
    "file_path",
    "decision",
    "tool_call_id",
    "diff_sha256",
    "diff_bytes",
    "exit_code",
    "duration_ms",
    "approval_required",
    "approval_decision",
    "approval_reason",
    "mcp_server",
    "mcp_tool",
    "url",
    "model",
    "model_provider",
    "git_branch",
    "entrypoint",
    "cli_version",
    "sub_agent",
    "content_preview",
    "content_preview_truncated",
    "content",
    "content_bytes",
    "content_truncated",
    "tags",
    "confidence",
    "evidence",
})
# CLI 0.2.0 `rules test` rejects action fields the published JSON schema lists.
# Allowed columns are the v0.2.0 Event-type fields table; everything else in
# `_ACTION_FIELDS` is stripped. Context fields (actor, session, git_branch, …)
# are valid on every type and are not in this set.
_ACTION_FIELDS = frozenset({
    "command",
    "file_path",
    "exit_code",
    "duration_ms",
    "tool_name",
    "tool_call_id",
    "decision",
    "mcp_server",
    "mcp_tool",
    "url",
    "diff_sha256",
    "diff_bytes",
    "approval_required",
    "approval_decision",
    "approval_reason",
})
_NONE: frozenset[str] = frozenset()
_EVENT_TYPE_ALLOWED_ACTION_FIELDS: dict[str, frozenset[str]] = {
    "session.start": _NONE,
    "session.end": _NONE,
    "prompt.user": _NONE,
    "message.assistant": _NONE,
    "message.reasoning": _NONE,
    "config.agent": _NONE,
    "tool.call": frozenset({"tool_name", "tool_call_id", "mcp_server", "mcp_tool", "url", "file_path", "decision"}),
    "tool.result": frozenset({"tool_name", "tool_call_id", "mcp_server", "mcp_tool", "decision"}),
    "command.exec": frozenset({"command", "tool_name", "tool_call_id", "decision"}),
    "command.result": frozenset({"command", "tool_name", "tool_call_id", "exit_code", "duration_ms", "decision"}),
    "file.read": frozenset({"file_path", "tool_name", "tool_call_id", "decision"}),
    "file.write": frozenset({"file_path", "tool_name", "tool_call_id", "decision", "diff_sha256", "diff_bytes"}),
    "file.delete": frozenset({"file_path", "tool_name", "tool_call_id", "diff_sha256", "diff_bytes"}),
    "permission.requested": frozenset({
        "tool_name", "tool_call_id", "decision",
        "approval_required", "approval_decision", "approval_reason",
    }),
    "permission.approved": frozenset({
        "tool_name", "tool_call_id", "decision",
        "approval_required", "approval_decision", "approval_reason",
    }),
    "permission.denied": frozenset({
        "tool_name", "tool_call_id", "decision",
        "approval_required", "approval_decision", "approval_reason",
    }),
    "config.mcp": frozenset({"mcp_server", "mcp_tool"}),
    "network.indicator": frozenset({"url", "tool_name", "tool_call_id", "mcp_server", "mcp_tool", "decision"}),
}
if set(_EVENT_TYPE_ALLOWED_ACTION_FIELDS) != _EVENT_TYPES:
    raise RuntimeError("Numbat action-field map does not cover every event_type")
_EVENT_TYPE_FORBIDDEN_FIELDS: dict[str, frozenset[str]] = {
    event_type: _ACTION_FIELDS - allowed
    for event_type, allowed in _EVENT_TYPE_ALLOWED_ACTION_FIELDS.items()
}
# Free-text option values the Numbat stream must not carry. --pattern is the
# fsconnect grep/glob text /ops/fsconnect passes through utils/ops_runner.py:
# fsconnect's own audit record leaves it out (a search can be for a secret),
# and this derived stream must not hold more than the audit trail does.
# Paths, roots and table names stay: they are what rules key on.
_SENSITIVE_ARGV_PREFIXES = (
    "--reason=",
    "--instruction=",
    "--commit-message=",
    "--body=",
    "--sql=",
    "--pattern=",
    "--name=",
    "--desc=",
    "--plan=",
)

_WRITE_LOCK = threading.Lock()
_PROCESS_RUN_ID = uuid.uuid4().hex


def redact_argv_for_numbat(argv: list[str]) -> str:
    """Render argv as one shell-quoted ``command`` string, redacting free-text option values.

    Numbat rules evaluate the ``command`` string. Operator-supplied
    ``--reason=`` / ``--instruction=`` values must not land in the projection.

    ``shlex.join`` keeps each argv token a single shell word. The old plain
    ``" ".join`` let the ``<redacted>`` marker read as shell redirection, and
    the pinned Numbat 0.2.0 CLI rejected every such ops event with "shell
    command analysis: unsupported or malformed syntax" (issue #1458 Phase 4),
    and a token holding a space, ``;`` or ``|`` silently changed how the
    command parsed.
    Detection still sees through the quoting: the pinned CLI matches
    ``curl -F '@/home/u/.ssh/id_rsa' https://...`` to ``exfil.curl_post_file``
    exactly as it matches the bare form.
    """
    redacted: list[str] = []
    skip_next = False
    sensitive_flags = {prefix.rstrip("=") for prefix in _SENSITIVE_ARGV_PREFIXES}
    for token in argv:
        if skip_next:
            redacted.append("<redacted>")
            skip_next = False
            continue
        matched_prefix = next((p for p in _SENSITIVE_ARGV_PREFIXES if token.startswith(p)), None)
        if matched_prefix:
            redacted.append(f"{matched_prefix}<redacted>")
            continue
        if token in sensitive_flags:
            redacted.append(token)
            skip_next = True
            continue
        redacted.append(token)
    return shlex.join(redacted)


def redact_url_for_numbat(url: str | None) -> str | None:
    """``scheme://host[:port]`` of ``url``; None when it has no usable host.

    The pre-action hook records the provider's configured ``base_url``, and
    utils/endpoint_trust.py pins the hostname, scheme and port, but nothing
    else, so a URL like ``https://token@api.x.ai/v1`` or
    ``https://api.x.ai/proxy/<token>/v1`` passes it. The Numbat stream is a
    persistent file, so everything past the origin -- userinfo, path, query
    and fragment, any of which can carry a credential -- stays out of it. The
    origin is what endpoint_trust enforces, so it is what a rule can usefully
    key on.
    """
    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if not parts.scheme or not host:
        return None
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urlunsplit((parts.scheme, netloc, "", "", ""))


def posix_path(path: str | Path | None) -> str | None:
    """Normalize a path to ``/`` separators as Numbat's schema requires."""
    if path is None:
        return None
    text = str(path).strip()
    if not text:
        return None
    return text.replace("\\", "/")


def _numbat_cfg(cfg: dict[str, Any] | None) -> dict[str, Any]:
    block = (cfg or {}).get("numbat") or {}
    return block if isinstance(block, dict) else {}


def _is_enabled(cfg: dict[str, Any] | None) -> bool:
    block = _numbat_cfg(cfg)
    return bool(block.get("enabled", True))


def _output_path(cfg: dict[str, Any] | None) -> Path:
    block = _numbat_cfg(cfg)
    raw = block.get("output_path") or DEFAULT_OUTPUT_PATH
    return _anchor(str(raw))


# The mainline plane projects EVERY audit record into the stream, so without a
# cap the file grows without bound on a busy instance. 50 MiB, single .1
# generation -- forensics that need more history archive the .1 themselves.
DEFAULT_MAX_BYTES = 52428800


def _max_bytes(cfg: dict[str, Any] | None) -> int:
    """numbat.max_bytes: rollover threshold; 0 (or negative/garbage) disables."""
    block = _numbat_cfg(cfg)
    try:
        value = int(block.get("max_bytes", DEFAULT_MAX_BYTES))
    except (TypeError, ValueError):
        return DEFAULT_MAX_BYTES
    return value if value > 0 else 0


# Pinned on purpose, not dead config: "cyclaw" is not a legal Numbat
# source_agent enum yet (config.yaml numbat.source_agent), so any configured
# value is clamped back to "unknown" until upstream accepts it. The roadmap
# tracks that as Slice D (docs/plans/remaining_work.md, #1128) and
# test_source_agent_cyclaw_is_forced_to_unknown pins the clamp.
def _source_agent(cfg: dict[str, Any] | None) -> str:
    block = _numbat_cfg(cfg)
    value = str(block.get("source_agent") or DEFAULT_SOURCE_AGENT)
    return value if value == DEFAULT_SOURCE_AGENT else DEFAULT_SOURCE_AGENT


def _source_type(cfg: dict[str, Any] | None) -> str:
    block = _numbat_cfg(cfg)
    value = str(block.get("source_type") or DEFAULT_SOURCE_TYPE)
    return value if value in _SOURCE_TYPES else DEFAULT_SOURCE_TYPE


def build_endpoint() -> dict[str, str]:
    """Host metadata for the required ``endpoint`` object."""
    system = platform.system().lower()
    os_name = {"darwin": "darwin", "linux": "linux", "windows": "windows"}.get(system, system or "unknown")
    machine = platform.machine().lower() or "unknown"
    if machine in {"x86_64", "amd64"}:
        arch = "amd64"
    elif machine in {"aarch64", "arm64"}:
        arch = "arm64"
    else:
        arch = machine
    try:
        username = getpass.getuser() or "unknown"
    except (OSError, KeyError):
        username = "unknown"
    try:
        uid = str(os.getuid())
    except AttributeError:
        uid = "N/A"
    endpoint = {
        "hostname": socket.gethostname() or "unknown",
        "os": os_name,
        "arch": arch,
        "username": username,
        "uid": uid,
    }
    device_id = os.environ.get("NUMBAT_DEVICE_ID", "").strip()
    if device_id:
        endpoint["device_id"] = device_id
    return endpoint


def _unique_tags(tags: list[str] | None) -> list[str]:
    seen: list[str] = []
    for tag in [CYCLAW_TAG, *(tags or ())]:
        cleaned = str(tag).strip()
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return seen


def build_event(
    event_type: str,
    *,
    run_id: str | None = None,
    command: str | None = None,
    file_path: str | None = None,
    exit_code: int | None = None,
    duration_ms: int | None = None,
    tool_name: str | None = None,
    decision: str | None = None,
    approval_required: bool | None = None,
    approval_decision: str | None = None,
    approval_reason: str | None = None,
    git_branch: str | None = None,
    tags: list[str] | None = None,
    confidence: str = "high",
    actor: str | None = None,
    session_id: str | None = None,
    project_path: str | None = None,
    artifact_type: str = "audit_log",
    model: str | None = None,
    model_provider: str | None = None,
    entrypoint: str | None = None,
    content_preview: str | None = None,
    content_preview_truncated: bool | None = None,
    mcp_server: str | None = None,
    mcp_tool: str | None = None,
    url: str | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one CLI-legal Numbat event record (schema 0.3.0).

    ``content_preview_truncated=True`` marks a preview the caller already
    shortened; a preview over ``CONTENT_PREVIEW_MAX_CHARS`` is cut here and
    marked the same way, so no caller can emit an over-long one.
    """
    if event_type not in _EVENT_TYPES:
        raise ValueError(f"unsupported event_type: {event_type!r}")
    if content_preview is not None and len(content_preview) > CONTENT_PREVIEW_MAX_CHARS:
        content_preview = content_preview[:CONTENT_PREVIEW_MAX_CHARS]
        content_preview_truncated = True
    if confidence not in _CONFIDENCE:
        confidence = "high"
    if decision is not None and decision not in _DECISIONS:
        decision = None
    if approval_decision is not None and approval_decision not in _DECISIONS:
        approval_decision = None
    if actor is not None and actor not in _ACTORS:
        actor = None

    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RECORD_TYPE,
        "run_id": run_id or _PROCESS_RUN_ID,
        "endpoint": build_endpoint(),
        "event_id": uuid.uuid4().hex,
        "source_agent": _source_agent(cfg),
        "source_type": _source_type(cfg),
        "timestamp": datetime.now(UTC).isoformat(),
        "event_type": event_type,
        "confidence": confidence,
        "tags": _unique_tags(tags),
        "evidence": {"artifact_type": artifact_type, "local_path": str(_output_path(cfg))},
    }
    optional = {
        "command": command,
        "file_path": posix_path(file_path),
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "tool_name": tool_name,
        "decision": decision,
        "approval_required": approval_required,
        "approval_decision": approval_decision,
        "approval_reason": approval_reason,
        "git_branch": git_branch,
        "actor": actor,
        "session_id": session_id,
        "project_path": posix_path(project_path),
        # Context fields (valid on every event_type; never in _ACTION_FIELDS):
        "model": model,
        "model_provider": model_provider,
        "entrypoint": entrypoint,
        "content_preview": content_preview,
        # Only ever written as true: absent already means "not truncated".
        "content_preview_truncated": True if content_preview_truncated and content_preview is not None else None,
        # Action fields (stripped per event-type allowlist below):
        "mcp_server": mcp_server,
        "mcp_tool": mcp_tool,
        "url": url,
    }
    for key, value in optional.items():
        if value is not None:
            record[key] = value
    for key in _EVENT_TYPE_FORBIDDEN_FIELDS.get(event_type, ()):
        record.pop(key, None)
    extras = set(record) - _KNOWN_FIELDS
    if extras:
        raise ValueError(f"schema extras rejected: {sorted(extras)}")
    return record


# write_ndjson previously opened, wrote, and closed this file on every single
# call -- and the mainline plane reaches it on every audit_log() call, i.e.
# every /query. Mirrors utils/logger.py's _AUDIT_HANDLES: cache one append-mode
# handle per resolved path and reuse it; still flush() after every write so a
# reader (including a test that doesn't close explicitly) observes each event
# immediately -- only the repeated open/close is eliminated.
_NUMBAT_HANDLES: dict[str, TextIO] = {}


def _numbat_handle(path: Path) -> TextIO:
    """Return the cached append-mode handle for path, opening it if needed.

    Caller must hold _WRITE_LOCK.
    """
    key = str(path)
    handle = _NUMBAT_HANDLES.get(key)
    # The cache is keyed on the path STRING, but a rename moves the name off the
    # inode the handle holds. Another process rolls this same stream over -- the
    # action plane runs in ops_runner children while a long-lived gate.py holds
    # its handle open -- so after that child's os.replace, an unchecked cached
    # handle keeps appending into the .1 generation, and the NEXT rollover
    # deletes the whole backlog. Verified: without this check the live file stops
    # existing and every later event lands in .1. The check never raises: a stat
    # error answers "not current", which costs a reopen.
    if handle is not None and not handle.closed and not _audit_handle_is_current(handle, path):
        # Someone rolled the stream over underneath us; drop the stale inode.
        try:
            handle.close()
        except OSError:
            # Losing the fd is acceptable -- the reopen below is what matters,
            # and this module's contract forbids raising from the write path.
            pass
        _NUMBAT_HANDLES.pop(key, None)
        handle = None
    if handle is None or handle.closed:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a", encoding="utf-8")  # noqa: SIM115  # codeql[py/file-not-closed] closed via close_numbat_handles() at exit
        _NUMBAT_HANDLES[key] = handle
    return handle


def close_numbat_handles() -> None:
    """Write out queued events, then flush and close all cached handles.

    Called automatically at process exit, so a CLI that emits and exits still
    writes what it queued; also useful for tests that need the events on disk,
    or need to release file descriptors before deleting their tmp_path output
    files. Waits at most numbat.drain_wait_sec for the queue and again for the
    write lock: a write stuck on a stalled filesystem delays exit by that much
    instead of hanging it, and the OS closes the files. Logs any drop count
    still unreported, and how many queued events are still unwritten, so
    neither is lost silently with the process.
    """
    drain = _WRITER.drain_sec()
    flush_numbat_writes(drain)
    report = _WRITER.take_drop_report()
    if report:
        logger.warning(report[0], *report[1])
    # The writer may release the write lock between slow appends, so the
    # lock below can be free while events are still queued: say how many,
    # since a process exiting now takes them with it.
    unwritten = _WRITER.unwritten()
    if unwritten:
        logger.warning("numbat stream: %d queued event(s) not written after waiting %gs; a process exiting now "
                       "loses them, audit.jsonl is unaffected", unwritten, drain)
    lock = _WRITE_LOCK
    if not lock.acquire(timeout=drain):
        logger.warning("numbat stream: a write is still stuck; its file handles are left to the OS")
        return
    try:
        for handle in _NUMBAT_HANDLES.values():
            try:
                handle.close()
            except OSError:
                # Best-effort at process-exit/test-teardown -- _NUMBAT_HANDLES.clear()
                # below still drops our reference so a future write_ndjson() reopens.
                pass
        _NUMBAT_HANDLES.clear()
    finally:
        lock.release()


atexit.register(close_numbat_handles)


# A rollover must be exclusive ACROSS processes, not just across threads:
# _WRITE_LOCK is process-local, but the action plane (agentic / ops_runner
# children) writes this same path while a long-lived gate.py holds it open.
# A lock file created O_CREAT|O_EXCL is atomic on POSIX and Windows alike and
# needs no dependency. If a holder dies mid-rollover the file would disable
# rollover forever, so one older than this is treated as abandoned.
_ROLLOVER_LOCK_STALE_SEC = 60.0


def _rollover_if_needed(path: Path, max_bytes: int) -> None:
    """Single-generation size rollover: rename to ``<name>.1``, start fresh.

    Caller must hold _WRITE_LOCK. The cached handle is closed and dropped
    BEFORE the rename -- on POSIX an open handle would keep appending to the
    renamed file, and on Windows renaming an open file fails outright. Every
    branch is fail-soft (the module's contract: it runs inside gate/graph on
    every audit_log and must never raise); on any OSError the stream simply
    keeps appending to the oversized file rather than dropping events.

    The size is re-stat'd per write rather than tracked in a counter because
    _WRITE_LOCK is per-process and only the filesystem sees every writer.

    That per-process lock is NOT enough on its own, and the failure is worse
    than it looks: with two writers, the second's os.replace does not append to
    the .1 generation -- it OVERWRITES it. Reproduced by delaying one writer
    between its size check and its rename: a 500-line archive was replaced by
    the 14-byte file the first writer had just created, destroying the whole
    generation. So the rename is taken under an exclusive lock file, and the
    size and inode are re-checked under it: a writer whose measured file has
    already been rotated away by someone else stands down instead of clobbering
    the archive.
    """
    try:
        measured = path.stat()
        if measured.st_size < max_bytes:
            return
    except OSError as exc:
        # Rollover is now effectively off for this path (an unreadable parent, a
        # too-long name). Say so once at debug rather than growing unbounded in
        # total silence -- every other fail-soft path in this module logs.
        logger.debug("numbat rollover size check failed (%s); cap not enforced", type(exc).__name__)
        return

    lock_path = path.with_name(path.name + ".rollover.lock")
    lock_fd = _acquire_rollover_lock(lock_path)
    if lock_fd is None:
        # Another writer is mid-rollover. Skipping is correct, not a loss: this
        # write lands in whichever generation is live, and the next one re-checks.
        return
    try:
        # Re-check UNDER the lock. If the inode changed, the file we measured has
        # already been rotated by the other writer and the live file is its fresh
        # (small) replacement -- renaming that would destroy the archive.
        try:
            current = path.stat()
        except OSError:
            return
        if current.st_ino != measured.st_ino or current.st_size < max_bytes:
            return

        handle = _NUMBAT_HANDLES.pop(str(path), None)
        if handle is not None:
            try:
                handle.close()
            except OSError:
                # Best-effort, same as close_numbat_handles(): the pop() above already
                # dropped our reference, so the next write reopens the path regardless
                # of whether this close succeeded. Raising here would break the
                # never-raise contract for a handle we are discarding anyway.
                pass
        try:
            os.replace(path, path.with_name(path.name + ".1"))
        except OSError:
            # Rename refused (read-only mount, a .1 held open by a reader on Windows,
            # a vanished parent). Falling through leaves the oversized file in place
            # and the next write reopens it: the stream keeps flowing, which is the
            # right trade for a derived forensic log -- audit.jsonl is authoritative.
            pass
    finally:
        _release_rollover_lock(lock_fd, lock_path)


def _acquire_rollover_lock(lock_path: Path) -> int | None:
    """Return an fd for an exclusively-created lock file, or None if held elsewhere.

    Never raises: this sits on the audit_log write path.
    """
    try:
        return os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        # Expected whenever another writer holds the lock -- not an error, and
        # the only branch that continues below to consider reclaiming a stale one.
        pass
    except OSError:
        return None
    # Held. Reclaim it only if it is old enough that its owner cannot still be
    # working -- a rollover is two syscalls, so anything this old is abandoned.
    try:
        age = time.time() - lock_path.stat().st_mtime
    except OSError:
        return None
    if age < _ROLLOVER_LOCK_STALE_SEC:
        return None
    try:
        os.unlink(lock_path)
        return os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        # Lost the reclaim race to another writer; it owns the rollover now.
        return None


def _release_rollover_lock(lock_fd: int, lock_path: Path) -> None:
    """Close and remove the rollover lock. Never raises."""
    try:
        os.close(lock_fd)
    except OSError:
        # Losing the fd is survivable and must not propagate: this runs in a
        # finally on the audit_log write path, where raising would mask the
        # rollover's own outcome and break the module's never-raise contract.
        pass
    try:
        os.unlink(lock_path)
    except OSError:
        # The lock file outliving us only delays the NEXT rollover, and the
        # stale-age reclaim in _acquire_rollover_lock recovers from exactly
        # this -- so a failed unlink is self-healing rather than fatal.
        pass


def _write_line(path: Path, line: str, max_bytes: int) -> None:
    """Append one serialized line, rolling the file over first when it is full.

    Runs on the writer thread (see _StreamWriter). Raises on I/O errors; the
    writer logs them.
    """
    with _WRITE_LOCK:
        if max_bytes:
            _rollover_if_needed(path, max_bytes)
        handle = _numbat_handle(path)
        handle.write(line)
        handle.flush()


# One writer thread for the whole stream.
#
# Every append used to run on the caller's thread. The audit record that ends
# every /query is projected here (utils/logger.audit_log ->
# project_audit_record), so a filesystem that stalled under numbat.output_path
# held that request, and every other request queued on _WRITE_LOCK behind it.
# #1467 bounded only the pre-action hook's own verdict write.
#
# Now one daemon thread owns every append. A caller queues its line and waits
# for that line to be written for at most numbat.write_wait_sec. On a healthy disk
# (an append takes microseconds, a rollover milliseconds) the line is in the
# file when the call returns, as before, so readers, the one-shot CLIs and the
# tests see what they always saw. A write that overruns the wait marks the
# stream stalled, and later callers queue their line without waiting until the
# writer finishes a write again. With numbat.max_queued_writes lines already
# waiting, a new line is dropped and counted, and the count is logged at most
# once per numbat.drop_log_interval_sec; drops that interval held back are
# reported when the queue drains, or at exit. This stream is derived and
# forensic, audit.jsonl is written separately and stays authoritative, so
# dropping lines beats holding requests.
#
# Order: one writer, first in first out, so lines land in the order callers
# queued them; for any one thread, the order it emitted them.
# Exit: close_numbat_handles(), registered with atexit, waits up to
# numbat.drain_wait_sec for queued lines first.
# Fork: a forked child gets a fresh writer and write lock (see
# _reset_after_fork). CyClaw itself only forks to exec (subprocess), and its
# multiprocessing tests use spawn.
# The four limits are tunables in config.yaml's numbat block (write_wait_sec,
# max_queued_writes, drop_log_interval_sec, drain_wait_sec). These are the
# values used when the block does not set one, or sets one boot validation
# would refuse; they match the shipped config.
_WRITE_WAIT_SEC = 1.0
_MAX_QUEUED_WRITES = 1000
_DROP_LOG_INTERVAL_SEC = 60.0
_DRAIN_WAIT_SEC = 2.0


class _WriterSettings(NamedTuple):
    wait_sec: float
    max_queued: int
    drop_log_interval_sec: float
    drain_sec: float


def _positive(value: Any, default: float) -> float:
    # A usable limit is a positive number of seconds no longer than
    # threading.TIMEOUT_MAX, the longest timed wait the platform accepts. The
    # one comparison refuses YAML's .nan too, since every comparison with NaN
    # is false (Condition.wait(nan) returns at once, so a wait loop would
    # spin), and .inf or any longer value (the wait raises OverflowError).
    # Comparing an int is exact, so a huge one never reaches float().
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 < value <= threading.TIMEOUT_MAX:
        return default
    return float(value)


def _writer_settings(cfg: dict[str, Any] | None) -> _WriterSettings:
    """The writer limits from ``cfg``'s numbat block, each falling back to its default."""
    block = _numbat_cfg(cfg)
    max_queued = block.get("max_queued_writes")
    if isinstance(max_queued, bool) or not isinstance(max_queued, int) or max_queued < 1:
        max_queued = _MAX_QUEUED_WRITES
    return _WriterSettings(
        wait_sec=_positive(block.get("write_wait_sec"), _WRITE_WAIT_SEC),
        max_queued=max_queued,
        drop_log_interval_sec=_positive(block.get("drop_log_interval_sec"), _DROP_LOG_INTERVAL_SEC),
        drain_sec=_positive(block.get("drain_wait_sec"), _DRAIN_WAIT_SEC),
    )

# A warning decided under the writer's lock, as a lazy %-format and its
# arguments, and logged after the lock is released.
_LogMsg = tuple[str, tuple[Any, ...]]


class _StreamWriter:
    """The stream's writer thread and the bounded queue that feeds it."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._pending: deque[tuple[int, Path, str, int]] = deque()
        # Sequence numbers: the last line queued, and the last line the writer
        # finished with (written, or failed and logged).
        self._queued = 0
        self._written = 0
        self._stalled = False
        self._stalled_since = 0.0
        self._thread: threading.Thread | None = None
        self.dropped = 0
        self._dropped_unlogged = 0
        self._last_drop_log: float | None = None
        # The drain limit of the last line queued, for close_numbat_handles()
        # at exit, which has no cfg of its own.
        self._drain_sec: float | None = None
        # Writes that raised (logged, not in the stream), and the first one's
        # sequence number, so flush() can say when it waited for a lost line.
        self.failed = 0
        self._first_failed_seq: int | None = None

    def submit(self, path: Path, line: str, max_bytes: int, settings: _WriterSettings) -> None:
        """Queue ``line`` and wait for it as the comment above _WRITE_WAIT_SEC describes."""
        message: _LogMsg | None = None
        with self._cond:
            self._drain_sec = settings.drain_sec
            if len(self._pending) >= settings.max_queued:
                message = self._drop(settings, f"{len(self._pending)} are still waiting to be written")
            elif self._running() or self._start():
                self._queued += 1
                seq = self._queued
                self._pending.append((seq, path, line, max_bytes))
                self._cond.notify_all()
                if not self._stalled and threading.current_thread() is not self._thread:
                    message = self._wait_for(seq, settings)
            else:
                # No writer thread can start: the interpreter is shutting down
                # (Python 3.12 refuses new threads once exit begins) or the
                # process is out of threads. Writing on this thread instead
                # would leave the caller behind a disk that may have stalled,
                # with no bound, so the line is dropped and counted like one
                # past a full queue. CyClaw's own atexit handlers emit nothing.
                message = self._drop(settings, "no writer thread could start")
        # Logged outside the lock, so a slow log handler cannot hold other
        # callers.
        if message:
            logger.warning(message[0], *message[1])

    def flush(self, timeout: float) -> bool:
        """Wait up to ``timeout`` s for every line queued so far.

        True once all of them are in the stream. False when the wait runs out,
        or when one of them failed to write (the writer logged it, and it is
        not in the stream).
        """
        with self._cond:
            target = self._queued
            if self._written < target:
                if not self._running() and not self._start():
                    return False
                deadline = time.monotonic() + timeout
                while self._written < target:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(remaining)
            return self._first_failed_seq is None or self._first_failed_seq > target

    def take_drop_report(self) -> _LogMsg | None:
        """A warning for drops counted but not yet reported, or None; resets the count."""
        with self._cond:
            return self._drop_report_locked()

    def _drop_report_locked(self) -> _LogMsg | None:
        if not self._dropped_unlogged:
            return None
        count, self._dropped_unlogged, self._last_drop_log = self._dropped_unlogged, 0, time.monotonic()
        return ("numbat stream: dropped %d more event(s) since the last report, %d in all; audit.jsonl is "
                "unaffected", (count, self.dropped))

    def unwritten(self) -> int:
        """Lines queued that the writer has not finished with yet."""
        with self._cond:
            return self._queued - self._written

    def drain_sec(self) -> float:
        """How long exit waits for queued lines: the last configured value, else the default."""
        with self._cond:
            return _DRAIN_WAIT_SEC if self._drain_sec is None else self._drain_sec

    def _wait_for(self, seq: int, settings: _WriterSettings) -> _LogMsg | None:
        """Wait (lock held) up to settings.wait_sec for line ``seq``; a warning if it overran.

        Also stops waiting as soon as another caller finds the stream stalled,
        so callers already waiting when a stall is found do not each sit out
        their own full wait.
        """
        deadline = time.monotonic() + settings.wait_sec
        while self._written < seq:
            if self._stalled:
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._stalled = True
                self._stalled_since = time.monotonic()
                self._cond.notify_all()
                return ("numbat stream: an event was not written within %gs (is the filesystem under "
                        "numbat.output_path stalled?); later events are queued without waiting, up to %d",
                        (settings.wait_sec, settings.max_queued))
            self._cond.wait(remaining)
        return None

    def _drop(self, settings: _WriterSettings, cause: str) -> _LogMsg | None:
        """Count a dropped line (lock held); a warning at most once per interval."""
        self.dropped += 1
        self._dropped_unlogged += 1
        now = time.monotonic()
        if self._last_drop_log is not None and now - self._last_drop_log < settings.drop_log_interval_sec:
            return None
        count, self._dropped_unlogged, self._last_drop_log = self._dropped_unlogged, 0, now
        return ("numbat stream: dropped %d event(s) since the last report, %d in all, because %s; audit.jsonl is "
                "unaffected", (count, self.dropped, cause))

    def _running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _start(self) -> bool:
        thread = threading.Thread(target=self._run, name="numbat-stream-writer", daemon=True)
        try:
            thread.start()
        except RuntimeError:
            return False
        self._thread = thread
        return True

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._pending:
                    self._cond.wait()
                seq, path, line, max_bytes = self._pending.popleft()
            messages: list[_LogMsg] = []
            failed = False
            try:
                _write_line(path, line, max_bytes)
            except Exception as exc:  # noqa: BLE001 - the writer outlives any one bad write
                failed = True
                messages.append(("numbat stream write to %s failed: %s", (path, exc)))
            with self._cond:
                self._written = seq
                if failed:
                    self.failed += 1
                    if self._first_failed_seq is None:
                        self._first_failed_seq = seq
                if self._stalled:
                    self._stalled = False
                    messages.append(("numbat stream: a write finished after %.1fs; callers wait for "
                                     "their events again", (time.monotonic() - self._stalled_since,)))
                if not self._pending:
                    # The queue has drained: drops the interval kept quiet
                    # would otherwise go unreported until the next drop.
                    report = self._drop_report_locked()
                    if report:
                        messages.append(report)
                self._cond.notify_all()
            for fmt, args in messages:
                logger.warning(fmt, *args)


_WRITER = _StreamWriter()


def flush_numbat_writes(timeout: float | None = None) -> bool:
    """Wait until every event queued so far is in the stream; True if it is.

    False when the wait runs out, or when one of those events failed to write
    (logged by the writer).

    Waits at most ``timeout`` seconds (default: numbat.drain_wait_sec as last
    configured). Never raises.
    """
    try:
        return _WRITER.flush(_WRITER.drain_sec() if timeout is None else timeout)
    except Exception as exc:  # noqa: BLE001 - this module never raises
        logger.warning("numbat stream flush failed: %s", exc)
        return False


def _reset_after_fork() -> None:
    """A forked child starts with no writer thread and a write lock nobody holds.

    The parent's writer thread does not exist in the child, and a lock it held
    at the fork would stay held there forever. Lines the parent queued are the
    parent's to write.
    """
    global _WRITER, _WRITE_LOCK
    _WRITER = _StreamWriter()
    _WRITE_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):  # POSIX only
    os.register_at_fork(after_in_child=_reset_after_fork)


def write_ndjson(record: dict[str, Any], path: Path, *, max_bytes: int = 0,
                 cfg: dict[str, Any] | None = None) -> None:
    """Queue one JSON line for the stream's writer thread (see _StreamWriter).

    Returns once the line is written, or after numbat.write_wait_sec while
    the writer is stuck, or at once when it is already known to be stuck. When
    its queue is full, or no writer thread can start, the line is dropped and
    counted instead. ``cfg`` supplies
    those limits (see _writer_settings); without it the defaults apply.
    Serialization errors still raise here, to the caller.

    ``max_bytes`` > 0 arms the size rollover above, checked before the write
    so no single append is split across generations.

    It defaults to 0 (uncapped) even though the module ships DEFAULT_MAX_BYTES:
    config.yaml is the single source of truth for tunables, and only
    emit_numbat_event() holds the cfg to read numbat.max_bytes from. A caller
    handed just a path therefore gets the old unbounded behaviour rather than a
    surprise rename it never configured. The shipped path always passes the
    configured value -- see the emit_numbat_event() call site.
    """
    line = json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n"
    _WRITER.submit(path, line, max_bytes, _writer_settings(cfg))


def emit_numbat_event(
    event_type: str,
    *,
    command: str | None = None,
    file_path: str | None = None,
    exit_code: int | None = None,
    duration_ms: int | None = None,
    tool_name: str | None = None,
    decision: str | None = None,
    approval_required: bool | None = None,
    approval_decision: str | None = None,
    approval_reason: str | None = None,
    git_branch: str | None = None,
    tags: list[str] | None = None,
    confidence: str = "high",
    actor: str | None = None,
    session_id: str | None = None,
    project_path: str | None = None,
    artifact_type: str = "audit_log",
    run_id: str | None = None,
    model: str | None = None,
    model_provider: str | None = None,
    entrypoint: str | None = None,
    content_preview: str | None = None,
    content_preview_truncated: bool | None = None,
    mcp_server: str | None = None,
    mcp_tool: str | None = None,
    url: str | None = None,
    config_path: str = "config.yaml",
    cfg: dict[str, Any] | None = None,
) -> None:
    """Emit one Numbat event. Never raises."""
    try:
        if cfg is None:
            cfg = _get_config(config_path)
        if not _is_enabled(cfg):
            return
        record = build_event(
            event_type,
            run_id=run_id,
            command=command,
            file_path=file_path,
            exit_code=exit_code,
            duration_ms=duration_ms,
            tool_name=tool_name,
            decision=decision,
            approval_required=approval_required,
            approval_decision=approval_decision,
            approval_reason=approval_reason,
            git_branch=git_branch,
            tags=tags,
            confidence=confidence,
            actor=actor,
            session_id=session_id,
            project_path=project_path,
            artifact_type=artifact_type,
            model=model,
            model_provider=model_provider,
            entrypoint=entrypoint,
            content_preview=content_preview,
            content_preview_truncated=content_preview_truncated,
            mcp_server=mcp_server,
            mcp_tool=mcp_tool,
            url=url,
            cfg=cfg,
        )
        write_ndjson(record, _output_path(cfg), max_bytes=_max_bytes(cfg), cfg=cfg)
    except Exception as exc:  # noqa: BLE001 - forensic projection must never fail the caller
        logger.warning("numbat emit failed for %s: %s", event_type, exc)


def emit_numbat_command(
    command: str,
    *,
    exit_code: int | None = None,
    duration_ms: int | None = None,
    tool_name: str | None = None,
    tags: list[str] | None = None,
    actor: str | None = None,
    git_branch: str | None = None,
    artifact_type: str = "audit_log",
    run_id: str | None = None,
    config_path: str = "config.yaml",
    cfg: dict[str, Any] | None = None,
) -> None:
    """Emit ``command.exec`` plus ``command.result`` when an outcome exists.

    Numbat's CLI forbids ``exit_code`` / ``duration_ms`` on ``command.exec``.
    Never raises.
    """
    shared: dict[str, Any] = {
        "command": command,
        "tool_name": tool_name,
        "tags": tags,
        "actor": actor,
        "git_branch": git_branch,
        "artifact_type": artifact_type,
        "run_id": run_id,
        "config_path": config_path,
        "cfg": cfg,
    }
    emit_numbat_event("command.exec", **shared)
    if exit_code is not None or duration_ms is not None:
        emit_numbat_event("command.result", exit_code=exit_code, duration_ms=duration_ms, **shared)


# ---------------------------------------------------------------------------
# Mainline audit-trail projection (utils/logger.audit_log -> Numbat NDJSON)
# ---------------------------------------------------------------------------
#
# The emitters above cover the out-of-band ACTION plane (agentic/ops). The
# request path's append-only audit trail (rag_query, soul governance, MCP,
# guardrails) also projects here so ONE ndjson file describes CyClaw activity
# end to end. audit.jsonl stays authoritative; this remains a derived,
# fail-soft stream. Imported lazily by utils/logger.py at call time only, so
# gate.py/graph.py gain no import-time surface.

AUDIT_ARTIFACT_TYPE = "cyclaw_audit_jsonl"
_AUDIT_ENTRYPOINT = "cyclaw"

# A whole audit record does not fit in CONTENT_PREVIEW_MAX_CHARS, so the preview
# packs keys in this order and drops whatever no longer fits (flagging the event
# content_preview_truncated). query_hash follows the event name because it is
# the join key back to audit.jsonl, which keeps every field, and to
# spend.jsonl. Keys not listed here are packed afterwards in record order.
_AUDIT_PREVIEW_PRIORITY = (
    "event",
    "query_hash",
    "model_used",
    "top_score",
    "retrieval_mode",
    "hit_count",
    "online_escalated",
    "guardrail_blocked",
    "pre_action_hook_denied",
    "rerank_vetoed",
    "error",
)

# CyClaw audit ``event`` name -> (numbat event_type, actor, confidence).
# Unknown events fall back to ("tool.call", "tool", "low") -- an audit line
# is never dropped, just downgraded in confidence.
# Audit events written by the out-of-band ACTION plane already have direct
# Numbat emits (e.g. agentic/fsconnect/client.py calls emit_numbat_event).
# Projecting them again from the mainline audit trail would double-write and
# reorder the NDJSON stream, so project_audit_record skips them.
#
# Membership rule: the event's own code path calls audit_log(...) AND an
# emit_numbat_* helper for the same action, so the stream already has a
# record. Each entry below is paired with the emit site that makes it a
# duplicate -- keep them in step when either side moves.
_AUDIT_ACTION_PLANE_EVENTS: frozenset[str] = frozenset({
    # agentic/fsconnect/client.py::_audit -- emit_numbat_event("file.read")
    "fsconnect_read",
})

_AUDIT_EVENT_MAP: dict[str, tuple[str, str, str]] = {
    "rag_query": ("prompt.user", "user", "high"),
    "user_gate_pause": ("permission.requested", "system", "high"),
    "prompt_injection_blocked": ("permission.denied", "system", "high"),
    "rate_limit_exceeded": ("permission.denied", "system", "high"),
    # A request refused before any work ran is a denial, whatever the reason
    # (role, credential, capacity, missing index); failures mid-run are
    # tool.result below. The reason rides in content_preview.
    "query_rejected": ("permission.denied", "system", "high"),
    "graph_busy": ("permission.denied", "system", "high"),
    "index_build_rejected": ("permission.denied", "system", "high"),
    "console_session_rejected": ("permission.denied", "system", "high"),
    "auth_credential_rejected": ("permission.denied", "system", "high"),
    "auth_login_failed": ("permission.denied", "system", "high"),
    "auth_busy": ("permission.denied", "system", "high"),
    "memory_propose_rejected": ("permission.denied", "system", "high"),
    "memory_reject_rejected": ("permission.denied", "system", "high"),
    "memory_apply_rejected": ("permission.denied", "system", "high"),
    "memory_apply_injection_blocked": ("permission.denied", "system", "high"),
    "soul_drift_detected": ("config.agent", "system", "high"),
    "soul_evolution_applied": ("config.agent", "system", "high"),
    "soul_evolution_failed": ("config.agent", "system", "high"),
    "soul_evolution_proposed": ("config.agent", "system", "high"),
    "soul_apply_injection_blocked": ("permission.denied", "system", "high"),
    "soul_apply_rejected": ("permission.denied", "system", "high"),
    "soul_read": ("config.agent", "system", "medium"),
    "soul_restored_from_backup": ("config.agent", "system", "medium"),
    "soul_restore_failed": ("config.agent", "system", "medium"),
    "soul_restore_scan_flags": ("config.agent", "system", "medium"),
    "mcp_rag_query": ("tool.call", "tool", "high"),
    "mcp_rag_error": ("tool.result", "tool", "high"),
    "retrieval_degraded": ("tool.result", "tool", "high"),
    "mcp_manifest_drift": ("config.mcp", "system", "medium"),
    "grok_prompt_truncated": ("message.assistant", "assistant", "high"),
    "claude_prompt_truncated": ("message.assistant", "assistant", "high"),
    "graph_error": ("tool.result", "tool", "medium"),
    "graph_timeout": ("tool.result", "tool", "medium"),
    "skipped_sources": ("tool.result", "tool", "medium"),
}

# model_used role -> model_provider. The role vocabulary is frozen by
# metrics.py, so this mapping is stable.
_AUDIT_MODEL_PROVIDERS = {
    "grok": "xai",
    "claude": "anthropic",
}


def _preview_worthy(value: Any) -> bool:
    """False for values whose absence already says the same thing.

    ``False`` and empty containers are skipped so the 200 characters go to
    fields that carry information. Identity checks keep ``0``/``0.0`` (a
    real top_score or hit_count), which compare equal to ``False``.
    """
    if value is None or value is False:
        return False
    return not (isinstance(value, (str, list, dict)) and not value)


def _audit_content_preview(record: dict[str, Any]) -> tuple[str | None, bool]:
    """Pack CyClaw-only forensics into one JSON string of at most 200 characters.

    Returns ``(preview, truncated)``. ``record`` is the ALREADY redacted/hashed
    legacy audit record, so raw query text cannot leak through here by
    construction. Numbat's additionalProperties:false means these fields cannot
    be top-level. Keys go in ``_AUDIT_PREVIEW_PRIORITY`` order, then record
    order; a key that would push the JSON past the cap is dropped and the rest
    still get a chance, so the result is always complete, parseable JSON.
    ``truncated`` is True when any key was dropped for space; ``False`` and
    empty values are omitted by design and do not count as truncation.
    """
    candidates = [
        (key, value) for key, value in record.items()
        if key != "timestamp" and _preview_worthy(value)
    ]
    rank = {key: index for index, key in enumerate(_AUDIT_PREVIEW_PRIORITY)}
    candidates.sort(key=lambda item: rank.get(item[0], len(rank)))

    packed: dict[str, Any] = {}
    truncated = False
    for key, value in candidates:
        # Rename the legacy "event" tag so the preview is self-describing.
        trial = {**packed, "cyclaw_event" if key == "event" else key: value}
        if len(json.dumps(trial, default=str, separators=(",", ":"))) <= CONTENT_PREVIEW_MAX_CHARS:
            packed = trial
        else:
            truncated = True
    if not packed:
        return None, truncated
    return json.dumps(packed, default=str, separators=(",", ":")), truncated


def project_audit_record(
    record: dict[str, Any],
    *,
    cfg: dict[str, Any] | None = None,
) -> None:
    """Project one redacted legacy audit record into the Numbat NDJSON stream.

    Called by utils/logger.audit_log() AFTER the legacy write. Never raises,
    never writes the legacy file, and returns silently when numbat.enabled is
    false or the record carries no usable event identity.
    """
    try:
        if not _is_enabled(cfg):
            return
        event_name = record.get("event")
        if not isinstance(event_name, str) or not event_name:
            return
        if event_name in _AUDIT_ACTION_PLANE_EVENTS:
            # Action-plane events are already emitted directly to Numbat.
            # Do not project the legacy audit record a second time.
            return
        event_type, actor, confidence = _AUDIT_EVENT_MAP.get(
            event_name, ("tool.call", "tool", "low"),
        )
        tags = ["cyclaw", event_name]
        if record.get("guardrail_blocked"):
            tags.append("guardrail_blocked")

        role = record.get("model_used")
        model_provider = None
        if isinstance(role, str) and role:
            model_provider = _AUDIT_MODEL_PROVIDERS.get(
                role,
                record.get("llm_provider")
                or (cfg or {}).get("models", {}).get("local_llm", {}).get("provider", "ollama"),
            )
        # The model that produced this record: the vendor-resolved
        # served_model when a Grok/Claude call reported one (graph.py records
        # it next to the configured llm_model, e.g. grok-4.5 -> grok-4.5-0913),
        # else the configured tag. Numbat's model field names what actually
        # ran; the configured alias stays in audit.jsonl, joinable by
        # query_hash.
        model = next(
            (m for m in (record.get("served_model"), record.get("llm_model")) if isinstance(m, str) and m),
            None,
        )

        # decision: permission.* types carry it natively; for prompt.user the
        # CLI allowlist strips it, so the guardrail verdict rides in
        # content_preview instead (guardrail_blocked stays in the preview).
        decision = "denied" if event_type == "permission.denied" else None
        if event_type == "permission.requested":
            decision = "asked"

        mcp_server = mcp_tool = tool_name = None
        if event_name in ("mcp_rag_query", "mcp_rag_error"):
            mcp_server, mcp_tool, tool_name = "cyclaw-hybrid-rag", "hybrid_search", "hybrid_search"
        elif event_name == "retrieval_degraded":
            tool_name = "hybrid_search"
        elif confidence in ("medium", "low"):
            tool_name = event_name

        content_preview, preview_truncated = _audit_content_preview(record)
        emit_numbat_event(
            event_type,
            actor=actor,
            confidence=confidence,
            decision=decision,
            tool_name=tool_name,
            mcp_server=mcp_server,
            mcp_tool=mcp_tool,
            model=model,
            model_provider=model_provider,
            entrypoint=_AUDIT_ENTRYPOINT,
            content_preview=content_preview,
            content_preview_truncated=preview_truncated,
            tags=tags,
            artifact_type=AUDIT_ARTIFACT_TYPE,
            cfg=cfg,
        )
    except Exception as exc:  # noqa: BLE001 - projection must never break audit
        logger.warning("numbat audit projection failed for %r: %s",
                       record.get("event"), exc)


__all__ = [
    "AUDIT_ARTIFACT_TYPE",
    "CONTENT_PREVIEW_MAX_CHARS",
    "SCHEMA_VERSION",
    "build_endpoint",
    "build_event",
    "emit_numbat_command",
    "emit_numbat_event",
    "flush_numbat_writes",
    "posix_path",
    "redact_url_for_numbat",
    "project_audit_record",
    "redact_argv_for_numbat",
]
