/* Atrium Privacy-Strict Service Worker
 * Caches ONLY static app-shell assets.
 * ALL /v1/*, /mcp*, and /health requests are strictly network-only.
 */

const CACHE_NAME = "atrium-shell-v5";
const SHELL_ASSETS = [
  "/ui",
  "/manifest.json",
  "/static/app.css",
  "/static/app.js",
  "/static/api.js",
  "/static/markdown.js",
  "/static/icon.svg",
  "/static/icon-192.png",
  "/static/icon-512.png",
];

function isSensitivePath(pathname) {
  return (
    pathname.startsWith("/v1/") ||
    pathname === "/v1" ||
    pathname.startsWith("/auth/") ||
    pathname === "/auth" ||
    pathname.startsWith("/mcp") ||
    pathname === "/health" ||
    pathname.startsWith("/health/")
  );
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(SHELL_ASSETS))
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((key) => key !== CACHE_NAME)
            .map((key) => caches.delete(key))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") {
    return;
  }

  const url = new URL(req.url);
  if (url.origin !== self.location.origin) {
    return;
  }

  // Strictly network-only for all API, MCP, and health endpoints — never cache.
  if (isSensitivePath(url.pathname)) {
    event.respondWith(fetch(req, { cache: "no-store" }));
    return;
  }

  const isShellAsset =
    SHELL_ASSETS.includes(url.pathname) ||
    url.pathname.startsWith("/static/");

  if (!isShellAsset) {
    return;
  }

  // Network-first for shell assets so updates land quickly, with offline shell fallback.
  event.respondWith(
    fetch(req)
      .then((response) => {
        if (response && response.ok && response.type === "basic") {
          const copy = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, copy));
        }
        return response;
      })
      .catch(() => caches.match(req))
  );
});
