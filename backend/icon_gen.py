"""Generate the multi-resolution Black Metal Red Windows .ico asset."""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw


def create_app_icon(output_path: Path) -> Path:
    """Create a Black Metal Red pulse icon (#0B0B0D / #16171A / #E5233D) and save as .ico."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = 14
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=48,
        fill=(11, 11, 13, 255),
        outline=(229, 35, 61, 225),
        width=8,
    )
    draw.rounded_rectangle(
        [pad + 14, pad + 14, size - pad - 14, size - pad - 14],
        radius=36,
        fill=(22, 23, 26, 255),
        outline=(44, 46, 51, 255),
        width=3,
    )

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
    draw.line(points, fill=(255, 59, 82, 255), width=16, joint="curve")
    draw.ellipse([186, 62, 206, 82], fill=(229, 35, 61, 255))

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
