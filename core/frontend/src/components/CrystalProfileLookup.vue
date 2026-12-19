<script setup lang="ts">
import { OBJECT_PROFILE_LABELS } from '@bizhub-desktop-profile/pageConfig'
import { computed } from 'vue'
import { batchLabel } from '../erpnext/inventory'
import { useCrystalBatches } from '../erpnext/crystalProfile'
import ReadBlock from '../erpnext/ReadBlock.vue'
import CrystalProfileContent from './CrystalProfileContent.vue'

const props = defineProps<{ crystal: string; step: string; selectedBatch: string; readonly?: boolean }>()
const emit = defineEmits<{ select: [name: string] }>()
const batches = useCrystalBatches(props.crystal)
const matches = computed(() => (batches.data || []).filter((row) =>
  row.name === props.crystal || batchLabel(row).toUpperCase() === props.crystal.toUpperCase(),
))
const batch = computed(() => matches.value.find((row) => row.name === props.selectedBatch)
  || (matches.value.length === 1 ? matches.value[0] : undefined))
</script>

<template>
  <ReadBlock :reads="batches" :label="OBJECT_PROFILE_LABELS.object + '批次'">
    <p v-if="!matches.length">没有找到这个{{ OBJECT_PROFILE_LABELS.object }}的批次。</p>
    <label v-if="matches.length > 1">选择批次
      <select :value="batch?.name || ''" @change="emit('select', ($event.target as HTMLSelectElement).value)">
        <option value="">请选择</option>
        <option v-for="(row, index) in matches" :key="row.name" :value="row.name">
          {{ index + 1 }}. {{ row.item_name }} {{ row.manufacturing_date || '' }}
        </option>
      </select>
    </label>
    <CrystalProfileContent v-if="batch" :key="JSON.stringify([batch.name, matches.length === 1])" :batch="batch" :step="step" :readonly="readonly" @batch-saved="batches.reload()" :unique-crystal="matches.length === 1" />
  </ReadBlock>
</template>
