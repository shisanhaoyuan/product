<script setup lang="ts">
import { nextTick, ref } from 'vue';
import type { BatchSkuProblem } from '../utils/batchPreparation';
import type { ListingDocument } from '../api/publishing';
import WalmartListingEditor from './WalmartListingEditor.vue';
import AppIcon from './AppIcon.vue';

const props = defineProps<{ bid: string; problems: BatchSkuProblem[]; disabled: boolean; canEdit: boolean }>();
const emit = defineEmits<{ reviewed: [doc: ListingDocument]; changed: [] }>();
const dialog = ref<HTMLDialogElement>();
const editor = ref<InstanceType<typeof WalmartListingEditor>>();
const selected = ref<{ product: BatchSkuProblem; field: BatchSkuProblem['fields'][number] }>();

/** 在当前结果旁打开所点 SKU 和字段，保留问题列表的位置。 */
async function open(product: BatchSkuProblem, field: BatchSkuProblem['fields'][number]) {
  selected.value = { product, field };
  await nextTick();
  dialog.value?.showModal();
}
/** 关闭侧栏并释放字段草稿。 */
function close() {
  dialog.value?.close();
  selected.value = undefined;
}
/** 将服务器复核后的整批结果交还列表。 */
function reviewed(doc: ListingDocument) {
  close();
  emit('reviewed', doc);
}
</script>

<template>
  <details class="problems">
    <summary>待修正商品 <span>{{ problems.length }} 个 SKU</span></summary>
    <div class="problem-list">
      <article v-for="problem in problems" :key="problem.sku" class="problem">
        <header>
          <strong>{{ problem.sku }}</strong>
          <span class="title" :title="problem.title">{{ problem.title }}</span>
          <nav aria-label="商品资料">
            <a v-if="problem.sourceUrl" :href="problem.sourceUrl" target="_blank" rel="noopener noreferrer">来源商品 ↗</a>
            <RouterLink v-if="problem.catalogPath" :to="problem.catalogPath" target="_blank" rel="noopener">商品档案 ↗</RouterLink>
          </nav>
        </header>
        <div v-for="field in problem.fields" :key="field.path" class="issue">
          <div><strong>{{ field.label }}</strong><p v-for="msg in field.messages" :key="msg">{{ msg }}</p></div>
          <button v-if="canEdit" :disabled="disabled" class="edit" :aria-label="`修改 ${problem.sku} 的${field.label}`" @click="open(problem, field)">修改</button>
        </div>
      </article>
    </div>
  </details>
  <dialog ref="dialog" class="issue-drawer" aria-label="修正商品资料" @cancel.prevent="editor?.dismissReview()">
    <template v-if="selected">
      <header class="drawer-head">
        <div><strong>{{ selected.field.label }}</strong><small>{{ selected.product.sku }}</small></div>
        <a v-if="selected.product.sourceUrl" :href="selected.product.sourceUrl" target="_blank" rel="noopener noreferrer">来源商品 ↗</a>
        <RouterLink v-else-if="selected.product.catalogPath" :to="selected.product.catalogPath" target="_blank" rel="noopener">商品档案 ↗</RouterLink>
        <button class="icon-btn" aria-label="关闭修正面板" @click="editor?.dismissReview()"><AppIcon name="X" /></button>
      </header>
      <div class="drawer-context"><strong>{{ selected.product.title }}</strong>
        <p v-for="message in selected.field.messages" :key="message">{{ message }}</p>
      </div>
      <WalmartListingEditor ref="editor" :bid="props.bid"
        :review-target="{sku:selected.product.sku, path:selected.field.path, message:selected.field.messages.join('；')}"
        @reviewed="reviewed" @dismiss="changed => { close(); if (changed) emit('changed'); }" />
    </template>
  </dialog>
</template>

<style scoped>
.problems { min-width: 0; grid-column: 1 / -1; border-top: 1px solid #e1e8ee; }
.problems summary { cursor: pointer; padding: 12px 0 2px; font-size: 14px; font-weight: 650; color: #314b61; }
.problems summary span { margin-left: 6px; font-size: 12px; color: #63778a; font-weight: 500; }
.problem-list { margin-top: 12px; max-height: 58vh; overflow: auto; }
.problem { padding: 14px 4px; border-top: 1px solid #e4eaf0; }
.problem header, .drawer-head { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 12px; }
.problem header strong { font-size: 13px; }
.title { color: #536a7c; font-size: 13px; flex: 1 1 130px; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.problem nav { display: flex; gap: 12px; }
a { color: #296180; font-size: 13px; }
.issue { margin-top: 8px; display: grid; grid-template-columns: minmax(0,1fr) auto; gap: 12px; align-items: center; background: #f5f8fa; border-radius: 6px; padding: 10px 12px; }
.issue strong { font-size: 13px; }
.issue p { font-size: 13px; color: #526879; margin: 3px 0 0; line-height: 1.5; overflow-wrap: anywhere; }
.edit { border: 1px solid #cbd9e2; border-radius: 6px; color: #245a75; background: white; padding: 5px 10px; cursor: pointer; }
.issue-drawer { box-sizing: border-box; position: fixed; inset: 0 0 0 auto; margin: 0; width: min(740px, 94vw); scroll-padding-top: 70px; height: 100dvh; max-width: 100vw; max-height: 100dvh; overflow-y: auto; overscroll-behavior: contain; padding: 0; border: 0; border-left: 1px solid #d4dee6; background: white; color: var(--ink); box-shadow: -10px 0 40px #213b4f24; }
.issue-drawer::backdrop { background: #172c3e52; }
.drawer-head { position: sticky; top: 0; z-index: 5; background: #fff; padding: 12px 18px; border-bottom: 1px solid #dce5ed; }
.drawer-context { margin: 18px 18px 0; padding: 12px 14px; background: #faf6ef; border-left: 3px solid #c49451; border-radius: 4px; font-size: 14px; }
.drawer-context p { margin: 5px 0 0; line-height: 1.5; }
.drawer-head .icon-btn { display:grid; place-items:center; width:32px; height:32px; color:#476277; background:#f2f6f8; border:0; border-radius:6px; cursor:pointer; }
.drawer-head .icon-btn svg { width:16px; height:16px; }
.drawer-head div { flex: 1; }
.drawer-head small { display: block; color: var(--muted); margin-top: 3px; }
@media(max-width:600px) { .issue-drawer { width: 100vw; } .problem nav { flex-basis: 100%; } }
</style>
