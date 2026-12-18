@echo off
REM Share the FSL tracker dashboard with a read-only link (no install needed
REM for viewers; the link works from anywhere until this window is closed).
REM Automatically copies the generated trycloudflare.com link to the clipboard.
REM Requires the tracker to be running (windows\start_tracker.bat).
cd /d "%~dp0"
echo ============================================
echo  FSL Tracker - share link
echo ============================================
echo A temporary public link will appear below and be copied to your clipboard.
echo Anyone with it can VIEW the dashboard (read-only).
echo The link stops working when you close this window.
echo.
powershell -NoProfile -Command "$copied = $false; & '.\tools\cloudflared.exe' tunnel --url http://127.0.0.1:8787 --no-autoupdate 2>&1 | ForEach-Object { $line = [string]$_; Write-Output $line; if (-not $copied -and $line -match 'https://[a-z0-9][a-z0-9-]*\.trycloudflare\.com') { $url = $Matches[0]; Set-Clipboard -Value $url; $copied = $true; Write-Host ('>>> Auto-copied share link to clipboard: ' + $url) -ForegroundColor Green } }"
