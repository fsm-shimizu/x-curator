// 通知を受ける仕組み（Service Worker。SPEC_notify）。画面の取り置き（キャッシュ）はしない。
// 通知の文はサーバーが送る（title・body・url）。押したらアプリを開き、url のタブを出す。
self.addEventListener("push", (e) => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (_) { d = {}; }
  const title = typeof d.title === "string" && d.title ? d.title : "x-curator";
  e.waitUntil(self.registration.showNotification(title, {
    body: typeof d.body === "string" ? d.body : "",
    icon: "/static/icon-192.png",
    data: { url: typeof d.url === "string" && d.url.startsWith("/") ? d.url : "/" },
  }));
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const url = new URL(e.notification.data && e.notification.data.url ? e.notification.data.url : "/", self.location.origin).href;
  e.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const w of wins) {
      // navigate は、この仕組みが受け持っていない画面（登録した直後など）では断られるので、そのときは開き直す
      try { if ("navigate" in w) { const n = await w.navigate(url); if (n) return n.focus(); } } catch (_) { /* 下で開き直す */ }
    }
    return self.clients.openWindow(url);
  })());
});

// 登録した直後から開いている画面を受け持つ（通知を押したときの移動が断られないように）
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
