"""Simulated service outages for the status page (issue #30, section 7).

Administrators (``admin: true`` users) can flip Telegram, Discord,
GitHub and GitLab between operational/degraded/partial/major/
maintenance here. These are *simulated* statuses only: nothing in this
module touches the real backends or network connections, so a simulated
"Telegram outage" never interrupts a single real Telegram call. The
public payload says ``"simulated": true`` so it can never be mistaken
for measured availability.

State and incident history persist as JSON in the data directory
(atomic replace), so they survive restarts. This module is deliberately
framework-free: the manager app exposes it over HTTP.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from typing import Optional

SERVICES = ("telegram", "discord", "github", "gitlab")
STATUSES = (
    "operational",
    "degraded",
    "partial_outage",
    "major_outage",
    "maintenance",
)


@dataclass
class ServiceStatus:
    service: str
    status: str = "operational"
    message: str = ""
    eta: Optional[str] = None
    updated_by: str = ""
    updated_at: float = 0.0

    def to_dict(self) -> dict:
        return {
            "service": self.service,
            "status": self.status,
            "message": self.message,
            "eta": self.eta,
            "updated_by": self.updated_by,
            "updated_at": self.updated_at,
        }


class OutageStore:
    """Current simulated statuses plus the incident history, on disk."""

    def __init__(self, path: Optional[str] = None):
        self._path = path
        self._lock = threading.Lock()
        now = time.time()
        self._status: dict[str, ServiceStatus] = {
            service: ServiceStatus(service=service, updated_at=now)
            for service in SERVICES
        }
        self._history: list[dict] = []
        if path and os.path.exists(path):
            self._load()

    def _load(self) -> None:
        try:
            with open(self._path or "", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return  # missing/corrupt state: start operational, never crash boot
        if not isinstance(data, dict):
            return
        services = data.get("services") or {}
        if isinstance(services, dict):
            for service, raw in services.items():
                current = self._status.get(service)
                if current is None or not isinstance(raw, dict):
                    continue
                if raw.get("status") in STATUSES:
                    current.status = raw["status"]
                current.message = str(raw.get("message") or "")
                eta = raw.get("eta")
                current.eta = eta if isinstance(eta, str) and eta else None
                current.updated_by = str(raw.get("updated_by") or "")
                try:
                    current.updated_at = float(raw.get("updated_at") or current.updated_at)
                except (TypeError, ValueError):
                    pass
        history = data.get("history") or []
        if isinstance(history, list):
            self._history = [entry for entry in history if isinstance(entry, dict)]

    def _save_locked(self) -> None:
        if not self._path:
            return
        payload = {
            "services": {svc: st.to_dict() for svc, st in self._status.items()},
            "history": self._history,
        }
        directory = os.path.dirname(self._path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp_path = self._path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
        os.replace(tmp_path, self._path)

    def get_public(self) -> dict:
        """What visitors see: simulated statuses, no admin controls."""
        with self._lock:
            return {
                "simulated": True,
                "services": {
                    svc: self._status[svc].to_dict() for svc in SERVICES
                },
            }

    def set_status(
        self,
        service: str,
        status: str,
        admin: str,
        message: str = "",
        eta: Optional[str] = None,
    ) -> ServiceStatus:
        """Set one service's simulated status and record the incident.

        Only an actual change (status, message or ETA) is recorded and
        persisted; re-saving the same state is a no-op besides the
        ``updated_by``/timestamp refresh. Services are independent:
        touching one never affects another.
        """
        if service not in SERVICES:
            raise ValueError(
                f"unknown service {service!r}; available: {', '.join(SERVICES)}"
            )
        if status not in STATUSES:
            raise ValueError(
                f"unknown status {status!r}; available: {', '.join(STATUSES)}"
            )
        clean_message = (message or "").strip()
        clean_eta = eta.strip() if isinstance(eta, str) and eta.strip() else None
        with self._lock:
            current = self._status[service]
            changed = (
                current.status != status
                or current.message != clean_message
                or current.eta != clean_eta
            )
            previous = current.status
            current.status = status
            current.message = clean_message
            current.eta = clean_eta
            current.updated_by = admin
            current.updated_at = time.time()
            if changed:
                self._history.append(
                    {
                        "service": service,
                        "from": previous,
                        "to": status,
                        "admin": admin,
                        "at": current.updated_at,
                        "message": clean_message,
                        "eta": clean_eta,
                    }
                )
                self._save_locked()
            return current

    def reset(self, service: str, admin: str) -> ServiceStatus:
        return self.set_status(service, "operational", admin)

    def history(self, limit: int = 100) -> list[dict]:
        with self._lock:
            return list(reversed(self._history))[: max(0, limit)]


_ADMIN_PAGE_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VulquantaFS outage management</title>
<style>
 body { font-family: system-ui, sans-serif; margin: 2rem auto; max-width: 880px; padding: 0 1rem; }
 .svc { border: 1px solid #8884; border-radius: 8px; padding: 1rem; margin: 1rem 0; }
 .svc h2 { margin: 0 0 .5rem; text-transform: capitalize; }
 .row { display: flex; flex-wrap: wrap; gap: .5rem; align-items: center; }
 input, select { padding: .35rem .5rem; }
 .msg { flex: 1 1 220px; } .eta { flex: 1 1 180px; }
 .status { font-weight: 600; } .err { color: #b00020; white-space: pre-wrap; }
 table { border-collapse: collapse; width: 100%; margin-top: .5rem; font-size: .9em; }
 th, td { border-bottom: 1px solid #8884; text-align: left; padding: .3rem .4rem; }
</style>
</head>
<body>
<h1>Outage management</h1>
<p>Simulated statuses only &mdash; these never affect the real Telegram,
Discord, GitHub or GitLab connections. Administrators only; your browser
login is reused.</p>
<div id="error" class="err"></div>
<div id="services"></div>
<h2>Incident history</h2>
<table><thead><tr><th>When</th><th>Service</th><th>Change</th><th>By</th><th>Message</th></tr></thead>
<tbody id="history"></tbody></table>
<script>
const STATUSES = ['operational','degraded','partial_outage','major_outage','maintenance'];
const api =async (path, opts={}) => {
  const r = await fetch(path, {headers: {'X-Requested-With': 'XMLHttpRequest'}, ...opts});
  if (!r.ok) throw new Error(await r.text());
  return r.json();
};
async function load() {
  document.getElementById('error').textContent = '';
  try {
    const data = await api('outage');
    const box = document.getElementById('services'); box.innerHTML = '';
    for (const [name, st] of Object.entries(data.services)) {
      const div = document.createElement('div'); div.className = 'svc';
      div.innerHTML = '<h2></h2><p>Current: <span class="status"></span></p>';
      div.querySelector('h2').textContent = name;
      div.querySelector('.status').textContent = st.status + (st.message ? ' \u2014 ' + st.message : '');
      const row = document.createElement('div'); row.className = 'row';
      const sel = document.createElement('select');
      for (const s of STATUSES) { const o = document.createElement('option'); o.value=o.textContent=s; sel.appendChild(o); }
      sel.value = st.status;
      const msg = document.createElement('input'); msg.className='msg'; msg.placeholder='Incident message (optional)'; msg.value=st.message||'';
      const eta = document.createElement('input'); eta.className='eta'; eta.placeholder='ETA, e.g. 2026-12-09T18:00:00Z'; eta.value=st.eta||'';
      const save = document.createElement('button'); save.textContent='Apply';
      const reset = document.createElement('button'); reset.textContent='Restore operational';
      save.onclick = async () => { try { await apply(name, sel.value, msg.value, eta.value); } catch(e){ showErr(e); } };
      reset.onclick = async () => { try { await apply(name, 'operational', '', ''); } catch(e){ showErr(e); } };
      row.append(sel, msg, eta, save, reset); div.appendChild(row); box.appendChild(div);
    }
    const hist = await api('outage/history');
    const tb = document.getElementById('history'); tb.innerHTML='';
    for (const h of hist.history || []) {
      const tr = document.createElement('tr');
      const cells = [new Date(h.at*1000).toLocaleString(), h.service, h.from+' \u2192 '+h.to, h.admin, h.message||''];
      for (const c of cells) { const td=document.createElement('td'); td.textContent=c; tr.appendChild(td); }
      tb.appendChild(tr);
    }
  } catch(e) { showErr(e); }
}
async function apply(service, status, message, eta) {
  await api('outage/'+encodeURIComponent(service), {method:'PUT',
    headers:{'Content-Type':'application/json','X-Requested-With':'XMLHttpRequest'},
    body: JSON.stringify({status, message: message||'', eta: eta||null})});
  await load();
}
function showErr(e){ document.getElementById('error').textContent = String(e.message||e); }
load();
</script>
</body>
</html>
"""


def render_admin_page() -> str:
    """The self-contained admin dashboard served at ``GET /outage/page``.

    Same-origin (so the browser's HTTP Basic login is reused) and every
    mutation goes through ``fetch`` with an ``X-Requested-With`` header,
    which the API requires -- a cross-site form post cannot forge it.
    """
    return _ADMIN_PAGE_HTML
