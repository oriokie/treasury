const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {JSDOM} = require('jsdom');

const script = readFileSync(join(__dirname, '../../static/js/settings-order.js'), 'utf8');

function render(t, content) {
  const dom = new JSDOM('<form><div data-order-status></div>' + content + '</form>',
    {runScripts: 'outside-only'});
  t.after(() => dom.window.close());
  dom.window.eval(script);
  const doc = dom.window.document;
  return {
    find: selector => doc.querySelector(selector),
    values: key => new dom.window.FormData(doc.querySelector('form')).getAll(key),
    doc
  };
}

test('ordering preserves focus, submitted order and pinned boundaries', t => {
  const {find, values, doc} = render(t, `
    <div data-probe-result>Previous test result</div>
    <ol data-settings-order>
      <li data-key="loan" class="is-pinned"><input type="hidden" name="order" value="loan"></li>
      <li data-key="dev" data-label="Development"><input type="hidden" name="order" value="dev"></li>
      <li data-key="exact" data-label="Exact"><input type="hidden" name="order" value="exact">
        <button type="button" data-dir="up">Earlier</button></li>
    </ol>`);
  const button = find('button');
  button.click();
  assert.equal(doc.activeElement, button);
  assert.equal(button.getAttribute('aria-disabled'), 'true');
  assert.equal(find('[data-probe-result]').hidden, true);
  assert.match(find('[data-order-status]').textContent, /Exact moved to position 2 of 3/);
  button.click();
  assert.deepEqual(values('order'), ['loan', 'exact', 'dev']);
});

test('empty lists, accessibility labels and envelope columns update on each move', t => {
  const {find, values} = render(t, `
    <button data-save-columns>Save</button>
    <p id="chosen-empty" hidden></p>
    <p id="available-empty"></p>
    <ol data-settings-order>
      <li data-key="12" data-label="Tithe">
        <input type="hidden" name="columns" value="12">
        <span class="ci-move"></span>
        <button type="button" class="ci-drop">Remove</button>
      </li>
    </ol>
    <ul id="available"></ul>`);
  find('.ci-drop').click();
  assert.deepEqual(values('columns'), []);
  assert.equal(find('[data-save-columns]').disabled, true);
  assert.equal(find('#chosen-empty').hidden, false);
  assert.equal(find('.ci-add').getAttribute('aria-label'), 'Add Tithe');
  find('.ci-add').click();
  assert.deepEqual(values('columns'), ['12']);
  assert.equal(find('[data-save-columns]').disabled, false);
  assert.equal(find('#available-empty').hidden, false);
  assert.equal(find('.ci-drop').getAttribute('aria-label'), 'Remove Tithe');
});
