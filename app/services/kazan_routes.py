"""Build driving directions for Kazan petrol cards in the publishing process."""
from copy import copy
import csv
import re
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from telethon.helpers import add_surrogate
from telethon.tl.types import MessageEntityTextUrl

SOURCE = -1003971549560
DEST = -1004489362200
LABEL = 'Проложить маршрут'
_CARD = re.compile(
    r'(?m)^[ \t]*[🟢🟠🔴]️?[ \t]*(?:АИ[- ]?)?\d{2,3}[^\n—–]*?[ \t]+[—–-][ \t]+(?P<brand>[^\r\n]{2,80})\r?\n'
    r'[ \t]*📍️?[ \t]*(?P<addr>[^·🕒\r\n]{3,160})(?:[·🕒][^\n]*)?\r?$'
    r'(?:\n[ \t]*💬[^\n]*)?'
    r'(?:(?:\r?\n[ \t]*)+(?:🗺️?[ \t]*)?(?P<label>Проложить маршрут)[ \t]*\r?$)?', re.I)
_CITY = re.compile(r'^(?:г\.?\s*)?казань\b[\s,]*', re.I)


def is_route(src, dest):
    return (src, dest) == (SOURCE, DEST)


def key(value):
    value = _CITY.sub('', value.strip().casefold().replace('ё', 'е'))
    # Retain the house suffix, slash, corpus and street type.
    kinds = {'улица':'ул','ул':'ул','проспект':'пр','просп':'пр','пр-т':'пр','пр-кт':'пр',
             'шоссе':'ш','ш':'ш','переулок':'пер','пер':'пер','набережная':'наб','наб':'наб'}
    tokens = re.findall(r'пр-(?:к?т)\b|[а-яa-z0-9]+|[/\-]', value)
    return (tuple(kinds[x] for x in tokens if x in kinds),
            ''.join(x for x in tokens if x not in kinds and x not in ('д', 'дом')))


@lru_cache(maxsize=1)
def _points():
    # Local snapshot, © OpenStreetMap contributors, ODbL 1.0.
    # https://www.openstreetmap.org/copyright
    points = defaultdict(set)
    with Path(__file__).with_name('kazan_points.csv').open(encoding='utf-8') as f:
        for row in csv.DictReader(f):
            points[key(row['address'])].add((row['lat'], row['lon']))
    return points


def route_url(place, coords=None):
    point = coords
    if point is None:
        matches = _points().get(key(place), ())
        if len(matches) == 1:
            point = next(iter(matches))
    base = 'https://yandex.ru/maps/?mode=routes&rtt=auto&rtext=~'
    if point:
        lat, lon = point
        return f'{base}{lat}%2C{lon}&pt={lon}%2C{lat}&z=17'
    # Never select an arbitrary nearby petrol station for an unknown house.
    address = 'Казань, ' + _CITY.sub('', place.strip())
    return base + quote(address, safe='')


def directions(text, entities):
    """Update each route in place. Telegram offsets are measured in UTF-16 units."""
    if not text or not re.match(r'^\s*⛽️?\s+(?:В наличии|Нет в наличии)\b', text, re.I):
        return text, entities
    matches = list(_CARD.finditer(text))
    if not matches:
        return text, entities
    result = list(entities or [])
    for match in reversed(matches):
        place = match['addr'].strip()
        if not re.fullmatch(r'[\w .,/№()«»–—-]+',place) or not re.search(r'\d',place):
            continue
        if not re.search('[а-яё]',place,re.I):
            continue
        if match['label']:
            start = len(add_surrogate(text[:match.start('label')]))
            end = start + len(LABEL)
            result = [e for e in result if not (isinstance(e, MessageEntityTextUrl)
                      and e.offset < end and e.offset + e.length > start)]
        else:
            pos = match.end()
            prefix = '\n🗺 '
            extra = prefix + LABEL
            offset = len(add_surrogate(text[:pos]))
            start = offset + len(add_surrogate(prefix))
            text = text[:pos] + extra + text[pos:]
            shifted = []
            for old in result:
                item = copy(old)
                if old.offset >= offset:
                    item.offset += len(add_surrogate(extra))
                elif old.offset + old.length > offset:
                    item.length += len(add_surrogate(extra))
                shifted.append(item)
            result = shifted
        result.append(MessageEntityTextUrl(start, len(LABEL), route_url(place)))
    return text, sorted(result, key=lambda e:(e.offset, -e.length))
