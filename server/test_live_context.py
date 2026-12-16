import sqlite3
import tempfile
from datetime import timezone
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch
import live_context


class SearchTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        path = self.home / 'index'
        self.config = dict(FISH_T3_PROJECT_DB=str(path), VOICE_DIRECT_T3_ENABLED=True)
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        with db:
            db.executescript("""
                CREATE TABLE projection_projects(project_id, title, deleted_at);
                CREATE TABLE orchestration_v2_projection_threads(thread_id,project_id,title,updated_at,deleted_at);
                CREATE TABLE orchestration_v2_projection_runs(thread_id,ordinal,status);
                INSERT INTO projection_projects VALUES(1,'Mosaic',NULL);
                INSERT INTO orchestration_v2_projection_runs VALUES(1,1,'failed'),(1,2,'completed');
            """)
            db.executemany("INSERT INTO orchestration_v2_projection_threads VALUES(?,1,?,?,NULL)",
                           [(i, f'Illustration {i}', f'2025-02-{i:02}T01:00:00.000Z') for i in range(1, 25)])

    def search(self, **args):
        return live_context.lookup('activity', self.config, live_context.query(dict(intent='activity', **args)),
                                   timezone.utc)

    def test_filters_apply_before_result_budget(self):
        result = self.search(project='mOs', status='completed', terms=['illustration'], through='2025-02-02')
        self.assertEqual(result['matches'], 1)
        self.assertEqual(result['results'][0]['title'], 'Illustration 1')
        self.assertEqual(self.search(status='failed')['matches'], 0)
        self.assertEqual(self.search(terms=["' OR 1=1 --"])['matches'], 0)
        self.assertEqual(len(self.search(limit=16)['results']), 16)
        self.assertEqual(self.search(oldest_first=True, limit=1)['results'], result['results'])
        result = self.search()
        import tiktoken
        message = live_context.commentary(result)
        self.assertIn('"more_results_available":true', message)
        self.assertLessEqual(len(tiktoken.get_encoding('o200k_base').encode_ordinary(message)), 500)
        self.assertEqual(self.search(group_by='project')['results'], [{'project': 'Mosaic', 'count': 24}])
        self.assertNotIn('results', self.search(group_by='count'))
        self.assertEqual(result['matches'], 24)

    def test_activity_evidence_distinguishes_order_from_list_size(self):
        for oldest, title in [(False, 'Illustration 24'), (True, 'Illustration 1')]:
            text = live_context.search_commentary('activity', self.config,
                                                  dict(oldest_first=oldest), timezone.utc)
            self.assertIn(title, text)
            self.assertIn('oldest update first' if oldest else 'latest update first', text)
            self.assertIn('more_results_available', text)
            self.assertNotIn('truncated', text)
            self.assertTrue(live_context.fits_commentary(text))

    def test_count_scope_and_status_totals_follow_the_index(self):
        with self.subTest('all states'):
            counts = self.search(group_by='count')
            self.assertEqual(counts['filters'], {})
            self.assertEqual(counts['by_status'], {'completed': 1, 'unknown': 23})
            self.assertEqual(sum(counts['by_status'].values()), counts['matches'])
        with self.subTest('time window'):
            limited = self.search(group_by='count', since='2025-02-02')
            self.assertEqual(limited['by_status'], {'unknown': 23})
            self.assertEqual(limited['filters'], {'since': '2025-02-02'})
        with self.subTest('one state'):
            exact = self.search(group_by='count', status='completed')
            self.assertNotIn('by_status', exact)
            self.assertEqual(exact['filters'], {'status': 'completed'})
            self.assertEqual(exact['matches'], 1)

    def test_oversized_filters_do_not_break_live_session(self):
        message = live_context.search_commentary('activity', self.config,
                    dict(group_by='count', project='large ' * 900), timezone.utc)
        self.assertTrue(live_context.fits_commentary(message))
        self.assertIn('unavailable', message)

    def test_invalid_filter_and_disabled_access(self):
        for args in [dict(limit=True), dict(since='bad'), dict(terms='word'), dict(sql='DROP TABLE')]:
            with self.assertRaises(ValueError):
                self.search(**args)
        self.config['VOICE_DIRECT_T3_ENABLED'] = False
        self.assertIn('unavailable', self.search())

    def test_memory_search_reaches_end_of_document(self):
        directory = self.home / '.hermes/profiles/voice/memories'
        directory.mkdir(parents=True)
        (directory / 'USER.md').write_text('private unrelated line')
        (directory / 'MEMORY.md').write_text('unrelated\n' * 500 + 'Prefers watercolor')
        with patch.object(Path, 'home', return_value=self.home):
            result = live_context.lookup('memory', {}, {'terms': ['WATER']}, timezone.utc)
        self.assertEqual(result['results'], ['Prefers watercolor'])

    def test_memory_ranking_and_partial_sources(self):
        directory = self.home / '.hermes/profiles/voice/memories'
        directory.mkdir(parents=True)
        with patch.object(Path, 'home', return_value=self.home):
            args = dict(terms=['cafe', 'vanilla'])
            self.assertIn('unavailable', live_context.lookup('memory', {}, args, timezone.utc))
            (directory / 'USER.md').write_text('Café mocha\n§\nVanilla café\nVanilla café\nElsewhere')
            partial = live_context.lookup('memory', {}, args, timezone.utc)
            self.assertTrue(partial['partial'])
            self.assertEqual(partial['results'], ['Vanilla café', 'Café mocha'])
            (directory / 'MEMORY.md').write_text('Café mocha\nVanilla tea')
            complete = live_context.lookup('memory', {}, args, timezone.utc)
            self.assertNotIn('partial', complete)
            self.assertEqual(complete['matches'], 3)
            self.assertNotIn('§', live_context.lookup('memory', {}, {}, timezone.utc)['results'])


class WeatherContextTests(IsolatedAsyncioTestCase):
    async def test_scope_and_expiration(self):
        cache = live_context.RecentWeather()
        with patch('live_context.time.monotonic', return_value=30):
            hint = cache.named_place(dict(intent='weather', places=['Montréal, Canada']))
            self.assertIsNone(cache.begin('a', 'zone'))
            cache.end('a', 'zone', hint)
            self.assertEqual(cache.begin('b', 'zone')[2], 'Montréal, Canada')
            self.assertIsNone(cache.begin('c', 'zone'))
            cache.end('b', 'zone', hint)
            cache.end('c', 'zone', hint)
            self.assertIsNone(cache.begin('d', 'zone'))
            cache.end('d', 'zone', hint)
            self.assertIsNone(cache.begin('e', 'elsewhere'))
            cache.end('e', 'elsewhere', hint)
        with patch('live_context.time.monotonic', return_value=331):
            self.assertIsNone(cache.begin('f', 'elsewhere'))

    def test_reject_missing_precise_and_ambiguous_places(self):
        for places in [[None], ['40.1, -75.0'], ['12 King St'], ['A', 'B'], [], ['one\ntwo']]:
            self.assertIsNone(live_context.RecentWeather.named_place(dict(intent='weather', places=places)))
        self.assertIsNone(live_context.RecentWeather.named_place(dict(intent='directions', place='City')))
