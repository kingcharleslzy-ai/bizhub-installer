<script setup lang="ts">
import { ref } from 'vue'
import UiButton from '@/components/ui/UiButton.vue'

const props = defineProps<{ accept: string; multiple?: boolean; disabled?: boolean; button?: string }>()
const emit = defineEmits<{ select: [files: File[]] }>()
const picker = ref<HTMLInputElement>()
const dragging = ref(false)
function select(list?: FileList | null) {
  dragging.value = false
  if (!props.disabled && list?.length) emit('select', Array.from(list))
  if (picker.value) picker.value.value = ''
}
</script>

<template>
  <div class="intake__drop" :class="{ 'is-dragging': dragging }" @dragover.prevent="dragging = !disabled"
    @dragleave.prevent="dragging = false" @drop.prevent="select($event.dataTransfer?.files)">
    <input ref="picker" class="intake__input" type="file" :disabled="disabled" :multiple="multiple"
      :accept="accept" aria-label="选原件" @change="select(picker?.files)">
    <UiButton :disabled="disabled" @click="picker?.click()">{{ button || '选文件' }}</UiButton>
    <p><slot /></p>
  </div>
</template>

<style scoped>
.intake__drop { position: relative; display: grid; justify-items: center; gap: var(--ds-space-2); padding: var(--ds-space-6) var(--ds-space-4); border: 1px dashed var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card-soft); text-align: center; transition: background var(--ds-motion-fast) var(--ds-ease-out); }
.intake__drop.is-dragging { background: var(--ds-selected); border-color: var(--ds-link); }
.intake__drop p { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.intake__input { position: absolute; width: 1px; height: 1px; opacity: 0; pointer-events: none; }
</style>
