const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const script = fs.readFileSync(path.join(__dirname, '../views/dashboard/app.js'), 'utf8');
const elements = {};
const el = id => elements[id] ??= {style:{}, value:'', innerHTML:'', querySelectorAll:()=>[],showModal(){this.open=true},close(){this.open=false},
  set textContent(text){this.innerHTML=text}, get textContent(){return this.innerHTML.replace(/<[^>]*>/g,'')}};
const people=['A','B'].map((umo,i)=>({umo,contact_key:`hash${umo}`,display_name:i?'阿禾':'<小雨>',platform:'测试',masked_id:`…${i}`}));
let ready, interval;
const audits = el('audits');
el('plan-contact').value = 'A';
el('audit-scope').value = 'current';
const rows = ['duplicate_care_topic', 'recent_chat_and_duplicate_topic', 'avoid_disturbing_unresponsive_user']
  .map(reason => ({reason, stage: 'delivery', status: 'SKIPPED_RULE', ref: 'a'.repeat(32)}));
const context = {
  document: {addEventListener(name,fn) {ready=fn}, getElementById: el},
  setInterval(fn,ms){assert.equal(ms,30000); interval=fn},
  window: {AstrBotPluginView: {ready: async () => {}, apiGet: async (path,params) => {assert.equal(params.umo,'A');return {rows,contact_key:'hashA'}}}},
};
vm.runInNewContext(script, context);
context.people=people;vm.runInContext('contacts=people', context);
const {reasonLabel, auditDetail, loadAudits, planStateLabel} = context;
assert.equal(reasonLabel('DUPLICATE_CARE_TOPIC'), '已关心过同一件事');
assert.equal(reasonLabel('recent_chat_and_duplicate_topic'), '近期聊过，话题重复');
assert.equal(reasonLabel('avoid_disturbing_unresponsive_user'), '模型判断对方还没回复');
assert.match(reasonLabel('recent_unreplied_proactive'), /主动联系/);
assert.match(reasonLabel('new_unanswered_and_repetitive_topic'), /未获回复.*重复/);
assert.match(reasonLabel('livingmemory_timeout;memory_ok'), /超时；/);
assert.match(auditDetail({reason:'score_0.480', ref:'threshold_met'}), /0\.480.*达到调整阈值/);
assert.match(auditDetail({reason:'plan_revised', ref:'underfilled_12'}), /尚缺 12/);
assert.match(planStateLabel('SAVED_UNDERFILLED'), /未排满/);
for (const code of ['<script>', 'score_private', 'new_unmapped_code', 'constructor', 'a'.repeat(32)]) {
  assert.doesNotMatch(reasonLabel(code), /[a-zA-Z_<>]/);
}
const {renderProgress, selectContact, activityStatus} = context;
for(const [n,tone] of [[0,'ok'],[1,'ok'],[2,'near'],[3,'paused']]){
  renderProgress({unanswered:n,unanswered_limit:3,unanswered_policy:'pause',pause_reason:n===3?'unanswered_limit':''});
  assert.ok(el('reply-progress').className.endsWith(tone));
  assert.ok(el('reply-progress').textContent.includes(`${n} / 3`));
}
assert.match(el('reply-progress').textContent,/今日连续未回复.*3 \/ 3[\s\S]*明日 00:00/);
assert.match(el('reply-progress').innerHTML,/max="3" value="3"/);
for(const pause_reason of ['quiet_request','admin_paused']){
  renderProgress({unanswered:1,unanswered_limit:5,unanswered_policy:'pause',pause_reason});
  assert.doesNotMatch(el('reply-progress').textContent,/00:00/);
  assert.match(el('reply-progress').className,/inactive/);
}
assert.match(planStateLabel('WAITING_START',null,{daily_plan_time:'08:45'}),/08:45/);
assert.match(context.time(1700000000,'Asia/Shanghai'),/06:13/);
assert.match(context.time(1700000000,'America/New_York'),/17:13/);
for(const policy of ['off','progressive']){
  renderProgress({unanswered:4,unanswered_limit:3,unanswered_policy:policy});
  assert.doesNotMatch(el('reply-progress').textContent,/已暂停|4\/3/);
}
assert.equal(activityStatus({status:'SKIPPED_RULE',reason:'recent_unreplied_proactive'}),'模型主动跳过');
assert.equal(activityStatus({status:'SKIPPED_RULE',reason:'unanswered_limit'}),'系统规则拦截');
assert.equal(activityStatus({status:'SKIPPED_MODEL'}),'模型主动跳过');
assert.equal(reasonLabel('model_no_new_topic'),'模型未生成有效的新话题');
assert.equal(reasonLabel('regenerated_confirmed'),'重新生成后送达');
loadAudits().then(async () => {
  for (const row of rows) assert.ok(audits.innerHTML.includes(reasonLabel(row.reason)));
  assert.doesNotMatch(audits.innerHTML, /原因码|a{32}|duplicate_|_unresponsive/);
  const bridge=context.window.AstrBotPluginView;
  el('audit-scope').value='all';
  bridge.apiGet=async(path,params)=>{assert.equal(params.umo,undefined);return {contact_key:'all',rows:[{...rows[0],contact_label:'<小雨>'}]}};
  await loadAudits();
  assert.match(audits.innerHTML,/&lt;小雨&gt;/);
  el('audit-scope').value='current';
  const pending=[];
  bridge.apiGet=(path,params)=>new Promise(resolve=>pending.push({path,umo:params.umo,resolve}));
  const run=[];
  for(const id of ['A','B','A']){
    el('plan-contact').value=id;
    run.push(selectContact());
    await new Promise(setImmediate);
  }
  assert.equal(pending.length,9);
  for(const [i,r] of pending.entries())assert.equal(r.umo,['A','B','A'][Math.floor(i/3)]);
  for(let i=8;i>=0;i--){
    const latest=i>=6;
    const reason=latest?'regenerated_confirmed':'quiet_request';
    const key='hash'+pending[i].umo;
    pending[i].resolve(({plan:{umo:key,opportunities:[{topic:latest?'新话题':'旧话题'}]},
      status:{selected_umo:key,enabled:true,auto_send:true,selected_contact:{unanswered:latest?2:1,unanswered_policy:'pause',unanswered_limit:3},
              memory_connection:latest?{state:'disabled'}:{state:'not_checked'}},
      audits:{contact_key:key,rows:[{reason,status:'SENT_CONFIRMED',stage:'delivery'}]}})[pending[i].path]);
    await new Promise(setImmediate);
  }
  await Promise.all(run);
  assert.match(el('timeline').innerHTML,/新话题/);
  assert.match(el('reply-progress').textContent,/2 \/ 3/);
  assert.match(el('memory-connection').textContent,/关闭/);
  assert.match(audits.innerHTML,/重新生成后送达/);
  let wrong=false, count=1, day='2026-12-24';
  const calls=[];
  bridge.apiGet=async(path,{umo})=>{
    calls.push(path);
    const key=wrong?'hashB':'hash'+umo;
    return ({contacts:people,'contacts/options':[],status:{selected_umo:key,enabled:true,auto_send:true,
      weather_city:umo==='A'?'杭州':'',weather_status:'weather_pending',selected_contact:{unanswered:count,unanswered_date:day,
        unanswered_limit:3,unanswered_policy:'pause',last_confirmed_at:umo==='A'?1700000000:1700090000}},
      audits:{contact_key:key,rows},plan:{umo:key,date:day,plan_state:'SAVED',opportunities:[{topic:'正式计划'}]}})[path];
  };
  bridge.apiPost=async()=>({contact_key:wrong?'hashB':'hashA',plan_date:day,preview_token:'test',items:[{topic:'预览方案'}]});
  await ready();
  const progress=el('reply-progress');
  assert.match(progress.innerHTML,/&lt;小雨&gt;/);
  assert.ok(progress.textContent.includes(context.time(1700000000)));
  assert.match(el('weather-footer').textContent,/杭州/);
  el('plan-contact').value='B';await el('plan-contact').onchange();
  assert.match(progress.textContent,/阿禾.*1 \/ 3/);
  assert.ok(progress.textContent.includes(context.time(1700090000)));
  assert.match(el('weather-footer').textContent,/禁用/);
  count=2;calls.length=0;await el('load').onclick();
  assert.deepEqual(calls.sort(),['audits','plan','status']);assert.match(progress.textContent,/2 \/ 3/);
  el('plan-contact').value='A';await selectContact();
  await el('preview').onclick();count=1;interval();await new Promise(setImmediate);
  assert.match(progress.textContent,/1 \/ 3/);assert.match(el('timeline').textContent,/预览方案/);
  assert.equal(el('apply-preview').hidden,false);
  assert.equal(reasonLabel('interval_wait'),'等待最短主动间隔结束');
  const previewApi=bridge.apiPost;let applies=0;
  bridge.apiPost=async(path,params)=>{
    if(path!=='preview/apply')return previewApi(path,params);
    applies++;assert.equal(params.umo,'A');assert.equal(params.preview_token,'test');
    return {contact_key:'hashA',status:'APPLIED',scheduled_count:1,preserved_count:0};
  };
  const cancelled=context.applyPreview();assert.equal(el('confirm-dialog').open,true);
  el('confirm-cancel').onclick();await cancelled;assert.equal(applies,0);
  const switched=context.applyPreview();el('plan-contact').value='B';await selectContact();await switched;
  assert.equal(el('confirm-dialog').open,false);assert.equal(applies,0);
  el('plan-contact').value='A';await selectContact();await context.loadPlan(true);
  const confirmed=context.applyPreview();const accept=el('confirm-accept').onclick;accept();accept();await confirmed;
  assert.equal(applies,1);assert.match(el('timeline').textContent,/正式计划/);
  await context.loadPlan(true);
  const crossed=context.applyPreview();day='2026-12-25';count=0;await interval();await crossed;
  assert.equal(el('confirm-dialog').open,false);assert.equal(applies,1);
  assert.equal(el('apply-preview').hidden,true);assert.match(el('notice').textContent,/跨日/);
  assert.match(progress.textContent,/0 \/ 3/);assert.match(el('timeline').textContent,/正式计划/);
  calls.length=0;await interval();assert.deepEqual(calls.sort(),['audits','plan','status']);
  const validGet=bridge.apiGet;
  bridge.apiGet=async(path,q)=>{if(path==='plan')throw Error('网络中断');return validGet(path,q)};
  await interval();assert.match(el('plan-date').textContent,/刷新失败/);assert.match(el('timeline').textContent,/正式计划/);
  bridge.apiGet=validGet;await interval();assert.doesNotMatch(el('plan-date').textContent,/刷新失败/);
  await context.loadPlan(true);
  wrong=true;await selectContact();
  assert.match(progress.textContent,/无法读取/);assert.match(audits.textContent,/无法读取/);
  assert.match(el('timeline').textContent,/无法读取/);assert.match(el('memory-connection').textContent,/失败/);
  await context.checkMemory();assert.match(el('memory-result').textContent,/失败/);
  await context.loadPlan(true);assert.equal(el('apply-preview').hidden,true);
  assert.doesNotMatch(el('timeline').textContent,/预览方案/);
  wrong=false;await selectContact();
  let finish;
  bridge.apiPost=()=>new Promise(resolve=>{finish=resolve});
  const checking=context.checkMemory();await new Promise(setImmediate);
  el('plan-contact').value='B';await selectContact();
  finish({contact_key:'hashA',state:'connected',plugin:'A记忆'});await checking;
  assert.equal(el('memory-result').textContent,'');
  console.log('Dashboard labels, contact isolation, scope and out-of-order responses passed.');
}).catch(error => {console.error(error); process.exitCode=1;});
