<script setup lang="ts">
// 栏位下方的一行红字原因（全站表单共用）。只在点过保存且这栏有错时出现；id 和栏位的 aria-describedby 对上，读屏会读出来。
import type { FormGuard } from '@/utils/formGuard'

defineProps<{ guard: FormGuard; name: string }>()
</script>

<template>
  <span v-if="guard.message(name)" :id="guard.id(name)" class="field-error">{{ guard.message(name) }}</span>
</template>
