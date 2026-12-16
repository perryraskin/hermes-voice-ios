import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import TestCase

from live_lookup_probe import summarize, variants


class ProbeTests(TestCase):
    def test_reproducible_cases_and_nearest_rank(self):
        cases = list(variants(12))
        self.assertEqual(len(cases), 16)
        self.assertEqual(cases, list(variants(12)))
        self.assertNotEqual(cases, list(variants(13)))
        self.assertEqual(summarize([(i > 1, i) for i in range(20, 0, -1)]),
                         dict(total=20, passed=19, median_ms=10.5, p95_ms=19))

    def test_speech_report_and_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log, clip, report = root / 'log', root / 'private', root / 'report'
            script = Path(__file__).resolve().parents[1] / 'scripts/live_speech_probe.py'
            log.write_text('live started voice=alder\n')
            def run(event, output):
                clip.write_text(f"with open({str(log)!r}, 'a') as f: print({event!r}, file=f)")
                return subprocess.run([sys.executable, str(script), '--log', str(log), '--gap', '0',
                                       '--timeout', '1', '--player', sys.executable, '--max-ms', '500',
                                       '--report', str(output), str(clip)], text=True, capture_output=True)
            result = run('live reply check reused=False wait_ms=123 verify=True\n'
                         'live restarting early read after continuation\n'
                         'live early read lead_ms=500 audio_wait_ms=10 lookup_wait_ms=30 caption_reused=True\n'
                         'live suppressed speech drain_ms=100\nlive result injection timeout\n'
                         'private last_caption_to_first_pcm_ms=501', report)
            self.assertEqual(json.loads(report.read_text())['stages'], [
                dict(restarted=True, lead_ms=500, audio_wait_ms=10, lookup_wait_ms=30, caption_reused=True,
                     drain_ms=100, ack_timeout=True, reply_check_reused=False, reply_check_wait_ms=123)])
            self.assertIn('exceeded budget', result.stderr)
            self.assertEqual(json.loads(report.read_text())['max_ms'], 501)
            self.assertNotIn('private', report.read_text())
            self.assertIn('new report path', run('ignored', log).stderr)
            self.assertIn('Call changed', run('live closed voice=alder', root / 'other').stderr)
