"""Score saved daily previews against a source-verified event registry."""

import json
from datetime import datetime

from digestlib.monitor import _article_id


STAGE_NAMES = ('tavily-only', 'tavily-plus-newsrooms')


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def article_key(url):
    return _article_id(url)[0]


def window_status(event, cutoff, as_of):
    start = datetime.fromisoformat(event['earliest'])
    end = datetime.fromisoformat(event['latest'])
    if end < cutoff:
        return 'verified old'
    if start > as_of:
        return 'verified future'
    if cutoff <= start and end <= as_of:
        return 'verified in window'
    return 'ambiguous'


def summarize(root):
    registry = root / 'events.json'
    review = read(registry) if registry.is_file() else {'events': {}}
    follow_up = read(root / 'review.json') if (root / 'review.json').is_file() else {}
    events = review['events']
    known_links = {article_key(url): event_id for event_id, event in events.items() for url in event['urls']}
    nonqualifying = {article_key(url) for url in review.get('reviewed_nonqualifying_urls', [])}
    prior_newsroom_events, any_add, any_included, tavily_events = set(), set(), set(), set()
    outside_events, off_topic, misses = set(), set(), set()
    older_cutoff_cases, older_cutoff_included = 0, 0
    report = ['# Daily newsroom preview pilot', '']
    if registry.is_file():
        report.extend(['Verified counts use the local review registry. URLs for equivalent coverage share one event ID. '
                       'Per-window additions exclude events found by Tavily in that window. '
                       'The cumulative net count excludes events found by Tavily in any completed paired window.', ''])
    else:
        report.extend(['Event timing, cross-URL duplicates, and verdict accuracy are pending manual source review. '
                       'The previews show Gemini’s decisions, and each review list contains the saved excerpts.', ''])
    summary = []
    for folder in sorted(root.iterdir()):
        if not (folder / 'capture.json').is_file() or not all(
            (folder / stage / name).is_file() for stage in STAGE_NAMES for name in ('preview.html', 'verdicts.json')
        ):
            continue
        snapshot = read(folder / 'capture.json')
        baseline, augmented = (read(folder / stage / 'verdicts.json') for stage in STAGE_NAMES)
        if not all('daily_pilot' in audit for audit in (baseline, augmented)):
            continue
        cutoff = datetime.fromisoformat(snapshot['cutoff'])
        as_of = datetime.fromisoformat(snapshot['as_of'])
        statuses = {key: window_status(event, cutoff, as_of) for key, event in events.items()}

        def grouped(rows):
            by_event = {}
            for row in rows:
                if event_id := known_links.get(row['article_id']):
                    by_event.setdefault(event_id, []).append(row)
            return by_event

        only = grouped(baseline['articles'])
        plus = grouped(augmented['articles'])
        newsroom_rows = [row for row in augmented['articles'] if row.get('retrieval') == 'newsroom']
        official = grouped(newsroom_rows)
        duplicate_urls = [row for row in augmented['skipped'] if row['reason'] == 'duplicate']
        cross_url = set(official) & set(only)
        equivalent_urls = sum(len(rows) - 1 for rows in plus.values())
        repeated = set(official) & prior_newsroom_events
        added = {key for key in official if key not in only and statuses[key] == 'verified in window'}
        included = {key for key in added if any(row['included'] for row in official[key])}
        tavily_events.update(only)
        any_add.update(added)
        any_included.update(included)
        prior_newsroom_events.update(official)

        old_by_stage, off_topic_by_stage, missed_by_stage = {}, {}, {}
        for label, by_event, audit in zip(STAGE_NAMES, (only, plus), (baseline, augmented)):
            old_by_stage[label] = sorted(event_id for event_id, rows in by_event.items()
                if statuses[event_id] in ('verified old', 'verified future') and any(row['included'] for row in rows))
            missed_by_stage[label] = sorted(event_id for event_id, rows in by_event.items()
                if statuses[event_id] == 'verified in window' and all(row['verdict'] != 'relevant' for row in rows))
            off_topic_by_stage[label] = sorted(row['link'] for row in audit['articles']
                                               if row['included'] and row['article_id'] in nonqualifying)
            outside_events.update(old_by_stage[label])
            off_topic.update(off_topic_by_stage[label])
            misses.update(missed_by_stage[label])

        cutoff_day = cutoff.date().isoformat()
        cutoff_cases = {event_id: rows for event_id, rows in official.items() if statuses[event_id] == 'verified old'
                        and any(cutoff_day in (row['published'], row.get('event_date')) for row in rows)}
        cutoff_admitted = sorted(event_id for event_id, rows in cutoff_cases.items()
                                 if any(row['included'] and row['freshness'] == 'unknown' for row in rows))
        older_cutoff_cases += len(cutoff_cases)
        older_cutoff_included += len(cutoff_admitted)

        source_failures = [{"source": name, "message": row['failed']}
                           for group in ('tavily', 'newsrooms') for name, row in snapshot[group].items() if 'failed' in row]
        source_failures.extend(dict(error, source=name) for name, row in snapshot['newsrooms'].items()
                               for error in row['errors'])
        pending = [dict(link=row['link'], title=row['title'], excerpt=row['excerpt'], published=row['published'],
                        verdict=row['verdict'], included=row['included'], source=row.get('retrieval', 'tavily'))
                   for row in augmented['articles'] if row['article_id'] not in known_links and row['article_id'] not in nonqualifying]
        (folder / 'review-needed.json').write_text(json.dumps(pending, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        window = {'date': folder.name, 'cutoff': snapshot['cutoff'], 'as_of': snapshot['as_of'],
                  'verified_additions': sorted(added), 'included_additions': sorted(included),
                  'same_url_duplicates': len(duplicate_urls),
                  'newsroom_same_url_duplicates': sum(row.get('retrieval') == 'newsroom' for row in duplicate_urls),
                  'cross_url_tavily_duplicates': sorted(cross_url), 'equivalent_event_urls': equivalent_urls,
                  'repeated_newsroom_events': sorted(repeated),
                  'verified_out_of_window_inclusions': old_by_stage,
                  'verified_off_topic_inclusions': off_topic_by_stage, 'gemini_misses': missed_by_stage,
                  'verified_old_cutoff_day_candidates': sorted(cutoff_cases),
                  'old_cutoff_day_candidates_included_as_unknown': cutoff_admitted,
                  'source_failures': source_failures, 'pending_review': len(pending), 'variants': {}}
        report.extend([f'## {folder.name}', '',
                       f"Taipei window `{snapshot['cutoff']}` to `{snapshot['as_of']}`. "
                       f"Both variants used `{baseline['model']}`.",
                       '', '| Variant | Outcome | Candidates | Included | Gemini requests | Provider total tokens |',
                       '|---|---|---:|---:|---:|---:|'])
        for label, audit in zip(STAGE_NAMES, (baseline, augmented)):
            details = audit['daily_pilot']
            tokens = [row['totalTokenCount'] for row in details['token_usage'] if row and 'totalTokenCount' in row]
            available = len(tokens) == details['classification_requests']
            total = sum(tokens) if available else None
            count = len(audit['articles'])
            window['variants'][label] = {'outcome': audit['outcome'], 'candidates': count,
                                          'included': audit['counts']['included'],
                                          'classification_requests': details['classification_requests'],
                                          'total_tokens': total, 'token_usage': details['token_usage']}
            report.append(f"| [{label}]({folder.name}/{label}/preview.html) | {audit['outcome']} | "
                          f"{count} | {audit['counts']['included']} | "
                          f"{details['classification_requests']} | {total if total is not None else 'unavailable'} |")
        report.extend(['', f'{len(newsroom_rows)} newsroom candidates after URL deduplication. '
                       f'{len(duplicate_urls)} same-URL skips, {len(source_failures)} source failures, '
                       f'and {len(pending)} candidates pending review.', ''])
        if registry.is_file():
            report.extend([f'{len(added)} verified in-window newsroom additions, {len(included)} included. '
                           f'{equivalent_urls} extra URLs covered events already represented in the augmented comparison, '
                           f'{len(cross_url)} events appeared in both Tavily and the newsrooms, '
                           f'and {len(repeated)} newsroom events appeared in an earlier window.', '',
                           f'{len(cutoff_admitted)} of {len(cutoff_cases)} verified older newsroom candidates with a cutoff-day '
                           'date were included with unknown freshness.', ''])
        if source_failures:
            report.extend([*(f"- {error['source']} · {error['message']}" for error in source_failures), ''])
        report.extend([
                       '| Newsroom candidate | Verified timing | Verdict | Freshness | Included |',
                       '|---|---|---|---|---|'])
        for row in newsroom_rows:
            event_id = known_links.get(row['article_id'])
            title = (events[event_id]['label'] if event_id else row['title']).replace('|', '/')
            report.append(f"| [{title}]({row['link']}) | {statuses.get(event_id, 'pending review')} | "
                          f"{row['verdict'] or 'unclassified'} | {row['freshness']} | {'Yes' if row['included'] else 'No'} |")
        report.extend(['', f"[{STAGE_NAMES[0]} audit]({folder.name}/{STAGE_NAMES[0]}/verdicts.json) · "
                       f"[{STAGE_NAMES[1]} audit]({folder.name}/{STAGE_NAMES[1]}/verdicts.json) · "
                       f"[Unreviewed candidates]({folder.name}/review-needed.json)", ''])
        summary.append(window)
    result = {'completed_windows': len(summary), 'verified_unique_newsroom_additions': sorted(any_add - tavily_events),
              'verified_unique_included_newsroom_additions': sorted(any_included - tavily_events),
              'unique_verified_out_of_window_inclusions': sorted(outside_events),
              'verified_off_topic_inclusions': sorted(off_topic), 'unique_gemini_misses': sorted(misses),
              'verified_old_cutoff_day_candidate_occurrences': older_cutoff_cases,
              'old_cutoff_day_inclusions_as_unknown': older_cutoff_included,
              'windows': summary}
    scheduled = follow_up.get('scheduled_review')
    if scheduled:
        audit = read(root / scheduled['audit_path'])
        scheduled_events = {known_links[row['article_id']] for row in audit['articles']
                            if row['article_id'] in known_links}
        included_ids = {row['article_id'] for row in audit['articles'] if row['included']}
        flagged = [url for url in scheduled['possible_false_inclusion_urls'] if article_key(url) in included_ids]
        overlap = any_add & scheduled_events
        beyond_reviewed_tavily = any_add - tavily_events - scheduled_events
        result['scheduled_review'] = dict(**scheduled, as_of=audit['as_of'], counts=audit['counts'],
                                          newsroom_events_also_found_by_tavily=sorted(overlap),
                                          flagged_inclusion_urls=flagged)
        result['verified_unique_newsroom_additions_beyond_all_reviewed_tavily'] = sorted(beyond_reviewed_tavily)
        report.extend(['## Dec 13 scheduled email', '',
                       f'{len(overlap)} verified event found by both the newsroom pilot and scheduled Tavily. '
                       f'{len(beyond_reviewed_tavily)} unique verified newsroom additions remain beyond all reviewed Tavily results.', '',
                       f'{len(flagged)} possible false inclusion in the scheduled email. '
                       f"[Story review]({scheduled['fit_review_path']}) · [Scheduled run]({scheduled['run_url']})", ''])
    dates = follow_up.get('expected_dates', [])
    saved_dates = {window['date'] for window in summary}
    statuses = {day: 'Comparison saved' if day in saved_dates else follow_up['window_notes'].get(day, 'No comparison saved.')
                for day in dates}
    if statuses:
        result['window_status'] = statuses
    (root / 'summary.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    overview = [f'{len(summary)} daily comparison windows saved.', '']
    if registry.is_file():
        overview.extend([f'{len(any_add - tavily_events)} unique verified newsroom additions '
                         f'({len(any_included - tavily_events)} included). {len(outside_events)} verified out-of-window inclusions. '
                         f'{len(off_topic)} verified off-topic inclusions. {len(misses)} qualifying items missed by Gemini.', ''])
    if statuses:
        overview.extend([*(f'- {day} · {status}' for day, status in statuses.items()), ''])
    if (root / 'case-notes.md').is_file():
        overview.extend(['See [case notes](case-notes.md) for the IEI–DEKRA and EdgeCortix–AENEAS diagnostics.', ''])
    report[4:4] = overview
    if (root / 'fixed-cutoff.xml').is_file():
        report.extend(['[Fixed-cutoff YunTech regression results](fixed-cutoff.xml)', ''])
    reachability = root / 'neousys-reachability.md'
    if reachability.is_file():
        report.append(reachability.read_text(encoding='utf-8').rstrip())
    (root / 'report.md').write_text('\n'.join(report) + '\n', encoding='utf-8')
    print(f'{len(summary)} daily comparison windows saved. See {root / "report.md"}.', flush=True)
