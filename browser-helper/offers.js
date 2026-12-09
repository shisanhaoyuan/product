// 报价列表按异步页面状态读取。
// 保留当前商品及卖家范围，避免将加载中的结果当成最终报价。
// Stateful, read-only offer expansion. Shared with the server browser.
/** 构造本页的报价读取器，保留异步加载的卖家与报价状态。 */
globalThis.jiwuOfferReader = function () {
  // display:contents / zero-height wrappers can have visible descendants.
  /** 在报价区域内判断候选节点是否可见。 */
  const visible = node => node && !node.hidden && getComputedStyle(node).display !== 'none' &&
    getComputedStyle(node).visibility !== 'hidden' && (node.getClientRects().length ||
      [...node.querySelectorAll('*')].some(/* 子节点实际可见时也视为报价区域可见。 */ child => child.getClientRects().length && getComputedStyle(child).visibility !== 'hidden'));
  const started = Date.now();
  let quoteSignature = '', quoteStable = 0;

  let regularSelected = false, opened = false, ticks = 0, last = '', stable = 0;
  return /* 逐次读取当前页面已展示的报价和身份片段。 */ function () {
    const regular = [...document.querySelectorAll('#rightCol label, #rightCol button, #rightCol a, #rightCol span')]
      .find(/* 定位可见的常规价格标签。 */ node => visible(node) && /^(?:Regular|Non[-\s]Deal)\s+Price$/i.test(node.textContent.trim()));
    if (!regularSelected && regular) {
      regularSelected = true;
      const header = regular.closest('.a-accordion-row');
      if (!(header?.getAttribute('aria-expanded') === 'true' || header?.closest('.a-accordion-active'))) {
        (header || regular).click();
        return '';
      }
    }
    const entries = [...new Set([...document.querySelectorAll('#aod-ingress-link, #olpLinkWidget_feature_div a, #buybox-see-all-buying-choices a, [data-action="show-all-offers-display"]'),
      ...[...document.querySelectorAll('a,button')].filter(/* 找出其他卖家或购买选项入口。 */ node => /^(?:Other sellers on Amazon|See All Buying Options)$/i.test(node.textContent.trim()))])].filter(visible);
    const panel = document.querySelector('#aod-offer-list');
    const panelVisible = panel && (visible(panel) || visible(panel.closest('#aod-container')));
    let incomplete = false;
    if (entries.length || panelVisible) {
      ticks++;
      if (!panelVisible) {
        if (!opened) { opened = true; entries[0]?.click(); }
        if (ticks < 24) return '';
        incomplete = true;
      } else {
        const more = document.querySelector('#aod-show-more-offers');
        const loading = [...(panel.closest('#aod-container') || panel.parentElement).querySelectorAll('[aria-busy="true"], .a-spinner-wrapper')].some(visible);
        let scroll = panel;
        while (scroll && !(scroll.scrollHeight > scroll.clientHeight + 2 && /auto|scroll/.test(getComputedStyle(scroll).overflowY))) scroll = scroll.parentElement;
        const moved = scroll && scroll.scrollTop + scroll.clientHeight < scroll.scrollHeight - 2;
        if (scroll) scroll.scrollTop = scroll.scrollHeight;
        const hasMore = visible(more);
        if (hasMore) more.click();
        const signature = panel.textContent;
        stable = !loading && !moved && !hasMore && signature === last ? stable + 1 : 0;
        last = signature;
        if (stable < 2) { if (ticks < 24) return ''; incomplete = true; }
      }
    }
    /** 剔除不属于有效报价范围的节点，防止误读无关金额。 */
    function excluded(node) {
      for (let p = node; p; p = p.parentElement) {
        if (/primeSavings|recommend|sponsored/i.test(p.id || '')) return true;
        if (p.matches('.a-accordion-row') && !(p.getAttribute('aria-expanded') === 'true' ||
            (p.getAttribute('aria-expanded') !== 'false' && p.closest('.a-accordion-active')))) return true;
        const style = getComputedStyle(p);
        // a-offscreen is an accessible price, not an inactive offer.
        if (p.hidden || style.display === 'none' || style.visibility === 'hidden') return true;
      }
      return false;
    }
    /** 复制指定报价节点的内容以供解析，避免破坏页面原结构。 */
    function clone(node) {
      const result = node.cloneNode(true), originals = [...node.querySelectorAll('*')], copies = [...result.querySelectorAll('*')];
      originals.forEach(/* 只从副本剔除无关报价内容。 */ (child, i) => { if (excluded(child)) copies[i].remove(); });
      // Keep only identity inputs. No cart/session tokens leave the browser.
      result.querySelectorAll('input').forEach(/* 副本中的输入框仅保留商品标识。 */ input => {
        if (!/^(?:asin|items\[0\.base\]\[asin\])$/i.test(input.name || '')) input.remove();
      });
      // Seller and delivery text can live inside buttons. Keep their text, strip actions.
      result.querySelectorAll('script,style,iframe').forEach(/* 从副本移除无关节点。 */ node => node.remove());
      for (const el of [result, ...result.querySelectorAll('*')]) {
        for (const attr of [...el.attributes]) {
          if (!['id','class','style','hidden','aria-hidden','aria-expanded','data-a-strike','tabular-attribute-name',
                'data-csa-c-delivery-price','name','value','data-asin'].includes(attr.name)) el.removeAttribute(attr.name);
        }
      }
      return result;
    }
    const wrapper = document.createElement('section'); wrapper.id = 'catalog-main-offer';
    const asin = document.querySelector('#ASIN, input[name="ASIN"]')?.value;
    const reference = document.createElement('section');
    reference.id = 'catalog-selected-variant-reference';
    reference.setAttribute('data-asin', asin || '');
    const referenceTexts = new Set();
    const cards = document.querySelectorAll('[id^="variation_"] .swatchSelect, [id^="variation_"] .a-button-selected, #twister [aria-checked="true"], #twister_feature_div [aria-selected="true"]');
    for (const selected of cards) {
      const card = selected.closest('[data-asin], [data-defaultasin]') || selected;
      const cardAsin = card.getAttribute('data-asin') || card.getAttribute('data-defaultasin');
      if (!asin || cardAsin !== asin || !visible(card) || excluded(card)) continue;
      for (const node of card.querySelectorAll('span, s, del, strike')) {
        if (excluded(node)) continue;
        let struck = false;
        for (let parent = node; parent && card.contains(parent); parent = parent.parentElement) {
          if (parent.matches('s, del, strike, [data-a-strike="true"], .a-text-price') ||
              getComputedStyle(parent).textDecorationLine.includes('line-through')) struck = true;
        }
        const text = node.textContent.trim();
        if (struck && /^(?:(?:US|USD|CA|CAD|CDN|C)\s*)?\$\s*[0-9]+(?:,[0-9]{3})*(?:\.[0-9]{2})?$/.test(text))
          referenceTexts.add(text);
      }
    }
    for (const text of referenceTexts) {
      const price = document.createElement('s'), label = document.createElement('span');
      label.className = 'a-offscreen'; label.textContent = text;
      price.append(label); reference.append(price);
    }
    const selectors = ['#corePriceDisplay_desktop_feature_div', '#corePrice_feature_div', '#apex_desktop', '#apex_mobile', '#corePrice_desktop', '#corePrice_mobile_feature_div', '#desktop_buybox', '#buybox', '#buybox_feature_div', '#mobile_buybox',
      '#merchant-info', '#merchantInfoFeature_feature_div', '#tabular-buybox', '#sellerProfileTriggerId', '[tabular-attribute-name="Sold by"]', '#deliveryBlockMessage', '#deliveryMessageMirId',
      '#price_inside_buybox', '#newBuyBoxPrice', '#priceblock_ourprice', '#priceblock_dealprice',
      '[id^="mir-layout-DELIVERY_BLOCK-slot-PRIMARY_DELIVERY_MESSAGE"]'];
    const nodes = [...new Set(selectors.flatMap(/* 汇集各报价区域中的候选节点。 */ s => [...document.querySelectorAll(s)]))].filter(/* 仅保留当前可见且属于报价的节点。 */ node => visible(node) && !excluded(node));
    for (const node of nodes) if (!nodes.some(/* 排除已包含在另一个候选区域中的重复片段。 */ other => other !== node && other.contains(node))) wrapper.append(clone(node));
    const priceNodes = wrapper.querySelectorAll('.a-price, .a-offscreen, .apex-pricetopay-accessibility-label, .apex-basisprice-offscreen-label, #price_inside_buybox, #priceblock_ourprice, #priceblock_dealprice');
    const hasPrice = referenceTexts.size > 0 || [...priceNodes].some(/* 检查报价文本是否有明确币种或金额标记。 */ node => /(?:\$|CAD|USD)\s*[0-9]/.test(node.textContent));
    const unavailable = /currently unavailable|out of stock/i.test(document.querySelector('#availability')?.textContent || '');
    const signature = wrapper.textContent + reference.textContent;
    quoteStable = signature === quoteSignature ? quoteStable + 1 : 0;
    quoteSignature = signature;
    // Stable empty HTML is not a completed offer. Wait for hydration (bounded),
    // then preserve partial data and diagnostics instead of dropping the product.
    const elapsed = Date.now() - started;
    if (elapsed < 30000 && (!hasPrice && !unavailable || document.readyState !== 'complete' || quoteStable < 2)) return '';
    let state = 'price_missing_after_wait';
    if (hasPrice) state = 'price_present';
    else if (unavailable) state = 'unavailable';
    else if (/to see (?:product details|(?:the )?price),? add this item to your cart/i.test(wrapper.textContent)) state = 'cart_disclosure';
    wrapper.setAttribute('data-collector-offer-state', state);
    wrapper.setAttribute('data-collector-offer-nodes', String(nodes.length));
    const location = document.querySelector('#glow-ingress-line2, #contextualIngressPtLabel_deliveryShortLine');
    if (incomplete) wrapper.setAttribute('data-offers-incomplete', 'true');
    return wrapper.outerHTML + reference.outerHTML + (location?.outerHTML || '') + (panelVisible ? clone(panel).outerHTML : '');
  };
};
