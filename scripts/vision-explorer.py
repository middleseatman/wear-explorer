#!/usr/bin/env python3
"""
Vision-driven UI explorer for Wear OS apps.

Uses a local Gemma 4 vision model (via Ollama) to understand screenshots
and decide what to do next. No cloud API needed.

Usage:
    ollama pull gemma4:26b
    python3 scripts/vision-explorer.py --package com.google.android.deskclock
    python3 scripts/vision-explorer.py --package com.google.android.deskclock --activity .TimerGatewayActivity
    python3 scripts/vision-explorer.py --package com.fitbit.FitbitMobile --activity .exercise.MainActivity -s 48091JEAYL046L

Requires: ollama running locally, Pillow
"""

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time

from typing import Dict, List, Optional

ADB = os.path.expanduser("~/Library/Android/sdk/platform-tools/adb")
MODEL = "gemma4:26b"
OLLAMA_URL = "http://localhost:11434/api/chat"


# ---------------------------------------------------------------------------
# ADB helpers
# ---------------------------------------------------------------------------

def adb(serial, *args):
    result = subprocess.run(
        [ADB, "-s", serial] + list(args),
        capture_output=True, text=True, timeout=30,
    )
    return result.stdout

def screencap_file(serial, path):
    data = subprocess.run(
        [ADB, "-s", serial, "exec-out", "screencap", "-p"],
        capture_output=True, timeout=10,
    ).stdout
    with open(path, "wb") as f:
        f.write(data)

def dump_ui(serial):
    adb(serial, "shell", "uiautomator", "dump", "/sdcard/ui.xml")
    return adb(serial, "shell", "cat", "/sdcard/ui.xml")

def tap(serial, x, y):
    adb(serial, "shell", "input", "tap", str(x), str(y))

def swipe(serial, x1, y1, x2, y2, duration=300):
    adb(serial, "shell", "input", "swipe",
        str(x1), str(y1), str(x2), str(y2), str(duration))

def press_back(serial):
    adb(serial, "shell", "input", "keyevent", "KEYCODE_BACK")

def get_screen_size(serial):
    out = adb(serial, "shell", "wm", "size")
    for line in out.strip().split("\n"):
        if "size" in line.lower():
            return int(line.split(":")[-1].strip().split("x")[0])
    return 384

def get_current_package(serial):
    out = adb(serial, "shell", "dumpsys", "window", "displays")
    for line in out.split("\n"):
        if "mCurrentFocus" in line:
            if "null" in line:
                return ""
            match = re.search(r'(\S+)/\S+', line)
            if match:
                pkg = match.group(1)
                if pkg != "null" and "." in pkg:
                    return pkg
    return ""


# ---------------------------------------------------------------------------
# Ollama vision API
# ---------------------------------------------------------------------------

def ask_vision(image_path, prompt, model=MODEL):
    """Send an image + prompt to the local Ollama model."""
    import urllib.request

    with open(image_path, "rb") as f:
        image_b64 = base64.b64encode(f.read()).decode()

    payload = json.dumps({
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": prompt,
                "images": [image_b64],
            }
        ],
        "stream": False,
        "options": {
            "temperature": 0.1,
            "num_predict": 1024,
        },
    }).encode()

    req = urllib.request.Request(
        OLLAMA_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
    )

    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            result = json.loads(resp.read())
            return result["message"]["content"]
    except Exception as e:
        return json.dumps({"error": str(e), "action": {"type": "done"}})


def parse_json_response(text):
    """Extract JSON from model response, handling markdown blocks."""
    # Try direct parse
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Try extracting from markdown code block
    match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            pass
    # Try finding JSON object
    brace_start = text.find('{')
    brace_end = text.rfind('}')
    if brace_start >= 0 and brace_end > brace_start:
        try:
            return json.loads(text[brace_start:brace_end + 1])
        except json.JSONDecodeError:
            pass
    return None


# ---------------------------------------------------------------------------
# Explorer
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You are exploring a Wear OS smartwatch app to document all its screens.
The display is circular. You will see a screenshot of the current screen.

Respond with JSON ONLY (no other text):
{
  "screen_description": "what this screen shows the user",
  "screen_type": "welcome|menu|detail|active_session|settings|dialog|permission|loading|other",
  "is_live": false,
  "elements": [
    {"text": "visible text or icon description", "role": "action|navigation|exit|display", "x": 192, "y": 300}
  ],
  "action": {
    "type": "tap|swipe_left|swipe_right|scroll_down|back|done",
    "x": 192, "y": 300,
    "target": "what to tap or direction to go",
    "reason": "why this helps explore"
  }
}

Rules:
- Explore systematically: tap each button, check each direction
- Don't tap the same thing twice
- If a timer/workout started, find and tap the stop/end button to exit
- If you're on a screen you've seen before, try a different action
- When you've seen all screens, set action type to "done"
"""


class VisionExplorer:
    def __init__(self, serial, package, output_dir, screen_size,
                 activity=None, max_steps=30):
        self.serial = serial
        self.package = package
        self.output_dir = output_dir
        self.screen_size = screen_size
        self.activity = activity
        self.max_steps = max_steps
        self.screens = []
        self.actions_taken = []
        self.step = 0

        os.makedirs(output_dir, exist_ok=True)

    def log(self, msg):
        print(f"  [{self.step:2d}] {msg}", file=sys.stderr)

    def launch(self):
        adb(self.serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
        time.sleep(0.5)
        adb(self.serial, "shell", "am", "force-stop", self.package)
        time.sleep(0.5)
        if self.activity:
            activity = self.activity
            if "/" not in activity:
                activity = f"{self.package}/{activity}"
            adb(self.serial, "shell", "am", "start", "-n", activity)
        else:
            adb(self.serial, "shell", "monkey", "-p", self.package,
                "-c", "android.intent.category.LAUNCHER", "1")
        time.sleep(3)

    def is_in_app(self):
        pkg = get_current_package(self.serial)
        return pkg in {self.package, "com.google.android.permissioncontroller", ""}

    def capture(self):
        adb(self.serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
        path = os.path.join(self.output_dir, f"step_{self.step:03d}.png")
        screencap_file(self.serial, path)
        return path

    def build_prompt(self):
        history = ""
        if self.actions_taken:
            recent = self.actions_taken[-8:]
            lines = []
            for i, (desc, action) in enumerate(recent):
                lines.append(f"  {desc} -> {action}")
            history = "Recent history:\n" + "\n".join(lines) + "\n\n"

        return (
            f"{SYSTEM_PROMPT}\n\n"
            f"App package: {self.package}\n"
            f"Screen size: {self.screen_size}x{self.screen_size}\n"
            f"Step: {self.step} of {self.max_steps}\n"
            f"Screens seen: {len(self.screens)}\n"
            f"{history}"
            f"What is on this screen and what should I do next?"
        )

    def execute(self, analysis):
        action = analysis.get("action", {})
        atype = action.get("type", "done")
        x = action.get("x", self.screen_size // 2)
        y = action.get("y", self.screen_size // 2)
        target = action.get("target", "")

        self.log(f"  -> {atype}: {target} at ({x},{y})")

        if atype == "tap":
            tap(self.serial, x, y)
        elif atype == "swipe_left":
            cx = self.screen_size // 2
            swipe(self.serial, int(cx * 1.6), cx, int(cx * 0.4), cx)
        elif atype == "swipe_right":
            cx = self.screen_size // 2
            swipe(self.serial, int(cx * 0.4), cx, int(cx * 1.6), cx)
        elif atype == "scroll_down":
            cx = self.screen_size // 2
            swipe(self.serial, cx, int(cx * 1.4), cx, int(cx * 0.6))
        elif atype == "back":
            press_back(self.serial)
        elif atype == "done":
            return False

        time.sleep(1.5)
        return True

    def run(self):
        self.log(f"Vision explorer: {self.package}")
        self.log(f"Model: {MODEL}")
        adb(self.serial, "shell", "settings", "put", "global", "reduce_motion", "1")

        try:
            self.launch()

            while self.step < self.max_steps:
                self.step += 1

                if not self.is_in_app():
                    self.log("Outside app, recovering...")
                    press_back(self.serial)
                    time.sleep(1)
                    if not self.is_in_app():
                        self.launch()
                    continue

                # Capture screenshot
                img_path = self.capture()

                # Ask the model
                prompt = self.build_prompt()
                self.log("Thinking...")
                t0 = time.time()
                response = ask_vision(img_path, prompt)
                elapsed = time.time() - t0
                self.log(f"Response in {elapsed:.1f}s")

                # Parse
                analysis = parse_json_response(response)
                if not analysis:
                    self.log(f"Could not parse response: {response[:200]}")
                    # Try back as recovery
                    press_back(self.serial)
                    time.sleep(1)
                    continue

                desc = analysis.get("screen_description", "?")[:60]
                stype = analysis.get("screen_type", "?")
                reason = analysis.get("action", {}).get("reason", "")[:60]
                self.log(f"Screen: {desc}")
                self.log(f"Type: {stype} | Reason: {reason}")

                self.screens.append(analysis)

                # Record for history
                action = analysis.get("action", {})
                self.actions_taken.append((
                    desc,
                    f"{action.get('type', '?')} {action.get('target', '')}"[:40],
                ))

                # Execute
                if not self.execute(analysis):
                    self.log("Model says exploration complete")
                    break

        finally:
            adb(self.serial, "shell", "settings", "put", "global", "reduce_motion", "0")

        self.log(f"Done: {len(self.screens)} steps")
        self.save_results()

    def save_results(self):
        # Manifest
        manifest_path = os.path.join(self.output_dir, "manifest.json")
        with open(manifest_path, "w") as f:
            json.dump({
                "package": self.package,
                "model": MODEL,
                "steps": self.step,
                "screens": self.screens,
            }, f, indent=2)

        # PRD from model descriptions
        prd_path = os.path.join(self.output_dir, "PRD.md")
        with open(prd_path, "w") as f:
            f.write(f"# {self.package} — Product Requirements\n\n")
            f.write(f"*Generated by vision-driven exploration using {MODEL}*\n\n")

            # Deduplicate screens by description
            seen = {}
            for s in self.screens:
                desc = s.get("screen_description", "")
                key = desc[:40]
                if key and key not in seen:
                    seen[key] = s

            f.write(f"## Summary\n\n")
            f.write(f"Explored {self.step} steps, discovered {len(seen)} unique screens.\n\n")

            f.write(f"## Screens\n\n")
            for i, (key, s) in enumerate(seen.items(), 1):
                f.write(f"### {i}. {s.get('screen_description', '?')}\n\n")
                f.write(f"- **Type:** {s.get('screen_type', '?')}\n")
                f.write(f"- **Live data:** {'Yes' if s.get('is_live') else 'No'}\n")
                elements = s.get("elements", [])
                if elements:
                    f.write(f"- **Elements:**\n")
                    for e in elements:
                        f.write(f"  - [{e.get('role','?')}] {e.get('text','?')}\n")
                notes = s.get("notes", "")
                if notes:
                    f.write(f"- **Notes:** {notes}\n")
                f.write("\n")

            f.write(f"## Exploration Path\n\n")
            for i, (desc, action) in enumerate(self.actions_taken, 1):
                f.write(f"{i}. **{desc}** → {action}\n")

        self.log(f"Saved: {self.output_dir}/")
        self.log(f"  manifest.json — raw exploration data")
        self.log(f"  PRD.md — product requirements")
        self.log(f"  step_*.png — screenshots")


def main():
    parser = argparse.ArgumentParser(
        description="Vision-driven UI explorer (local Gemma 4 via Ollama)")
    parser.add_argument("--package", required=True)
    parser.add_argument("-s", "--serial", default="")
    parser.add_argument("--activity", default="")
    parser.add_argument("--output", default="output")
    parser.add_argument("--max-steps", type=int, default=30)
    parser.add_argument("--model", default=MODEL, help=f"Ollama model (default: {MODEL})")
    args = parser.parse_args()

    global MODEL
    MODEL = args.model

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

    # Verify ollama is running
    try:
        import urllib.request
        urllib.request.urlopen("http://localhost:11434/api/tags", timeout=3)
    except Exception:
        print("ERROR: Ollama not running. Start with: brew services start ollama", file=sys.stderr)
        sys.exit(1)

    screen_size = get_screen_size(serial)
    output_dir = os.path.join(args.output, args.package)
    if args.activity:
        activity_short = args.activity.split(".")[-1].replace("Activity", "")
        output_dir = os.path.join(output_dir, activity_short)

    print(f"Device: {serial} ({screen_size}px)", file=sys.stderr)
    print(f"Package: {args.package}", file=sys.stderr)
    print(f"Model: {MODEL} (local via Ollama)", file=sys.stderr)
    print(f"Output: {output_dir}/", file=sys.stderr)

    explorer = VisionExplorer(
        serial, args.package, output_dir, screen_size,
        activity=args.activity, max_steps=args.max_steps,
    )
    explorer.run()


if __name__ == "__main__":
    main()
