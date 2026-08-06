"""autoclip — turn long videos into captioned short-form clips."""

from __future__ import annotations

import json
import re
import subprocess
from math import gcd
from pathlib import Path

import typer

from . import captions, letterbox, render, select, transcribe
from .config import FFPROBE, LAYOUTS, load_config, resolve_layout

MAIN_HELP = """\
Turn a long video into captioned vertical clips for Reels / TikTok / Shorts.

[bold]New video — one command:[/bold]

  autoclip run myvideo.mp4

[bold]Or review the picks first:[/bold]

  autoclip analyze myvideo.mp4      # pick moments
  autoclip show myvideo.mp4 -v      # see what it chose, and why
  autoclip render myvideo.mp4       # render them

Clips land in clips/<video-name>/. Scratch files go in work/<video-name>/,
one folder per video, so transcripts never get crossed.

work/<video-name>/clips.json is the seam — edit timestamps in it, re-run render.
"""

app = typer.Typer(
    add_completion=False,
    rich_markup_mode="rich",
    help=MAIN_HELP,
    no_args_is_help=True,
)

LAYOUT_HELP = f"{' | '.join(LAYOUTS)} | WxH. Comma-separate for several."


def probe_duration(video: Path) -> float:
    return float(subprocess.run(
        [FFPROBE, "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(video)],
        capture_output=True, text=True, check=True,
    ).stdout.strip())


def probe_size(video: Path) -> tuple[int, int]:
    out = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(video)],
        capture_output=True, text=True, check=True,
    ).stdout.strip().split("x")
    return int(out[0]), int(out[1])


def _slug(name: str) -> str:
    return re.sub(r"[^\w.-]+", "_", name).strip("_")[:60] or "video"


def _paths(video: Path, workdir: Path | None, out: Path | None) -> tuple[Path, Path]:
    """Default to a per-video workdir and output dir, derived from the filename.

    Sharing one workdir across videos is the easy footgun: the transcript would
    be reused for the wrong file. Deriving it removes the choice.
    """
    stem = _slug(video.stem)
    return (workdir or Path("work") / stem, out or Path("clips") / stem)


def _fingerprint(video: Path) -> dict:
    st = video.stat()
    return {"source": str(video.resolve()), "size": st.st_size}


def _transcript_is_stale(workdir: Path, video: Path) -> bool:
    """True if the cached transcript came from a different file."""
    marker = workdir / "source.json"
    if not marker.exists():
        return True
    try:
        return json.loads(marker.read_text()) != _fingerprint(video)
    except Exception:
        return True


def _nest(**kw) -> dict:
    """Flat CLI flags -> nested config shape, dropping anything unset."""
    o: dict = {"clips": {}, "watermark": {}, "whisper": {},
               "output": {}, "captions": {}, "background": {}}

    if kw.get("layout") is not None:      o["layout"] = kw["layout"]
    if kw.get("count") is not None:       o["clips"]["count"] = kw["count"]
    if kw.get("min_d") is not None:       o["clips"]["min_duration"] = kw["min_d"]
    if kw.get("max_d") is not None:       o["clips"]["max_duration"] = kw["max_d"]
    if kw.get("min_score") is not None:   o["clips"]["min_score"] = kw["min_score"]
    if kw.get("model") is not None:       o["whisper"]["model"] = kw["model"]
    if kw.get("language") is not None:    o["whisper"]["language"] = kw["language"]
    if kw.get("watermark") is not None:   o["watermark"]["path"] = str(kw["watermark"])
    if kw.get("wm_pos") is not None:      o["watermark"]["position"] = kw["wm_pos"]
    if kw.get("wm_scale") is not None:    o["watermark"]["scale"] = kw["wm_scale"]
    if kw.get("fit") is not None:         o["background"]["fit"] = kw["fit"]
    if kw.get("blur") is not None:        o["background"]["strength"] = kw["blur"]
    if kw.get("zoom") is not None:        o["background"]["zoom"] = kw["zoom"]
    if kw.get("decrop") is not None:      o["background"]["crop_letterbox"] = kw["decrop"]
    if kw.get("crf") is not None:         o["output"]["crf"] = kw["crf"]
    if kw.get("encoder") is not None:     o["output"]["encoder"] = kw["encoder"]
    if kw.get("fps") is not None:         o["output"]["fps"] = kw["fps"]
    if kw.get("captions_on") is False:    o["captions"]["enabled"] = False
    if kw.get("font_size") is not None:   o["captions"]["size"] = kw["font_size"]
    if kw.get("cap_pos") is not None:     o["captions"]["position"] = kw["cap_pos"]
    if kw.get("words") is not None:       o["captions"]["words_per_line"] = kw["words"]

    return {k: v for k, v in o.items() if v not in ({}, None)}


# --------------------------------------------------------------------------- core

def _analyze_core(video: Path, workdir: Path, cfg: dict,
                  prompt: str | None, reuse: bool) -> list[select.Clip]:
    workdir.mkdir(parents=True, exist_ok=True)
    tpath = workdir / "transcript.json"
    stale = _transcript_is_stale(workdir, video)

    if stale and tpath.exists():
        typer.echo("transcript is from a different video — re-transcribing")

    if reuse and tpath.exists() and not stale:
        typer.echo(f"reusing transcript {tpath}")
        segs = transcribe.load(tpath)
    else:
        wav = workdir / "audio.wav"
        if not wav.exists():
            typer.echo("extracting audio ...")
            transcribe.extract_audio(video, wav)
        typer.echo(f"transcribing ({cfg['whisper']['model']}, CPU) ...")
        segs = transcribe.transcribe(wav, cfg["whisper"]["model"],
                                     cfg["whisper"]["language"])
        transcribe.save(segs, tpath)
        (workdir / "source.json").write_text(json.dumps(_fingerprint(video), indent=1))

    c = cfg["clips"]
    typer.echo("asking claude to pick moments ...")
    raw = select.ask_claude(segs, c["count"], c["min_duration"],
                            c["max_duration"], prompt)
    clips = select.refine(raw, segs, cfg)
    select.save(clips, workdir / "clips.json")

    typer.echo(f"\n{len(clips)} clips kept (from {len(raw)} candidates):")
    for i, cl in enumerate(clips, 1):
        typer.echo(f"  {i:2d}. [{cl.start:7.1f}->{cl.end:7.1f}] {cl.duration:5.1f}s "
                   f"score={cl.score:.0f}  {cl.title}")
    typer.echo(f"\n-> {workdir/'clips.json'}   (hand-edit timestamps if you like)")
    return clips


def _render_core(video: Path, workdir: Path, out: Path, cfg: dict,
                 layouts: list[str], limit: int | None) -> None:
    clips = select.load(workdir / "clips.json")
    segs = transcribe.load(workdir / "transcript.json")
    words = transcribe.flatten_words(segs)
    src_size = probe_size(video)

    precrop = None
    if cfg["background"].get("crop_letterbox"):
        typer.echo("checking for letterbox bars baked into the source ...")
        found = letterbox.detect(video, probe_duration(video), *src_size)
        if found:
            precrop = found.as_filter()
            typer.echo(f"  cropping bars -> {found.w}x{found.h}")
        else:
            typer.echo("  none found, using the full frame")

    if limit:
        clips = clips[:limit]
    if not clips:
        typer.echo("nothing to render — clips.json is empty")
        raise typer.Exit(1)

    typer.echo(f"rendering {len(clips)} clips x {len(layouts)} layout(s) "
               f"= {len(clips)*len(layouts)}")

    for lay in layouts:
        w, h = resolve_layout(lay)
        dest = out / lay if len(layouts) > 1 else out
        for i, cl in enumerate(clips, 1):
            name = cfg["output"]["naming"].format(
                index=i, slug=cl.slug(), score=int(cl.score))
            ass_path = None
            if cfg["captions"]["enabled"]:
                ass = captions.build_ass(words, cl.start, cl.end, w, h, cfg)
                ass_path = captions.write_ass(workdir / f"{name}_{lay}.ass", ass)

            typer.echo(f"  [{lay}] {i}/{len(clips)} {cl.duration:.0f}s  {cl.title[:45]}")
            render.render_clip(video, cl.start, cl.end, dest / f"{name}.mp4",
                               cfg, src_size, ass_path, lay, precrop)

    typer.echo(f"\ndone -> {out}/")


# ----------------------------------------------------------------------- commands

@app.command()
def analyze(
    video: Path = typer.Argument(..., exists=True, help="the long source video"),
    workdir: Path = typer.Option(None, "--work", help="scratch dir [default: work/<video-name>]"),
    config: Path = typer.Option("autoclip.yaml", "--config", "-c", help="config file"),
    template: str = typer.Option(None, "--template", "-t", help="load templates/<name>.yaml"),
    count: int = typer.Option(None, "--count", "-n", help="max clips — a ceiling, not a quota"),
    min_d: int = typer.Option(None, "--min", help="minimum clip length, seconds"),
    max_d: int = typer.Option(None, "--max", help="maximum clip length, seconds"),
    min_score: float = typer.Option(None, "--min-score", help="drop clips scored below this (1-10)"),
    model: str = typer.Option(None, "--model", help="whisper: tiny|base|small|medium|large-v3"),
    language: str = typer.Option(None, "--language", help="force language, e.g. 'en'. Default: autodetect"),
    prompt: str = typer.Option(None, "--prompt", "-p", help="steer selection, e.g. 'only the funny bits'"),
    reuse: bool = typer.Option(True, "--reuse/--fresh", help="reuse an existing transcript, or redo it"),
):
    """Transcribe, then pick clip-worthy moments -> work/clips.json"""
    cfg = load_config(config, template, _nest(
        count=count, min_d=min_d, max_d=max_d, min_score=min_score,
        model=model, language=language))
    workdir, _ = _paths(video, workdir, None)
    _analyze_core(video, workdir, cfg, prompt, reuse)


@app.command("render")
def render_cmd(
    video: Path = typer.Argument(..., exists=True, help="the same source video"),
    workdir: Path = typer.Option(None, "--work", help="scratch dir [default: work/<video-name>]"),
    out: Path = typer.Option(None, "--out", "-o", help="output dir [default: clips/<video-name>]"),
    config: Path = typer.Option("autoclip.yaml", "--config", "-c", help="config file"),
    template: str = typer.Option(None, "--template", "-t", help="load templates/<name>.yaml"),
    layout: str = typer.Option(None, "--layout", "-l", help=LAYOUT_HELP),
    watermark: Path = typer.Option(None, "--watermark", "-w", exists=True, help="PNG overlay"),
    wm_pos: str = typer.Option(None, "--wm-pos", help="top-left|top-center|top-right|center|bottom-*"),
    wm_scale: float = typer.Option(None, "--wm-scale", help="watermark width as fraction of frame, e.g. 0.12"),
    fit: str = typer.Option(None, "--fit", help="auto|cover (crop to fill)|contain (fit + blurred bars)"),
    blur: int = typer.Option(None, "--blur", help="background blur strength"),
    zoom: float = typer.Option(None, "--zoom", help="1.0 = fit whole frame; 1.6-1.8 fills more, trims edges"),
    decrop: bool = typer.Option(None, "--decrop/--no-decrop", help="detect and strip letterbox bars baked into the source"),
    captions_on: bool = typer.Option(True, "--captions/--no-captions", help="burn in captions"),
    font_size: int = typer.Option(None, "--font-size", help="caption size in px"),
    cap_pos: float = typer.Option(None, "--cap-pos", help="caption height, 0=top 1=bottom (default 0.72)"),
    words: int = typer.Option(None, "--words", help="max words per caption line"),
    crf: int = typer.Option(None, "--crf", help="quality: lower=bigger. 20 near-lossless, 23 default, 28 small"),
    encoder: str = typer.Option(None, "--encoder", help="libx264 or h264_videotoolbox (hardware, faster)"),
    fps: int = typer.Option(None, "--fps", help="output frame rate"),
    limit: int = typer.Option(None, "--limit", help="render only the first N clips"),
):
    """Render work/clips.json into finished videos."""
    cfg = load_config(config, template, _nest(
        layout=layout, watermark=watermark, wm_pos=wm_pos, wm_scale=wm_scale,
        fit=fit, blur=blur, zoom=zoom, decrop=decrop, captions_on=captions_on, font_size=font_size,
        cap_pos=cap_pos, words=words, crf=crf, encoder=encoder, fps=fps))
    workdir, out = _paths(video, workdir, out)
    layouts = [x.strip() for x in (layout or cfg["layout"]).split(",") if x.strip()]
    _render_core(video, workdir, out, cfg, layouts, limit)


@app.command()
def run(
    video: Path = typer.Argument(..., exists=True, help="the long source video"),
    workdir: Path = typer.Option(None, "--work", help="scratch dir [default: work/<video-name>]"),
    out: Path = typer.Option(None, "--out", "-o", help="output dir [default: clips/<video-name>]"),
    config: Path = typer.Option("autoclip.yaml", "--config", "-c", help="config file"),
    template: str = typer.Option(None, "--template", "-t", help="load templates/<name>.yaml"),
    layout: str = typer.Option(None, "--layout", "-l", help=LAYOUT_HELP),
    count: int = typer.Option(None, "--count", "-n", help="max clips — a ceiling, not a quota"),
    min_d: int = typer.Option(None, "--min", help="minimum clip length, seconds"),
    max_d: int = typer.Option(None, "--max", help="maximum clip length, seconds"),
    min_score: float = typer.Option(None, "--min-score", help="drop clips scored below this (1-10)"),
    model: str = typer.Option(None, "--model", help="whisper: tiny|base|small|medium|large-v3"),
    watermark: Path = typer.Option(None, "--watermark", "-w", exists=True, help="PNG overlay"),
    fit: str = typer.Option(None, "--fit", help="auto|cover|contain"),
    zoom: float = typer.Option(None, "--zoom", help="1.0 = fit whole frame; 1.6-1.8 fills more"),
    captions_on: bool = typer.Option(True, "--captions/--no-captions", help="burn in captions"),
    crf: int = typer.Option(None, "--crf", help="quality: lower=bigger, 23 default"),
    prompt: str = typer.Option(None, "--prompt", "-p", help="steer selection"),
    reuse: bool = typer.Option(True, "--reuse/--fresh", help="reuse an existing transcript"),
):
    """analyze + render in one go."""
    cfg = load_config(config, template, _nest(
        layout=layout, count=count, min_d=min_d, max_d=max_d, min_score=min_score,
        model=model, watermark=watermark, fit=fit, zoom=zoom,
        captions_on=captions_on, crf=crf))
    workdir, out = _paths(video, workdir, out)
    _analyze_core(video, workdir, cfg, prompt, reuse)
    layouts = [x.strip() for x in (layout or cfg["layout"]).split(",") if x.strip()]
    _render_core(video, workdir, out, cfg, layouts, None)


@app.command()
def split(
    video: Path = typer.Argument(..., exists=True, help="the source video"),
    length: float = typer.Option(55, "--length", "-L", help="max seconds per chunk"),
    workdir: Path = typer.Option(None, "--work", help="scratch dir [default: work/<video-name>]"),
    out: Path = typer.Option(None, "--out", "-o", help="output dir [default: clips/<video-name>]"),
    config: Path = typer.Option("autoclip.yaml", "--config", "-c", help="config file"),
    template: str = typer.Option(None, "--template", "-t", help="load templates/<name>.yaml"),
    layout: str = typer.Option(None, "--layout", "-l", help=LAYOUT_HELP),
    watermark: Path = typer.Option(None, "--watermark", "-w", exists=True, help="PNG overlay"),
    zoom: float = typer.Option(None, "--zoom", help="1.0 = fit whole frame; 1.6-1.8 fills more"),
    captions_on: bool = typer.Option(True, "--captions/--no-captions", help="burn in captions"),
    crf: int = typer.Option(None, "--crf", help="quality: lower=bigger, 23 default"),
    model: str = typer.Option(None, "--model", help="whisper model for captions/snapping"),
    render_now: bool = typer.Option(True, "--render/--no-render", help="render, or just write clips.json"),
    reuse: bool = typer.Option(True, "--reuse/--fresh", help="reuse an existing transcript"),
):
    """Cut the WHOLE video into back-to-back chunks. No AI selection."""
    cfg = load_config(config, template, _nest(
        layout=layout, watermark=watermark, captions_on=captions_on,
        zoom=zoom, crf=crf, model=model))
    workdir, out = _paths(video, workdir, out)
    workdir.mkdir(parents=True, exist_ok=True)

    tpath = workdir / "transcript.json"
    stale = _transcript_is_stale(workdir, video)
    if reuse and tpath.exists() and not stale:
        typer.echo(f"reusing transcript {tpath}")
        segs = transcribe.load(tpath)
    else:
        wav = workdir / "audio.wav"
        if not wav.exists():
            typer.echo("extracting audio ...")
            transcribe.extract_audio(video, wav)
        typer.echo(f"transcribing ({cfg['whisper']['model']}, CPU) ...")
        segs = transcribe.transcribe(wav, cfg["whisper"]["model"],
                                     cfg["whisper"]["language"])
        transcribe.save(segs, tpath)
        (workdir / "source.json").write_text(json.dumps(_fingerprint(video), indent=1))

    duration = probe_duration(video)
    clips = select.split_sequential(segs, duration, length)
    select.save(clips, workdir / "clips.json")

    covered = sum(c.duration for c in clips)
    typer.echo(f"\n{len(clips)} chunks covering {covered/60:.1f} of {duration/60:.1f} min:")
    for i, cl in enumerate(clips, 1):
        typer.echo(f"  {i:2d}. [{cl.start:7.1f}->{cl.end:7.1f}] {cl.duration:5.1f}s")

    if not render_now:
        typer.echo(f"\n-> {workdir/'clips.json'}   (run 'autoclip render' when ready)")
        return

    layouts = [x.strip() for x in (layout or cfg["layout"]).split(",") if x.strip()]
    _render_core(video, workdir, out, cfg, layouts, None)


@app.command()
def show(
    video: Path = typer.Argument(None, help="the video whose picks you want to see"),
    workdir: Path = typer.Option(None, "--work", help="scratch dir [default: work/<video-name>]"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="also print why each was picked"),
):
    """Print the clips selected for a video."""
    if workdir is None:
        if video is None:
            typer.echo("which video?  e.g.  autoclip show myvideo.mp4")
            raise typer.Exit(1)
        workdir, _ = _paths(video, None, None)

    path = workdir / "clips.json"
    if not path.exists():
        typer.echo(f"no clips yet — run 'autoclip analyze' first ({path} missing)")
        raise typer.Exit(1)
    for i, d in enumerate(json.loads(path.read_text()), 1):
        typer.echo(f"{i:2d}. [{d['start']:7.1f}->{d['end']:7.1f}] {d['duration']:5.1f}s "
                   f"score={d['score']:.0f}  {d['title']}")
        if verbose and d.get("reason"):
            typer.echo(f"      {d['reason']}")


@app.command()
def layouts():
    """List the built-in layout presets."""
    for name, (w, h) in LAYOUTS.items():
        g = gcd(w, h)
        typer.echo(f"  {name:<10} {w}x{h}   ({w//g}:{h//g})")
    typer.echo("\n  any custom size also works, e.g. --layout 1080x1620")


# Examples live here rather than in typer's `epilog`, which rich reflows into
# an unreadable blob. Printing them ourselves keeps the line breaks.
EXAMPLES: dict[str, list[tuple[str, str]]] = {
    "run": [
        ("the usual — analyze and render in one go",
         "autoclip run lecture.mp4 -n 10"),
        ("branded, square, punchy",
         "autoclip run ep12.mp4 --template myshow --layout square --max 40"),
        ("no captions, hardware encoder, quick preview",
         "autoclip run talk.mp4 -n 3 --no-captions --encoder h264_videotoolbox"),
    ],
    "analyze": [
        ("10 clips at the default 20-60s",
         "autoclip analyze talk.mp4 -n 10"),
        ("short and punchy only, and be picky about quality",
         "autoclip analyze talk.mp4 --min 15 --max 30 --min-score 8"),
        ("steer what it looks for",
         'autoclip analyze podcast.mp4 --prompt "only the parts about pricing"'),
        ("better accuracy on messy audio (slower)",
         "autoclip analyze talk.mp4 --model medium --fresh"),
    ],
    "render": [
        ("render everything in work/clips.json",
         "autoclip render talk.mp4"),
        ("vertical AND square in one pass (transcript is reused)",
         "autoclip render talk.mp4 --layout vertical,square"),
        ("watermark, bottom-right, a bit smaller",
         "autoclip render talk.mp4 -w logo.png --wm-pos bottom-right --wm-scale 0.10"),
        ("crop in instead of blurred bars — good for talking heads",
         "autoclip render talk.mp4 --fit cover"),
        ("preview one clip while tuning the caption look",
         "autoclip render talk.mp4 --limit 1 --font-size 96 --cap-pos 0.8"),
        ("smaller files",
         "autoclip render talk.mp4 --crf 28"),
    ],
    "split": [
        ("chop the whole video into chunks of at most 55s",
         "autoclip split talk.mp4 --length 55"),
        ("see the chunk boundaries without rendering",
         "autoclip split talk.mp4 --length 55 --no-render"),
        ("720p source — keep native resolution, don't upscale",
         "autoclip split talk.mp4 --length 55 --layout 720x1280"),
    ],
    "batch": [
        ("every video in a folder, each with its own workdir",
         'for f in raw/*.mp4; do\n'
         '    name=$(basename "$f" .mp4)\n'
         '    autoclip run "$f" --work "work/$name" --out "clips/$name"\n'
         'done'),
    ],
}


@app.command()
def examples(
    topic: str = typer.Argument(None, help="run | analyze | render | batch. Omit for all."),
):
    """Show worked examples for a command."""
    if topic and topic not in EXAMPLES:
        typer.echo(f"no examples for {topic!r}. try: {' | '.join(EXAMPLES)}")
        raise typer.Exit(1)

    for name in ([topic] if topic else EXAMPLES):
        typer.secho(f"\n{name}", fg=typer.colors.CYAN, bold=True)
        for comment, cmd in EXAMPLES[name]:
            typer.secho(f"  # {comment}", fg=typer.colors.BRIGHT_BLACK)
            for line in cmd.split("\n"):
                typer.echo(f"  {line}")
            typer.echo()


if __name__ == "__main__":
    app()
