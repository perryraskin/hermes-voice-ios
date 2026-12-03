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
    def test_an_earlier_target_is_never_used_after_a_correction(self):
        speech = 'Turn on the bedroom lamp, no, the living room'
        wrong = dict(intent='lights', action='on', target='bedroom lamp')
        right = dict(wrong, target='living room')
        self.assertEqual(parse_lights(wrong, speech)['action'], 'clarify')
        self.assertEqual(parse_lights(right, speech)['target'], 'living room')

    def test_a_later_target_requires_a_real_quote(self):
        value = dict(intent='lights', action='on', target='bedroom lamp')
        self.assertEqual(parse_lights(value, 'Turn on the kitchen light')['action'], 'clarify')
        self.assertEqual(parse_lights(value, "Turn on the bedroom lamp. Actually, don't.")['action'], 'clarify')

    def test_a_postfixed_correction_cannot_keep_the_earlier_target(self):
        earlier = dict(intent='lights', action='on', target='bedroom lamp')
        self.assertEqual(parse_lights(earlier, 'Turn on the bedroom lamp, the living room instead')['action'],
                         'clarify')

    def test_bare_side_or_number_correction_never_acts_on_the_first_target(self):
        self.assertEqual(parse_lights(dict(intent='lights', action='on', target='left lamp'),
                                     'Turn on the left lamp, right')['action'], 'clarify')
        self.assertEqual(parse_lights(dict(intent='lights', action='off', target='lamp two'),
                                     'Turn off lamp two, three')['action'], 'clarify')

    def test_unambiguous_level_only_correction_can_keep_the_target(self):
        speech = 'Dim the TV light bars to 30 percent, no, 50 percent'
        result = parse_lights(dict(intent='lights', action='dim', target='TV light bars', percent=50), speech)
        self.assertEqual(result['percent'], 50)

    def test_a_corrected_action_cannot_keep_the_old_direction(self):
        earlier = dict(intent='lights', action='on', target='TV light bars')
        self.assertEqual(parse_lights(earlier, 'Turn on the bedroom lamp, no, turn off the TV light bars')['action'],
                         'clarify')

    def test_unrecognized_model_action_cannot_turn_a_future_request_into_a_write(self):
        value = dict(intent='lights', action='off', target='bedroom lamp')
        for speech in ('Turn on the bedroom lamp in ten minutes',
                       'In 10 minutes turn off the bedroom lamp',
                       'At nine turn off the bedroom lamp',
                       'Wait five minutes then turn off the bedroom lamp',
                       'Give it ten minutes and turn off the bedroom lamp',
                       'When I get home turn off the bedroom lamp'):
            self.assertEqual(parse_lights(value, speech)['action'], 'clarify', speech)

    def test_read_only_wording_cannot_be_misclassified_as_a_write(self):
        value = dict(intent='lights', action='on', target='bedroom lamp')
        self.assertEqual(parse_lights(value, 'Is the bedroom lamp on?')['action'], 'clarify')
        self.assertEqual(parse_lights(dict(value, action='state'),
                                     'Tell me if the bedroom lamp is on')['action'], 'state')

    def test_independent_actions_do_not_get_collapsed_to_the_last_one(self):
        value = dict(intent='lights', action='off', target='TV light bars')
        self.assertEqual(parse_lights(value, 'Turn on the bedroom lamp and turn off the TV light bars')['action'],
                         'clarify')

    def test_non_lighting_action_in_a_compound_request_cannot_trigger_a_write(self):
        value = dict(intent='lights', action='on', target='bedroom lamp')
        self.assertEqual(parse_lights(value, 'Lock the front door and turn on the bedroom lamp')['action'],
                         'clarify')

    def test_brightness_requires_an_absolute_single_target_request(self):
        value = dict(intent='lights', action='dim', target='kitchen light', percent=50)
        for speech in ('Raise the kitchen light 50 percent',
                       'Lower the kitchen light by 50 percent',
                       'Dim the bedroom light to 30 percent, no, lower by 50 percent the kitchen light',
                       'Dim the bedroom light to 30 percent, the kitchen light to 50 percent',
                       'Dim the bedroom light to 30 percent and the kitchen light to 50 percent'):
            self.assertEqual(parse_lights(value, speech)['action'], 'clarify', speech)

    def test_no_rush_is_not_a_target_correction(self):
        value = dict(intent='lights', action='on', target='living room lamps')
        self.assertEqual(parse_lights(value, 'Turn on the living room lamps. Thanks, no rush')['action'], 'on')

    def test_choice_only_inherits_a_spoken_clarification(self):
        value = dict(intent='lights', action='on', target='the left one', choice=True)
        self.assertEqual(parse_lights(value, 'The left one')['action'], 'clarify')
        pending = dict(action='off', scope=[LEFT, RIGHT])
        followup = parse_lights(value, 'The left one', pending)
        self.assertEqual((followup['action'], followup['scope']), ('off', [LEFT, RIGHT]))

    def test_dim_uses_the_spoken_level_including_number_words(self):
        value = dict(intent='lights', action='dim', target='TV light bars', percent=35)
        self.assertEqual(parse_lights(value, 'Dim the TV light bars to thirty-five percent')['percent'], 35)
        self.assertEqual(parse_lights(value, 'Dim the TV light bars to thirty percent')['action'], 'clarify')

    def test_dim_range_and_type(self):
        for level in (-1, 101, True, '30', None):
            value = dict(intent='lights', action='dim', target='TV light bars', percent=level)
            self.assertEqual(parse_lights(value, 'Dim the TV light bars to 30 percent')['action'], 'clarify')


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
        self.assertIn('on', (await self.act('on', 'living room lamps'))[0])
        self.assertEqual(self.writes[-1], ('switch', 'turn_on', {'entity_id': [LEFT, RIGHT]}))
        self.assertIn('off', (await self.act('off', 'bedroom lamp'))[0])
        self.assertEqual(self.writes[-1], ('light', 'turn_off', {'entity_id': [BED]}))
        self.assertIn('30 percent', (await self.act('dim', 'TV light bars', percent=30))[0])
        self.assertEqual(self.writes[-1], ('light', 'turn_on', {'entity_id': [BARS], 'brightness_pct': 30}))
        self.assertIn('on', (await self.act('state', 'TV light bars'))[0])
        self.assertEqual(len(self.writes), 3)

    async def test_room_and_noun_can_be_spoken_in_either_order(self):
        answer, clarify = await self.act('state', 'the lights in the bedroom')
        self.assertFalse(clarify)
        self.assertIn('Master Bedroom Lamp', answer)
        self.assertEqual(self.writes, [])

    async def test_bare_selection_without_offered_choices_cannot_choose_a_global_light(self):
        answer, _ = await self.act('on', 'the left one')
        self.assertEqual(answer, 'Which light did you mean?')
        _, empty_choices = await self.act('on', 'the reading lamp')
        self.assertEqual(empty_choices, [])
        await self.act('on', 'the left one', scope=empty_choices)
        self.assertEqual(self.writes, [])

    async def test_clarification_is_scoped_to_offered_lights(self):
        _, choices = await self.act('on', 'living room lamp')
        self.assertEqual(choices, [LEFT, RIGHT])
        await self.act('on', 'bedroom lamp', scope=choices)
        self.assertEqual(self.writes, [])
        await self.act('on', 'the left one', scope=choices)
        self.assertEqual(self.writes, [('switch', 'turn_on', {'entity_id': [LEFT]})])
        await self.act('off', 'both', scope=choices)
        self.assertEqual(self.writes[-1], ('switch', 'turn_off', {'entity_id': [LEFT, RIGHT]}))

    async def test_ambiguous_and_unknown_ask_without_writes(self):
        for target in ('living room lamp', 'the lights', 'kitchen light'):
            answer, clarify = await self.act('on', target)
            self.assertIsNotNone(clarify, (target, answer))
            self.assertTrue(answer.endswith('?'))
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
                'VALUES(?,?,?,?,?,?,?)', ('bridge', 'owner', 'fish-session', time.time()+60, 0, 1, 1)
            )
            db.commit()
            callback = FishTrial(config)
            device_token = {'Authorization': 'Bearer device-test'}
            callback_token = {'Authorization': 'Bearer callback-test'}
            speech = 'Turn on the bedroom lamp, no, the living room lamps'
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
                                                 dict(intent='lights', action='on', target='the left one', choice=True))
                    self.assertIn('Living Room Lamp (L): off.', receipt)
                    self.assertEqual(self.writes[-1], ('switch', 'turn_off', {'entity_id': [LEFT]}))
                    context = json.loads(classifier.call_args.args[2].split('\n\n')[-1])
                    self.assertEqual(context['pending_lights'], {'action': 'off'})
