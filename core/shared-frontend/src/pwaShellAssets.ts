type BundleChunk = {
  type: 'chunk'
  isEntry?: boolean
  imports?: string[]
  viteMetadata?: {
    importedCss?: Set<string>
    importedAssets?: Set<string>
  }
}

type BundleAsset = {
  type: 'asset'
}

type BundleOutput = BundleChunk | BundleAsset

export function collectEntryShellAssets(
  bundle: Record<string, BundleOutput>,
  basePath: string,
): Set<string> {
  const base = basePath.endsWith('/') ? basePath : `${basePath}/`
  const shellAssets = new Set<string>()
  if (bundle['index.html']) shellAssets.add(`${base}index.html`)

  const chunkQueue = Object.entries(bundle)
    .filter(([, output]) => output.type === 'chunk' && output.isEntry)
    .map(([fileName]) => fileName)
  const visitedChunks = new Set<string>()
  while (chunkQueue.length) {
    const fileName = chunkQueue.shift()
    if (!fileName || visitedChunks.has(fileName)) continue
    visitedChunks.add(fileName)
    const output = bundle[fileName]
    if (!output || output.type !== 'chunk') continue
    shellAssets.add(`${base}${fileName}`)
    chunkQueue.push(...(output.imports || []))
    for (const cssFile of output.viteMetadata?.importedCss || []) {
      shellAssets.add(`${base}${cssFile}`)
    }
    for (const assetFile of output.viteMetadata?.importedAssets || []) {
      shellAssets.add(`${base}${assetFile}`)
    }
  }

  return shellAssets
}
