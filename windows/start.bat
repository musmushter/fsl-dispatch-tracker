@echo off
REM FSL Dispatch Tracker — one-click Windows launcher (parity with linux/start.sh).
REM   1. Console browser (Chrome :9222 with session persistence)
REM   2. Dispatch console tab (reuses existing, tidies duplicates, ticks Remember me on login)
REM   3. Tracker (tracker.py on :8787; pass --fg to run in this window)
REM   4. Dashboard tab (auto-opened in that same Chrome window)
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
set "RC=%errorlevel%"
if not "%RC%"=="0" (
    echo.
    pause
)
exit /b %RC%
