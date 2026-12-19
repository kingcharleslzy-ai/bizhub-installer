<script setup lang="ts">
import { ref } from 'vue'
import FileDrop from '@/components/intake/FileDrop.vue'
import { INTAKE_MAX_TOTAL_BYTES } from '@/erpnext/directIntake'

const files = defineModel<File[]>({ required: true })
const props = defineProps<{ invoices?: boolean; disabled?: boolean }>()
const problem = ref('')
function pick(batch: File[]) {
  const valid = props.invoices ? /\.(xml|pdf|ofd)$/i : /\.(csv|xlsx)$/i
  problem.value = batch.length > (props.invoices ? 20 : 1) ? (props.invoices ? '一次最多 20 份原件' : '一次只选一张表')
    : batch.some(file => !valid.test(file.name) || !file.size) ? '文件为空或格式不支持'
    : batch.reduce((n, file) => n + file.size, 0) > INTAKE_MAX_TOTAL_BYTES ? '整批不能超过 12 MB' : ''
  files.value = problem.value ? [] : batch
}
</script>

<template>
  <FileDrop :multiple="invoices" :accept="invoices ? '.xml,.pdf,.ofd' : '.csv,.xlsx'" :disabled="disabled"
    :button="files.length ? '更换文件' : '选文件'" @select="pick">
    {{ files.length ? files.map(file => file.name).join('、') : invoices ? '拖入 XML、PDF 或 OFD 原件' : '拖入 CSV 或 XLSX 表格' }}
  </FileDrop>
  <p v-if="problem" role="alert">{{ problem }}</p>
</template>
