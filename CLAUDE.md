# Wear Explorer

General-purpose UI exploration and documentation tool for Wear OS apps.
Autonomously navigates any Wear OS app, captures screenshots, builds
navigation graphs, and generates product documentation (PRD, UI spec,
engineering spec).

## Scripts

### vision-explorer.py (recommended)
Vision-driven explorer using local Gemma 4 via Ollama. Sends screenshots
to a local vision model that decides what to do next. No hardcoded
heuristics — the model sees and reasons about each screen.

```bash
ollama pull gemma4:26b
python3 scripts/vision-explorer.py --package com.example.app -s emulator-5554
```

### ui-explorer.py
XML-parsing explorer that uses uiautomator dumps to find clickable elements.
Falls back to heuristics for navigation. More fragile than vision but
doesn't require a local model.

```bash
python3 scripts/ui-explorer.py --package com.example.app -s emulator-5554
```

### Supporting scripts
- **scroll-capture.py** — Captures full scrollable views by stitching viewport screenshots
- **pill-screenshot.py** — Transforms screenshots into pill shapes with viewport indicators
- **generate-ui-flow.py** — Generates Graphviz flow diagrams from exploration manifests

## Output
All artifacts are written to `output/` (gitignored). Each exploration
creates a subfolder by package name:

```
output/
  com.example.app/
    manifest.json       — Screen graph data
    PRD.md              — Product requirements
    UI-SPEC.md          — UI specification
    ENGINEERING-SPEC.md — Engineering specification
    ui-flow.pdf         — Flow diagram
    ui-flow.svg         — Figma-importable
    step_*.png          — Screenshots
    screen_*.png        — Per-screen captures
    pills/              — Pill-shaped screenshots
    logcat-observations.md
```

## Requirements
- Python 3.9+
- Pillow: `pip3 install pillow`
- numpy: `pip3 install numpy`
- Graphviz: `brew install graphviz`
- Ollama (for vision explorer): `brew install ollama`
- Gemma 4: `ollama pull gemma4:26b`
- adb (Android SDK platform-tools)

## Usage with any project
Point at any Wear OS app installed on a connected device or emulator:

```bash
# Explore with vision model (recommended)
python3 scripts/vision-explorer.py --package com.followingfrost.altitude

# Explore with XML heuristics
python3 scripts/ui-explorer.py --package com.followingfrost.altitude

# Multi-activity apps
python3 scripts/vision-explorer.py --package com.fitbit.FitbitMobile \
  --activity .exercise.MainActivity

# Physical device
python3 scripts/vision-explorer.py --package com.followingfrost.altitude \
  -s 48091JEAYL046L
```
