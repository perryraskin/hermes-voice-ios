"""HTTPS microphone packets and playback events for watchOS URLSession."""
import asyncio
import base64
import json
import uuid
from aiohttp import ClientSession, WSMsgType, web


def install(app):
    sessions = {}

    async def start(request):
        settings = await request.json()
        provider = settings.get('provider')
        paths = {'fish_live3': '/v1/watch/fish/stream', 'elevenlabs': '/v1/stream', 'gpt_live': '/v1/live/stream'}
        if provider not in paths:
            raise web.HTTPBadRequest()
        params = {'audio': 'pcm_24000'}
        if provider == 'fish_live3':
            params = {'voice_id': settings['voice']} if settings.get('voice') else {}
        key = uuid.uuid4().hex
        client = ClientSession()
        try:
            port = request.transport.get_extra_info('sockname')[1]
            socket = await client.ws_connect(f'http://127.0.0.1:{port}' + paths[provider], params=params,
                                             headers={'Authorization': request.headers['Authorization']}, timeout=15)
        except BaseException:
            await client.close()
            raise
        events = asyncio.Queue(maxsize=96)
        async def read():
            try:
                async for msg in socket:
                    if msg.type == WSMsgType.TEXT:
                        await events.put(json.loads(msg.data))
            finally:
                if key in sessions:
                    await events.put({'type': 'error'})
        reader = asyncio.create_task(read())
        def expire():
            asyncio.create_task(close(key))
        timer = asyncio.get_running_loop().call_later(20, expire)
        sessions[key] = [client, socket, events, reader, timer, expire]
        return web.json_response({'id': key})

    async def close(key):
        entry = sessions.pop(key, None)
        if entry:
            client, socket, _, reader, timer, _ = entry
            timer.cancel()
            reader.cancel()
            await client.close()
            await asyncio.gather(reader, return_exceptions=True)

    async def packet(request):
        key = request.match_info['key']
        entry = sessions.get(key)
        if not entry:
            raise web.HTTPGone()
        if request.method == 'DELETE':
            await close(key)
            return web.Response()
        _, socket, events, _, timer, expire = entry
        timer.cancel()
        entry[4] = asyncio.get_running_loop().call_later(20, expire)
        data = await request.read()
        if data:
            await socket.send_json({'type': 'audio', 'audio': base64.b64encode(data).decode()})
        batch = []
        while not events.empty():
            batch.append(events.get_nowait())
        return web.json_response(batch)

    async def shutdown(_):
        await asyncio.gather(*(close(key) for key in list(sessions)))

    app.on_shutdown.append(shutdown)
    app.router.add_post('/v1/watch/live', start)
    app.router.add_post('/v1/watch/live/{key}', packet)
    app.router.add_delete('/v1/watch/live/{key}', packet)
