@echo off
setlocal
cd /d "%~dp0"

REM Entry modes:
REM   (none)      double-click: relaunch self as a HIDDEN process, then exit
REM   __hidden__  the relaunched hidden instance (normal path, no console window)
REM   debug       run visibly in the current console (troubleshooting)
set "MODE="
if /i "%~1"=="debug"      set "MODE=debug"
if /i "%~1"=="__hidden__" set "MODE=hidden"
if defined MODE goto :main

>"%TEMP%\netease_music_hide_launch.vbs" echo CreateObject("WScript.Shell").Run """%~f0"" __hidden__", 0, False
wscript "%TEMP%\netease_music_hide_launch.vbs" >nul 2>nul && exit /b 0
set "MODE=debug"

:main
set "LOGFILE=%TEMP%\netease_music_launcher.log"

set "PYEXE="
where py >nul 2>nul && set "PYEXE=py"
if not defined PYEXE where python >nul 2>nul && set "PYEXE=python"
if not defined PYEXE (
    if "%MODE%"=="hidden" (
        powershell -NoProfile -Command "Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.MessageBox]::Show('Python 3.10+ not found. Please install Python 3.10+ and check Add to PATH.', 'NetEase Music Publisher') | Out-Null"
    ) else (
        echo [ERROR] Python 3.10+ not found. Install Python 3.10+ and check "Add to PATH".
        pause
    )
    exit /b 1
)

%PYEXE% -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if errorlevel 1 (
    if "%MODE%"=="hidden" (
        powershell -NoProfile -Command "Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.MessageBox]::Show('Python 3.10 or newer is required.', 'NetEase Music Publisher') | Out-Null"
    ) else (
        echo [ERROR] Python 3.10 or newer is required.
        pause
    )
    exit /b 1
)

%PYEXE% -m pip show playwright >nul 2>nul
if errorlevel 1 (
    if "%MODE%"=="hidden" (
        start "NetEase Music - installing dependencies" /wait cmd /c "echo [INFO] Installing Python dependencies... & %PYEXE% -m pip install -r requirements.txt"
    ) else (
        echo [INFO] Installing Python dependencies...
        %PYEXE% -m pip install -r requirements.txt
    )
)

REM Verify browser engine by actually launching headless Chromium once
%PYEXE% -c "from playwright.sync_api import sync_playwright; p=sync_playwright().start(); b=p.chromium.launch(headless=True); b.close(); p.stop()" >nul 2>nul
if errorlevel 1 (
    if "%MODE%"=="hidden" (
        start "NetEase Music - installing Chromium" /wait cmd /c "echo [INFO] Installing Chromium engine... & %PYEXE% -m playwright install chromium || pause"
    ) else (
        echo [INFO] Installing Chromium engine...
        %PYEXE% -m playwright install chromium
    )
)

if "%MODE%"=="hidden" (
    %PYEXE% netease_gui.py >"%LOGFILE%" 2>&1
) else (
    %PYEXE% netease_gui.py
)
set "EXITCODE=%errorlevel%"

if %EXITCODE% neq 0 (
    if "%MODE%"=="hidden" (
        >>"%LOGFILE%" echo.
        >>"%LOGFILE%" echo [Program exited abnormally, code %EXITCODE%]
        start "" notepad "%LOGFILE%"
    ) else (
        echo.
        echo [Program exited abnormally, code %EXITCODE%]
        pause
    )
)
exit /b %EXITCODE%
