"""Elhoss Downloader — free-tier media downloader.

Single service: FastAPI + yt-dlp + ffmpeg. No database, no permanent
storage: files are downloaded to a temp dir and streamed back, then deleted.
Only for content the user owns or is licensed to download. DRM-protected
sources and anything requiring circumvention are refused.
"""
from __future__ import annotations

import base64
import contextvars
import ipaddress
import json
import math
import os
import re
import shutil
import socket
import subprocess
import tempfile
import unicodedata
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

import yt_dlp
from yt_dlp.utils import DownloadError, ExtractorError

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"

# Render Free: ~512 MB RAM, ephemeral disk, sleeps when idle.
MAX_DURATION_SEC = int(os.getenv("MAX_DURATION_SEC", "3600"))       # 60 min
MAX_FILESIZE_MB = int(os.getenv("MAX_FILESIZE_MB", "400"))
SOCKET_TIMEOUT = int(os.getenv("SOCKET_TIMEOUT", "30"))
# Compatibility transcode budget (only used when no H.264/AAC source exists):
# roughly 10 minutes of 720p, scaled by pixel count, on a small free host.
TRANSCODE_MAX_PIXEL_SECONDS = int(os.getenv(
    "TRANSCODE_MAX_PIXEL_SECONDS", str(1280 * 720 * 600)))
TRANSCODE_TIMEOUT_SEC = int(os.getenv("TRANSCODE_TIMEOUT_SEC", "600"))
MAX_THUMBNAIL_BYTES = 10 * 1024 * 1024
DEFAULT_NAME = "Elhoss Downloader"

app = FastAPI(title="Elhoss Downloader", version="2.2.0")


class TextGZipMiddleware(GZipMiddleware):
    """GZip للنصوص فقط — أبدًا لملفات التحميل (فيديو/صوت) حتى لا نهدر CPU."""

    _TEXT_PATHS = {"/", "/index.html", "/sw.js", "/qr.js",
                   "/manifest.webmanifest"}

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("path") in self._TEXT_PATHS:
            await super().__call__(scope, receive, send)
        else:
            await self.app(scope, receive, send)


app.add_middleware(TextGZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def cache_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/assets/"):
        # أيقونات ولوجو: ثابتة، كاش سنة (ETag من StaticFiles موجود أصلًا)
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif path in ("/qr.js", "/manifest.webmanifest"):
        response.headers["Cache-Control"] = (
            "public, max-age=3600, stale-while-revalidate=86400")
    elif path in ("/", "/index.html", "/sw.js"):
        # الصفحة والـservice worker: إعادة تحقق دائمًا حتى تصل التحديثات فورًا
        response.headers["Cache-Control"] = "no-cache"
    return response


# ---------------------------------------------------------------- helpers
def _is_private_host(host: str) -> bool:
    if host in {"localhost"} or host.endswith(".local"):
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False  # let yt-dlp surface the real network error
    private_nets = [ipaddress.ip_network(n) for n in (
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
        "127.0.0.0/8", "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10",
    )]
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if any(ip in net for net in private_nets):
            return True
    return False


def validate_url(url: str) -> str:
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(422, "الرابط غير صحيح. الصق رابط فيديو كامل يبدأ بـ https://")
    if _is_private_host(parsed.hostname):
        raise HTTPException(422, "هذا الرابط يشير إلى شبكة داخلية ولا يمكن معالجته.")
    return url


_DRM_EXPLICIT = re.compile(
    r"(this (video|content) is drm[ -]protected"
    r"|requested content is drm[ -]protected"
    r"|known to use drm protection"
    r"|drm[ -]protected (content|video|source|stream)"
    r"|only drm[ -]protected formats)")


def is_explicit_drm(exc: Exception) -> bool:
    """True only on unambiguous DRM evidence.

    A bare "drm"/"protected" substring is NOT enough: YouTube runs an
    experiment applying DRM to every video on the tv player client, and
    yt-dlp warnings/errors mention skipped DRM formats for perfectly
    public videos. Treating those as DRM refused public content.
    """
    return bool(_DRM_EXPLICIT.search(str(exc).lower()))


def friendly_error(exc: Exception) -> tuple[int, str]:
    msg = str(exc).lower()
    if is_explicit_drm(exc):
        return 403, "هذا المحتوى محمي بـDRM ولا يمكن تحميله."
    if "sign in to confirm" in msg or "not a bot" in msg or "captcha" in msg:
        return 502, ("المنصة طلبت إثبات أن الطلب ليس آلياً وحظرت عنوان الخادم مؤقتاً. "
                     "جرّب لاحقاً أو جرّب رابطاً آخر — هذا يحدث كثيراً مع YouTube على الخوادم المجانية.")
    if "private" in msg or "login required" in msg or "sign in" in msg or "cookies" in msg:
        return 403, "هذا المحتوى خاص أو يتطلب تسجيل دخول، ولا نعالج المحتوى الخاص."
    if ("age-restricted" in msg or "age restricted" in msg
            or "confirm your age" in msg or "inappropriate for some users" in msg):
        return 403, "هذا المحتوى مقيّد بالعمر ويتطلب تسجيل دخول، فلا يمكن تحميله هنا."
    if "unsupported url" in msg or "no suitable extractor" in msg:
        return 422, "هذه المنصة أو هذا الرابط غير مدعوم حالياً."
    if ("not available in your country" in msg or "not available in your region" in msg
            or "geo" in msg and "restrict" in msg or "region" in msg and "block" in msg):
        return 403, ("هذا الفيديو مقيّد بمنطقة جغرافية ولا يظهر من بلد الخادم. "
                     "جرّب فيديو آخر؛ تغيير الجودة لن يحل هذا النوع من الحظر.")
    if ("video is unavailable" in msg or "video unavailable" in msg
            or "this video is unavailable" in msg or "not available" in msg
            or "removed" in msg or "404" in msg):
        return 404, ("المنصة تقول إن هذا الفيديو غير متاح من عنوان الخادم، رغم أنه قد يعمل عندك: "
                     "غالباً قيود منطقة أو حقوق نشر على بلد الخادم. جرّبنا عملاء مشغّل بديلين ولم يظهر، "
                     "فتغيير الجودة لن يفيد هنا — جرّب فيديو أو رابطاً آخر.")
    if "requested format is not available" in msg or "no video formats" in msg or "format is not available" in msg:
        return 422, "الصيغة المطلوبة غير متاحة لهذا الفيديو. اختر جودة أقل أو الصوت فقط وحاول مرة أخرى."
    if "http error 429" in msg or "too many requests" in msg:
        return 502, ("المنصة حدّدت عدد طلبات الخادم مؤقتاً (429)، وهذا شائع مع "
                     "الترجمات التلقائية المترجمة. انتظر قليلاً وحاول مرة أخرى.")
    if "http error 403" in msg or "403: forbidden" in msg:
        return 502, ("المنصة رفضت طلب الخادم (403). قد يكون حظراً مؤقتاً لعنوان الخادم؛ "
                     "انتظر قليلاً وحاول مرة أخرى أو جرّب رابطاً آخر.")
    if "unable to download" in msg or "urlopen error" in msg or "connection" in msg or "ssl" in msg:
        return 502, "تعذّر الاتصال بالمنصة من الخادم. انتظر قليلاً ثم حاول مرة أخرى."
    if "max-filesize" in msg or "larger than" in msg or "file is larger" in msg:
        return 413, f"حجم الملف أكبر من حد الخطة المجانية ({MAX_FILESIZE_MB} ميجا). اختر جودة أقل."
    if "timed out" in msg or "timeout" in msg:
        return 504, "انتهت مهلة الاتصال بالمنصة. حاول مرة أخرى."
    return 502, "تعذّر جلب هذا الرابط من المنصة. تأكد من الرابط وحاول مرة أخرى."


def _sanitize_stem(text: str, max_len: int = 80) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text[:max_len].strip(" .")


def safe_filename(title: str, ext: str) -> str:
    stem = _sanitize_stem(title or DEFAULT_NAME) or DEFAULT_NAME
    return f"{stem}.{ext}"


def templated_filename(template: str | None, *, title: str | None,
                       quality_label: str, platform: str | None,
                       ext: str) -> str:
    """Apply a user filename template safely.

    Only the four known placeholders are substituted (plain string
    replacement, never str.format, so braces/format specs in the
    template or title cannot do anything), then the whole stem is
    sanitized: path separators and illegal characters removed, no
    leading/trailing dots, length capped. The real extension of the
    produced file is always appended by us.
    """
    if not template or not template.strip():
        return safe_filename(title or DEFAULT_NAME, ext)
    rendered = template
    for placeholder, value in (
            ("{title}", title or DEFAULT_NAME),
            ("{quality}", quality_label),
            ("{platform}", platform or "video"),
            ("{date}", date.today().isoformat())):
        rendered = rendered.replace(placeholder, str(value))
    # A template ending in a media extension would double it.
    rendered = re.sub(r"\.(mp4|mp3|m4a|wav|webm|mkv|mov)$", "",
                      rendered.strip(), flags=re.IGNORECASE)
    stem = _sanitize_stem(rendered, max_len=100)
    if not stem:
        return safe_filename(title or DEFAULT_NAME, ext)
    return f"{stem}.{ext}"


def collect_subtitles(info: dict) -> list[dict]:
    """Subtitle languages for resolve: manual first, then automatic,
    de-duplicated by language code, capped at 60."""
    seen: set[str] = set()
    out: list[dict] = []
    # Within each group, Arabic/English first: automatic captions can
    # list 100+ languages, and a plain first-60 cut would drop common
    # languages that happen to sort late alphabetically.
    priority = {"ar": 0, "en": 1, "en-orig": 2}
    for key, auto in (("subtitles", False), ("automatic_captions", True)):
        subs = info.get(key)
        if not isinstance(subs, dict):
            continue
        ordered = sorted(subs.items(),
                         key=lambda item: priority.get(item[0], 3))
        for lang, entries in ordered:
            if not lang or lang in seen or lang == "live_chat":
                continue
            name = None
            if isinstance(entries, list) and entries:
                first = entries[0]
                if isinstance(first, dict):
                    name = first.get("name")
            seen.add(lang)
            out.append({"lang": lang, "name": name or lang, "auto": auto})
            if len(out) >= 60:
                return out
    return out


POT_BASE_URL = os.getenv("POT_BASE_URL", "http://127.0.0.1:4416")


_POT_SEEN: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "elhoss_pot_seen", default=False)


class _PotLogger:
    """Surface PO-token activity in server logs (never the token itself).

    yt-dlp/plugin debug lines like "[youtube] [pot:bgutil:http]
    Generating a gvs PO Token ..." prove the provider is actually used;
    everything else stays quiet.
    """

    def _emit(self, msg: str) -> None:
        if "PO Token" in msg or "[pot" in msg:
            if "Generating" in msg or "Fetching" in msg:
                _POT_SEEN.set(True)
            # Strip anything token-shaped defensively before logging.
            safe = re.sub(r"[A-Za-z0-9_\-]{40,}", "<redacted>", str(msg))
            print(f"[elhoss-downloader] {safe}", flush=True)

    def debug(self, msg: str) -> None:
        self._emit(msg)

    def info(self, msg: str) -> None:
        self._emit(msg)

    def warning(self, msg: str) -> None:
        self._emit(msg)

    def error(self, msg: str) -> None:
        self._emit(msg)


def base_opts() -> dict:
    return {
        "quiet": True,
        "no_warnings": True,
        # Verbose only feeds our filtering logger (PO-token lines);
        # without it yt-dlp never emits the debug lines that prove a
        # token was minted, so logs could not show token use at all.
        "verbose": True,
        "noplaylist": True,
        "socket_timeout": SOCKET_TIMEOUT,
        "retries": 2,
        "fragment_retries": 2,
        "concurrent_fragment_downloads": 2,  # gentle on 512 MB RAM
        "logger": _PotLogger(),
        # bgutil PO-token provider running beside this app (see
        # Dockerfile/start.sh). Helps YouTube treat requests from the
        # datacenter IP as legitimate; tokens are cached by the
        # provider, so this does not slow every request.
        "extractor_args": {
            "youtubepot-bgutilhttp": {"base_url": [POT_BASE_URL]},
        },
    }


def extract(url: str, download: bool = False, extra: dict | None = None,
            label: str = "default", two_phase: bool = False) -> dict:
    opts = {**base_opts(), **(extra or {})}
    # Deep-merge extractor_args so per-attempt player_client choices do
    # not clobber the PO-token provider config from base_opts.
    merged_args = {k: dict(v) for k, v in base_opts()["extractor_args"].items()}
    for key, val in ((extra or {}).get("extractor_args") or {}).items():
        merged_args.setdefault(key, {}).update(val)
    opts["extractor_args"] = merged_args
    _POT_SEEN.set(False)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            if two_phase and download:
                # Extract first (the phase /api/resolve proves works:
                # metadata + format URLs carrying the GVS PO token),
                # then download from that very info dict via
                # process_info instead of re-extracting. A second
                # extraction is a second chance for the bot wall to
                # fire and can hand back different (SABR/token-less)
                # formats than the ones resolve just showed.
                info = ydl.extract_info(url, download=False)
                if info.get("entries"):
                    entries = [e for e in info["entries"] if e]
                    if not entries:
                        raise RuntimeError("no entries in playlist result")
                    info = entries[0]
                ydl.process_info(info)
                result = info
            else:
                result = ydl.extract_info(url, download=download)
    except Exception as exc:
        print(f"[elhoss-downloader] attempt client={label} "
              f"pot_token={'yes' if _POT_SEEN.get() else 'no'} "
              f"result=failed error={exc}", flush=True)
        raise
    print(f"[elhoss-downloader] attempt client={label} "
          f"pot_token={'yes' if _POT_SEEN.get() else 'no'} "
          f"result=ok download={download}", flush=True)
    return result


YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com",
                 "music.youtube.com", "youtu.be", "www.youtube-nocookie.com"}
# Player clients to retry with when YouTube hides a video or its formats
# from the default client (SABR/region/bot walls differ per client).
# mweb/web first: they are the clients that actually consume PO tokens
# from the bgutil provider (mweb needs a GVS token for its https
# formats; web is SABR-only without one), which is our main defence
# against the datacenter-IP bot wall. The default client set goes
# after them for downloads: resolve succeeding on defaults while the
# download bot-walls is exactly the failure this ordering avoids.
# tv last: YouTube sometimes applies DRM to ALL videos on the tv
# client (yt-dlp issue 12563), so it is the least trustworthy fallback.
YOUTUBE_CLIENTS = ["mweb", "web", "android_vr", "ios", "tv"]
# Clients for which we force PO-token fetching (fetch_pot=always) so a
# GVS token is minted for the media URLs even when yt-dlp's auto policy
# would skip it for this context.
_POT_CLIENTS = {"mweb", "web", "web_safari", "web_music"}


def _client_attempt(client: str | None) -> tuple[str, dict]:
    if client is None:
        return "default", {}
    args: dict = {"player_client": [client]}
    if client in _POT_CLIENTS:
        args["fetch_pot"] = ["always"]
    return client, {"extractor_args": {"youtube": args}}


def extract_with_fallbacks(url: str, download: bool = False,
                           extra: dict | None = None,
                           per_attempt=None,
                           collect_errors: list | None = None) -> dict:
    """Try alternate YouTube player clients until one succeeds.

    Downloads run two-phase (extract, then process_info on the same
    info dict) so they reuse the exact format URLs + GVS PO token
    that extraction produced, instead of re-extracting into a fresh
    bot-wall roll. After the client list, mweb/web are retried once
    more (fresh YoutubeDL instance => fresh token request) before
    giving up; the download caller switches those late attempts to
    progressive formats via per_attempt.
    per_attempt(attempt_index) may return extra opts merged for that
    try (clean output template, format chain, ...).
    The last real error is re-raised so friendly_error can name it.
    If collect_errors is given, every failed attempt's exception is
    appended to it even when a later attempt succeeds.
    """
    host = (urlparse(url).hostname or "").lower()
    if host in YOUTUBE_HOSTS:
        clients: list[str | None] = (
            ["mweb", "web", None, "web_safari", "visionos", "android_vr", "ios", "tv"]
            if download else
            [None, "mweb", "web", "web_safari", "visionos", "android_vr", "ios", "tv"])
        if download:
            # Fresh-token retry of the token clients at the end.
            clients += ["mweb", "web"]
    else:
        clients = [None]
    errors: list[Exception] = []
    for i, client in enumerate(clients):
        label, attempt = _client_attempt(client)
        if i >= len(clients) - 2 and download and host in YOUTUBE_HOSTS:
            label += "-retry"
        opts = {**attempt, **(extra or {})}
        if per_attempt is not None:
            opts.update(per_attempt(i))
        try:
            return extract(url, download=download, extra=opts, label=label,
                           two_phase=download and host in YOUTUBE_HOSTS)
        except Exception as exc:  # yt-dlp raises many shapes
            errors.append(exc)
            if collect_errors is not None:
                collect_errors.append(exc)
            msg = str(exc).lower()
            # No point retrying other clients for these. DRM is NOT in
            # this list: one client (notably tv) can report DRM for a
            # public video while another serves it fine, so every
            # client gets its chance before we classify.
            if any(k in msg for k in ("private video", "login required",
                                      "unsupported url", "max-filesize",
                                      "file is larger")):
                break
            # Three server refusals in a row (bot wall / 403 / 429)
            # mean the IP is refused, not the client: stop burning
            # time on the remaining clients and let the caller engage
            # the public-instance/Cobalt fallback promptly.
            if host in YOUTUBE_HOSTS and len(errors) >= 3 and \
                    all(is_bot_block(e) for e in errors[-3:]):
                break
    assert errors
    # Classify from the aggregate: only call it DRM when EVERY attempt
    # said so explicitly; otherwise surface the last non-DRM error,
    # which names the real blocker (bot wall, region, format, ...).
    non_drm = [e for e in errors if not is_explicit_drm(e)]
    # Prefer a server-refusal error (bot wall / 403 / 429) over
    # whatever the last client happened to say: clients disagree, and
    # surfacing e.g. a trailing format error would hide the refusal
    # that should engage the public-instance fallback in the caller.
    refusals = [e for e in non_drm if is_bot_block(e)]
    if refusals:
        raise refusals[-1]
    raise non_drm[-1] if non_drm else errors[-1]


def check_limits(info: dict) -> None:
    # Refuse as DRM only with unambiguous evidence: an explicit flag
    # AND no playable (non-DRM) format on offer. A stray is_drm/drm
    # flag next to ordinary formats (seen on public YouTube videos via
    # the tv-client DRM experiment) must not refuse public content.
    formats = info.get("formats") or []
    has_playable = any(f.get("has_drm") is False for f in formats)
    all_drm = bool(formats) and all(f.get("has_drm") for f in formats)
    if all_drm or ((info.get("is_drm") or info.get("drm")) and not has_playable):
        raise HTTPException(403, "هذا المحتوى محمي بـDRM ولا يمكن تحميله.")
    duration = info.get("duration")
    if duration and duration > MAX_DURATION_SEC:
        raise HTTPException(
            413,
            f"مدة الفيديو أطول من حد الخطة المجانية ({MAX_DURATION_SEC // 60} دقيقة).",
        )

# ------------------------------------------------- YouTube bot-wall fallback
# When YouTube refuses this server's IP (bot wall, bare HTTP 403, or
# 429) every yt-dlp client fails the same way, PO token or not:
# the block is on the egress IP and comes and goes for hours. The
# fallback layer asks public Invidious/Piped instances (different IPs)
# for stream URLs, then downloads/merges locally exactly like the
# yt-dlp path. Instances flap, so discovery is dynamic (Invidious'
# official instance list) with a known-good seed, and every candidate
# is tried in order. An operator-run Cobalt instance can be plugged
# in via COBALT_API_URL (+ COBALT_API_KEY); the public cobalt.tools
# API requires auth and forbids third-party use, so it is not used.
FORCE_YOUTUBE_FALLBACK = os.getenv("FORCE_YOUTUBE_FALLBACK", "") == "1"
COBALT_API_URL = os.getenv("COBALT_API_URL", "").rstrip("/")
COBALT_API_KEY = os.getenv("COBALT_API_KEY", "")
_INVIDIOUS_SEED = ["https://yt.chocolatemoo53.com"]
_PIPED_SEED = ["https://api.piped.private.coffee",
               "https://pipedapi.ducks.party",
               "https://pipedapi.kavin.rocks",
               "https://pipedapi.leptons.xyz",
               "https://pipedapi-libre.kavin.rocks",
               "https://piped-api.privacy.com.de",
               "https://api.piped.yt",
               "https://pipedapi.drgns.space",
               "https://pipedapi.owo.si",
               "https://pipedapi.nosebs.ru",
               "https://pipedapi.darkness.services",
               "https://pipedapi.orangenet.cc",
               "https://pipedapi.wireway.ch"]
_COBALT_PUBLIC = ["https://cobaltapi.kittycat.boo",
                  "https://api.cobalt.liubquanti.click",
                  "https://cobaltapi.squair.xyz",
                  "https://rue-cobalt.xenon.zone",
                  "https://cobaltapi.cjs.nz"]
_instance_cache: dict = {"at": 0.0, "urls": []}
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def is_bot_block(exc: Exception) -> bool:
    """True when YouTube refused THIS server, so another egress may work.

    The bot wall does not always announce itself as "Sign in to
    confirm you're not a bot": from a datacenter IP it also surfaces
    as a bare HTTP 403 (observed live 2026-12-20 on a public video
    that public instances served fine) or 429 rate-limiting. All of
    those must engage the public-instance fallback. Definitive
    content verdicts (private, age-gated, region-locked, removed,
    explicit DRM) are excluded: another egress cannot change them
    and must not be used to route around them.
    """
    msg = str(exc).lower()
    if is_explicit_drm(exc):
        return False
    if any(k in msg for k in ("private video", "login required",
                              "age-restricted", "age restricted",
                              "confirm your age",
                              "not available in your country",
                              "not available in your region",
                              "video is unavailable", "video unavailable",
                              "unsupported url")):
        return False
    return ("sign in to confirm" in msg or "not a bot" in msg
            or "captcha" in msg
            or "http error 403" in msg or "403: forbidden" in msg
            or "http error 429" in msg or "too many requests" in msg)


def youtube_video_id(url: str) -> str | None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in YOUTUBE_HOSTS:
        return None
    if host == "youtu.be":
        vid = parsed.path.lstrip("/").split("/")[0]
    else:
        from urllib.parse import parse_qs
        vid = (parse_qs(parsed.query).get("v") or [""])[0]
        if not vid:
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) >= 2 and parts[0] in ("shorts", "live", "embed", "v"):
                vid = parts[1]
    return vid if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid or "") else None


def _http_json(url: str, timeout: int = 20, data: bytes | None = None,
               headers: dict | None = None) -> dict:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname \
            or _is_private_host(parsed.hostname):
        raise ValueError(f"refusing non-public URL {url}")
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": _UA, "Accept": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read(4 * 1024 * 1024).decode("utf-8", "replace"))


def _invidious_instances() -> list[str]:
    import time
    now = time.time()
    if now - _instance_cache["at"] < 3600 and _instance_cache["urls"]:
        return list(_instance_cache["urls"])
    urls = list(_INVIDIOUS_SEED)
    try:
        data = _http_json("https://api.invidious.io/instances.json", timeout=15)
        for _name, info in data:
            if isinstance(info, dict) and info.get("type") == "https" \
                    and info.get("uri"):
                uri = str(info["uri"]).rstrip("/")
                if uri not in urls:
                    urls.append(uri)
    except Exception as exc:
        print(f"[elhoss-downloader] invidious discovery failed: {exc}",
              flush=True)
    _instance_cache.update(at=now, urls=urls)
    return urls


def _parse_codec(mime: str, kind: str) -> str:
    m = re.search(r'codecs="([^"]+)"', mime or "")
    codec = (m.group(1).split(",")[0].strip() if m else "")
    if kind == "video":
        return codec or "unknown"
    return codec or "unknown"


def _height_of(fmt: dict) -> int | None:
    for key in ("height",):
        if isinstance(fmt.get(key), int):
            return fmt[key]
    for key in ("qualityLabel", "quality", "resolution"):
        m = re.search(r"(\d{3,4})p", str(fmt.get(key) or ""))
        if m:
            return int(m.group(1))
    m = re.search(r"x(\d{3,4})", str(fmt.get("resolution") or ""))
    return int(m.group(1)) if m else None


def _invidious_info(base: str, vid: str) -> dict:
    # local=true: stream URLs proxied through the instance, so they are
    # not bound to the instance's IP the way raw googlevideo URLs are.
    data = _http_json(f"{base}/api/v1/videos/{vid}?local=true", timeout=15)
    if not data.get("title") or data.get("error"):
        raise ValueError(f"invidious {base}: {data.get('error') or 'no title'}")
    formats: list[dict] = []
    for raw in (data.get("adaptiveFormats") or []) + (data.get("formatStreams") or []):
        mime = str(raw.get("type") or "")
        url = raw.get("url")
        if not url:
            continue
        is_video = mime.startswith("video/")
        is_audio = mime.startswith("audio/")
        if not (is_video or is_audio):
            continue
        muxed = raw in (data.get("formatStreams") or [])
        codec = _parse_codec(mime, "video" if is_video else "audio")
        formats.append({
            "format_id": str(raw.get("itag") or ""),
            "url": url if url.startswith("http") else base + url,
            "ext": "mp4" if "mp4" in mime else "webm",
            "height": _height_of(raw) if is_video else None,
            "vcodec": codec if is_video else "none",
            "acodec": (codec if is_audio else
                       ("mp4a.40.2" if muxed else "none")),
            "filesize": int(raw["clen"]) if str(raw.get("clen") or "").isdigit() else None,
            "tbr": (float(raw["bitrate"]) / 1000 if str(raw.get("bitrate") or "").replace(".","",1).isdigit() else None),
            "protocol": "https",
            "_muxed": muxed,
        })
    if not formats:
        raise ValueError(f"invidious {base}: no formats")
    thumbs = data.get("videoThumbnails") or []
    subs: dict = {}
    for cap in data.get("captions") or []:
        lang = cap.get("language_code") or cap.get("languageCode")
        if lang and cap.get("url"):
            subs[lang] = [{"ext": "vtt", "name": cap.get("label") or lang,
                           "url": base + cap["url"] if cap["url"].startswith("/") else cap["url"]}]
    return {
        "id": vid, "title": data["title"],
        "duration": data.get("lengthSeconds"),
        "thumbnail": thumbs[0]["url"] if thumbs else None,
        "uploader": data.get("author"), "extractor_key": "Youtube",
        "view_count": data.get("viewCount"), "like_count": data.get("likeCount"),
        "timestamp": data.get("published"),
        "description": data.get("description"),
        "webpage_url": f"https://www.youtube.com/watch?v={vid}",
        "formats": formats, "subtitles": subs, "automatic_captions": {},
        "_fallback_source": f"invidious:{urlparse(base).hostname}",
    }


def _piped_info(base: str, vid: str) -> dict:
    data = _http_json(f"{base}/streams/{vid}", timeout=15)
    if not data.get("title") or data.get("error"):
        raise ValueError(f"piped {base}: {str(data.get('error'))[:120]}")
    formats: list[dict] = []
    for raw in data.get("videoStreams") or []:
        if not raw.get("url") or (raw.get("itag") or 0) < 0 \
                or "mpegurl" in str(raw.get("mimeType")):
            continue  # LBRY/HLS pseudo-streams, not downloadable files
        formats.append({
            "format_id": str(raw.get("itag") or ""), "url": raw["url"],
            "ext": "mp4" if "mp4" in str(raw.get("mimeType")) else "webm",
            "height": _height_of(raw) or (raw.get("height") or None),
            "vcodec": raw.get("codec") or "unknown",
            "acodec": "none" if raw.get("videoOnly") else "mp4a.40.2",
            "filesize": raw.get("contentLength") if (raw.get("contentLength") or 0) > 0 else None,
            "tbr": (float(raw["bitrate"]) / 1000 if str(raw.get("bitrate") or "").replace(".","",1).isdigit() else None),
            "protocol": "https", "_muxed": not raw.get("videoOnly"),
        })
    for raw in data.get("audioStreams") or []:
        if not raw.get("url"):
            continue
        formats.append({
            "format_id": str(raw.get("itag") or ""), "url": raw["url"],
            "ext": "m4a" if "mp4" in str(raw.get("mimeType")) else "webm",
            "height": None, "vcodec": "none",
            "acodec": raw.get("codec") or "unknown",
            "filesize": raw.get("contentLength") if (raw.get("contentLength") or 0) > 0 else None,
            "tbr": (float(raw["bitrate"]) / 1000 if str(raw.get("bitrate") or "").replace(".","",1).isdigit() else None),
            "protocol": "https", "_muxed": False,
        })
    if not formats:
        raise ValueError(f"piped {base}: no formats")
    subs: dict = {}
    for cap in data.get("subtitles") or []:
        lang = cap.get("code")
        if lang and cap.get("url"):
            subs[lang] = [{"ext": "vtt", "name": cap.get("name") or lang,
                           "url": cap["url"]}]
    return {
        "id": vid, "title": data["title"], "duration": data.get("duration"),
        "thumbnail": data.get("thumbnailUrl"), "uploader": data.get("uploader"),
        "extractor_key": "Youtube", "view_count": data.get("views"),
        "like_count": data.get("likes"),
        "timestamp": (data.get("uploaded") or 0) // 1000 or None,
        "description": data.get("description"),
        "webpage_url": f"https://www.youtube.com/watch?v={vid}",
        "formats": formats, "subtitles": subs, "automatic_captions": {},
        "_fallback_source": f"piped:{urlparse(base).hostname}",
    }


def youtube_fallback_info(url: str) -> dict:
    """Metadata + stream URLs from public instances (different IPs).

    Candidates are probed in parallel and the first success wins:
    instances flap constantly, and trying a long list one by one
    would make the user wait through every dead instance's timeout.
    """
    vid = youtube_video_id(url)
    if not vid:
        raise ValueError("not a YouTube video URL")
    candidates = ([("invidious", b) for b in _invidious_instances()]
                  + [("piped", b) for b in _PIPED_SEED])
    errors: list[str] = []
    from concurrent.futures import ThreadPoolExecutor, as_completed
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            pool.submit(_invidious_info if kind == "invidious"
                        else _piped_info, base, vid): (kind, base)
            for kind, base in candidates}
        for fut in as_completed(futures, timeout=40):
            kind, base = futures[fut]
            try:
                info = fut.result()
            except Exception as exc:
                errors.append(str(exc)[:160])
                print(f"[elhoss-downloader] fallback path={kind}:"
                      f"{urlparse(base).hostname} result=failed error={exc}",
                      flush=True)
                continue
            print(f"[elhoss-downloader] fallback path={info['_fallback_source']} "
                  f"result=ok", flush=True)
            return info
    try:
        return _cobalt_info(url, vid)
    except Exception as exc:
        errors.append(str(exc)[:160])
    raise RuntimeError("all YouTube fallback instances failed: "
                       + "; ".join(errors[:4]))



def _cobalt_request(base: str, url: str, *, audio_only: bool = False,
                    quality: int | None = 360,
                    audio_format: str = "mp3") -> dict:
    payload = {"url": url, "downloadMode": "audio" if audio_only else "auto",
               "videoQuality": str(quality or 720),
               "audioFormat": audio_format, "filenameStyle": "basic"}
    headers = {"Content-Type": "application/json",
               "Accept": "application/json"}
    if COBALT_API_KEY and base == COBALT_API_URL:
        headers["Authorization"] = f"Api-Key {COBALT_API_KEY}"
    data = _http_json(base + "/", timeout=30,
                      data=json.dumps(payload).encode(), headers=headers)
    if data.get("status") not in ("tunnel", "redirect") or not data.get("url"):
        raise ValueError(f"cobalt {urlparse(base).hostname}: "
                         f"{data.get('status')} "
                         f"{(data.get('error') or {}).get('code')}")
    return data


def _cobalt_info(url: str, vid: str) -> dict:
    """Last-resort resolve via a community Cobalt instance.

    Cobalt returns a stream, not a format list, so metadata comes
    from YouTube oEmbed and qualities are the standard ladder Cobalt
    accepts; the download then goes through the same instance.
    """
    bases = ([COBALT_API_URL] if COBALT_API_URL else []) + _COBALT_PUBLIC
    from concurrent.futures import ThreadPoolExecutor, as_completed
    chosen = None
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(_cobalt_request, b, url): b for b in bases}
        try:
            for fut in as_completed(futures, timeout=45):
                try:
                    fut.result()
                    chosen = futures[fut]
                    break
                except Exception as exc:
                    errors.append(str(exc)[:120])
        except Exception:
            pass
    if not chosen:
        raise RuntimeError("cobalt instances failed: " + "; ".join(errors[:3]))
    title, thumb, author = DEFAULT_NAME, None, None
    try:
        oembed = _http_json(
            "https://www.youtube.com/oembed?format=json&url="
            f"https://www.youtube.com/watch?v={vid}", timeout=15)
        title = oembed.get("title") or title
        thumb = oembed.get("thumbnail_url")
        author = oembed.get("author_name")
    except Exception:
        pass
    formats = [{"format_id": f"cobalt-{h}", "url": "", "ext": "mp4",
                "height": h, "vcodec": "avc1", "acodec": "mp4a.40.2",
                "filesize": None, "tbr": None, "protocol": "https",
                "_muxed": True}
               for h in (1080, 720, 480, 360, 240, 144)]
    formats.append({"format_id": "cobalt-audio", "url": "", "ext": "m4a",
                    "height": None, "vcodec": "none",
                    "acodec": "mp4a.40.2", "filesize": None, "tbr": None,
                    "protocol": "https", "_muxed": False})
    print(f"[elhoss-downloader] fallback path=cobalt:"
          f"{urlparse(chosen).hostname} result=ok", flush=True)
    return {"id": vid, "title": title, "duration": None,
            "thumbnail": thumb, "uploader": author,
            "extractor_key": "Youtube", "view_count": None,
            "like_count": None, "timestamp": None, "description": None,
            "webpage_url": f"https://www.youtube.com/watch?v={vid}",
            "formats": formats, "subtitles": {}, "automatic_captions": {},
            "_fallback_source": f"cobalt:{urlparse(chosen).hostname}",
            "_cobalt_base": chosen}


def resolve_info(url: str) -> dict:
    """yt-dlp first; on a YouTube bot-wall, public-instance fallback."""
    if FORCE_YOUTUBE_FALLBACK and youtube_video_id(url):
        return youtube_fallback_info(url)
    try:
        info = extract_with_fallbacks(url, download=False)
        print("[elhoss-downloader] resolve path=yt-dlp result=ok", flush=True)
        return info
    except Exception as exc:
        if is_bot_block(exc) and youtube_video_id(url):
            print("[elhoss-downloader] resolve path=yt-dlp result=bot-block; "
                  "trying fallback instances", flush=True)
            try:
                return youtube_fallback_info(url)
            except Exception:
                # Keep the original refusal so the user still gets the
                # precise Arabic 403/429/bot message, not a generic one.
                raise exc
        raise


def _download_stream(url: str, dest: Path, max_bytes: int) -> None:
    """Download a stream URL in ranged chunks (googlevideo throttles
    single long requests), enforcing the size cap while streaming."""
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname \
            or _is_private_host(parsed.hostname):
        raise ValueError("refusing non-public stream URL")
    chunk = 8 * 1024 * 1024
    total = 0
    with open(dest, "wb") as fh:
        while True:
            req = urllib.request.Request(url, headers={
                "User-Agent": _UA,
                "Range": f"bytes={total}-{total + chunk - 1}"})
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    data = resp.read(chunk + 1)
                    status = resp.status
            except urllib.error.HTTPError as exc:
                if exc.code == 416 and total > 0:
                    break
                raise
            if not data:
                break
            total += len(data)
            if total > max_bytes:
                raise HTTPException(
                    413, f"حجم الملف أكبر من حد الخطة المجانية ({MAX_FILESIZE_MB} ميجا). اختر جودة أقل.")
            fh.write(data)
            if status == 200 or len(data) < chunk:
                break
    if total == 0:
        raise ValueError("empty stream download")


def _pick_fallback_formats(info: dict, cap: int, audio_only: bool):
    formats = info.get("formats") or []
    audios = [f for f in formats if f.get("vcodec") == "none"
              and f.get("acodec") not in (None, "none")]
    # AAC first (mp4a), then highest bitrate.
    audios.sort(key=lambda f: (str(f.get("acodec")).startswith("mp4a"),
                               f.get("tbr") or 0), reverse=True)
    audio = audios[0] if audios else None
    if audio_only:
        return None, audio
    videos = [f for f in formats if f.get("vcodec") not in (None, "none")
              and (f.get("height") or 0) <= cap]
    if not videos:  # cap below every format: smallest available
        videos = sorted((f for f in formats
                         if f.get("vcodec") not in (None, "none")),
                        key=lambda f: f.get("height") or 9999)[:1]
    # H.264 first, then tallest, then highest bitrate.
    videos.sort(key=lambda f: (
        str(f.get("vcodec")).startswith(("avc", "h264")),
        f.get("height") or 0, f.get("tbr") or 0), reverse=True)
    return (videos[0] if videos else None), audio


def _cobalt_download(url: str, tmpdir: str, *, audio_only: bool,
                     quality: int | None, audio_format: str,
                     preferred_base: str | None = None) -> Path | None:
    """Cobalt download: operator instance first, then community ones."""
    bases = ([COBALT_API_URL] if COBALT_API_URL else []) + _COBALT_PUBLIC
    if preferred_base:
        bases = [preferred_base] + [b for b in bases if b != preferred_base]
    errors: list[str] = []
    for base in bases:
        try:
            data = _cobalt_request(base, url, audio_only=audio_only,
                                   quality=quality,
                                   audio_format=audio_format)
            ext = audio_format if audio_only else "mp4"
            dest = Path(tmpdir) / f"cobalt.{ext}"
            _download_stream(data["url"], dest,
                             MAX_FILESIZE_MB * 1024 * 1024)
            print(f"[elhoss-downloader] download path=cobalt:"
                  f"{urlparse(base).hostname} result=ok", flush=True)
            return dest
        except HTTPException:
            raise
        except Exception as exc:
            errors.append(str(exc)[:120])
            print(f"[elhoss-downloader] download path=cobalt:"
                  f"{urlparse(base).hostname} result=failed error={exc}",
                  flush=True)
    raise RuntimeError("cobalt download failed: " + "; ".join(errors[:3]))


def youtube_fallback_download(url: str, tmpdir: str, *, audio_only: bool,
                              quality: int | None, audio_format: str,
                              audio_bitrate: int) -> tuple[Path, dict]:
    """Bot-wall download: Cobalt (if configured), else instance streams
    merged/converted locally with ffmpeg. Returns (file, info)."""
    info = youtube_fallback_info(url)
    if info.get("_cobalt_base"):
        path = _cobalt_download(url, tmpdir, audio_only=audio_only,
                                quality=quality, audio_format=audio_format,
                                preferred_base=info["_cobalt_base"])
        return path, info
    check_limits(info)
    cap = quality or 720
    video, audio = _pick_fallback_formats(info, cap, audio_only)
    max_bytes = MAX_FILESIZE_MB * 1024 * 1024
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg missing for fallback merge")

    if audio_only:
        if not audio:
            raise RuntimeError("fallback: no audio stream")
        src = Path(tmpdir) / "fallback-audio.src"
        _download_stream(audio["url"], src, max_bytes)
        out = Path(tmpdir) / f"fallback-audio.{audio_format}"
        cmd = [ffmpeg, "-y", "-v", "error", "-i", str(src), "-map", "0:a:0", "-vn"]
        if audio_format == "mp3":
            cmd += ["-c:a", "libmp3lame", "-b:a", f"{audio_bitrate}k"]
        elif audio_format == "m4a":
            cmd += ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
        else:
            cmd += ["-c:a", "pcm_s16le"]
        cmd.append(str(out))
        subprocess.run(cmd, capture_output=True, text=True,
                       timeout=TRANSCODE_TIMEOUT_SEC, check=True)
        print(f"[elhoss-downloader] download path={info['_fallback_source']} "
              f"result=ok audio={audio_format}", flush=True)
        return out, info

    if not video:
        raise RuntimeError("fallback: no video stream")
    vpath = Path(tmpdir) / "fallback-video.src"
    _download_stream(video["url"], vpath, max_bytes)
    out = Path(tmpdir) / "fallback.mp4"
    if video.get("_muxed") or not audio:
        cmd = [ffmpeg, "-y", "-v", "error", "-i", str(vpath),
               "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
               "-movflags", "+faststart", str(out)]
    else:
        apath = Path(tmpdir) / "fallback-audio.src"
        _download_stream(audio["url"], apath, max_bytes)
        cmd = [ffmpeg, "-y", "-v", "error", "-i", str(vpath), "-i", str(apath),
               "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
               "-movflags", "+faststart", str(out)]
    subprocess.run(cmd, capture_output=True, text=True,
                   timeout=TRANSCODE_TIMEOUT_SEC, check=True)
    if not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError("fallback merge produced no file")
    print(f"[elhoss-downloader] download path={info['_fallback_source']} "
          f"result=ok height={video.get('height')}", flush=True)
    return out, info



def probe_streams(path: Path) -> dict | None:
    """ffprobe summary of a downloaded file, or None if probing fails."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,width,height,pix_fmt",
             "-show_entries", "format=format_name,duration",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60, check=True)
        data = json.loads(out.stdout)
    except Exception as exc:
        print(f"[elhoss-downloader] ffprobe failed for {path.name}: {exc}", flush=True)
        return None
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
    fmt = data.get("format") or {}
    try:
        duration = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return {
        "video_codec": video.get("codec_name"),
        "audio_codec": audio.get("codec_name"),
        "width": video.get("width") or 0,
        "height": video.get("height") or 0,
        "pix_fmt": video.get("pix_fmt"),
        "format_name": fmt.get("format_name") or "",
        "duration": duration,
    }


def ensure_compatible_mp4(path: Path) -> Path:
    """Guarantee a widely playable file: H.264 (yuv420p) + AAC in MP4.

    Format selection already prefers H.264/AAC, so this normally no-ops.
    If the only source was AV1/VP9 (which many Windows/phone players
    refuse), transcode with ffmpeg when the workload fits the free-host
    budget; beyond that budget the original is returned as an explicit
    last resort rather than failing the download outright.
    """
    probe = probe_streams(path)
    if probe is None or not probe["video_codec"]:
        return path
    video_ok = (probe["video_codec"] == "h264"
                and probe["pix_fmt"] in ("yuv420p", "yuvj420p", None))
    audio_ok = probe["audio_codec"] in ("aac", None)
    container_ok = "mp4" in probe["format_name"]
    if video_ok and audio_ok and container_ok:
        return path

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        print("[elhoss-downloader] ffmpeg missing; returning original file", flush=True)
        return path
    pixel_seconds = probe["width"] * probe["height"] * max(probe["duration"], 1)
    if not video_ok and pixel_seconds > TRANSCODE_MAX_PIXEL_SECONDS:
        print(f"[elhoss-downloader] {probe['video_codec']} source too large to "
              f"transcode on free host ({pixel_seconds:.0f} px·s); "
              "returning original as last resort", flush=True)
        return path

    out_path = path.with_name("compatible.mp4")
    cmd = [ffmpeg, "-y", "-v", "error", "-i", str(path),
           "-map", "0:v:0", "-map", "0:a:0?"]
    if video_ok:
        cmd += ["-c:v", "copy"]
    else:
        cmd += ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                "-profile:v", "high", "-pix_fmt", "yuv420p"]
    if audio_ok:
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "aac", "-b:a", "160k"]
    cmd += ["-movflags", "+faststart", str(out_path)]
    print(f"[elhoss-downloader] transcoding {probe['video_codec']}/"
          f"{probe['audio_codec']} -> h264/aac mp4", flush=True)
    try:
        subprocess.run(cmd, capture_output=True, text=True,
                       timeout=TRANSCODE_TIMEOUT_SEC, check=True)
    except Exception as exc:
        print(f"[elhoss-downloader] transcode failed, returning original: {exc}",
              flush=True)
        out_path.unlink(missing_ok=True)
        return path
    if not out_path.is_file() or out_path.stat().st_size == 0:
        out_path.unlink(missing_ok=True)
        return path
    path.unlink(missing_ok=True)
    return out_path


def clip_media(path: Path, start: float, end: float | None, *,
               audio_only: bool, audio_format: str,
               audio_bitrate: int) -> Path:
    """Trim [start, end) with ffmpeg after download.

    Post-download trimming (rather than yt-dlp download_ranges) is the
    most compatible choice here: ranges depend on the platform's
    transport (direct HTTP vs HLS/DASH fragments) and on keyframe
    placement, while a local ffmpeg cut works for every source and
    lets us re-encode to guaranteed H.264/AAC with an exact duration.
    Only the requested segment is re-encoded. If the segment is too
    large to re-encode on the free host, fall back to a stream-copy
    cut (keyframe-aligned, so duration is approximate) instead of
    failing outright.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise HTTPException(502, "القص غير متاح على الخادم حالياً. جرّب من دون قص.")
    ext = audio_format if audio_only else "mp4"
    out_path = path.with_name(f"clipped.{ext}")
    if out_path == path:
        out_path = path.with_name(f"clipped-output.{ext}")
    cmd = [ffmpeg, "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", str(path)]
    if end is not None:
        cmd += ["-t", f"{end - start:.3f}"]
    if audio_only:
        cmd += ["-map", "0:a:0", "-vn"]
        if audio_format == "mp3":
            cmd += ["-c:a", "libmp3lame", "-b:a", f"{audio_bitrate}k"]
        elif audio_format == "m4a":
            cmd += ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
        else:  # wav
            cmd += ["-c:a", "pcm_s16le"]
    else:
        probe = probe_streams(path) or {}
        clip_len = (end - start) if end is not None else max(
            (probe.get("duration") or 0) - start, 1)
        pixel_seconds = (probe.get("width") or 0) * (probe.get("height") or 0) * clip_len
        cmd += ["-map", "0:v:0", "-map", "0:a:0?"]
        if pixel_seconds > TRANSCODE_MAX_PIXEL_SECONDS:
            print("[elhoss-downloader] clip too large to re-encode; "
                  "using stream-copy cut", flush=True)
            cmd += ["-c", "copy"]
        else:
            cmd += ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                    "-profile:v", "high", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "160k"]
        cmd += ["-movflags", "+faststart"]
    cmd.append(str(out_path))
    try:
        subprocess.run(cmd, capture_output=True, text=True,
                       timeout=TRANSCODE_TIMEOUT_SEC, check=True)
    except Exception as exc:
        print(f"[elhoss-downloader] clip failed: {exc}", flush=True)
        out_path.unlink(missing_ok=True)
        raise HTTPException(
            502, "تعذّر قص المقطع المطلوب. جرّب نطاقاً أقصر أو من دون قص.") from exc
    if not out_path.is_file() or out_path.stat().st_size == 0:
        out_path.unlink(missing_ok=True)
        raise HTTPException(
            422, "نطاق القص خارج مدة الفيديو. عدّل وقت البداية والنهاية.")
    path.unlink(missing_ok=True)
    return out_path


_IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png",
                "image/webp": "webp", "image/gif": "gif",
                "image/avif": "avif"}


def _check_public_image_url(url: str) -> None:
    parsed = urlparse(url or "")
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(502, "رابط الصورة المصغرة غير صالح.")
    if _is_private_host(parsed.hostname):
        raise HTTPException(422, "رابط الصورة المصغرة يشير إلى شبكة داخلية ولا يمكن معالجته.")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect hop so a public thumbnail URL cannot
    bounce the server into a private network (SSRF)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_public_image_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _looks_like_image(data: bytes, ext: str) -> bool:
    if ext == "jpg":
        return data.startswith(b"\xff\xd8")
    if ext == "png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if ext == "gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if ext == "webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if ext == "avif":
        return data[4:8] == b"ftyp"
    return False


def fetch_thumbnail(url: str) -> tuple[bytes, str, str]:
    """Download a thumbnail server-side: public host only (checked on
    every redirect), timeout, 10 MB cap, image content type + magic
    bytes only. Returns (data, content_type, extension)."""
    _check_public_image_url(url)
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    request = urllib.request.Request(url, headers={
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/124.0 Safari/537.36"),
        "Accept": "image/*",
    })
    try:
        with opener.open(request, timeout=SOCKET_TIMEOUT) as resp:
            _check_public_image_url(resp.geturl())
            content_type = (resp.headers.get_content_type() or "").lower()
            ext = _IMAGE_TYPES.get(content_type)
            if ext is None:
                raise HTTPException(502, "رابط الصورة المصغرة لم يُعد صورة صالحة.")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_THUMBNAIL_BYTES:
                    raise HTTPException(413, "الصورة المصغرة أكبر من الحد المسموح (10 ميجا).")
                chunks.append(chunk)
    except HTTPException:
        raise
    except Exception as exc:
        print(f"[elhoss-downloader] thumbnail fetch failed: {exc}", flush=True)
        raise HTTPException(
            502, "تعذّر جلب الصورة المصغرة من المنصة. حاول مرة أخرى.") from exc
    data = b"".join(chunks)
    if not data or not _looks_like_image(data, ext):
        raise HTTPException(502, "رابط الصورة المصغرة لم يُعد صورة صالحة.")
    return data, content_type, ext


# ---------------------------------------------------------------- models
class ResolveIn(BaseModel):
    url: str = Field(min_length=4, max_length=2048)


class DownloadIn(BaseModel):
    url: str = Field(min_length=4, max_length=2048)
    quality: int | None = Field(default=None, ge=144, le=4320)  # max height
    audio_only: bool = False
    rights_accepted: bool = False
    # Optional extras (validated in the handler for Arabic messages):
    audio_format: str | None = None       # "mp3" | "m4a" | "wav" (audio_only)
    audio_bitrate: int | None = None      # 128 | 192 | 320 (MP3)
    start_sec: float | None = None        # clip start, seconds >= 0
    end_sec: float | None = None          # clip end, seconds > start_sec
    filename_template: str | None = Field(default=None, max_length=200)


class SubtitleIn(BaseModel):
    url: str = Field(min_length=4, max_length=2048)
    lang: str = Field(min_length=1, max_length=32)
    format: str = "srt"                   # "srt" | "vtt"
    rights_accepted: bool = False


class ThumbnailIn(BaseModel):
    url: str = Field(min_length=4, max_length=2048)
    rights_accepted: bool = False


# ---------------------------------------------------------------- routes
@app.get("/health")
def health() -> dict:
    pot_ok = False
    try:
        with urllib.request.urlopen(f"{POT_BASE_URL}/ping", timeout=2) as r:
            pot_ok = r.status == 200
    except Exception:
        pot_ok = False
    return {"ok": True, "service": "Elhoss Downloader",
            "yt_dlp": yt_dlp.version.__version__,
            "pot_provider": pot_ok}


@app.get("/api/fallback-status")
def fallback_status() -> dict:
    """Which public fallback instances answer from this server's IP.

    Diagnostic only (host + ok/error class, no content): instance
    availability differs by egress IP, so this is the honest way to
    see why a bot-wall fallback did or did not engage.
    """
    vid = "jNQXAC9IVRw"  # first YouTube video; public since 2005
    candidates = ([("invidious", b) for b in _invidious_instances()]
                  + [("piped", b) for b in _PIPED_SEED])
    from concurrent.futures import ThreadPoolExecutor, as_completed
    results: dict[str, str] = {}
    cobalt_bases = ([COBALT_API_URL] if COBALT_API_URL else []) + _COBALT_PUBLIC
    with ThreadPoolExecutor(max_workers=6) as pool:
        cfutures = {pool.submit(_cobalt_request, b,
                                f"https://www.youtube.com/watch?v={vid}"): b
                    for b in cobalt_bases}
        try:
            for fut in as_completed(cfutures, timeout=45):
                name = f"cobalt:{urlparse(cfutures[fut]).hostname}"
                try:
                    fut.result()
                    results[name] = "ok"
                except Exception as exc:
                    results[name] = str(exc)[:100]
        except Exception:
            pass
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            pool.submit(_invidious_info if kind == "invidious"
                        else _piped_info, base, vid): f"{kind}:{urlparse(base).hostname}"
            for kind, base in candidates}
        try:
            for fut in as_completed(futures, timeout=45):
                name = futures[fut]
                try:
                    fut.result()
                    results[name] = "ok"
                except Exception as exc:
                    results[name] = str(exc)[:100]
        except Exception:
            pass
    for name in futures.values():
        results.setdefault(name, "timeout")
    return {"instances": results,
            "working": [k for k, v in results.items() if v == "ok"]}


@app.post("/api/resolve")
def resolve(body: ResolveIn) -> JSONResponse:
    url = validate_url(body.url)
    try:
        info = resolve_info(url)
    except HTTPException:
        raise
    except Exception as exc:  # yt-dlp raises many shapes
        status, message = friendly_error(exc)
        raise HTTPException(status, message) from exc
    if info.get("entries"):  # playlist slipped through: take first item only
        entries = [e for e in info["entries"] if e]
        if not entries:
            raise HTTPException(404, "لم نجد فيديو في هذا الرابط.")
        info = entries[0]
    check_limits(info)

    heights: dict[int, dict] = {}
    has_audio = False
    for fmt in info.get("formats") or []:
        if fmt.get("acodec") not in (None, "none"):
            has_audio = True
        height = fmt.get("height")
        if height and fmt.get("vcodec") not in (None, "none"):
            size = fmt.get("filesize") or fmt.get("filesize_approx")
            # Report the H.264 size when available: that is what the
            # compatibility-first download will actually fetch.
            is_h264 = str(fmt.get("vcodec")).startswith(("avc", "h264"))
            prev = heights.get(height)
            if (prev is None
                    or (is_h264 and not prev["_h264"])
                    or (is_h264 == prev["_h264"] and size
                        and (not prev["filesize"] or size > prev["filesize"]))):
                heights[height] = {"height": height, "filesize": size,
                                   "ext": "mp4", "_h264": is_h264}
    qualities = [{k: v for k, v in heights[h].items() if not k.startswith("_")}
                 for h in sorted(heights, reverse=True)]

    def _count(value) -> int | None:
        return int(value) if isinstance(value, (int, float)) else None

    upload_date = str(info.get("upload_date") or "")
    if not re.fullmatch(r"\d{8}", upload_date):
        timestamp = info.get("timestamp")
        upload_date = (datetime.fromtimestamp(timestamp, tz=timezone.utc)
                       .strftime("%Y%m%d")
                       if isinstance(timestamp, (int, float)) else None)
    description = info.get("description")

    return JSONResponse({
        "title": info.get("title") or "بدون عنوان",
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "uploader": info.get("uploader") or info.get("channel"),
        "platform": info.get("extractor_key") or info.get("extractor"),
        "qualities": qualities,
        "has_audio": has_audio,
        "max_filesize_mb": MAX_FILESIZE_MB,
        "max_duration_min": MAX_DURATION_SEC // 60,
        "view_count": _count(info.get("view_count")),
        "like_count": _count(info.get("like_count")),
        "upload_date": upload_date,
        "description": description[:2000] if isinstance(description, str) and description else None,
        "webpage_url": info.get("webpage_url") or url,
        "subtitles": collect_subtitles(info),
    })


@app.post("/api/download")
def download(body: DownloadIn) -> FileResponse:
    if not body.rights_accepted:
        raise HTTPException(403, "يجب تأكيد أن لديك حق تحميل هذا المحتوى أولاً.")
    url = validate_url(body.url)

    audio_format = (body.audio_format or "mp3").lower()
    if audio_format not in {"mp3", "m4a", "wav"}:
        raise HTTPException(422, "صيغة الصوت غير مدعومة. اختر MP3 أو M4A أو WAV.")
    audio_bitrate = body.audio_bitrate or 192
    if audio_bitrate not in {128, 192, 320}:
        raise HTTPException(422, "جودة الصوت غير مدعومة. اختر 128 أو 192 أو 320.")
    start_sec, end_sec = body.start_sec, body.end_sec
    for value in (start_sec, end_sec):
        if value is not None and (not math.isfinite(value) or value < 0):
            raise HTTPException(422, "أوقات القص يجب أن تكون أرقاماً موجبة بالثواني.")
    if start_sec is not None and end_sec is not None and end_sec <= start_sec:
        raise HTTPException(422, "نهاية القص يجب أن تكون بعد بدايته.")
    clip_requested = start_sec is not None or end_sec is not None
    clip_start = start_sec or 0.0

    tmpdir = tempfile.mkdtemp(prefix="elhoss-downloader-")
    cleanup = BackgroundTask(shutil.rmtree, tmpdir, ignore_errors=True)
    fallback_path: Path | None = None
    try:
        if body.audio_only:
            fmt = "bestaudio[ext=m4a]/bestaudio/best"
            extract_audio = {
                "key": "FFmpegExtractAudio",
                "preferredcodec": audio_format,
            }
            if audio_format == "mp3":
                extract_audio["preferredquality"] = str(audio_bitrate)
            elif audio_format == "m4a":
                extract_audio["preferredquality"] = "192"
            postprocessors = [extract_audio]
            merge_format = None
        else:
            cap = body.quality or 720
            # Compatibility-first chain. Container alone is NOT enough:
            # YouTube serves AV1/VP9 inside .mp4, and "bestvideo[ext=mp4]"
            # happily picks AV1, which many Windows/phone players refuse
            # to play. So prefer H.264 (avc1/h264) + AAC (mp4a) at any
            # height up to the cap first — even if that means 1080p H.264
            # instead of 2160p AV1 — then progressive H.264, and only as
            # an explicit last resort any codec (ensure_compatible_mp4
            # then transcodes it when the workload fits the free host).
            fmt = (f"bestvideo[height<={cap}][vcodec^=avc1]+bestaudio[acodec^=mp4a]"
                   f"/bestvideo[height<={cap}][vcodec^=avc]+bestaudio[ext=m4a]"
                   f"/bestvideo[height<={cap}][vcodec^=h264]+bestaudio[acodec^=mp4a]"
                   f"/bestvideo[height<={cap}][vcodec^=h264]+bestaudio"
                   f"/best[height<={cap}][vcodec^=avc1][acodec^=mp4a]"
                   f"/best[height<={cap}][vcodec^=h264]"
                   f"/bestvideo[height<={cap}][ext=mp4]+bestaudio[ext=m4a]"
                   f"/bestvideo[height<={cap}]+bestaudio"
                   f"/best[height<={cap}][ext=mp4]/best[height<={cap}]"
                   f"/bestvideo+bestaudio/best")
            postprocessors = []
            merge_format = "mp4"

        opts = {
            "format": fmt,
            "max_filesize": MAX_FILESIZE_MB * 1024 * 1024,
            "postprocessors": postprocessors,
        }
        if merge_format:
            opts["merge_output_format"] = merge_format
            # moov atom first, so players can start immediately.
            opts["postprocessor_args"] = {"merger": ["-movflags", "+faststart"]}

        def per_attempt(i: int) -> dict:
            sub = Path(tmpdir) / f"try{i}"
            sub.mkdir(parents=True, exist_ok=True)
            attempt_opts: dict = {"outtmpl": str(sub / "media.%(ext)s")}
            if i >= 8:
                # Fresh-token retry attempts (mweb/web again): prefer
                # progressive single-file formats (itag 18-style muxed
                # mp4 over plain https). They avoid SABR/DASH segment
                # handling entirely and are the formats most likely to
                # survive a bot-walled session; quality cap still
                # applies, H.264/AAC still preferred.
                if body.audio_only:
                    attempt_opts["format"] = (
                        "140/bestaudio[ext=m4a][protocol=https]"
                        "/bestaudio[protocol=https]/bestaudio/best")
                else:
                    cap = body.quality or 720
                    attempt_opts["format"] = (
                        f"18[height<={cap}]"
                        f"/best[height<={cap}][ext=mp4][protocol=https]"
                        f"[vcodec^=avc1][acodec^=mp4a]"
                        f"/best[height<={cap}][protocol=https]"
                        f"[vcodec^=avc1]"
                        f"/best[height<={cap}][protocol=https]"
                        f"/best[protocol=https]/best")
            return attempt_opts

        if FORCE_YOUTUBE_FALLBACK and youtube_video_id(url):
            fallback_path, info = youtube_fallback_download(
                url, tmpdir, audio_only=body.audio_only,
                quality=body.quality, audio_format=audio_format,
                audio_bitrate=audio_bitrate)
        else:
            try:
                info = extract_with_fallbacks(url, download=True, extra=opts,
                                              per_attempt=per_attempt)
                print("[elhoss-downloader] download path=yt-dlp result=ok",
                      flush=True)
            except Exception as exc:
                if not (is_bot_block(exc) and youtube_video_id(url)):
                    raise
                print("[elhoss-downloader] download path=yt-dlp "
                      "result=bot-block; trying fallback instances",
                      flush=True)
                try:
                    fallback_path, info = youtube_fallback_download(
                        url, tmpdir, audio_only=body.audio_only,
                        quality=body.quality, audio_format=audio_format,
                        audio_bitrate=audio_bitrate)
                except HTTPException:
                    raise
                except Exception:
                    raise exc
        check_limits(info)
    except HTTPException:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(tmpdir, ignore_errors=True)
        status, message = friendly_error(exc)
        raise HTTPException(status, message) from exc

    if fallback_path is not None:
        path = fallback_path
        files = [path]
    else:
        files = [p for p in Path(tmpdir).rglob("*")
                 if p.is_file() and p.stat().st_size > 0
                 and p.suffix not in {".part", ".ytdl"}]
    if not files:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise HTTPException(502, "اكتمل الطلب لكن لم يصل ملف. جرّب جودة أقل.")
    if fallback_path is None:
        path = max(files, key=lambda p: p.stat().st_size)

    if clip_requested:
        duration = info.get("duration")
        clip_end = end_sec
        if isinstance(duration, (int, float)) and duration > 0:
            if clip_start >= duration:
                shutil.rmtree(tmpdir, ignore_errors=True)
                raise HTTPException(422, "بداية القص بعد نهاية الفيديو. عدّل وقت البداية.")
            if clip_end is not None:
                clip_end = min(clip_end, float(duration))
        try:
            path = clip_media(path, clip_start, clip_end,
                              audio_only=body.audio_only,
                              audio_format=audio_format,
                              audio_bitrate=audio_bitrate)
        except HTTPException:
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise
    if not body.audio_only:
        path = ensure_compatible_mp4(path)
    if path.stat().st_size > MAX_FILESIZE_MB * 1024 * 1024:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise HTTPException(413, f"حجم الملف أكبر من حد الخطة المجانية ({MAX_FILESIZE_MB} ميجا). اختر جودة أقل.")

    ext = path.suffix.lstrip(".") or ("mp3" if body.audio_only else "mp4")
    if body.audio_only:
        quality_label = (f"mp3-{audio_bitrate}" if audio_format == "mp3"
                         else audio_format)
    else:
        probe = probe_streams(path) or {}
        height = probe.get("height") or info.get("height") or body.quality
        quality_label = f"{height}p" if height else "video"
    filename = templated_filename(
        body.filename_template, title=info.get("title"),
        quality_label=quality_label,
        platform=info.get("extractor_key") or info.get("extractor"),
        ext=ext)
    media_type = {".mp3": "audio/mpeg", ".m4a": "audio/mp4",
                  ".wav": "audio/wav"}.get(path.suffix, "video/mp4")
    return FileResponse(path, media_type=media_type, filename=filename, background=cleanup)


@app.post("/api/subtitle")
def subtitle(body: SubtitleIn) -> FileResponse:
    if not body.rights_accepted:
        raise HTTPException(403, "يجب تأكيد أن لديك حق تحميل هذا المحتوى أولاً.")
    url = validate_url(body.url)
    lang = (body.lang or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", lang):
        raise HTTPException(422, "رمز لغة الترجمة غير صحيح.")
    sub_format = (body.format or "srt").lower()
    if sub_format not in {"srt", "vtt"}:
        raise HTTPException(422, "صيغة الترجمة غير مدعومة. اختر SRT أو VTT.")

    tmpdir = tempfile.mkdtemp(prefix="elhoss-downloader-")
    cleanup = BackgroundTask(shutil.rmtree, tmpdir, ignore_errors=True)
    # Prefer the requested format natively, then the other text format
    # (ffmpeg converts between them); "best" only as a last resort.
    other = "vtt" if sub_format == "srt" else "srt"
    opts = {
        "skip_download": True,
        "ignore_no_formats_error": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": [lang],
        "subtitlesformat": f"{sub_format}/{other}/best",
        "postprocessors": [{
            "key": "FFmpegSubtitlesConvertor",
            "format": sub_format,
        }],
    }

    def per_attempt(i: int) -> dict:
        sub = Path(tmpdir) / f"try{i}"
        sub.mkdir(parents=True, exist_ok=True)
        return {"outtmpl": str(sub / "media.%(ext)s")}

    attempt_errors: list[Exception] = []
    try:
        if FORCE_YOUTUBE_FALLBACK and youtube_video_id(url):
            raise RuntimeError("Sign in to confirm you're not a bot (forced)")
        info = extract_with_fallbacks(url, download=True, extra=opts,
                                      per_attempt=per_attempt,
                                      collect_errors=attempt_errors)
        check_limits(info)
    except HTTPException:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise
    except Exception as exc:
        if not (is_bot_block(exc) and youtube_video_id(url)):
            shutil.rmtree(tmpdir, ignore_errors=True)
            status, message = friendly_error(exc)
            raise HTTPException(status, message) from exc
        # Bot-wall: captions from a public instance instead.
        try:
            info = youtube_fallback_info(url)
            check_limits(info)
            entries = (info.get("subtitles") or {}).get(lang) or []
            if not entries:
                raise HTTPException(
                    404, "لا توجد ترجمة بهذه اللغة لهذا الفيديو. اختر لغة أخرى من القائمة.")
            vtt_path = Path(tmpdir) / f"media.{lang}.vtt"
            _download_stream(entries[0]["url"], vtt_path, 20 * 1024 * 1024)
            print(f"[elhoss-downloader] subtitle path="
                  f"{info['_fallback_source']} result=ok", flush=True)
        except HTTPException:
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise
        except Exception as fb_exc:
            shutil.rmtree(tmpdir, ignore_errors=True)
            status, message = friendly_error(exc)
            raise HTTPException(status, message) from fb_exc

    def _pick(paths: list[Path]) -> Path | None:
        if not paths:
            return None
        exact = [p for p in paths if p.name == f"media.{lang}.{sub_format}"]
        pool = exact or paths
        return max(pool, key=lambda p: p.stat().st_size)

    files = [p for p in Path(tmpdir).rglob("*")
             if p.is_file() and p.stat().st_size > 0]
    path = _pick([p for p in files if p.suffix == f".{sub_format}"])
    if path is None:
        # Conversion inside yt-dlp did not produce the target format;
        # try converting another text subtitle ourselves before giving up.
        alt = _pick([p for p in files
                     if p.suffix in {".srt", ".vtt", ".ass", ".ttml"}])
        ffmpeg = shutil.which("ffmpeg")
        if alt is not None and ffmpeg:
            converted = alt.with_name(f"converted.{sub_format}")
            try:
                subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(alt),
                                str(converted)],
                               capture_output=True, text=True,
                               timeout=120, check=True)
                if converted.is_file() and converted.stat().st_size > 0:
                    path = converted
            except Exception as exc:
                print(f"[elhoss-downloader] subtitle convert failed: {exc}",
                      flush=True)
    if path is None:
        shutil.rmtree(tmpdir, ignore_errors=True)
        # Distinguish "no such subtitle" from "platform refused to
        # serve it": YouTube rate-limits (429) auto-translated
        # captions from datacenter IPs, and some player clients
        # swallow that error, producing no file for a language that
        # clearly exists in the info dict.
        known = set(info.get("subtitles") or {}) | set(
            info.get("automatic_captions") or {})
        refused = any("subtitle" in str(e).lower()
                      or "429" in str(e) for e in attempt_errors)
        if lang in known or refused:
            raise HTTPException(
                502, "الترجمة موجودة لكن المنصة رفضت تسليمها مؤقتاً "
                     "(تحديد عدد الطلبات). انتظر قليلاً وحاول مرة أخرى.")
        raise HTTPException(404, "لا توجد ترجمة بهذه اللغة لهذا الفيديو. اختر لغة أخرى من القائمة.")

    base = safe_filename(info.get("title") or DEFAULT_NAME, sub_format)
    filename = f"{base[:-(len(sub_format) + 1)]}.{lang}.{sub_format}"
    media_type = "application/x-subrip" if sub_format == "srt" else "text/vtt"
    return FileResponse(path, media_type=media_type, filename=filename,
                        background=cleanup)


@app.post("/api/thumbnail")
def thumbnail(body: ThumbnailIn) -> Response:
    if not body.rights_accepted:
        raise HTTPException(403, "يجب تأكيد أن لديك حق تحميل هذا المحتوى أولاً.")
    url = validate_url(body.url)
    try:
        info = resolve_info(url)
    except HTTPException:
        raise
    except Exception as exc:
        status, message = friendly_error(exc)
        raise HTTPException(status, message) from exc
    if info.get("entries"):
        entries = [e for e in info["entries"] if e]
        if not entries:
            raise HTTPException(404, "لم نجد فيديو في هذا الرابط.")
        info = entries[0]
    check_limits(info)

    candidates = [(i, t) for i, t in enumerate(info.get("thumbnails") or [])
                  if isinstance(t, dict) and t.get("url")]
    if candidates:
        # Highest resolution wins; preference, then list position
        # (platforms usually order thumbnails smallest -> largest)
        # break ties when dimensions are missing.
        _, best = max(candidates, key=lambda pair: (
            (pair[1].get("width") or 0) * (pair[1].get("height") or 0),
            pair[1].get("preference") or 0, pair[0]))
        thumb_url = best["url"]
    else:
        thumb_url = info.get("thumbnail")
    if not thumb_url:
        raise HTTPException(404, "لا توجد صورة مصغرة لهذا الفيديو.")

    data, content_type, ext = fetch_thumbnail(thumb_url)
    filename = safe_filename(f"{info.get('title') or DEFAULT_NAME} thumbnail", ext)
    return Response(content=data, media_type=content_type, headers={
        "Content-Disposition":
            f"attachment; filename*=UTF-8''{quote(filename)}",
    })


@app.exception_handler(HTTPException)
async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)



def _materialise_brand_assets() -> None:
    """Write embedded brand files into static/assets (new or changed).

    The repo travels through a text-only snapshot channel, so binary
    brand assets live base64-encoded in app/assets_data.py. Existing
    files are refreshed when their bytes differ, so a logo update
    reaches even a persistent filesystem.
    """
    try:
        from .assets_data import ASSETS
    except Exception:
        return
    target = STATIC_DIR / "assets"
    try:
        target.mkdir(parents=True, exist_ok=True)
        for name, encoded in ASSETS.items():
            dest = target / name
            data = base64.b64decode(encoded)
            if not dest.is_file() or dest.read_bytes() != data:
                dest.write_bytes(data)
    except OSError as exc:
        print(f"[elhoss-downloader] brand asset write failed: {exc}", flush=True)


_materialise_brand_assets()

app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
