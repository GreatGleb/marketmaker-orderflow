"""Лонг в сквизе ради фандинга: сигнал, границы фандинга, выход, ликвидация.

Голые assert, без pytest. Сеть, база и архив не нужны.

Стерегут то, что сдвигает результат молча: вход в час начисления вместо
следующего, ставку на краях удержания, выход не по нормализации ставки,
ликвидацию, которая не съедает маржу, и портфель, который берёт вторую
позицию в той же паре или сверх лимита.
"""
import numpy as np
import pandas as pd

from app.scripts.squeeze_funding import (
    CAPITAL_USD,
    MARGIN_SHARE,
    MAX_POSITIONS,
    candidates,
    liquidation_level,
    portfolio,
)

START = np.datetime64("2025-01-01T00", "h")


def make_bars(opens, lows=None, volume=1e12):
    n = len(opens)
    opens = np.array(opens, dtype=float)
    return {
        "hour": START + np.arange(n) * np.timedelta64(1, "h"),
        "open": opens,
        "low": np.array(lows, dtype=float) if lows is not None else opens.copy(),
        "close": np.append(opens[1:], opens[-1]),
        "quote_volume": np.full(n, volume),
    }


def settle(hours_rates, interval=1):
    hours = [START + np.timedelta64(h, "h") for h, _ in hours_rates]
    rates = [r for _, r in hours_rates]
    return pd.DataFrame({
        "hour": pd.to_datetime(np.array(hours, dtype="datetime64[ns]")),
        "rate": rates,
        "daily": [r * 24 / interval for r in rates],
    })


def test_entry_funding_edges_and_exit_on_normalisation():
    # 40 часов по 100. Начисления каждый час с 30-го: −1%/ч на 30–33,
    # на 34 ставка нормализуется. Сигнал 30 → вход на 31, выход по
    # нормализации 34 → на 35. Фандинг строго между 31 и 35: часы 32–34.
    bars = make_bars([100.0] * 40)
    rates = [(30, -0.01), (31, -0.01), (32, -0.01), (33, -0.01), (34, 0.0001)]
    out = candidates(bars, settle(rates), 0.03, 168, 1)
    first = out[0]
    assert first["entry"] == START + np.timedelta64(31, "h")
    assert first["exit"] == START + np.timedelta64(35, "h")
    expected = 0.01 + 0.01 - 0.0001          # часы 32, 33 и 34
    assert abs(first["funding"] - expected) < 1e-12, first["funding"]
    assert abs(first["value"] - expected) < 1e-12
    assert not first["liquidated"]
    # Сигналы на 31, 32, 33 тоже дают кандидатов; портфель возьмёт один.
    assert len(out) == 4


def test_timeout_and_price_move():
    opens = [100.0] * 30 + [100.0, 110.0, 120.0, 130.0, 140.0] + [150.0] * 10
    bars = make_bars(opens)
    out = candidates(bars, settle([(29, -0.01)]), 0.03, 3, 1)
    trade = out[0]
    assert trade["entry"] == START + np.timedelta64(30, "h")
    assert trade["exit"] == START + np.timedelta64(33, "h")
    assert abs(trade["value"] - 0.30) < 1e-12      # 100 → открытие 33-го 130
    assert trade["funding"] == 0


def test_liquidation_takes_margin():
    assert abs(liquidation_level(3) - (1 - 1 / 3 + 0.05)) < 1e-12
    assert liquidation_level(1) == 0
    opens = [100.0] * 40
    lows = [100.0] * 33 + [60.0] + [100.0] * 6
    bars = make_bars(opens, lows)
    out = candidates(bars, settle([(29, -0.01)]), 0.03, 168, 3)
    trade = out[0]
    assert trade["liquidated"] and abs(trade["value"] + 1 / 3) < 1e-12
    assert trade["exit"] == START + np.timedelta64(34, "h")
    # При плече 1 та же свеча не ликвидирует.
    assert not candidates(bars, settle([(29, -0.01)]), 0.03, 168, 1)[0]["liquidated"]


def test_gap_closes_at_last_close():
    bars = make_bars([100.0] * 32 + [105.0] * 8)
    keep = np.r_[0:34, 36:40]                       # дыра в часах 34–35
    bars = {k: v[keep] for k, v in bars.items()}
    out = candidates(bars, settle([(29, -0.01)]), 0.03, 168, 1)
    trade = out[0]
    assert trade["exit"] == START + np.timedelta64(34, "h")
    assert abs(trade["value"] - 0.05) < 1e-12      # закрытие 33-го — 105


def test_portfolio_one_per_symbol_cap_and_costs():
    def trade(entry, exit_, value):
        entry = START + np.timedelta64(entry, "h")
        exit_ = START + np.timedelta64(exit_, "h")
        return {"entry": entry, "exit": exit_, "daily": -0.1, "cap": 1e12,
                "path": [(exit_.astype("datetime64[D]"), value)],
                "value": value, "funding": value, "liquidated": False}

    events = [(t["entry"], -0.1, "A", t) for t in (trade(1, 5, 0.1), trade(2, 6, 0.1))]
    events += [(START + np.timedelta64(3, "h"), -0.1, f"S{i}", trade(3, 7, 0.0))
               for i in range(MAX_POSITIONS)]
    equity, trades = portfolio(events, 1, 0.3, START, START + np.timedelta64(48, "h"))
    assert (trades["symbol"] == "A").sum() == 1            # вторая A — пара занята
    assert len(trades) == MAX_POSITIONS                    # A + 9 из 10 S
    notional = MARGIN_SHARE * CAPITAL_USD
    first = trades.iloc[0]
    assert abs(first["notional"] - notional) < 1e-9
    expected = notional * 0.1 - notional * 0.003 - notional * 1.1 * 0.003
    assert abs(first["pnl"] - expected) < 1e-9
    assert abs(equity.iloc[-1] - CAPITAL_USD - trades["pnl"].sum()) < 1e-6


def main():
    test_entry_funding_edges_and_exit_on_normalisation()
    test_timeout_and_price_move()
    test_liquidation_takes_margin()
    test_gap_closes_at_last_close()
    test_portfolio_one_per_symbol_cap_and_costs()
    print("Проверки лонга в сквизе ради фандинга прошли.")


if __name__ == "__main__":
    main()
