"""Lead board — the Apostles CRM prospects, browsable on the LAN.

Travis (2026-07-11): "make the lead database locally hosted so I can decide
on our first outreach." A DECISION tool over ``apostles_crm.prospects``
(513 verified-Populi institutions): filter, sort, rank, annotate. It sends
NOTHING — the no-outreach-until-greenlight rule stays absolute; the only
writes are outreach.priority / outreach.status / a touches[] note.

Runs as its own container (port 8030) so it is NEVER exposed through the
public Cloudflare tunnel (which maps only the student app on 8080). Reach it
on the LAN / Tailscale: http://<host>:8030/
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel

MONGO_URL = os.environ.get("MONGO_URL", "mongodb://mongodb:27017")
app = FastAPI(title="Apostles Lead Board")
_client: AsyncIOMotorClient | None = None


def _coll():
    global _client
    if _client is None:
        _client = AsyncIOMotorClient(MONGO_URL)
    return _client["apostles_crm"]["prospects"]


@app.get("/api/leads")
async def leads():
    out = []
    async for d in _coll().find({}):
        a = d.get("academic") or {}
        c = d.get("contact") or {}
        o = d.get("outreach") or {}
        p = d.get("populi") or {}
        out.append({
            "id": str(d["_id"]),
            "name": d.get("institution_name") or d.get("institution") or str(d["_id"]),
            "tradition": a.get("tradition") or "",
            "confidence": a.get("tradition_confidence") or "",
            "enrollment": a.get("enrollment"),
            "enrollment_est": bool(a.get("enrollment_estimated")),
            "christian": a.get("is_christian"),
            "state": d.get("state") or "",
            "website": d.get("website") or "",
            "subdomain": p.get("subdomain") or "",
            "confirmed": bool(p.get("confirmed")),
            "contact_name": c.get("primary_name") or "",
            "contact_title": c.get("primary_title") or "",
            "contact_email": c.get("primary_email") or "",
            "contact_quality": c.get("quality") or "none",
            "status": o.get("status") or "new",
            "stage": o.get("stage") or "not_contacted",
            "priority": o.get("priority"),
            "next_action": o.get("next_action") or "",
            "notes": [t for t in (o.get("touches") or []) if t.get("kind") == "note"][-3:],
            "flags": (d.get("meta") or {}).get("flags") or [],
        })
    return {"leads": out, "total": len(out)}


class LeadUpdate(BaseModel):
    priority: int | None = None       # 1 = first wave, 2, 3; 0 clears
    status: str | None = None         # new | shortlisted | hold | disqualified
    note: str | None = None


@app.post("/api/leads/{lead_id}")
async def update_lead(lead_id: str, body: LeadUpdate):
    sets: dict = {}
    if body.priority is not None:
        sets["outreach.priority"] = body.priority or None
    if body.status:
        if body.status not in ("new", "shortlisted", "hold", "disqualified"):
            raise HTTPException(400, "bad status")
        sets["outreach.status"] = body.status
    update: dict = {}
    if sets:
        update["$set"] = sets
    if body.note and body.note.strip():
        update.setdefault("$push", {})["outreach.touches"] = {
            "kind": "note", "body": body.note.strip()[:600],
            "ts": datetime.now(timezone.utc).isoformat()}
    if not update:
        raise HTTPException(400, "nothing to update")
    r = await _coll().update_one({"_id": lead_id}, update)
    if not r.matched_count:
        raise HTTPException(404, "unknown lead")
    return {"ok": True}


PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Apostles Lead Board</title>
<style>
  *{box-sizing:border-box;margin:0}
  body{font-family:system-ui,-apple-system,'Segoe UI',sans-serif;background:#F4F4F7;color:#1B1B1B;font-size:13.5px}
  header{background:#fff;border-bottom:1px solid #E2E2E8;padding:14px 22px;display:flex;align-items:baseline;gap:14px;flex-wrap:wrap;position:sticky;top:0;z-index:10}
  header h1{font-size:17px}
  header .n{color:#5B5B5B;font-size:12.5px}
  header .warn{margin-left:auto;font-size:11px;font-weight:700;color:#8A5A06;background:#FBEBC2;border-radius:12px;padding:4px 11px}
  .bar{display:flex;gap:8px;padding:12px 22px;flex-wrap:wrap;align-items:center}
  .bar select,.bar input{font:inherit;border:1px solid #D9D9E3;border-radius:8px;padding:7px 10px;background:#fff}
  .bar input{min-width:220px}
  .chips{display:flex;gap:6px;flex-wrap:wrap;padding:0 22px 8px;font-size:11.5px;color:#5B5B5B}
  .chips b{color:#3B29FF}
  table{width:calc(100% - 44px);margin:6px 22px 40px;border-collapse:collapse;background:#fff;border:1px solid #E2E2E8;border-radius:10px;overflow:hidden}
  th{font-size:10.5px;text-transform:uppercase;letter-spacing:.5px;color:#7A7A88;text-align:left;padding:9px 10px;border-bottom:1px solid #E9E9EF;background:#FAFAFC;cursor:pointer;white-space:nowrap}
  td{padding:8px 10px;border-bottom:1px solid #F1F1F5;vertical-align:top}
  tr:hover td{background:#FAFAFF}
  .nm{font-weight:600;max-width:260px}
  .nm a{color:#1B1B1B;text-decoration:none}
  .nm a:hover{color:#3B29FF}
  .sub{font-size:11px;color:#8A8A8A}
  .tag{display:inline-block;font-size:10.5px;font-weight:700;border-radius:9px;padding:2px 8px;background:#EFEFF5;color:#55556B}
  .tag.orth{background:#E4E0FF;color:#3323C9}.tag.cath{background:#FBDFEA;color:#A81E60}
  .tag.evan,.tag.prot,.tag.bapt,.tag.refo{background:#DCF3E6;color:#116A3E}
  .cq.good{color:#116A3E;font-weight:700}.cq.none{color:#B42525}
  .pri{display:flex;gap:3px}
  .pri button{width:24px;height:24px;border:1px solid #D9D9E3;background:#fff;border-radius:6px;cursor:pointer;font-size:11px;font-weight:800;color:#8A8A8A}
  .pri button.on{background:#3B29FF;border-color:#3B29FF;color:#fff}
  select.st{font-size:11.5px;border:1px solid #D9D9E3;border-radius:6px;padding:3px 5px;background:#fff}
  .notebtn{font-size:11px;border:none;background:none;color:#3B29FF;cursor:pointer;font-weight:700;padding:2px 0}
  .note{font-size:11px;color:#6B6B6B;max-width:220px}
  @media(max-width:900px){ table,thead,tbody,tr{display:block} th{display:none}
    td{display:flex;justify-content:space-between;gap:10px} td::before{content:attr(data-l);font-weight:700;color:#7A7A88;font-size:10.5px}}
</style></head><body>
<header><h1>Apostles Lead Board</h1><span class="n" id="count"></span>
<span class="warn">decision tool — nothing sends without your greenlight</span></header>
<div class="bar">
  <input id="q" placeholder="Search name / state / contact…">
  <select id="f-trad"><option value="">All traditions</option></select>
  <select id="f-contact"><option value="">Any contact</option><option value="has">Has email</option><option value="none">No contact yet</option></select>
  <select id="f-status"><option value="">Any status</option><option>new</option><option>shortlisted</option><option>hold</option><option>disqualified</option></select>
  <select id="f-pri"><option value="">Any priority</option><option value="1">Wave 1</option><option value="2">Wave 2</option><option value="3">Wave 3</option><option value="p">Any ranked</option></select>
</div>
<div class="chips" id="chips"></div>
<table><thead><tr>
  <th data-k="name">Institution</th><th data-k="tradition">Tradition</th>
  <th data-k="enrollment">Enroll</th><th data-k="state">State</th>
  <th data-k="contact_quality">Contact</th><th data-k="status">Status</th>
  <th>Wave</th><th>Notes</th>
</tr></thead><tbody id="rows"></tbody></table>
<script>
let LEADS=[], sortK='enrollment', sortD=-1;
const $=id=>document.getElementById(id);
function esc(s){return (s==null?'':String(s)).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function tcls(t){t=(t||'').toLowerCase();
  if(t.includes('orth'))return 'orth'; if(t.includes('cath'))return 'cath';
  if(t.includes('evan'))return 'evan'; if(t.includes('prot')||t.includes('bapt')||t.includes('refor'))return 'prot'; return '';}
async function load(){
  const d=await fetch('/api/leads').then(r=>r.json());
  LEADS=d.leads||[];
  const trads=[...new Set(LEADS.map(l=>l.tradition).filter(Boolean))].sort();
  $('f-trad').innerHTML='<option value="">All traditions</option>'+trads.map(t=>`<option>${esc(t)}</option>`).join('');
  render();
}
function filtered(){
  const q=($('q').value||'').toLowerCase(), ft=$('f-trad').value, fc=$('f-contact').value,
        fs=$('f-status').value, fp=$('f-pri').value;
  let rows=LEADS.filter(l=>
    (!q || (l.name+' '+l.state+' '+l.contact_name+' '+l.contact_email).toLowerCase().includes(q)) &&
    (!ft || l.tradition===ft) &&
    (!fc || (fc==='has' ? !!l.contact_email : !l.contact_email)) &&
    (!fs || l.status===fs) &&
    (!fp || (fp==='p' ? !!l.priority : l.priority===+fp)));
  rows.sort((a,b)=>{ const x=a[sortK], y=b[sortK];
    if(x==null&&y==null)return 0; if(x==null)return 1; if(y==null)return -1;
    return (x<y?-1:x>y?1:0)*sortD; });
  return rows;
}
function render(){
  const rows=filtered();
  $('count').textContent=rows.length+' of '+LEADS.length+' institutions';
  const w1=LEADS.filter(l=>l.priority===1).length, sh=LEADS.filter(l=>l.status==='shortlisted').length,
        em=LEADS.filter(l=>l.contact_email).length;
  $('chips').innerHTML=`<span><b>${w1}</b> in wave 1</span> · <span><b>${sh}</b> shortlisted</span> · <span><b>${em}</b> with a named email</span>`;
  $('rows').innerHTML=rows.map(l=>`<tr data-id="${esc(l.id)}">
    <td data-l="Institution" class="nm">${l.website?`<a href="${esc(l.website)}" target="_blank" rel="noopener">${esc(l.name)}</a>`:esc(l.name)}
      <div class="sub">${esc(l.subdomain)}.populiweb.com${l.confirmed?' ✓':''}</div></td>
    <td data-l="Tradition"><span class="tag ${tcls(l.tradition)}">${esc(l.tradition||'?')}</span>
      <div class="sub">${esc(l.confidence)}</div></td>
    <td data-l="Enroll">${l.enrollment!=null?l.enrollment+(l.enrollment_est?'~':''):'—'}</td>
    <td data-l="State">${esc(l.state||'—')}</td>
    <td data-l="Contact" class="cq ${l.contact_email?'good':'none'}">${l.contact_email?esc(l.contact_name||l.contact_email):'none'}
      ${l.contact_email?`<div class="sub">${esc(l.contact_title||'')} ${esc(l.contact_email)}</div>`:''}</td>
    <td data-l="Status"><select class="st" data-act="status">
      ${['new','shortlisted','hold','disqualified'].map(s=>`<option ${s===l.status?'selected':''}>${s}</option>`).join('')}</select></td>
    <td data-l="Wave"><div class="pri">${[1,2,3].map(p=>
      `<button data-act="pri" data-p="${p}" class="${l.priority===p?'on':''}">${p}</button>`).join('')}</div></td>
    <td data-l="Notes"><div class="note">${(l.notes||[]).map(n=>esc(n.body)).join('<br>')}</div>
      <button class="notebtn" data-act="note">+ note</button></td>
  </tr>`).join('');
}
document.addEventListener('input',e=>{ if(e.target.closest('.bar')) render(); });
document.querySelectorAll('th[data-k]').forEach(th=>th.addEventListener('click',()=>{
  const k=th.dataset.k; sortD=(sortK===k)?-sortD:(k==='enrollment'?-1:1); sortK=k; render();}));
document.addEventListener('click',async e=>{
  const tr=e.target.closest('tr[data-id]'); if(!tr) return;
  const id=tr.dataset.id, lead=LEADS.find(l=>l.id===id);
  if(e.target.dataset.act==='pri'){
    const p=+e.target.dataset.p, val=(lead.priority===p)?0:p;
    await fetch('/api/leads/'+encodeURIComponent(id),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({priority:val})});
    lead.priority=val||null; render();
  }else if(e.target.dataset.act==='note'){
    const body=prompt('Note for '+lead.name+':'); if(!body) return;
    await fetch('/api/leads/'+encodeURIComponent(id),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({note:body})});
    lead.notes=(lead.notes||[]).concat([{body}]); render();
  }});
document.addEventListener('change',async e=>{
  const tr=e.target.closest('tr[data-id]'); if(!tr) return;
  if(e.target.dataset.act==='status'){
    const id=tr.dataset.id, lead=LEADS.find(l=>l.id===id);
    await fetch('/api/leads/'+encodeURIComponent(id),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({status:e.target.value})});
    lead.status=e.target.value; render();
  }});
load();
</script></body></html>"""


@app.get("/", response_class=HTMLResponse)
async def page(request: Request):
    return HTMLResponse(PAGE)
