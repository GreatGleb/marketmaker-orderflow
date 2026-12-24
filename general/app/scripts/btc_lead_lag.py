"""Догоняют ли альты резкое движение BTC с задержкой в секунды.

Запускается руками, в `supervisord.conf` не добавляется. Проверка идеи
трейдера «поводырь» — постановка и критерий записаны до счёта в разделе
19.1 плана (`.ai/docs/test-bots/15-orderflow-plan.md`), параметры здесь —
константы модуля, в аргументах их нет намеренно.

Что считается:

1. **Событие** — BTCUSDT проходит `>= MOVE_PERCENTS` за 1 с на сетке
   100 мс (`impulse_express.grid_from_trades`), первое пересечение,
   следующее не раньше `COOLDOWN_SECONDS`. Каждый порог ищется
   отдельно, как в `impulse_express`.
2. **Ход альта по направлению BTC** на каждое событие: за секунду
   импульса (уже отыграно), от входа через `ENTRY_LAG_MS` до
   `HORIZONS_SECONDS` после события (что осталось забрать).
3. **Ярусы альтов** по обороту в USDT за **предыдущие** сутки: оборот
   дня события включает само событие. Первый день без предыдущего
   отбрасывается.

Сделка в каждой паре «событие × альт» — рыночный вход по направлению BTC
по последней сделке такта входа, выход по последней сделке такта
горизонта, издержки `COST_PERCENT` за круг. ДИ — с кластеризацией по
календарным дням (`dip_long_oos.clustered_stats`): одно событие двигает
сразу все альты, строки одного дня не независимы.

**Смещение в пользу гипотезы.** Цена — последняя сделка. У тонкого альта
котировки уходят за BTC раньше, чем проходит сделка, поэтому цена на
+200 мс устаревшая, по ней уже не купить. Найденное запаздывание —
верхняя оценка, отрицательный ответ окончателен.

Запуск одноразовым контейнером, июнь и июль лежат в корне репозитория:

    docker run --rm \\
      -v $PWD/data/binance/aggtrades:/data/aggtrades:ro \\
      -v $PWD/data/binance/analysis:/data/analysis \\
      -v $PWD/general:/opt/services/app/src \\
      -w /opt/services/app/src marketmaker-orderflow-general \\
      python -m app.scripts.btc_lead_lag \\
        --roots /data/aggtrades --months 2026-06,2026-07 \\
        --out /data/analysis/btc_lead_lag

Первый проход читает все архивы; его результат пишется в
`<out>_events.csv.gz`, `<out>_rows.csv.gz` и `<out>_volumes.csv.gz`, а
`--reuse` пересчитывает таблицы без чтения архивов.
"""
import argparse
from concurrent.futures import ProcessPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from app.scripts.dip_long_oos import clustered_stats, collect_tasks, month_days
from app.scripts.impulse_express import (
    BUCKETS_PER_DAY,
    BUCKETS_PER_SECOND,
    GRID_MS,
    first_crossings,
    grid_from_trades,
    read_day_trades,
)

LEADER = "BTCUSDT"
# Не альты: индекс доминации BTC считается из самого BTC.
EXCLUDED = {LEADER, "BTCDOMUSDT"}

WINDOW_SECONDS = 1
MOVE_PERCENTS = (0.2, 0.3, 0.5)
PRIMARY_MOVE = 0.3
COOLDOWN_SECONDS = 60

ENTRY_LAG_MS = 200
HORIZONS_SECONDS = (3, 10, 30, 60)
PRIMARY_HORIZON = 10
COST_PERCENT = 0.15

# (ярус, первое место, последнее место или None — до конца).
TIERS = (("A", 1, 20), ("B", 21, 100), ("C", 101, None))
MIN_TIER_C_VOLUME_USD = 5_000_000

# Порог утверждения трейдера: альт проходит после входа ≥1%.
CLAIM_MOVE_PERCENT = 1.0

SPAN = WINDOW_SECONDS * BUCKETS_PER_SECOND
ENTRY_LAG_BUCKETS = ENTRY_LAG_MS // GRID_MS
COOLDOWN_BUCKETS = COOLDOWN_SECONDS * BUCKETS_PER_SECOND
REACH = max(HORIZONS_SECONDS) * BUCKETS_PER_SECOND

# Смещения от такта события, по которым снимается цена: начало окна
# импульса, сам такт, вход и горизонты.
OFFSETS = {
    "start": -SPAN,
    "trigger": 0,
    "entry": ENTRY_LAG_BUCKETS,
    **{f"h{h}": h * BUCKETS_PER_SECOND for h in HORIZONS_SECONDS},
}


def leader_events(last: np.ndarray) -> list[tuple[float, int, int, float]]:
    """События лидера за сутки: (порог, такт, знак, ход за окно %).

    Такт события должен иметь полное окно позади и самый длинный
    горизонт впереди в тех же сутках.
    """
    with np.errstate(invalid="ignore"):
        change = np.full(last.size, np.nan)
        change[SPAN:] = (last[SPAN:] / last[:-SPAN] - 1) * 100

    valid = np.zeros(last.size, dtype=bool)
    valid[SPAN:last.size - REACH] = True
    events = []

    for threshold in MOVE_PERCENTS:
        fired = valid & (np.abs(np.nan_to_num(change)) >= threshold)

        for bucket in first_crossings(fired, COOLDOWN_BUCKETS):
            events.append((
                threshold, int(bucket),
                int(np.sign(change[bucket])), float(change[bucket]),
            ))

    return events


def prices_at(last: np.ndarray, buckets: np.ndarray) -> dict[str, np.ndarray]:
    """Цена на каждом смещении `OFFSETS` от каждого такта."""
    return {name: last[buckets + shift] for name, shift in OFFSETS.items()}


def process_leader_day(task):
    symbol, day, path = task
    grid = grid_from_trades(read_day_trades(path))

    if grid is None:
        return day, []

    last = grid[0]
    events = leader_events(last)

    if not events:
        return day, []

    buckets = np.array([bucket for _, bucket, _, _ in events])
    prices = prices_at(last, buckets)
    rows = [
        {"day": day, "threshold": threshold, "bucket": bucket,
         "sign": sign, "move": move,
         **{f"btc_{name}": values[i] for name, values in prices.items()}}
        for i, (threshold, bucket, sign, move) in enumerate(events)
    ]
    return day, rows


def process_alt_day(task):
    """Оборот альта за сутки и его цены на смещениях от тактов событий."""
    symbol, day, path, buckets = task
    trades = read_day_trades(path, extra_columns=("quantity",))
    volume = float((trades["price"] * trades["quantity"]).sum())

    if not buckets:
        return symbol, day, volume, []

    grid = grid_from_trades(trades)

    if grid is None:
        return symbol, day, volume, []

    prices = prices_at(grid[0], np.array(buckets))
    rows = [
        (bucket, *(values[i] for values in prices.values()))
        for i, bucket in enumerate(buckets)
    ]
    return symbol, day, volume, rows


def assign_tiers(volumes: pd.DataFrame) -> pd.DataFrame:
    """Ярус альта на день `day` по обороту предыдущих суток.

    Колонки результата: symbol, day, prev_volume, rank, tier. Пары ниже
    последнего яруса и тонкие хвосты (< `MIN_TIER_C_VOLUME_USD`) не
    попадают.
    """
    frame = volumes[~volumes["symbol"].isin(EXCLUDED)].copy()
    frame = frame[frame["symbol"].str.endswith("USDT")]
    frame["day"] = (
        pd.to_datetime(frame["day"]) + pd.Timedelta(days=1)
    ).dt.strftime("%Y-%m-%d")
    frame = frame.sort_values(["day", "quote_volume"], ascending=[True, False])
    frame["rank"] = frame.groupby("day").cumcount() + 1
    frame["tier"] = None

    for name, first, last in TIERS:
        inside = frame["rank"] >= first

        if last is not None:
            inside &= frame["rank"] <= last
        else:
            inside &= frame["quote_volume"] > MIN_TIER_C_VOLUME_USD

        frame.loc[inside, "tier"] = name

    frame = frame[frame["tier"].notna()]
    return frame.rename(columns={"quote_volume": "prev_volume"})[
        ["symbol", "day", "prev_volume", "rank", "tier"]
    ]


def signed_moves(rows: pd.DataFrame) -> pd.DataFrame:
    """Ходы альта в % по направлению BTC (плюс — в ту же сторону).

    `done` — от начала окна импульса до входа, уже отыграно; `follow_<h>`
    — от входа до горизонта, это и есть валовое сделки.
    """
    frame = rows.copy()
    sign = frame["sign"].to_numpy()
    frame["done"] = (frame["entry"] / frame["start"] - 1) * 100 * sign
    frame["btc_done"] = (frame["btc_entry"] / frame["btc_start"] - 1) * 100 * sign

    for h in HORIZONS_SECONDS:
        frame[f"follow_{h}"] = (frame[f"h{h}"] / frame["entry"] - 1) * 100 * sign
        frame[f"btc_follow_{h}"] = (
            (frame[f"btc_h{h}"] / frame["btc_entry"] - 1) * 100 * sign
        )

    return frame


def tier_table(frame: pd.DataFrame, horizon: int) -> pd.DataFrame:
    """Сводка по ярусам и месяцам для одного горизонта."""
    column = f"follow_{horizon}"
    result = []

    for (tier, month), group in frame.groupby(["tier", "month"], sort=True):
        result.append(summary_row(group, column, tier, month))

    for tier, group in frame.groupby("tier", sort=True):
        result.append(summary_row(group, column, tier, "итого"))

    return pd.DataFrame(result)


def summary_row(group: pd.DataFrame, column: str, tier: str, label: str) -> dict:
    gross = group[column].to_numpy()
    net = gross - COST_PERCENT
    mean, _, t, low, high = clustered_stats(net, group["day"].to_numpy())
    total_move = group["done"] + group[column]
    moved = total_move.abs() > 0.05
    share_done = (group["done"][moved] / total_move[moved]).median()

    return {
        "ярус": tier,
        "период": label,
        "событий": group[["day", "bucket"]].drop_duplicates().shape[0],
        "строк": gross.size,
        "уже отыграно": group["done"].median(),
        "доля отыгр.": share_done,
        "медиана хода": np.median(gross),
        f"доля ≥{CLAIM_MOVE_PERCENT:g}%": 100 * (gross >= CLAIM_MOVE_PERCENT).mean(),
        "валовое": gross.mean(),
        "нетто": mean,
        "95% ДИ (дни)": f"[{low:+.3f}; {high:+.3f}]",
        "t (дни)": t,
    }


def verdict(frame: pd.DataFrame) -> list[str]:
    """Критерии раздела 19.1 по основной ячейке."""
    column = f"follow_{PRIMARY_HORIZON}"
    lines = []
    passed_any = False
    claim_any = False

    for tier, group in frame.groupby("tier", sort=True):
        net = group[column].to_numpy() - COST_PERCENT
        mean, _, _, low, _ = clustered_stats(net, group["day"].to_numpy())
        months = {
            month: (part[column] - COST_PERCENT).mean()
            for month, part in group.groupby("month")
        }
        passed = (
            mean > 0 and low > 0 and len(months) >= 2
            and all(value > 0 for value in months.values())
        )
        median = group[column].median()
        claim = median >= CLAIM_MOVE_PERCENT
        passed_any |= passed
        claim_any |= claim
        per_month = ", ".join(f"{m} {v:+.3f}" for m, v in sorted(months.items()))
        lines.append(
            f"  {tier}: нетто {mean:+.3f}, нижняя граница ДИ {low:+.3f}, "
            f"по месяцам {per_month} — {'ПРОХОДИТ' if passed else 'нет'}; "
            f"медиана хода {median:+.3f}% — "
            f"{'утверждение подтверждено' if claim else 'меньше 1%'}"
        )

    lines.append(
        "Критерий «копать дальше»: "
        + ("выполнен" if passed_any else "НЕ выполнен — REJECTED")
    )
    lines.append(
        "Утверждение трейдера (≥1% за 10 с после входа): "
        + ("подтверждено" if claim_any else "опровергнуто")
    )
    return lines


def first_pass(roots: list[Path], days: list[date], workers: int):
    tasks = collect_tasks(roots, days)
    leader_tasks = [task for task in tasks if task[0] == LEADER]
    print(f"файлов {len(tasks)}, пар {len({t[0] for t in tasks})}, "
          f"дней лидера {len(leader_tasks)}", flush=True)

    events = []

    with ProcessPoolExecutor(workers) as pool:
        for _, rows in pool.map(process_leader_day, leader_tasks):
            events.extend(rows)

    events = pd.DataFrame(events)
    buckets_by_day = (
        events.groupby("day")["bucket"].apply(lambda s: sorted(set(s))).to_dict()
        if not events.empty else {}
    )
    alt_tasks = [
        (symbol, day, path, buckets_by_day.get(day, []))
        for symbol, day, path in tasks
        if symbol not in EXCLUDED and symbol.endswith("USDT")
    ]
    volumes, rows = [], []
    names = list(OFFSETS)

    with ProcessPoolExecutor(workers) as pool:
        for done, (symbol, day, volume, prices) in enumerate(
            pool.map(process_alt_day, alt_tasks, chunksize=4), 1,
        ):
            volumes.append((symbol, day, volume))
            rows.extend((symbol, day, *row) for row in prices)

            if done % 2000 == 0:
                print(f"  {done}/{len(alt_tasks)}", flush=True)

    return (
        events,
        pd.DataFrame(rows, columns=["symbol", "day", "bucket", *names]),
        pd.DataFrame(volumes, columns=["symbol", "day", "quote_volume"]),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--roots", required=True,
                        help="каталоги выгрузки через запятую")
    parser.add_argument("--months", default="2026-06,2026-07")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--out", required=True, help="префикс файлов результата")
    parser.add_argument(
        "--reuse", action="store_true",
        help="взять первый проход из <out>_*.csv.gz вместо архивов",
    )
    args = parser.parse_args()

    roots = [Path(r.strip()) for r in args.roots.split(",") if r.strip()]
    months = [m.strip() for m in args.months.split(",") if m.strip()]
    days = [day for month in months for day in month_days(month)]
    out = args.out

    if args.reuse:
        events = pd.read_csv(f"{out}_events.csv.gz")
        rows = pd.read_csv(f"{out}_rows.csv.gz")
        volumes = pd.read_csv(f"{out}_volumes.csv.gz")
    else:
        events, rows, volumes = first_pass(roots, days, args.workers)
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        events.to_csv(f"{out}_events.csv.gz", index=False)
        rows.to_csv(f"{out}_rows.csv.gz", index=False)
        volumes.to_csv(f"{out}_volumes.csv.gz", index=False)

    events["month"] = events["day"].str[:7]
    print("\nСобытий BTC (первое пересечение, кулдаун "
          f"{COOLDOWN_SECONDS} с) по порогам и месяцам:")
    print(events.pivot_table(index="threshold", columns="month",
                             values="bucket", aggfunc="count", fill_value=0))

    tiers = assign_tiers(volumes)
    per_day = tiers.groupby(["day", "tier"]).size().unstack(fill_value=0)
    print("\nАльтов в ярусе за день (медиана):")
    print(per_day.median().to_string())

    frame = rows.merge(tiers, on=["symbol", "day"])
    frame = frame.merge(
        events.drop(columns="month"), on=["day", "bucket"],
    )
    frame = frame.dropna(subset=list(OFFSETS))
    frame = frame[(frame[list(OFFSETS)] > 0).all(axis=1)]
    frame = signed_moves(frame)
    frame["month"] = frame["day"].str[:7]

    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)
    pd.set_option("display.float_format", lambda v: f"{v:+.3f}")

    primary = frame[frame["threshold"] == PRIMARY_MOVE]
    leader = events[events["threshold"] == PRIMARY_MOVE]
    sign = leader["sign"]
    btc_done = ((leader["btc_entry"] / leader["btc_start"] - 1) * 100 * sign)
    print(f"\nBTC сам после события ≥{PRIMARY_MOVE}% (медиана по событиям): "
          f"отыграно до входа {btc_done.median():+.3f}, "
          + ", ".join(
              f"+{h} с {((leader[f'btc_h{h}'] / leader['btc_entry'] - 1) * 100 * sign).median():+.3f}"
              for h in HORIZONS_SECONDS
          ))

    for horizon in HORIZONS_SECONDS:
        mark = " — ОСНОВНАЯ ЯЧЕЙКА" if horizon == PRIMARY_HORIZON else ""
        print(f"\nBTC ≥{PRIMARY_MOVE}%/{WINDOW_SECONDS} с, вход +"
              f"{ENTRY_LAG_MS} мс, выход +{horizon} с от события, издержки "
              f"{COST_PERCENT}%; ходы в % по направлению BTC{mark}:")
        table = tier_table(primary, horizon)
        print(table.to_string(index=False))
        table.to_csv(f"{out}_h{horizon}.csv", index=False)

    print("\nОписательно, другие пороги BTC, выход +"
          f"{PRIMARY_HORIZON} с:")

    for threshold in MOVE_PERCENTS:
        if threshold == PRIMARY_MOVE:
            continue

        part = frame[frame["threshold"] == threshold]

        if part.empty:
            print(f"  ≥{threshold}%: событий нет")
            continue

        table = tier_table(part, PRIMARY_HORIZON)
        print(f"  ≥{threshold}%:")
        print(table[table["период"] == "итого"].to_string(index=False))

    print("\nВердикт по разделу 19.1:")
    print("\n".join(verdict(primary)))


if __name__ == "__main__":
    main()
