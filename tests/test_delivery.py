import asyncio
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from astrbot_plugin_miss.core import service
from astrbot_plugin_miss.core.storage import MissStorage


def skip(reason):
    return json.dumps({'decision': 'skip', 'reason_code': reason})


SEND = json.dumps({'decision': 'send', 'text': '我刚画了一只歪歪扭扭的小鸟。'})


class DeliveryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'test.db'
        self.umo = 'test:FriendMessage:demo'
        self.db = MissStorage(self.path)
        self.db.ensure_contact(self.umo, in_whitelist=True)
        self.svc = service.CompanionService(object(), {'auto_send': True, 'weather_city': '',
            'quiet_period': '00:00-00:00'}, self.db)
        self.svc.call_model = AsyncMock(return_value=SEND)
        self.svc.history = AsyncMock(return_value=[])
        self.svc._write_history = AsyncMock()
        self.svc.weather.get = AsyncMock(return_value=('', 'weather_not_configured'))
        self.send = self.enterContext(patch.object(service, 'send_text', return_value={'message_id': '123'}))
        self.zone = ZoneInfo('Asia/Shanghai')
        self.day = '2026-12-21'
        self.now = datetime(2026, 12, 21, 10, 23, tzinfo=self.zone).timestamp()
        self.enterContext(patch('time.time', side_effect=lambda: self.now))
        self.svc.local_now = lambda umo: datetime.fromtimestamp(self.now, self.zone)

    def plan(self, age=6522, ttl=1000):
        self.db.inbound(self.umo, self.now - age, 'demo', 'bot', 'test')
        self.db.save_plan(self.umo, self.day, [{'planned_at': self.now-1, 'expires_at': self.now+ttl, 'topic': '窗外'}])
        return self.row()

    def row(self):
        return self.db.list_plan(self.umo, self.day)[0]

    async def test_actual_age_review_once_and_only_one_send(self):
        row = self.plan()
        self.svc.call_model.side_effect = [skip('recent_chat_and_duplicate_topic'), SEND]
        await self.svc.deliver(row)
        await self.svc.deliver(row)
        first, second = [json.loads(c.args[0]) for c in self.svc.call_model.await_args_list]
        self.assertEqual(first['timing'], {'seconds_since_user': 6522, 'seconds_since_outreach': None, 'confirmed_unanswered': 0})
        self.assertEqual(second['review']['previous_reason'], 'recent_chat_and_duplicate_topic')
        self.assertEqual(self.row()['status'], 'SENT_CONFIRMED')
        self.send.assert_awaited_once()
        self.svc._write_history.assert_awaited_once()

    async def test_cooldown_rechecks_at_boundary_without_spending_budget(self):
        row=self.plan()
        with self.db.conn(True) as db:
            db.execute('UPDATE contacts SET last_sent=? WHERE umo=?',(self.now-1190,self.umo))
        await self.svc.deliver(row)
        self.assertEqual((self.row()['reason'],self.row()['next_evaluation_at']),('interval_wait',self.now+10))
        self.svc.call_model.assert_not_awaited()
        self.db.recover()
        self.now+=9
        self.assertEqual(self.db.due(),[])
        self.now+=1
        await self.svc.deliver(self.db.due()[0])
        self.send.assert_awaited_once()
        self.svc.call_model.assert_awaited_once()

    async def test_progressive_interval_and_inbound_cancellation(self):
        row=self.plan(ttl=3000)
        self.svc.config['unanswered_policy']='progressive'
        with self.db.conn(True) as db:
            db.execute('UPDATE contacts SET last_sent=?,unanswered=1 WHERE umo=?',(self.now-1250,self.umo))
        await self.svc.deliver(row)
        self.assertEqual(self.row()['next_evaluation_at'],self.now+1150)
        self.db.inbound(self.umo)
        self.assertEqual(self.row()['status'],'CANCELLED')
        self.svc.call_model.assert_not_awaited()

    async def test_cooldown_at_expiry_is_not_retried(self):
        row=self.plan(ttl=10)
        with self.db.conn(True) as db:
            db.execute('UPDATE contacts SET last_sent=? WHERE umo=?',(self.now-1190,self.umo))
        await self.svc.deliver(row)
        self.assertEqual((self.row()['status'],self.row()['reason']),('SKIPPED_RULE','min_interval'))
        self.svc.call_model.assert_not_awaited()

    async def test_preview_reuses_future_topic_but_rejects_changed_scope(self):
        self.db.save_plan(self.umo,self.day,[{'planned_at':self.now+30,'topic':'分享新歌'}])
        self.svc.call_model.return_value=json.dumps({'opportunities':[{'topic':'分享新歌','index':0}]})
        preview=await self.svc.preview(self.umo)
        self.assertEqual([r['topic'] for r in preview['items']],['分享新歌'])
        self.assertNotIn('分享新歌',json.loads(self.svc.call_model.await_args_list[0].args[0])['avoid_topics'])
        self.now+=31
        result=await self.svc.apply_preview(self.umo,preview['preview_token'])
        self.assertEqual(result['reason'],'plan_changed_after_preview')
        self.assertEqual(self.db.plan_revision(self.umo,self.day),1)
        self.assertEqual((await self.svc.preview(self.umo))['items'],[])
        self.send.assert_not_awaited()

    async def test_no_remaining_slots_skips_context_reads(self):
        self.now+=12*3600
        self.svc.recall_memory=AsyncMock()
        self.assertEqual((await self.svc.preview(self.umo))['reason'],'no_remaining_slots')
        for fn in (self.svc.history,self.svc.recall_memory,self.svc.weather.get,self.svc.call_model):
            fn.assert_not_awaited()

    async def test_default_memory_respects_configured_character_limit(self):
        from types import SimpleNamespace as NS
        compose=AsyncMock(return_value='记'*500)
        plugin=NS(service=NS(bridge_compose_context=compose))
        ctx=NS(get_registered_star=lambda _:NS(star_cls=plugin),
               persona_manager=NS(resolve_selected_persona=AsyncMock(return_value=('demo',None,None))))
        bridge=service.MemoryCompanionBridge(ctx,{'memory_enabled':True,'memory_max_chars':200})
        result,reason=await bridge.recall(self.umo,dict(user_id='demo',bot_id='bot',platform='test'),'query')
        self.assertEqual((len(result),reason),(200,'memorycompanion_ok'))
        self.assertEqual(compose.await_args.kwargs['max_chars'],200)

    async def test_active_chat_wait_resumes_after_restart(self):
        row = self.plan(age=60)
        await self.svc.deliver(row)
        self.assertEqual(self.row()['reason'], 'chat_wait')
        self.assertEqual(self.row()['next_evaluation_at'], self.now+240)
        self.svc.call_model.assert_not_awaited()
        self.db = self.svc.storage = MissStorage(self.path)
        self.db.recover()
        self.now += 239
        self.assertEqual(self.db.due(), [])
        self.now += 1
        await self.svc.deliver(self.db.due()[0])
        self.send.assert_awaited_once()
        self.assertEqual(self.db.daily_usage(self.umo, self.day), 1)

    async def test_chat_wait_interrupted(self):
        await self.svc.deliver(self.plan(age=10))
        self.db.inbound(self.umo)
        self.now += 300
        self.assertEqual(self.db.due(), [])
        self.assertEqual(self.row()['status'], 'CANCELLED')
        self.send.assert_not_awaited()

    async def test_chat_wait_exceeds_expiry(self):
        await self.svc.deliver(self.plan(age=10, ttl=290))
        self.assertEqual(self.row()['reason'], 'recent_chat')
        self.svc.call_model.assert_not_awaited()

    async def test_second_skip_is_final(self):
        self.svc.call_model.side_effect = [skip('avoid_disturbing_unresponsive_user'), skip('duplicate_care_topic')]
        await self.svc.deliver(self.plan())
        self.assertEqual(self.row()['reason'], 'duplicate_care_topic')
        self.assertEqual(self.svc.call_model.await_count, 2)
        self.send.assert_not_awaited()

    async def test_verbatim_repeat_blocked_even_on_review(self):
        self.svc.history.return_value = [{'role': 'assistant', 'content': '我刚画了一只歪歪扭扭的小鸟！'}]
        await self.svc.deliver(self.plan())
        self.assertEqual(self.row()['reason'], 'duplicate_text')
        self.assertEqual(self.svc.call_model.await_count, 2)
        self.send.assert_not_awaited()

    async def test_silence_and_unknown_are_not_reinterpreted(self):
        for reason in ('quiet_request', 'user_busy', 'custom_do_not_contact', 'do_not_disturb_unreplied', 'unsafe_context'):
            self.assertNotIn(reason, service.REVIEWABLE_SKIPS)
        self.svc.call_model.return_value = skip('quiet_request')
        await self.svc.deliver(self.plan())
        self.svc.call_model.assert_awaited_once()
        self.assertEqual(self.row()['reason'], 'quiet_request')
        self.send.assert_not_awaited()

    async def test_unanswered_limit_precedes_review(self):
        row = self.plan()
        with self.db.conn(True) as db:
            db.execute('UPDATE contacts SET unanswered=3')
        await self.svc.deliver(row)
        self.assertEqual(self.row()['reason'], 'unanswered_limit')
        self.svc.call_model.assert_not_awaited()

    async def test_quiet_hours_precede_model(self):
        self.svc.config['quiet_period'] = '10:00-11:00'
        await self.svc.deliver(self.plan())
        self.assertEqual(self.row()['reason'], 'quiet_hours')
        self.svc.call_model.assert_not_awaited()

    async def test_inbound_during_review_cancels_send(self):
        async def model(prompt, *args, **kwargs):
            if 'review' not in json.loads(prompt):
                return skip('recent_active_chat')
            self.db.inbound(self.umo)
            return SEND
        self.svc.call_model.side_effect = model
        await self.svc.deliver(self.plan())
        self.assertEqual(self.row()['status'], 'CANCELLED')
        self.send.assert_not_awaited()

    async def test_timeout_on_review_respects_total_budget(self):
        self.svc.call_model.side_effect = [skip('duplicate_topic'), TimeoutError(), TimeoutError()]
        await self.svc.deliver(self.plan())
        self.assertEqual(self.row()['evaluation_attempts'], 2)
        self.now += 120
        await self.svc.deliver(self.db.due()[0])
        self.assertEqual(self.row()['status'], 'MODEL_ERROR')
        self.assertEqual(self.svc.call_model.await_count, 3)
        self.send.assert_not_awaited()

    async def test_missing_last_inbound_is_not_a_live_chat(self):
        row = self.plan()
        with self.db.conn(True) as db:
            db.execute('UPDATE contacts SET last_inbound=0')
        self.svc.call_model.side_effect = [skip('recent_unreplied_proactive'), SEND]
        await self.svc.deliver(row)
        self.assertIsNone(json.loads(self.svc.call_model.await_args_list[0].args[0])['timing']['seconds_since_user'])
        self.send.assert_awaited_once()

    async def test_contact_disabled_during_review_prevents_send(self):
        async def model(prompt, *args, **kwargs):
            if 'review' not in json.loads(prompt):
                return skip('duplicate_topic')
            self.db.set_contact_options(self.umo, enabled=False)
            return SEND
        self.svc.call_model.side_effect = model
        await self.svc.deliver(self.plan())
        self.assertEqual(self.row()['status'], 'CANCELLED')
        self.send.assert_not_awaited()

    async def test_dec21_three_confirmations_then_wait_for_user(self):
        def stamp(hour, minute):
            return datetime(2026, 12, 21, hour, minute, tzinfo=self.zone).timestamp()
        self.now = stamp(8, 34)
        self.db.inbound(self.umo)
        slots = [stamp(*hm) for hm in [(11,20), (11,48), (12,17), (12,45), (13,14)]]
        self.db.save_plan(self.umo, self.day, [dict(planned_at=t, topic=str(i)) for i,t in enumerate(slots)])
        self.svc.call_model.side_effect = [SEND, skip('recent_unreplied_proactive'),
            json.dumps({'decision':'send','text':'路过面包店，闻到桂花香了。'}),
            skip('unanswered_proactive_message'), json.dumps({'decision':'send','text':'窗台的小番茄终于红了。'}), SEND]
        for i, stamp_at in enumerate(slots):
            self.now = stamp_at
            if i == 4:
                self.db.inbound(self.umo, self.now-600)
                self.assertEqual(self.db.get_contact(self.umo)['unanswered'], 0)
            row, = self.db.due()
            await asyncio.gather(self.svc.deliver(row), self.svc.deliver(row))
            self.assertEqual(self.db.get_contact(self.umo)['unanswered'], [1,2,3,3,1][i])
            self.assertEqual(self.svc.call_model.await_count, [1,3,5,5,6][i])
        rows = self.db.list_plan(self.umo, self.day)
        self.assertEqual([r['reason'] for r in rows], ['platform_message_id','regenerated_confirmed',
                          'regenerated_confirmed','unanswered_limit','platform_message_id'])
        self.assertEqual(rows[3]['status'], 'SKIPPED_RULE')
        self.assertEqual(self.send.await_count, 4)
        for i in (2,4):
            prompt = json.loads(self.svc.call_model.await_args_list[i].args[0])
            self.assertEqual(prompt['reply_policy'], {'mode':'pause','limit':3,'allowed':True})
            self.assertEqual(prompt['timing']['confirmed_unanswered'], i//2)
            self.assertEqual(prompt['review']['mode'], 'independent_share')

    async def test_silence_codes_rewrite_once_without_forcing_a_send(self):
        for reason in ('unreplied_recent_proactive_message','awaiting_user_reply','do_not_disturb_unanswered',
                       'do_not_disturb_unreplied','unanswered_limit','last_proactive_message_unanswered'):
            with self.subTest(reason=reason):
                self.svc.call_model.reset_mock()
                self.svc.call_model.side_effect = [skip(reason), skip('awaiting_reply')]
                self.plan()
                await self.svc.deliver(self.db.due()[0])
                latest = self.db.audits(umo=self.umo)[0]
                self.assertEqual((latest['status'],latest['reason']), ('SKIPPED_MODEL','model_no_new_topic'))
                self.assertEqual(self.svc.call_model.await_count, 2)
        self.send.assert_not_awaited()
        self.assertEqual(self.db.daily_usage(self.umo, self.day), 0)

    async def test_regeneration_must_not_chase_a_reply(self):
        self.svc.call_model.side_effect = [skip('awaiting_user_reply'),json.dumps({'decision':'send','text':'你怎么还不回复我？'})]
        await self.svc.deliver(self.plan())
        self.assertEqual(self.row()['reason'],'model_no_new_topic')
        self.send.assert_not_awaited()

    async def test_quiet_request_or_busy_prevents_unanswered_override(self):
        for message in ('请别打扰我，我在开会','我正在忙','请不要再联系我了'):
            self.svc.history.return_value = [{'role':'user','content':message}]
            self.svc.call_model.side_effect = [skip('do_not_disturb_unanswered'), SEND]
            self.plan(age=600)
            await self.svc.deliver(self.db.due()[0])
            self.assertIn(self.db.audits(umo=self.umo)[0]['reason'], ('quiet_request','user_busy'))
        self.svc.call_model.assert_not_awaited()
        self.send.assert_not_awaited()
        self.assertFalse(service._explicit_quiet('不是不让你联系我'))
        self.assertFalse(service._unanswered_only('user_busy_and_unanswered'))

    async def test_private_event_quiet_then_user_returns(self):
        from types import SimpleNamespace
        event = SimpleNamespace(unified_msg_origin=self.umo, get_sender_id=lambda:'demo', get_self_id=lambda:'bot',
                                get_platform_name=lambda:'test', message_str='请勿打扰')
        self.addAsyncCleanup(self.svc.stop)
        await self.svc.inbound(event)
        self.assertEqual(self.db.get_contact(self.umo)['paused'], 1)
        event.message_str = '可以聊了'
        await self.svc.inbound(event)
        self.assertEqual(self.db.get_contact(self.umo)['paused'], 0)

    async def test_restart_new_day_and_replan_reset_custom_limit(self):
        self.svc.config['unanswered_limit'] = 1
        await self.svc.deliver(self.plan())
        self.db.save_plan(self.umo,self.day,[])
        self.assertEqual(MissStorage(self.path).get_contact(self.umo)['unanswered'],1)
        self.now += 86400
        self.db = self.svc.storage = MissStorage(self.path)
        self.db.recover()
        self.day = '2026-12-22'
        self.db.save_plan(self.umo, self.day, [])
        self.db.save_plan(self.umo, self.day, [dict(planned_at=self.now, topic='新书')])
        self.assertEqual(self.db.get_contact(self.umo)['unanswered'],0)
        await self.svc.deliver(self.row())
        self.assertEqual(self.row()['status'], 'SENT_CONFIRMED')
        self.assertEqual(self.db.get_contact(self.umo)['unanswered'],1)
        self.assertEqual(self.send.await_count,2)

    async def test_non_pausing_policies_respect_cooldown(self):
        from astrbot_plugin_miss.core.schedule import contact_pause, pause_reason
        c = {'unanswered': 3, 'last_sent': self.now-1300, 'last_inbound':0}
        for mode in ('逐步降低联系频率','不因未回复暂停'):
            config={'unanswered_policy':mode, 'min_interval_minutes':20}
            self.assertEqual(contact_pause(c, config), '')
            self.assertEqual(pause_reason(c,config,self.now), 'min_interval' if mode.startswith('逐步') else '')
        self.svc.config.update(unanswered_policy='off',unanswered_limit=1)
        row=self.plan()
        with self.db.conn(True) as db:
            db.execute('UPDATE contacts SET unanswered=3')
        self.svc.call_model.side_effect = [skip('unanswered_limit'), SEND]
        await self.svc.deliver(row)
        self.assertEqual(self.db.get_contact(self.umo)['unanswered'], 4)

    async def test_unknown_after_rewrite_and_concurrent_delivery(self):
        self.svc.call_model.side_effect = [skip('unreplied_recent_proactive_message'), SEND]
        self.send.return_value = None
        row = self.plan()
        await asyncio.gather(self.svc.deliver(row),self.svc.deliver(row))
        self.assertEqual(self.row()['status'], 'DELIVERY_UNKNOWN')
        self.assertEqual(self.db.get_contact(self.umo)['unanswered'], 0)
        self.assertEqual(self.db.daily_usage(self.umo,self.day),1)
        self.send.assert_awaited_once()
        self.svc._write_history.assert_not_awaited()

    async def test_reply_during_platform_send_wins(self):
        async def receipt(*args):
            self.db.inbound(self.umo)
            return {'message_id':'ok'}
        self.send.side_effect=receipt
        await self.svc.deliver(self.plan())
        self.assertEqual(self.row()['status'],'SENT_CONFIRMED')
        self.assertEqual(self.db.get_contact(self.umo)['unanswered'],0)

    async def test_dashboard_contact_isolation_and_pauses(self):
        from types import SimpleNamespace
        from urllib.parse import urlencode
        from starlette.requests import Request
        from astrbot.dashboard.api.plugins import _call_plugin_extension
        import astrbot_plugin_miss.main as plugin

        routes = []
        context = SimpleNamespace(registered_web_apis=routes,
                                  register_web_api=lambda *args: routes.append(args))
        app = SimpleNamespace(state=SimpleNamespace(core_lifecycle=SimpleNamespace(star_context=context)))
        with patch.object(plugin, 'get_astrbot_plugin_data_path', return_value=str(self.path.parent)):
            star = plugin.MissStar(context, {'enabled': False, 'auto_send':False})
        await star.initialize()
        self.addAsyncCleanup(star.terminate)
        self.assertEqual(len(routes), 11)
        a, b = self.umo, 'test:FriendMessage:12345678'
        for umo, name in ((a,'小雨'),(b,'')):
            star.storage.ensure_contact(umo, display_name=name, in_whitelist=True)
        with star.storage.conn(True) as db:
            db.execute('UPDATE contacts SET unanswered=3 WHERE umo=?', (a,))
        star.storage.audit(a, 'delivery', 'SKIPPED_RULE', 'unanswered_limit', 'private_ref')
        star.storage.audit(b, 'delivery', 'SKIPPED_MODEL', 'model_no_new_topic')

        async def get(path, umo='', user='admin', expected=200, scoped=False):
            params = {'umo': umo} if umo else {}
            if scoped: params['scoped'] = '1'
            query = urlencode(params)
            request = Request({'type':'http', 'method':'GET', 'app':app, 'path':'/'+path,
                               'query_string':query.encode(), 'headers':[]})
            response = await _call_plugin_extension('astrbot_plugin_miss/'+path, request, user)
            self.assertEqual(response.status_code, expected)
            for secret in (a,b,'private_ref'):
                self.assertNotIn(secret.encode(),response.body)
            return json.loads(response.body)

        for path in ('status','audits','plan'):
            await get(path, a, user='', expected=403)
            await get(path, 'test:FriendMessage:missing', expected=400)
        first = await get('status',a)
        self.assertEqual(first['selected_umo'], star.storage.safe_hash(a))
        self.assertEqual(first['weather_city'], '广州')
        star.config['weather_city'] = ' 杭州 '
        star.service.weather_reasons.update({a:'weather_ok', b:'weather_timeout'})
        self.assertEqual((await get('status',b))['weather_status'],'weather_timeout')
        self.assertEqual((await get('status',a))['weather_city'],'杭州')
        star.config['weather_city'] = ' '
        self.assertEqual((await get('status',a))['weather_status'],'weather_not_configured')
        self.assertEqual((await get('plan',b))['weather_degradation'],'weather_not_configured')
        scoped = await get('audits',a,scoped=True)
        self.assertEqual(scoped['contact_key'],first['selected_umo'])
        self.assertEqual(scoped['rows'],await get('audits',a))
        self.assertEqual((await get('audits',scoped=True))['contact_key'],'all')
        self.assertEqual(first['paused_contacts'],1)
        self.assertEqual(first['selected_contact']['pause_reason'],'unanswered_limit')
        self.assertEqual(first['selected_contact']['unanswered_limit'],3)
        self.assertEqual((await get('status',b))['selected_contact']['unanswered'],0)
        self.assertEqual([r['reason'] for r in await get('audits',a)], ['unanswered_limit'])
        self.assertEqual([r['reason'] for r in await get('audits',b)], ['model_no_new_topic'])
        self.assertEqual([r['contact_label'] for r in await get('audits')], ['…5678','小雨'])
        star.config.update(enabled=True,daily_plan_time='11:05')
        self.assertEqual((await get('plan',a))['plan_state'],'UNANSWERED_LIMIT')
        plan=await get('plan',b)
        self.assertEqual((plan['plan_state'],plan['daily_plan_time']),('WAITING_START','11:05'))
        star.config['daily_plan_time']='08:00'
        star.storage.schedule_retry(b,self.day,self.now+300,self.now+300,'model_timeout')
        self.assertEqual((await get('status',b))['contacts_waiting_retry'],0)
        star.storage.schedule_retry(b,self.day,self.now+300,self.now+600,'model_timeout')
        self.assertEqual((await get('status',b))['contacts_waiting_retry'],1)
        star.storage.save_plan(b,self.day,[dict(planned_at=self.now-i*600,topic=s) for i,s in enumerate(['SENDING','DELIVERY_UNKNOWN','SENT_CONFIRMED'])])
        with star.storage.conn(True) as db:
            db.execute('UPDATE opportunities SET status=topic WHERE umo=?',(b,))
        stats=await get('status',b)
        self.assertEqual([stats[k] for k in ('today_confirmed','today_unknown','today_sending','contacts_waiting_retry')],[1,1,1,0])
        contact=(await get('plan',b))['contact']
        self.assertEqual([contact[k] for k in ('daily_confirmed','daily_unknown','daily_sending')],[1,1,1])
        star.storage.set_contact_options(b,enabled=False)
        self.assertEqual((await get('plan',b))['contact']['pause_reason'],'admin_paused')
        star.storage.inbound(a,quiet=True)
        self.assertEqual((await get('status',a))['selected_contact']['pause_reason'],'quiet_request')
        star.storage.inbound(a)
        self.assertFalse((await get('plan',a))['contact']['paused'])

        star._private_session_options=AsyncMock(return_value=[{'umo':a,'title':'小雨'},{'umo':b,'title':'阿禾'}])
        async def add(umo,frequency,expected=200):
            async def receive():
                return {'type':'http.request','body':json.dumps({'umo':umo,'frequency':frequency,'display_name':'新称呼'}).encode()}
            request=Request({'type':'http','method':'POST','app':app,'path':'/contacts/add',
                             'query_string':b'','headers':[(b'content-type',b'application/json')]},receive)
            response=await _call_plugin_extension('astrbot_plugin_miss/contacts/add',request,'admin')
            self.assertEqual(response.status_code,expected)
        star.storage.save_plan(a,self.day,[{'planned_at':self.now+1800,'topic':'画画'}])
        await add(a,star.storage.get_contact(a)['frequency'])
        self.assertEqual(star.storage.list_plan(a,self.day)[0]['status'],'PENDING')
        await add(a,'多聊')
        self.assertEqual(star.storage.list_plan(a,self.day)[0]['reason'],'contact_options_changed')
        star.storage.set_contact_options(b,in_whitelist=False)
        await add(b,'无效',400)
        self.assertFalse(star.storage.get_contact(b)['in_whitelist'])

    async def test_confirmed_timestamp_excludes_unknown_after_restart(self):
        await self.svc.deliver(self.plan())
        confirmed = self.now
        self.now += 86400
        self.day = '2026-12-22'
        self.db.save_plan(self.umo, self.day, [{'planned_at':self.now-1,'expires_at':self.now+900,'topic':'海边'}])
        self.send.return_value = None
        await self.svc.deliver(self.row())
        self.assertEqual(self.row()['status'], 'DELIVERY_UNKNOWN')
        db = MissStorage(self.path)
        db.recover()
        self.assertEqual(db.last_confirmed_at(self.umo),confirmed)
        self.assertEqual(db.get_contact(self.umo)['unanswered'],0)
        self.assertEqual(db.get_contact(self.umo)['last_sent'],self.now)
        other='other:FriendMessage:demo'
        db.ensure_contact(other,in_whitelist=True)
        self.assertIsNone(db.last_confirmed_at(other))
        db.inbound(other)
        self.assertEqual(db.get_contact(self.umo)['unanswered'],0)
        db.inbound(self.umo)
        self.assertEqual(db.get_contact(self.umo)['unanswered'],0)
        self.assertEqual(db.last_confirmed_at(self.umo),confirmed)

    async def test_host_lifecycle_recovers_once_and_drains_scheduler(self):
        from types import SimpleNamespace
        import astrbot_plugin_miss.main as plugin
        context=SimpleNamespace(register_web_api=lambda *args:None)
        with patch.object(plugin,'get_astrbot_plugin_data_path',return_value=str(self.path.parent)):
            star=plugin.MissStar(context,{'enabled':True,'auto_send':False})
        star.storage.ensure_contact(self.umo,in_whitelist=True)
        star.storage.save_plan(self.umo,self.day,[{'planned_at':self.now-10,'topic':'画画'}])
        with star.storage.conn(True) as db:
            db.execute("UPDATE opportunities SET status='SENDING'")
        with patch.object(star.storage,'recover',wraps=star.storage.recover) as recovery, patch.object(star.service,'dispatch'):
            await star.initialize()
            try:
                await asyncio.sleep(0)
                recovery.assert_called_once_with()
                self.assertEqual(star.storage.list_plan(self.umo,self.day)[0]['status'],'DELIVERY_UNKNOWN')
                self.assertTrue(star.service.running)
            finally:
                await star.terminate()
        self.assertTrue(star.task.done())
        self.assertFalse(star.service._active_tasks)
        self.send.assert_not_awaited()

    async def test_host_history_signatures_and_delivery_identity(self):
        from types import SimpleNamespace as NS
        from unittest.mock import create_autospec
        from astrbot.core.conversation_mgr import ConversationManager
        from astrbot.core.agent.conversation_events import ConversationEventWriter
        manager=create_autospec(ConversationManager,instance=True)
        writer=create_autospec(ConversationEventWriter,instance=True)
        manager.create_event_writer.return_value=writer
        svc=service.CompanionService(NS(conversation_manager=manager),{},self.db)
        await svc._write_history(self.umo,'session','模拟消息','attempt')
        manager.create_event_writer.assert_awaited_once_with(conversation_id='session',unified_msg_origin=self.umo)
        writer.append_message.assert_awaited_once_with({'role':'assistant','content':'模拟消息'},event_id='miss:attempt')

    async def test_jev_preserves_future_topic_once_not_confirmed_topic(self):
        self.db.inbound(self.umo,self.now-60)
        self.db.save_plan(self.umo,self.day,[{'planned_at':self.now-300,'topic':'分享新歌'},
                                             {'planned_at':self.now+1800,'topic':'聊一本书'}])
        with self.db.conn(True) as db:
            db.execute("UPDATE opportunities SET status='SENT_CONFIRMED' WHERE planned_at<?",(self.now,))
        self.svc.jev.judge=AsyncMock(return_value=.8)
        self.svc.call_model.return_value=json.dumps({'opportunities':[{'index':0,'topic':'分享新歌'},
                                                                      {'index':1,'topic':'聊一本书'}]})
        await self.svc._evaluate_after_quiet_locked(self.umo,1,'bot')
        prompt=json.loads(self.svc.call_model.await_args_list[0].args[0])
        self.assertEqual(prompt['protected_topics'],['分享新歌'])
        self.assertEqual(self.db.plan_revision(self.umo,self.day),2)
        self.assertEqual([(r['topic'],r['status']) for r in self.db.list_plan(self.umo,self.day)],
                         [('分享新歌','SENT_CONFIRMED'),('聊一本书','PENDING')])

    async def test_preview_command_names_and_memory_schema(self):
        import astrbot_plugin_miss.main as plugin
        from astrbot.core.star.register.star_handler import get_handler_full_name, star_handlers_registry, CommandFilter
        md=star_handlers_registry.get_handler_by_full_name(get_handler_full_name(plugin.MissStar.preview_command))
        command=next(f for f in md.event_filters if isinstance(f,CommandFilter))
        self.assertEqual(command.command_name,'我想你了计划预览')
        self.assertIn('我想您了计划预览',command.alias)
        schema=json.loads((Path(plugin.__file__).parent/'_conf_schema.json').read_text('utf8'))
        self.assertEqual(plugin.flatten_config(schema)['livingmemory_grants'],'')
        self.assertIn('LivingMemory记忆授权（暂不支持，默认使用：我会牢牢记得你）。',str(schema))
        self.assertEqual(plugin.flatten_config({'livingmemory_grants':{self.umo:'test'}})['livingmemory_grants'][self.umo],'test')

    async def test_admin_edit_during_send_does_not_count_as_reply(self):
        async def receipt(*args):
            self.db.cancel_pending_for_contact(self.umo, 'contact_options_changed')
            return {'message_id':'confirmed'}
        self.send.side_effect = receipt
        await self.svc.deliver(self.plan())
        self.assertEqual(self.db.get_contact(self.umo)['unanswered'], 1)

    async def test_paused_contact_reply_resets_counter_not_admin_pause(self):
        from types import SimpleNamespace
        await self.svc.deliver(self.plan())
        self.db.set_contact_options(self.umo, enabled=False)
        event=SimpleNamespace(unified_msg_origin=self.umo, get_sender_id=lambda:'demo',get_self_id=lambda:'bot',
                              get_platform_name=lambda:'test',message_str='回来了')
        await self.svc.inbound(event)
        contact=self.db.get_contact(self.umo)
        self.assertEqual((contact['unanswered'],contact['enabled']), (0,0))
        self.assertFalse(self.svc._tasks)

    async def test_daily_generation_after_midnight(self):
        await self.svc.deliver(self.plan())
        with self.db.conn(True) as db:
            db.execute('UPDATE contacts SET unanswered=3')
        def state():
            return self.svc.visible_plan_state(self.db.get_contact(self.umo), self.svc.local_now(self.umo), [], None)
        self.now = datetime(2026,12,22,0,0,tzinfo=self.zone).timestamp()
        self.db.roll_days()
        self.assertEqual(self.db.get_contact(self.umo)['unanswered'],0)
        self.assertEqual(state(),'WAITING_START')
        await self.svc.ensure_daily_plan(self.umo)
        self.svc.call_model.assert_awaited_once()
        self.now += 7*3600+1800
        async def empty(*args,**kwargs):
            self.assertEqual(state(),'GENERATING')
            await asyncio.sleep(0)
            return '{"opportunities":[],"summary":"休息"}'
        self.svc.call_model.side_effect=empty
        await asyncio.gather(*(self.svc.ensure_daily_plan(self.umo) for _ in range(3)))
        self.assertEqual(state(),'SAVED_EMPTY')
        calls=self.svc.call_model.await_count
        await self.svc.ensure_daily_plan(self.umo)
        self.assertEqual(self.svc.call_model.await_count,calls)
        self.send.assert_awaited_once()

    async def test_timezones_roll_independently_and_offline(self):
        other='test:FriendMessage:west'
        self.db.ensure_contact(other,timezone='America/New_York',in_whitelist=True)
        self.now=datetime(2026,12,21,23,59,tzinfo=self.zone).timestamp()
        self.db.roll_days()
        with self.db.conn(True) as db:
            db.execute('UPDATE contacts SET unanswered=3')
        self.now+=60
        self.db.roll_days()
        self.assertEqual(self.db.get_contact(self.umo)['unanswered'],0)
        self.assertEqual(self.db.get_contact(other)['unanswered'],3)
        self.now+=86400*4
        restarted=MissStorage(self.path)
        restarted.roll_days()
        self.assertEqual(restarted.get_contact(other)['unanswered'],0)
        self.assertEqual(restarted.get_contact(other)['unanswered_date'],'2026-12-25')

    async def test_timezone_edit_rebuckets_confirmation_even_in_flight(self):
        async def change_zone(*args):
            self.db.set_contact_options(self.umo,timezone='America/Los_Angeles')
            return {'message_id':'changed'}
        self.send.side_effect=change_zone
        await self.svc.deliver(self.plan())
        c=self.db.get_contact(self.umo)
        self.assertEqual((c['unanswered_date'],c['unanswered']),('2026-12-20',1))
        for zone in ['Asia/Shanghai','America/Los_Angeles']:
            self.db.set_contact_options(self.umo,timezone=zone)
            self.db.roll_days()
            self.assertEqual(self.db.get_contact(self.umo)['unanswered'],1)

    async def test_late_confirmation_does_not_count_tomorrow(self):
        self.now=datetime(2026,12,21,23,59,tzinfo=self.zone).timestamp()
        async def late(*args):
            self.now+=90
            return {'message_id':'late'}
        self.send.side_effect=late
        await self.svc.deliver(self.plan())
        self.assertEqual(self.row()['status'],'SENT_CONFIRMED')
        c=self.db.get_contact(self.umo)
        self.assertEqual((c['unanswered'],c['unanswered_date'],c['last_sent']),(0,'2026-12-22',self.now))

    async def test_midnight_preserves_quiet_and_admin_pause(self):
        other='test:FriendMessage:quiet'
        self.db.ensure_contact(other,in_whitelist=True)
        self.db.inbound(other,quiet=True)
        self.db.set_contact_options(self.umo,enabled=False)
        self.now+=86400
        self.db.roll_days()
        for umo,reason in ((self.umo,'ADMIN_PAUSED'),(other,'QUIET_REQUEST')):
            self.assertEqual(self.svc.visible_plan_state(self.db.get_contact(umo),self.svc.local_now(umo),[],None),reason)
            await self.svc.ensure_daily_plan(umo)
        self.svc.call_model.assert_not_awaited()

    async def test_upgrade_rebuilds_only_confirmations_after_reply(self):
        await self.svc.deliver(self.plan())
        self.now+=3600
        self.db.inbound(self.umo)
        self.now+=3600
        self.db.save_plan(self.umo,self.day,[dict(planned_at=self.now-1,expires_at=self.now+300,topic='新书')])
        await self.svc.deliver(self.db.list_plan(self.umo,self.day)[-1])
        with self.db.conn(True) as db:
            db.execute('UPDATE contacts SET unanswered=9')
            db.execute('ALTER TABLE contacts DROP COLUMN unanswered_date')
        for _ in range(2):
            migrated=MissStorage(self.path)
            migrated.roll_days()
            self.assertEqual(migrated.get_contact(self.umo)['unanswered'],1)

    async def test_silence_after_timeout_uses_only_remaining_budget(self):
        self.svc.call_model.side_effect=[TimeoutError(),skip('unreplied_recent_proactive_message'),SEND]
        await self.svc.deliver(self.plan())
        self.now+=30
        await self.svc.deliver(self.db.due()[0])
        self.assertEqual(self.row()['reason'],'regenerated_confirmed')
        self.assertEqual(self.svc.call_model.await_count,3)
        self.send.assert_awaited_once()

    async def test_model_cannot_impersonate_cancellation(self):
        self.svc.call_model.return_value=skip('user_interrupted')
        await self.svc.deliver(self.plan())
        self.assertEqual(self.row()['status'],'SKIPPED_MODEL')
        self.send.assert_not_awaited()
