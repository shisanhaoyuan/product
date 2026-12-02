// 监听当前商品页面并将采集结果回传插件。
// 加载中的临时空值和需要员工处理的页面状态要分开报告。
(/* 初始化此标签页的采集观察器，人工操作期间保留任务归属。 */ () => {
  // Observe the page only. All CAPTCHA interaction remains with the user.
  let running = false, misses = 0, imageWait = 0, imageStable = 0, lastGallery = '';
  const locationState = globalThis.jiwuLocationState();
  /** 判断候选元素在本页是否可见，为采集状态的判断提供依据。 */
  const visible = node => node && node.getClientRects().length && getComputedStyle(node).visibility !== 'hidden';
  let sourceSnippet;
  /** 结束本轮页面监听及定时工作，避免任务完成后继续报告旧状态。 */
  function stop() {
    clearInterval(timer);
    document.getElementById('jiwu-location-help')?.remove();
  }
  const timer = setInterval(/* 前一轮观察结束后再读取任务，避免定时回调重叠。 */ async () => {
    if (running) return;
    running = true;
    try {
      const task = await chrome.runtime.sendMessage({ channel: 'catalog-capture-v1', action: 'task' });
      if (!task?.asin) { if (++misses >= 4) stop(); return; }
      if (document.querySelector('form[action*="validateCaptcha"], input#captchacharacters') ||
          /sorry, we just need to make sure|click the button below to continue shopping|verify you are human|robot check|press and hold/i.test(document.body?.innerText || '')) {
        await chrome.runtime.sendMessage({ channel: 'catalog-capture-v1', action: 'attention', reason: 'verification' });
        return;
      }
      const asins = [...document.querySelectorAll('input#ASIN')].map(/* 从商品输入节点读取身份候选。 */ el => el.value);
      const asin = asins[0];
      if (asin !== task.asin || asins.some(/* 身份候选不一致时停止将本页作为目标商品。 */ value => value !== asin) ||
          !new RegExp(`/(?:[^/]+/)?dp/${asin}/?$`).test(location.pathname)) return;
      if (document.querySelector('form[action*="validateCaptcha"], input#captchacharacters')) return;
      const asinInput = document.createElement('input');
      asinInput.id = 'ASIN'; asinInput.setAttribute('value', asin);
      if (task.mode === 'source' || task.mode === 'import') {
        const delivery = [...document.querySelectorAll('#glow-ingress-line2, #contextualIngressPtLabel_deliveryShortLine')]
          .filter(visible).map(/* 读取配送摘要的文本。 */ node => node.textContent).join(' ');
        const locationStatus = locationState(delivery, document.readyState === 'complete', Date.now(), task.marketplace);
        if (locationStatus === 'pending') return;
        if (locationStatus === 'invalid') {
          await chrome.runtime.sendMessage({ channel: 'catalog-capture-v1', action: 'attention', reason: 'location' });
          sourceSnippet = undefined;
          if (!document.getElementById('jiwu-location-help')) {
            const banner = document.createElement('div');
            banner.id = 'jiwu-location-help';
            banner.textContent = `集物采集已暂停：请点击 Amazon 左上角配送地址，设置${task.marketplace === 'CA' ? '加拿大邮编 M5V 3L9' : '美国邮编 10001'}并确认。完成后自动继续；本浏览器会保留地区设置，请勿使用无痕模式。`;
            banner.style.cssText = 'position:fixed;bottom:20px;left:20px;right:20px;z-index:2147483647;padding:18px;background:#e8f1fc;color:#172d48;border:2px solid #709ac7;border-radius:12px;font:16px/1.6 sans-serif;box-shadow:0 4px 20px #0003';
            document.body.append(banner);
          }
          return;
        }
        document.getElementById('jiwu-location-help')?.remove();
        // 邮编核对后才启动报价等待。读取器自行等待异步报价，促销倒计时变化不应阻止回传。
        sourceSnippet ??= globalThis.jiwuOfferReader();
        const snippet = sourceSnippet();
        if (!snippet) return;
        const gallery = globalThis.jiwuImageGallery();
        if (gallery.signature === lastGallery) imageStable++;
        else imageStable = 0;
        lastGallery = gallery.signature;
        imageWait++;
        if (imageStable < 2 && imageWait < 8) return;
        const html = asinInput.outerHTML + snippet + globalThis.jiwuProductDetails() + gallery.html;
        if (html.length > 6 * 1024 * 1024) return;
        const result = await chrome.runtime.sendMessage({ channel: 'catalog-capture-v1', action: 'page', asin, html });
        if (result?.accepted) stop();
        return;
      }
      const gallery = globalThis.jiwuImageGallery();
      if (gallery.signature === lastGallery) imageStable++;
      else imageStable = 0;
      lastGallery = gallery.signature;
      imageWait++;
      if (imageStable < 2 && imageWait < 8) return;
      const html = asinInput.outerHTML + gallery.html;
      if (html.length > 6 * 1024 * 1024) return;
      const result = await chrome.runtime.sendMessage({ channel: 'catalog-capture-v1', action: 'page', asin, html });
      if (result?.accepted) stop();
    } catch { stop(); }
    finally { running = false; }
  }, 1500);
  setTimeout(/* 超时后停止本页观察。 */ () => stop(), 600000);
})();
