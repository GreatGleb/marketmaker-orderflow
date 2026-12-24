"""Фандинг cash & carry: недели, сигнал без подглядывания, издержки.

Голые assert, без pytest. Сеть, база и архив не нужны.

Стерегут то, что сдвигает результат молча: выбор по ставкам той же
недели, которую он и зарабатывает, пару без спота или с оборотом ниже
порога в ротации, издержки за пару, которая осталась в портфеле.
"""
import pandas as pd

from app.scripts.funding_carry import (
    CAPITAL_PER_NOTIONAL,
    LEG_COST_PERCENT,
    MIN_MONTH_QUOTE_VOLUME_USD,
    TOP_K,
    rotation_returns,
    static_returns,
    week_starts,
    weekly_funding,
)


def test_week_starts_are_mondays_and_end_is_month_end():
    bounds = week_starts("2026-09", "2026-09")
    assert bounds[0] == pd.Timestamp("2026-09-07")      # первый понедельник
    assert all(b.weekday() == 0 for b in bounds[:-1])
    assert bounds[-1] == pd.Timestamp("2026-10-01")     # последняя короче


def funding_rows(rows):
    return pd.DataFrame(
        [(s, pd.Timestamp(t), r) for s, t, r in rows],
        columns=["symbol", "time", "rate"],
    )


def test_weekly_buckets_and_prior_row():
    bounds = [pd.Timestamp("2026-09-07"), pd.Timestamp("2026-09-14"),
              pd.Timestamp("2026-09-21")]
    funding = funding_rows([
        ("AUSDT", "2026-09-01 08:00", 0.001),   # в окне сигнала первой недели
        ("AUSDT", "2026-09-07 00:00", 0.002),   # граница — уже первая неделя
        ("AUSDT", "2026-09-13 23:59", 0.003),
        ("AUSDT", "2026-09-21 00:00", 0.5),     # за концом — не считается
    ])
    table = weekly_funding(funding, bounds)
    assert list(table.index) == [pd.Timestamp("2026-08-31"), *bounds[:-1]]
    assert abs(table["AUSDT"].iloc[0] - 0.001) < 1e-12
    assert abs(table["AUSDT"].iloc[1] - 0.005) < 1e-12
    assert pd.isna(table["AUSDT"].iloc[2])


def test_static_costs_once_each_way():
    index = pd.DatetimeIndex(["2026-08-31", "2026-09-07", "2026-09-14"])
    table = pd.DataFrame({"BTCUSDT": [0.0, 0.001, 0.001],
                          "ETHUSDT": [0.0, 0.003, 0.003]}, index=index)
    out = static_returns(table)
    gross = 0.002 * 100
    assert abs(out.iloc[0] - (gross - LEG_COST_PERCENT) / CAPITAL_PER_NOTIONAL) < 1e-12
    assert abs(out.iloc[1] - (gross - LEG_COST_PERCENT) / CAPITAL_PER_NOTIONAL) < 1e-12


def test_rotation_uses_previous_week_and_filters():
    index = pd.DatetimeIndex(["2026-08-31", "2026-09-07", "2026-09-14"])
    table = pd.DataFrame({
        # Сигнал высокий, а неделя — минус: выбор по прошлой неделе.
        "AUSDT": [0.01, -0.002, 0.0],
        "NOSPOTUSDT": [0.05, 0.05, 0.05],
        "THINUSDT": [0.05, 0.05, 0.05],
        "NEGUSDT": [-0.01, -0.1, 0.0],
    }, index=index)
    big = MIN_MONTH_QUOTE_VOLUME_USD
    volumes = pd.DataFrame(
        [("AUSDT", "2026-08", big), ("NOSPOTUSDT", "2026-08", big),
         ("THINUSDT", "2026-08", big - 1), ("NEGUSDT", "2026-08", big)],
        columns=["symbol", "month", "quote_volume"],
    )
    spot = {"AUSDT": {"2026-09"}, "THINUSDT": {"2026-09"}, "NEGUSDT": {"2026-09"}}
    returns, picks = rotation_returns(table, volumes, spot)
    assert picks["symbols"].tolist() == ["AUSDT", ""]
    slot = 1 / TOP_K
    first = (-0.002 * 100 * slot - slot * LEG_COST_PERCENT) / CAPITAL_PER_NOTIONAL
    assert abs(returns.iloc[0] - first) < 1e-12, returns.iloc[0]
    # Сигнал второй недели — минус, пара выходит: одна нога издержек.
    assert abs(returns.iloc[1] + slot * LEG_COST_PERCENT / CAPITAL_PER_NOTIONAL) < 1e-12


def main():
    test_week_starts_are_mondays_and_end_is_month_end()
    test_weekly_buckets_and_prior_row()
    test_static_costs_once_each_way()
    test_rotation_uses_previous_week_and_filters()
    print("Проверки фандинга прошли.")


if __name__ == "__main__":
    main()
