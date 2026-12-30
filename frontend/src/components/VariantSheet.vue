<script setup lang="ts">
import { nextTick, ref } from 'vue';

defineProps<{
  count: number; single?: boolean; catalog?: boolean; differences?: boolean;
  optionalCount?: number; optionalOpen?: boolean; optionalErrors?: number; expandable?: boolean;
}>();
const emit = defineEmits<{ toggleOptional: [] }>();
const wide = ref(false);
const sheet = ref<HTMLDivElement>();
async function toggleSize() {
  wide.value = !wide.value;
  await nextTick();
  sheet.value?.scrollIntoView({ block: 'start', inline: 'nearest' });
}
const viewport = ref<HTMLDivElement>();

let previousLeft = 0;
async function toggleOptional() {
  const left = viewport.value?.scrollLeft ?? 0;
  emit('toggleOptional');
  await nextTick();
  if (viewport.value?.querySelector('th[data-section="optional"]')) {
    previousLeft = left;
    moveTo('optional');
  } else if (viewport.value) viewport.value.scrollLeft = previousLeft;
}

// Start each section just beyond the pinned identity columns, without changing rows.
function moveTo(section: string) {
  const box = viewport.value;
  const target = box?.querySelector<HTMLElement>('th[data-section="' + section + '"]');
  const identity = box?.querySelector<HTMLElement>('th.sheet-sku');
  if (!box || !identity || !target) return;
  box.scrollLeft += target.getBoundingClientRect().left - identity.getBoundingClientRect().right;
}
</script>

<template>
  <div ref="sheet" class="variant-sheet" :class="{ 'sheet-wide': wide }">
    <div class="sheet-tools">
      <strong v-if="single">单规格商品</strong>
      <strong v-else
        >子商品 <span>{{ count }}</span></strong
      >
      <nav :aria-label="single ? '商品列定位' : '子商品列定位'">
        <button type="button" @click="moveTo('variants')">规格与图片</button>
        <button type="button" @click="moveTo('prices')">价格与库存</button>
        <button v-if="!catalog" type="button" @click="moveTo('cost')">来源核价</button>
        <button v-if="differences" type="button" @click="moveTo('diff')">其他差异</button>
        <button v-if="catalog" type="button" @click="moveTo('codes')">商品编码</button>
        <button type="button" @click="moveTo('copy')">标题与卖点</button>
        <button v-if="optionalCount" type="button" :aria-expanded="!!optionalOpen" class="optional-toggle"
          @click="toggleOptional">
          {{ optionalOpen ? '收起选填项' : '查看选填项' }}（{{ optionalCount }}）
          <span v-if="optionalErrors">{{ optionalErrors }} 列异常</span>
        </button>
        <button v-if="!catalog" type="button" @click="moveTo('codes')">商品编码</button>
      </nav>
      <slot name="actions" />
      <button v-if="expandable" type="button" class="btn small sheet-expand" :aria-pressed="wide" @click="toggleSize">
        {{ wide ? '还原表格' : '放大表格' }}
      </button>
    </div>
    <div
      ref="viewport"
      class="sheet-viewport"
      tabindex="0"
      role="region"
      :aria-label="single ? '商品核对表，可横向滚动' : '子商品核对表，可横向滚动'"
    >
      <table
        class="sheet-grid"
        :class="{ 'variant-catalog-table': catalog }"
        :aria-label="single ? '商品明细' : '子商品明细'"
      >
        <slot />
      </table>
    </div>
  </div>
</template>

<style>
.variant-sheet {
  --sheet-line: #d6d8db;
  --sheet-n: 44px;
  --sheet-id: 164px;
  min-width: 0;
  max-width: 100%;
  container-type: inline-size;
  color: #30343b;
  font-size: 13px;
}
.variant-sheet { scroll-margin-top: calc(var(--header-height) + 50px); }
.listing-workspace .sheet-grid .sheet-sku { padding: 6px; }
.listing-workspace .sheet-grid :is(th, td):not(.sheet-number, .sheet-sku, .sheet-images) { padding-inline: 7px; }
.listing-workspace:has(.sheet-wide) { grid-template-columns: minmax(0, 1fr); }
.listing-workspace:has(.sheet-wide) > .listing-sku-sidebar { display: none; }
.sheet-wide .sheet-viewport { max-height: 74vh; }
.sheet-wide .sheet-grid { font-size: 15px; }
.sheet-wide .sheet-grid td { padding-block: 12px; }
.sheet-tools,
.sheet-tools nav {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
}
.sheet-tools {
  gap: 10px 18px;
  padding: 10px 0;
}
.sheet-tools strong {
  font-size: 15px;
}
.sheet-tools strong span {
  color: #707781;
  font-weight: 500;
}
.sheet-tools nav {
  gap: 4px;
  margin-right: auto;
}
.sheet-tools nav button {
  border: 0;
  background: none;
  color: #b24a06;
  padding: 5px 7px;
  font: inherit;
  cursor: pointer;
}
.sheet-tools nav .optional-toggle {
  border: 1px solid #d6e1ec;
  border-radius: 5px;
  background: #f5f9fd;
  color: #305e87;
}
.optional-toggle::after { content: '▾'; margin-left: 3px; }
.optional-toggle[aria-expanded="true"]::after { content: '▴'; }
.optional-toggle span { color: #bb252e; font-weight: 600; }
.sheet-tools nav button[aria-pressed="true"],
.sheet-tools nav button:hover,
.sheet-tools nav button:focus-visible {
  background: #fff2e3;
  color: #913800;
}
.sheet-viewport {
  max-height: min(62vh, 700px);
  overflow: auto;
  border: 1px solid var(--sheet-line);
  scroll-padding: 50px 0 0 calc(var(--sheet-id) + var(--sheet-n));
  isolation: isolate;
}
.sheet-grid {
  width: max-content;
  min-width: 100%;
  border-collapse: separate;
  border-spacing: 0;
  text-align: left;
  font-size: 13px;
  line-height: 1.4;
  background: white;
}
.sheet-grid :is(th, td) {
  box-sizing: border-box;
  vertical-align: middle;
  border: solid var(--sheet-line);
  border-width: 0 1px 1px 0;
  padding: 7px 9px;
  overflow-wrap: anywhere;
  background: var(--cell-bg, #fff);
  min-width: 124px;
  max-width: 280px;
}
.sheet-grid tr > :last-child {
  border-right: none;
}
.sheet-grid tbody tr:last-child > td {
  border-bottom: none;
}
.sheet-grid th {
  position: sticky;
  top: 0;
  z-index: 3;
  font-weight: 500;
  background: #f6f6f7;
  color: #2e3136;
  height: 36px;
}
.sheet-grid td {
  height: 110px;
  font-variant-numeric: tabular-nums;
}
.sheet-grid :is(.sheet-number, .sheet-sku) {
  position: sticky;
  left: 0;
  z-index: 2;
  width: var(--sheet-n);
  min-width: var(--sheet-n);
  max-width: var(--sheet-n);
  padding: 5px;
  background: #f6f6f7;
  text-align: center;
}
.sheet-grid .sheet-sku {
  width: var(--sheet-id);
  min-width: var(--sheet-id);
  max-width: var(--sheet-id);
  left: var(--sheet-n);
  padding: 7px 9px;
  text-align: left;
  box-shadow: 5px 0 8px -5px #20263352;
}
.sheet-grid th:is(.sheet-number, .sheet-sku) {
  z-index: 4;
}
.sheet-grid td.sheet-sku {
  background: var(--cell-bg, white);
}
.sheet-grid tr.active .sheet-number {
  box-shadow: inset 3px 0 #3878ac;
}
.sheet-grid tr.selected,
.sheet-grid tr:has(.variant-select:checked) {
  --cell-bg: #fff9f1;
}
.sheet-grid tbody tr:hover {
  --cell-bg: #f4f8fc;
}
.sheet-grid tr.selected .sheet-number,
.sheet-grid tr:has(.variant-select:checked) .sheet-number {
  background: #ffebd2;
  color: #943c03;
  box-shadow: inset 3px 0 #eb771c;
}
.sheet-grid td:focus-within {
  outline: 2px solid #c35b12;
  outline-offset: -2px;
}
.sheet-grid .sheet-title {
  min-width: 395px;
  max-width: 395px;
}
.sheet-grid .sheet-count {
  display: block;
  text-align: right;
  color: #727880;
  font-size: 12px;
  margin-top: 4px;
}
.sheet-grid .sheet-link {
  display: block;
  padding: 0;
  font: inherit;
  color: inherit;
  text-align: left;
  background: none;
  border: none;
  overflow-wrap: anywhere;
  white-space: normal;
  cursor: pointer;
}
.sheet-grid span.sheet-link {
  cursor: default;
}
.sheet-grid button.sheet-link:hover {
  color: #a44709;
  text-decoration: underline;
}
.sheet-grid .sheet-images {
  min-width: 124px;
  width: 124px;
  padding: 5px 8px;
}
.sheet-grid .variant-image-grid {
  display: grid;
  grid-template-columns: repeat(3, 32px);
  gap: 4px;
  margin: 0;
}
.sheet-grid .variant-image-grid :is(.variant-thumb, .image-placeholder, .variant-image-button) {
  width: 32px;
  height: 32px;
  min-height: 0;
  border-radius: 1px;
  overflow: hidden;
}
.sheet-grid .variant-image-grid .variant-thumb {
  display: block;
  object-fit: contain;
}
.sheet-grid .variant-image-grid .image-placeholder {
  font-size: 0;
}
.sheet-grid .variant-image-caption {
  display: flex;
  margin-top: 4px;
}
.sheet-grid .variant-image-caption span {
  display: none;
}
.sheet-grid .variant-image-caption .btn {
  padding: 0;
  min-height: 20px;
  border: 0;
  font-size: 12px;
  color: #af4807;
  background: transparent;
  box-shadow: none;
}
.sheet-grid .sheet-code {
  min-width: 164px;
}
@container (max-width: 600px) {
  .sheet-viewport {
    --sheet-n: 39px;
    --sheet-id: 110px;
  }
  .sheet-grid .sheet-title {
    min-width: 235px;
    max-width: 235px;
  }
  .sheet-grid .sheet-sku {
    font-size: 12px;
  }
  .sheet-tools nav button {
    padding: 4px;
    font-size: 12px;
  }
}
</style>
