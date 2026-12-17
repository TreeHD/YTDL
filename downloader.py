"""
Downloader module for YTDL Telegram Bot.
Handles yt-dlp downloads with proxy rotation.
"""

import os
import logging
import re
import sys
import yt_dlp
from yt_dlp.utils import UserNotLive
from dataclasses import dataclass, field
from contextlib import contextmanager
from cookie_manager import cookie_snapshot
from download_errors import classify_error, error_hint, diagnostic_error, DownloadDiagnosticError

import storage_gc
from config import DOWNLOAD_DIR, get_proxy_list, load_config, get_ffmpeg_command, get_cookie_file

logger = logging.getLogger(__name__)

import urllib.request
import urllib.error
import time
from urllib.parse import urlparse


@dataclass
class LiveProbeResult:
    """A safe live-state result; transport failures are always UNKNOWN."""

    state: str  # LIVE, ENDED, or UNKNOWN
    info: dict = field(default_factory=dict)
    errors: list = field(default_factory=list)


TWITCH_CHANNEL_PREFIX = 'twitch:'

# Live recordings hold long-lived connections through the proxies. Rotating the
# WARP IP for an ordinary download or channel poll would cut every recording
# that is using it, so only the live recorder itself may decide to rotate while
# any recording is active. Mutated on the event loop, read from executor threads.
active_live_tasks = set()

# Rotating the exit IP cannot make removed or private content available.
NO_WARP_ROTATION_ERRORS = (
    'private video',
    'removed by the uploader',
)


def _is_twitch_offline(exc):
    """yt-dlp reports an offline Twitch channel as an extractor error."""
    original = getattr(exc, 'exc_info', None)
    if original and len(original) > 1 and isinstance(original[1], UserNotLive):
        return True
    return 'not currently live' in str(exc).lower()

# Download titles can exceed filesystem filename limits, especially for CJK
# titles. Keep disk filenames stable and short; the original title is still
# returned from yt-dlp for Telegram messages and upload captions.
DOWNLOAD_OUTTMPL = f'{DOWNLOAD_DIR}/%(id)s.%(ext)s'


def _twitch_channel_slug(channel_url):
    """Return the Twitch channel name for a channel URL, if it is one.

    Twitch's extractor treats an offline channel URL as a failed *stream*
    lookup. Parse its stable channel slug locally before invoking yt-dlp so an
    offline channel can still be subscribed to.
    """
    parsed = urlparse(channel_url)
    host = (parsed.hostname or '').lower()
    if host != 'twitch.tv' and not host.endswith('.twitch.tv'):
        return None

    parts = [part for part in parsed.path.split('/') if part]
    if not parts:
        return None
    return parts[0].lower()


def is_twitch_url(url):
    """Whether a stream URL is hosted on Twitch."""
    parsed = urlparse(url or '')
    host = (parsed.hostname or '').lower()
    return host == 'twitch.tv' or host.endswith('.twitch.tv')


def is_twitch_channel_id(channel_id):
    """Whether a persisted subscription ID belongs to Twitch."""
    return isinstance(channel_id, str) and channel_id.startswith(TWITCH_CHANNEL_PREFIX)


def is_legacy_numeric_channel_id(channel_id):
    """Whether a subscription ID is missing YouTube's normal channel prefix.

    Twitch subscriptions created before offline channel parsing stored a
    numeric Twitch user ID. That ID is not a YouTube channel ID and must never
    be sent to YouTube's /channel/<id>/ endpoints.
    """
    return isinstance(channel_id, str) and channel_id.isascii() and channel_id.isdigit()


def probe_live_state(url, expected_video_id=None):
    """Probe a live URL through configured proxies without conflating errors.

    This is synchronous because yt-dlp is synchronous. Async callers must run
    it in an executor. A non-live result is only meaningful for the expected
    video, never for a redirect to a different video.
    """
    errors = []
    for proxy in get_proxy_list():
        ydl_opts = {
            'quiet': True,
            'no_warnings': True,
            'extract_flat': False,
            'socket_timeout': 10,
            'retries': 1,
            'nocheckcertificate': True,
        }
        if proxy:
            ydl_opts['proxy'] = proxy
        _apply_cookie(ydl_opts)
        try:
            with cookie_youtube_dl(ydl_opts, twitch_live_probe=is_twitch_url(url)) as ydl:
                info = ydl.extract_info(url, download=False)
            video_id = info.get('id', '')
            if expected_video_id and video_id != expected_video_id:
                errors.append('resolved to a different video id')
                continue
            if info.get('is_live'):
                return LiveProbeResult('LIVE', info, errors)
            return LiveProbeResult('ENDED', info, errors)
        except Exception as exc:
            # An offline Twitch channel is a successful answer, not a transport
            # failure. Without this the recorder could never confirm the end
            # and would wait out the whole proxy-recovery window instead.
            if is_twitch_url(url) and _is_twitch_offline(exc):
                return LiveProbeResult('ENDED', errors=errors)
            errors.append(str(getattr(exc, 'source', exc))[:300])
    return LiveProbeResult('UNKNOWN', errors=errors)

# Geo restrictions should move directly to the next proxy.  Rotating WARP for
# these is wasteful: the current IP may be valid for other videos and another
# configured proxy may already be in an allowed region.
GEO_RESTRICTION_ERRORS = [
    'is not available in your country',
    'not made this video available in your country',
    'available in your country',
    'geo',
    'country',
]

# --- Errors that trigger proxy rotation ---
RETRY_ERRORS = [
    'Video unavailable',
    'blocked',
    'This video is not available',
    'content is not available',
    'Sign in to confirm your age',
    'Private video',
    'removed by the uploader',
    'uploader has not made this video available',
    'bot',
    'cookies are required',
    'Sign in to confirm you\'re not a bot',
    '403',
    'timed out',
    'timeout',
    'Connection refused',
    'Unable to download',
    'Requested format is not available',
]

def restart_warp_proxy():
    """Trigger the WARP proxy to rotate its IP."""
    logger.info("Attempting to rotate WARP IP via warp-proxy:9090...")
    try:
        req = urllib.request.Request("http://warp-proxy:9090/restart")
        with urllib.request.urlopen(req, timeout=5) as response:
            if response.status == 200:
                logger.info("WARP IP rotation triggered successfully. Waiting 10s for reconnect...")
                time.sleep(10)
                return True
    except Exception as e:
        logger.warning(f"Failed to trigger WARP restart: {e}")
    return False

def is_retryable_error(error_msg, proxy_url=None):
    """Return whether to try another proxy, rotating WARP only when appropriate."""
    kind = classify_error(error_msg)
    if kind in ('cookie_expired', 'cookie_format'):
        return False
    error_lower = str(getattr(error_msg, 'source', error_msg)).lower()
    is_geo_restriction = kind == 'geo' or any(
        pattern.lower() in error_lower for pattern in GEO_RESTRICTION_ERRORS
    )
    matched = kind in ('proxy', 'network', 'blocked', 'auth') or is_geo_restriction or any(
        pattern.lower() in error_lower for pattern in RETRY_ERRORS
    )
    if matched:
        logger.info(f"Retryable error matched: {str(error_msg)[:100]}")
        if is_geo_restriction:
            logger.info("Geo restriction detected; trying the next proxy without rotating WARP.")
        elif proxy_url and 'warp-proxy' in proxy_url:
            if active_live_tasks:
                logger.info("Live recording active; trying the next proxy without rotating WARP.")
            elif any(pattern in error_lower for pattern in NO_WARP_ROTATION_ERRORS):
                logger.info("Content is unavailable; trying the next proxy without rotating WARP.")
            else:
                restart_warp_proxy()
    return matched

_cookie_logged = False

def _apply_cookie(ydl_opts):
    """Inject cookiefile, EJS runtime, and common options into ydl_opts."""
    global _cookie_logged
    cookie_file = get_cookie_file()
    if cookie_file:
        ydl_opts['cookiefile'] = cookie_file
        if not _cookie_logged:
            logger.info("Cookie in use: %s", cookie_file)
            _cookie_logged = True
    else:
        if not _cookie_logged:
            logger.info("No cookie file found, proceeding without cookies")
            _cookie_logged = True
    # Always enable EJS for n-parameter solving (needed regardless of cookies)
    ydl_opts['remote_components'] = ['ejs:github']
    ydl_opts['quiet'] = False
    ydl_opts['no_warnings'] = False
    return ydl_opts

@contextmanager
def cookie_youtube_dl(options, *, twitch_live_probe=False):
    with cookie_snapshot(options.get('cookiefile')) as snapshot:
        options = dict(options)
        if snapshot:
            options['cookiefile'] = snapshot
        diagnostics = CookieDiagnosticLogger(twitch_live_probe=twitch_live_probe)
        options['logger'] = diagnostics
        # yt-dlp only emits the full FFmpeg stderr when verbose is enabled.
        options['verbose'] = True
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                yield ydl
        except Exception as exc:
            if diagnostics.cookie_warning and classify_error(exc) in ('auth', 'blocked', 'cookie_expired'):
                raise diagnostic_error(diagnostics.cookie_warning) from exc
            raise


class CookieDiagnosticLogger:
    """yt-dlp reports revoked YouTube cookies as a warning before failing."""

    def __init__(self, *, twitch_live_probe=False):
        self.cookie_warning = None
        self.twitch_live_probe = twitch_live_probe

    def debug(self, message):
        # yt-dlp sends captured FFmpeg stderr here only after a failed process.
        # Do not expose verbose startup configuration or command-line secrets.
        detail = str(message).removeprefix('[debug] ')
        if detail.startswith(('ffmpeg version ', 'avconv version ')) or 'Conversion failed!' in detail:
            detail = re.sub(r"(?i)\b(?:https?|socks5h?|rtmps?)://[^\s]+", '<redacted-url>', detail)
            logger.error('FFmpeg failure details (last 8000 characters):\n%s', detail[-8000:])
        elif not str(message).startswith('[debug] '):
            logger.debug('%s', message)

    def warning(self, message):
        if classify_error(message) in ('cookie_expired', 'cookie_format'):
            self.cookie_warning = message
        logger.warning('%s', message)

    def error(self, message):
        # yt-dlp emits both the message and its verbose traceback while handling
        # UserNotLive, before extract_info raises the wrapped DownloadError.
        if self.twitch_live_probe and isinstance(sys.exc_info()[1], UserNotLive):
            return
        logger.error('%s', message)


# --- Video Info Extraction ---
def get_video_info(url):
    """Extract video info without downloading to check file size."""
    proxy_list = get_proxy_list()
    last_error = None
    
    for proxy in proxy_list:
        ydl_opts = {
            'quiet': True,
            'no_warnings': True,
            'extract_flat': False,
            'socket_timeout': 10,
            'retries': 2,
            'nocheckcertificate': True,
                    }
        if proxy:
            ydl_opts['proxy'] = proxy
        _apply_cookie(ydl_opts)

        try:
            with cookie_youtube_dl(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                filesize = info.get('filesize') or info.get('filesize_approx') or 0
                
                if not filesize and info.get('formats'):
                    for fmt in info.get('formats', []):
                        if fmt.get('filesize'):
                            filesize = max(filesize, fmt.get('filesize', 0))
                        elif fmt.get('filesize_approx'):
                            filesize = max(filesize, fmt.get('filesize_approx', 0))
                
                return {
                    'title': info.get('title', 'Unknown'),
                    'id': info.get('id', ''),
                    'duration': info.get('duration', 0),
                    'filesize_mb': filesize / (1024 * 1024) if filesize else 0,
                    'uploader': info.get('uploader', 'Unknown'),
                    'channel_id': info.get('channel_id', ''),
                    'is_live': info.get('is_live', False),
                }
        except Exception as e:
            last_error = e
            if is_retryable_error(e):
                continue
            raise diagnostic_error(e) from e
    
    raise diagnostic_error(last_error or "Could not extract video info")

def get_channel_info(channel_url):
    """Get channel information including ID and name."""
    twitch_channel = _twitch_channel_slug(channel_url)
    if twitch_channel:
        # Do not ask the Twitch stream extractor for channel metadata here:
        # it intentionally fails while the broadcaster is offline.
        return {
            'channel_id': f'{TWITCH_CHANNEL_PREFIX}{twitch_channel}',
            'channel_name': twitch_channel,
            'url': f'https://www.twitch.tv/{twitch_channel}',
        }

    proxy_list = get_proxy_list()
    last_error = None
    
    for proxy in proxy_list:
        ydl_opts = {
            'quiet': True,
            'no_warnings': True,
            'extract_flat': True,
            'playlist_items': '0',
            'socket_timeout': 10,
            'retries': 2,
            'nocheckcertificate': True,
                        'no_color': True,
        }
        if proxy:
            ydl_opts['proxy'] = proxy
        _apply_cookie(ydl_opts)

        try:
            with cookie_youtube_dl(ydl_opts) as ydl:
                info = ydl.extract_info(channel_url, download=False)
                return {
                    'channel_id': info.get('channel_id') or info.get('id', ''),
                    'channel_name': info.get('channel') or info.get('uploader') or info.get('title', 'Unknown'),
                    'url': info.get('webpage_url', channel_url),
                }
        except Exception as e:
            last_error = e
            if is_retryable_error(e):
                continue
            raise diagnostic_error(e) from e
    
    raise diagnostic_error(last_error or "Could not extract channel info")

def get_latest_videos(channel_id, limit=5):
    """Get latest videos from a channel. Merges results across proxies to catch geo-restricted ones."""
    # Twitch subscriptions are live-only. They must never be queried through
    # YouTube's /channel/<id>/videos endpoint.
    if is_twitch_channel_id(channel_id):
        return []
    if is_legacy_numeric_channel_id(channel_id):
        logger.warning("Skipping legacy numeric subscription ID; it is not a YouTube channel ID")
        return []

    proxy_list = get_proxy_list()
    channel_url = f"https://www.youtube.com/channel/{channel_id}/videos"
    all_videos = {}

    for proxy in proxy_list:
        ydl_opts = {
            'quiet': True,
            'no_warnings': True,
            'extract_flat': True,
            'playlistend': limit,
            'socket_timeout': 10,
            'retries': 2,
            'nocheckcertificate': True,
            'no_color': True,
        }
        if proxy:
            ydl_opts['proxy'] = proxy
        _apply_cookie(ydl_opts)

        try:
            with cookie_youtube_dl(ydl_opts) as ydl:
                info = ydl.extract_info(channel_url, download=False)
                for entry in info.get('entries', []):
                    if entry and entry.get('id'):
                        vid_id = entry['id']
                        if vid_id not in all_videos:
                            all_videos[vid_id] = {
                                'id': vid_id,
                                'title': entry.get('title', 'Unknown'),
                                'url': entry.get('url') or f"https://www.youtube.com/watch?v={vid_id}",
                            }
        except Exception as e:
            if is_retryable_error(e, proxy):
                continue
            logger.warning(f"Failed to get latest videos via proxy={proxy}: {e}")
            continue

    return list(all_videos.values())[:limit]

# --- Main Download Function ---
@storage_gc.protects_general
def download_content(url, progress_callback=None, audio_only=False, audio_format='m4a', max_height=1080, task_id=None, cancelled_tasks=None):
    """Download content with proxy rotation on geo-restriction errors."""
    proxy_list = get_proxy_list()
    last_error = None
    
    disk_error = storage_gc.admission_error()
    if disk_error:
        raise DownloadDiagnosticError(disk_error)
    last_disk_check = 0.0

    # Track actual downloaded filename from progress hook
    actual_downloaded = [None]
    
    def progress_adapter(d):
        nonlocal last_disk_check
        now = time.monotonic()
        if now - last_disk_check >= 5 or d.get('status') == 'finished':
            last_disk_check = now
            disk_error = storage_gc.admission_error()
            if disk_error:
                raise DownloadDiagnosticError(disk_error)
        if task_id and cancelled_tasks and task_id in cancelled_tasks:
            raise Exception("Download cancelled by user")
        if d.get('status') == 'finished':
            actual_downloaded[0] = d.get('filename')
        if progress_callback:
            progress_callback(d)

    for proxy_idx, proxy in enumerate(proxy_list):
        proxy_label = proxy if proxy else "Direct (no proxy)"
        logger.info(f"Attempting download with proxy [{proxy_idx+1}/{len(proxy_list)}]: {proxy_label}")
        actual_downloaded[0] = None  # Reset for each proxy attempt
        
        if audio_only:
            ydl_opts = {
                'outtmpl': DOWNLOAD_OUTTMPL,
                'format': 'bestaudio/best',
                'postprocessors': [
                    {
                        'key': 'FFmpegExtractAudio',
                        'preferredcodec': audio_format,
                        'preferredquality': '192',
                    },
                    {'key': 'FFmpegThumbnailsConvertor', 'format': 'jpg', 'when': 'before_dl'},
                ],
                'noplaylist': True,
                'quiet': True,
                'ffmpeg_location': get_ffmpeg_command(),
                'writethumbnail': True,
                'overwrites': True,
                'progress_hooks': [progress_adapter],
                'socket_timeout': 30,
                'retries': 3,
                'nocheckcertificate': True,
                            }
        else:
            ydl_opts = {
                'outtmpl': DOWNLOAD_OUTTMPL,
                'format': f'bestvideo[height<={max_height}][vcodec!~=av01]+bestaudio/best[height<={max_height}]/best',
                'merge_output_format': 'mp4',
                'noplaylist': True,
                'quiet': True,
                'ffmpeg_location': get_ffmpeg_command(),
                'writethumbnail': True,
                'overwrites': True,
                'buffer_size': 1024 * 8,
                'http_chunk_size': 2097152,
                'progress_hooks': [progress_adapter],
                'postprocessors': [
                    {'key': 'FFmpegVideoConvertor', 'preferedformat': 'mp4'},
                    {'key': 'FFmpegThumbnailsConvertor', 'format': 'jpg', 'when': 'before_dl'},
                    {'key': 'FFmpegExtractAudio', 'nopostoverwrites': False} if audio_only else {'key': 'FFmpegMetadata'}
                ],
                'socket_timeout': 30,
                'retries': 3,
                'nocheckcertificate': True,
                            }
        
        if proxy:
            ydl_opts['proxy'] = proxy
        _apply_cookie(ydl_opts)

        try:
            with cookie_youtube_dl(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                filename = ydl.prepare_filename(info)
                
                # Handle audio extension
                if audio_only:
                    base, _ = os.path.splitext(filename)
                    filename = base + f'.{audio_format}'
                else:
                    if not os.path.exists(filename):
                        base, _ = os.path.splitext(filename)
                        for ext in ['.mp4', '.mkv', '.webm']:
                            if os.path.exists(base + ext):
                                filename = base + ext
                                break
                
                # Fallback: if file doesn't exist (e.g. album URL where
                # prepare_filename returns the album name instead of the
                # actual track name), use the filename captured from
                # the progress hook.
                if not os.path.exists(filename) and actual_downloaded[0]:
                    hook_base, _ = os.path.splitext(actual_downloaded[0])
                    if audio_only:
                        alt = hook_base + f'.{audio_format}'
                    else:
                        alt = None
                        for ext in ['.mp4', '.mkv', '.webm']:
                            if os.path.exists(hook_base + ext):
                                alt = hook_base + ext
                                break
                        if not alt:
                            alt = actual_downloaded[0]
                    if os.path.exists(alt):
                        logger.info(f"prepare_filename mismatch, using actual file: {alt}")
                        filename = alt
                
                # Handle thumbnail path
                # Postprocessors normally delete their source files. Never
                # report success unless the resolved output actually survived.
                if not os.path.isfile(filename) or os.path.getsize(filename) == 0:
                    raise FileNotFoundError(
                        f"Downloaded media output is missing or empty after postprocessing: {filename}"
                    )
                thumb_path = None
                base_no_ext, _ = os.path.splitext(filename)
                # yt-dlp often creates .jpg or .webp
                for t_ext in ['.jpg', '.jpeg', '.webp']:
                    potential_thumb = base_no_ext + t_ext
                    if os.path.exists(potential_thumb):
                        thumb_path = potential_thumb
                        break
                logger.info(f"Download successful: {filename} (Thumb: {thumb_path})")
                return filename, info.get('title', 'video'), info.get('id', ''), thumb_path
                
        except Exception as e:
            last_error = e
            
            if is_retryable_error(last_error, proxy):
                # If geo-restricted or bot detected, try next proxy
                if progress_callback:
                    progress_callback({'status': 'geo_err', 'msg': (error_hint(last_error) or '下載失敗。') + ' 正在嘗試下一個連線。'})
                continue
            else:
                logger.error(f"Non-geo error, stopping retry: {last_error}")
                raise diagnostic_error(e) from e
    
    error = diagnostic_error(last_error or 'Download failed without a result')
    raise DownloadDiagnosticError(f'已嘗試全部 {len(proxy_list)} 個連線（含直連，如有設定）。最後錯誤：{error}') from last_error

# --- Playlist Info ---
def get_playlist_info(url):
    """Get playlist information without downloading."""
    proxy_list = get_proxy_list()
    last_error = None
    
    for proxy in proxy_list:
        ydl_opts = {
            'quiet': True,
            'no_warnings': True,
            'extract_flat': True,
            'socket_timeout': 10,
            'retries': 2,
            'nocheckcertificate': True,
                        'no_color': True,
        }
        if proxy:
            ydl_opts['proxy'] = proxy
        _apply_cookie(ydl_opts)

        try:
            with cookie_youtube_dl(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                entries = info.get('entries', [])
                return {
                    'title': info.get('title', 'Playlist'),
                    'id': info.get('id', ''),
                    'count': len(entries) if entries else 0,
                    'uploader': info.get('uploader', 'Unknown'),
                    'entries': [{'url': e.get('url') or f"https://www.youtube.com/watch?v={e.get('id')}", 'title': e.get('title', 'Unknown')} for e in entries if e]
                }
        except Exception as e:
            last_error = e
            if is_retryable_error(e, proxy):
                continue
            raise diagnostic_error(e) from e
    
    raise diagnostic_error(last_error or "Could not extract playlist info")

def is_playlist(url):
    """Check if URL is a playlist or a single video."""
    proxy_list = get_proxy_list()
    
    for proxy in proxy_list:
        ydl_opts = {
            'quiet': True,
            'extract_flat': True,
            'no_warnings': True,
        }
        if proxy:
            ydl_opts['proxy'] = proxy
        _apply_cookie(ydl_opts)

        try:
            with cookie_youtube_dl(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                # Check if it has entries (playlist)
                # ie_key is usually present for nested items, we want the top level to be a playlist
                return 'entries' in info and bool(info.get('entries'))
        except Exception as e:
            if is_retryable_error(e, proxy):
                continue
            return False
    return False

def get_live_info(channel_id):
    """Check a channel's live endpoint without treating lookup errors as off-air."""
    if is_legacy_numeric_channel_id(channel_id):
        logger.warning("Skipping live lookup for legacy numeric subscription ID")
        return LiveProbeResult('UNKNOWN', errors=['Legacy numeric ID has no platform or channel name'])

    proxy_list = get_proxy_list()
    is_twitch = is_twitch_channel_id(channel_id)
    live_url = (
        f"https://www.twitch.tv/{channel_id[len(TWITCH_CHANNEL_PREFIX):]}"
        if is_twitch else f"https://www.youtube.com/channel/{channel_id}/live"
    )

    for proxy in proxy_list:
        ydl_opts = {
            'quiet': True,
            'no_warnings': True,
            'extract_flat': False,
            'socket_timeout': 10,
            'retries': 1,
            'nocheckcertificate': True,
        }
        if proxy:
            ydl_opts['proxy'] = proxy
        _apply_cookie(ydl_opts)
        try:
            with cookie_youtube_dl(ydl_opts, twitch_live_probe=is_twitch) as ydl:
                info = ydl.extract_info(live_url, download=False)
                if info.get('is_live'):
                    return LiveProbeResult('LIVE', {
                        'id': info.get('id', ''),
                        'title': info.get('title', 'Live Stream'),
                        'url': info.get('webpage_url', live_url),
                        'uploader': info.get('uploader', 'Unknown'),
                        'is_live': True
                    })
                return LiveProbeResult('ENDED', info)
        except Exception as exc:
            # Unlike YouTube's /live redirect, an offline Twitch channel is
            # reported by yt-dlp as an extractor error. This is an expected
            # state, not a failed monitor check.
            if is_twitch and _is_twitch_offline(exc):
                return LiveProbeResult('ENDED')
            logger.warning("Live discovery failed via proxy=%s: %s", bool(proxy), exc)
            continue
    return LiveProbeResult('UNKNOWN')

def get_stream_url(url):
    """Get the direct stream URL (HLS/Dash) and the proxy used."""
    proxy_list = get_proxy_list()
    for proxy in proxy_list:
        ydl_opts = {
            'quiet': True,
            'format': 'best',
            'socket_timeout': 15,
            'nocheckcertificate': True,
                    }
        if proxy:
            ydl_opts['proxy'] = proxy
        _apply_cookie(ydl_opts)
        try:
            with cookie_youtube_dl(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                return info.get('url'), proxy
        except:
            continue
    return None, None
