# KKN-NMS — Network Monitoring System Dashboard

A unified, self-hosted **Network Operations Center (NOC)** dashboard built on **Python**, **SolarWinds Orion (SWIS API)**, **Juniper NETCONF**, **Cacti**, **Huawei U2000 GPON OLT**, **Syslog**, **ICMP Wireless Monitoring**, and **WhatsApp Web (CDP) Alerts** — with a **mobile-first responsive UI**, **PWA support**, **gzip compression**, and **session-based login authentication**.

---

## Features

- **Orion DOWN-Only Monitor (`orion_dashboard.py` — Port `8765`)**
  - Pulls live map membership (`CORE1`, `DR & IQ RING`, `GR-RING`) from the Orion web console and authoritative status / down-since timestamps from the **SWIS API**.
  - **Syslog Fast-Notify** thread detects DOWN events faster than SNMP polling.
  - **Flap Damping** prevents notification spam on rapidly bouncing ports.
  - **Continuous Infra / WAPDA Alarm** (`infra_alarm.wav` + Windows `winsound`) with one-click Silence.
  - **Incident Notes & Permanent UP/Flap History Archive** (`up_history_archive.json`) with Excel (`.xlsx`) and HTML export.
- **POPs & Ports Explorer + Optical SFP Diagnostics (`juniper_switch.py`)**
  - On-demand **Tx / Rx / Threshold** optical power checks on Juniper switches via NETCONF.
  - Syncs exact `Last flapped` timestamps directly from switches.
- **INFRA Ports & Optical Signal Monitor (`infra_ports.py`)**
  - Scans Juniper switches (`ACX710`, `EX2300`, `EX3300`, etc.) for `INFRA` / `METRO` / `UPLINK` descriptions, live optical power, and auto-exports Excel reports to `infra_signal_reports/`.
- **Cacti Live Traffic Anomaly Radar (`cacti_radar.py`)**
  - Monitors trunk fluctuations, proxies live graph images, and supports an ignore list (`cacti_ignored_graphs.json`).
- **Huawei U2000 GPON OLT Monitor (`u2000_olt.py` + `u2000_tl1_query.js`)**
  - Tracks GPON OLT clients via TL1 (powered by Node.js) with Online/Offline status and recovery logging.
- **Wireless Clients ICMP Monitor (`wireless_monitor.py`)**
  - Live AP + ST ping sweeps with fault classification and web-based Add / Edit / Remove / CSV Import.
- **WAPDA WhatsApp Auto-Notifier (`whatsapp_notifier.py`)**
  - Sends DOWN, hourly reminder, and RESTORED alerts to a WhatsApp group using a pure-Python **Chrome DevTools Protocol (CDP)** driver (no Selenium/Playwright needed).
- **Mobile-First Responsive UI & PWA (`dashboard_ui.html`, `manifest.json`, `icon.svg`)**
  - Fixed mobile bottom navigation bar with live alert badges, slide-up modal sheets, sticky glass-blur toolbar, dark/light theme, and **Add to Home Screen** support.
  - **Gzip compression** (~78% smaller HTML/JSON payloads) and **non-overlapping resilient polling** for smooth use over mobile data / Tailscale relays.
- **Session Login Authentication (Optional, Recommended)**
  - Protects the dashboard and all API endpoints with a salted **PBKDF2-SHA256** password hash (`dashboard_credentials.txt`), `HttpOnly; SameSite=Lax` cookies, brute-force rate limiting, `/login`, and `/logout`.
- **Standalone Utilities**
  - `syslog_dashboard.py` (Port `8766`) — Live Syslog dashboard.
  - `port_signal_checker.py` (Port `8767`) — Dedicated port signal checker.
  - `check_power_ports.py` — Scans all Juniper switches (`ACX710`, `EX2300`, `EX3300`, etc.) for `POWER` descriptions (including `em0`, `me0`, `fxp0`, `ge-*`, `xe-*`) and exports `power_ports_report.xlsx` + `power_ports_report.csv`.

---

## Project Structure

| File | Purpose |
|---|---|
| `orion_dashboard.py` | Main web server (`8765`), Orion SWIS poller, auth, gzip, background threads |
| `dashboard_ui.html` | Single-page desktop + mobile responsive UI |
| `manifest.json`, `icon.svg` | PWA manifest and app icon for mobile **Add to Home Screen** |
| `juniper_switch.py` | Juniper NETCONF helper, POPs & Ports Explorer, SFP signal check |
| `infra_ports.py` | INFRA/METRO/UPLINK optical signal scanner & Excel exporter |
| `cacti_radar.py` | Cacti traffic anomaly radar & graph proxy |
| `u2000_olt.py`, `u2000_tl1_query.js` | Huawei U2000 GPON OLT client monitor (uses Node.js TL1 script) |
| `wireless_monitor.py` | AP + ST ICMP wireless client monitor |
| `whatsapp_notifier.py` | WhatsApp Web auto-notifier via Chrome/Edge CDP (port `9229`) |
| `syslog_dashboard.py` | Standalone live Syslog web dashboard (`8766`) |
| `port_signal_checker.py` | Standalone port signal checker (`8767`) |
| `check_power_ports.py` | Standalone Juniper `POWER` description & port scanner (`em0` vs other ports) |
| `start_dashboards.bat` | Launches all 3 dashboards (`8765`, `8766`, `8767`) & enables Windows Startup |
| `infra_alarm.wav` | Continuous alarm audio for infra/WAPDA down events |

---

## Requirements (New PC Setup)

### Software
1. **OS:** Windows 10 / 11 recommended *(for `winotify` toast notifications, `winsound` alarms, and `start_dashboards.bat`)*.
2. **Python:** `3.10+` (`3.13` tested) — make sure **Add Python to PATH** is checked during install.
3. **Node.js (LTS):** Required for `u2000_tl1_query.js` (Huawei U2000 TL1 OLT monitor).
   ```powershell
   winget install --id OpenJS.NodeJS.LTS -e
   ```
4. **Google Chrome or Microsoft Edge:** Required only if using the WhatsApp Auto-Notifier.
5. **Git** *(optional, for pulling updates)*:
   ```powershell
   winget install --id Git.Git -e
   ```

### Python Packages
`orion_dashboard.py` **automatically checks and installs** missing packages on first run (internet required once):
- `requests`
- `beautifulsoup4`
- `winotify`
- `paramiko`
- `junos-eznc`
- `openpyxl`

To install them manually instead:
```powershell
python -m pip install requests beautifulsoup4 winotify paramiko junos-eznc openpyxl
```

### Network Access
The host PC must have LAN/VPN reachability to your internal NMS targets:
- SolarWinds Orion Web & SWIS API (`17778/tcp`)
- Juniper POP switches (NETCONF / SSH)
- Syslog server *(optional)*
- Cacti server *(optional)*
- Huawei U2000 TL1 server *(optional)*

---

## Installation & Quick Start (New PC)

### 1. Clone the Repository
```powershell
git clone https://github.com/saifullah1112233/KKN-NMS.git
cd KKN-NMS
```

### 2. Create Required Credential Files
All `*_credentials.txt` files are excluded by `.gitignore` and **must never be committed to Git**. Create them inside the project folder using the formats below:

**`orion_credentials.txt`** *(required for `orion_dashboard.py`)*
```ini
username=<ORION_USERNAME>
password=<ORION_PASSWORD>
```

**`switch_credentials.txt`** *(optional — for SFP signals, INFRA ports, `check_power_ports.py`)*
```ini
username=<SWITCH_USERNAME>
password=<SWITCH_PASSWORD>
```

**`syslog_credentials.txt`** *(optional — for Syslog fast-notify & `syslog_dashboard.py`)*
```ini
host=<SYSLOG_HOST_OR_IP>
port=<SYSLOG_SSH_PORT>
username=<SYSLOG_USERNAME>
password=<SYSLOG_PASSWORD>
```

**`cacti_credentials.txt`** *(optional — for Cacti Traffic Radar)*
```ini
username=<CACTI_USERNAME>
password=<CACTI_PASSWORD>
tree_url=<CACTI_TREE_VIEW_URL>
```

**`u2000_credentials.txt`** *(optional — for Huawei U2000 GPON OLT monitor)*
```ini
host=<U2000_TL1_HOST>
port=<U2000_TL1_PORT>
username=<U2000_USERNAME>
password=<U2000_PASSWORD>
```

### 3. Enable Dashboard Login Protection (Recommended)
Creates a gitignored **`dashboard_credentials.txt`** with a salted **PBKDF2-SHA256** hash:
```powershell
python orion_dashboard.py --set-auth
```
*(Run the same command anytime to change the username or password.)*

### 4. Start the Dashboard
```powershell
python orion_dashboard.py
```
Open **`http://localhost:8765/`** in your browser.

To launch all three dashboards together (`8765`, `8766`, `8767`):
```bat
start_dashboards.bat
```

### 5. Run the Standalone POWER Port Checker
Scans all Juniper switches (`ACX710`, `EX2300`, `EX3300`, etc.) for interfaces whose description matches `POWER` (default) and outputs a console table plus **`power_ports_report.xlsx`** and **`power_ports_report.csv`**:
```powershell
python check_power_ports.py
python check_power_ports.py --keyword "power|wapda" --workers 12
```

---

## Mobile & Remote Access (LAN + Tailscale)

### Option A: Same Office Wi-Fi / LAN
1. Find the PC's LAN IP (`ipconfig` → IPv4 Address).
2. Allow TCP port **`8765`** in Windows Firewall *(Administrator PowerShell)*:
   ```powershell
   New-NetFirewallRule -DisplayName "Orion Dashboard 8765" -Direction Inbound -Protocol TCP -LocalPort 8765 -Profile Any -RemoteAddress 192.168.0.0/16 -Action Allow
   ```
3. Open `http://<PC_LAN_IP>:8765/` on your phone and tap **Add to Home Screen** (PWA).

### Option B: Outside the Network (4G/5G — Recommended: Tailscale)
> Do **not** port-forward `8765` directly to the public internet.

1. Install **Tailscale** on the PC (`winget install --id Tailscale.Tailscale -e`) and sign in.
2. Allow the Tailscale subnet in Windows Firewall *(Administrator PowerShell)*:
   ```powershell
   New-NetFirewallRule -DisplayName "Orion Dashboard Tailscale" -Direction Inbound -Protocol TCP -LocalPort 8765 -Profile Any -RemoteAddress 100.64.0.0/10 -Action Allow
   ```
3. Check the PC's Tailscale IP (`tailscale ip -4`).
4. Install **Tailscale** on Android/iOS, sign in with the **same account**, turn VPN ON, and open:
   ```text
   http://<PC_TAILSCALE_IP>:8765/
   ```
5. *(Optional — Remote SecureCRT VPN)* To route laptop traffic through the office PC's IP, run:
   ```powershell
   tailscale set --advertise-exit-node
   ```
   Then approve **Use as exit node** in **Tailscale Admin Console → Machines → Edit route settings**.

---

## Auto-Start on Windows Boot (Works When Locked / Logged Out)

1. Set Tailscale to stay connected before login:
   ```powershell
   tailscale set --unattended
   ```
   *(And disable key expiry for the host PC in the Tailscale Admin Console.)*
2. Set Windows Power Settings → **Sleep = Never** *(turning the monitor off is fine)*.
3. Register a Windows Scheduled Task *(Administrator PowerShell — update paths for your PC)*:
   ```powershell
   $workDir   = "C:\path\to\KKN-NMS"
   $pythonExe = (Get-Command python).Source
   $cmdArgs   = "/c cd /d `"$workDir`" && `"$pythonExe`" -u `"$workDir\orion_dashboard.py`" >> `"$workDir\orion_autostart.log`" 2>&1"

   $action   = New-ScheduledTaskAction -Execute "cmd.exe" -Argument $cmdArgs -WorkingDirectory $workDir
   $trigger  = New-ScheduledTaskTrigger -AtStartup
   $trigger.Delay = "PT20S"
   $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
                 -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 `
                 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew

   Register-ScheduledTask -TaskName "Orion Dashboard Auto Start" `
     -Action $action -Trigger $trigger -Settings $settings -User "SYSTEM" -RunLevel Highest -Force
   ```
4. *(Optional)* In BIOS, enable **Restore on AC Power Loss → Power On** so the PC boots back up automatically after a power outage.

> Note: The dashboard stops only if the PC is powered off, asleep/hibernating, or loses network connectivity. To run 24/7 while your main PC is off, host the project on an always-on UPS-backed mini-PC or office VM.

---

## Security Best Practices

- Never commit `*_credentials.txt` or `whatsapp_chrome_profile/` (already in `.gitignore`).
- Always enable `--set-auth` login protection when accessing the dashboard from mobile or remote networks.
- Enable **2FA (2-Step Verification)** on your Tailscale / Google account, especially if using an **Exit Node**.
- Avoid committing generated reports (`*.xlsx`, `*.csv`) containing internal switch IPs to a public repository.

---

## Troubleshooting

- **Interactive prompt (`Orion username:` / `Orion password:`) on startup:** `orion_credentials.txt` is missing or empty.
- **Dashboard unreachable from mobile on LAN:** Verify the Windows Firewall rule for TCP port `8765` exists and matches your network profile/subnet.
- **Mobile shows `Reconnecting...` / slow loads on 4G/5G:** Make sure you are using the latest `orion_dashboard.py` (gzip enabled) and always use the Tailscale IP (`100.x.x.x:8765`) instead of the office LAN IP on mobile data.
- **Port `8765` already in use:** Another instance of `orion_dashboard.py` is already running — stop it first or check `Get-NetTCPConnection -LocalPort 8765`.
- **Node.js not found after installing:** Open a new PowerShell/CMD window so `PATH` refreshes.
- **U2000 OLT or WhatsApp monitor fails:** Confirm `u2000_credentials.txt` / Node.js (for U2000) or Google Chrome/Edge + QR login inside **WAPDA WhatsApp** modal (for WhatsApp).
