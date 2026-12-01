"""HTTPS microphone packets and playback events for watchOS URLSession.

The same handlers serve two listeners. The device API keeps them behind the
device token. An optional second loopback listener (the watch gateway) carries
only these routes behind its own token, so it can be published on its own
without the device API, pairing or the device token ever leaving the tailnet.
The gateway does not start unless WATCH_TOKEN is configured, and nothing here
publishes it.
"""
import asyncio
import base64
import hmac
import json
import uuid
from aiohttp import ClientSession, WSMsgType, web

SESSION_LIMIT = 4


def install(app):
    sessions = {}
    config = app['config']
    token = config.get('WATCH_TOKEN', '')
    enabled = isinstance(token, str) and len(token) >= 32

    async def start(request):
        try:
            settings = await request.json()
        except ValueError:
            raise web.HTTPBadRequest()
        provider = settings.get('provider') if isinstance(settings, dict) else None
        paths = {'fish_live3': '/v1/watch/fish/stream', 'elevenlabs': '/v1/stream', 'gpt_live': '/v1/live/stream'}
        if provider not in paths:
            raise web.HTTPBadRequest()
        if len(sessions) >= SESSION_LIMIT:
            raise web.HTTPServiceUnavailable()
        params = {'audio': 'pcm_24000'}
        if provider == 'fish_live3':
            voice = settings.get('voice')
            params = {'voice_id': voice} if isinstance(voice, str) and voice else {}
        key = uuid.uuid4().hex
        if request.app.get('watch_gateway'):
            # The watch token never reaches the device API; the host signs in for it.
            upstream = config.get('WATCH_UPSTREAM', 'http://127.0.0.1:12322')
            authorization = 'Bearer ' + config.get('DEVICE_TOKEN', '')
        else:
            upstream = f"http://127.0.0.1:{request.transport.get_extra_info('sockname')[1]}"
            authorization = request.headers['Authorization']
        client = ClientSession()
        try:
            socket = await client.ws_connect(upstream + paths[provider], params=params,
                                             headers={'Authorization': authorization}, timeout=15)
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

    async def route(request):
        """Tell the paired iPhone which separately published route the watch may use."""
        url = config.get('WATCH_PUBLIC_URL', '')
        if not enabled or not isinstance(url, str) or not url.startswith('https://'):
            return web.json_response({}, headers={'Cache-Control': 'no-store'})
        return web.json_response({'host': url, 'token': token}, headers={'Cache-Control': 'no-store'})

    def add_routes(target):
        target.router.add_post('/v1/watch/live', start)
        target.router.add_post('/v1/watch/live/{key}', packet)
        target.router.add_delete('/v1/watch/live/{key}', packet)

    @web.middleware
    async def gateway_auth(request, handler):
        status = 401
        try:
            if not hmac.compare_digest(request.headers.get('Authorization', '').encode(), ('Bearer ' + token).encode()):
                raise web.HTTPUnauthorized()
            response = await handler(request)
            status = response.status
            return response
        except web.HTTPException as error:
            status = error.status
            raise
        except Exception:
            status = 500
            raise
        finally:
            # Session starts and refusals only; no credentials, bodies or session keys.
            if request.path == '/v1/watch/live' or status >= 400:
                path = request.path if request.path == '/v1/watch/live' else '/v1/watch/live/…' if request.path.startswith('/v1/watch/live/') else 'other'
                app['request_log'].info('watch-gateway %s %s status=%s', request.method, path, status)

    async def end_sessions(_):
        await asyncio.gather(*(close(key) for key in list(sessions)))

    def gateway():
        """An app carrying only the wrist routes, for the separate loopback listener."""
        outer = web.Application(middlewares=[gateway_auth], client_max_size=256 * 1024)
        outer['watch_gateway'] = True
        outer.on_shutdown.append(end_sessions)
        add_routes(outer)
        return outer

    async def serve(_):
        if not enabled or not config.get('DEVICE_TOKEN'):
            return
        runner = web.AppRunner(gateway(), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, '127.0.0.1', int(config.get('WATCH_GATEWAY_PORT', 12324))).start()
        app['watch_gateway_runner'] = runner

    async def shutdown(_):
        runner = app.get('watch_gateway_runner')
        if runner:
            await runner.cleanup()
        await end_sessions(_)

    app['watch_gateway_factory'] = gateway
    app.on_startup.append(serve)
    app.on_shutdown.append(shutdown)
    add_routes(app)
    app.router.add_get('/v1/watch/route', route)
