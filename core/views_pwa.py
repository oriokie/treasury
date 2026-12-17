"""Installing the app on a phone (G1): the web app manifest, a small service
worker, and the page it shows when there is no connection.

The service worker caches only static files and the offline page. It never
stores an app page or any figures, so a phone left offline cannot show stale
balances, and nothing from one login is ever served to another.
"""
import json

from django.http import HttpResponse, JsonResponse
from django.templatetags.static import static
from django.views import View
from django.views.generic import TemplateView

from core.models import SiteConfig

SW_VERSION = "treasury-v1"


class ManifestView(View):
    def get(self, request):
        cfg = SiteConfig.get()
        name = cfg.church_name or "Church Treasury"
        data = {
            "name": f"{name} Treasury",
            "short_name": "Treasury",
            "start_url": "/",
            "scope": "/",
            "display": "standalone",
            "background_color": "#f7f4ec",
            "theme_color": "#1f5f4f",
            "icons": [
                {"src": static("icons/icon-192.png"), "sizes": "192x192", "type": "image/png"},
                {"src": static("icons/icon-512.png"), "sizes": "512x512", "type": "image/png"},
                {"src": static("icons/maskable-512.png"), "sizes": "512x512",
                 "type": "image/png", "purpose": "maskable"},
            ],
        }
        resp = JsonResponse(data, json_dumps_params={"indent": 1})
        resp["Content-Type"] = "application/manifest+json"
        return resp


class ServiceWorkerView(View):
    def get(self, request):
        assets = [static("css/app.css"), static("favicon.svg"),
                  static("icons/icon-192.png"), "/offline/"]
        js = f"""// Treasury service worker (G1). Static files and the offline page only.
const CACHE = {json.dumps(SW_VERSION)};
const ASSETS = {json.dumps(assets)};
self.addEventListener("install", e => {{
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(ASSETS)).then(() => self.skipWaiting()));
}});
self.addEventListener("activate", e => {{
  e.waitUntil(caches.keys().then(keys => Promise.all(
    keys.filter(k => k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim()));
}});
self.addEventListener("fetch", e => {{
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;
  if (req.mode === "navigate") {{
    // Pages always come from the network; offline shows the offline page.
    e.respondWith(fetch(req).catch(() => caches.match("/offline/")));
    return;
  }}
  if (url.pathname.startsWith("/static/")) {{
    e.respondWith(caches.match(req).then(hit => hit || fetch(req)));
  }}
}});
"""
        resp = HttpResponse(js, content_type="application/javascript")
        resp["Service-Worker-Allowed"] = "/"
        resp["Cache-Control"] = "no-cache"
        return resp


class OfflineView(TemplateView):
    template_name = "offline.html"
