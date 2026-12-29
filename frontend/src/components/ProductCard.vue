<script setup lang="ts">
import SaleyeeQuickFacts from './SaleyeeQuickFacts.vue';
import { sourceInfo, isSupplier } from '../utils/productSources';
import ProductStoreHistory from './ProductStoreHistory.vue';
import GigaQuickFacts from './GigaQuickFacts.vue';
import type { ProductSummary } from '../api/types';
import { priceRange, productStatus } from '../utils/display';
import AppIcon from './AppIcon.vue';
import ProductImage from './ProductImage.vue';
import StatusBadge from './StatusBadge.vue';
import ListingCoverage from './ListingCoverage.vue';
defineProps<{ product: ProductSummary; rankedLabel?: string }>();
function importTime(value: string) {
  return new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(new Date(value));
}
</script>
<template>
  <article class="product-card">
    <RouterLink
      class="product-card-link"
      :to="sourceInfo(product.source).detail + product.id"
      :aria-label="'查看 ' + (product.asin || product.sku)"
    >
      <div class="card-image">
        <StatusBadge :type="productStatus(product).type">{{
          productStatus(product).label
        }}</StatusBadge
        ><ProductImage thumbnail
          :listing-id="product.id"
          :src="product.image"
          :fallbacks="product.image_fallbacks"
          :alt="product.title"
        /><span class="variant-count"
          ><AppIcon name="Layers" />{{
            product.variant_count ? product.variant_count + ' 个子变体' : '未记录子变体'
          }}</span
        ><span class="card-open"><AppIcon name="ArrowUpRight" /></span>
      </div>
      <div class="card-body">
        <div class="brand-row">
          <span class="brand-tag">{{ product.brand || '未填写品牌' }}</span
          ><span class="store-name"><AppIcon name="Store" />{{ product.store }}</span>
        </div>
        <h2 class="product-title" :title="product.title">{{ product.title || '暂无标题' }}</h2>
        <p class="category-label" :title="product.category || '未记录类目'">
          {{ product.category || '未记录类目' }}
        </p>
        <p
          v-if="product.seller_blacklist.length"
          class="seller-risk-label"
          :title="
            product.seller_blacklist.map((item) => item.seller + '：' + item.reason).join('；')
          "
        >
          卖家已拉黑 · {{ product.seller_blacklist.length }} 位（含子变体）
        </p>
        <GigaQuickFacts
          v-if="['GigaB2B', 'GigaB2B_CA'].includes(product.source || '')"
          :summary="product.giga_summary"
        /><SaleyeeQuickFacts
          v-if="product.source === 'Saleyee'"
          :summary="product.saleyee_summary"
        />
        <strong v-if="rankedLabel">{{ rankedLabel }} · {{ product.ranked_store_count }} 家</strong>
        <ListingCoverage v-if="!isSupplier(product.source)" :product="product" />
        <ProductStoreHistory
          v-if="product.store_history?.length"
          :entries="product.store_history"
        />
        <div class="card-meta">
          <template v-if="!isSupplier(product.source)"
            ><span class="meta-label">ASIN</span
            ><span class="mono">{{ product.asin }}</span></template
          ><span class="meta-label">{{ isSupplier(product.source) ? '供应商 SKU' : 'SKU' }}</span
          ><span class="mono" :title="product.sku">{{ product.sku }}</span>
        </div>
        <div class="source-seller">
          <span class="amazon-mark"><AppIcon name="ArrowUpRight" />{{ product.source }}</span
          ><span class="seller" :title="product.seller || '未采集卖家'"
            >卖家 · {{ product.seller || '未采集' }}</span
          >
        </div>
        <p v-if="product.import_history?.length" class="import-history">
          导入
          <span v-for="entry in product.import_history" :key="entry.importer">
            {{ entry.importer }} · {{ importTime(entry.imported_at) }}
          </span>
        </p>
      </div>
      <div class="card-footer">
        <div>
          <template v-if="product.source?.startsWith('Amazon')">
            <span class="price-caption">采购价 / {{ product.currency }}</span>
            <span class="price">{{ priceRange(product.purchase_prices ?? [], product.currency) }}</span>
          </template>
          <span class="price-caption"
            >{{
              ['GigaB2B', 'GigaB2B_CA'].includes(product.source || '')
                ? '预计总额（含打包）'
                : product.evidence_kind === 'source_only' && product.source?.startsWith('Amazon') ? '来源原价' : '售价'
            }}
            / {{ product.currency ?? 'USD' }}</span
          ><span class="price" :class="{ 'seller-risk-label': product.source?.startsWith('Amazon') && !product.prices.length }"
            >{{
              priceRange(
                ['GigaB2B', 'GigaB2B_CA'].includes(product.source || '')
                  ? product.giga_summary?.estimated_totals || []
                  : product.prices,
                product.currency ?? 'USD',
              )
            }}<small v-if="product.evidence_kind !== 'persisted_readback'">{{
              isSupplier(product.source) ? '供应商资料' : '编辑快照'
            }}</small></span
          >
        </div>
        <span class="detail-link"><AppIcon name="ArrowRight" /></span>
      </div>
    </RouterLink>
    <slot name="variants" />
  </article>
</template>
<style scoped>
.product-card-link {
  display: block;
}
</style>
