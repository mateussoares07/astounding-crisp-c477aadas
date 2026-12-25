// Service Worker do PWA — cache apenas dos arquivos estáticos do aplicativo.
// NUNCA faz cache de chamadas ao Supabase (dados financeiros vêm sempre ao vivo).
const CACHE_NAME = 'gf-app-shell-v5';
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

  // Navegação HTML: Network-First sem cache HTTP (evita cache de 10min do GitHub Pages e do iOS PWA)
  if (req.mode === 'navigate' || url.pathname.endsWith('/') || url.pathname.endsWith('/index.html')) {
    event.respondWith(
      fetch(req.url, { cache: 'no-store', credentials: 'same-origin' })
        .then(res => {
          if (res && res.ok && !res.redirected) {
            const copy = res.clone();
            caches.open(CACHE_NAME).then(c => c.put('./', copy)).catch(() => {});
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

// ─── NOTIFICAÇÕES PUSH NATIVAS (LEMBRETE DIÁRIO ÀS 21h) ───
self.addEventListener('push', event => {
  let dados = {};
  try {
    dados = event.data ? event.data.json() : {};
  } catch (_) {
    dados = { title: 'Gestão Financeira', body: event.data ? event.data.text() : 'Você tem boletos pendentes.' };
  }
  const title = dados.title || '🔔 Lembrete de Boletos';
  const body = dados.body || 'Confira seus boletos vencendo hoje ou atrasados.';
  const targetUrl = dados.url || './#boletos';
  const tag = dados.tag || 'gf-boletos-21h';

  event.waitUntil(
    Promise.all([
      self.registration.showNotification(title, {
        body,
        icon: './icons/icon-192.png',
        badge: './icons/icon-192.png',
        vibrate: [220, 100, 220, 100, 300],
        silent: false,
        requireInteraction: true,
        tag,
        renotify: true,
        data: { url: targetUrl }
      }),
      self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(clis => {
        clis.forEach(c => {
          try { c.postMessage({ type: 'PUSH_RECEIVED', title, body, url: targetUrl }); } catch (_) {}
        });
      })
    ])
  );
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const targetUrl = (event.notification && event.notification.data && event.notification.data.url) || './#boletos';
  const targetPage = targetUrl.includes('#home') ? 'home' : 'boletos';
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(clis => {
      for (const client of clis) {
        if ('focus' in client) {
          client.focus();
          try { client.postMessage({ type: 'OPEN_PAGE', page: targetPage }); } catch (_) {}
          return;
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
    })
  );
});
