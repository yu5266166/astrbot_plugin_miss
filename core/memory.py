import asyncio, json, sys
from .schedule import split_umo


class MemoryCompanionBridge:
    """Use MemoryCompanion by default; use a per-contact LivingMemory grant if configured.

    LivingMemory grants are deliberately per-contact because its background
    grants are bound to one UMO and persona. The grant itself is never logged.
    """
    LIVINGMEMORY_ID='lxfight/astrbot_plugin_livingmemory'
    NAME='astrbot_plugin_memory_companion'
    def __init__(self, context, config, contacts=None):
        self.context, self.config, self.contacts = context, config, contacts

    def _max_chars(self):
        return max(100,min(6000,int(self.config.get('memory_max_chars',1800))))

    def _grant_for(self, umo):
        value = self.config.get('livingmemory_grants', self.config.get('livingmemory_grant', ''))
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return '', ''
            if value.startswith(('{', '[', '"')):
                try:
                    value = json.loads(value)
                except ValueError:
                    return '', 'livingmemory_invalid_mapping'
            if isinstance(value, str):
                # LivingMemory validates the grant's bound origin/persona on every read.
                # A single admin-issued grant is therefore safe to try for the selected
                # contact; a mismatched contact is rejected by LivingMemory and falls back.
                return value.strip(), ''
        if not isinstance(value, dict):
            return '', 'livingmemory_invalid_mapping'
        grant = next((v for k, v in value.items() if str(k).strip() == umo), '')
        if not isinstance(grant, str):
            return '', 'livingmemory_invalid_mapping'
        return grant.strip(), ''

    async def _livingmemory(self, umo, grant):
        registry=getattr(self.context,'service',None)
        require=getattr(registry,'require',None)
        if not callable(require): return '', 'livingmemory_service_unavailable'
        try:
            async with asyncio.timeout(max(.05,float(self.config.get('memory_timeout_seconds',5)))):
                service=await require(self.LIVINGMEMORY_ID,'memory-recall',timeout=0)
                hits=await service.recent(grant=grant,origin=umo,
                    limit=max(1,min(20,int(self.config.get('memory_count',6)))))
            if not isinstance(hits,list): return '', 'livingmemory_invalid_response'
            texts=[]; remaining=self._max_chars()
            for hit in hits or []:
                text=hit.get('text','') if isinstance(hit,dict) else ''
                if not isinstance(text,str) or not text.strip(): continue
                text=text.strip()[:remaining]
                if text: texts.append(text); remaining-=len(text)
                if remaining<=0: break
            return '\n'.join(texts),'livingmemory_ok'
        except TimeoutError: return '', 'livingmemory_timeout'
        except PermissionError: return '', 'livingmemory_permission_denied'
        except Exception as exc:
            # Error details may contain provider information; expose only a stable class.
            return '', 'livingmemory_unavailable'

    async def recall(self,umo,identity,query):
        if not self.config.get('memory_enabled',False): return '', 'memory_disabled'
        if split_umo(umo)[1]!='FriendMessage': return '', 'memory_scope_denied'
        grant, lm_reason = self._grant_for(umo)
        if grant:
            lm_text, lm_reason = await self._livingmemory(umo, grant)
            if lm_reason == 'livingmemory_ok':
                return lm_text, lm_reason
        try:
            mc_text, mc_reason = await self._recall_memory_companion(umo, identity, query)
        except Exception:
            mc_text, mc_reason = '', 'memory_bridge_error'
        if mc_reason == 'memory_ok':
            mc_reason = 'memorycompanion_fallback' if lm_reason else 'memorycompanion_ok'
        return mc_text, f'{lm_reason};{mc_reason}' if lm_reason else mc_reason

    async def _recall_memory_companion(self,umo,identity,query):
        getter=getattr(self.context,'get_registered_star',None); metadata=getter(self.NAME) if getter else None
        if metadata is None or not getattr(metadata,'activated',True): return '', 'memory_plugin_unavailable'
        plugin=getattr(metadata,'star_cls',None); service=getattr(plugin,'service',None) if plugin else None
        if not service or getattr(plugin,'terminated',False): return '', 'memory_plugin_disabled'
        cfg=getattr(service,'config',None); bool_get=getattr(cfg,'bool',None)
        if callable(bool_get) and (not bool_get('private_companion_bridge.enabled',True) or not bool_get('memory_injection.enabled',True)): return '', 'memory_bridge_disabled'
        module=sys.modules.get(type(plugin).__module__); bridge_fn=getattr(module,'get_memory_companion_bridge',None) if module else None
        bridge=bridge_fn() if callable(bridge_fn) else getattr(plugin,'memory_companion',None)
        compose=getattr(bridge,'compose_context',None) if bridge else getattr(service,'bridge_compose_context',None)
        if not callable(compose): return '', 'memory_bridge_unavailable'
        fields={k:identity.get(k) for k in ('user_id','bot_id','platform')}
        resolver=getattr(getattr(self.context,'persona_manager',None),'resolve_selected_persona',None)
        if not all(fields.values()) or not callable(resolver): return '', 'memory_identity_unavailable'
        try:
            async with asyncio.timeout(max(.05,float(self.config.get('memory_timeout_seconds',5)))):
                persona_id,_,_=await resolver(umo=umo,platform_name=fields['platform'])
                if not persona_id: return '', 'memory_persona_unavailable'
                session={**fields,'session_id':umo,'scope':'private','group_id':'','persona_id':persona_id,'message_text':query,'strict_session_only':True}
                normalize=getattr(service,'session_context_from_bridge',None); allowed=getattr(service,'_scope_feature_enabled',None)
                if callable(normalize) and callable(allowed) and not await asyncio.to_thread(lambda: allowed(normalize(session),'recall')): return '', 'memory_permission_denied'
                max_chars=self._max_chars()
                result=await compose(query=query,top_k=max(1,min(25,int(self.config.get('memory_count',6)))),max_chars=max_chars,session_context=session)
                return (result[:max_chars] if isinstance(result,str) else ''),'memory_ok'
        except TimeoutError: return '', 'memory_timeout'
        except PermissionError: return '', 'memory_permission_denied'
        except Exception: return '', 'memory_bridge_error'
