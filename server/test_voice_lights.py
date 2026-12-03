import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from voice_lights import HomeLights, parse_lights


LEFT = 'switch.living_room_lamp_l'
RIGHT = 'switch.living_room_lamp_r'
BED = 'light.master_bedroom_lamp'
BARS = 'light.tv_light_bars'


class LightIntentTests(unittest.TestCase):
    WRITE_VARIANTS = (
        dict(intent='lights', action='on', target='bedroom lamp'),
        dict(intent='lights', action='off', target='bedroom lamp'),
        dict(intent='lights', action='dim', target='bedroom lamp', percent=40),
    )
    SCHEDULES = (
        'At 7 p.m., turn on the bedroom lamp', 'At 7pm turn on the bedroom lamp',
        'At ten thirty turn off the bedroom lamp', 'At nine turn off the bedroom lamp',
        'Turn on the bedroom lamp in ten minutes', 'Turn on the bedroom lamp in 10 minutes',
        'Turn off the bedroom lamp at ten thirty', 'Wait five minutes then turn off the bedroom lamp',
        'Give it ten minutes and turn off the bedroom lamp', 'Every night turn on the bedroom lamp',
        'Every morning, turn on the bedroom lamp', 'Each evening turn on the bedroom lamp',
        'At sunset turn on the bedroom lamp', 'At dusk turn on the bedroom lamp',
        'At bedtime turn on the bedroom lamp', 'At half six turn on the bedroom lamp',
        'In the morning turn on the bedroom lamp', 'In the evening turn on the bedroom lamp',
        'Monday turn on the bedroom lamp', 'Friday, turn on the bedroom lamp',
        'Saturday morning, turn on the bedroom lamp', 'Tonite turn on the bedroom lamp',
        'Overnight turn on the bedroom lamp', 'Soon turn on the bedroom lamp',
        'Sometime turn on the bedroom lamp', 'Every night, dim the bedroom lamp to 40 percent',
        'Turn off the bedroom lamp tonight', 'Tomorrow after breakfast turn off the bedroom lamp',
        'Next Thursday at dinner turn on the bedroom lamp', 'Turn off the bedroom lamp at quarter to midnight',
        'Turn off the bedroom lamp in an hour', 'Turn off the bedroom lamp until six',
        'Turn off the bedroom lamp for a bit', 'Dim the bedroom lamp over ten minutes',
    )
    UNSAFE = (
        'Turn on the bedroom lamp, no, the living room', 'Turn on the bedroom lamp, wait, the kitchen',
        'Turn on the bedroom lamp, the living room instead', 'Turn on the bedroom lamp, oh, make it the kitchen',
        'Turn on the bedroom lamp, scratch that, the kitchen', 'Turn on the bedroom lamp. Actually, don’t.',
        'Turn on the bedroom lamp, I mean turn off the bedroom lamp', 'Dim the bedroom lamp to 30 percent, no, 40 percent',
        'Lock the front door and turn on the bedroom lamp', 'Lock the door, turn off the bedroom lamp',
        'Unlock the front door. Turn on the bedroom lamp', 'Unlock the door, dim the bedroom lamp to 40 percent',
        'Switch on the porch; turn off the bedroom lamp', 'Turn on the bedroom lamp as well as the hot plate',
        'Turn on the bedroom lamp and then turn it back off', 'Porch on, bedroom lamp off',
        'Dim the kitchen light to 30 percent and the bedroom lamp to 40 percent',
        '“Turn on the bedroom lamp”', '"Turn off the bedroom lamp"', 'He said turn on the bedroom lamp',
        'She told me to turn off the bedroom lamp', 'The phrase was turn on the bedroom lamp',
        'Remind me to turn on the bedroom lamp', 'What if I turn on the bedroom lamp',
        'Should I turn on the bedroom lamp', 'Maybe turn on the bedroom lamp',
        'When I get home turn off the bedroom lamp', 'If it gets dark turn on the bedroom lamp',
        'Is it possible to turn on the bedroom lamp', 'Can you turn on the bedroom lamp?',
        'Can you turn on the bedroom lamp', 'Is the bedroom lamp on?',
        'Don’t turn on the bedroom lamp', 'Do not turn on the bedroom lamp',
        'Never turn off the bedroom lamp', 'Turn on the bedroom lamp, not the other one',
        'Raise the bedroom lamp 40 percent', 'Lower the bedroom lamp by 40 percent',
        'Dim the bedroom lamp slowly', 'Turn off the bedroom lamp, no rush',
        'Turn on the living room lamps. Thanks, no rush',
    )

    def test_schedules_speak_a_refusal_even_if_classifier_labels_them_as_immediate(self):
        for speech in self.SCHEDULES:
            for value in (*self.WRITE_VARIANTS, dict(intent='lights', action='schedule')):
                with self.subTest(speech=speech, action=value['action']):
                    self.assertEqual(parse_lights(value, speech)['action'], 'schedule')

    def test_other_non_plain_turns_never_authorize_writes_even_with_a_bad_model_verdict(self):
        for speech in self.UNSAFE:
            for value in self.WRITE_VARIANTS:
                with self.subTest(speech=speech, action=value['action']):
                    self.assertIn(parse_lights(value, speech)['action'], ('unsupported', 'schedule', 'cancel'))

    def test_timed_porch_request_cannot_write_even_when_the_target_and_action_match(self):
        value = dict(intent='lights', action='on', target='porch light')
        self.assertEqual(parse_lights(value, 'Turn on the porch light at seven')['action'], 'schedule')
        self.assertEqual(parse_lights(value, 'At seven turn on the porch light')['action'], 'schedule')

    def test_model_target_cannot_hide_a_second_clause_or_temporal_suffix(self):
        for target in ('bedroom lamp and the hallway lamp', 'bedroom lamp not the kitchen',
                       'bedroom lamp at midnight', 'bedroom lamp seven p.m.'):
            with self.subTest(target=target):
                self.assertNotEqual(parse_lights(dict(intent='lights', action='on', target=target),
                                                 'Turn on the ' + target)['action'], 'on')

    def test_plain_commands_must_agree_with_model_action_and_target(self):
        for speech, action, target in (
                ('Turn on the bedroom lamp', 'on', 'bedroom lamp'),
                ('Please turn off the living room lamps.', 'off', 'living room lamps'),
                ('Switch the bedroom lamp off', 'off', 'bedroom lamp'),
                ('Turn the TV light bars on now', 'on', 'TV light bars')):
            with self.subTest(speech=speech):
                value = dict(intent='lights', action=action, target=target)
                self.assertEqual(parse_lights(value, speech)['action'], action)
                self.assertEqual(parse_lights(dict(value, target='living room'), speech)['action'], 'unsupported')
                self.assertEqual(parse_lights(dict(value, action='off' if action == 'on' else 'on'),
                                              speech)['action'], 'unsupported')

    def test_dim_is_absolute_and_matches_the_spoken_level(self):
        value = dict(intent='lights', action='dim', target='TV light bars', percent=35)
        for speech in ('Dim the TV light bars to thirty-five percent', 'Set the TV light bars to 35%'):
            self.assertEqual(parse_lights(value, speech)['percent'], 35)
        for level in (-1, 101, True, '35', None, 40):
            self.assertEqual(parse_lights(dict(value, percent=level),
                                          'Dim the TV light bars to 35 percent')['action'], 'unsupported')

    def test_bare_selection_or_assent_cannot_authorize_a_write(self):
        for speech in ('the left one', 'both', 'yes', 'the living room'):
            self.assertEqual(parse_lights(dict(intent='lights', action='on', target=speech, choice=True),
                                          speech)['action'], 'unsupported')

    def test_status_remains_read_only(self):
        value = dict(intent='lights', action='state', target='bedroom lamp')
        self.assertEqual(parse_lights(value, 'Tell me if the bedroom lamp is on')['action'], 'state')


class HomeLightsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.writes = []
        self.devices = [
            {'id': 'lamp', 'model': 'HS105'},
            {'id': 'strip', 'model': 'EP40A'},
            {'id': 'bars', 'area_id': 'living'},
        ]
        names = {
            LEFT: 'Living Room Lamp (L)', RIGHT: 'Living Room Lamp (R)',
            BED: 'Master Bedroom Lamp', BARS: 'TV Light Bars',
            'switch.hot_plate': 'Hot Plate',
            'switch.living_room_lamp_l_led': 'Living Room Lamp LED',
            'switch.ep40_lamp': 'Desk Lamp',
            'switch.desk_lamp': 'Desk Lamp',
            'lock.front_door': 'Front Door Lamp',
            'automation.living_room_apple_tv_video_lamps': 'Living Room Lamps',
            'light.all_devices': 'Every Light',
        }
        self.states = {key: dict(entity_id=key, state='off', attributes={'friendly_name': name})
                       for key, name in names.items()}
        for key in (BED, BARS):
            self.states[key]['attributes']['supported_color_modes'] = ['brightness']
        self.states['light.all_devices']['attributes']['entity_id'] = [LEFT]
        self.entries = [dict(entity_id=k, device_id='strip' if 'ep40' in k else 'bars' if k == BARS else 'lamp',
                             platform='group' if k == 'light.all_devices' else 'test') for k in names]
        app = web.Application()
        app.router.add_get('/api/websocket', self.websocket)
        app.router.add_get('/api/states/{entity}', self.state)
        app.router.add_post('/api/services/{domain}/{action}', self.service)
        self.server = TestServer(app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.config = {
            'FISH_LIGHTS_HA_URL': str(self.server.make_url('/')).rstrip('/'),
            'FISH_LIGHTS_HA_TOKEN': 'test',
            'FISH_LIGHTS_LAMP_SWITCHES': [LEFT, RIGHT, 'switch.hot_plate',
                                         'switch.living_room_lamp_l_led', 'switch.ep40_lamp'],
        }
        self.ha = HomeLights(self.config)

    async def websocket(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({'type': 'auth_required'})
        auth = await ws.receive_json()
        self.assertEqual(auth, {'type': 'auth', 'access_token': 'test'})
        await ws.send_json({'type': 'auth_ok'})
        async for message in ws:
            command = message.json()
            result = {
                'get_states': list(self.states.values()),
                'config/entity_registry/list': self.entries,
                'config/device_registry/list': self.devices,
                'config/area_registry/list': [{'area_id': 'living', 'name': 'Living Room'}],
            }[command['type']]
            await ws.send_json({'id': command['id'], 'type': 'result', 'success': True, 'result': result})
        return ws

    async def state(self, request):
        return web.json_response(self.states[request.match_info['entity']])

    async def service(self, request):
        self.assertEqual(request.headers['Authorization'], 'Bearer test')
        target = await request.json()
        action, domain = request.match_info['action'], request.match_info['domain']
        self.writes.append((domain, action, target))
        for entity in target['entity_id']:
            self.states[entity]['state'] = 'on' if action == 'turn_on' else 'off'
            if 'brightness_pct' in target:
                self.states[entity]['attributes']['brightness'] = round(target['brightness_pct'] * 255 / 100)
        return web.json_response([])

    async def act(self, action, target, **fields):
        return await self.ha.answer(dict(action=action, target=target, **fields), lambda: True)

    async def test_on_off_dim_and_state(self):
        self.assertIn('on', (await self.act('on', 'living room lamps')))
        self.assertEqual(self.writes[-1], ('switch', 'turn_on', {'entity_id': [LEFT, RIGHT]}))
        self.assertIn('off', (await self.act('off', 'bedroom lamp')))
        self.assertEqual(self.writes[-1], ('light', 'turn_off', {'entity_id': [BED]}))
        self.assertIn('30 percent', (await self.act('dim', 'TV light bars', percent=30)))
        self.assertEqual(self.writes[-1], ('light', 'turn_on', {'entity_id': [BARS], 'brightness_pct': 30}))
        self.assertIn('on', (await self.act('state', 'TV light bars')))
        self.assertEqual(len(self.writes), 3)

    async def test_room_and_noun_can_be_spoken_in_either_order(self):
        answer = await self.act('state', 'the lights in the bedroom')
        self.assertIn('Master Bedroom Lamp', answer)
        self.assertEqual(self.writes, [])

    async def test_bare_selection_without_a_new_command_cannot_choose_a_light(self):
        for target in ('the left one', 'the one on the right', 'both'):
            answer = await self.act('on', target)
            self.assertIn('Which light?', answer)
        self.assertEqual(self.writes, [])

    async def test_ambiguous_and_unknown_ask_without_writes(self):
        for target in ('living room lamp', 'the lights', 'kitchen light'):
            answer = await self.act('on', target)
            self.assertIn('Which light?', answer)
        self.assertEqual(self.writes, [])

    async def test_forbidden_devices_are_never_called(self):
        for target in ('Hot Plate', 'Desk Lamp', 'Living Room Lamp LED', 'Front Door Lamp',
                       'Every Light', 'switch.hot_plate', 'automation.living_room_apple_tv_video_lamps'):
            await self.act('on', target)
        self.assertEqual(self.writes, [])

    async def test_final_eligibility_rechecked_after_discovery(self):
        await self.ha.answer(dict(action='on', target='bedroom lamp'), lambda: False)
        self.assertEqual(self.writes, [])

    async def test_callback_only_offers_and_device_claim_runs_exactly_once(self):
        from app import create_app
        from fish_trial import FishTrial

        with tempfile.TemporaryDirectory() as directory:
            config = {**self.config, 'ATTENTION_DB': ':memory:', 'DEVICE_TOKEN': 'device-test',
                      'FISH_CALLBACK_KEY': 'callback-test',
                      'FISH_TRIAL_DB': str(Path(directory) / 'fish.db')}
            app = create_app(config)
            db = app['fish_trial'].db
            db.execute(
                'INSERT INTO fish_sessions(id,native_id,fish_id,expires,ended,navigation_version,lights_version) '
                'VALUES(?,?,?,?,?,?,?)', ('bridge', 'owner', 'fish-session', time.time()+60, 0, 1, 2)
            )
            db.commit()
            callback = FishTrial(config)
            device_token = {'Authorization': 'Bearer device-test'}
            callback_token = {'Authorization': 'Bearer callback-test'}
            speech = 'Turn on the living room lamps'
            body = {'session_id': 'fish-session', 'fishaudio_extra_body': {'bridge_session': 'bridge'},
                    'messages': [{'role': 'user', 'content': speech}]}
            ack_path = '/v1/fish/sessions/fish-session/lights/ack'
            results_path = '/v1/fish/sessions/fish-session/results'
            persisted = asyncio.Event()
            original = callback.navigation_delivery

            async def deliver(*args, **kwargs):
                persisted.set()
                return await original(*args, **kwargs)

            verdict = json.dumps(dict(intent='lights', action='on', target='living room lamps'))
            async with TestServer(app) as device, TestServer(callback.callback_app()) as public, ClientSession() as http:
                with patch('fish_trial.ask_model', return_value=verdict) as classifier, \
                        patch.object(callback, 'navigation_delivery', deliver):
                    offer = asyncio.create_task(http.post(public.make_url('/v1/chat/completions'),
                                                          headers=callback_token, json=body))
                    await asyncio.wait_for(persisted.wait(), 2)
                    async with http.get(device.make_url(results_path), headers=device_token) as response:
                        results = await response.json()
                    self.assertEqual(results['navigation'], [])
                    self.assertEqual(results['lights'][0]['owner_turn'], speech)
                    digest = results['lights'][0]['id']
                    self.assertEqual(self.writes, [])
                    async with http.post(device.make_url(ack_path), headers=callback_token, json={'id': digest}) as response:
                        self.assertEqual(response.status, 401)
                    async with http.post(public.make_url(ack_path), headers=device_token, json={'id': digest}) as response:
                        self.assertEqual(response.status, 404)

                    async def claim():
                        async with http.post(device.make_url(ack_path), headers=device_token, json={'id': digest}) as response:
                            return response.status

                    db.execute("UPDATE fish_sessions SET lights_version=1")
                    db.commit()
                    self.assertEqual(await claim(), 410)
                    db.execute("UPDATE fish_sessions SET lights_version=2")
                    db.commit()
                    self.assertEqual(sorted(await asyncio.gather(claim(), claim())), [204, 409])
                    self.assertEqual(self.writes, [('switch', 'turn_on', {'entity_id': [LEFT, RIGHT]})])
                    async with await offer as response:
                        self.assertEqual(response.status, 200)
                    async with http.get(device.make_url(results_path), headers=device_token) as response:
                        results = await response.json()
                    self.assertEqual(results['lights'], [])
                    self.assertEqual(len(results['ready']), 1)
                    body['messages'].append({'role': 'user', 'content': results['ready'][0]})
                    async with http.post(public.make_url('/v1/chat/completions'),
                                         headers=callback_token, json=body) as response:
                        self.assertIn('living room lamps: on.', await response.text())

                    async def answer_turn(speech, value):
                        persisted.clear()
                        classifier.return_value = json.dumps(value)
                        body['messages'].append({'role': 'user', 'content': speech})
                        offered = asyncio.create_task(http.post(public.make_url('/v1/chat/completions'),
                                                                headers=callback_token, json=body))
                        await asyncio.wait_for(persisted.wait(), 2)
                        async with http.get(device.make_url(results_path), headers=device_token) as response:
                            lights = (await response.json())['lights']
                        async with http.post(device.make_url(ack_path), headers=device_token,
                                             json={'id': lights[0]['id']}) as response:
                            self.assertEqual(response.status, 204)
                        async with await offered as response:
                            self.assertEqual(response.status, 200)
                        async with http.get(device.make_url(results_path), headers=device_token) as response:
                            marker, = (await response.json())['ready']
                        body['messages'].append({'role': 'user', 'content': marker})
                        async with http.post(public.make_url('/v1/chat/completions'),
                                             headers=callback_token, json=body) as response:
                            return await response.text()

                    clarification = await answer_turn('Turn off the living room lamp',
                                                       dict(intent='lights', action='off', target='living room lamp'))
                    self.assertIn('Which light', clarification)
                    self.assertEqual(len(self.writes), 1)
                    receipt = await answer_turn('The left one',
                                                 dict(intent='lights', action='off', target='the left one'))
                    self.assertIn('one direct light command', receipt)
                    self.assertEqual(len(self.writes), 1)

                    scheduled = await answer_turn('At 7 p.m., turn off the living room lamp left',
                                                   dict(intent='lights', action='off', target='living room lamp left'))
                    self.assertIn("I can't schedule lights yet.", scheduled)
                    self.assertEqual(len(self.writes), 1)

                    corrected = await answer_turn('Turn off the bedroom lamp, no, turn off the living room lamp left',
                                                   dict(intent='lights', action='off', target='living room lamp left'))
                    self.assertIn('one direct light command', corrected)
                    self.assertEqual(len(self.writes), 1)

                    receipt = await answer_turn('Turn off the living room lamp left',
                                                 dict(intent='lights', action='off', target='living room lamp left'))
                    self.assertIn('Living Room Lamp (L): off.', receipt)
                    self.assertEqual(self.writes[-1], ('switch', 'turn_off', {'entity_id': [LEFT]}))
