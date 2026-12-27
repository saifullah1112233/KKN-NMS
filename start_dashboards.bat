@echo off
title Quick Panel — Auto Launcher
cd /d "%~dp0"

:: ============================================================================
:: 1. Windows Startup Registration (Auto-Setup on first run)
::    Jab aap is file ko ek dafa double-click karenge, ye Windows Startup folder
::    mein apna link khud bana legi taake PC on hote hi ye khud chal jaye.
:: ============================================================================
set "STARTUP_DIR=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "STARTUP_SCRIPT=%STARTUP_DIR%\QuickPanel_AutoStart.cmd"

if not exist "%STARTUP_SCRIPT%" (
    echo [Setup] Windows Auto-Startup enable kiya ja raha hai...
    (
        echo @echo off
        echo cd /d "%~dp0"
        echo call "%~dp0start_dashboards.bat" --boot
    ) > "%STARTUP_SCRIPT%"
    echo [OK] Ab jab bhi PC on hoga, ye dashboards khud-ba-khud start ho jayenge!
    echo.
)

:: Agar PC abhi boot hua hai (--boot), to 8 seconds wait karo taake LAN/Wi-Fi connect ho jaye
if "%~1"=="--boot" (
    echo [Boot] Network connection ready hone ka wait ho raha hai (8s)...
    timeout /t 8 /nobreak >nul
)

:: ============================================================================
:: 2. Start Orion DOWN + POPs Explorer Dashboard (Port 8765)
:: ============================================================================
netstat -ano | findstr /R /C:":8765 .*LISTENING" >nul 2>&1
if %errorlevel%==0 (
    echo [Skip] Orion Dashboard pehle se chal raha hai (Port 8765).
) else (
    echo [Start] Starting Orion Dashboard (http://localhost:8765/)...
    start "Orion Dashboard (8765)" /min python "%~dp0orion_dashboard.py"
    timeout /t 2 /nobreak >nul
)

:: ============================================================================
:: 3. Start Syslog Live Dashboard (Port 8766)
:: ============================================================================
netstat -ano | findstr /R /C:":8766 .*LISTENING" >nul 2>&1
if %errorlevel%==0 (
    echo [Skip] Syslog Dashboard pehle se chal raha hai (Port 8766).
) else (
    echo [Start] Starting Syslog Live Dashboard (http://localhost:8766/)...
    start "Syslog Dashboard (8766)" /min python "%~dp0syslog_dashboard.py"
    timeout /t 2 /nobreak >nul
)

:: ============================================================================
:: 4. Start Port Signal Checker (Port 8767)
:: ============================================================================
netstat -ano | findstr /R /C:":8767 .*LISTENING" >nul 2>&1
if %errorlevel%==0 (
    echo [Skip] Port Signal Checker pehle se chal raha hai (Port 8767).
) else (
    echo [Start] Starting Port Signal Checker (http://localhost:8767/)...
    start "Port Signal Checker (8767)" /min python "%~dp0port_signal_checker.py"
)

echo.
echo [Done] Tamam dashboards launch ho chuke hain!
timeout /t 3 /nobreak >nul
exit
