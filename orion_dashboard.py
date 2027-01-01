"""
Orion DOWN-Only Dashboard (v2 - SWIS powered)
-----------------------------------------------
Ye script 2 cheezein karta hai:
  1. Teeno map pages (CORE1, DR&IQ RING, GR-RING) ke HTML se pata karta hai
     ke kaun se nodes/interfaces kis map par hain (sirf "membership" ke liye).
  2. Un sab ke asal status, parent-POP naam, aur "kab se down hai" ka SAHI
     waqt seedha Orion ke apne SWIS database (Information Service API) se
     leta hai - is se time restart hone par reset nahi hota, kyunke Orion
     khud yaad rakhta hai kab down hua.

Kuch install karne ki zaroorat nahi - script khud check kar leta hai
ke zaroori packages (requests, beautifulsoup4, winotify) install hain
ya nahi, aur agar koi missing ho to khud-ba-khud install kar leta hai
(internet chahiye hoga us waqt). Bas ye file + orion_credentials.txt
(agar bana rakhi ho) kisi bhi Windows PC par copy karo aur chalao:

    python orion_dashboard.py

Phir apne browser mein kholo:
    http://localhost:8765/
"""

import sys
import subprocess
import importlib.util

# ====== AUTO-INSTALL: script khud check karta hai zaroori packages ======
# (pip package name -> jis naam se import hota hai, agar alag ho)
_REQUIRED = {
    "requests": "requests",
    "beautifulsoup4": "bs4",
    "winotify": "winotify",
    "paramiko": "paramiko",
    "junos-eznc": "jnpr",
    "openpyxl": "openpyxl",
}

def _ensure_requirements():
    missing_pip_names = []
    for pip_name, import_name in _REQUIRED.items():
        if importlib.util.find_spec(import_name) is None:
            missing_pip_names.append(pip_name)

    if not missing_pip_names:
        return

    print("Kuch zaroori Python packages missing hain, auto-install ho rahe hain:")
    print("  " + ", ".join(missing_pip_names))
    print("(Internet chahiye hoga is step ke liye, 1-2 minute lag sakte hain...)\n")
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", *missing_pip_names])
        print("Install ho gaya, ab script shuru ho rahi hai...\n")
    except Exception as e:
        print(f"\n*** AUTO-INSTALL FAIL HO GAYA: {e} ***")
        print("Khud se ye command Command Prompt mein chalao, phir dobara try karo:")
        print(f"    {sys.executable} -m pip install {' '.join(missing_pip_names)}\n")
        sys.exit(1)

_ensure_requirements()
# ==========================================================================

import requests
import getpass
import re
import time
import json
import threading
import http.server
import urllib.parse
import webbrowser
import urllib3
import os
import csv
import io
import concurrent.futures
import paramiko
import struct
import math
import wave
import hashlib
import hmac
import secrets
import gzip
import http.cookies
from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup

try:
    import winsound
    HAS_WINSOUND = True
except ImportError:
    HAS_WINSOUND = False  # Windows ke ilawa (ya test environment mein) available nahi hota

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

CREDENTIALS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "orion_credentials.txt")
DASHBOARD_CREDENTIALS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard_credentials.txt")
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "orion_dashboard_state.json")
HISTORY_ARCHIVE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "up_history_archive.json")
SYSLOG_CREDENTIALS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "syslog_credentials.txt")
SWITCH_CREDENTIALS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "switch_credentials.txt")
CACTI_CREDENTIALS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cacti_credentials.txt")
CACTI_IGNORED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cacti_ignored_graphs.json")
DEFAULT_CACTI_TREE_URL = "http://103.167.163.239/cacti/graph_view.php?action=tree&node=tree_anchor-2&hyper=true"
ALARM_WAV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "infra_alarm.wav")

try:
    from winotify import Notification, audio
    def notify(title, message, sound="down"):
        # Normal toast - EK dafa, SHORT sound (loop=False). Jaan-boojh kar
        # "Looping.*" family ka koi sound use nahi kar rahe yahan - wo asset
        # khud apne andar hi baar-baar beep ka pattern rakhta hai, isliye
        # loop=False hone ke bawajood "loop ki tarah" sunai deta tha.
        #   "down" = SMS tone (ek dafa, short)   "up" = Reminder tone (ek dafa, short)
        # Continuous/looping "jab tak dekho na" wali ASAL alarm SIRF infra-down
        # ke liye hai, aur wo yahan se nahi - seedha winsound se (update_infra_alarm
        # function) alag chalti hai, is toast se koi lena dena nahi.
        try:
            # app_id badla gaya ("Orion Monitor" naam Windows mein galti se block ho gaya tha)
            toast = Notification(app_id="Orion NOC Monitor", title=title, msg=message, duration="long")
            if sound == "down":
                toast.set_audio(audio.SMS, loop=False)
            else:
                toast.set_audio(audio.Reminder, loop=False)
            toast.show()
        except Exception as e:
            print(f"[notify error] {e}")
except ImportError:
    def notify(title, message, sound="down"):
        print(f"[NOTIFY - winotify not installed] {title}: {message}")

# ====== SETTINGS ======
SERVER = "http://103.163.48.244:8787"
LOGIN_URL = f"{SERVER}/Orion/Login.aspx?kknpass=1"
SWIS_HOST = "103.163.48.244"
SWIS_PORT = 17778
SWIS_URL = f"https://{SWIS_HOST}:{SWIS_PORT}/SolarWinds/InformationService/v3/Json/Query"

CHECK_INTERVAL = 5         # seconds between refreshes
LOCAL_PORT = 8765           # open http://localhost:8765/ in your browser

# Har baar script (re)start hone par ek naya unique ID - purana khula hua
# browser tab (jiska HTML/JS purana hai) isko data.json mein dekh kar pehchan
# leta hai ke page outdated hai, aur khud-ba-khud reload ho jata hai. Isse
# "code update hua lekin tab purana reh gaya" wala masla hamesha ke liye hal.
DASHBOARD_BUILD_ID = str(int(time.time()))

MAPS = {
    "CORE1": f"{SERVER}/Orion/NetPerfMon/MapView.aspx?Map=2eab9d5e-560d-4a20-9340-ca9f20575b29.OrionMap&Title=CORE1",
    "DR & IQ RING": f"{SERVER}/Orion/NetPerfMon/MapView.aspx?Map=48a31f33-0ac5-490c-9278-6350a082698f.OrionMap&Title=DR%26IQ%20RING",
    "GR-RING": f"{SERVER}/Orion/NetPerfMon/MapView.aspx?Map=5f6b0227-47c9-429a-a469-534fa06ab41b.OrionMap&Title=GR-RING",
}
REQUEST_TIMEOUT = 30
RETRY_COUNT = 2
MAP_MEMBERSHIP_TTL = 300   # seconds (5 min) - map HTML membership cache time

# ---- syslog "fast notify" settings (optional - DOWN-only, 3 maps only) ----
# Orion khud SNMP poll karke status update karta hai (~2 min lag), lekin
# syslog box ko router turant (push) batata hai. Isliye ye ALAG thread sirf
# DOWN events ke liye syslog se Orion se pehle hi notify kar deta hai -
# UI list, recovery (UP) detection, aur "down since" time 100% Orion-based
# hi rehte hain (unchanged) - syslog sirf ek extra, FASTER notification
# trigger hai, authoritative source nahi.
SYSLOG_MENU_CHOICE = "1"        # "1 - View the Network Logging"
SYSLOG_RECONNECT_DELAY = 10      # seconds
FAST_NOTIFY_EXPIRE = 600          # agar Orion 10 min mein confirm na kare, suppression expire kardo
IFACE_RESOLVE_TTL = 3600           # (pop, iface) -> map/description cache, seconds
IFACE_RESOLVE_FAIL_RETRY = 120

# ---- flap damping: baar baar down/up hone wali ports ke liye notification spam rokna ----
FLAP_WINDOW = 60           # itne seconds ke andar
FLAP_THRESHOLD = 5          # itni dafa (down+up transitions) ho jayen to "flapping" mana jaye
FLAP_STABLE_PERIOD = 300     # itni der (5 min) koi flap na ho to wapis normal notifications

# ---- INFRA escalation alarm: duty hours (12:00 AM - 9:00 AM) ke dauran,
# agar kisi "Infra" naam wali port down ho, ek continuous loud alarm bajti
# rehti hai (Windows toast ki 25-30 sec limit se bahar) - jab tak port UP na
# ho jaye, ya dashboard se manually "Silence Alarm" na dabaya jaye. ----
DUTY_START_HOUR = 0    # 12:00 AM
DUTY_END_HOUR = 9       # 9:00 AM (exclusive)
# =======================

latest_data = {"checked_at": "-", "maps": {}, "extra": [], "extra_count": 0,
                "infra_alert": {"active": False, "in_duty_hours": False, "supported": True, "items": []},
                "history": [],
                "build_id": DASHBOARD_BUILD_ID}
previous_down_keys = set()
previous_lookup = {}
previous_since = {}
down_since_fallback = {}   # key -> datetime, ONLY used if Orion itself has no time for that item
HISTORY_ARCHIVE_MAX_ITEMS = 50000  # Permanent local PC archive (years of Down/Up history)
HISTORY_LIVE_PAYLOAD_LIMIT = 300   # Sent in 5s /data.json poll; full archive served via /api/history_archive
history_lock = threading.Lock()
recent_history = []        # newest first: [{"id","map","name","pop","link","down_iso","up_iso","duration_sec","status","note","source"}]
sync_time_lock = threading.Lock()
synced_down_times = {}     # netobject_id ("I:123") -> datetime synced directly from POP switch
last_good_membership = {}  # map_name -> (node_ids, iface_ids), used if a map page fetch fails
_membership_fetched_at = {}  # map_name -> timestamp of last successful map membership fetch
web_session = None
swis_session = None
_web_credentials = (None, None)  # (username, password) saved for automatic web re-login

# ---- syslog fast-notify state (separate from the Orion-polling state above) ----
state_lock = threading.Lock()
fast_notified_keys = {}     # key -> timestamp, keys already fast-notified, awaiting Orion confirmation
_fast_notify_cooldown = {}  # key -> last notify timestamp (stops toast/log spam on flapping ports)
FAST_NOTIFY_COOLDOWN_SEC = 60
_iface_resolve_cache = {}   # (pop, iface_name) -> (map_name, iface_id, description, timestamp, ok)

# ---- flap damping state (poll_loop ke andar hi, single-thread, lock ki zarurat nahi) ----
transition_history = {}   # key -> [timestamps of recent down/up transitions]
flapping_state = {}        # key -> {"flapping": bool, "last_transition": ts, "info": (name, pop)}

# ---- INFRA escalation alarm state ----
alarm_lock = threading.Lock()
infra_alarm_active = False
infra_alarm_silenced_keys = set()   # keys jo manually silence kiye gaye hain (jab tak wo recover na hon)
active_infra_down_keys = {}          # key -> (name, pop_name), abhi down infra items

ANSI_RE = re.compile(r'\x1b\[[0-9;]*[a-zA-Z]')
SYSLOG_IFACE_RE = re.compile(
    r'\b((?:xe|ge|fe|et|ae|so|t1|ds|gr|lt|mt|vt|pp|fxp|lo|em|me)-?\d+(?:/\d+){0,2}(?:\.\d+)?'
    r'|(?:vlan|irb)\.?\d+)\b',
    re.IGNORECASE,
)
SYSLOG_LINE_RE = re.compile(
    r'^(?P<pop>\S+)\s+(?P<mon>[A-Za-z]{3})\s+(?P<day>\d{1,2})\s+'
    r'(?P<time>\d{2}:\d{2}:\d{2})\s+(?P<msg>.*)$'
)
first_poll_done = threading.Event()


# ---------- persistence (fallback times survive script restarts) ----------

def _prune_history_locked():
    # Permanent local PC archive: do NOT delete items after 24h; keep up to 50,000 events locally
    if len(recent_history) > HISTORY_ARCHIVE_MAX_ITEMS:
        del recent_history[HISTORY_ARCHIVE_MAX_ITEMS:]


def _save_history_archive_locked():
    try:
        tmp = HISTORY_ARCHIVE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(recent_history, f, ensure_ascii=False)
        os.replace(tmp, HISTORY_ARCHIVE_FILE)
    except Exception:
        pass


def record_recovery(map_name, netobject_id, name, pop_name, down_dt, up_dt, source="Orion Poll"):
    with notes_lock:
        n = dict(incident_notes.get(netobject_id) or {})
    if isinstance(netobject_id, str) and netobject_id.startswith("I:") and netobject_id[2:].isdigit():
        name = format_core1_wapda_item_name(int(netobject_id[2:]), name, map_name=map_name, pop_name=pop_name)
    d_dt = down_dt or up_dt
    dur = max(0, int((up_dt - d_dt).total_seconds()))
    entry = {
        "id": netobject_id,
        "map": map_name,
        "name": name,
        "pop": pop_name,
        "link": f"{SERVER}/Orion/NetPerfMon/NodeDetails.aspx?NetObject={netobject_id}" if netobject_id else "#",
        "down_iso": d_dt.isoformat(timespec="seconds"),
        "up_iso": up_dt.isoformat(timespec="seconds"),
        "duration_sec": dur,
        "status": n.get("status", ""),
        "note": n.get("note", ""),
        "source": source,
    }
    with history_lock:
        recent_history.insert(0, entry)
        _prune_history_locked()
        _save_history_archive_locked()
    try:
        if "record_recovery_event_sqlite" in globals():
            record_recovery_event_sqlite(map_name, netobject_id, name, pop_name, d_dt, up_dt, status=entry["status"], note=entry["note"], source=source)
    except Exception:
        pass


def clear_recovery_history():
    with history_lock:
        recent_history.clear()
        _save_history_archive_locked()
    save_state()
    latest_data["history"] = []
    latest_data["history_total_count"] = 0


def load_state():
    global down_since_fallback, recent_history, synced_down_times
    loaded_hist = []
    seen_keys = set()

    if os.path.exists(HISTORY_ARCHIVE_FILE):
        try:
            with open(HISTORY_ARCHIVE_FILE, "r", encoding="utf-8") as f:
                arch = json.load(f)
            if isinstance(arch, list):
                for x in arch:
                    if isinstance(x, dict):
                        k = (x.get("id", ""), x.get("up_iso", ""))
                        if k not in seen_keys:
                            seen_keys.add(k)
                            loaded_hist.append(x)
        except Exception:
            pass

    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                hist = raw.get("_history")
                if isinstance(hist, list):
                    for x in hist:
                        if isinstance(x, dict):
                            k = (x.get("id", ""), x.get("up_iso", ""))
                            if k not in seen_keys:
                                seen_keys.add(k)
                                loaded_hist.append(x)
                synced = raw.get("_synced_times")
                if isinstance(synced, dict):
                    with sync_time_lock:
                        synced_down_times = {
                            k: datetime.fromisoformat(v)
                            for k, v in synced.items()
                            if isinstance(k, str) and isinstance(v, str)
                        }
                down_since_fallback = {
                    k: datetime.fromisoformat(v)
                    for k, v in raw.items()
                    if k not in ("_history", "_synced_times") and isinstance(v, str)
                }
        except Exception:
            down_since_fallback = {}

    if loaded_hist:
        loaded_hist.sort(key=lambda x: x.get("up_iso", ""), reverse=True)
        with history_lock:
            recent_history = loaded_hist[:HISTORY_ARCHIVE_MAX_ITEMS]
            _save_history_archive_locked()


def save_state():
    try:
        with history_lock:
            _prune_history_locked()
            hist_copy = list(recent_history[:HISTORY_LIVE_PAYLOAD_LIMIT])
        with sync_time_lock:
            synced_copy = {k: v.isoformat() for k, v in synced_down_times.items()}
        payload = {k: v.isoformat() for k, v in down_since_fallback.items()}
        payload["_history"] = hist_copy
        payload["_synced_times"] = synced_copy
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except Exception:
        pass


_STATUS_EXPORT_LABELS = {
    "complaint": "Complain Generated",
    "vendor_informed": "Vendor Informed",
    "power_checking": "Power Status Confirming",
    "client_power_down": "Power Down at Client Side",
    "ignored": "Ignored",
}


def _fmt_dur_export(sec):
    sec = max(0, int(sec or 0))
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m {s}s"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h {m}m"
    d, h = divmod(h, 24)
    return f"{d}d {h}h {m}m"


def filter_recovery_history(q="", map_filter="all", status_filter="all", preset="all", date_from="", date_to=""):
    """Filters the permanent local UP/Flap history archive by keyword, map, status, and date range."""
    with history_lock:
        all_items = list(recent_history)

    q_toks = [t for t in (q or "").lower().strip().split() if t]
    map_f = (map_filter or "all").strip()
    st_f = (status_filter or "all").strip()
    preset = (preset or "all").strip().lower()

    now = datetime.now()
    start_dt = None
    end_dt = None

    if date_from:
        try:
            start_dt = datetime.strptime(date_from.strip(), "%Y-%m-%d")
        except Exception:
            start_dt = None
    if date_to:
        try:
            end_dt = datetime.strptime(date_to.strip(), "%Y-%m-%d").replace(hour=23, minute=59, second=59)
        except Exception:
            end_dt = None

    if start_dt is None and end_dt is None:
        if preset == "24h":
            start_dt = now - timedelta(hours=24)
        elif preset == "today":
            start_dt = now.replace(hour=0, minute=0, second=0, microsecond=0)
        elif preset == "7d":
            start_dt = now - timedelta(days=7)
        elif preset == "30d":
            start_dt = now - timedelta(days=30)

    out = []
    for h in all_items:
        if map_f and map_f != "all" and (h.get("map") or "") != map_f:
            continue
        st_raw = h.get("status") or ""
        if st_f and st_f != "all":
            if st_f == "with_status" and not st_raw:
                continue
            elif st_f != "with_status" and st_raw != st_f:
                continue

        up_dt = None
        down_dt = None
        try:
            up_dt = datetime.fromisoformat(h.get("up_iso", ""))
        except Exception:
            pass
        try:
            down_dt = datetime.fromisoformat(h.get("down_iso", ""))
        except Exception:
            pass

        ref_dt = up_dt or down_dt
        if start_dt and ref_dt and ref_dt < start_dt:
            continue
        if end_dt and ref_dt and ref_dt > end_dt:
            continue

        if q_toks:
            st_lbl = _STATUS_EXPORT_LABELS.get(st_raw, st_raw)
            hay = f"{h.get('name','')} {h.get('pop','')} {h.get('map','')} {st_lbl} {h.get('note','')} {h.get('source','')} {h.get('down_iso','')} {h.get('up_iso','')}".lower()
            if not all(t in hay for t in q_toks):
                continue

        out.append(h)

    return out, len(all_items)


def export_recovery_history_bytes(fmt="xlsx", q="", map_filter="all", status_filter="all", preset="all", date_from="", date_to=""):
    """Generates a properly formatted Excel (.xlsx) or standalone HTML (.html) report for the filtered history."""
    rows, total_saved = filter_recovery_history(
        q=q, map_filter=map_filter, status_filter=status_filter,
        preset=preset, date_from=date_from, date_to=date_to,
    )
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    total_dur_sec = sum(int(r.get("duration_sec") or 0) for r in rows)
    filter_desc_parts = []
    if q:
        filter_desc_parts.append(f"Search: '{q}'")
    if map_filter and map_filter != "all":
        filter_desc_parts.append(f"Map: {map_filter}")
    if status_filter and status_filter != "all":
        filter_desc_parts.append(f"Status: {_STATUS_EXPORT_LABELS.get(status_filter, status_filter)}")
    if date_from or date_to:
        filter_desc_parts.append(f"Date: {date_from or 'Start'} to {date_to or 'Now'}")
    elif preset and preset != "all":
        filter_desc_parts.append(f"Range: {preset.upper()}")
    filter_summary = " | ".join(filter_desc_parts) if filter_desc_parts else "All Saved History"

    if fmt == "xlsx":
        try:
            import openpyxl
            from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Down-Up History"

            # Title Banner
            ws.merge_cells("A1:J1")
            ws["A1"] = f"ORION NOC — LINK & WAPDA DOWN / UP RECOVERY HISTORY REPORT"
            ws["A1"].font = Font(name="Calibri", size=13, bold=True, color="FFFFFF")
            ws["A1"].fill = PatternFill("solid", fgColor="0F172A")
            ws["A1"].alignment = Alignment(horizontal="left", vertical="center")
            ws.row_dimensions[1].height = 26

            ws.merge_cells("A2:J2")
            ws["A2"] = (
                f"Generated: {now_str}   |   Filter: {filter_summary}   |   "
                f"Matched Events: {len(rows)} (of {total_saved} saved)   |   Total Downtime: {_fmt_dur_export(total_dur_sec)}"
            )
            ws["A2"].font = Font(name="Calibri", size=10, bold=True, color="1E293B")
            ws["A2"].fill = PatternFill("solid", fgColor="E2E8F0")
            ws["A2"].alignment = Alignment(horizontal="left", vertical="center")
            ws.row_dimensions[2].height = 20

            headers = [
                "#", "Date", "Map / Ring", "POP / Switch", "Link / Port Description",
                "Down Time", "Up (Restore) Time", "Down Duration",
                "Status (Informed / Action)", "Notes / Remarks",
            ]
            ws.append(headers)
            ws.row_dimensions[3].height = 22

            hdr_fill = PatternFill("solid", fgColor="1E3A8A")
            hdr_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
            thin_border = Border(
                left=Side(style="thin", color="CBD5E1"),
                right=Side(style="thin", color="CBD5E1"),
                top=Side(style="thin", color="CBD5E1"),
                bottom=Side(style="thin", color="CBD5E1"),
            )
            for col_idx in range(1, len(headers) + 1):
                c = ws.cell(row=3, column=col_idx)
                c.fill = hdr_fill
                c.font = hdr_font
                c.alignment = Alignment(horizontal="center" if col_idx in (1, 2, 6, 7, 8) else "left", vertical="center")
                c.border = thin_border

            status_fills = {
                "vendor_informed": PatternFill("solid", fgColor="DCFCE7"),
                "complaint": PatternFill("solid", fgColor="FEF3C7"),
                "power_checking": PatternFill("solid", fgColor="E0F2FE"),
                "client_power_down": PatternFill("solid", fgColor="F3E8FF"),
                "ignored": PatternFill("solid", fgColor="F1F5F9"),
            }
            zebra_fill = PatternFill("solid", fgColor="F8FAFC")

            for idx, r in enumerate(rows, start=1):
                try:
                    d_dt = datetime.fromisoformat(r.get("down_iso", ""))
                    d_date = d_dt.strftime("%Y-%m-%d")
                    d_time = d_dt.strftime("%I:%M:%S %p (%d-%b)")
                except Exception:
                    d_date = (r.get("down_iso") or "")[:10]
                    d_time = r.get("down_iso") or "-"
                try:
                    u_dt = datetime.fromisoformat(r.get("up_iso", ""))
                    u_time = u_dt.strftime("%I:%M:%S %p (%d-%b)")
                    if not d_date:
                        d_date = u_dt.strftime("%Y-%m-%d")
                except Exception:
                    u_time = r.get("up_iso") or "-"

                st_key = r.get("status") or ""
                st_label = _STATUS_EXPORT_LABELS.get(st_key, st_key) or "-"
                note_txt = r.get("note") or ""
                if r.get("source") == "Syslog Flap":
                    note_txt = f"[Syslog Fast Flap] {note_txt}".strip()

                row_vals = [
                    idx,
                    d_date,
                    r.get("map") or "-",
                    r.get("pop") or "-",
                    r.get("name") or "-",
                    d_time,
                    u_time,
                    _fmt_dur_export(r.get("duration_sec") or 0),
                    st_label,
                    note_txt,
                ]
                ws.append(row_vals)
                cur_r = idx + 3
                ws.row_dimensions[cur_r].height = 19
                for col_idx in range(1, len(row_vals) + 1):
                    c = ws.cell(row=cur_r, column=col_idx)
                    c.font = Font(name="Calibri", size=10, bold=(col_idx in (5, 8, 9) and st_key != ""))
                    c.border = thin_border
                    c.alignment = Alignment(
                        horizontal="center" if col_idx in (1, 2, 6, 7, 8) else "left",
                        vertical="center",
                    )
                    if col_idx == 9 and st_key in status_fills:
                        c.fill = status_fills[st_key]
                    elif idx % 2 == 0:
                        c.fill = zebra_fill

            col_widths = [6, 13, 16, 20, 48, 22, 22, 15, 24, 34]
            for i, w in enumerate(col_widths, start=1):
                ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w

            ws.freeze_panes = "A4"
            buf = io.BytesIO()
            wb.save(buf)
            fname = f"Orion_Down_Up_History_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
            return buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", fname
        except Exception:
            pass

    # Clean, printable HTML Report (works in Excel & all browsers)
    import html as _html_mod
    e = _html_mod.escape
    trs = []
    for idx, r in enumerate(rows, start=1):
        try:
            d_dt = datetime.fromisoformat(r.get("down_iso", ""))
            d_date = d_dt.strftime("%Y-%m-%d")
            d_time = d_dt.strftime("%I:%M:%S %p (%d-%b)")
        except Exception:
            d_date = (r.get("down_iso") or "")[:10]
            d_time = r.get("down_iso") or "-"
        try:
            u_dt = datetime.fromisoformat(r.get("up_iso", ""))
            u_time = u_dt.strftime("%I:%M:%S %p (%d-%b)")
        except Exception:
            u_time = r.get("up_iso") or "-"
        st_key = r.get("status") or ""
        st_label = _STATUS_EXPORT_LABELS.get(st_key, st_key) or "-"
        note_txt = r.get("note") or ""
        if r.get("source") == "Syslog Flap":
            note_txt = f"[Syslog Fast Flap] {note_txt}".strip()
        trs.append(
            f"<tr>"
            f"<td style='text-align:center;'>{idx}</td>"
            f"<td style='white-space:nowrap;'>{e(d_date)}</td>"
            f"<td style='white-space:nowrap;'><b>{e(r.get('map') or '-')}</b></td>"
            f"<td style='white-space:nowrap;'>{e(r.get('pop') or '-')}</td>"
            f"<td><b>{e(r.get('name') or '-')}</b></td>"
            f"<td style='white-space:nowrap;color:#b91c1c;font-weight:600;'>{e(d_time)}</td>"
            f"<td style='white-space:nowrap;color:#15803d;font-weight:600;'>{e(u_time)}</td>"
            f"<td style='white-space:nowrap;font-weight:700;'>{e(_fmt_dur_export(r.get('duration_sec') or 0))}</td>"
            f"<td style='white-space:nowrap;'><span class='st st-{e(st_key)}'>{e(st_label)}</span></td>"
            f"<td>{e(note_txt)}</td>"
            f"</tr>"
        )
    html_doc = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Orion Down/Up History Report</title>
<style>
  body {{ font-family: 'Segoe UI', Calibri, sans-serif; background:#f8fafc; color:#0f172a; margin:22px; }}
  .head {{ background:#0f172a; color:#fff; padding:16px 20px; border-radius:10px; margin-bottom:14px; }}
  .head h2 {{ margin:0 0 6px; font-size:18px; }}
  .head div {{ font-size:12.5px; color:#cbd5e1; }}
  table {{ width:100%; border-collapse:collapse; background:#fff; border-radius:8px; overflow:hidden; box-shadow:0 1px 3px rgba(0,0,0,.08); font-size:12.5px; }}
  th {{ background:#1e3a8a; color:#fff; text-align:left; padding:9px 10px; font-weight:700; white-space:nowrap; }}
  td {{ padding:8px 10px; border-bottom:1px solid #e2e8f0; }}
  tr:nth-child(even) td {{ background:#f8fafc; }}
  .st {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:700; background:#f1f5f9; color:#475569; }}
  .st-vendor_informed {{ background:#dcfce7; color:#166534; }}
  .st-complaint {{ background:#fef3c7; color:#92400e; }}
  .st-power_checking {{ background:#e0f2fe; color:#075985; }}
  .st-client_power_down {{ background:#f3e8ff; color:#6b21a8; }}
</style></head><body>
<div class="head">
  <h2>Orion NOC — Link &amp; WAPDA Down / Up Recovery History Report</h2>
  <div>Generated: <b>{e(now_str)}</b> &middot; Filter: <b>{e(filter_summary)}</b> &middot; Total Events: <b>{len(rows)}</b> &middot; Total Downtime: <b>{e(_fmt_dur_export(total_dur_sec))}</b></div>
</div>
<table>
  <thead><tr><th>#</th><th>Date</th><th>Map / Ring</th><th>POP / Switch</th><th>Link / Port Description</th><th>Down Time</th><th>Up (Restore) Time</th><th>Duration</th><th>Status (Informed)</th><th>Notes / Remarks</th></tr></thead>
  <tbody>{''.join(trs) if trs else '<tr><td colspan="10" style="text-align:center;padding:24px;">No matching history events found.</td></tr>'}</tbody>
</table>
</body></html>"""
    fname = f"Orion_Down_Up_History_{datetime.now().strftime('%Y%m%d_%H%M%S')}.html"
    return html_doc.encode("utf-8"), "text/html; charset=utf-8", fname


# ---------- credentials ----------

def read_credentials():
    if not os.path.exists(CREDENTIALS_FILE):
        return None, None
    creds = {}
    with open(CREDENTIALS_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or "=" not in line:
                continue
            k, v = line.split("=", 1)
            creds[k.strip().lower()] = v.strip()
    return creds.get("username"), creds.get("password")


# ---------- time helpers ----------

def human_ago(dt):
    seconds = int((datetime.now() - dt).total_seconds())
    if seconds < 0:
        seconds = 0
    if seconds < 60:
        return f"{seconds}s ago"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    minutes = minutes % 60
    if hours < 24:
        return f"{hours}h {minutes}m ago"
    days = hours // 24
    hours = hours % 24
    return f"{days}d {hours}h ago"


def parse_orion_date(s):
    """Kept for reference/possible future use - not used for down-since time anymore."""
    if not s:
        return None
    try:
        s2 = re.sub(r'(\.\d{6})\d+', r'\1', s)
        return datetime.fromisoformat(s2)
    except Exception:
        try:
            return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
        except Exception:
            return None


# ---------- web (cookie) login - used only to read map membership ----------

def web_login(username, password):
    global _web_credentials
    _web_credentials = (username, password)
    s = requests.Session()
    s.verify = False
    s.headers.update({"User-Agent": "Mozilla/5.0"})

    login_page = s.get(LOGIN_URL, timeout=REQUEST_TIMEOUT)

    def extract_field(html, name):
        m = re.search(rf'id="{name}" value="([^"]*)"', html)
        return m.group(1) if m else ""

    payload = {
        "__EVENTTARGET": "ctl00$BodyContent$ctl04",
        "__EVENTARGUMENT": "",
        "__VIEWSTATE": extract_field(login_page.text, "__VIEWSTATE"),
        "__VIEWSTATEGENERATOR": extract_field(login_page.text, "__VIEWSTATEGENERATOR"),
        "__EVENTVALIDATION": extract_field(login_page.text, "__EVENTVALIDATION"),
        "ctl00$BodyContent$Username": username,
        "ctl00$BodyContent$Password": password,
    }
    resp = s.post(LOGIN_URL, data=payload, timeout=REQUEST_TIMEOUT)
    if "Login.aspx" in resp.url:
        raise RuntimeError("Web login failed - check username/password")
    return s


# ---------- SWIS ----------

last_good_node_data = {}
last_good_iface_data = {}
last_good_all_down_nodes = []
last_good_all_down_ifaces = []


def swis_query(query):
    resp = swis_session.get(SWIS_URL, params={"query": query}, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    return resp.json().get("results", [])


def safe_swis_query(query, fallback):
    try:
        return swis_query(query)
    except Exception as e:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] SWIS query failed, using cached data: {e}")
        return fallback


# ---------- map membership (which NetObjects belong to which map) ----------

class _SessionExpiredError(RuntimeError):
    pass


def get_map_object_ids(s, url):
    """Returns (set_of_node_ids, set_of_interface_ids) present on this map page."""
    node_ids, iface_ids = set(), set()
    resp = s.get(url, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    if "Login.aspx" in resp.url:
        raise _SessionExpiredError("Web session expired (redirected to Login.aspx)")
    soup = BeautifulSoup(resp.text, "html.parser")
    table = soup.find("table", class_="listOfObjects")
    if not table:
        if soup.find("input", {"id": re.compile(r"Username|Password", re.I)}):
            raise _SessionExpiredError("Web session expired (login form returned)")
        raise _SessionExpiredError("Map object table (listOfObjects) not found on page")
    for row in table.find_all("tr"):
        if "ReportHeader" in (row.get("class") or []):
            continue
        link = row.find("a")
        if not link:
            continue
        href = link.get("href", "")
        m = re.search(r"NetObject=([A-Za-z]):(\d+)", href)
        if not m:
            continue
        typ, num = m.group(1), int(m.group(2))
        if typ == "N":
            node_ids.add(num)
        elif typ == "I":
            iface_ids.add(num)
    if not node_ids and not iface_ids:
        raise RuntimeError("Map object table returned 0 objects")
    return node_ids, iface_ids


def fetch_all_membership():
    """Returns {map_name: (node_ids, iface_ids)}. Caches per map for MAP_MEMBERSHIP_TTL
    seconds and reuses last-good data per map on error."""
    global web_session
    membership = {}
    relogged_this_cycle = False
    now = time.time()
    for map_name, url in MAPS.items():
        if map_name in last_good_membership and (now - _membership_fetched_at.get(map_name, 0)) < MAP_MEMBERSHIP_TTL:
            membership[map_name] = last_good_membership[map_name]
            continue
        last_error = None
        for attempt in range(RETRY_COUNT + 1):
            try:
                node_ids, iface_ids = get_map_object_ids(web_session, url)
                membership[map_name] = (node_ids, iface_ids)
                last_good_membership[map_name] = (node_ids, iface_ids)
                _membership_fetched_at[map_name] = time.time()
                last_error = None
                break
            except Exception as e:
                last_error = e
                if isinstance(e, _SessionExpiredError) and not relogged_this_cycle and all(_web_credentials):
                    relogged_this_cycle = True
                    try:
                        print(f"[{datetime.now().strftime('%H:%M:%S')}] Web session expired, auto re-logging in...")
                        web_session = web_login(*_web_credentials)
                        print(f"[{datetime.now().strftime('%H:%M:%S')}] Web auto re-login OK.")
                        continue
                    except Exception as login_err:
                        last_error = login_err
                time.sleep(1)
        if last_error is not None:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] {map_name} membership fetch failed: {last_error}")
            membership[map_name] = last_good_membership.get(map_name, (set(), set()))
    return membership


# ---------- main data fetch ----------

def utc_to_local(dt_utc):
    """Orion stores event times in UTC. Orion server ki apni timezone UTC-7 hai,
    isliye SWQL ka ToLocal() use NAHI karte - wo server ki timezone deta hai.
    Yahan hum raw UTC ko is laptop ki local timezone (PKT) mein convert karte hain."""
    if dt_utc is None:
        return None
    return dt_utc.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)


EVENT_QUERY_CHUNK = 250   # ek query mein itne IDs (bohot lambi IN list se URL/query fail ho sakti thi)


def _chunks(ids, n):
    ids = sorted(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def get_down_event_times(node_ids, iface_ids):
    """Orion.Events se har down object ka ASAL down-time (UTC) nikal kar
    local time mein convert karta hai. IDs chhote chhote batches mein bheje jate
    hain (hazaron IDs ek saath bhejne se query fail ho kar sab items purane/fallback
    time par chale jate the). Returns ({node_id: dt}, {iface_id: dt}) - local time."""
    node_times, iface_times = {}, {}

    for chunk in _chunks(node_ids, EVENT_QUERY_CHUNK):
        ids_str = ",".join(str(i) for i in chunk)
        q = f"""
        SELECT E.NetworkNode AS ObjID, MAX(E.EventTime) AS T
        FROM Orion.Events E
        WHERE E.EventType = 1 AND E.NetworkNode IN ({ids_str})
        GROUP BY E.NetworkNode
        """
        for row in safe_swis_query(q, []):
            dt = utc_to_local(parse_orion_date(row.get("T")))
            if dt:
                node_times[row["ObjID"]] = dt

    for chunk in _chunks(iface_ids, EVENT_QUERY_CHUNK):
        ids_str = ",".join(str(i) for i in chunk)
        q = f"""
        SELECT E.NetObjectID AS ObjID, MAX(E.EventTime) AS T
        FROM Orion.Events E
        WHERE E.EventType IN (10, 12) AND E.NetObjectType = 'I'
              AND E.NetObjectID IN ({ids_str})
        GROUP BY E.NetObjectID
        """
        for row in safe_swis_query(q, []):
            dt = utc_to_local(parse_orion_date(row.get("T")))
            if dt:
                iface_times[row["ObjID"]] = dt

    return node_times, iface_times


STALE_EVENT_TOLERANCE = timedelta(minutes=10)
_prev_live_keys = None      # pichli poll mein jo keys down thin (None = pehli poll)
_transition_seen = {}       # key -> datetime jab humne is item ko UP se DOWN hote dekha


def resolve_since(key, event_dt, now):
    """'Down since' time. Orion ka event time use hota hai, magar agar humne khud
    is item ko abhi UP se DOWN hote dekha hai aur event us se bohot purana hai
    (yaani pichle outage ka - naya event Orion ne abhi likha nahi), to purana
    event nahi dikhate, balki wo waqt jab humne ise down dekha."""
    if _prev_live_keys is not None and key not in _prev_live_keys and key not in _transition_seen:
        _transition_seen[key] = now
    seen = _transition_seen.get(key)
    if event_dt is not None:
        if seen is not None and event_dt < seen - STALE_EVENT_TOLERANCE:
            since = seen
        else:
            since = event_dt
        down_since_fallback[key] = since
        return since
    return down_since_fallback.setdefault(key, now)


def fetch_down_items():
    """Returns (map_down_items, extra_down_items).
    map_down_items: only items belonging to the 3 named maps (as before).
    extra_down_items: everything else down, network-wide, NOT already in the 3 maps."""
    global last_good_node_data, last_good_iface_data, last_good_all_down_nodes, last_good_all_down_ifaces

    membership = fetch_all_membership()

    all_node_ids = set()
    all_iface_ids = set()
    for node_ids, iface_ids in membership.values():
        all_node_ids |= node_ids
        all_iface_ids |= iface_ids

    node_data = dict(last_good_node_data)
    iface_data = dict(last_good_iface_data)

    if all_node_ids:
        ids_str = ",".join(str(i) for i in all_node_ids)
        q = f"SELECT NodeID, Caption, IPAddress, Status, StatusDescription FROM Orion.Nodes WHERE NodeID IN ({ids_str})"
        rows = safe_swis_query(q, None)
        if rows is not None:
            node_data = {row["NodeID"]: row for row in rows}
            last_good_node_data = node_data

    if all_iface_ids:
        ids_str = ",".join(str(i) for i in all_iface_ids)
        q = f"""
        SELECT I.InterfaceID, I.Name, I.Caption, I.InterfaceAlias, I.OperStatus, I.LastChange,
               I.Node.NodeID AS ParentNodeID, I.Node.Caption AS ParentNodeName, I.Node.IPAddress AS ParentNodeIP
        FROM Orion.NPM.Interfaces I
        WHERE I.InterfaceID IN ({ids_str})
        """
        rows = safe_swis_query(q, None)
        if rows is not None:
            iface_data = {row["InterfaceID"]: row for row in rows}
            last_good_iface_data = iface_data

    # ---- Network-wide down lists (fetched once, reused for both sections) ----
    all_down_nodes = safe_swis_query(
        "SELECT NodeID, Caption, IPAddress, Status, StatusDescription FROM Orion.Nodes WHERE Status <> 1",
        last_good_all_down_nodes,
    )
    last_good_all_down_nodes = all_down_nodes

    all_down_ifaces = safe_swis_query(
        """
        SELECT I.InterfaceID, I.Name, I.Caption, I.InterfaceAlias, I.OperStatus, I.LastChange,
               I.Node.NodeID AS ParentNodeID, I.Node.Caption AS ParentNodeName, I.Node.IPAddress AS ParentNodeIP
        FROM Orion.NPM.Interfaces I
        WHERE I.OperStatus <> 1
        """,
        last_good_all_down_ifaces,
    )
    last_good_all_down_ifaces = all_down_ifaces

    # ---- "Down since" time: seedha Orion.Events se (asal down ka waqt).
    #      Events UTC mein hote hain, hum khud local time mein convert karte hain.
    #      Agar kisi object ka event na mile (bohot purana, retention se bahar),
    #      tab hi local state-file wala fallback use hota hai. ----
    down_node_ids = {nid for nid in all_node_ids if node_data.get(nid, {}).get("Status") not in (None, 1)}
    down_node_ids |= {r["NodeID"] for r in all_down_nodes}
    down_iface_ids = {iid for iid in all_iface_ids if iface_data.get(iid, {}).get("OperStatus") not in (None, 1)}
    down_iface_ids |= {r["InterfaceID"] for r in all_down_ifaces}

    node_event_times, iface_event_times = get_down_event_times(down_node_ids, down_iface_ids)

    now = datetime.now()
    down_items = []

    for map_name, (node_ids, iface_ids) in membership.items():
        for nid in node_ids:
            row = node_data.get(nid)
            if not row or row.get("Status") == 1:
                continue  # Up, skip
            key = f"{map_name}|N:{nid}"
            since = resolve_since(key, node_event_times.get(nid), now)
            down_items.append((map_name, row.get("Caption", f"Node {nid}"), f"N:{nid}", None, since))

        for iid in iface_ids:
            row = iface_data.get(iid)
            if not row or row.get("OperStatus") == 1:
                continue  # Up, skip
            key = f"{map_name}|I:{iid}"
            since = resolve_since(key, iface_event_times.get(iid), now)
            with sync_time_lock:
                sw_dt = synced_down_times.get(f"I:{iid}")
            if sw_dt is not None:
                since = sw_dt
                down_since_fallback[key] = sw_dt
            pop_name = row.get("ParentNodeName")
            name = row.get("InterfaceAlias") or row.get("Caption") or f"Interface {iid}"
            name = format_core1_wapda_item_name(iid, name, map_name=map_name, pop_name=pop_name)
            down_items.append((map_name, name, f"I:{iid}", pop_name, since))

    # ---- Network-wide (everything else, not already in the 3 maps) ----
    extra_items = []
    for row in all_down_nodes:
        nid = row["NodeID"]
        if nid in all_node_ids:
            continue  # already shown in one of the 3 maps
        key = f"OTHER|N:{nid}"
        since = resolve_since(key, node_event_times.get(nid), now)
        extra_items.append(("Network-Wide", row.get("Caption", f"Node {nid}"), f"N:{nid}", None, since))

    for row in all_down_ifaces:
        iid = row["InterfaceID"]
        if iid in all_iface_ids:
            continue  # already shown in one of the 3 maps
        key = f"OTHER|I:{iid}"
        since = resolve_since(key, iface_event_times.get(iid), now)
        with sync_time_lock:
            sw_dt = synced_down_times.get(f"I:{iid}")
        if sw_dt is not None:
            since = sw_dt
            down_since_fallback[key] = sw_dt
        pop_name = row.get("ParentNodeName")
        name = row.get("InterfaceAlias") or row.get("Caption") or f"Interface {iid}"
        name = format_core1_wapda_item_name(iid, name, map_name="Network-Wide", pop_name=pop_name)
        extra_items.append(("Network-Wide", name, f"I:{iid}", pop_name, since))

    # ---- stale fallback saaf karo: jo item ab down nahi hai uska purana
    #      "first seen" time yaad nahi rakhna, warna dobara down hone par
    #      (agar Orion ke paas us ka event na ho) purana waqt dikha deta hai ----
    live_keys = {f"{m}|{i}" for m, _n, i, _p, _s in down_items}
    live_keys |= {f"OTHER|{i}" for _m, _n, i, _p, _s in extra_items}
    live_obj_ids = {i for _m, _n, i, _p, _s in down_items} | {i for _m, _n, i, _p, _s in extra_items}
    for stale_key in [k for k in down_since_fallback if k not in live_keys]:
        down_since_fallback.pop(stale_key, None)
    for gone in [k for k in _transition_seen if k not in live_keys]:
        _transition_seen.pop(gone, None)
    with sync_time_lock:
        for stale_obj in [oid for oid in synced_down_times if oid not in live_obj_ids]:
            synced_down_times.pop(stale_obj, None)
    global _prev_live_keys
    _prev_live_keys = live_keys

    return down_items, extra_items


# ---------- rendering ----------

# ---------- incident notes (status + info per down item) ----------
# Har DOWN item par banda status select kar sakta hai (complaint logged,
# vendor side down, etc.) aur info/note likh sakta hai. File mein save hota hai
# (script restart par bhi yaad rehta hai) aur item UP hone par khud clear ho jata hai.

NOTES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "incident_notes.json")
NOTE_STATUSES = {"complaint", "vendor_informed", "power_checking", "client_power_down", "ignored"}
NOTE_MAX_LEN = 1000
NOTE_CLEAR_GRACE = 180      # seconds: item itni der UP rahe tabhi note clear (Orion glitch se bachne ke liye)
_ID_RE = re.compile(r"^([A-Za-z]:\d+|O:[A-Za-z0-9_.-]+:\d+/\d+/\d+:\d+|W:[A-Za-z0-9_.-]+)$")
notes_lock = threading.Lock()
incident_notes = {}         # id ("I:123"/"N:45") -> {"status","note","updated_at"}
_note_missing_since = {}    # id -> time.time() jab se wo down list se gayab hai


def load_notes():
    global incident_notes
    try:
        with open(NOTES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            incident_notes = data
            for e in incident_notes.values():   # purane status naam naye mein badlo
                if isinstance(e, dict) and e.get("status") == "vendor":
                    e["status"] = "vendor_informed"
    except FileNotFoundError:
        incident_notes = {}
    except Exception as e:
        print(f"[notes] load fail ({e}) - khali se shuru")
        incident_notes = {}


def _save_notes_locked():
    tmp = NOTES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(incident_notes, f, ensure_ascii=False, indent=1)
    os.replace(tmp, NOTES_FILE)


def set_note(item_id, status, note):
    """Returns (ok, error_or_None, entry_or_None)."""
    if not isinstance(item_id, str) or not _ID_RE.match(item_id):
        return False, "invalid id", None
    status = status or ""
    note = (note or "").strip()[:NOTE_MAX_LEN]
    if status and status not in NOTE_STATUSES:
        return False, "invalid status", None
    with notes_lock:
        if not status and not note:
            incident_notes.pop(item_id, None)
            entry = None
        else:
            entry = {"status": status, "note": note, "updated_at": datetime.now().isoformat(timespec="seconds")}
            incident_notes[item_id] = entry
        try:
            _save_notes_locked()
        except Exception as e:
            return False, f"file save fail: {e}", None
    return True, None, entry


def prune_notes(down_ids):
    """Jo item UP ho chuka (NOTE_CLEAR_GRACE se zyada der se down list mein nahi) uska note hata do.
    Note: OLT items (O:...) that are set to 'ignored' are kept permanently until manually un-ignored."""
    now = time.time()
    changed = False
    with notes_lock:
        for iid in list(incident_notes.keys()):
            if isinstance(iid, str) and (iid.startswith("O:") or iid.startswith("W:")):
                # Keep OLT & Wireless client notes/ignored state intact so ignored clients never reset
                continue
            if iid in down_ids:
                _note_missing_since.pop(iid, None)
                continue
            first = _note_missing_since.setdefault(iid, now)
            if now - first >= NOTE_CLEAR_GRACE:
                incident_notes.pop(iid, None)
                _note_missing_since.pop(iid, None)
                changed = True
        if changed:
            try:
                _save_notes_locked()
            except Exception as e:
                print(f"[notes] save fail: {e}")


_FULL_PORT_RE = re.compile(
    r'\b((?:xe|ge|fe|et|so)-\d+/\d+/\d+(?::\d+)?(?:\.\d+)?|ae\d+(?:\.\d+)?|(?:em|fxp|me)\d+(?:\.\d+)?|(?:irb|vlan)\.\d+)\b',
    re.IGNORECASE,
)


def build_data_payload(down_items, extra_items):
    """Build a plain JSON-serializable snapshot of current state for the browser to fetch."""
    if_lookup = {}
    try:
        for r in (last_good_all_down_ifaces or []):
            if r.get("InterfaceID") is not None:
                if_lookup[r["InterfaceID"]] = r
        for iid_k, r in (last_good_iface_data or {}).items():
            if_lookup[iid_k] = r
    except Exception:
        pass

    def item_dict(map_name, name, netobject_id, pop_name, since):
        link = f"{SERVER}/Orion/NetPerfMon/NodeDetails.aspx?NetObject={netobject_id}" if netobject_id else "#"
        with notes_lock:
            n = dict(incident_notes.get(netobject_id) or {})
        with sync_time_lock:
            is_synced = netobject_id in synced_down_times
        if_row = {}
        if isinstance(netobject_id, str) and netobject_id.startswith("I:") and netobject_id[2:].isdigit():
            if_row = if_lookup.get(int(netobject_id[2:])) or {}
        raw_port = (if_row.get("Name") or "").strip()
        cap_str = (if_row.get("Caption") or "").strip()
        alias_str = (if_row.get("InterfaceAlias") or "").strip()
        if not raw_port and (cap_str or alias_str):
            m_p = _FULL_PORT_RE.search(cap_str) or _FULL_PORT_RE.search(alias_str)
            if m_p:
                raw_port = m_p.group(1)
        return {
            "id": netobject_id,
            "map": map_name,
            "name": name,
            "port": raw_port,
            "caption": cap_str,
            "alias": alias_str,
            "ip": (if_row.get("ParentNodeIP") or "").strip(),
            "pop": pop_name,
            "link": link,
            "since_iso": since.isoformat(),
            "time_synced": is_synced,
            "status": n.get("status", ""),
            "note": n.get("note", ""),
            "note_at": n.get("updated_at", ""),
        }

    by_map = {}
    for map_name, name, netobject_id, pop_name, since in down_items:
        by_map.setdefault(map_name, []).append(item_dict(map_name, name, netobject_id, pop_name, since))

    extra = [item_dict("Network-Wide", n, i, p, s) for _, n, i, p, s in extra_items]
    with history_lock:
        hist_total = len(recent_history)
        hist_snapshot = list(recent_history[:HISTORY_LIVE_PAYLOAD_LIMIT])

    return {
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "maps": by_map,             # {"CORE1": [...], "DR & IQ RING": [...], "GR-RING": [...]}
        "extra": extra,
        "extra_count": len(extra),
        "history": hist_snapshot,
        "history_total_count": hist_total,
    }


DASHBOARD_UI_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard_ui.html")
with open(DASHBOARD_UI_FILE, "r", encoding="utf-8") as _ui_f:
    DASHBOARD_SHELL_TEMPLATE = _ui_f.read()

DASHBOARD_SHELL_HTML = (DASHBOARD_SHELL_TEMPLATE
    .replace("__REFRESH_MS__", str(CHECK_INTERVAL * 1000))
    .replace("__BUILD_ID__", DASHBOARD_BUILD_ID)
    .replace("__CHECK_INTERVAL__", str(CHECK_INTERVAL)))


# ---------- syslog fast-notify (optional, additive) ----------

def resolve_interface(pop, iface_name):
    """(pop, iface_name) -> (map_name_or_None, interface_id_or_None, description_or_None).
    map_name sirf tab milta hai jab interface humare 3 monitored maps mein se
    kisi ek ka member ho (last_good_membership se check hota hai)."""
    key = (pop, iface_name)
    now = time.time()
    cached = _iface_resolve_cache.get(key)
    if cached:
        map_name, iid, desc, ts, ok = cached
        if ok and (now - ts) < IFACE_RESOLVE_TTL:
            return map_name, iid, desc
        if not ok and (now - ts) < IFACE_RESOLVE_FAIL_RETRY:
            return map_name, iid, desc

    pop_s = pop.replace("'", "")
    iface_s = iface_name.replace("'", "")
    q = f"""
    SELECT TOP 1 I.InterfaceID, I.InterfaceAlias, I.Caption, I.Name
    FROM Orion.NPM.Interfaces I
    INNER JOIN Orion.Nodes N ON I.NodeID = N.NodeID
    WHERE N.Caption = '{pop_s}'
      AND (I.Name = '{iface_s}' OR I.Caption = '{iface_s}' OR I.Name LIKE '{iface_s}%' OR I.Caption LIKE '{iface_s}%')
    """
    map_name, iid, desc, ok = None, None, None, False
    try:
        rows = swis_query(q)
        if rows:
            row = rows[0]
            iid = row.get("InterfaceID")
            desc = row.get("InterfaceAlias") or row.get("Caption") or row.get("Name")
            if iid is not None:
                for mname, (node_ids, iface_ids) in last_good_membership.items():
                    if iid in iface_ids:
                        map_name = mname
                        break
        ok = True
    except Exception:
        pass

    _iface_resolve_cache[key] = (map_name, iid, desc, now, ok)
    return map_name, iid, desc


_syslog_last_event = {}  # pop -> ("down", ts), to drop duplicate continuation lines


def _syslog_classify(pop, msg):
    """Sirf DOWN events pehchanta hai (fast-notify ka maqsad). UP/recovery
    ka faisla hamesha Orion polling hi karti hai, jaisa pehle hota tha."""
    iface_match = SYSLOG_IFACE_RE.search(msg)
    iface = iface_match.group(1) if iface_match else None
    is_down = "down(2)" in msg

    if is_down and iface:
        return "down", iface
    if is_down and not iface:
        prev = _syslog_last_event.get(pop)
        if prev and prev[0] == "down" and (time.time() - prev[1]) < 3:
            return None, None  # duplicate continuation line of an event already seen
        return "down", None

    # UP event - general notification ke liye ye use NAHI hoti (wo Orion hi
    # decide karta hai, jaisa pehle tha). Sirf INFRA alarm ko jaldi silence
    # karne ke liye reuse hoti hai (neeche _handle_syslog_line mein).
    if msg.strip().startswith("interface ") and "up(1), up(1)" in msg and iface:
        return "up", iface

    return None, None


def _fast_silence_infra_if_matches(pop, iface):
    """Syslog se UP event aaye to dekho ke ye wahi infra port hai jiski alarm
    abhi baj rahi hai - agar haan, turant silence kardo (Orion ke 2-min poll
    lag ka wait nahi karna). Sirf infra items ko touch karta hai - normal
    DOWN/UP notification flow (Orion-based) bilkul unaffected rehta hai."""
    global infra_alarm_active
    if not HAS_WINSOUND or not active_infra_down_keys:
        return  # kuch infra down hi nahi hai abhi, resolve karne ki zarurat nahi
    if not first_poll_done.is_set():
        return

    try:
        map_name, iid, desc = resolve_interface(pop, iface)
    except Exception:
        return
    if not map_name or iid is None:
        return
    key = f"{map_name}|I:{iid}"

    with alarm_lock:
        if key not in active_infra_down_keys:
            return  # ye port infra-alarm list mein hai hi nahi
        infra_alarm_silenced_keys.add(key)
        remaining_unsilenced = set(active_infra_down_keys.keys()) - infra_alarm_silenced_keys
        if not remaining_unsilenced and infra_alarm_active:
            try:
                winsound.PlaySound(None, winsound.SND_PURGE)
            except Exception:
                pass
            infra_alarm_active = False
            print(f"[{datetime.now().strftime('%H:%M:%S')}] INFRA ALARM: syslog se UP mila, fast-silence ho gayi - {map_name} | {pop} | {iface}")


def _handle_syslog_line(raw_line):
    raw_line = ANSI_RE.sub("", raw_line).rstrip("\r\n")
    if not raw_line.strip():
        return
    m = SYSLOG_LINE_RE.match(raw_line)
    if not m:
        return
    pop = m.group("pop")
    msg = m.group("msg")
    status, iface = _syslog_classify(pop, msg)

    if status == "up" and iface:
        # 1. Infra alarm ko jaldi silence karo
        _fast_silence_infra_if_matches(pop, iface)
        # 2. Agar syslog se fast DOWN aaya tha aur Orion ke 2-min poll se pehle hi port wapis UP ho gayi (quick flap),
        #    to us flap ko bhi permanent UP History mein save kar lo taake koi quick flap miss na ho!
        if first_poll_done.is_set():
            try:
                map_name, iid, desc = resolve_interface(pop, iface)
                if map_name and iid is not None:
                    key = f"{map_name}|I:{iid}"
                    fast_down_ts = None
                    with state_lock:
                        if key in fast_notified_keys and key not in previous_down_keys:
                            fast_down_ts = fast_notified_keys.pop(key, None)
                    if fast_down_ts is not None:
                        record_recovery(
                            map_name,
                            f"I:{iid}",
                            desc or iface,
                            pop,
                            datetime.fromtimestamp(fast_down_ts),
                            datetime.now(),
                            source="Syslog Flap",
                        )
            except Exception:
                pass
        return

    if status != "down" or not iface:
        return
    _syslog_last_event[pop] = ("down", time.time())

    if not first_poll_done.is_set():
        return  # map membership abhi tak nahi aayi, resolve nahi kar sakte

    try:
        map_name, iid, desc = resolve_interface(pop, iface)
    except Exception:
        return
    if not map_name or iid is None:
        return  # humare 3 monitored maps ka hissa nahi hai - fast notify skip

    key = f"{map_name}|I:{iid}"
    do_notify = False
    now_t = time.time()
    with state_lock:
        last_t = _fast_notify_cooldown.get(key, 0.0)
        if key not in previous_down_keys and key not in fast_notified_keys and (now_t - last_t) >= FAST_NOTIFY_COOLDOWN_SEC:
            fast_notified_keys[key] = now_t
            _fast_notify_cooldown[key] = now_t
            do_notify = True
    if do_notify:
        name = desc or iface
        print(f"[{datetime.now().strftime('%H:%M:%S')}] FAST syslog-notify: {map_name} | {pop} | {iface}")
        notify("🔴 Orion DOWN Alert (fast)", f"{map_name}\nPOP: {pop}\n{name}", sound="down")


def _syslog_wait_for_text(chan, marker, timeout=15):
    buf = ""
    start = time.time()
    while time.time() - start < timeout:
        if chan.recv_ready():
            buf += chan.recv(65535).decode(errors="ignore")
            if marker in buf:
                return buf
        time.sleep(0.2)
    return buf


def syslog_fast_notify_loop():
    """Optional: agar syslog_credentials.txt maujood hai, syslog box pe SSH
    karke DOWN events ko turant (Orion ke 2-min poll lag se pehle) notify
    karta hai. Agar file nahi hai ya adhoori hai, ye thread chup chaap kuch
    nahi karta - baki poora dashboard bilkul pehle jaisa kaam karta hai."""
    creds = {}
    if os.path.exists(SYSLOG_CREDENTIALS_FILE):
        with open(SYSLOG_CREDENTIALS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                creds[k.strip().lower()] = v.strip()

    host = creds.get("host")
    port = creds.get("port")
    username = creds.get("username")
    password = creds.get("password")
    if not host or not port or not username or not password:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {os.path.basename(SYSLOG_CREDENTIALS_FILE)} nahi mili/adhoori hai - "
              f"syslog fast-notify OFF hai (baki dashboard normal chalega).")
        return
    port = int(port)

    while True:
        client = None
        try:
            first_poll_done.wait()
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            client.connect(host, port=port, username=username, password=password,
                            look_for_keys=False, allow_agent=False, timeout=15)
            chan = client.invoke_shell()
            buf = _syslog_wait_for_text(chan, "Enter Your Choice", timeout=15)
            if "Enter Your Choice" not in buf:
                chan.send("\n")
                _syslog_wait_for_text(chan, "Enter Your Choice", timeout=10)
            chan.send(SYSLOG_MENU_CHOICE + "\n")
            time.sleep(1)
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Syslog fast-notify connected, listening...")

            leftover = ""
            while True:
                if chan.closed or chan.exit_status_ready():
                    raise ConnectionError("syslog SSH channel closed")
                if chan.recv_ready():
                    chunk = chan.recv(65535).decode(errors="ignore")
                    leftover += chunk
                    *complete_lines, leftover = leftover.split("\n")
                    for raw_line in complete_lines:
                        _handle_syslog_line(raw_line)
                else:
                    time.sleep(0.3)
        except Exception as e:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] syslog fast-notify error: {e} "
                  f"- retrying in {SYSLOG_RECONNECT_DELAY}s")
            try:
                if client:
                    client.close()
            except Exception:
                pass
            time.sleep(SYSLOG_RECONNECT_DELAY)


# ---------- INFRA escalation alarm ----------

def ensure_alarm_wav():
    """Ek harsh, loud alternating-beep alarm .wav khud generate karta hai
    (stdlib se, koi download/install nahi chahiye) agar pehle se nahi hai."""
    if os.path.exists(ALARM_WAV_PATH):
        return
    framerate = 44100
    amplitude = 32000

    def tone(freq, duration):
        n = int(framerate * duration)
        return [amplitude if math.sin(2 * math.pi * freq * i / framerate) >= 0 else -amplitude
                for i in range(n)]

    def silence(duration):
        return [0] * int(framerate * duration)

    pattern = []
    for _ in range(4):
        pattern += tone(1500, 0.18)
        pattern += silence(0.06)
        pattern += tone(1100, 0.18)
        pattern += silence(0.06)

    with wave.open(ALARM_WAV_PATH, "w") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(framerate)
        frames = b"".join(struct.pack("<h", s) for s in pattern)
        wf.writeframes(frames)


def in_duty_hours():
    """Infra alarm sirf duty hours (12:00 AM - 9:00 AM) mein bajti hai."""
    h = datetime.now().hour
    return DUTY_START_HOUR <= h < DUTY_END_HOUR


# Faisalabad WAPDA (mains): CORE1 map mein "WAPDA" section ka "FAISALABAD" dot asal mein
# Orion ki ye interface hai: node FSD-1504DG-W1, "ge-0/0/18 - Power-MEDIA-ge-0/0/18"
# (map par sirf label "FAISALABAD" likha hai, Orion mein naam ye hai).
WAPDA_FSD_NODE = "FSD-1504DG-W1"
WAPDA_FSD_ALIAS_PART = "power-media-ge-0/0/18"


def is_infra_item(name):
    """Naam/description mein 'infra' ho (case-insensitive)."""
    return "infra" in (name or "").lower()


def is_wapda_item(name, pop=None, map_name=None):
    """Faisalabad ki WAPDA: node FSD-1504DG-W1 ki 'Power-MEDIA-ge-0/0/18' interface."""
    return (WAPDA_FSD_NODE.lower() == (pop or "").strip().lower()
            and WAPDA_FSD_ALIAS_PART in (name or "").lower())


def alarm_kind(name, pop=None, map_name=None):
    """'wapda' (Faisalabad), 'infra', ya None. Dono ki alarm duty hours mein bajti hai."""
    if is_wapda_item(name, pop, map_name):
        return "wapda"
    if is_infra_item(name):
        return "infra"
    return None


def silence_infra_alarm():
    """Dashboard ke 'Silence Alarm' button se call hota hai."""
    global infra_alarm_active
    with alarm_lock:
        infra_alarm_silenced_keys.update(active_infra_down_keys.keys())
        if infra_alarm_active and HAS_WINSOUND:
            try:
                winsound.PlaySound(None, winsound.SND_PURGE)
            except Exception:
                pass
        infra_alarm_active = False


def update_infra_alarm(down_items):
    """Har poll cycle mein call hota hai. Dekhhta hai ke koi 'Infra' naam wali
    port down hai ya nahi, aur duty hours (12AM-9AM) mein hai to continuous
    loud alarm (winsound loop) bajata/band karta hai. Dashboard UI ke liye
    ek summary dict return karta hai."""
    global infra_alarm_active

    current_all = {}   # key -> (name, pop, kind): saare alarm-wale down items
    for (map_name, name, netobject_id, pop_name, since) in down_items:
        kind = alarm_kind(name, pop_name, map_name)
        if kind:
            current_all[f"{map_name}|{netobject_id}"] = (name, pop_name, kind)

    duty = in_duty_hours()
    # Infra aur Faisalabad WAPDA, dono ki alarm sirf duty hours (12AM-9AM) mein bajti hai
    current = dict(current_all) if duty else {}
    items_payload = [{"name": n, "pop": p, "kind": kd} for n, p, kd in current.values()]

    if not HAS_WINSOUND:
        return {"active": False, "in_duty_hours": duty, "supported": False, "items": items_payload}

    try:
        ensure_alarm_wav()
    except Exception as e:
        print(f"[infra alarm] WAV generate nahi ho saki: {e}")
        return {"active": False, "in_duty_hours": duty, "supported": False, "items": items_payload}

    with alarm_lock:
        global active_infra_down_keys
        active_infra_down_keys = current
        # koi silenced key recover ho chuki ho to uska silence-flag bhi hata do
        # (taake agli dafa wo dobara down ho to fresh alarm baje)
        infra_alarm_silenced_keys.intersection_update(current_all.keys())
        unsilenced = set(current.keys()) - infra_alarm_silenced_keys
        should_ring = bool(unsilenced)

        if should_ring and not infra_alarm_active:
            try:
                winsound.PlaySound(ALARM_WAV_PATH, winsound.SND_LOOP | winsound.SND_ASYNC)
                infra_alarm_active = True
                print(f"[{datetime.now().strftime('%H:%M:%S')}] ALARM: bajni shuru - {len(unsilenced)} item(s) down")
            except Exception as e:
                print(f"[infra alarm error] {e}")
        elif not should_ring and infra_alarm_active:
            try:
                winsound.PlaySound(None, winsound.SND_PURGE)
            except Exception:
                pass
            infra_alarm_active = False

        return {
            "active": infra_alarm_active,
            "in_duty_hours": duty,
            "supported": True,
            "items": items_payload,
        }


# ---------- polling loop ----------

def poll_loop():
    global latest_data, previous_down_keys, previous_lookup, previous_since
    while True:
        try:
            down_items, extra_items = fetch_down_items()
            current_keys = set(f"{m}|{i}" for m, n, i, p, s in down_items)
            lookup = {f"{m}|{i}": (n, p) for m, n, i, p, s in down_items}
            since_map = {f"{m}|{i}": s for m, n, i, p, s in down_items}

            infra_alert = update_infra_alarm(down_items)

            # Syslog fast-notify thread ne kuch keys ke liye pehle hi notify
            # kar diya ho sakta hai - unko dobara (duplicate) notify mat karo.
            # Expired (Orion ne kabhi confirm hi nahi ki) suppressions hata do
            # taake future genuine down events block na hon.
            now_ts = time.time()
            with state_lock:
                for k in list(fast_notified_keys.keys()):
                    if k not in current_keys and (now_ts - fast_notified_keys[k]) > FAST_NOTIFY_EXPIRE:
                        del fast_notified_keys[k]
                already_fast_notified = set(fast_notified_keys.keys())

            if first_poll_done.is_set():
                new_down = current_keys - previous_down_keys
                recovered = previous_down_keys - current_keys
            else:
                new_down = set()
                recovered = set()

            # ---- flap damping: har transition (down ya up) record karo, aur
            #      dekho ke koi key FLAP_THRESHOLD baar FLAP_WINDOW ke andar
            #      toggle to nahi hui. Agar flapping hai, individual DOWN/UP
            #      notifications rokdo - sirf ek dafa "flapping" alert bhejo,
            #      jab tak FLAP_STABLE_PERIOD tak koi aur flap na ho. ----
            for key in new_down | recovered:
                transition_history.setdefault(key, []).append(now_ts)
                transition_history[key] = [t for t in transition_history[key] if now_ts - t <= FLAP_WINDOW]

            for key in new_down:
                if key in already_fast_notified:
                    continue  # already alerted via syslog fast-notify
                map_name = key.split("|", 1)[0]
                name, pop_name = lookup[key]
                state = flapping_state.get(key)

                if state and state["flapping"]:
                    state["last_transition"] = now_ts
                    continue  # already marked flapping, individual alert suppressed

                if len(transition_history.get(key, [])) >= FLAP_THRESHOLD:
                    flapping_state[key] = {"flapping": True, "last_transition": now_ts, "info": (name, pop_name)}
                    msg = f"POP: {pop_name}\n{name}" if pop_name else name
                    notify("⚠️ Port is FLAPPING", f"{map_name}\n{msg}\n(baar baar down/up ho raha hai)", sound="down")
                    continue

                msg = f"POP: {pop_name}\n{name}" if pop_name else name
                kind = alarm_kind(name, pop_name, map_name)
                if kind == "wapda" and in_duty_hours():
                    notify("🚨 WAPDA FAISALABAD DOWN 🚨",
                           f"{map_name}\n{msg}\n(Alarm continuous baj rahi hai - dashboard se Silence karo)",
                           sound="down")
                elif kind == "infra" and in_duty_hours():
                    notify("🚨 INFRA DOWN - URGENT 🚨",
                           f"{map_name}\n{msg}\n(Alarm continuous baj rahi hai - dashboard se Silence karo)",
                           sound="down")
                else:
                    notify("🔴 Orion DOWN Alert", f"{map_name}\n{msg}", sound="down")

            for key in recovered:
                map_name, netobj_id = key.split("|", 1)
                with sync_time_lock:
                    synced_dt = synced_down_times.pop(netobj_id, None)
                down_dt = synced_dt or previous_since.get(key) or down_since_fallback.pop(key, None)
                down_since_fallback.pop(key, None)
                with state_lock:
                    fast_notified_keys.pop(key, None)

                name, pop_name = previous_lookup.get(key, (key, None))
                record_recovery(map_name, netobj_id, name, pop_name, down_dt, datetime.now())

                state = flapping_state.get(key)
                if state and state["flapping"]:
                    state["last_transition"] = now_ts
                    continue  # flapping - UP bhi suppressed, jab tak stable na ho

                msg = f"POP: {pop_name}\n{name}" if pop_name else name
                notify("🟢 Orion UP - Recovered", f"{map_name}\n{msg}", sound="up")

            # ---- koi flapping key stable ho gayi (der se koi transition nahi) to
            #      wapis normal notification mode mein le aao ----
            for key in list(flapping_state.keys()):
                if now_ts - flapping_state[key]["last_transition"] > FLAP_STABLE_PERIOD:
                    del flapping_state[key]
                    transition_history.pop(key, None)

            previous_down_keys = current_keys
            previous_lookup = lookup
            previous_since = since_map
            save_state()
            prune_notes({i[2] for i in down_items} | {i[2] for i in extra_items})
            try:
                process_wapda_whatsapp_cycle(down_items)
            except Exception as wa_err:
                print(f"[whatsapp cycle error] {wa_err}")
            latest_data = build_data_payload(down_items, extra_items)
            latest_data["infra_alert"] = infra_alert
            latest_data["cacti_summary"] = latest_cacti_summary
            latest_data["whatsapp_summary"] = get_whatsapp_status_summary()
            latest_data["olt_summary"] = get_olt_summary_for_poll()
            latest_data["wireless_summary"] = get_wireless_summary_for_poll()
            latest_data["infra_ports_summary"] = get_infra_ports_summary_for_poll()
            latest_data["infra_latency_summary"] = get_infra_latency_summary_for_poll()
            latest_data["build_id"] = DASHBOARD_BUILD_ID
            first_poll_done.set()
        except Exception as e:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] poll error: {e}")
            # keep showing the last good dashboard instead of an error page

        time.sleep(CHECK_INTERVAL)



# ---------- Modular Components (Juniper Switch Explorer, Cacti Radar, WhatsApp, U2000 OLT) ----------

def _load_component_module(filename):
    mod_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)
    with open(mod_path, "r", encoding="utf-8") as _mf:
        _code = compile(_mf.read(), mod_path, "exec")
    exec(_code, globals())

_load_component_module("juniper_switch.py")
_load_component_module("cacti_radar.py")
_load_component_module("whatsapp_notifier.py")
_load_component_module("u2000_olt.py")
_load_component_module("wireless_monitor.py")
_load_component_module("infra_ports.py")
_load_component_module("infra_latency.py")
_load_component_module("analytics_store.py")


def _get_integration_health_snapshot():
    now_ms = int(time.time() * 1000)

    def _entry(label, ok, checked_at="-", checked_epoch=0, detail=""):
        age_s = max(0, int((now_ms - int(checked_epoch)) / 1000)) if checked_epoch else None
        return {"label": label, "ok": bool(ok), "checked_at": checked_at or "-", "age_sec": age_s, "detail": detail or ""}

    cacti_s = globals().get("latest_cacti_summary") or {}
    olt_s = globals().get("latest_olt_summary") or {}
    wl_s = globals().get("latest_wireless_summary") or {}
    inf_s = globals().get("latest_infra_summary") or {}
    lat_s = globals().get("latest_infra_latency") or {}
    wa_s = {}
    try:
        wa_s = get_whatsapp_status_summary()
    except Exception:
        pass

    return {
        "orion": _entry("Orion SWIS", bool(latest_data.get("checked_at") and latest_data.get("checked_at") != "-"), latest_data.get("checked_at", "-")),
        "infra": _entry("INFRA Ports", bool(inf_s.get("ok", True)) and (inf_s.get("total_ports", 0) > 0), inf_s.get("checked_at", "-"), inf_s.get("checked_epoch", 0), f"{inf_s.get('scanned_switches',0)}/{inf_s.get('total_switches',0)} sw"),
        "latency": _entry("Latency", bool(lat_s.get("ok", True)) and (lat_s.get("total_pops", 0) > 0), lat_s.get("checked_at", "-"), lat_s.get("checked_epoch", 0), f"{lat_s.get('total_pops',0)} POPs"),
        "cacti": _entry("Cacti", bool(cacti_s.get("ok", False)), cacti_s.get("checked_at", "-"), cacti_s.get("checked_epoch", 0)),
        "olt": _entry("U2000 OLT", bool(olt_s.get("ok", False)), olt_s.get("checked_at", "-"), olt_s.get("checked_epoch", 0)),
        "wireless": _entry("Wireless", bool(wl_s.get("ok", False)), wl_s.get("checked_at", "-"), wl_s.get("checked_epoch", 0)),
        "whatsapp": _entry("WhatsApp", wa_s.get("state") not in ("qr_wait", "error"), wa_s.get("state", "-")),
    }


def _rotate_autostart_log_if_big():
    log_p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "orion_autostart.log")
    try:
        if os.path.exists(log_p) and os.path.getsize(log_p) > 5 * 1024 * 1024:
            bak_p = log_p + ".1"
            if os.path.exists(bak_p):
                os.remove(bak_p)
            with open(log_p, "r", encoding="utf-8", errors="ignore") as f:
                tail = f.readlines()[-2000:]
            with open(bak_p, "w", encoding="utf-8") as f:
                f.writelines(tail)
            open(log_p, "w", encoding="utf-8").close()
    except Exception:
        pass

# ---------- local web server ----------

# ---------- Dashboard Web Login Auth (dashboard_credentials.txt) ----------
_DASHBOARD_SESSION_COOKIE = "orion_session"
_DASHBOARD_SESSION_TTL = 30 * 24 * 3600   # 30 days (mobile PWA friendly)
_DASHBOARD_PBKDF2_ITERS = 260000
_auth_lock = threading.Lock()
_auth_sessions = {}       # token -> {"user": str, "expires": float}
_auth_failures = {}       # ip -> [ts, ...]
_AUTH_MAX_FAILS = 5
_AUTH_LOCK_WINDOW = 60    # seconds


def _hash_dashboard_password(password, salt_hex=None):
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _DASHBOARD_PBKDF2_ITERS)
    return f"pbkdf2_sha256${_DASHBOARD_PBKDF2_ITERS}${salt.hex()}${dk.hex()}"


def _verify_dashboard_password_hash(password, stored_hash):
    try:
        algo, iters_s, salt_hex, expected_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters_s))
        return hmac.compare_digest(dk.hex(), expected_hex)
    except Exception:
        return False


def _load_dashboard_auth_config():
    if not os.path.exists(DASHBOARD_CREDENTIALS_FILE):
        return None
    creds = {}
    try:
        with open(DASHBOARD_CREDENTIALS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                creds[k.strip().lower()] = v.strip()
    except Exception:
        return None
    user = creds.get("username", "").strip()
    pw_hash = creds.get("password_hash", "").strip()
    pw_plain = creds.get("password", "").strip()
    if user and (pw_hash or pw_plain):
        return {"username": user, "password_hash": pw_hash, "password": pw_plain}
    return None


def _is_dashboard_auth_enabled():
    return _load_dashboard_auth_config() is not None


def _verify_dashboard_credentials(username, password):
    cfg = _load_dashboard_auth_config()
    if not cfg:
        return True
    u_ok = hmac.compare_digest((username or "").strip(), cfg["username"])
    if cfg["password_hash"]:
        p_ok = _verify_dashboard_password_hash(password or "", cfg["password_hash"])
    else:
        p_ok = hmac.compare_digest(password or "", cfg["password"])
    return bool(u_ok and p_ok)


def _create_dashboard_session(username):
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _auth_lock:
        # Opportunistically prune expired sessions
        for k in [t for t, v in _auth_sessions.items() if v["expires"] < now]:
            _auth_sessions.pop(k, None)
        _auth_sessions[token] = {"user": username, "expires": now + _DASHBOARD_SESSION_TTL}
    return token


def _get_session_user_from_headers(headers):
    cookie_hdr = headers.get("Cookie") or ""
    if not cookie_hdr:
        return None
    jar = http.cookies.SimpleCookie()
    try:
        jar.load(cookie_hdr)
    except Exception:
        return None
    m = jar.get(_DASHBOARD_SESSION_COOKIE)
    if not m or not m.value:
        return None
    token = m.value
    now = time.time()
    with _auth_lock:
        sess = _auth_sessions.get(token)
        if not sess:
            return None
        if sess["expires"] < now:
            _auth_sessions.pop(token, None)
            return None
        return sess["user"]


def _revoke_session_from_headers(headers):
    cookie_hdr = headers.get("Cookie") or ""
    if not cookie_hdr:
        return
    jar = http.cookies.SimpleCookie()
    try:
        jar.load(cookie_hdr)
    except Exception:
        return
    m = jar.get(_DASHBOARD_SESSION_COOKIE)
    if m and m.value:
        with _auth_lock:
            _auth_sessions.pop(m.value, None)


def _check_auth_rate_limit(client_ip):
    now = time.time()
    with _auth_lock:
        recent = [ts for ts in _auth_failures.get(client_ip, []) if now - ts < _AUTH_LOCK_WINDOW]
        _auth_failures[client_ip] = recent
        if len(recent) >= _AUTH_MAX_FAILS:
            return max(1, int(_AUTH_LOCK_WINDOW - (now - recent[0])))
        return 0


def _record_auth_failure(client_ip):
    now = time.time()
    with _auth_lock:
        recent = [ts for ts in _auth_failures.get(client_ip, []) if now - ts < _AUTH_LOCK_WINDOW]
        recent.append(now)
        _auth_failures[client_ip] = recent


def _clear_auth_failures(client_ip):
    with _auth_lock:
        _auth_failures.pop(client_ip, None)


def set_dashboard_auth_interactive():
    print("=== Set Orion Dashboard Login Credentials ===")
    while True:
        user = input("New dashboard username: ").strip()
        if user:
            break
        print("Username khali nahi ho sakta.")
    while True:
        p1 = getpass.getpass("New dashboard password (min 6 chars): ")
        if len(p1) < 6:
            print("Password kam az kam 6 characters ka rakhein.")
            continue
        p2 = getpass.getpass("Confirm password: ")
        if p1 != p2:
            print("Passwords match nahi kiye, dobara try karein.")
            continue
        break
    pw_hash = _hash_dashboard_password(p1)
    with open(DASHBOARD_CREDENTIALS_FILE, "w", encoding="utf-8") as f:
        f.write("# Orion Dashboard web login (auto-ignored by .gitignore)\n")
        f.write(f"username={user}\n")
        f.write(f"password_hash={pw_hash}\n")
    print(f"\n[OK] Saved salted PBKDF2 hash to: {os.path.basename(DASHBOARD_CREDENTIALS_FILE)} (user: {user})")
    print("Agar dashboard pehle se chal raha hai to usay restart kar dein (password turant apply ho jayega).")


DASHBOARD_LOGIN_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b0f17">
<link rel="manifest" href="/manifest.json">
<link rel="icon" type="image/svg+xml" href="/icon.svg">
<title>Sign In — Orion NOC Dashboard</title>
<style>
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
    padding: 20px; background: radial-gradient(circle at top, #132035 0%, #0b0f17 62%);
    color: #eef2f9; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
  }
  .card {
    width: 100%; max-width: 390px; background: rgba(18, 24, 36, 0.96);
    border: 1px solid #222c3c; border-radius: 16px; padding: 28px 24px 24px;
    box-shadow: 0 20px 60px rgba(0, 0, 0, 0.45);
  }
  .brand { display: flex; align-items: center; gap: 10px; margin-bottom: 6px; }
  .dot {
    width: 10px; height: 10px; border-radius: 50%; background: #ef4444;
    box-shadow: 0 0 0 4px rgba(239, 68, 68, 0.18); flex-shrink: 0;
  }
  h1 { margin: 0; font-size: 19px; font-weight: 800; letter-spacing: -0.02em; }
  .sub { color: #8a96ab; font-size: 12.5px; margin: 0 0 22px 20px; }
  label { display: block; font-size: 11.5px; font-weight: 700; color: #94a3b8; margin-bottom: 6px; text-transform: uppercase; letter-spacing: 0.04em; }
  .field { margin-bottom: 14px; position: relative; }
  input {
    width: 100%; padding: 11px 13px; border-radius: 10px; border: 1px solid #2b374b;
    background: #0e141f; color: #eef2f9; font-size: 14px; font-family: inherit;
    min-height: 44px; transition: border-color 0.15s, box-shadow 0.15s;
  }
  input:focus { outline: none; border-color: #3b82f6; box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.2); }
  .pw-wrap input { padding-right: 54px; }
  .toggle-pw {
    position: absolute; right: 8px; bottom: 8px; height: 28px; padding: 0 8px;
    border: 1px solid #2b374b; background: #161d2b; color: #94a3b8;
    border-radius: 6px; font-size: 11px; font-weight: 600; cursor: pointer;
  }
  .err {
    display: none; margin: 0 0 14px; padding: 10px 12px; border-radius: 9px;
    background: rgba(239, 68, 68, 0.14); border: 1px solid rgba(239, 68, 68, 0.42);
    color: #fca5a5; font-size: 12.5px; font-weight: 600;
  }
  button[type="submit"] {
    width: 100%; min-height: 46px; border: none; border-radius: 10px;
    background: linear-gradient(135deg, #2563eb, #3b82f6); color: #fff;
    font-size: 14px; font-weight: 700; cursor: pointer;
    box-shadow: 0 6px 20px rgba(37, 99, 235, 0.35); transition: opacity 0.15s, transform 0.1s;
  }
  button[type="submit"]:active { transform: scale(0.99); }
  button[type="submit"]:disabled { opacity: 0.6; cursor: wait; }
  .foot { margin-top: 16px; text-align: center; font-size: 11px; color: #58637a; }
</style>
</head>
<body>
  <form class="card" id="login-form" autocomplete="on">
    <div class="brand"><span class="dot"></span><h1>Orion NOC Dashboard</h1></div>
    <p class="sub">Authorized NOC access only</p>
    <div class="err" id="err-box"></div>
    <div class="field">
      <label for="username">Username</label>
      <input id="username" name="username" autocomplete="username" autofocus required placeholder="Enter username">
    </div>
    <div class="field pw-wrap">
      <label for="password">Password</label>
      <input id="password" name="password" type="password" autocomplete="current-password" required placeholder="Enter password">
      <button type="button" class="toggle-pw" id="toggle-pw">Show</button>
    </div>
    <button type="submit" id="submit-btn">Sign In</button>
    <div class="foot">Protected by session authentication &middot; PBKDF2-SHA256</div>
  </form>
  <script>
    const form = document.getElementById('login-form');
    const errBox = document.getElementById('err-box');
    const btn = document.getElementById('submit-btn');
    const pw = document.getElementById('password');
    document.getElementById('toggle-pw').addEventListener('click', (e) => {
      const show = pw.type === 'password';
      pw.type = show ? 'text' : 'password';
      e.target.textContent = show ? 'Hide' : 'Show';
    });
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      errBox.style.display = 'none';
      btn.disabled = true;
      btn.textContent = 'Signing in...';
      try {
        const res = await fetch('/api/login', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            username: document.getElementById('username').value.trim(),
            password: pw.value
          })
        });
        const data = await res.json();
        if (res.ok && data.ok) {
          location.replace('/');
          return;
        }
        errBox.textContent = data.error || 'Invalid username or password';
        errBox.style.display = 'block';
      } catch (err) {
        errBox.textContent = 'Server unreachable. Please try again.';
        errBox.style.display = 'block';
      } finally {
        btn.disabled = false;
        btn.textContent = 'Sign In';
      }
    });
  </script>
</body>
</html>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def _is_authenticated(self):
        if not _is_dashboard_auth_enabled():
            return True
        return _get_session_user_from_headers(self.headers) is not None

    def _write_maybe_gzip(self, raw_bytes, content_type, status=200, extra_headers=None, cache_control="no-cache, no-store, must-revalidate"):
        accept = (self.headers.get("Accept-Encoding") or "").lower()
        use_gzip = ("gzip" in accept) and len(raw_bytes) >= 1024
        body = gzip.compress(raw_bytes, compresslevel=5) if use_gzip else raw_bytes
        self.send_response(status)
        self.send_header("Content-type", content_type)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        if cache_control:
            self.send_header("Cache-Control", cache_control)
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, obj, status=200, extra_headers=None):
        raw = json.dumps(obj).encode("utf-8")
        self._write_maybe_gzip(raw, "application/json; charset=utf-8", status=status, extra_headers=extra_headers)

    def _require_auth_or_deny(self, is_api=False):
        if self._is_authenticated():
            return True
        if is_api:
            self._send_json({"ok": False, "error": "Authentication required", "auth_required": True}, status=401)
        else:
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
        return False

    def do_GET(self):
        try:
            path_only = urllib.parse.urlparse(self.path).path
            if path_only == "/login":
                if _is_dashboard_auth_enabled() and self._is_authenticated():
                    self.send_response(302)
                    self.send_header("Location", "/")
                    self.end_headers()
                    return
                body = DASHBOARD_LOGIN_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)
                return
            if path_only == "/logout":
                _revoke_session_from_headers(self.headers)
                self.send_response(302)
                self.send_header("Set-Cookie", f"{_DASHBOARD_SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
                self.send_header("Location", "/login")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                return
            if path_only in ("/manifest.json", "/icon.svg"):
                pass  # Public for PWA icons / home screen
            elif path_only.startswith("/api/") or path_only in ("/data.json", "/silence_alarm", "/clear_history", "/check_signal"):
                if not self._require_auth_or_deny(is_api=True):
                    return
            else:
                if not self._require_auth_or_deny(is_api=False):
                    return

            if self.path.startswith("/data.json"):
                payload_out = dict(latest_data)
                payload_out["auth_enabled"] = _is_dashboard_auth_enabled()
                try:
                    payload_out["integration_health"] = _get_integration_health_snapshot()
                    payload_out["acks"] = get_all_acks()
                except Exception:
                    pass
                self._write_maybe_gzip(
                    json.dumps(payload_out).encode("utf-8"),
                    "application/json; charset=utf-8",
                    status=200,
                    extra_headers=[("Pragma", "no-cache"), ("Expires", "0")],
                )
            elif self.path.startswith("/silence_alarm"):
                silence_infra_alarm()
                body = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/clear_history"):
                clear_recovery_history()
                body = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/check_signal"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                item_id = (qs.get("id") or [""])[0]
                force = (qs.get("force") or ["0"])[0] == "1"
                res = check_interface_signal(item_id, force=force)
                body = json.dumps(res).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/pop_hw_sfp"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                ip = (qs.get("ip") or [""])[0]
                force = (qs.get("force") or ["0"])[0] == "1"
                res = get_pop_hw_sfp_details(ip, force=force)
                body = json.dumps(res).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/pops_explorer"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                force = (qs.get("force") or ["0"])[0] == "1"
                res = get_pops_explorer_data(force=force)
                body = json.dumps(res).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/scan_pop_switch"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                ip = (qs.get("ip") or [""])[0]
                force = (qs.get("force") or ["0"])[0] == "1"
                res = scan_pop_switch(ip, force=force)
                body = json.dumps(res).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/cacti_fluctuations"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                force = (qs.get("force") or ["0"])[0] == "1"
                res = get_cacti_fluctuations_data(force=force)
                body = json.dumps(res).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/whatsapp_status"):
                res = get_whatsapp_status_summary()
                body = json.dumps(res).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/u2000_olt"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                force = (qs.get("force") or ["0"])[0] == "1"
                full_disc = (qs.get("full") or ["0"])[0] == "1"
                res = get_u2000_olt_full_data(force=force, full_discovery=full_disc)
                body = json.dumps(res).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/wireless"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                force = (qs.get("force") or ["0"])[0] == "1"
                res = get_wireless_full_data(force=force)
                body = json.dumps(res).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/infra_ports"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                force = (qs.get("force") or ["0"])[0] == "1"
                single_ip = (qs.get("ip") or [""])[0]
                res = get_infra_ports_full_data(force=force, single_ip=single_ip)
                body = json.dumps(res).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/infra_latency"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                force = (qs.get("force") or ["0"])[0] == "1"
                res = get_infra_latency_full_data(force=force)
                self._send_json(res, status=200)
            elif self.path.startswith("/api/analytics_report"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                res = get_analytics_report(
                    scope=(qs.get("scope") or ["infra"])[0],
                    preset=(qs.get("preset") or ["30d"])[0],
                    date_from=(qs.get("from") or [""])[0],
                    date_to=(qs.get("to") or [""])[0],
                    q=(qs.get("q") or [""])[0],
                    port_id=(qs.get("port_id") or [""])[0],
                    map_filter=(qs.get("map") or ["all"])[0],
                    min_dur=(qs.get("min_dur") or ["0"])[0],
                )
                self._send_json(res, status=200)
            elif self.path.startswith("/api/export_analytics_excel"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                data_bytes, ctype, fname = export_analytics_excel_bytes(
                    scope=(qs.get("scope") or ["infra"])[0],
                    preset=(qs.get("preset") or ["30d"])[0],
                    date_from=(qs.get("from") or [""])[0],
                    date_to=(qs.get("to") or [""])[0],
                    q=(qs.get("q") or [""])[0],
                    port_id=(qs.get("port_id") or [""])[0],
                    map_filter=(qs.get("map") or ["all"])[0],
                    min_dur=(qs.get("min_dur") or ["0"])[0],
                )
                self.send_response(200)
                self.send_header("Content-type", ctype)
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(data_bytes)
            elif self.path.startswith("/api/signal_trend"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                res = get_signal_trend(
                    port_id=(qs.get("port_id") or [""])[0],
                    hours=int((qs.get("hours") or ["24"])[0] or 24),
                )
                self._send_json(res, status=200)
            elif self.path.startswith("/api/latency_trend"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                res = get_latency_trend(
                    kind=(qs.get("kind") or ["core"])[0],
                    src_id=(qs.get("src_id") or ["GR-RING"])[0],
                    dst_id=(qs.get("dst_id") or [""])[0],
                    hours=int((qs.get("hours") or ["24"])[0] or 24),
                )
                self._send_json(res, status=200)
            elif self.path.startswith("/api/integration_health"):
                self._send_json({"ok": True, "health": _get_integration_health_snapshot()}, status=200)
            elif self.path.startswith("/api/acks"):
                self._send_json({"ok": True, "acks": get_all_acks()}, status=200)
            elif self.path.startswith("/api/export_infra_excel"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                data_bytes, ctype, fname = export_infra_excel_bytes(
                    q=(qs.get("q") or [""])[0],
                    switch_ip=(qs.get("ip") or ["all"])[0],
                    flt=(qs.get("filter") or ["all"])[0],
                )
                self.send_response(200)
                self.send_header("Content-type", ctype)
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(data_bytes)
            elif self.path.startswith("/api/history_archive"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                rows, total_saved = filter_recovery_history(
                    q=(qs.get("q") or [""])[0],
                    map_filter=(qs.get("map") or ["all"])[0],
                    status_filter=(qs.get("status") or ["all"])[0],
                    preset=(qs.get("preset") or ["all"])[0],
                    date_from=(qs.get("from") or [""])[0],
                    date_to=(qs.get("to") or [""])[0],
                )
                body = json.dumps({
                    "ok": True,
                    "total_saved": total_saved,
                    "matched_count": len(rows),
                    "items": rows[:1500],
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/export_history"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                fmt = (qs.get("format") or ["xlsx"])[0].lower()
                data_bytes, ctype, fname = export_recovery_history_bytes(
                    fmt=fmt,
                    q=(qs.get("q") or [""])[0],
                    map_filter=(qs.get("map") or ["all"])[0],
                    status_filter=(qs.get("status") or ["all"])[0],
                    preset=(qs.get("preset") or ["all"])[0],
                    date_from=(qs.get("from") or [""])[0],
                    date_to=(qs.get("to") or [""])[0],
                )
                self.send_response(200)
                self.send_header("Content-type", ctype)
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(data_bytes)
            elif self.path.startswith("/api/cacti_image"):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                gid = (qs.get("gid") or [""])[0]
                large = (qs.get("large") or ["0"])[0] == "1"
                img_bytes, ctype = fetch_cacti_graph_image(gid, large=large)
                if img_bytes:
                    self.send_response(200)
                    self.send_header("Content-type", ctype)
                    self.send_header("Cache-Control", "max-age=60")
                    self.end_headers()
                    self.wfile.write(img_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()
            elif self.path.startswith("/manifest.json"):
                manifest_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "manifest.json")
                if os.path.exists(manifest_path):
                    with open(manifest_path, "rb") as f:
                        body = f.read()
                    self.send_response(200)
                    self.send_header("Content-type", "application/manifest+json; charset=utf-8")
                    self.send_header("Cache-Control", "max-age=3600")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()
            elif self.path.startswith("/icon.svg"):
                icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.svg")
                if os.path.exists(icon_path):
                    with open(icon_path, "rb") as f:
                        body = f.read()
                    self.send_response(200)
                    self.send_header("Content-type", "image/svg+xml; charset=utf-8")
                    self.send_header("Cache-Control", "max-age=86400")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()
            else:
                self._write_maybe_gzip(
                    DASHBOARD_SHELL_HTML.encode("utf-8"),
                    "text/html; charset=utf-8",
                    status=200,
                    extra_headers=[("Pragma", "no-cache"), ("Expires", "0")],
                )
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def do_POST(self):
        try:
            path_only = urllib.parse.urlparse(self.path).path
            if path_only == "/api/login":
                client_ip = self.client_address[0] if self.client_address else "unknown"
                wait_s = _check_auth_rate_limit(client_ip)
                if wait_s > 0:
                    self._send_json({"ok": False, "error": f"Too many failed attempts. Wait {wait_s}s and try again."}, status=429)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                if length > 4096:
                    self._send_json({"ok": False, "error": "Payload too large"}, status=400)
                    return
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                user = (payload.get("username") or "").strip()
                pw = payload.get("password") or ""
                if not _is_dashboard_auth_enabled():
                    self._send_json({"ok": True, "auth_enabled": False})
                    return
                if _verify_dashboard_credentials(user, pw):
                    _clear_auth_failures(client_ip)
                    token = _create_dashboard_session(user)
                    cookie = f"{_DASHBOARD_SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={_DASHBOARD_SESSION_TTL}"
                    self._send_json({"ok": True, "username": user}, status=200, extra_headers=[("Set-Cookie", cookie)])
                else:
                    _record_auth_failure(client_ip)
                    time.sleep(0.35)
                    self._send_json({"ok": False, "error": "Invalid username or password"}, status=401)
                return
            if path_only == "/logout" or path_only == "/api/logout":
                _revoke_session_from_headers(self.headers)
                cookie = f"{_DASHBOARD_SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
                self._send_json({"ok": True}, status=200, extra_headers=[("Set-Cookie", cookie)])
                return
            if not self._require_auth_or_deny(is_api=True):
                return

            if self.path.startswith("/set_note"):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 20000:
                    raise ValueError("too large")
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                ok, err, entry = set_note(payload.get("id"), payload.get("status"), payload.get("note"))
                if ok:
                    _invalidate_explorer_cache()
                    try:
                        latest_data["olt_summary"] = get_olt_summary_for_poll()
                        latest_data["wireless_summary"] = get_wireless_summary_for_poll()
                    except Exception:
                        pass
                res = {"ok": ok, "error": err, "entry": entry}
            elif self.path.startswith("/sync_down_times"):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 50000:
                    raise ValueError("too large")
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                res = sync_interface_times(payload.get("ids") or [])
            elif self.path.startswith("/api/cacti_ignore"):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 10000:
                    raise ValueError("too large")
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                res = set_cacti_graph_ignored(payload.get("gid"), bool(payload.get("ignore", True)))
            elif self.path.startswith("/api/whatsapp_action"):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 20000:
                    raise ValueError("too large")
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                act = payload.get("action")
                if act == "open_browser":
                    ok_b, err_b = ensure_whatsapp_browser_open()
                    res = {"ok": ok_b, "error": err_b, "status": get_whatsapp_status_summary()}
                elif act == "test_msg":
                    now_s = datetime.now().strftime("%I:%M %p")
                    enqueue_whatsapp_message(
                        "TEST MESSAGE",
                        "TEST",
                        f"✅ *Orion WAPDA Auto-Notifier Test*\nGroup: {_wa_config['group_name']}\nTime: {now_s}\nStatus: Connected & Ready",
                    )
                    res = {"ok": True, "status": get_whatsapp_status_summary()}
                elif act == "send_current_down":
                    res = send_current_down_wapdas_now()
                    res["status"] = get_whatsapp_status_summary()
                elif act == "clear_queue":
                    res = clear_whatsapp_queue()
                elif act == "save_config":
                    res = save_whatsapp_config(
                        enabled=payload.get("enabled"),
                        group_name=payload.get("group_name"),
                    )
                else:
                    res = {"ok": False, "error": "Unknown whatsapp action"}
            elif self.path.startswith("/api/wireless_import"):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 2000000:
                    raise ValueError("CSV payload too large")
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                res = import_wireless_csv(payload.get("csv") or "", mode=payload.get("mode") or "merge")
            elif self.path.startswith("/api/wireless_add"):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 20000:
                    raise ValueError("too large")
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                res = add_wireless_client(
                    name=payload.get("name"),
                    ap_ip=payload.get("ap_ip"),
                    st_ip=payload.get("st_ip"),
                    usid=payload.get("usid"),
                )
            elif self.path.startswith("/api/wireless_edit"):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 20000:
                    raise ValueError("too large")
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                res = edit_wireless_client(
                    old_id=payload.get("id"),
                    name=payload.get("name"),
                    ap_ip=payload.get("ap_ip"),
                    st_ip=payload.get("st_ip"),
                    usid=payload.get("usid"),
                )
            elif self.path.startswith("/api/wireless_delete"):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 10000:
                    raise ValueError("too large")
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                res = delete_wireless_client(payload.get("id"))
            elif self.path.startswith("/api/ack"):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 10000:
                    raise ValueError("too large")
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                sess_user = _get_session_user_from_headers(self.headers) or "NOC"
                ok_a, err_a = set_item_ack(
                    item_id=payload.get("id"),
                    action=payload.get("action") or "ack",
                    ack_by=payload.get("ack_by") or sess_user,
                    reason=payload.get("reason") or "",
                    snooze_min=payload.get("snooze_min") or 0,
                )
                res = {"ok": ok_a, "error": err_a, "acks": get_all_acks()}
            else:
                res = {"ok": False, "error": "not found"}
        except Exception as e:
            res = {"ok": False, "error": str(e)[:200]}
        try:
            body = json.dumps(res).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def log_message(self, format, *args):
        pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass


class QuietThreadingHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    # Windows par allow_reuse_address=True hone se DOOSRI copy bhi same port (8765)
    # par chup-chaap bind ho jati thi - do scripts ek saath chalti thin, alarm ek
    # se bajti thi aur browser doosri se baat karta tha (Silence kaam nahi karta tha).
    allow_reuse_address = False

    def handle_error(self, request, client_address):
        exc_type = sys.exc_info()[0]
        if exc_type in (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            return
        super().handle_error(request, client_address)


def main():
    global web_session, swis_session
    if "--set-auth" in sys.argv:
        set_dashboard_auth_interactive()
        return

    print("=== Orion DOWN-Only Dashboard (v2 - SWIS) ===")
    auth_cfg = _load_dashboard_auth_config()
    if auth_cfg:
        print(f"Web login protection: ENABLED (user: {auth_cfg['username']})")
    else:
        print("Web login protection: OFF (enable with: python orion_dashboard.py --set-auth)")

    # Single-instance check: port sabse pehle bind karo. Agar dashboard pehle se
    # chal raha hai to ye copy yahin band ho jaye (na polling, na alarm).
    try:
        httpd = QuietThreadingHTTPServer(("", LOCAL_PORT), Handler)
    except OSError:
        print(f"\n*** Dashboard pehle se chal raha hai (port {LOCAL_PORT} busy). ***")
        print(f"Browser mein kholo: http://localhost:{LOCAL_PORT}/")
        print("Naya chalana hai to pehle purani window band karo (Ctrl+C).")
        try:
            input("\nEnter dabao band karne ke liye...")
        except Exception:
            pass
        sys.exit(1)

    username, password = read_credentials()
    if username and password:
        print(f"Using saved credentials from {os.path.basename(CREDENTIALS_FILE)} (user: {username})")
    else:
        username = input("Orion username: ").strip()
        password = getpass.getpass("Orion password: ")

    load_state()
    load_notes()
    _rotate_autostart_log_if_big()
    try:
        init_analytics_store()
    except Exception as _ae:
        print(f"[analytics init warning] {_ae}")

    print("\nLogging into web console (for map membership)...")
    web_session = web_login(username, password)
    print("Web login OK.")

    print("Connecting to SWIS API...")
    swis_session = requests.Session()
    swis_session.verify = False
    swis_session.auth = (username, password)
    swis_query("SELECT TOP 1 NodeID FROM Orion.Nodes")  # connectivity check
    # Check: Faisalabad WAPDA interface Orion mein mil rahi hai?
    try:
        rows_ = swis_query(
            "SELECT I.InterfaceID, I.InterfaceAlias, I.OperStatus FROM Orion.NPM.Interfaces I "
            f"WHERE I.Node.Caption = '{WAPDA_FSD_NODE}' AND I.InterfaceAlias LIKE '%Power-MEDIA%'"
        )
        hits_ = [x for x in rows_ if WAPDA_FSD_ALIAS_PART in (x.get("InterfaceAlias") or "").lower()]
        if hits_:
            for x in hits_:
                print(f"Faisalabad WAPDA alarm item: I:{x['InterfaceID']} | {WAPDA_FSD_NODE} | {x['InterfaceAlias']} -> {'UP' if x.get('OperStatus') == 1 else 'DOWN'}")
        else:
            print(f"WARNING: Faisalabad WAPDA interface ({WAPDA_FSD_NODE} / Power-MEDIA-ge-0/0/18) Orion mein nahi mili - alarm nahi bajegi")
    except Exception as e_:
        print(f"(Faisalabad WAPDA check fail: {e_})")
    print("SWIS connection OK.\n")

    threading.Thread(target=poll_loop, daemon=True).start()
    threading.Thread(target=syslog_fast_notify_loop, daemon=True).start()
    threading.Thread(target=cacti_monitor_loop, daemon=True).start()
    threading.Thread(target=whatsapp_worker_loop, daemon=True).start()
    threading.Thread(target=u2000_olt_monitor_loop, daemon=True).start()
    threading.Thread(target=wireless_monitor_loop, daemon=True).start()
    threading.Thread(target=infra_ports_monitor_loop, daemon=True).start()
    threading.Thread(target=infra_latency_monitor_loop, daemon=True).start()
    print("Waiting for first data fetch...")
    first_poll_done.wait(timeout=60)  # don't open browser until real data is ready (or 60s max)

    url = f"http://localhost:{LOCAL_PORT}/"
    print(f"Dashboard is live at: {url}")
    print("Opening browser...")
    try:
        webbrowser.open(url)
    except Exception:
        pass

    with httpd:
        httpd.serve_forever()


if __name__ == "__main__":
    main()
