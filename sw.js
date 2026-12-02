// CrazyBuild service worker: lets the app install on phones and open
// even with a bad connection. Always tries the network first, so you get
// fresh lines and data whenever you're online; the saved copy is only a backup.
const CACHE = "crazybuild-v17";   // saved copies (the app falls back to these offline or on a slow connection)
const SHELL = ["./", "index.html", "data.js", "nba.js", "manifest.json", "icons/icon-192.png", "icons/icon-512.png", "images/head.png", "images/logo.jpg", "images/wordmark.png"];

self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).catch(() => {}));
  self.skipWaiting();
});

self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k)))));
  self.clients.claim();
});

self.addEventListener("fetch", e => {
  const req = e.request;
  const url = new URL(req.url);
  // Only our own files. ESPN, PrizePicks data and fonts go straight to the network.
  if (req.method !== "GET" || url.origin !== self.location.origin) return;
  if (url.pathname.endsWith("version.txt")) return;          // the update check must never be cached
  // Network first, but a slow connection only gets 6 seconds: then the saved copy is used
  // (and the network answer still updates the saved copy for next time).
  // Data and the page itself: always ask the server if there's a newer copy (cheap when nothing changed)
  const fresh = /\/(data|nba)\.js$|\/$|index\.html$/.test(url.pathname);
  const net = fetch(fresh ? new Request(req, { cache: "no-cache" }) : req).then(res => {
    if (res.ok) { const copy = res.clone(); caches.open(CACHE).then(c => c.put(req, copy)); }
    return res;
  });
  const saved = () => caches.match(req, { ignoreSearch: true });
  e.respondWith(new Promise(resolve => {
    let done = false;
    const finish = r => { if (!done && r) { done = true; resolve(r); } };
    const timer = setTimeout(() => saved().then(finish), 6000);
    net.then(r => { clearTimeout(timer); finish(r); })
      .catch(() => { clearTimeout(timer); saved().then(r => r || caches.match("index.html")).then(r => finish(r || Response.error())); });
  }));
});

// ---------- Phone alerts ----------
// The alerts server sends a short message; show it as a notification.
self.addEventListener("push", e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch { d = { body: e.data ? e.data.text() : "" }; }
  e.waitUntil(self.registration.showNotification(d.title || "CrazyBuild", {
    body: d.body || "",
    icon: "icons/icon-192.png",
    badge: "icons/icon-192.png",
    tag: d.tag || undefined,
    renotify: !!d.tag,
    data: { url: d.url || "./#myslips" },
  }));
});

// Tapping a notification opens the app on My Slips
self.addEventListener("notificationclick", e => {
  e.notification.close();
  const url = new URL((e.notification.data && e.notification.data.url) || "./#myslips", self.registration.scope).href;
  e.waitUntil(clients.matchAll({ type: "window", includeUncontrolled: true }).then(list => {
    for (const c of list) {
      if (c.url.startsWith(self.registration.scope)) { c.postMessage({ open: "myslips" }); return c.focus(); }
    }
    return clients.openWindow(url);
  }));
});
