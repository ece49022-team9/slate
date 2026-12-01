import assert from 'node:assert/strict'
import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs'
import { join } from 'node:path'
import test from 'node:test'
import vm from 'node:vm'
import { extractInvite } from '../src/pwa.ts'
import { renderServiceWorker } from '../vite.config.ts'

const WEB_ROOT = join(import.meta.dirname, '..')
const DIST = join(WEB_ROOT, 'dist')

test('extractInvite handles full URLs, query params, hash fragments, and raw codes', () => {
  assert.equal(extractInvite('https://slate.example/#invite=abc123_XYZ'), 'abc123_XYZ')
  assert.equal(extractInvite('https://slate.example/?invite=q987'), 'q987')
  assert.equal(extractInvite('#invite=hashonly'), 'hashonly')
  assert.equal(extractInvite('  rawToken42  '), 'rawToken42')
  assert.equal(extractInvite('   '), '')
})

test('generated service worker purges stale caches, skips /api, serves shell cache-first, and precaches clean shell', async () => {
  const source = renderServiceWorker('v2hash123456', ['/index.html', '/assets/index-v2.js', '/assets/Setup-v2.js', '/fonts/InterTight-500.woff2'])
  const listeners = new Map()
  const stores = new Map([
    ['slate-shell-old000000000', new Map()],
  ])
  let skipped = false
  let claimed = false
  let networkCalls = 0
  let shellRequest = null
  const precachedRequests = []

  const makeCache = map => ({
    async put(req, res) {
      const key = typeof req === 'string' ? req : new URL(req.url).pathname
      map.set(key, res)
    },
    async match(req) {
      const key = typeof req === 'string' ? req : new URL(req.url).pathname
      return map.get(key)
    },
  })

  class FakeRequest {
    constructor(url, init = {}) {
      this.url = url
      this.cache = init.cache
    }
  }

  const context = {
    URL,
    Request: FakeRequest,
    self: {
      location: { origin: 'https://slate.test' },
      addEventListener(name, fn) { listeners.set(name, fn) },
      skipWaiting() { skipped = true },
      clients: { async claim() { claimed = true } },
    },
    caches: {
      async open(name) {
        if (!stores.has(name)) stores.set(name, new Map())
        return makeCache(stores.get(name))
      },
      async keys() { return [...stores.keys()] },
      async delete(name) { return stores.delete(name) },
      async match(req) {
        const key = typeof req === 'string' ? req : new URL(req.url).pathname
        for (const map of stores.values()) {
          if (map.has(key)) return map.get(key)
        }
        return undefined
      },
    },
    async fetch(req, init) {
      networkCalls += 1
      const url = typeof req === 'string' ? req : req.url
      if (url === '/index.html') shellRequest = init
      else precachedRequests.push({ url, cache: typeof req === 'string' ? undefined : req.cache })
      return { ok: true, status: 200, type: 'basic', url, fromNetwork: true, clone() { return this } }
    },
  }
  vm.runInNewContext(source, context)

  let pending
  listeners.get('install')({ waitUntil(p) { pending = p } })
  await pending
  assert.equal(stores.has('slate-shell-v2hash123456'), true)
  assert.equal(shellRequest?.credentials, 'omit')
  const fontReq = precachedRequests.find(r => r.url === '/fonts/InterTight-500.woff2')
  assert.equal(fontReq?.cache, 'no-cache')

  listeners.get('activate')({ waitUntil(p) { pending = p } })
  await pending
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(stores.has('slate-shell-old000000000'), false)
  assert.equal(claimed, true)
  assert.equal(stores.get('slate-shell-v2hash123456').has('/assets/Setup-v2.js'), true)

  listeners.get('message')({ data: { type: 'SKIP_WAITING' } })
  assert.equal(skipped, true)

  let responded = null
  listeners.get('fetch')({
    request: { method: 'GET', url: 'https://slate.test/api/devices', mode: 'cors' },
    respondWith(p) { responded = p },
  })
  assert.equal(responded, null)

  const callsBeforeNav = networkCalls
  responded = null
  listeners.get('fetch')({
    request: { method: 'GET', url: 'https://slate.test/', mode: 'navigate' },
    respondWith(p) { responded = p },
  })
  const cachedHtml = await responded
  assert.equal(cachedHtml.ok, true)
  assert.equal(networkCalls, callsBeforeNav)

  responded = null
  listeners.get('fetch')({
    request: { method: 'GET', url: 'https://slate.test/assets/index-v2.js', mode: 'no-cors' },
    respondWith(p) { responded = p },
  })
  const cachedAsset = await responded
  assert.equal(cachedAsset.ok, true)
  assert.equal(networkCalls, callsBeforeNav)
})

test('built PWA artifacts include valid manifest, icons, viewport-fit, and precached assets', () => {
  assert.equal(existsSync(join(DIST, 'index.html')), true)
  assert.equal(existsSync(join(DIST, 'manifest.webmanifest')), true)
  assert.equal(existsSync(join(DIST, 'sw.js')), true)

  const html = readFileSync(join(DIST, 'index.html'), 'utf8')
  assert.match(html, /viewport-fit=cover/)
  assert.match(html, /rel="manifest" href="\/manifest\.webmanifest"/)
  assert.match(html, /rel="apple-touch-icon"/)
  assert.match(html, /prefers-color-scheme: dark/)

  const manifest = JSON.parse(readFileSync(join(DIST, 'manifest.webmanifest'), 'utf8'))
  assert.equal(manifest.display, 'standalone')
  assert.equal(manifest.name, 'Slate')
  const purposes = manifest.icons.map(icon => `${icon.sizes}:${icon.purpose}`)
  assert.ok(purposes.includes('192x192:any'))
  assert.ok(purposes.includes('512x512:any'))
  assert.ok(purposes.includes('512x512:maskable'))
  for (const icon of manifest.icons) {
    const file = join(DIST, icon.src.replace(/^\//, ''))
    assert.equal(existsSync(file), true, `Missing icon ${icon.src}`)
    assert.ok(statSync(file).size > 500, `Icon too small: ${icon.src}`)
  }

  const sw = readFileSync(join(DIST, 'sw.js'), 'utf8')
  assert.match(sw, /const CACHE_NAME = "slate-shell-[0-9a-f]{12}"/)
  for (const asset of readdirSync(join(DIST, 'assets'))) {
    if (asset.endsWith('.br') || asset.endsWith('.gz')) continue
    assert.ok(sw.includes(`/assets/${asset}`), `sw.js missing precache entry for /assets/${asset}`)
    if (asset.endsWith('.js')) {
      const code = readFileSync(join(DIST, 'assets', asset), 'utf8')
      assert.doesNotMatch(code, /assets\/[^"']+\.css/, `${asset} references a deleted inlined CSS file`)
    }
  }
})
