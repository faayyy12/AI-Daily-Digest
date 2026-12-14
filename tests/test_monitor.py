import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

import digest
from conftest import FakeResponse, gemini_reply
from digestlib import models, monitor, newsrooms


ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "fixtures" / "monitor-sample.json"
ATTRIBUTION = ROOT / "fixtures" / "monitor-attribution.json"


@pytest.fixture
def fixture_data():
    return json.loads(SAMPLE.read_text(encoding="utf-8"))


def read_output(folder):
    return (json.loads((folder / "verdicts.json").read_text(encoding="utf-8")),
            (folder / "preview.html").read_text(encoding="utf-8"))


def run_fixture(tmp_path, data, config=None):
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps(data), encoding="utf-8")
    output = tmp_path / "report"
    exit_code = monitor.preview(config or ROOT / "monitor-topic.json", fixture, output)
    audit, html = read_output(output)
    return exit_code, audit, html


def test_sample_cli_preserves_original_link_and_logs_all_verdicts(monkeypatch, tmp_path):
    monkeypatch.chdir(ROOT)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.setattr(models, "GEMINI_API_KEY", None)
    assert digest.cli(["--monitor", "--fixture", str(SAMPLE), "--output-dir", str(tmp_path)]) == 0
    audit, html = read_output(tmp_path)
    assert audit["outcome"] == "Complete"
    assert audit["sample_data"] is True
    assert audit["counts"] == {"relevant": 1, "irrelevant": 1, "insufficient_evidence": 1,
                              "included": 1, "classification_errors": 0}
    relevant, irrelevant, uncertain = audit["articles"]
    assert relevant["date_status"] == "estimated"
    assert relevant["published"] == "2026-12-10T09:30:00+08:00"
    assert relevant["evidence_passage"] == 1
    assert irrelevant["date_status"] == "estimated"
    assert irrelevant["published"] == "2026-12-10"
    assert uncertain["date_status"] == "unavailable"
    assert uncertain["published"] is None
    assert audit["skipped"][0]["reason"] == "duplicate"
    assert audit["skipped"][0]["article_id"] == relevant["article_id"]
    assert relevant["included"] and not irrelevant["included"] and not uncertain["included"]
    assert f'href="{relevant["link"].replace("&", "&amp;")}"' in html
    assert relevant["reason"] in html and relevant["evidence"] in html
    assert irrelevant["title"] not in html and uncertain["title"] not in html
    assert "Sample data" in html
    assert 'datetime="2026-12-11"' in html


def test_complete_with_no_relevant_updates(tmp_path, fixture_data):
    fixture_data["classification"]["verdicts"][0].update(verdict="irrelevant", reason="Out of scope.")
    code, audit, html = run_fixture(tmp_path, fixture_data)
    assert code == 0 and audit["outcome"] == "Complete"
    assert audit["counts"]["included"] == 0
    assert "No relevant updates found" in html


@pytest.mark.parametrize("result", [[], None])
def test_empty_and_unavailable_searches(tmp_path, fixture_data, result):
    fixture_data["search"] = dict.fromkeys(fixture_data["search"], result)
    code, audit, html = run_fixture(tmp_path, fixture_data)
    assert not audit["articles"]
    if result is None:
        assert code == 1 and audit["outcome"] == "Failed"
        assert "Failed" in html and "Affected stages: search" in html
        assert "No relevant updates found" not in html
    else:
        assert code == 0 and audit["outcome"] == "Complete"
        assert "No relevant updates found" in html


def test_partial_search_still_includes_valid_match(tmp_path, fixture_data):
    second = list(fixture_data["search"])[1]
    fixture_data["search"][second] = None
    fixture_data["classification"]["verdicts"].pop()
    code, audit, html = run_fixture(tmp_path, fixture_data)
    assert code == 0 and audit["outcome"] == "Partial results"
    assert audit["errors"][0]["query"] == second
    assert audit["counts"]["included"] == 1
    assert "Partial results" in html and "Affected stages: search" in html


@pytest.mark.parametrize("bad_verdict", ["missing", "unknown", "duplicate", "invalid", "evidence"])
def test_invalid_model_verdict_cannot_include_an_article(tmp_path, fixture_data, bad_verdict):
    rows = fixture_data["classification"]["verdicts"]
    match = rows[0]
    if bad_verdict == "missing":
        rows.remove(match)
    elif bad_verdict == "unknown":
        match["article_id"] = "made-up"
    elif bad_verdict == "duplicate":
        rows.append(dict(match))
    elif bad_verdict == "invalid":
        match["verdict"] = "maybe"
    else:
        match["evidence_passage"] = 999
    code, audit, html = run_fixture(tmp_path, fixture_data)
    article = audit["articles"][0]
    assert code == 0 and audit["outcome"] == "Partial results"
    assert article["verdict"] is None and not article["included"] and article["error"]
    assert audit["counts"]["classification_errors"] == 1
    assert "Affected stages: classification" in html
    assert article["title"] not in html


def test_unavailable_classifier_fails_run(tmp_path, fixture_data):
    fixture_data["classification"] = None
    code, audit, html = run_fixture(tmp_path, fixture_data)
    assert code == 1 and audit["outcome"] == "Failed"
    assert audit["counts"]["classification_errors"] == 3
    assert "Failed" in html and "Affected stages: classification" in html
    assert "No relevant updates found" not in html


@pytest.mark.parametrize(("field", "wrong_text"), [
    ("summary", "Advantech expanded its edge AI and IPC footprint in the German market."),
    ("reason", "Advantech (listed in the passage as '輔信') reports a deployment in Germany."),
])
def test_valid_passage_cannot_support_wrong_company_attribution(tmp_path, field, wrong_text):
    data = json.loads(ATTRIBUTION.read_text(encoding="utf-8"))
    [row] = data["classification"]["verdicts"]
    row[field] = wrong_text

    code, audit, html = run_fixture(tmp_path, data)

    [article] = audit["articles"]
    assert code == 1 and audit["outcome"] == "Failed"
    assert article["verdict"] is None and article["included"] is False
    assert f"Company name 'Advantech' in {field} is unsupported" in article["error"]
    assert audit["counts"]["classification_errors"] == 1
    assert "Advantech" not in html and "<article>" not in html


@pytest.mark.parametrize("company", ["輔信", "Shuttle"])
def test_valid_passage_supports_source_company_and_verified_alias(tmp_path, company):
    data = json.loads(ATTRIBUTION.read_text(encoding="utf-8"))
    [row] = data["classification"]["verdicts"]
    for field in ("summary", "reason"):
        row[field] = row[field].replace("輔信", company)

    code, audit, html = run_fixture(tmp_path, data)

    [article] = audit["articles"]
    assert code == 0 and audit["outcome"] == "Complete"
    assert article["included"] is True and article["evidence_passage"] == 1
    assert article["evidence"].startswith("輔信")
    for field in ("summary", "reason"):
        assert article[field] == row[field] and row[field] in html


def test_links_dates_and_escaped_text(tmp_path, fixture_data):
    first, second = fixture_data["search"].values()
    first[0].update(title='<img src=x onerror="alert(1)">', content="A launch <script> for industry.")
    first[1]["published_date"] = "2026-12-08T08:59:59+08:00"
    second[0]["url"] = "https://factorywire.example/updates?id=43&fbclid=sample"
    second_article_id = hashlib.sha256(b"https://factorywire.example/updates?id=43").hexdigest()
    match, expired, uncertain = fixture_data["classification"]["verdicts"]
    match.pop("evidence_passage")
    match.update(evidence="A launch\n  <script> for industry.", reason="Reason <b>")
    fixture_data["classification"]["verdicts"] = [match, dict(uncertain, article_id=second_article_id), uncertain]
    code, audit, html = run_fixture(tmp_path, fixture_data)
    assert code == 0 and audit["outcome"] == "Complete"
    assert audit["skipped"][0]["reason"] == "outside_lookback"
    assert expired["article_id"] == audit["skipped"][0]["article_id"]
    assert audit["articles"][1]["article_id"] == second_article_id
    assert "&lt;img" in html and "&lt;script&gt;" in html and "Reason &lt;b&gt;" in html
    assert "<img" not in html and "<script>" not in html


def test_rfc_tavily_dates_apply_exact_taipei_lookback(tmp_path, fixture_data):
    fixture_data["as_of"] = "2026-12-12T12:57:37+08:00"
    first, second = fixture_data["search"].values()
    first[0]["published_date"] = "Wed, 09 Dec 2026 14:20:12 GMT"
    first[1]["published_date"] = "Wed, 09 Dec 2026 04:57:36 GMT"
    second[1]["published_date"] = "Wed, 32 Dec 2026 14:20:12 GMT"
    expired = fixture_data["classification"]["verdicts"].pop(1)

    code, audit, html = run_fixture(tmp_path, fixture_data)

    assert code == 0 and audit["outcome"] == "Complete"
    valid, invalid = audit["articles"]
    assert valid["published"] == "2026-12-09T14:20:12+00:00"
    assert valid["date_status"] == "estimated"
    assert valid["published"] in html
    assert invalid["link"] == second[1]["url"]
    assert invalid["published"] is None and invalid["date_status"] == "unavailable"
    [skipped] = [item for item in audit["skipped"] if item["reason"] == "outside_lookback"]
    assert skipped["article_id"] == expired["article_id"]


@pytest.mark.parametrize("platform_evidence", [
    "EverFocus 提供建構於 NVIDIA Jetson 模組之上的強固型直流供電平台。",
    "NVIDIA Jetson、EverFocus 與 EyePick 加速工業機器人部署。",
])
def test_replay_includes_signed_mou_but_excludes_undated_lead_and_2024_deployment(
    tmp_path, fixture_data, platform_evidence,
):
    fixture_data["as_of"] = "2026-12-12T12:57:37+08:00"
    first, second = fixture_data["search"].values()
    examples = [
        ("IEI and DEKRA", "威強電宣布，與DEKRA德凱正式簽署數位信任與產品資安策略合作備忘錄。",
         {"verdict": "relevant", "reason": "A signed industrial computing security agreement.",
          "summary": "威強電 signed a security testing MoU with DEKRA德凱.", "evidence_passage": 1}),
        ("PANCREASaver deployment", "地端 Edge AI 伺服器背景運作，2024 年導入臺大醫院臨床使用。",
         {"verdict": "relevant", "reason": "A specific deployment of an edge AI diagnostic system.",
          "summary": "仲智數位健康 deployed its PANCREASaver system at National Taiwan University Hospital.",
          "evidence_passage": 1}),
        ("EverFocus lead", platform_evidence,
         {"verdict": "relevant", "reason": "EverFocus partnered with EyePick for industrial robot deployment.",
          "summary": "EverFocus deployed a rugged Jetson-based platform to accelerate industrial robot deployment.",
          "evidence_passage": 1}),
    ]
    first.clear()
    second.clear()
    verdicts = []
    for number, (title, evidence, row) in enumerate(examples, 1):
        url = f"https://news.example/story-{number}"
        first.append({"title": title, "url": url, "content": evidence,
                      "published_date": "Fri, 11 Dec 2026 03:00:00 GMT"})
        verdicts.append(dict(row, article_id=hashlib.sha256(url.encode()).hexdigest()))
    fixture_data["classification"] = {"verdicts": verdicts}

    code, audit, html = run_fixture(tmp_path, fixture_data)

    assert code == 0 and audit["outcome"] == "Complete"
    assert audit["freshness_counts"] == {"fresh": 0, "stale": 1, "unknown": 1}
    iei, hospital, everfocus = audit["articles"]
    assert iei["freshness"] == everfocus["freshness"] == "unknown"
    assert iei["event_date"] is everfocus["event_date"] is None
    assert iei["verdict"] == "relevant" and iei["included"]
    assert everfocus["verdict"] == "insufficient_evidence" and not everfocus["included"]
    assert hospital["verdict"] == "relevant" and not hospital["included"]
    assert hospital["freshness"] == "stale" and hospital["event_date"] == "2024"
    assert hospital["event_date_passage"] == 1 and hospital["event_date_evidence"] == examples[1][1]
    assert "IEI and DEKRA" in html and "EverFocus lead" not in html and "PANCREASaver deployment" not in html


def test_platform_description_can_include_a_confirmed_deployment(tmp_path, fixture_data):
    first = next(iter(fixture_data["search"].values()))
    first[0]["content"] = ("The supplier provides an industrial edge AI platform and has deployed it at "
                          "the customer's Taoyuan plant for visual inspection.")
    fixture_data["classification"]["verdicts"][0].update(
        summary="The supplier deployed its platform at the customer's Taoyuan plant.",
        reason="The source describes a confirmed deployment at an identified site.",
    )

    code, audit, _ = run_fixture(tmp_path, fixture_data)

    candidate = audit["articles"][0]
    assert code == 0 and candidate["verdict"] == "relevant" and candidate["included"]


@pytest.mark.parametrize(("evidence", "event_date", "freshness"), [
    ("The supplier demonstrated an older device in 2024; On December 10, 2026, the supplier launched the FE-410.",
     "2026-12-10", "fresh"),
    ("In 2024, the supplier demonstrated an older device; the supplier launched the FE-410.", None, "unknown"),
    ("In 2024, the supplier launched the FE-310; the supplier launched the FE-410.", None, "unknown"),
    ("Publication date: December 10, 2026; the supplier launched the FE-410.", None, "unknown"),
    ("On December 10, 2026, the FE-410 had not been launched.", None, "unknown"),
    ("On December 9, 2026, the supplier launched the FE-410.", "2026-12-09", "unknown"),
])
def test_omitted_event_date_needs_a_clear_link_to_the_event(tmp_path, fixture_data, evidence, event_date, freshness):
    fixture_data["as_of"] = "2026-12-12T12:57:37+08:00"
    first = next(iter(fixture_data["search"].values()))
    first[0]["content"] = evidence
    fixture_data["classification"]["verdicts"][0].update(
        summary="The supplier launched the FE-410.", evidence_passage=1,
    )

    code, audit, _ = run_fixture(tmp_path, fixture_data)

    assert code == 0 and audit["outcome"] == "Complete"
    candidate = audit["articles"][0]
    assert candidate["event_date"] == event_date and candidate["freshness"] == freshness
    assert candidate["event_date_passage"] == (1 if event_date else None)
    assert candidate["event_date_evidence"] == (evidence if event_date else None)
    assert candidate["included"]


@pytest.mark.parametrize(("event_date", "evidence", "passage", "recorded", "freshness"), [
    ("2026-12-09T14:18:00+08:00", "On 2026-12-09T14:18:00+08:00, the supplier announced the launch.",
     1, True, "fresh"),
    ("2026-12-09T04:57:36Z", "The supplier announced the launch on 2026-12-09 04:57:36Z.",
     1, True, "stale"),
    ("2026-12-09", "On December 9, 2026, the supplier announced the launch.", 1, True, "unknown"),
    ("2024", "Publication date: December 9, 2024; the supplier discussed the launch.", 1, False, "unknown"),
    ("2024", "The supplier announced the launch in 2024.", 99, False, "unknown"),
    ("2024-12-09", "The supplier announced the launch in 2024.", 1, False, "unknown"),
])
def test_event_date_precision_and_numbered_evidence(tmp_path, fixture_data, event_date, evidence,
                                                   passage, recorded, freshness):
    fixture_data["as_of"] = "2026-12-12T12:57:37+08:00"
    first = next(iter(fixture_data["search"].values()))
    first[0]["content"] = evidence + " [...] " + first[0]["content"]
    match = fixture_data["classification"]["verdicts"][0]
    match.update(evidence_passage=2, event_date=event_date, event_date_passage=passage)

    code, audit, _ = run_fixture(tmp_path, fixture_data)

    assert code == 0 and audit["outcome"] == "Complete"
    candidate = audit["articles"][0]
    assert candidate["verdict"] == "relevant"
    assert candidate["event_date"] == (event_date if recorded else None)
    assert candidate["event_date_evidence"] == (evidence if recorded else None)
    assert candidate["freshness"] == freshness
    assert candidate["included"] is (freshness != "stale")


def test_report_limit_prefers_dated_matches(tmp_path, fixture_data):
    config = tmp_path / "topic.json"
    topic = json.loads((ROOT / "monitor-topic.json").read_text(encoding="utf-8"))
    config.write_text(json.dumps(dict(topic, report_limit=1)), encoding="utf-8")
    first = next(iter(fixture_data["search"].values()))
    first[0]["published_date"] = None
    first[1]["content"] = "A second Taiwanese supplier launched a factory AI computer."
    fixture_data["classification"]["verdicts"][1].update(
        verdict="relevant", summary=first[1]["content"], evidence=first[1]["content"],
        reason="A Taiwanese supplier launched a new industrial AI computer.",
    )
    code, audit, html = run_fixture(tmp_path, fixture_data, config)
    first_article, second_article, _ = audit["articles"]
    assert code == 0 and audit["counts"]["relevant"] == 2 and audit["counts"]["included"] == 1
    assert not first_article["included"] and second_article["included"]
    assert first_article["title"] not in html and second_article["title"] in html


def test_live_request_shapes_and_original_link(monkeypatch, tmp_path, fixture_data):
    monkeypatch.setenv("TAVILY_API_KEY", "test-key")
    monkeypatch.setenv("MONITOR_GEMINI_MODEL", "test-model")
    queries = fixture_data["search"]
    evidence = "台灣業者推出 Edge One 工業電腦。"
    results = [
        {"title": "Edge AI computer launch", "url": "https://f.example/path?sku=2&utm_medium=search",
         "content": "Overview [...] " + evidence + "設備專為產線檢測而設計。" + " More details." * 200},
        {"title": "Invalid link", "url": "javascript:alert(1)", "content": "Some text"},
    ]
    calls = []

    def post(url, *, headers, json, timeout, allow_redirects):
        calls.append(url)
        assert allow_redirects is False and timeout > 0
        if url == monitor.TAVILY_URL:
            assert headers["Authorization"] == "Bearer test-key"
            assert json["search_depth"] == "basic" and json["max_results"] == 5
            assert json["start_date"] and json["include_published_date"] is True
            assert json["filter_by_published_date"] is False
            return FakeResponse(payload={"results": results if json["query"] == next(iter(queries)) else []})

        assert url.endswith("/test-model:generateContent") and headers["x-goog-api-key"]
        instructions = json["systemInstruction"]["parts"][0]["text"]
        assert "A signed MoU or agreement with named" in instructions
        assert "a list of companies and their technical roles does not establish" in instructions
        assert "actual use by a named customer" in instructions
        assert json["generationConfig"]["responseMimeType"] == "application/json"
        schema = json["generationConfig"]["responseSchema"]
        assert schema["required"] == ["verdicts"]
        verdict_fields = schema["properties"]["verdicts"]["items"]["properties"]
        assert verdict_fields["evidence_passage"]["type"] == "INTEGER"
        assert verdict_fields["event_date"]["type"] == "STRING"
        assert verdict_fields["event_date_passage"]["type"] == "INTEGER"
        fields = json["contents"][0]["parts"][0]["text"]
        return verdict_response(fields)

    def verdict_response(prompt):
        payload = json.loads(prompt)
        [article] = payload["articles"]
        assert set(article) == {"article_id", "title", "source", "published", "passages"}
        assert article["source"] == "f.example"
        passages = article["passages"]
        assert sum(len(passage["text"]) for passage in passages) <= monitor.EXCERPT_CHARS
        assert passages[:2] == [{"number": 1, "text": "Overview"}, {"number": 2, "text": evidence}]
        row = {"article_id": article["article_id"], "verdict": "relevant",
               "reason": "A Taiwanese supplier launched a named factory computer.",
               "summary": evidence, "evidence": "Model-supplied quote", "url": "https://invented.example"}
        if len(calls) == 4:
            assert "passage number" in payload["validation_errors"][row["article_id"]]
            row["evidence_passage"] = 2
        else:
            assert "validation_errors" not in payload
            row["evidence_passage"] = True
        return gemini_reply({"verdicts": [row]})

    monkeypatch.setattr(monitor.requests, "post", post)
    assert monitor.preview(ROOT / "monitor-topic.json", output_dir=tmp_path) == 0
    audit, html = read_output(tmp_path)
    assert len(calls) == 4 and audit["model"] == "test-model" and not audit["sample_data"]
    assert audit["outcome"] == "Partial results"
    assert audit["counts"]["classification_errors"] == 0
    assert audit["articles"][0]["link"] == results[0]["url"]
    assert audit["articles"][0]["evidence_passage"] == 2 and audit["articles"][0]["evidence"] == evidence
    assert evidence in html and "Model-supplied quote" not in html
    assert "invented.example" not in html and "javascript:" not in html


def test_missing_live_credentials_get_a_failed_preview(monkeypatch, tmp_path):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.setattr(models, "GEMINI_API_KEY", None)
    assert monitor.preview(ROOT / "monitor-topic.json", output_dir=tmp_path) == 1
    audit, html = read_output(tmp_path)
    assert audit["outcome"] == "Failed" and not audit["searches"]
    assert {e["message"] for e in audit["errors"]} == {"Missing TAVILY_API_KEY", "Missing GEMINI_API_KEY"}
    assert "Failed" in html


@pytest.mark.parametrize("source, listing, marker", [
    ("EdgeCortix", '<p>December 10, 2026</p><h3><a href="/en/press/launch">Launch</a></h3>', '<main>'),
    ("Advantech", '<a href="/zh-tw/resources/news/launch" class="ui-card__link"></a>'
     '<span class="item__date">12/10/2026</span>', '<div class="ui-article__body">'),
    ("IEI", '<a href="/tw/news/con_show.php?cid=123" class="abs-link"></a>'
     '<div class="news-date-box"><p>Dec 10, 2026</p></div>', '<section class="news-content body">'),
])
def test_newsroom_listing_follows_article_link_for_evidence(monkeypatch, source, listing, marker):
    listing_url = newsrooms.LISTINGS[source][0]
    canonical = f"https://{listing_url.split('/')[2]}/canonical-launch"
    excerpt = "The supplier launched the Edge One industrial computer."

    def get(url):
        if url == listing_url:
            return SimpleNamespace(text=listing)
        assert url.startswith(f"https://{listing_url.split('/')[2]}/")
        return SimpleNamespace(text=f"<h1>Edge One launch</h1>{marker}<p>{excerpt}</p>", url=canonical)

    monkeypatch.setattr(newsrooms, "_get", get)
    as_of = datetime.fromisoformat("2026-12-12T12:57:37+08:00")
    results, errors = newsrooms.fetch_newsroom(source, as_of - timedelta(hours=72), as_of, 1200)
    assert not errors
    assert results == [{"url": canonical, "title": "Edge One launch", "published_date": "2026-12-10",
                        "content": excerpt}]


def test_newsroom_rss_prefers_article_text_and_keeps_publication_day(monkeypatch):
    url = "https://www.neousys-tech.com/en/news/press-room/2026/launch"
    feed = f"""<rss version="2.0"><channel><title>Press Room</title>
    <item><title>Edge One launch</title><link>{url}</link>
    <pubDate>Fri, 11 Dec 2026 00:06:48 +0800</pubDate><description>Short teaser</description></item>
    </channel></rss>"""
    text = "On December 10, 2026, the supplier launched Edge One."

    def get(link):
        if link == newsrooms.NEOUSYS_RSS:
            return SimpleNamespace(content=feed.encode())
        assert link == url
        return SimpleNamespace(text=f'<div itemprop="articleBody"><p>{text}</p></div>', url=url)

    monkeypatch.setattr(newsrooms, "_get", get)
    as_of = datetime.fromisoformat("2026-12-12T12:57:37+08:00")
    results, errors = newsrooms.fetch_newsroom("Neousys", as_of - timedelta(hours=72), as_of, 1200)
    assert not errors
    assert results == [{"url": url, "title": "Edge One launch", "published_date": "2026-12-11", "content": text}]


def test_opt_in_merges_newsroom_results_and_logs_source_errors(monkeypatch, tmp_path):
    monkeypatch.chdir(ROOT)
    monkeypatch.setenv("TAVILY_API_KEY", "test-key")
    monkeypatch.setattr(models, "GEMINI_API_KEY", "test-key")
    first, second = monitor._load_topic(ROOT / "monitor-topic.json")["queries"]
    base = {"url": "https://example.com/launch", "title": "Edge One", "content": "Industry launch."}
    extra = {"url": "https://example.com/new-partner", "title": "New agreement", "content": "Signed a partnership."}
    monkeypatch.setattr(monitor, "_search", lambda query, *_: [base] if query == first else [])

    def fetch(source, *_):
        if source == "Advantech":
            return [dict(base, url=base["url"] + "?utm_source=news"), extra], []
        raise ValueError("Newsroom request failed")

    def classify(_, candidates, model):
        return {"verdicts": [{"article_id": row["article_id"], "verdict": "irrelevant", "reason": "No match"}
                             for row in candidates]}

    monkeypatch.setattr(monitor, "fetch_newsroom", fetch)
    monkeypatch.setattr(monitor, "_classify", classify)
    assert monitor.preview(output_dir=tmp_path, newsrooms=True) == 0
    audit, _ = read_output(tmp_path)
    assert audit["outcome"] == "Partial results"
    assert [row["query"] for row in audit["searches"]] == [first, second]
    assert [row["link"] for row in audit["articles"]] == [base["url"], extra["url"]]
    assert audit["articles"][1]["retrieval"] == "newsroom"
    assert audit["skipped"][0]["reason"] == "duplicate"
    assert [row["stage"] for row in audit["errors"]] == ["newsroom"] * 3


YUNTECH_ARTICLE = "https://www.advantech.com/zh-tw/resources/news/" + quote(
    "雲科攜手研華打造智慧邊緣ai實驗室，每年培育逾200人次人才"
)
YUNTECH_PASSAGE = (
    "在教育部支持下，國立雲林科技大學與研華共建「智慧邊緣運算 AI 實驗室」，12 月 11 日揭牌，"
    "預計每年培育逾 200 人次。"
)


def test_newsroom_preview_excludes_lab_already_open_before_taipei_cutoff(monkeypatch, tmp_path):
    as_of = datetime.fromisoformat("2026-12-14T21:14:11+08:00")
    monkeypatch.setattr(monitor, "datetime", SimpleNamespace(now=lambda tz: as_of.astimezone(tz)))
    monkeypatch.setenv("TAVILY_API_KEY", "test-key")
    monkeypatch.setattr(models, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(monitor, "_search", lambda *_: [])
    examples = [
        (YUNTECH_ARTICLE, "YunTech lab", YUNTECH_PASSAGE,
         "Advantech and National Yunlin University of Science and Technology opened an edge AI laboratory.",
         "2026-12-11"),
        ("https://example.com/fresh", "Fresh event",
         "On December 12, 2026, a Taiwanese supplier launched the FE-420 industrial edge AI computer.",
         "A Taiwanese supplier launched the FE-420 industrial edge AI computer.", "2026-12-12"),
        ("https://example.com/cutoff-day", "Date-only event",
         "On December 11, 2026, a Taiwanese supplier launched the FE-421 industrial edge AI computer.",
         "A Taiwanese supplier launched the FE-421 industrial edge AI computer.", "2026-12-11"),
    ]

    def fetch(source, cutoff, run_as_of, _):
        assert cutoff.isoformat() == "2026-12-11T21:14:11+08:00" and run_as_of == as_of
        if source == "Neousys":
            raise ValueError("Newsroom returned HTTP 403")
        if source != "Advantech":
            return [], []
        return [
            dict(url=url, title=title, content=passage, published_date=day)
            for url, title, passage, _, day in examples
        ], []

    def classify(*_):
        return {"verdicts": [
            dict(article_id=monitor._article_id(url)[0], verdict="relevant", summary=summary,
                 reason=summary, evidence_passage=1, event_date=day, event_date_passage=1)
            for url, _, _, summary, day in examples
        ]}

    monkeypatch.setattr(monitor, "fetch_newsroom", fetch)
    monkeypatch.setattr(monitor, "_classify", classify)
    assert monitor.preview(ROOT / "monitor-topic.json", output_dir=tmp_path, newsrooms=True) == 0
    audit, html = read_output(tmp_path)
    stale, fresh, ambiguous = audit["articles"]
    assert [(r["freshness"], r["included"]) for r in audit["articles"]] == [
        ("stale", False), ("fresh", True), ("unknown", True),
    ]
    assert stale["event_date"] is None
    assert stale["event_completion_evidence"]["reported_at"] == "2026-12-11T16:47+08:00"
    assert stale["event_completion_evidence"]["source_url"] == (
        "https://csie.yuntech.edu.tw/index.php/newsclass/2024-03-27-07-06-58/item/1313-ai-200"
    )
    assert "event_completion_evidence" not in fresh and "event_completion_evidence" not in ambiguous
    assert audit["outcome"] == "Partial results" and audit["errors"] == [
        {"stage": "newsroom", "query": "Neousys", "message": "Newsroom returned HTTP 403"}
    ]
    assert "YunTech lab" not in html and "Fresh event" in html and "Date-only event" in html


@pytest.mark.parametrize("changes, timestamp", [
    ({}, "2026-12-11"),
    ({}, "2026-12-11T21:14:11+08:00"),
    ({}, "2026-12-11T21:14+08:00"),
    ({"evidence": YUNTECH_PASSAGE.replace("12 月 11 日揭牌", "將於 12 月 11 日揭牌")}, None),
    ({"summary": "Advantech demonstrated an unrelated industrial computer."}, None),
    ({"link": "https://different.example/lab"}, None),
    ({"retrieval": "tavily"}, None),
])
def test_completion_bound_requires_timestamp_and_same_completed_newsroom_event(monkeypatch, changes, timestamp):
    if timestamp is not None:
        report, = newsrooms.REVIEWED_EVENT_COMPLETIONS.values()
        monkeypatch.setitem(report, "reported_at", timestamp)
    article = {
        "link": YUNTECH_ARTICLE, "evidence": YUNTECH_PASSAGE, "summary": "Advantech opened the YunTech lab.",
        "verdict": "relevant", "retrieval": "newsroom", "event_date": None,
    }
    article.update(changes)
    cutoff = datetime.fromisoformat("2026-12-11T21:14:11+08:00")
    monitor._apply_event_freshness(article, cutoff, cutoff + timedelta(days=3))
    assert article["freshness"] == "unknown"
    assert "event_completion_evidence" not in article
