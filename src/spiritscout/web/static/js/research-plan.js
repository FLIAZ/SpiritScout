/* 执行者结构化清单；正文进展不参与计划状态，轮询保留节点和交互状态。 */
const ResearchPlan = (() => {
  let session = null;
  let bound = null;
  let opened = false;
  const rows = new Map();
  const archives = new Map();
  const labels = {pending:'待执行',running:'进行中',done:'已完成',blocked:'受阻',withdrawn:'已撤回',needs_review:'待复核'};
  const symbols = {pending:'○',running:'→',done:'✓',blocked:'!',withdrawn:'−',needs_review:'?'};
  function reset() {
    session = null; opened = false; rows.clear(); archives.clear();
    const root = document.getElementById('research-plan');
    if (root) { root.hidden = true; root.open = false; root.querySelector('[data-plan-items]').replaceChildren();
      root.querySelector('[data-plan-archives]').replaceChildren();root.querySelector('[data-plan-history]').open=false; }
  }
  function render() {
    const root = document.getElementById('research-plan');
    if (!root) return;
    if (bound !== root) {
      root.addEventListener('toggle', () => { if (root.open) render(); });
      bound = root;
    }
    if (session !== S.cur) {
      session = S.cur; opened = false; rows.clear(); archives.clear(); root.open = false;
      root.querySelector('[data-plan-items]').replaceChildren();
      root.querySelector('[data-plan-archives]').replaceChildren();root.querySelector('[data-plan-history]').open=false;
    }
    const plan = S.state?.research_plan;
    const hidden = !plan?.items?.length && !plan?.history?.length;
    if (root.hidden !== hidden) root.hidden = hidden;
    if (root.hidden) return;
    if (plan.source==='executor' && !opened) { opened=true; root.open=true; }
    const counter = root.querySelector('[data-plan-count]'), text = plan.total ? `${plan.completed}/${plan.total} ${I18n.t('事项完成')}` : I18n.t('无进行中的阶段');
    if (counter.textContent !== text) counter.textContent = text;
    const activeItems = plan.items.filter(item=>item.status==='running');
    const summary = root.querySelector('[data-plan-current]'), currentText = activeItems[0]?.title || '';
    if (summary.textContent !== currentText) { summary.textContent = currentText; summary.title = currentText; }
    if (!root.open) return;
    const stageText = (plan.stages || []).map(stage=>stage.goal+(stage.review ? '\n'+stage.review.reason+'\n'+stage.review.remaining_unknowns.join('；') : '')).join(' · '), stageLabel=root.querySelector('[data-plan-stage]');
    if(stageLabel.textContent!==stageText)stageLabel.textContent=stageText;
    const historyRoot=root.querySelector('[data-plan-history]'), history=plan.history || [];
    if(historyRoot.hidden!==!history.length)historyRoot.hidden=!history.length;
    const archiveIds=new Set(history.map(stage=>stage.id));
    for(const [id,el] of archives)if(!archiveIds.has(id)){el.remove();archives.delete(id);}
    for(const [index,stage] of history.entries()){
      let el=archives.get(stage.id);
      if(!el){el=document.createElement('details');el.innerHTML='<summary></summary><pre></pre>';archives.set(stage.id,el);}
      const title=stage.stage.goal+' · '+I18n.t(stage.stage.status==='completed'?'已完成':stage.stage.status==='blocked'?'受阻':stage.stage.status==='paused'?'计划已暂停':'已撤回');
      if(el.querySelector('summary').textContent!==title)el.querySelector('summary').textContent=title;
      const text=[...stage.items.map(item=>`${symbols[item.status] || '○'} ${item.title}\n${item.success_criteria}\n${item.reason || ''}`),
        I18n.t('阶段结论')+'：'+stage.summary.reason,
        I18n.t('已证实条件')+'：\n'+stage.summary.proven.join('\n'),
        I18n.t('待解决问题')+'：\n'+stage.summary.unknowns.join('\n'),
        I18n.t('完成依据')+'：\n'+stage.summary.evidence_refs.join('\n')].join('\n');
      if(el.querySelector('pre').textContent!==text)el.querySelector('pre').textContent=text;
      const list=root.querySelector('[data-plan-archives]');
      if(list.children[index]!==el)list.insertBefore(el,list.children[index] || null);
    }
    const list = root.querySelector('[data-plan-items]');
    const items = plan.items.map(item=>({...item,contract:{success_criteria:item.success_criteria,evidence_refs:item.evidence_refs},
      depends_on:[],reason:item.reason||''}));
    const titles = new Map(items.map(node=>[node.id,node.title]));
    const ids = new Set(items.map(item => item.id));
    for (const [id, row] of rows) if (!ids.has(id)) { row.element.remove(); rows.delete(id); }
    for (let index=0; index<items.length; index++) {
      const item = items[index], signature = JSON.stringify({...item,dependency_titles:item.depends_on.map(id=>titles.get(id)||id)});
      let row = rows.get(item.id);
      if (!row) {
        const element = document.createElement('li');
        element.dataset.planId = item.id;
        element.innerHTML = '<details><summary><span data-plan-symbol aria-hidden="true"></span><strong></strong><small></small></summary><div class="research-plan-detail"></div></details>';
        row = {element, signature:''}; rows.set(item.id, row);
      }
      if (row.signature !== signature) {
        row.element.dataset.status = item.status;
        row.element.querySelector('[data-plan-symbol]').textContent = symbols[item.status] || '○';
        if (row.element.querySelector('strong').textContent !== item.title) row.element.querySelector('strong').textContent = item.title;
        row.element.querySelector('small').textContent = I18n.t(labels[item.status] || '待执行');
        const contract = item.contract || {}, parts = [];
        for (const [key, label] of [['success_criteria','完成判据'],['required_capabilities','所需能力'],
          ['capability_refs','能力依据'],['evidence_refs','完成依据'],['remaining_unknowns','待解决问题'],['next_minimal_experiment','当前验证'],
          ['conditions','适用条件'],['decision_impact','影响的决策']]) {
          const value = Array.isArray(contract[key]) ? contract[key].join('\n') : contract[key];
          if (value) parts.push(`<div><b>${esc(I18n.t(label))}</b><p>${esc(value)}</p></div>`);
        }
        if (item.depends_on?.length) {
          parts.push(`<div><b>${esc(I18n.t('依赖阶段'))}</b><p>${esc(item.depends_on.map(id=>titles.get(id)||id).join('\n'))}</p></div>`);
        }
        if (item.reason) parts.push(`<div><b>${esc(I18n.t('调整原因'))}</b><p>${esc(item.reason)}</p></div>`);
        if (item.status === 'needs_review') parts.push(`<p class="research-plan-warning">${esc(I18n.t('依据或上游条件发生变化，等待复核；不代表原结论已被推翻。'))}</p>`);
        const body = parts.join('');
        if (row.body !== body) { row.element.querySelector('.research-plan-detail').innerHTML = body; row.body = body; }
        row.signature = signature;
      }
      if (list.children[index] !== row.element) list.insertBefore(row.element, list.children[index] || null);

    }
  }
  return {render,reset};
})();
