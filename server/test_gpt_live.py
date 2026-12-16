import asyncio
import base64
import io
import json
from pathlib import Path
import tempfile
import wave
from unittest.mock import patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import AioHTTPTestCase, TestServer

import gpt_live
import voice_tasks
from app import create_app


def sse_frame(event, data):
    return f'event: {event}\ndata: {json.dumps(data)}\n\n'


def draft_response(task):
    return web.json_response({'choices': [{'finish_reason': 'stop',
                                          'message': {'content': json.dumps({'task': task})}}]})


def sse_reply(text, finish='stop'):
    return (sse_frame('message', {'choices': [{'delta': {'content': text}}]}) +
            sse_frame('message', {'choices': [{'delta': {}, 'finish_reason': finish}]}) +
            'data: [DONE]\n\n')


class GPTLiveTests(AioHTTPTestCase):
    auth = {'Authorization': 'Bearer device'}

    async def get_application(self):
        async def approve_reply(http, config, answer, question=''):
            return answer
        screening = patch.object(voice_tasks, 'screen_reply', side_effect=approve_reply)
        screening.start()
        self.addCleanup(screening.stop)
        return create_app({'ATTENTION_DB': ':memory:', 'FISH_TRIAL_DB': ':memory:',
                           'DEVICE_TOKEN': 'device', 'OPENAI_API_KEY': 'project',
                           'HERMES_URL': 'http://unused', 'HERMES_KEY': 'hermes',
                           'VOICE_TASKS_ENABLED': True})

    async def test_reuse_socket_without_sharing_session_state(self):
        connections = []
        async def observe(request):
            connections.append(request.transport)
            return web.Response(text=request.headers.get('Authorization', ''))
        backend = web.Application()
        backend.router.add_get('/', observe)
        async with TestServer(backend) as server:
            pool = self.app[gpt_live.LIVE_POOL]
            for token in ('first', ''):
                async with ClientSession(connector=pool, connector_owner=False,
                                         headers={'Authorization': token} if token else {}) as http:
                    self.assertFalse(list(http.cookie_jar))
                    http.cookie_jar.update_cookies({'test': 'isolated'})
                    async with http.get(server.make_url('/')) as response:
                        self.assertEqual(await response.text(), token)
                self.assertFalse(pool.closed)
            self.assertIs(connections[0], connections[1])

    async def test_capability_and_route_boundaries(self):
        route = '/v1/live/stream'
        self.assertEqual((await self.client.get(route)).status, 401)
        response = await self.client.get('/v1/capabilities', headers=self.auth)
        self.assertEqual((await response.json())['voice_providers'], ['gpt_live'])
        self.assertEqual((await self.client.get(route + '?call_id=attention', headers=self.auth)).status, 400)
        self.app['config']['OPENAI_API_KEY'] = ''
        self.assertEqual((await self.client.get(route, headers=self.auth)).status, 503)

    async def test_duplex_audio_mute_and_single_hermes_delegation(self):
        pcm = base64.b64encode(b'\x10\x00').decode()
        calls = []

        async def live(request):
            self.assertEqual(request.headers['Authorization'], 'Bearer project')
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            start = await ws.receive_json(timeout=2)
            self.assertEqual(start['session']['model'], 'gpt-live-1.1')
            self.assertEqual(start['session']['audio']['output']['voice'], 'meridian')
            await ws.send_json({'type': 'session.started'})
            self.assertEqual((await ws.receive_json(timeout=2))['type'], 'session.input_audio.mute')
            self.assertEqual((await ws.receive_json(timeout=2))['type'], 'session.input_audio.unmute')
            self.assertEqual(await ws.receive_json(timeout=2), {'type': 'session.input_audio.append', 'audio': pcm})
            await ws.send_json({'type': 'session.input_transcript.delta', 'end_ms': 50,
                                'delta': 'What is two plus two?'})
            delegation = {'type': 'session.delegation.created', 'offset_ms': 70,
                          'delegation': {'id': 'd1', 'target': 'client'}}
            await ws.send_json(delegation)
            await ws.send_json(delegation)
            acknowledgment = await ws.receive_json(timeout=2)
            result = await ws.receive_json(timeout=2)
            self.assertEqual(acknowledgment['type'], 'session.commentary.append')
            self.assertEqual(acknowledgment['content'], 'I’ll check with Hermes.')
            self.assertEqual(result['type'], 'session.commentary.append')
            self.assertEqual(result['delegation_id'], 'd1')
            self.assertEqual(result['content'], 'Four.')
            await ws.send_json({'type': 'session.output_audio.delta', 'delta': pcm})
            await ws.receive_json(timeout=2)
            return ws

        async def hermes(http, config, session_id, transcript, progress):
            calls.append((session_id, transcript))
            return 'Four.'

        upstream = web.Application()
        upstream.router.add_get('/live', live)
        async with TestServer(upstream) as server:
            with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))), \
                 patch.object(gpt_live, 'hermes_reply', hermes), \
                 patch('voice_tasks.record', side_effect=lambda config, sid, text: text) as record:
                async with self.client.ws_connect('/v1/live/stream', headers=self.auth) as ws:
                    self.assertEqual(await ws.receive_json(timeout=2), {'type': 'ready'})
                    for event in [{'type': 'mute'}, {'type': 'audio', 'audio': pcm},
                                  {'type': 'unmute'}, {'type': 'audio', 'audio': pcm}]:
                        await ws.send_json(event)
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'live_user_caption')
                    self.assertEqual(await ws.receive_json(timeout=2), {'type': 'pcm_audio', 'audio': pcm})
                record.assert_not_called()
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][0].startswith('voice-'))
        self.assertIn('What is two plus two?', calls[0][1])

    async def test_slow_hermes_speaks_ack_and_safe_progress_before_result(self):
        pcm = base64.b64encode(b'\x10\x00').decode()
        finish = asyncio.Event()
        spoken = []

        async def live(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive_json(timeout=2)
            await ws.send_json({'type': 'session.started'})
            await ws.send_json({'type': 'session.input_transcript.delta', 'end_ms': 50,
                                'delta': 'What is the weather?'})
            await ws.send_json({'type': 'session.delegation.created', 'offset_ms': 70,
                                'delegation': {'target': 'client', 'id': 'slow'}})
            for expected in ('I’ll check with Hermes.', 'Hermes is looking that up.',
                             'Hermes is still working on it.', 'Cloudy.'):
                event = await ws.receive_json(timeout=2)
                self.assertEqual(event['type'], 'session.commentary.append')
                self.assertEqual(event['delegation_id'], 'slow')
                self.assertEqual(event['content'], expected)
                spoken.append(event['content'])
                await ws.send_json({'type': 'session.output_audio.delta', 'delta': pcm})
                if len(spoken) == 3:
                    finish.set()
            await ws.send_json({'type': 'session.closed'})
            await ws.receive_json(timeout=2)
            return ws

        async def hermes(request):
            self.assertTrue((await request.json())['stream'])
            stream = web.StreamResponse(headers={'Content-Type': 'text/event-stream'})
            await stream.prepare(request)
            await stream.write(sse_frame('hermes.tool.progress', {
                'tool': 'web_search', 'toolCallId': 'search', 'status': 'running',
                'label': 'private text that should never be passed through',
            }).encode())
            # Once the tool line has been spoken, switch to a generic status.
            while len(spoken) < 2:
                await asyncio.sleep(0.001)
            await stream.write(sse_frame('hermes.tool.progress', {
                'tool': 'web_search', 'toolCallId': 'search', 'status': 'completed',
            }).encode())
            await stream.write(sse_frame('hermes.status', {
                'kind': 'lifecycle', 'text': 'Untrusted status text',
            }).encode())
            await finish.wait()
            await stream.write(sse_reply('Cloudy.').encode())
            return stream

        backend = web.Application()
        backend.router.add_get('/live', live)
        backend.router.add_post('/chat/completions', hermes)
        async with TestServer(backend) as server:
            self.app['config']['HERMES_URL'] = str(server.make_url('/'))
            with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))), \
                 patch.object(gpt_live, 'PROGRESS_SECONDS', 0.04):
                async with self.client.ws_connect('/v1/live/stream', headers=self.auth) as ws:
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'ready')
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'live_user_caption')
                    for _ in range(4):
                        self.assertEqual(await ws.receive_json(timeout=2), {'type': 'pcm_audio', 'audio': pcm})
        self.assertEqual(len(spoken), 4)

    async def test_provider_failure_requires_verification_but_invalidates_probe(self):
        async def reject(request):
            return web.json_response({'error': {'code': 'credit_balance_exhausted',
                                                'message': 'sensitive detail'}}, status=429)
        app = web.Application()
        app.router.add_post('/route', reject)
        async with TestServer(app) as server, ClientSession() as http:
            with patch.object(gpt_live, 'DRAFT_URL', str(server.make_url('/route'))), \
                 self.assertLogs('hermes.voice.requests') as logs:
                self.assertTrue(await gpt_live.needs_verification(http, self.app['config'], []))
                with self.assertRaisesRegex(gpt_live.RoutingUnavailable, '429 quota'):
                    await gpt_live.needs_verification(http, self.app['config'], [], strict=True)
            self.assertNotIn('sensitive detail', str(logs.output))

    async def test_only_valid_general_decision_allows_direct_audio(self):
        async def route(request):
            return web.json_response({'choices': [{'finish_reason': 'stop',
                'message': {'content': json.dumps(next(answers))}}]})
        answers = iter([{'basis': 'general'}, {'basis': 'uncertain'}, {'basis': 'operation'},
                        {'basis': 'evidence'}, {'basis': 'general', 'extra': True}, {}])
        app = web.Application()
        app.router.add_post('/route', route)
        async with TestServer(app) as server, ClientSession() as http:
            with patch.object(gpt_live, 'DRAFT_URL', str(server.make_url('/route'))):
                decisions = [await gpt_live.needs_verification(http, self.app['config'], [])
                             for _ in range(6)]
                self.assertEqual(decisions, [False, True, True, True, True, True])

    async def test_upstream_start_failure_reaches_app(self):
        async def reject(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive_json(timeout=2)
            await ws.send_json({'type': 'error'})
            return ws

        upstream = web.Application()
        upstream.router.add_get('/live', reject)
        async with TestServer(upstream) as server:
            with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))):
                async with self.client.ws_connect('/v1/live/stream', headers=self.auth) as ws:
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'error')

    async def test_hermes_timeout_warns_without_closing_live_session(self):
        posted = asyncio.Event()
        warned = asyncio.Event()
        finish = asyncio.Event()

        async def live(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive_json(timeout=2)
            await ws.send_json({'type': 'session.started'})
            await ws.send_json({'type': 'session.input_transcript.delta', 'end_ms': 50,
                                'delta': 'What time is it?'})
            await ws.send_json({'type': 'session.delegation.created', 'offset_ms': 60,
                                'delegation': {'target': 'client', 'id': 'timeout'}})
            await ws.receive_json(timeout=2)
            result = await ws.receive_json(timeout=2)
            self.assertEqual(result['content'], gpt_live.UNVERIFIED)
            warned.set()
            self.assertEqual((await ws.receive_json(timeout=2))['type'], 'session.input_audio.mute')
            await ws.send_json({'type': 'session.closed'})
            await ws.receive_json(timeout=2)
            return ws

        async def hermes(request):
            posted.set()
            await finish.wait()
            return web.Response(text=sse_reply('Too late.'), content_type='text/event-stream')

        backend = web.Application()
        backend.router.add_get('/live', live)
        backend.router.add_post('/chat/completions', hermes)
        async with TestServer(backend) as server:
            self.app['config']['HERMES_URL'] = str(server.make_url('/'))
            with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))), \
                 patch.object(gpt_live, 'HERMES_REQUEST_SECONDS', 0.05, create=True):
                try:
                    async with self.client.ws_connect('/v1/live/stream', headers=self.auth) as ws:
                        self.assertEqual((await ws.receive_json(timeout=2))['type'], 'ready')
                        await asyncio.wait_for(posted.wait(), 2)
                        await asyncio.wait_for(warned.wait(), 1)
                        await ws.send_json({'type': 'mute'})
                        await ws.receive(timeout=2)
                finally:
                    finish.set()

    async def test_late_sentence_tail_and_incomplete_capture(self):
        self.app['config']['GPT_LIVE_TASKS_ENABLED'] = True
        prefix = b'\x10\x00' * 4000
        tail = b'\x20\x00' * 4000
        full = 'Please send the draft only to my own email.'
        composed = 'Send the draft only to my own email.'
        transcribing = asyncio.Event()
        finish_transcript = asyncio.Event()
        early_done = asyncio.Event()
        handoff_done = asyncio.Event()
        delivered = []

        async def live(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive_json(timeout=2)
            await ws.send_json({'type': 'session.started'})
            await ws.send_json({'type': 'session.input_transcript.delta', 'end_ms': 50,
                                'delta': 'Please send the draft'})
            await ws.send_json({'type': 'session.delegation.created', 'offset_ms': 60,
                                'delegation': {'target': 'client', 'id': 'early'}})
            await ws.send_json({'type': 'session.input_transcript.delta', 'start_ms': 50,
                                'end_ms': 130, 'delta': ' only to my own email.'})
            await ws.receive_json(timeout=2)
            self.assertIn('no current', (await ws.receive_json(timeout=2))['content'])
            early_done.set()
            ack = await ws.receive_json(timeout=2)
            self.assertEqual((ack['type'], ack['delegation_id'], ack['content']),
                             ('session.commentary.append', None, 'I’ll check with Hermes.'))
            async for _ in ws:
                pass
            return ws

        async def transcription(request):
            form = await request.multipart()
            async for part in form:
                if part.name == 'file':
                    with wave.open(io.BytesIO(await part.read())) as wav:
                        self.assertEqual(wav.getframerate(), 24000)
                        self.assertEqual(wav.readframes(wav.getnframes()), prefix + tail)
            transcribing.set()
            await finish_transcript.wait()
            return web.json_response({'text': full})

        async def hermes(request):
            body = await request.json()
            sid = request.headers['X-Hermes-Session-Id']
            prompt = body['messages'][-1]['content']
            if 'Voice task assignment\n{' in prompt:
                self.assertTrue(prompt.startswith('This task has already been explicitly confirmed.'))
                self.assertIn('assign_voice_task with no arguments', prompt.split('\n\n', 1)[0])
            tool.observe(platform='api_server', session_id=sid, turn_id='turn', user_message=prompt)
            reply = tool.assign(session_id=sid, turn_id='turn')
            if delivered:
                handoff_done.set()
            return web.Response(text=sse_reply(reply), content_type='text/event-stream')

        async def send_frame(ws, seq, pcm):
            await ws.send_json({'type': 'task_capture.audio', 'seq': seq,
                                'audio': base64.b64encode(pcm).decode()})

        async def next_capture(ws):
            while True:
                value = await ws.receive_json(timeout=2)
                if value['type'].startswith('task_capture.'):
                    return value

        backend = web.Application()
        backend.router.add_get('/live', live)
        backend.router.add_post('/transcribe', transcription)
        backend.router.add_post('/chat/completions', hermes)
        async def draft_backend(_):
            return draft_response(composed)

        backend.router.add_post('/draft', draft_backend)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'transcripts.db'
            tool = voice_tasks.VoiceTool(voice_tasks.Transcripts(path),
                                        lambda rid, text: delivered.append(text) or {'status': 'received'},
                                        validate=lambda _: True)
            async with TestServer(backend) as server:
                self.app['config']['HERMES_URL'] = str(server.make_url('/'))
                with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))), \
                     patch.object(gpt_live, 'DRAFT_URL', str(server.make_url('/draft'))), \
                     patch.object(gpt_live, 'TRANSCRIPTION_URL', str(server.make_url('/transcribe'))), \
                     patch.object(voice_tasks, 'DATABASE', path):
                    async with self.client.ws_connect('/v1/live/stream?task_capture=2', headers=self.auth) as ws:
                        self.assertEqual((await ws.receive_json(timeout=2))['type'], 'ready')
                        await asyncio.wait_for(early_done.wait(), 2)
                        await ws.send_json({'type': 'task_capture.begin', 'mode': 'manual'})
                        self.assertEqual((await next_capture(ws))['type'], 'task_capture.ready')
                        await send_frame(ws, 0, prefix)
                        await ws.send_json({'type': 'task_capture.commit', 'frames': 2})
                        self.assertEqual((await next_capture(ws))['type'], 'task_capture.rejected')
                        self.assertFalse(transcribing.is_set())
                        self.assertEqual(delivered, [])

                        await ws.send_json({'type': 'task_capture.begin', 'mode': 'manual'})
                        self.assertEqual((await next_capture(ws))['type'], 'task_capture.ready')
                        await send_frame(ws, 0, prefix)
                        self.assertEqual(delivered, [])
                        await send_frame(ws, 1, tail)
                        await ws.send_json({'type': 'task_capture.commit', 'frames': 2})
                        await asyncio.wait_for(transcribing.wait(), 2)
                        self.assertEqual(delivered, [])
                        finish_transcript.set()
                        final = await next_capture(ws)
                        self.assertEqual(final['text'], full)
                        self.assertEqual(final['task'], composed)
                        self.assertEqual(delivered, [])
                        await ws.send_json({'type': 'task_capture.submit', 'id': final['id']})
                        self.assertEqual((await next_capture(ws))['type'], 'task_capture.submitting')
                        await asyncio.wait_for(handoff_done.wait(), 2)
                        outcome = await next_capture(ws)
                        self.assertEqual(outcome['type'], 'task_capture.result')
                        self.assertEqual(outcome['status'], 'received')
                        self.assertEqual(outcome['text'], voice_tasks.speak_receipt(composed))
                        await ws.send_json({'type': 'task_capture.submit', 'id': final['id']})
                        self.assertEqual((await next_capture(ws))['type'], 'task_capture.rejected')
        self.assertEqual(len(delivered), 1)
        payload = json.loads(delivered[0].split('\n', 1)[1])
        self.assertEqual(payload['finalized_owner_transcript'], full)
        self.assertEqual(payload['composed_task'], composed)

    async def test_submitted_task_drains_after_device_disconnect(self):
        self.app['config']['GPT_LIVE_TASKS_ENABLED'] = True
        posted, live_closed, release, drained = (asyncio.Event() for _ in range(4))
        spoken = 'Please write a short poem about clouds.'

        async def live(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive_json(timeout=2)
            await ws.send_json({'type': 'session.started'})
            async for message in ws:
                if message.json()['type'] == 'session.close':
                    live_closed.set()
                    break
            return ws

        async def hermes(request):
            sid = request.headers['X-Hermes-Session-Id']
            prompt = (await request.json())['messages'][0]['content']
            posted.set()
            await release.wait()
            self.assertFalse(request.transport.is_closing())
            tool.observe(platform='api_server', session_id=sid, turn_id='turn', user_message=prompt)
            outcome = tool.assign(session_id=sid, turn_id='turn')
            response = web.StreamResponse(headers={'Content-Type': 'text/event-stream'})
            await response.prepare(request)
            await response.write(sse_reply(outcome).encode())
            drained.set()
            return response

        backend = web.Application()
        backend.router.add_get('/live', live)
        backend.router.add_post('/chat/completions', hermes)
        async def draft_backend(_):
            return draft_response(spoken)

        backend.router.add_post('/draft', draft_backend)
        delivered = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'transcripts.db'
            tool = voice_tasks.VoiceTool(voice_tasks.Transcripts(path),
                                        lambda _, text: delivered.append(text) or {'status': 'received'},
                                        validate=lambda _: True)
            async with TestServer(backend) as server:
                self.app['config']['HERMES_URL'] = str(server.make_url('/'))
                with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))), \
                     patch.object(gpt_live, 'DRAFT_URL', str(server.make_url('/draft'))), \
                     patch.object(gpt_live, 'transcribe', return_value=spoken), \
                     patch.object(voice_tasks, 'DATABASE', path):
                    try:
                        async with self.client.ws_connect('/v1/live/stream?task_capture=2', headers=self.auth) as ws:
                            self.assertEqual((await ws.receive_json(timeout=2))['type'], 'ready')
                            await ws.send_json({'type': 'task_capture.begin', 'mode': 'manual'})
                            self.assertEqual((await ws.receive_json(timeout=2))['type'], 'task_capture.ready')
                            pcm = base64.b64encode(b'\x10\x00' * 6000).decode()
                            await ws.send_json({'type': 'task_capture.audio', 'audio': pcm, 'seq': 0})
                            await ws.send_json({'type': 'task_capture.commit', 'frames': 1})
                            preview = await ws.receive_json(timeout=2)
                            self.assertEqual(preview['type'], 'task_capture.final')
                            await ws.send_json({'type': 'task_capture.submit', 'id': preview['id']})
                            self.assertEqual((await ws.receive_json(timeout=2))['type'], 'task_capture.submitting')
                            await asyncio.wait_for(posted.wait(), 2)
                        await asyncio.wait_for(live_closed.wait(), 2)
                        response = await self.client.get('/v1/capabilities', headers=self.auth)
                        self.assertTrue((await response.json())['gpt_live_task_in_flight'])
                        release.set()
                        await asyncio.wait_for(drained.wait(), 2)
                    finally:
                        release.set()
        self.assertEqual(len(delivered), 1)
        self.assertEqual(json.loads(delivered[0].split('\n', 1)[1])['finalized_owner_transcript'], spoken)

    async def test_completion_text_without_receipt_cannot_be_spoken_as_success(self):
        await self.assert_task_capture_outcome('not_sent', voice_tasks.FAILED_SPEECH)

    async def test_direct_t3_outcome_overrides_gpt_model_speech(self):
        for result, status, text in (
                (voice_tasks.T3_UNKNOWN, 'unverified', voice_tasks.T3_START_SPEECH),
                (voice_tasks.T3_NOT_STARTED, 'not_sent', voice_tasks.T3_FAILED_SPEECH),
                ({'status': 't3_started', 'title': 'Weather check', 'project': 'Development'},
                 'received', 'Started one T3 job for the full request. Weather check (Development).')):
            with self.subTest(status=status):
                await self.assert_task_capture_outcome(status, text, routing_result=result)

    async def assert_task_capture_outcome(self, status, text, *, routing_result=None):
        self.app['config']['GPT_LIVE_TASKS_ENABLED'] = True
        self.app['config']['VOICE_DIRECT_T3_ENABLED'] = routing_result is not None
        updates = asyncio.Queue()
        attempts = []

        async def live(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive_json(timeout=2)
            await ws.send_json({'type': 'session.started'})
            async for message in ws:
                await updates.put(message.json())
            return ws

        async def hermes(request):
            if routing_result:
                session_id = request.headers['X-Hermes-Session-Id']
                message = (await request.json())['messages'][0]['content']
                tool.observe(platform='api_server', session_id=session_id, turn_id='test', user_message=message)
                tool.assign(session_id=session_id, turn_id='test')
            return web.Response(text=sse_reply('I completed and sent that task.'), content_type='text/event-stream')

        def route(request, envelope):
            attempts.append(request)
            return routing_result

        backend = web.Application()
        backend.router.add_get('/live', live)
        backend.router.add_post('/chat/completions', hermes)
        async def draft_backend(_):
            if routing_result is None:
                return draft_response('Write a poem about clouds.')
            return web.json_response({'choices': [{'finish_reason': 'stop', 'message': {'content':
                json.dumps({'goal': 'Write a poem about clouds.', 'title': None, 'project_hint': None})}}]})

        backend.router.add_post('/draft', draft_backend)
        async with TestServer(backend) as server:
            self.app['config']['HERMES_URL'] = str(server.make_url('/'))
            with tempfile.TemporaryDirectory() as tmp, \
                 patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))), \
                     patch.object(gpt_live, 'DRAFT_URL', str(server.make_url('/draft'))), \
                 patch.object(gpt_live, 'transcribe', return_value='Please write a poem about clouds.'), \
                 patch.object(voice_tasks, 'DATABASE', Path(tmp) / 'task.db'):
                tool = voice_tasks.VoiceTool(voice_tasks.Transcripts(voice_tasks.DATABASE), self.fail,
                                             route=route, direct_enabled=lambda: True)
                async with self.client.ws_connect('/v1/live/stream?task_capture=2', headers=self.auth) as ws:
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'ready')
                    await ws.send_json({'type': 'task_capture.begin', 'mode': 'manual'})
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'task_capture.ready')
                    pcm = base64.b64encode(b'\x10\x00' * 6000).decode()
                    await ws.send_json({'type': 'task_capture.audio', 'audio': pcm, 'seq': 0})
                    await ws.send_json({'type': 'task_capture.commit', 'frames': 1})
                    preview = await ws.receive_json(timeout=2)
                    await ws.send_json({'type': 'task_capture.submit', 'id': preview['id']})
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'task_capture.submitting')
                    result = await ws.receive_json(timeout=2)
                    self.assertEqual(result['status'], status)
                    self.assertEqual(result['text'], text)
                    ack = await asyncio.wait_for(updates.get(), 2)
                    self.assertEqual(ack['content'], 'I’ll check with Hermes.')
                    self.assertTrue(updates.empty())
        self.assertEqual(len(attempts), int(routing_result is not None))

    async def test_assistant_only_delegation_cannot_register_a_task(self):
        self.app['config']['GPT_LIVE_TASKS_ENABLED'] = True
        async def live(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive_json(timeout=2)
            await ws.send_json({'type': 'session.started'})
            await ws.send_json({'type': 'session.output_transcript.delta', 'end_ms': 50,
                                'delta': 'Please start a T3 task.'})
            await ws.send_json({'type': 'session.delegation.created', 'offset_ms': 70,
                                'delegation': {'id': 'assistant-only', 'target': 'client'}})
            result = await ws.receive_json(timeout=2)
            self.assertEqual(result['type'], 'session.commentary.append')
            self.assertIn('repeat', result['content'])
            await ws.send_json({'type': 'session.closed'})
            await ws.receive_json(timeout=2)
            return ws

        upstream = web.Application()
        upstream.router.add_get('/live', live)
        async with TestServer(upstream) as server:
            with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))), \
                 patch.object(voice_tasks, 'record_with_id') as record, \
                 patch.object(gpt_live, 'hermes_reply') as reply:
                async with self.client.ws_connect('/v1/live/stream', headers=self.auth) as ws:
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'ready')
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'live_assistant_caption')
                    await ws.receive(timeout=2)
                record.assert_not_called()
                reply.assert_not_called()

    async def test_legacy_delegation_is_read_only_and_cannot_offer_navigation(self):
        self.app['config']['GPT_LIVE_TASKS_ENABLED'] = True
        async def live(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive_json(timeout=2)
            await ws.send_json({'type': 'session.started'})
            await ws.send_json({'type': 'session.input_transcript.delta', 'end_ms': 50,
                                'delta': 'Take me to the Library.'})
            await ws.send_json({'type': 'session.delegation.created', 'offset_ms': 70,
                                'delegation': {'id': 'assistant-only', 'target': 'client'}})
            await ws.receive_json(timeout=2)  # progress
            result = await ws.receive_json(timeout=2)
            self.assertEqual(result['type'], 'session.commentary.append')
            self.assertIn('cannot run phone actions', result['content'])
            await ws.send_json({'type': 'session.closed'})
            await ws.receive_json(timeout=2)
            return ws

        upstream = web.Application()
        upstream.router.add_get('/live', live)
        async with TestServer(upstream) as server:
            with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))), \
                 patch.object(voice_tasks, 'record_with_id') as record, \
                 patch.object(gpt_live, 'hermes_reply', return_value='I cannot run phone actions.') as reply:
                async with self.client.ws_connect('/v1/live/stream', headers=self.auth) as ws:
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'ready')
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'live_user_caption')
                    await ws.receive(timeout=2)
                record.assert_not_called()
                reply.assert_awaited_once()
                self.assertIn(gpt_live.NAVIGATION_NOTICE, reply.await_args.args[3])

    def test_latest_utterance_excludes_earlier_speech_and_assistant_words(self):
        history = [
            ('user', 0, 800, 'Delete old branches.'),
            ('assistant', None, 1100, ''),
            ('user', 1400, 1550, 'No.'),
            ('user', 3300, 3750, 'What time'),
            ('user', 3750, 4000, ' is it?'),
        ]
        self.assertEqual(gpt_live.latest_utterance(history, after=-1, cutoff=4000),
                         (4000, 'What time is it?', False))
        self.assertEqual(gpt_live.latest_utterance(history, after=-1, cutoff=1100), (800, '', False))


    def test_pause_after_negation_never_authorizes_the_tail(self):
        history = [('user', 0, 400, "Don't"), ('user', 1700, 2600, ' start the deploy task.')]
        self.assertEqual(gpt_live.latest_utterance(history, after=-1, cutoff=2600),
                         (2600, 'start the deploy task.', False))

    async def test_malformed_device_frames_leave_live_session_usable(self):
        pcm = base64.b64encode(b'\x10\x00').decode()
        async def live(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive_json(timeout=2)
            await ws.send_json({'type': 'session.started'})
            async for message in ws:
                if message.json().get('audio') == pcm:
                    await ws.send_json({'type': 'session.output_audio.delta', 'delta': pcm})
            return ws

        backend = web.Application()
        backend.router.add_get('/live', live)
        async with TestServer(backend) as server:
            with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))):
                async with self.client.ws_connect('/v1/live/stream', headers=self.auth) as ws:
                    self.assertEqual((await ws.receive_json(timeout=2))['type'], 'ready')
                    await ws.send_str('invalid JSON')
                    await ws.send_json([])
                    await ws.send_json({'type': 'audio', 'audio': 'bad base64'})
                    await ws.send_json({'type': 'audio', 'audio': pcm})
                    self.assertEqual(await ws.receive_json(timeout=2), {'type': 'pcm_audio', 'audio': pcm})

    async def test_hands_free_requires_current_confirmed_audio_and_ignores_late_confirmation_after_cancel(self):
        self.app['config']['GPT_LIVE_TASKS_ENABLED'] = True
        release_wake = asyncio.Event()
        assistant_sent = asyncio.Event()
        recognized = asyncio.Queue()
        contexts = []
        delivered = []
        task = 'Write a four-line poem about a cloud.'
        transcript = 'Go ahead with the second option.'
        pcm = base64.b64encode(b'\x10\x00' * 6500).decode()

        async def live(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive_json(timeout=2)
            await ws.send_json({'type': 'session.started'})
            for event in [
                {'type': 'session.input_transcript.delta', 'start_ms': 0, 'end_ms': 100, 'delta': 'Suggest two poems.'},
                {'type': 'session.output_transcript.delta', 'start_ms': 200, 'end_ms': 300,
                 'delta': 'First, a ship. Second, a four-line poem about a cloud.'},
                {'type': 'session.output_transcript.delta', 'start_ms': 300, 'end_ms': 400,
                 'delta': ' Start task recording.'},
                {'type': 'session.output_audio.delta', 'delta': 'invalid audio'},
            ]:
                await ws.send_json(event)
            assistant_sent.set()
            await release_wake.wait()
            await ws.send_json({'type': 'session.input_transcript.delta', 'start_ms': 2000,
                                'end_ms': 2100, 'delta': 'Start task recording.'})
            async for _ in ws:
                pass
            return ws

        async def transcribe(*_, **__):
            return await asyncio.wait_for(recognized.get(), 2)

        async def draft_backend(request):
            body = await request.json()
            self.assertNotIn('tools', body)
            self.assertFalse(body['store'])
            context = json.loads(body['messages'][-1]['content'])
            if context['transcript'] == 'Yes.':
                return draft_response(None)
            contexts.append(json.loads(body['messages'][-1]['content']))
            return draft_response(task)

        async def hermes(request):
            prompt = (await request.json())['messages'][0]['content']
            sid = request.headers['X-Hermes-Session-Id']
            tool.observe(platform='api_server', session_id=sid, turn_id='turn', user_message=prompt)
            answer = tool.assign(session_id=sid, turn_id='turn')
            return web.Response(text=sse_reply(answer), content_type='text/event-stream')

        async def event(ws, kind):
            while True:
                value = await ws.receive_json(timeout=2)
                if value['type'].startswith('task_capture.'):
                    self.assertEqual(value['type'], 'task_capture.' + kind)
                    return value

        async def commit(ws, text):
            recognized.put_nowait(text)
            await ws.send_json({'type': 'task_capture.audio', 'audio': pcm, 'seq': 0})
            await ws.send_json({'type': 'task_capture.commit', 'frames': 1})

        async def draft(ws):
            await ws.send_json({'type': 'task_capture.begin', 'mode': 'manual'})
            await event(ws, 'ready')
            await commit(ws, transcript)
            return await event(ws, 'final')

        async def start_confirmation(ws, preview):
            await ws.send_json({'type': 'task_capture.confirm.begin', 'id': preview['id']})
            await event(ws, 'confirm.ready')
            return 'Confirm ' + ' '.join(preview['challenge'])

        backend = web.Application()
        backend.router.add_get('/live', live)
        backend.router.add_post('/chat/completions', hermes)
        backend.router.add_post('/draft', draft_backend)
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / 'transcripts.db'
            tool = voice_tasks.VoiceTool(voice_tasks.Transcripts(store_path),
                                        lambda _, text: delivered.append(text) or {'status': 'received'})
            async with TestServer(backend) as server:
                with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))), \
                         patch.object(gpt_live, 'DRAFT_URL', str(server.make_url('/draft'))), \
                     patch.object(gpt_live, 'transcribe', transcribe), \
                     patch.object(voice_tasks, 'DATABASE', store_path):
                    self.app['config']['HERMES_URL'] = str(server.make_url('/'))
                    async with self.client.ws_connect('/v1/live/stream?task_capture=2', headers=self.auth) as ws:
                        self.assertTrue((await ws.receive_json(timeout=2))['taskCapture'])
                        await assistant_sent.wait()
                        for _ in range(3):
                            self.assertIn('caption', (await ws.receive_json(timeout=2))['type'])
                        release_wake.set()
                        self.assertEqual((await ws.receive_json(timeout=2))['type'], 'live_user_caption')
                        self.assertEqual(delivered, [])

                        await ws.send_json({'type': 'task_capture.begin', 'mode': 'obsolete'})
                        await event(ws, 'rejected')
                        self.assertFalse(contexts)

                        await ws.send_json({'type': 'task_capture.begin', 'mode': 'manual'})
                        await event(ws, 'ready')
                        await commit(ws, 'Yes.')
                        await event(ws, 'clarify')
                        self.assertFalse(contexts)

                        preview = await draft(ws)
                        spoken = await start_confirmation(ws, preview)
                        await commit(ws, spoken + ', actually no.')
                        await event(ws, 'cancelled')
                        self.assertEqual(delivered, [])

                        preview = await draft(ws)
                        spoken = await start_confirmation(ws, preview)
                        await commit(ws, spoken)
                        confirmation = await event(ws, 'confirmed')
                        self.assertEqual(delivered, [])
                        await ws.send_json({'type': 'task_capture.cancel'})
                        await ws.send_json({'type': 'task_capture.submit', 'id': preview['id'],
                                            'proof': confirmation['proof']})
                        await event(ws, 'rejected')
                        self.assertEqual(delivered, [])

                        preview = await draft(ws)
                        self.assertEqual(preview['task'], task)
                        self.assertEqual(preview['text'], transcript)
                        spoken = await start_confirmation(ws, preview)
                        await commit(ws, spoken)
                        confirmation = await event(ws, 'confirmed')
                        await ws.send_json({'type': 'task_capture.submit', 'id': preview['id'],
                                            'proof': confirmation['proof']})
                        await event(ws, 'submitting')
                        self.assertEqual((await event(ws, 'result'))['text'], voice_tasks.speak_receipt(task))
        self.assertEqual(len(delivered), 1)
        payload = json.loads(delivered[0].split('\n', 1)[1])
        self.assertEqual(payload['finalized_owner_transcript'], transcript)
        self.assertEqual(payload['composed_task'], task)
        self.assertEqual(payload['conversation_reference'], contexts[-1]['reference'])
        self.assertEqual([turn['role'] for turn in payload['conversation_reference']], ['user', 'assistant', 'user'])

    def test_confirmation_handles_digit_punctuation_without_ignoring_extra_words(self):
        phrase = ('one', 'two', 'three', 'four')
        self.assertTrue(gpt_live.spoken_challenge_matches('Confirm, 1, 2, 3, 4.', phrase))
        self.assertTrue(gpt_live.spoken_challenge_matches('Confirm 1234.', phrase))
        for text in ('Do not confirm 1234', 'Confirm 1234, no', 'Confirm 1234 不',
                     'Confirmed 1234', 'Confirm 1234 1', 'Confirm 1324'):
            self.assertFalse(gpt_live.spoken_challenge_matches(text, phrase), text)


    async def test_t3_draft_shows_worker_goal_before_confirmation(self):
        spoken = 'Create a new T3 task titled Checkout Review to investigate X.'
        fields = {'goal': '  Investigate X.\n', 'title': 'Checkout Review', 'project_hint': None}
        drafts = iter((fields, {**fields, 'goal': 'Checkout Review.'},
                       {**fields, 'delivery': 'assignment'}, {**fields, 'delivery': 'conversation'},
                       {**fields, 'delivery': 'unclear'}, fields))

        async def draft(request):
            prompt = (await request.json())['messages'][0]['content']
            self.assertIn(voice_tasks.T3_WORK_GOAL_GUIDANCE, prompt)
            return web.json_response({'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(next(drafts))}}]})

        backend = web.Application()
        backend.router.add_post('/draft', draft)
        async with TestServer(backend) as server, ClientSession() as http:
            with patch.object(gpt_live, 'DRAFT_URL', str(server.make_url('/draft'))):
                config = {'OPENAI_API_KEY': 'fixture', 'VOICE_DIRECT_T3_ENABLED': True}
                result = await gpt_live.compose_task(http, config, spoken, [])
                self.assertIsNone(await gpt_live.compose_task(http, config, spoken, []))
                for expected in [fields, gpt_live.IN_CHAT_ANALYSIS, None, None]:
                    self.assertEqual(await gpt_live.compose_task(http, config, spoken, [], live=True), expected)
        self.assertEqual(result, fields)

    async def test_voice_draft_requests_verbatim_audio_without_priming_the_confirmation(self):
        requests = []

        async def transcription(request):
            parts = await request.multipart()
            fields = {}
            async for part in parts:
                if part.name != 'file':
                    fields[part.name] = await part.text()
            requests.append(fields)
            return web.json_response({'text': 'Synthetic sample.'})

        backend = web.Application()
        backend.router.add_post('/transcribe', transcription)
        async with TestServer(backend) as server:
            with patch.object(gpt_live, 'TRANSCRIPTION_URL', str(server.make_url('/transcribe'))):
                async with ClientSession() as http:
                    pcm = b'\x20\x00' * 6500
                    await gpt_live.transcribe(http, self.app['config'], pcm, verbatim=True)
                    await gpt_live.transcribe(http, self.app['config'], pcm)
        self.assertIn('every audible word verbatim', requests[0]['prompt'])
        self.assertNotIn('end task recording', requests[0]['prompt'].casefold())
        self.assertNotIn('prompt', requests[1])
