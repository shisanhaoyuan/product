async function stockWindow(marketplace) {
  const key = 'stock-window:' + marketplace;
  const id = (await chrome.storage.session.get(key))[key];
  if (Number.isInteger(id)) {
    const existing = await chrome.windows.get(id, { populate: true }).catch(() => null);
    if (existing) return existing;
  }
  const url = chrome.runtime.getURL('waiting.html');
  const win = await chrome.windows.create({ url, focused: false, type: 'normal' });
  const first = win?.tabs?.[0];
  if (!Number.isInteger(win?.id) || !Number.isInteger(first?.id))
    throw new Error('无法创建 ' + marketplace + ' 巡检专用窗口，请检查浏览器。');
  await chrome.storage.session.set({ [key]: win.id });
  // Reuse the initial page as slot 1, so a four-slot patrol does not open a fifth tab.
  await retainTab({ amazon: first.id, marketplace, stockWindow: win.id, waiting: true });
  return win;
}

// Reuse task binding, verification, cancellation and expiry from the common runtime.
importScripts('worker.js');
