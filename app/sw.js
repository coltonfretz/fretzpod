// Fretzpod service worker: keeps a copy of the app's own files so it opens
// instantly and still opens with no connection. Only the app shell: music,
// art and everything else from Jellyfin is never touched or cached here.
//
// Network first, cache as the fallback: a deploy shows up on the next open
// instead of waiting for the cache to expire.
//
// Service workers only run on https pages, so this does nothing on a plain
// http copy of the app; it's for the https copy people install.
// build.py fills both placeholders, so nobody has to remember either:
// __BUILD__ is the version plus a fingerprint of the app files (any change
// installs a fresh copy on phones), __SHELL__ every file in app/ (a new file
// can't be left out of the offline copy).
const CACHE = 'fretzpod-shell-__BUILD__';
const SHELL = ['./', ...'__SHELL__'.split(',')];
const NET_WAIT_MS = 4000;

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (e) => {
  e.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.origin !== self.location.origin) return;
  // Speaker state, song links, the score boards and DJ Mode are live; never
  // keep or serve copies.
  if (/^\/(speakers|scores|dj)\//.test(url.pathname)) return;
  // The network gets NET_WAIT_MS before a saved copy is used instead
  // (2026-12-05, review): a connection that's up but going nowhere (hotel
  // Wi-Fi before its sign-in page, one bar) left the app's files waiting on
  // fetches that take minutes to fail, so the app took that long to open.
  // The late answer still refreshes the saved copy for next time.
  // no-cache: always ask the server whether the file changed (1.1.1). A tab
  // Chrome brings back after closing it loads "from history", which takes files
  // from Chrome's own cache without asking, whatever Cache-Control says: every
  // reopening showed the old version again, for as many versions as went by.
  const net = fetch(e.request, { cache: 'no-cache' }).then((res) => {
    if (res.ok) { const copy = res.clone(); caches.open(CACHE).then((c) => c.put(e.request, copy)); }
    return res;
  });
  const saved = () => caches.match(e.request).then((hit) => hit || caches.match('index.html'));
  const slow = new Promise((resolve) => setTimeout(resolve, NET_WAIT_MS))
    .then(() => caches.match(e.request))
    .then((hit) => hit || net);   // nothing saved: keep waiting for the network
  e.waitUntil(net.catch(() => {}));
  e.respondWith(Promise.race([net, slow]).catch(() => saved()));
});
