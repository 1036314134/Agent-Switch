"""Render the app's two-arrow SVG geometry as a multiresolution Windows icon."""
from pathlib import Path

from PIL import Image, ImageDraw


def main():
    scale = 8
    size = 64 * scale
    icon = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(icon)
    draw.rounded_rectangle((0, 0, size - 1, size - 1), radius=16 * scale, fill='#6b63e8')
    for points in (((17, 24), (47, 24), (39, 16)), ((47, 40), (17, 40), (25, 48))):
        scaled = [(x * scale, y * scale) for x, y in points]
        draw.line(scaled, fill='white', width=5 * scale, joint='curve')
        radius = 2.5 * scale
        for x, y in scaled:
            draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill='white')
    target = Path(__file__).resolve().parents[1] / 'assets' / 'app.ico'
    target.parent.mkdir(parents=True, exist_ok=True)
    icon.save(target, format='ICO', sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])
    print(f'Created {target}')


if __name__ == '__main__':
    main()
