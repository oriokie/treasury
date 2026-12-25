const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

test("journal preview validates whole cents, accounts and one side per line", () => {
  const template = readFileSync(path.resolve(__dirname,
    "../../templates/ledger/manual_journal.html"), "utf8");
  // Repeat the Django template's one row for three example lines.
  const html = template.replace(/{% for i in "12345" %}([\s\S]+?<\/tr>){% endfor %}/,
    (_, row) => row.repeat(3));
  const { window } = new JSDOM(html, { runScripts: "outside-only" });
  const doc = window.document;
  window.eval(doc.querySelector("script").textContent);
  const button = doc.getElementById("postBtn");
  const edit = (index, field, value) => {
    const input = doc.querySelectorAll('[name="' + field + '"]')[index];
    input.value = value;
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
  };
  assert.ok(button.disabled);
  for (const select of doc.querySelectorAll('[name="account"]')) select.selectedIndex = 1;
  for (const [value, opposite] of [["12x", "12"], ["12.001", "12"], ["1,200", "1200"],
    ["-12", "12"], ["1000000000000", "1000000000000"]]) {
    edit(1, "credit", opposite);
    edit(0, "debit", value);
    assert.ok(button.disabled, value);
    assert.doesNotMatch(doc.getElementById("balMsg").textContent, /✓/);
  }
  edit(0, "debit", "0.10");
  edit(1, "credit", "0.30");
  edit(2, "debit", "0.20");
  assert.equal(doc.getElementById("totDr").textContent, "0.30");
  assert.equal(button.disabled, false);
  edit(1, "debit", "0.10");
  edit(1, "credit", "0.40");
  assert.ok(button.disabled);
  edit(1, "debit", "");
  edit(1, "credit", "0.30");
  edit(2, "account", "");
  assert.ok(button.disabled);
  window.close();
});
