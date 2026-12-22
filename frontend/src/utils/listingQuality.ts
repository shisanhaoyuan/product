const fields: Record<string, string> = {
  product_name: '商品标题',
  product_long_description: '商品长描述',
  product_short_description: '商品短描述',
  count_per_pack: '每包数量',
  key_features: '商品卖点',
  material: '材质',
  color: '颜色',
  size: '尺寸',
  brand: '品牌',
  age_group: '年龄段',
  gender: '适用性别',
  capacity: '容量',
  pattern: '图案',
};

const reasons = new Map<string, [string, string]>([
  [
    'CONSIDER_FASTER_SHIPPING',
    ['建议加快配送', '核对发货仓、备货天数和配送模板，按实际履约能力设置时效。'],
  ],
  ['CONSIDER_FREE_SHIPPING', ['建议免运费', '核对运费模板，评估实际配送成本后再决定是否包邮。']],
  [
    'NOT_ENOUGH_DATA',
    ['比价数据不足', '平台缺少可比数据，不代表售价偏高。先核对商品编码、规格和包装数量。'],
  ],
  ['PRICE_NOT_COMPETITIVE', ['价格缺乏竞争力', '按相同规格、件数和运费比较到手价，再核对利润。']],
  [
    'TITLE_FORMULA_VIOLATION',
    ['标题结构不符', '按类目要求重排品牌、商品名、关键属性和变体规格，删除同义商品词。'],
  ],
  ['MISSING', ['缺少属性', '依据当前 SKU 的资料补齐该类目属性，核对单位和允许值。']],
  ['TOO_LONG', ['内容过长', '删去重复、促销和次要信息，遵守当前类目的长度限制。']],
  ['TOO_SHORT', ['内容过短', '补充有依据的功能、材质、尺寸或用途，不重复凑字。']],
  [
    'IS_KEYWORD_STUFFED',
    ['关键词堆砌', '用自然句说明用途、材质和规格，避免重复标题、同义词串和相同句首。'],
  ],
  ['ISSUE_DETECTED', ['平台提示异常', '查看平台原文，并核对商品发布状态及可售库存。']],
]);

export function explainIssue(issue: { field: string; code: string }) {
  const field = issue.field.replace(/([a-z])([A-Z])/g, '$1_$2').toLowerCase();
  const code = issue.code.toUpperCase().replace(/\s+/g, '_').replace('KEYWORDS_', 'KEYWORD_');
  const [reason, suggestion] = reasons.get(code) ?? [
    '平台提示需核对',
    '展开商品问题查看平台原文，按当前类目要求核实。',
  ];
  let tip = suggestion;
  if (field === 'count_per_pack' && code === 'MISSING')
    tip = '核对单包内的实际件数。不要用库存、总包数或默认值代替。';
  if (field === 'product_name' && code === 'TOO_LONG')
    tip = '优先保留品牌、商品名和区分变体的规格，建议控制在 50–75 字符，类目要求优先。';
  if (field === 'product_name' && code === 'IS_KEYWORD_STUFFED')
    tip = '只保留一次核心商品名，删去重复品牌、近义词串和搜索词。';
  const label = Object.hasOwn(fields, field) ? fields[field] : issue.field;
  return { title: label + ' · ' + reason, tip };
}
