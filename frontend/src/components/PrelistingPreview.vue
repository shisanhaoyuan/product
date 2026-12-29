<script setup lang="ts">
import { isSupplier, sourceInfo } from '../utils/productSources';
import { skuPrefix } from '../utils/listingIdentity';
import type { PrelistingPreview } from '../api/types';
import { money as formatMoney, plain } from '../utils/display';
import StatusBadge from './StatusBadge.vue';
import ProductImage from './ProductImage.vue';
import PrelistingChangeNotice from './PrelistingChangeNotice.vue';
import ListingProductDetails from './ListingProductDetails.vue';
import { ref } from 'vue';
const detailId = ref('');
const openItems = ref(new Set<string>());
/** 展开单个商品时才创建其变体、文案和图片节点。 */
function toggleItem(id: string, event: Event) {
  if ((event.currentTarget as HTMLDetailsElement).open) openItems.value.add(id);
  else openItems.value.delete(id);
}
import AttributeValue from './AttributeValue.vue';
const props = defineProps<{ preview: PrelistingPreview; bid?: string }>();
function money(value: string | number | null | undefined) {
  return formatMoney(value, props.preview.store.currency || 'USD');
}
</script>
<template>
  <PrelistingChangeNotice :changes="preview.creation_changes" />
  <div class="plan-summary">
    <div>
      <span>目标店铺</span
      ><strong
        >{{ preview.store.name }} · {{ preview.store.marketplace || 'US' }} /
        {{ preview.store.currency || 'USD' }}</strong
      >
    </div>
    <div>
      <span>目标品牌</span><strong>{{ preview.brand }}</strong>
    </div>
    <div>
      <span>价格倍率</span><strong>× {{ preview.multiplier }}</strong>
    </div>
    <div>
      <span>商品 / SKU 行</span><strong>{{ preview.total }} / {{ preview.variant_count }}</strong>
    </div>
  </div>
  <p class="notice notice-space">
    预检查通过 {{ preview.ready_count }} 件 · 待复核
    {{ preview.total - preview.ready_count }}
    件。审核和提交以已保存的草稿为准。需要最新价格或库存时，可手动刷新来源。
  </p>
  <p v-if="!preview.can_create" class="error-box">
    存在重复商品编号（ASIN / 供应商 SKU），或该店铺已有未取消批次，请调整选择。
  </p>
  <details v-for="item in preview.items" :key="item.listing_id" class="plan-item" @toggle="toggleItem(item.listing_id, $event)">
    <summary>
      <StatusBadge v-if="item.creation_changed" type="warn">预览后有变化</StatusBadge>
      <StatusBadge :type="item.status === 'ready' ? 'good' : 'warn'">{{
        item.status === 'ready' ? '预检查通过' : '待复核'
      }}</StatusBadge
      ><strong>{{
        ['Amazon', 'Amazon_CA'].includes(item.source || '') ? item.asin || '缺少 ASIN' : item.sku
      }}</strong
      ><span
        >{{ isSupplier(item.source) ? sourceInfo(item.source).label + ' · ' : ''
        }}{{ item.title }}</span
      >
    </summary>
    <div v-if="openItems.has(item.listing_id)" class="plan-item-body">
      <p class="subtitle">
        来源店铺 {{ item.source_store }} · 模板 {{ item.template }} · 历史记录 {{ item.observed_at
        }}<template v-if="!item.reuse_template"> · 建议 MSRP {{ money(item.msrp) }}</template>
      </p>
      <p v-if="item.reuse_template" class="notice">
        复用 {{ item.reuse_template.store_name }} · {{ item.reuse_template.brand }} 的已填写模板
        （{{ item.reuse_template.batch_id.slice(0, 8) }}，修订
        {{ item.reuse_template.revision }}）。 品牌替换为 {{ preview.brand }}，MSRP
        沿用模板，售价按本次倍率计算；资料将独立保存到新批次。
      </p>
      <p v-for="issue in item.errors" :key="issue" class="seller-risk-label">{{ issue }}</p>
      <p v-for="warning in item.warnings" :key="warning" class="subtitle">{{ warning }}</p>
      <p v-if="isSupplier(item.source)" class="subtitle">
        计算规则：{{
          item.source === 'Saleyee' ? '采购价（不另加运费）' : '（来源商品单价 ＋ 配送运费）'
        }}× {{ preview.multiplier }}，结果保留两位小数。
      </p>
      <p v-if="item.variants.some(v => v.web_adjustment != null)" class="subtitle">
        网页普通价：仅确认 FBA 时加 {{ money(7) }}，其他情况按商品价计算。计价基准 × {{ preview.multiplier }}，保留整数部分，尾价为 .99。
      </p>
      <p v-else-if="item.variants.some((v) => v.price_basis?.startsWith('amazon_') && v.price_basis.endsWith('_v2'))" class="subtitle">
        （划线原价或普通售价 ＋ 已知运费）× {{ preview.multiplier }}。保留整数部分，尾价为 .99。运费未知时须人工核实。
      </p>
      <p v-else-if="item.variants.some((v) => v.price_basis?.startsWith('amazon_'))" class="subtitle">
        创建批次时的价格按商品价 × {{ preview.multiplier }} 计算。
      </p>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th>ASIN / 供应商商品编号</th>
              <th>目标店铺 SKU</th>
              <th>预上架编码</th>
              <th>
                {{
                  isSupplier(item.source)
                    ? '来源商品单价'
                    : ['Amazon', 'Amazon_CA'].includes(item.source || '')
                      ? '本次来源售价'
                      : '当前售价'
                }}
              </th>
              <th>{{ item.variants.some(v => v.web_adjustment != null) ? '采用报价' : '来源含运费' }}</th>
              <th>
                {{
                  isSupplier(item.source)
                    ? '配送运费'
                    : item.variants.some(v => v.web_adjustment != null) ? '固定加价'
                    : item.variants.some((v) => v.price_basis?.startsWith('amazon_'))
                      ? '来源采集原价'
                      : '历史 ERP 原价'
                }}
              </th>
              <th>计价基准</th>
              <th>预上架售价</th>
              <th>{{ isSupplier(item.source) ? '来源可售 / 上架库存' : '历史库存' }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="v in item.variants" :key="v.sku">
              <td>
                {{
                  ['Amazon', 'Amazon_CA'].includes(item.source || '')
                    ? v.asin || '缺少 ASIN'
                    : v.sku
                }}
              </td>
              <td class="platform-sku">
                <strong v-if="v.platform_sku">{{ v.platform_sku }}</strong>
                <span v-else-if="preview.sku_rule" class="muted"
                  >{{ skuPrefix(preview.store.sku_code) }} · 待分配</span
                >
                <span v-else class="muted">旧批次未分配</span>
              </td>
              <td>
                <strong v-if="v.assigned_identifier?.value"
                  >{{ v.assigned_identifier.type }} {{ v.assigned_identifier.value }}</strong
                >
                <span
                  v-else-if="v.assigned_identifier?.state === 'exhausted'"
                  class="seller-risk-label"
                  >编码池不足，请导入后生成补齐</span
                >
                <span v-else-if="v.assigned_identifier" class="muted">创建批次时随机分配</span>
                <span v-else class="muted">{{ v.content?.ean || '未填写' }}</span>
              </td>
              <td>
                {{
                  money(
                    isSupplier(item.source)
                      ? v.unit_price
                      : ['Amazon', 'Amazon_CA'].includes(item.source || '')
                        ? v.price_source === 'KEEPA_NEW' ? v.landed : v.source_price
                        : v.current_price,
                  )
                }}
                <small v-if="v.legacy_offer" class="muted">旧报价未区分 FBA/FBM</small>
                <small v-else-if="v.price_source === 'KEEPA_NEW'" :title="v.price_reason">Keepa · 新品最低价（含运费）</small>
                <small v-else-if="v.price_source === 'WEB'" :title="v.price_reason">网页普通价 · 不加价</small>
                <template v-else-if="v.price_source">
                  <small v-if="v.keepa?.review_reason" :title="v.price_reason">Keepa · Offers 复核（含运费）</small>
                  <small v-else-if="v.keepa">Keepa · 普通 Buy Box 含运费</small>
                  <small>FBA {{ money(v.fba_price) }} · FBM {{ money(v.fbm_price) }}</small>
                  <small :class="{ 'seller-risk-label': v.price_source === 'NONE' }">采用 {{ v.price_source === 'NONE' ? '无有效报价' : v.price_source }} {{ money(v.selected_price) }}</small>
                </template>
              </td>
              <td>{{ money(v.landed) }}</td>
              <td>{{ money(isSupplier(item.source) ? v.shipping_fee : v.web_adjustment ?? v.original) }}</td>
              <td>
                {{ money(v.base)
                }}<small v-if="v.price_basis?.startsWith('amazon_regular_no_reference_')" class="muted"
                  >无可用划线原价 · 采用普通售价计价</small
                >
                <small v-if="v.price_source !== 'KEEPA_NEW' && v.price_basis?.startsWith('amazon_') && v.shipping_fee == null" class="muted">运费须人工核实</small>
              </td>
              <td>
                <strong>{{ money(v.price) }}</strong>
                <p v-if="v.error" class="seller-risk-label">{{ v.error }}</p>
              </td>
              <td :class="{ 'seller-risk-label': !isSupplier(item.source) && v.stock === '0' }">
                <template v-if="isSupplier(item.source)"
                  >{{ v.source_stock ?? '未记录' }} / </template
                >{{ v.stock ?? '未记录' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <details
        v-for="v in item.variants.filter((v) => v.content)"
        :key="'content-' + v.sku"
        class="details"
      >
        <summary>
          {{ v.sku }} · {{ isSupplier(item.source) ? '供应商商品内容' : '子商品完整内容' }}
        </summary>
        <template v-if="v.content">
          <p class="subtitle">
            以下为本次批次冻结的商品库内容；目标品牌为
            {{ preview.brand }}，文案品牌仍需在执行前核对。
          </p>
          <div class="variant-image-grid preview-variant-images">
            <ProductImage thumbnail :listing-id="item.listing_id"
              role="button"
              tabindex="0"
              aria-label="查看商品信息详情"
              @click="detailId = item.listing_id"
              @keydown.enter="detailId = item.listing_id"
              v-for="(url, i) in v.content.images"
              :key="url + i"
              :src="url"
              image-class="variant-thumb"
            />
          </div>
          <p>
            商品编码：{{ v.content.product_id_type || '未记录类型' }} /
            {{ v.content.ean || '未填写' }}
          </p>
          <p>
            色卡属性：{{ v.content.swatch_attribute || '未记录' }} · 运输重量：{{
              v.content.shipping_weight || '未记录'
            }}
            lb
          </p>
          <ProductImage thumbnail :listing-id="item.listing_id"
            role="button"
            tabindex="0"
            aria-label="查看商品信息详情"
            @click="detailId = item.listing_id"
            @keydown.enter="detailId = item.listing_id"
            v-if="v.content.swatch_image"
            :src="v.content.swatch_image"
            image-class="table-thumb"
          />
          <AttributeValue
            :value="v.content.attributes"
            :target="{ field: 'attributes', variant_sku: v.sku }"
            label="子商品属性"
            readonly
          />
          <h3>{{ plain(v.content.copy.title) || '未记录标题' }}</h3>
          <ol>
            <li v-for="(feature, i) in v.content.copy.features" :key="i">
              {{ plain(feature) || '空卖点' }}
            </li>
          </ol>
          <div class="description">{{ plain(v.content.copy.description) || '未记录描述' }}</div>
        </template>
      </details>
    </div>
  </details>
  <ListingProductDetails v-if="detailId" :bid="props.bid" :listing-id="detailId" @close="detailId = ''" />
</template>
