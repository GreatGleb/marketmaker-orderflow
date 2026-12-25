"""Золото: отсутствие заглядывания вперёд, исполнение, своп и критерий.

Голые assert, без pytest. Сеть и выгрузка не нужны.
"""
import numpy as np
import pandas as pd

from app.scripts.backtest_gold import (
    ENTRIES,
    SESSION_CONFIGS,
    SIDES,
    STOPS,
    alpha_t,
    cell_passes,
    daily_bars,
    funding_marks,
    gold_days,
    session_trade,
    simulate_session,
    session_days,
    simulate_trend,
    trend_signals,
    wilder_atr,
)


def random_hourly(days=260, seed=1):
    rng = np.random.default_rng(seed)
    index = pd.date_range("2024-01-01", periods=days * 24, freq="1h")
    index = index[index.dayofweek < 5]
    close = 2000 * np.exp(np.cumsum(rng.normal(0, 0.003, len(index))))
    open_ = np.r_[2000, close[:-1]]
    wick = np.abs(rng.normal(0, 2, (2, len(index))))
    return pd.DataFrame({
        "open": open_, "high": np.maximum(open_, close) + wick[0],
        "low": np.minimum(open_, close) - wick[1], "close": close,
    }, index=index)


def make_days(open_, high, low, close, start="2024-01-01"):
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close},
        index=pd.date_range(start, periods=len(close)), dtype=float,
    )


def trend(bars, signal, side="long+short", stop=None, atr=1.0, cost=0.0,
          long_carry=0.0, short_carry=0.0):
    n = len(bars)
    return simulate_trend(
        bars, np.full(n, atr), np.array(signal), 0, n, side, stop, cost,
        np.full(n, long_carry), np.full(n, short_carry),
    )


def test_trend_no_lookahead():
    """Подмена будущего не меняет ни сигналы, ни капитал до среза."""
    bars = daily_bars(random_hourly())
    cut = 150
    changed = bars.copy()
    changed.iloc[cut:] *= 3.0
    n = len(bars)
    zero = np.zeros(n)

    for entry in ENTRIES:
        first, second = (trend_signals(b, *entry) for b in (bars, changed))
        assert (first[:cut] == second[:cut]).all(), entry
        assert first[:cut].any(), entry

        for side in SIDES:
            for stop in STOPS:
                curves, closed = [], []

                for frame, sig in ((bars, first), (changed, second)):
                    trades, equity = simulate_trend(
                        frame, wilder_atr(frame).to_numpy(), sig, 0, n, side,
                        stop, 0.001, zero, zero,
                    )
                    curves.append(equity.to_numpy()[:cut])
                    closed.append([t for t in trades if t[1] < bars.index[cut]])

                assert np.allclose(*curves), (entry, side, stop)
                assert closed[0] == closed[1], (entry, side, stop)


def test_session_no_lookahead():
    """Вход не зависит от свечей после него, а сделка — от свечей после 20:00."""
    checked = 0

    for _, hours, bars in session_days(random_hourly(seed=2)):
        for mode, stop in SESSION_CONFIGS:
            for side in SIDES:
                trade = session_trade(hours, bars, mode, stop, side)

                late = bars.copy()
                late[hours > 20] *= 5
                late[hours == 20, 1:] *= 5
                assert session_trade(hours, late, mode, stop, side) == trade

                if trade is None:
                    continue

                # Касание решает внутри своей свечи, закрытие — на открытии.
                known = trade[1] if mode == "touch" else trade[1] - 1
                future = bars.copy()
                future[hours > known + 1] *= 1.5
                moved = session_trade(hours, future, mode, stop, side)
                assert moved[1] == trade[1]
                if mode == "close":
                    assert moved[0] == trade[0] and moved[3] == trade[3]
                checked += 1

    assert checked > 200


def test_entry_next_open_and_reverse():
    bars = make_days([10, 11, 12, 13], [20] * 4, [5] * 4, [10.5, 11.5, 12.5, 14])
    trades, _ = trend(bars, [1, 0, -1, 0])
    assert [(t[2], t[3], t[4]) for t in trades] == [(1, 11, 13), (-1, 13, 14)]
    trades, _ = trend(bars, [1, 0, -1, 0], side="long")
    assert [(t[2], t[3], t[4]) for t in trades] == [(1, 11, 13)]


def test_stop_gap_and_trail():
    # Закрытия 100 → 110, стоп подтянут до 107; день 3 открылся на 104.
    bars = make_days([100, 100, 109, 104], [101, 111, 111, 105],
                     [99, 99, 108, 103], [100, 110, 110, 104])
    trades, equity = trend(bars, [1, 0, 0, 0], stop=3.0)
    assert trades[0][3:5] == (100, 104)
    assert abs(equity.iloc[-1] - 1.04) < 1e-12
    bars.loc[bars.index[3], "open"] = 108
    trades, _ = trend(bars, [1, 0, 0, 0], stop=3.0)
    assert trades[0][4] == 107


def test_carry_counts_weekend_and_sign():
    # Вход в пятницу, выход во вторник: ночи пт→пн (3) и пн→вт (1).
    bars = make_days([100] * 4, [100] * 4, [100] * 4, [100] * 4)
    bars.index = pd.to_datetime(["2024-01-04", "2024-01-05", "2024-01-08",
                                 "2024-01-09"])
    trades, _ = trend(bars, [1, 0, 0, 0], long_carry=0.001, cost=0.002)
    assert abs(trades[0][-1] + 0.006) < 1e-12
    trades, _ = trend(bars, [-1, 0, 0, 0], short_carry=-0.001)
    assert abs(trades[0][-1] - 0.004) < 1e-12


def flat_session():
    bars = np.tile([100.0, 101.0, 99.0, 100.0], (24, 1))
    bars[7:] = [100.0, 100.5, 99.5, 100.0]
    return np.arange(24), bars


def test_session_execution():
    hours, bars = flat_session()
    assert session_trade(hours, bars, "touch", True, "long+short") is None

    bars[9] = [100, 103, 99.5, 102]
    bars[10] = [102.5, 103, 102, 103]
    bars[11:20] = [103, 103, 102, 103]
    bars[20] = [104, 200, 1, 150]
    assert session_trade(hours, bars, "touch", True, "long") == (1, 9, 20, 101, 104)
    assert session_trade(hours, bars, "close", True, "long") == (1, 10, 20, 102.5, 104)

    # Противоположная граница в свече входа — худший исход, стоп.
    bars[9, 2] = 98
    assert session_trade(hours, bars, "touch", True, "long") == (1, 9, 9, 101, 99)
    worst = session_trade(hours, bars, "touch", False, "long+short")
    assert worst == (-1, 9, 20, 99, 104)

    # Пробой после 16:00 — не вход; короткая Азия — нет суток.
    hours, bars = flat_session()
    bars[16] = [100, 105, 100, 105]
    assert session_trade(hours, bars, "touch", True, "long") is None
    assert session_trade(hours[3:], bars[3:], "touch", True, "long") is None


def test_session_funding():
    assert funding_marks(9, 20) == 3
    assert funding_marks(8, 11) == 0
    hours, bars = flat_session()
    bars[9] = [100, 103, 99.5, 100]
    day = [(pd.Timestamp("2024-01-02"), hours, bars)]
    trade = simulate_session(day, "touch", False, "long", 0.001, 0.0001)[0]
    assert abs(trade[-1] - (100 / 101 - 1 - 0.001 - 0.0003)) < 1e-12


def test_gold_day_boundary_follows_dst():
    index = pd.to_datetime(["2024-01-07 23:00", "2024-01-08 21:00",
                            "2024-01-08 22:00", "2024-07-08 20:00",
                            "2024-07-08 21:00"])
    assert [f"{d:%m-%d}" for d in gold_days(index)] == [
        "01-08", "01-08", "01-09", "07-08", "07-09"]


def test_criterion():
    def rows(train, oos, full, trimmed=0.1):
        return {p: {"среднее %": 0.1 if t > 0 else -0.1, "t": t,
                    "без топ-3 %": trimmed}
                for p, t in zip(("train", "OOS", "весь ряд"), (train, oos, full))}

    assert cell_passes(rows(2.1, 2.1, 1.9))
    assert cell_passes(rows(1.1, 1.8, 2.1))
    assert not cell_passes(rows(0.9, 3.0, 2.9))
    assert not cell_passes(rows(1.5, 1.5, 1.9))
    assert not cell_passes(rows(3.0, 3.0, 4.0, trimmed=-0.1))
    assert not cell_passes(rows(3.0, float("nan"), 4.0))


def test_alpha_separates_beta():
    rng = np.random.default_rng(3)
    hold = rng.normal(0.0005, 0.01, 2000)
    _, passive = alpha_t(0.7 * hold + rng.normal(0, 0.001, 2000), hold)
    alpha, active = alpha_t(0.7 * hold + rng.normal(0.0005, 0.001, 2000), hold)
    assert abs(passive) < 2.5 and active > 5
    assert abs(alpha - 0.126) < 0.03


if __name__ == "__main__":
    for name, check in list(globals().items()):
        if name.startswith("test_"):
            check()
            print(f"ок  {name}")
