import asyncio, re, time
from collections import Counter
from contextlib import suppress
from pathlib import Path
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.api.web import json_response, request
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
from .core.storage import MissStorage
from .core.service import CompanionService
from .core.schedule import daily_limit, contact_pause, reply_policy
def flatten_config(value):
    """Accept AstrBot's flat runtime config and nested section-shaped configs."""
    if not isinstance(value,dict): return {}
    out={}
    def walk(node):
        for key,item in node.items():
            if key in {'type','description','items','default','options','_special'}:
                continue
            if isinstance(item,dict):
                if key == 'livingmemory_grants' and 'type' not in item:
                    out[key] = item
                    continue
                # Schema descriptors carry defaults/options; runtime sections carry values.
                if item.get('type')=='object' and isinstance(item.get('items'),dict):
                    walk(item['items'])
                elif 'type' in item and ('default' in item or 'items' in item):
                    if 'default' in item: out[key]=item['default']
                else:
                    walk(item)
            else:
                out[key]=item
    walk(value); return out

@register('astrbot_plugin_miss','黎漫漫','我想你了（主动消息）','2.0.18')
class MissStar(Star):
    def __init__(self,context:Context,config:dict):
        super().__init__(context); self.context=context; self.config=flatten_config(config or {})
        self.storage=MissStorage(Path(get_astrbot_plugin_data_path())/'astrbot_plugin_miss'/'miss.db')
        self.service=CompanionService(context,self.config,self.storage); self.task=None
        routes=[
            ('status',self.api_status,'GET'),('plan',self.api_plan,'GET'),
            ('preview',self.api_preview,'POST'),('preview/apply',self.api_preview_apply,'POST'),('contact',self.api_contact,'POST'),
            ('contacts',self.api_contacts,'GET'),('contacts/options',self.api_contact_options,'GET'),
            ('contacts/add',self.api_contact_add,'POST'),('contacts/remove',self.api_contact_remove,'POST'),
            ('memory/check',self.api_memory_check,'POST'),
            ('audits',self.api_audits,'GET')]
        for suffix,handler,method in routes:
            context.register_web_api('/astrbot_plugin_miss/'+suffix,handler,[method],'我想你了主动消息管理')

    async def initialize(self):
        for umo in self.config.get('private_whitelist_umos') or []:
            if isinstance(umo,str) and umo.split(':',2)[1:2]==['FriendMessage']:
                if not self.storage.get_contact(umo):
                    self.storage.ensure_contact(umo,self.config.get('default_frequency','均衡（最多7次）'),in_whitelist=True)
        self.storage.recover()
        self.storage.roll_days()
        if self.config.get('enabled', True):
            self.task = asyncio.create_task(self.service.start(recover=False))

    async def terminate(self):
        await self.service.stop()
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task

    @staticmethod
    def _authorized():
        return bool(request.username)

    @staticmethod
    def _private_umo(umo):
        return isinstance(umo,str) and len(umo.split(':',2))==3 and umo.split(':',2)[1]=='FriendMessage'

    async def _private_session_options(self):
        mgr=getattr(self.context,'_conversation_manager',None) or getattr(self.context,'conversation_manager',None)
        if not mgr or not hasattr(mgr,'get_filtered_conversations'): return []
        found={}; page=1
        while page<=50:
            conversations,total=await mgr.get_filtered_conversations(page=page,page_size=100,include_history=False,message_types=['FriendMessage'],group_by_session=True)
            for conv in conversations:
                umo=str(getattr(conv,'user_id','') or '')
                if not self._private_umo(umo): continue
                title=str(getattr(conv,'title','') or '')
                session=umo.rsplit(':',1)[-1]
                found[umo]={'umo':umo,'title':title or '私聊','platform':umo.split(':',1)[0],'user_id':session,'masked_id':('…'+session[-4:] if len(session)>4 else session)}
            if page*100>=int(total): break
            page+=1
        return sorted(found.values(),key=lambda row:(row['title'],row['platform'],row['umo']))

    def _reply_status(self, contact):
        policy, limit = reply_policy(self.config)
        reason = contact_pause(contact, self.config)
        return {'enabled': bool(contact['enabled']), 'unanswered': contact['unanswered'],
                'unanswered_date': contact['unanswered_date'],
                'timezone': str(self.storage.local_time(contact,time.time()).tzinfo),
                'last_inbound': contact['last_inbound'],
                'last_confirmed_at': self.storage.last_confirmed_at(contact['umo']),
                'unanswered_policy': policy, 'unanswered_limit': limit,
                'paused': bool(reason), 'pause_reason': reason}

    def _weather(self, umo):
        city = str(self.config.get('weather_city', '广州') or '').strip()
        state = self.service.weather_reasons.get(umo, 'weather_pending') if city else 'weather_not_configured'
        return city, state

    def _listed_contact(self, umo):
        contact = self.storage.get_contact(umo) if self._private_umo(umo) else None
        return contact if contact and contact.get('in_whitelist') else None

    async def api_status(self):
        if not self._authorized(): return json_response({'error':'authentication_required'},status_code=403)
        contacts=self.storage.list_contacts()
        totals=Counter()
        waiting=0
        for contact in contacts:
            day=contact['unanswered_date']
            rows=self.storage.list_plan(contact['umo'],day)
            totals.update(r['status'] for r in rows)
            retry=self.storage.get_retry(contact['umo'],day)
            if retry:
                local=self.storage.local_time(contact,time.time())
                waiting+=self.service.visible_plan_state(contact,local,rows,retry) in ('RETRY_WAIT','RETRY_DUE')
        selected_umo=str(request.query.get('umo') or '')
        selected = next((c for c in contacts if c['umo'] == selected_umo), None)
        if selected_umo and not selected:
            return json_response({'error':'not_whitelisted'}, status_code=400)
        city, weather = self._weather(selected_umo)
        selected_memory = self.service.public_memory_connection(selected_umo) if selected else self.service.public_memory_connection()
        return json_response({'enabled':bool(self.config.get('enabled',True)),'auto_send':bool(self.config.get('auto_send',True)),
            'whitelist_count':len(contacts),'enabled_contacts':sum(bool(c['enabled']) for c in contacts),
            'today_opportunities':sum(totals.values()),
            'today_sent':totals['SENT_CONFIRMED']+totals['SENDING']+totals['DELIVERY_UNKNOWN'],
            'today_confirmed':totals['SENT_CONFIRMED'],'today_unknown':totals['DELIVERY_UNKNOWN'],
            'today_sending':totals['SENDING'],
            'paused_contacts':sum(bool(contact_pause(c, self.config)) for c in contacts),
            'selected_contact':self._reply_status(selected) if selected else None,
            'contacts_waiting_retry':waiting,
            'delivery_mode':'active' if self.config.get('auto_send',True) else 'preview_only',
            'jev_enabled':bool(self.config.get('jev_enabled',True)),
            'weather_city':city,
            'weather_status':weather,
            'selected_umo':self.storage.safe_hash(selected_umo) if selected_umo else '',
            'memory_connection':selected_memory})

    async def api_memory_check(self):
        if not self._authorized(): return json_response({'error':'authentication_required'},status_code=403)
        data = await request.json(default={})
        umo = str(data.get('umo') or '') if isinstance(data,dict) else ''
        result = await self.service.check_memory(umo)
        return json_response({**result, 'contact_key': self.storage.safe_hash(umo)}, status_code=400 if 'error' in result else 200)

    async def api_plan(self):
        if not self._authorized(): return json_response({'error':'authentication_required'},status_code=403)
        umo=str(request.query.get('umo') or '')
        contact = self._listed_contact(umo)
        if not contact: return json_response({'error':'not_whitelisted'},status_code=400)
        now=self.service.local_now(umo); rows=self.storage.list_plan(umo,now.date().isoformat())
        for row in rows: row.pop('draft',None); row['umo']=self.storage.safe_hash(umo)
        public_contact={k:contact.get(k) for k in ('frequency','timezone','last_sent','last_jev','display_name')}
        public_contact.update(self._reply_status(contact))
        plan_date=now.date().isoformat(); retry=self.storage.get_retry(umo,plan_date)
        mode=contact.get('frequency','均衡'); target_count=daily_limit(mode)
        accounted_count=self.service._counted_opportunities(rows)
        plan_state=self.service.visible_plan_state(contact,now,rows,retry)
        plan_diagnostics=self.service.public_model_diagnostics(umo,'plan')
        if plan_state=='SAVED' and plan_diagnostics.get('underfill_reason')=='duplicate_topic_filtered':
            plan_state='SAVED_UNDERFILLED'
        counts=Counter(r['status'] for r in rows)
        public_contact.update(daily_confirmed=counts['SENT_CONFIRMED'],daily_unknown=counts['DELIVERY_UNKNOWN'],
            daily_sending=counts['SENDING'],daily_sent=counts['SENT_CONFIRMED']+counts['SENDING']+counts['DELIVERY_UNKNOWN'])
        public_contact['frequency']=contact.get('frequency','均衡')
        pending_count=sum(1 for r in rows if r.get('status')=='PENDING' and r.get('expires_at',0)>now.timestamp())
        shortfall=max(0,target_count-accounted_count-pending_count)
        public_retry={'next_retry_at':retry['next_retry'],'last_reason':retry['last_reason'],'attempts':retry['attempts']} if retry else None
        return json_response({'date':plan_date,'umo':self.storage.safe_hash(umo),'opportunities':rows,'contact':public_contact,
            'daily_plan_time':self.service.plan_time().strftime('%H:%M'),
            'plan_state':plan_state,'retry':public_retry,'target_count':target_count,'accounted_count':accounted_count,'shortfall':shortfall,
            'underfill_reason':plan_diagnostics.get('underfill_reason',''),'memory_degradation':self.service.memory_reasons.get(umo,'not_checked'),'memory_connection':self.service.public_memory_connection(umo),'weather_degradation':self._weather(umo)[1],'model_diagnostics':plan_diagnostics,'adjustment_diagnostics':self.service.public_model_diagnostics(umo,'adjustment')})

    async def api_preview(self):
        if not self._authorized(): return json_response({'error':'authentication_required'},status_code=403)
        data=await request.json(default={}); umo=str(data.get('umo') or '') if isinstance(data,dict) else ''
        if not self.service.allowed(umo): return json_response({'error':'not_whitelisted'},status_code=400)
        result=await self.service.preview(umo)
        return json_response({**result, 'timezone':str(self.service.local_now(umo).tzinfo), 'contact_key': self.storage.safe_hash(umo)})

    async def api_preview_apply(self):
        if not self._authorized(): return json_response({'error':'authentication_required'},status_code=403)
        data=await request.json(default={}); umo=str(data.get('umo') or '') if isinstance(data,dict) else ''; token=str(data.get('preview_token') or '') if isinstance(data,dict) else ''
        if not self.service.allowed(umo): return json_response({'error':'not_whitelisted'},status_code=400)
        result=await self.service.apply_preview(umo,token)
        return json_response({**result, 'contact_key': self.storage.safe_hash(umo)})

    async def api_contacts(self):
        if not self._authorized(): return json_response({'error':'authentication_required'},status_code=403)
        rows=[]
        for contact in self.storage.list_contacts():
            umo=contact['umo']; identity=umo.rsplit(':',1)[-1]
            rows.append({'umo':umo,'contact_key':self.storage.safe_hash(umo),'display_name':contact.get('display_name') or '',
                'user_id':identity,'masked_id':'…'+identity[-4:] if len(identity)>4 else identity,
                'platform':contact.get('platform') or umo.split(':',1)[0],
                'enabled':bool(contact.get('enabled')),'frequency':contact.get('frequency','均衡')})
        return json_response(rows)

    async def api_contact_options(self):
        if not self._authorized(): return json_response({'error':'authentication_required'},status_code=403)
        return json_response(await self._private_session_options())

    def _invalidate_changed_plan(self,umo,before):
        after=self.storage.get_contact(umo) or {}
        if before and any(before.get(key)!=after.get(key) for key in ('frequency','enabled','timezone')):
            self.storage.cancel_pending_for_contact(umo,'contact_options_changed',stale_plan=True)

    async def api_contact_add(self):
        if not self._authorized(): return json_response({'error':'authentication_required'},status_code=403)
        data=await request.json(default={}); data=data if isinstance(data,dict) else {}
        umo=str(data.get('umo') or '')
        if not self._private_umo(umo): return json_response({'error':'private_session_required'},status_code=400)
        valid={row['umo']:row for row in await self._private_session_options()}
        if umo not in valid: return json_response({'error':'private_session_not_found'},status_code=400)
        frequency=data.get('frequency') or self.config.get('default_frequency','均衡（最多7次）')
        try:
            before=self.storage.get_contact(umo)
            name=str(data.get('display_name') or '').strip()[:40]
            self.storage.set_contact_options(umo,frequency=frequency,display_name=name or valid[umo]['title'],enabled=True,in_whitelist=True)
            self._invalidate_changed_plan(umo,before)
        except ValueError: return json_response({'error':'invalid_contact_options'},status_code=400)
        return json_response({'ok':True})

    async def api_contact(self):
        if not self._authorized(): return json_response({'error':'authentication_required'},status_code=403)
        data=await request.json(default={}); data=data if isinstance(data,dict) else {}; umo=str(data.get('umo') or '')
        contact=self.storage.get_contact(umo)
        if not self._private_umo(umo) or not contact or not contact.get('in_whitelist'):
            return json_response({'error':'not_whitelisted'},status_code=400)
        before=dict(contact)
        try:
            self.storage.set_contact_options(umo,frequency=data.get('frequency'),enabled=data.get('enabled'),timezone=data.get('timezone'),
                preference=data.get('preference'),display_name=str(data.get('display_name', before.get('display_name')) or '').strip()[:40])
        except ValueError: return json_response({'error':'invalid_contact_options'},status_code=400)
        self._invalidate_changed_plan(umo,before)
        saved=self.storage.get_contact(umo) or {}
        return json_response({'ok':True,'contact':{'display_name':saved.get('display_name'),'frequency':saved.get('frequency'),'enabled':bool(saved.get('enabled'))}})

    async def api_contact_remove(self):
        if not self._authorized(): return json_response({'error':'authentication_required'},status_code=403)
        data=await request.json(default={}); umo=str(data.get('umo') or '') if isinstance(data,dict) else ''
        if not self._private_umo(umo): return json_response({'error':'private_session_required'},status_code=400)
        self.storage.set_whitelisted(umo,False)
        self.config['private_whitelist_umos']=[x for x in (self.config.get('private_whitelist_umos') or []) if x!=umo]
        self.storage.cancel_pending_for_contact(umo, 'contact_removed', stale_plan=True)
        self.storage.audit(umo, 'contact', 'REMOVED', 'contact_removed')
        return json_response({'ok':True})

    async def api_audits(self):
        if not self._authorized(): return json_response({'error':'authentication_required'},status_code=403)
        umo=str(request.query.get('umo') or '')
        if umo and not self._listed_contact(umo):
            return json_response({'error':'not_whitelisted'}, status_code=400)
        rows = self.storage.audits(umo=umo or None)
        labels = {} if umo else {
            self.storage.safe_hash(c['umo']): c.get('display_name') or '…' + c['umo'].rsplit(':', 1)[-1][-4:]
            for c in self.storage.list_contacts()
        }
        for row in rows:
            identity = row.pop('umo_hash', '')
            if not umo:
                row['contact_label'] = labels.get(identity, '系统或已移除联系人')
            # Keep internal correlation IDs only in the local audit trail.
            if not re.fullmatch(r'threshold_(?:not_)?met|underfilled_[0-9]+|scheduled|preview', row.get('ref') or ''):
                row['ref'] = ''
        if request.query.get('scoped') == '1':
            return json_response({'contact_key': self.storage.safe_hash(umo) if umo else 'all', 'rows': rows})
        return json_response(rows)

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def on_private_message(self,event:AstrMessageEvent):
        try: await self.service.inbound(event)
        except Exception: logger.exception('private inbound processing failed')
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command('我想你了计划预览', alias={'我想您了计划预览'})
    async def preview_command(self,event:AstrMessageEvent,target:str=''):
        event.set_extra('miss_no_followup',True)
        if not event.is_admin() or not event.is_private_chat() or not self.service.allowed(target):
            yield event.plain_result('请在私聊中以管理员身份指定已加入白名单的目标 UMO。'); return
        result=await self.service.preview(target)
        note = {
            'no_remaining_slots': '今日已无可排时段', 'model_returned_empty_plan': '暂无合适的安排',
            'user_interrupted': '收到新消息，请重新预览', 'not_whitelisted': '联系人不可用',
            'model_timeout': '模型超时', 'model_invalid_json': '模型返回格式异常',
            'model_invalid_structure': '行程格式异常', 'model_empty_output': '模型未返回内容',
            'provider_unavailable': '模型不可用', 'provider_resolution_failed': '无法获取会话模型',
        }.get(result.get('reason'), '生成成功' if result.get('status') == 'PREVIEW' else '生成失败，请查看近期活动')
        yield event.plain_result(f"计划预览：{note}，{len(result.get('items',[]))} 个机会（未发送）")
