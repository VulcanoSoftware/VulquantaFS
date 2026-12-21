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
:root{color-scheme:dark light;font-family:system-ui,sans-serif}
body{margin:0;background:#0f172a;color:#e2e8f0}
main{max-width:56rem;margin:0 auto;padding:1.5rem}
h1{font-size:1.4rem}h2{font-size:1.1rem;margin:0 0 .5rem}
.warn{color:#fbbf24;font-size:.9rem;margin-top:.4rem}
.etarow{display:flex;align-items:center;gap:.8rem;flex-wrap:wrap}
.now{color:#94a3b8;font-size:.9rem}
.card{background:#1e293b;border:1px solid #334155;border-radius:.6rem;padding:1rem;margin:.8rem 0}
label{display:block;font-size:.85rem;margin:.5rem 0 .2rem;color:#94a3b8}
input,select,textarea,button{font:inherit;padding:.4rem .6rem;border-radius:.4rem;border:1px solid #475569;background:#0f172a;color:inherit;max-width:100%}
textarea{width:100%;box-sizing:border-box}
button{cursor:pointer;background:#2563eb;border-color:#2563eb;margin-right:.4rem}
button.secondary{background:transparent;border-color:#475569}
.badge{display:inline-block;padding:.1rem .5rem;border-radius:1rem;font-size:.8rem;background:#166534}
.badge.degraded{background:#854d0e}.badge.partial_outage{background:#9a3412}
.badge.major_outage{background:#991b1b}.badge.maintenance{background:#1d4ed8}
.note{color:#fbbf24;font-size:.85rem}.err{color:#f87171}
table{width:100%;border-collapse:collapse;font-size:.85rem}
td,th{text-align:left;padding:.3rem;border-bottom:1px solid #334155}
.hidden{display:none}
</style></head><body><main>
<h1>VulquantaFS outage simulation</h1>
<p class="note">These statuses have real effect on this server: while a service is
not operational, VulquantaFS's own calls to it are delayed or fail as in a real
outage (degraded: slower; partial outage: about half fail; major outage and
maintenance: all fail). Transfers, retries and failover react for real. The
services themselves and the network are untouched. Set a service back to
operational to end it, or give an estimated resolution: at that time it goes
back to operational automatically.</p>
<section id="login" class="card">
<h2>Administrator login</h2>
<form id="loginform"><label for="u">Username</label><input id="u" autocomplete="username" required>
<label for="p">Password</label><input id="p" type="password" autocomplete="current-password">
<p><button type="submit">Log in</button></p><p id="loginerr" class="err"></p></form>
</section>
<section id="dash" class="hidden">
<p><span id="who"></span> <button class="secondary" id="logout">Log out</button></p>
<div id="services"></div>
<div class="card"><h2>Incident history</h2><table><thead><tr><th>Service</th><th>Started</th>
<th>By</th><th>Resolved</th><th>Last status</th></tr></thead><tbody id="history"></tbody></table></div>
<p id="err" class="err"></p>
</section></main>
<script nonce="__NONCE__">
"use strict";
const STATUSES=["operational","degraded","partial_outage","major_outage","maintenance"];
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
  $("services").replaceChildren();$("history").replaceChildren();$("dash").classList.add("hidden");$("login").classList.remove("hidden");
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
    $("who").textContent="Signed in as "+me.user;
    $("login").classList.add("hidden");$("dash").classList.remove("hidden");$("p").value="";
    try{await refresh()}
    catch(e){if(mine()&&e.message!=="expired")logout("Could not load the status: "+e.message)}
  }catch(e){if(!mine())return;token=null;$("loginerr").textContent=e.message==="Login failed."?e.message:"Could not reach the server."}
};
function localText(iso){
  // ISO (UTC) -> this browser's local date and time, with its time zone.
  const d=new Date(iso);if(isNaN(d))return iso;
  return d.toLocaleString(undefined,{dateStyle:"short",timeStyle:"medium"})+" ("+ZONE+")";
}
const ZONE=Intl.DateTimeFormat().resolvedOptions().timeZone||"local time";
function tick(){
  // The local time now, next to every estimated-resolution field.
  const t="Local time now: "+new Date().toLocaleString(undefined,{dateStyle:"short",timeStyle:"medium"})+" ("+ZONE+")";
  document.querySelectorAll("[data-clock]").forEach(e=>{e.textContent=t});
}
setInterval(tick,1000);
// Redraw when the next estimated resolution is reached, so the page shows
// the automatic return to operational without a manual reload.
let etaTimer=null;
function scheduleEtaRefresh(services){
  if(etaTimer){clearTimeout(etaTimer);etaTimer=null}
  const next=services.map(s=>s.eta?Date.parse(s.eta):NaN).filter(t=>!isNaN(t)).sort((a,b)=>a-b)[0];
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
function localInput(iso){
  // ISO (UTC) -> the value a datetime-local input expects, in local time.
  const d=new Date(iso);if(isNaN(d))return "";
  const p=n=>String(n).padStart(2,"0");
  return d.getFullYear()+"-"+p(d.getMonth()+1)+"-"+p(d.getDate())+"T"+p(d.getHours())+":"+p(d.getMinutes());
}
function card(s){
  const c=el("div",undefined,"card");const h=el("h2",s.service+" ");
  h.appendChild(el("span",s.status.replace("_"," "),"badge "+s.status));c.appendChild(h);
  if(s.since)c.appendChild(el("div","Since "+localText(s.since)+
    (s.eta?" · back to operational automatically at "+localText(s.eta):"")));
  if(s.message)c.appendChild(el("div",s.message));
  const sel=el("select");STATUSES.forEach(v=>{const o=el("option",v.replace("_"," "));o.value=v;if(v===s.status)o.selected=true;sel.appendChild(o)});
  const msg=el("textarea");msg.rows=2;msg.maxLength=500;msg.value=s.message||"";
  const eta=el("input");eta.type="datetime-local";
  // Start from the stored ETA: changing only the message must not drop it
  // (clearing the field does).
  eta.value=s.eta?localInput(s.eta):"";const etaShown=eta.value;
  sel.id="status-"+s.service;msg.id="message-"+s.service;eta.id="eta-"+s.service;
  // What the card showed when drawn: only fields changed since are drafts.
  [sel,msg,eta].forEach(e=>{e.dataset.initial=e.value;e.dataset.version=s.version||""});
  const lab=(text,ctl)=>{const l=el("label",text);l.htmlFor=ctl.id;return l};
  c.appendChild(lab("Status",sel));c.appendChild(sel);
  c.appendChild(lab("Incident message (optional)",msg));c.appendChild(msg);
  c.appendChild(lab("Estimated resolution (optional, local time): the service goes back to operational automatically at this time",eta));
  const at=el("div",undefined,"etarow");at.appendChild(eta);
  const now=el("span","","now");now.dataset.clock="1";at.appendChild(now);c.appendChild(at);
  const warn=el("div",undefined,"warn");c.appendChild(warn);
  const row=el("p");const apply=el("button","Apply");const restore=el("button","Restore operational","secondary");
  const send=async(status)=>{if(busy)return;
  // A draft carried over from before someone else's change: send it only
  // after the administrator has looked at the new state (second click).
  if(c.dataset.stale==="1"){c.dataset.stale="0";
    warn.textContent="Click again to send these changes over the current status.";return}
  const gen=sessionGen;busy=true;setButtons(false);$("err").textContent="";
  // What this card sends: after success these values are no longer drafts,
  // but edits typed while the request ran (other values) still are.
  const sent={[sel.id]:sel.value,[msg.id]:msg.value,[eta.id]:eta.value};try{
    await api("/api/outage/"+s.service,{method:"PUT",body:JSON.stringify({status,if_version:s.version||"",
      message:status==="operational"?null:(msg.value||null),
      eta:status==="operational"||!eta.value?null:
        (s.eta&&eta.value===etaShown?s.eta:new Date(eta.value).toISOString())})});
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
  apply.onclick=()=>send(sel.value);restore.onclick=()=>send("operational");
  row.appendChild(apply);row.appendChild(restore);c.appendChild(row);return c;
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
  if(keepDrafts)document.querySelectorAll("#services select,#services textarea,#services input")
    .forEach(e=>{
      // A field this action sent is a draft only if it changed since it was
      // sent; any other field if it differs from what its card first showed.
      const changed=sent&&e.id in sent?e.value!==sent[e.id]:e.value!==e.dataset.initial;
      if(changed)drafts[e.id]={value:e.value,version:e.dataset.version,
        stale:e.closest(".card").dataset.stale==="1"}});
  const box=$("services");box.replaceChildren(...st.services.map(card));tick();
  scheduleEtaRefresh(st.services);
  Object.entries(drafts).forEach(([id,d])=>{const e=document.getElementById(id);if(!e)return;
    e.value=d.value;
    // The draft was typed against another version: say so on the card.
    // A warning not yet acknowledged survives the redraw as well.
    if(e.dataset.version!==d.version||d.stale){const c=e.closest(".card");c.dataset.stale="1";
      c.querySelector(".warn").textContent="Unsent changes from before another update: review them against the current status above."}});
  const body=$("history");
  body.replaceChildren(...hist.map(i=>{const tr=el("tr");
    const last=i.updates[i.updates.length-1];
    [i.service,i.started_at,i.started_by,i.resolved_at?i.resolved_at+" ("+i.resolved_by+")":"active",last.status]
      .forEach(t=>tr.appendChild(el("td",t)));return tr}));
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
