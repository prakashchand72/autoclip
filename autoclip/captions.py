"""Build ASS subtitles with a moving per-word highlight.

The TikTok/Reels look: a few words on screen at a time, the word currently
being spoken tinted a different colour. We emit one Dialogue event per word —
same text, different highlight — so the tint appears to travel across the line.

Line breaking is driven by *measured* text width (see textfit), not word count,
because a fixed word count overflows the frame on long words.
"""

from __future__ import annotations

from pathlib import Path

from .config import hex_to_ass
from .textfit import resolve_font_file, text_width
from .transcribe import Word

# Start a new on-screen group if speech pauses longer than this.
GAP_BREAK = 0.7
# …or if a group would linger longer than this.
MAX_GROUP_SECONDS = 3.0
# Fraction of frame width captions may occupy (the rest is breathing room).
SAFE_WIDTH = 0.88
# Never shrink an over-wide word below this fraction of the configured size.
MIN_SHRINK = 0.55


def _ass_time(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def group_words(
    words: list[Word],
    per_line: int,
    max_width: float,
    size: float,
    font_path: str | None,
    uppercase: bool,
) -> list[list[Word]]:
    """Chunk words into on-screen groups that fit within max_width."""

    def rendered(ws: list[Word]) -> str:
        s = " ".join(w.text for w in ws)
        return s.upper() if uppercase else s

    def fits(ws: list[Word]) -> bool:
        if not font_path:
            return True
        return text_width(rendered(ws), size, font_path) <= max_width

    groups: list[list[Word]] = []
    cur: list[Word] = []

    for w in words:
        if cur:
            gap = w.start - cur[-1].end
            too_long = w.end - cur[0].start > MAX_GROUP_SECONDS
            too_wide = not fits(cur + [w])
            if len(cur) >= per_line or gap > GAP_BREAK or too_long or too_wide:
                groups.append(cur)
                cur = []
        cur.append(w)

    if cur:
        groups.append(cur)
    return groups


def _fit_size(group: list[Word], size: float, max_width: float,
              font_path: str | None, uppercase: bool) -> float:
    """Shrink the font for a group that still can't fit — i.e. one huge word."""
    if not font_path:
        return size
    text = " ".join(w.text for w in group)
    if uppercase:
        text = text.upper()
    w = text_width(text, size, font_path)
    if w <= max_width:
        return size
    return max(size * MIN_SHRINK, size * (max_width / w))


def build_ass(
    words: list[Word],
    clip_start: float,
    clip_end: float,
    frame_w: int,
    frame_h: int,
    cfg: dict,
) -> str:
    """Render an ASS file covering [clip_start, clip_end], timed from clip start."""
    c = cfg["captions"]
    size = float(c["size"])
    uppercase = bool(c["uppercase"])

    font_path = resolve_font_file(str(c.get("fontsdir") or ""), str(c["font"]))
    side_margin = int(frame_w * 0.06)
    usable = frame_w * SAFE_WIDTH

    # Keep only words inside the clip, re-based to a t=0 clip start.
    inside = [
        Word(w.start - clip_start, w.end - clip_start, w.text)
        for w in words
        if w.end > clip_start and w.start < clip_end
    ]
    for w in inside:
        w.start = max(0.0, w.start)
        w.end = min(clip_end - clip_start, w.end)

    primary = hex_to_ass(c["color"])
    highlight = hex_to_ass(c["highlight"])
    outline = hex_to_ass(c["outline_color"])

    # Alignment 2 = bottom-centre, so MarginV is measured up from the bottom.
    margin_v = int((1.0 - float(c["position"])) * frame_h)

    # WrapStyle 0 = smart wrapping. Our own measuring should prevent long lines,
    # but this is the safety net that keeps text inside the frame regardless.
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {frame_w}
PlayResY: {frame_h}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Cap,{c['font']},{size:g},{primary},{primary},{outline},&H64000000,0,0,0,0,100,100,0,0,1,{c['outline']},{c['shadow']},2,{side_margin},{side_margin},{margin_v},1

[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""

    groups = group_words(inside, int(c["words_per_line"]), usable, size,
                         font_path, uppercase)

    lines: list[str] = []
    for group in groups:
        gsize = _fit_size(group, size, usable, font_path, uppercase)
        prefix = "" if abs(gsize - size) < 0.5 else f"{{\\fs{gsize:.0f}}}"

        for i, word in enumerate(group):
            parts = []
            for j, w in enumerate(group):
                text = w.text.upper() if uppercase else w.text
                text = _escape(text)
                if j == i:
                    parts.append(f"{{\\c{highlight}}}{text}{{\\c{primary}}}")
                else:
                    parts.append(text)
            body = prefix + " ".join(parts)

            # Hold the final word of a group until the group ends, so the line
            # doesn't blink out early during a trailing pause.
            end = word.end if i < len(group) - 1 else max(word.end, group[-1].end)
            lines.append(
                f"Dialogue: 0,{_ass_time(word.start)},{_ass_time(end)},Cap,,0,0,0,,{body}"
            )

    return header + "\n".join(lines) + "\n"


def write_ass(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path
