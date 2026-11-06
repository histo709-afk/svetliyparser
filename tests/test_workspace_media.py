import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

spec=importlib.util.spec_from_file_location('bridge',Path(__file__).parents[1]/'app/services/workspace_media.py')
bridge=importlib.util.module_from_spec(spec);spec.loader.exec_module(bridge)

async def check():
    client=SimpleNamespace(is_connected=lambda:True,get_messages=AsyncMock(return_value=SimpleNamespace(file=SimpleNamespace(size=30),photo=None,video=True)))
    async def download(msg,file): file.write(b'original-video')
    client.download_media=AsyncMock(side_effect=download)
    async with TestClient(TestServer(bridge.make_app(client,'x'*40,{'-10042'}))) as api:
        payload={'chat_id':'-10042','message_id':10}
        assert (await api.post('/workspace/media',json=payload)).status==401
        headers={'Authorization':'Bearer '+'x'*40}
        assert (await api.post('/workspace/media',headers=headers,json=dict(payload,chat_id='-10099'))).status==400
        client.get_messages.assert_not_called()
        response=await api.post('/workspace/media',headers=headers,json=payload)
        assert response.status==200 and await response.read()==b'original-video'
        assert response.headers['Content-Type']=='video/mp4'
        assert response.headers['Cache-Control']=='no-store'
        client.get_messages.assert_awaited_once_with(-10042,ids=10)
        client.get_messages.return_value.file.size=101*1024*1024
        assert (await api.post('/workspace/media',headers=headers,json=payload)).status==413
        assert client.download_media.await_count==1
    with bridge.BoundedBuffer() as buf:
        buf.seek(bridge.MAX_BYTES)
        try: buf.write(b'!')
        except ValueError: pass
        else: raise AssertionError('oversized write allowed')
    print('PASS: authentication, channel scope, original bytes, maximum size')

asyncio.run(check())
