"""Generate the WinStance multi-resolution Windows .ico asset."""

from __future__ import annotations

import math
from pathlib import Path
from PIL import Image, ImageDraw


def _annular_sector_points(
    cx: float,
    cy: float,
    r_inner: float,
    r_outer: float,
    start_deg: float,
    end_deg: float,
    steps: int = 180,
) -> list[tuple[float, float]]:
    """Build polygon points for an arc segment with flat radial end caps."""
    outer = []
    inner = []
    for i in range(steps + 1):
        ang = math.radians(start_deg + (end_deg - start_deg) * (i / steps))
        cos_a = math.cos(ang)
        sin_a = math.sin(ang)
        outer.append((cx + r_outer * cos_a, cy + r_outer * sin_a))
        inner.append((cx + r_inner * cos_a, cy + r_inner * sin_a))
    return outer + list(reversed(inner))


def _radial_bar_points(
    cx: float,
    cy: float,
    r1: float,
    r2: float,
    angle_deg: float,
    half_width: float,
) -> list[tuple[float, float]]:
    """Build a crisp radial rectangle (tick mark) along angle_deg."""
    ang = math.radians(angle_deg)
    dx, dy = math.cos(ang), math.sin(ang)
    px, py = -dy * half_width, dx * half_width
    return [
        (cx + r1 * dx - px, cy + r1 * dy - py),
        (cx + r2 * dx - px, cy + r2 * dy - py),
        (cx + r2 * dx + px, cy + r2 * dy + py),
        (cx + r1 * dx + px, cy + r1 * dy + py),
    ]


def _render_master_icon(size: int = 1024) -> Image.Image:
    """Render the geometric dark-squircle red gauge + W mark at supersampled resolution."""
    s = size
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded dark squircle card with subtle border
    pad = int(round(s * 0.0625))
    radius = int(round(s * 0.195))
    border_w = max(2, int(round(s * 0.0195)))
    draw.rounded_rectangle(
        [pad, pad, s - pad, s - pad],
        radius=radius,
        fill=(20, 21, 23, 255),
        outline=(42, 44, 49, 255),
        width=border_w,
    )

    accent = (232, 42, 42, 255)
    cx = s * 0.5
    cy = s * 0.535

    # 270-degree gauge arc open at bottom (135 deg -> 405 deg clockwise)
    arc_pts = _annular_sector_points(
        cx,
        cy,
        r_inner=s * 0.258,
        r_outer=s * 0.305,
        start_deg=135.0,
        end_deg=405.0,
        steps=220,
    )
    draw.polygon(arc_pts, fill=accent)

    # Five radial tick marks inside the gauge (left, top-left, top, top-right, right)
    tick_hw = s * 0.0082
    for ang in (180.0, 225.0, 270.0, 315.0, 360.0):
        draw.polygon(
            _radial_bar_points(cx, cy, r1=s * 0.195, r2=s * 0.228, angle_deg=ang, half_width=tick_hw),
            fill=accent,
        )

    # Sharp tapered needle pointing toward the upper-right 315-degree tick
    ang = math.radians(315.0)
    dx, dy = math.cos(ang), math.sin(ang)
    nx, ny = -dy, dx
    base_r = s * 0.062
    tip_r = s * 0.178
    base_hw = s * 0.017
    tip_hw = s * 0.003
    needle_pts = [
        (cx + base_r * dx - base_hw * nx, cy + base_r * dy - base_hw * ny),
        (cx + tip_r * dx - tip_hw * nx, cy + tip_r * dy - tip_hw * ny),
        (cx + tip_r * dx + tip_hw * nx, cy + tip_r * dy + tip_hw * ny),
        (cx + base_r * dx + base_hw * nx, cy + base_r * dy + base_hw * ny),
    ]
    draw.polygon(needle_pts, fill=accent)

    # Clean geometric sharp W centered in lower-middle inside the gauge
    y_top = s * 0.486
    y_bot = s * 0.674
    w_outer = [
        (cx - s * 0.184, y_top),
        (cx - s * 0.134, y_top),
        (cx - s * 0.068, y_bot - s * 0.056),
        (cx, y_top + s * 0.006),
        (cx + s * 0.068, y_bot - s * 0.056),
        (cx + s * 0.134, y_top),
        (cx + s * 0.184, y_top),
        (cx + s * 0.092, y_bot),
        (cx + s * 0.044, y_bot),
        (cx, y_top + s * 0.088),
        (cx - s * 0.044, y_bot),
        (cx - s * 0.092, y_bot),
    ]
    draw.polygon(w_outer, fill=accent)

    return img


def create_app_icon(output_path: Path, preview_path: Path | None = None) -> Path:
    """Create the WinStance multi-resolution .ico (16..256) and optional PNG preview."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    master = _render_master_icon(1024)
    icon_256 = master.resize((256, 256), Image.Resampling.LANCZOS)
    icon_256.save(
        output_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    if preview_path is not None:
        preview_path.parent.mkdir(parents=True, exist_ok=True)
        master.resize((512, 512), Image.Resampling.LANCZOS).save(preview_path, format="PNG")
    return output_path


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    out = create_app_icon(root / "assets" / "app.ico")
    print(f"Generated icon at {out}")
