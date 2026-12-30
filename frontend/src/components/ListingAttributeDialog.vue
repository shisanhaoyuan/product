<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import type { ListingRow } from '../api/publishing';
import type { ComparisonField } from '../utils/listingOptionalComparison';
import ListingSchemaField from './ListingSchemaField.vue';
import CanadaTaxCodeField from './CanadaTaxCodeField.vue';

const props = defineProps<{
  field: Pick<ComparisonField, 'section' | 'key' | 'schema' | 'path'> & {
    optional?: ComparisonField;
    required: boolean;
    variant?: boolean;
  };
  row: ListingRow;
  asin?: string;
  bid: string;
  canada: boolean;
  labels: Record<string, string>;
  readonly: boolean;
}>();
const emit = defineEmits<{ close: []; apply: [value: unknown] }>();
const dialog = ref<HTMLDialogElement>();
const kind = computed(() => props.field.variant ? '变体规格' : props.field.optional ? '选填属性' : '商品属性');
const warnings = computed(() => {
  const field = props.field.optional;
  if (!field) return [];
  if (field.different) return field.cells.get(props.row.platform_sku)?.warnings || [];
  return [...field.cells].flatMap(([sku, cell]) => cell.warnings.map(message => sku + '：' + message));
});
const source = computed(() => {
  const { variant, section, key } = props.field;
  if (variant && Object.hasOwn(props.row.variant_values || {}, key)) return props.row.variant_values![key];
  return props.row[section][key];
});
const signature = computed(() => JSON.stringify([props.row.listing_id, props.row.product_type, source.value]));
const original = signature.value;
const changed = computed(() => original !== signature.value);
const draft = ref(source.value === undefined ? undefined : JSON.parse(JSON.stringify(source.value)));
function apply() {
  if (props.readonly || changed.value) return;
  if (dialog.value?.querySelector('[data-invalid-json="true"]')) return;
  const invalid = Array.from(dialog.value?.querySelectorAll('input') || []).find(input => input.validity.customError);
  if (invalid) {
    invalid.reportValidity();
    return;
  }
  emit('apply', Array.isArray(draft.value) && !draft.value.length ? undefined : draft.value);
}
onMounted(() => dialog.value?.showModal());
onBeforeUnmount(() => dialog.value?.close());
</script>
<template>
  <dialog ref="dialog" class="attribute-dialog" :aria-label="kind + '编辑'" @cancel.prevent="emit('close')">
    <header>
      <strong>{{ readonly ? '查看' : '编辑' }}{{ kind }}</strong>
      <span>SKU {{ row.platform_sku }}<template v-if="asin"> · ASIN {{ asin }}</template></span>
    </header>
    <div class="attribute-body">
      <p v-if="!readonly && field.optional && !field.optional.different && field.optional.cells.size > 1" class="muted">
        {{ canada && field.path === 'orderable.productTaxCode' ? '税务编码将按同组规则同步。' : '只修改当前 SKU。属性值不一致时，将在子变体表右侧分行显示。' }}
      </p>
      <p v-if="changed" role="alert">此属性已更新，请关闭后重新打开。</p>
      <p v-for="warning in warnings" :key="warning" class="seller-risk-label">{{ warning }}</p>
      <CanadaTaxCodeField v-if="canada && field.path === 'orderable.productTaxCode'" v-model="draft"
        :bid="bid" :required="field.required" :disabled="readonly || changed" />
      <ListingSchemaField v-else v-model="draft" :name="field.key" :schema="field.schema"
        :labels="labels" :path="field.path" :required="field.required" :disabled="readonly || changed" />
    </div>
    <footer>
      <button type="button" class="btn" @click="emit('close')">{{ readonly ? '关闭' : '取消' }}</button>
      <button v-if="!readonly" type="button" class="btn primary" :disabled="changed" @click="apply">确定</button>
    </footer>
  </dialog>
</template>
<style scoped>
.attribute-dialog { padding: 0; width: min(780px, 94vw); max-height: 88vh; border: 0; border-radius: 12px; color: #294051; }
.attribute-dialog[open] { display: flex; flex-direction: column; }
.attribute-dialog::backdrop { background: #172f4966; }
header, footer { display: flex; align-items: center; flex-wrap: wrap; gap: 10px 18px; padding: 16px 22px; background: #f5f8fb; }
header span { font-size: 13px; color: #526c83; }
footer { justify-content: flex-end; }
.attribute-body { padding: 20px 22px; overflow: auto; }
.attribute-body :deep(.listing-field) { margin-bottom: 0; }
</style>
