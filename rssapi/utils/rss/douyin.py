import asyncio
import logging
import random
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from html import escape
from mimetypes import guess_type
from typing import Any
from urllib.parse import urljoin, urlsplit

import pytz
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, Response
from pydantic import ValidationError

from rssapi.applications.douyin.utils import playwright_cookies
from rssapi.applications.rss.schemas.adapter import HttpUrlTypeAdapter
from rssapi.applications.rss.schemas.rss.jsonfeed import JSONFeedItem
from rssapi.core.settings import AppSettings
from rssapi.utils.basic import ShelveStorage, URLToolkit
from rssapi.utils.douyin.video import AsyncDouyinVideoPlaywright
from rssapi.utils.playwright import AsyncPlaywright

logger = logging.getLogger(__file__)

Headless = AppSettings().rss_douyin_user_headless
LIVE_PHOTO_DETAIL_LIMIT = 2
LIVE_PHOTO_DETAIL_TIMEOUT = 6.0
_user_feed_deadline: ContextVar[float | None] = ContextVar("douyin_user_feed_deadline", default=None)


class TimeoutException(Exception):
    pass


@asynccontextmanager
async def user_feed_timeout(seconds: float) -> AsyncIterator[None]:
    async with asyncio.timeout(seconds) as time_limit:
        token = _user_feed_deadline.set(time_limit.when())
        try:
            yield
        finally:
            _user_feed_deadline.reset(token)


@dataclass(frozen=True)
class DouyinPlaywrightTask:
    username: str
    cookie: str


class AccessHistory:
    storage = ShelveStorage(AppSettings().rss_douyin_user_history_storage)
    lock = asyncio.Lock()

    @staticmethod
    async def get_history(shuffle: bool = True) -> list[DouyinPlaywrightTask]:
        async with AccessHistory.lock:
            with AccessHistory.storage:
                items = await asyncio.to_thread(AccessHistory.storage.iterall)

            result = [DouyinPlaywrightTask(*item) for item in items]
            if shuffle:
                random.shuffle(result)
            return result

    @staticmethod
    async def append(username: str, cookie: str):
        async with AccessHistory.lock:
            with AccessHistory.storage:
                await asyncio.to_thread(AccessHistory.storage.__setitem__, username, cookie)


class DouyinPlaywright(AsyncPlaywright):
    WATCH_URL_PATH = "/web/aweme/post"

    def cookies_by_str(self, cookie: str, url: str) -> list[dict[str, str]]:
        return playwright_cookies(cookie, url)

    async def prepare_result(self, page: Page, result: str | dict) -> str | dict:
        if not isinstance(result, dict) or not isinstance(posts := result.get("aweme_list"), list):
            return result
        candidates: dict[str, list[_GalleryImage]] = {}
        for post in posts:
            if not isinstance(post, dict) or not re.fullmatch(r"[0-9]{1,32}", aweme_id := str(post.get("aweme_id"))):
                continue
            gallery = _gallery_media(post)
            if any(image.needs_motion for image in gallery):
                candidates.setdefault(aweme_id, gallery)
                if len(candidates) >= LIVE_PHOTO_DETAIL_LIMIT:
                    break
        if not candidates:
            return result

        budget = LIVE_PHOTO_DETAIL_TIMEOUT
        if (deadline := _user_feed_deadline.get()) is not None:
            # Leave time for Playwright cleanup and the original feed response.
            budget = min(budget, deadline - asyncio.get_running_loop().time() - 1.0)
        if budget <= 0:
            return result
        try:
            async with asyncio.timeout(budget):
                for aweme_id, gallery in candidates.items():
                    if detail := await self._fetch_detail(page, aweme_id):
                        _merge_live_motion(gallery, _gallery_media(detail))
        except (PlaywrightError, TimeoutError):
            logger.debug("Douyin live photo detail unavailable; retaining profile media")
        return result

    async def _fetch_detail(self, page: Page, aweme_id: str) -> dict | None:
        origin = urlsplit(self.url)
        detail_path = AsyncDouyinVideoPlaywright.WATCH_URL_PATH.rstrip("/")

        def is_detail(response: Response) -> bool:
            url = urlsplit(response.url)
            return (url.scheme, url.netloc) == (origin.scheme, origin.netloc) and url.path.rstrip("/") == detail_path

        async with page.expect_response(is_detail) as event:
            await page.goto(urljoin(self.url, f"/video/{aweme_id}"), wait_until="domcontentloaded")
        response = await event.value
        if not response.ok:
            return None
        try:
            body = await response.json()
        except ValueError:
            return None
        if not isinstance(body, dict) or body.get("status_code") not in (0, None):
            return None
        detail = body.get("aweme_detail")
        return detail if isinstance(detail, dict) and str(detail.get("aweme_id")) == aweme_id else None


def _media_url(address: object, *, last: bool = False, video: bool = False) -> str | None:
    if not isinstance(address, dict) or not isinstance(candidates := address.get("url_list"), list):
        return None
    for candidate in reversed(candidates) if last else candidates:
        if not isinstance(candidate, str):
            continue
        url = URLToolkit.resolve_url(candidate)
        if not url.lower().startswith(("https://", "http://")):
            continue
        try:
            parsed = HttpUrlTypeAdapter.validate_python(url)
        except ValidationError:
            continue
        if parsed.username is not None or parsed.password is not None:
            continue
        if video and (parsed.path or "").lower().endswith((".mp3", ".m4a", ".aac", ".wav", ".ogg", ".opus", ".flac")):
            continue
        return url
    return None


def _extract_video_url(video: object, *, motion: bool = False, allow_direct: bool = True) -> str | None:
    if not isinstance(video, dict):
        return None
    if motion and (url := _media_url(video.get("play_addr_h264"), last=True, video=True)):
        return url
    if isinstance(bitrates := video.get("bit_rate"), list):
        for bitrate in bitrates:
            if isinstance(bitrate, dict) and (url := _media_url(bitrate.get("play_addr"), last=True, video=True)):
                return url
    if allow_direct:
        for address in ("play_addr_h264", "play_addr"):
            if url := _media_url(video.get(address), last=True, video=True):
                return url
    return None


def _extract_cover(video: object) -> str | None:
    if not isinstance(video, dict):
        return None
    return _media_url(video.get("cover"), last=True) or _media_url(video.get("origin_cover"), last=True)


@dataclass(frozen=True)
class _GalleryImage:
    source: dict
    still: str | None
    motion_url: str | None

    @property
    def uri(self) -> str | None:
        uri = self.source.get("uri")
        return uri if isinstance(uri, str) and uri else None

    @property
    def needs_motion(self) -> bool:
        return not self.motion_url and self.source.get("live_photo_type") in (1, "1")


def _gallery_media(post: dict) -> list[_GalleryImage]:
    image_post = post.get("image_post_info")
    nested = image_post.get("images") if isinstance(image_post, dict) else None
    missing_motion: list[_GalleryImage] = []
    for images in (post.get("images"), nested):
        if not isinstance(images, list):
            continue
        gallery = [
            _GalleryImage(image, _media_url(image), _extract_video_url(image.get("video"), motion=True))
            for image in images
            if isinstance(image, dict)
        ]
        if any(image.still or image.motion_url for image in gallery):
            return gallery
        if not missing_motion and any(image.needs_motion for image in gallery):
            missing_motion = gallery
    return missing_motion


def _merge_live_motion(gallery: list[_GalleryImage], detail: list[_GalleryImage]) -> None:
    clips_by_uri = {image.uri: image for image in detail if image.uri and image.motion_url}
    for image in gallery:
        if not image.needs_motion:
            continue
        clip = clips_by_uri.get(image.uri) if image.uri else None
        if clip is None and len(gallery) == len(detail) == 1 and not (image.uri and detail[0].uri):
            clip = detail[0]
        if clip and clip.motion_url:
            image.source["video"] = clip.source["video"]


def _extract_tags(post: dict) -> list[str]:
    desc = post.get("desc")
    desc_tags = {tag[1:] for tag in re.findall(r"#\w+", desc)} if isinstance(desc, str) else set()
    video_tags = post.get("video_tag")
    if isinstance(video_tags, list):
        desc_tags.update(
            name
            for tag in video_tags
            if isinstance(tag, dict) and isinstance(name := tag.get("tag_name"), str) and name
        )
    return list(desc_tags)


def _build_content_html(
    post: dict,
    *,
    video_autoplay: bool,
) -> tuple[str, list[dict[str, str]]]:
    parts: list[str] = []
    attachments: list[dict[str, str]] = []
    seen_images: set[str] = set()
    seen_videos: set[str] = set()

    def add_image(url: str) -> None:
        if url not in seen_images:
            seen_images.add(url)
            parts.append(f'<img src="{escape(url, quote=True)}">')

    def add_video(url: str, cover: str | None, *, autoplay: bool = False) -> None:
        if url in seen_videos:
            return
        seen_videos.add(url)
        poster = f' poster="{escape(cover, quote=True)}"' if cover else ""
        autoplay_attr = " autoplay" if autoplay else ""
        parts.append(
            f'<video controls playsinline preload="none"{autoplay_attr}{poster} src="{escape(url, quote=True)}"></video>'
        )
        try:
            mime_type, _ = guess_type(urlsplit(url).path)
        except ValueError:
            mime_type = None
        attachments.append(
            {"url": url, "mime_type": mime_type if mime_type and mime_type.startswith("video/") else "video/mp4"}
        )

    video = post.get("video")
    cover = _extract_cover(video)
    gallery = _gallery_media(post)
    has_gallery_media = any(image.still or image.motion_url for image in gallery)
    gallery_soundtrack = has_gallery_media and isinstance(video, dict) and video.get("duration") in (0, "0")
    video_url = _extract_video_url(video, allow_direct=not gallery_soundtrack)
    if video_url:
        add_video(video_url, cover, autoplay=video_autoplay and not has_gallery_media)
    elif cover and all(cover != image.still and not image.needs_motion and not image.motion_url for image in gallery):
        add_image(cover)
    for image in gallery:
        if image.still:
            add_image(image.still)
        if image.motion_url:
            add_video(image.motion_url, image.still or _extract_cover(image.source.get("video")) or cover)
    if not parts and cover:
        add_image(cover)
    return "<br>".join(parts), attachments


def _build_feed_payload(
    post: dict,
    username: str,
    feed_author: dict,
    *,
    video_autoplay: bool,
) -> dict[str, Any]:
    content_html, attachments = _build_content_html(post, video_autoplay=video_autoplay)
    aweme_id = post["aweme_id"]

    payload: dict[str, Any] = {
        "id": f"douyin.user.{username}.{aweme_id}",
        "title": post.get("item_title") or "",
        "content_html": content_html,
        "url": f"https://www.douyin.com/video/{aweme_id}",
        "date_published": int(post["create_time"]),
        "tags": _extract_tags(post),
        "author": feed_author,
    }
    if attachments:
        payload["attachments"] = attachments
    return payload


def _format_published_at(timestamp: int) -> str:
    published_at: datetime = pytz.timezone("Asia/Shanghai").localize(datetime.fromtimestamp(timestamp))
    return published_at.strftime("%Y-%m-%dT%H:%M:%S%z")


def _fill_title_from_tags(item: JSONFeedItem) -> None:
    if not item.title and item.tags:
        item.title = "/".join(item.tags)


def to_feeds(username: str, body: dict | str, *, video_autoplay: bool = True) -> list[JSONFeedItem]:
    if not isinstance(body, dict):
        logger.warning(f"[rss.douyin.user][to_feeds] feeds body must be dict: {body}")
        raise ValueError("douyin user feeds body must be dict")

    if not body["aweme_list"]:
        return []
    author = body["aweme_list"][0]["author"]
    nickname = author["nickname"]
    feed_author = {
        "url": f"https://www.douyin.com/user/{username}",
        "avatar": author["avatar_thumb"]["url_list"][-1],
        "name": nickname,
    }

    feeds: list[dict[str, Any]] = [
        _build_feed_payload(post, username, feed_author, video_autoplay=video_autoplay) for post in body["aweme_list"]
    ]
    feeds.sort(key=lambda x: -x["date_published"])
    for feed in feeds:
        feed["date_published"] = _format_published_at(feed["date_published"])
    leatest_date = feeds[0]["date_published"] if feeds else None

    logger.info(f"[DouyinPlaywright] [to_feeds] user: {nickname} {leatest_date}")
    output = [JSONFeedItem.model_validate(x) for x in feeds]
    for item in output:
        _fill_title_from_tags(item)
    return output
