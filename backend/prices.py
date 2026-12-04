"""Daily closing prices, and the check of Claude's calls against them.

A call is judged on the stock's move since the story, measured against the S&P 500
(SPY) over the same days, so a stock that rises with the whole market does not
count as Claude being right.

Run:  python -m backend.prices
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from backend.agents.entity import companies

MARKET = "SPY"
US_CLOSE_UTC_HOUR = 21   # 16:00 New York in winter; close enough for a daily check
WINDOWS = (1, 5)         # fixed horizons, in trading days
FLAT_BAND = 0.5          # percentage points: moves inside this band count as "flat", not right or wrong


MARKET_FALLBACK = "^GSPC"  # the S&P 500 index itself, used if the SPY fund's prices do not come back
RETRIES = 3


def _rows(frame, ticker: str) -> list[tuple]:
    frame = frame.dropna(subset=["Close"])
    return [(ticker, day.strftime("%Y-%m-%d"), float(bar["Close"]), float(bar["Open"]), float(bar["High"]),
             float(bar["Low"])) for day, bar in frame.iterrows()]


def fetch(conn, period: str = "1y") -> int:
    """Pull a year of daily bars (open, high, low, close) for every tracked ticker plus the market.

    Yahoo Finance sometimes drops a ticker from a batch download without raising an error.
    Missing tickers are retried one at a time. The market series is essential, since every
    call is judged against it, so if it still cannot be fetched this raises instead of letting
    the export publish a scorecard in which every call is unscored.
    """
    import time

    import yfinance as yf  # imported lazily: only this step needs it

    log = logging.getLogger("newsmind.prices")
    wanted = sorted(companies()) + [MARKET]
    rows: dict[str, list[tuple]] = {}
    batch = yf.download(wanted, period=period, interval="1d", auto_adjust=True, progress=False)
    for ticker in getattr(batch.get("Close"), "columns", []):
        got = _rows(batch.xs(ticker, axis=1, level=1), ticker)
        if got:
            rows[ticker] = got

    for ticker in [t for t in wanted if t not in rows]:
        sources = [ticker] + ([MARKET_FALLBACK] if ticker == MARKET else [])
        for source in sources:
            for attempt in range(RETRIES):
                frame = yf.download(source, period=period, interval="1d", auto_adjust=True, progress=False,
                                    multi_level_index=False)
                got = _rows(frame, ticker) if not frame.empty else []
                if got:
                    rows[ticker] = got
                    if source != ticker:
                        log.warning("%s missing: used %s in its place", ticker, source)
                    break
                time.sleep(2 * (attempt + 1))
            if ticker in rows:
                break
        if ticker not in rows:
            log.warning("no prices for %s after %d tries", ticker, RETRIES)

    if MARKET not in rows:
        raise RuntimeError("Market prices (SPY) could not be fetched, so calls cannot be checked. "
                           "Stopping so the last good snapshot stays live.")
    flat = [r for group in rows.values() for r in group]
    conn.executemany("INSERT OR REPLACE INTO price (ticker, day, close, open, high, low) VALUES (?,?,?,?,?,?)", flat)
    conn.commit()
    return len(flat)


def bars(conn, ticker: str) -> list[list]:
    """Daily bars as [day, open, high, low, close], oldest first, for the site's price chart."""
    return [[r["day"], round(r["open"], 2), round(r["high"], 2), round(r["low"], 2), round(r["close"], 2)]
            for r in conn.execute("SELECT day, open, high, low, close FROM price WHERE ticker = ? AND open IS NOT NULL "
                                  "ORDER BY day", (ticker,))]


def series(conn, ticker: str) -> list[tuple[str, float]]:
    return [(r["day"], r["close"]) for r in conn.execute(
        "SELECT day, close FROM price WHERE ticker = ? ORDER BY day", (ticker,))]


def baseline_day(published_at: str, days: list[str]) -> str | None:
    """The last close the market had already printed when the story came out."""
    when = datetime.fromisoformat(published_at).astimezone(timezone.utc)
    day = when.strftime("%Y-%m-%d")
    after_close = when.hour >= US_CLOSE_UTC_HOUR
    known = [d for d in days if d < day or (d == day and after_close)]
    return known[-1] if known else None


def _window(direction: str, stock_by_day: dict, market_by_day: dict, base: str, later: list[str], n: int) -> dict:
    """The call judged exactly n trading days after the story, or 'early' if that day has not happened yet."""
    if len(later) < n:
        return {"status": "early"}
    day = later[n - 1]
    excess = ((stock_by_day[day] / stock_by_day[base]) - (market_by_day[day] / market_by_day[base])) * 100
    if direction == "mixed":
        status = "unscored"
    elif abs(excess) < FLAT_BAND:
        status = "flat"
    else:
        status = "right" if (excess > 0) == (direction == "up") else "wrong"
    return {"status": status, "to": day, "excess": round(excess, 2)}


def judge(direction: str, published_at: str, stock: list[tuple[str, float]],
          market: list[tuple[str, float]]) -> dict:
    """Compare one call with the price move since the story.

    status: right | wrong | flat | early (no trading day since) | unscored (a 'mixed' call or no prices)
    """
    stock_by_day, market_by_day = dict(stock), dict(market)
    days = sorted(set(stock_by_day) & set(market_by_day))
    base = baseline_day(published_at, days)
    if not base:
        return {"status": "unscored"}
    later = [d for d in days if d > base]
    # Fixed windows: the same horizon for every call, so results are comparable across stories.
    windows = {f"d{n}": _window(direction, stock_by_day, market_by_day, base, later, n) for n in WINDOWS}
    if not later:
        return {"status": "early", "from": base, **windows}
    last = later[-1]
    stock_move = (stock_by_day[last] / stock_by_day[base] - 1) * 100
    market_move = (market_by_day[last] / market_by_day[base] - 1) * 100
    excess = stock_move - market_move
    if direction == "mixed":
        status = "unscored"
    elif abs(excess) < FLAT_BAND:
        status = "flat"
    else:
        status = "right" if (excess > 0) == (direction == "up") else "wrong"
    return {"status": status, "from": base, "to": last, "days": len(later),
            "stock": round(stock_move, 2), "market": round(market_move, 2), "excess": round(excess, 2), **windows}


if __name__ == "__main__":
    from backend import db

    print({"price_rows": fetch(db.connect())})
