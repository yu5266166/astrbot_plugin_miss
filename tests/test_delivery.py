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
