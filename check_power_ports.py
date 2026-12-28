"""
Juniper Switch POWER Description & Port Checker
-----------------------------------------------
Har Juniper switch (ACX710, EX2300, EX3300, etc.) par NETCONF se connect karke
un tamam interfaces (em0, fxp0, me0, ge-*, xe-*, et-*, ae*, logical units)
ko check karta hai jinki description mein 'POWER' (case-insensitive) likha ho.

Output:
  - Terminal par clean table: Switch Name | Model | Port | Status | Description
  - Port-wise summary (em0 vs other ports vs not found)
  - Formatted Excel report: power_ports_report.xlsx
  - CSV backup: power_ports_report.csv

Usage:
  python check_power_ports.py
  python check_power_ports.py --keyword "power|wapda"
  python check_power_ports.py --workers 12
"""

import argparse
import concurrent.futures
import csv
import os
import re
import sys
import threading
import time
from collections import Counter
from datetime import datetime

try:
    import requests
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except ImportError:
    requests = None

try:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    HAS_OPENPYXL = True
except ImportError:
    HAS_OPENPYXL = False

try:
    from jnpr.junos import Device
except ImportError:
    print("ERROR: 'junos-eznc' package missing hai. Run: pip install junos-eznc")
    sys.exit(1)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ORION_CREDENTIALS_FILE = os.path.join(BASE_DIR, "orion_credentials.txt")
SWITCH_CREDENTIALS_FILE = os.path.join(BASE_DIR, "switch_credentials.txt")
SWIS_URL = "https://103.163.48.244:17778/SolarWinds/InformationService/v3/Json/Query"
EXCEL_OUT = os.path.join(BASE_DIR, "power_ports_report.xlsx")
CSV_OUT = os.path.join(BASE_DIR, "power_ports_report.csv")

_IPV4_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")

# Reuse same known switch list & safe exclusions as infra_ports.py / juniper_switch.py
_KNOWN_SWITCH_IPS = list(dict.fromkeys([
    "103.125.178.34", "10.254.100.2", "172.30.70.34", "103.12.196.10", "172.30.30.150",
    "10.252.100.18", "172.25.26.2", "149.40.227.161", "172.25.26.3", "10.253.100.5",
    "10.224.10.1", "10.252.100.6", "172.25.25.10", "10.252.100.7", "10.252.100.22",
    "10.15.13.2", "10.251.100.3", "10.252.100.4", "10.252.100.9", "10.253.100.1",
    "10.252.100.8", "10.223.20.2", "10.253.100.23", "10.100.135.14", "10.251.100.5",
    "10.229.10.1", "10.251.100.1", "10.253.100.4", "10.251.100.10", "10.251.100.7",
    "10.241.10.1", "10.252.100.1", "10.25.25.102", "103.125.177.10", "103.125.177.88",
    "103.163.49.255", "172.25.25.119", "10.250.100.1", "172.20.221.6", "10.252.100.3",
    "10.100.135.1", "10.252.100.10", "10.15.15.2", "10.253.100.2", "10.150.254.2",
    "10.251.100.33", "10.253.100.3", "10.246.30.2", "10.251.100.2", "10.251.100.12",
    "10.251.100.8", "10.230.10.5", "10.253.100.11", "10.253.100.6", "10.150.235.2",
    "10.252.100.14", "10.223.20.10", "10.251.100.30", "10.251.100.9", "10.31.100.2",
    "10.251.100.11", "172.30.24.69", "10.252.100.2", "10.252.100.16", "172.30.24.16",
    "172.20.20.122", "10.15.15.9", "10.253.100.7",
]))

# Excluded routers / QFX / auth-restricted IPs (same safety list as infra_ports.py)
_EXCLUDED_SWITCH_IPS = {
    "172.30.70.34",    # FSD-1504DG-QFX
    "149.40.227.159",  # FSD-1504DG-R1--re0
    "149.40.227.161",  # ISB-1501UP-R1
    "172.30.30.6",     # LHE-1501JH-R2
    "172.25.25.119",   # LHE-1501JH-RS1
    "103.125.177.89",  # LHE-1501JH-TUFA-TEL-BNG-R1
    "172.30.30.150",   # FSD-1504DG-W1 (auth restricted)
    "10.25.25.102",
    "103.12.196.10",
    "103.125.177.10",
    "103.125.177.88",
    "103.125.178.34",
    "103.163.49.255",
    "172.20.20.122",
    "172.30.24.16",
}
_EXCLUDED_NAME_RE = re.compile(
    r"(?:--re0|qfx|-r1\b|-r2\b|\bbng\b|-rs1\b|lhe-1501-r1|mlt-1520-qfx)",
    re.IGNORECASE,
)

_OID_MODEL_MAP = {
    "1.3.6.1.4.1.2636.1.1.1.2.162": "ACX710",
    "1.3.6.1.4.1.2636.1.1.1.4.132.1": "EX2300",
    "1.3.6.1.4.1.2636.1.1.1.4.132.2": "EX2300",
    "1.3.6.1.4.1.2636.1.1.1.2.76": "EX3300",
    "1.3.6.1.4.1.2636.1.1.1.4.578.1": "ACX7024",
    "1.3.6.1.4.1.2636.1.1.1.4.82.22": "QFX5120",
    "1.3.6.1.4.1.2636.1.1.1.2.144": "MX204",
}

_print_lock = threading.Lock()


def read_kv_credentials(path):
    creds = {}
    if not os.path.exists(path):
        return None, None
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                creds[k.strip().lower()] = v.strip()
    return creds.get("username"), creds.get("password")


def is_excluded(ip, name="", machine_type=""):
    ip = (ip or "").strip()
    if ip in _EXCLUDED_SWITCH_IPS:
        return True
    for txt in (name, machine_type):
        if txt and _EXCLUDED_NAME_RE.search(txt):
            return True
    return False


def guess_model(sys_oid="", machine_type=""):
    oid = (sys_oid or "").strip()
    if oid in _OID_MODEL_MAP:
        return _OID_MODEL_MAP[oid]
    mt = (machine_type or "").strip()
    if mt:
        for token in ("ACX710", "ACX-710", "EX2300", "EX-2300", "EX3300", "EX4300", "EX4600", "ACX7024", "ACX5448"):
            if token.lower() in mt.lower():
                return token.replace("-", "")
        return mt
    return "Juniper"


def collect_switches(orion_user, orion_pass):
    switches = {}  # ip -> meta dict

    if requests is not None and orion_user and orion_pass:
        try:
            sess = requests.Session()
            sess.verify = False
            sess.auth = (orion_user, orion_pass)
            ips_quoted = ",".join(f"'{ip}'" for ip in _KNOWN_SWITCH_IPS)
            query = f"""
                SELECT NodeID, Caption, IPAddress, Status, Vendor, MachineType, SysObjectID
                FROM Orion.Nodes
                WHERE Vendor LIKE '%Juniper%' OR IPAddress IN ({ips_quoted})
                ORDER BY Caption
            """
            r = sess.get(SWIS_URL, params={"query": query}, timeout=20)
            r.raise_for_status()
            rows = r.json().get("results", []) or []
            for row in rows:
                ip = (row.get("IPAddress") or "").strip()
                if not ip or not _IPV4_RE.fullmatch(ip):
                    continue
                vendor = (row.get("Vendor") or "").strip().lower()
                if ip not in _KNOWN_SWITCH_IPS and any(
                    v in vendor for v in ("cisco", "mikro", "windows", "linux", "vmware", "huawei")
                ):
                    continue
                name = (row.get("Caption") or ip).strip()
                mt = (row.get("MachineType") or "").strip()
                if is_excluded(ip, name, mt):
                    continue
                switches[ip] = {
                    "ip": ip,
                    "name": name,
                    "model": guess_model(row.get("SysObjectID"), mt),
                }
        except Exception as e:
            print(f"[WARN] Orion SWIS query failed ({e}); using built-in switch IP list.")

    for ip in _KNOWN_SWITCH_IPS:
        if is_excluded(ip):
            continue
        if ip not in switches:
            switches[ip] = {"ip": ip, "name": ip, "model": "Juniper"}

    return sorted(switches.values(), key=lambda s: s["name"].upper())


def _extract_matches(xml_el, desc_re):
    """Extracts matching (port, description, admin_status, oper_status, level) tuples
    from BOTH physical-interface (including em0, fxp0, me0, ge-*, xe-*, et-*, ae*)
    and logical-interface nodes."""
    matches = []
    seen = set()
    if xml_el is None:
        return matches

    for phy in xml_el.findall(".//physical-interface"):
        p_name = (phy.findtext("name") or "").strip()
        if not p_name:
            continue
        p_admin = (phy.findtext("admin-status") or "").strip().lower()
        p_oper = (phy.findtext("oper-status") or "").strip().lower()
        p_desc = (phy.findtext("description") or "").strip()

        if p_desc and desc_re.search(p_desc):
            key = (p_name.lower(), p_desc.lower())
            if key not in seen:
                seen.add(key)
                matches.append({
                    "port": p_name,
                    "description": p_desc,
                    "admin_status": p_admin or "-",
                    "oper_status": p_oper or "-",
                    "level": "physical",
                })

        for logi in phy.findall("./logical-interface"):
            l_name = (logi.findtext("name") or "").strip() or p_name
            l_admin = (logi.findtext("admin-status") or p_admin).strip().lower()
            l_oper = (logi.findtext("oper-status") or p_oper).strip().lower()
            l_desc = (logi.findtext("description") or "").strip()
            if l_desc and desc_re.search(l_desc):
                key = (l_name.lower(), l_desc.lower())
                if key not in seen:
                    seen.add(key)
                    matches.append({
                        "port": l_name,
                        "description": l_desc,
                        "admin_status": l_admin or "-",
                        "oper_status": l_oper or "-",
                        "level": "logical",
                    })

    return matches


def scan_switch(sw, sw_user, sw_pass, desc_re, idx, total):
    ip = sw["ip"]
    name = sw["name"]
    model = sw["model"]

    dev = None
    try:
        dev = Device(host=ip, user=sw_user, password=sw_pass, timeout=10)
        dev.open()
        dev.timeout = 25

        try:
            facts = dict(dev.facts or {})
            host_fact = (facts.get("hostname") or "").strip()
            model_fact = (facts.get("model") or "").strip()
            if name == ip and host_fact:
                name = host_fact
            if model_fact:
                model = model_fact
        except Exception:
            pass

        # Fast path: descriptions=True returns all physical + logical interfaces
        # that have descriptions (including em0, me0, fxp0, ge-*, xe-*, et-*, ae*).
        xml_desc = None
        try:
            xml_desc = dev.rpc.get_interface_information(descriptions=True)
        except Exception:
            xml_desc = None

        matches = _extract_matches(xml_desc, desc_re)

        # Fallback: full interface table in case descriptions=True isn't supported or missed anything
        if xml_desc is None:
            xml_full = dev.rpc.get_interface_information()
            matches = _extract_matches(xml_full, desc_re)

        with _print_lock:
            tag = f"{len(matches)} match(es)" if matches else "no match"
            print(f"[{idx:02d}/{total:02d}] OK   {name:22} ({ip:15}) [{model:10}] -> {tag}")

        return {
            "ok": True,
            "name": name,
            "ip": ip,
            "model": model,
            "matches": matches,
            "error": "",
        }
    except Exception as e:
        err = f"{type(e).__name__}: {str(e)[:110]}"
        with _print_lock:
            print(f"[{idx:02d}/{total:02d}] FAIL {name:22} ({ip:15}) [{model:10}] -> {err}")
        return {
            "ok": False,
            "name": name,
            "ip": ip,
            "model": model,
            "matches": [],
            "error": err,
        }
    finally:
        if dev is not None:
            try:
                dev.close()
            except Exception:
                pass


def export_csv(rows, path):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Switch Name", "IP Address", "Model", "Port", "Port Type", "Admin Status", "Oper Status", "Description"])
        for r in rows:
            w.writerow([
                r["name"], r["ip"], r["model"], r["port"],
                r["port_bucket"], r["admin_status"], r["oper_status"], r["description"],
            ])


def export_excel(matched_rows, not_found_switches, failed_switches, keyword, path):
    if not HAS_OPENPYXL:
        return False
    wb = openpyxl.Workbook()

    hdr_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    hdr_font = Font(color="FFFFFF", bold=True, size=10.5)
    em0_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    other_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    down_font = Font(color="DC2626", bold=True)
    up_font = Font(color="15803D", bold=True)

    # Sheet 1: POWER Ports List
    ws = wb.active
    ws.title = "POWER Ports"
    headers = ["Switch Name", "IP Address", "Model", "Port", "em0 / Other", "Admin", "Oper Status", "Description"]
    ws.append(headers)
    for col_i in range(1, len(headers) + 1):
        c = ws.cell(row=1, column=col_i)
        c.fill = hdr_fill
        c.font = hdr_font
        c.alignment = Alignment(horizontal="left", vertical="center")

    for r in matched_rows:
        ws.append([
            r["name"], r["ip"], r["model"], r["port"], r["port_bucket"],
            r["admin_status"].upper(), r["oper_status"].upper(), r["description"],
        ])
        rn = ws.max_row
        fill = em0_fill if r["port_bucket"] == "em0" else other_fill
        ws.cell(row=rn, column=4).fill = fill
        ws.cell(row=rn, column=5).fill = fill
        op_cell = ws.cell(row=rn, column=7)
        if r["oper_status"].lower() == "up":
            op_cell.font = up_font
        elif r["oper_status"].lower() == "down":
            op_cell.font = down_font

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:H{max(1, ws.max_row)}"
    widths = [24, 16, 14, 15, 14, 9, 12, 48]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w

    # Sheet 2: Not Found & Failed Switches
    ws2 = wb.create_sheet("No Match & Failed")
    ws2.append(["Category", "Switch Name", "IP Address", "Model", "Details"])
    for col_i in range(1, 6):
        c = ws2.cell(row=1, column=col_i)
        c.fill = hdr_fill
        c.font = hdr_font
    for s in not_found_switches:
        ws2.append(["NO MATCH", s["name"], s["ip"], s["model"], f"No interface description matched '{keyword}'"])
    for s in failed_switches:
        ws2.append(["FAILED", s["name"], s["ip"], s["model"], s["error"]])
    ws2.freeze_panes = "A2"
    for i, w in enumerate([12, 24, 16, 14, 52], start=1):
        ws2.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w

    # Sheet 3: Summary
    ws3 = wb.create_sheet("Summary")
    ws3.append(["Metric", "Count"])
    for col_i in (1, 2):
        c = ws3.cell(row=1, column=col_i)
        c.fill = hdr_fill
        c.font = hdr_font
    port_counts = Counter(r["port"].lower().split(".")[0] for r in matched_rows)
    ws3.append(["Scan Time", datetime.now().strftime("%Y-%m-%d %H:%M:%S")])
    ws3.append(["Keyword Regex", keyword])
    ws3.append(["Total Matches Found", len(matched_rows)])
    ws3.append(["Switches With Match", len({r["ip"] for r in matched_rows})])
    ws3.append(["Switches With No Match", len(not_found_switches)])
    ws3.append(["Unreachable / Failed Switches", len(failed_switches)])
    ws3.append(["", ""])
    ws3.append(["Port Name (Base)", "Count"])
    for pname, cnt in port_counts.most_common():
        ws3.append([pname, cnt])
    ws3.column_dimensions["A"].width = 30
    ws3.column_dimensions["B"].width = 22

    wb.save(path)
    return True


def main():
    parser = argparse.ArgumentParser(description="Check POWER interface descriptions across all Juniper switches.")
    parser.add_argument("--keyword", default="power", help="Regex keyword to match in description (default: 'power', case-insensitive)")
    parser.add_argument("--workers", type=int, default=10, help="Concurrent NETCONF connections (default: 10)")
    args = parser.parse_args()

    sw_user, sw_pass = read_kv_credentials(SWITCH_CREDENTIALS_FILE)
    if not sw_user or not sw_pass:
        print(f"ERROR: switch_credentials.txt missing ya invalid hai: {SWITCH_CREDENTIALS_FILE}")
        sys.exit(1)

    orion_user, orion_pass = read_kv_credentials(ORION_CREDENTIALS_FILE)
    desc_re = re.compile(args.keyword, re.IGNORECASE)

    print("=== Juniper Switch POWER Description & Port Checker ===")
    print(f"Keyword: '{args.keyword}' (case-insensitive) | Workers: {args.workers}")
    t0 = time.time()

    switches = collect_switches(orion_user, orion_pass)
    print(f"Total target switches found: {len(switches)} (routers/QFX/restricted excluded)\n")

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = [
            pool.submit(scan_switch, sw, sw_user, sw_pass, desc_re, i + 1, len(switches))
            for i, sw in enumerate(switches)
        ]
        for fut in concurrent.futures.as_completed(futs):
            results.append(fut.result())

    results.sort(key=lambda r: r["name"].upper())

    matched_rows = []
    not_found_switches = []
    failed_switches = []

    for r in results:
        if not r["ok"]:
            failed_switches.append(r)
            continue
        if not r["matches"]:
            not_found_switches.append(r)
            continue
        for m in r["matches"]:
            base_port = m["port"].lower().split(".")[0]
            matched_rows.append({
                "name": r["name"],
                "ip": r["ip"],
                "model": r["model"],
                "port": m["port"],
                "port_bucket": "em0" if base_port == "em0" else f"OTHER ({base_port})",
                "admin_status": m["admin_status"],
                "oper_status": m["oper_status"],
                "description": m["description"],
            })

    # Print formatted results table
    print("\n" + "=" * 118)
    print(f"{'SWITCH NAME':22} | {'IP ADDRESS':15} | {'MODEL':11} | {'PORT':13} | {'STATUS':6} | DESCRIPTION")
    print("-" * 118)
    for row in matched_rows:
        st = row["oper_status"].upper()
        print(
            f"{row['name'][:22]:22} | {row['ip']:15} | {row['model'][:11]:11} | "
            f"{row['port'][:13]:13} | {st:6} | {row['description']}"
        )
    print("=" * 118)

    # Port distribution summary
    port_counts = Counter(r["port"].lower().split(".")[0] for r in matched_rows)
    em0_cnt = port_counts.get("em0", 0)
    other_cnt = sum(v for k, v in port_counts.items() if k != "em0")
    elapsed = time.time() - t0

    print(f"\n=== SUMMARY (finished in {elapsed:.1f}s) ===")
    print(f"  Switches scanned OK : {len(results) - len(failed_switches)}/{len(switches)}")
    print(f"  POWER matches found : {len(matched_rows)} (across {len({r['ip'] for r in matched_rows})} switches)")
    print(f"    -> On em0         : {em0_cnt}")
    print(f"    -> On other ports : {other_cnt}")
    if port_counts:
        print("  Port breakdown      : " + ", ".join(f"{k}={v}" for k, v in port_counts.most_common()))
    print(f"  No match switches   : {len(not_found_switches)}")
    print(f"  Failed switches     : {len(failed_switches)}")

    export_csv(matched_rows, CSV_OUT)
    excel_ok = export_excel(matched_rows, not_found_switches, failed_switches, args.keyword, EXCEL_OUT)
    print(f"\nSaved CSV   : {CSV_OUT}")
    if excel_ok:
        print(f"Saved Excel : {EXCEL_OUT}")


if __name__ == "__main__":
    main()
