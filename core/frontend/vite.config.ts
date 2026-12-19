import { execSync } from 'node:child_process'
import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs'
import { extname, join, relative } from 'node:path'
import { fileURLToPath, URL } from 'node:url'

import { defineConfig, loadEnv, type Plugin } from 'vite'
import vue from '@vitejs/plugin-vue'
import frappeui from 'frappe-ui/vite'
import vueDevTools from 'vite-plugin-vue-devtools'
import { fileViewerRenderers } from '@file-viewer/vite-plugin'
import { collectEntryShellAssets } from '../shared-frontend/src/pwaShellAssets'

const repoRoot = fileURLToPath(new URL('..', import.meta.url))
// 本构建的企业层（构建开关 BIZHUB_DESKTOP_PROFILE，未指定时自动选用 src/customer/ 下唯一企业目录）：
// generic = 不带任何企业层的最小外壳，只用来验证通用底座，不发布。
function resolveDesktopProfile(): { name: string; desktop: string; shared: string } {
  const explicit = process.env.BIZHUB_DESKTOP_PROFILE?.trim()
  if (explicit === 'generic') {
    return { name: 'generic', desktop: './src/profiles/generic', shared: '../shared-frontend/src/profiles/generic' }
  }
  let profileName = explicit || ''
  if (!profileName) {
    const customerRoot = fileURLToPath(new URL('./src/customer', import.meta.url))
    const entries = existsSync(customerRoot)
      ? readdirSync(customerRoot, { withFileTypes: true }).filter((entry) => entry.isDirectory()).map((entry) => entry.name).sort()
      : []
    if (entries.length === 1) profileName = entries[0]!
    else if (entries.length === 0) return { name: 'generic', desktop: './src/profiles/generic', shared: '../shared-frontend/src/profiles/generic' }
    else throw new Error(`multiple customer profiles found (${entries.join(', ')}); set BIZHUB_DESKTOP_PROFILE`)
  }
  const desktop = `./src/customer/${profileName}`
  const shared = `../shared-frontend/src/customer/${profileName}`
  if (!existsSync(fileURLToPath(new URL(desktop, import.meta.url)))) {
    throw new Error(`unknown BIZHUB_DESKTOP_PROFILE: ${profileName}`)
  }
  return { name: profileName, desktop, shared }
}
const activeDesktopProfile = resolveDesktopProfile()
const desktopProfileDir = activeDesktopProfile.desktop

const STATIC_MIME_TYPES: Record<string, string> = {
  '.html': 'text/html; charset=utf-8',
  '.txt': 'text/plain; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.webp': 'image/webp',
  '.ico': 'image/x-icon',
  '.woff2': 'font/woff2',
}

function collectFilesRecursive(dir: string, root: string = dir): string[] {
  if (!existsSync(dir)) return []
  const files: string[] = []
  for (const entry of readdirSync(dir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
    const fullPath = join(dir, entry.name)
    if (entry.isDirectory()) files.push(...collectFilesRecursive(fullPath, root))
    else if (entry.isFile()) files.push(relative(root, fullPath).replace(/\\/g, '/'))
  }
  return files
}

function profilePublicAssetsPlugin(): Plugin {
  const publicRoot = fileURLToPath(new URL(`${desktopProfileDir}/public`, import.meta.url))
  return {
    name: 'bizhub-profile-public-assets',
    configureServer(server) {
      if (!existsSync(publicRoot)) return
      server.middlewares.use((request, response, next) => {
        const requestPath = decodeURIComponent(String(request.url || '').split('?', 1)[0] || '')
        const base = server.config.base || '/'
        if (!requestPath.startsWith(base)) {
          next()
          return
        }
        const rel = requestPath.slice(base.length).replace(/^\/+/, '')
        if (!rel || rel.includes('..')) {
          next()
          return
        }
        let target = join(publicRoot, rel)
        if (existsSync(target) && statSync(target).isDirectory()) target = join(target, 'index.html')
        if (!existsSync(target) || !statSync(target).isFile()) {
          next()
          return
        }
        response.statusCode = 200
        const mime = STATIC_MIME_TYPES[extname(target).toLowerCase()]
        if (mime) response.setHeader('Content-Type', mime)
        response.end(readFileSync(target))
      })
    },
    generateBundle() {
      for (const rel of collectFilesRecursive(publicRoot)) {
        this.emitFile({
          type: 'asset',
          fileName: rel,
          source: readFileSync(join(publicRoot, rel)),
        })
      }
    },
  }
}

function gitValue(command: string): string | null {
  try {
    return execSync(command, { cwd: repoRoot, stdio: ['ignore', 'pipe', 'ignore'] })
      .toString()
      .trim()
  } catch {
    return null
  }
}

function versionManifestPlugin(): Plugin {
  return {
    name: 'version-manifest',
    generateBundle() {
      const commit = gitValue('git rev-parse HEAD')
      const shortCommit = gitValue('git rev-parse --short HEAD')
      const branch = gitValue('git rev-parse --abbrev-ref HEAD')
      const isDirty = !!gitValue('git status --porcelain')

      this.emitFile({
        type: 'asset',
        fileName: 'version.json',
        source: JSON.stringify(
          {
            app: 'bizhub-frontend',
            buildTime: new Date().toISOString(),
            git: {
              commit,
              shortCommit,
              branch,
              dirty: isDirty,
            },
          },
          null,
          2,
        ),
      })
    },
  }
}

function pwaShellPlugin(): Plugin {
  const manifest = {
    id: '/app/',
    name: 'BizHub BOS',
    short_name: 'BizHub BOS',
    description: displayText('app.description'),
    lang: 'zh-CN',
    start_url: '/app/',
    scope: '/app/',
    display: 'standalone',
    background_color: '#f8f9fa',
    theme_color: '#f8f9fa',
    icons: [
      { src: 'pwa-192.png', sizes: '192x192', type: 'image/png' },
      { src: 'pwa-512.png', sizes: '512x512', type: 'image/png' },
      { src: 'pwa-512-maskable.png', sizes: '512x512', type: 'image/png', purpose: 'maskable' },
    ],
  }

  return {
    name: 'bizhub-pwa-shell',
    configureServer(server) {
      server.middlewares.use((request, response, next) => {
        const requestPath = String(request.url || '').split('?', 1)[0]
        if (requestPath === `${server.config.base}manifest.webmanifest`) {
          response.statusCode = 200
          response.setHeader('Content-Type', 'application/manifest+json; charset=utf-8')
          response.end(JSON.stringify(manifest, null, 2))
          return
        }
        if (requestPath === `${server.config.base}sw.js`) {
          response.statusCode = 200
          response.setHeader('Content-Type', 'application/javascript; charset=utf-8')
          response.end("self.addEventListener('install', () => self.skipWaiting());\nself.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));\n")
          return
        }
        next()
      })
    },
    generateBundle(_options, bundle) {
      const buildId = `${gitValue('git rev-parse --short HEAD') || 'local'}-${Date.now()}`
      const shellAssets = collectEntryShellAssets(bundle, '/app/')

      for (const asset of [
        '/app/',
        '/app/favicon.svg',
        '/app/favicon.ico',
        '/app/apple-touch-icon.png',
        '/app/pwa-192.png',
        '/app/pwa-512.png',
        '/app/pwa-512-maskable.png',
      ]) shellAssets.add(asset)
      const precacheUrls = [...shellAssets].sort()
      const serviceWorker = `
const CACHE_NAME = ${JSON.stringify(`bizhub-shell-${buildId}`)};
const PRECACHE_URLS = ${JSON.stringify(precacheUrls)};
const IMMUTABLE_ASSET_PATH = /^\\/app\\/assets\\/.+\\.(?:js|css|woff2?|png|jpe?g|webp|svg)$/;
const NETWORK_ONLY_PATHS = [
  /^\\/api(?:-read)?(?:\\/|$)/,
  /^\\/health(?:\\/|$)/,
  /^\\/app\\/llms\\.txt$/,
  /^\\/app\\/(?:version|feature-flags)\\.json$/,
  /^\\/app\\/(?:manifest\\.webmanifest|sw\\.js)$/,
];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE_NAME).then((cache) => cache.addAll(PRECACHE_URLS)));
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((names) => Promise.all(names.filter((name) => name.startsWith('bizhub-shell-') && name !== CACHE_NAME).map((name) => caches.delete(name))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener('message', (event) => {
  if (event.data?.type === 'SKIP_WAITING') self.skipWaiting();
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin || NETWORK_ONLY_PATHS.some((pattern) => pattern.test(url.pathname))) return;

  if (request.mode === 'navigate' && url.pathname.startsWith('/app/')) {
    event.respondWith(
      fetch(request).catch(async () => {
        const cache = await caches.open(CACHE_NAME);
        return (await cache.match('/app/index.html')) || (await cache.match('/app/')) || Response.error();
      }),
    );
    return;
  }

  if (PRECACHE_URLS.includes(url.pathname)) {
    event.respondWith(
      caches.open(CACHE_NAME)
        .then((cache) => cache.match(url.pathname, { ignoreSearch: true }))
        .then((cached) => cached || fetch(request)),
    );
    return;
  }

  if (IMMUTABLE_ASSET_PATH.test(url.pathname)) {
    event.respondWith(
      caches.open(CACHE_NAME).then(async (cache) => {
        const cached = await cache.match(request, { ignoreSearch: true });
        if (cached) return cached;
        const response = await fetch(request);
        if (response.ok) await cache.put(request, response.clone());
        return response;
      }),
    );
  }
});
`

      this.emitFile({
        type: 'asset',
        fileName: 'manifest.webmanifest',
        source: JSON.stringify(manifest, null, 2),
      })
      this.emitFile({ type: 'asset', fileName: 'sw.js', source: serviceWorker.trimStart() })
    },
  }
}

// 显示名（通用说法＋企业层覆盖，见 src/i18n.ts）：页面脚本跑起来之前就要用的那几句，构建时按同一份文字填进去。
type DisplayMessages = { [key: string]: string | DisplayMessages }
function readMessages(path: string): DisplayMessages {
  return JSON.parse(readFileSync(fileURLToPath(new URL(path, import.meta.url)), 'utf8')) as DisplayMessages
}
function displayText(key: string): string {
  const pick = (messages: DisplayMessages) => key.split('.').reduce<string | DisplayMessages | undefined>(
    (node, part) => (node && typeof node === 'object' ? node[part] : undefined), messages)
  const value = pick(readMessages(`${desktopProfileDir}/locales/zh-CN.json`)) ?? pick(readMessages('./src/locales/zh-CN.json'))
  if (typeof value !== 'string') throw new Error(`missing display text: ${key}`)
  return value
}

function displayTextPlugin(): Plugin {
  return {
    name: 'bizhub-display-text',
    transformIndexHtml: (html) => html
      .replace('%BIZHUB_TITLE%', displayText('app.title'))
      .replace('%BIZHUB_BOOT_TEXT%', displayText('app.bootText')),
  }
}

function businessManualChunk(id: string): string | undefined {
  const normalized = id.replace(/\\/g, '/')
  if (!normalized.includes('/node_modules/')) return undefined
  if (
    normalized.includes('/node_modules/vue/')
    || normalized.includes('/node_modules/@vue/')
    || normalized.includes('/node_modules/vue-router/')
  ) return 'vendor-vue'
  if (normalized.includes('/node_modules/vue-echarts/')) return 'vendor-echarts-vue'
  if (normalized.includes('/node_modules/echarts/charts/')) return 'vendor-echarts-charts'
  if (normalized.includes('/node_modules/echarts/components/')) return 'vendor-echarts-components'
  if (normalized.includes('/node_modules/echarts/renderers/')) return 'vendor-echarts-renderers'
  if (normalized.includes('/node_modules/echarts/core')) return 'vendor-echarts-core'
  if (normalized.includes('/node_modules/echarts/')) return 'vendor-echarts-core'
  if (normalized.includes('/node_modules/zrender/')) return 'vendor-zrender'
  return undefined
}

// https://vite.dev/config/
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const proxyTarget = env.VITE_DEV_PROXY_TARGET || 'http://127.0.0.1:8000'
  // 本机开发时 ERPNext 那几条路径转给 ERPNext（正式环境由门口网关在同一个网址上转）；不配就不转。
  const erpnextTarget = env.VITE_ERPNEXT_PROXY_TARGET
  const erpnextProxy = erpnextTarget
    ? Object.fromEntries(['/api/method', '/api/resource', '/api/v2', '/files', '/private/files'].map((path) => [path, {
        target: erpnextTarget,
        changeOrigin: true,
        // ERPNext 按访问的站点名认站点。
        ...(env.VITE_ERPNEXT_SITE ? { headers: { Host: env.VITE_ERPNEXT_SITE } } : {}),
      }]))
    : {}
  const enableVueDevTools = env.VITE_ENABLE_VUE_DEVTOOLS === '1'
  const testRoot = process.env.BIZHUB_TEST_ROOT?.trim()

  return {
    base: '/app/',
    cacheDir: testRoot ? `${testRoot}/frontend-vite-cache` : '.bizhub-test-cache/vite',
    plugins: [
      vue(),
      // 页面直读 ERPNext 用 frappe-ui 的取数（useList / useDoc / useCall）。只要它把 `from 'frappe-ui'` 解析到声明处的那一份，
      // 不用它的开发代理、页面启动数据和打包设定：桌面版仍是 /app/ 下自己的页面，界面仍用老桌面版自己的组件。
      frappeui({ frappeProxy: false, jinjaBootData: false, buildConfig: false }),
      fileViewerRenderers({ formats: ['pdf', 'docx', 'doc', 'xlsx', 'xls'], inject: false, copyAssets: { mode: 'both', publicDir: testRoot ? `${testRoot}/frontend-viewer-assets` : '.bizhub-test-cache/viewer-assets' } }),
      ...(enableVueDevTools ? [vueDevTools()] : []),
      pwaShellPlugin(),
      profilePublicAssetsPlugin(),
      displayTextPlugin(),
      versionManifestPlugin(),
    ],
    // vue-i18n 只用组合式写法，不带老写法和生产调试工具。
    define: {
      __VUE_I18N_FULL_INSTALL__: true, __VUE_I18N_LEGACY_API__: false, __INTLIFY_PROD_DEVTOOLS__: false,
      // 和 version.json 的 git.commit 同一个值：页面据此知道线上是不是换了版本（见 pwaLifecycle 的空闲换新版）。
      // 本机开发不比（mode 不是 production 时为 null）。
      __BIZHUB_BUILD_COMMIT__: JSON.stringify(mode === 'production' ? gitValue('git rev-parse HEAD') : null),
    },
    // The legacy Word parser is loaded dynamically; prebundle it before opening a document.
    optimizeDeps: { include: ['@file-viewer/doc'] },
    resolve: {
      alias: {
        '@': fileURLToPath(new URL('./src', import.meta.url)),
        '@bizhub-shared': fileURLToPath(new URL('../shared-frontend/src', import.meta.url)),
        // 本构建的客户 profile 前端配置；通用外壳只经这个出口取客户内容。
        '@bizhub-profile': fileURLToPath(new URL(activeDesktopProfile.shared, import.meta.url)),
        // 本构建的电脑端企业定制层：企业自己的页面路由、权限和落地顺序只经这个出口取。
        '@bizhub-desktop-profile': fileURLToPath(new URL(desktopProfileDir, import.meta.url)),
        '@file-viewer': fileURLToPath(new URL('./node_modules/@file-viewer', import.meta.url)),
      },
      // shared-frontend 里的组件也用图标库：按本应用的依赖解析，两端各用自己锁定的版本。
      dedupe: ['@lucide/vue'],
    },
    server: {
      // The file viewer copies its assets into .bizhub-test-cache on every dev start; watching them floods HMR.
      watch: { ignored: ['**/.bizhub-test-cache/**'] },
      proxy: {
        // 放在 '/api' 前面：更具体的路径先匹配。
        ...erpnextProxy,
        '/api-read': {
          target: proxyTarget,
          changeOrigin: true,
        },
        '/api': {
          target: proxyTarget,
          changeOrigin: true,
        },
        '/health': {
          target: proxyTarget,
          changeOrigin: true,
        },
      },
    },
    build: {
      outDir: testRoot ? `${testRoot}/frontend-dist` : 'dist',
      rollupOptions: {
        output: {
          manualChunks: businessManualChunk,
        },
      },
    },
  }
})
