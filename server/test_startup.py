import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from aiohttp.test_utils import TestClient, TestServer
from app import create_app


class StartupTest(unittest.IsolatedAsyncioTestCase):
    async def test_authenticated_redacted_idempotent_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'events.db'
            app = create_app({'DEVICE_TOKEN': 'device', 'STARTUP_DB': path,
                              'ATTENTION_DB': ':memory:', 'WATCH_GATEWAY_PORT': 0})
            async with TestClient(TestServer(app)) as client:
                event = dict(id=str(uuid.uuid4()), started=123, elapsed=400,
                             origin='intent', stage='microphone', result='failed', build='1')
                route = '/v1/startup'
                self.assertEqual((await client.post(route, json=[event])).status, 401)
                headers = {'Authorization': 'Bearer device'}
                for invalid in [dict(event, text='private'), dict(event, stage='private')]:
                    response = await client.post(route, headers=headers, json=[event, invalid])
                    self.assertEqual(response.status, 400)
                    self.assertFalse(path.exists())
                for _ in range(2):
                    response = await client.post(route, headers=headers, json=[event])
                    self.assertEqual(response.status, 204)
                with sqlite3.connect(path) as db:
                    self.assertEqual(db.execute('select count(*) from attempts').fetchone()[0], 1)
