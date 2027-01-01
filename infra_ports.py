"""
INFRA Ports Optical Signal & Description Monitor Module
-------------------------------------------------------
Scans every Juniper POP / Core switch (from Orion.Nodes + _KNOWN_SWITCH_IPS)
via NETCONF and displays ONLY ports whose interface description (physical or
logical unit) contains 'INFRA' (case-insensitive), along with live optical
Tx / Rx / Threshold signals and UP/DOWN status.

Loaded directly into orion_dashboard.py namespace alongside juniper_switch.py,
and can also be run standalone via `python infra_ports.py`.
"""

import os
import re
import json
import time
import math
import threading
import concurrent.futures
from datetime import datetime, timedelta

INFRA_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "infra_ports_state.json")
INFRA_EXCEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "infra_signal_reports")
INFRA_POLL_INTERVAL = 5         # target 5 seconds between automatic full-network scans (non-overlapping)
INFRA_EXCEL_INTERVAL_SEC = 5 * 3600  # auto-export Excel (.xlsx) every 5 hours
INFRA_MAX_WORKERS = 16          # concurrent NETCONF switch connections for fast 5s-target sweeps

# Routers (R1/R2/RE0/RS1/BNG), QFX switches (including MLT-1520-QFX-M2, FSD-1504DG-QFX),
# and auth-restricted IPs must NEVER be queried by infra_ports to avoid lock-attempt logs.
_EXCLUDED_SWITCH_IPS = {
    "172.30.70.34",    # FSD-1504DG-QFX
    "149.40.227.159",  # FSD-1504DG-R1--re0
    "149.40.227.161",  # ISB-1501UP-R1
    "172.30.30.6",     # LHE-1501JH-R2
    "172.25.25.119",   # LHE-1501JH-RS1
    "103.125.177.89",  # LHE-1501JH-TUFA-TEL-BNG-R1
    "172.30.30.150",   # FSD-1504DG-W1 (auth restricted)
    "10.25.25.102",    # Auth restricted / router or QFX
    "103.12.196.10",   # Auth restricted / router or QFX
    "103.125.177.10",  # Auth restricted / router or QFX
    "103.125.177.88",  # Auth restricted / router or QFX
    "103.125.178.34",  # SSH banner restricted
    "103.163.49.255",  # Auth restricted / router or QFX
    "172.20.20.122",   # Auth restricted / router or QFX
    "172.30.24.16",    # Auth restricted / router or QFX
}
_EXCLUDED_NAME_RE = re.compile(
    r"(?:--re0|qfx|-r1\b|-r2\b|\bbng\b|-rs1\b|lhe-1501-r1|mlt-1520-qfx)",
    re.IGNORECASE,
)
_DESC_MATCH_RE = re.compile(r"(?:infra|metro|uplink)", re.IGNORECASE)
# Monitor ONLY physical optical ports (et-* and xe-*); exclude LAGs (ae*), logical (irb/vlan), and 1G copper (ge-*)
_PHYSICAL_INFRA_PORT_RE = re.compile(r"^(?:et|xe)-\d+/\d+/\d+(?::\d+)?$", re.IGNORECASE)


def _is_physical_infra_port(port_name):
    return bool(port_name and _PHYSICAL_INFRA_PORT_RE.fullmatch(str(port_name).strip()))


def _format_bps(bps_val):
    try:
        v = float(bps_val)
    except (TypeError, ValueError):
        return "-"
    if v < 0:
        return "-"
    if v >= 1e9:
        return f"{v / 1e9:.2f} Gbps"
    if v >= 1e6:
        return f"{v / 1e6:.1f} Mbps"
    if v >= 1e3:
        return f"{v / 1e3:.0f} Kbps"
    return f"{int(v)} bps"


def _format_bytes(byte_val):
    try:
        v = float(byte_val)
    except (TypeError, ValueError):
        return "-"
    if v < 0:
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if v < 1024.0 or unit == "PB":
            return f"{v:.1f} {unit}" if unit != "B" else f"{int(v)} B"
        v /= 1024.0
    return f"{v:.1f} PB"


_prev_byte_counters = {}  # port_id -> (ts, in_bytes, out_bytes) for exact delta-byte avg bps


def _parse_speed_bps(speed_str):
    """Converts Junos speed text like '100Gbps', '10Gbps', '40Gbps', '1000mbps' to bps."""
    s = str(speed_str or "").strip().lower()
    if not s:
        return None
    m = re.search(r"([\d.]+)\s*([tgkm]?)bps", s)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2)
    mult = {"t": 1e12, "g": 1e9, "m": 1e6, "k": 1e3, "": 1.0}.get(unit, 1.0)
    return val * mult if val > 0 else None


def _safe_int(text_val):
    try:
        return int(str(text_val).strip())
    except Exception:
        return None

_infra_lock = threading.Lock()
_infra_exec_lock = threading.Lock()
_infra_by_switch = {}           # ip -> per-switch scan record
_infra_auto_excluded_ips = set()  # legacy placeholder (kept empty; transient auth errors now use temporary cooldown)
_infra_auth_cooldown = {}           # ip -> unlock epoch timestamp (15-min cooldown, NEVER permanent blacklist)
_INFRA_AUTH_COOLDOWN_SEC = 900
_PROTECTED_CORE_SWITCH_IPS = {
    "10.251.100.1",  # LHE-1501JH-GR (GR-RING)
    "10.252.100.1",  # LHE-1501JH-IQ (IQ-RING)
    "10.253.100.1",  # LHE-1501JH-DR (DR-RING)
    "10.250.100.1",  # LHE-1501JH-RS2
}
_infra_last_excel_ts = 0.0
_infra_last_excel_file = ""
_infra_last_excel_at = "-"

latest_infra_summary = {
    "ok": True,
    "state": "initializing",
    "checked_at": "-",
    "checked_epoch": 0,
    "total_switches": 0,
    "scanned_switches": 0,
    "unreachable_switches": 0,
    "excluded_switches": 0,
    "switches_with_infra": 0,
    "total_ports": 0,
    "ok_ports": 0,
    "weak_ports": 0,
    "down_ports": 0,
    "no_optics_ports": 0,
    "last_excel_at": "-",
    "last_excel_file": "",
    "next_excel_in_min": 300,
    "ports": [],
    "switches": [],
    "failed_switches": [],
    "error": "",
}


def _is_excluded_switch(ip, name="", machine_type=""):
    ip = (ip or "").strip()
    if ip in _EXCLUDED_SWITCH_IPS:
        return True
    if ip not in _PROTECTED_CORE_SWITCH_IPS:
        unlock_ts = _infra_auth_cooldown.get(ip, 0.0)
        if unlock_ts > time.time():
            return True
    for txt in (name, machine_type):
        if txt and _EXCLUDED_NAME_RE.search(txt):
            return True
    return False


def _infra_port_sort_key(port_name):
    p = (port_name or "").lower()
    nums = [int(x) for x in re.findall(r"\d+", p)]
    prefix = re.sub(r"[\d/\-.:]+", "", p)
    return (prefix, nums, p)


def _load_infra_state():
    global _infra_by_switch, latest_infra_summary, _infra_auto_excluded_ips
    global _infra_last_excel_ts, _infra_last_excel_file, _infra_last_excel_at
    if not os.path.exists(INFRA_STATE_FILE):
        return
    try:
        with open(INFRA_STATE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return
        # Ignore legacy permanent auto_excluded_ips so previously healthy switches (GR/IQ/FS/SK/PG) always recover
        _infra_auto_excluded_ips = set()
        _infra_last_excel_ts = float(raw.get("last_excel_ts") or 0.0)
        _infra_last_excel_file = str(raw.get("last_excel_file") or "")
        _infra_last_excel_at = str(raw.get("last_excel_at") or "-")
        by_sw = raw.get("by_switch")
        if isinstance(by_sw, dict):
            _infra_by_switch = {}
            for k, v in by_sw.items():
                if _is_excluded_switch(k, (v or {}).get("name", "")):
                    continue
                rec = dict(v) if isinstance(v, dict) else {}
                if isinstance(rec.get("ports"), list):
                    rec["ports"] = [p for p in rec["ports"] if _is_physical_infra_port(p.get("port"))]
                if isinstance(rec.get("cached_ports"), list):
                    rec["cached_ports"] = [p for p in rec["cached_ports"] if _is_physical_infra_port(p.get("port"))]
                _infra_by_switch[k] = rec
        summary = raw.get("summary")
        if isinstance(summary, dict) and summary.get("ports") is not None:
            summary["state"] = "cached"
            summary["ports"] = [
                p for p in (summary.get("ports") or [])
                if not _is_excluded_switch(p.get("switch_ip", ""), p.get("switch_name", ""))
                and _is_physical_infra_port(p.get("port"))
            ]
            summary["failed_switches"] = [
                fs for fs in (summary.get("failed_switches") or [])
                if not _is_excluded_switch(fs.get("ip", ""), fs.get("name", ""))
            ]
            summary["last_excel_at"] = _infra_last_excel_at
            summary["last_excel_file"] = _infra_last_excel_file
            with _infra_lock:
                latest_infra_summary = summary
    except Exception:
        pass


def _save_infra_state():
    try:
        with _infra_lock:
            by_sw_copy = dict(_infra_by_switch)
            sum_copy = dict(latest_infra_summary)
            ex_copy = sorted(_infra_auto_excluded_ips)
            xl_ts = _infra_last_excel_ts
            xl_file = _infra_last_excel_file
            xl_at = _infra_last_excel_at
        payload = {
            "saved_at": datetime.now().isoformat(timespec="seconds"),
            "auto_excluded_ips": ex_copy,
            "last_excel_ts": xl_ts,
            "last_excel_file": xl_file,
            "last_excel_at": xl_at,
            "by_switch": by_sw_copy,
            "summary": sum_copy,
        }
        tmp = INFRA_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, INFRA_STATE_FILE)
    except Exception:
        pass


def _collect_target_switches():
    """Collects all Juniper/known switches from Orion.Nodes + _KNOWN_SWITCH_IPS."""
    switches = {}  # ip -> meta dict

    ips_quoted = ",".join(f"'{ip}'" for ip in _KNOWN_SWITCH_IPS)
    try:
        node_rows = swis_query(f"""
            SELECT NodeID, Caption, IPAddress, Status, Vendor, MachineType, SysObjectID
            FROM Orion.Nodes
            WHERE Vendor LIKE '%Juniper%' OR IPAddress IN ({ips_quoted})
            ORDER BY Caption
        """) or []
    except Exception:
        node_rows = []

    # Also include any switch in Orion that has an interface with INFRA/METRO/UPLINK in its alias/caption
    try:
        infra_nodes = swis_query("""
            SELECT DISTINCT I.Node.NodeID AS NodeID, I.Node.Caption AS Caption,
                   I.Node.IPAddress AS IPAddress, I.Node.Status AS Status,
                   I.Node.Vendor AS Vendor, I.Node.MachineType AS MachineType,
                   I.Node.SysObjectID AS SysObjectID
            FROM Orion.NPM.Interfaces I
            WHERE I.InterfaceAlias LIKE '%INFRA%' OR I.Caption LIKE '%INFRA%'
               OR I.InterfaceAlias LIKE '%METRO%' OR I.Caption LIKE '%METRO%'
               OR I.InterfaceAlias LIKE '%UPLINK%' OR I.Caption LIKE '%UPLINK%'
        """) or []
    except Exception:
        infra_nodes = []

    for r in node_rows + infra_nodes:
        ip = (r.get("IPAddress") or "").strip()
        if not ip or not _IPV4_RE.fullmatch(ip):
            continue
        vendor = (r.get("Vendor") or "").strip()
        ven_low = vendor.lower()
        # Skip non-Juniper devices that do not support Juniper NETCONF (unless explicitly in _KNOWN_SWITCH_IPS)
        if ip not in _KNOWN_SWITCH_IPS and any(v in ven_low for v in ("cisco", "mikro", "windows", "linux", "vmware", "huawei")):
            continue
        caption = (r.get("Caption") or ip).strip()
        if _is_excluded_switch(ip, caption, r.get("MachineType") or ""):
            continue
        if ip in switches:
            continue
        model, cat, cat_lbl = _classify_pop_node(caption, r.get("SysObjectID"), vendor, r.get("MachineType"))
        switches[ip] = {
            "ip": ip,
            "name": caption,
            "node_id": r.get("NodeID"),
            "node_up": r.get("Status") == 1,
            "model": model,
            "category": cat,
            "cat_label": cat_lbl,
        }

    for ip in _KNOWN_SWITCH_IPS:
        if _is_excluded_switch(ip):
            continue
        if ip not in switches:
            switches[ip] = {
                "ip": ip,
                "name": ip,
                "node_id": None,
                "node_up": True,
                "model": "Juniper",
                "category": "ip_only",
                "cat_label": "Juniper Switch",
            }

    return sorted(switches.values(), key=lambda x: x["name"].upper())


def _scan_single_switch_infra(sw_meta, sw_user, sw_pass):
    """Connects to one Juniper switch via NETCONF and extracts ONLY ports whose
    physical or logical description contains 'INFRA' (case-insensitive), along
    with their optical Tx / Rx / Threshold signals and UP/DOWN status."""
    ip = sw_meta["ip"]
    with _switch_locks_guard:
        lock = _switch_locks.setdefault(ip, threading.Lock())

    hostname = ""
    raw_model = ""
    info_xml = None
    optics_xml = None

    try:
        from jnpr.junos import Device
        with lock:
            dev = Device(host=ip, user=sw_user, password=sw_pass, timeout=10)
            dev.open()
            try:
                dev.timeout = 35
                try:
                    facts = dict(dev.facts or {})
                    hostname = (facts.get("hostname") or "").strip()
                    raw_model = (facts.get("model") or "").strip()
                except Exception:
                    pass
                try:
                    info_xml = dev.rpc.get_interface_information(detail=True)
                except Exception:
                    info_xml = dev.rpc.get_interface_information()
                try:
                    optics_xml = dev.rpc.get_interface_optics_diagnostics_information()
                except Exception:
                    optics_xml = None
            finally:
                try:
                    dev.close()
                except Exception:
                    pass
    except Exception as e:
        err_s = str(e)
        is_auth = ("ConnectAuthError" in type(e).__name__)
        if is_auth and ip not in _PROTECTED_CORE_SWITCH_IPS:
            with _infra_lock:
                _infra_auth_cooldown[ip] = time.time() + _INFRA_AUTH_COOLDOWN_SEC
        return {
            "ok": False,
            "ip": ip,
            "name": sw_meta.get("name") or ip,
            "error": err_s[:140],
            "auth_excluded": is_auth,
            "checked_at": datetime.now().strftime("%H:%M:%S"),
        }

    checked_at = datetime.now().strftime("%H:%M:%S")
    now_dt = datetime.now()

    sw_name = sw_meta.get("name") or ip
    if sw_name == ip and hostname:
        sw_name = hostname
    model_name, cat_code, cat_lbl = _classify_pop_node(hostname or sw_name, "", "Juniper", raw_model or sw_meta.get("model"))
    final_model = raw_model or sw_meta.get("model") or model_name

    # Build optics diagnostics lookup by lowercase physical interface name
    optics_map = {}
    if optics_xml is not None:
        for phy in optics_xml.findall(".//physical-interface"):
            p_name = (phy.findtext("name") or "").strip().lower()
            if not p_name:
                continue
            optics = phy.find("optics-diagnostics")
            if optics is None:
                continue
            tx = _opt_text(optics, "laser-output-power-dbm")
            if tx == "N/A":
                tx = _mw_to_dbm(_opt_text(optics, "laser-output-power"))
            rx = _opt_text(optics, "rx-signal-avg-optical-power-dbm", "laser-rx-optical-power-dbm")
            if rx == "N/A":
                rx = _mw_to_dbm(_opt_text(optics, "rx-signal-avg-optical-power",
                                          "laser-rx-optical-power", "laser-receiver-power"))
            thr = _opt_text(optics, "laser-rx-power-low-warn-threshold-dbm",
                            "laser-rx-power-low-warning-threshold-dbm")
            if thr == "N/A":
                thr = _mw_to_dbm(_opt_text(optics, "laser-rx-power-low-warn-threshold",
                                           "laser-rx-power-low-warning-threshold"))
            if tx == "N/A" and rx == "N/A":
                continue
            optics_map[p_name] = {
                "tx": tx,
                "rx": rx,
                "threshold": thr,
                "sig_status": _determine_sig_status(rx, thr),
            }

    infra_ports = []
    if info_xml is not None:
        for phy in info_xml.findall(".//physical-interface"):
            p_name = (phy.findtext("name") or "").strip()
            if not p_name or not _is_physical_infra_port(p_name):
                continue
            p_key = p_name.lower()
            phy_desc = (phy.findtext("description") or "").strip()

            # Check physical description AND any logical-interface descriptions for INFRA / METRO / UPLINK
            matched_logi_descs = []
            for logi in phy.findall(".//logical-interface"):
                ldesc = (logi.findtext("description") or "").strip()
                if ldesc and _DESC_MATCH_RE.search(ldesc):
                    lname = (logi.findtext("name") or "").strip()
                    matched_logi_descs.append((lname, ldesc))

            has_phy_infra = bool(phy_desc and _DESC_MATCH_RE.search(phy_desc))
            if not has_phy_infra and not matched_logi_descs:
                continue

            if has_phy_infra:
                desc_display = phy_desc
                extra_logi = [ld for _ln, ld in matched_logi_descs if ld.lower() != phy_desc.lower()]
                if extra_logi:
                    desc_display = f"{phy_desc} | {' | '.join(dict.fromkeys(extra_logi))}"
            elif len(matched_logi_descs) == 1:
                desc_display = matched_logi_descs[0][1]
            else:
                desc_display = " | ".join(
                    f"{ln}: {ld}" if ln else ld for ln, ld in matched_logi_descs
                )

            admin_st = (phy.findtext("admin-status") or "").strip().lower()
            oper_st = (phy.findtext("oper-status") or "").strip().lower()
            is_up = (oper_st == "up")

            flap_el = phy.find("interface-flapped")
            raw_flap = (flap_el.text or "").strip() if flap_el is not None else ""
            flap_dt = None
            if flap_el is not None and "never" not in raw_flap.lower():
                secs_str = flap_el.get("seconds")
                if secs_str and secs_str.isdigit():
                    sec_val = int(secs_str)
                    if sec_val > 1000000000:
                        cand = datetime.fromtimestamp(sec_val)
                        if cand <= now_dt + timedelta(minutes=10):
                            flap_dt = cand
                if flap_dt is None and raw_flap:
                    m_dt = _FLAP_DT_RE.search(raw_flap)
                    if m_dt:
                        try:
                            flap_dt = datetime.strptime(m_dt.group(1), "%Y-%m-%d %H:%M:%S")
                        except Exception:
                            flap_dt = None

            opt = optics_map.get(p_key)
            has_optics = opt is not None
            tx_str = opt["tx"] if has_optics else "N/A"
            rx_str = opt["rx"] if has_optics else "N/A"
            thr_str = opt["threshold"] if has_optics else "N/A"
            if has_optics:
                sig_status = opt["sig_status"]
                # Never mark an operationally UP link as "Down" just because SFP DOM reports -40 dBm floor
                if is_up and sig_status in ("Down", "Port is Down"):
                    sig_status = "Weak Signal"
            else:
                sig_status = "Port is Down" if not is_up else "No SFP / DOM"

            rx_num = None
            margin_db = None
            try:
                rx_num = float(rx_str)
                thr_num = float(thr_str)
                margin_db = round(rx_num - thr_num, 2)
            except (TypeError, ValueError):
                pass

            speed_str = (phy.findtext("speed") or "").strip()
            cap_bps = _parse_speed_bps(speed_str)
            ts_el = phy.find("traffic-statistics")
            junos_in_bps = _safe_int(ts_el.findtext("input-bps")) if ts_el is not None else None
            junos_out_bps = _safe_int(ts_el.findtext("output-bps")) if ts_el is not None else None
            in_bytes = _safe_int(ts_el.findtext("input-bytes")) if ts_el is not None else None
            out_bytes = _safe_int(ts_el.findtext("output-bytes")) if ts_el is not None else None

            # Compute EXACT short-interval avg upload/download rate from cumulative byte counter delta
            pid_key = f"INFRA:{ip}:{p_key}"
            now_mono = time.time()
            in_bps = junos_in_bps
            out_bps = junos_out_bps
            rate_window = "300s avg"
            if in_bytes is not None and out_bytes is not None:
                prev_ctr = _prev_byte_counters.get(pid_key)
                if prev_ctr is not None:
                    p_ts, p_in, p_out = prev_ctr
                    dt = now_mono - p_ts
                    if dt >= 1.5 and in_bytes >= p_in and out_bytes >= p_out:
                        in_bps = int(((in_bytes - p_in) * 8) / dt)
                        out_bps = int(((out_bytes - p_out) * 8) / dt)
                        rate_window = f"{max(1, int(round(dt)))}s avg"
                _prev_byte_counters[pid_key] = (now_mono, in_bytes, out_bytes)

            in_util_pct = round(min(100.0, (in_bps / cap_bps) * 100.0), 1) if (cap_bps and in_bps is not None and in_bps >= 0) else None
            out_util_pct = round(min(100.0, (out_bps / cap_bps) * 100.0), 1) if (cap_bps and out_bps is not None and out_bps >= 0) else None

            infra_ports.append({
                "id": pid_key,
                "switch_ip": ip,
                "switch_name": sw_name,
                "hostname": hostname or sw_name,
                "model": final_model,
                "cat_label": cat_lbl,
                "port": p_key,
                "speed": speed_str,
                "description": desc_display,
                "admin_status": admin_st,
                "oper_status": oper_st,
                "is_up": is_up,
                "has_optics": has_optics,
                "tx": tx_str,
                "rx": rx_str,
                "threshold": thr_str,
                "margin_db": margin_db,
                "rx_num": rx_num,
                "sig_status": sig_status,
                "in_bps": in_bps,
                "out_bps": out_bps,
                "in_bps_str": _format_bps(in_bps) if in_bps is not None else "-",
                "out_bps_str": _format_bps(out_bps) if out_bps is not None else "-",
                "in_util_pct": in_util_pct,
                "out_util_pct": out_util_pct,
                "rate_window": rate_window,
                "in_bytes": in_bytes,
                "out_bytes": out_bytes,
                "in_bytes_str": _format_bytes(in_bytes) if in_bytes is not None else "-",
                "out_bytes_str": _format_bytes(out_bytes) if out_bytes is not None else "-",
                "flap_iso": flap_dt.isoformat() if flap_dt else None,
                "raw_flap": raw_flap,
                "checked_at": checked_at,
                "stale": False,
            })

    return {
        "ok": True,
        "ip": ip,
        "name": sw_name,
        "hostname": hostname or sw_name,
        "model": final_model,
        "cat_label": cat_lbl,
        "checked_at": checked_at,
        "ports": infra_ports,
    }


def _rebuild_infra_summary(target_switches):
    """Builds the unified sorted snapshot from _infra_by_switch."""
    all_ports = []
    switches_meta = []
    failed_switches = []
    scanned_cnt = 0
    unreachable_cnt = 0
    switches_with_infra = 0

    with _infra_lock:
        by_sw_snap = dict(_infra_by_switch)

    for sw in target_switches:
        ip = sw["ip"]
        rec = by_sw_snap.get(ip)
        if not rec:
            continue
        if rec.get("ok"):
            scanned_cnt += 1
            sw_ports = [dict(p, stale=False) for p in (rec.get("ports") or []) if _is_physical_infra_port(p.get("port"))]
        else:
            unreachable_cnt += 1
            failed_switches.append({
                "ip": ip,
                "name": rec.get("name") or sw.get("name") or ip,
                "error": rec.get("error") or "Unreachable",
                "checked_at": rec.get("checked_at") or "-",
            })
            # Preserve previously cached INFRA ports marked as SWITCH DOWN (never falsely show green OK!)
            cached_ports = rec.get("cached_ports") or []
            sw_ports = [
                dict(p, stale=True, switch_down=True, is_up=False, oper_status="unreachable", sig_status="Switch Down")
                for p in cached_ports if _is_physical_infra_port(p.get("port"))
            ]

        if sw_ports:
            switches_with_infra += 1
            switches_meta.append({
                "ip": ip,
                "name": rec.get("name") or sw.get("name") or ip,
                "model": rec.get("model") or sw.get("model") or "",
                "ok": bool(rec.get("ok")),
                "checked_at": rec.get("checked_at") or "-",
                "port_count": len(sw_ports),
                "issue_count": sum(
                    1 for p in sw_ports
                    if (not p["is_up"]) or p["sig_status"] in ("Weak Signal", "Port is Down", "Down")
                ),
            })
            all_ports.extend(sw_ports)

    def _sort_key(p):
        st = p.get("sig_status") or ""
        if (not p.get("is_up")) or st in ("Port is Down", "Down"):
            tier = 0
        elif st == "Weak Signal":
            tier = 1
        elif st == "OK":
            tier = 2
        else:
            tier = 3
        return (tier, (p.get("switch_name") or "").lower(), _infra_port_sort_key(p.get("port")))

    all_ports.sort(key=_sort_key)
    switches_meta.sort(key=lambda s: (-s["issue_count"], s["name"].upper()))

    down_cnt = sum(1 for p in all_ports if not p.get("is_up"))
    weak_cnt = sum(1 for p in all_ports if p.get("is_up") and p.get("sig_status") in ("Weak Signal", "Port is Down", "Down"))
    ok_cnt = sum(1 for p in all_ports if p.get("is_up") and p.get("sig_status") == "OK")
    no_opt_cnt = sum(1 for p in all_ports if not p.get("has_optics"))

    with _infra_lock:
        xl_ts = _infra_last_excel_ts
        xl_file = _infra_last_excel_file
        xl_at = _infra_last_excel_at
        ex_cnt = len(_EXCLUDED_SWITCH_IPS | _infra_auto_excluded_ips)
    next_min = max(0, int((INFRA_EXCEL_INTERVAL_SEC - (time.time() - xl_ts)) // 60)) if xl_ts else 0

    summary = {
        "ok": True,
        "state": "ready",
        "checked_at": datetime.now().strftime("%H:%M:%S"),
        "checked_epoch": int(time.time() * 1000),
        "total_switches": len(target_switches),
        "scanned_switches": scanned_cnt,
        "unreachable_switches": unreachable_cnt,
        "excluded_switches": ex_cnt,
        "switches_with_infra": switches_with_infra,
        "total_ports": len(all_ports),
        "ok_ports": ok_cnt,
        "weak_ports": weak_cnt,
        "down_ports": down_cnt,
        "no_optics_ports": no_opt_cnt,
        "last_excel_at": xl_at,
        "last_excel_file": xl_file,
        "next_excel_in_min": next_min,
        "ports": all_ports,
        "switches": switches_meta,
        "failed_switches": failed_switches,
        "error": "",
    }
    return summary


def export_infra_excel_bytes(q="", switch_ip="all", flt="all"):
    """Builds a formatted multi-sheet Excel (.xlsx) report of INFRA port optical signals."""
    with _infra_lock:
        snap = dict(latest_infra_summary)
        ports = list(snap.get("ports") or [])

    q_toks = [t for t in (q or "").lower().strip().split() if t]
    sw_f = (switch_ip or "all").strip()
    flt_f = (flt or "all").strip().lower()

    rows = []
    for p in ports:
        if sw_f and sw_f != "all" and p.get("switch_ip") != sw_f:
            continue
        is_up = bool(p.get("is_up"))
        sig_st = p.get("sig_status") or ""
        if flt_f == "issues" and is_up and sig_st not in ("Weak Signal", "Port is Down", "Down"):
            continue
        elif flt_f == "weak" and not (is_up and sig_st in ("Weak Signal", "Port is Down", "Down")):
            continue
        elif flt_f == "down" and is_up:
            continue
        elif flt_f == "ok" and not (is_up and sig_st == "OK"):
            continue
        elif flt_f == "no_optics" and p.get("has_optics"):
            continue
        elif flt_f == "metro" and "metro" not in (p.get("description") or "").lower():
            continue
        elif flt_f == "uplink" and "uplink" not in (p.get("description") or "").lower():
            continue
        elif flt_f == "infra_only" and "infra" not in (p.get("description") or "").lower():
            continue
        if q_toks:
            hay = f"{p.get('switch_name','')} {p.get('switch_ip','')} {p.get('port','')} {p.get('description','')} {sig_st} {p.get('model','')}".lower()
            if not all(t in hay for t in q_toks):
                continue
        rows.append(p)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        import io as _inf_io

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "INFRA Signals"

        ws.merge_cells("A1:S1")
        ws["A1"] = "ORION NOC — INFRA PHYSICAL PORTS (ET/XE) LIVE OPTICAL SIGNALS, UPTIME & TRAFFIC REPORT"
        ws["A1"].font = Font(name="Calibri", size=13, bold=True, color="FFFFFF")
        ws["A1"].fill = PatternFill("solid", fgColor="0F172A")
        ws["A1"].alignment = Alignment(horizontal="left", vertical="center")
        ws.row_dimensions[1].height = 26

        ws.merge_cells("A2:S2")
        ws["A2"] = (
            f"Generated: {now_str}   |   Switches Scanned: {snap.get('scanned_switches', 0)}/{snap.get('total_switches', 0)}   |   "
            f"Ports: {len(rows)}   |   OK: {snap.get('ok_ports', 0)}   |   Weak: {snap.get('weak_ports', 0)}   |   DOWN: {snap.get('down_ports', 0)}"
        )
        ws["A2"].font = Font(name="Calibri", size=10, bold=True, color="1E293B")
        ws["A2"].fill = PatternFill("solid", fgColor="E2E8F0")
        ws["A2"].alignment = Alignment(horizontal="left", vertical="center")
        ws.row_dimensions[2].height = 20

        headers = [
            "#", "Switch / POP", "Switch IP", "Model", "Port", "Speed", "Link Status", "Up / Down Since",
            "INFRA Description", "Tx (dBm)", "Rx (dBm)", "Low-Warn Thr (dBm)",
            "Margin (dB)", "Signal Health", "Rx Rate", "Tx Rate", "Rx Data", "Tx Data", "Checked At",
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
        center_cols = (1, 3, 5, 6, 7, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19)
        for col_idx in range(1, len(headers) + 1):
            c = ws.cell(row=3, column=col_idx)
            c.fill = hdr_fill
            c.font = hdr_font
            c.alignment = Alignment(horizontal="center" if col_idx in center_cols else "left", vertical="center")
            c.border = thin_border

        fill_ok = PatternFill("solid", fgColor="DCFCE7")
        fill_weak = PatternFill("solid", fgColor="FEF3C7")
        fill_down = PatternFill("solid", fgColor="FEE2E2")
        fill_muted = PatternFill("solid", fgColor="F1F5F9")
        zebra = PatternFill("solid", fgColor="F8FAFC")

        def _append_port_rows(target_ws, item_list, start_row=4):
            for idx, p in enumerate(item_list, start=1):
                is_up = bool(p.get("is_up"))
                sig_st = p.get("sig_status") or "-"
                margin_v = p.get("margin_db")
                margin_s = f"{margin_v:+.2f}" if isinstance(margin_v, (int, float)) else "-"
                vals = [
                    idx,
                    p.get("switch_name") or "-",
                    p.get("switch_ip") or "-",
                    p.get("model") or "-",
                    p.get("port") or "-",
                    p.get("speed") or "-",
                    "UP" if is_up else "DOWN",
                    p.get("raw_flap") or p.get("flap_iso") or "-",
                    p.get("description") or "-",
                    p.get("tx") or "N/A",
                    p.get("rx") or "N/A",
                    p.get("threshold") or "N/A",
                    margin_s,
                    sig_st,
                    p.get("in_bps_str") or "-",
                    p.get("out_bps_str") or "-",
                    p.get("in_bytes_str") or "-",
                    p.get("out_bytes_str") or "-",
                    p.get("checked_at") or "-",
                ]
                target_ws.append(vals)
                r_num = start_row + idx - 1
                target_ws.row_dimensions[r_num].height = 19
                for col_idx in range(1, len(vals) + 1):
                    c = target_ws.cell(row=r_num, column=col_idx)
                    c.font = Font(name="Calibri", size=10, bold=(col_idx in (2, 5, 7, 11, 14)))
                    c.border = thin_border
                    c.alignment = Alignment(
                        horizontal="center" if col_idx in center_cols else "left",
                        vertical="center",
                    )
                    if col_idx == 7:
                        c.fill = fill_ok if is_up else fill_down
                    elif col_idx == 14:
                        if sig_st == "OK":
                            c.fill = fill_ok
                        elif sig_st == "Weak Signal":
                            c.fill = fill_weak
                        elif sig_st in ("Down", "Port is Down"):
                            c.fill = fill_down
                        else:
                            c.fill = fill_muted
                    elif idx % 2 == 0:
                        c.fill = zebra

        _append_port_rows(ws, rows, start_row=4)
        col_widths = [6, 22, 16, 12, 13, 10, 12, 34, 52, 11, 11, 16, 13, 16, 12, 12, 12, 12, 12]
        for i, w in enumerate(col_widths, start=1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
        ws.freeze_panes = "A4"

        # Sheet 2: Weak & Down Issues only
        issue_rows = [
            p for p in rows
            if (not p.get("is_up")) or (p.get("sig_status") in ("Weak Signal", "Port is Down", "Down"))
        ]
        ws2 = wb.create_sheet("Weak & Down Issues")
        ws2.merge_cells("A1:S1")
        ws2["A1"] = f"INFRA PORTS — WEAK SIGNAL & DOWN ISSUES ({len(issue_rows)} Ports) | {now_str}"
        ws2["A1"].font = Font(name="Calibri", size=12, bold=True, color="FFFFFF")
        ws2["A1"].fill = PatternFill("solid", fgColor="991B1B")
        ws2.row_dimensions[1].height = 24
        ws2.append(headers)
        ws2.row_dimensions[2].height = 22
        for col_idx in range(1, len(headers) + 1):
            c = ws2.cell(row=2, column=col_idx)
            c.fill = hdr_fill
            c.font = hdr_font
            c.border = thin_border
            c.alignment = Alignment(horizontal="center" if col_idx in center_cols else "left", vertical="center")
        _append_port_rows(ws2, issue_rows, start_row=3)
        for i, w in enumerate(col_widths, start=1):
            ws2.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
        ws2.freeze_panes = "A3"

        buf = _inf_io.BytesIO()
        wb.save(buf)
        fname = f"INFRA_Signals_{stamp}.xlsx"
        return buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", fname
    except Exception:
        import csv as _inf_csv
        import io as _inf_io
        sbuf = _inf_io.StringIO()
        w = _inf_csv.writer(sbuf)
        w.writerow(["Switch", "IP", "Model", "Port", "Speed", "Link", "Up / Down Since", "Description", "Tx", "Rx", "Threshold", "Margin", "Signal Status", "Rx Rate", "Tx Rate", "Rx Data", "Tx Data", "Checked At"])
        for p in rows:
            w.writerow([
                p.get("switch_name"), p.get("switch_ip"), p.get("model"), p.get("port"), p.get("speed") or "-",
                "UP" if p.get("is_up") else "DOWN", p.get("raw_flap") or p.get("flap_iso") or "-", p.get("description"),
                p.get("tx"), p.get("rx"), p.get("threshold"), p.get("margin_db"),
                p.get("sig_status"), p.get("in_bps_str") or "-", p.get("out_bps_str") or "-",
                p.get("in_bytes_str") or "-", p.get("out_bytes_str") or "-", p.get("checked_at"),
            ])
        return sbuf.getvalue().encode("utf-8"), "text/csv; charset=utf-8", f"INFRA_Signals_{stamp}.csv"


def _maybe_auto_export_infra_excel(force_save=False):
    """Automatically saves an INFRA Signals Excel (.xlsx) report every 5 hours."""
    global _infra_last_excel_ts, _infra_last_excel_file, _infra_last_excel_at
    now_ts = time.time()
    with _infra_lock:
        has_ports = bool(latest_infra_summary.get("ports"))
        elapsed = now_ts - _infra_last_excel_ts
    if not has_ports:
        return
    if not force_save and _infra_last_excel_ts > 0 and elapsed < INFRA_EXCEL_INTERVAL_SEC:
        return
    try:
        os.makedirs(INFRA_EXCEL_DIR, exist_ok=True)
        data_bytes, _ctype, fname = export_infra_excel_bytes()
        out_path = os.path.join(INFRA_EXCEL_DIR, fname)
        with open(out_path, "wb") as f:
            f.write(data_bytes)
        with _infra_lock:
            _infra_last_excel_ts = now_ts
            _infra_last_excel_file = out_path
            _infra_last_excel_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            latest_infra_summary["last_excel_at"] = _infra_last_excel_at
            latest_infra_summary["last_excel_file"] = out_path
            latest_infra_summary["next_excel_in_min"] = int(INFRA_EXCEL_INTERVAL_SEC // 60)
        print(f"[{datetime.now().strftime('%H:%M:%S')}] [INFRA Excel] Auto-saved 5h report: {out_path}")
    except Exception as e:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] [INFRA Excel error] {e}")


def poll_infra_ports_once(single_ip=None):
    """Scans all switches (or a single switch if single_ip is given) for INFRA ports."""
    global latest_infra_summary
    sw_user, sw_pass = _read_switch_credentials()
    if not sw_user or not sw_pass or "yahan_apna" in sw_pass:
        with _infra_lock:
            latest_infra_summary = {
                **latest_infra_summary,
                "ok": False,
                "state": "error",
                "checked_at": datetime.now().strftime("%H:%M:%S"),
                "error": "Username or password missing in switch_credentials.txt",
            }
            return dict(latest_infra_summary)

    with _infra_exec_lock:
        target_switches = _collect_target_switches()
        if single_ip:
            single_ip = single_ip.strip()
            if _is_excluded_switch(single_ip):
                return {"ok": False, "error": f"Switch {single_ip} is excluded (no access / router R1 or QFX)"}
            scan_list = [s for s in target_switches if s["ip"] == single_ip]
            if not scan_list and _IPV4_RE.fullmatch(single_ip):
                scan_list = [{
                    "ip": single_ip,
                    "name": single_ip,
                    "node_id": None,
                    "node_up": True,
                    "model": "Juniper",
                    "category": "ip_only",
                    "cat_label": "Juniper Switch",
                }]
                target_switches.append(scan_list[0])
        else:
            scan_list = target_switches

        if not scan_list:
            return dict(latest_infra_summary)

        results = []
        workers = min(INFRA_MAX_WORKERS, max(1, len(scan_list)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_scan_single_switch_infra, sw, sw_user, sw_pass) for sw in scan_list]
            for fut in concurrent.futures.as_completed(futs):
                try:
                    results.append(fut.result())
                except Exception as e:
                    results.append({"ok": False, "ip": "?", "name": "?", "error": str(e)[:120]})

        with _infra_lock:
            for res in results:
                ip = res.get("ip")
                if not ip or ip == "?":
                    continue
                if res.get("auth_excluded"):
                    _infra_by_switch.pop(ip, None)
                    continue
                prev = _infra_by_switch.get(ip)
                if res.get("ok"):
                    _infra_by_switch[ip] = res
                else:
                    prev_ports = []
                    if prev:
                        prev_ports = prev.get("ports") or prev.get("cached_ports") or []
                    res["cached_ports"] = prev_ports
                    _infra_by_switch[ip] = res

        summary = _rebuild_infra_summary(target_switches)
        with _infra_lock:
            latest_infra_summary = summary

    _save_infra_state()
    try:
        if "record_infra_scan_sqlite" in globals():
            record_infra_scan_sqlite(summary.get("ports") or [])
    except Exception:
        pass
    try:
        latest_data["infra_ports_summary"] = get_infra_ports_summary_for_poll()
    except Exception:
        pass
    with _infra_lock:
        return dict(latest_infra_summary)


def get_infra_ports_summary_for_poll():
    """Lightweight INFRA Ports summary included in 5s /data.json poll (no full port list)."""
    with _infra_lock:
        s = latest_infra_summary
        xl_ts = _infra_last_excel_ts
        next_min = max(0, int((INFRA_EXCEL_INTERVAL_SEC - (time.time() - xl_ts)) // 60)) if xl_ts else 0
        return {
            "ok": s.get("ok", True),
            "state": s.get("state", "initializing"),
            "checked_at": s.get("checked_at", "-"),
            "checked_epoch": s.get("checked_epoch", 0),
            "total_switches": s.get("total_switches", 0),
            "scanned_switches": s.get("scanned_switches", 0),
            "unreachable_switches": s.get("unreachable_switches", 0),
            "excluded_switches": s.get("excluded_switches", 0),
            "switches_with_infra": s.get("switches_with_infra", 0),
            "total_ports": s.get("total_ports", 0),
            "ok_ports": s.get("ok_ports", 0),
            "weak_ports": s.get("weak_ports", 0),
            "down_ports": s.get("down_ports", 0),
            "no_optics_ports": s.get("no_optics_ports", 0),
            "last_excel_at": _infra_last_excel_at,
            "last_excel_file": _infra_last_excel_file,
            "next_excel_in_min": next_min,
            "error": s.get("error", ""),
        }


def get_infra_ports_full_data(force=False, single_ip=""):
    """Handler for /api/infra_ports endpoint."""
    if force or single_ip or latest_infra_summary.get("state") == "initializing":
        return poll_infra_ports_once(single_ip=single_ip or None)
    with _infra_lock:
        return dict(latest_infra_summary)


def infra_ports_monitor_loop():
    """Background daemon loop targeting 5-second non-overlapping full-network INFRA refreshes."""
    _load_infra_state()
    first_poll_done.wait(timeout=30)
    time.sleep(3)
    while True:
        t0 = time.time()
        try:
            poll_infra_ports_once()
        except Exception as e:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] [infra ports monitor error] {e}")
        elapsed = time.time() - t0
        time.sleep(max(1.0, INFRA_POLL_INTERVAL - elapsed))


if __name__ == "__main__" and "_load_component_module" not in globals():
    import sys
    import subprocess
    import importlib.util

    _INFRA_REQUIRED = {"requests": "requests", "junos-eznc": "jnpr", "openpyxl": "openpyxl"}
    _missing = [p for p, m in _INFRA_REQUIRED.items() if importlib.util.find_spec(m) is None]
    if _missing:
        print(f"Missing Python packages ({', '.join(_missing)}), installing...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", *_missing])
        print("Install OK.\n")

    try:
        import urllib3
        import requests
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except ImportError:
        requests = None

    _base_dir = os.path.dirname(os.path.abspath(__file__))
    SWITCH_CREDENTIALS_FILE = os.path.join(_base_dir, "switch_credentials.txt")
    ORION_CREDENTIALS_FILE = os.path.join(_base_dir, "orion_credentials.txt")
    SERVER = "http://103.163.48.244:8787"
    SWIS_URL = "https://103.163.48.244:17778/SolarWinds/InformationService/v3/Json/Query"
    REQUEST_TIMEOUT = 20

    first_poll_done = threading.Event()
    latest_data = {}
    sync_time_lock = threading.Lock()
    synced_down_times = {}
    down_since_fallback = {}
    notes_lock = threading.Lock()
    incident_notes = {}
    _swis_sess = None

    if requests is not None and os.path.exists(ORION_CREDENTIALS_FILE):
        _creds = {}
        with open(ORION_CREDENTIALS_FILE, "r", encoding="utf-8") as _cf:
            for _line in _cf:
                _line = _line.strip()
                if _line and "=" in _line and not _line.startswith("#"):
                    _k, _v = _line.split("=", 1)
                    _creds[_k.strip().lower()] = _v.strip()
        if _creds.get("username") and _creds.get("password"):
            _swis_sess = requests.Session()
            _swis_sess.verify = False
            _swis_sess.auth = (_creds["username"], _creds["password"])

    def swis_query(query):
        if _swis_sess is None:
            return []
        r = _swis_sess.get(SWIS_URL, params={"query": query}, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        return r.json().get("results", [])

    def save_state():
        pass

    def utc_to_local(dt):
        return dt

    def parse_orion_date(s):
        return None

    def format_core1_wapda_item_name(iid, name, **kw):
        return name

    _js_path = os.path.join(_base_dir, "juniper_switch.py")
    with open(_js_path, "r", encoding="utf-8") as _jf:
        exec(compile(_jf.read(), _js_path, "exec"), globals())

    print("=== INFRA Ports Optical Signal Scanner ===")
    print("Scanning all switches for ports with 'INFRA' in description...\n")
    res = poll_infra_ports_once()
    if not res.get("ok"):
        print(f"ERROR: {res.get('error')}")
    else:
        print(
            f"Scanned: {res.get('scanned_switches')}/{res.get('total_switches')} switches | "
            f"INFRA Ports Found: {res.get('total_ports')} | "
            f"OK: {res.get('ok_ports')} | Weak: {res.get('weak_ports')} | "
            f"DOWN: {res.get('down_ports')} | No Optics: {res.get('no_optics_ports')}\n"
        )
        for p in res.get("ports", []):
            st = "UP" if p.get("is_up") else "DOWN"
            print(
                f"{p.get('switch_name', '-'):20} | {p.get('switch_ip', '-'):15} | "
                f"{p.get('port', '-'):10} | {st:4} | "
                f"Tx: {p.get('tx', 'N/A'):>6} | Rx: {p.get('rx', 'N/A'):>6} | "
                f"Thr: {p.get('threshold', 'N/A'):>6} | {p.get('sig_status', '-'):12} | "
                f"{p.get('description', '')}"
            )
        if res.get("failed_switches"):
            print(f"\nUnreachable switches ({len(res['failed_switches'])}):")
            for fs in res["failed_switches"]:
                print(f"  - {fs['name']} ({fs['ip']}): {fs['error']}")
