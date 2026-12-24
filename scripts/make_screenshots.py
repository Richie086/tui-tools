#!/usr/bin/env python3
"""Regenerate docs/img/*.svg: pvewatch's demo screens, drawn as vector terminal screenshots.

Standard library only. Runs the demo through a fake reboot, captures each screen's coloured text and
writes it as SVG, so the README can show the screens without a real cluster or a screen grab.

  python scripts/make_screenshots.py
"""
from __future__ import annotations

import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import pvewatch as pw

BG, FG = "#0d1117", "#c9d1d9"
CW, LH, FS, PAD = 8.4, 19, 14, 14  # glyph advance, line height, font size, padding
SGR = re.compile(r"\x1b\[([0-9;]*)m")
OTHER = re.compile(r"\x1b\[[0-9;?]*[A-Za-ln-z]")


def runs(line: str):
    """Yield (text, fill, bold) runs from one line of SGR-coloured text."""
    line = OTHER.sub("", line)
    fill, bold, pos = FG, False, 0
    for m in SGR.finditer(line):
        if m.start() > pos:
            yield line[pos:m.start()], fill, bold
        codes = [int(c) for c in m.group(1).split(";") if c] or [0]
        i = 0
        while i < len(codes):
            c = codes[i]
            if c == 0:
                fill, bold = FG, False
            elif c == 1:
                bold = True
            elif c == 38 and codes[i + 1:i + 2] == [2] and len(codes) >= i + 5:
                r, g, b = codes[i + 2:i + 5]
                fill = f"#{r:02x}{g:02x}{b:02x}"
                i += 4
            elif 30 <= c <= 37 or 90 <= c <= 97:
                fill = ("#6e7681", "#ff6b81", "#3fb950", "#d29922", "#58a6ff", "#d070e0", "#39c5cf", FG)[(c - 30) % 8]
            i += 1
        pos = m.end()
    if pos < len(line):
        yield line[pos:], fill, bold


def to_svg(lines: list[str], title: str) -> str:
    cols = max((len(SGR.sub("", OTHER.sub("", ln))) for ln in lines), default=1)
    w, h = cols * CW + 2 * PAD, len(lines) * LH + 2 * PAD + 26
    dots = ('<circle cx="18" cy="15" r="5" fill="#ff5f56"/><circle cx="36" cy="15" r="5" fill="#ffbd2e"/>'
            '<circle cx="54" cy="15" r="5" fill="#27c93f"/>')
    head = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{w:.0f}" height="{h:.0f}" viewBox="0 0 {w:.0f} {h:.0f}" '
            f'role="img" aria-label="{escape(title)}">')
    out = [head,
           f"<title>{escape(title)}</title>",
           f'<rect width="100%" height="100%" rx="8" fill="{BG}"/>',
           dots,
           f'<g font-family="DejaVu Sans Mono, Menlo, Consolas, monospace" font-size="{FS}">']
    for row, ln in enumerate(lines):
        y = 26 + PAD + row * LH + FS
        col, parts = 0, []
        for text, fill, bold in runs(ln):
            # One <text> per word at its own column: no reliance on how a viewer treats spaces.
            for m in re.finditer(r"\S+", text):
                word = m.group()
                weight = ' font-weight="bold"' if bold else ""
                x, tl = PAD + (col + m.start()) * CW, len(word) * CW
                parts.append(f'<text x="{x:.1f}" y="{y}" fill="{fill}" textLength="{tl:.1f}" '
                             f'lengthAdjust="spacingAndGlyphs"{weight}>{escape(word)}</text>')
            col += len(text)
        out += parts
    out.append("</g></svg>")
    return "\n".join(out) + "\n"


class Stepper(pw.DemoSource):
    """The demo timeline, moved by hand to second `e`."""

    def __init__(self):
        super().__init__()
        self.e = 0.0

    def _e(self) -> float:
        return self.e


def main() -> None:
    pw.color_on = lambda: True
    pw.truecolor = lambda: True
    pw.anim_on = lambda: False
    pw.width = lambda: 100
    src = Stepper()
    p = pw.Poller(src, 5, True)
    out = ROOT / "docs" / "img"
    out.mkdir(parents=True, exist_ok=True)

    def step(e: float, pool, pause: float = 0.25) -> None:
        src.e = e
        p._poll(pool)
        time.sleep(pause)  # real time passes so the demo's byte counters move and rates appear

    def save(name: str, title: str, lines: list[str]) -> None:
        (out / f"{name}.svg").write_text(to_svg(lines, title), encoding="utf-8")
        print("wrote", out / f"{name}.svg")

    with ThreadPoolExecutor(max_workers=4) as pool:
        for i in range(36):  # a longer history, so the graphs have a shape
            step(2 + i * 0.1, pool, 0.2)
        save("live", "Live view: nodes, throughput per host and per guest",
             pw.live_lines(p, 0.0, 60, False, 100))
        save("readiness", "Reboot readiness check for one node",
             pw.readiness_lines("pve3", p.view()[0], 0.0, 60, 100))
        for e in (9, 14, 20, 30):
            step(e, pool, 0.3)
        for i in range(8):
            step(31 + i * 0.1, pool, 0.12)
        save("host.focus".replace(".", "-"), "Host focus during a reboot: boot phase, resources, guests, timeline",
             pw.host_lines(p, "pve3", 0.0, 60, 100, False))
        save("live-reboot", "Live view during a node reboot", pw.live_lines(p, 0.0, 60, False, 100))


if __name__ == "__main__":
    main()
