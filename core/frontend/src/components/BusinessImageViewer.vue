<script setup lang="ts">
import { computed } from 'vue'
import EvidenceViewer from '@bizhub-shared/components/EvidenceViewer.vue'
import { managementProtectedMediaLoader, mediaUrlEvidence } from '../adapters/businessEvidence'

const props = defineProps<{ images: string[]; visible: boolean; startIndex?: number }>()
const emit = defineEmits<{ close: [] }>()
const evidence = computed(() => mediaUrlEvidence(props.images))
</script>

<template>
  <EvidenceViewer
    :visible="visible"
    :items="evidence"
    :loader="managementProtectedMediaLoader"
    :start-index="startIndex || 0"
    title="图片预览"
    @close="emit('close')"
  />
</template>
