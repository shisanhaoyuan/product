<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { catalogApi } from '../api/client';
import { errorMessage, safeUrl } from '../utils/display';
import { listingSourceImages } from '../utils/listingSourceImages';
import ProductImage from './ProductImage.vue';
import AppIcon from './AppIcon.vue';

const props = defineProps<{
  bid: string;
  listingId: string;
  sku: string;
  asin: string;
  sourceImages: string[];
  disabled: boolean;
}>();
const selected = defineModel<string[]>({ required: true });
const emit = defineEmits<{ zoom: [url: string] }>();
const tabs = ['上传图片', '图片库', '外部图片'] as const;
const tab = ref<(typeof tabs)[number]>('图片库');
const initial = [...selected.value];
const loaded = ref<string[]>([]);
const added = ref<string[]>([]);
const loading = ref(true);
const libraryError = ref('');
const available = computed(() => [
  ...new Set([...initial, ...props.sourceImages, ...loaded.value, ...added.value]),
]);
const lifetime = new AbortController();
onBeforeUnmount(() => lifetime.abort());
onMounted(async () => {
  if (props.disabled) return;
  try {
    const product = await catalogApi.batchProduct(props.bid, props.listingId, lifetime.signal);
    loaded.value = listingSourceImages(product, props.sku, props.asin);
  } catch (e) {
    libraryError.value = errorMessage(e);
  } finally {
    loading.value = false;
  }
});
const dragged = ref<string>();
function move(url: string, index: number) {
  const from = selected.value.indexOf(url);
  if (props.disabled || from < 0 || index < 0 || index >= selected.value.length || from === index)
    return;
  const next = [...selected.value];
  next.splice(from, 1);
  next.splice(index, 0, url);
  selected.value = next;
}
function add(urls: string[]) {
  if (props.disabled) return;
  added.value = [...new Set([...added.value, ...urls])];
  selected.value = [...new Set([...selected.value, ...urls])];
}
const links = ref('');
const linkError = ref('');
function addLinks() {
  const urls = links.value.trim().split(/\s+/).map(safeUrl);
  if (urls.some((url) => !url.startsWith('https://'))) {
    linkError.value = '请检查链接，每行填写一个有效的 HTTPS 图片地址。';
    return;
  }
  add(urls);
  links.value = '';
  linkError.value = '';
}
const queue = ref<File[]>([]);
const input = ref<HTMLInputElement>();
const uploading = ref(false);
const uploadError = ref('');
const completed = ref(0);
const pending = computed(() => {
  if (uploading.value) return '正在上传图片…';
  if (queue.value.length) return '请在“上传图片”中完成上传或清空队列';
  if (links.value.trim()) return '请在“外部图片”中添加或清除链接';
  return '';
});
defineExpose({ pending });
function enqueue(files?: FileList | null) {
  if (!files || props.disabled || uploading.value) return;
  uploadError.value = '';
  completed.value = 0;
  for (const file of files) {
    if (
      file.size > 8 * 1024 * 1024 ||
      !['image/jpeg', 'image/png', 'image/webp'].includes(file.type)
    ) {
      uploadError.value = '已跳过不支持的文件，仅支持 JPG、PNG、WebP，每张不超过 8 MB。';
    } else queue.value.push(file);
  }
  if (input.value) input.value.value = '';
}
async function upload() {
  if (uploading.value || props.disabled) return;
  uploading.value = true;
  uploadError.value = '';
  try {
    while (queue.value.length && !lifetime.signal.aborted && !props.disabled) {
      const { url } = await catalogApi.uploadImage(props.listingId, undefined, queue.value[0]!);
      if (lifetime.signal.aborted || props.disabled) return;
      add([url]);
      queue.value.shift();
      completed.value++;
    }
  } catch (e) {
    uploadError.value = errorMessage(e);
  } finally {
    uploading.value = false;
  }
}
</script>
<template>
  <div v-if="!disabled" class="sources">
    <nav aria-label="图片来源">
      <button
        v-for="name in tabs"
        :key="name"
        type="button"
        :aria-pressed="tab === name"
        @click="tab = name"
      >
        {{ name }}
      </button>
    </nav>
    <template v-if="tab === '图片库'">
      <div class="actions">
        <span>{{ loading ? '正在读取商品库…' : '当前 SKU 可选 ' + available.length + ' 张' }}</span>
        <button
          type="button"
          :disabled="!available.length || available.every((url) => selected.includes(url))"
          @click="selected = [...new Set([...selected, ...available])]"
        >
          全选图片
        </button>
      </div>
      <p v-if="libraryError" role="alert">{{ libraryError }}，可本地上传或添加外部图片。</p>
      <div v-if="available.length" class="tiles library">
        <label v-for="(url, i) of available" :key="url" :class="{ chosen: selected.includes(url) }">
          <ProductImage thumbnail :src="url" image-class="picker-image" />
          <input
            v-model="selected"
            type="checkbox"
            :value="url"
            :aria-label="'选择来源图片 ' + (i + 1)"
          />
        </label>
      </div>
      <p v-else-if="!loading && !libraryError">该 SKU 暂无可选图片，可本地上传或添加外部图片。</p>
    </template>
    <template v-else-if="tab === '上传图片'">
      <input
        ref="input"
        type="file"
        hidden
        multiple
        accept="image/jpeg,image/png,image/webp"
        @change="enqueue(input?.files)"
      />
      <button
        type="button"
        class="drop"
        :disabled="uploading"
        @click="input?.click()"
        @dragover.prevent
        @drop.prevent="enqueue($event.dataTransfer?.files)"
      >
        <AppIcon name="Upload" />点击选择或拖入图片
        <small>JPG、PNG、WebP · 每张不超过 8 MB</small>
      </button>
      <div v-if="queue.length" class="queue">
        <div v-for="(file, i) in queue" :key="i">
          {{ file.name }}
          <button type="button" :disabled="uploading" @click="queue.splice(i, 1)">移除</button>
        </div>
      </div>
      <div class="actions">
        <button type="button" class="btn" :disabled="uploading" @click="input?.click()">
          ＋ 增加文件
        </button>
        <button type="button" class="btn" :disabled="!queue.length || uploading" @click="upload">
          {{ uploading ? '上传中…' : '开始上传' }}
        </button>
        <span>已上传 {{ completed }} / {{ completed + queue.length }} 张</span>
        <button v-if="queue.length" type="button" :disabled="uploading" @click="queue = []">
          清空队列
        </button>
      </div>
      <p v-if="uploadError" role="alert">{{ uploadError }}</p>
    </template>
    <template v-else>
      <textarea
        v-model="links"
        rows="4"
        aria-label="外部图片链接"
        placeholder="每行粘贴一个公网 HTTPS 图片直链"
        @input="linkError = ''"
      />
      <div class="actions">
        <button type="button" class="btn" :disabled="!links.trim()" @click="addLinks">
          添加到已选图片
        </button>
        <span v-if="linkError" role="alert">{{ linkError }}</span>
      </div>
    </template>
  </div>
  <div class="actions">
    <strong>已选图片（{{ selected.length }}）</strong>
    <button v-if="!disabled && selected.length" type="button" @click="selected = []">
      取消全选
    </button>
  </div>
  <p v-if="!selected.length">暂无已选图片</p>
  <div class="tiles selection">
    <div
      v-for="(url, i) of selected"
      :key="url"
      :draggable="!disabled"
      :class="{ dragging: dragged === url }"
      @dragstart="
        dragged = url;
        $event.dataTransfer?.setData('text/plain', url);
      "
      @dragend="dragged = undefined"
      @dragover.prevent
      @drop.prevent="
        dragged && move(dragged, i);
        dragged = undefined;
      "
    >
      <button
        type="button"
        class="preview"
        :aria-label="'放大图片 ' + (i + 1)"
        @click="emit('zoom', url)"
      >
        <ProductImage thumbnail :src="url" image-class="picker-image" />
        <span>{{ i === 0 ? '主图' : i + 1 }}</span>
      </button>
      <div v-if="!disabled" class="tools">
        <button
          type="button"
          :disabled="!i"
          :aria-label="'前移图片 ' + (i + 1)"
          @click="move(url, i - 1)"
        >
          <AppIcon name="ChevronLeft" />
        </button>
        <button
          type="button"
          :disabled="!i"
          :aria-label="'图片 ' + (i + 1) + ' 设为主图'"
          @click="move(url, 0)"
        >
          {{ i ? '设主图' : '主图' }}
        </button>
        <button
          type="button"
          :disabled="i === selected.length - 1"
          :aria-label="'后移图片 ' + (i + 1)"
          @click="move(url, i + 1)"
        >
          <AppIcon name="ChevronRight" />
        </button>
        <button
          type="button"
          :aria-label="'移除图片 ' + (i + 1)"
          @click="selected = selected.filter((v) => v !== url)"
        >
          <AppIcon name="X" />
        </button>
      </div>
    </div>
  </div>
</template>
<style scoped>
.sources {
  border-bottom: 1px solid #ddd;
  padding-bottom: 18px;
  margin-bottom: 18px;
}
button:where(:not(.btn)) {
  cursor: pointer;
  background: none;
  border: none;
  color: #a94708;
  padding: 0;
  font: inherit;
}
button:disabled {
  opacity: 0.48;
  cursor: default;
}
nav,
.actions,
.tools {
  display: flex;
  align-items: center;
}
nav {
  margin-bottom: 16px;
}
nav button {
  padding: 8px clamp(8px, 3vw, 16px);
  border: 1px solid #d5d7d9;
  color: #42474d;
  margin-left: -1px;
}
nav button:first-child {
  border-radius: 5px 0 0 5px;
}
nav button:last-child {
  border-radius: 0 5px 5px 0;
}
nav button[aria-pressed='true'] {
  border-color: #ef842c;
  color: #b64c00;
  position: relative;
  background: #fff9f3;
}
.actions {
  gap: 12px;
  flex-wrap: wrap;
  margin: 12px 0;
}
.actions :is(span, strong):first-child {
  margin-right: auto;
}
.actions span,
small,
p {
  font-size: 13px;
  color: #697382;
}
[role='alert'] {
  color: #b03823;
}
.tiles {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(124px, 1fr));
  gap: 12px;
}
.library {
  grid-template-columns: repeat(auto-fill, minmax(100px, 1fr));
  max-height: 30vh;
  overflow: auto;
  padding: 2px;
}
.library label,
.selection > div {
  position: relative;
  border: 1px solid #dfe2e6;
  border-radius: 5px;
  padding: 4px;
  cursor: pointer;
}
.library label.chosen {
  border-color: #ed8d3d;
  box-shadow: 0 0 0 1px #ed8d3d;
}
.library input {
  position: absolute;
  top: 4px;
  left: 4px;
  width: 16px;
  height: 16px;
  accent-color: #b84c04;
}
.tiles :deep(.picker-image),
.tiles :deep(.image-placeholder) {
  width: 100%;
  aspect-ratio: 1;
  height: auto;
  min-height: 0;
  object-fit: contain;
  display: block;
  font-size: 12px;
  pointer-events: none;
}
.preview {
  position: relative;
  display: block;
  width: 100%;
}
.preview span {
  position: absolute;
  left: 0;
  top: 0;
  border-radius: 3px;
  background: #293548bf;
  color: white;
  font-size: 12px;
  padding: 2px 6px;
  pointer-events: none;
}
.selection > div:first-child .preview span {
  background: #398c29;
}
.tools {
  justify-content: space-between;
  margin-top: 6px;
  font-size: 12px;
}
.tools button {
  display: flex;
  align-items: center;
  min-height: 24px;
  white-space: nowrap;
}
.tools .icon {
  width: 16px;
  height: 16px;
}
.dragging {
  opacity: 0.5;
}
button.drop {
  width: 100%;
  min-height: 154px;
  display: grid;
  justify-items: center;
  align-content: center;
  gap: 10px;
  border: 1px dashed #b8bfc8;
  border-radius: 5px;
  background: #fafbfc;
}
.queue {
  max-height: 15vh;
  overflow: auto;
  line-height: 2;
  overflow-wrap: anywhere;
}
</style>
