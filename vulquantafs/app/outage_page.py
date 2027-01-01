"""The ``/outage`` administration page (one self-contained HTML document).

The page holds no secrets and no data: the shell is public, everything it
shows comes from the API after an administrator has logged in, and the API
enforces the permissions.  Hiding controls here is only convenience.  All
dynamic text is inserted with ``textContent`` and the response carries a
nonce-based Content-Security-Policy, so an incident message can never run
as script.  The bearer token lives in a JavaScript variable only (a reload
logs out) and is never put into storage, a cookie or the URL.
"""

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>VulquantaFS outage simulation</title>
<style nonce="__NONCE__">
:root{color-scheme:dark;--bg:#0b1120;--panel:#111a2e;--panel2:#16213a;--line:#24324d;
--text:#e2e8f0;--muted:#8fa0bd;--accent:#3b82f6;--accent2:#2563eb;--ok:#22c55e;--deg:#eab308;
--part:#f97316;--major:#ef4444;--maint:#60a5fa;--amber:#fbbf24;
font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;color:var(--text);
background:radial-gradient(1200px 600px at 10% -10%,#1e3a8a33,transparent 60%),
radial-gradient(900px 500px at 110% 10%,#7c3aed22,transparent 60%),var(--bg)}
main{max-width:72rem;margin:0 auto;padding:2rem 1.25rem 4rem}
header.top{display:flex;align-items:center;justify-content:space-between;gap:1rem;flex-wrap:wrap;margin-bottom:1.25rem}
.brand{display:flex;align-items:center;gap:.9rem}
.logo{width:2.75rem;height:2.75rem;border-radius:.8rem;display:grid;place-items:center;font-weight:800;
background:linear-gradient(135deg,#3b82f6,#8b5cf6);box-shadow:0 8px 24px #3b82f640}
h1{font-size:1.5rem;margin:0;letter-spacing:-.01em}
.sub{color:var(--muted);font-size:.9rem;margin-top:.15rem}
.user{display:flex;align-items:center;gap:.6rem;color:var(--muted);font-size:.9rem}
.chip{background:var(--panel2);border:1px solid var(--line);border-radius:999px;padding:.35rem .8rem;color:var(--text)}
.callout{display:flex;gap:.8rem;align-items:flex-start;background:#422006aa;border:1px solid #92400e;
color:#fde68a;border-radius:.9rem;padding:.9rem 1rem;font-size:.88rem;line-height:1.45;margin-bottom:1.5rem}
.callout b{color:#fef3c7}
.grid{display:grid;gap:1.1rem;grid-template-columns:repeat(auto-fit,minmax(min(100%,30rem),1fr))}
.card{background:linear-gradient(180deg,var(--panel2),var(--panel));border:1px solid var(--line);
border-radius:1rem;padding:1.2rem 1.25rem;box-shadow:0 10px 30px #0006;position:relative;overflow:hidden}
.card::before{content:"";position:absolute;inset:0 0 auto 0;height:3px;background:var(--c,var(--ok))}
.card.s-degraded{--c:var(--deg)}.card.s-partial_outage{--c:var(--part)}
.card.s-major_outage{--c:var(--major)}.card.s-maintenance{--c:var(--maint)}
.chead{display:flex;align-items:center;justify-content:space-between;gap:.8rem}
.svc{display:flex;align-items:center;gap:.7rem}
.avatar{width:2.3rem;height:2.3rem;border-radius:.65rem;display:grid;place-items:center;font-weight:700;
text-transform:uppercase;background:#1e293b;border:1px solid var(--line)}
.svc h2{font-size:1.1rem;margin:0;text-transform:capitalize}
.pill{display:inline-flex;align-items:center;gap:.45rem;padding:.3rem .7rem;border-radius:999px;font-size:.8rem;
font-weight:600;background:#14532d66;color:#bbf7d0;border:1px solid #16653480;white-space:nowrap}
.pill::before{content:"";width:.5rem;height:.5rem;border-radius:50%;background:var(--pc,var(--ok));box-shadow:0 0 0 3px #ffffff10}
.pill.degraded{--pc:var(--deg);background:#713f1266;color:#fef08a;border-color:#a1620780}
.pill.partial_outage{--pc:var(--part);background:#7c2d1266;color:#fed7aa;border-color:#c2410c80}
.pill.major_outage{--pc:var(--major);background:#7f1d1d66;color:#fecaca;border-color:#b91c1c80}
.pill.maintenance{--pc:var(--maint);background:#1e3a8a66;color:#bfdbfe;border-color:#1d4ed880}
.meta{margin:.75rem 0 0;color:var(--muted);font-size:.86rem;line-height:1.5}
.meta b{color:var(--text);font-weight:600}
.msg{margin-top:.5rem;padding:.55rem .75rem;border-radius:.6rem;background:#0b1222;border:1px solid var(--line);font-size:.88rem;white-space:pre-wrap}
.sched{margin-top:.75rem;padding:.6rem .8rem;border-radius:.7rem;background:#1e3a8a40;border:1px dashed #3b82f6aa;color:#bfdbfe;font-size:.86rem}
.form{margin-top:1rem;padding-top:1rem;border-top:1px solid var(--line)}
label,.lbl{display:block;font-size:.78rem;font-weight:600;letter-spacing:.02em;text-transform:uppercase;color:var(--muted);margin:.85rem 0 .4rem}
.seg{display:flex;flex-wrap:wrap;gap:.4rem}
.seg button{background:#0b1222;border:1px solid var(--line);color:var(--text);padding:.45rem .7rem;border-radius:.6rem;
font-size:.85rem;display:inline-flex;align-items:center;gap:.4rem;margin:0}
.seg button::before{content:"";width:.5rem;height:.5rem;border-radius:50%;background:var(--pc,var(--ok))}
.seg button[data-v=degraded]{--pc:var(--deg)}.seg button[data-v=partial_outage]{--pc:var(--part)}
.seg button[data-v=major_outage]{--pc:var(--major)}.seg button[data-v=maintenance]{--pc:var(--maint)}
.seg button.on{border-color:var(--pc,var(--ok));background:#ffffff0d;box-shadow:inset 0 0 0 1px var(--pc,var(--ok))}
input,textarea,button{font:inherit;color:inherit}
input,textarea{width:100%;padding:.55rem .7rem;border-radius:.6rem;border:1px solid var(--line);background:#0b1222;outline:none}
input:focus,textarea:focus{border-color:var(--accent);box-shadow:0 0 0 3px #3b82f633}
textarea{resize:vertical;min-height:2.6rem}
.times{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:.8rem}
.times>div{min-width:0}
input[type=datetime-local]{min-width:0}
@media (max-width:34rem){.times{grid-template-columns:1fr}}
.hint{color:var(--muted);font-size:.78rem;margin-top:.3rem;line-height:1.35}
.now{color:var(--muted);font-size:.82rem;margin-top:.6rem;display:flex;align-items:center;gap:.4rem}
.now::before{content:"\\25F7";opacity:.8}
.actions{display:flex;flex-wrap:wrap;gap:.6rem;margin-top:1rem}
button{cursor:pointer;border-radius:.65rem;padding:.55rem 1rem;border:1px solid transparent;font-weight:600}
button.primary{background:linear-gradient(180deg,var(--accent),var(--accent2));box-shadow:0 6px 16px #2563eb40}
button.primary:hover{filter:brightness(1.08)}
button.ghost{background:transparent;border-color:var(--line)}
button.ghost:hover{background:#ffffff0a}
button:disabled{opacity:.55;cursor:wait}
.warn{color:var(--amber);font-size:.85rem;margin-top:.6rem}
.err{color:#fca5a5;font-size:.9rem}
.login{max-width:24rem;margin:3rem auto 0}
.login::before{background:linear-gradient(90deg,#3b82f6,#8b5cf6)}
.login h2{margin:0 0 .2rem;font-size:1.15rem}
.login button{width:100%;margin-top:1.1rem}
.panel{background:linear-gradient(180deg,var(--panel2),var(--panel));border:1px solid var(--line);border-radius:1rem;padding:1.2rem 1.25rem;margin-top:1.5rem;box-shadow:0 10px 30px #0006}
.panel h2{margin:0 0 .8rem;font-size:1.05rem}
.tablewrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:.85rem}
th{color:var(--muted);font-weight:600;text-transform:uppercase;font-size:.72rem;letter-spacing:.04em}
td,th{text-align:left;padding:.6rem .5rem;border-bottom:1px solid var(--line);white-space:nowrap}
tbody tr:hover{background:#ffffff06}
td.cap{text-transform:capitalize}
.empty{color:var(--muted);font-size:.88rem}
.hidden{display:none}
</style></head><body><main>
<header class="top"><div class="brand"><div class="logo">V</div><div>
<h1>Outage simulation</h1><div class="sub">VulquantaFS &middot; test how transfers and failover react</div></div></div>
<div class="user hidden" id="userbox"><span class="chip" id="who"></span><button class="ghost" id="logout">Log out</button></div>
</header>
<div class="callout"><span>&#9888;</span><div><b>These statuses have real effect on this server.</b>
While a service is not operational, VulquantaFS's own calls to it are delayed or fail as in a real
outage &mdash; degraded: slower; partial outage: about half fail; major outage and maintenance: all fail.
Transfers, retries and failover react for real; the services themselves and the network are untouched.
Give a <b>start</b> to schedule an outage and an <b>end</b> to stop it automatically &mdash; the server
applies both itself, also with this page closed. Restore operational to end it at once.</div></div>
<section id="login" class="card login">
<h2>Administrator login</h2><div class="sub">Sign in with a VulquantaFS administrator account.</div>
<form id="loginform"><label for="u">Username</label><input id="u" autocomplete="username" required>
<label for="p">Password</label><input id="p" type="password" autocomplete="current-password">
<button type="submit" class="primary">Log in</button><p id="loginerr" class="err"></p></form>
</section>
<section id="dash" class="hidden">
<div id="services" class="grid"></div>
<p id="err" class="err"></p>
<div class="panel"><h2>Incident history</h2><div class="tablewrap"><table><thead><tr><th>Service</th><th>Started</th>
<th>By</th><th>Resolved</th><th>Last status</th></tr></thead><tbody id="history"></tbody></table></div>
<p id="nohistory" class="empty hidden">No incidents yet.</p></div>
</section></main>
<script nonce="__NONCE__">
"use strict";
const STATUSES=["operational","degraded","partial_outage","major_outage","maintenance"];
const LABEL={operational:"Operational",degraded:"Degraded",partial_outage:"Partial outage",
  major_outage:"Major outage",maintenance:"Maintenance"};
let token=null;
const $=id=>document.getElementById(id);
function el(tag,text,cls){const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e}
async function api(path,opts={}){
  const sessionAtStart=token;const genAtStart=sessionGen;
  const headers={"Authorization":"Bearer "+token,"X-Requested-With":"VulquantaFS"};
  if(opts.body)headers["Content-Type"]="application/json";
  const r=await fetch(path,{...opts,headers,credentials:"omit",cache:"no-store"});
  if(r.status===401){
    // An old request failing must not end a newer session.
    if(token===sessionAtStart&&genAtStart===sessionGen)logout("Your session expired; please log in again.");
    throw new Error("expired")}
  if(!r.ok){let d="";try{d=(await r.json()).detail}catch(e){}throw new Error(d||("Request failed ("+r.status+")"))}
  return r.json();
}
function logout(msg){token=null;pendingSent=null;
  // A new session must not wait for (or be released by) an old action.
  sessionGen++;busy=false;
  // Nothing of the old session stays on the page for the next login.
  $("services").replaceChildren();$("history").replaceChildren();$("dash").classList.add("hidden");
  $("userbox").classList.add("hidden");$("login").classList.remove("hidden");
  $("p").value="";$("loginerr").textContent=msg||""}
$("logout").onclick=()=>logout("");
$("loginform").onsubmit=async ev=>{
  ev.preventDefault();$("loginerr").textContent="";
  // A login that a logout (or a newer login) overtook changes nothing.
  const gen=++sessionGen;const mine=()=>gen===sessionGen;
  try{
    const r=await fetch("/login",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({username:$("u").value,password:$("p").value}),credentials:"omit"});
    if(!r.ok)throw new Error("Login failed.");
    const t=(await r.json()).token;if(!mine())return;token=t;
    let me;
    try{me=await api("/api/outage/session")}
    catch(e){if(mine()&&e.message!=="expired"){logout("This account is not an administrator.")}return}
    if(!mine())return;
    $("who").textContent="Signed in as "+me.user;$("userbox").classList.remove("hidden");
    $("login").classList.add("hidden");$("dash").classList.remove("hidden");$("p").value="";
    try{await refresh()}
    catch(e){if(mine()&&e.message!=="expired")logout("Could not load the status: "+e.message)}
  }catch(e){if(!mine())return;token=null;$("loginerr").textContent=e.message==="Login failed."?e.message:"Could not reach the server."}
};
const ZONE=Intl.DateTimeFormat().resolvedOptions().timeZone||"local time";
function localText(iso){
  // ISO (UTC) -> this browser's local date and time, with its time zone.
  const d=new Date(iso);if(isNaN(d))return iso;
  return d.toLocaleString(undefined,{dateStyle:"short",timeStyle:"medium"})+" ("+ZONE+")";
}
function shortText(iso){
  const d=new Date(iso);if(isNaN(d))return iso;
  return d.toLocaleString(undefined,{dateStyle:"short",timeStyle:"short"});
}
function tick(){
  // The local time now, next to every start and end field.
  const t="Local time now: "+new Date().toLocaleString(undefined,{dateStyle:"short",timeStyle:"medium"})+" ("+ZONE+")";
  document.querySelectorAll("[data-clock]").forEach(e=>{e.textContent=t});
}
setInterval(tick,1000);
// Redraw when the next scheduled start or end is reached (the server applies
// them itself), so the page shows the change without a manual reload.
let etaTimer=null;
function scheduleEtaRefresh(services){
  if(etaTimer){clearTimeout(etaTimer);etaTimer=null}
  const times=[];
  services.forEach(s=>{times.push(s.eta);if(s.scheduled){times.push(s.scheduled.starts_at,s.scheduled.eta)}});
  const next=times.map(t=>t?Date.parse(t):NaN).filter(t=>!isNaN(t)&&t>Date.now()-60000).sort((a,b)=>a-b)[0];
  if(next===undefined)return;
  const wait=Math.min(Math.max(next-Date.now()+1500,1000),2147483000);
  const gen=sessionGen;
  etaTimer=setTimeout(()=>etaRefresh(gen,0),wait);
}
function etaRefresh(gen,attempt){
  // Only for the session that scheduled it; wait while an action runs; on a
  // failed load try again (a few times, slower each time).
  etaTimer=null;
  if(!token||gen!==sessionGen||attempt>5)return;
  if(busy){etaTimer=setTimeout(()=>etaRefresh(gen,attempt),2000);return}
  refresh(true).catch(()=>{if(gen===sessionGen)
    etaTimer=setTimeout(()=>etaRefresh(gen,attempt+1),5000*(attempt+1))});
}
function ident(e){
  // What a field stands for: its text, and for a time field shown unchanged
  // also the exact instant behind it (two instants in the same minute, or
  // a draft carried over from another card, are different values).
  if(e.type!=="datetime-local")return e.value;
  return e.value+"|"+(e.value&&e.value===e.dataset.shown?e.dataset.iso||"":"");
}
function localInput(iso){
  // ISO (UTC) -> the value a datetime-local input expects, in local time.
  const d=new Date(iso);if(isNaN(d))return "";
  const p=n=>String(n).padStart(2,"0");
  return d.getFullYear()+"-"+p(d.getMonth()+1)+"-"+p(d.getDate())+"T"+p(d.getHours())+":"+p(d.getMinutes());
}
function card(s){
  // A pending schedule while the service is operational: the form edits it.
  const sch=s.scheduled||null;const editsSchedule=!!sch&&s.status==="operational";
  const base=editsSchedule?sch:s;
  const c=el("div",undefined,"card s-"+s.status);
  const head=el("div",undefined,"chead");const svc=el("div",undefined,"svc");
  svc.appendChild(el("div",s.service.charAt(0),"avatar"));svc.appendChild(el("h2",s.service));
  head.appendChild(svc);head.appendChild(el("span",LABEL[s.status]||s.status,"pill "+s.status));c.appendChild(head);
  const meta=el("div",undefined,"meta");
  if(s.since){meta.appendChild(document.createTextNode("Since "));meta.appendChild(el("b",localText(s.since)));
    if(s.eta){meta.appendChild(document.createTextNode(" \u00b7 back to operational automatically at "));meta.appendChild(el("b",localText(s.eta)))}}
  else meta.textContent="Working normally: VulquantaFS's calls to "+s.service+" are not affected.";
  c.appendChild(meta);
  if(s.message)c.appendChild(el("div",s.message,"msg"));
  if(sch){c.appendChild(el("div","Scheduled: "+(LABEL[sch.status]||sch.status)+" from "+localText(sch.starts_at)+
    (sch.eta?" until "+localText(sch.eta):"")+(sch.message?" \u2014 "+sch.message:""),"sched"))}
  const form=el("div",undefined,"form");
  // The status: a row of buttons backed by one hidden field (its value is
  // what is sent and what the draft logic compares).
  const stat=el("input");stat.type="hidden";stat.value=base.status;
  const seg=el("div",undefined,"seg");seg.setAttribute("role","group");
  seg.setAttribute("aria-label","Status for "+s.service);
  const sync=()=>seg.querySelectorAll("button").forEach(b=>{const on=b.dataset.v===stat.value;
    b.classList.toggle("on",on);b.setAttribute("aria-pressed",on?"true":"false")});
  STATUSES.forEach(v=>{const b=el("button",LABEL[v]);b.type="button";b.dataset.v=v;
    b.onclick=()=>{stat.value=v;sync()};seg.appendChild(b)});
  stat.addEventListener("change",sync);sync();
  const msg=el("textarea");msg.rows=2;msg.maxLength=500;msg.value=base.message||"";
  // A time field remembers the exact instant it shows (data-iso) next to
  // its minute-precision text (data-shown): sent unchanged, the field sends
  // that instant, also when restored as a draft after a redraw.
  const timeField=stored=>{const i=el("input");i.type="datetime-local";
    i.value=stored?localInput(stored):"";i.dataset.iso=stored||"";i.dataset.shown=i.value;return i};
  const startIn=timeField(editsSchedule?sch.starts_at:null);
  // Start from the stored values: changing only the message must not drop
  // them (clearing a field does).
  const eta=timeField(base.eta);
  stat.id="status-"+s.service;msg.id="message-"+s.service;eta.id="eta-"+s.service;startIn.id="start-"+s.service;
  // What the card showed when drawn: only fields changed since are drafts.
  [stat,msg,startIn,eta].forEach(e=>{e.dataset.initial=ident(e);e.dataset.version=s.version||""});
  const lab=(text,ctl)=>{const l=el("label",text);l.htmlFor=ctl.id;return l};
  form.appendChild(el("div","Status","lbl"));form.appendChild(seg);form.appendChild(stat);
  form.appendChild(lab("Incident message (optional)",msg));form.appendChild(msg);
  const times=el("div",undefined,"times");
  const col=(ctl,title,hint)=>{const d=el("div");d.appendChild(lab(title,ctl));d.appendChild(ctl);d.appendChild(el("div",hint,"hint"));return d};
  times.appendChild(col(startIn,"Start (optional, local time)","Empty: at once. Later: the server starts it then, also with this page closed."));
  times.appendChild(col(eta,"End (optional, local time)","The service goes back to operational automatically at this time."));
  form.appendChild(times);
  const now=el("div","","now");now.dataset.clock="1";form.appendChild(now);
  const warn=el("div",undefined,"warn");form.appendChild(warn);
  const row=el("div",undefined,"actions");const apply=el("button",startIn.value?"Update schedule":"Apply","primary");
  const restore=el("button",editsSchedule?"Cancel scheduled outage":"Restore operational","ghost");
  const relabel=()=>{apply.textContent=startIn.value?"Schedule":"Apply"};
  startIn.addEventListener("input",relabel);startIn.addEventListener("change",relabel);
  const iso=input=>!input.value?null:
    (input.dataset.iso&&input.value===input.dataset.shown?input.dataset.iso:new Date(input.value).toISOString());
  const send=async(status)=>{if(busy)return;
  // A draft carried over from before someone else's change: send it only
  // after the administrator has looked at the new state (second click).
  if(c.dataset.stale==="1"){c.dataset.stale="0";
    warn.textContent="Click again to send these changes over the current status.";return}
  const gen=sessionGen;busy=true;setButtons(false);$("err").textContent="";
  // What this card sends: after success these values are no longer drafts,
  // but edits typed while the request ran (other values) still are.
  const sent={[stat.id]:ident(stat),[msg.id]:ident(msg),[eta.id]:ident(eta),[startIn.id]:ident(startIn)};try{
    const off=status==="operational";
    await api("/api/outage/"+s.service,{method:"PUT",body:JSON.stringify({status,if_version:s.version||"",
      message:off?null:(msg.value||null),
      eta:off?null:iso(eta),
      starts_at:off?null:iso(startIn)})});
    // After a logout the old session's action touches the page no more.
    if(gen!==sessionGen)return;
    // Accepted: these values are no drafts, also for a later redraw (an ETA
    // retry) if the refresh right after fails.
    pendingSent={...(pendingSent||{}),...sent};
    await refresh(true,sent)}catch(e){if(gen!==sessionGen)return;
      if(e.message!=="expired"){$("err").textContent=e.message;
      // Show the current state (after a 409: someone else's change) while
      // keeping what was typed on every card; nothing is sent again.
      try{await refresh(true)}catch(_){}}}
    // One action and its refresh at a time: no competing refreshes. Only the
    // session that started it releases the lock.
    finally{if(gen===sessionGen){busy=false;setButtons(true)}}};
  apply.onclick=()=>send(stat.value);restore.onclick=()=>send("operational");
  row.appendChild(apply);row.appendChild(restore);form.appendChild(row);c.appendChild(form);return c;
}
let refreshSeq=0;
let busy=false;
let sessionGen=0;
function setButtons(on){document.querySelectorAll("#services button").forEach(b=>{b.disabled=!on})}
let pendingSent=null;
async function refresh(keepDrafts,sentNow){
  // Only the newest refresh may draw: an older, slower one must not undo it.
  const seq=++refreshSeq;const gen=sessionGen;
  const st=await (await fetch("/api/outage",{cache:"no-store"})).json();
  const hist=await api("/api/outage/history");
  // A newer refresh, or a logout since this one began: do not draw.
  if(seq!==refreshSeq||gen!==sessionGen)return;
  // Every accepted submission not yet consumed by a successful redraw.
  const sent=pendingSent||sentNow;pendingSent=null;
  // Snapshot just before redrawing, so edits made during the requests
  // count too. Only edited fields are kept: an untouched field (an ETA in
  // particular) shows the server's current value, not a stale copy.
  const drafts={};
  if(keepDrafts)document.querySelectorAll("#services textarea,#services input")
    .forEach(e=>{
      // A field this action sent is a draft only if it changed since it was
      // sent; any other field if it differs from what its card first showed.
      const changed=sent&&e.id in sent?ident(e)!==sent[e.id]:ident(e)!==e.dataset.initial;
      if(changed)drafts[e.id]={value:e.value,version:e.dataset.version,
        iso:e.dataset.iso,shown:e.dataset.shown,
        stale:e.closest(".card").dataset.stale==="1"}});
  const box=$("services");box.replaceChildren(...st.services.map(card));tick();
  scheduleEtaRefresh(st.services);
  Object.entries(drafts).forEach(([id,d])=>{const e=document.getElementById(id);if(!e)return;
    e.value=d.value;
    // A restored time keeps the instant it stood for when it was typed or
    // drawn, not one re-read from its text against the new card.
    if(d.iso!==undefined){e.dataset.iso=d.iso;e.dataset.shown=d.shown}
    e.dispatchEvent(new Event("change"));
    // The draft was typed against another version: say so on the card.
    // A warning not yet acknowledged survives the redraw as well.
    if(e.dataset.version!==d.version||d.stale){const c=e.closest(".card");c.dataset.stale="1";
      c.querySelector(".warn").textContent="Unsent changes from before another update: review them against the current status above."}});
  const body=$("history");
  body.replaceChildren(...hist.map(i=>{const tr=el("tr");
    const last=i.updates[i.updates.length-1];
    tr.appendChild(el("td",i.service,"cap"));tr.appendChild(el("td",shortText(i.started_at)));
    tr.appendChild(el("td",i.started_by));
    tr.appendChild(el("td",i.resolved_at?shortText(i.resolved_at)+" ("+i.resolved_by+")":"active"));
    const td=el("td");td.appendChild(el("span",LABEL[last.status]||last.status,"pill "+last.status));tr.appendChild(td);
    return tr}));
  $("nohistory").classList.toggle("hidden",hist.length>0);
}
</script></body></html>
"""

CSP = (
    "default-src 'none'; script-src 'nonce-{n}'; style-src 'nonce-{n}'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def render(nonce: str) -> str:
    return PAGE.replace("__NONCE__", nonce)


def headers(nonce: str) -> dict:
    return {
        "Content-Security-Policy": CSP.format(n=nonce),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
    }
