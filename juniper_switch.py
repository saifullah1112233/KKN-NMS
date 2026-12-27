"""
Juniper POP Switch NETCONF & POPs/Ports Explorer Module
-------------------------------------------------------
Loaded directly into orion_dashboard.py namespace so all shared state
(SWIS queries, synced down times, notes, switch locks) works with zero logic change.
"""

# ---------- on-demand optical signal check (Method 1: button click only) ----------

_PHYS_PORT_RE = re.compile(r'\b((?:xe|ge|fe|et|so)-\d+/\d+/\d+(?::\d+)?)\b', re.IGNORECASE)
_SIGNAL_CACHE_TTL = 30
_signal_cache = {}          # iid -> (ts, result_dict)
_switch_locks = {}          # ip -> Lock
_switch_locks_guard = threading.Lock()


def _read_switch_credentials():
    creds = {}
    if os.path.exists(SWITCH_CREDENTIALS_FILE):
        with open(SWITCH_CREDENTIALS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    creds[k.strip().lower()] = v.strip()
    return creds.get("username"), creds.get("password")


def _opt_text(element, *tags):
    for tag in tags:
        el = element.find(".//" + tag)
        if el is not None and el.text:
            return el.text.strip()
    return "N/A"


def _mw_to_dbm(mw_str):
    try:
        return f"{10 * math.log10(float(mw_str)):.2f}"
    except Exception:
        return "N/A"


def _determine_sig_status(rx_str, thr_str):
    try:
        rx = float(rx_str)
    except (TypeError, ValueError):
        return "Down"
    if rx <= -40:
        return "Down"
    try:
        thr = float(thr_str)
    except (TypeError, ValueError):
        return "?"
    diff = rx - thr
    if diff < 0:
        return "Port is Down" if abs(diff) >= 10 else "Weak Signal"
    return "Weak Signal" if diff <= 3 else "OK"


def check_interface_signal(item_id, force=False):
    """On-demand optical signal check for a single Orion interface ('I:123')."""
    if not isinstance(item_id, str) or not item_id.startswith("I:") or not item_id[2:].isdigit():
        return {"ok": False, "error": "Sirf interface (port) ka signal check ho sakta hai"}
    iid = int(item_id[2:])

    now = time.time()
    cached = _signal_cache.get(iid)
    if cached and not force and (now - cached[0]) < _SIGNAL_CACHE_TTL:
        return cached[1]

    sw_user, sw_pass = _read_switch_credentials()
    if not sw_user or not sw_pass or "yahan_apna" in sw_pass:
        return {"ok": False, "error": "Username or password missing in switch_credentials.txt"}

    try:
        rows = swis_query(f"""
            SELECT TOP 1 I.InterfaceID, I.Name, I.Caption, I.InterfaceAlias,
                   I.Node.IPAddress AS NodeIP, I.Node.Caption AS NodeName
            FROM Orion.NPM.Interfaces I
            WHERE I.InterfaceID = {iid}
        """)
    except Exception as e:
        return {"ok": False, "error": f"Orion SWIS error: {str(e)[:120]}"}

    if not rows:
        return {"ok": False, "error": "Interface not found in Orion"}

    row = rows[0]
    node_ip = (row.get("NodeIP") or "").strip()
    if not node_ip:
        return {"ok": False, "error": "POP switch IP address not found in Orion"}

    phys_port = None
    for field in (row.get("Name"), row.get("Caption"), row.get("InterfaceAlias")):
        if field:
            m = _PHYS_PORT_RE.search(field)
            if m:
                phys_port = m.group(1).lower()
                break

    if not phys_port:
        label = row.get("Name") or row.get("Caption") or f"I:{iid}"
        return {"ok": False, "error": f"Not a physical optical port ({label[:40]})"}

    with _switch_locks_guard:
        lock = _switch_locks.setdefault(node_ip, threading.Lock())

    try:
        from jnpr.junos import Device
        with lock:
            dev = Device(host=node_ip, user=sw_user, password=sw_pass, timeout=10)
            dev.open()
            try:
                dev.timeout = 30
                optics_xml = dev.rpc.get_interface_optics_diagnostics_information(interface_name=phys_port)
            finally:
                dev.close()
    except Exception as e:
        return {"ok": False, "error": f"Switch ({node_ip}) connection failed: {str(e)[:120]}"}

    optics = optics_xml.find(".//optics-diagnostics") if optics_xml is not None else None
    if optics is None:
        res = {"ok": False, "error": f"No SFP/Optics transceiver installed on {phys_port} (Copper/Empty)"}
        _signal_cache[iid] = (time.time(), res)
        return res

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

    res = {
        "ok": True,
        "port": phys_port,
        "tx": tx,
        "rx": rx,
        "threshold": thr,
        "sig_status": _determine_sig_status(rx, thr),
        "checked_at": datetime.now().strftime("%H:%M:%S"),
    }
    _signal_cache[iid] = (time.time(), res)
    return res


_IFACE_SYNC_RE = re.compile(r'\b((?:xe|ge|fe|et|so)-\d+/\d+/\d+(?::\d+)?|ae\d+|(?:em|fxp|me)\d+)\b', re.IGNORECASE)
_FLAP_DT_RE = re.compile(r'(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})')


def _apply_synced_time_in_memory(item_id, flap_dt):
    """Update synced_down_times, down_since_fallback, and latest_data immediately."""
    iso = flap_dt.isoformat()
    with sync_time_lock:
        synced_down_times[item_id] = flap_dt
    for k in list(down_since_fallback.keys()):
        if k.endswith(f"|{item_id}"):
            down_since_fallback[k] = flap_dt
    try:
        maps_dict = latest_data.get("maps") or {}
        for m_items in maps_dict.values():
            for x in m_items:
                if x.get("id") == item_id:
                    x["since_iso"] = iso
                    x["time_synced"] = True
        for x in (latest_data.get("extra") or []):
            if x.get("id") == item_id:
                x["since_iso"] = iso
                x["time_synced"] = True
    except Exception:
        pass


def _resolve_orion_exact_event_time(iid, row):
    """Fallback for non-Juniper devices (Cisco Catalyst, MikroTik, etc.):
    Queries Orion.Events for the latest Down event (EventType IN (10, 12)) or uses I.LastChange (UTC -> Local PKT)."""
    try:
        ev_rows = swis_query(f"""
            SELECT TOP 1 E.EventTime
            FROM Orion.Events E
            WHERE E.NetObjectType = 'I' AND E.NetObjectID = {int(iid)} AND E.EventType IN (10, 12)
            ORDER BY E.EventTime DESC
        """)
        if ev_rows and ev_rows[0].get("EventTime"):
            dt = utc_to_local(parse_orion_date(ev_rows[0]["EventTime"]))
            if dt:
                return dt, f"Orion Down Event ({dt.strftime('%Y-%m-%d %H:%M:%S')})"
    except Exception:
        pass

    lc = (row or {}).get("LastChange")
    if lc:
        dt = utc_to_local(parse_orion_date(lc))
        if dt:
            return dt, f"Orion LastChange ({dt.strftime('%Y-%m-%d %H:%M:%S')})"
    return None, None


def sync_interface_times(item_ids):
    """Fetch exact 'Last flapped' down time from Juniper POP switch(es) (including em0/fxp0/me0 WAPDA ports),
    and automatically fall back to exact Orion Down Event / LastChange timestamps for Cisco & MikroTik devices."""
    if not isinstance(item_ids, list):
        return {"ok": False, "error": "invalid ids list"}

    clean_ids = []
    seen = set()
    for raw_id in item_ids:
        if isinstance(raw_id, str) and raw_id.startswith("I:") and raw_id[2:].isdigit():
            if raw_id not in seen:
                seen.add(raw_id)
                clean_ids.append(raw_id)

    if not clean_ids:
        return {"ok": False, "error": "No valid interface (port) selected"}

    sw_user, sw_pass = _read_switch_credentials()
    if not sw_user or not sw_pass or "yahan_apna" in sw_pass:
        return {"ok": False, "error": "Username or password missing in switch_credentials.txt"}

    iids_int = [int(x[2:]) for x in clean_ids]
    ids_sql = ",".join(str(i) for i in iids_int)
    try:
        rows = swis_query(f"""
            SELECT I.InterfaceID, I.Name, I.Caption, I.InterfaceAlias, I.LastChange,
                   I.Node.IPAddress AS NodeIP, I.Node.Caption AS NodeName,
                   I.Node.Vendor AS NodeVendor, I.Node.MachineType AS NodeMachineType
            FROM Orion.NPM.Interfaces I
            WHERE I.InterfaceID IN ({ids_sql})
        """)
    except Exception as e:
        return {"ok": False, "error": f"Orion SWIS error: {str(e)[:120]}"}

    by_iid = {r["InterfaceID"]: r for r in (rows or [])}
    results = {}
    switch_groups = {}  # node_ip -> [(item_id, iid, if_name, node_name, row)]
    synced_count = 0

    for item_id in clean_ids:
        iid = int(item_id[2:])
        row = by_iid.get(iid)
        if not row:
            results[item_id] = {"ok": False, "error": "Interface not found in Orion"}
            continue
        node_ip = (row.get("NodeIP") or "").strip()
        node_name = (row.get("NodeName") or node_ip or "").strip()
        vendor_str = ((row.get("NodeVendor") or "") + " " + (row.get("NodeMachineType") or "")).lower()
        raw_port_name = (row.get("Name") or row.get("Caption") or item_id).strip()

        if_name = None
        for field in (row.get("Name"), row.get("Caption"), row.get("InterfaceAlias")):
            if field:
                m = _IFACE_SYNC_RE.search(field)
                if m:
                    if_name = m.group(1).lower()
                    break

        is_juniper = ("juniper" in vendor_str) or (if_name is not None and "cisco" not in vendor_str and "mikrotik" not in vendor_str)

        if not is_juniper or not if_name or not node_ip:
            # Non-Juniper device (Cisco Catalyst GigabitEthernet1/3, MikroTik ether1/ether3/ether7, or no Juniper port):
            # Sync exact timestamp from Orion Down Event / LastChange
            fb_dt, fb_src = _resolve_orion_exact_event_time(iid, row)
            if fb_dt is not None:
                _apply_synced_time_in_memory(item_id, fb_dt)
                synced_count += 1
                results[item_id] = {
                    "ok": True,
                    "port": raw_port_name,
                    "pop": node_name,
                    "since_iso": fb_dt.isoformat(),
                    "raw_flap": fb_src,
                }
            else:
                results[item_id] = {"ok": False, "error": f"Non-Juniper port ({raw_port_name}): No event timestamp available"}
            continue

        switch_groups.setdefault(node_ip, []).append((item_id, iid, if_name, node_name, row))

    from jnpr.junos import Device

    # Connect to each Juniper POP switch at most once sequentially
    for node_ip, group in switch_groups.items():
        with _switch_locks_guard:
            lock = _switch_locks.setdefault(node_ip, threading.Lock())
        with lock:
            dev = None
            try:
                dev = Device(host=node_ip, user=sw_user, password=sw_pass, timeout=10)
                dev.open()
                dev.timeout = 25
            except Exception as e:
                err_msg = f"Switch ({node_ip}) connection failed: {str(e)[:100]}"
                for item_id, iid, if_name, node_name, row in group:
                    fb_dt, fb_src = _resolve_orion_exact_event_time(iid, row)
                    if fb_dt is not None:
                        _apply_synced_time_in_memory(item_id, fb_dt)
                        synced_count += 1
                        results[item_id] = {
                            "ok": True,
                            "port": if_name,
                            "pop": node_name,
                            "since_iso": fb_dt.isoformat(),
                            "raw_flap": fb_src,
                        }
                    else:
                        results[item_id] = {"ok": False, "error": err_msg}
                continue

            try:
                for item_id, iid, if_name, node_name, row in group:
                    try:
                        info_xml = dev.rpc.get_interface_information(interface_name=if_name)
                        flapped_el = info_xml.find(".//interface-flapped") if info_xml is not None else None
                        if flapped_el is None:
                            fb_dt, fb_src = _resolve_orion_exact_event_time(iid, row)
                            if fb_dt is not None:
                                _apply_synced_time_in_memory(item_id, fb_dt)
                                synced_count += 1
                                results[item_id] = {
                                    "ok": True,
                                    "port": if_name,
                                    "pop": node_name,
                                    "since_iso": fb_dt.isoformat(),
                                    "raw_flap": fb_src,
                                }
                            else:
                                results[item_id] = {"ok": False, "error": f"Flap timestamp not found on switch for {if_name}"}
                            continue

                        raw_text = (flapped_el.text or "").strip()
                        sec_attr = (flapped_el.get("seconds") or "").strip()
                        flap_dt = None
                        if sec_attr.isdigit() and int(sec_attr) > 0:
                            flap_dt = (datetime.now() - timedelta(seconds=int(sec_attr))).replace(microsecond=0)
                        else:
                            m_dt = _FLAP_DT_RE.search(raw_text)
                            if m_dt:
                                flap_dt = datetime.strptime(m_dt.group(1), "%Y-%m-%d %H:%M:%S")

                        if flap_dt is None:
                            results[item_id] = {"ok": False, "error": f"{if_name}: Last flapped '{raw_text or 'Never'}'"}
                            continue

                        _apply_synced_time_in_memory(item_id, flap_dt)
                        synced_count += 1
                        results[item_id] = {
                            "ok": True,
                            "port": if_name,
                            "pop": node_name,
                            "since_iso": flap_dt.isoformat(),
                            "raw_flap": raw_text,
                        }
                    except Exception as ie:
                        results[item_id] = {"ok": False, "error": f"{if_name} query error: {str(ie)[:90]}"}
            finally:
                try:
                    dev.close()
                except Exception:
                    pass

    if synced_count > 0:
        save_state()
        _invalidate_explorer_cache()

    return {
        "ok": True,
        "synced_count": synced_count,
        "switches_queried": len(switch_groups),
        "results": results,
    }


# ---------- POPs & Ports Explorer (Step 1: All POPs + Orion Ports Inventory) ----------

_KNOWN_SWITCH_IPS = [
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
_KNOWN_SWITCH_IPS = list(dict.fromkeys(_KNOWN_SWITCH_IPS))

_OID_MODEL_MAP = {
    "1.3.6.1.4.1.2636.1.1.1.2.162": ("ACX710", "fiber", "Fiber · ACX710"),
    "1.3.6.1.4.1.2636.1.1.1.4.132.1": ("EX2300", "wireless", "Wireless · EX2300"),
    "1.3.6.1.4.1.2636.1.1.1.4.132.2": ("EX2300", "wireless", "Wireless · EX2300"),
    "1.3.6.1.4.1.2636.1.1.1.2.76": ("EX3300", "wireless", "Wireless · EX3300"),
    "1.3.6.1.4.1.2636.1.1.1.4.578.1": ("ACX7024", "core", "Core · ACX7024"),
    "1.3.6.1.4.1.2636.1.1.1.4.82.22": ("QFX5120", "core", "Core · QFX5120"),
    "1.3.6.1.4.1.2636.1.1.1.2.144": ("MX204", "core", "Core · MX204"),
}

_EXPLORER_CACHE_TTL = 15
_explorer_cache_lock = threading.Lock()
_explorer_cache_ts = 0.0
_explorer_cache_data = None


def _invalidate_explorer_cache():
    global _explorer_cache_ts
    with _explorer_cache_lock:
        _explorer_cache_ts = 0.0


def _classify_pop_node(caption, oid, vendor, machine_type):
    oid = (oid or "").strip()
    if oid in _OID_MODEL_MAP:
        return _OID_MODEL_MAP[oid]
    cap_up = (caption or "").upper()
    ven_up = (vendor or "").upper()
    mt_up = (machine_type or "").upper()
    if "EX3300" in mt_up:
        return ("EX3300", "wireless", "Wireless · EX3300")
    if "EX2300" in mt_up or cap_up.endswith("-W1") or cap_up.endswith("-W2"):
        return ("EX2300", "wireless", "Wireless · EX2300")
    if cap_up.endswith("-M1") or cap_up.endswith("-M2"):
        return ("ACX710", "fiber", "Fiber · ACX710")
    if "CISCO" in ven_up:
        return ("Cisco 4948E", "other", "Cisco · 4948E")
    if "MIKRO" in ven_up:
        return ("MikroTik", "other", "MikroTik")
    if "JUNIPER" in ven_up:
        return ("Juniper", "core", "Juniper")
    return ("Switch", "other", "Switch")


def _port_sort_key(port_dict):
    p = port_dict.get("port") or port_dict.get("name") or ""
    nums = [int(x) for x in re.findall(r"\d+", p)]
    prefix = re.sub(r"[\d/\-.:]+", "", p.lower())
    return (0 if not port_dict.get("is_up", True) else 1, prefix, nums, p.lower())


def get_pops_explorer_data(force=False):
    """Returns all POP switches (Orion + known switch IPs) and their monitored Orion ports."""
    global _explorer_cache_ts, _explorer_cache_data
    now_ts = time.time()
    with _explorer_cache_lock:
        if not force and _explorer_cache_data is not None and (now_ts - _explorer_cache_ts) < _EXPLORER_CACHE_TTL:
            return _explorer_cache_data

    ips_quoted = ",".join(f"'{ip}'" for ip in _KNOWN_SWITCH_IPS)
    try:
        node_rows = swis_query(f"""
            SELECT NodeID, Caption, IPAddress, Status, Vendor, MachineType, SysObjectID
            FROM Orion.Nodes
            WHERE Vendor LIKE '%Juniper%' OR Vendor LIKE '%Cisco%' OR Vendor LIKE '%Mikro%'
               OR IPAddress IN ({ips_quoted})
            ORDER BY Caption
        """)
    except Exception as e:
        return {"ok": False, "error": f"Orion SWIS error: {str(e)[:120]}"}

    node_rows = node_rows or []
    node_ids = [r["NodeID"] for r in node_rows if r.get("NodeID") is not None]

    iface_rows = []
    if node_ids:
        nids_sql = ",".join(str(n) for n in node_ids)
        try:
            iface_rows = swis_query(f"""
                SELECT I.InterfaceID, I.NodeID, I.Name, I.Caption, I.InterfaceAlias,
                       I.OperStatus, I.AdminStatus, I.LastChange
                FROM Orion.NPM.Interfaces I
                WHERE I.NodeID IN ({nids_sql})
            """) or []
        except Exception as e:
            return {"ok": False, "error": f"Orion Interfaces query error: {str(e)[:120]}"}

    # Build lookup of active DOWN since_iso from latest_data so Explorer matches Dashboard 100%
    live_down_since = {}
    try:
        for m_list in (latest_data.get("maps") or {}).values():
            for it in m_list:
                if it.get("id") and it.get("since_iso"):
                    live_down_since[it["id"]] = it["since_iso"]
        for it in (latest_data.get("extra") or []):
            if it.get("id") and it.get("since_iso"):
                live_down_since[it["id"]] = it["since_iso"]
    except Exception:
        pass

    with notes_lock:
        notes_snap = dict(incident_notes)
    with sync_time_lock:
        synced_snap = dict(synced_down_times)

    ports_by_node = {}
    for row in iface_rows:
        iid = row.get("InterfaceID")
        nid = row.get("NodeID")
        if iid is None or nid is None:
            continue
        item_id = f"I:{iid}"
        oper = row.get("OperStatus")
        is_up = (oper == 1)

        raw_name = (row.get("Name") or "").strip()
        caption = (row.get("Caption") or "").strip()
        alias = (row.get("InterfaceAlias") or "").strip()
        short_port = raw_name
        if not short_port:
            m = _IFACE_SYNC_RE.search(caption) or _IFACE_SYNC_RE.search(alias)
            short_port = m.group(1) if m else f"I:{iid}"

        display_name = alias or caption or raw_name or f"Interface {iid}"
        display_name = format_core1_wapda_item_name(iid, display_name)
        since_iso = None
        is_synced = False
        if not is_up:
            if item_id in synced_snap:
                since_iso = synced_snap[item_id].isoformat()
                is_synced = True
            elif item_id in live_down_since:
                since_iso = live_down_since[item_id]
            else:
                dt = utc_to_local(parse_orion_date(row.get("LastChange")))
                since_iso = (dt or datetime.now()).isoformat()

        n_entry = notes_snap.get(item_id) or {}
        ports_by_node.setdefault(nid, []).append({
            "id": item_id,
            "port": short_port,
            "name": display_name,
            "caption": caption,
            "alias": alias,
            "is_up": is_up,
            "oper_status": oper,
            "since_iso": since_iso,
            "time_synced": is_synced,
            "status": n_entry.get("status", ""),
            "note": n_entry.get("note", ""),
            "note_at": n_entry.get("updated_at", ""),
            "link": f"{SERVER}/Orion/NetPerfMon/NodeDetails.aspx?NetObject={item_id}",
        })

    pops = []
    seen_ips = set()
    for n in node_rows:
        nid = n.get("NodeID")
        ip = (n.get("IPAddress") or "").strip()
        caption = (n.get("Caption") or ip or f"Node {nid}").strip()
        if ip:
            seen_ips.add(ip)
        model, category, cat_label = _classify_pop_node(
            caption, n.get("SysObjectID"), n.get("Vendor"), n.get("MachineType")
        )
        p_list = ports_by_node.get(nid, [])
        for p in p_list:
            p["pop"] = caption
        p_list.sort(key=_port_sort_key)
        up_cnt = sum(1 for p in p_list if p["is_up"])
        down_cnt = len(p_list) - up_cnt
        pops.append({
            "pop_key": f"N:{nid}",
            "node_id": nid,
            "name": caption,
            "ip": ip,
            "node_up": n.get("Status") == 1,
            "vendor": n.get("Vendor") or "",
            "model": model,
            "category": category,
            "cat_label": cat_label,
            "in_orion": True,
            "total_ports": len(p_list),
            "up_ports": up_cnt,
            "down_ports": down_cnt,
            "ports": p_list,
        })

    # Add switch IPs from _KNOWN_SWITCH_IPS that are not monitored in Orion
    for ip in _KNOWN_SWITCH_IPS:
        if ip not in seen_ips:
            pops.append({
                "pop_key": f"IP:{ip}",
                "node_id": None,
                "name": ip,
                "ip": ip,
                "node_up": True,
                "vendor": "Juniper",
                "model": "Juniper (IP Only)",
                "category": "ip_only",
                "cat_label": "IP Only · Not in Orion",
                "in_orion": False,
                "total_ports": 0,
                "up_ports": 0,
                "down_ports": 0,
                "ports": [],
            })

    pops.sort(key=lambda x: (not x["in_orion"], x["name"].upper()))

    result = {
        "ok": True,
        "fetched_at": datetime.now().strftime("%H:%M:%S"),
        "total_pops": len(pops),
        "pops": pops,
    }
    with _explorer_cache_lock:
        _explorer_cache_data = result
        _explorer_cache_ts = time.time()
    return result


# ---------- POPs & Ports Explorer (Step 2: Live Per-POP Switch Scan) ----------

_POP_SCAN_CACHE_TTL = 60
_pop_scan_cache = {}  # ip -> (ts, result_dict)
_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def scan_pop_switch(ip, force=False):
    """Connects to a single POP switch via NETCONF, fetches all physical interfaces + optics + flap times."""
    ip = (ip or "").strip()
    if not _IPV4_RE.match(ip):
        return {"ok": False, "error": "Invalid switch IP address"}

    now_ts = time.time()
    cached = _pop_scan_cache.get(ip)
    if cached and not force and (now_ts - cached[0]) < _POP_SCAN_CACHE_TTL:
        return cached[1]

    sw_user, sw_pass = _read_switch_credentials()
    if not sw_user or not sw_pass or "yahan_apna" in sw_pass:
        return {"ok": False, "error": "Username or password missing in switch_credentials.txt"}

    with _switch_locks_guard:
        lock = _switch_locks.setdefault(ip, threading.Lock())

    hostname = ""
    raw_model = ""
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
        return {"ok": False, "error": f"Switch ({ip}) connect fail: {str(e)[:120]}"}

    checked_at = datetime.now().strftime("%H:%M:%S")
    now_dt = datetime.now()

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
            # Skip copper/empty slots where both tx and rx are N/A
            if tx == "N/A" and rx == "N/A":
                continue
            optics_map[p_name] = {
                "tx": tx,
                "rx": rx,
                "threshold": thr,
                "sig_status": _determine_sig_status(rx, thr),
            }

    scan_ports = []
    flap_by_port = {}
    if info_xml is not None:
        for phy in info_xml.findall(".//physical-interface"):
            p_name = (phy.findtext("name") or "").strip()
            if not p_name or not _IFACE_SYNC_RE.fullmatch(p_name):
                continue
            p_key = p_name.lower()
            admin_st = (phy.findtext("admin-status") or "").strip().lower()
            oper_st = (phy.findtext("oper-status") or "").strip().lower()
            is_up = (oper_st == "up")
            desc = (phy.findtext("description") or "").strip()
            if not desc:
                for logi in phy.findall(".//logical-interface"):
                    ldesc = (logi.findtext("description") or "").strip()
                    if ldesc:
                        desc = ldesc
                        break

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

            if flap_dt is not None:
                flap_by_port[p_key] = (flap_dt, raw_flap)

            opt = optics_map.get(p_key)
            has_optics = opt is not None
            sig_status = opt["sig_status"] if has_optics else ""
            # Show any port that has a description, is UP, has an SFP installed (even if DOWN/undocumented), or has flapped
            is_configured = bool(desc) or is_up or has_optics or (flap_dt is not None)

            scan_ports.append({
                "port": p_key,
                "description": desc,
                "admin_status": admin_st,
                "oper_status": oper_st,
                "is_up": is_up,
                "is_configured": is_configured,
                "flap_iso": flap_dt.isoformat() if flap_dt else None,
                "raw_flap": raw_flap,
                "has_optics": has_optics,
                "tx": opt["tx"] if has_optics else "N/A",
                "rx": opt["rx"] if has_optics else "N/A",
                "threshold": opt["threshold"] if has_optics else "N/A",
                "sig_status": sig_status,
            })

    def _scan_sort_key(sp):
        tier = 2 if not sp["is_configured"] else (0 if not sp["is_up"] else 1)
        p = sp["port"]
        nums = [int(x) for x in re.findall(r"\d+", p)]
        prefix = re.sub(r"[\d/\-.:]+", "", p)
        return (tier, prefix, nums, p)

    scan_ports.sort(key=_scan_sort_key)

    # Sync with Orion interfaces on this switch IP (signals + exact DOWN flap times)
    orion_signals = {}
    synced_orion_times = {}
    try:
        o_rows = swis_query(f"""
            SELECT I.InterfaceID, I.Name, I.Caption, I.InterfaceAlias, I.OperStatus
            FROM Orion.NPM.Interfaces I
            WHERE I.Node.IPAddress = '{ip}'
        """) or []
        for r in o_rows:
            iid = r.get("InterfaceID")
            if iid is None:
                continue
            item_id = f"I:{iid}"
            p_match = None
            for fld in (r.get("Name"), r.get("Caption"), r.get("InterfaceAlias")):
                if fld:
                    m = _IFACE_SYNC_RE.search(fld)
                    if m:
                        p_match = m.group(1).lower()
                        break
            if not p_match:
                continue
            if p_match in optics_map:
                opt = optics_map[p_match]
                sig_res = {
                    "ok": True,
                    "port": p_match,
                    "tx": opt["tx"],
                    "rx": opt["rx"],
                    "threshold": opt["threshold"],
                    "sig_status": opt["sig_status"],
                    "checked_at": checked_at,
                }
                _signal_cache[int(iid)] = (time.time(), sig_res)
                orion_signals[item_id] = sig_res
            if r.get("OperStatus") != 1 and p_match in flap_by_port:
                f_dt, f_raw = flap_by_port[p_match]
                _apply_synced_time_in_memory(item_id, f_dt)
                synced_orion_times[item_id] = {
                    "ok": True,
                    "port": p_match,
                    "since_iso": f_dt.isoformat(),
                    "raw_flap": f_raw,
                }
        if synced_orion_times:
            save_state()
            _invalidate_explorer_cache()
    except Exception:
        pass

    model_name, cat_code, cat_lbl = _classify_pop_node(hostname or ip, "", "Juniper", raw_model)
    res = {
        "ok": True,
        "ip": ip,
        "hostname": hostname or ip,
        "model": raw_model or model_name,
        "category": cat_code,
        "cat_label": cat_lbl,
        "scanned_at": checked_at,
        "total_ports": len(scan_ports),
        "optics_ports": sum(1 for p in scan_ports if p["has_optics"]),
        "weak_ports": sum(1 for p in scan_ports if p["sig_status"] in ("Weak Signal", "Port is Down")),
        "ports": scan_ports,
        "orion_signals": orion_signals,
        "synced_orion_times": synced_orion_times,
    }
    _pop_scan_cache[ip] = (time.time(), res)
    return res


_POP_HW_CACHE_TTL = 120
_pop_hw_cache = {}  # ip -> (ts, result_dict)
_PORT_SLOT_RE = re.compile(r"^(?:xe|ge|fe|et|so)-(\d+)/(\d+)/(\d+)(?::\d+)?$", re.I)


def get_pop_hw_sfp_details(ip, force=False):
    """Connects to a POP switch via NETCONF and runs:
    - get_chassis_inventory()  (show chassis hardware)
    - get_pic_detail()         (show chassis pic fpc-slot X pic-slot Y)
    - get_interface_information() (to pair every port with its UP/DOWN status & description)
    """
    ip = (ip or "").strip()
    if not _IPV4_RE.fullmatch(ip):
        return {"ok": False, "error": "Invalid switch IP address"}

    now = time.time()
    cached = _pop_hw_cache.get(ip)
    if cached and not force and (now - cached[0]) < _POP_HW_CACHE_TTL:
        return cached[1]

    sw_user, sw_pass = _read_switch_credentials()
    if not sw_user or not sw_pass or "yahan_apna" in sw_pass:
        return {"ok": False, "error": "Please configure username and password in switch_credentials.txt"}

    with _switch_locks_guard:
        lock = _switch_locks.setdefault(ip, threading.Lock())

    sw_xml = None
    inv_xml = None
    info_xml = None
    pic_xmls = []  # list of (fpc_int, pic_int, pic_desc, xml_el)

    try:
        from jnpr.junos import Device
        with lock:
            dev = Device(host=ip, user=sw_user, password=sw_pass, timeout=10)
            dev.open()
            try:
                dev.timeout = 40
                try:
                    sw_xml = dev.rpc.get_software_information()
                except Exception:
                    sw_xml = None
                try:
                    inv_xml = dev.rpc.get_chassis_inventory()
                except Exception:
                    inv_xml = None
                try:
                    info_xml = dev.rpc.get_interface_information()
                except Exception:
                    info_xml = None

                # Discover all (fpc, pic) slots from chassis inventory + interface names
                slot_pairs = {}  # (fpc, pic) -> pic_desc
                if inv_xml is not None:
                    for mod in inv_xml.findall(".//chassis-module"):
                        mname = (mod.findtext("name") or "").strip()
                        m_fpc = re.match(r"^FPC\s+(\d+)$", mname, re.I)
                        if not m_fpc:
                            continue
                        fpc_idx = int(m_fpc.group(1))
                        for sub in mod.findall("chassis-sub-module"):
                            sname = (sub.findtext("name") or "").strip()
                            m_pic = re.match(r"^PIC\s+(\d+)$", sname, re.I)
                            if m_pic:
                                pic_idx = int(m_pic.group(1))
                                slot_pairs[(fpc_idx, pic_idx)] = (sub.findtext("description") or "").strip()

                if info_xml is not None:
                    for phy in info_xml.findall(".//physical-interface"):
                        pname = (phy.findtext("name") or "").strip()
                        m_s = _PORT_SLOT_RE.match(pname)
                        if m_s:
                            pair = (int(m_s.group(1)), int(m_s.group(2)))
                            slot_pairs.setdefault(pair, "")

                if not slot_pairs:
                    slot_pairs[(0, 0)] = ""
                    slot_pairs[(0, 1)] = ""

                for (fpc_i, pic_i), pic_desc in sorted(slot_pairs.items()):
                    try:
                        pxml = dev.rpc.get_pic_detail(fpc_slot=str(fpc_i), pic_slot=str(pic_i))
                        if pxml is not None:
                            pic_xmls.append((fpc_i, pic_i, pic_desc, pxml))
                    except Exception:
                        pass
            finally:
                try:
                    dev.close()
                except Exception:
                    pass
    except Exception as e:
        return {"ok": False, "error": f"Switch ({ip}) connect fail: {str(e)[:120]}"}

    hostname = ""
    raw_model = ""
    if sw_xml is not None:
        hostname = (sw_xml.findtext(".//host-name") or "").strip()
        raw_model = (sw_xml.findtext(".//product-model") or sw_xml.findtext(".//product-name") or "").strip()

    chassis_serial = ""
    hw_items = []
    xcvr_map = {}  # (fpc_int, pic_int, port_int) -> dict

    if inv_xml is not None:
        ch = inv_xml.find(".//chassis")
        if ch is not None:
            ch_name = (ch.findtext("name") or "Chassis").strip()
            ch_desc = (ch.findtext("description") or raw_model or "").strip()
            chassis_serial = (ch.findtext("serial-number") or "").strip()
            if not raw_model and ch_desc:
                raw_model = ch_desc
            hw_items.append({
                "level": 0,
                "name": ch_name,
                "description": ch_desc,
                "part_number": (ch.findtext("part-number") or "").strip(),
                "serial_number": chassis_serial,
                "version": (ch.findtext("version") or "").strip(),
            })
            for mod in ch.findall("chassis-module"):
                m_name = (mod.findtext("name") or "").strip()
                m_desc = (mod.findtext("description") or "").strip()
                hw_items.append({
                    "level": 1,
                    "name": m_name,
                    "description": m_desc,
                    "part_number": (mod.findtext("part-number") or mod.findtext("model-number") or "").strip(),
                    "serial_number": (mod.findtext("serial-number") or "").strip(),
                    "version": (mod.findtext("version") or "").strip(),
                })
                m_fpc = re.match(r"^FPC\s+(\d+)$", m_name, re.I)
                fpc_idx = int(m_fpc.group(1)) if m_fpc else None

                for sub in mod.findall("chassis-sub-module"):
                    s_name = (sub.findtext("name") or "").strip()
                    s_desc = (sub.findtext("description") or "").strip()
                    hw_items.append({
                        "level": 2,
                        "name": s_name,
                        "description": s_desc,
                        "part_number": (sub.findtext("part-number") or sub.findtext("model-number") or "").strip(),
                        "serial_number": (sub.findtext("serial-number") or "").strip(),
                        "version": (sub.findtext("version") or "").strip(),
                    })
                    m_pic = re.match(r"^PIC\s+(\d+)$", s_name, re.I)
                    pic_idx = int(m_pic.group(1)) if m_pic else None

                    for ssub in sub.findall("chassis-sub-sub-module"):
                        ss_name = (ssub.findtext("name") or "").strip()
                        ss_desc = (ssub.findtext("description") or "").strip()
                        ss_part = (ssub.findtext("part-number") or ssub.findtext("model-number") or "").strip()
                        ss_ser = (ssub.findtext("serial-number") or "").strip()
                        ss_ver = (ssub.findtext("version") or "").strip()
                        hw_items.append({
                            "level": 3,
                            "name": ss_name,
                            "description": ss_desc,
                            "part_number": ss_part,
                            "serial_number": ss_ser,
                            "version": ss_ver,
                        })
                        m_xcvr = re.match(r"^Xcvr\s+(\d+)$", ss_name, re.I)
                        if fpc_idx is not None and pic_idx is not None and m_xcvr:
                            p_idx = int(m_xcvr.group(1))
                            xcvr_map[(fpc_idx, pic_idx, p_idx)] = {
                                "description": ss_desc,
                                "part_no": ss_part,
                                "serial": ss_ser,
                                "version": ss_ver,
                            }

    # Map interfaces by (fpc, pic, port) and by port name
    iface_by_slot = {}  # (fpc, pic, port) -> info dict
    ifaces_ordered = []
    if info_xml is not None:
        for phy in info_xml.findall(".//physical-interface"):
            p_name = (phy.findtext("name") or "").strip()
            if not p_name or not _IFACE_SYNC_RE.fullmatch(p_name):
                continue
            p_key = p_name.lower()
            admin_st = (phy.findtext("admin-status") or "").strip().lower()
            oper_st = (phy.findtext("oper-status") or "").strip().lower()
            is_up = (oper_st == "up")
            desc = (phy.findtext("description") or "").strip()
            if not desc:
                for logi in phy.findall(".//logical-interface"):
                    ldesc = (logi.findtext("description") or "").strip()
                    if ldesc:
                        desc = ldesc
                        break
            m_s = _PORT_SLOT_RE.match(p_key)
            fpc_i = int(m_s.group(1)) if m_s else 0
            pic_i = int(m_s.group(2)) if m_s else 0
            port_i = int(m_s.group(3)) if m_s else -1
            entry = {
                "port": p_key,
                "fpc": fpc_i,
                "pic": pic_i,
                "port_num": port_i,
                "admin_status": admin_st,
                "oper_status": oper_st,
                "is_up": is_up,
                "description": desc,
            }
            ifaces_ordered.append(entry)
            if port_i >= 0:
                # Prefer xe-/et- over ge- if multiple interfaces share a slot or keep active one
                prev = iface_by_slot.get((fpc_i, pic_i, port_i))
                if not prev or is_up or desc:
                    iface_by_slot[(fpc_i, pic_i, port_i)] = entry

    # Parse get_pic_detail (show chassis pic fpc-slot X pic-slot Y)
    pic_ports_map = {}  # (fpc, pic, port_num) -> dict
    pic_type_map = {}   # (fpc, pic) -> pic_type_str
    for fpc_i, pic_i, pic_desc, pxml in pic_xmls:
        ptype = (pxml.findtext(".//pic-detail/pic-type") or pic_desc or "").strip()
        if ptype:
            pic_type_map[(fpc_i, pic_i)] = ptype
        for pt in pxml.findall(".//port-information/port"):
            pnum_s = (pt.findtext("port-number") or "").strip()
            if not pnum_s.isdigit():
                continue
            pnum = int(pnum_s)
            cable = (pt.findtext("cable-type") or "").strip()
            fmode = (pt.findtext("fiber-mode") or "").strip()
            wave = (pt.findtext("wavelength") or "").strip()
            vname = (pt.findtext("sfp-vendor-name") or "").strip()
            vpno = (pt.findtext("sfp-vendor-pno") or "").strip()
            vsno = (pt.findtext("sfp-vendor-sno") or "").strip()
            pic_ports_map[(fpc_i, pic_i, pnum)] = {
                "cable_type": cable,
                "fiber_mode": fmode,
                "wavelength": wave,
                "vendor": vname,
                "part_no": vpno,
                "serial": vsno,
            }

    # Combine all (fpc, pic, port_num) from pic_ports_map, xcvr_map, and iface_by_slot
    all_slot_keys = sorted(set(pic_ports_map.keys()) | set(xcvr_map.keys()) | set(iface_by_slot.keys()))
    sfp_ports = []
    seen_port_names = set()

    for (fpc_i, pic_i, pnum) in all_slot_keys:
        if_entry = iface_by_slot.get((fpc_i, pic_i, pnum))
        pic_entry = pic_ports_map.get((fpc_i, pic_i, pnum)) or {}
        xcvr_entry = xcvr_map.get((fpc_i, pic_i, pnum)) or {}

        cable = pic_entry.get("cable_type") or xcvr_entry.get("description") or ""
        vendor = pic_entry.get("vendor") or ""
        part_no = pic_entry.get("part_no") or xcvr_entry.get("part_no") or ""
        serial = pic_entry.get("serial") or xcvr_entry.get("serial") or ""
        fmode = pic_entry.get("fiber_mode") or ""
        wave = pic_entry.get("wavelength") or ""

        if if_entry:
            port_name = if_entry["port"]
            oper_st = if_entry["oper_status"]
            is_up = if_entry["is_up"]
            desc = if_entry["description"]
        else:
            # Infer prefix from cable/xcvr type if interface not in get_interface_information
            cu = cable.upper()
            prefix = "xe" if ("10G" in cu or "SFP+" in cu) else ("et" if ("40G" in cu or "100G" in cu or "QSFP" in cu) else "ge")
            port_name = f"{prefix}-{fpc_i}/{pic_i}/{pnum}"
            oper_st = ""
            is_up = False
            desc = ""

        has_sfp = bool(
            (cable and "EMPTY" not in cable.upper() and "ABSENT" not in cable.upper())
            or part_no
            or serial
            or vendor
        )
        seen_port_names.add(port_name)
        sfp_ports.append({
            "fpc": fpc_i,
            "pic": pic_i,
            "port_num": pnum,
            "pic_type": pic_type_map.get((fpc_i, pic_i), ""),
            "port": port_name,
            "oper_status": oper_st,
            "is_up": is_up,
            "description": desc,
            "has_sfp": has_sfp,
            "cable_type": cable,
            "fiber_mode": fmode,
            "wavelength": wave,
            "vendor": vendor,
            "part_no": part_no,
            "serial": serial,
        })

    # Include any active aggregate (aeX) or non-slot ports that are configured
    for if_entry in ifaces_ordered:
        if if_entry["port"] in seen_port_names:
            continue
        if if_entry["is_up"] or if_entry["description"]:
            sfp_ports.append({
                "fpc": if_entry["fpc"],
                "pic": if_entry["pic"],
                "port_num": if_entry["port_num"],
                "pic_type": "",
                "port": if_entry["port"],
                "oper_status": if_entry["oper_status"],
                "is_up": if_entry["is_up"],
                "description": if_entry["description"],
                "has_sfp": False,
                "cable_type": "",
                "fiber_mode": "",
                "wavelength": "",
                "vendor": "",
                "part_no": "",
                "serial": "",
            })

    res = {
        "ok": True,
        "ip": ip,
        "hostname": hostname or ip,
        "model": raw_model,
        "serial": chassis_serial,
        "fetched_at": datetime.now().strftime("%H:%M:%S"),
        "sfp_ports": sfp_ports,
        "hw_items": hw_items,
    }
    _pop_hw_cache[ip] = (time.time(), res)
    return res
