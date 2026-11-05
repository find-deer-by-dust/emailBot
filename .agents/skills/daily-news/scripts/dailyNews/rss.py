from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import logging
import re

import feedparser

from .http import ApiError

log = logging.getLogger(__name__)


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style'}:
            self.hidden += 1
        elif not self.hidden:
            self.parts.append(' ')

    def handle_endtag(self, tag):
        if tag in {'script', 'style'}:
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden:
            self.parts.append(' ')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain_text(value):
    parser = _TextParser()
    parser.feed(value or '')
    parser.close()
    return re.sub(r'\s+', ' ', ''.join(parser.parts)).strip()


def entry_time(entry):
    # An old article does not become today's news just because it was edited.
    field = 'published' if 'published' in entry else 'updated'
    parsed = entry.get(field + '_parsed')
    if not parsed:
        return None, field
    try:
        return datetime(*parsed[:6], tzinfo=timezone.utc), field
    except (TypeError, ValueError, OverflowError):
        return None, field


class RSSClient:
    def __init__(self, settings, http):
        self.settings, self.http = settings, http

    def fetch(self, now):
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError('RSS 时间窗口必须包含时区')
        end = now.astimezone(timezone.utc)
        start = end - timedelta(hours=24)
        metadata = {'window_start': start.isoformat(), 'window_end': end.isoformat(), 'sources': []}
        texts, seen = [], set()
        for index, url in enumerate(self.settings.rss_urls, 1):
            try:
                source_texts, source, keys = self._fetch_source(url, index, start, end, seen)
            except Exception as exc:
                # Never echo exception text: request URLs or response content may contain tokens.
                error = 'RSS 网络或 HTTP 请求失败' if isinstance(exc, ApiError) else 'RSS 格式无效或解析失败'
                source = {'source_url': url, 'title': f'RSS {index}', 'status': 'failed',
                          'total_entries': 0, 'accepted_entries': 0, 'skipped_entries': 0,
                          'items': [], 'error': error}
                log.warning('RSS 来源 %s 不可用：%s；继续获取其他来源', index, error)
            else:
                texts.extend(source_texts)
                seen.update(keys)
            metadata['sources'].append(source)
        return texts, metadata

    def _fetch_source(self, url, index, start, end, seen):
        raw = self.http.get(url)
        # Supply the XML media type with our synthetic base-URI header;
        # otherwise feedparser treats that header-only mapping as non-XML.
        feed = feedparser.parse(raw, response_headers={
            'content-location': url, 'content-type': 'application/xml'})
        if not feed.get('version') or feed.get('bozo'):
            raise ValueError('RSS 格式无效')
        title = plain_text(feed.feed.get('title', '')) or f'RSS {index}'
        source = {'source_url': url, 'title': title, 'status': 'ok', 'total_entries': len(feed.entries),
                  'accepted_entries': 0, 'skipped_entries': 0, 'items': []}
        texts, keys = [], set()
        for entry in feed.entries:
            published, field = entry_time(entry)
            if published is None or not start <= published <= end:
                continue
            headline = plain_text(entry.get('title', ''))
            text = ' '.join(plain_text(part.get('value', '')) for part in entry.get('content', []))
            text = text.strip() or plain_text(entry.get('summary', ''))
            if not headline and not text:
                continue
            link = entry.get('link', '')
            key = ('url', link) if link else (url, entry.get('id') or headline or text)
            if key in seen or key in keys:
                continue
            keys.add(key)
            item = {'title': headline, 'text': text, 'url': link,
                    'published_at': published.isoformat(), 'time_field': field}
            source['items'].append(item)
            lines = [f'[RSS · {title}] {headline}', f'时间：{published.isoformat()}', text]
            if link:
                lines.append(f'原文：{link}')
            texts.append('\n'.join(line for line in lines if line))
        source['accepted_entries'] = len(source['items'])
        source['skipped_entries'] = source['total_entries'] - source['accepted_entries']
        return texts, source, keys
