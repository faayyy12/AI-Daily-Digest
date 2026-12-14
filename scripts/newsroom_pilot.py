"""Capture one Taipei day's inputs and produce two local monitor previews."""

import argparse
import hashlib
import html
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
DAILY = ROOT / 'monitor-output' / 'newsroom-pilot' / 'daily'
sys.path.insert(0, str(ROOT))

from digestlib import monitor
from scripts.newsroom_report import summarize


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def sha256_json(value):
    normalized = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()


def preview_config():
    return {
        'topic': monitor._load_topic(ROOT / 'monitor-topic.json'),
        'model': monitor.DEFAULT_MODEL,
        'code_sha256': {name: hashlib.sha256((ROOT / 'digestlib' / name).read_bytes()).hexdigest()
                        for name in ('monitor.py', 'newsrooms.py', 'models.py')},
    }


def capture(config, as_of):
    key = (os.getenv('TAVILY_API_KEY') or '').strip()
    if not key:
        raise SystemExit('Missing TAVILY_API_KEY')
    cutoff = as_of - timedelta(hours=config['topic']['lookback_hours'])

    def fetch(job):
        group, name = job
        try:
            if group == 'tavily':
                results = monitor._search(name, cutoff, key)
                if not isinstance(results, list):
                    raise ValueError('Missing or malformed Tavily results')
                return group, name, {'results': results, 'errors': []}
            results, errors = monitor.fetch_newsroom(name, cutoff, as_of, monitor.EXCERPT_CHARS)
            return group, name, {'results': results, 'errors': errors}
        except ValueError as error:
            return group, name, {'failed': str(error), 'results': [], 'errors': []}

    jobs = ([('tavily', query) for query in config['topic']['queries']]
            + [('newsrooms', name) for name in monitor.NEWSROOMS])
    snapshot = {'as_of': as_of.isoformat(), 'cutoff': cutoff.isoformat(),
                'tavily': {}, 'newsrooms': {}}
    with ThreadPoolExecutor(max_workers=6) as executor:
        for group, name, result in executor.map(fetch, jobs):
            snapshot[group][name] = result
    return snapshot


def replay(config, snapshot, folder, label, newsrooms):
    output = folder / label
    audit_path = output / 'verdicts.json'
    if audit_path.is_file() and (output / 'preview.html').is_file():
        existing = read(audit_path)
        if 'daily_pilot' in existing:
            return existing
    as_of = datetime.fromisoformat(snapshot['as_of'])
    cutoff = datetime.fromisoformat(snapshot['cutoff'])
    model = config['model']
    usage = []
    requests = []
    calls = []
    post = monitor._post_json
    classify = monitor._classify

    class ReplayClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return as_of.astimezone(tz)

    def saved_tavily(query, actual_cutoff, _):
        assert actual_cutoff == cutoff
        row = snapshot['tavily'][query]
        if row.get('failed'):
            raise ValueError(row['failed'])
        return row['results']

    def saved_newsroom(name, actual_cutoff, actual_as_of, _):
        assert (actual_cutoff, actual_as_of) == (cutoff, as_of)
        row = snapshot['newsrooms'][name]
        if row.get('failed'):
            raise ValueError(row['failed'])
        return row['results'], row['errors']

    def gemini_only(url, headers, body, timeout):
        endpoint = urlsplit(url)
        assert endpoint.scheme == 'https' and endpoint.netloc == 'generativelanguage.googleapis.com'
        assert endpoint.path == f'/v1beta/models/{model}:generateContent'
        assert body['systemInstruction']['parts'][0]['text'] == monitor.SYSTEM
        assert body['generationConfig']['responseSchema'] == monitor.VERDICT_SCHEMA
        payload = json.loads(body['contents'][0]['parts'][0]['text'])
        assert {key: payload[key] for key in ('topic', 'include', 'exclude')} == {
            'topic': config['topic']['name'], 'include': config['topic']['include'], 'exclude': config['topic']['exclude'],
        }
        requests.append(endpoint.path)
        usage.append(None)
        result = post(url, headers, body, timeout)
        metadata = result.get('usageMetadata')
        if isinstance(metadata, dict):
            fields = ('promptTokenCount', 'candidatesTokenCount', 'thoughtsTokenCount',
                      'cachedContentTokenCount', 'totalTokenCount')
            usage[-1] = {field: metadata[field] for field in fields if type(metadata.get(field)) is int} or None
        return result

    def record(topic, articles, requested_model, **kwargs):
        assert model == requested_model
        entry = {'article_ids': [row['article_id'] for row in articles]}
        calls.append(entry)
        try:
            entry['response'] = classify(topic, articles, requested_model, **kwargs)
        except ValueError as error:
            entry['error'] = str(error)
            raise
        return entry['response']

    with (
        patch.dict(os.environ, {'TAVILY_API_KEY': 'saved-search', 'MONITOR_GEMINI_MODEL': model}),
        patch.object(monitor, 'datetime', ReplayClock),
        patch.object(monitor, '_search', saved_tavily),
        patch.object(monitor, 'NEWSROOMS', tuple(snapshot['newsrooms'])),
        patch.object(monitor, 'fetch_newsroom', saved_newsroom),
        patch.object(monitor, '_post_json', gemini_only),
        patch.object(monitor, '_classify', record),
    ):
        monitor.preview(folder / 'topic.json', output_dir=output, newsrooms=newsrooms)
    audit = read(audit_path)
    audit['daily_pilot'] = {
        'cutoff': snapshot['cutoff'],
        'classification_requests': len(requests),
        'token_usage': usage,
        'calls': calls,
        'shared_inputs': {
            'tavily_capture_sha256': sha256_json(snapshot['tavily']),
            'baseline_newsrooms_sha256': sha256_json({name: snapshot['newsrooms'][name] for name in monitor.NEWSROOMS}),
            'topic_sha256': sha256_json(config['topic']),
            'system_prompt_sha256': sha256_json(monitor.SYSTEM),
            'response_schema_sha256': sha256_json(monitor.VERDICT_SCHEMA),
            'monitor_code_sha256': config['code_sha256']['monitor.py'],
        },
    }
    write(audit_path, audit)
    preview_path = output / 'preview.html'
    preview = preview_path.read_text(encoding='utf-8')
    assert preview.count('<article>') == audit['counts']['included']
    note = f'<p>Daily newsroom pilot · {html.escape(label)} · <a href="verdicts.json">Verdicts</a></p>'
    preview_path.write_text(preview.replace('</header>', f'{note}</header>', 1), encoding='utf-8')
    return audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date', type=date.fromisoformat, help='Run only on this Taipei calendar date')
    parser.add_argument('--output-dir', type=Path, default=DAILY, help='Directory for captures, previews, and report')
    parser.add_argument('--report-only', action='store_true', help='Refresh the cumulative report without network calls')
    args = parser.parse_args()
    output = args.output_dir.resolve()
    if args.report_only:
        summarize(output)
        return
    now = datetime.now(ZoneInfo('Asia/Taipei'))
    if args.date is not None and now.date() != args.date:
        raise SystemExit(f'Taipei date is {now.date()}. No inputs captured for {args.date}.')
    if not (monitor.models.GEMINI_API_KEY or '').strip():
        raise SystemExit('Missing GEMINI_API_KEY')

    current_config = preview_config()
    series_config = output / 'series.json'
    if series_config.exists():
        config = read(series_config)
        if config['code_sha256'] != current_config['code_sha256']:
            raise SystemExit('The pilot code changed since window 1. The saved three-window comparison requires the same prompt and filters.')
    else:
        config = current_config
        write(series_config, config)
    folder = output / now.date().isoformat()
    captured = folder / 'capture.json'
    if not captured.exists():
        write(captured, capture(config, now))
    snapshot = read(captured)
    write(folder / 'topic.json', config['topic'])
    baseline = replay(config, snapshot, folder, 'tavily-only', False)
    augmented = replay(config, snapshot, folder, 'tavily-plus-newsrooms', True)
    assert baseline['model'] == augmented['model'] == config['model']
    assert baseline['as_of'] == augmented['as_of'] == snapshot['as_of']
    assert baseline['searches'] == augmented['searches']
    shared = ('article_id', 'link', 'title', 'published', 'excerpt')
    assert [tuple(row[field] for field in shared) for row in baseline['articles']] == [
        tuple(row[field] for field in shared) for row in augmented['articles'] if row.get('retrieval') != 'newsroom']
    summarize(output)
    return int(any(audit['outcome'] == 'Failed' for audit in (baseline, augmented)))


if __name__ == '__main__':
    raise SystemExit(main())
