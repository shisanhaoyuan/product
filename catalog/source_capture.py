# 从商品页提取可追溯的报价、卖家及配送信息，按 ASIN 保存采集记录。
"""ASIN-bound source observations, stored separately from ERP prices and evidence."""
from .amazon_markets import product_path_matches, market_config, source_market, location_matches, product_url
from .amazon_pricing import usable_quote
from .source_prices import homepage_quote
from .listing_stock import AMAZON_MIN_STOCK, availability_state, web_inventory
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from html.parser import HTMLParser
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request

from .database import write_lock
from . import keepa_patrol
from .images import (BrowserCaptureInput, CaptureInput, HumanVerificationRequired,
                     ProductHTML, fetch_amazon_page, needs_verification)


# 按目标子项和请求选项读取商品来源页面的数据。
class SourceCaptureInput(CaptureInput):
    background: bool = False


# 初始化按商品、ASIN 与观察时间保存来源采集记录的表。
def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS source_captures(
        id TEXT PRIMARY KEY, listing_id TEXT NOT NULL REFERENCES listings(id),
        variant_sku TEXT NOT NULL, asin TEXT NOT NULL, captured_at TEXT NOT NULL,
        actor_id INTEGER, data_json TEXT NOT NULL)''')
    db.execute('''CREATE INDEX IF NOT EXISTS source_capture_target
        ON source_captures(listing_id,variant_sku,asin,captured_at)''')
    db.execute('''CREATE INDEX IF NOT EXISTS source_capture_latest_asin
        ON source_captures(listing_id,asin,captured_at DESC,id DESC)''')
    db.execute('CREATE INDEX IF NOT EXISTS capture_asin_time ON source_captures(asin,captured_at DESC)')
    keepa_patrol.initialize(db)
    db.execute('INSERT INTO migrations VALUES(8) ON CONFLICT DO NOTHING')


class Node:
    # 建立含标签、属性、父节点及子内容的轻量页面节点。
    def __init__(self, tag='', attrs=(), parent=None):
        self.tag, self.attrs, self.parent = tag, dict(attrs), parent
        self.parts = []

    # 根据节点与其上下文判断内容是否隐藏。
    def hidden(self):
        style = self.attrs.get('style', '').replace(' ', '').lower()
        return ('hidden' in self.attrs
                or 'display:none' in style or 'visibility:hidden' in style
                or 'aok-hidden' in self.attrs.get('class', '').split())

    # 遍历当前节点及其后代，供限定范围的搜索使用。
    def nodes(self):
        if self.hidden():
            return
        yield self
        for part in self.parts:
            if isinstance(part, Node):
                yield from part.nodes()

    # 递归合并当前节点的可用文字，供报价解析器识别金额与标签。
    def text(self):
        if self.hidden() or self.tag in {'script', 'style'}:
            return ''
        return ' '.join(' '.join(p.text() if isinstance(p, Node) else p
                                 for p in self.parts).split())

    # 在当前树内按指定 ID 收集节点，保留页面中的重复候选。
    def ids(self, *ids):
        return [n for n in self.nodes() if n.attrs.get('id') in ids]


class Document(HTMLParser):
    # 把商品页 HTML 转换为供限定范围查询的树结构。
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.root = self.current = Node()
        self.feed(html)

    # 建立新节点并维护父子关系，以便按报价区域过滤金额。
    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs, self.current)
        self.current.parts.append(node)
        if tag not in {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}:
            self.current = node

    # 处理自闭合标签，保持后续节点位于正确层级。
    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if self.current.tag == tag:
            self.current = self.current.parent

    # 遇到结束标签时回到对应父节点，兼容页面中不整齐的嵌套。
    def handle_endtag(self, tag):
        node = self.current
        while node.parent:
            if node.tag == tag:
                self.current = node.parent
                return
            node = node.parent

    # 将文本附到当前节点，保留价格数字与标签之间的上下文。
    def handle_data(self, data):
        self.current.parts.append(data)


# 按原顺序去除重复观察值。
def unique(values):
    return list(dict.fromkeys(v for v in values if v))


# 从文本中读取目标市场的报价数值，保留比较价格所需的币种约束。
def amounts(text, marketplace="US"):
    # Dollar symbols bind the amount; never interpret dates, quantities, or percentages.
    if marketplace == 'CA':
        text = re.sub(r'\b(?:CAD|CDN|CA|C)\s*\$', '$', text, flags=re.I)
    return unique(f'{Decimal(m.replace(",", "")):.2f}' for m in
                  re.findall(r'(?<![A-Z])(?:US\s*)?\$\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{2})?)(?![\d.,])', text))


# 判断某个价格节点是否属于单位价，避免误当商品成交价。
def unit_price(node, root):
    """Per-count/weight amounts are neither the item price nor its reference price."""
    while node is not None:
        markers = (node.attrs.get('class', '') + ' ' + node.attrs.get('id', '')).lower()
        if any(marker in markers for marker in ('contains-ppu', 'priceperunit', 'price-per-unit')):
            return True
        if node is root:
            break
        node = node.parent
    return False


# 检查价格节点及祖先是否标明划线价或参考价。
def crossed(node, root, explicit=False):
    while node is not root:
        if (node.tag in {'s', 'del', 'strike'}
                or (not explicit and 'a-text-price' in node.attrs.get('class', '').split()
                    and node.attrs.get('data-a-strike') != 'false'
                    and 'apex-pricetopay-value' not in node.attrs.get('class', '').split())
                or node.attrs.get('data-a-strike') == 'true'
                or 'line-through' in node.attrs.get('style', '')):
            return True
        node = node.parent
    return False


def reference_price_label(node, root):
    """Legacy layouts can print List Price without markup for strikethrough."""
    for _ in range(4):
        if node is None or node is root:
            break
        markers = node.attrs.get('class', '') + ' ' + node.attrs.get('id', '')
        if (re.search(r'basis[-_ ]?price|list[-_ ]?price|price[-_ ]?list|msrp', markers, re.I)
                or re.match(r'^(?:list price|was|msrp)\s*:', node.text(), re.I)):
            return True
        node = node.parent
    return False


def fulfillment(root):
    """Only explicit ships-from or fulfillment labels identify this offer."""
    values = []
    for n in root.nodes():
        if n.attrs.get('tabular-attribute-name', '').casefold() in ('ships from', 'ships from and sold by'):
            values.append(re.sub(r'^Ships from(?: and sold by)?\s*:?\s*', '', n.text(), flags=re.I))
    # 新版购买框将 Ships from 与 Sold by 分开，不能用卖家名推断配送方式。
    for n in root.ids('fulfillerInfoFeature_feature_div', 'merchant-info', 'merchantInfoFeature_feature_div'):
        value = re.search(r'\b(?:ships from(?: and sold by)?|(?:fulfilled|shipped) by)\s*:?\s+(.+?)'
                          r'(?=\s+(?:and sold by|sold by|and fulfilled by)|[.!](?:\s|$)|$)', n.text(), re.I)
        if value:
            values.append(value[1])
        elif n.attrs.get('id') == 'fulfillerInfoFeature_feature_div':
            values.append(n.text())
    kinds = set()
    for val in values:
        val = val.strip().casefold()
        if re.fullmatch(r'amazon(?:\.com(?:\.ca)?|\.ca| fulfillment(?: services)?)?', val):
            kinds.add('FBA')
        elif val and re.search(r'[a-z0-9]', val) and not re.search(r'\bamazon\b|^ships from$|^unknown$|^n/a$', val):
            kinds.add('FBM')
    return next(iter(kinds)) if len(kinds) == 1 else None


RESTRICTED_PRICE = re.compile(
    r'\b(?:prime(?: members?)?|members?)[\s-]*(?:exclusive|only|price|deal)\b|'
    r'\b(?:prime members? only|prime members? save|exclusive prime|members?[- ]only|used\s*[-:])|'
    r'\b(?:price|deal|offer)\s*(?:exclusive to|for|with)\s*(?:prime|members?)\b|'
    r'join prime to buy|subscribe\s*(?:&|and)\s*save|business (?:price|pricing)|buy used|'
    r'after coupon|with coupon|coupon price|\$\s*[\d,.]+\s+with prime\b', re.I)
REGULAR_ROW = re.compile(r'\b(?:one[-\s]?time (?:purchase|payment)|buy new|(?:regular|non[-\s]deal) price)\b', re.I)


def ordinary_buybox(root, asin):
    """Prune unrelated offers before reading any prices, availability or seller labels."""
    for n in list(root.nodes()):
        ident = n.attrs.get('id', '')
        markers = ident + ' ' + n.attrs.get('class', '')
        # A visible Prime-only label can be a sibling of the price. Keep the
        # label as evidence, but never read an amount from a member-only block.
        if re.search(r'primeExclusive|pep_feature_div', markers, re.I):
            if not RESTRICTED_PRICE.search(n.text()) or re.search(r'\$\s*\d', n.text()):
                n.attrs['hidden'] = ''
        if (re.search(r'recommend|sponsored|aod-|all-offers|buybox-see-all|olpLinkWidget|otherSellers|'
                      r'primeSavings|prime-signup|subscribeAndSave|'
                      r'snsAccordion|sns[-_]|usedAccordion|usedBuyBox|businessPrice|coupon|^variation_|twister', markers, re.I)
                or n.attrs.get('data-action') == 'show-all-offers-display'
                or n.attrs.get('data-asin') not in (None, '', asin)
                or n.tag in ('a','button') and re.search(r'Other sellers on Amazon|See All Buying Options|New \(\d+\) from', n.text(), re.I)):
            n.attrs['hidden'] = ''
    if root.attrs.get('id') == 'ppd':
        # HTTP pages also contain unrelated prices, descriptions and stock messages.
        # Mirror the extension's main offer regions, retaining document order.
        regions = root.ids('desktop_buybox', 'buybox', 'buybox_feature_div', 'mobile_buybox',
                           'buyBoxAccordion', 'corePriceDisplay_desktop_feature_div', 'corePrice_feature_div',
                           'apex_desktop', 'apex_mobile', 'corePrice_desktop', 'corePrice_mobile_feature_div',
                           'pep_feature_div', 'primeExclusivePricingMessage', 'availability', 'outOfStock',
                           'availabilityInsideBuyBox_feature_div', 'availability_feature_div', 'merchant-info', 'tabular-buybox',
                           'merchantInfoFeature_feature_div', 'fulfillerInfoFeature_feature_div',
                           'deliveryBlockMessage', 'deliveryMessageMirId', 'price_inside_buybox',
                           'newBuyBoxPrice', 'priceblock_ourprice', 'priceblock_dealprice')
        selected = set(regions)
        def top_level(n):
            parent = n.parent
            while parent is not None:
                if parent in selected:
                    return False
                parent = parent.parent
            return True
        root = Node('section')
        root.parts = [n for n in regions if top_level(n)]
        for n in root.parts:
            n.parent = root
    active = []
    for n in list(root.nodes()):
        if 'a-accordion-row' not in n.attrs.get('class', '').split():
            if not ('aria-expanded' in n.attrs and REGULAR_ROW.search(n.text())):
                continue
            ancestor = n.parent
            while ancestor and 'a-accordion-row' not in ancestor.attrs.get('class', '').split():
                ancestor = ancestor.parent
            if ancestor:
                continue
        indicator = next((c for c in n.nodes() if 'aria-expanded' in c.attrs), n)
        state = indicator.attrs.get('aria-expanded')
        holder = n
        while holder is not root and not (holder.attrs.get('id','').startswith('newAccordionRow')
                                           or 'a-box' in holder.attrs.get('class','').split()):
            holder = holder.parent
        if holder is root and not holder.attrs.get('id', '').startswith('newAccordionRow'):
            holder = n
        expanded = state == 'true' or state is None and any(
            'a-accordion-active' in c.attrs.get('class', '').split() for c in (n, holder, n.parent) if c)
        if REGULAR_ROW.search(n.text()):
            if not expanded:
                return None
            if controls := indicator.attrs.get('aria-controls'):
                box = n
                while box is not root and box.attrs.get('id') not in (
                        'buyBoxAccordion', 'desktop_buybox', 'buybox', 'buybox_feature_div', 'mobile_buybox'):
                    box = box.parent
                panels = box.ids(controls)
                if len(panels) != 1:
                    return None
                holder = panels[0]
            active.append(holder)
        elif not expanded or RESTRICTED_PRICE.search(n.text()):
            holder.attrs['hidden'] = ''
    if active:
        if len(active) != 1:
            return None
        root = active[0]
    if root.attrs.get('data-regular-unconfirmed') == 'true':
        return None
    # Labelled promotional siblings are not ordinary purchase options.
    for n in list(root.nodes()):
        if n is root or n.tag not in ('div', 'span', 'section', 'label'):
            continue
        if any(isinstance(v, str) and RESTRICTED_PRICE.search(v) for v in n.parts):
            if not n.ids('availability','desktop_buybox','buybox') and any(
                    'a-price' in c.attrs.get('class', '').split() or 'a-offscreen' in c.attrs.get('class', '').split()
                    for c in n.nodes()):
                n.attrs['hidden'] = ''
    return root


def stock_state(root):
    text = ' '.join(unique(n.text() for n in root.ids('availability', 'availabilityInsideBuyBox_feature_div',
                                                      'availability_feature_div', 'outOfStock')))
    state = availability_state(text)
    return dict(in_stock=state in ('in', 'low'), unavailable=state == 'out',
                stock_state=state, availability=text[:200])


# 在同一报价区域内区分划线价、现价和单位价；混用不同区域的金额会造成错误定价。
# 只在给定报价区域解析现价、划线价及其归属，保留歧义原因。
def parse_offer(root, scope, marketplace="US"):
    prices, originals, struck_originals = [], [], []

    # 在当前报价范围内登记金额候选，并区分单位价或参考价。
    def record(node, values):
        if unit_price(node, root):
            return
        if crossed(node, root, explicit=True):
            struck_originals.extend(values)
        elif crossed(node, root) or reference_price_label(node, root):
            originals.extend(values)
        else:
            prices.extend(values)

    price_roots = root.ids('corePriceDisplay_desktop_feature_div', 'corePrice_feature_div',
                           'apex_desktop', 'apex_mobile', 'corePrice_desktop', 'corePrice_mobile_feature_div') or [root]
    for price_root in price_roots:
        for n in price_root.nodes():
            if not ({'a-offscreen','apex-pricetopay-accessibility-label','apex-basisprice-offscreen-label'} & set(n.attrs.get('class', '').split()) or n.attrs.get('id')=='apex-pricetopay-accessibility-label'):
                continue
            values = amounts(n.text(), marketplace)
            if 'apex-basisprice-offscreen-label' in n.attrs.get('class','').split():
                originals.extend(values)
            else:
                record(n, values)
        # Some Amazon offers omit the accessible text; use complete, same-node
        # symbol/whole/fraction parts only, never guess a missing decimal part.
        for n in price_root.nodes():
            if 'a-price' not in n.attrs.get('class', '').split():
                continue
            children = list(n.nodes())
            if any(amounts(c.text(), marketplace) for c in children if 'a-offscreen' in c.attrs.get('class', '').split()):
                continue
            parts = {key: unique(c.text() for c in children if key in c.attrs.get('class', '').split())
                     for key in ('a-price-symbol', 'a-price-whole', 'a-price-fraction')}
            if any(len(values) != 1 for values in parts.values()):
                continue
            symbol, whole, fraction = (parts[key][0] for key in parts)
            whole = re.sub(r'\s', '', whole).rstrip('.')
            if symbol not in ({'$', 'C$', 'CA$', 'CDN$', 'CAD$'} if marketplace=='CA' else {'$', 'US$'}) or not re.fullmatch(r'[0-9]+(?:,[0-9]{3})*', whole) or not re.fullmatch(r'[0-9]{2}', fraction):
                continue
            record(n, amounts(f'{symbol}{whole}.{fraction}', marketplace))
    # Legacy buyboxes expose visible dollar amounts without a-offscreen markup.
    for node in root.ids('price_inside_buybox', 'newBuyBoxPrice', 'priceblock_ourprice', 'priceblock_dealprice'):
        record(node, amounts(node.text(), marketplace))
    prices = unique(prices)
    # Explicit strikethrough wins over legacy styling shared by other amounts.
    originals = unique(struck_originals or originals)
    price = prices[0] if len(prices) == 1 else None
    # Keep a unique higher reference for display only, never for automatic pricing.
    eligible_originals = [value for value in originals
                          if not price or Decimal(value) > Decimal(price)]
    original = eligible_originals[0] if len(eligible_originals) == 1 else None
    seller_nodes = root.ids('sellerProfileTriggerId')
    sellers = []
    for n in seller_nodes:
        links = [c.text() for c in n.nodes() if c.tag == 'a' and c.text()]
        sellers.extend(links or [re.sub(r'^Sold by\s*', '', n.text(), flags=re.I)])
    sellers = unique(sellers)
    # Modern buybox uses a separate "Sold by" section, not the "Ships from" merchant.
    if not sellers:
        for n in root.nodes():
            if n.attrs.get('tabular-attribute-name') == 'Sold by':
                links = [c.text() for c in n.nodes() if c.tag == 'a' and c.text()]
                sellers.extend(links or [re.sub(r'^Sold by\s*', '', n.text(), flags=re.I)])
    if not sellers:
        for n in root.ids('merchant-info'):
            match = re.search(r'(?:Ships from and sold by|Sold by)\s+(.+?)(?:\s+and\s+(?:Fulfilled|shipped)\s+by|\.(?:\s|$)|$)', n.text(), re.I)
            if match:
                sellers.append(match.group(1).rstrip('.'))
    sellers = unique(sellers)
    delivery_nodes = root.ids('mir-layout-DELIVERY_BLOCK-slot-PRIMARY_DELIVERY_MESSAGE_LARGE',
                              'mir-layout-DELIVERY_BLOCK-slot-PRIMARY_DELIVERY_MESSAGE_MEDIUM',
                              'mir-layout-DELIVERY_BLOCK-slot-PRIMARY_DELIVERY_MESSAGE_SMALL',
                              'mir-layout-DELIVERY_BLOCK-slot-PRIMARY_DELIVERY_MESSAGE',
                              'deliveryBlockMessage', 'deliveryMessageMirId', 'delivery-message')
    delivery_nodes = [n for n in delivery_nodes if not any(
        n is not other and n in list(other.nodes()) for other in delivery_nodes)]
    delivery = ' '.join(unique(n.text() for n in delivery_nodes))
    fees = []
    for n in delivery_nodes:
        for c in n.nodes():
            fee = c.attrs.get('data-csa-c-delivery-price', '').strip()
            if re.fullmatch(r'(?:FREE|\$0(?:\.00)?)', fee, re.I):
                fees.append('0.00')
            else:
                fees.extend(amounts(fee, marketplace))
        t = n.text()
        if re.search(r'FREE\s+(?:delivery|shipping)\b', t, re.I) and not re.search(
                r'orders?\s+(?:over|of|above|\$)|on\s+\$|with Prime|Prime members?|eligible|qualifying|first order|minimum (?:order|purchase)', t, re.I):
            fees.append('0.00')
        for match in re.finditer(r'\$\s*[0-9]+(?:,[0-9]{3})*(?:\.[0-9]{2})?\s+(?:delivery|shipping)\b|(?:delivery|shipping)(?:\s+(?:fee|charge))?\s*:?\s*\$\s*[0-9]+(?:,[0-9]{3})*(?:\.[0-9]{2})?(?![\d.])', t, re.I):
            fees.extend(amounts(match.group(), marketplace))
    fees = unique(fees)
    conditional = re.search(r'orders?\s+(?:over|of|above|\$)|on\s+\$|with Prime|Prime members?|eligible|qualifying|first order|minimum (?:order|purchase)', delivery, re.I)
    shipping = fees[0] if len(fees) == 1 and not conditional else None
    foreign = r'\b(?:USD|AUD|EUR|GBP|JPY)\b|\b(?:US|AU|A)\$|[€£¥]' if marketplace == 'CA' else r'\b(?:CAD|AUD|EUR|GBP|JPY)\b|(?:CA|AU|C|A)\$|[€£¥]'
    if re.search(foreign, root.text(), re.I):
        price = original = shipping = None
    return dict(seller=sellers[0] if len(sellers) == 1 else None, price=price,
                original_price=original, basis_price=price, shipping=shipping,
                original_price_state=('verified' if original else 'ambiguous' if originals else 'not_displayed'),
                delivery=delivery or None, currency=market_config(marketplace)['currency'] if price or original else None,
                fulfillment=fulfillment(root), **stock_state(root),
                offer_scope=scope, price_text=' | '.join(prices), shipping_text=delivery)


# 针对特定 ASIN 从页面提取卖家、报价、配送位置及其他来源事实。
def amazon_source(html, asin, marketplace="US"):
    if needs_verification(html):
        raise HumanVerificationRequired('Amazon 要求人机验证')
    identity = ProductHTML()
    identity.feed(html)
    if identity.asins != {asin}:
        raise ValueError('网页 ASIN 与当前商品不一致，未保存采集结果')
    doc = Document(html).root
    issues = []
    roots = doc.ids('catalog-main-offer', 'ppd', 'desktop_buybox', 'buybox', 'buybox_feature_div',
                    'mobile_buybox', 'buyBoxAccordion', 'newAccordionRow_0', 'newAccordionRow_1')
    def inside_drawer(node):
        while node:
            if (node.attrs.get('id', '').startswith(('aod-', 'olpLinkWidget', 'buybox-see-all-buying-choices'))
                    or node.attrs.get('data-action') == 'show-all-offers-display'):
                return True
            node = node.parent
        return False
    roots = [root for root in roots if not inside_drawer(root)]
    root = ordinary_buybox(roots[0], asin) if roots else None
    primary = {}
    if root:
        ids = {n.attrs.get('value', '') for n in root.nodes()
               if n.attrs.get('name', '').lower() in ('asin', 'items[0.base][asin]')}
        if ids and ids != {asin}:
            raise ValueError('主报价 ASIN 不匹配，未保存采集结果')
        primary = parse_offer(root, 'main_offer', marketplace)
        if RESTRICTED_PRICE.search(root.text()):
            primary = {}
            issues.append('未确认首页普通购买价，已排除专享或非普通报价')
    elif roots:
        issues.append('首页普通购买面板未确认展开')
    location = ' '.join(unique(n.text() for n in doc.ids('glow-ingress-line2', 'contextualIngressPtLabel_deliveryShortLine')))
    selection = homepage_quote(primary, market_config(marketplace)['currency'], location_matches(location, marketplace))
    result = dict(price=None, seller=None, shipping=None, delivery=None, basis_price=None,
                  original_price=None, original_price_state='not_displayed', offer_scope='main_offer') | primary
    if selection['selected_price'] is None:
        result['basis_price'] = None
        logging.getLogger(__name__).warning('Amazon 无有效报价 asin=%s market=%s reason=%s', asin, marketplace, selection['price_reason'])
        issues.append(selection['price_reason'])
    else:
        result['basis_price'] = f"{selection['selected_price']:.2f}"
    state = result.setdefault('stock_state', 'unknown')
    result['stock'] = '10' if state == 'in' else '0'
    if state == 'unknown':
        issues.append('首页普通购买区库存未核实，首次入库默认 0')
    elif state == 'low':
        issues.append(f'首页普通购买区剩余不足 {AMAZON_MIN_STOCK} 件，目标库存按 0 处理')
    elif state == 'out':
        issues.append('首页普通购买区当前不可售，目标库存按 0 处理')
    for key, label in [('seller', '卖家'), ('price', '商品价格'), ('delivery', '配送时间')]:
        if not result.get(key):
            issues.append(('当前售价读取到多个金额：' + result['price_text'] + '；需区分普通价与会员价')
                          if key == 'price' and ' | ' in result.get('price_text', '')
                          else f'{label}未能明确核验')
    if not location_matches(location, marketplace):
        issues.append(f'配送地区未核验为 {market_config(marketplace)["postal_code"]}；价格及配送信息仅作为当前网页记录')
    diagnostics = [dict(state=n.attrs.get('data-collector-offer-state'), nodes=n.attrs.get('data-collector-offer-nodes'))
                   for n in doc.ids('catalog-main-offer') if n.attrs.get('data-collector-offer-state')]
    if diagnostics and not result.get('price') and not result.get('original_price'):
        if diagnostics[0]['state'] == 'cart_disclosure':
            issues.append('普通报价区域提示加入购物车后查看详情，未展示可核验金额；已保留其他资料')
        elif diagnostics[0]['state'] == 'price_missing_after_wait':
            issues.append('报价区域等待加载后仍未取得价格；商品资料保留入库，可稍后补采')
    return dict(status='partial' if issues else 'captured', asin=asin, **result,
                **selection, offers_need_browser=False,
                delivery_location=location or None, issues=issues, offer_diagnostics=diagnostics)



# 取得目标商品报价页并保留必要的补充观察，返回已核实结果或失败原因。
def collect_quote_page(asin, fetch, marketplace="US"):
    """One HTTP attempt, then at most one configured background browser attempt."""
    from .amazon_browser import configured, fetch_page
    trigger = 'dynamic_offer'
    try:
        html=fetch(asin) if marketplace == "US" else fetch(asin, marketplace)
        quote=amazon_source(html,asin,marketplace)
    except HumanVerificationRequired:
        if not configured():
            raise
        trigger = 'http_verification'
    else:
        if not configured() or (quote.get('status') != 'browser_required'
                                and not quote.get('offers_need_browser') and quote.get('selected_price') is not None
                                and location_matches(quote.get('delivery_location'),marketplace)):
            return html,quote,'server'
    html=fetch_page(asin) if marketplace == "US" else fetch_page(asin,marketplace)
    quote=amazon_source(html,asin,marketplace)
    if report := getattr(html, 'wraith_test', None):
        quote['wraith_test'] = report | {'trigger': trigger}
    return html,quote,'wraith_background'


# 采集回执保留商品和时间，生成任务可据此确认使用的是哪次观察。
# 在事务中保存本次采集及商品身份，可把确认的缺项同步到本地编辑层。
def save_capture(catalog, db, lid, sku, asin, result, actor_id, url, method, *, observed_at=None, sync_to_catalog=True):
    """Persist with the caller's transaction so generation can atomically rebase its snapshot."""
    capture_id = uuid.uuid4().hex
    result = dict(result, capture_id=capture_id, source_url=url, captured_at=observed_at or datetime.now(timezone.utc).isoformat(),
                  variant_sku=sku or '', method=method)
    row = db.execute('SELECT data_json FROM listings WHERE id=?', (lid,)).fetchone()
    product = json.loads(row[0]) if row else {}
    target = product if not sku else next((v for v in product.get('variants', []) if v['sku'] == sku), {})
    if target.get('asin') != asin or product.get('source', '').casefold() not in ('amazon','amazon_ca'):
        raise HTTPException(409, '抓取期间商品身份发生变化，结果未保存')
    result['source_digest_before'] = db.execute('SELECT digest FROM current_listings WHERE id=?',(lid,)).fetchone()[0]
    db.execute('INSERT INTO source_captures VALUES(?,?,?,?,?,?,?)',
               (capture_id, lid, sku or '', asin, result['captured_at'], actor_id, json.dumps(result, ensure_ascii=False)))
    if sync_to_catalog and result['status'] != 'verification_required':
        from .source_sync import sync_capture
        result['sync'] = sync_capture(catalog, db, lid, sku, asin, result, actor_id)
    result['source_digest_after'] = db.execute('SELECT digest FROM current_listings WHERE id=?',(lid,)).fetchone()[0]
    db.execute('UPDATE source_captures SET data_json=? WHERE id=?',(json.dumps(result,ensure_ascii=False),capture_id))
    return result


# 为商品档案注册采集上下文、重新读取与浏览器页面接收接口。
def saved_quote(raw, target):
    """按当前计价和库存规则展示或同步历史回执，保留原始采集记录。"""
    result = usable_quote(json.loads(raw), target['_marketplace'])
    inventory = web_inventory(result, target['asin'], target['_marketplace'])
    if inventory:
        result.update(stock=inventory['web_stock'], stock_state=inventory['stock_state'])
        if 'issues' in result:
            result['issues'] = [issue for issue in result['issues']
                                if not issue.startswith('首页普通购买区剩余不足 ')]
            if inventory['stock_state'] == 'low':
                result['issues'].append(f'首页普通购买区剩余不足 {AMAZON_MIN_STOCK} 件，目标库存按 0 处理')
    return result


def source_routes(catalog):
    router = APIRouter(prefix='/api/products')

    # 依据档案 ID 与子 SKU 定位唯一采集目标。
    def target(lid, sku):
        p = catalog.get(lid)
        if not p:
            raise HTTPException(404, '商品不存在')
        v = p if not sku else next((v for v in p['variants'] if v['sku'] == sku), None)
        if v is None:
            raise HTTPException(409, '子 SKU 不属于当前商品')
        if p['source'].casefold() not in ('amazon','amazon_ca') or not re.fullmatch('[A-Z0-9]{10}', v['asin']):
            raise HTTPException(422, '当前商品没有明确的 Amazon ASIN')
        return dict(v, _marketplace=source_market(p['source']))

    # 请求发往供应商之前、回执落库之前分别校验执行权，避免失效请求占用浏览器或改写报价。
    def verify_job(db, request, lid, sku, asin):
        jid = request.headers.get('X-Generation-Job')
        if not jid:
            return
        from .listing_shared_collection import check_source_lease
        from urllib.parse import unquote
        job = db.execute('SELECT actor_id,state,report_json FROM live_generation_jobs WHERE id=?', (jid,)).fetchone()
        actor_id = getattr(request.state, 'user', {}).get('id')
        if not job or job['actor_id'] != actor_id or job['state'] != 'awaiting_sources':
            raise HTTPException(409, '本轮采集已结束或属于其他操作者')
        report = json.loads(job['report_json'])
        check_source_lease(report, request.headers.get('X-Generation-Session'))
        platform_sku = unquote(request.headers.get('X-Generation-SKU', ''))
        if not any((t['platform_sku'], t['listing_id'], t['sku'], t['asin']) ==
                   (platform_sku, lid, sku or '', asin) for t in report.get('source_targets', [])):
            raise HTTPException(409, '本次回执与生成任务的目标 SKU 不匹配')
        return platform_sku

    # 独立商品库采集不涉及刊登任务；关联任务才需要在处理网页前读取任务状态。
    def verify_before_fetch(request, lid, sku, asin):
        if request.headers.get('X-Generation-Job'):
            with catalog.connect() as db:
                verify_job(db, request, lid, sku, asin)

    # 保存该请求取得的来源观察，关联操作者及目标商品并返回结果。
    def save(lid, sku, asin, result, request, url, method):
        if result['status'] == 'browser_required' and not (result.get('image_collection') or {}).get('images'):
            return result | {'asin': asin, 'source_url': url, 'method': method}
        with catalog.connect() as db:
            write_lock(db, listing_ids=[lid])
            actor_id = getattr(request.state, 'user', {}).get('id')
            jid = request.headers.get('X-Generation-Job')
            platform_sku = verify_job(db, request, lid, sku, asin)
            saved=save_capture(catalog, db, lid, sku, asin, result, actor_id, url, method)
            if jid and saved['status'] in ('captured','partial'):
                from .listing_shared_collection import record_source_progress
                record_source_progress(db,jid,platform_sku,
                                       actor_id,lid,sku or '',asin,saved)
            return saved

    # 返回当前商品及子项的采集上下文，供选择站点和范围。
    # HTTP 接口 GET /api/products/{lid}/source-capture/context。
    # 显式错误：404 亚马逊商品不存在。
    @router.get('/{lid}/source-capture/context')
    def context(lid: str):
        product=catalog.get(lid)
        if not product or product['source'] not in ('Amazon','Amazon_CA'):
            raise HTTPException(404,'亚马逊商品不存在')
        return market_config(source_market(product['source']))

    # 按商品或子项读取其已保存的来源观察。
    # HTTP 接口 GET /api/products/{lid}/source-capture。
    @router.get('/{lid}/source-capture')
    def current(lid: str, variant_sku: str = ''):
        v = target(lid, variant_sku)
        with catalog.connect() as db:
            row = db.execute('''SELECT data_json FROM source_captures
                WHERE listing_id=? AND variant_sku=? AND asin=? ORDER BY captured_at DESC,id DESC LIMIT 1''',
                (lid, variant_sku, v['asin'])).fetchone()
        return saved_quote(row[0], v) if row else None

    @router.post('/{lid}/source-capture/keepa')
    def keepa_price(lid: str, data: CaptureInput, request: Request):
        sku = data.variant_sku or ''
        variant = target(lid, sku)
        if not sku and variant.get('variants'):
            raise HTTPException(422, '多变体商品请在对应子 SKU 中查询 Keepa 价格')
        asin, market = variant['asin'], variant['_marketplace']
        user = getattr(request.state, 'user', None)
        return keepa_patrol.run_one(catalog, manual=(market, asin, lid, sku),
                                    actor=user['id'] if user else None)

    # 取得当前目标的来源报价，成功时保存到该商品的观察记录。
    # HTTP 接口 POST /api/products/{lid}/source-capture。
    # 请求体按 SourceCaptureInput 校验，字段包括 background。
    @router.post('/{lid}/source-capture')
    def capture(lid: str, data: SourceCaptureInput, request: Request):
        v = target(lid, data.variant_sku)
        asin = v['asin']
        marketplace=v['_marketplace']
        url = product_url(asin,marketplace)
        verify_before_fetch(request, lid, data.variant_sku, asin)
        try:
            html, result, method = collect_quote_page(asin, fetch_amazon_page) if marketplace=="US" else collect_quote_page(asin, fetch_amazon_page, marketplace)
            from .listing_source_evidence import amazon_details
            result['listing_facts'] = amazon_details(html, asin)
        except HumanVerificationRequired as exc:
            from .amazon_browser import configured
            reason = str(exc) if configured() else '普通请求遇到人机验证，本服务未启用 Wraith'
            result = {'status': 'verification_required', 'asin': asin, 'source_url': url, 'issues': [reason], 'wraith_test': getattr(exc, 'wraith_test', None)}
            return save(lid, data.variant_sku, asin, result, request, url, 'wraith_background') if result['wraith_test'] else result
        except ValueError as exc:
            raise HTTPException(502, str(exc)) from None
        from .source_images import collect_amazon_images
        result['image_collection'] = collect_amazon_images(catalog, lid, data.variant_sku, asin, html)
        if result.get('offers_need_browser') and not data.background:
            result['status'] = 'browser_required'
        return save(lid, data.variant_sku, asin, result, request, url, method)

    # 把已核实的历史观察重新应用到当前档案的可补字段。
    # HTTP 接口 POST /api/products/{lid}/source-capture/sync。
    # 显式错误：409 商品身份已变化，请刷新后重新采集；404 没有可补齐的采集记录，请先采集来源信息。
    @router.post('/{lid}/source-capture/sync')
    def sync_existing(lid: str, data: CaptureInput, request: Request):
        v = target(lid, data.variant_sku)
        with catalog.connect() as db:
            write_lock(db, listing_ids=[lid])
            row = db.execute('SELECT data_json FROM listings WHERE id=?', (lid,)).fetchone()
            p = json.loads(row[0]) if row else {}
            current = p if not data.variant_sku else next(
                (child for child in p.get('variants', []) if child['sku'] == data.variant_sku), {})
            if current.get('asin') != v['asin'] or p.get('source', '').casefold() not in ('amazon','amazon_ca'):
                raise HTTPException(409, '商品身份已变化，请刷新后重新采集')
            row = db.execute('''SELECT data_json FROM source_captures
                WHERE listing_id=? AND variant_sku=? AND asin=? ORDER BY captured_at DESC,id DESC LIMIT 1''',
                (lid, data.variant_sku or '', v['asin'])).fetchone()
            if not row:
                raise HTTPException(404, '没有可补齐的采集记录，请先采集来源信息')
            result = saved_quote(row[0], v)
            from .source_sync import sync_capture
            user = getattr(request.state, 'user', None)
            result['sync'] = sync_capture(catalog, db, lid, data.variant_sku, v['asin'], result,
                                          user['id'] if user else None)
        return result

    # 接收员工浏览器取得的页面，核对目标身份后解析并保存来源资料。
    # HTTP 接口 POST /api/products/{lid}/source-capture/browser。
    @router.post('/{lid}/source-capture/browser')
    def browser(lid: str, data: BrowserCaptureInput, request: Request):
        v = target(lid, data.variant_sku)
        verify_before_fetch(request, lid, data.variant_sku, v['asin'])
        try:
            url = urlparse(data.source_url)
            if (url.scheme != 'https' or url.netloc not in {market_config(v['_marketplace'])['host'], market_config(v['_marketplace'])['host']+':443'}
                    or not product_path_matches(url.path, v['asin'])):
                raise ValueError('浏览器页面与当前商品 ASIN 不匹配')
            if not Document(data.html).root.ids('catalog-main-offer', 'ppd', 'desktop_buybox', 'buybox',
                    'buyBoxAccordion', 'buybox_feature_div', 'mobile_buybox', 'buybox-see-all-buying-choices',
                    'aod-ingress-link', 'olpLinkWidget_feature_div', 'aod-offer-list'):
                raise ValueError('浏览器未返回报价区域；请更新集物采集插件后重新采集')
            result = amazon_source(data.html, v['asin'],v['_marketplace'])
            from .listing_source_evidence import amazon_details
            result['listing_facts'] = amazon_details(data.html, v['asin'])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        from .source_images import collect_amazon_images
        result['image_collection'] = collect_amazon_images(catalog, lid, data.variant_sku, v['asin'], data.html)
        return save(lid, data.variant_sku, v['asin'], result, request, data.source_url, 'browser')

    @router.post('/{lid}/source-capture/replacement/{asin}')
    def replacement(lid: str, asin: str, data: BrowserCaptureInput, request: Request):
        """只为持有批次租约的页面核验新 ASIN；下载发生在锁外，改批次前再次核对执行权。"""
        jid = request.headers.get('X-Generation-Job')
        if not jid or not re.fullmatch('[A-Z0-9]{10}', asin):
            raise HTTPException(422, '更换变体需要有效的生成任务和 ASIN')
        old = target(lid, data.variant_sku)
        verify_before_fetch(request, lid, data.variant_sku, old['asin'])
        from .amazon_import import verified_page
        page = verified_page(catalog, old['asin'], asin, data.html, data.source_url, 'browser', old['_marketplace'])
        from .listing_amazon_replacement import replace_variant
        with catalog.connect() as db:
            write_lock(db, listing_ids=[lid], source_keys=[('Amazon_CA' if old['_marketplace']=='CA' else 'Amazon') + ':' + asin])
            sku = verify_job(db, request, lid, data.variant_sku, old['asin'])
            job = dict(db.execute('SELECT * FROM live_generation_jobs WHERE id=?', (jid,)).fetchone())
            return replace_variant(catalog, db, job, json.loads(job['report_json']), sku, page)

    return router
