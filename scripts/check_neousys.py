"""Record Neousys's public feed and newsroom HTTP statuses for the preview."""

import argparse
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests

from digestlib.newsrooms import NEOUSYS_RSS


ENGLISH = NEOUSYS_RSS.split('?')[0]
TAIWAN = 'https://www.neousys-tech.com/tw/news/press-room'
ENDPOINTS = (
    ('English RSS', NEOUSYS_RSS),
    ('English Atom', ENGLISH + '?format=feed&type=atom'),
    ('English press room', ENGLISH),
    ('Taiwan RSS', TAIWAN + '?format=feed&type=rss'),
    ('Taiwan press room', TAIWAN),
)


def probe(url):
    try:
        response = requests.get(url, timeout=12, allow_redirects=False,
                                headers={'User-Agent': 'AI-Daily-Digest/1.0 (newsroom preview)'})
    except requests.RequestException as error:
        return type(error).__name__, '—'
    if response.status_code == 200 and 'format=feed' in url:
        detail = f'{len(feedparser.parse(response.content).entries)} feed entries'
    else:
        detail = response.headers.get('Content-Type', '—').split(';', 1)[0]
    return f'HTTP {response.status_code}', detail


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    output = parser.parse_args().output
    checked = datetime.now(ZoneInfo('Asia/Taipei')).isoformat(timespec='seconds')
    lines = ['## Neousys reachability', '', f'Public GET requests at `{checked}`.', '',
             '| Endpoint | Result | Response |', '|---|---|---|']
    for label, url in ENDPOINTS:
        status, detail = probe(url)
        lines.append(f'| [{label}]({url}) | {status} | {detail} |')
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(output.read_text(encoding='utf-8'))


if __name__ == '__main__':
    main()
