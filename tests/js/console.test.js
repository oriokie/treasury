const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const code = fs.readFileSync(path.join(__dirname, '../../static/js/console.js'), 'utf8');

function page(t) {
  const dom = new JSDOM(`
    <a class="skip-link" href="#main">Skip</a>
    <aside id="sidebar"><button id="menuClose">Close</button><a href="/">Overview</a></aside>
    <div id="navscrim"></div><div class="main"><button id="menuToggle">Menu</button>
    <div data-tabs><div class="tabs"><a href="#first">A</a><a href="#second">B</a></div>
    <section class="tab-panel" id="first"></section><section class="tab-panel" id="second"></section></div>
    <div><code>Demo</code><button data-copy>Copy</button></div></div>`,
    {url: 'https://admin.example.test/console/#%', runScripts: 'outside-only'});
  t.after(() => dom.window.close());
  const media = {matches: true, addEventListener(_, fn) { this.change = fn; }};
  dom.window.matchMedia = () => media;
  dom.window.eval(code);
  return {window: dom.window, doc: dom.window.document, media};
}

test('a malformed bookmark still allows the operator to select every panel', t => {
  const {doc} = page(t);
  assert.equal(doc.querySelector('.tab-panel.on').id, 'first');
  doc.querySelector('[href="#second"]').click();
  assert.equal(doc.querySelector('.tab-panel.on').id, 'second');
});

test('mobile navigation keeps focus on visible controls and resets at desktop width', t => {
  const {window,doc,media} = page(t);
  const menu = doc.querySelector('#sidebar'), toggle = doc.querySelector('#menuToggle');
  assert.ok(menu.inert);
  toggle.click();
  assert.ok(menu.contains(doc.activeElement));
  assert.ok(doc.querySelector('.main').inert);
  doc.dispatchEvent(new window.KeyboardEvent('keydown', {key: 'Escape'}));
  assert.equal(doc.activeElement, toggle);
  assert.ok(menu.inert);
  media.matches = false;
  media.change();
  assert.equal(menu.inert, false);
  assert.equal(doc.querySelector('.main').inert, false);
});

test('a missing clipboard API leaves the text selected for manual copy', t => {
  const {window,doc} = page(t);
  doc.querySelector('[data-copy]').click();
  assert.equal(window.getSelection().toString(), 'Demo');
});
