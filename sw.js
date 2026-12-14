// Service Worker do PWA — cache apenas dos arquivos estáticos do aplicativo.
// NUNCA faz cache de chamadas ao Supabase (dados financeiros vêm sempre ao vivo).
const CACHE_NAME = 'gf-app-shell-v2';
const STATIC_ASSETS = [
  './manifest.webmanifest',
  './icons/apple-touch-icon.png',
  './icons/icon-192.png',
  './icons/icon-512.png',
  './icons/icon-maskable-512.png'
];

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then(cache => cache.addAll(STATIC_ASSETS))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k !== CACHE_NAME).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', event => {
  const req = event.request;
  if (req.method !== 'GET') return;

  const url = new URL(req.url);
  // Nunca intercepta chamadas externas (Supabase, fontes, etc.)
  if (url.origin !== self.location.origin) return;

  // Verificação interna de nova versão: sempre direto na rede, sem salvar no cache
  if (url.searchParams.has('_chk')) {
    event.respondWith(fetch(req.url, { cache: 'no-store', credentials: 'same-origin' }));
    return;
  }

  // Navegação HTML: Network-First com revalidação obrigatória (evita cache HTTP de 10min do GitHub Pages)
  if (req.mode === 'navigate' || url.pathname.endsWith('/') || url.pathname.endsWith('/index.html')) {
    const netPromise = (url.pathname.endsWith('/') || url.pathname.endsWith('/index.html'))
      ? fetch(req.url, { cache: 'no-cache', credentials: 'same-origin' })
      : fetch(req);
    event.respondWith(
      netPromise
        .then(res => {
          if (res && res.ok && !res.redirected) {
            const copy = res.clone();
            caches.open(CACHE_NAME).then(c => c.put(req, copy)).catch(() => {});
          }
          return res;
        })
        .catch(() => caches.match(req).then(cached => cached || caches.match('./')))
    );
    return;
  }

  // Ícones e manifest: Cache-First com fallback para rede
  event.respondWith(
    caches.match(req).then(cached => cached || fetch(req).then(res => {
      if (res && res.ok) {
        const copy = res.clone();
        caches.open(CACHE_NAME).then(c => c.put(req, copy)).catch(() => {});
      }
      return res;
    }))
  );
});
