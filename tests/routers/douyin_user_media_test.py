import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.async_api import async_playwright
from tests.routers.douyin_routes_test import post

from rssapi.utils.douyin.video import AsyncDouyinVideoPlaywright
from rssapi.utils.rss.douyin import DouyinPlaywright, to_feeds, user_feed_timeout


@dataclass
class LocalDouyinProfile:
    base_url: str = ""
    posts: list[dict] = field(default_factory=list)
    details: dict[str, dict] = field(default_factory=dict)
    opened_details: list[str] = field(default_factory=list)


@pytest.fixture
def profile() -> Iterator[LocalDouyinProfile]:
    site = LocalDouyinProfile()
    profile_path = "/aweme/v1/web/aweme/post/"
    detail_path = AsyncDouyinVideoPlaywright.WATCH_URL_PATH

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            if url.path == "/user/creator":
                self.send_html(f"<script>fetch({json.dumps(profile_path)})</script>")
            elif url.path == profile_path:
                self.send_json({"aweme_list": site.posts})
            elif url.path.startswith("/video/"):
                aweme_id = url.path.rsplit("/", 1)[1]
                site.opened_details.append(aweme_id)
                if aweme_id in site.details:
                    self.send_html(f'<script>fetch("{detail_path}?aweme_id={aweme_id}")</script>')
                else:
                    self.send_html("<title>No detail API response</title>")
            elif url.path == detail_path:
                (aweme_id,) = parse_qs(url.query)["aweme_id"]
                self.send_json(site.details[aweme_id])
            else:
                self.send_error(404)

        def send_html(self, body: str) -> None:
            self.send_body(body, "text/html")

        def send_json(self, body: dict) -> None:
            self.send_body(json.dumps(body), "application/json")

        def send_body(self, body: str, content_type: str) -> None:
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        site.base_url = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield site
        finally:
            server.shutdown()
            thread.join()


def _image(uri: str, *, live: bool = True, clip: str | None = None) -> dict:
    image = {"uri": uri, "url_list": [f"https://cdn.example/{uri}.jpg"], "live_photo_type": int(live)}
    if clip:
        image["video"] = {"play_addr": {"url_list": [f"https://cdn.example/{clip}.mp4"]}}
    return image


def _gallery_post(aweme_id: int, *images: dict) -> dict:
    entry = post(aweme_id)
    entry.update(images=list(images), video=None)
    return entry


async def _require_chromium() -> None:
    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")


@pytest.mark.asyncio
async def test_profile_recovers_only_missing_motion_and_matches_original_images(profile: LocalDouyinProfile) -> None:
    await _require_chromium()
    profile.posts = [
        _gallery_post(1, _image("static", live=False)),
        _gallery_post(2, _image("complete", clip="existing")),
        _gallery_post(3, _image("first"), _image("second")),
        _gallery_post(4, _image("wrong-post")),
        _gallery_post(5, _image("over-limit")),
    ]
    profile.details = {
        "3": {
            "aweme_detail": _gallery_post(3, _image("second", clip="second-motion"), _image("another", clip="wrong"))
        },
        "4": {"aweme_detail": _gallery_post(8, _image("wrong-post", clip="wrong"))},
    }
    async with user_feed_timeout(20):
        result = await DouyinPlaywright(f"{profile.base_url}/user/creator").run()
    items = to_feeds("creator", result)

    assert profile.opened_details == ["3", "4"]
    assert [item.id for item in items] == [f"douyin.user.creator.{index}" for index in range(1, 6)]
    assert items[0].attachments is None
    assert items[1].attachments and items[1].attachments[0].url == "https://cdn.example/existing.mp4"
    assert items[2].attachments and items[2].attachments[0].url == "https://cdn.example/second-motion.mp4"
    html = items[2].content_html or ""
    assert html.index("first.jpg") < html.index("second.jpg") < html.index("second-motion.mp4")
    assert "another.jpg" not in html and "wrong.mp4" not in html
    assert items[3].attachments is None and items[4].attachments is None


@pytest.mark.asyncio
async def test_detail_without_response_keeps_still_and_respects_feed_timeout(profile: LocalDouyinProfile) -> None:
    await _require_chromium()
    profile.posts = [_gallery_post(1, _image("still"))]

    async with user_feed_timeout(10):
        result = await DouyinPlaywright(f"{profile.base_url}/user/creator").run()
    (item,) = to_feeds("creator", result)

    assert profile.opened_details == ["1"]
    assert item.content_html == '<img src="https://cdn.example/still.jpg">'
    assert item.attachments is None
