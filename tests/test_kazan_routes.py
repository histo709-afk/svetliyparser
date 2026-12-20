from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from unittest import IsolatedAsyncioTestCase
from urllib.parse import parse_qs, urlsplit

from telethon.helpers import add_surrogate
from telethon.tl.types import MessageEntityBold, MessageEntityTextUrl
from app.services import kazan_routes as routes, kazan_live

LABEL = routes.LABEL
HEADER = "⛽️ В наличии\n\n"
BODY = "🟢 92, 95, 98 — Татнефть\n📍 проспект Ямашева, 105а/1 · 🕒 18 мин назад"
SECOND = "🟢 92, 95 — Татнефть\n📍 ул. Чистопольская, 46А\n💬 очередь 15–30 мин"
TEXT = HEADER + BODY + "\n🗺 " + LABEL
PIN = 'https://yandex.ru/maps/?ll=49.1565386%2C55.8243693&z=17&pt=49.1565386%2C55.8243693'


def dest(url):
    q = parse_qs(urlsplit(url).query)
    assert q['mode'] == ['routes'] and q['rtt'] == ['auto']
    return q['rtext'][0]


def initial():
    return MessageEntityTextUrl(len(add_surrogate(TEXT))-len(LABEL),len(LABEL),PIN)


def test_update_and_add():
    old = initial()
    bold = MessageEntityBold(0, 3)
    text, items = routes.directions(TEXT, [bold,old])
    assert text == TEXT and items[0] == bold and old.url == PIN
    assert dest(items[1].url) == '~55.8243693,49.1565386'
    assert routes.directions(text,items) == (text,items)
    for raw in [HEADER+BODY, TEXT]:
        text, links = routes.directions(raw+'\n\n'+SECOND,[])
        assert text.count(LABEL) == len(links) == 2
        assert [dest(e.url) for e in links] == ['~55.8243693,49.1565386','~55.8190075,49.1257904']
        for e in links:
            assert add_surrogate(text)[e.offset:e.offset+e.length] == LABEL


def test_address_and_scope():
    assert not routes.is_route(routes.SOURCE,-1003787903398)
    assert not routes.is_route(-1,routes.DEST)
    assert routes.directions("Новости\n"+SECOND,[]) == ("Новости\n"+SECOND,[])
    assert routes.directions(HEADER+BODY.replace('105а/1',''),[])[1] == []
    assert dest(routes.route_url('Казань, пр-т Ямашева, 105А/1')) == '~55.8243693,49.1565386'
    assert dest(routes.route_url('проспект Ямашева, 105А/77')) == '~Казань, проспект Ямашева, 105А/77'
    assert dest(routes.route_url('Чистопольская улица, 9Б')) != dest(routes.route_url('Чистопольская улица, 46А'))
    assert dest(routes.route_url('Ямашева, 1', (55.8,49.2))) == '~55.8,49.2'


class TestUpdate(IsolatedAsyncioTestCase):
    async def test_fix_existing(self):
        message = NS(message=TEXT, id=4286, entities=[initial()])
        bot, client = AsyncMock(), AsyncMock()
        req = dict(kind='route-preview',post=4286)
        async def send():
            return await kazan_live.refresh_route(client, bot, 'peer', message, req)
        result = await send()
        assert result['state']=='preview'
        req.update(kind='route-refresh', route=result['route'],post=4284)
        assert (await send())['state']=='not_eligible'
        req.update(post=4286)
        message.entities[0].url=PIN.replace('49.1565386','49.1')
        assert (await send())['state']=='pin_mismatch'
        bot.edit_message_text.assert_not_called()
        message.entities=[initial()]
        client.get_messages.return_value=NS(message=TEXT,entities=routes.directions(TEXT,[])[1])
        assert (await send())['state']=='verified'
        bot.edit_message_text.assert_awaited_once()
        assert bot.edit_message_text.call_args.kwargs['text']==TEXT
        bot.send_message.assert_not_called()

def test_no_petrol():
    raw=(HEADER+BODY).replace('В наличии','Нет в наличии').replace('🟢','🔴')
    updated,links=routes.directions(raw,[])
    assert '🔴 92, 95, 98' in updated
    assert len(links)==1 and dest(links[0].url)=='~55.8243693,49.1565386'
