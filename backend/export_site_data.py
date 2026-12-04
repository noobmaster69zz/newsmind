"""Export a snapshot of the database for the static site (frontend/data/events.json).

The site shows the newest stories; the scorecard covers every story in the archive
(data/archive/), which this step also rewrites. backend/seed.py loads both back into
an empty database at the start of the next run, so nothing is processed (or paid for) twice.

Run:  python -m backend.export_site_data
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from backend import archive, db, prices
from backend.agents.entity import companies
from backend.agents.impact import MARKET_KEY, prompt_source

OUT = Path(__file__).resolve().parents[1] / "frontend" / "data" / "events.json"
MARKS_OUT = OUT.with_name("marks.json")  # every story per company, for chart markers and records
BARS_OUT = OUT.with_name("bars.json")  # a year of daily bars per company, loaded only when a profile opens
MAX_STORIES = 400  # newest stories kept on the site
CHART_DAYS = 22    # closes kept per ticker for the price charts
ID_LEN = 12        # short ids keep the file small; seed.py rebuilds the full id from the headline


def build(conn) -> dict:
    market = prices.series(conn, prices.MARKET)
    if not market:
        raise SystemExit("No market prices in the database: run `python -m backend.prices` first. "
                         "Refusing to publish a snapshot in which every call is unscored.")
    closes = {t: prices.series(conn, t) for t in companies()}
    blank = {"right": 0, "wrong": 0, "flat": 0, "early": 0, "unscored": 0}
    tally = {**blank, "d1": dict(blank), "d5": dict(blank)}
    # Judge every call ever made, then show only the newest stories on the site.
    every = archive.story_records(conn)
    calls = 0
    for record in every:
        for effect in (record["impact"] or {}).get("effects", []):
            effect["check"] = prices.judge(effect["direction"], record["publishedAt"],
                                           closes.get(effect["ticker"], []), market)
            tally[effect["check"]["status"]] += 1
            for window in ("d1", "d5"):
                tally[window][effect["check"].get(window, {"status": "unscored"})["status"]] += 1
            calls += 1
    stories = [{**record, "id": record["id"][:ID_LEN]} for record in every[:MAX_STORIES]]
    marks = build_marks(every)

    briefs, digest = {}, None
    for b in conn.execute("SELECT key, body, source_hash, model, created_at FROM brief"):
        entry = {**json.loads(b["body"]), "model": b["model"], "writtenAt": b["created_at"], "hash": b["source_hash"]}
        if b["key"] == MARKET_KEY:
            digest = entry
        else:
            briefs[b["key"]] = entry

    used = {t for s in stories for t in s["tickers"]}
    used |= {e["ticker"] for s in stories if s["impact"] for e in s["impact"]["effects"]}
    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "companies": {t: {"name": c["name"], "sector": c["sector"]}
                      for t, c in companies().items() if t in used},
        "market": digest,
        "briefs": briefs,
        "scorecard": tally,
        "history": {"stories": len(every), "calls": calls,
                    "since": every[-1]["publishedAt"][:10] if every else None},
        "pipeline": {"prompts": prompt_source()},
        "prices": {t: [[d, round(c, 2)] for d, c in rows[-CHART_DAYS:]]
                   for t, rows in {**closes, prices.MARKET: market}.items() if rows and (t in used or t == prices.MARKET)},
        "stories": stories,
        "_marks": marks,
    }


def build_marks(records: list[dict]) -> dict:
    """Every story about each company, compact, oldest first: what the price chart pins to its bars.

    Each entry is [publishedAt, headline, url, source, direction, id]. direction is Claude's call
    for that company on that story (up, down, mixed) or null when the story only names it.
    record counts how Claude's calls on each company have turned out across the whole archive.
    """
    news: dict[str, list] = {}
    record: dict[str, dict] = {}
    for r in reversed(records):
        effects = {e["ticker"]: e for e in (r["impact"] or {}).get("effects", [])}
        for t in sorted(set(r["tickers"]) | set(effects)):
            e = effects.get(t)
            news.setdefault(t, []).append([r["publishedAt"], r["headline"], r["url"], r["source"],
                                           e["direction"] if e else None, r["id"][:ID_LEN]])
            if e:
                tally = record.setdefault(t, {"calls": 0, "right": 0, "wrong": 0, "d5right": 0, "d5wrong": 0})
                tally["calls"] += 1
                status = e["check"]["status"]
                if status in ("right", "wrong"):
                    tally[status] += 1
                d5 = e["check"].get("d5", {}).get("status")
                if d5 in ("right", "wrong"):
                    tally["d5" + d5] += 1
    return {"news": news, "record": record}


def build_bars(conn, tickers) -> dict:
    return {"generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "bars": {t: rows for t in sorted(tickers) if (rows := prices.bars(conn, t))}}


if __name__ == "__main__":
    conn = db.connect()
    data = build(conn)
    marks = data.pop("_marks")
    MARKS_OUT.write_text(json.dumps({"generatedAt": data["generatedAt"], **marks}, ensure_ascii=False,
                                    separators=(",", ":")), encoding="utf-8")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    bar_data = build_bars(conn, list(data["companies"]) + [prices.MARKET])
    print({"archive": archive.write(conn)})
    BARS_OUT.write_text(json.dumps(bar_data, separators=(",", ":")), encoding="utf-8")
    print({
        "stories": len(data["stories"]),
        "tagged": sum(1 for s in data["stories"] if s["tickers"]),
        "read_by_claude": sum(1 for s in data["stories"] if s["impact"]),
        "briefs": len(data["briefs"]),
        "market_digest": bool(data["market"]),
        "scorecard": data["scorecard"],
        "history": data["history"],
        "prompts": data["pipeline"]["prompts"],
    })
