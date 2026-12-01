"""Cover normalization, only where ffmpeg can run."""
from __future__ import annotations

import shutil
import subprocess
import unittest

from mobile.backend import cover_image


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class NormalizeTests(unittest.TestCase):
    def jpeg_bytes(self, spec: str) -> bytes:
        return subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
             "-i", spec, "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "pipe:1"],
            capture_output=True, check=True,
        ).stdout

    def test_an_image_becomes_a_small_jpeg_and_garbage_is_refused(self):
        png = self.jpeg_bytes("color=c=red:s=640x360")
        normalized = cover_image.normalize(png)
        self.assertTrue(normalized.startswith(b"\xff\xd8"))
        # Bounded whatever the input: a big canvas stays a small JPEG.
        big = cover_image.normalize(self.jpeg_bytes("color=c=red:s=4000x3000"))
        self.assertLess(len(big), 200_000)
        tiny = cover_image.normalize(self.jpeg_bytes("color=c=blue:s=64x64"))
        self.assertTrue(tiny.startswith(b"\xff\xd8"))
        self.assertIsNone(cover_image.normalize(b"not an image"))
        self.assertIsNone(cover_image.normalize(b""))
        self.assertIsNone(cover_image.normalize(b"x" * (cover_image.MAX_COVER_BYTES + 1)))


if __name__ == "__main__":
    unittest.main()
