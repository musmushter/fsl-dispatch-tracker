@echo off
REM this script lives in windows\; cd to the repo root one level up, where
REM tracker.py and the runtime files live
cd /d "%~dp0.."
echo ============================================
echo  FSL TRACKER - DIAGNOSTIC RUN
echo  (this window stays open; copy ALL its text - or send diagnose_log.txt)
echo ============================================
echo.
echo [1] Python check:
set PYEXE=
py -3 --version 2>nul && set PYEXE=py -3
if not defined PYEXE for /f "tokens=*" %%P in ('where python 2^>nul') do if not defined PYEXE if /i not "%%P"=="%LOCALAPPDATA%\Microsoft\WindowsApps\python.exe" set "PYEXE=%%P"
if not defined PYEXE for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python31*") do if exist "%%D\python.exe" set "PYEXE=%%D\python.exe"
if not defined PYEXE (
    echo     FAIL: no Python 3 found. Run SETUP.bat first.
    goto end
)
echo     OK: %PYEXE%
echo.
echo [2] Python packages:
%PYEXE% -c "import websockets; print('    websockets OK', websockets.__version__)" 2>&1
if errorlevel 1 (
    echo     websockets missing - installing now...
    %PYEXE% -m pip install --quiet websockets tzdata
    %PYEXE% -c "import websockets; print('    websockets OK', websockets.__version__)" 2>&1 || (
        echo     FAIL: could not install. Fix manually: %PYEXE% -m pip install websockets tzdata
        goto end
    )
)
%PYEXE% -c "import tzdata; print('    tzdata OK')" 2>&1
if errorlevel 1 (
    echo     FAIL: tzdata missing. Fix: %PYEXE% -m pip install tzdata
    goto end
)
echo.
echo [3] Files:
if not exist tracker.py (echo     FAIL: tracker.py missing in %cd% & goto end)
echo     tracker.py found in %cd%
echo.
echo [3b] Console Chrome (debug port 9222):
powershell -NoProfile -Command "try { (Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 'http://127.0.0.1:9222/json/version').StatusCode | Out-Null; Write-Host '    OK: Chrome debug port reachable' } catch { Write-Host '    NOT REACHABLE - run windows\start.bat first (it launches Chrome + console + tracker + dashboard)' }"
echo.
echo [4] Starting tracker IN THIS WINDOW (errors will show here):
echo ------------------------------------------------------------
%PYEXE% tracker.py
echo -----------------------------------------------------------
echo [5] Tracker exited with code %errorlevel%.
:end
(echo ===== DIAGNOSE RUN %date% %time% & echo.) > diagnose_log.txt
echo.
echo Copy this whole window (right-click title bar -> Edit -> Select All, Enter),
echo and send it back.
pause
