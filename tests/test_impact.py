import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import db
from backend.agents.impact import clean_effects, source_hash, story_prompt
from backend.export_site_data import build
from backend.ingest.pipeline import transform
from backend.seed import seed


def effect(ticker, direction="up", confidence="medium"):
    return {"ticker": ticker, "direction": direction, "confidence": confidence, "reason": "because"}


def test_clean_effects_drops_untracked_repeats_and_bad_values():
    out = clean_effects([effect("xom"), effect("XOM"), effect("ZZZZ"), effect("CVX", direction="sideways"),
                         effect("DAL", confidence="certain"), effect("BA")])
    assert [e["ticker"] for e in out] == ["XOM", "BA"]


def test_clean_effects_caps_the_list():
    out = clean_effects([effect(t) for t in ["AAPL", "MSFT", "NVDA", "AMD", "INTC", "TSM"]])
    assert len(out) == 4


def test_source_hash_ignores_order():
    assert source_hash(["a", "b", "c"]) == source_hash(["c", "a", "b"])
    assert source_hash(["a", "b"]) != source_hash(["a", "b", "c"])


def test_story_prompt_says_when_no_company_is_named():
    wording = {"story": "{headline} | {summary} | names: {named}"}
    assert story_prompt("Oil jumps", "", [], wording) == "Oil jumps | (none) | names: none"


def test_published_example_prompts_fill_every_placeholder():
    """The committed stand-in must work with the code, so the repo runs without the private wording."""
    import json
    from pathlib import Path

    example = json.loads((Path(__file__).resolve().parents[1] / "backend/agents/prompts.example.json").read_text())
    example["system"].format(companies="AAPL: Apple")
    story_prompt("h", "s", ["AAPL"], example)
    example["company"].format(name="Apple", ticker="AAPL", sector="Big Tech", lines="- x")
    example["market"].format(lines="- x")


def test_field_descriptions_attach_to_the_schema(monkeypatch):
    from backend.agents import impact

    monkeypatch.setenv("NEWSMIND_PROMPTS", '{"fields": {"story.effects.reason": "Why.", "story.summary": "What."}}')
    impact.prompts.cache_clear()
    try:
        schema = impact._describe(impact.STORY_SCHEMA, "story")
        assert schema["properties"]["summary"]["description"] == "What."
        assert schema["properties"]["effects"]["items"]["properties"]["reason"]["description"] == "Why."
        assert "description" not in impact.STORY_SCHEMA["properties"]["summary"]  # the bare shape is untouched
    finally:
        impact.prompts.cache_clear()


def test_snapshot_round_trip_keeps_claude_results(tmp_path):
    """export -> seed into an empty database -> export again gives the same stories and reads."""
    first = db.connect(tmp_path / "a.db")
    rows, _ = transform([{"headline": "Exxon lifts output as oil climbs on Hormuz fears",
                          "datetime": 1700000000, "source": "X", "summary": "", "url": "u"}])
    db.upsert_news(first, rows)
    news_id = rows[0]["id"]
    first.execute("INSERT INTO sentiment VALUES (?,?,?,?)", (news_id, 0.4, "positive", "ProsusAI/finbert"))
    first.execute("INSERT INTO impact (news_id, summary, model) VALUES (?,?,?)", (news_id, "Oil up.", "m"))
    first.execute("INSERT INTO impact_effect VALUES (?,?,?,?,?,?,?,?)",
                  (news_id, "CVX", "up", "medium", "Same input.", "indirect", "oil climbs", "Oil falls back."))
    first.execute("INSERT INTO brief (key, body, source_hash, model) VALUES ('XOM', '{\"brief\": \"b\"}', 'h', 'm')")
    first.commit()
    market_row = "INSERT INTO price (ticker, day, close, open, high, low) VALUES ('SPY', '2023-11-13', 1, 1, 1, 1)"
    first.execute(market_row)  # the export refuses to run without market prices
    snapshot = build(first)
    snapshot.pop("_marks")

    second = db.connect(tmp_path / "b.db")
    assert seed(second, snapshot) == {"stories": 1, "sentiment": 1, "impact": 1, "briefs": 1}
    second.execute(market_row)
    again = build(second)
    again.pop("_marks")
    assert again["stories"] == snapshot["stories"]
    assert again["briefs"]["XOM"]["brief"] == "b" and again["briefs"]["XOM"]["hash"] == "h"
    # CVX is not named in the story, but Claude's read links it, so the site must know the company.
    assert "CVX" in again["companies"]


def test_judge_scores_a_call_against_the_market():
    from backend.prices import judge

    stock = [("2026-11-10", 100.0), ("2026-11-11", 100.0), ("2026-11-12", 104.0)]
    market = [("2026-11-10", 100.0), ("2026-11-11", 100.0), ("2026-11-12", 101.0)]
    noon = "2026-11-11T15:00:00+00:00"          # during the session: baseline is the 10 Nov close
    assert judge("up", noon, stock, market)["status"] == "right"
    assert judge("down", noon, stock, market)["status"] == "wrong"
    assert judge("up", noon, stock, market)["excess"] == 3.0
    assert judge("mixed", noon, stock, market)["status"] == "unscored"
    # A stock that only rises with the market is flat, not right.
    assert judge("up", noon, market, market)["status"] == "flat"
    # Published after the last close we have: too early to say.
    assert judge("up", "2026-11-12T22:00:00+00:00", stock, market)["status"] == "early"


def test_judge_reports_fixed_windows():
    from backend.prices import judge

    days = ["2026-11-0%d" % d for d in range(2, 9)]                      # 7 trading days
    stock = list(zip(days, [100, 100, 103, 101, 100, 99, 96]))
    market = list(zip(days, [100, 100, 100, 100, 100, 100, 100]))
    check = judge("up", "2026-11-03T15:00:00+00:00", stock, market)     # baseline: the 2 Nov close
    assert check["d1"] == {"status": "flat", "to": "2026-11-03", "excess": 0.0}
    assert check["d5"]["status"] == "wrong" and check["d5"]["to"] == "2026-11-07"
    # Only two trading days after the story: the 5-day window is not due yet.
    assert judge("up", "2026-11-06T22:00:00+00:00", stock, market)["d5"]["status"] == "early"


def test_export_refuses_without_market_prices(tmp_path):
    import pytest

    with pytest.raises(SystemExit):
        build(db.connect(tmp_path / "empty.db"))


def test_archive_keeps_stories_that_leave_the_site(tmp_path, monkeypatch):
    """Stories older than the site window stay in the archive and in the scorecard."""
    from backend import archive, export_site_data
    from backend.seed import seed_archive

    conn = db.connect(tmp_path / "a.db")
    conn.execute("INSERT INTO price (ticker, day, close, open, high, low) VALUES ('SPY', '2023-11-13', 1, 1, 1, 1)")
    for n in range(5):
        rows, _ = transform([{"headline": f"Boeing story number {n} about new jet orders", "datetime": 1700000000 + n,
                              "source": "X", "summary": "", "url": "u"}])
        db.upsert_news(conn, rows)
    conn.commit()
    monkeypatch.setattr(export_site_data, "MAX_STORIES", 2)
    out = build(conn)
    assert len(out["stories"]) == 2 and out["history"]["stories"] == 5

    folder = tmp_path / "archive"
    assert archive.write(conn, folder)["stories"] == 5
    assert archive.write(conn, folder)["files_changed"] == 0  # unchanged data leaves the files alone
    fresh = db.connect(tmp_path / "b.db")
    assert seed_archive(fresh, archive.load(folder))["stories"] == 5
