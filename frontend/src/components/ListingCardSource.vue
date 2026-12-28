<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import type { listingCardSource } from '../utils/listingCardSource';
import ProductImage from './ProductImage.vue';

const props = defineProps<{ details: ReturnType<typeof listingCardSource>; listingId: string }>();
const anchor = ref<HTMLAnchorElement>();
const panel = ref<HTMLElement>();
const opened = ref(false);
const position = ref({ left: '12px', top: '12px' });
let popoverToggleInProgress = false;
let closeTimer: ReturnType<typeof setTimeout> | undefined;
const capturedTime = computed(() => {
  const date = new Date(props.details.observedAt);
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' });
});

/** 原生浮窗切换时可能同步触发焦点事件，此时不能再次打开同一浮窗。 */
function setPreviewVisible(visible: boolean) {
  const el = panel.value;
  if (popoverToggleInProgress || !el?.isConnected || typeof el.showPopover !== 'function') return;
  popoverToggleInProgress = true;
  try {
    if (el.matches(':popover-open') !== visible) {
      if (visible) el.showPopover();
      else el.hidePopover();
    }
  } catch (error) {
    // 浏览器正在切换顶层浮窗时，保留原链接和编辑页，允许下次再预览。
    if (!(error instanceof DOMException && error.name === 'InvalidStateError')) throw error;
  } finally {
    popoverToggleInProgress = false;
    opened.value = el.matches(':popover-open');
  }
}
/** 原生顶层浮窗避免被商品列表的滚动容器裁切。 */
function showPreview() {
  clearTimeout(closeTimer);
  if (!anchor.value || !props.details.url) return;
  const rect = anchor.value.getBoundingClientRect();
  const width = Math.min(380, window.innerWidth - 24);
  const height = Math.min(500, window.innerHeight - 24);
  const left = rect.right + width + 12 <= window.innerWidth ? rect.right + 8 : Math.max(12, rect.left - width - 8);
  position.value = { left: `${left}px`, top: `${Math.max(12, Math.min(rect.top, window.innerHeight - height - 12))}px` };
  setPreviewVisible(true);
}
/** 保留从链接移到浮窗的短暂间隙，进入浮窗后继续显示。 */
function scheduleClose() {
  clearTimeout(closeTimer);
  closeTimer = setTimeout(closePreview, 180);
}
/** 鼠标或键盘进入预览时取消关闭，允许操作预览中的链接和按钮。 */
function keepPreview() {
  clearTimeout(closeTimer);
}
/** 显式关闭及链接变更时同时清理顶层浮窗和延迟计时器。 */
function closePreview() {
  clearTimeout(closeTimer);
  setPreviewVisible(false);
}
/** 点击后在独立浏览器窗口查看原网页，使用当前变体的来源链接。 */
function openOriginal() {
  window.open(props.details.url, '_blank', 'popup,width=1000,height=780,noopener,noreferrer');
}
watch(() => props.details.url, closePreview);
onBeforeUnmount(closePreview);
</script>

<template>
  <div class="card-source" @click.stop @mouseleave="scheduleClose"
    @focusout="!($event.currentTarget as HTMLElement).contains($event.relatedTarget as Node | null) && scheduleClose()">
    <a v-if="details.url" ref="anchor" :href="details.url" target="_blank" rel="noopener noreferrer"
      @mouseenter="showPreview" @focus="!opened && showPreview()">{{ details.amazon ? '亚马逊原链接' : '商品原链接' }}</a>
    <span v-else class="muted">来源链接未采集</span>
    <div ref="panel" popover="auto" class="source-preview" :style="position"
      @mouseenter="keepPreview" @focusin="keepPreview" @mouseleave="scheduleClose"
      @toggle="opened = ($event.target as HTMLElement).matches(':popover-open')">
      <template v-if="opened">
        <header><strong>已采集的来源资料</strong><button type="button" class="btn small" aria-label="关闭来源预览" @click="closePreview">关闭</button></header>
        <ProductImage thumbnail :src="details.image" :listing-id="listingId" :alt="details.title" image-class="source-preview-image" />
        <h3>{{ details.title }}</h3>
        <p v-if="details.asin" class="muted">ASIN {{ details.asin }}</p>
        <dl class="prices">
          <div><dt>{{ details.sourceLabel }}</dt><dd>{{ details.sourcePrice }}</dd></div>
          <div><dt>{{ details.feeLabel }}</dt><dd :class="{ 'shipping-unknown': !details.shippingKnown && !details.shippingIncluded }">{{ details.shippingPrice }}</dd></div>
          <div v-if="details.fulfillment?.legacy"><dt>报价提醒</dt><dd>{{ details.fulfillment.reason }}</dd></div>
          <template v-else-if="details.fulfillment">
            <div><dt>FBA / FBM</dt><dd>{{ details.fulfillment.fba }} / {{ details.fulfillment.fbm }}</dd></div>
            <div><dt>采用报价</dt><dd>{{ details.fulfillment.kind === 'NONE' ? '无有效报价' : details.fulfillment.kind }} {{ details.fulfillment.selected }}</dd></div>
          </template>
          <div><dt>上架价格</dt><dd class="selling-price">{{ details.listingPrice }}</dd></div>
        </dl>
        <p v-if="details.seller">卖家 {{ details.seller }}</p>
        <p v-if="capturedTime" class="muted">资料时间 {{ capturedTime }}（北京时间）</p>
        <a :href="details.url" target="_blank" rel="noopener noreferrer" class="source-url">{{ details.url }}</a>
        <button type="button" class="btn primary" @click="openOriginal">打开原网页小窗口</button>
      </template>
    </div>
  </div>
</template>

<style scoped>
.card-source { font-size: 12px; }
.card-source > a { display: inline-block; margin-top: 8px; color: #426d91; text-underline-offset: 3px; }
.prices { display: grid; gap: 6px; margin: 0; }
.prices > div { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 4px 12px; }
.prices dt { color: #66798a; }
.prices dd { margin: 0; font-weight: 600; font-variant-numeric: tabular-nums; }
.shipping-unknown { color: #986024; }
.selling-price { color: #244e70; }
.source-preview { position: fixed; margin: 0; box-sizing: border-box; width: min(380px, calc(100vw - 24px)); max-height: min(500px, calc(100vh - 24px)); overflow: auto; padding: 18px; border: 1px solid #cbdbe7; border-radius: 12px; color: #263746; background: white; box-shadow: 0 14px 44px #18354b30; font-size: 13px; }
.source-preview header { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
.source-preview h3 { font-size: 15px; line-height: 1.5; margin: 12px 0 6px; }
.source-preview :deep(.source-preview-image) { display: block; width: 100%; height: 170px; object-fit: contain; }
.source-preview p { line-height: 1.5; }
.source-url { display: block; overflow-wrap: anywhere; margin: 12px 0; color: #426d91; }
</style>
