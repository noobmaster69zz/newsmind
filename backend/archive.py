"""Long-term memory: every story, its tone and Claude's read, in monthly JSON-lines files.

The site only shows the newest few hundred stories, but the track record must cover all
of them: a call can only be judged five trading days after its story, long after that
story has left the site. Each scheduled run starts with an empty database, loads these
files back in (backend/seed.py), and rewrites them at the end (backend/export_site_data.py).

Files live in data/archive/YYYY-MM.jsonl, one story per line, oldest first.

Run once to rebuild the archive from every snapshot in the git history:
    python -m backend.archive --backfill
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "data" / "archive"


def story_records(conn, limit: int | None = None) -> list[dict]:
    """Every story with its tone and Claude's read, newest first. No price checks: those are recomputed."""
    sql = ("SELECT n.id, n.source, n.headline, n.summary, n.url, n.published_at, s.score, s.label, "
           "i.summary AS read, i.model AS read_model "
           "FROM news n LEFT JOIN sentiment s ON s.news_id = n.id LEFT JOIN impact i ON i.news_id = n.id "
           "ORDER BY n.published_at DESC, n.id")
    rows = conn.execute(sql + (" LIMIT ?" if limit else ""), (limit,) if limit else ()).fetchall()
    records = []
    for r in rows:
        tickers = [t["ticker"] for t in conn.execute(
            "SELECT ticker FROM news_ticker WHERE news_id = ? ORDER BY ticker", (r["id"],))]
        impact = None
        if r["read"] is not None:
            impact = {"summary": r["read"], "model": r["read_model"], "effects": [dict(e) for e in conn.execute(
                "SELECT ticker, direction, confidence, reason, link, evidence, counter FROM impact_effect "
                "WHERE news_id = ? ORDER BY CASE confidence WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, ticker",
                (r["id"],))]}
        records.append({
            "id": r["id"],
            "source": r["source"],
            "headline": r["headline"],
            "summary": r["summary"],
            "url": r["url"],
            "publishedAt": r["published_at"],
            "tone": None if r["score"] is None else round(r["score"], 3),
            "toneLabel": r["label"],
            "tickers": tickers,
            "impact": impact,
        })
    return records


def write(conn, folder: Path = ARCHIVE) -> dict:
    """Rewrite the monthly files from the database. A file is only touched if its contents changed."""
    folder.mkdir(parents=True, exist_ok=True)
    months: dict[str, list[dict]] = {}
    for record in reversed(story_records(conn)):  # oldest first
        months.setdefault(record["publishedAt"][:7], []).append(record)
    changed = 0
    for month, records in months.items():
        path = folder / f"{month}.jsonl"
        text = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in records)
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8", newline="\n")
            changed += 1
    return {"months": len(months), "stories": sum(len(r) for r in months.values()), "files_changed": changed}


def load(folder: Path = ARCHIVE) -> list[dict]:
    """Every archived story, oldest first."""
    records = []
    for path in sorted(folder.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                records.append(json.loads(line))
    return records


def backfill_from_git() -> dict:
    """Recover stories from every events.json ever committed and write them to the archive."""
    from backend import db
    from backend.seed import seed

    revs = subprocess.run(["git", "log", "--format=%H", "--", "frontend/data/events.json"],
                          cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    conn = db.connect(":memory:")
    for rev in revs:  # newest first, so the richest version of each story is the one kept
        blob = subprocess.run(["git", "show", f"{rev}:frontend/data/events.json"],
                              cwd=ROOT, capture_output=True, check=True).stdout
        seed(conn, json.loads(blob.decode("utf-8")))
    return {"snapshots": len(revs), **write(conn)}


if __name__ == "__main__":
    if "--backfill" in sys.argv:
        print(backfill_from_git())
    else:
        print(__doc__)
