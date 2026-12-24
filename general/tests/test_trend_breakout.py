"""Трендовый пробой: исполнение, стоп, издержки, фандинг, лимиты.

Голые assert, без pytest. Сеть, база и архив не нужны.

Стерегут то, что сдвигает результат молча: вход по цене закрытия
сигнальной свечи вместо открытия следующей, выход по уровню стопа при
гэпе за него, знак фандинга у шорта, допуск по обороту того же дня и
позицию сверх лимитов.
"""
import numpy as np
import pandas as pd

from app.scripts.trend_breakout import (
    COST_PERCENT,
    MAX_POSITION_LEVERAGE,
    RISK_PER_TRADE,
    TOP_N,
    eligible_days,
    signals,
    simulate,
    tradable,
)


def column(values):
    return np.array(values, dtype=float).reshape(-1, 1)


def run(open_, high, low, close, long_at=(), short_at=(), atr=1.0,
        funding=None, stop_atr=2.0):
    bars = len(close)
    long_sig = np.zeros((bars, 1), dtype=bool)
    short_sig = np.zeros((bars, 1), dtype=bool)
    long_sig[list(long_at), 0] = True
    short_sig[list(short_at), 0] = True
    return simulate(
        column(open_), column(high), column(low), column(close),
        np.full((bars, 1), atr), long_sig, short_sig,
        np.ones((bars, 1), dtype=bool), np.ones((bars, 1)),
        np.zeros((bars, 1)) if funding is None else column(funding),
        stop_atr, 0,
    )


def test_entry_next_open_and_gap_stop():
    # Сигнал на закрытии 0 (100), вход по открытию 1 (101), стоп 98.
    # Свеча 3 открывается гэпом на 90 — выход по 90, а не по стопу.
    open_ = [100, 101, 102, 90]
    close = [100, 102, 103, 90]
    high = [100, 102, 103, 91]
    low = [100, 100, 101, 89]
    equity, trades = run(open_, high, low, close, long_at=[0])
    assert len(trades) == 1
    _, side, entry_bar, exit_bar, entry, exit_, gross, cost, funding = trades[0]
    assert (side, entry_bar, exit_bar, entry, exit_) == (1, 1, 3, 101, 90)
    size = RISK_PER_TRADE * 1.0 / (2.0 / 100)
    assert abs(size - min(size, MAX_POSITION_LEVERAGE)) < 1e-12
    qty = size / 101
    assert abs(gross - qty * (90 - 101)) < 1e-12
    half = COST_PERCENT / 200
    assert abs(cost - (size * half + qty * 90 * half)) < 1e-12
    assert abs(equity[-1] - (1 + gross - cost)) < 1e-12


def test_trailing_stop_only_tightens():
    # Шорт: закрытия падают, стоп опускается за экстремумом и не растёт.
    open_ = [100, 99, 95, 93, 96, 99]
    close = [100, 98, 94, 95, 97, 99]
    high = [100, 99, 96, 95, 97.5, 99]
    low = [100, 97, 93, 92, 95, 98]
    _, trades = run(open_, high, low, close, short_at=[0], stop_atr=3.0)
    # Экстремум закрытий 94 → стоп 97; свеча 4 касается 97.5 — выход по 97.
    _, side, _, exit_bar, entry, exit_, *_ = trades[0]
    assert (side, exit_bar, entry, exit_) == (-1, 4, 99, 97)


def test_short_receives_positive_funding():
    open_ = [100, 100, 100, 100]
    close = [100, 100, 100, 100]
    equity, trades = run(open_, close, close, close, short_at=[0],
                         funding=[0, 0.001, 0.001, 0])
    assert trades == []          # стоп не задет, сделка открыта
    size = min(RISK_PER_TRADE / (2.0 / 100), MAX_POSITION_LEVERAGE)
    expected = 1 - size * COST_PERCENT / 200 + 2 * size * 0.001
    assert abs(equity[-1] - expected) < 1e-12, (equity[-1], expected)


def test_position_cap():
    close = [100, 100]
    equity, _ = run(close, close, close, close, long_at=[0], atr=0.01)
    # Стоп в 0.02% от цены просит позицию в 50 капиталов — режется до 1.
    half = COST_PERCENT / 200
    assert abs(equity[1] - (1 - MAX_POSITION_LEVERAGE * half)) < 1e-12


def test_eligibility_uses_previous_day():
    volumes = pd.DataFrame({
        "day": pd.to_datetime(["2026-01-01"] * (TOP_N + 1)),
        "symbol": [f"S{i}USDT" for i in range(TOP_N + 1)],
        "quote_volume": np.arange(TOP_N + 1, 0, -1, dtype=float),
    })
    out = eligible_days(volumes)
    assert set(out["day"]) == {pd.Timestamp("2026-01-02")}
    assert len(out) == TOP_N and f"S{TOP_N}USDT" not in set(out["symbol"])


def test_tradable_and_donchian_excludes_current_bar():
    assert tradable("ETHUSDT") and not tradable("USDCUSDT")
    assert not tradable("BTCDOMUSDT") and not tradable("ETHUSDC")
    index = pd.date_range("2026-01-01", periods=4, freq="1h")
    frame = lambda v: pd.DataFrame({"X": v}, index=index, dtype=float)
    bars = {"high": frame([10, 11, 12, 12]), "low": frame([9, 9, 9, 9]),
            "close": frame([10, 11, 12, 11.5])}
    long_, _ = signals(bars, "donchian", 2, frame([1, 1, 1, 1]))
    # Бар 2: закрытие 12 выше максимума баров 0–1 (11); бар 3 — нет.
    assert long_[:, 0].tolist() == [False, False, True, False]


def main():
    test_entry_next_open_and_gap_stop()
    test_trailing_stop_only_tightens()
    test_short_receives_positive_funding()
    test_position_cap()
    test_eligibility_uses_previous_day()
    test_tradable_and_donchian_excludes_current_bar()
    print("Проверки трендового пробоя прошли.")


if __name__ == "__main__":
    main()
