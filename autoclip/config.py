"""Layered config: built-in defaults < autoclip.yaml < --template < CLI flags."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

FFMPEG = "/opt/homebrew/opt/ffmpeg@7/bin/ffmpeg"
FFPROBE = "/opt/homebrew/opt/ffmpeg@7/bin/ffprobe"

# autoclip is installed on PATH and gets run from arbitrary directories, so
# bundled assets (the caption font, templates, the default config) can't be
# looked up relative to cwd alone — they live next to the package.
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def find_path(p: str | Path) -> Path:
    """Resolve `p` against cwd first, then the project root."""
    path = Path(p)
    if path.is_absolute() or path.exists():
        return path
    bundled = PROJECT_ROOT / path
    return bundled if bundled.exists() else path

# Homebrew's ffmpeg 8 formula dropped libass/freetype, so captions silently
# vanish if we resolve `ffmpeg` from PATH. Pin the keg-only 7.x explicitly.

LAYOUTS: dict[str, tuple[int, int]] = {
    "vertical": (1080, 1920),   # Reels / TikTok / Shorts
    "portrait": (1080, 1350),   # IG feed
    "square": (1080, 1080),
    "landscape": (1920, 1080),
}

DEFAULTS: dict[str, Any] = {
    "layout": "vertical",
    "clips": {
        "count": 10,
        "min_duration": 20,
        "max_duration": 60,
        "min_score": 6,
    },
    "whisper": {
        "model": "small",
        "language": None,
    },
    "watermark": {
        "path": None,
        "position": "top-right",
        "scale": 0.12,      # fraction of frame width
        "opacity": 0.85,
        "margin": 40,
    },
    "captions": {
        "enabled": True,
        "font": "Montserrat ExtraBold",
        "fontsdir": "assets/fonts",
        "size": 84,
        "color": "#FFFFFF",
        "highlight": "#FFE600",
        "outline_color": "#000000",
        "outline": 6,
        "shadow": 3,
        "position": 0.72,       # 0 = top, 1 = bottom
        "words_per_line": 4,
        "uppercase": True,
    },
    "background": {
        "mode": "blur",         # blur | color | none
        "strength": 40,
        "zoom": 1.0,            # >1 scales the subject up and crops the edges
        "crop_letterbox": False,  # detect + strip bars baked into the source
        "color": "#000000",
    },
    "output": {
        "fps": 30,
        "crf": 23,
        "preset": "fast",
        "encoder": "libx264",   # or h264_videotoolbox for hardware
        "naming": "{index:02d}_{slug}",
    },
}


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if v is None:
            continue
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(
    project_file: Path | None = None,
    template: str | None = None,
    overrides: dict | None = None,
) -> dict:
    cfg = copy.deepcopy(DEFAULTS)

    if project_file:
        resolved = find_path(project_file)
        if resolved.exists():
            cfg = _deep_merge(cfg, yaml.safe_load(resolved.read_text()) or {})

    if template and template != "default":
        tpath = find_path(Path("templates") / f"{template}.yaml")
        if not tpath.exists():
            raise FileNotFoundError(f"template not found: {tpath}")
        cfg = _deep_merge(cfg, yaml.safe_load(tpath.read_text()) or {})

    if overrides:
        cfg = _deep_merge(cfg, overrides)

    # Pin the font directory to a real location now, while we still know where
    # the project lives — captions silently fall back to a system font if this
    # is left relative and the command runs from elsewhere.
    fontsdir = cfg["captions"].get("fontsdir")
    if fontsdir:
        cfg["captions"]["fontsdir"] = str(find_path(fontsdir).resolve())

    return cfg


def resolve_layout(name: str) -> tuple[int, int]:
    """'vertical' | 'square' | ... | raw '1080x1620' -> (w, h)."""
    key = name.strip().lower()
    if key in LAYOUTS:
        return LAYOUTS[key]
    if "x" in key:
        w, h = key.split("x", 1)
        return int(w), int(h)
    raise ValueError(f"unknown layout {name!r}; use one of {list(LAYOUTS)} or WxH")


def hex_to_ass(hex_color: str, alpha: int = 0) -> str:
    """#RRGGBB -> ASS &HAABBGGRR (ASS is BGR, and alpha is inverted)."""
    h = hex_color.lstrip("#")
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()
