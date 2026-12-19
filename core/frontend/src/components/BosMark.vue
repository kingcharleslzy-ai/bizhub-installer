<script setup lang="ts">
// BizHub BOS 标志：名片上定稿的那个（上面空心 D、下面实心 D、右上小方块）。
// 屏幕上小方块用 532 绿（所有者 2026-11-28 定），颜色取 tokens.css 的 --ds-beam；印不了颜色的地方才用全黑。
</script>

<template>
  <svg viewBox="10 6 84 90" role="img" aria-label="BizHub BOS">
    <path d="M18 14H50a15 15 0 0 1 0 30H18Z" fill="none" stroke="currentColor" stroke-width="8" />
    <path d="M14 54H66a19 19 0 0 1 0 38H14Z" fill="currentColor" />
    <rect class="bos-mark__dot" x="76" y="10" width="14" height="14" />
  </svg>
</template>
