"""Анонсы Binance и событийный бэктест: разбор, якоря, вход, выход, сводка.

Голые assert, без pytest. Сеть, база и архив не нужны.

Стерегут то, что сдвигает результат молча: вход по цене до публикации,
якорь `effective` из статьи, которую правили задним числом, выход за
дыру в свечах по чужой цене, фандинг на краях удержания, неверный тип
или символ из заголовка и срез «без топ-3», который режет не те сделки.
"""
import json
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from app.scripts.binance_announcements import (
    body_text,
    classify,
    effective_time,
    events_from_article,
    symbols_from,
)
from app.scripts.event_backtest import (
    MINUTE_COLUMNS,
    MINUTE_KEY,
    PERIODS,
    Store,
    anchor_time,
    load_grid,
    minutes,
    period_of,
    select_events,
    summarize,
    trade,
    verdict,
    without_top,
)

T0 = int(datetime(2025, 3, 1, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
MIN = 60_000


def test_classify_titles():
    cases = {
        "Binance Futures Will Launch USDⓈ-M LQTY Perpetual Contract with Up to 20X Leverage": "futures_listing",
        "Binance Will List Pepe (PEPE)": "spot_listing",
        "Binance Will Delist PNUT on 2026-12-16": "spot_delisting",
        "Binance Futures Will Delist USDⓈ-M FLEXUSDT Perpetual Contract (2026-12-29)": "futures_delisting",
        "Updates on Funding Rate Settlement Frequency and Capped Funding Rate Multiplier of OMG USDⓈ-M Perpetual Contract (2021-11-11)": "funding_change",
        "Updates on the Leverage & Margin Tiers of Multiple USDⓈ-M Perpetual Contracts (2023-12-19)": "leverage_change",
        "Binance Futures Will Launch USDⓈ-Margined ALL Composite Index Perpetual Contract with Up to 75x Leverage (2025-08-06)": None,
        "Binance Futures Will Delist USDⓈ-M FLEXUSDT TradFi Perpetual Contract (2026-12-29)": None,
        "Binance Margin Will Delist INIT on 2026-12-22": None,
        "Binance Funding Wallet to Support Crypto Deposit & Withdrawal": None,
        "Introducing Ethena (ENA) on Binance Launchpool! Farm ENA by Staking BNB and FDUSD": "spot_listing",
        "Introducing Lagrange (LA) on Binance HODLer Airdrops! Earn LA With Retroactive BNB Simple Earn Subscriptions": "spot_listing",
    }

    for title, expected in cases.items():
        assert classify(title) == expected, (title, classify(title))


def test_symbols_from_title_and_body():
    assert symbols_from("Binance Will List Pepe (PEPE)", "", "spot_listing") == ["PEPE"]
    assert symbols_from("Binance Will Delist BTCST, DREP & MIR on 2024-01-01", "",
                        "spot_delisting") == ["BTCST", "DREP", "MIR"]
    assert symbols_from(
        "Binance Futures Will Launch USDⓈ-Margined PENGUUSDC, CVXUSDT and SLPUSDT Perpetual Contracts",
        "", "futures_listing") == ["CVX", "SLP"]
    assert symbols_from("Updates on the Leverage & Margin Tiers of Multiple USDⓈ-M Perpetual Contracts",
                        "contracts ARBUSDT and 1000PEPEUSDT change", "leverage_change") == ["ARB", "1000PEPE"]


def test_effective_time_after_announcement():
    announced = datetime(2024, 5, 1, 8, 0, tzinfo=timezone.utc)
    text = ("Deposits opened 2024-04-30 10:00 (UTC). Trading opens at "
            "2024-05-01 12:00 (UTC). Withdrawals at 12:00 (UTC) on 2024-05-02.")
    assert effective_time(text, announced) == datetime(2024, 5, 1, 12, 0, tzinfo=timezone.utc)
    assert effective_time("no dates here", announced) is None
    launchpool = ("Farming starts 2024-05-01 09:00 (UTC). Binance will then list "
                  "ENA at 2024-05-02 08:00 (UTC).")
    assert effective_time(launchpool, announced).day == 1
    assert effective_time(launchpool, announced, "spot_listing").day == 2


def test_events_from_article_fields():
    body = json.dumps({"node": "root", "child": [
        {"node": "text", "text": "Binance will open trading at 2025-03-01 14:00 (UTC)&nbsp;."}]})
    assert "14:00 (UTC)" in body_text(body)
    detail = {"title": "Binance Will List Foo (FOO)", "body": body, "code": "abc",
              "lastUpdateTime": T0}
    rows = events_from_article(detail, T0)
    assert len(rows) == 1
    row = rows[0]
    assert row["symbol"] == "FOO" and row["event_type"] == "spot_listing"
    assert row["announced_at_utc"] == "2025-03-01T12:00:00Z"
    assert row["effective_at_utc"] == "2025-03-01T14:00:00Z"
    assert len(row["sha256"]) == 64 and len(row["event_id"]) == 16


def test_stock_perpetuals_dropped():
    body = json.dumps({"node": "text", "text": "AMCUSDT tracks AMC Entertainment stock."})
    detail = {"title": "Binance Futures Will Launch Multiple USDⓈ-Margined Perpetual Contracts",
              "body": body, "code": "s", "lastUpdateTime": T0}
    assert events_from_article(detail, T0) == []


def test_anchor_refuses_edited_effective():
    event = {"announced_at_utc": "2025-03-01T12:00:00Z",
             "effective_at_utc": "2025-03-01T14:00:00Z",
             "updated_at_utc": "2025-03-01T12:05:00Z"}
    assert anchor_time(event, "effective", False).hour == 14
    edited = {**event, "updated_at_utc": "2025-03-02T09:00:00Z"}
    assert anchor_time(edited, "effective", False) is None
    assert anchor_time(edited, "effective", True).hour == 14
    assert anchor_time(edited, "announced", False).hour == 12


def bars(start_ms, opens):
    opens = np.array(opens, dtype=float)
    return pd.DataFrame({
        "open_time": start_ms + np.arange(len(opens), dtype=np.int64) * MIN,
        "open": opens, "high": opens, "low": opens,
        "close": np.append(opens[1:], opens[-1]),
    })


NO_FUNDING = pd.DataFrame(columns=["time", "rate"])


def test_entry_strictly_after_anchor():
    frame = bars(T0, np.arange(100, 130))
    # Якорь в 12:00:30 — цель 12:01:30 округляется вверх до 12:02.
    result = trade(frame, NO_FUNDING, T0 + 30_000, 1, 10, 1)
    assert result["entry_ms"] == T0 + 2 * MIN and result["entry"] == 102
    assert result["exit_ms"] == T0 + 12 * MIN and result["exit"] == 112
    assert abs(result["gross"] - (112 / 102 - 1)) < 1e-12
    short = trade(frame, NO_FUNDING, T0 + 30_000, 1, 10, -1)
    assert abs(short["gross"] + (112 / 102 - 1)) < 1e-12


def test_no_bars_near_anchor_means_no_trade():
    frame = bars(T0 + 60 * MIN, [100.0] * 30)     # контракт начал торговаться через час
    assert trade(frame, NO_FUNDING, T0, 1, 10, 1) is None


def test_gap_exit_uses_last_close_and_funding_inside():
    frame = bars(T0, [100.0] * 5 + [110.0] * 5)    # свечи только до 12:09
    funding = pd.DataFrame({"time": [T0 + 2 * MIN, T0 + 5 * MIN, T0 + 20 * MIN],
                            "rate": [0.5, -0.001, 0.5]})
    result = trade(frame, funding, T0, 2, 60, 1)
    assert result["truncated"] and result["exit"] == 110.0
    assert result["exit_ms"] == T0 + 10 * MIN
    # Начисление в момент входа (12:02) и после выхода — не считаются.
    assert abs(result["funding"] - 0.001) < 1e-12


def test_zero_volume_minutes_dropped():
    import tempfile
    import zipfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as folder:
        key = MINUTE_KEY.format(inst="XUSDT", day="2025-03-01")
        path = Path(folder) / key
        path.parent.mkdir(parents=True)
        lines = ["open_time,open,high,low,close,volume"]
        lines += [f"{T0 + i * MIN},100,100,100,100,{1 if i < 3 else 0}" for i in range(6)]

        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("x.csv", "\n".join(lines))

        frame = minutes(Store(Path(folder)), "XUSDT", ["2025-03-01"])
        assert len(frame) == 3 and list(frame.columns) == MINUTE_COLUMNS
        # Цель входа после последней торговой минуты — сделки нет.
        assert trade(frame, NO_FUNDING, T0 + 3 * MIN, 1, 10, -1) is None


def test_grid_and_periods():
    grid = load_grid('{"delay_min": [2], "hold_min": [5]}', False)
    assert grid["delay_min"] == [2] and "anchor" in grid
    try:
        load_grid('{"delay_min": [0]}', False)
        raise RuntimeError("задержка 0 должна отвергаться")
    except AssertionError:
        pass
    assert period_of(datetime(2024, 12, 31, tzinfo=timezone.utc)) == "2022–2024"
    assert period_of(datetime(2025, 1, 1, tzinfo=timezone.utc)) == "2025–2026"
    assert period_of(datetime(2021, 6, 1, tzinfo=timezone.utc)) is None
    assert list(PERIODS) == ["2022–2024", "2025–2026"]
    events = [{"announced_at_utc": f"2025-0{m}-01T00:00:00Z", "event_type": "spot_listing"}
              for m in range(1, 6)]
    picked = select_events(events, "2025-02-01", "2025-05-01", 2, grid)
    assert [e["announced_at_utc"][:7] for e in picked] == ["2025-04", "2025-03"]


def test_without_top_and_summary():
    net = pd.Series([5.0, -1.0, 9.0, 0.5, -2.0, 7.0])
    assert sorted(without_top(net).tolist()) == [-2.0, -1.0, 0.5]
    trades = pd.DataFrame({
        "event_type": "spot_listing", "direction": "long", "anchor": "announced",
        "delay_min": 1, "hold_min": 15, "period": "2025–2026",
        "day": ["d1", "d1", "d2", "d3", "d4", "d5"], "net_pct": net,
        "truncated": False,
    })
    row = summarize(trades).iloc[0]
    assert row["сделок"] == 6 and row["дней"] == 5
    assert abs(row["сумма без топ-3 %"] - (-2.5)) < 1e-12


def test_verdict_needs_both_periods():
    base = {"event_type": "spot_listing", "direction": "long", "клеток": 24,
            "в плюсе %": 80.0, "в плюсе без топ-3 %": 70.0, "медиана t": 2.5,
            "сделок в клетке": 40}
    table = pd.DataFrame([{**base, "period": "2022–2024"},
                          {**base, "period": "2025–2026"}])
    assert verdict(table).iloc[0]["решение"] == "ПРОХОДИТ"
    table.loc[1, "в плюсе без топ-3 %"] = 50.0
    assert verdict(table).iloc[0]["решение"] == "REJECTED"
    assert verdict(table.iloc[:1]).iloc[0]["решение"] == "REJECTED"


def main():
    test_classify_titles()
    test_symbols_from_title_and_body()
    test_effective_time_after_announcement()
    test_events_from_article_fields()
    test_stock_perpetuals_dropped()
    test_anchor_refuses_edited_effective()
    test_entry_strictly_after_anchor()
    test_no_bars_near_anchor_means_no_trade()
    test_gap_exit_uses_last_close_and_funding_inside()
    test_zero_volume_minutes_dropped()
    test_grid_and_periods()
    test_without_top_and_summary()
    test_verdict_needs_both_periods()
    print("Проверки событийного бэктеста прошли.")


if __name__ == "__main__":
    main()
