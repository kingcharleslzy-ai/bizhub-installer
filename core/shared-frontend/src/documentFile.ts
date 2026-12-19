// 原件的媒体类型 → 扩展名。机器名附件常被显示成无后缀的“附件”，预览和保存都靠这里补回后缀。
const MIME_EXTENSIONS: Record<string, string> = {
  'application/pdf': 'pdf',
  'application/msword': 'doc',
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'docx',
  'application/vnd.oasis.opendocument.text': 'odt',
  'application/vnd.ms-excel': 'xls',
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': 'xlsx',
  'application/vnd.ms-excel.sheet.macroenabled.12': 'xlsm',
  'application/vnd.oasis.opendocument.spreadsheet': 'ods',
  'text/csv': 'csv',
  'text/tab-separated-values': 'tsv',
  'text/plain': 'txt',
  'text/markdown': 'md',
  'application/zip': 'zip',
  'application/x-zip-compressed': 'zip',
  'application/x-rar-compressed': 'rar',
  'application/x-7z-compressed': '7z',
  'image/gif': 'gif', 'image/bmp': 'bmp', 'image/tiff': 'tiff',
  'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp', 'image/svg+xml': 'svg',
}

const EXTENSION = /\.([a-z0-9]{2,5})$/i

export function mimeExtension(mimeType: string): string {
  return MIME_EXTENSIONS[mimeType.split(';')[0]?.trim().toLowerCase() || ''] || ''
}

export function titleExtension(title: string): string {
  return title.match(EXTENSION)?.[1]?.toLowerCase() || ''
}

/** 预览用：以实际媒体类型为准（抽出来的图片可能还带着原表格的标题）。 */
export function previewFilename(title: string, mimeType: string): string {
  const extension = mimeExtension(mimeType)
  if (extension) return `${title.replace(EXTENSION, '')}.${extension}`
  return EXTENSION.test(title) ? title : `${title}.bin`
}

/** 保存用：标题带后缀就原样保留；标题是“附件”这类通称时取原件地址里的真实文件名；都没有才按媒体类型补。 */
export function saveFilename(title: string, mimeType: string, source = ''): string {
  if (EXTENSION.test(title)) return title
  let basename = source.split(/[?#]/)[0]?.split('/').pop() || ''
  try { basename = decodeURIComponent(basename) } catch { /* keep the raw name */ }
  if (EXTENSION.test(basename)) return basename
  const extension = mimeExtension(mimeType)
  return extension ? `${title}.${extension}` : title
}
