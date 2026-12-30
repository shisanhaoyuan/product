<script setup lang="ts">
import { useStockMonitor } from '../composables/useStockMonitor';
defineProps<{ compact?: boolean }>();
const sites = useStockMonitor();
</script>
<template>
  <div class="monitors" :class="{ compact }" aria-label="库存巡检状态">
    <article
      v-for="s in sites"
      :key="s.market"
      :class="{ alert: s.alert, live: s.online && !s.alert }"
    >
      <div class="summary">
        <strong>{{ s.market === 'US' ? '美国 US' : '加拿大 CA' }}</strong>
        <span><i></i>{{ s.label }} {{ s.load }}</span>
      </div>
      <div class="times">
        <span>心跳 {{ s.seen }}</span
        ><span>回传 {{ s.last }}</span>
      </div>
      <div v-for="(note, i) in s.notes" :key="i" class="note">{{ note }}</div>
      <div v-if="s.previous && !compact" class="times">上次停止：{{ s.previous }}</div>
    </article>
  </div>
</template>
<style scoped>
.monitors {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  margin: 0 0 16px;
  font-variant-numeric: tabular-nums;
}
.compact {
  grid-template-columns: 1fr;
  margin: 12px 0 0;
  gap: 8px;
}
article {
  --ink: #65758a;
  --bg: #f4f7fb;
  padding: 14px 18px;
  border: 1px solid #dfe7ef;
  border-radius: 13px;
  background: white;
  font-size: 13px;
}
.compact article {
  padding: 10px 12px;
  border-radius: 10px;
}
.live {
  --ink: #08786c;
  --bg: #e6f8f2;
}
.alert {
  --ink: #aa491f;
  --bg: #fff0df;
  border-color: #f0d7b6;
}
.summary,
.times {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  flex-wrap: wrap;
}
strong {
  color: #243b54;
  font-weight: 600;
}
.summary span {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-weight: 600;
  color: var(--ink);
  background: var(--bg);
  border-radius: 16px;
  padding: 4px 9px;
  font-size: 12px;
}
i {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}
.times,
.note {
  margin-top: 7px;
  color: #62768b;
  font-size: 12px;
}
.note {
  color: var(--ink);
  overflow-wrap: anywhere;
}
@media (max-width: 700px) {
  .monitors {
    grid-template-columns: 1fr;
  }
}
</style>
