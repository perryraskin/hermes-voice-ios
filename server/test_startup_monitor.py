from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

spec = spec_from_file_location('monitor', Path(__file__).parents[1] / 'scripts/startup_monitor.py')
monitor = module_from_spec(spec)
spec.loader.exec_module(monitor)


class MonitorTest(unittest.TestCase):
    def test_repeated_failures_create_one_job_even_after_replay(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.execute('create table attempts(stage, build, elapsed, result, origin, started, id text default "attempt")')
        for origin in ['retry', 'intent', 'intent']:
            db.execute("insert into attempts(stage, build, elapsed, result, origin, started) values ('transport','123',580,'failed',?,100)", (origin,))
        self.assertEqual(monitor.recurring(db, 101), [])
        db.execute("insert into attempts(stage, build, elapsed, result, origin, started) values ('transport','123',590,'failed','intent',100)")
        row, = monitor.recurring(db, 101)
        self.assertEqual(row['attempt_ids'], 'attempt,attempt,attempt')
        self.assertEqual(monitor.recurring(db, 90000), [])
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitor, 'STATE', Path(tmp)), \
                patch.object(monitor, 'build_candidate') as build, patch.object(monitor.subprocess, 'run') as run:
            monitor.investigate(row)
            monitor.investigate(row)
            self.assertEqual(run.call_count, 2)
            build.assert_called_once()
            self.assertEqual(run.call_args.args[0][:2], ['codex', 'exec'])
