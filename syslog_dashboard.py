"""
Syslog Live Dashboard - with Interface Description Enrichment
----------------------------------------------------------------
Ye script tumhare syslog box (jo PuTTY se IP+port+username+password
dala kar, menu me "1 - View the Network Logging" select karke dekhte ho)
me khud SSH se login karta hai, menu me khud "1" dabata hai, aur phir
jo bhi logs live aate hain unko padhta hai.

Har log line me se POP (router) ka naam aur interface (jaise
xe-0/0/4.3106) nikalta hai, aur Orion SWIS se us interface ki
description/customer-name pata karke line ke saath dikhata hai -
taake pata chale ye port kis customer/link ka hai, sirf naam/number
se guess na karna pade.

Kuch install karne ki zaroorat nahi - script khud check kar leta hai
zaroori packages (requests, paramiko) install hain ya nahi, missing
ho to khud install kar leta hai.

Pehli baar chalane se pehle 2 cheezein set karo (isi folder me):
  1. syslog_credentials.txt   -> syslog box ka host/port/username/password
  2. orion_credentials.txt    -> Orion ka username/password (wahi jo
                                   orion_dashboard.py ke liye use kiya tha -
                                   agar wo file yahan already hai to kuch
                                   nahi karna, automatically use ho jayegi)

Chalao:
    python syslog_dashboard.py

Phir browser mein kholo:
    http://localhost:8766/
"""

import sys
import subprocess
import importlib.util

# ====== AUTO-INSTALL: script khud check karta hai zaroori packages ======
_REQUIRED = {
    "requests": "requests",
    "paramiko": "paramiko",
}

def _ensure_requirements():
    missing = [pip_name for pip_name, import_name in _REQUIRED.items()
               if importlib.util.find_spec(import_name) is None]
    if not missing:
        return
    print("Kuch zaroori Python packages missing hain, auto-install ho rahe hain:")
    print("  " + ", ".join(missing))
    print("(Internet chahiye hoga is step ke liye, 1-2 minute lag sakte hain...)\n")
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", *missing])
        print("Install ho gaya, ab script shuru ho rahi hai...\n")
    except Exception as e:
        print(f"\n*** AUTO-INSTALL FAIL HO GAYA: {e} ***")
        print("Khud se ye command Command Prompt mein chalao, phir dobara try karo:")
        print(f"    {sys.executable} -m pip install {' '.join(missing)}\n")
        sys.exit(1)

_ensure_requirements()
# ==========================================================================

import requests
import paramiko
import re
import os
import time
import json
import threading
import http.server
import webbrowser
import getpass
import urllib3
from datetime import datetime, timezone
from collections import deque

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SYSLOG_CREDENTIALS_FILE = os.path.join(BASE_DIR, "syslog_credentials.txt")
ORION_CREDENTIALS_FILE = os.path.join(BASE_DIR, "orion_credentials.txt")

# ====== SETTINGS ======
MENU_CHOICE = "1"          # "1 - View the Network Logging"
LOCAL_PORT = 8766
MAX_LINES = 500             # kitni recent log lines dashboard me rakhein
RECONNECT_DELAY = 10         # seconds, agar SSH connection toot jaye

SWIS_HOST = "103.163.48.244"
SWIS_PORT = 17778
SWIS_URL = f"https://{SWIS_HOST}:{SWIS_PORT}/SolarWinds/InformationService/v3/Json/Query"
DESC_CACHE_TTL = 6 * 3600     # 6 ghante tak ek interface ki description cache rakho
DESC_FAIL_RETRY = 300         # agar lookup fail ho jaye, 5 min baad dobara try karo
# =========================================================================

# Terminal color/escape codes (e.g. ESC[31m ... ESC[0m) that the syslog box
# sends to color DOWN/UP lines on screen - strip these before parsing.
ANSI_RE = re.compile(r'\x1b\[[0-9;]*[a-zA-Z]')

# Juniper-style interface names: xe-0/0/10.2250, ge-0/0/7, em0, ae4.123, lo0,
# fxp0, vlan.100, irb.100 etc.
IFACE_RE = re.compile(
    r'\b((?:xe|ge|fe|et|ae|so|t1|ds|gr|lt|mt|vt|pp|fxp|lo|em|me)-?\d+(?:/\d+){0,2}(?:\.\d+)?'
    r'|(?:vlan|irb)\.?\d+)\b',
    re.IGNORECASE,
)
LOG_LINE_RE = re.compile(
    r'^(?P<pop>\S+)\s+(?P<mon>[A-Za-z]{3})\s+(?P<day>\d{1,2})\s+'
    r'(?P<time>\d{2}:\d{2}:\d{2})\s+(?P<msg>.*)$'
)


# -------------------- credentials --------------------
def read_kv_file(path):
    creds = {}
    if not os.path.exists(path):
        return creds
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            creds[k.strip().lower()] = v.strip()
    return creds


def get_syslog_credentials():
    creds = read_kv_file(SYSLOG_CREDENTIALS_FILE)
    host = creds.get("host")
    port = creds.get("port")
    username = creds.get("username")
    password = creds.get("password")
    if not host:
        host = input("Syslog server IP: ").strip()
    if not port:
        port = input("Syslog server port: ").strip()
    if not username:
        username = input("Syslog username: ").strip()
    if not password:
        password = getpass.getpass("Syslog password: ")
    return host, int(port), username, password


def get_orion_credentials():
    creds = read_kv_file(ORION_CREDENTIALS_FILE)
    username = creds.get("username")
    password = creds.get("password")
    if not username:
        print("(Orion credentials nahi mili - description lookup ke liye Orion login chahiye)")
        username = input("Orion username: ").strip()
        password = getpass.getpass("Orion password: ")
    return username, password


# -------------------- Orion description lookup --------------------
orion_session = requests.Session()
orion_session.verify = False
_desc_cache = {}       # (pop, iface) -> (description, timestamp)
_desc_cache_lock = threading.Lock()


def init_orion_session():
    username, password = get_orion_credentials()
    orion_session.auth = (username, password)


def _sanitize(value):
    return value.replace("'", "")


def lookup_description(pop, iface):
    key = (pop, iface)
    now = time.time()
    with _desc_cache_lock:
        cached = _desc_cache.get(key)
        if cached is not None:
            desc, ts, ok = cached
            if ok and (now - ts) < DESC_CACHE_TTL:
                return desc
            if not ok and (now - ts) < DESC_FAIL_RETRY:
                return desc

    pop_s = _sanitize(pop)
    iface_s = _sanitize(iface)
    query = f"""
    SELECT TOP 1 I.InterfaceAlias, I.Caption, I.Name
    FROM Orion.NPM.Interfaces I
    INNER JOIN Orion.Nodes N ON I.NodeID = N.NodeID
    WHERE N.Caption = '{pop_s}'
      AND (I.Name = '{iface_s}' OR I.Caption = '{iface_s}' OR I.Name LIKE '{iface_s}%' OR I.Caption LIKE '{iface_s}%')
    """
    desc = None
    ok = False
    try:
        resp = orion_session.get(SWIS_URL, params={"query": query}, timeout=10)
        if resp.status_code == 200:
            rows = resp.json().get("results", [])
            if rows:
                row = rows[0]
                desc = row.get("InterfaceAlias") or row.get("Caption") or row.get("Name")
            ok = True
    except Exception:
        pass

    display = desc if desc else "—"
    with _desc_cache_lock:
        _desc_cache[key] = (display, now, ok)
    return display


# -------------------- log line parsing --------------------
_last_event = {}   # pop -> (status, timestamp) - for de-duping continuation lines
_last_event_lock = threading.Lock()


def classify_line(pop, msg):
    """Returns (status, iface_or_None). status is 'down', 'up', or 'info'."""
    iface_match = IFACE_RE.search(msg)
    iface = iface_match.group(1) if iface_match else None

    is_down = "down(2)" in msg
    is_up_confirm = msg.strip().startswith("interface ") and "up(1), up(1)" in msg

    if is_down and iface:
        return "down", iface
    if is_down and not iface:
        # continuation line (second half of same SNMP trap) - dedupe against
        # a very recent 'down' already recorded for this POP
        with _last_event_lock:
            prev = _last_event.get(pop)
        if prev and prev[0] == "down" and (time.time() - prev[1]) < 3:
            return None, None  # skip, it's a duplicate of the line just shown
        return "down", None
    if is_up_confirm:
        return "up", iface
    return "info", iface


def process_log_line(raw_line, feed, feed_lock):
    raw_line = ANSI_RE.sub("", raw_line).rstrip("\r\n")
    if not raw_line.strip():
        return
    m = LOG_LINE_RE.match(raw_line)
    if not m:
        # Line doesn't match the expected "POP Mon Day HH:MM:SS message" shape -
        # still show it raw so nothing is silently dropped.
        entry = {
            "id": None, "time": "", "pop": "", "iface": "", "description": "",
            "status": "info", "message": raw_line,
        }
    else:
        pop = m.group("pop")
        msg = m.group("msg")
        status, iface = classify_line(pop, msg)
        if status is None:
            return  # deduped continuation line

        if status in ("down", "up"):
            with _last_event_lock:
                _last_event[pop] = (status, time.time())

        description = ""
        if iface:
            description = lookup_description(pop, iface)

        entry = {
            "id": None,
            "time": f"{m.group('mon')} {m.group('day')} {m.group('time')}",
            "pop": pop,
            "iface": iface or "",
            "description": description,
            "status": status,
            "message": msg,
        }

    with feed_lock:
        entry["id"] = feed["next_id"]
        feed["next_id"] += 1
        feed["lines"].append(entry)


# -------------------- SSH reader loop --------------------
def wait_for_text(chan, marker, timeout=15):
    buf = ""
    start = time.time()
    while time.time() - start < timeout:
        if chan.recv_ready():
            buf += chan.recv(65535).decode(errors="ignore")
            if marker in buf:
                return buf
        time.sleep(0.2)
    return buf


def syslog_reader_loop(feed, feed_lock, status_box):
    host, port, username, password = get_syslog_credentials()

    while True:
        client = None
        try:
            status_box["connected"] = False
            status_box["message"] = f"Connecting to {host}:{port} ..."
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Connecting to syslog server {host}:{port} ...")

            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            client.connect(host, port=port, username=username, password=password,
                            look_for_keys=False, allow_agent=False, timeout=15)

            chan = client.invoke_shell()
            buf = wait_for_text(chan, "Enter Your Choice", timeout=15)
            if "Enter Your Choice" not in buf:
                # menu text didn't show up as expected yet - nudge it once
                chan.send("\n")
                wait_for_text(chan, "Enter Your Choice", timeout=10)

            chan.send(MENU_CHOICE + "\n")
            time.sleep(1)

            status_box["connected"] = True
            status_box["message"] = "Live"
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Connected. Streaming logs...")

            leftover = ""
            while True:
                if chan.closed or chan.exit_status_ready():
                    raise ConnectionError("SSH channel closed")
                if chan.recv_ready():
                    chunk = chan.recv(65535).decode(errors="ignore")
                    leftover += chunk
                    *complete_lines, leftover = leftover.split("\n")
                    for line in complete_lines:
                        process_log_line(line, feed, feed_lock)
                else:
                    time.sleep(0.3)

        except Exception as e:
            status_box["connected"] = False
            status_box["message"] = f"Disconnected ({e}) - retrying in {RECONNECT_DELAY}s"
            print(f"[{datetime.now().strftime('%H:%M:%S')}] syslog connection error: {e}")
            try:
                if client:
                    client.close()
            except Exception:
                pass
            time.sleep(RECONNECT_DELAY)


# -------------------- local web server --------------------
feed = {"next_id": 1, "lines": deque(maxlen=MAX_LINES)}
feed_lock = threading.Lock()
status_box = {"connected": False, "message": "Starting..."}
first_data_event = threading.Event()

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Syslog Live Dashboard</title>
<style>
  :root {
    --bg: #0b0f17; --panel: #121826; --border: #232c3d; --text: #e6ebf5;
    --muted: #8b96ab; --down: #ff4d5e; --up: #35d07f; --info: #5b84c4;
    --accent: #4aa8ff;
  }
  body.light {
    --bg: #f3f5f9; --panel: #ffffff; --border: #dde3ee; --text: #1a2233;
    --muted: #6b7486; --down: #d8303f; --up: #1f9d5c; --info: #2f6fb3;
    --accent: #1468c7;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font-family: 'Segoe UI', system-ui, sans-serif;
  }
  header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 14px 20px; border-bottom: 1px solid var(--border);
    background: var(--panel); position: sticky; top: 0; z-index: 5;
  }
  header h1 { font-size: 18px; margin: 0; }
  .status { font-size: 13px; color: var(--muted); display: flex; align-items: center; gap: 8px; }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: var(--muted); }
  .dot.live { background: var(--up); box-shadow: 0 0 8px var(--up); }
  .dot.down { background: var(--down); box-shadow: 0 0 8px var(--down); }
  .controls { display: flex; gap: 10px; align-items: center; }
  input[type=text] {
    background: var(--bg); border: 1px solid var(--border); color: var(--text);
    padding: 7px 10px; border-radius: 6px; font-size: 13px; width: 220px;
  }
  button {
    background: var(--panel); color: var(--text); border: 1px solid var(--border);
    padding: 7px 12px; border-radius: 6px; cursor: pointer; font-size: 13px;
  }
  button:hover { border-color: var(--accent); }
  main { padding: 16px 20px; max-width: 1400px; margin: 0 auto; }
  .row {
    display: grid; grid-template-columns: 90px 150px 140px 1fr 1.4fr;
    gap: 10px; padding: 9px 12px; border-left: 3px solid var(--border);
    background: var(--panel); border-radius: 6px; margin-bottom: 6px;
    font-size: 13px; align-items: center;
  }
  .row.down { border-left-color: var(--down); }
  .row.up { border-left-color: var(--up); }
  .row.info { border-left-color: var(--info); opacity: 0.85; }
  .badge { font-weight: 600; font-size: 11px; text-transform: uppercase; letter-spacing: .04em; }
  .badge.down { color: var(--down); }
  .badge.up { color: var(--up); }
  .badge.info { color: var(--info); }
  .pop { font-weight: 600; }
  .iface { color: var(--accent); font-family: Consolas, monospace; }
  .desc { color: var(--text); }
  .msg { color: var(--muted); font-family: Consolas, monospace; font-size: 12px; white-space: pre-wrap; }
  .time { color: var(--muted); font-family: Consolas, monospace; font-size: 12px; }
  .head-row {
    display: grid; grid-template-columns: 90px 150px 140px 1fr 1.4fr;
    gap: 10px; padding: 0 12px 6px 12px; font-size: 11px; color: var(--muted);
    text-transform: uppercase; letter-spacing: .05em;
  }
  .empty { text-align: center; color: var(--muted); padding: 40px; }
</style>
</head>
<body>
<header>
  <h1>Syslog Live Dashboard</h1>
  <div class="controls">
    <input type="text" id="search" placeholder="Filter by POP, interface, text...">
    <div class="status"><span class="dot" id="statusDot"></span><span id="statusText">Connecting...</span></div>
    <button onclick="toggleTheme()">Theme</button>
  </div>
</header>
<main>
  <div class="head-row">
    <div>Time</div><div>POP</div><div>Interface</div><div>Description</div><div>Message</div>
  </div>
  <div id="feed"><div class="empty">Waiting for logs...</div></div>
</main>
<script>
let lastId = 0;
let allLines = [];

function toggleTheme() {
  document.body.classList.toggle('light');
  try { localStorage.setItem('syslog-theme', document.body.classList.contains('light') ? 'light' : 'dark'); } catch(e) {}
}
try {
  if (localStorage.getItem('syslog-theme') === 'light') document.body.classList.add('light');
} catch(e) {}

function escapeHtml(s) {
  return (s || "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");
}

function render() {
  const q = document.getElementById('search').value.trim().toLowerCase();
  const feedEl = document.getElementById('feed');
  let rows = allLines;
  if (q) {
    rows = rows.filter(r =>
      (r.pop||'').toLowerCase().includes(q) ||
      (r.iface||'').toLowerCase().includes(q) ||
      (r.description||'').toLowerCase().includes(q) ||
      (r.message||'').toLowerCase().includes(q)
    );
  }
  if (rows.length === 0) {
    feedEl.innerHTML = '<div class="empty">No matching log lines</div>';
    return;
  }
  const html = rows.slice().reverse().map(r => `
    <div class="row ${r.status}">
      <div class="time">${escapeHtml(r.time)}</div>
      <div class="pop">${escapeHtml(r.pop)}</div>
      <div class="iface">${escapeHtml(r.iface)}</div>
      <div class="desc"><span class="badge ${r.status}">${r.status}</span> &nbsp;${escapeHtml(r.description)}</div>
      <div class="msg">${escapeHtml(r.message)}</div>
    </div>`).join('');
  feedEl.innerHTML = html;
}

async function poll() {
  try {
    const resp = await fetch('/data.json', {cache: 'no-store'});
    const data = await resp.json();
    allLines = data.lines;
    lastId = data.next_id;

    const dot = document.getElementById('statusDot');
    const text = document.getElementById('statusText');
    dot.className = 'dot ' + (data.connected ? 'live' : 'down');
    text.textContent = data.status_message;

    render();
  } catch (e) {
    document.getElementById('statusText').textContent = 'UI connection lost - retrying...';
  }
}

document.getElementById('search').addEventListener('input', render);
poll();
setInterval(poll, 2000);
</script>
</body>
</html>
"""


class QuietHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def handle_error(self, request, client_address):
        pass

    def do_GET(self):
        if self.path == "/" or self.path.startswith("/?"):
            body = DASHBOARD_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/data.json"):
            with feed_lock:
                lines = list(feed["lines"])
                next_id = feed["next_id"]
            payload = {
                "lines": lines,
                "next_id": next_id,
                "connected": status_box["connected"],
                "status_message": status_box["message"],
            }
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            first_data_event.set()
        else:
            self.send_response(404)
            self.end_headers()


class QuietThreadingHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


def main():
    print("=== Syslog Live Dashboard ===\n")
    init_orion_session()

    reader_thread = threading.Thread(
        target=syslog_reader_loop, args=(feed, feed_lock, status_box), daemon=True
    )
    reader_thread.start()

    server = QuietThreadingHTTPServer(("0.0.0.0", LOCAL_PORT), QuietHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    print(f"Dashboard chal raha hai: http://localhost:{LOCAL_PORT}/")
    webbrowser.open(f"http://localhost:{LOCAL_PORT}/")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nBand ho raha hai...")
        server.shutdown()


if __name__ == "__main__":
    main()
