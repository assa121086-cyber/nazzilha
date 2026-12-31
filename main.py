#!/usr/bin/env python3
"""
نزّلها — موقع تحميل فيديو (FastAPI + yt-dlp + FFmpeg)

- POST /api/info            : استخراج بيانات الفيديو والجودات المتاحة (حتى 1080p)
- POST /api/download        : تحميل مباشر من السيرفر وإرسال الملف كمرفق
- GET  /api/shortcut        : مثل التحميل المباشر لكن GET لاختصار آيفون (حفظ في الاستديو)
- GET  /shortcut            : صفحة إرشاد إنشاء اختصار آيفون
- POST /api/jobs            : بدء مهمة تحميل مع تتبّع التقدّم (تستخدمها الواجهة)
- GET  /api/jobs/{id}       : حالة المهمة ونسبة التقدّم
- GET  /api/jobs/{id}/file  : تنزيل الملف الجاهز (مرة واحدة، ثم يُحذف)
- DELETE /api/jobs/{id}     : إلغاء مهمة جارية
- GET  /api/health          : فحص الصحة والحدود

لا يتجاوز هذا الموقع تسجيل الدخول أو الحظر أو DRM إطلاقًا، ولا يستخدم كوكيز.
حمّل فقط ما تملك حق تحميله.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import ipaddress
import logging
import mimetypes
import os
import re
import shutil
import socket
import tempfile
import threading
import time
import unicodedata
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote, urljoin, urlparse

import yt_dlp
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("nazzilha")

BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML = BASE_DIR / "index.html"
SHORTCUT_HTML = BASE_DIR / "shortcut.html"
SERVICE_WORKER_JS = BASE_DIR / "sw.js"


# ---------------------------------------------------------------------------
# الإعدادات (متغيرات بيئة — موثقة في README)
# ---------------------------------------------------------------------------
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        log.warning("قيمة غير صالحة لـ %s، يُستخدم الافتراضي %s", name, default)
        return default


MAX_DURATION_SEC = _env_int("MAX_DURATION_SEC", 1800)          # 30 دقيقة
MAX_FILESIZE_MB = _env_int("MAX_FILESIZE_MB", 300)             # 300MB
MAX_FILESIZE_BYTES = MAX_FILESIZE_MB * 1024 * 1024
RATE_LIMIT_INFO = _env_int("RATE_LIMIT_INFO_PER_MIN", 20)      # طلبات info لكل IP/دقيقة
RATE_LIMIT_DOWNLOAD = _env_int("RATE_LIMIT_DOWNLOAD_PER_MIN", 10)
RATE_LIMIT_WINDOW_SEC = _env_int("RATE_LIMIT_WINDOW_SEC", 60)
MAX_CONCURRENT_DOWNLOADS = _env_int("MAX_CONCURRENT_DOWNLOADS", 2)
MAX_CONCURRENT_PER_IP = _env_int("MAX_CONCURRENT_PER_IP", 1)
DOWNLOAD_TIMEOUT_SEC = _env_int("DOWNLOAD_TIMEOUT_SEC", 900)
JOB_TTL_SEC = _env_int("JOB_TTL_SEC", 600)                     # بقاء الملف الجاهز قبل حذفه
TRUST_PROXY = os.environ.get("TRUST_PROXY", "0").strip() in ("1", "true", "True")
TMP_ROOT = os.environ.get("DOWNLOAD_TMP_DIR", "").strip() or None
MAX_URL_LENGTH = 2048


def _make_tmpdir(prefix: str) -> Path:
    """ينشئ مجلدًا مؤقتًا، مع إنشاء جذر المؤقتات إن غاب.

    على Render يُركَّب /tmp فارغًا وقت التشغيل، فالمجلد المنشأ في
    Dockerfile وقت البناء لا يكون موجودًا؛ لذلك ننشئه هنا دائمًا.
    """
    if TMP_ROOT:
        Path(TMP_ROOT).mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=TMP_ROOT))
ALLOWED_QUALITIES = ("best", "1080", "720", "480", "360", "audio")
# اختصار آيفون يحفظ في الاستديو (Photos) فلا صوت MP3 فيه
SHORTCUT_QUALITIES = ("best", "1080", "720", "480", "360")


# ---------------------------------------------------------------------------
# أخطاء عربية مصنّفة (لا تسرّب أي تفاصيل داخلية)
# ---------------------------------------------------------------------------
class ApiError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, retry_after: Optional[int] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retry_after = retry_after


def err_invalid_url() -> ApiError:
    return ApiError("invalid_url", "الرابط غير صالح. الصق رابط فيديو كاملًا يبدأ بـ http أو https.", 422)


def err_unsupported() -> ApiError:
    return ApiError("unsupported_url", "هذا الرابط غير مدعوم أو لا يحتوي على فيديو قابل للتحميل.", 422)


def err_private() -> ApiError:
    return ApiError(
        "private_or_login",
        "هذا المحتوى خاص أو يتطلب تسجيل دخول، ولا يمكن تحميله من هنا.",
        403,
    )


def err_platform_blocked() -> ApiError:
    return ApiError(
        "platform_blocked",
        "المنصة رفضت الطلب حاليًا (حظر أو تقييد من جهتها). جرّب لاحقًا أو جرّب رابطًا آخر.",
        502,
    )


def err_not_found() -> ApiError:
    return ApiError("not_found", "الفيديو غير موجود أو حُذف من المنصة.", 404)


def err_network() -> ApiError:
    return ApiError("network_error", "تعذّر الوصول إلى المنصة. تحقق من الرابط وحاول مرة أخرى.", 502)


def err_timeout() -> ApiError:
    return ApiError("timeout", "استغرق الطلب وقتًا طويلًا. حاول مرة أخرى.", 504)


def err_too_long() -> ApiError:
    mins = max(1, MAX_DURATION_SEC // 60)
    return ApiError("too_long", f"الفيديو أطول من الحد المسموح ({mins} دقيقة).", 422)


def err_too_large() -> ApiError:
    return ApiError("too_large", f"حجم الفيديو أكبر من الحد المسموح ({MAX_FILESIZE_MB}MB). جرّب جودة أقل.", 413)


def err_rate_limited(retry_after: int) -> ApiError:
    return ApiError(
        "rate_limited",
        "طلبات كثيرة في وقت قصير. انتظر قليلًا ثم حاول مرة أخرى.",
        429,
        retry_after=max(1, retry_after),
    )


def err_busy() -> ApiError:
    return ApiError(
        "too_many_concurrent",
        "السيرفر مشغول بتحميلات أخرى الآن، أو لديك تحميل جارٍ بالفعل. انتظر حتى ينتهي ثم حاول.",
        429,
        retry_after=15,
    )


# أنماط تصنيف أخطاء yt-dlp — تُفحص بالترتيب (الأخص أولًا)
_ERROR_PATTERNS: list[tuple[tuple[str, ...], Callable[[], ApiError]]] = [
    (("drm", "protected content"), lambda: ApiError(
        "drm_protected", "هذا المحتوى محمي (DRM) ولا يمكن تحميله.", 403)),
    (("private video", "this video is private", "sign in to confirm", "login required",
      "please log in", "log in to", "members-only", "members only", "join this channel",
      "age-restricted", "age restricted", "confirm your age", "requires authentication",
      "not available for your account", "this content isn't available", "this content is not available"),
     err_private),
    (("http error 429", "too many requests", "rate limit", "captcha", "confirm you're not a bot",
      "confirm you are not a bot", "bot detection", "http error 403", "403: forbidden",
      "forbidden", "blocked", "geo-restricted", "geo restricted", "not available in your country",
      "not made this video available in your country"),
     err_platform_blocked),
    (("http error 404", "404: not found", "video unavailable", "does not exist",
      "has been removed", "no longer available", "this video has been removed",
      "account associated with this video has been terminated"),
     err_not_found),
    (("unsupported url", "no suitable extractor", "is not a valid url", "invalid url",
      "unable to extract", "no video formats found", "requested format is not available"),
     err_unsupported),
    (("file is larger than max-filesize", "larger than max-filesize", "max-filesize"),
     err_too_large),
    (("timed out", "timeout", "urlopen error", "connection", "network", "eof occurred",
      "temporary failure", "name or service not known", "getaddrinfo failed",
      "ssl", "certificate", "http error 5"),
     err_network),
]


def classify_error(exc: BaseException) -> ApiError:
    """حوّل أي استثناء من yt-dlp/الشبكة إلى رسالة عربية آمنة."""
    if isinstance(exc, ApiError):
        return exc
    msg = str(exc).lower()
    for needles, factory in _ERROR_PATTERNS:
        if any(n in msg for n in needles):
            return factory()
    log.warning("خطأ غير مصنّف من yt-dlp: %s", type(exc).__name__)
    return ApiError("download_failed", "تعذّر إتمام الطلب. تحقق من الرابط وحاول مرة أخرى.", 502)


# ---------------------------------------------------------------------------
# حماية SSRF: التحقق من الرابط وحلّ DNS ورفض العناوين الداخلية
# ---------------------------------------------------------------------------
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".corp", ".intranet")


def _ip_is_public(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    # is_global يرفض الخاص/loopback/link-local/reserved/multicast/المشترك
    return bool(ip.is_global) and not (
        ip.is_private or ip.is_loopback or ip.is_link_local
        or ip.is_reserved or ip.is_multicast or ip.is_unspecified
    )


def _resolve_host(hostname: str) -> list[str]:
    infos = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
    return sorted({info[4][0] for info in infos})


_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'«»]+", re.IGNORECASE)
_URL_TRAILING_PUNCT = ".,;:!?؟،؛…"


def extract_url_from_text(raw: str) -> str:
    """يستخرج أول رابط http(s) من نص مشاركة طويل فيه كلام حول الرابط.

    نصوص المشاركة من المنصات تأتي غالبًا بعنوان وكلام قبل الرابط وبعده؛
    نأخذ الرابط وحده ونقصّ علامات الترقيم والأقواس الملتصقة بآخره.
    """
    if not isinstance(raw, str):
        return ""
    match = _URL_IN_TEXT_RE.search(raw)
    if not match:
        return raw.strip()
    url = match.group(0)
    # أقواس الإغلاق الملتصقة من النص المحيط (ما لم تكن متوازنة داخل الرابط)
    for opener, closer in (("(", ")"), ("[", "]"), ("{", "}")):
        while url.endswith(closer) and url.count(closer) > url.count(opener):
            url = url[:-1]
    return url.rstrip(_URL_TRAILING_PUNCT)


def validate_url(raw: str) -> str:
    """تحقق صارم من الرابط قبل تمريره إلى yt-dlp. يرفع ApiError عند الرفض."""
    if not isinstance(raw, str):
        raise err_invalid_url()
    url = extract_url_from_text(raw)
    if not url or len(url) > MAX_URL_LENGTH or any(ord(c) < 0x20 or c == " " for c in url):
        raise err_invalid_url()
    try:
        parsed = urlparse(url)
    except ValueError:
        raise err_invalid_url()
    if parsed.scheme not in ("http", "https"):
        raise err_invalid_url()
    if parsed.username or parsed.password:
        raise err_invalid_url()
    hostname = parsed.hostname
    if not hostname:
        raise err_invalid_url()
    try:
        port = parsed.port
    except ValueError:
        raise err_invalid_url()
    if port is not None and port not in (80, 443):
        raise err_invalid_url()

    host = hostname.rstrip(".").lower()
    if host in ("localhost",) or host.endswith(_BLOCKED_SUFFIXES):
        raise err_invalid_url()
    # اسم مضيف بلا نقطة = اسم داخلي غالبًا (إلا إذا كان IP)
    is_ip_literal = True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        is_ip_literal = False
    if not is_ip_literal and "." not in host:
        raise err_invalid_url()
    if is_ip_literal:
        if not _ip_is_public(host):
            raise err_invalid_url()
        return url
    # حلّ DNS ورفض إن كان أي عنوان ناتج غير عام
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except (UnicodeError, ValueError):
        raise err_invalid_url()
    try:
        addresses = _resolve_host(ascii_host)
    except (socket.gaierror, UnicodeError, OSError):
        raise err_network()
    if not addresses or not all(_ip_is_public(a) for a in addresses):
        raise err_invalid_url()
    return url


def _head_request(url: str, timeout: float = 8.0) -> tuple[int, Optional[str]]:
    """طلب HEAD (أو GET خفيف عند رفض HEAD) دون اتباع إعادة التوجيه."""
    parsed = urlparse(url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; Nazzilha/1.0)",
        "Accept": "*/*",
        "Connection": "close",
    }
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    for method in ("HEAD", "GET"):
        conn = conn_cls(host, port, timeout=timeout)
        try:
            extra = {"Range": "bytes=0-0"} if method == "GET" else {}
            conn.request(method, path, headers={**headers, **extra})
            resp = conn.getresponse()
            status = resp.status
            location = resp.getheader("Location")
            resp.close()
            if method == "HEAD" and status in (405, 501) and not location:
                continue  # جرّب GET
            return status, location
        except Exception:
            return 0, None
        finally:
            try:
                conn.close()
            except Exception:
                pass
    return 0, None


def preflight_redirects(url: str, max_hops: int = 5) -> str:
    """
    تابع سلسلة إعادة التوجيه يدويًا وتحقق من كل قفزة قبل أن يراها yt-dlp.
    إن فشل الفحص المسبق شبكيًا نُكمل (yt-dlp سيُظهر الخطأ الحقيقي)،
    لكن أي قفزة مرصودة إلى عنوان داخلي تُرفض فورًا.
    ملاحظة موثقة في README: روابط الوسائط الداخلية التي تولّدها المنصة
    نفسها داخل yt-dlp لا تمرّ من هنا، ويبقى احتمال DNS rebinding (TOCTOU).
    """
    current = url
    for _ in range(max_hops):
        status, location = _head_request(current)
        if status in (301, 302, 303, 307, 308) and location:
            nxt = urljoin(current, location)
            validate_url(nxt)  # يرفع ApiError إن كانت القفزة داخلية/غير آمنة
            current = nxt
            continue
        return current
    return current


# ---------------------------------------------------------------------------
# حدّ الطلبات لكل IP (ذاكرة محلية — نسخة سيرفر واحدة؛ انظر README)
# ---------------------------------------------------------------------------
class RateLimiter:
    def __init__(self) -> None:
        self._hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, ip: str, bucket: str, limit: int, window: int = RATE_LIMIT_WINDOW_SEC) -> None:
        now = time.monotonic()
        key = (ip, bucket)
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= now - window:
                q.popleft()
            if len(q) >= limit:
                retry = int(window - (now - q[0])) + 1
                raise err_rate_limited(retry)
            q.append(now)
            # تنظيف خفيف حتى لا تنمو الذاكرة بلا حد
            if len(self._hits) > 10000:
                empty = [k for k, v in self._hits.items() if not v]
                for k in empty[:5000]:
                    del self._hits[k]


rate_limiter = RateLimiter()


# ---------------------------------------------------------------------------
# حدّ التحميلات المتزامنة (عالمي + لكل IP)
# ---------------------------------------------------------------------------
class DownloadSlots:
    def __init__(self, global_limit: int, per_ip_limit: int) -> None:
        self._sem = threading.BoundedSemaphore(global_limit)
        self._per_ip_limit = per_ip_limit
        self._per_ip: dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()

    def acquire(self, ip: str) -> None:
        with self._lock:
            if self._per_ip[ip] >= self._per_ip_limit:
                raise err_busy()
            if not self._sem.acquire(blocking=False):
                raise err_busy()
            self._per_ip[ip] += 1

    def release(self, ip: str) -> None:
        with self._lock:
            if self._per_ip.get(ip, 0) > 0:
                self._per_ip[ip] -= 1
                if self._per_ip[ip] == 0:
                    del self._per_ip[ip]
                self._sem.release()


download_slots = DownloadSlots(MAX_CONCURRENT_DOWNLOADS, MAX_CONCURRENT_PER_IP)


def client_ip(request: Request) -> str:
    if TRUST_PROXY:
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            first = xff.split(",")[0].strip()
            try:
                ipaddress.ip_address(first)
                return first
            except ValueError:
                pass
    return request.client.host if request.client else "unknown"


# ---------------------------------------------------------------------------
# اسم ملف آمن + Content-Disposition يدعم العربية (RFC 5987)
# ---------------------------------------------------------------------------
def sanitize_filename(title: str, ext: str) -> str:
    name = unicodedata.normalize("NFC", title or "")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', " ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if len(name) > 100:
        name = name[:100].rstrip(" .")
    if not name:
        name = "nazzilha-video"
    ext = re.sub(r"[^a-zA-Z0-9]", "", ext or "mp4").lower() or "mp4"
    return f"{name}.{ext}"


def content_disposition(filename: str) -> str:
    ascii_fallback = filename.encode("ascii", "ignore").decode("ascii")
    ascii_fallback = re.sub(r"\s+", " ", ascii_fallback).strip()
    stem = ascii_fallback.rsplit(".", 1)[0] if "." in ascii_fallback else ascii_fallback
    if not re.search(r"[A-Za-z0-9]", stem):
        ext = filename.rsplit(".", 1)[-1] if "." in filename else "mp4"
        ascii_fallback = f"nazzilha-video.{ext}"
    encoded = quote(filename, safe="")
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"


# ---------------------------------------------------------------------------
# yt-dlp: استخراج البيانات والتحميل
# ---------------------------------------------------------------------------
def _base_ydl_opts() -> dict[str, Any]:
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "retries": 2,
        "fragment_retries": 2,
        "concurrent_fragment_downloads": 2,
        # لا كوكيز، لا تجاوز حظر/تسجيل دخول، لا DRM
        "nocheckcertificate": False,
    }


def _check_info_limits(info: dict[str, Any]) -> None:
    if info.get("_type") == "playlist" or info.get("entries") is not None:
        raise ApiError(
            "playlist_not_supported",
            "هذا رابط قائمة تشغيل. الصق رابط فيديو واحد محدد.",
            422,
        )
    if info.get("is_live"):
        raise ApiError("live_not_supported", "البث المباشر غير مدعوم. انتظر انتهاءه ثم جرّب.", 422)
    duration = info.get("duration")
    if duration and duration > MAX_DURATION_SEC:
        raise err_too_long()


def extract_info(url: str) -> dict[str, Any]:
    opts = {**_base_ydl_opts(), "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except ApiError:
        raise
    except Exception as exc:  # yt-dlp يرمي أنواعًا متعددة
        raise classify_error(exc)
    if not info:
        raise err_unsupported()
    _check_info_limits(info)
    return info


def _format_selector(quality: str) -> str:
    if quality == "audio":
        return "ba/b"
    height = 1080 if quality == "best" else int(quality)
    # تفضيل H.264+AAC لتوافق MP4، ثم أي صيغة حتى الارتفاع المطلوب
    return (
        f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]"
        f"/bv*[height<={height}]+ba"
        f"/b[height<={height}][ext=mp4]"
        f"/b[height<={height}]"
        f"/b"
    )


def _estimate_size(info: dict[str, Any], quality: str) -> Optional[int]:
    formats = info.get("formats") or []
    if not formats:
        size = info.get("filesize") or info.get("filesize_approx")
        return int(size) if size else None
    if quality == "audio":
        audios = [f for f in formats if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none")]
        sizes = [f.get("filesize") or f.get("filesize_approx") for f in audios]
        sizes = [s for s in sizes if s]
        return int(max(sizes)) if sizes else None
    height_cap = 1080 if quality == "best" else int(quality)
    videos = [f for f in formats if (f.get("height") or 0) <= height_cap and f.get("vcodec") not in (None, "none")]
    if not videos:
        return None
    best_video = max(videos, key=lambda f: (f.get("height") or 0, f.get("tbr") or 0))
    total = best_video.get("filesize") or best_video.get("filesize_approx")
    if not total:
        return None
    total = int(total)
    if best_video.get("acodec") in (None, "none"):
        audios = [f for f in formats if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none")]
        a_sizes = [f.get("filesize") or f.get("filesize_approx") for f in audios]
        a_sizes = [s for s in a_sizes if s]
        if a_sizes:
            total += int(max(a_sizes))
    return total


def available_qualities(info: dict[str, Any]) -> list[dict[str, Any]]:
    formats = info.get("formats") or []
    heights = [f.get("height") for f in formats if f.get("height") and f.get("vcodec") not in (None, "none")]
    max_height = min(max(heights), 1080) if heights else None
    qualities: list[dict[str, Any]] = []
    labels = {"best": "أفضل جودة", "1080": "1080p", "720": "720p",
              "480": "480p", "360": "360p", "audio": "صوت فقط MP3"}
    # إن لم تُعرف الارتفاعات (رابط ملف مباشر مثلًا) نعرض «أفضل جودة» فقط
    order = ["best", "1080", "720", "480", "360"] if max_height is not None else ["best"]
    for q in order:
        if q != "best" and int(q) > max_height:
            continue
        est = _estimate_size(info, q)
        qualities.append({
            "value": q,
            "label": labels[q],
            "approx_size_mb": round(est / (1024 * 1024), 1) if est else None,
        })
    est = _estimate_size(info, "audio")
    qualities.append({
        "value": "audio",
        "label": labels["audio"],
        "approx_size_mb": round(est / (1024 * 1024), 1) if est else None,
    })
    return qualities


def format_duration(seconds: Optional[float]) -> Optional[str]:
    if not seconds:
        return None
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def public_info(info: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": info.get("title") or "فيديو بدون عنوان",
        "thumbnail": info.get("thumbnail"),
        "duration": info.get("duration"),
        "duration_text": format_duration(info.get("duration")),
        "platform": info.get("extractor_key") or info.get("ie_key") or info.get("extractor") or "—",
        "uploader": info.get("uploader") or info.get("channel"),
        "qualities": available_qualities(info),
        "limits": {"max_duration_sec": MAX_DURATION_SEC, "max_filesize_mb": MAX_FILESIZE_MB},
    }


@dataclass
class DownloadResult:
    filepath: Path
    filename: str
    title: str


def run_download(
    url: str,
    quality: str,
    dest_dir: Path,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    cancel_flag: Optional[threading.Event] = None,
) -> DownloadResult:
    """تحميل فعلي (يُستدعى من خيط عامل). يدمج الصوت والفيديو بـFFmpeg."""
    if quality not in ALLOWED_QUALITIES:
        raise ApiError("invalid_quality", "جودة غير صالحة.", 422)
    info = extract_info(url)
    est = _estimate_size(info, quality)
    if est and est > MAX_FILESIZE_BYTES:
        raise err_too_large()

    started = time.monotonic()
    state = {"percent": 0.0}

    def hook(d: dict[str, Any]) -> None:
        if cancel_flag is not None and cancel_flag.is_set():
            raise yt_dlp.utils.DownloadError("cancelled by user")
        if time.monotonic() - started > DOWNLOAD_TIMEOUT_SEC:
            raise yt_dlp.utils.DownloadError("download timeout")
        if progress_cb is None:
            return
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            if total:
                pct = min(99.0, done / total * 100)
                # عند تحميل الصوت بعد الفيديو قد تنخفض النسبة؛ أبقها تصاعدية تقريبًا
                state["percent"] = max(state["percent"], pct) if pct >= state["percent"] - 40 else state["percent"]
                progress_cb(round(state["percent"], 1), "downloading")
        elif d.get("status") == "finished":
            progress_cb(99.0, "merging")

    def pp_hook(d: dict[str, Any]) -> None:
        if progress_cb and d.get("status") == "started":
            progress_cb(99.0, "merging")

    opts: dict[str, Any] = {
        **_base_ydl_opts(),
        "format": _format_selector(quality),
        "outtmpl": str(dest_dir / "%(id)s.%(ext)s"),
        "max_filesize": MAX_FILESIZE_BYTES,
        "progress_hooks": [hook],
        "postprocessor_hooks": [pp_hook],
        "restrictfilenames": True,
    }
    if quality == "audio":
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
    else:
        opts["merge_output_format"] = "mp4"

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
    except ApiError:
        raise
    except Exception as exc:
        if cancel_flag is not None and cancel_flag.is_set():
            raise ApiError("cancelled", "أُلغي التحميل.", 409)
        if "download timeout" in str(exc):
            raise err_timeout()
        raise classify_error(exc)

    candidates = [
        p for p in dest_dir.iterdir()
        if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp"))
    ]
    if not candidates:
        raise ApiError("download_failed", "تعذّر إتمام التحميل. حاول مرة أخرى.", 502)
    filepath = max(candidates, key=lambda p: p.stat().st_size)
    if filepath.stat().st_size > MAX_FILESIZE_BYTES:
        raise err_too_large()
    title = info.get("title") or "video"
    filename = sanitize_filename(title, filepath.suffix.lstrip("."))
    if progress_cb:
        progress_cb(100.0, "ready")
    return DownloadResult(filepath=filepath, filename=filename, title=title)


# ---------------------------------------------------------------------------
# المهام (jobs) لتتبّع التقدّم من الواجهة
# ---------------------------------------------------------------------------
@dataclass
class Job:
    id: str
    ip: str
    status: str = "queued"          # queued|downloading|merging|ready|failed|cancelled
    percent: float = 0.0
    error: Optional[dict[str, str]] = None
    filepath: Optional[Path] = None
    filename: Optional[str] = None
    tmpdir: Optional[Path] = None
    created_at: float = field(default_factory=time.monotonic)
    finished_at: Optional[float] = None
    cancel_flag: threading.Event = field(default_factory=threading.Event)
    slot_held: bool = False


jobs: dict[str, Job] = {}
jobs_lock = threading.Lock()


def _cleanup_job(job: Job) -> None:
    if job.tmpdir and job.tmpdir.exists():
        shutil.rmtree(job.tmpdir, ignore_errors=True)
    job.filepath = None
    if job.slot_held:
        download_slots.release(job.ip)
        job.slot_held = False
    with jobs_lock:
        jobs.pop(job.id, None)


def _job_public(job: Job) -> dict[str, Any]:
    return {
        "job_id": job.id,
        "status": job.status,
        "percent": job.percent,
        "error": job.error,
        "filename": job.filename if job.status == "ready" else None,
    }


async def _run_job(job: Job, url: str, quality: str) -> None:
    def progress(pct: float, stage: str) -> None:
        job.percent = pct
        if job.status not in ("ready", "failed", "cancelled"):
            job.status = stage

    try:
        job.status = "downloading"
        result = await asyncio.to_thread(
            run_download, url, quality, job.tmpdir, progress, job.cancel_flag
        )
        job.filepath = result.filepath
        job.filename = result.filename
        job.percent = 100.0
        job.status = "ready"
        job.finished_at = time.monotonic()
        # حرّر خانة التحميل: الملف جاهز الآن وبقاؤه محكوم بـTTL
        if job.slot_held:
            download_slots.release(job.ip)
            job.slot_held = False
    except ApiError as exc:
        job.status = "cancelled" if exc.code == "cancelled" else "failed"
        job.error = {"code": exc.code, "message": exc.message}
        job.finished_at = time.monotonic()
        if job.tmpdir:
            shutil.rmtree(job.tmpdir, ignore_errors=True)
        if job.slot_held:
            download_slots.release(job.ip)
            job.slot_held = False
    except Exception:
        log.exception("فشل غير متوقع في مهمة تحميل")
        job.status = "failed"
        job.error = {"code": "download_failed", "message": "تعذّر إتمام التحميل. حاول مرة أخرى."}
        job.finished_at = time.monotonic()
        if job.tmpdir:
            shutil.rmtree(job.tmpdir, ignore_errors=True)
        if job.slot_held:
            download_slots.release(job.ip)
            job.slot_held = False


async def _cleanup_loop() -> None:
    """حذف دوري للمهام المنتهية/المهجورة وملفاتها المؤقتة."""
    while True:
        await asyncio.sleep(60)
        now = time.monotonic()
        with jobs_lock:
            snapshot = list(jobs.values())
        for job in snapshot:
            expired_ready = (
                job.status == "ready" and job.finished_at
                and now - job.finished_at > JOB_TTL_SEC
            )
            expired_failed = (
                job.status in ("failed", "cancelled") and job.finished_at
                and now - job.finished_at > 300
            )
            stuck = now - job.created_at > DOWNLOAD_TIMEOUT_SEC + 600
            if expired_ready or expired_failed or stuck:
                if job.status in ("queued", "downloading", "merging"):
                    job.cancel_flag.set()
                _cleanup_job(job)


# ---------------------------------------------------------------------------
# تطبيق FastAPI
# ---------------------------------------------------------------------------
from contextlib import asynccontextmanager


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    task = asyncio.create_task(_cleanup_loop())
    if not shutil.which("ffmpeg"):
        log.warning("FFmpeg غير موجود! دمج الصوت والفيديو لن يعمل.")
    yield
    task.cancel()


app = FastAPI(title="نزّلها", docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)

# CORS لتطبيق Capacitor فقط (iOS: capacitor://localhost، Android: https://localhost)
# الموقع نفسه same-origin فلا يحتاجه، ولا نفتحه لأي أصل آخر.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["capacitor://localhost", "https://localhost"],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Content-Type"],
    expose_headers=["Content-Disposition"],
)


@app.exception_handler(ApiError)
async def _api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    headers = {}
    if exc.retry_after:
        headers["Retry-After"] = str(exc.retry_after)
    return JSONResponse(
        status_code=exc.status,
        content={"error": {"code": exc.code, "message": exc.message}},
        headers=headers,
    )


@app.exception_handler(Exception)
async def _unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
    log.exception("خطأ داخلي غير متوقع")
    return JSONResponse(
        status_code=500,
        content={"error": {"code": "internal_error", "message": "حدث خطأ داخلي. حاول مرة أخرى لاحقًا."}},
    )


@app.middleware("http")
async def _security_and_size(request: Request, call_next):
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > 16 * 1024:
        return JSONResponse(
            status_code=413,
            content={"error": {"code": "body_too_large", "message": "الطلب كبير جدًا."}},
        )
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' https: data:; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; "
        "script-src 'self' 'unsafe-inline'; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    return response


# الحد أوسع من حد الرابط نفسه: قد يصل نص مشاركة طويل حول الرابط،
# ويُستخرج الرابط منه ثم يُفحص طوله الصارم في validate_url.
class InfoRequest(BaseModel):
    url: str = Field(..., max_length=8192)


class DownloadRequest(BaseModel):
    url: str = Field(..., max_length=8192)
    quality: str = Field(default="best", max_length=16)


async def _validate_and_preflight(url: str) -> str:
    clean = await asyncio.to_thread(validate_url, url)
    await asyncio.to_thread(preflight_redirects, clean)
    return clean


def _check_quality(quality: str) -> str:
    q = (quality or "best").strip().lower()
    if q not in ALLOWED_QUALITIES:
        raise ApiError("invalid_quality", "جودة غير صالحة. اختر من القائمة المعروضة.", 422)
    return q


def _check_shortcut_quality(quality: str) -> str:
    q = (quality or "best").strip().lower()
    if q not in SHORTCUT_QUALITIES:
        raise ApiError(
            "invalid_quality",
            "جودة غير صالحة لاختصار الآيفون. اختر best أو 1080 أو 720 أو 480 أو 360؛ "
            "الصوت وحده لا يُحفظ في الاستديو، حمّله من الموقع.",
            422,
        )
    return q


@app.get("/")
async def index() -> FileResponse:
    # no-cache: التحديثات تصل PWA فورًا بدل نسخة قديمة محفوظة
    return FileResponse(
        INDEX_HTML,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/sw.js")
async def service_worker() -> Response:
    """Service Worker يفتح PWA من الكاش أثناء نوم السيرفر/502.

    بصمة النسخة من محتوى الصفحة والملف نفسه: أي نشر يغيّر الواجهة
    يغيّر اسم الكاش، فيثبّت المتصفح النسخة الجديدة ويحذف القديمة.
    """
    sw_source = SERVICE_WORKER_JS.read_bytes()
    version = hashlib.sha256(
        INDEX_HTML.read_bytes() + sw_source
    ).hexdigest()[:12]
    body = sw_source.replace(b"__CACHE_VERSION__", version.encode())
    return Response(
        content=body,
        media_type="application/javascript; charset=utf-8",
        headers={
            # المتصفح يفحص تحديث SW كل فتح بدل نسخة محفوظة
            "Cache-Control": "no-cache",
            "Service-Worker-Allowed": "/",
        },
    )


@app.get("/shortcut")
async def shortcut_page() -> FileResponse:
    """صفحة إرشاد إنشاء اختصار آيفون يحفظ الفيديو في الاستديو بضغطة."""
    return FileResponse(SHORTCUT_HTML, media_type="text/html; charset=utf-8")


# ملفات الهوية وPWA (أيقونات مولّدة من أيقونة «نزّلها.» الرسمية)
_IDENTITY_FILES = {
    "/manifest.json": ("manifest.json", "application/manifest+json"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/favicon.png": ("favicon.png", "image/png"),
}


def _identity_route(filename: str, media_type: str):
    async def handler() -> FileResponse:
        return FileResponse(
            BASE_DIR / filename,
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    return handler


for _path, (_filename, _media_type) in _IDENTITY_FILES.items():
    app.get(_path)(_identity_route(_filename, _media_type))


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "limits": {
            "max_duration_sec": MAX_DURATION_SEC,
            "max_filesize_mb": MAX_FILESIZE_MB,
            "max_concurrent_downloads": MAX_CONCURRENT_DOWNLOADS,
        },
    }


@app.post("/api/info")
async def api_info(payload: InfoRequest, request: Request) -> dict[str, Any]:
    rate_limiter.check(client_ip(request), "info", RATE_LIMIT_INFO)
    url = await _validate_and_preflight(payload.url)
    info = await asyncio.to_thread(extract_info, url)
    return public_info(info)


async def _direct_download(raw_url: str, quality: str, request: Request) -> FileResponse:
    """تحميل مباشر متزامن مشترك: حدود وSSRF وحذف مؤقتات ثم إرسال كمرفق."""
    ip = client_ip(request)
    rate_limiter.check(ip, "download", RATE_LIMIT_DOWNLOAD)
    url = await _validate_and_preflight(raw_url)
    download_slots.acquire(ip)
    try:
        tmpdir = _make_tmpdir("nazzilha-")
    except BaseException:
        download_slots.release(ip)
        raise
    try:
        result = await asyncio.to_thread(run_download, url, quality, tmpdir)
    except BaseException:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise
    finally:
        download_slots.release(ip)
    media_type = mimetypes.guess_type(result.filepath.name)[0] or "application/octet-stream"
    return FileResponse(
        result.filepath,
        media_type=media_type,
        headers={"Content-Disposition": content_disposition(result.filename)},
        background=BackgroundTask(shutil.rmtree, tmpdir, ignore_errors=True),
    )


@app.post("/api/download")
async def api_download(payload: DownloadRequest, request: Request) -> FileResponse:
    """تحميل مباشر متزامن: ينتظر اكتمال التحميل ثم يرسل الملف كمرفق."""
    quality = _check_quality(payload.quality)
    return await _direct_download(payload.url, quality, request)


@app.get("/api/shortcut")
async def api_shortcut(request: Request, url: str = "", quality: str = "best") -> FileResponse:
    """GET لاختصار آيفون: يعيد MP4 مباشرة ليحفظه إجراء «حفظ في ألبوم الصور».

    نفس منطق /api/download كاملًا (SSRF وحدود وحذف مؤقتات وأخطاء عربية)،
    لكن بجودات فيديو فقط لأن الصوت لا يدخل الاستديو.
    """
    if not url or len(url) > MAX_URL_LENGTH:
        raise ApiError("invalid_url", "رابط الفيديو مفقود أو طويل جدًا. شارك رابطًا كاملًا يبدأ بـ http أو https.", 422)
    q = _check_shortcut_quality(quality)
    return await _direct_download(url, q, request)


@app.post("/api/jobs", status_code=202)
async def api_create_job(payload: DownloadRequest, request: Request) -> dict[str, Any]:
    ip = client_ip(request)
    rate_limiter.check(ip, "download", RATE_LIMIT_DOWNLOAD)
    quality = _check_quality(payload.quality)
    url = await _validate_and_preflight(payload.url)
    download_slots.acquire(ip)
    job = Job(id=uuid.uuid4().hex, ip=ip, slot_held=True)
    job.tmpdir = _make_tmpdir("nazzilha-job-")
    with jobs_lock:
        jobs[job.id] = job
    asyncio.create_task(_run_job(job, url, quality))
    return _job_public(job)


@app.get("/api/jobs/{job_id}")
async def api_job_status(job_id: str) -> dict[str, Any]:
    with jobs_lock:
        job = jobs.get(job_id)
    if job is None:
        raise ApiError("job_not_found", "المهمة غير موجودة أو انتهت صلاحيتها.", 404)
    return _job_public(job)


@app.get("/api/jobs/{job_id}/file")
async def api_job_file(job_id: str) -> FileResponse:
    with jobs_lock:
        job = jobs.get(job_id)
    if job is None:
        raise ApiError("job_not_found", "المهمة غير موجودة أو انتهت صلاحيتها.", 404)
    if job.status != "ready" or not job.filepath or not job.filepath.exists():
        raise ApiError("job_not_ready", "الملف غير جاهز بعد.", 409)
    media_type = mimetypes.guess_type(job.filepath.name)[0] or "application/octet-stream"
    return FileResponse(
        job.filepath,
        media_type=media_type,
        headers={"Content-Disposition": content_disposition(job.filename or "nazzilha-video.mp4")},
        background=BackgroundTask(_cleanup_job, job),
    )


@app.delete("/api/jobs/{job_id}")
async def api_cancel_job(job_id: str) -> dict[str, Any]:
    with jobs_lock:
        job = jobs.get(job_id)
    if job is None:
        raise ApiError("job_not_found", "المهمة غير موجودة أو انتهت صلاحيتها.", 404)
    if job.status in ("queued", "downloading", "merging"):
        job.cancel_flag.set()
        job.status = "cancelled"
        job.error = {"code": "cancelled", "message": "أُلغي التحميل."}
        job.finished_at = time.monotonic()
    elif job.status == "ready":
        _cleanup_job(job)
        return {"job_id": job_id, "status": "cancelled", "percent": 0, "error": None, "filename": None}
    return _job_public(job)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
