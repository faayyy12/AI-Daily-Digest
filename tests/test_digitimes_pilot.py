import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from scripts import digitimes_pilot as pilot


def test_restricted_fallback_uses_the_same_tavily_date_filters(monkeypatch):
    sent = []

    def post(url, headers, body, timeout):
        sent.append(body)
        return {'results': []}

    monkeypatch.setattr(pilot.monitor, '_post_json', post)
    cutoff = datetime.fromisoformat('2026-12-11T21:14:11+08:00')
    response = pilot.search_fallback(cutoff, 'test-key', 'a feed failed')
    assert response['returned'] == 0 and 'failed' not in response
    assert sent == [{
        'query': pilot.FALLBACK_QUERY, 'include_domains': ['digitimes.com.tw'],
        'search_depth': 'basic', 'start_date': '2026-12-11', 'max_results': pilot.monitor.RESULTS_PER_QUERY,
        'include_published_date': True, 'filter_by_published_date': False,
    }]


def test_official_feed_retains_coverage_and_detects_thin_and_older_entries(monkeypatch):
    date = datetime.fromisoformat
    url = next(iter(pilot.FEEDS.values()))
    good = 'Taiwanese supplier Formosa Edge launched the FE-420 industrial computer for on-device inspection.'
    items = [
        ('visible', 'Sun, 13 Dec 2026 16:00:00 +0800', good),
        ('thin', 'Sun, 13 Dec 2026 16:00:00 +0800', 'Headline only'),
        ('older', 'Thu, 10 Dec 2026 16:00:00 +0800', good),
    ]
    xml = '<rss version="2.0"><channel><title>DIGITIMES</title>' + ''.join(
        f'<item><title>{name}</title><link>https://www.digitimes.com.tw/{name}</link>'
        f'<pubDate>{stamp}</pubDate><description>{excerpt}</description></item>'
        for name, stamp, excerpt in items
    ) + '</channel></rss>'
    monkeypatch.setattr(pilot.requests, 'get', lambda *_a, **_kw: SimpleNamespace(status_code=200, content=xml.encode()))
    feed = pilot.read_feed(url, date('2026-12-11T21:14:11+08:00'), date('2026-12-14T21:14:11+08:00'))
    assert feed['http_status'] == 200 and feed['entries'] == 3
    assert feed['outside_window'] == 1 and feed['thin'] == 1
    candidate, = feed['results']
    assert candidate['title'] == 'visible' and candidate['content'] == good
    assert date(candidate['published_date']) == date('2026-12-13T16:00:00+08:00')


@pytest.mark.parametrize('feed_mode, fallback_expected', [
    ('unavailable', True),
    ('insufficient evidence', True),
    ('empty window', False),
])
def test_digitimes_pilot_reuses_baseline_and_bounds_fallback(tmp_path, monkeypatch, feed_mode, fallback_expected):
    monitor = pilot.monitor
    monkeypatch.setenv('TAVILY_API_KEY', 'test-key')
    monkeypatch.setattr(monitor.models, 'GEMINI_API_KEY', 'test-key')
    searches = []
    base = {'url': 'https://example.com/report', 'title': 'Baseline', 'content': 'An existing story.'}
    feed_item = {'url': 'https://www.digitimes.com.tw/news/feed', 'title': 'Feed', 'content': 'A saved feed excerpt.'}
    fallback_item = dict(feed_item, url='https://www.digitimes.com.tw/news/fallback')

    def search(query, cutoff, key, *, include_domains=None):
        searches.append((query, cutoff, include_domains))
        if include_domains:
            return [fallback_item, dict(fallback_item, url='https://unrelated.example/news')]
        return [base]

    def feed(url, cutoff, as_of):
        row = {'url': url, 'http_status': 200, 'entries': 0, 'outside_window': 0,
               'undated': 0, 'thin': 0, 'invalid': 0, 'results': [], 'errors': []}
        if feed_mode == 'unavailable' and url.endswith('130_3.xml'):
            return dict(row, http_status=404, failed='Feed returned HTTP 404')
        if feed_mode != 'empty window':
            return dict(row, entries=1, results=[feed_item])
        return row

    def post(url, headers, body, timeout):
        payload = json.loads(body['contents'][0]['parts'][0]['text'])
        rows = [{'article_id': r['article_id'], 'reason': 'The excerpt lacks a qualifying event.',
                 'verdict': 'insufficient_evidence' if r['source'].endswith('digitimes.com.tw') else 'irrelevant'}
                for r in payload['articles']]
        return {'candidates': [{'content': {'parts': [{'text': json.dumps({'verdicts': rows})}]}}],
                'usageMetadata': {'totalTokenCount': 14}}

    monkeypatch.setattr(monitor, '_search', search)
    monkeypatch.setattr(monitor, 'fetch_newsroom', lambda *_: ([], []))
    monkeypatch.setattr(monitor, '_post_json', post)
    monkeypatch.setattr(pilot, 'read_feed', feed)

    assert pilot.run(tmp_path) == 0
    assert len(searches) == 2 + int(fallback_expected)
    assert len({cutoff for _, cutoff, _ in searches}) == 1
    if fallback_expected:
        assert searches[-1][0::2] == (pilot.FALLBACK_QUERY, [pilot.DOMAIN])
    folder, = (path for path in tmp_path.iterdir() if path.is_dir())
    sources = json.loads((folder / 'digitimes-sources.json').read_text(encoding='utf-8'))
    assert bool(sources['fallback']) is fallback_expected
    expected_variant = 'with-digitimes-fallback' if feed_mode == 'insufficient evidence' else 'with-digitimes'
    assert sources['variant'] == expected_variant
    audits = [json.loads((folder / mode / 'verdicts.json').read_text(encoding='utf-8'))
              for mode in ('baseline', expected_variant)]
    assert audits[0]['articles'][0] == audits[1]['articles'][0]
    assert len(audits[1]['articles']) == (3 if fallback_expected else 1)
    assert all(row['source'] != 'unrelated.example' for row in audits[1]['articles'])
    if feed_mode == 'unavailable':
        assert 'HTTP 404' in (tmp_path / 'report.md').read_text(encoding='utf-8')
