"""The resource dashboard page (one self-contained HTML document).

Everything machine-supplied is put on the page with textContent, never as
HTML: names and hardware strings come from the machines themselves.
"""

LOGIN_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>1cmd</title><body style="font:16px system-ui;margin:3rem auto;max-width:24rem;padding:0 1rem">
<form method="post" id="f"><p>Opening your dashboard…</p>
<noscript><button style="font:inherit;padding:.5rem 1rem">Open dashboard</button></noscript></form>
<script>document.getElementById("f").submit()</script>"""

DENIED_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>1cmd</title><body style="font:16px system-ui;margin:3rem auto;max-width:24rem;padding:0 1rem">
<h1 style="font-size:1.25rem">1cmd dashboard</h1>
<p>__MSG__</p><p>Send <b>.dash</b> to your bot for a sign-in link.</p>"""

DASH_PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>1cmd · machines</title>
<style>
:root{--plane:#f9f9f9;--surface:#fff;--ink:#191919;--ink2:#666;--hair:#e7e7e7;--ring:rgba(11,11,11,.10);
--fill:#257de0;--track:#cce3fd;--warn:#fbb315;--warn-track:#fdecc4;--crit:#dc3c3d;--crit-track:#f8d4d4;
--good:#0aac23;--off:#9c9c9c}
@media (prefers-color-scheme:dark){:root{--plane:#0b0b0b;--surface:#191919;--ink:#efefef;--ink2:#9c9c9c;--hair:#303030;
--ring:rgba(255,255,255,.10);--fill:#338ced;--track:#0e3d7e;--warn-track:#4a3a12;--crit-track:#4c1c1c}}
*{box-sizing:border-box}
body{margin:0;background:var(--plane);color:var(--ink);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1280px;margin:0 auto;padding:20px 16px 48px}
header{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;margin-bottom:16px}
h1{font-size:18px;margin:0;font-weight:600}
#stamp{color:var(--ink2);font-size:12px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:16px}
.tile,.card{background:var(--surface);border-radius:10px;box-shadow:0 0 0 1px var(--ring)}
.tile{padding:12px 14px}
.tile .l{color:var(--ink2);font-size:12px}
.tile .v{font-size:24px;font-weight:600;font-variant-numeric:tabular-nums}
.tile .s{color:var(--ink2);font-size:12px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(340px,100%),1fr));gap:12px;align-items:start}
.card{padding:14px}
.card.off{opacity:.62}
.top{display:flex;justify-content:space-between;gap:8px;align-items:baseline}
.name{font-weight:600;font-size:15px;overflow-wrap:anywhere}
.state{font-size:12px;white-space:nowrap;color:var(--ink2)}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:5px;background:var(--off)}
.on .dot{background:var(--good)}
.hw{color:var(--ink2);font-size:12px;margin:2px 0 10px;overflow-wrap:anywhere}
.alert{font-size:12px;margin:0 0 8px;padding:6px 8px;border-radius:6px;background:var(--crit-track)}
.alert.w{background:var(--warn-track)}
.rows{display:grid;grid-template-columns:auto 1fr auto;gap:6px 10px;align-items:center}
.rows .k{color:var(--ink2);font-size:12px;white-space:nowrap}
.rows .f{font-size:12px;font-variant-numeric:tabular-nums;text-align:right;white-space:nowrap}
.m{height:8px;border-radius:4px;background:var(--track);overflow:hidden;min-width:60px}
.m>i{display:block;height:100%;border-radius:4px;background:var(--fill)}
.m.w{background:var(--warn-track)}.m.w>i{background:var(--warn)}
.m.c{background:var(--crit-track)}.m.c>i{background:var(--crit)}
.sep{grid-column:1/-1;height:1px;background:var(--hair);margin:4px 0}
.gpu2{display:grid;grid-template-columns:1fr 1fr;gap:6px}
.note{color:var(--ink2);font-size:12px;margin-top:8px}
code{font:12px ui-monospace,Menlo,monospace;background:var(--plane);padding:2px 4px;border-radius:4px;overflow-wrap:anywhere}
.filters{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px}
.chip{font:inherit;font-size:12px;padding:3px 10px;border-radius:999px;border:0;box-shadow:0 0 0 1px var(--ring);background:var(--surface);color:var(--ink2);cursor:pointer}
.chip[aria-pressed="true"]{background:var(--ink);color:var(--surface)}
.tags{display:flex;gap:4px;flex-wrap:wrap;margin:0 0 8px}
.tag{font-size:11px;padding:1px 7px;border-radius:999px;box-shadow:0 0 0 1px var(--ring);color:var(--ink2)}
.empty{color:var(--ink2);padding:32px 0;text-align:center}
.tag{display:inline-flex;align-items:center;gap:2px}
.tag button,.addtag{font:inherit;border:0;background:none;color:var(--ink2);cursor:pointer;padding:0 2px}
.tag button:hover,.addtag:hover{color:var(--ink)}
.addtag{font-size:11px;padding:1px 7px;border-radius:999px;box-shadow:0 0 0 1px var(--ring) inset;opacity:.8}
.tagin{font:inherit;font-size:12px;padding:1px 7px;border-radius:999px;border:0;box-shadow:0 0 0 1px var(--fill);
  background:var(--surface);color:var(--ink);width:9rem;outline:none}
.tagerr{color:var(--crit);font-size:11px;width:100%}
</style></head><body><main>
<header><h1>Machines</h1><span id="stamp"></span></header>
<nav class="filters" id="filters" aria-label="Filter by label"></nav>
<section class="kpis" id="kpis"></section>
<section class="grid" id="grid"></section>
<datalist id="known-labels"></datalist>
</main>
<script>
"use strict";
const $=(t,c,x)=>{const e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e};
const pct=(u,t)=>(t?Math.max(0,Math.min(100,Math.round(100*u/t))):null);
const gb=mb=>(mb/1024>=100?Math.round(mb/1024):Math.round(mb/102.4)/10);
const ago=s=>s<90?Math.round(s)+"s":s<5400?Math.round(s/60)+"m":s<129600?Math.round(s/3600)+"h":Math.round(s/86400)+"d";
function meter(p,sev){const m=$("div","m"+(sev?" "+sev:""));const i=$("i");i.style.width=(p==null?0:p)+"%";m.append(i);return m}
function row(rows,k,p,fig,sev,tip){const a=$("span","k",k),b=meter(p,sev),c=$("span","f",fig);
  if(tip){a.title=b.title=c.title=tip}rows.append(a,b,c)}
function sevOf(p){return p==null?"":p>=90?"c":p>=80?"w":""}
function tile(l,v,s){const t=$("div","tile");t.append($("div","l",l),$("div","v",v),$("div","s",s||""));return t}
function hw(inv){const out=[];const g=inv.gpus||[];if(g.length){const c={};g.forEach(x=>{const k=(x.name||"GPU")+" "+Math.round((x.vram_mb||0)/1024)+"GB";c[k]=(c[k]||0)+1});
  Object.keys(c).forEach(k=>out.push(c[k]+"× "+k))}else out.push("no GPU");
  if(inv.cpus)out.push(inv.cpus+" cpu");if(inv.mem_mb)out.push(Math.round(inv.mem_mb/1024)+" GB RAM");if(inv.os)out.push(inv.os);return out.join(" · ")}
function card(m,updateCmd){const c=$("article","card"+(m.online?" on":" off"));
  const top=$("div","top");top.append($("span","name",m.name));
  const st=$("span","state");st.append($("span","dot"),document.createTextNode(m.online?"online":"offline · last seen "+ago(m.last_seen_ago)+" ago"));
  top.append(st);c.append(top,$("div","hw",hw(m.inventory||{})));
  c.append(tags(m));
  const u=m.metrics;
  if(!u){const n=$("div","note");n.append(document.createTextNode("No live usage yet. Update its agent once: "),$("code",null,updateCmd));c.append(n);return c}
  const dp=pct(u.disk_used_gb,u.disk_total_gb),mp=pct(u.mem_used_mb,u.mem_total_mb);
  if(m.online&&!m.agent_current)c.append($("div","note","Agent update pending (it updates itself within a minute or two)."));
  if(dp!=null&&dp>=90)c.append($("div","alert","▲ Disk almost full: "+(u.disk_total_gb-u.disk_used_gb)+" GB left"));
  else if(dp!=null&&dp>=80)c.append($("div","alert w","▲ Disk filling up: "+(u.disk_total_gb-u.disk_used_gb)+" GB left"));
  if(mp!=null&&mp>=90)c.append($("div","alert","▲ Memory almost full"));
  const rows=$("div","rows");
  const cpu=u.cpu==null?null:Math.round(u.cpu);
  row(rows,"CPU",cpu,cpu==null?"–":cpu+"%","",((m.inventory||{}).cpus||"?")+" cores");
  row(rows,"Memory",mp,mp==null?"–":gb(u.mem_used_mb)+" / "+gb(u.mem_total_mb)+" GB",sevOf(mp),mp+"% used");
  row(rows,"Disk",dp,dp==null?"–":u.disk_used_gb+" / "+u.disk_total_gb+" GB",sevOf(dp),dp+"% used");
  const g=u.gpus||[];
  if(g.length){rows.append($("div","sep"));
    const h1=$("span","k","GPU"),h2=$("div","gpu2"),h3=$("span","f","");h2.append($("span","k","compute"),$("span","k","memory"));rows.append(h1,h2,h3);
    g.forEach(x=>{const vp=pct(x.mem_used_mb,x.mem_total_mb);const k=$("span","k","#"+x.index);const two=$("div","gpu2");
      two.append(meter(x.util,""),meter(vp,""));
      const f=$("span","f",(x.util==null?"–":x.util+"%")+" · "+gb(x.mem_used_mb||0)+"/"+gb(x.mem_total_mb||0)+" GB");
      const tip="GPU "+x.index+": "+x.util+"% compute, "+gb(x.mem_used_mb||0)+" of "+gb(x.mem_total_mb||0)+" GB memory"+(x.temp_c!=null?", "+x.temp_c+"°C":"");
      k.title=two.title=f.title=tip;rows.append(k,two,f)})}
  c.append(rows);return c}
let pick=localStorage.getItem("label")||"",last=null,editing=false;
async function setLabels(name,add,remove){
  const r=await fetch("/dash/labels",{method:"POST",headers:{"Content-Type":"application/json","X-1cmd":"1"},
    body:JSON.stringify({name,add,remove})});
  let d={};try{d=await r.json()}catch(e){}
  if(!r.ok)throw new Error(d.error||"Could not save ("+r.status+")");
  return d.labels}
function allLabels(){return last?[...new Set(last.machines.flatMap(m=>m.labels||[]))].sort():[]}
function tags(m){const t=$("div","tags");
  (m.labels||[]).forEach(l=>{const s=$("span","tag",l);const x=$("button",null,"×");
    x.title="Remove label "+l;x.setAttribute("aria-label","Remove label "+l);
    x.onclick=async()=>{try{await setLabels(m.name,[],[l])}catch(e){alert(e.message)}tick()};s.append(x);t.append(s)});
  if(m.exec_ok===false)t.append($("span","tag","commands off"));
  const add=$("button","addtag","+ label");add.title="Add a label, e.g. a project name";
  add.onclick=()=>{editing=true;const i=$("input","tagin");i.placeholder="project or label";i.maxLength=20;
    i.setAttribute("list","known-labels");i.setAttribute("aria-label","New label for "+m.name);
    const dl=document.getElementById("known-labels");dl.replaceChildren(...allLabels().filter(l=>!(m.labels||[]).includes(l)).map(l=>{const o=$("option");o.value=l;return o}));
    let done=false;const finish=async(save)=>{if(done)return;done=true;const v=i.value.trim();
      if(save&&v){try{await setLabels(m.name,[v],[])}catch(e){editing=false;i.replaceWith(add);t.append($("div","tagerr",e.message));return}}
      editing=false;tick()};
    i.onkeydown=e=>{if(e.key==="Enter"){e.preventDefault();finish(true)}else if(e.key==="Escape")finish(false)};
    i.onblur=()=>finish(true);add.replaceWith(i);i.focus()};
  t.append(add);return t}
function filters(d){const all=[...new Set(d.machines.flatMap(m=>m.labels||[]))].sort();
  if(pick&&pick!=="-"&&!all.includes(pick))pick="";
  const f=document.getElementById("filters");if(!all.length){f.replaceChildren();return}
  const mk=(text,val)=>{const b=$("button","chip",text);b.setAttribute("aria-pressed",String(pick===val));
    b.onclick=()=>{pick=val;localStorage.setItem("label",val);render(last)};return b};
  f.replaceChildren(mk("All",""),...all.map(l=>mk(l,l)),mk("Unlabelled","-"))}
function render(d){last=d;filters(d);
  const ms=d.machines.filter(m=>!pick||(pick==="-"?!(m.labels||[]).length:(m.labels||[]).includes(pick))),on=ms.filter(m=>m.online);let gt=0,gbusy=0,vu=0,vt=0,alerts=0;
  ms.forEach(m=>{const inv=m.inventory||{};const u=m.online?m.metrics:null;
    if(u&&u.gpus&&u.gpus.length){u.gpus.forEach(x=>{gt++;const vp=pct(x.mem_used_mb,x.mem_total_mb)||0;if((x.util||0)>=10||vp>=10)gbusy++;vu+=x.mem_used_mb||0;vt+=x.mem_total_mb||0})}
    else gt+=(inv.gpus||[]).length;
    if(u){const dp=pct(u.disk_used_gb,u.disk_total_gb);if(dp!=null&&dp>=90)alerts++}
    if(!m.online)alerts++});
  const k=document.getElementById("kpis");k.replaceChildren(
    tile("Machines online",on.length+" / "+ms.length,pick?(pick==="-"?"unlabelled":"label: "+pick):(d.pending?d.pending+" waiting for approval":"")),
    tile("GPUs in use",gbusy+" / "+gt,gt?(gt-gbusy)+" free":"no GPUs"),
    tile("GPU memory",vt?gb(vu)+" / "+gb(vt)+" GB":"–",vt?pct(vu,vt)+"% used":""),
    tile("Needs attention",String(alerts),alerts?"offline or disk almost full":"all clear"));
  const g=document.getElementById("grid");
  if(!ms.length){g.replaceChildren($("div","empty",d.machines.length?"No machines with this label.":"No machines yet. Send .join or .invite to your bot."));return}
  g.replaceChildren(...ms.map(m=>card(m,d.update_cmd)));
  document.getElementById("stamp").textContent="updated "+new Date().toLocaleTimeString()}
async function tick(){if(editing)return;try{const r=await fetch("/dash/data",{cache:"no-store"});
  if(r.status===401){document.getElementById("stamp").textContent="signed out — send .dash to your bot";return}
  const d=await r.json();if(!editing)render(d)}catch(e){document.getElementById("stamp").textContent="cannot reach the hub; retrying"}}
tick();setInterval(tick,10000);
</script></body></html>
"""
