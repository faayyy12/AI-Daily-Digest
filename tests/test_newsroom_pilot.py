import json
import sys
from collections import Counter

from scripts import newsroom_pilot as pilot


def test_preview_runner_shares_capture_and_writes_both_audits(tmp_path, monkeypatch):
    monitor = pilot.monitor
    monkeypatch.setenv("TAVILY_API_KEY", "test-key")
    monkeypatch.setattr(monitor.models, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(sys, "argv", ["newsroom_pilot.py", "--output-dir", str(tmp_path)])
    candidate = {"url": "https://example.com/tavily", "title": "Original", "content": "One source passage."}
    extra = {"url": "https://example.com/newsroom", "title": "Extra", "content": "Another source passage."}
    searches, newsroom_reads = Counter(), Counter()
    prompts = []

    def search(query, cutoff, key):
        searches[query] += 1
        return [candidate]

    def fetch(source, cutoff, as_of, excerpt_chars):
        newsroom_reads[source] += 1
        return ([extra] if source == "IEI" else []), []

    def post(url, headers, body, timeout):
        prompt = json.loads(body["contents"][0]["parts"][0]["text"])
        prompts.append(prompt)
        verdicts = [{"article_id": row["article_id"], "verdict": "irrelevant", "reason": "No qualifying event."}
                    for row in prompt["articles"]]
        return {
            "candidates": [{"content": {"parts": [{"text": json.dumps({"verdicts": verdicts})}]}}],
            "usageMetadata": {"totalTokenCount": 42},
        }

    monkeypatch.setattr(monitor, "_search", search)
    monkeypatch.setattr(monitor, "fetch_newsroom", fetch)
    monkeypatch.setattr(monitor, "_post_json", post)
    (tmp_path / "neousys-reachability.md").write_text("## Neousys reachability\n\nHTTP 403\n", encoding="utf-8")
    (tmp_path / "fixed-cutoff.xml").write_text("<testsuites/>", encoding="utf-8")
    assert pilot.main() == 0
    assert len(searches) == 2 and set(searches.values()) == {1}
    assert newsroom_reads == Counter(monitor.NEWSROOMS)
    assert len(prompts) == 2
    assert prompts[0] == dict(prompts[1], articles=prompts[1]["articles"][:1])

    summary = pilot.read(tmp_path / "summary.json")
    window, = summary["windows"]
    assert window["pending_review"] == 2
    baseline, augmented = window["variants"].values()
    assert [baseline["candidates"], augmented["candidates"]] == [1, 2]
    capture = pilot.read(tmp_path / window["date"] / "capture.json")
    shared_inputs = []
    for name in window["variants"]:
        folder = tmp_path / window["date"] / name
        audit = pilot.read(folder / "verdicts.json")
        assert (folder / "preview.html").is_file()
        assert audit["as_of"] == window["as_of"]
        assert audit["daily_pilot"]["cutoff"] == window["cutoff"]
        shared_inputs.append(audit["daily_pilot"]["shared_inputs"])
        assert window["variants"][name]["total_tokens"] == 42
    assert shared_inputs[0] == shared_inputs[1]
    assert shared_inputs[0]["tavily_capture_sha256"] == pilot.sha256_json(capture["tavily"])
    assert shared_inputs[0]["system_prompt_sha256"] == pilot.sha256_json(monitor.SYSTEM)
    report = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "pending manual source review" in report
    assert "## Neousys reachability\n\nHTTP 403" in report
    assert "[Fixed-cutoff YunTech regression results](fixed-cutoff.xml)" in report

    assert pilot.main() == 0
    assert len(prompts) == 2 and sum(searches.values()) == 2
