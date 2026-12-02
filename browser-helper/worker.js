// 通过会话存储把商品库标签页、采集标签页与请求 ID 对应起来，即使后台工作线程挂起也能恢复任务。
const channel = 'catalog-capture-v1';
/** 将商品库标签页 ID 转成扩展会话中的任务键，隔离同时打开的页面。 */
const jobKey = (id) => 'capture:' + id;
// Persist jobs across service-worker suspension; never transfer Amazon cookies.
/** 清理已完成的扩展任务，把带 requestId 的结果发回原商品库标签页。 */
async function finish(key, job, result) {
  await chrome.storage.session.remove(key);
  await chrome.tabs.sendMessage(job.owner, { channel, requestId: job.requestId, ...result }).catch(/* 标签清理失败时仍继续结束任务。 */ () => {});
}
// 到期后清理未展示的后台标签页，已交给员工操作的页面由员工自行关闭。
async function expire(key, job) {
  await finish(key, job, { expired: true });
  if (!job.revealed && ['source', 'import'].includes(job.mode))
    await chrome.tabs.remove(job.amazon).catch(() => {});
}
chrome.runtime.onMessage.addListener(/* 分派属于当前扩展频道的采集消息并保留异步回执端口。 */ (data, sender, reply) => {
  (/* 核对发送方、页面和任务归属后处理对应操作。 */ async () => {
    if (data?.channel !== channel || !sender.tab || sender.frameId !== 0) return {};
    const origin = new URL(sender.url).origin;
    if (!['https://www.amazon.com', 'https://www.amazon.ca'].includes(origin)) {
      const permitted = await chrome.permissions.contains({ origins: [origin + '/*'] });
      if (!permitted) throw new Error('请先通过助手连接商品库网站。');
      if (data.action === 'probe') return { ready: true, version: chrome.runtime.getManifest().version,
        modes: ['images', 'source', 'import'], backgroundSource: true, currentProductImages: true };
      const key = jobKey(sender.tab.id);
      const old = (await chrome.storage.session.get(key))[key];
      if (data.action === 'reveal' && old?.requestId === data.requestId) {
        await chrome.tabs.update(old.amazon, { active: true });
        await chrome.storage.session.set({ [key]: { ...old, revealed: true } });
        return {};
      }
      // 只取消同一次请求。
      // 已经展示给员工的采集标签页由员工控制，后台创建且未展示的页可以关闭。
      if (data.action === 'cancel') {
        if (old?.requestId === data.requestId) {
          await chrome.storage.session.remove(key);
          if (!old.revealed) await chrome.tabs.remove(old.amazon).catch(/* 标签页操作失败时继续处理本次回执。 */ () => {});
        }
        return {};
      }
      if (data.action !== 'start' || !/^[A-Z0-9]{10}$/.test(data.asin) ||
          typeof data.requestId !== 'string' || data.requestId.length > 100) throw new Error('无效抓取请求');
      if (old) await finish(key, old, { error: '上一次抓取已被新的请求取消。' });
      if (data.marketplace && !['US','CA'].includes(data.marketplace)) throw new Error('无效采集站点');
      const marketplace = data.marketplace || 'US';
      const host = marketplace === 'CA' ? 'www.amazon.ca' : 'www.amazon.com';
      const tab = await chrome.tabs.create({ url: `https://${host}/dp/${data.asin}?th=1&psc=1`, active: !['source', 'import'].includes(data.mode) || data.foreground === true });
      await chrome.storage.session.set({ [key]: { owner: sender.tab.id, amazon: tab.id,
        asin: data.asin, marketplace, followVariant: data.mode === 'source' && data.followVariant === true, revealed: data.foreground === true, mode: ['source', 'import'].includes(data.mode) ? data.mode : 'images',
        requestId: data.requestId, expires: Date.now() + 600000 } });
      return { started: true };
    }
    if (!['page', 'task', 'attention', 'stage', 'failed'].includes(data.action)) return {};
    const jobs = await chrome.storage.session.get(null);
    for (const [key, job] of Object.entries(jobs)) {
      if (!key.startsWith('capture:') || job.amazon !== sender.tab.id) continue;
      if (origin !== (job.marketplace === 'CA' ? 'https://www.amazon.ca' : 'https://www.amazon.com')) return {};
      if (job.expires < Date.now()) { await expire(key, job); break; }
      if (data.action === 'task') return { asin: job.asin, mode: job.mode, foreground: job.revealed, followVariant: job.followVariant, marketplace: job.marketplace || 'US' };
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
        if (!job.revealed && ['source', 'import'].includes(job.mode)) await chrome.tabs.remove(job.amazon).catch(() => {});
        return { accepted: true };
      }
      if (data.action === 'stage') {
        if (job.mode === 'source') await chrome.tabs.sendMessage(job.owner,
          { channel, requestId: job.requestId, stage: data.reason, observed }).catch(() => {});
        return { accepted: true };
      }
      if (data.action === 'attention') {
        if (job.mode === 'import' || job.mode === 'source') {
          await chrome.tabs.sendMessage(job.owner, { channel, requestId: job.requestId, attention: data.reason || 'verification' }).catch(/* 标签页操作失败时继续释放任务资源。 */ () => {});
          // Only an invalid/missing ZIP may automatically reveal an import tab.
          if (job.mode === 'import' && data.reason !== 'location') return { accepted: true };
        }
        if (!job.revealed) {
          await chrome.storage.session.set({ [key]: { ...job, revealed: true } });
          await chrome.tabs.update(job.amazon, { active: true }).catch(/* 标签页状态已变化时容许清理继续。 */ () => {});
        }
        return { accepted: true };
      }
      if (data.asin !== job.asin || typeof data.html !== 'string' || data.html.length > 6 * 1024 * 1024) break;
      const url = new URL(sender.url);
      if (!new RegExp(`^/(?:(?:[^/]+/)?dp|gp/product)/${job.asin}(?:/ref=[^/]*)?/?$`).test(url.pathname)) return { rejected: 'identity' };
      await finish(key, job, { html: data.html, source_url: sender.url, asin: job.asin });
      if (job.revealed || !['source', 'import'].includes(job.mode))
        await chrome.tabs.update(job.owner, { active: true }).catch(/* 忽略已不存在的标签页。 */ () => {});
      if (['source', 'import'].includes(job.mode) && !job.revealed)
        await chrome.tabs.remove(job.amazon).catch(/* 尽力完成页面清理。 */ () => {});
      return { accepted: true };
    }
    return {};
  })().then(reply, /* 以错误回执结束当前扩展请求。 */ (e) => reply({ error: e.message }));
  return true;
});
chrome.tabs.onRemoved.addListener(/* 页面关闭后按绑定标签查找受影响的会话任务。 */ async (id) => {
  const jobs = await chrome.storage.session.get(null);
  for (const [key, job] of Object.entries(jobs)) {
    if (!key.startsWith('capture:')) continue;
    if (job.owner === id) await chrome.storage.session.remove(key);
    else if (job.amazon === id) await finish(key, job, { error: '验证页面已关闭，本次抓取已取消。' });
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
