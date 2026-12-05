"""Generate the multi-resolution Windows .ico asset for tray, window, and Stage 6 exe."""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw


def create_app_icon(output_path: Path) -> Path:
    """Create a dark glassmorphic cyan pulse icon and save as .ico."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded dark glass background
    pad = 14
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=52,
        fill=(14, 21, 32, 255),
        outline=(96, 205, 255, 190),
        width=8,
    )

    # Inner subtle bezel
    draw.rounded_rectangle(
        [pad + 14, pad + 14, size - pad - 14, size - pad - 14],
        radius=38,
        outline=(255, 255, 255, 34),
        width=3,
    )

    # Telemetry pulse waveform in Windows 11 Cyan (#60CDFF)
    points = [
        (48, 138),
        (82, 138),
        (102, 92),
        (124, 174),
        (148, 72),
        (170, 152),
        (186, 138),
        (208, 138),
    ]
    draw.line(points, fill=(96, 205, 255, 255), width=16, joint="curve")

    # Small status dot
    draw.ellipse([186, 62, 206, 82], fill=(96, 205, 255, 255))

    img.save(
        output_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    return output_path


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    out = create_app_icon(root / "assets" / "app.ico")
    print(f"Generated icon at {out}")
