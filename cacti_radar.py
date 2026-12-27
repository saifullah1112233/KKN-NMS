"""
Cacti 24h Main Graphs & Live Traffic Anomaly Radar Module
---------------------------------------------------------
Loaded directly into orion_dashboard.py namespace so all shared state
(latest_data, first_poll_done, caches, credentials) works with zero logic change.
"""

# ---------- Cacti 24h Main Graphs & Fluctuation Monitor ----------

_CACTI_CACHE_TTL = 150  # 2.5 minutes cache so dashboard stays feather-light
_cacti_cache = (0.0, None)
_cacti_lock = threading.Lock()
_cacti_session = None
_cacti_session_creds = None
_cacti_ignored_lock = threading.Lock()
_cacti_ignored_map = None  # dict of {int_gid: int_ignored_at_epoch}
latest_cacti_summary = {"fluctuating_count": 0, "critical_count": 0, "checked_at": ""}


def _get_cacti_ignored_map():
    global _cacti_ignored_map
    with _cacti_ignored_lock:
        if _cacti_ignored_map is not None:
            return dict(_cacti_ignored_map)
        m = {}
        if os.path.exists(CACTI_IGNORED_FILE):
            try:
                with open(CACTI_IGNORED_FILE, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    m = {int(k): int(v or 0) for k, v in raw.items() if str(k).isdigit()}
                elif isinstance(raw, list):
                    now_ep = int(time.time())
                    m = {int(x): now_ep for x in raw if str(x).isdigit()}
            except Exception:
                m = {}
        _cacti_ignored_map = m
        return dict(m)


def _apply_cacti_ignored_and_rebuild_summary(analyzed, tree_url, checked_str, now_epoch):
    global latest_cacti_summary
    ignored_map = _get_cacti_ignored_map()
    for g in analyzed:
        gid = int(g.get("local_graph_id") or 0)
        in_ign = gid in ignored_map
        ign_at = ignored_map.get(gid, 0)
        drop_ep = int(g.get("drop_epoch") or 0)
        # If a hidden graph suffers a NEW huge live dip (>=60% drop on active >=25 Mbps traffic) AFTER it was hidden, auto-show it!
        huge_breakthrough = bool(
            in_ign
            and g.get("is_huge_dip")
            and drop_ep > 0
            and (ign_at == 0 or drop_ep > ign_at)
        )
        if in_ign and not huge_breakthrough:
            g["is_ignored"] = True
            g["auto_shown_huge_dip"] = False
            g["is_fluctuating"] = False
        else:
            g["is_ignored"] = False
            g["auto_shown_huge_dip"] = huge_breakthrough
            g["is_fluctuating"] = True if huge_breakthrough else bool(g.get("_raw_fluctuating"))
            if huge_breakthrough:
                dp = g.get("recent_drop_pct") or g.get("max_drop_pct") or 0
                g["badge_text"] = f"HUGE -{dp:.0f}% DIP (AUTO-SHOWN)" if dp > 0 else "HUGE DIP (AUTO-SHOWN)"

    # Sort order:
    # 1. Active (non-ignored) before Ignored
    # 2. Alerting/Fluctuating graphs first
    # 3. High Priority trunks (CDN, DPLC, IPT, BNG -> priority_tier=1) BEFORE Low Priority (RINGS-GRAPH / INFRA -> priority_tier=2)
    # 4. Proper Live Dips / Active Crashes (has_proper_dip=True) BEFORE static 0-traffic links
    # 5. Severity & drop % & traffic volume
    analyzed.sort(
        key=lambda g: (
            1 if g.get("is_ignored") else 0,
            0 if g.get("is_fluctuating") else 1,
            g.get("priority_tier", 1) if g.get("is_fluctuating") else 1,
            0 if g.get("has_proper_dip") else 1,
            -g.get("severity", 0),
            -g.get("recent_drop_pct", 0.0),
            -g.get("peak_bps", 0.0),
            g.get("title", ""),
        )
    )

    fluc_cnt = sum(1 for g in analyzed if not g.get("is_ignored") and g.get("is_fluctuating"))
    crit_cnt = sum(1 for g in analyzed if not g.get("is_ignored") and g.get("is_fluctuating") and g.get("severity", 0) >= 3)
    high_prio_cnt = sum(1 for g in analyzed if not g.get("is_ignored") and g.get("is_fluctuating") and g.get("priority_tier", 1) == 1)
    hist_cnt = sum(1 for g in analyzed if not g.get("is_ignored") and not g.get("is_fluctuating") and g.get("has_24h_dip"))
    ign_cnt = sum(1 for g in analyzed if g.get("is_ignored"))

    live_alerts = [
        {
            "local_graph_id": g["local_graph_id"],
            "title": g["title"],
            "branch": g["branch"],
            "tree": g.get("tree") or g["branch"],
            "priority_tier": g.get("priority_tier", 1),
            "has_proper_dip": bool(g.get("has_proper_dip")),
            "auto_shown_huge_dip": bool(g.get("auto_shown_huge_dip")),
            "cur_in_str": g["cur_in_str"],
            "cur_out_str": g["cur_out_str"],
            "avg_str": g["avg_str"],
            "max_str": g["max_str"],
            "severity": g["severity"],
            "badge_text": g.get("badge_text") or "ALERT",
            "summary_text": g.get("summary_text") or "",
            "graph_url": g["graph_url"],
            "is_ignored": False,
        }
        for g in analyzed
        if not g.get("is_ignored") and g.get("is_fluctuating")
    ]

    latest_cacti_summary = {
        "total_graphs": len(analyzed),
        "fluctuating_count": fluc_cnt,
        "high_prio_count": high_prio_cnt,
        "critical_count": crit_cnt,
        "hist_dip_count": hist_cnt,
        "ignored_count": ign_cnt,
        "checked_at": checked_str,
        "checked_epoch": now_epoch,
        "live_alerts": live_alerts,
    }
    if latest_data:
        latest_data["cacti_summary"] = latest_cacti_summary

    return {
        "ok": True,
        "tree_url": tree_url,
        "checked_at": checked_str,
        "checked_epoch": now_epoch,
        "total_graphs": len(analyzed),
        "fluctuating_count": fluc_cnt,
        "high_prio_count": high_prio_cnt,
        "critical_count": crit_cnt,
        "hist_dip_count": hist_cnt,
        "ignored_count": ign_cnt,
        "live_alerts": live_alerts,
        "graphs": analyzed,
    }


def set_cacti_graph_ignored(gid, ignore=True):
    global _cacti_ignored_map, _cacti_cache
    if not str(gid).isdigit():
        return {"ok": False, "error": "Invalid graph id"}
    gid_int = int(gid)
    cur = _get_cacti_ignored_map()
    if ignore:
        cur[gid_int] = int(time.time())
    else:
        cur.pop(gid_int, None)
    with _cacti_ignored_lock:
        _cacti_ignored_map = dict(cur)
        try:
            with open(CACTI_IGNORED_FILE, "w", encoding="utf-8") as f:
                json.dump({str(k): v for k, v in sorted(cur.items())}, f)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    with _cacti_lock:
        cached_ts, cached_res = _cacti_cache
        if cached_res and cached_res.get("ok") and cached_res.get("graphs"):
            updated = _apply_cacti_ignored_and_rebuild_summary(
                list(cached_res["graphs"]),
                cached_res.get("tree_url") or DEFAULT_CACTI_TREE_URL,
                cached_res.get("checked_at") or datetime.now().strftime("%H:%M:%S"),
                cached_res.get("checked_epoch") or int(time.time()),
            )
            _cacti_cache = (cached_ts, updated)
            return {"ok": True, "cacti_data": updated, "cacti_summary": latest_cacti_summary}
    res = get_cacti_fluctuations_data(force=False)
    return {"ok": True, "cacti_data": res, "cacti_summary": latest_cacti_summary}

_CACTI_GID_RE = re.compile(r"local_graph_id=(\d+)", re.I)
_CACTI_GRAPH_DIV_RE = re.compile(r"(?:wrapper_|graph_)(\d+)(?:\D|$)", re.I)
_CACTI_BRANCH_RE = re.compile(r"(tbranch-\d+)", re.I)
_CACTI_TREE_ANCHOR_RE = re.compile(r"(tree_anchor-\d+)", re.I)


def _read_cacti_credentials():
    """Reads Cacti username, password, and tree_url from cacti_credentials.txt.
    Supports both key=value format and plain 2-line (username / password) format."""
    creds = {}
    plain_lines = []
    if os.path.exists(CACTI_CREDENTIALS_FILE):
        try:
            with open(CACTI_CREDENTIALS_FILE, "r", encoding="utf-8") as f:
                for raw in f:
                    line = raw.strip()
                    if not line or line.startswith("#"):
                        continue
                    if "=" in line and not line.lower().startswith("http"):
                        k, v = line.split("=", 1)
                        creds[k.strip().lower()] = v.strip()
                    else:
                        plain_lines.append(line)
        except Exception:
            pass
    user = creds.get("username") or (plain_lines[0] if len(plain_lines) >= 1 else "")
    pw = creds.get("password") or (plain_lines[1] if len(plain_lines) >= 2 else "")
    tree_url = creds.get("tree_url") or DEFAULT_CACTI_TREE_URL
    if "yahan_cacti" in (user or "").lower():
        user = ""
    if "yahan_cacti" in (pw or "").lower():
        pw = ""
    return user, pw, tree_url


def _cacti_base_url(tree_url):
    p = urllib.parse.urlparse(tree_url or DEFAULT_CACTI_TREE_URL)
    base_path = p.path.rsplit("/", 1)[0] if "/" in p.path else "/cacti"
    return f"{p.scheme or 'http'}://{p.netloc}{base_path}"


def _is_cacti_login_page(html_text):
    if not html_text:
        return False
    low = html_text.lower()
    return ("login_username" in low or "login_password" in low) and ("local_graph_id=" not in low)


def _ensure_cacti_session(force_login=False):
    global _cacti_session, _cacti_session_creds
    user, pw, tree_url = _read_cacti_credentials()
    base = _cacti_base_url(tree_url)

    if _cacti_session is None or force_login or _cacti_session_creds != (user, pw, base):
        s = requests.Session()
        s.verify = False
        s.headers.update({"User-Agent": "Mozilla/5.0 (OrionQuickPanel CactiMonitor)"})
        _cacti_session = s
        _cacti_session_creds = (user, pw, base)

    # Probe tree_url to check if session is already valid or Guest mode is enabled
    r = _cacti_session.get(tree_url, timeout=15)
    if not _is_cacti_login_page(r.text):
        return _cacti_session, base, tree_url, None

    if not user or not pw:
        return None, base, tree_url, "Cacti login required — please configure username and password in cacti_credentials.txt."

    # Parse login form & CSRF token (__csrf_magic)
    soup = BeautifulSoup(r.text, "html.parser")
    form = soup.find("form")
    payload = {
        "action": "login",
        "login_username": user,
        "login_password": pw,
    }
    if form:
        for inp in form.find_all("input"):
            iname = inp.get("name")
            ival = inp.get("value", "")
            if iname and iname not in ("login_username", "login_password"):
                payload[iname] = ival
    if "__csrf_magic" not in payload:
        m_csrf = re.search(r'csrfMagicToken\s*=\s*["\']([^"\']+)["\']', r.text)
        if m_csrf:
            payload["__csrf_magic"] = m_csrf.group(1)

    login_target = f"{base}/index.php"
    if form and form.get("action"):
        login_target = urllib.parse.urljoin(r.url, form.get("action"))

    r_post = _cacti_session.post(login_target, data=payload, timeout=15)
    if _is_cacti_login_page(r_post.text):
        # Retry posting directly to graph_view.php in case Cacti expects login there
        r_post = _cacti_session.post(tree_url, data=payload, timeout=15)
        if _is_cacti_login_page(r_post.text):
            return None, base, tree_url, "Cacti login failed — please verify username and password in cacti_credentials.txt."

    return _cacti_session, base, tree_url, None


def _extract_graphs_from_html(html_text, branch_name, graphs_dict):
    if not html_text:
        return
    soup = BeautifulSoup(html_text, "html.parser")

    # Find branch heading if present inside page
    h_branch = branch_name
    for th in soup.find_all(["td", "th", "div", "span"]):
        txt = (th.get_text(" ", strip=True) or "").strip()
        if txt.lower().startswith("tree:") or "->" in txt:
            cleaned = re.sub(r"^tree:\s*", "", txt, flags=re.I).strip(" -|>")
            if cleaned and len(cleaned) < 90:
                h_branch = cleaned
                break

    # 1. Extract from <img src="...graph_image.php?local_graph_id=...">
    for img in soup.find_all("img"):
        src = img.get("src") or img.get("data-src") or ""
        m = _CACTI_GID_RE.search(src)
        if not m:
            continue
        gid = int(m.group(1))
        title = (img.get("alt") or img.get("title") or "").strip()
        if not title or title.lower().startswith("graph"):
            parent_tr = img.find_parent(["tr", "div", "td"])
            if parent_tr:
                cand = parent_tr.get_text(" ", strip=True)
                if cand and len(cand) < 160:
                    title = cand
        if gid not in graphs_dict or (title and not graphs_dict[gid].get("title")):
            graphs_dict[gid] = {
                "local_graph_id": gid,
                "title": title,
                "branch": h_branch or "Main Tree",
            }

    # 2. Extract from any link/element with local_graph_id=XYZ or id="graph_XYZ"
    for a in soup.find_all(["a", "div", "span"]):
        href = (a.get("href") or "") + " " + (a.get("id") or "") + " " + (a.get("data-url") or "")
        m = _CACTI_GID_RE.search(href) or _CACTI_GRAPH_DIV_RE.search(href)
        if not m:
            continue
        gid = int(m.group(1))
        if gid <= 0:
            continue
        if gid not in graphs_dict:
            t = (a.get("title") or a.get("alt") or "").strip()
            tl = t.lower()
            if len(t) > 140 or any(x in tl for x in ("graph details", "csv export", "time graph", "click to view", "debugging")):
                t = ""
            graphs_dict[gid] = {
                "local_graph_id": gid,
                "title": t,
                "branch": h_branch or "Main Tree",
            }


def _discover_cacti_tree_graphs(sess, base, tree_url):
    """Crawls all Cacti trees (IPT, CDN, DPLC, RINGS-GRAPH, BNG) and their sub-branches
    (LHE, FSD, ISB, DR-RING, GR-RING, IQ-RING, etc.) to return all 24h graphs."""
    parsed = urllib.parse.urlparse(tree_url)
    qs = urllib.parse.parse_qs(parsed.query)
    primary_node = (qs.get("node") or ["tree_anchor-2"])[0]

    # Step 1: Discover all root trees (tree_anchor-2, tree_anchor-3, ...) via get_node&tree_id=0&id=%23
    root_trees = []  # list of (tree_anchor_id, tree_name)
    seen_trees = set()
    try:
        r_root = sess.get(f"{base}/graph_view.php?action=get_node&tree_id=0&id=%23", timeout=12)
        if r_root.status_code == 200 and r_root.text:
            soup_r = BeautifulSoup(r_root.text, "html.parser")
            for li in soup_r.find_all("li"):
                lid = (li.get("id") or "").strip()
                m_t = _CACTI_TREE_ANCHOR_RE.search(lid)
                if m_t:
                    tid = m_t.group(1)
                    if tid not in seen_trees:
                        seen_trees.add(tid)
                        a_el = li.find("a", recursive=False) or li.find("a")
                        tname = (a_el.get_text(" ", strip=True) if a_el else lid).strip()
                        root_trees.append((tid, tname or tid))
    except Exception:
        pass

    if primary_node not in seen_trees:
        root_trees.insert(0, (primary_node, "IPT" if primary_node == "tree_anchor-2" else primary_node))

    # Step 2: For each root tree, discover its sub-branches (tbranch-X) via get_node&tree_id=0&id=tree_anchor-X
    nodes_to_fetch = []  # list of (node_id, branch_label)
    seen_nodes = set()

    for tid, tname in root_trees:
        if tid not in seen_nodes:
            seen_nodes.add(tid)
            nodes_to_fetch.append((tid, tname))
        try:
            r_sub = sess.get(
                f"{base}/graph_view.php?action=get_node&tree_id=0&id={urllib.parse.quote(tid)}",
                timeout=10,
            )
            if r_sub.status_code == 200 and r_sub.text:
                soup_s = BeautifulSoup(r_sub.text, "html.parser")
                for li in soup_s.find_all("li"):
                    bid = (li.get("id") or "").strip()
                    m_b = _CACTI_BRANCH_RE.search(bid)
                    if m_b:
                        bnode = m_b.group(1)
                        if bnode not in seen_nodes:
                            seen_nodes.add(bnode)
                            a_el = li.find("a", recursive=False) or li.find("a")
                            bname = (a_el.get_text(" ", strip=True) if a_el else bnode).strip()
                            full_branch = f"{tname} · {bname}" if tname and bname != tname else bname
                            nodes_to_fetch.append((bnode, full_branch))
        except Exception:
            pass

    # Step 3: Fetch tree_content for all discovered trees & sub-branches in parallel
    graphs_dict = {}  # gid -> {local_graph_id, title, branch}
    g_lock = threading.Lock()

    def _fetch_node_content(node_pair):
        nid, blabel = node_pair
        content_url = (
            f"{base}/graph_view.php?action=tree_content&node={urllib.parse.quote(nid)}"
            f"&site_id=-1&host_id=-1&host_template_id=-1&hgd=&graphs=100&hyper=true&header=false"
        )
        try:
            resp = sess.get(content_url, timeout=15)
            if resp.status_code == 200 and resp.text:
                local_map = {}
                _extract_graphs_from_html(resp.text, blabel, local_map)
                # Keep our clean Tree · Sub-branch label
                for gobj in local_map.values():
                    gobj["branch"] = blabel
                with g_lock:
                    for gid, gobj in local_map.items():
                        if gid not in graphs_dict or ("·" in blabel and "·" not in (graphs_dict[gid].get("branch") or "")):
                            graphs_dict[gid] = gobj
        except Exception:
            pass

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_fetch_node_content, nodes_to_fetch))

    return list(graphs_dict.values())


def _fmt_bps(val):
    if val is None or math.isnan(val) or val < 0:
        return "0 bps"
    if val >= 1e9:
        return f"{val / 1e9:.2f} Gbps"
    if val >= 1e6:
        return f"{val / 1e6:.1f} Mbps"
    if val >= 1e3:
        return f"{val / 1e3:.0f} Kbps"
    return f"{val:.0f} bps"


def _parse_cacti_ts(ts_str):
    ts_str = (ts_str or "").strip().strip('"').strip("'")
    if not ts_str:
        return None, ""
    if ts_str.isdigit():
        ep = int(ts_str)
        return ep, datetime.fromtimestamp(ep).strftime("%H:%M")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S"):
        try:
            dt = datetime.strptime(ts_str, fmt)
            return int(dt.timestamp()), dt.strftime("%H:%M")
        except Exception:
            pass
    return None, ts_str[-8:-3] if len(ts_str) >= 8 else ts_str


def _analyze_single_cacti_graph(sess, base, g_meta, now_epoch):
    gid = g_meta["local_graph_id"]
    # Request last 4 days (96 hours) of RRD data so we can compare current traffic against the same time of day
    # over the past 3-4 days, eliminating false alerts during normal night/day diurnal usage cycles
    start_4d = max(0, int(now_epoch) - (4 * 86400))
    xport_url = f"{base}/graph_xport.php?local_graph_id={gid}&rra_id=0&view_type=tree&graph_start={start_4d}&graph_end={int(now_epoch)}"
    graph_page_url = f"{base}/graph.php?action=view&local_graph_id={gid}&rra_id=all"

    title = g_meta.get("title") or f"Graph #{gid}"
    branch = g_meta.get("branch") or "Main Tree"

    try:
        r = sess.get(xport_url, timeout=15)
        raw_csv = r.text.lstrip("\ufeff") if r.status_code == 200 and r.text else ""
        if not raw_csv or "local_graph_id" in raw_csv[:200].lower():
            r2 = sess.get(f"{base}/graph_xport.php?local_graph_id={gid}&rra_id=0&view_type=tree", timeout=15)
            raw_csv = r2.text.lstrip("\ufeff") if r2.status_code == 200 and r2.text else ""
    except Exception:
        raw_csv = ""

    points = []  # list of (epoch, hm_str, in_val, out_val)
    if raw_csv and "local_graph_id" not in raw_csv[:200].lower():
        reader = csv.reader(io.StringIO(raw_csv))
        in_data = False
        in_col = 1
        out_col = 2
        for row in reader:
            if not row:
                continue
            first = (row[0] or "").lstrip("\ufeff").strip().strip("'\"")
            if not in_data:
                if first.lower() == "title" and len(row) > 1:
                    t_cand = (row[1] or "").strip().strip("'\"")
                    if t_cand:
                        title = t_cand
                elif first.lower() in ("date", "timestamp", "time"):
                    in_data = True
                    # Identify primary Inbound and Outbound columns (skipping internal colXX-cdef and 95th percentile columns)
                    in_idx = None
                    out_idx = None
                    for idx, cname in enumerate(row[1:], start=1):
                        cl = (cname or "").strip().lower()
                        if "95" in cl or "percentile" in cl or "sum" in cl or (cl.startswith("col") and "cdef" in cl):
                            continue
                        if in_idx is None and ("inbound" in cl or cl == "in" or "rx" in cl or "download" in cl):
                            in_idx = idx
                        elif out_idx is None and ("outbound" in cl or cl == "out" or "tx" in cl or "upload" in cl):
                            out_idx = idx
                    in_col = in_idx if in_idx is not None else 1
                    out_col = out_idx if out_idx is not None else (2 if len(row) > 2 else 1)
                continue

            ep, hm = _parse_cacti_ts(first)
            if ep is None:
                continue

            def _val(cidx):
                if cidx >= len(row):
                    return None
                s = (row[cidx] or "").strip().strip("'\"")
                if not s or "nan" in s.lower():
                    return None
                try:
                    v = float(s)
                    return v if v >= 0 and not math.isnan(v) and not math.isinf(v) else None
                except Exception:
                    return None

            v_in = _val(in_col)
            v_out = _val(out_col) if out_col != in_col else v_in
            if v_in is None and v_out is None:
                continue
            points.append((ep, hm, v_in or 0.0, v_out or 0.0))

    # Strip clean title
    title = re.sub(r"^['\"]+|['\"]+$", "", title).strip()
    tree_name = (branch.split("·")[0] if "·" in branch else branch).strip()
    is_ring_or_infra = ("RING" in tree_name.upper() or "RING" in branch.upper() or "INFRA" in title.upper())
    priority_tier = 2 if is_ring_or_infra else 1  # 1 = High Priority (CDN, DPLC, IPT, BNG), 2 = Low Priority (Rings / Infra)

    if len(points) < 6:
        return {
            "local_graph_id": gid,
            "title": title,
            "branch": branch,
            "tree": tree_name,
            "priority_tier": priority_tier,
            "has_proper_dip": False,
            "is_huge_dip": False,
            "drop_epoch": 0,
            "graph_url": graph_page_url,
            "cur_in_str": "-",
            "cur_out_str": "-",
            "avg_str": "-",
            "max_str": "-",
            "peak_bps": 0.0,
            "cur_bps": 0.0,
            "is_flatline": False,
            "is_fluctuating": False,
            "has_24h_dip": False,
            "severity": 0,
            "max_drop_pct": 0.0,
            "recent_drop_pct": 0.0,
            "flap_swings": 0,
            "recent_swings": 0,
            "spike_pct": 0.0,
            "badge_text": "NO DATA",
            "events": [],
            "summary_text": "No RRD Data",
        }

    # Drop trailing in-progress RRD bucket if it is unpolled/partial (e.g. 0 or sudden single-bucket >70% cliff at the very last row)
    if len(points) >= 6:
        last_in, last_out = points[-1][2], points[-1][3]
        prev_in, prev_out = points[-2][2], points[-2][3]
        if (
            (prev_in > 500_000.0 and last_in < prev_in * 0.25)
            or (prev_out > 500_000.0 and last_out < prev_out * 0.25)
        ):
            points = points[:-1]

    cur_in = points[-1][2]
    cur_out = points[-1][3]
    last_ep = points[-1][0]
    cutoff_24h = last_ep - 86400

    # Use 24h slice for 24h Avg / 24h Peak display metrics, while keeping full 3-4 day points for same-hour baseline
    pts_24h = [p for p in points if p[0] >= cutoff_24h]
    if len(pts_24h) < 6:
        pts_24h = points

    in_vals = [p[2] for p in pts_24h]
    out_vals = [p[3] for p in pts_24h]
    peak_vals = [max(p[2], p[3]) for p in pts_24h]
    all_peak_vals = [max(p[2], p[3]) for p in points]

    avg_in = sum(in_vals) / len(in_vals)
    avg_out = sum(out_vals) / len(out_vals)
    avg_peak = sum(peak_vals) / len(peak_vals)
    max_peak = max(peak_vals)
    max_peak_4d = max(all_peak_vals)
    cur_peak = max(cur_in, cur_out)

    # Calculate Same-Time-of-Day Historical Baseline from past 3-4 days (within +/- 45 mins of current clock time on previous days)
    same_hour_vals = []
    for p in points:
        age_sec = last_ep - p[0]
        if age_sec < 18 * 3600:
            continue
        rem = age_sec % 86400
        if rem <= 2700 or rem >= (86400 - 2700):
            same_hour_vals.append(max(p[2], p[3]))
    same_hour_expected = (sum(same_hour_vals) / len(same_hour_vals)) if same_hour_vals else max_peak

    MIN_ACTIVE_BPS = 5_000_000.0  # 5 Mbps minimum active traffic (links must carry real Mbps/Gbps data to trigger a down alert)

    events = []
    is_flatline = False
    has_proper_dip = False
    is_huge_dip = False
    drop_epoch = 0
    max_drop_pct = 0.0
    recent_drop_pct = 0.0

    # 1. COMPLETELY DOWN / DEAD LINK DETECTION (Strict NOC Rule):
    #    Only flag as a RED LIVE ISSUE if the link actually carried real Mbps/Gbps traffic (>= 5 Mbps peak in 24h / 4d)
    #    AND has now completely collapsed (near 0 bps / < 5% of peak & < 15% of same-hour historical traffic).
    #    Normal day/night traffic lowers (where traffic is simply lower at night but still flowing normally) are NOT flagged!
    ref_peak = max(max_peak, max_peak_4d)
    dead_thr = min(max(1_000_000.0, ref_peak * 0.05), max(2_000_000.0, same_hour_expected * 0.15))
    last2_peak = max(all_peak_vals[-2:]) if len(all_peak_vals) >= 2 else cur_peak

    if ref_peak >= MIN_ACTIVE_BPS and last2_peak < dead_thr:
        is_flatline = True
        has_proper_dip = True
        is_huge_dip = True
        k = len(points) - 1
        while k > 0 and all_peak_vals[k - 1] < dead_thr:
            k -= 1
        drop_epoch = int(points[k][0])
        base_ref = max(same_hour_expected, ref_peak)
        recent_drop_pct = min(100.0, max(85.0, ((base_ref - cur_peak) / max(1.0, base_ref)) * 100.0))
        max_drop_pct = recent_drop_pct
        dead_mins = max(5, int((points[-1][0] - points[k][0]) / 60) + 5)
        dur_txt = f"{dead_mins // 60}h {dead_mins % 60}m" if dead_mins >= 60 else f"{dead_mins}m"
        events.append({
            "level": "crit",
            "text": f"LINK DOWN / TRAFFIC COLLAPSED since {points[k][1]} ({dur_txt}) — Now: {_fmt_bps(cur_peak)} (Expected / Peak: {_fmt_bps(ref_peak)})",
        })
    elif ref_peak >= 20_000_000.0 and same_hour_expected >= 15_000_000.0:
        # 2. SEVERE CRASH (>= 80% collapse compared to BOTH recent 30m baseline AND 3-4 day same-hour baseline):
        #    Catches links where one main carrier inside a trunk completely died (e.g. 500 Mbps -> 20 Mbps)
        #    while still ignoring normal night-time low traffic (because night-time traffic matches same_hour_expected).
        win = 6
        if len(pts_24h) >= win + 2:
            prev_base = sum(peak_vals[-win - 2:-2]) / win
            cur_avg2 = (peak_vals[-1] + peak_vals[-2]) / 2.0
            expected_now = min(prev_base, same_hour_expected)
            if expected_now >= 15_000_000.0 and cur_avg2 < expected_now * 0.20:
                dpct = ((expected_now - cur_avg2) / expected_now) * 100.0
                has_proper_dip = True
                is_huge_dip = True
                recent_drop_pct = dpct
                max_drop_pct = dpct
                drop_epoch = int(pts_24h[-2][0])
                events.append({
                    "level": "crit",
                    "text": f"SEVERE TRAFFIC COLLAPSE -{dpct:.0f}% ({_fmt_bps(expected_now)} -> {_fmt_bps(cur_avg2)} at {pts_24h[-2][1]})",
                })

    # 3. Record earlier 24h complete drops (already recovered now) ONLY in the 'Earlier 24h Dips' tab (NOT as a Live Issue)
    has_24h_dip = False
    if not events and ref_peak >= MIN_ACTIVE_BPS and len(pts_24h) >= 8:
        best_hist = None
        for i in range(6, len(pts_24h) - 2):
            b_slice = peak_vals[i - 6:i]
            b_avg = sum(b_slice) / 6.0
            if b_avg < max(10_000_000.0, ref_peak * 0.25):
                continue
            c_v = (peak_vals[i] + peak_vals[i + 1]) / 2.0
            if c_v < max(1_000_000.0, b_avg * 0.15):
                dpct = ((b_avg - c_v) / b_avg) * 100.0
                if dpct > max_drop_pct:
                    max_drop_pct = dpct
                    best_hist = (dpct, b_avg, c_v, pts_24h[i][1])
        if best_hist:
            has_24h_dip = True
            dpct, b_v, c_v, hm_s = best_hist
            events.append({
                "level": "info",
                "text": f"Earlier 24h Outage -{dpct:.0f}% ({_fmt_bps(b_v)} -> {_fmt_bps(c_v)} at {hm_s}, Recovered)",
            })

    # Live Alert ONLY when the link is actually DOWN / Collapsed right now
    raw_fluctuating = bool(is_flatline or has_proper_dip)
    spike_pct = 0.0
    flap_swings = 0
    recent_swings = 0

    if is_flatline:
        severity = 3
        badge_text = "DOWN / DEAD"
    elif has_proper_dip:
        severity = 3
        badge_text = f"DOWN -{recent_drop_pct:.0f}%"
    elif has_24h_dip:
        severity = 1
        badge_text = f"24H OUTAGE (RECOVERED)"
    else:
        severity = 0
        badge_text = "SMOOTH"

    return {
        "local_graph_id": gid,
        "title": title,
        "branch": branch,
        "tree": tree_name,
        "priority_tier": priority_tier,
        "has_proper_dip": has_proper_dip,
        "is_huge_dip": is_huge_dip,
        "drop_epoch": drop_epoch,
        "graph_url": graph_page_url,
        "cur_in_str": _fmt_bps(cur_in),
        "cur_out_str": _fmt_bps(cur_out),
        "avg_str": f"In {_fmt_bps(avg_in)} / Out {_fmt_bps(avg_out)}",
        "max_str": _fmt_bps(max_peak),
        "peak_bps": round(max_peak, 1),
        "cur_bps": round(cur_peak, 1),
        "is_flatline": is_flatline,
        "is_fluctuating": raw_fluctuating,
        "_raw_fluctuating": raw_fluctuating,
        "is_ignored": False,
        "auto_shown_huge_dip": False,
        "has_24h_dip": has_24h_dip,
        "severity": severity,
        "max_drop_pct": round(max_drop_pct, 1),
        "recent_drop_pct": round(recent_drop_pct, 1),
        "flap_swings": flap_swings,
        "recent_swings": recent_swings,
        "spike_pct": round(spike_pct, 1),
        "badge_text": badge_text,
        "events": events,
        "summary_text": " | ".join(e["text"] for e in events) if events else "Smooth 24h Traffic",
    }


def get_cacti_fluctuations_data(force=False):
    global _cacti_cache, latest_cacti_summary
    now = time.time()
    with _cacti_lock:
        if not force and _cacti_cache[1] is not None and (now - _cacti_cache[0]) < _CACTI_CACHE_TTL:
            return _cacti_cache[1]

        sess, base, tree_url, err = _ensure_cacti_session(force_login=force)
        if err or sess is None:
            return {"ok": False, "error": err or "Cacti connection failed", "tree_url": tree_url}

        raw_graphs = _discover_cacti_tree_graphs(sess, base, tree_url)
        if not raw_graphs:
            # Retry with forced re-login once in case session expired
            sess, base, tree_url, err = _ensure_cacti_session(force_login=True)
            if err or sess is None:
                return {"ok": False, "error": err or "Cacti login required", "tree_url": tree_url}
            raw_graphs = _discover_cacti_tree_graphs(sess, base, tree_url)

        if not raw_graphs:
            return {
                "ok": False,
                "error": "No graphs found in Cacti tree (tree_anchor-2) — please verify credentials in cacti_credentials.txt.",
                "tree_url": tree_url,
            }

        now_epoch = int(time.time())
        analyzed = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_analyze_single_cacti_graph, sess, base, gm, now_epoch) for gm in raw_graphs]
            for fut in concurrent.futures.as_completed(futs):
                try:
                    analyzed.append(fut.result())
                except Exception:
                    pass

        checked_str = datetime.now().strftime("%H:%M:%S")
        res = _apply_cacti_ignored_and_rebuild_summary(analyzed, tree_url, checked_str, now_epoch)
        _cacti_cache = (time.time(), res)
        return res


def fetch_cacti_graph_image(gid, large=False):
    """Proxies the 24-hour graph image from Cacti using the authenticated session so the browser
    never gets blocked by Cacti login cookies."""
    if not str(gid).isdigit():
        return None, "image/png"
    sess, base, _, err = _ensure_cacti_session(force_login=False)
    if err or sess is None:
        return None, "image/png"
    w, h = (740, 210) if large else (540, 145)
    img_url = f"{base}/graph_image.php?local_graph_id={int(gid)}&rra_id=0&graph_width={w}&graph_height={h}"
    try:
        r = sess.get(img_url, timeout=15)
        ctype = r.headers.get("Content-Type", "image/png")
        if r.status_code == 200 and r.content and ("image" in ctype.lower() or "svg" in ctype.lower()):
            return r.content, ctype
    except Exception:
        pass
    return None, "image/png"


def cacti_monitor_loop():
    """Background daemon that scans Cacti 24h graphs every 3 minutes so fluctuation badges
    appear automatically on the main dashboard without any UI lag."""
    first_poll_done.wait(timeout=30)
    time.sleep(3)
    while True:
        try:
            get_cacti_fluctuations_data(force=False)
        except Exception:
            pass
        time.sleep(180)
