// Only exact public asset URLs are cached. Navigation is network-only, with a generic offline screen.
const CACHE_NAME = "mpnosale-public-icons-v2";
const SAFE_PATHS = ["/favicon.svg", "/static/icons/mpno-192.png", "/static/icons/mpno-512.png"];
const SAFE_NOTIFICATION_TARGETS = ["/notifications/", "/advisor/", "/stores/"];
function safeNotificationPath(value) {
  return SAFE_NOTIFICATION_TARGETS.includes(value) ? value : "/notifications/";
}
const OFFLINE_HTML = '<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#08080a"><title>NoSale — нет связи</title><style>body{margin:0;background:#08080a;color:#eee;font:16px/1.5 system-ui,sans-serif;display:grid;place-items:center;min-height:100vh}main{box-sizing:border-box;max-width:440px;padding:24px}h1{font-size:24px}a{display:inline-block;color:white;background:#7d37bc;padding:10px 16px;border-radius:8px;text-decoration:none}</style></head><body><main><h1>Нет подключения</h1><p>Данные магазина недоступны. Цены, скидки и результаты операций не показываются без связи с сервером.</p><a href="/">Повторить подключение</a></main></body></html>';
self.addEventListener("install", event => {
  event.waitUntil(caches.open(CACHE_NAME).then(cache => cache.addAll(
    SAFE_PATHS.map(path => new Request(path, {credentials:"omit", cache:"reload", redirect:"error"})))));
});
self.addEventListener("activate", event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(
    keys.filter(key => key.startsWith("mpnosale-public-icons-") && key !== CACHE_NAME)
      .map(key => caches.delete(key))
  )).then(() => self.clients.claim()));
});
self.addEventListener("message", event => {
  if (event.data?.type === "NOSALE_ACTIVATE_UPDATE") self.skipWaiting();
});
self.addEventListener("fetch", event => {
  const request = event.request;
  const url = new URL(request.url);
  // Never intercept POST (no offline financial mutation or queue).
  if (request.method !== "GET" || url.origin !== self.location.origin) return;
  if (request.mode === "navigate") {
    // No browser/service-worker cache fallback for a seller document.
    event.respondWith(fetch(request, {cache:"no-store"}).catch(() => new Response(OFFLINE_HTML, {
      status:503, headers:{"Content-Type":"text/html; charset=utf-8","Cache-Control":"no-store",
        "Content-Security-Policy":"default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"},
    })));
    return;
  }
  if (url.search || !SAFE_PATHS.includes(url.pathname)) return;
  event.respondWith(caches.open(CACHE_NAME).then(cache => cache.match(url.pathname)).then(
    cached => cached || fetch(request)));
});
self.addEventListener("push", event => {
  let payload = {};
  try { payload = event.data ? event.data.json() : {}; } catch (_) {}
  const title = String(payload.title || "NoSale").slice(0,180);
  const body = String(payload.body || "Есть новое событие").slice(0,400);
  // Notifications may deep-link only to a small explicit same-origin allowlist.
  event.waitUntil(self.registration.showNotification(title, {
    body, icon: "/favicon.svg", badge: "/favicon.svg",
    data: {url: safeNotificationPath(payload.url)}, renotify: false,
  }));
});
self.addEventListener("notificationclick", event => {
  const target = safeNotificationPath(event.notification.data?.url);
  event.notification.close();
  event.waitUntil(self.clients.matchAll({type:"window", includeUncontrolled:true}).then(windows => {
    for (const client of windows) {
      if (new URL(client.url).origin === self.location.origin) {
        return client.focus().then(() => client.navigate(target));
      }
    }
    return self.clients.openWindow(target);
  }));
});
