"""
Wireless Clients Live ICMP Monitor Module (SolarWinds Network Monitor Replacement)
---------------------------------------------------------------------------------
Monitors all Wireless AP + ST client pairs via high-speed native Windows ICMP
(`iphlpapi.dll` IcmpSendEcho via ctypes — zero console popups, ~1.5s for 250+ IPs).

Key Features:
  - Smart Option A Paired AP + ST Cards:
      * AP UP + ST UP   -> Online (shows live RTT ms for both AP and ST)
      * AP UP + ST DOWN -> Client / ST Down (AP Online)
      * AP DOWN + ST DOWN -> AP / Tower Down (Both Offline)
      * AP DOWN + ST UP -> AP Unreachable (ST Online)
  - Direct SolarWinds Network Monitor CSV import (merge or replace), plus manual
    Add / Remove / Ignore client management directly from the dashboard UI.
  - Built-in anti-flap retry (1 initial echo + 2 quick retries on miss) so a single
    dropped wireless packet never causes false DOWN alarms.
  - Persistent down_since tracking, Desktop Notifications, Incident Status/Notes,
    Ignore support, and Permanent Recovery History archival.
"""

import csv as _wl_csv
import io as _wl_io
import ctypes as _wl_ctypes
import struct as _wl_struct
from concurrent.futures import ThreadPoolExecutor as _wl_Pool

WIRELESS_SEED_CSV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wireless_clients_seed.csv")
WIRELESS_CLIENTS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wireless_clients.json")
WIRELESS_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wireless_state.json")

WIRELESS_POLL_INTERVAL = 20        # seconds between full wireless ICMP sweeps
WIRELESS_PING_TIMEOUT_MS = 900     # per-echo timeout in ms
WIRELESS_RETRY_COUNT = 2           # extra retries on initial miss before marking IP down
WIRELESS_MAX_WORKERS = 48

_wl_lock = threading.Lock()
_wl_poll_exec_lock = threading.Lock()
_wl_clients = []            # list of {"id", "name", "usid", "ap_ip", "st_ip", "ap_raw", "st_raw", "mode"}
_wl_prev_status = {}        # item_id -> "up" | "down"
_wl_down_since = {}         # item_id -> ISO datetime string
_wl_initialized = False

latest_wireless_summary = {
    "ok": True,
    "state": "initializing",
    "checked_at": "-",
    "checked_epoch": 0,
    "total_clients": 0,
    "total_ips": 0,
    "up_clients": 0,
    "down_clients": 0,
    "ignored_down_clients": 0,
    "ap_down_count": 0,
    "st_down_count": 0,
    "down_items": [],
    "all_clients": [],
    "error": "",
}

_WL_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_WL_USID_RE = re.compile(r"^(?:AP|ST|ROUTERBOARD|RB)-(X?\d{3,6})(?!\.\d)\b", re.IGNORECASE)
_WL_PAREN_RE = re.compile(r"[\(\{]([^\)\}]+)[\)\}]")


def _wl_ip_to_int(ip_str):
    try:
        return _wl_struct.unpack("!I", socket.inet_aton(ip_str))[0]
    except Exception:
        return None


def _wl_clean_label(raw_node, ip_str):
    """Extracts a clean human-readable client name from a SolarWinds Node label."""
    s = (raw_node or "").strip()
    if not s or s == ip_str:
        return ""
    m = _WL_PAREN_RE.search(s)
    if m:
        inner = m.group(1).strip()
        # Strip redundant leading AP- / ST- inside parentheses
        inner = re.sub(r"^(?:AP|ST)\s*-\s*", "", inner, flags=re.IGNORECASE).strip()
        inner = re.sub(r"\s+", " ", inner)
        if inner and not inner.isdigit():
            return inner
    # Fallback: strip IP and AP-/ST- prefix from raw label
    cleaned = s.replace(ip_str, "").strip(" -_()")
    cleaned = re.sub(r"^(?:AP|ST|Routerboard)\s*-\s*", "", cleaned, flags=re.IGNORECASE).strip(" -_")
    cleaned = re.sub(r"^(?:X?\d{3,6})\s*-\s*", "", cleaned, flags=re.IGNORECASE).strip(" -_")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned


def _wl_extract_usid(raw_node):
    s = (raw_node or "").strip()
    m = _WL_USID_RE.match(s)
    if m:
        code = m.group(1).upper()
        if code not in ("0000", "NA"):
            return code
    m2 = re.search(r"(?<![.\d])(X\d{4}|\d{4})(?![.\d])", s, re.IGNORECASE)
    if m2:
        code = m2.group(1).upper()
        if code not in ("0000",):
            return code
    return ""


def _wl_detect_role(raw_node, ip_str):
    """Returns 'ap', 'st', or 'single' based on SolarWinds node naming convention."""
    s = (raw_node or "").strip()
    su = s.upper()
    if su.startswith("ST-") or su.startswith("ST ") or su.endswith("-ST"):
        return "st"
    if su.startswith("AP-") or su.startswith("AP ") or su.endswith("-AP"):
        return "ap"
    if "ROUTERBOARD" in su:
        return "single"
    # Even/odd IP heuristic only used when pairing raw IP-only entries
    ip_int = _wl_ip_to_int(ip_str)
    if ip_int is not None:
        return "ap" if (ip_int % 2 == 0) else "st"
    return "single"


def parse_solarwinds_wireless_csv(csv_text):
    """Parses a SolarWinds Network Monitor CSV export into deduplicated smart AP+ST client pairs."""
    lines = []
    for raw_line in (csv_text or "").splitlines():
        st = raw_line.strip()
        if not st or st.startswith("#"):
            continue
        lines.append(raw_line)

    if not lines:
        return []

    reader = _wl_csv.reader(_wl_io.StringIO("\n".join(lines)))
    by_ip = {}  # ip -> {"ip", "ip_int", "raw", "role", "name", "usid"}
    for row in reader:
        if not row:
            continue
        ip = (row[0] or "").strip().strip('"')
        if not _WL_IPV4_RE.match(ip):
            continue
        ip_int = _wl_ip_to_int(ip)
        if ip_int is None:
            continue
        raw_node = (row[1] if len(row) > 1 else "").strip().strip('"')
        role = _wl_detect_role(raw_node, ip)
        name = _wl_clean_label(raw_node, ip)
        usid = _wl_extract_usid(raw_node)

        prev = by_ip.get(ip)
        if prev is None:
            by_ip[ip] = {
                "ip": ip,
                "ip_int": ip_int,
                "raw": raw_node or ip,
                "role": role,
                "name": name,
                "usid": usid,
            }
        else:
            # Merge duplicate IP rows: keep the cleaner/longer name & non-empty USID
            if len(name) > len(prev["name"]):
                prev["name"] = name
                prev["raw"] = raw_node or prev["raw"]
            if not prev["usid"] and usid:
                prev["usid"] = usid

    entries = list(by_ip.values())
    used_ips = set()
    paired = []

    def _pick_best_name(ap_e, st_e):
        n1 = (ap_e.get("name") or "") if ap_e else ""
        n2 = (st_e.get("name") or "") if st_e else ""
        # Prefer descriptive non-generic names
        if n1 and n2:
            return n1 if len(n1) >= len(n2) else n2
        return n1 or n2 or (ap_e["ip"] if ap_e else st_e["ip"])

    def _pick_usid(ap_e, st_e):
        u1 = (ap_e.get("usid") or "") if ap_e else ""
        u2 = (st_e.get("usid") or "") if st_e else ""
        return u1 or u2

    # Pass 1: Consecutive IP pairs (ap_ip + 1 == st_ip), including same-USID odd/even pairs like .49/.50
    by_int = {e["ip_int"]: e for e in entries}
    for e in sorted(entries, key=lambda x: x["ip_int"]):
        if e["ip"] in used_ips:
            continue
        nxt = by_int.get(e["ip_int"] + 1)
        if not nxt or nxt["ip"] in used_ips:
            continue
        # Match if e is AP & nxt is ST, OR same USID (e.g. .49/.50 both labeled AP-3088),
        # OR same clean name, OR e had no name (raw IP like 172.30.55.90 + ST .91)
        same_usid = bool(e["usid"] and nxt["usid"] and e["usid"] == nxt["usid"])
        same_name = bool(e["name"] and nxt["name"] and e["name"].lower()[:12] == nxt["name"].lower()[:12])
        is_ap_st = (e["role"] == "ap" and nxt["role"] == "st")
        if is_ap_st or same_usid or same_name:
            used_ips.add(e["ip"])
            used_ips.add(nxt["ip"])
            paired.append({
                "id": f"W:{e['ip']}",
                "name": _pick_best_name(e, nxt),
                "usid": _pick_usid(e, nxt),
                "ap_ip": e["ip"],
                "st_ip": nxt["ip"],
                "ap_raw": e["raw"],
                "st_raw": nxt["raw"],
                "mode": "pair",
            })

    # Pass 2: Non-adjacent subnet AP/ST pairs sharing the exact same USID (e.g. 5811, 5705)
    rem_ap_by_usid = {}
    rem_st_by_usid = {}
    for e in entries:
        if e["ip"] in used_ips or not e["usid"]:
            continue
        if e["role"] == "ap":
            rem_ap_by_usid.setdefault(e["usid"], []).append(e)
        elif e["role"] == "st":
            rem_st_by_usid.setdefault(e["usid"], []).append(e)

    for ucode, ap_list in rem_ap_by_usid.items():
        st_list = rem_st_by_usid.get(ucode) or []
        if len(ap_list) == 1 and len(st_list) == 1:
            ap_e, st_e = ap_list[0], st_list[0]
            used_ips.add(ap_e["ip"])
            used_ips.add(st_e["ip"])
            paired.append({
                "id": f"W:{ap_e['ip']}",
                "name": _pick_best_name(ap_e, st_e),
                "usid": ucode,
                "ap_ip": ap_e["ip"],
                "st_ip": st_e["ip"],
                "ap_raw": ap_e["raw"],
                "st_raw": st_e["raw"],
                "mode": "pair",
            })

    # Pass 3: Remaining standalone single-IP wireless nodes (AP-only, ST-only, or Routerboard)
    for e in sorted(entries, key=lambda x: x["ip_int"]):
        if e["ip"] in used_ips:
            continue
        used_ips.add(e["ip"])
        is_ap = (e["role"] == "ap")
        is_st = (e["role"] == "st")
        paired.append({
            "id": f"W:{e['ip']}",
            "name": e["name"] or e["raw"] or e["ip"],
            "usid": e["usid"],
            "ap_ip": e["ip"] if is_ap else "",
            "st_ip": e["ip"] if is_st else ("" if is_ap else e["ip"]),
            "ap_raw": e["raw"] if is_ap else "",
            "st_raw": e["raw"] if not is_ap else "",
            "mode": "ap_only" if is_ap else ("st_only" if is_st else "single"),
        })

    paired.sort(key=lambda x: (x["name"].lower(), x["id"]))
    return paired


# ---------- Native Windows ICMP Engine (iphlpapi.dll) ----------

_wl_iphlpapi = None
if os.name == "nt":
    try:
        _wl_iphlpapi = _wl_ctypes.windll.iphlpapi
        _wl_iphlpapi.IcmpCreateFile.restype = _wl_ctypes.c_void_p
        _wl_iphlpapi.IcmpCloseHandle.argtypes = [_wl_ctypes.c_void_p]
        _wl_iphlpapi.IcmpCloseHandle.restype = _wl_ctypes.c_bool
        _wl_iphlpapi.IcmpSendEcho.argtypes = [
            _wl_ctypes.c_void_p,   # IcmpHandle
            _wl_ctypes.c_uint32,   # DestinationAddress (network byte order)
            _wl_ctypes.c_void_p,   # RequestData
            _wl_ctypes.c_uint16,   # RequestSize
            _wl_ctypes.c_void_p,   # RequestOptions
            _wl_ctypes.c_void_p,   # ReplyBuffer
            _wl_ctypes.c_uint32,   # ReplySize
            _wl_ctypes.c_uint32,   # Timeout (ms)
        ]
        _wl_iphlpapi.IcmpSendEcho.restype = _wl_ctypes.c_uint32
    except Exception:
        _wl_iphlpapi = None


def _wl_ping_once_win(ip_str, timeout_ms=WIRELESS_PING_TIMEOUT_MS):
    """Sends a single native Windows ICMP echo request. Returns (is_up: bool, rtt_ms: int|None)."""
    if not _wl_iphlpapi:
        return _wl_ping_once_subprocess(ip_str, timeout_ms)
    try:
        dest_addr = _wl_struct.unpack("<I", socket.inet_aton(ip_str))[0]
    except Exception:
        return False, None

    handle = _wl_iphlpapi.IcmpCreateFile()
    if not handle or handle == _wl_ctypes.c_void_p(-1).value:
        return False, None
    try:
        payload = b"ORION-NOC-WL-PING"
        reply_buf = _wl_ctypes.create_string_buffer(256)
        cnt = _wl_iphlpapi.IcmpSendEcho(
            handle,
            dest_addr,
            payload,
            len(payload),
            None,
            reply_buf,
            len(reply_buf),
            int(timeout_ms),
        )
        if cnt > 0:
            # First 3 ULONGs of ICMP_ECHO_REPLY are Address(0), Status(4), RoundTripTime(8) on x86 & x64
            _addr, status, rtt_ms = _wl_struct.unpack_from("<III", reply_buf.raw, 0)
            if status == 0:  # IP_SUCCESS
                return True, int(rtt_ms)
        return False, None
    except Exception:
        return False, None
    finally:
        try:
            _wl_iphlpapi.IcmpCloseHandle(handle)
        except Exception:
            pass


def _wl_ping_once_subprocess(ip_str, timeout_ms=WIRELESS_PING_TIMEOUT_MS):
    """Cross-platform fallback if iphlpapi.dll is unavailable."""
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            ["ping", "-n", "1", "-w", str(int(timeout_ms)), ip_str],
            capture_output=True,
            text=True,
            timeout=3,
            creationflags=no_win,
        )
        if proc.returncode == 0:
            m = re.search(r"time[=<]\s*(\d+)\s*ms", proc.stdout or "", re.IGNORECASE)
            return True, (int(m.group(1)) if m else 1)
    except Exception:
        pass
    return False, None


def _wl_ping_ip_reliable(ip_str):
    """Pings an IP once; if missed, retries up to WIRELESS_RETRY_COUNT times before declaring down."""
    ok, rtt = _wl_ping_once_win(ip_str, WIRELESS_PING_TIMEOUT_MS)
    if ok:
        return True, rtt
    for _ in range(WIRELESS_RETRY_COUNT):
        time.sleep(0.15)
        ok, rtt = _wl_ping_once_win(ip_str, WIRELESS_PING_TIMEOUT_MS)
        if ok:
            return True, rtt
    return False, None


# ---------- Persistence ----------

def _load_wireless_clients_and_state():
    global _wl_clients, _wl_prev_status, _wl_down_since
    loaded_clients = []
    if os.path.exists(WIRELESS_CLIENTS_FILE):
        try:
            with open(WIRELESS_CLIENTS_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, list):
                loaded_clients = raw
        except Exception:
            loaded_clients = []

    if not loaded_clients and os.path.exists(WIRELESS_SEED_CSV_FILE):
        try:
            with open(WIRELESS_SEED_CSV_FILE, "r", encoding="utf-8", errors="ignore") as f:
                loaded_clients = parse_solarwinds_wireless_csv(f.read())
            if loaded_clients:
                _save_wireless_clients_list(loaded_clients)
        except Exception:
            loaded_clients = []

    with _wl_lock:
        _wl_clients = loaded_clients

    if os.path.exists(WIRELESS_STATE_FILE):
        try:
            with open(WIRELESS_STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
            if isinstance(st, dict):
                now_chk = datetime.now()
                clean_ds = {}
                for k, v in (st.get("down_since") or {}).items():
                    if not isinstance(v, str):
                        continue
                    try:
                        dt = datetime.fromisoformat(v)
                        if dt.year >= 2020 and dt <= now_chk + timedelta(minutes=5):
                            clean_ds[str(k)] = min(dt, now_chk).isoformat(timespec="seconds")
                    except Exception:
                        pass
                with _wl_lock:
                    _wl_down_since = clean_ds
                    _wl_prev_status = {str(k): str(v) for k, v in (st.get("prev_status") or {}).items() if isinstance(v, str)}
        except Exception:
            pass


def _save_wireless_clients_list(clients_list):
    try:
        tmp = WIRELESS_CLIENTS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(clients_list, f, ensure_ascii=False, indent=1)
        os.replace(tmp, WIRELESS_CLIENTS_FILE)
    except Exception:
        pass


def _save_wireless_state():
    try:
        with _wl_lock:
            payload = {
                "down_since": dict(_wl_down_since),
                "prev_status": dict(_wl_prev_status),
            }
        tmp = WIRELESS_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        os.replace(tmp, WIRELESS_STATE_FILE)
    except Exception:
        pass


# ---------- Client CRUD & CSV Import ----------

def import_wireless_csv(csv_text, mode="merge"):
    """Imports a SolarWinds Network Monitor CSV export (merge with existing or replace)."""
    parsed = parse_solarwinds_wireless_csv(csv_text)
    if not parsed:
        return {"ok": False, "error": "No valid IPv4 entries found in CSV."}

    with _wl_lock:
        if not _wl_clients:
            _load_wireless_clients_and_state()
        if mode == "replace":
            new_list = parsed
            added = len(parsed)
            updated = 0
        else:
            existing_map = {c["id"]: dict(c) for c in _wl_clients}
            added = 0
            updated = 0
            for c in parsed:
                if c["id"] in existing_map:
                    existing_map[c["id"]] = c
                    updated += 1
                else:
                    existing_map[c["id"]] = c
                    added += 1
            new_list = sorted(existing_map.values(), key=lambda x: (x["name"].lower(), x["id"]))
        _wl_clients[:] = new_list

    _save_wireless_clients_list(new_list)
    poll_wireless_clients_once()
    return {
        "ok": True,
        "added": added,
        "updated": updated,
        "total_clients": len(new_list),
        "data": get_wireless_full_data(force=False),
    }


def add_wireless_client(name, ap_ip="", st_ip="", usid=""):
    """Manually adds or updates a wireless client (paired AP+ST or single IP)."""
    nm = (name or "").strip()
    ap = (ap_ip or "").strip()
    st = (st_ip or "").strip()
    uc = (usid or "").strip().upper()

    if not nm:
        return {"ok": False, "error": "Client name is required."}
    if not ap and not st:
        return {"ok": False, "error": "At least one IP address (AP IP or ST IP) is required."}
    if ap and not _WL_IPV4_RE.match(ap):
        return {"ok": False, "error": f"Invalid AP IP address: {ap}"}
    if st and not _WL_IPV4_RE.match(st):
        return {"ok": False, "error": f"Invalid ST IP address: {st}"}

    primary_ip = ap or st
    item_id = f"W:{primary_ip}"
    mode = "pair" if (ap and st) else ("ap_only" if ap else "st_only")
    entry = {
        "id": item_id,
        "name": nm,
        "usid": uc,
        "ap_ip": ap,
        "st_ip": st,
        "ap_raw": f"AP-{uc}-{ap}({nm})" if ap else "",
        "st_raw": f"ST-{uc}-{st}({nm})" if st else "",
        "mode": mode,
    }

    with _wl_lock:
        existing_map = {c["id"]: c for c in _wl_clients}
        existing_map[item_id] = entry
        new_list = sorted(existing_map.values(), key=lambda x: (x["name"].lower(), x["id"]))
        _wl_clients[:] = new_list

    _save_wireless_clients_list(new_list)
    poll_wireless_clients_once()
    return {"ok": True, "client": entry, "data": get_wireless_full_data(force=False)}


def edit_wireless_client(old_id, name, ap_ip="", st_ip="", usid=""):
    """Edits an existing wireless client's name, AP IP, ST IP, or USID (migrating notes/state if primary IP changes)."""
    oid = (old_id or "").strip()
    nm = (name or "").strip()
    ap = (ap_ip or "").strip()
    st = (st_ip or "").strip()
    uc = (usid or "").strip().upper()

    if not oid:
        return {"ok": False, "error": "Missing original client id."}
    if not nm:
        return {"ok": False, "error": "Client name is required."}
    if not ap and not st:
        return {"ok": False, "error": "At least one IP address (AP IP or ST IP) is required."}
    if ap and not _WL_IPV4_RE.match(ap):
        return {"ok": False, "error": f"Invalid AP IP address: {ap}"}
    if st and not _WL_IPV4_RE.match(st):
        return {"ok": False, "error": f"Invalid ST IP address: {st}"}

    new_id = f"W:{ap or st}"
    mode = "pair" if (ap and st) else ("ap_only" if ap else "st_only")
    updated_entry = {
        "id": new_id,
        "name": nm,
        "usid": uc,
        "ap_ip": ap,
        "st_ip": st,
        "ap_raw": f"AP-{uc}-{ap}({nm})" if ap else "",
        "st_raw": f"ST-{uc}-{st}({nm})" if st else "",
        "mode": mode,
    }

    with _wl_lock:
        existing_map = {c["id"]: c for c in _wl_clients}
        if oid not in existing_map:
            return {"ok": False, "error": "Original client not found."}
        if new_id != oid and new_id in existing_map:
            return {"ok": False, "error": f"Another wireless client already uses {ap or st} ({existing_map[new_id]['name']})."}
        existing_map.pop(oid, None)
        existing_map[new_id] = updated_entry
        new_list = sorted(existing_map.values(), key=lambda x: (x["name"].lower(), x["id"]))
        _wl_clients[:] = new_list
        if new_id != oid:
            if oid in _wl_down_since:
                _wl_down_since[new_id] = _wl_down_since.pop(oid)
            if oid in _wl_prev_status:
                _wl_prev_status[new_id] = _wl_prev_status.pop(oid)

    # Migrate incident note/status/ignored if primary IP changed
    if new_id != oid:
        try:
            with notes_lock:
                old_note = incident_notes.pop(oid, None)
                if old_note:
                    incident_notes[new_id] = old_note
            if old_note:
                save_notes()
        except Exception:
            pass

    _save_wireless_clients_list(new_list)
    _save_wireless_state()
    poll_wireless_clients_once()
    return {"ok": True, "client": updated_entry, "data": get_wireless_full_data(force=False)}


def delete_wireless_client(item_id):
    """Permanently removes a wireless client from monitoring."""
    iid = (item_id or "").strip()
    if not iid:
        return {"ok": False, "error": "Missing client id."}
    with _wl_lock:
        before = len(_wl_clients)
        new_list = [c for c in _wl_clients if c.get("id") != iid]
        if len(new_list) == before:
            return {"ok": False, "error": "Client not found."}
        _wl_clients[:] = new_list
        _wl_down_since.pop(iid, None)
        _wl_prev_status.pop(iid, None)

    _save_wireless_clients_list(new_list)
    _save_wireless_state()
    poll_wireless_clients_once()
    return {"ok": True, "data": get_wireless_full_data(force=False)}


# ---------- Polling Loop ----------

def poll_wireless_clients_once():
    """Runs one high-speed concurrent ICMP sweep across all wireless AP & ST IPs."""
    if not _wl_poll_exec_lock.acquire(blocking=False):
        with _wl_poll_exec_lock:
            return latest_wireless_summary
    try:
        return _poll_wireless_clients_once_locked()
    finally:
        _wl_poll_exec_lock.release()


def _poll_wireless_clients_once_locked():
    global latest_wireless_summary, _wl_initialized

    with _wl_lock:
        if not _wl_clients:
            _load_wireless_clients_and_state()
        clients_snap = [dict(c) for c in _wl_clients]

    if not clients_snap:
        with _wl_lock:
            latest_wireless_summary = {
                "ok": True,
                "state": "ready",
                "checked_at": datetime.now().strftime("%H:%M:%S"),
                "checked_epoch": int(time.time() * 1000),
                "total_clients": 0,
                "total_ips": 0,
                "up_clients": 0,
                "down_clients": 0,
                "ignored_down_clients": 0,
                "ap_down_count": 0,
                "st_down_count": 0,
                "down_items": [],
                "all_clients": [],
                "error": "",
            }
        return latest_wireless_summary

    unique_ips = set()
    for c in clients_snap:
        if c.get("ap_ip"):
            unique_ips.add(c["ap_ip"])
        if c.get("st_ip"):
            unique_ips.add(c["st_ip"])

    ping_results = {}  # ip -> (is_up, rtt_ms)
    with _wl_Pool(max_workers=min(WIRELESS_MAX_WORKERS, max(4, len(unique_ips)))) as pool:
        futs = {pool.submit(_wl_ping_ip_reliable, ip): ip for ip in unique_ips}
        for fut, ip in futs.items():
            try:
                ping_results[ip] = fut.result()
            except Exception:
                ping_results[ip] = (False, None)

    now_dt = datetime.now()
    with notes_lock:
        notes_snap = dict(incident_notes)

    all_out = []
    down_out = []
    ap_down_cnt = 0
    st_down_cnt = 0

    for c in clients_snap:
        item_id = c["id"]
        ap_ip = c.get("ap_ip") or ""
        st_ip = c.get("st_ip") or ""
        mode = c.get("mode") or ("pair" if (ap_ip and st_ip) else ("ap_only" if ap_ip else "st_only"))

        ap_up, ap_rtt = ping_results.get(ap_ip, (None, None)) if ap_ip else (None, None)
        st_up, st_rtt = ping_results.get(st_ip, (None, None)) if st_ip else (None, None)

        if mode == "pair":
            if ap_up and st_up:
                is_up = True
                fault_type = "ok"
                fault_label = "Online (AP & ST UP)"
            elif ap_up and not st_up:
                is_up = False
                fault_type = "st_down"
                fault_label = "Client / ST Down (AP Online)"
            elif not ap_up and not st_up:
                is_up = False
                fault_type = "ap_down"
                fault_label = "AP / Tower Down (Both Offline)"
            else:
                is_up = False
                fault_type = "ap_only"
                fault_label = "AP Unreachable (ST Online)"
        else:
            single_up = ap_up if ap_ip else st_up
            if single_up:
                is_up = True
                fault_type = "ok"
                fault_label = "Online"
            else:
                is_up = False
                fault_type = "ap_down" if mode == "ap_only" else "st_down"
                fault_label = "AP Offline (Unreachable)" if mode == "ap_only" else "Client / ST Offline"

        note_entry = dict(notes_snap.get(item_id) or {})
        st_val = note_entry.get("status", "")
        note_val = note_entry.get("note", "")
        note_at = note_entry.get("updated_at", "")
        is_ignored = (st_val == "ignored")

        with _wl_lock:
            prev_st = _wl_prev_status.get(item_id)
            saved_since_iso = _wl_down_since.get(item_id)

        if not is_up:
            since_dt = None
            if saved_since_iso:
                try:
                    dt_s = datetime.fromisoformat(saved_since_iso)
                    if dt_s.year >= 2020 and dt_s <= now_dt + timedelta(minutes=5):
                        since_dt = min(dt_s, now_dt)
                except Exception:
                    since_dt = None
            if since_dt is None:
                since_dt = now_dt
            since_iso = since_dt.isoformat(timespec="seconds")

            with _wl_lock:
                _wl_down_since[item_id] = since_iso
                _wl_prev_status[item_id] = "down"

            if not is_ignored:
                if fault_type in ("ap_down", "ap_only"):
                    ap_down_cnt += 1
                else:
                    st_down_cnt += 1

            if _wl_initialized and prev_st == "up" and not is_ignored:
                try:
                    ip_desc = f"AP: {ap_ip} | ST: {st_ip}" if (ap_ip and st_ip) else (ap_ip or st_ip)
                    notify(
                        "🔴 Wireless Client DOWN",
                        f"{c['name']} ({ip_desc})\nStatus: {fault_label}",
                        sound="down",
                    )
                except Exception:
                    pass
        else:
            since_iso = ""
            if _wl_initialized and prev_st == "down":
                rec_down_dt = now_dt
                if saved_since_iso:
                    try:
                        rec_down_dt = datetime.fromisoformat(saved_since_iso)
                    except Exception:
                        rec_down_dt = now_dt
                try:
                    ip_tag = f"AP {ap_ip} / ST {st_ip}" if (ap_ip and st_ip) else (ap_ip or st_ip)
                    record_recovery(
                        map_name="Wireless Clients",
                        netobject_id=item_id,
                        name=f"{c['name']} ({ip_tag})",
                        pop_name=f"USID {c['usid']}" if c.get("usid") else "Wireless",
                        down_dt=rec_down_dt,
                        up_dt=now_dt,
                        source="Wireless ICMP",
                    )
                except Exception:
                    pass
                if not is_ignored:
                    try:
                        notify(
                            "🟢 Wireless Client UP - Recovered",
                            f"{c['name']} ({ap_ip or st_ip})",
                            sound="up",
                        )
                    except Exception:
                        pass
            with _wl_lock:
                _wl_down_since.pop(item_id, None)
                _wl_prev_status[item_id] = "up"
            # If a Wireless client is ONLINE (UP), clear any stale outage/ignored status so active clients
            # never silently miss future outages. Permanently DOWN clients remain ignored indefinitely.
            if st_val or note_val:
                try:
                    set_note(item_id, "", "")
                except Exception:
                    pass
                st_val = ""
                note_val = ""
                note_at = ""
                is_ignored = False

        # Build concise port/IP badge text for front dashboard cards
        if ap_ip and st_ip:
            port_label = f"AP {ap_ip} · ST {st_ip}"
        elif ap_ip:
            port_label = f"AP {ap_ip}"
        else:
            port_label = f"ST {st_ip}"

        obj = {
            "id": item_id,
            "map": "Wireless Clients",
            "name": c["name"],
            "usid": c.get("usid") or "",
            "pop": f"USID {c['usid']}" if c.get("usid") else "Wireless",
            "port": port_label,
            "mode": mode,
            "ap_ip": ap_ip,
            "st_ip": st_ip,
            "ap_up": ap_up,
            "st_up": st_up,
            "ap_rtt": ap_rtt,
            "st_rtt": st_rtt,
            "is_up": is_up,
            "fault_type": fault_type,
            "fault_label": fault_label,
            "since_iso": since_iso,
            "status": st_val,
            "note": note_val,
            "note_at": note_at,
            "is_wireless": True,
        }
        all_out.append(obj)
        if not is_up:
            down_out.append(obj)

    # Sort down items: AP/Tower down first, then newest down first
    down_out.sort(key=lambda x: (0 if x["fault_type"] == "ap_down" else 1, x.get("since_iso") or ""), reverse=False)
    down_out.sort(key=lambda x: x.get("since_iso") or "", reverse=True)
    all_out.sort(
        key=lambda x: (
            0 if (not x["is_up"] and x.get("status") != "ignored") else (1 if not x["is_up"] else 2),
            x["name"].lower(),
        )
    )

    active_down_cnt = sum(1 for x in down_out if x.get("status") != "ignored")
    ign_down_cnt = sum(1 for x in down_out if x.get("status") == "ignored")
    up_cnt = sum(1 for x in all_out if x["is_up"])

    with _wl_lock:
        _wl_initialized = True
        latest_wireless_summary = {
            "ok": True,
            "state": "ready",
            "checked_at": now_dt.strftime("%H:%M:%S"),
            "checked_epoch": int(time.time() * 1000),
            "total_clients": len(all_out),
            "total_ips": len(unique_ips),
            "up_clients": up_cnt,
            "down_clients": active_down_cnt,
            "ignored_down_clients": ign_down_cnt,
            "ap_down_count": ap_down_cnt,
            "st_down_count": st_down_cnt,
            "down_items": down_out,
            "all_clients": all_out,
            "error": "",
        }

    _save_wireless_state()
    try:
        latest_data["wireless_summary"] = get_wireless_summary_for_poll()
    except Exception:
        pass
    return latest_wireless_summary


def get_wireless_summary_for_poll():
    """Returns a lightweight live-synced snapshot of DOWN wireless clients for `/data.json`."""
    with _wl_lock:
        snap = dict(latest_wireless_summary)
        down_copy = [dict(x) for x in (snap.get("down_items") or [])]

    with notes_lock:
        notes_snap = dict(incident_notes)

    active_down = 0
    ign_down = 0
    ap_down = 0
    st_down = 0
    for item in down_copy:
        n = notes_snap.get(item["id"]) or {}
        st = n.get("status", "")
        item["status"] = st
        item["note"] = n.get("note", "")
        item["note_at"] = n.get("updated_at", "")
        if st == "ignored":
            ign_down += 1
        else:
            active_down += 1
            if item.get("fault_type") in ("ap_down", "ap_only"):
                ap_down += 1
            else:
                st_down += 1

    snap["down_items"] = down_copy
    snap["down_clients"] = active_down
    snap["ignored_down_clients"] = ign_down
    snap["ap_down_count"] = ap_down
    snap["st_down_count"] = st_down
    snap.pop("all_clients", None)
    return snap


def get_wireless_full_data(force=False):
    """Returns full wireless clients dataset (UP + DOWN + Ignored) for the dedicated page."""
    if force or latest_wireless_summary.get("state") == "initializing":
        poll_wireless_clients_once()

    with _wl_lock:
        snap = dict(latest_wireless_summary)
        all_copy = [dict(x) for x in (snap.get("all_clients") or [])]

    with notes_lock:
        notes_snap = dict(incident_notes)

    active_down = 0
    ign_down = 0
    up_cnt = 0
    ap_down = 0
    st_down = 0
    down_copy = []

    for item in all_copy:
        n = notes_snap.get(item["id"]) or {}
        st = n.get("status", "")
        item["status"] = st
        item["note"] = n.get("note", "")
        item["note_at"] = n.get("updated_at", "")
        if item["is_up"]:
            up_cnt += 1
        else:
            down_copy.append(item)
            if st == "ignored":
                ign_down += 1
            else:
                active_down += 1
                if item.get("fault_type") in ("ap_down", "ap_only"):
                    ap_down += 1
                else:
                    st_down += 1

    snap["all_clients"] = all_copy
    snap["down_items"] = down_copy
    snap["up_clients"] = up_cnt
    snap["down_clients"] = active_down
    snap["ignored_down_clients"] = ign_down
    snap["ap_down_count"] = ap_down
    snap["st_down_count"] = st_down
    return snap


def wireless_monitor_loop():
    """Background daemon loop polling all Wireless Clients via fast ICMP every 20 seconds."""
    _load_wireless_clients_and_state()
    time.sleep(2)
    while True:
        try:
            poll_wireless_clients_once()
        except Exception as e:
            print(f"[wireless monitor error] {e}")
        time.sleep(WIRELESS_POLL_INTERVAL)
