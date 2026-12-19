"""One Telegram-to-Telegram route. Never reuse this filter for other cities."""
import re
from urllib.parse import urlsplit

from telethon.helpers import add_surrogate, del_surrogate
from telethon.tl.types import MessageEntityBold, MessageEntityItalic, MessageEntityTextUrl

SOURCE = -1003912014495
USERNAME = "gdebenz_ufa"
PREVIOUS = -1004416480253
DEST = -1003787903398

_HEADER = re.compile(r'\s*⛽️?[ \t]+В наличии[ \t]*\r?\n', re.I)
_GRADE = r'(?:АИ[- ]?)?(?:80|92|95|98|100|101|102)'
_STATION = re.compile(
    rf'\s*🟢️?[ \t]+{_GRADE}(?:[ \t]*[,/][ \t]*{_GRADE})*[ \t]*[—–-][ \t]*'
    r'[\w«»" .&’\'()-]{1,90}\r?\n'
    r'📍️?[ \t]+[\w«»" .,/№’\'()–—-]{2,160}'
    r'(?:·[ \t]*🕒️?[ \t]*[\w :.,–-]{1,42})?\r?\n'
    r'(?:💬️?[ \t]*(?:очередь|лимит|без очереди|без лимита)[\w ,.:–—-]{0,80}\r?\n)?'
    r'🗺️?[ \t]*Проложить маршрут(?=[ \t]*(?:\r?\n|$))', re.I,
)
_PROMO = re.compile(r'(?:\w\.(?:ru|com|net|рф|me|org)\b|реклам|подпиш|розыгрыш|промокод|instagram|vpn\b)', re.I)


def clean_card(text, entities):
    """Keep the original contiguous card prefix so UTF-16 offsets cannot shift."""
    header = _HEADER.match(text)
    if not header:
        return None
    end = header.end()
    count = 0
    while station := _STATION.match(text, end):
        if _PROMO.search(station.group()):
            return None
        count += 1
        end = station.end()
    if not count:
        return None
    clean = text[:end]
    units = add_surrogate(clean)
    kept = []
    for item in entities or ():
        stop = item.offset + item.length
        if item.offset < 0 or item.length <= 0 or stop > len(units):
            continue
        if isinstance(item, (MessageEntityBold, MessageEntityItalic)):
            kept.append(item)
        elif isinstance(item, MessageEntityTextUrl):
            label = del_surrogate(units[item.offset:stop]).strip('🗺️ \t')
            if label.casefold() != 'проложить маршрут':
                continue
            try:
                url = urlsplit(item.url)
            except ValueError:
                continue
            if (url.scheme == 'https' and url.netloc.lower() in ('yandex.ru', 'yandex.com', 'www.yandex.ru')
                    and url.path.startswith('/maps/')):
                kept.append(item)
    return clean, kept
