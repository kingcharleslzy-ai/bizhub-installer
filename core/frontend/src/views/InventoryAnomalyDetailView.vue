<script setup lang="ts">
// 库存菜单里的“异常”：进异常和关注工作台，预先筛好库存（所有者 11-23 定，各模块异常页合成一页）。
// ?crystal_id= 预填搜索。
import { useRoute } from 'vue-router'
import AttentionWorkbench from '../components/attention/AttentionWorkbench.vue'

const route = useRoute()
</script>

<template>
  <AttentionWorkbench module="inventory" :initial-search="String(route.query.crystal_id || '')" />
</template>
