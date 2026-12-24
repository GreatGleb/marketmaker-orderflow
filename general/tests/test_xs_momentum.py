"""Кросс-секционный моментум: расписание, вселенная, веса, исполнение.

Голые assert, без pytest. Сеть, база и архив не нужны.

Стерегут то, что сдвигает результат молча: сигнал по ценам после дня
решения, исполнение по цене дня решения вместо открытия следующего,
пару без полной истории оборота во вселенной и знак фандинга у шорта.
"""
import numpy as np
import pandas as pd

from app.scripts.xs_momentum import (
    COST_PERCENT,
    TOP,
    VOLUME_DAYS,
    rebalance_days,
    simulate,
    target_weights,
    universe_on,
)


def test_rebalance_days():
    index = pd.date_range("2025-12-25", "2026-02-05", freq="1D")
    begin, end = pd.Timestamp("2026-01-01"), pd.Timestamp("2026-02-01")
    weekly = rebalance_days(index, "weekly", begin, end)
    assert weekly[0] == pd.Timestamp("2025-12-31")
    assert all(d.weekday() == 6 for d in weekly[1:])
    monthly = rebalance_days(index, "monthly", begin, end)
    # 31 января — последний день периода, исполнять его решение некогда.
    assert monthly == [pd.Timestamp("2025-12-31")]


def test_universe_needs_full_volume_history_and_no_future():
    index = pd.date_range("2026-01-01", periods=60, freq="1D")
    close = pd.DataFrame({"A": np.linspace(1, 2, 60), "B": np.linspace(2, 1, 60),
                          "C": np.linspace(1, 3, 60)}, index=index)
    volume = pd.DataFrame(1.0, index=index, columns=close.columns)
    volume.iloc[40, 2] = np.nan               # у C дыра в окне оборота
    day = index[49]
    momentum = universe_on(day, close, volume, 30)
    assert set(momentum.index) == {"A", "B"}
    assert abs(momentum["A"] - (close.at[day, "A"] / close.iloc[19]["A"] - 1)) < 1e-12
    close2 = close.copy()
    close2.iloc[50:] = 100.0                  # будущее не влияет на сигнал
    assert universe_on(day, close2, volume, 30).equals(momentum)
    assert VOLUME_DAYS == 30


def test_target_weights():
    momentum = pd.Series(np.arange(25, dtype=float),
                         index=[f"S{i}" for i in range(25)])
    long_ = target_weights(momentum, "long")
    assert len(long_) == TOP and abs(long_.sum() - 1) < 1e-12
    assert set(long_.index) == {f"S{i}" for i in range(15, 25)}
    ls = target_weights(momentum, "long_short")
    assert abs(ls.abs().sum() - 1) < 1e-12 and abs(ls.sum()) < 1e-12
    assert ls["S0"] < 0 and ls["S24"] > 0
    bench = target_weights(momentum, "benchmark")
    assert len(bench) == 25 and abs(bench.sum() - 1) < 1e-12


def test_simulate_executes_next_open_with_costs_and_funding():
    index = pd.date_range("2026-01-01", periods=3, freq="1D")
    open_ = pd.DataFrame({"X": [10.0, 20.0, 20.0]}, index=index)
    close = pd.DataFrame({"X": [10.0, 22.0, 22.0]}, index=index)
    funding = pd.DataFrame({"X": [0.0, 0.01, 0.0]}, index=index)
    decisions = {index[0]: pd.Series({"X": -1.0})}   # шорт на весь капитал
    equity, costs, fund, turnover = simulate(
        open_, close, funding, decisions, index[1], index[2] + pd.Timedelta(days=1),
    )
    rate = COST_PERCENT / 100
    qty = -1.0 / 20.0                                # по открытию дня 2, не по 10
    day1 = 1.0 - rate + qty * (22.0 - 20.0) + 0.01 * 1.0 / 20.0 * 22.0
    assert abs(equity.iloc[0] - day1) < 1e-12, (equity.iloc[0], day1)
    assert fund > 0 and abs(turnover - 1.0) < 1e-12
    assert abs(equity.iloc[1] - day1) < 1e-12


def main():
    test_rebalance_days()
    test_universe_needs_full_volume_history_and_no_future()
    test_target_weights()
    test_simulate_executes_next_open_with_costs_and_funding()
    print("Проверки кросс-секционного моментума прошли.")


if __name__ == "__main__":
    main()
