let bridge;
async function api(){bridge=bridge||window.AstrBotPluginView||window.AstrBotPluginPage;if(!bridge)throw Error('AstrBot 页面接口未就绪');await bridge.ready();return bridge}
async function get(path,params={}){return (await api()).apiGet(path,params)}
async function post(path,body={}){return (await api()).apiPost(path,body)}
const $=id=>document.getElementById(id);let contacts=[],options=[],currentPreviewToken="",currentPreviewReplaceable=0,currentPreviewPreserved=0;
function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function time(v,zone){if(!v)return '—';return new Date(Number(v)*1000).toLocaleString('zh-CN',{timeZone:zone,month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'})}
let previewDay='',previewExpiry=0,loadingPlan=0,formalDay='';
function notice(text,bad=false){$('notice').textContent=text;$('notice').style.color=bad?'#d46e73':'#6b67dc'}
function modeOptions(selected){return [['少聊','少聊 · 目标4次'],['均衡','均衡 · 目标7次'],['多聊','多聊 · 目标12次'],['超多聊','超多聊 · 目标30次']].map(([v,l])=>`<option value="${v}" ${selected===v?'selected':''}>${l}</option>`).join('')}
let lastAuditScope=null, statusSeq=0, planSeq=0, auditSeq=0, memorySeq=0, contactsSeq=0;
function contactFor(umo){return contacts.find(c=>c.umo===umo)}
function contactName(c){
 if(!c)return '当前联系人';
 const name=c.display_name||c.masked_id;
 const same=contacts.filter(x=>(x.display_name||x.masked_id)===name);
 return same.length>1?`${name} · ${c.platform} ${c.masked_id} · ${c.contact_key.slice(-4)}`:name;
}
function verifyContact(umo,key){
 const expected=umo?contactFor(umo)?.contact_key:'';
 if((umo&&!expected)||key!==expected)throw Error('联系人信息不匹配，请刷新页面。');
}
function renderProgress(c,active=true){
 const el=$('reply-progress');
 el.className='reply-progress';
 if(!c){el.textContent=$('plan-contact').value?'暂时无法读取联系状态':'请选择联系人';return}
 const n=Number(c.unanswered), limit=Number(c.unanswered_limit), policy=c.unanswered_policy;
 let label='正常联系', tone='ok';
 let hint='未回复次数每日 00:00 重置，对方回复后立即清零。';
 if(c.pause_reason==='admin_paused'){label='管理员已暂停';tone='inactive';hint='需要管理员重新启用此联系人。'}
 else if(c.pause_reason==='quiet_request'){label='对方要求安静';tone='inactive';hint='对方要求暂时不要打扰，等待对方再次发言。'}
 else if(!active){label='主动消息已关闭';tone='inactive';hint='当前不会自动发送主动消息。'}
 else if(c.pause_reason==='unanswered_limit'){label='今日已暂停主动联系';tone='paused';hint='已达到今日未回复上限，对方回复后立即恢复，或于明日 00:00 自动重置。'}
 else if(policy==='progressive'){label='逐步降低联系频率'}
 else if(policy==='off'){label='不因未回复暂停'}
 else if(n>0 && n===limit-1)tone='near';
 el.className+=' '+tone;
 const name=contactName(contactFor($('plan-contact').value));
 const count=policy==='pause'?`${n} / ${limit}`:String(n);
 el.innerHTML=`<strong>${esc(name)} · ${label}</strong><span>今日连续未回复 <b>${count}</b> 次</span>
   ${policy==='pause'?`<progress aria-label="今日连续未回复" max="${limit}" value="${Math.min(n,limit)}"></progress>`:''}
   <div class="reply-times"><span>最近确认送达：${esc(time(c.last_confirmed_at,c.timezone))}</span><span>最近回复：${esc(time(c.last_inbound,c.timezone))}</span></div>
   <small>${hint}</small>`;
}
async function loadStatus(){
 const seq=++statusSeq, selected=$('plan-contact').value;
 try{
  const d=await get('status',selected?{umo:selected}:{});
  if(seq!==statusSeq||selected!==$('plan-contact').value)return;
  verifyContact(selected,d.selected_umo);
  renderProgress(d.selected_contact,d.enabled&&d.auto_send);
  $('autosend').textContent=d.auto_send?'已开启':'已关闭';
  $('enabled-tip').textContent=d.enabled?'插件运行中':'插件已停用';
  $('whitelist').textContent=`${d.whitelist_count} 位`;
  $('enabled-contacts').textContent=`${d.enabled_contacts} 位已启用`;
  $('today-plan').textContent=`${d.today_opportunities} 个`;
  $('today-sent').textContent=`确认送达 ${d.today_confirmed??0} · 投递未知 ${d.today_unknown??0} · 发送中 ${d.today_sending??0}`;
  $('enabled-contacts').textContent+=` · 暂停 ${d.paused_contacts??0} 位`;
  $('weather-city').textContent=d.weather_city||'已禁用';
  $('weather-state').textContent=reasonLabel(d.weather_status);
  $('weather-footer').textContent=d.weather_city?`天气数据：Open-Meteo · 配置城市：${d.weather_city}`:'天气已禁用（未配置城市）';
  $('state').textContent=d.enabled?'运行中':'已停用';
  $('memory-connection').textContent=memoryStatus(d.memory_connection);
  $('live-dot').style.background=d.enabled?'#35b98b':'#d77878';
  return d.selected_contact?.unanswered_date;
 }catch{
  if(seq!==statusSeq||selected!==$('plan-contact').value)return;
  renderProgress(null);
  for(const id of ['autosend','enabled-tip','whitelist','enabled-contacts','today-plan','today-sent','weather-city','weather-state','weather-footer'])$(id).textContent='—';
  $('state').textContent='状态读取失败';$('memory-connection').textContent='记忆插件：状态读取失败';$('live-dot').style.background='#d77878';
 }
}
function renderPlanContacts(){$('memory-result').textContent='';const el=$('plan-contact');const selected=el.value;el.innerHTML=contacts.length?contacts.map(c=>`<option value="${esc(c.umo)}">${esc(contactName(c))} · ${esc(c.platform)} ${c.enabled?'':'（已暂停）'}</option>`).join(''):'<option value="">请先添加私聊联系人</option>';if(contacts.some(c=>c.umo===selected))el.value=selected}
let cancelConfirmation=null;
function askConfirmation(title,text){
 if(cancelConfirmation)cancelConfirmation();
 const dialog=$('confirm-dialog');
 $('confirm-title').textContent=title;$('confirm-text').textContent=text;
 return new Promise(resolve=>{
  const finish=ok=>{
   if(cancelConfirmation!==cancel)return;
   cancelConfirmation=null;
   $('confirm-accept').onclick=$('confirm-cancel').onclick=dialog.oncancel=null;
   dialog.close();resolve(ok);
  };
  const cancel=()=>finish(false);
  cancelConfirmation=cancel;
  $('confirm-cancel').onclick=cancel;$('confirm-accept').onclick=()=>finish(true);
  dialog.oncancel=e=>{e.preventDefault();cancel()};
  dialog.showModal();
 });
}
function renderContacts(){const list=$('contact-list');$('contact-total').textContent=`${contacts.length} 位`;renderPlanContacts();if(!contacts.length){list.innerHTML='<div class="empty">还没有添加联系人。选择上方的私聊会话开始设置；群聊不会出现在这里。</div>';return}list.innerHTML=contacts.map((c,i)=>`<div class="contact-card" data-index="${i}"><div class="contact-main"><div class="row"><input class="contact-name-input" value="${esc(c.display_name)}" maxlength="40" aria-label="专属称呼"><select class="contact-frequency" aria-label="每日联系频率">${modeOptions(c.frequency)}</select></div><div class="contact-meta">${esc(c.platform)} · ID ${esc(c.masked_id)} · 精确绑定私聊会话 ${c.enabled?'':'· 当前暂停'}</div></div><div class="contact-actions"><button class="small-button save-contact">保存</button><button class="small-button toggle-contact">${c.enabled?'暂停':'启用'}</button><button class="small-button danger remove-contact">移除</button></div></div>`).join('');list.querySelectorAll('.contact-card').forEach(card=>{const c=contacts[Number(card.dataset.index)];card.querySelector('.save-contact').onclick=async()=>{try{await post('contact',{umo:c.umo,display_name:card.querySelector('.contact-name-input').value.trim(),frequency:card.querySelector('.contact-frequency').value});notice('联系人称呼与频率已保存。');await refreshContacts()}catch(e){notice(e.message||'保存失败',true)}};card.querySelector('.toggle-contact').onclick=async()=>{try{await post('contact',{umo:c.umo,enabled:!c.enabled});await refreshContacts();notice(c.enabled?'该联系人已暂停':'该联系人已重新启用')}catch(e){notice(e.message||'操作失败',true)}};card.querySelector('.remove-contact').onclick=async()=>{if(!await askConfirmation('移除联系人',`确定移除“${c.display_name||c.masked_id}”？移除后不会再向此私聊发送主动消息。`)||!contacts.some(x=>x.umo===c.umo&&x.contact_key===c.contact_key))return;try{await post('contacts/remove',{umo:c.umo});await refreshContacts();notice('联系人已移除')}catch(e){notice(e.message||'移除失败',true)}}})}
async function refreshContacts(preferred){
 const seq=++contactsSeq;
 const rows=await get('contacts');if(seq!==contactsSeq)return;
 contacts=rows;renderContacts();
 if(preferred&&contacts.some(c=>c.umo===preferred))$('plan-contact').value=preferred;
 await selectContact();
}
async function selectContact(){
 if(cancelConfirmation)cancelConfirmation();
 ++planSeq; ++memorySeq; loadingPlan=0;formalDay='';
 currentPreviewToken='';$('apply-preview').hidden=true;$('apply-preview').disabled=false;
 $('check-memory').disabled=false;$('memory-result').textContent='';
 $('memory-connection').textContent='记忆插件：正在读取…';
 $('weather-state').textContent='正在读取…';
 lastAuditScope=null;
 $('reply-progress').className='reply-progress';$('reply-progress').textContent='正在读取联系状态…';
 $('plan-date').textContent='今日正式行程';$('plan-count').textContent='—';
 $('contact-state').textContent='';$('timeline').className='timeline empty';
 const selected=$('plan-contact').value;
 $('timeline').textContent=selected?'正在读取…':'尚未选择联系人';
 notice('');
 await Promise.all([loadStatus(),loadAudits(),selected?loadPlan():null]);
}
async function loadOptions(){try{options=await get('contacts/options');const select=$('session-picker');select.innerHTML=options.length?'<option value="">请选择一个已存在的私聊</option>'+options.map(o=>`<option value="${esc(o.umo)}">${esc(o.title)} · ${esc(o.platform)} · ID ${esc(o.user_id)}</option>`).join(''):'<option value="">未找到已有私聊会话</option>'}catch{$('session-picker').innerHTML='<option value="">无法读取私聊会话列表</option>'}}
async function addContact(){const umo=$('session-picker').value;if(!umo){notice('请先选择一个已有私聊会话。',true);return}try{const found=options.find(x=>x.umo===umo);await post('contacts/add',{umo,display_name:$('new-name').value.trim()||found?.title||'',frequency:$('new-frequency').value});$('new-name').value='';await refreshContacts(umo);notice('已添加联系人。专属称呼绑定到该精确私聊会话。')}catch(e){notice(e.message||'添加失败',true)}}
async function refreshToday(){
 const seq=planSeq, selected=$('plan-contact').value;
 const [day]=await Promise.all([loadStatus(),loadAudits()]);
 if(!selected||seq!==planSeq||loadingPlan||$('apply-preview').disabled||selected!==$('plan-contact').value)return;
 const changed=currentPreviewToken&&day&&previewDay&&day!==previewDay;
 const expired=currentPreviewToken&&previewExpiry&&Date.now()>=previewExpiry*1000;
 if(currentPreviewToken&&!changed&&!expired)return;
 if(changed||expired){
  if(cancelConfirmation)cancelConfirmation();
  notice(changed?'已跨日，昨日预览已失效。':'预览已过期，请重新生成。',true);
 }
 await loadPlan(false,true,day);
}
async function loadPlan(preview=false,background=false,day=''){
 const seq=++planSeq;$('apply-preview').disabled=false;
 const umo=$('plan-contact').value;if(!umo){notice('请先选择或添加一个陪伴联系人。',true);return}
 loadingPlan=seq;currentPreviewToken='';$('apply-preview').hidden=true;
 if(!background)formalDay='';
 if(!background)notice(preview?'正在生成新的陪伴行程…':'正在读取已保存的正式行程…');
 try{
  const d=preview?await post('preview',{umo}):await get('plan',{umo});if(seq!==planSeq||umo!==$('plan-contact').value)return;
  verifyContact(umo,preview?d.contact_key:d.umo);
  if(d.error)throw Error(reasonLabel(d.error));
  const zone=d.contact?.timezone||d.timezone;
  if(preview&&d.status==='CANCELLED')throw Error(friendlyReason(d.reason));
  if(preview){previewDay=d.plan_date;previewExpiry=Number(d.preview_expires_at||0)}
  const rows=d.items||d.opportunities||[];
  if(preview&&d.status==='MODEL_ERROR'){ $('plan-date').textContent='预览生成失败 · '+friendlyReason(d.reason);$('plan-count').textContent='未生成';$('timeline').className='timeline empty';$('timeline').textContent='模型预览失败：'+friendlyReason(d.reason)+'。此次未修改正式行程、未发送，也未写入聊天历史。';notice('诊断结果：'+friendlyReason(d.reason),true);return }
  $('plan-date').textContent=preview?(d.reason==='no_remaining_slots'?'今日目标已完成或无剩余时段':'新行程预览（尚未应用）'):(d.date||'')+' · '+planStateLabel(d.plan_state,d.retry,d);
  $('plan-count').textContent=preview?('预览 '+rows.length+' / 目标剩余 '+Number(d.requested_count||0)+' · 可用时段 '+Number(d.available_slots??rows.length)+(d.shortfall?' · 尚缺 '+d.shortfall:'')):('已排 '+rows.length+' · 目标 '+Number(d.target_count||0));
  $('timeline').className='timeline'+(rows.length?'':' empty');
  $('timeline').innerHTML=rows.length?rows.map(x=>{const rationale=x.rationale||'旧计划无详细场景记录';const state=preview?'新方案 · 未保存':(activityStatus(x))+(x.reason?' · '+reasonLabel(x.reason):'')+(x.status==='PENDING'&&x.next_evaluation_at?' · 预计 '+time(x.next_evaluation_at,zone)+' 再评估':'');let html='<div class="timeline-item"><time>'+esc(time(x.planned_at,zone))+'</time><div><div class="topic">'+esc(x.topic||'轻量陪伴机会')+'</div><div class="reason">角色场景与关怀思路：'+esc(rationale)+'</div><div class="status">计划状态：'+esc(state)+'</div>';if(preview&&x.draft)html+='<div class="status">仅供预览的文案：'+esc(x.draft)+'</div>';return html+'</div></div>'}).join(''):emptyPlanMessage(preview,d);
  if(!preview){
   const c=d.contact||{};
   const facts=[['每日规划目标',`${c.frequency||'—'} · ${Number(d.target_count||0)} 次`],['今日已确认送达',c.daily_confirmed],['投递未知',c.daily_unknown],['发送中',c.daily_sending],['已计入目标',d.accounted_count],['计划缺口',d.shortfall],['记忆',reasonLabel(d.memory_degradation||'not_checked')],['天气',reasonLabel(d.weather_degradation||'not_checked')],['联系人时区',zone]];
   $('contact-state').innerHTML=facts.map(([k,v])=>`<span>${k} <b>${esc(v??'—')}</b></span>`).join('');
  }
  if(preview&&d.preview_token&&rows.length){currentPreviewToken=d.preview_token;currentPreviewReplaceable=Number(d.replaceable_count||0);currentPreviewPreserved=Number(d.preserved_count||0);$('apply-preview').hidden=false;notice('预览已生成：'+rows.length+' 个机会；将替换 '+currentPreviewReplaceable+' 条未来待处理行程，保留 '+currentPreviewPreserved+' 条其他记录。确认后生效。')}else if(!background)notice(preview?'当前没有可替换的新行程；正式计划未改变。':'已读取正式行程；未调用模型。');
  if(!preview)formalDay=d.date||'';
 }catch(e){
  if(seq!==planSeq)return;
  if(background&&day&&day===formalDay){$('plan-date').textContent=day+' · 刷新失败，显示上次读取的行程';return}
  formalDay='';$('contact-state').textContent='';$('plan-count').textContent='—';$('plan-date').textContent='读取失败';
  $('timeline').className='timeline empty';$('timeline').textContent=preview?'未能读取预览，正式行程未改变。':'无法读取正式行程';
  if(!background)notice(e.message||'读取失败',true);
 }
 finally{if(loadingPlan===seq)loadingPlan=0}
}
async function applyPreview(){const umo=$('plan-contact').value,token=currentPreviewToken;if(!umo||!token)return;const n=Number(($('plan-count').textContent.match(/预览 (\d+)/)||[])[1]||0);const pendingSeq=planSeq;
 if(!await askConfirmation('替换未来行程','将新增 '+n+' 个机会并替换 '+currentPreviewReplaceable+' 条未来待处理行程；已发送、发送中、正在评估、投递未知和已评估记录共 '+currentPreviewPreserved+' 条会保留。'))return;
 if(pendingSeq!==planSeq||umo!==$('plan-contact').value||token!==currentPreviewToken)return;
 const seq=++planSeq;
 try{
  $('apply-preview').disabled=true;
  const r=await post('preview/apply',{umo,preview_token:token});if(seq!==planSeq||umo!==$('plan-contact').value)return;
  verifyContact(umo,r.contact_key);
  const applied=r.status==='APPLIED';
  const message=applied?'正式行程已替换：新增 '+r.scheduled_count+' 个机会，保留 '+r.preserved_count+' 条既有记录。':'未应用预览：'+friendlyReason(r.reason)+'。请重新生成预览。';
  await Promise.all([loadPlan(),loadStatus(),loadAudits()]);
  if(seq+1===planSeq)notice(message,!applied);
 }catch(e){if(seq===planSeq)notice(e.message||'应用预览失败；正式计划未确认更改。',true)}
 finally{if(seq===planSeq)$('apply-preview').disabled=false}
}
function friendlyReason(r){return reasonLabel(r)}
function memoryStatus(m={}){
 if(m.state==='disabled')return '记忆插件：开关已关闭';
 if(m.state==='connected'){
  const detail=(m.reason||'').split(';');
  return `记忆插件：已连接到 ${m.plugin}`+(detail.length>1?`（${reasonLabel(detail[0])}）`:'');
 }
 if(m.state==='fallback')return '记忆插件：已连接到我会牢牢记得你（LivingMemory不可用，已回退）';
 if(m.state==='summary')return `记忆插件：${m.connected}/${m.total} 位联系人已连接（${m.checked} 位已检测）`;
 if(m.state==='disconnected')return '记忆插件：未连接 · '+reasonLabel(m.reason);
 return '记忆插件：尚未检测';
}
async function checkMemory(){
 const seq=++memorySeq;
 const umo=$('plan-contact').value, button=$('check-memory'), output=$('memory-result');
 if(!umo){notice('请先选择一个陪伴联系人。',true);return}
 button.disabled=true;output.textContent='正在检测所选联系人的记忆连接…';
 try{
  const result=await post('memory/check',{umo});
  if(seq!==memorySeq||umo!==$('plan-contact').value)return;
  verifyContact(umo,result.contact_key);
  output.textContent=result.error?'该联系人不可用，请检查是否已启用。':memoryStatus(result);
  if(seq===memorySeq)await loadStatus();
 }catch{if(seq===memorySeq)output.textContent='检测失败，请检查联系人是否已启用及页面连接。'}
 finally{if(seq===memorySeq)button.disabled=false}
}
function statusLabel(v){return ({PENDING:'待评估',PROCESSING:'正在评估',CANCELLED:'已取消',EXPIRED:'已过期',SKIPPED_RULE:'系统规则拦截',SKIPPED_MODEL:'模型主动跳过',MODEL_ERROR:'模型异常',SEND_FAILED:'发送失败',DELIVERY_UNKNOWN:'投递结果未知',SENT_CONFIRMED:'已确认送达',SENDING:'发送中',ACTIVE:'进行中',SAVED:'已保存',EMPTY:'空计划',FAILED:'失败',SAVED_EMPTY:'已生成空计划',RETRY_WAIT:'等待重试',RETRY_DUE:'已到重试时间',RETRY_EXHAUSTED:'今日停止重试',NO_REMAINING_SLOTS:'今日无剩余时段',NOT_GENERATED:'尚未生成',SCORED:'已完成判断',DEGRADED:'已降级',SKIP:'已跳过',SKIPPED:'已跳过',APPLIED:'已应用',REJECTED:'未应用',PREVIEW:'预览中',DELIVERED:'已送达',SUCCESS:'成功',RECEIVED:'已接收',REMOVED:'已移除',RULE_SKIP:'规则跳过'})[v]|| '状态待确认'}
function stageLabel(v){return ({inbound:'私聊消息',contact:'联系人',plan_cleanup:'行程清理',scheduler:'后台调度',plan:'计划',send:'投递',delivery:'主动消息',adjustment:'计划调整',memory:'记忆',weather:'天气',jev:'JEV判断',preview:'计划预览',history:'历史回写',preview_apply:'预览应用'})[v]||'其他记录'}
function activityStatus(row){
 // Before 2.0.16 these model decisions were stored as rule skips.
 if(row.status==='SKIPPED_RULE' && row.reason!=='unanswered_limit' &&
    /unrepl|unanswer|awaiting_reply|awaiting_user_reply|unresponsive|duplicate_topic|duplicate_care_topic/.test(row.reason))return '模型主动跳过';
 return statusLabel(row.status);
}
const reasonLabels = {
  admin_paused:'管理员已暂停',
  regenerated_confirmed:'重新生成后送达',
  model_no_new_topic:'模型未生成有效的新话题',
  unreplied_recent_proactive_message:'近期主动消息未获回复',
  do_not_disturb_unanswered:'因未回复而避免打扰',
  waiting_for_user_reply:'等待对方回复',
  waiting_for_reply:'等待回复',
  no_response:'尚未收到回复',
  "no_remaining_slots": "当天无剩余时段",
  "model_returned_empty_plan": "模型建议暂不安排",
  "daily_plan_generated": "已生成当天计划",
  "plan_revised": "已根据对话调整计划",
  "user_message": "收到用户新消息",
  "already_addressed": "事项已在近期对话中回应",
  "unilateral_outreach_limit": "已达到单向主动联系上限",
  "user_interrupted": "用户新消息已打断",
  "user_interrupted_during_generation": "生成期间收到用户新消息",
  "user_interrupted_during_adjustment": "调整期间收到用户新消息",
  "sent_confirmed": "确认送达",
  "platform_message_id": "平台已返回消息编号",
  "delivery_unknown": "投递结果未知",
  "platform_receipt_unavailable": "平台未提供明确回执",
  "platform_explicit_failure": "平台明确拒绝发送",
  "platform_timeout": "平台请求超时，结果未知",
  "model_timeout": "模型响应超时",
  "model_timeout_retry_scheduled": "模型超时，已安排重试",
  "model_timeout_attempts_3": "评估已尝试 3 次，最终超时",
  "model_timeout_retry_expired": "模型响应超时，重试机会已过期",
  "model_invalid_json": "模型返回格式异常",
  "model_invalid_structure": "模型计划结构异常",
  "model_empty_output": "模型返回空内容",
  "model_error": "模型生成异常",
  "model_skip": "模型未找到合适的联系时机",
  "provider_unavailable": "当前会话模型不可用",
  "provider_resolution_failed": "读取当前会话模型失败",
  "daily_target_reached": "今日安排已达到目标，无需调整",
  "no_future_slots": "当天没有剩余联系时段，无需调整",
  "model_returned_no_future_opportunities": "模型未提出后续机会",
  "threshold_met": "达到调整阈值，进入行程调整",
  "threshold_not_met": "未达到调整阈值，无需调整",
  "jev_below_threshold": "未达到 JEV 调整阈值，无需调整",
  "plan_adjustment_error": "调整失败，未记录具体原因",
  "contact_options_changed": "联系人设置变化，旧行程已取消",
  "history_write_failed": "正式聊天记录写入失败",
  "admin_confirmed_replacement": "管理员确认替换行程",
  "plan_changed_after_preview": "预览期间计划已变化",
  "user_message_after_preview": "预览后收到用户新消息",
  "preview_expired": "预览已过期",
  "preview_expired_or_invalid": "预览已过期或无效",
  "not_whitelisted": "联系人未启用或不在白名单",
  "quiet_hours": "当前为免打扰时段",
  "memory_disabled": "记忆插件未启用",
  "memory_plugin_unavailable": "记忆插件不可用",
  "livingmemory_grant_missing": "LivingMemory未配置会话授权",
  "livingmemory_not_authorized": "未授权LivingMemory，使用默认记忆插件",
  "livingmemory_permission_denied": "LivingMemory 拒绝读取，请核对后台授权、会话和人格",
  "livingmemory_timeout": "LivingMemory读取超时",
  "memory_permission_denied": "MemoryCompanion拒绝本次读取",
  "memory_timeout": "记忆读取超时",
  "model_call_error": "模型服务调用失败",
  "jev_timeout": "JEV判断超时",
  "jev_http_429": "JEV服务限流",
  "jev_auth_failed": "JEV鉴权失败",
  "jev_invalid_response": "JEV返回格式异常",
  "service_unavailable": "插件服务暂不可用",
  "no_future_opportunities": "没有剩余行程机会",
  "preview_slots_expired": "预览机会已过期",
  "platform_not_supported": "当前平台不支持此发送方式",
  "delivery_exception": "平台发送异常，结果未知",
  "duplicate_text": "文案与近期内容重复",
  "no_topic": "暂无合适的新话题",
  "gate_blocked": "发送安全条件未通过",
  "already_paused": "联系人当前已暂停",
  "minimum_interval": "尚未达到最短联系间隔",
  "daily_limit": "已达到每日联系上限",
  "min_interval": "尚未达到最短联系间隔",
  "restart_during_evaluation": "服务重启时评估中断",
  "expired": "行程已过期",
  "model_invalid_decision": "模型返回了无法识别的发送判断",
  "recent_interaction": "近期已有互动",
  "recently_messaged": "刚刚已经联系过",
  "recent_assistant_message": "刚刚已有机器人回复",
  "recent_message_unanswered": "上一条主动消息尚未得到回应",
  "recent_interaction_status": "近期互动状态不适合再次联系",
  "recent_interaction_sufficient": "近期互动已足够",
  "too_recent_interaction": "互动时间太近",
  "too_frequent_contact": "联系过于频繁",
  "too_frequent_and_commuting": "联系过于频繁，且当前话题不合适",
  "too_frequent_and_recent": "联系过于频繁且刚刚互动过",
  "too_frequent_or_unanswered": "联系过于频繁或仍未得到回应",
  "too_frequent_unreplied": "联系过于频繁且未获回应",
  "too_frequent_unresponded": "联系过于频繁且未获回应",
  "recent_messaging": "近期刚联系过",
  "redundant_topic": "话题重复",
  "irrelevant_user_identity": "与当前联系人无关",
  "not_mr_yu": "联系人身份不匹配",
  "recent_disengagement": "近期对话显示暂不适合继续联系",
  "adjustment_context_changed": "日期或联系人状态已变化",
  "plan_adjustment_no_future_slots": "没有可调整的未来时段",
  "livingmemory_mapping_required": "多联系人需分别配置 LivingMemory 授权",
  "livingmemory_invalid_mapping": "LivingMemory 授权格式错误",
  "livingmemory_ok": "已连接 LivingMemory",
  "livingmemory_service_unavailable": "LivingMemory 服务未就绪",
  "livingmemory_unavailable": "LivingMemory 读取异常",
  "livingmemory_invalid_response": "LivingMemory 响应格式异常",
  "memorycompanion_ok": "已连接我会牢牢记得你",
  "memorycompanion_fallback": "已回退到我会牢牢记得你",
  "memory_plugin_disabled": "默认记忆插件未启用",
  "memory_bridge_disabled": "私聊记忆接口未开启",
  "memory_bridge_error": "默认记忆读取失败",
  "memory_bridge_unavailable": "默认记忆接口不可用",
  "memory_identity_unavailable": "请先进行一次私聊以获取身份",
  "memory_persona_unavailable": "未取得当前人格",
  "memory_scope_denied": "仅支持已授权私聊",
  "memory_ok": "记忆读取成功",
  "weather_not_configured": "天气已禁用",
  "weather_cached": "已使用缓存",
  "weather_ok": "已更新",
  "weather_city_not_found": "未找到城市",
  "weather_timeout": "天气查询超时",
  "weather_error": "天气查询失败",
  "weather_unavailable": "天气服务不可用",
  "recent_interaction_active": "最近刚互动过，暂不重复联系",
  "already_replied": "该话题已经回复过",
  "already_sent": "该主题已经主动发送过",
  "recent_active_chat": "模型判断仍在聊天",
  "recent_active_chat_and_duplicate_topic": "近期聊过，话题重复",
  "too_soon_and_context_mismatch": "间隔太短且话题不匹配",
  "recent_interaction_ongoing": "近期对话仍在继续",
  "adjustment_model_timeout": "计划调整模型超时",
  "adjustment_model_empty_output": "计划调整模型返回空内容",
  "adjustment_model_invalid_json": "调整模型返回格式异常",
  "adjustment_model_invalid_structure": "计划调整模型输出结构异常",
  "adjustment_model_call_error": "计划调整模型调用失败",
  "contact_tick_error": "该联系人本轮调度异常",
  "evaluation_interrupted": "行程评估意外中断",
  "auto_send_disabled": "主动消息开关已关闭",
  "contact_removed": "联系人已移除",
  "delivery_in_progress": "已有消息正在投递",
  "plan_revision_conflict": "计划已被更新，取消本次调整",
  "user_interrupted_after_preview": "预览后收到新消息，需重新生成",
  "not_checked": "尚未检查",
  "weather_pending": "等待天气请求",
  "weather_mocked": "天气服务暂不可用",
  "scheduled": "自动生成",
  "preview": "手动预览",
  "generated": "行程已生成",
  "underfilled_duplicate_topics": "未排满：可用内容与当天已有主题重复",
  "duplicate_topic_filtered": "已过滤重复主题",
  "duplicate_pending_topic": "已移除重复安排",
  "duplicate_care_topic": "已关心过同一件事",
  "duplicate_topic": "话题已聊过",
  "recent_chat_and_duplicate_topic": "近期聊过，话题重复",
  "recent_user_chat_and_duplicate_topic": "近期聊过，话题重复",
  "recent_chat_topic_already_covered": "近期已聊过该话题",
  "already_addressed_recent_topic": "近期已回应过此事",
  "avoid_disturbing_unresponsive_user": "模型判断对方还没回复",
  "avoid_disturbing_repeated_unanswered": "模型判断多次未获回复",
  "awaiting_reply": "等待对方回复",
  "awaiting_user_reply": "等待对方回复",
  "unreplied_streak": "连续未获回复",
  "unreplied_recent_message": "上条消息尚未回复",
  "unanswered_proactive_message": "上次主动联系尚未获回复",
  "recent_unreplied_proactive": "上次主动联系尚未获回复",
  "recent_proactive_unreplied": "上次主动联系尚未获回复",
  "recent_unreplied_same_topic": "同一话题尚未获回复",
  "unanswered_last_message_and_topic_repeated": "上条未回复，话题重复",
  "unanswered_proactive_and_redundant_topic": "主动消息未获回复，话题重复",
  "unresponsive_user_and_topic_repetitive": "暂未获回复，话题重复",
  "unanswered_messages_do_not_disturb": "暂未获回复，避免打扰",
  "do_not_disturb_unreplied": "暂未获回复，避免打扰",
  "context_conflict_together": "场景与对话不符",
  "in_progress_event": "对方的事情还没结束",
  "jev_http_error": "JEV 请求失败",
  "jev_server_error": "JEV 服务异常",
  "jev_threshold_reached": "已达到调整阈值",
  "jev_not_configured": "尚未配置 JEV",
  "jev_invalid_endpoint": "JEV 服务地址无效",
  "jev_rate_limited": "JEV 请求过于频繁",
  "interval_wait": "等待最短主动间隔结束",
  "chat_wait": "刚收到消息，稍后再评估",
  "recent_chat": "仍在聊天，暂不插话",
  "quiet_request": "对方希望暂时安静",
  "unanswered_limit": "已达今日连续未回复上限",
  "user_busy": "对方正在忙",
  "resolved": "事项已解决",
  "context_mismatch": "话题与当前对话不符",
  "unsafe_context": "当前情境不适合联系",
  "service_stopped": "服务已停止",
  "platform_transport_uncertain": "发送中断，无法确认投递",
  "restart_during_send": "发送时重启，结果未知",
  "plan_date_changed": "已跨日，请重新生成",
  "candidate_not_processing": "行程已停止评估",
  "candidate_not_pending": "行程已不再待处理",
  "contact_missing": "未找到联系人",
  "memory_unavailable": "记忆服务不可用",
  "adjustment_provider_unavailable": "调整模型不可用",
  "adjustment_provider_resolution_failed": "无法获取调整模型",
  "model_invalid_response": "模型返回异常",
  "contact_disabled": "联系人已暂停",
  "preview_not_found": "未找到预览",
  "no_recent_message": "暂无近期消息",
  "identical_message": "与近期消息相同",
  "authentication_required": "请先登录管理后台"
};
function reasonLabel(value){
 const code=String(value??'').trim().toLowerCase();
 if(!code)return '未提供原因';
 if(code.includes(';'))return code.split(';').filter(Boolean).map(reasonLabel).join('；');
 if(Object.prototype.hasOwnProperty.call(reasonLabels,code))return reasonLabels[code];
 if(/^score_[01](?:\.\d{1,4})?$/.test(code))return 'JEV 判断分值 '+code.slice(6);
 if(/^jev_threshold_underfilled_\d+$/.test(code))return '已更新计划，尚缺 '+code.split('_').pop()+' 个机会';
 // Future model variants: never render arbitrary text, private identifiers or raw codes.
 if(/quiet_request|requested_silence|do_not_contact/.test(code))return '对方希望暂时安静';
 const repeated=/duplicat|redundan|repetit|repeat|already_covered|same_topic/.test(code);
 const waiting=/unrepli|unanswer|unrespons|awaiting_reply|no_reply/.test(code);
 const chatting=/recent.*(chat|messag|interact)|active_chat|ongoing_conversation/.test(code);
 if(repeated)return waiting?'暂未获回复，话题重复':chatting?'近期聊过，话题重复':'话题或表达重复';
 if(waiting)return '暂未获回复，避免打扰';
 if(chatting)return '近期已有互动';
 if(/busy|disturb|sleep|quiet/.test(code))return '当前不宜打扰';
 if(/too_soon|frequent|interval|cooldown/.test(code))return '距离上次联系太近';
 if(/context|mismatch/.test(code))return '话题与当前对话不符';
 if(/timeout/.test(code))return '请求超时';
 return '未提供具体说明';
}
function auditDetail(row){
 const ref=String(row.ref||'');
 const reason=reasonLabel(row.reason);
 if(['threshold_met','threshold_not_met','scheduled','preview'].includes(ref))return reason+' · '+reasonLabel(ref);
 if(/^underfilled_\d+$/.test(ref))return reason+' · 尚缺 '+ref.slice(12)+' 个机会';
 return reason;
}
function planStateLabel(state,retry,d={}){
 if(state==='SAVED_UNDERFILLED')return '今日行程已生成 · '+reasonLabel('underfilled_duplicate_topics');
 if(state==='RETRY_WAIT')return `生成失败 · 下次重试 ${time(retry?.next_retry_at,d.contact?.timezone)}`;
 const labels={SAVED:'今日行程已生成',SAVED_EMPTY:'已生成空计划',RETRY_DUE:'生成失败 · 已到重试时间',RETRY_EXHAUSTED:'今日重试已结束',NO_REMAINING_SLOTS:'今日联系时段已结束',NOT_GENERATED:'等待调度生成今日行程',WAITING_START:`等待今日 ${d.daily_plan_time} 自动生成`,GENERATING:'正在生成今日陪伴行程…',UNANSWERED_LIMIT:'今日已达未回复上限',ADMIN_PAUSED:'管理员已暂停此联系人',QUIET_REQUEST:'对方要求暂时不要打扰',PLUGIN_DISABLED:'主动消息开关已关闭'};
 return Object.hasOwn(labels,state)?labels[state]:statusLabel(state);
}
function emptyPlanMessage(preview,d){
 if(preview){
  if(d.reason==='no_remaining_slots')return '今天已无剩余联系时段；未调用模型。';
  if(d.reason==='model_returned_empty_plan')return '模型判断今天无需安排联系机会。';
  return '预览没有生成联系机会。';
 }
 if(d.plan_state==='SAVED_EMPTY')return '计划已成功生成，但没有安排主动联系机会。';
 if(d.plan_state==='RETRY_EXHAUSTED')return '今天已无可用重试时间，不会补发错过的行程。';
 if(d.plan_state==='RETRY_WAIT'||d.plan_state==='RETRY_DUE')return esc(`已尝试 ${d.retry?.attempts} 次 · ${friendlyReason(d.retry?.last_reason)}`);
 return esc(planStateLabel(d.plan_state,d.retry,d));
}
async function loadAudits(){
 const seq=++auditSeq, el=$('audits'), all=$('audit-scope').value==='all', umo=$('plan-contact').value;
 if(!all&&!umo){el.textContent='请选择联系人，或切换至全部联系人。';return}
 const scope=all?'all':umo;
 if(lastAuditScope!==scope){lastAuditScope=scope;el.textContent='正在读取活动记录…'}
 try{
  const result=await get('audits',all?{scoped:'1'}:{umo,scoped:'1'});
  if(seq!==auditSeq||umo!==$('plan-contact').value||all!==($('audit-scope').value==='all'))return;
  if(all){if(result.contact_key!=='all')throw Error('活动范围不匹配')}
  else verifyContact(umo,result.contact_key);
  const rows=result.rows;
  el.className='audit-list';
  el.innerHTML=rows.length?rows.slice(0,10).map(x=>`<div class="audit"><time>${esc(time(x.at))}</time><span>${all?esc(x.contact_label)+' · ':''}${esc(stageLabel(x.stage))} · ${esc(activityStatus(x))}</span><strong>${esc(auditDetail(x))}</strong></div>`).join(''):'<div class="empty">暂时没有需要关注的活动记录。</div>';
 }catch{if(seq===auditSeq)el.textContent='暂时无法读取活动记录。'}
}
document.addEventListener('DOMContentLoaded',async()=>{
 $('add-contact').onclick=addContact;$('load').onclick=selectContact;$('preview').onclick=()=>loadPlan(true);
 $('apply-preview').onclick=applyPreview;$('refresh-audit').onclick=loadAudits;$('audit-scope').onchange=loadAudits;
 $('check-memory').onclick=checkMemory;$('plan-contact').onchange=selectContact;
 await Promise.all([refreshContacts().catch(()=>notice('无法读取联系人',true)),loadOptions()]);
 setInterval(refreshToday,30000);
});
