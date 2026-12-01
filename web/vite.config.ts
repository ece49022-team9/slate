import { createHash } from 'node:crypto'
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join, relative } from 'node:path'
import react from '@vitejs/plugin-react'
import { defineConfig, type Plugin } from 'vite'

function walk(dir: string, base: string): string[] {
  const out: string[] = []
  for (const name of readdirSync(dir)) {
    const full = join(dir, name)
    if (statSync(full).isDirectory()) out.push(...walk(full, base))
    else out.push(`/${relative(base, full).replaceAll('\\', '/')}`)
  }
  return out.sort()
}

export function renderServiceWorker(version: string, urls: string[]): string {
  const cacheName = `slate-shell-${version}`
  const list = JSON.stringify(urls)
  return `const CACHE_NAME = ${JSON.stringify(cacheName)};
const PRECACHE = ${list};

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE_NAME).then(cache => cache.addAll(PRECACHE))
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys =>
      Promise.all(keys.filter(key => key !== CACHE_NAME).map(key => caches.delete(key)))
    ).then(() => self.clients.claim())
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
      fetch(request, { cache: 'no-cache' })
        .then(response => {
          if (response.ok) {
            const copy = response.clone();
            caches.open(CACHE_NAME).then(cache => cache.put('/index.html', copy));
          }
          return response;
        })
        .catch(() => caches.match('/index.html').then(hit => hit || caches.match('/')))
    );
    return;
  }

  event.respondWith(
    caches.match(request).then(cached => {
      if (cached) return cached;
      return fetch(request).then(response => {
        if (response.ok && response.type === 'basic') {
          const copy = response.clone();
          caches.open(CACHE_NAME).then(cache => cache.put(request, copy));
        }
        return response;
      });
    })
  );
});
`
}

function slatePwa(): Plugin {
  const publicDir = join(import.meta.dirname, 'public')
  return {
    name: 'slate-pwa',
    apply: 'build',
    generateBundle(_, bundle) {
      const hash = createHash('sha256')
      const urls = new Set<string>(['/', '/index.html'])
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
        urls.add(pub)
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
  plugins: [react(), slatePwa()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8000', ws: true },
    },
  },
})
