const CACHE_NAME = 'haven-guest-v2';
const APP_SHELL = [
  '/guest/',
  '/guest/manifest.webmanifest',
  '/static/guest.css?v=20261214-hostel-photos',
  '/static/guest.js?v=20261214-hostel-photos',
  '/static/app-icon-192.png',
];

self.addEventListener('install', event => {
  event.waitUntil(caches.open(CACHE_NAME).then(cache => cache.addAll(APP_SHELL)));
  self.skipWaiting();
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys => Promise.all(
      keys.filter(key => key.startsWith('haven-guest-') && key !== CACHE_NAME)
        .map(key => caches.delete(key)),
    )),
  );
  self.clients.claim();
});

self.addEventListener('fetch', event => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== 'GET' || url.origin !== self.location.origin || url.pathname.startsWith('/api/')) return;
  if (request.mode === 'navigate' && url.pathname.startsWith('/guest/')) {
    event.respondWith(fetch(request).catch(() => caches.match('/guest/')));
    return;
  }
  if (APP_SHELL.some(asset => new URL(asset, self.location.origin).pathname === url.pathname)) {
    event.respondWith(caches.match(request).then(cached => cached || fetch(request)));
  }
});
