'use strict';
/* Offline interaction model. No production API calls or writes. */
const raw = window.REAL_CONFIRMATION_DATA;
const clone = value => JSON.parse(JSON.stringify(value));
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const $ = id => document.getElementById(id);
const cmp = (a,b) => String(a ?? '').localeCompare(String(b ?? ''),'zh-CN',{numeric:true});
const money = value => value == null ? '价格缺失' : `¥${Number(value).toFixed(2)}`;
let data, undoStack = [], modal = null, returnFocus = null;
const sessionScenarios = new Map();
const state = {scenario:'density',tab:'child',childId:'SET-030',density:'detail',memberQuery:'',memberSort:'name',childQuery:'',childStatus:'all',childPage:1,childSize:20,motherQuery:'',assignment:'all',childConfirmation:'all',motherConfirmation:'all',exception:'all',manual:'all',motherSort:'name',motherPage:1,motherSize:50,motherId:null,parentQuery:'',selectedMembers:new Set(),selectedChildren:new Set(),selectedParentMembers:new Set(),selectionScope:'手动选择',saved:'尚未保存'};
const child = id => data.children.find(c => c.id === id);
const mother = id => data.mothers.find(m => m.id === id);
const parentOf = id => data.mothers.find(m => m.children.includes(id));
const membersOf = c => c.members.map(id => data.members[id]);
const representative = c => membersOf(c).find(m => m.image) || membersOf(c)[0];
const needsMatchingReview = m => ['pending_candidates','pending','unjudged'].includes(m.matchingState);
const memberIssue = m => m.excluded || ((m.missing || needsMatchingReview(m)) && !m.reviewed);
const exceptions = c => membersOf(c).filter(memberIssue).length;
const parentExceptions = p => p.children.reduce((n,id) => n + exceptions(child(id)),0);
const parentReady = p => p.children.length > 0 && p.children.every(id => child(id)?.confirmed && !exceptions(child(id)));
const statusChip = c => `<span class="chip ${c.confirmed?'ok':'warn'}">${c.confirmed?'已确认':'待确认'}</span>`;
const button = (label,action,id='',style='',disabled=false) => `<button class="${style}" data-action="${action}" data-id="${esc(id)}" ${disabled?'disabled':''}>${label}</button>`;
const safeUrl = value => /^https?:\/\//i.test(String(value||'')) ? value : '';
function photo(m,large=false) {
  const src = raw.images[m?.image];
  return src ? `<img class="${large?'large':'thumb'}" src="${src}" alt="商品图代填" title="商品图代填；离线样本未提供 SKU 专属图">` : `<span class="thumb no-image" title="该样本未提供图片">暂无图片</span>`;
}
function productLink(m) {
  const name = m.productName || `商品 ${m.offer}（名称缺失）`, url = safeUrl(m.productUrl);
  return url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(name)}</a>` : `<span>${esc(name)}</span>`;
}
const shopLabel = m => `<span title="${esc(m.shopName || '店铺名称缺失')}">${esc(m.shop)}</span>`;
function memberState(m) {
  if(m.excluded) return '<span class="chip bad">人工排除 · 待处理</span>';
  if(m.missing||needsMatchingReview(m)) return `<span class="chip ${m.reviewed?'info':'bad'}">${m.reviewed?'异常依据已核对':m.missing?'信息缺失 · 待核对':'归组待核对'}</span>`;
  return '<span class="chip">资料可用</span>';
}
function overall() {
  const pending=data.children.filter(c=>!parentOf(c.id)).length;
  const unconfirmed=data.children.filter(c=>!c.confirmed).length;
  const parents=data.mothers.filter(p=>!p.confirmed || !parentReady(p)).length;
  const issues=data.children.reduce((n,c)=>n+exceptions(c),0),reasons=[];
  if(pending) reasons.push(`待归母层 ${pending}`);
  if(unconfirmed) reasons.push(`待确认子层 ${unconfirmed}`);
  if(parents) reasons.push(`待确认母层 ${parents}`);
  if(issues) reasons.push(`异常成员 ${issues}`);
  return {pending,unconfirmed,parents,issues,reasons,ok:!reasons.length && data.children.length>0};
}
function childText(c) {
  const p=parentOf(c.id);
  return [c.id,c.name,p?.id,p?.name,...membersOf(c).flatMap(m=>[m.sku,m.skuName,m.merchant,m.shop,m.offer,m.productName])].join(' ').toLocaleLowerCase();
}
function childCompare(a,b,mode='name') {
  const priority=Number(exceptions(b)>0)-Number(exceptions(a)>0) || Number(a.confirmed)-Number(b.confirmed);
  if(priority) return priority;
  const x=representative(a),y=representative(b);
  const fields={name:[x.skuName,y.skuName],code:[x.merchant,y.merchant],shop:[x.shop,y.shop],product:[x.offer,y.offer],id:[a.id,b.id]};
  const pair=fields[mode]||fields.name;
  return cmp(...pair)||cmp(x.shop,y.shop)||cmp(x.offer,y.offer)||cmp(a.id,b.id);
}
function childFiltered() {
  const q=state.childQuery.toLocaleLowerCase();
  return data.children.filter(c=>(!q||childText(c).includes(q)) && (state.childStatus==='all'||(state.childStatus==='confirmed'?c.confirmed:state.childStatus==='pending'?!c.confirmed:exceptions(c)>0))).sort((a,b)=>childCompare(a,b));
}
function motherFiltered() {
  const q=state.motherQuery.toLocaleLowerCase();
  return data.children.filter(c=>{
    const p=parentOf(c.id);
    return (!q||childText(c).includes(q)) && (state.assignment==='all'||(state.assignment==='pending'?!p:!!p)) && (state.childConfirmation==='all'||c.confirmed===(state.childConfirmation==='confirmed')) && (state.motherConfirmation==='all'||!!p&&p.confirmed===(state.motherConfirmation==='confirmed')) && (state.exception==='all'||(exceptions(c)>0)===(state.exception==='yes')) && (state.manual==='all'||!!c.manual);
  }).sort((a,b)=>childCompare(a,b,state.motherSort));
}
function visibleMembers() {
  const c=child(state.childId); if(!c) return [];
  const q=state.memberQuery.toLocaleLowerCase();
  return membersOf(c).filter(m=>!q||[m.skuName,m.sku,m.merchant,m.offer,m.productName,m.shop].join(' ').toLocaleLowerCase().includes(q)).sort((a,b)=>Number(memberIssue(b))-Number(memberIssue(a))||cmp(state.memberSort==='code'?a.merchant:a.skuName,state.memberSort==='code'?b.merchant:b.skuName)||cmp(a.shop,b.shop)||cmp(a.offer,b.offer)||cmp(a.sku,b.sku));
}
function sliced(rows,type) {
  const size=state[type+'Size'],pages=Math.max(1,Math.ceil(rows.length/size));
  state[type+'Page']=Math.min(Math.max(1,state[type+'Page']),pages);
  const page=state[type+'Page'];return {rows:rows.slice((page-1)*size,page*size),total:rows.length,page,pages,size};
}
function options(list,current) { return list.map(([v,label])=>`<option value="${v}" ${v===current?'selected':''}>${label}</option>`).join(''); }
function selectField(key,label,values) {return `<select id="${key}" aria-label="${label}">${options(values,state[key])}</select>`;}
function pager(s,type) {
  return `<div class="pager"><span class="range">${s.total?(s.page-1)*s.size+1:0}–${Math.min(s.page*s.size,s.total)} / ${s.total}</span>${selectField(type+'Size','每页条数',[[20,'20 / 页'],[50,'50 / 页'],[100,'100 / 页']])}${button('‹','page',type+':'+(s.page-1),'',s.page===1)}<input type="number" min="1" max="${s.pages}" value="${s.page}" data-page="${type}" aria-label="${type==='child'?'子层':'母层维护'}页码"><span>/ ${s.pages}</span>${button('›','page',type+':'+(s.page+1),'',s.page===s.pages)}</div>`;
}
function rail() {
  const list=sliced(childFiltered(),'child');
  return `<aside class="rail"><div class="rail-head"><b>子层列表</b><span class="spacer"></span>${list.total} 个</div><div class="scroll" data-scroll="rail">${list.rows.map(c=>`<button class="group-choice ${state.childId===c.id?'active':''}" data-action="child" data-id="${esc(c.id)}" aria-pressed="${state.childId===c.id}">${photo(representative(c))}<span class="choice-info"><b>${esc(c.name)}</b><small>${c.members.length} SKU · 异常 ${exceptions(c)}</small><small>${statusChip(c)} · ${parentOf(c.id)?esc(parentOf(c.id).id):'待归母层'}</small></span></button>`).join('')||'<div class="empty">没有匹配的子层</div>'}</div>${pager(list,'child')}</aside>`;
}
function memberCard(m) {
  return `<article class="member ${memberIssue(m)?'exception':''}" data-member="${esc(m.id)}"><input type="checkbox" aria-label="选择 SKU ${esc(m.sku)}" data-select-member="${esc(m.id)}" ${state.selectedMembers.has(m.id)?'checked':''}><button class="image-button" data-action="image" data-id="${esc(m.id)}" aria-label="查看商品图">${photo(m)}</button><div class="sku-info"><h4>${esc(m.skuName||`SKU ${m.sku}（名称缺失）`)}</h4><p>商家编码 <b>${esc(m.merchant||'未提供')}</b></p><p class="muted sku-extra">平台 SKU ${esc(m.sku)}</p></div><div class="product-info"><p>${productLink(m)}</p><p>店铺 ${shopLabel(m)} <span class="muted offer-line">· 商品 ${esc(m.offer)}</span></p></div><div class="evidence"><span class="price">${money(m.price)}</span><p class="basis-line">${esc(m.basis||'模型归组')}</p><p>${memberState(m)}</p><p class="stock-line muted">观测库存 ${m.stock==null?'缺失':m.stock.toLocaleString('zh-CN')}</p><p class="date-line muted">${esc(m.observedAt||'无库存观测')}</p><div class="member-actions">${button('操作','member-menu',m.id)}${m.excluded?button('撤销排除','restore-member',m.id):(m.missing||needsMatchingReview(m))&&!m.reviewed?button('核对','review-member',m.id):''}</div></div></article>`;
}
function detail() {
  const c=child(state.childId);if(!c)return '<div class="detail empty">请选择一个子层</div>';
  const p=parentOf(c.id),rows=visibleMembers(),count=state.selectedMembers.size;
  return `<section class="detail"><div class="detail-head">${photo(representative(c))}<div class="group-name"><h3>${esc(c.name)} ${statusChip(c)}</h3><small>${esc(c.id)} · ${c.members.length} SKU · 异常 ${exceptions(c)} · ${p?esc(p.id):'待归母层'}</small></div><div class="detail-actions">${button('改名','rename-child',c.id,'small')}${button('搜索添加 SKU','add-sku','','small',membersOf(c).some(m=>m.excluded))}${button(c.confirmed?'撤回确认':'确认子层',c.confirmed?'withdraw-child':'confirm-child',c.id,c.confirmed?'small':'primary small')}</div></div><div class="member-toolbar"><input id="memberQuery" type="search" aria-label="搜索当前子层 SKU" placeholder="搜索当前子层 SKU / 商家编码" value="${esc(state.memberQuery)}">${selectField('memberSort','成员排序',[['name','异常优先 → SKU 名称'],['code','异常优先 → 商家编码']])}<span class="spacer"></span><div class="density" aria-label="显示密度">${['detail','compact2','compact3'].map((v,i)=>button(['详细','紧凑 · 2 列','紧凑 · 3 列'][i],'density',v,state.density===v?'active':'')).join('')}</div></div><div class="batch"><label><input type="checkbox" data-all-members ${rows.length&&rows.every(m=>state.selectedMembers.has(m.id))?'checked':''}> 当前结果全选</label><span>已选 ${count} / ${rows.length}</span><span class="spacer"></span>${button('拆出新子层','split','','',!count)}${button('移到其他子层','move','','',!count)}${button('移出当前子层','detach','','',!count)}${button('人工排除','exclude','','danger',!count)}${button('清空','clear-members','','',!count)}</div><div class="scroll members ${state.density==='detail'?'':'compact '+(state.density==='compact3'?'cols3':'')}" data-scroll="members">${rows.map(memberCard).join('')||'<div class="empty">没有匹配的 SKU</div>'}</div></section>`;
}
function childView() {
  return `<div class="workspace"><div class="toolbar"><input id="childQuery" type="search" placeholder="搜索子层 / SKU / 编码 / 商品" aria-label="搜索子层" value="${esc(state.childQuery)}">${selectField('childStatus','子层状态',[['all','全部状态'],['pending','待确认'],['confirmed','已确认'],['issue','有异常']])}<span class="muted">异常优先 · 名称排序 · 店铺 / 商品归类</span><span class="spacer"></span>${button('确认筛选结果','batch-confirm','','small')}${button('撤回筛选结果','batch-withdraw','','small')}</div><div class="layout">${rail()}${detail()}</div></div>`;
}
function parentTableRow(c) {
 const p=parentOf(c.id),m=representative(c);
 return `<div class="parent-row ${state.selectedChildren.has(c.id)?'selected':''}"><input type="checkbox" aria-label="选择子层 ${esc(c.id)}" data-select-child="${esc(c.id)}" ${state.selectedChildren.has(c.id)?'checked':''}>${photo(m)}<div><button class="link-button" data-action="locate-child" data-id="${esc(c.id)}">${esc(c.name)}</button><div class="text-line muted" title="${esc(m.skuName)}">${esc(m.skuName||'名称缺失')}</div><small>编码 ${esc(m.merchant||'未提供')} · 店铺 ${shopLabel(m)}</small></div><span>${c.members.length}</span>${statusChip(c)}<span class="${exceptions(c)?'error':''}">${exceptions(c)}</span><div>${p?button(esc(p.name),'parent',p.id,'link-button'):'<span class="muted">待归母层</span>'}</div></div>`;
}
function parentDetail() {
 const p=mother(state.motherId);
 if(!p) return `<aside class="parent-detail"><div class="detail-head"><h3>母层详情</h3><span class="spacer"></span>${button('查找母层','browse-parents')}</div><div class="empty">选择表格中的母层查看成员，或选中子层后新建母层。</div></aside>`;
 const rows=p.children.map(child).filter(c=>childText(c).includes(state.parentQuery.toLocaleLowerCase()));
 return `<aside class="parent-detail"><div class="detail-head"><div class="parent-name"><h3>${esc(p.name)}</h3><small>${esc(p.id)} · ${p.children.length} 子层 · ${p.children.reduce((n,id)=>n+child(id).members.length,0)} SKU</small></div>${statusChip(p)}${button('切换','browse-parents','','small')}</div><div class="toolbar">${button('修改名称','rename-parent',p.id)}${button('添加子层','parent-add',p.id)}${button(p.confirmed?'撤回确认':'确认母层',p.confirmed?'withdraw-parent':'confirm-parent',p.id,'primary',!p.confirmed&&!parentReady(p))}</div><div class="hint">${p.confirmed?'母层已确认':parentReady(p)?'所有子层已确认，可以确认母层。':'请先确认全部子层，再确认母层。'} 异常成员 ${parentExceptions(p)}</div><input class="parent-search" id="parentQuery" type="search" aria-label="搜索母层成员" placeholder="搜索母层内的子层 / SKU / 编码" value="${esc(state.parentQuery)}"><div class="batch"><label><input type="checkbox" data-all-parent ${rows.length&&rows.every(c=>state.selectedParentMembers.has(c.id))?'checked':''}> 筛选全选</label><span>已选 ${state.selectedParentMembers.size}</span><span class="spacer"></span>${button('移出母层','parent-remove','','',!state.selectedParentMembers.size)}</div><div class="scroll parent-members" data-scroll="parent-members">${rows.map(c=>`<div class="parent-member"><input type="checkbox" data-select-parent="${esc(c.id)}" aria-label="选择母层成员 ${esc(c.id)}" ${state.selectedParentMembers.has(c.id)?'checked':''}>${photo(representative(c))}<div>${button(esc(c.name),'locate-child',c.id,'link-button')}<small>${c.members.length} SKU · 异常 ${exceptions(c)}</small>${statusChip(c)}</div>${button('移出','remove-one-child',c.id,'small')}</div>`).join('')||'<div class="empty">没有匹配的子层</div>'}</div></aside>`;
}
function motherView() {
 const rows=motherFiltered(),s=sliced(rows,'mother'),selected=state.selectedChildren.size,visible=new Set(rows.map(c=>c.id)),hidden=[...state.selectedChildren].filter(id=>!visible.has(id)).length;
 return `<div class="workspace"><div class="toolbar">${button(`待归母层 ${overall().pending}`,'pending','','pending-button '+(state.assignment==='pending'?'active':''))}<input id="motherQuery" type="search" aria-label="搜索子层和母层" placeholder="搜索子层 / 母层 / SKU / 编码 / 商品" value="${esc(state.motherQuery)}">${selectField('assignment','归属筛选',[['all','全部归属'],['pending','待归母层'],['assigned','已归母层']])}${selectField('childConfirmation','子层确认筛选',[['all','子层：全部状态'],['pending','子层：待确认'],['confirmed','子层：已确认']])}${selectField('motherConfirmation','母层确认筛选',[['all','母层：全部状态'],['pending','母层：待确认'],['confirmed','母层：已确认']])}${selectField('exception','异常筛选',[['all','全部异常状态'],['yes','有异常'],['no','无异常']])}${selectField('manual','人工变动筛选',[['all','全部来源'],['yes','人工调整']])}${selectField('motherSort','子层排序',[['name','异常优先 → SKU 名称'],['code','异常优先 → 商家编码'],['shop','异常优先 → 店铺'],['product','异常优先 → 商品'],['id','异常优先 → 子层编号']])}</div><div class="mother-layout"><section class="table-panel"><div class="batch">${button('选择本页','select-page')}${button(`选择筛选结果（${rows.length}）`,'select-filtered')}<span class="selection-note">已选 ${selected}${hidden?`（${hidden} 个不在当前筛选中）`:''} · ${esc(state.selectionScope)}</span>${button('清空','clear-children','','',!selected)}<span class="spacer"></span>${button('新建母层','create-parent','','primary',!selected)}${button('归入现有母层','assign-parent','','',!selected)}${button('移出母层','remove-children','','',!selected)}</div><div class="scroll" data-scroll="mother-table"><div class="parent-row table-head"><span></span><span>代表图</span><span>子层 / 代表 SKU</span><span>SKU 数</span><span>确认状态</span><span>异常</span><span>所属母层</span></div>${s.rows.map(parentTableRow).join('')||'<div class="empty">没有匹配的子层</div>'}</div>${pager(s,'mother')}</section>${parentDetail()}</div></div>`;
}
function render() {
 const focus=document.activeElement,focusId=focus?.id,start=focus?.selectionStart,end=focus?.selectionEnd,scrolls={};
 document.querySelectorAll('[data-scroll]').forEach(el=>scrolls[el.dataset.scroll]=el.scrollTop);
 const g=overall();
 $('app').innerHTML=`<section class="panel"><div class="panel-heading"><h2>确认同款</h2><span class="muted">${state.scenario==='density'?'候选集合 · 大组排布预览':'原程序分组 · 批量维护'}</span><span class="spacer"></span>${button('撤销上一步','undo','','',!undoStack.length)}${button('重置此样本','reset')}</div><div class="summary-line"><span><b>${Object.keys(data.members).length}</b> SKU</span><span><b>${data.children.length}</b> 子层</span><span><b>${data.mothers.length}</b> 母层</span><span class="warn">待归母层 <b>${g.pending}</b></span><span>异常成员 <b>${g.issues}</b></span></div><div class="tabs">${button('子层 · SKU 同款确认','tab','child',state.tab==='child'?'active':'')}${button('母层 · 子层归属维护','tab','mother',state.tab==='mother'?'active':'')}<span class="context-note">先处理子层成员，再归入母层；母层可提前建立。</span></div>${state.tab==='child'?childView():motherView()}</section><footer class="savebar"><span class="gate ${g.ok?'ready':''}">${g.ok?'已满足整体确认条件':g.reasons.join(' · ')}</span><span class="spacer"></span><span class="saved">${esc(state.saved)}</span>${button('保存原型草稿','save')}${button('整体确认','complete','','primary',!g.ok)}</footer>`;
 document.querySelectorAll('[data-scroll]').forEach(el=>el.scrollTop=scrolls[el.dataset.scroll]||0);
 if(focusId&&$(focusId)){const el=$(focusId);el.focus();if(typeof start==='number'&&el.setSelectionRange)try{el.setSelectionRange(start,end);}catch{}}
}
function initialData(id) {
 const s=clone(raw.scenarios[id]);const keys=new Set(s.children.flatMap(c=>c.members));
 return {children:s.children,mothers:s.mothers,members:Object.fromEntries([...keys].map(k=>[k,clone(raw.members[k])]))};
}
function assertData(d=data) {
 const expected=Object.keys(d.members),seen=d.children.flatMap(c=>c.members),assigned=d.mothers.flatMap(p=>p.children),ids=new Set(d.children.map(c=>c.id));
 if(seen.length!==expected.length||new Set(seen).size!==seen.length||seen.some(id=>!d.members[id])||d.children.some(c=>!c.members.length)||ids.size!==d.children.length||assigned.length!==new Set(assigned).size||assigned.some(id=>!ids.has(id))||d.mothers.some(p=>!p.children.length)||new Set(d.mothers.map(p=>p.id)).size!==d.mothers.length)throw Error('分组完整性校验失败，已保留原状态。');
 if(d.children.some(c=>c.confirmed&&c.members.some(id=>memberIssue(d.members[id]))))throw Error('存在未处理异常的已确认子层');
 if(d.mothers.some(p=>p.confirmed&&p.children.some(id=>!d.children.find(c=>c.id===id).confirmed)))throw Error('母层确认条件不成立');
}
function loadScenario(id) {
 if(data)sessionScenarios.set(state.scenario,clone(data));
 state.scenario=id;data=sessionScenarios.get(id);let loaded=false;
 if(!data)try{const saved=JSON.parse(localStorage.getItem('confirmation-prototype-v3-'+id));if(saved){const actual=Object.keys(initialData(id).members).sort().join('|');if(Object.keys(saved.members).sort().join('|')!==actual)throw Error('样本不符');assertData(saved);data=saved;loaded=true;}}catch{}
 data=data||initialData(id);undoStack=[];state.childId=id==='density'&&child('SET-028')?'SET-028':data.children[0]?.id;state.motherId=data.mothers[0]?.id||null;state.childPage=state.motherPage=1;state.childQuery=state.memberQuery=state.motherQuery=state.parentQuery='';state.assignment=state.childStatus=state.childConfirmation=state.motherConfirmation=state.exception=state.manual='all';clearSelections();state.saved=loaded?'已恢复本机草稿':'尚未保存';$('scenario').value=id;render();
}
function clearSelections(){state.selectedMembers.clear();state.selectedChildren.clear();state.selectedParentMembers.clear();}
function clean() {
 data.children=data.children.filter(c=>c.members.length);const ids=new Set(data.children.map(c=>c.id));
 data.mothers.forEach(p=>{p.children=p.children.filter(id=>ids.has(id));if(!parentReady(p))p.confirmed=false;});data.mothers=data.mothers.filter(p=>p.children.length);
 if(!child(state.childId))state.childId=data.children[0]?.id;if(!mother(state.motherId))state.motherId=data.mothers[0]?.id||null;
 clearSelections();assertData();
}
function transaction(label,fn) {
 const before=clone(data);
 try{fn();clean();undoStack.push({label,data:before});if(undoStack.length>30)undoStack.shift();state.saved='有未保存的修改';closeModal();render();toast(label+'；可撤销');}catch(e){data=before;modalError(e.message);}
}
function changedChild(c){c.confirmed=false;c.manual=true;const p=parentOf(c.id);if(p)p.confirmed=false;}
function nextId(prefix,rows){let n=1;while(rows.some(r=>r.id===prefix+String(n).padStart(3,'0')))n++;return prefix+String(n).padStart(3,'0');}
function detachChildren(ids){data.mothers.forEach(p=>{if(p.children.some(id=>ids.includes(id))){p.confirmed=false;p.children=p.children.filter(id=>!ids.includes(id));}});}
function transferSku(ids,target){const dst=child(target);if(!dst)throw Error('请选择目标子层');if(membersOf(dst).some(m=>m.excluded))throw Error('请先撤销目标子层的人工排除');data.children.forEach(c=>{if(c.id!==target&&c.members.some(id=>ids.includes(id))){changedChild(c);c.members=c.members.filter(id=>!ids.includes(id));}});changedChild(dst);ids.forEach(id=>{if(!dst.members.includes(id))dst.members.push(id);data.members[id].excluded=false;data.members[id].excludedAgainst=[];data.members[id].basis='人工移组';});state.childId=target;}
function splitSku(ids,kind,name) {
 const relations=Object.fromEntries(ids.map(id=>[id,data.children.find(c=>c.members.includes(id)).members.filter(k=>k!==id)]));
 data.children.forEach(c=>{if(c.members.some(id=>ids.includes(id))){changedChild(c);c.members=c.members.filter(id=>!ids.includes(id));}});
 const batches=kind==='split'?[ids]:ids.map(id=>[id]);let first;
 batches.forEach(batch=>{const id=nextId('C-',data.children);first=first||id;data.children.push({id,name:name||id,confirmed:false,members:batch,source:'人工分组',manual:true});batch.forEach(k=>{if(kind==='exclude'){data.members[k].excluded=true;data.members[k].excludedAgainst=[...new Set([...(data.members[k].excludedAgainst||[]),...relations[k]])];}data.members[k].basis=kind==='exclude'?'人工排除':kind==='detach'?'人工移出，独立成层':'人工拆分';});});state.childId=first;
}
function assignChildren(ids,target){const dst=mother(target);if(!dst)throw Error('请选择目标母层');detachChildren(ids);dst.children.push(...ids);dst.confirmed=false;state.motherId=target;}
function toast(message){$('toastRoot').innerHTML=`<div class="toast">${esc(message)}</div>`;clearTimeout(toast.timer);toast.timer=setTimeout(()=>$('toastRoot').innerHTML='',4500);}

function openModal(title,body,footer='') {
 if(!$('modalRoot').children.length)returnFocus=document.activeElement;
 $('modalRoot').innerHTML=`<div class="modal-wrap"><section class="modal" role="dialog" aria-modal="true" aria-labelledby="modalTitle"><h2 id="modalTitle">${esc(title)}</h2><div class="modal-body">${body}<div class="error" id="modalError" role="alert"></div></div><div class="modal-actions">${button('取消','close-modal')}${footer}</div></section></div>`;
 requestAnimationFrame(()=>{if(!document.querySelector('.modal')?.contains(document.activeElement))document.querySelector('.modal input:not([type=checkbox]):not([type=radio]),.modal button')?.focus();});
}
function closeModal(){modal=null;$('modalRoot').innerHTML='';returnFocus?.isConnected&&returnFocus.focus();}
function modalError(message){if($('modalError'))$('modalError').textContent=message;else toast(message);}
function impact(title,text,fn){modal={kind:'impact',commit:fn};openModal(title,`<p>${text}</p><div class="note">结构变化会撤回受影响子层或母层的确认；空层自动清理，所有 SKU 保留。操作后可撤销。</div>`,button('确认执行','commit','','primary'));}
function openPicker(kind,ids=[],target=null) {modal={kind,ids:[...ids],target,query:'',page:1,pick:null,selected:new Set()};renderPicker();}
function pickerRows(){
 const q=modal.query.toLocaleLowerCase();let rows=[];
 if(modal.kind==='assign-parent'||modal.kind==='browse-parents')rows=data.mothers.map(p=>({id:p.id,title:p.name,sub:`${p.id} · ${p.children.length} 子层 · ${p.confirmed?'已确认':'待确认'}`,text:[p.id,p.name,...p.children.map(id=>childText(child(id)))].join(' ')}));
 if(modal.kind==='move')rows=data.children.filter(c=>c.id!==state.childId&&!membersOf(c).some(m=>m.excluded)).map(c=>({id:c.id,title:c.name,sub:`${c.members.length} SKU · ${parentOf(c.id)?.name||'待归母层'}`,text:childText(c),image:representative(c)}));
 if(modal.kind==='parent-add')rows=data.children.filter(c=>!mother(modal.target).children.includes(c.id)).map(c=>({id:c.id,title:c.name,sub:`${c.members.length} SKU · ${parentOf(c.id)?.name||'待归母层'} · ${c.confirmed?'已确认':'待确认'}`,text:childText(c),image:representative(c)}));
 if(modal.kind==='add-sku')rows=data.children.filter(c=>c.id!==modal.target).flatMap(c=>membersOf(c).map(m=>({id:m.id,title:m.skuName||m.sku,sub:`编码 ${m.merchant||'未提供'} · 来源 ${c.name}`,text:[m.skuName,m.sku,m.merchant,m.productName,m.shop,c.id,c.name].join(' '),image:m})));
 return rows.filter(r=>!q||r.text.toLocaleLowerCase().includes(q));
}
function renderPicker(preservePosition=false){
 const oldScroll=document.querySelector('.modal-list')?.scrollTop||0,oldPick=document.activeElement?.dataset?.pick;
 const labels={move:'选择目标子层','add-sku':'从其他子层添加 SKU','assign-parent':'选择目标母层','parent-add':'选择要添加的子层','browse-parents':'查找母层'};
 const rows=pickerRows(),pages=Math.max(1,Math.ceil(rows.length/20));modal.page=Math.max(1,Math.min(modal.page,pages));const list=rows.slice((modal.page-1)*20,modal.page*20),multi=['add-sku','parent-add'].includes(modal.kind);
 openModal(labels[modal.kind],`<input id="pickerQuery" type="search" aria-label="搜索目标" placeholder="搜索编号、名称、SKU 或商家编码" value="${esc(modal.query)}"><div class="note">${multi?`已选 ${modal.selected.size} 个（跨页保留）`:`当前选择：${esc(rows.find(r=>r.id===modal.pick)?.title||modal.pick||'尚未选择')}`} · 共 ${rows.length} 个结果。${modal.kind==='assign-parent'||modal.kind==='parent-add'?'已有归属的子层会从原母层转入目标母层。':''}</div>${multi?button('选择本页','picker-select-page'):''}<div class="modal-list">${list.map(r=>`<label class="modal-option"><input type="${multi?'checkbox':'radio'}" name="target" data-pick="${esc(r.id)}" ${(multi?modal.selected.has(r.id):modal.pick===r.id)?'checked':''}>${r.image?photo(r.image):''}<span><b>${esc(r.title)}</b><small>${esc(r.sub)}</small></span></label>`).join('')||'<div class="empty">没有匹配项</div>'}</div><div class="modal-pager">${button('上一页','picker-page',String(modal.page-1),'',modal.page===1)}<span>第 ${modal.page} / ${pages} 页</span>${button('下一页','picker-page',String(modal.page+1),'',modal.page===pages)}</div>`,button(modal.kind==='browse-parents'?'查看母层':'下一步：核对影响','picker-next','','primary',multi?!modal.selected.size:!modal.pick));
 if(preservePosition){if(oldPick)[...document.querySelectorAll('[data-pick]')].find(el=>el.dataset.pick===oldPick)?.focus({preventScroll:true});document.querySelector('.modal-list').scrollTop=oldScroll;}
}
function pickerNext(){
 const m=modal;
 if(m.kind==='browse-parents'){state.motherId=m.pick;state.selectedParentMembers.clear();state.parentQuery='';closeModal();render();return;}
 if(m.kind==='move'){const name=child(m.pick).name;impact('移动 SKU',`将选中的 <b>${m.ids.length}</b> 个 SKU 移到「${esc(name)}」。来源子层：${esc(data.children.filter(c=>c.members.some(id=>m.ids.includes(id))).map(c=>c.name).join('、'))}。`,()=>transaction('已移动 SKU',()=>transferSku(m.ids,m.pick)));}
 if(m.kind==='add-sku'){const ids=[...m.selected];impact('添加 SKU',`从其他子层移入 <b>${ids.length}</b> 个 SKU 到「${esc(child(m.target).name)}」。来源：${esc(data.children.filter(c=>c.members.some(id=>ids.includes(id))).map(c=>c.name).join('、'))}。`,()=>transaction('已添加 SKU',()=>transferSku(ids,m.target)));}
 if(m.kind==='assign-parent'||m.kind==='parent-add'){const ids=m.kind==='parent-add'?[...m.selected]:m.ids,target=m.kind==='parent-add'?m.target:m.pick;const old=[...new Set(ids.map(id=>parentOf(id)?.name).filter(Boolean))];impact('核对母层归属变化',`将 <b>${ids.length}</b> 个子层归入「${esc(mother(target).name)}」。${old.length?`原母层：${esc(old.join('、'))}。`:'当前均未归母层。'} 子层自身确认状态保持。`,()=>transaction('已更新母层归属',()=>assignChildren(ids,target)));}
}
function rename(kind,id){const item=kind==='parent'?mother(id):child(id);modal={kind:'rename',type:kind,id};openModal('修改'+(kind==='parent'?'母层':'子层')+'名称',`<label>名称<input id="newName" type="text" maxlength="100" value="${esc(item.name)}"></label><p class="muted">编号 ${esc(id)} 保持不变。${kind==='parent'?'保存后该母层恢复为待确认。':''}</p>`,button('保存名称','rename-save','','primary'));}
function createParent(){const ids=[...state.selectedChildren];if(!ids.length)return;modal={kind:'create-parent',ids};openModal('从所选子层新建母层',`<label>母层名称<input id="newName" type="text" maxlength="100" placeholder="输入方便识别的母层名称"></label><div class="note">已选 ${ids.length} 个子层，${ids.reduce((n,id)=>n+child(id).members.length,0)} 个 SKU。${ids.filter(id=>parentOf(id)).length} 个子层已有归属，创建时从原母层转入。子层无需全部确认即可建母层。</div><div class="modal-list">${ids.map(id=>`<div class="modal-option"><span>${esc(child(id).name)}<small>${esc(parentOf(id)?.name||'待归母层')}</small></span></div>`).join('')}</div>`,button('确认新建母层','create-parent-save','','primary'));}
function removeChildren(ids){ids=ids.filter(id=>parentOf(id));if(!ids.length){toast('选中的子层均在待归母层区域');return;}impact('移出母层',`将 <b>${ids.length}</b> 个子层从「${esc([...new Set(ids.map(id=>parentOf(id).name))].join('、'))}」移回待归母层区域。子层及 SKU 保留。`,()=>transaction('已移回待归母层',()=>detachChildren(ids)));}
function splitAction(kind,ids=[...state.selectedMembers]){if(!ids.length)return;const labels={split:'拆出新子层',detach:'移出当前子层',exclude:'人工排除'};
 if(kind==='split'){modal={kind:'split',ids};openModal(labels[kind],`<p>把所选 ${ids.length} 个 SKU 合并为一个新子层，原子层剩余成员保留。</p><label>新子层名称<input id="newName" type="text" maxlength="100" placeholder="可留空，使用新子层编号"></label><div class="note">新子层进入待归母层。原层为空时自动清理；受影响确认撤回。</div>`,button('确认拆分','split-save','','primary'));}
 else impact(labels[kind],`将 ${ids.length} 个 SKU 分别移出成为独立子层，进入待归母层。${kind==='exclude'?'这些成员会标记为人工排除，需要撤销排除或移入正常子层后才能确认。':''}`,()=>transaction(labels[kind],()=>splitSku(ids,kind)));
}
function reviewMember(id){const m=data.members[id];modal={kind:'review',id};openModal('核对异常依据',`<p>${esc(m.skuName||m.sku)}</p><div class="note">${m.missing?'样本缺少库存观测。':''}${needsMatchingReview(m)?'原记录的匹配状态尚待人工核查；请比较 SKU 和候选归属。':''}核对只记录你的处理说明，不补造库存、价格、图片或模型判断。请确认已核查商品来源，且该 SKU 的分组归属可继续确认。</div><label>核对说明<input id="reviewNote" type="text" placeholder="填写核查依据或处理说明" maxlength="500"></label>`,button('记录已核对','review-save','','primary'));}
function confirmChild(ids,confirmed){const blocked=ids.filter(id=>confirmed&&exceptions(child(id)));const eligible=ids.filter(id=>!blocked.includes(id));impact(confirmed?'确认子层':'撤回子层确认',`本次${confirmed?'确认':'撤回'} ${eligible.length} 个子层。${blocked.length?`${blocked.length} 个仍有异常，跳过并保留待处理状态。`:''}${!confirmed?'关联母层的确认也将撤回。':''}`,()=>transaction(confirmed?'已确认可确认的子层':'已撤回子层确认',()=>eligible.forEach(id=>{child(id).confirmed=confirmed;if(!confirmed&&parentOf(id))parentOf(id).confirmed=false;})));}
function sourceDialog(){modal={kind:'source'};openModal('真实样本与原型边界',`<ul class="source-list"><li>来源：本地 program_context.csv 的 600 个不同 SKU，以及只读数据库中的商品、店铺和库存观测。</li><li>“真实分组”保留 CSV 中 406 个原始 group_id，可检验几百个子层的搜索、分页与归属维护。</li><li>“大组密度”取 SET-030 / 028 / 029 / 026 四个候选集合（50 / 48 / 48 / 36 个真实 SKU），仅用于大组排布与编辑预览。候选集合不是已确认同款，也不是原始模型组。</li><li>23 张图片来自数据库记录的真实商品主图，均标注“商品图代填”；样本未提供对应 SKU 专属图。无图时保留缺失占位。</li><li>名称、商家编码、链接、价格均取现有记录；缺失字段明确保留。数据来自不同观测日期，不能据此视为一个冻结的正式分析批次。</li><li>两个场景的初始子层均未确认、未归母层。母层和人工编辑只在此原型内发生；草稿仅保存到本机浏览器，不写正式程序。</li></ul>`);}
function saveDraft(){try{assertData();localStorage.setItem('confirmation-prototype-v3-'+state.scenario,JSON.stringify(data));state.saved='本机草稿已保存 '+new Date().toLocaleTimeString('zh-CN');render();toast('原型草稿已保存到当前浏览器');return true;}catch(e){toast('保存未完成：'+e.message);return false;}}
function requestFilter(key,value){const apply=()=>{state[key]=value;state.motherPage=1;render();};if(!state.selectedChildren.size){apply();return;}modal={kind:'filter',apply};openModal('筛选变化后的已选子层',`<p>已有 ${state.selectedChildren.size} 个子层被选中。更改筛选后，可以保留跨页选择，或清空后重新选择。</p>`,button('清空选择后筛选','filter-clear')+button('保留选择并筛选','filter-keep','','primary'));}
document.addEventListener('click',event=>{
 const el=event.target.closest('[data-action]');if(!el||el.disabled)return;if(modal&&!el.closest('.modal'))return;const a=el.dataset.action,id=el.dataset.id;
 if(a==='close-modal'){closeModal();render();return;}
 if(a==='commit'){modal?.commit?.();return;}
 if(a==='tab'){state.tab=id;render();return;}
 if(a==='density'){state.density=id;render();return;}
 if(a==='child'||a==='locate-child'){state.childId=id;state.tab='child';state.memberQuery='';state.selectedMembers.clear();render();return;}
 if(a==='parent'){state.motherId=id;state.parentQuery='';state.selectedParentMembers.clear();render();return;}
 if(a==='page'){const [type,n]=id.split(':');state[type+'Page']=Number(n);render();document.querySelector(`[data-scroll="${type==='child'?'rail':'mother-table'}"]`)?.scrollTo(0,0);return;}
 if(a==='clear-members'){state.selectedMembers.clear();render();return;}
 if(a==='clear-children'){state.selectedChildren.clear();render();return;}
 if(a==='select-page'||a==='select-filtered'){const rows=a==='select-page'?sliced(motherFiltered(),'mother').rows:motherFiltered();rows.forEach(c=>state.selectedChildren.add(c.id));state.selectionScope=a==='select-page'?'按页累加':'筛选结果';render();return;}
 if(a==='pending'){requestFilter('assignment',state.assignment==='pending'?'all':'pending');return;}
 if(a==='filter-clear'||a==='filter-keep'){const fn=modal.apply;if(a==='filter-clear')state.selectedChildren.clear();closeModal();fn();return;}
 if(a==='move'){openPicker('move',[...state.selectedMembers]);return;}
 if(a==='add-sku'){openPicker('add-sku',[],state.childId);return;}
 if(['split','detach','exclude'].includes(a)){splitAction(a);return;}
 if(a==='split-save'){const m=modal,name=$('newName').value.trim();transaction('已拆出新子层',()=>splitSku(m.ids,'split',name));return;}
 if(a==='restore-member'){impact('撤销人工排除','该 SKU 保留在当前独立子层；缺失资料状态保留，不会自动合回原层。',()=>transaction('已撤销人工排除',()=>{data.members[id].excluded=false;data.members[id].excludedAgainst=[];data.members[id].basis='人工撤销排除';changedChild(data.children.find(c=>c.members.includes(id)));}));return;}
 if(a==='review-member'){reviewMember(id);return;}
 if(a==='review-save'){const m=modal,note=$('reviewNote').value.trim();if(!note){modalError('请填写核对说明');return;}transaction('已记录核对说明',()=>{data.members[m.id].reviewed=true;data.members[m.id].reviewNote=note;changedChild(data.children.find(c=>c.members.includes(m.id)));});return;}
 if(a==='member-menu'){modal={kind:'member-menu',id};openModal('SKU 操作',`<p>${esc(data.members[id].skuName||data.members[id].sku)}</p><div class="note">观测库存：${data.members[id].stock??'缺失'} · 观测时间：${esc(data.members[id].observedAt||'无观测记录')} · 排除关系：${(data.members[id].excludedAgainst||[]).length} 条</div><div class="toolbar">${button('拆出新子层','single-split',id)}${button('移到其他子层','single-move',id)}${button('移出当前子层','single-detach',id)}${button('人工排除','single-exclude',id,'danger')}${data.members[id].excluded?button('撤销排除','restore-member',id):''}</div>${data.members[id].reviewNote?`<div class="note">核对说明：${esc(data.members[id].reviewNote)}</div>`:''}`);return;}
 if(a.startsWith('single-')){state.selectedMembers=new Set([id]);if(a==='single-move')openPicker('move',[id]);else splitAction(a.slice(7),[id]);return;}
 if(a==='rename-child'||a==='rename-parent'){rename(a==='rename-child'?'child':'parent',id||state.childId);return;}
 if(a==='rename-save'){const m=modal,name=$('newName').value.trim();if(!name){modalError('请输入名称');return;}transaction('已修改名称',()=>{(m.type==='parent'?mother(m.id):child(m.id)).name=name;if(m.type==='parent')mother(m.id).confirmed=false;});return;}
 if(a==='confirm-child'||a==='withdraw-child'){confirmChild([id],a==='confirm-child');return;}
 if(a==='batch-confirm'||a==='batch-withdraw'){confirmChild(childFiltered().map(c=>c.id),a==='batch-confirm');return;}
 if(a==='create-parent'){createParent();return;}
 if(a==='create-parent-save'){const m=modal,name=$('newName').value.trim();if(!name){modalError('请输入母层名称');return;}transaction('已新建母层',()=>{detachChildren(m.ids);const newid=nextId('P-',data.mothers);data.mothers.push({id:newid,name,children:m.ids,confirmed:false});state.motherId=newid;});return;}
 if(a==='assign-parent'){openPicker('assign-parent',[...state.selectedChildren]);return;}
 if(a==='parent-add'){openPicker('parent-add',[],id);return;}
 if(a==='browse-parents'){openPicker('browse-parents');return;}
 if(a==='remove-children'){removeChildren([...state.selectedChildren]);return;}
 if(a==='parent-remove'){removeChildren([...state.selectedParentMembers]);return;}
 if(a==='remove-one-child'){removeChildren([id]);return;}
 if(a==='confirm-parent'){const p=mother(id);if(!parentReady(p)){toast('请先确认母层内所有子层');return;}impact('确认母层',`确认「${esc(p.name)}」及其 ${p.children.length} 个已确认子层的归属。`,()=>transaction('已确认母层',()=>{if(!parentReady(mother(id)))throw Error('子层尚未全部确认');mother(id).confirmed=true;}));return;}
 if(a==='withdraw-parent'){transaction('已撤回母层确认',()=>mother(id).confirmed=false);return;}
 if(a==='picker-page'){modal.page=Number(id);renderPicker();return;}
 if(a==='picker-select-page'){pickerRows().slice((modal.page-1)*20,modal.page*20).forEach(r=>modal.selected.add(r.id));renderPicker(true);return;}
 if(a==='picker-next'){pickerNext();return;}
 if(a==='source'){sourceDialog();return;}
 if(a==='image'){modal={kind:'image'};openModal('商品图代填',`${photo(data.members[id],true)}<p class="muted">真实商品主图；样本未提供该 SKU 专属图。</p>`);return;}
 if(a==='save'){saveDraft();return;}
 if(a==='complete'){if(!overall().ok){toast('还有待处理分组');return;}if(saveDraft()){modal={kind:'complete'};openModal('整体确认完成',`<p>全部 ${data.children.length} 个子层已归入 ${data.mothers.length} 个母层，子层和母层均已确认，异常已处理。</p><p>本次原型停留在确认步骤，草稿保存在本机浏览器。正式分析结果页未改动。</p>`);}return;}
 if(a==='undo'){const previous=undoStack.pop();if(previous){data=previous.data;clean();state.saved='有未保存的修改';render();toast('已撤销：'+previous.label);}return;}
 if(a==='reset'){impact('重置当前样本','恢复该场景的原始分组、未确认状态和未归母层状态。另一场景保留。已保存草稿直到再次保存才会被替换。',()=>transaction('已重置当前样本',()=>data=initialData(state.scenario)));return;}
});
document.addEventListener('change',event=>{
 const el=event.target,id=el.id;
 if(id==='scenario'){loadScenario(el.value);return;}
 if(el.dataset.selectMember){el.checked?state.selectedMembers.add(el.dataset.selectMember):state.selectedMembers.delete(el.dataset.selectMember);render();return;}
 if(el.hasAttribute('data-all-members')){visibleMembers().forEach(m=>el.checked?state.selectedMembers.add(m.id):state.selectedMembers.delete(m.id));render();return;}
 if(el.dataset.selectChild){el.checked?state.selectedChildren.add(el.dataset.selectChild):state.selectedChildren.delete(el.dataset.selectChild);state.selectionScope='手动选择';render();return;}
 if(el.dataset.selectParent){el.checked?state.selectedParentMembers.add(el.dataset.selectParent):state.selectedParentMembers.delete(el.dataset.selectParent);render();return;}
 if(el.hasAttribute('data-all-parent')){mother(state.motherId).children.map(child).filter(c=>childText(c).includes(state.parentQuery.toLocaleLowerCase())).forEach(c=>el.checked?state.selectedParentMembers.add(c.id):state.selectedParentMembers.delete(c.id));render();return;}
 if(el.dataset.pick){if(['add-sku','parent-add'].includes(modal.kind)){el.checked?modal.selected.add(el.dataset.pick):modal.selected.delete(el.dataset.pick);}else modal.pick=el.dataset.pick;renderPicker(true);return;}
 if(el.dataset.page){state[el.dataset.page+'Page']=Number(el.value)||1;render();return;}
 if(['assignment','childConfirmation','motherConfirmation','exception','manual'].includes(id)){requestFilter(id,el.value);return;}
 if(['childSize','motherSize'].includes(id)){state[id]=Number(el.value);state[id.replace('Size','Page')]=1;render();return;}
 if(['memberSort','motherSort','childStatus'].includes(id)){state[id]=el.value;state.childPage=state.motherPage=1;render();return;}
 if(id==='motherQuery'){requestFilter(id,el.value);return;}
});
document.addEventListener('input',event=>{
 const el=event.target,id=el.id;
 if(['childQuery','memberQuery','parentQuery'].includes(id)){state[id]=el.value;if(id==='childQuery')state.childPage=1;render();return;}
 if(id==='motherQuery'&&!state.selectedChildren.size){state[id]=el.value;state.motherPage=1;render();return;}
 if(id==='pickerQuery'){const pos=el.selectionStart;modal.query=el.value;modal.page=1;renderPicker();$('pickerQuery').focus();$('pickerQuery').setSelectionRange(pos,pos);}
});
document.addEventListener('keydown',event=>{
 if(event.key==='Enter'&&event.target.id==='motherQuery'&&state.selectedChildren.size){event.target.blur();return;}if(!modal)return;if(event.key==='Escape'){closeModal();render();event.preventDefault();return;}
 if(event.key==='Tab'){const focusable=[...document.querySelectorAll('.modal button:not(:disabled),.modal input:not(:disabled),.modal select,.modal a[href]')].filter(el=>el.offsetParent!==null);const first=focusable[0],last=focusable.at(-1);if(event.shiftKey&&document.activeElement===first){last.focus();event.preventDefault();}else if(!event.shiftKey&&document.activeElement===last){first.focus();event.preventDefault();}}
});
loadScenario('density');
