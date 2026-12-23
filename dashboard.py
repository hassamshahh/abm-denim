"""Web dashboard (replaces the Google Sheets UI). Served by the same FastAPI process.

Pages (all under /dashboard, all behind a password login):
  /            overview: funnel, what needs you, bookings, agent health
  /approvals   edit + approve/reject sequences (re-linted on approve)
  /replies     classified replies with a suggested answer; mark handled
  /linkedin    due LinkedIn tasks; mark done / skip
  /pipeline    accounts by status, and an account detail page
  /report      funnel + cohorts + tuning tips
  /health      agent status, recent failures, safety switches
  /approvals   one sequence at a time (keyboard: A approve, R reject, J/K next/prev)
  /more        phone menu: pipeline, report, health, self-healing
  /backup/*    download a fresh or nightly backup (Health page)
  /healing     self-healing log: pauses (resume), open problems (resolve + note), history

Security: fails closed (locked, HTTP 503) until DASHBOARD_PASSWORD is set. Login issues a
signed, expiring, HttpOnly + SameSite=Strict cookie. Failed logins are rate limited.
State-changing requests are POST only and also require a same-origin Origin header when
the browser sends one. All dynamic text is HTML-escaped. No secrets are ever rendered.
"""
import hashlib
import hmac
import html
import json
import re
import time
from datetime import datetime, timedelta
from urllib.parse import parse_qs, quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func

import backup
import inboxes
import leadinfo
import selfheal
from agents import agent_06_approval, agent_08_replies, agent_09_report
from config import get_config
from db import (Account, AgentRun, Booking, Contact, Incident, LinkedInTask, Reply, Sequence,
                Suppression, get_session, is_sendable)
from guardrails import (MAX_EMAIL_WORDS, MAX_LI_CONNECT_CHARS, MAX_LI_DM_WORDS, MAX_SUBJECT_CHARS,
                        SEQUENCE_KEYS)

router = APIRouter(prefix="/dashboard")

COOKIE = "abm_session"
SESSION_HOURS = 12
MAX_FAILS, FAIL_WINDOW_S = 5, 300
_fails: dict[str, list[float]] = {}



# ---------- auth ----------
def _secret() -> bytes:
    return hashlib.sha256(("abm-dashboard:" + get_config().dashboard_password).encode()).digest()


def make_token(now: float | None = None) -> str:
    exp = str(int((time.time() if now is None else now) + SESSION_HOURS * 3600))
    return f"{exp}.{hmac.new(_secret(), exp.encode(), hashlib.sha256).hexdigest()}"


def valid_token(token: str | None, now: float | None = None) -> bool:
    if not token or not get_config().dashboard_password or "." not in token:
        return False
    exp, sig = token.split(".", 1)
    if not hmac.compare_digest(sig, hmac.new(_secret(), exp.encode(), hashlib.sha256).hexdigest()):
        return False
    return exp.isdigit() and int(exp) > (time.time() if now is None else now)


def _client_key(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    return xff.split(",")[-1].strip() or (request.client.host if request.client else "?")


def _rate_limited(key: str) -> bool:
    now = time.time()
    if len(_fails) > 1000:                       # keep memory bounded under a spray of IPs
        for k in [k for k, v in _fails.items() if not v or now - v[-1] >= FAIL_WINDOW_S]:
            _fails.pop(k, None)
    recent = [t for t in _fails.get(key, []) if now - t < FAIL_WINDOW_S]
    _fails[key] = recent
    return len(recent) >= MAX_FAILS


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return True            # non-browser clients; the SameSite=Strict cookie still gates browsers
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    return origin.split("://", 1)[-1] == host


def _guard(request: Request, post: bool = False):
    """None when allowed, else the response to return."""
    if not get_config().dashboard_password:
        return HTMLResponse("<h3>Dashboard locked</h3><p>Set DASHBOARD_PASSWORD to enable it.</p>",
                            status_code=503)
    if not valid_token(request.cookies.get(COOKIE)):
        return RedirectResponse("/dashboard/login", status_code=303)
    if post and not _same_origin(request):
        return HTMLResponse("bad origin", status_code=403)
    return None


async def _form(request: Request) -> dict[str, str]:
    raw = (await request.body()).decode("utf-8", "replace")
    return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}


# ---------- html helpers ----------
def esc(x) -> str:
    return html.escape("" if x is None else str(x), quote=True)


def ts(d: datetime | None) -> str:
    return d.strftime("%Y-%m-%d %H:%M") if d else ""


def ago(d: datetime | None) -> str:
    if not d:
        return ""
    s = (datetime.utcnow() - d).total_seconds()
    if s < 90:
        return "just now"
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{int(s // n)}{unit} ago"
    return "just now"


CSS = """
:root{--bg:#f4f6f9;--surface:#fff;--ink:#16202f;--muted:#5b6678;--line:#e2e6ed;--soft:#eef1f6;
--brand:#1d3461;--brand-ink:#fff;--accent:#2b63c6;--accent-soft:#e6eefb;--bar:#3b6fc9;--track:#e8ecf3;
--ok:#1b7446;--ok-bg:#e2f3e9;--warn:#8a5300;--warn-bg:#fdf0d5;--bad:#b0242c;--bad-bg:#fce3e3;
--r:12px;--shadow:0 1px 2px rgba(16,24,40,.05),0 1px 3px rgba(16,24,40,.06)}
@media (prefers-color-scheme:dark){:root{--bg:#0f141c;--surface:#171e29;--ink:#e6eaf1;--muted:#9aa5b6;
--line:#283244;--soft:#1e2734;--brand:#121a27;--accent:#7aa5f0;--accent-soft:#1d2b44;--bar:#6b98e6;--track:#253043;
--ok:#6fd29b;--ok-bg:#16301f;--warn:#f0bf6a;--warn-bg:#33270f;--bad:#f28b8f;--bad-bg:#3a1a1c;
--shadow:none}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:var(--ink);background:var(--bg)}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.top{background:var(--brand);color:var(--brand-ink);position:sticky;top:0;z-index:20}
.top .in{max-width:1120px;margin:0 auto;padding:0 16px;display:flex;align-items:center;gap:4px;height:54px}
.logo{font-weight:700;letter-spacing:.2px;margin-right:14px;color:#fff;display:flex;align-items:center;gap:8px}
.logo i{width:26px;height:26px;border-radius:7px;background:linear-gradient(135deg,#4a7fd9,#1d3461);display:inline-block;border:1px solid rgba(255,255,255,.25)}
.nav a{color:#c9d3e6;padding:8px 11px;border-radius:8px;font-size:14px;display:inline-flex;gap:6px;align-items:center}
.nav a:hover{background:rgba(255,255,255,.08);text-decoration:none;color:#fff}.nav a.on{background:rgba(255,255,255,.14);color:#fff}
.cnt{background:#e5484d;color:#fff;border-radius:9px;font-size:11px;font-weight:700;padding:0 6px;line-height:17px;min-width:17px;text-align:center}
.top form{margin-left:auto}.top .out{background:transparent;border:1px solid rgba(255,255,255,.3);color:#fff;padding:6px 12px}
main{max-width:1120px;margin:0 auto;padding:20px 16px 40px}
.head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:14px}.head h1{font-size:22px;margin:0;flex:1}
h2{font-size:15px;margin:26px 0 10px;color:var(--muted);text-transform:uppercase;letter-spacing:.5px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:var(--r);padding:16px;margin-bottom:12px;box-shadow:var(--shadow)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.tile{display:block;color:inherit}.tile:hover{text-decoration:none;border-color:var(--accent)}
.num{font-size:28px;font-weight:700;line-height:1.1}.lbl{font-weight:600;margin-top:4px}.sub{color:var(--muted);font-size:13px}
.tile.need .num{color:var(--accent)}.tile.zero .num{color:var(--muted)}
.pill{display:inline-block;padding:2px 9px;border-radius:20px;font-size:12px;font-weight:600;background:var(--soft);color:var(--muted);white-space:nowrap}
.pill.ok{background:var(--ok-bg);color:var(--ok)}.pill.warn{background:var(--warn-bg);color:var(--warn)}.pill.bad{background:var(--bad-bg);color:var(--bad)}
.pill.hot{background:#ffe7c2;color:#8a4b00}.pill.acc{background:var(--accent-soft);color:var(--accent)}
.alert{border-radius:10px;padding:11px 14px;margin-bottom:12px;border:1px solid transparent;font-size:14px}
.alert.ok{background:var(--ok-bg);color:var(--ok)}.alert.warn{background:var(--warn-bg);color:var(--warn)}.alert.bad{background:var(--bad-bg);color:var(--bad)}
.alert.info{background:var(--accent-soft);color:var(--accent)}
.tbl{overflow-x:auto;border:1px solid var(--line);border-radius:var(--r);background:var(--surface);box-shadow:var(--shadow)}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:10px 12px;border-bottom:1px solid var(--line);font-size:14px;vertical-align:top}
tr:last-child td{border-bottom:0}th{font-size:12px;text-transform:uppercase;letter-spacing:.4px;color:var(--muted);background:var(--soft);font-weight:600}
.empty{color:var(--muted);text-align:center;padding:26px 14px}
label{display:block;font-size:12px;font-weight:600;color:var(--muted);margin:0 0 4px;text-transform:uppercase;letter-spacing:.4px}
textarea,input[type=password],input[type=search]{width:100%;font:inherit;color:var(--ink);background:var(--surface);padding:10px 12px;border:1px solid var(--line);border-radius:10px;resize:vertical}
textarea:focus,input:focus{outline:2px solid var(--accent);outline-offset:0;border-color:transparent}
textarea[readonly]{background:var(--soft)}
.btn,button{font:inherit;font-weight:600;font-size:14px;min-height:40px;padding:8px 16px;border-radius:10px;border:1px solid var(--accent);
background:var(--accent);color:#fff;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;gap:6px}
.btn:hover,button:hover{filter:brightness(1.07);text-decoration:none}
.btn.alt,button.alt{background:var(--surface);color:var(--ink);border-color:var(--line)}
.btn.bad,button.bad{background:var(--surface);color:var(--bad);border-color:var(--bad)}
button.danger{background:var(--bad);border-color:var(--bad)}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.grow{flex:1}.right{margin-left:auto}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:14px}.chips a{padding:6px 12px;border-radius:20px;background:var(--surface);border:1px solid var(--line);color:var(--ink);font-size:13px}
.chips a.on{background:var(--accent);border-color:var(--accent);color:#fff}.chips a:hover{text-decoration:none;border-color:var(--accent)}
.quote{background:var(--soft);border-left:3px solid var(--line);padding:10px 12px;border-radius:8px;white-space:pre-wrap;font-size:14px}
.box{background:var(--soft);border-radius:10px;padding:12px;white-space:pre-wrap;font-size:14px}
details summary{cursor:pointer;color:var(--accent);font-size:14px;margin:6px 0}
.muted{color:var(--muted)}
/* approvals focus view */
.seg{display:inline-flex;background:var(--soft);border-radius:10px;padding:3px;gap:2px;margin-bottom:14px}
.seg a{padding:7px 14px;border-radius:8px;color:var(--muted);font-weight:600;font-size:14px}.seg a.on{background:var(--surface);color:var(--ink);box-shadow:var(--shadow)}
.seg a:hover{text-decoration:none}
.prog{height:4px;background:var(--track);border-radius:3px;overflow:hidden;margin:6px 0 14px}.prog b{display:block;height:100%;background:var(--accent)}
.ctx{display:grid;grid-template-columns:1fr auto;gap:6px 16px}
.msg{margin-bottom:12px}.msg .mh{display:flex;justify-content:space-between;align-items:baseline;gap:8px;margin-bottom:6px}
.msg .day{font-size:12px;color:var(--muted)}.cnter{font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums}.cnter.over{color:var(--bad);font-weight:700}
.msg textarea{min-height:44px;line-height:1.55}
.actions{position:sticky;bottom:0;z-index:15;background:color-mix(in srgb,var(--bg) 88%,transparent);backdrop-filter:blur(6px);
padding:10px 0;display:flex;gap:8px;align-items:center;border-top:1px solid var(--line);margin-top:6px}
.actions .grow{flex:1}.keys{font-size:12px;color:var(--muted)}kbd{border:1px solid var(--line);border-bottom-width:2px;border-radius:4px;padding:0 5px;font-size:11px;background:var(--surface)}
/* funnel */
.fun{display:flex;flex-direction:column;gap:9px}.fr{display:grid;grid-template-columns:minmax(120px,170px) 1fr auto;gap:12px;align-items:center}
.fun .bar{height:22px;background:var(--track);border-radius:4px;position:relative}
.fun .bar b{position:absolute;left:0;top:0;bottom:0;background:var(--bar);border-radius:0 4px 4px 0;min-width:2px}
.fun .v{font-variant-numeric:tabular-nums;font-weight:600;font-size:14px;text-align:right;min-width:72px}.fun .v span{color:var(--muted);font-weight:400;font-size:12px}
.fr:hover .bar{outline:2px solid var(--accent);outline-offset:1px}
.tabs{display:none}
/* daily columns (one series) */
.cols{display:flex;align-items:flex-end;gap:2px;height:130px;padding-top:6px}
.cols b{flex:1;background:var(--bar);border-radius:3px 3px 0 0;min-height:1px;min-width:2px}
.cols b:hover{background:var(--accent)}
.axis{display:flex;justify-content:space-between;color:var(--muted);font-size:12px;margin-top:6px}
.dom{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin:20px 0 10px}.dom h3{margin:0 8px 0 0;font-size:16px}
.lg{width:22px;height:22px;border-radius:5px;object-fit:contain;background:var(--soft);vertical-align:middle;margin-right:7px}
.lg.big{width:48px;height:48px;border-radius:10px;margin:0 12px 0 0}.lg.round{border-radius:50%}
.brand{display:inline-flex;align-items:center}.links{margin-top:6px;font-size:14px;line-height:1.9}
.facts{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:10px 16px;margin-top:12px}
.facts .k{font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.4px;font-weight:600}
.bd{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px 20px;margin-top:8px}.bd .chips{margin:4px 0 0}
.filters{margin-bottom:12px;flex-wrap:wrap}.filters select,.filters input[type=number]{font:inherit;padding:9px 10px;border:1px solid var(--line);border-radius:10px;background:var(--surface);color:var(--ink)}
.filters input[type=number]{width:110px}.pager{justify-content:flex-end;margin-top:12px;gap:8px}
pre.raw{background:var(--soft);padding:10px;border-radius:8px;font-size:12px;overflow:auto;max-height:420px;white-space:pre-wrap;word-break:break-word}
button.sm{min-height:28px;padding:2px 10px;font-size:12px}
.steps{margin:8px 0 6px 18px;padding:0}.steps li{margin-bottom:6px}
.live{font-size:12px;color:var(--muted)}.live i{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--ok);margin-right:5px}
.login{max-width:380px;margin:9vh auto 0}
@media (max-width:760px){
 body{font-size:16px}.top .in{height:50px}.nav,.top form{display:none}
 main{padding:14px 12px calc(84px + env(safe-area-inset-bottom))}.head h1{font-size:20px}
 .tabs{display:flex;position:fixed;left:0;right:0;bottom:0;z-index:30;background:var(--surface);border-top:1px solid var(--line);
  padding:4px 4px calc(4px + env(safe-area-inset-bottom))}
 .tabs a{flex:1;display:flex;flex-direction:column;align-items:center;gap:2px;padding:6px 2px;color:var(--muted);font-size:11px;font-weight:600;position:relative;min-height:48px}
 .tabs a.on{color:var(--accent)}.tabs a:hover{text-decoration:none}.tabs svg{width:22px;height:22px}
 .tabs .cnt{position:absolute;top:2px;left:calc(50% + 6px)}
 .grid{grid-template-columns:1fr 1fr;gap:10px}.num{font-size:24px}.card{padding:14px}
 .tbl{border:0;background:transparent;box-shadow:none}.tbl table,.tbl tbody,.tbl tr,.tbl td{display:block;width:100%}
 .tbl tr:first-child{display:none}.tbl tr{background:var(--surface);border:1px solid var(--line);border-radius:var(--r);margin-bottom:10px;padding:6px 0}
 .tbl td{border:0;padding:5px 14px;display:flex;gap:12px;justify-content:space-between;text-align:right}
 .tbl td::before{content:attr(data-label);color:var(--muted);font-size:12px;font-weight:600;text-transform:uppercase;text-align:left;flex-shrink:0;padding-top:2px}
 .tbl td:empty,.tbl td:has(>div:empty){display:none}.empty{display:block!important;text-align:center!important}.empty::before{content:none!important}
 .actions{position:fixed;left:0;right:0;bottom:calc(60px + env(safe-area-inset-bottom));padding:10px 12px;margin:0}
 .actions button,.actions .btn{flex:1;min-height:46px}.keys{display:none}.approve-pad{height:70px}
 .fr{grid-template-columns:1fr auto;gap:3px 10px}.fr .bar{grid-column:1/-1;grid-row:2;height:14px}
 .ctx{grid-template-columns:1fr}
 .filters input[type=search]{flex-basis:100%}.filters select,.filters input[type=number]{flex:1}
 .tbl td>div{min-width:0;overflow-wrap:anywhere}
}
"""

JS = """
(function(){
 function words(t){t=t.trim();return t?t.split(/\\s+/).length:0}
 function count(el){var c=document.getElementById(el.dataset.counter);if(!c)return;
  var lim=+el.dataset.limit,n=el.dataset.unit==='chars'?el.value.length:words(el.value);
  c.textContent=n+' / '+lim+' '+el.dataset.unit;c.classList.toggle('over',n>lim)}
 function grow(el){el.style.height='auto';el.style.height=(el.scrollHeight+2)+'px'}
 document.querySelectorAll('textarea[data-grow]').forEach(function(el){grow(el);el.addEventListener('input',function(){grow(el)})});
 document.querySelectorAll('textarea[data-limit]').forEach(function(el){count(el);el.addEventListener('input',function(){count(el)})});
 document.querySelectorAll('[data-copy]').forEach(function(b){b.addEventListener('click',function(e){e.preventDefault();
  var src=document.getElementById(b.dataset.copy);var t=src.value!==undefined?src.value:src.textContent;
  (navigator.clipboard?navigator.clipboard.writeText(t):Promise.reject()).then(function(){b.textContent='Copied'},function(){
   if(src.select){src.select();document.execCommand('copy');b.textContent='Copied'}});
  setTimeout(function(){b.textContent='Copy'},1600)})});
 document.querySelectorAll('[data-confirm]').forEach(function(b){b.addEventListener('click',function(e){if(!confirm(b.dataset.confirm))e.preventDefault()})});
 var lv=document.querySelector('[data-live]');
 if(lv){var sec=+lv.dataset.live||60;setInterval(function(){if(document.visibilityState==='visible')location.reload()},sec*1000)}
 var f=document.getElementById('review');
 if(f){document.addEventListener('keydown',function(e){
  var tag=(e.target.tagName||'').toLowerCase();if(tag==='textarea'||tag==='input'||e.metaKey||e.ctrlKey||e.altKey)return;
  var k=e.key.toLowerCase(),go=function(id){var a=document.getElementById(id);if(a)location.href=a.href};
  if(k==='a'){e.preventDefault();document.getElementById('btn-approve').click()}
  else if(k==='r'){e.preventDefault();document.getElementById('btn-reject').click()}
  else if(k==='j'||e.key==='ArrowRight'){go('nav-next')}else if(k==='k'||e.key==='ArrowLeft'){go('nav-prev')}
  else if(k==='e'){e.preventDefault();var t=f.querySelector('textarea');if(t)t.focus()}})}
})();
"""

ICONS = {
    "": '<path d="M3 11l9-7 9 7v9a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z"/>',
    "approvals": '<path d="M9 12l2 2 4-4"/><rect x="4" y="3" width="16" height="18" rx="2"/>',
    "replies": '<path d="M4 5h16v11H8l-4 4z"/>',
    "linkedin": '<rect x="3" y="3" width="18" height="18" rx="3"/><path d="M8 10v7M8 7v.01M12 17v-4a2 2 0 0 1 4 0v4M12 10v7"/>',
    "more": '<circle cx="5" cy="12" r="1.5"/><circle cx="12" cy="12" r="1.5"/><circle cx="19" cy="12" r="1.5"/>',
}
NAV = [("", "Overview"), ("approvals", "Approvals"), ("replies", "Replies"), ("linkedin", "LinkedIn"),
       ("inboxes", "Inboxes"), ("pipeline", "Leads"), ("report", "Report"), ("health", "Health"), ("healing", "Self-healing")]
TABS = [("", "Home"), ("approvals", "Approve"), ("replies", "Replies"), ("linkedin", "LinkedIn"), ("more", "More")]
MORE = {"inboxes", "pipeline", "report", "health", "healing", "account", "more"}


def _counts() -> dict[str, int]:
    """Badge numbers for the nav. Never breaks a page."""
    try:
        now = datetime.utcnow()
        with get_session() as s:
            return {
                "approvals": s.query(Sequence).filter(Sequence.state.in_(["pending", "lint_failed"])).count(),
                "replies": s.query(Reply).filter(Reply.kind == "reply",
                                                 Reply.state.in_(["processed", "needs_human"])).count(),
                "linkedin": s.query(LinkedInTask).filter(LinkedInTask.status == "pending",
                                                         LinkedInTask.due_date <= now).count(),
                "healing": s.query(Incident).filter(Incident.status == "open").count(),
            }
    except Exception:
        return {}


def _badge(n: int | None) -> str:
    return f'<span class=cnt>{n if n < 100 else "99+"}</span>' if n else ""


def _tone(msg: str) -> str:
    m = msg.lower()
    if m.startswith("blocked") or any(w in m for w in ("wrong", "not found", "unknown", "too many", "failed")):
        return "bad"
    return "ok"


def page(title: str, body: str, active: str = "", msg: str | None = None, actions: str = "",
         bare: bool = False) -> HTMLResponse:
    counts = {} if bare else _counts()
    nav = "".join(f'<a href="/dashboard/{p}" class="{"on" if p == active else ""}">{n}{_badge(counts.get(p))}</a>'
                  for p, n in NAV)
    more_n = counts.get("healing", 0)
    tabs = "".join(
        f'<a href="/dashboard/{p}" class="{"on" if (p == active or (p == "more" and active in MORE)) else ""}">'
        f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
        f'stroke-linejoin="round" aria-hidden="true">{ICONS[p]}</svg>{n}'
        f'{_badge(more_n if p == "more" else counts.get(p))}</a>' for p, n in TABS)
    flash = f'<div class="alert {_tone(msg)}" role=status>{esc(msg)}</div>' if msg else ""
    top = ('<div class=top><div class=in><a class=logo href="/dashboard/"><i></i>ABM Denim</a>'
           + ("" if bare else f'<nav class=nav>{nav}</nav><form method=post action=/dashboard/logout>'
                               '<button class=out>Log out</button></form>') + "</div></div>")
    out = ("<!doctype html><html lang=en><head><meta charset=utf-8>"
           "<meta name=viewport content='width=device-width,initial-scale=1,viewport-fit=cover'>"
           "<meta name=theme-color content='#1d3461'><meta name=robots content=noindex>"
           f"<title>{esc(title)} | ABM Denim</title><style>{CSS}</style></head><body>{top}<main>"
           f'<div class=head><h1>{esc(title)}</h1>{actions}</div>{flash}{body}</main>'
           + ("" if bare else f'<nav class=tabs aria-label="Main">{tabs}</nav>')
           + f"<script>{JS}</script></body></html>")
    return HTMLResponse(out, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                      "Referrer-Policy": "same-origin", "X-Content-Type-Options": "nosniff"})


def back(path: str, msg: str) -> RedirectResponse:
    sep = "&" if "?" in path else "?"
    return RedirectResponse(f"/dashboard/{path}{sep}msg={quote(msg)}", status_code=303)


def stat(label: str, value, sub: str = "", href: str | None = None, need: bool = False) -> str:
    cls = "card tile" + (" need" if need and value else "") + (" zero" if not value else "")
    inner = f'<div class=num>{esc(value)}</div><div class=lbl>{esc(label)}</div><div class=sub>{esc(sub)}</div>'
    return f'<a class="{cls}" href="{href}">{inner}</a>' if href else f'<div class="{cls}">{inner}</div>'


def pill(text, tone: str = "") -> str:
    return f'<span class="pill {tone}">{esc(text)}</span>'


def table(headers: list[str], rows: list[list[str]], empty: str = "Nothing here.") -> str:
    """Cells must already be escaped / safe HTML. On phones each row becomes a card."""
    if not rows:
        return f'<div class="card empty">{esc(empty)}</div>'
    th = "".join(f"<th>{esc(h)}</th>" for h in headers)
    tr = "".join("<tr>" + "".join(f'<td data-label="{esc(headers[i] if i < len(headers) else "")}"><div>{c}</div></td>'
                                  for i, c in enumerate(r)) + "</tr>" for r in rows)
    return f'<div class=tbl><table><tr>{th}</tr>{tr}</table></div>'


def safe_link(url: str | None, text: str = "open") -> str:
    if url and url.lower().startswith(("https://", "http://")):
        return f'<a href="{esc(url)}" target=_blank rel="noopener noreferrer">{esc(text)}</a>'
    return esc(url or "")


# ---------- login / logout ----------
@router.get("/login")
def login_form(request: Request, msg: str | None = None):
    if not get_config().dashboard_password:
        return _guard(request)
    body = ('<form method=post action=/dashboard/login class="card login">'
            '<p class=muted style="margin-top:0">Outbound control room. Sign in to continue.</p>'
            '<label for=pw>Password</label><input id=pw type=password name=password autofocus required '
            'autocomplete=current-password><p><button style="width:100%">Log in</button></p></form>')
    return page("Log in", body, msg=msg, bare=True)


@router.post("/login")
async def login(request: Request):
    if not get_config().dashboard_password:
        return _guard(request)
    if not _same_origin(request):
        return HTMLResponse("bad origin", status_code=403)
    key = _client_key(request)
    if _rate_limited(key):
        return HTMLResponse("Too many attempts. Try again in a few minutes.", status_code=429)
    pw = (await _form(request)).get("password", "")
    if not hmac.compare_digest(pw.encode(), get_config().dashboard_password.encode()):
        _fails.setdefault(key, []).append(time.time())
        return back("login", "Wrong password.")
    _fails.pop(key, None)
    resp = RedirectResponse("/dashboard/", status_code=303)
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    resp.set_cookie(COOKIE, make_token(), max_age=SESSION_HOURS * 3600, httponly=True,
                    samesite="strict", secure=secure, path="/dashboard")
    return resp


@router.post("/logout")
def logout():
    resp = RedirectResponse("/dashboard/login", status_code=303)
    resp.delete_cookie(COOKIE, path="/dashboard")
    return resp


# ---------- overview ----------
def funnel(steps: list[tuple[str, int]], base_label: str = "") -> str:
    """Single-series horizontal bars (one hue), values as text, native hover title."""
    top = max([v for _, v in steps] + [1])
    first = steps[0][1] if steps else 0
    rows = "".join(
        f'<div class=fr title="{esc(label)}: {v}{(" (" + f"{100 * v / first:.0f}%" + " of " + steps[0][0].lower() + ")") if first and v != first else ""}">'
        f'<div class=fl>{esc(label)}</div><div class=bar><b style="width:{100 * v / top:.1f}%"></b></div>'
        f'<div class=v>{v}{(" <span>" + f"{100 * v / first:.0f}%" + "</span>") if first and v != first else ""}</div></div>'
        for label, v in steps)
    return f'<div class="card fun" role=img aria-label="Funnel {esc(base_label)}">{rows}</div>'


def range_chips(path: str, cur: str, extra: str = "") -> str:
    """3 days / 7 days / Month / Quarter / Year, shared by every page that shows numbers."""
    return "<div class=chips>" + "".join(
        f'<a href="/dashboard/{path}?range={k}{extra}" class="{"on" if k == cur else ""}">{esc(lbl)}</a>'
        for k, (_, lbl) in inboxes.RANGES.items()) + "</div>"


def _window(r: str) -> tuple[str, int, str, datetime, datetime]:
    """(key, days, label, since, until) for a range key; unknown keys fall back to 7 days."""
    r = inboxes.range_key(r)
    days, label = inboxes.RANGES[r]
    now = datetime.utcnow()
    nice = {"3d": "last 3 days", "7d": "last 7 days", "30d": "last 30 days", "90d": "last 90 days",
            "1y": "last 12 months"}[r]
    return r, days, nice, now - timedelta(days=days), now


def columns(points: list[tuple[str, int]], what: str) -> str:
    """Single-series daily columns; weekly buckets past 60 days. Hover shows the value."""
    if not points:
        return '<div class="card empty">No data in this range yet.</div>'
    weekly = len(points) > 60
    if weekly:
        wk: list[tuple[str, int]] = []
        for i in range(0, len(points), 7):
            chunk = points[i:i + 7]
            wk.append((f"week of {chunk[0][0]}", sum(v for _, v in chunk)))
        points = wk
    top = max([v for _, v in points] + [1])
    bars = "".join(f'<b style="height:{max(100 * v / top, 0.8):.1f}%" title="{esc(d)}: {v} {esc(what)}"></b>'
                   for d, v in points)
    first, last = points[0][0].replace("week of ", ""), points[-1][0].replace("week of ", "")
    return (f'<div class=card><div class=lbl>{esc(what[:1].upper() + what[1:])} per {"week" if weekly else "day"}</div>'
            f'<div class=cols role=img aria-label="{esc(what)} per day">{bars}</div>'
            f'<div class=axis><span>{esc(first)}</span><span>peak {top}</span><span>{esc(last)}</span></div></div>')


def _sending_tiles(snap: dict) -> list[str]:
    ib = snap["inboxes"]
    active = sum(1 for i in ib if i["status"] == 1 and i["warmup_status"] == 1)
    hs = [i["health"] for i in ib if isinstance(i["health"], (int, float))]
    w = [v for _, v in snap["warmup_days"]]
    sent = sum(x["sent"] for x in w)
    inbox = sum(x["landed_inbox"] for x in w)
    t = snap["totals"]
    return [stat("Inboxes healthy", f"{active}/{len(ib)}", f"{len(snap['domains'])} domains", "/dashboard/inboxes"),
            stat("Warmup health", f"{round(sum(hs) / len(hs)) if hs else '-'}%", "average score", "/dashboard/inboxes"),
            stat("Inbox placement", f"{round(100 * inbox / sent) if sent else '-'}%", f"{sent} warmup emails",
                 "/dashboard/inboxes"),
            stat("Campaign emails sent", t.get("emails_sent_count", 0),
                 f"{t.get('reply_count_unique', 0)} replies · {t.get('bounced_count', 0)} bounces", "/dashboard/inboxes")]


@router.get("/")
def overview(request: Request, msg: str | None = None, range: str = inboxes.DEFAULT_RANGE):
    if (g := _guard(request)):
        return g
    rk, _, nice, since, now = _window(range)
    m = agent_09_report.compute_metrics(since, now)
    stale = agent_09_report.stale_agents()
    pauses = selfheal.all_pauses()
    with get_session() as s:
        by_status = dict(s.query(Account.status, func.count()).group_by(Account.status).all())
        pending = s.query(Sequence).filter_by(state="pending").count()
        approved = s.query(Sequence).filter_by(state="approved").count()
        lint_failed = s.query(Sequence).filter_by(state="lint_failed").count()
        open_replies = s.query(Reply).filter(Reply.kind == "reply",
                                             Reply.state.in_(["processed", "needs_human"])).count()
        hot = s.query(Reply).filter(Reply.kind == "reply", Reply.category.in_(agent_08_replies.HOT),
                                    Reply.state.in_(["processed", "needs_human"])).count()
        li_due = s.query(LinkedInTask).filter(LinkedInTask.status == "pending",
                                              LinkedInTask.due_date <= now).count()
        n_open = s.query(Incident).filter(Incident.status == "open").count()
        cutoff = now - timedelta(days=get_config().verify_max_age_days)
        sendable = sum(1 for c in s.query(Contact).filter(Contact.verified_at >= cutoff) if is_sendable(c))
        books = (s.query(Booking).filter_by(status="booked").order_by(Booking.created_at.desc()).limit(6).all())
        book_rows = [[esc(b.attendee_name or ""), esc(b.attendee_email or ""), ts(b.start_time), ago(b.created_at)]
                     for b in books]
    warn = ""
    if pauses:
        warn += ('<div class="alert bad"><b>Paused:</b> ' + esc("; ".join(f"{k}: {v}" for k, v in pauses.items()))
                 + ' · <a href="/dashboard/healing">Self-healing</a></div>')
    if n_open:
        warn += f'<div class="alert warn">{n_open} problem(s) need you · <a href="/dashboard/healing">Open Self-healing</a></div>'
    if stale:
        warn += '<div class="alert warn">Stale agents: ' + esc(", ".join(stale)) + ' · <a href="/dashboard/health">Health</a></div>'
    if m["bounce_rate_all_time"] > 2:
        warn += f'<div class="alert bad">Bounce rate {esc(m["bounce_rate_all_time"])}% is above 2%.</div>'
    if not get_config().email_auto_send:
        warn += '<div class="alert info">Sending is off (dry run). Nothing goes to Instantly until EMAIL_AUTO_SEND=true.</div>'
    todo = [stat("To approve", pending, f"{approved} approved, waiting to launch", "/dashboard/approvals", True),
            stat("Replies", open_replies, f"{hot} hot" if hot else "none hot", "/dashboard/replies", True),
            stat("LinkedIn due", li_due, "send by hand", "/dashboard/linkedin", True),
            stat("Write by hand", lint_failed, "failed the copy rules", "/dashboard/approvals?view=hand", True)]
    week = [stat("Verified contacts ready", sendable), stat("Launched", m["launched"]),
            stat("Replies", m["replies"], f"{m['reply_rate']}% of launched"),
            stat("Booked calls", m["bookings"], f"{m['booking_rate']}% of launched")]
    order = ["new", "analysed", "qualified", "enriched", "rejected"]
    chips = "".join(f'<a href="/dashboard/pipeline?status={quote(k)}">{esc(k)} <b>{by_status.get(k, 0)}</b></a>'
                    for k in order + sorted(set(by_status) - set(order)))
    sending = ""
    if get_config().instantly_api_key:
        try:
            snap = inboxes.snapshot(rk)
            sending = (f"<h2>Sending ({esc(nice)})</h2><div class=grid>" + "".join(_sending_tiles(snap)) + "</div>")
            bad = inboxes.problems(snap["inboxes"])
            if bad:
                warn += ('<div class="alert bad">Inbox problem: ' + esc("; ".join(f"{e}: {w}" for e, w in bad))
                         + ' · <a href="/dashboard/inboxes">Inboxes</a></div>')
        except Exception as e:
            sending = f'<h2>Sending</h2><div class="card muted">Instantly is not answering right now ({esc(str(e)[:120])}).</div>'
    body = (warn + '<h2>Needs you</h2><div class="grid">' + "".join(todo) + "</div>"
            + range_chips("", rk) + sending
            + f'<h2>Pipeline activity ({esc(nice)})</h2><div class="grid">' + "".join(week) + "</div>"
            + f"<h2>Funnel ({esc(nice)})</h2>" + funnel([("Accounts sourced", m["accounts_sourced"]),
                                                  ("Contacts found", m["contacts_found"]),
                                                  ("Sequences drafted", m["sequences_drafted"]),
                                                  ("Launched", m["launched"]), ("Replies", m["replies"]),
                                                  ("Positive", m["positive"]), ("Booked calls", m["bookings"])], nice)
            + f'<h2>Pipeline</h2><div class=chips>{chips}</div>'
            + "<h2>Latest bookings</h2>" + table(["Name", "Email", "Call (UTC)", "Booked"], book_rows,
                                                 "No calls booked yet."))
    return page("Overview", body, "", msg)


@router.get("/more")
def more(request: Request):
    if (g := _guard(request)):
        return g
    n = _counts().get("healing", 0)
    links = [("inboxes", "Inboxes", "Domains, warmup and live sending"), ("pipeline", "Leads", "Every brand and person, any view"), ("report", "Report", "Funnel, cohorts, tuning tips"),
             ("health", "Health", "Agents, switches, backups"),
             ("healing", "Self-healing", f"{n} need you" if n else "Pauses and the problem log")]
    body = "".join(f'<a class="card tile row" href="/dashboard/{p}"><div class=grow><div class=lbl>{esc(t)}</div>'
                   f'<div class=sub>{esc(d)}</div></div><span class=muted>›</span></a>' for p, t, d in links)
    body += ('<form method=post action=/dashboard/logout><button class="alt" style="width:100%;margin-top:8px">'
             'Log out</button></form>')
    return page("More", body, "more")


# ---------- approvals (one at a time) ----------
FIELDS = [  # key, label, when, rows, unit, limit
    ("subject_1", "Subject", "Email 1 · day 1", 1, "chars", MAX_SUBJECT_CHARS),
    ("body_1", "Email 1", "day 1", 8, "words", MAX_EMAIL_WORDS),
    ("body_2", "Email 2", "day 4 · same thread", 6, "words", MAX_EMAIL_WORDS),
    ("body_3", "Email 3", "day 9 · same thread", 5, "words", MAX_EMAIL_WORDS),
    ("body_4", "Email 4", "day 16 · breakup", 4, "words", MAX_EMAIL_WORDS),
    ("li_connect", "LinkedIn connect note", "day 2 · you send it", 3, "chars", MAX_LI_CONNECT_CHARS),
    ("li_dm", "LinkedIn message", "day 8 · you send it", 4, "words", MAX_LI_DM_WORDS),
]
assert {f[0] for f in FIELDS} == set(SEQUENCE_KEYS)
VIEWS = {"review": ("pending", "To review"), "hand": ("lint_failed", "Write by hand")}


def _queue(s, state: str) -> list[int]:
    return [i for (i,) in s.query(Sequence.id).filter(Sequence.state == state)
            .order_by(Sequence.created_at, Sequence.id).limit(500)]


@router.get("/approvals")
def approvals(request: Request, id: int | None = None, view: str = "review", msg: str | None = None):
    if (g := _guard(request)):
        return g
    with get_session() as s:
        if id is not None:                                   # deep link: pick the view the item is in
            q0 = s.get(Sequence, id)
            if q0 is not None:
                view = "hand" if q0.state == "lint_failed" else "review"
        view = view if view in VIEWS else "review"
        ids = {v: _queue(s, st) for v, (st, _) in VIEWS.items()}
        queue = ids[view]
        seg = "".join(f'<a href="/dashboard/approvals?view={v}" class="{"on" if v == view else ""}">{lbl} '
                      f'<b>{len(ids[v])}</b></a>' for v, (_, lbl) in VIEWS.items())
        seg = f'<div class=seg>{seg}</div>'
        if not queue:
            empty = ("All caught up. New drafts arrive every hour." if view == "review"
                     else "Nothing to write by hand.")
            return page("Approvals", seg + f'<div class="card empty">{empty}</div>', "approvals", msg)
        cur = id if id in queue else queue[0]
        i = queue.index(cur)
        prev_id, next_id = (queue[i - 1] if i else None), (queue[i + 1] if i + 1 < len(queue) else None)
        q = s.get(Sequence, cur)
        c = s.get(Contact, q.contact_id)
        a = s.get(Account, c.account_id)
        sigs = [x for x in (a.burned_signals or []) if isinstance(x, dict)][:2]
        why = "".join(f'<div class=sub>• {esc(x.get("type", "").replace("_", " "))}: “{esc(x.get("evidence"))}”</div>'
                      for x in sigs) or '<div class=sub>No pain signal found; default "order ten" angle.</div>'
        vtone = "ok" if c.verify_status == "valid" else "warn"
        ctx = (f'<div class="card ctx"><div><div class=row style="gap:6px"><b style="font-size:17px">'
               f'{esc(a.name or a.domain)}</b>{pill("score " + str(a.score if a.score is not None else "-"), "acc")}'
               f'{pill(q.angle or "default")}{pill(c.persona or "contact")}</div>'
               f'<div style="margin-top:6px">{esc(c.name)} · {esc(c.title)}</div>'
               f'<div class=sub>{esc(c.email)} {pill(c.verify_status or "unverified", vtone)} · '
               f'{safe_link("https://" + a.domain, a.domain)}</div>{why}'
               + (f'<details><summary>What their site says</summary><div class=sub>{esc((a.site_summary or "")[:900])}'
                  f'</div></details>' if a.site_summary else "")
               + '</div></div>')
        issues = (f'<div class="alert warn"><b>Copy-rule issues:</b> {esc("; ".join(q.lint_issues or [])[:700])}</div>'
                  if q.state == "lint_failed" else "")
        fields = ""
        for k, lbl, when, rows, unit, lim in FIELDS:
            val = (q.steps or {}).get(k, "")
            fields += (f'<div class="card msg"><div class=mh><label for="f-{k}">{esc(lbl)} '
                       f'<span class=day>{esc(when)}</span></label><span class=cnter id="c-{k}"></span></div>'
                       f'<textarea id="f-{k}" name="{k}" rows={rows} data-grow data-limit={lim} data-unit={unit} '
                       f'data-counter="c-{k}">{esc(val)}</textarea></div>')
        nav = (f'<a id=nav-prev class="btn alt" href="/dashboard/approvals?id={prev_id}" aria-label="Previous">‹</a>'
               if prev_id else '<span class="btn alt" style="opacity:.4">‹</span>')
        nav += (f'<a id=nav-next class="btn alt" href="/dashboard/approvals?id={next_id}" aria-label="Skip to next">›</a>'
                if next_id else '<span class="btn alt" style="opacity:.4">›</span>')
        prog = f'<div class=prog><b style="width:{100 * (i + 1) / len(queue):.1f}%"></b></div>'
        others = "".join(
            f'<a href="/dashboard/approvals?id={j}" class="{"on" if j == cur else ""}">{esc(lab)}</a>'
            for j, lab in _queue_labels(s, queue[:60]))
        body = (seg + f'<div class=row><b>{i + 1} of {len(queue)}</b><span class=grow></span>{nav}</div>{prog}'
                + ctx + issues
                + f'<form id=review method=post action="/dashboard/approvals/{q.id}">'
                + f'<input type=hidden name=next value="{next_id or ""}">' + fields
                + '<div class=approve-pad></div><div class=actions>'
                  '<button id=btn-reject class=bad name=decision value=reject data-confirm="Reject this sequence?">Reject</button>'
                  '<button class=alt name=decision value=save>Save</button>'
                  '<span class="keys grow"><kbd>A</kbd> approve · <kbd>R</kbd> reject · <kbd>J</kbd>/<kbd>K</kbd> next/prev · '
                  '<kbd>E</kbd> edit</span>'
                  '<button id=btn-approve name=decision value=approve>Approve</button></div></form>'
                + f'<details><summary>Whole queue ({len(queue)})</summary><div class=chips>{others}</div></details>')
    return page("Approvals", body, "approvals", msg)


def _queue_labels(s, ids: list[int]) -> list[tuple[int, str]]:
    if not ids:
        return []
    rows = (s.query(Sequence.id, Account.name, Account.domain, Contact.name)
            .join(Contact, Contact.id == Sequence.contact_id).join(Account, Account.id == Contact.account_id)
            .filter(Sequence.id.in_(ids)).all())
    lab = {sid: f"{an or ad} · {(cn or '').split(' ')[0]}" for sid, an, ad, cn in rows}
    return [(i, lab.get(i, str(i))) for i in ids]


@router.post("/approvals/{seq_id}")
async def approve(request: Request, seq_id: int):
    if (g := _guard(request, post=True)):
        return g
    form = await _form(request)
    steps = {k: form.get(k, "").strip() for k in SEQUENCE_KEYS}
    decision = form.get("decision", "")
    nxt = form.get("next", "")
    nxt_q = f"approvals?id={nxt}" if nxt.isdigit() else "approvals"
    if decision == "save":
        with get_session() as s:
            q = s.get(Sequence, seq_id)
            if q is None or q.state not in ("pending", "lint_failed"):
                return back("approvals", "Sequence not found or already decided.")
            q.steps = steps
        return back(f"approvals?id={seq_id}", "Draft saved.")
    status = agent_06_approval.apply_decision(seq_id, decision, steps)
    if status.startswith("blocked") and "already" not in status and "not found" not in status:
        with get_session() as s:                       # keep the edits so nothing typed is lost
            q = s.get(Sequence, seq_id)
            if q is not None and q.state in ("pending", "lint_failed"):
                q.steps = steps
        return back(f"approvals?id={seq_id}", status)
    return back(nxt_q, status)


# ---------- replies ----------
@router.get("/replies")
def replies(request: Request, msg: str | None = None, only: str = ""):
    if (g := _guard(request)):
        return g
    cards = []
    with get_session() as s:
        q = s.query(Reply).filter(Reply.kind == "reply", Reply.state.in_(["processed", "needs_human"]))
        total = q.count()
        if only == "hot":
            q = q.filter(Reply.category.in_(agent_08_replies.HOT))
        for r in q.order_by(Reply.received_at.desc()).limit(50).all():
            c = s.get(Contact, r.contact_id) if r.contact_id else None
            a = s.get(Account, c.account_id) if c else None
            tone = "hot" if r.category in agent_08_replies.HOT else ("bad" if r.state == "needs_human" else "")
            draft = (f'<div class=mh style="display:flex;justify-content:space-between;align-items:center;margin-top:12px">'
                     f'<label>Suggested reply</label><button class=alt data-copy="d-{r.id}" type=button>Copy</button></div>'
                     f'<textarea id="d-{r.id}" rows=5 readonly data-grow>{esc(r.suggested_reply)}</textarea>'
                     if r.suggested_reply else "")
            long = len(r.text or "") > 500
            their = (f'<details><summary>Their message</summary><div class=quote>{esc(r.text)}</div></details>' if long
                     else f'<label style="margin-top:10px">Their message</label><div class=quote>{esc(r.text)}</div>')
            cards.append(
                f'<div class=card><div class=row><b>{esc((a.name or a.domain) if a else r.email)}</b>'
                f'{pill((r.category or "new").replace("_", " "), tone)}<span class="sub right">{ago(r.received_at)}</span></div>'
                f'<div class=sub>{esc(c.name if c else "")} {esc(c.title if c else "")} · {esc(r.email)}</div>'
                f'<p style="margin:10px 0 0">{esc(r.summary)}</p>{their}{draft}'
                + (f'<div class=sub style="margin-top:6px">{esc(r.draft_note)}</div>' if r.draft_note else "")
                + f'<form method=post action="/dashboard/replies/{r.id}/handled" style="margin-top:12px">'
                  f'<button class=alt>Mark handled</button></form></div>')
    chips = (f'<div class=chips><a href="/dashboard/replies" class="{"" if only else "on"}">All {total}</a>'
             f'<a href="/dashboard/replies?only=hot" class="{"on" if only == "hot" else ""}">Hot</a></div>')
    body = (chips + '<p class=muted>Drafts are never sent for you. Copy, edit, and send from Instantly.</p>'
            + ("".join(cards) or '<div class="card empty">No replies waiting.</div>'))
    return page("Replies", body, "replies", msg)


@router.post("/replies/{reply_id}/handled")
async def reply_handled(request: Request, reply_id: int):
    if (g := _guard(request, post=True)):
        return g
    with get_session() as s:
        r = s.get(Reply, reply_id)
        if r is None:
            return back("replies", "Reply not found.")
        r.state = "handled"
    return back("replies", "Marked handled.")


# ---------- linkedin ----------
@router.get("/linkedin")
def linkedin(request: Request, msg: str | None = None):
    if (g := _guard(request)):
        return g
    cards = []
    with get_session() as s:
        due = (s.query(LinkedInTask).filter(LinkedInTask.status == "pending",
                                            LinkedInTask.due_date <= datetime.utcnow())
               .order_by(LinkedInTask.due_date).limit(40).all())
        for t in due:
            c = s.get(Contact, t.contact_id)
            a = s.get(Account, c.account_id)
            prof = (f'<a class="btn alt" href="{esc(c.linkedin_url)}" target=_blank rel="noopener noreferrer">Open profile</a>'
                    if c.linkedin_url and c.linkedin_url.lower().startswith("https://") else "")
            cards.append(
                f'<form method=post action="/dashboard/linkedin/{t.id}" class=card>'
                f'<div class=row><b>{esc(c.name)}</b>{pill("connect note" if t.kind == "connect" else "message", "acc")}'
                f'<span class="sub right">due {esc(t.due_date.strftime("%b %d"))}</span></div>'
                f'<div class=sub>{esc(c.title)} · {esc(a.name or a.domain)}</div>'
                f'<div class=row style="justify-content:space-between;margin-top:10px"><label>Message</label>'
                f'<button class=alt type=button data-copy="li-{t.id}">Copy</button></div>'
                f'<textarea id="li-{t.id}" rows=3 readonly data-grow>{esc(t.text)}</textarea>'
                f'<div class=row style="margin-top:10px">{prof}<span class=grow></span>'
                f'<button class=alt name=mark value=skipped>Skip</button><button name=mark value=done>Done</button></div></form>')
    body = ('<p class=muted>The system never touches LinkedIn. Copy each message, send it yourself, then mark it done.</p>'
            + ("".join(cards) or '<div class="card empty">No LinkedIn tasks due.</div>'))
    return page("LinkedIn", body, "linkedin", msg)


@router.post("/linkedin/{task_id}")
async def linkedin_mark(request: Request, task_id: int):
    if (g := _guard(request, post=True)):
        return g
    mark = (await _form(request)).get("mark")
    if mark not in ("done", "skipped"):
        return back("linkedin", "Unknown action.")
    with get_session() as s:
        t = s.get(LinkedInTask, task_id)
        if t is None:
            return back("linkedin", "Task not found.")
        t.status = mark
    return back("linkedin", f"Marked {mark}.")


# ---------- pipeline ----------
STATUS_TONE = {"qualified": "ok", "enriched": "ok", "rejected": "bad", "new": "", "analysed": "acc"}


LEAD_SORTS = {"score": Account.score, "name": Account.name, "employees": Account.employees,
              "added": Account.created_at, "industry": Account.industry, "state": Account.state}
PAGE_SIZE = 50
PERSONA_RANK = {"founder": 0, "sourcing": 1, "buyer": 2}


def _best_contact(cs: list) -> "Contact | None":
    """The person to show on a company row: sendable email first, then founder/owner first."""
    if not cs:
        return None
    return sorted(cs, key=lambda c: (not (c.email and c.verify_status in ("valid", "catch_all")),
                                     PERSONA_RANK.get(c.persona or "", 9), c.id))[0]


def _links_html(pairs: list[tuple[str, str]], limit: int | None = None) -> str:
    return " · ".join(safe_link(u, lbl) for lbl, u in pairs[:limit])


def _lead_filters(s, f: dict):
    q = s.query(Account)
    if f["status"]:
        q = q.filter(Account.status == f["status"])
    if f["industry"]:
        q = q.filter(Account.industry == f["industry"]) if f["industry"] != "(unknown)" else q.filter(Account.industry.is_(None))
    if f["state"]:
        q = q.filter(Account.state == f["state"]) if f["state"] != "(unknown)" else q.filter(Account.state.is_(None))
    if f["source"]:
        q = q.filter(Account.source == f["source"])
    if f["min_score"]:
        q = q.filter(Account.score >= f["min_score"])
    if f["q"]:
        like = f"%{f['q'].lower()}%"
        sub = s.query(Contact.account_id).filter(func.lower(Contact.name).like(like) | func.lower(Contact.email).like(like))
        q = q.filter(func.lower(Account.domain).like(like) | func.lower(Account.name).like(like)
                     | func.lower(Account.industry).like(like) | Account.id.in_(sub))
    return q


def _qs(f: dict, **over) -> str:
    keep = {**f, **over}
    return "&".join(f"{k}={quote(str(v))}" for k, v in keep.items() if v not in (None, "", 0))


@router.get("/pipeline")
def pipeline(request: Request, view: str = "companies", status: str = "", industry: str = "", state: str = "",
             source: str = "", q: str = "", min_score: int = 0, sort: str = "score", dir: str = "desc",
             page_no: int = 1, format: str = "", msg: str | None = None):
    if (g := _guard(request)):
        return g
    view = view if view in ("companies", "people") else "companies"
    sort = sort if sort in LEAD_SORTS else "score"
    dir = "asc" if dir == "asc" else "desc"
    f = {"view": view, "status": status, "industry": industry, "state": state, "source": source,
         "q": q.strip(), "min_score": max(0, min_score), "sort": sort, "dir": dir}
    with get_session() as s:
        base = _lead_filters(s, f)
        total = base.count()
        col = LEAD_SORTS[sort]
        order = [col.asc().nulls_last() if dir == "asc" else col.desc().nulls_last(), Account.id.desc()]
        if format == "csv":
            return _leads_csv(s, base.order_by(*order).limit(5000).all(), view)

        # bird's eye: breakdowns of the filtered set (each chip narrows further)
        def breakdown(column, key):
            rows = (base.with_entities(column, func.count()).group_by(column)
                    .order_by(func.count().desc()).limit(12).all())
            return "".join(f'<a href="/dashboard/pipeline?{_qs(f, **{key: v if v else "(unknown)"}, page_no=0)}"'
                           f' class="{"on" if f[key] and f[key] == (v or "(unknown)") else ""}">'
                           f'{esc(v or "unknown")} <b>{n}</b></a>' for v, n in rows)
        overview_ = (f'<div class=bd><div><div class=lbl>Status</div><div class=chips>{breakdown(Account.status, "status")}</div></div>'
                     f'<div><div class=lbl>Industry</div><div class=chips>{breakdown(Account.industry, "industry")}</div></div>'
                     f'<div><div class=lbl>State</div><div class=chips>{breakdown(Account.state, "state")}</div></div>'
                     f'<div><div class=lbl>Source</div><div class=chips>{breakdown(Account.source, "source")}</div></div></div>')

        page_no = max(1, page_no)
        accs = base.order_by(*order).offset((page_no - 1) * PAGE_SIZE).limit(PAGE_SIZE).all()
        ids = [a.id for a in accs]
        cs_by: dict[int, list] = {}
        for c in s.query(Contact).filter(Contact.account_id.in_(ids)).all() if ids else []:
            cs_by.setdefault(c.account_id, []).append(c)
        seq = {sq.contact_id: sq.state for sq in s.query(Sequence).filter(
            Sequence.contact_id.in_([c.id for cs in cs_by.values() for c in cs]))} if cs_by else {}

        rows = []
        if view == "companies":
            heads = ["Brand", "Industry", "Location", "Staff", "Status", "Score", "Decision maker", "Email", "Links"]
            for a in accs:
                b = _best_contact(cs_by.get(a.id, []))
                logo = f'<img class=lg src="{esc(a.logo_url)}" alt="" loading=lazy>' if a.logo_url else ""
                more = len(cs_by.get(a.id, [])) - 1
                rows.append([
                    f'<a href="/dashboard/account/{a.id}" class=brand>{logo}<b>{esc(a.name or a.domain)}</b></a>'
                    f'<div class=sub>{esc(a.domain)}</div>',
                    esc(a.industry or "-"), esc(leadinfo.location(a) or "-"), esc(a.employees or "-"),
                    pill(a.status, STATUS_TONE.get(a.status, "")), esc(a.score if a.score is not None else "-"),
                    (f'{esc(b.name)}<div class=sub>{esc(b.title or "")}{f" · +{more} more" if more > 0 else ""}</div>'
                     if b else '<span class=muted>none yet</span>'),
                    (f'{esc(b.email)} {pill(b.verify_status or "?", "ok" if b.verify_status == "valid" else "")}'
                     if b and b.email else "-"),
                    _links_html(leadinfo.account_links(a), 3)])
        else:
            heads = ["Person", "Title", "Role", "Company", "Industry", "Email", "Links", "Location", "Sequence"]
            for a in accs:
                for c in sorted(cs_by.get(a.id, []), key=lambda c: PERSONA_RANK.get(c.persona or "", 9)):
                    rows.append([
                        f'<b>{esc(c.name or "-")}</b>',
                        esc(c.title or "-") + (f'<div class=sub>{esc(c.seniority)}</div>' if c.seniority else ""),
                        esc(c.persona or "-"),
                        f'<a href="/dashboard/account/{a.id}">{esc(a.name or a.domain)}</a>',
                        esc(a.industry or "-"),
                        (f'{esc(c.email)} {pill(c.verify_status or "?", "ok" if c.verify_status == "valid" else "")}'
                         if c.email else "-"),
                        _links_html(leadinfo.contact_links(c)) or "-",
                        esc(leadinfo.location(c) or "-"), esc(seq.get(c.id, "-"))])

    seg = "".join(f'<a href="/dashboard/pipeline?{_qs(f, view=v, page_no=0)}" class="{"on" if v == view else ""}">{t}</a>'
                  for v, t in (("companies", "Companies"), ("people", "People")))
    sorts = "".join(f'<option value="{k}" {"selected" if k == sort else ""}>{k}</option>' for k in LEAD_SORTS)
    hidden = "".join(f'<input type=hidden name={k} value="{esc(v)}">' for k, v in f.items()
                     if k in ("view", "status", "industry", "state", "source") and v)
    form = (f'<form class="row filters">{hidden}<input type=search name=q value="{esc(f["q"])}" '
            'placeholder="Search brand, domain, industry, person or email" class=grow>'
            f'<select name=sort aria-label="Sort by">{sorts}</select>'
            f'<select name=dir aria-label="Order"><option value=desc>high → low</option>'
            f'<option value=asc {"selected" if dir == "asc" else ""}>low → high</option></select>'
            f'<input type=number name=min_score min=0 max=100 value="{f["min_score"] or ""}" placeholder="min score" aria-label="Minimum score">'
            '<button class=alt>Apply</button></form>')
    active = [(k, v) for k, v in f.items() if k in ("status", "industry", "state", "source", "q", "min_score") and v]
    clear = ("<div class=chips>" + "".join(f'<a href="/dashboard/pipeline?{_qs(f, **{k: ""}, page_no=0)}" class=on>'
                                            f'{esc(k)}: {esc(v)} ✕</a>' for k, v in active)
             + f'<a href="/dashboard/pipeline?view={view}">clear all</a></div>') if active else ""
    pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    pager = (f'<div class="row pager"><span class=muted>{total} companies · page {page_no} of {max(pages, 1)}</span>'
             + (f'<a class="btn alt" href="/dashboard/pipeline?{_qs(f, page_no=page_no - 1)}">‹ Prev</a>' if page_no > 1 else "")
             + (f'<a class="btn alt" href="/dashboard/pipeline?{_qs(f, page_no=page_no + 1)}">Next ›</a>' if page_no < pages else "")
             + "</div>")
    actions = f'<a class="btn alt" href="/dashboard/pipeline?{_qs(f, format="csv")}">Export CSV</a>'
    body = (f'<div class=seg>{seg}</div>' + form + clear
            + f'<details class=card {"open" if not active else ""}><summary>Breakdown</summary>{overview_}</details>'
            + table(heads, rows, "No leads match.") + pager)
    return page("Leads", body, "pipeline", msg, actions=actions)


def _leads_csv(s, accs: list, view: str) -> Response:
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    ids = [a.id for a in accs]
    cs_by: dict[int, list] = {}
    for c in s.query(Contact).filter(Contact.account_id.in_(ids)).all() if ids else []:
        cs_by.setdefault(c.account_id, []).append(c)
    acols = ["brand", "domain", "industry", "city", "state", "country", "employees", "revenue_usd", "founded",
             "phone", "status", "score", "source", "segment", "website", "company_linkedin", "apollo_org"]
    def arow(a):
        L = a.links or {}
        return [a.name, a.domain, a.industry, a.city, a.state, a.country, a.employees, a.est_revenue_usd,
                a.founded_year, a.phone, a.status, a.score, a.source, a.segment, L.get("website") or f"https://{a.domain}",
                L.get("linkedin"), f"https://app.apollo.io/#/organizations/{a.apollo_org_id}" if a.apollo_org_id else ""]
    if view == "people":
        w.writerow(["name", "title", "seniority", "role", "email", "verified", "person_linkedin", "person_city",
                    "person_state", "apollo_person"] + acols)
        for a in accs:
            for c in cs_by.get(a.id, []):
                w.writerow([c.name, c.title, c.seniority, c.persona, c.email, c.verify_status, c.linkedin_url,
                            c.city, c.state, f"https://app.apollo.io/#/people/{c.apollo_id}" if c.apollo_id else ""]
                           + arow(a))
    else:
        w.writerow(acols + ["decision_maker", "title", "email", "verified", "person_linkedin", "contacts"])
        for a in accs:
            b = _best_contact(cs_by.get(a.id, []))
            w.writerow(arow(a) + ([b.name, b.title, b.email, b.verify_status, b.linkedin_url] if b else [""] * 5)
                       + [len(cs_by.get(a.id, []))])
    name = f"abm-leads-{view}-{datetime.utcnow():%Y%m%d}.csv"
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@router.get("/account/{account_id}")
def account_detail(request: Request, account_id: int):
    if (g := _guard(request)):
        return g
    with get_session() as s:
        a = s.get(Account, account_id)
        if a is None:
            return back("pipeline", "Account not found.")
        contacts = s.query(Contact).filter_by(account_id=a.id).all()
        cids = [c.id for c in contacts]
        seqs = {q.contact_id: q for q in s.query(Sequence).filter(Sequence.contact_id.in_(cids))} if cids else {}
        replies = s.query(Reply).filter(Reply.contact_id.in_(cids)).order_by(Reply.received_at.desc()).all() if cids else []
        books = s.query(Booking).filter(Booking.contact_id.in_(cids)).all() if cids else []
        tasks = s.query(LinkedInTask).filter(LinkedInTask.contact_id.in_(cids)).all() if cids else []

        facts = [("Industry", a.industry), ("Location", leadinfo.location(a) or a.country),
                 ("Employees", a.employees), ("Revenue (est.)", f"${a.est_revenue_usd:,}" if a.est_revenue_usd else None),
                 ("Founded", a.founded_year), ("Company phone", a.phone), ("Segment", a.segment),
                 ("Est. pieces per run", a.est_pcs_per_run),
                 ("Imports denim", ", ".join(a.import_origins or []) or ("yes" if a.imports_denim_offshore else None)),
                 ("Source", ", ".join(a.sources_seen or [a.source])), ("Added", ts(a.created_at)),
                 ("Apollo data", ago(a.apollo_synced_at) if a.apollo_synced_at else "not yet (arrives with enrichment)")]
        facts_html = "".join(f'<div><div class=k>{esc(k)}</div><div>{esc(v)}</div></div>' for k, v in facts if v)
        logo = f'<img class="lg big" src="{esc(a.logo_url)}" alt="">' if a.logo_url else ""
        kw = "".join(pill(k) for k in (a.keywords or [])[:20])
        head = (f'<div class=card><div class=row>{logo}<div class=grow><div class=row>'
                f'{pill(a.status, STATUS_TONE.get(a.status, ""))}{pill("score " + str(a.score if a.score is not None else "-"), "acc")}'
                f'{pill(a.segment) if a.segment else ""}</div>'
                f'<div class=links>{_links_html(leadinfo.account_links(a))}</div></div></div>'
                + (f'<p>{esc(a.description[:1200])}</p>' if a.description else "")
                + f'<div class=facts>{facts_html}</div>'
                + (f'<div class=chips style="margin-top:10px">{kw}</div>' if kw else "") + '</div>')

        ccards = ""
        for c in sorted(contacts, key=lambda c: PERSONA_RANK.get(c.persona or "", 9)):
            q = seqs.get(c.id)
            seq = ("" if not q else
                   f'<a href="/dashboard/approvals?id={q.id}">{pill("sequence " + q.state, "acc")}</a>'
                   if q.state in ("pending", "lint_failed") else pill("sequence " + q.state,
                                                                       "ok" if q.state == "launched" else ""))
            photo = f'<img class="lg big round" src="{esc(c.photo_url)}" alt="" loading=lazy>' if c.photo_url else ""
            email = (f'<span id=em{c.id}>{esc(c.email)}</span> <button class="alt sm" data-copy=em{c.id}>Copy</button> '
                     f'{pill(c.verify_status or "?", "ok" if c.verify_status == "valid" else "warn" if c.verify_status == "catch_all" else "")}'
                     if c.email else '<span class=muted>no email</span>')
            meta = " · ".join(x for x in [c.persona, c.seniority, leadinfo.location(c)] if x)
            ccards += (f'<div class=card><div class=row>{photo}<div class=grow><b>{esc(c.name or "-")}</b> {seq}'
                       f'<div>{esc(c.title or "")}</div><div class=sub>{esc(meta)}</div></div></div>'
                       + (f'<div class=sub style="margin-top:6px">{esc(c.headline)}</div>' if c.headline else "")
                       + f'<div style="margin-top:8px">{email}</div>'
                       f'<div class=links>{_links_html(leadinfo.contact_links(c))}</div>'
                       + (f'<details><summary>Apollo data</summary><pre class=raw>{esc(json.dumps(c.apollo_raw, indent=1, default=str)[:20000])}</pre></details>'
                          if c.apollo_raw else "") + "</div>")

        names = {c.id: c.name or c.email or "?" for c in contacts}
        events = ([(q.created_at, f"Sequence drafted for {names[q.contact_id]} ({q.angle or 'angle -'})") for q in seqs.values()]
                  + [(q.approved_at, f"Approved: {names[q.contact_id]}") for q in seqs.values() if q.approved_at]
                  + [(q.launched_at, f"Launched to Instantly: {names[q.contact_id]}") for q in seqs.values() if q.launched_at]
                  + [(r.received_at, f"{r.kind.title()} from {names.get(r.contact_id, r.email)}"
                      + (f" ({r.category})" if r.category else "")) for r in replies]
                  + [(b.created_at, f"Call booked: {b.attendee_name or b.attendee_email} for {ts(b.start_time)}") for b in books]
                  + [(t.due_date, f"LinkedIn {t.kind} for {names[t.contact_id]}: {t.status}") for t in tasks]
                  + [(a.created_at, f"Added from {a.source}")])
        events.sort(key=lambda e: e[0] or datetime.min, reverse=True)
        timeline = table(["When", "What"], [[esc(ts(w)), esc(t)] for w, t in events], "Nothing yet.")

        sigs = [[esc((x.get("type") or "").replace("_", " ")), esc(x.get("evidence"))]
                for x in (a.burned_signals or []) if isinstance(x, dict)]
        score = [[esc(k.replace("_", " ")), esc(v)] for k, v in (a.score_breakdown or {}).items()]
        dq = ", ".join(map(str, a.disqualifiers or [])) or "none"
        body = (head + f"<h2>People ({len(contacts)})</h2>" + (ccards or '<div class="card empty">No contacts yet.</div>')
                + "<h2>Timeline</h2>" + timeline
                + "<h2>What their site says</h2>" + f'<div class=card>{esc((a.site_summary or "No site summary yet.")[:1500])}'
                f'<div class=sub>Disqualifiers: {esc(dq)}' + (f' · Last error: {esc(a.last_error)}' if a.last_error else "")
                + '</div></div>'
                + "<h2>Pain signals</h2>" + table(["Type", "Evidence"], sigs, "No signals found.")
                + "<h2>Score breakdown</h2>" + table(["Factor", "Points"], score, "Not scored yet.")
                + (f'<details><summary>Company data from Apollo</summary><pre class=raw>'
                   f'{esc(json.dumps(a.apollo_raw, indent=1, default=str)[:30000])}</pre></details>' if a.apollo_raw else ""))
        title = a.name or a.domain
    return page(title, body, "account", actions=f'<a class="btn alt" href="/dashboard/pipeline">‹ All leads</a>')


# ---------- report ----------
@router.get("/report")
def report(request: Request, range: str = "30d", days: int | None = None):
    if (g := _guard(request)):
        return g
    if days is not None:                                    # old links: ?days=7|30|90
        range = {3: "3d", 7: "7d", 30: "30d", 90: "90d", 365: "1y"}.get(days, "30d")
    rk, days, nice, since, now = _window(range)
    m = agent_09_report.compute_metrics(since, now)
    tips = agent_09_report.suggestions(m)
    steps = [("Accounts sourced", m["accounts_sourced"]), ("Contacts found", m["contacts_found"]),
             ("Sequences drafted", m["sequences_drafted"]), ("Launched", m["launched"]),
             ("Replies", m["replies"]), ("Positive replies", m["positive"]), ("Booked calls", m["bookings"])]
    rates = {"Replies": f"{m['reply_rate']}%", "Positive replies": f"{m['positive_rate']}%",
             "Booked calls": f"{m['booking_rate']}%"}
    body = (range_chips("report", rk) + funnel(steps, nice)
            + "<details><summary>Show as a table</summary>"
            + table(["Metric", "Count", "Rate vs launched"],
                    [[esc(k), esc(v), esc(rates.get(k, ""))] for k, v in steps]
                    + [["Bounces", esc(m["bounces"]), ""], ["Unsubscribes", esc(m["unsubscribes"]), ""]])
            + "</details>"
            + f'<p class=muted>All-time bounce rate: <b>{esc(m["bounce_rate_all_time"])}%</b> (keep under 2%).</p>'
            + "<h2>Tuning</h2>" + "".join(f'<div class=card>{esc(t)}</div>' for t in tips))
    for dim, vals in m["cohorts"].items():
        rows = [[esc(k), esc(v["launched"]), esc(v["replied"]), esc(v["positive"]), esc(v["booked"])]
                for k, v in sorted(vals.items(), key=lambda kv: -kv[1]["launched"])]
        body += (f"<h2>By {esc(dim)} (all time)</h2>"
                 + table([dim.title(), "Launched", "Replied", "Positive", "Booked"], rows, "No launches yet."))
    return page("Report", body, "report")


# ---------- inboxes (live from Instantly) ----------
def _status_pill(code, names: dict, good: int = 1) -> str:
    return pill(names.get(code, f"code {code}"), "ok" if code == good else "bad")


PM_SETUP = """<div class=card><b>Connect Google Postmaster Tools</b> (free; shows how Gmail rates each domain)
<ol class=steps>
<li>Open <a href="https://postmaster.google.com" target=_blank rel=noopener>postmaster.google.com</a>, signed in as your
Workspace account (e.g. ayra@getabmdenim.com). Add <b>getabmdenim.com</b> and <b>abmdenimusa.com</b>; add the TXT record
it shows for each in Cloudflare, then press Verify.</li>
<li>In Google Cloud (same account): create a project, enable <b>Gmail Postmaster Tools API</b>, set the OAuth consent
screen to <b>Internal</b>, then create an OAuth client of type <b>Desktop app</b>.</li>
<li>Put its ID and secret in <code>.env</code> as POSTMASTER_CLIENT_ID and POSTMASTER_CLIENT_SECRET, then run
<code>python scripts/postmaster_auth.py</code> and sign in. Ask Claude to copy the three POSTMASTER_* values to Railway.</li>
</ol><div class=sub>Gmail only reports a day once enough mail reached Gmail users, so expect gaps at low volume.</div></div>"""


def _rate(v) -> str:
    if v is None:
        return "-"
    v = float(v)
    return f"{100 * v:.2f}%" if v <= 1 else f"{v:.2f}%"


def _postmaster_section(snap: dict, rk: str, nice: str, fresh: bool) -> str:
    from integrations import postmaster as pm
    out = f"<h2>Gmail reputation · Postmaster Tools ({esc(nice)})</h2>"
    try:
        data = inboxes.postmaster(rk, sorted(snap["domains"]), fresh=fresh)
    except Exception as e:
        return out + f'<div class="alert warn">Postmaster Tools failed: {esc(str(e)[:200])}</div>'
    if not data.get("configured"):
        return out + PM_SETUP
    if data.get("error"):
        return out + f'<div class="alert bad">Postmaster Tools: {esc(data["error"])}</div>'
    for dom, row in data["domains"].items():
        if not row["listed"]:
            out += (f'<div class=card><b>{esc(dom)}</b> {pill("not added", "warn")}<div class=sub>Add it at '
                    '<a href="https://postmaster.google.com" target=_blank rel=noopener>postmaster.google.com</a> '
                    'and verify with the TXT record it gives you.</div></div>')
            continue
        if not row["verified"]:
            out += f'<div class=card><b>{esc(dom)}</b> {pill("waiting for verification", "warn")}</div>'
            continue
        c = row["compliance"] or {}
        st = c.get("status")
        verdict = pill({"COMPLIANT": "meets Gmail rules", "NEEDS_WORK": "needs work"}.get(st, "no verdict yet"),
                       "ok" if st == "COMPLIANT" else "bad" if st == "NEEDS_WORK" else "")
        reqs = "".join(pill(f'{lbl} {"✓" if s_ == "COMPLIANT" else "✗" if s_ == "NEEDS_WORK" else "?"}',
                            "ok" if s_ == "COMPLIANT" else "bad" if s_ == "NEEDS_WORK" else "")
                       for lbl, s_ in c.get("rows", []))
        lat = row["latest"]
        tiles = "".join(stat(label, _rate(lat.get(k)), "latest day with data")
                        for k, (_, label, _) in pm.METRICS.items())
        spam = [(d, round(10000 * (v.get("spam_rate") or 0))) for d, v in row["days"].items()]
        out += (f'<div class=dom><h3>{esc(dom)}</h3>{verdict}'
                f'<span class=muted>{esc(pm.REASONS.get(c.get("reason"), ""))}</span></div>'
                + (f'<div class=dom>{reqs}</div>' if reqs else "")
                + f'<div class=grid>{tiles}</div>'
                + (columns(spam, "spam reports per 10,000 emails") if any(v for _, v in spam) else
                   '<p class=muted>No day in this range had enough Gmail traffic to report yet.</p>' if not row["days"]
                   else "")
                + "".join(f'<div class="alert warn">{esc(e)}</div>' for e in row["errors"][:3]))
    return out


@router.get("/inboxes")
def inboxes_page(request: Request, range: str = inboxes.DEFAULT_RANGE, fresh: int = 0):
    if (g := _guard(request)):
        return g
    cfg = get_config()
    if not cfg.instantly_api_key:
        return page("Inboxes", '<div class="alert warn">Set INSTANTLY_API_KEY to see your inboxes.</div>', "inboxes")
    try:
        snap = inboxes.snapshot(range, fresh=bool(fresh))
    except Exception as e:
        return page("Inboxes", f'<div class="alert bad">Instantly is not answering: {esc(str(e)[:200])}. '
                    'The page retries on its own every minute.</div><div data-live=60></div>', "inboxes")
    rk = snap["range"]
    nice = _window(rk)[2]
    age = int(time.time() - snap["fetched"])
    actions = (f'<span class=live data-live=60><i></i>Live · updated {age}s ago</span> '
               f'<a class="btn alt" href="/dashboard/inboxes?range={rk}&fresh=1">Refresh</a>')
    body = range_chips("inboxes", rk)
    bad = inboxes.problems(snap["inboxes"])
    if bad:
        body += '<div class="alert bad">' + "<br>".join(f"<b>{esc(e)}</b>: {esc(w)}" for e, w in bad) + "</div>"

    # campaign
    c, t = snap["campaign"], snap["totals"]
    if snap["campaign_error"]:
        body += f'<div class="alert warn">Campaign stats unavailable: {esc(snap["campaign_error"])}</div>'
    elif c:
        st = c.get("status")
        body += (f'<h2>Campaign ({esc(nice)})</h2>'
                 f'<div class=card><b>{esc(c.get("name", ""))}</b> '
                 f'{pill(inboxes.CAMPAIGN_STATUS.get(st, f"code {st}"), "ok" if st == 1 else "warn" if st in (0, 2) else "bad")}'
                 f'<div class=sub>{"Draft: nothing sends until you activate it in Instantly and set EMAIL_AUTO_SEND=true." if st == 0 else ""}</div></div>'
                 '<div class=grid>'
                 + stat("Emails sent", t.get("emails_sent_count", 0))
                 + stat("New people contacted", t.get("new_leads_contacted_count", 0))
                 + stat("Replies", t.get("reply_count_unique", 0), f"{t.get('reply_count_automatic_unique', 0)} auto-replies")
                 + stat("Interested", t.get("total_interested", 0), f"{t.get('total_meeting_booked', 0)} meetings booked")
                 + stat("Bounced", t.get("bounced_count", 0),
                        f"{round(100 * t.get('bounced_count', 0) / t['emails_sent_count'], 1)}% of sent"
                        if t.get("emails_sent_count") else "")
                 + stat("Unsubscribed", t.get("unsubscribed_count", 0)) + "</div>")
        cd = [(str(r.get("date", ""))[:10], int(r.get("sent") or r.get("emails_sent") or 0))
              for r in snap["campaign_daily"]]
        if any(v for _, v in cd):
            body += "<h2>Campaign emails per day</h2>" + columns(cd, "campaign emails sent")

    # warmup
    w = snap["warmup_days"]
    sent = sum(x["sent"] for _, x in w)
    inb = sum(x["landed_inbox"] for _, x in w)
    spam = sum(x["landed_spam"] for _, x in w)
    body += (f'<h2>Warmup ({esc(nice)})</h2><div class=grid>' + "".join(_sending_tiles(snap)[:2])
             + stat("Warmup emails sent", sent, f"{sum(x['received'] for _, x in w)} received")
             + stat("Inbox placement", f"{round(100 * inb / sent) if sent else '-'}%",
                    f"{spam} landed in spam" if spam else "none in spam") + "</div>"
             + columns([(d, x["sent"]) for d, x in w], "warmup emails sent"))

    # domains + inboxes
    body += "<h2>Domains and inboxes</h2>"
    for dom, ibs in sorted(snap["domains"].items()):
        dns = inboxes.dns_for(dom, ibs[0]["provider"] if ibs else None, fresh=bool(fresh))
        checks = "".join(
            f'<span class="pill {"ok" if ok else "bad" if ok is False else ""}" title="{esc(note)}">'
            f'{esc(k.upper())} {"✓" if ok else "✗" if ok is False else "?"}</span>' for k, (ok, note) in dns.items())
        rows = []
        for i in ibs:
            r = i["range"]
            rows.append([
                esc(i["email"]), _status_pill(i["status"], inboxes.ACCOUNT_STATUS),
                _status_pill(i["warmup_status"], inboxes.WARMUP_STATUS),
                pill(f'{i["health"]}%', "ok" if (i["health"] or 0) >= inboxes.HEALTH_WARN else "bad")
                if i["health"] is not None else "-",
                esc(f'{r["sent"]} / {r["landed_inbox"]}' + (f' / {r["landed_spam"]} spam' if r["landed_spam"] else "")),
                esc(i["daily_limit"] if i["daily_limit"] is not None else "-"),
                esc(inboxes.PROVIDERS.get(i["provider"], i["provider"] or "-")),
                esc(i["warmup_start"][:10] if i["warmup_start"] else "-"),
            ])
        body += (f'<div class=dom><h3>{esc(dom)}</h3>{checks}</div>'
                 + table(["Inbox", "Status", "Warmup", "Health", "Warmup sent / inbox", "Daily limit",
                          "Provider", "Warmup since"], rows))
    body += _postmaster_section(snap, rk, nice, bool(fresh))
    body += ('<details><summary>Warmup per day as a table</summary>'
             + table(["Date", "Sent", "Landed in inbox", "Spam", "Received"],
                     [[esc(d), esc(x["sent"]), esc(x["landed_inbox"]), esc(x["landed_spam"]), esc(x["received"])]
                      for d, x in reversed(w)]) + "</details>"
             + '<p class=muted>Live from Instantly (cached 60 s; the page refreshes itself every minute while open). '
               'DNS checks via Cloudflare DNS, cached 1 hour. Hover a DNS pill for the record.</p>')
    return page("Inboxes", body, "inboxes", actions=actions)


# ---------- health + backups ----------
@router.get("/health")
def health_page(request: Request, msg: str | None = None):
    if (g := _guard(request)):
        return g
    stale = agent_09_report.stale_agents()
    rows = []
    with get_session() as s:
        for agent in agent_09_report.EXPECTED_MAX_AGE_H:
            last = (s.query(AgentRun).filter_by(agent=agent, ok=True)
                    .order_by(AgentRun.finished_at.desc()).first())
            ok = agent not in stale
            rows.append([esc(agent), (ago(last.finished_at) + f'<div class=sub>{ts(last.finished_at)} UTC</div>')
                         if last else "never", pill(stale.get(agent, "ok"), "ok" if ok else "bad")])
        errs = [[esc(r.agent), ago(r.started_at), f'<span class=sub>{esc((r.error or "").strip().splitlines()[-1][:220] if r.error else "")}</span>']
                for r in s.query(AgentRun).filter_by(ok=False).order_by(AgentRun.started_at.desc()).limit(10)]
        nsup = s.query(Suppression).count()
    cfg = get_config()
    flags = [["Email sending live", "YES" if cfg.email_auto_send else "no (dry run)"],
             ["Alert channel (ALERT_WEBHOOK_URL)", "set" if cfg.alert_webhook_url else "NOT SET: alerts only in logs"],
             ["Launches paused", selfheal.paused("launch") or "no"],
             ["Daily launch cap", cfg.daily_launch_cap], ["Scarcity angle", "on" if cfg.scarcity_enabled else "off"],
             ["Sender name set", "yes" if cfg.sender_name else "NO"],
             ["Postal address set", "yes" if cfg.sender_postal_address else "NO"],
             ["Instantly webhook secret", "set" if cfg.instantly_webhook_secret else "NOT SET"],
             ["Cal.com webhook secret", "set" if cfg.calcom_webhook_secret else "NOT SET"],
             ["Google Sheets mirror", "on" if cfg.sheet_id else "off"], ["Suppressed addresses", nsup]]
    files = backup.list_backups()
    brows = [[esc(p.name), f"{p.stat().st_size / 1024:.0f} KB",
              f'<a class="btn alt" href="/dashboard/backup/file/{quote(p.name)}">Download</a>'] for p in files[:14]]
    where = backup.backup_dir()
    persistent = str(where).startswith("/data")
    bnote = (f'<div class="alert {"info" if persistent else "warn"}">Nightly at 03:30 to <code>{esc(where)}</code>'
             + ("" if persistent else " (temporary disk: lost on redeploy until a volume is attached)")
             + ". Keep 14. Download one to your laptop now and then: that copy survives anything.</div>")
    body = ("<h2>Agents</h2>" + table(["Agent", "Last OK", "Status"], rows)
            + "<h2>Recent failures</h2>" + table(["Agent", "When", "Error"], errs, "No failures.")
            + '<h2>Backups</h2>' + bnote
            + '<p><a class=btn href="/dashboard/backup/now">Download a fresh backup</a></p>'
            + table(["File", "Size", ""], brows, "No nightly backups yet.")
            + "<h2>Switches</h2>" + table(["Setting", "Value"], [[esc(a), esc(b)] for a, b in flags]))
    return page("Health", body, "health", msg)


_BACKUP_NAME = re.compile(r"^abm-\d{8}-\d{4}\.json\.gz$")


@router.get("/backup/now")
def backup_now(request: Request):
    if (g := _guard(request)):
        return g
    data = backup.to_bytes(backup.snapshot())
    name = f"abm-{datetime.utcnow():%Y%m%d-%H%M}.json.gz"
    return Response(data, media_type="application/gzip",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@router.get("/backup/file/{name}")
def backup_file(request: Request, name: str):
    if (g := _guard(request)):
        return g
    if not _BACKUP_NAME.match(name):
        return back("health", "Unknown backup file.")
    path = backup.backup_dir() / name
    if path not in backup.list_backups():
        return back("health", "Backup file not found.")
    return Response(path.read_bytes(), media_type="application/gzip",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


# ---------- self-healing ----------
SEV_TONE = {"critical": "bad", "warn": "warn", "info": ""}
PAUSABLE = {"launch": "Launches to Instantly", "agent:02_pain": "Website analysis (Apify + Claude)",
            "agent:04_enricher": "Contact lookup (Apollo + verifiers)", "agent:05_personalizer": "Sequence writer (Claude)",
            "agent:01_sourcer": "Daily sourcing", "source:google": "Google search source"}


@router.get("/healing")
def healing(request: Request, msg: str | None = None):
    if (g := _guard(request)):
        return g
    pauses = selfheal.all_pauses()
    prow = [[f'<b>{esc(PAUSABLE.get(k, k))}</b>', f'<span class=sub>{esc(v)}</span>',
             f'<form method=post action="/dashboard/healing/resume"><input type=hidden name=name value="{esc(k)}">'
             f'<button>Resume</button></form>'] for k, v in sorted(pauses.items())]
    stop = ("" if "launch" in pauses else
            '<form method=post action="/dashboard/healing/pause" class="card row"><div class=grow><b>Emergency stop</b>'
            '<div class=sub>Stops new leads going to Instantly until you resume.</div></div>'
            '<input type=hidden name=name value=launch><button class=danger data-confirm="Pause all launches?">'
            'Pause launches</button></form>')
    with get_session() as s:
        open_ = s.query(Incident).filter(Incident.status == "open").order_by(Incident.last_seen.desc()).limit(50).all()
        cards = []
        for i in open_:
            pb = selfheal.playbook(i.kind)
            cards.append(
                f'<form method=post action="/dashboard/healing/{i.id}/resolve" class=card>'
                f'<div class=row>{pill(i.severity, SEV_TONE.get(i.severity, ""))}<b>{esc(pb["title"])}</b>'
                f'<span class=sub>{esc(i.subject)}</span><span class="sub right">seen {esc(i.count)}x · {ago(i.last_seen)}'
                f'{" · alerted" if i.escalated_at else ""}</span></div>'
                f'<p>{esc(i.detail)}</p><div class=sub><b>System did:</b> {esc(i.action)}</div>'
                f'<div class=sub style="margin-bottom:10px"><b>You:</b> {esc(pb["you"])}</div>'
                f'<label for="n-{i.id}">What fixed it (kept for next time)</label>'
                f'<textarea id="n-{i.id}" name=note rows=2></textarea>'
                f'<p style="margin-bottom:0"><button>Mark resolved</button></p></form>')
        log = [[ago(i.last_seen), pill(i.severity, SEV_TONE.get(i.severity, "")),
                esc(selfheal.playbook(i.kind)["title"]), esc(i.subject), esc(i.count),
                f'<span class=sub>{esc((i.action or "")[:160])}</span>',
                esc(i.status) + (f"<div class=sub>{esc(i.resolution)}</div>" if i.resolution else "")]
               for i in s.query(Incident).order_by(Incident.last_seen.desc()).limit(100)]
    body = ("<p class=muted>The system checks itself every 30 minutes. It fixes what is safe to fix, logs "
            "everything here, and alerts you when something needs a person. It never changes its own code, "
            "never loosens a copy rule, and never resumes something that was paused: that is your call.</p>"
            + "<h2>Paused</h2>" + table(["What", "Why", ""], prow, "Nothing is paused.") + stop
            + "<h2>Needs you</h2>" + ("".join(cards) or '<div class="card empty">Nothing needs you.</div>')
            + "<h2>Log (latest 100)</h2>" + table(["When", "Severity", "Problem", "Subject", "Times",
                                                   "What the system did", "Status"], log, "No problems logged yet."))
    return page("Self-healing", body, "healing", msg)


@router.post("/healing/{incident_id}/resolve")
async def healing_resolve(request: Request, incident_id: int):
    if (g := _guard(request, post=True)):
        return g
    note = (await _form(request)).get("note", "").strip()
    ok = selfheal.resolve_id(incident_id, note or "resolved by hand")
    return back("healing", "Resolved. Your note will be quoted if this happens again." if ok else "Already resolved.")


@router.post("/healing/resume")
async def healing_resume(request: Request):
    if (g := _guard(request, post=True)):
        return g
    name = (await _form(request)).get("name", "")
    if not selfheal.resume(name):
        return back("healing", "It was not paused.")
    if name == "launch":
        selfheal.resolve("bounce_brake", None, "resumed by hand from the dashboard")
    elif name.startswith("agent:"):
        selfheal.resolve("agent_paused", name.split(":", 1)[1], "resumed by hand from the dashboard")
    elif name.startswith("source:"):
        selfheal.resolve("source_paused", name.split(":", 1)[1], "resumed by hand from the dashboard")
    return back("healing", f"Resumed {PAUSABLE.get(name, name)}.")


@router.post("/healing/pause")
async def healing_pause(request: Request):
    if (g := _guard(request, post=True)):
        return g
    name = (await _form(request)).get("name", "")
    if name not in PAUSABLE:
        return back("healing", "Unknown switch.")
    selfheal.pause(name, "paused by hand from the dashboard")
    return back("healing", f"Paused {PAUSABLE[name]}.")
