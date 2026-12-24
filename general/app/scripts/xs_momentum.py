"""Кросс-секционный моментум на дневках: топ-10 по доходности за L дней.

Запускается руками, в `supervisord.conf` не добавляется. ТЗ трейдера с
закрытыми развилками и бенчмарком записано до счёта в разделе 22 плана
(`.ai/docs/test-bots/15-orderflow-plan.md`); параметры здесь —
константы модуля, в аргументах их нет намеренно.

В день ребалансировки D (`rebalance_days`) вселенная — топ-`UNIVERSE`
по среднему обороту за `VOLUME_DAYS` дней (`universe_on`), сигнал —
close_D / close_{D−L} − 1. Сделки — по открытию D+1, между
ребалансировками держится количество (`simulate`). Издержки
`COST_PERCENT` от оборота, фандинг — реальные начисления за день по
закрытию дня.

Бенчмарк — равновесная корзина всей вселенной той же частоты с теми же
издержками: без него лонг-моментум неотличим от беты рынка.

Данные — дневные свечи и фандинг из каталога `funding_carry.py`
(`data/binance/funding`). `--fetch` докачивает дневные свечи за
`FETCH_FROM_MONTH`…ноябрь 2021 — для окна в 90 дней к 1 января 2022.

    docker run --rm --memory 3g \\
      -v $PWD/data/binance/funding:/data/funding \\
      -v $PWD/data/binance/analysis:/data/analysis \\
      -v $PWD/general:/opt/services/app/src \\
      -w /opt/services/app/src marketmaker-orderflow-general \\
      python -m app.scripts.xs_momentum --fetch \\
        --root /data/funding --out /data/analysis/xs_momentum
"""
import argparse
import asyncio
import itertools
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

from app.scripts.fetch_binance_history import download, list_prefix
from app.scripts.funding_carry import (
    CONCURRENCY,
    month_of_key,
    month_range,
    read_csv_zip,
)
from app.scripts.pairs_statarb import funding_frame
from app.scripts.trend_breakout import KLINE_COLUMNS, PERIODS, tradable

LOOKBACKS = (30, 60, 90)
FREQUENCIES = ("weekly", "monthly")
BOOKS = ("long", "long_short")
CONFIGS = list(itertools.product(LOOKBACKS, FREQUENCIES, BOOKS))

UNIVERSE = 100
VOLUME_DAYS = 30
TOP = 10
COST_PERCENT = 0.15

MIN_PASSING_CONFIGS = 9
MIN_MEDIAN_SHARPE = 0.5

FETCH_FROM_MONTH = "2021-08"
FETCH_TO_MONTH = "2021-11"
FUTURES_KLINES_1D = "data/futures/um/monthly/klines/{symbol}/1d/"


async def fetch(root: Path) -> None:
    """Дневные свечи за осень 2021 для пар, у которых есть декабрь 2021."""
    base = root / "data/futures/um/monthly/klines"
    symbols = sorted(
        path.parent.parent.name
        for path in base.glob("*/1d/*-1d-2021-12.zip")
        if tradable(path.parent.parent.name)
    )
    wanted = set(month_range(FETCH_FROM_MONTH, FETCH_TO_MONTH))

    async with httpx.AsyncClient(
        limits=httpx.Limits(max_connections=CONCURRENCY),
    ) as client:
        gate = asyncio.Semaphore(CONCURRENCY)
        keys: list[str] = []

        async def catalog(symbol: str):
            async with gate:
                listing = await list_prefix(
                    client, FUTURES_KLINES_1D.format(symbol=symbol),
                )
            keys.extend(k for k in listing if month_of_key(k) in wanted)

        await asyncio.gather(*(catalog(s) for s in symbols))
        missing = [k for k in keys if not (root / k).exists()]
        print(f"пар с декабрём 2021: {len(symbols)}, докачать {len(missing)}",
              flush=True)

        async def one(key: str):
            async with gate:
                await download(client, root, key, 0)

        await asyncio.gather(*(one(k) for k in missing))


def daily_bars(root: Path) -> dict[str, pd.DataFrame]:
    """Широкие таблицы open/close/quote_volume по дням, колонки — пары."""
    parts = {"open": [], "close": [], "quote_volume": []}

    for folder in sorted((root / "data/futures/um/monthly/klines").glob("*/1d")):
        symbol = folder.parent.name

        if not tradable(symbol):
            continue

        files = sorted(folder.glob("*.zip"))

        if not files:
            continue

        frame = pd.concat([read_csv_zip(p, KLINE_COLUMNS) for p in files],
                          ignore_index=True)
        index = pd.to_datetime(frame["open_time"].astype(np.int64), unit="ms")

        for name in parts:
            series = pd.Series(frame[name].astype(float).to_numpy(),
                               index=index, name=symbol)
            parts[name].append(series[~series.index.duplicated()])

    return {name: pd.concat(s, axis=1).sort_index() for name, s in parts.items()}


def rebalance_days(index: pd.DatetimeIndex, frequency: str,
                   begin: pd.Timestamp, end: pd.Timestamp) -> list[pd.Timestamp]:
    """Дни решения: день перед началом периода и расписание внутри.

    Решение последнего дня периода не нужно — исполнять его некогда.
    """
    inside = index[(index >= begin) & (index < end - pd.Timedelta(days=1))]

    if frequency == "weekly":
        scheduled = inside[inside.weekday == 6]
    else:
        scheduled = inside[inside.is_month_end]

    return [begin - pd.Timedelta(days=1), *scheduled]


def universe_on(day: pd.Timestamp, close: pd.DataFrame, volume: pd.DataFrame,
                lookback: int) -> pd.Series:
    """Сигнал вселенной на закрытии `day`: доходность за `lookback` дней.

    Вселенная — топ-`UNIVERSE` по среднему обороту за `VOLUME_DAYS` дней,
    включая `day`, у которых все эти дни есть и есть цена L дней назад.
    """
    window = volume.loc[day - pd.Timedelta(days=VOLUME_DAYS - 1):day]
    complete = window.notna().sum() == VOLUME_DAYS
    average = window.mean()[complete]
    past_day = day - pd.Timedelta(days=lookback)

    if past_day not in close.index:
        return pd.Series(dtype=float)

    now, past = close.loc[day], close.loc[past_day]
    momentum = (now / past - 1)[average.index].dropna()
    liquid = average[momentum.index].nlargest(UNIVERSE).index
    return momentum[liquid]


def target_weights(momentum: pd.Series, book: str) -> pd.Series:
    if book == "benchmark":
        return pd.Series(1 / len(momentum), index=momentum.index)

    ranked = momentum.sort_values(ascending=False)

    if book == "long":
        return pd.Series(1 / TOP, index=ranked.index[:TOP])

    half = 0.5 / TOP
    return pd.concat([pd.Series(half, index=ranked.index[:TOP]),
                      pd.Series(-half, index=ranked.index[-TOP:])])


def simulate(open_: pd.DataFrame, close: pd.DataFrame, funding: pd.DataFrame,
             decisions: dict[pd.Timestamp, pd.Series],
             begin: pd.Timestamp, end: pd.Timestamp):
    """Капитал на закрытии каждого дня периода, издержки, фандинг, оборот.

    `decisions` — веса, решённые на закрытии дня-ключа; исполняются по
    открытию следующего дня. Капитал с 1.0.
    """
    days = close.index[(close.index >= begin) & (close.index < end)]
    cash, qty = 1.0, pd.Series(dtype=float)
    costs = paid = turnover = 0.0
    equity = []
    rate = COST_PERCENT / 100

    for day in days:
        previous = day - pd.Timedelta(days=1)
        held = qty[qty != 0]

        # Делистинг: свечи нет — выход по последнему закрытию.
        gone = [s for s in held.index if not np.isfinite(close.at[day, s])]

        for symbol in gone:
            last = close.loc[:previous, symbol].dropna().iloc[-1]
            value = qty[symbol] * last
            cash += value - abs(value) * rate
            costs += abs(value) * rate
            turnover += abs(value)
            qty = qty.drop(symbol)

        if previous in decisions:
            prices = open_.loc[day]
            marks = qty * prices.reindex(qty.index)
            value = cash + marks.sum()
            target = decisions[previous]
            target = target[np.isfinite(prices.reindex(target.index))]
            symbols = qty.index.union(target.index)
            current = qty.reindex(symbols, fill_value=0.0)
            wanted = (target.reindex(symbols, fill_value=0.0) * value
                      / prices.reindex(symbols))
            wanted = wanted.fillna(0.0)
            trade = (wanted - current) * prices.reindex(symbols).fillna(0.0)
            traded = trade.abs().sum()
            cash -= trade.sum() + traded * rate
            costs += traded * rate
            turnover += traded
            qty = wanted[wanted != 0]

        prices = close.loc[day].reindex(qty.index)
        fund = funding.loc[day].reindex(qty.index).fillna(0.0) if day in funding.index \
            else pd.Series(0.0, index=qty.index)
        charge = float((qty * prices * fund).sum())
        cash -= charge
        paid += charge
        equity.append(cash + float((qty * prices).sum()))

    return pd.Series(equity, index=days), costs, -paid, turnover


def metrics(equity: pd.Series) -> dict:
    returns = equity.pct_change().dropna()
    years = (equity.index[-1] - equity.index[0]).days / 365.25
    total = equity.iloc[-1] / 1.0 - 1
    return {
        "доходность %": 100 * total,
        "CAGR %": (100 * ((1 + total) ** (1 / years) - 1)
                   if total > -1 else -100.0),
        "Sharpe": (returns.mean() / returns.std() * np.sqrt(365)
                   if returns.std() > 0 else np.nan),
        "MaxDD %": 100 * (equity / equity.cummax() - 1).min(),
    }


def run(lookback, frequency, book, label, bars, funding):
    begin, end = (pd.Timestamp(v) for v in PERIODS[label])
    close, open_, volume = bars["close"], bars["open"], bars["quote_volume"]
    decisions = {}

    for day in rebalance_days(close.index, frequency, begin, end):
        momentum = universe_on(day, close, volume, lookback)

        if len(momentum) >= 2 * TOP:
            decisions[day] = target_weights(momentum, book)

    equity, costs, fund, turnover = simulate(open_, close, funding, decisions,
                                             begin, end)
    return {
        "L": lookback, "частота": frequency, "портфель": book, "период": label,
        **metrics(equity),
        "издержки %": 100 * costs, "фандинг %": 100 * fund,
        "оборот, капиталов": turnover,
    }


def verdict(table: pd.DataFrame) -> list[str]:
    lines = []
    passed_all = True

    for label in PERIODS:
        part = table[(table["период"] == label)
                     & (table["портфель"] != "benchmark")]
        passing = (part["доходность %"] > 0).sum()
        sharpe = part["Sharpe"].median()
        longs = part[part["портфель"] == "long"]
        bench = table[(table["период"] == label)
                      & (table["портфель"] == "benchmark")]
        beats = all(
            longs[longs["частота"] == f]["Sharpe"].median()
            > bench[bench["частота"] == f]["Sharpe"].iloc[0]
            for f in FREQUENCIES
        )
        ok = (passing >= MIN_PASSING_CONFIGS and sharpe > MIN_MEDIAN_SHARPE
              and beats)
        passed_all &= ok
        lines.append(
            f"  {label}: в плюсе {passing}/{len(part)} (нужно ≥ "
            f"{MIN_PASSING_CONFIGS}), медианный Sharpe {sharpe:+.2f} (нужно > "
            f"{MIN_MEDIAN_SHARPE}), лонг обгоняет корзину по Sharpe — "
            f"{'да' if beats else 'нет'} — {'ПРОХОДИТ' if ok else 'нет'}"
        )

    lines.append("Критерий раздела 22.4: "
                 + ("выполнен" if passed_all else "НЕ выполнен — REJECTED"))
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True, help="каталог выгрузки")
    parser.add_argument("--out", required=True, help="префикс файлов результата")
    parser.add_argument("--fetch", action="store_true",
                        help="докачать дневные свечи осени 2021")
    args = parser.parse_args()
    root = Path(args.root)

    if args.fetch:
        asyncio.run(fetch(root))

    bars = daily_bars(root)
    raw = funding_frame(root, list(bars["close"].columns))
    funding = (raw.assign(day=raw["time"].dt.normalize())
               .pivot_table(index="day", columns="symbol", values="rate",
                            aggfunc="sum"))
    print(f"пар {bars['close'].shape[1]}, дней {bars['close'].shape[0]}, "
          f"с {bars['close'].index[0]:%Y-%m-%d}", flush=True)

    rows = []
    tasks = [(*c, label) for c in CONFIGS for label in PERIODS]
    tasks += [(LOOKBACKS[0], f, "benchmark", label)
              for f in FREQUENCIES for label in PERIODS]

    for lookback, frequency, book, label in tasks:
        row = run(lookback, frequency, book, label, bars, funding)
        rows.append(row)
        print(f"  L={lookback} {frequency} {book} {label}: "
              f"{row['доходность %']:+.1f}%, Sharpe {row['Sharpe']:+.2f}",
              flush=True)

    table = pd.DataFrame(rows)
    table["L"] = table["L"].astype(object)
    table.loc[table["портфель"] == "benchmark", "L"] = "—"
    out = args.out
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    table.to_csv(f"{out}.csv", index=False)

    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)
    pd.set_option("display.float_format", lambda v: f"{v:+.2f}")

    for label in PERIODS:
        print(f"\n{label}, топ-{TOP} из топ-{UNIVERSE} по обороту, издержки "
              f"{COST_PERCENT}% от оборота, фандинг учтён:")
        print(table[table["период"] == label].drop(columns="период")
              .to_string(index=False))

        btc = bars["close"]["BTCUSDT"]
        begin, end = PERIODS[label]
        btc = btc[(btc.index >= begin) & (btc.index < end)]
        print("держать BTC:", {k: round(v, 2)
                               for k, v in metrics(btc / btc.iloc[0]).items()})

    print("\nВердикт по разделу 22.4:")
    print("\n".join(verdict(table)))


if __name__ == "__main__":
    main()
