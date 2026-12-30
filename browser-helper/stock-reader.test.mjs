import { readFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';
import { test } from 'node:test';
import assert from 'node:assert/strict';

const script = await readFile(new URL('./offers.js', import.meta.url), 'utf8');
function page(...labels) {
  let now = 0;
  const nodes = labels.map(innerText => ({
    innerText, matches: () => false, closest: () => null, contains: () => false,
    getClientRects: () => [{}],
  }));
  const context = {
    Date: { now: () => now },
    getComputedStyle: () => ({ display: 'block', visibility: 'visible' }),
    document: {
      readyState: 'interactive',
      querySelector: () => ({ value: 'B074NH61RT' }),
      querySelectorAll: selector => selector.startsWith('#availability,') ? nodes : [],
    },
  };
  runInNewContext(script, context);
  const read = context.jiwuOfferReader('stock');
  return (ms, text) => {
    now = ms;
    if (text) nodes[0].innerText = text;
    return read();
  };
}

test('stable current stock does not depend on unrelated image loads', () => {
  const read = page('In Stock');
  assert.equal(read(0), null);
  assert.equal(read(1500, 'Only 6 left in stock (more on the way).'), null);
  assert.equal(read(3000).availability, 'Only 6 left in stock (more on the way).');
  const late = page('');
  assert.equal(late(0), null);
  assert.equal(late(30000, 'In Stock'), null);
  assert.equal(late(31500).availability, 'In Stock');
});

test('equivalent messages agree, exact low counts win and contradictions need review', () => {
  const same = page('In Stock', 'In\u00a0Stock.');
  same(0);
  assert.equal(same(1500).availability, 'In Stock.');
  const low = page('In Stock', 'Only 4 left in stock - order soon.');
  low(0);
  assert.equal(low(1500).availability, 'Only 4 left in stock - order soon.');
  const mixed = page('In Stock', 'Currently unavailable');
  mixed(0);
  assert.equal(mixed(30000).reason, 'conflict');
  assert.equal(page('')(30000).reason, 'missing');
});
