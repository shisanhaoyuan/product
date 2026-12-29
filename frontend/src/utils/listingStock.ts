import type { ListingRow } from '../api/publishing';
import type { SourceCapture } from '../api/types';

export function amazonStockLabel(state: SourceCapture['stock_state']) {
  return ({ in: '有货', low: '不足 5 件', out: '缺货', unknown: '未核实' })[state ?? 'unknown'];
}

/** 保存和校验不能改变已填写的目标库存；回包不一致时保留本地输入并中止后续操作。 */
export function assertTargetStockPreserved(before: ListingRow[], after: ListingRow[]) {
  const received = new Map(after.map(row => [row.platform_sku, row]));
  const lost = before.filter(row => row.target_stock != null &&
    received.get(row.platform_sku)?.target_stock !== row.target_stock);
  if (lost.length) throw new Error(`服务器返回的目标库存与填写值不一致（${lost.slice(0, 3).map(row => row.platform_sku).join('、')}），已保留本页输入，请重新保存后校验。`);
}
