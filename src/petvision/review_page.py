"""本地页面，无外部资源。"""
REVIEW_HTML = r"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PetVision · 食盆到访</title>
<style>
*{box-sizing:border-box}body{margin:auto;max-width:1160px;padding:18px;background:#f3f5f3;color:#203731;font:15px/1.65 system-ui}
header,nav,.line{display:flex;align-items:center;gap:10px;flex-wrap:wrap}header{justify-content:space-between}
h1{font-size:22px}h2{font-size:18px;margin:6px 0}section,article{background:white;border:1px solid #dbe4e0;border-radius:14px;padding:16px;margin:14px 0;overflow:auto}
button,input,select{font:inherit;border:1px solid #bbcfc8;background:white;border-radius:7px;padding:5px 10px;color:inherit;max-width:100%}
button,a{cursor:pointer;color:#12675d}button:hover,button.active{background:#12675d;color:white}
table{border-collapse:collapse;width:100%;white-space:nowrap;text-align:right}td,th{padding:6px;border-bottom:1px solid #edf0ed}td button{border:0;font-variant-numeric:tabular-nums}
video{width:min(100%,480px);background:#172923;border-radius:8px;display:block;margin:10px 0}
small,summary{color:#536960}summary{cursor:pointer}.warn,#error{color:#9b481c}fieldset{border:1px solid #ceddd6;margin:10px 0;min-width:0}
p{margin:6px 0}#error{position:sticky;top:0;background:#fff6dc}label{display:inline-grid;margin:4px}
</style>
<header><h1>PetVision · 食盆到访</h1><nav><button id="daily">日报</button><button id="samples">抽样复核</button><a href="/calibrate">区域标定</a></nav></header>
<div id="error" role="alert"></div>
<div id="filters" class="line">上海时间 <input type="date" id="day"><button id="legacy">无日期历史</button></div>
<main></main>
<script>
const $=q=>document.querySelector(q), main=$('main'), day=$('#day');
const names={cat:'猫',dog:'狗',unknown:'未知',count:'到访',system:'系统',manual:'补记',seconds:'停留秒数',confirmed:'人工确认进食',suspected:'自动疑似进食',pending:'全部待复核',unclear:'看不清',valid:'有效',gap:'采集缺口',partial:'画面不足',ready:'可回看',missing:'丢失或缺片',expired:'已过期',interrupted:'已中断',pendingClip:'生成中',generating:'生成中',completed:'已结束',merged:'已合并',duplicate:'重复补记',empty:'无到访',visits:'有到访'};
const nameOf=x=>Object.hasOwn(names,x)?names[x]:x;
function el(parent,tag,text,cls){
 const e=document.createElement(tag);parent.append(e);
 if(text!=null)e.textContent=text;if(cls)e.className=cls;return e
}
function button(parent,text,fn,active){
 const b=el(parent,'button',text,active?'active':'');b.onclick=fn;return b
}
function select(parent,values,current){
 const s=el(parent,'select');
 for(const v of values){let opt=el(s,'option',nameOf(v)||'未确认');opt.value=v;opt.selected=v===current}return s
}
function range(v){return v.started_at+' ～ '+v.ended_at}
function play(parent,url){let video=el(parent,'video');video.controls=true;video.muted=true;video.preload='none';video.src=url;video.onerror=()=>el(parent,'p','回放不可用，请刷新核对。','warn')}
async function api(url,body){
 $('#error').textContent='';
 const r=await fetch(url,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{cache:'no-store'});
 const data=await r.json();if(!r.ok)throw Error(data.error);return data
}
window.onunhandledrejection=e=>$('#error').textContent=e.reason.message;
let mode='daily',filter=[],serial=0;
async function load(next=mode){
 mode=next;const id=++serial;
 $('#filters').hidden=mode==='samples';$('#filters').style.display=mode==='samples'?'none':'flex';
 for(const x of ['daily','samples','legacy'])$('#'+x).className=x===mode?'active':'';
 main.replaceChildren();
 if(mode==='samples'){
  let data=await api('/api/samples');if(id!==serial)return;
  el(main,'h2','抽样复核 · 未复核 '+data.unreviewed+' 段');
  for(const [id,b] of Object.entries(data.batches))el(main,'p',id+' · 未复核 '+b.unreviewed+' 段 · 统一到期 '+b.expires_at);
  for(const s of data.samples)sample(s);return
 }
 let data=await api('/api/day?day='+day.value);if(id!==serial)return;day.value=data.day;
 if(mode==='legacy'){list(data.legacy);return}
 const box=el(main,'section'),c=data.coverage.seconds;
 el(box,'h2',!c.valid?(c.unknown===86400?'覆盖未知':'无采集数据'):(c.gap||c.unknown?'部分覆盖':data.events.length?'采集完整':'采集完整 · 无到访'));
 const total=Object.values(data.summary).reduce((t,r)=>t+r.count,0);
 const extra=Object.values(data.summary).reduce((t,r)=>t+r.manual,0);
 const counts=el(box,'p',null,'line');
 for(const [k,n] of [['count',total],['system',total-extra],['manual',extra]])
  button(counts,nameOf(k)+' '+n+' 次',()=>{filter=['全部',k];show()});
 const d=el(box,'details');el(d,'summary',Object.entries(c).map(([k,v])=>nameOf(k)+' '+Number(v.toFixed(3))+' 秒').join(' / '));
 for(const r of data.coverage.ranges)el(d,'div',nameOf(r.status)+' '+range(r));
 const table=el(box,'table'),head=el(table,'tr');el(head,'th','物种');
 for(const k in data.summary.cat)el(head,'th',nameOf(k));
 let details;
 for(const [sp,row] of Object.entries(data.summary)){
  let tr=el(table,'tr');el(tr,'th',nameOf(sp));
  for(const [k,v] of Object.entries(row))button(el(tr,'td'),Number(v.toFixed(3)),()=>{filter=[sp,k];show()})
 }
 el(box,'small','点击数字筛选。跨日到访只在开始日计次。自动疑似进食已包含在全部待复核中。');
 details=el(main,'div');
 function show(){
  details.replaceChildren();let [sp,key]=filter;
  let rows=sp?data.events.filter(v=>(sp==='全部'||v.effective_species===sp)&&v.metrics.includes(key)):data.events;
  if(sp)button(details,nameOf(sp)+' · '+nameOf(key)+' × 清除',()=>{filter=[];show()});
  list(rows,details)
 }show()
}
function list(rows,parent=main){
 const bar=el(parent,'div',null,'line');el(bar,'h2','时间轴 · '+rows.length+' 条');
 const status=select(bar,['全部状态','completed','interrupted']);
 const species=select(bar,['全部物种','cat','dog','unknown']);
 const out=el(parent,'div');
 function draw(){out.replaceChildren();for(const v of rows){
  if(status.selectedIndex&&v.status!==status.value||species.selectedIndex&&(v.effective_species||v.human_species||v.species)!==species.value)continue;
  const card=el(out,'article');
  el(card,'h2',[nameOf(v.effective_species||v.human_species||v.species),v.zone,v.review_label||'待复核',nameOf(v.source),nameOf(v.status)].join(' · '));
  el(card,'p',range(v)+' · 当日 '+(v.day_seconds??v.duration_s)+' 秒 · '+v.event_id);
  if(v.source==='manual'){el(card,'small','来源抽样 '+v.sample_id);continue}
  if(v.sample_id)el(card,'small','已关联抽样 '+v.sample_id);
  el(card,'p','整次 '+v.duration_s+' 秒 · 最大同框 '+v.max_count+' · 原判 '+nameOf(v.species)+' / '+v.prediction+' · 版本 '+(v.version||'未知'));
  const c=v.clip;
  el(card,'p','短片 '+(c.status==='pending'?'生成中':nameOf(c.status))+' '+(c.duration_s?range(c)+' · '+c.duration_s+' 秒':'')+' '+(c.strategy||'')+' '+(c.fallback_reason?'回退原因 '+c.fallback_reason:c.reason||''));
  for(const r of v.evidence||[])el(card,'small','动作 '+range(r)+' 可见度 '+(r.visibility??v.visibility??'未知'));
  if(c.covered===false||v.evidence?.length&&c.covered==null)el(card,'p','短片未完整覆盖动作或无法核验，请勿据此判为路过。','warn');
  if(c.status==='ready'||c.status==='partial')play(card,'/clips/'+encodeURIComponent(c.name));
  for(const [key,choices] of [['human_species',['cat','dog','看不清']],['review_label',['进食','路过','停留','看不清']]]){
   const line=el(card,'p',null,'line');el(line,'span',key==='human_species'?'人工物种':'人工行为');
   for(const value of choices)button(line,nameOf(value),async()=>{await api('/api/events/'+encodeURIComponent(v.event_id)+'/review',{revision:v.revision,[key]:value});await load()},value===v[key])
  }
 }}status.onchange=species.onchange=draw;draw()
}
function sample(s){
 const card=el(main,'article'),a=s.annotation;
 el(card,'h2',s.batch_id+' · '+s.sample_id+' · '+(s.expired?'已过期，':'')+(a?'已复核 · '+nameOf(a.result):'未复核'));
 el(card,'p','计划 '+range(s)+' · 批次到期 '+s.expires_at);
 for(const r of s.valid||[])el(card,'p','有效 '+range(r));
 el(card,'small',[s.status,s.reason].filter(Boolean).join(' '));
 if(s.playable)play(card,'/sample-video/'+encodeURIComponent(s.sample_id));
 else el(card,'p','录像不可用','warn');
 async function save(payload){
  await api('/api/samples/'+encodeURIComponent(s.sample_id)+'/annotation',{revision:a?.revision||0,...payload});await load()
 }
 if(s.playable||a){
  const form=el(card,'details');form.open=!a;el(form,'summary',a?'修订观察（重新核对补记）':'先记录有效画面内的全部观察');
  const result=select(form,['visits','empty','unclear'],a?.result);
  const fields=el(form,'div');
  function field(p,title,value=''){const l=el(p,'label',title),i=el(l,'input');i.value=value;return i}
  function times(p,v){
   const start=field(p,'开始',v.started_at),end=field(p,'结束',v.ended_at);
   return ()=>({started_at:start.value,ended_at:end.value})
  }
  function add(v={}){
   const f=el(fields,'fieldset'),read=times(f,v.started_at?v:s.valid[0]),zone=field(f,'区域',v.zone||s.zone||'food_bowl');
   const sp=select(f,['unknown','cat','dog','看不清'],v.species),behavior=select(f,['','进食','停留','路过','看不清'],v.behavior);
   const complete=el(el(f,'label','整次可见'),'input');complete.type='checkbox';complete.checked=v.complete??true;
   const actions=el(f,'div');
   function action(r){const p=el(actions,'p','动作 ');p.read=times(p,r);button(p,'移除',()=>p.remove())}
   for(const r of v.actions||[])action(r);
   button(f,'添加动作时段',()=>action(read()));button(f,'移除到访',()=>f.remove());
   f.read=()=>({...read(),complete:complete.checked,zone:zone.value,species:sp.value,behavior:behavior.value,actions:Array.from(actions.children,p=>p.read())})
  }
  for(const v of a?.visits||[{}])add(v);
  const more=button(form,'添加到访',()=>add());
  result.onchange=()=>fields.hidden=more.hidden=result.value!=='visits';result.onchange();
  button(form,'保存观察',()=>save({result:result.value,visits:fields.hidden?[]:Array.from(fields.children,f=>f.read())}))
 }
 if(!a)return;
 el(card,'h2','系统对照 · '+s.comparison.length+' 条');
 for(const e of s.comparison)el(card,'p',[e.event_id,e.zone,range(e),nameOf(e.species),e.prediction,e.version,e.rerun?'事后重跑':''].join(' '));
 for(const v of s.matches){
  el(card,'p',[range(v),v.zone,nameOf(v.species),v.behavior,v.resolution==='pending'?'待核对':nameOf(v.resolution),v.linked_id].join(' '));
  function decide(decision,event_id){return save({index:v.index,decision,event_id})}
  if(!v.candidates.length)button(card,'确认独立补记',()=>decide('add'));
  for(const id of v.candidates)button(card,'确认合并到 '+id,()=>decide('merge',id));
  button(card,'留待核对',()=>decide('pending'))
 }
}
for(const x of ['daily','samples','legacy'])$('#'+x).onclick=()=>{filter=[];load(x)};
day.onchange=()=>load('daily');load()
</script></html>"""
