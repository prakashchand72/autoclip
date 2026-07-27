"""Measure rendered text width using the actual shipped font.

Guessing "about N characters per line" breaks the moment the text is wide
(MMM) or narrow (III). We read real advance widths out of the TTF instead, so
line breaking matches what libass will actually draw.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from fontTools.ttLib import TTFont


@lru_cache(maxsize=8)
def _load(font_path: str):
    f = TTFont(font_path, fontNumber=0, lazy=True)
    upem = f["head"].unitsPerEm
    cmap = f.getBestCmap()
    hmtx = f["hmtx"]
    # Fall back to the space advance for anything the font can't map.
    fallback = hmtx[cmap[ord(" ")]][0] if ord(" ") in cmap else upem // 2
    return upem, cmap, hmtx, fallback


@lru_cache(maxsize=4)
def resolve_font_file(fontsdir: str, family: str) -> str | None:
    """Find the TTF backing `family` inside `fontsdir`."""
    d = Path(fontsdir)
    if not d.is_dir():
        return None

    candidates = sorted(list(d.glob("*.ttf")) + list(d.glob("*.otf")))
    if not candidates:
        return None

    # Prefer a file whose internal family name actually matches.
    for path in candidates:
        try:
            name = TTFont(path, fontNumber=0, lazy=True)["name"].getDebugName(1)
        except Exception:
            continue
        if name and name.strip().lower() == family.strip().lower():
            return str(path)

    return str(candidates[0])


def text_width(text: str, size: float, font_path: str) -> float:
    """Width in pixels at the given font size. Ignores kerning, which only ever
    tightens text — so this errs toward breaking early, never toward overflow."""
    upem, cmap, hmtx, fallback = _load(font_path)
    total = 0
    for ch in text:
        gname = cmap.get(ord(ch))
        total += hmtx[gname][0] if gname else fallback
    return total / upem * size
