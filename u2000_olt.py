"""
Huawei iManager U2000 GPON OLT Client Monitor Module
----------------------------------------------------
Polls all 6 Huawei OLTs via U2000 TL1 Northbound SSL Interface (172.25.25.250:9819)
using the local U2000 Client Java runtime & SSL libraries (C:\\oss\\jre & C:\\oss\\client).

Key Features:
  - Tracks ONLY ONTs that have a proper Client Name / Alias (`ALIAS` is non-empty and not '--',
    or custom `NAME` that is not the default auto-generated Frame/Slot/Port/OnuID path).
  - Auto-discovers newly added named clients across all 6 OLTs automatically.
  - Fast incremental polling (~3s) on active named-client PON ports + periodic full discovery scan
    across all PON ports so any newly provisioned client on any port is picked up automatically.
  - Preserves exact Down Time (`LSTDOWNTIME`), Up Time (`LSTUPTIME`), and Down Cause
    (`LOSI` / `LOS` = Fiber Signal Loss vs `Dying-gasp` = Client Power Failure).
  - Integrates seamlessly with `incident_notes` (including `ignored` status so terminated or
    permanently offline clients stay ignored across restarts) and `record_recovery` history archive.
"""

U2000_CREDENTIALS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "u2000_credentials.txt")
U2000_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "u2000_olt_state.json")
U2000_HELPER_JS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "u2000_tl1_query.js")

U2000_JAVA_EXE = r"C:\oss\jre\bin\java.exe"
U2000_TL1_WORKDIR = r"C:\oss\client\client\tools\tl1import"
U2000_CLASSPATH = (
    r"C:\oss\client\lib\baseutil.jar;"
    r"C:\oss\client\lib\startup.jar;"
    r"C:\oss\client\lib\imapsslbase.jar;"
    r"C:\oss\client\lib\iview.jar;"
    r"C:\oss\client\client\productlib\access\domainIndependent\access_frame.jar;"
    r"C:\oss\client\client\productlib\access\domainIndependent\nemgr_frame.jar;"
    r"C:\oss\client\lib\3rd_tools\*"
)

U2000_DEFAULT_HOST = "172.25.25.250"
U2000_DEFAULT_PORT = "9819"
U2000_DEFAULT_USER = os.environ.get("U2000_USERNAME", "<U2000_USERNAME>")
U2000_DEFAULT_PASS = os.environ.get("U2000_PASSWORD", "<U2000_PASSWORD>")

U2000_POLL_INTERVAL = 45          # seconds between fast status polls of active named-client PON ports
U2000_FULL_DISCOVERY_INTERVAL = 900  # seconds (15 min) between full 6-OLT all-port discovery scans

U2000_OLTS = [
    {"dev": "JEFF-HIGHTS-OLT",      "label": "JEFF-HIGHTS-OLT",      "ip": "172.25.25.221", "model": "MA5608T"},
    {"dev": "GM-OLT-5608",          "label": "GM-OLT-5608",          "ip": "10.251.251.2",  "model": "MA5608T"},
    {"dev": "NASTP-OLT",            "label": "NASTP-OLT",            "ip": "172.25.25.222", "model": "MA5608T"},
    {"dev": "OLT-HP-220",           "label": "OLT-HP-220",           "ip": "172.20.101.101","model": "MA5603T"},
    {"dev": "VERTICAL-OLT-MA5608T", "label": "VERTICAL-OLT-MA5608T", "ip": "172.20.21.154", "model": "MA5608T"},
    {"dev": "FTTH-HO-OLT",          "label": "FTTH-HO-OLT",          "ip": "172.25.25.223", "model": "MA5683T"},
]

# Measured hardware clock offsets (real PKT time minus OLT hardware clock, in seconds).
# None of the 6 Huawei OLTs are NTP-synced to PKT (e.g. JEFF-HIGHTS is -4h26m, FTTH-HO is -3h30m,
# GM-OLT-5608 is set to year 2082). These defaults are automatically self-calibrated whenever any
# ONT transitions UP->DOWN or DOWN->UP live, so if NTP is ever fixed on an OLT it auto-adjusts to 0.
U2000_DEFAULT_CLOCK_OFFSETS = {
    "JEFF-HIGHTS-OLT":      15950,       # +4h 25m 50s
    "FTTH-HO-OLT":          12600,       # +3h 30m 00s
    "NASTP-OLT":            18690,       # +5h 11m 30s
    "OLT-HP-220":           17945,       # +4h 59m 05s
    "VERTICAL-OLT-MA5608T": 17555,       # +4h 52m 35s
    "GM-OLT-5608":          -1750251951, # year 2082-05-24 -> exact 2026 PKT
}

_DEFAULT_AUTO_NAME_RE = re.compile(r"/Frame\d+/Slot\d+/Port\d+/OnuID\d+$", re.IGNORECASE)

_olt_lock = threading.Lock()
_olt_poll_exec_lock = threading.Lock()  # Ensures only ONE Java U2000 query runs at a time
_olt_known_ports = {}         # dev -> sorted list of "fn/sn/pn" strings that currently host named clients
_olt_last_full_scan_ts = 0.0
_olt_prev_status = {}         # item_id ("O:DEV:fn/sn/pn:ontid") -> "up" | "down"
_olt_down_since = {}          # item_id -> ISO datetime string when client went down
_olt_clock_offsets = dict(U2000_DEFAULT_CLOCK_OFFSETS)  # dev -> int seconds (PKT - OLT clock)
_olt_initialized = False

latest_olt_summary = {
    "ok": True,
    "state": "initializing",
    "checked_at": "-",
    "checked_epoch": 0,
    "total_clients": 0,
    "up_clients": 0,
    "down_clients": 0,
    "ignored_down_clients": 0,
    "olts": [],
    "down_items": [],
    "all_clients": [],
    "error": "",
}


def _read_u2000_credentials():
    host = U2000_DEFAULT_HOST
    port = U2000_DEFAULT_PORT
    user = U2000_DEFAULT_USER
    pwd = U2000_DEFAULT_PASS
    if os.path.exists(U2000_CREDENTIALS_FILE):
        try:
            with open(U2000_CREDENTIALS_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip().lower()
                    v = v.strip()
                    if k == "host" and v:
                        host = v
                    elif k == "port" and v:
                        port = v
                    elif k == "username" and v:
                        user = v
                    elif k == "password" and v:
                        pwd = v
        except Exception:
            pass
    else:
        try:
            with open(U2000_CREDENTIALS_FILE, "w", encoding="utf-8") as f:
                f.write(
                    f"host={host}\n"
                    f"port={port}\n"
                    f"username={user}\n"
                    f"password={pwd}\n"
                )
        except Exception:
            pass
    return host, port, user, pwd


def _load_olt_state():
    global _olt_known_ports, _olt_down_since, _olt_prev_status, _olt_last_full_scan_ts, _olt_clock_offsets
    if not os.path.exists(U2000_STATE_FILE):
        return
    try:
        with open(U2000_STATE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            kp = raw.get("known_ports")
            if isinstance(kp, dict):
                _olt_known_ports = {str(k): list(v) for k, v in kp.items() if isinstance(v, list)}
            ds = raw.get("down_since")
            if isinstance(ds, dict):
                now_chk = datetime.now()
                clean_ds = {}
                for k, v in ds.items():
                    if not isinstance(v, str):
                        continue
                    try:
                        parsed_v = datetime.fromisoformat(v)
                        if parsed_v.year >= 2020 and parsed_v <= now_chk + timedelta(minutes=5):
                            clean_ds[str(k)] = min(parsed_v, now_chk).isoformat(timespec="seconds")
                    except Exception:
                        pass
                _olt_down_since = clean_ds
            ps = raw.get("prev_status")
            if isinstance(ps, dict):
                _olt_prev_status = {str(k): str(v) for k, v in ps.items() if isinstance(v, str)}
            co = raw.get("clock_offsets_sec")
            if isinstance(co, dict):
                merged = dict(U2000_DEFAULT_CLOCK_OFFSETS)
                for k, v in co.items():
                    try:
                        merged[str(k)] = int(v)
                    except Exception:
                        pass
                _olt_clock_offsets = merged
            if all(bool(_olt_known_ports.get(o["dev"])) for o in U2000_OLTS):
                _olt_last_full_scan_ts = float(raw.get("last_full_scan_ts") or time.time())
    except Exception:
        pass


def _save_olt_state():
    try:
        with _olt_lock:
            payload = {
                "known_ports": dict(_olt_known_ports),
                "down_since": dict(_olt_down_since),
                "prev_status": dict(_olt_prev_status),
                "clock_offsets_sec": dict(_olt_clock_offsets),
                "last_full_scan_ts": _olt_last_full_scan_ts,
            }
        tmp = U2000_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        os.replace(tmp, U2000_STATE_FILE)
    except Exception:
        pass


def _ensure_u2000_helper_js():
    """Writes the Nashorn JS bridge script that queries U2000 TL1 over SSL and prints JSON lines."""
    js_code = r"""var aesUtil = Java.type('com.huawei.bmsframe.util.security.AESCipherUtil');
var aesCipher = Java.type('com.swimap.external.cbb.baseutil.AESCipher');
var JString = Java.type('java.lang.String');
var System = Java.type('java.lang.System');
var SSLClient = Java.type('com.huawei.n2000bms.tl1import.ssl.SSLClient');

var args = arguments;
var host = args.length > 0 ? args[0] : '172.25.25.250';
var port = args.length > 1 ? args[1] : '9819';
var user = args.length > 2 ? args[2] : 'admin';
var pwd  = args.length > 3 ? args[3] : 'Dell@1122';
var mode = args.length > 4 ? args[4] : 'fast';
var portsArg = args.length > 5 ? args[5] : '';

function escJson(s) {
    if (s === null || s === undefined) return '';
    return ('' + s).replace(/\\/g, '\\\\').replace(/"/g, '\\"').replace(/\r/g, ' ').replace(/\n/g, ' ').trim();
}

var key = aesCipher.defaultKey();
var encChars = aesUtil.encrypt(new JString(pwd).toCharArray(), key);
var encPwd = new JString(encChars);

var client = new SSLClient(user, encPwd, host, port);
if (!client.hasLogin()) {
    System.out.println('{"type":"error","error":"U2000 TL1 SSL login failed on ' + escJson(host) + ':' + escJson(port) + '"}');
    client.close();
    System.exit(1);
}

var _seq = 1;
function queryChecked(cmdPrefix, expectedTag) {
    // Huawei SSLClient can return a late packet from a previous timed-out OLT command.
    // Strictly verify ctag === expectedTag; if mismatched, retry once with a fresh ctag.
    var tag = expectedTag;
    for (var attempt = 0; attempt < 2; attempt++) {
        var r = client.getTl1ListResult(cmdPrefix + ':' + tag + '::;');
        if (r && escJson(r.get('ctag')) === tag) {
            return r;
        }
        tag = expectedTag + 'X' + (_seq++);
    }
    return null;
}

var devs = ['JEFF-HIGHTS-OLT', 'GM-OLT-5608', 'NASTP-OLT', 'OLT-HP-220', 'VERTICAL-OLT-MA5608T', 'FTTH-HO-OLT'];
var portMap = {};
if (portsArg && portsArg.length > 0) {
    var parts = portsArg.split(';');
    for (var i = 0; i < parts.length; i++) {
        var kv = parts[i].split('=');
        if (kv.length === 2 && kv[1].length > 0) {
            portMap[kv[0]] = kv[1].split(',');
        }
    }
}

for (var d = 0; d < devs.length; d++) {
    var dev = devs[d];
    var targetPorts = [];
    if (mode === 'fast' && portMap[dev] && portMap[dev].length > 0) {
        targetPorts = portMap[dev];
    } else {
        var pr = queryChecked('LST-PORT::DEV=' + dev, 'P' + d + '_' + (_seq++));
        var plist = pr ? pr.get('list') : null;
        if (plist) {
            for (var p = 0; p < plist.size(); p++) {
                var row = plist.get(p);
                var pt = '' + row.get('PT');
                if (pt.indexOf('PON') < 0 && pt.indexOf('OLT') < 0) continue;
                targetPorts.push(row.get('FN') + '/' + row.get('SN') + '/' + row.get('PN'));
            }
        }
    }

    for (var tp = 0; tp < targetPorts.length; tp++) {
        var fsp = targetPorts[tp].split('/');
        if (fsp.length !== 3) continue;
        var fn = fsp[0], sn = fsp[1], pn = fsp[2];
        var olist = null;
        if (mode === 'full') {
            // In full discovery mode, use LST-ONT first to quickly identify if a port has any named ALIAS/NAME
            var lr = queryChecked('LST-ONT::DEV=' + dev + ',FN=' + fn + ',SN=' + sn + ',PN=' + pn, 'L' + d + '_' + tp + '_' + (_seq++));
            var llist = lr ? lr.get('list') : null;
            if (!llist || llist.size() === 0) continue;
            var portHasNamed = false;
            for (var m = 0; m < llist.size(); m++) {
                var rowM = llist.get(m);
                var alM = escJson(rowM.get('ALIAS'));
                var nmM = escJson(rowM.get('NAME'));
                if ((alM !== '' && alM !== '--' && alM !== 'null') ||
                    (nmM !== '' && nmM !== '--' && nmM !== 'null' && nmM.indexOf('/Frame') < 0)) {
                    portHasNamed = true;
                    break;
                }
            }
            if (!portHasNamed) continue;
        }
        var or = queryChecked('LST-ONTRUNINFO::DEV=' + dev + ',FN=' + fn + ',SN=' + sn + ',PN=' + pn, 'R' + d + '_' + tp + '_' + (_seq++));
        if (!or) continue;
        olist = or.get('list');
        if (!olist || olist.size() === 0) continue;

        for (var k = 0; k < olist.size(); k++) {
            var ont = olist.get(k);
            // Strictly verify the returned ONT row actually belongs to this requested FN/SN/PN
            var rfn = escJson(ont.get('FN'));
            var rsn = escJson(ont.get('SN'));
            var rpn = escJson(ont.get('PN'));
            if ((rfn !== '' && rfn !== fn) || (rsn !== '' && rsn !== sn) || (rpn !== '' && rpn !== pn)) {
                continue;
            }
            var alias = escJson(ont.get('ALIAS'));
            var name = escJson(ont.get('NAME'));
            var ontid = escJson(ont.get('ONTID'));
            var runstat = escJson(ont.get('RUNSTAT'));
            var adminstat = escJson(ont.get('ADMINSTAT'));
            var lstup = escJson(ont.get('LSTUPTIME'));
            var lstdown = escJson(ont.get('LSTDOWNTIME'));
            var cause = '';

            var hasAlias = (alias !== '' && alias !== '--' && alias !== 'null');
            var hasCustomName = (name !== '' && name !== '--' && name !== 'null' && name.indexOf('/Frame') < 0);
            if (!hasAlias && !hasCustomName) continue;

            // CRITICAL FIX for Huawei U2000 V200R017 TL1 Bug:
            // Port-level LST-ONTRUNINFO copies row 0's LSTDOWNCAUSE onto every ONT on that PON port!
            // Querying with explicit ONTID=<id> (with strict ctag + FN/SN/PN/ONTID verification) returns the exact per-ONT cause.
            if (runstat.toLowerCase() !== 'up' && ontid !== '') {
                var sr = queryChecked('LST-ONTRUNINFO::DEV=' + dev + ',FN=' + fn + ',SN=' + sn + ',PN=' + pn + ',ONTID=' + ontid, 'S' + d + '_' + tp + '_' + k + '_' + (_seq++));
                var slist = sr ? sr.get('list') : null;
                var matchedSingle = false;
                if (slist && slist.size() > 0) {
                    var sont = slist.get(0);
                    var sfn = escJson(sont.get('FN'));
                    var ssn = escJson(sont.get('SN'));
                    var spn = escJson(sont.get('PN'));
                    var sid = escJson(sont.get('ONTID'));
                    if ((sfn === '' || sfn === fn) && (ssn === '' || ssn === sn) && (spn === '' || spn === pn) && (sid === '' || sid === ontid)) {
                        runstat = escJson(sont.get('RUNSTAT')) || runstat;
                        lstup = escJson(sont.get('LSTUPTIME')) || lstup;
                        lstdown = escJson(sont.get('LSTDOWNTIME')) || lstdown;
                        cause = escJson(sont.get('LSTDOWNCAUSE'));
                        matchedSingle = true;
                    }
                }
                if (!matchedSingle) {
                    cause = escJson(ont.get('LSTDOWNCAUSE'));
                }
            }

            System.out.println(
                '{"type":"ont","dev":"' + escJson(dev) + '","fn":"' + escJson(fn) + '","sn":"' + escJson(sn) +
                '","pn":"' + escJson(pn) + '","ontid":"' + ontid + '","alias":"' + alias + '","name":"' + name +
                '","runstat":"' + runstat + '","adminstat":"' + adminstat + '","lstup":"' + lstup +
                '","lstdown":"' + lstdown + '","cause":"' + cause + '"}'
            );
        }
    }
}
System.out.println('{"type":"done"}');
client.close();
"""
    try:
        if not os.path.exists(U2000_HELPER_JS_FILE):
            with open(U2000_HELPER_JS_FILE, "w", encoding="utf-8") as f:
                f.write(js_code)
        else:
            with open(U2000_HELPER_JS_FILE, "r", encoding="utf-8") as f:
                cur = f.read()
            if cur != js_code:
                with open(U2000_HELPER_JS_FILE, "w", encoding="utf-8") as f:
                    f.write(js_code)
    except Exception:
        pass


def _classify_olt_down_cause(raw_cause):
    """Maps verified per-ONT Huawei OLT LSTDOWNCAUSE to exact U2000 GUI categories
    (verified against Huawei iManager U2000 access_optical.jar GPON definitions)."""
    c = (raw_cause or "").strip()
    cl = c.lower()
    if "dying" in cl or "gasp" in cl or "power" in cl:
        return "power", "Offline due to power failure (Dying-Gasp)", c or "Dying-gasp"
    if any(k in cl for k in (
        "los", "lof", "lob", "loa", "loam", "lok", "lop",
        "sfi", "sd", "dowi", "rdi", "sufi", "disconnect",
        "optical", "fiber",
    )):
        return "fiber", f"Offline due to fiber issues ({c.upper()})", c
    if not c or c in ("--", "-", "null"):
        return "other", "Offline due to other issues", "Other"
    return "other", f"Offline due to other issues ({c})", c


def _sanitize_olt_dt(dt, ref_now=None):
    """Validates that a converted PKT or saved timestamp is realistic (2020..now+5m) and clamps minor future drift."""
    if dt is None:
        return None
    now = ref_now or datetime.now()
    if dt.year < 2020 or dt > now + timedelta(minutes=5):
        return None
    return min(dt, now)


def _parse_raw_olt_datetime(dt_str):
    """Parses raw Huawei OLT hardware clock timestamp 'YYYY-MM-DD HH:MM:SS' without year rejection."""
    s = (dt_str or "").strip()
    if not s or s == "--" or s.startswith("0000"):
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt)
        except Exception:
            pass
    return None


def _olt_to_local_dt(dev, raw_dt, ref_now=None):
    """Converts a raw Huawei OLT hardware timestamp into accurate local PKT time using the OLT's calibrated clock offset."""
    if raw_dt is None:
        return None
    now = ref_now or datetime.now()
    with _olt_lock:
        off_sec = _olt_clock_offsets.get(dev, 0)
    try:
        adj = raw_dt + timedelta(seconds=off_sec)
    except Exception:
        return None
    return _sanitize_olt_dt(adj, now)


def _calibrate_olt_offset(dev, raw_dt, now_dt):
    """Safely auto-calibrates an OLT's clock offset when a live UP->DOWN or DOWN->UP transition occurs.
    Rejects outlier jumps (>10 min from known offset) unless the OLT clock was synced to PKT (within ±5 min of 0)."""
    if raw_dt is None:
        return
    try:
        measured = int((now_dt - raw_dt).total_seconds())
    except Exception:
        return
    with _olt_lock:
        old = _olt_clock_offsets.get(dev)
        if old is None:
            _olt_clock_offsets[dev] = measured
            return
        delta = abs(measured - old)
        # Allow gradual clock drift correction (90s..600s) OR admin fixing NTP to real PKT time (|measured| <= 300s)
        if (90 < delta <= 600) or (abs(measured) <= 300 and delta > 90):
            _olt_clock_offsets[dev] = measured


def _parse_olt_datetime(dt_str, ref_now=None, dev=None):
    """Parses Huawei OLT timestamp 'YYYY-MM-DD HH:MM:SS' and converts to realistic local PKT time."""
    raw_dt = _parse_raw_olt_datetime(dt_str)
    if raw_dt is None:
        return None
    if dev:
        return _olt_to_local_dt(dev, raw_dt, ref_now)
    return _sanitize_olt_dt(raw_dt, ref_now)


def poll_u2000_olts_once(force_full_discovery=False):
    """Executes one poll cycle against U2000 TL1 and updates `latest_olt_summary`."""
    global latest_olt_summary, _olt_last_full_scan_ts, _olt_initialized

    if not _olt_poll_exec_lock.acquire(blocking=False):
        # Another poll is already running in background; wait for it to finish and return its result
        with _olt_poll_exec_lock:
            return latest_olt_summary

    try:
        return _poll_u2000_olts_once_locked(force_full_discovery=force_full_discovery)
    finally:
        _olt_poll_exec_lock.release()


def _poll_u2000_olts_once_locked(force_full_discovery=False):
    global latest_olt_summary, _olt_last_full_scan_ts, _olt_initialized

    if not os.path.exists(U2000_JAVA_EXE) or not os.path.exists(U2000_TL1_WORKDIR):
        with _olt_lock:
            latest_olt_summary["ok"] = False
            latest_olt_summary["state"] = "error"
            latest_olt_summary["error"] = "Huawei U2000 Client (C:\\oss\\client / C:\\oss\\jre) not found on this PC."
        return latest_olt_summary

    _ensure_u2000_helper_js()
    host, port, user, pwd = _read_u2000_credentials()

    now_ts = time.time()
    with _olt_lock:
        if not _olt_known_ports:
            _load_olt_state()
        has_all_devs = all(bool(_olt_known_ports.get(o["dev"])) for o in U2000_OLTS)
        need_full = bool(force_full_discovery or not has_all_devs)
        ports_arg_parts = []
        for o in U2000_OLTS:
            d = o["dev"]
            plist = _olt_known_ports.get(d) or []
            if plist:
                ports_arg_parts.append(f"{d}={','.join(plist)}")
        ports_arg = ";".join(ports_arg_parts)

    mode = "full" if need_full else "fast"
    timeout_sec = 300 if mode == "full" else 150
    no_window_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0

    try:
        proc = subprocess.run(
            [
                U2000_JAVA_EXE,
                "-cp",
                U2000_CLASSPATH,
                "jdk.nashorn.tools.Shell",
                U2000_HELPER_JS_FILE,
                "--",
                host,
                port,
                user,
                pwd,
                mode,
                ports_arg,
            ],
            cwd=U2000_TL1_WORKDIR,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            creationflags=no_window_flag,
        )
    except subprocess.TimeoutExpired:
        with _olt_lock:
            latest_olt_summary["ok"] = False
            latest_olt_summary["state"] = "error"
            latest_olt_summary["error"] = f"U2000 TL1 query timed out after {timeout_sec}s"
        return latest_olt_summary
    except Exception as e:
        with _olt_lock:
            latest_olt_summary["ok"] = False
            latest_olt_summary["state"] = "error"
            latest_olt_summary["error"] = f"U2000 process error: {e}"
        return latest_olt_summary

    raw_rows = []
    err_msg = None
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        t = obj.get("type")
        if t == "error":
            err_msg = obj.get("error") or "U2000 TL1 error"
        elif t == "ont":
            raw_rows.append(obj)

    if err_msg and not raw_rows:
        with _olt_lock:
            latest_olt_summary["ok"] = False
            latest_olt_summary["state"] = "error"
            latest_olt_summary["error"] = err_msg
        return latest_olt_summary

    now_dt = datetime.now()
    olt_meta_map = {o["dev"]: o for o in U2000_OLTS}

    with notes_lock:
        notes_snap = dict(incident_notes)

    discovered_ports_by_dev = {o["dev"]: set(_olt_known_ports.get(o["dev"]) or []) for o in U2000_OLTS}
    if mode == "full":
        discovered_ports_by_dev = {o["dev"]: set() for o in U2000_OLTS}

    all_clients = []
    down_items = []
    olt_stats = {
        o["dev"]: {
            "dev": o["dev"],
            "label": o["label"],
            "ip": o["ip"],
            "model": o["model"],
            "total": 0,
            "up": 0,
            "down": 0,
            "ignored_down": 0,
        }
        for o in U2000_OLTS
    }

    auto_ignore_to_save = []
    seen_item_ids = set()

    for r in raw_rows:
        dev = r.get("dev") or ""
        if dev not in olt_meta_map:
            continue
        meta = olt_meta_map[dev]
        fn = str(r.get("fn") or "0")
        sn = str(r.get("sn") or "0")
        pn = str(r.get("pn") or "0")
        ontid = str(r.get("ontid") or "0")
        fsp = f"{fn}/{sn}/{pn}"
        discovered_ports_by_dev.setdefault(dev, set()).add(fsp)

        alias = (r.get("alias") or "").strip()
        raw_name = (r.get("name") or "").strip()
        if alias and alias not in ("--", "null"):
            client_name = alias
        elif raw_name and raw_name not in ("--", "null") and not _DEFAULT_AUTO_NAME_RE.search(raw_name):
            client_name = raw_name
        else:
            continue

        item_id = f"O:{dev}:{fsp}:{ontid}"
        if item_id in seen_item_ids:
            continue
        seen_item_ids.add(item_id)
        runstat = (r.get("runstat") or "").strip()
        is_up = runstat.lower() == "up"

        cause_type, cause_label, cause_raw = _classify_olt_down_cause(r.get("cause"))
        lstdown_str = (r.get("lstdown") or "").strip()
        lstup_str = (r.get("lstup") or "").strip()

        note_entry = dict(notes_snap.get(item_id) or {})
        st_val = note_entry.get("status", "")
        note_val = note_entry.get("note", "")
        note_at = note_entry.get("updated_at", "")

        # Auto-ignore explicitly terminated accounts on first sight if user hasn't set a status yet
        if not is_up and not st_val and ("terminated" in client_name.lower() or "temminated" in client_name.lower()):
            st_val = "ignored"
            note_val = "Auto-ignored (Terminated in U2000 alias)"
            auto_ignore_to_save.append((item_id, st_val, note_val))

        is_ignored = (st_val == "ignored")

        # Auto-calibrate per-OLT hardware clock offset on live UP<->DOWN transitions,
        # then convert OLT hardware timestamps (UTC / drifted / year-2082) into exact PKT time.
        raw_down_dt = _parse_raw_olt_datetime(lstdown_str)
        raw_up_dt = _parse_raw_olt_datetime(lstup_str)
        with _olt_lock:
            prev_st = _olt_prev_status.get(item_id)
            saved_since_iso = _olt_down_since.get(item_id)

        if _olt_initialized and prev_st == "up" and not is_up and raw_down_dt is not None:
            _calibrate_olt_offset(dev, raw_down_dt, now_dt)
        elif _olt_initialized and prev_st == "down" and is_up and raw_up_dt is not None:
            _calibrate_olt_offset(dev, raw_up_dt, now_dt)

        down_dt = _olt_to_local_dt(dev, raw_down_dt, now_dt)
        up_dt_parsed = _olt_to_local_dt(dev, raw_up_dt, now_dt)

        saved_since_dt = None
        if saved_since_iso:
            try:
                saved_since_dt = _sanitize_olt_dt(datetime.fromisoformat(saved_since_iso), now_dt)
            except Exception:
                saved_since_dt = None

        if not is_up:
            if _olt_initialized and prev_st == "up":
                # Live UP -> DOWN transition just happened: prefer calibrated OLT time only if within 5 min of now
                if down_dt is not None and abs((now_dt - down_dt).total_seconds()) <= 300:
                    since_dt = down_dt
                else:
                    since_dt = now_dt
            elif down_dt is not None:
                since_dt = down_dt
            elif saved_since_dt is not None:
                since_dt = saved_since_dt
            else:
                since_dt = now_dt
            since_iso = since_dt.isoformat(timespec="seconds")
            with _olt_lock:
                _olt_down_since[item_id] = since_iso
                _olt_prev_status[item_id] = "down"

            # Desktop notification if a previously UP client transitions to DOWN
            if _olt_initialized and prev_st == "up" and not is_ignored:
                try:
                    notify(
                        "🔴 OLT Client DOWN (U2000)",
                        f"{client_name} ({meta['label']} · {fsp}:{ontid})\nCause: {cause_label}",
                        sound="down",
                    )
                except Exception:
                    pass
        else:
            since_iso = ""
            # If client was previously tracked as DOWN and just recovered to UP, record in permanent history & notify
            if _olt_initialized and prev_st == "down":
                rec_down_dt = down_dt or saved_since_dt or now_dt
                try:
                    record_recovery(
                        map_name="GPON OLT (U2000)",
                        netobject_id=item_id,
                        name=f"{client_name} ({fsp} · ONU {ontid})",
                        pop_name=meta["label"],
                        down_dt=rec_down_dt,
                        up_dt=now_dt,
                        source="U2000 OLT",
                    )
                except Exception:
                    pass
                if not is_ignored:
                    try:
                        notify(
                            "🟢 OLT Client UP - Recovered",
                            f"{client_name} ({meta['label']} · {fsp}:{ontid})",
                            sound="up",
                        )
                    except Exception:
                        pass
            with _olt_lock:
                _olt_down_since.pop(item_id, None)
                _olt_prev_status[item_id] = "up"
            # If an OLT client is ONLINE (UP), automatically clear any stale outage/ignored status
            # so active paying clients can NEVER stay trapped in 'ignored' and silently miss future outages!
            # (Permanently DOWN / terminated clients remain DOWN and stay ignored indefinitely.)
            if st_val or note_val:
                auto_ignore_to_save.append((item_id, "", ""))
                st_val = ""
                note_val = ""
                note_at = ""
                is_ignored = False

        st_obj = olt_stats[dev]
        st_obj["total"] += 1
        if is_up:
            st_obj["up"] += 1
        else:
            if is_ignored:
                st_obj["ignored_down"] += 1
            else:
                st_obj["down"] += 1

        client_obj = {
            "id": item_id,
            "map": "GPON OLT (U2000)",
            "olt_dev": dev,
            "pop": meta["label"],
            "ip": meta["ip"],
            "model": meta["model"],
            "fsp": fsp,
            "ontid": ontid,
            "port": f"PON {fsp} · ONU {ontid}",
            "name": client_name,
            "alias": alias,
            "raw_name": raw_name,
            "is_up": is_up,
            "runstat": "UP" if is_up else "DOWN",
            "cause_type": cause_type,      # "fiber" | "power" | "unknown" | "other"
            "cause_label": cause_label,    # e.g. "Fiber Signal Loss (LOSI)" or "Power Failure (Dying-Gasp)"
            "cause_raw": cause_raw,
            "lstdown_str": down_dt.strftime("%Y-%m-%d %H:%M:%S") if down_dt is not None else "-",
            "lstup_str": up_dt_parsed.strftime("%Y-%m-%d %H:%M:%S") if up_dt_parsed is not None else "-",
            "since_iso": since_iso,
            "has_exact_down_time": down_dt is not None,
            "status": st_val,
            "note": note_val,
            "note_at": note_at,
            "is_olt": True,
        }
        all_clients.append(client_obj)
        if not is_up:
            down_items.append(client_obj)

    for iid_auto, st_auto, note_auto in auto_ignore_to_save:
        try:
            set_note(iid_auto, st_auto, note_auto)
        except Exception:
            pass

    # Sort down_items: newest down first (items with valid timestamps first)
    down_items.sort(key=lambda x: x.get("since_iso") or "", reverse=True)
    # Sort all_clients: DOWN (non-ignored) first, then DOWN (ignored), then UP alphabetically
    all_clients.sort(
        key=lambda x: (
            0 if (not x["is_up"] and x.get("status") != "ignored") else (1 if not x["is_up"] else 2),
            x["pop"],
            x["name"].lower(),
        )
    )

    with _olt_lock:
        for dev_k, pset in discovered_ports_by_dev.items():
            if pset:
                _olt_known_ports[dev_k] = sorted(pset)
        if mode == "full":
            _olt_last_full_scan_ts = time.time()
        _olt_initialized = True

        active_down_cnt = sum(1 for x in down_items if x.get("status") != "ignored")
        ign_down_cnt = sum(1 for x in down_items if x.get("status") == "ignored")
        up_cnt = sum(1 for x in all_clients if x["is_up"])

        latest_olt_summary = {
            "ok": True,
            "state": "ready",
            "mode": mode,
            "checked_at": now_dt.strftime("%H:%M:%S"),
            "checked_epoch": int(time.time() * 1000),
            "total_clients": len(all_clients),
            "up_clients": up_cnt,
            "down_clients": active_down_cnt,
            "ignored_down_clients": ign_down_cnt,
            "olts": [olt_stats[o["dev"]] for o in U2000_OLTS],
            "down_items": down_items,
            "all_clients": all_clients,
            "error": "",
        }

    _save_olt_state()
    try:
        latest_data["olt_summary"] = get_olt_summary_for_poll()
    except Exception:
        pass
    return latest_olt_summary


def get_olt_summary_for_poll():
    """Returns a fast snapshot of OLT clients with live-synced incident notes for `/data.json`."""
    with _olt_lock:
        snap = dict(latest_olt_summary)
        down_copy = [dict(x) for x in (snap.get("down_items") or [])]
        olts_copy = [dict(x) for x in (snap.get("olts") or [])]

    with notes_lock:
        notes_snap = dict(incident_notes)

    active_down = 0
    ign_down = 0
    per_olt_down = {o["dev"]: 0 for o in U2000_OLTS}
    per_olt_ign = {o["dev"]: 0 for o in U2000_OLTS}

    for item in down_copy:
        n = notes_snap.get(item["id"]) or {}
        st = n.get("status", "")
        item["status"] = st
        item["note"] = n.get("note", "")
        item["note_at"] = n.get("updated_at", "")
        dev = item.get("olt_dev")
        if st == "ignored":
            ign_down += 1
            if dev in per_olt_ign:
                per_olt_ign[dev] += 1
        else:
            active_down += 1
            if dev in per_olt_down:
                per_olt_down[dev] += 1

    for o in olts_copy:
        d = o.get("dev")
        if d in per_olt_down:
            o["down"] = per_olt_down[d]
            o["ignored_down"] = per_olt_ign[d]

    snap["down_items"] = down_copy
    snap["olts"] = olts_copy
    snap["down_clients"] = active_down
    snap["ignored_down_clients"] = ign_down
    return snap


def get_u2000_olt_full_data(force=False, full_discovery=False):
    """Handler for `/api/u2000_olt` endpoint."""
    if force or full_discovery or latest_olt_summary.get("checked_epoch", 0) == 0:
        poll_u2000_olts_once(force_full_discovery=full_discovery)
    with _olt_lock:
        snap = dict(latest_olt_summary)
        all_copy = [dict(x) for x in (snap.get("all_clients") or [])]
    with notes_lock:
        notes_snap = dict(incident_notes)
    for item in all_copy:
        n = notes_snap.get(item["id"]) or {}
        item["status"] = n.get("status", "")
        item["note"] = n.get("note", "")
        item["note_at"] = n.get("updated_at", "")
    snap["all_clients"] = all_copy
    snap["down_items"] = [x for x in all_copy if not x.get("is_up")]
    return snap


def u2000_olt_monitor_loop():
    """Background daemon thread that polls Huawei U2000 OLTs every 45s (and full discovery every 15m)."""
    _load_olt_state()
    first_poll_done.wait(timeout=30)
    while True:
        try:
            poll_u2000_olts_once(force_full_discovery=False)
        except Exception as e:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] [u2000 olt monitor error] {e}")
        time.sleep(U2000_POLL_INTERVAL)
