'use strict';
const $ = id => document.getElementById(id);
const token = location.hash.slice(1);
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const keyOf = m => '[' + [m.shop_key, m.offer_id, m.sku_id].map(JSON.stringify).join(', ') + ']';
let manifest, results = null, progress = null, setId, selected = new Set(), dirty = false;
const audit = {program:true, candidate_source:true, merchant_code:true, program_group:true};
async function request(path, data, binary=false) {
  const options = {headers:{'X-Local-Token':token}};
  if (data !== undefined) { options.method='POST'; options.headers['Content-Type']='application/json'; options.body=JSON.stringify(data); }
  const response = await fetch(path, options);
  if (!response.ok) { let msg; try { msg=(await response.json()).error; } catch (_) { msg=response.statusText; } throw new Error(msg); }
  return binary ? response.blob() : response.json();
}
function download(blob, name) { const a=document.createElement('a'); a.href=URL.createObjectURL(blob); a.download=name; a.click(); setTimeout(()=>URL.revokeObjectURL(a.href),1000); }
function candidate() { return manifest.sets.find(s=>s.id===setId); }
function state() { return progress?.sets.find(s=>s.id===setId); }
function changed() { state().confirmed=false; state().annotated_at=''; dirty=true; }
function selectSet(id) { setId=id; selected.clear(); render(); }
function render() {
  if (!manifest) return;
  const s=candidate(), st=state(), result=results?.[setId];
  $('set-select').innerHTML=manifest.sets.map(x=>'<option value="'+esc(x.id)+'" '+(x.id===setId?'selected':'')+'>'+esc(x.id)+' ('+x.members.length+')</option>').join('');
  $('set-list').innerHTML=manifest.sets.map(x=>'<button class="set-link '+(x.id===setId?'active':'')+'" data-set="'+esc(x.id)+'">'+esc(x.id)+' · '+x.members.length+' '+(progress?.sets.find(y=>y.id===x.id)?.confirmed?'✓':'')+'</button>').join('');
  $('set-name').textContent=s.id+' · '+s.members.length+' 个 SKU';
  $('set-meta').textContent='候选来源：'+s.candidate_source+'  |  规模层：'+s.stratum;
  $('set-state').textContent=st?.confirmed?'本集已确认':'尚未确认';
  $('progress').textContent='人工已确认 '+(progress?.sets.filter(x=>x.confirmed).length||0)+' / '+manifest.sets.length+' 集';
  $('baseline-status').textContent=results?'程序结果已导入':'程序模型结果尚未导入';
  $('program-warning').textContent=!result?'程序模型结果尚未导入；当前仅可查看样本。':result.complete?'程序结果：本集完成。程序组和编码均为线索，不是人工真值。':'程序结果：本集未完成，以下关系未给出同款或不同款结论。\n'+result.reasons.map(r=>JSON.stringify(r)).join('\n');
  $('program-details').hidden=!result;
  $('program-tasks').textContent=result?JSON.stringify({程序任务:result.snapshot.model_tasks,程序匹配:result.snapshot.production_matching},null,2):'';
  const enabled=!!results;
  for (const id of ['annotator','group-id','assign','split','undetermined','clear','confirm','relation','boundary-reason','add-boundary','save','excel','final']) $(id).disabled=!enabled;
  $('annotator').value=st?.annotator||'';
  const rowByKey=new Map((st?.members||[]).map(x=>[x.identity,x]));
  const modelMembers=new Map((result?.snapshot.members||[]).map(x=>[keyOf(x),x]));
  const modelGroups=new Map();
  for(const group of result?.snapshot.groups||[]) for(const ref of group.members) modelGroups.set(keyOf(ref),group);
  $('members').innerHTML=s.members.map((m,i)=>{
    const key=keyOf(m), row=rowByKey.get(key), model=modelMembers.get(key), group=modelGroups.get(key);
    const limit=[m.image_source==='product_main_same_observation'?'同次商品主图，非 SKU 专属图':'',m.name_source!=='observed'?'名称来源：'+m.name_source:'',m.evidence_note||''].filter(Boolean).join('；');
    const detail=model?{判断状态:model.matching_state,程序说明:model.matching_note,推荐:model.recommendation,候选组:model.candidate_groups,图文判断:model.image_judgments,模型任务:model.model_work}:{};
    return '<article class="member '+(selected.has(key)?'selected':'')+'"><div class="member-head"><input type="checkbox" data-member="'+i+'" '+(selected.has(key)?'checked ':'')+(!enabled?'disabled':'')+'><strong>'+esc(m.raw_sku_name||'（名称为空）')+'</strong></div>'+
      '<img data-image="'+esc(m.image_hash)+'" src="/asset/'+esc(m.image_hash)+'?token='+encodeURIComponent(token)+'" alt="SKU 图片">'+
      '<p>'+esc(m.product_name)+'</p><p class="muted">店铺 '+esc(m.shop_key)+' · 商品 '+esc(m.offer_id)+' · SKU '+esc(m.sku_id)+'</p>'+
      '<p>商家编码：'+esc(m.merchant_code||'无')+(m.code_ambiguous?'（有歧义）':'')+'</p>'+(limit?'<p class="warning">'+esc(limit)+'</p>':'')+
      '<p>程序组：'+esc(group?.id||'未导入')+' · '+esc(model?.matching_state||'')+'</p><p><span class="tag">人工：'+esc(!row?'未开始':row.status==='grouped'?'组 '+row.group_id:row.status==='undetermined'?'未判断：'+row.reason:'未分配')+'</span></p>'+
      (model?'<details><summary>程序判断与推荐</summary><pre>'+esc(JSON.stringify(detail,null,2))+'</pre></details>':'')+'</article>';
  }).join('');
  $('boundaries').innerHTML=(st?.boundaries||[]).map((b,i)=>'<div class="boundary-row">'+esc(b.left)+' ↔ '+esc(b.right)+'：'+(b.relation==='same'?'同款':'不同款')+' · '+esc(b.reason)+' <button data-remove-boundary="'+i+'">删除</button></div>').join('');
}
async function validate(final=false) { await request('/api/validate',{progress, final}); }
function selection() { if(!selected.size) throw new Error('请先选择成员'); return state().members.filter(x=>selected.has(x.identity)); }
function action(fn) { try { fn(); render(); } catch(e) { alert(e.message); } }
$('set-select').onchange=e=>selectSet(e.target.value);
$('set-list').onclick=e=>{ const b=e.target.closest('[data-set]'); if(b) selectSet(b.dataset.set); };
$('members').onchange=e=>{ if(e.target.matches('[data-member]')) { const k=keyOf(candidate().members[Number(e.target.dataset.member)]); e.target.checked?selected.add(k):selected.delete(k); render(); } };
$('members').onclick=e=>{ if(e.target.matches('[data-image]')) { $('large-image').src=e.target.src; $('image-dialog').showModal(); } };
$('close-image').onclick=()=>$('image-dialog').close();
$('annotator').onchange=e=>{ if(state().annotator!==e.target.value) { changed(); state().annotator=e.target.value; render(); } };
$('assign').onclick=()=>action(()=>{ const rows=selection(), group=$('group-id').value.trim(); if(!group) throw Error('请填写人工组号'); changed(); rows.forEach(r=>{r.status='grouped';r.group_id=group;r.reason='';}); selected.clear(); });
$('split').onclick=()=>action(()=>{ const rows=selection(), used=new Set(state().members.map(r=>r.group_id)); changed(); let n=1; rows.forEach(r=>{while(used.has('人工组-'+n)) n++; r.group_id='人工组-'+n;used.add(r.group_id);r.status='grouped';r.reason='';}); selected.clear(); });
$('clear').onclick=()=>action(()=>{const rows=selection(); changed(); rows.forEach(r=>{r.status='pending';r.group_id='';r.reason='';}); selected.clear();});
$('undetermined').onclick=()=>action(()=>{const rows=selection(), reason=prompt('请输入未判断原因'); if(!reason?.trim()) throw Error('未判断必须填写原因'); changed();rows.forEach(r=>{r.status='undetermined';r.group_id='';r.reason=reason.trim();});selected.clear();});
$('add-boundary').onclick=()=>action(()=>{const rows=selection(); if(rows.length!==2) throw Error('请选择两个成员'); const reason=$('boundary-reason').value.trim(); if(!reason) throw Error('请填写依据'); const pair=rows.map(r=>r.identity).sort(); const boundaries=state().boundaries; if(boundaries.some(b=>[b.left,b.right].sort().join('|')===pair.join('|'))) throw Error('该成员对已有边界记录'); changed(); boundaries.push({left:pair[0],right:pair[1],relation:$('relation').value,reason}); $('boundary-reason').value='';selected.clear();});
$('boundaries').onclick=e=>{const button=e.target.closest('[data-remove-boundary]'); if(button) action(()=>{changed();state().boundaries.splice(Number(button.dataset.removeBoundary),1);});};
$('confirm').onclick=async()=>{try {const st=state(), old=structuredClone(st); st.annotator=$('annotator').value.trim(); st.confirmed=true;st.annotated_at=new Date().toISOString();st.display_audit={...audit};try {await validate();} catch(e) {Object.assign(st,old);throw e;} dirty=true;render();} catch(e){alert(e.message);} };
$('load-baseline').onclick=async()=>{try {if(dirty&&!confirm('未保存的进度将被替换，继续吗？')) return; const path=$('baseline-path').value.trim(); if(!path) throw Error('请填写第四步结果目录'); const data=await request('/api/baseline',{path}); results=data.results;progress=data.progress;selected.clear();dirty=false;render();} catch(e){results=null;progress=null;selected.clear();dirty=false;render();alert(e.message);} };
$('save').onclick=async()=>{try {await validate();progress.saved_at=new Date().toISOString();download(new Blob([JSON.stringify(progress,null,2)],{type:'application/json'}),'sku-annotation-progress.json');dirty=false;} catch(e){alert(e.message);} };
$('restore').onchange=async e=>{try {if(!results) throw Error('请先导入程序结果');if(dirty&&!confirm('未保存的进度将被替换，继续吗？')) return;const value=JSON.parse(await e.target.files[0].text());await request('/api/validate',{progress:value});progress=value;dirty=false;selected.clear();render();} catch(err){alert(err.message);} finally {e.target.value='';}};
async function excel(final) {try {await validate(final);const blob=await request('/api/excel',{progress,final},true);download(blob,final?'sku-annotation-final.xlsx':'sku-annotation-draft.xlsx');if(final) download(new Blob([JSON.stringify(progress,null,2)],{type:'application/json'}),'sku-annotation-final.json');} catch(e){alert(e.message);}}
$('excel').onclick=()=>excel(false);$('final').onclick=()=>excel(true);
window.addEventListener('beforeunload',e=>{if(dirty){e.preventDefault();e.returnValue='';}});
request('/api/manifest').then(data=>{manifest=data;setId=data.sets[0].id;render();}).catch(e=>alert(e.message));
