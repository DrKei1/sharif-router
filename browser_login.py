import re
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError, async_playwright


GEMINI_URL = "https://gemini.google.com/app"
EMAIL_PATTERN = re.compile(r"[\w.!#$%&'*+/=?^`{|}~-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+")
ACCOUNT_CONTROL = 'a[href^="https://accounts.google.com/SignOutOptions"], [data-ogsr-up]'


class BrowserUnavailable(Exception):
    pass


@dataclass(frozen=True)
class BrowserState:
    open: bool
    on_gemini: bool = False
    cookies: tuple = ()
    blocked: bool = False


def is_gemini(url):
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.hostname == "gemini.google.com"


class EdgeSession:
    def __init__(self, context):
        self.context = context
        self.page = None

    async def open(self, url):
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        await self.page.goto(url, wait_until="domcontentloaded", timeout=30_000)

    async def snapshot(self):
        pages = [page for page in self.context.pages if not page.is_closed()]
        if not pages:
            return BrowserState(False)
        for page in pages:
            url = urlsplit(page.url)
            if url.scheme == "https" and url.hostname == "accounts.google.com":
                message = page.get_by_text("This browser or app may not be secure").first
                if await message.is_visible():
                    return BrowserState(True, blocked=True)

        gemini = any(is_gemini(page.url) for page in pages)
        cookies = await self.context.cookies([GEMINI_URL]) if gemini else ()
        return BrowserState(True, gemini, tuple(cookies))

    async def title(self):
        return await self.page.title()

    async def account_email(self):
        page = next((page for page in self.context.pages if not page.is_closed() and is_gemini(page.url)), None)
        if page is None:
            return ""
        controls = page.locator(f':is({ACCOUNT_CONTROL}):is([aria-label*="@"], [title*="@"])')
        try:
            await controls.first.wait_for(state="attached", timeout=2500)
            labels = await controls.evaluate_all('''nodes => location.origin === "https://gemini.google.com"
                ? nodes.flatMap(node => [node.getAttribute("aria-label"), node.title]) : []''')
        except PlaywrightError:
            return ""
        emails = {match.group() for label in labels if label for match in EMAIL_PATTERN.finditer(label)}
        return emails.pop() if len(emails) == 1 else ""


@asynccontextmanager
async def login_browser(profile, *, headless=False):
    try:
        async with async_playwright() as playwright:
            try:
                context = await playwright.chromium.launch_persistent_context(
                    profile / "edge",
                    channel="msedge",
                    chromium_sandbox=True,
                    headless=headless,
                    ignore_default_args=["--enable-automation"],
                    args=["--disable-blink-features=AutomationControlled"],
                    timeout=15_000,
                )
                await context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                )
            except PlaywrightError as error:
                raise BrowserUnavailable(
                    "Microsoft Edge باز نشد. نصب یا به‌روز بودن Edge را بررسی کن و دوباره تلاش کن."
                ) from error

            try:
                yield EdgeSession(context)
            finally:
                with suppress(PlaywrightError):
                    await context.close()
    except (PlaywrightError, OSError) as error:
        raise BrowserUnavailable(
            "پنجرهٔ Edge بسته شد یا صفحهٔ گوگل باز نشد. دوباره تلاش کن."
        ) from error

