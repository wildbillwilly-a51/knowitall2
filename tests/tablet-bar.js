// Run with node tests/tablet-bar.js. No browser or test dependencies.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const js = fs.readFileSync('src/knowitall2/app/static/app.js', 'utf8');
const code = js.slice(js.indexOf('(function tabletBar()'), js.indexOf('/* ---------- The key, safely'));
for (const kind of ['input', 'textarea', 'contenteditable']) {
  const listeners = {}, css = {};
  const listen = (name, cb) => { listeners[name] = cb; };
  const viewport = { addEventListener: listen, scale: 1, height: 900, pageTop: 250 };
  const field = { matches: (selector) => selector.includes(kind), isContentEditable: kind === 'contenteditable',
    getBoundingClientRect: () => ({bottom: 500 + (parseInt(css['--tablet-content']) || 0)}) };
  const document = { activeElement: field, addEventListener: listen,
    documentElement: {style: {setProperty: (k, v) => { css[k] = v; }}} };
  vm.runInNewContext(code, {window: {visualViewport: viewport, innerHeight: 900, scrollY: 250},
    navigator: {platform: 'MacIntel', maxTouchPoints: 5}, document, requestAnimationFrame: (cb) => cb()});
  for (const pan of [0, 66, 0, 66, 340]) {
    viewport.pageTop = 250 + pan;
    viewport.height = 900 - pan;
    listeners.resize();
    listeners.scroll();
    for (const key of ['--tablet-pan', '--tablet-content']) assert.equal(css[key], pan === 66 ? '66px' : '0px');
  }
  viewport.height = 834;
  viewport.pageTop = 316;
  listeners.focusin();
  document.activeElement = null;
  listeners.focusout();
  assert.equal(css['--tablet-content'], '0px');
}
