from datetime import date, timedelta
from pathlib import Path

import backtest as bt
import optimizer
import signal_confidence_engine as history
from conftest import make_ohlcv


def test_ema_never_seeds_from_future():
    assert bt._ema([1, 2, 3, 4], 3) == [None, None, 2, 3]
    assert bt._ema([1, 2, 3, 999], 3)[:3] == bt._ema([1, 2, 3], 3)


def test_second_leg_survives_duplicate_signal_and_hits_target():
    sim = bt._simulate_partial(
        [100, 100, 111], [100, 110, 120], [100, 111, 123], [100, 98, 108],
        ["a", "b", "c"], [(0, 100, 90, 110, 120), (1, 110, 99, 125, 130)],
    )
    assert [t["exit_price"] for t in sim["trades"]] == [110, 120]
    assert bt._entries(sim) == 1
    assert sim["equity"][-1] > 110000


def test_entry_day_equity_includes_position():
    sim = bt._simulate_partial(
        [100]*3, [100, 105, 105], [100, 106, 106], [100]*3,
        ["a", "b", "c"], [(0, 100, 90, 110, 120)],
    )
    assert 104000 < sim["equity"][1] < 105000


def test_two_losses_do_not_imply_robustness(monkeypatch):
    monkeypatch.setitem(bt.STRATEGIES, "loss", lambda data: {"num_trades": 15, "total_return": -4})
    result = bt.walk_forward(make_ohlcv(400), "loss")
    assert result["robustness"] is None
    assert "未獲正報酬" in result["note"]


def test_small_samples_do_not_rank(monkeypatch):
    monkeypatch.setitem(bt.STRATEGIES, "small", lambda data, **p: {"num_trades": 9})
    result = bt.optimize_parameters(make_ohlcv(300), "small")
    assert result["top_params"] == [] and result["failed"] == 0


def test_v1_grid_and_holdout():
    rows = make_ohlcv(450)
    result = bt.optimize_parameters(rows, "decision_core")
    assert result["failed"] == 0 and result["total_tested"] == 36
    for fn in [bt.strategy_decision_core, bt.strategy_decision_core_v2, bt.strategy_decision_core_v3]:
        out = bt.evaluate_holdout(fn, rows[:390], rows[390:], {})
        assert all(t["entry_idx"] > 390 for t in out["trades"])
        assert round((rows[-1]["close"]/rows[390]["close"]-1)*100, 2) == out["bh_return"]


def test_no_overlapping_windows():
    assert "error" in optimizer.rolling_walk_forward(make_ohlcv(600), step_bars=42)


def test_extended_history_is_anchored_and_write_once(tmp_path, monkeypatch):
    import institutional_guard
    monkeypatch.setattr(history, "_DB_PATH", str(tmp_path / "test.db"))
    history.init_db(history._DB_PATH)
    history.init_db(history._DB_PATH)
    dates = [(date(2025, 1, 1)+timedelta(days=i)).isoformat() for i in range(61)]
    monkeypatch.setattr(institutional_guard, "expected_last_completed_session", lambda sym: date.fromisoformat(dates[-1]))
    monkeypatch.setattr(history, "_round_trip_cost_pct", lambda sym: 0.2)
    bars = dict(dates=dates, opens=[200]+[100]*60, closes=list(range(100,161)))
    for decision in ["BUY", "SELL", "WATCH"]:
        assert history.record_signal(dict(symbol="ABC", signal_date=dates[0], decision=decision))["ok"]
    assert history.extend_history("ABC", dict(bars, is_demo=True)) == 0
    assert history.extend_history("ABC", dict(bars, opens=[])) == 0
    assert history.extend_history("ABC", dict(bars, dates=dates[1:])) == 0
    assert history.extend_history("ABC", dict(bars, closes=bars["closes"][:20])) == 2
    bars["closes"][10] = 999
    assert history.extend_history("ABC", bars) == 4
    assert history.extend_history("ABC", bars) == 0
    data = {r["decision"]:r for r in history.get_signal_history()}
    assert data["BUY"]["net_return_10d"] == 9.8
    assert data["SELL"]["net_return_20d"] == -20.2
    assert data["BUY"]["net_return_60d"] == 59.8
    assert data["WATCH"]["net_return_60d"] is None
    assert data["BUY"]["return_5d"] is None


def test_template_uses_normalized_candles():
    from jinja2 import Environment, FileSystemLoader
    env = Environment(loader=FileSystemLoader(Path(__file__).parents[1] / "templates"))
    html = env.get_template("index.html").render(has_claude=False)
    assert "_lastOHLCV.ohlcv" not in html
    assert 'id="sj-hub"' in html
    assert "最高勝率" not in html


def test_real_zero_missing_and_negative_factors():
    import research_factors as f
    import pytest
    assert f.parse_symbols(["aapl","AAPL","2330.tw"]) == ["AAPL","2330.TW"]
    with pytest.raises(ValueError):
        f.parse_symbols(["a/b"])
    with pytest.raises(ValueError):
        f.parse_symbols(["A"]*6)
    row = f.snapshot("A", dict(profitMargins=0, revenueGrowth=-0.15, totalDebt=float("nan"),
                               fiftyDayAverage=15, twoHundredDayAverage=10))
    assert row["profitMargins"] == 0 and row["trend"] == 0.5
    assert row["flags"] == ["營收衰退"] and row["totalDebt"] is None
    assert not f.snapshot("A", {})["available"]
