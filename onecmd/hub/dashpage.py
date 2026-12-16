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
/* A status board for a pool of machines. One row per machine; every GPU is one cell
   whose fill is its memory in use, orange while it computes, grey when memory is only held. */
:root{color-scheme:light dark;
--bg:light-dark(#f3f3f4,#0e0f11);--surface:light-dark(#ffffff,#17181b);--ink:light-dark(#0b0c0e,#f1f1f2);
--ink2:light-dark(#5a5e66,#a0a3aa);--rule:light-dark(#e1e2e5,#2a2c31);--track:light-dark(#e9eaec,#26282d);
--busy:#ff4f00;--held:light-dark(#8e929b,#6f737d);--good:light-dark(#0a8f3c,#35c46a);
--warn:light-dark(#a85a00,#f0a030);--crit:light-dark(#c4001a,#ff5a6e);
--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
*{box-sizing:border-box;min-width:0}
html,body{overflow-x:clip}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1240px;margin:0 auto;padding:24px max(16px,3vw) 56px}
button{font:inherit;color:inherit}
:focus-visible{outline:2px solid var(--busy);outline-offset:2px;border-radius:4px}
header{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap}
h1{font-size:22px;margin:0;font-weight:650;letter-spacing:-.01em}
#stamp{color:var(--ink2);font-size:12px}
.hbtns{display:flex;gap:8px;flex-wrap:wrap;margin-left:auto}
.btn{font-size:13px;padding:4px 12px;border-radius:7px;border:1px solid var(--rule);background:var(--surface);cursor:pointer;min-height:30px;white-space:nowrap}
.btn:hover{border-color:var(--ink2)}
.btn.pri{background:var(--ink);color:var(--surface);border-color:var(--ink)}
.btn.sm{font-size:12px;padding:2px 10px;min-height:26px}
.btn.danger{color:var(--crit);border-color:var(--crit)}
.btn[aria-expanded="true"]{background:var(--track)}
.btn:disabled{opacity:.45;cursor:default}
.panel{background:var(--surface);border:1px solid var(--rule);border-radius:10px;padding:14px 16px;margin-top:14px;display:grid;gap:10px}
.panel h2{font-size:14px;margin:0;font-weight:650}
.panel p{margin:0;color:var(--ink2);font-size:13px}
.line{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.line code{font-size:13px;padding:6px 10px;user-select:all}
.ops{padding:12px 16px 16px;display:grid;gap:12px;border-top:1px dashed var(--rule);background:color-mix(in srgb,var(--bg) 55%,var(--surface))}
.runbox{display:grid;gap:8px}
.checks,.admin{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.admin{gap:8px 10px;font-size:12px;color:var(--ink2)}
.cmdline{display:flex;gap:8px;flex-wrap:wrap}
.cmdin,.sel,.txtin{font:13px var(--mono);padding:5px 10px;border-radius:7px;border:1px solid var(--rule);background:var(--surface);color:var(--ink);min-height:30px}
.cmdin{flex:1 1 16em}
.sel{font-family:inherit;font-size:12px}
.outs{display:grid;gap:6px}
.outs:empty{display:none}
.outtitle{font:12px var(--mono);color:var(--ink2);overflow-wrap:anywhere;max-height:3em;overflow:hidden}
.outhead{font-size:12px;font-weight:600}
.outhead.bad{color:var(--crit)}
.outhead.run{color:var(--ink2);font-weight:400}
pre.out{font:12px/1.5 var(--mono);background:var(--surface);border:1px solid var(--rule);border-radius:7px;padding:10px 12px;max-height:24em;overflow:auto;white-space:pre;margin:0}
.err{color:var(--crit);font-size:12px}
.manage{margin-left:auto;font-family:system-ui,-apple-system,"Segoe UI",sans-serif;font-weight:400}
/* the pool at a glance */
.glance{display:grid;grid-template-columns:repeat(auto-fit,minmax(11em,1fr));gap:1px;background:var(--rule);
border:1px solid var(--rule);border-radius:10px;overflow:hidden;margin:16px 0 14px}
.fact{background:var(--surface);padding:14px 16px}
.fact .n{font-size:28px;font-weight:650;line-height:1.1;font-variant-numeric:tabular-nums;letter-spacing:-.02em}
.fact .n small{font-size:15px;font-weight:500;color:var(--ink2);letter-spacing:0}
.fact .l{color:var(--ink2);font-size:13px;margin-top:2px}
.fact.attn .n{color:var(--crit)}
.attnlist{font-size:13px;margin-top:2px;overflow-wrap:anywhere}
.split{display:flex;height:8px;border-radius:4px;overflow:hidden;background:var(--track);margin-top:10px;gap:2px}
.split i{display:block;height:100%}
.split .b{background:var(--busy)}.split .h{background:var(--held)}
/* filters and legend */
.bar{display:flex;gap:6px 14px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
.filters{display:flex;gap:6px;flex-wrap:wrap}
.chip{font-size:12px;padding:4px 11px;border-radius:999px;border:1px solid var(--rule);background:var(--surface);color:var(--ink2);cursor:pointer;min-height:28px}
.chip:hover{color:var(--ink);border-color:var(--ink2)}
.chip[aria-pressed="true"]{background:var(--ink);color:var(--surface);border-color:var(--ink)}
.legend{display:flex;gap:14px;flex-wrap:wrap;margin-left:auto;color:var(--ink2);font-size:12px}
.legend span{display:inline-flex;align-items:center;gap:6px}
.key{width:10px;height:14px;border-radius:2px;border:1px solid var(--held)}
.key.b{background:var(--busy);border-color:var(--busy)}.key.h{background:var(--held)}
/* the board */
.board{background:var(--surface);border:1px solid var(--rule);border-radius:10px;overflow:hidden}
.row,.head{display:grid;grid-template-columns:minmax(190px,1.5fr) minmax(190px,1.35fr) repeat(3,minmax(104px,.75fr));gap:0 20px;padding:0 16px;align-items:center}
.head{color:var(--ink2);font-size:12px;padding-block:9px;border-bottom:1px solid var(--rule)}
.m{border-bottom:1px solid var(--rule)}
.m:last-child{border-bottom:0}
.row{padding-block:13px}
.m.off .row>:not(.who){opacity:.38}
.who{display:flex;flex-direction:column;gap:3px}
.name{display:flex;align-items:center;gap:8px;font:600 14px var(--mono);overflow-wrap:anywhere}
.dot{width:8px;height:8px;border-radius:50%;background:var(--good);flex:none}
.off .dot{background:transparent;box-shadow:inset 0 0 0 2px var(--crit)}
.hw{color:var(--ink2);font-size:12px;overflow-wrap:anywhere}
.state{color:var(--crit);font-size:12px;font-weight:500}
.note{color:var(--ink2);font-size:12px}
.tags{display:flex;gap:4px;flex-wrap:wrap;align-items:center;margin-top:2px}
.tag{display:inline-flex;align-items:center;gap:1px;font-size:11px;padding:1px 4px 1px 8px;border-radius:999px;background:var(--track);color:var(--ink)}
.tag.plain{padding-right:8px;color:var(--ink2)}
.tag button,.addtag{border:0;background:none;color:var(--ink2);cursor:pointer;padding:0 3px;font-size:12px;line-height:1.4}
.tag button:hover,.addtag:hover{color:var(--ink)}
.addtag{font-size:11px;padding:1px 6px;border-radius:999px;opacity:.75}
.addtag:hover{opacity:1;background:var(--track)}
.tagin{font:inherit;font-size:12px;padding:1px 8px;border-radius:999px;border:1px solid var(--busy);background:var(--surface);color:var(--ink);width:9.5rem;outline:none}
.tagerr{color:var(--crit);font-size:11px;width:100%}
/* GPUs: one cell each */
.gpus{display:flex;flex-direction:column;gap:5px}
.cells{display:flex;gap:4px;flex-wrap:wrap}
.cell{position:relative;width:16px;height:30px;border-radius:3px;border:1px solid var(--held);overflow:hidden;background:transparent;padding:0;cursor:default}
.cell i{position:absolute;left:0;right:0;bottom:0;background:var(--held)}
.cell.b{border-color:var(--busy)}.cell.b i{background:var(--busy)}
.cell.f{border-style:dashed}
.gsum{font-size:12px;color:var(--ink2);font-variant-numeric:tabular-nums}
.gsum b{color:var(--ink);font-weight:600}
.none{color:var(--ink2);font-size:12px}
/* CPU, memory, disk */
.meter{display:grid;gap:5px}
.meter .v{display:flex;justify-content:space-between;gap:8px;font-size:12px;font-variant-numeric:tabular-nums;white-space:nowrap}
.meter .v b{font-weight:600;font-size:13px}
.meter .v span{color:var(--ink2)}
.meter .t{height:4px;border-radius:2px;background:var(--track);overflow:hidden}
.meter .t i{display:block;height:100%;background:var(--ink)}
.meter.w .t i{background:var(--warn)}.meter.w .v b{color:var(--warn)}
.meter.c .t i{background:var(--crit)}.meter.c .v b{color:var(--crit)}
.meter .k{display:none;color:var(--ink2);font-size:11px}
/* per-GPU detail */
.more{border:0;background:none;color:var(--ink2);cursor:pointer;font-size:12px;padding:2px 0;text-align:left;text-decoration:underline;text-underline-offset:3px;width:max-content}
.more:hover{color:var(--ink)}
.detail{display:grid;grid-template-columns:repeat(auto-fill,minmax(17.5em,1fr));gap:0 28px;padding:0 16px 14px;font-size:12px;font-variant-numeric:tabular-nums}
.detail div{display:grid;grid-template-columns:3.6em 3.2em 1fr 2.6em;gap:8px;border-top:1px solid var(--rule);padding:5px 0;white-space:nowrap}
.detail span{color:var(--ink2)}
.detail span:nth-child(n+3){text-align:right}
.empty{color:var(--ink2);padding:40px 16px;text-align:center}
code{font:12px var(--mono);background:var(--track);padding:2px 5px;border-radius:4px;overflow-wrap:anywhere}
@media(max-width:860px){
.head{display:none}
.row{grid-template-columns:repeat(3,minmax(0,1fr));gap:12px 14px}
.who,.gpus{grid-column:1/-1}
.meter .k{display:block}
.legend{margin-left:0}
}
@media(max-width:480px){.fact .n small{display:block;margin-top:2px}}
</style></head><body><main>
<header><h1>Machines</h1><span id="stamp"></span><div class="hbtns" id="hbtns"></div></header>
<div id="panels"></div>
<section class="glance" id="glance" aria-label="The pool at a glance"></section>
<div class="bar"><nav class="filters" id="filters" aria-label="Filter by label"></nav>
<div class="legend" aria-label="GPU cells"><span><i class="key b"></i>computing</span><span><i class="key h"></i>memory held, idle</span><span><i class="key"></i>free</span></div></div>
<section class="board" id="board"></section>
<datalist id="known-labels"></datalist>
</main>
<script>
"use strict";
const $=(t,c,x)=>{const e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e};
const pct=(u,t)=>(t?Math.max(0,Math.min(100,Math.round(100*u/t))):null);
const gb=mb=>(mb/1024>=100?Math.round(mb/1024):Math.round(mb/102.4)/10);
const ago=s=>s<90?Math.round(s)+"s":s<5400?Math.round(s/60)+"m":s<129600?Math.round(s/3600)+"h":Math.round(s/86400)+"d";
const sevOf=p=>p==null?"":p>=90?"c":p>=80?"w":"";
const gstate=x=>{const vp=pct(x.mem_used_mb,x.mem_total_mb)||0;return (x.util||0)>=10?"b":vp>=10?"h":"f"};
function hw(inv){const out=[];const g=inv.gpus||[];if(g.length){const c={};g.forEach(x=>{const k=(x.name||"GPU").replace(/^NVIDIA /,"")+" "+Math.round((x.vram_mb||0)/1024)+" GB";c[k]=(c[k]||0)+1});
  Object.keys(c).forEach(k=>out.push(c[k]+"× "+k))}
  if(inv.cpus)out.push(inv.cpus+" cores");if(inv.mem_mb)out.push(Math.round(inv.mem_mb/1024)+" GB RAM");if(inv.os)out.push(inv.os);return out.join(", ")}
let pick=localStorage.getItem("label")||"",last=null,editing=false,composing=false,shown=[];const open=new Set();
// What the page remembers between refreshes: one record per machine, "*" for all shown, "+" for adding.
const ui=new Map();const S=k=>{if(!ui.has(k))ui.set(k,{});return ui.get(k)};
async function post(path,body){
  const r=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json","X-1cmd":"1"},body:JSON.stringify(body)});
  let d={};try{d=await r.json()}catch(e){}
  if(!r.ok)throw new Error(d.error||"That did not work ("+r.status+")");
  return d}
async function setLabels(name,add,remove){return (await post("/dash/labels",{name,add,remove})).labels}
function copyBtn(text){const b=$("button","btn sm","Copy");b.type="button";b.onclick=async()=>{
  try{await navigator.clipboard.writeText(text);b.textContent="Copied"}catch(e){b.textContent="Select and copy"}
  setTimeout(()=>{b.textContent="Copy"},1500)};return b}
function act(st,fn){return async()=>{st.err="";try{await fn()}catch(e){st.err=e.message}await tick(true)}}
// ---- running commands
function paint(st){const o=st.outEl;if(!o)return;const r=st.run,sig=JSON.stringify(r||0);if(o._sig===sig)return;o._sig=sig;
  o.replaceChildren();if(!r)return;
  o.append($("div","outtitle","$ "+r.title));
  if(r.error)o.append($("div","outhead bad",r.error));
  (r.skipped||[]).forEach(t=>o.append($("div","outhead bad","skipped "+t)));
  (r.results||[]).forEach(x=>{const running=x.state!=="done",none=!running&&x.exit==null;
    o.append($("div","outhead"+(running?" run":(none||x.exit!==0)?" bad":""),
      x.name+" — "+(running?"running…":none?x.error:"exit "+x.exit+" · "+x.seconds+"s")));
    if(!running&&!none)o.append($("pre","out",(x.output||"").replace(/\n+$/,"")||"(no output)"))})}
async function follow(st){const run=st.run;
  while(st.run===run&&!run.done){await new Promise(r=>setTimeout(r,1000));
    try{const r=await fetch("/dash/run/"+run.job,{cache:"no-store"});if(!r.ok)throw new Error("Lost track of this run ("+r.status+"). It may still be running there.");
      const d=await r.json();run.results=d.results;run.done=d.done}catch(e){run.error=e.message;run.done=true}
    if(st.run===run)paint(st)}}
async function start(st,names,what,title){if(!names.length)return;
  const run=st.run={title,results:names.map(n=>({name:n,state:"running"})),skipped:[],done:false};paint(st);
  try{const d=await post("/dash/run",Object.assign({names},what));if(st.run!==run)return;
    run.skipped=d.skipped;run.results=d.results;run.job=d.job;if(!d.job){run.done=true;paint(st);return}
    paint(st);follow(st)}catch(e){run.error=e.message;run.results=[];run.done=true;paint(st)}}
function runBox(st,key,names){const box=$("div","runbox"),checks=$("div","checks");
  (last.checks||[]).forEach(([k,l])=>{const b=$("button","btn sm",l);b.type="button";b.onclick=()=>start(st,names(),{check:k},l);checks.append(b)});
  const f=$("form","cmdline"),i=$("input","cmdin"),sel=$("select","sel"),go=$("button","btn pri","Run");
  i.placeholder="shell command, e.g. nvidia-smi";i.value=st.cmd||"";i.maxLength=4000;i.spellcheck=false;i.autocomplete="off";
  i.setAttribute("autocapitalize","off");i.setAttribute("aria-label","Command");i.dataset.key="cmd:"+key;i.oninput=()=>{st.cmd=i.value};
  [[60,"1 min limit"],[300,"5 min limit"],[600,"10 min limit"]].forEach(([v,t])=>{const o=$("option",null,t);o.value=v;sel.append(o)});
  sel.value=st.limit||60;sel.onchange=()=>{st.limit=+sel.value};sel.setAttribute("aria-label","Time limit");sel.dataset.key="lim:"+key;
  go.type="submit";f.onsubmit=e=>{e.preventDefault();const c=i.value.trim();if(c)start(st,names(),{command:c,timeout:st.limit||60},c)};
  f.append(i,sel,go);const out=st.outEl||$("div","outs");st.outEl=out;out._sig=null;paint(st);
  box.append(checks,f,out);return box}
// ---- one machine's actions
function ops(m){const st=S(m.name),p=$("div","ops");
  if(!last.actions){p.append($("div","note","Actions are not available on this hub."));return p}
  if(m.online&&m.exec_ok!==false)p.append(runBox(st,m.name,()=>[m.name]));
  else p.append($("div","note",m.online?"Commands to this machine are turned off.":"Offline: commands cannot reach it."));
  const a=$("div","admin");
  if(st.mode==="rename"){const f=$("form","line"),i=$("input","txtin"),ok=$("button","btn sm pri","Save"),no=$("button","btn sm","Cancel");
    i.value=st.newName==null?m.name:st.newName;i.maxLength=32;i.spellcheck=false;i.autocomplete="off";i.setAttribute("autocapitalize","off");
    i.setAttribute("aria-label","New name for "+m.name);i.dataset.key="ren:"+m.name;i.oninput=()=>{st.newName=i.value};
    ok.type="submit";no.type="button";no.onclick=()=>{st.mode="";st.err="";render(last)};
    f.onsubmit=e=>{e.preventDefault();act(st,async()=>{const d=await post("/dash/machine",{name:m.name,action:"rename",value:i.value});
      st.mode="";st.newName=null;st.outEl=null;ui.set(d.name,st);ui.delete(m.name);["","ops:"].forEach(k=>{if(open.delete(k+m.name))open.add(k+d.name)})})()};
    f.append(i,ok,no);a.append(f)}
  else if(st.mode==="forget"){const yes=$("button","btn sm danger","Remove "+m.name),no=$("button","btn sm","Cancel");
    yes.onclick=act(st,async()=>{await post("/dash/machine",{name:m.name,action:"forget"});ui.delete(m.name)});
    no.onclick=()=>{st.mode="";render(last)};
    a.append($("span",null,"Remove it from the hub? Its labels go with it and its agent stops itself."),yes,no)}
  else{const ssh=$("span","line");ssh.append($("code",null,"1cmd ssh "+m.name),copyBtn("1cmd ssh "+m.name));ssh.title="Run this on the hub host";
    const ren=$("button","btn sm","Rename"),ex=$("button","btn sm",m.exec_ok===false?"Turn commands on":"Turn commands off"),fg=$("button","btn sm danger","Remove");
    ren.onclick=()=>{st.mode="rename";st.newName=null;render(last);const i=document.querySelector('[data-key="ren:'+CSS.escape(m.name)+'"]');if(i){i.focus();i.select()}};
    ex.onclick=act(st,()=>post("/dash/machine",{name:m.name,action:"exec",value:m.exec_ok===false}));
    fg.onclick=()=>{st.mode="forget";render(last)};
    a.append(ssh,ren,ex,fg)}
  p.append(a);p.append(linkBox(st,m));if(st.err)p.append($("div","err",st.err));return p}
function linkBox(st,m){const b=$("div","admin"),mine=(last.links||[]).filter(l=>l[0]===m.name),others=last.machines.filter(x=>x.name!==m.name&&!mine.some(l=>l[1]===x.name));
  mine.forEach(l=>{const s=$("span","line"),un=$("button","btn sm","Unlink");s.append($("code",null,"ssh "+l[1]),document.createTextNode(" works on "+m.name+" "));
    un.onclick=act(st,async()=>{st.linkMsg="";await post("/dash/link",{from:m.name,to:l[1],action:"unlink"})});s.append(un);b.append(s)});
  if(others.length){const f=$("form","line"),sel=$("select","txtin"),u=$("input","txtin"),go=$("button","btn sm",st.linking?"Linking\u2026":"Link");
    others.forEach(x=>{const o=$("option",null,x.name);o.value=x.name;sel.append(o)});if(st.linkTo)sel.value=st.linkTo;sel.onchange=()=>{st.linkTo=sel.value};
    sel.setAttribute("aria-label","Machine that "+m.name+" should reach");sel.dataset.key="lnk:"+m.name;
    u.placeholder="user there (optional)";u.maxLength=32;u.spellcheck=false;u.autocomplete="off";u.setAttribute("autocapitalize","off");u.value=st.linkUser||"";u.oninput=()=>{st.linkUser=u.value};u.dataset.key="lnu:"+m.name;
    u.setAttribute("aria-label","Account on that machine");go.type="submit";go.disabled=!!st.linking;
    f.onsubmit=e=>{e.preventDefault();const to=(u.value.trim()?u.value.trim()+"@":"")+sel.value;st.linking=true;st.linkMsg="";render(last);
      act(st,async()=>{try{st.linkMsg=(await post("/dash/link",{from:m.name,to,action:"link"})).message}finally{st.linking=false}})()};
    f.append(document.createTextNode("Let "+m.name+" ssh to "),sel,u,go);b.append(f)}
  if(st.linkMsg)b.append($("div","note",st.linkMsg));return b}
// ---- panels above the board
function addPanel(){const st=S("+"),p=$("section","panel");p.append($("h2",null,"Add a machine"));
  const get=kind=>act(st,async()=>{const d=await post("/dash/join",{kind});if(kind==="once"){st.once=d.line;st.onceWin=d.windows;st.minutes=d.minutes}else{st.invite=d.line;st.inviteWin=d.windows;st.approval=d.approval}});
  const win=line=>{if(!line)return;p.append($("p","note","On Windows, in PowerShell (it brings its own Python; say Yes to the one prompt for administrator rights):"));
    const l=$("div","line");l.append($("code",null,line),copyBtn(line));p.append(l)};
  if(st.once){p.append($("p",null,"Paste this on the new machine. It needs only curl and python3, no root. Works once, for "+st.minutes+" minutes."));
    const l=$("div","line");l.append($("code",null,st.once),copyBtn(st.once));p.append(l);win(st.onceWin)}
  const more=$("div","line"),again=$("button","btn sm",st.once?"New one-time line":"One-time line");again.onclick=get("once");more.append(again);
  if(st.invite){p.append($("p",null,"Reusable line: every machine that runs it "+(st.approval?"asks to join and waits for your approval.":"joins straight away.")+" Anyone who has it can join, so replace it if it leaks."));
    const l=$("div","line");l.append($("code",null,st.invite),copyBtn(st.invite));p.append(l);win(st.inviteWin)}
  const inv=$("button","btn sm",st.invite?"Replace reusable line":last.invite_on?"Show reusable line":"Make a reusable line");
  inv.onclick=get(st.invite?"invite_reset":"invite");more.append(inv);
  if(last.invite_on||st.invite){const off=$("button","btn sm","Turn reusable line off");off.onclick=get("invite_off");more.append(off)}
  p.append(more);if(st.err)p.append($("div","err",st.err));return p}
function bulkPanel(){const st=S("*"),p=$("section","panel"),can=shown.filter(m=>m.online&&m.exec_ok!==false).map(m=>m.name);
  p.append($("h2",null,"Run on "+can.length+" machine"+(can.length===1?"":"s")),
    $("p",null,(pick?"The machines shown by the filter":"Every machine")+" that is online: "+(can.join(", ")||"none")+"."));
  p.append(runBox(st,"*",()=>shown.filter(m=>m.online&&m.exec_ok!==false).map(m=>m.name)));return p}
function waitingPanel(d){const st=S("?"),p=$("section","panel");p.append($("h2",null,"Asking to join"),
    $("p",null,"The name and hardware are what each machine says about itself. Approve only machines you just ran the line on."));
  d.waiting.forEach(w=>{const l=$("div","line"),y=$("button","btn sm pri","Approve"),n=$("button","btn sm","Deny");
    y.onclick=act(st,()=>post("/dash/decide",{name:w.name,approve:true}));n.onclick=act(st,()=>post("/dash/decide",{name:w.name,approve:false}));
    l.append($("code",null,w.name),$("span","hw",w.hardware+" · from "+(w.origin||"unknown address")),y,n);p.append(l)});
  if(st.err)p.append($("div","err",st.err));return p}
function chrome(d){const h=document.getElementById("hbtns"),ps=[];
  if(d.actions){const mk=(k,t)=>{const st=S(k),b=$("button","btn",t);b.setAttribute("aria-expanded",String(!!st.open));
      b.onclick=()=>{st.open=!st.open;if(k==="+"&&st.open&&!st.once){act(st,async()=>{const r=await post("/dash/join",{kind:"once"});st.once=r.line;st.minutes=r.minutes})()}else render(last)};return b};
    h.replaceChildren(mk("*","Run on all shown"),mk("+","Add machine"));
    if((d.waiting||[]).length)ps.push(waitingPanel(d));if(S("+").open)ps.push(addPanel());if(S("*").open)ps.push(bulkPanel())}
  else h.replaceChildren();
  document.getElementById("panels").replaceChildren(...ps)}
function allLabels(){return last?[...new Set(last.machines.flatMap(m=>m.labels||[]))].sort():[]}
function tags(m){const t=$("div","tags");
  (m.labels||[]).forEach(l=>{const s=$("span","tag",l);const x=$("button",null,"×");
    x.title="Remove label "+l;x.setAttribute("aria-label","Remove label "+l);
    x.onclick=async()=>{try{await setLabels(m.name,[],[l])}catch(e){alert(e.message)}tick()};s.append(x);t.append(s)});
  if(m.exec_ok===false)t.append($("span","tag plain","commands off"));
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
function meter(label,p,fig,sev){const m=$("div","meter"+(sev?" "+sev:""));const v=$("div","v");
  v.append($("b",null,p==null?"–":p+"%"),$("span",null,fig||""));const t=$("div","t"),i=$("i");i.style.width=(p==null?0:p)+"%";t.append(i);
  m.append($("div","k",label),v,t);m.title=label+(p==null?"":": "+p+"%"+(fig?", "+fig:""));return m}
function gpus(m,u){const box=$("div","gpus");const g=(u&&u.gpus)||[];const n=((m.inventory||{}).gpus||[]).length;
  if(!g.length){box.append($("span","none",n?n+" GPUs, no live reading yet":"no GPU"));return box}
  const cells=$("div","cells");let b=0,h=0;
  g.forEach(x=>{const st=gstate(x),vp=pct(x.mem_used_mb,x.mem_total_mb)||0;if(st==="b")b++;else if(st==="h")h++;
    const c=$("span","cell "+st),i=$("i");i.style.height=vp+"%";c.append(i);
    c.title="GPU "+x.index+": "+(st==="b"?"computing":st==="h"?"memory held, idle":"free")+", "+(x.util==null?"–":x.util+"%")+" compute, "+gb(x.mem_used_mb||0)+" of "+gb(x.mem_total_mb||0)+" GB"+(x.temp_c!=null?", "+x.temp_c+"°C":"");
    c.setAttribute("role","img");c.setAttribute("aria-label",c.title);cells.append(c)});
  const f=g.length-b-h,s=$("div","gsum");s.append($("b",null,f+" free"),document.createTextNode(" of "+g.length+(b?", "+b+" computing":"")+(h?", "+h+" held":"")));
  box.append(cells,s);return box}
function detail(u){const d=$("div","detail");(u.gpus||[]).forEach(x=>{const r=$("div");
  r.append($("b",null,"GPU "+x.index),$("span",null,x.util==null?"–":x.util+"%"),$("span",null,gb(x.mem_used_mb||0)+" / "+gb(x.mem_total_mb||0)+" GB"),$("span",null,x.temp_c!=null?x.temp_c+"°C":""));d.append(r)});return d}
function machine(m,updateCmd){const el=$("article","m"+(m.online?"":" off")),row=$("div","row"),who=$("div","who");
  const nm=$("div","name"),mg=$("button","btn sm manage",open.has("ops:"+m.name)?"Close":"Manage");
  mg.setAttribute("aria-expanded",String(open.has("ops:"+m.name)));mg.setAttribute("aria-label",(open.has("ops:"+m.name)?"Close actions for ":"Manage ")+m.name);
  mg.onclick=()=>{const k="ops:"+m.name;open.has(k)?open.delete(k):open.add(k);render(last)};
  nm.append($("span","dot"),document.createTextNode(m.name),mg);who.append(nm);
  if(!m.online)who.append($("div","state","offline, last seen "+ago(m.last_seen_ago)+" ago"));
  who.append($("div","hw",hw(m.inventory||{})),tags(m));
  const u=m.metrics;row.append(who);
  if(!u){const n=$("div","note");n.style.gridColumn="2 / -1";n.append(document.createTextNode("No live usage yet. Update its agent once: "),$("code",null,updateCmd));row.append(n);el.append(row);if(open.has("ops:"+m.name))el.append(ops(m));return el}
  (m.risks||[]).forEach(r=>who.append($("div","note","Risk: "+r)));
  if(m.online&&!m.agent_current)who.append($("div","note","agent update pending"));
  const g=gpus(m,u);
  if((u.gpus||[]).length){const b=$("button","more",open.has(m.name)?"Hide each GPU":"Show each GPU");b.setAttribute("aria-expanded",String(open.has(m.name)));
    b.onclick=()=>{open.has(m.name)?open.delete(m.name):open.add(m.name);render(last)};g.append(b)}
  const cpu=u.cpu==null?null:Math.round(u.cpu),mp=pct(u.mem_used_mb,u.mem_total_mb),dp=pct(u.disk_used_gb,u.disk_total_gb);
  row.append(g,meter("CPU",cpu,((m.inventory||{}).cpus||"?")+" cores",""),
    meter("Memory",mp,mp==null?"":gb(u.mem_total_mb-u.mem_used_mb)+" GB free",sevOf(mp)),
    meter("Disk",dp,dp==null?"":(u.disk_total_gb-u.disk_used_gb)+" GB free",sevOf(dp)));
  el.append(row);if(open.has(m.name)&&(u.gpus||[]).length)el.append(detail(u));
  if(open.has("ops:"+m.name))el.append(ops(m));return el}
function fact(n,small,l){const f=$("div","fact"),v=$("div","n",n);if(small)v.append($("small",null," "+small));f.append(v,$("div","l",l));return f}
function filters(d){const all=allLabels();if(pick&&pick!=="-"&&!all.includes(pick))pick="";
  const f=document.getElementById("filters");if(!all.length){f.replaceChildren();return}
  const mk=(text,val)=>{const b=$("button","chip",text);b.setAttribute("aria-pressed",String(pick===val));
    b.onclick=()=>{pick=val;localStorage.setItem("label",val);render(last)};return b};
  f.replaceChildren(mk("All",""),...all.map(l=>mk(l,l)),mk("Unlabelled","-"))}
function render(d){const a=document.activeElement,key=a&&a.dataset?a.dataset.key:null,sel=key&&a.selectionStart!=null?[a.selectionStart,a.selectionEnd]:null;
  const scrolls=[...document.querySelectorAll("pre.out")].map(e=>[e,e.scrollTop,e.scrollLeft]);
  draw(d);scrolls.forEach(([e,t,l])=>{if(e.isConnected){e.scrollTop=t;e.scrollLeft=l}});
  if(key){const n=document.querySelector('[data-key="'+CSS.escape(key)+'"]');if(n&&n!==document.activeElement){n.focus({preventScroll:true});if(sel)try{n.setSelectionRange(sel[0],sel[1])}catch(e){}}}}
function draw(d){last=d;filters(d);
  const ms=d.machines.filter(m=>!pick||(pick==="-"?!(m.labels||[]).length:(m.labels||[]).includes(pick)))
    .sort((a,b)=>(b.online-a.online)||a.name.localeCompare(b.name,undefined,{numeric:true}));
  shown=ms;chrome(d);
  const on=ms.filter(m=>m.online);let gt=0,gb_=0,gh=0,vu=0,vt=0;const attn=[];
  ms.forEach(m=>{const u=m.metrics;if(!m.online){attn.push(m.name+" offline");return}
    if(u){(u.gpus||[]).forEach(x=>{gt++;const st=gstate(x);if(st==="b")gb_++;else if(st==="h")gh++;vu+=x.mem_used_mb||0;vt+=x.mem_total_mb||0});
      const dp=pct(u.disk_used_gb,u.disk_total_gb);if(dp!=null&&dp>=90)attn.push(m.name+" disk "+dp+"%");
      const mp=pct(u.mem_used_mb,u.mem_total_mb);if(mp!=null&&mp>=90)attn.push(m.name+" memory "+mp+"%")}});
  const free=gt-gb_-gh,g=fact(String(free),"of "+gt+" GPUs free",gt?gb_+" computing, "+gh+" holding memory idle":"no GPUs in this view");
  if(gt){const s=$("div","split"),a=$("i","b"),b=$("i","h");a.style.width=100*gb_/gt+"%";b.style.width=100*gh/gt+"%";if(gb_)s.append(a);if(gh)s.append(b);g.append(s)}
  const a=fact(String(attn.length),attn.length===1?"needs attention":"need attention",attn.length?"":"all clear");
  if(attn.length){a.classList.add("attn");a.append($("div","attnlist",attn.join(", ")))}
  document.getElementById("glance").replaceChildren(
    fact(String(on.length),"of "+ms.length+" online",pick?(pick==="-"?"unlabelled machines":"label: "+pick):(d.pending?d.pending+" waiting for approval":"machines in the pool")),
    g,fact(vt?String(gb(vt-vu)):"–",vt?"GB GPU memory free":"",vt?"of "+gb(vt)+" GB, "+pct(vu,vt)+"% in use":"no GPU memory"),a);
  const board=document.getElementById("board");
  if(!ms.length){board.replaceChildren($("div","empty",d.machines.length?"No machines with this label.":"No machines yet. Send .join or .invite to your bot."));}
  else{const head=$("div","head");["Machine","GPUs","CPU","Memory","Disk"].forEach(t=>head.append($("span",null,t)));
    board.replaceChildren(head,...ms.map(m=>machine(m,d.update_cmd)))}
  document.getElementById("stamp").textContent="updated "+new Date().toLocaleTimeString()}
addEventListener("compositionstart",()=>{composing=true});addEventListener("compositionend",()=>{composing=false});
async function tick(force){if(editing||(composing&&!force))return;try{const r=await fetch("/dash/data",{cache:"no-store"});
  if(r.status===401){document.getElementById("stamp").textContent="signed out — send .dash to your bot";return}
  const d=await r.json();if(!editing)render(d)}catch(e){document.getElementById("stamp").textContent="cannot reach the hub; retrying"}}
tick();setInterval(tick,10000);
</script></body></html>
"""
