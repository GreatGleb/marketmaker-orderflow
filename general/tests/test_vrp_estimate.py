"""Оценка премии за волатильность: окна, реализованная, сводка.

Голые assert, без pytest. Сеть и база не нужны.

Стерегут то, что сдвигает спред молча: реализованная из цен до входа,
неполный месяц, принятый за тихий, неверная годовая база и знак выплаты.
"""
import numpy as np
import pandas as pd

from app.scripts.vrp_estimate import (
    DAY_MS,
    HOUR_MS,
    boundary_prices,
    drawdown,
    month_windows,
    realized,
    to_ms,
    window_row,
)


def zigzag(start: int, hours: int, step: float) -> pd.Series:
    """Цена, каждый час меняющаяся ровно на ±step в логарифме."""
    logs = np.where(np.arange(hours + 1) % 2, step, 0.0)
    return pd.Series(100 * np.exp(logs),
                     index=start + np.arange(hours + 1) * HOUR_MS)


def flat_dvol(start: int, days: int, level: float) -> pd.DataFrame:
    index = start + np.arange(days) * DAY_MS
    return pd.DataFrame({c: level for c in ("open", "high", "low", "close")},
                        index=index)


def test_realized_annualization():
    start = to_ms("2022-01-01")
    prices = zigzag(start, 720, 0.01)
    got = realized(prices, start, start + 30 * DAY_MS, HOUR_MS)
    assert abs(got - 0.01 * (365 * 24) ** 0.5 * 100) < 1e-6, got


def test_no_lookback():
    """Скачок до входа реализованную не меняет."""
    start = to_ms("2022-02-01")
    prices = zigzag(start, 720, 0.01)
    before = prices.copy()
    before.loc[start - HOUR_MS] = 10.0
    end = start + 30 * DAY_MS
    assert realized(prices, start, end, HOUR_MS) == \
        realized(before.sort_index(), start, end, HOUR_MS)


def test_incomplete_window():
    start = to_ms("2022-01-01")
    prices = zigzag(start, 700, 0.01)
    assert realized(prices, start, start + 30 * DAY_MS, HOUR_MS) is None
    holed = zigzag(start, 720, 0.01).drop(
        [start + h * HOUR_MS for h in range(100, 120)])
    assert realized(holed, start, start + 30 * DAY_MS, HOUR_MS) is None


def test_payoff_sign_and_convexity():
    start = to_ms("2022-01-01")
    end = start + 30 * DAY_MS
    prices = zigzag(start, 720, 0.01)
    rv = realized(prices, start, end, HOUR_MS)
    win = window_row(flat_dvol(start, 31, rv + 10), prices, start, end)
    loss = window_row(flat_dvol(start, 31, rv - 10), prices, start, end)
    assert win["spread"] > 0 and win["payoff"] > 0
    assert loss["payoff"] < loss["spread"] < 0, "убыток растёт квадратично"


def test_months_skip_unfinished():
    start = to_ms("2022-01-01")
    prices = zigzag(start, 24 * 40, 0.01)
    months = month_windows(flat_dvol(start, 41, 80.0), prices,
                           "2022-01-01", "2022-02-10")
    assert [str(d.date()) for d in months["date"]] == ["2022-01-01"]


def test_boundary_and_drawdown():
    hours = pd.DataFrame({"open": [1.0, 2.0], "close": [2.0, 3.0]},
                         index=[0, HOUR_MS])
    assert boundary_prices(hours, 2 * HOUR_MS).tolist() == [1.0, 2.0, 3.0]
    assert boundary_prices(hours, HOUR_MS).tolist() == [1.0, 2.0]
    assert drawdown(pd.Series([5.0, -3.0, -4.0, 10.0])) == -7.0
    assert drawdown(pd.Series([-2.0, 1.0])) == -2.0


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"прошёл  {name}")
