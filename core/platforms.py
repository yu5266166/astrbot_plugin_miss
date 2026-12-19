import re
from .schedule import split_umo
QQ_OFFICIAL={'qq_official','qq_official_webhook'}
def get_platform(context,umo):
    platform_id,_,_=split_umo(umo); getter=getattr(context,'get_platform_inst',None)
    return getter(platform_id) if getter and platform_id else None

def message_id(result):
    value=(result.get('message_id') or result.get('id')) if isinstance(result,dict) else (getattr(result,'message_id',None) or getattr(result,'id',None))
    return str(value) if isinstance(value,(int,str)) and not isinstance(value,bool) and str(value).strip() else None
async def send_text(context,umo,text):
    platform_id,_,sid=split_umo(umo); platform=get_platform(context,umo)
    if not platform: return False
    name=platform.meta().name
    if name in QQ_OFFICIAL:
        if not re.fullmatch(r'[A-Za-z0-9_-]+',sid): return False
        from botpy.http import Route
        # botpy's retry guard uses 2 to allow one request and stop its connection-reset recursion.
        return await platform.client.api._http.request(Route('POST','/v2/users/{openid}/messages',openid=sid),retry_time=2,json={'content':text,'msg_type':0})
    if name=='telegram': return await platform.client.send_message(chat_id=sid,text=text)
    if name=='aiocqhttp':
        if not sid.isascii() or not sid.isdecimal(): return False
        return await platform.bot.call_action('send_private_msg',user_id=int(sid),message=[{'type':'text','data':{'text':text}}])
    if name in ('wecom_ai_bot',): return False
    from astrbot.core.message.components import Plain
    from astrbot.core.message.message_event_result import MessageChain
    return await context.send_message(umo,MessageChain([Plain(text)]))
