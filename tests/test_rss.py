from dataclasses import replace
from datetime import datetime, timezone
from email.utils import format_datetime
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from xml.sax.saxutils import escape

import requests

sys_path = Path(__file__).resolve().parents[1] / '.agents/skills/daily-news/scripts'
import sys
sys.path.insert(0, str(sys_path))

from dailyNews.http import ApiError, JsonHTTP
from dailyNews.news import NewsClient
from dailyNews.rss import RSSClient
from dailyNews.settings import Settings
from dailyNews.store import Store
from dailyNews.workflow import context, fetch


NOW = datetime(2026, 11, 5, 0, 30, tzinfo=timezone.utc)
WINDOW_START = '2026-11-04T00:30:00+00:00'


def settings_for(rss_urls=()):
    return Settings(
        db_path=Path('/tmp/rss-test.db'), report_dir=Path('/tmp/rss-reports'),
        timezone='Asia/Shanghai', news_url='https://news.invalid/api', news_key='test-key',
        email_address='bot@example.com', email_password='password',
        recipients=('reader@example.com',), smtp_host='smtp.invalid', smtp_port=25,
        smtp_security='starttls', rss_urls=tuple(rss_urls),
    )


def atom_feed(title, entries):
    body = []
    for entry in entries:
        fields = [f'<title>{escape(entry["title"])}</title>']
        if entry.get('id'):
            fields.append(f'<id>{escape(entry["id"])}</id>')
        if entry.get('url'):
            fields.append(f'<link rel="alternate" href="{escape(entry["url"])}"/>')
        if 'published' in entry:
            fields.append(f'<published>{escape(entry["published"])}</published>')
        if 'updated' in entry:
            fields.append(f'<updated>{escape(entry["updated"])}</updated>')
        if 'content' in entry:
            fields.append(f'<content type="html">{escape(entry["content"])}</content>')
        if 'summary' in entry:
            fields.append(f'<summary type="html">{escape(entry["summary"])}</summary>')
        body.append('<entry>' + ''.join(fields) + '</entry>')
    return ('<?xml version="1.0" encoding="utf-8"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom">'
            f'<title>{escape(title)}</title>' + ''.join(body) + '</feed>').encode()


def rss2_feed(title, entries):
    body = []
    for entry in entries:
        fields = [f'<title>{escape(entry["title"])}</title>']
        if entry.get('url'):
            fields.append(f'<link>{escape(entry["url"])}</link>')
        if 'published' in entry:
            instant = datetime.fromisoformat(entry['published'].replace('Z', '+00:00'))
            fields.append(f'<pubDate>{format_datetime(instant)}</pubDate>')
        if 'content' in entry:
            fields.append(f'<description>{escape(entry["content"])}</description>')
        body.append('<item>' + ''.join(fields) + '</item>')
    xml = ('<?xml version="1.0" encoding="utf-8"?>'
           '<rss version="2.0"><channel>'
           f'<title>{escape(title)}</title>' + ''.join(body) +
           '</channel></rss>')
    return xml.encode()


class SettingsRSSTests(unittest.TestCase):
    def test_rss_urls_default_empty_and_blank_value_stays_empty(self):
        with tempfile.TemporaryDirectory() as temp:
            env_file = Path(temp) / '.env'
            env_file.write_text('', encoding='utf-8')
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(Settings.load(env_file).rss_urls, ())
            with patch.dict(os.environ, {'RSS_URLS': ' , \n  '}, clear=True):
                self.assertEqual(Settings.load(env_file).rss_urls, ())

    def test_rss_urls_accept_commas_and_whitespace_and_deduplicate(self):
        with tempfile.TemporaryDirectory() as temp:
            env_file = Path(temp) / '.env'
            env_file.write_text('', encoding='utf-8')
            with patch.dict(os.environ, {'RSS_URLS':
                    ' https://one.invalid/feed,https://two.invalid/rss\nhttps://one.invalid/feed  '}, clear=True):
                settings = Settings.load(env_file)
        self.assertEqual(settings.rss_urls,
                         ('https://one.invalid/feed', 'https://two.invalid/rss'))

    def test_rss_urls_environment_value_overrides_env_file(self):
        with tempfile.TemporaryDirectory() as temp:
            env_file = Path(temp) / '.env'
            env_file.write_text('RSS_URLS=https://file.invalid/feed\n', encoding='utf-8')
            with patch.dict(os.environ, {'RSS_URLS': 'https://environment.invalid/rss'}, clear=True):
                settings = Settings.load(env_file)
        self.assertEqual(settings.rss_urls, ('https://environment.invalid/rss',))

    def test_rss_urls_reject_non_http_urls_without_echoing_them(self):
        secret_url = 'file:///private/secret-feed.xml'
        with tempfile.TemporaryDirectory() as temp:
            env_file = Path(temp) / '.env'
            env_file.write_text('', encoding='utf-8')
            with patch.dict(os.environ, {'RSS_URLS': secret_url}, clear=True):
                with self.assertRaises(ValueError) as caught:
                    Settings.load(env_file)
        self.assertNotIn(secret_url, str(caught.exception))


class JsonHTTPGetTests(unittest.TestCase):
    def test_get_returns_raw_bytes_and_uses_configured_timeout(self):
        http = JsonHTTP(retries=2, timeout=17)
        response = MagicMock(status_code=200, content=b'<rss/>')
        http.session.get = MagicMock(return_value=response)

        result = http.get('https://feed.invalid/rss')

        self.assertEqual(result, b'<rss/>')
        http.session.get.assert_called_once()
        args, kwargs = http.session.get.call_args
        self.assertEqual(args, ('https://feed.invalid/rss',))
        self.assertEqual(kwargs['timeout'], (15, 17))

    def test_get_retries_and_hides_url_after_failure(self):
        url = 'https://user:password@feed.invalid/private?token=secret'
        http = JsonHTTP(retries=2, timeout=3)
        http.session.get = MagicMock(side_effect=requests.Timeout('timed out'))
        with patch('dailyNews.http.time.sleep'):
            with self.assertRaises(ApiError) as caught:
                http.get(url)
        self.assertEqual(http.session.get.call_count, 2)
        self.assertNotIn(url, str(caught.exception))
        self.assertNotIn('secret', str(caught.exception))

    def test_get_retries_status_failures_and_hides_token_url(self):
        url = 'https://feed.invalid/rss?token=private-token'
        response = MagicMock(status_code=503)
        response.raise_for_status.side_effect = requests.HTTPError(url)
        http = JsonHTTP(retries=2, timeout=3)
        http.session.get = MagicMock(return_value=response)
        with patch('dailyNews.http.time.sleep'):
            with self.assertRaises(ApiError) as caught:
                http.get(url)
        self.assertEqual(http.session.get.call_count, 2)
        self.assertNotIn(url, str(caught.exception))
        self.assertNotIn('private-token', str(caught.exception))


class RSSClientTests(unittest.TestCase):
    def make_client(self, feeds, urls=None):
        urls = tuple(urls or feeds.keys())
        settings = settings_for(urls)
        http = MagicMock()
        def get(url):
            result = feeds[url]
            if isinstance(result, BaseException):
                raise result
            return result
        http.get.side_effect = get
        return RSSClient(settings, http), http

    def test_atom_window_is_inclusive_utc_and_prefers_published(self):
        url = 'https://feed.invalid/atom'
        entries = [
            {'title': 'lower-bound', 'url': 'https://news.invalid/lower',
             'published': '2026-11-04T05:30:00+05:00'},
            {'title': 'upper-bound', 'url': 'https://news.invalid/upper',
             'published': '2026-11-04T19:30:00-05:00'},
            {'title': 'too-old', 'url': 'https://news.invalid/old',
             'published': '2026-11-04T00:29:59Z'},
            {'title': 'future', 'url': 'https://news.invalid/future',
             'published': '2026-11-05T00:30:01Z'},
            {'title': 'old-published-new-updated', 'url': 'https://news.invalid/old-updated',
             'published': '2026-11-03T22:00:00Z', 'updated': '2026-11-04T23:00:00Z'},
            {'title': 'bad-published-new-updated', 'url': 'https://news.invalid/bad-updated',
             'published': 'not a date', 'updated': '2026-11-04T23:00:00Z'},
            {'title': 'updated-fallback', 'url': 'https://news.invalid/fallback',
             'updated': '2026-11-04T00:30:00-04:00'},
            {'title': 'no-time', 'url': 'https://news.invalid/no-time'},
        ]
        client, _ = self.make_client({url: atom_feed('Boundary Feed', entries)})

        text_items, metadata = client.fetch(NOW)

        source = metadata['sources'][0]
        self.assertEqual((source['title'], source['total_entries'],
                          source['accepted_entries'], source['skipped_entries']),
                         ('Boundary Feed', 8, 3, 5))
        items = {item['title']: item for item in source['items']}
        self.assertEqual(set(items), {'lower-bound', 'upper-bound', 'updated-fallback'})
        self.assertEqual(items['lower-bound']['published_at'], WINDOW_START)
        self.assertEqual(items['upper-bound']['published_at'], '2026-11-05T00:30:00+00:00')
        self.assertEqual(items['updated-fallback']['time_field'], 'updated')
        self.assertEqual(items['updated-fallback']['published_at'], '2026-11-04T04:30:00+00:00')
        self.assertTrue(all(isinstance(item, str) for item in text_items))

    def test_content_is_plain_text_and_summary_is_fallback(self):
        url = 'https://feed.invalid/body'
        entries = [
            {'title': 'content-item', 'url': 'https://news.invalid/content',
             'published': '2026-11-04T22:00:00Z',
             'content': '<p>Hello <b>world</b> &amp; friends</p><script>steal()</script>'
                        '<style>.hidden{display:none}</style>'},
            {'title': 'summary-item', 'url': 'https://news.invalid/summary',
             'published': '2026-11-04T22:01:00Z',
             'summary': '<div>Summary <i>text</i></div><script>bad()</script>'},
        ]
        client, _ = self.make_client({url: atom_feed('Body Feed', entries)})

        _, metadata = client.fetch(NOW)

        items = {item['title']: item for item in metadata['sources'][0]['items']}
        self.assertIn('Hello world & friends', items['content-item']['text'])
        self.assertNotIn('steal()', items['content-item']['text'])
        self.assertNotIn('.hidden', items['content-item']['text'])
        self.assertIn('Summary text', items['summary-item']['text'])
        self.assertNotIn('bad()', items['summary-item']['text'])

    def test_rss2_feed_is_parsed(self):
        url = 'https://feed.invalid/rss'
        client, _ = self.make_client({url: rss2_feed('RSS 2 Feed', [
            {'title': 'RSS story', 'url': 'https://news.invalid/rss-story',
             'published': '2026-11-04T23:00:00Z', 'content': '<p>RSS body</p>'},
        ])})

        _, metadata = client.fetch(NOW)

        self.assertEqual(metadata['sources'][0]['title'], 'RSS 2 Feed')
        self.assertEqual(metadata['sources'][0]['items'][0]['title'], 'RSS story')

    def test_rdf_feed_is_parsed(self):
        url = 'https://feed.invalid/rdf'
        payload = b'''<?xml version="1.0"?>
        <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
          xmlns="http://purl.org/rss/1.0/">
          <channel rdf:about="https://feed.invalid/rdf"><title>RDF Feed</title>
            <items><rdf:Seq><rdf:li rdf:resource="https://news.invalid/rdf-story"/></rdf:Seq></items>
          </channel>
          <item rdf:about="https://news.invalid/rdf-story"><title>RDF story</title>
            <link>https://news.invalid/rdf-story</link>
            <dc:date xmlns:dc="http://purl.org/dc/elements/1.1/">2026-11-04T23:00:00Z</dc:date>
            <description>RDF body</description></item>
        </rdf:RDF>'''
        client, _ = self.make_client({url: payload})

        _, metadata = client.fetch(NOW)

        self.assertEqual(metadata['sources'][0]['title'], 'RDF Feed')
        self.assertEqual(metadata['sources'][0]['items'][0]['title'], 'RDF story')

    def test_cross_source_url_duplicates_only_count_when_inserted(self):
        first, second = 'https://feed.invalid/first', 'https://feed.invalid/second'
        feeds = {
            first: atom_feed('First', [
                {'title': 'Shared story', 'url': 'https://news.invalid/shared',
                 'published': '2026-11-04T23:00:00Z'},
            ]),
            second: atom_feed('Second', [
                {'title': 'Same story duplicate', 'url': 'https://news.invalid/shared',
                 'published': '2026-11-04T23:30:00Z'},
                {'title': 'Unique second story', 'url': 'https://news.invalid/unique',
                 'published': '2026-11-04T23:45:00Z'},
            ]),
        }
        client, http = self.make_client(feeds)

        text_items, metadata = client.fetch(NOW)

        self.assertEqual(http.get.call_count, 2)
        self.assertEqual([s['accepted_entries'] for s in metadata['sources']], [1, 1])
        self.assertEqual([s['skipped_entries'] for s in metadata['sources']], [0, 1])
        self.assertEqual(sum(s['accepted_entries'] for s in metadata['sources']), len(text_items))
        self.assertEqual(len({item['url'] for source in metadata['sources']
                              for item in source['items']}), 2)

    def test_empty_time_window_is_success_and_invalid_feed_is_recorded(self):
        url = 'https://feed.invalid/empty'
        client, _ = self.make_client({url: atom_feed('No fresh items', [
            {'title': 'Too old', 'url': 'https://news.invalid/old',
             'published': '2026-11-03T23:00:00Z'},
        ])})
        items, metadata = client.fetch(NOW)
        self.assertEqual(items, [])
        self.assertEqual(metadata['sources'][0]['accepted_entries'], 0)
        self.assertEqual(metadata['sources'][0]['status'], 'ok')
        self.assertEqual(metadata['window_start'], WINDOW_START)
        self.assertEqual(metadata['window_end'], '2026-11-05T00:30:00+00:00')

        broken_client, _ = self.make_client({url: b'not an RSS or Atom document'})
        broken_items, broken_metadata = broken_client.fetch(NOW)
        source = broken_metadata['sources'][0]
        self.assertEqual(broken_items, [])
        self.assertEqual(source['status'], 'failed')
        self.assertEqual(source['source_url'], url)
        self.assertEqual(source['title'], 'RSS 1')
        self.assertEqual((source['total_entries'], source['accepted_entries'],
                          source['skipped_entries'], source['items']), (0, 0, 0, []))
        self.assertTrue(source['error'])

    def test_http_failure_is_recorded_without_echoing_exception_url_or_token(self):
        url = 'https://feed.invalid/private?token=secret'
        http = MagicMock()
        http.get.side_effect = ApiError(f'connection failed for {url}')
        client = RSSClient(settings_for((url,)), http)
        items, metadata = client.fetch(NOW)
        self.assertEqual(items, [])
        source = metadata['sources'][0]
        self.assertEqual(source['status'], 'failed')
        self.assertNotIn('secret', source['error'])
        self.assertNotIn(url, source['error'])

    def test_failed_rss_source_does_not_prevent_later_sources(self):
        first, broken, last = ('https://feed.invalid/first', 'https://feed.invalid/broken',
                               'https://feed.invalid/last')
        feeds = {
            first: atom_feed('First Feed', [
                {'title': 'First story', 'url': 'https://news.invalid/first',
                 'published': '2026-11-04T23:00:00Z'},
            ]),
            broken: ApiError(f'transport failed for {broken}?token=private'),
            last: rss2_feed('Last Feed', [
                {'title': 'Last story', 'url': 'https://news.invalid/last',
                 'published': '2026-11-04T23:30:00Z'},
            ]),
        }
        client, http = self.make_client(feeds, (first, broken, last))

        text_items, metadata = client.fetch(NOW)

        self.assertEqual(http.get.call_count, 3)
        self.assertEqual([source['status'] for source in metadata['sources']],
                         ['ok', 'failed', 'ok'])
        self.assertEqual([source['source_url'] for source in metadata['sources']],
                         [first, broken, last])
        self.assertIn('First story', '\n'.join(text_items))
        self.assertIn('Last story', '\n'.join(text_items))
        self.assertNotIn('private', metadata['sources'][1]['error'])

    def test_failed_sources_all_return_empty_text_and_metadata(self):
        urls = ('https://feed.invalid/first?token=secret', 'https://feed.invalid/second')
        client, http = self.make_client({urls[0]: ApiError(f'failed {urls[0]}'),
                                         urls[1]: b'broken XML'}, urls)

        text_items, metadata = client.fetch(NOW)

        self.assertEqual(text_items, [])
        self.assertEqual(http.get.call_count, 2)
        self.assertEqual([source['status'] for source in metadata['sources']], ['failed', 'failed'])
        self.assertTrue(all(source['error'] for source in metadata['sources']))
        self.assertNotIn('secret', metadata['sources'][0]['error'])


class NewsClientRSSTests(unittest.TestCase):
    def test_unconfigured_rss_keeps_the_existing_api_result_shape(self):
        settings = settings_for()
        http = MagicMock()
        http.post.return_value = {'code': 200, 'data': {
            'date': '2026-11-05', 'news': ['1、API story', '2. API follow-up'], 'weiyu': '寄语'}}

        news, metadata = NewsClient(settings, http).fetch('2026-11-05')

        self.assertEqual(news, 'API story\nAPI follow-up')
        self.assertEqual(metadata, {'date': '2026-11-05', 'items': ['API story', 'API follow-up'],
                                    'weiyu': '寄语', 'source_url': settings.news_url})

    def test_configured_rss_uses_fixed_utc_now_and_merges_text_and_metadata(self):
        settings = settings_for(('https://feed.invalid/atom',))
        http = MagicMock()
        http.post.return_value = {'code': 200, 'data': {
            'date': '2026-11-05', 'news': ['API story'], 'weiyu': ''}}
        rss = MagicMock()
        rss.fetch.return_value = (['RSS story — RSS body'], {
            'window_start': WINDOW_START, 'window_end': '2026-11-05T00:30:00+00:00', 'sources': []})

        class FrozenDateTime:
            @staticmethod
            def now(tz=None):
                if tz is not None:
                    self.assertEqual(tz, timezone.utc)
                return NOW

        with patch('dailyNews.news.RSSClient', return_value=rss):
            with patch('dailyNews.news.datetime', FrozenDateTime):
                news, metadata = NewsClient(settings, http).fetch('2026-11-05')

        rss.fetch.assert_called_once_with(NOW)
        self.assertIn('API story', news)
        self.assertIn('RSS story — RSS body', news)
        self.assertIn('RSS story — RSS body', metadata['items'])
        self.assertIn('rss', metadata)

    def test_api_date_mismatch_is_recorded_and_rss_is_still_used(self):
        settings = settings_for(('https://feed.invalid/atom',))
        http = MagicMock()
        http.post.return_value = {'code': 200, 'data': {'date': '2026-11-04', 'news': ['API story']}}
        rss = MagicMock()
        rss.fetch.return_value = (['RSS fallback story'], {
            'window_start': WINDOW_START, 'window_end': '2026-11-05T00:30:00+00:00',
            'sources': [{'source_url': settings.rss_urls[0], 'status': 'ok'}]})

        class FrozenDateTime:
            @staticmethod
            def now(tz=None):
                return NOW

        with patch('dailyNews.news.RSSClient', return_value=rss):
            with patch('dailyNews.news.datetime', FrozenDateTime):
                news, metadata = NewsClient(settings, http).fetch('2026-11-05')
        rss.fetch.assert_called_once_with(NOW)
        self.assertNotIn('API story', news)
        self.assertIn('RSS fallback story', news)
        self.assertEqual(metadata['source_errors'][0]['source'], 'news_api')
        self.assertEqual(metadata['source_errors'][0]['source_url'], settings.news_url)
        self.assertIn('rss', metadata)

    def test_api_error_is_recorded_and_rss_can_supply_news(self):
        settings = settings_for(('https://feed.invalid/atom',))
        http = MagicMock()
        http.post.side_effect = ApiError('API failed with token=do-not-copy')
        http.get.return_value = atom_feed('Fallback Feed', [
            {'title': 'RSS-only story', 'url': 'https://news.invalid/rss-only',
             'published': '2026-11-04T23:00:00Z'},
        ])

        class FrozenDateTime:
            @staticmethod
            def now(tz=None):
                return NOW

        with patch('dailyNews.news.datetime', FrozenDateTime):
            news, metadata = NewsClient(settings, http).fetch('2026-11-05')

        self.assertIn('RSS-only story', news)
        self.assertEqual(metadata['source_errors'][0]['source'], 'news_api')
        self.assertEqual(metadata['source_errors'][0]['source_url'], settings.news_url)
        self.assertNotIn('do-not-copy', metadata['source_errors'][0]['error'])
        self.assertEqual(metadata['rss']['sources'][0]['status'], 'ok')

    def test_all_rss_failures_still_keep_successful_api_news(self):
        urls = ('https://feed.invalid/broken?token=private', 'https://feed.invalid/invalid')
        settings = settings_for(urls)
        http = MagicMock()
        http.post.return_value = {'code': 200, 'data': {
            'date': '2026-11-05', 'news': ['API remains usable'], 'weiyu': ''}}
        http.get.side_effect = [ApiError('network unavailable token=private'), b'broken XML']

        class FrozenDateTime:
            @staticmethod
            def now(tz=None):
                return NOW

        with patch('dailyNews.news.datetime', FrozenDateTime):
            news, metadata = NewsClient(settings, http).fetch('2026-11-05')

        self.assertIn('API remains usable', news)
        self.assertEqual([source['status'] for source in metadata['rss']['sources']],
                         ['failed', 'failed'])
        self.assertEqual([error['source'] for error in metadata['source_errors']], ['rss', 'rss'])
        self.assertEqual([error['source_url'] for error in metadata['source_errors']], list(urls))
        self.assertNotIn('private', metadata['source_errors'][0]['error'])

    def test_api_errors_without_rss_keep_the_original_exception_types(self):
        settings = settings_for()
        http = MagicMock()
        http.post.side_effect = ApiError('API unavailable')
        with self.assertRaises(ApiError):
            NewsClient(settings, http).fetch('2026-11-05')

        http.post.side_effect = None
        http.post.return_value = {'code': 200, 'data': {'date': '2026-11-04', 'news': ['API story']}}
        with self.assertRaisesRegex(RuntimeError, '新闻日期不匹配'):
            NewsClient(settings, http).fetch('2026-11-05')


class WorkflowRSSCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.day = '2026-11-05'
        self.settings = replace(settings_for(('https://feed.invalid/atom',)),
                                 db_path=self.root / 'news.db',
                                 report_dir=self.root / 'reports')
        self.store = Store(self.settings.db_path)
        self.addCleanup(self.store.close)
        self.store.save_news(self.day, 'previously saved news', {'source': 'before-refresh'})

    def test_configured_rss_cache_does_not_revisit_news_sources(self):
        with patch('dailyNews.workflow.today', return_value=self.day):
            with patch('dailyNews.workflow.NewsClient') as news_client:
                result = fetch(self.settings)
        self.assertTrue(result['cached'])
        self.assertEqual(result['news'], 'previously saved news')
        news_client.assert_not_called()

    def test_fetch_merges_real_rss_results_and_persists_metadata_for_history(self):
        first_url = 'https://feed.invalid/first'
        broken_url = 'https://feed.invalid/broken?token=should-not-leak'
        last_url = 'https://feed.invalid/last'
        settings = replace(self.settings, rss_urls=(first_url, broken_url, last_url))
        first_payload = atom_feed('Integrated Feed', [
            {'title': 'Integrated RSS story', 'url': 'https://news.invalid/integrated',
             'published': '2026-11-04T23:00:00Z', 'content': '<p>RSS detail</p>'},
        ])
        last_payload = rss2_feed('Last Feed', [
            {'title': 'Later RSS story', 'url': 'https://news.invalid/later',
             'published': '2026-11-04T23:30:00Z'},
        ])
        http = MagicMock()
        http.post.return_value = {'code': 200, 'data': {
            'date': self.day, 'news': ['1、API story'], 'weiyu': ''}}
        payloads = {first_url: first_payload, broken_url: ApiError(
            f'failed request {broken_url}'), last_url: last_payload}
        def get(url):
            payload = payloads[url]
            if isinstance(payload, BaseException):
                raise payload
            return payload
        http.get.side_effect = get
        self.store.conn.execute('DELETE FROM reports WHERE date=?', (self.day,))
        self.store.conn.commit()

        class FrozenDateTime:
            @staticmethod
            def now(tz=None):
                return NOW

        with patch('dailyNews.news.datetime', FrozenDateTime):
            with patch('dailyNews.workflow.today', return_value=self.day):
                with patch('dailyNews.workflow.JsonHTTP', return_value=http):
                    result = fetch(settings, self.day)

        self.assertFalse(result['cached'])
        self.assertIn('API story', result['news'])
        self.assertIn('Integrated RSS story', result['news'])
        self.assertIn('Later RSS story', result['news'])
        self.assertEqual(result['news_metadata']['items'][0], 'API story')
        self.assertTrue(any('Integrated RSS story' in item
                            for item in result['news_metadata']['items']))
        sources = result['news_metadata']['rss']['sources']
        self.assertEqual([source['status'] for source in sources], ['ok', 'failed', 'ok'])
        self.assertEqual([source['source_url'] for source in sources],
                         [first_url, broken_url, last_url])
        self.assertNotIn('should-not-leak', sources[1]['error'])
        rss_errors = [error for error in result['news_metadata']['source_errors']
                      if error['source'] == 'rss']
        self.assertEqual(len(rss_errors), 1)
        self.assertEqual(rss_errors[0]['source_url'], broken_url)
        self.assertEqual([call.args[0] for call in http.get.call_args_list],
                         [first_url, broken_url, last_url])

        later = context(self.store, '2026-11-06', 1, history_detail='full')
        self.assertEqual(later['history'][0]['news'], result['news'])
        self.assertEqual(later['history'][0]['news_metadata'], result['news_metadata'])

    def test_rss_only_refresh_without_any_usable_source_preserves_saved_news(self):
        original = self.store.get(self.day)
        settings = replace(self.settings, news_key='')
        http = MagicMock()
        http.get.return_value = b'not an RSS or Atom document'

        class FrozenDateTime:
            @staticmethod
            def now(tz=None):
                return NOW

        with patch('dailyNews.news.datetime', FrozenDateTime):
            with patch('dailyNews.workflow.today', return_value=self.day):
                with patch('dailyNews.workflow.JsonHTTP', return_value=http):
                    with self.assertRaises(RuntimeError):
                        fetch(settings, self.day, refresh=True)
        http.post.assert_not_called()
        after = self.store.get(self.day)
        self.assertEqual(after['news'], original['news'])
        self.assertEqual(after['news_metadata'], original['news_metadata'])

    def test_rss_only_configuration_skips_api_and_uses_rss(self):
        feed_url = self.settings.rss_urls[0]
        settings = replace(self.settings, news_key='')
        http = MagicMock()
        http.get.return_value = atom_feed('RSS only', [
            {'title': 'Routed by RSS', 'url': 'https://news.invalid/rss-only',
             'published': '2026-11-04T23:00:00Z'},
        ])
        self.store.conn.execute('DELETE FROM reports WHERE date=?', (self.day,))
        self.store.conn.commit()

        class FrozenDateTime:
            @staticmethod
            def now(tz=None):
                return NOW

        with patch('dailyNews.news.datetime', FrozenDateTime):
            with patch('dailyNews.workflow.today', return_value=self.day):
                with patch('dailyNews.workflow.JsonHTTP', return_value=http):
                    result = fetch(settings, self.day)

        http.post.assert_not_called()
        http.get.assert_called_once_with(feed_url)
        self.assertIn('Routed by RSS', result['news'])
        self.assertEqual(result['news_metadata']['source_errors'][0]['source'], 'news_api')
        self.assertEqual(result['news_metadata']['source_errors'][0]['source_url'], settings.news_url)
        self.assertEqual(result['news_metadata']['source_errors'][0]['error'], '未配置 NEWS_API_KEY')

    def test_missing_api_key_without_rss_still_fails_validation(self):
        settings = replace(self.settings, news_key='', rss_urls=())
        self.store.conn.execute('DELETE FROM reports WHERE date=?', (self.day,))
        self.store.conn.commit()
        with patch('dailyNews.workflow.today', return_value=self.day):
            with patch('dailyNews.workflow.JsonHTTP') as http_class:
                with self.assertRaisesRegex(ValueError, 'NEWS_API_KEY'):
                    fetch(settings, self.day)
        http_class.assert_not_called()


if __name__ == '__main__':
    unittest.main()
