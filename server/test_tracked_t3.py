import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock


module = Path(__file__).resolve().parents[1] / 'hermes_plugin' / 'voice_tasks' / 'connector_tracking.py'
spec = importlib.util.spec_from_file_location('voice_connector_tracking', module)
tracking = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tracking)


def response(**data):
    return json.dumps({'ok': True, 'result': data})


class TrackedT3Tests(unittest.TestCase):
    key = 'voice-task-' + '1' * 32
    thread = 'worker-one'
    card = 't_1234'

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / 'launches.db'
        self.external = Mock()
        self.external.reserve.return_value = response(threadId=self.thread, link='https://example.invalid/thread')
        self.external.track.return_value = True
        self.external.send.return_value = response(threadId=self.thread, runId='run-one')
        self.external.read.return_value = response(thread={'threadId': self.thread})

    def phase(self, name, *, card=None, project='development'):
        # A new instance models each shared broker call, including after a restart.
        launcher = tracking.TrackedLaunch(self.db, self.external.reserve, self.external.send,
                                          self.external.read, self.external.track, self.external.finish,
                                          record_reservation=self.external.record_reservation, sleep=self.external.sleep)
        return launcher.handoff(name, self.key, card or self.card, 'owner-session',
                                 'Voice direct T3 check', project, 'Reply with a word.')

    def test_reserves_idle_and_tracks_before_a_single_native_send(self):
        self.assertEqual(self.phase('prepare')['status'], 'prepared')
        self.external.send.assert_not_called()
        self.assertEqual(self.phase('prepare')['thread'], self.thread)
        self.assertEqual(self.phase('start')['status'], 'started')
        self.assertEqual(self.phase('start')['status'], 'started')
        self.assertEqual(self.phase('start', card='t_5678'), tracking.UNKNOWN)
        self.assertEqual(self.phase('start', project='another'), tracking.UNKNOWN)
        self.assertEqual([call[0] for call in self.external.mock_calls],
                         ['reserve', 'record_reservation', 'track', 'send', 'finish'])
        self.assertEqual(self.external.send.call_args.args[1], self.key)

    def test_tracking_failure_never_submits(self):
        self.phase('prepare')
        self.external.track.return_value = False
        self.assertEqual(self.phase('start')['status'], 'not_started')
        self.external.send.assert_not_called()

    def test_board_tracking_requires_the_same_thread_and_owner_wake(self):
        board = self.db.with_name('board.db')
        with sqlite3.connect(board) as db:
            db.executescript('''CREATE TABLE tasks (id TEXT, idempotency_key TEXT, session_id TEXT, status TEXT);
                CREATE TABLE kanban_notify_subs (task_id TEXT, platform TEXT, chat_id TEXT, user_id TEXT,
                    chat_type TEXT, notifier_profile TEXT, delivery_mode TEXT);
                INSERT INTO tasks VALUES ('t_1234','t3:worker-one','owner-session','blocked');
                INSERT INTO kanban_notify_subs VALUES ('t_1234','bluebubbles','any;-;owner','owner',
                    'dm','imessage','wake');''')
        self.assertTrue(tracking.has_owner_board_wake(board, 'owner', self.thread, 'owner-session', self.card))
        self.assertFalse(tracking.has_owner_board_wake(board, 'other', self.thread, 'owner-session', self.card))
        self.assertFalse(tracking.has_owner_board_wake(board, 'owner', 'different', 'owner-session', self.card))
        with sqlite3.connect(board) as db:
            db.execute("UPDATE kanban_notify_subs SET delivery_mode='notify'")
        self.assertFalse(tracking.has_owner_board_wake(board, 'owner', self.thread, 'owner-session', self.card))

    def test_uncertain_native_send_is_reconciled_without_a_second_send(self):
        self.phase('prepare')
        self.external.send.side_effect = TimeoutError
        self.external.read.side_effect = ['{}', response(thread={'threadId': self.thread}, firstUserMessage='Unrelated'),
                                         response(thread={'threadId': self.thread, 'latestRunId': 'run-one', 'runCount': 1},
                                                  firstUserMessage=f'Voice request: {self.key}')]
        self.assertEqual(self.phase('start')['status'], 'started')
        self.assertEqual(self.external.sleep.call_count, 3)
        self.assertEqual(self.phase('status')['status'], 'started')
        self.external.send.assert_called_once()

    def test_rejected_send_and_idle_snapshot_close_as_not_started(self):
        self.phase('prepare')
        self.external.send.return_value = json.dumps({'ok': False, 'tool': 't3_thread_send'})
        self.external.read.return_value = response(thread={'threadId': self.thread, 'status': 'idle', 'runCount': 0})
        self.assertEqual(self.phase('start')['status'], 'not_started')
        self.assertEqual(self.phase('status')['status'], 'not_started')
        self.external.finish.assert_called_once_with(self.thread, 'not_started', '')
        self.external.send.assert_called_once()

    def test_lookup_miss_marks_unverified_and_does_not_retry_send(self):
        self.phase('prepare')
        self.external.send.side_effect = TimeoutError
        self.external.read.return_value = '{}'
        self.assertEqual(self.phase('start')['status'], 'unverified')
        self.assertEqual(self.external.read.call_count, 3)
        self.external.finish.assert_called_once_with(self.thread, 'unverified', '')
        self.assertEqual(self.phase('start')['status'], 'unverified')
        self.external.send.assert_called_once()

    def test_lost_idle_create_response_cannot_start_or_create_twice(self):
        self.external.reserve.side_effect = TimeoutError
        self.assertEqual(self.phase('prepare'), tracking.UNKNOWN)
        self.assertEqual(self.phase('prepare'), tracking.UNKNOWN)
        self.assertEqual(self.phase('start'), tracking.UNKNOWN)
        self.external.reserve.assert_called_once()
        self.external.send.assert_not_called()
