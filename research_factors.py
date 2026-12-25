"""On-demand research snapshots, separate from historical signals and orders."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import math
import re
import threading
import time

_cache = {}
_lock = threading.Lock()


def parse_symbols(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= 5:
        raise ValueError("請提供 1 至 5 個股票代碼")
    if any(not isinstance(s, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,19}", s) for s in raw):
        raise ValueError("請使用完整代碼，例如 2330.TW")
    return list(dict.fromkeys(s.upper() for s in raw))


def _number(value):
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError, OverflowError):
        return None


def snapshot(symbol, info):
    row = {"symbol": symbol, "currency": info.get("financialCurrency") or "—",
           "sector": info.get("sector") or "—",
           "fetched": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    for key in ("revenueGrowth", "profitMargins", "returnOnEquity", "trailingPE",
                "freeCashflow", "totalDebt", "debtToEquity", "earningsGrowth",
                "fiftyDayAverage", "twoHundredDayAverage"):
        row[key] = _number(info.get(key))
    fast, slow = row["fiftyDayAverage"], row["twoHundredDayAverage"]
    row["trend"] = fast / slow - 1 if fast and slow and slow > 0 else None
    end = _number(info.get("mostRecentQuarter"))
    row["period"] = (datetime.fromtimestamp(end, timezone.utc).date().isoformat()
                     if end and 0 < end < 4102444800 else None)
    row["flags"] = [
        label for key, label in (("revenueGrowth", "營收衰退"), ("earningsGrowth", "獲利衰退"),
                                 ("profitMargins", "淨利率為負"), ("freeCashflow", "自由現金流為負"))
        if row[key] is not None and row[key] < 0
    ]
    row["missing"] = [k for k in ("revenueGrowth", "returnOnEquity", "trailingPE", "trend",
                                   "freeCashflow", "totalDebt", "profitMargins") if row[k] is None]
    row["available"] = len(row["missing"]) < 7
    return row


def _load(symbol):
    with _lock:
        cached = _cache.get(symbol)
        if cached and time.monotonic() < cached[0]:
            return cached[1]
    try:
        import yfinance as yf
        row = snapshot(symbol, yf.Ticker(symbol).get_info() or {})
    except Exception:
        row = snapshot(symbol, {})
    with _lock:
        if len(_cache) >= 128:
            _cache.pop(next(iter(_cache)))
        _cache[symbol] = (time.monotonic() + (900 if row["available"] else 60), row)
    return row


def compare(raw):
    symbols = parse_symbols(raw)
    with ThreadPoolExecutor(max_workers=3) as pool:
        return list(pool.map(_load, symbols))
