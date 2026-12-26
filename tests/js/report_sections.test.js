const {test} = require('node:test');
const assert = require('node:assert/strict');
const {JSDOM} = require('jsdom');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const js = file => readFileSync(join(__dirname, '../../static/js/', file + '.js'), 'utf8');

test('find a metric by source, keep the category count in sync and clear', t => {
  const dom = new JSDOM(`<input id="rxSearch"><div id="reportJump"><select>
    <option value="">Select</option><option value="a">Income</option>
    </select></div><span id="reportCount"></span><div id="rxEmpty"></div>
    <button data-clear-reports>Clear</button>
    <section id="a" class="rx-group"><span data-count></span>
    <article class="registry-entry" data-search="income">Giving<details>reports.services.balances</details></article>
    <article class="registry-entry" data-search="income">Fees</article></section>`, {runScripts:'outside-only'});
  t.after(() => dom.window.close());
  const {document,Event} = dom.window;
  const q = selector => document.querySelector(selector);
  let globalSearch = 0;
  document.addEventListener('keydown', e => {
    if (!e.defaultPrevented && e.key === '/') globalSearch++;
  });
  dom.window.eval(js('report-search'));
  const slash = () => new dom.window.KeyboardEvent('keydown', {key:'/', bubbles:true, cancelable:true});
  document.body.dispatchEvent(slash());
  assert.equal(globalSearch, 0);
  assert.equal(document.activeElement, q('input'));
  assert(q('input').dispatchEvent(slash()), 'typing a slash in a field remains possible');
  q('input').value = 'BALANCES income';
  q('input').dispatchEvent(new Event('input'));
  assert.equal(q('[data-count]').textContent,'1');
  assert.equal(q('article').hidden,false);
  assert.equal(q('article:last-child').hidden,true);
  q('input').value='absent';
  q('input').dispatchEvent(new Event('input'));
  assert(q('select').disabled && q('section').hidden && !q('#rxEmpty').hidden);
  q('button').click();
  assert.equal(q('[data-count]').textContent,'2');
  assert.equal(document.activeElement,q('input'));
});
test('only scrollable financial tables become keyboard regions', t => {
  const dom = new JSDOM('<div data-ledger-scroll><table aria-label="Balances"><thead><tr><th>Fund</th></tr></thead></table></div>',{runScripts:'outside-only'});
  t.after(() => dom.window.close());
  const {document, Event} = dom.window;
  const box = document.querySelector('div');
  let available = 320;
  Object.defineProperties(box, {scrollWidth:{get:()=>760},clientWidth:{get:()=>available}});
  dom.window.eval(js('report-sections'));
  assert.equal(box.tabIndex,0);
  assert.equal(box.getAttribute('aria-label'),'Balances, scrollable table');
  assert(box.classList.contains('pin-label'));
  available = 760;
  dom.window.dispatchEvent(new Event('resize'));
  assert(!box.hasAttribute('tabindex'));
  assert(!box.classList.contains('pin-label'));
});
