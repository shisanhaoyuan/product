<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { attributeText, type ComparisonField } from '../utils/listingOptionalComparison';
import { attributeLabel } from '../utils/listingAttributeLabel';
import type { ListingVariantGroup, ListingRow, ListingSpec } from '../api/publishing';
import type { VariantEditorField } from './ListingVariantDialog.vue';
import VariantSheet from './VariantSheet.vue';
import ProductImage from './ProductImage.vue';
import { plain } from '../utils/display';
import ListingSchemaField from './ListingSchemaField.vue';
import { axisTargets, displayedAxes, sortVariantRows, variantEditorColumns, variantFeedback } from '../utils/listingVariants';
import { listingIdentityLabel } from '../utils/listingIdentity';
import type { VariantPriceDisplay } from '../utils/listingVariantPrices';
const props = withDefaults(
  defineProps<{
    group: ListingVariantGroup;
    rows: ListingRow[];
    activeSku: string;
    specs: Record<string, ListingSpec>;
    asins: Record<string, string>;
    labels: Record<string, string>;
    disabled: boolean;
    canRestoreAxes?: boolean;
    axesLoading?: boolean;
    fieldErrors?: Map<string, Map<string, string>>;
    requiredGaps?: Map<string, { path: string }[]>;
    selectable?: boolean;
    comparison?: ComparisonField[];
    matching?: Set<string>;
    editableSkus: string[];
    prices?: Record<string, VariantPriceDisplay>;
    pricesOnly?: boolean;
    fallbackStock?: Record<string, string | null>;
  }>(),
  { selectable: true, comparison: () => [] },
);
const emit = defineEmits<{
  select: [sku: string];
  attribute: [sku: string, path: string, variant?: boolean];
  inspect: [sku: string, path: string];
  edit: [sku: string, field: VariantEditorField];
  zoom: [url: string];
  stock: [sku: string, input: HTMLInputElement];
  groupStock: [quantity: number];
  cost: [sku: string, key: 'original_price' | 'shipping_fee', value: string];
  resetCost: [sku: string];
  selling: [sku: string, input: HTMLInputElement];
  axes: [axes: string[]];
  restoreAxes: [];
  primary: [sku: string];
  value: [sku: string, key: string, value: unknown];
  refresh: [];
}>();
const rowsBySku = computed(() => new Map(props.rows.map((row) => [row.platform_sku, row])));
const targets = computed(() => axisTargets(props.group, props.editableSkus));
const axes = computed(() => displayedAxes(props.group, props.rows, props.activeSku));
function fieldError(sku: string, path: string) {
  return props.fieldErrors?.get(sku)?.get(path.toLowerCase()) || '';
}
const savedMembers = computed(() => new Map(props.group.members.map(m => [m.platform_sku, m.values])));
function groupFieldChanged(sku: string, key: string) {
  const row = rowsBySku.value.get(sku);
  if (!row) return false;
  const value = Object.hasOwn(row.variant_values || {}, key) ? row.variant_values?.[key] : row.visible[key];
  return !axes.value.includes(key) || JSON.stringify(value ?? null) !== JSON.stringify(savedMembers.value.get(sku)?.[key] ?? null);
}
const groupedErrors = computed(() => {
  const messages = new Map<string, Set<string>>();
  for (const { message, platform_sku, path } of props.group.errors) {
    if (message.includes('差异属性组合重复') && columns.value.length) continue;
    const key = path?.split('.')[1];
    if (platform_sku && props.group.axes.includes(key) && groupFieldChanged(platform_sku, key)) continue;
    const skus = messages.get(message) ?? new Set<string>();
    if (platform_sku) skus.add(platform_sku);
    messages.set(message, skus);
  }
  if (feedback.value.duplicates.size)
    messages.set('同组子 SKU 的差异属性组合重复，请核对标红的规格。', feedback.value.duplicates);
  return Array.from(messages, ([message, skus]) => ({ message, skus: [...skus] }));
});
function missingField(sku: string, path: string, fallback: boolean) {
  if (fieldError(sku, path)) return true;
  return props.requiredGaps?.get(sku)?.some(entry => entry.path === path) ?? fallback;
}
function weight(value: unknown) {
  if (value == null || value === '') return '—';
  if (typeof value === 'object') {
    const { measure, unit } = value as { measure?: number; unit?: string };
    return measure == null ? '—' : [measure, unit].filter((v) => v != null).join(' ');
  }
  return String(value) + ' lb';
}
function strings(value: unknown) {
  return Array.isArray(value)
    ? value.filter((v): v is string => typeof v === 'string' && !!v.trim())
    : [];
}
const members = computed(() =>
  props.group.members.map((m) => {
    const sku = m.platform_sku;
    const row = m.in_batch ? rowsBySku.value.get(sku) : undefined;
    const visible = row?.visible ?? m.values;
    const code = row?.identification;
    const swatches = Array.isArray(visible.swatchImages) ? visible.swatchImages : [];
    const title = plain(visible.productName);
    const description = plain(visible.shortDescription || visible.longDescription);
    const features = strings(visible.keyFeatures).map(plain).filter(Boolean);
    return {
      ...m,
      row,
      price: row ? props.prices?.[sku] : undefined,
      editable: !!row && canEdit(sku),
      navigable: !!row && props.selectable,
      values: row ? { ...visible, ...row.variant_values } : visible,
      stock: row ? (row.target_stock ?? props.fallbackStock?.[sku]) : null,
      images: strings([visible.mainImageUrl, ...strings(visible.productSecondaryImageURL)]),
      hasMain: !!strings([visible.mainImageUrl]).length,
      codeType: code?.mode === 'exemption' ? '豁免' : code?.type,
      code: code?.mode === 'exemption' ? code.submission_id : code?.value,
      swatch: swatches
        .map((s) => s?.swatchVariantAttribute)
        .filter(Boolean)
        .join(' / '),
      copy: [
        { key: 'productName', missing: !title, text: title || '未填写', hint: '', count: title.length },
        { key: 'keyFeatures', missing: !features.length, text: features.length ? features.length + ' 条卖点' : '未填写', hint: features.join('\n') },
        {
          key:
            visible.shortDescription ||
            (!visible.longDescription &&
              (fieldSchema(sku, 'shortDescription') || !fieldSchema(sku, 'longDescription')))
              ? 'shortDescription'
              : 'longDescription',
          missing: !description, text: description ? description.length + ' 个字符' : '未填写',
          hint: description,
        },
      ] as const,
      weight: weight(row?.orderable.ShippingWeight),
      type: row?.product_type,
    };
  }),
);
const columns = computed(() => (props.pricesOnly ? [] : variantEditorColumns(axes.value)));
const feedback = computed(() => {
  const reported = new Map<string, string>();
  for (const issue of props.group.errors) {
    const key = issue.path?.split('.')[1];
    if (issue.platform_sku && columns.value.includes(key) && !groupFieldChanged(issue.platform_sku, key))
      reported.set(issue.platform_sku + '.' + key, issue.message);
  }
  return variantFeedback(members.value, columns.value, fieldSchema,
    (sku, key) => reported.get(sku + '.' + key) || fieldError(sku, 'visible.' + key));
});
// null 表示上架价，避免和类目动态属性的字段名冲突。
const sort = ref<{ key: string | null; direction: 'ascending' | 'descending' }>();
const editingAxis = ref<{ sku: string; key: string; text: string }>();
function direction(key: string | null) {
  return sort.value?.key === key ? sort.value.direction : 'none';
}
function toggleSort(key: string | null) {
  const current = direction(key);
  sort.value = current === 'descending' ? undefined
    : { key, direction: current === 'ascending' ? 'descending' : 'ascending' };
}
const sortHints = {
  none: { icon: '↕', action: '升序排列' },
  ascending: { icon: '↑', action: '降序排列' },
  descending: { icon: '↓', action: '恢复原始顺序' },
};
watch(columns, keys => {
  if (sort.value?.key != null && !keys.includes(sort.value.key)) {
    sort.value = undefined;
    editingAxis.value = undefined;
  }
});
const stockDialog = ref<HTMLDialogElement>();
const stockInput = ref<HTMLInputElement>();
const stockCount = computed(() => members.value.filter(m => m.editable).length);
// 暂存尚未输完的空值或无效数字，避免重绘时显示来源库存。
// A late autosave can repaint the table before the native change event fires.
const pendingSelling = ref<{ sku: string; text: string }>();
function finishSelling(sku: string, input: HTMLInputElement) {
  if (pendingSelling.value?.sku !== sku) return;
  pendingSelling.value = undefined;
  emit('selling', sku, input);
}
const pendingStock = ref<{ sku: string; text: string }>();
watch(() => props.group.listing_id, () => {
  sort.value = undefined;
  editingAxis.value = undefined;
  optionalOpen.value = false;
  pendingStock.value = undefined;
  pendingSelling.value = undefined;
  stockDialog.value?.close();
});
watch(() => props.disabled, disabled => {
  if (disabled) pendingStock.value = undefined;
});
function editStock(sku: string, input: HTMLInputElement) {
  if (!input.value || !input.validity.valid) {
    pendingStock.value = { sku, text: input.value };
    return;
  }
  // 在旧保存响应到达前同步有效库存，复用父组件的草稿合并与延迟保存。
  pendingStock.value = undefined;
  emit('stock', sku, input);
}
function finishStock(sku: string, input: HTMLInputElement) {
  if (pendingStock.value?.sku !== sku) return;
  pendingStock.value = undefined;
  emit('stock', sku, input);
}
function openStockDialog() {
  if (!stockCount.value || !stockInput.value) return;
  stockInput.value.value = '';
  stockDialog.value?.showModal();
}
function applyStock() {
  const input = stockInput.value;
  if (!input || !stockCount.value || !input.reportValidity()) return;
  emit('groupStock', input.valueAsNumber);
  stockDialog.value?.close();
}
const visibleMembers = computed(() => {
  const matches = props.matching;
  const rows = matches ? members.value.filter(m => m.in_batch && matches.has(m.platform_sku)) : members.value;
  if (!sort.value) return rows;
  const { key, direction } = sort.value;
  return sortVariantRows(rows, direction, member => {
    if (key === null) return Number(member.price?.selling);
    // 属性按键即写入草稿，失焦前仍按编辑前的值定位，避免输入中整行跳动。
    const editing = editingAxis.value;
    if (editing?.key === key && editing.sku === member.platform_sku) return editing.text;
    return attributeText(member.values[key], props.labels);
  });
});
const optionalOpen = ref(false);
const optionalColumns = computed(() => props.comparison.filter(field => field.different));
const optionalErrors = computed(() => optionalColumns.value.filter(field =>
  visibleMembers.value.some(m => field.cells.has(m.platform_sku) && fieldError(m.platform_sku, field.path))).length);
const shown = computed(() => optionalOpen.value ? optionalColumns.value : []);
const optionalPaths = computed(() => new Set(props.comparison.map(f => f.path)));
// 已有独立列的选填字段不再重复列入其他差异。
const differences = computed(() => {
  const rows = props.group.members.flatMap((member) => {
    const row = member.in_batch && rowsBySku.value.get(member.platform_sku);
    return row ? [row] : [];
  });
  if (rows.length < 2) return [];
  const skip = new Set([
    'productName',
    'keyFeatures',
    'mainImageUrl',
    'productSecondaryImageURL',
    'shortDescription',
    'longDescription',
    'variantAttributeNames',
    'variantGroupId',
    'isPrimaryVariant',
    'swatchImages',
    'sku',
    'productIdentifiers',
    'inventory',
    'SkuUpdate',
    'ProductIdUpdate',
    'price',
    'ShippingWeight',
  ]);
  const result: { path: string; label: string; values: Map<string, string> }[] = [];
  function compare(path: string, label: string, value: (row: ListingRow) => unknown) {
    const values = new Map(rows.map((row) => [row.platform_sku, attributeText(value(row), props.labels)]));
    if (new Set(values.values()).size > 1) result.push({ path, label, values });
  }
  for (const section of ['visible', 'orderable', 'extra'] as const) {
    const keys = new Set(rows.flatMap((row) => Object.keys(row[section] || {})));
    for (const key of keys) {
      if (skip.has(key) || optionalPaths.value.has(section + '.' + key) || (section === 'visible' && columns.value.includes(key))) continue;
      compare(section + '.' + key, attributeLabel(key, props.labels), (row) => row[section]?.[key]);
    }
  }
  compare('fulfillment_center_id', '发货仓', (row) => row.fulfillment_center_id);
  compare('ca_lag_days', '备货天数', (row) => row.ca_lag_days);
  return result;
});
function fieldSchema(sku: string, key: string) {
  const row = rowsBySku.value.get(sku);
  return row ? props.specs[row.product_type]?.sections.visible?.properties?.[key] : undefined;
}
function axisLabel(key: string) {
  return attributeLabel(key, props.labels, fieldSchema(props.activeSku, key)?.title);
}
const axesReviewed = computed(() => targets.value.some(sku =>
  rowsBySku.value.get(sku)?.variant_reviewed_fields?.includes('variantAttributeNames')));
const manual = computed(
  () =>
    props.group.manual ||
    props.rows.some((r) => props.group.skus.includes(r.platform_sku) && r.variant_manual),
);
function canEdit(sku: string) {
  return !props.disabled && props.editableSkus.includes(sku);
}
const primary = computed(
  () =>
    props.rows.find(
      (r) => props.group.skus.includes(r.platform_sku) && r.visible.isPrimaryVariant === 'Yes',
    )?.platform_sku || props.group.primary_sku,
);
function toggle(key: string) {
  if (props.disabled || !targets.value.length) return;
  const selected = axes.value;
  emit(
    'axes',
    selected.includes(key) ? selected.filter((v) => v !== key) : [...selected, key],
  );
}
function display(value: unknown) {
  if (value === undefined || value === null || value === '') return '待补齐';
  return typeof value === 'object' ? JSON.stringify(value) : String(value);
}

// 只代理单元格空白区；原生输入、外链、移除和撤销等操作仍由控件自己处理。
function activateCell(event: MouseEvent, sku: string) {
  const target = event.target;
  if (!(target instanceof Element) || target.closest('button, input, select, textarea, a, label, summary, [contenteditable=true]')) return;
  const cell = target.closest('td');
  if (!cell || cell.parentElement !== event.currentTarget || window.getSelection()?.toString()) return;
  if (cell.classList.contains('sheet-sku')) {
    cell.querySelector<HTMLButtonElement>('button.sheet-link:enabled')?.click();
    return;
  }
  if (cell.dataset.variantKey) {
    emit('attribute', sku, 'visible.' + cell.dataset.variantKey, true);
    return;
  }
  const actions = cell.querySelectorAll<HTMLElement>('button.sheet-link:enabled, input.variant-select:enabled');
  if (actions.length) {
    // 同一格的多个差异项按点击高度就近定位。
    const action = Array.from(actions).find(button => event.clientY <= button.getBoundingClientRect().bottom + 2)
      || actions[actions.length - 1];
    action.click();
    return;
  }
  const input = cell.querySelector<HTMLInputElement>('input.stock:enabled, .amount input:enabled');
  input?.focus({ preventScroll: true });
  input?.select();
}

function editCalculation(event: MouseEvent) {
  const row = (event.currentTarget as HTMLElement).closest('tr');
  const input = row?.querySelector<HTMLInputElement>('.source-cost input:enabled')
    ?? row?.querySelector<HTMLInputElement>('.listing-price input:enabled');
  input?.focus();
  input?.select();
}
</script>
<template>
  <section class="variant-group" data-listing-path="visible.variantGroupId">
    <template v-if="!pricesOnly">
      <div class="sheet-controls">
        <div data-listing-path="visible.variantAttributeNames" class="axis-control">
          <strong>管理多属性组合</strong>
          <span v-if="axesLoading" role="status">正在加载规格属性…</span>
          <details v-else-if="group.allowed_axes.length" :key="group.listing_id" class="axis-menu">
            <summary>
              {{ axes.map(axisLabel).join(' / ') || '选择规格属性' }}
            </summary>
            <div class="axis-options">
              <label v-for="key in group.allowed_axes" :key="key" :title="key"
                ><input
                  type="checkbox"
                  :checked="axes.includes(key)"
                  :disabled="disabled || !targets.length"
                  @change="toggle(key)"
                /><span>{{ axisLabel(key) }}</span></label
              >
            </div>
          </details>
          <button
            v-if="canRestoreAxes && group.can_auto_match && axesReviewed && !group.locked"
            class="refresh-fields" type="button" :disabled="disabled || axesLoading || targets.length !== group.skus.length"
            title="按亚马逊实际选项重新匹配整组，保留手填规格值和主变体"
            @click="emit('restoreAxes')"
          >恢复自动匹配</button>
          <button
            type="button"
            v-if="!axesLoading && (!selectable || !group.allowed_axes.length)"
            class="refresh-fields"
            :disabled="disabled"
            @click="emit('refresh')"
          >
            刷新类目属性
          </button>
        </div>
        <label class="primary-picker" data-listing-path="visible.isPrimaryVariant"
          >主变体<select
            :value="primary"
            :disabled="disabled || group.locked"
            @change="emit('primary', ($event.target as HTMLSelectElement).value)"
          >
            <option
              v-for="member in members"
              :key="member.platform_sku"
              :value="member.platform_sku"
            >
              {{ listingIdentityLabel(member.platform_sku, asins)
              }}<template v-if="asins[member.platform_sku]"> · {{ member.platform_sku }}</template>
            </option>
          </select></label
        >
      </div>
      <p v-if="!axesLoading && !group.allowed_axes.length" class="field-notice">
        {{
          group.spec_ready === false
            ? '类目规格尚未加载或已过期，请刷新后选择。'
            : '该类目没有可选的变体属性，请刷新字段或核对商品类型。'
        }}
      </p>
      <div class="group-help">
        <span v-if="!targets.length">本组没有可编辑的 SKU，请先查看平台处理结果。</span>
        <span v-else-if="group.locked">属性调整仅应用于本批 {{ targets.length }} 个可编辑 SKU，已提交记录和主变体保持不变。</span>
        <span v-else>{{ axesReviewed ? '手动选择规格' : manual ? '自动分组 · 保留手填值' : '自动分组' }}</span>
        <details>
          <summary>分组规则与属性依据</summary>
          <p>
            组编号：{{ group.group_id }}。按整组属性组合查重，单列可以重复。亚马逊商品自动勾选类目支持的实际变体属性，其余选项用 * 合并。例如只支持颜色和总数时，颜色填 Grey * 22.4"W，总数填 8。
          </p>
          <p>可单独勾选子变体校验和提交。未勾选的留在草稿，删除仅影响当前批次。</p>
          <p v-for="(rule, index) in group.rule_mappings" :key="index">
            {{ rule.source }} → {{ axisLabel(rule.target) }}：{{ rule.reason }}
            <span v-if="rule.source_values[activeSku]">
              · 当前规格原值：{{ rule.source_values[activeSku] }}</span
            >
          </p>
        </details>
      </div>
      <p v-for="warning in group.warnings || []" :key="warning" class="muted">{{ warning }}</p>
      <div class="group-errors" v-if="groupedErrors.length">
        <div v-for="issue in groupedErrors" :key="issue.message">
          <p>{{ issue.message }}</p>
          <details v-if="issue.skus.length">
            <summary>查看涉及的 {{ issue.skus.length }} 个 SKU</summary>
            <p>{{ issue.skus.map(sku => asins[sku] ? asins[sku] + ' · ' + sku : sku).join('，') }}</p>
          </details>
        </div>
      </div>
    </template>
    <VariantSheet
      :key="group.listing_id"
      :count="visibleMembers.length"
      :single="pricesOnly && members.length === 1"
      :differences="!!differences.length"
      :optional-count="optionalColumns.length"
      :optional-open="optionalOpen"
      :optional-errors="optionalErrors"
      @toggle-optional="optionalOpen = !optionalOpen"
      :expandable="selectable"
    >
      <template #actions v-if="$slots.scope"><slot name="scope" /></template>
      <thead>
        <tr>
          <th class="sheet-number">序号<slot name="select-group" /></th>
          <th class="sheet-sku">平台 SKU / ASIN<slot name="remove-group" /></th>
          <th
            v-for="(key, i) in columns"
            :key="key"
            :title="key"
            :aria-sort="direction(key)"
            :data-section="i === 0 ? 'variants' : undefined"
          >
            <button type="button" class="sheet-sort"
              :title="sortHints[direction(key)].action" @click="toggleSort(key)">
              {{ axisLabel(key) }} <span aria-hidden="true">{{ sortHints[direction(key)].icon }}</span>
            </button>
          </th>
          <th class="sheet-images" :data-section="!columns.length ? 'variants' : undefined">
            图片
          </th>
          <th data-section="prices">
            {{ prices?.[activeSku]?.sourceHeading || '亚马逊价格' }}
            <slot name="keepa" />
          </th>
          <th :aria-sort="direction(null)">
            <button type="button" class="sheet-sort"
              :title="sortHints[direction(null)].action" @click="toggleSort(null)">
              当前上架价 <span aria-hidden="true">{{ sortHints[direction(null)].icon }}</span>
            </button>
          </th>
          <th>目标库存
            <button v-if="group.skus.length > 1" type="button" class="stock-batch"
              aria-haspopup="dialog" :disabled="!stockCount" @click="openStockDialog">批量修改</button>
          </th>
          <th data-section="cost">固定加价 / 运费</th>
          <th>倍率计算价</th>
          <th v-if="differences.length" data-section="diff">其他差异属性</th>
          <th data-section="copy" class="sheet-title">标题</th>
          <th>商品卖点（Key Features）</th>
          <th>详细描述</th>
          <th v-if="!optionalPaths.has('orderable.ShippingWeight')">运输重量（Shipping Weight）</th>
          <th>商品类型</th>
          <th v-if="!optionalPaths.has('visible.swatchImages')">色样属性（Swatch Variant Attribute）</th>
          <th v-for="(field, i) in shown" :key="field.path" class="optional-column"
            :class="{ 'optional-start': i === 0 }" :data-section="i === 0 ? 'optional' : undefined" :title="field.path">
            {{ field.label }} <small>选填</small>
            <small v-if="field.flagged" class="check-label">待核对</small>
          </th>
          <th data-section="codes">商品编码类型</th>
          <th>商品编码</th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="(member, index) in visibleMembers"
          :key="member.platform_sku"
          :class="{ active: member.platform_sku === activeSku }"
          @click="activateCell($event, member.platform_sku)"
        >
          <td class="sheet-number">
            {{ index + 1 }}
            <slot v-if="member.navigable && member.row" name="selection" :row="member.row" />
          </td>
          <td class="sheet-sku">
            <button
              class="sheet-link"
              v-if="member.navigable"
              type="button"
              :aria-label="'填写变体 ' + listingIdentityLabel(member.platform_sku, asins)"
              :aria-current="member.platform_sku === activeSku ? 'true' : undefined"
              @click="emit('select', member.platform_sku)"
            >
              {{ listingIdentityLabel(member.platform_sku, asins) }}
              <small v-if="asins[member.platform_sku]">{{ member.platform_sku }}</small>
            </button>
            <span v-else
              >{{ listingIdentityLabel(member.platform_sku, asins)
              }}{{ member.in_batch ? '' : '（历史成员）' }}
              <small v-if="asins[member.platform_sku]">{{ member.platform_sku }}</small>
            </span>
            <div v-if="member.navigable && member.row" class="sku-status">
              <slot name="status" :row="member.row" />
            </div>
            <small class="primary-mark" v-if="!pricesOnly && member.platform_sku === primary"
              >主变体</small
            >
            <small v-if="member.in_batch && !editableSkus.includes(member.platform_sku)"
              >已提交，仅查看</small
            >
            <div v-if="$slots.source && member.navigable && member.row" class="sku-links">
              <slot name="source" :row="member.row" />
            </div>
          </td>
          <td
            v-for="key in columns"
            :key="key"
            class="variant-edit-cell"
            @focusin="sort?.key === key && (editingAxis = { sku: member.platform_sku, key, text: attributeText(member.values[key], labels) })"
            @focusout="editingAxis = undefined"
            :data-variant-key="member.navigable && fieldSchema(member.platform_sku, key) ? key : undefined"
            :class="{ 'missing-cell': feedback.errors.get(member.platform_sku)?.has(key) }"
            :title="feedback.errors.get(member.platform_sku)?.get(key)"
            :data-listing-path="member.platform_sku === activeSku ? 'visible.' + key : undefined"
          >
            <ListingSchemaField
              v-if="member.in_batch && fieldSchema(member.platform_sku, key)"
              :key="member.platform_sku + '.' + key"
              :name="key"
              :schema="fieldSchema(member.platform_sku, key)!"
              :labels="labels"
              :model-value="member.values[key]"
              :path="'variants.' + member.platform_sku + '.visible.' + key"
              :required="axes.includes(key)"
              :disabled="!canEdit(member.platform_sku)"
              @update:model-value="emit('value', member.platform_sku, key, $event)"
            />
            <span v-else>{{ display(member.values[key]) }}</span>
            <small v-if="feedback.errors.get(member.platform_sku)?.has(key)" class="cell-error">
              {{ feedback.errors.get(member.platform_sku)?.get(key) }}
            </small>
            <small
              v-if="member.in_batch && member.editable && !fieldSchema(member.platform_sku, key)"
              >请刷新类目属性后编辑</small
            >
          </td>
          <td class="sheet-images" :class="{ 'missing-cell': member.row && (!member.hasMain || fieldError(member.platform_sku, 'visible.mainImageUrl') || fieldError(member.platform_sku, 'visible.productSecondaryImageURL')) }">
            <div class="variant-image-grid">
              <button
                v-for="(url, i) in member.images.slice(0, 9)"
                :key="i"
                type="button"
                class="variant-image-button"
                :aria-label="
                  member.platform_sku + (member.navigable ? ' 打开图片 ' : ' 放大图片 ') + (i + 1)
                "
                @click="
                  member.navigable ? emit('edit', member.platform_sku, 'images') : emit('zoom', url)
                "
              >
                <ProductImage
                  :src="url"
                  thumbnail
                  image-class="variant-thumb"
                  :alt="i === 0 && member.hasMain ? '主图' : '附图'"
                />
              </button>
            </div>
            <component
              :is="member.navigable ? 'button' : 'span'"
              class="sheet-link image-count"
              type="button"
              @click="member.navigable && emit('edit', member.platform_sku, 'images')"
            >
              {{
                member.in_batch
                  ? member.hasMain
                    ? member.images.length + ' 张 · ' + (member.editable ? '编辑图片' : '查看图片')
                    : '缺少主图'
                  : '—'
              }}
            </component>
          </td>
          <td class="price-cell source-cost" :class="{ 'missing-cell': member.price?.fulfillment?.kind === 'NONE' && !member.price.amount }">
            <label v-if="member.editable && member.price?.amazon" class="amount">
              {{ member.price.sourceCurrency }}
              <input
                inputmode="decimal"
                :aria-label="member.platform_sku + ' 亚马逊价格'"
                placeholder="未采集"
                :value="member.price.amount"
                @input="
                  emit(
                    'cost',
                    member.platform_sku,
                    'original_price',
                    ($event.target as HTMLInputElement).value,
                  )
                "
              />
            </label>
            <strong v-else>{{ member.price?.sourcePrice || '未采集' }}</strong>
            <small>{{ prices?.[member.platform_sku]?.sourceLabel || '暂无来源价格' }}</small>
            <small v-if="member.editable && member.price?.amazon && !member.price.shippingKnown && !member.price.shippingIncluded"
              class="shipping-unknown">运费未知，请填含运费总价或另填运费</small>
            <small v-if="member.price?.fulfillment?.legacy" class="muted">{{ member.price.fulfillment.reason }}</small>
            <template v-else-if="member.price?.fulfillment">
              <small>FBA {{ member.price.fulfillment.fba }} · FBM {{ member.price.fulfillment.fbm }}</small>
              <small :title="member.price.fulfillment.reason">
                采用 {{ member.price.fulfillment.kind === 'NONE' ? '无有效报价' : member.price.fulfillment.kind }}
                {{ member.price.fulfillment.selected }}
              </small>
            </template>
          </td>
          <td class="price-cell listing-price" :class="{ 'missing-cell': member.row && (!(Number(member.price?.selling) > 0) || fieldError(member.platform_sku, 'orderable.price')) }" :data-listing-path="member.platform_sku === activeSku ? 'orderable.price' : undefined">
            <label v-if="member.editable && member.price" class="amount">
              {{ member.price.currency }}
              <input
                type="number"
                min="0.01"
                step="0.01"
                max="10000000"
                :aria-label="member.platform_sku + ' 当前上架价'"
                :value="pendingSelling?.sku === member.platform_sku ? pendingSelling.text : member.price.selling"
                :disabled="member.price.invalidCost"
                @input="pendingSelling = { sku: member.platform_sku, text: ($event.target as HTMLInputElement).value }"
                @change="finishSelling(member.platform_sku, $event.target as HTMLInputElement)"
                @blur="finishSelling(member.platform_sku, $event.target as HTMLInputElement)"
              />
            </label>
            <strong v-else>{{ member.price?.listingPrice || '—' }}</strong>
            <small v-if="member.price?.amazon && member.row?.orderable.msrp != null">建议零售价 {{ member.row.orderable.msrp }}</small>
          </td>
          <td :class="{ 'missing-cell': member.row && (fieldError(member.platform_sku, 'target_stock') || member.stock == null || member.stock === '' || (member.price?.amazon && Number(member.stock) === 0)) }" :data-listing-path="member.platform_sku === activeSku ? 'target_stock' : undefined">
            <input
              v-if="member.editable"
              type="number"
              class="stock"
              min="0"
              max="999999999"
              step="1"
              :aria-label="member.platform_sku + ' 目标库存'"
              :value="pendingStock?.sku === member.platform_sku ? pendingStock.text : (member.stock ?? '')"
              placeholder="待填写"
              @input="editStock(member.platform_sku, $event.target as HTMLInputElement)"
              @blur="finishStock(member.platform_sku, $event.target as HTMLInputElement)"
              @keydown.enter.prevent="($event.target as HTMLInputElement).blur()"
            />
            <span v-else>{{ member.stock ?? '—' }}</span>
            <small v-if="member.price?.amazon" :title="member.price.availability">亚马逊：{{ member.price.stockLabel }}</small>
          </td>
          <td class="price-cell">
            <template v-if="member.price?.shippingIncluded">
              <strong>已含运费</strong>
              <button v-if="member.editable" type="button" class="sheet-link"
                @click="emit('cost', member.platform_sku, 'original_price', '')">手填商品价和运费</button>
            </template>
            <label v-else-if="member.editable && member.price?.amazon" class="amount">
              {{ member.price.sourceCurrency }}
              <input
                inputmode="decimal"
                :aria-label="member.platform_sku + ' ' + member.price.feeLabel"
                placeholder="须人工核实"
                :value="member.price.shipping"
                @input="
                  emit(
                    'cost',
                    member.platform_sku,
                    'shipping_fee',
                    ($event.target as HTMLInputElement).value,
                  )
                "
              />
            </label>
            <strong v-else :class="{ 'shipping-unknown': !member.price?.shippingKnown }">{{
              member.price?.shippingPrice || '须人工核实'
            }}</strong>
            <small v-if="member.price?.amazon && !member.price.shippingIncluded">{{ member.price.feeLabel }}</small>
          </td>
          <td class="price-cell">
            <template v-if="member.price?.invalidCost">
              <span class="shipping-unknown">请补齐有效价格和运费</span>
              <button type="button" @click="emit('resetCost', member.platform_sku)">撤销</button>
            </template>
            <button v-else-if="member.editable && member.price" type="button" class="sheet-link"
              :title="member.price.amazon ? '修改来源价格重新计算' : '修改上架价'" @click="editCalculation">
              <strong>{{ member.price.calculatedPrice || '—' }}</strong>
            </button>
            <strong v-else>{{ member.price?.calculatedPrice || '—' }}</strong>
            <small>倍率 ×{{ prices?.[member.platform_sku]?.multiplier || '—' }}</small>
          </td>
          <td v-if="differences.length" class="sheet-diff">
            <template v-if="member.row">
              <component
                v-for="field in differences"
                :key="field.path"
                :is="member.navigable ? 'button' : 'span'"
                type="button"
                class="sheet-link"
                :class="{ 'missing-label': missingField(member.platform_sku, field.path, !field.values.get(member.platform_sku)) }"
                @click="member.navigable && emit('inspect', member.platform_sku, field.path)"
              >
                <b>{{ field.label }}：</b>{{ field.values.get(member.platform_sku) || (missingField(member.platform_sku, field.path, true) ? '未填写' : '—') }}
              </component>
            </template>
            <span v-else>—</span>
          </td>
          <td
            v-for="field in member.copy"
            :key="field.key"
            :class="{ 'sheet-title': field.key === 'productName', 'missing-cell': member.row && missingField(member.platform_sku, 'visible.' + field.key, field.missing) }"
          >
            <component
              :is="member.navigable ? 'button' : 'span'"
              type="button"
              class="sheet-link"
              :title="field.hint"
              :data-field="field.key"
              @click="member.navigable && emit('edit', member.platform_sku, field.key)"
            >
              {{ member.in_batch && (!field.missing || missingField(member.platform_sku, 'visible.' + field.key, true)) ? field.text : '—' }}
            </component>
            <span v-if="field.key === 'productName' && field.count" class="sheet-count"
              >{{ field.count }} 个字符</span
            >
          </td>
          <td v-if="!optionalPaths.has('orderable.ShippingWeight')" class="sheet-weight"
            :class="{ 'missing-cell': member.row && missingField(member.platform_sku, 'orderable.ShippingWeight', member.weight === '—') }">
            <button v-if="member.navigable && member.type && specs[member.type]?.sections.orderable?.properties?.ShippingWeight"
              type="button" class="sheet-link" aria-haspopup="dialog"
              @click="emit('attribute', member.platform_sku, 'orderable.ShippingWeight')">
              {{ member.weight === '—' && missingField(member.platform_sku, 'orderable.ShippingWeight', true) ? '未填写' : member.weight }}
            </button>
            <span v-else>{{ member.weight }}</span>
          </td>
          <td class="sheet-type" :class="{ 'missing-cell': member.row && (!member.type || fieldError(member.platform_sku, 'product_type')) }">
            <button v-if="member.navigable" type="button" class="sheet-link"
              @click="emit('inspect', member.platform_sku, 'product_type')">{{ member.type || '待填写' }}</button>
            <span v-else>{{ member.type || '—' }}</span>
          </td>
          <td v-if="!optionalPaths.has('visible.swatchImages')" class="sheet-swatch"
            :class="{ 'missing-cell': fieldError(member.platform_sku, 'visible.swatchImages') }">
            <button v-if="member.navigable && fieldSchema(member.platform_sku, 'swatchImages')"
              type="button" class="sheet-link" aria-haspopup="dialog"
              @click="emit('attribute', member.platform_sku, 'visible.swatchImages')">{{ member.swatch || '—' }}</button>
            <span v-else>{{ member.swatch || '—' }}</span>
          </td>
          <td v-for="(field, i) in shown" :key="field.path" class="optional-column" :data-attribute="field.path"
            :class="{ 'optional-start': i === 0, 'missing-cell': field.cells.has(member.platform_sku) && fieldError(member.platform_sku, field.path),
              'sheet-swatch': field.path === 'visible.swatchImages',
              'sheet-weight': field.path === 'orderable.ShippingWeight' }">
            <button v-if="field.cells.has(member.platform_sku)" type="button" class="sheet-link attribute-value"
              aria-haspopup="dialog" :aria-label="member.platform_sku + ' ' + field.label"
              :title="fieldError(member.platform_sku, field.path) || field.cells.get(member.platform_sku)?.text"
              @click="emit('attribute', member.platform_sku, field.path)">
              <span v-if="field.path === 'visible.swatchImages'">{{ member.swatch }}</span>
              <span v-else-if="field.path === 'orderable.ShippingWeight'">{{ member.weight }}</span>
              <span v-else>{{ field.cells.get(member.platform_sku)?.text }}</span>
              <small v-if="fieldError(member.platform_sku, field.path)">{{ fieldError(member.platform_sku, field.path) }}</small>
              <small v-for="warning in field.cells.get(member.platform_sku)?.warnings.filter(w => w !== fieldError(member.platform_sku, field.path))" :key="warning"
                :title="warning" class="check-label">{{ warning }}</small>
            </button>
            <span v-else class="muted">—</span>
          </td>
          <td class="sheet-code-type" :class="{ 'missing-cell': fieldError(member.platform_sku, 'identification.type') }">
            <button v-if="member.navigable" type="button" class="sheet-link"
              @click="emit('inspect', member.platform_sku, 'identification.type')">{{ member.codeType || '待填写' }}</button>
            <span v-else>{{ member.codeType || '—' }}</span>
          </td>
          <td class="sheet-code" :class="{ 'missing-cell': member.row && (!member.code || fieldError(member.platform_sku, 'identification.value') || fieldError(member.platform_sku, 'identification')) }">
            <component
              :is="member.navigable ? 'button' : 'span'"
              type="button"
              class="sheet-link"
              @click="member.navigable && emit('inspect', member.platform_sku, 'identification.value')"
            >
              {{ member.code || (member.in_batch ? '待填写' : '—') }}
            </component>
          </td>
        </tr>
      </tbody>
    </VariantSheet>
    <dialog ref="stockDialog" class="listing-confirm-dialog stock-dialog" aria-label="批量修改目标库存">
      <form @submit.prevent="applyStock">
        <h3>批量修改目标库存</h3>
        <p>将覆盖当前商品全部 <strong>{{ stockCount }}</strong> 个可编辑 SKU 的草稿库存，包含筛选隐藏的行。</p>
        <label>每个 SKU 的目标库存
          <input ref="stockInput" type="number" min="0" max="999999999" step="1" required autofocus />
        </label>
        <div class="actions">
          <button type="button" class="btn" @click="stockDialog?.close()">取消</button>
          <button type="submit" class="btn primary" :disabled="!stockCount">应用到 {{ stockCount }} 个 SKU</button>
        </div>
      </form>
    </dialog>
    <p class="sheet-note">
      <template v-if="selectable"
        >点击单元格空白处即可编辑或查看该行资料。点击 SKU 切换商品。</template
      >
      <template v-if="prices?.[activeSku]?.amazon"
        >修改亚马逊价格后，按（商品价 ＋ 固定加价或运费）× 倍率取整加 0.99，建议零售价按上架价 × 2 取整后加 0.99。Keepa 含运费价不重复加运费。</template
      >
      上架价和目标库存随草稿保存。
    </p>
  </section>
</template>
<style scoped>
.variant-group {
  margin: 20px 0 26px;
  min-width: 0;
  color: #313539;
  font-size: 14px;
}
.sheet-controls,
.axis-control,
.primary-picker,
.axis-options label,
.group-help {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.sheet-controls {
  gap: 12px 22px;
}
.axis-menu summary,
.refresh-fields,
.variant-group .primary-picker select {
  background: white;
  padding: 7px 12px;
  border: 1px solid #d6d8db;
  border-radius: 4px;
  cursor: pointer;
  font-size: 13px;
  color: inherit;
  line-height: 1.4;
}
.axis-control, .axis-menu {
  min-width: 0;
  max-width: 100%;
}
.axis-menu summary {
  min-width: 138px;
}
.axis-menu[open] { width: min(1020px, 76vw); }
.axis-options {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(295px, 100%), 1fr));
  width: 100%;
  padding: 6px;
  box-sizing: border-box;
  border: 1px solid #ddd;
  max-height: min(330px, 50vh);
  overflow: auto;
}
.axis-options label {
  flex-wrap: nowrap;
  font-size: 13px;
  line-height: 1.5;
  overflow-wrap: anywhere;
  padding: 6px;
  border-radius: 4px;
  cursor: pointer;
}
.axis-options input { flex: none; }
.axis-options label:hover { background: #f1f5f9; }
.axis-options label:has(input:checked) { color: #1d4ed8; background: #eff6ff; }
.primary-picker select {
  width: auto;
  max-width: 100%;
}
.group-help {
  margin-top: 12px;
  font-size: 13px;
  color: #6e737c;
  justify-content: space-between;
}
.group-help details[open] {
  width: 100%;
}
.group-help summary {
  cursor: pointer;
  color: #ae4c06;
}
.group-help b,
.primary-mark,
.group-errors {
  color: #bd3f23;
}
.group-errors {
  padding: 5px 12px;
  margin-top: 10px;
  background: #fff3ee;
}
.group-errors summary {
  cursor: pointer;
  margin-bottom: 6px;
}
.group-errors details p {
  max-height: 10em;
  overflow: auto;
  overflow-wrap: anywhere;
  line-height: 1.6;
}
.sheet-note,
.field-notice {
  margin: 8px 0;
  color: #666e7b;
  line-height: 1.6;
  font-size: 12px;
}
td small {
  display: block;
  margin-top: 4px;
}
.sheet-sku small {
  font-size: 12px;
}
.sheet-sku button small {
  color: #51565d;
}
.sku-status, .sku-links {
  display: flex;
  align-items: center;
  gap: 2px 5px;
  flex-wrap: wrap;
}
.sku-links { margin-top: 4px; }
.sku-links :deep(.listing-sku-detail-link), .sku-links :deep(.card-source > a) {
  padding: 1px 0;
  margin: 0;
  white-space: nowrap;
  line-height: 1.4;
}
td .image-count {
  color: #a64908;
  font-size: 12px;
  margin: 4px auto 0;
}
.variant-image-button {
  cursor: pointer;
}
.sheet-grid .sheet-diff {
  min-width: 215px;
}
.sheet-grid td:is([data-variant-key], :has(button.sheet-link:enabled, input.stock:enabled, .amount input:enabled, .listing-sku-detail-link:enabled, .variant-select:enabled)) {
  cursor: pointer;
}
.sheet-grid td:hover:not(:focus-within):is([data-variant-key], :has(button.sheet-link:enabled, input.stock:enabled, .amount input:enabled)) {
  outline: 1px solid #d37b32;
  outline-offset: -1px;
}
.sheet-diff button { width: 100%; }
.sheet-diff .sheet-link + .sheet-link {
  margin-top: 5px;
}
.sheet-diff b {
  color: #61584d;
  font-weight: 500;
}
.sheet-grid .variant-edit-cell {
  min-width: 156px;
}
.sheet-sort {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 4px 0;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
}
.sheet-sort span { font-size: 16px; line-height: 1; }
.sheet-sort:hover, th[aria-sort]:not([aria-sort="none"]) .sheet-sort { color: #a64908; }
.variant-edit-cell :deep(.listing-field) {
  display: block;
  margin: 0;
  padding: 0;
  border: 0;
}
.variant-edit-cell :deep(.listing-field-label) {
  display: none;
}
.variant-edit-cell :deep(.listing-field-control) {
  gap: 5px;
}
.sheet-grid .price-cell {
  min-width: 130px;
}
.price-cell small,
.amount {
  font-size: 12px;
  color: #606974;
}
.amount {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.sheet-grid .amount input,
.sheet-grid input.stock {
  width: 94px;
}
.stock-batch {
  margin-left: 6px;
  border: 0;
  padding: 2px;
  background: none;
  color: #b24a06;
  font: inherit;
  cursor: pointer;
}
.stock-batch:hover { text-decoration: underline; }
.stock-batch:disabled { color: #858b93; cursor: default; }
.stock-dialog { width: min(410px, 92vw); }
.stock-dialog label { display: grid; gap: 6px; }
.stock-dialog input { width: 100%; padding: 8px; }
.sheet-grid td :deep(input:not([type='checkbox'])),
.sheet-grid td :deep(select),
.sheet-grid td :deep(textarea) {
  font: inherit;
  padding: 6px;
  color: #30343b;
  border: 1px solid #e0e2e4;
  border-radius: 3px;
  box-sizing: border-box;
  min-width: 0;
}
.sheet-grid td :deep(input:focus) {
  border-color: #ed8629;
  box-shadow: none;
}
.sheet-grid .optional-column { min-width: 155px; max-width: 210px; }
.optional-column small { display: inline; color: #687b8c; }
.sheet-grid .optional-start { border-left: 3px solid #34495e; }
.sheet-grid .attribute-value { width: 100%; min-height: 48px; color: #24567e; }
.attribute-value span, .attribute-value small { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 3; overflow: hidden; }
.sheet-grid .check-label { color: #a55206; font-weight: 600; }
.sheet-grid .cell-error { font-size: 12px; line-height: 1.4; }
.sheet-grid td.missing-cell { background: #ffe6e6; box-shadow: inset 0 0 0 2px #cc333c; }
.sheet-grid .missing-label, .sheet-grid .missing-cell, .sheet-grid .missing-cell .sheet-link {
  color: #bb252e; font-weight: 600;
}
.sheet-grid td.missing-cell :deep(input:not([type=checkbox])),
.sheet-grid td.missing-cell :deep(textarea),
.sheet-grid td.missing-cell :deep(select) { border-color: #e48080; background: #fff8f8; }
.shipping-unknown {
  color: #995518;
}
</style>
