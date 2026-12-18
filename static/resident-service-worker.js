const CACHE_NAME = 'haven-resident-shell-v5';
const APP_SHELL = [
  '/resident/',
  '/static/resident.css',
  '/static/password-visibility.css',
  '/static/resident.js',
  '/static/password-visibility.js',
  '/static/image-compression.js',
  '/static/image-quality-worker.js',
  '/static/vendor/browser-image-compression-2.0.2.js',
  '/static/vendor/ssim-5.0.1.js',
];

self.addEventListener('install', event => {
  event.waitUntil(caches.open(CACHE_NAME).then(cache => cache.addAll(APP_SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys => Promise.all(
      keys.filter(key => key.startsWith('haven-resident-shell-') && key !== CACHE_NAME)
        .map(key => caches.delete(key)),
    )).then(() => self.clients.claim()),
  );
});

self.addEventListener('fetch', event => {
  const requestUrl = new URL(event.request.url);
  if (requestUrl.origin !== self.location.origin || requestUrl.pathname.startsWith('/api/')) return;
  if (event.request.mode === 'navigate' && requestUrl.pathname.startsWith('/resident')) {
    event.respondWith(fetch(event.request).catch(() => caches.match('/resident/')));
    return;
  }
  if (APP_SHELL.includes(requestUrl.pathname)) {
    event.respondWith(caches.match(event.request).then(response => response || fetch(event.request)));
  }
});
