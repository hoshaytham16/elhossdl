/* Elhoss Downloader — service worker
   يخزّن الواجهة والأصول فقط، ولا يلمس /api/ أبدًا. */
"use strict";
const CACHE = "elhoss-downloader-v2";
const ASSETS = [
  "/",
  "/manifest.webmanifest",
  "/assets/logo.svg",
  "/assets/icon-192.png",
  "/assets/icon-512.png",
  "/assets/favicon-64.png",
  "/assets/apple-touch-icon.png",
  "/assets/og-image.jpg"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE)
      .then((cache) => cache.addAll(ASSETS))
      .then(() => self.skipWaiting())
      .catch(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;               /* POST للـAPI يمر مباشرة */
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/")) return;    /* لا تخزين للـAPI إطلاقًا */

  if (req.mode === "navigate") {
    /* الصفحة: الشبكة أولًا لتحديثات فورية، والكاش بديل عند انقطاع النت */
    event.respondWith(
      fetch(req)
        .then((res) => {
          const copy = res.clone();
          caches.open(CACHE).then((c) => c.put("/", copy)).catch(() => {});
          return res;
        })
        .catch(() => caches.match("/"))
    );
    return;
  }

  /* الأصول الثابتة: الكاش أولًا مع تحديث خلفي */
  event.respondWith(
    caches.match(req).then((cached) => {
      const network = fetch(req)
        .then((res) => {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(CACHE).then((c) => c.put(req, copy)).catch(() => {});
          }
          return res;
        })
        .catch(() => cached);
      return cached || network;
    })
  );
});
