"""
INFRA POP-to-POP & Core Ring (GR / DR / IQ) Latency Monitor Module
------------------------------------------------------------------
Measures live ICMP RTT latency (min / avg / max ms + packet loss %) directly
between Juniper switches using NETCONF CLI `ping <ip> rapid count 3 wait 1`:
  1. Core Ring Matrix: GR-RING (10.251.100.1), DR-RING (10.253.100.1),
     and IQ-RING (10.252.100.1) -> every POP switch.
  2. POP-to-POP Links: direct RTT between every connected pair (edge) on the
     INFRA Ring Topology Map, reusing one NETCONF session per source switch.

Loaded directly into orion_dashboard.py namespace alongside infra_ports.py.
"""

import os
import re
import json
import time
import threading
import concurrent.futures
from datetime import datetime

INFRA_LATENCY_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "infra_latency_state.json")
INFRA_LATENCY_INTERVAL = 35     # seconds between automatic background latency refreshes
INFRA_LATENCY_MAX_WORKERS = 8   # concurrent source-switch NETCONF sessions
INFRA_LATENCY_PING_COUNT = 3

# Primary Core Ring Switches
_CORE_RING_SWITCHES = [
    {"id": "GR-RING", "name": "LHE-1501JH-GR", "ip": "10.251.100.1"},
    {"id": "DR-RING", "name": "LHE-1501JH-DR", "ip": "10.253.100.1"},
    {"id": "IQ-RING", "name": "LHE-1501JH-IQ", "ip": "10.252.100.1"},
]

# Topology Map POP -> preferred primary switch names (synced with dashboard_ui.html)
_LATENCY_NODE_SWITCHES = {
    "IQ-RING": ["LHE-1501JH-IQ"],
    "GR-RING": ["LHE-1501JH-GR"],
    "DR-RING": ["LHE-1501JH-DR"],
    "RS2": ["LHE-1501JH-RS2"],
    "ZC": ["LHE-1575ZC-M1"],
    "CP": ["LHE-2396CP-M1", "LHE-2396CP-M2"],
    "KM": ["LHE-1558KM-M1", "LHE-1558KM-W1"],
    "AS": ["LHE-1503AS-M1", "LHE-1507AS-W1"],
    "SK": ["SHAHCOM-SW"],
    "LP": ["LHE-1515LP-M1"],
    "DT": ["LHE-1649DT-M1", "LHE-1649DT-W1"],
    "AP": ["LHE-1661AP-W1"],
    "SI": ["LHE-1523SI-W1"],
    "HO": ["LHE-2129HO-M1", "LHE-2129HO-W1"],
    "BA": ["LHE-1504BA-M1"],
    "RA": ["LHE-1518RA-M1", "LHE-1518RA-M2"],
    "HP": ["LHE-1589HP-M1", "LHE-1589HP-W1"],
    "PG": ["LHE-1511PG-W1"],
    "GM": ["LHE-1505GM-M1", "LHE-1505GM-W1"],
    "RM": ["LHE-1559RM-M1", "LHE-1559RM-W1"],
    "SA": ["LHE-1521SA-M1", "LHE-1528SA-W1"],
    "BN": ["BAHRIA-NASHEMAN-W1"],
    "MB": ["LHE-1505MB-W1"],
    "TH": ["LHE-1521TH-M1", "LHE-KKN-TH-W1"],
    "FS": ["LHE-2043FS-M1"],
    "AM": ["LHE-1507AM-M1"],
    "DW": ["LHE-1520DW-M1", "LHE-2134DW-W1"],
    "MC": ["LHE-1540MC-M1", "LHE-1540MC-W1"],
    "MP": ["LHE-1509MP-M1"],
    "GS": ["LHE-1917GS-M1"],
    "SB": ["LHE-SHAD-BAGH-M1"],
    "SC": ["LHE-1727SC-M1", "LHE-1727SC-W1"],
    "AI": ["LHE-1520AI-M1", "LHE-1520AI-W1"],
}

_LATENCY_NODE_LABELS = {
    "IQ-RING": "IQ-RING",
    "GR-RING": "GR-RING",
    "DR-RING": "DR-RING",
    "RS2": "RS2",
    "ZC": "Wahdat Road - ZC",
    "CP": "Central Plaza - CP",
    "KM": "Kareem Market - KM",
    "AS": "Nawab Town - AS",
    "SK": "ShahKom - SK",
    "LP": "Lahore Plaza - LP",
    "DT": "Dubai Town - DT",
    "AP": "Adda Plot - AP",
    "SI": "Sunder - SI",
    "HO": "Walton - HO",
    "BA": "Khan Tower - BA",
    "RA": "Royal Arcade - RA",
    "HP": "Haji Park - HP",
    "PG": "Paragon - PG",
    "GM": "Gajjumata - GM",
    "RM": "Lidher - RM",
    "SA": "Soyasal - SA",
    "BN": "Bahria-Nashamen - BN",
    "MB": "Mustafabd - MB",
    "TH": "Theater - TH",
    "FS": "Four Star - FS",
    "AM": "Aljannat Mall - AM",
    "DW": "Darogawala - DW",
    "MC": "Devis - MC",
    "MP": "Mughalpura - MP",
    "GS": "Ghoray Shah - GS",
    "SB": "ShadBagh - SB",
    "SC": "Jain Mandir - SC",
    "AI": "SabziMandi - AI",
}

# Exact edges matching INFRA_MAP_EDGES in dashboard_ui.html
_LATENCY_EDGES = [
    ("IQ-RING", "ZC"), ("IQ-RING", "CP"), ("ZC", "KM"), ("CP", "KM"),
    ("CP", "AS"), ("CP", "LP"), ("AS", "SK"), ("AS", "DT"),
    ("LP", "DT"), ("DT", "AP"), ("DT", "SI"), ("LP", "RA"),
    ("GR-RING", "RA"), ("GR-RING", "BA"), ("HO", "BA"), ("HO", "RA"),
    ("BA", "HP"), ("BA", "FS"), ("RA", "HP"), ("RA", "GM"),
    ("HP", "PG"), ("HP", "RM"), ("GM", "MB"), ("GM", "RM"),
    ("GM", "TH"), ("RM", "TH"), ("SA", "BN"), ("SA", "MB"),
    ("FS", "AM"),
    ("DW", "MP"), ("MP", "FS"), ("MP", "GS"), ("DR-RING", "MC"),
    ("MC", "GS"), ("MC", "AI"), ("GS", "SB"), ("RS2", "SC"),
    ("SC", "AI"), ("AI", "SB"),
]

# Fallback IPs for ge-*-only switches that may not appear after et/xe-only filter in infra_ports
_FALLBACK_SWITCH_IPS = {
    "LHE-1511PG-W1": "10.246.30.2",
    "SHAHCOM-SW": "10.252.100.14",
    "LHE-1505MB-W1": "10.15.15.2",
}

_LOSS_RE = re.compile(r"(\d+(?:\.\d+)?)%\s*packet\s*loss", re.IGNORECASE)
_NO_ROUTE_RE = re.compile(r"(?:no route to host|network is unreachable)", re.IGNORECASE)
_RTT_RE = re.compile(
    r"(?:rtt|round-trip)\s+min/avg/max/(?:mdev|stddev)\s*=\s*([\d.]+)/([\d.]+)/([\d.]+)",
    re.IGNORECASE,
)

_lat_lock = threading.Lock()
_lat_exec_lock = threading.Lock()

latest_infra_latency = {
    "ok": True,
    "state": "initializing",
    "checked_at": "-",
    "checked_epoch": 0,
    "duration_sec": 0.0,
    "core_rings": _CORE_RING_SWITCHES,
    "edges": {},         # "A|B" -> {src_id, dst_id, src_ip, dst_ip, avg_ms, min_ms, max_ms, loss_pct, status, checked_at}
    "core_matrix": [],   # [{node_id, label, switch_name, switch_ip, gr, dr, iq, best_ring, best_ms}]
    "pop_core_map": {},  # node_id -> {gr: {...}, dr: {...}, iq: {...}}
    "error": "",
}


def _edge_key(a, b):
    return f"{a}|{b}"


def _parse_junos_ping(raw_out):
    """Parses both Junos Evolved (ACX7100) and Classic Junos (ACX710/EX2300) ping output."""
    txt = raw_out or ""
    if _NO_ROUTE_RE.search(txt):
        return {
            "ok": False,
            "min_ms": None,
            "avg_ms": None,
            "max_ms": None,
            "loss_pct": None,
            "status": "no_route",
        }
    loss_m = _LOSS_RE.search(txt)
    rtt_m = _RTT_RE.search(txt)
    loss_pct = float(loss_m.group(1)) if loss_m else None
    if rtt_m:
        min_ms = round(float(rtt_m.group(1)), 2)
        avg_ms = round(float(rtt_m.group(2)), 2)
        max_ms = round(float(rtt_m.group(3)), 2)
        if loss_pct is None:
            loss_pct = 0.0
        st = _classify_latency_status(avg_ms, loss_pct)
        return {
            "ok": True,
            "min_ms": min_ms,
            "avg_ms": avg_ms,
            "max_ms": max_ms,
            "loss_pct": round(loss_pct, 1),
            "status": st,
        }
    return {
        "ok": False,
        "min_ms": None,
        "avg_ms": None,
        "max_ms": None,
        "loss_pct": round(loss_pct, 1) if loss_pct is not None else 100.0,
        "status": "timeout",
    }


def _classify_latency_status(avg_ms, loss_pct):
    if avg_ms is None:
        return "timeout"
    if loss_pct and loss_pct >= 50:
        return "loss"
    if (loss_pct and loss_pct > 0) or avg_ms >= 25:
        return "high"
    if avg_ms >= 10:
        return "warn"
    return "ok"


def _load_infra_latency_state():
    global latest_infra_latency
    if not os.path.exists(INFRA_LATENCY_STATE_FILE):
        return
    try:
        with open(INFRA_LATENCY_STATE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict) and ("edges" in raw or "core_matrix" in raw):
            raw["state"] = "cached"
            with _lat_lock:
                latest_infra_latency = raw
    except Exception:
        pass


def _save_infra_latency_state():
    try:
        with _lat_lock:
            snap = dict(latest_infra_latency)
        tmp = INFRA_LATENCY_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
        os.replace(tmp, INFRA_LATENCY_STATE_FILE)
    except Exception:
        pass


def _build_switch_ip_lookup():
    """Builds uppercase switch_name -> IP map from infra_ports state, core switches, fallback table, and Orion SWIS.
    Only excludes hard-blocked routers/QFX/BNG (_EXCLUDED_SWITCH_IPS), not transient auto_excluded_ips."""
    def _hard_excluded(ip):
        return (ip or "").strip() in _EXCLUDED_SWITCH_IPS

    lookup = {}
    for c in _CORE_RING_SWITCHES:
        lookup[c["name"].upper()] = c["ip"]
    for nm, ip in _FALLBACK_SWITCH_IPS.items():
        if not _hard_excluded(ip):
            lookup.setdefault(nm.upper(), ip)
    try:
        with _infra_lock:
            snap = dict(latest_infra_summary)
        for sw in (snap.get("switches") or []):
            nm = (sw.get("name") or "").strip().upper()
            ip = (sw.get("ip") or "").strip()
            if nm and ip and not _hard_excluded(ip):
                lookup[nm] = ip
        for p in (snap.get("ports") or []):
            nm = (p.get("switch_name") or "").strip().upper()
            ip = (p.get("switch_ip") or "").strip()
            if nm and ip and nm not in lookup and not _hard_excluded(ip):
                lookup[nm] = ip
        with _infra_lock:
            by_sw = dict(_infra_by_switch)
        for ip, rec in by_sw.items():
            nm = ((rec or {}).get("name") or "").strip().upper()
            if nm and ip and nm not in lookup and not _hard_excluded(ip):
                lookup[nm] = ip
    except Exception:
        pass
    # Also resolve any missing POP switches directly from Orion SWIS (covers ge-*-only switches)
    try:
        rows = swis_query("SELECT Caption, IPAddress FROM Orion.Nodes WHERE Vendor LIKE '%Juniper%'") or []
        for r in rows:
            nm = (r.get("Caption") or "").strip().upper()
            ip = (r.get("IPAddress") or "").strip()
            if nm and ip and nm not in lookup and not _hard_excluded(ip):
                lookup[nm] = ip
    except Exception:
        pass
    return lookup


def _resolve_node_switch(node_id, sw_lookup):
    for cand in _LATENCY_NODE_SWITCHES.get(node_id, []):
        ip = sw_lookup.get(cand.upper())
        if ip:
            return cand, ip
    return None, None


def _run_batch_pings_from_switch(src_ip, targets, sw_user, sw_pass):
    """Opens ONE NETCONF session to src_ip and pings every unique target IP in targets."""
    results = {}
    unique_targets = [ip for ip in dict.fromkeys(targets) if ip]
    if not unique_targets:
        return results

    checked_at = datetime.now().strftime("%H:%M:%S")
    # Self pings resolve immediately
    remote_targets = []
    for t_ip in unique_targets:
        if t_ip == src_ip:
            results[t_ip] = {
                "ok": True, "min_ms": 0.0, "avg_ms": 0.0, "max_ms": 0.0,
                "loss_pct": 0.0, "status": "self", "checked_at": checked_at,
            }
        else:
            remote_targets.append(t_ip)

    if not remote_targets:
        return results

    with _switch_locks_guard:
        lock = _switch_locks.setdefault(src_ip, threading.Lock())

    # Skip waiting long if infra_ports is currently holding this switch lock
    if not lock.acquire(timeout=4):
        for t_ip in remote_targets:
            results[t_ip] = {
                "ok": False, "min_ms": None, "avg_ms": None, "max_ms": None,
                "loss_pct": None, "status": "busy", "checked_at": checked_at,
            }
        return results

    dev = None
    try:
        from jnpr.junos import Device
        dev = Device(host=src_ip, user=sw_user, password=sw_pass, timeout=8)
        dev.open()
        dev.timeout = 12
        for t_ip in remote_targets:
            try:
                out = dev.cli(f"ping {t_ip} rapid count {INFRA_LATENCY_PING_COUNT} wait 1", warning=False)
                parsed = _parse_junos_ping(out)
                if parsed["status"] != "no_route":
                    parsed["status"] = _classify_latency_status(parsed["avg_ms"], parsed["loss_pct"])
                parsed["checked_at"] = datetime.now().strftime("%H:%M:%S")
                results[t_ip] = parsed
            except Exception as pe:
                results[t_ip] = {
                    "ok": False, "min_ms": None, "avg_ms": None, "max_ms": None,
                    "loss_pct": 100.0, "status": "timeout", "error": str(pe)[:80],
                    "checked_at": datetime.now().strftime("%H:%M:%S"),
                }
    except Exception as e:
        err_s = str(e)[:80]
        for t_ip in remote_targets:
            results[t_ip] = {
                "ok": False, "min_ms": None, "avg_ms": None, "max_ms": None,
                "loss_pct": None, "status": "unreachable", "error": err_s,
                "checked_at": checked_at,
            }
    finally:
        if dev is not None:
            try:
                dev.close()
            except Exception:
                pass
        lock.release()

    return results


def poll_infra_latency_once():
    """Collects Core Ring (GR/DR/IQ -> POP) AND direct POP-to-POP edge latencies."""
    global latest_infra_latency
    if not _lat_exec_lock.acquire(blocking=False):
        with _lat_lock:
            return dict(latest_infra_latency)

    t0 = time.time()
    try:
        sw_user, sw_pass = _read_switch_credentials()
        if not sw_user or not sw_pass or "yahan_apna" in sw_pass:
            with _lat_lock:
                latest_infra_latency["ok"] = False
                latest_infra_latency["error"] = "Switch credentials missing"
                return dict(latest_infra_latency)

        sw_lookup = _build_switch_ip_lookup()

        # Resolve node -> (switch_name, ip)
        node_info = {}
        for nid in _LATENCY_NODE_SWITCHES:
            nm, ip = _resolve_node_switch(nid, sw_lookup)
            if nm and ip:
                node_info[nid] = (nm, ip)

        # Build batched ping plan per source switch IP
        ping_plan = {}  # src_ip -> set(dst_ip)
        edge_plan = []  # (a, b, src_ip, dst_ip)

        # 1. Core ring switches -> all POPs
        all_pop_ips = sorted({ip for _, ip in node_info.values()})
        for core in _CORE_RING_SWITCHES:
            ping_plan.setdefault(core["ip"], set()).update(all_pop_ips)

        # 2. Direct POP-to-POP edges (pick node A as source; fallback to B if A is missing)
        for a, b in _LATENCY_EDGES:
            info_a = node_info.get(a)
            info_b = node_info.get(b)
            if not info_a or not info_b:
                continue
            src_ip, dst_ip = info_a[1], info_b[1]
            ping_plan.setdefault(src_ip, set()).add(dst_ip)
            edge_plan.append((a, b, src_ip, dst_ip))

        # Execute batched pings in parallel across switches
        by_src = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=INFRA_LATENCY_MAX_WORKERS) as pool:
            futs = {
                pool.submit(_run_batch_pings_from_switch, src_ip, sorted(tgts), sw_user, sw_pass): src_ip
                for src_ip, tgts in ping_plan.items()
            }
            for fut in concurrent.futures.as_completed(futs):
                src_ip = futs[fut]
                try:
                    by_src[src_ip] = fut.result()
                except Exception:
                    by_src[src_ip] = {}

        # Preserve previous good reading if a switch was momentarily busy
        with _lat_lock:
            prev_edges = dict(latest_infra_latency.get("edges") or {})
            prev_pop_core = dict(latest_infra_latency.get("pop_core_map") or {})

        # Determine switches that are genuinely DOWN (Orion Status==2 or INFRA ConnectTimeoutError)
        down_switch_ips = set()
        try:
            with _infra_lock:
                _inf_snap = dict(latest_infra_summary)
            for _fs in (_inf_snap.get("failed_switches") or []):
                _fip = (_fs.get("ip") or "").strip()
                _ferr = str(_fs.get("error") or "").lower()
                if _fip and ("timeout" in _ferr or "unreachable" in _ferr or "refused" in _ferr):
                    down_switch_ips.add(_fip)
        except Exception:
            pass
        try:
            _or_down = swis_query("SELECT IPAddress FROM Orion.Nodes WHERE Status = 2 AND Vendor LIKE '%Juniper%'") or []
            for _r in _or_down:
                _dip = (_r.get("IPAddress") or "").strip()
                if _dip:
                    down_switch_ips.add(_dip)
        except Exception:
            pass

        def _normalize_for_down(res, target_ip):
            if not res:
                return res
            if res.get("status") == "no_route" and target_ip in down_switch_ips:
                out_r = dict(res)
                out_r["status"] = "down"
                out_r["loss_pct"] = 100.0
                return out_r
            return res

        new_edges = {}
        for a, b, src_ip, dst_ip in edge_plan:
            res = _normalize_for_down((by_src.get(src_ip) or {}).get(dst_ip), dst_ip)
            ek = _edge_key(a, b)
            if res and res.get("status") == "busy" and ek in prev_edges:
                new_edges[ek] = prev_edges[ek]
            elif res:
                new_edges[ek] = {
                    "src_id": a,
                    "dst_id": b,
                    "src_ip": src_ip,
                    "dst_ip": dst_ip,
                    "avg_ms": res.get("avg_ms"),
                    "min_ms": res.get("min_ms"),
                    "max_ms": res.get("max_ms"),
                    "loss_pct": res.get("loss_pct"),
                    "status": res.get("status"),
                    "checked_at": res.get("checked_at"),
                }

        core_matrix = []
        pop_core_map = {}
        core_ips = {c["id"]: c["ip"] for c in _CORE_RING_SWITCHES}

        for nid, (sw_name, sw_ip) in sorted(node_info.items(), key=lambda x: _LATENCY_NODE_LABELS.get(x[0], x[0]).upper()):
            entry_rings = {}
            for ring_id, short_k in (("GR-RING", "gr"), ("DR-RING", "dr"), ("IQ-RING", "iq")):
                c_ip = core_ips[ring_id]
                res = _normalize_for_down((by_src.get(c_ip) or {}).get(sw_ip), sw_ip)
                if res and res.get("status") == "busy" and nid in prev_pop_core:
                    res = prev_pop_core[nid].get(short_k)
                entry_rings[short_k] = res or {
                    "ok": False, "min_ms": None, "avg_ms": None, "max_ms": None,
                    "loss_pct": None, "status": "unknown", "checked_at": "-",
                }

            pop_core_map[nid] = entry_rings
            candidates = [
                (ring_lbl, entry_rings[short_k]["avg_ms"])
                for ring_lbl, short_k in (("GR", "gr"), ("DR", "dr"), ("IQ", "iq"))
                if entry_rings[short_k] and entry_rings[short_k].get("avg_ms") is not None
            ]
            best_ring, best_ms = min(candidates, key=lambda x: x[1]) if candidates else ("-", None)

            core_matrix.append({
                "node_id": nid,
                "label": _LATENCY_NODE_LABELS.get(nid, nid),
                "switch_name": sw_name,
                "switch_ip": sw_ip,
                "gr": entry_rings["gr"],
                "dr": entry_rings["dr"],
                "iq": entry_rings["iq"],
                "best_ring": best_ring,
                "best_ms": best_ms,
            })

        now_str = datetime.now().strftime("%H:%M:%S")
        summary = {
            "ok": True,
            "state": "ready",
            "checked_at": now_str,
            "checked_epoch": int(time.time() * 1000),
            "duration_sec": round(time.time() - t0, 1),
            "core_rings": _CORE_RING_SWITCHES,
            "total_pops": len(core_matrix),
            "total_edges": len(new_edges),
            "edges": new_edges,
            "core_matrix": core_matrix,
            "pop_core_map": pop_core_map,
            "error": "",
        }
        with _lat_lock:
            latest_infra_latency = summary
        _save_infra_latency_state()
        try:
            if "record_latency_sweep_sqlite" in globals():
                record_latency_sweep_sqlite(summary)
        except Exception:
            pass
        return summary
    except Exception as e:
        with _lat_lock:
            latest_infra_latency["ok"] = False
            latest_infra_latency["error"] = str(e)[:140]
            return dict(latest_infra_latency)
    finally:
        _lat_exec_lock.release()


def get_infra_latency_summary_for_poll():
    with _lat_lock:
        return dict(latest_infra_latency)


def get_infra_latency_full_data(force=False):
    if force:
        return poll_infra_latency_once()
    with _lat_lock:
        return dict(latest_infra_latency)


def infra_latency_monitor_loop():
    _load_infra_latency_state()
    time.sleep(8)  # let infra_ports load cached switch inventory first
    while True:
        try:
            poll_infra_latency_once()
        except Exception as e:
            print(f"[infra_latency error] {e}")
        time.sleep(INFRA_LATENCY_INTERVAL)
