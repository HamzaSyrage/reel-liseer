"""JS-runtime selection (deno OOM / returncode -9) and Reddit cookie handling.

The downloader module holds module references to `config`/`cookies`, so these
tests monkeypatch attributes at call time instead of reloading modules.
"""
import sys
import time
import types
import urllib.error
from pathlib import Path

import pytest

from reel_liseer import config
from reel_liseer.services import cookies, downloader

FUTURE = int(time.time()) + 86400 * 30
REPO_ROOT = Path(__file__).resolve().parent.parent


def line(domain, name, value="v", expires=FUTURE, path="/", sub="TRUE", secure="TRUE", http_only=False):
    prefix = "#HttpOnly_" if http_only else ""
    return "\t".join([prefix + domain, sub, path, secure, str(expires), name, value])


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "COOKIES_DIR", str(tmp_path / "ck"))
    monkeypatch.setattr(
        config,
        "COOKIE_DOMAINS",
        ("youtube.com", "google.com", "tiktok.com", "reddit.com"),
    )
    return tmp_path / "ck"


def _fake_run(monkeypatch, stdout=None, exc=None):
    def run(*args, **kwargs):
        if exc is not None:
            raise exc
        return types.SimpleNamespace(stdout=stdout)

    monkeypatch.setattr(downloader.subprocess, "run", run)


@pytest.mark.parametrize("stdout,expected", [
    ("QuickJS version 2026-06-04\n", True),    # Bellard, dashed date
    ("QuickJS version 2025-04-26\n", True),    # Bellard minimum
    ("QuickJS version 2025-04-25\n", False),
    ("QuickJS version 2024-01-01\n", False),   # too slow on player JS
    ("QuickJS-ng version 0.14.0\n", True),
    ("QuickJS-ng version 0.12.0\n", True),     # NG minimum
    ("QuickJS-ng version 0.10.0\n", False),
    ("", False),
    ("some unrelated help text\n", False),
])
def test_quickjs_recent(monkeypatch, stdout, expected):
    _fake_run(monkeypatch, stdout=stdout)
    assert downloader._quickjs_recent("/fake/qjs") is expected


def test_quickjs_recent_run_failures(monkeypatch):
    _fake_run(monkeypatch, exc=OSError("no exec"))
    assert downloader._quickjs_recent("/fake/qjs") is False
    import subprocess

    _fake_run(monkeypatch, exc=subprocess.TimeoutExpired(["qjs"], 5))
    assert downloader._quickjs_recent("/fake/qjs") is False


def _patch_which(monkeypatch, present):
    monkeypatch.setattr(
        downloader.shutil,
        "which",
        lambda name: f"/fake/bin/{name}" if name in present else None,
    )
    # Force the pip `deno` import to fail so detection uses PATH only.
    monkeypatch.setitem(sys.modules, "deno", None)


def test_available_runtimes(monkeypatch):
    _patch_which(monkeypatch, {"qjs", "node", "deno", "bun"})
    monkeypatch.setattr(downloader, "_quickjs_recent", lambda path: True)
    assert set(downloader._available_runtimes()) == {"quickjs", "node", "deno", "bun"}


def test_available_runtimes_old_quickjs_rejected(monkeypatch):
    _patch_which(monkeypatch, {"qjs", "node"})
    monkeypatch.setattr(downloader, "_quickjs_recent", lambda path: False)
    assert set(downloader._available_runtimes()) == {"node"}


def test_js_runtimes_auto_picks_lightest(monkeypatch):
    available = {
        "quickjs": {"path": "/fake/qjs"}, "node": {}, "deno": {"path": "/fake/deno"}, "bun": {},
    }
    monkeypatch.setattr(downloader, "_available_runtimes", lambda: dict(available))
    monkeypatch.setattr(config, "JS_RUNTIME", "auto")
    assert downloader.js_runtimes() == {"quickjs": {"path": "/fake/qjs"}}

    for name in ("node", "deno", "bun"):
        monkeypatch.setattr(downloader, "_available_runtimes", lambda n=name: {n: available[n]})
        assert downloader.js_runtimes() == {name: available[name]}

    monkeypatch.setattr(downloader, "_available_runtimes", lambda: {})
    assert downloader.js_runtimes() == {}


def test_js_runtimes_forced(monkeypatch):
    monkeypatch.setattr(downloader, "_available_runtimes", lambda: {"deno": {"path": "/fake/deno"}, "node": {}})
    monkeypatch.setattr(config, "JS_RUNTIME", "deno")
    assert downloader.js_runtimes() == {"deno": {"path": "/fake/deno"}}
    monkeypatch.setattr(config, "JS_RUNTIME", "quickjs")  # forced but missing
    assert downloader.js_runtimes() == {}


def _opts(monkeypatch, cfg_dir, runtimes, jitless):
    monkeypatch.setattr(downloader, "JS_RUNTIMES", runtimes)
    monkeypatch.setattr(config, "JS_JITLESS", jitless)
    with downloader._opts() as opts:
        return dict(opts)


def test_opts_jitless_auto_on_for_deno(monkeypatch, cfg):
    opts = _opts(monkeypatch, cfg, {"deno": {"path": "/fake/deno"}}, None)
    assert opts["js_runtimes"] == {"deno": {"path": "/fake/deno"}}
    assert opts["extractor_args"] == {"youtube-ejs": {"jitless": ["true"]}}


def test_opts_jitless_explicit_off_for_deno(monkeypatch, cfg):
    opts = _opts(monkeypatch, cfg, {"deno": {}}, False)
    assert "extractor_args" not in opts


def test_opts_jitless_explicit_on_for_deno(monkeypatch, cfg):
    opts = _opts(monkeypatch, cfg, {"deno": {}}, True)
    assert opts["extractor_args"] == {"youtube-ejs": {"jitless": ["true"]}}


def test_opts_no_jitless_for_node_even_when_forced(monkeypatch, cfg):
    # node rejects --v8-flags=--jitless (see downloader._want_jitless).
    opts = _opts(monkeypatch, cfg, {"node": {}}, True)
    assert opts["js_runtimes"] == {"node": {}}
    assert "extractor_args" not in opts


def test_opts_no_jitless_for_quickjs(monkeypatch, cfg):
    opts = _opts(monkeypatch, cfg, {"quickjs": {"path": "/fake/qjs"}}, None)
    assert "extractor_args" not in opts


def test_opts_no_runtime_no_key(monkeypatch, cfg):
    opts = _opts(monkeypatch, cfg, {}, None)
    assert "js_runtimes" not in opts
    assert "extractor_args" not in opts


@pytest.mark.parametrize("url,path", [
    ("https://www.reddit.com/r/mpv/comments/1xwgpkt/a_youtubelike_experience_in_mpv/", "r/mpv/comments/1xwgpkt"),
    ("https://www.reddit.com/r/mpv/comments/1xwgpkt", "r/mpv/comments/1xwgpkt"),
    ("https://www.reddit.com/comments/1xwgpkt", "comments/1xwgpkt"),
    ("https://www.reddit.com/comments/1xwgpkt/", "comments/1xwgpkt"),
    ("https://old.reddit.com/r/mpv/comments/1xwgpkt/title/?utm_source=share", "r/mpv/comments/1xwgpkt"),
    ("https://np.reddit.com/r/mpv/comments/1xwgpkt/", "r/mpv/comments/1xwgpkt"),
    ("http://reddit.com/r/mpv/comments/1xwgpkt/", "r/mpv/comments/1xwgpkt"),
])
def test_reddit_post_re(url, path):
    match = downloader.REDDIT_POST_RE.match(url)
    assert match and match.group("path") == path


@pytest.mark.parametrize("url", [
    "https://www.reddit.com/r/mpv/",
    "https://www.reddit.com/user/someone/comments/1xwgpkt",
    "https://www.youtube.com/watch?v=abc",
    "https://example.com/r/mpv/comments/1xwgpkt",
])
def test_reddit_post_re_rejects(url):
    assert not downloader.REDDIT_POST_RE.match(url)


@pytest.mark.parametrize("url", [
    "https://redd.it/1xwgpkt",
    "https://redd.it/1xwgpkt/",
    "http://www.redd.it/1xwgpkt?ref=share",
])
def test_reddit_short_re(url):
    assert downloader.REDDIT_SHORT_RE.match(url)
    assert not downloader.REDDIT_POST_RE.match(url)


def _header_pairs(header):
    return dict(pair.split("=", 1) for pair in header.split("; "))


def test_reddit_cookie_header_from_uploaded_cookies(cfg):
    text = "\n".join([
        "# Netscape HTTP Cookie File",
        line(".reddit.com", "reddit_session", "TOK", http_only=True),
        line(".www.reddit.com", "loid", "LOID"),
        line(".youtube.com", "SID", "YTSECRET"),
    ]) + "\n"
    cookies.save_upload(text.encode(), "universal")
    header = downloader._reddit_cookie_header()
    assert header is not None
    pairs = _header_pairs(header)
    assert pairs["reddit_session"] == "TOK"
    assert pairs["loid"] == "LOID"
    assert "SID" not in pairs


def test_reddit_cookie_header_filters_domains(cfg):
    d = Path(cfg)
    d.mkdir(parents=True, exist_ok=True)
    (d / "_merged.cookies").write_text(
        cookies.HEADER
        + "\n".join([
            line(".reddit.com", "reddit_session", "TOK"),
            line("www.reddit.com", "loid", "LOID"),
            line("reddit.com", "over18", "1"),
            line(".youtube.com", "SID", "YTSECRET"),
            line("notreddit.com", "sess", "EVIL1"),
            line("reddit.com.evil.com", "sess", "EVIL2"),
            "too\tfew\tfields",
        ]) + "\n"
    )
    pairs = _header_pairs(downloader._reddit_cookie_header())
    assert pairs == {"reddit_session": "TOK", "loid": "LOID", "over18": "1"}


def test_reddit_cookie_header_none_without_cookies(cfg):
    assert downloader._reddit_cookie_header() is None


PAGE = (
    '<div id="embed-title"><h1>A YouTube-like experience &amp; mpv</h1></div>'
    '<a href="https://v.redd.it/ymnww2b9yn1i1/HLSPlaylist.m3u8">video</a>'
)


def _patch_fetch(monkeypatch, page=PAGE, final_url=None, fetch_exc=None, final_exc=None):
    calls = {"fetch": [], "final": []}

    def fake_fetch(url, timeout=15, cookie_header=None):
        calls["fetch"].append((url, cookie_header))
        if fetch_exc is not None:
            raise fetch_exc
        return page

    def fake_final(url, timeout=15, cookie_header=None):
        calls["final"].append((url, cookie_header))
        if final_exc is not None:
            raise final_exc
        return final_url

    monkeypatch.setattr(downloader, "_fetch_text", fake_fetch)
    monkeypatch.setattr(downloader, "_fetch_final_url", fake_final)
    monkeypatch.setattr(downloader, "_reddit_cookie_header", lambda: "reddit_session=TOK")
    return calls


def test_resolve_reddit_subreddit_url(monkeypatch):
    calls = _patch_fetch(monkeypatch)
    direct, title = downloader.resolve_reddit(
        "https://www.reddit.com/r/mpv/comments/1xwgpkt/a_youtubelike_experience_in_mpv/"
    )
    assert direct == "https://v.redd.it/ymnww2b9yn1i1/HLSPlaylist.m3u8"
    assert title == "A YouTube-like experience & mpv"
    assert calls["fetch"][0] == (
        "https://embed.reddit.com/r/mpv/comments/1xwgpkt/",
        "reddit_session=TOK",
    )


def test_resolve_reddit_bare_comments_url(monkeypatch):
    calls = _patch_fetch(monkeypatch)
    direct, _ = downloader.resolve_reddit("https://www.reddit.com/comments/1xwgpkt")
    assert direct == "https://v.redd.it/ymnww2b9yn1i1/HLSPlaylist.m3u8"
    assert calls["fetch"][0][0] == "https://embed.reddit.com/comments/1xwgpkt/"


def test_resolve_reddit_shortlink(monkeypatch):
    calls = _patch_fetch(
        monkeypatch,
        final_url="https://www.reddit.com/r/mpv/comments/1xwgpkt/title/",
    )
    direct, title = downloader.resolve_reddit("https://redd.it/1xwgpkt")
    assert direct == "https://v.redd.it/ymnww2b9yn1i1/HLSPlaylist.m3u8"
    assert title == "A YouTube-like experience & mpv"
    assert calls["final"] == [("https://redd.it/1xwgpkt", "reddit_session=TOK")]
    assert calls["fetch"][0][0] == "https://embed.reddit.com/r/mpv/comments/1xwgpkt/"


def test_resolve_reddit_shortlink_failure(monkeypatch):
    calls = _patch_fetch(monkeypatch, final_exc=urllib.error.URLError("boom"))
    assert downloader.resolve_reddit("https://redd.it/1xwgpkt") == (None, None)
    assert calls["fetch"] == []


def test_resolve_reddit_non_reddit_url(monkeypatch):
    def boom(*args, **kwargs):  # pragma: no cover - must never be called
        raise AssertionError("should not fetch/look up cookies for non-reddit URLs")

    monkeypatch.setattr(downloader, "_fetch_text", boom)
    monkeypatch.setattr(downloader, "_reddit_cookie_header", lambda: boom())
    assert downloader.resolve_reddit("https://www.youtube.com/watch?v=abc") == (None, None)
    assert downloader.resolve_reddit("") == (None, None)


def test_resolve_reddit_all_pages_fail(monkeypatch):
    calls = _patch_fetch(monkeypatch, fetch_exc=urllib.error.URLError("boom"))
    assert downloader.resolve_reddit("https://www.reddit.com/comments/1xwgpkt") == (None, None)
    assert len(calls["fetch"]) == 3


def test_resolve_reddit_title_without_video(monkeypatch):
    _patch_fetch(monkeypatch, page='<div id="embed-title"><h1>Just a title</h1></div>')
    assert downloader.resolve_reddit("https://www.reddit.com/comments/1xwgpkt") == (None, "Just a title")


def test_env_example_allows_reddit_cookies():
    for env_line in (REPO_ROOT / ".env.example").read_text().splitlines():
        if env_line.startswith("COOKIE_DOMAINS="):
            domains = env_line.split("=", 1)[1].split(",")
            assert "reddit.com" in domains
            return
    raise AssertionError("COOKIE_DOMAINS missing from .env.example")


def test_pyproject_bundles_deno_via_yt_dlp():
    text = (REPO_ROOT / "pyproject.toml").read_text()
    assert "yt-dlp[curl-cffi,default,deno]>=" in text
    assert '"deno>=' not in text  # standalone deno dep replaced by the extra
