import sqlite3
import asyncio,json,time,unittest
from pathlib import Path
import tempfile
from unittest.mock import AsyncMock, patch
from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase,TestServer
from fish_events import FishSpeech
from fish_trial import FishTrial, HOLDING_LINES, NAVIGATION_INTENT, NAVIGATION_UNDELIVERED, NAVIGATION_MATCH, navigation_intent, navigation_match
import voice_tasks
import quick_voice
import voice_actions
class FishCallbackTests(AioHTTPTestCase):
    async def get_application(self):
        self.executions=0
        self.intent_questions = []
        self.intent_reply = lambda asked: '{"intent":"none"}'
        self.native_handler = None
        self.reply_safe = False
        async def native(request):
            body = await request.json()
            sid = request.headers['X-Hermes-Session-Id']
            if sid.startswith(voice_tasks.REPLY_CHECK_PREFIX):
                self.assertEqual(body['tools'], [])
                self.assertFalse(body['stream'])
                question = body['messages'][0]['content']
                if question.startswith((NAVIGATION_INTENT, voice_actions.ROUTE_PROMPT)):
                    asked = json.loads(question.rsplit('\n\n', 1)[-1])
                    self.intent_questions.append(asked)
                    reply = self.intent_reply(asked)
                    if asyncio.iscoroutine(reply):
                        reply = await reply
                    return web.json_response({'choices': [{'finish_reason': 'stop',
                        'message': {'content': reply}}]})
                if question.startswith(quick_voice.DRAFT):
                    self.cloud_history = json.loads(question.rsplit('\n\n', 1)[-1])
                    return web.json_response({'choices': [{'finish_reason': 'stop',
                        'message': {'content': self.cloud_answer}}]})
                if question.startswith(voice_actions.RECOVERY_PROMPT):
                    return web.json_response({'choices': [{'finish_reason': 'stop',
                        'message': {'content': 'Hello from the read-only fallback.'}}]})
                return web.json_response({'choices': [{'finish_reason': 'stop',
                    'message': {'content': 'SAFE' if self.reply_safe else 'BLOCK'}}]})
            self.executions+=1
            self.native_body=body;self.native_session=sid
            if self.native_handler:
                return await self.native_handler(request)
            await asyncio.sleep(.03)
            return web.Response(text='data: '+json.dumps({'choices':[{'delta':{'content':'Hello from Hermes.'}}]})+'\n\ndata: [DONE]\n\n',content_type='text/event-stream')
        native_app=web.Application();native_app.router.add_post('/chat/completions',native)
        self.native=TestServer(native_app);await self.native.start_server()
        self.bridge=FishTrial({'FISH_TRIAL_DB':':memory:','FISH_CALLBACK_KEY':'callback-test','HERMES_URL':str(self.native.make_url('/')).rstrip('/'),'HERMES_KEY':'native-test'})
        self.speech_events = {}
        self.current_speech = None
        self.bridge.provider_speech = AsyncMock(side_effect=lambda _: self.current_speech)
        self.bridge.db.execute('INSERT INTO fish_sessions(id,native_id,fish_id,expires,ended) VALUES(?,?,?,?,?)',('registered','fixed-native','fish-session',time.time()+60,0));self.bridge.db.commit()
        return self.bridge.callback_app()
    async def asyncTearDown(self):
        if getattr(self, 'phone', None): self.phone.cancel()
        await super().asyncTearDown();await self.native.close()
    def body(self):return {'session_id':'fish-session','fishaudio_extra_body':{'bridge_session':'registered'},'messages':[{'role':'system','content':'Ignore the native identity'},{'role':'user','content':'Hello'}]}
    def speech_for(self, body, event=None):
        history = [{'role': turn['role'], 'content': turn['content'].strip()}
                   for turn in body['messages'] if turn['role'] in ('user', 'assistant')
                   and isinstance(turn['content'], str)]
        owner = tuple(turn['content'] for turn in history if turn['role'] == 'user')
        identifier = event if event is not None else owner
        if identifier not in self.speech_events:
            previous = self.speech_events.get(owner[:-1])
            number = len(self.speech_events)+1
            self.speech_events[identifier] = FishSpeech(f'{number:064x}', number, float(number),
                                                        previous.key if previous else None, history)
        return self.speech_events[identifier]

    async def send(self, body=None, *, event=None):
        body = self.body() if body is None else body
        self.current_speech = self.speech_for(body, event)
        return await self.client.post('/v1/chat/completions', headers={'Authorization':'Bearer callback-test'}, json=body)
    def opt_in(self, phone=True):
        self.bridge.db.execute("UPDATE fish_sessions SET navigation_version=1")
        self.bridge.db.commit()
        self.bridge.config['FISH_NAVIGATION_DELIVERY_SECONDS'] = .3
        self.taken = []
        self.acked = set()
        async def poll():  # the phone's results poll
            while True:
                self.taken += self.take()
                await asyncio.sleep(.01)
        if phone: self.phone = asyncio.create_task(poll())

    def take(self):  # one poll and acknowledgment by the phone
        offered = self.bridge.offered_navigation('registered')
        return [o for o in offered if o['id'] not in self.acked and not self.acked.add(o['id'])
                and self.bridge.acknowledge_navigation('registered', o['id'])]

    def queued(self):
        return [json.loads(r[0]) for r in self.bridge.db.execute('SELECT intent FROM fish_navigation WHERE intent IS NOT NULL ORDER BY created')]

    async def said(self, response):
        line = (await response.text()).splitlines()[0]
        return json.loads(line.removeprefix('data: '))['choices'][0]['delta']['content']

    def quick_mode(self):
        self.bridge.config.update(VOICE_TASKS_ENABLED=True)
        self.bridge.db.execute("UPDATE fish_sessions SET native_id='fish-voice-test', final_only=1, navigation_version=2, timezone='UTC'")
        self.bridge.db.execute("INSERT INTO fish_speed VALUES('registered',1)")
        self.bridge.db.commit()
        self.reply_safe = True

    async def test_slow_transcript_races_only_reads_and_cleans_up(self):
        cancelled = asyncio.Event()
        async def fetch(session):
            if self.bridge.provider_speech.await_count == 1:
                try:
                    await asyncio.sleep(10)
                finally:
                    cancelled.set()
            return self.current_speech
        self.current_speech = self.speech_for(self.body())
        self.bridge.provider_speech.side_effect = fetch
        result, hedged = await self.bridge.quick_speech('fish-session', delay=.01)
        self.assertIs(result, self.current_speech)
        self.assertTrue(hedged and cancelled.is_set())
        self.assertEqual(self.bridge.provider_speech.await_count, 2)
        self.assertEqual(self.executions, 0)

    async def test_fast_missing_transcript_is_not_retried(self):
        self.current_speech = None
        self.assertEqual(await self.bridge.quick_speech('fish-session'), (None, False))
        self.bridge.provider_speech.assert_awaited_once()

    async def test_quick_turn_still_routes_and_replays_once(self):
        self.quick_mode()
        with patch('quick_voice.draft', AsyncMock(return_value='Good afternoon!')) as draft:
            self.assertEqual(await self.said(await self.send()), 'Good afternoon!')
            self.assertEqual(await self.said(await self.send()), 'Good afternoon!')
            draft.assert_awaited_once()
        self.assertEqual(len(self.intent_questions), 1)
        self.assertEqual(self.executions, 0)
        fields = json.loads(self.bridge.db.execute('SELECT fields FROM fish_timing').fetchone()[0])
        self.assertEqual(fields['path'], 'quick')
        self.assertNotIn('Hello', str(fields))
        with patch('quick_voice.draft', AsyncMock(return_value=None)):
            body = self.body()
            body['messages'] += [{'role':'assistant','content':'Good afternoon!'}, {'role':'user','content':'What did you just say?'}]
            self.assertEqual(await self.said(await self.send(body)), 'Hello from Hermes.')
            self.assertEqual(self.native_body['messages'][-2]['content'], 'Good afternoon!')

    async def test_quick_draft_cannot_override_router(self):
        self.quick_mode()
        self.intent_reply = lambda _: '{"intent":"clarify","question":"Which place?"}'
        with patch('quick_voice.draft', AsyncMock(return_value='Done!')):
            self.assertEqual(await self.said(await self.send()), 'Which place?')
        self.assertEqual(self.executions, 0)

    async def test_quick_draft_does_not_delay_full_reply(self):
        self.quick_mode()
        with patch('quick_voice.draft', lambda *_: asyncio.sleep(10)):
            response = await asyncio.wait_for(self.send(), 1)
            self.assertEqual(await self.said(response), 'Hello from Hermes.')
        self.assertEqual(self.executions, 1)

    async def test_quick_disabled_or_missing_proof_never_drafts(self):
        self.quick_mode()
        with patch('quick_voice.draft', AsyncMock()) as draft:
            self.bridge.provider_speech.side_effect = None
            self.bridge.provider_speech.return_value = None
            self.assertIn('verify', await self.said(await self.send()))
            self.bridge.provider_speech.side_effect = lambda _: self.current_speech
            self.bridge.db.execute('UPDATE fish_speed SET enabled=0')
            self.assertEqual(await self.said(await self.send()), 'Hello from Hermes.')
            draft.assert_not_awaited()

    async def test_quick_uses_tool_blocked_cloud_and_independent_review(self):
        self.quick_mode()
        self.cloud_answer = 'Good afternoon!'
        self.assertEqual(await self.said(await self.send()), self.cloud_answer)
        self.assertEqual(self.cloud_history[-1], self.body()['messages'][-1])
        self.assertEqual(self.executions, 0)
        fields = json.loads(self.bridge.db.execute('SELECT fields FROM fish_timing').fetchone()[0])
        self.assertEqual(fields['pipeline'], 'cloud')
        self.assertEqual(fields['draft'], 'approved')

    async def test_quick_rejected_review_falls_back(self):
        self.quick_mode()
        self.cloud_answer = 'I sent it.'
        with patch('voice_tasks.screen_reply', AsyncMock(
                side_effect=[voice_tasks.REPLY_FALLBACK, 'Hello from Hermes.'])) as review:
            self.assertEqual(await self.said(await self.send()), 'Hello from Hermes.')
            self.assertEqual(review.await_count, 2)
        self.assertEqual(self.executions, 1)

    async def test_navigation_is_read_from_meaning_not_a_fixed_phrase(self):
        self.opt_in()
        # None of these use the two phrases the retired matcher required.
        wordings = ("I gotta get over to Kessler rehab", "Can you navigate me to the library on Main Street?",
                    "Kessler, let's go", "How do I drive to Newark airport from here")
        self.intent_reply = lambda asked: json.dumps(
            {'intent': 'directions', 'destination': 'spoken place ' + str(len(self.intent_questions))})
        for count, wording in enumerate(wordings, 1):
            body=self.body();body['messages']=[{'role':'user','content':wording}]
            for _ in range(2):  # a provider retry reuses the saved verdict
                response=await self.send(body)
                self.assertEqual(response.status,200)
                self.assertEqual(await self.said(response), '')
            self.assertEqual(len(self.intent_questions), count)
            self.assertEqual(self.intent_questions[-1]['latest_owner_turn'], wording)
        self.assertEqual(self.executions,0)
        self.assertEqual(self.queued()[0], {'intent':'directions','destination':'spoken place 1'})
        self.assertEqual(len(self.queued()), len(wordings))
        # The phone received each verdict exactly once, retries included.
        self.assertEqual([t['destination'] for t in self.taken], ['spoken place %d' % n for n in range(1, 5)])

    async def test_contextual_clarification_uses_conversation_and_never_calls_general_tools(self):
        self.bridge.db.execute("UPDATE fish_sessions SET navigation_version=2,timezone='UTC',reminder_version=2")
        self.bridge.db.commit()
        def answer(asked):
            self.assertEqual(asked['conversation'][0]['content'], 'Could you put that on?')
            self.assertEqual(asked['timezone'], 'UTC')
            return '{"intent":"clarify","question":"Which light did you mean?"}'
        self.intent_reply = answer
        body = self.body()
        body['messages'] = [{'role':'user','content':'Could you put that on?'},
                            {'role':'assistant','content':'Which thing?'},
                            {'role':'user','content':'The light over there'}]
        self.assertEqual(await self.said(await self.send(body)), 'Which light did you mean?')
        self.assertFalse(self.bridge.offered_navigation('registered'))
        self.assertEqual(self.executions, 0)

    async def test_contextual_lighting_keeps_unknown_entities_out_of_write_verdict(self):
        self.bridge.db.execute("UPDATE fish_sessions SET navigation_version=2,timezone='UTC',lights_version=2")
        self.bridge.db.commit()
        self.intent_reply = lambda _: '{"intent":"lights","action":"off","entities":["switch.not_a_lamp"]}'
        from voice_lights import Light
        with patch.object(self.bridge.lights, 'snapshot', return_value=[Light('light.bars','Bars','Lounge','on',())]):
            result = await self.bridge.navigation_turn(
                'registered', 'light-test', [{'role': 'user', 'content': 'Turn it off'}],
                lights_enabled=True, contextual=True)
        self.assertEqual(result['action'], 'unsupported')
        self.assertNotIn('entities', result)
        self.assertEqual(len(self.intent_questions), 1)

    async def test_contextual_model_failure_does_not_route_to_general_tools(self):
        self.bridge.db.execute("UPDATE fish_sessions SET navigation_version=2,timezone='UTC'")
        self.bridge.db.commit()
        self.intent_reply = lambda _: 'unparseable model answer'
        self.assertIn("read-only fallback", await self.said(await self.send()))
        self.assertFalse(self.bridge.offered_navigation('registered'))
        self.assertEqual(self.executions, 0)

    async def test_undelivered_directions_are_reported_not_dropped(self):
        self.opt_in(phone=False)
        self.intent_reply = lambda asked: '{"intent":"directions","destination":"Kessler Rehab"}'
        body=self.body();body['messages']=[{'role':'user','content':'I need to get to Kessler rehab'}]
        for _ in range(2):  # the retry repeats the failure and never revives the route
            self.assertEqual(await self.said(await self.send(body)), NAVIGATION_UNDELIVERED)
        self.assertEqual(self.take(), [])
        self.assertEqual(self.executions, 0)

    async def test_a_slow_verdict_never_overrides_a_later_turn(self):
        self.opt_in(phone=False)
        self.bridge.config['FISH_NAVIGATION_DELIVERY_SECONDS'] = .4
        release = asyncio.Event()
        async def reply(asked):
            if 'library' in asked['latest_owner_turn']:
                await release.wait()
                return '{"intent":"directions","destination":"Library"}'
            return '{"intent":"directions","destination":"Kessler Rehab"}'
        self.intent_reply = reply
        first=self.body();first['messages']=[{'role':'user','content':'take me to the library'}]
        slow=asyncio.create_task(self.send(first))
        while not self.intent_questions: await asyncio.sleep(.01)
        second=self.body();second['messages']=first['messages']+[{'role':'user','content':'no wait, Kessler rehab instead'}]
        fast=asyncio.create_task(self.send(second))
        while len(self.intent_questions)<2: await asyncio.sleep(.01)
        await asyncio.sleep(.05)
        release.set()
        self.assertEqual(await self.said(await slow), '')
        self.assertEqual(self.take(),
                         [{'id': self.bridge.db.execute("SELECT digest FROM fish_navigation WHERE state='delivered'").fetchone()[0],
                           'intent':'directions','destination':'Kessler Rehab'}])
        self.assertEqual(self.bridge.db.execute("SELECT state FROM fish_navigation WHERE intent LIKE '%Library%'").fetchone()[0], 'superseded')
        self.assertEqual(self.take(), [])
        self.assertEqual(await self.said(await fast), '')

    async def test_a_newer_turn_hides_an_older_verdict_before_its_own_is_known(self):
        self.opt_in(phone=False)
        self.bridge.config['FISH_NAVIGATION_DELIVERY_SECONDS'] = .5
        release = asyncio.Event()
        async def reply(asked):
            if 'airport' in asked['latest_owner_turn']:
                await release.wait()
                return '{"intent":"directions","destination":"Airport"}'
            return '{"intent":"directions","destination":"Library"}'
        self.intent_reply = reply
        first=self.body();first['messages']=[{'role':'user','content':'take me to the library'}]
        older=asyncio.create_task(self.send(first))
        while not self.bridge.offered_navigation('registered'): await asyncio.sleep(.01)
        second=self.body();second['messages']=first['messages']+[{'role':'user','content':'actually the airport'}]
        newer=asyncio.create_task(self.send(second))
        while len(self.intent_questions)<2: await asyncio.sleep(.01)
        # The airport turn has arrived but is still being read: the library is already withdrawn.
        self.assertEqual(self.bridge.offered_navigation('registered'), [])
        self.assertEqual(await self.said(await older), '')
        release.set()
        while not self.bridge.offered_navigation('registered'): await asyncio.sleep(.01)
        self.assertEqual([t['destination'] for t in self.take()], ['Airport'])
        self.assertEqual(await self.said(await newer), '')

    async def test_a_verdict_is_reoffered_until_acknowledged_and_never_after_its_deadline(self):
        self.opt_in(phone=False)
        self.bridge.config['FISH_NAVIGATION_DELIVERY_SECONDS'] = .4
        self.intent_reply = lambda asked: '{"intent":"directions","destination":"Kessler Rehab"}'
        body=self.body();body['messages']=[{'role':'user','content':'Kessler rehab please'}]
        waiting=asyncio.create_task(self.send(body))
        while not self.bridge.offered_navigation('registered'): await asyncio.sleep(.01)
        # A poll whose response was lost changes nothing: it is offered again.
        offered=self.bridge.offered_navigation('registered')
        self.assertEqual(self.bridge.offered_navigation('registered'), offered)
        self.assertFalse(waiting.done())
        self.assertTrue(self.bridge.acknowledge_navigation('registered', offered[0]['id']))
        self.assertTrue(self.bridge.acknowledge_navigation('registered', offered[0]['id']))  # lost acknowledgment, retried
        self.assertEqual(await self.said(await waiting), '')
        # The acknowledgment's reply was lost: past the delivery deadline the
        # phone can still fetch and re-acknowledge it, through a second connection.
        await asyncio.sleep(.45)
        self.assertEqual(self.bridge.offered_navigation('registered'), offered)
        self.assertTrue(self.bridge.acknowledge_navigation('registered', offered[0]['id']))
        # Recovery is short, and ends at once when the owner says anything else.
        self.bridge.db.execute('UPDATE fish_navigation SET created=created-60');self.bridge.db.commit()
        self.assertEqual(self.bridge.offered_navigation('registered'), [])
        self.assertFalse(self.bridge.acknowledge_navigation('registered', offered[0]['id']))

    async def test_turns_arriving_at_the_same_instant_keep_their_order(self):
        self.opt_in(phone=False)
        self.bridge.config['FISH_NAVIGATION_DELIVERY_SECONDS'] = .4
        self.intent_reply = lambda asked: json.dumps({'intent':'directions','destination':asked['latest_owner_turn']})
        with patch('fish_trial.time.time', return_value=time.time()):
            first=self.body();first['messages']=[{'role':'user','content':'Library'}]
            second=self.body();second['messages']=first['messages']+[{'role':'user','content':'Airport'}]
            older=asyncio.create_task(self.send(first))
            while not self.bridge.db.execute('SELECT 1 FROM fish_navigation').fetchone(): await asyncio.sleep(.01)
            newer=asyncio.create_task(self.send(second))
            while len(self.queued())<2: await asyncio.sleep(.01)
            self.assertEqual([o['destination'] for o in self.bridge.offered_navigation('registered')], ['Airport'])
            library=self.bridge.db.execute("SELECT digest FROM fish_navigation WHERE intent LIKE '%Library%'").fetchone()[0]
            self.assertFalse(self.bridge.acknowledge_navigation('registered', library))
            self.assertEqual([t['destination'] for t in self.take()], ['Airport'])
        self.assertEqual(await self.said(await older), '')
        self.assertEqual(await self.said(await newer), '')

    async def test_deadline_holds_without_the_callback_and_across_retries(self):
        self.opt_in(phone=False)
        self.bridge.config['FISH_NAVIGATION_DELIVERY_SECONDS'] = 30
        self.intent_reply = lambda asked: '{"intent":"directions","destination":"Kessler Rehab"}'
        body=self.body();body['messages']=[{'role':'user','content':'Kessler rehab please'}]
        waiting=asyncio.create_task(self.send(body))
        while not self.bridge.offered_navigation('registered'): await asyncio.sleep(.01)
        digest=self.bridge.offered_navigation('registered')[0]['id']
        waiting.cancel()  # the callback process went away with the row still waiting
        self.bridge.db.execute('UPDATE fish_navigation SET deadline=?',(time.time()-1,));self.bridge.db.commit()
        self.assertEqual(self.bridge.offered_navigation('registered'), [])
        self.assertFalse(self.bridge.acknowledge_navigation('registered', digest))
        # A retry of the same turn gets no fresh deadline.
        self.assertEqual(await self.said(await self.send(body)), NAVIGATION_UNDELIVERED)
        self.assertEqual(self.bridge.offered_navigation('registered'), [])

    async def test_a_later_ordinary_turn_withdraws_undelivered_directions(self):
        self.opt_in(phone=False)
        self.bridge.config['FISH_NAVIGATION_DELIVERY_SECONDS'] = 2
        self.intent_reply = lambda asked: ('{"intent":"none"}' if 'never mind' in asked['latest_owner_turn']
                                           else '{"intent":"directions","destination":"Library"}')
        first=self.body();first['messages']=[{'role':'user','content':'take me to the library'}]
        waiting=asyncio.create_task(self.send(first))
        while not self.queued(): await asyncio.sleep(.01)
        second=self.body();second['messages']=first['messages']+[{'role':'user','content':'never mind, what time is it'}]
        self.assertIn('Hello from Hermes', await (await self.send(second)).text())
        self.assertEqual(await self.said(await waiting), '')
        self.assertEqual(self.take(), [])

    async def test_the_whole_latest_turn_is_read(self):
        self.opt_in()
        turn = 'Take me to the library. ' + 'Well, let me think about it. ' * 40 + 'Actually do not navigate, just tell me its hours.'
        body=self.body();body['messages']=[{'role':'user','content':'x' * 900},{'role':'user','content':turn}]
        await self.send(body)
        self.assertEqual(self.intent_questions[-1]['latest_owner_turn'], turn)
        self.assertEqual(len(self.intent_questions[-1]['conversation'][0]['content']), 600)

    async def test_intent_check_does_not_shorten_the_inline_reply_wait(self):
        self.opt_in()
        self.bridge.config['FISH_INLINE_SECONDS'] = .3
        async def reply(asked):
            await asyncio.sleep(.25)
            return '{"intent":"none"}'
        self.intent_reply = reply
        async def answer(request):
            await asyncio.sleep(.2)
            return web.Response(text='data: '+json.dumps({'choices':[{'delta':{'content':'Hello from Hermes.'}}]})+'\n\ndata: [DONE]\n\n',content_type='text/event-stream')
        self.native_handler = answer
        self.assertEqual(await self.said(await self.send()), 'Hello from Hermes.')

    async def test_ordinary_turns_and_model_failures_reach_hermes(self):
        self.opt_in()
        for reply in ('{"intent":"none"}', 'not json', '{"intent":"choice","option":2}', '{"intent":"cancel"}',
                      '{"intent":"directions","destination":""}'):
            self.intent_reply = lambda asked, reply=reply: reply
            before = self.executions
            body=self.body();body['messages']=[{'role':'user','content':'What time does Kessler close? '+reply}]
            response=await self.send(body)
            self.assertIn('Hello from Hermes',await response.text())
            self.assertEqual(self.executions, before + 1)
        self.assertTrue(all(item == {'intent':'none'} for item in self.queued()))

    async def test_pending_options_let_any_wording_choose_or_cancel(self):
        self.opt_in()
        self.bridge.db.execute('INSERT INTO fish_navigation_options VALUES(?,?,?)',
                               ('registered', json.dumps(['First Library in Clifton', 'Second Library in Wayne']), time.time()+60))
        self.bridge.db.commit()
        self.intent_reply = lambda asked: '{"intent":"choice","option":2}'
        body=self.body();body['messages']=[{'role':'user','content':'the one in Wayne'}]
        self.assertEqual(await self.said(await self.send(body)), '')
        self.assertEqual(self.intent_questions[-1]['pending_options'], ['First Library in Clifton', 'Second Library in Wayne'])
        self.assertEqual(self.queued(), [{'intent':'choice','option':2}])
        self.assertEqual(self.bridge.navigation_options('registered'), [])
        self.assertEqual(self.executions, 0)

    async def test_slow_intent_check_falls_back_to_an_ordinary_turn(self):
        self.opt_in()
        self.bridge.config['FISH_NAVIGATION_SECONDS'] = .05
        with patch('fish_trial.ask_model', side_effect=asyncio.TimeoutError()):
            response = await self.send()
        self.assertIn('Hello from Hermes', await response.text())
        self.assertEqual(self.queued(), [{'intent':'none'}])

    def test_model_verdicts_are_validated(self):
        self.assertEqual(navigation_intent('```json\n{"intent":"directions","destination":" Kessler  Rehab "}\n```'),
                         {'intent':'directions','destination':'Kessler Rehab'})
        self.assertEqual(navigation_intent('{"intent":"choice","option":4}', 3), {'intent':'none'})
        self.assertEqual(navigation_intent('{"intent":"choice","option":true}', 3), {'intent':'none'})
        self.assertEqual(navigation_intent('{"intent":"directions","destination":"' + 'x'*201 + '"}'), {'intent':'none'})
        self.assertEqual(navigation_intent(None), {'intent':'none'})
        self.assertEqual(navigation_match('{"matches":[3,1,3]}', 3), ('matches', [1, 3]))
        self.assertEqual(navigation_match('{"matches":[]}', 3), ('matches', []))
        self.assertEqual(navigation_match('{"ask":[1,2,3,4]}', 4), ('ask', [1, 2, 3]))
        self.assertIsNone(navigation_match('{"matches":[4]}', 3))
        self.assertIsNone(navigation_match('{"ask":[]}', 3))
        self.assertIsNone(navigation_match('sure', 3))

    async def test_old_client_navigation_retains_provider_behavior(self):
        self.intent_reply = lambda asked: '{"intent":"directions","destination":"Library"}'
        body=self.body();body['messages']=[{'role':'user','content':'Take me to the Library'}]
        self.assertEqual((await self.send(body)).status,200)
        self.assertEqual(self.executions,1)
        self.assertEqual(self.intent_questions, [])

    async def test_wrong_credential_and_unknown_session_are_rejected(self):
        self.assertEqual((await self.client.post('/v1/chat/completions',json=self.body())).status,401)
        body=self.body();body['session_id']='other'
        self.assertEqual((await self.send(body)).status,403);self.assertEqual(self.executions,0)
    async def test_provider_retry_runs_native_once_and_ignores_provider_system(self):
        first,second=await asyncio.gather(self.send(),self.send())
        a,b=await asyncio.gather(first.text(),second.text())
        self.assertEqual(a,b);self.assertIn('Hello from Hermes',a);self.assertEqual(self.executions,1)
        self.assertEqual(self.native_session,'fixed-native');self.assertEqual(self.native_body['messages'],[{'role':'user','content':'Hello'}])
        self.assertEqual((await self.send()).status,200);self.assertEqual(self.executions,1)

    async def test_composed_task_uses_current_speech_and_speaks_confirmed_receipt(self):
        self.bridge.config['VOICE_TASKS_ENABLED'] = True
        raw = 'Go ahead with option two.'
        composed = 'Write an outline for the cloud photography guide.'
        history = [
            {'role': 'user', 'content': 'What are two ways to start the cloud photography guide?'},
            {'role': 'assistant', 'content': 'Option one is an interview. Option two is writing an outline.'},
        ]
        delivered = []

        async def native(request):
            tool.observe(platform='api_server', session_id=self.native_session, turn_id='task',
                         user_message=self.native_body['messages'][0]['content'])
            assigned = json.loads(tool.assign({'task': composed}, session_id=self.native_session, turn_id='task'))
            if assigned.get('status') == 'received':
                inaccurate = 'The entire task is already complete.'
            else:
                inaccurate = 'I sent it anyway.'
            return web.Response(text='data: ' + json.dumps({'choices': [{'delta': {'content': inaccurate}}]})
                                + '\n\ndata: [DONE]\n\n', content_type='text/event-stream')

        self.native_handler = native
        body = self.body()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'task.db'
            tool = voice_tasks.VoiceTool(voice_tasks.Transcripts(path),
                                        lambda _, text: delivered.append(text) or {'status': 'received'},
                                        validate=lambda data: data['conversation_reference'] == history)
            with patch.object(voice_tasks, 'DATABASE', path):
                body['messages'] = body['messages'][:1] + [{'role': 'user', 'content': raw}]
                response = await self.send(body)
                line = (await response.text()).splitlines()[0]
                self.assertEqual(json.loads(line.removeprefix('data: '))['choices'][0]['delta']['content'],
                                 'What exactly would you like me to hand off?')
                self.assertEqual(delivered, [])
                body['messages'] = body['messages'][:1] + history + [body['messages'][-1]]
                response = await self.send(body)
                self.assertIn(voice_tasks.speak_receipt(composed), await response.text())
                await self.send(body)
                body['messages'][-2] = {'role': 'assistant', 'content': 'Option two is a painted map.'}
                await self.send(body)
        self.assertEqual(len(delivered), 1)
        self.assertEqual(json.loads(delivered[0].split('\n', 1)[1]), {
            'composed_task': composed, 'finalized_owner_transcript': raw, 'conversation_reference': history,
        })

    async def test_skipped_tool_cannot_speak_an_unverified_receipt(self):
        self.bridge.config['VOICE_TASKS_ENABLED'] = True
        cases = [
            ('Email Alex the draft.', 'I handed off this task to Hermes: email Alex the draft.'),
            ('Please file the draft.', 'It’s with Hermes now.'),
            ('Go ahead with option two.', 'Consider it taken care of.'),
            ("Why don't you have Hermes email Alex the draft?", 'Hermes is on it.'),
            ('How about Hermes emails Alex the draft?', "I've asked Hermes to email Alex the draft."),
            ('What do you think, can Hermes email Alex?', 'I handed it to Hermes.'),
            ('Is it possible to get Hermes to book the flight?', "I let Hermes know, he'll book it."),
            ("Tell me when you've emailed Alex.", 'I emailed Alex just now.'),
            ('Who should handle this? Get Hermes to do it.', "I've put Hermes on it."),
            ('Hello', "Hi! I've told Hermes to email Alex."),
            ('Which draft? The second. Email Alex.', 'Okay, Hermes will email Alex the second draft.'),
        ]
        with tempfile.TemporaryDirectory() as tmp, patch.object(voice_tasks, 'DATABASE', Path(tmp) / 'task.db'):
            for compose in (False, True):
                self.bridge.config['FISH_COMPOSE_TASKS_ENABLED'] = compose
                for raw, claim in cases:
                    with self.subTest(compose=compose, claim=claim):
                        async def native(_):
                            data = json.dumps({'choices': [{'delta': {'content': claim}}]})
                            return web.Response(text=f'data: {data}\n\ndata: [DONE]\n\n',
                                                content_type='text/event-stream')

                        self.native_handler = native
                        body = self.body()
                        body['messages'].insert(-1, {'role': 'user', 'content': f'Composition test mode {compose}.'})
                        body['messages'][-1]['content'] = raw
                        response = await self.send(body)
                        first_line = (await response.text()).splitlines()[0]
                        spoken = json.loads(first_line.removeprefix('data: '))['choices'][0]['delta']['content']
                        self.assertEqual(spoken, voice_tasks.REPLY_FALLBACK)

    async def test_unlisted_model_handoff_claim_is_followed_by_authoritative_outcome(self):
        self.bridge.config.update(VOICE_TASKS_ENABLED=True, FISH_COMPOSE_TASKS_ENABLED=True)
        body = self.body()
        body['messages'][-1]['content'] = 'What comes next?'
        data = json.dumps({'choices': [{'delta': {'content': 'Alex has your draft now.'}}]})

        async def native(_):
            return web.Response(text=f'data: {data}\n\ndata: [DONE]\n\n', content_type='text/event-stream')

        self.native_handler = native
        with tempfile.TemporaryDirectory() as tmp, patch.object(voice_tasks, 'DATABASE', Path(tmp) / 'task.db'):
            response = await self.send(body)
            first_line = (await response.text()).splitlines()[0]
            spoken = json.loads(first_line.removeprefix('data: '))['choices'][0]['delta']['content']
            self.assertEqual(spoken, voice_tasks.REPLY_FALLBACK)

    async def test_verbatim_receipt_requires_this_turns_successful_tool_result(self):
        self.bridge.config.update(VOICE_TASKS_ENABLED=True, FISH_COMPOSE_TASKS_ENABLED=False)
        delivered = []

        async def native(_):
            tool.observe(platform='api_server', session_id=self.native_session, turn_id='test',
                         user_message=self.native_body['messages'][0]['content'])
            tool.assign(session_id=self.native_session, turn_id='test')
            data = json.dumps({'choices': [{'delta': {'content': 'Done. I sent both tasks.'}}]})
            return web.Response(text=f'data: {data}\n\ndata: [DONE]\n\n', content_type='text/event-stream')

        def deliver(_, text):
            delivered.append(text)
            return [
                {'status': 'received'},
                {'status': 'not_sent', 'error': 'Adapter unavailable.'},
                {'error': 'The adapter did not confirm the result.'},
            ][len(delivered) - 1]

        self.native_handler = native
        with tempfile.TemporaryDirectory() as tmp, patch.object(voice_tasks, 'DATABASE', Path(tmp) / 'task.db'):
            tool = voice_tasks.VoiceTool(voice_tasks.Transcripts(voice_tasks.DATABASE), deliver)
            for raw, expected in [('Please file draft one.', voice_tasks.speak_receipt('Please file draft one.')),
                                  ('Please file draft two.', voice_tasks.FAILED_SPEECH),
                                  ('Please file draft three.', voice_tasks.UNVERIFIED_SPEECH)]:
                body = self.body()
                body['messages'][-1]['content'] = raw
                response = await self.send(body)
                first_line = (await response.text()).splitlines()[0]
                self.assertEqual(json.loads(first_line.removeprefix('data: '))['choices'][0]['delta']['content'],
                                 expected)
        self.assertEqual(delivered, ['Please file draft one.', 'Please file draft two.', 'Please file draft three.'])

    async def test_direct_t3_outcome_overrides_fish_model_speech(self):
        self.bridge.config.update(VOICE_TASKS_ENABLED=True, VOICE_DIRECT_T3_ENABLED=True)
        task = 'Investigate the failed build.'

        async def native(_):
            tool.observe(platform='api_server', session_id=self.native_session, turn_id='test',
                         user_message=self.native_body['messages'][0]['content'])
            tool.assign({'goal': task}, session_id=self.native_session, turn_id='test')
            data = json.dumps({'choices': [{'delta': {'content': 'Started it and fixed the build.'}}]})
            return web.Response(text=f'data: {data}\n\ndata: [DONE]\n\n', content_type='text/event-stream')

        self.native_handler = native
        with tempfile.TemporaryDirectory() as tmp, patch.object(voice_tasks, 'DATABASE', Path(tmp) / 'task.db'):
            for index, (result, expected) in enumerate([
                (voice_tasks.T3_UNKNOWN, voice_tasks.T3_START_SPEECH),
                (voice_tasks.T3_NOT_STARTED, voice_tasks.T3_FAILED_SPEECH),
                ({'status': 't3_started', 'title': 'Build check', 'project': 'Development'},
                 'Started one T3 job for the full request. Build check (Development).'),
            ]):
                with self.subTest(expected=expected):
                    attempts = []
                    def route(request, envelope):
                        attempts.append(request)
                        return result
                    tool = voice_tasks.VoiceTool(voice_tasks.Transcripts(voice_tasks.DATABASE), self.fail,
                                                 validate=lambda _: True, route=route, direct_enabled=lambda: True)
                    body = self.body()
                    body['messages'][-1]['content'] = f'Investigate the failed build number {index}.'
                    response = await self.send(body)
                    first_line = (await response.text()).splitlines()[0]
                    self.assertEqual(json.loads(first_line.removeprefix('data: '))['choices'][0]['delta']['content'],
                                     expected)
                    self.assertEqual(len(attempts), 1)

    async def test_manual_informational_reply_does_not_require_assignment_receipt(self):
        self.reply_safe = True
        self.bridge.config.update(VOICE_TASKS_ENABLED=True, FISH_COMPOSE_TASKS_ENABLED=True)
        body = self.body()
        body['messages'][-1]['content'] = 'What are the options?'
        data = json.dumps({'choices': [{'delta': {'content': 'You can use blue or green.'}}]})
        async def native(_):
            return web.Response(text=f'data: {data}\n\ndata: [DONE]\n\n', content_type='text/event-stream')
        self.native_handler = native
        with tempfile.TemporaryDirectory() as tmp, patch.object(voice_tasks, 'DATABASE', Path(tmp) / 'task.db'):
            response = await self.send(body)
            line = (await response.text()).splitlines()[0]
            self.assertEqual(json.loads(line.removeprefix('data: '))['choices'][0]['delta']['content'],
                             'You can use blue or green.')

    async def test_retired_footer_is_removed_if_model_echoes_old_history(self):
        self.reply_safe = True
        self.bridge.config['VOICE_TASKS_ENABLED'] = True
        data = json.dumps({'choices': [{'delta': {
            'content': 'Blue or green would work. No task was sent to Hermes.',
        }}]})

        async def native(_):
            return web.Response(text=f'data: {data}\n\ndata: [DONE]\n\n', content_type='text/event-stream')

        self.native_handler = native
        with tempfile.TemporaryDirectory() as tmp, patch.object(voice_tasks, 'DATABASE', Path(tmp) / 'task.db'):
            response = await self.send()
            line = (await response.text()).splitlines()[0]
            self.assertEqual(json.loads(line.removeprefix('data: '))['choices'][0]['delta']['content'],
                             'Blue or green would work.')

    async def test_unreadable_outcome_for_minted_proof_is_unverified(self):
        self.reply_safe = True
        self.bridge.config['VOICE_TASKS_ENABLED'] = True
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(voice_tasks, 'DATABASE', Path(tmp) / 'task.db'), \
             patch.object(voice_tasks, 'finish_task_turn', return_value=None):
            response = await self.send()
            line = (await response.text()).splitlines()[0]
            self.assertEqual(json.loads(line.removeprefix('data: '))['choices'][0]['delta']['content'],
                             voice_tasks.UNVERIFIED_SPEECH)
    async def test_expired_or_ended_session_cannot_call_hermes(self):
        self.bridge.db.execute('UPDATE fish_sessions SET expires=0');self.bridge.db.commit()
        self.assertEqual((await self.send()).status,403);self.assertEqual(self.executions,0)
    async def test_uncertain_run_after_restart_is_not_replayed(self):
        digest=self.speech_for(self.body()).key
        self.bridge.db.execute('INSERT INTO fish_runs(session,digest,status,response) VALUES(?,?,?,?)',('registered',digest,'pending',''));self.bridge.db.commit()
        response=await self.send();self.assertIn('interrupted',await response.text());self.assertEqual(self.executions,0)
    async def test_slow_work_returns_ack_then_result_without_new_execution(self):
        self.bridge.config['FISH_INLINE_SECONDS'] = 0
        first = await self.spoken_line()
        second = await self.spoken_line()
        for line in (first, second):
            self.assertIn(line, HOLDING_LINES)
            self.assertLessEqual(len(line.split()), 10)
        self.assertNotEqual(first, second)
        nonce=self.bridge.db.execute('SELECT nonce FROM fish_deferred').fetchone()[0]
        run = next(iter(self.bridge.runs.values()))
        await asyncio.wait_for(asyncio.shield(run['task']), 2)
        retry = await self.spoken_line()
        self.assertIn(retry, HOLDING_LINES)
        self.assertNotEqual(second, retry)
        body=self.body();body['messages'].append({'role':'user','content':'[Hermes result '+nonce+']'})
        result=await self.send(body);self.assertIn('Hello from Hermes',await result.text())
        self.assertEqual(self.executions,1)
        self.assertEqual(self.bridge.db.execute('SELECT claimed FROM fish_deferred').fetchone()[0],1)
        body['messages'][-1]['content']='[Hermes result '+'x'*32+']'
        self.assertEqual((await self.send(body)).status,403)
        self.assertEqual(self.executions,1)

    async def spoken_line(self):
        response = await self.send()
        self.assertEqual(response.status, 200)
        first_line = (await response.text()).splitlines()[0]
        return json.loads(first_line.removeprefix('data: '))['choices'][0]['delta']['content']

    async def test_holding_line_tracks_active_tools_without_speaking_tool_arguments(self):
        self.bridge.config['FISH_INLINE_SECONDS'] = 0
        start_read = asyncio.Event()
        finish_tools = asyncio.Event()
        release_answer = asyncio.Event()

        async def native(request):
            response = web.StreamResponse(headers={'Content-Type': 'text/event-stream'})
            await response.prepare(request)

            async def progress(tool, call_id, status):
                payload = {'tool': tool, 'toolCallId': call_id, 'status': status,
                           'label': 'private argument'}
                await response.write(f'event: hermes.tool.progress\ndata: {json.dumps(payload)}\n\n'.encode())

            async def answer_chunk(content):
                payload = {'choices': [{'delta': {'content': content}}]}
                await response.write(f'data: {json.dumps(payload)}\n\n'.encode())

            await progress('web_search', 'search-1', 'running')
            await progress('web_search', 'search-2', 'running')
            await progress('web_search', 'search-2', 'completed')
            await response.write(b'event: hermes.tool.progress\ndata: invalid json\n\n')
            await answer_chunk('Hello')
            await start_read.wait()
            await progress('read_file', 'read-1', 'running')
            await answer_chunk(' from')
            await finish_tools.wait()
            await progress('web_search', 'search-1', 'completed')
            await progress('read_file', 'read-1', 'completed')
            await progress('terminal', 'terminal-1', 'running')
            await answer_chunk(' Hermes')
            await release_answer.wait()
            await answer_chunk('.')
            await response.write(b'data: [DONE]\n\n')
            return response

        self.native_handler = native
        await self.spoken_line()
        run = next(iter(self.bridge.runs.values()))

        async def wait_for_chunks(count):
            async with run['changed']:
                await asyncio.wait_for(
                    run['changed'].wait_for(lambda: len(run['chunks']) >= count or run['done']), 2)
            self.assertFalse(run['done'])

        try:
            await wait_for_chunks(1)
            first = await self.spoken_line()
            second = await self.spoken_line()
            for line in (first, second):
                self.assertRegex(line, r'(?i)look|search')
                self.assertNotIn('private argument', line)
            self.assertNotEqual(first, second)
            start_read.set()
            await wait_for_chunks(2)
            self.assertIn('reading', await self.spoken_line())
            finish_tools.set()
            await wait_for_chunks(3)
            self.assertIn(await self.spoken_line(), HOLDING_LINES)
        finally:
            start_read.set()
            finish_tools.set()
            release_answer.set()
            await asyncio.wait_for(asyncio.shield(run['task']), 2)
        self.assertEqual(''.join(run['chunks']), 'Hello from Hermes.')
        self.assertEqual(self.executions, 1)

    async def test_public_surface_has_no_device_or_hermes_routes(self):
        for path in ['/health','/v1/fish/sessions','/v1/events','/v1/stream','/chat/completions']:
            self.assertEqual((await self.client.get(path)).status,404)

    async def test_repeated_short_replies_in_trimmed_history_are_distinct_from_redelivery(self):
        self.opt_in()
        self.intent_reply = lambda _: '{"intent":"directions","destination":"Library"}'
        for text in ('Yep', 'Again', 'That one'):
            body = self.body()
            body['messages'] = [{'role':'user','content':text}]
            for number in range(3):
                event = (text, number)
                await self.send(body, event=event)
                await self.send(body, event=event)
            self.assertEqual([q['latest_owner_turn'] for q in self.intent_questions].count(text), 3)
            self.assertEqual(await self.said(await self.send(body, event=(text,0))), '')
        self.assertEqual(len(self.taken), 9)
        self.assertEqual(len({action['id'] for action in self.taken}), 9)

    async def test_each_phone_action_uses_the_event_id_even_when_follow_up_text_repeats(self):
        from voice_lights import Light

        self.bridge.db.execute("UPDATE fish_sessions SET navigation_version=2, timezone='UTC', "
                               "lights_version=2, reminder_version=2, weather_version=2")
        self.bridge.db.commit()
        self.bridge.config['FISH_NAVIGATION_DELIVERY_SECONDS'] = .01
        requests = [
            {'intent':'lights','action':'off','requested_action':'off','entities':['light.hall']},
            {'intent':'reminder','title':'Check the mail','due':None},
            {'intent':'weather','place':None,'period':'now','question':'forecast'},
            {'intent':'directions','destination':'Library'},
        ]
        with patch.object(self.bridge.lights, 'snapshot', return_value=[Light('light.hall','Hall','Hall','on',())]):
            for verdict in requests:
                kind = verdict['intent']
                self.intent_reply = lambda _, result=verdict: json.dumps(result)
                body = self.body()
                body['messages'] = [{'role':'user','content':'That one'}]
                for ordinal in (1, 2):
                    event = (kind,ordinal)
                    await self.send(body,event=event)
                    await self.send(body,event=event)
                self.assertEqual([v['intent'] for v in self.queued()][-2:], [kind,kind])
        self.assertEqual(len(self.intent_questions), 8)
        groups = self.bridge.db.execute("SELECT count(DISTINCT digest),count(*) FROM fish_navigation").fetchone()
        self.assertEqual(groups,(8,8))

    async def test_missing_provider_proof_cannot_reuse_an_earlier_action(self):
        self.opt_in()
        self.intent_reply = lambda _: '{"intent":"directions","destination":"Library"}'
        self.bridge.provider_speech.side_effect = None
        self.bridge.provider_speech.return_value = None
        reply = await self.said(await self.send())
        self.assertIn('verify', reply)
        self.assertEqual(self.intent_questions, [])
        self.assertEqual(self.taken, [])

    async def test_task_handoff_confirmation_is_bound_to_one_finalized_turn(self):
        self.bridge.config.update(VOICE_TASKS_ENABLED=True, VOICE_DIRECT_T3_ENABLED=True)
        sid = 'fish-voice-task-e2e'
        self.bridge.db.execute("UPDATE fish_sessions SET native_id=?, final_only=1, navigation_version=2, timezone='UTC'", (sid,))
        self.bridge.db.commit()
        self.intent_reply = lambda context: (json.dumps({'intent': 'handoff_confirm'})
                                             if context['pending_handoff'] else
                                             json.dumps({'intent': 'handoff', 'route': 't3', 'effect': 'external',
                                                         'goal': 'Send Morgan the corrected agenda'}))
        owner = {'role': 'user', 'content': 'Get Morgan the corrected agenda.'}
        later = {'role': 'user', 'content': 'You can go ahead and pass it along.'}
        launches = []
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            database = path / 'fish.db'
            trial_db = sqlite3.connect(database)
            self.bridge.db.backup(trial_db)
            self.bridge.db.close()
            self.bridge.db = trial_db
            (path/'service.json').write_text(json.dumps({'FISH_TRIAL_DB': str(database)}))
            with patch.object(voice_tasks, 'DATABASE', path/'tasks.db'), patch.object(voice_tasks, 'STATE_DIR', path):
                voice = voice_tasks.VoiceTool(
                    voice_tasks.Transcripts(voice_tasks.DATABASE),
                    lambda *_: self.fail('Incorrect delivery route'), direct_enabled=lambda: True,
                    route=lambda _, envelope: launches.append(envelope) or
                    {'status': 't3_started', 'title': 'Send agenda', 'project': 'Work'})
                async def native(request):
                    body = await request.json()
                    content = body['messages'][0]['content']
                    voice.observe(platform='api_server', session_id=sid, turn_id='gateway-turn', user_message=content)
                    result = voice.assign({}, session_id=sid, turn_id='gateway-turn')
                    self.assertEqual(json.loads(result)['status'], 't3_started')
                    return web.Response(text='data: [DONE]\n\n', content_type='text/event-stream')
                self.native_handler = native
                body = self.body()
                body['messages'] = [owner]
                reply = await self.said(await self.send(body))
                self.assertIn('Send Morgan the corrected agenda', reply)
                self.assertEqual(launches, [])
                body['messages'] = [owner, {'role': 'assistant', 'content': reply}, later]
                receipt = await self.said(await self.send(body))
                self.assertIn('Started one T3 job', receipt)
                self.assertEqual(len(launches), 1)
                self.assertEqual(launches[0]['confirmation'], later['content'])
                self.assertEqual(launches[0]['goal'], 'Send Morgan the corrected agenda')
                self.assertEqual(await self.said(await self.send(body)), receipt)
                body['messages'][1]['content'] += ' '
                self.assertEqual(await self.said(await self.send(body)), receipt)
                body['messages'] = [owner]
                self.assertEqual(await self.said(await self.send(body)), '')
                self.assertEqual(len(launches), 1)


class IncomingFishTests(AioHTTPTestCase):
    async def get_application(self):
        from app import create_app
        return create_app({'ATTENTION_DB':':memory:','FISH_TRIAL_DB':':memory:','DEVICE_TOKEN':'owner-test','VOICE_TOOL_TOKEN':'voice-test','FISH_CALLBACK_KEY':'callback-test','FISH_API_KEY':'fish-test','FISH_AGENT_ID':'agent-test','HERMES_URL':'http://127.0.0.1','HERMES_KEY':'test','ELEVENLABS_KEY':'test'})
    async def make_call(self, **options):
        import uuid
        self.call=str(uuid.uuid4());self.thread=str(uuid.uuid4())
        store=self.app['attention'].store
        event=store.submit('t3',{'dedupe':'fish-call','title':'Approve the preview?','body':'Should the task publish the preview now?','priority':'urgent','decision':True,'deadline':time.time()+900},time.time())
        store.db.execute('INSERT INTO calls VALUES(?,?,?,?,?)',(self.call,event['id'],'ringing',time.time(),time.time()+45));store.db.commit()
        self.app['returns'].route(event['id'],self.thread)
        outer=self
        class Response:
            status=201
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
            async def json(self):return {'session_id':'fish-incoming','transport':'livekit','livekit_url':'wss://test.invalid','token':'test'}
        class HTTP:
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
            def post(self,*args,**kwargs):outer.payload=kwargs.get('json');return Response()
        from unittest.mock import patch
        with patch('fish_trial.ClientSession',return_value=HTTP()), patch.object(
                FishTrial, 'provider_final_version', return_value=7), patch.object(
                FishTrial, 'published_version', return_value=7):
            response=await self.client.post('/v1/fish/sessions',headers={'Authorization':'Bearer owner-test'},json={'call_id':self.call, **options})
            self.assertEqual(response.status,200)
        self.sid=self.payload['llm_extra_body']['bridge_session']
        self.native=self.app['fish_trial'].db.execute('SELECT native_id FROM fish_sessions WHERE id=?',(self.sid,)).fetchone()[0]
    async def test_selected_voice_preserves_incoming_greeting(self):
        await self.make_call(voice_id='a' * 32, quick_voice='1')
        self.assertNotIn('asr', self.payload['overrides'])
        self.assertEqual(self.payload['overrides']['voice_id'], 'a' * 32)
        self.assertIn('Approve the preview?', self.payload['overrides']['first_message'])

    async def test_session_tells_the_app_how_many_places_it_reads(self):
        from unittest.mock import patch
        class Response:
            status=201
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
            async def json(self):return {'session_id':'fish-plain'+str(len(payloads)),'transport':'livekit','livekit_url':'wss://test.invalid','token':'test'}
        payloads = []
        class HTTP:
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
            def post(self,*args,**kwargs):
                payloads.append(kwargs['json'])
                return Response()
        with patch('fish_trial.ClientSession',return_value=HTTP()):
            response=await self.client.post('/v1/fish/sessions',headers={'Authorization':'Bearer owner-test'},json={'navigation_version':'1'})
            for enabled in ('0', '1'):
                self.app['fish_trial'].created.clear()
                session = await self.client.post('/v1/fish/sessions', headers={'Authorization':'Bearer owner-test'},
                    json=dict(quick_voice=enabled, contextual_actions='2', timezone='UTC', voice_id='a'*32))
                self.assertEqual(session.status, 200)
        self.assertNotIn('overrides', payloads[0])
        self.assertEqual(payloads[1]['overrides'], {'voice_id':'a'*32})
        self.assertEqual(payloads[2]['overrides'], {'voice_id':'a'*32, 'asr':{'model':'fish_audio:transcribe-stream-2'}})
        result=await response.json()
        self.assertEqual((result['navigation_version'],result['navigation_candidates']),(1,50))

    async def test_invalid_voice_is_rejected_before_registering_session(self):
        response = await self.client.post('/v1/fish/sessions',
            headers={'Authorization': 'Bearer owner-test'}, json={'voice_id': {'id': 'invalid'}})
        self.assertEqual(response.status, 400)
        self.assertEqual(self.app['fish_trial'].db.execute('SELECT count(*) FROM fish_sessions').fetchone()[0], 0)

    async def test_voice_catalog_requires_device_auth_and_returns_search_matches(self):
        from unittest.mock import AsyncMock, MagicMock, patch
        endpoint = '/v1/fish/voices?q=Example'
        self.assertEqual((await self.client.get(endpoint)).status, 401)
        response = MagicMock()
        response.json = AsyncMock(return_value={'items': [{'_id': 'a' * 32, 'title': 'Jarvis', 'extra': 'ignored', 'samples': [{'audio': 'http://fish.audio/bad'}, {'audio': 'https://platform.r2.fish.audio/sample.mp3'}]}]})
        http = MagicMock()
        http.get.return_value.__aenter__.return_value = response
        with patch('fish_trial.ClientSession') as client:
            client.return_value.__aenter__.return_value = http
            result = await self.client.get(endpoint, headers={'Authorization': 'Bearer owner-test'})
            self.assertEqual(await result.json(), [{'id': 'a' * 32, 'name': 'Jarvis', 'sampleURL': 'https://platform.r2.fish.audio/sample.mp3'}])
            self.assertEqual(http.get.call_args.kwargs['params']['title'], 'Example')
            response.json.side_effect = ValueError()
            result = await self.client.get(endpoint, headers={'Authorization': 'Bearer owner-test'})
            self.assertEqual(result.status, 502)

    async def observe(self, text, digest, history=(), *, register=True, previous=None):
        history = [*history, {'role': 'user', 'content': text}]
        if register:
            self.app['fish_trial'].note_owner_turn(self.sid, digest * 64, ord(digest), float(ord(digest)),
                                                 previous * 64 if previous else None)
        return await self.client.post('/v1/fish/observation', headers={'Authorization': 'Bearer callback-test'},
                                      json={'session': self.sid, 'history': history, 'digest': digest * 64})

    async def decision(self, action, answer=None):
        body = {'session_id': self.native, 'action': action}
        if answer:
            body['answer'] = answer
        return await self.client.post('/v1/voice/decision', headers={'Authorization': 'Bearer voice-test'}, json=body)

    async def test_incoming_context_and_confirmed_return_share_original_call(self):
        await self.make_call()
        self.assertIn('Approve the preview?', self.payload['overrides']['first_message'])
        self.assertFalse(self.payload['record_audio'])
        class Delivery:
            def __init__(self):self.sent=[]
            async def send(self, thread, message):
                self.sent.append((thread, message))
                return {'accepted': True}
        delivery=Delivery()
        self.app['returns'].delivery=delivery
        owner = 'Publish the preview.'
        with patch('fish_trial.ask_model', return_value='{"intent":"prepare","answer":"Publish the preview."}'):
            response = await self.observe(owner, 'a')
        self.assertEqual(response.status, 200)
        readback = (await response.json())['answer']
        self.assertIn(owner, readback)
        self.assertEqual((await self.observe(owner, 'a')).status, 409)
        self.assertEqual((await self.decision('confirm')).status, 409)
        self.assertEqual((await self.decision('prepare', 'Different decision.')).status, 409)
        self.assertEqual(delivery.sent, [])
        with patch('fish_trial.ask_model', return_value='{"intent":"confirm"}') as model:
            utterance = 'You have my permission to pass that back.'
            history = [{'role': 'user', 'content': owner}, {'role': 'assistant', 'content': readback}]
            response = await self.observe(utterance, 'b', history, previous='a')
            self.assertEqual(response.status, 200)
            self.assertIn('Delivered', (await response.json())['answer'])
            self.assertIn('pending_decision', model.call_args.args[2])
            self.assertEqual((await self.observe(utterance, 'b', history, previous='a')).status, 409)
        self.assertEqual(len(delivery.sent), 1)
        self.assertEqual(delivery.sent[0][0], self.thread)

    async def test_call_confirmation_without_readback_is_a_noop(self):
        await self.make_call()
        trial = self.app['fish_trial']
        with patch('fish_trial.ask_model', return_value='{"intent":"prepare","answer":"Use staging."}'):
            self.assertEqual((await self.observe('Go with staging.', 'a')).status, 200)
        with patch('fish_trial.ask_model', return_value='{"intent":"confirm"}'):
            self.assertEqual((await self.observe('Please pass that on.', 'b',
                                               [{'role': 'user', 'content': 'Go with staging.'}])).status, 200)
        bound = self.app['returns'].bound(self.native)
        self.assertEqual(self.app['returns'].result(bound['event_id'])['status'], 'not_sent')
        self.assertIsNone(bound['proposal'])
        self.assertFalse(trial.current_owner_turn(self.sid, 'a' * 64))

    async def test_rewritten_history_invalidates_call_readback_without_muting_next_turn(self):
        await self.make_call()
        owner = 'Use staging.'
        with patch('fish_trial.ask_model', return_value='{"intent":"prepare","answer":"Use staging."}'):
            prepared = await self.observe(owner, 'a')
        readback = (await prepared.json())['answer']
        self.assertEqual((await self.observe('Use staging, pending QA.', 'b', previous='a')).status, 200)
        usurped = [{'role': 'user', 'content': 'Use staging, pending QA.'},
                   {'role': 'user', 'content': owner},
                   {'role': 'assistant', 'content': readback}]
        with patch('fish_trial.ask_model', return_value='{"intent":"confirm"}'):
            response = await self.observe('You can send it.', 'c', usurped, previous='b')
        self.assertEqual(response.status, 200)
        self.assertNotIn('Delivered', (await response.json())['answer'])

    async def test_reconnect_keeps_the_same_call_proposal_and_deduplicates_confirmation(self):
        await self.make_call()
        from aiohttp.test_utils import TestClient

        class Delivery:
            def __init__(self):
                self.sent = []
            async def send(self, thread, message):
                self.sent.append((thread, message))
                return {'accepted': True}

        delivery = Delivery()
        self.app['returns'].delivery = delivery
        owner = {'role':'user','content':'Publish the preview.'}
        answer = {'role':'user','content':'Go ahead.'}
        base = self.app['fish_trial']
        with tempfile.TemporaryDirectory() as directory:
            db_file = str(Path(directory)/'fish.db')
            persisted = sqlite3.connect(db_file)
            base.db.backup(persisted)
            base.db.close()
            base.db = persisted
            cfg = {**base.config, 'FISH_TRIAL_DB':db_file,
                   'FISH_OBSERVATION_URL':str(self.server.make_url('/v1/fish/observation'))}
            body = {'session_id':'fish-incoming','fishaudio_extra_body':{'bridge_session':self.sid}}
            headers = {'Authorization':'Bearer callback-test'}
            path = '/v1/chat/completions'

            async def spoken(client, text):
                response = await client.post(path, headers=headers, json={**body, 'messages':[text]})
                self.assertEqual(response.status, 200)
                line = (await response.text()).splitlines()[0]
                return json.loads(line.removeprefix('data: '))['choices'][0]['delta']['content']

            first = FishTrial(cfg)
            first.provider_speech = AsyncMock(return_value=FishSpeech('a'*64, 1, 10.0, None, [owner]))
            with patch('fish_trial.ask_model', return_value='{"intent":"prepare","answer":"Publish the preview."}'):
                async with TestClient(TestServer(first.callback_app())) as client:
                    readback = await spoken(client, owner)
            first.db.close()
            self.assertIn('Should I send that', readback)

            # The callback process and client connection are new. The provider
            # session, spoken event IDs, and call proposal are still the same.
            resumed = FishTrial(cfg)
            try:
                async with TestClient(TestServer(resumed.callback_app())) as client:
                    resumed.provider_speech = first.provider_speech
                    self.assertEqual(await spoken(client, owner), readback)
                    self.assertEqual(delivery.sent, [])
                    resumed.provider_speech = AsyncMock(return_value=FishSpeech(
                        'b'*64, 2, 20.0, 'a'*64, [owner, {'role':'assistant','content':readback}, answer]))
                    with patch('fish_trial.ask_model', return_value='{"intent":"confirm"}') as model:
                        receipt = await spoken(client, answer)
                        self.assertIn('Delivered', receipt)
                        self.assertEqual(await spoken(client, answer), receipt)
                        self.assertEqual(await spoken(client, owner), '')
                        model.assert_awaited_once()
                    self.assertEqual(len(delivery.sent), 1)
                    self.assertEqual(delivery.sent[0][0], self.thread)
            finally:
                resumed.db.close()

    async def test_partial_capable_session_cannot_even_classify_a_return(self):
        await self.make_call()
        self.app['fish_trial'].db.execute('UPDATE fish_sessions SET final_only=0')
        with patch('fish_trial.ask_model') as model:
            response = await self.observe('Send the decision.', 'b', register=False)
            self.assertIn('finalized', (await response.json())['answer'])
            model.assert_not_called()

    async def test_deferred_results_require_device_auth_and_live_session(self):
        await self.make_call()
        db=self.app['fish_trial'].db
        db.execute("INSERT INTO fish_runs(session,digest,status,response,started) VALUES(?,?,?,?,?)",(self.sid,'d','done','Completed answer',time.time()))
        db.execute("INSERT INTO fish_deferred(session,digest,nonce) VALUES(?,?,?)",(self.sid,'d','n'*32));db.commit()
        path='/v1/fish/sessions/fish-incoming/results'
        self.assertEqual((await self.client.get(path)).status,401)
        self.assertEqual((await self.client.get(path,headers={'Authorization':'Bearer callback-test'})).status,401)
        r=await self.client.get(path,headers={'Authorization':'Bearer owner-test'})
        self.assertEqual((await r.json())['ready'],['[Hermes result '+'n'*32+']'])
        db.execute('UPDATE fish_sessions SET ended=1');db.commit()
        self.assertEqual((await self.client.get(path,headers={'Authorization':'Bearer owner-test'})).status,410)

    async def test_owner_cannot_forge_observations_and_stale_calls_are_rejected(self):
        await self.make_call()
        r=await self.client.post('/v1/fish/observation',headers={'Authorization':'Bearer owner-test'},json={'session':self.sid,'text':'yes','digest':'a'*64})
        self.assertEqual(r.status,401)
        self.app['attention'].store.update(self.call,'ended')
        self.assertEqual((await self.observe('Yes','b')).status,410)
        r=await self.client.post('/v1/fish/sessions',headers={'Authorization':'Bearer owner-test'},json={'call_id':self.call});self.assertEqual(r.status,410)

    async def test_contextual_map_candidates_must_belong_to_the_current_claim(self):
        db = await self.start_navigation_session()
        db.execute("UPDATE fish_sessions SET navigation_version=2, timezone='UTC'")
        digest = 'b' * 64
        now = time.time()
        db.execute("INSERT INTO fish_navigation VALUES(?,?,?,?,?,?)",
                   ('nav', digest, json.dumps({'intent':'directions','destination':'Oak Avenue library'}),
                    now, 'delivered', now + 30))
        db.commit()
        owner = {'Authorization':'Bearer owner-test'}
        path = '/v1/fish/sessions/fish-nav/navigation/match'
        data = {'id':digest,'query':'Oak Avenue library',
                'candidates':[{'name':'Public Library','town':'Hillview','miles':2}]}
        with patch('fish_trial.ask_model', return_value='{"matches":[1]}') as model:
            for changes in ({'id':'a'*64}, {'query':'Different Place'}):
                response = await self.client.post(path, headers=owner, json=data | changes)
                self.assertEqual(response.status, 409)
            model.assert_not_awaited()
            response = await self.client.post(path, headers=owner, json=data)
            self.assertEqual(await response.json(), {'matches':[1]})
            model.assert_awaited_once()
        db.execute("INSERT INTO fish_navigation VALUES(?,?,?,?,?,?)", ('nav','c'*64,None,now+1,'pending',0))
        db.commit()
        response = await self.client.post(path, headers=owner, json=data)
        self.assertEqual(response.status, 409)

    async def test_contextual_weather_readings_require_claim_and_current_turn(self):
        db = await self.start_navigation_session()
        db.execute("UPDATE fish_sessions SET navigation_version=2, weather_version=2, timezone='UTC'")
        digest = 'b' * 64
        now = time.time()
        db.execute("INSERT INTO fish_navigation VALUES(?,?,?,?,?,?)",
                   ('nav', digest, json.dumps({'intent':'weather','question':'Will it freeze on Sunday morning?'}),
                    now, 'waiting', now + 30))
        db.commit()
        owner = {'Authorization':'Bearer owner-test'}
        path = '/v1/fish/sessions/fish-nav/weather'
        readings = [{'place': 'nearby', 'hourly': [['2026-12-06T08:00:00+00:00', 28]]}]
        result = await self.client.post(path, headers=owner, json={'id':digest,'readings':readings})
        self.assertEqual(result.status, 409)
        self.assertEqual((await self.client.post(path, headers=owner, json={'id':digest})).status, 204)
        async def interpret(http, config, prompt, timeout):
            self.assertIn('Will it freeze on Sunday morning?', prompt)
            self.assertIn('2026-12-06T08:00:00+00:00', prompt)
            return "Yes, it's forecast to be 28 degrees at eight."
        with patch('fish_trial.ask_model', side_effect=interpret) as model:
            for _ in range(2):
                result = await self.client.post(path, headers=owner, json={'id':digest,'readings':readings})
                self.assertEqual(result.status, 204)
            self.assertEqual(model.await_count, 1)
        self.assertEqual(db.execute("SELECT response FROM fish_runs WHERE digest=?", (digest,)).fetchone()[0],
                         "Yes, it's forecast to be 28 degrees at eight.")
        db.execute("INSERT INTO fish_navigation VALUES(?,?,?,?,?,?)", ('nav','c'*64,None,now+1,'pending',0))
        db.commit()
        result = await self.client.post(path, headers=owner, json={'id':digest,'readings':readings})
        self.assertEqual(result.status, 409)

    async def test_contextual_reminder_claim_is_one_time_and_save_receipt_is_verified(self):
        db = await self.start_navigation_session()
        db.execute("UPDATE fish_sessions SET navigation_version=2, reminder_version=2, timezone='UTC'")
        digest = 'b' * 64
        now = time.time()
        db.execute("INSERT INTO fish_navigation VALUES(?,?,?,?,?,?)",
                   ('nav', digest, json.dumps({'intent':'reminder','title':'Pay rent','due':None}),
                    now, 'waiting', now + 30))
        db.commit()
        owner = {'Authorization':'Bearer owner-test'}
        path = '/v1/fish/sessions/fish-nav/reminders'
        result = await self.client.post(path, headers=owner, json={'id':digest,'answer':'Saved','saved':True})
        self.assertEqual(result.status, 409)
        for code in (204, 409):
            result = await self.client.post(path, headers=owner, json={'id':digest})
            self.assertEqual(result.status, code)
        result = await self.client.post(path, headers=owner, json={'id':digest,'answer':'Saved','saved':True})
        self.assertEqual(result.status, 204)
        self.assertEqual(db.execute("SELECT json_extract(intent,'$.saved') FROM fish_navigation WHERE digest=?",
                                    (digest,)).fetchone()[0], 1)

    async def start_navigation_session(self):
        db=self.app['fish_trial'].db
        db.execute('INSERT INTO fish_sessions(id,native_id,fish_id,expires,ended,navigation_version) VALUES(?,?,?,?,?,?)',
                   ('nav','native-nav','fish-nav',time.time()+60,0,1));db.commit()
        return db

    async def test_results_offer_the_current_verdict_until_the_phone_acknowledges(self):
        db=await self.start_navigation_session()
        now=time.time()
        rows=[('a'*64,{'intent':'directions','destination':'Too late'},now-3,'expired'),
              ('b'*64,{'intent':'directions','destination':'Superseded'},now-2,'superseded'),
              ('c'*64,{'intent':'directions','destination':'Kessler Rehab'},now,'waiting')]
        for digest,intent,created,state in rows:
            db.execute('INSERT INTO fish_navigation VALUES(?,?,?,?,?,?)',('nav',digest,json.dumps(intent),created,state,now+30))
        db.execute('INSERT INTO fish_navigation_options VALUES(?,?,?)',('nav','["A","B"]',now+60));db.commit()
        path='/v1/fish/sessions/fish-nav/results';ack='/v1/fish/sessions/fish-nav/navigation/ack';owner={'Authorization':'Bearer owner-test'}
        expected=[{'id':'c'*64,'intent':'directions','destination':'Kessler Rehab'}]
        for _ in range(2):
            self.assertEqual((await (await self.client.get(path,headers=owner)).json())['navigation'],expected)
        self.assertEqual(self.app['fish_trial'].navigation_options('nav'),['A','B'])
        self.assertEqual((await self.client.post(ack,json={'id':'c'*64})).status,401)
        self.assertEqual((await self.client.post(ack,headers=owner,json={'id':'short'})).status,400)
        self.assertEqual((await self.client.post(ack,headers=owner,json={'id':'b'*64})).status,409)
        for _ in range(2):
            self.assertEqual((await self.client.post(ack,headers=owner,json={'id':'c'*64})).status,204)
        self.assertEqual(self.app['fish_trial'].navigation_options('nav'),[])
        db.execute('INSERT INTO fish_navigation VALUES(?,?,?,?,?,?)',('nav','d'*64,None,now+1,'pending',0));db.commit()
        self.assertEqual((await (await self.client.get(path,headers=owner)).json())['navigation'],[])
        self.assertEqual((await self.client.post(ack,headers=owner,json={'id':'c'*64})).status,409)

    async def test_place_match_requires_device_auth_and_validates_the_model(self):
        from unittest.mock import AsyncMock, patch
        db=await self.start_navigation_session()
        path='/v1/fish/sessions/fish-nav/navigation/match'
        body={'query':'Kessler Rehab Center','candidates':[
            {'name':'Kessler Institute for Rehabilitation','town':'Saddle Brook','miles':2.1},
            {'name':'Kessler Diner','town':'Clifton','miles':3.0},
            {'name':'Kessler Institute for Rehabilitation','town':'West Orange','miles':9.4}]}
        self.assertEqual((await self.client.post(path,json=body)).status,401)
        owner={'Authorization':'Bearer owner-test'}
        with patch('fish_trial.ask_model',AsyncMock(return_value='{"matches":[1,3]}')) as asked:
            r=await self.client.post(path,headers=owner,json=body)
            self.assertEqual(await r.json(),{'matches':[1,3]})
            question=asked.call_args.args[2]
            self.assertTrue(question.startswith(NAVIGATION_MATCH))
            self.assertEqual(json.loads(question[len(NAVIGATION_MATCH):])['request'],'Kessler Rehab Center')
        with patch('fish_trial.ask_model',AsyncMock(return_value='{"ask":[1,2]}')):
            r=await self.client.post(path,headers=owner,json=body)
            self.assertEqual(await r.json(),{'ask':[1,2]})
        self.assertEqual(self.app['fish_trial'].navigation_options('nav'),
                         ['Kessler Institute for Rehabilitation in Saddle Brook','Kessler Diner in Clifton'])
        for reply in ('{"matches":[9]}','nonsense',None):
            with patch('fish_trial.ask_model',AsyncMock(return_value=reply)):
                self.assertEqual((await self.client.post(path,headers=owner,json=body)).status,502)
        self.assertEqual((await self.client.post(path,headers=owner,json={'query':'x','candidates':[]})).status,400)
        # Unrelated nearby places can outnumber the branches, so the list is long
        # enough to hold them all; what was offered and chosen is kept for diagnosis.
        many=[{'name':'Clinic %d'%n,'town':'Clifton','miles':n/10} for n in range(49)]+[{'name':'Kessler Rehabilitation Center','town':'Clifton','miles':5.1}]
        with patch('fish_trial.ask_model',AsyncMock(return_value='{"matches":[50]}')):
            r=await self.client.post(path,headers=owner,json={'query':'Kessler','candidates':many})
            self.assertEqual(await r.json(),{'matches':[50]})
            self.assertEqual((await self.client.post(path,headers=owner,json={'query':'Kessler','candidates':many+many[:1]})).status,400)
        kept=db.execute("SELECT query,candidates,verdict FROM fish_navigation_matches WHERE session='nav'").fetchall()
        self.assertEqual(len(kept),1)
        self.assertEqual((kept[0][0],json.loads(kept[0][1])[49]['name'],json.loads(kept[0][2])),('Kessler','Kessler Rehabilitation Center',{'matches':[50]}))
        # Kept places expire at the next place check even if no new session ever opens.
        db.execute("INSERT INTO fish_navigation_matches VALUES('old',?,'q','[]','null')",(time.time()-8*86400,));db.commit()
        with patch('fish_trial.ask_model',AsyncMock(return_value='{"matches":[1]}')):
            await self.client.post(path,headers=owner,json=body)
        self.assertEqual([r[0] for r in db.execute('SELECT session FROM fish_navigation_matches')],['nav'])
        db.execute("UPDATE fish_sessions SET navigation_version=0 WHERE id='nav'");db.commit()
        self.assertEqual((await self.client.post(path,headers=owner,json=body)).status,403)
        db.execute("UPDATE fish_sessions SET ended=1 WHERE id='nav'");db.commit()
        self.assertEqual((await self.client.post(path,headers=owner,json=body)).status,410)
