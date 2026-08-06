# autoclip

Turns long videos into short-form clips (Reels / TikTok / Shorts) — auto-captioned,
reframed, watermarked. Runs entirely locally except clip selection, which uses the
`claude` CLI you already have.

## Usage

New video, one command:

```bash
autoclip run myvideo.mp4
```

Or review the picks before spending time on rendering:

```bash
autoclip analyze myvideo.mp4       # pick moments
autoclip show myvideo.mp4 -v       # see what it chose, and why
$EDITOR work/myvideo/clips.json    # optional: nudge timestamps, drop a clip
autoclip render myvideo.mp4        # render them
```

Clips land in `clips/<video-name>/`. Scratch files go in `work/<video-name>/`.

Paths are derived from the filename, so **one folder per video automatically** — you
can't accidentally reuse another video's transcript. If a workdir's cached transcript
came from a different file, it's detected and redone rather than silently misused.

`work/<video-name>/clips.json` is the seam between the phases — the editing surface.
Re-rendering from it never calls Claude, so tweaking the look is free.

### Two modes

**Best moments** (default) — Claude reads the transcript and picks what's worth clipping:

```bash
autoclip run myvideo.mp4 -n 10 --max 55
```

Returns however many clips clear the quality bar, which may be fewer than `-n`.

**Sequential split** — every second of the source, chopped into back-to-back chunks:

```bash
autoclip split myvideo.mp4 --length 55
```

No model involved, so it's fast and fully deterministic. Cuts land on sentence
boundaries when one falls within 10s of the target length, otherwise they cut hard
at the limit — `--length` is a ceiling, never exceeded. A final sliver shorter than
6s is merged into the previous chunk rather than shipped as its own clip.

Add `--no-render` to inspect the boundaries before committing to a render.

### Discovering options

```bash
autoclip --help              # commands + the two-phase workflow
autoclip render --help       # every flag, with descriptions
autoclip examples            # worked examples for all commands
autoclip examples render     # ...or just one
autoclip layouts             # built-in layout presets
```

Examples live in an `examples` command rather than typer's `epilog`, because rich
reflows epilog text into an unreadable blob regardless of formatting.

### Common flags

| Flag | Meaning |
|---|---|
| `-n, --count` | max clips (a ceiling, not a quota) |
| `--min` / `--max` | clip duration bounds, seconds |
| `--min-score` | drop anything Claude scores below this |
| `--layout` | `vertical` `portrait` `square` `landscape` or `1080x1620`; comma-separate for several |
| `--watermark` | path to a PNG |
| `--prompt` | steer selection, e.g. `"only the parts about pricing"` |
| `--template` | load `templates/<name>.yaml` |
| `--model` | whisper size: `tiny` `base` `small` `medium` `large-v3` |

Config precedence: built-in defaults → `autoclip.yaml` → `--template` → CLI flags.

## Pipeline

```
source.mp4
  └─ ffmpeg      -> 16kHz mono wav
  └─ whisper     -> transcript.json   (word-level timings)
  └─ claude -p   -> candidate moments (start/end/title/score)
  └─ snap        -> edges moved onto sentence boundaries, validated, deduped
  └─ ffmpeg      -> one command per clip: reframe + background + captions + watermark
```

Clip edges always snap to sentence boundaries — a clip starting mid-word is dead on
arrival. If snapping pushes a clip past `max_duration`, it trims back to the last
sentence end that fits; if it can't fit at all, the clip is dropped.

## Environment gotchas

Two things here are non-obvious and will silently produce broken output if changed.

**1. Must use `ffmpeg@7`, not `ffmpeg` 8.**
Homebrew stripped its ffmpeg 8 formula to 10 dependencies — no libass, no freetype,
no fontconfig. Both caption paths (the `subtitles`/`ass` filter *and* the `drawtext`
fallback) are gone. `ffmpeg@7` still ships all 43 deps. The absolute path is pinned in
`autoclip/config.py` so `$PATH` can't select the wrong binary.

```
/opt/homebrew/opt/ffmpeg@7/bin/ffmpeg
```

**2. The caption font is a baked static instance, not the Homebrew cask.**
`brew install --cask font-montserrat` installs a *variable* font. libass can't address
its weight axis, so `Montserrat ExtraBold` silently falls back to Verdana — you get thin
generic captions and no error. `assets/fonts/Montserrat-ExtraBold.ttf` is a static
weight-800 instance generated with fonttools and name-patched so libass matches it:

```bash
.venv/bin/fonttools varLib.instancer \
  "~/Library/Fonts/Montserrat[wght].ttf" wght=800 \
  -o assets/fonts/Montserrat-ExtraBold.ttf
# then patch name IDs 1/2/4/6 to "Montserrat ExtraBold" / "Regular"
```

libass loads it via `fontsdir`, so the project doesn't depend on your Font Book.
To use a different caption font, drop a **static** TTF in `assets/fonts/` and set
`captions.font` to its exact family name.

## Caption line breaking

Lines break on **measured** width, not word count. `autoclip/textfit.py` reads real
advance widths out of the shipped TTF, so grouping matches what libass will draw.

Two earlier bugs this fixes, worth not reintroducing:

- `WrapStyle: 2` in the ASS header means *never wrap, only break on explicit `\N`* —
  so long lines silently ran off both edges of the frame. It is now `WrapStyle: 0`
  (smart wrap) as a safety net beneath our own measuring.
- Grouping by a fixed `words_per_line` overflows on long words. `THEIR CANCER
  TREATMENTS SO` measured 1445px against a 950px budget. `words_per_line` is now an
  upper bound; measured width is the real constraint.

`SAFE_WIDTH` (0.88) is the fraction of frame width captions may occupy. A single word
too wide even alone gets an inline `\fs` shrink, floored at `MIN_SHRINK` (55%).

## Reframing

`background.fit` controls how a 16:9 source fills a vertical frame:

- `contain` — fit whole frame, fill the gap per `background.mode` (`blur` / `color`)
- `cover` — crop to fill, losing the sides
- `auto` (default) — `cover` when source and target aspect are within 15%, else `contain`

So 16:9 → landscape costs nothing, while 16:9 → vertical letterboxes with a blurred fill.

## Setup

```bash
brew install ffmpeg@7                     # NOT ffmpeg 8 — see gotchas below
brew install --cask font-montserrat

python3.12 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/python scripts/make_font.py     # bake the static caption font
```

That installs an `autoclip` command inside the venv. To use it from anywhere:

```bash
alias autoclip="$PWD/.venv/bin/autoclip"   # add to ~/.zshrc
```

The caption font is a generated artifact, so it isn't committed — `make_font.py`
rebuilds it from the Homebrew cask. Rendered clips, source video, transcripts and
`clips.json` are all gitignored too: they're large, and they're derived from
whatever footage you fed in.

Python 3.12 specifically — ctranslate2 (faster-whisper's backend) has no 3.14 wheels.
Transcription is CPU-only on Apple Silicon; ctranslate2 has no Metal backend.
