"""One fixed destination, signed direct observations only. Never polls Telegram."""
import asyncio
import base64
import html
import hashlib
import json
import logging
import math
import re
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import parse_qs, urlsplit

from aiohttp import web
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from telethon.utils import get_peer_id

from app.services.kazan_routes import DEST, route_url, directions
CHANNEL = 'benzin_kzn'
KEY = Ed25519PublicKey.from_public_bytes(base64.b64decode('CwzQLlCf89UwUMPwaKdCD0MO9WmjIjtVsh7n8fTo2/0='))
LOCK = asyncio.Lock()
log = logging.getLogger(__name__)


# A separately authorized freshness notice can never be rendered as available.
REPORT = 'kazan-reported-v1'
EMPTY = 'kazan-empty-v1'
NOTICE = 'kazan-status-unconfirmed'
MSK = timezone(timedelta(hours=3))


# One-off editorial status cards. These are never availability claims.
BULLETINS = {
    'm7-784': ('М-7, 784-й км, 1', 'АИ-92', (55.83808459, 48.85037005)),
    'zalesnaya-2v': ('ул. Залесная, 2В', 'АИ-92, АИ-95, АИ-98', (55.84623501, 48.91591787)),
}


def bulletin(name):
    place, grades, coords = BULLETINS[name]
    link = route_url(place, coords)
    return (f'⛽ <b>Татнефть</b>\n📍 {place}\n\n'
            f'🟡 {grades} — наличие сейчас не подтверждено.\n'
            'Перед поездкой уточните наличие на АЗС.\n\n'
            f'🗺 <a href="{html.escape(link)}">Проложить маршрут</a>')


def validate(card, now):
    if not isinstance(card, dict) or type(card.get('ts')) is not int or abs(now-card['ts']) > 60:
        raise ValueError()
    if card.get('kind') in ('bulletin-preview','bulletin-send'):
        if (set(card) != {'kind','ts','station'} or card['station'] not in BULLETINS
                or datetime.fromtimestamp(now,MSK).date().isoformat() != '2026-12-20'):
            raise ValueError()
        return
    if card.get('kind') == 'check':
        return
    if card.get('kind') in ('route-preview','route-refresh'):
        if type(card.get('post')) is not int or card['post'] <= 0:
            raise ValueError()
        return
    if card.get('kind') not in ('kazan-petrol-v2', REPORT, EMPTY, NOTICE) or type(card.get('id')) is not int or card['id'] <= 0:
        raise ValueError()
    if not all(type(card[k]) in (int,float) and math.isfinite(card[k]) for k in ('lat','lon','at','until')):
        raise ValueError()
    if card['kind'] == NOTICE and (card['id'] != 24950538467629190361602899858
            or card['grades'] != ['92', '95'] or card['brand'] != 'Татнефть'
            or card['address'] != 'Чистопольская улица, 46А'
            or (card['lat'],card['lon']) != (55.81897287,49.12575781)
            or datetime.fromtimestamp(now,MSK).date().isoformat() != '2026-12-19'
            or now-card['at'] > 120):
        raise ValueError()
    if not (55.60 < card['lat'] < 55.94 and 48.82 < card['lon'] < 49.39):
        raise ValueError()
    if not 0 <= now-card['at'] <= 2700 or not now < card['until'] <= card['at']+2700:
        raise ValueError()
    for value in (card['brand'], card['address']):
        if not re.fullmatch(r'[а-яёА-ЯЁa-zA-Z0-9 №.,/()«»\-–]+', value) or not re.search('[а-яёa-z]',value,re.I):
            raise ValueError()
        if re.search(r'реклам|подпиш|скидк|акция|промокод|купить|https?|\.[a-zа-я]{2,}\b|\d{7}',value,re.I):
            raise ValueError()
    if not (2 <= len(card['brand']) <= 60 and 3 <= len(card['address']) <= 140 and re.search(r'\d',card['address'])):
        raise ValueError()
    if not isinstance(card['grades'],list) or not card['grades'] or len(set(card['grades']))!=len(card['grades']) or not set(card['grades']) <= {'92','95','98','100'}:
        raise ValueError()


def render(c, now):
    mins = int((now-c['at'])//60)
    age = f'{mins} мин назад' if mins else f"{max(0,int(now-c['at']))} сек назад"
    url = route_url(c['address'], (c['lat'], c['lon']))
    if c['kind'] == NOTICE:
        stamp = datetime.fromtimestamp(c['at'], MSK).strftime('%H:%M')
        return ('⛽ <b>Татнефть</b>\n📍 Чистопольская улица, 46А\n\n'
                f'🕒 На {stamp} свежего подтверждения наличия АИ-92 и АИ-95 нет. '
                'Вечерняя отметка уже устарела. Перед поездкой уточните наличие на АЗС.\n\n'
                f'🗺 <a href="{html.escape(url)}">Проложить маршрут</a>')
    qualifier = ' (по отметке)' if c['kind'] in (REPORT, EMPTY) else ''
    title, color = ('Нет в наличии', '🔴') if c['kind'] == EMPTY else ('В наличии', '🟢')
    return (f'⛽ <b>{title}</b>\n\n'
            f"{color} {', '.join(c['grades'])} — {html.escape(c['brand'])}{qualifier}\n"
            f"📍 {html.escape(c['address'])} · 🕒 {age}\n"
            f'🗺 <a href="{html.escape(url)}">Проложить маршрут</a>')


def address(s):
    s=re.sub(r'\b(ул|улица|проспект|пр-кт|пр-т|просп|шоссе|ш|пер|переулок|тракт|наб|набережная)\b','',s.casefold().replace('ё','е'))
    return re.sub(r'\W','',s)


def status_line(text):
    match=re.search(r'(?m)^([🟢🔴])\s*((?:АИ[- ]?)?\d{2,3}(?:\s*,\s*(?:АИ[- ]?)?\d{2,3})*)'
                    r'\s+[—–-][^\n]+\n📍️?\s*([^·🕒\n]+)',text,re.I)
    if not match:
        return None
    mark='out' if match[1]=='🔴' else 'in'
    header='Нет в наличии' if mark=='out' else 'В наличии'
    if not re.fullmatch('(?:⛽️?\\s*)?'+header,text.strip().splitlines()[0].strip(),re.I):
        return None
    return mark,match[3],re.findall(r'\b(?:92|95|98|100)\b',match[2])


def observed_at(text,posted):
    age=re.search(r'🕒️?\s*(\d+)\s*(мин|сек)\s+назад',text)
    return posted-int(age[1])*(60 if age[2]=='мин' else 1) if age else posted


def recent_grades(c, history, now, exact=None):
    # History is newest first. An intervening red card supersedes older green ones.
    current='out' if c['kind']==EMPTY else 'in'
    latest={}
    for m in history:
        posted=m.date.timestamp()
        if now-posted>2700:
            continue
        text=m.message or ''
        parsed=status_line(text)
        if not parsed:
            continue
        mark,place,grades=parsed
        same=address(place)==address(c['address'])
        for e in m.entities or []:
            try:
                x,y=map(float,parse_qs(urlsplit(getattr(e,'url','') or '').query)['pt'][0].split(',')[:2])
                same |= math.hypot((c['lat']-y)*111000,(c['lon']-x)*62500)<35
            except (KeyError,ValueError,IndexError):
                continue
        if same:
            for g in grades:
                event_time=(exact or {}).get((g,str(getattr(m,'id',''))),observed_at(text,posted))
                latest.setdefault(g,(mark,event_time))
    return {g for g,(mark,at) in latest.items() if mark==current or at>=c['at']}


def address_key(place,g):
    digest=hashlib.sha256(address(place).encode()).hexdigest()
    return f'kzn:recent:{digest}:{g}'


def previous(value):
    if isinstance(value,bytes):
        value=value.decode()
    if not value:
        return None,0
    if '|' not in str(value):
        return 'in',0
    mark,at,_=value.split('|',2)
    return mark,float(at)


async def already_sent(redis,text):
    parsed=status_line(text)
    if not parsed or "очеред" in text.casefold():
        return False
    mark,place,grades=parsed
    keys=[address_key(place,g) for g in grades]
    if not keys:return False
    observed=observed_at(text,time.time())
    return all(old==mark or at>=observed for old,at in map(previous,await redis.mget(keys)))


async def remember_forward(redis,text,post):
    parsed=status_line(text)
    if not parsed or not post or text.count('📍')!=1:
        return
    mark,place,grades=parsed
    at=observed_at(text,time.time())
    for grade in grades:
        await redis.set(address_key(place,grade),f"{mark}|{at}|{post}",ex=2701)


async def verify(client,bot):
    me=await bot.get_me()
    chat=await bot.get_chat('@'+CHANNEL)
    if chat.id!=DEST or chat.username!=CHANNEL or chat.type!='channel':
        raise PermissionError()
    member=await bot.get_chat_member(chat_id=DEST,user_id=me.id)
    if not getattr(member,'can_post_messages',False):
        raise PermissionError()
    peer=await client.get_input_entity('@'+CHANNEL)
    if get_peer_id(peer)!=DEST:
        raise PermissionError()
    return peer,me.username


async def refresh_route(client, bot, peer, message, request):
    """Only retarget the existing map pin of the latest text card. Never repost."""
    from app.services.forwarder import convert_entities
    if message.id != request['post'] or getattr(message, 'file', None) or getattr(message, 'reply_markup', None):
        return dict(state='not_eligible')
    before = message.message or ''
    original = message.entities or []
    text, entities = directions(before, original)
    old = [e for e in original if getattr(e,'url',None)]
    new = [e for e in entities if getattr(e,'url',None)]
    if text != before or len(old) != 1 or len(new) != 1 or 'mode=routes' not in new[0].url:
        return dict(state='not_card')
    link = new[0].url
    result = dict(post=message.id, route=link)
    if old[0].url == link:
        return dict(state='verified', **result)
    old_url = urlsplit(old[0].url)
    if (old_url.hostname != 'yandex.ru' or old_url.scheme != 'https'
            or 'pt' not in parse_qs(old_url.query)
            or parse_qs(old_url.query)['pt'] != parse_qs(urlsplit(link).query).get('pt')):
        return dict(state='pin_mismatch')
    if request['kind'] == 'route-preview':
        return dict(state='preview', **result)
    if request.get('route') != link:
        raise ValueError()
    await bot.edit_message_text(chat_id=DEST, message_id=message.id, text=before,
                                entities=convert_entities(entities, len(before.encode('utf-16-le'))//2),
                                parse_mode=None, disable_web_page_preview=True)
    check = await client.get_messages(peer, ids=message.id)
    if check and check.message == before and any(getattr(e,'url',None)==link for e in check.entities or []):
        log.info('kazan_route_updated dest=%s post=%s', DEST, message.id)
        return dict(state='verified', **result)
    return dict(state='check_again', post=message.id)


async def deliver(client,bot,redis,c):
    peer,username=await verify(client,bot)
    history=await client.get_messages(peer,limit=100)
    if not history or (len(history)>=100 and time.time()-history[-1].date.timestamp()<2700):
        raise ValueError('history incomplete')
    if c['kind']=='check':
        return dict(state='ready',channel=DEST,bot=username,can_post=True,latest=history[0].id)
    now=time.time()
    validate(c,now)
    if c['kind'] in ('bulletin-preview','bulletin-send'):
        name=c['station']
        place,_,coords=BULLETINS[name]
        link=route_url(place,coords)
        body=bulletin(name)
        for msg in history:
            if now-msg.date.timestamp()>4*3600:
                continue
            if (address(place) in address(msg.message or '') or
                    any(getattr(e,'url',None)==link for e in msg.entities or [])):
                return dict(state='duplicate',post=msg.id)
        if c['kind']=='bulletin-preview':
            return dict(state='preview',body=body)
        key=f'kzn:notice:{name}:20261220'
        if not await redis.set(key,'pending',nx=True,ex=86400):
            return dict(state='reserved')
        sent=await bot.send_message(chat_id=DEST,text=body,parse_mode='HTML',
                                    disable_web_page_preview=True)
        await redis.set(key,str(sent.message_id),ex=86400)
        log.info('kazan_notice_sent dest=%s post=%s',DEST,sent.message_id)
        check=await client.get_messages(peer,ids=sent.message_id)
        ok=bool(check and check.message==sent.text and
                [e.url for e in check.entities or [] if getattr(e,'url',None)]==[link])
        return dict(state='verified' if ok else 'sent',post=sent.message_id)
    if c['kind'] in ('route-preview','route-refresh'):
        return await refresh_route(client,bot,peer,history[0],c)
    if c['kind'] == NOTICE:
        key = f"kzn:notice:{c['id']}:20261219"
        for m in history:
            if now - m.date.timestamp() > 4*3600:
                continue
            if address(c['address']) in address(m.message or ''):
                return dict(state='duplicate', post=m.id)
        if not await redis.set(key,'pending',nx=True,ex=86400):
            return dict(state='reserved')
        sent = await bot.send_message(chat_id=DEST, text=render(c, now), parse_mode='HTML',
                                      disable_web_page_preview=True)
        await redis.set(key,str(sent.message_id),ex=86400)
        log.info('kazan_notice_sent dest=%s post=%s',DEST,sent.message_id)
        return dict(state='sent',post=sent.message_id)
    values=await redis.mget([address_key(c['address'],g) for g in c['grades']])
    exact={}
    for g,value in zip(c['grades'],values):
        _,at=previous(value)
        if at:
            mid=(value.decode() if isinstance(value,bytes) else value).split('|')[-1]
            exact[g,mid]=at
    found=recent_grades(c,history,now,exact)
    found.update(g for (g,_),at in exact.items() if at>=c['at'])
    mark='out' if c['kind']==EMPTY else 'in'
    keys={g:f"kzn:obs:v3:{c['id']}:{g}:{mark}:{c['at']}" for g in c['grades'] if g not in found}
    if not keys:
        return dict(state='duplicate')
    grades=[]
    for g,key in keys.items():
        if await redis.set(key,'pending',nx=True,ex=2701):
            grades.append(g)
    if not grades:
        return dict(state='duplicate')
    # A timeout may already have posted. Retain the reservation in that case.
    sent=await bot.send_message(chat_id=DEST,text=render(dict(c,grades=grades),now),
                                parse_mode='HTML',disable_web_page_preview=True)
    log.info('kazan_driver_sent dest=%s post=%s station=%s',DEST,sent.message_id,c['id'])
    for grade in grades:
        await redis.set(address_key(c['address'],grade),f"{mark}|{c['at']}|{sent.message_id}",ex=2701)
    if c['kind'] in (REPORT, EMPTY):
        # Keep the existing reservation even if the read-back is temporarily unavailable.
        verified = False
        try:
            check = await asyncio.wait_for(client.get_messages(peer, ids=sent.message_id), timeout=4)
            expected = route_url(c['address'], (c['lat'], c['lon']))
            verified = bool(check and check.message == sent.text and
                            [e.url for e in check.entities or [] if getattr(e,'url',None)] == [expected])
        except Exception as exc:
            log.warning('kazan_report_readback_error post=%s type=%s', sent.message_id, type(exc).__name__)
        log.info('kazan_report_receipt post=%s verified=%s',sent.message_id,verified)
        return dict(state='sent',post=sent.message_id,verified=verified)
    return dict(state='sent',post=sent.message_id)


def register(app,client,bot,redis):
    async def receive(request):
        raw=await request.read()
        try:
            KEY.verify(base64.b64decode(request.headers.get('X-Kazan-Signature',''),validate=True),raw)
        except (InvalidSignature,ValueError):
            raise web.HTTPForbidden() from None
        try:
            card=json.loads(raw)
            validate(card,time.time())
        except (KeyError,ValueError,TypeError,OverflowError):
            raise web.HTTPBadRequest() from None
        try:
            async with asyncio.timeout(25),LOCK:
                result=await deliver(client,bot,redis,card)
            return web.json_response(result,headers={'Cache-Control':'no-store'})
        except Exception as exc:
            log.warning('kazan_driver_delivery_error type=%s',type(exc).__name__)
            raise web.HTTPServiceUnavailable() from None
    app.router.add_post('/kazan/driver',receive)
