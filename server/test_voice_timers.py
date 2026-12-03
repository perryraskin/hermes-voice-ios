import asyncio
import json
import time
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession
from aiohttp.test_utils import AioHTTPTestCase, TestServer

from app import create_app
from voice_timers import parse_timer


class TimerIntentTests(unittest.TestCase):
    def test_grounded_durations(self):
        for spoken, seconds in [('ten minutes', 600), ('an hour and a half', 5400),
                                ('1 hour 20 minutes', 4800), ('ninety-nine seconds', 99)]:
            with self.subTest(spoken=spoken):
                value = {'intent': 'timer_set', 'duration': spoken}
                self.assertEqual(parse_timer(value, 'Set a timer for ' + spoken, False)['seconds'], seconds)

    def test_duration_between_an_article_and_the_timer_name(self):
        for duration, speech, seconds in [
            ('ten-minute', 'Set a ten-minute timer', 600),
            ('8 minute', 'Set an 8 minute timer', 480),
            ('five-minute', 'Start a five-minute timer', 300),
            ('10 minute', 'Make it a 10 minute one', 600),
            ('ten minutes', 'Set a timer for ten minutes, the pasta is about done', 600),
        ]:
            with self.subTest(speech=speech):
                value = {'intent': 'timer_set', 'duration': duration}
                self.assertEqual(parse_timer(value, speech, False)['seconds'], seconds)

    def test_ambiguous_followup_cannot_ask_again_even_if_classified_as_a_set(self):
        result = parse_timer({'intent': 'timer_set', 'duration': None}, 'Um, ten', True)
        self.assertEqual(result['intent'], 'timer_duration')
        self.assertIsNone(result['seconds'])

    def test_ambiguous_or_invented_duration_cannot_be_used(self):
        for extracted, spoken in [('ten minutes', 'set a timer for ten'),
                                  ('five minutes', 'set a timer for five minutes or an hour'),
                                  ('ten', 'set a timer for ten'),
                                  ('ten minutes', 'set a timer for five to ten minutes'),
                                  ('ten minutes', 'set a timer for about ten minutes'),
                                  ('ten minutes', 'set a timer for ten minutes or so'),
                                  ('ten minutes', 'set a timer for one hundred ten minutes'),
                                  ('ten minutes', 'set a timer for minus ten minutes'),
                                  ('ten minutes', 'set a timer for ten minutes, then ten more'),
                                  ('ten minutes', 'set a timer for ten minutes plus five'),
                                  ('5 minutes', 'set a timer for 5 minutes not 10'),
                                  ('ten minutes', 'set a timer for at least ten minutes'),
                                  ('ten minutes', 'set a timer for ten minutes give or take'),
                                  ('70 hours', 'set a timer for 70 hours')]:
            with self.subTest(extracted=extracted, spoken=spoken):
                self.assertIsNone(parse_timer({'intent': 'timer_set', 'duration': extracted}, spoken, False)['seconds'])
        self.assertIsNone(parse_timer({'intent': 'timer_duration', 'duration': '10 minutes'}, '10 minutes', False))


    def test_last_stated_duration_wins_even_if_model_extracted_the_first(self):
        for speech, first, seconds in [
            ('Set a timer for ten minutes. No, fifteen', 'ten minutes', 900),
            ('Set a timer for ten minutes. Actually fifteen.', 'ten minutes', 900),
            ('Set a timer for ten minutes, wait, fifteen', 'ten minutes', 900),
            ('Set a timer for ten minutes, I mean fifteen', 'ten minutes', 900),
            ('Set a ten-minute timer. No, fifteen.', 'ten-minute', 900),
            ('Set a timer for ten minutes. No, fifteen. Thanks.', 'ten minutes', 900),
            ('Set a timer for ten minutes, no wait, fifteen', 'ten minutes', 900),
            ('Set a timer for ten minutes — no, fifteen', 'ten minutes', 900),
            ('Set a timer for ten minutes, make it fifteen', 'ten minutes', 900),
            ('Set a timer for ten minutes, no, make it fifteen', 'ten minutes', 900),
            ('Set a timer for ten minutes, no, make it a fifteen-minute timer', 'ten minutes', 900),
            ('Set a timer for ten minutes. No, set a timer for fifteen minutes.', 'ten minutes', 900),
            ('Set a timer for ten minutes. Fifteen minutes.', 'ten minutes', 900),
            ('Set a timer for ten minutes. Fifteen.', 'ten minutes', 900),
            ('Set a timer for ten minutes, fifteen minutes.', 'ten minutes', 900),
            ('Set a timer for ten minutes fifteen minutes', 'ten minutes', 900),
            ('Set a timer for ten minutes. Wait, fifteen seconds.', 'ten minutes', 15),
            ('Set a timer for ten minutes. No, fifteen, actually twenty.', 'ten minutes', 1200),
            ('Set a timer for ten minutes. No, five seconds. I mean fifteen.', 'ten minutes', 15),
            ('Set a timer for one hour and twenty minutes. Actually 30 minutes.', 'one hour and twenty minutes', 1800),
            ('Set a timer for ten. Actually five minutes.', 'ten', 300),
        ]:
            with self.subTest(speech=speech):
                for extraction in (first, None):
                    value = {'intent': 'timer_set', 'duration': extraction}
                    self.assertEqual(parse_timer(value, speech, False),
                                     {'intent': 'timer_set', 'owner_turn': speech, 'seconds': seconds})

    def test_unresolved_correction_never_uses_older_duration(self):
        for first, speech in [
            ('ten minutes', 'Set a timer for ten minutes. No, fifteen or twenty.'),
            ('ten minutes', 'Set a timer for ten minutes. Wait, a little longer.'),
            ('ten minutes', 'Set a timer for ten minutes. Actually…'),
            ('ten minutes', 'Set a timer for ten minutes, wait or fifteen'),
            ('an hour', 'Set a timer for an hour fifteen'),
            ('3 minutes', 'Set a timer for 3 minutes 30'),
            ('a minute', 'Set a timer for a minute thirty'),
            ('two hours', 'Set a timer for two hours fifteen'),
            ('one hour twenty minutes', 'Set a timer for one hour twenty minutes. Actually fifteen.'),
            ('ten minutes', 'Set a timer for ten minutes, the pasta takes fifteen to cook'),
            ('ten minutes', 'Set a timer for almost ten minutes.'),
        ]:
            with self.subTest(speech=speech):
                value = {'intent': 'timer_set', 'duration': first}
                self.assertIsNone(parse_timer(value, speech, False)['seconds'])

    def test_the_owner_can_reaffirm_cancellation_later_in_the_same_turn(self):
        speech = "Don’t cancel the timer. Actually, cancel it."
        self.assertEqual(parse_timer({'intent': 'timer_cancel'}, speech, False),
                         {'intent': 'timer_cancel', 'owner_turn': speech})

    def test_retracted_mutations_are_no_ops_even_if_model_proposed_the_action(self):
        for kind, speech in [
            ('timer_cancel', "cancel the timer. No, don't"),
            ('timer_cancel', 'Cancel the timer. Actually, leave it running.'),
            ('timer_cancel', 'Cancel the timer, wait.'),
            ('timer_cancel', 'Cancel the timer. I changed my mind.'),
            ('timer_cancel', 'Cancel the timer. No.'),
            ('timer_cancel', 'Do not cancel the timer.'),
            ('timer_cancel', 'Cancel the timer. No, set it for 20 minutes.'),
            ('timer_set', 'Set a timer for ten minutes, no, never mind.'),
            ('timer_set', 'Do not set a timer for ten minutes.'),
        ]:
            with self.subTest(speech=speech):
                value = {'intent': kind, 'duration': 'ten minutes'}
                self.assertEqual(parse_timer(value, speech, False),
                                 {'intent': 'timer_keep', 'owner_turn': speech})


class TimerTransportTests(AioHTTPTestCase):
    device = {'Authorization': 'Bearer test-device'}
    path = '/v1/fish/sessions/fish'

    async def get_application(self):
        app = create_app({'ATTENTION_DB': ':memory:', 'DEVICE_TOKEN': 'test-device',
                          'FISH_CALLBACK_KEY': 'test-callback', 'FISH_NAVIGATION_DELIVERY_SECONDS': 1})
        self.trial = app['fish_trial']
        self.trial.db.execute(
            'INSERT INTO fish_sessions(id,native_id,fish_id,expires,navigation_version,timer_version) VALUES(?,?,?,?,1,1)',
            ('bridge', 'native', 'fish', time.time()+60))
        self.trial.db.commit()
        self.callback_server = TestServer(self.trial.callback_app())
        await self.callback_server.start_server()
        return app

    async def asyncTearDown(self):
        await super().asyncTearDown()
        await self.callback_server.close()

    async def callback(self, text):
        async with ClientSession() as client, client.post(
            self.callback_server.make_url('/v1/chat/completions'),
            headers={'Authorization': 'Bearer test-callback'},
            json={'session_id': 'fish', 'fishaudio_extra_body': {'bridge_session': 'bridge'},
                  'messages': [{'role': 'user', 'content': text}]}
        ) as response:
            self.assertEqual(response.status, 200)
            event = (await response.text()).splitlines()[0].removeprefix('data: ')
            return json.loads(event)['choices'][0]['delta']['content']

    async def poll(self):
        response = await self.client.get(self.path+'/results', headers=self.device)
        self.assertEqual(response.status, 200)
        return await response.json()

    async def post(self, body, route='timers'):
        response = await self.client.post(self.path+'/'+route, headers=self.device, json=body)
        return response.status

    async def offer(self, text):
        task = asyncio.create_task(self.callback(text))
        for _ in range(50):
            result = await self.poll()
            if result['timers']:
                self.assertFalse(result['navigation'] or result['weather'] or result['reminders'])
                verdict, = result['timers']
                self.assertEqual(verdict['owner_turn'], text)
                return task, verdict
            await asyncio.sleep(0.01)
        await task
        self.fail('The phone did not receive the timer verdict')

    @patch('fish_trial.ask_model', new_callable=AsyncMock)
    async def test_one_claim_and_spoken_receipt_for_each_action(self, model):
        for kind, words, receipt in (
            ('timer_set', 'Set a ten-minute timer', 'Timer set for ten minutes.'),
            ('timer_query', 'How long is left?', 'Nine minutes left.'),
            ('timer_cancel', 'Cancel the timer', 'Timer cancelled.'),
        ):
            model.return_value = json.dumps({'intent': kind, 'duration': 'ten-minute'})
            task, verdict = await self.offer(words)
            self.assertEqual(verdict['intent'], kind)
            if kind == 'timer_set':
                self.assertEqual(verdict['seconds'], 600)
            claim = {'id': verdict['id']}
            self.assertEqual(await self.post({**claim, 'answer': receipt}), 409)
            self.assertEqual(await self.post(claim, 'navigation/ack'), 409)
            self.assertEqual(sorted(await asyncio.gather(self.post(claim), self.post(claim))), [204, 409])
            self.assertEqual(await task, '')
            self.assertEqual(await self.post({**claim, 'answer': receipt}), 204)
            marker, = (await self.poll())['ready']
            self.assertEqual(await self.callback(marker), receipt)

    @patch('fish_trial.ask_model', new_callable=AsyncMock)
    async def test_ambiguity_asks_once_and_the_heard_question_allows_a_followup(self, model):
        model.return_value = '{"intent":"timer_set","duration":"ten"}'
        task, verdict = await self.offer('Set a timer for ten')
        self.assertIsNone(verdict['seconds'])
        claim = {'id': verdict['id']}
        self.assertEqual(await self.post(claim), 204)
        await task
        question = 'How long should I set the timer for?'
        self.assertEqual(await self.post({**claim, 'answer': question, 'clarifying': True}), 204)
        marker, = (await self.poll())['ready']
        self.assertEqual(await self.callback(marker), question)
        model.return_value = '{"intent":"timer_duration","duration":"ten minutes"}'
        task, verdict = await self.offer('Ten minutes')
        self.assertIn('"pending_timer_duration": true', model.await_args.args[2])
        self.assertEqual(verdict['seconds'], 600)
        claim = {'id': verdict['id']}
        self.assertEqual(await self.post(claim), 204)
        await task
        self.assertEqual(await self.post({**claim, 'answer': question, 'clarifying': True}), 400)

    @patch('fish_trial.ask_model', new_callable=AsyncMock)
    async def test_corrected_set_and_retracted_cancel_offer_safe_device_verdicts(self, model):
        for model_result, speech, expected, seconds in [
            ({'intent': 'timer_set', 'duration': 'ten minutes'},
             'Set a timer for ten minutes. No, fifteen', 'timer_set', 900),
            ({'intent': 'timer_cancel'}, "cancel the timer. No, don't", 'timer_keep', None),
        ]:
            model.return_value = json.dumps(model_result)
            task, verdict = await self.offer(speech)
            self.assertEqual(verdict['intent'], expected)
            self.assertEqual(verdict.get('seconds'), seconds)
            self.assertEqual(await self.post({'id': verdict['id']}), 204)
            self.assertEqual(await task, '')
