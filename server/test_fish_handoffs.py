import unittest

from fish_handoffs import interpret_handoff, interpret_return, readback_seen


class SemanticVerdictTests(unittest.TestCase):
    def test_consultation_and_assignment_are_distinct(self):
        self.assertEqual(interpret_handoff({'intent': 'consult'}, {}, None), {'intent': 'consult'})
        value = {'intent': 'handoff', 'route': 'imessage', 'goal': 'Look for the receipt', 'effect': 'internal'}
        self.assertEqual(interpret_handoff(value, {}, None)['effect'], 'external')

    def test_named_project_must_be_offered(self):
        value = {'intent': 'handoff', 'route': 't3', 'goal': 'Check the build', 'effect': 'internal', 'project': 3}
        self.assertEqual(interpret_handoff(value, {1: 'valid-project'}, None)['intent'], 'clarify')

    def test_confirmation_uses_only_the_exact_active_proposal(self):
        reply = {'intent': 'handoff_confirm'}
        self.assertEqual(interpret_handoff(reply, {}, None)['intent'], 'clarify')
        self.assertEqual(interpret_handoff(dict(reply, goal='a different task'), {}, {'goal': 'original'})['intent'],
                         'clarify')
        self.assertEqual(interpret_handoff(reply, {}, {'goal': 'original'}), reply)

    def test_correction_returns_a_new_proposal(self):
        reply = {'intent': 'handoff', 'route': 't3', 'effect': 'internal', 'goal': 'Draft a revised note'}
        pending = {'goal': 'Send the original note'}
        self.assertEqual(interpret_handoff(reply, {}, pending)['effect'], 'external')

    def test_call_verdict_cannot_amend_and_confirm_in_one_turn(self):
        self.assertEqual(interpret_return({'intent': 'confirm', 'answer': 'Use production'}, 'Use staging'),
                         {'intent': 'other'})
        self.assertEqual(interpret_return({'intent': 'confirm'}, None), {'intent': 'other'})
        self.assertEqual(interpret_return({'intent': 'confirm'}, 'Use staging'), {'intent': 'confirm'})

    def test_readback_must_be_the_last_assistant_turn_and_follow_its_owner_turn(self):
        owner = 'Run the check'
        prompt = 'Send that?'
        heard = [{'role': 'user', 'content': owner}, {'role': 'assistant', 'content': prompt},
                 {'role': 'user', 'content': 'You have my permission'}]
        self.assertTrue(readback_seen(heard, owner, prompt))
        self.assertFalse(readback_seen([*heard[:-1], {'role': 'assistant', 'content': 'Different'}, heard[-1]],
                                       owner, prompt))
        self.assertFalse(readback_seen(heard, 'A different request', prompt))


class ProjectDescriptionTests(unittest.TestCase):
    def test_descriptions_come_from_the_voice_briefing(self):
        import json, sqlite3, tempfile
        from pathlib import Path
        from fish_handoffs import projects
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'state.sqlite'
            with sqlite3.connect(db) as conn:
                conn.execute('CREATE TABLE projection_projects (project_id, title, deleted_at, archived_at)')
                conn.executemany('INSERT INTO projection_projects VALUES (?,?,NULL,NULL)',
                                 [('p1', 'Mergefox'), ('p2', 'Album Sync')])
            briefing = Path(tmp) / 'briefing.json'
            briefing.write_text(json.dumps({'projects': [{'id': 'p1', 'about': 'Code review for iPhone. ' * 9}]}))
            rows = projects({'FISH_T3_PROJECT_DB': str(db), 'VOICE_BRIEFING_JSON': str(briefing)})
            self.assertEqual([r['title'] for r in rows], ['Album Sync', 'Mergefox'])
            self.assertNotIn('about', rows[0])
            self.assertEqual(len(rows[1]['about']), 90)
            briefing.write_text('not json')
            self.assertNotIn('about', projects({'FISH_T3_PROJECT_DB': str(db), 'VOICE_BRIEFING_JSON': str(briefing)})[1])
