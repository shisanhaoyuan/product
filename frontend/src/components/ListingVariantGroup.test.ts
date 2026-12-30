import { createSSRApp } from 'vue';
import { renderToString } from '@vue/server-renderer';
import { describe, expect, it } from 'vitest';
import ListingVariantGroup from './ListingVariantGroup.vue';
import ListingSchemaField from './ListingSchemaField.vue';
import { reviewVariantValue } from '../utils/listingVariants';
import { amazonSellingPrice, listingVariantPrices, priceOnlyGroup } from '../utils/listingVariantPrices';
import type { ListingDocument } from '../api/publishing';
import type { ListingRow, ListingVariantGroup as Group } from '../api/publishing';

const group: Group = {
  listing_id: 'parent',
  group_id: 'JW-test',
  axes: ['color'],
  allowed_axes: ['color', 'finish'],
  primary_sku: 'red',
  skus: ['red', 'blue'],
  locked: false,
  errors: [],
  members: [
    {
      platform_sku: 'red',
      source_sku: 'Red source',
      values: { color: 'Red' },
      primary: true,
      in_batch: true,
    },
    {
      platform_sku: 'blue',
      source_sku: 'Blue source',
      values: { color: 'Blue' },
      primary: false,
      in_batch: true,
    },
  ],
};
const rows = [
  {
    platform_sku: 'red',
    visible: { color: 'Red', finish: 'Matte', size: 'Small', variantAttributeNames: ['color'] },
  },
  {
    platform_sku: 'blue',
    visible: { color: 'Blue', finish: 'Glossy', size: 'Large', variantAttributeNames: ['color'] },
  },
].map((row): ListingRow => ({
  ...row,
  listing_id: 'parent',
  source_sku: row.platform_sku,
  product_type: 'Chairs',
  fulfillment_center_id: 'node',
  identification: { mode: 'identifier', type: 'EAN', value: '', submission_id: '' },
  orderable: {},
  extra: {},
}));
const props = {
  group,
  rows,
  activeSku: 'red',
  asins: { red: 'B000000001', blue: 'B000000002' },
  labels: { color: '颜色', finish: '饰面', size: '尺寸' },
  specs: {
    Chairs: {
      digest: 'test',
      labels: {},
      sections: {
        visible: {
          properties: {
            color: { type: 'string' },
            finish: { type: 'string' },
            size: { type: 'string' },
          },
        },
      },
    },
  },
  disabled: false,
  editableSkus: ['red', 'blue'],
};

describe('variant review table', () => {
  it('marks only complete duplicate combinations, even with a sibling hidden by a filter', async () => {
    const data = structuredClone(rows);
    const axes = ['color', 'size'];
    const render = (matching?: Set<string>) => renderToString(createSSRApp(ListingVariantGroup, {
      ...props, rows: data, group: { ...group, axes, allowed_axes: axes }, matching,
    }));
    const marked = (html: string) => (html.match(/<td[^>]*variant-edit-cell[^>]*>/g) || [])
      .filter(cell => cell.includes('missing-cell'));
    data[1].variant_values = { color: '  RED ' };
    expect(marked(await render())).toHaveLength(0);
    data[1].visible.size = 'Small';
    const duplicate = await render();
    expect(marked(duplicate)).toHaveLength(4);
    const filtered = await render(new Set(['red']));
    expect(marked(filtered)).toHaveLength(2);
    expect(filtered).toContain('与 blue 组合重复');
    data[1].visible.size = '';
    const incomplete = await render();
    expect(marked(incomplete)).toHaveLength(1);
    expect(incomplete).not.toContain('组合重复');
    data[1].visible.size = 'Large';
    expect(marked(await render())).toHaveLength(0);
  });

  it('keeps the same group selection across siblings and hides the empty loading menu', async () => {
    const data = structuredClone(rows);
    data[1].visible.variantAttributeNames = ['finish'];
    for (const activeSku of ['red', 'blue']) {
      const html = await renderToString(createSSRApp(ListingVariantGroup, { ...props, rows: data, activeSku }));
      expect(html).toMatch(/title="color"[^>]*><input[^>]*checked/);
      expect(html).not.toMatch(/title="finish"[^>]*><input[^>]*checked/);
    }
    const loading = await renderToString(createSSRApp(ListingVariantGroup, {
      ...props, axesLoading: true, group: { ...group, allowed_axes: [], spec_ready: false },
    }));
    expect(loading).toContain('正在加载规格属性');
    expect(loading).not.toContain('axis-menu');
  });
  it('highlights incomplete required weight only, including its missing value', async () => {
    const schema = { type: 'object', required: ['unit', 'measure'],
      properties: { unit: { type: 'string' }, measure: { type: 'number' } } };
    const render = (required: boolean) => renderToString(createSSRApp(ListingSchemaField, {
      schema, labels: {}, name: 'weight', path: 'visible.weight', modelValue: { unit: 'lb' }, required,
    }));
    expect(await render(false)).not.toContain('必填未填');
    expect(await render(true)).toMatch(/listing-field-missing[^>]*data-listing-path="visible.weight.measure"/);
  });
  it('shows readable names once and keeps the official keys for editing', async () => {
    const key = 'string_instrument_neck_width';
    const data = structuredClone(rows);
    for (const row of data) row.visible.variantAttributeNames = [key];
    const html = await renderToString(createSSRApp(ListingVariantGroup, {
      ...props, rows: data,
      group: { ...group, axes: [key], allowed_axes: [key, 'interior_material', 'customFitType'] },
      specs: { Chairs: { ...props.specs.Chairs, sections: { visible: { properties: {
        [key]: { type: 'string', title: 'String Instrument Neck Width' },
      } } } } },
    }));
    const menu = html.slice(html.indexOf('<div class="axis-options"'), html.indexOf('</details>'));
    const text = menu.replace(/<[^>]+>/g, '');
    expect(text).toBe('琴颈宽度（String Instrument Neck Width）内部材质（Interior Material）Custom Fit Type');
    expect(html).toContain('data-variant-key="' + key + '"');
    expect(html).toContain('aria-label="琴颈宽度（String Instrument Neck Width）"');
    expect(html).toMatch(/<th[^>]*title="string_instrument_neck_width"[^>]*aria-sort="none"[^>]*>\s*<button[^>]*>\s*琴颈宽度（String Instrument Neck Width）/);
  });
  it('offers sorting on every selected axis and the selling price only', async () => {
    const axes = ['finish', 'size', 'color'];
    const data = structuredClone(rows);
    for (const row of data) row.visible.variantAttributeNames = axes;
    const html = await renderToString(createSSRApp(ListingVariantGroup, {
      ...props, rows: data, group: { ...group, axes, allowed_axes: [...axes, 'material'] },
    }));
    const header = html.slice(html.indexOf('<thead'), html.indexOf('</thead>'));
    const buttons = [...header.matchAll(/<button[^>]*class="sheet-sort"[^>]*>([^<]*)/g)];
    expect(buttons.map(m => m[1].trim())).toEqual(['饰面（Finish）', '尺寸（Size）', '颜色（Color）', '当前上架价']);
  });
  // 未选属性、规格缺失或整组只读都不能隐藏价格；用不同价格验证逐行关联。
  it('always shows each SKU price without selected axes, including locked and missing-price rows', async () => {
    const data = structuredClone(rows);
    data.forEach(row => { row.visible.variantAttributeNames = []; });
    data[0].orderable.price = 52;
    data[1].orderable.price = 0;
    const doc = {
      rows: data, currency: 'CAD', store: {},
      basis: { multiplier: '2', items: [{ listing_id: 'parent', source: 'Amazon_CA', variants: [
        { platform_sku: 'blue', original: null, source_price: null, price: null },
        { platform_sku: 'red', original: '25', source_price: '20', price: '50.99' },
      ] }] },
    } as unknown as ListingDocument;
    const prices = listingVariantPrices(doc);
    expect(prices.red).toMatchObject({ sourcePrice: 'CAD 25.00', calculatedPrice: 'CAD 50.99', listingPrice: 'CAD 52.00' });
    expect(prices.blue).toMatchObject({ sourcePrice: '未采集', listingPrice: 'CAD 0.00' });
    const html = await renderToString(createSSRApp(ListingVariantGroup, {
      ...props, rows: data, group: { ...group, axes: [], locked: true }, prices,
      disabled: true, editableSkus: [], specs: {},
    }));
    const table = html.slice(html.indexOf('<table'), html.indexOf('</table>'));
    for (const value of ['亚马逊价格', '倍率计算价', '当前上架价', 'CAD 25.00', 'CAD 50.99', 'CAD 52.00', '未采集', 'CAD 0.00'])
      expect(table).toContain(value);
    expect(table).not.toContain('variant-edit-cell');
    // 人工核价使用当前确认结果，未保存售价修改也立即展示。
    doc.source_price_reviews = { red: { at: '', actor_id: null, original_price: '30', multiplier: '3', price: 90.99 } };
    data[0].orderable.price = 95;
    expect(listingVariantPrices(doc).red).toMatchObject({
      sourcePrice: 'CAD 30.00', calculatedPrice: 'CAD 90.99', listingPrice: 'CAD 95.00', multiplier: '3',
    });
  });

  it('shows all current product rows without a group and never creates grouping controls', async () => {
    const fallback = priceOnlyGroup([...rows, { ...rows[0]!, listing_id: 'other', platform_sku: 'other' }], 'parent');
    const html = await renderToString(createSSRApp(ListingVariantGroup, {
      ...props, group: fallback, pricesOnly: true,
    }));
    expect(fallback.skus).toEqual(['red', 'blue']);
    expect(html).toContain('ASIN B000000001');
    expect(html).toContain('ASIN B000000002');
    expect(html).toMatch(/<button[^>]*>\s*ASIN B000000001\s*<small[^>]*>red<\/small><\/button>/);
    expect(html).toContain('倍率计算价');
    expect(html).not.toContain('用哪些属性区分规格');
    expect(html).not.toContain('primary-picker');
    expect(html).not.toContain('variant-edit-cell');
    expect(priceOnlyGroup([rows[0]!], 'parent').members).toHaveLength(1);
  });

  it('lets operators edit the Keepa landed amount beside selling price without adding shipping twice', async () => {
    const doc = { rows, store: {}, currency: 'CAD', basis: { multiplier: '1.2',
      items: [{ listing_id: 'parent', source: 'Amazon_CA', variants: [
        { platform_sku: 'red', price_source: 'KEEPA_NEW', landed: '34.99', price: '41.99' },
      ] }] } } as unknown as ListingDocument;
    const render = (prices: ReturnType<typeof listingVariantPrices>) =>
      renderToString(createSSRApp(ListingVariantGroup, { ...props, prices }));
    const html = await render(listingVariantPrices(doc));
    for (const value of ['已含运费', 'aria-label="red 亚马逊价格"', 'value="34.99"', 'CAD 41.99', '手填商品价和运费']) expect(html).toContain(value);
    expect(html).not.toContain('aria-label="red 来源运费"');
    const manual = await render(listingVariantPrices(doc, { red: { original_price: '', shipping_fee: '' } }));
    expect(manual).toContain('aria-label="red 来源运费"');
    expect(manual).not.toContain('34.99');
  });

  it('renders only the actual color dimension, without fixed finish/size columns', async () => {
    const html = await renderToString(createSSRApp(ListingVariantGroup, props));
    const table = html.slice(html.indexOf('<table'), html.indexOf('</table>'));
    for (const value of ['Red', 'Blue']) expect(table).toContain(`value="${value}"`);
    expect(table).not.toContain('disabled');
    expect(table).toContain('颜色');
    const header = table.slice(0, table.indexOf('</thead>'));
    expect(header).toMatch(/<th[^>]*aria-sort="none"[^>]*>\s*<button[^>]*>\s*颜色（Color）/);
    expect(header).toMatch(/<th[^>]*aria-sort="none"[^>]*>\s*<button[^>]*>\s*当前上架价/);
    expect(header).not.toContain('饰面');
    expect(header).not.toContain('尺寸');
    expect(header).toContain('其他差异属性');
    expect(table).toMatch(/饰面（Finish）：<\/b>\s*Matte/);
    expect(table).toMatch(/尺寸（Size）：<\/b>\s*Large/);
    expect(table).not.toContain('发货仓');
    expect(table).toContain('ASIN B000000001');
    expect(table).toContain('ASIN B000000002');
    expect(table).not.toContain('Red source');
    expect(table).not.toContain('Blue source');
    expect(html).not.toContain('当前规格：');
  });
  it('keeps submitted rows read-only while allowing a failed sibling to be edited', async () => {
    const html = await renderToString(
      createSSRApp(ListingVariantGroup, { ...props, editableSkus: ['blue'] }),
    );
    expect(html).toMatch(/value="Red"[^>]*disabled/);
    expect(html).toMatch(/value="Blue"(?![^>]*disabled)/);
    expect(html).toContain('已提交，仅查看');
  });
  it('offers metadata refresh when the official spec has expired and labels manual review', async () => {
    const html = await renderToString(
      createSSRApp(ListingVariantGroup, {
        ...props,
        group: { ...group, manual: true, spec_ready: false, allowed_axes: [] },
        specs: {},
      }),
    );
    expect(html).toContain('刷新类目属性');
    expect(html).toContain('类目规格尚未加载或已过期');
    expect(html).toContain('人工复验中');
  });
  it('uses each SKU schema so a string/array difference cannot hide an existing value', async () => {
    const data = structuredClone(rows);
    data[1].product_type = 'ArrayColor';
    data[1].visible.color = ['Blue'];
    const html = await renderToString(
      createSSRApp(ListingVariantGroup, {
        ...props,
        rows: data,
        specs: {
          ...props.specs,
          ArrayColor: {
            digest: 'array',
            labels: {},
            sections: {
              visible: {
                properties: { color: { type: 'array', items: { type: 'string' } } },
              },
            },
          },
        },
      }),
    );
    expect(html).toContain('value="Red"');
    expect(html).toContain('value="Blue"');
    expect(html).toContain('aria-label="颜色（Color） 1"');
  });
  it('uses the SKU color until overridden in the variant table and keeps the product color', async () => {
    const data = structuredClone(rows);
    // Only the variant table uses the optional override.
    data[0].visible.color = 'Child editor Brown';
    let html = await renderToString(createSSRApp(ListingVariantGroup, { ...props, rows: data }));
    expect(html).toContain('value="Child editor Brown"');
    reviewVariantValue(data, group.skus, props.editableSkus, 'red', 'color', 'Table Coffee');
    html = await renderToString(createSSRApp(ListingVariantGroup, { ...props, rows: data }));
    expect(html).toContain('value="Table Coffee"');
    html = await renderToString(
      createSSRApp(ListingSchemaField, {
        name: 'color',
        schema: { type: 'string' },
        modelValue: data[0].visible.color,
        labels: props.labels,
        path: 'visible.color',
      }),
    );
    expect(html).toContain('value="Child editor Brown"');
    expect(data[1].visible.color).toBe('Blue');
  });
});


it('prices manual Amazon costs with shipping before the multiplier and exact decimal boundaries', () => {
  const calculate = (original_price: string, shipping_fee: string, multiplier: string) =>
    amazonSellingPrice({ original_price, shipping_fee }, multiplier);
  expect(calculate('212.76', '53.05', '1.0001')).toBe(265.99);
  expect(calculate('72.89', '2.11', '1.2')).toBe(90.99);
  expect(calculate('0.29', '0', '100')).toBe(29.99);
  for (const invalid of ['', '-1', '1.555', 'NaN']) expect(calculate('25', invalid, '2')).toBeNull();
});

it('edits only the targeted Amazon row and leaves historical or submitted SKU prices read-only', async () => {
  const doc = { rows, store: {}, currency: 'CAD', basis: { multiplier: '1.2',
    items: [{ listing_id: 'parent', source: 'Amazon_CA', variants: [
      { platform_sku: 'red', source_price: '20', shipping_fee: null },
      { platform_sku: 'blue', source_price: '30', shipping_fee: '0' },
    ] }] } } as unknown as ListingDocument;
  const prices = listingVariantPrices(doc, { red: { original_price: '72.89', shipping_fee: '2.11' } });
  expect(prices.red).toMatchObject({ shippingPrice: 'CAD 2.11', calculatedPrice: 'CAD 90.99' });
  expect(prices.blue.shippingPrice).toBe('CAD 0.00');
  const html = await renderToString(createSSRApp(ListingVariantGroup, { ...props, prices, editableSkus: ['red'] }));
  for (const field of ['亚马逊价格', '来源运费', '当前上架价']) {
    expect(html).toContain('aria-label="red ' + field + '"');
    expect(html).not.toContain('aria-label="blue ' + field + '"');
  }
});
