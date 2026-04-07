#!/usr/bin/env python3
"""
Transforms full-view screenshots into pill-shaped images with viewport indicators.

Takes a stitched full-view screenshot and:
1. Clips to a stadium/pill shape — full semicircle (radius = width/2) at top
   and bottom, matching the arc of the circular watch display
2. Adds a small grey circle at the top showing what portion is visible
   in the viewport before scrolling (scroll position indicator)

Usage:
    python3 scripts/pill-screenshot.py input.png output.png
    python3 scripts/pill-screenshot.py input.png output.png --screen-size 384
"""

import argparse
import os
import sys

from PIL import Image, ImageDraw


def make_pill(
    full_img: Image.Image,
    screen_size: int,
    target_width: int = 250,
) -> Image.Image:
    """Transform a full-view screenshot into a pill shape with viewport indicator.

    The pill is a stadium shape: semicircle top + rectangle + semicircle bottom.
    The semicircle radius equals half the width, matching the watch display arc.
    Non-scrollable screens (content fits in viewport) remain circular.
    """
    src_w, src_h = full_img.size
    scale = target_width / src_w
    viewport_h = int(screen_size * scale)
    R = target_width // 2  # semicircle radius = half width

    # Scale content to target width
    scaled_h = int(src_h * scale)
    img = full_img.resize((target_width, scaled_h), Image.LANCZOS)

    # Non-scrollable: clip to circle
    if scaled_h <= viewport_h + 10:
        return _clip_circle(img, target_width)

    # For scrollable content, the pill height must be at least width (to fit
    # top + bottom semicircles). Content taller than that extends the middle.
    # Pill height = max(2*R, scaled_h) but scaled_h > viewport_h > 0 here,
    # and viewport_h ~= target_width, so scaled_h > target_width = 2*R.
    pill_h = scaled_h
    pill_w = target_width

    # Build stadium mask: semicircle top + rect + semicircle bottom
    mask = Image.new("L", (pill_w, pill_h), 0)
    mask_draw = ImageDraw.Draw(mask)

    # Top semicircle: circle centered at (R, R), only top half visible via rect clip
    # Draw full circle then rectangle covers middle; simpler: use ellipse + rectangle
    mask_draw.ellipse([0, 0, pill_w - 1, pill_w - 1], fill=255)
    # Middle rectangle
    if pill_h > pill_w:
        mask_draw.rectangle([0, R, pill_w, pill_h - R], fill=255)
    # Bottom semicircle
    mask_draw.ellipse([0, pill_h - pill_w, pill_w - 1, pill_h - 1], fill=255)

    # Create content layer: black background with screenshot on top
    content = Image.new("RGBA", (pill_w, pill_h), (0, 0, 0, 255))
    content.paste(img.convert("RGBA"), (0, 0))

    # Apply stadium mask
    transparent = Image.new("RGBA", (pill_w, pill_h), (0, 0, 0, 0))
    output = Image.composite(content, transparent, mask)

    # Viewport indicator: thin grey circle at top, diameter = pill width.
    # Shows exactly what portion of the content is visible on the watch
    # without scrolling. The circle's top arc matches the pill's top arc.
    draw = ImageDraw.Draw(output)
    circle_d = pill_w - 1
    draw.ellipse(
        [0, 0, circle_d, circle_d],
        outline=(140, 140, 140, 180),
        width=2,
    )

    return output


def _clip_circle(img: Image.Image, diameter: int) -> Image.Image:
    """Clip a square image to a circle."""
    w, h = img.size
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).ellipse([0, 0, w - 1, h - 1], fill=255)
    transparent = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    return Image.composite(img.convert("RGBA"), transparent, mask)



def process_file(input_path, output_path, screen_size, target_width):
    img = Image.open(input_path)
    pill = make_pill(img, screen_size, target_width)
    pill.save(output_path)
    print(f"  {os.path.basename(input_path)} ({img.size[0]}x{img.size[1]}) "
          f"-> {os.path.basename(output_path)} ({pill.size[0]}x{pill.size[1]})",
          file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(
        description="Transform screenshots into pill shapes with viewport indicators")
    parser.add_argument("input", nargs="?", help="Input PNG path")
    parser.add_argument("output", nargs="?", help="Output PNG path")
    parser.add_argument("--screen-size", type=int, default=384,
                        help="Watch screen size in pixels (default: 384)")
    parser.add_argument("--target-width", type=int, default=250,
                        help="Output width in pixels (default: 250)")
    parser.add_argument("--batch", nargs=2, metavar=("INPUT_DIR", "OUTPUT_DIR"),
                        help="Process all PNGs in input dir")
    args = parser.parse_args()

    if args.batch:
        in_dir, out_dir = args.batch
        os.makedirs(out_dir, exist_ok=True)
        for f in sorted(os.listdir(in_dir)):
            if f.endswith(".png"):
                process_file(
                    os.path.join(in_dir, f),
                    os.path.join(out_dir, f),
                    args.screen_size,
                    args.target_width,
                )
    elif args.input and args.output:
        process_file(args.input, args.output, args.screen_size, args.target_width)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
