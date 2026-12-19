// 录入页的快速预填（事项 #225，方案 FINAL-PLAN 3.2、3.4）：拍照、按住说、贴文字、数电票、表格 → 后端 /api/entry/prefill。
// 电脑录入工作台和手机“记一笔”共用；怎么把结果填进格子由页面自己定（只填人没改过的格子）。
// 降级：没配模型就不出拍照识别、按住说、贴文字的入口（数电票、表格不靠模型照常能预填）；语音不通“按住说”不出、照常打字；
// 超时或识别不了只轻提示一句，表单照常手填。
import { computed, ref } from 'vue'
import { entryError } from '@/api'
import { useHoldToTalk } from '@/composables/useHoldToTalk'
import { entryPrefill, isZeroModelFile, type EntryBootFull, type PrefillResult } from '@/erpnext/entry'

export type PrefillScene = 'sales_order' | 'purchase_order' | 'expense'

export function useEntryPrefill(options: {
  boot: () => EntryBootFull | null
  /** 当前页签能不能预填（发货、收货页签不预填，回 null）。 */
  scene: () => PrefillScene | null
  apply: (result: PrefillResult) => void
  /** 没模型时，说的话交给页面（报销填进事由、订单放进贴文字框）。 */
  onVoiceText?: (text: string) => void
}) {
  const busy = ref(false)
  const note = ref('')
  const heard = ref('')
  const canModel = computed(() => Boolean(options.boot()?.prefill?.model) && Boolean(options.scene()))
  const canVoice = computed(() => Boolean(options.boot()?.voice) && Boolean(options.scene()))

  async function run(input: { text?: string; file?: Blob; name?: string }) {
    const scene = options.scene()
    if (!scene || busy.value) return
    busy.value = true
    note.value = '正在预填…'
    try {
      const result = await entryPrefill(scene, input)
      if (result.status !== 'ok') {
        note.value = result.message || '暂时只能手填'
        return
      }
      options.apply(result)
      const doubtful = (result.lines || []).filter(line => line.state !== 'green').length
        + (result.party && (result.party.state === 'yellow' || result.party.state === 'red') ? 1 : 0)
      note.value = doubtful ? `已预填，${doubtful} 处要核对` : '已预填'
    } catch (error) {
      note.value = entryError(error).message
    } finally {
      busy.value = false
    }
  }

  /** 选了文件或拍了照：票据、表格总是预填；照片只在有模型时识别（没模型就只当原件挂单）。 */
  function fromFile(blob: Blob, name: string) {
    if (isZeroModelFile(name) || (blob.type.startsWith('image/') && canModel.value)) return run({ file: blob, name })
    return Promise.resolve()
  }
  function fromText(text: string) {
    const clean = text.trim()
    if (!clean) return Promise.resolve()
    if (!canModel.value) {
      options.onVoiceText?.(clean)
      return Promise.resolve()
    }
    return run({ text: clean })
  }

  const voice = useHoldToTalk({
    available: () => canVoice.value,
    onPartial: text => { heard.value = text },
    onFinal: text => { heard.value = ''; void fromText(text) },
    onReset: () => { heard.value = '' },
    context: () => ({ pageTitle: '录入' }),
  })

  return { busy, note, heard, canModel, canVoice, voice, fromFile, fromText }
}
