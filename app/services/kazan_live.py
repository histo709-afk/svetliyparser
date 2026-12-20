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
STATION = 'kazan-station-v1'
GRADES = ('92','95','98','100')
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


# Queue estimates expire independently of fuel availability. Never use "N мин назад" as a wait.
QUEUE_TTL = 900
_WAIT = re.compile(
    r'(?:💬️?\s*)?(?:очеред[ьи]|ожидание)\s*(?:[:—]|-\s+)?\s*'
    r'(?:(нет)|(?:(до|от|около|более|[<>~])\s*)?([0-9]{1,3})'
    r'(?:\s*[-–—]\s*([0-9]{1,3}))?(\+?)\s*мин(?:ут[аыу]?)?\.?)', re.I)


def wait_value(line):
    if not isinstance(line,str):
        return None
    if line.strip().casefold() in ('без очереди','💬 без очереди'):
        return 'нет'
    match = _WAIT.fullmatch(line.strip())
    if not match:
        return None
    if match[1]:
        return 'нет'
    low = int(match[3])
    high = int(match[4]) if match[4] else None
    if high is not None and (high<=low or match[2] or match[5]):
        return None
    if low==0 and high is None:
        return 'нет' if not match[2] and not match[5] else None
    prefix = match[2].lower()+' ' if match[2] else ''
    span = f'–{high}' if high else ''
    return f'{prefix}{low}{span}{match[5]} мин'


def queue_line(value):
    return '💬 Очереди нет' if value=='нет' else '💬 Очередь '+value


def forward_wait(text):
    lines=[x for x in text.splitlines() if x.strip().startswith('💬')]
    return wait_value(lines[0]) if len(lines)==1 else None


def fresh_wait(item,now,ttl=QUEUE_TTL):
    if not isinstance(item,(tuple,list)) or len(item)!=2:
        return None
    at,value=item
    if type(at) not in (int,float) or not 0<=now-at<ttl:
        return None
    if not isinstance(value,str) or not value or wait_value('очередь '+value)!=value:
        return None
    return (at,value)


async def cached_wait(redis,brand,place,now):
    if not brand:
        return None
    values=await redis.mget([station_key(brand,place,'queue')])
    if not values or not values[0]:
        return None
    try:
        return fresh_wait(json.loads(values[0]),now)
    except (ValueError,TypeError):
        return None


async def save_wait(redis,brand,place,item,now):
    if not brand or not fresh_wait(item,now):
        return
    await redis.set(station_key(brand,place,'queue'),json.dumps(item),ex=QUEUE_TTL)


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
    if card.get('kind') not in ('kazan-petrol-v2', REPORT, EMPTY, STATION, NOTICE) or type(card.get('id')) is not int or card['id'] <= 0:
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


    if 'queue' in card and not fresh_wait(card['queue'],now,ttl=2700):
        raise ValueError()
    if card['kind'] == STATION:
        rows = card['observations']
        if not isinstance(rows,dict) or set(rows) != set(card['grades']):
            raise ValueError()
        for row in rows.values():
            if not isinstance(row,list) or len(row)!=2 or row[0] not in ('in','out'):
                raise ValueError()
            at=row[1]
            if type(at) not in (int,float) or not 0 <= now-at < 2700 or card['until']>at+2700:
                raise ValueError()
        if card['at'] != max(row[1] for row in rows.values()):
            raise ValueError()


def station_text(brand, place, rows, now):
    lines=['⛽ '+brand,'']
    for grade in sorted(rows,key=lambda g:(rows[g][0]=='out',int(g))):
        mark,at=rows[grade]
        if not 0<=now-at<2700:
            raise ValueError('expired observation')
        age=int(now-at)
        elapsed=f'{age//60} мин' if age>=60 else f'{age} сек'
        icon,state=('🟢','есть') if mark=='in' else ('🔴','нет')
        lines.append(f'{icon} АИ-{grade} — {state} · 🕒 {elapsed} назад')
    return '\n'.join(lines+['📍 '+place])


def render(c, now):
    mins = int((now-c['at'])//60)
    age = f'{mins} мин назад' if mins else f"{max(0,int(now-c['at']))} сек назад"
    url = route_url(c['address'], (c['lat'], c['lon']))
    wait=fresh_wait(c.get('queue'),now)
    extra='\n'+html.escape(queue_line(wait[1])) if wait else ''
    if c['kind'] == STATION:
        body=station_text(c['brand'],c['address'],c['observations'],now)
        return f'{html.escape(body)}{extra}\n🗺 <a href="{html.escape(url)}">Проложить маршрут</a>'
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
            f"📍 {html.escape(c['address'])} · 🕒 {age}{extra}\n"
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


def status_rows(text, posted):
    parsed=status_line(text)
    if parsed:
        mark,place,grades=parsed
        return place,{g:(mark,observed_at(text,posted)) for g in grades}
    lines=[x.strip() for x in text.splitlines() if x.strip()]
    if not lines or not lines[0].startswith('⛽') or text.count('📍')!=1:
        return None
    rows={}
    for line in lines[1:]:
        if line.startswith('📍'):
            return (line[1:].strip(),rows) if len(rows)>=2 else None
        match=re.fullmatch(r'(🟢|🔴) АИ-(92|95|98|100) — (есть|нет) · 🕒 \d{1,2} (мин|сек) назад',line)
        if not match or match[2] in rows or (match[1]=='🟢')!=(match[3]=='есть'):
            return None
        rows[match[2]]=('in' if match[1]=='🟢' else 'out',observed_at(line,posted))
    return None


def card_rows(c):
    if c['kind']==STATION:
        return c['observations']
    return {g:('out' if c['kind']==EMPTY else 'in',c['at']) for g in c['grades']}


def recent_grades(c, history, now, exact=None, *, superseded=None):
    current=card_rows(c)
    latest={}
    for m in history:
        posted=m.date.timestamp()
        if now-posted>2700:
            continue
        parsed=status_rows(m.message or '',posted)
        if not parsed:
            continue
        place,rows=parsed
        same=address(place)==address(c['address'])
        for e in m.entities or []:
            try:
                x,y=map(float,parse_qs(urlsplit(getattr(e,'url','') or '').query)['pt'][0].split(',')[:2])
                same |= math.hypot((c['lat']-y)*111000,(c['lon']-x)*62500)<35
            except (KeyError,ValueError,IndexError):
                continue
        if same:
            for g,(mark,observed) in rows.items():
                event_time=(exact or {}).get((g,str(getattr(m,'id',''))),observed)
                if now-event_time<2700:
                    latest.setdefault(g,(mark,event_time))
    if superseded is not None:
        superseded.update(g for g,(mark,at) in latest.items() if g in current and
                          mark!=current[g][0] and at>=current[g][1])
    return {g for g,(mark,at) in latest.items() if g in current and
            (mark==current[g][0] or at>=current[g][1])}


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


def station_key(brand,place,g):
    # Include the network and the street type to avoid combining neighbouring sites.
    from app.services.kazan_routes import key
    name=brand.removesuffix(' (по отметке)').strip().casefold()
    digest=hashlib.sha256(repr((name,key(place))).encode()).hexdigest()
    return f'kzn:station:v1:{digest}:{g}'


async def context_rows(redis,brand,place,now):
    values=await redis.mget([station_key(brand,place,g) for g in GRADES])
    result={}
    for g,v in zip(GRADES,values):
        mark,at=previous(v)
        if mark in ('in','out') and 0<=now-at<2700:
            result[g]=(mark,at)
    return result


async def remember_rows(redis,brand,place,rows,post):
    for grade,(mark,at) in rows.items():
        value=f"{mark}|{at}|{post}"
        await redis.set(address_key(place,grade),value,ex=2701)
        if brand:
            await redis.set(station_key(brand,place,grade),value,ex=2701)


async def already_sent(redis,text,posted=None):
    parsed=status_rows(text,posted or time.time())
    if not parsed:
        return False
    place,rows=parsed
    if '💬' in text and rows:
        value=forward_wait(text)
        if not value:
            return False
        prior=await cached_wait(redis,legacy_brand(text),place.strip(),time.time())
        if not prior or (prior[1]!=value and prior[0]<max(at for _,at in rows.values())):
            return False
    keys=[address_key(place,g) for g in rows]
    if not keys:return False
    old=await redis.mget(keys)
    return all(prior==mark or when>=at for (mark,at),(prior,when) in zip(rows.values(),map(previous,old)))


def legacy_brand(text):
    if re.search(r'(?m)^[🟢🔴] АИ-(92|95|98|100) — (есть|нет) · 🕒',text):
        return text.strip().splitlines()[0].lstrip('⛽️ ').strip()
    match=re.search(r'(?m)^[🟢🔴][^\n]*?\s+[—–-]\s+([^\n]+)\n📍',text)
    return match[1].strip() if match else ''


async def remember_forward(redis,text,post,*,timestamp=None):
    parsed=status_rows(text,timestamp or time.time())
    if not parsed or not post or text.count('📍')!=1:
        return
    place,rows=parsed
    brand=legacy_brand(text)
    prior=await context_rows(redis,brand,place,time.time())
    updates={g:row for g,row in rows.items() if g not in prior or prior[g][1]<row[1]}
    await remember_rows(redis,brand,place,updates,post)
    value=forward_wait(text)
    if brand and value and rows:
        at=max(at for _,at in rows.values())
        old=await cached_wait(redis,brand,place.strip(),time.time())
        if not old or old[0]<at:
            await save_wait(redis,brand,place.strip(),(at,value),time.time())


async def combine_forward(redis,text,entities,posted):
    """Enrich only plain single-station cards, preserving the original route and queue."""
    from telethon.helpers import add_surrogate
    from telethon.tl.types import MessageEntityTextUrl
    now=time.time()
    parsed=status_rows(text,posted)
    brand=legacy_brand(text)
    links=[e.url for e in entities if getattr(e,'url',None)]
    if not parsed or not brand or text.count('📍')!=1 or len(links)!=1 or not links[0].startswith('https://yandex.ru/maps/?mode=routes&'):
        return None
    lines=[x.strip() for x in text.splitlines() if x.strip()]
    if len(lines) not in (4,5) or lines[-1].replace('️','')!='🗺 Проложить маршрут' or not lines[2].startswith('📍'):
        return None
    if len(lines)==5 and not lines[3].startswith('💬'):
        return None
    place,rows=parsed
    place=place.strip()
    if not rows or any(not 0<=now-at<2700 for mark,at in rows.values()):
        return None
    known=await context_rows(redis,brand,place,now)
    queued=await cached_wait(redis,brand,place,now)
    value=forward_wait(text)
    line=lines[3] if len(lines)==5 else ''
    if value:
        if queued and queued[0]>max(at for _,at in rows.values()):
            line=queue_line(queued[1])
        elif now-max(at for _,at in rows.values())>=QUEUE_TTL:
            line=''
        elif not re.match(r'^💬️?\s*очеред[ьи]',line,re.I):
            line=queue_line(value)
    elif not line and queued:
        line=queue_line(queued[1])
    if not (known.keys()-rows.keys()):
        if line==(lines[3] if len(lines)==5 else ''):
            return None
        body='\n'.join([lines[0],'',lines[1],lines[2]]+([line] if line else []))+'\n🗺 '
        label='Проложить маршрут'
        return body+label,[MessageEntityTextUrl(len(add_surrogate(body)),len(label),links[0])]
    for g,value in rows.items():
        if g not in known or value[1]>known[g][1]:
            known[g]=value
    body=station_text(brand,place,known,now)
    if line:
        body+='\n'+line
    body+='\n🗺 '
    label='Проложить маршрут'
    return body+label,[MessageEntityTextUrl(len(add_surrogate(body)),len(label),links[0])]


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
    incoming=card_rows(c)
    values=await redis.mget([address_key(c['address'],g) for g in incoming])
    exact={}
    for g,value in zip(incoming,values):
        _,at=previous(value)
        if at:
            mid=(value.decode() if isinstance(value,bytes) else value).split('|')[-1]
            exact[g,mid]=at
    known=await context_rows(redis,c['brand'],c['address'],now)
    superseded=set()
    found=recent_grades(c,history,now,exact,superseded=superseded)
    old_wait=await cached_wait(redis,c['brand'],c['address'],now)
    new_wait=fresh_wait(c.get('queue'),now)
    if old_wait and (not new_wait or old_wait[0]>=new_wait[0]):
        new_wait=old_wait
    reserved={}
    for g,(mark,at) in incoming.items():
        if g in superseded or any(grade==g and prior>=at for (grade,_),prior in exact.items()):
            continue
        prior=known.get(g)
        if prior and prior[1]>=at:
            continue
        if g in found or (prior and prior[0]==mark):
            if prior or c['kind']==STATION:
                known[g]=(mark,at)
            continue
        key=f"kzn:obs:v3:{c['id']}:{g}:{mark}:{at}"
        if await redis.set(key,'pending',nx=True,ex=2701):
            reserved[g]=(mark,at)
    if not reserved and known and new_wait and new_wait!=old_wait and not superseded:
        # A change in waiting time may arrive without a change of fuel grade.
        if old_wait and old_wait[1]==new_wait[1]:
            await save_wait(redis,c['brand'],c['address'],new_wait,now)
        elif await redis.set(f"kzn:wait:v1:{c['id']}:{new_wait[0]}",'pending',nx=True,ex=QUEUE_TTL):
            reserved.update(known)
    if not reserved:
        return dict(state='duplicate')
    rows={**known,**reserved}
    if len(rows)>1:
        outgoing=dict(c,kind=STATION,grades=list(rows),observations=rows)
    else:
        mark,at=next(iter(reserved.values()))
        kind=EMPTY if mark=='out' else (REPORT if c['kind']==STATION else c['kind'])
        outgoing=dict(c,kind=kind,at=at,grades=list(reserved))
    outgoing['queue']=new_wait
    # A timeout may already have posted. Retain the reservation in that case.
    sent=await bot.send_message(chat_id=DEST,text=render(outgoing,now),
                                parse_mode='HTML',disable_web_page_preview=True)
    log.info('kazan_driver_sent dest=%s post=%s station=%s combined=%s',DEST,sent.message_id,c['id'],len(rows)>1)
    await remember_rows(redis,c['brand'],c['address'],rows,sent.message_id)
    if new_wait:
        await save_wait(redis,c['brand'],c['address'],new_wait,now)
        log.info('kazan_queue_sent post=%s',sent.message_id)
    if c['kind'] in (REPORT, EMPTY, STATION) or len(rows)>1 or new_wait:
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
