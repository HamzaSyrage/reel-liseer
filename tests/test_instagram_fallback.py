from types import SimpleNamespace

import pytest
from yt_dlp.extractor.instagram import InstagramIE
from yt_dlp.utils import DownloadError

from reel_liseer.main import is_accepted_social_link
from reel_liseer.services import downloader


@pytest.mark.parametrize("url", [
    "https://www.instagram.com/p/DgpiUjTAtfo/",
    "https://www.instagram.com/reel/DhK0p9ioGAM/",
    "https://www.instagram.com/share/H9-JfdyK5",
])
def test_instagram_links_accepted(url):
    assert is_accepted_social_link(url)


def test_non_instagram_share_link_rejected():
    assert not is_accepted_social_link("https://www.instagram.com/explore/")


def _fake_ydl(monkeypatch, calls, failure):
    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            calls.append((url, download, InstagramIE._lsd_token))
            if len(calls) == 1 and failure is not None:
                raise failure
            return {"id": "DgpiUjTAtfo", "formats": []}

        def prepare_filename(self, info):
            return "out.mp4"

    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", FakeYDL)


@pytest.mark.parametrize("url", [
    "https://www.instagram.com/p/DgpiUjTAtfo/",
    "https://www.instagram.com/share/H9-JfdyK5",
])
def test_extract_info_retries_instagram_429_without_session_setup(monkeypatch, url):
    monkeypatch.setattr(InstagramIE, "_lsd_token", None)
    calls = []
    error = DownloadError(
        "ERROR: [Instagram] DgpiUjTAtfo: Unable to download webpage: "
        "HTTP Error 429: Too Many Requests (caused by <HTTPError 429: Too Many Requests>)"
    )
    _fake_ydl(monkeypatch, calls, error)

    info, filename = downloader._extract_info(url, {}, download=False)

    assert info["id"] == "DgpiUjTAtfo"
    assert filename is None
    assert len(calls) == 2
    assert calls[0][2] is None
    assert calls[1][2] == downloader._INSTAGRAM_FALLBACK_LSD


def test_extract_info_does_not_retry_rate_limit_for_other_hosts(monkeypatch):
    monkeypatch.setattr(InstagramIE, "_lsd_token", None)
    calls = []
    error = DownloadError("ERROR: HTTP Error 429: Too Many Requests")
    _fake_ydl(monkeypatch, calls, error)

    with pytest.raises(DownloadError):
        downloader._extract_info("https://example.com/video/1", {}, download=False)

    assert len(calls) == 1


def test_extract_info_does_not_retry_unrelated_instagram_error(monkeypatch):
    monkeypatch.setattr(InstagramIE, "_lsd_token", None)
    calls = []
    error = DownloadError("ERROR: [Instagram] DgpiUjTAtfo: Private video")
    _fake_ydl(monkeypatch, calls, error)

    with pytest.raises(DownloadError):
        downloader._extract_info("https://www.instagram.com/p/DgpiUjTAtfo/", {}, download=False)

    assert len(calls) == 1


SHARE_URL = "https://www.instagram.com/share/F2UByKpYG"
REEL_URL = "https://www.instagram.com/reel/Dgf2cCqxnSI/?utm_source=ig_web_copy_link"


def _fake_redirect(monkeypatch, status, location):
    requested = []

    def get(url, **kwargs):
        requested.append((url, kwargs))
        return SimpleNamespace(status_code=status, headers={"Location": location} if location else {})

    monkeypatch.setattr(downloader.browser_requests, "get", get)
    return requested


@pytest.mark.parametrize("entry_point", [
    downloader.download,
    downloader.get_video_formats,
    downloader.probe_url,
    lambda url: downloader.download_with_format(url, "out", "best"),
])
def test_share_link_reaches_ytdlp_as_the_real_post(monkeypatch, entry_point):
    requested = _fake_redirect(monkeypatch, 302, REEL_URL)
    seen = []

    def extract(url, opts, *, download):
        seen.append(url)
        raise DownloadError("stop here")

    monkeypatch.setattr(downloader, "_extract_info", extract)

    with pytest.raises(DownloadError, match="stop here"):
        entry_point(SHARE_URL)

    assert seen == [REEL_URL]
    assert requested[0][1]["impersonate"] == "chrome"
    assert requested[0][1]["allow_redirects"] is False


@pytest.mark.parametrize(("status", "location"), [
    (302, "https://www.instagram.com/accounts/login/?next=%2Fshare%2FF2UByKpYG"),
    (302, "https://example.com/reel/Dgf2cCqxnSI/"),
    (429, None),
])
def test_unresolved_share_link_raises_clear_error(monkeypatch, status, location):
    _fake_redirect(monkeypatch, status, location)

    with pytest.raises(RuntimeError, match=f"HTTP {status}"):
        downloader.resolve_instagram_share(SHARE_URL)


def test_regular_links_are_not_requested(monkeypatch):
    requested = _fake_redirect(monkeypatch, 302, REEL_URL)

    assert downloader.resolve_instagram_share(REEL_URL) == REEL_URL
    assert requested == []
