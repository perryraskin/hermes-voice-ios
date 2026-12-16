import asyncio
import base64
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase, TestServer

import gpt_live
import jarvis
from app import create_app


class PlaybackTests(IsolatedAsyncioTestCase):
    async def test_interrupt_discards_stale_speech_and_restores_worker(self):
        device = AsyncMock()
        speech = jarvis.Speech(device, None, {})
        started = asyncio.Event()
        done = asyncio.Event()
        heard = []

        async def speak(text):
            heard.append(text)
            speech.started = True
            if len(heard) == 1:
                started.set()
                await asyncio.Future()
            done.set()

        speech.speak = speak
        worker = asyncio.create_task(speech.run())
        try:
            speech.append('One')
            speech.append(' sentence.')
            speech.append('Queued!')
            speech.append('Incomplete')
            await asyncio.wait_for(started.wait(), 1)
            await speech.interrupt()
            device.send_json.assert_awaited_once_with({'type': 'interrupted'})
            speech.append('New reply')
            await asyncio.wait_for(done.wait(), 2)
            self.assertEqual(heard, ['One sentence.', 'New reply'])
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_fail_closed_on_classifier_failure(self):
        with patch.object(jarvis, 'ask_model', side_effect=asyncio.TimeoutError):
            self.assertFalse(await jarvis.needs_phone(None, {}, 'Open Maps'))


class JarvisTests(AioHTTPTestCase):
    auth = {'Authorization': 'Bearer device'}

    async def get_application(self):
        return create_app(dict(DEVICE_TOKEN='device', OPENAI_API_KEY='project',
                               HERMES_KEY='hermes', HERMES_URL='http://unused',
                               FISH_API_KEY='fish', FISH_AGENT_ID='agent', FISH_VOICE_ID='jarvis',
                               FISH_CALLBACK_KEY='callback', ATTENTION_DB=':memory:', FISH_TRIAL_DB=':memory:'))

    async def test_voice_and_handoff(self):
        async def live(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive_json()
            await ws.send_json({'type': 'session.started'})
            await ws.send_json({'type': 'session.output_audio.delta', 'delta': 'AQI='})
            await ws.send_json({'type': 'session.output_transcript.delta', 'end_ms': 10, 'delta': 'Hello!'})
            await ws.receive_json()
            await ws.send_json({'type': 'session.input_transcript.delta', 'end_ms': 70,
                                'delta': 'Could you guide me'})
            await ws.send_json({'type': 'session.input_transcript.delta', 'end_ms': 100,
                                'delta': ' home?'})
            await ws.send_json({'type': 'session.delegation.created', 'offset_ms': 90,
                                'delegation': {'id': 'd', 'target': 'client'}})
            await ws.send_json({'type': 'session.output_transcript.delta', 'end_ms': 140, 'delta': 'Waiting!'})
            await ws.receive()
            return ws

        async def fish(request):
            self.assertEqual(request.headers['Authorization'], 'Bearer fish')
            body = await request.json()
            self.assertEqual((body['reference_id'], body['sample_rate']), ('jarvis', 24000))
            self.assertTrue(body['text'] == 'Hello!' or 'repeat' in body['text'])
            return web.Response(body=b'fish')

        mock = web.Application()
        mock.router.add_get('/live', live)
        mock.router.add_post('/tts', fish)
        async with TestServer(mock) as server:
            with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))), \
                 patch.object(jarvis, 'TTS_URL', str(server.make_url('/tts'))), \
                 patch.object(jarvis, 'ask_model', return_value='PHONE'):
                async with self.client.ws_connect('/v1/live/stream?voice=jarvis', headers=self.auth) as ws:
                    self.assertTrue((await ws.receive_json(timeout=2))['jarvis'])
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'live_assistant_caption')
                    self.assertEqual(base64.b64decode((await ws.receive_json(timeout=2))['audio']), b'fish')
                    await ws.send_json({'type': 'audio', 'audio': 'AQI='})
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'interrupted')
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'live_user_caption')
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'live_user_caption')
                    cue = await ws.receive_json(timeout=2)
                    self.assertEqual(cue['type'], 'live_assistant_caption')
                    self.assertIn('repeat', cue['text'])
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'pcm_audio')
                    self.assertEqual(await ws.receive_json(timeout=2), {'type': 'fish_actions'})

    async def test_missing_voice_rejects_jarvis(self):
        self.app['config']['FISH_VOICE_ID'] = ''
        response = await self.client.get('/v1/live/stream?voice=jarvis', headers=self.auth)
        self.assertEqual(response.status, 503)
