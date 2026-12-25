"""Исполнимость шорта фьючерсного делистинга (раздел 25.6 плана).

Запускается руками. Ничего не скачивает и сетку заново не гонит: берёт
готовые сделки `event_backtest_trades.csv.gz` (`futures_delisting`, шорт,
якорь `announced`) и время запрета новых позиций `no_open_at_utc` из
`events.csv` (`binance_announcements.py`).

Варианты отбора:

* `все` — как в 25.5;
* `удержание до запрета` — вход и выход не позже запрета (основной);
* `вход до запрета` — только вход раньше запрета: закрыть шорт можно и
  после него, запрет касается лишь новых позиций.

Событие без времени запрета в тексте в отфильтрованные варианты не
входит: исполнимость по нему не подтверждена.

    docker run --rm --network none --entrypoint python \\
      -v $PWD/data/events:/data/events \\
      -v $PWD/data/binance/analysis:/data/analysis \\
      -v $PWD/general:/opt/services/app/src \\
      -w /opt/services/app/src marketmaker-orderflow-general \\
      -m app.scripts.delisting_feasibility
"""
import argparse
from pathlib import Path

import pandas as pd

from app.scripts.binance_announcements import read_events
from app.scripts.event_backtest import PERIODS, parse_time, plateau, summarize, to_ms

EVENT_TYPE = "futures_delisting"
VARIANTS = ("все", "удержание до запрета", "вход до запрета")
CELL_COLUMNS = ["period", "delay_min", "hold_min", "сделок", "дней", "среднее %",
                "медиана %", "среднее без топ-3 %", "t по дням"]


def select_trades(trades: pd.DataFrame) -> pd.DataFrame:
    return trades[(trades["event_type"] == EVENT_TYPE)
                  & (trades["direction"] == "short")
                  & (trades["anchor"] == "announced")]


def feasible(trades: pd.DataFrame, no_open_ms: dict[str, int], variant: str) -> pd.DataFrame:
    """Сделки, прошедшие вариант; без времени запрета — не проходят."""
    if variant == "все":
        return trades

    limit = trades["event_id"].map(no_open_ms)      # NaN сравнивается как False

    if variant == "вход до запрета":
        return trades[trades["entry_ms"] < limit]

    return trades[(trades["entry_ms"] < limit) & (trades["exit_ms"] <= limit)]


def lead_table(events: list[dict]) -> pd.DataFrame:
    """Сколько времени от публикации до запрета и от запрета до снятия."""
    rows = []

    for event in events:
        announced = parse_time(event["announced_at_utc"])
        ban = parse_time(event["no_open_at_utc"])
        settle = parse_time(event["settle_at_utc"])
        rows.append({
            "опубликовано": event["announced_at_utc"], "символ": event["symbol"],
            "запрет": event["no_open_at_utc"], "снятие": event["settle_at_utc"],
            "до запрета, мин": (ban - announced).total_seconds() / 60 if ban else None,
            "запрет до снятия, мин":
                (settle - ban).total_seconds() / 60 if ban and settle else None,
            "плечо": f"{event['max_leverage_before']}→{event['max_leverage_after']}".strip("→"),
            "лимит": f"{event['position_limit_before']}→{event['position_limit_after']}".strip("→"),
            "плечо с": event["leverage_change_at_utc"],
        })

    return pd.DataFrame(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--events", default="/data/events/events.csv")
    parser.add_argument("--trades", default="/data/analysis/event_backtest_trades.csv.gz")
    parser.add_argument("--out", default="/data/analysis/delisting_feasibility.csv")
    args = parser.parse_args()

    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)
    pd.set_option("display.max_rows", 200)
    pd.set_option("display.float_format", lambda v: f"{v:+.2f}")

    events = [e for e in read_events(Path(args.events)) if e["event_type"] == EVENT_TYPE]
    print(lead_table(events).to_string(index=False))

    no_open_ms = {e["event_id"]: to_ms(parse_time(e["no_open_at_utc"]))
                  for e in events if e["no_open_at_utc"]}
    trades = select_trades(pd.read_csv(args.trades))
    print(f"\nсобытий {len(events)}, с временем запрета {len(no_open_ms)}; "
          f"сделок {len(trades)} по {trades['event_id'].nunique()} событиям")
    parts = []

    for variant in VARIANTS:
        kept = feasible(trades, no_open_ms, variant)
        summary = summarize(kept)
        parts.append(summary.assign(вариант=variant))
        print(f"\n=== {variant}: сделок {len(kept)}, событий {kept['event_id'].nunique()}")
        print(summary[CELL_COLUMNS].to_string(index=False))
        print(plateau(summary).to_string(index=False))

        for label in PERIODS:
            cells = summary[summary["period"] == label]
            print(f"{label}: медиана по клеткам — среднее {cells['среднее %'].median():+.2f}, "
                  f"медиана {cells['медиана %'].median():+.2f}, "
                  f"без топ-3 {cells['среднее без топ-3 %'].median():+.2f}, "
                  f"t {cells['t по дням'].median():+.2f}, сделок {cells['сделок'].median():.0f}, "
                  f"дней {cells['дней'].median():.0f}")

    pd.concat(parts).to_csv(args.out, index=False)


if __name__ == "__main__":
    main()
