import { createHash } from 'node:crypto'
import { readdirSync, readFileSync, statSync, writeFileSync } from 'node:fs'
import { join, relative } from 'node:path'
import { brotliCompressSync, constants, gzipSync } from 'node:zlib'
import react from '@vitejs/plugin-react'
import { defineConfig, type Plugin } from 'vite'

const COMPRESSIBLE = new Set(['.js', '.css', '.html', '.svg', '.webmanifest', '.json'])

function walk(dir: string, base: string): string[] {
  const out: string[] = []
  for (const name of readdirSync(dir)) {
    const full = join(dir, name)
    if (statSync(full).isDirectory()) out.push(...walk(full, base))
    else out.push(`/${relative(base, full).replaceAll('\\', '/')}`)
  }
  return out.sort()
}

function inlineCss(): Plugin {
  return {
    name: 'slate-inline-css',
    apply: 'build',
    enforce: 'post',
    generateBundle(_, bundle) {
      const htmlAsset = bundle['index.html']
      if (!htmlAsset || htmlAsset.type !== 'asset' || typeof htmlAsset.source !== 'string') return
      let html = htmlAsset.source
      const removed: string[] = []
      for (const [fileName, item] of Object.entries(bundle)) {
        if (item.type !== 'asset' || !fileName.endsWith('.css') || typeof item.source !== 'string') continue
        const tag = new RegExp(`<link[^>]+href="/${fileName.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}"[^>]*>`)
        if (tag.test(html)) {
          html = html.replace(tag, `<style>${item.source.trim()}</style>`)
          delete bundle[fileName]
          removed.push(fileName)
        }
      }
      if (removed.length > 0) {
        for (const item of Object.values(bundle)) {
          if (item.type !== 'chunk') continue
          for (const cssFile of removed) {
            item.code = item.code.replaceAll(JSON.stringify(cssFile), '""')
          }
        }
      }
      htmlAsset.source = html
    },
  }
}

function precompress(): Plugin {
  return {
    name: 'slate-precompress',
    apply: 'build',
    closeBundle() {
      const dist = join(import.meta.dirname, 'dist')
      for (const rel of walk(dist, dist)) {
        const ext = rel.slice(rel.lastIndexOf('.'))
        if (!COMPRESSIBLE.has(ext)) continue
        const full = join(dist, rel.slice(1))
        const raw = readFileSync(full)
        if (raw.length < 256) continue
        const br = brotliCompressSync(raw, {
          params: {
            [constants.BROTLI_PARAM_QUALITY]: 11,
            [constants.BROTLI_PARAM_MODE]: constants.BROTLI_MODE_TEXT,
          },
        })
        if (br.length < raw.length) writeFileSync(`${full}.br`, br)
        const gz = gzipSync(raw, { level: 9 })
        if (gz.length < raw.length) writeFileSync(`${full}.gz`, gz)
      }
    },
  }
}

const PRECACHE_SKIP = new Set([
  '/fonts/InterTight-600.woff2',
  '/icons/apple-touch-icon.png',
  '/icons/icon-192.png',
  '/icons/icon-512.png',
  '/icons/icon-maskable-512.png',
])

export function renderServiceWorker(version: string, urls: string[]): string {
  const cacheName = `slate-shell-${version}`
  const assets = urls.filter(url => url !== '/' && url !== '/index.html')
  const core = assets.filter(url => !url.startsWith('/assets/') || /^\/assets\/index-/.test(url))
  const lazy = assets.filter(url => url.startsWith('/assets/') && !/^\/assets\/index-/.test(url))
  return `const CACHE_NAME = ${JSON.stringify(cacheName)};
const SHELL_URL = '/index.html';
const PRECACHE = ${JSON.stringify(core)};
const LAZY_CACHE = ${JSON.stringify(lazy)};

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE_NAME).then(async cache => {
      const shell = await fetch(SHELL_URL, { credentials: 'omit', cache: 'no-cache' });
      if (!shell.ok) throw new Error('Shell precache failed: ' + shell.status);
      await cache.put(SHELL_URL, shell);
      await Promise.all(
        PRECACHE.map(async url => {
          const req = url.startsWith('/assets/') ? url : new Request(url, { cache: 'no-cache' });
          const res = await fetch(req);
          if (!res.ok) throw new Error('Precache failed: ' + url + ' ' + res.status);
          await cache.put(url, res);
        })
      );
    })
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys =>
      Promise.all(keys.filter(key => key !== CACHE_NAME).map(key => caches.delete(key)))
    ).then(() => self.clients.claim()).then(() => {
      if (!LAZY_CACHE.length) return;
      caches.open(CACHE_NAME).then(cache => {
        for (const url of LAZY_CACHE) {
          cache.match(url).then(hit => {
            if (!hit) fetch(url).then(res => { if (res.ok && res.type === 'basic') cache.put(url, res); }).catch(() => {});
          });
        }
      });
    })
  );
});

self.addEventListener('message', event => {
  if (event.data && event.data.type === 'SKIP_WAITING') self.skipWaiting();
});

self.addEventListener('fetch', event => {
  const { request } = event;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith('/api/')) return;
  if (url.pathname === '/sw.js') return;

  if (request.mode === 'navigate') {
    event.respondWith(
      caches.open(CACHE_NAME).then(cache =>
        cache.match(SHELL_URL).then(hit => hit || fetch(request))
      )
    );
    return;
  }

  event.respondWith(
    caches.open(CACHE_NAME).then(cache =>
      cache.match(request).then(cached => {
        if (cached) return cached;
        return fetch(request).then(response => {
          if (response.ok && response.type === 'basic') {
            cache.put(request, response.clone());
          }
          return response;
        });
      })
    )
  );
});
`
}

function slatePwa(): Plugin {
  const publicDir = join(import.meta.dirname, 'public')
  return {
    name: 'slate-pwa',
    apply: 'build',
    enforce: 'post',
    generateBundle(_, bundle) {
      const hash = createHash('sha256')
      const urls = new Set<string>(['/index.html'])
      for (const fileName of Object.keys(bundle).sort()) {
        if (fileName === 'sw.js') continue
        const item = bundle[fileName]
        hash.update(fileName)
        if (item.type === 'chunk') hash.update(item.code)
        else hash.update(item.source)
        urls.add(`/${fileName}`)
      }
      for (const pub of walk(publicDir, publicDir)) {
        if (pub.endsWith('.txt') || pub === '/sw.js') continue
        hash.update(pub)
        hash.update(readFileSync(join(publicDir, pub.slice(1))))
        if (!PRECACHE_SKIP.has(pub)) urls.add(pub)
      }
      const version = hash.digest('hex').slice(0, 12)
      this.emitFile({
        type: 'asset',
        fileName: 'sw.js',
        source: renderServiceWorker(version, [...urls].sort()),
      })
    },
  }
}

export default defineConfig({
  plugins: [react(), inlineCss(), slatePwa(), precompress()],
  build: {
    cssCodeSplit: false,
  },
  resolve: {
    alias: {
      react: 'preact/compat',
      'react-dom/test-utils': 'preact/test-utils',
      'react-dom/client': 'preact/compat/client',
      'react-dom': 'preact/compat',
      'react/jsx-runtime': 'preact/jsx-runtime',
      'react/jsx-dev-runtime': 'preact/jsx-dev-runtime',
    },
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8000', ws: true },
    },
  },
})
