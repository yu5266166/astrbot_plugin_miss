import tempfile, unittest
from unittest.mock import patch
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from astrbot_plugin_miss.core.schedule import build_opportunities,daily_limit,in_period,pause_reason,normalize_unanswered_policy
from astrbot_plugin_miss.core.storage import MissStorage, PlanRevisionConflict
from astrbot_plugin_miss.core.jev import JevError, normalize_endpoint
from astrbot_plugin_miss.core.service import CompanionService
import astrbot_plugin_miss.core.service as service_module
class OfflineWeather:
 async def get(self, city): return '', 'weather_mocked'
service_module.OpenMeteo=OfflineWeather
import asyncio, json, time

class CoreTest(unittest.TestCase):
 def test_frequency_and_spread(self):
  self.assertEqual([daily_limit(x) for x in ('少聊','均衡','多聊','超多聊')],[4,7,12,30])
  values=build_opportunities(date(2026,12,16),ZoneInfo('Asia/Shanghai'),['07:30-10:00','10:00-17:00','17:00-22:00'],7)
  self.assertEqual(len(values),7); self.assertEqual(values,sorted(values))
 def test_quiet_cross_midnight(self):
  from datetime import datetime
  z=ZoneInfo('Asia/Shanghai')
  self.assertTrue(in_period(datetime(2026,12,16,23,tzinfo=z),'22:00-07:30'))
  self.assertFalse(in_period(datetime(2026,12,16,12,tzinfo=z),'22:00-07:30'))
 def test_jev_endpoint_validation(self):
  self.assertEqual(normalize_endpoint('https://jev.example/v1'),'https://jev.example/v1/systemone')
  with self.assertRaises(JevError): normalize_endpoint('http://jev.example')
 def test_preview_uses_model_and_does_not_persist(self):
  class Ctx:
   async def llm_generate(self, **kwargs):
    return type('R',(),{'completion_text':json.dumps({'summary':'轻松聊聊','opportunities':[{'index':0,'topic':'最近聊过的书','rationale':'近期对话提及','draft':'最近那本书读到哪里了？'}]},ensure_ascii=False)})()
  with tempfile.TemporaryDirectory() as d:
   store=MissStorage(Path(d)/'t.db'); store.ensure_contact('test:FriendMessage:1')
   svc=CompanionService(Ctx(),{'private_whitelist_umos':['test:FriendMessage:1'],'main_brain_provider_id':'mock','default_frequency':'balanced'},store)
   local=datetime.now(ZoneInfo('Asia/Shanghai')).replace(hour=12,minute=0,second=0,microsecond=0)
   svc.local_now=lambda _umo:local
   with patch.object(service_module.time,'time',return_value=local.timestamp()):
    result=asyncio.run(svc.preview('test:FriendMessage:1'))
   self.assertEqual(result['status'],'PREVIEW'); self.assertEqual(len(result['items']),1)
   self.assertEqual(store.list_plan('test:FriendMessage:1',svc.local_now('test:FriendMessage:1').date().isoformat()),[])
 def test_user_message_preserves_future_plan_and_claim_is_atomic(self):
  with tempfile.TemporaryDirectory() as d:
   s=MissStorage(Path(d)/'t.db'); s.ensure_contact('u',in_whitelist=True); s.save_plan('u','2026-12-16',[{'planned_at':100,'expires_at':200}],now=1)
   row=s.list_plan('u','2026-12-16')[0]
   s.inbound('u',50)
   self.assertEqual(s.list_plan('u','2026-12-16')[0]['status'],'PENDING')
   self.assertIsNone(s.claim(row['opportunity_id'],now=60))
 def test_delivery_gate_enforces_limit_once(self):
  with tempfile.TemporaryDirectory() as d:
   s=MissStorage(Path(d)/'t.db'); s.ensure_contact('x:FriendMessage:u',in_whitelist=True); s.save_plan('x:FriendMessage:u','2026-12-16',[{'planned_at':100,'expires_at':200}],now=1)
   row=s.list_plan('x:FriendMessage:u','2026-12-16')[0]; s.claim(row['opportunity_id'],now=100)
   first,reason=s.reserve_delivery(row['opportunity_id'],'x:FriendMessage:u',0,300,1,0,100)
   second,reason2=s.reserve_delivery(row['opportunity_id'],'x:FriendMessage:u',0,300,1,0,100)
   self.assertIsNotNone(first); self.assertIsNone(second); self.assertEqual(reason2,'candidate_not_pending')
 def test_jev_high_score_revises_plan_once(self):
  fixed_now=datetime.now(ZoneInfo('Asia/Shanghai')).replace(hour=12,minute=0,second=0,microsecond=0)
  class Ctx:
   def __init__(self): self.calls=0
   async def llm_generate(self, **kwargs):
    self.calls+=1
    from datetime import timedelta
    when=(fixed_now+timedelta(hours=3)).isoformat()
    return type('R',(),{'completion_text':json.dumps({'summary':'调整后','opportunities':[{'planned_at':when,'expires_minutes':40,'topic':'更新的话题','rationale':'新消息提供依据','draft':'想听你说说后续。'}]},ensure_ascii=False)})()
  class Judge:
   calls=0
   async def judge(self,*args): self.calls+=1; return .8
  with tempfile.TemporaryDirectory() as d:
   umo='test:FriendMessage:2'; store=MissStorage(Path(d)/'t.db'); store.ensure_contact(umo); store.inbound(umo,fixed_now.timestamp()-90,'2','bot','test')
   now=fixed_now
   store.save_plan(umo,now.date().isoformat(),[{'planned_at':now.timestamp()+3600,'expires_at':now.timestamp()+5400,'topic':'old'}],now=now.timestamp()-100)
   ctx=Ctx(); svc=CompanionService(ctx,{'private_whitelist_umos':[umo],'main_brain_provider_id':'mock','jev_enabled':True,'jev_threshold':.3,'jev_min_interval_minutes':0},store); judge=Judge(); svc.jev=judge
   svc.local_now=lambda _umo:fixed_now
   with patch.object(service_module,'build_opportunities',side_effect=lambda day,zone,windows,count,quiet,gap,after:[datetime.fromtimestamp(after+3600+i*1800,zone) for i in range(count)]):
    with patch.object(service_module.time,'time',return_value=fixed_now.timestamp()):
     asyncio.run(svc._evaluate_after_quiet(umo,1,'bot'))
   self.assertEqual(judge.calls,1)
   rows=store.list_plan(umo,now.date().isoformat())
   self.assertEqual(len(rows),1)
   self.assertEqual(sum(x['topic']=='更新的话题' for x in rows),1)
   self.assertEqual(ctx.calls,2)
   self.assertTrue(any(a['stage']=='adjustment' and a['reason']=='plan_revised' and 'underfilled' in a['ref'] for a in store.audits()))
 def test_jev_threshold_and_adjustment_outcomes_are_distinct(self):
  class Judge:
   async def judge(self,*args): return .2
  with tempfile.TemporaryDirectory() as d:
   umo='qq:FriendMessage:jev-low'; store=MissStorage(Path(d)/'jev-low.db')
   store.ensure_contact(umo,in_whitelist=True); store.inbound(umo,time.time()-60,'u','b','qq')
   svc=CompanionService(object(),{'enabled':True,'private_whitelist_umos':[umo],'jev_enabled':True,'jev_threshold':.35,'jev_min_interval_seconds':0},store)
   svc.jev=Judge()
   async def history(*args): return [{'role':'user','content':'hello'}]
   svc.history=history
   asyncio.run(svc._evaluate_after_quiet(umo,1,'b'))
   rows=store.audits(10,umo)
   self.assertTrue(any(r['stage']=='jev' and r['status']=='SCORED' and r['ref']=='threshold_not_met' for r in rows))
   self.assertTrue(any(r['stage']=='adjustment' and r['reason']=='jev_below_threshold' for r in rows))
   self.assertFalse(any(r['stage']=='adjustment' and r['status']=='FAILED' for r in rows))

 def test_scheduler_limits_parallel_contacts_and_isolates_one_failure(self):
  async def run():
   with tempfile.TemporaryDirectory() as d:
    store=MissStorage(Path(d)/'scheduler.db')
    contacts=[f'qq:FriendMessage:{i}' for i in range(5)]
    for umo in contacts: store.ensure_contact(umo,in_whitelist=True)
    service=CompanionService(object(),{'scheduler_concurrency':2},store)
    active=0; peak=0; completed=[]
    async def fake_plan(umo,**kwargs):
     nonlocal active,peak
     async with service.work_slot(umo):
      active+=1; peak=max(peak,active)
      try:
       await asyncio.sleep(.02)
       if umo.endswith(':0'): raise RuntimeError('isolated')
       completed.append(umo)
      finally: active-=1
    service.ensure_daily_plan=fake_plan
    service.dispatch()
    await asyncio.gather(*list(service._active_tasks),return_exceptions=True)
    self.assertLessEqual(peak,2); self.assertGreater(peak,1)
    self.assertEqual(len(completed),4)
    self.assertFalse(service._active_tasks)
  asyncio.run(run())

 def test_model_diagnostics_are_isolated_by_contact_and_task(self):
  class Ctx:
   async def get_current_chat_provider_id(self,umo): return 'provider-'+umo.rsplit(':',1)[-1]
   async def llm_generate(self,chat_provider_id,**kwargs):
    await asyncio.sleep(.01)
    return type('Result',(),{'completion_text':chat_provider_id})()
  async def run():
   with tempfile.TemporaryDirectory() as d:
    svc=CompanionService(Ctx(),{},MissStorage(Path(d)/'diag.db'))
    await asyncio.gather(svc.call_model('x','qq:FriendMessage:a','plan'),svc.call_model('x','qq:FriendMessage:b','adjustment'))
    a=svc.public_model_diagnostics('qq:FriendMessage:a','plan')
    b=svc.public_model_diagnostics('qq:FriendMessage:b','adjustment')
    self.assertEqual((a['response_chars'],a['purpose']),(10,'plan'))
    self.assertEqual((b['response_chars'],b['purpose']),(10,'adjustment'))
    await svc.call_model('x','qq:FriendMessage:a','delivery')
    self.assertEqual(svc.last_model_diagnostics['purpose'],'delivery')
  asyncio.run(run())

 def test_unknown_delivery_no_retry_and_no_history(self):
  import astrbot_plugin_miss.core.service as module
  class Ctx:
   async def llm_generate(self,**kwargs): return type('R',(),{'completion_text':json.dumps({'decision':'send','reason_code':'new_topic','text':'今天发现一个不错的小点子。'})})()
  async def uncertain(*args): return True
  old=module.send_text; module.send_text=uncertain
  try:
   with tempfile.TemporaryDirectory() as d:
    umo='test:FriendMessage:3'; store=MissStorage(Path(d)/'t.db'); store.ensure_contact(umo); store.inbound(umo,time.time()-600,'3','bot','test')
    day=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    store.save_plan(umo,day,[{'planned_at':time.time()-2,'expires_at':time.time()+60,'topic':'轻松话题'}]); row=store.list_plan(umo,day)[0]
    svc=CompanionService(Ctx(),{'auto_send':True,'private_whitelist_umos':[umo],'main_brain_provider_id':'mock','quiet_period':'00:00-00:00'},store)
    asyncio.run(svc.deliver(row)); self.assertEqual(store.list_plan(umo,day)[0]['status'],'DELIVERY_UNKNOWN')
    store.recover(); self.assertEqual(store.due(),[])
  finally: module.send_text=old
 def test_expiry_and_unknown_recovery(self):
  with tempfile.TemporaryDirectory() as d:
   s=MissStorage(Path(d)/'t.db'); s.save_plan('umo','2026-12-16',[{'planned_at':1,'expires_at':20}],now=0)
   row=s.list_plan('umo','2026-12-16')[0]; self.assertEqual(s.claim(row['opportunity_id'],now=2) is not None,True)
   s.recover(now=3); self.assertEqual(s.list_plan('umo','2026-12-16')[0]['status'],'MODEL_ERROR')
   s3=MissStorage(Path(d)/'sending.db'); s3.ensure_contact('u',in_whitelist=True); s3.save_plan('u','2026-12-16',[{'planned_at':1,'expires_at':20}],now=0)
   r=s3.list_plan('u','2026-12-16')[0]; s3.claim(r['opportunity_id'],now=2); s3.reserve_delivery(r['opportunity_id'],'u',0,30,1,0,2)
   s3.recover(now=3); self.assertEqual(s3.list_plan('u','2026-12-16')[0]['status'],'DELIVERY_UNKNOWN')
   s2=MissStorage(Path(d)/'x.db'); s2.save_plan('u','2026-12-16',[{'planned_at':1,'expires_at':2}],now=0); s2.recover(now=3)
   self.assertEqual(s2.list_plan('u','2026-12-16')[0]['status'],'EXPIRED')

 def test_empty_daily_plan_is_persisted_and_migration_repeats(self):
  with tempfile.TemporaryDirectory() as d:
   path=Path(d)/'t.db'; s=MissStorage(path); s.ensure_contact('u')
   s.save_plan('u','2026-12-16',[],"今天不安排主动联系",now=1)
   self.assertTrue(s.has_plan('u','2026-12-16'))
   self.assertEqual(s.list_plan('u','2026-12-16'),[])
   MissStorage(path); MissStorage(path)
   self.assertTrue(s.has_plan('u','2026-12-16'))
 def test_only_one_concurrent_claim_wins(self):
  import concurrent.futures
  with tempfile.TemporaryDirectory() as d:
   s=MissStorage(Path(d)/'t.db'); s.save_plan('u','2026-12-16',[{'planned_at':1,'expires_at':30}],now=0)
   oid=s.list_plan('u','2026-12-16')[0]['opportunity_id']
   with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
    results=list(pool.map(lambda _: s.claim(oid,now=2),range(8)))
   self.assertEqual(sum(x is not None for x in results),1)
 def test_frequency_aliases_and_validation(self):
  from astrbot_plugin_miss.core.schedule import daily_limit
  self.assertEqual([daily_limit(x) for x in ('low','balanced','high','very_high')],[4,7,12,30])
  with tempfile.TemporaryDirectory() as d:
   s=MissStorage(Path(d)/'t.db')
   self.assertEqual(s.set_contact_options('u','high')['frequency'],'多聊')
   with self.assertRaises(ValueError): s.set_contact_options('u','invalid')

 def test_empty_malformed_and_timeout_model_outputs_are_distinct(self):
  import astrbot_plugin_miss.core.service as module
  cases=[('', 'MODEL_ERROR','model_empty_output'),('{broken','MODEL_ERROR','model_invalid_json'),(None,'RETRY_WAIT','model_timeout_retry_scheduled')]
  for output,expected_status,expected_reason in cases:
   with self.subTest(reason=expected_reason), tempfile.TemporaryDirectory() as d:
    class Ctx:
     async def llm_generate(self,**kwargs):
      if output is None: raise asyncio.TimeoutError()
      return type('R',(),{'completion_text':output})()
    umo='test:FriendMessage:bad'+expected_reason; s=MissStorage(Path(d)/'t.db'); s.ensure_contact(umo); s.inbound(umo,time.time()-600,'u','b','test')
    day=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat(); s.save_plan(umo,day,[{'planned_at':time.time()-2,'expires_at':time.time()+60,'topic':'话题'}])
    svc=CompanionService(Ctx(),{'auto_send':True,'private_whitelist_umos':[umo],'main_brain_provider_id':'mock','quiet_period':'00:00-00:00'},s)
    asyncio.run(svc.deliver(s.list_plan(umo,day)[0]))
    audit=s.audits(1)[0]
    self.assertEqual(audit['status'],expected_status); self.assertEqual(audit['reason'],expected_reason)
 def test_model_timeout_retry_schedule_survives_reopen_and_stops_after_three(self):
  with tempfile.TemporaryDirectory() as d:
   path=Path(d)/'retry.db'; s=MissStorage(path); s.save_plan('u','2026-12-17',[{'planned_at':10,'expires_at':1000,'topic':'x'}],now=1)
   row=s.list_plan('u','2026-12-17')[0]; oid=row['opportunity_id']
   self.assertIsNotNone(s.claim(oid,now=10)); first=s.retry_model_timeout(oid,now=20)
   self.assertEqual(first['next_retry_at'],50); self.assertEqual(s.due(now=49),[])
   s=MissStorage(path); self.assertEqual(len(s.due(now=50)),1)
   s.claim(oid,now=50); second=s.retry_model_timeout(oid,now=60)
   self.assertEqual(second['next_retry_at'],180); self.assertEqual(s.due(now=179),[])
   s.claim(oid,now=180); third=s.retry_model_timeout(oid,now=190)
   self.assertFalse(third['retry']); self.assertEqual(third['attempts'],3)
   final=s.list_plan('u','2026-12-17')[0]
   self.assertEqual((final['status'],final['reason']),('MODEL_ERROR','model_timeout_attempts_3'))
 def test_model_timeout_retry_cancelled_by_inbound(self):
  with tempfile.TemporaryDirectory() as d:
   s=MissStorage(Path(d)/'retry.db'); s.save_plan('u','2026-12-17',[{'planned_at':10,'expires_at':1000}],now=1)
   row=s.list_plan('u','2026-12-17')[0]; s.claim(row['opportunity_id'],now=10); s.retry_model_timeout(row['opportunity_id'],now=20)
   s.inbound('u',25)
   self.assertEqual(s.list_plan('u','2026-12-17')[0]['status'],'CANCELLED')
   self.assertEqual(s.due(now=60),[])
 def test_explicit_platform_failure_is_not_unknown(self):
  import astrbot_plugin_miss.core.service as module
  old=module.send_text
  async def failed(*args): return False
  module.send_text=failed
  try:
   class Ctx:
    async def llm_generate(self,**kwargs): return type('R',(),{'completion_text':json.dumps({'decision':'send','reason_code':'ok','text':'一句新话题。'})})()
   with tempfile.TemporaryDirectory() as d:
    umo='test:FriendMessage:failed'; s=MissStorage(Path(d)/'t.db'); s.ensure_contact(umo); s.inbound(umo,time.time()-600,'u','b','test')
    day=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat(); s.save_plan(umo,day,[{'planned_at':time.time()-2,'expires_at':time.time()+60,'topic':'话题'}])
    svc=CompanionService(Ctx(),{'auto_send':True,'private_whitelist_umos':[umo],'main_brain_provider_id':'mock','quiet_period':'00:00-00:00'},s)
    asyncio.run(svc.deliver(s.list_plan(umo,day)[0]))
    self.assertEqual(s.list_plan(umo,day)[0]['status'],'SEND_FAILED')
  finally: module.send_text=old
 def test_disabled_memory_falls_back_without_cross_scope(self):
  from astrbot_plugin_miss.core.memory import MemoryCompanionBridge
  bridge=MemoryCompanionBridge(object(),{'memory_enabled':False})
  result=asyncio.run(bridge.recall('qq:FriendMessage:1',{},'topic'))
  self.assertEqual(result,('','memory_disabled'))
  bridge=MemoryCompanionBridge(object(),{'memory_enabled':True})
  result=asyncio.run(bridge.recall('qq:GroupMessage:2',{},'topic'))
  self.assertEqual(result,('','memory_scope_denied'))

 def test_livingmemory_is_preferred_when_granted(self):
  from unittest.mock import AsyncMock
  from astrbot_plugin_miss.core.memory import MemoryCompanionBridge
  class Recall:
   async def recent(self, **kwargs):
    self.kwargs=kwargs
    return [{'text':'用户明确提过喜欢海边散步。'}]
  recall=Recall()
  class Registry:
   async def require(self,*args,**kwargs): return recall
  bridge=MemoryCompanionBridge(type('Ctx',(),{'service':Registry()})(),{
   'memory_enabled':True,'livingmemory_grants':{'qq:FriendMessage:1':'secret-grant'}})
  bridge._recall_memory_companion=AsyncMock(return_value=('fallback memory','memory_ok'))
  result=asyncio.run(bridge.recall('qq:FriendMessage:1',{},'query'))
  self.assertEqual(result,('用户明确提过喜欢海边散步。','livingmemory_ok'))
  self.assertEqual(recall.kwargs['origin'],'qq:FriendMessage:1')
  bridge._recall_memory_companion.assert_not_awaited()

 def test_livingmemory_raw_grant_and_empty_read_are_connected(self):
  from unittest.mock import AsyncMock
  from astrbot_plugin_miss.core.memory import MemoryCompanionBridge
  class Recall:
   async def recent(self, **kwargs): self.kwargs=kwargs; return []
  recall=Recall()
  class Registry:
   async def require(self,*args,**kwargs): return recall
  bridge=MemoryCompanionBridge(type('Ctx',(),{'service':Registry()})(),{
   'memory_enabled':True,'livingmemory_grants':'single-admin-grant'})
  bridge._recall_memory_companion=AsyncMock(return_value=('fallback','memory_ok'))
  result=asyncio.run(bridge.recall('qq:FriendMessage:1',{},'query'))
  self.assertEqual(result,('','livingmemory_ok'))
  self.assertEqual(recall.kwargs['grant'],'single-admin-grant')
  bridge._recall_memory_companion.assert_not_awaited()

 def test_memory_connection_reports_only_actual_recall_outcome(self):
  with tempfile.TemporaryDirectory() as d:
   service=CompanionService(object(),{'memory_enabled':True},MissStorage(Path(d)/'memory-state.db'))
   self.assertEqual(service.public_memory_connection(),{'state':'not_checked','plugin':'','reason':'not_checked','checked_at':0})
   async def recall_disabled(*args): return '', 'memory_disabled'
   service.memory.recall=recall_disabled
   asyncio.run(service.recall_memory('u',{},'q'))
   self.assertEqual(service.public_memory_connection('u')['state'],'disabled')
   async def recall_living(*args): return '', 'livingmemory_ok'
   service.memory.recall=recall_living
   asyncio.run(service.recall_memory('u',{},'q'))
   self.assertEqual(service.public_memory_connection('u'),{'state':'connected','plugin':'LivingMemory','reason':'livingmemory_ok','checked_at':unittest.mock.ANY})
   async def recall_companion(*args): return 'summary', 'memorycompanion_fallback'
   service.memory.recall=recall_companion
   asyncio.run(service.recall_memory('u',{},'q'))
   self.assertEqual(service.public_memory_connection('u'),{'state':'fallback','plugin':'我会牢牢记得你','reason':'memorycompanion_fallback','checked_at':unittest.mock.ANY})
   async def recall_failed(*args): return '', 'memory_plugin_unavailable'
   service.memory.recall=recall_failed
   asyncio.run(service.recall_memory('u',{},'q'))
   failed_state=service.public_memory_connection('u')
   self.assertEqual(failed_state,{'state':'disconnected','plugin':'','reason':'memory_plugin_unavailable','checked_at':unittest.mock.ANY})
   self.assertNotIn('grant',json.dumps(failed_state))

 def test_memory_state_is_isolated_per_contact(self):
  with tempfile.TemporaryDirectory() as d:
   store=MissStorage(Path(d)/'memory-isolation.db')
   a='qq:FriendMessage:a'; b='qq:FriendMessage:b'
   store.set_memory_state(a,'connected','LivingMemory','livingmemory_ok',123)
   store.ensure_contact(b,in_whitelist=True)
   self.assertEqual(store.get_memory_state(a)['plugin'],'LivingMemory')
   self.assertEqual(store.get_memory_state(b)['state'],'not_checked')

 def test_confirmed_delivery_finish_is_idempotent_and_only_sending(self):
  with tempfile.TemporaryDirectory() as d:
   store=MissStorage(Path(d)/'finish-idempotent.db'); umo='qq:FriendMessage:once'
   store.ensure_contact(umo,in_whitelist=True); stamp=time.time()
   day=store.get_contact(umo)['unanswered_date']
   store.save_plan(umo,day,[{'planned_at':stamp-1,'expires_at':stamp+1000}],now=stamp-2)
   row=store.list_plan(umo,day)[0]; store.claim(row['opportunity_id'],now=stamp)
   attempt,reason=store.reserve_delivery(row['opportunity_id'],umo,0,9999999999,10,0,now=stamp)
   self.assertIsNotNone(attempt,reason)
   self.assertTrue(store.finish(row['opportunity_id'],'SENT_CONFIRMED','receipt','m-1'))
   self.assertFalse(store.finish(row['opportunity_id'],'SENT_CONFIRMED','receipt','m-1'))
   self.assertEqual(store.get_contact(umo)['unanswered'],1)

 def test_livingmemory_is_not_called_without_contact_grant(self):
  from unittest.mock import AsyncMock
  from astrbot_plugin_miss.core.memory import MemoryCompanionBridge
  class Registry:
   def __init__(self): self.calls=0
   async def require(self,*args,**kwargs): self.calls+=1; raise AssertionError('must not call LivingMemory without authorization')
  registry=Registry(); bridge=MemoryCompanionBridge(type('Ctx',(),{'service':registry})(),{'memory_enabled':True})
  bridge._recall_memory_companion=AsyncMock(return_value=('默认记忆摘要','memory_ok'))
  result=asyncio.run(bridge.recall('qq:FriendMessage:1',{},'query'))
  self.assertEqual(result,('默认记忆摘要','memorycompanion_ok'))
  self.assertEqual(registry.calls,0); bridge._recall_memory_companion.assert_awaited_once()

 def test_livingmemory_failure_falls_back_to_memorycompanion(self):
  from unittest.mock import AsyncMock
  from astrbot_plugin_miss.core.memory import MemoryCompanionBridge
  class Registry:
   async def require(self,*args,**kwargs): raise RuntimeError('service offline')
  bridge=MemoryCompanionBridge(type('Ctx',(),{'service':Registry()})(),{
   'memory_enabled':True,'livingmemory_grants':'{"qq:FriendMessage:1":"grant"}'})
  bridge._recall_memory_companion=AsyncMock(return_value=('近期记忆摘要','memory_ok'))
  result=asyncio.run(bridge.recall('qq:FriendMessage:1',{},'query'))
  self.assertEqual(result,('近期记忆摘要','livingmemory_unavailable;memorycompanion_fallback'))
  bridge._recall_memory_companion.assert_awaited_once()

 def test_stale_generation_cannot_overwrite_after_user_message(self):
  with tempfile.TemporaryDirectory() as d:
   s=MissStorage(Path(d)/'t.db'); s.ensure_contact('u'); generation=s.get_contact('u')['generation']
   s.inbound('u',10,'user','bot','test')
   result=s.save_plan('u','2026-12-16',[{'planned_at':100,'expires_at':200,'topic':'stale'}],now=11,expected_generation=generation)
   self.assertIsNone(result)
   self.assertFalse(s.has_plan('u','2026-12-16'))

 def test_plan_retry_status_exhausts_at_local_deadline(self):
  with tempfile.TemporaryDirectory() as d:
   store=MissStorage(Path(d)/'retry-state.db'); umo='qq:FriendMessage:retry'; store.ensure_contact(umo,in_whitelist=True)
   zone=ZoneInfo('Asia/Shanghai'); day=date(2026,12,19)
   deadline=datetime(2026,12,19,22,0,tzinfo=zone).timestamp()
   store.schedule_retry(umo,day.isoformat(),deadline,deadline,'model_timeout')
   before=datetime(2026,12,19,21,59,tzinfo=zone)
   after=datetime(2026,12,19,22,0,tzinfo=zone)
   self.assertEqual(store.plan_state(umo,before,[],store.get_retry(umo,day.isoformat())),'RETRY_EXHAUSTED')
   self.assertEqual(store.plan_state(umo,after,[],store.get_retry(umo,day.isoformat())),'RETRY_EXHAUSTED')

 def test_persistent_plan_retry_backoff(self):
  with tempfile.TemporaryDirectory() as d:
   s=MissStorage(Path(d)/'retry.db'); s.ensure_contact('u',in_whitelist=True)
   svc=CompanionService(object(),{},s)
   local=svc.local_now('u').replace(hour=12,minute=0,second=0,microsecond=0); svc.local_now=lambda _umo:local
   day=local.date().isoformat(); deadline=datetime.combine(local.date(),datetime.strptime('22:00','%H:%M').time(),local.tzinfo).timestamp()
   expected=[300,900,1800,1800]
   with patch.object(service_module.time,'time',return_value=local.timestamp()):
    for delay in expected:
     before=time.time(); svc._schedule_plan_retry('u',day,'model_error'); row=s.get_retry('u',day)
     self.assertGreaterEqual(row['next_retry']-before,delay-2)
     self.assertLessEqual(row['next_retry']-before,delay+2)
     self.assertEqual(row['deadline'],deadline)
   s2=MissStorage(Path(d)/'retry.db'); self.assertEqual(s2.get_retry('u',day)['attempts'],4)
 def test_missed_plan_recovery_respects_window_and_persisted_retry(self):
  with tempfile.TemporaryDirectory() as d:
   umo='qq:FriendMessage:recovery'; store=MissStorage(Path(d)/'recovery.db'); store.ensure_contact(umo,in_whitelist=True)
   svc=CompanionService(object(),{'private_whitelist_umos':[umo]},store)
   zone=ZoneInfo('Asia/Shanghai'); late=datetime(2026,12,16,12,0,tzinfo=zone)
   calls=[]
   async def fake_generate(target,**kwargs): calls.append(target); return {'status':'SAVED'}
   svc.generate_plan=fake_generate
   asyncio.run(svc.ensure_daily_plan(umo,now=late.timestamp(),local=late))
   self.assertEqual(calls,[umo])
   calls.clear()
   deadline=datetime(2026,12,16,22,0,tzinfo=zone).timestamp()
   store.schedule_retry(umo,'2026-12-16',late.timestamp()+600,deadline,'model_error')
   asyncio.run(svc.ensure_daily_plan(umo,now=late.timestamp()+300,local=late))
   self.assertEqual(calls,[])
   asyncio.run(svc.ensure_daily_plan(umo,now=late.timestamp()+601,local=late))
   self.assertEqual(calls,[umo])
   calls.clear()
   after=datetime(2026,12,16,22,1,tzinfo=zone)
   asyncio.run(svc.ensure_daily_plan(umo,now=after.timestamp(),local=after))
   self.assertEqual(calls,[])

 def test_missed_plan_before_daily_time_waits(self):
  with tempfile.TemporaryDirectory() as d:
   umo='qq:FriendMessage:early'; store=MissStorage(Path(d)/'early.db'); store.ensure_contact(umo,in_whitelist=True)
   svc=CompanionService(object(),{'private_whitelist_umos':[umo]},store); calls=[]
   async def fake_generate(target,**kwargs): calls.append(target)
   svc.generate_plan=fake_generate
   early=datetime(2026,12,16,7,29,tzinfo=ZoneInfo('Asia/Shanghai'))
   asyncio.run(svc.ensure_daily_plan(umo,now=early.timestamp(),local=early))
   self.assertEqual(calls,[])

 def test_weather_provider_is_mockable_and_degrades_cleanly(self):
  from astrbot_plugin_miss.core.weather import OpenMeteo
  class Response:
   def __init__(self,status,payload): self.status=status; self.payload=payload
   async def __aenter__(self): return self
   async def __aexit__(self,*args): return False
   async def json(self): return self.payload
  class Session:
   def __init__(self,responses): self.responses=iter(responses)
   async def __aenter__(self): return self
   async def __aexit__(self,*args): return False
   def get(self,*args,**kwargs): return next(self.responses)
  import astrbot_plugin_miss.core.weather as weather_module
  success=Session([Response(200,{'results':[{'name':'广州','latitude':23.1,'longitude':113.2}]}),Response(200,{'current':{'temperature_2m':20,'apparent_temperature':19,'precipitation':0,'weather_code':0},'daily':{'temperature_2m_max':[24],'temperature_2m_min':[17],'precipitation_probability_max':[5]}})])
  with patch.object(weather_module.aiohttp,'ClientSession',return_value=success):
   value,reason=asyncio.run(OpenMeteo().get('广州'))
  self.assertEqual(reason,'weather_ok'); self.assertIn('广州',value); self.assertIn('20°C',value)
  missing=Session([Response(200,{'results':[]})])
  with patch.object(weather_module.aiohttp,'ClientSession',return_value=missing):
   value,reason=asyncio.run(OpenMeteo().get('不存在城市'))
  self.assertEqual((value,reason),('','weather_city_not_found'))

 def test_model_uses_current_session_provider(self):
  class Ctx:
   def __init__(self): self.provider=None
   async def get_current_chat_provider_id(self,umo): return 'session-provider'
   async def llm_generate(self,**kwargs):
    self.provider=kwargs['chat_provider_id']; return type('R',(),{'completion_text':'ok'})()
  with tempfile.TemporaryDirectory() as d:
   ctx=Ctx(); svc=CompanionService(ctx,{'main_brain_provider_id':'legacy-provider'},MissStorage(Path(d)/'provider.db'))
   self.assertEqual(asyncio.run(svc.call_model('prompt','qq:FriendMessage:42')),'ok')
   self.assertEqual(ctx.provider,'session-provider')

 def test_plan_json_parser_accepts_fences_and_surrounding_prose(self):
  from astrbot_plugin_miss.core.service import parse_json_object, ModelInvalidJson, ModelInvalidStructure
  payload={'summary':'ok','opportunities':[]}; raw=json.dumps(payload,ensure_ascii=False)
  self.assertEqual(parse_json_object(raw),payload)
  self.assertEqual(parse_json_object('```json\n'+raw+'\n```'),payload)
  self.assertEqual(parse_json_object('计划如下：\n'+raw+'\n以上。'),payload)
  with self.assertRaises(ModelInvalidJson): parse_json_object('{broken')
  with self.assertRaises(ModelInvalidStructure): parse_json_object('[]')

 def test_preview_repairs_invalid_json_once_without_persisting(self):
  class Ctx:
   def __init__(self): self.calls=[]
   async def get_current_chat_provider_id(self,umo): return 'session-provider'
   async def llm_generate(self,**kwargs):
    self.calls.append(kwargs)
    text='{bad json' if len(self.calls)==1 else '```json\n'+json.dumps({'summary':'可聊电影','opportunities':[{'index':0,'topic':'最近提到的电影','rationale':'来自近期聊天','draft':'你前几天提到的那部电影后来怎么样？'}]},ensure_ascii=False)+'\n```'
    return type('R',(),{'completion_text':text})()
  with tempfile.TemporaryDirectory() as d:
   umo='qq:FriendMessage:repair'; store=MissStorage(Path(d)/'repair.db'); store.ensure_contact(umo,in_whitelist=True)
   svc=CompanionService(Ctx(),{},store)
   async def history(*args): return [{'role':'user','content':'电影'}]
   async def recall(*args): return '','memory_disabled'
   svc.history=history; svc.memory.recall=recall
   from datetime import timedelta
   fixed_now=datetime.now(ZoneInfo('Asia/Shanghai')).replace(hour=12,minute=0,second=0,microsecond=0)
   slot=fixed_now+timedelta(minutes=5); svc.local_now=lambda _umo:fixed_now
   with patch.object(service_module,'build_opportunities',return_value=[slot]):
    with patch.object(service_module.time,'time',return_value=fixed_now.timestamp()):
     result=asyncio.run(svc.preview(umo))
   self.assertEqual(result['status'],'PREVIEW'); self.assertEqual(len(result['items']),1)
   self.assertEqual(result['model_diagnostics']['parse_outcome'],'repaired')
   self.assertTrue(result['model_diagnostics']['repair_attempted'])
   self.assertEqual(len(svc.context.calls),2)
   self.assertFalse(store.has_plan(umo,svc.local_now(umo).date().isoformat()))

 def test_repair_failure_is_audited_and_scheduled_with_retry(self):
  class Ctx:
   async def get_current_chat_provider_id(self,umo): return 'session-provider'
   async def llm_generate(self,**kwargs): return type('R',(),{'completion_text':'not json'})()
  with tempfile.TemporaryDirectory() as d:
   umo='qq:FriendMessage:repair-fail'; store=MissStorage(Path(d)/'repair-fail.db'); store.ensure_contact(umo,in_whitelist=True)
   svc=CompanionService(Ctx(),{},store)
   async def history(*args): return []
   async def recall(*args): return '','memory_disabled'
   svc.history=history; svc.memory.recall=recall
   from datetime import timedelta
   slot=datetime.now(ZoneInfo('Asia/Shanghai'))+timedelta(minutes=5)
   with patch.object(service_module,'build_opportunities',return_value=[slot]):
    result=asyncio.run(svc.generate_plan(umo,preview=False))
   self.assertEqual(result['status'],'MODEL_ERROR'); self.assertEqual(result['reason'],'model_invalid_json')
   self.assertTrue(result['model_diagnostics']['repair_attempted'])
   self.assertTrue(store.get_retry(umo,svc.local_now(umo).date().isoformat()))
   self.assertFalse(store.has_plan(umo,svc.local_now(umo).date().isoformat()))

 def test_provider_timeout_budget_exceeds_session_provider_timeout(self):
  class Provider: timeout=120
  class Ctx:
   async def get_current_chat_provider_id(self,umo): return 'session-provider'
   def get_provider_by_id(self,provider): return Provider()
   async def llm_generate(self,**kwargs): return type('R',(),{'completion_text':'ok'})()
  with tempfile.TemporaryDirectory() as d:
   svc=CompanionService(Ctx(),{},MissStorage(Path(d)/'provider-timeout.db')); observed=[]
   original=service_module.asyncio.wait_for
   async def capture(awaitable,timeout):
    observed.append(timeout); return await original(awaitable,timeout=timeout)
   with patch.object(service_module.asyncio,'wait_for',capture):
    self.assertEqual(asyncio.run(svc.call_model('ping','qq:FriendMessage:1')),'ok')
   self.assertEqual(observed,[135])
   self.assertEqual(svc.last_model_diagnostics['timeout_seconds'],135)

 def test_session_provider_failure_does_not_fallback_to_stale_provider(self):
  class Ctx:
   called=False
   async def get_current_chat_provider_id(self,umo): raise RuntimeError('unavailable')
   async def llm_generate(self,**kwargs): self.called=True
  with tempfile.TemporaryDirectory() as d:
   ctx=Ctx(); svc=CompanionService(ctx,{'main_brain_provider_id':'stale-global'},MissStorage(Path(d)/'provider-error.db'))
   from astrbot_plugin_miss.core.service import ModelProviderError
   with self.assertRaises(ModelProviderError): asyncio.run(svc.call_model('prompt','qq:FriendMessage:1'))
   self.assertFalse(ctx.called); self.assertEqual(svc.last_model_diagnostics['outcome'],'provider_resolution_failed')

 def test_config_flatten_handles_schema_and_runtime_sections(self):
  from astrbot_plugin_miss.main import flatten_config
  schema={'settings':{'type':'object','items':{'基础':{'type':'object','items':{'auto_send':{'type':'bool','default':True}}}}}}
  runtime={'基础':{'auto_send':False,'nested':{'jev_timeout_seconds':2}}}
  self.assertTrue(flatten_config(schema)['auto_send'])
  self.assertEqual(flatten_config(runtime),{'auto_send':False,'jev_timeout_seconds':2})
 def test_contact_whitelist_only_accepts_private_umo(self):
  with tempfile.TemporaryDirectory() as d:
   s=MissStorage(Path(d)/'contacts.db')
   s.ensure_contact('qq:FriendMessage:123',display_name='小漫',in_whitelist=True)
   s.ensure_contact('qq:GroupMessage:456',in_whitelist=True)
   self.assertEqual([x['umo'] for x in s.list_contacts()],['qq:FriendMessage:123'])
   self.assertEqual(s.get_contact('qq:FriendMessage:123')['display_name'],'小漫')
 def test_topic_deduplication_filters_exact_and_near_duplicates(self):
  from astrbot_plugin_miss.core.service import deduplicate_opportunities
  rows=[{'topic':'午间小憩关怀'},{'topic':'午间小憩关怀'},{'topic':'午间休息关心'},{'topic':'晚间分享新歌'}]
  kept=deduplicate_opportunities(rows)
  self.assertEqual([x['topic'] for x in kept],['午间小憩关怀','晚间分享新歌'])
  self.assertEqual(deduplicate_opportunities([{'topic':'早晨问候'}],['早晨问候']),[])

 def test_topic_deduplication_filters_activity_family_and_keeps_distinct_topics(self):
  from astrbot_plugin_miss.core.service import deduplicate_opportunities
  rows=[
   {'topic':'午间小憩关怀','topic_key':'midday_rest','activity_key':'rest'},
   {'topic':'午后放松一下','topic_key':'afternoon_break','activity_key':'rest'},
   {'topic':'递上一杯温水','topic_key':'warm_water','activity_key':'hydration'},
   {'topic':'提醒补水','topic_key':'water_break','activity_key':'hydration'},
   {'topic':'分享一首新歌','topic_key':'new_song','activity_key':'music'},
   {'topic':'聊聊最近读的书','topic_key':'reading','activity_key':'reading'},
  ]
  kept, dropped = deduplicate_opportunities(rows, return_stats=True)
  self.assertEqual([x['topic'] for x in kept],['午间小憩关怀','递上一杯温水','分享一首新歌','聊聊最近读的书'])
  self.assertEqual(dropped,2)

 def test_different_titles_cannot_reuse_draft_during_fill(self):
  from astrbot_plugin_miss.core.service import deduplicate_opportunities
  first={'topic':'窗台花开','activity_key':'flowers','draft':'我刚拍到一朵花，想给你看看！'}
  fill={'topic':'路边随拍','activity_key':'photo','draft':'我刚拍到一朵花 想给你看看。'}
  self.assertEqual(deduplicate_opportunities([first,fill],return_stats=True),([first],1))

 def test_persisted_scene_filters_repeats_without_merging_generic_context(self):
  from astrbot_plugin_miss.core.service import deduplicate_opportunities
  history=[{'topic':'新烤点心','rationale':'烤好一盘饼干，想给你留两块。','draft':''}]
  repeated={'topic':'厨房小事','rationale':'烤好一盘饼干！想给你留两块'}
  distinct=[{'topic':'分享新歌','rationale':'近期聊天','draft':''},
            {'topic':'聊一本书','rationale':'近期聊天','draft':''}]
  self.assertEqual(deduplicate_opportunities([repeated]+distinct,history,return_stats=True),(distinct,1))

 def test_topic_deduplication_respects_persisted_same_day_history(self):
  from astrbot_plugin_miss.core.service import deduplicate_opportunities
  reserved=[{'topic':'晚间分享新歌','topic_key':'song','activity_key':'music','status':'SENT_CONFIRMED'}]
  kept, dropped = deduplicate_opportunities([
   {'topic':'给你放首新歌','topic_key':'another_song','activity_key':'music'},
   {'topic':'天气转凉提醒','topic_key':'cool_weather','activity_key':'weather'},
  ], reserved, return_stats=True)
  self.assertEqual([x['topic'] for x in kept],['天气转凉提醒'])
  self.assertEqual(dropped,1)

 def test_revision_removes_only_superseded_unsent_rows(self):
  with tempfile.TemporaryDirectory() as d:
   s=MissStorage(Path(d)/'revision.db'); s.ensure_contact('u'); day='2026-12-17'; now=time.time()
   s.save_plan('u',day,[{'planned_at':now+100,'expires_at':now+1000,'topic':f'topic-{i}'} for i in range(5)],now=now-10)
   rows=s.list_plan('u',day)
   statuses=['PENDING','PROCESSING','SENDING','SENT_CONFIRMED','DELIVERY_UNKNOWN']
   with s.conn(True) as db:
    for row,status in zip(rows,statuses): db.execute('UPDATE opportunities SET status=? WHERE opportunity_id=?',(status,row['opportunity_id']))
    db.execute("INSERT INTO opportunities(opportunity_id,umo,plan_date,planned_at,expires_at,topic,status,reason,created_at,updated_at) VALUES('legacy','u',?,?,?,'old duplicate','CANCELLED','plan_revised',?,?)",(day,now+200,now+500,now,now))
   s.save_plan('u',day,[{'planned_at':now+300,'expires_at':now+1000,'topic':'new'}],now=now)
   left=s.list_plan('u',day)
   self.assertEqual({r['status'] for r in left if r['topic'].startswith('topic-')},{'PROCESSING','SENDING','SENT_CONFIRMED','DELIVERY_UNKNOWN'})
   self.assertNotIn('legacy',[r['opportunity_id'] for r in left])
   self.assertEqual([r['topic'] for r in left if r['status']=='PENDING'],['new'])

 def test_startup_cleanup_removes_legacy_and_repeated_pending_topics(self):
  with tempfile.TemporaryDirectory() as d:
   path=Path(d)/'startup-clean.db'; s=MissStorage(path); day='2026-12-17'; now=time.time()
   s.save_plan('u',day,[{'planned_at':now+10+i,'expires_at':now+1000,'topic':topic} for i,topic in enumerate(['午间小憩关怀','午间休息关心','晚间分享音乐'])],now=now)
   with s.conn(True) as db:
    db.execute("INSERT INTO opportunities(opportunity_id,umo,plan_date,planned_at,expires_at,topic,status,reason,created_at,updated_at) VALUES('old-canceled','u',?,?,?,'旧修订','CANCELLED','plan_revised',?,?)",(day,now+30,now+500,now,now))
   reopened=MissStorage(path); rows=reopened.list_plan('u',day)
   self.assertEqual([r['topic'] for r in rows],['午间小憩关怀','晚间分享音乐'])
   self.assertTrue(any(a['stage']=='plan_cleanup' and a['reason']=='duplicate_pending_topic' for a in reopened.audits()))




 def test_preview_requests_only_one_fill_and_reports_remaining_shortfall(self):
  class Ctx: pass
  with tempfile.TemporaryDirectory() as d:
   umo='qq:FriendMessage:fill'; store=MissStorage(Path(d)/'fill.db'); store.ensure_contact(umo,in_whitelist=True)
   service=CompanionService(Ctx(),{'enabled':True,'private_whitelist_umos':[umo]},store)
   now=time.time(); local=datetime.fromtimestamp(now,ZoneInfo('Asia/Shanghai')); service.local_now=lambda _umo:local
   async def empty_history(*args): return []
   async def no_memory(*args): return '', 'memory_disabled'
   async def no_weather(*args): return '', 'weather_disabled'
   service.history=empty_history; service.memory.recall=no_memory; service.weather.get=no_weather
   def slots(day,zone,windows,count,quiet,gap,after): return [datetime.fromtimestamp(now+3600+i*1800,zone) for i in range(3)]
   calls=[]
   async def model(prompt,_umo=None,**kwargs):
    calls.append(prompt); payload=json.loads(prompt)
    if 'missing_slots' in payload:
     rows=[{'index':slot['index'],'topic':'same topic','rationale':'duplicate','expires_minutes':45} for slot in payload['missing_slots']]
    else:
     rows=[{'index':i,'topic':'same topic','rationale':'same scenario','expires_minutes':45} for i in range(3)]
    return json.dumps({'summary':'test','opportunities':rows})
   service.call_model=model
   with patch.object(service,'_effective_daily_target',return_value=7), patch.object(service_module,'build_opportunities',side_effect=slots): result=asyncio.run(service.preview(umo))
   self.assertEqual(len(calls),2); self.assertTrue(result['fill_attempted']); self.assertEqual(len(result['items']),1)
   self.assertEqual((result['requested_count'],result['available_slots'],result['shortfall']),(7,3,6))
   self.assertFalse(store.has_plan(umo,local.date().isoformat()))

 def test_formal_plan_endpoint_is_read_only_and_returns_saved_rationale(self):
  from types import SimpleNamespace
  import astrbot_plugin_miss.main as main_module
  with tempfile.TemporaryDirectory() as d:
   umo='qq:FriendMessage:formal'; store=MissStorage(Path(d)/'formal.db'); store.ensure_contact(umo,frequency='少聊',in_whitelist=True)
   local=datetime.now(ZoneInfo('Asia/Shanghai')); planned=local.timestamp()+3600
   store.save_plan(umo,local.date().isoformat(),[{'planned_at':planned,'expires_at':planned+1800,'topic':'窗邊的雨聲','rationale':'角色在窗邊聽雨，想起對方喜歡安靜的夜色。','draft':'不可對外讀取的草稿'}])
   calls=[]
   class Service:
    def visible_plan_state(self,contact,local,rows,retry): return store.plan_state(umo,local,rows,retry)
    def plan_time(self): return local.time()
    def allowed(self,target): return target==umo
    def local_now(self,target): return local
    def _counted_opportunities(self,rows): return CompanionService._counted_opportunities(rows)
    memory_reasons={}; weather_reasons={}
    def public_memory_connection(self,target): return {'state':'not_checked','plugin':'','reason':'not_checked','checked_at':0}
    def public_model_diagnostics(self,*args): return {}
    async def call_model(self,*args): calls.append(args)
   star=main_module.MissStar.__new__(main_module.MissStar); star.service=Service(); star.storage=store; star.config={}
   request=SimpleNamespace(username='admin',query={'umo':umo})
   with patch.object(main_module,'request',request), patch.object(main_module,'json_response',side_effect=lambda data:data):
    result=asyncio.run(star.api_plan())
   row=result['opportunities'][0]
   self.assertTrue(row['rationale']); self.assertEqual(row['rationale'],store.list_plan(umo,local.date().isoformat())[0]['rationale'])
   self.assertNotIn('draft',row); self.assertEqual(calls,[])

 def test_counted_opportunities_excludes_cancelled_and_expired_but_counts_evaluated(self):
  rows=[{'status':s,'planned_at':0} for s in ('CANCELLED','EXPIRED','SENDING','SENT_CONFIRMED','DELIVERY_UNKNOWN','SKIPPED_RULE','MODEL_ERROR','SEND_FAILED','PROCESSING','PENDING')]
  self.assertEqual(CompanionService._counted_opportunities(rows,now=10),7)

 def test_atomic_plan_revision_guard_and_preserved_processing(self):
  with tempfile.TemporaryDirectory() as d:
   store=MissStorage(Path(d)/'atomic.db'); umo='qq:FriendMessage:atomic'; store.ensure_contact(umo,in_whitelist=True)
   now=time.time(); day='2026-12-17'
   rev=store.save_plan(umo,day,[{'planned_at':now+600,'expires_at':now+1200,'topic':'keep processing'}, {'planned_at':now+900,'expires_at':now+1500,'topic':'replace pending'}],now=now)
   rows=store.list_plan(umo,day)
   with store.conn(True) as db: db.execute("UPDATE opportunities SET status='PROCESSING' WHERE opportunity_id=?",(rows[0]['opportunity_id'],))
   detail=store.save_plan(umo,day,[{'planned_at':now+1800,'expires_at':now+2400,'topic':'replacement'}],now=now+1,expected_revision=rev,return_details=True)
   self.assertEqual(detail['revision'],rev+1); self.assertEqual(detail['replaced_count'],1); self.assertEqual(detail['preserved_count'],1)
   left=store.list_plan(umo,day)
   self.assertEqual([(r['topic'],r['status']) for r in left],[('keep processing','PROCESSING'),('replacement','PENDING')])
   with self.assertRaises(PlanRevisionConflict): store.save_plan(umo,day,[],now=now+2,expected_revision=rev)

 def test_preview_generation_targets_mode_and_confirm_replaces_only_pending(self):
  class Ctx:
   async def llm_generate(self,**kwargs): return type('R',(),{'completion_text':'{}'})()
  for mode,target in [('少聊',4),('均衡',7),('多聊',12),('超多聊',30)]:
   with self.subTest(mode=mode), tempfile.TemporaryDirectory() as d:
    umo='qq:FriendMessage:'+mode; store=MissStorage(Path(d)/'preview.db'); store.ensure_contact(umo,frequency=mode,in_whitelist=True)
    service=CompanionService(Ctx(),{'enabled':True,'private_whitelist_umos':[umo],'min_interval_minutes':20},store)
    now=time.time(); local=datetime.fromtimestamp(now,ZoneInfo('Asia/Shanghai'))
    service.local_now=lambda _umo: local
    async def empty_history(_umo,count=None): return []
    async def no_memory(*args): return '', 'memory_disabled'
    async def no_weather(*args): return '', 'weather_disabled'
    service.history=empty_history; service.memory.recall=no_memory; service.weather.get=no_weather
    def slots(day,zone,windows,count,quiet,gap,after):
     return [datetime.fromtimestamp(now+3600+i*120,zone) for i in range(count)]
    async def model(prompt,_umo=None,**kwargs):
     payload=json.loads(prompt)
     if 'missing_slots' in payload:
      rows=[{'index':slot['index'],'topic':f"补足-{__import__('uuid').uuid4().hex}",'rationale':f"补足角色场景{slot['index']}",'expires_minutes':45,'draft':''} for slot in payload['missing_slots']]
     else:
      rows=[{'index':i,'topic':f'主题-{__import__("uuid").uuid4().hex}','rationale':f'角色场景{i}与想到联系人的缘由','expires_minutes':45,'draft':f'预览草稿{i}'} for i,_ in enumerate(payload['scheduled_times'])]
     return json.dumps({'summary':'不同的陪伴机会','opportunities':rows},ensure_ascii=False)
    service.call_model=model
    with patch.object(service,'_effective_daily_target',return_value=target), patch.object(service_module,'build_opportunities',side_effect=slots):
     result=asyncio.run(service.preview(umo))
    self.assertEqual(len(result['items']),target)
    self.assertFalse(store.has_plan(umo,local.date().isoformat()))
    # Seed protected and replaceable rows to verify confirmation semantics.
    day=local.date().isoformat(); future=now+500
    store.save_plan(umo,day,[{'planned_at':future,'expires_at':future+5000,'topic':'pending old'}, {'planned_at':future+1,'expires_at':future+5000,'topic':'sent old'}, {'planned_at':future+2,'expires_at':future+5000,'topic':'processing old'}],now=now-1)
    old=store.list_plan(umo,day)
    with store.conn(True) as db:
     db.execute("UPDATE opportunities SET status='SENT_CONFIRMED' WHERE opportunity_id=?",(old[1]['opportunity_id'],))
     db.execute("UPDATE opportunities SET status='PROCESSING' WHERE opportunity_id=?",(old[2]['opportunity_id'],))
    # Recreate token against the seeded revision, using the same clean preview operation.
    with patch.object(service,'_effective_daily_target',return_value=target), patch.object(service_module,'build_opportunities',side_effect=slots):
     result=asyncio.run(service.preview(umo))
     applied=asyncio.run(service.apply_preview(umo,result['preview_token']))
    self.assertEqual(applied['status'],'APPLIED'); self.assertEqual(applied['scheduled_count'],target-1)
    final=store.list_plan(umo,day)
    self.assertIn(('sent old','SENT_CONFIRMED'),[(r['topic'],r['status']) for r in final])
    self.assertIn(('processing old','PROCESSING'),[(r['topic'],r['status']) for r in final])
    self.assertNotIn('pending old',[r['topic'] for r in final])
    self.assertEqual(asyncio.run(service.apply_preview(umo,result['preview_token']))['status'],'REJECTED')

 def test_preview_expires_after_user_message_and_old_revision(self):
  with tempfile.TemporaryDirectory() as d:
   umo='qq:FriendMessage:stale-preview'; store=MissStorage(Path(d)/'stale.db'); store.ensure_contact(umo,in_whitelist=True)
   service=CompanionService(object(),{'enabled':True,'private_whitelist_umos':[umo]},store); now=time.time(); local=datetime.fromtimestamp(now,ZoneInfo('Asia/Shanghai')); service.local_now=lambda _umo:local
   token='one-use'; service._previews[token]={'umo':umo,'plan_date':local.date().isoformat(),'generation':0,'plan_revision':0,'items':[{'planned_at':now+500,'expires_at':now+2000,'topic':'x','rationale':'r'}],'summary':'','target_count':4,'requested_count':1,'shortfall':0,'expires_at':now+600}
   store.inbound(umo,now+1)
   self.assertEqual(asyncio.run(service.apply_preview(umo,token))['reason'],'user_message_after_preview')
   self.assertFalse(store.has_plan(umo,local.date().isoformat()))
   store.save_plan(umo,local.date().isoformat(),[],now=now+2)
   token='revision';service._previews[token]={'umo':umo,'plan_date':local.date().isoformat(),'generation':1,'plan_revision':0,'items':[{'planned_at':now+500,'expires_at':now+2000,'topic':'x'}],'summary':'','target_count':4,'requested_count':1,'shortfall':0,'expires_at':now+600}
   self.assertEqual(asyncio.run(service.apply_preview(umo,token))['reason'],'plan_changed_after_preview')

 def test_spacing_exceeds_minimum_interval_and_zero_target(self):
  zone=ZoneInfo('Asia/Shanghai'); day=date(2026,12,16)
  values=build_opportunities(day,zone,['07:30-11:00','11:00-17:00','17:00-22:00'],7,gap=21)
  self.assertGreaterEqual(len(values),1)
  self.assertTrue(all((b-a).total_seconds()>=21*60 for a,b in zip(values,values[1:])))
  self.assertEqual(build_opportunities(day,zone,['07:30-11:00'],0),[])
 def test_unanswered_only_confirmed_delivery_counts_and_pause_at_three(self):
  with tempfile.TemporaryDirectory() as d:
   store=MissStorage(Path(d)/'unanswered.db'); umo='qq:FriendMessage:confirmed'; store.ensure_contact(umo,in_whitelist=True)
   day=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat(); base=time.time()
   store.save_plan(umo,day,[{'planned_at':base-10,'expires_at':base+999999,'topic':'unknown'}],now=base-20)
   row=store.list_plan(umo,day)[0]; store.claim(row['opportunity_id'],now=base-9)
   attempt,reason=store.reserve_delivery(row['opportunity_id'],umo,0,9999999999,10,0,now=base-9)
   self.assertIsNotNone(attempt,reason); self.assertTrue(store.finish(row['opportunity_id'],'DELIVERY_UNKNOWN','no_receipt'))
   self.assertEqual(store.get_contact(umo)['unanswered'],0)
   self.assertGreater(store.get_contact(umo)['last_sent'],0)
   for n in range(3):
    stamp=time.time()+n
    store.save_plan(umo,day,[{'planned_at':stamp-1,'expires_at':stamp+999999,'topic':f'confirmed-{n}'}],now=stamp-2)
    row=store.list_plan(umo,day)[-1]; store.claim(row['opportunity_id'],now=stamp)
    attempt,reason=store.reserve_delivery(row['opportunity_id'],umo,0,9999999999,10,0,now=stamp)
    self.assertIsNotNone(attempt,reason)
    self.assertTrue(store.finish(row['opportunity_id'],'SENT_CONFIRMED','receipt'))
   contact=store.get_contact(umo)
   self.assertEqual(contact['unanswered'],3)
   cfg={'active_minutes':0,'unanswered_policy':'达到次数后暂停，直到对方发言','unanswered_limit':3,'min_interval_minutes':0}
   self.assertEqual(pause_reason(contact,cfg,time.time()),'unanswered_limit')
   self.assertEqual(normalize_unanswered_policy('progressive'),'progressive')
   self.assertEqual(normalize_unanswered_policy('不因未回复暂停'),'off')

 def test_late_plan_target_scales_with_remaining_contact_window(self):
  from datetime import datetime
  with tempfile.TemporaryDirectory() as d:
   store=MissStorage(Path(d)/'target.db'); svc=CompanionService(object(),{},store)
   zone=ZoneInfo('Asia/Shanghai'); now=datetime(2026,12,17,12,0,tzinfo=zone).timestamp()
   target=svc._effective_daily_target(date(2026,12,17),zone,'均衡',['07:30-11:00','11:00-17:00','17:00-22:00'],'22:00-07:30',now)
   self.assertEqual(target,5)
   evening=svc._effective_daily_target(date(2026,12,17),zone,'均衡',['07:30-11:00','11:00-17:00','17:00-22:00'],'22:00-07:30',datetime(2026,12,17,21,55,tzinfo=zone).timestamp())
   self.assertEqual(evening,1)

if __name__=='__main__': unittest.main()




