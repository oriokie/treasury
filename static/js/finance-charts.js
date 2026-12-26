/* Chart and keyboard-readable data share the same server series. Keep the
   values available even when Chart.js is unavailable or animations are off. */
function financeCharts(currency) {
  const css = getComputedStyle(document.documentElement);
  const token = name => css.getPropertyValue("--" + name).trim();
  const palette = ["forest-ink", "brass", "danger"].map(token);
  const categories = ["forest-ink", "brass", "blue", "muted", "amber", "forest-2"].map(token);
  const amounts = new Intl.NumberFormat(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const ticks = new Intl.NumberFormat(undefined, { notation: "compact", maximumSignificantDigits: 4 });
  const motionOff = document.documentElement.dataset.motion === "reduced" ||
                    window.matchMedia("(prefers-reduced-motion: reduce)").matches;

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
    const numberAxis = { beginAtZero: true, grid: { color: token("line") },
      ticks: { maxTicksLimit: 5, callback: value => ticks.format(value) } };
    const names = { grid: { display: false }, ticks: { maxRotation: 0 } };
    if (horizontal) {
      names.ticks.callback = function(value) {
        const name = this.getLabelForValue(value);
        const limit = this.chart.width < 370 ? 14 : 22;
        return name.length > limit ? name.slice(0, limit - 1) + "…" : name;
      };
    }
    const datasets = series.map((column, i) => ({
      backgroundColor: ring ? categories : palette[i], borderColor: ring ? token("paper") : palette[i],
      borderWidth: kind === "bar" || horizontal ? 0 : 2, borderRadius: 3, maxBarThickness: 22,
      pointRadius: 2, ...column
    }));
    const text = token("muted");
    Chart.defaults.color = text;
    Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
    new Chart(canvas, {
      type: horizontal ? "bar" : kind, data: { labels, datasets },
      options: {
        responsive: true, maintainAspectRatio: false, animation: motionOff ? false : {duration: 220},
        indexAxis: horizontal ? "y" : "x",
        ...(ring ? {cutout: "66%"} : {scales: horizontal ? {x:numberAxis, y:names} : {x:names, y:numberAxis}}),
        plugins: {
          legend: { display: ring || series.length > 1, position: "bottom",
            labels: { usePointStyle: true, pointStyle: "circle", boxWidth: 8, boxHeight: 8, padding: 12 } },
          tooltip: { callbacks: { label: item => (ring ? item.label : item.dataset.label) + " · " +
            currency + " " + amounts.format(item.raw) } }
        }
      }
    });
  }

  return { plot, ring: (id, labels, data) => plot(id, labels, [{label:"Amount", data}], "doughnut") };
}
