<script setup lang="ts">
// 小眼睛：大屏右上角和电视账号各页右上角共用这一个（开关在 privacyMask，两处同步）。样子由放它的地方给类名定。
import { sensitiveToggleLabel, sensitiveVisible, toggleSensitiveVisible } from '@/privacyMask'
</script>

<template>
  <button
    type="button"
    :class="{ 'is-visible': sensitiveVisible }"
    :aria-label="sensitiveToggleLabel"
    :aria-pressed="sensitiveVisible"
    :title="sensitiveToggleLabel"
    @click="toggleSensitiveVisible"
  >
    <svg v-if="sensitiveVisible" viewBox="0 0 24 24" aria-hidden="true">
      <path d="M2.5 12s3.4-6 9.5-6 9.5 6 9.5 6-3.4 6-9.5 6-9.5-6-9.5-6Z" />
      <circle cx="12" cy="12" r="3" />
    </svg>
    <svg v-else viewBox="0 0 24 24" aria-hidden="true">
      <path d="M3 3l18 18" />
      <path d="M10.7 5.2A10.4 10.4 0 0 1 12 5c6.1 0 9.5 7 9.5 7a18 18 0 0 1-3 3.8" />
      <path d="M6.2 6.8C3.8 8.4 2.5 12 2.5 12s3.4 7 9.5 7c1.5 0 2.8-.4 4-.9" />
      <path d="M9.9 9.9A3 3 0 0 0 14.1 14.1" />
    </svg>
  </button>
</template>
