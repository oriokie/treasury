const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

function register(t) {
  const { window } = new JSDOM(`
    <a data-pc-toggle aria-controls="pc-count" hidden>Check cash count</a>
    <section id="pc-count" data-balance="1234.05" data-currency="KSh" hidden>
      <input id="pc-actual" type="number" min="0" step=".01">
      <output id="pc-difference"></output><button data-pc-close></button>
    </section>
    <a data-pc-toggle aria-controls="deposit">Deposit</a>
    <section id="deposit">
      <form class="pc-entry" data-direction="-1" data-today="2026-06-12">
        <input name="date" type="date" value="2026-06-12">
        <input name="amount" type="number" min=".01" step=".01">
        <output></output><button data-pc-close type="button"></button>
      </form>
    </section>
    <form data-pc-delete="Delete this deposit?"></form>
  `, { runScripts: "outside-only" });
  t.after(() => window.close());
  window.HTMLElement.prototype.scrollIntoView = () => {};
  window.eval(readFileSync(path.resolve(__dirname, "../../static/js/petty-cash.js"), "utf8"));
  const find = selector => window.document.querySelector(selector);
  function enter(selector, value) {
    const input = find(selector);
    input.value = value;
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
  }
  return { window, find, enter };
}

test("cash count compares cents, rejects invalid amounts and never posts", t => {
  const { find, enter } = register(t);
  find("[aria-controls=pc-count]").click();
  assert.equal(find("#pc-count").hidden, false);
  assert.equal(find("#pc-actual").form, null);
  for (const [value, expected] of [
    ["1234.04", /Short by KSh 0\.01/], ["1234.06", /Over by KSh 0\.01/],
    ["1234.05", /matches/], ["1234.051", /two decimals/], ["", /^$/]
  ]) {
    enter("#pc-actual", value);
    assert.match(find("#pc-difference").textContent, expected);
  }
});

test("deposit preview uses today's balance only for today's entries", t => {
  const { find, enter } = register(t);
  find("[aria-controls=pc-count]").click();
  find("[aria-controls=deposit]").click();
  assert.equal(find("#pc-count").hidden, true);
  enter("[name=amount]", "0.15");
  assert.match(find("#deposit output").textContent, /1,233\.90/);
  enter("[name=date]", "2026-06-11");
  assert.equal(find("#deposit output").textContent, "");
  find("#deposit [data-pc-close]").click();
  assert.equal(find("#deposit").hidden, true);
});

test("cancelling a register deletion prevents submission", t => {
  const { window, find } = register(t);
  window.confirm = message => { assert.equal(message, "Delete this deposit?"); return false; };
  const event = new window.SubmitEvent("submit", { cancelable: true });
  assert.equal(find("[data-pc-delete]").dispatchEvent(event), false);
});
