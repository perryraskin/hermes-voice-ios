import asyncio
import json
import time
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession
from aiohttp.test_utils import AioHTTPTestCase, TestServer

from app import create_app
from fish_events import FishSpeech
from voice_weather import WEATHER_UNDELIVERED, parse_weather_intent, direct_fields, direct_reading


class DirectReadingsTests(unittest.TestCase):
    def setUp(self):
        self.input = dict(places=['Honolulu'], period='tomorrow', metrics=['sunset'],
                          direct=True, units=None, time_detail=None)
        self.request = dict(direct_fields=direct_fields(self.input))
        self.data = dict(place='Honolulu', timezone='Pacific/Honolulu',
                         local_now='2026-12-31T23:00:00-10:00',
                         daily_columns=['sunset', 'time'],
                         daily=[['2027-01-02T04:05:00Z', '2027-01-01T00:00:00-10:00']])

    def test_local_day_and_column_order(self):
        self.assertIn('6:05 PM', direct_reading(self.request, [self.data]))

    def test_unqualified_current_fields_and_ranges(self):
        fields = direct_fields(self.input | dict(period='now', metrics=['humidity', 'wind_speed']))
        request = dict(direct_fields=fields)
        current = dict(time=self.data['local_now'], humidity_pct=50, wind_mph=12)
        readings = [self.data | dict(current=current)]
        result = direct_reading(request, readings)
        self.assertIn('50 percent', result)
        self.assertIn('12 miles per hour', result)
        for invalid in (True, None, 110, float('nan')):
            current['humidity_pct'] = invalid
            self.assertIsNone(direct_reading(request, readings))
        current.update(humidity_pct=50, time='2026-12-30T09:00:00Z')
        self.assertIsNone(direct_reading(request, readings))

    def test_custom_requests_and_missing_data_fall_back(self):
        for change in (dict(direct=False), dict(units='UTC'), dict(time_detail='morning'),
                       dict(places=['A', 'B']), dict(metrics=['sunset', 'temperature']),
                       dict(period='weekend'), dict(metrics=[])):
            self.assertIsNone(direct_fields(self.input | change))
        for change in (dict(timezone='Not/AZone'), dict(daily=[]), dict(daily=self.data['daily'] * 2),
                       dict(daily_columns=['time', 'time']), dict(local_now='invalid'),
                       dict(daily=[[None, self.data['daily'][0][1]]])):
            self.assertIsNone(direct_reading(self.request, [self.data | change]))


class WeatherIntentTests(unittest.TestCase):
    def test_places_periods_and_questions(self):
        for period, question, place in (
            ('now', 'forecast', None),
            ('today', 'rain', None),
            ('tonight', 'jacket', 'Miami'),
            ('tomorrow', 'forecast', '  Boston,   MA '),
            ('weekend', 'rain', 'Paris, France'),
        ):
            with self.subTest(period=period):
                intent = {'intent': 'weather', 'place': place, 'period': period, 'question': question}
                expected = {**intent, 'place': ' '.join(place.split()) if place else None}
                self.assertEqual(parse_weather_intent(intent), expected)

    def test_malformed_verdicts_cannot_request_a_lookup(self):
        good = {'intent': 'weather', 'place': None, 'period': 'today', 'question': 'rain'}
        for changes in ({'intent': 'directions'}, {'period': 'yesterday'}, {'period': []},
                        {'question': True}, {'place': 42}, {'place': ' '}, {'place': 'x' * 201}):
            with self.subTest(changes=changes):
                self.assertIsNone(parse_weather_intent({**good, **changes}))


class WeatherTransportTests(AioHTTPTestCase):
    async def get_application(self):
        app = create_app({'ATTENTION_DB': ':memory:', 'DEVICE_TOKEN': 'test-device',
                          'FISH_CALLBACK_KEY': 'test-callback', 'FISH_NAVIGATION_DELIVERY_SECONDS': 0.4})
        self.trial = app['fish_trial']
        self.speech_events = {}
        self.trial.provider_speech = AsyncMock()
        self.trial.db.execute(
            'INSERT INTO fish_sessions(id,native_id,fish_id,expires,navigation_version,weather_version) '
            'VALUES(?,?,?,?,1,1)', ('bridge', 'native', 'fish', time.time()+60)
        )
        self.trial.db.commit()
        self.callback_server = TestServer(self.trial.callback_app())
        await self.callback_server.start_server()
        return app

    async def asyncTearDown(self):
        await super().asyncTearDown()
        await self.callback_server.close()

    path = '/v1/fish/sessions/fish'
    device = {'Authorization': 'Bearer test-device'}
    town_turn = 'Will I need a jacket in Miami tomorrow?'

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

    async def phone_reply(self, body, headers=None):
        response = await self.client.post(self.path+'/weather', headers=headers or self.device, json=body)
        return response.status

    async def test_current_weather_verdict_uses_fish_speech_once_without_a_native_turn(self):
        with patch('fish_trial.ask_model', new_callable=AsyncMock) as model:
            model.return_value = '{"intent":"weather","place":"Miami","period":"tomorrow","question":"jacket"}'
            callback = asyncio.create_task(self.callback(self.town_turn))
            for _ in range(25):
                pending = await self.poll()
                if pending['weather']:
                    break
                await asyncio.sleep(0.01)
            verdict, = pending['weather']
            self.assertEqual(pending['navigation'], [])
            self.assertEqual(verdict['owner_turn'], self.town_turn)
            self.assertEqual(verdict['place'], 'Miami')
            request = {'id': verdict['id']}
            answer = {**request, 'answer': 'Tomorrow in Miami, expect a high of 74 degrees Fahrenheit.'}
            self.assertEqual(await self.phone_reply(request, {'Authorization': 'Bearer bad'}), 401)
            self.assertEqual(await self.phone_reply(answer), 409)
            self.assertEqual(await self.phone_reply(request), 204)
            self.assertEqual(await callback, '')
            self.assertEqual(await self.callback(self.town_turn), '')
            model.assert_awaited_once()
            self.assertEqual(await self.phone_reply(answer), 204)
            self.assertEqual(await self.phone_reply(answer), 204)
            result = await self.poll()
            self.assertEqual(result['weather'], [])
            marker, = result['ready']
            self.assertEqual(await self.callback(marker), answer['answer'])
            self.assertEqual((await self.poll())['ready'], [])
            self.assertEqual(self.trial.db.execute('SELECT count(*) FROM fish_runs').fetchone()[0], 1)

    async def test_a_phone_that_never_acknowledges_gets_a_spoken_failure(self):
        with patch('fish_trial.ask_model', new_callable=AsyncMock,
                   return_value='{"intent":"weather","place":null,"period":"today","question":"rain"}'):
            self.assertEqual(await self.callback('Rain today?'), WEATHER_UNDELIVERED)
        self.assertEqual((await self.poll())['weather'], [])
        self.assertEqual(self.trial.db.execute('SELECT count(*) FROM fish_runs').fetchone()[0], 0)

    async def test_later_turn_withdraws_a_stale_forecast_and_marker(self):
        now = time.time()
        digest = 'a'*64
        verdict = {'intent':'weather', 'place':None, 'period':'now', 'question':'forecast'}
        self.trial.db.execute('INSERT INTO fish_navigation VALUES (?,?,?,?,?,?)',
                              ('bridge', digest, json.dumps(verdict), now, 'delivered', now+10))
        self.trial.db.commit()
        answer = {'id': digest, 'answer': 'It is sunny and 68 degrees Fahrenheit.'}
        self.assertEqual(await self.phone_reply(answer), 204)
        marker, = (await self.poll())['ready']
        self.trial.db.execute('INSERT INTO fish_navigation VALUES (?,?,?,?,?,?)',
                              ('bridge', 'b'*64, None, now, 'pending', 0))
        self.trial.db.commit()
        self.assertEqual((await self.poll())['ready'], [])
        self.assertEqual(await self.phone_reply(answer), 409)
        self.assertEqual(await self.callback(marker), '')
