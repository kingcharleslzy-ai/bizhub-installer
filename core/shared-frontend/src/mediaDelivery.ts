/** Consume the server's media decision. Missing policy (including old caches)
 * cannot authorize a top-level Blob document. Filenames never change Blob MIME.
 */
export function openDeliveredMediaBlob(
  blob: Blob,
  policy: string | null | undefined,
  disposition: string | null | undefined,
  popup: Window | null,
  fallbackFilename = 'attachment',
  nativeMediaType?: string | null,
): void {
  if (popup) popup.opener = null
  const objectUrl = URL.createObjectURL(blob)
  const type = blob.type.split(';')[0]?.trim().toLowerCase() || ''
  // The server alone authorizes supported formats. Reject active/generic types
  // even if a malformed response claims native delivery.
  const rejected = !type || /(?:html|xml|javascript|ecmascript|octet-stream)/i.test(type)
  if (policy === 'native' && nativeMediaType === type && !rejected) {
    if (popup) popup.location.href = objectUrl
    else window.open(objectUrl, '_blank', 'noopener')
  } else {
    popup?.close()
    const link = document.createElement('a')
    link.href = objectUrl
    const encoded = disposition?.match(/filename\*=UTF-8''([^;]+)/i)?.[1]
    const plain = disposition?.match(/filename="([^"]+)"/i)?.[1]
    let filename = plain || fallbackFilename
    if (encoded) {
      try { filename = decodeURIComponent(encoded) } catch { /* use the plain fallback */ }
    }
    link.download = filename
    document.body.appendChild(link)
    link.click()
    link.remove()
  }
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000)
}

export interface DocumentFile {
  name: string
  file_name: string
  file_url: string
  attached_to_name?: string
  file_size?: number
}

const fileViews = {
  photos: { orderBy: 'creation asc, name asc', limit: 100, index: false },
  inventory: { orderBy: 'creation asc', limit: 50, index: false },
  sales: { orderBy: 'creation desc, name desc', limit: 500, index: true },
  customer: { orderBy: 'creation asc', limit: 200, index: false },
  procurement: { orderBy: 'creation desc, name desc', limit: 100, index: true },
  web: { orderBy: 'creation asc', limit: 50, index: false },
} as const
export type DocumentFileView = keyof typeof fileViews

export function documentFileOptions<Name extends string | undefined>(doctype: string, name: Name, view: DocumentFileView) {
  const { orderBy, limit, index } = fileViews[view]
  const single = !index || Boolean(name)
  const fields: (keyof DocumentFile)[] = ['name', 'file_name', 'file_url']
  if (index) fields.push('attached_to_name')
  if (view === 'web') fields.push('file_size')
  return {
    doctype: 'File',
    fields,
    filters: { attached_to_doctype: doctype, ...(single ? { attached_to_name: name } : {}),
      ...(view === 'customer' ? { is_folder: 0 } : {}) },
    orderBy,
    limit: view === 'procurement' && !name ? 2000 : limit,
    immediate: view === 'customer' ? false : undefined,
    cacheKey: view === 'customer' ? ['desktop-sales-files', doctype, name]
      : view === 'web' ? ['bizhub-attachments', doctype, name]
        : ['desktop-document-files', view, doctype, name],
  }
}
