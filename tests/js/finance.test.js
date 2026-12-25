const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

const source = name => readFileSync(path.resolve(__dirname, "../..", name), "utf8");
const screens = [
  ["giving/transaction_list", "txbulk", ".txchk", "reverse"],
  ["cashbook/list", "bulkform", ".rowchk", "approve"],
  ["cashbook/expense_detail", "expenseDecision", null, "second_approve"]
];

for (const [template, id, select, action] of screens) {
  test(id + " requires an explicit action button and confirmation", () => {
    const html = source("templates/" + template + ".html");
    const { window } = new JSDOM(html, { runScripts: "outside-only" });
    const doc = window.document;
    const form = doc.getElementById(id);
    const button = Array.from(form.elements).find(el => el.name === "action" && el.value === action);
    const script = Array.from(doc.scripts).find(el => el.textContent.includes(id));
    if (select) {
      const checkbox = doc.querySelector(select);
      checkbox.dataset.amount = "120.05";
      checkbox.dataset.status = "PENDING";
      checkbox.checked = true;
      assert.equal(checkbox.form, form);
    }
    window.eval(source("static/js/finance-amounts.js") + "\n" + script.textContent);
    const submit = submitter => form.dispatchEvent(new window.SubmitEvent("submit", {
      bubbles: true, cancelable: true, submitter
    }));
    const prompts = [];
    let proceed = false;
    window.confirm = message => { prompts.push(message); return proceed; };
    assert.equal(button.disabled, false);
    button.focus();
    assert.equal(submit(null), false);
    const unknown = doc.createElement("button");
    unknown.name = "action";
    unknown.value = "unknown";
    form.appendChild(unknown);
    assert.equal(submit(unknown), false);
    assert.equal(prompts.length, 0);
    assert.equal(submit(button), false);
    assert.equal(prompts.length, 1);
    if (select) assert.match(prompts[0], /120\.05/);
    proceed = true;
    assert.equal(submit(button), true);
    assert.equal(prompts.length, 2);
    const posted = new window.FormData(form, button);
    assert.equal(posted.get("action"), action);
    if (select) assert.deepEqual(Array.from(posted.getAll("ids")), [doc.querySelector(select).value]);
    window.close();
  });
}
