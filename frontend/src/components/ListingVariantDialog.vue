<script lang="ts">
const names = {
  productName: '标题',
  shortDescription: '详细描述',
  longDescription: '详细描述',
  keyFeatures: '五点描述 · Key Features',
  images: '商品图片',
};
export type VariantEditorField = keyof typeof names;
</script>
<script setup lang="ts">
import { computed, onMounted, onBeforeUnmount, ref, nextTick } from 'vue';
import type { ListingRow, JsonSchema } from '../api/publishing';
import { plain } from '../utils/display';
import AppIcon from './AppIcon.vue';
import ListingRichText, { clean } from './ListingRichText.vue';
import ListingImagePicker from './ListingImagePicker.vue';

const props = defineProps<{
  bid: string;
  row: ListingRow;
  field: VariantEditorField;
  schema?: JsonSchema;
  asin: string;
  sourceImages: string[];
  readonly: boolean;
}>();
const emit = defineEmits<{ close: []; apply: [value: string | string[]]; zoom: [url: string] }>();
const dialog = ref<HTMLDialogElement>();
const picker = ref<InstanceType<typeof ListingImagePicker>>();
const isImage = props.field === 'images';
const isFeatures = props.field === 'keyFeatures';
const isTitle = props.field === 'productName';
const signature = computed(() => {
  const { listing_id, source_sku, product_type, visible } = props.row;
  return JSON.stringify([
    props.bid,
    listing_id,
    source_sku,
    props.asin,
    product_type,
    ...(isImage
      ? [visible.mainImageUrl, visible.productSecondaryImageURL]
      : [visible[props.field]]),
  ]);
});
const original = signature.value;
const changed = computed(() => original !== signature.value);
const disabled = computed(() => props.readonly || changed.value);
const value = props.row.visible[props.field];
const secondary = props.row.visible.productSecondaryImageURL;
const urls = [props.row.visible.mainImageUrl, ...(Array.isArray(secondary) ? secondary : [])];
const items = ref<string[]>(
  isImage
    ? [...new Set(urls.filter((url): url is string => typeof url === 'string' && !!url.trim()))]
    : Array.isArray(value) && value.length
      ? value.map(String)
      : [''],
);
const content = ref(typeof value === 'string' ? value : '');
const limit = computed(() =>
  isTitle ? Math.min(199, props.schema?.maxLength ?? 199) : props.schema?.maxLength,
);
const count = computed(() => Array.from(isTitle ? content.value : plain(content.value)).length);
const over = computed(() =>
  isFeatures
    ? items.value.some((s) => Array.from(s).length > (props.schema?.items?.maxLength ?? Infinity))
    : !isImage && count.value > (limit.value ?? Infinity),
);
async function addFeature() {
  items.value.push('');
  await nextTick();
  dialog.value
    ?.querySelectorAll('textarea')
    .item(items.value.length - 1)
    ?.focus();
}
function confirm() {
  if (disabled.value || picker.value?.pending || over.value) return;
  if (isImage) emit('apply', items.value);
  else if (isFeatures) emit('apply', items.value.map((s) => s.trim()).filter(Boolean));
  else emit('apply', (isTitle ? content.value : clean(content.value)).trim());
}
onMounted(() => {
  dialog.value?.showModal();
  if (!disabled.value && !isImage)
    dialog.value
      ?.querySelector<HTMLElement>('textarea,[contenteditable="true"]')
      ?.focus({ preventScroll: true });
});
onBeforeUnmount(() => dialog.value?.close());
</script>
<template>
  <dialog
    ref="dialog"
    class="variant-dialog"
    :class="{ wide: isImage || (!isTitle && !isFeatures) }"
    :aria-label="names[field]"
    @cancel.prevent="emit('close')"
  >
    <header>
      <h3>{{ names[field] }}</h3>
      <span
        >SKU {{ row.platform_sku }}<template v-if="asin">　·　ASIN {{ asin }}</template></span
      >
      <button type="button" class="icon-btn" aria-label="关闭窗口" @click="emit('close')">
        <AppIcon name="X" />
      </button>
    </header>
    <div class="dialog-body">
      <ListingImagePicker
        v-if="isImage"
        ref="picker"
        v-model="items"
        :bid="bid"
        :listing-id="row.listing_id"
        :sku="row.source_sku"
        :asin="asin"
        :source-images="sourceImages"
        :disabled="disabled"
        @zoom="emit('zoom', $event)"
      />
      <textarea
        v-else-if="isTitle"
        v-model="content"
        :readonly="disabled"
        rows="4"
        aria-label="商品标题"
        placeholder="填写商品标题"
      />
      <template v-else-if="isFeatures">
        <div v-for="(_, i) in items" :key="i" class="feature">
          <span>{{ i + 1 }}</span>
          <textarea
            v-model="items[i]"
            :readonly="disabled"
            rows="2"
            :aria-label="'卖点 ' + (i + 1)"
            placeholder="填写一条卖点"
          />
          <button
            v-if="!disabled"
            type="button"
            class="icon-btn"
            :aria-label="'移除卖点 ' + (i + 1)"
            @click="items.splice(i, 1)"
          >
            <AppIcon name="Trash2" />
          </button>
        </div>
        <button
          v-if="!disabled"
          class="btn"
          type="button"
          :disabled="schema?.maxItems != null && items.length >= schema.maxItems"
          @click="addFeature"
        >
          ＋ 添加更多
        </button>
      </template>
      <ListingRichText v-else v-model="content" :disabled="disabled" label="详细描述" />
    </div>
    <footer>
      <span v-if="changed" role="alert">资料已更新，请关闭后重新打开。</span>
      <span v-else-if="readonly">仅查看</span>
      <span v-else-if="isImage">{{ picker?.pending || '第一张为主图，拖动可调整顺序' }}</span>
      <span v-else-if="isFeatures" :class="{ over }"
        >已填 {{ items.filter((s) => s.trim()).length }} 条<template v-if="schema?.minItems">
          · 至少 {{ schema.minItems }} 条</template
        ><template v-if="schema?.items?.maxLength">
          · 每条最多 {{ schema.items.maxLength }} 字符</template
        ></span
      >
      <span v-else :class="{ over }"
        >{{ count }}{{ limit ? ' / ' + limit : '' }} 个字符{{
          isTitle ? ' · 建议 50–75 字符' : ' · 保存时按刊登规则统一排版'
        }}</span
      >
      <button type="button" class="btn" @click="emit('close')">
        {{ disabled ? '关闭' : '取消' }}
      </button>
      <button
        v-if="!disabled"
        type="button"
        class="btn confirm"
        :disabled="!!picker?.pending || over"
        @click="confirm"
      >
        确定
      </button>
    </footer>
  </dialog>
</template>
<style scoped>
.variant-dialog {
  padding: 0;
  width: min(740px, 94vw);
  max-height: 90dvh;
  border: none;
  border-radius: 9px;
  background: white;
  color: #303539;
  font-size: 14px;
  box-shadow: 0 16px 60px #11182733;
}
.variant-dialog[open] {
  display: flex;
  flex-direction: column;
}
.variant-dialog.wide {
  width: min(980px, 94vw);
}
.variant-dialog::backdrop {
  background: #10182073;
}
header,
footer,
.feature {
  display: flex;
  align-items: center;
  gap: 12px;
}
header,
footer {
  padding: 14px 22px;
}
header {
  border-bottom: 1px solid #e2e4e7;
  flex-wrap: wrap;
}
header h3 {
  font-size: 18px;
  margin: 0;
}
header span,
footer span,
.feature span {
  color: #656e7a;
  font-size: 13px;
}
footer span {
  margin-right: auto;
}
header button {
  margin: 0 0 0 auto;
}
.icon-btn {
  display: grid;
  place-items: center;
  background: transparent;
  color: #747c85;
  border: 0;
  padding: 7px;
  cursor: pointer;
  border-radius: 4px;
}
.icon-btn:hover {
  background: #f1f3f5;
}
.dialog-body {
  padding: 20px 22px;
  overflow: auto;
  overscroll-behavior: contain;
}
.feature {
  margin-bottom: 14px;
}
.feature span {
  min-width: 1.5em;
  text-align: center;
}
.feature button:hover,
footer .over,
footer [role='alert'] {
  color: #b33822;
}
footer {
  border-top: 1px solid #e2e4e7;
}
footer .btn {
  min-width: 72px;
}
footer .confirm {
  background: #398c29;
  border-color: #398c29;
  color: white;
}
footer .confirm:hover {
  background: #29791c;
}
.dialog-body :deep(.listing-richtext-body),
.dialog-body :deep(.listing-richtext textarea) {
  min-height: min(46vh, 460px);
}
.dialog-body :deep(.listing-richtext-toolbar) {
  flex-wrap: wrap;
}
@media (max-width: 600px) {
  header,
  footer,
  .dialog-body {
    padding: 12px;
  }
  header span {
    order: 3;
    width: 100%;
  }
  .feature {
    gap: 4px;
  }
}
</style>
