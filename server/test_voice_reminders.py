import asyncio
import json
import time
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession
from aiohttp.test_utils import AioHTTPTestCase, TestServer

from app import create_app
from fish_events import FishSpeech
from voice_reminders import parse_reminder


class ReminderIntentTests(unittest.TestCase):
    def test_title_and_time_are_grounded_in_the_authorizing_utterance(self):
        speech = 'Remind me to call the dentist tomorrow at 9'
        payload = {'intent': 'reminder', 'title': 'call the dentist', 'timing': 'tomorrow at 9'}
        self.assertEqual(parse_reminder(payload, speech, False), {**payload, 'owner_turn': speech})
        for altered in ({'title': 'call the doctor'}, {'timing': 'tomorrow at 9 AM'}, {'timing': []}):
            self.assertEqual(parse_reminder({**payload, **altered}, speech, False)['intent'], 'reminder_unsupported')
        self.assertIsNone(parse_reminder({'intent': 'reminder_time'}, 'AM', False))


class ReminderTransportTests(AioHTTPTestCase):
    path = '/v1/fish/sessions/fish'
    device = {'Authorization': 'Bearer test-device'}
    owner = 'Remind me to call the dentist tomorrow at 9'

    async def get_application(self):
        app = create_app({'ATTENTION_DB': ':memory:', 'DEVICE_TOKEN': 'test-device',
                          'FISH_CALLBACK_KEY': 'test-callback', 'FISH_NAVIGATION_DELIVERY_SECONDS': 1})
        self.trial = app['fish_trial']
        self.speech_events = {}
        self.trial.provider_speech = AsyncMock()
        self.trial.db.execute(
            'INSERT INTO fish_sessions(id,native_id,fish_id,expires,navigation_version,reminder_version) '
            'VALUES(?,?,?,?,1,1)', ('bridge', 'native', 'fish', time.time()+60))
        self.trial.db.commit()
        self.callback_server = TestServer(self.trial.callback_app())
        await self.callback_server.start_server()
        return app

    async def asyncTearDown(self):
        await super().asyncTearDown()
        await self.callback_server.close()

    async def callback(self, text):
        if text not in self.speech_events:
            number = len(self.speech_events)+1
            self.speech_events[text] = FishSpeech(f'{number:064x}', number, float(number), None,
                                                   [{'role':'user','content':text}])
        self.trial.provider_speech.return_value = self.speech_events[text]
        async with ClientSession() as client:
            async with client.post(self.callback_server.make_url('/v1/chat/completions'),
                                   headers={'Authorization': 'Bearer test-callback'},
                                   json={'session_id': 'fish', 'fishaudio_extra_body': {'bridge_session': 'bridge'},
                                         'messages': [{'role': 'user', 'content': text}]}) as response:
                self.assertEqual(response.status, 200)
                event = (await response.text()).splitlines()[0].removeprefix('data: ')
                return json.loads(event)['choices'][0]['delta']['content']

    async def poll(self):
        response = await self.client.get(self.path+'/results', headers=self.device)
        self.assertEqual(response.status, 200)
        return await response.json()

    async def reply(self, body, headers=None, route='reminders'):
        response = await self.client.post(self.path+'/'+route, headers=headers or self.device, json=body)
        return response.status

    async def offer(self, text):
        callback = asyncio.create_task(self.callback(text))
        for _ in range(30):
            result = await self.poll()
            if any(turn['owner_turn'] == text for turn in result['reminders']):
                self.assertEqual(result['navigation'], [])
                self.assertEqual(result['weather'], [])
                verdict, = result['reminders']
                return callback, verdict
            await asyncio.sleep(0.01)
        await callback
        self.fail('The phone never received the reminder verdict')

    @patch('fish_trial.ask_model', new_callable=AsyncMock)
    async def test_one_write_claim_and_one_spoken_receipt_with_retries(self, model):
        model.return_value = '{"intent":"reminder","title":"call the dentist","timing":"tomorrow at 9"}'
        callback, verdict = await self.offer(self.owner)
        self.assertEqual(verdict['owner_turn'], self.owner)
        claim = {'id': verdict['id']}
        receipt = {**claim, 'answer': 'Saved “call the dentist” for Friday at 9 AM.'}
        self.assertEqual(await self.reply(receipt), 409)
        self.assertEqual(await self.reply(claim, {'Authorization': 'Bearer bad'}), 401)
        self.assertEqual(await self.reply(claim, route='navigation/ack'), 409)
        self.assertEqual(await self.reply(claim, route='weather'), 410)
        self.assertEqual(sorted(await asyncio.gather(self.reply(claim), self.reply(claim))), [204, 409])
        self.assertEqual(await callback, '')
        self.assertEqual(await self.callback(self.owner), '')
        self.assertEqual((await self.poll())['reminders'], [])
        self.assertEqual(await self.reply(receipt), 204)
        self.assertEqual(await self.reply(receipt), 204)
        marker, = (await self.poll())['ready']
        self.assertEqual(await self.callback(marker), receipt['answer'])
        self.assertEqual((await self.poll())['ready'], [])

    @patch('fish_trial.ask_model', new_callable=AsyncMock)
    async def test_phone_question_binds_only_to_the_next_owner_turn(self, model):
        model.return_value = '{"intent":"reminder","title":"call the dentist","timing":"tomorrow at 9"}'
        callback, verdict = await self.offer(self.owner)
        claim = {'id': verdict['id']}
        self.assertEqual(await self.reply(claim), 204)
        self.assertEqual(await callback, '')
        self.assertEqual(await self.reply({**claim, 'answer': '9 AM or 9 PM?', 'clarifying': True}), 204)
        marker, = (await self.poll())['ready']
        self.assertEqual(await self.callback(marker), '9 AM or 9 PM?')
        model.return_value = '{"intent":"reminder_time"}'
        callback, verdict = await self.offer('AM')
        self.assertEqual(verdict['owner_turn'], 'AM')
        self.assertIn('"pending_reminder_time": true', model.await_args.args[2])
        self.assertEqual(await self.reply({'id': verdict['id']}), 204)
        self.assertEqual(await callback, '')

    @patch('fish_trial.ask_model', new_callable=AsyncMock)
    async def test_claim_without_a_receipt_produces_one_uncertain_spoken_answer(self, model):
        model.return_value = '{"intent":"reminder","title":"call the dentist","timing":"tomorrow at 9"}'
        callback, verdict = await self.offer(self.owner)
        self.assertEqual(await self.reply({'id': verdict['id']}), 204)
        self.assertEqual(await callback, '')
        self.assertTrue((await self.poll())['pending'])
        self.trial.db.execute("UPDATE fish_runs SET started=? WHERE digest=?", (time.time()-10, verdict['id']))
        self.trial.db.commit()
        marker, = (await self.poll())['ready']
        heard = await self.callback(marker)
        self.assertIn('check Apple Reminders', heard)
        self.assertEqual(await self.reply({'id': verdict['id'], 'answer': 'Saved.'}), 204)
        self.assertEqual((await self.poll())['ready'], [])

    @patch('fish_trial.ask_model', new_callable=AsyncMock)
    async def test_a_superseded_verdict_cannot_be_claimed(self, model):
        model.return_value = '{"intent":"reminder","title":"call the dentist","timing":"tomorrow at 9"}'
        original, verdict = await self.offer(self.owner)
        model.return_value = '{"intent":"reminder","title":"text Mom","timing":null}'
        replacement, new_verdict = await self.offer('Remind me to text Mom')
        self.assertEqual(await self.reply({'id': verdict['id']}), 409)
        self.assertEqual(await self.reply({'id': new_verdict['id']}), 204)
        await asyncio.gather(original, replacement)
