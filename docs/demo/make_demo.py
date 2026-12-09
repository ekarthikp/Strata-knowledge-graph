"""Render docs/demo.gif: Strata run on a real repository, as a terminal recording.

    pip install pillow
    git clone --depth 1 https://github.com/pallets/flask /tmp/flask
    python docs/demo/make_demo.py /tmp/flask -o docs/demo.gif

Every line in the GIF is what the command printed. The script runs each command in the
repository, keeps the lines named below (a cut is shown as "..."), and wraps lines that are
wider than the window, as a terminal does. It deletes the repository's `.strata/` folder first,
so the index step is a fresh one.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

COLS, ROWS = 100, 23
FONT_SIZE, LINE_H, PAD, BAR_H = 16, 22, 18, 30
BG, BAR, FG, DIM, PROMPT, CMD, GOOD, WARN = "#0d1117", "#161b22", "#c9d1d9", "#8b949e", "#3fb950", "#ffffff", "#3fb950", "#d29922"
FONTS = ["/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", "/Library/Fonts/Menlo.ttc", "C:/Windows/Fonts/consola.ttf"]

SYMBOL = "get_signing_serializer"

# (comment, command, lines to keep: first N, then every later line matching one of the patterns)
SCENES = [
    ("Index a repository. This one is Flask.", ["strata", "index", "."], 0, [r"indexed,", r"^graph:"]),
    ("Who calls this method? The list is checked against the source text.", ["strata", "callers", SYMBOL], 8, []),
    ("What does changing it affect, and which tests should run?", ["strata", "impact", SYMBOL], 8,
     [r"^tests to run", r"^test files", r"calls away\)$"]),
    ("Hand the graph to a coding agent over MCP.", ["strata", "mcp-config"], 13, []),
]
HIGHLIGHT = [(re.compile(r"^  => |nothing is left to look up"), GOOD), (re.compile(r"^tests to run"), WARN)]


def run(cmd: list[str], repo: Path) -> list[str]:
    """The command's output (stderr after stdout), with the repository's own path shortened."""
    r = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, timeout=600)
    text = (r.stdout + r.stderr).replace(str(repo), "/path/to/" + repo.name)
    return [ln.rstrip() for ln in text.splitlines() if ln.strip()]


def pick(lines: list[str], head: int, also: list[str]) -> list[str]:
    out, cut = lines[:head], False
    for ln in lines[head:]:
        if any(re.search(p, ln) for p in also):
            if cut and out:
                out.append("  ...")
            out.append(ln)
            cut = False
        else:
            cut = True
    return out


def wrap(ln: str) -> list[str]:
    return [ln[i : i + COLS] for i in range(0, len(ln), COLS)] or [""]


def colour(ln: str) -> str:
    for rx, col in HIGHLIGHT:
        if rx.search(ln):
            return col
    return FG


def frame(font, rows: list[list[tuple[str, str]]], title: str) -> Image.Image:
    w = int(font.getlength("M") * COLS) + 2 * PAD
    h = BAR_H + ROWS * LINE_H + 2 * PAD
    im = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, w, BAR_H], fill=BAR)
    for i, c in enumerate(("#ff5f56", "#ffbd2e", "#27c93f")):
        d.ellipse([14 + i * 20, 9, 26 + i * 20, 21], fill=c)
    d.text((w // 2, BAR_H // 2), title, font=font, fill=DIM, anchor="mm")
    y = BAR_H + PAD
    for row in rows[:ROWS]:
        x = PAD
        for text, col in row:
            d.text((x, y), text, font=font, fill=col)
            x += font.getlength(text)
        y += LINE_H
    return im


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("repo", type=Path, help="a checkout to run Strata on (its .strata/ folder is deleted first)")
    ap.add_argument("-o", "--out", type=Path, default=Path("docs/demo.gif"))
    a = ap.parse_args()
    repo = a.repo.resolve()
    font_path = next((f for f in FONTS if os.path.exists(f)), None)
    if not font_path:
        print("no monospace font found; add one to FONTS", file=sys.stderr)
        return 2
    font = ImageFont.truetype(font_path, FONT_SIZE)
    shutil.rmtree(repo / ".strata", ignore_errors=True)

    frames: list[Image.Image] = []
    times: list[int] = []
    title = f"strata on {repo.name}"

    def add(rows, ms):
        frames.append(frame(font, rows, title))
        times.append(ms)

    for comment, cmd, head, also in SCENES:
        out = pick(run(cmd, repo), head, also) if (head or also) else run(cmd, repo)
        shown = " ".join(cmd)
        top = [[("# " + comment, DIM)]]
        add(top + [[("$ ", PROMPT)]], 500)
        for n in range(4, len(shown) + 4, 4):  # the command is typed four characters at a time
            add(top + [[("$ ", PROMPT), (shown[:n], CMD)]], 60)
        body = top + [[("$ ", PROMPT), (shown, CMD)]]
        add(body, 450)
        add(body + [[(part, colour(ln))] for ln in out for part in wrap(ln)], 1500 + 330 * len(out))

    # one palette for every frame, taken from the last (fullest) frame of each scene
    full = [frames[i] for i in range(len(frames)) if i + 1 == len(frames) or times[i] > times[i + 1] + 1000]
    sheet = Image.new("RGB", (full[0].size[0], full[0].size[1] * len(full)))
    for i, f in enumerate(full):
        sheet.paste(f, (0, i * f.size[1]))
    pal = sheet.quantize(colors=255, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    gif = [f.quantize(palette=pal, dither=Image.Dither.NONE) for f in frames]
    a.out.parent.mkdir(parents=True, exist_ok=True)
    gif[0].save(a.out, save_all=True, append_images=gif[1:], duration=times, loop=0, optimize=False, disposal=1)
    print(f"{a.out}: {len(gif)} frames, {sum(times) / 1000:.0f}s, {a.out.stat().st_size / 1024:.0f} KB, {gif[0].size[0]}x{gif[0].size[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
