"""Telegram channel runners — T1 notify, T2 chat, T3 consent, and T4 staging.

Phase map (see docs/channels/TELEGRAM_DESIGN.md):
  T1  send_notify          — IMPLEMENTED (this module)
  T2  handle_inbound_text  — IMPLEMENTED (long-poll loop in poll_once / poll_forever)
  T3  hybrid confirm UX    — explicit, single-use, TTL-bound command
  T4  media / fsconnect    — explicit private-chat staging only; no auto-index

No graph imports. All CyClaw answers go through HTTP POST /query.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from telegram import client as tg_client
from telegram.config import TelegramConfig
from telegram.media import MediaAttachment, attachment_from_message, save_confirmation, stage_attachment
from telegram.ratelimit import get_limiter
from telegram.state import claim_hybrid_confirm, grant_hybrid_confirm, load_offset, save_offset
from utils.errors import TelegramRefused, TelegramRuntimeError
from utils.logger import audit_log, query_fingerprint

# Reserved commands. BotFather may append @BotName.
_CMD_RE = re.compile(r"^/(help|status|id|online|save)(?:@\S+)?(?:\s|$)", re.IGNORECASE)
_ONLINE_CMD_RE = re.compile(r"^/online(?:@\S+)?(?:\s+(?P<args>.*))?$", re.IGNORECASE)

_HELP_TEXT = (
    "CyClaw Telegram channel\n"
    "/help — this text\n"
    "/status — loopback CyClaw /health\n"
    "/id — your chat id\n"
    "/online on <grok|claude> — one explicit external fallback for your next "
    "private-chat message only\n"
    "Anything else → local RAG via POST /query (mode=chat).\n"
    "Media staging requires a private-chat photo/document captioned /save --confirm <reason>."
)

_POLL_RETRY_SLEEP_CAP_SEC = 60.0


def send_notify(
    cfg: TelegramConfig,
    *,
    chat_id: int | str,
    text: str,
) -> dict[str, Any]:
    """T1: outbound notify. Works in mode=notify and mode=chat."""
    if not cfg.enabled:
        raise TelegramRefused(
            "telegram.enabled is false",
            details={"gate": "enabled"},
        )
    return tg_client.send_message(cfg, chat_id=chat_id, text=text)


def _extract_answer(query_response: dict[str, Any]) -> str:
    """Answer text from CyClaw /query JSON (schemas.api.QueryResponse.answer first)."""
    # Live gate returns QueryResponse: answer + model_used (+ sources, …).
    val = query_response.get("answer")
    if isinstance(val, str) and val.strip():
        return val
    # Defensive aliases if a proxy rewrites the body.
    for key in ("response", "text", "output"):
        alt = query_response.get(key)
        if isinstance(alt, str) and alt.strip():
            return alt
    for nest in ("data", "result"):
        inner = query_response.get(nest)
        if isinstance(inner, dict):
            nested = inner.get("answer")
            if isinstance(nested, str) and nested.strip():
                return nested
    err = query_response.get("error")
    if isinstance(err, str) and err.strip():
        return f"(error) {err.strip()}"
    return "(no answer field in /query response)"


def _is_private_chat(chat_type: str) -> bool:
    # Telegram private DMs only. Groups/supergroups/channels share one chat_id
    # across senders — T3 consent must not be chat-scoped there (issue #792).
    return chat_type == "private"


def _dispatch_command(
    cfg: TelegramConfig,
    *,
    chat_id: int | str,
    chat_type: str,
    text: str,
) -> str | None:
    """Return reply text for reserved commands, or None if not a command."""
    m = _CMD_RE.match(text.strip())
    if not m:
        return None
    cmd = m.group(1).lower()
    if cmd == "help":
        return _HELP_TEXT
    if cmd == "id":
        return f"chat_id={chat_id}"
    if cmd == "status":
        return tg_client.fetch_loopback_health(cfg)
    if cmd == "online":
        return _online_command(cfg, chat_id=chat_id, chat_type=chat_type, text=text)
    if cmd == "save":
        return "Attach a photo or document with caption: /save --confirm <reason>"
    return None


def _online_command(
    cfg: TelegramConfig,
    *,
    chat_id: int | str,
    chat_type: str,
    text: str,
) -> str:
    """Grant one short-lived, provider-specific T3 consent without a core import."""
    if not cfg.allow_hybrid_confirm:
        return "Hybrid confirmation is disabled by telegram.allow_hybrid_confirm."
    if not _is_private_chat(chat_type):
        # ponytail: refuse groups rather than bind sender ids — multi-user ACLs
        # are a design non-goal; private DM is the single-operator path.
        audit_log(
            {
                "event": "telegram_hybrid_confirm_refused",
                "channel": "telegram",
                "chat_id": str(chat_id),
                "chat_type": chat_type,
                "gate": "private_chat_only",
            },
            config_path=cfg._config_path,
        )
        return (
            "Hybrid confirmation (/online) is private-chat only. "
            "Use a 1:1 DM with the bot, not a group."
        )
    match = _ONLINE_CMD_RE.fullmatch(text.strip())
    args = match.group("args").split() if match and match.group("args") else []
    if len(args) != 2 or args[0].lower() != "on" or args[1].lower() not in {"grok", "claude"}:
        return "Usage: /online on <grok|claude> (one next private-chat message only)."
    provider = args[1].lower()
    confirm_until = grant_hybrid_confirm(
        chat_id,
        provider=provider,
        ttl_sec=cfg.hybrid_confirm_ttl_sec,
    )
    audit_log(
        {
            "event": "telegram_hybrid_confirm_granted",
            "channel": "telegram",
            "chat_id": str(chat_id),
            "chat_type": "private",
            "provider": provider,
            "ttl_sec": cfg.hybrid_confirm_ttl_sec,
            "confirm_until": confirm_until,
        },
        config_path=cfg._config_path,
    )
    return (
        f"One {provider} confirmation is armed for your next non-command private "
        f"message for up to {cfg.hybrid_confirm_ttl_sec} seconds."
    )


def _check_inbound_gate(cfg: TelegramConfig, chat_id: int | str, update_id: int | None) -> None:
    """Shared inbound gate: enabled, chat mode, allowlist (audited), rate limit.

    One body for text and media so the two paths cannot drift apart.
    """
    if not cfg.enabled:
        raise TelegramRefused("telegram.enabled is false", details={"gate": "enabled"})
    if cfg.mode != "chat":
        raise TelegramRefused(
            "inbound chat requires telegram.mode: chat",
            details={"gate": "mode", "mode": cfg.mode},
        )
    if not cfg.is_chat_allowed(chat_id):
        audit_log(
            {
                "event": "telegram_inbound_refused",
                "channel": "telegram",
                "reason": "allowlist",
                "chat_id": str(chat_id),
                "update_id": update_id,
            },
            config_path=cfg._config_path,
        )
        raise TelegramRefused(
            "chat_id not in telegram.allowed_chat_ids",
            details={"chat_id": str(chat_id), "gate": "allowlist"},
        )

    get_limiter(cfg.rate_limit.max_ops, cfg.rate_limit.window_seconds).check(
        f"tg:inbound:{chat_id}"
    )


def handle_inbound_text(
    cfg: TelegramConfig,
    *,
    chat_id: int | str,
    text: str,
    update_id: int | None = None,
    chat_type: str = "private",
) -> dict[str, Any]:
    """T2: allowlisted inbound text → command or POST /query → reply via Bot API.

    ``chat_type`` defaults to ``private`` for unit callers; the poll loop always
    passes Telegram's real type. T3 hybrid consent is private-chat only.
    """
    _check_inbound_gate(cfg, chat_id, update_id)

    audit_log(
        {
            "event": "telegram_inbound",
            "channel": "telegram",
            "chat_id": str(chat_id),
            "update_id": update_id,
            # Telegram text never reaches audit_log in plaintext, regardless
            # of the global include_query_hash opt-out.
            "query_hash": query_fingerprint(text, config_path=cfg._config_path),
            "query_len": len(text),
            "mode": cfg.mode,
        },
        config_path=cfg._config_path,
    )

    cmd_reply = _dispatch_command(cfg, chat_id=chat_id, chat_type=chat_type, text=text)
    if cmd_reply is not None:
        outbound = tg_client.send_message(cfg, chat_id=chat_id, text=cmd_reply)
        return {"command": True, "outbound": outbound, "answer": cmd_reply}

    # T3: only claim consent in a private chat so a group peer cannot spend
    # another member's /online grant (or any stale chat-scoped session file).
    online_provider = None
    if cfg.allow_hybrid_confirm and _is_private_chat(chat_type):
        try:
            online_provider = claim_hybrid_confirm(chat_id)
        except TelegramRuntimeError:
            audit_log(
                {
                    "event": "telegram_hybrid_confirm_state_error",
                    "channel": "telegram",
                    "chat_id": str(chat_id),
                    "chat_type": "private",
                    "update_id": update_id,
                    "gate": "hybrid_confirm_state",
                    "retryable": True,
                },
                config_path=cfg._config_path,
            )
            raise
    if online_provider is not None:
        audit_log(
            {
                "event": "telegram_hybrid_confirm_consumed",
                "channel": "telegram",
                "chat_id": str(chat_id),
                "chat_type": "private",
                "update_id": update_id,
                "provider": online_provider,
                "query_hash": query_fingerprint(text, config_path=cfg._config_path),
                "query_len": len(text),
            },
            config_path=cfg._config_path,
        )
    result = tg_client.post_query(
        cfg,
        query=text,
        user_confirmed_online=online_provider is not None,
        online_provider=online_provider,
    )
    answer = _extract_answer(result)
    try:
        outbound = tg_client.send_message(cfg, chat_id=chat_id, text=answer)
    except (TelegramRuntimeError, TelegramRefused) as exc:
        # TelegramRefused is send_message's own outbound rate limit.
        # The T3 confirm token was already claimed (and deleted) above, and if
        # online_provider is set post_query() already billed Grok/Claude for
        # this answer. A failed send here loses that paid answer silently: the
        # token is gone, so a Telegram redelivery of this same update falls
        # back to an offline-only reply with no trace that a confirmation was
        # spent. Emit a durable audit record before propagating so the loss is
        # observable even though the send itself is not retried here (retrying
        # the query instead of the send would double-bill the provider).
        if online_provider is not None:
            audit_log(
                {
                    "event": "telegram_hybrid_answer_undelivered",
                    "channel": "telegram",
                    "chat_id": str(chat_id),
                    "chat_type": "private",
                    "update_id": update_id,
                    "provider": online_provider,
                    "query_hash": query_fingerprint(text, config_path=cfg._config_path),
                    "delivered_chunks": exc.details.get("delivered_chunks", 0),
                },
                config_path=cfg._config_path,
            )
        raise
    return {"query_response": result, "outbound": outbound, "answer": answer}


def handle_inbound_media(
    cfg: TelegramConfig,
    *,
    chat_id: int | str,
    chat_type: str,
    attachment: MediaAttachment,
    caption: object,
    update_id: int,
) -> dict[str, Any]:
    """T4: stage one explicitly confirmed private-chat attachment through fsconnect."""
    _check_inbound_gate(cfg, chat_id, update_id)
    confirmation = save_confirmation(caption)
    caption_text = caption if isinstance(caption, str) else ""
    audit_log(
        {
            "event": "telegram_media_inbound",
            "channel": "telegram",
            "chat_id": str(chat_id),
            "update_id": update_id,
            "kind": attachment.kind,
            "declared_size": attachment.declared_size,
            "caption_hash": query_fingerprint(caption_text, config_path=cfg._config_path) if caption_text else None,
            "caption_len": len(caption_text),
            "explicit_confirm": confirmation is not None,
        },
        config_path=cfg._config_path,
    )
    if confirmation is None:
        audit_log(
            {
                "event": "telegram_media_refused",
                "channel": "telegram",
                "chat_id": str(chat_id),
                "update_id": update_id,
                "kind": attachment.kind,
                "gate": "media_confirm",
            },
            config_path=cfg._config_path,
        )
        raise TelegramRefused(
            "media staging requires caption: /save --confirm <reason>",
            details={"gate": "media_confirm"},
        )
    staged = stage_attachment(
        cfg,
        chat_id=chat_id,
        chat_type=chat_type,
        update_id=update_id,
        attachment=attachment,
        confirmation=confirmation,
    )
    answer = "Attachment staged in the configured local fsconnect root."
    outbound = tg_client.send_message(cfg, chat_id=chat_id, text=answer)
    return {"media": staged, "outbound": outbound, "answer": answer}


def _message_from_update(update: dict[str, Any]) -> tuple[int | str, str, str] | None:
    """Return (chat_id, text, chat_type) for a new text message, else None.

    Edits (``edited_message``) are ignored: poll_once acks them so the stream
    advances, but they must not run T2/T3. An edit of an allowlisted private
    text would otherwise claim_hybrid_confirm and POST /query.
    """
    msg = update.get("message")
    if not isinstance(msg, dict):
        return None
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    text = msg.get("text")
    if chat_id is None or not isinstance(text, str) or not text.strip():
        return None
    # Missing/unknown type fails closed for T3 (not treated as private).
    raw_type = chat.get("type")
    chat_type = raw_type if isinstance(raw_type, str) else ""
    return chat_id, text.strip(), chat_type


def _media_from_update(
    update: dict[str, Any],
) -> tuple[int | str, str, MediaAttachment, object] | None:
    """Return an untrusted attachment descriptor for a new private/group message only."""
    msg = update.get("message")
    if not isinstance(msg, dict):
        return None
    chat = msg.get("chat")
    if not isinstance(chat, dict):
        return None
    chat_id = chat.get("id")
    chat_type = chat.get("type")
    if chat_id is None or not isinstance(chat_type, str):
        return None
    attachment = attachment_from_message(msg)
    if attachment is None:
        return None
    return chat_id, chat_type, attachment, msg.get("caption")


def poll_once(
    cfg: TelegramConfig,
    *,
    offset: int | None = None,
) -> tuple[int | None, list[dict[str, Any]]]:
    """Fetch one getUpdates batch and handle text messages. Returns (next_offset, results)."""
    if not cfg.enabled:
        raise TelegramRefused("telegram.enabled is false", details={"gate": "enabled"})
    if cfg.mode != "chat":
        raise TelegramRefused(
            "poll requires telegram.mode: chat",
            details={"gate": "mode", "mode": cfg.mode},
        )

    updates = tg_client.get_updates(cfg, offset=offset)
    next_offset = offset
    handled: list[dict[str, Any]] = []
    for upd in updates:
        if not isinstance(upd, dict):
            continue
        uid = upd.get("update_id")
        # One validity rule for every branch below. Bot API update ids are
        # non-negative ints, and bool is excluded because it is an int subclass
        # (update_id true would rewind the offset to 2). An id that fails is
        # treated as absent: never acked, never passed on. Acking a negative
        # id would hand save_offset a negative offset, which it refuses with
        # ValueError, crashing poll_forever into a redelivery loop (#1853).
        if isinstance(uid, bool) or not isinstance(uid, int) or uid < 0:
            uid = None
        parsed_text = _message_from_update(upd)
        parsed_media = _media_from_update(upd) if parsed_text is None else None
        if parsed_text is None and parsed_media is None:
            # Non-text updates (edits, stickers, …): ack so the stream advances.
            if uid is not None:
                next_offset = uid + 1
            continue
        try:
            if parsed_text is not None:
                chat_id, text, chat_type = parsed_text
                handled.append(
                    handle_inbound_text(
                        cfg,
                        chat_id=chat_id,
                        text=text,
                        update_id=uid,
                        chat_type=chat_type,
                    )
                )
            else:
                chat_id, chat_type, attachment, caption = parsed_media
                if uid is None:
                    raise TelegramRefused("Telegram update id is invalid", details={"gate": "update_id"})
                handled.append(
                    handle_inbound_media(
                        cfg,
                        chat_id=chat_id,
                        chat_type=chat_type,
                        attachment=attachment,
                        caption=caption,
                        update_id=uid,
                    )
                )
        except TelegramRefused as exc:
            # Allowlist/mode/input refusals are terminal, so ack them. A spent
            # rate-limit window is temporary: leave that update unacked and stop
            # the batch so poll_forever can back off before Telegram redelivers it.
            details = getattr(exc, "details", None) or {}
            retryable = details.get("gate") == "rate_limit"
            error = {
                "error": getattr(exc, "message", str(exc)),
                "code": getattr(exc, "code", "TELEGRAM_ERROR"),
                "chat_id": str(chat_id),
            }
            if retryable:
                error["retryable"] = True
                if details.get("retry_after") is not None:
                    error["retry_after"] = details["retry_after"]
            handled.append(error)
            if retryable:
                break
        except TelegramRuntimeError as exc:
            details = getattr(exc, "details", None) or {}
            if details.get("fatal") is True:
                # API key/endpoint failures affect the whole bridge, not one
                # message, so stop the bridge. The updates before this one
                # were fully handled, though, and raising would discard
                # next_offset with them: hand that progress to poll_forever
                # so the restart that follows does not replay them (a second
                # reply, a second paid /query, a re-armed /online grant).
                # The current update stays unacknowledged, and is retried
                # after the restart, unless part of its reply already reached
                # the chat. Then it is acknowledged too, for the same reason a
                # non-fatal partial send is (#1840): a replay would re-run
                # /query and resend the delivered prefix (#1873).
                acked = next_offset
                if details.get("delivered_chunks") and uid is not None:
                    acked = uid + 1
                if acked != offset:
                    exc.details["acked_offset"] = acked
                raise
            # Unknown legacy errors remain retryable; clients explicitly mark
            # permanent 4xx responses false. A send that failed after some
            # chunks were delivered is not retryable either: redelivery would
            # re-run /query (another local LLM pass, and an offline answer once
            # the /online grant is spent) and resend the delivered chunks.
            retryable = details.get("retryable") is not False and not details.get("delivered_chunks")
            error = {
                "error": getattr(exc, "message", str(exc)),
                "code": getattr(exc, "code", "TELEGRAM_ERROR"),
                "chat_id": str(chat_id),
                "retryable": retryable,
            }
            if details.get("retry_after") is not None:
                error["retry_after"] = details["retry_after"]
            handled.append(error)
            if retryable:
                # Leave this update unacknowledged and stop the batch so it and
                # every later update are redelivered after transient recovery.
                break
            # A permanent 4xx is a poison update. Acknowledge it below so one
            # rejected message cannot wedge every later update indefinitely.
        if uid is not None:
            next_offset = uid + 1
    return next_offset, handled


def _retry_delay(retry_after: object, floor: float) -> float:
    """Sleep before the next poll: ``floor``, raised to a valid ``retry_after``.

    ``retry_after`` is Telegram's 429 hint and is untrusted: only a
    non-negative int or float counts (``bool`` is excluded explicitly, since
    ``True`` is an ``int`` and would read as one second), and it is capped at
    ``_POLL_RETRY_SLEEP_CAP_SEC`` so a hostile or buggy value cannot stall
    the loop.
    """
    if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool) and retry_after >= 0:
        return max(floor, min(float(retry_after), _POLL_RETRY_SLEEP_CAP_SEC))
    return floor


def _persist_offset(
    cfg: TelegramConfig,
    new_offset: int,
    offset_path: Path | None,
    retry_sleep_sec: float,
) -> None:
    """Save the getUpdates offset, retrying until the write is durable."""
    while True:
        try:
            save_offset(new_offset, offset_path)
            return
        except OSError:
            # Do not poll again until the already-processed batch is
            # durable. Exiting here would let launchd KeepAlive replay
            # the same update and repeat its outbound side effects.
            audit_log(
                {
                    "event": "telegram_offset_persist_failed",
                    "channel": "telegram",
                    "gate": "offset_persistence",
                    "offset": new_offset,
                    "retryable": True,
                },
                config_path=cfg._config_path,
            )
            time.sleep(retry_sleep_sec)


def poll_forever(
    cfg: TelegramConfig,
    *,
    max_iterations: int | None = None,
    sleep_on_error_sec: float = 2.0,
    offset_path: Path | None = None,
) -> int:
    """Blocking long-poll loop. Returns number of batches processed.

    Loads/saves getUpdates offset from ``offset_path`` (default
    ``data/telegram/offset.json``). Only persists when the offset advances
    (respects no-ack-on-TelegramRuntimeError from poll_once). A fatal error
    in the middle of a batch still persists the updates handled before it,
    plus the failing update itself when part of its reply was delivered.

    ``max_iterations`` is for tests; production leaves it None.
    """
    if not cfg.enabled:
        raise TelegramRefused("telegram.enabled is false", details={"gate": "enabled"})
    if cfg.mode != "chat":
        raise TelegramRefused(
            "poll requires telegram.mode: chat",
            details={"gate": "mode", "mode": cfg.mode},
        )

    offset: int | None = load_offset(offset_path)
    batches = 0
    while max_iterations is None or batches < max_iterations:
        try:
            new_offset, handled = poll_once(cfg, offset=offset)
            if new_offset is not None and new_offset != offset:
                _persist_offset(cfg, new_offset, offset_path, sleep_on_error_sec)
                offset = new_offset
            retryable = [result for result in handled if result.get("retryable") is True]
            if retryable:
                delay = sleep_on_error_sec
                for result in retryable:
                    delay = _retry_delay(result.get("retry_after"), delay)
                time.sleep(delay)
            batches += 1
        except TelegramRuntimeError as exc:
            details = getattr(exc, "details", None) or {}
            # A fatal error raised from the middle of a batch carries the
            # offset of the updates handled before it (see poll_once). Make
            # that durable before leaving or retrying, for the same reason
            # the normal path above does.
            acked = details.get("acked_offset")
            if isinstance(acked, int) and not isinstance(acked, bool) and acked != offset:
                _persist_offset(cfg, acked, offset_path, sleep_on_error_sec)
                offset = acked
            if details.get("retryable") is False:
                raise
            time.sleep(_retry_delay(details.get("retry_after"), sleep_on_error_sec))
            batches += 1
    return batches
