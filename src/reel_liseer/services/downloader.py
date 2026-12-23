import html
import logging
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urljoin
from uuid import uuid4

import imageio_ffmpeg
import yt_dlp
from curl_cffi import requests as browser_requests

from reel_liseer import config
from reel_liseer.services import cookies

ffmpeg_path = imageio_ffmpeg.get_ffmpeg_exe()

ydl_opts = {}
ydl_opts['paths'] = {'home': config.DOWNLOAD_PATH}
ydl_opts['format'] = 'bestvideo+bestaudio/best'

ydl_opts["ffmpeg_location"] = ffmpeg_path

ydl_opts['merge_output_format'] = 'mp4'
ydl_opts['retries'] = 3
ydl_opts['fragment_retries'] = 3
# ydl_opts['postprocessors'] = [
#     {
#         'key': 'FFmpegMetadata',
#         'when': 'after_move'
#     }
# ]
ydl_opts['concurrent_fragment_downloads'] = 1

logger = logging.getLogger(__name__)


# Lightest first. yt-dlp's own provider preference ranks deno first, so
# enabling several runtimes at once would still run deno first -- and on the
# 512 MB server instance that gets the (V8) deno process OOM-killed
# (returncode: -9) before any lighter fallback is tried. Enable exactly one.
_RUNTIME_PREFERENCE = ('quickjs', 'node', 'deno', 'bun')
# QuickJS builds older than these need minutes for the player JS challenge.
_QUICKJS_MIN = (2025, 4, 26)
_QUICKJS_NG_MIN = (0, 12, 0)


def _quickjs_recent(path: str) -> bool:
    try:
        out = subprocess.run([path, '--help'], capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    match = re.search(r'QuickJS(-ng)? version (\S+)', out or '')
    if not match:
        return False
    try:
        # Bellard prints dashed dates (2026-06-04), QuickJS-NG dotted (0.14.0).
        version = tuple(int(part) for part in re.split(r'[.\-]', match.group(2)) if part.isdigit())
    except ValueError:
        return False
    minimum = _QUICKJS_NG_MIN if match.group(1) else _QUICKJS_MIN
    return version >= minimum


def _available_runtimes() -> dict:
    found: dict = {}
    if (qjs := shutil.which('qjs')) and _quickjs_recent(qjs):
        found['quickjs'] = {'path': qjs}
    if shutil.which('node'):
        found['node'] = {}
    try:
        import deno

        found['deno'] = {'path': str(deno.find_deno_bin())}
    except Exception:  # noqa: BLE001 - optional dependency / binary missing
        if shutil.which('deno'):
            found['deno'] = {}
    if shutil.which('bun'):
        found['bun'] = {}
    return found


def js_runtimes() -> dict:
    available = _available_runtimes()
    wanted = (config.JS_RUNTIME or 'auto').lower()
    if wanted != 'auto':
        return {wanted: available[wanted]} if wanted in available else {}
    for name in _RUNTIME_PREFERENCE:
        if name in available:
            return {name: available[name]}
    return {}


JS_RUNTIMES = js_runtimes()


def _want_jitless() -> bool:
    # V8 without JIT uses far less memory on the big player script, at some
    # speed. Auto = on when deno (the pip-bundled server runtime) is chosen.
    if 'deno' not in JS_RUNTIMES:
        return False
    return True if config.JS_JITLESS is None else config.JS_JITLESS


@contextmanager
def _opts(**overrides):
    opts = dict(ydl_opts)
    if JS_RUNTIMES:
        opts['js_runtimes'] = JS_RUNTIMES
    if _want_jitless():
        opts['extractor_args'] = {'youtube-ejs': {'jitless': ['true']}}
    for key, value in overrides.items():
        if value is None:
            opts.pop(key, None)
        else:
            opts[key] = value
    with cookies.cookiefile() as cookie_path:
        if cookie_path:
            opts['cookiefile'] = cookie_path
        yield opts

OUTTMPL = '%(title).100s.%(ext)s'

BROWSER_UA = (
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/138.0 Safari/537.36'
)

_INSTAGRAM_FALLBACK_LSD = '0'
_INSTAGRAM_URL_RE = re.compile(r'^https?://(?:[^/?#]+\.)?instagram\.com(?:[/?#]|$)', re.IGNORECASE)
_INSTAGRAM_SHARE_RE = re.compile(r'^https?://(?:[^/?#]+\.)?instagram\.com/share/[^?#]+', re.IGNORECASE)
_INSTAGRAM_POST_RE = re.compile(
    r'^https?://(?:www\.)?instagram\.com/(?:[^/?#]+/)?(?:p|tv|reels?|stories)/[^/?#]+',
    re.IGNORECASE,
)
_RATE_LIMIT_RE = re.compile(r'(?<!\d)429(?!\d)|too many requests', re.IGNORECASE)


def _is_instagram_url(url: str) -> bool:
    return bool(_INSTAGRAM_URL_RE.match(url or ''))


def _is_rate_limit_error(exc: BaseException) -> bool:
    return bool(_RATE_LIMIT_RE.search(str(exc)))


def resolve_instagram_share(url: str) -> str:
    if not _INSTAGRAM_SHARE_RE.match(url or ''):
        return url
    response = browser_requests.get(url, impersonate='chrome', allow_redirects=False, timeout=15)
    target = urljoin(url, response.headers.get('Location') or '')
    if _INSTAGRAM_SHARE_RE.match(target) or not _INSTAGRAM_POST_RE.match(target):
        raise RuntimeError(f"Instagram did not open this share link (HTTP {response.status_code}): {url}")
    return target


def _enable_instagram_fallback() -> bool:
    try:
        from yt_dlp.extractor.instagram import InstagramIE
    except (ImportError, AttributeError):
        return False
    if getattr(InstagramIE, '_lsd_token', None):
        return False
    InstagramIE._lsd_token = _INSTAGRAM_FALLBACK_LSD
    return True


def _extract_info(url: str, opts: dict, *, download: bool):
    def run():
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=download)
            filename = ydl.prepare_filename(info) if download else None
            return info, filename

    try:
        return run()
    except Exception as exc:
        if not (_is_instagram_url(url) and _is_rate_limit_error(exc) and _enable_instagram_fallback()):
            raise
        logger.warning("Instagram session setup was rate-limited for %s; retrying without it", url)
        return run()


REDDIT_POST_RE = re.compile(
    r'^https?://(?:www\.|old\.|new\.|m\.|np\.)?reddit\.com/'
    r'(?P<path>(?:r/[^/?#]+/)?comments/[A-Za-z0-9]+)(?:/[^?#]*)?/?(?:[?#].*)?$',
    re.IGNORECASE,
)
REDDIT_SHORT_RE = re.compile(
    r'^https?://(?:www\.)?redd\.it/(?P<id>[A-Za-z0-9]+)/?(?:[?#].*)?$',
    re.IGNORECASE,
)
_REDDIT_TITLE_RE = re.compile(r'id="embed-title".*?<h1[^>]*>(.*?)</h1>', re.DOTALL)
_REDDIT_VIDEO_ID_RE = re.compile(r'v\.redd\.it/([A-Za-z0-9]{8,})')

GOOD_VIDEO_CODECS = ('avc1', 'h264', 'hev1', 'hvc1')
KNOWN_BAD_VIDEO_CODECS = ('vp9', 'vp09', 'vp8', 'av01', 'theora', 'mp4v')


def _media_metadata(info: dict, url: str, path: str, title: str | None = None) -> dict:
    return {
        'path': path,
        'title': title or info.get('title') or 'media',
        'duration': info.get('duration'),
        'width': info.get('width'),
        'height': info.get('height'),
        'ext': info.get('ext'),
        'webpage_url': info.get('webpage_url') or url,
    }


def _codec_tier(fmt: dict) -> int | None:
    vcodec = fmt.get('vcodec')
    if vcodec == 'none':
        return None
    if vcodec is None:
        return 1
    vcodec = vcodec.lower()
    if any(bad in vcodec for bad in KNOWN_BAD_VIDEO_CODECS):
        return 3
    if any(good in vcodec for good in GOOD_VIDEO_CODECS):
        return 0
    return 1


def select_format(info: dict) -> str | None:
    formats = info.get('formats') or [info]

    videos = [f for f in formats if f.get('vcodec') != 'none']
    if not videos:
        return None

    videos.sort(key=lambda f: (
        _codec_tier(f),
        -(f.get('height') or 0),
        -(f.get('tbr') or 0),
    ))
    video = videos[0]

    if video.get('acodec') != 'none':
        return video['format_id']

    audios = [
        f for f in formats
        if f.get('vcodec') == 'none' and f.get('acodec') != 'none'
    ]
    if not audios:
        return video['format_id']

    audios.sort(key=lambda f: -(f.get('tbr') or 0))
    return f"{video['format_id']}+{audios[0]['format_id']}"


def _request(url: str, cookie_header: str | None = None) -> urllib.request.Request:
    headers = {'User-Agent': BROWSER_UA, 'Accept-Language': 'en-US,en;q=0.9'}
    if cookie_header:
        headers['Cookie'] = cookie_header
    return urllib.request.Request(url, headers=headers)


def _fetch_text(url: str, timeout: float = 15, cookie_header: str | None = None) -> str:
    with urllib.request.urlopen(_request(url, cookie_header), timeout=timeout) as response:  # noqa: S310
        return response.read().decode('utf-8', 'replace')


def _fetch_final_url(url: str, timeout: float = 15, cookie_header: str | None = None) -> str:
    with urllib.request.urlopen(_request(url, cookie_header), timeout=timeout) as response:  # noqa: S310
        return response.geturl()


def _reddit_cookie_header() -> str | None:
    with cookies.cookiefile() as path:
        if not path:
            return None
        pairs = []
        for line in Path(path).read_text(encoding='utf-8', errors='replace').splitlines():
            fields = line.removeprefix('#HttpOnly_').split('\t')
            if len(fields) != 7:
                continue
            domain = fields[0].lstrip('.').lower()
            if domain == 'reddit.com' or domain.endswith('.reddit.com'):
                pairs.append(f'{fields[5]}={fields[6]}')
        return '; '.join(pairs) or None


def resolve_reddit(url: str) -> tuple[str | None, str | None]:
    url = url or ''
    cookie_header = _reddit_cookie_header() if REDDIT_SHORT_RE.match(url) or REDDIT_POST_RE.match(url) else None

    if REDDIT_SHORT_RE.match(url):
        try:
            url = _fetch_final_url(url, cookie_header=cookie_header)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            logger.warning("reddit shortlink %s unavailable: %s", url, exc)
            return None, None

    match = REDDIT_POST_RE.match(url)
    if not match:
        return None, None

    path = match.group('path')
    title = None
    for page_url in (
        f"https://embed.reddit.com/{path}/",
        f"https://old.reddit.com/{path}/",
        f"https://www.reddit.com/{path}/",
    ):
        try:
            page = _fetch_text(page_url, cookie_header=cookie_header)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            logger.warning("reddit page %s unavailable: %s", page_url, exc)
            continue

        if title is None:
            title_match = _REDDIT_TITLE_RE.search(page)
            if title_match:
                title = html.unescape(re.sub(r'<[^>]+>', '', title_match.group(1))).strip() or None

        video_id = _REDDIT_VIDEO_ID_RE.search(page)
        if video_id:
            return f"https://v.redd.it/{video_id.group(1)}/HLSPlaylist.m3u8", title

    return None, title


def download(url):
    url = resolve_instagram_share(url)
    direct_url, reddit_title = resolve_reddit(url)
    source = direct_url or url

    with _opts(format=None, merge_output_format=None) as metadata_opts:
        info_dict, _ = _extract_info(source, metadata_opts, download=False)

    if info_dict.get('_type') == 'playlist' and info_dict.get('entries'):
        info_dict = info_dict['entries'][0]

    format_spec = select_format(info_dict)
    if not format_spec:
        raise RuntimeError(f"no playable video format found: {url}")

    with _opts(format=format_spec, outtmpl=f"{uuid4().hex}_{OUTTMPL}") as opts:
        info_dict, filename = _extract_info(source, opts, download=True)
        downloaded_file = Path(filename)

    if not downloaded_file.is_file() or downloaded_file.stat().st_size == 0:
        downloaded_file.unlink(missing_ok=True)
        raise RuntimeError(f"yt-dlp produced no file for {url}")

    return _media_metadata(info_dict, url, str(downloaded_file), reddit_title)

def format_size(b: int) -> str:
    orig, i = b, 0
    while b >= 1024 and i < 5:
        b /= 1024
        i += 1
    u = ["Bytes", "KB", "MB", "GB", "TB", "PB"][i]
    return f"{b:.2f} {u}" if i else f"{orig} Bytes"


def get_video_formats(url):
    url = resolve_instagram_share(url)
    direct_url, reddit_title = resolve_reddit(url)

    with _opts(format=None, merge_output_format=None) as l_ydl_opts:
        meta, _ = _extract_info(direct_url or url, l_ydl_opts, download=False)

    formats = meta.get('formats', [])
    video_formats = {}

    for f in formats:
        if not f.get('vcodec') or f.get('vcodec') == 'none':
            continue

        height = f.get('height')
        if not height:
            continue

        size = f.get('filesize') or f.get('filesize_approx')

        if not size and f.get('tbr') and meta.get('duration'):
            size = f['tbr'] * 1000 / 8 * meta['duration']

        current = video_formats.get(height)

        score = (
            1 if f.get('ext') == 'mp4' else 0,
            1 if f.get('acodec') and f.get('acodec') != 'none' else 0,
            f.get('fps') or 0,
            f.get('tbr') or 0,
        )

        if current is None or score > current['_score']:
            video_formats[height] = {
                'format_id': f.get('format_id'),
                'height': height,
                'ext': f.get('ext'),
                'filesize': size,
                'acodec': f.get('acodec'),
                '_score': score,
            }

    result = []

    for height, f in sorted(video_formats.items(), reverse=True):
        result.append({
            'format_id': f['format_id'],
            'format': f'{height}p',
            'file_size': format_size(f['filesize']) if f['filesize'] else '',
            'ext': f['ext'],
            'height': height,
            'acodec': f['acodec'],
        })

    return reddit_title or meta.get('title', 'video'), result


def download_with_format(url, outtmpl, format):
    url = resolve_instagram_share(url)
    direct_url, reddit_title = resolve_reddit(url)

    overrides = {'outtmpl': f"{outtmpl}.%(ext)s", 'format': format}
    if not format.startswith('bestaudio'):
        overrides['merge_output_format'] = 'mp4'

    with _opts(**overrides) as l_ydl_opts:
        info_dict, downloaded_file = _extract_info(direct_url or url, l_ydl_opts, download=True)

    if format.startswith('bestaudio'):
        downloaded_file = f"{downloaded_file.rsplit('.', 1)[0]}.m4a"

    return _media_metadata(info_dict, url, downloaded_file, reddit_title)



def probe_url(url: str) -> dict:
    url = resolve_instagram_share(url)
    direct_url, _ = resolve_reddit(url)
    with _opts(format=None, merge_output_format=None) as opts:
        opts['skip_download'] = True
        info, _ = _extract_info(direct_url or url, opts, download=False)
    if info.get('_type') == 'playlist' and info.get('entries'):
        info = info['entries'][0]
    return {'title': info.get('title'), 'extractor': info.get('extractor_key'),
            'formats': len(info.get('formats') or [])}
