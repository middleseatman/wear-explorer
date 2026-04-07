#!/usr/bin/env python3
"""
Autonomous UI explorer for Wear OS apps.

Crawls an app by tapping every clickable element, capturing screenshots,
and building a navigation graph. Works with any app — no app-specific
code required.

Outputs:
  - A directory of screenshots (one per unique screen)
  - A JSON manifest describing screens, elements, and transitions
  - Optionally generates the flow diagram directly

Usage:
    python3 scripts/ui-explorer.py --package com.followingfrost.altitude
    python3 scripts/ui-explorer.py --package com.followingfrost.altitude --output docs/explore
    python3 scripts/ui-explorer.py --package com.followingfrost.altitude --grant-permissions
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

from typing import Dict, List, Optional, Set, Tuple

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

import threading

ADB = os.path.expanduser("~/Library/Android/sdk/platform-tools/adb")

# ---------------------------------------------------------------------------
# ADB helpers
# ---------------------------------------------------------------------------

def adb(serial: str, *args: str) -> str:
    result = subprocess.run(
        [ADB, "-s", serial] + list(args),
        capture_output=True, text=True, timeout=30,
    )
    return result.stdout

def adb_bytes(serial: str, *args: str) -> bytes:
    result = subprocess.run(
        [ADB, "-s", serial] + list(args),
        capture_output=True, timeout=30,
    )
    return result.stdout

def screencap(serial: str, path: str) -> None:
    data = subprocess.run(
        [ADB, "-s", serial, "exec-out", "screencap", "-p"],
        capture_output=True, timeout=10,
    ).stdout
    with open(path, "wb") as f:
        f.write(data)

def dump_ui(serial: str) -> Optional[str]:
    """Dump UI hierarchy XML. Returns XML string or None."""
    for attempt in range(3):
        adb(serial, "shell", "uiautomator", "dump", "/sdcard/ui.xml")
        xml_str = adb(serial, "shell", "cat", "/sdcard/ui.xml")
        if xml_str and "<hierarchy" in xml_str:
            return xml_str
        time.sleep(0.5)
    return None

def tap(serial: str, x: int, y: int) -> None:
    adb(serial, "shell", "input", "tap", str(x), str(y))

def press_back(serial: str) -> None:
    adb(serial, "shell", "input", "keyevent", "KEYCODE_BACK")

def scroll_down(serial: str, screen_size: int) -> None:
    cx = screen_size // 2
    adb(serial, "shell", "input", "swipe",
        str(cx), str(cx + 60), str(cx), str(cx - 60), "300")

def scroll_up(serial: str, screen_size: int) -> None:
    cx = screen_size // 2
    adb(serial, "shell", "input", "swipe",
        str(cx), str(cx - 60), str(cx), str(cx + 60), "300")

def swipe_left(serial: str, screen_size: int) -> None:
    cy = screen_size // 2
    adb(serial, "shell", "input", "swipe",
        str(int(screen_size * 0.8)), str(cy),
        str(int(screen_size * 0.2)), str(cy), "300")

def swipe_right(serial: str, screen_size: int) -> None:
    cy = screen_size // 2
    adb(serial, "shell", "input", "swipe",
        str(int(screen_size * 0.2)), str(cy),
        str(int(screen_size * 0.8)), str(cy), "300")

def get_screen_size(serial: str) -> int:
    out = adb(serial, "shell", "wm", "size")
    for line in out.strip().split("\n"):
        if "size" in line.lower():
            return int(line.split(":")[-1].strip().split("x")[0])
    return 384

def get_current_package(serial: str) -> str:
    """Get the package name of the currently focused app."""
    out = adb(serial, "shell", "dumpsys", "window", "displays")
    for line in out.split("\n"):
        if "mCurrentFocus" in line or "mFocusedApp" in line:
            # Handle mCurrentFocus=null (screen off)
            if "null" in line and "mCurrentFocus" in line:
                return ""
            match = re.search(r'(\S+)/\S+', line)
            if match:
                pkg = match.group(1)
                if pkg != "null" and "." in pkg:
                    return pkg
    return ""

def inspect_package(serial: str, package: str) -> dict:
    """Extract app metadata from the package manager — no app code access needed.

    Uses `pm dump` and `dumpsys package` which work on production builds.
    Returns a dict of discovered app characteristics.
    """
    info = {
        "package": package,
        "standalone": None,
        "services": [],
        "permissions_requested": [],
        "permissions_runtime": {},
        "complication_types": None,
        "complication_update_period_seconds": None,
        "has_tile": False,
        "has_complication": False,
        "has_appfunctions": False,
        "uses_libraries": [],
        "min_sdk": None,
        "target_sdk": None,
        "version_name": None,
        "version_code": None,
    }

    dump = adb(serial, "shell", "pm", "dump", package)

    # Version info
    m = re.search(r'versionCode=(\d+)\s+minSdk=(\d+)\s+targetSdk=(\d+)', dump)
    if m:
        info["version_code"] = int(m.group(1))
        info["min_sdk"] = int(m.group(2))
        info["target_sdk"] = int(m.group(3))
    m = re.search(r'versionName=([\S]+)', dump)
    if m:
        info["version_name"] = m.group(1)

    # Standalone flag — look for the meta-data value in the dump
    # pm dump shows: com.google.android.wearable.standalone ... value=true
    if "wearable.standalone" in dump:
        if re.search(r'wearable\.standalone.*value.*true', dump, re.IGNORECASE):
            info["standalone"] = True
        else:
            info["standalone"] = False
    # Check for companion app indicators
    if "CONFIGURATION_ACTION" in dump or "DATA_API" in dump:
        info["standalone"] = False

    # Services
    if "MainTileService" in dump or "BIND_TILE_PROVIDER" in dump:
        info["has_tile"] = True
        info["services"].append("TileService")
    if "MainComplicationService" in dump or "COMPLICATION_UPDATE_REQUEST" in dump:
        info["has_complication"] = True
        info["services"].append("ComplicationService")
    if "AppFunctionService" in dump or "BIND_APP_FUNCTION_SERVICE" in dump:
        info["has_appfunctions"] = True
        info["services"].append("AppFunctionService")
    if "SystemJobService" in dump:
        info["services"].append("WorkManager (SystemJobService)")
    if "BOOT_COMPLETED" in dump:
        info["services"].append("BootCompletedReceiver")

    # Complication metadata — pull APK and use aapt2 for reliable extraction
    try:
        apk_path_raw = adb(serial, "shell", "pm", "path", package)
        apk_device = apk_path_raw.strip().replace("package:", "")
        if apk_device:
            import tempfile
            local_apk = os.path.join(tempfile.gettempdir(), "inspect.apk")
            subprocess.run([ADB, "-s", serial, "pull", apk_device, local_apk],
                          capture_output=True, timeout=30)
            # Find aapt2
            sdk = os.path.expanduser("~/Library/Android/sdk")
            aapt2_candidates = sorted(
                [os.path.join(d, "aapt2") for d in
                 (os.path.join(sdk, "build-tools", v)
                  for v in os.listdir(os.path.join(sdk, "build-tools")))
                 if os.path.exists(os.path.join(d, "aapt2"))],
            )
            if aapt2_candidates:
                aapt2 = aapt2_candidates[-1]
                manifest_xml = subprocess.run(
                    [aapt2, "dump", "xmltree", local_apk, "--file", "AndroidManifest.xml"],
                    capture_output=True, text=True, timeout=10,
                ).stdout
                # SUPPORTED_TYPES: name line then value line with Raw: "SHORT_TEXT,..."
                m = re.search(r'SUPPORTED_TYPES.*\n.*?Raw:\s*"([^"]+)"', manifest_xml)
                if m:
                    info["complication_types"] = m.group(1)
                m = re.search(r'UPDATE_PERIOD_SECONDS.*\n.*?=(\d+)', manifest_xml)
                if m:
                    info["complication_update_period_seconds"] = int(m.group(1))
                # Also get standalone from aapt2 (more reliable)
                if "wearable.standalone" in manifest_xml:
                    if "value=true" in manifest_xml or "value(0x01010024)=true" in manifest_xml:
                        info["standalone"] = True
                    elif "value=false" in manifest_xml or "value(0x01010024)=false" in manifest_xml:
                        info["standalone"] = False
            if os.path.exists(local_apk):
                os.remove(local_apk)
    except Exception:
        pass  # Fall back to pm dump extraction above

    # Requested permissions — parse the "requested permissions:" section
    in_requested = False
    for line in dump.split("\n"):
        if "requested permissions:" in line.lower():
            in_requested = True
            continue
        if in_requested:
            stripped = line.strip()
            if stripped.startswith("android.permission."):
                perm = stripped.rstrip(":")
                if perm not in info["permissions_requested"]:
                    info["permissions_requested"].append(perm)
            elif stripped and not stripped.startswith("android.permission"):
                in_requested = False  # End of permissions section

    # Runtime permission state
    for m in re.finditer(r'(android\.permission\.\S+): granted=(\w+)', dump):
        info["permissions_runtime"][m.group(1)] = m.group(2) == "true"

    # Used libraries — parse usesLibraries and usesOptionalLibraries sections
    for section in ["usesLibraries:", "usesOptionalLibraries:"]:
        idx = dump.find(section)
        if idx < 0:
            continue
        for line in dump[idx + len(section):].split("\n"):
            stripped = line.strip()
            if not stripped or ":" in stripped:
                break  # End of section
            if stripped.startswith("/") or stripped.startswith("com.") or stripped.startswith("androidx."):
                if stripped not in info["uses_libraries"] and not stripped.startswith("/"):
                    info["uses_libraries"].append(stripped)

    return info


def grant_foreground_location(serial: str, package: str) -> None:
    """Grant foreground location only — preserves background location screen."""
    adb(serial, "shell", "pm", "grant", package,
        "android.permission.ACCESS_FINE_LOCATION")
    adb(serial, "shell", "pm", "grant", package,
        "android.permission.ACCESS_COARSE_LOCATION")

def grant_background_location(serial: str, package: str) -> None:
    """Grant background location."""
    adb(serial, "shell", "pm", "grant", package,
        "android.permission.ACCESS_BACKGROUND_LOCATION")

def grant_all_permissions(serial: str, package: str) -> None:
    """Grant all common permissions."""
    grant_foreground_location(serial, package)
    grant_background_location(serial, package)
    adb(serial, "shell", "pm", "grant", package,
        "android.permission.BODY_SENSORS")

# ---------------------------------------------------------------------------
# Screen fingerprinting
# ---------------------------------------------------------------------------

def parse_ui_xml(xml_str: str) -> Optional[ET.Element]:
    try:
        return ET.fromstring(xml_str)
    except ET.ParseError:
        return None

def extract_texts(root: ET.Element) -> List[str]:
    """Extract all visible text from UI hierarchy."""
    texts = []
    for node in root.iter("node"):
        text = node.get("text", "").strip()
        if text and text != "null":
            texts.append(text)
    return texts

def _looks_like_display_data(text: str) -> bool:
    """Check if text looks like display data rather than a button label."""
    if not text:
        return False
    # Coordinates (e.g., "39.2373°N, 123.1500°W")
    if "°" in text:
        return True
    # Altitude readings (e.g., "826ft", "1,234 m")
    if re.match(r'^[\d,]+\s*(ft|m|km)$', text):
        return True
    # Timestamps (e.g., "Updated 1 hr. ago", "2 min ago")
    if any(kw in text.lower() for kw in ["ago", "updated", "min."]):
        return True
    return False


def extract_clickables(root: ET.Element, screen_size: int) -> List[dict]:
    """Extract clickable elements with their bounds and text.

    Filters out:
    - Full-screen containers
    - Disabled elements
    - Display-only data (coordinates, altitude readings, timestamps)
    - Elements wider than 80% of the screen that look like containers
    """
    elements = []
    seen_texts = set()
    for node in root.iter("node"):
        if node.get("clickable") != "true":
            continue
        if node.get("enabled") == "false":
            continue
        bounds_str = node.get("bounds", "")
        if not bounds_str:
            continue

        match = re.findall(r'\[(\d+),(\d+)\]', bounds_str)
        if len(match) != 2:
            continue
        left, top = int(match[0][0]), int(match[0][1])
        right, bottom = int(match[1][0]), int(match[1][1])

        w, h = right - left, bottom - top
        # Skip full-screen or near-full-screen containers
        if w >= screen_size - 10 and h >= screen_size - 10:
            continue
        if w <= 0 or h <= 0:
            continue
        if right < 0 or bottom < 0 or left > screen_size or top > screen_size:
            continue

        # Get text (from this node or child text nodes)
        text = node.get("text", "").strip()
        if not text:
            for child in node.iter("node"):
                t = child.get("text", "").strip()
                if t:
                    text = t
                    break

        # Skip display-only data
        if _looks_like_display_data(text):
            continue

        # Skip elements without text that are large (likely containers)
        if not text and w > screen_size * 0.6:
            continue

        # De-duplicate by text (same button text at different scroll positions)
        if text:
            if text in seen_texts:
                continue
            seen_texts.add(text)

        cx, cy = (left + right) // 2, (top + bottom) // 2
        elements.append({
            "text": text,
            "bounds": [left, top, right, bottom],
            "center": [cx, cy],
            "class": node.get("class", ""),
        })

    return elements

def screen_fingerprint(texts: List[str]) -> str:
    """Create a stable fingerprint for a screen based on its text content.

    Filters out dynamic values (times, numbers, timestamps) that change
    between captures so the same screen always produces the same fingerprint.
    """
    filtered = []
    for t in texts:
        s = t.strip()
        # Skip clock times: "8:21", "12:34"
        if re.match(r'^\d{1,2}:\d{2}$', s):
            continue
        # Skip timer/stopwatch values: "01 : 39", "00:00.00", "1:23.4", "03:37"
        if re.match(r'^[\d\s:.,]+$', s):
            continue
        # Skip "Updated X ago" type strings
        if "ago" in s.lower() or "updated" in s.lower():
            continue
        # Skip pure numbers (counters, distances, scores): "826", "0.00", "1,234"
        if re.match(r'^[\d,.]+\s*(ft|m|km|mi|bpm|cal|kcal|mph|km/h|%|s|ms)?$', s):
            continue
        # Skip single punctuation/symbols
        if len(s) <= 1:
            continue
        filtered.append(s)
    # Include structural info when text alone isn't distinctive enough
    # (e.g., screens where all text is numeric — timer presets vs running timer)
    if not filtered:
        # All text was filtered — use the count and types of text as structure
        numeric_count = sum(1 for t in texts if re.match(r'^[\d\s:.,]+$', t.strip()))
        filtered.append(f"__struct:{len(texts)}t{numeric_count}n")
    content = "|".join(sorted(filtered))
    return hashlib.md5(content.encode()).hexdigest()[:12]

def analyze_screen(root: ET.Element, screen_size: int) -> dict:
    """Analyze a screen's elements and classify them by role.

    Returns a structured analysis of the screen contents including:
    - elements: list of {text, role, bounds, interactive}
    - screen_type: list/menu, detail, active_session, dialog, form, empty
    - has_live_data: True if timer/counter-like elements present
    - navigation_options: elements that likely navigate somewhere
    - exit_options: elements that likely dismiss or exit the current state
    """
    elements = []
    has_timer = False
    has_numeric_data = False
    clickable_count = 0
    text_count = 0

    for node in root.iter("node"):
        text = node.get("text", "").strip()
        if not text:
            continue

        bounds_str = node.get("bounds", "")
        match = re.findall(r'\[(\d+),(\d+)\]', bounds_str)
        if len(match) != 2:
            continue
        left, top = int(match[0][0]), int(match[0][1])
        right, bottom = int(match[1][0]), int(match[1][1])
        w, h = right - left, bottom - top
        cx, cy = (left + right) // 2, (top + bottom) // 2

        is_clickable = node.get("clickable") == "true"
        if is_clickable:
            clickable_count += 1
        text_count += 1

        # Classify element role
        role = _classify_element_role(text, node.get("class", ""), is_clickable, w, h, screen_size)

        if role == "timer":
            has_timer = True
        if role == "numeric_data":
            has_numeric_data = True

        elements.append({
            "text": text,
            "role": role,
            "bounds": [left, top, right, bottom],
            "center": [cx, cy],
            "interactive": is_clickable,
            "class": node.get("class", ""),
        })

    # Classify screen type
    screen_type = _classify_screen_type(elements, clickable_count, has_timer, has_numeric_data)

    # Identify navigation and exit options
    nav_options = [e for e in elements if e["role"] in ("navigation", "action") and e["interactive"]]
    exit_options = [e for e in elements if e["role"] == "exit" and e["interactive"]]

    # If no explicit exit options found, look for elements that could dismiss
    if not exit_options:
        exit_options = [e for e in elements
                       if e["interactive"] and e["role"] == "dismiss"]

    return {
        "elements": elements,
        "screen_type": screen_type,
        "has_live_data": has_timer or has_numeric_data,
        "navigation_options": nav_options,
        "exit_options": exit_options,
    }


def _classify_element_role(text: str, cls: str, clickable: bool, w: int, h: int, screen_size: int) -> str:
    """Classify an element's role based on its text, type, and properties."""
    t = text.lower().strip()

    # Timer patterns: "01:13", "00:00:05", "1:23.4"
    # But only if not clickable — clickable time values are preset buttons
    if re.match(r'^\d{1,2}:\d{2}(:\d{2})?(\.\d+)?$', t):
        return "preset" if clickable else "timer"

    # Numeric data: "0.00", "120", "826ft", etc.
    if re.match(r'^[\d,.]+\s*(ft|m|km|mi|bpm|cal|kcal|mph|km/h|%)?$', t):
        return "numeric_data"

    # Time display (clock): "2:54", "14:30" at top of screen
    if re.match(r'^\d{1,2}:\d{2}$', t):
        return "clock"

    # Exit/dismiss actions
    if t in ("back", "close", "dismiss", "cancel", "no", "not now", "later",
             "discard", "x"):
        return "exit" if clickable else "label"

    # Actions that end/stop an ongoing state
    if t in ("end", "stop", "finish", "done", "complete", "save",
             "end workout", "end exercise", "stop tracking"):
        return "exit" if clickable else "label"

    # Confirmation responses
    if t in ("ok", "yes", "confirm", "got it", "i understand"):
        return "dismiss" if clickable else "label"

    # Navigation actions
    if t in ("next", "continue", "get started", "start", "begin", "go",
             "open", "view", "see all", "more", "explore"):
        return "navigation" if clickable else "label"

    # Settings/config
    if t in ("settings", "preferences", "options", "configure", "edit"):
        return "navigation" if clickable else "label"

    # Toggle/switch
    if "Switch" in cls or "Toggle" in cls or "CheckBox" in cls:
        return "toggle"

    # Status labels
    if any(kw in t for kw in ["connected", "disconnected", "enabled",
                               "disabled", "active", "inactive", "ready",
                               "searching", "loading", "syncing"]):
        return "status"

    # Unit labels
    if t in ("ft", "m", "km", "mi", "bpm", "cal", "mph", "km/h",
             "steps", "floors", "min", "hr", "sec"):
        return "unit_label"

    # If clickable with text > 2 chars, it's likely an action or navigation
    if clickable and len(t) > 2:
        return "action"

    return "label"


def _classify_screen_type(elements: list, clickable_count: int,
                          has_timer: bool, has_numeric: bool) -> str:
    """Classify the overall screen type based on its elements."""
    roles = [e["role"] for e in elements]

    # Active session: has timer or changing numeric data + control buttons
    if has_timer and clickable_count > 0:
        return "active_session"

    # Data dashboard: multiple numeric values displayed
    if has_numeric and roles.count("numeric_data") >= 2:
        return "data_dashboard"

    # List/menu: multiple clickable items
    if clickable_count >= 3:
        return "list_menu"

    # Dialog: few elements, has dismiss/confirm options
    if clickable_count <= 2 and any(r in roles for r in ("dismiss", "exit")):
        return "dialog"

    # Detail view: title + content + 1-2 actions
    if clickable_count <= 2 and len(elements) >= 3:
        return "detail"

    # Form: has input fields
    if any("EditText" in e.get("class", "") for e in elements):
        return "form"

    if not elements:
        return "empty"

    return "content"


def screen_label(texts: List[str]) -> str:
    """Generate a human-readable label for a screen.

    Priority: (1) non-numeric text, (2) labeled sections like "Recent",
    (3) first substantial text even if numeric.
    """
    # First pass: look for non-numeric, non-clock text
    for t in texts:
        s = t.strip()
        if not s or len(s) <= 1:
            continue
        if re.match(r'^\d{1,2}:\d{2}$', s):
            continue
        if re.match(r'^[\d\s:.,]+$', s):
            continue
        if s in ("OK", "No", "Yes"):
            continue
        return s[:30] + ("..." if len(s) > 30 else "")

    # Second pass: use the first text that has some non-digit content
    # (e.g., "05:00" is more meaningful than "6" as a label)
    for t in texts:
        s = t.strip()
        if len(s) > 2 and ":" in s:
            return s[:30]

    # Last resort: first substantial text
    for t in texts:
        s = t.strip()
        if len(s) > 1:
            return s[:30]

    return "Unknown"

# ---------------------------------------------------------------------------
# Explorer
# ---------------------------------------------------------------------------

class LogcatMonitor:
    """Monitors logcat for the app process and extracts behavioral observations.

    Runs in a background thread, captures all log lines from the app's PID,
    and categorizes them into behavioral observations that reveal hidden
    requirements not visible in the UI.
    """

    # Patterns to look for and their behavioral categories
    PATTERNS = [
        # Calibration system
        (r"Calibration stale", "calibration", "Calibration detected as stale — triggers recalibration"),
        (r"Calibrated: seaLevel=([\d.]+)", "calibration", "Sea-level pressure computed: {0} hPa"),
        (r"Using Open-Meteo DEM: ([\d.]+)m", "calibration", "DEM elevation API used for calibration reference: {0}m"),
        (r"Using saved calibration point", "calibration", "Nearby saved calibration point reused"),
        (r"DEM unavailable.*falling back to GPS", "calibration", "DEM API unavailable — GPS MSL altitude used as fallback"),
        (r"Calibration SKIPPED", "calibration", "Calibration skipped (missing GPS or pressure data)"),
        (r"Calibration FAILED", "calibration", "Calibration failed"),
        (r"altitude.*is suspect.*forcing recalibration", "calibration", "Suspect altitude detected — forced recalibration"),
        (r"Post-recalibration altitude", "calibration", "Barometer re-read after suspect recalibration"),

        # Sensor readings
        (r"Altitude reading: ([\d.]+)m.*seaLevel=([\d.]+)", "sensor", "Barometer reading: {0}m (sea-level pressure: {1} hPa)"),
        (r"Barometer returned 0.*retrying", "sensor", "Barometer returned 0 — retry after delay"),
        (r"Flight estimate:.*cabin=([\d.]+)m.*aircraft=([\d.]+)m", "sensor", "Flight altitude estimation active: cabin {0}m → aircraft {1}m"),

        # GPS
        (r"getLocation: FIX in (\d+)ms.*lat=([\d.-]+).*hAcc=([\d.]+)", "gps", "GPS fix acquired in {0}ms (accuracy: {2}m)"),
        (r"getLocation: requesting fix.*timeout=(\d+)ms", "gps", "GPS fix requested (timeout: {0}ms)"),
        (r"getLastKnownLocation:.*age=(\d+)s", "gps", "Cached GPS location used (age: {0}s)"),
        (r"airplane mode ON.*skipping GPS", "gps", "GPS skipped — airplane mode active"),

        # WorkManager
        (r"WM-WrkMgrInitializer.*Initializing", "worker", "WorkManager initialized"),
        (r"WM-Schedulers.*SystemJobScheduler", "worker", "System job scheduler created"),
        (r"Hourly job started", "worker", "Hourly background worker executed"),
        (r"Hourly job completed", "worker", "Hourly background worker completed"),
        (r"Hourly job FAILED", "worker", "Hourly background worker FAILED"),
        (r"Scheduling post-airplane recalibration", "worker", "Post-airplane-mode recalibration scheduled"),

        # Network
        (r"Network.*Connected: (\w+)", "network", "Network connected: {0}"),
        (r"Network.*Lost connection", "network", "Network connection lost"),

        # Surface updates
        (r"onTileRequest", "surface", "Tile render requested"),
        (r"onTileEnterEvent", "surface", "Tile entered viewport — monitor started"),
        (r"onTileLeaveEvent", "surface", "Tile left viewport — monitor stopped"),
        (r"onComplicationRequest", "surface", "Complication data requested"),
        (r"ScreenOn.*requesting complication update", "surface", "Screen-on event triggered complication update"),
        (r"Monitor not active.*restarting", "surface", "Tile elevation monitor restarted after service recreation"),

        # Altitude clamping
        (r"Clamping negative altitude", "clamping", "Negative altitude clamped to 0"),
        (r"Discarding negative altitude", "clamping", "Negative altitude discarded (no ground truth)"),

        # Data retention
        (r"deleteOlderThan", "data", "Old sensor readings purged"),

        # Airplane mode
        (r"Airplane mode (ON|OFF)", "airplane", "Airplane mode toggled: {0}"),
        (r"FlightAltitudeEstimator.*state", "airplane", "Flight estimator state change"),
    ]

    def __init__(self, serial: str, package: str, output_dir: str):
        self.serial = serial
        self.package = package
        self.output_dir = output_dir
        self.observations: List[dict] = []
        self.raw_lines: List[str] = []
        self._process: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

    # start() is defined below with pid parameter

    def stop(self) -> None:
        """Stop monitoring and collect results."""
        self._stop_event.set()
        if self._process:
            self._process.terminate()
            self._process = None
        if self._thread:
            self._thread.join(timeout=3)

    def start(self, pid: int = 0) -> None:
        """Start monitoring logcat in a background thread."""
        subprocess.run([ADB, "-s", self.serial, "logcat", "-c"],
                      capture_output=True, timeout=5)
        self._pid = pid
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._thread.start()

    def update_pid(self, pid: int) -> None:
        """Update the PID to track (call after app restart)."""
        self._pid = pid

    def _old_start(self):
        pass  # replaced by start(pid) above

    def _monitor_loop(self) -> None:
        """Background thread that reads logcat continuously.

        Captures ALL logcat lines and filters by:
        1. PID match (when known)
        2. Package name or truncated process name
        3. Known app-specific log tags
        """
        self._process = subprocess.Popen(
            [ADB, "-s", self.serial, "logcat", "-v", "threadtime"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True,
        )
        noise = re.compile(
            r"EGL_emulation|GraphicsEnvironment|nativeloader|CompatChange|"
            r"ashmem|HWUI|hiddenapi|DisplayManager|InsetsController|"
            r"ImeTracker|DesktopMode|Choreographer|OpenGLRenderer|libEGL|libGLES|"
            r"DecorView|ViewRootImpl|InputMethodManager"
        )
        # Tags used by our app (and common Android framework tags)
        app_tags = re.compile(
            r"SensorRefresh|Calibration|GNSS|Network|Tile|Complication|"
            r"ScreenOn|Worker|WM-|FlightAlt|AirplaneMode|DisplayAltitude|"
            r"ProfileInstaller"
        )
        # Truncated process name in logcat
        pkg_short = self.package.split(".")[-1]  # "altitude"

        while not self._stop_event.is_set():
            line = self._process.stdout.readline()
            if not line:
                break
            line = line.strip()
            if not line or noise.search(line):
                continue

            # Match by PID, package name, or known tags
            is_ours = False
            if self._pid and f" {self._pid} " in line:
                is_ours = True
            elif self.package in line or pkg_short in line:
                is_ours = True
            elif app_tags.search(line):
                is_ours = True

            if is_ours:
                self.raw_lines.append(line)
                self._check_patterns(line)

    def _check_patterns(self, line: str) -> None:
        for pattern, category, template in self.PATTERNS:
            match = re.search(pattern, line, re.IGNORECASE)
            if match:
                groups = match.groups()
                description = template.format(*groups) if groups else template
                # Deduplicate exact observations
                if not any(o["description"] == description for o in self.observations):
                    self.observations.append({
                        "category": category,
                        "description": description,
                        "log_line": line,
                    })
                break

    def save_report(self) -> str:
        """Save observations to a markdown report."""
        path = os.path.join(self.output_dir, "logcat-observations.md")
        with open(path, "w") as f:
            f.write("# Logcat Behavioral Observations\n\n")
            f.write("*Behaviors discovered by monitoring system logs during UI exploration.*\n")
            f.write("*These reveal hidden requirements not visible in the UI.*\n\n")

            # Group by category
            categories = {}
            for obs in self.observations:
                cat = obs["category"]
                if cat not in categories:
                    categories[cat] = []
                categories[cat].append(obs)

            cat_labels = {
                "calibration": "Calibration System",
                "sensor": "Sensor Readings",
                "gps": "GPS / Location",
                "worker": "Background Workers",
                "network": "Network Connectivity",
                "surface": "Watch Surfaces (Tile/Complication)",
                "clamping": "Altitude Clamping",
                "data": "Data Management",
                "airplane": "Airplane Mode",
            }

            for cat, label in cat_labels.items():
                if cat not in categories:
                    continue
                f.write(f"## {label}\n\n")
                for obs in categories[cat]:
                    f.write(f"- {obs['description']}\n")
                f.write("\n")

            # Raw log summary
            f.write(f"## Raw Log Summary\n\n")
            f.write(f"Total lines captured: {len(self.raw_lines)}\n")
            f.write(f"Behavioral observations: {len(self.observations)}\n\n")

            if self.raw_lines:
                f.write("### Sample Log Lines\n\n```\n")
                for line in self.raw_lines[:50]:
                    f.write(f"{line}\n")
                f.write("```\n")

        # Also save as JSON for manifest integration
        json_path = os.path.join(self.output_dir, "logcat-observations.json")
        with open(json_path, "w") as f:
            json.dump(self.observations, f, indent=2)

        return path


class Screen:
    def __init__(self, fingerprint: str, label: str, texts: List[str],
                 screenshot_path: str, clickables: List[dict]):
        self.fingerprint = fingerprint
        self.label = label
        self.texts = texts
        self.screenshot_path = screenshot_path
        self.clickables = clickables
        self.explored_elements: Set[str] = set()  # text of tapped elements
        self.full_view_path: Optional[str] = None
        self.is_live: bool = False  # True if content changes over time (timer, counter)
        self.live_elements: List[str] = []  # texts that changed between dumps

class Transition:
    def __init__(self, from_fp: str, to_fp: str, element_text: str, element_bounds: str):
        self.from_fp = from_fp
        self.to_fp = to_fp
        self.element_text = element_text
        self.element_bounds = element_bounds
        self.side_effects: List[str] = []  # logcat observations triggered by this action

class UIExplorer:
    def __init__(self, serial: str, package: str, output_dir: str,
                 screen_size: int, max_depth: int = 10):
        self.serial = serial
        self.package = package
        self.output_dir = output_dir
        self.screen_size = screen_size
        self.max_depth = max_depth
        self.screens: Dict[str, Screen] = {}
        self.transitions: List[Transition] = []
        self.entry_screen_fp: Optional[str] = None
        self._apk_path: Optional[str] = None
        self._pass1_screens: Set[str] = set()
        self._launch_activity: Optional[str] = None

        os.makedirs(output_dir, exist_ok=True)

        # Try to find the APK for reinstalls
        for candidate in [
            "app/build/outputs/apk/debug/app-debug.apk",
        ]:
            if os.path.exists(candidate):
                self._apk_path = candidate
                break

    def log(self, msg: str) -> None:
        print(f"  [{len(self.screens)} screens] {msg}", file=sys.stderr)

    def _keep_awake(self) -> None:
        """Send a wakeup event to prevent screen timeout during exploration."""
        adb(self.serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")

    def capture_screen(self, wait_for_buttons: bool = True) -> Optional[Screen]:
        """Capture the current screen state. Returns Screen or None if outside app.

        If wait_for_buttons is True and the screen has no clickables, waits
        up to 60s for buttons to appear (handles loading/calibrating screens).
        """
        # Keep screen awake
        self._keep_awake()

        # Check we're still in our app (or a system dialog that's part of the flow)
        current_pkg = get_current_package(self.serial)
        ALLOWED_PACKAGES = {
            self.package,
            "com.google.android.permissioncontroller",  # permission dialogs
        }
        if current_pkg and current_pkg not in ALLOWED_PACKAGES:
            self.log(f"Left app (now in {current_pkg}), pressing back")
            press_back(self.serial)
            time.sleep(1)
            return None

        xml_str = dump_ui(self.serial)
        if not xml_str:
            return None

        root = parse_ui_xml(xml_str)
        if root is None:
            return None

        texts = extract_texts(root)
        fp = screen_fingerprint(texts)
        clickables = extract_clickables(root, self.screen_size)
        label = screen_label(texts)

        # Wait for buttons to appear (loading screens) or scroll to find them
        if wait_for_buttons and not clickables:
            self.log(f"Screen '{label}' has no clickables, checking scroll...")

            # First try scrolling to find buttons
            for scroll_attempt in range(3):
                scroll_down(self.serial, self.screen_size)
                time.sleep(0.5)
                xml_str = dump_ui(self.serial)
                if xml_str:
                    root = parse_ui_xml(xml_str)
                    if root:
                        clickables = extract_clickables(root, self.screen_size)
                        if clickables:
                            self.log(f"  Found {len(clickables)} clickables after scrolling")
                            # Scroll back to top for clean screenshot
                            self._scroll_to_top()
                            time.sleep(0.5)
                            break

            # If still no clickables, wait for them to appear (loading screens)
            # Short wait if screen already has content (not loading — just icon-only buttons)
            if not clickables:
                wait_time = 10 if texts else 60
                self.log(f"  No clickables after scroll, waiting up to {wait_time}s...")
                for wait in range(wait_time):
                    time.sleep(1)
                    xml_str = dump_ui(self.serial)
                    if not xml_str:
                        continue
                    root = parse_ui_xml(xml_str)
                    if root is None:
                        continue
                    texts = extract_texts(root)
                    new_fp = screen_fingerprint(texts)
                    clickables = extract_clickables(root, self.screen_size)
                    if clickables:
                        fp = new_fp
                        label = screen_label(texts)
                        self.log(f"  Buttons appeared after {wait+1}s: '{label}'")
                        break
                    if new_fp != fp:
                        fp = new_fp
                        label = screen_label(texts)
                        self.log(f"  Screen changed after {wait+1}s to '{label}'")
                        if clickables:
                            break

        # Check if we already know this screen
        if fp in self.screens:
            # Update clickables if we found more this time
            existing = self.screens[fp]
            if len(clickables) > len(existing.clickables):
                existing.clickables = clickables
            return existing

        # New screen — capture screenshot
        screenshot_path = os.path.join(self.output_dir, f"screen_{fp}.png")
        screencap(self.serial, screenshot_path)

        # Analyze screen semantics
        analysis = analyze_screen(root, self.screen_size) if root else {}

        screen = Screen(fp, label, texts, screenshot_path, clickables)
        screen.analysis = analysis
        self.screens[fp] = screen

        screen_type = analysis.get("screen_type", "unknown")
        self.log(f"NEW screen: '{label}' ({fp}) — {len(clickables)} clickables, type={screen_type}")

        return screen

    def capture_full_view(self, screen: Screen) -> None:
        """Capture full scrollable view for a screen using scroll-capture."""
        full_path = os.path.join(self.output_dir, f"screen_{screen.fingerprint}_full.png")
        try:
            # Scroll to top first
            for _ in range(5):
                scroll_up(self.serial, self.screen_size)
                time.sleep(0.3)
            time.sleep(0.5)

            script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scroll-capture.py")
            result = subprocess.run(
                ["python3", script,
                 "-s", self.serial,
                 "-o", full_path,
                 "--screen-size", str(self.screen_size),
                 "--scroll-distance", "100",
                 "--no-reduce-motion"],
                capture_output=True, text=True, timeout=60,
            )
            if os.path.exists(full_path):
                img = Image.open(full_path) if HAS_PIL else None
                if img and img.size[1] > self.screen_size + 20:
                    screen.full_view_path = full_path
                    self.log(f"  Full view: {img.size[0]}x{img.size[1]}")
                else:
                    # Not scrollable — full view is same as viewport
                    os.remove(full_path)
        except Exception as e:
            self.log(f"  Full view capture failed: {e}")

    def explore_screen(self, depth: int = 0) -> None:
        """Explore the current screen: capture it, then tap each clickable."""
        if depth > self.max_depth:
            self.log(f"Max depth {self.max_depth} reached, backtracking")
            return

        screen = self.capture_screen()
        if screen is None:
            return

        if self.entry_screen_fp is None:
            self.entry_screen_fp = screen.fingerprint

        # Capture full-view screenshot
        if screen.full_view_path is None and screen.fingerprint not in self._full_view_attempted:
            self._full_view_attempted.add(screen.fingerprint)
            self.capture_full_view(screen)
            # Scroll back to top after full view capture
            self._scroll_to_top()
            time.sleep(0.3)

        # Detect live/changing content (timers, counters)
        self._detect_live_state(screen)

        # Probe for horizontal pages (swipe left/right)
        self._probe_horizontal_navigation(screen)

        # Verify we're still on the right screen after probing
        if not self._ensure_on_screen(screen.fingerprint):
            self.log(f"  Lost position after probing, re-launching")
            self._relaunch_app()
            return

        # Find clickable elements (including off-screen via scrolling)
        all_clickables = self._gather_clickables_with_scroll(screen)

        # For permission dialogs, prioritize the grant option and skip deny
        if self._is_permission_dialog(screen):
            all_clickables = self._prioritize_permission_grant(all_clickables)

        for elem in all_clickables:
            elem_text = elem["text"]
            # For elements without text (icon buttons), use class + bounds as identifier
            elem_id = elem_text if elem_text else f"{elem['class'].split('.')[-1]}@{elem['center']}"
            if elem_id in screen.explored_elements:
                continue
            screen.explored_elements.add(elem_id)

            # Verify we're on the right screen before each tap
            if not self._ensure_on_screen(screen.fingerprint):
                self.log(f"  Lost position, trying to re-navigate")
                self._navigate_back_to(screen)
                if not self._ensure_on_screen(screen.fingerprint):
                    self.log(f"  Cannot restore to '{screen.label}', stopping")
                    return

            display_name = elem_text or elem_id
            self.log(f"  Tapping: '{display_name}' at {elem['center']}")

            # Snapshot logcat for consequence tracking
            logcat_snapshot = self._snapshot_logcat()

            # Scroll to top, then find and tap the element
            self._scroll_to_top()
            time.sleep(0.3)

            tapped = False
            if elem_text:
                # Text-based elements: search by text in the live UI dump
                for scroll_try in range(5):
                    xml_str = dump_ui(self.serial)
                    if not xml_str:
                        break
                    root = parse_ui_xml(xml_str)
                    if not root:
                        break
                    tap_target = self._find_tappable(root, elem_text)
                    if tap_target:
                        cx, cy = tap_target
                        if 0 < cy < self.screen_size:
                            tap(self.serial, cx, cy)
                            tapped = True
                    if tapped:
                        break
                    scroll_down(self.serial, self.screen_size)
                    time.sleep(0.5)
            else:
                # Text-less elements (icon buttons): tap at the stored coordinates
                # Need to re-dump to check the element is still at a visible position
                xml_str = dump_ui(self.serial)
                if xml_str:
                    root = parse_ui_xml(xml_str)
                    if root:
                        # Find by class and approximate position
                        for node in root.iter("node"):
                            if node.get("clickable") != "true":
                                continue
                            bounds_str = node.get("bounds", "")
                            match = re.findall(r'\[(\d+),(\d+)\]', bounds_str)
                            if len(match) != 2:
                                continue
                            cx = (int(match[0][0]) + int(match[1][0])) // 2
                            cy = (int(match[0][1]) + int(match[1][1])) // 2
                            # Match by proximity to stored center
                            dist = abs(cx - elem["center"][0]) + abs(cy - elem["center"][1])
                            if dist < 50 and 0 < cy < self.screen_size:
                                tap(self.serial, cx, cy)
                                tapped = True
                                break

            if not tapped:
                self.log(f"  Could not find '{display_name}' to tap, skipping")
                continue

            time.sleep(1.5)

            # Collect action consequences from logcat
            new_observations = self._get_new_observations(logcat_snapshot)
            if new_observations:
                self.log(f"  Side effects: {', '.join(new_observations[:3])}")

            # Capture what we transitioned to
            new_screen = self.capture_screen()

            if new_screen is None:
                # Left the app — grant permissions and re-launch
                self._auto_grant_if_permission_screen(elem_text, screen.texts)
                self._relaunch_app()
                time.sleep(2)
                # After re-launch, capture where we are now
                relaunch_screen = self.capture_screen()
                if relaunch_screen is None:
                    continue
                if relaunch_screen.fingerprint != screen.fingerprint:
                    transition = Transition(
                        from_fp=screen.fingerprint,
                        to_fp=relaunch_screen.fingerprint,
                        element_text=elem_text,
                        element_bounds="",
                    )
                    transition.side_effects = new_observations
                    self.transitions.append(transition)
                    self.log(f"  Transition (via relaunch): '{screen.label}' -> "
                             f"'{relaunch_screen.label}' via '{elem_text}'")
                    # Continue exploring from the new screen
                    self.explore_screen(depth + 1)
                    # After exploring the new subtree, try to come back
                    # If we can't, just continue — we've explored forward
                    back_screen = self.capture_screen(wait_for_buttons=False)
                    if back_screen and back_screen.fingerprint == screen.fingerprint:
                        continue  # Back on the original screen, try more buttons
                    return  # Can't get back, done with this screen
                continue

            if new_screen.fingerprint != screen.fingerprint:
                # Navigated to a new/different screen
                transition = Transition(
                    from_fp=screen.fingerprint,
                    to_fp=new_screen.fingerprint,
                    element_text=elem_text,
                    element_bounds="",
                )
                transition.side_effects = new_observations
                self.transitions.append(transition)
                self.log(f"  Transition: '{screen.label}' -> '{new_screen.label}' via '{elem_text}'")

                # Recursively explore the new screen
                self.explore_screen(depth + 1)

                # Navigate back
                self._navigate_back_to(screen)

    def _is_permission_dialog(self, screen: Screen) -> bool:
        """Check if screen is a system permission dialog."""
        all_text = " ".join(screen.texts).lower()
        return ("allow" in all_text and "access" in all_text) or \
               "permission" in all_text

    def _prioritize_permission_grant(self, clickables: List[dict]) -> List[dict]:
        """Reorder clickables: grant options first, deny options last.

        During main exploration, only the first (grant) option is tapped.
        Deny options are recorded for alternative path exploration later.
        """
        grant_keywords = ["while using", "allow", "only this time"]
        deny_keywords = ["don't allow", "deny", "cancel"]

        grants = []
        denies = []
        others = []
        for elem in clickables:
            text_lower = (elem.get("text") or "").lower()
            if any(kw in text_lower for kw in grant_keywords):
                grants.append(elem)
            elif any(kw in text_lower for kw in deny_keywords):
                denies.append(elem)
            else:
                others.append(elem)
        # Grant first, then others, then deny — explorer taps first and records rest
        return grants + others + denies

    def _detect_live_state(self, screen: Screen) -> None:
        """Detect if a screen has live/changing content (timers, counters).

        Takes two UI dumps 2 seconds apart and compares text content.
        If specific texts changed while the screen fingerprint stayed the same,
        the screen is marked as 'live' — it represents an ongoing activity.
        """
        if screen.fingerprint in self._live_probed:
            return
        self._live_probed.add(screen.fingerprint)

        xml1 = dump_ui(self.serial)
        if not xml1:
            return
        root1 = parse_ui_xml(xml1)
        if not root1:
            return
        texts1 = extract_texts(root1)

        time.sleep(2)

        xml2 = dump_ui(self.serial)
        if not xml2:
            return
        root2 = parse_ui_xml(xml2)
        if not root2:
            return
        texts2 = extract_texts(root2)

        # Compare — find texts that changed
        changed = []
        # Match by position (same index = same element)
        for i in range(min(len(texts1), len(texts2))):
            if texts1[i] != texts2[i]:
                # Check if both look like dynamic values (numbers, times)
                t1, t2 = texts1[i], texts2[i]
                if (re.search(r'\d', t1) and re.search(r'\d', t2)):
                    changed.append(f"'{t1}' -> '{t2}'")

        if changed:
            screen.is_live = True
            screen.live_elements = changed
            self.log(f"  LIVE screen detected — changing content: {', '.join(changed[:3])}")

    _live_probed: Set[str] = set()

    def _exit_current_state(self) -> None:
        """Reason about the current screen and find a way to exit/dismiss it.

        Uses the screen analysis to find exit options. Searches the current
        screen and adjacent horizontal pages. Falls back to back button.
        """
        for attempt in range(5):
            self._keep_awake()
            xml_str = dump_ui(self.serial)
            if not xml_str:
                break
            root = parse_ui_xml(xml_str)
            if not root:
                break

            analysis = analyze_screen(root, self.screen_size)
            exit_options = analysis["exit_options"]

            if exit_options:
                # Found exit option — tap it
                opt = exit_options[0]
                self.log(f"  Found exit option: '{opt['text']}' (role={opt['role']})")
                tap(self.serial, opt["center"][0], opt["center"][1])
                time.sleep(2)

                # Check if there's a confirmation dialog
                xml2 = dump_ui(self.serial)
                if xml2:
                    root2 = parse_ui_xml(xml2)
                    if root2:
                        analysis2 = analyze_screen(root2, self.screen_size)
                        if analysis2["screen_type"] == "dialog":
                            # Tap the exit/dismiss option on the confirmation
                            dismiss = analysis2["exit_options"] or [
                                e for e in analysis2["elements"]
                                if e["role"] == "dismiss" and e["interactive"]
                            ]
                            if dismiss:
                                self.log(f"  Confirming: '{dismiss[0]['text']}'")
                                tap(self.serial, dismiss[0]["center"][0],
                                    dismiss[0]["center"][1])
                                time.sleep(2)
                return

            # No exit on current page — try scrolling down (exit button may be below fold)
            if attempt == 0:
                scroll_down(self.serial, self.screen_size)
                time.sleep(0.5)
                continue

            # Try adjacent horizontal page
            swipe_left(self.serial, self.screen_size)
            time.sleep(1)

        # No exit found anywhere — fall back to back button
        self.log(f"  No exit option found via analysis, pressing back")
        for _ in range(3):
            press_back(self.serial)
            time.sleep(1)

    def _snapshot_logcat(self) -> int:
        """Return current count of logcat observations (for before/after comparison)."""
        if hasattr(self, 'logcat_monitor'):
            return len(self.logcat_monitor.observations)
        return 0

    def _get_new_observations(self, snapshot: int) -> List[str]:
        """Return logcat observations added since the snapshot."""
        if hasattr(self, 'logcat_monitor'):
            return [obs["description"]
                    for obs in self.logcat_monitor.observations[snapshot:]]
        return []

    def _ensure_on_screen(self, target_fp: str) -> bool:
        """Verify we're on the expected screen. If not, try to get back.

        Scrolls to top first (fingerprint depends on visible content),
        then tries swipes and back button.
        """
        # Scroll to top — fingerprint depends on what's visible
        self._scroll_to_top()
        time.sleep(0.3)

        xml_str = dump_ui(self.serial)
        if not xml_str:
            return False
        root = parse_ui_xml(xml_str)
        if not root:
            return False
        current_fp = screen_fingerprint(extract_texts(root))
        if current_fp == target_fp:
            return True

        # Try horizontal swipes first (undo horizontal probing)
        for swipe_fn in [swipe_right, swipe_left]:
            for _ in range(3):
                swipe_fn(self.serial, self.screen_size)
                time.sleep(0.5)
                xml_str = dump_ui(self.serial)
                if xml_str:
                    root = parse_ui_xml(xml_str)
                    if root and screen_fingerprint(extract_texts(root)) == target_fp:
                        return True
            # Undo these swipes before trying the other direction
            reverse = swipe_left if swipe_fn == swipe_right else swipe_right
            for _ in range(3):
                reverse(self.serial, self.screen_size)
                time.sleep(0.3)

        # Analyze current screen to decide how to get back
        xml_str = dump_ui(self.serial)
        if xml_str:
            root = parse_ui_xml(xml_str)
            if root:
                analysis = analyze_screen(root, self.screen_size)
                if analysis["screen_type"] == "active_session":
                    # In an active session — need to exit it first
                    self.log(f"  In active session, exiting before navigating back")
                    self._exit_current_state()
                    # Check if that got us back
                    xml_str = dump_ui(self.serial)
                    if xml_str:
                        root = parse_ui_xml(xml_str)
                        if root and screen_fingerprint(extract_texts(root)) == target_fp:
                            return True

        # Try back button
        for _ in range(3):
            press_back(self.serial)
            time.sleep(1)
            current_pkg = get_current_package(self.serial)
            if current_pkg and current_pkg != self.package:
                self._launch_app()
                break
            xml_str = dump_ui(self.serial)
            if xml_str:
                root = parse_ui_xml(xml_str)
                if root and screen_fingerprint(extract_texts(root)) == target_fp:
                    return True

        self.log(f"  Could not restore to screen {target_fp}")
        return False

    def _detect_pagination_indicators(self) -> dict:
        """Detect pagination indicator dots in the UI.

        Returns dict with:
          'vertical_dots': True if dots on the right edge (vertical scroll indicator)
          'horizontal_dots': True if dots on the bottom edge (horizontal page indicator)
          'has_scrollable_list': True if a vertical scrollable container exists
        """
        result = {"vertical_dots": False, "horizontal_dots": False, "has_scrollable_list": False}

        xml_str = dump_ui(self.serial)
        if not xml_str:
            return result
        root = parse_ui_xml(xml_str)
        if not root:
            return result

        right_edge = self.screen_size * 0.85
        bottom_edge = self.screen_size * 0.85

        for node in root.iter("node"):
            bounds_str = node.get("bounds", "")
            match = re.findall(r'\[(\d+),(\d+)\]', bounds_str)
            if len(match) != 2:
                continue
            left, top = int(match[0][0]), int(match[0][1])
            right, bottom = int(match[1][0]), int(match[1][1])
            w, h = right - left, bottom - top

            # Scroll indicator: thin element on the right edge
            if left > right_edge and w < 20 and h > self.screen_size * 0.3:
                result["vertical_dots"] = True

            # Page indicator: thin element on the bottom edge
            if top > bottom_edge and h < 20 and w > 20:
                result["horizontal_dots"] = True

            # Scrollable container
            if node.get("scrollable") == "true" and h >= w and h > self.screen_size * 0.5:
                result["has_scrollable_list"] = True

        return result

    def _probe_horizontal_navigation(self, screen: Screen) -> None:
        """Detect horizontal pages by swiping left/right and comparing content.

        Skips screens with vertical scrollable lists (swipes trigger item
        actions on Wear OS, not horizontal pagination).
        """
        if screen.fingerprint in self._horizontal_probed:
            return
        self._horizontal_probed.add(screen.fingerprint)

        indicators = self._detect_pagination_indicators()
        if indicators["has_scrollable_list"] and not indicators["horizontal_dots"]:
            self.log(f"  Skipping horizontal probe (vertical list, no horizontal indicators)")
            return
        if not indicators["horizontal_dots"]:
            # No horizontal indicators — only probe if there's evidence of pages
            # (multiple elements suggest a content screen worth probing)
            clickables = extract_clickables(
                parse_ui_xml(dump_ui(self.serial) or "<h/>") or ET.Element("x"),
                self.screen_size)
            text_elements = [c for c in clickables if c.get("text")]
            if len(text_elements) < 2:
                self.log(f"  Skipping horizontal probe (no indicators, few elements)")
                return
        if indicators["horizontal_dots"]:
            self.log(f"  Horizontal page indicators detected — probing")

        self._keep_awake()
        self._scroll_to_top()
        time.sleep(0.3)

        for direction, swipe_fn, reverse_fn, label in [
            ("left", swipe_left, swipe_right, "Swipe left"),
            ("right", swipe_right, swipe_left, "Swipe right"),
        ]:
            # Get current state
            xml_before = dump_ui(self.serial)
            if not xml_before:
                continue
            root_before = parse_ui_xml(xml_before)
            if not root_before:
                continue
            fp_before = screen_fingerprint(extract_texts(root_before))

            # Swipe
            swipe_fn(self.serial, self.screen_size)
            time.sleep(1)

            # Check if still in our app
            current_pkg = get_current_package(self.serial)
            if current_pkg and current_pkg != self.package:
                # Swiped out of the app entirely — swipe back
                reverse_fn(self.serial, self.screen_size)
                time.sleep(0.5)
                continue

            # Get new state
            xml_after = dump_ui(self.serial)
            if not xml_after:
                reverse_fn(self.serial, self.screen_size)
                time.sleep(0.5)
                continue
            root_after = parse_ui_xml(xml_after)
            if not root_after:
                reverse_fn(self.serial, self.screen_size)
                time.sleep(0.5)
                continue

            texts_after = extract_texts(root_after)
            fp_after = screen_fingerprint(texts_after)

            if fp_after != fp_before:
                # Verify it's a real page change, not a transient animation.
                # Wait a moment and re-check — transient states revert.
                time.sleep(1)
                xml_verify = dump_ui(self.serial)
                if xml_verify:
                    root_verify = parse_ui_xml(xml_verify)
                    if root_verify:
                        fp_verify = screen_fingerprint(extract_texts(root_verify))
                        if fp_verify == fp_before:
                            # Reverted — was just an animation/overscroll
                            continue
                        # Use the verified fingerprint
                        fp_after = fp_verify
                        texts_after = extract_texts(root_verify)

                self.log(f"  Horizontal page found ({label}): "
                         f"'{screen.label}' -> '{screen_label(texts_after)}'")

                # Capture the new page as a screen
                new_screen = self.capture_screen(wait_for_buttons=False)
                if new_screen and new_screen.fingerprint != screen.fingerprint:
                    self.transitions.append(Transition(
                        from_fp=screen.fingerprint,
                        to_fp=new_screen.fingerprint,
                        element_text=label,
                        element_bounds="",
                    ))
                    self.transitions.append(Transition(
                        from_fp=new_screen.fingerprint,
                        to_fp=screen.fingerprint,
                        element_text=f"Swipe {'right' if direction == 'left' else 'left'}",
                        element_bounds="",
                    ))

                    # Check if new page has live content (timer, active session)
                    self._detect_live_state(new_screen)
                    if new_screen.is_live:
                        self.log(f"  Active session detected — looking for exit action")
                        # Try to find and tap "End" or similar exit button
                        self._exit_current_state()
                        break  # Don't probe more horizontal from live screens

                    # Recursively probe the new page for more horizontal pages
                    self._probe_horizontal_navigation(new_screen)

            # Restore to original screen
            restored = False

            # Try reverse swipe first
            reverse_fn(self.serial, self.screen_size)
            time.sleep(0.5)
            xml_check = dump_ui(self.serial)
            if xml_check:
                root_check = parse_ui_xml(xml_check)
                if root_check and screen_fingerprint(extract_texts(root_check)) == fp_before:
                    restored = True

            # If reverse swipe didn't work, try back button
            if not restored:
                press_back(self.serial)
                time.sleep(1)
                xml_check = dump_ui(self.serial)
                if xml_check:
                    root_check = parse_ui_xml(xml_check)
                    if root_check and screen_fingerprint(extract_texts(root_check)) == fp_before:
                        restored = True

            if not restored:
                self.log(f"  Could not restore after horizontal probe")
                break  # Stop probing in other directions

    _horizontal_probed: Set[str] = set()

    def _find_tappable(self, root: ET.Element, target_text: str) -> Optional[Tuple[int, int]]:
        """Find a tappable element by text. Returns (cx, cy) or None.

        Handles cases where the clickable container is a parent of the text node.
        Checks that the tap point is within the circular Wear OS viewport.
        """
        for node in root.iter("node"):
            node_text = node.get("text", "").strip()
            if node_text != target_text:
                continue
            bounds_str = node.get("bounds", "")
            if not bounds_str:
                continue
            match = re.findall(r'\[(\d+),(\d+)\]', bounds_str)
            if len(match) != 2:
                continue
            cx = (int(match[0][0]) + int(match[1][0])) // 2
            cy = (int(match[0][1]) + int(match[1][1])) // 2
            # Check the tap point is inside the circular viewport
            # (not just within the square bounds — corners are clipped)
            r = self.screen_size / 2
            dx, dy = cx - r, cy - r
            if dx * dx + dy * dy > (r - 10) * (r - 10):  # 10px margin
                continue  # Outside circular viewport — need to scroll
            return (cx, cy)
        return None

    def _scroll_to_top(self) -> None:
        for _ in range(3):
            scroll_up(self.serial, self.screen_size)
            time.sleep(0.15)

    def _gather_clickables_with_scroll(self, screen: Screen) -> List[dict]:
        """Gather clickables from current position and after scrolling.

        Uses text-based dedup since bounds change with scroll position.
        """
        all_elems = list(screen.clickables)
        seen_texts = {e["text"] for e in all_elems if e["text"]}

        # Scroll down and check for more clickables
        for _ in range(5):
            scroll_down(self.serial, self.screen_size)
            time.sleep(0.5)
            xml_str = dump_ui(self.serial)
            if not xml_str:
                break
            root = parse_ui_xml(xml_str)
            if root is None:
                break
            new_clickables = extract_clickables(root, self.screen_size)
            added_any = False
            for elem in new_clickables:
                if elem["text"] and elem["text"] not in seen_texts:
                    seen_texts.add(elem["text"])
                    all_elems.append(elem)
                    added_any = True
            if not added_any:
                break  # No new elements found, stop scrolling

        # Scroll back to top
        self._scroll_to_top()
        time.sleep(0.5)
        return all_elems

    _full_view_attempted: Set[str] = set()
    _foreground_granted: bool = False
    _relaunch_count: int = 0

    def _launch_app(self) -> None:
        """Launch the app using the best available method."""
        adb(self.serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
        time.sleep(0.5)

        if self._launch_activity:
            # Explicit activity specified
            activity = self._launch_activity
            if "/" not in activity:
                activity = f"{self.package}/{activity}"
            adb(self.serial, "shell", "am", "start", "-n", activity)
        else:
            # Try resolve-activity first
            output = adb(self.serial, "shell", "cmd", "package", "resolve-activity",
                        "--brief", self.package)
            activity = ""
            for line in output.strip().split("\n"):
                if self.package in line and "/" in line:
                    activity = line.strip()
                    break
            if activity:
                adb(self.serial, "shell", "am", "start", "-n", activity)
            else:
                adb(self.serial, "shell", "monkey", "-p", self.package,
                    "-c", "android.intent.category.LAUNCHER", "1")
        time.sleep(3)

    def _relaunch_app(self) -> None:
        """Re-launch the app after leaving it."""
        self._relaunch_count += 1
        if self._relaunch_count > 10:
            self.log("Too many re-launches, stopping exploration")
            return
        self.log("Re-launching app...")
        adb(self.serial, "shell", "am", "force-stop", self.package)
        time.sleep(0.5)
        self._launch_app()

    def _auto_grant_if_permission_screen(self, button_text: str,
                                         screen_texts: List[str] = None) -> None:
        """Grant the minimum permission needed based on screen context.

        Only called when we've truly left the app (e.g., opened system Settings
        which is not a permission dialog). Permission dialogs are handled as
        regular screens by the explorer.
        """
        text_lower = button_text.lower()
        all_text = " ".join(screen_texts or []).lower()

        if not any(kw in text_lower for kw in
                   ["settings", "permission", "location", "allow", "open"]):
            return

        if "background" in all_text or "all the time" in all_text:
            self.log("  Auto-granting BACKGROUND location")
            grant_background_location(self.serial, self.package)
        elif not self._foreground_granted:
            self.log("  Auto-granting FOREGROUND location only")
            grant_foreground_location(self.serial, self.package)
            self._foreground_granted = True
        else:
            self.log("  Auto-granting BACKGROUND location (escalation)")
            grant_background_location(self.serial, self.package)

        time.sleep(1)

    def _navigate_back_to(self, target_screen: Screen) -> None:
        """Try to navigate back to a target screen.

        First tries back button. If that fails, tries to re-navigate
        by tapping the known transition path from the current screen.
        """
        for attempt in range(3):
            press_back(self.serial)
            time.sleep(1.5)

            screen = self.capture_screen(wait_for_buttons=False)
            if screen is None:
                self._relaunch_app()
                return
            if screen.fingerprint == target_screen.fingerprint:
                return

        # Back didn't work — try re-navigating via known transitions
        current = self.capture_screen(wait_for_buttons=False)
        if current:
            # Look for a transition from the current screen to the target
            for t in self.transitions:
                if t.from_fp == current.fingerprint and t.to_fp == target_screen.fingerprint:
                    self.log(f"  Re-navigating to '{target_screen.label}' via '{t.element_text}'")
                    self._scroll_to_top()
                    time.sleep(0.3)
                    for scroll_try in range(4):
                        xml_str = dump_ui(self.serial)
                        if xml_str:
                            root = parse_ui_xml(xml_str)
                            if root:
                                tap_target = self._find_tappable(root, t.element_text)
                                if tap_target and 0 < tap_target[1] < self.screen_size:
                                    tap(self.serial, tap_target[0], tap_target[1])
                                    time.sleep(2)
                                    result = self.capture_screen(wait_for_buttons=False)
                                    if result and result.fingerprint == target_screen.fingerprint:
                                        return
                                    break
                        scroll_down(self.serial, self.screen_size)
                        time.sleep(0.3)

        self.log(f"  Could not navigate back to '{target_screen.label}', re-launching")
        self._relaunch_app()

    def run(self) -> None:
        """Run the full exploration."""
        self._full_view_attempted = set()
        self._horizontal_probed = set()
        self._live_probed = set()
        self._foreground_granted = False
        self._relaunch_count = 0
        self.logcat_monitor = LogcatMonitor(self.serial, self.package, self.output_dir)
        self.log(f"Starting exploration of {self.package}")

        adb(self.serial, "shell", "settings", "put", "global", "reduce_motion", "1")
        self.logcat_monitor.start(pid=0)

        # Inspect the installed package for metadata
        self.log("Inspecting package metadata...")
        self.package_info = inspect_package(self.serial, self.package)
        if self.package_info["standalone"] is True:
            self.log(f"  Standalone Wear OS app (no phone companion)")
        if self.package_info["has_tile"]:
            self.log(f"  Has Tile service")
        if self.package_info["has_complication"]:
            types = self.package_info.get("complication_types", "unknown")
            period = self.package_info.get("complication_update_period_seconds")
            self.log(f"  Has Complication service (types: {types}, update: {period}s)")
        if self.package_info["has_appfunctions"]:
            self.log(f"  Has AppFunctions (Gemini integration)")
        for svc in self.package_info["services"]:
            if svc not in ("TileService", "ComplicationService", "AppFunctionService"):
                self.log(f"  Has {svc}")
        self.log(f"  SDK: min={self.package_info['min_sdk']} target={self.package_info['target_sdk']}")
        self.log(f"  Version: {self.package_info['version_name']} (code {self.package_info['version_code']})")

        try:
            # Launch 1: cold start (force-stop first)
            adb(self.serial, "shell", "am", "force-stop", self.package)
            time.sleep(1)
            self._launch_app()
            time.sleep(1)

            first_screen = self.capture_screen(wait_for_buttons=True)
            if first_screen:
                self._launch_states = [("cold_start", first_screen.fingerprint, first_screen.label)]
            else:
                self._launch_states = []

            self.explore_screen()

            # Launch 2: check if app opens to a different screen
            # (e.g., timer running vs timer presets, logged in vs onboarding)
            self.log("Checking for alternate launch state...")
            adb(self.serial, "shell", "am", "force-stop", self.package)
            time.sleep(1)
            self._launch_app()
            time.sleep(1)
            relaunch_screen = self.capture_screen(wait_for_buttons=True)
            if relaunch_screen:
                if not self._launch_states or relaunch_screen.fingerprint != self._launch_states[0][1]:
                    self._launch_states.append(("warm_start", relaunch_screen.fingerprint, relaunch_screen.label))
                    self.log(f"  Different launch state: '{relaunch_screen.label}' "
                             f"(vs '{self._launch_states[0][2]}' on cold start)")
                    # Explore from this alternate state
                    self.explore_screen()
                else:
                    self.log(f"  Same launch state: '{relaunch_screen.label}'")

            self._pass1_screens = set(self.screens.keys())

            # Second pass: grant all permissions, re-launch, and tap through
            # already-explored screens to reach new ones behind permission gates
            self.log("Second pass: granting all permissions...")
            grant_all_permissions(self.serial, self.package)
            self._relaunch_app()
            time.sleep(2)

            # Tap through known screens to advance the app
            last_fp = None
            stuck_count = 0
            for _ in range(20):
                screen = self.capture_screen()
                if screen is None:
                    break
                if screen.fingerprint not in self._pass1_screens:
                    # New screen! Explore it
                    self.log(f"Second pass found new screen: '{screen.label}'")
                    self.explore_screen()
                    break
                # Already seen — tap the first text-labeled button to advance
                clickables = self._gather_clickables_with_scroll(screen)
                # Prefer buttons with text labels (skip icon-only buttons)
                text_clickables = [c for c in clickables if c.get("text")]
                if not text_clickables:
                    break
                first = text_clickables[0]
                tap_target = None
                for scroll_try in range(4):
                    xml_str = dump_ui(self.serial)
                    if xml_str:
                        root = parse_ui_xml(xml_str)
                        if root:
                            tap_target = self._find_tappable(root, first["text"])
                    if tap_target:
                        break
                    scroll_down(self.serial, self.screen_size)
                    time.sleep(0.3)
                if tap_target:
                    self.log(f"  Advancing past '{screen.label}' via '{first['text']}'")
                    tap(self.serial, tap_target[0], tap_target[1])
                    time.sleep(1.5)
                    # Detect if we're stuck (same screen after tapping)
                    if screen.fingerprint == last_fp:
                        stuck_count += 1
                        if stuck_count >= 3:
                            self.log(f"  Stuck on '{screen.label}', stopping advance")
                            break
                    else:
                        stuck_count = 0
                    last_fp = screen.fingerprint
                else:
                    break

            # Pass 3+: Explore alternative paths (deny permissions, skip options).
            # Skip for system apps (no permission dialogs to explore).
            if self._apk_path:
                self._explore_alternative_paths()
            else:
                self.log("Skipping alternative paths (no APK for reinstall)")

        finally:
            adb(self.serial, "shell", "settings", "put", "global", "reduce_motion", "0")
            self.logcat_monitor.stop()

        # Save logcat observations
        report_path = self.logcat_monitor.save_report()
        num_obs = len(self.logcat_monitor.observations)
        self.log(f"Logcat: {num_obs} behavioral observations saved to {report_path}")

        self.log(f"Exploration complete: {len(self.screens)} screens, "
                 f"{len(self.transitions)} transitions, "
                 f"{num_obs} logcat observations")

    def _fresh_install(self) -> None:
        """Uninstall and reinstall the app for a clean state."""
        adb(self.serial, "shell", "am", "force-stop", self.package)
        adb(self.serial, "shell", "pm", "uninstall", self.package)
        time.sleep(1)
        # Find and install APK — look in standard build output
        apk = None
        for candidate in [
            "app/build/outputs/apk/debug/app-debug.apk",
            self._apk_path,
        ]:
            if candidate and os.path.exists(candidate):
                apk = candidate
                break
        if apk:
            adb(self.serial, "shell", "input", "keyevent", "KEYCODE_HOME")
            time.sleep(0.5)
            subprocess.run([ADB, "-s", self.serial, "install", "-r", apk],
                          capture_output=True, timeout=30)
        else:
            self.log("  WARN: Could not find APK for reinstall")

    def _tap_through_to(self, target_texts: List[str],
                        choices: Dict[str, str],
                        max_steps: int = 15) -> Optional['Screen']:
        """Navigate from app launch to a screen containing target_texts,
        making specific choices at decision points.

        Args:
            target_texts: Stop when a screen contains any of these texts.
            choices: Map of screen_fingerprint -> button_text to tap.
                     If a screen isn't in the map, tap the first available button.
        Returns:
            The Screen we stopped at, or None.
        """
        for step in range(max_steps):
            screen = self.capture_screen()
            if screen is None:
                self._relaunch_app()
                time.sleep(2)
                continue

            # Check if we've reached the target
            all_text = " ".join(screen.texts).lower()
            for t in target_texts:
                if t.lower() in all_text:
                    return screen

            # Find what to tap
            clickables = self._gather_clickables_with_scroll(screen)
            if not clickables:
                time.sleep(2)
                continue

            # Check if there's a specific choice for this screen
            button_text = choices.get(screen.fingerprint)
            if button_text is None:
                # Default: tap first clickable
                button_text = clickables[0]["text"]

            if not button_text:
                break

            # Tap the button
            self._scroll_to_top()
            time.sleep(0.3)
            tapped = False
            for scroll_try in range(4):
                xml_str = dump_ui(self.serial)
                if xml_str:
                    root = parse_ui_xml(xml_str)
                    if root:
                        target = self._find_tappable(root, button_text)
                        if target and 0 < target[1] < self.screen_size:
                            tap(self.serial, target[0], target[1])
                            tapped = True
                            break
                scroll_down(self.serial, self.screen_size)
                time.sleep(0.3)
            if not tapped:
                break
            time.sleep(2)

        return None

    def _explore_alternative_paths(self) -> None:
        """Explore alternative paths by making different choices at decision points.

        For each permission dialog or choice screen found in the main exploration,
        does a fresh install and takes the alternative path to discover what
        screens appear when the user denies permissions or skips steps.
        """
        # Collect decision points: screens with multiple clickable options
        # where we only explored one path
        alt_paths = []

        for fp, screen in self.screens.items():
            if not self._is_permission_dialog(screen):
                # Check for screens with Skip/Allow type choices
                texts = [e["text"].lower() for e in screen.clickables if e.get("text")]
                has_skip = any("skip" in t for t in texts)
                has_allow = any("allow" in t for t in texts)
                if not (has_skip and has_allow):
                    continue

            # Find which buttons we explored and which we didn't
            explored_texts = set()
            for t in self.transitions:
                if t.from_fp == fp:
                    explored_texts.add(t.element_text.lower())

            all_buttons = [e["text"] for e in screen.clickables if e.get("text")]
            # Also check texts found via scrolling in the manifest
            unexplored = [b for b in all_buttons
                          if b.lower() not in explored_texts and b]

            if unexplored:
                alt_paths.append((fp, screen, unexplored))

        if not alt_paths:
            self.log("No alternative paths to explore")
            return

        # Also look for deny options on permission dialogs that were filtered
        for fp, screen in self.screens.items():
            if self._is_permission_dialog(screen):
                deny_options = ["Don't allow", "Only this time"]
                for opt in deny_options:
                    already = any(t.element_text == opt for t in self.transitions
                                  if t.from_fp == fp)
                    if not already:
                        if (fp, screen, [opt]) not in alt_paths:
                            alt_paths.append((fp, screen, [opt]))

        for fp, screen, buttons in alt_paths:
            for button_text in buttons:
                self.log(f"\nAlternative path: '{screen.label}' -> tap '{button_text}'")
                self._explore_single_alternative(fp, screen, button_text)

    def _explore_single_alternative(self, decision_fp: str, decision_screen: Screen,
                                     alt_button: str) -> None:
        """Fresh install, navigate to the decision screen, tap the alternative button."""
        self._fresh_install()
        time.sleep(1)
        self._relaunch_count = 0
        self._foreground_granted = False

        # Launch the app
        self._relaunch_app()
        time.sleep(2)

        # Build the choices map: for all screens BEFORE the decision point,
        # take the same path as the main exploration. At the decision point,
        # take the alternative.
        # We navigate by tapping through screens until we reach the decision screen.
        for step in range(20):
            screen = self.capture_screen()
            if screen is None:
                # Left app — auto-grant to keep moving
                self._auto_grant_if_permission_screen("Open Settings", [])
                self._relaunch_app()
                time.sleep(2)
                continue

            if screen.fingerprint == decision_fp:
                # We're at the decision point — tap the alternative button
                self.log(f"  Reached decision point: '{screen.label}'")
                self._scroll_to_top()
                time.sleep(0.3)
                tapped = False
                for scroll_try in range(4):
                    xml_str = dump_ui(self.serial)
                    if xml_str:
                        root = parse_ui_xml(xml_str)
                        if root:
                            target = self._find_tappable(root, alt_button)
                            if target and 0 < target[1] < self.screen_size:
                                tap(self.serial, target[0], target[1])
                                tapped = True
                                break
                    scroll_down(self.serial, self.screen_size)
                    time.sleep(0.3)

                if not tapped:
                    self.log(f"  Could not tap '{alt_button}', aborting this path")
                    return

                time.sleep(2)
                # Capture what we got
                new_screen = self.capture_screen()
                if new_screen is None:
                    # Left app (e.g., denied permission)
                    press_back(self.serial)
                    time.sleep(1)
                    new_screen = self.capture_screen()

                if new_screen and new_screen.fingerprint != decision_fp:
                    self.transitions.append(Transition(
                        from_fp=decision_fp,
                        to_fp=new_screen.fingerprint,
                        element_text=alt_button,
                        element_bounds="",
                    ))
                    self.log(f"  Alternative: '{decision_screen.label}' "
                             f"-> '{new_screen.label}' via '{alt_button}'")
                    # Explore one level deep from here
                    self.explore_screen(depth=self.max_depth - 2)
                return

            # Not at the decision point yet — tap the first button to advance
            clickables = self._gather_clickables_with_scroll(screen)
            if not clickables:
                time.sleep(2)
                continue

            # For permission dialogs before the decision point, grant
            if self._is_permission_dialog(screen):
                grants = self._prioritize_permission_grant(clickables)
                if grants:
                    btn = grants[0]["text"]
                else:
                    btn = clickables[0]["text"]
            else:
                btn = clickables[0]["text"]

            self._scroll_to_top()
            time.sleep(0.3)
            for scroll_try in range(4):
                xml_str = dump_ui(self.serial)
                if xml_str:
                    root = parse_ui_xml(xml_str)
                    if root:
                        target = self._find_tappable(root, btn)
                        if target and 0 < target[1] < self.screen_size:
                            tap(self.serial, target[0], target[1])
                            break
                scroll_down(self.serial, self.screen_size)
                time.sleep(0.3)
            time.sleep(2)

        self.log(f"  Could not reach decision point '{decision_screen.label}'")

    def save_manifest(self) -> str:
        """Save exploration results as JSON manifest."""
        manifest = {
            "package": self.package,
            "entry_screen": self.entry_screen_fp,
            "launch_states": self._launch_states if hasattr(self, '_launch_states') else [],
            "package_info": self.package_info if hasattr(self, 'package_info') else {},
            "screens": {},
            "transitions": [],
        }

        for fp, screen in self.screens.items():
            manifest["screens"][fp] = {
                "fingerprint": fp,
                "label": screen.label,
                "texts": screen.texts,
                "screenshot": os.path.basename(screen.screenshot_path),
                "full_view": os.path.basename(screen.full_view_path) if screen.full_view_path else None,
                "clickable_count": len(screen.clickables),
                "is_live": screen.is_live,
                "live_elements": screen.live_elements,
                "screen_type": screen.analysis.get("screen_type") if hasattr(screen, "analysis") else None,
                "element_roles": [
                    {"text": e["text"], "role": e["role"]}
                    for e in (screen.analysis.get("elements", []) if hasattr(screen, "analysis") else [])
                    if e["role"] != "label"  # skip plain labels to keep it concise
                ],
            }

        for t in self.transitions:
            manifest["transitions"].append({
                "from": t.from_fp,
                "to": t.to_fp,
                "label": t.element_text,
                "side_effects": t.side_effects,
            })

        if hasattr(self, 'logcat_monitor'):
            manifest["logcat_observations"] = self.logcat_monitor.observations

        path = os.path.join(self.output_dir, "manifest.json")
        with open(path, "w") as f:
            json.dump(manifest, f, indent=2)
        self.log(f"Manifest saved: {path}")
        return path


# ---------------------------------------------------------------------------
# Flow diagram generation from manifest
# ---------------------------------------------------------------------------

def generate_dot_from_manifest(manifest_path: str, images_dir: str) -> str:
    """Generate Graphviz DOT from explorer manifest."""
    with open(manifest_path) as f:
        manifest = json.load(f)

    # Import pill processor if available
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "pill_screenshot",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "pill-screenshot.py"),
        )
        pill_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pill_mod)
        make_pill = pill_mod.make_pill
    except Exception:
        make_pill = None

    screens = manifest["screens"]
    transitions = manifest["transitions"]
    entry_fp = manifest.get("entry_screen")

    # Prepare pill screenshots
    pill_dir = os.path.join(images_dir, "pills")
    os.makedirs(pill_dir, exist_ok=True)

    screen_images = {}
    for fp, info in screens.items():
        # Prefer full_view, fall back to viewport
        img_name = info.get("full_view") or info["screenshot"]
        img_path = os.path.join(images_dir, img_name)
        if not os.path.exists(img_path):
            continue

        if make_pill and HAS_PIL:
            img = Image.open(img_path)
            pill = make_pill(img, img.size[0], target_width=250)
            pill_path = os.path.join(pill_dir, f"{fp}.png")
            pill.save(pill_path)
            screen_images[fp] = os.path.abspath(pill_path)
        else:
            screen_images[fp] = os.path.abspath(img_path)

    # Build DOT
    lines = []
    lines.append("digraph AppFlow {")
    lines.append("    rankdir=TB;")
    lines.append("    splines=ortho;")
    lines.append("    nodesep=0.8;")
    lines.append("    ranksep=1.0;")
    lines.append('    bgcolor="white";')
    lines.append("    pad=0.4;")
    lines.append("    dpi=150;")
    lines.append("")

    # Legend
    lines.append("    legend [shape=none margin=0 label=<")
    lines.append('    <TABLE BORDER="0" CELLBORDER="0" CELLSPACING="4" CELLPADDING="2">')
    lines.append('    <TR><TD COLSPAN="2" ALIGN="LEFT"><B><FONT POINT-SIZE="12">Legend</FONT></B></TD></TR>')
    lines.append('    <TR><TD ALIGN="LEFT"><FONT POINT-SIZE="10">Navigation</FONT></TD>'
                 '<TD WIDTH="40" FIXEDSIZE="TRUE"><TABLE BORDER="0" CELLBORDER="0" CELLSPACING="0">'
                 '<TR><TD HEIGHT="2" WIDTH="40" BGCOLOR="#2196F3" FIXEDSIZE="TRUE"></TD></TR></TABLE></TD></TR>')
    lines.append('    <TR><TD ALIGN="LEFT"><FONT POINT-SIZE="10">Back</FONT></TD>'
                 '<TD WIDTH="40" FIXEDSIZE="TRUE"><TABLE BORDER="0" CELLBORDER="0" CELLSPACING="0">'
                 '<TR><TD HEIGHT="2" WIDTH="40" BGCOLOR="#F44336" FIXEDSIZE="TRUE"></TD></TR></TABLE></TD></TR>')
    lines.append("    </TABLE>>];")
    lines.append("")

    # Entry point
    if entry_fp:
        lines.append(f'    app_entry [label="App Launcher" shape=ellipse style=filled '
                     f'fillcolor="#E8F5E9" color="#4CAF50" fontsize=11 fontcolor="#1B5E20"];')
        lines.append(f'    app_entry -> s_{entry_fp} [color="#4CAF50" penwidth=2.5 '
                     f'label="Launch" fontsize=9 fontcolor="#2E7D32"];')
        lines.append("")

    # Screen nodes
    for fp, info in screens.items():
        label = info["label"].replace('"', '\\"').replace("\n", "\\n")
        node_id = f"s_{fp}"

        if fp in screen_images:
            img_path = screen_images[fp]
            if HAS_PIL:
                img = Image.open(img_path)
                w_in = img.size[0] / 150.0
                h_in = img.size[1] / 150.0
            else:
                w_in, h_in = 1.67, 1.67

            lines.append(f'    {node_id} [')
            lines.append(f'        label="{label}"')
            lines.append(f'        shape=none')
            lines.append(f'        image="{img_path}"')
            lines.append(f'        imagescale=true')
            lines.append(f'        fixedsize=true')
            lines.append(f'        width={w_in:.2f}')
            lines.append(f'        height={h_in + 0.25:.2f}')
            lines.append(f'        labelloc=b')
            lines.append(f'        fontsize=10')
            lines.append(f'        fontcolor="#37474F"')
            lines.append(f'    ];')
        else:
            lines.append(f'    {node_id} [label="{label}" shape=box '
                         f'style="rounded,filled" fillcolor="#E3F2FD" '
                         f'color="#2196F3" fontsize=11];')

    lines.append("")

    # Transition edges
    seen_edges = set()
    for t in transitions:
        edge_key = f"{t['from']}->{t['to']}"
        if edge_key in seen_edges:
            continue
        seen_edges.add(edge_key)

        label = t["label"].replace('"', '\\"').replace("\n", "\\n")
        from_id = f"s_{t['from']}"
        to_id = f"s_{t['to']}"
        lines.append(f'    {from_id} -> {to_id} [label="{label}" '
                     f'color="#2196F3" fontcolor="#1565C0" '
                     f'style=solid penwidth=2.0 fontsize=9];')

    # Back edges (reverse of forward transitions, if we observed the return)
    for t in transitions:
        reverse_key = f"{t['to']}->{t['from']}"
        forward_key = f"{t['from']}->{t['to']}"
        if reverse_key not in seen_edges and forward_key in seen_edges:
            from_id = f"s_{t['to']}"
            to_id = f"s_{t['from']}"
            lines.append(f'    {from_id} -> {to_id} [label="Back" '
                         f'color="#F44336" fontcolor="#C62828" '
                         f'style=dashed penwidth=1.5 fontsize=9];')
            seen_edges.add(reverse_key)

    lines.append("}")
    return "\n".join(lines)


def render_diagram(dot_source: str, output_prefix: str, work_dir: str) -> bool:
    dot_path = os.path.join(work_dir, "flow.dot")
    with open(dot_path, "w") as f:
        f.write(dot_source)

    for fmt in ["pdf", "svg"]:
        path = f"{output_prefix}.{fmt}"
        result = subprocess.run(
            ["dot", f"-T{fmt}", dot_path, "-o", path],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            print(f"ERROR: dot {fmt} failed: {result.stderr}", file=sys.stderr)
            return False
        print(f"  {fmt.upper()}: {path}", file=sys.stderr)

    dot_out = f"{output_prefix}.dot"
    with open(dot_out, "w") as f:
        f.write(dot_source)
    print(f"  DOT: {dot_out}", file=sys.stderr)
    return True


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Autonomous UI explorer for Wear OS apps")
    parser.add_argument("--package", required=True, help="App package name")
    parser.add_argument("-s", "--serial", default="", help="adb serial (default: first device)")
    parser.add_argument("--output", default="output", help="Output directory prefix")
    parser.add_argument("--max-depth", type=int, default=8, help="Max exploration depth")
    parser.add_argument("--activity", type=str, default="",
                        help="Specific activity to launch (e.g., .exercise.MainActivity)")
    parser.add_argument("--grant-permissions", action="store_true",
                        help="Grant common permissions before exploring")
    parser.add_argument("--diagram", action="store_true", default=True,
                        help="Generate flow diagram after exploration")
    parser.add_argument("--no-diagram", action="store_true",
                        help="Skip diagram generation")
    args = parser.parse_args()

    # Find device
    serial = args.serial
    if not serial:
        result = subprocess.run([ADB, "devices"], capture_output=True, text=True)
        for line in result.stdout.strip().split("\n")[1:]:
            if "\tdevice" in line:
                serial = line.split("\t")[0]
                break
    if not serial:
        print("ERROR: No device found", file=sys.stderr)
        sys.exit(1)

    screen_size = get_screen_size(serial)
    # Output folder: base/package_name/ or base/package_name/activity/ if specified
    if args.activity:
        # Use the short activity name as subfolder
        activity_short = args.activity.split(".")[-1].replace("Activity", "")
        output_dir = os.path.join(args.output, args.package, activity_short)
    else:
        output_dir = os.path.join(args.output, args.package)
    print(f"Device: {serial} ({screen_size}px)", file=sys.stderr)
    print(f"Package: {args.package}", file=sys.stderr)
    print(f"Output: {output_dir}/", file=sys.stderr)

    if args.grant_permissions:
        print("Granting all permissions...", file=sys.stderr)
        grant_all_permissions(serial, args.package)

    explorer = UIExplorer(serial, args.package, output_dir, screen_size, args.max_depth)
    if args.activity:
        explorer._launch_activity = args.activity
    explorer.run()
    manifest_path = explorer.save_manifest()

    if args.diagram and not args.no_diagram:
        print("\nGenerating flow diagram...", file=sys.stderr)
        dot_source = generate_dot_from_manifest(manifest_path, output_dir)
        render_diagram(dot_source, os.path.join(output_dir, "ui-flow"), output_dir)

    # Generate PRD and specifications from exploration data
    print("\nGenerating specifications...", file=sys.stderr)
    generate_specifications(manifest_path, output_dir)

    print(f"\nDone! Files in {output_dir}/:", file=sys.stderr)
    print(f"  manifest.json       — Screen graph data", file=sys.stderr)
    print(f"  ui-flow.pdf         — Flow diagram", file=sys.stderr)
    print(f"  ui-flow.svg         — Figma import", file=sys.stderr)
    print(f"  PRD.md              — Product requirements", file=sys.stderr)
    print(f"  UI-SPEC.md          — UI specification", file=sys.stderr)
    print(f"  ENGINEERING-SPEC.md — Engineering specification", file=sys.stderr)
    print(f"  screen_*.png        — Screenshots", file=sys.stderr)


def generate_specifications(manifest_path: str, output_dir: str) -> None:
    """Generate PRD, UI spec, and engineering spec from exploration data."""
    with open(manifest_path) as f:
        manifest = json.load(f)

    screens = manifest.get("screens", {})
    transitions = manifest.get("transitions", [])
    pkg_info = manifest.get("package_info", {})
    logcat_obs = manifest.get("logcat_observations", [])
    package = manifest.get("package", "unknown")

    # Derive app name from package and activity
    app_name = package.split(".")[-1].replace("Mobile", "").title()
    # Check if there's a meaningful non-numeric screen label
    for fp, s in screens.items():
        if manifest.get("entry_screen") == fp:
            label = s.get("label", "")
            # Only use as app name if it's not just a number/time
            if label and not re.match(r'^[\d:.,\s]+$', label) and label != "Unknown":
                app_name = label
            break
    # If output dir has an activity subfolder, use that as context
    activity_name = os.path.basename(output_dir)
    if activity_name and activity_name != package:
        app_name = f"{app_name} — {activity_name}"

    # --- PRD ---
    prd_path = os.path.join(output_dir, "PRD.md")
    with open(prd_path, "w") as f:
        f.write(f"# {app_name} — Product Requirements Document\n\n")
        f.write(f"*Auto-generated from autonomous UI exploration of `{package}`.*\n\n")

        # Generate summary from screen data
        all_roles = set()
        all_types = set()
        has_live = False
        for s in screens.values():
            all_types.add(s.get("screen_type", "unknown"))
            for r in s.get("element_roles", []):
                all_roles.add(r["role"])
            if s.get("is_live"):
                has_live = True

        # Build a description from what we observed
        screen_labels = [s["label"].replace("\n", " ") for s in screens.values()
                        if s["label"] != "Unknown"]
        all_texts = []
        for s in screens.values():
            all_texts.extend(s.get("texts", []))

        f.write(f"## 1. Product Overview\n\n")
        f.write(f"- **Package:** `{package}`\n")
        f.write(f"- **Version:** {pkg_info.get('version_name', 'unknown')} "
                f"(code {pkg_info.get('version_code', '?')})\n")
        f.write(f"- **Standalone:** {'Yes (no phone companion)' if pkg_info.get('standalone') else 'Unknown'}\n")
        f.write(f"- **SDK:** min={pkg_info.get('min_sdk', '?')} target={pkg_info.get('target_sdk', '?')}\n\n")

        f.write(f"### Summary\n\n")
        f.write(f"This application presents {len(screens)} distinct screen(s) ")
        f.write(f"with the following content areas: {', '.join(screen_labels[:6])}. ")
        if has_live:
            f.write(f"The app includes live/dynamic content (timers, counters, or real-time data). ")
        if "active_session" in all_types:
            f.write(f"It features an active session mode with live controls. ")
        if "list_menu" in all_types:
            f.write(f"It includes list/menu navigation. ")
        if pkg_info.get("has_tile"):
            f.write(f"It provides a Tile for the watch carousel. ")
        if pkg_info.get("has_complication"):
            f.write(f"It provides watch face Complications. ")
        f.write("\n\n")

        # Launch states
        launch_states = manifest.get("launch_states", [])
        if launch_states:
            f.write(f"### Launch Behavior\n\n")
            for state_name, fp, label in launch_states:
                f.write(f"- **{state_name.replace('_', ' ').title()}:** Opens to \"{label}\"\n")
            if len(launch_states) > 1:
                f.write(f"\nThe app opens to different screens depending on its state ")
                f.write(f"(e.g., whether an activity is in progress).\n")
            f.write("\n")

        f.write(f"## 2. Discovered Screens ({len(screens)})\n\n")
        f.write("| # | Screen | Type | Elements | Live Data |\n")
        f.write("|---|--------|------|----------|-----------|\n")
        for i, (fp, s) in enumerate(screens.items(), 1):
            stype = s.get("screen_type", "unknown")
            roles = s.get("element_roles", [])
            role_summary = ", ".join(set(r["role"] for r in roles)) if roles else "—"
            live = "Yes" if s.get("is_live") else "No"
            label = s["label"].replace("\n", " ").replace("|", "/")
            f.write(f"| {i} | {label} | {stype} | {role_summary} | {live} |\n")

        f.write(f"\n## 3. Screen Details\n\n")
        for fp, s in screens.items():
            label = s["label"].replace("\n", " ")
            f.write(f"### {label}\n\n")
            f.write(f"- **Type:** {s.get('screen_type', 'unknown')}\n")
            f.write(f"- **Clickable elements:** {s.get('clickable_count', 0)}\n")
            if s.get("is_live"):
                f.write(f"- **Live data:** {', '.join(s.get('live_elements', []))}\n")
            if s.get("element_roles"):
                f.write(f"- **Elements:**\n")
                for role in s["element_roles"]:
                    f.write(f"  - `{role['text']}` — {role['role']}\n")
            f.write(f"- **Visible text:** {', '.join(s['texts'][:5])}\n")
            # Show transitions from this screen
            outgoing = [t for t in transitions if t["from"] == fp]
            if outgoing:
                f.write(f"- **Navigation:**\n")
                for t in outgoing:
                    to_label = screens.get(t["to"], {}).get("label", "?").replace("\n", " ")
                    f.write(f"  - `{t['label']}` → {to_label}")
                    if t.get("side_effects"):
                        f.write(f" (side effects: {', '.join(t['side_effects'][:2])})")
                    f.write("\n")
            f.write("\n")

        f.write(f"## 4. Navigation Flows ({len(transitions)} transitions)\n\n")
        f.write("| From | Action | To | Side Effects |\n")
        f.write("|------|--------|----|--------------|\n")
        seen = set()
        for t in transitions:
            key = f"{t['from']}-{t['to']}-{t['label']}"
            if key in seen:
                continue
            seen.add(key)
            from_label = screens.get(t["from"], {}).get("label", "?").replace("\n", " ")
            to_label = screens.get(t["to"], {}).get("label", "?").replace("\n", " ")
            effects = ", ".join(t.get("side_effects", [])[:2]) or "—"
            f.write(f"| {from_label} | {t['label']} | {to_label} | {effects} |\n")

        f.write(f"\n## 5. Permissions\n\n")
        for perm in pkg_info.get("permissions_requested", []):
            granted = pkg_info.get("permissions_runtime", {}).get(perm)
            status = "granted" if granted else ("denied" if granted is False else "install-time")
            f.write(f"- `{perm}` — {status}\n")

        f.write(f"\n## 6. Services & Capabilities\n\n")
        for svc in pkg_info.get("services", []):
            f.write(f"- {svc}\n")
        if pkg_info.get("complication_types"):
            f.write(f"- Complication types: {pkg_info['complication_types']}\n")
        if pkg_info.get("complication_update_period_seconds"):
            f.write(f"- Complication update period: {pkg_info['complication_update_period_seconds']}s\n")

        if logcat_obs:
            f.write(f"\n## 7. Behavioral Observations (from logcat)\n\n")
            cats = {}
            for obs in logcat_obs:
                cat = obs.get("category", "other")
                if cat not in cats:
                    cats[cat] = []
                cats[cat].append(obs["description"])
            for cat, descs in cats.items():
                f.write(f"### {cat.title()}\n\n")
                for d in descs:
                    f.write(f"- {d}\n")
                f.write("\n")

    print(f"  PRD: {prd_path}", file=sys.stderr)

    # --- UI Spec ---
    ui_path = os.path.join(output_dir, "UI-SPEC.md")
    with open(ui_path, "w") as f:
        f.write(f"# {app_name} — UI Technical Specification\n\n")
        f.write(f"*Auto-generated from autonomous UI exploration of `{package}`.*\n\n")

        f.write(f"## Display\n\n")
        f.write(f"- **Platform:** Wear OS\n")
        f.write(f"- **Display shape:** Circular\n\n")

        f.write(f"## Screen Inventory ({len(screens)} screens)\n\n")
        for fp, s in screens.items():
            label = s["label"].replace("\n", " ")
            f.write(f"### {label}\n\n")
            f.write(f"- **Type:** {s.get('screen_type', 'unknown')}\n")
            scrollable = "Yes" if s.get("full_view") else "No"
            f.write(f"- **Scrollable:** {scrollable}\n")
            if s.get("is_live"):
                f.write(f"- **Live content:** Yes ({', '.join(s.get('live_elements', []))})\n")
            f.write(f"- **Content:**\n")
            for text in s["texts"]:
                text_clean = text.replace("\n", " ")
                f.write(f"  - \"{text_clean}\"\n")
            if s.get("element_roles"):
                f.write(f"- **Interactive elements:**\n")
                for role in s["element_roles"]:
                    if role["role"] in ("action", "navigation", "exit", "dismiss", "toggle"):
                        f.write(f"  - [{role['role']}] \"{role['text']}\"\n")
            f.write("\n")

    print(f"  UI-SPEC: {ui_path}", file=sys.stderr)

    # --- Engineering Spec ---
    eng_path = os.path.join(output_dir, "ENGINEERING-SPEC.md")
    with open(eng_path, "w") as f:
        f.write(f"# {app_name} — Engineering Specification\n\n")
        f.write(f"*Auto-generated from autonomous UI exploration of `{package}`.*\n\n")

        f.write(f"## Package Info\n\n")
        f.write(f"- **Package:** `{package}`\n")
        f.write(f"- **Version:** {pkg_info.get('version_name', '?')} (code {pkg_info.get('version_code', '?')})\n")
        f.write(f"- **SDK range:** {pkg_info.get('min_sdk', '?')} – {pkg_info.get('target_sdk', '?')}\n")
        f.write(f"- **Standalone:** {pkg_info.get('standalone')}\n\n")

        f.write(f"## Declared Services\n\n")
        for svc in pkg_info.get("services", []):
            f.write(f"- {svc}\n")
        f.write("\n")

        if pkg_info.get("complication_types"):
            f.write(f"## Complication\n\n")
            f.write(f"- **Supported types:** {pkg_info['complication_types']}\n")
            if pkg_info.get("complication_update_period_seconds"):
                f.write(f"- **Update period:** {pkg_info['complication_update_period_seconds']}s\n")
            f.write("\n")

        f.write(f"## Permissions\n\n")
        f.write("| Permission | Type | Granted |\n")
        f.write("|------------|------|---------|\n")
        runtime_perms = {"ACCESS_FINE_LOCATION", "ACCESS_COARSE_LOCATION",
                        "ACCESS_BACKGROUND_LOCATION", "BODY_SENSORS",
                        "CAMERA", "RECORD_AUDIO", "ACTIVITY_RECOGNITION"}
        for perm in pkg_info.get("permissions_requested", []):
            short = perm.replace("android.permission.", "")
            ptype = "Runtime" if short in runtime_perms else "Install-time"
            granted = pkg_info.get("permissions_runtime", {}).get(perm)
            gstr = "Yes" if granted else ("No" if granted is False else "—")
            f.write(f"| {short} | {ptype} | {gstr} |\n")
        f.write("\n")

        if pkg_info.get("uses_libraries"):
            f.write(f"## Libraries\n\n")
            for lib in pkg_info["uses_libraries"]:
                f.write(f"- `{lib}`\n")
            f.write("\n")

        if logcat_obs:
            f.write(f"## Behavioral Observations (logcat)\n\n")
            for obs in logcat_obs:
                f.write(f"- [{obs.get('category', 'other')}] {obs['description']}\n")
            f.write("\n")

        f.write(f"## Screen State Analysis\n\n")
        f.write("| Screen | Type | Live | Elements |\n")
        f.write("|--------|------|------|----------|\n")
        for fp, s in screens.items():
            label = s["label"].replace("\n", " ")
            stype = s.get("screen_type", "?")
            live = "Yes" if s.get("is_live") else "—"
            roles = s.get("element_roles", [])
            role_list = ", ".join(set(r["role"] for r in roles)) if roles else "—"
            f.write(f"| {label} | {stype} | {live} | {role_list} |\n")
        f.write("\n")

    print(f"  ENGINEERING-SPEC: {eng_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
