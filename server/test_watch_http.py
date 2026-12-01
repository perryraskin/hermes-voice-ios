import base64
import unittest

from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from app import create_app

WATCH = 'w' * 40
DEVICE = 'd' * 40


def upstream(seen):
    """Stands in for the device API's provider stream."""
    async def stream(request):
        seen.append(request.headers.get('Authorization'))
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({'type': 'ready'})
        async for message in ws:
            if message.type == WSMsgType.TEXT:
                await ws.send_json({'type': 'pcm_audio', 'audio': message.json()['audio']})
        return ws
    app = web.Application()
    app.router.add_get('/v1/watch/fish/stream', stream)
    return app


class WatchGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []
        self.provider = TestServer(upstream(self.seen))
        await self.provider.start_server()
        self.config = {'ATTENTION_DB': ':memory:', 'DEVICE_TOKEN': DEVICE, 'WATCH_TOKEN': WATCH,
                       'WATCH_PUBLIC_URL': 'https://host.example.ts.net', 'WATCH_GATEWAY_PORT': 0,
                       'WATCH_UPSTREAM': str(self.provider.make_url('')).rstrip('/')}
        self.main = create_app(self.config)
        self.gateway = TestClient(TestServer(self.main['watch_gateway_factory']()))
        await self.gateway.start_server()

    async def asyncTearDown(self):
        await self.gateway.close()
        await self.provider.close()

    async def test_conversation_uses_the_watch_token_and_never_forwards_it(self):
        headers = {'Authorization': 'Bearer ' + WATCH}
        started = await self.gateway.post('/v1/watch/live', json={'provider': 'fish_live3'}, headers=headers)
        self.assertEqual(started.status, 200)
        key = (await started.json())['id']
        self.assertEqual(self.seen, ['Bearer ' + DEVICE])
        pcm = b'\x01\x00' * 160
        events = []
        for _ in range(20):
            reply = await self.gateway.post('/v1/watch/live/' + key, data=pcm, headers=headers)
            self.assertEqual(reply.status, 200)
            events += await reply.json()
            if any(event['type'] == 'pcm_audio' for event in events):
                break
        self.assertEqual(events[0], {'type': 'ready'})
        self.assertEqual(base64.b64decode(next(e for e in events if e['type'] == 'pcm_audio')['audio']), pcm)
        self.assertEqual((await self.gateway.delete('/v1/watch/live/' + key, headers=headers)).status, 200)
        self.assertEqual((await self.gateway.post('/v1/watch/live/' + key, data=pcm, headers=headers)).status, 410)

    async def test_device_token_and_missing_token_are_refused(self):
        for headers in ({}, {'Authorization': 'Bearer ' + DEVICE}, {'Authorization': 'Bearer '}):
            reply = await self.gateway.post('/v1/watch/live', json={'provider': 'fish_live3'}, headers=headers)
            self.assertEqual(reply.status, 401)
        self.assertEqual(self.seen, [])

    async def test_nothing_but_wrist_routes_is_served(self):
        headers = {'Authorization': 'Bearer ' + WATCH}
        for method, path in (('GET', '/health'), ('GET', '/v1/capabilities'), ('POST', '/v1/pair'),
                             ('GET', '/v1/stream'), ('GET', '/v1/watch/route'), ('POST', '/v1/watch/turn'),
                             ('GET', '/v1/watch/fish/stream'), ('POST', '/v1/events')):
            reply = await self.gateway.request(method, path, headers=headers)
            self.assertIn(reply.status, (404, 405), path)

    async def test_session_count_is_bounded(self):
        headers = {'Authorization': 'Bearer ' + WATCH}
        statuses = [(await self.gateway.post('/v1/watch/live', json={'provider': 'fish_live3'}, headers=headers)).status
                    for _ in range(5)]
        self.assertEqual(statuses, [200, 200, 200, 200, 503])

    async def test_malformed_start_is_rejected(self):
        headers = {'Authorization': 'Bearer ' + WATCH}
        self.assertEqual((await self.gateway.post('/v1/watch/live', data=b'no', headers=headers)).status, 400)
        self.assertEqual((await self.gateway.post('/v1/watch/live', json=['x'], headers=headers)).status, 400)
        self.assertEqual((await self.gateway.post('/v1/watch/live', json={'provider': 'other'}, headers=headers)).status, 400)


class WatchRouteTests(unittest.IsolatedAsyncioTestCase):
    async def client(self, **extra):
        self.app = create_app({'ATTENTION_DB': ':memory:', 'DEVICE_TOKEN': DEVICE, 'WATCH_GATEWAY_PORT': 0, **extra})
        client = TestClient(TestServer(self.app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def test_route_is_empty_and_gateway_stays_down_without_configuration(self):
        client = await self.client()
        reply = await client.get('/v1/watch/route', headers={'Authorization': 'Bearer ' + DEVICE})
        self.assertEqual(await reply.json(), {})
        self.assertNotIn('watch_gateway_runner', self.app)

    async def test_short_token_does_not_enable_the_gateway(self):
        client = await self.client(WATCH_TOKEN='short', WATCH_PUBLIC_URL='https://host.example.ts.net')
        reply = await client.get('/v1/watch/route', headers={'Authorization': 'Bearer ' + DEVICE})
        self.assertEqual(await reply.json(), {})
        self.assertNotIn('watch_gateway_runner', self.app)

    async def test_route_needs_the_device_token_and_gateway_listens_on_loopback(self):
        client = await self.client(WATCH_TOKEN=WATCH, WATCH_PUBLIC_URL='https://host.example.ts.net')
        self.assertEqual((await client.get('/v1/watch/route', headers={'Authorization': 'Bearer ' + WATCH})).status, 401)
        reply = await client.get('/v1/watch/route', headers={'Authorization': 'Bearer ' + DEVICE})
        self.assertEqual(await reply.json(), {'host': 'https://host.example.ts.net', 'token': WATCH})
        addresses = [address[0] for address in self.app['watch_gateway_runner'].addresses]
        self.assertEqual(addresses, ['127.0.0.1'])


if __name__ == '__main__':
    unittest.main()
