"""«Поводырь» BTC → альты: события, ярусы, знак хода.

Голые assert, без pytest. Сеть, база и архив не нужны.

Стерегут то, что сдвигает результат молча: ярус по обороту дня события
вместо прошлых суток (подглядывание), событие без полного горизонта в
сутках, повторное событие внутри кулдауна и знак хода при падении BTC.
"""
import numpy as np
import pandas as pd

from app.scripts.btc_lead_lag import (
    COOLDOWN_BUCKETS,
    ENTRY_LAG_BUCKETS,
    MIN_TIER_C_VOLUME_USD,
    REACH,
    SPAN,
    assign_tiers,
    leader_events,
    signed_moves,
)
from app.scripts.impulse_express import BUCKETS_PER_DAY


def flat_day(price=100.0):
    return np.full(BUCKETS_PER_DAY, price)


def test_events_cooldown_and_sign():
    last = flat_day()
    jump = 50_000
    last[jump:] = 100.4                 # +0.4% за один такт
    last[jump + 100:] = 100.0           # назад внутри кулдауна — не событие
    late = jump + COOLDOWN_BUCKETS + 10
    last[late:] = 99.5                  # −0.5% после кулдауна
    events = leader_events(last)
    at_03 = [(b, s) for t, b, s, _ in events if t == 0.3]
    assert at_03 == [(jump, 1), (late, -1)], at_03
    # 0.5 находит только падение: подъём был на 0.4.
    assert [(b, s) for t, b, s, _ in events if t == 0.5] == [(late, -1)]


def test_event_needs_full_horizon():
    last = flat_day()
    last[BUCKETS_PER_DAY - REACH + 5:] = 101.0
    assert leader_events(last) == []
    last = flat_day()
    last[SPAN - 1:] = 101.0             # окно импульса не помещается в сутки
    assert all(b >= SPAN for _, b, _, _ in leader_events(last))


def test_tiers_use_previous_day():
    big = MIN_TIER_C_VOLUME_USD * 10
    rows = [(f"S{i}USDT", "2026-06-01", big * (200 - i)) for i in range(130)]
    rows += [("BTCUSDT", "2026-06-01", big * 1000),
             ("ETHUSDC", "2026-06-01", big * 999),
             ("THINUSDT", "2026-06-01", 1.0)]
    tiers = assign_tiers(pd.DataFrame(rows, columns=["symbol", "day", "quote_volume"]))
    assert set(tiers["day"]) == {"2026-06-02"}
    assert "BTCUSDT" not in set(tiers["symbol"])
    assert "ETHUSDC" not in set(tiers["symbol"])
    # Самый тонкий получает место, но в ярус C не проходит по обороту.
    assert "THINUSDT" not in set(tiers["symbol"])
    by_symbol = tiers.set_index("symbol")["tier"]
    assert by_symbol["S0USDT"] == "A" and by_symbol["S19USDT"] == "A"
    assert by_symbol["S20USDT"] == "B" and by_symbol["S99USDT"] == "B"
    assert by_symbol["S100USDT"] == "C"


def test_signed_moves_follow_btc_direction():
    row = {
        "sign": -1,
        "start": 10.0, "trigger": 9.95, "entry": 9.9,
        "h3": 9.8, "h10": 9.9, "h30": 10.0, "h60": 9.9,
        "btc_start": 100.0, "btc_trigger": 99.6, "btc_entry": 99.5,
        "btc_h3": 99.5, "btc_h10": 99.5, "btc_h30": 99.5, "btc_h60": 99.5,
    }
    out = signed_moves(pd.DataFrame([row])).iloc[0]
    # BTC вниз, альт тоже вниз — оба хода положительны «по направлению».
    assert abs(out["done"] - 1.0) < 1e-9
    assert out["follow_3"] > 0 and abs(out["follow_10"]) < 1e-9
    assert out["follow_30"] < 0
    assert ENTRY_LAG_BUCKETS == 2


def main():
    test_events_cooldown_and_sign()
    test_event_needs_full_horizon()
    test_tiers_use_previous_day()
    test_signed_moves_follow_btc_direction()
    print("Проверки поводыря прошли.")


if __name__ == "__main__":
    main()
