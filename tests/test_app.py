"""اختبارات نزّلها — SSRF، حدود، أخطاء عربية، وendpoints بـmock لـyt-dlp."""
import copy
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main

SAMPLE_INFO = {
    "id": "testvid",
    "title": "فيديو تجريبي جميل",
    "thumbnail": "https://example.com/thumb.jpg",
    "duration": 125,
    "extractor_key": "Youtube",
    "uploader": "قناة تجريبية",
    "formats": [
        {"height": 720, "vcodec": "avc1", "acodec": "none", "ext": "mp4",
         "filesize_approx": 40 * 1024 * 1024, "tbr": 2500},
        {"height": 480, "vcodec": "avc1", "acodec": "none", "ext": "mp4",
         "filesize_approx": 20 * 1024 * 1024, "tbr": 1200},
        {"height": 360, "vcodec": "avc1", "acodec": "mp4a", "ext": "mp4",
         "filesize_approx": 10 * 1024 * 1024, "tbr": 700},
        {"height": None, "vcodec": "none", "acodec": "mp4a", "ext": "m4a",
         "filesize_approx": 3 * 1024 * 1024, "tbr": 128},
    ],
}


class FakeYDL:
    info = SAMPLE_INFO
    extract_error = None
    download_error = None
    file_bytes = b"FAKE-VIDEO-BYTES" * 100

    def __init__(self, opts=None):
        self.opts = opts or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=False):
        if FakeYDL.extract_error:
            raise FakeYDL.extract_error
        return copy.deepcopy(FakeYDL.info)

    def download(self, urls):
        outtmpl = self.opts["outtmpl"]
        is_audio = any(
            pp.get("key") == "FFmpegExtractAudio"
            for pp in self.opts.get("postprocessors", [])
        )
        ext = "mp3" if is_audio else "mp4"
        dest = Path(outtmpl.replace("%(id)s", "testvid").replace("%(ext)s", ext))
        for hook in self.opts.get("progress_hooks", []):
            hook({"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100})
        dest.write_bytes(FakeYDL.file_bytes)
        if FakeYDL.download_error:
            raise FakeYDL.download_error
        for hook in self.opts.get("progress_hooks", []):
            hook({"status": "finished"})


@pytest.fixture(autouse=True)
def clean_state(monkeypatch, tmp_path):
    FakeYDL.info = copy.deepcopy(SAMPLE_INFO)
    FakeYDL.extract_error = None
    FakeYDL.download_error = None
    monkeypatch.setattr(main.yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(main, "rate_limiter", main.RateLimiter())
    monkeypatch.setattr(main, "download_slots",
                        main.DownloadSlots(main.MAX_CONCURRENT_DOWNLOADS, main.MAX_CONCURRENT_PER_IP))
    monkeypatch.setattr(main, "TMP_ROOT", str(tmp_path))
    monkeypatch.setattr(main, "_head_request", lambda url, timeout=8.0: (200, None))

    def fake_resolve(host):
        if host == "evil.example.com":
            return ["10.0.0.5"]
        if host == "mixed.example.com":
            return ["93.184.216.34", "192.168.1.10"]
        return ["93.184.216.34"]

    monkeypatch.setattr(main, "_resolve_host", fake_resolve)
    with main.jobs_lock:
        main.jobs.clear()
    yield tmp_path


@pytest.fixture()
def client():
    with TestClient(main.app) as c:
        yield c


# ---------------------------------------------------------------- SSRF
@pytest.mark.parametrize("url", [
    "http://127.0.0.1/admin",
    "http://10.0.0.1/",
    "http://192.168.1.1/router",
    "http://172.16.0.5/",
    "http://169.254.169.254/latest/meta-data/",
    "http://[::1]/",
    "http://[fe80::1]/",
    "http://0.0.0.0/",
    "https://localhost/video",
    "https://sub.localhost/video",
    "https://server.local/video",
    "https://intranet/video",
    "ftp://example.com/video.mp4",
    "file:///etc/passwd",
    "javascript:alert(1)",
    "https://example.com:8080/video",
    "https://user:pass@example.com/video",
    "https://evil.example.com/video",      # DNS يحلّ لعنوان خاص
    "https://mixed.example.com/video",     # عنوان عام + خاص
    "not a url",
    "",
    "https://",
])
def test_ssrf_rejected(url):
    with pytest.raises(main.ApiError) as e:
        main.validate_url(url)
    assert e.value.code in ("invalid_url", "network_error")


@pytest.mark.parametrize("url", [
    "https://example.com/watch?v=abc",
    "https://www.youtube.com/watch?v=abc",
    "http://93.184.216.34/video.mp4",
    "https://example.com:443/video",
    "http://example.com:80/video",
])
def test_public_urls_accepted(url):
    assert main.validate_url(url) == url


def test_redirect_to_internal_rejected(monkeypatch):
    calls = {"n": 0}

    def fake_head(url, timeout=8.0):
        calls["n"] += 1
        if calls["n"] == 1:
            return 302, "http://169.254.169.254/latest/meta-data/"
        return 200, None

    monkeypatch.setattr(main, "_head_request", fake_head)
    with pytest.raises(main.ApiError):
        main.preflight_redirects("https://example.com/short")


def test_redirect_to_public_followed(monkeypatch):
    seq = iter([(302, "https://www.example.com/final"), (200, None)])
    monkeypatch.setattr(main, "_head_request", lambda url, timeout=8.0: next(seq))
    assert main.preflight_redirects("https://example.com/short") == "https://www.example.com/final"


def test_ssrf_via_endpoint(client):
    r = client.post("/api/info", json={"url": "http://127.0.0.1:8000/api/health"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_url"


# ---------------------------------------------------------------- حدود
def test_rate_limiter_unit():
    limiter = main.RateLimiter()
    for _ in range(3):
        limiter.check("1.2.3.4", "info", 3)
    with pytest.raises(main.ApiError) as e:
        limiter.check("1.2.3.4", "info", 3)
    assert e.value.code == "rate_limited"
    assert e.value.status == 429
    assert e.value.retry_after >= 1
    limiter.check("5.6.7.8", "info", 3)  # IP آخر لا يتأثر


def test_rate_limit_endpoint(client, monkeypatch):
    monkeypatch.setattr(main, "RATE_LIMIT_INFO", 3)
    for _ in range(3):
        assert client.post("/api/info", json={"url": "https://example.com/v"}).status_code == 200
    r = client.post("/api/info", json={"url": "https://example.com/v"})
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "rate_limited"
    assert "Retry-After" in r.headers


def test_concurrency_limit_endpoint(client):
    main.download_slots.acquire("testclient")  # خانة IP الوحيدة مشغولة
    try:
        r = client.post("/api/jobs", json={"url": "https://example.com/v", "quality": "720"})
        assert r.status_code == 429
        assert r.json()["error"]["code"] == "too_many_concurrent"
    finally:
        main.download_slots.release("testclient")


# ---------------------------------------------------------------- أخطاء عربية
@pytest.mark.parametrize("msg,code", [
    ("ERROR: [youtube] abc: Private video. Sign in if you've been granted access", "private_or_login"),
    ("ERROR: Sign in to confirm you're not a bot", "private_or_login"),
    ("ERROR: HTTP Error 403: Forbidden", "platform_blocked"),
    ("ERROR: HTTP Error 429: Too Many Requests", "platform_blocked"),
    ("ERROR: [youtube] abc: Video unavailable", "not_found"),
    ("ERROR: HTTP Error 404: Not Found", "not_found"),
    ("ERROR: Unsupported URL: https://example.com/x", "unsupported_url"),
    ("ERROR: This video is DRM protected", "drm_protected"),
    ("ERROR: Unable to download webpage: <urlopen error timed out>", "network_error"),
    ("ERROR: File is larger than max-filesize (314572800 bytes)", "too_large"),
    ("something totally unknown", "download_failed"),
])
def test_classify_error(msg, code):
    err = main.classify_error(Exception(msg))
    assert err.code == code
    assert any("\u0600" <= ch <= "\u06ff" for ch in err.message)  # رسالة عربية
    assert "ERROR" not in err.message  # لا تسريب تفاصيل


# ---------------------------------------------------------------- اسم الملف
def test_sanitize_filename():
    assert main.sanitize_filename("../../etc/passwd", "mp4") == "etc passwd.mp4"
    assert main.sanitize_filename('a/b\\c:d*e?f"g<h>i|j', "mp4") == "a b c d e f g h i j.mp4"
    assert main.sanitize_filename("فيديو جميل", "mp4") == "فيديو جميل.mp4"
    assert main.sanitize_filename("", "mp4") == "nazzilha-video.mp4"
    assert main.sanitize_filename("...", "mp4") == "nazzilha-video.mp4"
    long_name = main.sanitize_filename("x" * 300, "mp4")
    assert len(long_name) <= 104
    assert main.sanitize_filename("name", "../sh") == "name.sh"


def test_content_disposition_arabic():
    cd = main.content_disposition("فيديو جميل.mp4")
    assert cd.startswith("attachment;")
    assert "filename*=UTF-8''" in cd
    assert "%D9%81" in cd  # ف مُرمّزة
    assert 'filename="nazzilha-video.mp4"' in cd  # بديل ASCII


# ---------------------------------------------------------------- endpoints
def test_index_and_health(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "نزّلها" in r.text
    assert 'dir="rtl"' in r.text
    assert "حمّل فقط ما تملك حق تحميله" in r.text
    h = client.get("/api/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"
    assert h.json()["limits"]["max_filesize_mb"] == main.MAX_FILESIZE_MB


def test_info_ok(client):
    r = client.post("/api/info", json={"url": "https://example.com/watch?v=1"})
    assert r.status_code == 200
    data = r.json()
    assert data["title"] == "فيديو تجريبي جميل"
    assert data["duration_text"] == "2:05"
    assert data["platform"] == "Youtube"
    values = [q["value"] for q in data["qualities"]]
    assert values == ["best", "720", "480", "360", "audio"]  # لا 1080 لأن الأقصى 720
    q720 = next(q for q in data["qualities"] if q["value"] == "720")
    assert q720["approx_size_mb"] == pytest.approx(43.0, abs=0.2)


def test_info_private(client):
    FakeYDL.extract_error = Exception("Private video. Sign in if you've been granted access")
    r = client.post("/api/info", json={"url": "https://example.com/v"})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "private_or_login"


def test_info_too_long(client):
    FakeYDL.info = {**SAMPLE_INFO, "duration": main.MAX_DURATION_SEC + 1}
    r = client.post("/api/info", json={"url": "https://example.com/v"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "too_long"


def test_info_playlist_rejected(client):
    FakeYDL.info = {"_type": "playlist", "entries": [SAMPLE_INFO]}
    r = client.post("/api/info", json={"url": "https://example.com/playlist"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "playlist_not_supported"


def test_invalid_quality(client):
    r = client.post("/api/download", json={"url": "https://example.com/v", "quality": "4k; rm -rf"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_quality"


def test_direct_download_and_cleanup(client, clean_state):
    r = client.post("/api/download", json={"url": "https://example.com/v", "quality": "720"})
    assert r.status_code == 200
    assert r.content == FakeYDL.file_bytes
    cd = r.headers["content-disposition"]
    assert cd.startswith("attachment;")
    assert "filename*=UTF-8''" in cd
    assert list(Path(clean_state).iterdir()) == []  # حُذفت المؤقتات بعد الإرسال


def test_direct_download_audio(client, clean_state):
    r = client.post("/api/download", json={"url": "https://example.com/v", "quality": "audio"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("audio/mpeg")
    assert ".mp3" in r.headers["content-disposition"]
    assert list(Path(clean_state).iterdir()) == []


def test_direct_download_failure_cleanup(client, clean_state):
    FakeYDL.download_error = Exception("HTTP Error 403: Forbidden")
    r = client.post("/api/download", json={"url": "https://example.com/v", "quality": "best"})
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "platform_blocked"
    assert list(Path(clean_state).iterdir()) == []  # حُذفت المؤقتات بعد الفشل


def _wait_job(client, job_id, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = client.get(f"/api/jobs/{job_id}").json()
        if data["status"] in ("ready", "failed", "cancelled"):
            return data
        time.sleep(0.05)
    raise AssertionError("المهمة لم تنتهِ في الوقت")


def test_job_flow_and_cleanup(client, clean_state):
    r = client.post("/api/jobs", json={"url": "https://example.com/v", "quality": "480"})
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    data = _wait_job(client, job_id)
    assert data["status"] == "ready"
    assert data["percent"] == 100
    f = client.get(f"/api/jobs/{job_id}/file")
    assert f.status_code == 200
    assert f.content == FakeYDL.file_bytes
    assert f.headers["content-disposition"].startswith("attachment;")
    # بعد الإرسال: المهمة والملف محذوفان
    assert client.get(f"/api/jobs/{job_id}/file").status_code == 404
    assert list(Path(clean_state).iterdir()) == []


def test_job_failure(client, clean_state):
    FakeYDL.download_error = Exception("Video unavailable")
    r = client.post("/api/jobs", json={"url": "https://example.com/v", "quality": "best"})
    job_id = r.json()["job_id"]
    data = _wait_job(client, job_id)
    assert data["status"] == "failed"
    assert data["error"]["code"] == "not_found"
    assert list(Path(clean_state).iterdir()) == []


def test_job_not_found(client):
    assert client.get("/api/jobs/nope").status_code == 404
    assert client.get("/api/jobs/nope/file").status_code == 404


def test_body_too_large(client):
    r = client.post("/api/info", content=b'{"url":"https://example.com/' + b"a" * 20000 + b'"}',
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 413


def test_make_tmpdir_creates_missing_root(tmp_path, monkeypatch):
    # على Render يُركَّب /tmp فارغًا وقت التشغيل فلا يوجد جذر المؤقتات
    root = tmp_path / "missing" / "nazzilha"
    monkeypatch.setattr(main, "TMP_ROOT", str(root))
    d = main._make_tmpdir("t-")
    assert d.is_dir() and d.parent == root


# ---- هوية وPWA ----
def test_manifest(client):
    r = client.get("/manifest.json")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/manifest+json")
    data = r.json()
    assert data["name"] == "نزّلها." and data["short_name"] == "نزّلها."
    assert data["dir"] == "rtl" and data["lang"] == "ar"
    assert data["display"] == "standalone"
    sizes = {icon["sizes"] for icon in data["icons"]}
    assert {"192x192", "512x512"} <= sizes


@pytest.mark.parametrize("path", ["/apple-touch-icon.png", "/icon-192.png",
                                  "/icon-512.png", "/favicon.png"])
def test_identity_icons(client, path):
    r = client.get(path)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/png")
    assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(r.content) > 1000


def test_index_identity_and_history_markup(client):
    html = client.get("/").text
    assert 'rel="manifest"' in html and 'rel="apple-touch-icon"' in html
    assert 'href="/favicon.png"' in html and 'src="/icon-192.png"' in html
    assert 'placeholder="الصق رابط الفيديو هنا..."' in html
    assert 'id="clearBtn"' in html and 'id="pasteBtn"' in html
    assert "اللي حملته" in html and "localStorage" in html
    for platform in ("يوتيوب", "إنستغرام", "تيك توك"):
        assert platform in html


def test_cors_capacitor_origins_only(client):
    for origin in ("capacitor://localhost", "https://localhost"):
        r = client.get("/api/health", headers={"Origin": origin})
        assert r.headers.get("access-control-allow-origin") == origin
        pre = client.options(
            "/api/jobs",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert pre.status_code == 200
        assert pre.headers.get("access-control-allow-origin") == origin
    r = client.get("/api/health", headers={"Origin": "https://evil.example.com"})
    assert "access-control-allow-origin" not in r.headers


def test_native_app_wiring_in_index(client):
    html = client.get("/").text
    assert "isNativePlatform" in html
    assert "https://nazzilha-afcd.onrender.com" in html
    assert "MediaSaver" in html and "saveVideo" in html
    assert "FileTransfer" in html and "downloadFile" in html
    assert "انحفظ الفيديو في الاستديو" in html
    assert "navigator.canShare" in html


# ---- اختصار آيفون (حفظ في الاستديو) ----
def test_shortcut_download_and_cleanup(client, clean_state):
    r = client.get("/api/shortcut", params={"url": "https://example.com/v", "quality": "720"})
    assert r.status_code == 200
    assert r.content == FakeYDL.file_bytes
    assert r.headers["content-type"].startswith("video/mp4")
    cd = r.headers["content-disposition"]
    assert cd.startswith("attachment;")
    assert ".mp4" in cd
    assert list(Path(clean_state).iterdir()) == []  # حُذفت المؤقتات بعد الإرسال


def test_shortcut_default_quality_best(client, clean_state):
    r = client.get("/api/shortcut", params={"url": "https://example.com/v"})
    assert r.status_code == 200
    assert r.content == FakeYDL.file_bytes
    assert list(Path(clean_state).iterdir()) == []


@pytest.mark.parametrize("quality", ["audio", "4k", "best; rm -rf"])
def test_shortcut_rejects_non_video_quality(client, quality):
    r = client.get("/api/shortcut", params={"url": "https://example.com/v", "quality": quality})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_quality"
    assert "الاستديو" in r.json()["error"]["message"]


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/admin",
    "http://169.254.169.254/latest/meta-data/",
    "https://evil.example.com/v",
    "",
])
def test_shortcut_rejects_internal_url(client, url):
    r = client.get("/api/shortcut", params={"url": url, "quality": "best"})
    assert r.status_code in (400, 422)
    assert r.json()["error"]["message"]  # خطأ عربي واضح


def test_shortcut_failure_cleanup(client, clean_state):
    FakeYDL.download_error = Exception("HTTP Error 403: Forbidden")
    r = client.get("/api/shortcut", params={"url": "https://example.com/v", "quality": "best"})
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "platform_blocked"
    assert list(Path(clean_state).iterdir()) == []  # حُذفت المؤقتات بعد الفشل


def test_shortcut_page_and_index_link(client):
    r = client.get("/shortcut")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    for needle in ("حفظ في ألبوم الصور", "Save to Photo Album", "ترميز URL",
                   "الحصول على محتويات URL", "/api/shortcut?url=", "quality=best",
                   "حمّل فقط ما تملك حق تحميله"):
        assert needle in r.text
    home = client.get("/")
    assert 'href="/shortcut"' in home.text
    assert "اختصار آيفون: حفظ مباشر في الاستديو" in home.text


def test_pwa_stays_in_app_markup(client):
    home = client.get("/").text
    # شريط سفلي بزر رجوع + Toast + زر حفظ جاهز + تحذير حجم كبير
    for needle in ('id="backBtn"', "رجوع", 'id="toast"', 'id="saveReadyBtn"',
                   "حفظ في الاستديو", 'id="largeWarn"', "متابعة التنزيل رغم الحجم",
                   "safe-area-inset-bottom", "showToast", "fetchFileBlob",
                   "getReader", "AbortController"):
        assert needle in home
    # لا تنقّل أبدًا لرابط الملف (لا عارض ملء شاشة داخل PWA)
    assert "a.href = API_BASE + filePath" not in home
    assert "window.location" not in home
    # إلغاء المشاركة يبقي الملف جاهزًا بزر واضح
    assert "أُلغيت المشاركة" in home


def test_bundle_id_fixed_everywhere():
    """Bundle ID ثابت com.nazzilha.app في كل المواضع — شرط التجديد المجاني الآمن."""
    import json as _json
    root = Path(__file__).resolve().parent.parent
    config = _json.loads((root / "capacitor.config.json").read_text(encoding="utf-8"))
    assert config["appId"] == "com.nazzilha.app"
    prepare = (root / "scripts" / "prepare-ios.mjs").read_text(encoding="utf-8")
    assert 'const APP_ID = "com.nazzilha.app"' in prepare
    assert "PRODUCT_BUNDLE_IDENTIFIER" in prepare
    workflow = (root / ".github" / "workflows" / "ios-build.yml").read_text(encoding="utf-8")
    assert "com.nazzilha.app" in workflow
    assert "nazzilha-unsigned.ipa" in workflow
    assert "CODE_SIGNING_ALLOWED=NO" in workflow
    assert not (root / ".github" / "workflows" / "ios.yml").exists()


def test_history_export_import_markup(client):
    home = client.get("/").text
    for needle in ('id="exportHistoryBtn"', "تصدير السجل (JSON)",
                   'id="importHistoryBtn"', "استيراد السجل",
                   'id="importHistoryFile"', "validateImportedHistory",
                   "mergeHistory", "HISTORY_IMPORT_MAX_BYTES",
                   "com.nazzilha.app"):
        assert needle in home


# ------------------------------------------------ لصق ذكي وتحسينات جوال
@pytest.mark.parametrize("text,expected", [
    ("https://example.com/watch?v=1", "https://example.com/watch?v=1"),
    ("شوف هالمقطع https://vt.tiktok.com/abc123/ يجنن 🔥",
     "https://vt.tiktok.com/abc123/"),
    ("Check this out: https://youtu.be/xyz789?si=abc via @YouTube",
     "https://youtu.be/xyz789?si=abc"),
    ("(https://example.com/video)", "https://example.com/video"),
    ("رابط: https://example.com/video.", "https://example.com/video"),
    ("https://example.com/a_(b) نهاية", "https://example.com/a_(b)"),
    ("ما فيه رابط هنا", "ما فيه رابط هنا"),
])
def test_extract_url_from_share_text(text, expected):
    assert main.extract_url_from_text(text) == expected


def test_validate_url_accepts_share_text():
    url = main.validate_url("عنوان المقطع https://example.com/watch?v=9 شوفه")
    assert url == "https://example.com/watch?v=9"


def test_validate_url_share_text_still_blocks_internal():
    with pytest.raises(main.ApiError):
        main.validate_url("شوف http://127.0.0.1/admin بسرعة")


def test_info_accepts_share_text(client):
    r = client.post("/api/info", json={
        "url": "مقطع رهيب https://example.com/watch?v=9 لا يفوتك",
    })
    assert r.status_code == 200
    assert r.json()["title"] == SAMPLE_INFO["title"]


def test_mobile_convenience_markup(client):
    home = client.get("/").text
    for needle in ("extractUrl", 'addEventListener("paste"',
                   "nazzilha-quality", "nazzilha-last-url",
                   'id="retryBtn"', "حاول مرة ثانية",
                   "السيرفر يصحى", "نزّله مرة ثانية",
                   "visibilitychange", "navigator.vibrate"):
        assert needle in home


def test_index_no_cache_header(client):
    r = client.get("/")
    assert r.headers.get("cache-control") == "no-cache"


def test_service_worker_route(client):
    r = client.get("/sw.js")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/javascript")
    assert r.headers.get("cache-control") == "no-cache"
    assert r.headers.get("service-worker-allowed") == "/"
    # بصمة النسخة مستبدلة فعليًا، لا placeholder يصل المتصفح
    assert "__CACHE_VERSION__" not in r.text
    assert "nazzilha-shell-" in r.text


def test_service_worker_never_caches_api(client):
    sw = client.get("/sw.js").text
    # طلبات API تمر للشبكة دون اعتراض أو تخزين
    assert 'url.pathname.startsWith("/api/")' in sw
    # هيكل التطبيق فقط في قائمة التخزين
    for shell in ('"/"', '"/manifest.json"', '"/apple-touch-icon.png"',
                  '"/icon-192.png"', '"/icon-512.png"', '"/favicon.png"'):
        assert shell in sw
    assert "/api/health" not in sw
    assert ".mp4" not in sw


def test_service_worker_fallback_and_cleanup(client):
    sw = client.get("/sw.js").text
    # صفحة عربية وإعادة محاولة عند 502 بلا كاش، وحذف الكاشات القديمة
    assert "السيرفر يصحى" in sw
    assert "res.status === 502" in sw
    assert "caches.delete" in sw
    assert "skipWaiting" in sw
    assert "clients.claim" in sw


def test_index_registers_service_worker_safely(client):
    home = client.get("/").text
    assert 'navigator.serviceWorker.register("/sw.js", { scope: "/" })' in home
    # لا تسجيل داخل Capacitor، وحارس للمتصفحات القديمة
    assert '!IS_NATIVE && "serviceWorker" in navigator' in home


def test_api_wake_retry_markup(client):
    home = client.get("/").text
    assert "WAKE_RETRY_DELAYS_MS" in home
    assert "السيرفر يصحى… نكمل تلقائيًا" in home
    # بدء مهمة التحميل لا يُعاد تلقائيًا حتى لا تتكرر مهمة
    assert 'path === "/api/info"' in home
