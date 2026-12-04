import asyncio
import importlib.util
import io
import json
import sqlite3
import sys
from contextlib import nullcontext
from types import SimpleNamespace
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import voice_tasks


class VoiceTasksTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = voice_tasks.Transcripts(Path(directory.name) / 'tasks.sqlite')
        self.deliver = Mock(return_value={'status': 'received'})
        self.tool = voice_tasks.VoiceTool(self.store, self.deliver)
        mark = patch.object(voice_tasks, 'mark_t3_board')
        self.mark_t3_board = mark.start()
        self.addCleanup(mark.stop)

    def test_task_handoff_uses_only_the_current_owner_transcript_once(self):
        spoken = 'Start a T3 task to verify the Mac Studio hostname.'
        prompt = self.store.record('voice-test', spoken, context='Assistant asked for clarification.')
        self.tool.observe(platform='api_server', session_id='voice-test', turn_id='task', user_message=prompt)
        result = json.loads(self.tool.assign(session_id='voice-test', turn_id='task'))
        self.assertEqual(result['status'], 'received')
        request_id, transcript = self.deliver.call_args.args
        self.assertTrue(request_id.startswith('voice-task-'))
        self.assertEqual(transcript, spoken)
        self.assertNotIn('Read-only knowledge consultation', transcript)
        self.tool.assign(session_id='voice-test', turn_id='task')
        self.deliver.assert_called_once()

    def test_context_dependent_owner_trigger_sends_composed_task_and_raw_speech(self):
        validate = Mock(return_value=True)
        tool = voice_tasks.VoiceTool(self.store, self.deliver, validate=validate)
        raw = 'Go ahead with option two.'
        task = 'Write an outline for the cloud photography guide.'
        history = [
            {'role': 'user', 'content': 'Give me two ways to start the cloud photography guide.'},
            {'role': 'assistant', 'content': 'Option one is an interview. Option two is writing an outline.'},
        ]
        context = voice_tasks.task_reference(history)
        prompt = self.store.record('fish-voice-test', raw, context=context)
        tool.observe(platform='api_server', session_id='fish-voice-test', turn_id='trigger', user_message=prompt)
        receipt = json.loads(tool.assign({'task': task}, session_id='fish-voice-test', turn_id='trigger'))
        envelope = {'composed_task': task, 'finalized_owner_transcript': raw,
                    'conversation_reference': history}
        validate.assert_called_once_with(envelope)
        self.assertEqual(self.deliver.call_args.args[1], voice_tasks.assignment_text(envelope))
        self.assertEqual(receipt, {'status': 'received', 'composed_task': task})
        tool.assign({'task': task}, session_id='fish-voice-test', turn_id='trigger')
        self.deliver.assert_called_once()

    def test_composed_task_without_trigger_or_supported_reference_never_dispatches(self):
        validate = Mock(return_value=False)
        tool = voice_tasks.VoiceTool(self.store, self.deliver, validate=validate)
        args = {'task': 'Send the client draft to Alex.'}
        result = tool.assign(args, session_id='fish-voice-test', turn_id='model-only')
        self.assertIn('no current', result)
        validate.assert_not_called()
        for speech, history in [
            ('Go ahead with that.', []),
            ('Go ahead with option two.', [
                {'role': 'user', 'content': 'Help me choose a format for the draft.'},
                {'role': 'assistant', 'content': 'Option two is a one-page brief.'},
            ]),
        ]:
            prompt = self.store.record('fish-voice-test', speech, context=voice_tasks.task_reference(history))
            tool.observe(platform='api_server', session_id='fish-voice-test', turn_id='trigger', user_message=prompt)
            result = json.loads(tool.assign(args, session_id='fish-voice-test', turn_id='trigger'))
            self.assertIn('clarify', result['error'])
            self.deliver.assert_not_called()
        validate.assert_called_once()

    def test_question_can_still_use_read_only_consultation(self):
        prompt = self.store.record('voice-test', 'What does the iMessage Hermes profile do?')
        self.tool.observe(platform='api_server', session_id='voice-test', turn_id='question', user_message=prompt)
        path = Path(__file__).resolve().parents[1] / 'hermes_plugin/voice_delegation/__init__.py'
        spec = importlib.util.spec_from_file_location('voice_delegation', path)
        plugin = importlib.util.module_from_spec(spec)
        guard = {'name': 'voice_delegation', 'enabled': True, 'hooks': 1, 'error': None}
        manager = SimpleNamespace(list_plugins=Mock(return_value=[guard]))
        stubs = {
            'agent.secret_scope': SimpleNamespace(get_secret=lambda *_: 'test-credential'),
            'hermes_cli.plugins': SimpleNamespace(get_plugin_manager=lambda: manager),
            'hermes_constants': SimpleNamespace(get_hermes_home=lambda: Path('/test/profiles/voice')),
            'tools.delegate_tool_routes': SimpleNamespace(delegated_profile_scope=lambda _: nullcontext()),
        }
        answer = {'choices': [{'message': {'content': 'It routes tasks.'}}]}
        with patch.dict(sys.modules, stubs), patch('urllib.request.urlopen') as fetch:
            spec.loader.exec_module(plugin)
            fetch.return_value = io.StringIO(json.dumps(answer))
            result = plugin.ask_agent({'profile': 'imessage', 'question': prompt})
            manager.list_plugins.return_value = []
            self.assertIn('unavailable', plugin.ask_agent({'profile': 'imessage', 'question': prompt})['error'])
        fetch.assert_called_once()
        ctx = Mock(profile_name='imessage')
        plugin.register(ctx)
        hook, handler = ctx.register_hook.call_args.args
        self.assertEqual(hook, 'pre_tool_call')
        self.assertEqual(handler(tool_name='kanban_create', session_id='voice-consult-test')['action'], 'block')
        self.assertIsNone(handler(tool_name='kanban_create', session_id='ordinary-session'))
        self.assertEqual(result['answer'], 'It routes tasks.')
        request, = fetch.call_args.args
        self.assertTrue(request.get_header('X-hermes-session-id').startswith('voice-consult-'))
        self.assertRegex(json.loads(request.data)['messages'][0]['content'],
                         r'^Read-only knowledge consultation .* Do not send messages, execute actions or modify state\.')
        self.deliver.assert_not_called()

    def test_model_speech_or_tool_arguments_cannot_supply_a_task(self):
        prompt = self.store.record('voice-test', 'Please start a board task.')
        for text in ('Assistant: Please start a T3 task.', prompt.replace('board', 'T3')):
            self.tool.observe(platform='api_server', session_id='voice-test', turn_id='untrusted', user_message=text)
            self.tool.assign({'task': 'Start T3'}, session_id='voice-test', turn_id='untrusted')
            self.tool.assign(session_id='voice-test', turn_id='untrusted')
        self.deliver.assert_not_called()

    def test_finishing_fish_turn_revokes_an_unclaimed_proof(self):
        prompt, request_id = self.store.record_with_id('fish-voice-test', 'Please file the draft.')
        self.tool.observe(platform='api_server', session_id='fish-voice-test', turn_id='turn', user_message=prompt)
        self.assertEqual(self.store.finish_turn(request_id), ('skipped', ''))
        self.tool.assign(session_id='fish-voice-test', turn_id='turn')
        self.deliver.assert_not_called()

    def test_structured_combined_title_and_goal_keeps_both_with_one_dispatch(self):
        connector = Mock()
        connector._broker.side_effect = ['[]', json.dumps({'status': 'prepared', 'thread': 'worker-one'}),
                                         json.dumps({'status': 'started', 'thread': 'worker-one', 'card': 't_111'})]
        connector._record.return_value = 't_111'
        tool = voice_tasks.VoiceTool(self.store, self.deliver, validate=lambda _: True,
            route=lambda rid, env: voice_tasks.start_t3(connector, self.store, rid, env, 'owner', {}),
            direct_enabled=lambda: True)
        session = 'fish-voice-check'
        raw = 'Title it Voice direct T3 check and reply with only the word marigold.'
        task = {'goal': '  Reply with only the word marigold.\n', 'title': 'Voice direct T3 check'}
        prompt = self.store.record(session, raw, context=voice_tasks.task_reference([]))
        tool.observe(platform='api_server', session_id=session, turn_id='turn', user_message=prompt)
        received = json.loads(tool.assign(task, session_id=session, turn_id='turn'))
        self.assertEqual(received['status'], 't3_started')
        self.assertEqual(connector._broker.call_args.args[1]['task'], task['goal'])
        self.assertEqual(received['title'], task['title'])
        self.assertIn('no current', tool.assign(task, session_id=session, turn_id='turn'))
        self.assertEqual(connector._broker.call_count, 3)

    def test_direct_route_first_ask_and_explicit_imessage(self):
        route = Mock(return_value={'status': 't3_started', 'title': 'Investigate', 'project': 'Development'})
        cases = [
            ('Use a task handoff to do it.',
             [{'role': 'user', 'content': 'Check the Agentcal T3 thread for its current status.'}],
             'Check the Agentcal T3 thread for its current status.', 't3_started'),
            ('create a new T3 task to investigate why the voice agent, AKA you, keep saying the word "no" while you\'re thinking about responding to me.',
             [], 'Investigate why the voice agent says "no" while thinking.', 't3_started'),
            ('Tell the iMessage agent to check Agentcal.', [], 'Check Agentcal.', 'received'),
        ]
        for index, (raw, history, task, status) in enumerate(cases):
            sid = f'fish-voice-direct-{index}'
            tool = voice_tasks.VoiceTool(self.store, self.deliver, validate=lambda _: True,
                                         route=route, direct_enabled=lambda: True)
            prompt = self.store.record(sid, raw, context=voice_tasks.task_reference(history))
            args = {'task' if status == 'received' else 'goal': task}
            self.assertIn('no current', tool.assign(args, session_id=sid, turn_id='turn'))
            tool.observe(platform='api_server', session_id=sid, turn_id='turn', user_message=prompt)
            receipt = json.loads(tool.assign(args, session_id=sid, turn_id='turn'))
            self.assertEqual(receipt['status'], status)
        self.assertEqual(route.call_count, 2)
        self.assertEqual(self.deliver.call_count, 1)
        self.assertEqual(route.call_args_list[0].args[1]['finalized_owner_transcript'], cases[0][0])

    def test_t3_broker_launch_uses_named_project_and_existing_result_tracking(self):
        connector = Mock()
        connector._broker.side_effect = [
            json.dumps([{'id': 'agentcal-project', 'title': 'Agentcal'}]),
            json.dumps({'status': 'prepared', 'thread': 'worker-one', 'link': 'https://example.invalid/thread/one'}),
            json.dumps({'status': 'started', 'thread': 'worker-one', 'card': 't_111'}),
        ]
        connector._record.return_value = 't_111'
        raw = 'Start a T3 task in the Agentcal project.'
        task = 'Check the current status in the Agentcal project.'
        env = {'finalized_owner_transcript': raw, 'goal': task,
               'conversation_reference': [{'role': 'user', 'content': 'Check the Agentcal project.'}]}
        target = {'platform': 'bluebubbles', 'delivery_mode': 'wake'}
        result = voice_tasks.start_t3(connector, self.store, 'request', env, 'owner-session', target)
        self.assertEqual(result, {'status': 't3_started', 'title': task, 'project': 'Agentcal'})
        launch = connector._broker.call_args_list[1].args[1]
        self.assertEqual(launch['project_id'], 'agentcal-project')
        self.assertTrue(launch['pull'])
        self.assertEqual(launch['task'], task)
        self.assertEqual(launch['voice_reference'], {k: env[k] for k in ('finalized_owner_transcript', 'conversation_reference')})
        self.assertEqual(tuple(launch['do_not']), voice_tasks.T3_RULES)
        connector._record.assert_called_once()
        connector.ledger.upsert_job.assert_called_once()
        self.assertEqual(connector._broker.call_args.args[1]['voice_phase'], 'start')
        self.assertEqual(connector._broker.call_args.args[1]['voice_card'], 't_111')
        self.assertEqual(self.store.latest_t3(), ('worker-one', task, 'Agentcal'))

    def test_fish_approval_carries_exact_scope_to_t3_and_keeps_tool_gates(self):
        connector = Mock()
        connector._broker.side_effect = [
            json.dumps([{'id': 'work', 'title': 'Work'}]),
            json.dumps({'status': 'prepared', 'thread': 'voice-worker', 'link': 'https://example.invalid/thread'}),
            json.dumps({'status': 'started', 'thread': 'voice-worker', 'card': 't_approve'}),
        ]
        connector._record.return_value = 't_approve'
        goal = 'Send Morgan the updated agenda.'
        approval = 'You can send that exact agenda.'
        envelope = {'fish_route': 't3', 'effect': 'external', 'project_id': 'work',
                    'goal': goal, 'title': 'Send agenda', 'confirmation': approval,
                    'finalized_owner_transcript': 'Get Morgan the updated agenda.', 'conversation_reference': []}
        self.assertEqual(voice_tasks.start_t3(connector, self.store, 'approved', envelope,
                                             'owner', {})['status'], 't3_started')
        launch = connector._broker.call_args_list[1].args[1]
        self.assertEqual(launch['voice_reference']['confirmed_scope'], {
            'request': 'approved', 'goal': goal, 'project_id': 'work',
            'title': 'Send agenda', 'finalized_confirmation': approval,
        })
        self.assertIn('does not satisfy any tool approval gate', launch['do_not'][-1])

    def test_unconfirmed_launch_does_not_create_receipt_or_board_entry(self):
        connector = Mock()
        connector._broker.side_effect = ['[]', 'connector broker unreachable']
        env = {'finalized_owner_transcript': 'Do this test.', 'goal': 'Return a word.',
               'conversation_reference': []}
        self.assertEqual(voice_tasks.start_t3(connector, self.store, 'request', env, 'owner', {}), voice_tasks.T3_UNKNOWN)
        connector._record.assert_not_called()
        self.assertIsNone(self.store.latest_t3())
        self.assertEqual(connector._broker.call_args.args[1]['project_id'], voice_tasks.DEFAULT_T3_PROJECT)

    def test_project_routing_requires_an_unambiguous_project_reference(self):
        projects = [{'id': name.lower(), 'title': name}
                    for name in ('Ping', 'dispatch', 'mjml', 'coverdash')]
        default = (voice_tasks.DEFAULT_T3_PROJECT, 'Development')
        for raw in ('Investigate the outage and ping me when done.',
                    'Check why email dispatch delayed.', 'Validate the mjml markup.',
                    'Look into coverdash and mention it in the report.',
                    'Run the tests in the Ping repo and mjml repo.',
                    'Run the tests in the Ping repo and an unlisted repo.',
                    'Compare the Ping repo versus mjml.',
                    'Ask about the dispatch project manager.',
                    'Review the Ping project plan.',
                    'Run the tests in the Ping or dispatch repo.',
                    'Run the tests in the coverdash-preview repo.',
                    'In the Ping repo, compare it with the dispatch project.'):
            with self.subTest(raw=raw):
                env = {'finalized_owner_transcript': raw, 'conversation_reference': []}
                self.assertEqual(voice_tasks.choose_project(projects, env), default)
        for project in projects:
            with self.subTest(project=project['title']):
                env = {'finalized_owner_transcript': f"Run the tests in the {project['title']} repo.",
                       'conversation_reference': []}
                self.assertEqual(voice_tasks.choose_project(projects, env), (project['id'], project['title']))

    def test_ambiguous_projects_stay_in_development_and_go_in_brief(self):
        connector = Mock()
        connector._broker.side_effect = [json.dumps([{'id': 'ping', 'title': 'Ping'}, {'id': 'mjml', 'title': 'mjml'}]), '{}']
        env = {'finalized_owner_transcript': 'Investigate in the Ping repo and mjml repo.',
               'goal': 'Investigate the deployment.', 'conversation_reference': []}
        voice_tasks.start_t3(connector, self.store, 'request', env, 'owner', {})
        body = connector._broker.call_args.args[1]
        self.assertEqual(body['project_id'], voice_tasks.DEFAULT_T3_PROJECT)
        self.assertEqual(body['voice_reference']['mentioned_t3_projects'], ['mjml', 'Ping'])

    def test_structured_routing_speech_preserves_goal_and_title(self):
        cases = [
            ('Investigate X. Also start a T3 task for Y.', 'Investigate X. Investigate Y.', None),
            ('Three tasks. Title it Voice Direct T3 check. Reply with saffron.', 'Reply with saffron.', 'Voice Direct T3 check'),
            *[(f'Create a T3 task {word} Voice direct T3 check. Investigate X.', 'Investigate X.', 'Voice direct T3 check')
              for word in ('titled', 'called', 'named')],
            ('Use a task handoff to do it. You could just use a task handoff.',
             'Check the Agentcal T3 thread for its current status.', None),
            ('create a new T3 task to investigate why the voice agent, AKA you, keep saying the word "no" while you\'re thinking about responding to me.',
             'Investigate why the voice agent says "no" while thinking.', None),
        ]
        for index, (raw, goal, title) in enumerate(cases):
            with self.subTest(raw=raw):
                connector = Mock()
                connector._broker.side_effect = ['[]', json.dumps({'status': 'prepared', 'thread': f'worker-{index}'}),
                    json.dumps({'status': 'started', 'thread': f'worker-{index}', 'card': 't_111'})]
                connector._record.return_value = 't_111'
                tool = voice_tasks.VoiceTool(self.store, self.deliver, validate=lambda _: True,
                    route=lambda rid, env: voice_tasks.start_t3(connector, self.store, rid, env, 'owner', {}),
                    direct_enabled=lambda: True)
                sid = f'fish-voice-structured-{index}'
                history = [{'role': 'user', 'content': 'Check the Agentcal T3 thread for its current status.'}]
                prompt = self.store.record(sid, raw, context=voice_tasks.task_reference(history))
                tool.observe(platform='api_server', session_id=sid, turn_id='turn', user_message=prompt)
                fields = {'goal': goal, 'title': title}
                result = json.loads(tool.assign(fields, session_id=sid, turn_id='turn'))
                self.assertEqual(result['status'], 't3_started')
                body = connector._broker.call_args.args[1]
                self.assertEqual(body['task'], goal)
                self.assertEqual(body['title'], title or goal)
                self.assertEqual(body['voice_reference']['finalized_owner_transcript'], raw)
                self.assertEqual(body['voice_reference']['conversation_reference'], history)
                self.assertIn('no current', tool.assign(fields, session_id=sid, turn_id='turn'))
                self.assertEqual(connector._broker.call_count, 3)
                self.assertIn('one T3 job for the full request', voice_tasks.speak_t3(json.dumps(result)))

    def test_project_hint_cannot_route_without_an_explicit_project_in_the_turn(self):
        connector = Mock()
        connector._broker.side_effect = [json.dumps([{'id': 'ping', 'title': 'Ping'}]), '{}']
        env = {'finalized_owner_transcript': 'Investigate the bug and ping me.', 'goal': 'Investigate the bug.',
               'project_hint': 'Ping', 'conversation_reference': []}
        voice_tasks.start_t3(connector, self.store, 'request', env, 'owner', {})
        self.assertEqual(connector._broker.call_args.args[1]['project_id'], voice_tasks.DEFAULT_T3_PROJECT)

    def test_title_only_and_empty_goals_ask_once_and_never_route(self):
        route = Mock()
        tool = voice_tasks.VoiceTool(self.store, self.deliver, route=route, direct_enabled=lambda: True)
        for idx, fields in enumerate(({'goal': 'Voice direct T3 check.', 'title': 'Voice direct T3 check'},
                                      {'goal': '   ', 'title': 'Voice direct T3 check'})):
            sid = f'fish-voice-clarify-{idx}'
            prompt = self.store.record(sid, 'Create a new T3 task.', context=voice_tasks.task_reference([]))
            tool.observe(platform='api_server', session_id=sid, turn_id='turn', user_message=prompt)
            self.assertEqual(json.loads(tool.assign(fields, session_id=sid, turn_id='turn')), voice_tasks.CLARIFY)
            self.assertIn('no current', tool.assign(fields, session_id=sid, turn_id='turn'))
        route.assert_not_called()

    def test_voice_worker_origin_cannot_create_new_proof_use(self):
        route = Mock()
        tool = voice_tasks.VoiceTool(self.store, self.deliver, route=route, direct_enabled=lambda: True)
        worker = 'mcp:launch:' + 'f' * 64
        self.store.remember_t3('owner-proof', worker, 'Original task', 'Development')
        for sid, text in ((worker, 'Start a new task.'),
                          ('voice-worker-marker', 'Voice request: voice-task-' + 'a' * 32 + '\nStart a new task.')):
            self.store.record(sid, text)
            tool.observe(platform='api_server', session_id=sid, turn_id='turn', user_message=text)
            self.assertIn('no current', tool.assign({'goal': 'Open another job.'}, session_id=sid, turn_id='turn'))
        route.assert_not_called()

    def test_does_not_dispatch_work_until_board_and_ledger_are_ready(self):
        connector = Mock()
        connector._broker.side_effect = ['[]', json.dumps({'status': 'prepared', 'thread': 'thread-one'})]
        connector._record.side_effect = OSError('board unavailable')
        env = {'finalized_owner_transcript': 'Start a T3 task.', 'goal': 'Return a word.',
               'conversation_reference': []}
        result = voice_tasks.start_t3(connector, self.store, 'voice-task-' + 'a' * 32, env, 'owner', {})
        self.assertEqual(result, voice_tasks.T3_NOT_STARTED)
        self.assertEqual(connector._broker.call_count, 2)
        self.assertEqual(connector._broker.call_args.args[1]['voice_phase'], 'prepare')
        connector._record.assert_called_once()
        self.assertIsNone(self.store.latest_t3())
        self.mark_t3_board.assert_called_once_with(connector, 'thread-one', 'owner', failed=True)

    def test_slow_start_reconciles_only_matching_tracked_thread(self):
        for card, expected in [('t_111', 't3_started'), ('t_222', 't3_unverified')]:
            with self.subTest(card=card):
                connector = Mock()
                connector._record.return_value = 't_111'
                connector._broker.side_effect = ['[]', json.dumps({'status': 'prepared', 'thread': 'thread-one'}),
                                                  TimeoutError(),
                                                  json.dumps({'status': 'started', 'thread': 'thread-one', 'card': card})]
                env = {'finalized_owner_transcript': 'Start a T3 task. Title it Voice direct T3 check.',
                       'goal': 'Return a word.', 'title': 'Voice direct T3 check', 'conversation_reference': []}
                value = voice_tasks.start_t3(connector, self.store, 'voice-task-' + 'a' * 32, env, 'owner', {})
                self.assertEqual(value['status'], expected)
                phases = [call.args[1].get('voice_phase') for call in connector._broker.call_args_list]
                self.assertEqual(phases, [None, 'prepare', 'start', 'status'])
                if expected == 't3_started':
                    self.assertIn('Voice direct T3 check (Development)', voice_tasks.speak_t3(json.dumps(value)))

    def test_direct_off_never_falls_back_to_implicit_imessage(self):
        route = Mock()
        tool = voice_tasks.VoiceTool(self.store, self.deliver, validate=lambda _: True, route=route,
                                     direct_enabled=lambda: False, explicit_only=lambda: True)
        sid = 'fish-voice-direct-off'
        context = voice_tasks.task_reference([])
        prompt = self.store.record(sid, 'Investigate the deployment.', context=context)
        tool.observe(platform='api_server', session_id=sid, turn_id='turn', user_message=prompt)
        self.assertFalse(tool.can_consult(sid, 'turn'))
        self.assertEqual(json.loads(tool.assign({'task': 'Investigate the deployment.'},
                                               session_id=sid, turn_id='turn'))['status'], 'not_sent')
        route.assert_not_called()
        self.deliver.assert_not_called()

    def test_gpt_confirmed_envelope_routes_without_rewriting_or_implicit_consult(self):
        route = Mock(return_value={'status': 't3_started', 'title': 'Return a word', 'project': 'Development'})
        tool = voice_tasks.VoiceTool(self.store, self.deliver, route=route, direct_enabled=lambda: True)
        sid = 'voice-gpt-test'
        data = {'goal': 'Return a word.', 'finalized_owner_transcript': 'Start a T3 test and return one word.',
                'conversation_reference': []}
        prompt = self.store.record(sid, voice_tasks.assignment_text(data), context=voice_tasks.APPROVED_HANDOFF)
        tool.observe(platform='api_server', session_id=sid, turn_id='turn', user_message=prompt)
        self.assertFalse(tool.can_consult(sid, 'turn'))
        self.assertEqual(json.loads(tool.assign(session_id=sid, turn_id='turn'))['status'], 't3_started')
        route.assert_called_once()
        self.assertEqual(route.call_args.args[1], data)
        self.deliver.assert_not_called()

    def test_reported_handoffs_can_correct_an_oversized_draft_in_the_same_turn(self):
        cases = [
            ('Use a task handoff to do it. You could just use a task handoff.',
             [{'role': 'user', 'content': 'Check the Agentcal T3 thread for its current status.'}],
             'Check the Agentcal T3 thread for its current status.', 487),
            ('create a new T3 task to investigate why the voice agent, AKA you, keep saying the word "no" while you\'re thinking about responding to me.',
             [], 'Create a T3 task to investigate why the voice agent says "no" while thinking.', 627),
        ]
        for i, (raw, history, task, size) in enumerate(cases):
            with self.subTest(task=task):
                sid = f'fish-voice-repro-{i}'
                validate = Mock(return_value=True)
                tool = voice_tasks.VoiceTool(self.store, self.deliver, validate=validate)
                prompt = self.store.record(sid, raw, context=voice_tasks.task_reference(history))
                tool.observe(platform='api_server', session_id=sid, turn_id='turn', user_message=prompt)
                first = json.loads(tool.assign({'task': task.ljust(size - 1) + '!'}, session_id=sid, turn_id='turn'))
                self.assertIn('error', first)
                self.assertEqual(json.loads(tool.assign({'task': task}, session_id=sid, turn_id='turn'))['status'], 'received')
                self.assertEqual(json.loads(self.deliver.call_args.args[1].split('\n', 1)[1])['finalized_owner_transcript'], raw)
                validate.assert_called_once()
        self.assertEqual(self.deliver.call_count, 2)

    def test_finishing_a_claimed_fish_turn_waiting_for_receipt_is_uncertain(self):
        _, request_id = self.store.record_with_id('fish-voice-test', 'Please file the draft.')
        self.assertTrue(self.store.claim(request_id))
        self.assertIsNone(self.store.finish_turn(request_id))
        self.store.save_outcome(request_id, 'received', 'Please file the draft.')
        self.assertEqual(self.store.finish_turn(request_id), ('received', 'Please file the draft.'))

    def test_proof_is_bound_to_voice_session_and_turn(self):
        prompt = self.store.record('voice-test', 'Please start a board task.')
        self.tool.observe(platform='api_server', session_id='voice-test', turn_id='old', user_message=prompt)
        self.tool.observe(platform='api_server', session_id='voice-test', turn_id='new', user_message='A synthetic turn.')
        self.tool.observe(platform='api_server', session_id='voice-other', turn_id='old', user_message=prompt)
        self.tool.assign(session_id='voice-test', turn_id='old')
        self.tool.assign(session_id='voice-other', turn_id='old')
        self.deliver.assert_not_called()


    def test_bare_confirmation_cannot_become_a_new_owner_turn(self):
        for speech in ('Yes.', 'Okay, please do it.', 'Sure, go ahead.', 'Confirmed.'):
            with self.subTest(speech=speech):
                prompt = self.store.record('voice-test', speech)
                self.tool.observe(platform='api_server', session_id='voice-test', turn_id='ack', user_message=prompt)
                self.assertIn('restate', self.tool.assign(session_id='voice-test', turn_id='ack'))
        self.deliver.assert_not_called()

    def test_compression_rotates_native_id_without_enabling_forks(self):
        home = self.store.path.parent
        with sqlite3.connect(home / 'state.db') as db:
            db.executescript("""CREATE TABLE sessions (id, parent_session_id, source, end_reason, session_key, model_config);
                INSERT INTO sessions VALUES ('voice-root', NULL, 'api_server', 'compression', 'voice-key', NULL);
                INSERT INTO sessions VALUES ('rotated', 'voice-root', 'api_server', NULL, 'voice-key', NULL);
                INSERT INTO sessions VALUES ('fork', 'voice-root', 'api_server', NULL, 'voice-key',
                    '{"_branched_from":"voice-root"}');
            """)
        resolver = lambda session: voice_tasks.voice_session_root(home, session)
        tool = voice_tasks.VoiceTool(self.store, self.deliver, session_root=resolver)
        prompt = self.store.record('voice-root', 'Please start a board task.')
        tool.observe(platform='api_server', session_id='fork', turn_id='fork-turn', user_message=prompt)
        tool.assign(session_id='fork', turn_id='fork-turn')
        self.deliver.assert_not_called()
        tool.observe(platform='api_server', session_id='rotated', turn_id='tip-turn', user_message=prompt)
        self.assertIn('received', tool.assign(session_id='rotated', turn_id='tip-turn'))
        self.deliver.assert_called_once()


class OwnerIngressTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_ingress_keeps_authorization_and_control_gates(self):
        from unittest.mock import AsyncMock

        source = SimpleNamespace(profile='imessage', is_bot=False, profile_route_rejected=False)
        adapter = SimpleNamespace(build_source=Mock(return_value=source),
                                  handle_message=AsyncMock(side_effect=lambda event: setattr(event, '_gateway_accepted', True)))
        runner = SimpleNamespace(_draining=False, _is_session_running=Mock(return_value=True),
                                 _session_key_for_source=Mock(return_value='owner-session'))
        spoken = 'Start a T3 task to add an arithmetic example.'
        request_id = 'voice-task-' + 'a' * 32
        target = ('any;-;owner', 'owner')
        with patch.dict(sys.modules, {'gateway.platforms.event': SimpleNamespace(MessageEvent=SimpleNamespace)}):
            self.assertFalse(await voice_tasks.dispatch(runner, adapter, target, request_id, spoken))
            runner._is_session_running.return_value = False
            source.profile = 'other'
            self.assertFalse(await voice_tasks.dispatch(runner, adapter, target, request_id, spoken))
            source.profile = 'imessage'
            self.assertTrue(await voice_tasks.dispatch(runner, adapter, target, request_id, spoken))
        event, = adapter.handle_message.call_args.args
        self.assertEqual(event.text, spoken)
        self.assertIs(event.source, source)
        self.assertFalse(event.allow_gateway_control)
        self.assertFalse(getattr(event, '_fifo_only', False))
        self.assertFalse(getattr(event, 'internal', False))
        adapter.handle_message.assert_awaited_once()


    async def test_incoming_fish_decision_never_registers_a_task(self):
        from contextlib import asynccontextmanager
        from fish_trial import FishTrial

        trial = FishTrial({'FISH_TRIAL_DB': ':memory:', 'HERMES_URL': 'http://native',
                           'FISH_CALLBACK_KEY': 'callback', 'HERMES_KEY': 'native',
                           'VOICE_TASKS_ENABLED': True})
        trial.db.execute('INSERT INTO fish_sessions(id,native_id,call_id) VALUES (?,?,?)',
                         ('fish', 'fish-voice-call', 'attention'))
        trial.db.execute('INSERT INTO fish_runs(session,digest,status) VALUES (?,?,?)',
                         ('fish', 'digest', 'pending'))
        key = ('fish', 'digest')
        trial.runs[key] = {'chunks': [], 'done': False, 'changed': asyncio.Condition()}
        requests = []

        class Response:
            def raise_for_status(self):
                pass

            async def json(self):
                return {'answer': 'Roll it back. Should I send that to the original T3 task?'}

            @property
            async def content(self):
                yield b'data: [DONE]'

        class Session:
            @asynccontextmanager
            async def post(self, url, **kwargs):
                requests.append((url, kwargs['json']))
                yield Response()

        @asynccontextmanager
        async def connect(**_):
            yield Session()

        with patch('fish_trial.ClientSession', connect), patch.object(voice_tasks, 'record') as record:
            await trial.generate_once(key, 'fish-voice-call', 'Go ahead and roll it back.')
        record.assert_not_called()
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0][1]['history'][-1]['content'], 'Go ahead and roll it back.')
        self.assertIn('Should I send that', trial.runs[key]['chunks'][0])
