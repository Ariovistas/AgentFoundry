"""Draw docs/eval-dev.svg from a fresh, deterministic dev-split evaluation (scripted model).

Usage: python scripts/make_eval_chart.py [OUT.svg]
No plotting library needed: the chart is plain SVG, readable in light and dark GitHub themes.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from agentfoundry.evaluation import evaluate
from agentfoundry.store import Store

COLORS = {"single-agent": "#8b8fa3", "planner-worker-merge": "#3b82f6", "planner-worker-reviewer": "#14b8a6"}


def chart(result: dict) -> str:
    vs = result["variants"]
    names = list(COLORS)
    w, h, left, top = 840, 300, 210, 56
    bar_w, row = 380, 64
    max_tok = max(vs[n]["tokens"] for n in names) or 1
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" '
           'font-family="-apple-system, Segoe UI, Helvetica, Arial, sans-serif">',
           f'<rect x="0.5" y="0.5" width="{w - 1}" height="{h - 1}" rx="10" fill="#ffffff" stroke="#d0d7de"/>',
           f'<text x="24" y="32" font-size="16" font-weight="600" fill="#1f2328">Dev split, {result["cases"]} cases: '
           'success rate with Wilson 95% interval</text>']
    for pct in (0, 25, 50, 75, 100):
        x = left + bar_w * pct / 100
        out.append(f'<line x1="{x}" y1="{top}" x2="{x}" y2="{top + row * 3 - 14}" stroke="#eaeef2"/>')
        out.append(f'<text x="{x}" y="{top + row * 3 + 2}" font-size="11" fill="#57606a" '
                   f'text-anchor="middle">{pct}%</text>')
    for i, n in enumerate(names):
        v = vs[n]
        y = top + i * row
        lo, hi = v["wilson95"]
        out.append(f'<text x="{left - 12}" y="{y + 22}" font-size="13" fill="#1f2328" text-anchor="end">{n}</text>')
        out.append(f'<rect x="{left}" y="{y + 8}" width="{bar_w * v["rate"]:.1f}" height="22" rx="4" '
                   f'fill="{COLORS[n]}"/>')
        x0, x1 = left + bar_w * lo, left + bar_w * hi
        out.append(f'<line x1="{x0:.1f}" y1="{y + 19}" x2="{x1:.1f}" y2="{y + 19}" stroke="#1f2328" stroke-width="2"/>')
        for x in (x0, x1):
            out.append(f'<line x1="{x:.1f}" y1="{y + 12}" x2="{x:.1f}" y2="{y + 26}" stroke="#1f2328" stroke-width="2"/>')
        out.append(f'<text x="{left + bar_w + 14}" y="{y + 18}" font-size="12" fill="#1f2328">'
                   f'{v["success"]}/{v["n"]}  ({lo:.2f}-{hi:.2f})</text>')
        tw = 90 * v["tokens"] / max_tok
        out.append(f'<rect x="{left + bar_w + 14}" y="{y + 25}" width="{tw:.1f}" height="6" rx="2" fill="{COLORS[n]}" '
                   'opacity="0.55"/>')
        out.append(f'<text x="{left + bar_w + 20 + tw:.1f}" y="{y + 31}" font-size="10" fill="#57606a">'
                   f'{v["tokens"]:,} tokens</text>')
    out.append(f'<text x="24" y="{h - 16}" font-size="11" fill="#57606a">Scripted stand-in model: the numbers '
               'show the harness and the workflow shapes, not model quality.</text>')
    out.append("</svg>")
    return "\n".join(out) + "\n"


def main(dest: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        s = Store(tmp)
        ws, uid, _ = s.bootstrap("demo")
        result = evaluate(s, ws, uid, "scripted", "dev")
        s.close()
    Path(dest).write_text(chart(result))
    print(f"wrote {dest}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "docs/eval-dev.svg")
