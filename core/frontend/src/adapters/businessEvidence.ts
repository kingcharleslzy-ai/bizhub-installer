import { MESSAGE_SOURCE_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import type { ProtectedMediaLoader } from '@bizhub-shared/composables/useProtectedMedia'
import type { BusinessEvidenceItem } from '@bizhub-shared/types/business-detail'
import { fetchAuthenticatedMediaResponse, getMessageImageUrl } from '../api'
import { formatSourceTraceLabel } from '../utils/businessText'

function isWechatImageSource(source: string) {
  return /\/api\/wechat\/messages\/\d+\/image(?:[?#]|$)/.test(source)
}

function originalWechatImageSource(source: string) {
  if (!isWechatImageSource(source) || /[?&]original=true(?:&|$)/.test(source)) return source
  return `${source}${source.includes('?') ? '&' : '?'}original=true`
}

export const managementProtectedMediaLoader: ProtectedMediaLoader = async (source, options) => {
  const response = await fetchAuthenticatedMediaResponse(source, options.signal)
  return {
    blob: await response.blob(),
    previewResized: isWechatImageSource(source) && !options.original,
    originalDownloadOnly: response.headers.get('x-bizhub-original-media-policy') === 'download',
  }
}

export function sourceTraceEvidence(trace: any, options?: { title?: string }): BusinessEvidenceItem[] {
  const messageId = Number(trace?.image_message_id || 0)
  if (!trace?.has_image || !messageId) return []
  const previewSource = getMessageImageUrl(messageId)
  return [{
    key: `wechat-${messageId}`,
    title: options?.title || '原图',
    alt: options?.title || '微信群原图',
    meta: formatSourceTraceLabel(trace),
    previewSource,
    originalSource: getMessageImageUrl(messageId, undefined, { original: true }),
  }]
}

export function mediaUrlEvidence(images: string[]): BusinessEvidenceItem[] {
  return images.filter(Boolean).map((source, index) => ({
    key: `media-${index}-${source}`,
    title: `图片 ${index + 1}`,
    alt: `预览图片 ${index + 1}`,
    previewSource: source,
    originalSource: originalWechatImageSource(source),
  }))
}

export function mailEvidenceItems(items: any[]): BusinessEvidenceItem[] {
  const path = MESSAGE_SOURCE_CONFIG.mail.evidencePath
  if (!path) return []
  return (items || []).filter((item) => item?.evidence_id).map((item, index) => {
    const source = `${path}/${encodeURIComponent(String(item.evidence_id))}/image`
    return {
      key: String(item.evidence_id),
      title: String(item.source_file_name || item.label || `证据 ${index + 1}`),
      alt: String(item.source_file_name || item.label || MESSAGE_SOURCE_CONFIG.mail.imageLabel),
      meta: String(item.label || '').trim(),
      previewSource: source,
      originalSource: source,
      previewAsImage: Boolean(String(item.image_rel_path || '').trim()),
    }
  })
}
