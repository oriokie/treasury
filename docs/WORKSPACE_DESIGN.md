# Treasury workspace design system

Use the shared CSS in `static/css/app.css` and the Django includes listed below. The reporting engine has a separate [component catalogue](COMPONENT_LIBRARY.md) for report content. The rules here cover the interactive application.

## Visual language

| Use | Token or rule | Default |
| --- | --- | --- |
| Canvas, raised surface, table header | `--parchment`, `--paper`, `--paper-2` | #f3f6f5, #fff, #f6f9f8 |
| Titles, body, secondary text | `--ink`, `--ink-soft`, `--muted` | #152e2b, #354f49, #536862 |
| Primary control, links | `--forest`, `--forest-ink` | #146451, theme-aware link |
| Section marker | `--brass-ink` | #815310 |
| Field border and keyboard outline | `--field-line`, `--focus` | #798e87, #145da0 |
| Critical, caution, information | `--danger`, `--amber`, `--blue` | Pair each with its soft background and a text label |
| Spacing | `--space-1` to `--space-6` | .25 to 1.5 rem in .25 rem steps |
| Corners | `--radius-sm`, `--radius`, `--radius-lg` | 7, 10, 14 px before preferences |
| Controls | `--control`, `--control-sm`, `--control-xs` | 40, 34, 28 px on desktop |

Use system UI for the body by default. Alternate fonts remain available in Appearance. A user can choose heading and figure faces, turn off stripes or sticky headers and change contrast, density, motion, corner radius and layout width. Use the semantic foreground tokens on tinted surfaces so dark and system themes inherit readable colours. Check custom accent choices on light and dark backgrounds. Use one line icon per action, an accessible name for icon-only controls and text for financial decisions.

## Components in use

| Task | Reusable building block | Interaction |
| --- | --- | --- |
| Page title | `ui/page_header.html` with title and subtitle, or `.rpt-mast` | One h1. Put exports in `.no-print` and keep the title visible in print. |
| Financial summary | `ui/stat.html` with label, formatted value, prefix, foot and optional href | Link to the underlying register when permission permits. Do not recalculate a balance in the browser. |
| Group | `.card > .hd + .bd`, `.panel`, `.grid.cols-2` | Choose a single surface per section. Use flat panels for supporting content. |
| Filters | `.filters` with `.f`, `.field`, `.field--select` or `ui/period_selector.html` | Label every control, preserve the query on pagination and submit GET forms explicitly. |
| Form | `partials/form_fields.html` within `.form-grid` | Retain hidden inputs and field IDs. Surface non-field errors before the inputs and link field errors to the relevant controls. |
| Action | `.btn`, `.btn-ghost`, `.btn-danger`, `.btn-row` | One primary verb. Use anchors for navigation and buttons for actions. Always set button type in a form. |
| Register | `.table-wrap > table.ledger`, `.num`, `.mono`, `partials/pagination.html` | Column scope, right-aligned tabular figures, units in context, subtotals in tfoot. Preserve accounting order. |
| Feedback | `.flash.success`, `.flash.info`, `.flash.warning`, `.flash.error`, `.pill` | Give the outcome in words. Keep blocking feedback available until resolved. Distinguish zero, unavailable and no records. |
| No matches | `ui/empty.html` with title, hint, optional href and action | Give a safe, permission-checked next step. |
| Contextual help | `ui/help.html` with label and hint | Use an inline disclosure for text that would otherwise depend on hover. Keep required instructions visible. |
| Dialog | native `dialog`, named with `aria-labelledby` | Call showModal(), provide Cancel, let Escape close and return focus to the trigger. Give destructive actions a specific verb. |
| Tabs and toggles | `.pref-tabs`, `.pref-pane`, `ui/pref_toggle.html` | Arrow keys and Home/End navigate tabs. Buttons also reorder dashboard widgets without dragging. |

## Template examples

```django
{% include "ui/page_header.html" with title="Receipts" subtitle=period_label only %}
{% include "ui/stat.html" with label="Received" prefix=CURRENCY value=formatted_total foot=period_label only %}
{% if not receipts %}
  {% include "ui/empty.html" with title="No receipts in this period" hint="Choose a wider date range." only %}
{% endif %}
```

Pass server-formatted, permission-checked values. Keep full precision in the accounting layer. Show the currency and period close to a number. Avoid coercing missing values to zero. Use built-in Django escaping and ordinary template blocks for actions.

## Acceptance checks

- Resize at 1440, 820, 390 and 320 CSS pixels. Wide registers may scroll within their labelled region. The whole page should fit.
- Traverse by keyboard, including Escape, cancelled submits, visible focus, invalid fields and changes to saved preferences. Check the reduced-motion and high-contrast options.
- Compare totals, ordering, exports and available actions with the same role and date range. Inspect dark mode, print and a long church name.
- Run `python manage.py test core.test_component_ui core.test_preferences core.test_display_prefs core.test_site_ui_sweep` and the Node tests in `tests/js`.
