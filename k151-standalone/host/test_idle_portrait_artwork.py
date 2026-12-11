"""Black-box tests of the artwork generator; literal RGB565 wire expectations."""
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from PIL import Image

GENERATOR = Path(__file__).resolve().parents[1] / 'tools' / 'generate_idle_portrait.py'


class IdlePortraitArtwork(unittest.TestCase):
    def generate(self, source):
        with tempfile.TemporaryDirectory() as temp:
            png, header, preview = (Path(temp) / name for name in ('in.png', 'out.h', 'out.png'))
            source.save(png)
            subprocess.run([sys.executable, str(GENERATOR), str(png), str(header), str(preview)], check=True)
            wire = bytes(int(token, 16) for token in re.findall(r'0x([0-9a-f]{2})\b', header.read_text()))
            with Image.open(preview) as decoded:
                return wire, decoded.copy()

    def test_native_black_white_primaries_and_preview(self):
        source = Image.new('RGB', (320, 240))
        swatches = [(0, 0, 0), (255, 255, 255), (255, 0, 0), (0, 255, 0), (0, 0, 255)]
        for i, colour in enumerate(swatches):
            source.paste(colour, (64*i, 0, 64*(i+1), 240))
        wire, preview = self.generate(source)
        self.assertEqual(len(wire), 153600)
        self.assertEqual(preview.size, (320, 240))
        for i, expected in enumerate(('0000', 'ffff', 'f800', '07e0', '001f')):
            with self.subTest(colour=swatches[i]):
                x = 64*i + 32
                offset = 2*(120*320 + x)
                self.assertEqual(wire[offset:offset+2].hex(), expected)
                self.assertEqual(preview.getpixel((x, 120)), swatches[i])

    def test_square_artwork_reaches_each_edge_without_stretch(self):
        source = Image.new('RGB', (400, 400), (255, 0, 255))
        source.paste((0, 255, 0), (150, 158, 250, 258))
        _, preview = self.generate(source)
        for x, y in [(x, y) for x in range(320) for y in (0, 239)] + [
                (x, y) for y in range(240) for x in (0, 319)]:
            self.assertEqual(preview.getpixel((x, y)), (255, 0, 255), (x, y))
        green = [i for i, g in enumerate(preview.tobytes()[1::3]) if g > 127]
        xs, ys = [i % 320 for i in green], [i // 320 for i in green]
        # Full-width fit trims 70 of the 100 excess source rows above the crop.
        self.assertEqual((min(xs), min(ys), max(xs), max(ys)), (120, 70, 199, 149))


if __name__ == '__main__':
    unittest.main()
