<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import ObjectLink from '@bizhub-shared/components/ObjectLink.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { sayDay, shortDate } from '@/erpnext/documents'
import { PRIVACY_MASK_TEXT, privacyLocked } from '@/privacyMask'
import {
  originBaseLabel, originCutoffText, originExpectedNote, originGroups, originQtyText, originSignedText,
  type NumberOriginStatement, type OriginBalanceLine, type OriginQuantityLine, type OriginOpenLine,
} from '@/erpnext/numberOrigin'

const props = defineProps<{
  statement?: NumberOriginStatement
  loading?: boolean
  error?: string
  reload?: () => unknown
  /** 嵌在别的卡里整段展开：总算式不吸顶、不贴抽屉边。 */
  inline?: boolean
  /** 来源能接着翻时：取下一页、正在取、这页没取到（审计 P1-3）。 */
  more?: () => unknown
  moreLoading?: boolean
  moreError?: string
}>()

// 直接感应全局隐私态，不再依赖父组件手工传参：凡金额单位（元/¥）统一输出定长 ****，涵盖期初、增减、末值与逐笔明细。
const maskMoney = computed(() => privacyLocked.value && (Boolean(props.statement && 'money' in props.statement && props.statement.money)
  || /[元¥￥]/.test(props.statement?.unit || '')))
const num = (text: string) => (maskMoney.value ? PRIVACY_MASK_TEXT : text)

const reads = computed(() => ({ loading: props.loading, error: props.error, data: props.statement, reload: props.reload }))
const balance = computed(() => props.statement?.kind === 'balance' ? props.statement : undefined)
const report = computed(() => props.statement?.kind === 'report' ? props.statement : undefined)
const paging = computed(() => report.value?.paging)
const summary = computed(() => props.statement?.kind === 'sum' ? props.statement : undefined)
const counting = computed(() => Boolean(summary.value?.counting))
const pieces = computed(() => (balance.value?.pieces?.length ?? 0) > 1 ? balance.value?.pieces : [])
const groups = computed(() => {
  const statement = props.statement
  return statement && (statement.kind === 'sum' || statement.kind === 'balance') ? originGroups(statement) : []
})
const note = computed(() => {
  if (!props.statement) return ''
  const expectedNote = originExpectedNote(props.statement)
  const safeExpected = expectedNote && maskMoney.value ? '和页面上的金额有差异。' : expectedNote
  return [props.statement.note, safeExpected].filter(Boolean).join(' ')
})

const orders = [
  { key: 'latest', label: '最新在前' },
  { key: 'chronological', label: '从底数顺算' },
]
const order = ref('latest')
const forward = computed(() => Boolean(balance.value) && order.value === 'chronological')
const lines = computed(() => forward.value && balance.value
  ? [...balance.value.lines].reverse()
  : props.statement?.lines ?? [])
function isQuantityLine(line: NumberOriginStatement['lines'][number]): line is OriginQuantityLine {
  return 'qty' in line
}
function isOpenLine(line: NumberOriginStatement['lines'][number]): line is OriginOpenLine {
  return 'remaining' in line
}
function isBalanceLine(line: NumberOriginStatement['lines'][number]): line is OriginBalanceLine {
  return 'before' in line
}
watch(() => props.statement, () => { order.value = 'latest' })
</script>

<template>
  <ReadBlock :reads="reads" label="这个数的来源">
    <div v-if="statement" class="origin" :class="{ 'origin--inline': inline }" data-detail-sticky>
      <section class="origin-sum" aria-label="总算式">
        <p class="origin-sum__total">
          <strong>{{ statement.kind === 'forecast' ? statement.result : num(originQtyText(statement.total)) }}<template v-if="summary?.ratio">%</template></strong>
          <span v-if="statement.unit && !summary?.ratio">{{ statement.unit }}</span>
          <small v-if="statement.kind === 'forecast'">{{ statement.label }}</small>
          <small v-else-if="balance || statement.asOf">{{ originCutoffText(statement.asOf) }}</small>
        </p>
        <p v-if="statement.kind === 'forecast'" class="origin-sum__eq">{{ statement.formula }}</p>
        <p v-else-if="statement.kind === 'report'" class="origin-sum__eq">{{ statement.source }}</p>
        <p v-else-if="balance" class="origin-sum__eq">
          ＝ {{ originBaseLabel(balance.base.kind) }} {{ num(originQtyText(balance.base.qty)) }}<template v-if="balance.base.date">（{{ sayDay(balance.base.date) }}）</template>
          ＋ 期间增加 {{ num(originQtyText(balance.increase)) }}
          － 期间减少 {{ num(originQtyText(balance.decrease)) }}
        </p>
        <p v-else-if="summary?.ratio" class="origin-sum__eq">
          {{ num(originQtyText(summary.ratio.numerator)) }} ÷ {{ num(originQtyText(summary.ratio.denominator)) }} ＝ {{ num(originQtyText(summary.total)) }}%
        </p>
        <p v-else class="origin-sum__eq">
          ＝ <template v-if="summary?.source">{{ summary.source }} · </template>共 {{ lines.length }} {{ counting ? statement.unit : summary ? '笔明细相加' : '张未结清单据剩余相加' }}
        </p>
      </section>

      <div v-if="balance?.base.sources?.length" class="origin-lines__balance">
        <template v-for="source in balance.base.sources" :key="source.key">
          <NativeDocEditPanel v-if="source.voucher" view :doctype="source.voucher.doctype" :name="source.voucher.name"
            :label="[sayDay(source.at), source.action + ' ' + num(originQtyText(source.qty)), '看原单'].join(' · ')" @saved="reload?.()" />
        </template>
      </div>

      <ul v-if="pieces?.length" class="origin-sum__pieces" aria-label="各库位小计">
        <li v-for="piece in pieces" :key="piece.key">
          <span>{{ piece.label }}</span>
          <span>{{ originBaseLabel(piece.base.kind) }} {{ num(originQtyText(piece.base.qty)) }}
            ＋ {{ num(originQtyText(piece.increase)) }} － {{ num(originQtyText(piece.decrease)) }}
            ＝ <strong>{{ num(originQtyText(piece.balance)) }}</strong></span>
        </li>
      </ul>

      <ul v-if="statement.kind === 'report' && statement.balances && statement.balances.length > 1" class="origin-sum__pieces" aria-label="各库位小计">
        <li v-for="row in statement.balances" :key="row.key"><span>{{ row.label }}</span><strong>{{ num(originQtyText(row.quantity)) }} {{ statement.unit }}</strong></li>
      </ul>

      <ul v-if="report?.breakdown?.length" class="origin-sum__pieces" aria-label="构成">
        <li v-for="row in report.breakdown" :key="row.key"><span>{{ row.label }}</span><strong>{{ row.money && maskMoney ? PRIVACY_MASK_TEXT : row.text }}</strong></li>
      </ul>

      <p v-if="note" class="origin-note" role="status">{{ note }}</p>

      <section v-if="groups.length" class="origin-groups" aria-label="按业务动作小计">
        <ul>
          <li v-for="group in groups" :key="group.key">
            <span>{{ group.action }}</span>
            <span class="origin-num" :class="group.qty >= 0 ? 'origin-in' : 'origin-out'">
              {{ num(balance ? originSignedText(group.qty) : originQtyText(group.qty)) }} {{ statement.unit }}<template v-if="!counting"> · {{ group.count }} 笔</template>
            </span>
          </li>
        </ul>
      </section>

      <section class="origin-lines" :aria-label="statement.kind === 'forecast' ? '推算依据' : '逐笔明细'">
        <div class="origin-lines__head">
          <h3>{{ statement.kind === 'forecast' ? '推算依据' : statement.kind === 'report' && !paging ? '最近明细（最多 10 笔）' : '逐笔明细' }}</h3>
          <span v-if="paging" class="origin-muted origin-num" role="status">已列 {{ paging.listed }} / 共 {{ paging.total }} 笔</span>
          <UiTabs v-if="balance && lines.length" v-model="order" :tabs="orders" aria-label="明细顺序" />
        </div>
        <p v-if="balance && forward" class="origin-lines__base">
          {{ originBaseLabel(balance.base.kind) }} <strong class="origin-num">{{ num(originQtyText(balance.base.qty)) }}</strong><template v-if="balance.base.date">（{{ sayDay(balance.base.date) }}）</template>
        </p>
        <ol v-if="lines.length">
          <li v-for="line in lines" :key="line.key">
            <div class="origin-lines__row">
              <span class="origin-lines__what"><template v-if="line.at"><time :datetime="line.at.slice(0, 10)" class="origin-muted">{{ statement.kind === 'forecast' ? shortDate(line.at) : sayDay(line.at.slice(0, 10)) }}</time> · </template>{{ line.action }}<template v-if="line.where"> · {{ line.where }}</template></span>
              <strong v-if="isQuantityLine(line) && !counting" class="origin-num" :class="line.qty >= 0 ? 'origin-in' : 'origin-out'">
                {{ num(balance ? originSignedText(line.qty) : originQtyText(line.qty)) }}
              </strong>
            </div>
            <div v-if="isBalanceLine(line) || isOpenLine(line) || line.voucher || line.object" class="origin-lines__row origin-lines__balance">
              <span v-if="isBalanceLine(line)" class="origin-num origin-muted">前 {{ num(originQtyText(line.before)) }} → 余 {{ num(originQtyText(line.balance)) }}</span>
              <span v-else-if="isOpenLine(line)" class="origin-lines__amounts origin-muted">
                <span>原 {{ num(originQtyText(line.original)) }}</span>
                <span>→ 已办 {{ num(originQtyText(line.handled)) }}</span>
                <span>→ 剩 {{ num(originQtyText(line.remaining)) }}</span>
              </span>
              <NativeDocEditPanel v-if="line.voucher" view :doctype="line.voucher.doctype" :name="line.voucher.name" label="看原单" @saved="reload?.()" />
              <ObjectLink v-else-if="line.object" compact :card-type="line.object.cardType" :record-ref="line.object.recordRef"
                :default-section="line.object.defaultSection" :label="line.object.label" />
            </div>
          </li>
        </ol>
        <p v-else class="origin-muted">{{ statement.kind === 'open' ? '没有未结清的单据。' : statement.kind === 'forecast' ? '原单未注明推算依据。' : '这段时间没有明细。' }}</p>
        <p v-if="moreError" class="origin-note" role="alert">{{ moreError }}</p>
        <div v-if="paging && paging.next != null && more" class="origin-lines__more">
          <UiButton :disabled="moreLoading" @click="more">{{ moreLoading ? '正在取…' : moreError ? '再取一次' : `继续取（还有 ${paging.total - paging.listed} 笔）` }}</UiButton>
        </div>
      </section>
    </div>
  </ReadBlock>
</template>

<style scoped>
.origin { display: grid; gap: var(--ds-space-4); min-width: 0; }

.origin-num { font-variant-numeric: tabular-nums; white-space: nowrap; }
.origin-muted { color: var(--ds-muted); }
.origin-in { color: var(--ds-success); }
.origin-out { color: var(--ds-warn); }

/* 总数和算式跟着抽屉吸顶，各库位小计随正文滚动。 */
.origin-sum {
  position: sticky;
  top: calc(-1 * var(--ui-detail-body-top, 0px));
  z-index: 2;
  display: grid;
  gap: var(--ds-space-2);
  margin: calc(-1 * var(--ui-detail-body-top, 0px)) calc(-1 * var(--ui-detail-body-inline, 0px)) 0;
  padding: var(--ui-detail-body-top, var(--ds-space-3)) var(--ui-detail-body-inline, var(--ds-space-3)) var(--ds-space-3);
  border-bottom: 1px solid var(--ds-line);
  background: var(--ds-card-soft);
}
.origin--inline .origin-sum { position: static; margin: 0; padding: var(--ds-space-3); border-bottom: 0; border-radius: var(--ds-radius); }
.origin-sum__total { display: flex; flex-wrap: wrap; align-items: baseline; gap: var(--ds-space-2); margin: 0; }
.origin-sum__total strong { font-size: var(--ds-fs-stat); font-weight: var(--ds-weight-strong); font-variant-numeric: tabular-nums; }
.origin-sum__total span { color: var(--ds-secondary); }
.origin-sum__total small { margin-left: auto; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.origin-sum__eq { margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); font-variant-numeric: tabular-nums; line-height: 1.6; }
.origin-sum__pieces { display: grid; gap: var(--ds-space-1); margin: 0; padding: 0; list-style: none; font-size: var(--ds-fs-caption); font-variant-numeric: tabular-nums; }
.origin-sum__pieces li { display: flex; justify-content: space-between; gap: var(--ds-space-3); }
.origin-sum__pieces li > :first-child { color: var(--ds-secondary); }
.origin-sum__pieces li > :last-child { text-align: right; }

/* 二、按业务动作小计：一行一个动作，左边动作、右边小计 */
.origin-groups ul { display: grid; gap: 0; margin: 0; padding: 0; list-style: none; }
.origin-groups li { display: flex; justify-content: space-between; align-items: baseline; gap: var(--ds-space-3); padding: var(--ds-space-2) 0; border-bottom: 1px solid var(--ds-line); font-size: var(--ds-fs-caption); }
.origin-groups li:last-child { border-bottom: 0; }

/* 逐笔明细。 */
.origin-lines { display: grid; gap: var(--ds-space-1); }
.origin-lines__head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: var(--ds-space-2); }
.origin-lines__head h3 { margin: 0; font-size: var(--ds-fs-body); }
.origin-lines__base { margin: 0; padding: var(--ds-space-2) var(--ds-space-3); border-radius: var(--ds-radius); background: var(--ds-card-soft); font-size: var(--ds-fs-caption); }
.origin-lines ol { display: grid; gap: 0; margin: 0; padding: 0; list-style: none; }
.origin-lines li { padding: var(--ds-space-2) 0; border-bottom: 1px solid var(--ds-line); }
.origin-lines li:last-child { border-bottom: 0; }
.origin-lines__row { display: flex; justify-content: space-between; align-items: baseline; gap: var(--ds-space-3); font-size: var(--ds-fs-caption); line-height: 1.6; }
.origin-lines__what { min-width: 0; overflow-wrap: anywhere; }
.origin-lines__balance { flex-wrap: wrap; justify-content: flex-end; gap: 0 var(--ds-space-2); }

.origin-note { margin: 0; padding: var(--ds-space-2) var(--ds-space-3); border-radius: var(--ds-radius); background: var(--ds-warn-bg); color: var(--ds-warn); font-size: var(--ds-fs-caption); }
.origin-lines__amounts { display: flex; flex-wrap: wrap; gap: 0 var(--ds-space-1); font-variant-numeric: tabular-nums; }
.origin-lines__amounts > span { white-space: nowrap; }
.origin-lines__more { display: flex; justify-content: center; padding-top: var(--ds-space-2); }
</style>
