"""Pick clip-worthy moments by handing the transcript to Claude Code headlessly.

Uses the local `claude -p` CLI rather than the API, so selection rides the
existing subscription — no API key, no per-video cost.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .transcribe import Segment, Word, flatten_words, transcript_with_timestamps

# How far we'll drift from Claude's timestamp to land on a sentence boundary.
SNAP_TOLERANCE = 2.5

INSTRUCTIONS = """\
You are selecting short-form clips from a long video transcript.

The transcript below has [mm:ss] markers showing when each part was spoken.

Pick up to {count} moments that would perform well as standalone
TikTok/Reels/Shorts clips. Each clip MUST:
- run between {min_d} and {max_d} seconds
- be self-contained and make sense with zero surrounding context
- open on a hook — a question, a bold claim, a surprising statement
- end on a natural beat, not mid-thought
{extra}

Score each 1-10 on how likely it is to hold attention. Be honest and harsh:
a mediocre clip scored 8 wastes the user's time. It is far better to return
4 strong clips than {count} padded ones. Only return clips you'd actually post.

Reply with ONLY a JSON array, no prose, no markdown fence:
[{{"start": <seconds>, "end": <seconds>, "title": "<short punchy title>",
   "score": <1-10>, "reason": "<one line: why this works>"}}]

Timestamps must be in SECONDS (convert from the [mm:ss] markers).
"""


@dataclass
class Clip:
    start: float
    end: float
    title: str
    score: float
    reason: str = ""

    @property
    def duration(self) -> float:
        return self.end - self.start

    def slug(self) -> str:
        s = re.sub(r"[^\w\s-]", "", self.title.lower())
        return re.sub(r"[\s_-]+", "-", s).strip("-")[:50] or "clip"


def _extract_json(raw: str) -> list[dict]:
    """Claude usually obeys 'no fence', but tolerate it if it doesn't."""
    text = raw.strip()
    fenced = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    match = re.search(r"\[.*\]", text, re.S)
    if not match:
        raise ValueError(f"no JSON array in model output:\n{raw[:500]}")
    return json.loads(match.group(0))


def ask_claude(segments: list[Segment], count: int, min_d: int, max_d: int,
               user_prompt: str | None = None, timeout: int = 600) -> list[Clip]:
    extra = f"- additionally: {user_prompt}" if user_prompt else ""
    instructions = INSTRUCTIONS.format(
        count=count, min_d=min_d, max_d=max_d, extra=extra
    )
    transcript = transcript_with_timestamps(segments)

    proc = subprocess.run(
        ["claude", "-p", instructions],
        input=transcript,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"claude -p failed:\n{proc.stderr[-1500:]}")

    return [
        Clip(
            start=float(d["start"]),
            end=float(d["end"]),
            title=str(d.get("title", "clip")),
            score=float(d.get("score", 0)),
            reason=str(d.get("reason", "")),
        )
        for d in _extract_json(proc.stdout)
    ]


def split_sequential(
    segments: list[Segment],
    duration: float,
    target: float,
    snap_window: float = 10.0,
    min_tail: float = 6.0,
) -> list[Clip]:
    """Cut the whole timeline into back-to-back chunks of at most `target`.

    No model involved — every second of the source ends up in exactly one clip.
    Cuts still land on sentence ends where one is available within `snap_window`
    of the target length, so chunks don't break mid-sentence; otherwise we cut
    hard at the limit, because `target` is a ceiling the platform enforces.
    """
    words = flatten_words(segments)
    _, ends = _boundaries(words)

    clips: list[Clip] = []
    start, index = 0.0, 1

    while start < duration - 0.5:
        remaining = duration - start
        if remaining <= target:
            cut = duration
        else:
            hard = start + target
            earliest = start + max(min_tail, target - snap_window)
            candidates = [e for e in ends if earliest <= e <= hard]
            cut = max(candidates) if candidates else hard

        clips.append(Clip(round(start, 3), round(cut, 3), f"Part {index}",
                          0.0, "sequential split"))
        start, index = cut, index + 1

    # A sliver at the end is worse than one slightly long clip.
    if len(clips) > 1 and clips[-1].duration < min_tail:
        tail = clips.pop()
        prev = clips[-1]
        if tail.end - prev.start <= target * 1.25:
            clips[-1] = Clip(prev.start, tail.end, prev.title, 0.0, prev.reason)
        else:
            clips.append(tail)

    return clips


def _boundaries(words: list[Word]) -> tuple[list[float], list[float]]:
    """Times where sentences start and end, from terminal punctuation."""
    starts, ends = [], []
    if not words:
        return starts, ends
    starts.append(words[0].start)
    for i, w in enumerate(words):
        if w.text.rstrip().endswith((".", "?", "!")):
            ends.append(w.end)
            if i + 1 < len(words):
                starts.append(words[i + 1].start)
    if not ends or ends[-1] < words[-1].end:
        ends.append(words[-1].end)
    return starts, ends


def snap_to_sentences(clip: Clip, words: list[Word], min_d: float, max_d: float) -> Clip | None:
    """Nudge clip edges onto sentence boundaries; drop it if it can't fit."""
    starts, ends = _boundaries(words)
    if not starts or not ends:
        return None

    # Latest sentence start at or just before the requested start.
    cands = [s for s in starts if s <= clip.start + SNAP_TOLERANCE]
    start = max(cands) if cands else starts[0]

    # Earliest sentence end at or just after the requested end.
    cands = [e for e in ends if e >= clip.end - SNAP_TOLERANCE and e > start]
    end = min(cands) if cands else clip.end

    if end - start > max_d:
        # Too long after snapping — pull back to the last sentence end that fits.
        fits = [e for e in ends if start < e <= start + max_d]
        if not fits:
            return None
        end = max(fits)

    if end - start < min_d:
        return None

    return Clip(round(start, 3), round(end, 3), clip.title, clip.score, clip.reason)


def refine(clips: list[Clip], segments: list[Segment], cfg: dict) -> list[Clip]:
    """Snap, validate against duration/score limits, dedupe overlaps, rank."""
    c = cfg["clips"]
    min_d, max_d, min_score = c["min_duration"], c["max_duration"], c["min_score"]
    words = flatten_words(segments)

    kept: list[Clip] = []
    for clip in clips:
        if clip.score < min_score:
            continue
        snapped = snap_to_sentences(clip, words, min_d, max_d)
        if snapped:
            kept.append(snapped)

    # Best first, then drop anything overlapping a clip we already took.
    kept.sort(key=lambda x: -x.score)
    final: list[Clip] = []
    for clip in kept:
        if any(clip.start < k.end and k.start < clip.end for k in final):
            continue
        final.append(clip)

    return final[: c["count"]]


def save(clips: list[Clip], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [
        {"start": c.start, "end": c.end, "duration": round(c.duration, 2),
         "title": c.title, "score": c.score, "reason": c.reason}
        for c in clips
    ]
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def load(path: Path) -> list[Clip]:
    return [
        Clip(d["start"], d["end"], d.get("title", "clip"),
             d.get("score", 0), d.get("reason", ""))
        for d in json.loads(path.read_text(encoding="utf-8"))
    ]
