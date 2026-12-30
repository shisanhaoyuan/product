(() => {
  if (globalThis.catalogCaptureBridge) return;
  globalThis.catalogCaptureBridge = true;
  const stockOnly = chrome.runtime.getManifest().background.service_worker === 'stock-worker.js';
  const channel = stockOnly ? 'catalog-stock-v1' : 'catalog-capture-v1';
  window.addEventListener('message', async (event) => {
    if (event.source !== window || event.origin !== location.origin || event.data?.channel !== channel) return;
    const data = event.data;
    if (stockOnly !== (data.mode === 'stock')) return;
    if (!['probe', 'start', 'cancel', 'reveal', 'stock-window'].includes(data.action)) return;
    try {
      const result = await chrome.runtime.sendMessage({ ...data, channel });
      window.postMessage({ ...result, channel, action: 'reply', requestId: data.requestId }, location.origin);
    } catch {
      window.postMessage({ channel, action: 'reply', requestId: data.requestId,
        ...(stockOnly ? { helperCode: 'helper_disconnected' } : {}),
        error: '采集插件连接已失效，请刷新商品库页面；若刚更新插件，请先在扩展管理中重新加载。' }, location.origin);
    }
  });
  chrome.runtime.onMessage.addListener((data) => {
    if (data.channel === channel) window.postMessage({ ...data, action: 'result' }, location.origin);
  });
})();
