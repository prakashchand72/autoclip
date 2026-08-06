"""Render one clip: reframe + background fill + burned captions + watermark.

Everything happens in a single ffmpeg invocation per clip — one decode, one
encode, no intermediate files.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from .config import FFMPEG, resolve_layout

# If target and source aspect are within this ratio, crop to fill instead of
# letterboxing — cropping a 16:9 into a 16:9 costs nothing, but cropping it to
# 9:16 would throw away most of the frame.
COVER_TOLERANCE = 0.15

_POSITIONS = {
    "top-left": ("{m}", "{m}"),
    "top-center": ("(W-w)/2", "{m}"),
    "top-right": ("W-w-{m}", "{m}"),
    "center": ("(W-w)/2", "(H-h)/2"),
    "bottom-left": ("{m}", "H-h-{m}"),
    "bottom-center": ("(W-w)/2", "H-h-{m}"),
    "bottom-right": ("W-w-{m}", "H-h-{m}"),
}


def _watermark_xy(position: str, margin: int) -> tuple[str, str]:
    try:
        x, y = _POSITIONS[position]
    except KeyError:
        raise ValueError(
            f"unknown watermark position {position!r}; use one of {list(_POSITIONS)}"
        ) from None
    return x.format(m=margin), y.format(m=margin)


def _choose_fit(src_w: int, src_h: int, dst_w: int, dst_h: int, configured: str) -> str:
    if configured in ("cover", "contain"):
        return configured
    src_ar, dst_ar = src_w / src_h, dst_w / dst_h
    ratio = max(src_ar, dst_ar) / min(src_ar, dst_ar)
    return "cover" if (ratio - 1.0) <= COVER_TOLERANCE else "contain"


def build_filter(
    src_w: int,
    src_h: int,
    dst_w: int,
    dst_h: int,
    cfg: dict,
    ass_path: Path | None,
    has_watermark: bool,
    precrop: str | None = None,
) -> str:
    bg = cfg["background"]
    src = f"[0:v]{precrop}[src];" if precrop else ""
    tag = "src" if precrop else "0:v"
    fit = _choose_fit(src_w, src_h, dst_w, dst_h, bg.get("fit", "auto"))
    parts: list[str] = []
    if src:
        parts.append(src.rstrip(";"))

    if fit == "cover":
        parts.append(
            f"[{tag}]scale={dst_w}:{dst_h}:force_original_aspect_ratio=increase,"
            f"crop={dst_w}:{dst_h},setsar=1[base]"
        )
    elif bg["mode"] == "blur":
        zoom = float(bg.get("zoom", 1.0))
        parts.append(f"[{tag}]split=2[bgsrc][fgsrc]")
        parts.append(
            f"[bgsrc]scale={dst_w}:{dst_h}:force_original_aspect_ratio=increase,"
            f"crop={dst_w}:{dst_h},boxblur={bg['strength']}:2,setsar=1[bg]"
        )
        if zoom > 1.001:
            # Scale past the fit size and crop back — trades some of the frame
            # edges for a subject that isn't a thin strip. The min() keeps the
            # crop inside the scaled image when zoom exceeds what's needed.
            parts.append(
                f"[fgsrc]scale={int(dst_w * zoom)}:-2,"
                f"crop=min(iw\\,{dst_w}):min(ih\\,{dst_h})[fg]"
            )
        else:
            parts.append(
                f"[fgsrc]scale={dst_w}:{dst_h}:force_original_aspect_ratio=decrease[fg]"
            )
        parts.append("[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[base]")
    else:  # solid colour letterbox
        colour = bg.get("color", "#000000").lstrip("#")
        parts.append(
            f"[{tag}]scale={dst_w}:{dst_h}:force_original_aspect_ratio=decrease,"
            f"pad={dst_w}:{dst_h}:(ow-iw)/2:(oh-ih)/2:0x{colour},setsar=1[base]"
        )

    stream = "base"

    if ass_path is not None:
        fontsdir = cfg["captions"].get("fontsdir")
        opts = f"filename={ass_path.name}"
        if fontsdir:
            opts += f":fontsdir={Path(fontsdir).resolve()}"
        parts.append(f"[{stream}]subtitles={opts}[capped]")
        stream = "capped"

    if has_watermark:
        wm = cfg["watermark"]
        wm_w = max(1, int(dst_w * float(wm["scale"])))
        x, y = _watermark_xy(wm["position"], int(wm["margin"]))
        parts.append(
            f"[1:v]scale={wm_w}:-1,format=rgba,"
            f"colorchannelmixer=aa={float(wm['opacity'])}[wm]"
        )
        parts.append(f"[{stream}][wm]overlay={x}:{y}[out]")
        stream = "out"

    if stream != "out":
        parts.append(f"[{stream}]null[out]")

    return ";".join(parts)


def render_clip(
    source: Path,
    start: float,
    end: float,
    out_path: Path,
    cfg: dict,
    src_size: tuple[int, int],
    ass_path: Path | None = None,
    layout: str | None = None,
    precrop: str | None = None,
) -> Path:
    dst_w, dst_h = resolve_layout(layout or cfg["layout"])
    src_w, src_h = src_size
    out = cfg["output"]
    watermark = cfg["watermark"].get("path")
    has_wm = bool(watermark) and Path(watermark).exists()

    filt = build_filter(src_w, src_h, dst_w, dst_h, cfg, ass_path, has_wm, precrop)

    cmd = [FFMPEG, "-y", "-v", "error", "-stats",
           "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", str(source.resolve())]
    if has_wm:
        cmd += ["-i", str(Path(watermark).resolve())]

    cmd += [
        "-filter_complex", filt,
        "-map", "[out]", "-map", "0:a?",
        "-c:v", out["encoder"],
        "-preset", out["preset"],
        "-crf", str(out["crf"]),
        "-r", str(out["fps"]),
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        str(out_path.resolve()),
    ]

    out_path.parent.mkdir(parents=True, exist_ok=True)
    # subtitles= resolves its filename relative to cwd, so run beside the .ass
    cwd = ass_path.parent if ass_path else None
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed for {out_path.name}:\n{proc.stderr[-2000:]}")
    return out_path
