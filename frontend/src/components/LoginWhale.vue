<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from 'vue';
import whaleUrl from '../assets/login-whale.webp';

const props = defineProps<{ paused: boolean }>();
const canvas = ref<HTMLCanvasElement>();
const sprite = new Image();
let frame = 0;
let last = 0;
let elapsed = 0;

// The sprite faces right. A travelling wave moves from the shoulders to the flukes.
function draw() {
  const ctx = canvas.value?.getContext('2d');
  if (!ctx) return;
  const { width, height } = sprite;
  const phase = (elapsed * Math.PI) / 2150;
  ctx.clearRect(0, 0, ctx.canvas.width, ctx.canvas.height);
  for (let x = 0; x < width; x += 2) {
    const tail = Math.max(0, 1 - x / (width * 0.73));
    const wave = Math.sin(phase - 4 * tail);
    const scale = 1 + tail * tail * 0.13 * Math.cos(phase - 4 * tail);
    const y = 76 + 170 * (1 - scale) + 54 * tail * tail * wave;
    ctx.drawImage(sprite, x, 0, 2, height, x, y, 2, height * scale);
  }
}
function animate(now: number) {
  if (now - last >= 1000 / 30) {
    if (last) elapsed += now - last;
    last = now;
    draw();
  }
  frame = requestAnimationFrame(animate);
}
function sync() {
  cancelAnimationFrame(frame);
  last = 0;
  if (!sprite.naturalWidth || document.hidden) return;
  draw();
  if (!props.paused) frame = requestAnimationFrame(animate);
}
watch(() => props.paused, sync);
onMounted(() => {
  sprite.onload = sync;
  sprite.src = whaleUrl;
  document.addEventListener('visibilitychange', sync);
});
onUnmounted(() => {
  sprite.onload = null;
  cancelAnimationFrame(frame);
  document.removeEventListener('visibilitychange', sync);
});
</script>

<template>
  <div class="swimmer" aria-hidden="true" :class="{ still: paused }">
    <canvas ref="canvas" width="762" height="548"></canvas>
  </div>
</template>

<style scoped>
.swimmer {
  position: absolute;
  top: 52%;
  left: 48%;
  width: min(65%, 52vh);
  max-width: 78%;
  filter: drop-shadow(-2.8vw 9vh 8px rgb(0 55 74 / 58%));
  animation: swim 24s ease-in-out infinite;
}
canvas {
  display: block;
  width: 100%;
  transform: rotate(-36deg);
}
.still {
  animation-play-state: paused;
}
@keyframes swim {
  0%,
  100% {
    transform: translate(-55%, -44%) rotate(-1deg);
  }
  45% {
    transform: translate(-37%, -62%) rotate(4deg) scale(1.035);
  }
  72% {
    transform: translate(-45%, -54%) rotate(-3deg) scale(0.98);
  }
}
@media (max-width: 760px) {
  .swimmer {
    width: min(48vw, 23svh);
    left: 65%;
    top: 45%;
    filter: drop-shadow(-12px 22px 4px rgb(0 55 74 / 50%));
  }
}
</style>
