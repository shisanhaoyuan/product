<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import type { Variant } from '../api/types';
import { money, plain, safeUrl, text } from '../utils/display';
import CopyContent from './CopyContent.vue';
import ProductImage from './ProductImage.vue';
import InlineEdit from './InlineEdit.vue';
import AttributeValue from './AttributeValue.vue';
import VariantSheet from './VariantSheet.vue';
import VariantImages from './VariantImages.vue';
import SourceCapturePanel from './SourceCapturePanel.vue';
import { useProductEditing } from '../composables/useProductEditing';
const props = defineProps<{ variants: Variant[]; source?: string }>();
const emit = defineEmits<{ prelist: [skus: string[]] }>();
const selectedSku = ref('');
const editing = useProductEditing();
const checkedSkus = ref<string[]>([]);
const locked = computed(() => !!editing?.active.value || !!editing?.busy.value);
const allChecked = computed(
  () => props.variants.length > 0 && checkedSkus.value.length === props.variants.length,
);
// Surface shared variation axes in their own columns without expanding every supplier attribute.
const dimensions = computed(() => {
  const keys = new Set(props.variants.flatMap((v) => Object.keys(v.attributes)));
  return [...keys]
    .filter((key) =>
      /^(color|colour|size|pattern|finish|style|shape|theme|frame color|颜色|尺寸|款式)$/i.test(
        key,
      ),
    )
    .slice(0, 4);
});
function otherAttributes(variant: Variant) {
  return Object.entries(variant.attributes).filter(([key]) => !dimensions.value.includes(key));
}
function toggleAll() {
  checkedSkus.value = allChecked.value ? [] : props.variants.map((v) => v.sku);
}
function showCopy(sku: string) {
  selectVariant(sku);
  if (selectedSku.value === sku)
    document
      .getElementById('variant-detail')
      ?.scrollIntoView({ behavior: 'smooth', block: 'start' });
}
function selectVariant(sku: string) {
  if (sku === selectedSku.value || editing?.busy.value) return;
  if (editing?.active.value) {
    if (!window.confirm('当前内容尚未保存，切换变体将放弃这次输入。继续切换？')) return;
    editing.active.value = '';
  }
  selectedSku.value = sku;
}
watch(
  () => props.variants,
  (variants) => {
    checkedSkus.value = checkedSkus.value.filter((sku) => variants.some((v) => v.sku === sku));
    if (!variants.some((v) => v.sku === selectedSku.value))
      selectedSku.value = variants[0]?.sku || '';
  },
  { immediate: true },
);
const selected = computed(() =>
  props.variants.find((variant) => variant.sku === selectedSku.value),
);
defineExpose({ selectVariant, selectedSku });
</script>
<template>
  <VariantSheet v-if="variants.length" catalog class="catalog-sheet" :count="variants.length">
    <template #actions>
      <span class="muted" v-if="editing?.enabled.value">双击编辑，点击空白保存</span>
      <div v-if="editing?.enabled.value" class="actions">
        <span>已选 {{ checkedSkus.length }} / {{ variants.length }}</span>
        <button
          class="btn small primary"
          :disabled="!checkedSkus.length || locked"
          @click="emit('prelist', [...checkedSkus])"
        >
          所选子商品预上架
        </button>
      </div>
    </template>
    <thead>
      <tr>
        <th class="sheet-number">
          <input
            v-if="editing?.enabled.value"
            type="checkbox"
            aria-label="选择全部子商品"
            :checked="allChecked"
            :disabled="locked"
            @change="toggleAll"
          />
          <span v-else>序号</span>
        </th>
        <th class="sheet-sku">平台 SKU / ASIN</th>
        <th
          v-for="(key, i) in dimensions"
          :key="key"
          :data-section="i === 0 ? 'variants' : undefined"
        >
          {{ key }}
        </th>
        <th class="sheet-images" :data-section="!dimensions.length ? 'variants' : undefined">
          图片
        </th>
        <th data-section="prices">售价 {{ source === 'Amazon_CA' ? 'CAD' : 'USD' }}</th>
        <th>库存</th>
        <th data-section="codes">商品编码类型</th>
        <th>商品编码</th>
        <th>Swatch Variant Attribute</th>
        <th>Swatch Image URL</th>
        <th class="sheet-title" data-section="copy">标题</th>
        <th>详细描述</th>
        <th>Key Features</th>
        <th>ShippingWeight (lb)</th>
        <th>产品属性</th>
        <th v-if="editing?.enabled.value">操作</th>
      </tr>
    </thead>
    <tbody>
      <tr
        v-for="(variant, index) in variants"
        :key="variant.sku"
        class="variant-row"
        :class="{ selected: selectedSku === variant.sku }"
        :data-variant="variant.sku"
        tabindex="0"
        :aria-selected="selectedSku === variant.sku"
        @click="selectVariant(variant.sku)"
        @keydown.enter.self="selectVariant(variant.sku)"
        @keydown.space.self.prevent="selectVariant(variant.sku)"
      >
        <td class="sheet-number">
          <span>{{ index + 1 }}</span>
          <input
            v-if="editing?.enabled.value"
            v-model="checkedSkus"
            type="checkbox"
            :value="variant.sku"
            :aria-label="'选择子商品 ' + variant.sku"
            :disabled="locked"
            @click.stop
          />
        </td>
        <td class="sheet-sku">
          <button
            type="button"
            class="sheet-link"
            :disabled="locked"
            @click.stop="showCopy(variant.sku)"
          >
            {{ variant.sku
            }}<small v-if="variant.asin && variant.asin !== variant.sku"
              >ASIN {{ variant.asin }}</small
            >
          </button>
        </td>
        <td v-for="key in dimensions" :key="key">
          <AttributeValue
            v-if="key in variant.attributes"
            :value="variant.attributes[key]"
            :target="{ field: 'attributes', key, variant_sku: variant.sku }"
            :label="key"
          />
          <span class="muted" v-else>—</span>
        </td>
        <td class="sheet-images">
          <VariantImages :images="variant.images" :sku="variant.sku" :asin="variant.asin" />
          <span class="muted" v-if="!variant.images.length">暂无图片</span>
        </td>
        <td :class="{ 'quote-alert': variant.source_facts.price_source === 'NONE' }">
          <InlineEdit
            :value="variant.price"
            :target="{ field: 'price', variant_sku: variant.sku }"
            :label="variant.sku + '售价'"
            kind="money"
            ><span class="price">{{
              money(variant.price, source === 'Amazon_CA' ? 'CAD' : 'USD')
            }}</span></InlineEdit
          >
          <small v-if="variant.purchase_price">
            {{ variant.source_facts.price_source === 'KEEPA_NEW' ? 'Keepa ' : '' }}采购价 · {{ money(variant.purchase_price, source === 'Amazon_CA' ? 'CAD' : 'USD') }}
          </small>
          <small v-if="variant.source_facts.web_adjustment != null">
            {{ variant.source_facts.price_source === 'WEB' ? '网页普通价' : variant.source_facts.price_source }} · 计价 {{ money(Number(variant.source_facts.selected_price), source === 'Amazon_CA' ? 'CAD' : 'USD') }}
          </small>
          <small v-else-if="variant.source_facts.price_source === 'NONE'">无可用报价</small>
          <span
            v-if="variant.price_check.status"
            class="check-state"
            :class="{ bad: variant.price_check.status !== 'verified' }"
            >{{ variant.price_check.status === 'verified' ? '✓ 历史核验通过' : '△ 核验异常' }}</span
          >
        </td>
        <td :class="{ 'quote-alert': variant.stock === '0' && (source === 'Amazon' || source === 'Amazon_CA') }">
          <InlineEdit
            :value="variant.stock"
            :target="{ field: 'stock', variant_sku: variant.sku }"
            :label="variant.sku + '库存'"
            kind="stock"
            >{{ variant.stock ?? '—' }}</InlineEdit
          ><span
            v-if="variant.stock_check.status"
            class="check-state"
            :class="{ bad: variant.stock_check.status !== 'verified' }"
            >{{ variant.stock_check.status === 'verified' ? '✓ 历史核验通过' : '△ 核验异常' }}</span
          >
        </td>
        <td>
          <InlineEdit
            :value="variant.product_id_type"
            :target="{ field: 'product_id_type', variant_sku: variant.sku }"
            :label="variant.sku + '商品编码类型'"
          />
        </td>
        <td class="sheet-code">
          <InlineEdit
            :value="variant.ean"
            :target="{ field: 'ean', variant_sku: variant.sku }"
            :label="variant.sku + '商品编码'"
            >{{ variant.ean || '空' }}</InlineEdit
          >
        </td>
        <td>
          <InlineEdit
            :value="variant.swatch_attribute"
            :target="{ field: 'swatch_attribute', variant_sku: variant.sku }"
            :label="variant.sku + '色卡属性'"
          />
        </td>
        <td>
          <InlineEdit
            :value="variant.swatch_image"
            :target="{ field: 'swatch_image', variant_sku: variant.sku }"
            :label="variant.sku + '色卡图片链接'"
            kind="images-url"
            ><ProductImage thumbnail
              :listing-id="editing?.listingId.value"
              v-if="variant.swatch_image"
              :src="variant.swatch_image"
              image-class="table-thumb"
            /><span v-else class="muted">未记录色卡图片</span></InlineEdit
          >
        </td>
        <td class="sheet-title">
          <InlineEdit
            :value="variant.copy.title"
            :target="{ field: 'copy.title', variant_sku: variant.sku }"
            :label="variant.sku + '标题'"
            ><div class="variant-title-text">
              {{ plain(variant.copy.title) || '未记录标题' }}
            </div></InlineEdit
          ><span class="sheet-count">{{ plain(variant.copy.title).length }} 个字符</span>
        </td>
        <td>
          <button class="sheet-link" :disabled="locked" @click.stop="showCopy(variant.sku)">
            {{ plain(variant.copy.description).length }} 个字符
          </button>
        </td>
        <td>
          <button class="sheet-link" :disabled="locked" @click.stop="showCopy(variant.sku)">
            {{ variant.copy.features.filter((value) => plain(value)).length }} 条卖点
          </button>
        </td>
        <td>
          <InlineEdit
            :value="variant.shipping_weight"
            :target="{ field: 'shipping_weight', variant_sku: variant.sku }"
            :label="variant.sku + '运输重量'"
          />
        </td>
        <td class="other-attributes">
          <details v-if="otherAttributes(variant).length">
            <summary>{{ otherAttributes(variant).length }} 项属性</summary>
            <div v-for="[key, value] in otherAttributes(variant)" :key="key">
              <strong>{{ key }}</strong>
              <AttributeValue
                :value="value"
                :target="{ field: 'attributes', key, variant_sku: variant.sku }"
                :label="key"
              />
            </div>
          </details>
          <span v-else class="muted">—</span>
        </td>
        <td v-if="editing?.enabled.value">
          <button class="btn small" :disabled="locked" @click.stop="emit('prelist', [variant.sku])">
            预上架
          </button>
        </td>
      </tr>
    </tbody>
  </VariantSheet>
  <div v-else class="empty">当前快照未记录子变体行；可用价格与库存在商品档案及填写属性中查看。</div>
  <div id="variant-detail">
    <div v-if="selected" :key="selected.sku" class="variant-detail">
      <div class="variant-detail-head">
        <ProductImage thumbnail
          :listing-id="editing?.listingId.value"
          :src="selected.images[0]"
          image-class="table-thumb"
        />
        <div>
          <p class="eyebrow">SELECTED VARIANT / {{ selected.sku }}</p>
          <h3>{{ plain(selected.copy.title) || '本行未记录标题' }}</h3>
          <span class="subtitle"
            >ASIN：{{ selected.asin || '未记录' }}　卖家：{{ selected.seller || '未采集' }}　<a
              v-if="safeUrl(selected.source_url)"
              class="detail-link"
              :href="safeUrl(selected.source_url)"
              target="_blank"
              rel="noopener noreferrer"
              >查看本变体来源 ↗</a
            ></span
          >
        </div>
      </div>
      <div v-if="selected.identity_note" class="notice warning notice-space">
        {{ selected.identity_note }}
      </div>
      <div class="variant-edit-meta">
        <label
          >卖家<span v-if="selected.seller_origin === 'parent'" class="muted">
            · 沿用主商品</span
          ></label
        ><InlineEdit
          :value="selected.seller"
          :target="{ field: 'seller', variant_sku: selected.sku }"
          label="子变体卖家"
        />
        <label>图片</label
        ><VariantImages :images="selected.images" :sku="selected.sku" :asin="selected.asin" />
        <label>商品编码类型</label
        ><InlineEdit
          :value="selected.product_id_type"
          :target="{ field: 'product_id_type', variant_sku: selected.sku }"
          label="子变体商品编码类型"
        />
        <label>色卡属性</label
        ><InlineEdit
          :value="selected.swatch_attribute"
          :target="{ field: 'swatch_attribute', variant_sku: selected.sku }"
          label="子变体色卡属性"
        />
        <label>色卡图片</label
        ><InlineEdit
          :value="selected.swatch_image"
          :target="{ field: 'swatch_image', variant_sku: selected.sku }"
          label="子变体色卡图片链接"
          kind="images-url"
          ><ProductImage thumbnail
            :listing-id="editing?.listingId.value"
            v-if="selected.swatch_image"
            :src="selected.swatch_image"
            image-class="table-thumb"
          /><span v-else>未记录</span></InlineEdit
        >
        <label>运输重量 lb</label
        ><InlineEdit
          :value="selected.shipping_weight"
          :target="{ field: 'shipping_weight', variant_sku: selected.sku }"
          label="子变体运输重量"
        />
      </div>
      <CopyContent :copy="selected.copy" :variant-sku="selected.sku" />
      <SourceCapturePanel
        :source="source"
        v-if="editing?.listingId.value"
        :listing-id="editing.listingId.value"
        :asin="selected.asin"
        :sku="selected.sku"
        :refresh-key="selected"
      />
      <details class="details">
        <summary>本子 SKU 来源、价格与库存核验</summary>
        <pre class="json-block">{{
          text({
            source_facts: selected.source_facts,
            price_check: selected.price_check,
            stock_check: selected.stock_check,
          })
        }}</pre>
      </details>
      <details class="details">
        <summary>原始表格单元格（按 SKU 保存）</summary>
        <pre class="json-block">{{ text(selected.raw_cells) }}</pre>
      </details>
    </div>
  </div>
</template>

<style scoped>
td.quote-alert, td.quote-alert :deep(.price) { color: #b42318; background: #fff1f0; font-weight: 700; }
.catalog-sheet {
  padding: 0 16px 16px;
}
.sheet-sku small {
  display: block;
  margin-top: 5px;
  color: #6a717a;
}
.sheet-number input {
  display: block;
  margin: 5px auto;
}
.sheet-grid td :deep(.attribute-json) {
  margin: 3px 0 0;
  font-size: 11px;
}
.sheet-grid td :deep(.attribute-json:not([open])) {
  opacity: 0.65;
}
.sheet-title .variant-title-text {
  line-height: 1.4;
}
.other-attributes details[open] {
  width: 250px;
  max-height: 230px;
  overflow: auto;
}
.other-attributes summary {
  cursor: pointer;
}
</style>
