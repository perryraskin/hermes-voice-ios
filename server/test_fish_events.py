import unittest

from fish_events import finalized_speech


def snapshot(*items, session='room'):
    return {'session_id': session, 'items': list(items)}


def spoken(number, content='Next', **fields):
    return {'id': f'message-{number}', 'turn_id': number, 'role': 'user', 'type': 'message',
            'content': content, 'started_at': f'2026-12-04T02:36:{number:02d}.100Z',
            'ended_at': f'2026-12-04T02:36:{number:02d}.500Z', **fields}


class FishSpeechTests(unittest.TestCase):
    def test_trimmed_history_keeps_each_identical_utterance_distinct(self):
        turns = [finalized_speech('room', snapshot(spoken(i))) for i in (1, 2, 3)]
        self.assertEqual([turn.history[-1]['content'] for turn in turns], ['Next'] * 3)
        self.assertEqual(len({turn.key for turn in turns}), 3)
        receipt = {'role':'assistant','content':'Okay.','ended_at':'2026-12-04T02:36:04Z'}
        retried = finalized_speech('room', snapshot(spoken(3), receipt))
        self.assertEqual(retried, turns[2])
        self.assertTrue(turns[0].finished_at < turns[1].finished_at < turns[2].finished_at)

    def test_explicit_readback_can_use_provider_history_while_callback_history_is_trimmed(self):
        question = {'role': 'assistant', 'content': 'Publish the preview. Should I send that?',
                    'ended_at': '2026-12-04T02:36:02Z'}
        turn = finalized_speech('room', snapshot(spoken(1, 'Publish the preview.'), question, spoken(3, 'Yes')))
        self.assertEqual(turn.previous_key, finalized_speech('room', snapshot(spoken(1))).key)
        self.assertEqual(turn.history[-2]['content'], question['content'])

    def test_typed_partial_and_foreign_session_events_cannot_become_spoken_turns(self):
        for update in ({'ended_at': None}, {'started_at': None}, {'input_medium': 'text'},
                       {'input_medium': 'dtmf'}, {'interrupted': True}, {'id': ''}):
            with self.subTest(update):
                self.assertIsNone(finalized_speech('room', snapshot(spoken(1), spoken(2) | update)))
        self.assertIsNone(finalized_speech('other', snapshot(spoken(1))))
        self.assertNotEqual(finalized_speech('room', snapshot(spoken(1))).key,
                            finalized_speech('other', snapshot(spoken(1), session='other')).key)


if __name__ == '__main__':
    unittest.main()
