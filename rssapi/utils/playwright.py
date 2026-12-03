import asyncio
import contextlib
import json
import logging
import sys
import time
from abc import ABC

from playwright import async_api
from playwright._impl._errors import TargetClosedError

from rssapi.utils.playwright_capacity import (
    PlaywrightCapacityError,
    PlaywrightLease,
    acquire_playwright_slot_async,
)
from rssapi.utils.playwright_proxy import playwright_launch_options

logger = logging.getLogger(__file__)


def _browser_platform(runtime_platform: str | None = None) -> str:
    platform = runtime_platform or sys.platform
    if platform == "darwin":
        return "Macintosh; Intel Mac OS X 10_15_7"
    if platform == "win32":
        return "Windows NT 10.0; Win64; x64"
    return "X11; Linux x86_64"


def _browser_user_agent(browser_version: str, runtime_platform: str | None = None) -> str:
    major_version = browser_version.split(".", 1)[0]
    platform = _browser_platform(runtime_platform)
    return (
        f"Mozilla/5.0 ({platform}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major_version}.0.0.0 Safari/537.36"
    )


class AsyncPlaywright(ABC):
    WATCH_URL_PATH = ""
    HEADLESS = True
    MAX_RETRIES = 3
    RETRY_DELAY = 2

    def __init__(
        self,
        url: str,
        user_agent: str | None = None,
    ):
        self.url = url
        self._cookies: list[dict[str, str]] = []
        self.user_agent = user_agent
        self._start_ts = time.time()
        self.fut: asyncio.Future[str | dict] = asyncio.Future()

    def add_cookies(self, cookies: list[dict[str, str]]) -> None:
        self._cookies.extend(cookies)

    def cookies_by_str(self, cookie: str, url: str) -> list[dict[str, str]]:
        _cookies = [x.strip().split("=") for x in cookie.split(";") if x != ""]
        _cookies_dict = dict([x for x in _cookies if len(x) == 2])
        cookies = [{"name": k, "value": v, "url": url} for k, v in _cookies_dict.items()]
        return cookies

    async def run(self):
        logger.debug(f"{self.__class__.__name__} run {self.url}")
        url = self.url
        cookies = self._cookies
        last_exc: Exception | None = None

        for attempt in range(1, self.MAX_RETRIES + 1):
            if attempt > 1:
                self.fut = asyncio.Future()
                delay = self.RETRY_DELAY * attempt
                logger.info(f"{self.__class__.__name__} retry {attempt}/{self.MAX_RETRIES} after {delay}s: {self.url}")
                await asyncio.sleep(delay)

            async with async_api.async_playwright() as playwright:
                logger.debug(f"{self.__class__.__name__} enter playwright context: {self.url}")
                browser: async_api.Browser | None = None
                context: async_api.BrowserContext | None = None
                lease: PlaywrightLease | None = None
                try:
                    lease = await acquire_playwright_slot_async(self.__class__.__name__)
                    chromium = playwright.chromium
                    browser = await chromium.launch(**playwright_launch_options(headless=self.__class__.HEADLESS))
                    logger.debug(f"{self.__class__.__name__} new browser: {self.url}")
                    user_agent = self.user_agent or _browser_user_agent(browser.version)
                    context = await browser.new_context(user_agent=user_agent)
                    logger.debug(f"{self.__class__.__name__} new context: {self.url}")
                    if cookies:
                        await context.add_cookies(cookies)

                    page = await context.new_page()
                    logger.debug(f"{self.__class__.__name__} new page: {self.url}")
                    page.on("response", self.on_response)
                    logger.debug(f"{self.__class__.__name__} goto page: {self.url}")
                    await page.goto(url)
                    logger.debug(f"{self.__class__.__name__} wait for: {self.url}")
                    result = await self.fut
                    logger.debug(f"{self.__class__.__name__} fetch result done, {self.url}")
                    return await self.prepare_result(page, result)
                except PlaywrightCapacityError:
                    raise
                except Exception as e:
                    last_exc = e
                    if self._is_retryable(e) and attempt < self.MAX_RETRIES:
                        logger.warning(f"{self.__class__.__name__} [run] 可重试错误 (attempt {attempt}): {e}")
                        continue
                    logger.warning(f"{self.__class__.__name__} [run] 运行错误, 请检查用户 id: {self.url}")
                    raise
                finally:
                    try:
                        if context is not None:
                            with contextlib.suppress(Exception):
                                await context.close()
                    finally:
                        try:
                            if browser is not None:
                                with contextlib.suppress(Exception):
                                    await browser.close()
                        finally:
                            if lease is not None:
                                lease.release()
                    logger.debug(f"{self.__class__.__name__} close browser: {self.url}")

        if last_exc is None:
            raise RuntimeError(f"{self.__class__.__name__} exhausted retries without an error")
        raise last_exc

    async def prepare_result(self, page: async_api.Page, result: str | dict) -> str | dict:
        return result

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        retryable_patterns = (
            "ERR_CONNECTION_RESET",
            "ERR_CONNECTION_REFUSED",
            "ERR_CONNECTION_TIMED_OUT",
            "ERR_NETWORK_CHANGED",
            "ERR_INTERNET_DISCONNECTED",
            "ERR_NAME_NOT_RESOLVED",
        )
        msg = str(exc)
        return any(p in msg for p in retryable_patterns)

    async def on_response(self, response: async_api.Response):
        try:
            assert self.__class__.WATCH_URL_PATH, "未指定需要监控的请求路径"
            if self.__class__.WATCH_URL_PATH in response.url:
                try:
                    logger.debug(f"{self.__class__.__name__} [on_response] {self.url} {response.request.method}")
                    is_json = "application/json" in response.headers.get("content-type", "")
                    text = await response.text()
                    body = text
                    try:
                        if is_json:
                            body = json.loads(text)
                    except json.decoder.JSONDecodeError as e:
                        logger.warning(
                            f"[playwright][on_response] decode json error: method={response.request.method},url={response.request.url},status={response.status}, headers={response.headers}\t{e}"
                        )
                        logger.warning(f"{text}")
                        raise e
                    if self.fut and not self.fut.done():
                        self.fut.set_result(body)
                except Exception as e:
                    if self.fut and not self.fut.done():
                        self.fut.set_exception(e)
        except TargetClosedError as e:
            logger.warning(f"{self.__class__.__name__} on_response: TargetClosedError {e}")
