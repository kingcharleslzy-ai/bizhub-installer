#!/usr/bin/env node

import fs from 'node:fs'
import http from 'node:http'
import https from 'node:https'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const scriptDir = path.dirname(fileURLToPath(import.meta.url))
const frontendRoot = path.resolve(scriptDir, '..')
const distRoot = path.join(frontendRoot, 'dist')

const host = process.env.BIZHUB_PWA_HOST || '127.0.0.1'
const port = Number(process.env.BIZHUB_PWA_PORT || '5245')
const proxyTarget = new URL(process.env.BIZHUB_LIVE_API_TARGET || 'http://127.0.0.1:8000')

const contentTypes = new Map([
  ['.html', 'text/html; charset=utf-8'],
  ['.js', 'text/javascript; charset=utf-8'],
  ['.css', 'text/css; charset=utf-8'],
  ['.json', 'application/json; charset=utf-8'],
  ['.webmanifest', 'application/manifest+json; charset=utf-8'],
  ['.png', 'image/png'],
  ['.ico', 'image/x-icon'],
  ['.svg', 'image/svg+xml'],
  ['.txt', 'text/plain; charset=utf-8'],
])

function send(res, status, body, headers = {}) {
  res.writeHead(status, headers)
  res.end(body)
}

function proxyRequest(req, res) {
  const target = new URL(req.url || '/', proxyTarget)
  const client = target.protocol === 'https:' ? https : http
  const headers = { ...req.headers, host: target.host }
  delete headers['accept-encoding']

  const upstream = client.request(
    target,
    {
      method: req.method,
      headers,
    },
    (upstreamRes) => {
      const responseHeaders = { ...upstreamRes.headers }
      delete responseHeaders['content-encoding']
      res.writeHead(upstreamRes.statusCode || 502, responseHeaders)
      upstreamRes.pipe(res)
    },
  )

  upstream.on('error', (error) => {
    send(res, 502, JSON.stringify({ detail: 'proxy_failed', message: error.message }), {
      'content-type': 'application/json; charset=utf-8',
    })
  })

  req.pipe(upstream)
}

function staticPath(urlPath) {
  const relative = decodeURIComponent(urlPath.replace(/^\/app\/?/, ''))
  if (!relative || relative.endsWith('/')) return path.join(distRoot, 'index.html')
  return path.join(distRoot, relative)
}

function serveStatic(req, res) {
  const url = new URL(req.url || '/', `http://${host}:${port}`)
  if (url.pathname === '/') {
    res.writeHead(302, { location: '/app/growth' })
    res.end()
    return
  }

  if (!url.pathname.startsWith('/app')) {
    send(res, 404, 'not found', { 'content-type': 'text/plain; charset=utf-8' })
    return
  }

  let filePath = staticPath(url.pathname)
  if (!filePath.startsWith(distRoot) || !fs.existsSync(filePath) || fs.statSync(filePath).isDirectory()) {
    filePath = path.join(distRoot, 'index.html')
  }

  const ext = path.extname(filePath)
  const headers = {
    'content-type': contentTypes.get(ext) || 'application/octet-stream',
  }
  if (path.basename(filePath) === 'sw.js') {
    headers['service-worker-allowed'] = '/app/'
    headers['cache-control'] = 'no-cache'
  }
  if (path.basename(filePath) === 'index.html') headers['cache-control'] = 'no-cache'

  fs.createReadStream(filePath)
    .on('error', () => send(res, 500, 'read failed', { 'content-type': 'text/plain; charset=utf-8' }))
    .pipe(res.writeHead(200, headers))
}

if (!fs.existsSync(path.join(distRoot, 'index.html'))) {
  console.error('[bizhub-pwa-live] dist is missing; run npm run build-only first.')
  process.exit(1)
}

const server = http.createServer((req, res) => {
  const url = new URL(req.url || '/', `http://${host}:${port}`)
  if (/^\/(?:api|api-read|health)(?:\/|$)/.test(url.pathname)) {
    proxyRequest(req, res)
    return
  }
  serveStatic(req, res)
})

server.listen(port, host, () => {
  console.log(`[bizhub-pwa-live] http://${host}:${port}/app/growth -> ${proxyTarget.origin}`)
})
