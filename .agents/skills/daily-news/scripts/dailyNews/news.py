import re
import logging
from datetime import datetime, timezone

from .rss import RSSClient

log = logging.getLogger(__name__)


class _NewsAPIError(RuntimeError):
    """A validation error with a message that contains no response content."""


class NewsClient:
    def __init__(self, settings, http):
        self.settings, self.http = settings, http

    def fetch(self, day):
        # Use one cutoff for every configured feed, including slow requests.
        now = datetime.now(timezone.utc) if self.settings.rss_urls else None
        metadata = {'date': day, 'items': [], 'weiyu': '', 'source_url': self.settings.news_url}
        errors = []
        try:
            api_items, weiyu = self._fetch_api(day)
            metadata['items'].extend(api_items)
            metadata['weiyu'] = weiyu
        except Exception as exc:
            if not self.settings.rss_urls:
                raise
            error = str(exc) if isinstance(exc, _NewsAPIError) else '新闻 API 网络或响应错误'
            errors.append({'source': 'news_api', 'source_url': self.settings.news_url, 'error': error})
            log.warning('新闻 API 不可用：%s；继续获取其他来源', error)
        if self.settings.rss_urls:
            rss_items, metadata['rss'] = RSSClient(self.settings, self.http).fetch(now)
            metadata['items'].extend(rss_items)
            errors.extend({'source': 'rss', 'source_url': source['source_url'], 'error': source['error']}
                          for source in metadata['rss']['sources'] if source.get('status') == 'failed')
        if not metadata['items']:
            raise RuntimeError('所有新闻来源均无可用新闻；保留已存新闻')
        if errors:
            metadata['source_errors'] = errors
        return '\n'.join(metadata['items']), metadata

    def _fetch_api(self, day):
        if not self.settings.news_key:
            raise _NewsAPIError('未配置 NEWS_API_KEY')
        result = self.http.post(self.settings.news_url,
                                {'token': self.settings.news_key, 'format': 'json'})
        if result.get('code') != 200:
            raise _NewsAPIError('新闻 API 业务错误')
        data = result.get('data', {})
        if not isinstance(data, dict):
            raise _NewsAPIError('新闻 API 返回的数据格式无效')
        if data.get('date') != day:
            raise _NewsAPIError('新闻日期不匹配，已跳过该来源')
        items = data.get('news')
        if not isinstance(items, list) or not items or not all(isinstance(i, str) and i.strip() for i in items):
            raise _NewsAPIError('新闻 API 返回的新闻列表为空或格式无效')
        # A bare ASCII dot may be a decimal point, so require whitespace after it.
        cleaned = [re.sub(r'^\d{1,2}[、．]\s*|^\d{1,2}\.\s+', '', item).strip() for item in items]
        cleaned = [item for item in cleaned if item]
        if not cleaned:
            raise _NewsAPIError('新闻 API 返回的新闻列表为空或格式无效')
        return cleaned, data.get('weiyu', '')
