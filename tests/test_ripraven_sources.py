import html
import json
import tempfile
import unittest
from pathlib import Path

import httpx

from ripraven.pattern_finder import parse_source_url
from ripraven.scraper import (
    MGEKO_HOME,
    RavenScraper,
    parse_asura_chapter_images,
    parse_asura_chapter_list,
    parse_mgeko_chapter_images,
    parse_mgeko_chapter_list,
)
from ripraven.tracking import TrackingState


def island(component: str, props: dict) -> str:
    return (f'<astro-island uid="x" component-url="/_astro/{component}.Ab12.js" '
            f'props="{html.escape(json.dumps(props))}" client="load"></astro-island>')


class SourceUrlTests(unittest.TestCase):
    def test_ravenscans_chapter_and_series(self):
        chapter = parse_source_url('https://ravenscans.org/city-of-sins-chapter-1-1/')
        series = parse_source_url('https://ravenscans.org/manga/city-of-sins/')
        self.assertEqual(chapter['chapter_num'], '1.1')
        self.assertIsNone(series['chapter_num'])
        for parsed in (chapter, series):
            self.assertEqual(parsed['series_name'], 'City_Of_Sins')
            self.assertEqual(parsed['series_url'], 'https://ravenscans.org/manga/city-of-sins/')

    def test_asura_chapter_and_series(self):
        base = 'https://asurascans.com/comics/damn-reincarnation-7de80a82'
        chapter = parse_source_url(base + '/chapter/1#resume')
        series = parse_source_url(base)
        self.assertEqual(chapter['chapter_num'], '1')
        self.assertIsNone(series['chapter_num'])
        for parsed in (chapter, series):
            self.assertEqual(parsed['series_slug'], 'damn-reincarnation')
            self.assertEqual(parsed['series_name'], 'Damn_Reincarnation')
            self.assertEqual(parsed['series_url'], base)

    def test_mgeko_series_and_all_chapters(self):
        base = 'https://www.mgeko.cc/manga/martial-arts-reigns-jello/'
        for url in (
            base,
            'https://mgeko.cc/manga/martial-arts-reigns-jello',
            base + 'all-chapters/',
        ):
            parsed = parse_source_url(url)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed['series_slug'], 'martial-arts-reigns-jello')
            self.assertEqual(parsed['series_name'], 'Martial_Arts_Reigns_Jello')
            self.assertEqual(parsed['series_url'], base)
            self.assertIsNone(parsed['chapter_num'])

    def test_other_urls_are_rejected(self):
        self.assertIsNone(parse_source_url('https://ravenscans.org/'))
        self.assertIsNone(parse_source_url('https://asurascans.com/browse'))
        self.assertIsNone(parse_source_url('https://www.mgeko.cc/'))
        self.assertIsNone(parse_source_url('https://example.com/manga/foo/'))


class AsuraPageTests(unittest.TestCase):
    def test_chapter_list(self):
        page = island('ChapterListReact', {'chapters': [1, [
            [0, {'number': [0, 2], 'slug': [0, 'chapter-2']}],
            [0, {'number': [0, 1.5], 'slug': [0, 'chapter-1-5']}],
        ]]})
        base = 'https://asurascans.com/comics/x-7de80a82'
        self.assertEqual(parse_asura_chapter_list(page, base), [
            {'number': '2', 'url': base + '/chapter/2'},
            {'number': '1.5', 'url': base + '/chapter/1.5'},
        ])

    def test_chapter_images(self):
        page = island('ChapterReader', {'isLocked': [0, False], 'pages': [1, [
            [0, {'url': [0, 'https://cdn.asurascans.com/a/1/001.webp?v=1'], 'width': [0, 760]}],
            [0, {'url': [0, 'https://cdn.asurascans.com/a/1/002.webp?v=1'], 'width': [0, 760]}],
        ]]})
        self.assertEqual(parse_asura_chapter_images(page), [
            'https://cdn.asurascans.com/a/1/001.webp?v=1',
            'https://cdn.asurascans.com/a/1/002.webp?v=1',
        ])

    def test_locked_chapter_raises(self):
        page = island('ChapterReader', {'isLocked': [0, True], 'pages': [1, []]})
        with self.assertRaisesRegex(RuntimeError, 'locked'):
            parse_asura_chapter_images(page)


class MgekoPageTests(unittest.TestCase):
    def test_chapter_list(self):
        page = '''
        <ul class="chapter-list">
          <li data-chapterno="4"><a href="/reader/en/foo-chapter-66-1-eng-li/"><strong class="chapter-title"> 66-1-eng-li </strong></a></li>
          <li data-chapterno="3"><a href="/reader/en/foo-chapter-17-fixed-eng-li/"><strong class="chapter-title"> 17.fixed-eng-li </strong></a></li>
          <li data-chapterno="2"><a href="/reader/en/foo-chapter-17-eng-li/"><strong class="chapter-title"> 17-eng-li </strong></a></li>
          <li data-chapterno="1"><a href="/reader/en/foo-chapter-01-eng-li/"><strong class="chapter-title"> 01-eng-li </strong></a></li>
          <li data-chapterno="0"><a href="/reader/en/foo-chapter-0-eng-li/"><strong class="chapter-title"> 0-eng-li </strong></a></li>
        </ul>
        '''
        self.assertEqual(parse_mgeko_chapter_list(page), [
            {'number': '66.1', 'url': 'https://www.mgeko.cc/reader/en/foo-chapter-66-1-eng-li/'},
            {'number': '17', 'url': 'https://www.mgeko.cc/reader/en/foo-chapter-17-fixed-eng-li/'},
            {'number': '1', 'url': 'https://www.mgeko.cc/reader/en/foo-chapter-01-eng-li/'},
            {'number': '0', 'url': 'https://www.mgeko.cc/reader/en/foo-chapter-0-eng-li/'},
        ])

    def test_chapter_images_skip_credits(self):
        page = '''
        <section id="chapter-reader">
          <img class="mgr-page" src="https://imgsrv5.com/sv2/comic/foo/chapter-1/0.jpg" alt="page 1">
          <img class="mgr-page" data-src="https://imgsrv5.com/sv2/comic/foo/chapter-1/1.jpg" alt="page 2">
          <img class="mgr-page" alt="Mgeko credits" src="https://imgsrv5.com/credits-mgeko.png">
        </section>
        '''
        self.assertEqual(parse_mgeko_chapter_images(page), [
            'https://imgsrv5.com/sv2/comic/foo/chapter-1/0.jpg',
            'https://imgsrv5.com/sv2/comic/foo/chapter-1/1.jpg',
        ])


class TrackingMigrationTests(unittest.IsolatedAsyncioTestCase):
    def test_tracking_load_preserves_non_ravenscans_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = {
                'martial-arts-reigns': {
                    'series_name': 'Martial_Arts_Reigns',
                    'series_slug': 'martial-arts-reigns',
                    'series_url': 'https://www.mgeko.cc/manga/martial-arts-reigns-jello/',
                    'source_url': 'https://www.mgeko.cc/manga/martial-arts-reigns-jello/',
                },
                'damn-reincarnation': {
                    'series_name': 'Damn_Reincarnation',
                    'series_slug': 'damn-reincarnation',
                    'series_url': 'https://asurascans.com/comics/damn-reincarnation-7de80a82',
                    'source_url': 'https://asurascans.com/comics/damn-reincarnation-7de80a82',
                },
                'legacy-raven': {
                    'series_name': 'Legacy_Raven',
                    'series_slug': 'legacy-raven',
                    'series_url': 'https://ravenscans.net/series/legacy-raven/',
                    'source_url': 'https://ravenscans.net/series/legacy-raven/chapter-1/',
                },
            }
            (Path(tmp) / 'tracking.json').write_text(json.dumps(data))
            state = TrackingState(tmp).list()
            self.assertEqual(
                state['martial-arts-reigns']['series_url'],
                'https://www.mgeko.cc/manga/martial-arts-reigns-jello/',
            )
            self.assertEqual(
                state['damn-reincarnation']['series_url'],
                'https://asurascans.com/comics/damn-reincarnation-7de80a82',
            )
            self.assertEqual(
                state['legacy-raven']['series_url'],
                'https://ravenscans.org/manga/legacy-raven/',
            )

    async def test_mgeko_external_cdn_gets_mgeko_referer(self):
        seen_referers = []

        def handler(request):
            seen_referers.append((str(request.url), request.headers.get('referer')))
            if request.url.host == 'www.mgeko.cc':
                return httpx.Response(
                    200,
                    text='<section id="chapter-reader"><img src="https://imgsrv5.com/a/0.jpg"></section>',
                    request=request,
                )
            return httpx.Response(200, content=b'img', request=request)

        scraper = RavenScraper()
        scraper._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                count = await scraper.fetch_chapter_pages(
                    'https://www.mgeko.cc/reader/en/foo-chapter-1-eng-li/',
                    Path(tmp) / 'chapter_1',
                )
                self.assertEqual(count, 1)
                self.assertEqual((Path(tmp) / 'chapter_1' / '0.jpg').read_bytes(), b'img')
        finally:
            await scraper.close()

        self.assertEqual(seen_referers, [
            ('https://www.mgeko.cc/reader/en/foo-chapter-1-eng-li/', MGEKO_HOME),
            ('https://imgsrv5.com/a/0.jpg', MGEKO_HOME),
        ])


class PerformanceHelperTests(unittest.TestCase):
    def test_series_json_cache_invalidates_on_update(self):
        from ripraven.web_reader import RipRavenAPI
        with tempfile.TemporaryDirectory() as tmp:
            downloads = Path(tmp) / 'downloads'
            ch1 = downloads / 'Demo_Series' / 'chapter_1'
            ch1.mkdir(parents=True)
            (ch1 / '0.jpg').write_bytes(b'x')
            (ch1 / 'completed').write_text('')

            api = RipRavenAPI(downloads_dir=downloads)
            raw1 = api.series_json_bytes()
            self.assertIs(raw1, api.series_json_bytes())
            self.assertEqual(json.loads(raw1)[0]['chapters'][0]['name'], 'chapter_1')

            ch0 = downloads / 'Demo_Series' / 'chapter_0'
            ch0.mkdir()
            (ch0 / '0.jpg').write_bytes(b'y')
            (ch0 / 'completed').write_text('')
            api.series_index.update_chapter('Demo_Series', 'chapter_0', ch0)

            raw2 = api.series_json_bytes()
            self.assertIsNot(raw1, raw2)
            self.assertEqual(
                [c['name'] for c in json.loads(raw2)[0]['chapters']],
                ['chapter_0', 'chapter_1'],
            )
            self.assertEqual(api._resolve_series_name('demo_series'), 'Demo_Series')
            imgs, has_text, is_complete = api._scan_chapter_files(ch0)
            self.assertEqual((imgs, has_text, is_complete), (['0.jpg'], False, True))


if __name__ == '__main__':
    unittest.main()
