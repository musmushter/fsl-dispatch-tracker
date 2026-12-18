"""
FSL Dispatch Tracker — listens to the dispatch console's own network traffic
via CDP (dedicated Chrome on port 9222) and maintains live state:
  - per-driver live GPS + position history (updatedLivePositions)
  - per-service status/times/address/driver (updatedGanttServices, calendar loads)
  - alert rules (dispatch overdue, standing still, far away, member waiting)
Writes state.json for the dashboard, events.jsonl as an audit log, and fires
Windows toasts for urgent alerts.

Read-only: it never sends requests to Salesforce. It only reads responses the
console itself already received.
"""
import asyncio
import datetime as dt
import html as _html
import os
from zoneinfo import ZoneInfo
import json
import math
import re
import subprocess
import struct
import sys
import tempfile
import time
import traceback
import urllib.request
import threading
import atexit
import shutil
import wave

import websockets

# Windows Pythons ship no timezone database; the `tzdata` pip package fills
# the gap. Import order: pip tzdata -> system db -> fail with a fix hint.
try:
    import tzdata  # noqa: F401  (registers its zoneinfo key)
except ImportError:
    pass
try:
    ZONE = ZoneInfo("America/Chicago")
except Exception:
    print("FATAL: no timezone database. Fix:  pip install tzdata", flush=True)
    raise SystemExit(1)

VERSION = "1.1"

# the tracker's folder = the folder THIS FILE lives in (portable across machines)
BASE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = BASE + r"/state.json"
SETTINGS_FILE = BASE + r"/settings.json"
# ---- per-account scoping ----
# The community hosts multiple AAA teams (separate portal logins). All runtime
# data is scoped by ACCOUNT_KEY = the service-territory id that dominates the
# gantt payloads, so switching logins can't bleed calls between teams.
ACCOUNT_KEY = None
ACCOUNT_FILES = {}  # label -> path template
STATE_REF = None  # set by run(); used by HTTP endpoints

def current_paths():
    return account_paths(ACCOUNT_KEY)

def account_paths(key):
    """File paths for an account key: state_<key8>.json etc. Legacy (no key)
    files keep their original names."""
    k = (key or "")[:8] or ""
    sfx = ("_" + k) if k else ""
    return {
        "state":   BASE + f"/state{sfx}.json",
        "events":  BASE + f"/events{sfx}.jsonl",
        "etas":    BASE + f"/etas{sfx}.json",
        "settings":BASE + f"/settings{sfx}.json",
        "roster":  BASE + f"/roster{sfx}.json",
        "wo_cache":BASE + f"/wo_cache{sfx}.json",
        "ml":      BASE + f"/ml{sfx}.json",
    }
EVENTS_FILE = BASE + r"/events.jsonl"

# ---------------- alert customization ----------------
# settings.json: {"muted_types": [...], "muted_drivers": [...]} — user-editable
# from the dashboard gear menu (POST /settings) or by hand. Muted alert types
# are dropped from state.json AND never fire Windows toasts.
DEFAULT_SETTINGS = {"muted_types": [], "muted_drivers": [],
                    "rules": [], "disabled_builtins": [],
                    "builtin_overrides": {},
                    "numeric_names_external": True,
                    "kmi_show": False,
                    "close_reroute_popups": False,
                    "group_by_territory": False,
                    "google_maps_api_key": ""}
SETTINGS = dict(DEFAULT_SETTINGS)

def load_settings():
    global SETTINGS
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        SETTINGS = {"muted_types": list(data.get("muted_types") or []),
                    "muted_drivers": list(data.get("muted_drivers") or []),
                    "rules": list(data.get("rules") or []),
                    "disabled_builtins": list(data.get("disabled_builtins") or []),
                    "builtin_overrides": dict(data.get("builtin_overrides") or {}),
                    "numeric_names_external": bool(data.get("numeric_names_external", True)),
                    "kmi_show": bool(data.get("kmi_show", False)),
                    "close_reroute_popups": bool(data.get("close_reroute_popups", False)),
                    "group_by_territory": bool(data.get("group_by_territory", False)),
                    "google_maps_api_key": str(data.get("google_maps_api_key") or "").strip()}
    except Exception:
        SETTINGS = dict(DEFAULT_SETTINGS)

def save_settings():
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(SETTINGS, f, indent=1)
    except Exception as e:
        print("settings save failed:", e, flush=True)

# ---------------- custom alert rules ----------------
_OPS = {
    "eq":       lambda a, b: a == b,
    "ne":       lambda a, b: a != b,
    "gt":       lambda a, b: a is not None and a > b,
    "gte":      lambda a, b: a is not None and a >= b,
    "lt":       lambda a, b: a is not None and a < b,
    "lte":      lambda a, b: a is not None and a <= b,
    "contains": lambda a, b: b.lower() in str(a or "").lower(),
}

def builtin_threshold(atype, key, default):
    """User-tuned threshold for a built-in alert (settings gear -> Modify)."""
    try:
        v = (SETTINGS.get("builtin_overrides") or {}).get(atype, {}).get(key)
        return default if v is None else float(v)
    except Exception:
        return default

def rule_matches(rule, ctx):
    """True when every (or any, per rule.match) condition holds for ctx."""
    conds = rule.get("conds") or []
    if not conds:
        return False
    fn = any if rule.get("match") == "any" else all
    results = []
    for c in conds:
        val = ctx.get(c.get("field"))
        try:
            thr = c.get("value")
            if isinstance(val, bool):
                thr = str(thr).strip().lower() in ("true", "1", "yes")
            elif isinstance(val, (int, float)) and isinstance(thr, str):
                thr = float(thr)
        except Exception:
            thr = c.get("value")
        op = _OPS.get(c.get("op") or "eq")
        try:
            results.append(bool(op(val, thr)) if op else False)
        except Exception:
            results.append(False)
    return fn(results)

# ---------------- alert configuration ----------------
DISPATCH_OVERDUE_MIN = 10      # Dispatched > 10 min without En Route
STANDSTILL_MIN = 10            # no movement > STANDSTILL_RADIUS_M for > 10 min
STANDSTILL_RADIUS_M = 150      # GPS jitter allowance
AT_LOCATION_RADIUS_M = 300     # standstill this close to the service = forgot
                               # to flip status -> no alert (AT LOC on board)
FAR_DISTANCE_M = 5000          # standstill beyond this = FAR_AWAY (urgent variant)
MEMBER_WAIT_MIN = 60           # Spotted for 60+ min (dashboard only)
STALE_SCHED_HOURS = 3          # a service still 'Scheduled' this long after
                               # its sched time is dead (rescheduled/driver
                               # off) -> drop from the board

GPS_STALE_MIN = 10             # live position older than this = stale
FEED_REFRESH_MS = 10 * 60000   # re-read an ACTIVE service's SA feed at most
                               # this often (a same-status re-dispatch only
                               # shows up in the feed, never as a status flip)
ETA_EXPIRED_DIST_M = 6700      # ETA passed and still farther than this
                               # (~10 min at 40 km/h avg) = ETA_EXPIRED alert
ETA_RISK_DIFF_MIN = 10         # Maps ETA > given ETA remaining by >10 min -> ETA risk
ML_LATE_THRESHOLD_MIN = 10     # actual travel > initial En Route Maps ETA + 10 min -> late
MAPS_ETA_REFRESH_S = 90        # re-query external routing at most every 90s per call
MAPS_ETA_MOVE_M = 250          # or when driver moved >250m since last query

# statuses marking the driver ARRIVED at the member / vehicle
ARRIVED_STATUSES = ("On Location", "Tow Loaded", "In Tow")
# statuses that complete a service (for the cleared-services log; 'Canceled'
# is deliberately excluded — a canceled call is not work performed)
DONE_STATUSES = ("Cleared", "Complete", "Tow Complete")


def alert_label(a):
    """Dashboard-facing name of an active alert (a custom alert shows its own name)."""
    return a.get("custom_name") if a.get("type") == "CUSTOM" else a.get("type")


def _hex_rgb(color):
    """(r, g, b) from '#RRGGBB' / '#RGB' / 'RRGGBB', or None."""
    h = (color or "").strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) != 6:
        return None
    try:
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None


def console_red_alert(color):
    """True when the CONSOLE paints this service in its high-risk red/orange.

    The FSL Gantt writes the service's own GanttColor__c into the bar's inline
    background (validated against the live board: normal bars are #228B22 with
    matching payload values), so the datum IS the console colour. Red/orange is
    a HUE judgement — anything green/blue/grey (normal or cleared) is not, and a
    missing colour never fires.
    """
    rgb = _hex_rgb(color)
    if not rgb:
        return False
    r, g, b = [c / 255 for c in rgb]
    mx, mn = max(r, g, b), min(r, g, b)
    if mx <= 0 or (mx - mn) / mx < 0.35:      # grey / washed out
        return False
    d = mx - mn
    if mx == r:
        hue = (60 * ((g - b) / d)) % 360
    elif mx == g:
        hue = 60 * ((b - r) / d) + 120
    else:
        hue = 60 * ((r - g) / d) + 240
    return hue <= 45 or hue >= 345             # red .. orange


def now_ms():
    return int(time.time() * 1000)


def ms_to_central(ms):
    if not ms:
        return None
    return dt.datetime.fromtimestamp(ms / 1000, ZONE).strftime("%I:%M %p")


def houston_day_period(ms=None):
    """Time-of-day label in Houston, Texas (America/Chicago):
      - 05:00-11:59 -> 'Morning'
      - 12:00-12:59 -> 'Noon'
      - 13:00-17:59 -> 'Afternoon'
      - 18:00-04:59 -> 'Night'
    """
    local_dt = (dt.datetime.fromtimestamp(ms / 1000, ZONE)
                if ms is not None else dt.datetime.now(ZONE))
    h = local_dt.hour
    if 5 <= h < 12:
        return "Morning"
    if h == 12:
        return "Noon"
    if 13 <= h < 18:
        return "Afternoon"
    return "Night"


# Salesforce FSL Gantt payloads encode SchedStartTime/SchedEndTime/PTA__c/
# LastKnownLocationDate as the datetime's US-Central WALL CLOCK printed as if
# it were UTC (validated 2026-09-04 against console ground truth).
# LastModifiedDate and delta updateTime are true epoch — do NOT shift those.
def sf_ms_to_epoch(ms):
    """Convert a wall-as-UTC Salesforce ms value to true epoch ms. The Central
    offset is computed per call so a tracker left running across a DST change
    keeps converting wall-clock values correctly."""
    if not ms:
        return None
    off = -int(dt.datetime.now(ZONE).utcoffset().total_seconds()) * 1000
    return ms + off


ETA_RANGE_RE = re.compile(r"ETA[^0-9\n]{0,12}?(\d{1,3})\s*(?:[-–/]|to\b)\s*(\d{1,3})\s*(?:m(?:in)?(?:s|utes?)?)?\b", re.I)
ETA_SINGLE_RE = re.compile(r"ETA[^0-9\n]{0,12}?(\d{1,3})\s*(?:m(?:in)?(?:s|utes?)?)?\b", re.I)
# 2ND KMI: driver's renewed commitment after a second contact attempt —
# '2ND KMI ETA UPDT .. driver will be there in 60-75 minutes or less'.
# Numbers need a time unit so call-IDs/random digits can't match.
KMI2_RANGE_RE = re.compile(r"2\s*nd\s*kmi(?:(?!\d).){0,200}?(\d{1,3})\s*(?:[-–/]|to\b)\s*(\d{1,3})\s*(m(?:in)?(?:s|utes?)?)\b", re.I | re.S)
KMI2_SINGLE_RE = re.compile(r"2\s*nd\s*kmi(?:(?!\d).){0,200}?(\d{1,3})\s*(m(?:in)?(?:s|utes?)?)\b", re.I | re.S)
# natural-wording ETAs (scouted 09/15: "20 minutes out", "will be another 30 min",
# bare "20-25 minutes" comments, "45 eta", "will be there in 60-75 minutes")
OUT_RE = re.compile(r"\b(\d{1,3})\s*minutes?\s+out\b", re.I)
ANOTHER_RE = re.compile(r"\banother\s+(\d{1,3})\s*(m(?:in)?(?:s|utes?)?)\b", re.I)
BARE_RANGE_RE = re.compile(r"^\s*(\d{1,3})\s*[-–/]\s*(\d{1,3})\s*(m(?:in)?(?:s|utes?)?)\b", re.I)
ETA_SUFFIX_RE = re.compile(r"\b(\d{1,3})\s*(?:m(?:in)?(?:s|utes?)?\s+)?eta\b", re.I)
WILLBE_RE = re.compile(r"will\s+be\s+(?:there|arriving|on\s+scene)\s+in\s+(\d{1,3})(?:\s*(?:[-–/]|to\b)\s*(\d{1,3}))?\s*(m(?:in)?(?:s|utes?)?)\b", re.I)
# external/contractor resources arrive as "198114 - Jamal Awawda" (bare
# numeric prefix, no phone block) — user wants them off the tracker entirely
EXTERNAL_NAME_RE = re.compile(r"^\d{3,}\s*[-–]\s*\S")
# confirmed-external resource ids (kept off the board regardless of name shape)
EXTERNAL_RESOURCE_IDS = {"174584"}
# driver phone numbers: ResourceName strings embed them, e.g.
#   "Jessica Miranda (3) **818 210 8302**713 478 8925"
#   "Rojae Marcel(49)   713 384 3954(199309 )"
#   "Thaer Zakarneh (19) 832 954 5002 (133177)"
# — pull every 10-digit block out for the hover tooltip on the driver name.
PHONE_RE = re.compile(r"(?<!\d)\(?\d{3}\)?[\s.*\-]*\d{3}[\s.*\-]*\d{4}(?!\d)")


def parse_phones(name):
    """Extract 10-digit phone blocks from a resource-name string, pretty-printed."""
    out, seen = [], set()
    for m in PHONE_RE.finditer(str(name or "")):
        digits = re.sub(r"\D", "", m.group(0))
        if len(digits) != 10:
            continue
        pretty = "(%s) %s-%s" % (digits[:3], digits[3:6], digits[6:])
        if pretty not in seen:
            seen.add(pretty)
            out.append(pretty)
    return out
FEED_TEXT_RE = re.compile(r'class="feeditemtext[^"]*"[^>]*>(.*?)</span>', re.S)
FEED_TIME_RE = re.compile(r"(Today|Yesterday) at (\d{1,2}):(\d{2})\s*([AP]M)", re.I)
# SA feed status changes: 'changed Status from Scheduled to Dispatched.'
# (feed text has irregular spacing: 'changed  Status ... En Route .')
SA_CHANGE_RE = re.compile(r"changed\s+Status\s+from\s+([^.<|]+?)\s+to\s+([^.<|]+?)\s*\.", re.I)


def feed_post_epoch(tm):
    """FEED_TIME_RE match ('Today|Yesterday at H:MM AM/PM') -> true epoch ms
    (the feed prints Central wall clock)."""
    hh = int(tm.group(2)) % 12 + (12 if tm.group(4).upper() == "PM" else 0)
    wall = dt.datetime.now(ZONE).replace(hour=hh, minute=int(tm.group(3)),
                                         second=0, microsecond=0)
    if tm.group(1).lower() == "yesterday":
        wall -= dt.timedelta(days=1)
    return int(wall.timestamp() * 1000)


def feed_fetch_priority(svc, feed_times, feed_time_fetch, now, is_external=False):
    """Why (if at all) this service's SA feed must be re-read this cycle.

    -> (priority, sort_key) or None.
       1 = the status clock has no exact time yet (running on the LastModified
           seed) — the original drift fix.
       2 = it HAS an exact time but the record was written since our last read.
           A same-status RE-DISPATCH (Dispatched -> Dispatched) never flips
           Status, so nothing else refreshes it and the clock would keep the
           FIRST dispatch post forever (Thomas Watson 548265: board showed 28
           min, real 10; the feed carried 3:47 PM and 4:05 PM Dispatched posts).
       3 = cleared service not yet read, for the Callback list (newest first).
    """
    sa = svc.get("sa_id")
    if not sa or (svc.get("call_type") or "").upper() == "RAP" or is_external:
        return None
    last_try = feed_time_fetch.get(sa, 0)
    if now - last_try < FEED_REFRESH_MS:
        return None                      # per-SA rate limit
    exact = bool((feed_times.get(sa) or {}).get(svc.get("status")))
    if svc.get("cleared_at"):
        if sa in feed_times or now - svc["cleared_at"] > 12 * 3600 * 1000:
            return None
        return (3, -(svc.get("cleared_at") or 0))
    if not exact:
        return (1, 0)
    if (svc.get("last_modified") or 0) > last_try:
        return (2, 0)
    return None


BACKFILL_ACTION = "FSL.ctrl079_ResourceCalendar"


def backfill_ctx_ok(ctx_action):
    """True only when the ctx we hold came from the SAME action we replay.

    A Visualforce Remoting ctx is bound to its action class: replaying
    FSL.ctrl079_ResourceCalendar.getServices with the ctx captured from
    FSL.ctrl001_Gantt.getDelta is refused with 402 "Remoting request invalid for
    your session" — every single time (measured: 8/8 refusals per sweep, on the
    employer's system for nothing). The app never issues that action itself
    here, so the lane backfill stays idle and board completeness comes from the
    startup + hourly console reload (which re-sends the app's full board).
    """
    return ctx_action == BACKFILL_ACTION


CONSOLE_DAY_RE = re.compile(r"([A-Za-z]{3}),\s*([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})")

# the gantt lives in a SAME-ORIGIN iframe, so one page-context evaluate reaches it
CONSOLE_DAY_FRAME_JS = (
    "(() => { const fr = Array.from(document.querySelectorAll('iframe')).find(f => {"
    " try { return f.contentDocument && f.contentDocument.querySelector('.dhx_cal_date'); }"
    " catch (e) { return false; } });"
    " return fr ? fr.contentDocument.querySelector('.dhx_cal_date').innerText : null; })()")


def console_day_click_js(selector, times=1):
    """JS that clicks a DHTMLX day arrow inside the gantt iframe.

    The controls are Angular ng-click handlers, so a plain `.click()` is not
    enough — dispatch mousedown/mouseup/click with the IFRAME window's own
    MouseEvent constructor (measured working against the live console).
    """
    return ("(() => { const fr = Array.from(document.querySelectorAll('iframe')).find(f => {"
            " try { return f.contentDocument && f.contentDocument.querySelector('.dhx_cal_date'); }"
            " catch (e) { return false; } });"
            " if (!fr) return 'no gantt frame';"
            " const d = fr.contentDocument, el = d.querySelector("
            + json.dumps(selector) + ");"
            " if (!el) return 'no day button';"
            " const r = el.getBoundingClientRect();"
            " const o = {bubbles:true, cancelable:true, clientX:r.left+r.width/2,"
            " clientY:r.top+r.height/2, view:fr.contentWindow};"
            " for (let i = 0; i < " + str(int(times)) + "; i++) {"
            "  el.dispatchEvent(new fr.contentWindow.MouseEvent('mousedown', o));"
            "  el.dispatchEvent(new fr.contentWindow.MouseEvent('mouseup', o));"
            "  el.dispatchEvent(new fr.contentWindow.MouseEvent('click', o)); }"
            " return 'clicked x' + " + str(int(times)) + "; })()")


def parse_console_day(text):
    """'Thu, October 8, 2026' -> date, or None for anything else."""
    if not text:
        return None
    m = CONSOLE_DAY_RE.search(str(text))
    if not m:
        return None
    for fmt in ("%b %d %Y", "%B %d %Y"):
        try:
            return dt.datetime.strptime(
                "%s %s %s" % (m.group(2), m.group(3), m.group(4)), fmt).date()
        except ValueError:
            continue
    return None


def day_step_selector(shown, target):
    """Which DHTMLX arrow brings `shown` to `target` (None when already there)."""
    if not shown or not target:
        return None
    delta = (shown - target).days
    if delta == 0:
        return None
    return ".dhx_cal_prev_button" if delta > 0 else ".dhx_cal_next_button"


def backfill_targets(roster, backfill_done, active_rids, limit=4):
    """Lane rids the gantt backfill should re-read this cycle.

    While ANY roster rid is still uncovered in this run, sweep every lane —
    after a restart the board only holds services whose record changed since,
    so a driver's earlier leg can be missing while a later one is present and
    the pair logic then follows the wrong leg (Paul Edwards 545785). Once
    covered, fall back to re-polling only lanes with no active service, which
    is what catches a brand-new assignment on an off-screen lane.
    """
    if len(backfill_done) < len(roster):
        todo = [rid for rid in roster if rid and rid not in backfill_done]
    else:
        todo = [rid for rid in roster if rid and rid not in active_rids]
    return todo[:limit]


def parse_status_times_from_feed(body):
    """SA chatter feed -> ({status: epoch_ms}, reassigned:int). Times are the
    newest 'changed Status ... to X' post per status. `reassigned` counts
    Dispatched/En Route posts (>1 = the call changed hands); audit-log
    information only."""
    clean = re.sub(r"<script.*?</script>", " ", body, flags=re.S)
    clean = re.sub(r"<[^>]+>", " ", clean)
    clean = clean.replace("&nbsp;", " ")
    out = {}
    reassigned = 0
    for m in SA_CHANGE_RE.finditer(clean):
        status = m.group(2).strip()
        tm = FEED_TIME_RE.search(clean, m.end(), m.end() + 400)
        if not tm:
            continue
        posted = feed_post_epoch(tm)
        # keep the newest post per status
        if status not in out or posted > out[status]:
            out[status] = posted
        if status in ("Dispatched", "En Route"):
            reassigned += 1
    return out, reassigned


# ---------------- CDP endpoint discovery ----------------
# A Chromium-family browser exposes CDP one of two ways, and the tracker has to
# handle BOTH:
#  1. Launched with --remote-debugging-port (the Windows launcher, and
#     linux/start.sh): the DevTools HTTP server answers /json/version and
#     /json/list. Tried FIRST so the Windows flow is untouched.
#  2. Enabled from chrome://inspect/#remote-debugging (the UI toggle): a
#     websocket-ONLY server. It writes the port it chose into
#     <profile>/DevToolsActivePort, but EVERY /json/* path returns 404 — so
#     target discovery must go through the browser websocket
#     (Target.getTargets) and page URLs are built as /devtools/page/<targetId>.
# The UI-toggle port is random per session, hence read from the file rather
# than hardcoded. Override the profile dir with FSL_CHROME_PROFILE.
CDP_HTTP_PORT = 9222
CDP_PROFILE_DIR = os.environ.get("FSL_CHROME_PROFILE",
                                 os.path.expanduser("~/.config/chromium"))
# The chrome://inspect fallback is POPUP-GATED: Chrome 144+ demands a human
# click on EVERY attach and cannot be made to remember the choice, and the
# consent blocks the websocket handshake itself. It therefore stays OFF unless
# explicitly enabled — an unattended monitor must never drift into a mode that
# needs someone sitting there clicking Allow.
CDP_ALLOW_UI_DEBUGGING = os.environ.get("FSL_ALLOW_UI_DEBUGGING") == "1"
_NO_BROWSER_WARNED = False


def _devtools_active_port():
    """(port, browser_ws_path) from <profile>/DevToolsActivePort, or (None, None)."""
    if not CDP_ALLOW_UI_DEBUGGING:
        return None, None
    try:
        with open(os.path.join(CDP_PROFILE_DIR, "DevToolsActivePort"),
                  encoding="utf-8") as f:
            lines = [l.strip() for l in f.read().split("\n") if l.strip()]
        if len(lines) >= 2 and lines[0].isdigit():
            return int(lines[0]), lines[1]
    except Exception:
        pass
    return None, None


def cdp_browser_ws():
    """Browser-level CDP websocket URL, or None if no browser is reachable."""
    try:
        with urllib.request.urlopen(
                "http://127.0.0.1:%d/json/version" % CDP_HTTP_PORT, timeout=5) as r:
            ws_url = json.load(r)["webSocketDebuggerUrl"]
        # force 127.0.0.1: 'localhost' may resolve to ::1 where Chrome only
        # listens on IPv4 -> endless reconnect loop
        return re.sub(r"//localhost:", "//127.0.0.1:", ws_url)
    except Exception:
        pass
    port, path = _devtools_active_port()
    if port and path:
        return "ws://127.0.0.1:%d%s" % (port, path)
    return None


def _page_from_http(needle):
    """(ws_url, page_url) via the /json/list HTTP endpoint, or (None, None)."""
    try:
        targets = json.loads(urllib.request.urlopen(
            "http://127.0.0.1:%d/json/list" % CDP_HTTP_PORT, timeout=5).read())
    except Exception:
        return None, None
    page = next((t for t in targets if t.get("type") == "page"
                 and needle in t.get("url", "")), None)
    if not page:
        return None, None
    return page.get("webSocketDebuggerUrl"), page.get("url")


async def _page_via_browser_ws(needle):
    """(ws_url, page_url) via Target.getTargets on the browser websocket."""
    port, path = _devtools_active_port()
    if not (port and path):
        return None, None
    import websockets as _w
    async with _w.connect("ws://127.0.0.1:%d%s" % (port, path),
                          max_size=16 * 1024 * 1024, open_timeout=10) as bws:
        await bws.send(json.dumps({"id": 1, "method": "Target.getTargets"}))
        while True:
            m = json.loads(await asyncio.wait_for(bws.recv(), timeout=10))
            if m.get("id") == 1:
                for t in m.get("result", {}).get("targetInfos", []):
                    if t.get("type") == "page" and needle in t.get("url", ""):
                        return ("ws://127.0.0.1:%d/devtools/page/%s"
                                % (port, t["targetId"]), t.get("url"))
                return None, None


def cdp_page_ws(needle="dispatch-console"):
    """(ws_url, page_url) of the console page target. Blocking, sync-safe."""
    ws, url = _page_from_http(needle)
    if ws:
        return ws, url
    try:
        return asyncio.run(_page_via_browser_ws(needle))
    except Exception:
        return None, None


async def cdp_page_ws_async(needle="dispatch-console"):
    """Same, but awaitable from inside the running event loop."""
    ws, url = await asyncio.get_running_loop().run_in_executor(
        None, lambda: _page_from_http(needle))
    if ws:
        return ws, url
    try:
        return await _page_via_browser_ws(needle)
    except Exception:
        return None, None


# ---------------- Automated Reroute Request popup ----------------
# The console raises a modal headed 'Automated Reroute Request' carrying an
# inbound reroute offer. Responding to those offers is NOT part of this role —
# the dispatcher was instructed to simply dismiss them — so the tracker clicks
# the X automatically. Every popup is still written to the event log with its
# offer text, so a record of what came in survives the dismissal.
#
# The matcher is deliberately narrow: ONLY a modal whose own header text reads
# exactly 'Automated Reroute Request' is touched, and only through its own
# button.slds-modal__close. A blind slds-modal__close click would also shut the
# work-order lightbox and feed popups the dispatcher may be reading.
REROUTE_POPUP_JS = r"""
(() => {
  const CLICK = __CLICK__;
  const leaves = Array.from(document.querySelectorAll('*')).filter(el =>
      el.children.length === 0 &&
      /^\s*Automated Reroute Request\s*$/i.test((el.textContent || '').trim()));
  if (!leaves.length) return '';
  // Climb until we reach the ancestor that actually OWNS the modal's X. Do NOT
  // stop at the first class matching /slds-modal/ — the header div itself is
  // 'slds-modal__header' and contains no close button, so stopping there made
  // this matcher silently return '' on the real dialog.
  let m = leaves[0], x = null;
  for (let i = 0; i < 12 && m; i++) {
    const cand = m.querySelector ? m.querySelector('button.slds-modal__close') : null;
    if (cand) { x = cand; break; }
    m = m.parentElement;
  }
  if (!x || !m) return '';
  const offer = (m.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 400);
  const visible = !!(x.offsetParent || x.getClientRects().length);
  if (CLICK && visible) x.click();
  return JSON.stringify({clicked: CLICK && visible, offer: offer});
})()
"""


# ---------------- page-context fetch (module level, for HTTP-thread use) ----
def fetch_page_text(url_path, timeout=25):
    """Fetch a relative console URL through the console tab's own session.
    Blocking; safe to call from the HTTP server thread."""
    import websockets as _w
    ws_target, page_url = cdp_page_ws()
    if not ws_target or "/login" in (page_url or ""):
        return None

    async def _run():
        async with _w.connect(ws_target,
                              max_size=20 * 1024 * 1024) as tws:
            expr = ("(async () => { const r = await fetch(" + json.dumps(url_path) +
                    ", {credentials:'include'}); return await r.text(); })()")
            await tws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                                       "params": {"expression": expr,
                                                  "awaitPromise": True,
                                                  "returnByValue": True}}))
            while True:
                m = json.loads(await asyncio.wait_for(tws.recv(), timeout=timeout))
                if m.get("id") == 1:
                    return (m.get("result", {}).get("result", {}) or {}).get("value")
    return asyncio.run(_run())

# ---------------- KMI feed messages ----------------
KMI_RE = re.compile(r"\bKMI\b|\b2nd\b", re.I)

def parse_kmi_messages(wo_body, sa_body=None):
    """Work Order feed comments containing KMI or 2nd. The WO feed carries the
    comments but not their post times; the SA feed for the same call has
    timestamps on its posts. When a KMI message's text matches an SA-feed post,
    borrow that exact time. Returns newest last (feed order)."""
    # SA feed: text -> exact epoch (newest post per identical text)
    sa_times = {}
    if sa_body:
        for m in FEED_TEXT_RE.finditer(sa_body):
            clean = re.sub(r"<[^>]+>", " ", m.group(1))
            clean = clean.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
            clean = " ".join(clean.split())
            if not clean:
                continue
            tm = FEED_TIME_RE.search(sa_body, m.end(), m.end() + 4000)
            if tm:
                try:
                    sa_times[clean] = feed_post_epoch(tm)
                except Exception:
                    pass
    out = []
    for m in FEED_TEXT_RE.finditer(wo_body):
        clean = re.sub(r"<[^>]+>", " ", m.group(1))
        clean = clean.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        clean = " ".join(clean.split())
        if not clean or not KMI_RE.search(clean):
            continue
        ts_text, epoch = None, None
        if clean in sa_times:
            epoch = sa_times[clean]
            try:
                c = dt.datetime.fromtimestamp(epoch / 1000, ZONE)
                ts_text = c.strftime("%m/%d %I:%M %p").lstrip("0")
            except Exception:
                ts_text = None
        out.append({"ts": ts_text, "epoch": epoch, "text": clean[:300]})
    return out

def eta_ok(body):
    """Quick check: does this feed HTML contain any ETA comment?
    Works on raw HTML (tag-stripped first so entities/attributes don't matter)."""
    clean = re.sub(r"<[^>]+>", " ", body)
    clean = clean.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    return bool(ETA_RANGE_RE.search(clean) or ETA_SINGLE_RE.search(clean))


def parse_eta_from_feed(body, ref_epoch_ms):
    """Find the newest 'ETA n[-m] MIN' comment in a chatter feed HTML body.
    Returns dict(low, high, posted, text) in true epoch ms, or None."""
    best = None
    for m in FEED_TEXT_RE.finditer(body):
        clean = re.sub(r"<[^>]+>", " ", m.group(1))
        clean = clean.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        em = ETA_RANGE_RE.search(clean) or ETA_SINGLE_RE.search(clean)
        if not em:
            # 2ND KMI commitments carry the driver's renewed ETA without the
            # 'ETA n MIN' keyword ('...driver will be there in 60-75 minutes')
            em = KMI2_RANGE_RE.search(clean) or KMI2_SINGLE_RE.search(clean)
        if not em:
            # natural-wording forms (scouted 09/15)
            for pat in (OUT_RE, ANOTHER_RE, BARE_RANGE_RE, ETA_SUFFIX_RE,
                        WILLBE_RE):
                em = pat.search(clean)
                if em:
                    break
        if not em:
            continue
        # KMI2/wording matches span extra context ('2ND KMI ... 60-75 minutes',
        # '... 20 minutes out'); extract the numbers from the matched text
        # directly — group indices differ per pattern and unit groups crash
        # int() (e.g. group(2)='MIN')
        nums = re.findall(r"(?<!\d)(\d{1,3})(?!\d)", em.group(0))
        if not nums:
            continue
        if re.match(r"(?i)2\s*nd\s*kmi", em.group(0)) and len(nums) > 1 \
                and nums[0] == "2":
            nums = nums[1:]   # the '2' of '2ND' is not an ETA number
        if len(nums) >= 2 and re.search(r"[-–/]|to\b", em.group(0)):
            lo, hi = int(nums[0]), int(nums[1])
        else:
            lo = hi = int(nums[-1])
        # post time: first 'Today/Yesterday at H:MM' after the text block
        tm = FEED_TIME_RE.search(body, m.end(), m.end() + 4000)
        if not tm:
            continue
        posted = feed_post_epoch(tm)
        cand = {"low": posted + lo * 60000, "high": posted + hi * 60000,
                "posted": posted, "text": em.group(0).strip()}
        if best is None or cand["posted"] > best["posted"]:
            best = cand
    return best


WO_CONTACT_RE = re.compile(
    r"\b(?:Contact(?:\s+Name)?|Member\s+Name)\s*(?:\|\s*)+([^|]{2,80}?)\s*(?:\||$)",
    re.I,
)
WO_BENEFIT_RE = re.compile(r"Membership Benefit Level(?:\s*\|)+\s*([A-Za-z0-9 ]{2,30}?)\s*(?:\||$)", re.I)
WO_WTYPE_RE = re.compile(r"Work Type(?:\s*\|)+\s*([A-Za-z0-9 ./-]{2,60}?)\s*(?:\||$)", re.I)
WO_ID_RE = re.compile(r"\b(0WO[0-9A-Za-z]{12,15})\b")
_WO_NON_NAMES = frozenset({
    "account", "account name", "phone", "phone number", "mobile", "email",
    "status", "work type", "work order", "work order number", "address",
    "subject", "priority", "description", "membership benefit level",
    "member benefit level", "service territory", "parent record",
    "parent record type", "created by", "last modified by", "owner",
    "duration", "earliest start permitted", "due date", "arrival window",
    "scheduled start", "scheduled end", "none", "n/a", "na", "-", "--",
    "null", "unknown", "details", "contact", "contact name", "member name",
})


def _clean_member_candidate(raw):
    cand = " ".join(str(raw or "").replace("\xa0", " ").split()).strip(" -:|")
    if len(cand) < 2 or len(cand) > 80:
        return None
    if cand.lower() in _WO_NON_NAMES:
        return None
    if not any(ch.isalpha() for ch in cand):
        return None
    return cand


def parse_wo_lightbox(body):
    """Pull Contact (member name), benefit level, work type (and optional 0WO
    parent_id when given an SA lightbox) from Salesforce lightbox HTML."""
    txt = re.sub(r"<script.*?</script>", " ", body, flags=re.S | re.I)
    txt = re.sub(r"<style.*?</style>", " ", txt, flags=re.S | re.I)
    txt = re.sub(r"<[^>]+>", " | ", txt)
    txt = _html.unescape(txt).replace("\xa0", " ")
    txt = " ".join(txt.split())
    out = {}
    for m in WO_CONTACT_RE.finditer(txt):
        cand = _clean_member_candidate(m.group(1))
        if cand:
            out["member_name"] = cand
            break
    m = WO_BENEFIT_RE.search(txt)
    if m:
        out["benefit"] = m.group(1).strip()
    m = WO_WTYPE_RE.search(txt)
    if m:
        out["work_type"] = m.group(1).strip()
    wm = WO_ID_RE.search(body)
    if wm:
        out["parent_id"] = wm.group(1)
    return out


def _extract_member_name(f, svc):
    """Extract inline member/contact name if a Salesforce payload carries one."""
    for k in ("Member_Name__c", "FSL_Member_Name__c", "Contact_Name__c", "ContactName"):
        v = _clean_member_candidate(coerce_text(f.get(k)))
        if v:
            return v
    parent_fields = unwrap(svc.get("ParentFields")) if isinstance(svc, dict) else None
    parent_contact = parent_fields.get("Contact") if isinstance(parent_fields, dict) else None
    for obj in (unwrap(f.get("Contact")), unwrap(parent_contact)):
        if isinstance(obj, dict):
            nm = _clean_member_candidate(coerce_text(obj.get("Name")))
            if nm:
                return nm
    return None


WO_FETCH_RETRY_FAIL_MS = 45 * 1000     # transient fetch/reload error -> retry quickly
WO_FETCH_RETRY_MISS_MS = 10 * 60000    # HTML returned with no Contact -> back off 10m


def _wo_fetch_due(wo_fetch, key, now):
    """True when `key` is eligible for a WO/SA lightbox fetch."""
    rec = wo_fetch.get(key)
    if not rec:
        return True
    if isinstance(rec, (int, float)):
        return (now - rec) >= WO_FETCH_RETRY_MISS_MS
    ts, ok = rec
    wait = WO_FETCH_RETRY_MISS_MS if ok else WO_FETCH_RETRY_FAIL_MS
    return (now - ts) >= wait


def wo_enrich_targets(state, now, limit=4):
    """Pick (kind, id) targets needing lightbox enrichment for member name /
    benefit / work type.

    Priority 1: active followed services missing a resolved member name:
      - ('wo', parent_id) when parent_id is known
      - ('sa', sa_id) fallback when parent_id is absent (SA lightbox can
        yield the Contact name and/or discover the 0WO... parent_id)
    Priority 2: recently cleared services (newest first) missing member_name.
    Returns up to `limit` deduplicated (kind, id) tuples.
    """
    out = []
    seen = set()

    def _eligible(kind, key):
        if not key or (kind, key) in seen or key in state.wo_cache:
            return False
        return _wo_fetch_due(state.wo_fetch, key, now)

    # Priority 1: active followed services
    rids = {s["resource_id"] for s in state.services.values()
            if not state.cleared(s) and not state.future_day(s)
            and not state.is_external(s) and s.get("resource_id")}
    for rid in sorted(rids):
        if len(out) >= limit:
            return out
        svc = state.first_service(rid)
        if not svc or (svc.get("call_type") or "").upper() == "RAP":
            continue
        if state._resolve_member_name(svc):
            continue
        pid = svc.get("parent_id")
        if pid:
            if _eligible("wo", pid):
                seen.add(("wo", pid))
                out.append(("wo", pid))
        else:
            sid = svc.get("sa_id")
            if _eligible("sa", sid):
                seen.add(("sa", sid))
                out.append(("sa", sid))

    # Priority 2: recently cleared services (newest first)
    if len(out) < limit:
        cleared = [s for s in state.services.values()
                   if s.get("cleared_at") and s.get("parent_id")
                   and now - s["cleared_at"] <= 12 * 3600 * 1000
                   and not state.is_external(s)
                   and (s.get("call_type") or "").upper() != "RAP"]
        cleared.sort(key=lambda s: s.get("cleared_at") or 0, reverse=True)
        for s in cleared:
            if len(out) >= limit:
                break
            if state._resolve_member_name(s):
                continue
            pid = s["parent_id"]
            if _eligible("wo", pid):
                seen.add(("wo", pid))
                out.append(("wo", pid))

    return out


def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def coerce_text(v):
    """Scalar-ish fields (WorkType etc.) sometimes arrive as differential
    fragments ({'r': n}) instead of strings — normalize to text or None."""
    v = unwrap(v)
    if isinstance(v, str):
        return v.strip() or None
    return None


def coerce_name(v):
    """ResourceName normally arrives as a string, but some bulk payloads
    deliver it as {'Name': ...} / {'s':n,'v':{...}} — normalize to a string.
    Salesforce prints decorative prefixes ('*Bryce Williams', '-Konitz
    Hughes') on some resources — strip them (external contractors like
    '198114 - Jamal Awawda' are filtered separately by EXTERNAL_NAME_RE,
    which runs on the RAW name before this strips anything)."""
    v = unwrap(v)
    if isinstance(v, dict):
        v = v.get("Name") or v.get("name") or ""
    v = str(v).strip() if v else None
    if v:
        v = re.sub(r"^[\*\-]+\s*", "", v).strip() or None
    return v


def unwrap(v):
    """Salesforce gantt JSON wraps values as {"s": n, "v": real}."""
    if isinstance(v, dict) and set(v.keys()) == {"s", "v"}:
        return v["v"]
    return v


def _coerce_float(v):
    v = unwrap(v)
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------- Maps ETA (Google Maps + Dispatch Maps) ----------------
def traffic_factor_for_hour(hour, weekday):
    """Approximate Houston urban traffic multiplier when no Google Maps API key
    is configured (weekday rush hours vs daytime vs night)."""
    if weekday < 5:
        if 7 <= hour <= 9 or 16 <= hour <= 19:
            return 1.28
        if 10 <= hour <= 15:
            return 1.15
    elif 11 <= hour <= 18:
        return 1.12
    return 1.05


def estimate_maps_eta_local(dlat, dlng, slat, slng, fsl_travel_min=None,
                            now_epoch_ms=None):
    """Fast local dual-source Maps ETA estimate from driver -> service coords.

    Returns both:
      - google_min:   traffic-adjusted urban road driving ETA
      - dispatch_min: street-level / dispatch-map free-flow ETA
      - maps_eta_min: primary combined Maps ETA (Google traffic-aware)
    Used immediately before external routing completes and as an offline
    fallback so the Maps ETA column is always populated when GPS exists.
    """
    if None in (dlat, dlng, slat, slng):
        return None
    dist_m = haversine_m(dlat, dlng, slat, slng)
    ts = now_epoch_ms if now_epoch_ms is not None else now_ms()
    if dist_m <= AT_LOCATION_RADIUS_M:
        return {
            "google_min": 0.0,
            "dispatch_min": 0.0,
            "maps_eta_min": 0.0,
            "road_km": round(dist_m / 1000.0, 2),
            "google_source": "at_loc",
            "dispatch_source": "at_loc",
            "dlat": dlat, "dlng": dlng, "slat": slat, "slng": slng,
            "ts": ts,
            "live": False,
        }
    local_dt = dt.datetime.fromtimestamp(ts / 1000.0, ZONE)
    tf = traffic_factor_for_hour(local_dt.hour, local_dt.weekday())
    road_km = (dist_m / 1000.0) * 1.28
    # Dispatch Maps (FSL street-level/aerial routing ~48 km/h free-flow)
    dispatch_min = round(max(1.0, (road_km / 48.0) * 60.0 + 1.5), 1)
    dispatch_src = "dispatch_est"
    if fsl_travel_min is not None and fsl_travel_min > 0:
        # Blend Salesforce's own dispatch travel estimate only when plausible
        # relative to current distance (driver may have moved since dispatch)
        if 0.4 * dispatch_min <= fsl_travel_min <= 2.5 * dispatch_min:
            dispatch_min = round(float(fsl_travel_min), 1)
            dispatch_src = "dispatch_fsl"
    # Google Maps (traffic-aware urban road speed ~42 km/h * rush multiplier)
    google_min = round(max(1.0, (road_km / 42.0) * 60.0 * tf + 2.0), 1)
    return {
        "google_min": google_min,
        "dispatch_min": dispatch_min,
        "maps_eta_min": google_min,
        "road_km": round(road_km, 1),
        "google_source": "google_est",
        "dispatch_source": dispatch_src,
        "dlat": dlat, "dlng": dlng, "slat": slat, "slng": slng,
        "ts": ts,
        "live": False,
    }


def fetch_osrm_eta(dlat, dlng, slat, slng, timeout=6):
    """Query public OSRM road routing -> (duration_min, road_km) or (None, None)."""
    url = (f"https://router.project-osrm.org/route/v1/driving/"
           f"{dlng:.6f},{dlat:.6f};{slng:.6f},{slat:.6f}?overview=false")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "FSL-Dispatch-Tracker/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        routes = data.get("routes") or []
        if routes and routes[0].get("duration") is not None:
            dur_min = round(max(0.5, float(routes[0]["duration"]) / 60.0), 1)
            road_km = round(float(routes[0].get("distance", 0)) / 1000.0, 1)
            return dur_min, road_km
    except Exception:
        pass
    return None, None


def fetch_google_maps_eta(dlat, dlng, slat, slng, api_key, timeout=6):
    """Query Google Maps Distance Matrix API (live traffic) -> (duration_min, road_km)."""
    if not api_key:
        return None, None
    from urllib.parse import urlencode
    qs = urlencode({
        "origins": f"{dlat:.6f},{dlng:.6f}",
        "destinations": f"{slat:.6f},{slng:.6f}",
        "departure_time": "now",
        "traffic_model": "best_guess",
        "key": api_key,
    })
    url = "https://maps.googleapis.com/maps/api/distancematrix/json?" + qs
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        rows = data.get("rows") or []
        elems = (rows[0].get("elements") or []) if rows else []
        if elems and elems[0].get("status") == "OK":
            el = elems[0]
            dur = (el.get("duration_in_traffic") or el.get("duration") or {}).get("value")
            dist = (el.get("distance") or {}).get("value")
            if dur is not None:
                return round(max(0.5, float(dur) / 60.0), 1), (
                    round(float(dist) / 1000.0, 1) if dist is not None else None)
    except Exception:
        pass
    return None, None


def compute_live_maps_eta(dlat, dlng, slat, slng, fsl_travel_min=None,
                          api_key="", now_epoch_ms=None):
    """Compute live dual-engine Maps ETA (Google Maps + Dispatch Maps).

    - Dispatch Maps: OSRM street-level routing (free-flow road network, matching
      FSL dispatch map routing), falling back to FSL travel estimate / local SLR.
    - Google Maps: live-traffic Google Maps Distance Matrix when an API key is
      configured (env GOOGLE_MAPS_API_KEY or settings.google_maps_api_key), else
      OSRM road duration calibrated by Central-time urban traffic factor.
    """
    base = estimate_maps_eta_local(dlat, dlng, slat, slng, fsl_travel_min, now_epoch_ms)
    if not base or base["google_source"] == "at_loc":
        return base
    ts = base["ts"]
    local_dt = dt.datetime.fromtimestamp(ts / 1000.0, ZONE)
    tf = traffic_factor_for_hour(local_dt.hour, local_dt.weekday())

    osrm_min, osrm_km = fetch_osrm_eta(dlat, dlng, slat, slng)
    if osrm_min is not None:
        base["dispatch_min"] = osrm_min
        base["dispatch_source"] = "dispatch_osrm"
        if osrm_km is not None:
            base["road_km"] = osrm_km
        base["google_min"] = round(max(1.0, osrm_min * tf), 1)
        base["google_source"] = "google_traffic_est"
        base["live"] = True

    key = (api_key or SETTINGS.get("google_maps_api_key")
           or os.environ.get("GOOGLE_MAPS_API_KEY") or "").strip()
    if key:
        g_min, g_km = fetch_google_maps_eta(dlat, dlng, slat, slng, key)
        if g_min is not None:
            base["google_min"] = g_min
            base["google_source"] = "google_api"
            if g_km is not None:
                base["road_km"] = g_km
            base["live"] = True

    base["maps_eta_min"] = base["google_min"]
    return base


# ---------------- Online ML: En Route ETA vs Actual Arrival ----------------
class DriverEtaML:
    """Pure-Python online machine learning model that:
      1. Captures the initial Maps ETA at the start of En Route for each call.
      2. When the driver arrives on location, compares actual travel time vs
         that initial Maps ETA and flags arrivals late by > ML_LATE_THRESHOLD_MIN.
      3. Trains an online ridge-regularized linear model + Empirical Bayes
         per-driver residual / Beta-Binomial lateness estimator so we know
         which drivers habitually arrive late (1x, 2x, 3x...) and predict
         calibrated arrival times.
    """
    def __init__(self, path=None):
        self.path = path
        # Feature weights for [1, maps_eta_min, dist_km, sin(h), cos(h), is_rush]
        self.weights = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0]
        self.n_samples = 0
        self.drivers = {}         # driver_id -> stats dict
        self.enroute_starts = {}  # sa_id -> trip record
        if path:
            self.load(path)

    def load(self, path=None):
        p = path or self.path
        if not p:
            return
        self.path = p
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            w = data.get("weights")
            if isinstance(w, list) and len(w) == 6:
                self.weights = [float(x) for x in w]
            self.n_samples = int(data.get("n_samples") or 0)
            self.drivers = dict(data.get("drivers") or {})
            self.enroute_starts = dict(data.get("enroute_starts") or {})
        except FileNotFoundError:
            pass
        except Exception as e:
            print("ml load failed:", e, flush=True)

    def save(self):
        if not self.path:
            return
        try:
            # Prune completed trip records older than 48h to keep file compact
            cutoff = now_ms() - 48 * 3600 * 1000
            trimmed = {
                sid: tr for sid, tr in self.enroute_starts.items()
                if not tr.get("completed") or (tr.get("arrived_at") or tr.get("started_at") or 0) >= cutoff
            }
            self.enroute_starts = trimmed
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump({
                    "weights": self.weights,
                    "n_samples": self.n_samples,
                    "drivers": self.drivers,
                    "enroute_starts": self.enroute_starts,
                }, f, ensure_ascii=False, indent=1)
        except Exception as e:
            print("ml save failed:", e, flush=True)

    @staticmethod
    def _features(maps_eta_min, dist_km, hour, weekday):
        ang = 2.0 * math.pi * (hour / 24.0)
        is_rush = 1.0 if (weekday < 5 and (7 <= hour <= 9 or 16 <= hour <= 19)) else 0.0
        return [
            1.0,
            float(maps_eta_min or 0.0),
            float(dist_km or 0.0),
            math.sin(ang),
            math.cos(ang),
            is_rush,
        ]

    def predict(self, driver_id, maps_eta_min, dist_km=0.0, now_epoch_ms=None):
        """Return ML-calibrated travel time (minutes) for this driver & trip."""
        if maps_eta_min is None:
            return None
        ts = now_epoch_ms if now_epoch_ms is not None else now_ms()
        local_dt = dt.datetime.fromtimestamp(ts / 1000.0, ZONE)
        feats = self._features(maps_eta_min, dist_km or 0.0, local_dt.hour, local_dt.weekday())
        global_pred = sum(w * x for w, x in zip(self.weights, feats))
        # Empirical Bayes shrinkage for driver-specific delay bias
        d = self.drivers.get(driver_id) if driver_id else None
        driver_bias = 0.0
        if d and d.get("trips", 0) > 0:
            n_d = float(d["trips"])
            shrink = n_d / (n_d + 3.0)
            driver_bias = shrink * float(d.get("ema_delay_min") or 0.0)
        pred = max(0.0, global_pred + driver_bias)
        return round(pred, 1)

    def driver_profile(self, driver_id):
        """Learned lateness profile for a driver."""
        d = self.drivers.get(driver_id) if driver_id else None
        if not d or not d.get("trips"):
            return {
                "trips": 0,
                "late_count": 0,
                "on_time_count": 0,
                "avg_delay_min": None,
                "ema_delay_min": None,
                "late_prob": None,
                "streak_late": 0,
                "last_late_call": None,
                "last_late_min": None,
                "last_late_ts": None,
            }
        trips = int(d.get("trips") or 0)
        late_count = int(d.get("late_count") or 0)
        avg_delay = round(float(d.get("total_delay_min") or 0.0) / trips, 1) if trips else None
        # Beta(0.5, 1.5) posterior probability of arriving >10m late
        late_prob = round((late_count + 0.5) / (trips + 2.0), 2)
        return {
            "trips": trips,
            "late_count": late_count,
            "on_time_count": max(0, trips - late_count),
            "avg_delay_min": avg_delay,
            "ema_delay_min": round(float(d.get("ema_delay_min") or 0.0), 1),
            "late_prob": late_prob,
            "streak_late": int(d.get("streak_late") or 0),
            "last_late_call": d.get("last_late_call"),
            "last_late_min": d.get("last_late_min"),
            "last_late_ts": d.get("last_late_ts"),
        }

    def record_enroute_start(self, sa_id, svc, pos, maps_eta_info, started_at):
        """Capture initial Maps ETA when a call begins En Route."""
        if not sa_id or not maps_eta_info or sa_id in self.enroute_starts:
            return self.enroute_starts.get(sa_id)
        init_eta = maps_eta_info.get("maps_eta_min")
        if init_eta is None:
            return None
        ts = int(started_at or now_ms())
        local_dt = dt.datetime.fromtimestamp(ts / 1000.0, ZONE)
        dist_km = round(
            haversine_m(pos["lat"], pos["lng"], svc["lat"], svc["lng"]) / 1000.0, 2
        ) if (pos and pos.get("lat") is not None and svc.get("lat") is not None) else 0.0
        driver_id = svc.get("resource_id")
        ml_pred = self.predict(driver_id, init_eta, dist_km, ts)
        trip = {
            "sa_id": sa_id,
            "call_id": svc.get("call_id"),
            "driver_id": driver_id,
            "driver_name": svc.get("resource_name"),
            "started_at": ts,
            "start_lat": pos.get("lat") if pos else None,
            "start_lng": pos.get("lng") if pos else None,
            "svc_lat": svc.get("lat"),
            "svc_lng": svc.get("lng"),
            "dist_km": dist_km,
            "initial_google_eta_min": maps_eta_info.get("google_min"),
            "initial_dispatch_eta_min": maps_eta_info.get("dispatch_min"),
            "initial_maps_eta_min": float(init_eta),
            "initial_live": bool(maps_eta_info.get("live")),
            "expected_arrival_ms": int(ts + float(init_eta) * 60000),
            "ml_predicted_min": ml_pred,
            "hour": local_dt.hour,
            "weekday": local_dt.weekday(),
            "completed": False,
            "actual_min": None,
            "delay_min": None,
            "late": False,
            "arrived_at": None,
        }
        self.enroute_starts[sa_id] = trip
        self.save()
        return trip

    def maybe_upgrade_enroute_start(self, sa_id, maps_eta_info, now_epoch_ms=None):
        """If the start snapshot used a local estimate and a live Google/OSRM
        ETA arrives within 2 minutes of En Route start, upgrade the baseline."""
        trip = self.enroute_starts.get(sa_id)
        if not trip or trip.get("completed") or trip.get("initial_live"):
            return
        if not maps_eta_info or not maps_eta_info.get("live"):
            return
        ts = now_epoch_ms if now_epoch_ms is not None else now_ms()
        if ts - trip["started_at"] > 120000:
            return
        init_eta = maps_eta_info.get("maps_eta_min")
        if init_eta is None:
            return
        trip["initial_google_eta_min"] = maps_eta_info.get("google_min")
        trip["initial_dispatch_eta_min"] = maps_eta_info.get("dispatch_min")
        trip["initial_maps_eta_min"] = float(init_eta)
        trip["initial_live"] = True
        trip["expected_arrival_ms"] = int(trip["started_at"] + float(init_eta) * 60000)
        trip["ml_predicted_min"] = self.predict(
            trip.get("driver_id"), init_eta, trip.get("dist_km") or 0.0, trip["started_at"])
        self.save()

    def record_arrival(self, sa_id, arrived_at, driver_id=None, driver_name=None, call_id=None):
        """Compare actual travel time against initial En Route Maps ETA,
        flag if late by > ML_LATE_THRESHOLD_MIN, and update ML weights + driver stats."""
        trip = self.enroute_starts.get(sa_id)
        if not trip or trip.get("completed"):
            return None
        arr_ms = int(arrived_at or now_ms())
        actual_min = (arr_ms - trip["started_at"]) / 60000.0
        if actual_min < 0.0 or actual_min > 360.0:
            return None
        init_eta = float(trip["initial_maps_eta_min"])
        delay_min = round(actual_min - init_eta, 1)
        is_late = delay_min > ML_LATE_THRESHOLD_MIN
        did = driver_id or trip.get("driver_id")
        dname = driver_name or trip.get("driver_name")
        cid = call_id or trip.get("call_id")

        trip["completed"] = True
        trip["arrived_at"] = arr_ms
        trip["actual_min"] = round(actual_min, 1)
        trip["delay_min"] = delay_min
        trip["late"] = is_late

        # Online Ridge-regularized SGD update on global travel-time model
        feats = self._features(init_eta, trip.get("dist_km") or 0.0,
                               trip.get("hour", 12), trip.get("weekday", 2))
        pred = sum(w * x for w, x in zip(self.weights, feats))
        err = max(-45.0, min(45.0, actual_min - pred))  # Huber-like clip
        norm_sq = sum(x * x for x in feats) + 1.0
        lr = 0.08 / (1.0 + 0.02 * self.n_samples)
        reg = 0.005
        # Regularize toward prior [0, 1, 0, 0, 0, 0]
        prior = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0]
        self.weights = [
            round(w + lr * (err * x / norm_sq - reg * (w - p)), 6)
            for w, x, p in zip(self.weights, feats, prior)
        ]
        self.n_samples += 1

        # Update per-driver statistics
        if did:
            d = self.drivers.setdefault(did, {
                "name": dname or did,
                "trips": 0,
                "late_count": 0,
                "total_delay_min": 0.0,
                "ema_delay_min": 0.0,
                "streak_late": 0,
                "last_late_call": None,
                "last_late_min": None,
                "last_late_ts": None,
                "history": [],
            })
            if dname:
                d["name"] = dname
            prev_trips = int(d.get("trips") or 0)
            d["trips"] = prev_trips + 1
            d["total_delay_min"] = round(float(d.get("total_delay_min") or 0.0) + delay_min, 2)
            if prev_trips == 0:
                d["ema_delay_min"] = round(delay_min, 2)
            else:
                d["ema_delay_min"] = round(0.35 * delay_min + 0.65 * float(d.get("ema_delay_min") or 0.0), 2)
            if is_late:
                d["late_count"] = int(d.get("late_count") or 0) + 1
                d["streak_late"] = int(d.get("streak_late") or 0) + 1
                d["last_late_call"] = cid
                d["last_late_min"] = delay_min
                d["last_late_ts"] = arr_ms
            else:
                d["streak_late"] = 0
            hist = list(d.get("history") or [])
            hist.append({
                "call_id": cid,
                "sa_id": sa_id,
                "initial_eta_min": round(init_eta, 1),
                "actual_min": round(actual_min, 1),
                "delay_min": delay_min,
                "late": is_late,
                "ts": arr_ms,
            })
            d["history"] = hist[-30:]

        self.save()
        prof = self.driver_profile(did)
        return {
            "sa_id": sa_id,
            "call_id": cid,
            "driver_id": did,
            "driver_name": dname,
            "initial_eta_min": round(init_eta, 1),
            "actual_min": round(actual_min, 1),
            "delay_min": delay_min,
            "late": is_late,
            "late_count": prof["late_count"],
            "total_trips": prof["trips"],
        }


# ---------------- Priority Ordering ----------------
def row_priority_tier(row):
    """8-tier operational dispatch priority (0 = highest, 7 = lowest):
      0: Dispatched > 10 min
      1: En Route standstill > 10 min
      2: En Route passed ETA (given or calculated)
      3: En Route with ETA risk (Maps ETA > given ETA + 10 min)
      4: Dispatched < 10 min and not moving
      5: Normal Dispatched
      6: Normal En Route
      7: Any other status (On Location, Tow Loaded, In Tow, Scheduled, Spotted, On RAP...)
    """
    status = row.get("status") or ""
    chain_second = bool(row.get("chain_second"))
    status_min = row.get("status_min")
    moving = row.get("moving")
    moving_min = row.get("moving_min")
    alerts = set(row.get("alerts") or [])
    disp_thr = builtin_threshold("DISPATCH_OVERDUE", "dispatch_min", DISPATCH_OVERDUE_MIN)
    still_thr = builtin_threshold("STANDING_STILL", "wait_min", STANDSTILL_MIN)

    if status == "Dispatched" and not chain_second:
        if "DISPATCH_OVERDUE" in alerts or (status_min is not None and status_min >= disp_thr):
            return 0
    if status == "En Route":
        if ("STANDING_STILL" in alerts or "FAR_AWAY" in alerts
                or (moving == "STANDSTILL" and (moving_min or 0) >= still_thr)):
            return 1
        if row.get("eta_passed") or "ETA_EXPIRED" in alerts:
            return 2
        if row.get("eta_risk"):
            return 3
    if status == "Dispatched" and not chain_second:
        if moving == "STANDSTILL":
            return 4
        return 5
    if status == "Dispatched":
        return 5
    if status == "En Route":
        return 6
    return 7


def row_priority_key(row, driver_order=None):
    """Sort key putting highest-priority rows first with intuitive tie-breakers."""
    tier = row.get("priority_tier")
    if tier is None:
        tier = row_priority_tier(row)
    if tier == 0:
        sub = -(row.get("status_min") or 0)
    elif tier == 1:
        sub = -(row.get("moving_min") or row.get("status_min") or 0)
    elif tier == 2:
        sub = -(row.get("eta_overdue_min") or row.get("status_min") or 0)
    elif tier == 3:
        sub = -(row.get("eta_risk_diff_min") or 0)
    elif tier in (4, 5, 6):
        sub = -(row.get("status_min") or 0)
    else:
        sub = (driver_order or {}).get(row.get("resource_id"), 10**6)
    return (tier, sub, str(row.get("driver") or ""))


# ---------------- Manual ETA Edit ----------------
def set_manual_eta(state, sa_id, minutes=None, min_hi=None, clear=False):
    """Set or clear a manual ETA (minutes remaining from now) for a service."""
    if not state or not sa_id:
        return {"ok": False, "err": "state or sa_id missing"}
    sa_id = str(sa_id).strip()
    svc = state.services.get(sa_id) or {}
    parent_id = svc.get("parent_id")
    if clear:
        state.etas.pop(sa_id, None)
        if parent_id and (state.etas.get(parent_id) or {}).get("source") == "manual":
            state.etas.pop(parent_id, None)
        try:
            with open(current_paths()["etas"], "w", encoding="utf-8") as f:
                json.dump(state.etas, f)
        except Exception:
            pass
        state.log_event("eta_manual_clear", sa_id=sa_id, call_id=svc.get("call_id"))
        return {"ok": True, "cleared": True}
    try:
        lo = float(minutes)
    except (TypeError, ValueError):
        return {"ok": False, "err": "minutes must be a number"}
    if lo < 0 or lo > 720:
        return {"ok": False, "err": "minutes must be between 0 and 720"}
    hi = lo
    if min_hi is not None and str(min_hi).strip() != "":
        try:
            hi = float(min_hi)
        except (TypeError, ValueError):
            return {"ok": False, "err": "max minutes must be a number"}
        if hi < lo or hi > 720:
            return {"ok": False, "err": "max minutes must be >= minutes and <= 720"}
    now = now_ms()
    lo_i, hi_i = int(round(lo)), int(round(hi))
    text = f"ETA {lo_i} MIN" if hi_i == lo_i else f"ETA {lo_i}-{hi_i} MIN"
    entry = {
        "low": int(now + lo * 60000),
        "high": int(now + hi * 60000),
        "posted": now,
        "text": text,
        "source": "manual",
    }
    state.etas[sa_id] = entry
    try:
        with open(current_paths()["etas"], "w", encoding="utf-8") as f:
            json.dump(state.etas, f)
    except Exception:
        pass
    state.log_event("eta_manual", sa_id=sa_id, call_id=svc.get("call_id"),
                    minutes=lo, min_hi=hi, low=entry["low"], high=entry["high"])
    return {"ok": True, "eta": entry}


def copy_to_system_clipboard(text):
    """Best-effort OS clipboard copy for the local machine (auto-copy share link)."""
    if not text:
        return False
    cmds = []
    if sys.platform == "win32":
        cmds = [["clip"]]
    elif sys.platform == "darwin":
        cmds = [["pbcopy"]]
    else:
        for exe, args in (("wl-copy", []), ("xclip", ["-selection", "clipboard"]), ("xsel", ["-b"])):
            p = shutil.which(exe)
            if p:
                cmds.append([p] + args)
    for cmd in cmds:
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            p.communicate(input=text.encode("utf-8"), timeout=3)
            if p.returncode == 0:
                return True
        except Exception:
            continue
    return False


# ---------------- state ----------------
class State:
    def __init__(self):
        self.services = {}      # sa_id -> dict
        self.drivers = {}       # resource_id -> {name, pos:{lat,lng,t}, history:[...]}
        self.alerts = {}        # alert_key -> alert dict (active)
        self.events_fh = open(EVENTS_FILE, "a", encoding="utf-8")
        self.last_data_ts = 0
        self.last_full_ts = 0   # last full-day load (bulk ingest)
        self.last_reload_ts = 0 # last time watchdog reloaded the console tab
        self.login_required = False
        self.etas = {}          # parent_or_sa_id -> {"low","high","posted","text"}
        try:
            with open(current_paths()["etas"], encoding="utf-8") as f:
                self.etas = json.load(f)
        except Exception:
            pass
        self.eta_fetch = {}     # sa_id -> last autofetch attempt ts
        self._acct_cand_key = None
        self._acct_cand_n = 0
        self.terr_set = set()
        self.rpc_ctx = None    # last apexremote ctx (csrf/vid) for self-serve RPCs
        self.rpc_ctx_action = None   # the action that ctx belongs to (class-bound)
        self.kmi_cache = {}    # ("kmi", sa_id) -> (ts, messages)
        self.roster = {}       # rid -> {"name": ...} — persists across restarts
        try:
            with open(current_paths()["roster"], encoding="utf-8") as _fh:
                self.roster = json.load(_fh)
        except FileNotFoundError:
            pass
        except Exception as e:
            print("roster load failed:", e, flush=True)
        # rids the gantt backfill has already covered in THIS run: while any
        # roster rid is still uncovered the loop sweeps every lane (see below)
        self.backfill_done = set()
        # enrichment via the WO lightbox (Contact/member name); the gantt and
        # SA feeds never carry a person name — persisted across restarts
        self.wo_cache = {}      # parent_id/sa_id -> {"member_name":..., "benefit":..., "fetched": ts}
        self._load_wo_cache()
        self.wo_fetch = {}      # parent_id/sa_id -> (ts, got_html_ok)
        self.feed_times = {}    # sa_id -> {status: epoch_ms} from SA feed
        self.feed_time_fetch = {}  # sa_id -> last attempt ts
        self.dropoff_cache = {}     # sa_id -> "street, city" from lightbox
        self.dropoff_fetch = {}     # sa_id -> last attempt ts
        self.last_movement = {} # resource_id -> "MOVING" | "STANDSTILL" | None
        self.driver_order = {}  # resource_id -> console/gantt appearance order
        self.maps_eta_cache = {}  # sa_id -> cached dual Maps ETA dict
        self.ml = DriverEtaML(current_paths()["ml"])

    def _load_wo_cache(self):
        """Load persisted WO member-name cache for the current account."""
        try:
            with open(current_paths()["wo_cache"], encoding="utf-8") as _fh:
                data = json.load(_fh)
            if isinstance(data, dict):
                cutoff = now_ms() - 24 * 3600 * 1000
                for k, v in data.items():
                    if isinstance(v, dict) and v.get("member_name"):
                        if (v.get("fetched") or 0) >= cutoff or "fetched" not in v:
                            self.wo_cache.setdefault(k, v)
        except FileNotFoundError:
            pass
        except Exception as e:
            print("wo_cache load failed:", e, flush=True)

    def _save_wo_cache(self):
        """Persist WO member-name cache (pruning entries older than 24 h)."""
        try:
            cutoff = now_ms() - 24 * 3600 * 1000
            trimmed = {
                k: v for k, v in self.wo_cache.items()
                if isinstance(v, dict) and v.get("member_name")
                and ((v.get("fetched") or 0) >= cutoff or "fetched" not in v)
            }
            self.wo_cache = trimmed
            with open(current_paths()["wo_cache"], "w", encoding="utf-8") as _fh:
                json.dump(trimmed, _fh, ensure_ascii=False)
        except Exception as e:
            print("wo_cache save failed:", e, flush=True)

    def _resolve_member_name(self, svc):
        """Best-known member name for a service:
          1. wo_cache[parent_id]
          2. inline svc['member_name']
          3. wo_cache[sa_id] (when enriched via SA lightbox)
          4. tow-pair mate's wo_cache / member_name
          5. any sibling service with the same call_id that already has a name
        """
        if not svc:
            return None
        woc = getattr(self, "wo_cache", None) or {}
        pid = svc.get("parent_id")
        if pid and isinstance(woc.get(pid), dict) and woc[pid].get("member_name"):
            return woc[pid]["member_name"]
        if svc.get("member_name"):
            return svc["member_name"]
        sid = svc.get("sa_id")
        if sid and isinstance(woc.get(sid), dict) and woc[sid].get("member_name"):
            return woc[sid]["member_name"]
        mate = self._mate_of(svc) if hasattr(self, "_mate_of") else None
        if mate and mate is not svc:
            mpid = mate.get("parent_id")
            if mpid and isinstance(woc.get(mpid), dict) and woc[mpid].get("member_name"):
                return woc[mpid]["member_name"]
            if mate.get("member_name"):
                return mate["member_name"]
            msid = mate.get("sa_id")
            if msid and isinstance(woc.get(msid), dict) and woc[msid].get("member_name"):
                return woc[msid]["member_name"]
        cid = svc.get("call_id")
        if cid:
            for other in (getattr(self, "services", None) or {}).values():
                if other is svc or other.get("call_id") != cid:
                    continue
                opid = other.get("parent_id")
                if opid and isinstance(woc.get(opid), dict) and woc[opid].get("member_name"):
                    return woc[opid]["member_name"]
                if other.get("member_name"):
                    return other["member_name"]
                osid = other.get("sa_id")
                if osid and isinstance(woc.get(osid), dict) and woc[osid].get("member_name"):
                    return woc[osid]["member_name"]
        return None

    def _ml(self):
        ml = getattr(self, "ml", None)
        if ml is None:
            ml = DriverEtaML(None)
            self.ml = ml
        return ml

    def _maps_eta_for(self, svc, pos, now=None):
        """Return dual Maps ETA dict (Google Maps + Dispatch Maps) for svc/pos."""
        if not pos or pos.get("lat") is None or svc.get("lat") is None:
            return None
        ts = now if now is not None else now_ms()
        dist_m = haversine_m(pos["lat"], pos["lng"], svc["lat"], svc["lng"])
        if dist_m <= AT_LOCATION_RADIUS_M:
            return estimate_maps_eta_local(pos["lat"], pos["lng"], svc["lat"], svc["lng"],
                                           svc.get("fsl_travel_min"), ts)
        cache = getattr(self, "maps_eta_cache", None)
        sa_id = svc.get("sa_id")
        if cache and sa_id in cache:
            c = cache[sa_id]
            moved = haversine_m(pos["lat"], pos["lng"], c["dlat"], c["dlng"])
            svc_moved = haversine_m(svc["lat"], svc["lng"], c["slat"], c["slng"])
            age_ms = ts - (c.get("ts") or 0)
            if moved <= MAPS_ETA_MOVE_M and svc_moved <= 50 and age_ms <= MAPS_ETA_REFRESH_S * 3000:
                return c
        return estimate_maps_eta_local(pos["lat"], pos["lng"], svc["lat"], svc["lng"],
                                       svc.get("fsl_travel_min"), ts)

    def log_event(self, kind, **kw):
        rec = {"ts": now_ms(), "kind": kind, **kw}
        self.events_fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self.events_fh.flush()

    # ---------- data ingestion ----------
    def ingest_delta(self, res):
        self.detect_account(res)
        self.last_data_ts = now_ms()
        lp = unwrap(res.get("updatedLivePositions")) or {}
        for rid, wrap in lp.items():
            pos = unwrap(wrap)
            if not isinstance(pos, dict):
                continue
            d = self.drivers.setdefault(rid, {"name": None, "pos": None, "history": []})
            lat, lng = pos.get("LastKnownLatitude"), pos.get("LastKnownLongitude")
            # LastKnownLocationDate is wall-as-UTC -> normalize to true epoch
            t = sf_ms_to_epoch(pos.get("LastKnownLocationDate")) or now_ms()
            if lat is None or lng is None:
                continue
            prev = d["pos"]
            d["pos"] = {"lat": lat, "lng": lng, "t": t}
            if not d["history"] or d["history"][-1]["t"] != t:
                d["history"].append({"lat": lat, "lng": lng, "t": t})
                # keep 3 hours
                cutoff = now_ms() - 3 * 3600 * 1000
                d["history"] = [h for h in d["history"] if h["t"] >= cutoff]

        gsvc = unwrap(res.get("updatedGanttServices")) or []
        for item in gsvc:
            svc = unwrap(item)
            if isinstance(svc, dict):
                self.ingest_service(svc)

        dgs = unwrap(res.get("deletedGanttServices")) or []
        for item in dgs:
            sid = unwrap(item)
            if isinstance(sid, str) and sid in self.services:
                self.services[sid]["IsDeleted"] = True

    def ingest_service(self, svc):
        f = unwrap(svc.get("Fields")) or svc
        sa_id = f.get("Id") or svc.get("Id")
        if not sa_id:
            return
        prev_status = self.services.get(sa_id, {}).get("status")
        status = f.get("Status")
        rec = self.services.get(sa_id, {
            "first_seen": now_ms(),
            "status_history": [],
            # seed with the record's own last-modified time so alerts don't
            # wait a full status-age after (re)attach; live transitions
            # overwrite this with the observed time
            "status_since": f.get("LastModifiedDate") or now_ms(),
        })
        rec.update({
            "sa_id": sa_id,
            "appt": f.get("AppointmentNumber"),
            "call_id": f.get("D3_Call_ID__c") or f.get("GanttLabel__c"),
            "work_type": coerce_text(f.get("WorkType")),
            "status": status,
            "status_category": f.get("StatusCategory"),
            # wall-as-UTC -> true epoch
            "sched_start": sf_ms_to_epoch(f.get("SchedStartTime")),
            "sched_end": sf_ms_to_epoch(f.get("SchedEndTime")),
            # ActualStartTime = when the driver really went On Location
            # (wall-as-UTC like other Sched* fields) — exact member wait even
            # for services cleared before the tracker started
            "actual_start": sf_ms_to_epoch(f.get("ActualStartTime")),
            "pta": sf_ms_to_epoch(f.get("PTA__c")),
            "street": f.get("Street"),
            "city": f.get("City"),
            "addr": f.get("FSL_Street_City__c"),
            "lat": f.get("Latitude"),
            "lng": f.get("Longitude"),
            "call_type": f.get("WO_Call_Type__c"),
            "work_type_id": coerce_text(f.get("WorkTypeId")),
            "subject": f.get("Subject"),
            "member_name": _extract_member_name(f, svc) or rec.get("member_name"),
            "phone": f.get("Phone_Number__c"),
            "benefit": f.get("Member_Benefit_Level__c"),
            "vehicle": f.get("FSL_Member_Vehicle_Name__c"),
            "gantt_color": f.get("GanttColor__c") or f.get("FSL__GanttColor__c"),
            "resource_id": svc.get("Resource") or f.get("Service_Resource__c"),
            "resource_name": coerce_name(svc.get("ResourceName")) or coerce_name(f.get("Service_Resource__r")),
            "last_modified": f.get("LastModifiedDate"),
            "parent_id": (
                coerce_text(f.get("ParentRecordId"))
                or (coerce_text((unwrap(svc.get("ParentFields")) or {}).get("Id"))
                    if isinstance(unwrap(svc.get("ParentFields")), dict) else None)
                or rec.get("parent_id")
            ),
            "related": svc.get("relatedService1") or f.get("Related_Service__c"),
            "reltype": svc.get("relationshipType"),
            "IsDeleted": f.get("IsDeleted", False),
            "phones": parse_phones(coerce_name(svc.get("ResourceName"))
                                   or coerce_name(f.get("Service_Resource__r"))),
            "territory": (f.get("ServiceTerritory.Name")
                          or (unwrap(f.get("ServiceTerritory")) or {}).get("Name")
                          or (svc.get("ServiceTerritory") or {}).get("Name")),
            "territory_id": (f.get("ServiceTerritoryId")
                             or (svc.get("ServiceTerritory") or {}).get("Id")),
            "fsl_travel_min": (
                _coerce_float(f.get("FSL__EstimatedTravelTime__c"))
                or _coerce_float(f.get("FSL__Approximate_Travel_Time_From__c"))
                or _coerce_float(f.get("EstimatedTravelTime"))
                or _coerce_float(f.get("ApproximateTravelTimeFrom"))
                or _coerce_float(f.get("FSL__EstTravelTime__c"))
            ),
        })

        # roster: remember every resource id ever seen (survives restarts) so the
        # gantt backfill loop can re-poll off-screen lanes
        _rid = rec.get("resource_id")
        if _rid:
            _ph = parse_phones(coerce_name(svc.get("ResourceName")))
            if _rid not in self.roster:
                self.roster[_rid] = {"name": coerce_name(svc.get("ResourceName")) or "",
                                     "phones": _ph}
            elif _ph and self.roster[_rid].get("phones") != _ph:
                self.roster[_rid]["phones"] = _ph
            try:
                # NB: do NOT reuse `f` here — it is the record's field dict in
                # this scope, and a `with open(...) as f` would clobber it for
                # every later use in ingest_service (broke on the first run
                # after the roster path started resolving).
                with open(current_paths()["roster"], "w", encoding="utf-8") as _fh:
                    json.dump(self.roster, _fh)
            except Exception:
                pass

        # bulk-seeded records (full-day load) can't observe live flips: derive
        # arrival/completion estimates from LastModifiedDate so the cleared
        # log still has usable timestamps
        if prev_status is None:
            if status in ARRIVED_STATUSES and not rec.get("arrived_at"):
                rec["arrived_at"] = f.get("LastModifiedDate")
            if status in DONE_STATUSES and not rec.get("cleared_at"):
                rec["cleared_at"] = f.get("LastModifiedDate")
        if status and status != prev_status:
            # 'watch' = a transition we actually saw happen live ('now' is a real
            # event time). 'seed' = the first time we met this record: its
            # status_since comes from LastModifiedDate, which is the record's
            # last WRITE and never a lifecycle event — status_epoch must prefer
            # an exact feed post over it.
            rec["status_history"].append({
                "status": status, "t": now_ms(),
                "source": "watch" if prev_status is not None else "seed"})
            # For a service we just learned about, keep the seeded
            # LastModifiedDate-based status_since (best estimate of when the
            # status actually started). Only a live observed flip gets "now".
            if prev_status is not None:
                rec["status_since"] = now_ms()
            # arrival / completion timestamps for the cleared-services log;
            # live-observed flips are reliable, bulk-seeded estimates are not
            # (LastModifiedDate is the record's last write, not the arrival)
            if status in ARRIVED_STATUSES and not rec.get("arrived_at"):
                rec["arrived_at"] = (now_ms() if prev_status is not None
                                     else (f.get("LastModifiedDate") or now_ms()))
                rec["arrived_live"] = prev_status is not None
            if status in DONE_STATUSES and not rec.get("cleared_at"):
                rec["cleared_at"] = (now_ms() if prev_status is not None
                                     else (f.get("LastModifiedDate") or now_ms()))
            self.log_event("status", appt=rec["appt"], call_id=rec["call_id"],
                           sa_id=rec["sa_id"], related=rec.get("related"),
                           reltype=rec.get("reltype"),
                           driver=rec["resource_name"] if "resource_name" in rec else rec["resource_id"],
                           status=status)
        if rec["resource_id"] and rec.get("resource_name"):
            d = self.drivers.setdefault(rec["resource_id"], {"name": None, "pos": None, "history": []})
            d["name"] = rec["resource_name"]
            if rec.get("phones"):
                d["phones"] = rec["phones"]
        # trim status history
        rec["status_history"] = rec["status_history"][-50:]
        self.services[sa_id] = rec
        # ---- ML trip tracking: record Maps ETA at En Route start, evaluate on arrival ----
        try:
            ml = self._ml()
            rid = rec.get("resource_id")
            d_obj = self.drivers.get(rid) if rid else None
            d_pos = (d_obj or {}).get("pos") if isinstance(d_obj, dict) else None
            if status == "En Route" and d_pos and d_pos.get("lat") is not None and rec.get("lat") is not None:
                me = self._maps_eta_for(rec, d_pos, now_ms())
                if me:
                    ml.record_enroute_start(sa_id, rec, d_pos, me,
                                            started_at=self.status_epoch(rec) or now_ms())
            elif status in ARRIVED_STATUSES and sa_id in ml.enroute_starts:
                arr_t = rec.get("arrived_at") or now_ms()
                res_ml = ml.record_arrival(sa_id, arr_t, driver_id=rid,
                                           driver_name=rec.get("resource_name"),
                                           call_id=rec.get("call_id"))
                if res_ml:
                    self.log_event("ml_arrival", **res_ml)
        except Exception:
            pass

    def ingest_bulk(self, res):
        """Full-day loads (ResourceCalendar / initial Gantt): dict-shaped or list results."""
        self.last_data_ts = now_ms()
        self.last_full_ts = now_ms()
        self.login_required = False
        found = []
        self.detect_account(res)

        def walk(x):
            if isinstance(x, dict):
                if "AppointmentNumber" in x:
                    found.append(x)
                for v in x.values():
                    walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)

        walk(res)
        # remember console order: the sequence resources appear in the gantt
        # payload (the dispatch console renders them in this order)
        for svc in found:
            rid = unwrap(svc.get("Resource")) or (unwrap(svc.get("Fields")) or {}).get("Service_Resource__c")
            if rid and rid not in self.driver_order:
                self.driver_order[rid] = len(self.driver_order)
        for svc in found:
            self.ingest_service(svc)

    # ---------- exact status timing ----------
    def status_epoch(self, svc):
        """Best-known start time of the service's CURRENT status.
        Priority: live-observed flip > exact SA-feed post time > seeded
        LastModifiedDate (Salesforce bumps it on ANY field change, so it can
        read far too recent — Marcos' 24-min dispatch showed as 13)."""
        status = svc.get("status")
        hist = svc.get("status_history") or []
        last = hist[-1] if hist else {}
        observed = last.get("status") == status and last.get("source") == "watch"
        seeded = last.get("status") == status and last.get("source") == "seed"
        ft = (getattr(self, "feed_times", None) or {}).get(svc.get("sa_id")) or {}
        feed_t = ft.get(status)
        if seeded and feed_t:
            # A record we only just met: status_since is its LastModifiedDate,
            # the record's last WRITE, so a re-ingest can push the age far too
            # recent (a 9-min En Route read as 3 min after every restart while
            # the feed's own post sat at 4:14 PM). The feed post IS the event.
            return feed_t
        if observed and svc.get("status_since"):
            # prefer a NEWER exact feed post over the live observation: a missed
            # delta (Spotted -> Dispatched re-dispatch) leaves the observed time
            # older than the truth (Loville: 34 min shown, 3 min real)
            if feed_t and feed_t > svc["status_since"]:
                return feed_t
            return svc["status_since"]
        if status and feed_t:
            return feed_t
        if status == "Dispatched":
            # a live-observed En Route flip implies Dispatched started before it;
            # fall through to seed
            pass
        return svc.get("status_since") or svc.get("last_modified")

    # ---------- account scoping ----------
    TERR_RE = re.compile(r'"ServiceTerritoryId"\s*:\s*"(0Hh[0-9A-Za-z]{12,15})"')

    def _scope_events(self):
        """Point the audit-log handle at the account-scoped file.

        Called on BOTH the first account detection and a later switch. The
        first-load branch used to `return` before reaching the reopen, so the
        handle stayed on the legacy events.jsonl for the whole process while
        state.json was already scoped — the audit trail silently split across
        two files. Tolerates synthetic test states (no events_fh)."""
        fh = getattr(self, "events_fh", None)
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
        try:
            self.events_fh = open(current_paths()["events"], "a", encoding="utf-8")
        except Exception as e:
            print("events file scope failed:", e, flush=True)

    def detect_account(self, raw):
        """Account = the LOGIN, not any single territory: a team's gantt spans
        several territories (631252 HOUSTON EMERGENCY, 631268 ALL AMERICAN, ...),
        and per-lane getServices payloads legitimately carry different ones. A
        real account switch (different portal login) brings a COMPLETELY
        disjoint territory set — only that may wipe state. New territories that
        overlap the known set just join it."""
        global ACCOUNT_KEY, SETTINGS
        text = raw if isinstance(raw, str) else json.dumps(raw)
        terrs = set(self.TERR_RE.findall(text))
        if not terrs:
            return
        if not getattr(self, "terr_set", None):
            self.terr_set = set()
            self.terr_set = terrs
            ACCOUNT_KEY = sorted(terrs)[0][:15]
            self._scope_events()   # first load must scope too, not just switches
            if hasattr(self, "_load_wo_cache") and isinstance(getattr(self, "wo_cache", None), dict):
                self._load_wo_cache()
            if getattr(self, "ml", None) is not None:
                self.ml.path = current_paths()["ml"]
            return
        if terrs & self.terr_set:
            # overlap -> same account; adopt any new territories
            new = terrs - self.terr_set
            if new:
                self.terr_set |= new
            return
        # completely disjoint: only then is this a different account. Require
        # the disjoint set on 2 consecutive multi-service payloads (a stray
        # cross-team lane must not wipe the board).
        if text.count('"AppointmentNumber"') < 2:
            return
        cand_key = getattr(self, "_acct_cand_key", None)
        cand_n = getattr(self, "_acct_cand_n", 0)
        if cand_key == frozenset(terrs):
            self._acct_cand_n = cand_n + 1
        else:
            self._acct_cand_key = frozenset(terrs)
            self._acct_cand_n = 1
        if self._acct_cand_n < 2:
            return
        first = ACCOUNT_KEY is None
        ACCOUNT_KEY = sorted(terrs)[0][:15]
        self.terr_set = set(terrs)   # fresh account -> fresh territory set
        self._scope_events()
        # reset memory so nothing crosses accounts
        self.services.clear()
        self.drivers.clear()
        self.alerts.clear()
        self.etas.clear()
        self.eta_fetch.clear()
        self.driver_order.clear()
        self.wo_cache.clear()
        if isinstance(getattr(self, "wo_fetch", None), dict):
            self.wo_fetch.clear()
        if hasattr(self, "_load_wo_cache"):
            self._load_wo_cache()
        self.dropoff_cache.clear()
        if getattr(self, "maps_eta_cache", None) is not None:
            self.maps_eta_cache.clear()
        self.ml = DriverEtaML(current_paths()["ml"])
        self.cleared_log_list = getattr(self, "cleared_log_list", [])
        self.cleared_log_list.clear()
        load_settings()
        print(f"account: {ACCOUNT_KEY}{'  (first load)' if first else '  SWITCHED — state reset'}", flush=True)

    # ---------- derived view ----------
    def is_external(self, rec):
        """Contractor resources ('198114 - Jamal Awawda') — not our drivers ON THE
        DEFAULT ACCOUNT. Teams that work WITH All American see those units named
        '104416 - Curtis Kees'; per-account settings (numeric_names_external=false)
        keep them on the board. Resource-id blocklist always applies."""
        if rec.get("resource_id") in EXTERNAL_RESOURCE_IDS:
            return True
        if not SETTINGS.get("numeric_names_external", True):
            return False
        return bool(EXTERNAL_NAME_RE.match(rec.get("resource_name") or ""))

    def cleared(self, rec):
        if (rec.get("status") in DONE_STATUSES or rec.get("status") == "Canceled"
                or rec.get("status_category") in ("Completed",)
                or rec.get("IsDeleted")):
            return True
        # never-started service: still 'Scheduled' far past its slot = dead
        # (rescheduled, driver off, silently canceled — the console's date
        # filter simply moves on and no 'Cleared' delta ever arrives)
        if (rec.get("status") == "Scheduled" and rec.get("sched_start")):
            if now_ms() - rec["sched_start"] > STALE_SCHED_HOURS * 3600 * 1000:
                return True
        return False

    def future_day(self, rec):
        """True if the service is Scheduled for a LATER day than today —
        it belongs on tomorrow's board, not today's (reschedules land here)."""
        sched = rec.get("sched_start")
        if not sched or rec.get("status") != "Scheduled":
            return False
        return not dt.datetime.fromtimestamp(sched / 1000, ZONE).date() \
            <= dt.datetime.now(ZONE).date()

    def first_service(self, rid):
        """Service to follow: earliest sched among active services, skipping
        RAP. Tow pairs ('Immediately Follow', often sharing one call ID and
        sometimes the same sched time):
          - head = earlier sched, tie-break by appointment number
          - head active → follow the head, exclude the second (its statuses
            are chain bookkeeping)
          - EXCEPTION: if the head still says 'Dispatched' while the second
            is further along (En Route/On Location/...), the second is the
            live leg — follow it
          - head cleared → the second is followed again (post-check below)
        A followed pair-second gets chain_second=True: its lingering
        'Dispatched' is bookkeeping (no dispatch alert) but its En Route/In Tow
        transitions are real."""
        cands = [s for s in self.services.values()
                 if s.get("resource_id") == rid and not self.cleared(s)
                 and not self.future_day(s) and not self.is_external(s)
                 and (s.get("call_type") or "").upper() != "RAP"]
        if not cands:
            return None
        by_id = {s["sa_id"]: s for s in cands}

        def appt_n(x):
            try:
                return int(str(x.get("appt", "")).replace("SA-", ""))
            except (TypeError, ValueError):
                return 0

        progressed = ("En Route", "On Location", "Tow Loaded", "In Tow")
        excluded, chain_seconds, processed = set(), set(), set()
        for s in cands:
            sid = s["sa_id"]
            if sid in processed:
                continue
            rel_id = s.get("related")
            if (not rel_id or s.get("reltype") != "Immediately Follow"
                    or rel_id not in by_id or rel_id in processed):
                continue
            mate = by_id[rel_id]
            processed.update({sid, mate["sa_id"]})
            s_key = (s.get("sched_start") or 0, appt_n(s))
            m_key = (mate.get("sched_start") or 0, appt_n(mate))
            head, second = (mate, s) if m_key <= s_key else (s, mate)
            if head.get("status") == "Dispatched" \
                    and second.get("status") in progressed:
                # second leg is the live one
                excluded.add(head["sa_id"])
                chain_seconds.add(second["sa_id"])
            else:
                excluded.add(second["sa_id"])
        cands = [s for s in cands if s["sa_id"] not in excluded]
        if not cands:
            return None
        cands.sort(key=lambda s: ((s.get("sched_start") or 0), s.get("appt") or ""))
        svc = cands[0]
        rel_id = svc.get("related")
        if svc["sa_id"] in chain_seconds or (
                rel_id and svc.get("reltype") == "Immediately Follow"):
            head = self.services.get(rel_id) if rel_id else None
            if (svc["sa_id"] in chain_seconds or
                    (head and head.get("resource_id") == rid and self.cleared(head)
                     and (head.get("sched_start") or 0) <= (svc.get("sched_start") or 0))):
                svc["chain_second"] = True
            else:
                svc.pop("chain_second", None)
        else:
            svc.pop("chain_second", None)
        return svc

    def busy_on_rap(self, rid):
        """True if the driver currently has a RAP service in an active-work
        state (Dispatched/En Route/On Location...). A driver on a RAP call
        can't respond to their dispatched regular call — suppress the
        dispatch-overdue alert for it (the dispatch is for their NEXT job)."""
        for s in self.services.values():
            if (s.get("resource_id") == rid
                    and (s.get("call_type") or "").upper() == "RAP"
                    and not self.cleared(s) and not self.future_day(s)):
                return True
        return False

    def driver_name(self, rid):
        d = self.drivers.get(rid)
        if d and d.get("name"):
            return d["name"]
        for s in self.services.values():
            if s.get("resource_id") == rid and s.get("resource_name"):
                return s["resource_name"]
        return rid

    def driver_phones(self, rid):
        """Phone numbers parsed out of this driver's ResourceName, most
        authoritative source first: live driver state -> roster (persists
        across restarts) -> any service currently naming this resource."""
        d = self.drivers.get(rid)
        if d and d.get("phones"):
            return d["phones"]
        r = (getattr(self, "roster", None) or {}).get(rid)
        if r and r.get("phones"):
            return r["phones"]
        for s in self.services.values():
            if s.get("resource_id") == rid and s.get("resource_name"):
                ph = parse_phones(s["resource_name"])
                if ph:
                    return ph
        return []

    def compute_alerts(self):
        now = now_ms()
        active = {}
        disabled = set(SETTINGS.get("disabled_builtins") or [])
        rules = [r for r in (SETTINGS.get("rules") or []) if r.get("enabled", True)]
        # collect all drivers that have any live service
        rids = {s["resource_id"] for s in self.services.values()
                if not self.cleared(s) and not self.future_day(s)
                and not self.is_external(s)
                and s.get("resource_id")}
        for rid in rids:
            name = self.driver_name(rid)
            svc = self.first_service(rid)
            if not svc:
                continue
            status = svc.get("status")
            d = self.drivers.get(rid, {})
            pos = d.get("pos") or {}
            hist = d.get("history") or []
            # distance driver -> service
            dist_m = None
            if pos.get("lat") is not None and svc.get("lat") is not None:
                dist_m = haversine_m(pos["lat"], pos["lng"], svc["lat"], svc["lng"])
            gps_age_min = (now - pos.get("t", 0)) / 60000 if pos.get("t") else None

            base = {"driver": name, "driver_id": rid, "call_id": svc.get("call_id"),
                    "appt": svc.get("appt"), "status": status,
                    "work_type": svc.get("work_type")}
            # chain-second: the tow pair's second leg shows a lingering
            # 'Dispatched' that is bookkeeping, not reality — suppress
            # dispatch/standstill alerts on it (En Route/In Tow are real)
            if svc.get("chain_second"):
                base["chain_second"] = True
                if status == "Dispatched":
                    continue

            # --- dispatch overdue ---
            if status == "Dispatched":
                since = self.status_epoch(svc) or now
                mins = (now - since) / 60000
                base["dispatch_min"] = round(mins, 1)
                if mins >= builtin_threshold("DISPATCH_OVERDUE", "dispatch_min",
                                             DISPATCH_OVERDUE_MIN) \
                        and not self.busy_on_rap(rid) \
                        and "DISPATCH_OVERDUE" not in disabled:
                    key = f"dispatch:{svc['sa_id']}"
                    active[key] = {**base, "type": "DISPATCH_OVERDUE",
                                   "detail": f"Dispatched {mins:.0f} min without En Route",
                                   "level": "urgent", "since": since}

            # --- movement + standstill: EN ROUTE ONLY (on location / in tow
            # are expected to be stationary) ---
            if status == "En Route":
                since = self.status_epoch(svc) or now
                enroute_min = (now - since) / 60000
                base["enroute_min"] = round(enroute_min, 1)
                base["dist_m"] = int(dist_m) if dist_m is not None else None
                base["gps_age_min"] = round(gps_age_min, 1) if gps_age_min is not None else None
                # standing still: all positions in last STANDSTILL_MIN within radius
                still_min = builtin_threshold("STANDING_STILL", "wait_min", STANDSTILL_MIN)
                recent = [h for h in hist if now - h["t"] <= still_min * 60000 * 1.2]
                still = False
                if len(recent) >= 3 and enroute_min >= still_min:
                    span = max(haversine_m(a["lat"], a["lng"], b["lat"], b["lng"])
                               for a in recent for b in recent)
                    still = span <= STANDSTILL_RADIUS_M
                if still:
                    # paired tow: the mate leg's location is the DROP-OFF
                    # point. A standstill far from the pickup but near the
                    # drop-off = car already towed, status not flipped.
                    at_dropoff = False
                    dropoff_m = None
                    mate = self._mate_of(svc)
                    if (mate and mate.get("lat") is not None
                            and pos.get("lat") is not None):
                        dropoff_m = haversine_m(pos["lat"], pos["lng"],
                                                mate["lat"], mate["lng"])
                        at_dropoff = dropoff_m <= AT_LOCATION_RADIUS_M
                    if at_dropoff:
                        pass  # at drop-off = forgot to flip status, not stuck
                    # at the service location = probably forgot to flip status
                    elif dist_m is not None and dist_m <= AT_LOCATION_RADIUS_M:
                        pass  # no alert; shown as AT LOC on the board
                    elif ("FAR_AWAY" not in disabled and dist_m is not None
                          and dist_m >= builtin_threshold("FAR_AWAY", "dist_km",
                                                          FAR_DISTANCE_M)):
                        key = f"far:{svc['sa_id']}"
                        active[key] = {**base, "type": "FAR_AWAY",
                                       "detail": (f"Standstill {still_min:.0f}+ min, "
                                                  f"still {dist_m/1000:.1f} km from service"),
                                       "level": "urgent",
                                       "since": now - STANDSTILL_MIN * 60000}
                    elif "STANDING_STILL" not in disabled:
                        key = f"still:{svc['sa_id']}"
                        active[key] = {**base, "type": "STANDING_STILL",
                                       "detail": (f"No movement > {STANDSTILL_RADIUS_M} m "
                                                  f"in {still_min:.0f} min"),
                                       "level": "urgent",
                                       "since": now - still_min * 60000}

            # --- member waiting (Spotted) ---
            if status == "Spotted":
                since = self.status_epoch(svc) or now
                mins = (now - since) / 60000
                if mins >= builtin_threshold("MEMBER_WAITING", "wait_min",
                                             MEMBER_WAIT_MIN) \
                        and "MEMBER_WAITING" not in disabled:
                    key = f"wait:{svc['sa_id']}"
                    active[key] = {**base, "type": "MEMBER_WAITING",
                                   "detail": f"Member spotted/waiting {mins:.0f} min",
                                   "level": "minor", "since": since}

            # --- ETA expired + still far away ---
            # The driver posted 'ETA n MIN' (current driver, post-dispatch
            # only), the window has passed, and they're still >10 min out
            # (assumed ~40 km/h average tow response speed -> 10 min ~ 6.7 km).
            if status in ("Dispatched", "En Route") and not svc.get("chain_second"):
                eta = (self.etas.get(svc["sa_id"])
                       or self.etas.get(svc.get("parent_id")))
                if eta and eta["posted"] >= (svc.get("status_since") or 0):
                    if ("ETA_EXPIRED" not in disabled and now > eta["high"]
                            and dist_m is not None
                            and dist_m > builtin_threshold("ETA_EXPIRED", "dist_km",
                                                           ETA_EXPIRED_DIST_M)):
                        key = f"etaexp:{svc['sa_id']}"
                        active[key] = {**base, "type": "ETA_EXPIRED",
                                       "detail": (f"ETA {eta['text'].upper()} passed "
                                                  f"{(now - eta['high'])/60000:.0f} min ago, "
                                                  f"still {dist_m/1000:.1f} km out"),
                                       "level": "urgent", "since": eta["high"]}

            # --- user-defined rules ---
            if rules:
                _eta = (self.etas.get(svc["sa_id"])
                        or self.etas.get(svc.get("parent_id")))
                _eta_current = (_eta if _eta and _eta["posted"] >=
                                (svc.get("status_since") or 0) else None)
                _eta_pass_min = None
                if _eta_current and now > _eta_current["high"]:
                    _eta_pass_min = round((now - _eta_current["high"]) / 60000, 1)
                ctx = {"status": status,
                       "eta_exists": bool(_eta_current),
                       "eta_passed_min": _eta_pass_min,
                       "eta_late_min": (round((now - _eta_current["low"]) / 60000, 1)
                                        if _eta_current else None),
                       "enroute_min": base.get("enroute_min"),
                       "dispatch_min": base.get("dispatch_min"),
                       "wait_min": round((now - (svc.get("status_since")
                                         or svc.get("last_modified") or now))/60000, 1),
                       "dist_km": round(dist_m/1000, 2) if dist_m is not None else None,
                       "gps_age_min": round(gps_age_min, 1) if gps_age_min is not None else None,
                       "work_type": svc.get("work_type"),
                       "driver": name,
                       "call_id": svc.get("call_id"),
                       "moving": None}
                for rule in rules:
                    if not rule_matches(rule, ctx):
                        continue
                    key = f"custom:{rule.get('id')}:{svc['sa_id']}"
                    active[key] = {**base, "type": "CUSTOM",
                                   "custom_name": rule.get("name") or "Custom alert",
                                   "detail": rule.get("name") or "Custom alert matched",
                                   "level": rule.get("level") or "minor",
                                   "rule_id": rule.get("id"), "since": now}
        return active

    def cleared_log(self):
        """Callback list (all completed services in the last 12 h; the
        dashboard shows 20 and pages via load-more). Excludes RAP and
        external drivers; tow pairs deduped to one row; one row per
        (call, driver). Canceled services are included but flagged."""
        now = now_ms()
        done = [s for s in self.services.values()
                if s.get("cleared_at") and now - s["cleared_at"] <= 12 * 3600 * 1000
                and (s.get("status") in DONE_STATUSES
                     or s.get("status") == "Canceled")
                and not self.is_external(s)
                and (s.get("call_type") or "").upper() != "RAP"]
        # dedupe tow pairs: 'related' + 'Immediately Follow' = same job
        seen, out = set(), []
        for s in sorted(done, key=lambda x: (x.get("sched_start") or 0,
                                             x.get("appt") or "")):
            rel = s.get("related")
            if rel and rel in {x["sa_id"] for x in done} and s.get("reltype") == "Immediately Follow":
                # both legs of the pair are done: keep only the HEAD
                mate = self.services.get(rel, {})
                h_key = (mate.get("sched_start") or 0, mate.get("appt") or "")
                s_key = (s.get("sched_start") or 0, s.get("appt") or "")
                if s_key > h_key:
                    continue  # this is the second leg — the head represents it
            if s["sa_id"] in seen:
                continue
            seen.add(s["sa_id"])
            wo = self.wo_cache.get(s.get("parent_id")) or {}
            # exact status times from the SA feed (ground truth, works even
            # for services cleared before the tracker watched); merge across
            # the pair (tow legs split the journey: drive leg holds
            # Spotted/Scheduled/On Location, tow leg holds
            # In Tow/Tow Complete/Cleared)
            merged = {}
            leg_ids = [s["sa_id"]]
            if s.get("reltype") == "Immediately Follow" and s.get("related"):
                mate = self.services.get(s["related"])
                if mate:
                    leg_ids.append(mate["sa_id"])
            for lid in leg_ids:
                for k, v in (self.feed_times.get(lid) or {}).items():
                    if k not in merged or v < merged[k]:
                        merged[k] = v
            sched_t = (merged.get("Scheduled") or merged.get("Dispatched")
                       or s.get("sched_start"))
            arrived = (merged.get("On Location") or merged.get("Tow Loaded")
                       or (s.get("arrived_at") if s.get("arrived_live")
                           else None))
            cleared_t = (merged.get("Cleared") or merged.get("Tow Complete")
                         or s.get("cleared_at"))
            # member wait (user's definition): earliest Spotted/Scheduled/
            # Dispatched -> On Location/Tow Loaded (true wait regardless of
            # reassignments). Exact sources only: SA feed ground truth or a
            # flip the tracker watched live.
            starts = [merged[k] for k in ("Spotted", "Scheduled", "Dispatched")
                      if merged.get(k)]
            if arrived and starts:
                wait = round(max(0.0, (arrived - min(starts)) / 60000))
            elif arrived and s.get("arrived_live") and s.get("sched_start"):
                wait = round(max(0.0, (arrived - s["sched_start"]) / 60000))
            else:
                wait = None
            onscene = None
            if cleared_t and arrived:
                onscene = round(max(0.0, (cleared_t - arrived) / 60000))
            out.append({
                "cleared_at": ms_to_central(cleared_t),
                "cleared_ts": cleared_t,
                "call_id": s.get("call_id"),
                "canceled": s.get("status") == "Canceled",
                "member_name": self._resolve_member_name(s),
                "phone": s.get("phone"),
                "benefit": wo.get("benefit") or s.get("benefit"),
                "work_type": (s.get("work_type")
                              or s.get("work_type_id") or s.get("call_type")),
                "vehicle": s.get("vehicle"),
                "driver": (s.get("resource_name") or
                           self.driver_name(s.get("resource_id"))),
                "driver_phones": self.driver_phones(s.get("resource_id")),
                "wait_min": wait,
                "onscene_min": onscene,
                "appt": s.get("appt"),
                "sched_start": ms_to_central(sched_t),
            })
        # one row per (call, driver): later clears of the same call win
        by_call = {}
        for c in out:
            key = (c["call_id"], c["driver"])
            if key not in by_call or c["cleared_ts"] > by_call[key]["cleared_ts"]:
                by_call[key] = c
        out = sorted(by_call.values(), key=lambda x: x["cleared_ts"] or 0,
                     reverse=True)
        return out

    def _mate_of(self, svc):
        """The other leg of a tow pair: forward link (svc.related) or reverse
        (any service whose related == svc.sa_id)."""
        rel = svc.get("related")
        if rel and svc.get("reltype") == "Immediately Follow":
            mate = self.services.get(rel)
            if mate:
                return mate
        # reverse link: the OTHER leg points at us ('Related_Service__c' on the
        # second leg); many payloads only carry the link one way
        for s in self.services.values():
            if (s.get("related") == svc["sa_id"]
                    and s.get("reltype") == "Immediately Follow"):
                return s
        # last resort: same driver + same call, exactly one other leg = pair
        # (the partner may already be cleared — the drop-off address is still
        # valid and it stops the dropoff from flashing then vanishing when the
        # followed leg flips)
        cands = [s for s in self.services.values()
                 if s["sa_id"] != svc["sa_id"]
                 and s.get("resource_id") == svc.get("resource_id")
                 and s.get("call_id") and s.get("call_id") == svc.get("call_id")
                 and not self.future_day(s)]
        return cands[0] if len(cands) == 1 else None

    def _dropoff_of(self, svc):
        """Tow pair drop-off = the DESTINATION leg's address (the later leg of
        the pair — where the car is being towed). Only shown when the followed
        service is the EARLIER leg (drive to member); if the followed service
        is itself the destination leg, the drop-off is already the Address
        column, so None (keeps the display stable across leg flips)."""
        mate = self._mate_of(svc)
        if not mate:
            return None
        # the destination leg = the LATER-scheduled leg of the pair
        my_key = (svc.get("sched_start") or 0, svc.get("appt") or "")
        mate_key = (mate.get("sched_start") or 0, mate.get("appt") or "")
        if my_key >= mate_key:
            return None  # this leg IS the destination
        parts = [p for p in (mate.get("street"), mate.get("city")) if p]
        if parts:
            return ", ".join(parts)
        return self.dropoff_cache.get(mate.get("sa_id"))

    def snapshot(self):
        now = now_ms()
        snap_account = ACCOUNT_KEY
        alerts = self.compute_alerts()
        muted_types = set(SETTINGS.get("muted_types") or [])
        muted_drivers = {x.lower() for x in (SETTINGS.get("muted_drivers") or [])}
        alerts = {k: a for k, a in alerts.items()
                  if a.get("type") not in muted_types
                  and a.get("driver", "").split("(")[0].strip().lower() not in muted_drivers}
        # fire new urgent alerts; play the one-shot chime at most ONCE per batch
        chime_played = False
        for key, a in alerts.items():
            if key not in self.alerts and a["level"] == "urgent":
                fire_toast(a, sound=not chime_played)
                chime_played = True
                self.log_event("alert_fired", **{k: a.get(k) for k in
                                                 ("type", "driver", "call_id", "detail")})
        self.alerts = alerts

        rows = []
        rids = {s["resource_id"] for s in self.services.values()
                if not self.cleared(s) and not self.future_day(s)
                and not self.is_external(s)
                and s.get("resource_id")}
        for rid in rids:
            svc = self.first_service(rid)
            if not svc:
                continue
            status = svc.get("status")
            if self.busy_on_rap(rid) and status in ("Scheduled", "Dispatched"):
                # driver is physically working a RAP call; the visible regular
                # call is just their queued next job
                status = "On RAP"
            d = self.drivers.get(rid, {})
            pos = d.get("pos") or {}
            dist_m = None
            if pos.get("lat") is not None and svc.get("lat") is not None:
                dist_m = haversine_m(pos["lat"], pos["lng"], svc["lat"], svc["lng"])
            since = self.status_epoch(svc)
            # ETA from the newest feed comment (own feed or parent WO feed).
            # Stale ('*') = the post predates this service's current driver
            # being dispatched/en route: another team (or the previous
            # driver) posted it while the call was still Scheduled, or the
            # service was reassigned after the post.
            eta = (self.etas.get(svc["sa_id"])
                   or self.etas.get(svc.get("parent_id")))
            now_c = dt.datetime.now(ZONE)
            if eta:
                lo_c = dt.datetime.fromtimestamp(eta["low"] / 1000, ZONE)
                hi_c = dt.datetime.fromtimestamp(eta["high"] / 1000, ZONE)
                same_day = lo_c.date() == now_c.date()
                fmt = "%I:%M %p" if same_day else "%m/%d %I:%M %p"
                if eta["high"] - eta["low"] < 60000:
                    # single-number ETA ('ETA 25 MIN') — one time, not 'X–X'
                    eta_str = hi_c.strftime(fmt).lstrip("0")
                else:
                    eta_str = f"{lo_c.strftime(fmt)}–{hi_c.strftime('%I:%M %p').lstrip('0')}"
                eta_passed_long = (now_c.timestamp() * 1000 - eta["high"]) > 45 * 60000
                eta_stale = eta["posted"] < svc.get("status_since", 0) \
                    and status in ("Dispatched", "En Route")
                if eta_passed_long and status in ("Dispatched", "En Route",
                                                  "On Location", "Scheduled"):
                    # window ended >45 min ago: no longer an ETA, just noise
                    eta = None
                    eta_str = None
            else:
                eta_str, eta_stale = None, False
            # movement state, straight from GPS history (same rule as the
            # standstill alert): all pings in the window within radius = still.
            # Applies to BOTH En Route and Dispatched: a driver who's moving
            # while still Dispatched forgot to flip; a standstill either way
            # is worth flagging.
            move_state = None
            move_since = None
            hist = d.get("history") or []
            if status in ("En Route", "Dispatched"):
                # AT the service location dominates everything else: a driver
                # parked on the pin is AT LOC even if GPS history spans the
                # drive over (Fernando: arrived 30s ago, span still covered
                # the road) — and it doesn't need 3 fresh pings either.
                if (dist_m is not None
                        and dist_m <= AT_LOCATION_RADIUS_M
                        and pos.get("t")
                        and now - pos["t"] <= GPS_STALE_MIN * 60000):
                    move_state = "AT LOC"
                    move_since = pos.get("t")
                recent = [h for h in hist if now - h["t"] <= STANDSTILL_MIN * 60000 * 1.2]
                if move_state is None and len(recent) >= 3:
                    span = max(haversine_m(a["lat"], a["lng"], b["lat"], b["lng"])
                               for a in recent for b in recent)
                    if span <= STANDSTILL_RADIUS_M:
                        # how long have they been parked: first ping of the
                        # standstill run
                        move_since = recent[0]["t"]
                        # paired tow: near the mate leg's location = at the
                        # drop-off point (car already towed, forgot to flip)
                        mate = self._mate_of(svc)
                        dropoff_near = False
                        if (mate and mate.get("lat") is not None
                                and pos.get("lat") is not None):
                            dropoff_near = haversine_m(
                                pos["lat"], pos["lng"],
                                mate["lat"], mate["lng"]) <= AT_LOCATION_RADIUS_M
                        if dropoff_near:
                            move_state = "AT DROP OFF"
                        # at the service = forgot to flip status, not stuck
                        elif (dist_m is not None
                              and dist_m <= AT_LOCATION_RADIUS_M):
                            move_state = "AT LOC"
                        else:
                            move_state = "STANDSTILL"
                    else:
                        move_state = "MOVING"
                elif move_state is None:
                    # too few fresh pings to judge
                    move_state = None
            # ---- Maps ETA (Google Maps + Dispatch Maps) & ML tracking ----
            ml = self._ml()
            sa_id = svc.get("sa_id")
            maps_info = None
            if status in ("Dispatched", "En Route", "Scheduled", "Spotted"):
                maps_info = self._maps_eta_for(svc, pos, now)
            if status == "En Route" and maps_info and sa_id:
                if sa_id not in ml.enroute_starts:
                    ml.record_enroute_start(sa_id, svc, pos, maps_info,
                                            started_at=since or now)
                else:
                    ml.maybe_upgrade_enroute_start(sa_id, maps_info, now)
            elif status in ARRIVED_STATUSES and sa_id and sa_id in ml.enroute_starts:
                tr_chk = ml.enroute_starts[sa_id]
                if not tr_chk.get("completed"):
                    arr_t = svc.get("arrived_at") or since or now
                    res_ml = ml.record_arrival(sa_id, arr_t, driver_id=rid,
                                               driver_name=self.driver_name(rid),
                                               call_id=svc.get("call_id"))
                    if res_ml:
                        try:
                            self.log_event("ml_arrival", **res_ml)
                        except Exception:
                            pass

            maps_eta_min = maps_info["maps_eta_min"] if maps_info else None
            google_eta_min = maps_info["google_min"] if maps_info else None
            dispatch_eta_min = maps_info["dispatch_min"] if maps_info else None
            maps_eta_at = (ms_to_central(int(now + maps_eta_min * 60000))
                           if maps_eta_min is not None else None)
            ml_eta_min = (ml.predict(rid, maps_eta_min,
                                     (dist_m / 1000.0) if dist_m is not None else 0.0, now)
                          if maps_eta_min is not None else None)
            trip = ml.enroute_starts.get(sa_id) if sa_id else None
            enroute_start_eta_min = trip.get("initial_maps_eta_min") if trip else None

            # ---- ETA passed (given OR calculated) & ETA risk (>10m diff) ----
            given_eta_active = bool(eta is not None and not eta_stale and not svc.get("chain_second"))
            given_eta_passed = bool(given_eta_active and now > eta["high"])
            calc_eta_passed = bool(
                status == "En Route"
                and trip and not trip.get("completed")
                and trip.get("expected_arrival_ms")
                and now > trip["expected_arrival_ms"]
                and (dist_m is None or dist_m > AT_LOCATION_RADIUS_M)
            )
            eta_passed = given_eta_passed or calc_eta_passed
            overdue_cands = []
            if given_eta_passed:
                overdue_cands.append((now - eta["high"]) / 60000.0)
            if calc_eta_passed:
                overdue_cands.append((now - trip["expected_arrival_ms"]) / 60000.0)
            eta_overdue_min = round(max(overdue_cands), 1) if overdue_cands else None

            eta_risk = False
            eta_risk_diff_min = None
            if (status in ("Dispatched", "En Route")
                    and given_eta_active and not given_eta_passed
                    and maps_eta_min is not None):
                given_rem_min = (eta["high"] - now) / 60000.0
                diff_min = round(maps_eta_min - given_rem_min, 1)
                if diff_min > ETA_RISK_DIFF_MIN:
                    eta_risk = True
                    eta_risk_diff_min = diff_min

            ml_prof = ml.driver_profile(rid)
            arrival_late_min = (
                trip.get("delay_min")
                if (trip and trip.get("completed") and trip.get("late"))
                else None
            )
            member_name = self._resolve_member_name(svc)

            row_obj = {
                "driver": self.driver_name(rid),
                "driver_phones": self.driver_phones(rid),
                "member_name": member_name,
                "member_phone": svc.get("phone"),
                "resource_id": rid,
                "sa_id": sa_id,
                "group": (svc.get("territory") or "").strip(),
                "call_id": svc.get("call_id"),
                "appt": svc.get("appt"),
                "work_type": svc.get("work_type"),
                "status": status,
                "chain_second": bool(svc.get("chain_second")),
                "moving": move_state,
                "moving_min": round((now - move_since) / 60000) if move_since else None,
                "vehicle": svc.get("vehicle"),
                "eta": eta_str,
                "eta_stale": eta_stale,
                "eta_low": eta["low"] if eta else None,
                "eta_high": eta["high"] if eta else None,
                "eta_source": eta.get("source") if eta else None,
                "maps_eta_min": maps_eta_min,
                "google_eta_min": google_eta_min,
                "dispatch_eta_min": dispatch_eta_min,
                "maps_eta_at": maps_eta_at,
                "google_eta_source": maps_info["google_source"] if maps_info else None,
                "dispatch_eta_source": maps_info["dispatch_source"] if maps_info else None,
                "ml_eta_min": ml_eta_min,
                "enroute_start_eta_min": enroute_start_eta_min,
                "eta_passed": eta_passed,
                "given_eta_passed": given_eta_passed,
                "calc_eta_passed": calc_eta_passed,
                "eta_overdue_min": eta_overdue_min,
                "eta_risk": eta_risk,
                "eta_risk_diff_min": eta_risk_diff_min,
                "ml_late_count": ml_prof["late_count"],
                "ml_trips": ml_prof["trips"],
                "ml_avg_delay_min": ml_prof["avg_delay_min"],
                "ml_late_prob": ml_prof["late_prob"],
                "ml_streak_late": ml_prof["streak_late"],
                "ml_last_late_call": ml_prof["last_late_call"],
                "ml_last_late_min": ml_prof["last_late_min"],
                "arrival_late_min": arrival_late_min,
                "driver_lat": pos.get("lat"),
                "driver_lng": pos.get("lng"),
                "svc_lat": svc.get("lat"),
                "svc_lng": svc.get("lng"),
                "status_min": round((now - since) / 60000, 1) if since else None,
                "address": svc.get("street"),
                "dropoff": self._dropoff_of(svc),
                "dist_km": round(dist_m / 1000, 1) if dist_m is not None else None,
                "gps_age_min": round((now - pos.get("t", 0)) / 60000, 1) if pos.get("t") else None,
                # the console's own Gantt bar colour for this service — the
                # dispatch board paints red/orange = high-risk, green = normal
                "gantt_color": svc.get("gantt_color"),
                # RED ALERT SERVICE = the console paints this bar red/orange.
                # NOT the tracker's own alerts: a green bar with a
                # DISPATCH_OVERDUE alert is not a console red alert.
                "red_alert": console_red_alert(svc.get("gantt_color")),
                "alerts": [alert_label(a) for k, a in alerts.items()
                           if a["driver_id"] == rid],
            }
            row_obj["priority_tier"] = row_priority_tier(row_obj)
            rows.append(row_obj)
        rows.sort(key=lambda r: row_priority_key(r, getattr(self, "driver_order", None)))
        return {
            "generated_at": now,
            "generated_central": ms_to_central(now),
            "houston_period": houston_day_period(now),
            "last_data_age_s": (now - self.last_data_ts) / 1000 if self.last_data_ts else None,
            "alerts": list(alerts.values()),
            "rows": rows,
            "cleared": self.cleared_log(),
            "account_key": snap_account,
        }


# ---------------- toast ----------------
# ---- alert sound: modern Ford F-150 one-shot chime -------------------------
# Synthesizes the warm 3-note descending A-major triad chime (A5 -> E5 -> C#5,
# "doo-doo-doo", played ONCE only with smooth overlapping bell-piano sustain)
# using Python stdlib only (no external audio assets or pip packages).
# Played identically on Windows, Linux, and macOS — and mirrored via Web Audio
# in dashboard.html for browser notifications.
F150_CHIME_NOTES = (
    (880.00, 0.000, 0.58),   # A5
    (659.25, 0.175, 0.58),   # E5
    (554.37, 0.350, 0.78),   # C#5
)
F150_CHIME_DURATION_S = 1.15
F150_CHIME_SAMPLE_RATE = 44100
DEFAULT_CHIME_PATH = os.path.join(tempfile.gettempdir(), "fsl_f150_chime_v1.wav")


def synthesize_f150_chime_pcm(sample_rate=F150_CHIME_SAMPLE_RATE):
    """Synthesize a single one-shot modern Ford F-150 chime (A5->E5->C#5)
    as 16-bit signed mono PCM bytes."""
    n_samples = int(round(F150_CHIME_DURATION_S * sample_rate))
    buf = [0.0] * n_samples
    two_pi = 2.0 * math.pi
    attack_s = 0.008

    for freq, start_s, dur_s in F150_CHIME_NOTES:
        i0 = int(round(start_s * sample_rate))
        i1 = min(n_samples, int(round((start_s + dur_s) * sample_rate)))
        for i in range(i0, i1):
            t = (i - i0) / sample_rate
            att = (t / attack_s) if t < attack_s else 1.0
            # Warm electric-piano / automotive chime harmonics with smooth decay
            val = (
                1.00 * math.sin(two_pi * freq * t) * math.exp(-t / 0.25)
                + 0.24 * math.sin(two_pi * 2.0 * freq * t) * math.exp(-t / 0.13)
                + 0.06 * math.sin(two_pi * 3.0 * freq * t) * math.exp(-t / 0.06)
                + 0.07 * math.sin(two_pi * 0.5 * freq * t) * math.exp(-t / 0.20)
            )
            buf[i] += att * val

    # Smooth 25 ms tail fade-out to avoid any end-of-buffer click
    fade_n = min(n_samples, int(round(0.025 * sample_rate)))
    for k in range(fade_n):
        idx = n_samples - fade_n + k
        buf[idx] *= 0.5 * (1.0 + math.cos(math.pi * k / fade_n))

    peak = max((abs(x) for x in buf), default=1.0) or 1.0
    scale = (0.78 * 32767.0) / peak
    pcm = [max(-32767, min(32767, int(round(x * scale)))) for x in buf]
    return struct.pack(f"<{len(pcm)}h", *pcm)


def ensure_f150_chime_wav(path=None):
    """Ensure the one-shot F-150 chime WAV exists on disk and return its path."""
    target = path or DEFAULT_CHIME_PATH
    try:
        if os.path.exists(target) and os.path.getsize(target) > 44:
            return target
        pcm = synthesize_f150_chime_pcm()
        tmp = target + f".tmp.{os.getpid()}"
        with wave.open(tmp, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(F150_CHIME_SAMPLE_RATE)
            wf.writeframes(pcm)
        os.replace(tmp, target)
        return target
    except Exception:
        return None


def alert_sound_path():
    """Resolved alert sound file: $FSL_TOAST_SOUND override or F-150 chime WAV."""
    override = os.environ.get("FSL_TOAST_SOUND")
    if override and os.path.exists(override):
        return override
    return ensure_f150_chime_wav()


def alert_sound_commands():
    """Candidate argv lists to play the alert chime ONCE, best first. [] = silent."""
    if os.environ.get("FSL_TOAST_SILENT") == "1":
        return []
    path = alert_sound_path()
    if not path or not os.path.exists(path):
        return []
    cmds = []
    if sys.platform == "darwin":
        exe = shutil.which("afplay")
        if exe:
            cmds.append([exe, path])
        return cmds
    for player, args in (
        ("pw-play", [path]),
        ("paplay", [path]),
        ("aplay", ["-q", path]),
        ("ffplay", ["-nodisp", "-autoexit", "-loglevel", "quiet", path]),
        ("canberra-gtk-play", ["-f", path]),
    ):
        exe = shutil.which(player)
        if exe:
            cmds.append([exe, *args])
    return cmds


def play_alert_sound():
    """Play the one-shot alert chime; never raise (a silent box still gets the toast)."""
    for cmd in alert_sound_commands():
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception:
            continue
    return False


def _windows_toast_ps(title, body, wav_path=None):
    """Build PowerShell script for a Windows toast with optional one-shot chime.
    Always mutes the OS default toast ding (<audio silent="true"/>) so only
    our single F-150 chime plays (never double-beeping)."""
    t_esc = str(title).replace("'", "''")
    b_esc = str(body).replace("'", "''")
    sound_line = ""
    if wav_path:
        w_esc = str(wav_path).replace("'", "''")
        sound_line = f"(New-Object System.Media.SoundPlayer '{w_esc}').PlaySync()"
    return f"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$t = $xml.GetElementsByTagName('text')
$t.Item(0).AppendChild($xml.CreateTextNode('{t_esc}')) | Out-Null
$t.Item(1).AppendChild($xml.CreateTextNode('{b_esc}')) | Out-Null
$audio = $xml.CreateElement('audio')
$audio.SetAttribute('silent', 'true')
$xml.DocumentElement.AppendChild($audio) | Out-Null
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('FSL Tracker').Show($toast)
{sound_line}
"""


def fire_toast(alert, sound=True):
    tname = alert.get('custom_name') or alert['type']
    title = f"{tname} - {alert.get('driver', '?')}"
    body = f"{alert.get('detail', '')} (call {alert.get('call_id', '?')})"
    if sys.platform != "win32":
        # Linux / macOS: desktop notification + one-shot F-150 chime.
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["osascript", "-e",
                                  f'display notification {json.dumps(body)} with title {json.dumps(title)}'])
            else:
                subprocess.Popen(["notify-send", "-a", "FSL Tracker", title, body])
            if sound:
                play_alert_sound()
        except Exception as e:
            print("toast failed:", e, flush=True)
        return
    wav = None
    if sound and os.environ.get("FSL_TOAST_SILENT") != "1":
        wav = alert_sound_path()
    ps = _windows_toast_ps(title, body, wav)
    try:
        subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                         creationflags=0x08000000)  # CREATE_NO_WINDOW
    except Exception as e:
        print("toast failed:", e, flush=True)


# ---------------- Pure-Python QR Code (ISO/IEC 18004, Byte Mode, EC M) ------
# Zero external dependencies: encodes shareable phone links (Versions 1..10,
# up to 213 UTF-8 bytes) as crisp self-contained SVG with quiet zone so phones
# scan reliably in both dark and light dashboard themes.
_QR_GF_EXP = [1] * 512
_QR_GF_LOG = [0] * 256
_x = 1
for _i in range(1, 255):
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
    _QR_GF_EXP[_i] = _x
    _QR_GF_LOG[_x] = _i
for _i in range(255, 512):
    _QR_GF_EXP[_i] = _QR_GF_EXP[_i - 255]

# Version -> (ec_cw_per_block, g1_blocks, g1_data_cw, g2_blocks, g2_data_cw, align_centers)
_QR_VER_M = {
    1:  (10, 1, 16, 0,  0, ()),
    2:  (16, 1, 28, 0,  0, (6, 18)),
    3:  (26, 1, 44, 0,  0, (6, 22)),
    4:  (18, 2, 32, 0,  0, (6, 26)),
    5:  (24, 2, 43, 0,  0, (6, 30)),
    6:  (16, 4, 27, 0,  0, (6, 34)),
    7:  (18, 4, 31, 0,  0, (6, 22, 38)),
    8:  (22, 2, 38, 2, 39, (6, 24, 42)),
    9:  (22, 3, 36, 2, 37, (6, 26, 46)),
    10: (26, 4, 43, 1, 44, (6, 28, 50)),
}

_QR_MASKS = (
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
    lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
)


def _qr_rs_ec(data, ec_len):
    gen = [1]
    for i in range(ec_len):
        ng = [0] * (len(gen) + 1)
        root = _QR_GF_EXP[i]
        for j, c in enumerate(gen):
            ng[j] ^= c
            if c:
                ng[j + 1] ^= _QR_GF_EXP[_QR_GF_LOG[c] + _QR_GF_LOG[root]]
        gen = ng
    rem = [0] * ec_len
    for b in data:
        factor = b ^ rem[0]
        rem = rem[1:] + [0]
        if factor:
            lf = _QR_GF_LOG[factor]
            for j, g in enumerate(gen[1:]):
                if g:
                    rem[j] ^= _QR_GF_EXP[lf + _QR_GF_LOG[g]]
    return rem


def _qr_bch(val, poly, shift):
    rem = val << shift
    msb = poly.bit_length() - 1
    while rem.bit_length() - 1 >= msb:
        rem ^= poly << (rem.bit_length() - 1 - msb)
    return (val << shift) | rem


def _qr_penalty(grid):
    n = len(grid)
    score = 0
    for r in range(n):
        run = 1
        for c in range(1, n):
            if grid[r][c] == grid[r][c - 1]:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run = 1
        if run >= 5:
            score += run - 2
    for c in range(n):
        run = 1
        for r in range(1, n):
            if grid[r][c] == grid[r - 1][c]:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run = 1
        if run >= 5:
            score += run - 2
    for r in range(n - 1):
        for c in range(n - 1):
            v = grid[r][c]
            if v == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3
    pat1 = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    pat2 = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    for r in range(n):
        row = tuple(grid[r])
        for c in range(n - 10):
            sl = row[c:c + 11]
            if sl == pat1 or sl == pat2:
                score += 40
    for c in range(n):
        col = tuple(grid[r][c] for r in range(n))
        for r in range(n - 10):
            sl = col[r:r + 11]
            if sl == pat1 or sl == pat2:
                score += 40
    dark = sum(sum(row) for row in grid)
    k = abs(dark * 20 - n * n * 10) // (n * n)
    return score + k * 10


def make_qr_matrix(text):
    """Encode UTF-8 text into a QR code module matrix (list of rows of 0/1)."""
    payload = str(text or "").encode("utf-8")
    ver = None
    for v in range(1, 11):
        ec_cw, g1b, g1d, g2b, g2d, _al = _QR_VER_M[v]
        data_cap = g1b * g1d + g2b * g2d
        cci_bits = 8 if v <= 9 else 16
        if 4 + cci_bits + len(payload) * 8 <= data_cap * 8:
            ver = v
            break
    if ver is None:
        raise ValueError("QR payload too long (>213 UTF-8 bytes)")

    ec_cw, g1b, g1d, g2b, g2d, aligns = _QR_VER_M[ver]
    data_cap = g1b * g1d + g2b * g2d
    cci_bits = 8 if ver <= 9 else 16

    bits = []
    def _push(val, width):
        for i in range(width - 1, -1, -1):
            bits.append((val >> i) & 1)

    _push(0b0100, 4)                 # Byte mode
    _push(len(payload), cci_bits)
    for b in payload:
        _push(b, 8)
    cap_bits = data_cap * 8
    _push(0, min(4, cap_bits - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    data_bytes = [
        sum(bits[i + j] << (7 - j) for j in range(8))
        for i in range(0, len(bits), 8)
    ]
    pad = (0xEC, 0x11)
    pi = 0
    while len(data_bytes) < data_cap:
        data_bytes.append(pad[pi])
        pi ^= 1

    blocks, ecs, pos = [], [], 0
    for count, dlen in ((g1b, g1d), (g2b, g2d)):
        for _ in range(count):
            blk = data_bytes[pos:pos + dlen]
            pos += dlen
            blocks.append(blk)
            ecs.append(_qr_rs_ec(blk, ec_cw))

    codewords = []
    max_d = max(len(b) for b in blocks)
    for i in range(max_d):
        for b in blocks:
            if i < len(b):
                codewords.append(b[i])
    for i in range(ec_cw):
        for e in ecs:
            codewords.append(e[i])

    n = 17 + 4 * ver
    base = [[0] * n for _ in range(n)]
    func = [[False] * n for _ in range(n)]

    def _set_func(r, c, val):
        if 0 <= r < n and 0 <= c < n:
            base[r][c] = 1 if val else 0
            func[r][c] = True

    def _finder(r0, c0):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < n and 0 <= c < n:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_ring = dr in (0, 6) or dc in (0, 6)
                    in_core = 2 <= dr <= 4 and 2 <= dc <= 4
                    _set_func(r, c, in_outer and (on_ring or in_core))

    _finder(0, 0)
    _finder(0, n - 7)
    _finder(n - 7, 0)

    for r in aligns:
        for c in aligns:
            if (r == 6 and c == 6) or (r == 6 and c == n - 7) or (r == n - 7 and c == 6):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    _set_func(r + dr, c + dc, max(abs(dr), abs(dc)) != 1)

    for i in range(8, n - 8):
        _set_func(6, i, i % 2 == 0)
        _set_func(i, 6, i % 2 == 0)

    # Reserve format areas + dark module
    for i in range(9):
        if i != 6:
            _set_func(8, i, 0)
            _set_func(i, 8, 0)
    for i in range(8):
        _set_func(8, n - 1 - i, 0)
        _set_func(n - 1 - i, 8, 0)
    _set_func(n - 8, 8, 1)

    if ver >= 7:
        vbits = _qr_bch(ver, 0x1F25, 12)
        for i in range(18):
            bit = (vbits >> i) & 1
            a = n - 11 + (i % 3)
            b = i // 3
            _set_func(b, a, bit)
            _set_func(a, b, bit)

    stream = []
    for cw in codewords:
        for i in range(7, -1, -1):
            stream.append((cw >> i) & 1)

    idx = 0
    up = True
    col = n - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows_iter = range(n - 1, -1, -1) if up else range(n)
        for r in rows_iter:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    base[r][c] = stream[idx] if idx < len(stream) else 0
                    idx += 1
        col -= 2
        up = not up

    def _apply_format(g, mask_id):
        # EC Level M = 0b00
        fmt = _qr_bch((0b00 << 3) | mask_id, 0x537, 10) ^ 0x5412
        tl = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
              (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
        br = [(n - 1, 8), (n - 2, 8), (n - 3, 8), (n - 4, 8), (n - 5, 8),
              (n - 6, 8), (n - 7, 8), (8, n - 8), (8, n - 7), (8, n - 6),
              (8, n - 5), (8, n - 4), (8, n - 3), (8, n - 2), (8, n - 1)]
        for i in range(15):
            bit = (fmt >> (14 - i)) & 1
            r1, c1 = tl[i]
            r2, c2 = br[i]
            g[r1][c1] = bit
            g[r2][c2] = bit

    best_grid, best_score = base, None
    for mid, mfn in enumerate(_QR_MASKS):
        g = [row[:] for row in base]
        for r in range(n):
            for c in range(n):
                if not func[r][c] and mfn(r, c):
                    g[r][c] ^= 1
        _apply_format(g, mid)
        sc = _qr_penalty(g)
        if best_score is None or sc < best_score:
            best_score = sc
            best_grid = g
    return best_grid


def make_qr_svg(text, border=4):
    """Render UTF-8 text as a crisp inline SVG QR code with white quiet zone."""
    if not text:
        return None
    grid = make_qr_matrix(text)
    n = len(grid)
    vb = n + 2 * border
    parts = []
    for r, row in enumerate(grid):
        y = r + border
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                parts.append(f"M{start + border} {y}h{c - start}v1h-{c - start}z")
            else:
                c += 1
    d = "".join(parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vb} {vb}" '
        f'width="180" height="180" shape-rendering="crispEdges" role="img" '
        f'aria-label="QR code">'
        f'<rect width="100%" height="100%" fill="#ffffff"/>'
        f'<path fill="#000000" d="{d}"/></svg>'
    )


# ---------------- share link (cloudflared quick tunnel) ----------------
# A temporary public link to this dashboard, driven from the dashboard's own
# Share button. cloudflared is a CHILD of this process, so stopping the tracker
# takes the tunnel down with it — a share link can never outlive the tracker.
# That process relationship is the whole reason this lives here rather than in a
# launcher script.
#
# start/stop are REFUSED for requests that arrived through the tunnel, so a
# viewer holding the link cannot open or kill your tunnel; they get /share with
# local=false and the dashboard hides the controls. cloudflared reaches this
# server from 127.0.0.1, so a source-address test would be useless — the
# Cloudflare-added headers are the only usable signal.
SHARE: dict = {"proc": None, "url": None, "qr_svg": None, "error": None, "started": None}
SHARE_LOCK = threading.Lock()


def share_cloudflared():
    """Locate cloudflared: $FSL_CLOUDFLARED, then PATH, then the repo's own copy."""
    env = os.environ.get("FSL_CLOUDFLARED")
    if env and os.path.exists(env):
        return env
    found = shutil.which("cloudflared")
    if found:
        return found
    exe = "cloudflared.exe" if sys.platform == "win32" else "cloudflared"
    for folder in ("windows", "linux"):
        p = os.path.join(BASE, folder, "tools", exe)
        if os.path.exists(p):
            return p
    return None


def share_from_tunnel(headers):
    """True when this request arrived through the share link.

    cloudflared reaches this server from 127.0.0.1, so the source address cannot
    distinguish a viewer from a local one — Cloudflare's own added headers can.
    """
    return bool(headers.get("CF-Connecting-IP") or headers.get("X-Forwarded-IP")
                or headers.get("X-Forwarded-For"))


def share_command(cf):
    """argv for the quick tunnel. Split out so tests can substitute a fake."""
    return [cf, "tunnel", "--url", "http://127.0.0.1:8787", "--no-autoupdate"]


def _share_status_locked():
    proc = SHARE.get("proc")
    active = bool(proc) and proc.poll() is None
    url = SHARE.get("url") if active else None
    qr = SHARE.get("qr_svg") if (active and url) else None
    if active and url and not qr:
        try:
            qr = make_qr_svg(url)
            SHARE["qr_svg"] = qr
        except Exception:
            qr = None
    return {"active": active,
            "url": url,
            "qr_svg": qr,
            "error": SHARE.get("error"),
            "started": SHARE.get("started") if active else None}


def share_status():
    with SHARE_LOCK:
        return _share_status_locked()


def _share_reader(proc):
    """cloudflared reports the public url on its log, not over a pipe protocol."""
    tail = []
    try:
        for line in proc.stdout:
            line = line.rstrip("\n")
            tail.append(line)
            del tail[:-10]
            if SHARE.get("url") is None:
                m = re.search(r"https://[a-z0-9][a-z0-9-]*\.trycloudflare\.com", line)
                if m:
                    url = m.group(0)
                    try:
                        qr_svg = make_qr_svg(url)
                    except Exception:
                        qr_svg = None
                    with SHARE_LOCK:
                        SHARE["url"] = url
                        SHARE["qr_svg"] = qr_svg
                    # Auto-copy newly generated share link on the local machine
                    try:
                        copy_to_system_clipboard(url)
                    except Exception:
                        pass
    except Exception:
        pass
    with SHARE_LOCK:
        if SHARE.get("proc") is proc:
            code = proc.poll()
            SHARE["proc"] = None
            SHARE["url"] = None
            SHARE["qr_svg"] = None
            SHARE["started"] = None
            if code not in (0, None):
                SHARE["error"] = "cloudflared exited (%s): %s" % (
                    code, (tail[-1][:200] if tail else "no output"))


def share_start():
    with SHARE_LOCK:
        proc = SHARE.get("proc")
        if proc and proc.poll() is None:
            return _share_status_locked()
        cf = share_cloudflared()
        if not cf:
            return {"active": False, "url": None, "qr_svg": None, "started": None,
                    "error": "cloudflared not found (looked on PATH, then in "
                             "windows/tools/ and linux/tools/)"}
        cmd = share_command(cf)
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = 0x08000000          # CREATE_NO_WINDOW
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL,
                                 text=True, bufsize=1, **kwargs)
        except Exception as e:
            return {"active": False, "url": None, "qr_svg": None, "started": None,
                    "error": "could not start cloudflared: %s" % e}
        SHARE.update(proc=p, url=None, qr_svg=None, error=None, started=time.time())
    threading.Thread(target=_share_reader, args=(p,), daemon=True).start()
    return share_status()


def share_stop():
    with SHARE_LOCK:
        p = SHARE.get("proc")
        SHARE.update(proc=None, url=None, qr_svg=None, error=None, started=None)
    if p and p.poll() is None:
        try:
            p.terminate()
            try:
                p.wait(timeout=5)
            except Exception:
                p.kill()
        except Exception:
            pass
    return {"active": False, "url": None, "qr_svg": None, "started": None, "error": None}


# A normal exit (Ctrl-C, quit) runs this; a systemd stop kills the whole cgroup,
# cloudflared included, even when no Python cleanup gets to run.
atexit.register(share_stop)


# ---------------- CDP listener ----------------
async def run():
    state = State()
    globals()["STATE_REF"] = state
    last_snapshot = 0
    msg_id = 0
    pending = {}
    sessions = {}
    req_meta = {}

    ws_url = cdp_browser_ws()
    if not ws_url:
        # NOT SystemExit: SystemExit derives from BaseException, so the
        # reconnect loop below (`except Exception`) would not catch it and the
        # whole process would DIE every time the console browser restarts —
        # leaving the board silently dark on any machine without systemd to
        # restart it. Print the instructions once, then raise a normal error so
        # the loop keeps retrying.
        global _NO_BROWSER_WARNED
        if not _NO_BROWSER_WARNED:
            _NO_BROWSER_WARNED = True
            print("=" * 60, flush=True)
            print("CANNOT REACH THE CONSOLE BROWSER.", flush=True)
            print("  tried http://127.0.0.1:%d/json/version" % CDP_HTTP_PORT, flush=True)
            print("  tried %s/DevToolsActivePort" % CDP_PROFILE_DIR, flush=True)
            if sys.platform == "win32":
                print("Fix: double-click windows\\start.bat — it launches Chrome with", flush=True)
                print("the dispatch console, starts this tracker, and opens the dashboard.", flush=True)
                print("Keep that Chrome window OPEN.", flush=True)
            else:
                print("Fix: run ./linux/start.sh — it launches the browser with the", flush=True)
                print("dispatch console and starts this tracker. Keep that window", flush=True)
                print("OPEN.", flush=True)
            print("=" * 60, flush=True)
            print("Retrying every 5s — no action needed once it is back.", flush=True)
        raise RuntimeError("console browser not reachable")
    _NO_BROWSER_WARNED = False

    async with websockets.connect(ws_url, max_size=256 * 1024 * 1024,
                                  ping_interval=20) as ws:

        async def send(method, params=None, session_id=None, future=None):
            nonlocal msg_id
            msg_id += 1
            m = {"id": msg_id, "method": method, "params": params or {}}
            if session_id:
                m["sessionId"] = session_id
            if future:
                pending[msg_id] = future
            await ws.send(json.dumps(m))

        async def call(method, params=None, session_id=None, timeout=15):
            fut = asyncio.get_running_loop().create_future()
            await send(method, params, session_id, fut)
            return await asyncio.wait_for(fut, timeout)

        async def get_body(sid, rid_):
            meta = req_meta.get(rid_)
            if not meta:
                return None, None
            try:
                res = await call("Network.getResponseBody", {"requestId": rid_},
                                 sid, timeout=10)
                return res.get("body", ""), meta
            except Exception:
                return None, meta

        async def handle_response(sid, rid_):
            body, meta = await get_body(sid, rid_)
            if not body or not meta:
                return
            url = meta.get("url", "")
            # ---- WO/SA lightbox pages: passively capture member name ----
            if "/apex/fsl__vf0999_workorderlightbox" in url or \
               "/apex/fsl__vf002_serviceexpertlightboxform" in url:
                m = re.search(r"[?&]id=([0-9A-Za-z]+)", url)
                rec_id = m.group(1) if m else None
                if rec_id:
                    info = parse_wo_lightbox(body)
                    if info.get("member_name"):
                        info["fetched"] = now_ms()
                        state.wo_cache[rec_id] = info
                        if info.get("parent_id"):
                            state.wo_cache[info["parent_id"]] = info
                        state._save_wo_cache()
                return
            # ---- chatter feed pages: extract ETA comments ----
            if "/apex/fsl__vf0993_servicechatter" in url or \
               "/apex/fsl__vf0996_workorderchatter" in url:
                m = re.search(r"[?&]id=([0-9A-Za-z]+)", url)
                rec_id = m.group(1) if m else None
                eta = parse_eta_from_feed(body, now_ms())
                if eta and rec_id:
                    prev = state.etas.get(rec_id)
                    if not prev or eta["posted"] > prev["posted"]:
                        state.etas[rec_id] = eta
                        try:
                            with open(current_paths()["etas"], "w", encoding="utf-8") as f:
                                json.dump(state.etas, f)
                        except Exception:
                            pass
                        state.log_event("eta", record_id=rec_id, text=eta["text"],
                                        low=eta["low"], high=eta["high"])
                return
            try:
                state.detect_account(body)  # raw body carries ServiceTerritoryId
                obj = json.loads(body)
            except Exception:
                return
            try:
                if "apexremote" in url and isinstance(obj, list) and obj:
                    entry = obj[0]
                    action = entry.get("action", "")
                    res = entry.get("result")
                    if not isinstance(res, (dict, list)):
                        return
                    if isinstance(res, dict) and "updatedLivePositions" in res:
                        state.ingest_delta(res)
                    else:
                        state.ingest_bulk(res)
            except Exception:
                print("parse error:", traceback.format_exc()[:400], flush=True)

        async def handle(msg, sid):
            method = msg.get("method", "")
            params = msg.get("params", {})
            if method == "Target.attachedToTarget":
                ti = params["targetInfo"]
                sessions[params["sessionId"]] = {"type": ti["type"], "url": ti["url"]}
                if ti["type"] in ("page", "iframe", "webview"):
                    try:
                        await call("Network.enable", {}, params["sessionId"], timeout=5)
                    except Exception:
                        pass
            elif method == "Network.requestWillBeSent":
                req_meta[params["requestId"]] = {
                    "url": params["request"]["url"],
                    "method": params["request"]["method"],
                }
                pd = params["request"].get("postData") or ""
                if "apexremote" in params["request"]["url"] and '"ctx"' in pd:
                    try:
                        _body = json.loads(pd)
                        state.rpc_ctx = _body.get("ctx")
                        # remember WHICH action this ctx came from: a ctx is
                        # bound to its action class, so it can only be replayed
                        # for that same action (see backfill_ctx_ok)
                        state.rpc_ctx_action = _body.get("action")
                    except Exception:
                        pass
                # keep dict bounded
                if len(req_meta) > 4000:
                    for k in list(req_meta)[:1500]:
                        req_meta.pop(k, None)
            elif method == "Network.loadingFinished":
                u = req_meta.get(params["requestId"], {}).get("url", "")
                if ("apexremote" in u or "/apex/fsl__vf0993_servicechatter" in u
                        or "/apex/fsl__vf0996_workorderchatter" in u
                        or "/apex/fsl__vf0999_workorderlightbox" in u
                        or "/apex/fsl__vf002_serviceexpertlightboxform" in u):
                    asyncio.create_task(handle_response(sid, params["requestId"]))

        async def reader():
            nonlocal last_snapshot
            while True:
                raw = await ws.recv()
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if "id" in msg:
                    fut = pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        if "error" in msg:
                            fut.set_exception(RuntimeError(json.dumps(msg["error"])))
                        else:
                            fut.set_result(msg.get("result", {}))
                    continue
                sid = msg.get("sessionId")
                if sid and sid not in sessions:
                    sessions[sid] = True  # allow events before attach confirmation
                asyncio.create_task(handle_msg(msg, sid))

        async def handle_msg(msg, sid):
            try:
                await handle(msg, sid)
            except Exception:
                print("event error:", traceback.format_exc()[:300], flush=True)

        async def snapshot_loop():
            while True:
                await asyncio.sleep(3)
                try:
                    snap = state.snapshot()
                    snap["login_required"] = state.login_required
                    with open(current_paths()["state"], "w", encoding="utf-8") as f:
                        json.dump(snap, f, ensure_ascii=False, indent=1)
                except Exception:
                    print("snapshot error:", traceback.format_exc()[:400], flush=True)

        async def fetch_feed_via_page(url_path):
            """Fetch a relative feed URL through the console tab's own session
            (Runtime.evaluate + fetch, same-origin, cookies included)."""
            try:
                ws_target, page_url = await cdp_page_ws_async()
                if not ws_target or "/login" in (page_url or ""):
                    state.login_required = True
                    return None
                import websockets as _w
                async with _w.connect(ws_target, max_size=20 * 1024 * 1024) as tws:
                    expr = ("fetch('" + url_path + "', {credentials:'include'})"
                            ".then(r=>r.text()).then(t=>({ok:true,body:t})) "
                            ".catch(e=>({ok:false,err:String(e)}))")
                    await tws.send(json.dumps({
                        "id": 1, "method": "Runtime.evaluate",
                        "params": {"expression": expr, "awaitPromise": True,
                                   "returnByValue": True}}))
                    while True:
                        m = json.loads(await asyncio.wait_for(tws.recv(), timeout=20))
                        if m.get("id") == 1:
                            res = m.get("result", {}).get("result", {})
                            val = res.get("value") or {}
                            if val.get("ok"):
                                return val.get("body", "")
                            return None
            except Exception:
                return None

        async def eta_fetch_loop():
            """Actively read ETAs for followed services: fetches the service
            feed page for services with no ETA (or a stale one), one every
            ~20 s, round-robin. Uses the console tab's own session."""
            while True:
                await asyncio.sleep(20)
                try:
                    if (now_ms() - state.last_data_ts) / 1000 > 600:
                        continue  # console data stale; don't act on a stale board
                    now = now_ms()
                    rids = {s["resource_id"] for s in state.services.values()
                            if not state.cleared(s) and not state.is_external(s)
                            and s.get("resource_id")}
                    job = None
                    for rid in rids:
                        svc = state.first_service(rid)
                        if not svc:
                            continue
                        if svc.get("status") not in ("Dispatched", "En Route",
                                                     "On Location", "Tow Loaded",
                                                     "In Tow"):
                            continue
                        eta = (state.etas.get(svc["sa_id"])
                               or state.etas.get(svc.get("parent_id")))
                        stale = (not eta) or (now - eta["posted"] > 45 * 60000)
                        last_try = state.eta_fetch.get(svc["sa_id"], 0)
                        if stale and (now - last_try) > 600000:
                            job = svc
                            break
                    if not job:
                        continue
                    state.eta_fetch[job["sa_id"]] = now
                    # ETAs are posted on the WORK ORDER chatter (validated
                    # 2026-09-09: 60+ SA feeds read, zero ETAs; every ETA
                    # found sat on the WO feed) — fetch the WO feed, falling
                    # back to the SA feed when the service has no parent
                    if job.get("parent_id"):
                        url_path = ("/ACEContractorCommunity/apex/"
                                    "fsl__vf0996_workorderchatter?id="
                                    + job["parent_id"])
                    else:
                        url_path = ("/ACEContractorCommunity/apex/"
                                    "fsl__vf0993_servicechatter?id="
                                    + job["sa_id"])
                    body = await fetch_feed_via_page(url_path)
                    got_feed = bool(body and "feeditemcontent" in body)
                    state.log_event("eta_fetch",
                                    sa_id=job["sa_id"],
                                    parent_id=job.get("parent_id"),
                                    ok=bool(body), has_feed=got_feed,
                                    has_eta=bool(body and eta_ok(body)))
                    if body:
                        eta = parse_eta_from_feed(body, now_ms())
                        if eta:
                            prev = state.etas.get(job["sa_id"])
                            if not prev or eta["posted"] > prev["posted"]:
                                state.etas[job["sa_id"]] = eta
                                state.log_event("eta", record_id=job["sa_id"],
                                                text=eta["text"], low=eta["low"],
                                                high=eta["high"],
                                                source="autofetch")
                    await asyncio.sleep(2)
                except Exception:
                    print("eta fetch error:", traceback.format_exc()[:300],
                          flush=True)
                    await asyncio.sleep(30)

        def parse_lightbox_address(body):
            """vf002 lightbox -> 'Street, City' (Address block)."""
            txt = re.sub(r"<script.*?</script>", " ", body, flags=re.S)
            txt = " | ".join(re.findall(r">([^<>]+)<", txt))
            txt = " ".join(txt.replace("&nbsp;", " ").split())
            m = re.search(r"Address\s*\|+\s*Landmark\s*\|+\s*City\s*\|+\s*([^|]+?)\s*\|+\s*Street\s*\|+\s*([^|]+?)\s*\|", txt)
            if m:
                return m.group(2).strip() + ", " + m.group(1).strip()
            m = re.search(r"Street\s*\|+\s*([^|]+?)\s*\|", txt)
            return m.group(1).strip() if m else None

        async def wo_enrich_loop():
            """Fetch WO (and SA fallback) lightboxes for member names.
            Starts quickly (4 s), catches up active followed services at a gentle
            4 fetches / 8 s pace until the live board is fully populated, then
            relaxes to 2 fetches / 22 s for cleared callbacks. Transient fetch
            failures retry in 45 s instead of locking out for 10 min."""
            await asyncio.sleep(4)
            while True:
                had_active_work = False
                try:
                    if (now_ms() - state.last_data_ts) / 1000 <= 600:
                        now = now_ms()
                        # Check whether active followed services still need names
                        active_missing = [
                            s for s in state.services.values()
                            if not state.cleared(s) and not state.future_day(s)
                            and not state.is_external(s)
                            and (s.get("call_type") or "").upper() != "RAP"
                            and not state._resolve_member_name(s)
                        ]
                        batch_limit = 4 if active_missing else 2
                        targets = wo_enrich_targets(state, now, limit=batch_limit)
                        had_active_work = bool(active_missing and targets)
                        saved_any = False
                        for kind, rec_id in targets:
                            if kind == "wo":
                                url_path = ("/ACEContractorCommunity/apex/"
                                            "fsl__vf0999_workorderlightbox?id=" + rec_id)
                            else:
                                url_path = ("/ACEContractorCommunity/apex/"
                                            "fsl__vf002_serviceexpertlightboxform?id=" + rec_id)
                            body = await fetch_feed_via_page(url_path)
                            if not body:
                                # Transient failure (reload/timeout): retry in 45 s
                                state.wo_fetch[rec_id] = (now, False)
                                await asyncio.sleep(0.5)
                                continue
                            info = parse_wo_lightbox(body)
                            if info.get("member_name"):
                                info["fetched"] = now
                                state.wo_cache[rec_id] = info
                                state.wo_fetch[rec_id] = (now, True)
                                if kind == "sa":
                                    svc_obj = state.services.get(rec_id)
                                    if svc_obj and info.get("parent_id") and not svc_obj.get("parent_id"):
                                        svc_obj["parent_id"] = info["parent_id"]
                                    if info.get("parent_id"):
                                        state.wo_cache[info["parent_id"]] = info
                                saved_any = True
                                state.log_event("wo_enrich", parent_id=rec_id, source=kind,
                                                member=info.get("member_name"),
                                                benefit=info.get("benefit"),
                                                work_type=info.get("work_type"))
                            elif kind == "sa" and info.get("parent_id"):
                                # SA lightbox revealed the 0WO parent_id — attach & fetch WO now
                                discovered_pid = info["parent_id"]
                                svc_obj = state.services.get(rec_id)
                                if svc_obj and not svc_obj.get("parent_id"):
                                    svc_obj["parent_id"] = discovered_pid
                                state.wo_fetch[rec_id] = (now, True)
                                if discovered_pid not in state.wo_cache:
                                    wo_body = await fetch_feed_via_page(
                                        "/ACEContractorCommunity/apex/"
                                        "fsl__vf0999_workorderlightbox?id=" + discovered_pid)
                                    if wo_body:
                                        wo_info = parse_wo_lightbox(wo_body)
                                        if wo_info.get("member_name"):
                                            wo_info["fetched"] = now
                                            state.wo_cache[discovered_pid] = wo_info
                                            state.wo_cache[rec_id] = wo_info
                                            state.wo_fetch[discovered_pid] = (now, True)
                                            saved_any = True
                                            state.log_event("wo_enrich", parent_id=discovered_pid,
                                                            source="wo_via_sa",
                                                            member=wo_info.get("member_name"),
                                                            benefit=wo_info.get("benefit"),
                                                            work_type=wo_info.get("work_type"))
                                        else:
                                            state.wo_fetch[discovered_pid] = (now, True)
                                    else:
                                        state.wo_fetch[discovered_pid] = (now, False)
                            else:
                                # HTML returned but Contact did not match — back off 10 m and log diagnostic
                                state.wo_fetch[rec_id] = (now, True)
                                state.log_event("wo_enrich_miss", rec_id=rec_id, source=kind,
                                                has_contact=("contact" in body.lower()))
                            await asyncio.sleep(0.6)
                        if saved_any:
                            state._save_wo_cache()
                except Exception:
                    print("wo enrich error:", traceback.format_exc()[:200],
                          flush=True)
                    await asyncio.sleep(15)
                await asyncio.sleep(8 if had_active_work else 22)

        async def dropoff_loop():
            """For followed tow-pair rows whose mate leg has no address in the
            gantt data: fetch the mate's lightbox (same read-only session) and
            cache 'street, city'. One fetch per cycle."""
            while True:
                await asyncio.sleep(22)
                try:
                    if (now_ms() - state.last_data_ts) / 1000 > 600:
                        continue
                    now = now_ms()
                    job = None
                    for rid in {s["resource_id"] for s in state.services.values()
                                if not state.cleared(s) and s.get("resource_id")}:
                        svc = state.first_service(rid)
                        if not svc:
                            continue
                        mate = state._mate_of(svc)
                        if not mate:
                            continue
                        mid = mate.get("sa_id")
                        if (mate.get("street")
                                or mid in state.dropoff_cache):
                            continue
                        if now - state.dropoff_fetch.get(mid, 0) < 600000:
                            continue
                        job = mid
                        break
                    if not job:
                        continue
                    state.dropoff_fetch[job] = now
                    body = await fetch_feed_via_page(
                        "/ACEContractorCommunity/apex/"
                        "fsl__vf002_serviceexpertlightboxform?id=" + job)
                    addr = parse_lightbox_address(body) if body else None
                    if addr:
                        state.dropoff_cache[job] = addr
                        state.log_event("dropoff", sa_id=job, address=addr)
                except Exception:
                    print("dropoff error:", traceback.format_exc()[:200],
                          flush=True)
                    await asyncio.sleep(30)

        async def feed_time_loop():
            """Keep the exact status-change times for ACTIVE services fresh, and
            backfill cleared ones for the Callback list. 2 fetches / 22 s.

            A same-status RE-DISPATCH carries no status flip and no delta we can
            see (the feed just gains another 'changed Status from Dispatched to
            Dispatched' post), so a service whose clock is already 'exact' must
            still be re-read when its RECORD has been written since our last
            read — otherwise the status age keeps the FIRST dispatch post for
            the rest of the job (Thomas Watson 548265: 28 min shown on the
            board, 10 real, feed had 3:47 PM and 4:05 PM Dispatched posts)."""
            while True:
                await asyncio.sleep(22)
                try:
                    if (now_ms() - state.last_data_ts) / 1000 > 600:
                        continue
                    now = now_ms()
                    # ---- pick this cycle's feeds (2), cheapest fix first ----
                    cand = []
                    for s in state.services.values():
                        pr = feed_fetch_priority(s, state.feed_times,
                                                 state.feed_time_fetch, now,
                                                 state.is_external(s))
                        if pr:
                            cand.append((pr[0], pr[1], s))
                    cand.sort(key=lambda t: (t[0], t[1]))
                    for _prio, _key, job in cand[:2]:
                        state.feed_time_fetch[job["sa_id"]] = now
                        body = await fetch_feed_via_page(
                            "/ACEContractorCommunity/apex/"
                            "fsl__vf0993_servicechatter?id=" + job["sa_id"])
                        if body:
                            times, reassigned = parse_status_times_from_feed(body)
                            if times:
                                state.feed_times[job["sa_id"]] = times
                                state.log_event("feed_times",
                                                sa_id=job["sa_id"],
                                                call_id=job.get("call_id"),
                                                sched=times.get("Scheduled"),
                                                onsite=times.get("On Location"),
                                                cleared=times.get("Cleared"),
                                                reassigned=reassigned)
                        await asyncio.sleep(1)
                except Exception:
                    print("feed time error:", traceback.format_exc()[:200],
                          flush=True)
                    await asyncio.sleep(30)

        async def eval_page_js(expr, timeout=20):
            """Runtime.evaluate in the console PAGE (top frame)."""
            page_ws, page_url = await cdp_page_ws_async()
            if not page_ws or "/login" in (page_url or ""):
                return None
            import websockets as _w
            async with _w.connect(page_ws, max_size=8 * 1024 * 1024) as tws:
                await tws.send(json.dumps({"id": 11, "method": "Runtime.evaluate",
                                           "params": {"expression": expr,
                                                      "awaitPromise": True,
                                                      "returnByValue": True}}))
                while True:
                    m = json.loads(await asyncio.wait_for(tws.recv(), timeout=timeout))
                    if m.get("id") != 11:
                        continue
                    return (m.get("result", {}).get("result", {}) or {}).get("value")

        async def guard_console_day(reason=""):
            """Keep the console's gantt on HOUSTON's today.

            A reload leaves the DHTMLX board on the browser's LOCAL day — and the
            app's own 'Today' button jumps to that local day too (measured: it
            went to Fri Oct 9 while Houston was still Thu Oct 8), so after the
            hourly reload the board can sit on the wrong day and the app streams
            the wrong day's services until someone switches it by hand. Step the
            prev/next arrows to Houston's today instead.
            """
            target = dt.datetime.now(ZONE).date()
            shown0 = None
            for _ in range(10):
                shown = parse_console_day(await eval_page_js(CONSOLE_DAY_FRAME_JS))
                if shown0 is None:
                    shown0 = shown
                if shown is None:
                    await asyncio.sleep(5)      # gantt not ready yet
                    continue
                sel = day_step_selector(shown, target)
                if sel is None:
                    if shown0 and shown0 != target:
                        state.log_event("day_fix", reason=reason,
                                        was=shown0.isoformat(), now=shown.isoformat())
                        print("day guard: %s -> %s (%s)" % (shown0, shown, reason),
                              flush=True)
                    return True
                await eval_page_js(console_day_click_js(sel, 1))
                await asyncio.sleep(1.2)
            return False

        async def reload_console():
            # discovery handles BOTH the /json/list HTTP endpoint and the
            # websocket-only chrome://inspect toggle; normalise to a single
            # entry so the loop below stays unchanged
            _ws, _url = await cdp_page_ws_async()
            targets = ([{"type": "page", "url": _url,
                         "webSocketDebuggerUrl": _ws}] if _ws else [])
            for t in targets:
                if (t.get("type") == "page"
                        and "dispatch-console" in t.get("url", "")):
                    if "/login" in t["url"]:
                        state.login_required = True
                        return False
                    try:
                        ws_target = t.get("webSocketDebuggerUrl")
                        if not ws_target:
                            return False
                        import websockets as _w
                        async with _w.connect(ws_target,
                                              max_size=10 * 1024 * 1024) as tws:
                            await tws.send(json.dumps(
                                {"id": 1, "method": "Page.reload", "params": {}}))
                            await asyncio.sleep(1)
                        state.last_reload_ts = now_ms()
                        state.log_event("watchdog_reload", url=t["url"][:200])
                        print("watchdog: reloaded console tab", flush=True)
                        # a reload resets the gantt to the browser's LOCAL day;
                        # put it back on Houston's today (see guard_console_day)
                        await asyncio.sleep(15)
                        await guard_console_day("reload")
                        return True
                    except Exception as e:
                        print("reload failed:", e, flush=True)
                        return False
            return False

        async def gantt_backfill_loop():
            """Lane-coverage backfill: the console only loads services for lanes
            rendered in the gantt (virtualized). Resources scrolled out of view
            never stream their services — Daniel Baker's new call was invisible
            until his lane scrolled past.

            TWO modes. While any roster rid is still uncovered in this run the
            loop sweeps EVERY lane: after a restart the in-memory board only
            holds services whose record changed since (deltas), so a driver's
            EARLIER leg can be missing while a later one is present — the pair
            logic then follows the wrong leg (Paul Edwards 545785 showed the
            Dispatched second leg while his head leg sat On Location). Once the
            roster is covered it falls back to the incremental rule: re-poll
            only lanes with NO active service, to catch a fresh assignment.
            (The roster path used to be missing from current_paths(), so this
            loop silently fetched nothing at all.)
            """
            while True:
                await asyncio.sleep(45)
                try:
                    if (now_ms() - state.last_data_ts) / 1000 > 600:
                        continue
                    if not state.rpc_ctx:
                        continue
                    # see backfill_ctx_ok: replaying another class's action is a
                    # guaranteed 402, so don't put that traffic on the console
                    if not backfill_ctx_ok(getattr(state, "rpc_ctx_action", None)):
                        continue
                    # date range: today .. +7d (matches console usage)
                    now_c = dt.datetime.now(ZONE)
                    d0 = now_c.strftime("%Y-%m-%dT00:00:00")
                    d1 = (now_c + dt.timedelta(days=7)).strftime("%Y-%m-%dT00:00:00")
                    active_rids = set()
                    for s in state.services.values():
                        if not state.cleared(s) and s.get("resource_id"):
                            active_rids.add(s["resource_id"])
                    todo = backfill_targets(state.roster, state.backfill_done,
                                            active_rids)
                    for rid in todo[:4]:   # 4 per cycle (~4/45s sweep)
                        state.backfill_done.add(rid)
                        before = set(state.services)
                        body = await fetch_rpc_getservices(rid, d0, d1)
                        if body:
                            state.ingest_bulk(body)
                            # services freshly seeded by this bulk: fetch their
                            # SA feeds NOW so In-Status starts exact, not from
                            # the LastModifiedDate guess (Loville showed 34 min
                            # when the last dispatch was 3 min old)
                            for s in state.services.values():
                                if (s.get("sa_id") in state.feed_times
                                        or s.get("cleared_at")
                                        or (s.get("call_type") or "").upper() == "RAP"
                                        or state.is_external(s)
                                        or s.get("sa_id") in state.feed_time_fetch):
                                    continue
                                state.feed_time_fetch[s["sa_id"]] = now_ms()
                                fbody = await fetch_feed_via_page(
                                    "/ACEContractorCommunity/apex/"
                                    "fsl__vf0993_servicechatter?id=" + s["sa_id"])
                                if fbody:
                                    ft, _reassign = parse_status_times_from_feed(fbody)
                                    if ft:
                                        state.feed_times[s["sa_id"]] = ft
                                        state.log_event("feed_times",
                                                        sa_id=s["sa_id"],
                                                        call_id=s.get("call_id"),
                                                        sched=ft.get("Scheduled"),
                                                        onsite=ft.get("On Location"),
                                                        cleared=ft.get("Cleared"),
                                                        reassigned=_reassign)
                        await asyncio.sleep(2)
                except Exception:
                    print("gantt backfill error:", traceback.format_exc()[:300],
                          flush=True)

        async def fetch_rpc_getservices(rid, d0, d1):
            """Fire FSL.ctrl079_ResourceCalendar.getServices via the console
            tab's own session; returns the parsed result or None."""
            try:
                ctx = state.rpc_ctx or {}
                payload = {"action": "FSL.ctrl079_ResourceCalendar",
                           "method": "getServices",
                           "data": [d0, d1, rid],
                           "type": "rpc", "tid": 1,
                           "ctx": ctx}
                expr = ("(async () => { const r = await fetch("
                        "'/ACEContractorCommunity/apexremote', {method:'POST',"
                        "credentials:'include', headers:{'Content-Type':'application/json'},"
                        "body: " + json.dumps(json.dumps(payload)) + "});"
                        "return await r.text(); })()")
                page_ws, page_url = await cdp_page_ws_async()
                if not page_ws or "/login" in (page_url or ""):
                    return None
                import websockets as _w
                async with _w.connect(page_ws,
                                      max_size=20 * 1024 * 1024) as tws:
                    await tws.send(json.dumps({"id": 7, "method": "Runtime.evaluate",
                                               "params": {"expression": expr,
                                                          "awaitPromise": True,
                                                          "returnByValue": True}}))
                    while True:
                        m = json.loads(await asyncio.wait_for(tws.recv(), timeout=20))
                        if m.get("id") != 7:
                            continue
                        val = (m.get("result", {}).get("result", {}) or {}).get("value")
                        if not val:
                            return None
                        obj = json.loads(val)
                        if isinstance(obj, list) and obj:
                            return obj[0].get("result")
                        return None
            except Exception:
                return None

        async def reroute_popup_loop():
            """Watch the console for the 'Automated Reroute Request' modal.

            Always logs it (kind 'reroute_popup', with the offer text); clicks
            its X only when the close_reroute_popups setting is on. Logs once
            per popup — the modal persists across polls until dismissed, so a
            naive loop would write an event every 4 s.
            """
            seen = None
            while True:
                await asyncio.sleep(4)
                try:
                    ws_target, page_url = await cdp_page_ws_async()
                    if not ws_target or "/login" in (page_url or ""):
                        continue
                    click = bool(SETTINGS.get("close_reroute_popups", False))
                    expr = REROUTE_POPUP_JS.replace("__CLICK__",
                                                    "true" if click else "false")
                    import websockets as _w
                    async with _w.connect(ws_target,
                                          max_size=8 * 1024 * 1024) as tws:
                        await tws.send(json.dumps({
                            "id": 1, "method": "Runtime.evaluate",
                            "params": {"expression": expr, "returnByValue": True}}))
                        while True:
                            m = json.loads(await asyncio.wait_for(tws.recv(),
                                                                  timeout=15))
                            if m.get("id") == 1:
                                val = (m.get("result", {}).get("result", {})
                                       or {}).get("value")
                                if val:
                                    info = json.loads(val)
                                    if info["offer"] != seen:
                                        seen = info["offer"]
                                        state.log_event("reroute_popup",
                                                        closed=info["clicked"],
                                                        offer=info["offer"])
                                        print(("reroute popup CLOSED: "
                                               if info["clicked"] else
                                               "reroute popup seen (not closing): ")
                                              + info["offer"][:150], flush=True)
                                elif seen is not None:
                                    seen = None   # gone -> re-arm for the next one
                                break
                except Exception:
                    await asyncio.sleep(15)

        async def watchdog_loop():
            """Keeps the tracker's picture complete:
            - reload once shortly after startup if no full-day load arrived
              (deltas alone only carry CHANGED services — a fresh start that
              relies on deltas sees an incomplete board);
            - periodic full resync every 30 min even when deltas flow;
            - reload if data goes stale entirely;
            - toast when the session expires."""
            start_ts = now_ms()
            last_forced = now_ms()
            last_day_check = now_ms()
            startup_reloaded = False
            while True:
                await asyncio.sleep(30)
                # STARTUP: force one console reload before anything else. A cold
                # tracker only receives deltas, and a delta carries CHANGED
                # services only — every service whose record hasn't moved since
                # is missing, which silently breaks the tow-pair pick (Paul
                # Edwards 545785: the Dispatched second leg was followed while
                # the head leg sat On Location). The old guard here tested
                # last_full_ts, but ANY non-position apexremote response is fed
                # through ingest_bulk, so a delta counts as a 'full load' and the
                # reload never happened.
                if not startup_reloaded and now_ms() - start_ts > 45000:
                    startup_reloaded = True
                    state.log_event("startup_reload")
                    await reload_console()
                    continue
                # periodic day guard: the console can also drift off the correct
                # day without a reload (a second browser/viewer, a manual
                # mis-click, an app-side reset). Cheap: one DOM read.
                if now_ms() - last_day_check >= 600000:
                    last_day_check = now_ms()
                    await guard_console_day("periodic")
                # hourly forced console reload — resets Salesforce's inactivity
                # timer so the 'Are you still here?' popup never disconnects the
                # session mid-shift
                if now_ms() - last_forced >= 3600 * 1000:
                    last_forced = now_ms()
                    state.log_event("watchdog_hourly_reload")
                    await reload_console()
                    continue
                try:
                    if state.login_required:
                        fire_toast({"type": "LOGIN NEEDED",
                                    "driver": "session expired",
                                    "detail": "Open the FSL Chrome window and log in",
                                    "call_id": "-"})
                        state.login_required = False
                        continue
                    uptime_min = (now_ms() - start_ts) / 60000
                    full_age_min = ((now_ms() - state.last_full_ts) / 60000
                                    if state.last_full_ts else None)
                    data_age_s = ((now_ms() - state.last_data_ts) / 1000
                                  if state.last_data_ts else 999)
                    since_reload_min = ((now_ms() - state.last_reload_ts) / 60000
                                        if state.last_reload_ts else 999)
                    need = False
                    if full_age_min is None and uptime_min > 1.5:
                        need = True   # startup: never got a full load
                    elif full_age_min is not None and full_age_min > 30:
                        need = True   # periodic resync
                    elif (full_age_min is None or full_age_min > 10) and data_age_s > 240:
                        need = True   # deltas stalled too
                    if need and since_reload_min > 2:
                        await reload_console()
                except Exception:
                    print("watchdog error:", traceback.format_exc()[:300],
                          flush=True)

        async def maps_eta_loop():
            """Refresh live dual-engine Maps ETAs (Google Maps + Dispatch Maps)
            in the background without ever blocking the snapshot loop."""
            loop = asyncio.get_running_loop()
            while True:
                await asyncio.sleep(15)
                try:
                    if (now_ms() - state.last_data_ts) / 1000 > 600:
                        continue
                    now = now_ms()
                    rids = {s["resource_id"] for s in state.services.values()
                            if not state.cleared(s) and not state.future_day(s)
                            and not state.is_external(s)
                            and s.get("resource_id")}
                    updated = 0
                    for rid in rids:
                        if updated >= 4:
                            break
                        svc = state.first_service(rid)
                        if not svc or svc.get("status") not in ("Dispatched", "En Route",
                                                                 "Scheduled", "Spotted"):
                            continue
                        pos = (state.drivers.get(rid) or {}).get("pos") or {}
                        if pos.get("lat") is None or svc.get("lat") is None:
                            continue
                        sa_id = svc.get("sa_id")
                        cached = state.maps_eta_cache.get(sa_id)
                        if cached:
                            moved = haversine_m(pos["lat"], pos["lng"],
                                                cached["dlat"], cached["dlng"])
                            svc_moved = haversine_m(svc["lat"], svc["lng"],
                                                    cached["slat"], cached["slng"])
                            age_s = (now - (cached.get("ts") or 0)) / 1000.0
                            if moved < MAPS_ETA_MOVE_M and svc_moved < 50 and age_s < MAPS_ETA_REFRESH_S:
                                continue
                        info = await loop.run_in_executor(
                            None,
                            compute_live_maps_eta,
                            pos["lat"], pos["lng"], svc["lat"], svc["lng"],
                            svc.get("fsl_travel_min"), "", now,
                        )
                        if info:
                            state.maps_eta_cache[sa_id] = info
                            if svc.get("status") == "En Route":
                                state._ml().maybe_upgrade_enroute_start(sa_id, info, now)
                        updated += 1
                        await asyncio.sleep(0.5)
                except Exception:
                    print("maps eta error:", traceback.format_exc()[:300], flush=True)
                    await asyncio.sleep(30)

        reader_task = asyncio.create_task(reader())
        await call("Target.setAutoAttach",
                   {"autoAttach": True, "waitForDebuggerOnStart": False,
                    "flatten": True})
        print(f"tracker v{VERSION} listening...", flush=True)
        snap_task = asyncio.create_task(snapshot_loop())
        wd_task = asyncio.create_task(watchdog_loop())
        eta_task = asyncio.create_task(eta_fetch_loop())
        wo_task = asyncio.create_task(wo_enrich_loop())
        ft_task = asyncio.create_task(feed_time_loop())
        do_task = asyncio.create_task(dropoff_loop())
        gb_task = asyncio.create_task(gantt_backfill_loop())
        rp_task = asyncio.create_task(reroute_popup_loop())
        me_task = asyncio.create_task(maps_eta_loop())
        await asyncio.gather(reader_task, snap_task, wd_task, eta_task, wo_task,
                             ft_task, do_task, gb_task, rp_task, me_task)


if __name__ == "__main__":
    load_settings()
    import http.server
    import socketserver
    import threading

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=BASE, **kw)

        def do_GET(self):
            # serve ONLY the dashboard + its own state feed; anything else
            # (source code, logs, .git) stays private — the share link is
            # public, so the root must never list files
            path = self.path.split("?")[0]
            if path in ("/", ""):
                self.send_response(302)
                self.send_header("Location", "/dashboard.html")
                self.end_headers()
                return
            if path == "/state.json":
                # account-scoped state file (legacy name before first detection)
                out = current_paths()["state"]
                try:
                    with open(out, encoding="utf-8") as f:
                        data = f.read().encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except Exception:
                    self.send_error(404, "Not found")
                return
            if path.startswith("/kmi"):
                from urllib.parse import urlparse, parse_qs
                q = parse_qs(urlparse(self.path).query)
                sa_id = (q.get("sa_id") or [""])[0]
                if not sa_id:
                    self.send_error(400, "sa_id required"); return
                svc = STATE_REF.services.get(sa_id) or {}
                wo = svc.get("parent_id")
                if not wo:
                    out = json.dumps({"messages": [], "err": "no work order"}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                    return
                key = ("kmi", sa_id)
                cached = STATE_REF.kmi_cache.get(key)
                if cached and now_ms() - cached[0] < 120000:
                    msgs = cached[1]
                else:
                    try:
                        body = fetch_page_text(
                            "/ACEContractorCommunity/apex/"
                            "fsl__vf0996_workorderchatter?id=" + wo)
                    except Exception:
                        body = None
                    try:
                        sa_body = fetch_page_text(
                            "/ACEContractorCommunity/apex/"
                            "fsl__vf0993_servicechatter?id=" + sa_id)
                    except Exception:
                        sa_body = None
                    msgs = parse_kmi_messages(body, sa_body) if body else []
                    STATE_REF.kmi_cache[key] = (now_ms(), msgs)
                out = json.dumps({"messages": msgs}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return
            if path == "/ml":
                ml = STATE_REF._ml() if STATE_REF else DriverEtaML(current_paths()["ml"])
                summary = {
                    "n_samples": ml.n_samples,
                    "weights": ml.weights,
                    "drivers": {
                        did: {"name": d.get("name"), **ml.driver_profile(did),
                              "recent": (d.get("history") or [])[-10:]}
                        for did, d in ml.drivers.items()
                    },
                }
                out = json.dumps(summary).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return
            if path == "/settings":
                # read-only view of mute prefs so any viewer's gear menu stays in sync
                local_req = not share_from_tunnel(self.headers)
                gkey = SETTINGS.get("google_maps_api_key", "")
                out = json.dumps({"muted_types": SETTINGS.get("muted_types", []),
                                  "muted_drivers": SETTINGS.get("muted_drivers", []),
                                  "rules": SETTINGS.get("rules", []),
                                  "disabled_builtins": SETTINGS.get("disabled_builtins", []),
                                  "builtin_overrides": SETTINGS.get("builtin_overrides", {}),
                                  "numeric_names_external": SETTINGS.get("numeric_names_external", True),
                                  "kmi_show": SETTINGS.get("kmi_show", False),
                                  "close_reroute_popups": SETTINGS.get("close_reroute_popups", False),
                                  "group_by_territory": SETTINGS.get("group_by_territory", False),
                                  "google_maps_api_key_set": bool(gkey or os.environ.get("GOOGLE_MAPS_API_KEY")),
                                  "google_maps_api_key": gkey if local_req else ""}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return
            if path == "/share":
                # status of the public link, plus whether THIS client is on the
                # machine (a tunneled viewer gets local=false and no controls)
                local_req = not share_from_tunnel(self.headers)
                st = share_status()
                st["local"] = local_req
                if not local_req:
                    st["qr_svg"] = None
                out = json.dumps(st).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return
            if path == "/chime.wav":
                wav = alert_sound_path()
                if not wav or not os.path.exists(wav):
                    self.send_error(404, "Chime unavailable")
                    return
                with open(wav, "rb") as f:
                    out = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return
            if path == "/share/qr.svg":
                if share_from_tunnel(self.headers):
                    self.send_error(403, "Forbidden")
                    return
                st = share_status()
                if not (st.get("active") and st.get("qr_svg")):
                    self.send_error(404, "No active share link")
                    return
                out = st["qr_svg"].encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return
            if path not in ("/dashboard.html", "/state.json"):
                self.send_error(404, "Not found")
                return
            super().do_GET()

        def do_POST(self):
            # dashboard settings menu -> muting prefs (localhost + tunnel both OK;
            # nothing else is writable and the body never touches the filesystem
            # outside settings.json)
            path = self.path.split("?")[0]
            if path in ("/share/start", "/share/stop"):
                # Refused when it arrives through the tunnel: a viewer holding
                # the link must not be able to open or kill the tunnel.
                if share_from_tunnel(self.headers):
                    out = json.dumps({"ok": False, "active": True,
                                      "err": "not available over the share link"}).encode()
                    self.send_response(403)
                else:
                    st = share_start() if path == "/share/start" else share_stop()
                    out = json.dumps({"ok": True, **st}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return
            if path == "/eta":
                try:
                    n = int(self.headers.get("Content-Length", 0))
                    body = json.loads(self.rfile.read(n) or b"{}")
                    res = set_manual_eta(
                        STATE_REF,
                        body.get("sa_id"),
                        minutes=body.get("minutes"),
                        min_hi=body.get("min_hi"),
                        clear=bool(body.get("clear")),
                    )
                    if res.get("ok") and STATE_REF is not None:
                        try:
                            snap = STATE_REF.snapshot()
                            snap["login_required"] = STATE_REF.login_required
                            with open(current_paths()["state"], "w", encoding="utf-8") as f:
                                json.dump(snap, f, ensure_ascii=False, indent=1)
                        except Exception:
                            pass
                    out = json.dumps(res).encode()
                    self.send_response(200 if res.get("ok") else 400)
                except Exception as e:
                    out = json.dumps({"ok": False, "err": str(e)}).encode()
                    self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return
            if path != "/settings":
                self.send_error(404, "Not found")
                return
            try:
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                SETTINGS["muted_types"] = [str(x) for x in (body.get("muted_types") or [])]
                SETTINGS["muted_drivers"] = [str(x) for x in (body.get("muted_drivers") or [])]
                SETTINGS["rules"] = [r for r in (body.get("rules") or []) if isinstance(r, dict)]
                SETTINGS["disabled_builtins"] = [str(x) for x in (body.get("disabled_builtins") or [])]
                SETTINGS["builtin_overrides"] = {k: dict(v) for k, v in
                                                 (body.get("builtin_overrides") or {}).items()
                                                 if isinstance(v, dict)}
                SETTINGS["numeric_names_external"] = bool(body.get("numeric_names_external", True))
                SETTINGS["kmi_show"] = bool(body.get("kmi_show", False))
                SETTINGS["close_reroute_popups"] = bool(body.get("close_reroute_popups", False))
                if "group_by_territory" in body:
                    SETTINGS["group_by_territory"] = bool(body.get("group_by_territory", False))
                if "google_maps_api_key" in body and not share_from_tunnel(self.headers):
                    SETTINGS["google_maps_api_key"] = str(body.get("google_maps_api_key") or "").strip()
                save_settings()
                out = json.dumps({"ok": True}).encode()
                self.send_response(200)
            except Exception as e:
                out = json.dumps({"ok": False, "err": str(e)}).encode()
                self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def end_headers(self):
            # dashboard.html must always revalidate — stale JS = stale logic
            self.send_header("Cache-Control", "no-store, must-revalidate")
            self.send_header("Expires", "0")
            super().end_headers()

        def log_message(self, *a):
            pass

    class ThreadingTCPServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    def serve():
        while True:
            try:
                with ThreadingTCPServer(("127.0.0.1", 8787), Handler) as httpd:
                    print(f"dashboard on http://127.0.0.1:8787/dashboard.html  (v{VERSION})", flush=True)
                    httpd.serve_forever()
            except OSError:
                # another retry iteration (or an old instance) holds the port —
                # retry after the stale one exits
                time.sleep(5)

    threading.Thread(target=serve, daemon=True).start()
    while True:
        try:
            asyncio.run(run())
        except Exception:
            tb = traceback.format_exc()
            print("reconnecting: ..." + tb[-600:], flush=True)
            time.sleep(5)