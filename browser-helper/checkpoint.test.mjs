import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { runInNewContext } from 'node:vm';

const observer = await readFile(new URL('./amazon.js', import.meta.url), 'utf8');
for (const mode of ['import', 'source', 'images', 'stock']) {
  test(mode + ' waits for a checkpoint before the form loads and resumes on the original product', async () => {
    const asin = 'B012345678';
    const location = { pathname: '/checkpoint/continue' };
    const messages = [];
    let tick;
    const document = {
      readyState: 'complete',
      body: { innerText: '' },
      querySelector: () => null,
      querySelectorAll: selector => selector === 'input#ASIN' ? [{ value: asin }] : [],
      getElementById: () => null,
      createElement: () => ({ setAttribute() {}, outerHTML: '<input>' }),
    };
    runInNewContext(observer, {
      chrome: { runtime: { sendMessage: async message => {
        if (message.action === 'task') return { asin, mode };
        messages.push(message);
        return { accepted: true };
      } } },
      location, document,
      setInterval: callback => { tick = callback; }, clearInterval() { tick = undefined; }, setTimeout() {},
      jiwuLocationState: () => () => 'valid',
      jiwuOfferReader: () => () => mode === 'stock' ? { availability: 'In Stock' } : '<span>offer</span>',
      jiwuImageGallery: () => ({ signature: 'gallery', html: '<img>' }),
      jiwuProductDetails: () => '',
    });
    await tick();
    await tick();
    assert.deepEqual(messages.map(m => [m.action, m.reason]), [['checkpoint', undefined], ['checkpoint-release', undefined], ['attention', 'verification']]);
    location.pathname = '/dp/' + asin;
    for (let poll = 0; tick && poll < 3; poll++) await tick();
    assert.deepEqual(messages.filter(m => m.action === 'page').map(m => m.asin), [asin]);
  });
}

for (const mode of ['import', 'source', 'images', 'stock']) {
  test(mode + ' runs checkpoint handler and resumes original capture without manual attention', async () => {
    const asin = 'B012345678', messages = [];
    const location = { pathname: '/checkpoint/continue' };
    let tick, calls = 0, cancelled = false;
    const document = {
      readyState: 'complete', body: { innerText: '' }, querySelector: () => null,
      querySelectorAll: selector => selector === 'input#ASIN' ? [{ value: asin }] : [],
      getElementById: () => null, createElement: () => ({ setAttribute() {}, outerHTML: '<input>' }),
    };
    runInNewContext(observer, {
      chrome: { runtime: { sendMessage: async message => {
        if (message.action === 'task') return cancelled ? null : { asin, mode };
        messages.push(message);
        return message.action === 'checkpoint' ? { allowed: true } : { accepted: true };
      } } }, location, document,
      setInterval: callback => { tick = callback; }, clearInterval() { tick = undefined; }, setTimeout() {},
      jiwuCheckpointHandler: () => () => { calls++; return { state: 'waiting' }; },
      jiwuLocationState: () => () => 'valid', jiwuOfferReader: () => () => mode === 'stock' ? { availability: 'In Stock' } : '<span>offer</span>',
      jiwuImageGallery: () => ({ signature: 'gallery', html: '<img>' }), jiwuProductDetails: () => '',
    });
    await tick(); await tick();
    assert.equal(calls, 2);
    assert.equal(messages.filter(m => m.action === 'checkpoint').length, 1);
    assert.equal(messages.some(m => m.action === 'attention' || m.action === 'page'), false);
    cancelled = true; await tick(); assert.equal(calls, 2);
    cancelled = false; location.pathname = '/dp/' + asin;
    for (let poll = 0; tick && poll < 3; poll++) await tick();
    assert.deepEqual(messages.filter(m => m.action === 'page').map(m => m.asin), [asin]);
  });
}
