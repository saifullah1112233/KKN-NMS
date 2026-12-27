"""
WAPDA WhatsApp Group Auto-Notifier Module
-----------------------------------------
Monitors all 29 CORE1 WAPDA (Power-MEDIA) sites and automatically sends:
  1. Instant DOWN alert (with Option A: -2 min on clock time / +2 min on duration)
  2. Every 1-Hour continuous DOWN update message
  3. Instant UP (Restored) alert for the specific WAPDA site that recovered
Uses a dedicated persistent Chrome/Edge profile via Chrome DevTools Protocol (CDP)
in pure Python stdlib so it works minimized in the background without touching
the user's mouse or keyboard.
"""

# Exact 29 WAPDA sites from the CORE1 map right-hand WAPDA column (top to bottom)
CORE1_WAPDA_SITES = {
    90: "CENTRAL PLAZA",
    11: "JAIN MANDIR",
    345: "NAWAB TOWN",
    3269: "BUSINESS ARCADE",
    3730: "GAJJUMATA",
    8202: "JEFF HEIGHTS",
    4450: "GHORY SHAH",
    7716: "SUNDER-INDUSTRIES",
    476: "DUBAI TOWN",
    3309: "ROYAL ARCADE",
    3693: "PARAGON",
    394: "LAHORE PLAZA",
    172: "WAHDAT ROAD",
    3952: "LIDHER",
    280: "KAREEM MARKET",
    4767: "SABZI MANDI",
    758: "ADA PLOT",
    4349: "MUGHULPURA",
    4640: "DEVIS",
    7454: "DAROGAWALA",
    7878: "SOYE-ASAL",
    5256: "AL-JANNAT-MALL",
    6830: "SHEIKHUPURA",
    7309: "FAISALABAD",
    7731: "SHAHKOM",
    8095: "GUJRANWALA",
    8146: "GOR",
    6440: "TOBA-TEK-SINGH",
    6649: "ATTOCK",
}

# Fallback POP node -> Site Name mapping so if any POP's POWER-MEDIA cable is moved
# to a new port/InterfaceID on CORE1 in Orion, it STILL keeps its exact site name automatically.
CORE1_WAPDA_NODE_TO_SITE = {
    "LHE-2396CP-M1": "CENTRAL PLAZA",
    "LHE-1727SC-M1": "JAIN MANDIR",
    "LHE-1503AS-M1": "NAWAB TOWN",
    "LHE-1504BA-M1": "BUSINESS ARCADE",
    "LHE-1505GM-M1": "GAJJUMATA",
    "LHE-1501JH-W1": "JEFF HEIGHTS",
    "LHE-1917GS-M1": "GHORY SHAH",
    "LHE-1523SI-W1": "SUNDER-INDUSTRIES",
    "LHE-1649DT-M1": "DUBAI TOWN",
    "LHE-1518RA-M1": "ROYAL ARCADE",
    "LHE-1511PG-W1": "PARAGON",
    "LHE-1515LP-M1": "LAHORE PLAZA",
    "LHE-1575ZC-M1": "WAHDAT ROAD",
    "LHE-1559RM-M1": "LIDHER",
    "LHE-1558KM-M1": "KAREEM MARKET",
    "LHE-1520AI-W1": "SABZI MANDI",
    "LHE-1661AP-W1": "ADA PLOT",
    "LHE-1509MP-M1": "MUGHULPURA",
    "LHE-1540MC-W1": "DEVIS",
    "LHE-2134DW-W1": "DAROGAWALA",
    "LHE-1521SA-M1": "SOYE-ASAL",
    "LHE-1507AM-M1": "AL-JANNAT-MALL",
    "SHK-1501NT-W1": "SHEIKHUPURA",
    "FSD-1504DG-W1": "FAISALABAD",
    "SHAHCOM-SW": "SHAHKOM",
    "GUJ-MIKROTIK": "GUJRANWALA",
    "GOR-PHASE-IX": "GOR",
    "TOBA-TEK-SING-MK": "TOBA-TEK-SINGH",
    "KKN-ATTOCK-MT": "ATTOCK",
}

_CORE1_WAPDA_DYNAMIC_RE = re.compile(r"\b(?:power[-_ ]?media|powr[-_ ]?media|wapda)\b", re.IGNORECASE)

WHATSAPP_CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "whatsapp_config.json")
WHATSAPP_PROFILE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "whatsapp_chrome_profile")
WHATSAPP_CDP_PORT = 9229
WHATSAPP_REPEAT_SEC = 3600  # 1 hour repeat update for continuously down WAPDA
WHATSAPP_NMS_OFFSET_MIN = 2  # Option A: NMS shows 2 min late -> clock -2m, duration +2m

_wa_lock = threading.Lock()
_wa_config = {
    "enabled": True,
    "group_name": "Wapda Update Testing",
}
_wa_initialized = False
_wa_active_down = {}   # iid (int) -> {"site", "pop", "adj_down_dt", "last_sent_ts", "hours_sent"}
_wa_queue = []         # list of {"id", "site", "kind", "text", "queued_at"}
_wa_history = []       # newest first: [{"time", "site", "kind", "status", "text", "error"}]
_wa_browser_status = {
    "state": "standby",  # standby | launching | qr_wait | ready | sending | user_typing | error
    "detail": "Ready (Auto-launches WhatsApp Web when needed)",
    "updated_at": "-",
}
_wa_was_logged_in = False
_wa_last_logout_toast_ts = 0.0


def _notify_whatsapp_logout_if_needed():
    global _wa_last_logout_toast_ts
    now_ts = time.time()
    # Alert via Windows Toast at most once every 5 minutes while logged out
    if (now_ts - _wa_last_logout_toast_ts) >= 300:
        _wa_last_logout_toast_ts = now_ts
        try:
            notify(
                "⚠️ WhatsApp Logged Out — QR Scan Required",
                "WAPDA Auto-Notifier: WhatsApp Web has been logged out.\nOpen the WhatsApp window from the dashboard and scan the QR code.",
                sound="down",
            )
        except Exception:
            pass


def load_whatsapp_config():
    global _wa_config
    if os.path.exists(WHATSAPP_CONFIG_FILE):
        try:
            with open(WHATSAPP_CONFIG_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                if "enabled" in raw:
                    _wa_config["enabled"] = bool(raw["enabled"])
                if raw.get("group_name"):
                    _wa_config["group_name"] = str(raw["group_name"]).strip()
        except Exception:
            pass


def save_whatsapp_config(enabled=None, group_name=None):
    with _wa_lock:
        if enabled is not None:
            _wa_config["enabled"] = bool(enabled)
        if group_name is not None and str(group_name).strip():
            _wa_config["group_name"] = str(group_name).strip()
        cfg_copy = dict(_wa_config)
    try:
        with open(WHATSAPP_CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg_copy, f, indent=2)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "config": cfg_copy, "status": get_whatsapp_status_summary()}


def resolve_core1_wapda_site(iid, map_name=None, raw_name=None, pop_name=None):
    """Resolves the canonical WAPDA site name for any known CORE1 WAPDA InterfaceID,
    and automatically catches any new or port-changed POWER-MEDIA/WAPDA interface on CORE1."""
    site = CORE1_WAPDA_SITES.get(iid)
    if site:
        return site
    if (map_name or "").strip().upper() == "CORE1" and _CORE1_WAPDA_DYNAMIC_RE.search(raw_name or ""):
        pop_key = (pop_name or "").strip().upper()
        if pop_key in CORE1_WAPDA_NODE_TO_SITE:
            return CORE1_WAPDA_NODE_TO_SITE[pop_key]
        return (pop_name or "").strip() or f"CORE1-{iid}"
    return None


def format_core1_wapda_item_name(iid, raw_name, map_name=None, pop_name=None):
    """Formats any CORE1 WAPDA interface (known 29 + any future/port-changed POWER-MEDIA) with its proper site name."""
    site = resolve_core1_wapda_site(iid, map_name=map_name, raw_name=raw_name, pop_name=pop_name)
    if not site:
        return raw_name
    if site.lower() in (raw_name or "").lower():
        return raw_name
    return f"WAPDA · {site} ({raw_name})"


def _fmt_wa_clock(dt):
    return dt.strftime("%I:%M %p")


def _fmt_wa_dur(seconds):
    seconds = max(0, int(seconds))
    mins = seconds // 60
    if mins < 60:
        return f"{max(1, mins)}m"
    hrs = mins // 60
    rem_m = mins % 60
    return f"{hrs}h {rem_m}m"


def _set_wa_status(state, detail):
    with _wa_lock:
        _wa_browser_status["state"] = state
        _wa_browser_status["detail"] = detail
        _wa_browser_status["updated_at"] = datetime.now().strftime("%H:%M:%S")


def enqueue_whatsapp_message(site, kind, text):
    with _wa_lock:
        _wa_queue.append({
            "site": site,
            "kind": kind,
            "text": text,
            "queued_at": datetime.now().strftime("%H:%M:%S"),
        })


def get_whatsapp_status_summary():
    with _wa_lock:
        active_list = []
        now = datetime.now()
        summary_lines = ["⚡ *CURRENT DOWN WAPDA SUMMARY*"]
        for idx, (iid, info) in enumerate(sorted(_wa_active_down.items(), key=lambda kv: kv[1]["adj_down_dt"], reverse=True), start=1):
            adj_dt = info["adj_down_dt"]
            dur_sec = max(120, int((now - adj_dt).total_seconds()))
            next_in_sec = max(0, int(WHATSAPP_REPEAT_SEC - (time.time() - info["last_sent_ts"])))
            dur_str = _fmt_wa_dur(dur_sec)
            down_time_str = _fmt_wa_clock(adj_dt)
            down_full_str = _fmt_wa_time_full(adj_dt, now)
            hr_sent = info["hours_sent"]
            if hr_sent > 0:
                copy_msg = (
                    f"⏳ *WAPDA UPDATE ({hr_sent}h+): {info['site']}*\n"
                    f"Status: Still DOWN\n"
                    f"POP: {info['pop']}\n"
                    f"Down Since: {down_time_str}\n"
                    f"Total Duration: {dur_str}"
                )
            else:
                copy_msg = (
                    f"🔴 *WAPDA DOWN: {info['site']}*\n"
                    f"POP: {info['pop']}\n"
                    f"Down Time: {down_time_str}\n"
                    f"Duration: {dur_str}"
                )
            summary_lines.append(
                f"{idx}. *{info['site']}* ({info['pop']}) — Down: {down_full_str} ({dur_str})"
            )
            active_list.append({
                "iid": iid,
                "site": info["site"],
                "pop": info["pop"],
                "down_time_str": down_time_str,
                "duration_str": dur_str,
                "hours_sent": hr_sent,
                "next_update_min": max(1, (next_in_sec + 59) // 60),
                "copy_text": copy_msg,
            })
        queued_list = list(_wa_queue)
        return {
            "enabled": _wa_config["enabled"],
            "group_name": _wa_config["group_name"],
            "state": _wa_browser_status["state"],
            "detail": _wa_browser_status["detail"],
            "updated_at": _wa_browser_status["updated_at"],
            "queue_len": len(_wa_queue),
            "queued_messages": queued_list,
            "active_wapda_down_count": len(active_list),
            "active_wapda_down": active_list,
            "all_down_copy_text": "\n".join(summary_lines) if active_list else "",
            "history": list(_wa_history[:30]),
        }


def process_wapda_whatsapp_cycle(down_items):
    """Called every poll cycle from poll_loop(). Tracks all 29 CORE1 WAPDA sites:
      - Instant DOWN message (Option A: clock -2m, duration +2m)
      - Every 1 Hour continuous DOWN update message
      - Instant UP / Restored message for the specific WAPDA site that recovered."""
    global _wa_initialized
    now_dt = datetime.now()
    now_ts = time.time()

    # Collect currently down WAPDA sites from CORE1 (or any map containing those 29 InterfaceIDs)
    current_wapda = {}  # iid -> (site_name, pop_name, since_dt, is_ignored)
    with notes_lock:
        notes_snap = dict(incident_notes)

    for map_name, name, netobj_id, pop_name, since_dt in down_items:
        if not isinstance(netobj_id, str) or not netobj_id.startswith("I:") or not netobj_id[2:].isdigit():
            continue
        iid = int(netobj_id[2:])
        site_name = resolve_core1_wapda_site(iid, map_name=map_name, raw_name=name, pop_name=pop_name)
        if not site_name:
            continue
        st = (notes_snap.get(netobj_id) or {}).get("status", "")
        current_wapda[iid] = (site_name, pop_name or "-", since_dt, st == "ignored")

    with _wa_lock:
        enabled = _wa_config["enabled"]
        if not _wa_initialized:
            # First poll after script startup: register existing down WAPDAs without spamming instant down messages,
            # and start their 1-hour update timers (and they will alert immediately when restored!)
            for iid, (site_name, pop_name, since_dt, is_ign) in current_wapda.items():
                if is_ign:
                    continue
                _wa_active_down[iid] = {
                    "site": site_name,
                    "pop": pop_name,
                    "adj_down_dt": since_dt - timedelta(minutes=WHATSAPP_NMS_OFFSET_MIN),
                    "last_sent_ts": now_ts,
                    "hours_sent": 0,
                }
            _wa_initialized = True
            return

    # 1. Check newly DOWN WAPDA sites & 1-Hour continuous updates
    for iid, (site_name, pop_name, since_dt, is_ign) in current_wapda.items():
        if is_ign:
            with _wa_lock:
                _wa_active_down.pop(iid, None)
            continue

        adj_down_dt = since_dt - timedelta(minutes=WHATSAPP_NMS_OFFSET_MIN)
        with _wa_lock:
            existing = _wa_active_down.get(iid)

        if existing is None:
            with _wa_lock:
                _wa_active_down[iid] = {
                    "site": site_name,
                    "pop": pop_name,
                    "adj_down_dt": adj_down_dt,
                    "last_sent_ts": now_ts,
                    "hours_sent": 0,
                }
            if enabled:
                dur_sec = max(120, int((now_dt - adj_down_dt).total_seconds()))
                msg = (
                    f"🔴 *WAPDA DOWN: {site_name}*\n"
                    f"POP: {pop_name}\n"
                    f"Down Time: {_fmt_wa_clock(adj_down_dt)}\n"
                    f"Duration: {_fmt_wa_dur(dur_sec)}"
                )
                enqueue_whatsapp_message(site_name, "DOWN", msg)
        else:
            # Keep adj_down_dt updated if user synced exact switch flap time
            with _wa_lock:
                existing["adj_down_dt"] = adj_down_dt
                elapsed_since_last = now_ts - existing["last_sent_ts"]
                if elapsed_since_last >= WHATSAPP_REPEAT_SEC:
                    existing["last_sent_ts"] = now_ts
                    existing["hours_sent"] += 1
                    hr_num = existing["hours_sent"]
                else:
                    hr_num = 0
            if hr_num > 0 and enabled:
                dur_sec = max(120, int((now_dt - adj_down_dt).total_seconds()))
                msg = (
                    f"⏳ *WAPDA UPDATE ({hr_num}h+): {site_name}*\n"
                    f"Status: Still DOWN\n"
                    f"POP: {pop_name}\n"
                    f"Down Since: {_fmt_wa_clock(adj_down_dt)}\n"
                    f"Total Duration: {_fmt_wa_dur(dur_sec)}"
                )
                enqueue_whatsapp_message(site_name, f"{hr_num}H UPDATE", msg)

    # 2. Check RESTORED (UP) WAPDA sites
    with _wa_lock:
        tracked_iids = list(_wa_active_down.keys())

    for iid in tracked_iids:
        if iid not in current_wapda:
            with _wa_lock:
                info = _wa_active_down.pop(iid, None)
            if info and enabled:
                adj_down_dt = info["adj_down_dt"]
                dur_sec = max(120, int((now_dt - adj_down_dt).total_seconds()))
                msg = (
                    f"🟢 *WAPDA RESTORED (UP): {info['site']}*\n"
                    f"POP: {info['pop']}\n"
                    f"Down Time: {_fmt_wa_time_full(adj_down_dt, now_dt)}\n"
                    f"Up Time: {_fmt_wa_clock(now_dt)}\n"
                    f"Total Down Duration: {_fmt_wa_dur(dur_sec)}"
                )
                enqueue_whatsapp_message(info["site"], "RESTORED", msg)


def _fmt_wa_time_full(dt, ref_now):
    if dt.date() != ref_now.date():
        return dt.strftime("%I:%M %p (%d-%b)")
    return dt.strftime("%I:%M %p")


def clear_whatsapp_queue():
    """Clears pending queued WhatsApp messages (useful after the user manually copied and sent them while logged out)."""
    with _wa_lock:
        cleared = len(_wa_queue)
        _wa_queue.clear()
    return {"ok": True, "cleared": cleared, "status": get_whatsapp_status_summary()}


def send_current_down_wapdas_now():
    """Manually pushes all currently down (non-ignored) WAPDA sites to the WhatsApp group."""
    now_dt = datetime.now()
    with _wa_lock:
        items = list(_wa_active_down.values())
    if not items:
        return {"ok": False, "error": "No active (non-ignored) WAPDA sites are currently down."}
    lines = ["⚡ *CURRENT DOWN WAPDA SUMMARY*"]
    for idx, info in enumerate(sorted(items, key=lambda x: x["adj_down_dt"], reverse=True), start=1):
        adj_dt = info["adj_down_dt"]
        dur_sec = max(120, int((now_dt - adj_dt).total_seconds()))
        lines.append(
            f"{idx}. *{info['site']}* ({info['pop']}) — Down: {_fmt_wa_time_full(adj_dt, now_dt)} ({_fmt_wa_dur(dur_sec)})"
        )
    enqueue_whatsapp_message("ALL DOWN WAPDAs", "SUMMARY", "\n".join(lines))
    return {"ok": True, "queued": len(items)}


# ---------- Pure-Python Chrome DevTools Protocol (CDP) WhatsApp Web Driver ----------

import socket
import base64
import hashlib


def _find_browser_exe():
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return None


def _get_cdp_whatsapp_tab():
    """Returns the CDP target dict for web.whatsapp.com if Chrome is listening on WHATSAPP_CDP_PORT."""
    try:
        r = requests.get(f"http://127.0.0.1:{WHATSAPP_CDP_PORT}/json", timeout=2)
        if r.status_code != 200:
            return None
        tabs = r.json()
        for t in tabs:
            if t.get("type") == "page" and "web.whatsapp.com" in (t.get("url") or ""):
                return t
        for t in tabs:
            if t.get("type") == "page":
                return t
    except Exception:
        return None
    return None


def ensure_whatsapp_browser_open():
    """Launches the dedicated persistent Chrome/Edge window for WhatsApp Web if not already open."""
    tab = _get_cdp_whatsapp_tab()
    if tab and tab.get("webSocketDebuggerUrl"):
        return True, None
    exe = _find_browser_exe()
    if not exe:
        _set_wa_status("error", "Chrome or Edge browser executable not found")
        return False, "Chrome/Edge browser executable not found"
    os.makedirs(WHATSAPP_PROFILE_DIR, exist_ok=True)
    _set_wa_status("launching", "Launching WhatsApp Web Chrome window...")
    try:
        subprocess.Popen(
            [
                exe,
                f"--remote-debugging-port={WHATSAPP_CDP_PORT}",
                "--remote-allow-origins=*",
                f"--user-data-dir={WHATSAPP_PROFILE_DIR}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-timer-throttling",
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
                "https://web.whatsapp.com",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        _set_wa_status("error", f"Browser launch failed: {e}")
        return False, str(e)

    for _ in range(25):
        time.sleep(0.5)
        tab = _get_cdp_whatsapp_tab()
        if tab and tab.get("webSocketDebuggerUrl"):
            return True, None
    _set_wa_status("error", "Failed to start WhatsApp Chrome window (port 9229)")
    return False, "Timeout waiting for Chrome CDP port 9229"


class _CdpConnection:
    """Minimal pure-Python stdlib WebSocket client for localhost Chrome DevTools Protocol."""
    def __init__(self, ws_url, timeout=15):
        p = urllib.parse.urlparse(ws_url)
        host = p.hostname or "127.0.0.1"
        port = p.port or WHATSAPP_CDP_PORT
        path = p.path or "/"
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP WebSocket handshake closed")
            resp += chunk
        self._buf = resp.split(b"\r\n\r\n", 1)[1]
        self._msg_id = 0

    def _read_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("CDP WebSocket closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _recv_frame(self):
        hdr = self._read_exact(2)
        opcode = hdr[0] & 0x0F
        masked = (hdr[1] & 0x80) != 0
        length = hdr[1] & 0x7F
        if length == 126:
            length = struct.unpack(">H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._read_exact(8))[0]
        mask_key = self._read_exact(4) if masked else b""
        payload = self._read_exact(length)
        if masked:
            payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        return opcode, payload

    def _send_text(self, text):
        data = text.encode("utf-8")
        mask_key = os.urandom(4)
        header = bytearray([0x81])
        n = len(data)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack(">H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack(">Q", n))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def call(self, method, params=None):
        self._msg_id += 1
        mid = self._msg_id
        payload = json.dumps({"id": mid, "method": method, "params": params or {}})
        self._send_text(payload)
        while True:
            opcode, data = self._recv_frame()
            if opcode == 0x8:
                raise ConnectionError("CDP closed frame")
            if opcode == 0x9:
                # Ping -> Pong
                continue
            if opcode == 0x1:
                msg = json.loads(data.decode("utf-8", errors="ignore"))
                if msg.get("id") == mid:
                    if "error" in msg:
                        raise RuntimeError(str(msg["error"]))
                    return msg.get("result")

    def eval_js(self, expr):
        res = self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
        if not res:
            return None
        return (res.get("result") or {}).get("value")

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


def _cdp_mouse_click_xy(cdp, x, y):
    """Fires a real, trusted hardware mouse click via CDP at (x, y) viewport coordinates."""
    x = int(round(x))
    y = int(round(y))
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
    cdp.call("Input.dispatchMouseEvent", {
        "type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1,
    })
    time.sleep(0.04)
    cdp.call("Input.dispatchMouseEvent", {
        "type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1,
    })


def _is_target_group_open_in_main(cdp, group_name):
    """Strictly verifies that:
    1. The currently open chat in #main header is EXACTLY `group_name`.
    2. The compose box in #main footer specifically says 'Type a message to <group_name>' (if aria-label includes chat name)
       or belongs to #main where the primary header title is strictly `group_name`.
    Prevents EVER typing or sending a message into the wrong group/chat."""
    grp_json = json.dumps(group_name)
    res = cdp.eval_js(f"""
        (function() {{
            var target = {grp_json}.trim().toLowerCase();
            if (!target) return {{ match: false, current: '' }};
            var mainEl = document.querySelector('#main');
            var mainHdr = document.querySelector('#main header');
            if (!mainEl || !mainHdr) return {{ match: false, current: '' }};

            // 1. Primary title in #main header: first non-empty span[title] or span[dir="auto"]
            //    (excluding participant subtitles like "You, Ali, ..." which come after the first title span)
            var titleSpans = mainHdr.querySelectorAll('span[title], span[dir="auto"]');
            var primaryTitle = '';
            for (var i = 0; i < titleSpans.length; i++) {{
                var t = (titleSpans[i].getAttribute('title') || titleSpans[i].textContent || '').trim();
                if (!t) continue;
                // Ignore status/subtitle lines like "click here for group info"
                if (t.toLowerCase().indexOf('click here for') >= 0) continue;
                primaryTitle = t;
                break;
            }}
            if (!primaryTitle || primaryTitle.toLowerCase() !== target) {{
                return {{ match: false, current: primaryTitle || '' }};
            }}

            // 2. Also verify #main footer compose box exists inside the same #main container
            var box = mainEl.querySelector('footer div[contenteditable="true"]');
            if (!box) return {{ match: false, current: primaryTitle }};

            return {{ match: true, current: primaryTitle }};
        }})()
    """)
    if isinstance(res, dict):
        return bool(res.get("match")), (res.get("current") or "")
    return False, ""


def _find_chat_row_coords_in_side(cdp, group_name):
    """Finds the exact (x, y) viewport center of the chat row matching `group_name` in #pane-side.
    STRICTLY skips message search result rows where `group_name` only appears inside a message snippet."""
    grp_json = json.dumps(group_name)
    return cdp.eval_js(f"""
        (function() {{
            var target = {grp_json}.trim().toLowerCase();
            var rows = document.querySelectorAll('#pane-side [role="listitem"], #pane-side [role="row"]');
            var bestRow = null;
            var bestSpan = null;
            for (var i = 0; i < rows.length; i++) {{
                var row = rows[i];
                // The first span[title] inside a chat row is always the Chat/Group Title (not the message preview)
                var titleSpan = row.querySelector('span[title]');
                if (!titleSpan) continue;
                var st = (titleSpan.getAttribute('title') || titleSpan.textContent || '').trim().toLowerCase();
                if (st === target) {{
                    bestRow = row;
                    bestSpan = titleSpan;
                    break;
                }}
            }}
            if (!bestSpan) {{
                // Fallback if role="listitem" is not used by this WhatsApp build
                var spans = document.querySelectorAll('#pane-side span[title]');
                for (var j = 0; j < spans.length; j++) {{
                    var s = (spans[j].getAttribute('title') || '').trim().toLowerCase();
                    if (s === target) {{
                        bestSpan = spans[j];
                        bestRow = bestSpan.closest('[role="listitem"]') || bestSpan.closest('[role="row"]') || bestSpan.closest('div[tabindex]') || bestSpan;
                        break;
                    }}
                }}
            }}
            if (!bestSpan || !bestRow) return null;
            bestRow.scrollIntoView({{ block: 'center', inline: 'nearest' }});
            var r = bestRow.getBoundingClientRect();
            if (!r || r.width < 5 || r.height < 5) r = bestSpan.getBoundingClientRect();
            return {{ x: r.left + Math.min(110, r.width / 2), y: r.top + (r.height / 2) }};
        }})()
    """)


def _wipe_compose_box_if_any(cdp):
    """Immediately clears any text inside #main footer compose box so nothing is ever left or sent in the wrong chat."""
    cdp.eval_js("""
        (function() {
            var box = document.querySelector('#main footer div[contenteditable="true"]');
            if (box) {
                box.focus();
                document.execCommand('selectAll', false, null);
                document.execCommand('delete', false, null);
            }
        })()
    """)


def _cdp_send_to_group(group_name, message_text):
    """Drives WhatsApp Web via CDP to select `group_name` and send `message_text` with strict header verification."""
    global _wa_was_logged_in, _wa_last_logout_toast_ts
    ok, err = ensure_whatsapp_browser_open()
    if not ok:
        return False, err

    tab = _get_cdp_whatsapp_tab()
    if not tab or not tab.get("webSocketDebuggerUrl"):
        return False, "WhatsApp Web tab not found"

    cdp = _CdpConnection(tab["webSocketDebuggerUrl"], timeout=20)
    try:
        url_now = cdp.eval_js("location.href") or ""
        if "web.whatsapp.com" not in url_now:
            cdp.call("Page.navigate", {"url": "https://web.whatsapp.com"})
            time.sleep(3)

        # Wait up to 25s for WhatsApp Web chat pane (#side) to be ready
        state = "loading"
        for _ in range(25):
            state = cdp.eval_js("""
                (function() {
                    if (document.querySelector('#side') || document.querySelector('#pane-side')) return 'logged_in';
                    if (document.querySelector('canvas') || document.body.innerText.indexOf('Use WhatsApp on your computer') >= 0 || document.body.innerText.indexOf('Log into WhatsApp Web') >= 0) return 'qr_code';
                    return 'loading';
                })()
            """)
            if state == "logged_in":
                _wa_was_logged_in = True
                _wa_last_logout_toast_ts = 0.0
                break
            if state == "qr_code":
                _set_wa_status("qr_wait", "⚠️ WhatsApp Logged Out / QR Scan Pending — Scan QR code in Chrome window")
                _notify_whatsapp_logout_if_needed()
            time.sleep(1.0)

        if state != "logged_in":
            if state == "qr_code":
                return False, "⚠️ WhatsApp Logged Out — Please scan the QR code in the open Chrome window"
            return False, "WhatsApp Web is currently loading (will auto-retry in 10s)"

        # TYPING PROTECTION: If a user is currently typing an unsent draft in any chat or typing in the search box,
        # wait up to 10 seconds for them to finish pressing Enter; if still typing, pause and retry in 8s
        for _ in range(5):
            typing_state = cdp.eval_js("""
                (function() {
                    var box = document.querySelector('#main footer div[contenteditable="true"]') ||
                              document.querySelector('div[contenteditable="true"][data-tab="10"]');
                    if (box && (box.textContent || '').trim().length > 0) {
                        return 'draft_in_compose';
                    }
                    var sb = document.querySelector('#side div[contenteditable="true"]') ||
                             document.querySelector('div[contenteditable="true"][data-tab="3"]') ||
                             document.querySelector('#side input');
                    if (sb && document.activeElement === sb && ((sb.value || sb.textContent || '').trim().length > 0)) {
                        return 'typing_in_search';
                    }
                    return 'free';
                })()
            """)
            if typing_state == "free":
                break
            _set_wa_status("user_typing", "User is typing in WhatsApp — pausing auto-send to preserve draft...")
            time.sleep(2.0)

        if typing_state != "free":
            return False, "User is currently typing in WhatsApp — message will auto-send once draft is cleared"

        _set_wa_status("sending", f"Opening group '{group_name}'...")

        # Step 1: Check if target group is ALREADY the active chat in #main header
        is_open, cur_chat = _is_target_group_open_in_main(cdp, group_name)

        # Step 2: If not open, try clicking it directly in #pane-side using a real trusted CDP mouse click
        if not is_open:
            coords = _find_chat_row_coords_in_side(cdp, group_name)
            if isinstance(coords, dict) and coords.get("x") and coords.get("y"):
                _cdp_mouse_click_xy(cdp, coords["x"], coords["y"])
                for _ in range(8):
                    time.sleep(0.25)
                    is_open, cur_chat = _is_target_group_open_in_main(cdp, group_name)
                    if is_open:
                        break

        # Step 3: If still not open, search for `group_name` in #side search bar and click the matching row
        if not is_open:
            sb_coords = cdp.eval_js("""
                (function() {
                    var backBtn = document.querySelector('#side button[aria-label="Cancel search"]') ||
                                  document.querySelector('#side span[data-icon="x-alt"]') ||
                                  document.querySelector('#side span[data-icon="back"]');
                    if (backBtn) {
                        var b = backBtn.closest('button') || backBtn;
                        b.click();
                    }
                    var sb = document.querySelector('#side div[contenteditable="true"]') ||
                             document.querySelector('div[contenteditable="true"][data-tab="3"]') ||
                             document.querySelector('#side input') ||
                             document.querySelector('#side [role="textbox"]');
                    if (!sb) return null;
                    var r = sb.getBoundingClientRect();
                    return { x: r.left + Math.min(80, r.width / 2), y: r.top + (r.height / 2) };
                })()
            """)
            if not isinstance(sb_coords, dict):
                return False, "WhatsApp search box not found"

            _cdp_mouse_click_xy(cdp, sb_coords["x"], sb_coords["y"])
            time.sleep(0.2)
            # Select all & delete any old text in search box
            cdp.eval_js("""
                (function() {
                    var sb = document.querySelector('#side div[contenteditable="true"]') ||
                             document.querySelector('div[contenteditable="true"][data-tab="3"]') ||
                             document.querySelector('#side input') ||
                             document.querySelector('#side [role="textbox"]');
                    if (sb) {
                        sb.focus();
                        if (sb.tagName === 'INPUT') {
                            sb.value = '';
                            sb.dispatchEvent(new Event('input', { bubbles: true }));
                        } else {
                            document.execCommand('selectAll', false, null);
                            document.execCommand('delete', false, null);
                        }
                    }
                })()
            """)
            time.sleep(0.15)
            cdp.call("Input.insertText", {"text": group_name})
            time.sleep(1.3)

            coords = _find_chat_row_coords_in_side(cdp, group_name)
            if isinstance(coords, dict) and coords.get("x") and coords.get("y"):
                _cdp_mouse_click_xy(cdp, coords["x"], coords["y"])
            # NOTE: We NEVER blindly press 'Enter' in the search box if exact row coords are not found,
            # because pressing Enter when no exact match exists could open whatever top chat appears in search!

            for _ in range(10):
                time.sleep(0.25)
                is_open, cur_chat = _is_target_group_open_in_main(cdp, group_name)
                if is_open:
                    break

        # IRONCLAD SAFETY LOCK #1 (Before focusing message box):
        # Never focus #main footer or type a single character unless #main header primary title === group_name!
        is_open, cur_chat = _is_target_group_open_in_main(cdp, group_name)
        if not is_open:
            return False, f"Safety Lock #1: Could not open target group '{group_name}' (active chat is '{cur_chat or 'none'}') — blocked to prevent wrong-group send"

        # Step 4: Click and focus the message input box strictly inside #main footer (never outside #main)
        box_coords = cdp.eval_js("""
            (function() {
                var box = document.querySelector('#main footer div[contenteditable="true"]');
                if (!box) return null;
                box.focus();
                var r = box.getBoundingClientRect();
                return { x: r.left + Math.min(100, r.width / 2), y: r.top + (r.height / 2) };
            })()
        """)
        if not isinstance(box_coords, dict):
            return False, f"Compose box for group '{group_name}' not found"

        _cdp_mouse_click_xy(cdp, box_coords["x"], box_coords["y"])
        time.sleep(0.12)

        # IRONCLAD SAFETY LOCK #2 (After clicking compose box, before clearing/typing):
        is_open_after_focus, cur_chat_after_focus = _is_target_group_open_in_main(cdp, group_name)
        if not is_open_after_focus:
            return False, f"Safety Lock #2: Active chat changed to '{cur_chat_after_focus}' during focus — typing aborted"

        _wipe_compose_box_if_any(cdp)
        time.sleep(0.12)

        lines = message_text.split("\n")
        for idx, line in enumerate(lines):
            # IRONCLAD SAFETY LOCK #3 (Before typing EVERY single line):
            # Verify #main header is STILL `group_name` and document.activeElement is STILL inside #main footer!
            ok_line, cur_line_chat = _is_target_group_open_in_main(cdp, group_name)
            if not ok_line:
                _wipe_compose_box_if_any(cdp)
                return False, f"Safety Lock #3: Active chat switched during typing ('{cur_line_chat}') — text cleared and send aborted"

            focus_ok = cdp.eval_js("""
                (function() {
                    var box = document.querySelector('#main footer div[contenteditable="true"]');
                    if (!box) return false;
                    if (document.activeElement !== box && !box.contains(document.activeElement)) {
                        box.focus();
                    }
                    return (document.activeElement === box || box.contains(document.activeElement));
                })()
            """)
            if not focus_ok:
                return False, "Safety Lock #3: Message compose box lost focus — typing aborted"

            if line:
                cdp.call("Input.insertText", {"text": line})
            if idx < len(lines) - 1:
                cdp.call("Input.dispatchKeyEvent", {
                    "type": "keyDown", "key": "Enter", "code": "Enter",
                    "windowsVirtualKeyCode": 13, "modifiers": 8,  # Shift+Enter for newline
                })
                cdp.call("Input.dispatchKeyEvent", {
                    "type": "keyUp", "key": "Enter", "code": "Enter",
                    "windowsVirtualKeyCode": 13, "modifiers": 8,
                })
                time.sleep(0.04)

        time.sleep(0.15)

        # IRONCLAD SAFETY LOCK #4 (Atomic single-JS verification + Send button click):
        # We NEVER send a raw keyboard 'Enter' to send the message!
        # Instead, inside ONE atomic synchronous JS execution, we verify `#main header` primary title === group_name
        # AND click the Send button (`#main footer button[aria-label="Send"]` / `span[data-icon="send"]`) in the same microsecond.
        grp_json = json.dumps(group_name)
        send_res = cdp.eval_js(f"""
            (function() {{
                var target = {grp_json}.trim().toLowerCase();
                var mainHdr = document.querySelector('#main header');
                if (!mainHdr) return {{ sent: false, reason: 'no_header' }};
                var titleSpans = mainHdr.querySelectorAll('span[title], span[dir="auto"]');
                var primaryTitle = '';
                for (var i = 0; i < titleSpans.length; i++) {{
                    var t = (titleSpans[i].getAttribute('title') || titleSpans[i].textContent || '').trim();
                    if (!t) continue;
                    if (t.toLowerCase().indexOf('click here for') >= 0) continue;
                    primaryTitle = t;
                    break;
                }}
                if (!primaryTitle || primaryTitle.toLowerCase() !== target) {{
                    // Chat changed! Immediately wipe the compose box and abort!
                    var box = document.querySelector('#main footer div[contenteditable="true"]');
                    if (box) {{
                        box.focus();
                        document.execCommand('selectAll', false, null);
                        document.execCommand('delete', false, null);
                    }}
                    return {{ sent: false, reason: 'wrong_chat:' + primaryTitle }};
                }}

                var btn = document.querySelector('#main footer button[aria-label="Send"]') ||
                          document.querySelector('#main footer span[data-icon="send"]') ||
                          document.querySelector('#main footer span[data-icon="wds-ic-send-filled"]');
                if (!btn) {{
                    return {{ sent: false, reason: 'send_button_not_found' }};
                }}
                var clickTarget = btn.closest('button') || btn;
                clickTarget.click();
                return {{ sent: true, chat: primaryTitle }};
            }})()
        """)
        if not isinstance(send_res, dict) or not send_res.get("sent"):
            reason = (send_res or {}).get("reason", "unknown") if isinstance(send_res, dict) else "unknown"
            _wipe_compose_box_if_any(cdp)
            return False, f"Safety Lock #4: Send blocked ({reason})"

        time.sleep(0.4)
        _set_wa_status("ready", f"Connected & Sent strictly to '{group_name}'")
        return True, None
    except Exception as e:
        _set_wa_status("error", f"Send error: {str(e)[:90]}")
        return False, str(e)
    finally:
        cdp.close()


def _cdp_check_login_health():
    """Lightweight periodic check (when Chrome tab is open) to detect if someone logged out WhatsApp from phone."""
    global _wa_was_logged_in, _wa_last_logout_toast_ts
    tab = _get_cdp_whatsapp_tab()
    if not tab or not tab.get("webSocketDebuggerUrl"):
        return
    cdp = None
    try:
        cdp = _CdpConnection(tab["webSocketDebuggerUrl"], timeout=5)
        state = cdp.eval_js("""
            (function() {
                if (document.querySelector('#side') || document.querySelector('#pane-side')) return 'logged_in';
                if (document.querySelector('canvas') || document.body.innerText.indexOf('Use WhatsApp on your computer') >= 0 || document.body.innerText.indexOf('Log into WhatsApp Web') >= 0) return 'qr_code';
                return 'loading';
            })()
        """)
        if state == "logged_in":
            _wa_was_logged_in = True
            _wa_last_logout_toast_ts = 0.0
            with _wa_lock:
                if _wa_browser_status["state"] in ("qr_wait", "standby", "launching"):
                    _wa_browser_status["state"] = "ready"
                    _wa_browser_status["detail"] = f"WhatsApp Connected (Group: {_wa_config['group_name']})"
                    _wa_browser_status["updated_at"] = datetime.now().strftime("%H:%M:%S")
        elif state == "qr_code":
            _set_wa_status("qr_wait", "⚠️ WhatsApp Logged Out / QR Scan Pending — Scan QR code in Chrome window")
            if _wa_was_logged_in:
                _notify_whatsapp_logout_if_needed()
    except Exception:
        pass
    finally:
        if cdp:
            cdp.close()


def whatsapp_worker_loop():
    """Background daemon that drains `_wa_queue`, sends messages, and monitors login/logout health."""
    load_whatsapp_config()
    first_poll_done.wait(timeout=35)
    last_health_ts = 0.0
    while True:
        item = None
        with _wa_lock:
            if _wa_queue:
                item = _wa_queue[0]
            grp = _wa_config["group_name"]

        if item is not None:
            ok, err = _cdp_send_to_group(grp, item["text"])
            with _wa_lock:
                if ok:
                    _wa_queue.pop(0)
                    _wa_history.insert(0, {
                        "time": datetime.now().strftime("%H:%M:%S"),
                        "site": item["site"],
                        "kind": item["kind"],
                        "status": "SENT",
                        "text": item["text"],
                        "error": "",
                    })
                    del _wa_history[40:]
                else:
                    if not _wa_history or _wa_history[0].get("error") != err:
                        _wa_history.insert(0, {
                            "time": datetime.now().strftime("%H:%M:%S"),
                            "site": item["site"],
                            "kind": item["kind"],
                            "status": "WAIT / RETRY",
                            "text": item["text"],
                            "error": err or "Retry pending",
                        })
                        del _wa_history[40:]
            last_health_ts = time.time()
            time.sleep(2.0 if ok else 8.0)
        else:
            now_ts = time.time()
            if (now_ts - last_health_ts) >= 30.0:
                last_health_ts = now_ts
                _cdp_check_login_health()
            time.sleep(1.5)
