"""Official sources for the opt-in Taiwan monitor preview."""

import re
from datetime import datetime, timedelta
from urllib.parse import unquote, urljoin, urlsplit

import feedparser
import requests

from digestlib.feeds import _clean_text, parse_entry_time


NEOUSYS_RSS = 'https://www.neousys-tech.com/en/news/press-room?format=feed&type=rss'
NAMED_DATE = r'[A-Za-z]{3,9}\s+\d{1,2},\s+\d{4}'
LISTINGS = {
    'EdgeCortix': (
        'https://www.edgecortix.com/en/press-releases',
        rf'<p[^>]*>\s*(?P<date>{NAMED_DATE})\s*</p>\s*<h3[^>]*>\s*<a[^>]*href="(?P<url>/en/[^\"]+)',
        '<main',
    ),
    'Advantech': (
        'https://www.advantech.com/zh-tw/resources/type/news',
        r'<a\b[^>]*href="(?P<url>/zh-tw/resources/news/[^\"]+)"[^>]*class="ui-card__link"[^>]*>'
        r'.*?<span class="item__date">\s*(?P<date>\d{1,2}/\d{1,2}/\d{4})\s*</span>',
        'class="ui-article__body"',
    ),
    'IEI': (
        'https://www.ieiworld.com/tw/news/list.php',
        rf'<a\b[^>]*href=[\'\"](?P<url>[^\'\"]+/news/con_show\.php\?[^\'\"]+)[\'\"][^>]*class=[\'\"]abs-link'
        rf'.*?class=[\'\"]news-date-box[\'\"][^>]*>.*?<p>\s*(?P<date>{NAMED_DATE})\s*</p>',
        'class="news-content ',
    ),
}
NEWSROOMS = ('Neousys', *LISTINGS)
FETCH_TIMEOUT = 12
PARAGRAPH = re.compile(r'<p\b[^>]*>(.*?)</p>', re.IGNORECASE | re.DOTALL)
HEADLINE = re.compile(r'<h1\b[^>]*>(.*?)</h1>', re.IGNORECASE | re.DOTALL)

# Manually verified, first-party reports that describe an already completed event.
# A page timestamp alone supplies no evidence of completion.
REVIEWED_EVENT_COMPLETIONS = {
    ('www.advantech.com', '/zh-tw/resources/news/雲科攜手研華打造智慧邊緣ai實驗室，每年培育逾200人次人才'): {
        'article_clause': '國立雲林科技大學與研華共建「智慧邊緣運算AI實驗室」，12月11日揭牌，預計',
        'summary_subject': re.compile(r'\b(?:lab|laboratory)\b|實驗室', re.IGNORECASE),
        'source_url': 'https://csie.yuntech.edu.tw/index.php/newsclass/2024-03-27-07-06-58/item/1313-ai-200',
        'reported_at': '2026-12-11T16:47+08:00',
        'evidence': 'YunTech reported that the jointly built lab held its unveiling on December 11.',
    },
}


def reviewed_event_completion(article, cutoff):
    """Return first-party evidence that the cited event was complete before the cutoff."""
    parts = urlsplit(article['link'])
    report = REVIEWED_EVENT_COMPLETIONS.get((parts.hostname, unquote(parts.path)))
    if parts.scheme != 'https' or report is None:
        return None
    passage = ''.join(article['evidence'].split())
    if report['article_clause'] not in passage or not report['summary_subject'].search(article['summary']):
        return None
    reported_at = datetime.fromisoformat(report['reported_at'])
    # The reviewed source shows time to the minute. Allow that entire minute.
    if reported_at.utcoffset() is None or reported_at + timedelta(minutes=1) > cutoff:
        return None
    return {field: report[field] for field in ('source_url', 'reported_at', 'evidence')}


def _get(url):
    host = urlsplit(url).hostname
    for _ in range(3):
        try:
            response = requests.get(url, timeout=FETCH_TIMEOUT, allow_redirects=False,
                                    headers={'User-Agent': 'AI-Daily-Digest/1.0 (newsroom preview)'})
        except requests.RequestException as error:
            raise ValueError(f'Newsroom request failed ({type(error).__name__})') from None
        if response.status_code == 200:
            return response
        if not response.is_redirect:
            raise ValueError(f'Newsroom returned HTTP {response.status_code}')
        url = _publisher_link(url, response.headers.get('Location', ''))
        if urlsplit(url).hostname != host:
            raise ValueError('Newsroom redirected outside its publisher host')
    raise ValueError('Too many newsroom redirects')


def _publisher_link(base, link):
    url = urljoin(base, link)
    parts = urlsplit(url)
    if not link or parts.scheme != 'https' or parts.hostname != urlsplit(base).hostname or parts.username is not None:
        raise ValueError('Expected an HTTPS article URL on the newsroom host')
    return url


def _published_day(label):
    for pattern in ('%B %d, %Y', '%b %d, %Y', '%m/%d/%Y'):
        try:
            return datetime.strptime(label, pattern).date()
        except ValueError:
            continue
    raise ValueError('Unrecognized newsroom publication date')


def _entries(source, cutoff, as_of):
    if source == 'Neousys':
        feed = feedparser.parse(_get(NEOUSYS_RSS).content)
        if not feed.entries:
            raise ValueError('Neousys RSS returned no entries')
        for entry in feed.entries:
            published = parse_entry_time(entry)
            if published is None or cutoff.date() <= published.astimezone(as_of.tzinfo).date() <= as_of.date():
                # The feed repeats a time of day across publication dates. Keep day precision.
                day = published.astimezone(as_of.tzinfo).date().isoformat() if published else None
                yield (_publisher_link(NEOUSYS_RSS, entry.get('link', '')), day,
                       _clean_text(entry.get('title')), _clean_text(entry.get('summary')), 'itemprop="articleBody"')
        return

    listing, pattern, marker = LISTINGS[source]
    matches = list(re.finditer(pattern, _get(listing).text, re.DOTALL))
    if not matches:
        raise ValueError('Newsroom listing returned no dated article links')
    seen = set()
    for match in matches:
        day = _published_day(match['date'])
        if cutoff.date() <= day <= as_of.date() and match['url'] not in seen:
            seen.add(match['url'])
            yield _publisher_link(listing, match['url']), day.isoformat(), '', '', marker


def fetch_newsroom(source, cutoff, as_of, excerpt_chars):
    """Return monitor-shaped results and per-article failures for one source."""
    results, failures = [], []
    for url, day, title, summary, marker in _entries(source, cutoff, as_of):
        try:
            article = _get(url)
            before, matched, body = article.text.partition(marker)
            headline = HEADLINE.search(before if source == 'Neousys' else article.text)
            parts = []
            if matched:
                for paragraph in PARAGRAPH.finditer(body):
                    if text := _clean_text(paragraph[1]):
                        parts.append(text)
                        if sum(map(len, parts)) >= excerpt_chars:
                            break
            text = ' '.join(parts)
            title = title or (_clean_text(headline[1]) if headline else '')
            if not title or not text:
                raise ValueError('Newsroom page is missing its article title or body')
            url = article.url
        except ValueError as error:
            failures.append({'link': url, 'message': str(error)})
            if not title or not summary:
                continue
            text = summary
        results.append({'url': url, 'title': title, 'published_date': day, 'content': text})
    return results, failures
