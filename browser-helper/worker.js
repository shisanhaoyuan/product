// 通过会话存储把商品库标签页、采集标签页与请求 ID 对应起来，即使后台工作线程挂起也能恢复任务。
const channel = 'catalog-capture-v1';
/** 将商品库标签页 ID 转成扩展会话中的任务键，隔离同时打开的页面。 */
const jobKey = (id) => 'capture:' + id;
let startGate = Promise.resolve();
const idleKey = id => 'amazon-idle:' + id;
async function retainTab(job) {
  await chrome.storage.session.set({ [idleKey(job.amazon)]: { amazon: job.amazon,
    marketplace: job.marketplace || 'US', documentId: job.documentId } });
}
async function availableTab(marketplace) {
  const jobs = await chrome.storage.session.get(null);
  const used = new Set(Object.entries(jobs).filter(([key]) => key.startsWith('capture:')).map(([, job]) => job.amazon));
  const origin = marketplace === 'CA' ? 'https://www.amazon.ca' : 'https://www.amazon.com';
  for (const [key, idle] of Object.entries(jobs)) {
    if (!key.startsWith('amazon-idle:') || idle.marketplace !== marketplace || used.has(idle.amazon)) continue;
    await chrome.storage.session.remove(key);
    try {
      const tab = await chrome.tabs.get(idle.amazon);
      const current = new URL(tab.url);
      if (current.origin === origin && !/^\/(?:ap\/|gp\/(?:cart|buy)\/|checkout)/.test(current.pathname)) return idle;
    } catch { /* 已关闭或已用于其他网站的页面不再复用。 */ }
  }
}
// 多标签页共用验证槽；任务结束/取消即释放，页面意外退出由期限兜底。
let checkpointGate = Promise.resolve();
function reserveCheckpoint(key, requestId) {
  const reserved = checkpointGate.then(async () => {
    const jobs = await chrome.storage.session.get(null), job = jobs[key], now = Date.now();
    if (!job || job.requestId !== requestId || job.expires < now || (job.checkpointAttempts || 0) >= 3)
      return { allowed: false };
    if (Object.entries(jobs).some(([other, value]) => other !== key && other.startsWith('capture:') && value.checkpointUntil > now))
      return { busy: true };
    await chrome.storage.session.set({ [key]: { ...job, checkpointAttempts: (job.checkpointAttempts || 0) + 1, checkpointUntil: now + 110000 } });
    return { allowed: true };
  });
  checkpointGate = reserved.catch(() => {});
  return reserved;
}
// Persist jobs across service-worker suspension; never transfer Amazon cookies.
/** 清理已完成的扩展任务，把带 requestId 的结果发回原商品库标签页。 */
async function finish(key, job, result, retain = true) {
  await chrome.storage.session.remove(key);
  if (retain) await retainTab(job);
  await chrome.tabs.sendMessage(job.owner, { channel, requestId: job.requestId, ...result }).catch(/* 标签清理失败时仍继续结束任务。 */ () => {});
}
// 到期只结束任务，页面和已验证的浏览器会话留给下一次采集。
async function expire(key, job) {
  await finish(key, job, { expired: true });
}
chrome.runtime.onMessage.addListener(/* 分派属于当前扩展频道的采集消息并保留异步回执端口。 */ (data, sender, reply) => {
  (/* 核对发送方、页面和任务归属后处理对应操作。 */ async () => {
    if (data?.channel !== channel || !sender.tab || sender.frameId !== 0) return {};
    const origin = new URL(sender.url).origin;
    if (!['https://www.amazon.com', 'https://www.amazon.ca'].includes(origin)) {
      const permitted = await chrome.permissions.contains({ origins: [origin + '/*'] });
      if (!permitted) throw new Error('请先通过助手连接商品库网站。');
      if (data.action === 'probe') return { ready: true, version: chrome.runtime.getManifest().version,
        modes: ['images', 'source', 'import', 'stock'], backgroundSource: true, currentProductImages: true };
      const key = data.mode === 'stock' ? jobKey(sender.tab.id) + ':stock:' + data.requestId : jobKey(sender.tab.id);
      const old = (await chrome.storage.session.get(key))[key];
      if (data.action === 'reveal' && old?.requestId === data.requestId) {
        await chrome.tabs.update(old.amazon, { active: true });
        await chrome.storage.session.set({ [key]: { ...old, revealed: true } });
        return {};
      }
      // 只取消同一次请求。
      // 取消后保留页面，下次用同一标签页重新加载目标 ASIN。
      if (data.action === 'cancel') {
        if (old?.requestId === data.requestId) {
          await chrome.storage.session.remove(key);
          await retainTab(old);
        }
        return {};
      }
      if (data.action !== 'start' || !/^[A-Z0-9]{10}$/.test(data.asin) ||
          typeof data.requestId !== 'string' || data.requestId.length > 100) throw new Error('无效抓取请求');
      if (data.marketplace && !['US','CA'].includes(data.marketplace)) throw new Error('无效采集站点');
      const starting = startGate.then(async () => {
        if (data.mode === 'stock') {
          const stockJobs = Object.entries(await chrome.storage.session.get(null))
            .filter(([k, j]) => k.startsWith('capture:') && j.mode === 'stock' && j.expires > Date.now());
          if (stockJobs.length >= 4 || stockJobs.some(([, j]) => j.marketplace !== data.marketplace))
            throw new Error('本浏览器已有其他站点或四个库存任务，请使用独立浏览器。');
        }
        const previous = (await chrome.storage.session.get(key))[key];
        if (previous) await finish(key, previous, { error: '上一次抓取已被新的请求取消。' });
        const marketplace = data.marketplace || 'US';
        const host = marketplace === 'CA' ? 'www.amazon.ca' : 'www.amazon.com';
        const url = `https://${host}/dp/${data.asin}?th=1&psc=1`;
        const active = !['source', 'import', 'stock'].includes(data.mode) || data.foreground === true;
        const idle = await availableTab(marketplace);
        const tab = idle ? { id: idle.amazon } : await chrome.tabs.create({ url, active });
        await chrome.storage.session.set({ [key]: { owner: sender.tab.id, amazon: tab.id,
          asin: data.asin, marketplace, previousDocumentId: idle?.documentId,
          followVariant: data.mode === 'source' && data.followVariant === true,
          revealed: active, mode: ['source', 'import', 'stock'].includes(data.mode) ? data.mode : 'images',
          requestId: data.requestId, expires: Date.now() + 600000 } });
        if (idle) {
          try { await chrome.tabs.update(tab.id, { url, ...(active ? { active: true } : {}) }); }
          catch { await chrome.storage.session.remove(key); throw new Error('原采集标签页已关闭，请重新开始采集。'); }
        }
        return { started: true };
      });
      startGate = starting.catch(() => {});
      return starting;
    }
    if (!['page', 'task', 'attention', 'stage', 'failed', 'checkpoint', 'checkpoint-return', 'checkpoint-release'].includes(data.action)) return {};
    const jobs = await chrome.storage.session.get(null);
    for (const [key, job] of Object.entries(jobs)) {
      if (!key.startsWith('capture:') || job.amazon !== sender.tab.id) continue;
      if (origin !== (job.marketplace === 'CA' ? 'https://www.amazon.ca' : 'https://www.amazon.com')) return {};
      if (job.expires < Date.now()) { await expire(key, job); break; }
      if (data.action === 'task') {
        if (job.previousDocumentId && (!sender.documentId || sender.documentId === job.previousDocumentId)) return {};
        if (sender.documentId && job.documentId !== sender.documentId)
          await chrome.storage.session.set({ [key]: { ...job, documentId: sender.documentId } });
        return { requestId: job.requestId, asin: job.asin, mode: job.mode, foreground: job.revealed, followVariant: job.followVariant, marketplace: job.marketplace || 'US', checkpointAttempts: job.checkpointAttempts || 0 };
      }
      if (data.requestId !== job.requestId || (job.documentId && sender.documentId !== job.documentId)) return {};
      if (data.action === 'checkpoint') {
        if (!/^\/checkpoint\/continue\/?$/.test(new URL(sender.url).pathname) || (job.checkpointAttempts || 0) >= 3)
          return { allowed: false };
        return reserveCheckpoint(key, job.requestId);
      }
      if (data.action === 'checkpoint-release') {
        await chrome.storage.session.set({ [key]: { ...job, checkpointUntil: 0 } });
        return { accepted: true };
      }
      if (data.action === 'checkpoint-return') {
        if (!job.checkpointAttempts || job.checkpointReturned === job.checkpointAttempts || new URL(sender.url).pathname !== '/') return {};
        await chrome.storage.session.set({ [key]: { ...job, checkpointReturned: job.checkpointAttempts } });
        await chrome.tabs.update(job.amazon, { url: `${origin}/dp/${job.asin}?th=1&psc=1` });
        return { accepted: true };
      }
      const observed = typeof data.observed === 'string' && /^[A-Z0-9]{10}$/.test(data.observed) ? data.observed : '';
      if (data.action === 'failed') {
        const messages = { identity: 'Amazon 页面地址或子商品 ASIN 与任务不一致', missing_product: 'Amazon 页面加载后仍找不到商品 ASIN',
          size: '商品资料超过插件允许的单次回传大小（6 MB）', reader: '插件读取商品页面时发生异常' };
        let replacementAsin = '';
        if (job.followVariant && data.reason === 'identity' && observed && observed !== job.asin && data.replacementAsin === observed) {
          // replaceState 可能仅更新标签页地址。以绑定标签页的最新地址复核内容脚本读出的新 ASIN。
          const tab = await chrome.tabs.get(job.amazon);
          const current = new URL(tab.url || sender.url);
          if (current.origin === origin && new RegExp(`^/(?:(?:[^/]+/)?dp|gp/product)/${observed}(?:/ref=[^/]*)?/?$`).test(current.pathname))
            replacementAsin = observed;
        }
        await finish(key, job, { replacementAsin, itemFailure: ['identity','missing_product','size'].includes(data.reason), error: job.asin + '：' + (messages[data.reason] || '商品页采集失败') + (observed ? '，页面显示 ' + observed : '') });
        return { accepted: true };
      }
      if (data.action === 'stage') {
        if (job.mode === 'source') await chrome.tabs.sendMessage(job.owner,
          { channel, requestId: job.requestId, stage: data.reason, observed }).catch(() => {});
        return { accepted: true };
      }
      if (data.action === 'attention') {
        if (['import', 'source', 'stock'].includes(job.mode)) {
          await chrome.tabs.sendMessage(job.owner, { channel, requestId: job.requestId, attention: data.reason || 'verification' }).catch(/* 标签页操作失败时继续释放任务资源。 */ () => {});
          // Only an invalid/missing ZIP may automatically reveal an import tab.
          if (job.mode !== 'source' && data.reason !== 'location') return { accepted: true };
        }
        if (!job.revealed) {
          await chrome.storage.session.set({ [key]: { ...job, revealed: true } });
          await chrome.tabs.update(job.amazon, { active: true }).catch(/* 标签页状态已变化时容许清理继续。 */ () => {});
        }
        return { accepted: true };
      }
      if (data.asin !== job.asin) break;
      const url = new URL(sender.url);
      if (!new RegExp(`^/(?:(?:[^/]+/)?dp|gp/product)/${job.asin}(?:/ref=[^/]*)?/?$`).test(url.pathname)) return { rejected: 'identity' };
      if (job.mode === 'stock') {
        if (typeof data.availability !== 'string' || data.availability.length > 300 ||
            data.postal !== (job.marketplace === 'CA' ? 'M5V 3L9' : '10001')) return { rejected: 'reader' };
        await finish(key, job, { asin: job.asin, source_url: origin + url.pathname,
          availability: data.availability, postal: data.postal });
        if (job.revealed) await chrome.tabs.update(job.owner, { active: true }).catch(() => {});
        return { accepted: true };
      }
      if (typeof data.html !== 'string' || data.html.length > 6 * 1024 * 1024) break;
      await finish(key, job, { html: data.html, source_url: sender.url, asin: job.asin });
      if (job.revealed || !['source', 'import'].includes(job.mode))
        await chrome.tabs.update(job.owner, { active: true }).catch(/* 忽略已不存在的标签页。 */ () => {});
      return { accepted: true };
    }
    return {};
  })().then(reply, /* 以错误回执结束当前扩展请求。 */ (e) => reply({ error: e.message }));
  return true;
});
chrome.tabs.onRemoved.addListener(/* 页面关闭后按绑定标签查找受影响的会话任务。 */ async (id) => {
  await chrome.storage.session.remove(idleKey(id));
  const jobs = await chrome.storage.session.get(null);
  for (const [key, job] of Object.entries(jobs)) {
    if (!key.startsWith('capture:')) continue;
    if (job.owner === id) { await chrome.storage.session.remove(key); await retainTab(job); }
    else if (job.amazon === id) await finish(key, job, { error: '验证页面已关闭，本次抓取已取消。' }, false);
  }
});
chrome.alarms.create('capture-expiry', { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener(/* 按过期时钟清理超过期限的待处理会话。 */ async ({ name }) => {
  if (name !== 'capture-expiry') return;
  for (const [key, job] of Object.entries(await chrome.storage.session.get(null))) {
    if (key.startsWith('capture:') && job.expires < Date.now())
      await expire(key, job);
  }
});
