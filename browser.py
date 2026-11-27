"""
Real-browser page loading for Bulk Grab.

A plain HTTP request cannot handle two kinds of pages:

  * pages that build their content with JavaScript after they load
    (product carousels, single-page apps, lazy-loaded galleries), and
  * pages behind a bot filter such as Cloudflare ("403 Forbidden",
    "Just a moment...").

For those, the page is opened in a real Chromium browser (Playwright). The
finished page (after the scripts ran and the page was scrolled so lazy content
loads) is handed back for scanning.

Set-up (once):
    pip install playwright
    playwright install chromium

How it behaves
  * One Chromium with a persistent profile (./browser_profile). A check that was
    passed once (Cloudflare clearance cookie ...) is remembered between runs.
  * Normal runs are invisible (headless). If a site asks a *person* to prove they
    are human, nothing here tries to defeat that: turn on "show the browser
    window", load the link again and complete the check yourself in the window.
  * A country / IP ban cannot be solved by a browser. Use a proxy located
    where the site is reachable (see the proxy setting).

Everything is thread-safe; the browser lives on its own event-loop thread.
"""

import asyncio
import atexit
import concurrent.futures
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

PROFILE_DIR = Path(__file__).resolve().parent / "browser_profile"

MAX_PAGES = max(1, int(os.environ.get("BULK_GRAB_BROWSER_PAGES", "3")))   # pages open at once
AUTO_WAIT_SECONDS = float(os.environ.get("BULK_GRAB_CHALLENGE_WAIT", "20"))      # let self-solving checks finish
HUMAN_WAIT_SECONDS = float(os.environ.get("BULK_GRAB_HUMAN_WAIT", "180"))        # time a person gets to solve one
SCROLL_SECONDS = 20          # at most this long is spent scrolling to trigger lazy content
FETCH_MAX_BYTES = 150 * 1024 * 1024


class BrowserError(Exception):
    """The browser could not load the page."""


class BrowserUnavailable(BrowserError):
    """Playwright / Chromium is not installed (or will not start)."""


class AccessDenied(BrowserError):
    """The site refuses this IP address / country (Cloudflare 1009, 1020 ...)."""


class ChallengeBlocked(BrowserError):
    """The site wants a human to pass a check that was not completed."""


INSTALL_HINT = "Install it once with:  pip install playwright   then:  playwright install chromium"


@dataclass
class RenderResult:
    html: str
    url: str
    status: int = 200
    resources: list = field(default_factory=list)   # [(url, resource_type, status)] seen on the network


def is_available() -> bool:
    """Is the Playwright Python package installed?"""
    try:
        import playwright  # noqa: F401
        return True
    except ImportError:
        return False


# ---------------------------------------------------------------------------
# Page inspection (runs inside the page)
# ---------------------------------------------------------------------------

_SIGNAL_JS = """() => {
  const body = document.body;
  return {
    title: document.title || '',
    text: (body ? body.innerText : '').slice(0, 2500),
    widget: !!document.querySelector(
      '#challenge-form, #cf-challenge-running, #challenge-running, #challenge-stage, ' +
      '.cf-turnstile, #cf-please-wait, iframe[src*="challenges.cloudflare.com"]'),
  };
}"""

_SCROLL_JS = """async (maxMs) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const start = Date.now();
  const height = () => Math.max(document.body ? document.body.scrollHeight : 0,
                                document.documentElement.scrollHeight);
  const step = Math.max(300, Math.floor(window.innerHeight * 0.8));
  let y = 0, last = 0, stable = 0;
  while (Date.now() - start < maxMs) {
    const h = height();
    if (y + window.innerHeight >= h - 2) {          // at the bottom: wait for more content
      if (h === last) { if (++stable >= 3) break; } else { stable = 0; }
      last = h;
      window.scrollTo(0, h);
      await sleep(450);
    } else {
      y += step;
      window.scrollTo(0, y);
      await sleep(260);
    }
  }
  window.scrollTo(0, 0);
}"""


def _classify(signal: dict):
    """Returns 'denied', 'challenge' or None for what the page currently shows."""
    title = (signal.get("title") or "").lower()
    text = (signal.get("text") or "").lower()
    both = title + "\n" + text
    if ("banned the country or region" in both or "error 1009" in both or "error code: 1009" in both):
        return "denied-country"
    if ("error 1020" in both or "error code: 1020" in both or "error 1010" in both
            or "error code: 1010" in both):
        return "denied"
    if signal.get("widget"):
        return "challenge"
    if (title.startswith("just a moment") or "verify you are human" in both
            or "checking if the site connection is secure" in both
            or "needs to review the security of your connection" in both
            or "checking your browser before accessing" in both
            or "enable javascript and cookies to continue" in both):
        return "challenge"
    return None


# ---------------------------------------------------------------------------
# Engine: one Chromium, one event loop on a background thread
# ---------------------------------------------------------------------------

class _Engine:
    def __init__(self):
        self.visible = False
        self.proxy = ""
        self._start_lock = threading.Lock()
        self._loop = None
        self._pw = None
        self._ctx = None
        self._ctx_key = None
        self._sem = None
        self._ctx_lock = None
        self._active = 0

    # ---- plumbing --------------------------------------------------------
    def configure(self, visible: bool, proxy: str):
        self.visible = bool(visible)
        self.proxy = (proxy or "").strip()

    def _ensure_loop(self):
        with self._start_lock:
            if self._loop is not None:
                return
            ready = threading.Event()

            def run():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self._loop = loop
                self._sem = asyncio.Semaphore(MAX_PAGES)
                self._ctx_lock = asyncio.Lock()
                ready.set()
                loop.run_forever()

            threading.Thread(target=run, daemon=True, name="browser-loop").start()
            ready.wait(10)

    def call(self, coro_fn, *args, timeout=180):
        """Run an async method on the browser loop and wait for its result."""
        if not is_available():
            raise BrowserUnavailable("The browser add-on is not installed. " + INSTALL_HINT)
        self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(coro_fn(*args), self._loop)
        try:
            return fut.result(timeout)
        except concurrent.futures.TimeoutError:
            fut.cancel()
            raise BrowserError("The browser took too long to load this page")

    # ---- browser lifecycle ----------------------------------------------
    async def _launch(self, key):
        from playwright.async_api import async_playwright, Error as PWError
        visible, proxy = key
        if self._pw is None:
            self._pw = await async_playwright().start()
        PROFILE_DIR.mkdir(exist_ok=True)

        kwargs = dict(
            user_data_dir=str(PROFILE_DIR),
            headless=not visible,
            viewport={"width": 1366, "height": 900},
            locale="en-US",
        )
        if not visible:
            kwargs["channel"] = "chromium"       # the full browser's own headless mode
        if proxy:
            p = urlparse(proxy)
            server = f"{p.scheme}://{p.hostname}" + (f":{p.port}" if p.port else "")
            kwargs["proxy"] = {"server": server}
            if p.username:
                kwargs["proxy"]["username"] = p.username
                kwargs["proxy"]["password"] = p.password or ""

        async def start(extra=None):
            try:
                return await self._pw.chromium.launch_persistent_context(**kwargs, **(extra or {}))
            except PWError as e:
                msg = str(e)
                if "Executable doesn't exist" in msg or "playwright install" in msg:
                    raise BrowserUnavailable("Chromium is not installed for Playwright. " + INSTALL_HINT)
                if "ProcessSingleton" in msg or "profile" in msg.lower() and "in use" in msg.lower():
                    raise BrowserError("The browser profile is in use by another browser window. "
                                       "Close it (or the other copy of this tool) and try again.")
                if visible and ("DISPLAY" in msg or "headed browser" in msg.lower()):
                    raise BrowserError("This computer has no screen to show the browser window on.")
                raise BrowserError("The browser would not start: " + msg.splitlines()[0][:200])

        ctx = await start()
        # Headless Chromium announces itself as "HeadlessChrome"; report the normal name instead.
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        try:
            ua = await page.evaluate("navigator.userAgent")
        except Exception:
            ua = ""
        if "Headless" in ua:
            await ctx.close()
            ctx = await start({"user_agent": ua.replace("HeadlessChrome", "Chrome")})
        return ctx

    async def _get_ctx(self):
        key = (bool(self.visible), self.proxy)
        async with self._ctx_lock:
            if self._ctx is not None and self._ctx_key == key:
                return self._ctx
            if self._ctx is not None:          # settings changed: let running pages finish first
                for _ in range(300):
                    if self._active == 0:
                        break
                    await asyncio.sleep(0.2)
                try:
                    await self._ctx.close()
                except Exception:
                    pass
                self._ctx = None
            self._ctx = await self._launch(key)
            self._ctx_key = key
            return self._ctx

    async def _close(self):
        try:
            if self._ctx is not None:
                await self._ctx.close()
            if self._pw is not None:
                await self._pw.stop()
        except Exception:
            pass
        self._ctx = self._pw = None

    def shutdown(self):
        if self._loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._close(), self._loop).result(10)
        except Exception:
            pass

    # ---- the two operations ---------------------------------------------
    async def _signal(self, page):
        try:
            return _classify(await page.evaluate(_SIGNAL_JS))
        except Exception:
            return "navigating"      # the page was busy changing (e.g. a check just passed)

    async def _settle(self, page, ms):
        try:
            await page.wait_for_load_state("networkidle", timeout=ms)
        except Exception:
            pass

    async def render(self, url: str, scroll: bool, timeout: float) -> RenderResult:
        from playwright.async_api import Error as PWError
        ctx = await self._get_ctx()
        async with self._sem:
            page = await ctx.new_page()
            self._active += 1
            try:
                seen, nav = [], {"status": None}

                def on_response(r):
                    try:
                        req = r.request
                        seen.append((r.url, req.resource_type, r.status))
                        if req.is_navigation_request() and req.frame == page.main_frame:
                            nav["status"] = r.status
                    except Exception:
                        pass

                page.on("response", on_response)
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
                except PWError as e:
                    msg = str(e)
                    if "Timeout" in msg:
                        raise BrowserError("The page took too long to load")
                    if "ERR_NAME_NOT_RESOLVED" in msg:
                        raise BrowserError("The address could not be found (DNS)")
                    raise BrowserError("The browser could not open the page: " + msg.splitlines()[0][:200])

                # a check may solve itself (JavaScript challenge) or need a person
                wait = HUMAN_WAIT_SECONDS if self.visible else AUTO_WAIT_SECONDS
                deadline = time.monotonic() + wait
                state = await self._signal(page)
                while state in ("challenge", "navigating") and time.monotonic() < deadline:
                    await asyncio.sleep(1)
                    state = await self._signal(page)
                if state == "denied-country":
                    raise AccessDenied(
                        "This site has blocked the country / network this computer connects from "
                        "(Cloudflare error 1009). A browser cannot get around that. A proxy located "
                        "in a country the site allows (Proxy setting) may help.")
                if state == "denied":
                    raise AccessDenied(
                        "The site's firewall refuses this connection (Cloudflare error 1020/1010) - "
                        "usually an IP address, country or automated-browser rule. A proxy in another "
                        "location (Proxy setting) may help.")
                if state in ("challenge", "navigating"):
                    if self.visible:
                        raise ChallengeBlocked(
                            f"The human check was not completed within {int(HUMAN_WAIT_SECONDS)} seconds. "
                            "Add the link again and finish the check in the browser window. If it keeps "
                            "asking, the site is refusing automated browsers and cannot be downloaded.")
                    raise ChallengeBlocked(
                        "The site asks a person to pass a check (Cloudflare / captcha) before it shows the "
                        "page. On the computer that runs this tool, tick \"Show the browser window\", add "
                        "the link again and complete the check once in the window that opens; the result is "
                        "remembered afterwards.")

                await self._settle(page, 12000)
                if scroll:
                    try:
                        await page.evaluate(_SCROLL_JS, SCROLL_SECONDS * 1000)
                    except Exception:
                        pass
                    await self._settle(page, 8000)
                await page.wait_for_timeout(400)

                status = nav["status"] or 200
                html = await page.content()
                if status >= 400 and len(html) < 2000:
                    raise BrowserError(f"The site answered HTTP {status} even in a real browser")
                return RenderResult(html=html, url=page.url, status=status, resources=seen)
            finally:
                self._active -= 1
                try:
                    await page.close()
                except Exception:
                    pass

    async def fetch(self, url: str, referer, max_bytes: int):
        """Download one file through the browser's own network stack (same cookies / TLS)."""
        ctx = await self._get_ctx()
        async with self._sem:
            page = await ctx.new_page()
            self._active += 1
            try:
                try:
                    resp = await page.goto(url, referer=referer or None, wait_until="commit", timeout=45000)
                except Exception:
                    return None                  # e.g. "Download is starting" for attachments
                if resp is None or resp.status >= 400:
                    return None
                ctype = resp.headers.get("content-type", "")
                try:
                    if int(resp.headers.get("content-length") or 0) > max_bytes:
                        return None
                except ValueError:
                    pass
                if "text/html" in ctype.lower() and not url.lower().split("?")[0].endswith((".html", ".htm")):
                    return None                  # a check / error page, not the file
                return await resp.body(), ctype
            finally:
                self._active -= 1
                try:
                    await page.close()
                except Exception:
                    pass


_engine = _Engine()
atexit.register(_engine.shutdown)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def configure(visible: bool = False, proxy: str = "") -> None:
    """Choose headless / visible browser and an optional proxy (applies to the next page)."""
    _engine.configure(visible, proxy)


def render(url: str, scroll: bool = True, timeout: float = 60) -> RenderResult:
    """Open a page in the browser and return it after its JavaScript has run."""
    return _engine.call(_engine.render, url, scroll, timeout,
                        timeout=timeout + (HUMAN_WAIT_SECONDS if _engine.visible else AUTO_WAIT_SECONDS)
                        + SCROLL_SECONDS + 60)


def fetch(url: str, referer: str = None, max_bytes: int = FETCH_MAX_BYTES):
    """
    Download a file with the browser. Returns (bytes, content_type), or None when the
    browser could not get it either (or the add-on is not installed).
    """
    try:
        return _engine.call(_engine.fetch, url, referer, max_bytes, timeout=120)
    except BrowserError:
        return None


def shutdown() -> None:
    _engine.shutdown()
