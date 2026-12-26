"""Present the registered data without deriving new accounting amounts."""
from django import template

from .treasury_extras import money, money_acct

register = template.Library()


@register.filter
def column_span(width):
    try:
        return max(1, min(12, int(width)))
    except (TypeError, ValueError):
        return 12


@register.simple_tag
def report_number(value, column, accounting=False):
    # A count has no fractional part. Don't round currency to the nearest
    # whole unit just because a management summary is narrow.
    formatter = money_acct if accounting else money
    if column.fmt == "count":
        return formatter(value, 0)
    if column.fmt == "percent":
        return formatter(value, column.places) + "%"
    return formatter(value)


@register.filter
def chart_table(chart):
    """Accessible alternative for the standard Chart.js categorical series."""
    data = (chart or {}).get("data", {})
    series = [s for s in data.get("datasets", [])
              if not s.get("hidden") and s.get("backgroundColor") != "rgba(0,0,0,0)"]
    if not series or not data.get("labels"):
        return None
    rows = []
    for i, label in enumerate(data["labels"]):
        values = []
        for dataset in series:
            points = dataset.get("data", [])
            point = points[i] if i < len(points) else None
            if isinstance(point, dict):
                point = point.get("y")
            values.append(point)
        rows.append((label, values))
    return {"heads": [s.get("label") or "Value" for s in series], "rows": rows}
