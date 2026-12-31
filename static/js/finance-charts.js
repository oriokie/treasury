/* Chart and keyboard-readable data share the same server series. Keep the
   values available even when Chart.js is unavailable or animations are off. */
function financeCharts(currency) {
  const root = document.documentElement;
  const charts = [];
  const dark = window.matchMedia("(prefers-color-scheme: dark)");
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");

  function appearance() {
    const css = getComputedStyle(root);
    const token = name => css.getPropertyValue("--" + name).trim();
    const night = root.dataset.theme === "dark" || (root.dataset.theme === "system" && dark.matches);
    const colour = i => token("chart-" + (i + 1)) ||
      "hsl(" + ((i * 137.508) % 360).toFixed(2) + ", 65%, " + (night ? "70%" : "36%") + ")";
    return {colour, text:token("ink-soft"), grid:token("line"), paper:token("paper"),
      motionOff:root.dataset.motion === "reduced" || reduced.matches,
      contrast:root.dataset.contrast === "high"};
  }

  function refresh() {
    const theme = appearance();
    for (const entry of charts) entry.repaint(theme);
  }
  dark.addEventListener("change", refresh);
  reduced.addEventListener("change", refresh);
  new MutationObserver(refresh).observe(root, {attributes:true,
    attributeFilter:["data-theme", "data-palette", "data-motion", "data-contrast"]});

  const amounts = new Intl.NumberFormat(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const ticks = new Intl.NumberFormat(undefined, { notation: "compact", maximumSignificantDigits: 4 });
  function valuesTable(canvas, labels, series) {
    const details = document.createElement("details");
    details.className = "fin-values";
    const summary = document.createElement("summary");
    summary.textContent = "View figures";
    summary.setAttribute("aria-label", "View figures for " + canvas.getAttribute("aria-label"));
    const table = document.createElement("table");
    const thead = table.createTHead().insertRow();
    function heading(row, scope, text) {
      const th = document.createElement("th");
      th.scope = scope;
      th.textContent = text;
      row.append(th);
    }
    heading(thead, "col", currency);
    for (const column of series) heading(thead, "col", column.label);
    const body = table.createTBody();
    labels.forEach((name, index) => {
      const row = body.insertRow();
      heading(row, "row", name);
      for (const column of series) row.insertCell().textContent = amounts.format(column.data[index]);
    });
    details.append(summary, table);
    canvas.parentElement.after(details);
    return details;
  }

  function plot(id, labels, series, kind = "bar") {
    const canvas = document.getElementById(id);
    if (!canvas) return;
    const box = canvas.parentElement;
    const values = labels.length ? valuesTable(canvas, labels, series) : null;
    if (!labels.length || !series.some(s => s.data.some(v => Number(v) !== 0))) {
      const empty = document.createElement("div");
      empty.className = "chart-empty";
      empty.textContent = "No amounts to display";
      box.replaceWith(empty);
      return;
    }
    if (!window.Chart) {
      box.hidden = true;
      values.open = true;
      return;
    }
    const ring = kind === "doughnut";
    const horizontal = kind === "horizontal";
    const theme = appearance();
    const numberAxis = { beginAtZero: true, grid: { color: theme.grid },
      ticks: { color:theme.text, maxTicksLimit: 5, callback: value => ticks.format(value) } };
    const names = { grid: { display: false }, ticks: { color:theme.text, maxRotation: 0 } };
    if (horizontal) {
      names.ticks.callback = function(value) {
        const name = this.getLabelForValue(value);
        const limit = this.chart.width < 370 ? 14 : 22;
        return name.length > limit ? name.slice(0, limit - 1) + "…" : name;
      };
    }
    const categorical = ring || (horizontal && series.length === 1);
    function style(i, theme) {
      const fill = categorical ? labels.map((_, index) => theme.colour(index)) :
        theme.colour(series[i].colourIndex ?? i);
      return {backgroundColor:fill, borderColor:ring ? theme.paper : fill,
        borderWidth:ring || kind === "line" ? 2 : theme.contrast ? 1 : 0};
    }
    const datasets = series.map(({label, data}, i) => ({
      label, data, ...style(i, theme), borderRadius:3, maxBarThickness:22, pointRadius:2
    }));
    const chart = new Chart(canvas, {
      type: horizontal ? "bar" : kind, data: { labels, datasets },
      options: {
        color:theme.text, font:{family:getComputedStyle(document.body).fontFamily},
        responsive: true, maintainAspectRatio: false, animation: theme.motionOff ? false : {duration: 220},
        indexAxis: horizontal ? "y" : "x",
        ...(ring ? {cutout: "66%"} : {scales: horizontal ? {x:numberAxis, y:names} : {x:names, y:numberAxis}}),
        plugins: {
          legend: { display: ring || series.length > 1, position: "bottom",
            labels: { color:theme.text, usePointStyle: true, pointStyle: "circle", boxWidth: 8, boxHeight: 8, padding: 12 } },
          tooltip: { callbacks: { label: item => (ring ? item.label : item.dataset.label) + " · " +
            currency + " " + amounts.format(item.raw) } }
        }
      }
    });
    charts.push({repaint(next) {
      chart.data.datasets.forEach((dataset, i) => Object.assign(dataset, style(i, next)));
      const options = chart.options;
      options.color = next.text;
      options.plugins.legend.labels.color = next.text;
      if (!ring) {
        for (const axis of [options.scales.x, options.scales.y]) {
          axis.ticks.color = next.text;
          axis.grid.color = next.grid;
        }
      }
      options.animation = next.motionOff ? false : {duration:220};
      // Run the normal update so Chart.js also refreshes shared bar and point styles.
      chart.update();
    }});
  }

  return { plot, ring: (id, labels, data) => plot(id, labels, [{label:"Amount", data}], "doughnut") };
}
