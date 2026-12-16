<script setup lang="ts">
import type { PrelistingChanges } from '../api/types';
defineProps<{ changes?: PrelistingChanges | null }>();
</script>

<template>
  <div v-if="changes" class="notice notice-space" role="status">
    <strong>预览后资料发生变化，已按最新资料创建批次。</strong>
    <p v-if="!changes.details_available">旧预览未记录逐件对照信息，请核对本批商品资料。</p>
    <p v-else>
      <span v-if="changes.changed_listing_ids.length">{{ changes.changed_listing_ids.length }} 件商品资料或模板已变化。</span>
      <span v-if="changes.context_changed">店铺或计价设置已变化，本批商品均已标记。</span>
      <span v-if="changes.removed_listing_ids.length">{{ changes.removed_listing_ids.length }} 件商品已不在当前筛选范围，未加入本批。</span>
      请核对带“预览后有变化”标记的商品，此提示不阻止编辑和填充。
    </p>
  </div>
</template>
