"""Self-contained HTML report of a sweep: settings, limits, chart, transitions."""

import datetime
import html

RECEIVER_LABELS = {"1x": "1×", "8x": "8×", "16x": "16×", "16x+S": "16× + start check"}
LINES = [  # (receiver, value, label, color, dash)
    ("1x", "correct", "bytes correct (all receivers)", "#0b63ce", ""),
    ("16x", "quiet", "correct without noise, 16×", "#c98a00", "6 4"),
    ("8x", "quiet", "correct without noise, 8×", "#d9480f", "2 4"),
]


def _pct(value) -> str:
    return "–" if value is None else f"{value:+.3f} %"


def chart_svg(steps: list[dict], width: int = 860, height: int = 300) -> str:
    """Share of bytes over the clock deviation, one line per entry in LINES."""
    if not steps:
        return ""
    left, right, top, bottom = 54, 16, 14, 40
    xs = [s["deviation_pct"] for s in steps]
    x0, x1 = min(xs), max(xs)
    if x0 == x1:
        x0, x1 = x0 - 1, x1 + 1
    x = lambda d: left + (d - x0) / (x1 - x0) * (width - left - right)
    y = lambda v: top + (1 - v) * (height - top - bottom)
    out = [f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" aria-label="Bytes over clock deviation">']
    for v in (0, 0.25, 0.5, 0.75, 1):
        out.append(f'<line x1="{left}" y1="{y(v):.1f}" x2="{width - right}" y2="{y(v):.1f}" stroke="#dde2e8"/>')
        out.append(f'<text x="{left - 8}" y="{y(v) + 4:.1f}" text-anchor="end" font-size="11" fill="#5b6672">{v * 100:.0f} %</text>')
    for tick in _ticks(x0, x1):
        out.append(f'<text x="{x(tick):.1f}" y="{height - bottom + 18}" text-anchor="middle" font-size="11" fill="#5b6672">{tick:+g}</text>')
    out.append(f'<text x="{(left + width - right) / 2:.0f}" y="{height - 6}" text-anchor="middle" font-size="11" fill="#5b6672">transmitter clock deviation [%]</text>')
    for receiver, key, _, color, dash in LINES:
        points = " ".join(f"{x(s['deviation_pct']):.1f},{y(s['receivers'][receiver][key]):.1f}" for s in steps)
        out.append(f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="2" stroke-dasharray="{dash}"/>')
    out.append("</svg>")
    return "\n".join(out)


def _ticks(x0: float, x1: float) -> list[float]:
    span = x1 - x0
    step = next(s for s in (0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50) if span / s <= 10)
    first = -(-x0 // step) * step
    return [round(first + i * step, 6) for i in range(int((x1 - first) / step) + 1)]


def transitions(steps: list[dict]) -> list[dict]:
    """Steps where a receiver's result changes, plus the first and the last step."""
    key = lambda s: tuple((r["clean_runs"], r["noisy_runs"], r["framing_errors"]) for r in s["receivers"].values())
    out = []
    for i, step in enumerate(steps):
        if i == 0 or i == len(steps) - 1 or key(step) != key(steps[i - 1]):
            out.append(step)
    return out


def render(status: dict, settings_text: str) -> str:
    steps, limits = status["steps"], status["limits"]
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    limit_rows = "".join(
        f"<tr><td>{RECEIVER_LABELS[name]}</td><td>{_pct(l['wrong_below'])}</td><td>{_pct(l['wrong_above'])}</td>"
        f"<td>{_pct(l['noise_below'])}</td><td>{_pct(l['noise_above'])}</td></tr>"
        for name, l in limits.items())
    rows = []
    for s in transitions(steps):
        cells = "".join(
            f"<td>{r['clean_runs']}/{s['runs']}</td><td>{r['noisy_runs']}</td><td>{r['framing_errors']}</td>"
            for r in s["receivers"].values())
        rows.append(f"<tr><td>{s['deviation_pct']:+g} %</td><td>{_pct(s['measured_pct'])}</td>{cells}</tr>")
    head = "".join(f'<th colspan="3">{RECEIVER_LABELS[n]}</th>' for n in limits)
    sub = "<th>clean</th><th>NE runs</th><th>FE</th>" * len(limits)
    legend = " · ".join(f'<span style="color:{c}">■</span> {html.escape(label)}' for _, _, label, c, _ in LINES)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>protocol-bench sweep {now}</title>
<style>
body {{ font: 14px/1.5 system-ui, sans-serif; color: #1a2027; max-width: 980px; margin: 32px auto; padding: 0 20px; }}
h1 {{ font-size: 22px; margin: 0 0 4px; }} h2 {{ font-size: 16px; margin: 28px 0 8px; }}
.muted {{ color: #5b6672; }}
table {{ border-collapse: collapse; width: 100%; font-size: 13px; font-variant-numeric: tabular-nums; }}
th, td {{ text-align: left; padding: 5px 8px; border-bottom: 1px solid #dde2e8; white-space: nowrap; }}
th {{ color: #5b6672; font-weight: 600; }}
.scroll {{ overflow-x: auto; }}
</style></head><body>
<h1>protocol-bench sweep</h1>
<p class="muted">{now} · {html.escape(settings_text)} · {status['done_runs']} of {status['total_runs']} runs · {status['state']}</p>
<h2>Limits</h2>
<p class="muted">First deviation on each side of 0 % where a receiver reads a byte wrong, or flags noise on a correct byte.</p>
<table><tr><th>Receiver</th><th>wrong below</th><th>wrong above</th><th>noise below</th><th>noise above</th></tr>{limit_rows}</table>
<h2>Bytes over the clock deviation</h2>
{chart_svg(steps)}
<p class="muted">{legend}</p>
<h2>Where results change</h2>
<div class="scroll"><table><tr><th rowspan="2">Deviation</th><th rowspan="2">Measured</th>{head}</tr><tr>{sub}</tr>
{''.join(rows)}</table></div>
</body></html>
"""
