const {test} = require('node:test');
const assert = require('node:assert/strict');
const {JSDOM} = require('jsdom');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');

function page(t, markup, file = 'registers') {
  const dom = new JSDOM(markup, {runScripts: 'outside-only'});
  t.after(() => dom.window.close());
  dom.window.eval(readFileSync(join(__dirname, '../../static/js/', file + '.js'), 'utf8'));
  return dom.window;
}
const entries = `<div class="table-wrap"><table class="ledger" data-register data-find-rows>
  <thead><tr><th data-order="text">Member</th><th data-order="amount">Paid</th></tr></thead>
  <tbody>
    <tr><td>Ada</td><td data-value="10000000000000000.02">10,000,000,000,000,000</td></tr>
    <tr><td>Ali</td><td data-value="10000000000000000.01">10,000,000,000,000,000</td></tr>
    <tr><td>Joe</td><td data-value="-77.02">(77.02)</td></tr>
    <tr><td>Joy</td><td data-value="-77.2">(77.20)</td></tr>
  </tbody></table></div>`;

test('sort uses exact decimals and returns to server order on the third click', t => {
  const {document} = page(t, entries);
  const names = () => [...document.querySelectorAll('tbody tr')].map(r => r.cells[0].textContent);
  const button = document.querySelector('th[data-order=amount] button');
  const initial = names();
  button.click();
  assert.deepEqual(names(), ['Joy', 'Joe', 'Ali', 'Ada']);
  assert.equal(button.parentNode.getAttribute('aria-sort'), 'ascending');
  button.click();
  assert.deepEqual(names(), ['Ada', 'Ali', 'Joe', 'Joy']);
  button.click();
  assert.deepEqual(names(), initial);
  assert.equal(document.querySelector('[aria-sort]'), null);
});

test('table search is scoped, reversible and survives an HTMX refresh', t => {
  const {document, Event, KeyboardEvent} = page(t, entries);
  const input = document.querySelector('input');
  input.value = 'jo';
  input.dispatchEvent(new Event('input'));
  assert.equal(document.querySelectorAll('tr[hidden]').length, 2);
  input.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'}));
  assert.equal(document.querySelectorAll('tr[hidden]').length, 0);
  document.body.dispatchEvent(new Event('htmx:afterSwap', {bubbles:true}));
  assert.equal(document.querySelectorAll('.register-tools').length, 1);
  assert.equal(document.querySelector('.table-wrap').tabIndex, 0);
});

test('accounting order, grouped rows, inputs and totals are left alone', t => {
  for (const html of [
    entries.replace('data-register', ''),
    entries.replace('<td>Ada', '<td colspan="2">Ada'),
    entries.replace('Ada', '<input>'),
    entries.replace('</tbody>', '</tbody><tfoot><tr><td>Total</td></tr></tfoot>')
  ]) {
    assert.equal(page(t, html).document.querySelector('.register-sort'), null);
  }
});

test('member search keeps the visible label and ignores a stale response', async t => {
  const win = page(t, '<label for="who">Member</label><select id="who"></select>', 'member-search');
  const doc = win.document;
  const waiting = {};
  win.setTimeout = fn => fn();
  win.fetch = url => new Promise(resolve => { waiting[url] = name => resolve({
    ok:true, json: () => ({results:[{id:1, name}]})
  }); });
  win.MemberSearch.enhance({selectId:'who', searchUrl:'/find'});
  const input = doc.querySelector('[role=combobox]');
  assert.equal(doc.querySelector('label').control, input);
  for (const q of ['Al','Bo']) {
    input.value=q;
    input.dispatchEvent(new win.Event('input'));
  }
  waiting['/find?q=Bo']('Bob');
  await new Promise(setImmediate);
  waiting['/find?q=Al']('Alice');
  await new Promise(setImmediate);
  assert.equal(doc.querySelector('[role=option]').textContent, 'Bob');
  assert.equal(input.getAttribute('aria-expanded'), 'true');
  input.dispatchEvent(new win.KeyboardEvent('keydown', {key:'Escape'}));
  assert.equal(input.getAttribute('aria-expanded'), 'false');
});

test('admin split fields and added inline controls inherit their visible prompts', t => {
  const {document, CustomEvent} = page(t, `
    <div class="flex-container"><label>Posted:</label><p class="datetime">
      Date: <input id="posted-date"><br>Time: <input id="posted-time">
    </p></div>
    <div class="tabular"><table><thead><tr><th>Fund</th><th>Value</th></tr></thead>
      <tbody><tr class="empty-form"><td><select></select></td>
      <td><input aria-label="Amount in KES"></td></tr></tbody>
    </table></div>`, 'admin-fields');
  const name = field => field.getAttribute('aria-label');
  assert.equal(name(document.getElementById('posted-date')), 'Posted: Date');
  assert.equal(name(document.getElementById('posted-time')), 'Posted: Time');
  const template = document.querySelector('.empty-form');
  const row = template.cloneNode(true);
  row.className = 'form-row';
  template.before(row);
  row.dispatchEvent(new CustomEvent('formset:added', {bubbles:true}));
  assert.equal(name(template.querySelector('select')), null);
  assert.equal(name(row.querySelector('select')), 'Fund');
  assert.equal(name(row.querySelector('input')), 'Amount in KES');
});
