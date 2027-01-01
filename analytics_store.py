"""
KKN-NMS Persistent SQLite Analytics, Outage History & Trend Store
-----------------------------------------------------------------
Database: kkn_nms_analytics.db (WAL mode, indexed, thread-safe, crash-safe)

Stores:
  1. recovery_events  - Permanent archive of ALL client/map/OLT/wireless down->up events
                        (auto-migrates existing up_history_archive.json on first run).
  2. infra_outages    - Permanent log of every physical et/xe INFRA port down->up event
                        WITH Pre-Down (Tx/Rx/Thr) and Post-Restore (Tx/Rx/Thr) optical signals
                        and Signal Delta (dB) calculation.
  3. infra_samples    - Periodic optical + traffic snapshots (30-day rolling retention for 24h/weekly trends).
  4. latency_samples  - Periodic GR/DR/IQ & POP-to-POP RTT snapshots (30-day rolling retention).
  5. item_acks        - Per-item Acknowledge / Snooze state persisted across restarts.

Loaded directly into orion_dashboard.py namespace alongside infra_ports.py & infra_latency.py.
"""

import os
import re
import json
import time
import sqlite3
import threading
from datetime import datetime, timedelta

ANALYTICS_DB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kkn_nms_analytics.db")
_HISTORY_JSON_MIGRATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "up_history_archive.json")
_SAMPLE_RETENTION_DAYS = 30
_MIN_SAMPLE_INTERVAL_SEC = 240  # record optical/traffic trend sample at most every 4 min per scan

_db_lock = threading.Lock()
_db_conn = None
_last_infra_sample_ts = 0.0
_last_latency_sample_ts = 0.0
_last_prune_ts = 0.0
# In-memory cache of last known live signal per port_id (survives across scans to capture true Pre-Down signal)
_last_up_signal_by_port = {}  # port_id -> {tx, rx, thr, status, ts, switch_ip, switch_name, port, description}


def _parse_float_safe(v):
    try:
        if v is None:
            return None
        s = str(v).strip()
        if not s or s.upper() in ("N/A", "NONE", "-", "- INF", "INF"):
            return None
        return float(s)
    except Exception:
        return None


def _parse_dt_any(s):
    if not s:
        return None
    txt = str(s).strip()
    if not txt or txt == "-":
        return None
    # Try ISO first
    try:
        return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", txt.replace("Z", "")))
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%b-%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S"):
        try:
            return datetime.strptime(txt[:20], fmt)
        except Exception:
            continue
    return None


def _human_dur(sec):
    try:
        s = max(0, int(sec or 0))
    except Exception:
        return "-"
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m {s}s" if s else f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h {m}m"
    d, h = divmod(h, 24)
    return f"{d}d {h}h {m}m"


def _get_conn():
    global _db_conn
    if _db_conn is not None:
        return _db_conn
    conn = sqlite3.connect(ANALYTICS_DB_FILE, check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    _init_schema(conn)
    _db_conn = conn
    return conn


def _init_schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS meta (
            k TEXT PRIMARY KEY,
            v TEXT
        );

        CREATE TABLE IF NOT EXISTS recovery_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dedupe_key TEXT UNIQUE,
            map_name TEXT,
            item_id TEXT,
            name TEXT,
            pop TEXT,
            down_at TEXT,
            up_at TEXT,
            down_ts REAL,
            up_ts REAL,
            duration_sec INTEGER DEFAULT 0,
            status TEXT,
            note TEXT,
            source TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_rec_up_ts ON recovery_events(up_ts);
        CREATE INDEX IF NOT EXISTS idx_rec_map ON recovery_events(map_name);
        CREATE INDEX IF NOT EXISTS idx_rec_name ON recovery_events(name);

        CREATE TABLE IF NOT EXISTS infra_outages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            port_id TEXT,
            switch_ip TEXT,
            switch_name TEXT,
            port TEXT,
            description TEXT,
            down_at TEXT,
            up_at TEXT,
            down_ts REAL,
            up_ts REAL,
            duration_sec INTEGER DEFAULT 0,
            is_open INTEGER DEFAULT 1,
            pre_tx REAL,
            pre_rx REAL,
            pre_thr REAL,
            pre_status TEXT,
            post_tx REAL,
            post_rx REAL,
            post_thr REAL,
            post_status TEXT,
            signal_delta_db REAL
        );
        CREATE INDEX IF NOT EXISTS idx_io_port ON infra_outages(port_id);
        CREATE INDEX IF NOT EXISTS idx_io_down_ts ON infra_outages(down_ts);
        CREATE INDEX IF NOT EXISTS idx_io_open ON infra_outages(is_open);

        CREATE TABLE IF NOT EXISTS infra_samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL,
            ts_str TEXT,
            port_id TEXT,
            switch_ip TEXT,
            switch_name TEXT,
            port TEXT,
            is_up INTEGER,
            tx_dbm REAL,
            rx_dbm REAL,
            thr_dbm REAL,
            sig_status TEXT,
            in_bps INTEGER,
            out_bps INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_is_port_ts ON infra_samples(port_id, ts);
        CREATE INDEX IF NOT EXISTS idx_is_ts ON infra_samples(ts);

        CREATE TABLE IF NOT EXISTS latency_samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL,
            ts_str TEXT,
            kind TEXT,
            src_id TEXT,
            dst_id TEXT,
            avg_ms REAL,
            min_ms REAL,
            max_ms REAL,
            loss_pct REAL,
            status TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_ls_pair_ts ON latency_samples(kind, src_id, dst_id, ts);
        CREATE INDEX IF NOT EXISTS idx_ls_ts ON latency_samples(ts);

        CREATE TABLE IF NOT EXISTS item_acks (
            item_id TEXT PRIMARY KEY,
            ack_by TEXT,
            reason TEXT,
            ack_at TEXT,
            snooze_until REAL DEFAULT 0
        );
    """)
    conn.commit()


def init_analytics_store():
    """Initializes SQLite DB and one-time migrates up_history_archive.json safely."""
    with _db_lock:
        conn = _get_conn()
        migrated = conn.execute("SELECT v FROM meta WHERE k='migrated_history_json'").fetchone()
        if not migrated and os.path.exists(_HISTORY_JSON_MIGRATE_FILE):
            try:
                _migrate_history_json_locked(conn)
                conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES('migrated_history_json', ?)", (datetime.now().isoformat(),))
                conn.commit()
            except Exception as e:
                print(f"[analytics migration warning] {e}")
        # Seed _last_up_signal_by_port from latest UP sample per port so restarts preserve Pre-Down signals
        try:
            rows = conn.execute("""
                SELECT port_id, switch_ip, switch_name, port, tx_dbm, rx_dbm, thr_dbm, sig_status, ts
                FROM infra_samples
                WHERE is_up = 1 AND id IN (
                    SELECT MAX(id) FROM infra_samples WHERE is_up = 1 GROUP BY port_id
                )
            """).fetchall()
            for r in rows:
                _last_up_signal_by_port[r["port_id"]] = {
                    "tx": r["tx_dbm"],
                    "rx": r["rx_dbm"],
                    "thr": r["thr_dbm"],
                    "status": r["sig_status"] or "",
                    "ts": r["ts"] or 0.0,
                    "switch_ip": r["switch_ip"] or "",
                    "switch_name": r["switch_name"] or "",
                    "port": r["port"] or "",
                }
        except Exception:
            pass


def _migrate_history_json_locked(conn):
    with open(_HISTORY_JSON_MIGRATE_FILE, "r", encoding="utf-8") as f:
        raw = json.load(f)
    items = raw if isinstance(raw, list) else (raw.get("items") or raw.get("history") or [])
    if not isinstance(items, list):
        return
    batch = []
    for it in items:
        if not isinstance(it, dict):
            continue
        map_n = str(it.get("map") or it.get("map_name") or "").strip()
        iid = str(it.get("id") or it.get("item_id") or "").strip()
        name = str(it.get("name") or "").strip()
        pop = str(it.get("pop") or "").strip()
        down_s = str(it.get("down_iso") or it.get("down_at") or "").strip()
        up_s = str(it.get("up_iso") or it.get("up_at") or it.get("recovered_at") or "").strip()
        down_dt = _parse_dt_any(down_s)
        up_dt = _parse_dt_any(up_s)
        dur = it.get("duration_sec")
        if dur is None:
            if down_dt and up_dt:
                dur = max(0, int((up_dt - down_dt).total_seconds()))
            else:
                dur = 0
        else:
            try:
                dur = max(0, int(dur))
            except Exception:
                dur = 0
        dkey = f"{map_n}|{iid}|{name}|{down_s}|{up_s}"
        batch.append((
            dkey, map_n, iid, name, pop,
            down_dt.isoformat() if down_dt else down_s,
            up_dt.isoformat() if up_dt else up_s,
            down_dt.timestamp() if down_dt else 0.0,
            up_dt.timestamp() if up_dt else (down_dt.timestamp() if down_dt else 0.0),
            dur,
            str(it.get("status") or ""),
            str(it.get("note") or ""),
            str(it.get("source") or "Orion"),
        ))
    if batch:
        conn.executemany("""
            INSERT OR IGNORE INTO recovery_events
            (dedupe_key, map_name, item_id, name, pop, down_at, up_at, down_ts, up_ts, duration_sec, status, note, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, batch)
        print(f"[analytics] Migrated {len(batch)} client/map recovery records into SQLite ({os.path.basename(ANALYTICS_DB_FILE)}).")


def record_recovery_event_sqlite(map_name, item_id, name, pop, down_dt, up_dt, status="", note="", source="Orion"):
    """Writes a client/map/OLT/wireless down->up recovery event into SQLite safely."""
    try:
        down_iso = down_dt.isoformat() if isinstance(down_dt, datetime) else str(down_dt or "")
        up_iso = up_dt.isoformat() if isinstance(up_dt, datetime) else str(up_dt or "")
        d_dt = down_dt if isinstance(down_dt, datetime) else _parse_dt_any(down_iso)
        u_dt = up_dt if isinstance(up_dt, datetime) else (_parse_dt_any(up_iso) or datetime.now())
        dur = max(0, int((u_dt - d_dt).total_seconds())) if (d_dt and u_dt) else 0
        dkey = f"{map_name}|{item_id}|{name}|{down_iso}|{up_iso}"
        with _db_lock:
            conn = _get_conn()
            conn.execute("""
                INSERT OR IGNORE INTO recovery_events
                (dedupe_key, map_name, item_id, name, pop, down_at, up_at, down_ts, up_ts, duration_sec, status, note, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                dkey, str(map_name or ""), str(item_id or ""), str(name or ""), str(pop or ""),
                d_dt.isoformat() if d_dt else down_iso,
                u_dt.isoformat(),
                d_dt.timestamp() if d_dt else u_dt.timestamp(),
                u_dt.timestamp(),
                dur, str(status or ""), str(note or ""), str(source or "Orion"),
            ))
            conn.commit()
    except Exception:
        pass


def record_infra_scan_sqlite(ports_list, force_sample=False):
    """Records INFRA port optical/traffic samples AND tracks Pre-Down vs Post-Restore signals on outages."""
    global _last_infra_sample_ts, _last_prune_ts
    if not ports_list:
        return
    now_ts = time.time()
    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    should_sample = force_sample or (now_ts - _last_infra_sample_ts >= _MIN_SAMPLE_INTERVAL_SEC)

    try:
        with _db_lock:
            conn = _get_conn()
            open_rows = conn.execute("SELECT id, port_id, down_ts, pre_rx FROM infra_outages WHERE is_open = 1").fetchall()
            open_by_port = {r["port_id"]: dict(r) for r in open_rows}

            sample_batch = []
            for p in ports_list:
                pid = p.get("id")
                if not pid or p.get("stale"):
                    continue
                is_up = bool(p.get("is_up"))
                tx_v = _parse_float_safe(p.get("tx"))
                rx_v = _parse_float_safe(p.get("rx"))
                thr_v = _parse_float_safe(p.get("threshold"))
                sig_st = str(p.get("sig_status") or "")
                sw_ip = str(p.get("switch_ip") or "")
                sw_name = str(p.get("switch_name") or "")
                port_nm = str(p.get("port") or "")
                desc = str(p.get("description") or "")

                if is_up:
                    # If an outage was open for this port, close it and record POST-RESTORE signal!
                    if pid in open_by_port:
                        ov = open_by_port.pop(pid)
                        d_ts = float(ov["down_ts"] or now_ts)
                        dur = max(0, int(now_ts - d_ts))
                        pre_rx = ov.get("pre_rx")
                        delta = round(rx_v - pre_rx, 2) if (rx_v is not None and pre_rx is not None and rx_v > -39 and pre_rx > -39) else None
                        conn.execute("""
                            UPDATE infra_outages
                            SET up_at=?, up_ts=?, duration_sec=?, is_open=0,
                                post_tx=?, post_rx=?, post_thr=?, post_status=?, signal_delta_db=?
                            WHERE id=?
                        """, (now_dt.isoformat(), now_ts, dur, tx_v, rx_v, thr_v, sig_st, delta, ov["id"]))

                    # Always update last known GOOD/UP signal so next outage captures accurate Pre-Down signal
                    if rx_v is not None and rx_v > -39:
                        _last_up_signal_by_port[pid] = {
                            "tx": tx_v, "rx": rx_v, "thr": thr_v, "status": sig_st, "ts": now_ts,
                            "switch_ip": sw_ip, "switch_name": sw_name, "port": port_nm,
                        }
                else:
                    # Port is DOWN -> open an outage record if not already open, saving PRE-DOWN signal!
                    if pid not in open_by_port:
                        prev = _last_up_signal_by_port.get(pid) or {}
                        flap_dt = _parse_dt_any(p.get("flap_iso"))
                        d_dt = flap_dt if (flap_dt and flap_dt <= now_dt + timedelta(minutes=5)) else now_dt
                        conn.execute("""
                            INSERT INTO infra_outages
                            (port_id, switch_ip, switch_name, port, description, down_at, down_ts, is_open,
                             pre_tx, pre_rx, pre_thr, pre_status)
                            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                        """, (
                            pid, sw_ip, sw_name, port_nm, desc,
                            d_dt.isoformat(), d_dt.timestamp(),
                            prev.get("tx"), prev.get("rx"), prev.get("thr"), prev.get("status") or "",
                        ))

                if should_sample:
                    sample_batch.append((
                        now_ts, now_str, pid, sw_ip, sw_name, port_nm,
                        1 if is_up else 0, tx_v, rx_v, thr_v, sig_st,
                        p.get("in_bps"), p.get("out_bps"),
                    ))

            if sample_batch:
                conn.executemany("""
                    INSERT INTO infra_samples
                    (ts, ts_str, port_id, switch_ip, switch_name, port, is_up, tx_dbm, rx_dbm, thr_dbm, sig_status, in_bps, out_bps)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, sample_batch)
                _last_infra_sample_ts = now_ts

            # Periodic rolling cleanup (once every 6h) — outages & recovery_events kept permanently!
            if now_ts - _last_prune_ts > 21600:
                cutoff = now_ts - (_SAMPLE_RETENTION_DAYS * 86400)
                conn.execute("DELETE FROM infra_samples WHERE ts < ?", (cutoff,))
                conn.execute("DELETE FROM latency_samples WHERE ts < ?", (cutoff,))
                _last_prune_ts = now_ts

            conn.commit()
    except Exception:
        pass


def record_latency_sweep_sqlite(summary, force_sample=False):
    """Stores periodic GR/DR/IQ and POP-to-POP RTT snapshots for 24h trend sparklines."""
    global _last_latency_sample_ts
    if not summary or not summary.get("ok"):
        return
    now_ts = time.time()
    if not force_sample and (now_ts - _last_latency_sample_ts < 120):
        return
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    batch = []
    for row in (summary.get("core_matrix") or []):
        nid = row.get("node_id") or ""
        for ring_lbl, k in (("GR-RING", "gr"), ("DR-RING", "dr"), ("IQ-RING", "iq")):
            e = row.get(k) or {}
            if e.get("status") in ("self", "no_route", "unknown"):
                continue
            batch.append((now_ts, now_str, "core", ring_lbl, nid, e.get("avg_ms"), e.get("min_ms"), e.get("max_ms"), e.get("loss_pct"), e.get("status")))
    for ek, e in (summary.get("edges") or {}).items():
        if e.get("status") in ("self", "no_route", "unknown"):
            continue
        batch.append((now_ts, now_str, "edge", e.get("src_id") or "", e.get("dst_id") or "", e.get("avg_ms"), e.get("min_ms"), e.get("max_ms"), e.get("loss_pct"), e.get("status")))
    if not batch:
        return
    try:
        with _db_lock:
            conn = _get_conn()
            conn.executemany("""
                INSERT INTO latency_samples (ts, ts_str, kind, src_id, dst_id, avg_ms, min_ms, max_ms, loss_pct, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, batch)
            conn.commit()
            _last_latency_sample_ts = now_ts
    except Exception:
        pass


def _resolve_date_range(preset="30d", date_from="", date_to=""):
    now = datetime.now()
    p = (preset or "30d").lower().strip()
    if p == "yesterday":
        y = (now - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return y, y.replace(hour=23, minute=59, second=59, microsecond=0)
    if p == "today":
        t = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return t, now
    if p == "custom" and (date_from or date_to):
        dt_f = _parse_dt_any(date_from) or (now - timedelta(days=30))
        dt_t = _parse_dt_any(date_to) or now
        if len(str(date_to or "").strip()) == 10:
            dt_t = dt_t.replace(hour=23, minute=59, second=59)
        return dt_f, dt_t
    days_map = {"24h": 1, "1d": 1, "7d": 7, "1w": 7, "30d": 30, "1m": 30, "90d": 90, "365d": 365, "1y": 365}
    days = days_map.get(p, 30)
    return now - timedelta(days=days), now


def _clip_overlap_sec(down_ts, up_ts, win_start_ts, win_end_ts, fallback_dur=0):
    """Clips an outage interval [down_ts, up_ts] to the selected report window [win_start_ts, win_end_ts].
    Prevents multi-month pre-existing outages from inflating a 24h/7d report to 400+ days!"""
    try:
        d = float(down_ts or 0.0)
        u = float(up_ts or 0.0)
        if d > 0 and u >= d:
            s = max(d, win_start_ts)
            e = min(u, win_end_ts)
            return max(0, int(e - s))
    except Exception:
        pass
    return max(0, min(int(fallback_dur or 0), int(max(0.0, win_end_ts - win_start_ts))))


# Pretty POP names synced with dashboard_ui.html INFRA_MAP_NODES
_POP_PRETTY_NAMES = {
    "IQ": "IQ-RING", "IQ-RING": "IQ-RING",
    "GR": "GR-RING", "GR-RING": "GR-RING",
    "DR": "DR-RING", "DR-RING": "DR-RING",
    "RS2": "RS2", "RS1": "RS1",
    "ZC": "Wahdat Road",
    "CP": "Central Plaza",
    "KM": "Kareem Market",
    "AS": "Nawab Town",
    "SK": "ShahKom",
    "LP": "Lahore Plaza",
    "DT": "Dubai Town",
    "AP": "Adda Plot",
    "SI": "Sunder",
    "HO": "Walton",
    "BA": "Khan Tower",
    "RA": "Royal Arcade",
    "HP": "Haji Park",
    "PG": "Paragon",
    "GM": "Gajjumata",
    "RM": "Lidher",
    "SA": "Soyasal",
    "BN": "Bahria-Nashamen",
    "MB": "Mustafabd",
    "TH": "Theater",
    "FS": "Four Star",
    "AM": "Aljannat Mall",
    "DW": "Darogawala",
    "MC": "Devis",
    "MP": "Mughalpura",
    "GS": "Ghoray Shah",
    "SB": "ShadBagh",
    "SC": "Jain Mandir",
    "AI": "SabziMandi",
}

_PEER_DESC_RE = re.compile(
    r"INFRA_METRO_([A-Z0-9-]+)_((?:ET|XE|GE)-\d+/\d+/\d+(?::\d+)?)(?:_|$)",
    re.IGNORECASE,
)


def _switch_short_code(sw_name):
    s = str(sw_name or "").strip().upper()
    if not s:
        return "UNKNOWN"
    ring_map = {
        "LHE-1501JH-GR": "GR-RING",
        "LHE-1501JH-DR": "DR-RING",
        "LHE-1501JH-IQ": "IQ-RING",
        "LHE-1501JH-RS2": "RS2",
        "LHE-1501JH-RS1": "RS1",
        "SHAHCOM-SW": "SK-SW",
        "BAHRIA-NASHEMAN-W1": "BN-W1",
        "LHE-SHAD-BAGH-M1": "SB-M1",
        "LHE-KKN-TH-W1": "TH-W1",
    }
    if s in ring_map:
        return ring_map[s]
    m = re.match(r"^LHE-\d+([A-Z]{2,3})-([A-Z]\d+)$", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return re.sub(r"^LHE-\d+", "", s) or s


def _pop_label_from_code(code):
    c = str(code or "").strip().upper()
    if not c:
        return "-"
    if c in _POP_PRETTY_NAMES:
        return _POP_PRETTY_NAMES[c]
    base = c.split("-", 1)[0]
    pretty = _POP_PRETTY_NAMES.get(base)
    if pretty and pretty != c:
        return f"{pretty} ({c})"
    return c


def _parse_peer_endpoint(desc):
    parts = str(desc or "").split("|")
    for p in parts:
        seg = p.strip()
        up = seg.upper()
        if not up or up.startswith("INFRA_MGMT_") or up.startswith("MGMT_"):
            continue
        m = _PEER_DESC_RE.search(seg)
        if m:
            peer_code = m.group(1).upper()
            peer_port = m.group(2).lower()
            return peer_code, peer_port
    return None, None


def _merge_interval_seconds(intervals, win_start, win_end):
    """Computes union duration (seconds) of overlapping [start, end] outage intervals clipped to window."""
    clipped = []
    for s, e in intervals:
        if s is None or e is None:
            continue
        lo = max(float(s), float(win_start))
        hi = min(float(e), float(win_end))
        if hi > lo:
            clipped.append((lo, hi))
    if not clipped:
        return 0
    clipped.sort(key=lambda x: x[0])
    merged = [clipped[0]]
    for lo, hi in clipped[1:]:
        p_lo, p_hi = merged[-1]
        if lo <= p_hi:
            merged[-1] = (p_lo, max(p_hi, hi))
        else:
            merged.append((lo, hi))
    return int(sum(hi - lo for lo, hi in merged))


def _build_paired_infra_data(raw_events, ts_f, ts_t, window_sec, now_ts):
    """Groups INFRA outage events into canonical bidirectional physical link pairs (A <-> B)."""
    PAIR_MATCH_TOLERANCE_SEC = 600.0  # 10 min tolerance covers staggered polls / switch reloads
    pairs = {}

    for ev in raw_events:
        my_code = _switch_short_code(ev["switch_name"])
        my_port = str(ev["port"] or "").strip().lower()
        peer_code, peer_port = _parse_peer_endpoint(ev["description"])
        my_ep = (my_code, my_port)
        if peer_code and peer_port and (peer_code, peer_port) != my_ep:
            peer_ep = (peer_code, peer_port)
            ep_a, ep_b = sorted([my_ep, peer_ep])
            pair_key = f"{ep_a[0]}:{ep_a[1]}<->{ep_b[0]}:{ep_b[1]}"
            is_dual = True
            side = "a" if my_ep == ep_a else "b"
        else:
            ep_a, ep_b = my_ep, None
            pair_key = f"{my_code}:{my_port}"
            is_dual = False
            side = "a"

        p = pairs.setdefault(pair_key, {
            "pair_key": pair_key,
            "is_dual": is_dual,
            "ep_a": ep_a,
            "ep_b": ep_b,
            "evs_a": [],
            "evs_b": [],
            "intervals": [],
            "meta_a": None,
            "meta_b": None,
        })
        ev_copy = dict(ev)
        ev_copy["_down_ts"] = float(ev.get("_down_ts") or now_ts)
        ev_copy["_end_ts"] = float(ev.get("_end_ts") or now_ts)
        if side == "a":
            p["evs_a"].append(ev_copy)
            if p["meta_a"] is None:
                p["meta_a"] = {
                    "switch_name": ev["switch_name"],
                    "switch_ip": ev["switch_ip"],
                    "port": ev["port"],
                    "port_id": ev["port_id"],
                    "description": ev["description"],
                }
        else:
            p["evs_b"].append(ev_copy)
            if p["meta_b"] is None:
                p["meta_b"] = {
                    "switch_name": ev["switch_name"],
                    "switch_ip": ev["switch_ip"],
                    "port": ev["port"],
                    "port_id": ev["port_id"],
                    "description": ev["description"],
                }
        p["intervals"].append((ev_copy["_down_ts"], ev_copy["_end_ts"]))

    def _side_summary(ep, evs, meta):
        if ep is None:
            return None
        code, port = ep
        label = _pop_label_from_code(code)
        pre_rxs = [e["pre_rx"] for e in evs if e.get("pre_rx") is not None and e["pre_rx"] > -39]
        post_rxs = [e["post_rx"] for e in evs if e.get("post_rx") is not None and e["post_rx"] > -39]
        pre_txs = [e["pre_tx"] for e in evs if e.get("pre_tx") is not None]
        post_txs = [e["post_tx"] for e in evs if e.get("post_tx") is not None]
        avg_pre = round(sum(pre_rxs) / len(pre_rxs), 2) if pre_rxs else None
        avg_post = round(sum(post_rxs) / len(post_rxs), 2) if post_rxs else None
        avg_delta = round(avg_post - avg_pre, 2) if (avg_pre is not None and avg_post is not None) else None
        return {
            "code": code,
            "label": label,
            "switch_name": meta["switch_name"] if meta else code,
            "switch_ip": meta["switch_ip"] if meta else "",
            "port": meta["port"] if meta else port,
            "port_id": meta["port_id"] if meta else "",
            "description": meta["description"] if meta else "",
            "has_data": len(evs) > 0,
            "outages": len(evs),
            "open_now": any(e["is_open"] for e in evs),
            "avg_pre_rx": avg_pre,
            "avg_post_rx": avg_post,
            "avg_pre_tx": round(sum(pre_txs) / len(pre_txs), 2) if pre_txs else None,
            "avg_post_tx": round(sum(post_txs) / len(post_txs), 2) if post_txs else None,
            "avg_delta_db": avg_delta,
        }

    def _event_side_obj(ev):
        if ev is None:
            return None
        return {
            "id": ev["id"],
            "port_id": ev["port_id"],
            "switch_name": ev["switch_name"],
            "switch_ip": ev["switch_ip"],
            "port": ev["port"],
            "description": ev["description"],
            "down_at": ev["down_at"],
            "up_at": ev["up_at"],
            "duration_sec": ev["duration_sec"],
            "duration_str": ev["duration_str"],
            "is_open": ev["is_open"],
            "pre_tx": ev["pre_tx"],
            "pre_rx": ev["pre_rx"],
            "pre_thr": ev["pre_thr"],
            "pre_status": ev["pre_status"],
            "post_tx": ev["post_tx"],
            "post_rx": ev["post_rx"],
            "post_thr": ev["post_thr"],
            "post_status": ev["post_status"],
            "signal_delta_db": ev["signal_delta_db"],
        }

    paired_summary = []
    paired_events = []

    for p in pairs.values():
        sa = _side_summary(p["ep_a"], p["evs_a"], p["meta_a"])
        sb = _side_summary(p["ep_b"], p["evs_b"], p["meta_b"])
        if sb:
            pair_label = f"{sa['label']} \u2194 {sb['label']}"
            port_pair = f"{sa['port']} \u2194 {sb['port']}"
        else:
            desc_short = (sa.get("description") or "").split("|")[0].strip()
            pair_label = f"{sa['label']} ({sa['port']})"
            port_pair = desc_short or sa["port"]

        # Greedy closest-time 1-to-1 matching between evs_a and evs_b
        evs_a = sorted(p["evs_a"], key=lambda x: x["_down_ts"])
        evs_b = sorted(p["evs_b"], key=lambda x: x["_down_ts"])
        candidates = []
        for ia, ea in enumerate(evs_a):
            for ib, eb in enumerate(evs_b):
                diff = abs(ea["_down_ts"] - eb["_down_ts"])
                if diff <= PAIR_MATCH_TOLERANCE_SEC:
                    candidates.append((diff, ia, ib))
        candidates.sort(key=lambda x: x[0])
        used_a, used_b = set(), set()
        link_ev_groups = []
        for diff, ia, ib in candidates:
            if ia in used_a or ib in used_b:
                continue
            used_a.add(ia)
            used_b.add(ib)
            link_ev_groups.append((evs_a[ia], evs_b[ib], ""))

        # Remaining unmatched events (check if nested inside an opposite-side outage window)
        for ia, ea in enumerate(evs_a):
            if ia in used_a:
                continue
            nested = any((eb["_down_ts"] - 30) <= ea["_down_ts"] <= (eb["_end_ts"] + 30) for eb in evs_b)
            note = f"Inside {sb['code']} outage" if (nested and sb) else (f"Only {sa['code']} logged" if sb else "")
            link_ev_groups.append((ea, None, note))
        for ib, eb in enumerate(evs_b):
            if ib in used_b:
                continue
            nested = any((ea["_down_ts"] - 30) <= eb["_down_ts"] <= (ea["_end_ts"] + 30) for ea in evs_a)
            note = f"Inside {sa['code']} outage" if nested else f"Only {sb['code']} logged"
            link_ev_groups.append((None, eb, note))

        closed_durs = []
        for ea, eb, note in link_ev_groups:
            both = [x for x in (ea, eb) if x is not None]
            is_open = any(x["is_open"] for x in both)
            min_down_ev = min(both, key=lambda x: x["_down_ts"])
            max_end_ts = max(x["_end_ts"] for x in both)
            min_down_ts = min(x["_down_ts"] for x in both)
            if is_open:
                up_at = "STILL DOWN"
            else:
                up_at = max(both, key=lambda x: x["_end_ts"])["up_at"]
            dur = _clip_overlap_sec(min_down_ts, max_end_ts, ts_f, ts_t, max(x["duration_sec"] for x in both))
            if not is_open:
                closed_durs.append(dur)
            paired_events.append({
                "pair_key": p["pair_key"],
                "pair_label": pair_label,
                "port_pair": port_pair,
                "is_dual": p["is_dual"],
                "side_a_label": sa["label"],
                "side_b_label": sb["label"] if sb else "",
                "side_a_code": sa["code"],
                "side_b_code": sb["code"] if sb else "",
                "side_a_port": sa["port"],
                "side_b_port": sb["port"] if sb else "",
                "down_at": min_down_ev["down_at"],
                "up_at": up_at,
                "is_open": is_open,
                "duration_sec": dur,
                "duration_str": _human_dur(dur),
                "match_note": note,
                "_sort_ts": min_down_ts,
                "side_a": _event_side_obj(ea),
                "side_b": _event_side_obj(eb),
            })

        eff_down = min(window_sec, float(_merge_interval_seconds(p["intervals"], ts_f, ts_t)))
        uptime = max(0.0, min(100.0, (1.0 - (eff_down / window_sec)) * 100.0))
        open_now = bool(sa["open_now"] or (sb and sb["open_now"]))
        mttr = int(sum(closed_durs) / len(closed_durs)) if closed_durs else (int(eff_down) if open_now else 0)
        degraded = bool(
            (sa.get("avg_delta_db") is not None and sa["avg_delta_db"] <= -1.0)
            or (sb and sb.get("avg_delta_db") is not None and sb["avg_delta_db"] <= -1.0)
        )
        paired_summary.append({
            "pair_key": p["pair_key"],
            "pair_label": pair_label,
            "port_pair": port_pair,
            "is_dual": p["is_dual"],
            "outages": len(link_ev_groups),
            "port_events_total": len(evs_a) + len(evs_b),
            "open_now": open_now,
            "degraded": degraded,
            "total_sec": int(eff_down),
            "total_str": _human_dur(int(eff_down)),
            "mttr_str": _human_dur(mttr),
            "uptime_pct": round(uptime, 3),
            "side_a": sa,
            "side_b": sb,
        })

    paired_summary.sort(key=lambda x: (-int(x["open_now"]), -int(x["is_dual"]), -x["outages"], -x["total_sec"]))
    paired_events.sort(key=lambda x: (-int(x["is_open"]), -x["_sort_ts"]))
    for pe in paired_events:
        pe.pop("_sort_ts", None)
    return paired_summary, paired_events


def get_analytics_report(scope="infra", preset="30d", date_from="", date_to="", q="", port_id="", map_filter="all", min_dur=0):
    """Returns accurate SLA / Outage / Pre-vs-Post Signal report for INFRA ports or Clients/Maps."""
    dt_f, dt_t = _resolve_date_range(preset, date_from, date_to)
    ts_f, ts_t = dt_f.timestamp(), dt_t.timestamp()
    window_sec = max(60.0, ts_t - ts_f)
    q_toks = [t for t in (q or "").lower().strip().split() if t]
    mf = (map_filter or "all").strip()
    try:
        min_d = max(0, int(min_dur or 0))
    except Exception:
        min_d = 0
    now_ts = time.time()

    with _db_lock:
        conn = _get_conn()
        if (scope or "infra").lower() == "clients":
            rows = conn.execute("""
                SELECT map_name, item_id, name, pop, down_at, up_at, down_ts, up_ts, duration_sec, status, note, source
                FROM recovery_events
                WHERE up_ts >= ? AND down_ts <= ?
                ORDER BY up_ts DESC
            """, (ts_f, ts_t)).fetchall()
            filtered = []
            by_item = {}
            flaps_skipped = 0
            seen_keys = set()
            for r in rows:
                if mf and mf.lower() != "all" and (r["map_name"] or "").lower() != mf.lower():
                    continue
                hay = f"{r['map_name']} {r['name']} {r['pop']} {r['status']} {r['note']} {r['source']}".lower()
                if q_toks and not all(t in hay for t in q_toks):
                    continue
                # Dedupe exact duplicate (map, name, down_at[:19], up_at[:19])
                dk = (r["map_name"], r["name"], str(r["down_at"])[:19], str(r["up_at"])[:19])
                if dk in seen_keys:
                    continue
                seen_keys.add(dk)

                raw_dur = int(r["duration_sec"] or 0)
                if min_d > 0 and raw_dur < min_d:
                    flaps_skipped += 1
                    continue
                dur = _clip_overlap_sec(r["down_ts"], r["up_ts"], ts_f, ts_t, raw_dur)
                rec = {
                    "map_name": r["map_name"],
                    "item_id": r["item_id"],
                    "name": r["name"],
                    "pop": r["pop"],
                    "down_at": r["down_at"],
                    "up_at": r["up_at"],
                    "duration_sec": dur,
                    "raw_duration_sec": raw_dur,
                    "duration_str": _human_dur(dur) + (f" (total {_human_dur(raw_dur)})" if raw_dur > dur + 60 else ""),
                    "status": r["status"],
                    "note": r["note"],
                    "source": r["source"],
                }
                filtered.append(rec)
                gk = f"{r['map_name']}|{r['pop']}|{r['name']}"
                g = by_item.setdefault(gk, {
                    "map_name": r["map_name"], "pop": r["pop"], "name": r["name"],
                    "outages": 0, "total_sec": 0, "max_sec": 0,
                })
                g["outages"] += 1
                g["total_sec"] += dur
                g["max_sec"] = max(g["max_sec"], dur)

            summary_list = []
            for g in by_item.values():
                # Clamp per-item total inside window to window_sec (multiple overlapping events can't exceed 100% downtime)
                eff_down = min(window_sec, float(g["total_sec"]))
                mttr = int(g["total_sec"] / g["outages"]) if g["outages"] else 0
                uptime = max(0.0, min(100.0, (1.0 - (eff_down / window_sec)) * 100.0))
                summary_list.append({
                    "map_name": g["map_name"],
                    "pop": g["pop"],
                    "name": g["name"],
                    "outages": g["outages"],
                    "total_sec": int(eff_down),
                    "total_str": _human_dur(int(eff_down)),
                    "mttr_str": _human_dur(mttr),
                    "max_str": _human_dur(min(int(window_sec), g["max_sec"])),
                    "uptime_pct": round(uptime, 3),
                })
            summary_list.sort(key=lambda x: (-x["outages"], -x["total_sec"]))
            total_outages = len(filtered)
            durs_sorted = sorted(x["duration_sec"] for x in filtered)
            avg_mttr = int(sum(durs_sorted) / len(durs_sorted)) if durs_sorted else 0
            median_mttr = durs_sorted[len(durs_sorted) // 2] if durs_sorted else 0
            avg_uptime = round(sum(x["uptime_pct"] for x in summary_list) / len(summary_list), 2) if summary_list else 100.0
            worst_dur = max((x["total_sec"] for x in summary_list), default=0)
            return {
                "ok": True,
                "scope": "clients",
                "preset": preset,
                "map_filter": mf,
                "min_dur": min_d,
                "flaps_skipped": flaps_skipped,
                "from": dt_f.strftime("%Y-%m-%d %H:%M"),
                "to": dt_t.strftime("%Y-%m-%d %H:%M"),
                "total_outages": total_outages,
                "unique_items": len(summary_list),
                "avg_uptime_pct": avg_uptime,
                "worst_downtime_str": _human_dur(worst_dur),
                "avg_mttr_str": _human_dur(avg_mttr),
                "median_mttr_str": _human_dur(median_mttr),
                "summary": summary_list[:300],
                "events": filtered[:500],
            }

        # Default scope: INFRA Outages & Pre/Post Optical Signals
        sql = """
            SELECT * FROM infra_outages
            WHERE ((down_ts <= ? AND (is_open = 1 OR up_ts >= ?)) OR (is_open = 1))
        """
        params = [ts_t, ts_f]
        if port_id:
            sql += " AND port_id = ?"
            params.append(port_id)
        sql += " ORDER BY is_open DESC, down_ts DESC"
        rows = conn.execute(sql, params).fetchall()

        filtered = []
        raw_for_pairing = []
        by_port = {}
        degraded_cnt = 0
        open_cnt = 0
        flaps_skipped = 0
        for r in rows:
            _my_code = _switch_short_code(r["switch_name"])
            _peer_code, _peer_port = _parse_peer_endpoint(r["description"])
            _pretty_my = _pop_label_from_code(_my_code)
            _pretty_peer = _pop_label_from_code(_peer_code) if _peer_code else ""
            hay = f"{r['switch_name']} {r['switch_ip']} {r['port']} {r['description']} {r['pre_status']} {r['post_status']} {_pretty_my} {_pretty_peer} {_my_code} {_peer_code or ''}".lower()
            if q_toks and not all(t in hay for t in q_toks):
                continue
            is_open = bool(r["is_open"])
            ev_down_ts = float(r["down_ts"] or now_ts)
            ev_end_ts = now_ts if is_open else float(r["up_ts"] or ev_down_ts)
            raw_dur = max(0, int(ev_end_ts - ev_down_ts)) if is_open else int(r["duration_sec"] or 0)
            if (not is_open) and min_d > 0 and raw_dur < min_d:
                flaps_skipped += 1
                continue
            dur = _clip_overlap_sec(ev_down_ts, ev_end_ts, ts_f, ts_t, raw_dur)
            if is_open:
                open_cnt += 1
            delta = r["signal_delta_db"]
            if delta is not None and delta <= -1.0:
                degraded_cnt += 1
            rec = {
                "id": r["id"],
                "port_id": r["port_id"],
                "switch_ip": r["switch_ip"],
                "switch_name": r["switch_name"],
                "port": r["port"],
                "description": r["description"],
                "down_at": r["down_at"],
                "up_at": r["up_at"] or "STILL DOWN",
                "is_open": is_open,
                "duration_sec": dur,
                "duration_str": _human_dur(dur),
                "pre_tx": r["pre_tx"],
                "pre_rx": r["pre_rx"],
                "pre_thr": r["pre_thr"],
                "pre_status": r["pre_status"] or "-",
                "post_tx": r["post_tx"],
                "post_rx": r["post_rx"],
                "post_thr": r["post_thr"],
                "post_status": r["post_status"] or ("DOWN" if is_open else "-"),
                "signal_delta_db": delta,
            }
            filtered.append(rec)
            rec_p = dict(rec)
            rec_p["_down_ts"] = ev_down_ts
            rec_p["_end_ts"] = ev_end_ts
            raw_for_pairing.append(rec_p)

            g = by_port.setdefault(r["port_id"], {
                "port_id": r["port_id"], "switch_name": r["switch_name"], "switch_ip": r["switch_ip"],
                "port": r["port"], "description": r["description"],
                "outages": 0, "total_sec": 0, "pre_rxs": [], "post_rxs": [], "open_now": False,
            })
            g["outages"] += 1
            g["total_sec"] += dur
            if is_open:
                g["open_now"] = True
            if r["pre_rx"] is not None and r["pre_rx"] > -39:
                g["pre_rxs"].append(r["pre_rx"])
            if r["post_rx"] is not None and r["post_rx"] > -39:
                g["post_rxs"].append(r["post_rx"])

        summary_list = []
        for g in by_port.values():
            eff_down = min(window_sec, float(g["total_sec"]))
            mttr = int(g["total_sec"] / g["outages"]) if g["outages"] else 0
            uptime = max(0.0, min(100.0, (1.0 - (eff_down / window_sec)) * 100.0))
            avg_pre = round(sum(g["pre_rxs"]) / len(g["pre_rxs"]), 2) if g["pre_rxs"] else None
            avg_post = round(sum(g["post_rxs"]) / len(g["post_rxs"]), 2) if g["post_rxs"] else None
            avg_delta = round(avg_post - avg_pre, 2) if (avg_pre is not None and avg_post is not None) else None
            summary_list.append({
                "port_id": g["port_id"],
                "switch_name": g["switch_name"],
                "switch_ip": g["switch_ip"],
                "port": g["port"],
                "description": g["description"],
                "outages": g["outages"],
                "open_now": g["open_now"],
                "total_sec": int(eff_down),
                "total_str": _human_dur(int(eff_down)),
                "mttr_str": _human_dur(mttr),
                "uptime_pct": round(uptime, 3),
                "avg_pre_rx": avg_pre,
                "avg_post_rx": avg_post,
                "avg_delta_db": avg_delta,
            })
        summary_list.sort(key=lambda x: (-int(x["open_now"]), -x["outages"], -x["total_sec"]))

        total_outages = len(filtered)
        closed_durs = [x["duration_sec"] for x in filtered if not x["is_open"]]
        avg_mttr = int(sum(closed_durs) / len(closed_durs)) if closed_durs else 0
        sample_cnt = conn.execute("SELECT COUNT(*) FROM infra_samples").fetchone()[0]
        rec_cnt = conn.execute("SELECT COUNT(*) FROM recovery_events").fetchone()[0]
        avg_uptime = round(sum(x["uptime_pct"] for x in summary_list) / len(summary_list), 3) if summary_list else 100.0
        worst_dur = max((x["total_sec"] for x in summary_list), default=0)
        paired_summary, paired_events = _build_paired_infra_data(raw_for_pairing, ts_f, ts_t, window_sec, now_ts)

        return {
            "ok": True,
            "scope": "infra",
            "preset": preset,
            "min_dur": min_d,
            "flaps_skipped": flaps_skipped,
            "open_now_count": open_cnt,
            "from": dt_f.strftime("%Y-%m-%d %H:%M"),
            "to": dt_t.strftime("%Y-%m-%d %H:%M"),
            "total_outages": total_outages,
            "unique_items": len(summary_list),
            "paired_link_count": len(paired_summary),
            "degraded_count": degraded_cnt,
            "avg_uptime_pct": avg_uptime,
            "worst_downtime_str": _human_dur(worst_dur),
            "avg_mttr_str": _human_dur(avg_mttr),
            "db_stats": {"infra_samples": sample_cnt, "recovery_events": rec_cnt},
            "paired_summary": paired_summary[:200],
            "paired_events": paired_events[:400],
            "summary": summary_list[:300],
            "events": filtered[:500],
        }


def get_signal_trend(port_id, hours=24):
    since = time.time() - (max(1, min(720, int(hours or 24))) * 3600)
    with _db_lock:
        conn = _get_conn()
        rows = conn.execute("""
            SELECT ts, ts_str, is_up, tx_dbm, rx_dbm, thr_dbm, in_bps, out_bps
            FROM infra_samples
            WHERE port_id = ? AND ts >= ?
            ORDER BY ts ASC
        """, (port_id, since)).fetchall()
    pts = [dict(r) for r in rows]
    return {"ok": True, "port_id": port_id, "hours": hours, "points": pts[-288:]}


def get_latency_trend(kind="core", src_id="GR-RING", dst_id="", hours=24):
    since = time.time() - (max(1, min(720, int(hours or 24))) * 3600)
    with _db_lock:
        conn = _get_conn()
        rows = conn.execute("""
            SELECT ts, ts_str, avg_ms, min_ms, max_ms, loss_pct, status
            FROM latency_samples
            WHERE kind = ? AND src_id = ? AND dst_id = ? AND ts >= ?
            ORDER BY ts ASC
        """, (kind, src_id, dst_id, since)).fetchall()
    pts = [dict(r) for r in rows]
    return {"ok": True, "kind": kind, "src_id": src_id, "dst_id": dst_id, "hours": hours, "points": pts[-288:]}


def get_all_acks():
    now_ts = time.time()
    out = {}
    with _db_lock:
        conn = _get_conn()
        rows = conn.execute("SELECT * FROM item_acks").fetchall()
    for r in rows:
        snz = float(r["snooze_until"] or 0)
        out[r["item_id"]] = {
            "item_id": r["item_id"],
            "ack_by": r["ack_by"] or "",
            "reason": r["reason"] or "",
            "ack_at": r["ack_at"] or "",
            "snooze_until": snz,
            "snoozed": snz > now_ts,
        }
    return out


def set_item_ack(item_id, action="ack", ack_by="NOC", reason="", snooze_min=0):
    iid = str(item_id or "").strip()
    if not iid:
        return False, "Missing item_id"
    with _db_lock:
        conn = _get_conn()
        if action == "clear":
            conn.execute("DELETE FROM item_acks WHERE item_id = ?", (iid,))
        else:
            snz_until = time.time() + (int(snooze_min) * 60) if int(snooze_min or 0) > 0 else 0.0
            conn.execute("""
                INSERT OR REPLACE INTO item_acks (item_id, ack_by, reason, ack_at, snooze_until)
                VALUES (?, ?, ?, ?, ?)
            """, (iid, str(ack_by or "NOC")[:40], str(reason or "")[:200], datetime.now().strftime("%Y-%m-%d %H:%M"), snz_until))
        conn.commit()
    return True, ""


def export_analytics_excel_bytes(scope="infra", preset="30d", date_from="", date_to="", q="", port_id="", map_filter="all", min_dur=0):
    rep = get_analytics_report(scope=scope, preset=preset, date_from=date_from, date_to=date_to, q=q, port_id=port_id, map_filter=map_filter, min_dur=min_dur)
    import io as _io
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = openpyxl.Workbook()
    hdr_fill = PatternFill("solid", fgColor="1E3A8A")
    hdr_font = Font(color="FFFFFF", bold=True, size=10)
    ws = wb.active

    if scope == "clients":
        ws.title = "Client SLA Summary"
        headers = ["Map / Ring", "POP", "Client / Link Name", "Outage Count", "Total Downtime", "Avg MTTR", "Longest Outage", "Uptime %"]
        ws.append([f"KKN-NMS Client / Map SLA Report ({rep['from']} to {rep['to']})"])
        ws.append(headers)
        for ci in range(1, len(headers) + 1):
            c = ws.cell(2, ci); c.fill = hdr_fill; c.font = hdr_font; c.alignment = Alignment(horizontal="center")
        for s in rep["summary"]:
            ws.append([s["map_name"], s["pop"], s["name"], s["outages"], s["total_str"], s["mttr_str"], s["max_str"], f"{s['uptime_pct']:.3f}%"])
        ws2 = wb.create_sheet("Outage Events")
        h2 = ["Map", "POP", "Client / Link", "Down At", "Restored At", "Duration", "Status", "Note", "Source"]
        ws2.append(h2)
        for ci in range(1, len(h2) + 1):
            c = ws2.cell(1, ci); c.fill = hdr_fill; c.font = hdr_font
        for ev in rep["events"]:
            ws2.append([ev["map_name"], ev["pop"], ev["name"], ev["down_at"], ev["up_at"], ev["duration_str"], ev["status"], ev["note"], ev["source"]])
        for target, widths in ((ws, [18, 18, 44, 14, 16, 14, 16, 12]), (ws2, [16, 16, 40, 22, 22, 14, 18, 36, 14])):
            for i, w in enumerate(widths, 1):
                target.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    else:
        def _fmt_db_cell(v):
            return f"{float(v):.2f}" if v is not None else "-"

        def _fmt_delta_cell(v):
            return f"{float(v):+.2f}" if v is not None else "-"

        # Sheet 1 (Default): Paired Link SLA Summary (Side A <-> Side B)
        ws.title = "Paired Link SLA (A<->B)"
        ws.append([f"KKN-NMS Paired INFRA Link SLA & Optical Signal Report ({rep['from']} to {rep['to']})"])
        hp = [
            "Link Pair (A <-> B)", "Ports (A <-> B)", "Link Outages", "Downtime", "MTTR", "Uptime %",
            "Side A Switch", "Side A Port", "A Pre-Rx (dBm)", "A Post-Rx (dBm)", "A Delta (dB)",
            "Side B Switch", "Side B Port", "B Pre-Rx (dBm)", "B Post-Rx (dBm)", "B Delta (dB)",
        ]
        ws.append(hp)
        for ci in range(1, len(hp) + 1):
            c = ws.cell(2, ci); c.fill = hdr_fill; c.font = hdr_font; c.alignment = Alignment(horizontal="center")
        for ps in (rep.get("paired_summary") or []):
            sa = ps.get("side_a") or {}
            sb = ps.get("side_b") or {}
            ws.append([
                ps["pair_label"], ps["port_pair"],
                f"{ps['outages']}" + (" (DOWN)" if ps.get("open_now") else ""),
                ps["total_str"], ps["mttr_str"], f"{ps['uptime_pct']:.3f}%",
                sa.get("switch_name", "-"), sa.get("port", "-"),
                _fmt_db_cell(sa.get("avg_pre_rx")), _fmt_db_cell(sa.get("avg_post_rx")), _fmt_delta_cell(sa.get("avg_delta_db")),
                sb.get("switch_name", "-") if sb else "-", sb.get("port", "-") if sb else "-",
                _fmt_db_cell(sb.get("avg_pre_rx")) if sb else "-",
                _fmt_db_cell(sb.get("avg_post_rx")) if sb else "-",
                _fmt_delta_cell(sb.get("avg_delta_db")) if sb else "-",
            ])

        # Sheet 2: Paired Outage Events (A <-> B side by side)
        ws_pe = wb.create_sheet("Paired Outage Events")
        hpe = [
            "Link Pair", "Down At", "Restored At", "Duration", "Note",
            "A Port", "A Pre Tx/Rx", "A Post Tx/Rx", "A Delta (dB)", "A Status",
            "B Port", "B Pre Tx/Rx", "B Post Tx/Rx", "B Delta (dB)", "B Status",
        ]
        ws_pe.append(hpe)
        for ci in range(1, len(hpe) + 1):
            c = ws_pe.cell(1, ci); c.fill = hdr_fill; c.font = hdr_font
        for pe in (rep.get("paired_events") or []):
            ea = pe.get("side_a") or {}
            eb = pe.get("side_b") or {}
            ws_pe.append([
                pe["pair_label"], pe["down_at"], pe["up_at"], pe["duration_str"], pe.get("match_note", ""),
                ea.get("port", "-") if ea else "-",
                f"{_fmt_db_cell(ea.get('pre_tx'))} / {_fmt_db_cell(ea.get('pre_rx'))}" if ea else "-",
                f"{_fmt_db_cell(ea.get('post_tx'))} / {_fmt_db_cell(ea.get('post_rx'))}" if ea else "-",
                _fmt_delta_cell(ea.get("signal_delta_db")) if ea else "-",
                ("DOWN" if ea.get("is_open") else ea.get("post_status", "-")) if ea else "-",
                eb.get("port", "-") if eb else "-",
                f"{_fmt_db_cell(eb.get('pre_tx'))} / {_fmt_db_cell(eb.get('pre_rx'))}" if eb else "-",
                f"{_fmt_db_cell(eb.get('post_tx'))} / {_fmt_db_cell(eb.get('post_rx'))}" if eb else "-",
                _fmt_delta_cell(eb.get("signal_delta_db")) if eb else "-",
                ("DOWN" if eb.get("is_open") else eb.get("post_status", "-")) if eb else "-",
            ])

        # Sheet 3: Individual Port SLA Summary
        ws3 = wb.create_sheet("Individual Ports SLA")
        headers = ["Switch / POP", "IP", "Port", "INFRA Description", "Outages", "Total Downtime", "Avg MTTR", "Uptime %", "Avg Pre-Down Rx", "Avg Post-Up Rx", "Signal Delta (dB)"]
        ws3.append([f"KKN-NMS INFRA Optical Signal & SLA Report ({rep['from']} to {rep['to']})"])
        ws3.append(headers)
        for ci in range(1, len(headers) + 1):
            c = ws3.cell(2, ci); c.fill = hdr_fill; c.font = hdr_font; c.alignment = Alignment(horizontal="center")
        for s in rep["summary"]:
            ws3.append([
                s["switch_name"], s["switch_ip"], s["port"], s["description"], s["outages"],
                s["total_str"], s["mttr_str"], f"{s['uptime_pct']:.3f}%",
                s["avg_pre_rx"] if s["avg_pre_rx"] is not None else "-",
                s["avg_post_rx"] if s["avg_post_rx"] is not None else "-",
                _fmt_delta_cell(s["avg_delta_db"]),
            ])

        # Sheet 4: Individual Pre & Post Signal Outages
        ws4 = wb.create_sheet("Pre & Post Port Events")
        h4 = ["Switch", "Port", "Description", "Down At", "Restored At", "Duration", "Pre-Down Tx", "Pre-Down Rx", "Post-Up Tx", "Post-Up Rx", "Delta (dB)", "Status"]
        ws4.append(h4)
        for ci in range(1, len(h4) + 1):
            c = ws4.cell(1, ci); c.fill = hdr_fill; c.font = hdr_font
        for ev in rep["events"]:
            ws4.append([
                ev["switch_name"], ev["port"], ev["description"], ev["down_at"], ev["up_at"], ev["duration_str"],
                ev["pre_tx"] if ev["pre_tx"] is not None else "-",
                ev["pre_rx"] if ev["pre_rx"] is not None else "-",
                ev["post_tx"] if ev["post_tx"] is not None else "-",
                ev["post_rx"] if ev["post_rx"] is not None else "-",
                _fmt_delta_cell(ev["signal_delta_db"]),
                "STILL DOWN" if ev["is_open"] else ev["post_status"],
            ])

        for target, widths in (
            (ws, [38, 22, 14, 13, 12, 11, 18, 11, 14, 14, 12, 18, 11, 14, 14, 12]),
            (ws_pe, [34, 21, 21, 13, 22, 11, 16, 16, 12, 12, 11, 16, 16, 12, 12]),
            (ws3, [20, 15, 12, 46, 10, 16, 13, 12, 16, 16, 16]),
            (ws4, [20, 12, 42, 22, 22, 14, 12, 12, 12, 12, 12, 14]),
        ):
            for i, w in enumerate(widths, 1):
                target.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w

    buf = _io.BytesIO()
    wb.save(buf)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    fname = f"KKN_NMS_{scope.upper()}_SLA_Report_{stamp}.xlsx"
    return buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", fname
