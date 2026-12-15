import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';
import test from 'node:test';

const source = await readFile(new URL('./checkpoint.js', import.meta.url), 'utf8');
function fixture({ checked = false, enableOnCheck = true, ready = 'complete', host = 'www.amazon.com' } = {}) {
  const actions = [];
  const location = { protocol: 'https:', hostname: host, pathname: '/checkpoint/continue' };
  const button = { textContent: 'Continue shopping', disabled: true, getAttribute: () => null,
    getClientRects: () => [1], click() { assert.equal(this.disabled, false); actions.push('continue'); } };
  const box = { checked, disabled: false, getClientRects: () => [1], getAttribute: () => null,
    click() { this.checked = !this.checked; actions.push(this.checked ? 'check' : 'uncheck');
      if (this.checked && enableOnCheck) button.disabled = false; } };
  const label = { textContent: 'I am human' };
  const document = { readyState: ready, missing: false, blocked: false,
    querySelector() { return this.blocked ? {} : null; },
    querySelectorAll(selector) { if (this.missing) return []; return selector.startsWith('input#') ? [box] : selector.startsWith('label') ? [label] : [button]; } };
  const context = { location, document, getComputedStyle: () => ({ visibility: 'visible' }) };
  runInNewContext(source, context);
  return { step: context.jiwuCheckpointHandler(), box, button, label, document, location, actions };
}

test('waits for loading and delayed form before checking', () => {
  const f = fixture({ ready: 'loading' });
  f.step(0); assert.deepEqual(f.actions, []);
  f.document.readyState = 'complete'; f.document.missing = true;
  f.step(1000); assert.deepEqual(f.actions, []);
  f.document.missing = false;
  f.step(2000); assert.deepEqual(f.actions, ['check', 'continue']);
});

test('checked but disabled is unchecked before being rechecked', () => {
  const f = fixture({ checked: true });
  f.step(0); assert.deepEqual(f.actions, ['uncheck']);
  f.step(200); assert.deepEqual(f.actions, ['uncheck']);
  f.step(250); assert.deepEqual(f.actions, ['uncheck', 'check', 'continue']);
});

test('late event listener is retriggered once after initial click did nothing', () => {
  const f = fixture({ enableOnCheck: false });
  f.step(0); f.step(7999); assert.deepEqual(f.actions, ['check']);
  f.step(8000); assert.deepEqual(f.actions, ['check', 'uncheck']);
  f.step(8250); f.button.disabled = false; f.step(8500);
  assert.deepEqual(f.actions, ['check', 'uncheck', 'check', 'continue']);
});

test('permanently disabled button yields manual handling without clicking or looping', () => {
  const f = fixture({ enableOnCheck: false });
  f.step(0); f.step(8000); f.step(8250);
  assert.equal(f.step(68250).state, 'manual');
  f.step(200000); assert.deepEqual(f.actions, ['check', 'uncheck', 'check']);
});

test('already enabled button never toggles checked box and submits once', () => {
  const f = fixture({ checked: true }); f.button.disabled = false;
  f.step(0); f.step(1000); assert.deepEqual(f.actions, ['continue']);
  assert.equal(f.step(20000).state, 'manual');
});

test('only recognized form on an allowed Amazon checkpoint is handled', () => {
  for (const host of ['other.example', 'www.amazon.com.evil.test']) {
    const f = fixture({ host }); assert.equal(f.step(0).state, 'not_target'); assert.deepEqual(f.actions, []);
  }
  for (const path of ['/ap/signin', '/dp/B012345678', '/gp/cart/view.html']) {
    const f = fixture(); f.location.pathname = path;
    assert.equal(f.step(0).state, 'not_target'); assert.deepEqual(f.actions, []);
  }
  const f = fixture(); f.label.textContent = 'Unknown'; f.step(0);
  assert.equal(f.step(15000).state, 'manual'); assert.deepEqual(f.actions, []);
});

test('Canada uses the same recognized layout and leaving checkpoint ends handling', () => {
  const f = fixture({ host: 'www.amazon.ca' }); f.step(0);
  assert.deepEqual(f.actions, ['check', 'continue']); f.location.pathname = '/dp/B012345678';
  assert.equal(f.step(1).state, 'not_target');
});
