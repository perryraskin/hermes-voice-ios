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

    async def test_analysis_error_is_reported(self):
        send = AsyncMock()
        worker = live_hybrid.Analysis(None, {}, send)
        with patch.object(live_hybrid, 'analyze', side_effect=asyncio.TimeoutError):
            await worker.start('job', [])
            await worker.task
        self.assertIn('could not be completed', send.await_args.args[1])
