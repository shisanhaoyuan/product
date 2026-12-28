<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref, watch } from 'vue';
import oceanUrl from '../assets/login-ocean.webp';
import whaleUrl from '../assets/login-whale.webp';
import wavesUrl from '../assets/login-waves.png';
import fragment from './loginOcean.frag?raw';

const props = defineProps<{ paused: boolean }>();
const canvas = ref<HTMLCanvasElement>();
const ready = ref(false);
let render: ReturnType<typeof createScene> | undefined;
let resize: ResizeObserver | undefined;
let frame = 0;
let last = 0;
let elapsed = 0;

function createScene(gl: WebGLRenderingContext, images: HTMLImageElement[]) {
  const program = gl.createProgram();
  if (!program) throw new Error('Cannot create ocean scene');
  function attach(type: number, source: string) {
    const shader = gl.createShader(type);
    if (!shader || !program) throw new Error('Cannot create ocean shader');
    gl.shaderSource(shader, source);
    gl.compileShader(shader);
    gl.attachShader(program, shader);
    gl.deleteShader(shader);
  }
  attach(
    gl.VERTEX_SHADER,
    `
    attribute vec2 position;
    varying vec2 uv;
    void main() {
      uv = position * vec2(0.5, -0.5) + 0.5;
      gl_Position = vec4(position, 0.0, 1.0);
    }`,
  );
  attach(gl.FRAGMENT_SHADER, fragment);
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
    throw new Error(gl.getProgramInfoLog(program) || 'Cannot link ocean shader');
  }
  gl.useProgram(program);
  gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
  const pos = gl.getAttribLocation(program, 'position');
  gl.enableVertexAttribArray(pos);
  gl.vertexAttribPointer(pos, 2, gl.FLOAT, false, 0, 0);
  images.forEach((image, index) => {
    const name = ['ocean', 'whale', 'waves'][index];
    gl.activeTexture(gl.TEXTURE0 + index);
    gl.bindTexture(gl.TEXTURE_2D, gl.createTexture());
    const wrap = name === 'waves' ? gl.REPEAT : gl.CLAMP_TO_EDGE;
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, wrap);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, wrap);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, image);
    gl.uniform1i(gl.getUniformLocation(program, name), index);
  });
  const screen = gl.getUniformLocation(program, 'screen');
  const time = gl.getUniformLocation(program, 'time');
  function fit() {
    if (!canvas.value) return;
    const el = canvas.value;
    const w = el.clientWidth,
      h = el.clientHeight;
    if (!w || !h) return;
    const ratio = Math.min(devicePixelRatio, 1.25, Math.sqrt(1700000 / (w * h)));
    const width = Math.round(w * ratio),
      height = Math.round(h * ratio);
    if (el.width !== width || el.height !== height) {
      el.width = width;
      el.height = height;
    }
    gl.viewport(0, 0, width, height);
    gl.uniform2f(screen, w, h);
  }
  return (seconds: number, resized = false) => {
    if (resized) fit();
    gl.uniform1f(time, seconds);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
  };
}

function animate(now: number) {
  if (!last || now - last >= 1000 / 30 - 1) {
    if (last) elapsed += (now - last) / 1000;
    last = now;
    render?.(elapsed);
  }
  frame = requestAnimationFrame(animate);
}
function sync() {
  cancelAnimationFrame(frame);
  last = 0;
  if (!render || document.hidden) return;
  render(elapsed, true);
  if (!props.paused) frame = requestAnimationFrame(animate);
}
function stop() {
  ready.value = false;
  render = undefined;
  cancelAnimationFrame(frame);
  resize?.disconnect();
  document.removeEventListener('visibilitychange', sync);
}
let gl: WebGLRenderingContext | null = null;
watch(() => props.paused, sync);
onMounted(async () => {
  try {
    const images = await Promise.all(
      [oceanUrl, whaleUrl, wavesUrl].map(async (src) => {
        const image = new Image();
        image.src = src;
        await image.decode();
        return image;
      }),
    );
    if (!canvas.value) return;
    gl = canvas.value.getContext('webgl', { alpha: false, antialias: false, depth: false });
    if (!gl) return;
    render = createScene(gl, images);
    resize = new ResizeObserver(sync);
    resize.observe(canvas.value);
    document.addEventListener('visibilitychange', sync);
    sync();
    ready.value = true;
  } catch (error) {
    stop();
    console.warn('登录页使用静态海面', error);
  }
});
onBeforeUnmount(() => {
  stop();
  gl?.getExtension('WEBGL_lose_context')?.loseContext();
});
</script>

<template>
  <canvas ref="canvas" aria-hidden="true" :class="{ ready }" @webglcontextlost="stop" />
  <img v-if="!ready" :src="whaleUrl" alt="" />
</template>

<style scoped>
canvas {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  opacity: 0;
}
.ready {
  opacity: 1;
}
img {
  position: absolute;
  top: 45%;
  left: clamp(25%, 43% - 151px, 31%);
  width: min(47vw, 72vh, 100vw - 464px);
  transform: translate(-50%, -50%) rotate(-30deg);
}
@media (max-width: 760px) {
  img {
    top: 15%;
    left: 50%;
    width: min(60vw, 30svh);
    transform: translate(-50%, -50%) rotate(-18deg);
  }
}
</style>
