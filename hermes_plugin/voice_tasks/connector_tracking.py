"""Tracked first runs for the existing connector broker's T3 handoff."""
from contextlib import closing, contextmanager
import hashlib
import json
import os
import re
import sqlite3
from subprocess import TimeoutExpired
import time


REQUEST = re.compile(r'voice-task-[0-9a-f]{32}')
CARD = re.compile(r't_[0-9a-f]+')
UNKNOWN = {'status': 'unverified'}
RESERVE_SECONDS = 10
SEND_SECONDS = 35
READ_SECONDS = 4
RECOVERY_DELAYS = (2, 5, 10)
UNVERIFIED_SECONDS = 15 * 60


def result(output):
    try:
        envelope = json.loads(output)
        if envelope.get('ok') is True and isinstance(envelope.get('result'), dict):
            return envelope['result']
    except (AttributeError, TypeError, ValueError):
        pass
    return {}


def matching_run(snapshot, thread, key):
    meta = snapshot.get('thread') or {}
    if meta.get('threadId') == thread and snapshot.get('firstUserMessage') == f'Voice request: {key}':
        return snapshot.get('firstUserRunId') or (meta.get('latestRunId') if meta.get('runCount') == 1 else None)
    return None


def attempt(call, *args):
    try:
        return call(*args)
    except (OSError, TimeoutExpired):
        return ''


def has_owner_board_wake(path, owner, thread, session, card):
    if not owner:
        return False
    # SQLite may need to open WAL side files. Query-only mode still prevents
    # this connection from changing the board.
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=4)) as db:
        db.execute('PRAGMA query_only=ON')
        return db.execute('''SELECT 1 FROM tasks AS t JOIN kanban_notify_subs AS n ON n.task_id=t.id
            WHERE t.id=? AND t.idempotency_key=? AND t.session_id=? AND t.status='blocked'
              AND n.platform='bluebubbles' AND n.chat_id=? AND n.user_id=? AND n.chat_type='dm'
              AND n.notifier_profile='imessage' AND n.delivery_mode='wake' ''',
            (card, f't3:{thread}', session, f'any;-;{owner}', owner)).fetchone() is not None


def has_voice_launch_proof(path, request):
    if not REQUEST.fullmatch(request):
        return False
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
            return db.execute('''SELECT 1 FROM voice_task_outcomes WHERE request=? AND expires>?
                AND status='t3_unverified' ''', (request, time.time())).fetchone() is not None
    except sqlite3.Error:
        return False


def reserved_board_card(path, thread, session):
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=4)) as db:
        db.execute('PRAGMA query_only=ON')
        row = db.execute("SELECT id FROM tasks WHERE idempotency_key=? AND session_id=? AND status='blocked'",
                         (f't3:{thread}', session)).fetchone()
        return row[0] if row else None


class TrackedLaunch:
    def __init__(self, path, launch_idle, send, read, track, finish, *, record_reservation, sleep=time.sleep):
        self.path = path
        self.launch_idle, self.send, self.read, self.track = launch_idle, send, read, track
        self.finish, self.sleep = finish, sleep
        self.record_reservation = record_reservation
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        with self.db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS voice_launches (
                request TEXT PRIMARY KEY, scope TEXT NOT NULL, state TEXT NOT NULL,
                thread TEXT UNIQUE, link TEXT, card TEXT)''')

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=4)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def handoff(self, phase, key, card, session, title, project, prompt):
        if not REQUEST.fullmatch(key) or not session or not project or phase not in ('prepare', 'start', 'status'):
            return UNKNOWN
        if phase != 'prepare' and not CARD.fullmatch(card):
            return UNKNOWN
        scope = hashlib.sha256(json.dumps([session, title, project, prompt]).encode()).hexdigest()
        with self.db() as db:
            reserved = phase == 'prepare' and db.execute(
                "INSERT OR IGNORE INTO voice_launches (request,scope,state) VALUES (?,?,'reserving')",
                (key, scope)).rowcount
            row = db.execute('SELECT * FROM voice_launches WHERE request=? AND scope=?', (key, scope)).fetchone()

        if reserved:
            # No prompt is supplied here. A lost or late response can leave an
            # idle shell, but it cannot execute work or cause a second create.
            created = result(attempt(self.launch_idle, title, project, key))
            thread, link = created.get('threadId'), created.get('link')
            if not isinstance(thread, str) or not thread or not isinstance(link, str) or not link:
                return UNKNOWN
            # The expiry sweep knows about the reservation before the gateway
            # can create a board card, including if the gateway stops mid-call.
            self.record_reservation(thread, link, session, title, key)
            with self.db() as db:
                db.execute("UPDATE voice_launches SET state='prepared',thread=?,link=? WHERE request=?",
                           (thread, link, key))
            return {'status': 'prepared', 'thread': thread, 'link': link}
        if not row or not row['thread']:
            return UNKNOWN
        thread, link = row['thread'], row['link']
        if phase == 'prepare':
            return {'status': row['state'], 'thread': thread, 'link': link}
        if row['card'] and row['card'] != card:
            return UNKNOWN

        if phase == 'start' and row['state'] == 'prepared':
            with self.db() as db:
                claimed = db.execute("""UPDATE voice_launches SET state='submitting',card=?
                    WHERE request=? AND state='prepared'""", (card, key)).rowcount
            if claimed:
                try:
                    armed = self.track(thread, link, session, title, card, key)
                except (OSError, sqlite3.Error):
                    armed = False
                if not armed:
                    return self.settle(key, thread, link, card, 'not_started')
                return self.send_once(key, thread, link, card, prompt)

        with self.db() as db:
            row = db.execute('SELECT state,card FROM voice_launches WHERE request=?', (key,)).fetchone()
        if row['card'] == card and row['state'] in ('started', 'not_started', 'unverified'):
            return {'status': row['state'], 'thread': thread, 'link': link, 'card': card}
        return UNKNOWN

    def send_once(self, key, thread, link, card, prompt):
        output = attempt(self.send, thread, key, f'Voice request: {key}\n\n{prompt}')
        accepted = result(output)
        if accepted.get('threadId') == thread and accepted.get('runId') and accepted.get('delivery') != 'steered':
            return self.settle(key, thread, link, card, 'started', accepted['runId'])
        snapshot = {}
        for delay in RECOVERY_DELAYS:
            self.sleep(delay)
            # The stable request key pins this reserved thread and identifies
            # our exact first prompt. These checks never send it again.
            snapshot = result(attempt(self.read, thread))
            run_id = matching_run(snapshot, thread, key)
            if run_id:
                return self.settle(key, thread, link, card, 'started', run_id)
        try:
            reply = json.loads(output)
        except (TypeError, ValueError):
            reply = {}
        meta = snapshot.get('thread') or {}
        declined = (isinstance(reply, dict) and reply.get('ok') is False and reply.get('tool') == 't3_thread_send'
                    and meta.get('threadId') == thread and meta.get('status') == 'idle' and meta.get('runCount') == 0)
        return self.settle(key, thread, link, card, 'not_started' if declined else 'unverified')

    def settle(self, key, thread, link, card, state, run_id=''):
        self.finish(thread, state, run_id)
        with self.db() as db:
            db.execute('UPDATE voice_launches SET state=? WHERE request=?', (state, key))
        return {'status': state, 'thread': thread, 'link': link, 'card': card}
