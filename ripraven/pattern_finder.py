#!/usr/bin/env python3
"""URL parsing + chapter list cache for RipRaven.

Three sources, each accepted as a series page (and chapter URLs where the
source carries the series slug in the chapter path):

  https://ravenscans.org/city-of-sins-chapter-1/               chapter
  https://ravenscans.net/series/city-of-sins/chapter-524502/   chapter, older
  https://ravenscans.org/manga/city-of-sins/                   series

  https://asurascans.com/comics/damn-reincarnation-7de80a82/chapter/1   chapter
  https://asurascans.com/comics/damn-reincarnation-7de80a82             series

  https://www.mgeko.cc/manga/martial-arts-reigns-jello/                 series
  https://www.mgeko.cc/manga/martial-arts-reigns-jello/all-chapters/    series

The older ravenscans shape carries an opaque post id where the current one
carries the chapter number, so `chapter_num` is None for it, as it is for a
series URL. Either way the number is only authoritative on the series page,
which the scraper reads.
"""

import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import List, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


CHAPTER_URL_RE = re.compile(r'^/series/([^/]+)/chapter-[^/]+/?$')
LEGACY_CHAPTER_URL_RE = re.compile(r'^/([^/]+)-chapter-(\d+(?:-\d+)?)/?$')
SERIES_URL_RE = re.compile(r'^/(?:manga|series)/([^/]+)/?$')
# Asura appends a short hash to the series slug (`damn-reincarnation-7de80a82`).
# The page only resolves with it, but it is noise in a series name.
ASURA_URL_RE = re.compile(r'^/comics/(([^/]+?)(?:-[0-9a-f]{8})?)(?:/chapter/([^/]+))?/?$')
MGEKO_SERIES_URL_RE = re.compile(r'^/manga/([^/]+)(?:/all-chapters)?/?$')


def is_ravenscans(url: str) -> bool:
    return (urlparse(url).hostname or '').endswith(('ravenscans.org', 'ravenscans.net'))


def is_asura(url: str) -> bool:
    return (urlparse(url).hostname or '').endswith('asurascans.com')


def is_mgeko(url: str) -> bool:
    return (urlparse(url).hostname or '').endswith('mgeko.cc')


def series_url_for(series_slug: str) -> str:
    """Canonical ravenscans series page. The site has moved domain and path
    shape before; every other URL for a series redirects here, so store this
    one and stop paying the redirect on every refresh."""
    return f"https://ravenscans.org/manga/{series_slug}/"


def parse_source_url(url: str) -> Optional[dict]:
    """Extract series slug (+ chapter number where the URL carries one) from a
    chapter or series URL of a supported source.

    Returns ``{'series_slug': 'city-of-sins', 'series_name': 'City_Of_Sins',
    'chapter_num': '1', 'series_url': 'https://ravenscans.org/manga/city-of-sins/'}``
    or None if the URL is not a supported source.

    Ravenscans URLs spell fractional chapters in hyphen form (``chapter-1-1``
    for 1.1).
    """
    path = urlparse(url).path
    chapter_num = None
    if is_asura(url):
        m = ASURA_URL_RE.match(path)
        if not m:
            return None
        series_slug = m.group(2)
        chapter_num = m.group(3)
        series_url = f"https://asurascans.com/comics/{m.group(1)}"
    elif is_mgeko(url):
        m = MGEKO_SERIES_URL_RE.match(path)
        if not m:
            return None
        series_slug = m.group(1)
        series_url = f"https://www.mgeko.cc/manga/{series_slug}/"
    elif is_ravenscans(url):
        m = CHAPTER_URL_RE.match(path) or SERIES_URL_RE.match(path)
        if m:
            series_slug = m.group(1)
        else:
            m = LEGACY_CHAPTER_URL_RE.match(path)
            if not m:
                return None
            series_slug = m.group(1)
            chapter_num = m.group(2).replace('-', '.')
        series_url = series_url_for(series_slug)
    else:
        return None
    return {
        'series_slug': series_slug,
        'series_name': series_slug.replace('-', '_').title().replace(' ', '_'),
        'chapter_num': chapter_num,
        'series_url': series_url,
    }


class ChapterListCache:
    """Persists `{series_name -> [{number, url}, ...]}` for tracked series.

    Populated by the userscript via POST /api/ripraven/series/<slug>/chapter-list.
    Read by the queue endpoint to decide what's missing on disk.
    """

    def __init__(self, cache_dir: str | Path = "../data/ripraven"):
        self.cache_dir = Path(cache_dir)
        self.cache_file = self.cache_dir / "chapter_cache.json"
        self._cache = self._load_cache()

    def _load_cache(self) -> dict:
        if self.cache_file.exists():
            try:
                with open(self.cache_file, 'r') as f:
                    return json.load(f)
            except Exception as e:
                logger.warning("⚠️ Could not load chapter cache: %s", e)
        return {}

    def _save_cache(self):
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            with open(self.cache_file, 'w') as f:
                json.dump(self._cache, f, indent=2)
        except Exception as e:
            logger.warning("⚠️ Could not save chapter cache: %s", e)

    def _normalize_series_key(self, series_name: str) -> str:
        return series_name.lower().replace(' ', '_').replace('-', '_')

    def get_chapters(self, series_name: str) -> Optional[List[dict]]:
        entry = self._cache.get(self._normalize_series_key(series_name))
        return entry.get('chapters', []) if entry else None

    def set_chapters(self, series_name: str, chapters: List[dict], series_url: str = None):
        # Sort 1, 1.1, 1.2, 2, 10, ... by numeric value.
        def sort_key(ch):
            try:
                parts = str(ch['number']).split('.')
                return (float(parts[0]), float(parts[1]) if len(parts) > 1 else 0)
            except ValueError:
                return (0.0, 0.0)
        chapters_sorted = sorted(chapters, key=sort_key)

        self._cache[self._normalize_series_key(series_name)] = {
            'chapters': chapters_sorted,
            'series_url': series_url,
            'last_updated': datetime.now().isoformat(),
        }
        self._save_cache()

    def is_stale(self, series_name: str, max_age_seconds: float) -> bool:
        """True when the cached list is older than max_age_seconds.

        Chapter lists grow. A series cached once and never refreshed silently
        stops catching up, so the worker re-scrapes on this signal.
        """
        entry = self._cache.get(self._normalize_series_key(series_name))
        if not entry:
            return True
        try:
            cached_at = datetime.fromisoformat(entry['last_updated'])
        except (KeyError, TypeError, ValueError):
            return True
        return (datetime.now() - cached_at).total_seconds() >= max_age_seconds

    def get_series_url(self, series_name: str) -> Optional[str]:
        entry = self._cache.get(self._normalize_series_key(series_name))
        return entry.get('series_url') if entry else None

    def get_chapter_url(self, series_name: str, chapter_num: str) -> Optional[str]:
        for ch in (self.get_chapters(series_name) or []):
            if str(ch['number']) == str(chapter_num):
                return ch.get('url')
        return None

    def get_next_chapters(self, series_name: str, current_chapter: str, count: int = 3) -> List[str]:
        chapters = self.get_chapters(series_name) or []
        nums = [ch['number'] for ch in chapters]
        try:
            idx = nums.index(current_chapter)
        except ValueError:
            return []
        return nums[idx + 1: idx + 1 + count]
