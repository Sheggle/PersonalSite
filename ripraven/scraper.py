"""Scraper for ravenscans, asurascans, and mgeko.

Ravenscans serves from ravenscans.org behind a Cloudflare managed challenge.
Patchright clears it in headed Chrome under Xvfb, then the clearance cookie and
matching user agent go back to httpx for normal page and image requests. Older
`ravenscans.net` URLs still sitting in the caches 301 to their .org equivalents,
so they keep resolving as long as redirects are followed.

Two page shapes matter:

  series page   https://ravenscans.org/manga/<slug>/
      Chapter list as `<li data-num="12.1"> … <a href=".../<slug>-chapter-12-1/">`.
      `data-num` is the chapter number (fractional chapters included) and is
      the only place it is stated; the whole list is on one page, no pagination.

  chapter page  https://ravenscans.org/<slug>-chapter-96/
      Page images live in the `ts_reader.run({...})` JSON blob, already in
      reading order. Mixed extensions within one chapter are normal.

Asurascans challenges only requests that do not look like a browser navigation
(see HTML_ACCEPT); anything it does challenge is cleared the same way. Its
pages are Astro: the data is the `props` attribute of an `<astro-island>`, JSON
in which every value is wrapped as `[type, value]`.

  series page   https://asurascans.com/comics/<slug>-<hash>
      `ChapterListReact` island: `chapters` with a `number` each. The chapter
      page is `<series url>/chapter/<number>`.

  chapter page  https://asurascans.com/comics/<slug>-<hash>/chapter/<n>
      `ChapterReader` island: `pages` with a `url` each, in reading order.
      Its CDN answers 403 to a request carrying another site's Referer.

Mgeko serves unchallenged HTML:

  chapter list  https://www.mgeko.cc/manga/<slug>/all-chapters/
      `<li data-chapterno=...>` items with `<a href="/reader/en/...">` and
      `<strong class="chapter-title"> 203-eng-li </strong>`.

  chapter page  https://www.mgeko.cc/reader/en/<chapter-slug>/
      Page images are `<img>` tags inside `id="chapter-reader"` (excluding the
      trailing `credits-mgeko.png` banner). Images live on external CDN hosts
      (e.g. `imgsrv5.com`), so requests carry `Referer: https://www.mgeko.cc/`.
"""

import asyncio
import html as html_lib
import json
import logging
import re
import time
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import urljoin, urlparse

import httpx

from .cloudflare import fetch_with_clearance
from .pattern_finder import is_asura, is_mgeko

logger = logging.getLogger(__name__)

RAVENSCANS_HOME = 'https://ravenscans.org/'
ASURA_HOME = 'https://asurascans.com/'
MGEKO_HOME = 'https://www.mgeko.cc/'
# What a browser sends when navigating. Asura challenges a page request that
# arrives with httpx's default `Accept: */*`, clearance cookie or not, and
# serves the same request unchallenged with this header. Without it Chrome
# would be launched for every single page.
HTML_ACCEPT = 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8'
USER_AGENT = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36')

# Chapter list items. The number lives only in `data-num`; the link shape has
# changed before (`/chapter-<id>/` vs `-chapter-<n>/`), so match on the word
# alone and bound the search to the item to avoid running past it.
CHAPTER_LI_RE = re.compile(r'<li[^>]*\bdata-num="([^"]+)"[^>]*>')
HREF_RE = re.compile(r'<a[^>]+href="([^"]+)"')

TS_READER_RE = re.compile(r'ts_reader\.run\((\{.*?\})\);', re.S)

MGEKO_LI_RE = re.compile(r'<li[^>]*\bdata-chapterno="[^"]*"[^>]*>(.*?)</li>', re.S)
MGEKO_TITLE_RE = re.compile(r'class="chapter-title"[^>]*>([^<]+)<')
MGEKO_NUM_RE = re.compile(r'^(\d+)(?:[.-](\d+))?')
MGEKO_READER_RE = re.compile(r'id="chapter-reader"[^>]*>(.*?)</section>', re.S)
IMG_TAG_RE = re.compile(r'<img\b[^>]*>', re.I)
IMG_SRC_RE = re.compile(r'\b(?:src|data-src)="([^"]+)"', re.I)

REQUEST_TIMEOUT_S = 30
# Images get a tighter deadline than pages. A CDN node whose origin is down
# answers 522 only after ~20s, and because a request holds an IMAGE_CONCURRENCY
# slot while it waits, a handful of dead images can stall every series at once.
# A page image that has not started arriving in 10s is not coming.
IMAGE_TIMEOUT_S = 10
# Bounds the total number of in-flight image requests for the whole process,
# not per chapter — several series download in parallel and this is what keeps
# their combined load on a volunteer scanlation host reasonable.
IMAGE_CONCURRENCY = 12
IMAGE_ATTEMPTS = 3
# How long a CDN host stays written off after a whole chapter failed on it.
# Individual nodes go down for hours: cdn3 can be returning 522 for every
# series it holds while cdn1 and cdn2 serve in under a second. Probing it once
# per chapter costs 33s of timeouts each time, which is the difference between
# walking a dead run of chapters in seconds and taking all afternoon over it.
HOST_DOWN_S = 10 * 60


class SourceUnavailable(RuntimeError):
    """Skipped without a request: every page of this chapter sits on a host
    that just failed a whole chapter."""


class ImageFetchError(RuntimeError):
    """An image failed; only connection failures and 5xx suggest a host outage."""

    def __init__(self, message: str, *, host_unavailable: bool):
        super().__init__(message)
        self.host_unavailable = host_unavailable


def describe_exc(e: BaseException) -> str:
    """`str(e)` alone is useless for the failures that actually happen here:
    httpx timeout exceptions carry an empty message, so an error built from
    them reads "could not fetch <url> after 3 attempts:" and names nothing.
    Always lead with the class."""
    text = str(e).strip()
    return f"{type(e).__name__}: {text}" if text else type(e).__name__


def parse_chapter_list(html: str) -> List[dict]:
    """Extract `[{'number': '12.1', 'url': ...}, ...]` from a series page.

    Each `<li data-num=...>` is read separately, taking the first chapter link
    inside it, so an item without a link cannot borrow the next item's URL.
    """
    items = list(CHAPTER_LI_RE.finditer(html))
    seen, chapters = set(), []
    for i, m in enumerate(items):
        num = m.group(1).strip()
        if not num or num in seen:
            continue
        end = items[i + 1].start() if i + 1 < len(items) else len(html)
        url = next((h for h in HREF_RE.findall(html[m.end():end]) if 'chapter-' in h), None)
        if not url:
            continue
        seen.add(num)
        chapters.append({'number': num, 'url': url})
    return chapters


def parse_chapter_images(html: str) -> List[str]:
    """Extract the page image URLs from a chapter page's ts_reader payload."""
    m = TS_READER_RE.search(html)
    if not m:
        raise RuntimeError("no ts_reader payload on chapter page")
    data = json.loads(m.group(1))
    for source in data.get('sources') or []:
        images = [u for u in (source.get('images') or []) if u]
        if images:
            return images
    raise RuntimeError("ts_reader payload carries no images")


def _astro_props(html: str, component: str) -> dict:
    """The props of one `<astro-island>`, unwrapped from Astro's
    `[type, value]` encoding into plain JSON values."""
    m = re.search(
        r'<astro-island[^>]*component-url="/_astro/%s\.[^"]*"[^>]*>' % component, html,
    )
    props = m and re.search(r'\bprops="([^"]*)"', m.group(0))
    if not props:
        raise RuntimeError(f"no {component} data on page")

    def unwrap(value):
        if isinstance(value, dict):
            return {k: unwrap(v) for k, v in value.items()}
        if isinstance(value, list) and len(value) == 2 and isinstance(value[0], int):
            inner = value[1]
            return [unwrap(v) for v in inner] if isinstance(inner, list) else unwrap(inner)
        return value

    return unwrap(json.loads(html_lib.unescape(props.group(1))))


def parse_asura_chapter_list(html: str, series_url: str) -> List[dict]:
    chapters = []
    for ch in _astro_props(html, 'ChapterListReact').get('chapters') or []:
        number = ch['number']
        num = str(int(number)) if float(number).is_integer() else str(number)
        chapters.append({'number': num, 'url': f"{series_url.rstrip('/')}/chapter/{num}"})
    return chapters


def parse_asura_chapter_images(html: str) -> List[str]:
    props = _astro_props(html, 'ChapterReader')
    images = [p['url'] for p in props.get('pages') or [] if p.get('url')]
    if not images:
        raise RuntimeError(
            "chapter is locked" if props.get('isLocked') else "chapter page carries no images"
        )
    return images


def parse_mgeko_chapter_list(html: str) -> List[dict]:
    """Extract `[{'number': '66.1', 'url': ...}, ...]` from an mgeko all-chapters page."""
    seen, chapters = set(), []
    for m in MGEKO_LI_RE.finditer(html):
        block = m.group(1)
        href_m = HREF_RE.search(block)
        title_m = MGEKO_TITLE_RE.search(block)
        if not href_m or not title_m:
            continue
        href = href_m.group(1).strip()
        if '/reader/' not in href:
            continue
        num_m = MGEKO_NUM_RE.match(title_m.group(1).strip())
        if not num_m:
            continue
        major = str(int(num_m.group(1)))
        num = f"{major}.{num_m.group(2)}" if num_m.group(2) else major
        if num in seen:
            continue
        seen.add(num)
        chapters.append({'number': num, 'url': urljoin(MGEKO_HOME, href)})
    return chapters


def parse_mgeko_chapter_images(html: str) -> List[str]:
    """Extract page image URLs from an mgeko chapter page's `#chapter-reader`."""
    reader_m = MGEKO_READER_RE.search(html)
    if not reader_m:
        raise RuntimeError("no chapter-reader section on mgeko page")
    images = []
    for tag in IMG_TAG_RE.findall(reader_m.group(1)):
        if 'credits-mgeko' in tag.lower() or 'mgeko credits' in tag.lower():
            continue
        src_m = IMG_SRC_RE.search(tag)
        if not src_m:
            continue
        url = html_lib.unescape(src_m.group(1).strip())
        if not url.startswith(('http://', 'https://')):
            continue
        images.append(url)
    if not images:
        raise RuntimeError("mgeko chapter page carries no images")
    return images


def _referer_for(url: str) -> str:
    if is_asura(url):
        return ASURA_HOME
    if is_mgeko(url):
        return MGEKO_HOME
    return RAVENSCANS_HOME


def _is_cloudflare_challenge(response: httpx.Response) -> bool:
    return response.status_code in (403, 503) and (
        response.headers.get('cf-mitigated') == 'challenge'
        or '<title>Just a moment' in response.text[:4096]
    )


class RavenScraper:
    def __init__(self):
        self._client: Optional[httpx.AsyncClient] = None
        self._image_sem: Optional[asyncio.Semaphore] = None
        self._challenge_lock: Optional[asyncio.Lock] = None
        # host -> when it last failed a whole chapter.
        self._host_down: Dict[str, float] = {}

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                # Stale .net URLs are still all over the cache; let them redirect.
                follow_redirects=True,
                timeout=REQUEST_TIMEOUT_S,
                headers={'User-Agent': USER_AGENT},
                limits=httpx.Limits(
                    max_connections=IMAGE_CONCURRENCY + 4,
                    max_keepalive_connections=IMAGE_CONCURRENCY + 4,
                ),
            )
        return self._client

    def _get_image_sem(self) -> asyncio.Semaphore:
        # Built lazily: it must belong to the loop the worker runs on.
        if self._image_sem is None:
            self._image_sem = asyncio.Semaphore(IMAGE_CONCURRENCY)
        return self._image_sem

    def _get_challenge_lock(self) -> asyncio.Lock:
        if self._challenge_lock is None:
            self._challenge_lock = asyncio.Lock()
        return self._challenge_lock

    def _hosts_down(self, hosts: set) -> list:
        cutoff = time.time() - HOST_DOWN_S
        return sorted(h for h in hosts if self._host_down.get(h, 0) > cutoff)

    async def close(self):
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _get(self, url: str, **kwargs) -> httpx.Response:
        # Each source only serves its own pages and images to its own Referer.
        headers = {'Referer': _referer_for(url), **kwargs.pop('headers', {})}
        return await self._get_client().get(url, headers=headers, **kwargs)

    async def _get_text(self, url: str) -> str:
        response = await self._get(url, headers={'Accept': HTML_ACCEPT})
        if not _is_cloudflare_challenge(response):
            response.raise_for_status()
            return response.text

        # Only one Chrome instance may clear a challenge. Its cookie is shared
        # by every series, so everyone else retries with the new session first.
        async with self._get_challenge_lock():
            response = await self._get(url, headers={'Accept': HTML_ACCEPT})
            if not _is_cloudflare_challenge(response):
                response.raise_for_status()
                return response.text
            logger.info("🦅 clearing Cloudflare challenge for %s", url)
            html, user_agent, cookies = await fetch_with_clearance(
                url, navigation_timeout_s=REQUEST_TIMEOUT_S,
            )
            client = self._get_client()
            # Clearance is bound to the browser's user agent as well as its IP.
            client.headers['User-Agent'] = user_agent
            for cookie in cookies:
                client.cookies.set(
                    cookie['name'], cookie['value'],
                    domain=cookie['domain'], path=cookie['path'],
                )
            return html

    async def scrape_chapter_list(self, series_url: str) -> List[dict]:
        if is_mgeko(series_url):
            list_url = f"{series_url.rstrip('/')}/all-chapters/"
            html = await self._get_text(list_url)
            chapters = parse_mgeko_chapter_list(html)
        elif is_asura(series_url):
            html = await self._get_text(series_url)
            chapters = parse_asura_chapter_list(html, series_url)
        else:
            html = await self._get_text(series_url)
            chapters = parse_chapter_list(html)
        if not chapters:
            raise RuntimeError(f"no chapters parsed from {series_url}")
        return chapters

    async def _fetch_image(self, url: str, referer: Optional[str] = None) -> bytes:
        last_err: Optional[Exception] = None
        extra_headers = {'Referer': referer} if referer else {}
        for attempt in range(1, IMAGE_ATTEMPTS + 1):
            try:
                r = await self._get(url, timeout=IMAGE_TIMEOUT_S, headers=extra_headers)
                r.raise_for_status()
                if not r.content:
                    raise RuntimeError(f"empty body for {url}")
                return r.content
            except Exception as e:
                last_err = e
                logger.warning("🦅 image fetch %d/%d failed for %s: %s",
                               attempt, IMAGE_ATTEMPTS, url, describe_exc(e))
                if attempt < IMAGE_ATTEMPTS:
                    await asyncio.sleep(attempt)
        # Cause first: this string is what the home page shows, and "could not
        # fetch <url> after 3 attempts:" told the reader nothing about why.
        host_unavailable = (
            isinstance(last_err, (httpx.NetworkError, httpx.TimeoutException))
            and not isinstance(last_err, httpx.PoolTimeout)
        ) or (
            isinstance(last_err, httpx.HTTPStatusError)
            and last_err.response.status_code >= 500
        )
        raise ImageFetchError(
            f"{describe_exc(last_err)} after {IMAGE_ATTEMPTS} attempts on {url}",
            host_unavailable=host_unavailable,
        ) from last_err

    async def fetch_chapter_pages(self, chapter_url: str, save_dir: Path) -> int:
        """Download every page of a chapter into save_dir, skipping files
        already on disk so an interrupted chapter resumes instead of
        restarting. Returns the total page count of the chapter."""
        html = await self._get_text(chapter_url)
        if is_asura(chapter_url):
            urls = parse_asura_chapter_images(html)
        elif is_mgeko(chapter_url):
            urls = parse_mgeko_chapter_images(html)
        else:
            urls = parse_chapter_images(html)
        referer = _referer_for(chapter_url)

        hosts = {urlparse(u).netloc for u in urls}
        down = self._hosts_down(hosts)
        if down and len(down) == len(hosts):
            raise SourceUnavailable(f"{', '.join(down)} unreachable")

        await asyncio.to_thread(save_dir.mkdir, parents=True, exist_ok=True)
        sem = self._get_image_sem()

        # The chapter is lost the moment one page is unfetchable, and when a
        # CDN node is down every page of the chapter is unfetchable together.
        # Without this flag the other 150 pages each still burn three attempts
        # against a dead host while holding an IMAGE_CONCURRENCY slot, so one
        # broken chapter starves every other series for minutes.
        failures: List[BaseException] = []
        fetched = 0

        def _has_file(path: Path) -> bool:
            return path.exists() and path.stat().st_size > 0

        def _write_atomic(out_path: Path, data: bytes):
            # A failed write must not leave a nonempty partial page that
            # the next pass mistakes for a successfully downloaded image.
            temporary = out_path.with_name(out_path.name + '.part')
            try:
                temporary.write_bytes(data)
                temporary.replace(out_path)
            finally:
                temporary.unlink(missing_ok=True)

        async def _download(idx: int, u: str):
            nonlocal fetched
            # Keep the CDN's own filename (0.webp, 1.webp, …): the reader
            # natural-sorts filenames, and reusing the remote name is what
            # lets an interrupted chapter resume instead of redownloading.
            name = u.rsplit('/', 1)[-1].split('?')[0] or f"{idx:03d}.jpg"
            out_path = save_dir / name
            if await asyncio.to_thread(_has_file, out_path):
                return
            if failures:
                return
            try:
                async with sem:
                    if failures:  # may have waited a long time for the slot
                        return
                    data = await self._fetch_image(u, referer=referer)
                    fetched += 1
                await asyncio.to_thread(_write_atomic, out_path, data)
            except Exception as e:
                # Every failure lands here, a full disk as much as a dead CDN
                # node: a chapter missing a page must never be marked complete.
                failures.append(e)
                raise

        await asyncio.gather(
            *(_download(i, u) for i, u in enumerate(urls)),
            return_exceptions=True,
        )
        if failures:
            # A 404 or a local write error says nothing about host health.
            # Even a timeout is not a host outage if other pages arrived.
            if len(hosts) == 1 and not fetched and all(
                isinstance(e, ImageFetchError) and e.host_unavailable
                for e in failures
            ):
                self._host_down[next(iter(hosts))] = time.time()
            for error in failures:
                if isinstance(error, OSError):
                    raise error
            raise failures[0]
        for h in hosts:
            self._host_down.pop(h, None)
        return len(urls)
