"""ElhossDL — free-tier media downloader (Render Free friendly).

Single service: FastAPI + yt-dlp + ffmpeg. No database, no permanent
storage: files are downloaded to a temp dir and streamed back, then deleted.
Only for content the user owns or is licensed to download. DRM-protected
sources and anything requiring circumvention are refused.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import unicodedata
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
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

app = FastAPI(title="ElhossDL", version="1.0.0")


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


def safe_filename(title: str, ext: str) -> str:
    title = unicodedata.normalize("NFKC", title or "elhossdl")
    title = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", title).strip()
    title = re.sub(r"\s+", " ", title)[:80].strip() or "elhossdl"
    return f"{title}.{ext}"


def base_opts() -> dict:
    return {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": SOCKET_TIMEOUT,
        "retries": 2,
        "fragment_retries": 2,
        "concurrent_fragment_downloads": 2,  # gentle on 512 MB RAM
    }


def extract(url: str, download: bool = False, extra: dict | None = None) -> dict:
    opts = {**base_opts(), **(extra or {})}
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=download)


YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com",
                 "music.youtube.com", "youtu.be", "www.youtube-nocookie.com"}
# Player clients to retry with when YouTube hides a video or its formats
# from the default client (SABR/region/bot walls differ per client).
# tv last: YouTube sometimes applies DRM to ALL videos on the tv client
# (yt-dlp issue 12563), so it is the least trustworthy fallback.
YOUTUBE_CLIENTS = ["android_vr", "ios", "mweb", "web", "tv"]


def extract_with_fallbacks(url: str, download: bool = False,
                           extra: dict | None = None,
                           per_attempt=None) -> dict:
    """Try the default extractor, then alternate YouTube player clients.

    per_attempt(attempt_index) may return extra opts merged for that try
    (used by downloads to give each attempt a clean output template).
    The last real error is re-raised so friendly_error can name it.
    """
    host = (urlparse(url).hostname or "").lower()
    attempts: list[dict] = [{}]
    if host in YOUTUBE_HOSTS:
        attempts += [{"extractor_args": {"youtube": {"player_client": [c]}}}
                     for c in YOUTUBE_CLIENTS]
    errors: list[Exception] = []
    for i, attempt in enumerate(attempts):
        opts = {**attempt, **(extra or {})}
        if per_attempt is not None:
            opts.update(per_attempt(i))
        try:
            return extract(url, download=download, extra=opts)
        except Exception as exc:  # yt-dlp raises many shapes
            errors.append(exc)
            print(f"[elhossdl] attempt {i} ({attempt or 'default'}) failed: {exc}",
                  flush=True)
            msg = str(exc).lower()
            # No point retrying other clients for these. DRM is NOT in
            # this list: one client (notably tv) can report DRM for a
            # public video while another serves it fine, so every
            # client gets its chance before we classify.
            if any(k in msg for k in ("private video", "login required",
                                      "unsupported url", "max-filesize",
                                      "file is larger")):
                break
    assert errors
    # Classify from the aggregate: only call it DRM when EVERY attempt
    # said so explicitly; otherwise surface the last non-DRM error,
    # which names the real blocker (bot wall, region, format, ...).
    non_drm = [e for e in errors if not is_explicit_drm(e)]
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
        print(f"[elhossdl] ffprobe failed for {path.name}: {exc}", flush=True)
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
        print("[elhossdl] ffmpeg missing; returning original file", flush=True)
        return path
    pixel_seconds = probe["width"] * probe["height"] * max(probe["duration"], 1)
    if not video_ok and pixel_seconds > TRANSCODE_MAX_PIXEL_SECONDS:
        print(f"[elhossdl] {probe['video_codec']} source too large to "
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
    print(f"[elhossdl] transcoding {probe['video_codec']}/"
          f"{probe['audio_codec']} -> h264/aac mp4", flush=True)
    try:
        subprocess.run(cmd, capture_output=True, text=True,
                       timeout=TRANSCODE_TIMEOUT_SEC, check=True)
    except Exception as exc:
        print(f"[elhossdl] transcode failed, returning original: {exc}",
              flush=True)
        out_path.unlink(missing_ok=True)
        return path
    if not out_path.is_file() or out_path.stat().st_size == 0:
        out_path.unlink(missing_ok=True)
        return path
    path.unlink(missing_ok=True)
    return out_path


# ---------------------------------------------------------------- models
class ResolveIn(BaseModel):
    url: str = Field(min_length=4, max_length=2048)


class DownloadIn(BaseModel):
    url: str = Field(min_length=4, max_length=2048)
    quality: int | None = Field(default=None, ge=144, le=4320)  # max height
    audio_only: bool = False
    rights_accepted: bool = False


# ---------------------------------------------------------------- routes
@app.get("/health")
def health() -> dict:
    return {"ok": True, "service": "elhossdl", "yt_dlp": yt_dlp.version.__version__}


@app.post("/api/resolve")
def resolve(body: ResolveIn) -> JSONResponse:
    url = validate_url(body.url)
    try:
        info = extract_with_fallbacks(url, download=False)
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
    })


@app.post("/api/download")
def download(body: DownloadIn) -> FileResponse:
    if not body.rights_accepted:
        raise HTTPException(403, "يجب تأكيد أن لديك حق تحميل هذا المحتوى أولاً.")
    url = validate_url(body.url)

    tmpdir = tempfile.mkdtemp(prefix="elhossdl-")
    cleanup = BackgroundTask(shutil.rmtree, tmpdir, ignore_errors=True)
    try:
        if body.audio_only:
            fmt = "bestaudio[ext=m4a]/bestaudio/best"
            postprocessors = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]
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
            return {"outtmpl": str(sub / "media.%(ext)s")}

        info = extract_with_fallbacks(url, download=True, extra=opts,
                                      per_attempt=per_attempt)
        check_limits(info)
    except HTTPException:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(tmpdir, ignore_errors=True)
        status, message = friendly_error(exc)
        raise HTTPException(status, message) from exc

    files = [p for p in Path(tmpdir).rglob("*")
             if p.is_file() and p.stat().st_size > 0
             and p.suffix not in {".part", ".ytdl"}]
    if not files:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise HTTPException(502, "اكتمل الطلب لكن لم يصل ملف. جرّب جودة أقل.")
    path = max(files, key=lambda p: p.stat().st_size)
    if not body.audio_only:
        path = ensure_compatible_mp4(path)
    if path.stat().st_size > MAX_FILESIZE_MB * 1024 * 1024:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise HTTPException(413, f"حجم الملف أكبر من حد الخطة المجانية ({MAX_FILESIZE_MB} ميجا). اختر جودة أقل.")

    filename = safe_filename(info.get("title") or "elhossdl", path.suffix.lstrip(".") or "mp4")
    media_type = "audio/mpeg" if path.suffix == ".mp3" else "video/mp4"
    return FileResponse(path, media_type=media_type, filename=filename, background=cleanup)


@app.exception_handler(HTTPException)
async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
