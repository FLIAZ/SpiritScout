'use strict';
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('src/spiritscout/web/static/js/views.js','utf8');
const chips={innerHTML:''};
const S={state:{session:{status:'running',mode:'ctf',phase:'executing'},vulns:{by_status:{}},flags:{},round_views:[],decision_rounds:3}};
const ctx=vm.createContext(require('./helpers/i18n').context({S,TERMINAL:new Set(['completed']),$:()=>chips}));
vm.runInContext(source.slice(source.indexOf('function flagChipValue'),source.indexOf('/* ================= 拓扑画布')),ctx);
for (const mode of ['ctf','competition']) {
  S.state.session.mode=mode;
  if(mode==='competition')S.state.execution_style='continuous';else delete S.state.execution_style;
  S.state.tasks=[{status:'pending'},{status:'dispatched'},{status:'running'},{status:'completed'},{status:'failed'}];
  S.state.decision_rounds=999;
  ctx.renderChips();
  assert.match(chips.innerHTML,/<b>执行中<\/b>当前阶段/);
  assert.match(chips.innerHTML,/<b>3<\/b>在途任务/);
  assert.doesNotMatch(chips.innerHTML,/主控轮次|999/,'历史轮次不替代连续执行进度');
  S.state.tasks=[];ctx.renderChips();assert.match(chips.innerHTML,/<b>0<\/b>在途任务/);
  S.state.session.status='completed';ctx.renderChips();assert.match(chips.innerHTML,/<b>已完成<\/b>当前阶段/);
  S.state.session.status='running';
}
// SRC 的历史统计仍可读；不把显示统计变成调度上限。
S.state.session.mode='src';delete S.state.execution_style;S.state.decision_rounds=3;
ctx.renderChips();assert.match(chips.innerHTML,/<b>3<\/b>主控轮次/);
S.state.decision_rounds=0;ctx.renderChips();assert.match(chips.innerHTML,/<b>0<\/b>主控轮次/);
delete S.state.decision_rounds;S.state.round_views=[{},{}];ctx.renderChips();assert.match(chips.innerHTML,/<b>2<\/b>主控轮次/);
console.log('execution progress: stages and active tasks for continuous modes; SRC statistics preserved');
