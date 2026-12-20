"""Core sync service: handles new and edited messages from source channels."""
from __future__ import annotations

import asyncio
import copy
import difflib
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import structlog
from telethon import TelegramClient
from telethon.tl.types import Message

from telethon.helpers import add_surrogate, del_surrogate

from app.database import async_session_factory
from app.repositories.channel_repo import ChannelRepository
from app.repositories.message_repo import MessageRepository
from app.repositories.route_repo import RouteRepository
from app.services import ufa_fuel, kazan_routes
from app.services.forwarder import (
    send_fuel_card,
    CAPTION_LIMIT,
    TEXT_LIMIT,
    convert_entities,
    convert_reply_markup,
    send_album,
    send_message,
    source_link,
    with_source_signature,
)

log = structlog.get_logger(__name__)


def _remap_entities_after_edit(entities: list, before: str, after: str) -> list:
    """Recompute entity offsets/lengths after `before` (a UTF-16-code-unit
    string, i.e. already passed through telethon.helpers.add_surrogate) was
    rewritten into `after` by a text-replacement rule or footer stripping.
    Entities lying entirely inside a region the edit didn't touch are kept
    (with their offset shifted to match); an entity that overlaps an edited
    region at all is dropped rather than risk sending a corrupted/misaligned
    hyperlink. This lets a mid-text ad-phrase removal, or a trailing footer
    cut, coexist with preserving an untouched hyperlink elsewhere in the
    same post (e.g. a "Проложить маршрут" map link near the end) — the
    previous approach required the ENTIRE text to be byte-identical after
    every step, which silently dropped every entity as soon as any rule
    matched anywhere in the message."""
    if not entities:
        return entities
    if before == after:
        return entities
    opcodes = difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
    kept = []
    for e in entities:
        e0, e1 = e.offset, e.offset + e.length
        shift = None
        drop = False
        for tag, i1, i2, j1, j2 in opcodes:
            if tag == "equal":
                if i1 <= e0 and e1 <= i2:
                    shift = j1 - i1
                    break
                continue
            if i2 <= e0 or i1 >= e1:
                continue
            drop = True
            break
        if drop or shift is None:
            continue
        new_e = copy.copy(e)
        new_e.offset = e.offset + shift
        kept.append(new_e)
    return kept


async def _resolve_reply_to(
    msg_repo: "MessageRepository",
    source_channel_id: int,
    reply_source_msg_id: Optional[int],
    dest_channel_id: int,
) -> Optional[int]:
    """If the source message is a reply to another message that was already
    forwarded to this destination, return that copy's dest_message_id so the
    forwarded post can be threaded the same way in the destination channel."""
    if not reply_source_msg_id:
        return None
    copy = await msg_repo.find_copy_for_dest(source_channel_id, reply_source_msg_id, dest_channel_id)
    return copy.dest_message_id if copy else None


async def _is_banned(text: str, route_id: int) -> bool:
    """Check if message text contains any banned word for this route."""
    if not text:
        return False
    from app.repositories.banned_word_repo import BannedWordRepository
    async with async_session_factory() as session:
        repo = BannedWordRepository(session)
        words = await repo.get_for_check(route_id)
    text_lower = text.lower()
    return any(w in text_lower for w in words)


async def _passes_required_keywords(text: str, route_id: int) -> bool:
    """If the route has required keywords configured, the post must contain
    at least one of them (case-insensitive) to be forwarded. Routes with no
    required keywords are unaffected (always pass)."""
    from app.repositories.required_keyword_repo import RequiredKeywordRepository
    async with async_session_factory() as session:
        repo = RequiredKeywordRepository(session)
        words = await repo.get_for_check(route_id)
    if not words:
        return True
    text_lower = (text or "").lower()
    return any(w in text_lower for w in words)


import re as _re

_URL_RE = _re.compile(r'https?://\S+|t\.me/\S+|@\w{3,}')
# Matches per-post author signatures like "Кирилл · 6 мин назад" or
# "Азалия · только что" — a short name/label, a "·" separator, then a
# relative-time phrase. Generic enough to not need per-name rules.
_SIGNATURE_RE = _re.compile(
    r'^.{1,40}·.{0,20}(назад|только\s*что)\s*$', _re.IGNORECASE
)
# Matches a disclosure marker like "(Реклама)" — common on sponsored/ad
# paragraphs even when the ad's link is a hyperlink entity (no literal URL
# in plain text, so _URL_RE alone wouldn't catch it).
_AD_MARKER_RE = _re.compile(r'\(\s*реклама\s*\)', _re.IGNORECASE)
# A "____" divider line is commonly used to separate real content from an
# appended ad block. Treating it as a footer paragraph strips everything
# from the divider onward, which stays correct even if the ad text/link
# behind it changes or rotates later — no rule update needed.
_DIVIDER_RE = _re.compile(r'^_{3,}$')
# The "Где Бензин"/"Бензин <город>" channel family closes every real point
# with a hyperlinked "🗺 Проложить маршрут" line before any sponsor blurb.
# That blurb's copy rotates constantly (Алтын, Носок VPN, Drive, Яндекс
# Карты, ...) and — unlike a real ad — usually carries no literal URL, no
# "(Реклама)" tag and no divider, so it slips past every heuristic below.
# Cutting everything after the LAST such paragraph is a structural signal
# instead of a copy-matching one: it survives the ad text changing again
# next week, and is a no-op for any post that never mentions the phrase.
_MAP_LINK_RE = _re.compile(r'проложить\s+маршрут', _re.IGNORECASE)


def _paragraph_is_or_starts_with_divider(p: str) -> bool:
    """A source sometimes glues the divider and the ad text into one
    "\n\n"-delimited paragraph with only a single newline between them
    (divider\nad text), instead of giving the divider its own paragraph —
    checking just the first line catches that case too, so the whole
    paragraph (divider + whatever ad copy follows it) gets dropped."""
    stripped = p.strip()
    if _DIVIDER_RE.match(stripped):
        return True
    first_line = stripped.split("\n", 1)[0].strip()
    return bool(_DIVIDER_RE.match(first_line))


def _is_footer_paragraph(p: str) -> bool:
    if not p.strip():
        # An empty paragraph is what a footer looks like after a text
        # replacement rule has already emptied out its content — keep
        # stripping trailing blanks instead of leaving stray blank lines.
        return True
    return bool(
        _URL_RE.search(p) or _SIGNATURE_RE.search(p)
        or _AD_MARKER_RE.search(p) or _DIVIDER_RE.match(p.strip())
    )


def _last_index(chunks: List[str], pattern: "_re.Pattern") -> Optional[int]:
    """Index of the last chunk matching `pattern`, or None."""
    idx = None
    for i, chunk in enumerate(chunks):
        if pattern.search(chunk):
            idx = i
    return idx


def _is_hard_cut_marker(paragraph: str) -> bool:
    """A paragraph that marks a hard boundary before an appended sponsor
    block, regardless of what that block's text says: a "____" divider, or
    an outright blank paragraph.

    The blank-paragraph case matters because not every post in this channel
    family ends its real content with "🗺 Проложить маршрут" — the nightly
    "ночные завозы" forecast posts, for one, don't mention it at all, so
    _MAP_LINK_RE never fires for them. What they DO share with every other
    post type is that the source inserts one extra blank line before the ad
    block — a structural tell that survives the ad copy (and even the post
    layout) changing again, the same way the divider already does."""
    return _paragraph_is_or_starts_with_divider(paragraph) or not paragraph.strip()


def _strip_footer(text: str) -> str:
    """Remove trailing paragraph(s) that look like an ad signature (URL/@mention)
    or a per-post author signature (Name · N мин назад). A "____" divider
    line is treated as a hard marker: everything from it to the end of the
    post is dropped regardless of what the ad text itself says, since that
    wording is known to rotate between posts (a fixed find/replace rule
    would only catch one variant and miss the next)."""
    if not text:
        return text
    paragraphs = text.split("\n\n")
    if len(paragraphs) <= 1:
        # Try splitting by single newline as last resort
        lines = text.split("\n")
        map_link_idx = _last_index(lines, _MAP_LINK_RE)
        if map_link_idx is not None and map_link_idx < len(lines) - 1:
            lines = lines[: map_link_idx + 1]
        for i in range(len(lines) - 1, -1, -1):
            if _DIVIDER_RE.match(lines[i].strip()) or not lines[i].strip():
                lines = lines[:i]
                break
        while len(lines) > 1:
            last = lines[-1].strip()
            if not _is_footer_paragraph(last):
                break
            lines = lines[:-1]
            # A bare "(Реклама)" disclosure marker is always attached to the
            # ad's own text on the line right above it — drop that too, since
            # otherwise only the marker gets removed and the ad text stays.
            if _AD_MARKER_RE.fullmatch(last) and len(lines) > 1:
                lines = lines[:-1]
        return "\n".join(lines).rstrip()

    map_link_idx = _last_index(paragraphs, _MAP_LINK_RE)
    if map_link_idx is not None and map_link_idx < len(paragraphs) - 1:
        paragraphs = paragraphs[: map_link_idx + 1]

    for i in range(len(paragraphs) - 1, -1, -1):
        if _is_hard_cut_marker(paragraphs[i]):
            paragraphs = paragraphs[:i]
            break
    while len(paragraphs) > 1 and _is_footer_paragraph(paragraphs[-1].strip()):
        paragraphs = paragraphs[:-1]
    return "\n\n".join(paragraphs).rstrip()


_DASH_CHARS = "-‐‑‒–—―"


def _normalize_for_match(s: str) -> str:
    """Strip emoji variation selectors and normalize NBSP so minor copy-paste
    differences don't break exact-substring matching."""
    return s.replace("️", "").replace("\xa0", " ")


def _flexible_pattern(find_text: str) -> "_re.Pattern | None":
    """Build a regex that tolerates whitespace-run, dash-style and emoji
    variation-selector differences between the saved rule and the actual
    message text — matched directly against the UNMODIFIED message text
    (whitespace \\s already matches NBSP under Python's Unicode regex, and
    \\ufe0f? is allowed after every character), so a rule can be located and
    replaced without ever normalizing/mutating the surrounding text that
    isn't part of the match."""
    norm = _normalize_for_match(find_text).strip()
    if not norm:
        return None
    tokens = [t for t in _re.split(r"\s+", norm) if t]
    if not tokens:
        return None
    escaped_tokens = []
    for t in tokens:
        chars = []
        for ch in t:
            if ch in _DASH_CHARS:
                e = f"[{_re.escape(_DASH_CHARS)}]"
            else:
                e = _re.escape(ch)
            chars.append(e + r"️?")
        escaped_tokens.append("".join(chars))
    pattern_str = r"\s+".join(escaped_tokens)
    try:
        return _re.compile(pattern_str)
    except _re.error:
        return None


def _album_caption(messages: List[Message]) -> str:
    """Telegram attaches the caption to whichever message the sender captioned
    when building the album — not necessarily the lowest-id one. Scan all
    messages in the group and use the first non-empty text found."""
    for msg in messages:
        text = msg.message or getattr(msg, "text", None) or ""
        if text:
            return text
    return ""


async def _apply_replacements(
    text: str, route_id: int, entities: Optional[list] = None
) -> Tuple[str, list]:
    """Apply text replacement rules (global + route-specific) to message text.
    Matches directly against the ORIGINAL text (never a globally-normalized
    copy of it — _flexible_pattern itself tolerates whitespace/dash/emoji-
    variation-selector differences), so only the actually-matched span of
    text is ever touched. After each rule's edit, formatting/hyperlink
    entities are recomputed via _remap_entities_after_edit: entities inside
    an untouched region survive (shifted to match), only ones overlapping
    the edited span are dropped — so an ad-phrase replacement earlier in
    the post no longer silently kills an untouched hyperlink elsewhere
    (e.g. a "Проложить маршрут" map link) later in the same message."""
    if not text:
        return text, entities or []
    from app.repositories.text_replacement_repo import TextReplacementRepository
    async with async_session_factory() as session:
        repo = TextReplacementRepository(session)
        rules = await repo.get_for_apply(route_id)
    if not rules:
        return text, entities or []

    stext = add_surrogate(text)
    sentities = list(entities or [])
    for find_text, replace_with in rules:
        if not find_text:
            continue
        # find_text/replace_with come straight from the DB as normal Python
        # strings — most emoji used in these ad phrases (📩, 📌, etc.) are
        # astral characters that add_surrogate() turns into surrogate PAIRS
        # in `stext`, so they must be surrogate-encoded the same way before
        # comparing/substituting, or an exact match (and the regex fallback
        # built from the un-encoded text) would never fire.
        find_s = add_surrogate(find_text)
        replace_s = add_surrogate(replace_with) if replace_with else replace_with
        before = stext
        if find_s in stext:
            stext = stext.replace(find_s, replace_s)
        else:
            pattern = _flexible_pattern(find_s)
            if pattern is None:
                continue
            stext = pattern.sub(lambda m, r=replace_s: r, stext)
        if stext != before:
            sentities = _remap_entities_after_edit(sentities, before, stext)
    return del_surrogate(stext), sentities


def _channel_link(chat_id: int, msg_id: int) -> str:
    """Build t.me/c/... link for a channel message."""
    cid = abs(chat_id)
    if str(cid).startswith("100"):
        cid = int(str(cid)[3:])
    return f"https://t.me/c/{cid}/{msg_id}"


async def _send_notification(
    client: TelegramClient,
    source_title: str,
    source_id: int,
    source_msg_id: int,
    dest_title: str,
    dest_id: int,
    dest_msg_id: int,
) -> None:
    from app.config import settings
    chat_id = settings.NOTIFICATIONS_CHAT_ID
    if not chat_id:
        return
    src_link = _channel_link(source_id, source_msg_id)
    dst_link = _channel_link(dest_id, dest_msg_id)
    text = (
        f"**{source_title}** → **{dest_title}**\n"
        f"Пост №{source_msg_id} ([ссылка]({src_link}))\n"
        f"✅ Переслан: [ссылка]({dst_link})"
    )
    try:
        await client.send_message(chat_id, text, link_preview=False)
    except Exception as exc:
        log.warning("notification_failed", error=str(exc))


# In-memory buffer for media groups: {(source_channel_id, grouped_id): [Message, ...]}
_album_buffer: Dict[Tuple[int, str], List[Message]] = {}
_album_timers: Dict[Tuple[int, str], asyncio.TimerHandle] = {}

# Claims (source_channel_id, msg_id)/(source_channel_id, grouped_id) currently
# being processed, so the push listener and the poll loop can't both forward
# the same message/album when they observe it at nearly the same time.
_in_flight_messages: set = set()
_in_flight_albums: set = set()

# Redis key for error log
ERRORS_KEY = "sync:errors"
MAX_ERRORS = 100


async def _get_redis():
    """Lazy import to avoid circular dependencies."""
    from app.config import settings
    import redis.asyncio as aioredis
    return aioredis.from_url(settings.REDIS_URL, decode_responses=True)


async def _log_error(message: str) -> None:
    try:
        r = await _get_redis()
        await r.lpush(ERRORS_KEY, message)
        await r.ltrim(ERRORS_KEY, 0, MAX_ERRORS - 1)
        await r.aclose()
    except Exception:
        pass  # Redis failure must not break sync


async def handle_new_message(
    event,
    telethon_client: TelegramClient,
) -> None:
    """Entry point for new messages from monitored channels."""
    message: Message = event.message
    source_channel_id: int = event.chat_id

    grouped_id: Optional[str] = (
        str(message.grouped_id) if message.grouped_id else None
    )

    if grouped_id is not None:
        # Buffer album messages and process after 1s
        key = (source_channel_id, grouped_id)
        if key not in _album_buffer:
            _album_buffer[key] = []
        _album_buffer[key].append(message)

        # Cancel existing timer and reset
        if key in _album_timers:
            _album_timers[key].cancel()

        loop = asyncio.get_event_loop()
        handle = loop.call_later(
            1.0,
            lambda k=key, c=telethon_client: asyncio.ensure_future(
                _flush_album(k, c)
            ),
        )
        _album_timers[key] = handle
    else:
        await _process_single_message(message, source_channel_id, telethon_client)


async def _resolve_complete_album(
    client: TelegramClient,
    source_channel_id: int,
    grouped_id: str,
    messages: List[Message],
) -> List[Message]:
    """Push updates are unreliable and can drop or delay individual messages
    of an album — most dangerously the one carrying the caption. Re-fetch the
    messages around the buffered ids directly from Telegram (source of truth)
    and keep only the ones that actually belong to this grouped_id, so we
    never forward — and dedup-lock — an incomplete album."""
    ids = [m.id for m in messages]
    window = [i for i in range(min(ids) - 10, max(ids) + 11) if i > 0]
    try:
        fetched = await client.get_messages(source_channel_id, ids=window)
    except Exception as exc:
        log.warning("album_refetch_failed", group=grouped_id, error=str(exc))
        return messages
    complete = [
        m for m in fetched
        if m is not None and str(getattr(m, "grouped_id", None)) == grouped_id
    ]
    if len(complete) > len(messages):
        log.info(
            "album_refetch_recovered_messages",
            group=grouped_id, buffered=len(messages), complete=len(complete),
        )
    return complete or messages


async def _flush_album(
    key: Tuple[int, str],
    telethon_client: TelegramClient,
) -> None:
    """Send buffered album messages to all destinations."""
    messages = _album_buffer.pop(key, [])
    _album_timers.pop(key, None)

    if not messages:
        return

    source_channel_id, grouped_id = key
    claim_key = (source_channel_id, grouped_id)
    if claim_key in _in_flight_albums:
        log.info("duplicate_album_processing_skipped", src=source_channel_id, group=grouped_id)
        return
    _in_flight_albums.add(claim_key)
    if len(_in_flight_albums) > 2000:
        _in_flight_albums.clear()

    messages = await _resolve_complete_album(telethon_client, source_channel_id, grouped_id, messages)
    messages = sorted(messages, key=lambda m: m.id)

    log.info(
        "flushing_album",
        source=source_channel_id,
        group=grouped_id,
        count=len(messages),
    )

    async with async_session_factory() as session:
        try:
            channel_repo = ChannelRepository(session)
            route_repo = RouteRepository(session)
            msg_repo = MessageRepository(session)

            source = await channel_repo.get_source_by_telegram_id(source_channel_id)
            if source is None or not source.is_active:
                log.warning("album_source_not_found", source_channel_id=source_channel_id)
                return

            routes = await route_repo.list_routes_for_source(source.id)
            if not routes:
                log.warning("album_no_routes", source_id=source.id)
                return

            first_msg_id = messages[0].id

            active_routes = [
                r for r in routes
                if r.destination is not None and r.destination.is_active
            ]

            dests_to_forward = []
            for route in active_routes:
                existing = await msg_repo.find_copy_for_dest(
                    source_channel_id, first_msg_id, route.destination.telegram_id
                )
                if existing is None:
                    dests_to_forward.append(route)

            log.info("album_forwarding", source_id=source.id, dests=len(dests_to_forward))

            async def _forward_album_one(route):
                dest = route.destination
                if (source_channel_id, dest.telegram_id) == (ufa_fuel.SOURCE, ufa_fuel.DEST):
                    return
                caption = _album_caption(messages)
                if await _is_banned(caption, route.id):
                    log.info("album_banned", src=source_channel_id, group=grouped_id, dest=dest.telegram_id)
                    return
                if not await _passes_required_keywords(caption, route.id):
                    log.info("album_missing_required_keyword", src=source_channel_id, group=grouped_id, dest=dest.telegram_id)
                    return
                caption, _unused_entities = await _apply_replacements(caption, route.id)
                if getattr(route, "strip_footer", False):
                    caption = _strip_footer(caption)
                caption_entities = None
                if kazan_routes.is_route(source_channel_id, dest.telegram_id):
                    caption, links = kazan_routes.directions(caption, [])
                    caption_entities = convert_entities(links, len(add_surrogate(caption)))
                if getattr(dest, "sign_source", False):
                    caption, caption_entities = with_source_signature(
                        caption, caption_entities, source.title or str(source_channel_id),
                        source_link(source), CAPTION_LIMIT,
                    )
                reply_to = await _resolve_reply_to(
                    msg_repo, source_channel_id,
                    getattr(getattr(messages[0], "reply_to", None), "reply_to_msg_id", None),
                    dest.telegram_id,
                )
                dest_ids = await send_album(
                    telethon_client, messages, dest.telegram_id,
                    override_caption=caption,
                    reply_to_message_id=reply_to,
                    caption_entities=caption_entities,
                )
                if not dest_ids:
                    err = f"Album forward failed: src={source_channel_id} group={grouped_id} dest={dest.telegram_id}"
                    log.error("album_forward_failed", src=source_channel_id, group=grouped_id, dest=dest.telegram_id)
                    await _log_error(err)
                    return
                for orig_msg, dest_id in zip(messages, dest_ids):
                    await msg_repo.save(
                        source_channel_id=source_channel_id,
                        source_message_id=orig_msg.id,
                        dest_channel_id=dest.telegram_id,
                        dest_message_id=dest_id,
                        media_group_id=grouped_id,
                    )

            await asyncio.gather(*[_forward_album_one(r) for r in dests_to_forward])
            await session.commit()
        except Exception as exc:
            log.error("flush_album_error", error=str(exc))
            await session.rollback()
            await _log_error(f"flush_album_error: {exc}")


async def _process_single_message(
    message: Message,
    source_channel_id: int,
    telethon_client: TelegramClient,
) -> None:
    # The live push listener and the poll loop can both pick up the same new
    # message at nearly the same instant. Both would see "no copy exists yet"
    # in the DB dedup check since neither has committed, and both would send
    # — a duplicate post. Guard in-process: claim (source, msg_id) atomically
    # (no await between check and add, so no interleaving is possible) before
    # either coroutine touches the DB.
    claim_key = (source_channel_id, message.id)
    if claim_key in _in_flight_messages:
        log.info("duplicate_processing_skipped", src=source_channel_id, msg=message.id)
        return
    _in_flight_messages.add(claim_key)
    if len(_in_flight_messages) > 5000:
        _in_flight_messages.clear()  # safety net against unbounded growth

    async with async_session_factory() as session:
        try:
            channel_repo = ChannelRepository(session)
            route_repo = RouteRepository(session)
            msg_repo = MessageRepository(session)

            source = await channel_repo.get_source_by_telegram_id(source_channel_id)
            if source is None or not source.is_active:
                log.warning("source_not_found_or_inactive", source_channel_id=source_channel_id)
                return

            routes = await route_repo.list_routes_for_source(source.id)
            if not routes:
                log.warning("no_routes_for_source", source_id=source.id)
                return

            active_routes = [
                r for r in routes
                if r.destination is not None and r.destination.is_active
            ]
            log.info("processing_message", source_id=source.id, routes=len(active_routes))

            # Dedup check
            dests_to_forward = []
            for route in active_routes:
                existing = await msg_repo.find_copy_for_dest(
                    source_channel_id, message.id, route.destination.telegram_id
                )
                if existing is None:
                    dests_to_forward.append(route)

            if not dests_to_forward:
                return

            # Forward to all destinations in parallel
            async def _forward_one(route):
                dest = route.destination
                if getattr(route, "media_only", False) and getattr(message, "media", None) is None:
                    log.info("message_skipped_no_media", src=source_channel_id, msg=message.id, dest=dest.telegram_id)
                    return
                msg_text = message.message or message.text or ""
                fuel = (source_channel_id, dest.telegram_id) == (ufa_fuel.SOURCE, ufa_fuel.DEST)
                if fuel:
                    # Skip pre-switch posts even if caught by startup catch-up.
                    since = route.created_at.replace(tzinfo=timezone.utc) if not route.created_at.tzinfo else route.created_at
                    if not message.date or message.date < since:
                        return
                    card = ufa_fuel.clean_card(msg_text, message.entities)
                    if not card:
                        log.info("ufa_fuel_skipped", msg=message.id)
                        return
                    msg_text, kept_entities = card
                if await _is_banned(msg_text, route.id):
                    log.info("message_banned", src=source_channel_id, msg=message.id, dest=dest.telegram_id)
                    return
                if not await _passes_required_keywords(msg_text, route.id):
                    log.info("message_missing_required_keyword", src=source_channel_id, msg=message.id, dest=dest.telegram_id)
                    return
                if fuel:
                    dest_msg_id = await send_fuel_card(dest.telegram_id, msg_text, kept_entities)
                else:
                    raw_entities = list(getattr(message, "entities", None) or [])
                    msg_text, kept_entities = await _apply_replacements(msg_text, route.id, entities=raw_entities)
                    if getattr(route, "strip_footer", False):
                        before_strip = add_surrogate(msg_text)
                        stripped = _strip_footer(msg_text)
                        kept_entities = _remap_entities_after_edit(kept_entities, before_strip, add_surrogate(stripped))
                        msg_text = stripped
                    kaz_routes = kazan_routes.is_route(source_channel_id, dest.telegram_id)
                    if kaz_routes:
                        msg_text, kept_entities = kazan_routes.directions(msg_text, kept_entities)
                    entities = convert_entities(kept_entities, len(add_surrogate(msg_text))) if kept_entities else None
                    if getattr(dest, "sign_source", False):
                        limit = TEXT_LIMIT if getattr(message, "media", None) is None else CAPTION_LIMIT
                        msg_text, entities = with_source_signature(
                            msg_text, entities, source.title or str(source_channel_id),
                            source_link(source), limit,
                        )
                    reply_to = await _resolve_reply_to(
                        msg_repo, source_channel_id,
                        getattr(getattr(message, "reply_to", None), "reply_to_msg_id", None),
                        dest.telegram_id,
                    )
                    log.info("sending_message", src=source_channel_id, msg=message.id, dest=dest.telegram_id)
                    async def send_copy():
                        if (kaz_routes and any('mode=routes' in (getattr(e,'url',None) or '') for e in kept_entities)
                                and (message.media is None or getattr(message, 'web_preview', None))
                                and not reply_to):
                            return await send_fuel_card(dest.telegram_id, msg_text, kept_entities)
                        return await send_message(
                            telethon_client, message, dest.telegram_id, override_text=msg_text,
                            reply_to_message_id=reply_to, entities=entities,
                            reply_markup=convert_reply_markup(getattr(message, "reply_markup", None)),
                        )
                    if kaz_routes:
                        from app.services.kazan_live import LOCK, already_sent, combine_forward, remember_forward
                        original_card = msg_text
                        posted = message.date.timestamp() if message.date else time.time()
                        async with LOCK:
                            try:
                                async with asyncio.timeout(2):
                                    async with await _get_redis() as store:
                                        if await already_sent(store, msg_text, posted):
                                            log.info("kazan_driver_duplicate", msg=message.id)
                                            return
                                        if not reply_to and (message.media is None or getattr(message, "web_preview", None)):
                                            combined = await combine_forward(store, msg_text, kept_entities, posted)
                                            if combined:
                                                msg_text, kept_entities = combined
                            except Exception as exc:
                                log.warning("kazan_driver_lookup_failed", reason=type(exc).__name__)
                                if not reply_to and (message.media is None or getattr(message, "web_preview", None)):
                                    combined = await combine_forward(None, original_card, kept_entities, posted)
                                    if combined:
                                        msg_text, kept_entities = combined
                            dest_msg_id = await send_copy()
                            if dest_msg_id and '📍' in msg_text:
                                try:
                                    async with asyncio.timeout(2):
                                        async with await _get_redis() as store:
                                            await remember_forward(store,original_card,dest_msg_id,timestamp=posted)
                                except Exception as exc:
                                    log.warning("kazan_status_store_failed", reason=type(exc).__name__)
                    else:
                        dest_msg_id = await send_copy()
                if dest_msg_id is None:
                    err = f"Forward failed: src_channel={source_channel_id} src_msg={message.id} dest={dest.telegram_id}"
                    log.error("forward_failed", src=source_channel_id, msg=message.id, dest=dest.telegram_id)
                    await _log_error(err)
                    return
                log.info("message_sent", src=source_channel_id, msg=message.id, dest=dest.telegram_id, dest_msg=dest_msg_id)
                await msg_repo.save(
                    source_channel_id=source_channel_id,
                    source_message_id=message.id,
                    dest_channel_id=dest.telegram_id,
                    dest_message_id=dest_msg_id,
                )
                await _send_notification(
                    telethon_client,
                    source.title or str(source_channel_id),
                    source_channel_id,
                    message.id,
                    dest.title or str(dest.telegram_id),
                    dest.telegram_id,
                    dest_msg_id,
                )

            await asyncio.gather(*[_forward_one(r) for r in dests_to_forward])
            await session.commit()
        except Exception as exc:
            log.error("process_message_error", error=str(exc))
            await session.rollback()
            await _log_error(f"process_message_error: {exc}")


async def handle_edited_message(
    event,
    telethon_client: TelegramClient,
) -> None:
    """Edit all synced copies when a source message is edited."""
    message: Message = event.message
    source_channel_id: int = event.chat_id

    async with async_session_factory() as session:
        try:
            msg_repo = MessageRepository(session)
            copies = await msg_repo.find_copies(source_channel_id, message.id)
            if not copies:
                return

            text = message.message or ""
            entities = message.entities or []

            for copy in copies:
                try:
                    await asyncio.sleep(0.3)
                    if copy.dest_channel_id == ufa_fuel.DEST:
                        if source_channel_id == ufa_fuel.PREVIOUS:
                            continue
                        if source_channel_id == ufa_fuel.SOURCE:
                            card = ufa_fuel.clean_card(text, entities, editing=True)
                            if card:
                                await send_fuel_card(copy.dest_channel_id, *card, edit_id=copy.dest_message_id)
                            continue
                    if kazan_routes.is_route(source_channel_id, copy.dest_channel_id):
                        updated, links = kazan_routes.directions(text, entities)
                        if links is not entities:
                            from app.services.kazan_live import combine_forward
                            observed = getattr(message, "edit_date", None) or message.date
                            combined = await combine_forward(None, updated, links, observed.timestamp())
                            if combined:
                                updated, links = combined
                            await telethon_client.edit_message(
                                entity=copy.dest_channel_id, message=copy.dest_message_id,
                                text=updated, formatting_entities=links, link_preview=False,
                            )
                            continue
                    await telethon_client.edit_message(
                        entity=copy.dest_channel_id,
                        message=copy.dest_message_id,
                        text=text,
                        formatting_entities=entities if entities else None,
                    )
                except Exception as exc:
                    if "not modified" in str(exc).lower():
                        pass  # content unchanged, ignore
                    else:
                        err = f"Edit failed: dest={copy.dest_channel_id} msg={copy.dest_message_id}: {exc}"
                        log.warning("edit_copy_failed", error=str(exc))
                        await _log_error(err)

        except Exception as exc:
            log.error("handle_edit_error", error=str(exc))
            await _log_error(f"handle_edit_error: {exc}")


# {source_channel_id: last_processed_message_id}
_last_seen: Dict[int, int] = {}

# {source_channel_id: unix time we last saw a new post there}
_last_post_at: Dict[int, float] = {}

POLL_INTERVAL = 30  # seconds between cycles

# The cycle used to walk every source strictly one at a time with a 0.3s pause
# between them. Over ~342 channels that is 3-4 minutes of unavoidable latency
# per lap before a single flood-wait, which is where the reported "posts arrive
# 3-10 minutes late" came from — POLL_INTERVAL was never the bottleneck, the
# lap time was. Polling a handful at once cuts the lap to well under a minute.
#
# Tunable from Railway without a redeploy of this file's defaults.
#
# Going fully parallel — one request per source, all at once — is slower, not
# faster. Telegram answers a burst that size with FLOOD_WAIT, and Telethon only
# absorbs waits under its 60s threshold: anything longer raises, and _poll_batch
# skips that channel until the next lap. So the channels you most wanted news
# from are the ones that get dropped. These defaults sit high enough to clear a
# lap in well under a minute and low enough that flood waits stay occasional.
POLL_CONCURRENCY = int(os.environ.get("POLL_CONCURRENCY", "15"))
POLL_SPACING = float(os.environ.get("POLL_SPACING", "0.3"))

# A channel that has not posted in this long is checked every Nth cycle instead
# of every one. Most of the 342 sources are quiet most of the time; spending
# the whole lap on them is what delays the handful that are actually live.
HOT_AFTER_SECONDS = 3600
COLD_CYCLE_EVERY = 5


def reset_last_seen(telegram_ids: Optional[List[int]] = None) -> int:
    """Reset _last_seen for given channel IDs (or all if None) to 0.
    Next poll cycle will re-fetch recent messages; dedup prevents double-posting."""
    if telegram_ids is None:
        keys = list(_last_seen.keys())
    else:
        # Not filtered to ids already present. For the first minute after a
        # deploy the cursor map is still empty — _init_last_seen only fills it
        # once the userbot has the session lock — and filtering turned /resync
        # into a silent no-op that reported "Сброшено 0 каналов" while still
        # promising the next cycle would pick the posts up.
        keys = list(telegram_ids)
    for k in keys:
        _last_seen[k] = 0
        # /resync means "look at these now". Without this a channel that had
        # gone quiet would sit in the cold tier and not actually be re-read
        # until its next scheduled cycle.
        _last_post_at[k] = time.time()
    return len(keys)


# On boot, pick up this many of the most recent posts per channel. Kept at 1:
# with ~342 sources fanning out across their routes, every extra post here is
# another few hundred messages pushed into live channels the moment the
# service comes back. One is enough to prove delivery works and to bridge a
# short outage; anything missed beyond that is better replayed deliberately
# per channel with /resync <name>.
STARTUP_CATCHUP_COUNT = 1

# ...but only if that post is this fresh. The catch-up exists to bridge the
# minute or two a deploy takes; a post older than this was either forwarded
# long ago or belongs to a source that was primed without forwarding (see
# _poll_one), and pushing it now would be news from yesterday.
STARTUP_CATCHUP_MAX_AGE = timedelta(hours=1)


async def _init_last_seen(client: TelegramClient) -> None:
    """On startup, rewind each source channel's cursor so the next poll cycle
    picks up its last STARTUP_CATCHUP_COUNT posts, instead of only forwarding
    posts that appear after the bot starts. Dedup on send prevents repeats
    across restarts."""
    async with async_session_factory() as session:
        repo = ChannelRepository(session)
        sources = await repo.list_active_sources()

    log.info("init_last_seen_start", count=len(sources))
    # Priming hundreds of other sources can take several minutes. Use the
    # normal poller here too, serially, until the regular cycle takes over.
    fuel_active = any(s.telegram_id == ufa_fuel.SOURCE for s in sources)
    if fuel_active:
        _last_seen.setdefault(ufa_fuel.SOURCE, 0)
    next_fuel_check = 0.0
    for source in sources:
        if fuel_active and time.monotonic() >= next_fuel_check:
            await _poll_batch(client, [ufa_fuel.SOURCE])
            next_fuel_check = time.monotonic() + 90
        if source.telegram_id == ufa_fuel.SOURCE:
            continue
        try:
            try:
                msgs = await client.get_messages(source.telegram_id, limit=STARTUP_CATCHUP_COUNT)
            except ValueError:
                entity = await client.get_entity(source.telegram_id)
                msgs = await client.get_messages(entity, limit=STARTUP_CATCHUP_COUNT)
            if msgs:
                newest = max(msgs, key=lambda m: m.id)
                fresh = (
                    newest.date is not None
                    and datetime.now(timezone.utc) - newest.date < STARTUP_CATCHUP_MAX_AGE
                )
                if fresh:
                    _last_seen[source.telegram_id] = min(m.id for m in msgs) - 1
                else:
                    _last_seen[source.telegram_id] = newest.id
            await asyncio.sleep(0.1)
        except Exception:
            _last_seen[source.telegram_id] = 0
    log.info("init_last_seen_done", channels=len(_last_seen))


async def poll_sources(client: TelegramClient) -> None:
    """
    Periodically poll all active source channels for new messages.
    This is the primary delivery mechanism — push updates are unreliable
    for accounts subscribed to many channels.
    """
    await _init_last_seen(client)
    log.info("poll_loop_started", interval=POLL_INTERVAL, concurrency=POLL_CONCURRENCY)
    cycle = 0
    while True:
        await asyncio.sleep(POLL_INTERVAL)
        cycle += 1
        try:
            async with async_session_factory() as session:
                channel_repo = ChannelRepository(session)
                sources = await channel_repo.list_active_sources_with_routes()

            due = [s.telegram_id for s in sources if _is_due(s.telegram_id, cycle)]
            started = time.monotonic()
            await _poll_batch(client, due)
            log.info(
                "poll_cycle_done",
                cycle=cycle,
                polled=len(due),
                routed_sources=len(sources),
                seconds=round(time.monotonic() - started, 1),
            )
        except Exception as exc:
            log.error("poll_loop_error", error=str(exc))


def _is_due(telegram_id: int, cycle: int) -> bool:
    """Whether this channel gets polled on this cycle.

    Anything that has posted recently — and anything we have not heard from at
    all yet, so a fresh boot checks everything — goes every cycle. Long-quiet
    channels go every COLD_CYCLE_EVERY-th, offset by their id so they spread
    across cycles instead of all landing on the same one.
    """
    last_post = _last_post_at.get(telegram_id)
    if last_post is None or (time.time() - last_post) < HOT_AFTER_SECONDS:
        return True
    return (cycle + telegram_id) % COLD_CYCLE_EVERY == 0


async def _poll_batch(client: TelegramClient, telegram_ids: List[int]) -> None:
    """Poll these channels a few at a time instead of one after another."""
    semaphore = asyncio.Semaphore(POLL_CONCURRENCY)

    async def poll(telegram_id: int) -> None:
        async with semaphore:
            try:
                await _poll_one(client, telegram_id)
            except ValueError as exc:
                # Channel inaccessible (not joined, deleted, etc.) — log once, skip
                log.warning("poll_one_inaccessible", source=telegram_id, error=str(exc)[:120])
            except Exception as exc:
                log.warning("poll_one_error", source=telegram_id, error=str(exc)[:80])
            # Held inside the semaphore on purpose: this is what caps the
            # request rate at roughly POLL_CONCURRENCY / POLL_SPACING per
            # second rather than letting the batch go out as a burst.
            await asyncio.sleep(POLL_SPACING)

    await asyncio.gather(*(poll(tid) for tid in telegram_ids))


# Public sources can be polled without a subscription. In that case Telegram
# may not push edits. Recheck withdrawals in the same history request.
_ufa_withdrawals: set[int] = set()


async def _check_ufa_withdrawals(messages, last_id):
    _ufa_withdrawals.intersection_update(m.id for m in messages)
    for m in messages:
        if (last_id and m.id > last_id) or m.id in _ufa_withdrawals or not ufa_fuel.sold_out(getattr(m, "message", "")):
            continue
        async with async_session_factory() as session:
            target = await MessageRepository(session).find_copy_for_dest(ufa_fuel.SOURCE, m.id, ufa_fuel.DEST)
        if target:
            card = ufa_fuel.clean_card(m.message, m.entities, editing=True)
            if card:
                try:
                    await send_fuel_card(ufa_fuel.DEST, *card, edit_id=target.dest_message_id)
                    log.info("ufa_fuel_withdrawn", msg=m.id)
                except Exception as exc:
                    if "not modified" not in str(exc).lower():
                        log.warning("ufa_fuel_edit_failed", msg=m.id, reason=type(exc).__name__)
                        continue
        _ufa_withdrawals.add(m.id)


async def _poll_one(client: TelegramClient, source_channel_id: int) -> None:
    """Fetch recent messages from one source channel and process any new ones."""
    # A source added while the service runs (the join queue, /addquick, an
    # import) has no cursor yet, and min_id=0 would hand back its five latest
    # posts — however old — straight into the destination. Hundreds of sources
    # joining over a day would flood it with backlog. The first look only
    # records where the channel is; forwarding starts from the next post.
    # /resync sets the cursor to 0 explicitly, so it is not mistaken for this.
    first_sight = source_channel_id not in _last_seen
    last_id = _last_seen.get(source_channel_id, 0)

    fuel = source_channel_id == ufa_fuel.SOURCE
    window = {"limit": 20} if fuel else {"limit": 5, "min_id": last_id}
    try:
        messages = await client.get_messages(source_channel_id, **window)
    except ValueError:
        # Entity not in cache — try to force-resolve it, then retry once
        try:
            entity = await client.get_entity(source_channel_id)
            messages = await client.get_messages(entity, **window)
        except Exception:
            raise ValueError(f"Could not resolve channel {source_channel_id}")
    if fuel:
        await _check_ufa_withdrawals(messages, last_id)
        cutoff = datetime.now(timezone.utc) - STARTUP_CATCHUP_MAX_AGE
        messages = sorted((m for m in messages if m.id > last_id), key=lambda m: m.id)
        if last_id == 0 and messages and not first_sight:
            _last_seen[source_channel_id] = messages[-1].id
            messages = [m for m in messages if m.date and m.date >= cutoff]
        log.info("ufa_fuel_polled", cursor=last_id, fresh=len(messages))
    if first_sight:
        _last_seen[source_channel_id] = max((m.id for m in messages), default=0)
        log.info("poll_source_primed", source=source_channel_id, cursor=_last_seen[source_channel_id])
        return
    if not messages:
        return

    # min_id already filtered to posts we have not handled, so reaching here
    # means this channel is live — keep it in the every-cycle tier.
    _last_post_at[source_channel_id] = time.time()

    # Group by grouped_id (albums)
    singles: List[Message] = []
    albums: Dict[str, List[Message]] = {}

    for msg in messages:
        if msg.id > _last_seen.get(source_channel_id, 0):
            _last_seen[source_channel_id] = msg.id

        gid = str(msg.grouped_id) if getattr(msg, "grouped_id", None) else None
        if gid:
            albums.setdefault(gid, []).append(msg)
        else:
            singles.append(msg)

    for msg in singles:
        await _process_single_message(msg, source_channel_id, client)

    for gid, msgs in albums.items():
        await _process_album_poll(msgs, source_channel_id, gid, client)


async def _process_album_poll(
    messages: List[Message],
    source_channel_id: int,
    grouped_id: str,
    client: TelegramClient,
) -> None:
    """Process a polled album — same logic as _flush_album but without buffering."""
    claim_key = (source_channel_id, grouped_id)
    if claim_key in _in_flight_albums:
        log.info("duplicate_album_processing_skipped", src=source_channel_id, group=grouped_id)
        return
    _in_flight_albums.add(claim_key)
    if len(_in_flight_albums) > 2000:
        _in_flight_albums.clear()

    messages = sorted(messages, key=lambda m: m.id)
    async with async_session_factory() as session:
        try:
            channel_repo = ChannelRepository(session)
            route_repo = RouteRepository(session)
            msg_repo = MessageRepository(session)

            source = await channel_repo.get_source_by_telegram_id(source_channel_id)
            if source is None or not source.is_active:
                return

            routes = await route_repo.list_routes_for_source(source.id)
            active_routes = [r for r in routes if r.destination and r.destination.is_active]
            first_msg_id = messages[0].id

            dests_to_forward = []
            for route in active_routes:
                existing = await msg_repo.find_copy_for_dest(
                    source_channel_id, first_msg_id, route.destination.telegram_id
                )
                if existing is None:
                    dests_to_forward.append(route)

            if not dests_to_forward:
                return

            log.info("poll_album_forwarding", source=source_channel_id, group=grouped_id, dests=len(dests_to_forward))

            async def _fwd(route):
                dest = route.destination
                if (source_channel_id, dest.telegram_id) == (ufa_fuel.SOURCE, ufa_fuel.DEST):
                    return
                first_text = _album_caption(messages)
                if await _is_banned(first_text, route.id):
                    log.info("album_banned", src=source_channel_id, group=grouped_id, dest=dest.telegram_id)
                    return
                if not await _passes_required_keywords(first_text, route.id):
                    log.info("album_missing_required_keyword", src=source_channel_id, group=grouped_id, dest=dest.telegram_id)
                    return
                first_text, _unused_entities = await _apply_replacements(first_text, route.id)
                if getattr(route, "strip_footer", False):
                    first_text = _strip_footer(first_text)
                caption_entities = None
                if kazan_routes.is_route(source_channel_id, dest.telegram_id):
                    first_text, links = kazan_routes.directions(first_text, [])
                    caption_entities = convert_entities(links, len(add_surrogate(first_text)))
                if getattr(dest, "sign_source", False):
                    first_text, caption_entities = with_source_signature(
                        first_text, caption_entities, source.title or str(source_channel_id),
                        source_link(source), CAPTION_LIMIT,
                    )
                reply_to = await _resolve_reply_to(
                    msg_repo, source_channel_id,
                    getattr(getattr(messages[0], "reply_to", None), "reply_to_msg_id", None),
                    dest.telegram_id,
                )
                dest_ids = await send_album(
                    client, messages, dest.telegram_id, override_caption=first_text,
                    reply_to_message_id=reply_to, caption_entities=caption_entities,
                )
                if not dest_ids:
                    log.error("poll_album_failed", src=source_channel_id, dest=dest.telegram_id)
                    return
                for orig_msg, dest_id in zip(messages, dest_ids):
                    await msg_repo.save(
                        source_channel_id=source_channel_id,
                        source_message_id=orig_msg.id,
                        dest_channel_id=dest.telegram_id,
                        dest_message_id=dest_id,
                        media_group_id=grouped_id,
                    )
                log.info("poll_album_sent", src=source_channel_id, dest=dest.telegram_id, count=len(dest_ids))

            await asyncio.gather(*[_fwd(r) for r in dests_to_forward])
            await session.commit()
        except Exception as exc:
            log.error("poll_album_error", error=str(exc))
            await session.rollback()


async def get_last_errors(n: int = 10) -> List[str]:
    """Fetch last N errors from Redis."""
    try:
        r = await _get_redis()
        errors = await r.lrange(ERRORS_KEY, 0, n - 1)
        await r.aclose()
        return errors
    except Exception:
        return ["Redis unavailable"]
