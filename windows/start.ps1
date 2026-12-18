<#
.SYNOPSIS
  FSL Dispatch Tracker — one command to bring everything up on Windows.
  Windows counterpart of linux/start.sh — identical 4-step idempotent flow:
    1. Console browser: uses the one already listening on :9222, else launches it
    2. Dispatch console: uses the tab already open, else opens it
    3. Tracker: uses the one already serving :8787, else starts it
    4. Dashboard: opens as a tab in that same browser

  Idempotent by design — run it as often as you like. It never starts a second
  browser, never opens a duplicate console tab, and never restarts a tracker
  that is already serving.

  Pass -f / --fg / --foreground to run tracker.py in THIS terminal window
  (Ctrl-C or closing the window stops the tracker).
#>
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

$ErrorActionPreference = "Continue"
$dir = $PSScriptRoot
if (-not $dir) { $dir = Split-Path -Parent $MyInvocation.MyCommand.Path }
$root = Split-Path -Parent $dir
Set-Location $root

$CDP_PORT    = 9222
$DASH_PORT   = 8787
$PROFILE     = Join-Path $root "console_profile"
$CONSOLE_URL = "https://aaa-ace.my.site.com/ACEContractorCommunity/s/dispatch-console"
$DASH_URL    = "http://127.0.0.1:$DASH_PORT/dashboard.html"

$FG = $false
if ($ExtraArgs) {
    foreach ($a in $ExtraArgs) {
        if ($a -in @("-f", "--fg", "--foreground", "-fg")) { $FG = $true }
    }
}

function Say($msg) { Write-Host "   $msg" }
function Fail([string]$title, [string[]]$hints) {
    Write-Host ""
    Write-Host "ERROR: $title" -ForegroundColor Red
    foreach ($h in $hints) { Write-Host "   $h" }
    Write-Host ""
    exit 1
}

function Test-CdpUp {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:$CDP_PORT/json/version" -ErrorAction Stop
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}

function Test-DashUp {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 $DASH_URL -ErrorAction Stop
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}

function Get-Pages {
    try {
        $res = Invoke-RestMethod -TimeoutSec 4 "http://127.0.0.1:$CDP_PORT/json/list" -ErrorAction Stop
        if ($null -eq $res) { return @() }
        return @($res | Where-Object { $_.type -eq "page" })
    } catch { return @() }
}

function Open-CdpTab([string]$url) {
    $enc = [Uri]::EscapeUriString($url)
    $endpoint = "http://127.0.0.1:$CDP_PORT/json/new?$enc"
    try {
        Invoke-RestMethod -Method Put -TimeoutSec 8 $endpoint -ErrorAction Stop | Out-Null
        return $true
    } catch {
        # Older Chrome builds accept GET on /json/new
        try {
            Invoke-RestMethod -Method Get -TimeoutSec 8 $endpoint -ErrorAction Stop | Out-Null
            return $true
        } catch {
            return $false
        }
    }
}

function Close-CdpTab([string]$id) {
    if (-not $id) { return $false }
    try {
        Invoke-WebRequest -UseBasicParsing -TimeoutSec 4 "http://127.0.0.1:$CDP_PORT/json/close/$id" -ErrorAction Stop | Out-Null
        return $true
    } catch { return $false }
}

function Activate-CdpTab([string]$id) {
    if (-not $id) { return $false }
    try {
        Invoke-WebRequest -UseBasicParsing -TimeoutSec 4 "http://127.0.0.1:$CDP_PORT/json/activate/$id" -ErrorAction Stop | Out-Null
        return $true
    } catch { return $false }
}

function Find-Python {
    $venvPy = Join-Path $root ".venv\Scripts\python.exe"
    if (Test-Path $venvPy) {
        return @{ exe = $venvPy; arg = $null }
    }
    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        $v = & $pyLauncher.Source -3 --version 2>&1
        if ($v -match "^Python 3") { return @{ exe = $pyLauncher.Source; arg = "-3" } }
    }
    foreach ($c in @("python", "python3")) {
        $g = Get-Command $c -ErrorAction SilentlyContinue
        if ($g -and $g.Source -notlike "*WindowsApps*") {
            $v = & $g.Source --version 2>&1
            if ($v -match "^Python 3") { return @{ exe = $g.Source; arg = $null } }
        }
    }
    $cand = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python" -Filter "python.exe" -Recurse -ErrorAction SilentlyContinue |
            Sort-Object FullName -Descending | Select-Object -First 1
    if ($cand) { return @{ exe = $cand.FullName; arg = $null } }
    return $null
}

function Find-Chrome {
    if ($env:FSL_CHROME -and (Test-Path $env:FSL_CHROME)) { return $env:FSL_CHROME }
    $candidates = @(
        "C:\Program Files\Google\Chrome\Application\chrome.exe",
        "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe",
        "C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
        "$env:LOCALAPPDATA\BraveSoftware\Brave-Browser\Application\brave.exe",
        "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        "C:\Program Files\Microsoft\Edge\Application\msedge.exe"
    )
    foreach ($p in $candidates) {
        if (Test-Path $p) { return $p }
    }
    return $null
}

# Keep you signed in across browser restarts (same pref logic as linux/start.sh).
# Uses Python's json module via stdin so Chrome's case-sensitive Preferences
# keys never trip PowerShell 5.1's case-insensitive ConvertFrom-Json.
# MUST run while the browser is NOT running or Chrome clobbers Preferences on exit.
function Keep-SignedIn($pyInfo) {
    $prefPath = Join-Path $PROFILE "Default\Preferences"
    if (-not (Test-Path $prefPath)) { return }
    if (-not $pyInfo) { return }
    $pyCode = @'
import json, sys
path = sys.argv[1]
try:
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
except Exception:
    sys.exit(0)
changed = False
sess = d.setdefault("session", {})
if sess.get("restore_on_startup") != 1:
    sess["restore_on_startup"] = 1
    changed = True
prof = d.setdefault("profile", {})
if prof.get("exit_type") != "Normal":
    prof["exit_type"] = "Normal"
    changed = True
if changed:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(d, f)
    print("   session persistence enabled (survives browser restarts)")
'@
    try {
        if ($pyInfo.arg) { $pyCode | & $pyInfo.exe $pyInfo.arg - "$prefPath" 2>$null }
        else             { $pyCode | & $pyInfo.exe - "$prefPath" 2>$null }
    } catch {}
}

# Wait for Chrome's session restore to bring the console tab back (max ~5s,
# exits immediately once a console tab appears or tab count stabilizes ~0.6s).
function Wait-ForConsoleTab {
    $prev = -1
    $stable = 0
    for ($i = 0; $i -lt 25; $i++) {
        $pgs = Get-Pages
        if ($pgs | Where-Object { $_.url -like "*dispatch-console*" }) {
            return $true
        }
        $cur = $pgs.Count
        if ($cur -gt 0 -and $cur -eq $prev) {
            $stable++
            if ($stable -ge 3) { return $false }
        } else {
            $stable = 0
        }
        $prev = $cur
        Start-Sleep -Milliseconds 200
    }
    return $false
}

# Keep exactly ONE console tab and drop stale login?ec=302 redirect tabs.
function Tidy-ConsoleTabs {
    $pgs = Get-Pages
    $doomed = @()
    $doomed += @($pgs | Where-Object { $_.url -like "*login?ec=302*" } | ForEach-Object { $_.id })
    $consoles = @($pgs | Where-Object { $_.url -like "*s/dispatch-console*" } | ForEach-Object { $_.id })
    if ($consoles.Count -gt 1) {
        $doomed += $consoles[1..($consoles.Count - 1)]
    }
    foreach ($id in ($doomed | Select-Object -Unique)) {
        if (Close-CdpTab $id) { Say "closed a spare console/login tab" }
    }
}

# Open dashboard in the console browser (idempotent).
function Open-Dashboard([bool]$activateTab = $true) {
    $pgs = Get-Pages
    $existing = $pgs | Where-Object { $_.url -like "*127.0.0.1:$DASH_PORT/dashboard.html*" } | Select-Object -First 1
    if ($existing) {
        Say "dashboard tab already open"
        if ($activateTab) { Activate-CdpTab $existing.id | Out-Null }
    } else {
        if (Open-CdpTab $DASH_URL) {
            Say "opened in the console browser"
        } else {
            Say "could not open the tab via CDP - go to $DASH_URL"
        }
    }
}

# Close leftover blank New Tab once BOTH real tabs (console + dashboard) exist.
function Close-BlankTabs {
    $pgs = Get-Pages
    $hasConsole = $pgs | Where-Object { $_.url -like "*dispatch-console*" }
    $hasDash    = $pgs | Where-Object { $_.url -like "*$DASH_PORT/dashboard*" }
    if (-not $hasConsole -or -not $hasDash) { return }
    foreach ($t in $pgs) {
        $u = [string]$t.url
        $isBlank = ([string]::IsNullOrEmpty($u) -or $u -eq "about:blank" -or
                    $u.StartsWith("chrome://newtab") -or $u.StartsWith("chrome://new-tab-page") -or
                    $u.StartsWith("edge://newtab") -or $t.title -eq "New Tab")
        if ($isBlank) {
            if (Close-CdpTab $t.id) { Say "closed the leftover empty tab" }
        }
    }
}

# Tick #rememberUn on the Salesforce login page (never auto-submits credentials).
function Tick-RememberMe($pyInfo) {
    if (-not $pyInfo) { return }
    $pyCode = @'
import asyncio, json, sys, urllib.request, websockets
port = sys.argv[1]
try:
    pages = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5))
except Exception:
    sys.exit(0)
tab = next((t for t in pages if t.get("type") == "page" and "dispatch-console" in t.get("url", "")), None)
if not tab:
    sys.exit(0)
JS = ("(() => { const c = document.querySelector('#rememberUn');"
      " if (!c) return 'no-checkbox';"
      " if (c.checked) return 'already-on';"
      " c.click(); return c.checked ? 'ticked' : 'failed'; })()")
async def go():
    async with websockets.connect(tab["webSocketDebuggerUrl"], open_timeout=8) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                                  "params": {"expression": JS, "returnByValue": True}}))
        while True:
            m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if m.get("id") == 1:
                v = (m.get("result", {}).get("result", {}) or {}).get("value")
                if v == "ticked":
                    print("   Remember me: ticked (makes the session persist)")
                elif v == "already-on":
                    print("   Remember me: already on")
                return
try:
    asyncio.run(go())
except Exception:
    pass
'@
    try {
        if ($pyInfo.arg) { $pyCode | & $pyInfo.exe $pyInfo.arg - "$CDP_PORT" 2>$null }
        else             { $pyCode | & $pyInfo.exe - "$CDP_PORT" 2>$null }
    } catch {}
}

$pyInfo = Find-Python
Write-Host "FSL tracker - starting up" -ForegroundColor Cyan

# ---------------- 1. console browser ----------------
Write-Host "== 1/4 console browser =="
if (Test-CdpUp) {
    Say "already listening on :$CDP_PORT - not launching another"
} else {
    $chrome = Find-Chrome
    if (-not $chrome) {
        Fail "no Google Chrome (or Chromium/Edge) found." @(
            "Run windows\SETUP.bat to install Google Chrome automatically,",
            "or set FSL_CHROME to your browser executable path."
        )
    }
    if (-not (Test-Path $PROFILE)) { New-Item -ItemType Directory -Path $PROFILE -Force | Out-Null }
    Keep-SignedIn $pyInfo
    Say ("launching " + (Split-Path -Leaf $chrome))
    # Deliberately NO url argument: with 'continue where you left off' Chrome
    # restores the previous session (console tab included) without creating a
    # duplicate tab. Step 2 opens the console only if nothing came back.
    $chromeArgs = @(
        "--remote-debugging-port=$CDP_PORT",
        "--remote-allow-origins=*",
        "--user-data-dir=`"$PROFILE`"",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-infobars"
    )
    Start-Process -FilePath $chrome -ArgumentList $chromeArgs -WorkingDirectory $root
    $up = $false
    $ticks = 0
    for ($i = 1; $i -le 120; $i++) {
        $ticks = $i
        if (Test-CdpUp) { $up = $true; break }
        Start-Sleep -Milliseconds 250
    }
    if (-not $up) {
        Fail "debug port $CDP_PORT never came up within 30s." @(
            "Close every Chrome window for this profile and run windows\start.bat again.",
            "A browser already running on the same profile without the debug flag swallows the launch."
        )
    }
    Say ("debug port UP after {0:N1}s" -f ($ticks * 0.25))
}

# ---------------- 2. dispatch console ----------------
Write-Host "== 2/4 dispatch console =="
if (-not (Wait-ForConsoleTab)) {
    Say "console tab not loaded - opening it"
    if (-not (Open-CdpTab $CONSOLE_URL)) {
        Say "could not open it via CDP (open $CONSOLE_URL by hand)"
    } else {
        for ($i = 0; $i -lt 15; $i++) {
            if ((Get-Pages) | Where-Object { $_.url -like "*dispatch-console*" }) { break }
            Start-Sleep -Milliseconds 200
        }
    }
}

$pgs = Get-Pages
$signedIn = [bool]($pgs | Where-Object { $_.url -match 's/dispatch-console($|[?#])' -and $_.url -notmatch 'login\?' })
$hasLogin = [bool]($pgs | Where-Object { $_.url -match 'login\?.*dispatch-console' })

if ($signedIn) {
    Say "console tab already open and signed in"
    Tidy-ConsoleTabs
} elseif ($hasLogin) {
    Say "console tab open (showing the login page)"
    Say "console needs a sign-in - bringing that tab to the front"
    $loginTab = $pgs | Where-Object { $_.url -like "*dispatch-console*" } | Select-Object -First 1
    if ($loginTab) { Activate-CdpTab $loginTab.id | Out-Null }
    Tick-RememberMe $pyInfo
    Say "sign in there - 'Remember me' is set, so the session should survive browser restarts."
}

# ---------------- 3. tracker ----------------
Write-Host "== 3/4 tracker =="
if (-not $pyInfo) {
    Fail "no Python 3 found." @(
        "Run windows\SETUP.bat first (it installs Python 3 + websockets + tzdata)."
    )
}
$trackerPy = Join-Path $root "tracker.py"
if (-not (Test-Path $trackerPy)) {
    Fail "tracker.py not found in $root" @("Re-clone or restore the repository.")
}

if ($FG) {
    if (Test-DashUp) {
        Say "already serving :$DASH_PORT - stop the existing tracker window first if you want foreground ownership"
        Open-Dashboard (-not $hasLogin)
        Close-BlankTabs
        exit 0
    }
    Say "tracker running in THIS window - close it (or press Ctrl-C) to stop"
    # Wait for tracker.py to bind :8787, then open dashboard tab (if not already open)
    $dashScript = @"
for (`$i = 0; `$i -lt 60; `$i++) {
  try {
    if ((Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 '$DASH_URL').StatusCode -eq 200) { break }
  } catch {}
  Start-Sleep -Milliseconds 250
}
try {
  `$pgs = Invoke-RestMethod -TimeoutSec 4 'http://127.0.0.1:$CDP_PORT/json/list'
  if (-not (`$pgs | Where-Object { `$_.type -eq 'page' -and `$_.url -like '*127.0.0.1:$DASH_PORT/dashboard.html*' })) {
    try { Invoke-RestMethod -Method Put -TimeoutSec 5 'http://127.0.0.1:$CDP_PORT/json/new?$DASH_URL' | Out-Null }
    catch { Invoke-RestMethod -Method Get -TimeoutSec 5 'http://127.0.0.1:$CDP_PORT/json/new?$DASH_URL' | Out-Null }
  }
} catch {}
"@
    $dashEnc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($dashScript))
    Start-Process -FilePath "powershell.exe" -ArgumentList @("-NoProfile", "-WindowStyle", "Hidden", "-EncodedCommand", $dashEnc) | Out-Null
    Write-Host ""
    if ($pyInfo.arg) { & $pyInfo.exe $pyInfo.arg $trackerPy }
    else             { & $pyInfo.exe $trackerPy }
    exit $LASTEXITCODE
}

if (Test-DashUp) {
    Say "already serving :$DASH_PORT - leaving it running"
} else {
    $quotedTracker = "`"$trackerPy`""
    $pyArgsList = if ($pyInfo.arg) { @($pyInfo.arg, $quotedTracker) } else { @($quotedTracker) }
    Start-Process -FilePath $pyInfo.exe -ArgumentList $pyArgsList -WorkingDirectory $root -WindowStyle Minimized
    Say "started tracker.py (minimized Python taskbar window - close it to stop)"
    $dashReady = $false
    $ticks = 0
    for ($i = 1; $i -le 120; $i++) {
        $ticks = $i
        if (Test-DashUp) { $dashReady = $true; break }
        Start-Sleep -Milliseconds 250
    }
    if (-not $dashReady) {
        Fail "the tracker never started serving :$DASH_PORT within 30s." @(
            "Run windows\diagnose.bat to see the exact Python error."
        )
    }
    Say ("dashboard port UP after {0:N1}s" -f ($ticks * 0.25))
}

# ---------------- 4. dashboard tab ----------------
Write-Host "== 4/4 dashboard =="
Open-Dashboard (-not $hasLogin)
Close-BlankTabs

Write-Host ""
Write-Host "Ready. Console + dashboard are tabs in the same browser window." -ForegroundColor Green
Write-Host "Keep Chrome and the 'FSL Dispatch Tracker' window open during your shift (minimizing is fine)."
exit 0
