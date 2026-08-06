"""Speech-to-text with word-level timings via faster-whisper."""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

FFMPEG = "/opt/homebrew/opt/ffmpeg@7/bin/ffmpeg"

# Sentence-ish boundaries we can safely cut a clip on.
TERMINATORS = ".?!"


@dataclass
class Word:
    start: float
    end: float
    text: str


@dataclass
class Segment:
    start: float
    end: float
    text: str
    words: list[Word]


def extract_audio(video: Path, out: Path) -> Path:
    """Pull a 16kHz mono wav — what whisper wants, and ~50x smaller than the mp4."""
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [FFMPEG, "-y", "-v", "error", "-i", str(video),
         "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out)],
        check=True,
    )
    return out


def transcribe(audio: Path, model_size: str = "small", language: str | None = None,
               batched: bool = False, batch_size: int = 16) -> list[Segment]:
    from faster_whisper import BatchedInferencePipeline, WhisperModel

    # ctranslate2 has no Metal backend, so this is CPU. int8 keeps it tolerable.
    model = WhisperModel(model_size, device="cpu", compute_type="int8")

    # Batching is ~1.5x faster and looked like a clear win on a 5-minute slice
    # (812 words vs 732). On full-length audio it loses badly: 1475 words vs
    # 2158 on the same 15-minute file — roughly a third of the speech dropped.
    # Off by default; the speedup isn't worth transcript holes that silently
    # remove clip candidates. Benchmark on YOUR audio before turning it on.
    if batched:
        raw, info = BatchedInferencePipeline(model=model).transcribe(
            str(audio),
            language=language,
            batch_size=batch_size,
            word_timestamps=True,
            vad_filter=True,
        )
    else:
        raw, info = model.transcribe(
            str(audio),
            language=language,
            word_timestamps=True,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500},
        )
    print(f"  detected language: {info.language} ({info.language_probability:.2f})")

    segments: list[Segment] = []
    for s in raw:
        words = [Word(w.start, w.end, w.word.strip()) for w in (s.words or []) if w.word.strip()]
        if not words:
            continue
        segments.append(Segment(s.start, s.end, s.text.strip(), words))
        if len(segments) % 25 == 0:
            print(f"  {len(segments)} segments … {s.end/60:.1f} min")
    return segments


def save(segments: list[Segment], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([asdict(s) for s in segments], indent=1), encoding="utf-8")


def load(path: Path) -> list[Segment]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [
        Segment(d["start"], d["end"], d["text"], [Word(**w) for w in d["words"]])
        for d in data
    ]


def flatten_words(segments: list[Segment]) -> list[Word]:
    return [w for s in segments for w in s.words]


def transcript_with_timestamps(segments: list[Segment], every: float = 15.0) -> str:
    """Plain transcript with periodic [mm:ss] markers, for the clip-selection prompt.

    Markers are placed off word timings rather than segment starts: batched
    decoding emits a handful of very long segments, and anchoring to those would
    leave minutes of transcript between timestamps for the model to guess within.
    """
    out, next_mark = [], 0.0
    for w in flatten_words(segments):
        if w.start >= next_mark:
            out.append(f"\n[{int(w.start // 60):02d}:{int(w.start % 60):02d}]")
            next_mark = w.start + every
        out.append(w.text)
    return " ".join(out).strip()


if __name__ == "__main__":
    import sys

    video = Path(sys.argv[1])
    workdir = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("work")
    model = sys.argv[3] if len(sys.argv) > 3 else "small"

    wav = workdir / "audio.wav"
    if not wav.exists():
        print("extracting audio …")
        extract_audio(video, wav)
    print(f"transcribing with '{model}' (CPU, this takes a few minutes) …")
    segs = transcribe(wav, model)
    save(segs, workdir / "transcript.json")
    words = flatten_words(segs)
    print(f"done: {len(segs)} segments, {len(words)} words, "
          f"{segs[-1].end/60:.1f} min covered")
