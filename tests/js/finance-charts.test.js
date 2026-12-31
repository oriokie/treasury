const {test} = require("node:test");
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {JSDOM} = require("jsdom");

const asset = file => readFileSync(join(__dirname, "../../static/", file), "utf8");
const source = asset("js/finance-charts.js");

test("all chart presets use distinct solid colours on both surfaces", () => {
  const css = asset("css/chart-palette.css");
  for (const mode of ["day", "night"]) {
    const colours = Array.from(css.matchAll(new RegExp("--"+mode+"-\\d+:(#[a-f0-9]{6})", "g")), m=>m[1]);
    assert.equal(colours.length, 36);
    for (let i=0; i<36; i+=12) assert.equal(new Set(colours.slice(i,i+12)).size, 12);
  }
});

test("changing theme repaints series, categories and text without duplicating tables", async t => {
  const dom = new JSDOM(["period", "funds", "mix"].map(id =>
    '<div><canvas id="'+id+'" aria-label="'+id+'"></canvas></div>').join(""), {runScripts:"outside-only"});
  t.after(()=>dom.window.close());
  const w = dom.window;
  w.matchMedia = () => ({matches:false, addEventListener(){}});
  const charts = {};
  w.Chart = class {
    constructor(canvas, options) { Object.assign(this, options); charts[canvas.id]=this; }
    update(mode) { this.painted=true; this.mode=mode; }
  };
  const root = w.document.documentElement;
  root.style.setProperty("--chart-1","#00589b");
  root.style.setProperty("--chart-3","#b34800");
  w.eval(source);
  const api = w.financeCharts("KSh");
  api.plot("period", ["May"], [{label:"Receipts",data:[6]}, {label:"Expenses",data:[9],colourIndex:2}]);
  const labels = Array.from({length:14},(_,i)=>"Fund "+i);
  const values = labels.map((_,i)=>i+1);
  api.plot("funds",labels,[{label:"Amount",data:values}],"horizontal");
  api.ring("mix",labels,values);
  const fills = () => Array.from(charts.period.data.datasets, d=>d.backgroundColor);
  assert.deepEqual(fills(), ["#00589b","#b34800"]);
  for (const id of ["funds","mix"]) assert.equal(new Set(charts[id].data.datasets[0].backgroundColor).size,14);
  root.style.setProperty("--chart-1","#59bfff");
  root.style.setProperty("--chart-3","#ff9b4b");
  root.style.setProperty("--ink-soft","#eee");
  root.dataset.theme = "dark";
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(fills(),["#59bfff","#ff9b4b"]);
  assert.equal(charts.mix.options.plugins.legend.labels.color, "#eee");
  assert.equal(charts.period.options.scales.y.ticks.color, "#eee");
  assert.ok(charts.funds.painted);
  assert.equal(charts.funds.mode,undefined);
  assert.equal(w.document.querySelectorAll(".fin-values").length,3);
});
