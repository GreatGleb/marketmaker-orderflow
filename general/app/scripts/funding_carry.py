"""Фандинг-арбитраж (cash & carry) на истории Binance: сколько остаётся.

Запускается руками, в `supervisord.conf` не добавляется. Проверка идеи
трейдера — постановка и критерий записаны до счёта в разделе 19.2 плана
(`.ai/docs/test-bots/15-orderflow-plan.md`), параметры здесь — константы
модуля, в аргументах их нет намеренно.

Механика: лонг спота + шорт бессрочного на ту же сумму. Цена для
позиции нейтральна, шорт получает ставку фандинга при её плюсе и платит
при минусе. Капитал на $1 позиции — `CAPITAL_PER_NOTIONAL` (спот плюс
маржа шорта), доходность считается на капитал.

Варианты:

* **A — статичный** (`static_returns`): `STATIC_SYMBOLS` поровну, вход
  в первую неделю, выход в последнюю;
* **B — ротация** (`rotation_returns`): по понедельникам 00:00 UTC
  `TOP_K` пар с наибольшей суммой фандинга за прошлые 7 суток, только
  с суммой > 0, по 1/`TOP_K` позиции; пустой слот — кэш без дохода.
  Вселенная недели (`universe`) — пара со спотом `…USDT` в этом месяце и
  оборотом фьючерса за прошлый месяц ≥ `MIN_MONTH_QUOTE_VOLUME_USD`.

Издержки: `LEG_COST_PERCENT` — спот плюс фьючерс тейкером за одну
сторону, берётся с позиции на каждом входе и выходе. Базис при входе и
выходе, займы, проскальзывание и биржевой риск не учитываются: это
верхняя оценка.

Данные — `data.binance.vision`, список пар — листингом бакета **с
делистнутыми**, иначе ротация видела бы только выживших:

* `futures/um/monthly/fundingRate` — каждое начисление;
* `futures/um/monthly/klines/<s>/1d` — оборот за месяц (колонка
  `quote_volume`), файлов `1mo` после 2023 года в бакете нет;
* `spot/monthly/klines/<s>/1d` — только листинг: есть ли спот в месяце.

Запуск одноразовым контейнером; `--fetch` докачивает недостающее и
только потом считает:

    docker run --rm \\
      -v $PWD/data/binance/funding:/data/funding \\
      -v $PWD/data/binance/analysis:/data/analysis \\
      -v $PWD/general:/opt/services/app/src \\
      -w /opt/services/app/src marketmaker-orderflow-general \\
      python -m app.scripts.funding_carry --fetch \\
        --root /data/funding --out /data/analysis/funding_carry
"""
import argparse
import asyncio
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree

import httpx
import numpy as np
import pandas as pd

from app.scripts.fetch_binance_history import (
    BUCKET_URL,
    RETRIES,
    XMLNS,
    download,
    list_prefix,
)

FIRST_MONTH = "2022-01"
LAST_MONTH = "2026-10"
# Месяц перед первым — ради оборота и семидневной суммы первой недели.
FETCH_FROM_MONTH = "2021-12"

STATIC_SYMBOLS = ("BTCUSDT", "ETHUSDT")
TOP_K = 5
MIN_MONTH_QUOTE_VOLUME_USD = 1_000_000_000
LOOKBACK_DAYS = 7

# Спот 0.10% + фьючерс 0.05% тейкером за одну сторону.
LEG_COST_PERCENT = 0.15
# $1 спота + $0.5 маржи шорта с плечом 2.
CAPITAL_PER_NOTIONAL = 1.5

HURDLE_ANNUAL_PERCENT = 5.0
ROTATION_EDGE_PP = 3.0
WEEKS_PER_YEAR = 365.25 / 7

FUNDING_PREFIX = "data/futures/um/monthly/fundingRate/"
FUTURES_KLINES = "data/futures/um/monthly/klines/{symbol}/1d/"
SPOT_KLINES = "data/spot/monthly/klines/{symbol}/1d/"
CONCURRENCY = 12


def month_range(first: str, last: str) -> list[str]:
    months = []
    current = pd.Period(first, freq="M")

    while current <= pd.Period(last, freq="M"):
        months.append(str(current))
        current += 1

    return months


def month_of_key(key: str) -> str | None:
    """`...-2026-09.zip` -> `2026-09`."""
    stem = key.rsplit("/", 1)[-1]

    if not stem.endswith(".zip"):
        return None

    candidate = stem[:-4][-7:]

    try:
        datetime.strptime(candidate, "%Y-%m")
    except ValueError:
        return None

    return candidate


async def list_folders(client: httpx.AsyncClient, prefix: str) -> list[str]:
    """Имена подкаталогов под префиксом (CommonPrefixes), со страничками."""
    folders: list[str] = []
    marker = ""

    while True:
        params = {"delimiter": "/", "prefix": prefix}

        if marker:
            params["marker"] = marker

        for attempt in range(1, RETRIES + 1):
            try:
                response = await client.get(BUCKET_URL, params=params, timeout=60)
                response.raise_for_status()
                break
            except Exception:
                if attempt == RETRIES:
                    raise

                await asyncio.sleep(2 * attempt)

        tree = ElementTree.fromstring(response.content)
        page = [
            node.findtext(f"{XMLNS}Prefix") or ""
            for node in tree.findall(f"{XMLNS}CommonPrefixes")
        ]
        folders.extend(name[len(prefix):].rstrip("/") for name in page)
        truncated = (tree.findtext(f"{XMLNS}IsTruncated") or "").lower() == "true"

        if not truncated or not page:
            return folders

        marker = tree.findtext(f"{XMLNS}NextMarker") or page[-1]


async def fetch(root: Path) -> None:
    """Докачать фандинг и дневные свечи, записать карту спота по месяцам."""
    wanted = set(month_range(FETCH_FROM_MONTH, LAST_MONTH))
    limits = httpx.Limits(max_connections=CONCURRENCY)

    async with httpx.AsyncClient(limits=limits) as client:
        symbols = [
            s for s in await list_folders(client, FUNDING_PREFIX)
            if s.endswith("USDT")
        ]
        print(f"пар USDT с историей фандинга: {len(symbols)}", flush=True)
        gate = asyncio.Semaphore(CONCURRENCY)
        spot_months: dict[str, list[str]] = {}
        keys: list[str] = []

        async def catalog(symbol: str):
            async with gate:
                funding = await list_prefix(client, FUNDING_PREFIX + symbol + "/")
                klines = await list_prefix(
                    client, FUTURES_KLINES.format(symbol=symbol),
                )
                spot = await list_prefix(client, SPOT_KLINES.format(symbol=symbol))

            spot_months[symbol] = sorted(
                {m for m in map(month_of_key, spot) if m in wanted}
            )

            for key in (*funding, *klines):
                if month_of_key(key) in wanted:
                    keys.append(key)

        await asyncio.gather(*(catalog(symbol) for symbol in symbols))
        missing = [key for key in keys if not (root / key).exists()]
        print(f"файлов в периоде {len(keys)}, докачать {len(missing)}", flush=True)

        async def fetch_one(key: str):
            async with gate:
                await download(client, root, key, 0)

        for start in range(0, len(missing), 2000):
            await asyncio.gather(
                *(fetch_one(key) for key in missing[start:start + 2000])
            )
            print(f"  {min(start + 2000, len(missing))}/{len(missing)}", flush=True)

    (root / "spot_months.json").write_text(json.dumps(spot_months, indent=0))


def read_csv_zip(path: Path, names: list[str]) -> pd.DataFrame:
    """CSV из zip. В старых архивах заголовка нет, в новых есть."""
    with zipfile.ZipFile(path) as archive:
        raw = archive.read(archive.namelist()[0])

    frame = pd.read_csv(io.BytesIO(raw), header=None)

    if not str(frame.iloc[0, 0]).lstrip("-").isdigit():
        frame = frame.iloc[1:]

    frame = frame.iloc[:, :len(names)]
    frame.columns = names
    return frame


def load(root: Path):
    """Фандинг (symbol, time, rate), оборот по месяцам и карта спота."""
    funding, volumes = [], []

    for path in sorted((root / FUNDING_PREFIX).glob("*/*.zip")):
        frame = read_csv_zip(path, ["calc_time", "interval", "rate"])
        funding.append(pd.DataFrame({
            "symbol": path.parent.name,
            "time": pd.to_datetime(frame["calc_time"].astype(np.int64), unit="ms"),
            "rate": frame["rate"].astype(float),
        }))

    klines_root = root / "data/futures/um/monthly/klines"

    for path in sorted(klines_root.glob("*/1d/*.zip")):
        frame = read_csv_zip(path, [
            "open_time", "open", "high", "low", "close", "volume",
            "close_time", "quote_volume",
        ])
        volumes.append((
            path.parent.parent.name, month_of_key(path.name),
            float(frame["quote_volume"].astype(float).sum()),
        ))

    spot = json.loads((root / "spot_months.json").read_text())
    return (
        pd.concat(funding, ignore_index=True),
        pd.DataFrame(volumes, columns=["symbol", "month", "quote_volume"]),
        {symbol: set(months) for symbol, months in spot.items()},
    )


def week_starts(first_month: str, last_month: str) -> list[pd.Timestamp]:
    """Понедельники от первого в `first_month` и конец периода последним.

    Последний элемент — 00:00 UTC первого дня после `last_month`, даже
    если это не понедельник: последняя неделя короче.
    """
    start = pd.Timestamp(f"{first_month}-01")
    start += pd.Timedelta(days=(7 - start.weekday()) % 7)
    end = (pd.Period(last_month, freq="M") + 1).to_timestamp()
    starts = list(pd.date_range(start, end, freq="7D", inclusive="left"))
    return starts + [end]


def weekly_funding(funding: pd.DataFrame, bounds: list[pd.Timestamp]) -> pd.DataFrame:
    """Сумма ставок по неделям: строки — начало недели, колонки — пары.

    Неделя `i` — начисления с `bounds[i]` включительно до `bounds[i+1]`.
    Первая строка — `LOOKBACK_DAYS` суток перед первой неделей, только
    ради сигнала первой недели.
    """
    edges = [bounds[0] - pd.Timedelta(days=LOOKBACK_DAYS), *bounds]
    labels = pd.DatetimeIndex(edges[:-1])
    frame = funding[(funding["time"] >= edges[0]) & (funding["time"] < edges[-1])]
    position = np.searchsorted(
        np.array(edges, dtype="datetime64[ns]"),
        frame["time"].to_numpy(), side="right",
    ) - 1
    table = frame.assign(week=labels[position]).pivot_table(
        index="week", columns="symbol", values="rate", aggfunc="sum",
    )
    return table.reindex(labels)


def static_returns(table: pd.DataFrame, symbols=STATIC_SYMBOLS) -> pd.Series:
    """Доходность на капитал по неделям, % — вариант A."""
    weeks = table.index[1:]
    weight = 1 / len(symbols)
    gross = table.loc[weeks, list(symbols)].fillna(0).sum(axis=1) * weight * 100
    cost = pd.Series(0.0, index=weeks)
    cost.iloc[0] += LEG_COST_PERCENT
    cost.iloc[-1] += LEG_COST_PERCENT
    return (gross - cost) / CAPITAL_PER_NOTIONAL


def universe(week: pd.Timestamp, volumes: pd.DataFrame,
             spot: dict[str, set[str]]) -> set[str]:
    """Пары, которые можно взять в неделю, начинающуюся в `week`."""
    month = week.strftime("%Y-%m")
    previous = (week.to_period("M") - 1).strftime("%Y-%m")
    liquid = volumes[
        (volumes["month"] == previous)
        & (volumes["quote_volume"] >= MIN_MONTH_QUOTE_VOLUME_USD)
    ]["symbol"]
    return {symbol for symbol in liquid if month in spot.get(symbol, set())}


def rotation_returns(table: pd.DataFrame, volumes: pd.DataFrame,
                     spot: dict[str, set[str]]):
    """Вариант B. Возвращает (доходность на капитал по неделям %, выбор).

    Сигнал недели — сумма за предыдущую строку таблицы, то есть ровно за
    7 суток до понедельника; ставки самой недели в выбор не попадают.
    """
    slot = 1 / TOP_K
    held: set[str] = set()
    returns, picks = [], []
    weeks = list(table.index[1:])

    for position, week in enumerate(weeks):
        signal = table.iloc[position]
        allowed = universe(week, volumes, spot)
        candidates = signal[signal.index.isin(allowed) & (signal > 0)]
        chosen = set(candidates.nlargest(TOP_K).index)

        traded = len(chosen - held) + len(held - chosen)
        realized = table.loc[week, list(chosen)].fillna(0).sum() if chosen else 0.0
        gross = realized * slot * 100
        cost = traded * slot * LEG_COST_PERCENT

        if position == len(weeks) - 1:
            cost += len(chosen) * slot * LEG_COST_PERCENT

        returns.append((gross - cost) / CAPITAL_PER_NOTIONAL)
        picks.append((week, ",".join(sorted(chosen)), gross, cost))
        held = chosen

    return (
        pd.Series(returns, index=weeks),
        pd.DataFrame(picks, columns=["week", "symbols", "gross", "cost"]),
    )


def yearly(returns: pd.Series, bounds: list[pd.Timestamp]) -> pd.DataFrame:
    """Сложная доходность по календарным годам и годовая для неполного."""
    lengths = pd.Series(
        [(b - a).days / 7 for a, b in zip(bounds[:-1], bounds[1:])],
        index=returns.index,
    )
    rows = []

    for year, part in returns.groupby(returns.index.year):
        growth = float(np.prod(1 + part / 100))
        weeks = lengths[part.index].sum()
        rows.append({
            "год": year,
            "недель": round(weeks, 1),
            "за период %": 100 * (growth - 1),
            "годовых %": 100 * (growth ** (WEEKS_PER_YEAR / weeks) - 1),
            "худшая неделя %": part.min(),
            "недель в минусе %": 100 * (part < 0).mean(),
        })

    growth = float(np.prod(1 + returns / 100))
    weeks = lengths.sum()
    rows.append({
        "год": "весь период",
        "недель": round(weeks, 1),
        "за период %": 100 * (growth - 1),
        "годовых %": 100 * (growth ** (WEEKS_PER_YEAR / weeks) - 1),
        "худшая неделя %": returns.min(),
        "недель в минусе %": 100 * (returns < 0).mean(),
    })
    return pd.DataFrame(rows)


def verdict(static: pd.DataFrame, rotation: pd.DataFrame) -> list[str]:
    lines = []

    for name, table in (("A", static), ("B", rotation)):
        years = table[table["год"] != "весь период"]
        failed = years[years["годовых %"] < HURDLE_ANNUAL_PERCENT]["год"].tolist()
        lines.append(
            f"  {name}: " + (
                "≥ {:g}% годовых в каждом году — ПРОХОДИТ".format(
                    HURDLE_ANNUAL_PERCENT)
                if not failed else
                f"ниже {HURDLE_ANNUAL_PERCENT:g}% в {', '.join(map(str, failed))}"
            )
        )

    whole = lambda t: float(t[t["год"] == "весь период"]["годовых %"].iloc[0])
    edge = whole(rotation) - whole(static)
    lines.append(
        f"  B − A за весь период: {edge:+.1f} п.п. годовых — "
        + ("ротация оправдана" if edge >= ROTATION_EDGE_PP else "ротация не оправдана")
    )
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True, help="каталог выгрузки")
    parser.add_argument("--out", required=True, help="префикс файлов результата")
    parser.add_argument("--fetch", action="store_true",
                        help="докачать недостающее перед счётом")
    args = parser.parse_args()
    root = Path(args.root)

    if args.fetch:
        asyncio.run(fetch(root))

    funding, volumes, spot = load(root)
    print(f"начислений {len(funding)}, пар {funding['symbol'].nunique()}, "
          f"с {funding['time'].min():%Y-%m-%d} по {funding['time'].max():%Y-%m-%d}")

    bounds = week_starts(FIRST_MONTH, LAST_MONTH)
    table = weekly_funding(funding, bounds)
    static = static_returns(table)
    rotation, picks = rotation_returns(table, volumes, spot)
    sizes = [len(universe(week, volumes, spot)) for week in bounds[:-1]]
    print(f"недель {len(bounds) - 1}; вселенная ротации: мин {min(sizes)}, "
          f"медиана {int(np.median(sizes))}, макс {max(sizes)} пар")

    out = args.out
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"A": static, "B": rotation}).to_csv(f"{out}_weekly.csv")
    picks.to_csv(f"{out}_picks.csv", index=False)

    pd.set_option("display.width", 200)
    pd.set_option("display.float_format", lambda v: f"{v:+.2f}")

    static_table = yearly(static, bounds)
    rotation_table = yearly(rotation, bounds)
    print(f"\nA — {' + '.join(STATIC_SYMBOLS)} поровну, на капитал "
          f"(×{CAPITAL_PER_NOTIONAL}), после издержек:")
    print(static_table.to_string(index=False))
    print(f"\nB — ротация топ-{TOP_K} по фандингу за {LOOKBACK_DAYS} сут., "
          f"оборот ≥ ${MIN_MONTH_QUOTE_VOLUME_USD / 1e9:g} млрд/мес, спот есть:")
    print(rotation_table.to_string(index=False))

    filled = picks["symbols"].str.len() > 0
    slots = picks["symbols"].str.count(",") + filled.astype(int)
    print(f"\nB: средняя занятость слотов {slots.mean():.1f}/{TOP_K}, "
          f"издержки {picks['cost'].sum():.1f}% позиции за период, "
          f"валовый фандинг {picks['gross'].sum():.1f}%")
    top = picks["symbols"].str.split(",").explode()
    print("Чаще всего в ротации:",
          ", ".join(f"{s} {n}" for s, n in top[top != ""].value_counts().head(10).items()))

    static_table.to_csv(f"{out}_A.csv", index=False)
    rotation_table.to_csv(f"{out}_B.csv", index=False)
    print("\nВердикт по разделу 19.2:")
    print("\n".join(verdict(static_table, rotation_table)))


if __name__ == "__main__":
    main()
