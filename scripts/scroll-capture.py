#!/usr/bin/env python3
"""
Captures a full scrollable view on a Wear OS emulator by stitching
multiple viewport screenshots together.

Uses reduce_motion to disable ScalingLazyColumn effects, then scrolls
through the view capturing frames. Detects overlap between consecutive
frames using pixel comparison in the central rectangular strip (avoiding
round-mask black corners), then stitches them into a single tall image.

Usage:
    python3 scripts/scroll-capture.py -s emulator-5554 -o output.png
    python3 scripts/scroll-capture.py -s emulator-5554 -o output.png --screen-size 454
    python3 scripts/scroll-capture.py -s emulator-5554 -o output.png --mask circle
"""

import argparse
import os
import subprocess
import sys
import tempfile
import time

from typing import List, Optional, Union

from PIL import Image
import numpy as np

ADB = os.path.expanduser("~/Library/Android/sdk/platform-tools/adb")


def adb(serial: str, *args: str, capture: bool = True) -> Optional[bytes]:
    cmd = [ADB, "-s", serial] + list(args)
    if capture:
        result = subprocess.run(cmd, capture_output=True)
        return result.stdout
    subprocess.run(cmd, capture_output=False, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)
    return None


def screencap(serial: str, path: str) -> None:
    data = adb(serial, "exec-out", "screencap", "-p")
    with open(path, "wb") as f:
        f.write(data)


def scroll_down(serial: str, screen_size: int, distance: int = 120) -> None:
    cx = screen_size // 2
    y_start = cx + distance // 2
    y_end = cx - distance // 2
    adb(serial, "shell", "input", "swipe",
        str(cx), str(y_start), str(cx), str(y_end), "300", capture=False)


def get_central_strip(img: Image.Image, screen_size: int) -> np.ndarray:
    """Extract the central rectangular region that avoids round-mask corners
    and the page indicator on the right edge.

    Uses the central 40% width (30%-70%) to avoid:
    - Round-mask black corners (outer ~20%)
    - Wear OS page indicator dots on the right edge
    """
    arr = np.array(img)
    left = int(screen_size * 0.30)
    right = int(screen_size * 0.70)
    return arr[:, left:right]


def find_overlap(strip_a: np.ndarray, strip_b: np.ndarray,
                 min_overlap: int = 20, max_overlap: int = None) -> int:
    """Find the vertical overlap between two central strips.

    For each candidate overlap value, compares the bottom N rows of A with
    the top N rows of B. Only considers non-black pixels (brightness > 10)
    to avoid false matches on the Wear OS black background. Returns the
    overlap with the lowest content-pixel difference.
    """
    h = strip_a.shape[0]
    if max_overlap is None:
        max_overlap = h - 20  # leave at least 20 rows of new content

    a_float = strip_a.astype(np.float32)
    b_float = strip_b.astype(np.float32)

    best_overlap = 0
    best_content_diff = float("inf")
    best_content_pixels = 0

    for overlap in range(min_overlap, min(max_overlap, h)):
        region_a = a_float[h - overlap:]
        region_b = b_float[:overlap]

        if region_a.shape != region_b.shape:
            continue

        # Only compare non-black pixels — black background matches everything
        brightness_a = np.max(region_a, axis=-1)
        brightness_b = np.max(region_b, axis=-1)
        mask = (brightness_a > 10) | (brightness_b > 10)
        content_pixels = np.sum(mask)

        if content_pixels < 100:
            # Not enough content to compare reliably
            continue

        content_diff = np.mean(np.abs(region_a[mask] - region_b[mask]))

        # Prefer matches with more content pixels at similar diff scores
        # Normalize: lower diff is better, more pixels is better
        score = content_diff - (content_pixels / (overlap * strip_a.shape[1])) * 2.0

        if content_diff < best_content_diff:
            best_content_diff = content_diff
            best_overlap = overlap
            best_content_pixels = content_pixels

    # Require tight match on content pixels
    if best_content_diff > 10.0:
        return 0
    if best_content_pixels < 100:
        return 0

    return best_overlap


def frames_are_identical(strip_a: np.ndarray, strip_b: np.ndarray,
                         threshold: float = 2.0) -> bool:
    """Check if two frames are essentially the same (scroll reached bottom)."""
    diff = np.mean(np.abs(strip_a.astype(np.float32) - strip_b.astype(np.float32)))
    return diff < threshold



def detect_screen_size(serial: str) -> int:
    """Auto-detect screen size from the device."""
    result = subprocess.run(
        [ADB, "-s", serial, "shell", "wm", "size"],
        capture_output=True, text=True,
    )
    # Output: "Physical size: 384x384"
    for line in result.stdout.strip().split("\n"):
        if "size" in line.lower():
            parts = line.split(":")[-1].strip().split("x")
            return int(parts[0])
    return 384  # fallback


def capture_full_scroll(serial: str, screen_size: int,
                        max_frames: int = 20,
                        scroll_distance: int = 120) -> List[Image.Image]:
    """Capture frames by scrolling through the view."""
    frames = []
    tmpdir = tempfile.mkdtemp(prefix="scroll_capture_")

    for i in range(max_frames):
        path = os.path.join(tmpdir, f"frame_{i:02d}.png")
        screencap(serial, path)
        img = Image.open(path)
        frames.append(img)
        print(f"  Frame {i}: {img.size[0]}x{img.size[1]}", file=sys.stderr)

        if len(frames) >= 2:
            strip_prev = get_central_strip(frames[-2], screen_size)
            strip_curr = get_central_strip(frames[-1], screen_size)
            if frames_are_identical(strip_prev, strip_curr):
                print(f"  Frame {i} identical to previous — end of scroll",
                      file=sys.stderr)
                frames.pop()  # remove duplicate
                break

        scroll_down(serial, screen_size, scroll_distance)
        time.sleep(0.8)

    return frames


def stitch_frames(frames: List[Image.Image], screen_size: int) -> Image.Image:
    """Stitch frames together using overlap detection."""
    if len(frames) == 1:
        return frames[0]

    strips = [get_central_strip(f, screen_size) for f in frames]
    arrays = [np.array(f) for f in frames]

    # Find overlaps between consecutive frames
    overlaps = []
    for i in range(len(strips) - 1):
        overlap = find_overlap(strips[i], strips[i + 1])
        overlaps.append(overlap)
        print(f"  Overlap {i}-{i+1}: {overlap}px", file=sys.stderr)

    # Calculate total height
    total_height = arrays[0].shape[0]
    for i, overlap in enumerate(overlaps):
        new_rows = arrays[i + 1].shape[0] - overlap
        total_height += new_rows

    # Stitch
    width = arrays[0].shape[1]
    result = np.zeros((total_height, width, arrays[0].shape[2]), dtype=np.uint8)
    y = 0
    result[y:y + arrays[0].shape[0]] = arrays[0]
    y += arrays[0].shape[0]

    for i, overlap in enumerate(overlaps):
        new_rows = arrays[i + 1].shape[0] - overlap
        src = arrays[i + 1][overlap:]
        result[y:y + new_rows] = src
        y += new_rows

    return Image.fromarray(result[:y])


def main():
    parser = argparse.ArgumentParser(
        description="Capture full scrollable view on Wear OS emulator")
    parser.add_argument("-s", "--serial", required=True,
                        help="adb device serial (e.g., emulator-5554)")
    parser.add_argument("-o", "--output", required=True,
                        help="Output PNG path")
    parser.add_argument("--screen-size", type=int, default=0,
                        help="Screen size in pixels (default: auto-detect)")
    parser.add_argument("--max-frames", type=int, default=20,
                        help="Max frames to capture (default: 20)")
    parser.add_argument("--scroll-distance", type=int, default=120,
                        help="Scroll distance per step in px (default: 120)")
    parser.add_argument("--reduce-motion", action="store_true", default=True,
                        help="Enable reduce_motion before capture (default: True)")
    parser.add_argument("--no-reduce-motion", action="store_true",
                        help="Don't toggle reduce_motion setting")
    args = parser.parse_args()

    screen_size = args.screen_size
    if screen_size == 0:
        screen_size = detect_screen_size(args.serial)
        print(f"Detected screen size: {screen_size}px", file=sys.stderr)

    if args.reduce_motion and not args.no_reduce_motion:
        print("Enabling reduce_motion...", file=sys.stderr)
        adb(args.serial, "shell", "settings", "put", "global",
            "reduce_motion", "1", capture=False)
        time.sleep(0.5)

    try:
        print(f"Capturing scroll on {args.serial} "
              f"({screen_size}px)...", file=sys.stderr)
        frames = capture_full_scroll(
            args.serial, screen_size,
            max_frames=args.max_frames,
            scroll_distance=args.scroll_distance,
        )
        print(f"Captured {len(frames)} frames, stitching...", file=sys.stderr)

        result = stitch_frames(frames, screen_size)
        result.save(args.output)
        print(f"Saved: {args.output} ({result.size[0]}x{result.size[1]})",
              file=sys.stderr)
    finally:
        if args.reduce_motion and not args.no_reduce_motion:
            print("Restoring reduce_motion...", file=sys.stderr)
            adb(args.serial, "shell", "settings", "put", "global",
                "reduce_motion", "0", capture=False)


if __name__ == "__main__":
    main()
