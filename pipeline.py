"""Article pipeline: Medium link -> clean article -> local copy -> continuous reader + single-page PDF.

1. medium_render.prepare() checks the story on Medium. Free stories are rendered from Medium's own page;
   member-only ones (or ones Medium refuses) are loaded through Freedium, where freedium.extract()
   rebuilds them into the same HTML.
2. Images are downloaded next to the article so it reads offline.
3. content.html (the clean article) is written for the in-app reader, then printed with the same styles,
   math and code highlighting into article.pdf: one continuous page with no page breaks.

Playwright runs on its own thread + event loop so it works regardless of which
event loop the web server uses (Windows selector loops can't spawn subprocesses).
"""
import asyncio
import html
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

import freedium
import medium_render
import polite
from freedium import BASE as FREEDIUM_BASE, MIRRORS as FREEDIUM_MIRRORS  # FREEDIUM_BASE first, then fallbacks
from performance import ARTICLE_WORKERS, IMAGE_WORKERS

CHROMIUM_PATH = os.environ.get("CHROMIUM_PATH")  # use a Chromium already on this machine
MAX_PARALLEL = ARTICLE_WORKERS
PAGE_WIDTH_PX = 794  # A4 width; the PDF is one page this wide and as tall as the article

IMG_SRC = re.compile(r'<img src="(https?://[^"]+)"')
MAGIC = ((b"\x89PNG", ".png"), (b"\xff\xd8", ".jpg"), (b"GIF8", ".gif"), (b"RIFF", ".webp"), (b"<svg", ".svg"), (b"<?xml", ".svg"))


class PipelineError(Exception):
    pass


def localize_images(content, out_dir):
    """Download every image once, in parallel, and point the article at the local copies
    (the online URL is kept for any image that fails)."""
    urls = list(dict.fromkeys(html.unescape(u) for u in IMG_SRC.findall(content)))

    def fetch(item):
        i, url = item
        try:
            # Cap the download and trust only magic bytes, matching save_remote_document (the Telegram
            # path). Otherwise a mislabelled URL streams gigabytes into RAM, and a non-image response
            # (e.g. from an SSRF to a loopback service) gets saved as .html/.js under the served /files/.
            data = polite.get(url, timeout=30, priority=True, max_bytes=20 * 1024 * 1024)
            ext = next((e for magic, e in MAGIC if data.startswith(magic)), None)
            if ext not in (".png", ".jpg", ".gif", ".webp"):
                return url, None  # not a recognized image: keep the online URL, never save arbitrary content
            os.makedirs(os.path.join(out_dir, "images"), exist_ok=True)
            with open(os.path.join(out_dir, "images", f"{i:03d}{ext}"), "wb") as f:
                f.write(data)
        except Exception:
            return url, None  # a missing image is not worth failing the article for; keep the online URL
        return url, f"images/{i:03d}{ext}"

    with ThreadPoolExecutor(IMAGE_WORKERS) as pool:
        local = {url: name for url, name in pool.map(fetch, enumerate(urls, 1)) if name}
    return IMG_SRC.sub(lambda m: f'<img src="{local.get(html.unescape(m.group(1)), m.group(1))}"', content)


class PdfPipeline:
    def __init__(self, assets_dir):
        self.assets_dir = assets_dir  # the app's static/ folder (article.css, article.js, vendor/)
        self._loop = asyncio.ProactorEventLoop() if os.name == "nt" else asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True, name="playwright")
        self._thread.start()
        self._pw = None
        self._browser = None
        self._sem = None
        self._closed = False
        # asyncio primitives belong to the loop that created them, so these are built on the Playwright
        # loop rather than wherever the first render happens to come from.
        self._launching = asyncio.run_coroutine_threadsafe(self._make_lock(), self._loop).result(10)

    @staticmethod
    async def _make_lock():
        return asyncio.Lock()

    def freedium_url(self, medium_url: str, base=None) -> str:
        return freedium.article_url(base or FREEDIUM_BASE, medium_url)

    async def render(self, medium_url: str, out_dir: str, on_stage=lambda stage, **info: None) -> dict:
        """Awaitable from any event loop; the work itself runs on the Playwright thread.
        Writes content.html, images/ and article.pdf into out_dir and returns the article's metadata.

        Retried once on a browser-level failure: Chromium can be killed by the OS or die on a bad page,
        and the second attempt gets a freshly launched one rather than failing in the user's face.
        """
        if self._closed or not self._thread.is_alive():
            raise PipelineError("The PDF engine is not running. Restart the app.")
        for attempt in (1, 2):
            fut = asyncio.run_coroutine_threadsafe(self._render(medium_url, out_dir, on_stage), self._loop)
            try:
                return await asyncio.wrap_future(fut)
            except PipelineError:
                raise  # the article itself is the problem; retrying changes nothing
            except Exception as e:
                if attempt == 2:
                    raise PipelineError(f"The PDF engine failed twice: {type(e).__name__}: {e}") from e
                await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(self._drop_browser(), self._loop))

    async def _drop_browser(self):
        """Discard the shared browser only if it has actually crashed. A per-page error leaves the
        browser connected and still serving the other concurrent renders, so closing it then would kill
        them all with TargetClosedError and cascade into 'PDF engine failed twice'. is_connected() and
        the identity check run without awaiting, so a concurrent relaunch can't be clobbered mid-decision."""
        browser = self._browser
        if browser is None or browser.is_connected():
            return
        if self._browser is browser:  # don't null a fresh browser a concurrent retry already launched
            self._browser = None
        try:
            await browser.close()
        except Exception:
            pass  # it is already gone; that is why we are here

    async def _ensure_browser(self):
        # One launch at a time: without this, simultaneous downloads each start their own Chromium
        # and all but the last are orphaned for the life of the process.
        async with self._launching:
            if self._browser is None or not self._browser.is_connected():
                if self._pw is None:
                    self._pw = await async_playwright().start()
                self._browser = await self._pw.chromium.launch(
                    **({"executable_path": CHROMIUM_PATH} if CHROMIUM_PATH else {}))
                self._sem = self._sem or asyncio.Semaphore(MAX_PARALLEL)
            return self._browser

    async def _render(self, medium_url, out_dir, on_stage):
        # Capture the browser: between here and new_context another render's crash may null self._browser,
        # and reading it there would raise AttributeError. A captured-but-closed browser instead raises a
        # Playwright error that render()'s retry handles cleanly.
        browser = await self._ensure_browser()
        async with self._sem:
            # A mirror's page gets no way to leave files or a worker behind on this machine.
            ctx = await browser.new_context(viewport={"width": PAGE_WIDTH_PX, "height": 1123}, color_scheme="light",
                                            accept_downloads=False, service_workers="block")
            try:
                page = await ctx.new_page()
                # Free stories come straight from Medium; only paywalled or refused ones go through Freedium.
                on_stage("check")
                try:
                    route = await asyncio.to_thread(medium_render.prepare, medium_url)
                except LookupError as e:
                    raise PipelineError(str(e)) from e
                if route["route"] == "medium":
                    on_stage("medium", route="medium", reason="free story")
                    meta, body = route["meta"], route["body"]
                else:
                    on_stage("freedium", route="freedium", reason=route["reason"],
                             freedium_url=self.freedium_url(medium_url))
                    meta = await self._from_freedium(page, medium_url, on_stage)
                    body = meta.pop("body")
                content = medium_render.render_header(meta, medium_url, body, route["route"]) + "\n" + body

                on_stage("images")
                os.makedirs(out_dir, exist_ok=True)
                content = await asyncio.to_thread(localize_images, content, out_dir)
                with open(os.path.join(out_dir, "content.html"), "w", encoding="utf-8") as f:
                    f.write(content)

                on_stage("pdf")
                await self._print(page, content, out_dir)
                return dict(meta, route=route["route"], reason=route.get("reason", "free story"))
            finally:
                try:
                    await ctx.close()
                except Exception:
                    pass  # the browser may have died mid-render; don't let cleanup mask the real error

    async def _from_freedium(self, page, medium_url, on_stage=None):
        """Try each mirror in turn; a dead, refusing or empty one must not end the paywalled route."""
        problems = []
        for base in freedium.candidates(FREEDIUM_MIRRORS, problems):
            url = self.freedium_url(medium_url, base)
            if on_stage:
                on_stage("freedium", freedium_url=url)
            limiter = polite.limiter(base)
            await asyncio.to_thread(limiter.wait, True)  # space out hits on the free mirror
            try:
                meta = await self._read_mirror(page, base, url, limiter)
            except freedium.MirrorError as e:
                problems.append(f"{urlsplit(base).netloc}: {e}")
                continue
            limiter.succeeded()
            freedium.reachable(base)
            return meta
        if not problems:
            raise PipelineError("No Freedium mirror is configured. Set FREEDIUM_BASE to one.")
        raise PipelineError("No Freedium mirror returned the article (" + "; ".join(problems) + "). "
                            "The mirrors may be down, or the link unsupported.")

    async def _read_mirror(self, page, base, url, limiter):
        """One mirror's answer for one story, or MirrorError saying why it isn't the story."""
        mirror = urlsplit(base).netloc.lower()

        async def guard(route):
            # The mirror's page runs in a real browser on this machine. Its own host and the public web
            # are fine; anything else on this computer or network, this app's API included, is not.
            # Best effort: the browser follows a redirect without asking here again.
            target = urlsplit(route.request.url)
            try:
                private = target.netloc.lower() != mirror and await asyncio.to_thread(
                    freedium.is_private_host, target.hostname)
                await (route.abort("blockedbyclient") if private else route.continue_())
            except Exception:
                pass  # the page moved on before its request was answered

        await page.route("**/*", guard)
        try:
            try:
                response = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            except Exception as e:
                freedium.unreachable(base)
                code = re.search(r"net::(ERR_\w+)", str(e))
                raise freedium.MirrorError(code.group(1) if code else type(e).__name__) from e
            status = response.status if response else 200
            headers = response.headers if response else {}
            try:
                refused = f"HTTP {status}" if status >= 400 else freedium.refusal(await page.title()) or ""
            except Exception as e:
                raise freedium.MirrorError(type(e).__name__) from e
            # An error status or the mirror's own error page is its answer; waiting for a story to
            # appear under it only delays the next mirror. The exception is a Cloudflare challenge,
            # which a real browser can clear by itself, so that one is given the full wait.
            if not refused or headers.get("cf-mitigated") == "challenge":
                try:
                    await page.wait_for_selector(freedium.STORY_SELECTOR, timeout=45000)
                    refused = ""
                except Exception:
                    refused = refused or "no article appeared"
            if refused:
                if status in polite.PUSHBACK:  # keep the mirror's cooldown effective for both routes
                    retry_after = headers.get("retry-after", "")
                    limiter.pushed_back(status, int(retry_after) if retry_after.isdigit() else None)
                raise freedium.MirrorError(refused)
            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass  # long-polling pages never go idle; the article is already there
            try:
                content = await page.content()
            except Exception as e:
                raise freedium.MirrorError(type(e).__name__) from e
            return freedium.extract(content, url)
        finally:
            try:
                await page.unroute("**/*")  # the PDF step loads the app's own files next
            except Exception:
                pass

    def _shell(self, content):
        asset = lambda rel: Path(self.assets_dir, *rel.split("/")).as_uri()
        return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<link rel="stylesheet" href="{asset('vendor/katex/katex.min.css')}">
<link rel="stylesheet" href="{asset('article.css')}">
<script src="{asset('vendor/katex/katex.min.js')}"></script>
<script src="{asset('vendor/katex/auto-render.min.js')}"></script>
<script src="{asset('vendor/hljs/highlight.min.js')}"></script>
<script src="{asset('article.js')}"></script>
</head><body class="print"><article class="doc">{content}</article>
<script>
  const doc = document.querySelector('.doc');
  ArticleDoc.render(doc);
  ArticleDoc.ready(doc).then(() => {{ window.__docReady = true; }});
</script></body></html>"""

    async def _print(self, page, content, out_dir):
        """One continuous PDF page as tall as the article."""
        shell = os.path.join(out_dir, "print.html")
        with open(shell, "w", encoding="utf-8") as f:
            f.write(self._shell(content))
        try:
            await page.goto(Path(shell).as_uri(), wait_until="load", timeout=60000)
            try:
                await page.wait_for_function("window.__docReady === true", timeout=40000)
            except Exception:
                pass  # print what has loaded
            await page.emulate_media(media="screen")
            height = await page.evaluate("Math.ceil(document.documentElement.scrollHeight)")
            tmp = os.path.join(out_dir, "article.pdf.part")
            await page.pdf(path=tmp, width=f"{PAGE_WIDTH_PX}px", height=f"{height + 4}px", print_background=True,
                           margin={"top": "0", "right": "0", "bottom": "0", "left": "0"}, page_ranges="1")
            os.replace(tmp, os.path.join(out_dir, "article.pdf"))
        finally:
            if os.path.exists(shell):
                os.remove(shell)

    def close(self):
        self._closed = True

        async def _close():
            if self._browser:
                await self._browser.close()
            if self._pw:
                await self._pw.stop()
        try:
            asyncio.run_coroutine_threadsafe(_close(), self._loop).result(timeout=10)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
