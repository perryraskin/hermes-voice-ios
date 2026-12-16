import asyncio
import base64
import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientConnectionError, web
from aiohttp.test_utils import AioHTTPTestCase, TestServer

import gpt_live
import jarvis
from app import create_app
from fish_trial import FishTrial, direct_route, route_final
from live_actions import LiveActions, capabilities, caption_key

VOICE = b'\x00\x04' * 4800
QUIET = bytes(28000)


class ActionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.trial = FishTrial({'FISH_TRIAL_DB': ':memory:'})
        self.addCleanup(self.trial.db.close)
        self.actions = LiveActions(self.trial, 'America/New_York', catalog=capabilities(self.trial, proposals=True))
        self.addCleanup(self.actions.close)
        self.device = AsyncMock()
        self.recording = self.actions.recording

    async def test_cross_call_place_requires_reference_evidence(self):
        self.assertIsNone(self.trial.recent_weather)
        trial = FishTrial({'FISH_TRIAL_DB': ':memory:', 'LIVE_WEATHER_CONTINUITY': True})
        self.addCleanup(trial.db.close)
        first = LiveActions(trial, 'UTC')
        first.weather_place = trial.recent_weather.named_place(dict(intent='weather', place='London'))
        first.close()
        second = LiveActions(trial, 'UTC')
        self.addCleanup(second.close)
        for quote, expected in [('that city', 'London'), ('invented', None), (None, None)]:
            with patch.object(second, 'classify_json', side_effect=[{'reference': quote}, {'intent': 'none'}]) as model:
                await second.predict_lookup(None, [dict(role='user', content='How humid is that city?')])
                self.assertNotIn('London', str(model.await_args_list[0]))
                self.assertEqual(model.await_args.args[2].get('previous_weather_place'), expected)
        second.invalidate()
        with patch.object(second, 'classify_json', return_value={'intent': 'none'}) as model:
            await second.predict_lookup(None, [dict(role='user', content='How humid is that city?')])
            model.assert_awaited_once()

    async def test_receipt_waiters_are_scoped_and_cleaned_up(self):
        trial = self.trial
        a, b, other = [asyncio.create_task(trial.wait_for_receipt(sid, 'turn', 10))
                       for sid in ('A', 'A', 'B')]
        await asyncio.sleep(0)
        trial.receipt_changed('A', 'turn')
        await asyncio.wait_for(asyncio.gather(a, b), .5)
        self.assertFalse(other.done())
        other.cancel()
        await asyncio.gather(other, return_exceptions=True)
        await trial.wait_for_receipt('C', 'turn', .001)
        self.assertEqual(trial.receipt_waiters, {})

    async def test_delivery_timing_stays_with_first_packet(self):
        self.heard()
        with patch('fish_trial.ask_model', return_value='{"intent":"memory"}'):
            await self.actions.handle(self.device, AsyncMock(return_value='Look that up'))
        self.actions.route_finished = 10
        self.actions.result_ready = 10.25
        self.actions.result_sent = 10.5
        self.actions.record_first_pcm(1520, 11)
        self.actions.record_first_pcm(3000, 13)
        fields = json.loads(self.trial.db.execute('SELECT fields FROM fish_timing').fetchone()[0])
        self.assertEqual(fields['last_caption_to_first_pcm_ms'], 1520)
        self.assertEqual(fields['route_to_result_ms'], 250)
        self.assertEqual(fields['result_gate_ms'], 250)
        self.assertEqual(fields['result_to_pcm_ms'], 500)

    def heard(self):
        self.recording.append(VOICE, 1)
        self.recording.append(QUIET, 2)

    def lookup_http(self, value):
        self.trial.config['OPENAI_API_KEY'] = 'test'
        http = MagicMock()
        response = MagicMock()
        response.json = AsyncMock(return_value={'choices': [
            {'finish_reason': 'stop', 'message': {'content': json.dumps(value)}}]})
        http.post.return_value.__aenter__.return_value = response
        return http

    async def test_compact_read_requires_matching_final_and_validated_arguments(self):
        self.heard()
        self.trial.config['VOICE_DIRECT_T3_ENABLED'] = True
        self.actions.catalog = capabilities(self.trial)
        http = self.lookup_http(dict(intent='activity', group_by='count', source='coding_threads', evidence='threads',
                                     project=None, since=None, through=None, status=None))
        with patch('fish_trial.ask_model') as full:
            await self.actions.handle(self.device, AsyncMock(return_value='How many threads?'),
                                      caption='How many threads', http=http)
        full.assert_not_called()
        self.assertEqual(self.actions.search, {'group_by': 'count'})
        self.device.send_json.assert_not_awaited()
        self.assertFalse(http.post.call_args.kwargs['json']['store'])

    def test_caption_boundaries_preserve_word_and_number_changes(self):
        self.assertEqual(caption_key('First— second; third: fourth.'),
                         caption_key('first, second third fourth'))
        for a, b in [('1.5', '15'), ('pre-paid', 'prepaid'), ('8:45', '845'),
                     ('8:45', '8:46'), ('A—B', 'AB'), ('try', 'do not try')]:
            self.assertNotEqual(caption_key(a), caption_key(b))

    async def test_early_read_reuses_matching_work_once(self):
        self.heard()
        text = 'Compare two designs'
        http = self.lookup_http(dict(intent='analysis', delivery='conversation', tools_required=False))
        finalize = AsyncMock(return_value=text)
        for _ in range(3):
            self.actions.prepare_read(http, finalize, text, [])
        await asyncio.sleep(.02)
        self.assertFalse(self.trial.db.execute('SELECT 1 FROM fish_navigation').fetchone())
        self.recording.append(QUIET, 3)
        with patch('fish_trial.ask_model') as full:
            await self.actions.handle(self.device, finalize, caption=text, http=http)
        full.assert_not_called()
        finalize.assert_awaited_once()
        self.assertEqual(self.actions.live_tool, 'analysis')
        self.device.send_json.assert_not_awaited()

    async def test_late_caption_uses_original_audio_and_fresh_classification(self):
        self.heard()
        http = self.lookup_http(dict(intent='analysis', delivery='conversation', tools_required=False))
        text = 'Compare both'
        finalize = AsyncMock(return_value=text)
        self.actions.prepare_read(http, finalize, 'Compare', [])
        self.recording.turn_revision += 1
        self.recording.append(QUIET, 3)
        self.actions.prepare_read(http, finalize, text, [])
        with patch('fish_trial.ask_model') as full:
            await self.actions.handle(self.device, finalize, caption=text, http=http)
        full.assert_not_called()
        finalize.assert_awaited_once()
        self.assertEqual(self.actions.live_tool, 'analysis')

    async def test_early_lookup_starts_while_audio_pending(self):
        self.heard()
        started = asyncio.Event()
        transcript = asyncio.Future()
        async def pending(pcm):
            return await transcript
        async def predict(http, history):
            self.assertEqual(history[-1]['content'], 'Compare both')
            started.set()
            return dict(intent='none', live_tool='analysis')
        with patch.object(self.actions, 'predict_lookup', predict):
            self.actions.prepare_read(object(), pending,
                                      'Compare', [], latest_caption=lambda: 'Compare both')
            await asyncio.sleep(0)
            self.assertFalse(started.is_set())
            self.recording.pause_caption.set()
            await asyncio.wait_for(started.wait(), 1)
            self.assertFalse(transcript.done())
            transcript.set_result('Compare both')
            await self.actions.handle(self.device, AsyncMock(), caption='Compare both', http=object())
        self.assertEqual(self.actions.live_tool, 'analysis')

    async def test_changed_caption_discards_finished_prediction(self):
        self.heard()
        finalize = AsyncMock(return_value='Compare both')
        with patch.object(self.actions, 'predict_lookup', side_effect=[
                dict(intent='none', live_tool='memory', search={}),
                dict(intent='none', live_tool='analysis')]) as predict:
            self.recording.pause_caption.set()
            ready = asyncio.Event()
            async def late(pcm):
                await ready.wait()
                return await finalize(pcm)
            self.actions.prepare_read(object(), late, 'Compare', [], latest_caption=lambda: 'Compare')
            await asyncio.wait_for(self.actions.prepared[-1], 1)
            ready.set()
            await self.actions.handle(self.device, finalize, caption='Compare both', http=object())
        self.assertEqual([call.args[1][-1]['content'] for call in predict.await_args_list],
                         ['Compare', 'Compare both'])
        self.assertEqual(self.actions.live_tool, 'analysis')
        finalize.assert_awaited_once()

    async def test_late_read_wins_but_write_and_tie_require_full_audio(self):
        for result, tied, expected in [
            (dict(intent='weather'), False, None),
            (dict(intent='reminder'), False, 'sealed'),
            (dict(intent='weather'), True, 'sealed'),
        ]:
            completed = asyncio.Event()
            prediction = asyncio.Future()
            async def finalize(pcm):
                try:
                    prediction.set_result(result)
                    if not tied:
                        await asyncio.sleep(.02)
                    return 'sealed'
                finally:
                    completed.set()
            actual = await self.actions.finish_or_lookup(finalize, b'audio', prediction)
            self.assertEqual(actual, expected)
            self.assertTrue(completed.is_set())

    async def test_sealed_read_replaces_every_stale_argument(self):
        self.heard()
        async def finalize(pcm):
            await asyncio.sleep(.01)
            return 'What is the weather in Lyon?'
        answers = [dict(intent='weather', places=[city], question=city) for city in ['Paris', 'Lyon']]
        with patch.object(self.actions, 'predict_lookup', side_effect=answers) as predict, \
             patch.object(self.trial, 'navigation_delivery', return_value='received'), \
             patch('fish_trial.ask_model') as full:
            await self.actions.handle(self.device, finalize, caption='Weather in Paris', http=object())
        full.assert_not_called()
        self.assertEqual(predict.await_args.args[1][-1]['content'], 'What is the weather in Lyon?')
        verdict = json.loads(self.trial.db.execute('SELECT intent FROM fish_navigation').fetchone()[0])
        self.assertEqual(verdict['places'], ['Lyon'])
        self.assertNotIn('Paris', str(verdict))

    async def test_unfinished_prediction_requires_agreement_on_operation(self):
        self.heard()
        fresh = asyncio.Event()
        async def predict(http, history):
            place = history[-1]['content']
            if place == 'first':
                await fresh.wait()
            else:
                fresh.set()
            return dict(intent='weather', places=[place], question=place)
        with patch.object(self.actions, 'predict_lookup', side_effect=predict), \
             patch.object(self.trial, 'navigation_delivery', return_value='received'), \
             patch('fish_trial.ask_model') as full:
            await self.actions.handle(self.device, AsyncMock(return_value='second'), caption='first', http=object())
        full.assert_not_called()
        self.assertEqual(json.loads(self.trial.db.execute('SELECT intent FROM fish_navigation').fetchone()[0])['places'],
                         ['second'])

    async def test_sealed_change_of_intent_requires_full_router(self):
        self.heard()
        async def finalize(pcm):
            await asyncio.sleep(.01)
            return 'Cancel that'
        with patch.object(self.actions, 'predict_lookup', side_effect=[
                dict(intent='weather', places=['Paris'], question='Weather?'), {}]), \
             patch('fish_trial.ask_model', return_value='{"intent":"none"}') as full:
            await self.actions.handle(self.device, finalize, caption='Weather in Paris', http=object())
        self.assertIn('Cancel that', full.await_args.args[2])
        self.device.send_json.assert_not_awaited()

    async def test_early_work_cannot_authorize_a_draft(self):
        self.heard()
        http = self.lookup_http(dict(intent='none'))
        finalize = AsyncMock(side_effect=['First', 'Full audio'])
        self.actions.prepare_read(http, finalize, 'First', [])
        await asyncio.sleep(.01)
        self.recording.append(QUIET, 3)
        with patch('fish_trial.ask_model', return_value='{"intent":"none"}') as full:
            await self.actions.handle(self.device, finalize, caption='First', http=http)
        self.assertIn('Full audio', full.await_args.args[2])
        self.assertEqual(finalize.await_args.args[0], VOICE + QUIET + QUIET)

    async def test_resumed_read_starts_over_with_full_audio(self):
        self.heard()
        text = 'Compare both designs, including cost'
        http = self.lookup_http(dict(intent='analysis', delivery='conversation', tools_required=False))
        finalize = AsyncMock(side_effect=['Compare', text])
        self.actions.prepare_read(http, finalize, 'Compare', [])
        await asyncio.sleep(.01)
        self.recording.append(VOICE, 3)
        self.recording.append(QUIET, 4)
        self.actions.prepare_read(http, finalize, text, [])
        self.assertFalse(self.actions.restarted_read)
        self.recording.turn_revision += 1
        self.actions.prepare_read(http, finalize, 'Compare.', [])
        self.assertFalse(self.actions.restarted_read)
        self.actions.prepare_read(http, finalize, text, [])
        self.assertTrue(self.actions.restarted_read)
        await asyncio.sleep(.01)
        with patch('fish_trial.ask_model') as full:
            await self.actions.handle(self.device, finalize, caption=text, http=http)
        full.assert_not_called()
        self.assertEqual(finalize.await_count, 2)
        self.assertEqual(finalize.await_args.args[0], (VOICE + QUIET) * 2)
        self.assertEqual(self.actions.live_tool, 'analysis')
        await self.actions.discard_read(reset=True)
        self.assertFalse(self.actions.retired_reads)
        self.assertFalse(self.actions.restarted_read)

    async def test_superseded_attempt_can_prepare_during_settling(self):
        self.heard()
        http = self.lookup_http(dict(intent='analysis', delivery='conversation', tools_required=False))
        finalize = AsyncMock(return_value='Compare all three')
        self.actions.prepare_read(http, finalize, 'Compare', [])
        await self.actions.discard_read()
        self.recording.append(VOICE, 3)
        self.recording.append(QUIET, 4)
        self.recording.turn_revision += 1
        def prepare():
            self.actions.prepare_read(http, finalize, 'Compare all three', [])
        await self.recording.settle_correction(stable=.05, on_pause=prepare)
        self.assertTrue(self.actions.restarted_read)
        finalize.assert_awaited_once_with((VOICE + QUIET) * 2)
        await self.actions.discard_read(reset=True)

    async def test_dropped_correction_cannot_reach_dispatch(self):
        self.heard()
        self.recording.append_caption('Remind me to call')
        self.recording.append_caption(' tomorrow, actually cancel it')
        partial = AsyncMock(return_value='Remind me to call tomorrow.')
        with patch.object(self.trial, 'navigation_turn') as route:
            await self.actions.handle(self.device, partial, caption=self.recording.caption)
        self.assertEqual(partial.await_count, 2)
        route.assert_not_called()
        self.device.send_json.assert_not_awaited()
        self.assertTrue(self.recording.missing_words('actually cancel it'))
        self.recording.reset()
        self.assertFalse(self.recording.caption)

    async def test_retry_recovers_full_spoken_correction(self):
        self.heard()
        text = 'When is sunrise in Paris? No, use Nice.'
        self.recording.append_caption(text)
        finalize = AsyncMock(side_effect=['When is sunrise in Paris?', text])
        with patch('fish_trial.ask_model', return_value='{"intent":"none"}') as full:
            await self.actions.handle(self.device, finalize)
        self.assertIn(text, full.await_args.args[2])
        self.assertEqual(finalize.await_count, 2)

    async def test_restart_bounded_and_drained_on_mute(self):
        self.heard()
        async def wait(pcm):
            await asyncio.Future()
        self.actions.prepare_read(None, wait, 'One', [])
        for index in (3, 5):
            self.recording.append(VOICE, index)
            self.recording.append(QUIET, index+1)
            self.recording.turn_revision += 1
            self.actions.prepare_read(None, wait, str(index), [])
        workers = [*self.actions.retired_reads, *self.actions.prepared[2:]]
        self.assertEqual(len(workers), 4)
        await self.actions.discard_read(reset=True)
        self.assertTrue(all(t.cancelled() for t in workers))

    async def test_continuation_invalidates_early_audio(self):
        self.heard()
        http = self.lookup_http(dict(intent='analysis', delivery='conversation', tools_required=False))
        finalize = AsyncMock(side_effect=['Compare', 'Compare both'])
        self.actions.prepare_read(http, finalize, 'Compare', [])
        await asyncio.sleep(.01)
        self.recording.append(VOICE, 3)
        self.recording.append(QUIET, 4)
        with patch('fish_trial.ask_model', return_value='{"intent":"none"}') as full:
            await self.actions.handle(self.device, finalize, caption='Compare', http=http)
        self.assertIn('Compare both', full.await_args.args[2])
        self.assertEqual(finalize.await_args.args[0], (VOICE + QUIET) * 2)

    async def test_early_read_discard_cancels_both_workers(self):
        self.heard()
        async def wait(*args):
            await asyncio.Future()
        with patch.object(self.actions, 'predict_lookup', wait):
            self.actions.prepare_read(None, wait, 'Test', [])
            tasks = self.actions.prepared[2:]
            await asyncio.sleep(0)
            await self.actions.discard_read(reset=True)
        self.assertTrue(all(t.cancelled() for t in tasks))
        self.assertFalse(self.actions.prepared_once)

    async def test_compact_analysis_requires_conversation_only(self):
        request = dict(intent='analysis', delivery='conversation', tools_required=False)
        for changes in [dict(delivery='assignment'), dict(tools_required=True),
                        dict(tools_required=0), dict(task='do work')]:
            self.assertEqual(await self.actions.predict_lookup(
                self.lookup_http(request | changes), [dict(role='user', content='query')]), {})
        self.heard()
        text = 'Compare the two designs'
        with patch('fish_trial.ask_model') as full:
            await self.actions.handle(self.device, AsyncMock(return_value=text),
                                      caption=text, http=self.lookup_http(request))
        full.assert_not_called()
        self.assertEqual(self.actions.live_tool, 'analysis')
        self.device.send_json.assert_not_awaited()

    async def test_compact_never_dispatches_unapproved_operations(self):
        for result in (dict(intent='memory', terms=['anything']), dict(intent='directions', destination='A'),
                       dict(intent='weather', places=[]), dict(intent='activity', limit=-1),
                       dict(intent='activity', group_by='count', limit=4, source='coding_threads',
                            project=None, since=None, through=None, status=None, evidence='query'),
                       dict(intent='activity', group_by='count', source='coding_threads', evidence='query'),
                       dict(intent='activity'), dict(intent='activity', source='calendar', evidence='query'),
                       dict(intent='activity', source='coding_threads', evidence='invented'),
                       dict(intent='reminder', title='test', due=None), ['weather']):
            with self.subTest(result=result):
                self.assertEqual(await self.actions.predict_lookup(
                    self.lookup_http(result), [dict(role='user', content='query')]), {})
        self.assertFalse(self.trial.db.execute('SELECT 1 FROM fish_navigation').fetchone())

    async def test_weather_summary_requires_complete_coverage(self):
        base = dict(intent='weather', places=['Bergen'], period='tomorrow',
                    question='Resolved question', metrics=['rain_probability'], direct=True,
                    time_detail=None, units=None)
        for changes, expected in (
            ({}, 'rain'), (dict(metrics=['high', 'low']), 'forecast'),
            (dict(period='now', metrics=['temperature']), 'forecast'),
            (dict(period='tonight', metrics=['jacket']), 'jacket'),
            (dict(metrics=['temperature'], period='now', units='Celsius'), None),
            (dict(direct=False), None), (dict(time_detail='afternoon'), None), (dict(period='custom'), None),
            (dict(metrics=['rain_probability', 'precipitation_timing']), None),
            (dict(metrics=['high'], period='tonight'), None),
            (dict(metrics=['low'], places=['Bergen', 'Oslo']), None),
            (dict(metrics=[], summary=dict(period='tomorrow', question='rain')), None),
            (dict(metrics=[{}]), None), (dict(units=''), None),
        ):
            with self.subTest(changes=changes):
                result = await self.actions.predict_lookup(
                    self.lookup_http(base | changes), [dict(role='user', content='query')], strict=True)
                self.assertEqual(result['question'], base['question'])
                self.assertEqual(result.get('summary', {}).get('question'), expected)
                self.assertNotIn('metrics', result)
        for field in ('units', 'time_detail', 'metrics', 'period'):
            request = {k: v for k, v in base.items() if k != field}
            result = await self.actions.predict_lookup(
                self.lookup_http(request), [dict(role='user', content='query')], strict=True)
            self.assertNotIn('summary', result)

    async def test_compact_correction_uses_full_route(self):
        self.heard()
        http = self.lookup_http(dict(intent='weather', place='Quito', period='now', question='forecast'))
        with patch('fish_trial.ask_model', return_value='{"intent":"none"}') as full:
            await self.actions.handle(self.device, AsyncMock(return_value='Actually, never mind.'),
                                      caption='Forecast in Quito', http=http)
        full.assert_awaited_once()
        self.device.send_json.assert_not_awaited()

    async def test_lookup_prediction_has_no_side_effect_before_final(self):
        self.heard()
        started = asyncio.Event()
        async def predict(*args):
            started.set()
            return '{"intent":"memory"}'
        async def finalize(pcm):
            await asyncio.wait_for(started.wait(), 1)
            self.assertFalse(self.trial.db.execute("SELECT 1 FROM fish_navigation").fetchone())
            self.device.send_json.assert_not_awaited()
            return 'What did I save?'
        with patch('fish_trial.ask_model', side_effect=predict) as model:
            await self.actions.handle(self.device, finalize, delegated=True, caption=' What did I save')
        self.assertEqual(self.actions.live_tool, 'memory')
        model.assert_awaited_once()

    def test_parallel_budget_accounts_for_transcription(self):
        from live_actions import lookup_wait
        self.assertEqual(lookup_wait(.4), .9)
        self.assertAlmostEqual(lookup_wait(.8), .7)
        self.assertEqual(lookup_wait(2), .15)

    async def test_fast_transcription_can_reuse_later_compact_result(self):
        self.heard()
        async def predict(*args):
            await asyncio.sleep(.63)
            return dict(intent='weather', places=['Taipei'], question='Forecast?')
        with patch.object(self.actions, 'predict_lookup', side_effect=predict), \
             patch.object(self.trial, 'navigation_delivery', return_value='received'), \
             patch('fish_trial.ask_model') as full:
            await self.actions.handle(self.device, AsyncMock(return_value='Weather in Taipei?'),
                                      caption='Weather in Taipei', http=MagicMock())
        full.assert_not_called()
        self.device.send_json.assert_awaited_once()

    async def test_slow_matching_read_uses_final_words_and_spoken_context(self):
        self.heard()
        prior = [{'role': 'user', 'content': 'Pick a city in Japan.'},
                 {'role': 'assistant', 'content': 'Osaka.'}]
        async def predict(http, config, prompt, timeout):
            self.assertIn('Osaka.', prompt)
            await asyncio.sleep(.32)
            return '{"intent":"weather","places":["Osaka"],"question":"Rain tomorrow?"}'
        text = 'Will it rain there tomorrow?'
        with patch('fish_trial.ask_model', side_effect=predict) as model, \
             patch.object(self.trial, 'navigation_delivery', return_value='received'):
            await self.actions.handle(self.device, AsyncMock(return_value=text),
                                      caption='will it rain there tomorrow', reference=prior)
        model.assert_awaited_once()
        self.device.send_json.assert_awaited_once()
        self.assertEqual(self.device.send_json.await_args.args[0]['text'], text)
        fields = json.loads(self.trial.db.execute("SELECT fields FROM fish_timing").fetchone()[0])
        self.assertEqual(fields['lookup_reuse'], 'hit')

    async def test_new_speech_during_prediction_blocks_phone_lookup(self):
        self.heard()
        async def predict(*args):
            await asyncio.sleep(.01)
            self.recording.turn_revision += 1
            return '{"intent":"weather","places":["Osaka"],"question":"Rain?"}'
        with patch('fish_trial.ask_model', side_effect=predict):
            await self.actions.handle(self.device, AsyncMock(return_value='Rain in Osaka?'),
                                      caption='Rain in Osaka')
        self.assertTrue(self.actions.superseded)
        self.device.send_json.assert_not_awaited()
        self.assertFalse(self.trial.db.execute('SELECT 1 FROM fish_navigation').fetchone())

    async def test_late_correction_discards_prediction(self):
        self.heard()
        async def finalize(pcm):
            await asyncio.sleep(0)
            return 'Check my notes, actually never mind.'
        with patch('fish_trial.ask_model', side_effect=['{"intent":"memory"}', '{"intent":"none"}']) as model:
            await self.actions.handle(self.device, finalize, delegated=True, caption='Check my notes')
        self.assertEqual(model.await_count, 2)
        self.assertIsNone(self.actions.live_tool)
        self.device.send_json.assert_not_awaited()

    async def test_matching_caption_never_preapproves_phone_action(self):
        self.heard()
        with patch('fish_trial.ask_model', side_effect=[
                '{"intent":"directions","destination":"Park"}', '{"intent":"none"}']) as model:
            await self.actions.handle(self.device, AsyncMock(return_value='The park'),
                                      delegated=True, caption='The park')
        self.assertEqual(model.await_count, 2)
        self.device.send_json.assert_not_awaited()
        self.assertIsNone(self.trial.offered_phone_verdict(self.actions.sid))

    async def test_gap_cannot_become_an_action(self):
        self.recording.append(VOICE, 1)
        self.recording.append(QUIET, 3)
        finalize = AsyncMock()
        self.assertIn('verify', await self.actions.handle(self.device, finalize))
        finalize.assert_not_awaited()
        self.device.send_json.assert_not_awaited()

    async def test_transient_failure_retries_only_transcription(self):
        self.heard()
        finalize = AsyncMock(side_effect=[ClientConnectionError('private detail'), 'What is new?'])
        with self.assertLogs('hermes.voice.requests') as logs, \
             patch('fish_trial.ask_model', return_value='{"intent":"none"}') as model:
            self.assertIsNone(await self.actions.handle(self.device, finalize))
        self.assertEqual(finalize.await_count, 2)
        model.assert_awaited_once()
        self.assertNotIn('private detail', str(logs.output))
        self.assertIn('stage=transcription', str(logs.output))

    async def test_bad_transcript_never_reaches_router(self):
        self.heard()
        finalize = AsyncMock(side_effect=ValueError('invalid text'))
        with patch('fish_trial.ask_model') as model:
            self.assertIn('transcribe', await self.actions.handle(self.device, finalize))
        finalize.assert_awaited_once()
        model.assert_not_awaited()
        self.device.send_json.assert_not_awaited()

    async def test_correction_waits_for_late_words_and_full_pause(self):
        self.heard()
        settling = asyncio.create_task(self.recording.settle_correction(stable=.12))
        try:
            for _ in range(3):
                await asyncio.sleep(.05)
                self.recording.turn_revision += 1
                self.assertFalse(settling.done())
            self.recording.append(VOICE, 3)
            await asyncio.sleep(.16)
            self.assertFalse(settling.done())
            self.recording.append(QUIET, 4)
            await asyncio.wait_for(settling, 1)
            self.assertEqual(self.recording.pcm, (VOICE + QUIET) * 2)
        finally:
            settling.cancel()
            await asyncio.gather(settling, return_exceptions=True)

    async def test_voice_during_finalization_invalidates_turn(self):
        self.heard()

        async def finalize(pcm):
            self.recording.append(VOICE, 3)
            self.recording.turn_revision += 1
            return 'Get directions to the museum'

        self.assertEqual(await self.actions.handle(self.device, finalize), '')
        self.assertTrue(self.actions.superseded)
        self.recording.append(QUIET, 4)
        full = AsyncMock(return_value='Get directions to the museum, actually never mind.')
        with patch('fish_trial.ask_model', return_value='{"intent":"none"}'):
            self.assertIsNone(await self.actions.handle(self.device, full))
        full.assert_awaited_once_with((VOICE + QUIET) * 2)
        self.assertFalse(self.actions.superseded)
        self.device.send_json.assert_not_awaited()

    async def test_pause_followed_by_noise_is_read_only(self):
        self.heard()
        self.recording.append(VOICE, 3)
        pcm, revision = await self.recording.finish()
        self.assertEqual(pcm, VOICE + QUIET + VOICE)
        self.assertIsNone(revision)
        with patch('fish_trial.ask_model', return_value='{"intent":"directions","destination":"park"}'):
            await self.actions.handle(self.device, AsyncMock(return_value='Take me to the park'))
        self.device.send_json.assert_not_awaited()
        self.assertTrue(self.actions.superseded)
        self.recording.turn_revision += 1
        self.assertNotEqual(self.recording.turn_revision, self.recording.quiet_turn)

    async def test_delegated_noisy_endpoint_cannot_authorize_write(self):
        self.recording.append(VOICE, 1)
        with patch('fish_trial.ask_model', return_value='{"intent":"directions","destination":"park"}'):
            await self.actions.handle(self.device, AsyncMock(return_value='Go to the park'), delegated=True)
        self.assertTrue(self.actions.superseded)
        self.device.send_json.assert_not_awaited()
        self.assertIsNone(self.trial.offered_phone_verdict(self.actions.sid))

    async def test_delegated_noisy_endpoint_can_read(self):
        self.recording.append(VOICE, 1)
        final = AsyncMock(return_value='Check my saved preferences')
        with patch('fish_trial.ask_model', return_value='{"intent":"memory"}'):
            self.assertIsNone(await self.actions.handle(self.device, final, delegated=True))
        final.assert_awaited_once_with(VOICE)
        self.assertEqual(self.actions.live_tool, 'memory')
        self.device.send_json.assert_not_awaited()

    async def test_reminder_survives_ambient_sound_but_not_corrections(self):
        from array import array
        import math
        import random

        # 101 ms packets exercise partial detector frames across packet boundaries.
        rng = random.Random(18)
        def packet(speaking):
            samples = array('h', (rng.randrange(-600, 601) + (int(4900*math.sin(.08*n)) if speaking else 0)
                                  for n in range(2424)))
            self.assertGreater(sum(x*x for x in samples), len(samples)*220**2)
            return samples.tobytes()

        audio = [packet(9 <= i < 15) for i in range(25)]
        ambient = [packet(False) for _ in range(25)]
        correction = packet(True)
        for mode in ('ambient', 'speech', 'caption', 'gap'):
            with self.subTest(mode=mode):
                r = self.recording
                r.reset()
                self.device.reset_mock()
                for frame in audio:
                    r.append(frame, r.sequence+1)
                self.assertGreaterEqual(r.quiet, 26400)
                self.assertGreater(r.ambient, 0)
                async def classify(*args):
                    for frame in ambient:
                        r.append(frame, r.sequence+1)
                    if mode == 'speech':
                        r.append(correction, r.sequence+1)
                    if mode == 'caption':
                        r.turn_revision += 1
                    if mode == 'gap':
                        r.append(ambient[0], r.sequence+2)
                    return '{"intent":"reminder","title":"Collect the books","due":null}'

                final = AsyncMock(return_value='Remind me to collect the books')
                with patch('fish_trial.ask_model', side_effect=classify), \
                     patch.object(self.trial, 'navigation_delivery', return_value='mock delivery'):
                    await self.actions.handle(self.device, final)
                final.assert_awaited_once_with(b''.join(audio))
                self.assertEqual(self.actions.superseded, mode != 'ambient')
                if mode == 'ambient':
                    self.device.send_json.assert_awaited_once()
                    self.assertEqual(self.trial.offered_phone_verdict(self.actions.sid)['intent'], 'reminder')
                else:
                    self.device.send_json.assert_not_awaited()
                    self.assertIsNone(self.trial.offered_phone_verdict(self.actions.sid))

    async def test_noise_cannot_authorize_write(self):
        self.heard()
        async def finalize(pcm):
            self.recording.append(VOICE, 3)
            return 'Navigate to the park'
        with patch('fish_trial.ask_model', return_value='{"intent":"directions","destination":"park"}'):
            self.assertEqual(await self.actions.handle(self.device, finalize), '')
        self.assertTrue(self.actions.superseded)
        self.device.send_json.assert_not_awaited()
        self.assertIsNone(self.trial.offered_phone_verdict(self.actions.sid))

    async def test_weather_survives_energy_but_not_new_words_or_missing_frames(self):
        self.heard()
        mode = 'words'
        async def classify(*args):
            self.recording.append(VOICE, 4 if mode == 'gap' else 3)
            if mode == 'words':
                self.recording.turn_revision += 1
            return '{"intent":"weather","places":["Denver"],"question":"Will it snow?"}'
        async def accept(event):
            self.assertEqual(event['type'], 'action.final')
            self.assertEqual(event['text'], 'Will it snow in Denver?')
        self.device.send_json.side_effect = accept
        for mode in ('words', 'gap', 'noise'):
            if mode != 'words':
                self.recording.reset()
                self.recording.sequence = 0
                self.heard()
            with patch('fish_trial.ask_model', side_effect=classify), \
                 patch.object(self.trial, 'navigation_delivery', return_value='received'):
                await self.actions.handle(self.device, AsyncMock(return_value='Will it snow in Denver?'))
            self.assertEqual(self.actions.superseded, mode != 'noise')
            if mode != 'noise':
                self.device.send_json.assert_not_awaited()
        self.device.send_json.assert_awaited_once()

    async def test_correction_reaches_router_intact(self):
        self.heard()
        text = 'Remind me to exercise. Actually, cancel that.'
        with patch('fish_trial.ask_model', return_value='{"intent":"none"}') as model:
            result = await self.actions.handle(self.device, AsyncMock(return_value=text))
            self.assertIn(text, model.await_args.args[2])
        self.assertIsNone(result)
        self.device.send_json.assert_not_awaited()

    async def test_background_request_is_only_a_draft(self):
        self.heard()
        with patch('fish_trial.ask_model', return_value='{"intent":"draft"}'):
            result = await self.actions.handle(self.device, AsyncMock(return_value='Research phone latency'))
        self.assertIsNone(result)
        self.assertEqual(self.actions.live_tool, 'draft')
        self.device.send_json.assert_not_awaited()
        self.assertIsNone(self.trial.offered_phone_verdict(self.actions.sid))

    async def test_direct_route_requires_explicit_grounded_final_turn(self):
        turn = 'Please navigate to City Hall in Dover.'
        valid = dict(issues=[], purpose='navigation_now', target='public_place',
                     permission='navigate', place='City Hall in Dover')
        with patch('live_context.compact_json') as classify:
            for change in [dict(place='City Hall'), dict(place='over'), dict(permission='drive'),
                           dict(permission='City'), dict(target='personal'), dict(issues=['correction']),
                           dict(expansion='Different Town'), dict(purpose='discussion'), dict(tool='lights')]:
                classify.return_value = valid | change
                self.assertIsNone(await direct_route(None, {}, [], turn))
            classify.return_value = valid
            self.assertIsNone(await direct_route(None, {}, [], turn + ' Actually never mind.'))
            value = await direct_route(None, {}, [], turn)
            self.assertEqual(json.loads(value), dict(intent='directions', destination=valid['place']))
            classify.return_value = valid | dict(place='SFO', expansion='San Francisco Airport')
            self.assertIsNone(await direct_route(None, {}, [], 'Please navigate to SFO.'))

    async def test_direct_route_wins_only_after_final_audio_and_requires_ack(self):
        self.heard()
        text = 'Take me to the science museum'
        http = self.lookup_http(dict(issues=[], purpose='navigation_now', target='public_place',
                                     permission='Take me', place='the science museum'))
        cancelled = asyncio.Event()
        async def slow(*args):
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        async def accept(event):
            self.assertEqual(event['text'], text)
            self.assertTrue(self.trial.acknowledge_navigation(self.actions.sid, event['id']))
        self.device.send_json.side_effect = accept
        with patch('fish_trial.ask_model', side_effect=slow):
            await asyncio.wait_for(self.actions.handle(self.device, AsyncMock(return_value=text), http=http), 1)
        self.assertTrue(cancelled.is_set())
        self.device.send_json.assert_awaited_once()

    async def test_late_speech_blocks_direct_directions(self):
        self.heard()
        self.trial.config['OPENAI_API_KEY'] = 'test'
        async def corrected(*args):
            self.recording.append(VOICE, 3)
            return '{"intent":"directions","destination":"Oak Park"}'
        async def wait(*args):
            await asyncio.Future()
        with patch('fish_trial.direct_route', side_effect=corrected), \
             patch('fish_trial.ask_model', side_effect=wait):
            await asyncio.wait_for(self.actions.handle(self.device,
                AsyncMock(return_value='Take me to Oak Park'), http=object()), 1)
        self.device.send_json.assert_not_awaited()
        self.assertIsNone(self.trial.offered_phone_verdict(self.actions.sid))

    async def test_declined_direct_request_keeps_full_decision(self):
        with patch('fish_trial.direct_route', return_value=None), \
             patch('fish_trial.ask_model', return_value='{"intent":"clarify"}') as full:
            self.assertEqual(await route_final(None, {}, '', 2, [], 'somewhere'), '{"intent":"clarify"}')
            full.assert_awaited_once()

    async def test_direct_route_never_runs_on_speculation_or_pending_choices(self):
        self.trial.config['OPENAI_API_KEY'] = 'test'
        history = [dict(role='user', content='Navigate to the waterfront')]
        with patch('fish_trial.route_final') as race, \
             patch('fish_trial.ask_model', return_value='{"intent":"none"}'), \
             patch.object(self.trial, 'navigation_options', side_effect=[[], ['Waterfront Park'], []]):
            for digest in (None, 'a' * 64, 'b' * 64):
                if digest and digest.startswith('b'):
                    self.trial.config['LIVE_DIRECT_ROUTE'] = False
                await self.trial.classify_navigation(self.actions.sid, digest, history, 0,
                    contextual=True, live_catalog=self.actions.catalog, shared_http=object())
            race.assert_not_awaited()

    async def test_full_route_wins_without_waiting_for_slow_direct_check(self):
        stopped = asyncio.Event()
        async def slow(*args):
            try:
                await asyncio.Future()
            finally:
                stopped.set()
        with patch('fish_trial.direct_route', side_effect=slow), \
             patch('fish_trial.ask_model', return_value='{"intent":"none"}'):
            result = await asyncio.wait_for(route_final(None, {}, '', 2, [], 'hello'), 1)
            self.assertEqual(result, '{"intent":"none"}')
            self.assertTrue(stopped.is_set())

    async def test_verified_navigation_and_session_revocation(self):
        self.heard()
        text = 'Could you find a way to the aquarium?'
        async def accept(event):
            self.assertEqual(event['type'], 'action.final')
            self.assertEqual(event['text'], text)
            offer = self.trial.offered_phone_verdict(self.actions.sid)
            self.assertEqual(offer['owner_turn'], text)
            self.assertTrue(self.trial.acknowledge_navigation(self.actions.sid, event['id']))

        self.device.send_json.side_effect = accept
        with patch('fish_trial.ask_model', return_value=json.dumps({'intent':'directions','destination':'aquarium'})):
            self.assertEqual(await self.actions.handle(self.device, AsyncMock(return_value=text)), '')
        self.device.send_json.assert_awaited_once()
        self.actions.close()
        self.assertFalse(self.trial.acknowledge_navigation(self.actions.sid, self.device.send_json.await_args.args[0]['id']))

    async def test_superseded_write_is_not_offered(self):
        self.heard()
        new_turn = asyncio.Event()
        async def classify(*args):
            self.actions.invalidate()
            new_turn.set()
            return '{"intent":"reminder","title":"walk the dog","due":null}'

        with patch('fish_trial.ask_model', side_effect=classify):
            await self.actions.handle(self.device, AsyncMock(return_value='Remind me to walk the dog'))
        self.assertTrue(new_turn.is_set())
        self.device.send_json.assert_not_awaited()
        self.assertIsNone(self.trial.offered_phone_verdict(self.actions.sid))


class LiveProtocolTests(AioHTTPTestCase):
    auth = {'Authorization': 'Bearer device'}

    async def get_application(self):
        return create_app(dict(DEVICE_TOKEN='device', OPENAI_API_KEY='project', HERMES_KEY='hermes', LIVE_COMPACT_LOOKUP=False,
                               HERMES_URL='http://unused', FISH_API_KEY='fish', FISH_AGENT_ID='agent',
                               FISH_VOICE_ID='jarvis', FISH_CALLBACK_KEY='callback',
                               ATTENTION_DB=':memory:', FISH_TRIAL_DB=':memory:', VOICE_DIRECT_T3_ENABLED=True))

    async def test_live_chain_match_requires_current_unqualified_brand(self):
        import time
        trial = self.app['fish_trial']
        trial.config['LIVE_COMPACT_LOOKUP'] = True
        actions = LiveActions(trial, 'America/New_York')
        self.addCleanup(actions.close)
        path = '/v1/fish/sessions/' + actions.device_id + '/navigation/match'
        query = 'nearest North Star'
        digest = 'f' * 64
        now = time.time()
        db = trial.db
        db.execute("INSERT INTO fish_navigation VALUES(?,?,?,?,?,?)",
                   (actions.sid, digest, json.dumps(dict(intent='directions', destination=query)),
                    now, 'delivered', now + 30))
        db.commit()
        body = dict(id=digest, query=query, candidates=[
            dict(name=name, town='Hidden', miles=12) for name in
            ('North Star', 'North Star', 'North Star Express')])
        accepted = dict(brand='North Star', constraints=[], other=[])
        with patch('live_context.compact_json', return_value=accepted) as fast, \
             patch('fish_trial.ask_model', return_value='{"ask":[2]}') as full:
            async def match():
                return await self.client.post(path, headers=self.auth, json=body)
            self.assertEqual(await (await match()).json(), {'matches': [1, 2, 3]})
            self.assertEqual(fast.call_args.args[3], dict(request=query, names=['North Star', 'North Star Express']))
            full.assert_not_awaited()
            for bad in [dict(constraints=['town']), dict(other=['branch']), dict(brand='Starbucks'),
                        dict(brand='North Star Express'), dict(brand=None), dict(extra=True)]:
                fast.return_value = accepted | bad
                self.assertEqual(await (await match()).json(), {'ask': [2]})
            fast.side_effect = asyncio.TimeoutError()
            self.assertEqual(await (await match()).json(), {'ask': [2]})

            async def supersede(*args, **kwargs):
                db.execute("UPDATE fish_navigation SET state='superseded' WHERE session=?", (actions.sid,))
                db.commit()
                return accepted
            fast.side_effect = supersede
            self.assertEqual((await match()).status, 409)

    async def test_delegation_routes_final_audio_once_and_speaks_authorized_prompt(self):
        async def live(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            await socket.receive_json()
            await socket.send_json({'type': 'session.started'})
            for _ in range(2):
                await socket.receive_json()
            await socket.send_json({'type': 'session.input_transcript.delta', 'end_ms': 120,
                                    'delta': 'Take me to the wrong place'})
            for _ in range(2):
                await socket.send_json({'type': 'session.delegation.created', 'offset_ms': 140,
                                        'delegation': {'id': 'd', 'target': 'client'}})
            await socket.send_json({'type': 'session.output_transcript.delta', 'delta': 'Done!', 'end_ms': 200})
            await socket.receive_json()
            await socket.receive()
            return socket

        async def tts(request):
            self.assertEqual((await request.json())['text'], 'Which place?')
            return web.Response(body=VOICE)

        mock = web.Application()
        mock.router.add_get('/live', live)
        mock.router.add_post('/tts', tts)
        text = 'Take me to the aquarium.'
        async with TestServer(mock) as server:
            with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))), \
                 patch.object(jarvis, 'TTS_URL', str(server.make_url('/tts'))), \
                 patch.object(gpt_live, 'transcribe', return_value=text) as final, \
                 patch('fish_trial.ask_model', return_value='{"intent":"directions","destination":"aquarium"}'):
                path = '/v1/live/stream?voice=jarvis&actions=2&timezone=America/New_York'
                async with self.client.ws_connect(path, headers=self.auth) as socket:
                    session = (await socket.receive_json(timeout=2))['id']
                    route = '/v1/fish/sessions/' + session
                    for i, data in enumerate((VOICE, QUIET), 1):
                        await socket.send_json(dict(type='audio', sequence=i, audio=base64.b64encode(data).decode()))
                    self.assertEqual((await socket.receive_json(timeout=2))['type'], 'live_user_caption')
                    offer = await socket.receive_json(timeout=2)
                    self.assertEqual((offer['type'], offer['text']), ('action.final', text))
                    final.assert_awaited_once()
                    self.assertEqual(final.await_args.args[2], VOICE + QUIET)
                    results = await (await self.client.get(route+'/results', headers=self.auth)).json()
                    self.assertEqual(results['navigation'][0]['destination'], 'aquarium')
                    body = {'id': offer['id'], 'text': 'Which place?'}
                    denied = await self.client.post('/v1/live/navigation', headers=self.auth, json=body)
                    self.assertEqual(denied.status, 410)
                    ack = await self.client.post(route+'/navigation/ack', headers=self.auth, json={'id':offer['id']})
                    self.assertEqual(ack.status, 204)
                    prompt = await self.client.post('/v1/live/navigation', headers=self.auth, json=body)
                    self.assertEqual((await prompt.read())[:4], b'RIFF')

    async def test_read_only_delegation_returns_snapshot_without_hermes_reply(self):
        await self.check_read(True)

    async def test_silent_native_read_reoffers_evidence_without_repeating_lookup(self):
        await self.check_read(True, native=True)

    async def test_mute_suppresses_silent_result_recovery(self):
        await self.check_read(True, native=True, mute=True)

    async def test_new_speech_and_native_audio_each_suppress_recovery(self):
        for event in (dict(type='session.input_transcript.delta', delta='wait', end_ms=450),
                      dict(type='session.output_audio.delta', delta=base64.b64encode(VOICE).decode())):
            with self.subTest(event=event['type']):
                await self.check_read(True, native=True, interrupt=event)

    async def test_result_waits_for_unrequested_speech_to_finish(self):
        await self.check_read(True, native=True, overlap=True)

    async def test_passive_overlap_wait_without_interruption(self):
        self.app['config']['LIVE_STOP_OVERLAP'] = False
        await self.check_read(True, native=True, overlap=True)

    async def test_delayed_injection_preserves_new_words_and_rejects_echo(self):
        await self.check_read(True, native=True, overlap=True, prefix=True)

    async def test_silent_no_action_reply_reoffers_without_running_tools(self):
        await self.check_read(True, native=True, withdrawn=True)

    async def check_read(self, delegated, native=False, mute=False, interrupt=None, overlap=False, prefix=False,
                         withdrawn=False):
        intent = 'none' if withdrawn else 'activity'
        followup = asyncio.get_running_loop().create_future()
        result = asyncio.get_running_loop().create_future()

        async def live(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            await socket.receive_json()
            await socket.send_json({'type': 'session.started'})
            for _ in range(2):
                await socket.receive_json()
            await socket.send_json({'type': 'session.input_transcript.delta', 'end_ms': 120,
                                    'delta': 'What did we do?'})
            if delegated:
                # Early offset, then a second ID for the same audio. The first
                # commentary must be the verified result, never a repeat prompt.
                for identifier, offset in [('d', 100), ('duplicate', 140)]:
                    await socket.send_json({'type': 'session.delegation.created', 'offset_ms': offset,
                                            'delegation': {'id': identifier, 'target': 'client'}})
            else:
                await socket.send_json({'type': 'session.output_transcript.delta', 'end_ms': 200,
                                        'delta': 'An invented project.'})
            if delegated:
                for expected in ('d', 'duplicate'):
                    ack = await socket.receive_json()
                    self.assertEqual((ack['type'], ack['delegation_id'], ack['content']),
                                     ('session.thinking.append', expected, ''))
            if overlap:
                started = asyncio.get_running_loop().time()
                await socket.send_json(dict(type='session.output_audio.delta',
                                            delta=base64.b64encode(VOICE).decode()))
                for i in range(13):
                    await asyncio.sleep(.1)
                    await socket.send_json(dict(type='session.output_transcript.delta', end_ms=250 + i*100,
                                                delta='pending'))
            if overlap and self.app['config'].get('LIVE_STOP_OVERLAP', True):
                steer = await socket.receive_json()
                self.assertEqual(steer['type'], 'session.instructions.append')
                self.assertEqual(steer['delegation_id'], 'd')
                self.assertTrue(steer['event_id'])
            result.set_result(await socket.receive_json())
            if overlap:
                self.assertGreaterEqual(asyncio.get_running_loop().time() - started, 1.46)
                await socket.send_json(dict(type='session.commentary.appended', client_event_id='unrelated'))
                await asyncio.sleep(.03)
                await socket.send_json(dict(type='session.output_audio.delta',
                                            delta=base64.b64encode(VOICE).decode()))
                if prefix:
                    for stamp, word, pcm in [(200, 'stale', QUIET), (600, 'Studio', VOICE)]:
                        await socket.send_json(dict(type='session.output_transcript.delta',
                                                    start_ms=stamp, end_ms=stamp+200, delta=word))
                        await socket.send_json(dict(type='session.output_audio.delta',
                                                    delta=base64.b64encode(pcm).decode()))
                    await asyncio.sleep(.85)
                await socket.send_json(dict(type='session.commentary.appended', start_ms=800,
                                            client_event_id=result.result()['event_id']))
                if prefix:
                    await socket.send_json(dict(type='session.input_transcript.delta',
                                                delta='fragment', end_ms=1200))
                    await socket.send_json(dict(type='session.output_transcript.delta',
                                                delta=' continues', start_ms=1200, end_ms=1400))
                    await socket.receive()
                    return socket
            if interrupt:
                await socket.send_json(interrupt)
                packet = await socket.receive()
                followup.set_result(packet.data)
                return socket
            if native:
                followup.set_result(await socket.receive_json())
                if mute:
                    self.retry_seen = False
                    extra = await socket.receive()
                    self.retry_seen = 'session.commentary.append' in str(extra.data)
                    return socket

            await socket.receive()
            return socket

        mock = web.Application()
        mock.router.add_get('/live', live)
        async with TestServer(mock) as server:
            with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))), \
                 patch.object(gpt_live, 'needs_verification', return_value=True), \
                 patch.object(jarvis.Speech, 'speak') as speak, \
                 patch.object(gpt_live, 'transcribe', return_value='What did we do in T3?'), \
                 patch('fish_trial.ask_model', return_value=json.dumps(dict(intent=intent))), \
                 patch('live_context.lookup', return_value={'title': 'Test project'}) as lookup, \
                 patch.object(gpt_live, 'RESULT_AUDIO_TIMEOUT', .15), \
                 patch.object(gpt_live, 'hermes_reply') as hermes:
                path = '/v1/live/stream?actions=2&timezone=America/New_York'
                if not native:
                    path += '&voice=jarvis'
                async with self.client.ws_connect(path, headers=self.auth) as socket:
                    await socket.receive_json()
                    for i, data in enumerate((VOICE, QUIET), 1):
                        await socket.send_json(dict(type='audio', sequence=i, audio=base64.b64encode(data).decode()))
                    reply = await asyncio.wait_for(result, 4 if overlap else 2)
                    self.assertEqual(reply['delegation_id'], 'd' if delegated else None)
                    speak.assert_not_called()
                    if withdrawn:
                        self.assertIn('No action occurred', reply['content'])
                        retry = await asyncio.wait_for(followup, 1)
                        self.assertEqual(retry['content'], reply['content'])
                        self.assertIsNone(retry['delegation_id'])
                        lookup.assert_not_called()
                        hermes.assert_not_awaited()
                        return
                    self.assertIn('Test project', reply['content'])
                    self.assertEqual(lookup.call_args.args[0], 'activity')
                    hermes.assert_not_awaited()
                    if prefix:
                        packets = []
                        while len(packets) < 3:
                            packet = await socket.receive_json(timeout=2)
                            if packet['type'] in ('live_user_caption', 'interrupted') and not packets:
                                continue
                            packets.append(packet)
                        self.assertEqual([p.get('text') for p in packets], ['Studio', None, ' continues'])
                        self.assertEqual(base64.b64decode(packets[1]['audio']), VOICE)
                        lookup.assert_called_once()
                    elif interrupt:
                        await asyncio.sleep(.25)
                        self.assertFalse(followup.done())
                    elif native:
                        if mute:
                            await socket.send_json({'type': 'mute'})
                        event = await asyncio.wait_for(followup, 1)
                        if mute:
                            self.assertEqual(event['type'], 'session.input_audio.mute')
                            await asyncio.sleep(.22)
                            self.assertFalse(self.retry_seen)
                        else:
                            self.assertEqual(event['type'], 'session.commentary.append')
                            self.assertEqual(event['content'], reply['content'])
                            self.assertIsNone(event['delegation_id'])
                        lookup.assert_called_once()

    async def test_undelegated_jarvis_guess_requires_final_audio(self):
        await self.check_read(False)

    async def test_direct_caption_cannot_issue_writes(self):
        # A missing classifier key must fail closed and require final audio.
        with patch.object(gpt_live, 'ClientSession') as client:
            self.assertTrue(await gpt_live.needs_verification(client, {}, []))
            client.post.assert_not_called()

    async def test_meridian_uses_verified_phone_result_without_fish_synthesis(self):
        await self.check_native_result(delegated=True)

    async def test_native_audio_before_caption_cannot_bypass_verification(self):
        await self.check_native_result(delegated=False)

    async def check_native_result(self, delegated):
        result = asyncio.get_running_loop().create_future()
        audio = base64.b64encode(VOICE).decode()

        async def live(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            await socket.receive_json()
            await socket.send_json({'type': 'session.started'})
            for _ in range(2):
                await socket.receive_json()
            await socket.send_json({'type': 'session.input_transcript.delta', 'end_ms': 120,
                                    'delta': 'Unverified partial'})
            if delegated:
                for _ in range(2):
                    await socket.send_json({'type': 'session.delegation.created', 'offset_ms': 140,
                                            'delegation': {'id': 'd', 'target': 'client'}})
            await socket.send_json({'type': 'session.output_audio.delta', 'delta': audio})
            if delegated:
                for expected in ('d',):
                    ack = await socket.receive_json()
                    self.assertEqual((ack['type'], ack['delegation_id'], ack['content']),
                                     ('session.thinking.append', expected, ''))
            result.set_result(await socket.receive_json())
            await socket.send_json({'type': 'session.output_audio.delta', 'delta': audio})
            await socket.receive()
            return socket

        mock = web.Application()
        mock.router.add_get('/live', live)
        text = 'Will I need sunscreen in Miami tomorrow?'
        async with TestServer(mock) as server:
            with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))), \
                 patch.object(gpt_live, 'needs_verification', return_value=True), \
                 patch.object(jarvis, 'Speech') as fish, \
                 patch.object(gpt_live, 'transcribe', return_value=text) as final, \
                 patch('fish_trial.ask_model', return_value='{"intent":"weather","places":["Miami"],"question":"Will I need sunscreen tomorrow?"}'):
                path = '/v1/live/stream?actions=2&timezone=America/New_York'
                async with self.client.ws_connect(path, headers=self.auth) as socket:
                    ready = await socket.receive_json(timeout=2)
                    self.assertNotIn('jarvis', ready)
                    route = '/v1/fish/sessions/' + ready['id']
                    for i, data in enumerate((VOICE, QUIET), 1):
                        await socket.send_json(dict(type='audio', sequence=i, audio=base64.b64encode(data).decode()))
                    for kind in ('interrupted', 'live_user_caption', 'action.final'):
                        event = await socket.receive_json(timeout=3)
                        self.assertEqual(event['type'], kind)
                    self.assertEqual(event['text'], text)
                    final.assert_awaited_once()
                    body = {'id': event['id']}
                    for payload in (body, dict(body, answer='High UV index.')):
                        ack = await self.client.post(route+'/weather', headers=self.auth, json=payload)
                        self.assertEqual(ack.status, 204)
                    update = await asyncio.wait_for(result, 2)
                    self.assertEqual(update['delegation_id'], 'd' if delegated else None)
                    self.assertIn('High UV index.', update['content'])
                    self.assertEqual((await socket.receive_json(timeout=2))['audio'], audio)
                    row = self.app['fish_trial'].db.execute(
                        "SELECT fields FROM fish_timing WHERE digest=?", (event['id'],)).fetchone()
                    fields = json.loads(row[0])
                    self.assertIn('route_ms', fields)
                    self.assertGreaterEqual(fields['last_caption_to_first_pcm_ms'], 0)
                    fish.assert_not_called()

    async def test_new_delegation_while_waiting_for_receipt_uses_only_new_audio(self):
        waiting = asyncio.Event()
        received = asyncio.get_running_loop().create_future()
        second = VOICE * 2

        async def live(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            await socket.receive_json()
            await socket.send_json({'type': 'session.started'})
            for index, words in enumerate(('Check the forecast.', 'Look up my notes.'), 1):
                for _ in range(2):
                    await socket.receive_json()
                await socket.send_json({'type': 'session.input_transcript.delta',
                                        'end_ms': index * 1000, 'delta': words})
                await socket.send_json({'type': 'session.delegation.created', 'offset_ms': index * 1000,
                                        'delegation': {'id': str(index), 'target': 'client'}})
                ack = await socket.receive_json()
                self.assertEqual(ack['type'], 'session.thinking.append')
            received.set_result(await socket.receive_json())
            await socket.receive()
            return socket

        async def wait_for_receipt(*args):
            waiting.set()
            await asyncio.Future()

        mock = web.Application()
        mock.router.add_get('/live', live)
        async with TestServer(mock) as server:
            with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))), \
                 patch.object(gpt_live, 'transcribe', side_effect=['Check the forecast.', 'Look up my notes.']) as stt, \
                 patch.object(FishTrial, 'navigation_delivery', side_effect=wait_for_receipt) as delivery, \
                 patch('fish_trial.ask_model', side_effect=['{"intent":"weather","places":["Boston"],"question":"Forecast?"}',
                                                          '{"intent":"memory"}']), \
                 patch('live_context.lookup', return_value={'title': 'Recovered notes'}):
                self.client.server.app['config']['LIVE_PARALLEL_LOOKUP'] = False
                path = '/v1/live/stream?actions=2&timezone=America/New_York'
                async with self.client.ws_connect(path, headers=self.auth) as socket:
                    await socket.receive_json()
                    for i, data in enumerate((VOICE, QUIET, second, QUIET), 1):
                        if i == 3:
                            await asyncio.wait_for(waiting.wait(), 2)
                        await socket.send_json(dict(type='audio', sequence=i, audio=base64.b64encode(data).decode()))
                    reply = await asyncio.wait_for(received, 2)
                    self.assertEqual(reply['delegation_id'], '2')
                    self.assertIn('Recovered notes', reply['content'])
                    self.assertEqual(stt.await_args.args[2], second + QUIET)
                    delivery.assert_awaited_once()

    async def test_native_reply_survives_continuous_mic_energy(self):
        # Voice activity on the mic is not a new transcript or authority to act.
        audio = base64.b64encode(VOICE).decode()
        async def live(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            await socket.receive_json()
            await socket.send_json({'type': 'session.started'})
            await socket.send_json({'type': 'session.output_audio.delta', 'delta': audio})
            await socket.send_json({'type': 'session.output_transcript.delta', 'end_ms': 50,
                                    'delta': 'An unwanted setup acknowledgment.'})
            await socket.receive_json()
            await socket.send_json({'type': 'session.input_transcript.delta', 'end_ms': 200,
                                    'delta': 'Explain how rainbows form.'})
            await socket.send_json({'type': 'session.output_audio.delta', 'delta': audio})
            await socket.receive()
            return socket

        mock = web.Application()
        mock.router.add_get('/live', live)
        async with TestServer(mock) as server:
            with patch.object(gpt_live, 'LIVE_URL', str(server.make_url('/live'))), \
                 patch.object(gpt_live, 'needs_verification', return_value=False) as check, \
                 patch.object(gpt_live, 'transcribe') as transcribe:
                path = '/v1/live/stream?actions=2&timezone=America/New_York'
                async with self.client.ws_connect(path, headers=self.auth) as socket:
                    await socket.receive_json()
                    await socket.send_json(dict(type='audio', sequence=1, audio=audio))
                    for kind in ('interrupted', 'live_user_caption', 'pcm_audio'):
                        self.assertEqual((await socket.receive_json(timeout=1))['type'], kind)
                    check.assert_awaited_once()
                    transcribe.assert_not_awaited()
