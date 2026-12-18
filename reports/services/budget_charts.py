"""Small server-drawn SVG charts for the budget document and review.

Drawn on the server so they print, export to Word and need no script. Each
mark carries a <title>, which browsers show as a tooltip on hover, and every
chart sits above a table of the same figures.

Colours: income #16805f, expenses #b07d2c (checked with the dataviz palette
validator: lightness, chroma, normal-vision and colour-blind separation pass).
"""
from decimal import Decimal
from django.utils.html import escape

INCOME = "#16805f"
EXPENSE = "#b07d2c"
INK = "#5b6660"
GRID = "#e6e0d2"


def _nice_max(v):
    v = float(v or 0)
    if v <= 0:
        return 1.0
    import math
    exp = 10 ** math.floor(math.log10(v))
    for m in (1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        if m * exp >= v:
            return m * exp
    return 10 * exp


def _short(v):
    v = float(v)
    a = abs(v)
    if a >= 1_000_000:
        s = f"{v / 1_000_000:.1f}M".replace(".0M", "M")
    elif a >= 1_000:
        s = f"{v / 1_000:.0f}k"
    else:
        s = f"{v:.0f}"
    return s


def _fmt(v):
    v = Decimal(v or 0)
    s = f"{abs(v):,.0f}"
    return f"({s})" if v < 0 else s


def month_bars_svg(cash, title="Projected income and expenses by month"):
    """Grouped bars: income and expenses for each month."""
    W, H, L, R, T, B = 760, 260, 56, 12, 34, 28
    pw, ph = W - L - R, H - T - B
    top = _nice_max(max([max(c["income"], c["expense"]) for c in cash] + [0]))
    slot = pw / 12
    bw = min(18, (slot - 10) / 2)
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title)}" '
           f'class="budget-chart" xmlns="http://www.w3.org/2000/svg" '
           f'style="width:100%;height:auto;font-family:inherit">']
    # legend
    out.append(f'<rect x="{L}" y="8" width="10" height="10" rx="2" fill="{INCOME}"/>'
               f'<text x="{L + 15}" y="17" font-size="11" fill="{INK}">Income</text>'
               f'<rect x="{L + 75}" y="8" width="10" height="10" rx="2" fill="{EXPENSE}"/>'
               f'<text x="{L + 90}" y="17" font-size="11" fill="{INK}">Expenses</text>')
    for k in range(5):
        v = top * k / 4
        y = T + ph - ph * k / 4
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{y:.1f}" y2="{y:.1f}" stroke="{GRID}" '
                   f'stroke-width="1"/><text x="{L - 6}" y="{y + 4:.1f}" font-size="10" '
                   f'text-anchor="end" fill="{INK}">{_short(v)}</text>')
    for i, c in enumerate(cash):
        cx = L + slot * i + slot / 2
        for j, (key, col) in enumerate((("income", INCOME), ("expense", EXPENSE))):
            v = float(c[key])
            h = ph * v / top if top else 0
            x = cx - bw - 1 + j * (bw + 2)
            y = T + ph - h
            label = "Income" if key == "income" else "Expenses"
            if h > 0:
                r = min(4, h / 2, bw / 2)
                out.append(
                    f'<path d="M{x:.1f},{T + ph:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} '
                    f'H{x + bw - r:.1f} Q{x + bw:.1f},{y:.1f} {x + bw:.1f},{y + r:.1f} V{T + ph:.1f} Z" '
                    f'fill="{col}"><title>{c["month"]} {label}: {_fmt(c[key])}</title></path>')
        out.append(f'<text x="{cx:.1f}" y="{H - 8}" font-size="11" text-anchor="middle" '
                   f'fill="{INK}">{c["month"]}</text>')
    out.append(f'<line x1="{L}" x2="{W - R}" y1="{T + ph}" y2="{T + ph}" stroke="{INK}" stroke-width="1"/>')
    out.append("</svg>")
    return "".join(out)


def position_line_svg(cash, opening, title="Month-end position, all funds together"):
    """One line: where all funds together stand at each month end."""
    W, H, L, R, T, B = 760, 200, 56, 12, 20, 28
    pw, ph = W - L - R, H - T - B
    vals = [float(opening)] + [float(c["closing"]) for c in cash]
    lo, hi = min(vals + [0]), max(vals + [0])
    hi_n = _nice_max(hi) if hi > 0 else 0
    lo_n = -_nice_max(-lo) if lo < 0 else 0
    span = (hi_n - lo_n) or 1

    def y(v):
        return T + ph - ph * (v - lo_n) / span

    slot = pw / 12
    xs = [L] + [L + slot * (i + 1) for i in range(12)]
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title)}" '
           f'class="budget-chart" xmlns="http://www.w3.org/2000/svg" '
           f'style="width:100%;height:auto;font-family:inherit">']
    for k in range(5):
        v = lo_n + span * k / 4
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="{GRID}"/>'
                   f'<text x="{L - 6}" y="{y(v) + 4:.1f}" font-size="10" text-anchor="end" '
                   f'fill="{INK}">{_short(v)}</text>')
    if lo_n < 0:
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{y(0):.1f}" y2="{y(0):.1f}" stroke="{INK}"/>')
    pts = " ".join(f"{xs[i]:.1f},{y(v):.1f}" for i, v in enumerate(vals))
    out.append(f'<polyline points="{pts}" fill="none" stroke="{INCOME}" stroke-width="2"/>')
    labels = ["1 Jan"] + [c["month"] for c in cash]
    for i, v in enumerate(vals):
        col = "#a23b32" if v < 0 else INCOME
        out.append(f'<circle cx="{xs[i]:.1f}" cy="{y(v):.1f}" r="4" fill="{col}" stroke="#fff" '
                   f'stroke-width="2"><title>{labels[i]}: {_fmt(v)}</title></circle>')
    for i, c in enumerate(cash):
        out.append(f'<text x="{xs[i + 1]:.1f}" y="{H - 8}" font-size="11" text-anchor="middle" '
                   f'fill="{INK}">{c["month"]}</text>')
    out.append("</svg>")
    return "".join(out)
