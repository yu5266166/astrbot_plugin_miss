const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const script = fs.readFileSync(path.join(__dirname, '../views/dashboard/app.js'), 'utf8');
const audits = {};
const rows = ['duplicate_care_topic', 'recent_chat_and_duplicate_topic', 'avoid_disturbing_unresponsive_user']
  .map(reason => ({reason, stage: 'delivery', status: 'SKIPPED_RULE', ref: 'a'.repeat(32)}));
const context = {
  document: {addEventListener() {}, getElementById: () => audits},
  window: {AstrBotPluginView: {ready: async () => {}, apiGet: async () => rows}},
};
vm.runInNewContext(script, context);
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
loadAudits().then(() => {
  for (const row of rows) assert.ok(audits.innerHTML.includes(reasonLabel(row.reason)));
  assert.doesNotMatch(audits.innerHTML, /原因码|a{32}|duplicate_|_unresponsive/);
  console.log('Dashboard labels and rendered audit rows passed.');
}).catch(error => {console.error(error); process.exitCode=1;});
