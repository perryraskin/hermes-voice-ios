import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from fish_events import FishSpeech
from voice_lights import HomeLights, Light, validate_plan


LEFT = 'switch.living_room_lamp_l'
RIGHT = 'switch.living_room_lamp_r'
BED = 'light.master_bedroom_lamp'
BARS = 'light.tv_light_bars'


class LightIntentTests(unittest.TestCase):
    catalog = [
        Light(BED, 'Bedroom Light', 'Bedroom', 'on', ('rgb',), 40),
        Light(LEFT, 'Reading Lamp', 'Living Room', 'off', ()),
    ]

    def plan(self, action, entities, **values):
        return validate_plan(dict(intent='lights', action=action, entities=entities, **values), self.catalog)

    def test_entity_ids_and_operation_are_strict(self):
        for ids in ([], [BED, BED], [BED, 'switch.hot_plate'], ['light.all'], ['lock.front_door'],
                    ['automation.anything'], [{'entity_id': BED}], 'all'):
            self.assertEqual(self.plan('off', ids)['action'], 'unsupported')
        self.assertEqual(self.plan('toggle', [BED])['action'], 'unsupported')
        self.assertEqual(self.plan('off', [BED, LEFT])['entities'], [BED, LEFT])

    def test_service_values_and_capabilities_are_strict(self):
        for pct in (True, -1, 101, '20', 1.5, None):
            self.assertEqual(self.plan('brightness', [BED], brightness_pct=pct)['action'], 'unsupported')
        self.assertEqual(self.plan('brightness', [LEFT], brightness_pct=50)['action'], 'unsupported')
        for rgb in ([0, 0, 256], [1, 2], ['1', 2, 3], [True, 2, 3]):
            self.assertEqual(self.plan('color', [BED], rgb_color=rgb)['action'], 'unsupported')
        self.assertEqual(self.plan('color', [LEFT], rgb_color=[0, 0, 255])['action'], 'unsupported')
        self.assertEqual(self.plan('color', [BED], rgb_color=[10, 20, 30])['rgb_color'], [10, 20, 30])

    def test_refusals_cannot_carry_entities(self):
        for action in ('schedule', 'unsupported', 'cancel'):
            self.assertEqual(self.plan(action, [BED]), {'intent': 'lights', 'action': action})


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
            self.states[key]['attributes']['supported_color_modes'] = ['brightness', 'rgb']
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
            if 'rgb_color' in target:
                self.states[entity]['attributes']['rgb_color'] = target['rgb_color']
        return web.json_response([])

    async def act(self, action, entities, current=lambda: True, **fields):
        return await self.ha.answer(dict(intent='lights', action=action, entities=entities, **fields), current)

    async def test_mixed_domain_room_brightness_color_and_state(self):
        answer, changed = await self.act('off', [LEFT, RIGHT, BARS])
        self.assertEqual(answer, '3 lights: off.')
        self.assertEqual(set(changed), {LEFT, RIGHT, BARS})
        self.assertCountEqual(self.writes, [('light', 'turn_off', {'entity_id': [BARS]}),
                                            ('switch', 'turn_off', {'entity_id': [LEFT, RIGHT]})])
        self.assertIn('30 percent', (await self.act('brightness', [BARS], brightness_pct=30))[0])
        self.assertEqual(self.writes[-1], ('light', 'turn_on', {'entity_id': [BARS], 'brightness_pct': 30}))
        self.assertIn('Changed the color', (await self.act('color', [BARS], rgb_color=[0,0,255]))[0])
        self.assertEqual(self.writes[-1], ('light', 'turn_on', {'entity_id': [BARS], 'rgb_color': [0,0,255]}))
        self.assertIn('on', (await self.act('state', [BARS]))[0])
        self.assertEqual(len(self.writes), 4)

    async def test_live_snapshot_uses_safe_group_members_and_discovery(self):
        catalog = {light.entity_id: light.model_data() for light in await self.ha.snapshot()}
        self.assertEqual(set(catalog), {LEFT, RIGHT, BED, BARS})
        self.assertIn('Every Light', catalog[LEFT]['groups'])
        self.assertEqual(catalog[BARS]['area'], 'Living Room')

    async def test_new_native_fixture_is_available_without_configuration(self):
        entity = 'light.study_floor_light'
        self.states[entity] = dict(entity_id=entity, state='off',
                                   attributes={'friendly_name': 'Study Floor Light'})
        self.entries.append(dict(entity_id=entity, device_id='lamp', platform='test'))
        self.assertIn(entity, {light.entity_id for light in await self.ha.snapshot()})
        _, changed = await self.act('on', [entity])
        self.assertEqual(changed, [entity])

    async def test_forbidden_devices_are_never_called_even_mixed_with_allowed_entities(self):
        for key in ('switch.hot_plate', 'switch.desk_lamp', 'switch.ep40_lamp', 'switch.living_room_lamp_l_led',
                    'lock.front_door', 'light.all_devices', 'automation.living_room_apple_tv_video_lamps',
                    'camera.driveway', 'climate.living_room'):
            await self.act('on', [BED, key])
        self.assertEqual(self.writes, [])

    async def test_final_eligibility_rechecked_after_discovery(self):
        await self.act('on', [BED], current=lambda: False)
        self.assertEqual(self.writes, [])

    async def test_stale_snapshot_permissions_are_rechecked_before_writing(self):
        original = await self.ha.snapshot(max_age=2)
        self.entries = [entry for entry in self.entries if entry['entity_id'] != BED]
        self.assertIs(await self.ha.snapshot(max_age=2), original)
        self.assertIn(BED, {light.entity_id for light in original})
        await self.act('on', [BED])
        self.assertEqual(self.writes, [])
        self.assertNotIn(BED, {light.entity_id for light in await self.ha.snapshot()})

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
            speech = 'Could you light up both lamps in the living room?'
            body = {'session_id': 'fish-session', 'fishaudio_extra_body': {'bridge_session': 'bridge'},
                    'messages': [{'role': 'user', 'content': speech}]}

            def provider_speech(_):
                history = [turn for turn in body['messages'] if not turn['content'].startswith('[Hermes result ')]
                number = len(history)
                return FishSpeech(f'{number:064x}', number, float(number), None, history)

            callback.provider_speech = AsyncMock(side_effect=provider_speech)
            ack_path = '/v1/fish/sessions/fish-session/lights/ack'
            results_path = '/v1/fish/sessions/fish-session/results'
            persisted = asyncio.Event()
            original = callback.navigation_delivery

            async def deliver(*args, **kwargs):
                persisted.set()
                return await original(*args, **kwargs)

            verdict = json.dumps(dict(intent='lights', action='on', entities=[LEFT, RIGHT]))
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
                        self.assertIn('2 lights: on.', await response.text())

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

                    clarification = await answer_turn('The other lights',
                        dict(intent='lights', action='question', question='Which room?'))
                    self.assertIn('Which room?', clarification)
                    self.assertEqual(len(self.writes), 1)

                    scheduled = await answer_turn('At 7 p.m., turn off the living room',
                                                   dict(intent='lights', action='schedule'))
                    self.assertIn("I can't schedule lights yet.", scheduled)
                    self.assertEqual(len(self.writes), 1)

                    receipt = await answer_turn('Actually turn those back off',
                                                 dict(intent='lights', action='off', entities=[LEFT, RIGHT]))
                    self.assertIn('2 lights: off.', receipt)
                    self.assertEqual(self.writes[-1], ('switch', 'turn_off', {'entity_id': [LEFT, RIGHT]}))
                    prompt = classifier.call_args.args[2]
                    context = json.loads(prompt.split('\n\n')[-1])
                    self.assertEqual(context['lighting_changes'][-1]['changed'], [LEFT, RIGHT])
                    self.assertNotIn('switch.hot_plate', prompt)
