#!/usr/bin/env python3
"""RipRaven Web Comic Reader — FastAPI backend.

The server does the fetching itself: a background worker (`worker.py` +
`scraper.py`) walks the tracked series and fills the on-disk library, and this
module serves the reader UI against it. The queue endpoints plus the
userscript at GET /api/ripraven/static/ripraven.user.js are the browser-side
fallback, for if ravenscans ever puts a bot challenge back in front of the
server.
"""

import asyncio
import json
import logging
import os
import re
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel

from .pattern_finder import ChapterListCache, parse_source_url
from .series_index import TEXT_FILE, SeriesIndex
from .tracking import TrackingState

logger = logging.getLogger(__name__)


def natural_sort_key(text: str) -> list:
    """1, 2, 10 sort like that, not 1, 10, 2. Also handles 'chapter_1.1'."""
    def convert(part):
        return int(part) if part.isdigit() else part.lower()
    return [convert(c) for c in re.split(r'(\d+)', text)]


class ChapterInfo(BaseModel):
    name: str
    is_complete: bool
    page_count: int
    last_modified: str


class SeriesInfo(BaseModel):
    name: str
    chapters: List[ChapterInfo]


class RecentChapter(BaseModel):
    series: str
    chapter: str
    last_read: str
    page_position: int = 0


class InfiniteChapterData(BaseModel):
    chapter_num: str
    chapter_name: str
    images: List[str]
    # Set for a novel chapter: the chapter as an HTML fragment.
    text: Optional[str] = None
    page_count: int
    is_complete: bool


class InfiniteChaptersResponse(BaseModel):
    series: str
    current_chapter: str
    chapters: List[InfiniteChapterData]
    total_pages: int
    download_status: Dict[str, str]


class TrackRequest(BaseModel):
    url: str


class TrackResponse(BaseModel):
    series_slug: str
    series_name: str
    chapter_num: Optional[str]
    message: str


class ChapterListItem(BaseModel):
    number: str
    url: str


class ChapterListUpload(BaseModel):
    series_name: str
    series_url: Optional[str] = None
    chapters: List[ChapterListItem]


class QueueRelease(BaseModel):
    claim_token: str


IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp'}
COMPLETION_MARKER = "completed"


class RipRavenAPI:
    def __init__(self, downloads_dir: str | Path = "../data/ripraven/downloads"):
        self.downloads_dir = Path(downloads_dir)
        data_dir = self.downloads_dir.parent
        self.recent_file = data_dir / "recent_chapters.json"

        self.chapter_cache = ChapterListCache(data_dir)
        self.tracking = TrackingState(data_dir)
        # Persistent mirror of {series → {chapter → meta}} so /series never
        # walks the (SSHFS-backed) downloads tree on the hot path. Writers
        # update entries in place; readers serve from RAM.
        self.series_index = SeriesIndex(data_dir, self.downloads_dir)
        self._series_json_cache: Optional[tuple[int, bytes]] = None

        self.reader_template, self.home_template = self._load_templates()
        self.router = APIRouter()
        self.setup_routes()

        self._scraper = None
        self._worker_task = None

    async def start_worker(self):
        """Spawn the library-filling background worker. Idempotent."""
        if self._worker_task is not None and not self._worker_task.done():
            return
        from .scraper import RavenScraper
        from .worker import run_worker
        self._scraper = RavenScraper()
        self._worker_task = asyncio.create_task(run_worker(
            self._scraper,
            self.tracking,
            self.chapter_cache,
            self.downloads_dir,
            self._chapter_is_complete,
            self.series_index,
        ))

    async def stop_worker(self):
        if self._worker_task is not None:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except (asyncio.CancelledError, Exception):
                pass
            self._worker_task = None
        if self._scraper is not None:
            await self._scraper.close()
            self._scraper = None

    async def _seed_chapter_list(self, series_name: str, series_url: str,
                                 source_url: str) -> Optional[str]:
        """Cache the series' chapter list and return the number of the chapter
        the import URL points at, or of the first chapter when it is the
        series page.

        The series page is the only authoritative source of chapter numbers,
        and caching it here means the worker starts downloading on its next
        pass instead of spending one on the list. Best effort — the worker
        scrapes the list itself either way.
        """
        from .scraper import RavenScraper
        scraper = self._scraper or RavenScraper()
        try:
            chapters = await scraper.scrape_chapter_list(series_url)
        except Exception:
            logger.warning("could not read chapter list for %s", series_name, exc_info=True)
            return None
        finally:
            if scraper is not self._scraper:
                await scraper.close()

        self.chapter_cache.set_chapters(series_name, chapters, series_url)
        wanted = urlparse(source_url).path.rstrip('/')
        for ch in chapters:
            if urlparse(ch['url']).path.rstrip('/') == wanted:
                return str(ch['number'])
        if wanted == urlparse(series_url).path.rstrip('/'):
            # The cache sorts by number; chapter 0 is a prologue the home page
            # does not link to.
            for ch in self.chapter_cache.get_chapters(series_name) or []:
                if float(ch['number']) > 0:
                    return str(ch['number'])
        return None

    def _load_templates(self) -> tuple[str, str]:
        try:
            base = resources.files(__package__).joinpath("templates")
            reader_html = base.joinpath("ripraven_reader.html").read_text(encoding="utf-8")
            home_html = base.joinpath("ripraven_home.html").read_text(encoding="utf-8")
            return reader_html, home_html
        except FileNotFoundError as exc:
            logger.error("RipRaven template missing: %s", exc)
            raise RuntimeError("RipRaven template missing") from exc
        except OSError as exc:
            logger.error("Failed to read RipRaven template: %s", exc)
            raise RuntimeError("Unable to load RipRaven template") from exc

    # ----- chapter status -------------------------------------------------

    def _chapter_dir(self, series_name: str, chapter_num: str) -> Path:
        return self.downloads_dir / series_name / f"chapter_{chapter_num}"

    def _chapter_is_complete(self, series_name: str, chapter_num: str) -> bool:
        return self.series_index.is_complete(series_name, chapter_num)

    def _chapter_is_shelved(self, series_name: str, chapter_num: str) -> bool:
        """A chapter the worker failed to download and has parked for now."""
        return self.series_index.is_shelved(series_name, chapter_num)

    def _chapter_status(self, series_name: str, chapter_num: str) -> dict:
        d = self._chapter_dir(series_name, chapter_num)
        if not d.exists():
            return {"exists": False, "complete": False, "page_count": 0}
        page_count = sum(
            1 for p in d.iterdir()
            if p.is_file() and (p.suffix.lower() in IMAGE_EXTENSIONS or p.name == TEXT_FILE)
        )
        return {
            "exists": True,
            "complete": (d / COMPLETION_MARKER).exists(),
            "page_count": page_count,
        }

    # ----- routes ---------------------------------------------------------

    def setup_routes(self):
        @self.router.get("/")
        async def read_root():
            return {"service": "ripraven", "status": "ok"}

        @self.router.get("/static/{file_path:path}")
        async def serve_static_files(file_path: str):
            static_dir = Path(__file__).parent / "static"
            file_full_path = static_dir / file_path
            try:
                file_full_path.resolve().relative_to(static_dir.resolve())
            except ValueError:
                raise HTTPException(status_code=403, detail="Access denied")
            if not file_full_path.exists():
                raise HTTPException(status_code=404, detail="File not found")
            content_type = "text/plain"
            if file_path.endswith('.css'):
                content_type = "text/css"
            elif file_path.endswith('.user.js') or file_path.endswith('.js'):
                content_type = "application/javascript"
            response = FileResponse(file_full_path, media_type=content_type)
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
            return response

        @self.router.get("/series")
        def get_series():
            try:
                return Response(
                    content=self.series_json_bytes(),
                    media_type="application/json",
                )
            except Exception as e:
                raise HTTPException(status_code=500, detail=str(e))

        @self.router.get("/recent", response_model=List[RecentChapter])
        async def get_recent_chapters():
            return self.load_recent_chapters()

        @self.router.post("/recent")
        async def update_recent_chapter(recent: RecentChapter):
            try:
                self.save_recent_chapter(recent)
                return {"status": "success"}
            except Exception as e:
                raise HTTPException(status_code=500, detail=str(e))

        @self.router.get("/images/{series_name}/{chapter_name}")
        async def get_chapter_images_list(series_name: str, chapter_name: str):
            try:
                images = self.get_chapter_images(series_name, chapter_name)
                return {"images": images, "total": len(images)}
            except FileNotFoundError:
                raise HTTPException(status_code=404, detail="Chapter not found")
            except Exception as e:
                raise HTTPException(status_code=500, detail=str(e))

        # ---- tracking + queue -------------------------------------------

        @self.router.post("/track", response_model=TrackResponse)
        async def track(req: TrackRequest):
            parsed = parse_source_url(req.url)
            if not parsed:
                raise HTTPException(
                    status_code=400,
                    detail="URL must be a series or chapter page on ravenscans.org, asurascans.com, or mgeko.cc",
                )
            self.tracking.add(
                series_slug=parsed['series_slug'],
                series_name=parsed['series_name'],
                series_url=parsed['series_url'],
                source_url=req.url,
            )
            # Always seed: it is one ~0.5s request and it means the series
            # shows a real chapter count the moment this call returns, instead
            # of sitting on "waiting for chapter list…" until a worker pass.
            seeded = await self._seed_chapter_list(
                parsed['series_name'], parsed['series_url'], req.url,
            )
            chapter_num = seeded or parsed['chapter_num']
            if chapter_num:
                # Seed Recently Read with the imported chapter so the user has
                # a one-click path to it as soon as the worker catches up.
                self.save_recent_chapter(RecentChapter(
                    series=parsed['series_name'],
                    chapter=chapter_num,
                    last_read=datetime.now().isoformat(),
                    page_position=0,
                ))
            return TrackResponse(
                series_slug=parsed['series_slug'],
                series_name=parsed['series_name'],
                chapter_num=chapter_num,
                message=f"Now tracking {parsed['series_name']}. Downloading starts shortly.",
            )

        @self.router.get("/tracked")
        async def get_tracked():
            return self.tracking.status(
                self.chapter_cache, self._chapter_is_complete, self._chapter_is_shelved,
            )

        @self.router.delete("/tracked/{series_slug}")
        async def stop_tracking(series_slug: str):
            self.tracking.remove(series_slug)
            return {"status": "ok"}

        @self.router.get("/queue")
        async def get_queue(limit: int = 1):
            items = self.tracking.build_queue(
                self.chapter_cache,
                self._chapter_is_complete,
                limit=max(1, min(limit, 5)),
            )
            return {"items": items}

        @self.router.post("/queue/release")
        async def release_claim(body: QueueRelease):
            self.tracking.release(body.claim_token)
            return {"status": "ok"}

        @self.router.post("/series/{series_slug}/chapter-list")
        async def upload_chapter_list(series_slug: str, body: ChapterListUpload):
            if series_slug not in self.tracking.list():
                raise HTTPException(status_code=404, detail="Series not tracked")
            chapters = [ch.model_dump() for ch in body.chapters]
            if not chapters:
                raise HTTPException(status_code=400, detail="Empty chapter list")
            self.chapter_cache.set_chapters(
                body.series_name,
                chapters,
                body.series_url,
            )
            logger.info(
                "📚 Chapter list for %s: %d chapters (uploaded by userscript)",
                body.series_name,
                len(chapters),
            )
            return {"status": "ok", "count": len(chapters)}

        @self.router.post("/series/{series_slug}/chapters/{chapter_num}/pages")
        async def upload_chapter_pages(
            series_slug: str,
            chapter_num: str,
            claim_token: str = Form(""),
            pages: List[UploadFile] = File(...),
        ):
            tracked = self.tracking.list().get(series_slug)
            if not tracked:
                raise HTTPException(status_code=404, detail="Series not tracked")
            if not pages:
                raise HTTPException(status_code=400, detail="No pages uploaded")

            series_name = tracked['series_name']
            chapter_dir = self._chapter_dir(series_name, chapter_num)
            chapter_dir.mkdir(parents=True, exist_ok=True)

            saved = 0
            for idx, up in enumerate(pages):
                # Trust the userscript's naming if it gave us "<n>.<ext>"; otherwise
                # synthesize a zero-padded order from the upload index.
                name = (up.filename or "").strip().lstrip("/").split("/")[-1]
                if not name or not any(name.lower().endswith(ext) for ext in IMAGE_EXTENSIONS):
                    name = f"{idx:03d}.jpg"
                out_path = chapter_dir / name
                data = await up.read()
                if not data:
                    continue
                out_path.write_bytes(data)
                saved += 1

            (chapter_dir / COMPLETION_MARKER).write_text(datetime.now().isoformat())
            (chapter_dir / "failed").unlink(missing_ok=True)
            self.series_index.update_chapter(
                series_name, f"chapter_{chapter_num}", chapter_dir,
            )
            if claim_token:
                self.tracking.release(claim_token)

            logger.info(
                "📥 %s chapter %s: saved %d pages from userscript",
                series_name, chapter_num, saved,
            )
            return {"status": "ok", "saved": saved}

        # ---- reader ------------------------------------------------------

        @self.router.get(
            "/infinite-chapters/{series_name}/{current_chapter}",
            response_model=InfiniteChaptersResponse,
        )
        def get_infinite_chapters(series_name: str, current_chapter: str):
            resolved_series = self._resolve_series_name(series_name)
            chapters_data: list[InfiniteChapterData] = []
            total_pages = 0
            download_status: dict[str, str] = {}

            chapters_to_load = self.get_next_local_chapters(resolved_series, current_chapter, count=2)
            for chapter_name in chapters_to_load:
                chapter_num = self.extract_chapter_num_from_name(chapter_name)
                chapter_path = self.downloads_dir / resolved_series / chapter_name
                try:
                    image_files, has_text, is_complete = self._scan_chapter_files(chapter_path)
                except FileNotFoundError:
                    download_status[chapter_name] = "not_available"
                    continue
                except Exception:
                    logger.exception("❌ Error loading chapter %s", chapter_num)
                    download_status[chapter_name] = "error"
                    continue
                images = [f"image/{resolved_series}/{chapter_name}/{f}" for f in image_files]
                text = (chapter_path / TEXT_FILE).read_text(encoding="utf-8") if has_text else None
                chapters_data.append(InfiniteChapterData(
                    chapter_num=chapter_num,
                    chapter_name=chapter_name,
                    images=images,
                    text=text,
                    page_count=len(images),
                    is_complete=is_complete,
                ))
                total_pages += len(images)
                download_status[chapter_name] = "complete" if is_complete else "incomplete"

            return InfiniteChaptersResponse(
                series=resolved_series,
                current_chapter=current_chapter,
                chapters=chapters_data,
                total_pages=total_pages,
                download_status=download_status,
            )

        @self.router.get("/image/{series_name}/{chapter_name}/{image_name}")
        def serve_image(series_name: str, chapter_name: str, image_name: str):
            image_path = self.downloads_dir / series_name / chapter_name / image_name
            if not image_path.exists():
                raise HTTPException(status_code=404, detail="Image not found")
            return FileResponse(image_path, headers={"Cache-Control": "public, max-age=86400"})

        # Catch-all reader route — must be last.
        @self.router.get("/{series_name}/{chapter_num}", response_class=HTMLResponse)
        async def read_chapter(series_name: str, chapter_num: int):
            return self.get_reader_html()

    # ----- local filesystem helpers ---------------------------------------

    def _resolve_series_name(self, series_name: str) -> str:
        all_series = self.series_index.list_all()
        if series_name in all_series:
            return series_name
        lower = series_name.lower()
        for name in all_series:
            if name.lower() == lower:
                return name
        return series_name

    @staticmethod
    def _scan_chapter_files(chapter_path: Path) -> tuple[List[str], bool, bool]:
        """Single os.scandir pass over a chapter directory (no per-file stat calls)."""
        images: List[str] = []
        has_text = False
        is_complete = False
        with os.scandir(chapter_path) as it:
            for entry in it:
                name = entry.name
                if name == COMPLETION_MARKER:
                    is_complete = True
                    continue
                if not entry.is_file():
                    continue
                if name == TEXT_FILE:
                    has_text = True
                    continue
                dot = name.rfind('.')
                if dot != -1 and name[dot:].lower() in IMAGE_EXTENSIONS:
                    images.append(name)
        images.sort(key=natural_sort_key)
        return images, has_text, is_complete

    def series_json_bytes(self) -> bytes:
        version = self.series_index.version
        cached = self._series_json_cache
        if cached is not None and cached[0] == version:
            return cached[1]
        # Snapshot keys/items under index lock, then serialize plain dicts
        # without constructing 14k+ Pydantic models per request.
        with self.series_index._lock:
            snapshot = [
                (series_name, list(chapters_map.items()))
                for series_name, chapters_map in self.series_index.list_all().items()
            ]
        snapshot.sort(key=lambda pair: pair[0])
        payload = []
        for series_name, items in snapshot:
            items.sort(key=lambda pair: natural_sort_key(pair[0]))
            payload.append({
                "name": series_name,
                "chapters": [
                    {
                        "name": ch_name,
                        "is_complete": bool(meta.get("is_complete")),
                        "page_count": int(meta.get("page_count", 0)),
                        "last_modified": meta.get("last_modified") or "",
                    }
                    for ch_name, meta in items
                ],
            })
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._series_json_cache = (version, data)
        return data

    def scan_series(self) -> List[SeriesInfo]:
        # Reads from the in-memory mirror populated by SeriesIndex; no
        # filesystem walk, no SSHFS round-trips. The index is updated in
        # place each time a chapter is written.
        series_list: List[SeriesInfo] = []
        for series_name, chapters_map in self.series_index.list_all().items():
            chapters = [
                ChapterInfo(
                    name=ch_name,
                    is_complete=bool(meta.get("is_complete")),
                    page_count=int(meta.get("page_count", 0)),
                    last_modified=meta.get("last_modified") or "",
                )
                for ch_name, meta in chapters_map.items()
            ]
            chapters.sort(key=lambda x: natural_sort_key(x.name))
            series_list.append(SeriesInfo(name=series_name, chapters=chapters))
        series_list.sort(key=lambda x: x.name)
        return series_list

    def get_available_chapters(self, series_name: str) -> List[str]:
        indexed = self.series_index.list_all().get(series_name)
        if indexed is not None:
            chapters = [
                ch_name for ch_name, meta in indexed.items()
                if ch_name.startswith('chapter_') and int(meta.get("page_count", 0)) > 0
            ]
            chapters.sort(key=natural_sort_key)
            return chapters
        series_dir = self.downloads_dir / series_name
        if not series_dir.exists():
            return []
        chapters = []
        for chapter_dir in series_dir.iterdir():
            if chapter_dir.is_dir() and chapter_dir.name.startswith('chapter_'):
                has_images = any(
                    f.is_file() and (f.suffix.lower() in IMAGE_EXTENSIONS or f.name == TEXT_FILE)
                    for f in chapter_dir.iterdir()
                )
                if has_images:
                    chapters.append(chapter_dir.name)
        chapters.sort(key=natural_sort_key)
        return chapters

    def get_next_local_chapters(self, series_name: str, current_chapter: str, count: int = 2) -> List[str]:
        chapters = self.get_available_chapters(series_name)
        if not chapters:
            return []
        chapter_name = f"chapter_{current_chapter}"
        try:
            current_idx = chapters.index(chapter_name)
        except ValueError:
            for idx, ch in enumerate(chapters):
                if natural_sort_key(ch) >= natural_sort_key(chapter_name):
                    current_idx = idx
                    break
            else:
                return []
        return chapters[current_idx:current_idx + count]

    def extract_chapter_num_from_name(self, chapter_name: str) -> str:
        return chapter_name[len("chapter_"):] if chapter_name.startswith("chapter_") else chapter_name

    def get_image_files(self, chapter_dir: Path) -> List[str]:
        files = [
            p.name for p in chapter_dir.iterdir()
            if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
        ]
        files.sort(key=natural_sort_key)
        return files

    def get_chapter_images(self, series_name: str, chapter_name: str) -> List[str]:
        chapter_path = self.downloads_dir / series_name / chapter_name
        if not chapter_path.exists():
            raise FileNotFoundError(f"Chapter not found: {series_name}/{chapter_name}")
        return [f"image/{series_name}/{chapter_name}/{f}" for f in self.get_image_files(chapter_path)]

    # ----- recents --------------------------------------------------------

    def load_recent_chapters(self) -> List[RecentChapter]:
        if not self.recent_file.exists():
            return []
        try:
            with open(self.recent_file, 'r') as f:
                data = json.load(f)
            chapters = []
            for item in data:
                try:
                    chapters.append(RecentChapter(**item))
                except Exception:
                    continue
            chapters.sort(key=lambda r: (r.last_read or ""), reverse=True)
            deduped, seen = [], set()
            for c in chapters:
                if c.series not in seen:
                    deduped.append(c)
                    seen.add(c.series)
            return deduped[:10]
        except Exception:
            return []

    def save_recent_chapter(self, recent: RecentChapter):
        recents = self.load_recent_chapters()
        recents = [r for r in recents if r.series != recent.series]
        recents.insert(0, recent)
        recents.sort(key=lambda r: (r.last_read or ""), reverse=True)
        recents = recents[:10]
        try:
            self.recent_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.recent_file, 'w') as f:
                json.dump([r.model_dump() for r in recents], f, indent=2)
        except Exception as e:
            logger.error("Error saving recent chapters: %s", e)

    # ----- templates ------------------------------------------------------

    def get_reader_html(self) -> str:
        return self.reader_template

    def get_home_html(self) -> str:
        return self.home_template


def create_ripraven_router(downloads_dir: str | Path = "../data/ripraven/downloads") -> APIRouter:
    api = RipRavenAPI(downloads_dir=downloads_dir)
    setattr(api.router, "ripraven_api", api)
    return api.router
