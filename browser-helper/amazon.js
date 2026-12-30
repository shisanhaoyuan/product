// 监听当前商品页面并将采集结果回传插件。
// 加载中的临时空值和需要员工处理的页面状态要分开报告。
(/* 初始化此标签页的采集观察器，人工操作期间保留任务归属。 */ () => {
  // 已识别的复选框页面使用共用流程；其他验证保留人工处理。
  let checkpointStep, checkpointDenied = false, checkpointReleased = false, requestId;
  const stockOnly = chrome.runtime.getManifest?.().background?.service_worker === 'stock-worker.js';
  const channel = stockOnly ? 'catalog-stock-v1' : 'catalog-capture-v1';
  const locationHelp = stockOnly ? 'jiwu-stock-location-help' : 'jiwu-location-help';
  const variantHelp = stockOnly ? 'jiwu-stock-variant-help' : 'jiwu-variant-help';
  const send = message => chrome.runtime.sendMessage({ channel, requestId, ...message });
  let running = false, misses = 0, imageWait = 0, imageStable = 0, lastGallery = '';
  const locationState = globalThis.jiwuLocationState();
  /** 判断候选元素在本页是否可见，为采集状态的判断提供依据。 */
  const visible = node => node && node.getClientRects().length && getComputedStyle(node).visibility !== 'hidden';
  let sourceSnippet, identityWaitSince, observedIdentity;
  let lastStage = '';
  /** 阶段变化才通知商品库；普通采集进度保持在后台，人工处理沿用原有入口。 */
  async function report(task, stage, manual = false, observed = '') {
    const signature = stage + observed + manual;
    if (lastStage === signature) return;
    lastStage = signature;
    if (manual || task.mode === 'source' || task.mode === 'stock')
      await send({ action: manual ? 'attention' : 'stage', reason: stage, observed });
  }
  /** 让已绑定的商品库页面收到具体失败原因，然后结束这次监听。 */
  async function fail(reason, observed = '', replacementAsin = '') {
    try { await send({ action: 'failed', reason, observed, replacementAsin }); }
    finally { stop(); }
  }
  /** 结束本轮页面监听及定时工作，避免任务完成后继续报告旧状态。 */
  function stop() {
    clearInterval(timer);
    document.getElementById(locationHelp)?.remove();
    document.getElementById(variantHelp)?.remove();
  }
  const timer = setInterval(/* 前一轮观察结束后再读取任务，避免定时回调重叠。 */ async () => {
    if (running) return;
    running = true;
    try {
      const task = await send({ action: 'task' });
      if (!task?.asin) { if (++misses >= 4) stop(); return; }
      requestId = task.requestId;
      if (/^\/checkpoint\/continue\/?$/.test(location.pathname)) {
        identityWaitSince = undefined;
        if (!checkpointStep && !checkpointDenied) {
          const grant = await send({ action: 'checkpoint' });
          if (grant?.busy) { await report(task, 'verification'); return; }
          if (grant?.allowed && globalThis.jiwuCheckpointHandler) checkpointStep = globalThis.jiwuCheckpointHandler();
          else checkpointDenied = true;
        }
        const state = checkpointStep ? checkpointStep() : { state: 'manual' };
        if (state.state === 'manual' && !checkpointReleased) {
          await send({ action: 'checkpoint-release' });
          checkpointReleased = true;
        }
        await report(task, 'verification', state.state === 'manual');
        return;
      }
      if (task.checkpointAttempts && !checkpointReleased) {
        await send({ action: 'checkpoint-release' });
        checkpointReleased = true;
      }
      // Amazon 有时返回首页；由扩展核验任务后回到同一 ASIN，不另开标签页。
      if (task.checkpointAttempts && location.pathname === '/') {
        await send({ action: 'checkpoint-return' });
        return;
      }
      // 验证页的表单和提示可能延迟加载，先按当前 Amazon 标签页的实际路径识别。
      if (document.querySelector('form[action*="validateCaptcha"], input#captchacharacters') ||
          /sorry, we just need to make sure|click the button below to continue shopping|verify you are human|robot check|press and hold/i.test(document.body?.innerText || '')) {
        identityWaitSince = undefined;
        await report(task, 'verification', true);
        return;
      }
      const asins = [...document.querySelectorAll('input#ASIN')].map(/* 从商品输入节点读取身份候选。 */ el => el.value);
      const asin = asins[0];
      const pathAsin = /^\/(?:(?:[^/]+\/)?dp|gp\/product)\/([A-Z0-9]{10})(?:\/ref=[^/]*)?\/?$/.exec(location.pathname)?.[1];
      if (asin !== task.asin || asins.some(value => value !== asin) || pathAsin !== task.asin) {
        const observed = [pathAsin, ...asins].find(value => value !== task.asin && /^[A-Z0-9]{10}$/.test(value)) || '';
        // 页面切换时 URL 与隐藏 ASIN 可先后更新，候选变化后重新计时。
        const confirmed = observed && pathAsin === observed && asins.length > 0 && asins.every(value => value === observed);
        const signature = confirmed ? observed : 'pending:' + observed;
        if (signature !== observedIdentity) { observedIdentity = signature; identityWaitSince = undefined; }
        await report(task, observed ? 'variant' : 'identity', false, observed);
        if (task.foreground && observed && !task.followVariant) {
          // 员工主动打开的采集页可以直接切换子变体，后续仍由同一个任务核对并回传。
          let notice = document.getElementById(variantHelp);
          if (!notice) {
            notice = document.createElement('div');
            notice.id = variantHelp;
            notice.style.cssText = 'position:fixed;bottom:18px;left:18px;right:18px;z-index:2147483647;padding:14px;background:#fff5de;color:#482f08;border:1px solid #ba913e;font:16px/1.5 sans-serif';
            document.body.append(notice);
          }
          notice.textContent = `集物等待子变体 ${task.asin}，当前页面显示 ${observed}。请在此标签页选中目标变体，匹配后自动继续。`;
        }
        if (document.readyState === 'complete') {
          identityWaitSince ??= Date.now();
          if (Date.now() - identityWaitSince >= (task.followVariant && confirmed ? 6000 : 30000) &&
              (task.followVariant || !task.foreground || !observed))
            await fail(asins.length || observed ? 'identity' : 'missing_product', observed, confirmed ? observed : '');
        }
        return;
      }
      document.getElementById(variantHelp)?.remove();
      identityWaitSince = undefined;
      if (document.querySelector('form[action*="validateCaptcha"], input#captchacharacters')) return;
      const asinInput = document.createElement('input');
      asinInput.id = 'ASIN'; asinInput.setAttribute('value', asin);
      if (['source', 'import', 'stock'].includes(task.mode)) {
        const delivery = [...document.querySelectorAll('#glow-ingress-line2, #contextualIngressPtLabel_deliveryShortLine')]
          .filter(visible).map(/* 读取配送摘要的文本。 */ node => node.textContent).join(' ');
        const locationStatus = locationState(delivery, document.readyState === 'complete', Date.now(), task.marketplace);
        if (locationStatus === 'pending') { await report(task, 'postal'); return; }
        if (locationStatus === 'invalid') {
          await report(task, 'location', true);
          sourceSnippet = undefined;
          if (!document.getElementById(locationHelp)) {
            const banner = document.createElement('div');
            banner.id = locationHelp;
            banner.textContent = `集物采集已暂停：请点击 Amazon 左上角配送地址，设置${task.marketplace === 'CA' ? '加拿大邮编 M5V 3L9' : '美国邮编 10001'}并确认。完成后自动继续；本浏览器会保留地区设置，请勿使用无痕模式。`;
            banner.style.cssText = 'position:fixed;bottom:20px;left:20px;right:20px;z-index:2147483647;padding:18px;background:#e8f1fc;color:#172d48;border:2px solid #709ac7;border-radius:12px;font:16px/1.6 sans-serif;box-shadow:0 4px 20px #0003';
            document.body.append(banner);
          }
          return;
        }
        document.getElementById(locationHelp)?.remove();
        if (task.mode === 'stock') {
          // 同一校验、同一普通购买区。只交付库存文字和已核验的邮编。
          sourceSnippet ??= globalThis.jiwuOfferReader('stock');
          const stock = sourceSnippet();
          if (!stock) { await report(task, 'offer'); return; }
          const result = await send({ action: 'page', asin, availability: stock.availability, reason: stock.reason,
            postal: task.marketplace === 'CA' ? 'M5V 3L9' : '10001' });
          if (result?.accepted) stop();
          else if (result?.rejected) await fail(result.rejected);
          return;
        }
        // 邮编核对后才启动报价等待。读取器自行等待异步报价，促销倒计时变化不应阻止回传。
        sourceSnippet ??= globalThis.jiwuOfferReader();
        const snippet = sourceSnippet();
        if (!snippet) { await report(task, 'offer'); return; }
        await report(task, 'gallery');
        const gallery = globalThis.jiwuImageGallery();
        if (gallery.signature === lastGallery) imageStable++;
        else imageStable = 0;
        lastGallery = gallery.signature;
        imageWait++;
        if (imageStable < 2 && imageWait < 8) return;
        const html = asinInput.outerHTML + snippet + globalThis.jiwuProductDetails() + gallery.html;
        if (html.length > 6 * 1024 * 1024) { await fail('size'); return; }
        const result = await send({ action: 'page', asin, html });
        if (result?.accepted) stop();
        else if (result?.rejected) await fail(result.rejected);
        return;
      }
      const gallery = globalThis.jiwuImageGallery();
      if (gallery.signature === lastGallery) imageStable++;
      else imageStable = 0;
      lastGallery = gallery.signature;
      imageWait++;
      if (imageStable < 2 && imageWait < 8) return;
      const html = asinInput.outerHTML + gallery.html;
      if (html.length > 6 * 1024 * 1024) { await fail('size'); return; }
      const result = await send({ action: 'page', asin, html });
      if (result?.accepted) stop();
      else if (result?.rejected) await fail(result.rejected);
    } catch { await fail('reader').catch(() => {}); }
    finally { running = false; }
  }, 1500);
  setTimeout(/* 超时后停止本页观察。 */ () => stop(), 600000);
})();
