"""Compare the existing newsroom preview with an opt-in DIGITIMES source."""

import argparse
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import feedparser
import requests

from digestlib.feeds import _clean_text, parse_entry_time
from scripts.newsroom_pilot import capture, monitor, preview_config, replay, write


FEEDS = {
    'DIGITIMES 物聯科技．智慧製造': 'https://www.digitimes.com.tw/tech/rss/xml/xmlrss_10_50.xml',
    'DIGITIMES 儀器設備／IPC': 'https://www.digitimes.com.tw/tech/rss/xml/xmlrss_130_3.xml',
}
DOMAIN = 'digitimes.com.tw'
FALLBACK = 'DIGITIMES via Tavily'
FALLBACK_QUERY = '台灣 邊緣 AI 工業電腦 IPC 新品發表 合作 導入'
MIN_EXCERPT_CHARS = 60


def official_article(url):
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        return (parts.scheme == 'https' and parts.username is None
                and (host == DOMAIN or host.endswith('.' + DOMAIN)))
    except ValueError:
        return False


def read_feed(url, cutoff, as_of):
    result = {'url': url, 'http_status': None, 'entries': 0, 'outside_window': 0,
              'undated': 0, 'thin': 0, 'invalid': 0, 'results': [], 'errors': []}
    try:
        response = requests.get(url, timeout=15, allow_redirects=False,
                                headers={'User-Agent': 'AI-Daily-Digest/1.0 (newsroom preview)'})
    except requests.RequestException as error:
        return dict(result, failed=f'Feed request failed ({type(error).__name__})')
    result['http_status'] = response.status_code
    if response.status_code != 200:
        return dict(result, failed=f'Feed returned HTTP {response.status_code}')
    feed = feedparser.parse(response.content)
    if not feed.get('version', '').startswith('rss') or (feed.get('bozo') and not feed.entries):
        return dict(result, failed='Response did not contain a usable RSS feed')
    result['entries'] = len(feed.entries)
    for entry in feed.entries:
        published = parse_entry_time(entry)
        if published is not None and not cutoff <= published <= as_of:
            result['outside_window'] += 1
            continue
        result['undated'] += published is None
        link = entry.get('link', '')
        title = _clean_text(entry.get('title'))
        if not title or not official_article(link):
            result['invalid'] += 1
            continue
        excerpt = _clean_text(entry.get('summary'))
        if len(excerpt) < MIN_EXCERPT_CHARS or excerpt == title:
            result['thin'] += 1
            continue
        result['results'].append({'title': title, 'url': link, 'content': excerpt,
                                  'published_date': published.isoformat() if published else None})
    return result


def search_fallback(cutoff, key, reason):
    result = {'query': FALLBACK_QUERY, 'domain': DOMAIN, 'reason': reason,
              'results': [], 'errors': [], 'returned': 0}
    try:
        raw = monitor._search(FALLBACK_QUERY, cutoff, key, include_domains=[DOMAIN])
        if not isinstance(raw, list):
            raise ValueError('Missing or malformed Tavily results')
    except ValueError as error:
        return dict(result, failed=str(error))
    result['returned'] = len(raw)
    result['results'] = [row for row in raw if isinstance(row, dict) and official_article(row.get('url', ''))]
    result['invalid'] = len(raw) - len(result['results'])
    return result


def summarize(output, folder, snapshot, feeds, fallback, baseline, variant, augmented, rss_only):
    def link_for(label, filename):
        return f'[{filename}]({folder.name}/{label}/{filename})'

    lines = [
        '# DIGITIMES newsroom comparison', '',
        f"Taipei window `{snapshot['cutoff']}` to `{snapshot['as_of']}`. "
        f"Both variants use `{baseline['model']}` and one shared capture of Tavily and the existing newsrooms.", '',
        '| Variant | Outcome | Candidates | Included | Gemini requests | Total tokens | Files |',
        '|---|---|---:|---:|---:|---:|---|',
    ]
    for label, audit in (('baseline', baseline), (variant, augmented)):
        details = audit['daily_pilot']
        usage = details['token_usage']
        total = sum(row['totalTokenCount'] for row in usage) if all(row and 'totalTokenCount' in row for row in usage) else 'unavailable'
        lines.append(f"| {label} | {audit['outcome']} | {len(audit['articles'])} | {audit['counts']['included']} | "
                     f"{details['classification_requests']} | {total} | {link_for(label, 'preview.html')} · "
                     f"{link_for(label, 'verdicts.json')} |")
    if rss_only is not None:
        lines.extend(['', 'The RSS-only attempt supplied too little evidence for Gemini to classify its unique candidates. '
                      f"{link_for('with-digitimes', 'verdicts.json')} · {link_for('with-digitimes', 'preview.html')}"])
    lines.extend(['', '## DIGITIMES source availability', '',
                  '| Feed | Result | Entries | Outside page lookback | Undated | Thin / invalid | Sent to candidate filters |',
                  '|---|---|---:|---:|---:|---:|---:|'])
    for name, row in feeds.items():
        status = row.get('failed', 'HTTP 200')
        lines.append(f"| [{name}]({row['url']}) | {status} | {row['entries']} | {row['outside_window']} | "
                     f"{row['undated']} | {row['thin']} / {row['invalid']} | {len(row['results'])} |")
    if fallback is not None:
        status = fallback.get('failed', f"{fallback['returned']} returned and {len(fallback['results'])} on the official domain")
        lines.extend(['', f"One Tavily search restricted to `{DOMAIN}` ran because {fallback['reason']}. Result was {status}."])
    else:
        lines.extend(['', 'Both feeds supplied usable excerpts or had no items in the window. The Tavily fallback was skipped.'])
    attempted = set(feeds) | {FALLBACK}
    skipped = [row for row in augmented['skipped'] if row['query'] in attempted]
    additions = [row for row in augmented['articles'] if row['query'] in attempted]
    lines.extend(['', '## Candidate changes', '',
                  f"{len(additions)} new article URLs reached classification. "
                  f"{sum(row['reason'] == 'duplicate' for row in skipped)} duplicate URLs and "
                  f"{sum(row['reason'] == 'outside_lookback' for row in skipped)} out-of-window page dates were skipped. "
                  'Event timing and equivalent coverage across URLs require source review.', '',
                  '| Added candidate | Retrieval | Verdict | Freshness | Included |',
                  '|---|---|---|---|---|'])
    for row in additions:
        title = row['title'].replace('|', '/')
        lines.append(f"| [{title}]({row['link']}) | {row['query']} | {row['verdict'] or 'unclassified'} | "
                     f"{row['freshness']} | {'Yes' if row['included'] else 'No'} |")
    errors = [row for row in augmented['errors'] if row['stage'] in ('search', 'newsroom')]
    if errors:
        lines.extend(['', '## Source errors', '', *(f"- {row['query']} · {row['message']}" for row in errors)])
    (output / 'report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def run(output):
    key = (os.getenv('TAVILY_API_KEY') or '').strip()
    if not key or not (monitor.models.GEMINI_API_KEY or '').strip():
        raise SystemExit('TAVILY_API_KEY and GEMINI_API_KEY are required')
    config = preview_config()
    as_of = datetime.now(ZoneInfo('Asia/Taipei'))
    snapshot = capture(config, as_of)
    cutoff = datetime.fromisoformat(snapshot['cutoff'])
    folder = output / as_of.strftime('%Y-%m-%dT%H%M%S.%f')
    write(folder / 'capture.json', snapshot)
    write(folder / 'topic.json', config['topic'])
    with ThreadPoolExecutor(max_workers=len(FEEDS)) as executor:
        results = executor.map(lambda url: read_feed(url, cutoff, as_of), FEEDS.values())
        feeds = dict(zip(FEEDS, results))

    fallback = None
    if any('failed' in row or row['thin'] or row['invalid'] for row in feeds.values()):
        fallback = search_fallback(cutoff, key, 'a feed failed or returned unusable entries in the window')

    def with_sources():
        extra = dict(feeds)
        if fallback is not None:
            extra[FALLBACK] = fallback
        return dict(snapshot, newsrooms=dict(snapshot['newsrooms'], **extra))

    baseline = replay(config, snapshot, folder, 'baseline', True)
    variant = 'with-digitimes'
    augmented = replay(config, with_sources(), folder, variant, True)
    rss_only = None
    feed_candidates = [row for row in augmented['articles'] if row['query'] in feeds]
    if fallback is None and feed_candidates and all(row['verdict'] == 'insufficient_evidence' for row in feed_candidates):
        rss_only = augmented
        fallback = search_fallback(cutoff, key, 'Gemini found insufficient evidence in every unique RSS candidate')
        variant = 'with-digitimes-fallback'
        augmented = replay(config, with_sources(), folder, variant, True)

    assert baseline['as_of'] == augmented['as_of'] == snapshot['as_of']
    assert baseline['daily_pilot']['cutoff'] == augmented['daily_pilot']['cutoff'] == snapshot['cutoff']
    assert baseline['model'] == augmented['model'] == config['model']
    assert baseline['searches'] == augmented['searches']
    assert baseline['daily_pilot']['shared_inputs'] == augmented['daily_pilot']['shared_inputs']
    fields = ('article_id', 'link', 'title', 'published', 'excerpt')
    added_sources = set(feeds) | {FALLBACK}
    shared = [row for row in augmented['articles'] if row['query'] not in added_sources]
    assert [tuple(row[field] for field in fields) for row in baseline['articles']] == [
        tuple(row[field] for field in fields) for row in shared
    ]
    write(folder / 'digitimes-sources.json', {'feeds': feeds, 'fallback': fallback, 'variant': variant})
    summarize(output, folder, snapshot, feeds, fallback, baseline, variant, augmented, rss_only)
    return int(any(audit['outcome'] == 'Failed' for audit in (baseline, augmented)))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    raise SystemExit(run(parser.parse_args().output))
