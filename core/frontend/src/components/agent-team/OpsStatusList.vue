<script setup lang="ts">
// 运行状态行（原“运行预警 · 运行状态”的表）：一行一项，点一行就地展开说人话的详情，开发用语收在“更多依据”。
// 总监室卡放微信那三项，设备间卡放收群消息、后台、外面拉来的数据和近 7 天出过的错。
import UiButton from '../ui/UiButton.vue'
import UiTag from '../ui/UiTag.vue'
import type { OpsBoard, StatusRow } from './opsBoard'

const props = defineProps<{
  board: OpsBoard
  groups: Array<{ group: string, rows: StatusRow[] }>
  showErrors?: boolean
}>()

function toggle(key: string) {
  props.board.selectedKey.value = props.board.selectedKey.value === key ? '' : key
}

function tagText(row: StatusRow) {
  if (row.level === 'bad') return '出问题了'
  if (row.level === 'watch') return row.hold || '等你确认'
  return row.level === 'busy' ? '在处理' : '正常'
}

function tagMeaning(row: StatusRow) {
  if (row.level === 'bad') return 'error' as const
  if (row.level === 'watch') return 'notice' as const
  return row.level === 'busy' ? 'plan' as const : 'done' as const
}
</script>

<template>
  <div class="ops-status">
    <section v-for="entry in groups" :key="entry.group" class="ops-status__group" :aria-label="entry.group">
      <h4>{{ entry.group }}</h4>
      <div v-for="row in entry.rows" :key="row.key" class="ops-status__item" :class="{ 'is-open': board.selectedKey.value === row.key }">
        <button type="button" class="ops-status__row" :aria-expanded="board.selectedKey.value === row.key" @click="toggle(row.key)">
          <i class="ops-status__dot" :class="`is-${row.level}`" aria-hidden="true"></i>
          <span class="ops-status__name">{{ row.name }}</span>
          <span class="ops-status__scope">{{ row.level === 'bad' || row.level === 'watch' ? row.lines[0] || '' : row.sourceKey || row.key === 'agents' ? row.scope : '' }}</span>
          <span class="ops-status__last">{{ row.last }}</span>
          <UiTag :meaning="tagMeaning(row)" :quiet="row.level === 'ok' || row.level === 'busy'">{{ tagText(row) }}</UiTag>
        </button>
        <div v-if="board.selectedKey.value === row.key" class="ops-status__detail">
          <p v-for="(line, index) in row.lines" :key="index">{{ line }}</p>
          <div v-if="row.jump" class="ops-status__jump"><UiButton :to="row.jump.to">{{ row.jump.action }}</UiButton></div>
          <template v-if="row.sourceKey === 'deli_attendance' || row.sourceKey === 'attendance'">
            <h5>最近导入</h5>
            <p v-if="board.importBatches.value === null || board.importBatches.value.length === 0" class="ops-status__muted">
              {{ board.importBatches.value === null ? '正在读取' : '还没有导入记录' }}
            </p>
            <ul v-else>
              <li v-for="batch in board.importBatches.value" :key="batch.id">{{ board.batchLine(batch) }}</li>
            </ul>
          </template>
          <details v-if="row.evidence.length" class="ops-status__more">
            <summary>更多依据</summary>
            <p v-for="(line, index) in row.evidence" :key="index">{{ line }}</p>
          </details>
        </div>
      </div>
    </section>

    <section v-if="showErrors && board.errorGroups.value.length" class="ops-status__group" aria-label="近 7 天出过的错">
      <h4>近 7 天出过的错</h4>
      <div class="ops-status__item" :class="{ 'is-open': board.selectedKey.value === board.ERROR_KEY }">
        <button type="button" class="ops-status__row" :aria-expanded="board.selectedKey.value === board.ERROR_KEY" @click="toggle(board.ERROR_KEY)">
          <i class="ops-status__dot is-watch" aria-hidden="true"></i>
          <span class="ops-status__name">后台报错</span>
          <span class="ops-status__scope">最近 24 小时 {{ board.errorRecentKinds.value }} 种；近 7 天共 {{ board.errorTotal.value }} 次、{{ board.errorGroups.value.length }} 种</span>
          <span class="ops-status__last">{{ board.errorLatest.value }}</span>
          <UiTag :meaning="board.errorRecent.value ? 'info' : 'done'" quiet>24 小时 {{ board.errorRecent.value }} 次</UiTag>
        </button>
        <div v-if="board.selectedError.value" class="ops-status__detail">
          <ul>
            <li v-for="(group, index) in board.errorGroups.value" :key="group.key">第 {{ index + 1 }} 种：最近 24 小时 {{ group.recent }} 次，近 7 天 {{ group.count }} 次，最近 {{ group.last }}</li>
          </ul>
          <details class="ops-status__more">
            <summary>更多依据</summary>
            <p v-for="(group, index) in board.errorGroups.value" :key="`t${group.key}`">第 {{ index + 1 }} 种原话：{{ group.title }}</p>
            <p class="ops-status__muted">最近那一种的出错全文：</p>
            <p v-if="board.errorDetail.value?.loading && !board.errorDetail.value?.doc" class="ops-status__muted">正在读取</p>
            <pre v-else>{{ board.errorDetail.value?.doc?.error || '没读到出错全文' }}</pre>
          </details>
        </div>
      </div>
    </section>
    <p v-if="showErrors && !board.errorGroups.value.length && board.errorsUnread.value" class="ops-status__muted">报错没读到</p>
  </div>
</template>

<style scoped>
.ops-status { display: grid; gap: var(--ds-space-3); min-width: 0; }
.ops-status__group { display: grid; gap: 2px; min-width: 0; }
.ops-status__group h4 { margin: 0 0 2px; color: var(--ds-muted); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-medium); }
.ops-status__item { border-radius: var(--ds-radius); }
.ops-status__item.is-open { background: var(--ds-card-soft); }
.ops-status__row {
  display: grid;
  grid-template-columns: 7px minmax(5em, auto) minmax(0, 1fr) auto auto;
  align-items: center;
  gap: var(--ds-space-2);
  width: 100%;
  padding: 6px var(--ds-space-2);
  border: 0;
  border-radius: var(--ds-radius);
  background: transparent;
  color: var(--ds-text);
  font: inherit;
  font-size: var(--ds-fs-caption);
  text-align: left;
  cursor: pointer;
}
.ops-status__row:hover { background: var(--ds-hover); }
.ops-status__name { font-weight: var(--ds-weight-medium); white-space: nowrap; }
.ops-status__scope { overflow: hidden; color: var(--ds-secondary); text-overflow: ellipsis; white-space: nowrap; }
.ops-status__last { color: var(--ds-muted); font-variant-numeric: tabular-nums; white-space: nowrap; }
.ops-status__dot { width: 7px; height: 7px; border-radius: 50%; background: var(--ds-bar-grow); }
.ops-status__dot.is-busy { background: var(--ds-link); }
.ops-status__dot.is-watch { background: var(--ds-bar-handoff); }
.ops-status__dot.is-bad { background: var(--ds-bar-risk); }
.ops-status__detail { display: grid; gap: var(--ds-space-2); padding: 0 var(--ds-space-2) var(--ds-space-3) calc(7px + var(--ds-space-4)); font-size: var(--ds-fs-caption); }
.ops-status__detail p, .ops-status__detail ul { margin: 0; }
.ops-status__detail ul { padding-left: 1.2em; }
.ops-status__detail h5 { margin: var(--ds-space-1) 0 0; font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }
.ops-status__jump { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: var(--ds-space-2); color: var(--ds-secondary); }
.ops-status__more summary { color: var(--ds-muted); cursor: pointer; }
.ops-status__more p { margin: var(--ds-space-1) 0 0; color: var(--ds-secondary); overflow-wrap: anywhere; }
.ops-status__more pre { max-height: 240px; margin: var(--ds-space-1) 0 0; overflow: auto; font-size: var(--ds-fs-tag); white-space: pre-wrap; }
.ops-status__muted { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
</style>
