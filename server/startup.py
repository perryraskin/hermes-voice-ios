"""Device-authenticated startup diagnostics. Only structured metadata leaves the phone."""
import math
from pathlib import Path
import re
import sqlite3
import time
from contextlib import closing
from uuid import UUID

from aiohttp import web

DATABASE = Path.home() / '.config/hermes-voice/startup.db'
STAGES = {'intent', 'activity', 'connection', 'permission', 'transport', 'microphone',
          'listening', 'timeout', 'cancelled', 'retry'}
RESULTS = {'success', 'failed', 'cancelled', 'interrupted'}


def validate(event):
    if not isinstance(event, dict) or set(event) != {'id', 'origin', 'stage', 'started', 'elapsed', 'result', 'build'}:
        raise ValueError
    if (event['origin'] not in {'intent', 'retry', 'connection'} or event['stage'] not in STAGES or event['result'] not in RESULTS
            or type(event['started']) not in (int, float) or not math.isfinite(event['started'])
            or not 0 <= event['started'] <= 4102444800
            or type(event['elapsed']) is not int or not 0 <= event['elapsed'] <= 600000
            or not re.fullmatch(r'[0-9.]{1,24}', event['build'])):
        raise ValueError
    return (str(UUID(event['id'])), event['stage'], event['result'], event['build'],
            event['started'], event['elapsed'], event['origin'])


async def receive(request):
    try:
        events = await request.json()
        if not isinstance(events, list) or not 1 <= len(events) <= 40:
            raise ValueError
        rows = [validate(e) for e in events]
    except (ValueError, TypeError, AttributeError):
        raise web.HTTPBadRequest()
    path = Path(request.app['config'].get('STARTUP_DB', DATABASE))
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute('''CREATE TABLE IF NOT EXISTS attempts(
            id TEXT PRIMARY KEY, stage TEXT, result TEXT, build TEXT,
            started REAL, elapsed INTEGER, origin TEXT, received REAL, exported INTEGER DEFAULT 0)''')
        db.executemany('INSERT OR IGNORE INTO attempts VALUES(?,?,?,?,?,?,?,?,0)',
                       [(*row, time.time()) for row in rows])
        db.execute('DELETE FROM attempts WHERE received < ?', (time.time() - 30 * 86400,))
    return web.Response(status=204)
