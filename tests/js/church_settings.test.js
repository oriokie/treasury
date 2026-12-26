const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {JSDOM} = require('jsdom');

function settings(t) {
  const dom = new JSDOM(`
    <div class="settings-layout admin-sections">
      <div class="settings-find" hidden><input id="findSetting">
        <span id="settingsMatches"></span><div id="matchingSettings" hidden></div>
      </div>
      <select id="settings-section"></select>
      <nav data-admin-sections id="tabs"><div class="st-group">
        <span class="st-grouplabel">General</span>
        <button class="active" data-tab="branding">Church</button>
        <button data-tab="banking">Banking</button>
        <button data-tab="setup">Setup</button>
      </div></nav>
      <main class="settings-content"><form>
        <input type="hidden" id="activeTab" name="active_tab">
        <div class="tabpane" data-pane="branding"><div class="form-row">
          <label for="title">Church name</label><input name="title" id="title" value="Kijani">
          <button id="cleanReceipts" type="submit">Clean</button></div>
        </div>
        <div class="tabpane" data-pane="banking"><div class="form-row">
          <label for="opening">Bank balance</label><input name="opening" id="opening" value="10">
          <div class="help">Before the first entry</div></div>
          <div class="lcb-picker"><div id="id_lcb_departments">${Array.from({length: 6},
            (_, i) => `<div><label><input type="checkbox" name="local" value="${i}">Fund ${i}</label></div>`).join('')}
          </div></div></div>
        <div class="tabpane" data-pane="setup"></div>
        <div id="saveRow"><span id="settingsState">Ready</span><button type="button" id="settingsUndo"></button></div>
      </form></main>
    </div>`, {runScripts:'outside-only',url:'https://church.example.test/settings/'});
  t.after(() => dom.window.close());
  const {window} = dom;
  window.HTMLElement.prototype.scrollIntoView = () => {};
  window.confirm = () => true;
  for (const file of ['admin-sections', 'church-settings']) {
    window.eval(readFileSync(join(__dirname, '../../static/js',file+'.js'), 'utf8'));
  }
  const get = id => window.document.getElementById(id);
  function change(id, value) {
    get(id).value = value;
    get(id).dispatchEvent(new window.Event('input', {bubbles:true}));
  }
  return {window, get, change};
}

test('search finds labels across sections, leaves private values out and moves focus', t => {
  const {window, get, change} = settings(t);
  change('findSetting','Kijani');
  assert.match(get('matchingSettings').textContent, /No matching/);
  change('findSetting','bank balance');
  const key = (e,k) => e.dispatchEvent(new window.KeyboardEvent('keydown', {key:k,bubbles:true}));
  key(get('findSetting'),'ArrowDown');
  assert.equal(window.document.activeElement,get('matchingSettings').querySelector('button'));
  window.document.activeElement.click();
  assert.equal(get('activeTab').value,'banking');
  assert.equal(get('settings-section').value,'banking');
  assert.equal(window.document.activeElement,get('opening'));
  assert.equal(get('matchingSettings').hidden,true);
  assert.equal(get('opening').getAttribute('aria-describedby'),'opening_helptext');
});

test('unsaved changes survive section changes and prevent running receipt cleanup', t => {
  const {window, get, change} = settings(t);
  change('title','Chapel');
  assert.equal(get('cleanReceipts').disabled,true);
  get('settings-section').value='banking';
  get('settings-section').dispatchEvent(new window.Event('change'));
  change('opening','20');
  assert.equal(get('settingsState').textContent,'2 unsaved changes');
  assert.equal(window.document.querySelectorAll('.has-change').length,2);
  change('title','Kijani');
  assert.equal(get('settingsState').textContent,'1 unsaved change');
  get('settingsUndo').click();
  assert.equal(get('opening').value,'10');
  assert.equal(get('settingsState').textContent,'Ready');
  assert.equal(get('cleanReceipts').disabled,false);
  assert.equal(get('activeTab').value,'banking');
});

test('filtering checklists never clears checked items from the submission', t => {
  const {window, get} = settings(t);
  const list = get('id_lcb_departments');
  list.querySelector('input').click();
  const search = window.document.querySelector('.fund-filter input');
  search.value='fund 4';
  search.dispatchEvent(new window.Event('input', {bubbles:true}));
  assert.equal(list.querySelectorAll('div:not([hidden])').length,1);
  assert.deepEqual([...new window.FormData(list.closest('form')).getAll('local')],['0']);
  assert.equal(get('settingsState').textContent,'1 unsaved change');
});
