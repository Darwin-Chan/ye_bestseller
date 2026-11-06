'use strict';
const $ = id => document.getElementById(id);
const token = location.hash.slice(1);
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const keyOf = m => '[' + [m.shop_key, m.offer_id, m.sku_id].map(JSON.stringify).join(', ') + ']';
const audit = {program:true, candidate_source:true, merchant_code:true, program_group:true};
let manifest, prices = {}, results = null, progress = null, current = '', selected = new Set(), dirty = false, annotator = '';
let entries = [], views = [];
async function request(path, data, binary=false) {
  const options={headers:{'X-Local-Token':token}};
  if(data!==undefined){options.method='POST';options.headers['Content-Type']='application/json';options.body=JSON.stringify(data);}
  const response=await fetch(path,options);
  if(!response.ok){let msg;try{msg=(await response.json()).error;}catch(_){msg=response.statusText;}throw Error(msg);}
  return binary?response.blob():response.json();
}
function download(blob,name){const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);}
function productLink(value){try{const u=new URL(value);if(['http:','https:'].includes(u.protocol))return '<a href="'+esc(value)+'" target="_blank" rel="noopener noreferrer">查看商品原链接</a>';}catch(_){}return '<span class="muted">商品源链接不可用</span>';}
function rebuild(){
  entries=[]; views=[];
  if(!results || !progress)return;
  const map=new Map();
  for(const s of manifest.sets){
    const st=progress.sets.find(x=>x.id===s.id), result=results[s.id];
    const rows=new Map(st.members.map(r=>[r.identity,r]));
    const models=new Map(result.snapshot.members.map(m=>[keyOf(m),m]));
    const programs=new Map();
    for(const g of result.snapshot.groups)for(const m of g.members)programs.set(keyOf(m),g);
    for(const m of s.members){
      const key=keyOf(m),row=rows.get(key),program=programs.get(key);
      let viewKey,label;
      if(row.status==='grouped'){viewKey=JSON.stringify(['human',row.group_id]);label='人工组 '+row.group_id;}
      else if(row.status==='undetermined'){viewKey=JSON.stringify(['undetermined']);label='未判断';}
      else {viewKey=JSON.stringify(['program',s.id,program.id]);label='程序组 '+program.id;}
      const entry={key,m,row,s,result,model:models.get(key),program,viewKey};entries.push(entry);
      if(!map.has(viewKey))map.set(viewKey,{key:viewKey,label,entries:[]});map.get(viewKey).entries.push(entry);
    }
  }
  views=[...map.values()];
  if(!map.has(current))current=views[0]?.key||'';
}
function colors(group){
  const out=new Map();
  for(const field of ['shop_key','offer_id','merchant_code']){
    const vals=[...new Set(group.map(e=>String(e.m[field]??'')))];
    if(vals.length<2)continue;
    const palette=new Map(vals.map((v,i)=>[v,'hsl('+Math.round(i*360/vals.length)+' 75% '+(i%2?84:91)+'%)']));
    for(const e of group){if(!out.has(e.key))out.set(e.key,{});out.get(e.key)[field]=palette.get(String(e.m[field]??''));}
  }
  return out;
}
function fieldText(value,color){return color?'<span class="field-color" data-color="'+esc(color)+'">'+esc(value)+'</span>':esc(value);}
function render(){
  if(!manifest)return;rebuild();
  const q=$('group-search').value.trim().toLowerCase();
  const visible=views.filter(v=>!q || (v.label+' '+v.entries.map(e=>[e.s.id,e.m.raw_sku_name,e.m.product_name,e.m.merchant_code,e.m.shop_key,e.m.offer_id,e.m.sku_id].join(' ')).join(' ')).toLowerCase().includes(q));
  const view=views.find(v=>v.key===current), group=view?.entries||[];
  $('set-select').innerHTML=visible.map((v,i)=>'<option value="'+i+'" '+(v.key===current?'selected':'')+'>'+esc(v.label)+' ('+v.entries.length+')</option>').join('');
  $('set-list').innerHTML=visible.map((v,i)=>'<button class="set-link '+(v.key===current?'active':'')+'" data-view="'+i+'">'+esc(v.label)+' · '+v.entries.length+(v.entries[0].row.status==='grouped'&&progress.confirmations[v.entries[0].row.group_id]?' ✓':'')+'</button>').join('');
  $('set-select').onchange=e=>{current=visible[Number(e.target.value)].key;render();};
  $('set-list').onclick=e=>{const b=e.target.closest('[data-view]');if(b){current=visible[Number(b.dataset.view)].key;render();}};
  $('set-name').textContent=view?view.label+' · '+group.length+' 个 SKU':'暂无同款组';
  $('set-meta').textContent=view?'': '请先导入程序结果';
  const groupId=group[0]?.row.status==='grouped'?group[0].row.group_id:null;
  $('set-state').textContent=groupId&&progress.confirmations[groupId]?'本组已确认':'尚未确认';
  const done=entries.filter(e=>e.row.status==='undetermined'||(e.row.status==='grouped'&&progress.confirmations[e.row.group_id])).length;
  $('progress').textContent='已处理 '+done+' / '+entries.length+' 个 SKU';
  $('baseline-status').textContent=results?'程序结果已导入':'程序模型结果尚未导入';
  const unfinished=[...new Set(group.filter(e=>!e.result.complete).map(e=>e.s.id))];
  $('program-warning').textContent=!results?'程序模型结果尚未导入，暂不能录入。':unfinished.length?'存在未完成程序判断：'+unfinished.join('、')+'。未完成不代表不同款。':'程序组、候选来源和编码均是线索，不是人工真值。';
  $('program-details').hidden=!group.length;
  $('program-tasks').textContent=JSON.stringify([...new Map(group.map(e=>[e.s.id,{SET:e.s.id,程序任务:e.result.snapshot.model_tasks,未完成原因:e.result.reasons}])).values()],null,2);
  for(const id of ['annotator','group-id','assign','split','undetermined','clear','confirm','relation','boundary-reason','add-boundary','save','excel','final','select-all','clear-selection'])$(id).disabled=!results;
  $('annotator').value=annotator;
  $('selection-count').textContent='已选择 '+selected.size+' 个 SKU';
  const palette=colors(group);
  $('members').innerHTML=group.map(e=>{
    const m=e.m,row=e.row,model=e.model,c=palette.get(e.key)||{};
    const limit=[m.image_source==='product_main_same_observation'&&m.single_sku!==true?'同次商品主图，非 SKU 专属图':'',m.name_source!=='observed'?'名称来源：'+m.name_source:'',m.evidence_note||''].filter(Boolean).join('；');
    const detail=model?{判断状态:model.matching_state,程序说明:model.matching_note,推荐:model.recommendation,候选组:model.candidate_groups,图文判断:model.image_judgments,模型任务:model.model_work}:{};
    const index=entries.indexOf(e);
    return '<article class="member '+(selected.has(e.key)?'selected':'')+'"><div class="member-head"><input type="checkbox" data-member="'+index+'" '+(selected.has(e.key)?'checked':'')+'><strong>'+esc(m.raw_sku_name||'（名称为空）')+'</strong></div>'+
      '<img data-image="1" src="/asset/'+esc(m.image_hash)+'?token='+encodeURIComponent(token)+'" alt="SKU 图片">'+
      '<p>'+esc(m.product_name)+'</p><p>'+productLink(m.product_url)+'</p><p class="muted">店铺 '+fieldText(m.shop_key,c.shop_key)+' · 商品 '+fieldText(m.offer_id,c.offer_id)+' · SKU '+esc(m.sku_id)+'</p>'+
      '<p>商家编码：'+fieldText(m.merchant_code||'无',c.merchant_code)+(m.code_ambiguous?'（有歧义）':'')+'</p><p>SKU 价格：'+(prices[e.key] == null?'未知':'¥'+esc(prices[e.key]))+'</p>'+(limit?'<p class="warning">'+esc(limit)+'</p>':'')+
      '<p>来源：'+esc(e.s.id)+' · '+esc(e.s.candidate_source)+'</p><p>程序组：'+esc(e.program.id)+' · '+esc(model?.matching_state||'')+'</p><p><span class="tag">人工：'+esc(row.status==='grouped'?'组 '+row.group_id:row.status==='undetermined'?'未判断：'+row.reason:'未分配')+'</span></p>'+
      (model?'<details><summary>程序判断与推荐</summary><pre>'+esc(JSON.stringify(detail,null,2))+'</pre></details>':'')+'</article>';
  }).join('');
  $('members').querySelectorAll('[data-color]').forEach(el=>{el.style.backgroundColor=el.dataset.color;});
  const boundaries=progress?[...progress.sets.flatMap(s=>s.boundaries),...progress.cross_boundaries]:[];
  const relevant=boundaries.filter(b=>group.some(e=>e.key===b.left||e.key===b.right));
  $('boundaries').innerHTML=relevant.map(b=>'<div class="boundary-row">'+esc(b.left)+' ↔ '+esc(b.right)+'：'+(b.relation==='same'?'同款':'不同款')+' · '+esc(b.reason)+' <button data-remove="'+boundaries.indexOf(b)+'">删除</button></div>').join('');
}
function chosen(){const rows=entries.filter(e=>selected.has(e.key));if(!rows.length)throw Error('请先选择成员');return rows;}
function who(){const name=$('annotator').value.trim();if(!name)throw Error('请填写标注人');annotator=name;return name;}
function invalidate(rows){for(const e of rows)if(e.row.group_id)delete progress.confirmations[e.row.group_id];dirty=true;}
function action(fn){try{fn();render();}catch(e){alert(e.message);}}
function newGroup(){const used=new Set(entries.map(e=>e.row.group_id));let n=1;while(used.has('人工组-'+n))n++;return '人工组-'+n;}
$('group-search').oninput=render;
$('annotator').oninput=e=>{annotator=e.target.value;};
$('members').onchange=e=>{if(e.target.matches('[data-member]')){const key=entries[Number(e.target.dataset.member)].key;e.target.checked?selected.add(key):selected.delete(key);render();}};
$('members').onclick=e=>{if(e.target.matches('[data-image]')){$('large-image').src=e.target.src;$('image-dialog').showModal();}};
$('close-image').onclick=()=>$('image-dialog').close();
$('select-all').onclick=()=>{for(const e of views.find(v=>v.key===current)?.entries||[])selected.add(e.key);render();};
$('clear-selection').onclick=()=>{selected.clear();render();};
$('assign').onclick=()=>action(()=>{const rows=chosen(),group=$('group-id').value.trim();if(!group)throw Error('请填写目标组号');who();invalidate([...rows,...entries.filter(e=>e.row.group_id===group)]);rows.forEach(e=>Object.assign(e.row,{status:'grouped',group_id:group,reason:'',annotator:'',annotated_at:''}));current=JSON.stringify(['human',group]);selected.clear();});
$('split').onclick=()=>action(()=>{const rows=chosen();who();invalidate(rows);rows.forEach(e=>{const group=newGroup();Object.assign(e.row,{status:'grouped',group_id:group,reason:'',annotator:'',annotated_at:''});});selected.clear();});
$('clear').onclick=()=>action(()=>{const rows=chosen();invalidate(rows);rows.forEach(e=>Object.assign(e.row,{status:'pending',group_id:'',reason:'',annotator:'',annotated_at:''}));selected.clear();});
$('undetermined').onclick=()=>action(()=>{const rows=chosen(),name=who(),reason=prompt('请输入未判断原因');if(!reason?.trim())throw Error('未判断必须填写原因');invalidate(rows);rows.forEach(e=>Object.assign(e.row,{status:'undetermined',group_id:'',reason:reason.trim(),annotator:name,annotated_at:new Date().toISOString(),display_audit:{...audit}}));selected.clear();});
$('add-boundary').onclick=()=>action(()=>{const rows=chosen(),name=who();if(rows.length!==2)throw Error('请选择两个成员');const reason=$('boundary-reason').value.trim();if(!reason)throw Error('请填写依据');const [a,b]=rows;const pair=[a.key,b.key].sort();const all=[...progress.sets.flatMap(s=>s.boundaries),...progress.cross_boundaries];if(all.some(x=>[x.left,x.right].sort().join('|')===pair.join('|')))throw Error('该成员对已有边界记录');invalidate(rows);const boundary={left:pair[0],right:pair[1],relation:$('relation').value,reason,annotator:name,annotated_at:new Date().toISOString()};(a.s.id===b.s.id?progress.sets.find(s=>s.id===a.s.id).boundaries:progress.cross_boundaries).push(boundary);$('boundary-reason').value='';selected.clear();});
$('boundaries').onclick=e=>{const b=e.target.closest('[data-remove]');if(!b)return;action(()=>{const all=[...progress.sets.flatMap(s=>s.boundaries),...progress.cross_boundaries],item=all[Number(b.dataset.remove)];invalidate(entries.filter(x=>x.key===item.left||x.key===item.right));for(const list of [...progress.sets.map(s=>s.boundaries),progress.cross_boundaries]){const i=list.indexOf(item);if(i>=0)list.splice(i,1);}});};
async function validate(final=false){await request('/api/validate',{progress,final});}
$('confirm').onclick=async()=>{let before;try{const name=who(),view=views.find(v=>v.key===current);if(!view||view.entries[0].row.status==='undetermined')throw Error('请先选择需要确认的同款组');before=structuredClone(progress);let group=view.entries[0].row.group_id;if(!group){group=newGroup();for(const e of view.entries)Object.assign(e.row,{status:'grouped',group_id:group,reason:''});}const members=entries.filter(e=>e.row.status==='grouped'&&e.row.group_id===group).map(e=>e.key).sort();const all=[...progress.sets.flatMap(s=>s.boundaries),...progress.cross_boundaries];const boundary_snapshot=structuredClone(all.filter(b=>members.includes(b.left)||members.includes(b.right)));progress.confirmations[group]={members,annotator:name,annotated_at:new Date().toISOString(),display_audit:{...audit},boundary_snapshot};await validate();current=JSON.stringify(['human',group]);dirty=true;render();}catch(e){if(before)progress=before;render();alert(e.message);}};
$('load-baseline').onclick=async()=>{try{if(dirty&&!confirm('未保存的进度将被替换，继续吗？'))return;const path=$('baseline-path').value.trim();if(!path)throw Error('请填写第四步结果目录');const data=await request('/api/baseline',{path});results=data.results;progress=await request('/api/migrate',{progress:data.progress});current='';selected.clear();dirty=false;render();}catch(e){results=null;progress=null;selected.clear();dirty=false;render();alert(e.message);}};
$('save').onclick=async()=>{try{await validate();progress.saved_at=new Date().toISOString();download(new Blob([JSON.stringify(progress,null,2)],{type:'application/json'}),'sku-annotation-progress.json');dirty=false;}catch(e){alert(e.message);}};
$('restore').onchange=async e=>{try{if(!results)throw Error('请先导入程序结果');if(dirty&&!confirm('未保存的进度将被替换，继续吗？'))return;const value=JSON.parse(await e.target.files[0].text());progress=await request('/api/migrate',{progress:value});dirty=false;selected.clear();current='';render();}catch(err){alert(err.message);}finally{e.target.value='';}};
async function excel(final){try{await validate(final);const blob=await request('/api/excel',{progress,final},true);download(blob,final?'sku-annotation-final.xlsx':'sku-annotation-draft.xlsx');if(final)download(new Blob([JSON.stringify(progress,null,2)],{type:'application/json'}),'sku-annotation-final.json');}catch(e){alert(e.message);}}
$('excel').onclick=()=>excel(false);$('final').onclick=()=>excel(true);
window.addEventListener('beforeunload',e=>{if(dirty){e.preventDefault();e.returnValue='';}});
Promise.all([request('/api/manifest'),request('/api/prices')]).then(([data,values])=>{manifest=data;prices=values;render();}).catch(e=>alert(e.message));
