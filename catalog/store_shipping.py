"""Resolve one unit of seller-configured standard delivery at the collection postcode."""
import re
import time
from decimal import Decimal

from .amazon_markets import market_config
from .giga_presentation import money, number, obj
from .walmart_client import WalmartError


def rows(value):
    return value if isinstance(value, list) else []


def covers(region, postal):
    if postal == 'M5V 3L9':
        return str(region.get('regionCode')) == '2001'  # Greater Toronto street addresses
    if postal != '10001' or region.get('regionCode') != 'C':
        return False
    # A missing subdivision means the parent region applies in full.
    if not region.get('subRegions'):
        return True
    for sub in rows(region['subRegions']):
        if obj(sub).get('subRegionCode') != 'NE':
            continue
        if not sub.get('states'):
            return True
        for state in rows(sub['states']):
            if obj(state).get('stateCode') == 'NY' and (
                not state.get('stateSubregions') or any(
                    obj(area).get('stateSubregionCode') == 'NY1' for area in rows(state['stateSubregions'])
                )
            ):
                return True
    return False


def cents(value):
    amount = number(value)
    if amount is None or amount > 99999999 or amount != amount.quantize(Decimal('.01')):
        raise ValueError('配送金额异常')
    return int(amount * 100)


def schedule(template, config):
    def charge(field):
        if obj(field).get('currency') != config['currency']:
            raise ValueError('配送金额缺失或币种不符')
        return cents(field.get('amount'))

    matches = [
        rule for method in rows(template.get('shippingMethods'))
        if obj(method).get('shipMethod') == 'STANDARD' and method.get('status') == 'ACTIVE'
        for rule in rows(method.get('configurations'))
        if 'STREET' in rows(obj(rule).get('addressTypes'))
        and any(covers(obj(region), config['postal_code']) for region in rows(rule.get('regions')))
    ]
    if template.get('status') != 'ACTIVE' or len(matches) != 1:
        raise ValueError('未匹配唯一的标准配送规则')
    rule = matches[0]
    if template.get('rateModelType') == 'PER_SHIPMENT_PRICING':
        fee = obj(rule.get('perShippingCharge'))
        total = charge(fee.get('shippingAndHandling'))
        if 'chargePerWeight' in fee and charge(fee['chargePerWeight']):
            raise ValueError('按重量收费，需核实计费重量')
        if 'chargePerItem' in fee:
            total += charge(fee['chargePerItem'])
        return [[0, -1, total]]
    if template.get('rateModelType') != 'TIERED_PRICING':
        raise ValueError('未识别配送计费方式')
    tiers = []
    for tier in rows(rule.get('tieredShippingCharges')):
        upper = obj(tier).get('maxLimit')
        tiers.append([cents(obj(tier).get('minLimit')), -1 if str(upper) in ('-1', '-1.0') else cents(upper),
                      charge(tier.get('shipCharge'))])
    tiers.sort()
    start = 0
    for low, high, _ in tiers:
        if start != low or (high != -1 and high < low):
            raise ValueError('配送价格区间异常')
        start = high + 1 if high != -1 else None
    if start is not None:
        raise ValueError('配送价格区间不完整')
    return tiers


def template_rates(remote, key, config):
    data = remote.call('GET', '/v3/settings/shipping/templates/' + key,
                       headers={'WM_GLOBAL_VERSION': '3.1'}, timeout=10)
    if str(data.get('id')) != key:
        raise ValueError('配送模板编号不匹配')
    return schedule(data, config)


def attach_shipping(remote, items, progress=None):
    """Only cache derived cents with the store snapshot. Share template reads within this refresh."""
    config = market_config(remote.marketplace)
    templates = {}
    stopped = ''
    next_call = 0
    for start in range(0, len(items), 50):
        batch = items[start:start+50]
        if stopped:
            for item in batch:
                item['shipping_error'] = stopped
            continue
        if start:
            if progress:
                progress()
            time.sleep(max(0, next_call - time.monotonic()))
        next_call = time.monotonic() + 0.33
        mapped = {}
        try:
            data = remote.call('POST', '/v3/items/associations', headers={'WM_GLOBAL_VERSION': '3.1'},
                               json={'items': [{'sku': i['sku']} for i in batch]}, timeout=10)
            for row in rows(data.get('items')):
                sku = obj(row).get('sku')
                if isinstance(sku, str):
                    mapped[sku] = rows(row.get('associations')) if sku not in mapped else []
        except WalmartError as exc:
            stopped = '配送关联查询失败：' + str(exc)
        for item in batch:
            links = mapped.get(item['sku'])
            if not links:
                item['shipping_error'] = stopped or '未取得 SKU 配送模板'
                continue
            rates = None
            for link in links:
                key = str(obj(obj(link).get('shippingTemplate')).get('id') or '')
                if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', key):
                    item['shipping_error'] = '配送模板编号无效'
                    break
                if key not in templates:
                    try:
                        templates[key] = stopped or template_rates(remote, key, config)
                    except ValueError as exc:
                        templates[key] = str(exc)
                    except WalmartError as exc:
                        templates[key] = '配送模板查询失败：' + str(exc)
                        if '429' in str(exc) or '权限不足' in str(exc):
                            stopped = templates[key]
                current = templates[key]
                if isinstance(current, str):
                    item['shipping_error'] = current
                    break
                if rates is not None and rates != current:
                    item['shipping_error'] = '多个发货仓运费不一致'
                    break
                rates = current
            else:
                item.update(shipping_rates=rates, shipping_postal=config['postal_code'])


def quote(item, config, info):
    postal = info['postal_code'] = config['postal_code']
    rates = item.get('shipping_rates')
    if not rates or item.get('shipping_postal') != postal:
        info['shipping_error'] = item.get('shipping_error') or '请刷新平台数据获取运费'
        return
    if item.get('currency') != config['currency']:
        return
    try:
        price = cents(item.get('price'))
    except ValueError:
        return
    for low, high, fee in rates:
        if low <= price and (high < 0 or price <= high):
            info.update(shipping=money(Decimal(fee)/100), total=money(Decimal(price+fee)/100))
            return


def recommend(item, info, target):
    if 'total' not in info:
        info['reason'] = info.get('shipping_error', '平台售价缺失或币种不符')
        return
    shipping = Decimal(info['shipping'])
    suggested = target - shipping
    if not 0 < suggested <= 99999999:
        info['reason'] = '扣除运费后售价超出范围'
        return
    # Do not suggest a price that changes the shipping charge used to calculate it.
    if not any(low <= suggested*100 and (high < 0 or suggested*100 <= high) and fee == shipping*100
               for low, high, fee in item['shipping_rates']):
        info['reason'] = '调价将改变运费，需人工核价'
        return
    delta = suggested - Decimal(str(item['price']))
    info.update(suggested=money(suggested), advice='up' if delta > 0 else 'down' if delta < 0 else 'same',
                difference=money(abs(delta)))
