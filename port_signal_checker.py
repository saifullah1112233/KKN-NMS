"""
Port Signal Checker
--------------------
Browser page: POP (switch) select karo -> port select karo -> port ki description
ke saath Tx / Rx signal, threshold aur status dikha deta hai.

Signal wahi tareeqe se nikalta hai jaise optics_report.py (Juniper, junos-eznc
/ NETCONF), bas ek saath saare switches ki jagah sirf wo POP jo tum select karo.

Chalane se pehle (same folder mein):
  1. switch_credentials.txt (2 lines):
         username=SWITCH_USERNAME
         password=SWITCH_PASSWORD
  2. (optional) orion_credentials.txt - agar ho to POP ke naam Orion se aate
     hain (e.g. LHE-1503AS-M1). Na ho to POP sirf IP se dikhte hain.
  3. Neeche SWITCHES list mein apne switches ke IP rakho.

Chalao:   python port_signal_checker.py
Page:     http://localhost:8767/
Packages (junos-eznc, requests) script khud install kar leti hai.
"""

import sys
import subprocess
import importlib.util

# ====== AUTO-INSTALL ======
_REQUIRED = {"requests": "requests", "junos-eznc": "jnpr"}


def _ensure_requirements():
    missing = [p for p, m in _REQUIRED.items() if importlib.util.find_spec(m) is None]
    if not missing:
        return
    print("Zaroori packages missing hain, auto-install ho rahe hain:", ", ".join(missing))
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", *missing])
    except Exception as e:
        print(f"Auto-install fail: {e}")
        print(f"Khud chalao: {sys.executable} -m pip install {' '.join(missing)}")
        sys.exit(1)


_ensure_requirements()
# ==========================

import os
import re
import json
import math
import time
import threading
import webbrowser
import http.server
import urllib.parse
import urllib3

try:
    import requests
except ImportError:
    requests = None

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SWITCH_CREDENTIALS_FILE = os.path.join(BASE_DIR, "switch_credentials.txt")
ORION_CREDENTIALS_FILE = os.path.join(BASE_DIR, "orion_credentials.txt")

# ====== SETTINGS ======
LOCAL_PORT = 8767
CACHE_SECONDS = 60          # ek hi POP dobara kholo to itni der purana data dikhao (Refresh se force)
CONNECT_TIMEOUT = 10
RPC_TIMEOUT = 60
SWIS_HOST = "103.163.48.244"
SWIS_PORT = 17778
SWIS_URL = f"https://{SWIS_HOST}:{SWIS_PORT}/SolarWinds/InformationService/v3/Json/Query"

# Switches (Juniper) ke IP - optics_report.py wali list
SWITCHES = [
    '103.125.178.34', '10.254.100.2', '172.30.70.34', '103.12.196.10', '172.30.30.150',
    '10.252.100.18', '172.25.26.2', '149.40.227.161', '172.25.26.3', '10.253.100.5',
    '10.224.10.1', '10.252.100.6', '172.25.25.10', '10.252.100.7', '10.252.100.22',
    '10.15.13.2', '10.251.100.3', '10.252.100.4', '10.252.100.9', '10.253.100.1',
    '10.252.100.8', '10.223.20.2', '10.253.100.23', '10.100.135.14', '10.251.100.5',
    '10.229.10.1', '10.251.100.1', '10.253.100.4', '10.251.100.10', '10.251.100.7',
    '10.241.10.1', '10.252.100.1', '10.25.25.102', '103.125.177.10', '103.125.177.88',
    '103.163.49.255', '172.25.25.119', '10.250.100.1', '172.20.221.6', '10.252.100.3',
    '10.100.135.1', '10.252.100.10', '10.15.15.2', '10.253.100.2', '10.150.254.2',
    '10.251.100.33', '10.253.100.3', '10.246.30.2', '10.251.100.2', '10.251.100.12',
    '10.251.100.8', '10.230.10.5', '10.253.100.11', '10.253.100.6', '10.150.235.2',
    '10.252.100.14', '10.223.20.10', '10.251.100.30', '10.251.100.9', '10.31.100.2',
    '10.251.100.11', '172.30.24.69', '10.252.100.2', '10.252.100.16', '172.30.24.16',
    '172.20.20.122', '10.15.15.9', '10.253.100.7',
]
# =======================

SWITCHES = list(dict.fromkeys(SWITCHES))  # duplicates hata do, order barqarar

_cache = {}               # ip -> (timestamp, result)
_ip_locks = {}            # ip -> Lock (ek switch par ek waqt mein ek hi connection)
_locks_guard = threading.Lock()
_pop_list = []            # [{"ip":..., "name":...}]


# -------------------- credentials --------------------

def read_kv_file(path):
    creds = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    creds[k.strip().lower()] = v.strip()
    return creds


# -------------------- POP list (Orion names) --------------------

def build_pop_list():
    """Orion se IP -> node naam map banata hai (agar credentials hon), warna sirf IP."""
    names = {}
    creds = read_kv_file(ORION_CREDENTIALS_FILE)
    u, p = creds.get("username"), creds.get("password")
    if requests and u and p and "yahan_apna" not in p:
        try:
            s = requests.Session()
            s.verify = False
            s.auth = (u, p)
            r = s.get(SWIS_URL, params={"query": "SELECT Caption, IPAddress FROM Orion.Nodes"}, timeout=20)
            r.raise_for_status()
            for row in r.json().get("results", []):
                if row.get("IPAddress"):
                    names[row["IPAddress"]] = row.get("Caption") or ""
            print(f"Orion se {len(names)} node naam mil gaye.")
        except Exception as e:
            print(f"Orion se POP naam nahi mil sake (sirf IP dikhenge): {e}")
    else:
        print("orion_credentials.txt nahi mili - POP sirf IP se dikhenge.")

    pops = [{"ip": ip, "name": names.get(ip, "")} for ip in SWITCHES]
    pops.sort(key=lambda x: (x["name"] == "", (x["name"] or x["ip"]).upper()))
    return pops


# -------------------- signal parsing (optics_report.py wali logic) --------------------

def get_text(element, *tags):
    for tag in tags:
        el = element.find('.//' + tag)
        if el is not None and el.text:
            return el.text.strip()
    return 'N/A'


def mw_to_dbm(mw_str):
    try:
        return f"{10 * math.log10(float(mw_str)):.2f}"
    except Exception:
        return 'N/A'


def determine_status(rx_power_str, threshold_str):
    """RxLowWarn ke hisaab se status (optics_report.py jaisa hi)."""
    try:
        rx = float(rx_power_str)
    except (TypeError, ValueError):
        return 'Down'
    if rx <= -40:
        return 'Down'
    try:
        threshold = float(threshold_str)
    except (TypeError, ValueError):
        return '?'
    diff = rx - threshold
    if diff < 0:
        return 'Port is Down' if abs(diff) >= 10 else 'Weak Signal'
    return 'Weak Signal' if diff <= 3 else 'OK'


def parse_optics(desc_result, optics_result):
    """Juniper RPC replies se saare optics wale ports ki list banata hai."""
    desc_map = {}
    for iface in desc_result.findall('.//physical-interface'):
        name_el = iface.find('.//name')
        desc_el = iface.find('.//description')
        if name_el is not None and name_el.text:
            desc_map[name_el.text.strip()] = (desc_el.text.strip() if desc_el is not None and desc_el.text else '')

    ports = []
    for iface in optics_result.findall('.//physical-interface'):
        port = get_text(iface, 'name')
        optics = iface.find('.//optics-diagnostics')
        if optics is None:
            continue

        tx = get_text(optics, 'laser-output-power-dbm')
        if tx == 'N/A':
            tx = mw_to_dbm(get_text(optics, 'laser-output-power'))

        rx = get_text(optics, 'rx-signal-avg-optical-power-dbm', 'laser-rx-optical-power-dbm')
        if rx == 'N/A':
            rx = mw_to_dbm(get_text(optics, 'rx-signal-avg-optical-power',
                                    'laser-rx-optical-power', 'laser-receiver-power'))

        thr = get_text(optics, 'laser-rx-power-low-warn-threshold-dbm',
                       'laser-rx-power-low-warning-threshold-dbm')
        if thr == 'N/A':
            thr = mw_to_dbm(get_text(optics, 'laser-rx-power-low-warn-threshold',
                                     'laser-rx-power-low-warning-threshold'))

        ports.append({
            "port": port,
            "desc": desc_map.get(port, ''),
            "tx": tx, "rx": rx, "threshold": thr,
            "status": determine_status(rx, thr),
        })
    return ports


def _port_sort_key(p):
    nums = [int(x) for x in re.findall(r"\d+", p["port"])]
    return (re.sub(r"[\d/\-.:]+", "", p["port"]), nums)


def collect_switch(ip):
    """Switch se connect karke optics wale saare ports laata hai."""
    from jnpr.junos import Device
    creds = read_kv_file(SWITCH_CREDENTIALS_FILE)
    user, pw = creds.get("username"), creds.get("password")
    if not user or not pw or "yahan_apna" in pw:
        raise RuntimeError("switch_credentials.txt mein username/password likho")

    dev = Device(host=ip, user=user, password=pw, timeout=CONNECT_TIMEOUT)
    dev.open()
    try:
        dev.timeout = RPC_TIMEOUT
        hostname = dev.facts.get('hostname', ip)
        desc_result = dev.rpc.get_interface_information(descriptions=True)
        optics_result = dev.rpc.get_interface_optics_diagnostics_information()
        ports = parse_optics(desc_result, optics_result)
    finally:
        dev.close()
    ports.sort(key=_port_sort_key)
    return {"ip": ip, "hostname": hostname, "ports": ports,
            "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S")}


def get_switch_data(ip, force=False):
    if ip not in SWITCHES:
        raise ValueError("Ye IP list mein nahi hai")
    with _locks_guard:
        lock = _ip_locks.setdefault(ip, threading.Lock())
    with lock:
        cached = _cache.get(ip)
        if cached and not force and time.time() - cached[0] < CACHE_SECONDS:
            return cached[1]
        data = collect_switch(ip)
        _cache[ip] = (time.time(), data)
        return data


# -------------------- web page --------------------

PAGE_HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Port Signal Checker</title>
<style>
  :root { --bg:#0f1115; --card:#181b21; --text:#e8e8e8; --sub:#8b93a1; --border:#2a2e37; --accent:#3b82f6; }
  * { box-sizing:border-box; }
  body { font-family:'Segoe UI',system-ui,sans-serif; background:var(--bg); color:var(--text); margin:0; padding:28px 20px; }
  .wrap { max-width:900px; margin:0 auto; }
  h1 { font-size:22px; margin:0 0 4px; } .sub { color:var(--sub); font-size:13px; margin-bottom:20px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:18px; margin-bottom:16px; }
  label { display:block; font-size:12px; color:var(--sub); text-transform:uppercase; letter-spacing:.05em; margin:0 0 6px; }
  input { width:100%; background:#0f1115; color:var(--text); border:1px solid var(--border); border-radius:8px;
          padding:11px 12px; font-size:15px; font-family:inherit; }
  input:focus { outline:none; border-color:var(--accent); } input:disabled { opacity:.5; }
  .grid { display:grid; grid-template-columns:1fr 1fr; gap:16px; } @media (max-width:700px){ .grid{grid-template-columns:1fr;} }
  .combo { position:relative; }
  .list { display:none; position:absolute; left:0; right:0; top:100%; margin-top:4px; z-index:20; max-height:320px; overflow:auto;
          background:#14171d; border:1px solid var(--accent); border-radius:8px; box-shadow:0 8px 24px rgba(0,0,0,.5); }
  .list.open { display:block; }
  .opt { padding:9px 12px; cursor:pointer; border-top:1px solid var(--border); font-size:14px; }
  .opt:first-child { border-top:none; } .opt:hover, .opt.act { background:#1f2a40; }
  .opt .t { font-weight:600; } .opt .s { color:var(--sub); font-size:12px; margin-top:1px; }
  .none { padding:12px; color:var(--sub); font-size:14px; }
  mark { background:#854d0e; color:#fff; border-radius:3px; padding:0 1px; }
  .btn { background:var(--accent); color:#fff; border:none; border-radius:8px; padding:10px 18px; font-size:14px; font-weight:600; cursor:pointer; }
  .btn:disabled { opacity:.5; cursor:default; } .btn.ghost { background:transparent; border:1px solid var(--border); color:var(--text); }
  .msg { color:var(--sub); font-size:14px; } .err { color:#fca5a5; font-size:14px; }
  .result-head { display:flex; justify-content:space-between; align-items:flex-start; gap:12px; flex-wrap:wrap; }
  .port { font-size:20px; font-weight:700; } .desc { color:var(--sub); margin-top:2px; font-size:15px; }
  .badge { font-weight:800; font-size:14px; padding:6px 16px; border-radius:999px; }
  .b-ok { background:#123d24; color:#4ade80; } .b-weak { background:#78350f; color:#fde68a; }
  .b-down { background:#7f1d1d; color:#fecaca; } .b-unk { background:#2a2e37; color:#cbd5e1; }
  .metrics { display:grid; grid-template-columns:repeat(3,1fr); gap:12px; margin-top:16px; }
  .m { background:#0f1115; border:1px solid var(--border); border-radius:10px; padding:12px; text-align:center; }
  .m .v { font-size:24px; font-weight:800; } .m .l { font-size:12px; color:var(--sub); margin-top:2px; }
  table { width:100%; border-collapse:collapse; font-size:14px; } th { text-align:left; color:var(--sub); font-size:12px; text-transform:uppercase; padding:8px; }
  td { padding:8px; border-top:1px solid var(--border); } tr.click { cursor:pointer; } tr.click:hover { background:#1f232b; }
  .pill { font-weight:700; font-size:11px; padding:2px 10px; border-radius:999px; }
</style></head><body><div class="wrap">
<h1>📡 Port Signal Checker</h1>
<div class="sub">POP ya port type karo - matching list saath hi neeche aa jati hai, click karke select karo.</div>

<div class="card"><div class="grid">
  <div><label>POP / Switch</label>
    <div class="combo"><input id="popfilter" autocomplete="off" placeholder="POP ka naam ya IP type karo..."
      oninput="renderPops()" onfocus="renderPops()" onkeydown="keyNav(event,'pop')">
      <div class="list" id="poplist"></div></div></div>
  <div><label>Port</label>
    <div class="combo"><input id="portfilter" autocomplete="off" placeholder="Port number ya description type karo..." disabled
      oninput="renderPorts()" onfocus="renderPorts()" onkeydown="keyNav(event,'port')">
      <div class="list" id="portlist"></div></div></div>
</div>
<div style="margin-top:14px;display:flex;gap:10px;align-items:center">
  <button class="btn ghost" id="refresh" onclick="loadPop(true)" disabled>↻ Refresh signal</button>
  <span id="status" class="msg"></span></div></div>

<div class="card" id="result" style="display:none"></div>
<div class="card" id="all" style="display:none"></div>
</div>
<script>
var POPS = [], DATA = null, CUR_IP = '', CUR_PORT = '';
var SHOWN = {pop: [], port: []}, ACT = {pop: -1, port: -1};
function esc(s){ return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
function cls(st){ return st==='OK'?'b-ok':(st==='Weak Signal'?'b-weak':((st==='Down'||st==='Port is Down')?'b-down':'b-unk')); }
function popLabel(p){ return p.name ? p.name + '  (' + p.ip + ')' : p.ip; }
function portLabel(p){ return p.port + (p.desc ? '  -  ' + p.desc : ''); }
function tokens(q){ return q.toLowerCase().split(/\s+/).filter(Boolean); }
function matches(text, toks){ var t = text.toLowerCase(); return toks.every(function(k){ return t.indexOf(k) >= 0; }); }
function hl(text, toks){
  var out = esc(text);
  toks.forEach(function(k){
    var safe = esc(k).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    if (safe) out = out.replace(new RegExp('(' + safe + ')(?![^<]*>)', 'ig'), '<mark>$1</mark>');
  });
  return out;
}
function fetchJSON(url){ return fetch(url,{cache:'no-store'}).then(function(r){ return r.json(); }); }
fetchJSON('/api/pops').then(function(d){ POPS = d; });

function drawList(kind, items, toks, titleFn, subFn){
  var box = document.getElementById(kind + 'list');
  SHOWN[kind] = items; ACT[kind] = items.length ? 0 : -1;
  if (!items.length){ box.innerHTML = '<div class="none">Koi match nahi</div>'; box.className = 'list open'; return; }
  box.innerHTML = items.slice(0, 200).map(function(it, i){
    var sub = subFn(it);
    return '<div class="opt' + (i===0?' act':'') + '" data-k="' + kind + '" data-i="' + i + '"><div class="t">' + hl(titleFn(it), toks) + '</div>' +
      (sub ? '<div class="s">' + hl(sub, toks) + '</div>' : '') + '</div>';
  }).join('');
  box.className = 'list open';
}
function renderPops(){
  var toks = tokens(document.getElementById('popfilter').value);
  var items = POPS.filter(function(p){ return matches(popLabel(p), toks); });
  drawList('pop', items, toks, function(p){ return p.name || p.ip; }, function(p){ return p.name ? p.ip : ''; });
}
function renderPorts(){
  if (!DATA) return;
  var toks = tokens(document.getElementById('portfilter').value);
  var items = DATA.ports.filter(function(p){ return matches(portLabel(p), toks); });
  drawList('port', items, toks, function(p){ return p.port; }, function(p){ return p.desc || '(no description)'; });
}
function closeLists(){ document.getElementById('poplist').className = 'list'; document.getElementById('portlist').className = 'list'; }
function choose(kind, i){
  var it = SHOWN[kind][i]; if (!it) return;
  closeLists();
  if (kind === 'pop'){
    CUR_IP = it.ip; document.getElementById('popfilter').value = popLabel(it);
    CUR_PORT = ''; document.getElementById('portfilter').value = ''; loadPop(false);
  } else {
    CUR_PORT = it.port; document.getElementById('portfilter').value = portLabel(it); showPort(); 
  }
}
function keyNav(e, kind){
  var box = document.getElementById(kind + 'list'), n = Math.min(SHOWN[kind].length, 200);
  if (e.key === 'Escape'){ closeLists(); return; }
  if (!n) return;
  if (e.key === 'ArrowDown' || e.key === 'ArrowUp'){
    e.preventDefault();
    if (box.className.indexOf('open') < 0) { kind === 'pop' ? renderPops() : renderPorts(); }
    ACT[kind] = (ACT[kind] + (e.key === 'ArrowDown' ? 1 : -1) + n) % n;
    var opts = box.querySelectorAll('.opt');
    opts.forEach(function(o, i){ o.className = 'opt' + (i === ACT[kind] ? ' act' : ''); });
    if (opts[ACT[kind]]) opts[ACT[kind]].scrollIntoView({block:'nearest'});
  } else if (e.key === 'Enter'){
    e.preventDefault(); choose(kind, Math.max(ACT[kind], 0));
  }
}
document.addEventListener('mousedown', function(e){
  var o = e.target.closest && e.target.closest('.opt');
  if (o){ e.preventDefault(); choose(o.getAttribute('data-k'), parseInt(o.getAttribute('data-i'), 10)); return; }
  if (!(e.target.closest && e.target.closest('.combo'))) closeLists();
});

function loadPop(force){
  var ip = CUR_IP, st = document.getElementById('status');
  if (!ip) return;
  st.className='msg'; st.textContent='Switch se signal le raha hoon... (thora wait)';
  document.getElementById('refresh').disabled = true;
  fetchJSON('/api/ports?ip='+encodeURIComponent(ip)+(force?'&force=1':'')).then(function(d){
    document.getElementById('refresh').disabled = false;
    if (ip !== CUR_IP) return;
    if (d.error){ st.className='err'; st.textContent='Error: '+d.error; return; }
    DATA = d; st.textContent = d.hostname + ' - ' + d.ports.length + ' optics port(s) - ' + d.fetched_at;
    document.getElementById('portfilter').disabled = false;
    renderAll();
    if (CUR_PORT) showPort(); else { document.getElementById('result').style.display='none'; document.getElementById('portfilter').focus(); }
  }).catch(function(e){ document.getElementById('refresh').disabled=false;
    st.className='err'; st.textContent='Script se connection nahi mila'; });
}
function showPort(){
  var box = document.getElementById('result');
  if (!DATA || !CUR_PORT){ box.style.display='none'; return; }
  var p = DATA.ports.filter(function(x){ return x.port===CUR_PORT; })[0]; if (!p){ box.style.display='none'; return; }
  box.style.display='block';
  box.innerHTML = '<div class="result-head"><div><div class="port">'+esc(DATA.hostname)+' &middot; '+esc(p.port)+'</div>'+
    '<div class="desc">'+esc(p.desc||'(no description)')+'</div></div><span class="badge '+cls(p.status)+'">'+esc(p.status)+'</span></div>'+
    '<div class="metrics"><div class="m"><div class="v">'+esc(p.tx)+'</div><div class="l">Tx (dBm)</div></div>'+
    '<div class="m"><div class="v">'+esc(p.rx)+'</div><div class="l">Rx (dBm)</div></div>'+
    '<div class="m"><div class="v">'+esc(p.threshold)+'</div><div class="l">Rx low-warn threshold (dBm)</div></div></div>';
}
function pickRow(i){
  var p = DATA.ports[i]; if (!p) return;
  CUR_PORT = p.port; document.getElementById('portfilter').value = portLabel(p); showPort(); window.scrollTo(0,0);
}
function renderAll(){
  var box = document.getElementById('all'); if (!DATA){ box.style.display='none'; return; }
  box.style.display='block';
  box.innerHTML = '<label>Is POP ke saare optics ports (click karo)</label><table><tr><th>Port</th><th>Description</th><th>Tx</th><th>Rx</th><th>Status</th></tr>'+
    DATA.ports.map(function(p, i){ return '<tr class="click" onclick="pickRow('+i+')"><td>'+esc(p.port)+'</td><td>'+esc(p.desc)+'</td><td>'+esc(p.tx)+'</td><td>'+esc(p.rx)+
      '</td><td><span class="pill '+cls(p.status)+'">'+esc(p.status)+'</span></td></tr>'; }).join('')+'</table>';
}
</script></body></html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    def _json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/api/pops":
                self._json(_pop_list)
            elif parsed.path == "/api/ports":
                ip = (qs.get("ip") or [""])[0]
                force = (qs.get("force") or ["0"])[0] == "1"
                try:
                    self._json(get_switch_data(ip, force))
                except Exception as e:
                    print(f"[{ip}] error: {e}")
                    self._json({"error": str(e)[:300]})
            else:
                body = PAGE_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def log_message(self, *a):
        pass


class QuietServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


def main():
    global _pop_list
    print("=== Port Signal Checker ===")
    if not os.path.exists(SWITCH_CREDENTIALS_FILE):
        print("NOTE: switch_credentials.txt nahi mili. Is folder mein bana lo:")
        print("      username=...\n      password=...")
    _pop_list = build_pop_list()
    url = f"http://localhost:{LOCAL_PORT}/"
    print(f"{len(_pop_list)} POP/switch ready. Page: {url}   (band karne ke liye Ctrl+C)")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    server = QuietServer(("", LOCAL_PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBand ho gayi.")


if __name__ == "__main__":
    main()
