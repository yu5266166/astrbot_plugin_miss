import asyncio, json, logging, time, re, uuid
from difflib import SequenceMatcher
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from .jev import SystemOneJev, JevError
from .platforms import send_text, message_id
from .memory import MemoryCompanionBridge
from .weather import OpenMeteo
from .schedule import daily_limit, build_opportunities, in_period, minutes, normalize_unanswered_policy
from .storage import PlanRevisionConflict
logger=logging.getLogger('AstrBot.Miss')
MODEL_TIMEOUT_SECONDS=120
PROVIDER_TIMEOUT_GRACE_SECONDS=15
WINDOWS=('07:30-11:00','11:00-17:00','17:00-22:00')
RULES='''你是熟悉用户的亲密陪伴者。严格沿用当前会话选中的主人格及其性格、身份、说话习惯和背景。计划中的角色日常可以合理演绎：根据当地时刻与主人格背景，写出“我此刻在做什么、因什么自然想起对方、想如何关心对方”，让联系像恋人或亲密朋友间自然发生，而不是客服式问候。角色自己的地点和活动属于沉浸式表达，不是现实事实；绝不推断或编造用户此刻的地点、行程、心情、健康或近况。只把聊天、天气和记忆中明确可用的内容作为关于用户的事实。不要重复当天已使用的主题、活动或表达，不追问未回复消息，不写模板问候或客服式收尾。宁可少安排或返回空计划，也优先安排频率档位允许的不同联系机会，但不得重复或编造用户近况；机会代表待评估时机，不保证发送。每个机会应有独特主题、简短依据和自然草稿。严格只返回JSON。'''

def _topic_key(value):
    text=str(value or '').casefold()
    for old,new in (('午间','中午'),('小憩','休息'),('小睡','休息'),('关怀','关心'),('温存','关心'),('道安','问候'),('晚安','问候')):
        text=text.replace(old,new)
    return re.sub(r'[^\w]+','',text,flags=re.UNICODE)

def _similar_topic(left,right):
    a,b=_topic_key(left),_topic_key(right)
    if not a or not b: return False
    if a==b or a in b or b in a: return True
    return SequenceMatcher(None,a,b).ratio()>=0.78

def deduplicate_opportunities(items, reserved=()):
    """Keep the first unique topic/activity, including topics already used today."""
    accepted=[]; seen=[str(x or '') for x in reserved if str(x or '').strip()]
    for item in items:
        topic=str(item.get('topic') or '').strip()
        if not topic or any(_similar_topic(topic,old) for old in seen): continue
        seen.append(topic); accepted.append(item)
    return accepted

class ModelEmptyOutput(RuntimeError):
    pass
class ModelProviderError(RuntimeError):
    pass
class ModelCallError(RuntimeError):
    pass
class ModelInvalidJson(ValueError):
    pass
class ModelInvalidStructure(ValueError):
    pass

def parse_json_object(raw):
    """Parse a JSON object from plain output, a fenced block, or surrounding prose."""
    if not isinstance(raw, str) or not raw.strip():
        raise ModelEmptyOutput('model_empty_output')
    text=raw.strip()
    # Fences are common even when the prompt explicitly requests raw JSON.
    if text.startswith('```'):
        lines=text.splitlines()
        if lines and lines[0].lstrip().startswith('```'): lines=lines[1:]
        if lines and lines[-1].strip().startswith('```'): lines=lines[:-1]
        text='\n'.join(lines).strip()
    try:
        value=json.loads(text)
        if isinstance(value,dict): return value
        raise ModelInvalidStructure('model_invalid_structure')
    except ModelInvalidStructure:
        raise
    except json.JSONDecodeError:
        pass
    # Locate the first complete top-level object, respecting quoted braces and escapes.
    for start,ch in enumerate(text):
        if ch!='{': continue
        depth=0; quoted=False; escaped=False
        for end in range(start,len(text)):
            cur=text[end]
            if quoted:
                if escaped: escaped=False
                elif cur=='\\': escaped=True
                elif cur=='"': quoted=False
                continue
            if cur=='"': quoted=True
            elif cur=='{': depth+=1
            elif cur=='}':
                depth-=1
                if depth==0:
                    try: value=json.loads(text[start:end+1])
                    except json.JSONDecodeError: break
                    if isinstance(value,dict): return value
                    raise ModelInvalidStructure('model_invalid_structure')
    raise ModelInvalidJson('model_invalid_json')

def validate_daily_plan(data, slot_count, limit):
    if not isinstance(data,dict) or not isinstance(data.get('opportunities'),list):
        raise ModelInvalidStructure('model_invalid_structure')
    rows=data['opportunities']
    if len(rows)>limit: raise ModelInvalidStructure('model_invalid_structure')
    for row in rows:
        if not isinstance(row,dict): raise ModelInvalidStructure('model_invalid_structure')
        if slot_count:
            try: index=int(row.get('index',0))
            except (TypeError,ValueError): raise ModelInvalidStructure('model_invalid_structure') from None
            if index<0 or index>=slot_count: raise ModelInvalidStructure('model_invalid_structure')
    return data

class CompanionService:
    def __init__(self,context,config,storage):
        self.context=context; self.config=config; self.storage=storage; self.jev=SystemOneJev(config); self.memory=MemoryCompanionBridge(context,config); self.weather=OpenMeteo(); self.memory_reasons={}; self.weather_reasons={}; self.memory_connection={'state':'not_checked','plugin':'','reason':'not_checked'}
        self._locks={}; self._tasks={}; self._plan_retry={}; self._previews={}; self.last_model_diagnostics={}; self.running=False
    async def recall_memory(self, umo, identity, query):
        text, reason = await self.memory.recall(umo, identity, query)
        reason = str(reason or 'memory_unavailable')
        self.memory_reasons[umo] = reason
        if reason == 'livingmemory_ok':
            self.memory_connection = {'state':'connected','plugin':'LivingMemory','reason':reason}
        elif reason in ('memorycompanion_ok','memorycompanion_fallback','memory_ok'):
            self.memory_connection = {'state':'connected','plugin':'我会牢牢记得你','reason':reason}
        elif reason == 'memory_disabled':
            self.memory_connection = {'state':'disabled','plugin':'','reason':reason}
        else:
            self.memory_connection = {'state':'disconnected','plugin':'','reason':reason}
        return text, reason

    def public_memory_connection(self):
        # This reports only the most recent real recall outcome; never expose grant values or memory text.
        return dict(self.memory_connection)

    def allowed(self,umo):
        if not self.config.get('enabled',True): return False
        from .schedule import split_umo
        if split_umo(umo)[1] != 'FriendMessage': return False
        contact=self.storage.get_contact(umo)
        if umo in (self.config.get('private_whitelist_umos') or []):
            self.storage.set_whitelisted(umo,True)
            contact=self.storage.get_contact(umo)
        return bool(contact and contact.get('in_whitelist') and contact.get('enabled',True))
    def lock(self,umo): return self._locks.setdefault(umo,asyncio.Lock())
    @staticmethod
    def _counted_opportunities(rows,now=None):
        now=time.time() if now is None else float(now)
        counted={'SENDING','SENT_CONFIRMED','DELIVERY_UNKNOWN','SKIPPED_RULE','MODEL_ERROR','SEND_FAILED'}
        return sum(1 for row in rows if row.get('status') in counted or (row.get('status')=='PROCESSING' and float(row.get('planned_at',now))<=now))
    def _effective_daily_target(self, day, zone, mode, schedule_windows, quiet, now):
        stamps=minutes(day,zone,tuple(schedule_windows),quiet)
        if not stamps: return 0
        remaining=sum(1 for stamp in stamps if stamp>now)
        if not remaining: return 0
        return min(daily_limit(mode), max(1, (daily_limit(mode)*remaining + len(stamps)-1)//len(stamps)))
    def _target_and_remaining(self,umo,day,mode,zone,schedule_windows,quiet,now):
        rows=self.storage.list_plan(umo,day.isoformat())
        target=self._effective_daily_target(day,zone,mode,schedule_windows,quiet,now)
        accounted=self._counted_opportunities(rows,now)
        return rows,target,max(0,target-accounted)
    async def history(self,umo,count=None):
        count=max(1,min(50,int(count or self.config.get('conversation_history_limit',20))))
        try:
            mgr=getattr(self.context,'_conversation_manager',None) or getattr(self.context,'conversation_manager',None)
            cid=await mgr.get_curr_conversation_id(umo) if mgr else None
            conv=await mgr.get_conversation(umo,cid) if mgr and cid else None
            raw=json.loads(conv.history) if isinstance(conv.history,str) else conv.history
            msgs=[]
            for m in raw:
                if isinstance(m,dict) and m.get('role') in ('user','assistant') and (isinstance(m.get('content'),str) or isinstance(m.get('content'),list)):
                    content=m.get('content')
                    if isinstance(content,list): content='\n'.join(p.get('text','') for p in content if isinstance(p,dict) and p.get('type')=='text')
                    if isinstance(content,str) and content.strip(): msgs.append({'role':m['role'],'content':content[:800]})
            return msgs[-count:]
        except Exception: return []
    def local_now(self,umo):
        contact=self.storage.get_contact(umo) or {}; zone=contact.get('timezone') or self.config.get('timezone','Asia/Shanghai')
        try: return datetime.now(ZoneInfo(zone))
        except Exception: return datetime.now(ZoneInfo('Asia/Shanghai'))
    async def call_model(self,prompt,umo=None):
        started=time.monotonic(); provider=''; provider_timeout=0
        self.last_model_diagnostics={'provider_resolved':False,'outcome':'provider_lookup'}
        try:
            if umo:
                get_current=getattr(self.context,'get_current_chat_provider_id',None)
                if callable(get_current):
                    # AstrBot 4.30.4 exposes this public session-aware API. Do not
                    # silently substitute a stale/global provider when it fails.
                    provider=str(await get_current(umo) or '')
                else:
                    get_using=getattr(self.context,'get_using_provider_async',None)
                    if callable(get_using):
                        selected=await get_using(umo)
                        provider=str(selected.meta().id) if selected else ''
            if not provider:
                if umo and (callable(getattr(self.context,'get_current_chat_provider_id',None)) or callable(getattr(self.context,'get_using_provider_async',None))):
                    raise ModelProviderError('provider_unavailable')
                provider=str(self.config.get('main_brain_provider_id') or '')
            if not provider: raise ModelProviderError('provider_unavailable')
        except ModelProviderError as exc:
            self.last_model_diagnostics={'provider_resolved':False,'outcome':str(exc),'elapsed_ms':int((time.monotonic()-started)*1000)}
            raise
        except Exception as exc:
            self.last_model_diagnostics={'provider_resolved':False,'outcome':'provider_resolution_failed','exception_type':type(exc).__name__,'elapsed_ms':int((time.monotonic()-started)*1000)}
            raise ModelProviderError('provider_resolution_failed') from exc
        provider_obj=None
        try:
            getter=getattr(self.context,'get_provider_by_id',None)
            if callable(getter): provider_obj=getter(provider)
            provider_timeout=float(getattr(provider_obj,'timeout',0) or 0)
        except Exception: provider_timeout=0
        timeout=max(int(self.config.get('main_model_timeout_seconds',MODEL_TIMEOUT_SECONDS)),int(provider_timeout)+PROVIDER_TIMEOUT_GRACE_SECONDS if provider_timeout>0 else 0)
        self.last_model_diagnostics={'provider_resolved':True,'timeout_seconds':timeout,'outcome':'calling'}
        system_prompt=RULES
        if umo:
            try:
                manager=getattr(self.context,'persona_manager',None)
                if manager:
                    _,persona,_=await manager.resolve_selected_persona(umo=umo,platform_name=str(umo).split(':',1)[0])
                    if persona:
                        selected=persona.get('prompt','') if isinstance(persona,dict) else getattr(persona,'prompt','')
                        if selected: system_prompt=str(selected)+'\n\n'+RULES
            except Exception as exc:
                logger.info('selected persona lookup unavailable (%s); using companion rules',type(exc).__name__)
        try:
            result=await asyncio.wait_for(self.context.llm_generate(chat_provider_id=provider,prompt=prompt,system_prompt=system_prompt),timeout=timeout)
            output=getattr(result,'completion_text',None) or getattr(result,'text',None)
            if output is None and isinstance(result,str): output=result
            if not isinstance(output,str) or not output.strip():
                self.last_model_diagnostics={'provider_resolved':True,'timeout_seconds':timeout,'outcome':'model_empty_output','elapsed_ms':int((time.monotonic()-started)*1000),'response_type':type(result).__name__}
                raise ModelEmptyOutput('model_empty_output')
            self.last_model_diagnostics={'provider_resolved':True,'timeout_seconds':timeout,'outcome':'response_received','elapsed_ms':int((time.monotonic()-started)*1000),'response_type':type(result).__name__,'response_chars':len(output)}
            return output.strip()
        except asyncio.TimeoutError:
            self.last_model_diagnostics={'provider_resolved':True,'timeout_seconds':timeout,'outcome':'model_timeout','elapsed_ms':int((time.monotonic()-started)*1000)}
            raise
        except ModelEmptyOutput: raise
        except Exception as exc:
            self.last_model_diagnostics={'provider_resolved':True,'timeout_seconds':timeout,'outcome':'model_call_error','exception_type':type(exc).__name__,'elapsed_ms':int((time.monotonic()-started)*1000)}
            raise ModelCallError('model_call_error') from exc
    async def generate_plan(self,umo,preview=False):
        if not self.allowed(umo): return {'status':'SKIP','reason':'not_whitelisted','items':[]}
        async with self.lock(umo):
            messages=await self.history(umo); local=self.local_now(umo); day=local.date()
            contact=self.storage.get_contact(umo); generation=int((contact or {}).get('generation',0)); mode=contact.get('frequency') if contact else self.config.get('default_frequency','均衡（最多7次）')
            identity=self.storage.get_contact(umo) or {}
            memory_text,memory_reason=await self.recall_memory(umo,{k:identity.get(k,'') for k in ('user_id','bot_id','platform')},'今日陪伴计划背景')
            weather_text,weather_reason=await self.weather.get(self.config.get('weather_city','广州'))
            self.weather_reasons[umo]=weather_reason
            windows=[self.config.get(k,d) for k,d in [('morning_window',WINDOWS[0]),('day_window',WINDOWS[1]),('evening_window',WINDOWS[2])]]
            now_ts=time.time(); quiet=str(self.config.get('quiet_period','22:00-07:30'))
            existing,target_count,count=self._target_and_remaining(umo,day,mode,local.tzinfo,windows,quiet,now_ts)
            plan_revision_snapshot=self.storage.plan_revision(umo,day.isoformat())
            spacing=max(1,int(self.config.get('min_interval_minutes',20)))+1
            times=build_opportunities(day,local.tzinfo,windows,count,quiet=quiet,gap=spacing,after=now_ts)
            ref='preview' if preview else 'scheduled'; repair_attempted=False; initial_parse_error=''
            if not times:
                if preview: return {'status':'PREVIEW','reason':'no_remaining_slots','items':[],'target_count':target_count,'accounted_count':self._counted_opportunities(existing,now_ts),'requested_count':count,'available_slots':0,'shortfall':count,'model_diagnostics':{'outcome':'not_called_no_remaining_slots'}}
                saved=self.storage.save_plan(umo,day.isoformat(),[], '今天已无剩余联系时段。',expected_generation=generation)
                if saved is None:
                    self.storage.audit(umo,'plan','CANCELLED','user_interrupted_during_generation',ref); return {'status':'CANCELLED','reason':'user_interrupted','items':[]}
                self.storage.clear_retry(umo,day.isoformat())
                self.storage.audit(umo,'plan','SAVED_EMPTY','no_remaining_slots',ref)
                return {'status':'EMPTY','reason':'no_remaining_slots','items':[]}
            today_rows=existing
            replaceable={'PENDING','PROCESSING'}
            protected_rows=[r for r in today_rows if r['status'] not in replaceable]
            protected_topics=[r['topic'] for r in protected_rows if r.get('topic')]
            prior_future_topics=[r['topic'] for r in today_rows if r['status'] in replaceable and r.get('planned_at',0)>now_ts and r.get('topic')]
            avoid_topics=list(dict.fromkeys(protected_topics+prior_future_topics))
            prompt=json.dumps({'instruction':RULES,'task':'生成今天剩余联系时段的日常陪伴计划。每个机会必须是不同的角色日常片段与互动主题，结合主人格背景和对应当地时刻，清楚体现角色正在做什么、由何事自然想起联系人、如何关心；角色地点活动允许演绎但不得冒充现实事实或编造用户近况。排除 avoid_topics 中已安排或已用主题，机会之间也不得重复。本次应尽量准确安排 scheduled_times 的全部时段，每个机会 index 必须对应时段下标；不得因为一般性理由减少数量，允许不同的主人格日常场景自然地联系联系人。每项 rationale 简述角色场景与想到联系人的自然缘由，draft 是自然亲密而非模板式表达。严格返回 JSON 对象，格式: {"summary":"短摘要","opportunities":[{"index":0,"topic":"具体独特主题","rationale":"角色当下场景及联系缘由","expires_minutes":45,"draft":""}]}。','local_date':day.isoformat(),'local_time':local.isoformat(),'timezone':str(local.tzinfo),'scheduled_times':[x.isoformat() for x in times],'daily_target':target_count,'already_accounted':self._counted_opportunities(today_rows,now_ts),'requested_count':count,'available_slots':len(times),'avoid_topics':avoid_topics,'history':messages,'optional_memory':memory_text,'weather_facts':weather_text},ensure_ascii=False)
            try:
                text=await self.call_model(prompt,umo)
                try:
                    data=validate_daily_plan(parse_json_object(text),len(times),count)
                except (ModelInvalidJson,ModelInvalidStructure) as first_error:
                    repair_attempted=True; initial_parse_error=str(first_error)
                    self.last_model_diagnostics.update({'parse_outcome':initial_parse_error,'repair_attempted':True})
                    repair=json.dumps({'task':'将下方模型输出修复为符合 schema 的 JSON 对象。只修复格式和字段结构，不新增事实、不补造话题；若内容不足则 opportunities 为空数组。仅返回 JSON，不要 Markdown 或说明文字。','schema':{'summary':'string','opportunities':[{'index':'scheduled_times 的有效整数下标','topic':'string','rationale':'string','expires_minutes':'整数','draft':'string'}]},'validation_error':str(first_error),'model_output_to_repair':text[:16000]},ensure_ascii=False)
                    text=await self.call_model(repair,umo)
                    data=validate_daily_plan(parse_json_object(text),len(times),count)
                    self.last_model_diagnostics.update({'parse_outcome':'repaired','repair_attempted':True})
                else:
                    self.last_model_diagnostics.update({'parse_outcome':'valid_json','repair_attempted':False})
                raw=data['opportunities'][:count]; items=[]
                seen=set()
                for i,row in enumerate(raw):
                    idx=int(row.get('index',i))
                    if idx in seen: continue
                    seen.add(idx)
                    at=times[idx].timestamp(); exp=max(10,min(240,int(row.get('expires_minutes',45))))*60
                    if not preview and at<=time.time(): continue
                    items.append({'planned_at':at,'expires_at':at+exp,'topic':str(row.get('topic',''))[:160],'rationale':str(row.get('rationale',''))[:300],'draft':str(row.get('draft',''))[:500]})
                items=deduplicate_opportunities(items,avoid_topics)
                fill_attempted=False
                if len(items)<len(times):
                    fill_attempted=True
                    used_indexes={next((i for i,slot in enumerate(times) if int(slot.timestamp())==int(item['planned_at'])),None) for item in items}
                    missing=[{'index':i,'planned_at':slot.isoformat()} for i,slot in enumerate(times) if i not in used_indexes]
                    try:
                        fill_prompt=json.dumps({'instruction':RULES,'task':f'只补足缺少的{len(missing)}个不同联系机会。必须覆盖 missing_slots 中每一个下标，不得重复 used_topics，不得减少数量；每项写出主人格此刻活动、自然想到联系人的原因与具体关怀。只返回同一 JSON schema。','missing_slots':missing,'used_topics':avoid_topics+[x['topic'] for x in items],'history':messages,'weather_facts':weather_text,'optional_memory':memory_text},ensure_ascii=False)
                        fill_data=validate_daily_plan(parse_json_object(await self.call_model(fill_prompt,umo)),len(times),len(missing))
                        fill_rows=[]
                        for row in fill_data['opportunities']:
                            idx=int(row.get('index',-1))
                            if idx<0 or idx>=len(times) or idx in used_indexes: continue
                            used_indexes.add(idx); at=times[idx].timestamp()
                            fill_rows.append({'planned_at':at,'expires_at':at+max(10,min(240,int(row.get('expires_minutes',45))))*60,'topic':str(row.get('topic',''))[:160],'rationale':str(row.get('rationale',''))[:300],'draft':str(row.get('draft',''))[:500]})
                        items=deduplicate_opportunities(items+fill_rows,avoid_topics)
                    except Exception as fill_exc:
                        logger.info('plan fill pass failed (%s)',type(fill_exc).__name__)
                shortfall=max(0,count-len(items))
                if preview: return {'status':'PREVIEW','reason':'generated' if items else 'model_returned_empty_plan','items':items,'summary':str(data.get('summary',''))[:500],'target_count':target_count,'accounted_count':self._counted_opportunities(today_rows,now_ts),'requested_count':count,'available_slots':len(times),'shortfall':shortfall,'fill_attempted':fill_attempted,'plan_date':day.isoformat(),'generation':generation,'plan_revision':plan_revision_snapshot,'model_diagnostics':dict(self.last_model_diagnostics)}
                saved=self.storage.save_plan(umo,day.isoformat(),items,str(data.get('summary','')),expected_generation=generation)
                if saved is None:
                    self.storage.audit(umo,'plan','CANCELLED','user_interrupted_during_generation',ref); return {'status':'CANCELLED','reason':'user_interrupted','items':[]}
                self.storage.clear_retry(umo,day.isoformat())
                self.storage.audit(umo,'plan','SAVED' if items else 'SAVED_EMPTY','daily_plan_generated' if items else 'model_returned_empty_plan',ref)
                return {'status':'SAVED' if items else 'EMPTY','reason':'daily_plan_generated' if items else 'model_returned_empty_plan','items':items,'target_count':target_count,'accounted_count':self._counted_opportunities(today_rows),'requested_count':count,'available_slots':len(times),'shortfall':max(0,count-len(items)),'model_diagnostics':dict(self.last_model_diagnostics)}
            except asyncio.TimeoutError:
                reason='model_timeout'
            except ModelProviderError as exc:
                reason=str(exc)
            except ModelEmptyOutput:
                reason='model_empty_output'
            except ModelInvalidJson:
                reason='model_invalid_json'
            except ModelInvalidStructure:
                reason='model_invalid_structure'
            except Exception as exc:
                reason='model_error' if str(exc)!='model_call_error' else 'model_call_error'
            self.last_model_diagnostics.setdefault('repair_attempted',repair_attempted)
            if initial_parse_error: self.last_model_diagnostics.setdefault('initial_parse_outcome',initial_parse_error)
            if not preview: self._schedule_plan_retry(umo,day.isoformat(),reason)
            self.storage.audit(umo,'plan','MODEL_ERROR',reason,ref)
            result={'status':'MODEL_ERROR','reason':reason,'items':[],'model_diagnostics':dict(self.last_model_diagnostics)}
            if not preview:
                retry=self.storage.get_retry(umo,day.isoformat())
                result['next_retry_at']=retry.get('next_retry') if retry else None
            return result
    async def inbound(self,event):
        umo=str(event.unified_msg_origin)
        if not self.allowed(umo): return
        self.storage.ensure_contact(umo,self.config.get('default_frequency','均衡（最多7次）'))
        self.storage.inbound(umo,time.time(),event.get_sender_id(),event.get_self_id(),event.get_platform_name())
        old=self._tasks.pop(umo,None)
        if old: old.cancel()
        delay=max(1,int(self.config.get('silence_seconds',30)))
        self._tasks[umo]=asyncio.create_task(self._evaluate_after_quiet(umo,delay,event.get_self_id()))
    async def _evaluate_after_quiet(self,umo,delay,bot_id):
        try:
            await asyncio.sleep(delay)
            messages=await self.history(umo)
            contact=self.storage.get_contact(umo); generation=int((contact or {}).get('generation',0)); now=time.time()
            if not contact or now-contact['last_inbound']<delay: return
            previous=self.storage.list_plan(umo,self.local_now(umo).date().isoformat())
            if not self.config.get('jev_enabled',True): return
            c=self.storage.get_contact(umo); stamp=time.time()
            if c and stamp-c['last_jev']<max(1,int(self.config.get('jev_min_interval_seconds',2))): return
            summary='; '.join((r['topic']+':'+r['status']) for r in previous if r['status'] in ('PENDING','SENDING','SENT_CONFIRMED','DELIVERY_UNKNOWN'))[:800]
            with self.storage.conn(True) as db: db.execute('UPDATE contacts SET last_jev=? WHERE umo=?',(stamp,umo))
            try:
                score=await self.jev.judge(messages,summary,bot_id)
                self.storage.audit(umo,'jev','SCORED',f'score_{score:.3f}')
            except JevError as exc:
                self.storage.audit(umo,'jev','DEGRADED',str(exc)); return
            if score<float(self.config.get('jev_threshold',0.35)): return
            identity=self.storage.get_contact(umo) or {}
            memory_text,memory_reason=await self.recall_memory(umo,{k:identity.get(k,'') or (bot_id if k=='bot_id' else '') for k in ('user_id','bot_id','platform')},'更新今日陪伴计划')
            weather_text,weather_reason=await self.weather.get(self.config.get('weather_city','广州'))
            self.memory_reasons[umo]=memory_reason; self.weather_reasons[umo]=weather_reason
            local_now=self.local_now(umo)
            contact_now=self.storage.get_contact(umo) or {}
            mode=contact_now.get('frequency','均衡')
            now_adjust=time.time()
            target_count=self._effective_daily_target(local_now.date(),local_now.tzinfo,mode,[self.config.get(k,d) for k,d in [('morning_window',WINDOWS[0]),('day_window',WINDOWS[1]),('evening_window',WINDOWS[2])]],str(self.config.get('quiet_period','22:00-07:30')),now_adjust)
            already_counted=self._counted_opportunities(previous,now_adjust); remaining=max(0,target_count-already_counted)
            protected_topics=[r['topic'] for r in previous if r.get('topic')]
            if remaining<=0:
                self.storage.audit(umo,'adjustment','SKIPPED','daily_target_reached'); return
            windows=[self.config.get(k,d) for k,d in [('morning_window',WINDOWS[0]),('day_window',WINDOWS[1]),('evening_window',WINDOWS[2])]]
            slots=build_opportunities(local_now.date(),local_now.tzinfo,windows,remaining,quiet=str(self.config.get('quiet_period','22:00-07:30')),gap=max(1,int(self.config.get('min_interval_minutes',20)))+1,after=now_adjust)
            if not slots:
                self.storage.audit(umo,'adjustment','SKIPPED','no_future_slots'); return
            prompt=json.dumps({'instruction':RULES,'task':f'根据近期对话只调整今天尚未执行且未来的机会。严格沿用主人格，结合当前当地时间、计划时段及背景，安排不同的角色日常片段，写出角色正在做什么、因何自然想到联系人及关心方式。可演绎角色自身地点与活动，但不能编造用户现实近况。尽量为 scheduled_times 中每个时段安排一个机会，并在每项中返回对应的零起始 index；计划时间必须使用对应时段，不要自行创造时间；不得与 protected_topics 或彼此重复。','local_date':local_now.date().isoformat(),'local_time':local_now.isoformat(),'scheduled_times':[x.isoformat() for x in slots],'daily_target':target_count,'already_accounted':already_counted,'requested_count':len(slots),'protected_topics':protected_topics,'future_plan':[r for r in previous if r['status']=='PENDING'],'recent_messages':messages,'optional_memory':memory_text,'weather_facts':weather_text},ensure_ascii=False,default=str)
            text=await self.call_model(prompt,umo); data=parse_json_object(text)
            if not isinstance(data,dict) or not isinstance(data.get('opportunities'),list): raise ValueError('invalid_plan')
            future=[]; local=self.local_now(umo); used_indexes=set()
            for row_i,row in enumerate(data['opportunities'][:len(slots)]):
                if not isinstance(row,dict): continue
                try: idx=int(row.get('index',row_i))
                except (TypeError,ValueError): continue
                if idx<0 or idx>=len(slots) or idx in used_indexes: continue
                used_indexes.add(idx)
                at=slots[idx].timestamp()
                if at<=time.time(): continue
                future.append({'planned_at':at,'expires_at':at+max(10,min(240,int(row.get('expires_minutes',45))))*60,'topic':row.get('topic',''),'rationale':row.get('rationale',''),'draft':row.get('draft',''),'_slot_index':idx})
            future=deduplicate_opportunities(future,protected_topics)
            fill_attempted=False
            used_indexes={int(r['_slot_index']) for r in future if '_slot_index' in r}
            missing_slots=[{'index':i,'planned_at':slot.isoformat()} for i,slot in enumerate(slots) if i not in used_indexes]
            missing_count=len(missing_slots)
            if missing_count:
                fill_attempted=True
                fill_prompt=json.dumps({'instruction':RULES,'task':f'只补足缺少的 {missing_count} 个未来联系机会，尽量覆盖 missing_slots；每项须有不同主题及主人格场景、自然想到联系人缘由。不可重复或编造用户近况。','missing_slots':missing_slots,'used_topics':protected_topics+[r['topic'] for r in future],'recent_messages':messages,'weather_facts':weather_text,'optional_memory':memory_text},ensure_ascii=False,default=str)
                try:
                    fill_data=parse_json_object(await self.call_model(fill_prompt,umo))
                    if not isinstance(fill_data,dict) or not isinstance(fill_data.get('opportunities'),list): raise ValueError('invalid_fill_plan')
                    fill_rows=[]
                    for row_i,row in enumerate(fill_data['opportunities'][:missing_count]):
                        if not isinstance(row,dict): continue
                        try: idx=int(row.get('index',missing_slots[row_i]['index']))
                        except (TypeError,ValueError,IndexError): continue
                        if idx<0 or idx>=len(slots): continue
                        at=slots[idx].timestamp()
                        if at<=time.time(): continue
                        fill_rows.append({'planned_at':at,'expires_at':at+max(10,min(240,int(row.get('expires_minutes',45))))*60,'topic':row.get('topic',''),'rationale':row.get('rationale',''),'draft':row.get('draft',''),'_slot_index':idx})
                    future=deduplicate_opportunities(future+fill_rows,protected_topics)
                except Exception as fill_exc:
                    logger.info('plan adjustment fill pass failed (%s)',type(fill_exc).__name__)
            if not future:
                self.storage.audit(umo,'adjustment','SKIPPED','model_returned_no_future_opportunities'); return
            for row in future: row.pop('_slot_index',None)
            saved=self.storage.save_plan(umo,local.date().isoformat(),future,str(data.get('summary','')),expected_generation=generation)
            if saved is None:
                self.storage.audit(umo,'adjustment','CANCELLED','user_interrupted_during_adjustment'); return
            self.storage.audit(umo,'adjustment','SAVED','jev_threshold_reached' if len(future)>=len(slots) else f'jev_threshold_underfilled_{len(slots)-len(future)}')
        except asyncio.CancelledError: pass
        except Exception as exc: self.storage.audit(umo,'adjustment','FAILED','plan_adjustment_error')
    def _schedule_plan_retry(self,umo,plan_date,reason):
        local=self.local_now(umo)
        deadline=datetime.combine(local.date(),datetime.strptime('22:00','%H:%M').time(),local.tzinfo).timestamp()
        old=self.storage.get_retry(umo,plan_date)
        attempts=int(old['attempts']) if old else 0
        delay=(5,15,30)[min(attempts,2)]*60
        now=time.time()
        next_retry=now+delay
        if next_retry>=deadline:
            next_retry=deadline
        self.storage.schedule_retry(umo,plan_date,next_retry,deadline,reason)

    async def ensure_daily_plan(self,umo,now=None,local=None):
        now=time.time() if now is None else float(now)
        local=local or self.local_now(umo)
        if not self.allowed(umo): return None
        day=local.date().isoformat()
        if self.storage.has_plan(umo,day): return None
        hh,mm=(int(v) for v in self.config.get('daily_plan_time','07:30').split(':'))
        if (local.hour,local.minute)<(hh,mm) or local.hour>=22: return None
        retry=self.storage.get_retry(umo,day)
        if retry and (now<retry['next_retry'] or now>=retry['deadline']): return None
        # Missed 07:30 or a prior provider failure: generate only slots remaining today.
        return await self.generate_plan(umo)

    async def start(self):
        self.storage.recover(); self.running=True
        while self.running:
            try:
                now=time.time()
                # Generate missing plans at startup/recovery; a valid empty plan is persisted too.
                for contact_row in self.storage.list_contacts(enabled_only=True):
                    umo=contact_row['umo']
                    await self.ensure_daily_plan(umo,now=now)
                for row in self.storage.due(now): await self.deliver(row)
            except Exception: logger.exception('planner tick failed')
            await asyncio.sleep(10)
    async def stop(self):
        self.running=False
        for task in self._tasks.values(): task.cancel()
    async def deliver(self,row):
        if not self.config.get('auto_send',True): return
        # Claim before model work: concurrent scheduler ticks or duplicate entry points
        # must not evaluate and deliver the same opportunity twice.
        claimed=self.storage.claim(row['opportunity_id'], now=time.time())
        if not claimed:
            return
        row=claimed
        umo=row['umo']
        if not self.allowed(umo):
            self.storage.finish_as_rule_skip(row['opportunity_id'],'not_whitelisted'); self.storage.audit(umo,'delivery','SKIPPED_RULE','not_whitelisted',row['opportunity_id']); return
        now=self.local_now(umo); quiet=str(self.config.get('quiet_period','22:00-07:30'))
        if in_period(now,quiet):
            self.storage.finish_as_rule_skip(row['opportunity_id'],'quiet_hours'); self.storage.audit(umo,'delivery','SKIPPED_RULE','quiet_hours',row['opportunity_id']); return
        contact=self.storage.get_contact(umo) or {}
        policy=normalize_unanswered_policy(self.config.get('unanswered_policy','pause'))
        unanswered=int(contact.get('unanswered',0))
        max_count=daily_limit(contact.get('frequency','balanced'))
        if policy=='progressive': max_count=max(1,max_count//(unanswered+1))
        gate=self.storage.evaluation_gate(row['opportunity_id'],umo,max_count,max(0,int(self.config.get('min_interval_minutes',20)))*60,time.time(),int(self.config.get('unanswered_limit',3)),policy)
        if gate:
            self.storage.finish_as_rule_skip(row['opportunity_id'],gate)
            self.storage.audit(umo,'delivery','SKIPPED_RULE',gate,row['opportunity_id']); return
        messages=await self.history(umo)
        prompt=json.dumps({'instruction':RULES,'task':'判断这个计划机会现在是否适合发出。结合最新对话，若用户已解决、近期主动聊过、没有可信话题或不宜打扰，返回skip。严格返回JSON：{"decision":"send|skip","reason_code":"...","evidence":"简短依据","text":"发送正文；skip为空"}','contact_preferred_name':contact.get('display_name') or '', 'addressing_instruction':'若提供专属称呼，主动消息自然使用该称呼，不要把它当作用户真实姓名以外的信息。', 'opportunity':{'topic':row['topic'],'rationale':row['rationale'],'draft':row['draft']},'recent_messages':messages,'local_now':now.isoformat(),'optional_memory':(await self.recall_memory(umo,{k:(self.storage.get_contact(umo) or {}).get(k,'') for k in ('user_id','bot_id','platform')},'拟发送话题'))[0],'weather_facts':(await self.weather.get(self.config.get('weather_city','广州')))[0]},ensure_ascii=False)
        try:
            answer=parse_json_object(await self.call_model(prompt,umo))
            decision=answer.get('decision')
            if decision=='skip':
                self.storage.finish_as_rule_skip(row['opportunity_id'],str(answer.get('reason_code') or 'model_skip'))
                self.storage.audit(umo,'delivery','SKIPPED_RULE',str(answer.get('reason_code') or 'model_skip'),row['opportunity_id']); return
            text=str(answer.get('text') or '').strip()
            if decision!='send' or not text:
                self.storage.finish_as_rule_skip(row['opportunity_id'],'model_invalid_decision')
                self.storage.audit(umo,'delivery','MODEL_ERROR','model_invalid_decision',row['opportunity_id']); return
        except asyncio.TimeoutError:
            retry=self.storage.retry_model_timeout(row['opportunity_id'], now=time.time(), max_attempts=3)
            status='RETRY_WAIT' if retry.get('retry') else ('CANCELLED' if retry.get('status')=='CANCELLED' else ('EXPIRED' if retry.get('reason')=='model_timeout_retry_expired' else 'MODEL_ERROR'))
            self.storage.audit(umo,'delivery',status,retry.get('reason','model_timeout'),row['opportunity_id'])
            return
        except Exception as exc:
            reason='model_empty_output' if isinstance(exc,ModelEmptyOutput) else ('model_invalid_json' if isinstance(exc,(ModelInvalidJson,json.JSONDecodeError)) else ('model_invalid_structure' if isinstance(exc,ModelInvalidStructure) else ('provider_unavailable' if isinstance(exc,ModelProviderError) else 'model_call_error' if isinstance(exc,ModelCallError) else 'model_error'))) 
            self.storage.finish_as_rule_skip(row['opportunity_id'],reason)
            self.storage.audit(umo,'delivery','MODEL_ERROR',reason,row['opportunity_id']); return
        zone=now.tzinfo; local_date=now.date(); day_start=datetime.combine(local_date,datetime.min.time(),zone).timestamp(); day_end=(datetime.combine(local_date,datetime.min.time(),zone)+timedelta(days=1)).timestamp()
        max_count=daily_limit(contact.get('frequency','balanced')); policy=normalize_unanswered_policy(self.config.get('unanswered_policy','pause')); unanswered=int(contact.get('unanswered',0))
        if policy=='progressive': max_count=max(1,max_count//(unanswered+1))
        min_interval=max(0,int(self.config.get('min_interval_minutes',20)))*60
        attempt,reason=self.storage.reserve_delivery(row['opportunity_id'],umo,day_start,day_end,max_count,min_interval,time.time(),int(self.config.get('unanswered_limit',3)),policy)
        if not attempt:
            self.storage.finish_as_rule_skip(row['opportunity_id'],reason)
            self.storage.audit(umo,'delivery','SKIPPED_RULE',reason,row['opportunity_id']); return
        cid=None
        try:
            mgr=getattr(self.context,'_conversation_manager',None) or getattr(self.context,'conversation_manager',None)
            cid=await mgr.get_curr_conversation_id(umo) if mgr else None
            raw=await asyncio.wait_for(send_text(self.context,umo,text),timeout=max(1,int(self.config.get('delivery_timeout_seconds',30))))
            receipt=message_id(raw)
            if raw is False:
                self.storage.finish(row['opportunity_id'],'SEND_FAILED','platform_explicit_failure')
                self.storage.audit(umo,'delivery','SEND_FAILED','platform_explicit_failure',row['opportunity_id']); return
            if receipt is None:
                self.storage.finish(row['opportunity_id'],'DELIVERY_UNKNOWN','platform_receipt_unavailable')
                self.storage.audit(umo,'delivery','DELIVERY_UNKNOWN','platform_receipt_unavailable',row['opportunity_id']); return
            self.storage.finish(row['opportunity_id'],'SENT_CONFIRMED','platform_message_id',receipt)
            self.storage.audit(umo,'delivery','SENT_CONFIRMED','platform_message_id',row['opportunity_id'])
            await self._write_history(umo,cid,text,attempt)
        except asyncio.TimeoutError:
            self.storage.finish(row['opportunity_id'],'DELIVERY_UNKNOWN','platform_timeout')
            self.storage.audit(umo,'delivery','DELIVERY_UNKNOWN','platform_timeout',row['opportunity_id'])
        except Exception as exc:
            status=getattr(exc,'status',None) or getattr(exc,'status_code',None)
            outcome='SEND_FAILED' if isinstance(status,int) and 400<=status<500 and status!=408 else 'DELIVERY_UNKNOWN'
            reason='platform_explicit_failure' if outcome=='SEND_FAILED' else 'platform_transport_uncertain'
            self.storage.finish(row['opportunity_id'],outcome,reason)
            self.storage.audit(umo,'delivery',outcome,reason,row['opportunity_id'])
    async def _write_history(self,umo,cid,text,attempt):
        try:
            if not cid: raise RuntimeError('conversation_missing')
            writer=await self.context.conversation_manager.create_event_writer(conversation_id=cid,unified_msg_origin=umo)
            await asyncio.wait_for(writer.append_message({'role':'assistant','content':text},event_id='miss:'+attempt),timeout=10)
        except Exception:
            self.storage.audit(umo,'history','FAILED','history_write_failed')
    async def preview(self,umo):
        result=await self.generate_plan(umo,preview=True)
        if result.get('status')!='PREVIEW' or not result.get('items'):
            return result
        now=time.time()
        self._previews={k:v for k,v in self._previews.items() if v['expires_at']>now}
        self._previews={k:v for k,v in self._previews.items() if v['umo']!=umo}
        token=uuid.uuid4().hex
        result['preview_token']=token
        result['replaceable_count']=sum(1 for r in self.storage.list_plan(umo,result['plan_date']) if r['status']=='PENDING' and r.get('planned_at',0)>now)
        result['preserved_count']=sum(1 for r in self.storage.list_plan(umo,result['plan_date']) if not (r['status']=='PENDING' and r.get('planned_at',0)>now))
        self._previews[token]={'umo':umo,'plan_date':result['plan_date'],'generation':int(result['generation']),'plan_revision':int(result.get('plan_revision',0)),'items':result['items'],'summary':result.get('summary',''),'target_count':result.get('target_count',0),'accounted_count':result.get('accounted_count',0),'requested_count':result.get('requested_count',0),'shortfall':result.get('shortfall',0),'expires_at':now+600}
        return result
    async def apply_preview(self,umo,token):
        async with self.lock(umo):
            payload=self._previews.pop(str(token or ''),None)
            if not payload or payload['umo']!=umo: return {'status':'REJECTED','reason':'preview_expired_or_invalid'}
            now=time.time(); local=self.local_now(umo)
            if payload['expires_at']<=now: return {'status':'REJECTED','reason':'preview_expired'}
            if local.date().isoformat()!=payload['plan_date']: return {'status':'REJECTED','reason':'plan_date_changed'}
            if not self.allowed(umo): return {'status':'REJECTED','reason':'not_whitelisted'}
            contact=self.storage.get_contact(umo) or {}
            if self.storage.plan_revision(umo,payload['plan_date'])!=payload['plan_revision']:
                return {'status':'REJECTED','reason':'plan_changed_after_preview'}
            if int(contact.get('generation',0))!=payload['generation']:
                self.storage.audit(umo,'preview_apply','CANCELLED','user_interrupted_after_preview')
                return {'status':'REJECTED','reason':'user_message_after_preview'}
            items=[r for r in payload['items'] if float(r.get('planned_at',0))>now and float(r.get('expires_at',0))>now]
            if not items: return {'status':'REJECTED','reason':'preview_slots_expired'}
            before=self.storage.list_plan(umo,payload['plan_date'])
            preserved=sum(1 for r in before if not (r['status']=='PENDING' and r.get('planned_at',0)>now))
            try:
                saved=self.storage.save_plan(umo,payload['plan_date'],items,payload['summary'],now=now,expected_generation=payload['generation'],expected_revision=payload['plan_revision'],return_details=True)
            except PlanRevisionConflict:
                self.storage.audit(umo,'preview_apply','CANCELLED','plan_changed_after_preview')
                return {'status':'REJECTED','reason':'plan_changed_after_preview'}
            if saved is None:
                self.storage.audit(umo,'preview_apply','CANCELLED','user_message_after_preview')
                return {'status':'REJECTED','reason':'user_message_after_preview'}
            self.storage.audit(umo,'preview_apply','APPLIED','admin_confirmed_replacement')
            return {'status':'APPLIED','plan_date':payload['plan_date'],'scheduled_count':len(items),'target_count':payload['target_count'],'shortfall':max(payload['shortfall'],payload['requested_count']-len(items)),'preserved_count':saved['preserved_count'],'revision':saved['revision']}
