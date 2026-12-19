<script setup lang="ts">
// 工作台（/messages/attention）：要你处理的、异常、关注都在这一页，看全部模块。
// 地址上的筛选就是工作台现成的筛选：模块 m、文字 q、规则 rule、标签 tab（老库存异常页“总监表格筛选”改走这一套，所有者 11-23“旧功能一项不少”）；
// 这一页从地址读好模块、文字、规则交给工作台；模块 m 走 chosen-module（在这里选模块不会把“要你处理的”藏掉）。
import { useRoute } from 'vue-router'
import AttentionWorkbench from '../components/attention/AttentionWorkbench.vue'

const route = useRoute()
</script>

<template>
  <AttentionWorkbench
    :chosen-module="String(route.query.m || '')"
    :initial-search="String(route.query.q || '')"
    :rule-code="String(route.query.rule || '')"
  />
</template>
