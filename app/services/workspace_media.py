"""Bounded, read-only media bridge using the already connected parser client.

The media endpoint never sends messages. A separate signed Kazan route uses the same server.
Only explicitly configured destination channels can be read.
"""
from __future__ import annotations

import asyncio
import hmac
import io
import json
import logging
import os
import time
from collections import deque

from aiohttp import web

log = logging.getLogger(__name__)
MAX_BYTES = 100 * 1024 * 1024


class BoundedBuffer(io.BytesIO):
    def write(self, data):
        if self.tell() + len(data) > MAX_BYTES:
            raise ValueError('media_size_limit')
        return super().write(data)


def make_app(client, token, channels):
    app = web.Application(client_max_size=2048)
    lock = asyncio.Lock()
    attempts = deque()

    async def media(request):
        supplied = request.headers.get('Authorization', '')
        if not token or not hmac.compare_digest(supplied, 'Bearer '+token):
            raise web.HTTPUnauthorized()
        if not client.is_connected():
            raise web.HTTPServiceUnavailable(text='telegram_unavailable')
        try:
            data = await request.json()
            chat, message = str(data['chat_id']), data['message_id']
            if chat not in channels or type(message) is not int or not 0 < message < 2**31:
                raise ValueError()
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            raise web.HTTPBadRequest(text='invalid_source') from None
        now = time.monotonic()
        while attempts and now-attempts[0]>60:
            attempts.popleft()
        if lock.locked() or len(attempts)>=6:
            raise web.HTTPTooManyRequests(headers={'Retry-After':'20'})
        attempts.append(now)
        async with lock:
            try:
                async with asyncio.timeout(120):
                    msg = await client.get_messages(int(chat), ids=message)
                    if not msg or not msg.file or not (msg.photo or msg.video):
                        raise web.HTTPNotFound(text='media_unavailable')
                    if not msg.file.size or msg.file.size > MAX_BYTES:
                        raise web.HTTPRequestEntityTooLarge(max_size=MAX_BYTES, actual_size=msg.file.size or 0)
                    with BoundedBuffer() as buffer:
                        await client.download_media(msg, file=buffer)
                        raw = buffer.getvalue()
                    if not raw:
                        raise web.HTTPNotFound(text='empty_media')
                    kind = 'video/mp4' if msg.video else 'image/jpeg'
                    log.info('workspace_media_downloaded chat=%s message=%s bytes=%s',chat,message,len(raw))
                    return web.Response(body=raw, content_type=kind, headers={'Cache-Control':'no-store'})
            except web.HTTPException:
                raise
            except (TimeoutError, ValueError):
                raise web.HTTPGatewayTimeout(text='media_unavailable') from None
            except Exception as exc:
                # No provider URLs, credentials, or message content in logs.
                log.warning('workspace_media_failed type=%s',type(exc).__name__)
                raise web.HTTPBadGateway(text='media_unavailable') from None

    app.router.add_post('/workspace/media', media)
    return app


async def serve(client,bot=None,redis=None):
    token = os.getenv('WORKSPACE_MEDIA_TOKEN','')
    channels = {v.strip() for v in os.getenv('WORKSPACE_MEDIA_CHANNELS','').split(',') if v.strip().startswith('-100')}
    if len(token)<32 or not channels:
        return
    app = make_app(client,token,channels)
    if bot is not None and redis is not None and os.getenv('RAILWAY_SERVICE_ID') == '9f660419-2b43-4fe7-927a-49208f76ccf1':
        from app.services.kazan_live import register
        register(app,client,bot,redis)
    runner = web.AppRunner(app,access_log=None)
    try:
        await runner.setup()
        await web.TCPSite(runner,'0.0.0.0',int(os.getenv('PORT','8080'))).start()
        log.info('workspace_media_ready allowed_channels=%s',len(channels))
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # An optional workspace bridge must never stop the existing forwarder.
        log.error('workspace_media_stopped type=%s',type(exc).__name__)
    finally:
        await runner.cleanup()
