export function deskUrl(doctype: string, name?: string, prefix: 'desk' | 'app' = 'desk'): string {
  const slug = doctype.toLowerCase().replace(/ /g, '-')
  return `/${prefix}/${slug}/${encodeURIComponent(prefix === 'app' ? name ?? 'new' : name || 'new')}`
}
