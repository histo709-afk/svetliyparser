import base64
import json
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from unittest import IsolatedAsyncioTestCase
from datetime import datetime, timezone
from aiohttp import web
from aiohttp.test_utils import TestClient,TestServer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from telethon.tl.types import InputPeerChannel
from app.services import kazan_live as k


class TestDriver(IsolatedAsyncioTestCase):
    async def test_send(self):
        now=int(time.time())
        c=dict(kind='kazan-petrol-v2',ts=now,id=33,at=now-60,until=now+2500,lat=55.784,lon=49.12,
               brand='Татнефть',address='улица Азина, 101А',grades=['92','95'])
        bot=NS(get_me=AsyncMock(return_value=NS(id=10,username='test')),
               get_chat=AsyncMock(return_value=NS(id=k.DEST,username=k.CHANNEL,type='channel')),
               get_chat_member=AsyncMock(return_value=NS(can_post_messages=True)),
               send_message=AsyncMock(return_value=NS(message_id=55)))
        msg=NS(message='В наличии\n🟢 92 — Татнефть\n📍 Азина, 101А · 🕒 5 мин назад',date=datetime.now(timezone.utc),entities=[],id=33)
        client=NS(get_input_entity=AsyncMock(return_value=InputPeerChannel(4489362200,42)),
                  get_messages=AsyncMock(return_value=[msg]))
        cache={}
        async def set_key(key,value,nx=False,ex=None):
            if nx and key in cache:return False
            cache[key]=value
            return True
        async def mget(keys):return [cache.get(key) for key in keys]
        store=NS(set=set_key,mget=mget)
        app=web.Application(client_max_size=2048)
        k.register(app,client,bot,store)
        private=Ed25519PrivateKey.generate()
        with patch.object(k,'KEY',private.public_key()):
            async with TestClient(TestServer(app)) as api:
                async def post(card,signed=True):
                    raw=json.dumps(card).encode()
                    headers={'X-Kazan-Signature':base64.b64encode(private.sign(raw)).decode()} if signed else {}
                    return await api.post('/kazan/driver',data=raw,headers=headers)
                self.assertEqual((await post(c,False)).status,403)
                for bad in [dict(at=now-3000),dict(kind='driver'),dict(kind='parser'),dict(address=''),dict(grades=['ДТ']),dict(lat=56),dict(brand='подпишись')]:
                    self.assertEqual((await post(dict(c,**bad))).status,400)
                self.assertEqual((await (await post(dict(ts=now,kind='check'))).json())['state'],'ready')
                bot.get_chat_member.return_value.can_post_messages=False
                self.assertEqual((await post(c)).status,503)
                bot.send_message.assert_not_called()
                bot.get_chat_member.return_value.can_post_messages=True
                self.assertEqual((await (await post(c)).json())['state'],'sent')
                self.assertEqual((await (await post(c)).json())['state'],'duplicate')
                bot.send_message.assert_awaited_once()
                args=bot.send_message.call_args.kwargs
                self.assertEqual(args['chat_id'],k.DEST)
                self.assertIn('🟢 АИ-95 — есть',args['text'])
                self.assertIn('https://yandex.ru/maps/',args['text'])
                self.assertTrue(args['disable_web_page_preview'])
                self.assertTrue(args['text'].endswith('>Проложить маршрут</a>'))
                self.assertEqual(args['text'].count('href='),1)
                self.assertEqual(args['text'].count('https://'),1)
                self.assertTrue(await k.already_sent(store,msg.message.replace('92','95')))
                self.assertTrue(await k.already_sent(store,msg.message.replace('92','95').replace('Азина','ул. Азина')))

                note=dict(c,kind=k.NOTICE,id=24950538467629190361602899858,lat=55.81897287,
                          lon=49.12575781,address='Чистопольская улица, 46А')
                date=datetime(2026,12,19,22,32,tzinfo=k.MSK).timestamp()
                note.update(ts=int(date),at=date-10,until=date+90)
                with patch.object(k.time,'time',return_value=date):
                    for bad in [dict(at=date-121),dict(grades=['95']),dict(id=123),dict(address='Азина, 101А')]:
                        self.assertEqual((await post(dict(note,**bad))).status,400)
                    self.assertEqual((await post(note,False)).status,403)
                    self.assertEqual((await (await post(note)).json())['state'],'sent')
                    self.assertEqual((await (await post(note)).json())['state'],'reserved')
                    self.assertEqual(bot.send_message.await_count,2)
                    text=bot.send_message.call_args.kwargs['text']
                    self.assertIn('свежего подтверждения',text)
                    self.assertNotIn('В наличии',text)
                    self.assertEqual(text.count('https://'),1)
                    msg.date=datetime.fromtimestamp(date,k.MSK)
                    msg.message=text
                    self.assertEqual((await (await post(note)).json())['state'],'duplicate')

    async def test_dec20_bulletins(self):
        day=int(datetime(2026,12,20,12,tzinfo=k.MSK).timestamp())
        for station in k.BULLETINS:
            c=dict(kind='bulletin-send',station=station,ts=day)
            k.validate(c,day)
            for bad in [dict(c,text='x'),dict(c,station='other'),dict(c,ts=day-100)]:
                with self.assertRaises(ValueError):k.validate(bad,day)
            with self.assertRaises(ValueError):k.validate(dict(c,ts=day+86400),day+86400)
            body=k.bulletin(station)
            self.assertIn('наличие сейчас не подтверждено',body)
            self.assertNotIn('В наличии',body)
            self.assertNotIn('назад',body)
            self.assertEqual(body.count('https://'),1)
            self.assertIn('https://yandex.ru/maps/?mode=routes',body)

    async def test_reported_petrol(self):
        now=int(time.time())
        c=dict(kind=k.REPORT,ts=now,id=33,at=now-60,until=now+2500,lat=55.784,lon=49.12,
               brand='Татнефть',address='улица Азина, 101А',grades=['95'])
        k.validate(c,now)
        text=k.render(c,now)
        self.assertIn('🟢 АИ-95 — есть',text)
        self.assertIn('⚪ АИ-92 — наличие неизвестно',text)
        self.assertEqual(text.count('https://'),1)
        self.assertNotIn('по отметке',k.render(dict(c,kind='kazan-petrol-v2'),now))
        with self.assertRaises(ValueError):
            k.validate(dict(c,at=now-2701),now)
        url=k.route_url(c['address'],(c['lat'],c['lon']))
        client=NS(get_messages=AsyncMock(side_effect=[
            [NS(message='',entities=[],date=datetime.now(timezone.utc))],
            NS(message=text,entities=[NS(url=url)])]))
        ack=NS(text=text,message_id=123)
        bot=NS(send_message=AsyncMock(return_value=ack))
        redis=NS(set=AsyncMock(return_value=True),mget=AsyncMock(return_value=[None]))
        with patch.object(k,'verify',AsyncMock(return_value=(object(),'test'))):
            result=await k.deliver(client,bot,redis,c)
        self.assertEqual(result,dict(state='sent',post=123,verified=True))
        self.assertEqual(bot.send_message.call_args.kwargs['chat_id'],k.DEST)

    async def test_stock_transitions(self):
        now=int(time.time())
        c=dict(kind=k.EMPTY,ts=now,id=33,at=now-20,until=now+2400,lat=55.784,lon=49.12,
               brand='Татнефть',address='улица Азина, 101А',grades=['95'])
        k.validate(c,now)
        text=k.render(c,now)
        self.assertIn('⚪ АИ-92 — наличие неизвестно',text)
        self.assertIn('🔴 АИ-95 — нет',text)
        self.assertEqual(text.count('https://'),1)
        def msg(mark,at):
            title='Нет в наличии' if mark=='🔴' else 'В наличии'
            return NS(message=f'⛽ {title}\n\n{mark} 95 — Татнефть\n📍 ул. Азина, 101А',
                      date=datetime.fromtimestamp(at,timezone.utc),entities=[])
        green,red=msg('🟢',now-200),msg('🔴',now-100)
        self.assertEqual(k.recent_grades(c,[green],now),set())
        self.assertEqual(k.recent_grades(c,[red,green],now),{'95'})
        restored=dict(c,kind=k.REPORT)
        self.assertEqual(k.recent_grades(restored,[red,green],now),set())
        self.assertEqual(k.recent_grades(dict(restored,at=now-150),[red,green],now),{'95'})
        store=NS(mget=AsyncMock(return_value=[f'out|{now-100}|42'.encode()]))
        self.assertTrue(await k.already_sent(store,red.message))
        self.assertFalse(await k.already_sent(store,green.message))
        self.assertIsNone(k.status_line('Нет данных\n🔴 95 — Татнефть\n📍 ул. Азина, 101А'))
        values={}
        async def set_key(key,value,ex):values[key]=value
        async def mget(keys):return [values.get(key) for key in keys]
        store=NS(set=set_key,mget=mget)
        await k.remember_forward(store,green.message,100)
        self.assertTrue(await k.already_sent(store,green.message))
        await k.remember_forward(store,red.message,101)
        self.assertFalse(await k.already_sent(store,green.message))
        self.assertTrue(await k.already_sent(store,red.message))

    async def test_one_station_mixed(self):
        now=int(time.time())
        c=dict(kind=k.STATION,ts=now,id=33,at=now-80,until=now+2440,lat=55.784,lon=49.12,
               brand='Татнефть',address='улица Азина, 101А',grades=['92','95'],
               observations={'95':['in',now-80],'92':['out',now-240]},queue=[now-80,'10 мин'])
        k.validate(c,now)
        for bad in ({'95':['in',now-80]},dict(c['observations'],**{'92':['out',now-2800]}),
                    dict(c['observations'],**{'95':['maybe',now-80]})):
            with self.assertRaises(ValueError):
                k.validate(dict(c,observations=bad),now)
        values={}
        async def cache_set(key,value,ex,nx=False):
            if nx and key in values:return False
            values[key]=value
            return True
        async def mget(keys):return [values.get(key) for key in keys]
        redis=NS(set=cache_set,mget=mget)
        url=k.route_url(c['address'],(c['lat'],c['lon']))
        history=[NS(message='',entities=[],date=datetime.now(timezone.utc),id=100)]
        async def send(**kw):
            body=kw['text'].split('🗺')[0]+'🗺 Проложить маршрут'
            m=NS(text=body,message=body,id=history[0].id+1,date=datetime.now(timezone.utc),entities=[NS(url=url)])
            history.insert(0,m)
            return NS(message_id=m.id,text=m.text)
        bot=NS(send_message=AsyncMock(side_effect=send))
        async def get_messages(peer,ids=None,limit=None):
            return history if ids is None else history[0]
        client=NS(get_messages=get_messages)
        with patch.object(k,'verify',AsyncMock(return_value=(object(),'test'))):
            self.assertTrue((await k.deliver(client,bot,redis,c))['verified'])
            self.assertEqual((await k.deliver(client,bot,redis,c))['state'],'duplicate')
            bot.send_message.assert_awaited_once()
            text=bot.send_message.call_args.kwargs['text']
            self.assertIn('🟢 АИ-95 — есть · 🕒 1 мин назад',text)
            self.assertIn('🔴 АИ-92 — нет · 🕒 4 мин назад',text)
            self.assertEqual(text.count('href='),1)
            self.assertEqual(text.count('📍'),1)
            self.assertEqual(text.count('💬 Очередь 10 мин'),1)
            self.assertEqual(k.recent_grades(c,history,now),{'92','95'})
            self.assertTrue(await k.already_sent(redis,history[0].text))
            revised=dict(c,queue=[now-40,'40 мин'])
            self.assertTrue((await k.deliver(client,bot,redis,revised))['verified'])
            self.assertEqual(history[0].text.count('💬 Очередь 40 мин'),1)
            self.assertEqual((await k.deliver(client,bot,redis,revised))['state'],'duplicate')
            restored=dict(c,kind=k.REPORT,grades=['92'],at=now-10)
            restored.pop('queue')
            self.assertTrue((await k.deliver(client,bot,redis,restored))['verified'])
            self.assertIn('🟢 АИ-92 — есть',history[0].text)
            self.assertIn('🟢 АИ-95 — есть',history[0].text)
            self.assertNotIn('🔴',history[0].text)
            self.assertEqual((await k.deliver(client,bot,redis,c))['state'],'duplicate')
            self.assertIn('💬 Очередь 40 мин',history[0].text)
            self.assertEqual(bot.send_message.await_count,3)

    async def test_forward_station(self):
        now=int(time.time())
        text='⛽ В наличии\n\n🟢 95 — Татнефть\n📍 улица Азина, 101А · 🕒 5 мин назад\n💬 очередь 5 мин\n🗺 Проложить маршрут'
        negative=text.replace('В наличии','Нет в наличии').replace('🟢 95','🔴 92')
        cache={}
        async def put(key,v,ex):cache[key]=v
        async def get(keys):return [cache.get(key) for key in keys]
        redis=NS(set=put,mget=get)
        await k.remember_forward(redis,negative,1,timestamp=now-30)
        body,links=await k.combine_forward(redis,*k.directions(text,[]),now)
        self.assertIn('🔴 АИ-92 — нет',body)
        self.assertIn('🟢 АИ-95 — есть',body)
        self.assertIn('💬 очередь 5 мин',body)
        self.assertEqual(links[0].offset,len(body.split('Проложить')[0].encode('utf-16-le'))//2)
        for other in (text.replace('101А','102'),text.replace('Татнефть','Ирбис')):
            body,_=await k.combine_forward(redis,*k.directions(other,[]),now)
            self.assertIn('⚪ АИ-92 — наличие неизвестно',body)
            self.assertNotIn('🔴',body)
            self.assertNotIn('15–30',body)
        with patch.object(k.time,'time',return_value=now+2400):
            body,_=await k.combine_forward(redis,*k.directions(text,[]),now+2400)
            self.assertIn('⚪ АИ-92 — наличие неизвестно',body)

    def test_wait_times(self):
        for raw,value in [('💬 очередь 10 мин','10 мин'),('💬 Очередь: 40 минут','40 мин'),
                          ('💬 очередь 15–30 мин','15–30 мин'),('💬 ожидание 10-40 мин','10–40 мин'),
                          ('💬 Очереди нет','нет'),('Очередь 0 мин','нет'),('очередь до 20 мин','до 20 мин')]:
            self.assertEqual(k.wait_value(raw),value)
        for raw in ['🕒 10 мин назад','Очередь · 95','очередь 10 мин назад','Очередь 40–10 мин',
                    'Очередь 10 машин','Очередь','Очередь 40 мин скидка','Очередь -','15 мин']:
            self.assertIsNone(k.wait_value(raw))
        now=int(time.time())
        c=dict(kind=k.REPORT,ts=now,id=33,at=now-20,until=now+2400,lat=55.784,lon=49.12,
               brand='Татнефть',address='улица Азина, 101А',grades=['95'])
        for bad in ([now+1,'40 мин'],[now,'40 мин назад'],[now,'<b>10</b>'],[None,'нет'],[now,''],[now,10]):
            with self.assertRaises(ValueError):k.validate(dict(c,queue=bad),now)
        self.assertNotIn('💬',k.render(dict(c,queue=[now-900,'40 мин']),now))
        self.assertIn('💬 Очереди нет',k.render(dict(c,queue=[now-1,'нет']),now))

    async def test_queue_station_isolation(self):
        now=int(time.time())
        plain='⛽ В наличии\n\n🟢 95 — Татнефть\n📍 улица Азина, 101А · 🕒 5 мин назад\n🗺 Проложить маршрут'
        text=plain.replace('🗺','💬 очередь 15–30 мин\n🗺')
        cache={}
        async def put(key,v,ex):cache[key]=v
        async def get(keys):return [cache.get(key) for key in keys]
        redis=NS(set=put,mget=get)
        await k.remember_forward(redis,text,1,timestamp=now-30)
        self.assertTrue(await k.already_sent(redis,text,now))
        self.assertFalse(await k.already_sent(redis,text.replace('15–30','40'),now))
        body,links=await k.combine_forward(redis,*k.directions(plain,[]),now)
        self.assertEqual(body.count('💬 Очередь 15–30 мин'),1)
        self.assertEqual(len(links),1)
        self.assertEqual(links[0].offset,len(body.split('Проложить')[0].encode('utf-16-le'))//2)
        for other in (plain.replace('101А','102'),plain.replace('Татнефть','Ирбис')):
            body,_=await k.combine_forward(redis,*k.directions(other,[]),now)
            self.assertIn('⚪ АИ-92 — наличие неизвестно',body)
            self.assertNotIn('🔴',body)
            self.assertNotIn('15–30',body)
        with patch.object(k.time,'time',return_value=now+600):
            body,_=await k.combine_forward(redis,*k.directions(plain,[]),now+600)
            self.assertNotIn('💬',body)

    async def test_pobedy_unknown_is_not_a_negative_report(self):
        now=int(time.time())
        for address,grades in [('пр-т Победы, 11',['95']),('пр-т Победы, 155А',['95','98']),
                               ('пр-т Победы, 11',['92']),('пр-т Победы, 155А',['98'])]:
            c=dict(kind=k.REPORT,at=now-180,lat=55.784,lon=49.12,
                   brand='ТАИФ-НК',address=address,grades=grades)
            raw=k.render(c,now)
            self.assertEqual(raw.count('Проложить маршрут'),1)
            self.assertNotIn('🔴',raw)
            self.assertEqual(set(k.status_rows(raw,now)[1]),set(grades))
            for g in ['92','95']:
                self.assertEqual(raw.count('АИ-'+g+' —'),1)
                if g not in grades:
                    self.assertIn(f'⚪ АИ-{g} — наличие неизвестно',raw)
                    msg=NS(message=raw,date=datetime.fromtimestamp(now,timezone.utc),entities=[],id=33)
                    self.assertFalse(k.recent_grades(dict(c,kind=k.EMPTY,grades=[g]),[msg],now))
        plain='⛽ В наличии\n\n🟢 95 — ТАИФ-НК (по отметке)\n📍 пр-т Победы, 11 · 🕒 6 мин назад\n🗺 Проложить маршрут'
        body,links=await k.combine_forward(None,*k.directions(plain,[]),now)
        self.assertIn('⚪ АИ-92 — наличие неизвестно',body)
        self.assertIn('🟢 АИ-95 — есть',body)
        self.assertEqual(len(links),1)
