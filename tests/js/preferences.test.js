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

function liveEditor(t) {
  const dom = new JSDOM(`
    <div id="prefEditor" hidden>
      <form id="prefForm" data-url="/church/preferences/update/">
        <span id="prefStatus"></span><span id="prefError"></span>
        <div data-pref="theme"><button type="button" class="on" data-val="LIGHT">Light</button>
          <button type="button" data-val="DARK">Dark</button></div>
        <input type="color" id="accentCustom" value="#123456"><input id="accentHex" value="#123456">
        <button type="button" id="applyColour">Apply</button>
        <input type="checkbox" data-pref="toasts_enabled" checked>
        <input type="number" required min="5" max="200" data-pref="rows_per_page" value="25">
      </form>
    </div>
    <script type="application/json" id="initialPrefs">{"theme":"LIGHT","toasts_enabled":true,"rows_per_page":25}</script>`,
    {runScripts: 'outside-only'});
  t.after(() => dom.window.close());
  const {window} = dom;
  const requests = [];
  window.__prefs = {toasts: true};
  window.fetch = (url, {body}) => new Promise(resolve => {
    requests.push({url, payload: Object.fromEntries(body), respond: (ok, result = {}) => {
      resolve({ok, json: async () => ({ok, ...result})});
    }});
  });
  window.eval(script);
  return {window, get: selector => window.document.querySelector(selector), requests};
}

const flush = () => new Promise(resolve => setImmediate(resolve));

test('failed save restores the confirmed theme and reports a visible error', async t => {
  const {get, requests} = liveEditor(t);
  get('[data-val="DARK"]').click();
  assert.equal(get('html').dataset.theme, 'dark');
  assert.equal(requests[0].url, '/church/preferences/update/');
  requests[0].respond(false);
  await flush();
  assert.equal(get('html').dataset.theme, 'light');
  assert.equal(get('[data-val="LIGHT"]').getAttribute('aria-pressed'), 'true');
  assert.match(get('#prefError').textContent, /save/);
});

test('one save at a time prevents a late reply changing the latest choice', async t => {
  const {get, requests} = liveEditor(t);
  get('[data-val="DARK"]').click();
  get('[data-val="LIGHT"]').click();
  assert.equal(requests.length, 1);
  requests[0].respond(true, {values: {theme: 'DARK'}});
  await flush();
  assert.equal(get('html').dataset.theme, 'light');
  assert.equal(requests[1].payload.value, 'LIGHT');
  requests[1].respond(true);
  await flush();
  assert.equal(get('#prefStatus').textContent, 'Saved');
});

test('custom colour posts once and uses the same accessible fill as the server', async t => {
  const {get, requests} = liveEditor(t);
  get('#accentHex').value = '#ffffff';
  get('#applyColour').click();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].payload.key, 'accent_custom');
  requests[0].respond(true, {fill: '#626262'});
  await flush();
  assert.equal(get('html').dataset.accent, 'custom');
  assert.equal(get('html').style.getPropertyValue('--pref-accent'), '#626262');
  assert.equal(get('#accentCustom').value, '#ffffff');
});

test('invalid numbers stay local and notification changes apply without reloading', async t => {
  const {window, get, requests} = liveEditor(t);
  const number = get('[type=number]');
  number.value = 201;
  number.dispatchEvent(new window.Event('change'));
  assert.equal(requests.length, 0);
  assert.equal(number.getAttribute('aria-invalid'), 'true');
  number.value = 17;
  number.dispatchEvent(new window.Event('change'));
  requests[0].respond(true);
  await flush();
  assert.equal(get('[aria-invalid]'), null);
  get('[type=checkbox]').click();
  assert.equal(window.__prefs.toasts, false);
  requests[1].respond(false);
  await flush();
  assert.equal(window.__prefs.toasts, true);
  assert.equal(get('[type=checkbox]').checked, true);
});
