#!/usr/bin/env python
"""Bake a static caption font out of a variable font.

libass cannot address a variable font's weight axis, so `Montserrat ExtraBold`
silently falls back to a default face (Verdana on macOS) — thin captions, no
error. We instance a fixed weight and rewrite the name table so libass matches
it by family name.

    brew install --cask font-montserrat
    python scripts/make_font.py

Override with --src / --weight / --family for a different font.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

DEFAULT_SRC = Path.home() / "Library/Fonts/Montserrat[wght].ttf"
DEFAULT_OUT = Path("assets/fonts/Montserrat-ExtraBold.ttf")


def patch_names(path: Path, family: str) -> None:
    from fontTools.ttLib import TTFont

    f = TTFont(path)
    name = f["name"]
    postscript = family.replace(" ", "-")

    # Drop typographic family/subfamily so fontconfig reads IDs 1/2 verbatim.
    name.names = [n for n in name.names if n.nameID not in (16, 17)]

    for nid, val in (
        (1, family), (2, "Regular"), (3, f"{postscript};autoclip"),
        (4, family), (6, postscript),
    ):
        name.setName(val, nid, 3, 1, 0x409)   # Windows / Unicode
        name.setName(val, nid, 1, 0, 0)       # Mac / Roman

    # Present as an upright regular face of its own family, not a bold variant —
    # otherwise libass may synthesise a second layer of emboldening.
    f["OS/2"].fsSelection = (f["OS/2"].fsSelection & ~0b101) | 0b1000000
    f["head"].macStyle = 0
    f.save(path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", type=Path, default=DEFAULT_SRC, help="variable font (.ttf)")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="output static font")
    ap.add_argument("--weight", type=int, default=800, help="wght axis value (800 = ExtraBold)")
    ap.add_argument("--family", default="Montserrat ExtraBold", help="family name libass will match")
    args = ap.parse_args()

    if not args.src.exists():
        print(f"source font not found: {args.src}\n"
              f"install it first:  brew install --cask font-montserrat", file=sys.stderr)
        return 1

    args.out.parent.mkdir(parents=True, exist_ok=True)

    subprocess.run(
        [sys.executable, "-m", "fontTools.varLib.instancer",
         str(args.src), f"wght={args.weight}", "-o", str(args.out)],
        check=True,
    )
    patch_names(args.out, args.family)

    print(f"\n-> {args.out}   family={args.family!r} weight={args.weight}")
    print("   set captions.font to that family name in autoclip.yaml")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
