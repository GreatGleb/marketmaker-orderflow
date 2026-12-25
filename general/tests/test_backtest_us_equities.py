"""Акции США: отсутствие заглядывания вперёд, календарь XNYS, исполнение.

Голые assert, без pytest. Сеть и выгрузка не нужны.
"""
import numpy as np
import pandas as pd

from app.scripts.backtest_us_equities import (
    MAX_HOLD,
    PERIODS,
    RSI_THRESHOLDS,
    TOM_GRID,
    cell_passes,
    has_edge,
    nyse_sessions,
    position_days,
    reversion_trades,
    rsi,
    shift_p,
    strategy_returns,
    tom_trades,
    trade_nets,
)


def random_close(seed=1, start="2019-01-01", end="2023-12-29"):
    index = nyse_sessions(start, end)
    steps = np.random.default_rng(seed).normal(0.0006, 0.011, len(index))
    return pd.Series(300 * np.exp(np.cumsum(steps)), index=index)


def test_calendar():
    """Число сессий по годам и дни, на которых ошибаются чаще всего."""
    known = {2015: 252, 2016: 252, 2017: 251, 2018: 251, 2019: 252,
             2020: 253, 2021: 252, 2022: 251, 2023: 250, 2024: 252,
             2025: 250}

    for year, count in known.items():
        days = nyse_sessions(f"{year}-01-01", f"{year}-12-31")
        assert len(days) == count, (year, len(days))

    days = nyse_sessions("2015-01-01", "2026-12-31")

    for closed in ("2015-07-03", "2018-12-05", "2021-04-02", "2022-06-20",
                   "2023-01-02", "2025-01-09", "2026-07-03", "2026-12-25"):
        assert pd.Timestamp(closed) not in days, closed

    # 1 января 2022 — суббота: пятница рабочая. Juneteenth до 2022 — тоже.
    for opened in ("2021-12-31", "2021-06-18", "2020-06-19", "2026-12-24"):
        assert pd.Timestamp(opened) in days, opened


def test_tom_days():
    """Январь — февраль 2024: дни посчитаны руками."""
    index = nyse_sessions("2024-01-01", "2024-02-20")
    (enter, leave), = tom_trades(index, 2, 3)
    # После 29 января остаются 30 и 31; третий день февраля — 5-е, понедельник.
    assert str(index[enter].date()) == "2024-01-29"
    assert str(index[leave].date()) == "2024-02-05"
    assert leave - enter == 5


def test_tom_unfinished_month():
    """Обрыв ряда посреди месяца не становится концом месяца."""
    full = nyse_sessions("2026-01-01", "2027-01-29")
    cut = full[full <= "2026-12-24"]

    for k, m in TOM_GRID:
        whole, part = tom_trades(full, k, m), tom_trades(cut, k, m)
        assert part == [t for t in whole if t[1] < len(cut)]
        assert cut[part[-1][0]].month == 11
        assert all(j - i == k + m for i, j in whole)
        position_days(whole, len(full))


def test_reversion_no_lookahead():
    """Подмена будущего не меняет ни одной сделки, закрытой до среза."""
    close = random_close()
    checked = 0

    for threshold in RSI_THRESHOLDS:
        base = reversion_trades(close, threshold)
        position_days(base, len(close))

        for cut in range(300, len(close), 97):
            for factor in (0.5, 3.0):
                changed = close.copy()
                changed.iloc[cut:] *= factor
                other = reversion_trades(changed, threshold)
                closed = [t for t in base if t[1] < cut]
                assert closed == [t for t in other if t[1] < cut]
                # И входы: день входа известен без единой будущей цены.
                assert ([i for i, _ in reversion_trades(
                    close.iloc[:cut], threshold)] == [i for i, _ in closed])
                checked += len(closed)

    assert checked > 100


def test_reversion_rules():
    """Каждая сделка сверяется с условиями, посчитанными в лоб."""
    close = random_close(seed=7)
    values, strength = close.to_numpy(), rsi(close).to_numpy()
    timeouts = 0

    for i, j in reversion_trades(close, 15):
        assert values[i] > values[i - 199:i + 1].mean()
        assert strength[i] < 15
        above = [values[d] > values[d - 4:d + 1].mean()
                 for d in range(i + 1, j + 1)]
        assert not any(above[:-1])
        assert above[-1] or j - i == MAX_HOLD
        timeouts += not above[-1]

    # Ровное падение после роста: SMA(5) не взята, выход по таймауту.
    index = nyse_sessions("2020-01-01", "2021-06-30")[:300]
    path = np.r_[np.linspace(100, 200, 250), 200 - 0.5 * np.arange(1, 51)]
    first = reversion_trades(pd.Series(path, index=index), 15)[0]
    assert first[1] - first[0] == MAX_HOLD


def test_rsi():
    assert abs(rsi(pd.Series([10.0, 11, 10, 12])).iloc[-1]
               - 100 * 1.25 / 1.5) < 1e-9
    assert rsi(pd.Series([5.0, 4, 3, 2])).iloc[-1] == 0


def test_execution():
    """Доходность дня входа не достаётся; кривая равна произведению сделок."""
    prices = np.array([100.0, 150, 165, 165, 330, 330])
    asset = np.r_[0, prices[1:] / prices[:-1] - 1]
    trades = [(1, 2), (3, 4)]
    net = trade_nets(prices, trades, 0.0)
    assert np.allclose(net, [0.10, 1.0])

    for cost in (0.0, 0.001):
        daily = strategy_returns(asset, trades, cost)
        assert np.isclose(np.prod(1 + daily),
                          np.prod(1 + trade_nets(prices, trades, cost)))

    assert np.isclose(trade_nets(prices, trades, 0.001)[0],
                      1.1 * 0.9995 ** 2 - 1)

    try:
        position_days([(1, 4), (3, 5)], 6)
    except AssertionError:
        return
    raise SystemExit("перекрытие позиций не поймано")


def test_shift():
    """Удачное расписание значимо, на одинаковых днях сдвиг не различает."""
    held = np.zeros(200)
    held[[10, 33, 71, 150]] = 1
    assert shift_p(held, held * 0.01) == 1 / 200
    assert shift_p(held, np.full(200, 0.01)) == 1.0


def test_criteria():
    good = {"среднее %": 0.3, "без топ-3 %": 0.1, "t": 2.5, "Sharpe": 1.0,
            "Calmar": 1.0, "t альфы": 2.1, "p сдвига": 0.01}
    hold = {"OOS": {"Sharpe": 0.5, "Calmar": 0.5}}

    def rows(period=None, **change):
        return {p: {**good, **(change if p == period else {})}
                for p in PERIODS}

    assert cell_passes(rows()) and has_edge(rows(), hold)
    assert cell_passes(rows("OOS", t=0.5))
    assert not has_edge(rows("OOS", t=0.5), hold)
    assert not cell_passes(rows("весь ряд", t=1.9))

    for period in PERIODS:
        assert not cell_passes(rows(period, **{"без топ-3 %": -0.1}))

    for change in ({"Sharpe": 0.4}, {"Calmar": 0.4}, {"t альфы": 1.9},
                   {"p сдвига": 0.06}):
        assert not has_edge(rows("OOS", **change), hold)


if __name__ == "__main__":
    for name, check in list(globals().items()):
        if name.startswith("test_"):
            check()
    print("акции США: проверки прошли")
