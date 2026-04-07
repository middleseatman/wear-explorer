#!/usr/bin/env python3
"""
Generates a UI flow diagram from test suite screenshots.

Produces a directed graph showing all app screens with navigation arrows,
entry points, and back navigation. Outputs PDF and SVG via Graphviz.

Usage:
    python3 scripts/generate-ui-flow.py                           # auto-find latest screenshots
    python3 scripts/generate-ui-flow.py --screenshots test-results/ui-test-20260403_113313/API36-small_en
    python3 scripts/generate-ui-flow.py --output docs/ui-flow     # custom output prefix
"""

import argparse
import glob
import os
import subprocess
import sys

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

try:
    import importlib.util
    _spec = importlib.util.spec_from_file_location(
        "pill_screenshot",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "pill-screenshot.py"),
    )
    _pill_mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_pill_mod)
    make_pill = _pill_mod.make_pill
    HAS_PILL = True
except Exception:
    HAS_PILL = False


# ---------------------------------------------------------------------------
# Screen & Navigation Definitions
# ---------------------------------------------------------------------------

# Each screen: (id, label, screenshot_filename, group)
SCREENS = [
    # Entry points (no screenshot — represented as labels)
    ("app_launcher", "App Launcher", None, "entry"),
    ("tile_surface", "Tile", None, "entry"),
    ("complication_surface", "Complication", None, "entry"),

    # Onboarding flow
    ("welcome", "Welcome", "onboarding_0_welcome.png", "onboarding"),
    ("location_perm", "Location\nPermission", "onboarding_1_location.png", "onboarding"),
    ("calibrating", "Calibrating", "onboarding_2_calibrating.png", "onboarding"),
    ("complication_edu", "Complication\nEducation", "onboarding_3_complication.png", "onboarding"),
    ("tile_edu", "Tile\nEducation", "onboarding_4_tile.png", "onboarding"),
    ("bg_explain", "Background\nLocation", "onboarding_5_background_explain.png", "onboarding"),
    ("bg_settings", "Background\nSettings", "onboarding_6_background_settings.png", "onboarding"),

    # Main app
    ("main", "Main Screen", "main_top.png", "app"),
    ("calibration", "Calibration", "calibration.png", "app"),

    # Tile states
    ("tile_setup", "Setup Tile", None, "tile"),
    ("tile_perm", "Permission Tile", None, "tile"),
    ("tile_altitude", "Altitude Tile", None, "tile"),
]

# Only screens that actually scroll get full-view overrides.
# Welcome, location, calibrating fit in one viewport — no override needed.
FULL_VIEW_OVERRIDES = {
    "main": "main_full_view.png",
    "calibration": "calibration_full_view.png",
    "complication_edu": "complication_edu_full.png",
    "tile_edu": "tile_edu_full.png",
    "bg_explain": "bg_explain_full.png",
}

# Navigation edges: (from, to, label, style)
EDGES = [
    # Entry points
    ("app_launcher", "welcome", "First launch", "entry"),
    ("app_launcher", "main", "Returning user", "entry"),
    ("tile_surface", "main", "Tap tile", "entry"),
    ("complication_surface", "main", "Tap complication", "entry"),

    # Onboarding forward flow
    ("welcome", "location_perm", "Get Started", "forward"),
    ("location_perm", "calibrating", "Permission granted", "auto"),
    ("calibrating", "complication_edu", "GPS fix / Skip", "forward"),
    ("complication_edu", "tile_edu", "Next", "forward"),
    ("tile_edu", "bg_explain", "Next", "forward"),
    ("bg_explain", "bg_settings", "Allow", "forward"),
    ("bg_explain", "main", "Skip", "conditional"),
    ("bg_settings", "main", "Permission granted", "auto"),

    # Main app navigation
    ("main", "calibration", "Calibrate", "forward"),

    # Back navigation
    ("calibration", "main", "Back", "back"),

    # Tile conditional states
    ("tile_surface", "tile_setup", "Onboarding\\nincomplete", "conditional"),
    ("tile_surface", "tile_perm", "No background\\nlocation", "conditional"),
    ("tile_surface", "tile_altitude", "Fully setup", "conditional"),
    ("tile_setup", "main", "Tap", "forward"),
    ("tile_perm", "main", "Tap", "forward"),
    ("tile_altitude", "main", "Tap", "forward"),
]

EDGE_STYLES = {
    "forward":     {"color": "#2196F3", "fontcolor": "#1565C0", "style": "solid",  "penwidth": "2.0"},
    "back":        {"color": "#F44336", "fontcolor": "#C62828", "style": "dashed", "penwidth": "1.5"},
    "entry":       {"color": "#4CAF50", "fontcolor": "#2E7D32", "style": "bold",   "penwidth": "2.5"},
    "conditional": {"color": "#FF9800", "fontcolor": "#E65100", "style": "dashed", "penwidth": "1.5"},
    "auto":        {"color": "#9E9E9E", "fontcolor": "#616161", "style": "solid",  "penwidth": "1.0"},
}

LEGEND_ENTRIES = [
    ("Forward",     "#2196F3", "solid"),
    ("Back",        "#F44336", "dashed"),
    ("Entry point", "#4CAF50", "solid"),
    ("Conditional", "#FF9800", "dashed"),
    ("Auto-advance","#9E9E9E", "solid"),
]


def find_latest_screenshots(base_dir="test-results"):
    pattern = os.path.join(base_dir, "ui-test-*", "*_en")
    dirs = sorted(glob.glob(pattern))
    if not dirs:
        pattern = os.path.join(base_dir, "ui-test-*", "API*")
        dirs = sorted(glob.glob(pattern))
    return dirs[-1] if dirs else ""


def prepare_screenshots(screenshot_dir, images_dir, use_full_view):
    """Resize screenshots into a stable directory next to the output.

    Returns dict mapping screen_id -> absolute path.
    """
    os.makedirs(images_dir, exist_ok=True)
    available = {}

    for screen_id, label, filename, group in SCREENS:
        if filename is None:
            continue

        actual_filename = filename
        if use_full_view and screen_id in FULL_VIEW_OVERRIDES:
            candidate = os.path.join(screenshot_dir, FULL_VIEW_OVERRIDES[screen_id])
            if os.path.exists(candidate):
                actual_filename = FULL_VIEW_OVERRIDES[screen_id]

        src = os.path.join(screenshot_dir, actual_filename)
        if not os.path.exists(src):
            print(f"  WARN: Missing screenshot: {src}", file=sys.stderr)
            continue

        dst = os.path.join(images_dir, f"{screen_id}.png")
        if HAS_PIL:
            img = Image.open(src)
            w, h = img.size
            # Detect the screen size from the image width
            img_screen_size = w  # viewport screenshots are square: w == screen_size
            target_w = 250

            if HAS_PILL and use_full_view:
                # Apply pill transformation with viewport indicator
                pill = make_pill(img, img_screen_size, target_w)
                pill.save(dst)
            else:
                scale = target_w / w
                new_w, new_h = int(w * scale), int(h * scale)
                if new_h > 500:
                    scale2 = 500 / new_h
                    new_w, new_h = int(new_w * scale2), 500
                img.resize((new_w, new_h), Image.LANCZOS).save(dst)
        else:
            import shutil
            shutil.copy2(src, dst)

        available[screen_id] = os.path.abspath(dst)

    return available


def _legend_dot():
    """Generate an HTML-table legend node."""
    rows = []
    for name, color, style in LEGEND_ENTRIES:
        # Use a colored cell as the line indicator
        dash = "border-style:dashed;" if style == "dashed" else ""
        rows.append(
            f'<TR>'
            f'<TD ALIGN="LEFT"><FONT POINT-SIZE="10">{name}</FONT></TD>'
            f'<TD WIDTH="40" FIXEDSIZE="TRUE">'
            f'<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="0"><TR>'
            f'<TD HEIGHT="2" WIDTH="40" BGCOLOR="{color}" FIXEDSIZE="TRUE"></TD>'
            f'</TR></TABLE></TD>'
            f'</TR>'
        )
    table = (
        '<<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="4" CELLPADDING="2">'
        f'<TR><TD COLSPAN="2" ALIGN="LEFT"><B><FONT POINT-SIZE="12">Legend</FONT></B></TD></TR>'
        + "".join(rows)
        + '</TABLE>>'
    )
    return f'    legend [label={table} shape=none margin=0];'


def _screen_node(sid, label, screenshots):
    """Return DOT lines for a screen node."""
    lines = []
    if sid in screenshots:
        img_path = screenshots[sid]
        if HAS_PIL:
            img = Image.open(img_path)
            w_in = img.size[0] / 150.0
            h_in = img.size[1] / 150.0
        else:
            w_in, h_in = 1.67, 1.67
        lines.append(f'        {sid} [')
        lines.append(f'            label="{label}"')
        lines.append(f'            shape=none')
        lines.append(f'            image="{img_path}"')
        lines.append(f'            imagescale=true')
        lines.append(f'            fixedsize=true')
        lines.append(f'            width={w_in:.2f}')
        lines.append(f'            height={h_in + 0.25:.2f}')
        lines.append(f'            labelloc=b')
        lines.append(f'            fontsize=10')
        lines.append(f'            fontcolor="#37474F"')
        lines.append(f'        ];')
    else:
        lines.append(f'        {sid} [')
        lines.append(f'            label="{label}"')
        lines.append(f'            shape=box')
        lines.append(f'            style="rounded,filled"')
        lines.append(f'            fillcolor="#E3F2FD"')
        lines.append(f'            color="#2196F3"')
        lines.append(f'            fontsize=11')
        lines.append(f'        ];')
    return lines


def generate_dot(screenshots):
    lines = []
    lines.append('digraph AcclimationFlow {')
    lines.append('    rankdir=TB;')
    lines.append('    splines=ortho;')
    lines.append('    nodesep=0.8;')
    lines.append('    ranksep=1.0;')
    lines.append('    bgcolor="white";')
    lines.append('    pad=0.4;')
    lines.append('    dpi=150;')
    lines.append('')

    # Legend as a standalone HTML-label node
    lines.append('    // Legend')
    lines.append(_legend_dot())
    lines.append('')

    # Entry point nodes
    lines.append('    // Entry points')
    lines.append('    subgraph cluster_entry {')
    lines.append('        label="Entry Points";')
    lines.append('        style=rounded; color="#4CAF50"; fontcolor="#2E7D32"; fontsize=13;')
    for sid, label, _, group in SCREENS:
        if group != "entry":
            continue
        lines.append(f'        {sid} [label="{label}" shape=ellipse style=filled '
                     f'fillcolor="#E8F5E9" color="#4CAF50" fontsize=11 fontcolor="#1B5E20"];')
    lines.append('    }')
    lines.append('')

    # Onboarding
    lines.append('    // Onboarding')
    lines.append('    subgraph cluster_onboarding {')
    lines.append('        label="Onboarding Flow";')
    lines.append('        style=rounded; color="#2196F3"; fontcolor="#1565C0"; fontsize=13;')
    for sid, label, _, group in SCREENS:
        if group != "onboarding":
            continue
        lines.extend(_screen_node(sid, label, screenshots))
    lines.append('    }')
    lines.append('')

    # Main app
    lines.append('    // Main App')
    lines.append('    subgraph cluster_app {')
    lines.append('        label="Main App";')
    lines.append('        style=rounded; color="#1565C0"; fontcolor="#0D47A1"; fontsize=13;')
    for sid, label, _, group in SCREENS:
        if group != "app":
            continue
        lines.extend(_screen_node(sid, label, screenshots))
    lines.append('    }')
    lines.append('')

    # Tile states
    lines.append('    // Tile States')
    lines.append('    subgraph cluster_tile {')
    lines.append('        label="Tile States";')
    lines.append('        style=rounded; color="#FF9800"; fontcolor="#E65100"; fontsize=13;')
    for sid, label, _, group in SCREENS:
        if group != "tile":
            continue
        lines.append(f'        {sid} [label="{label}" shape=box style="rounded,filled" '
                     f'fillcolor="#FFF3E0" color="#FF9800" fontsize=11];')
    lines.append('    }')
    lines.append('')

    # Edges
    lines.append('    // Navigation edges')
    for from_id, to_id, label, style in EDGES:
        attrs = EDGE_STYLES[style]
        attr_str = " ".join(f'{k}="{v}"' for k, v in attrs.items())
        safe_label = label.replace('"', '\\"')
        lines.append(f'    {from_id} -> {to_id} [label="{safe_label}" {attr_str} fontsize=9];')

    lines.append('}')
    return "\n".join(lines)


def render(dot_source, output_prefix, images_dir):
    dot_path = os.path.join(images_dir, "flow.dot")
    with open(dot_path, "w") as f:
        f.write(dot_source)

    pdf_path = f"{output_prefix}.pdf"
    svg_path = f"{output_prefix}.svg"
    dot_out = f"{output_prefix}.dot"

    for fmt, path in [("pdf", pdf_path), ("svg", svg_path)]:
        result = subprocess.run(
            ["dot", f"-T{fmt}", dot_path, "-o", path],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            print(f"ERROR: dot {fmt} failed: {result.stderr}", file=sys.stderr)
            return False
        print(f"  {fmt.upper()}: {path}", file=sys.stderr)

    with open(dot_out, "w") as f:
        f.write(dot_source)
    print(f"  DOT: {dot_out}", file=sys.stderr)
    return True


def main():
    parser = argparse.ArgumentParser(
        description="Generate UI flow diagram from test suite screenshots")
    parser.add_argument("--screenshots", type=str, default="",
                        help="Path to screenshot directory (default: auto-find latest)")
    parser.add_argument("--output", type=str, default="output/ui-flow",
                        help="Output path prefix (default: docs/ui-flow)")
    parser.add_argument("--no-full-view", action="store_true",
                        help="Use viewport-only screenshots (skip full-view overrides)")
    args = parser.parse_args()

    use_full_view = not args.no_full_view

    screenshot_dir = args.screenshots or find_latest_screenshots()
    if not screenshot_dir or not os.path.isdir(screenshot_dir):
        print(f"ERROR: Screenshot directory not found: {screenshot_dir}", file=sys.stderr)
        print("Run the UI test suite first, or specify --screenshots path", file=sys.stderr)
        sys.exit(1)

    print(f"Using screenshots from: {screenshot_dir}", file=sys.stderr)

    output_dir = os.path.dirname(args.output) or "."
    os.makedirs(output_dir, exist_ok=True)

    # Store prepared images in a stable directory alongside the output
    images_dir = os.path.join(output_dir, "ui-flow-images")
    print("Preparing screenshots...", file=sys.stderr)
    screenshots = prepare_screenshots(screenshot_dir, images_dir, use_full_view)
    print(f"  Found {len(screenshots)} screenshots", file=sys.stderr)

    print("Generating flow diagram...", file=sys.stderr)
    dot_source = generate_dot(screenshots)

    if render(dot_source, args.output, images_dir):
        print(f"\nDone! Files generated:", file=sys.stderr)
        print(f"  {args.output}.pdf  — Print-ready flow diagram", file=sys.stderr)
        print(f"  {args.output}.svg  — Drag into Figma to import", file=sys.stderr)
        print(f"  {args.output}.dot  — Graphviz source (editable)", file=sys.stderr)
    else:
        sys.exit(1)


if __name__ == "__main__":
    main()
