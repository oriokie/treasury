const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {JSDOM} = require('jsdom');
const script = readFileSync(join(__dirname, '../../static/js/preferences.js'), 'utf8');

function render(t) {
  const dom = new JSDOM(`
    <div class="pref-tabs"><button class="pt" data-pane="a"></button>
      <button class="pt" data-pane="b"></button></div>
    <form id="prefForm"><section class="pref-pane" data-pane="a"></section>
      <section class="pref-pane" data-pane="b" hidden>
        <div id="widgetPosition"></div><ul id="widgetList">
        <li class="wl-item" data-key="income"><span class="wl-label">Income</span>
          <input class="wl-vis" type="checkbox" checked><button type="button" data-move="down">↓</button></li>
        <li class="wl-item" data-key="funds"><input class="wl-vis" type="checkbox"></li></ul>
      </section></form>`, {runScripts: 'outside-only'});
  t.after(() => dom.window.close());
  const requests = [];
  dom.window.fetch = async (url, {body}) => {
    requests.push(Object.fromEntries(body));
    return {ok: true, json: async () => ({ok: true})};
  };
  dom.window.eval(script);
  return {window: dom.window, document: dom.window.document, requests};
}

test('preferences tabs wrap focus, selection and panels together', t => {
  const {window, document, requests} = render(t);
  const [first, second] = document.querySelectorAll('.pt');
  first.dispatchEvent(new window.KeyboardEvent('keydown', {key: 'ArrowLeft'}));
  assert.equal(document.activeElement, second);
  assert.equal(second.getAttribute('aria-selected'), 'true');
  assert.equal(first.tabIndex, -1);
  assert.equal(document.querySelector('.pref-pane[data-pane=b]').hidden, false);
  second.dispatchEvent(new window.KeyboardEvent('keydown', {key: 'Home'}));
  assert.equal(document.activeElement, first);
  assert.equal(requests.length, 0);
});

test('moving widgets without dragging saves order and preserves visibility', t => {
  const {document, requests} = render(t);
  document.querySelectorAll(".pt")[1].click();
  const button = document.querySelector('[data-move]');
  button.click();
  assert.equal(document.activeElement, button);
  assert.equal(requests[0].key, 'dashboard_widgets');
  assert.deepEqual(JSON.parse(requests[0].value), [
    {key: 'funds', visible: false}, {key: 'income', visible: true}
  ]);
  assert.match(document.querySelector('#widgetPosition').textContent, /Income moved to 2 of 2/);
  button.click();
  assert.equal(requests.length, 1);
});
