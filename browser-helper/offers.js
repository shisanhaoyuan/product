// 插件与后台浏览器共用：只在当前商品 Buy Box 内切换到普通购买。
globalThis.jiwuOfferReader = function (mode) {
  // display:contents / zero-height wrappers can have visible descendants.
  /** 在报价区域内判断候选节点是否可见。 */
  const visible = node => node && !node.hidden && getComputedStyle(node).display !== 'none' &&
    getComputedStyle(node).visibility !== 'hidden' && (node.getClientRects().length ||
      [...node.querySelectorAll('*')].some(/* 子节点实际可见时也视为报价区域可见。 */ child => child.getClientRects().length && getComputedStyle(child).visibility !== 'hidden'));
  const started = Date.now();
  let quoteSignature = '', quoteStable = 0;
  let referenceAsin = '';
  const drawer = '[id^="aod-" i], [id*="otherSellers" i], [id*="all-offers" i], [id^="buybox-see-all-buying-choices"], #olpLinkWidget_feature_div, [data-action="show-all-offers-display"], a[href*="offer-listing"], a[href*="aod"]';
  const box = '#buyBoxAccordion, [id^="newAccordionRow"], #desktop_buybox, #buybox, #buybox_feature_div, #mobile_buybox';
  const stockSelector = '#availability, #availabilityInsideBuyBox_feature_div, #availability_feature_div, #outOfStock';
  const rowSelector = '.a-accordion-row, [role="button"][aria-expanded], button[aria-expanded], [aria-controls][aria-expanded]';
  const regularLabel = /\b(?:one[-\s]?time (?:purchase|payment)|buy new|(?:regular|non[-\s]deal) price)\b/i;
  let clicked = false;
  return function () {
    const asin = document.querySelector('#ASIN, input[name="ASIN"]')?.value || '';
    if (referenceAsin !== asin) {
      referenceAsin = asin; clicked = false;
      quoteSignature = ''; quoteStable = 0;
    }
    const labelMatches = node => regularLabel.test(node.innerText || '') ||
      [...node.querySelectorAll('label, span')].some(child => visible(child) && regularLabel.test(child.innerText || ''));
    const header = [...document.querySelectorAll(rowSelector)].find(node =>
      node.closest(box) && !node.closest(drawer) && !node.closest('a[href], [id*="recommend" i], [id*="sponsored" i]') &&
      visible(node) && labelMatches(node) &&
      !/see all buying options|other sellers on amazon|new \(\d+\) from/i.test(node.innerText) &&
      !node.querySelector(drawer));
    const panel = header?.closest('[id^="newAccordionRow"]') || header?.closest('.a-box, .a-accordion-active') || header;
    const indicator = header?.matches('[aria-expanded]') ? header : header?.querySelector('[aria-expanded]');
    const controlledId = indicator?.getAttribute('aria-controls');
    const controlled = controlledId ? document.getElementById(controlledId) : null;
    const purchaseBox = header?.closest('#desktop_buybox, #buybox, #buybox_feature_div, #mobile_buybox, #buyBoxAccordion') || panel;
    const unsafeTarget = controlledId && (/^(?:aod-|olp|buybox-see-all)|otherSellers|all-offers/i.test(controlledId) ||
      (controlled && (!purchaseBox.contains(controlled) || controlled.closest(drawer))));
    const expanded = indicator ? indicator.getAttribute('aria-expanded') === 'true'
      : !!header?.closest('.a-accordion-active') || !!header?.querySelector('input:checked');
    // Never infer success from a click. A failed or still-loading switch must not
    // expose the previous subscription, used or Prime offer as the regular price.
    const unconfirmed = !!(header || clicked) && (!expanded || (controlledId &&
      (!controlled || unsafeTarget || !visible(controlled))));
    if (unconfirmed && !clicked && header) {
      clicked = true;
      const control = indicator || header;
      if (!expanded && !control.closest(drawer) && !unsafeTarget &&
          !control.closest('a[href],input[type="submit"],button[type="submit"],form button:not([type])'))
        control.click();
      return '';
    }
    if (unconfirmed && Date.now() - started < 30000) return '';
    /** 剔除不属于有效报价范围的节点，防止误读无关金额。 */
    function excluded(node) {
      for (let p = node; p; p = p.parentElement) {
        if (p.matches(drawer) || (asin && p.dataset?.asin && p.dataset.asin !== asin)) return true;
        if (p.matches('.prime-signup-ingress, [id^="olp"]')) return true;
        if (/recommend|sponsored/i.test(p.id || '') || /primeSavings|snsAccordion|usedAccordion|businessPrice|coupon|twister|^variation_/i.test(p.id || '')) return true;
        if (p.matches('.a-accordion-row') && p !== header && !p.contains(header) &&
            (header || p.getAttribute('aria-expanded') === 'false' ||
             (p.getAttribute('aria-expanded') !== 'true' && !p.closest('.a-accordion-active')))) return true;
        const style = getComputedStyle(p);
        // a-offscreen is an accessible price, not an inactive offer.
        if (p.hidden || style.display === 'none' || style.visibility === 'hidden') return true;
      }
      return false;
    }
    if (mode === 'stock') {
      const elapsed = Date.now() - started;
      const selected = controlled || panel;
      const owner = selected?.closest('#desktop_buybox, #buybox, #buybox_feature_div, #mobile_buybox');
      const eligible = node => !unconfirmed && visible(node) && !excluded(node) &&
        !node.closest('[id*="usedBuyBox" i], [id*="subscribe" i], [id*="prime" i], [aria-hidden="true"], .a-offscreen, [id^="sp_detail"], [id^="similarities"]') &&
        (!selected || selected.contains(node) || (owner?.contains(node) &&
          !node.closest('#buyBoxAccordion, [id^="newAccordionRow"], .a-accordion-row, [role="tabpanel"]')));
      const clean = node => (node.innerText || '').replace(/[\u200b-\u200d\ufeff]/g, '').replace(/\s+/g, ' ').trim();
      const nodes = [...document.querySelectorAll(stockSelector + ', #availabilityInsideBuyBox, #availability-string')].filter(eligible);
      // A color class alone is not stock evidence. Only accept standalone stock phrases
      // in the main purchase area, never suggestion cards or other variants.
      if (!nodes.some(clean) && !unconfirmed) {
        for (const n of document.querySelectorAll(':is(#desktop_qualifiedBuyBox,#qualifiedBuybox,#buybox,#mobile_buybox) :is(.a-color-success,.a-color-price,[data-feature-name="availability"])')) {
          if (eligible(n) && /^(?:in stock|currently unavailable|out of stock|(?:only )?\d+ (?:left in stock|in stock)(?:[ (–-].*)?)[.!]?$/i.test(clean(n))) nodes.push(n);
        }
      }
      const candidates = nodes.filter(clean);
      const messages = candidates.filter(n => !candidates.some(other => other !== n && n.contains(other))).map(clean);
      const distinct = new Map(messages.map(t => [t.toLowerCase().replace(/[.!。]+$/, '').trim(), t]));
      // A count qualified by "in stock" is more precise than an adjacent generic label.
      if ([...distinct.keys()].some(t => /^(?:only )?\d+ (?:left in stock|in stock)\b|^in stock\s*:\s*\d+\b/.test(t)))
        distinct.delete('in stock');
      const text = distinct.size === 1 ? [...distinct.values()][0] : '';
      const ready = document.readyState !== 'loading' && text && text.length <= 300;
      quoteStable = ready && text === quoteSignature ? quoteStable + 1 : 0;
      quoteSignature = ready ? text : '';
      // Images, video and ads can keep the load event pending after a stable buy box.
      if (ready && quoteStable >= 1) return { availability: text };
      if (elapsed < 30000 || (ready && elapsed < 36000)) return null;
      const reason = unconfirmed ? 'unconfirmed' : distinct.size > 1 ? 'conflict' :
        text ? 'unstable' : 'missing';
      return { availability: '', reason };
    }
    /** 复制指定报价节点的内容以供解析，避免破坏页面原结构。 */
    function clone(node) {
      const result = node.cloneNode(true), originals = [...node.querySelectorAll('*')], copies = [...result.querySelectorAll('*')];
      originals.forEach((child, i) => {
        if (excluded(child)) copies[i].remove();
        else if (getComputedStyle(child).textDecorationLine.includes('line-through'))
          copies[i].setAttribute('data-a-strike', 'true');
        else if (child === header) copies[i].setAttribute('aria-expanded', 'true');
      });
      if (node === header) result.setAttribute('aria-expanded', 'true');
      // Keep only identity inputs. No cart/session tokens leave the browser.
      result.querySelectorAll('input').forEach(/* 副本中的输入框仅保留商品标识。 */ input => {
        if (/^(add-to-cart-button|buy-now-button)$/.test(input.id)) {
          const marker = document.createElement('span'); marker.id = input.id; input.replaceWith(marker);
        } else if (!/^(?:asin|items\[0\.base\]\[asin\])$/i.test(input.name || '')) input.remove();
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
    const selectors = ['#buyBoxAccordion', '#pep_feature_div', '#primeExclusivePricingMessage', '[id^="newAccordionRow"]','#corePriceDisplay_desktop_feature_div', '#corePrice_feature_div', '#apex_desktop', '#apex_mobile', '#corePrice_desktop', '#corePrice_mobile_feature_div', '#desktop_buybox', '#buybox', '#buybox_feature_div', '#mobile_buybox',
      '#merchant-info', '#merchantInfoFeature_feature_div', '#fulfillerInfoFeature_feature_div', '#tabular-buybox', '#sellerProfileTriggerId', stockSelector,
      '[tabular-attribute-name="Ships from"]', '[tabular-attribute-name="Ships from and sold by"]', '[tabular-attribute-name="Sold by"]', '#deliveryBlockMessage', '#deliveryMessageMirId',
      '#price_inside_buybox', '#newBuyBoxPrice', '#priceblock_ourprice', '#priceblock_dealprice',
      '[id^="mir-layout-DELIVERY_BLOCK-slot-PRIMARY_DELIVERY_MESSAGE"]'];
    const nodes = (panel ? [controlled || panel] : [...document.querySelectorAll(selectors.join(','))])
      .filter(node => visible(node) && !excluded(node));
    if (unconfirmed) wrapper.setAttribute('data-regular-unconfirmed', 'true');
    else for (const node of nodes) {
      if (!nodes.some(other => other !== node && other.contains(node))) wrapper.append(clone(node));
    }
    // 普通购买区有时将库存放在折叠面板旁。只补可见的同一购买框库存文字，不带入其他报价。
    const selected = controlled || panel;
    if (selected && wrapper.firstElementChild && !wrapper.querySelector(stockSelector)?.textContent.trim()) {
      const owner = selected.closest('#desktop_buybox, #buybox, #buybox_feature_div, #mobile_buybox');
      const nearby = [...(owner?.querySelectorAll(stockSelector) || [])].filter(node =>
        visible(node) && !excluded(node) && !selected.contains(node) && !node.contains(selected) &&
        !node.closest('#buyBoxAccordion, [id^="newAccordionRow"], .a-accordion-row, [role="tabpanel"]') &&
        !node.closest('[id*="usedBuyBox" i], [id*="subscribe" i], [id*="prime" i]'));
      const messages = [...new Set(nearby.map(node => node.innerText.trim()).filter(Boolean))];
      if (messages.length === 1) {
        const stock = document.createElement('span');
        stock.id = 'availability';
        stock.textContent = messages[0];
        wrapper.firstElementChild.append(stock);
      }
    }
    const priceNodes = wrapper.querySelectorAll('.a-price, .a-offscreen, .apex-pricetopay-accessibility-label, .apex-basisprice-offscreen-label, #price_inside_buybox, #priceblock_ourprice, #priceblock_dealprice');
    const hasPrice = [...priceNodes].some(/* 检查报价文本是否有明确币种或金额标记。 */ node => /(?:\$|CAD|USD)\s*[0-9]/.test(node.textContent));
    const availability = [...wrapper.querySelectorAll(stockSelector)].map(node => node.textContent.trim()).join(' ').trim();
    const unavailable = /currently unavailable|out of stock/i.test(availability);
    const signature = wrapper.textContent;
    quoteStable = signature === quoteSignature ? quoteStable + 1 : 0;
    quoteSignature = signature;
    // Stable empty HTML is not a completed offer. Wait for hydration (bounded),
    // then preserve partial data and diagnostics instead of dropping the product.
    const elapsed = Date.now() - started;
    const optionsOnly = !hasPrice && !header && [...document.querySelectorAll(drawer)].some(visible);
    if (hasPrice && !availability && elapsed < 5000) return '';
    if (elapsed < 30000 && (!hasPrice && !unavailable && !optionsOnly || document.readyState !== 'complete' || quoteStable < 2)) return '';
    let state = 'price_missing_after_wait';
    if (hasPrice) state = 'price_present';
    else if (unavailable) state = 'unavailable';
    else if (/to see (?:product details|(?:the )?price),? add this item to your cart/i.test(wrapper.textContent)) state = 'cart_disclosure';
    wrapper.setAttribute('data-collector-offer-state', state);
    wrapper.setAttribute('data-collector-offer-nodes', String(nodes.length));
    const location = document.querySelector('#glow-ingress-line2, #contextualIngressPtLabel_deliveryShortLine');
    return wrapper.outerHTML + (location?.outerHTML || '');
  };
};
