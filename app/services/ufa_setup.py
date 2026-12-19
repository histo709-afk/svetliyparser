"""Warm the public source and atomically switch the single Ufa route once."""
import structlog
from telethon.utils import get_peer_id
from telethon.tl.types import MessageEntityTextUrl

from app.database import async_session_factory
from app.repositories.channel_repo import ChannelRepository
from app.repositories.route_repo import RouteRepository
from app.services.ufa_fuel import DEST, PREVIOUS, SOURCE, USERNAME, clean_card

log = structlog.get_logger(__name__)


async def setup_ufa(client, bot):
    entity = await client.get_entity(USERNAME)
    if get_peer_id(entity) != SOURCE or not entity.broadcast:
        raise ValueError("Unexpected Ufa source")
    # Use the same numeric lookup as the poller. Dry run, never send samples.
    recent = await client.get_messages(SOURCE, limit=10)
    samples = [card for m in recent if (card := clean_card(getattr(m, "message", "") or "", getattr(m, "entities", None)))]
    links = sum(isinstance(e, MessageEntityTextUrl) for _, items in samples for e in items)
    log.info("ufa_fuel_sample", src=SOURCE, total=len(recent), cards=len(samples), links=links,
             newest=recent[0].id if recent else None)
    if not samples or not links:
        raise ValueError("No matching Ufa cards with routes")
    member = await bot.get_chat_member(chat_id=DEST, user_id=bot.id)
    if not getattr(member, "can_post_messages", False):
        raise PermissionError("Ufa destination not writable")
    async with async_session_factory() as session, session.begin():
        channels, routes = ChannelRepository(session), RouteRepository(session)
        dest = await channels.get_destination_by_telegram_id(DEST)
        prev = await channels.get_source_by_telegram_id(PREVIOUS)
        src = await channels.get_source_by_telegram_id(SOURCE)
        if not dest or not dest.is_active or not prev:
            raise ValueError("Missing Ufa configuration")
        old = await routes.get_route(prev.id, dest.id)
        new = await routes.get_route(src.id, dest.id) if src else None
        # The new pair is the migration marker. Respect later manual stops.
        if old and old.is_active and not new:
            if src and (not src.is_active or await routes.get_deleted_route(src.id, dest.id)):
                raise ValueError("Inactive Ufa configuration")
            if not src:
                src = await channels.add_source(SOURCE, USERNAME, entity.title)
            new = await routes.add_route(src.id, dest.id)
            new.strip_footer = True
            old.is_active = False
        if not new:
            raise ValueError("Missing Ufa route")
        old_id, new_id = old.id if old else None, new.id
    async with async_session_factory() as session:
        routes = RouteRepository(session)
        current = await routes.get_route_by_id(new_id)
        prior = await routes.get_route_by_id(old_id) if old_id else None
        log.info("ufa_fuel_route", src=current.source.telegram_id, dest=current.destination.telegram_id,
                 active=current.is_active and current.source.is_active and not current.deleted_at,
                 previous_active=bool(prior and prior.is_active), can_post=True, since=current.created_at.isoformat())
