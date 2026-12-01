"""Playlist cover normalization.

Covers arrive as whatever the user picked - a phone photo, a PNG logo, a
GIF frame - and are served to every client on every playlist list. They
are normalized once into a small JPEG by decoding them with ffmpeg: an
upload that does not decode as an image is refused rather than stored,
and the stored bytes stay small no matter what was sent.
"""
from __future__ import annotations

import subprocess

MAX_COVER_BYTES = 8 * 1024 * 1024
MAX_COVER_WIDTH = 512
NORMALIZE_TIMEOUT = 20


def normalize(data: bytes) -> bytes | None:
    """A small JPEG from any image ffmpeg can decode, or None.

    The first frame wins for animations, transparent backgrounds flatten
    to black (the app is dark), and the width is capped without ever
    upscaling.
    """
    if not data or len(data) > MAX_COVER_BYTES:
        return None
    try:
        completed = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                "pipe:0",
                "-frames:v",
                "1",
                "-vf",
                f"scale='min({MAX_COVER_WIDTH},iw)':-2",
                "-q:v",
                "4",
                "-f",
                "mjpeg",
                "pipe:1",
            ],
            input=data,
            capture_output=True,
            timeout=NORMALIZE_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if completed.returncode != 0 or not completed.stdout:
        return None
    return completed.stdout
