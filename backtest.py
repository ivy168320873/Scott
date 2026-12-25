"""
Backtesting engine.
Receives OHLCV list from the frontend and simulates multiple strategies.
No look-ahead bias: signals generated from day i are executed at day i+1 open.
Commission: 0.1% per trade (buy + sell).
"""
from __future__ import annotations
import math
from typing import Any

# ── Indicator helpers (pure Python, no pandas) ────────────────────────────────

def _ema(arr: list, period: int) -> list:
    k = 2 / (period + 1)
    out = [None] * len(arr)
    s, cnt = 0.0, 0
    for i, v in enumerate(arr):
        if v is None:
            continue
        if cnt < period:
            s += v; cnt += 1
            if cnt == period:
                out[i] = s / period
        else:
            out[i] = v * k + (out[i - 1] or v) * (1 - k)
    return out


def _sma(arr: list, period: int) -> list:
    out = [None] * len(arr)
    for i in range(period - 1, len(arr)):
        sl = arr[i - period + 1:i + 1]
        if None in sl:
            continue
        out[i] = sum(sl) / period
    return out


def _rsi(closes: list, period: int = 14) -> list:
    out = [None] * len(closes)
    avg_gain = avg_loss = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        if d > 0: avg_gain += d
        else:     avg_loss -= d
    avg_gain /= period; avg_loss /= period
    rs = avg_gain / avg_loss if avg_loss else float('inf')
    out[period] = 100 - 100 / (1 + rs)
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(d, 0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-d, 0)) / period
        rs = avg_gain / avg_loss if avg_loss else 100
        out[i] = 100 - 100 / (1 + rs)
    return out


def _macd(closes: list, fast=12, slow=26, signal=9):
    ef = _ema(closes, fast)
    es = _ema(closes, slow)
    ml = [ef[i] - es[i] if ef[i] is not None and es[i] is not None else None for i in range(len(closes))]
    sl = _ema(ml, signal)
    hist = [ml[i] - sl[i] if ml[i] is not None and sl[i] is not None else None for i in range(len(closes))]
    return ml, sl, hist


def _bb(closes: list, period=20, std_dev=2):
    mid = _sma(closes, period)
    upper = [None] * len(closes)
    lower = [None] * len(closes)
    pct_b = [None] * len(closes)
    for i in range(period - 1, len(closes)):
        sl = closes[i - period + 1:i + 1]
        if None in sl or mid[i] is None:
            continue
        std = math.sqrt(sum((v - mid[i]) ** 2 for v in sl) / period)
        upper[i] = mid[i] + std_dev * std
        lower[i] = mid[i] - std_dev * std
        rng = upper[i] - lower[i]
        pct_b[i] = (closes[i] - lower[i]) / rng if rng > 0 else 0.5
    return upper, mid, lower, pct_b


# ── Trade simulation (standard) ──────────────────────────────────────────────

COMMISSION = 0.001   # 0.1% per leg


def _commission_rate(cost_params: dict | None) -> float:
    if not cost_params or "base_commission" not in cost_params:
        return COMMISSION
    try:
        return min(max(float(cost_params["base_commission"]), 0.0), 0.05)
    except (TypeError, ValueError):
        return COMMISSION


def _simulate(opens: list, closes: list, dates: list, buy_sig: list, sell_sig: list,
              initial: float = 100_000.0,
              cost_params: dict | None = None) -> dict:
    """Long-only simulation with next-bar execution.

    A signal calculated from bar ``i`` is filled at bar ``i + 1`` open.  This
    prevents the strategy from using a closing price before that close exists.
    """
    equity = [initial] * len(closes)
    commission = _commission_rate(cost_params)
    cash = initial
    position = 0.0
    entry_price = 0.0
    entry_idx = 0
    trades = []

    for i, c in enumerate(closes):
        open_price = opens[i] if i < len(opens) and opens[i] > 0 else c

        # Execute yesterday's decision at today's first tradable price.
        if i > 0 and position > 0 and sell_sig[i - 1]:
            proceeds = position * open_price * (1 - commission)
            pnl_pct = (
                open_price * (1 - commission)
                / (entry_price * (1 + commission))
                - 1
            ) * 100
            trades.append({
                "entry_date":   dates[entry_idx],
                "exit_date":    dates[i],
                "entry_price":  round(entry_price, 4),
                "exit_price":   round(open_price, 4),
                "pnl_pct":      round(pnl_pct, 2),
                "holding_days": i - entry_idx,
                "win":          pnl_pct > 0,
                "entry_idx":    entry_idx,
                "exit_idx":     i,
                "entry_signal_idx": entry_idx - 1,
                "exit_signal_idx": i - 1,
            })
            cash = proceeds
            position = 0.0

        if i > 0 and position == 0 and buy_sig[i - 1]:
            position = cash / (open_price * (1 + commission))
            entry_price = open_price
            entry_idx = i
            cash = 0.0

        equity[i] = cash + position * c

        # A final close is explicit liquidation, not a signal fill.
        if position > 0 and i == len(closes) - 1:
            proceeds = position * c * (1 - commission)
            pnl_pct = (
                c * (1 - commission)
                / (entry_price * (1 + commission))
                - 1
            ) * 100
            trades.append({
                "entry_date":   dates[entry_idx],
                "exit_date":    dates[i],
                "entry_price":  round(entry_price, 4),
                "exit_price":   round(c, 4),
                "pnl_pct":      round(pnl_pct, 2),
                "holding_days": i - entry_idx,
                "win":          pnl_pct > 0,
                "entry_idx":    entry_idx,
                "exit_idx":     i,
                "entry_signal_idx": entry_idx - 1,
                "exit_signal_idx": i,
                "forced_exit": True,
            })
            cash = proceeds
            position = 0.0
            equity[i] = cash

    return {"trades": trades, "equity": equity}


def _simulate_partial(
    opens: list, closes: list, highs: list, lows: list, dates: list,
    entries: list,   # list of (idx, entry_price, stop, r1_target, r2_target)
    initial: float = 100_000.0,
    protect_r: float = 0.7,   # move stop to +0.15R when price reaches this R
    cost_params: dict | None = None,
) -> dict:
    """
    Advanced simulation with partial exits + profit protection:
    - Leg 1 (50%): exit at R1 target (locks profit)
    - Leg 2 (50%): target R2 or trail with 2× ATR; stop moves to breakeven once R1 is hit
    - Profit protection: when price reaches protect_r × R1, stop → entry + 0.15 × risk
    - Time stop: exit if < 0.3R gain after TIME_STOP_DAYS
    """
    TIME_STOP_DAYS = 12

    equity = [initial] * len(closes)
    commission = _commission_rate(cost_params)
    cash = initial
    trades = []

    pos1 = pos2 = 0.0       # shares in leg1, leg2
    ep = 0.0                 # entry price
    stop = 0.0              # current stop
    initial_risk = 0.0
    r1 = r2 = 0.0           # targets
    entry_idx = 0
    leg1_closed = False

    entry_set = {e[0]: e for e in entries}

    for i in range(len(closes)):
        c = closes[i]
        open_price = opens[i] if i < len(opens) and opens[i] > 0 else c
        lo, hi = lows[i], highs[i]
        equity[i] = cash + (pos1 + pos2) * c

        # ── Open new position ────────────────────────────────────────────────
        if pos1 == pos2 == 0 and i > 0 and (i - 1) in entry_set:
            _, signal_ep, stp, tgt1, tgt2 = entry_set[i - 1]
            ep = open_price
            initial_risk = max(signal_ep - stp, signal_ep * 0.001)
            stop = ep - initial_risk
            r1 = ep + max(tgt1 - signal_ep, initial_risk)
            r2 = max(r1, ep + max(tgt2 - signal_ep, initial_risk))
            budget = cash * 0.98
            total_shares = budget / (ep * (1 + commission))
            pos1 = total_shares / 2
            pos2 = total_shares / 2
            entry_idx = i
            leg1_closed = False
            cash -= (pos1 + pos2) * ep * (1 + commission)
            cash = max(cash, 0)
            equity[i] = cash + (pos1 + pos2) * c

        if pos1 + pos2 > 0:
            risk_amt = initial_risk
            days_held = i - entry_idx

            # When a stop and target are both touched in one daily candle, the
            # event order is unknowable.  Assume the adverse event happened
            # first, including gap-through slippage at the open.
            if lo <= stop and stop > 0:
                exit_p = min(open_price, stop)
                for px, label in ((pos1, "L1"), (pos2, "L2")):
                    if px > 0:
                        proceeds = px * exit_p * (1 - commission)
                        pnl = (
                            exit_p * (1 - commission)
                            / (ep * (1 + commission))
                            - 1
                        ) * 100
                        cash += proceeds
                        trades.append({
                            "entry_date": dates[entry_idx],
                            "exit_date": dates[i],
                            "entry_price": round(ep, 4),
                            "exit_price": round(exit_p, 4),
                            "pnl_pct": round(pnl, 2),
                            "holding_days": days_held,
                            "win": pnl > 0,
                            "leg": label,
                            "entry_idx": entry_idx,
                            "exit_idx": i,
                            "entry_signal_idx": entry_idx - 1,
                            "price_locked": True,
                            "allocation_fraction": 0.49,
                        })
                pos1 = pos2 = 0.0
                equity[i] = cash
                continue

            # Profit protection: when price reaches protect_r × risk, lock in +0.15R
            if not leg1_closed and protect_r and risk_amt > 0:
                protect_price = ep + risk_amt * protect_r
                if hi >= protect_price:
                    lock_stop = ep + risk_amt * 0.15
                    if lock_stop > stop:
                        stop = lock_stop

            # Leg 1: exit at R1 target
            if not leg1_closed and hi >= r1 and pos1 > 0:
                proceeds = pos1 * r1 * (1 - commission)
                pnl1 = (r1 * (1 - commission) / (ep * (1 + commission)) - 1) * 100
                cash += proceeds
                trades.append({
                    "entry_date":   dates[entry_idx],
                    "exit_date":    dates[i],
                    "entry_price":  round(ep, 4),
                    "exit_price":   round(r1, 4),
                    "pnl_pct":      round(pnl1, 2),
                    "holding_days": days_held,
                    "win":          pnl1 > 0,
                    "leg":          "L1",
                    "entry_idx":    entry_idx,
                    "exit_idx":     i,
                    "entry_signal_idx": entry_idx - 1,
                    "price_locked": True,
                    "allocation_fraction": 0.49,
                })
                pos1 = 0.0
                leg1_closed = True
                # Move stop to breakeven + 0.2R for remaining leg
                stop = max(stop, ep + risk_amt * 0.2)
                equity[i] = cash + pos2 * c

            # Leg 2: trail stop update
            if pos2 > 0:
                new_trail = c - risk_amt * 2.0
                stop = max(stop, new_trail)

            # Time stop: exit if < 0.3R gain after TIME_STOP_DAYS
            time_exit = days_held >= TIME_STOP_DAYS and (c - ep) < risk_amt * 0.3

            # Close-based time exit or explicit final liquidation.
            forced = i == len(closes) - 1

            target_hit = leg1_closed and hi >= r2
            if target_hit or time_exit or forced:
                exit_p = r2 if target_hit else c
                for px, label in [(pos1, "L1"), (pos2, "L2")]:
                    if px > 0:
                        proceeds = px * exit_p * (1 - commission)
                        pnl = (
                            exit_p * (1 - commission)
                            / (ep * (1 + commission))
                            - 1
                        ) * 100
                        cash += proceeds
                        trades.append({
                            "entry_date":   dates[entry_idx],
                            "exit_date":    dates[i],
                            "entry_price":  round(ep, 4),
                            "exit_price":   round(exit_p, 4),
                            "pnl_pct":      round(pnl, 2),
                            "holding_days": days_held,
                            "win":          pnl > 0,
                            "leg":          label,
                            "entry_idx":    entry_idx,
                            "exit_idx":     i,
                            "entry_signal_idx": entry_idx - 1,
                            "price_locked": True,
                            "allocation_fraction": 0.49,
                        })
                pos1 = pos2 = 0.0
                equity[i] = cash

    return {"trades": trades, "equity": equity}


# ── Max drawdown ───────────────────────────────────────────────────────────────

def _max_drawdown(equity: list) -> float:
    peak = equity[0]
    max_dd = 0.0
    for v in equity:
        if v > peak:
            peak = v
        dd = (v - peak) / peak * 100
        if dd < max_dd:
            max_dd = dd
    return round(max_dd, 2)


def _sharpe(equity: list, risk_free=0.02) -> float:
    if len(equity) < 2:
        return 0.0
    rets = [(equity[i] / equity[i - 1] - 1) for i in range(1, len(equity))
            if equity[i - 1] > 0 and equity[i] != equity[i - 1]]
    if len(rets) < 5:
        return 0.0
    rf_daily = risk_free / 252
    excess = [r - rf_daily for r in rets]
    mean_e = sum(excess) / len(excess)
    variance = sum((r - mean_e) ** 2 for r in excess) / len(excess)
    std = math.sqrt(variance) if variance > 0 else 0
    if std == 0:
        return 0.0
    return round(mean_e / std * math.sqrt(252), 2)


def _sortino(equity: list, risk_free=0.02) -> float:
    """Sortino ratio — only penalises downside volatility."""
    if len(equity) < 2:
        return 0.0
    rets = [(equity[i] / equity[i - 1] - 1) for i in range(1, len(equity))
            if equity[i - 1] > 0 and equity[i] != equity[i - 1]]
    if len(rets) < 5:
        return 0.0
    rf_daily = risk_free / 252
    excess = [r - rf_daily for r in rets]
    mean_e = sum(excess) / len(excess)
    downside = [r for r in excess if r < 0]
    if not downside:
        return 9.99
    down_var = sum(r ** 2 for r in downside) / len(downside)
    down_std = math.sqrt(down_var)
    if down_std == 0:
        return 9.99
    return round(mean_e / down_std * math.sqrt(252), 2)


def _calmar(equity: list, initial: float) -> float:
    """Calmar ratio = annualised return / max drawdown."""
    n_days = len(equity)
    if n_days < 2:
        return 0.0
    annual_ret = ((equity[-1] / initial) ** (252 / n_days) - 1) * 100
    mdd = abs(_max_drawdown(equity))
    return round(annual_ret / mdd, 2) if mdd > 0 else 9.99


def _stats(trades: list, equity: list, initial: float, closes: list, dates: list) -> dict:
    total_ret = (equity[-1] / initial - 1) * 100
    n_days = len(closes)
    annual_ret = ((equity[-1] / initial) ** (252 / max(n_days, 1)) - 1) * 100

    wins = [t for t in trades if t["win"]]
    losses = [t for t in trades if not t["win"]]
    win_rate = len(wins) / len(trades) * 100 if trades else 0
    avg_win = sum(t["pnl_pct"] for t in wins) / len(wins) if wins else 0
    avg_loss = sum(t["pnl_pct"] for t in losses) / len(losses) if losses else 0
    gross_profit = sum(t["pnl_pct"] for t in wins)
    gross_loss = abs(sum(t["pnl_pct"] for t in losses))
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else float('inf')
    avg_holding = sum(t["holding_days"] for t in trades) / len(trades) if trades else 0

    # buy & hold
    bh_ret = (closes[-1] / closes[0] - 1) * 100
    bh_equity = [initial * (c / closes[0]) for c in closes]

    # Consecutive wins/losses
    max_consec_win = max_consec_loss = cur_w = cur_l = 0
    for t in trades:
        if t["win"]:  cur_w += 1; cur_l = 0
        else:         cur_l += 1; cur_w = 0
        max_consec_win  = max(max_consec_win,  cur_w)
        max_consec_loss = max(max_consec_loss, cur_l)

    # Expectancy per trade (in %)
    expectancy = round(win_rate / 100 * avg_win + (1 - win_rate / 100) * avg_loss, 2) if trades else 0

    return {
        "total_return":       round(total_ret, 2),
        "annual_return":      round(annual_ret, 2),
        "win_rate":           round(win_rate, 1),
        "num_trades":         len(trades),
        "avg_win":            round(avg_win, 2),
        "avg_loss":           round(avg_loss, 2),
        "profit_factor":      round(profit_factor, 2) if profit_factor != float('inf') else 999,
        "max_drawdown":       _max_drawdown(equity),
        "sharpe":             _sharpe(equity),
        "sortino":            _sortino(equity),
        "calmar":             _calmar(equity, initial),
        "expectancy":         expectancy,
        "max_consec_win":     max_consec_win,
        "max_consec_loss":    max_consec_loss,
        "avg_holding":        round(avg_holding, 1),
        "bh_return":          round(bh_ret, 2),
        "bh_equity":          bh_equity,
    }


# ── Strategy entry points ─────────────────────────────────────────────────────

def _run(ohlcv, buy_sig, sell_sig, initial=100_000.0, cost_params: dict | None = None):
    closes = [d["close"] for d in ohlcv]
    opens  = [d.get("open", d["close"]) for d in ohlcv]
    dates  = [d["date"]  for d in ohlcv]
    sim = _simulate(opens, closes, dates, buy_sig, sell_sig, initial, cost_params=cost_params)
    stats = _stats(sim["trades"], sim["equity"], initial, closes, dates)
    return {**sim, **stats}


def strategy_rsi(ohlcv: list, period=14, buy_thr=30, sell_thr=70, cost_params: dict | None = None) -> dict:
    """Buy when RSI exits oversold (crosses UP through buy_thr). Sell when RSI exits overbought."""
    closes = [d["close"] for d in ohlcv]
    rsi = _rsi(closes, period)
    in_pos = False
    buy_sig  = [False] * len(closes)
    sell_sig = [False] * len(closes)
    for i in range(1, len(closes)):
        prev, curr = rsi[i - 1], rsi[i]
        if prev is None or curr is None:
            continue
        # Buy: RSI crosses UP through buy_thr (exits oversold zone)
        if not in_pos and prev < buy_thr and curr >= buy_thr:
            buy_sig[i] = True; in_pos = True
        # Sell: RSI crosses DOWN through sell_thr (exits overbought zone)
        elif in_pos and prev > sell_thr and curr <= sell_thr:
            sell_sig[i] = True; in_pos = False
    return _run(ohlcv, buy_sig, sell_sig, cost_params=cost_params)


def strategy_macd(ohlcv: list, fast=12, slow=26, signal=9, cost_params: dict | None = None) -> dict:
    closes = [d["close"] for d in ohlcv]
    _, _, hist = _macd(closes, fast, slow, signal)
    in_pos = False
    buy_sig  = [False] * len(closes)
    sell_sig = [False] * len(closes)
    for i in range(1, len(closes)):
        prev, curr = hist[i - 1], hist[i]
        if prev is None or curr is None:
            continue
        if not in_pos and prev <= 0 and curr > 0:
            buy_sig[i] = True; in_pos = True
        elif in_pos and prev >= 0 and curr < 0:
            sell_sig[i] = True; in_pos = False
    return _run(ohlcv, buy_sig, sell_sig, cost_params=cost_params)


def strategy_ma_cross(ohlcv: list, fast=20, slow=60, cost_params: dict | None = None) -> dict:
    """Golden/death cross on SMA fast vs SMA slow."""
    closes = [d["close"] for d in ohlcv]
    fast_ma = _sma(closes, fast)
    slow_ma = _sma(closes, slow)
    in_pos = False
    buy_sig  = [False] * len(closes)
    sell_sig = [False] * len(closes)
    for i in range(1, len(closes)):
        pf, cf = fast_ma[i - 1], fast_ma[i]
        ps, cs = slow_ma[i - 1], slow_ma[i]
        if None in (pf, cf, ps, cs):
            continue
        # Golden cross: fast crosses ABOVE slow
        if not in_pos and pf < ps and cf >= cs:
            buy_sig[i] = True; in_pos = True
        # Death cross: fast crosses BELOW slow
        elif in_pos and pf > ps and cf <= cs:
            sell_sig[i] = True; in_pos = False
    return _run(ohlcv, buy_sig, sell_sig, cost_params=cost_params)


def strategy_bollinger(ohlcv: list, period=20, std_dev=2, cost_params: dict | None = None) -> dict:
    """Buy when price touches lower band (%B < 0.1); sell when it touches upper band (%B > 0.9)."""
    closes = [d["close"] for d in ohlcv]
    upper, mid, lower, pct_b = _bb(closes, period, std_dev)
    in_pos = False
    buy_sig  = [False] * len(closes)
    sell_sig = [False] * len(closes)
    for i in range(1, len(closes)):
        pp, cp = pct_b[i - 1], pct_b[i]
        if pp is None or cp is None:
            continue
        # Enter when price crosses back above lower band (bounce from oversold)
        if not in_pos and pp < 0.1 and cp >= 0.1:
            buy_sig[i] = True; in_pos = True
        # Exit when price crosses back below upper band (reversal from overbought)
        elif in_pos and pp > 0.9 and cp <= 0.9:
            sell_sig[i] = True; in_pos = False
    return _run(ohlcv, buy_sig, sell_sig, cost_params=cost_params)


def strategy_combined(ohlcv: list, rsi_period=14, fast_ma=20, slow_ma=60, cost_params: dict | None = None) -> dict:
    """Multi-indicator: MACD turns positive AND RSI < 60 AND price > fast MA. Sell on reversal."""
    closes = [d["close"] for d in ohlcv]
    rsi    = _rsi(closes, rsi_period)
    _, _, hist = _macd(closes)
    ma20   = _sma(closes, fast_ma)
    in_pos = False
    buy_sig  = [False] * len(closes)
    sell_sig = [False] * len(closes)
    for i in range(1, len(closes)):
        r, h, m, c = rsi[i], hist[i], ma20[i], closes[i]
        ph = hist[i - 1]
        if None in (r, h, m, ph):
            continue
        # Buy: MACD histogram turns positive AND RSI not overbought AND above MA
        if not in_pos and ph <= 0 and h > 0 and r < 65 and c > m:
            buy_sig[i] = True; in_pos = True
        # Sell: MACD histogram turns negative OR RSI very overbought
        elif in_pos and (h < 0 or r > 75):
            sell_sig[i] = True; in_pos = False
    return _run(ohlcv, buy_sig, sell_sig, cost_params=cost_params)


def strategy_decision_core(
    ohlcv: list,
    sm_threshold:  int = 60,    # 主力控盤 min
    bp_threshold:  int = 30,    # 空方壓力 max
    cr_threshold:  int = 55,    # 追高風險 max
    rs_threshold:  int = 60,    # 多週期共振 min (%)
    cost_params: dict | None = None,
    *, _start: int = 0,
) -> dict:
    """
    Decision Core 四模組策略 (mirrors TradingView Pine Script).
    Entry:  sm > sm_threshold AND bp < bp_threshold AND cr < cr_threshold AND resonance >= rs_threshold
    Exit:   cr > 75 OR bp > 65 OR ATR trailing stop hit
    """
    closes  = [d["close"]  for d in ohlcv]
    opens   = [d["open"]   for d in ohlcv]
    highs   = [d["high"]   for d in ohlcv]
    lows    = [d["low"]    for d in ohlcv]
    volumes = [d["volume"] for d in ohlcv]
    n = len(closes)

    # Pre-compute indicators
    rsi_arr   = _rsi(closes)
    _, _, mh  = _macd(closes)
    ema20_arr = _ema(closes, 20)
    ema50_arr = _ema(closes, 50)
    ema100    = _ema(closes, 100)
    ema250    = _ema(closes, 250)
    ema400    = _ema(closes, 400)
    sma20_arr = _sma(closes, 20)
    vol_ma_arr = _sma(volumes, 20)

    # ATR
    atr_arr = [0.0] * n
    for i in range(1, n):
        tr = max(highs[i]-lows[i], abs(highs[i]-closes[i-1]), abs(lows[i]-closes[i-1]))
        atr_arr[i] = tr if i < 14 else (atr_arr[i-1] * 13 + tr) / 14

    # OBV
    obv = [0.0]
    for i in range(1, n):
        obv.append(obv[-1] + volumes[i] if closes[i] > closes[i-1]
                   else obv[-1] - volumes[i] if closes[i] < closes[i-1]
                   else obv[-1])
    obv_ema = _ema(obv, 20)

    buy_sig  = [False] * n
    sell_sig = [False] * n
    in_pos   = False
    trail_stop = 0.0

    for i in range(max(249, _start), n):
        c = closes[i]; rsi = rsi_arr[i]; mhv = mh[i] or 0
        vm = vol_ma_arr[i] or 1; vr = volumes[i] / vm

        # ── Module 1: Smart Money ────────────────────────────────────────────
        oe = obv_ema[i] or 1
        obv_norm   = min(max((obv[i] - oe) / abs(oe) * 100, -50), 50)
        vol_score  = min(vr * 20, 50)
        pc5        = (c - closes[i-5]) / (closes[i-5] or 1) * 100 if i >= 5 else 0
        vol_conf   = min(pc5 * vr * 5, 50) if pc5 > 0 else 0
        smart_money = round(min(max((obv_norm + vol_score + vol_conf) / 3 * 2, 0), 100))

        # ── Module 2: Bear Pressure ─────────────────────────────────────────
        is_dn      = c < opens[i]
        bear_ratio = 100.0 if is_dn else 0.0
        bear_rsi   = (50 - rsi) * 2 if rsi < 50 else 0
        bear_pres  = round(min(bear_ratio * 0.6 + bear_rsi * 0.4, 100))

        # ── Module 3: Chase Risk ────────────────────────────────────────────
        rsi_risk  = (rsi - 70) * 3 if rsi > 70 else 0
        ma20_v    = sma20_arr[i] or c
        dev_risk  = max((c - ma20_v) / ma20_v * 100 * 2, 0)
        chg5      = c - closes[i-5] if i >= 5 else 0
        atr_risk  = min(chg5 / atr_arr[i] * 10, 30) if atr_arr[i] > 0 else 0
        chase_risk = round(min(rsi_risk + dev_risk + atr_risk, 100))

        # ── Module 4: Resonance ─────────────────────────────────────────────
        daily_b   = c > ema20_arr[i] and ema20_arr[i] > ema50_arr[i]
        weekly_b  = ema250[i] is not None and c > ema100[i] and ema100[i] > ema250[i]
        monthly_b = ema400[i] is not None and c > ema400[i]
        resonance = sum([daily_b, weekly_b, monthly_b, mhv > 0, rsi > 50]) * 20

        # ── Entry / Exit ────────────────────────────────────────────────────
        if not in_pos:
            if (smart_money > sm_threshold and bear_pres < bp_threshold
                    and chase_risk < cr_threshold and resonance >= rs_threshold):
                buy_sig[i] = True
                in_pos = True
                trail_stop = c - atr_arr[i] * 1.5
        else:
            # Update trailing stop
            new_trail = c - atr_arr[i] * 1.5
            trail_stop = max(trail_stop, new_trail)

            exit_signal = (
                chase_risk > 75 or
                bear_pres  > 65 or
                c < trail_stop
            )
            if exit_signal:
                sell_sig[i] = True
                in_pos = False

    return _run(ohlcv, buy_sig, sell_sig, cost_params=cost_params)


def strategy_decision_core_v2(
    ohlcv: list,
    sm_threshold:  int = 65,    # 主力控盤 (stricter)
    bp_threshold:  int = 25,    # 空方壓力 max (stricter)
    cr_threshold:  int = 45,    # 追高風險 max (stricter)
    rs_threshold:  int = 80,    # 多週期共振 min (stricter)
    rsi_lo:        int = 45,    # RSI sweet-spot lower
    rsi_hi:        int = 68,    # RSI sweet-spot upper
    atr_stop_mult: float = 1.5, # ATR multiplier for initial stop
    r1_mult:       float = 1.5, # R1 = entry + r1_mult * ATR
    r2_mult:       float = 4.0, # R2 = entry + r2_mult * ATR
    cost_params: dict | None = None,
    *, _start: int = 0,
) -> dict:
    """
    Decision Core v2 — maximised win rate via strict entry filters + partial exits.

    Entry filters (ALL must pass):
      1. Regime: price > EMA200 (only trade bull market)
      2. BB squeeze: bandwidth < 85% of 20-day avg (consolidation)
      3. OBV slope: 10-day OBV delta > 0 (smart money accumulating)
      4. Volume quality: current volume > 5-day avg volume
      5. RSI sweet spot: rsi_lo <= RSI <= rsi_hi
      6. All four decision-core module thresholds
    Exit: partial via _simulate_partial (L1 at R1, L2 trail 2×ATR, time stop 12d)
    """
    closes  = [d["close"]  for d in ohlcv]
    opens   = [d["open"]   for d in ohlcv]
    highs   = [d["high"]   for d in ohlcv]
    lows    = [d["low"]    for d in ohlcv]
    volumes = [d["volume"] for d in ohlcv]
    dates   = [d["date"]   for d in ohlcv]
    n = len(closes)

    # ── Indicators ──────────────────────────────────────────────────────────────
    rsi_arr   = _rsi(closes)
    _, _, mh  = _macd(closes)
    ema20_arr = _ema(closes, 20)
    ema50_arr = _ema(closes, 50)
    ema100    = _ema(closes, 100)
    ema200    = _ema(closes, 200)
    ema250    = _ema(closes, 250)
    ema400    = _ema(closes, 400)
    sma20_arr = _sma(closes, 20)
    vol_ma5   = _sma(volumes, 5)
    vol_ma20  = _sma(volumes, 20)

    # ATR (14)
    atr_arr = [0.0] * n
    for i in range(1, n):
        tr = max(highs[i]-lows[i], abs(highs[i]-closes[i-1]), abs(lows[i]-closes[i-1]))
        atr_arr[i] = tr if i < 14 else (atr_arr[i-1] * 13 + tr) / 14

    # BB bandwidth
    _, bb_mid, _, _ = _bb(closes, 20, 2)
    bb_upper, bb_lower = [None]*n, [None]*n
    for i in range(19, n):
        sl = closes[i-19:i+1]
        std = math.sqrt(sum((v - bb_mid[i])**2 for v in sl) / 20) if bb_mid[i] else 0
        bb_upper[i] = bb_mid[i] + 2*std
        bb_lower[i] = bb_mid[i] - 2*std
    bb_width = [None]*n
    for i in range(n):
        if bb_upper[i] is not None and bb_lower[i] is not None and bb_mid[i]:
            bb_width[i] = (bb_upper[i] - bb_lower[i]) / bb_mid[i]
    bb_width_sma = _sma([v if v is not None else 0 for v in bb_width], 20)

    # OBV
    obv = [0.0]
    for i in range(1, n):
        obv.append(obv[-1] + volumes[i] if closes[i] > closes[i-1]
                   else obv[-1] - volumes[i] if closes[i] < closes[i-1]
                   else obv[-1])
    obv_ema = _ema(obv, 20)

    entries = []  # (idx, entry_price, stop, r1, r2)

    # 60-bar warmup: MACD(35)+signal(9) needs ~44 bars, BB needs 39, RSI needs 14
    # EMA200 is filled from first available value — valid but approximate when n<200
    warmup = 60

    for i in range(max(warmup, _start), n - 1):
        c = closes[i]; rsi = rsi_arr[i]; mhv = mh[i] or 0
        vm20 = vol_ma20[i] or 1; vr = volumes[i] / vm20
        vm5  = vol_ma5[i] or 1

        # ── Filter 1: Regime — price > EMA200 ───────────────────────────────
        if ema200[i] is None or c <= ema200[i]:
            continue

        # ── Filter 2: BB squeeze — bandwidth < 85% of 20-day avg ────────────
        bw = bb_width[i]
        bw_avg = bb_width_sma[i]
        if bw is None or bw_avg is None or bw_avg == 0 or bw > bw_avg * 0.90:
            continue

        # ── Filter 3: OBV slope positive over 10 bars ───────────────────────
        if i < 10 or obv[i] <= obv[i-10]:
            continue

        # ── Filter 4: Volume quality — current bar > 5-day avg ──────────────
        if volumes[i] < vm5:
            continue

        # ── Filter 5: RSI sweet spot ─────────────────────────────────────────
        if rsi is None or not (rsi_lo <= rsi <= rsi_hi):
            continue

        # ── Module 1: Smart Money ────────────────────────────────────────────
        oe = obv_ema[i] or 1
        obv_norm   = min(max((obv[i] - oe) / abs(oe) * 100, -50), 50)
        vol_score  = min(vr * 20, 50)
        pc5        = (c - closes[i-5]) / (closes[i-5] or 1) * 100 if i >= 5 else 0
        vol_conf   = min(pc5 * vr * 5, 50) if pc5 > 0 else 0
        smart_money = round(min(max((obv_norm + vol_score + vol_conf) / 3 * 2, 0), 100))

        # ── Module 2: Bear Pressure ──────────────────────────────────────────
        is_dn      = c < opens[i]
        bear_ratio = 100.0 if is_dn else 0.0
        bear_rsi   = (50 - rsi) * 2 if rsi < 50 else 0
        bear_pres  = round(min(bear_ratio * 0.6 + bear_rsi * 0.4, 100))

        # ── Module 3: Chase Risk ─────────────────────────────────────────────
        rsi_risk  = (rsi - 70) * 3 if rsi > 70 else 0
        ma20_v    = sma20_arr[i] or c
        dev_risk  = max((c - ma20_v) / ma20_v * 100 * 2, 0)
        chg5      = c - closes[i-5] if i >= 5 else 0
        atr_risk  = min(chg5 / atr_arr[i] * 10, 30) if atr_arr[i] > 0 else 0
        chase_risk = round(min(rsi_risk + dev_risk + atr_risk, 100))

        # ── Module 4: Resonance ──────────────────────────────────────────────
        daily_b   = c > ema20_arr[i] and ema20_arr[i] > ema50_arr[i]
        weekly_b  = ema250[i] is not None and c > ema100[i] and ema100[i] > ema250[i]
        monthly_b = ema400[i] is not None and c > ema400[i]
        resonance = sum([daily_b, weekly_b, monthly_b, mhv > 0, rsi > 50]) * 20

        # ── Entry condition (strict) ─────────────────────────────────────────
        if (smart_money  >  sm_threshold and
                bear_pres    <  bp_threshold and
                chase_risk   <  cr_threshold and
                resonance    >= rs_threshold):
            atr = atr_arr[i]
            if atr <= 0:
                continue
            stop    = c - atr * atr_stop_mult
            r1      = c + atr * r1_mult
            r2      = c + atr * r2_mult
            entries.append((i, c, stop, r1, r2))

    if not entries:
        # Fall back to standard simulation with no trades
        closes_list = closes
        empty_sig = [False] * n
        return _run(ohlcv, empty_sig, empty_sig, cost_params=cost_params)

    opens = [d.get("open", d["close"]) for d in ohlcv]
    sim   = _simulate_partial(opens, closes, highs, lows, dates, entries, cost_params=cost_params)
    stats = _stats(sim["trades"], sim["equity"], 100_000.0, closes, dates)
    return {**sim, **stats}


def strategy_decision_core_v3(
    ohlcv: list,
    # ── V2 base thresholds (kept for optimizer compatibility) ────────────────
    sm_threshold:  int = 65,
    bp_threshold:  int = 25,
    cr_threshold:  int = 45,
    rs_threshold:  int = 80,
    rsi_lo:        int = 45,
    rsi_hi:        int = 68,
    atr_stop_mult: float = 1.5,
    r1_mult:       float = 1.5,
    r2_mult:       float = 4.0,
    # ── V3 new entry quality filters ────────────────────────────────────────
    max_5d_gain:   float = 10.0,  # max 5-day gain % — blocks chasing extended moves
    ema_slope_bars: int  = 3,     # EMA20 must be rising over last N bars
    min_higher_low: bool = True,  # 5-day low > 10-day low (uptrend structure)
    require_bull_candle: bool = True,  # entry bar must close above open
    net_vol_days:   int  = 3,     # up-vol days > dn-vol days in last N bars
    bb_squeeze_days: int = 2,     # BB squeeze must persist for N consecutive days
    cost_params: dict | None = None,
    *, _start: int = 0,
) -> dict:
    """
    Decision Core V3 — highest win rate.

    Adds 6 entry quality filters on top of V2:
      7. EMA20 rising slope (ema_slope_bars bars)
      8. 5-day price gain cap — blocks FOMO entries
      9. Higher-low structure — min(lows[-5:]) > min(lows[-10:-5])
     10. Bullish entry candle — close > open
     11. Net volume accumulation — up-day vol > dn-day vol over net_vol_days
     12. BB squeeze persistence — squeeze must hold N consecutive days

    Exit improvement:
      - Profit protection: when price reaches 0.7R → stop moves to entry+0.15R
      - Swing low stop: places stop at actual recent swing low (not flat ATR)
    """
    closes  = [d["close"]  for d in ohlcv]
    opens   = [d["open"]   for d in ohlcv]
    highs   = [d["high"]   for d in ohlcv]
    lows    = [d["low"]    for d in ohlcv]
    volumes = [d["volume"] for d in ohlcv]
    dates   = [d["date"]   for d in ohlcv]
    n = len(closes)

    # ── Indicators ────────────────────────────────────────────────────────────
    rsi_arr    = _rsi(closes)
    _, _, mh   = _macd(closes)
    ema20_arr  = _ema(closes, 20)
    ema50_arr  = _ema(closes, 50)
    ema100     = _ema(closes, 100)
    ema200     = _ema(closes, 200)
    ema250     = _ema(closes, 250)
    ema400     = _ema(closes, 400)
    sma20_arr  = _sma(closes, 20)
    vol_ma5    = _sma(volumes, 5)
    vol_ma20   = _sma(volumes, 20)

    # ATR(14)
    atr_arr = [0.0] * n
    for i in range(1, n):
        tr = max(highs[i]-lows[i], abs(highs[i]-closes[i-1]), abs(lows[i]-closes[i-1]))
        atr_arr[i] = tr if i < 14 else (atr_arr[i-1] * 13 + tr) / 14

    # BB bandwidth
    _, bb_mid, _, _ = _bb(closes, 20, 2)
    bb_upper_arr, bb_lower_arr = [None]*n, [None]*n
    for i in range(19, n):
        sl = closes[i-19:i+1]
        std = math.sqrt(sum((v - bb_mid[i])**2 for v in sl) / 20) if bb_mid[i] else 0
        bb_upper_arr[i] = bb_mid[i] + 2*std
        bb_lower_arr[i] = bb_mid[i] - 2*std
    bb_width = [None]*n
    for i in range(n):
        if bb_upper_arr[i] is not None and bb_lower_arr[i] is not None and bb_mid[i]:
            bb_width[i] = (bb_upper_arr[i] - bb_lower_arr[i]) / bb_mid[i]
    bb_width_sma = _sma([v if v is not None else 0 for v in bb_width], 20)

    # OBV
    obv = [0.0]
    for i in range(1, n):
        obv.append(obv[-1] + volumes[i] if closes[i] > closes[i-1]
                   else obv[-1] - volumes[i] if closes[i] < closes[i-1]
                   else obv[-1])
    obv_ema = _ema(obv, 20)

    entries = []
    warmup  = 65

    for i in range(max(warmup, _start), n - 1):
        c   = closes[i]; rsi = rsi_arr[i]; mhv = mh[i] or 0
        vm20 = vol_ma20[i] or 1; vr = volumes[i] / vm20
        vm5  = vol_ma5[i] or 1
        atr  = atr_arr[i]

        # ══ V2 FILTERS ════════════════════════════════════════════════════════

        # 1. Regime: price > EMA200
        if ema200[i] is None or c <= ema200[i]:
            continue

        # 2. BB squeeze: bandwidth < 90% of 20-day avg
        bw = bb_width[i]; bw_avg = bb_width_sma[i]
        if bw is None or bw_avg is None or bw_avg == 0 or bw > bw_avg * 0.90:
            continue

        # 3. OBV slope positive over 10 bars
        if i < 10 or obv[i] <= obv[i-10]:
            continue

        # 4. Volume quality: today > 5-day avg
        if volumes[i] < vm5:
            continue

        # 5. RSI sweet spot 45–68
        if rsi is None or not (rsi_lo <= rsi <= rsi_hi):
            continue

        # ══ V3 ADDITIONAL FILTERS ════════════════════════════════════════════

        # 6. EMA20 rising slope — not flat or declining
        if i < ema_slope_bars or ema20_arr[i] <= ema20_arr[i - ema_slope_bars]:
            continue

        # 7. 5-day gain cap — avoid FOMO after extended runs
        if i >= 5:
            gain_5d = (c - closes[i-5]) / (closes[i-5] or 1) * 100
            if gain_5d > max_5d_gain:
                continue

        # 8. Higher-low structure — confirms uptrend intact, not a lower-low bounce
        if min_higher_low and i >= 10:
            low_5  = min(lows[i-4:i+1])
            low_10 = min(lows[i-9:i-4])
            if low_5 <= low_10:
                continue

        # 9. Bullish entry candle — close > open
        if require_bull_candle and c <= opens[i]:
            continue

        # 10. Net volume accumulation over last net_vol_days
        if net_vol_days > 0 and i >= net_vol_days:
            up_vol = sum(volumes[j] for j in range(i - net_vol_days + 1, i + 1)
                         if closes[j] >= opens[j])
            dn_vol = sum(volumes[j] for j in range(i - net_vol_days + 1, i + 1)
                         if closes[j] < opens[j])
            if up_vol <= dn_vol:
                continue

        # 11. BB squeeze persistence — must hold for N consecutive days
        if bb_squeeze_days > 1 and i >= bb_squeeze_days:
            squeeze_count = sum(
                1 for d in range(bb_squeeze_days)
                if (bb_width[i-d] is not None and bb_width_sma[i-d] is not None
                    and bb_width_sma[i-d] > 0
                    and bb_width[i-d] < bb_width_sma[i-d] * 0.90)
            )
            if squeeze_count < bb_squeeze_days:
                continue

        # ══ V2 MODULE THRESHOLDS ═════════════════════════════════════════════

        oe = obv_ema[i] or 1
        obv_norm   = min(max((obv[i] - oe) / abs(oe) * 100, -50), 50)
        vol_score  = min(vr * 20, 50)
        pc5        = (c - closes[i-5]) / (closes[i-5] or 1) * 100 if i >= 5 else 0
        vol_conf   = min(pc5 * vr * 5, 50) if pc5 > 0 else 0
        smart_money = round(min(max((obv_norm + vol_score + vol_conf) / 3 * 2, 0), 100))

        is_dn      = c < opens[i]
        bear_rsi   = (50 - rsi) * 2 if rsi < 50 else 0
        bear_pres  = round(min((100.0 if is_dn else 0.0) * 0.6 + bear_rsi * 0.4, 100))

        ma20_v    = sma20_arr[i] or c
        dev_risk  = max((c - ma20_v) / ma20_v * 100 * 2, 0)
        chg5      = c - closes[i-5] if i >= 5 else 0
        atr_risk  = min(chg5 / atr * 10, 30) if atr > 0 else 0
        chase_risk = round(min(dev_risk + atr_risk, 100))

        daily_b   = c > ema20_arr[i] and ema20_arr[i] > ema50_arr[i]
        weekly_b  = ema250[i] is not None and c > ema100[i] and ema100[i] > ema250[i]
        monthly_b = ema400[i] is not None and c > ema400[i]
        resonance = sum([daily_b, weekly_b, monthly_b, mhv > 0, rsi > 50]) * 20

        if not (smart_money > sm_threshold and bear_pres < bp_threshold
                and chase_risk < cr_threshold and resonance >= rs_threshold):
            continue

        # ══ SWING LOW STOP — placed at actual support, not flat ATR ══════════
        # Use lowest low in past 15 bars, buffered 0.4×ATR below
        if atr <= 0:
            continue
        lookback   = min(15, i)
        swing_low  = min(lows[i - lookback + 1:i + 1])
        stop       = max(swing_low - atr * 0.4, c * 0.88)
        risk_amt   = c - stop
        if risk_amt <= 0 or risk_amt / c > 0.15:   # reject if risk > 15% (bad setup)
            continue

        r1  = c + risk_amt * r1_mult
        r2  = c + risk_amt * r2_mult
        entries.append((i, c, stop, r1, r2))

    if not entries:
        empty = [False] * n
        return _run(ohlcv, empty, empty, cost_params=cost_params)

    # Use profit protection (protect_r=0.7) for V3
    opens = [d.get("open", d["close"]) for d in ohlcv]
    sim   = _simulate_partial(opens, closes, highs, lows, dates, entries, protect_r=0.7, cost_params=cost_params)
    stats = _stats(sim["trades"], sim["equity"], 100_000.0, closes, dates)
    return {**sim, **stats}


MIN_ENTRIES = 10  # screening floor, not a statistical guarantee


def _entries(stats):
    trades = stats.get("trades")
    if trades is None:
        return stats["num_trades"]
    return len({t["entry_idx"] if "entry_idx" in t else t["entry_date"] for t in trades})


def evaluate_holdout(fn, train, test, params):
    """Use prior observations for indicators only. Start flat at the split."""
    if fn not in (strategy_decision_core, strategy_decision_core_v2, strategy_decision_core_v3):
        return fn(test, **params)
    result = fn(train + test, **params, _start=len(train))
    stats = _stats(result["trades"], result["equity"][len(train):], 100_000.0,
                   [bar["close"] for bar in test], [bar["date"] for bar in test])
    return {**stats, "trades": result["trades"]}


def optimize_parameters(
    ohlcv: list,
    strategy: str = "decision_core_v3",
    metric: str = "expectancy",
) -> dict:
    """
    Grid search over key parameters. Parameter selection uses training data only;
    the held-out period is evaluated once after the shortlist is frozen.
    For V3, also sweeps max_5d_gain and ema_slope_bars.
    """
    n = len(ohlcv)
    split = int(n * 0.7)
    if split < 80 or (n - split) < 60:
        return {"error": "數據不足（需至少 200 天）"}

    train = ohlcv[:split]
    test  = ohlcv[split:]

    if strategy not in STRATEGIES:
        return {"error": "未知策略"}
    if strategy == "decision_core_v3" and len(test) < 67:
        return {"error": "V3 驗證區間至少需要 67 根日 K（含 65 根暖機）"}
    # Base grid (shared by V2 and V3)
    base_grid = [
        {"sm_threshold": sm, "bp_threshold": bp, "cr_threshold": cr,
         "rs_threshold": rs, "rsi_lo": rl, "rsi_hi": rh}
        for sm in (60, 65, 70)
        for bp in (25, 30)
        for cr in (40, 45, 50)
        for rs in (60, 80)
        for rl in (40, 45)
        for rh in (65, 68)
    ]

    if strategy == "decision_core":
        # V1 has no RSI parameters. Collapse duplicate combinations.
        base_grid = [dict(items) for items in dict.fromkeys(
            tuple((k, v) for k, v in p.items() if not k.startswith("rsi_"))
            for p in base_grid
        )]
    # V3 extra dimensions
    if strategy == "decision_core_v3":
        grid = [
            {**p, "max_5d_gain": mg, "ema_slope_bars": es}
            for p in base_grid
            for mg in (8.0, 12.0)
            for es in (3, 5)
        ]
        fn = strategy_decision_core_v3
    else:
        grid = base_grid
        fn = STRATEGIES.get(strategy, strategy_decision_core_v2)

    allowed_metrics = {
        "win_rate", "total_return", "sharpe", "sortino",
        "calmar", "profit_factor", "expectancy",
    }
    if metric not in allowed_metrics:
        metric = "expectancy"

    failures = 0
    candidates = []
    for p in grid:
        try:
            tr = fn(train, **p)
            if _entries(tr) < MIN_ENTRIES:
                continue
            candidates.append({
                "params": p,
                "is_score": round(float(tr.get(metric, 0) or 0), 2),
                "is_win_rate": round(tr["win_rate"], 1),
                "is_total_ret": round(tr["total_return"], 2),
                "is_trades": tr["num_trades"],
                "is_entries": _entries(tr),
            })
        except Exception:
            failures += 1

    if failures == len(grid):
        return {"error": "所有參數組合執行失敗，請檢查策略與輸入"}
    candidates.sort(key=lambda x: x["is_score"], reverse=True)
    results = []
    for candidate in candidates[:3]:
        try:
            oos = evaluate_holdout(fn, train, test, candidate["params"])
            results.append({
                **candidate,
                "oos_" + metric: round(float(oos.get(metric, 0) or 0), 2),
                "oos_win_rate": round(oos["win_rate"], 1),
                "oos_total_ret": round(oos["total_return"], 2),
                "oos_trades": oos["num_trades"],
                "oos_entries": _entries(oos),
                "oos_small": _entries(oos) < MIN_ENTRIES,
                "oos_drawdown": oos.get("max_drawdown"),
                "oos_expectancy": oos.get("expectancy"),
                "oos_hold": oos.get("bh_return"),
                "oos_sharpe": oos.get("sharpe", 0),
                "oos_profit_factor": oos.get("profit_factor", 0),
            })
        except Exception:
            return {"error": "入選參數驗證失敗，未以其他組合替補"}

    # Keep training rank.  Never re-sort by a held-out statistic.
    top3 = results[:3]
    return {
        "metric": metric,
        "selection_basis": "in_sample_only",
        "top_params": top3,
        "total_tested": len(grid),
        "qualified": len(candidates),
        "failed": failures,
        "min_entries": MIN_ENTRIES,
        "oos_evaluated": len(results),
        "test_period": f"{test[0]['date']} → {test[-1]['date']}",
    }


def walk_forward(
    ohlcv: list,
    strategy: str = "decision_core",
    train_pct: float = 0.7,
    params: dict | None = None,
) -> dict:
    """
    Walk-forward test: train on first train_pct of data, test on remainder.
    Returns in-sample, out-of-sample, and combined stats.
    """
    n = len(ohlcv)
    split = int(n * train_pct)
    minimum = {"decision_core_v3": 67, "decision_core_v2": 62, "decision_core": 62}.get(strategy, 30)
    if split < max(60, minimum) or n - split < minimum:
        return {"error": f"訓練至少 {max(60, minimum)} 根、驗證至少 {minimum} 根日 K，請調整切分比例"}

    train_data = ohlcv[:split]
    test_data  = ohlcv[split:]

    fn = STRATEGIES.get(strategy, strategy_decision_core)
    p  = {k: v for k, v in (params or {}).items() if not k.startswith("_") and isinstance(v, (int, float))}

    in_sample  = fn(train_data, **p)
    out_sample = evaluate_holdout(fn, train_data, test_data, p)

    train_ret, test_ret = in_sample["total_return"], out_sample["total_return"]
    enough = min(_entries(in_sample), _entries(out_sample)) >= MIN_ENTRIES
    robustness = None
    if not enough:
        note = f"樣本不足，兩段各需至少 {MIN_ENTRIES} 次進場"
    elif test_ret <= 0:
        note = "樣本外未獲正報酬"
    elif train_ret <= 0:
        note = "樣本內未獲正報酬，無法比較"
    else:
        robustness = round(test_ret / train_ret, 2)
        note = "兩段皆為正報酬，單次切分仍需跨期驗證"

    return {
        "in_sample":   {k: v for k, v in in_sample.items()  if k not in ("equity", "bh_equity", "trades")},
        "out_sample":  {k: v for k, v in out_sample.items() if k not in ("equity", "bh_equity", "trades")},
        "in_period":   f"{train_data[0]['date']} → {train_data[-1]['date']}",
        "out_period":  f"{test_data[0]['date']}  → {test_data[-1]['date']}",
        "robustness":  robustness,
        "note": note,
        "train_entries": _entries(in_sample),
        "test_entries": _entries(out_sample),
    }


# ── Dispatcher ────────────────────────────────────────────────────────────────

STRATEGIES = {
    "rsi":               strategy_rsi,
    "macd":              strategy_macd,
    "ma_cross":          strategy_ma_cross,
    "bollinger":         strategy_bollinger,
    "combined":          strategy_combined,
    "decision_core":     strategy_decision_core,
    "decision_core_v2":  strategy_decision_core_v2,
    "decision_core_v3":  strategy_decision_core_v3,
}

STRATEGY_NAMES = {
    "rsi":               "RSI 反轉策略",
    "macd":              "MACD 趨勢策略",
    "ma_cross":          "MA 雙線交叉策略",
    "bollinger":         "布林通道策略",
    "combined":          "多指標綜合策略",
    "decision_core":     "決策核心四模組策略",
    "decision_core_v2":  "決策核心 V2",
    "decision_core_v3":  "決策核心 V3（精準入場）",
}


def run(ohlcv: list[dict], strategy: str, params: dict, cost_params: dict | None = None) -> dict:
    fn = STRATEGIES.get(strategy, strategy_rsi)
    clean_params = {k: v for k, v in params.items() if not k.startswith("_") and isinstance(v, (int, float))}
    simulation_costs = {"base_commission": 0.0} if cost_params and cost_params.get("enabled") else None
    result = fn(ohlcv, **clean_params, cost_params=simulation_costs)

    # Apply trade costs if enabled
    if cost_params and cost_params.get("enabled"):
        import trade_cost as _tc
        symbol = cost_params.get("symbol", "")
        cp = {**_tc.default_params(symbol), **cost_params}
        cost_result = _tc.apply_costs(result["trades"], ohlcv, cp)
        gross_fields = {k: v for k, v in result.items() if k not in ("trades", "equity", "bh_equity", "equity_pct", "bh_pct")}
        enhanced = _tc.net_stats(
            gross_fields,
            cost_result["trades"],
            cost_result["net_equity"],
            100_000.0,
            cost_result["cost_summary"],
            params=cp,
        )
        result["trades"] = cost_result["trades"]
        result.update(enhanced)

    # Format equity curve as relative % for chart
    initial = 100_000.0
    result["equity_pct"] = [round((v / initial - 1) * 100, 2) for v in result["equity"]]
    result["bh_pct"]     = [round((v / initial - 1) * 100, 2) for v in result["bh_equity"]]
    del result["equity"]
    del result["bh_equity"]

    # Format trades for JSON
    for t in result["trades"]:
        if hasattr(t.get("entry_date"), "strftime"):
            t["entry_date"] = t["entry_date"].strftime("%Y-%m-%d")
        if hasattr(t.get("exit_date"), "strftime"):
            t["exit_date"] = t["exit_date"].strftime("%Y-%m-%d")

    result["strategy_name"] = STRATEGY_NAMES.get(strategy, strategy)
    return result
