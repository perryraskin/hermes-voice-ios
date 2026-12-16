import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

import live_context
import live_hybrid


class HybridTests(unittest.IsolatedAsyncioTestCase):
    def test_explicit_files_only(self):
        self.assertIsNone(live_hybrid.custom_voice({}))
        self.assertIsNone(live_hybrid.startup_context({}))
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'voice'
            config = {'LIVE_ALDER_FILE': str(path)}
            path.write_text('{}')
            self.assertIsNone(live_hybrid.custom_voice(config))
            voice = {'id': 'voice_test', 'prompt': 'Speak calmly.'}
            path.write_text(json.dumps(voice))
            self.assertEqual(live_hybrid.custom_voice(config), voice)
            path.write_text('old ' * 900 + '§Prefer brief responses.')
            notes = live_hybrid.startup_context({'LIVE_PREFERENCES_FILE': str(path)})
            self.assertIn('Prefer brief responses.', notes)
            self.assertNotIn('old ', notes)
            self.assertTrue(live_context.fits_commentary(notes))

    async def test_delayed_words_precede_playback(self):
        events = live_hybrid.Events()
        audio = {'type': 'session.output_audio.delta'}
        tail = {'type': 'session.input_transcript.delta', 'delta': ' tomorrow'}
        await events.pending.put(tail)
        self.assertTrue(events.defer_output(audio))
        self.assertIs(await events.next(), tail)
        self.assertIs(await events.next(), audio)
        delegation = {'type': 'session.delegation.created'}
        await events.pending.put(delegation)
        self.assertTrue(events.defer_output(audio))
        self.assertIs(await events.next(), delegation)
        self.assertFalse(events.replay)

    async def test_replacement_and_close_cancel_old_analysis(self):
        send = AsyncMock()
        worker = live_hybrid.Analysis(None, {}, send)
        started = asyncio.Event()

        async def analyze(http, config, turns):
            if turns:
                started.set()
                await asyncio.Future()
            return 'Verified comparison'

        with patch.object(live_hybrid, 'analyze', analyze):
            await worker.start('first', [1])
            await asyncio.wait_for(started.wait(), 1)
            await worker.start('second', [])
            await asyncio.wait_for(worker.task, 1)
            await worker.start('third', [1])
            await worker.close()
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args[0], 'second')
        self.assertIn('Verified comparison', send.await_args.args[1])

    async def test_analysis_delivery_budget(self):
        long = 'Long answer. ' * 1000
        for replies, expected in [
                (['Short answer'], 'Short answer'),
                ([long, 'A shorter comparison'], 'A shorter comparison'),
                ([long, long], 'could not be completed'),
                ([long, '  '], 'could not be completed'),
                ([long, asyncio.TimeoutError()], 'could not be completed')]:
            send = AsyncMock()
            worker = live_hybrid.Analysis(None, {}, send)
            with patch('fish_trial.ask_model', side_effect=replies) as ask:
                await worker.run('job', ['private question'])
            self.assertEqual(ask.await_count, len(replies))
            if len(replies) > 1:
                self.assertNotIn('private question', ask.await_args.args[2])
            send.assert_awaited_once()
            self.assertIn(expected, send.await_args.args[1])
            self.assertTrue(live_context.fits_commentary(send.await_args.args[1]))

    async def test_cancel_during_summary(self):
        started = asyncio.Event()
        async def ask(*args):
            started.set()
            await asyncio.Future()

        send = AsyncMock()
        worker = live_hybrid.Analysis(None, {}, send)
        with patch.object(live_hybrid, 'analyze', return_value='long ' * 2000), \
             patch('fish_trial.ask_model', side_effect=ask):
            await worker.start('job', [])
            await asyncio.wait_for(started.wait(), 1)
            await worker.close()
        send.assert_not_awaited()

    async def test_analysis_error_is_reported(self):
        send = AsyncMock()
        worker = live_hybrid.Analysis(None, {}, send)
        with patch.object(live_hybrid, 'analyze', side_effect=asyncio.TimeoutError):
            await worker.start('job', [])
            await worker.task
        self.assertIn('could not be completed', send.await_args.args[1])

    async def test_delegation_preempts_blocked_classifier(self):
        events = live_hybrid.Events()
        started = asyncio.Event()
        cancelled = asyncio.Event()
        async def check():
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        item = {'type': 'session.delegation.created'}
        async def packets():
            await started.wait()
            yield {'type': 'session.output_audio.delta'}
            yield item
        reader = asyncio.create_task(events.read(packets(), lambda event: event))
        result = await asyncio.wait_for(events.check_output(
            {'type': 'session.output_transcript.delta'}, live_hybrid.ReplyCheck(check), 1), 1)
        await reader
        self.assertIsNone(result)
        self.assertTrue(cancelled.is_set())
        self.assertIs(await events.next(), item)
        self.assertIsNone(await events.next())

    async def test_correction_during_check_precedes_buffered_audio(self):
        events = live_hybrid.Events()
        audio = {'type': 'session.output_audio.delta'}
        correction = {'type': 'session.input_transcript.delta', 'delta': ' actually'}
        started = asyncio.Event()
        async def check():
            started.set()
            await asyncio.Future()
        async def packets():
            await started.wait()
            yield correction
            await asyncio.Future()
        reader = asyncio.create_task(events.read(packets(), lambda event: event))
        try:
            decision = await asyncio.wait_for(events.check_output(
                audio, live_hybrid.ReplyCheck(check), 2), 1)
            self.assertIsNone(decision)
            self.assertIs(await events.next(), correction)
            self.assertIs(await events.next(), audio)
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    async def test_punctuation_does_not_cancel_check(self):
        events = live_hybrid.Events()
        self.assertFalse(events.new_input({'type': 'session.input_transcript.delta', 'delta': '!'}))
        check = live_hybrid.ReplyCheck(AsyncMock(return_value=False))
        self.assertFalse(await events.check_output({'type': 'session.output_audio.delta'}, check, 3))
