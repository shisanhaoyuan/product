import { readFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';
import { test } from 'node:test';
import assert from 'node:assert/strict';

async function setup(stock = false) {
  const store = {}, sent = [], opened = [], focused = [], closed = [];
  const urls = new Map(), tabWindows = new Map(), windows = new Map();
  let receive, removed, nextWindow = 100;
  const manifest = JSON.parse(await readFile(new URL(stock ? './stock/manifest.json' : './manifest.json', import.meta.url), 'utf8'));
  const chrome = {
    runtime: { getManifest: () => manifest, getURL: path => 'chrome-extension://test/' + path, onMessage: { addListener: fn => receive = fn } },
    permissions: { contains: async () => true },
    storage: { session: {
      get: async key => key === null ? { ...store } : { [key]: store[key] },
      set: async value => Object.assign(store, value), remove: async key => { delete store[key]; },
    } },
    windows: {
      create: async ({ url, focused }) => {
        const id = nextWindow++;
        const first = await chrome.tabs.create({ url, active: true, windowId: id });
        windows.set(id, { id, focused });
        return { id, tabs: [first] };
      },
      get: async id => {
        if (!windows.has(id)) throw new Error('closed');
        return { id, tabs: [...tabWindows].filter(([, win]) => win === id).map(([id]) => ({ id, url: urls.get(id), windowId: tabWindows.get(id) })) };
      },
      update: async (id, opts) => Object.assign(windows.get(id), opts),
    },
    tabs: {
      // 读取绑定标签页最终地址，用于核对站内变体重定向。
      get: async id => ({url: urls.get(id), windowId: tabWindows.get(id)}),
      // 记录新建标签页的参数并返回可关联的标签 ID。
      create: async options => { const id = 22 + opened.length; opened.push(options); urls.set(id, options.url); tabWindows.set(id, options.windowId); return { id }; }, /* 记录切前台或修改的标签页及选项。 */ update: async (id,options) => { focused.push({id,...options}); if (options.url) urls.set(id, options.url); return chrome.tabs.get(id); },
      // 记录关闭的标签 ID。
      remove: async tab => { closed.push(tab); },
      sendMessage: async (tab, data) => sent.push({ tab, data }),
      onRemoved: { addListener: fn => removed = fn },
    },
    alarms: { create: () => {}, onAlarm: { addListener: () => {} } },
  };
  const shared = await readFile(new URL('./worker.js', import.meta.url), 'utf8');
  const context = { chrome, URL, Date };
  context.importScripts = name => { assert.equal(name, 'worker.js'); runInNewContext(shared, context); };
  runInNewContext(stock ? await readFile(new URL('./stock/stock-worker.js', import.meta.url), 'utf8') : shared, context);
  // 向模拟扩展投递带来源标签和频道的请求并等待回执。
  const send = (data, tab = 11, url = 'https://catalog.test/', documentId = 'document:' + tab + ':' + url) => new Promise(/* 把模拟消息传给真实注册的监听器并等待其异步答复。 */ resolve => receive({
    channel: stock ? 'catalog-stock-v1' : 'catalog-capture-v1', requestId: Object.values(store).find(job => job.amazon === tab && job.requestId)?.requestId, ...data,
  }, { tab: { id: tab }, url, frameId: 0, documentId }, resolve));
  return { chrome, store, sent, send, removed, opened, focused, closed, urls, windows, tabWindows };
}

test('only the bound Amazon tab and ASIN may complete a pending job', async () => {
  const b = await setup();
  assert.equal((await b.send({ action: 'start', asin: 'B012345678', requestId: 'first' })).started, true);
  const result = { action: 'page', asin: 'B012345678', html: 'gallery' };
  const url = 'https://www.amazon.com/dp/B012345678';
  await b.send(result, 33, url);
  await b.send({ ...result, asin: 'B999999999' }, 22, url);
  await b.send(result, 22, 'https://www.amazon.com/dp/B999999999');
  assert.equal(b.sent.length, 0);
  await b.send(result, 22, url);
  assert.equal(b.sent.length, 1);
  assert.equal(b.sent[0].tab, 11);
  assert.equal(b.sent[0].data.requestId, 'first');
  assert.equal(Object.keys(b.store).filter(key => key.startsWith('capture:')).length, 0);
  await b.send(result, 22, url);
  assert.equal(b.sent.length, 1);
});

test('closed verification tabs and cancellations never return gallery success', async () => {
  const b = await setup();
  await b.send({ action: 'start', asin: 'B012345678', requestId: 'first' });
  await b.send({ action: 'cancel', requestId: 'unrelated' });
  assert.equal(Object.keys(b.store).length, 1);
  await b.removed(22);
  assert.match(b.sent[0].data.error, /关闭/);
  await b.send({ action: 'start', asin: 'B012345678', requestId: 'second' });
  await b.send({ action: 'cancel', requestId: 'second' });
  assert.equal(Object.keys(b.store).filter(key => key.startsWith('capture:')).length, 0);
});

test('source mode is announced and remains bound to its requesting tab', async () => {
  const b = await setup();
  const probe = await b.send({ action: 'probe' });
  assert.equal(probe.modes.includes('source'), true);
  assert.equal(probe.version, JSON.parse(await readFile(new URL('./manifest.json', import.meta.url))).version);
  assert.equal(probe.currentProductImages, true);
  await b.send({ action: 'start', asin: 'B012345678', mode: 'source', requestId: 'source' });
  const url = 'https://www.amazon.com/dp/B012345678';
  assert.equal((await b.send({ action: 'task' }, 22, url)).mode, 'source');
  assert.equal((await b.send({ action: 'task' }, 33, url)).mode, undefined);
  await b.send({ action: 'page', asin: 'B012345678', html: 'offer' }, 22, url);
  assert.equal(b.sent[0].data.requestId, 'source');
});


test('source collection stays in background until the bound page needs manual ZIP setup', async () => {
  const b = await setup();
  await b.send({ action: 'start', asin: 'B012345678', mode: 'source', requestId: 'source' });
  assert.equal(b.opened[0].active, false);
  const url = 'https://www.amazon.com/dp/B012345678';
  await b.send({ action: 'attention' }, 33, url);
  assert.equal(b.focused.length, 0);
  await b.send({ action: 'attention' }, 22, url);
  await b.send({ action: 'attention' }, 22, url);
  assert.deepEqual(b.focused, [{ id: 22, active: true }]);
  await b.send({ action: 'page', asin: 'B012345678', html: '10001 offer' }, 22, url);
  assert.equal(b.focused[1].id, 11);
});

test('a verified background source capture does not steal foreground focus', async () => {
  const b = await setup();
  await b.send({ action: 'start', asin: 'B012345678', mode: 'source', requestId: 'source' });
  await b.send({ action: 'page', asin: 'B012345678', html: 'offer' }, 22, 'https://www.amazon.com/dp/B012345678');
  assert.equal(b.focused.length, 0);
  assert.deepEqual(b.closed, []);
});


test('manual foreground applies to one request only, without changing later collection', async () => {
  const b = await setup();
  assert.equal((await b.send({ action: 'probe' })).backgroundSource, true);
  await b.send({ action: 'start', asin: 'B012345678', mode: 'source', foreground: true, requestId: 'manual' });
  assert.equal(b.opened[0].active, true);
  await b.send({ action: 'page', asin: 'B012345678', html: '10001' }, 22, 'https://www.amazon.com/dp/B012345678');
  assert.equal(b.closed.length, 0);
  await b.send({ action: 'start', asin: 'B012345679', mode: 'source', requestId: 'next' });
  assert.equal(b.opened.length, 1);
  assert.equal(b.focused.at(-1).url, 'https://www.amazon.com/dp/' + b.store['capture:11'].asin + '?th=1&psc=1');
  assert.equal(b.focused.at(-1).active, undefined);
});

test('import verification stays background; only ZIP or explicit reveal focuses', async () => {
  const b = await setup();
  await b.send({ action: 'start', asin: 'B012345678', mode: 'import', requestId: 'import1' });
  const url = 'https://www.amazon.com/dp/B012345678';
  await b.send({ action: 'attention', reason: 'verification' }, 22, url);
  assert.equal(b.focused.length, 0);
  assert.equal(b.sent[0].data.attention, 'verification');
  await b.send({ action: 'reveal', requestId: 'wrong' });
  assert.equal(b.focused.length, 0);
  await b.send({ action: 'attention', reason: 'location' }, 22, url);
  assert.equal(b.focused.length, 1);
  await b.send({ action: 'attention', reason: 'location' }, 22, url);
  assert.equal(b.focused.length, 1);
  await b.send({ action: 'page', asin: 'B012345678', html: 'product' }, 22, url);
  await b.send({ action: 'start', asin: 'B012345678', mode: 'import', requestId: 'import2' });
  assert.equal(b.opened.length, 1);
  assert.equal(b.focused.at(-1).url, 'https://www.amazon.com/dp/' + b.store['capture:11'].asin + '?th=1&psc=1');
  assert.equal(b.focused.at(-1).active, undefined);
  await b.send({ action: 'reveal', requestId: 'import2' });
  assert.equal(b.focused.at(-1).id, 22);
});

// 商品库请求中携带的旧 ASIN 必须原样进入新标签，只有页面、地址都确认新 ASIN 才发出替换结果。
test('opens the requested CA child and confirms any replacement against the live tab URL', async () => {
  const b = await setup(), old = 'B0H4GLVB5T', actual = 'B0CDKN9FH1';
  await b.send({action:'start', asin:old, marketplace:'CA', mode:'source', followVariant:true, requestId:'one'});
  assert.equal(b.opened[0].url, 'https://www.amazon.ca/dp/' + old + '?th=1&psc=1');
  b.urls.set(22, 'https://www.amazon.ca/dp/' + actual + '?th=1');
  await b.send({action:'failed',reason:'identity',observed:actual,replacementAsin:actual},22,b.opened[0].url);
  assert.equal(b.sent[0].data.replacementAsin, actual);
});

test('checkpoint attempts are scoped to the bound task, survive navigation and stop at three', async () => {
  const b = await setup();
  const url = 'https://www.amazon.com/checkpoint/continue';
  await b.send({ action: 'start', asin: 'B012345678', mode: 'source', requestId: 'checkpoint' });
  assert.equal((await b.send({ action: 'checkpoint' }, 33, url)).allowed, undefined);
  assert.equal((await b.send({ action: 'checkpoint' }, 22, 'https://www.amazon.ca/checkpoint/continue')).allowed, undefined);
  assert.equal((await b.send({ action: 'checkpoint' }, 22, 'https://www.amazon.com/dp/B012345678')).allowed, false);
  for (let attempt = 1; attempt <= 3; attempt++) {
    assert.equal((await b.send({ action: 'checkpoint' }, 22, url)).allowed, true);
    assert.equal((await b.send({ action: 'task' }, 22, url)).checkpointAttempts, attempt);
  }
  assert.equal((await b.send({ action: 'checkpoint' }, 22, url)).allowed, false);
  await b.send({ action: 'task' }, 22, 'https://www.amazon.com/');
  await b.send({ action: 'checkpoint-return' }, 22, 'https://www.amazon.com/');
  await b.send({ action: 'checkpoint-return' }, 22, 'https://www.amazon.com/');
  assert.deepEqual(b.focused, [{ id: 22, url: 'https://www.amazon.com/dp/B012345678?th=1&psc=1' }]);
  await b.send({ action: 'cancel', requestId: 'checkpoint' });
  assert.equal((await b.send({ action: 'checkpoint' }, 22, url)).allowed, undefined);
});

test('checkpoint slot waits for other tasks and releases after return or cancellation', async () => {
  const b = await setup();
  const url = 'https://www.amazon.com/checkpoint/continue';
  await b.send({ action: 'start', asin: 'B012345678', mode: 'source', requestId: 'one' });
  b.store['capture:44'] = { ...b.store['capture:11'], owner: 44, amazon: 55, requestId: 'two' };
  const results = await Promise.all([b.send({ action: 'checkpoint' }, 22, url), b.send({ action: 'checkpoint' }, 55, url)]);
  assert.equal(results.filter(r => r.allowed).length, 1);
  assert.equal(results.filter(r => r.busy).length, 1);
  await b.send({ action: 'checkpoint-release' }, 22, url);
  assert.equal((await b.send({ action: 'checkpoint' }, 55, url)).allowed, true);
  await b.send({ action: 'cancel', requestId: 'two' }, 44);
  assert.equal((await b.send({ action: 'checkpoint' }, 22, url)).allowed, true);
});

test('sequential captures reuse one tab and reject results from the previous document even for same ASIN', async () => {
  const b = await setup(), asin = 'B012345678', url = 'https://www.amazon.com/dp/' + asin;
  await b.send({ action: 'start', asin, mode: 'source', requestId: 'old' });
  await b.send({ action: 'task' }, 22, url, 'old-doc');
  await b.send({ action: 'page', asin, html: 'old' }, 22, url, 'old-doc');
  assert.equal(b.closed.length, 0);
  await b.send({ action: 'start', asin, mode: 'source', requestId: 'new' });
  assert.equal(b.opened.length, 1);
  assert.equal(b.focused.at(-1).id, 22);
  assert.equal((await b.send({ action: 'task' }, 22, url, 'old-doc')).asin, undefined);
  await b.send({ action: 'page', requestId: 'old', asin, html: 'late old result' }, 22, url, 'old-doc');
  assert.equal(b.sent.filter(m => m.data.html).length, 1);
  assert.equal((await b.send({ action: 'task' }, 22, url, 'new-doc')).requestId, 'new');
  await b.send({ action: 'page', asin, html: 'new' }, 22, url, 'new-doc');
  assert.deepEqual(b.sent.filter(m => m.data.html).map(m => m.data.html), ['old', 'new']);
});

test('concurrent tasks reserve different tabs, then reuse both without creating a third', async () => {
  const b = await setup(), asin = 'B012345678', url = 'https://www.amazon.com/dp/' + asin;
  await b.send({ action: 'start', asin, mode: 'source', requestId: 'seed' });
  await b.send({ action: 'page', asin, html: 'seed' }, 22, url);
  await Promise.all([
    b.send({ action: 'start', asin, mode: 'source', requestId: 'one' }, 11),
    b.send({ action: 'start', asin, mode: 'source', requestId: 'two' }, 44),
  ]);
  assert.equal(b.opened.length, 2);
  assert.notEqual(b.store['capture:11'].amazon, b.store['capture:44'].amazon);
  await b.send({ action: 'page', asin, html: 'one' }, b.store['capture:11'].amazon, url);
  await b.send({ action: 'page', asin, html: 'two' }, b.store['capture:44'].amazon, url);
  await Promise.all([
    b.send({ action: 'start', asin, mode: 'source', requestId: 'three' }, 11),
    b.send({ action: 'start', asin, mode: 'source', requestId: 'four' }, 44),
  ]);
  assert.equal(b.opened.length, 2);
  assert.notEqual(b.store['capture:11'].amazon, b.store['capture:44'].amazon);
});

test('US and CA tabs stay separate and closed or repurposed tabs are not reused', async () => {
  const b = await setup(), asin = 'B012345678';
  await b.send({ action: 'start', asin, mode: 'source', requestId: 'us' });
  await b.send({ action: 'page', asin, html: 'us' }, 22, 'https://www.amazon.com/dp/' + asin);
  await b.send({ action: 'start', asin, mode: 'source', marketplace: 'CA', requestId: 'ca' });
  assert.equal(b.opened.length, 2);
  await b.send({ action: 'page', asin, html: 'ca' }, 23, 'https://www.amazon.ca/dp/' + asin);
  b.urls.set(22, 'https://unrelated.example/');
  await b.send({ action: 'start', asin, mode: 'source', requestId: 'other-us' });
  assert.equal(b.opened.length, 3);
  await b.removed(23);
  assert.equal(b.store['amazon-idle:23'], undefined);
});

test('cancellation and errors keep the old tab available for the next capture', async () => {
  const b = await setup(), asin = 'B012345678', url = 'https://www.amazon.com/dp/' + asin;
  await b.send({ action: 'start', asin, mode: 'source', requestId: 'one' });
  await b.send({ action: 'cancel', requestId: 'one' });
  await b.send({ action: 'start', asin, mode: 'source', requestId: 'two' });
  assert.equal(b.opened.length, 1);
  await b.send({ action: 'failed', reason: 'reader' }, 22, url);
  await b.send({ action: 'start', asin, mode: 'source', requestId: 'three' });
  assert.equal(b.opened.length, 1);
  assert.deepEqual(b.closed, []);
});

test('stock tabs keep separate verification and submit only market-bound inventory evidence', async () => {
  const b = await setup(true);
  const stock = { action: 'start', marketplace: 'CA', mode: 'stock' };
  const url = 'https://www.amazon.ca/dp/B0BBM7QJPH';
  await b.send({ ...stock, asin: 'B0BBM7QJPH', requestId: 'one' });
  await b.send({ ...stock, asin: 'B012345678', requestId: 'two' });
  assert.equal(b.opened.length, 2);
  assert.equal(b.windows.get(b.opened[0].windowId).focused, false);
  assert.equal((await b.send({ action:'task' }, 22, url)).mode, 'stock');
  assert.equal((await b.send({ action:'task' }, 23, 'https://www.amazon.ca/dp/B012345678')).requestId, 'two');
  const page = { action:'page', asin:'B0BBM7QJPH', html:'unrelated', availability:'Only 4 left in stock' };
  assert.equal((await b.send({ ...page, postal:'10001' }, 22, url)).rejected, 'reader');
  await b.send({ ...page, postal:'M5V 3L9' }, 22, url);
  assert.equal(b.sent.length, 1);
  assert.equal(b.sent[0].data.requestId, 'one');
  assert.equal(b.sent[0].data.availability, page.availability);
  assert.equal('html' in b.sent[0].data, false);
  assert.equal('price' in b.sent[0].data, false);
  assert.equal(Object.values(b.store).some(j => j.requestId === 'two'), true);
});

test('US and CA share a controller but each reuse exactly four dedicated slots', async () => {
  const b = await setup(true);
  const sites = ['US', 'CA'];
  const command = (marketplace, n) => ({ action: 'start', mode: 'stock', marketplace,
    asin: 'B01234567' + n, requestId: marketplace + n });
  await Promise.all(sites.map(marketplace => b.send({ mode: 'stock', marketplace, action: 'stock-window' })));
  assert.equal(b.windows.size, 2);
  const started = await Promise.all([0,1,2,3].flatMap(n => sites.map(m => b.send(command(m,n)))));
  assert.ok(started.every(r => r.started));
  assert.equal(b.opened.length, 8);
  for (const site of sites) {
    const win = b.store['stock-window:' + site];
    const slots = [...b.tabWindows].filter(([, id]) => id === win);
    assert.equal(slots.length, 4);
    for (const [tab] of slots) assert.equal(new URL(b.urls.get(tab)).hostname,
      site === 'US' ? 'www.amazon.com' : 'www.amazon.ca');
    assert.match((await b.send(command(site,4))).error, /四个/);
  }
  await b.send({ ...command('US',0), action:'reveal' });
  assert.equal(b.windows.get(b.store['stock-window:US']).focused, true);
  assert.equal(b.windows.get(b.store['stock-window:CA']).focused, false);
  await b.send({ ...command('US',0), action:'cancel' });
  const unrelated = await b.send({ action:'start', asin:'B000000001', requestId:'normal', mode:'source' });
  assert.equal(unrelated.started, undefined);
  assert.equal(b.opened.length, 8);
  assert.equal((await b.send(command('US',5))).started, true);
  assert.equal(b.opened.length, 8);
  assert.equal(Object.values(b.store).filter(j => j.mode === 'stock' && j.marketplace === 'CA').length, 4);
});

test('a pause during window creation frees the slot before a restart', async () => {
  const b = await setup(true);
  const task = { mode:'stock', marketplace:'US', asin:'B000000001', requestId:'first', action:'start' };
  await Promise.all([b.send(task), b.send({ ...task, action:'cancel' })]);
  assert.equal(Object.keys(b.store).filter(k => k.startsWith('capture:')).length, 0);
  assert.equal((await b.send({ ...task, requestId:'next' })).started, true);
  assert.equal(b.opened.length, 1);
});

test('the collector and patrol extensions only serve their own channels and modes', async () => {
  const ops = await setup(), patrol = await setup(true);
  const collect = { action:'probe', mode:'import', channel:'catalog-capture-v1' };
  const stock = { action:'probe', mode:'stock', channel:'catalog-stock-v1', marketplace:'US' };
  assert.deepEqual([...(await ops.send(collect)).modes], ['images', 'source', 'import']);
  assert.deepEqual([...(await patrol.send(stock)).modes], ['stock']);
  assert.equal((await ops.send(stock)).ready, undefined);
  assert.equal((await patrol.send(collect)).ready, undefined);
  assert.equal((await ops.send({ ...stock, channel:collect.channel })).ready, undefined);
  assert.equal((await patrol.send({ ...collect, channel:stock.channel })).ready, undefined);
  assert.equal(ops.windows.size, 0);
});

test('stock reports a confirmed redirect without substituting the original ASIN', async () => {
  for (const confirmed of [true, false]) {
    const b = await setup(true);
    const asin = 'B07NBVNQFN', observed = 'B0B6VRYHSM';
    await b.send({ mode: 'stock', marketplace: 'US', asin, requestId: 'redirect', action: 'start' });
    const url = 'https://www.amazon.com/dp/' + (confirmed ? observed : asin);
    b.urls.set(22, url);
    await b.send({ action: 'failed', reason: 'identity', observed, replacementAsin: observed }, 22, url);
    const result = b.sent[0].data;
    assert.equal(result.failure, confirmed ? 'redirect' : 'identity');
    assert.equal(result.observed, observed);
    assert.equal(result.replacementAsin, '');
    assert.equal(result.availability, undefined);
  }
});

test('recovery checks task and window capacity without consuming a reusable page', async () => {
  const b = await setup(true);
  const probe = { action:'stock-window', mode:'stock', marketplace:'US' };
  const task = n => ({ ...probe, action:'start', asin:'B00000000'+n, requestId:'task'+n });
  for (let i=0; i<4; i++) assert.ok((await b.send(task(i))).started);
  assert.equal((await b.send(probe)).helperCode, 'slots_full');
  await b.send({ ...task(0), action:'cancel' });
  const url = b.urls.get(22);
  b.urls.set(22, 'https://catalog.test/');
  assert.equal((await b.send(probe)).helperCode, 'window_full');
  b.urls.set(22, url);
  assert.equal((await b.send(probe)).windowReady, true);
  assert.equal((await b.send(task(5))).started, true);
  assert.equal(b.opened.length, 4);
  assert.equal((await b.send({ ...probe, marketplace:'CA' })).windowReady, true);
});

const usProbe = { action: 'stock-window', mode: 'stock', marketplace: 'US' };
const usTask = n => ({ ...usProbe, action: 'start', asin: 'B00000000' + n, requestId: 'us-' + n });

test('only registered safe pages count, and a temporarily unreadable idle tab remains reusable', async () => {
  const b = await setup(true);
  assert.equal((await b.send(usProbe)).available, 4);
  const windowId = b.store['stock-window:US'];
  for (let n = 0; n < 3; n++) await b.send(usTask(n));
  // A manually opened Amazon product tab is never a patrol slot.
  const other = await b.chrome.tabs.create({ windowId, url: 'https://www.amazon.com/dp/B000000009' });
  for (let n = 0; n < 2; n++) await b.send({ ...usTask(n), action: 'cancel' });
  const url = b.urls.get(22);
  b.urls.delete(22);
  assert.equal((await b.send(usProbe)).available, 1);
  assert.equal((await b.send(usTask(3))).started, true);
  assert.equal((await b.send(usTask(4))).helperCode, 'window_full');
  b.urls.set(22, 'https://www.amazon.com/gp/cart/view.html');
  assert.equal((await b.send(usProbe)).helperCode, 'window_full');
  b.urls.set(22, url);
  assert.equal((await b.send(usProbe)).available, 1);
  assert.equal((await b.send(usTask(4))).started, true);
  assert.equal(b.store['capture:11:stock:us-4'].amazon, 22);
  assert.equal(b.urls.get(other.id), 'https://www.amazon.com/dp/B000000009');
  assert.equal(b.opened.length, 4);
});

test('a failed navigation and an expired lease do not permanently consume a slot', async () => {
  const b = await setup(true);
  for (let n = 0; n < 4; n++) await b.send(usTask(n));
  b.store['capture:11:stock:us-2'].expires = Date.now() - 1;
  assert.equal((await b.send(usProbe)).available, 1);
  assert.equal(b.sent.filter(m => m.data.expired).length, 1);
  const update = b.chrome.tabs.update;
  b.chrome.tabs.update = async () => { throw new Error('Tabs cannot be edited'); };
  assert.equal((await b.send(usTask(5))).itemFailure, true);
  b.chrome.tabs.update = update;
  assert.equal((await b.send(usTask(6))).started, true);
  assert.equal(b.store['capture:11:stock:us-6'].amazon, 24);
  assert.equal(b.opened.length, 4);
});

test('a stalled US window does not delay CA allocation', async () => {
  const b = await setup(true);
  await b.send(usProbe);
  const get = b.chrome.windows.get;
  let release;
  const waiting = new Promise(resolve => { release = resolve; });
  b.chrome.windows.get = async id => { await waiting; return get(id); };
  const slow = b.send(usProbe);
  try {
    assert.equal((await b.send({ ...usProbe, marketplace: 'CA' })).available, 4);
  } finally { release(); }
  assert.equal((await slow).available, 4);
});

test('simultaneous return, cancel and refill cannot double-book a slot or accept a stale result', async () => {
  const b = await setup(true);
  for (let n = 0; n < 4; n++) await b.send(usTask(n));
  const old = b.urls.get(22);
  await b.send({ action: 'task' }, 22, old);
  const result = { ...usTask(0), action: 'page', availability: 'In Stock', postal: '10001' };
  await Promise.all([b.send(result, 22, old), b.send({ ...usTask(0), action: 'cancel' })]);
  const replies = await Promise.all([b.send(usTask(5)), b.send(usTask(6))]);
  assert.equal(replies.filter(r => r.started).length, 1);
  assert.equal((await b.send({ action: 'task' }, 22, old)).asin, undefined);
  assert.equal((await b.send(result, 22, old)).accepted, undefined);
  assert.equal(b.opened.length, 4);
});
