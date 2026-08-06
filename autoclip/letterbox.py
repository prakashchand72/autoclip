"""Detect letterbox/pillarbox bars baked into the source footage.

Gameplay captures and re-uploads often ship with black or grey bars burned into
the frame. Reframing that to 9:16 wraps those bars in *more* background fill,
leaving a thin strip of content in a mostly dead frame. Cropping them off first
is the difference between an unusable clip and a good one.

We sample cropdetect at several points rather than trusting one reading: a dark
or fade-to-black moment makes cropdetect want to crop away real content, so we
take the *union* of what it reports — the most conservative box that still holds
every sample's content.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass

from .config import FFMPEG

_CROP_RE = re.compile(r"crop=(\d+):(\d+):(\d+):(\d+)")

# Ignore a detected crop that only shaves this fraction off — that's encoder
# edge noise, not letterboxing, and cropping it gains nothing.
MIN_TRIM = 0.02


@dataclass
class Crop:
    w: int
    h: int
    x: int
    y: int

    def as_filter(self) -> str:
        return f"crop={self.w}:{self.h}:{self.x}:{self.y}"

    def is_meaningful(self, src_w: int, src_h: int) -> bool:
        trimmed_x = 1.0 - (self.w / src_w)
        trimmed_y = 1.0 - (self.h / src_h)
        return max(trimmed_x, trimmed_y) >= MIN_TRIM


def _sample(video, at: float, frames: int, limit: int) -> Crop | None:
    proc = subprocess.run(
        [FFMPEG, "-hide_banner", "-ss", f"{at:.2f}", "-i", str(video),
         "-vf", f"cropdetect=limit={limit}:round=2:reset=0",
         "-frames:v", str(frames), "-f", "null", "-"],
        capture_output=True, text=True,
    )
    hits = _CROP_RE.findall(proc.stderr)
    if not hits:
        return None
    # The last reading has seen the most frames, so it's the settled one.
    w, h, x, y = (int(v) for v in hits[-1])
    return Crop(w, h, x, y) if w > 0 and h > 0 else None


def detect(video, duration: float, src_w: int, src_h: int,
           samples: int = 7, frames: int = 50, limit: int = 24) -> Crop | None:
    """Find bars baked into the frame, or None if the frame is already full.

    Returns the union of per-sample crop boxes, so a single dark scene can't
    talk us into discarding real picture.
    """
    points = [duration * f for f in
              [i / (samples + 1) for i in range(1, samples + 1)]]

    boxes = [c for c in (_sample(video, t, frames, limit) for t in points) if c]
    if not boxes:
        return None

    left = min(b.x for b in boxes)
    top = min(b.y for b in boxes)
    right = max(b.x + b.w for b in boxes)
    bottom = max(b.y + b.h for b in boxes)

    # cropdetect rounds to even numbers; keep dimensions even for yuv420p.
    w = min(right - left, src_w - left) & ~1
    h = min(bottom - top, src_h - top) & ~1
    crop = Crop(w, h, left, top)

    return crop if crop.is_meaningful(src_w, src_h) else None


def parse(spec: str) -> Crop:
    """Parse an explicit 'w:h:x:y' crop from config."""
    parts = [int(p) for p in spec.split(":")]
    if len(parts) != 4:
        raise ValueError(f"crop must be 'w:h:x:y', got {spec!r}")
    return Crop(*parts)
