// Service Worker «نزّلها.» — يفتح التطبيق فورًا من الكاش حتى لو
// السيرفر المجاني نائم أو ردّ 502، بدل شاشة خطأ إنجليزية من الاستضافة.
//
// __CACHE_VERSION__ يستبدله main.py عند تقديم /sw.js ببصمة محتوى
// index.html + هذا الملف، فكل نشر يغيّر الواجهة يعطي كاشًا جديدًا
// ويحذف القديم تلقائيًا — لا تعلق نسخة قديمة أبدًا.
const CACHE_NAME = "nazzilha-shell-__CACHE_VERSION__";

// هيكل التطبيق فقط: الصفحة والأيقونات والمانيفست.
// لا /api/ ولا ملفات فيديو تُخزَّن أبدًا.
const SHELL_URLS = [
  "/",
  "/manifest.json",
  "/apple-touch-icon.png",
  "/icon-192.png",
  "/icon-512.png",
  "/favicon.png",
];
const STATIC_URLS = new Set(SHELL_URLS.filter((u) => u !== "/"));
// إن طال رد الشبكة عن هذا الحد وعندنا نسخة مخزنة، نفتح منها فورًا
// ونحدّث الكاش بالخلفية — السيرفر النائم لا يعلّق الفتح.
const NAV_NETWORK_TIMEOUT_MS = 2500;

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => Promise.all(
        SHELL_URLS.map((url) => cache.add(url).catch(() => { /* عنصر ناقص لا يوقف الباقي */ }))
      ))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((names) => Promise.all(
        names.filter((name) => name !== CACHE_NAME)
          .map((name) => caches.delete(name))
      ))
      .then(() => self.clients.claim())
  );
});

// صفحة عربية أخيرة لو ما فيه كاش أصلًا والسيرفر نائم/502:
// تقول «السيرفر يصحى…» وتعيد المحاولة تلقائيًا حتى يفتح التطبيق.
function wakingPage() {
  const html = "<!doctype html><html lang=\"ar\" dir=\"rtl\"><head>" +
    "<meta charset=\"utf-8\">" +
    "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">" +
    "<title>نزّلها.</title><style>" +
    "body{margin:0;min-height:100svh;display:grid;place-items:center;" +
    "background:#050505;color:#fff;font-family:system-ui,sans-serif;text-align:center}" +
    ".box{padding:24px}h1{font-size:28px;margin:0 0 12px}" +
    "p{color:#c9c9d4;font-size:17px;line-height:1.7;margin:0}" +
    ".spin{width:42px;height:42px;margin:22px auto 0;border-radius:50%;" +
    "border:4px solid #3b2a63;border-top-color:#ffd60a;animation:r 0.9s linear infinite}" +
    "@keyframes r{to{transform:rotate(360deg)}}</style></head><body>" +
    "<div class=\"box\"><h1>نزّلها.</h1>" +
    "<p>السيرفر يصحى… ثواني ويفتح التطبيق من نفسه، لا تسكّره.</p>" +
    "<div class=\"spin\" aria-hidden=\"true\"></div></div>" +
    "<script>setTimeout(function(){location.reload();},4000);<\/script>" +
    "</body></html>";
  return new Response(html, {
    status: 200,
    headers: { "Content-Type": "text/html; charset=utf-8" },
  });
}

async function handleNavigation(event) {
  const cache = await caches.open(CACHE_NAME);
  const cached = await cache.match("/");
  // network-first: نحترم no-cache ونأخذ أحدث صفحة متى ردّ السيرفر،
  // ونحدّث نسخة الكاش بها بالخلفية.
  const network = fetch(event.request).then(async (res) => {
    if (res && res.ok) {
      try { await cache.put("/", res.clone()); } catch (e) { /* تجاهل */ }
    }
    return res;
  });
  if (!cached) {
    try {
      const res = await network;
      // 502/503/504 من الاستضافة أثناء الصحيان: صفحة عربية تعيد المحاولة
      if (res && (res.status === 502 || res.status === 503 || res.status === 504)) {
        return wakingPage();
      }
      return res;
    } catch (e) {
      return wakingPage();
    }
  }
  // عندنا كاش: نفتح منه فورًا إن ردّت الشبكة بخطأ أو طالت،
  // وإن ردّت بسرعة بنجاح نأخذ الأحدث.
  event.waitUntil(network.catch(() => { /* التحديث بالخلفية اختياري */ }));
  const timeout = new Promise((resolve) =>
    setTimeout(() => resolve(cached), NAV_NETWORK_TIMEOUT_MS));
  const fresh = network.then((res) => (res && res.ok ? res : cached))
    .catch(() => cached);
  return Promise.race([fresh, timeout]);
}

async function handleStatic(event) {
  // cache-first للأيقونات والمانيفست، مع تحديث بالخلفية
  const cache = await caches.open(CACHE_NAME);
  const cached = await cache.match(event.request);
  const network = fetch(event.request).then(async (res) => {
    if (res && res.ok) {
      try { await cache.put(event.request, res.clone()); } catch (e) { /* تجاهل */ }
    }
    return res;
  });
  if (cached) {
    event.waitUntil(network.catch(() => { /* اختياري */ }));
    return cached;
  }
  return network;
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  let url;
  try { url = new URL(req.url); } catch (e) { return; }
  if (url.origin !== self.location.origin) return;
  // طلبات API والملفات: شبكة فقط، لا تُخزَّن ولا تُعترض أبدًا
  if (url.pathname.startsWith("/api/")) return;
  if (req.mode === "navigate" || url.pathname === "/") {
    event.respondWith(handleNavigation(event));
    return;
  }
  if (STATIC_URLS.has(url.pathname)) {
    event.respondWith(handleStatic(event));
  }
  // أي شيء آخر يمر للشبكة كما هو
});
