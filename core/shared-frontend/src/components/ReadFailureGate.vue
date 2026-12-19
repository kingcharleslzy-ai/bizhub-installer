<script setup lang="ts">
// 包住路由页面：页面上有读取第一次就失败（手上没有数）时，盖住页面显示失败原因和重试，
// 不让页面把没读到的东西显示成“没有”“0”“暂无”。页面保持挂着（只是不显示），重试读到后原样露出来。
import { computed } from 'vue'
import { pageReadFailures } from '../readFailures'

const messages = computed(() => [...new Set(pageReadFailures.value.map((item) => item.message))])
function retry() {
  for (const item of pageReadFailures.value) item.retry()
}
</script>

<template>
  <div v-show="!messages.length" class="read-failure-gate__page"><slot /></div>
  <section v-if="messages.length" class="read-failure-gate" role="alert">
    <strong>读取失败，这一页的数没有读到</strong>
    <p>页面先不显示，免得把没读到当成“没有”或“0”。</p>
    <ul>
      <li v-for="message in messages" :key="message">{{ message }}</li>
    </ul>
    <button type="button" @click="retry">重试</button>
  </section>
</template>

<style scoped>
.read-failure-gate__page {
  display: contents;
}
.read-failure-gate {
  margin: 24px;
  padding: 20px 24px;
  border: 1px solid var(--card-line, #d9d9d9);
  border-radius: var(--card-radius, 8px);
  background: var(--card-bg, #fff);
  color: var(--card-text, #222);
}
.read-failure-gate p,
.read-failure-gate ul {
  margin: 8px 0;
  color: var(--card-muted, #666);
}
.read-failure-gate ul {
  padding-left: 18px;
}
.read-failure-gate button {
  margin-top: 8px;
  padding: 6px 16px;
  border: 1px solid var(--card-line-strong, #999);
  border-radius: var(--card-radius, 6px);
  background: transparent;
  color: inherit;
  cursor: pointer;
}
</style>
