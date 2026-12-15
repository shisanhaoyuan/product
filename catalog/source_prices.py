"""采集来源价的覆盖规则；与可编辑的沃尔玛上架价格分开处理。"""
from datetime import datetime
from decimal import Decimal, InvalidOperation

PRICE_KEYS = {'price', 'original_price', 'basis_price', 'currency'}
PRICE_ALIASES = {
    'source_price': 'price', 'amazon_price': 'price', '来源价格': 'price',
    'source_original_price': 'original_price', '来源原价': 'original_price',
}


def valid_price(value):
    """只接受有限的正数报价，采集失败、空值和零不能抹掉有效价格。"""
    try:
        number = Decimal(str(value))
        return number.is_finite() and 0 < number <= 10000000
    except (InvalidOperation, ValueError, TypeError):
        return False


def later_than(left, right):
    """按实际时间比较采集先后；兼容不同 UTC 偏移，缺时间时不猜测先后。"""
    try:
        return datetime.fromisoformat(left) > datetime.fromisoformat(right)
    except (ValueError, TypeError):
        return False


def newer_import_price(item, product, change):
    """重新导入有效报价后，旧采集覆盖层不能再遮住新来源价。"""
    facts = item.get('source_facts') or {}
    observed = facts.get('collected_at') or product.get('observed_at')
    return (product.get('source') in ('Amazon', 'Amazon_CA')
            and valid_price(facts.get('price'))
            and later_than(observed, change.get('captured_at')))
