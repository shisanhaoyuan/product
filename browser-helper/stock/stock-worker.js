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

// 只看当前专窗内、插件登记过的空闲页。地址暂不可读时保留登记，下轮再核对。
function reusableStockTab(tab, idle, marketplace, windowId) {
  if (!idle || idle.marketplace !== marketplace || idle.stockWindow !== windowId) return false;
  const url = tab.pendingUrl || tab.url;
  if (idle.waiting && (!url || url === chrome.runtime.getURL('waiting.html'))) return true;
  try {
    const current = new URL(url);
    const origin = marketplace === 'CA' ? 'https://www.amazon.ca' : 'https://www.amazon.com';
    return current.origin === origin && !/^\/(?:ap\/|gp\/(?:cart|buy)\/|checkout)/.test(current.pathname);
  } catch { return false; }
}

// 探测与实际分配使用同一份计算；已占用的标签不能再算作空位。
async function stockCapacity(marketplace) {
  const win = await stockWindow(marketplace);
  const jobs = await chrome.storage.session.get(null);
  const used = new Set();
  let active = 0;
  for (const [key, job] of Object.entries(jobs)) {
    if (!key.startsWith('capture:') || job.mode !== 'stock') continue;
    if (job.marketplace === marketplace) {
      if (job.expires <= Date.now()) {
        await expire(key, job);
        jobs[idleKey(job.amazon)] = job;
        continue;
      }
      active++;
    }
    used.add(job.amazon);
  }
  if (active >= 4) return { helperCode: 'slots_full', error: marketplace + ' 已有四个巡检任务，请检查是否在其他页面重复启动。' };
  const reusable = win.tabs.filter(tab => !used.has(tab.id) &&
    reusableStockTab(tab, jobs[idleKey(tab.id)], marketplace, win.id));
  const available = Math.min(4 - active, reusable.length + Math.max(0, 4 - win.tabs.length));
  if (!available) return { helperCode: 'window_full', error: marketplace + ' 巡检窗口暂无空位，请检查窗口中是否有非巡检页面。' };
  const idle = reusable.length ? jobs[idleKey(reusable[0].id)] : undefined;
  return { win, idle, available };
}

// Reuse task binding, verification, cancellation and expiry from the common runtime.
importScripts('worker.js');
