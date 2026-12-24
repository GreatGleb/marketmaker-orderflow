"""Событийный бэктест по анонсам Binance с сеткой гипотез.

Запускается руками, в `supervisord.conf` не добавляется. События — из
`events.csv`, который собирает `binance_announcements.py`. Торгуем
USDT-перпетуал базы события (`PEPE` → `PEPEUSDT`, иначе `1000PEPEUSDT`
и т. п.) по минутным свечам `data.binance.vision`; недостающие сутки
докачиваются в тот же каталог-зеркало, что у `funding_carry.py`.

**Сетка** (`DEFAULT_GRID`, свой — `--grid` с JSON-файлом или строкой):

* `anchor` — от чего отсчитывать: `announced` (публикация анонса) или
  `effective` (время вступления в силу из текста анонса);
* `delay_min` — вход через столько минут после якоря;
* `hold_min` — удержание;
* `direction` — словарь «тип события → список направлений».

Каждая клетка «тип × направление × якорь × задержка × удержание»
считается отдельно в двух периодах (`PERIODS`, по дате публикации).

**Запрет заглядывания вперёд:**

* вход — открытие первой минутной свечи, которая начинается не раньше
  `якорь + задержка`, и задержка не меньше 1 минуты: цена сделки всегда
  позже публикации; свеча дальше `GAP_TOLERANCE_MIN` от цели — события
  нет (контракт ещё не торговался или стоял);
* время вступления в силу берётся из текущей версии статьи. Если статью
  правили позже `EDIT_TOLERANCE_MIN` после публикации, якорь `effective`
  мог появиться задним числом — такие события по нему пропускаются
  (`--allow-edited` снимает запрет, считать это только описательно);
* выбор событий (`--start`, `--end`, `--limit`) — только по времени
  публикации; тип и символ известны из заголовка в момент публикации;
* свечи с нулевым объёмом выбрасываются (после делистинга архив
  отдаёт замершую цену) — поэтому якорь `effective` у делистингов
  почти всегда пуст: торгов после снятия контракта нет;
* выход — открытие первой свечи не раньше `вход + удержание`; если её
  нет (делистинг, дыра), — закрытие последней свечи до цели, сделка
  помечается `truncated`;
* фандинг — реальные начисления строго внутри удержания, лонг платит.

Издержки: `--fee-roundtrip` (% за круг) плюс `--slippage-bps` на каждую
сторону. В сводке у каждой клетки — среднее, медиана, доля плюсовых,
t по дням (сделки одного дня усредняются: анонсы пачками), и те же
среднее и сумма **без трёх лучших сделок**.

Полный прогон — часы (докачка минутных свечей для тысяч событий), его
запускают в фоне; `--smoke` — 10 событий и короткая сетка.

    docker run --rm --entrypoint python \\
      -v $PWD/data/events:/data/events \\
      -v $PWD/data/binance/funding:/data/funding \\
      -v $PWD/data/binance/analysis:/data/analysis \\
      -v $PWD/general:/opt/services/app/src \\
      -w /opt/services/app/src marketmaker-orderflow-general \\
      -m app.scripts.event_backtest --smoke \\
        --out /data/analysis/event_backtest_smoke
"""
import argparse
import asyncio
import io
import itertools
import json
import math
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

from app.scripts.binance_announcements import EVENT_TYPES, read_events

BASE_URL = "https://data.binance.vision"
MINUTE_KEY = "data/futures/um/daily/klines/{inst}/1m/{inst}-1m-{day}.zip"
FUNDING_KEY = "data/futures/um/monthly/fundingRate/{inst}/{inst}-fundingRate-{month}.zip"
INSTRUMENT_PREFIXES = ("", "1000", "1000000", "1M")
CONCURRENCY = 8

DEFAULT_GRID = {
    "anchor": ["announced", "effective"],
    "delay_min": [1, 5, 15],
    "hold_min": [15, 60, 240, 1440],
    "direction": {
        "spot_listing": ["long"],
        "futures_listing": ["long", "short"],
        "spot_delisting": ["short"],
        "futures_delisting": ["short"],
        "leverage_change": ["long", "short"],
        "funding_change": ["long", "short"],
    },
}
SMOKE_GRID = {**DEFAULT_GRID, "delay_min": [1], "hold_min": [15, 60]}
SMOKE_EVENTS = 10
SMOKE_LAG_DAYS = 7                 # дневные файлы появляются с задержкой

GAP_TOLERANCE_MIN = 5
EDIT_TOLERANCE_MIN = 10
FEE_ROUNDTRIP_PERCENT = 0.10       # тейкер 0.05% × 2
SLIPPAGE_BPS = 5.0                 # на каждую сторону
TOP_EXCLUDED = 3

# Критерий раздела 25 плана, записан до полного прогона. Гипотеза —
# пара «тип события × направление»; проходит, если в каждом периоде
# выполнено всё сразу.
MIN_SHARE_POSITIVE = 2 / 3         # доля клеток сетки со средним > 0
MIN_SHARE_ROBUST = 2 / 3           # то же без трёх лучших сделок клетки
MIN_MEDIAN_T = 2.0                 # медиана t по дням
MIN_MEDIAN_TRADES = 30             # медиана сделок в клетке

PERIODS = {
    "2022–2024": ("2022-01-01", "2025-01-01"),
    "2025–2026": ("2025-01-01", "2027-01-01"),
}
MINUTE_COLUMNS = ["open_time", "open", "high", "low", "close", "volume"]
MINUTE_MS = 60_000


def parse_time(value: str) -> datetime | None:
    if not value:
        return None

    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def to_ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def load_grid(value: str | None, smoke: bool) -> dict:
    grid = dict(SMOKE_GRID if smoke else DEFAULT_GRID)

    if value:
        path = Path(value)
        grid.update(json.loads(path.read_text() if path.exists() else value))

    unknown = set(grid["direction"]) - set(EVENT_TYPES)
    bad_anchor = set(grid["anchor"]) - {"announced", "effective"}
    assert not unknown, f"неизвестные типы событий: {unknown}"
    assert not bad_anchor, f"неизвестные якоря: {bad_anchor}"
    assert min(grid["delay_min"]) >= 1, "задержка меньше минуты — вход по цене до анонса"
    assert all(d in ("long", "short") for v in grid["direction"].values() for d in v)
    return grid


def anchor_time(event: dict, anchor: str, allow_edited: bool) -> datetime | None:
    """Якорь события или None, если по нему считать нельзя."""
    announced = parse_time(event["announced_at_utc"])

    if anchor == "announced":
        return announced

    effective = parse_time(event["effective_at_utc"])
    updated = parse_time(event.get("updated_at_utc", ""))

    if effective is None or effective < announced:
        return None

    if (not allow_edited and updated is not None
            and updated > announced + timedelta(minutes=EDIT_TOLERANCE_MIN)):
        return None

    return effective


def select_events(events: list[dict], start: str | None, end: str | None,
                  limit: int | None, grid: dict) -> list[dict]:
    """Фильтр только по времени публикации и типу; свежие первыми."""
    begin = parse_time(f"{start}T00:00:00Z") if start else None
    stop = parse_time(f"{end}T00:00:00Z") if end else None
    out = []

    for event in sorted(events, key=lambda e: e["announced_at_utc"], reverse=True):
        announced = parse_time(event["announced_at_utc"])

        if event["event_type"] not in grid["direction"]:
            continue

        if (begin and announced < begin) or (stop and announced >= stop):
            continue

        out.append(event)

    return out[:limit] if limit else out


def needed_days(event: dict, grid: dict, allow_edited: bool) -> list[str]:
    span = max(grid["delay_min"]) + max(grid["hold_min"]) + GAP_TOLERANCE_MIN
    days = set()

    for anchor in grid["anchor"]:
        moment = anchor_time(event, anchor, allow_edited)

        if moment is None:
            continue

        day = moment.date()

        while day <= (moment + timedelta(minutes=span)).date():
            days.add(day.isoformat())
            day += timedelta(days=1)

    return sorted(days)


class Store:
    """Зеркало data.binance.vision на диске; 404 помечается `.missing`."""

    def __init__(self, root: Path):
        self.root = root

    def path(self, key: str) -> Path:
        return self.root / key

    def known(self, key: str) -> bool:
        path = self.path(key)
        return path.exists() or path.with_suffix(".missing").exists()

    def has(self, key: str) -> bool:
        return self.path(key).exists()

    async def fetch(self, keys: list[str]) -> None:
        missing = [k for k in dict.fromkeys(keys) if not self.known(k)]

        if not missing:
            return

        gate = asyncio.Semaphore(CONCURRENCY)

        async with httpx.AsyncClient(limits=httpx.Limits(max_connections=CONCURRENCY)) as client:
            async def one(key):
                async with gate:
                    target = self.path(key)
                    target.parent.mkdir(parents=True, exist_ok=True)

                    for attempt in range(1, 4):
                        try:
                            response = await client.get(f"{BASE_URL}/{key}", timeout=120)

                            if response.status_code == 404:
                                target.with_suffix(".missing").touch()
                                return

                            response.raise_for_status()
                            temporary = target.with_suffix(".part")
                            temporary.write_bytes(response.content)
                            temporary.replace(target)
                            return
                        except httpx.HTTPError:
                            if attempt == 3:
                                print(f"  не скачалось: {key}", flush=True)
                                return

                            await asyncio.sleep(2 * attempt)

            for start in range(0, len(missing), 1000):
                await asyncio.gather(*(one(k) for k in missing[start:start + 1000]))

                if len(missing) > 1000:
                    print(f"  файлов {min(start + 1000, len(missing))}/{len(missing)}",
                          flush=True)

    def csv(self, key: str, names: list[str]) -> pd.DataFrame | None:
        if not self.has(key):
            return None

        with zipfile.ZipFile(self.path(key)) as archive:
            raw = archive.read(archive.namelist()[0])

        frame = pd.read_csv(io.BytesIO(raw), header=None)

        if not str(frame.iloc[0, 0]).lstrip("-").isdigit():
            frame = frame.iloc[1:]

        frame = frame.iloc[:, :len(names)]
        frame.columns = names
        return frame.astype(float)


async def resolve_instruments(store: Store, events: list[dict], grid: dict,
                              allow_edited: bool) -> dict[str, str | None]:
    """База → перпетуал, у которого есть минутки на первый нужный день."""
    first_day = {}

    for event in events:
        days = needed_days(event, grid, allow_edited)

        if days:
            first_day.setdefault(event["symbol"], days[0])

    resolved: dict[str, str | None] = {}
    pending = dict(first_day)

    for prefix in INSTRUMENT_PREFIXES:
        if not pending:
            break

        keys = {base: MINUTE_KEY.format(inst=f"{prefix}{base}USDT", day=day)
                for base, day in pending.items()}
        await store.fetch(list(keys.values()))

        for base, key in keys.items():
            if store.has(key):
                resolved[base] = f"{prefix}{base}USDT"
                pending.pop(base)

    resolved.update({base: None for base in pending})
    return resolved


def minutes(store: Store, inst: str, days: list[str]) -> pd.DataFrame:
    parts = [store.csv(MINUTE_KEY.format(inst=inst, day=d), MINUTE_COLUMNS) for d in days]
    parts = [p for p in parts if p is not None]

    if not parts:
        return pd.DataFrame(columns=MINUTE_COLUMNS)

    frame = pd.concat(parts, ignore_index=True)
    frame["open_time"] = frame["open_time"].astype(np.int64)
    # После делистинга (и в остановки торгов) архив отдаёт минутки с нулевым
    # объёмом и замершей ценой — по ним сделку не совершить.
    frame = frame[frame["volume"] > 0]
    return frame.drop_duplicates("open_time").sort_values("open_time", ignore_index=True)


def funding_rates(store: Store, inst: str, months: list[str]) -> pd.DataFrame:
    parts = [store.csv(FUNDING_KEY.format(inst=inst, month=m), ["time", "interval", "rate"])
             for m in months]
    parts = [p for p in parts if p is not None]

    if not parts:
        return pd.DataFrame(columns=["time", "rate"])

    frame = pd.concat(parts, ignore_index=True)
    frame["time"] = frame["time"].astype(np.int64)
    return frame[["time", "rate"]]


def trade(bars: pd.DataFrame, funding: pd.DataFrame, anchor_ms: int,
          delay_min: int, hold_min: int, side: int) -> dict | None:
    """Одна сделка в долях номинала без издержек, или None.

    `bars` — минутки по возрастанию open_time (мс). Вход — первая
    свеча с open_time ≥ якорь + задержка (округление вверх до минуты),
    не дальше `GAP_TOLERANCE_MIN` от цели.
    """
    assert delay_min >= 1
    times = bars["open_time"].to_numpy()
    target = anchor_ms + delay_min * MINUTE_MS
    target = -(-target // MINUTE_MS) * MINUTE_MS
    e = int(np.searchsorted(times, target, side="left"))

    if e >= len(times) or times[e] - target > GAP_TOLERANCE_MIN * MINUTE_MS:
        return None

    entry_ms = int(times[e])
    assert entry_ms > anchor_ms
    entry = float(bars["open"].iat[e])
    exit_target = entry_ms + hold_min * MINUTE_MS
    x = int(np.searchsorted(times, exit_target, side="left"))
    truncated = x >= len(times) or times[x] - exit_target > GAP_TOLERANCE_MIN * MINUTE_MS

    if truncated:
        last = x - 1

        if last <= e:
            return None

        exit_ms = int(times[last]) + MINUTE_MS
        exit_price = float(bars["close"].iat[last])
    else:
        exit_ms = int(times[x])
        exit_price = float(bars["open"].iat[x])

    inside = funding[(funding["time"] > entry_ms) & (funding["time"] < exit_ms)]
    return {
        "entry_ms": entry_ms,
        "exit_ms": exit_ms,
        "entry": entry,
        "exit": exit_price,
        "gross": side * (exit_price / entry - 1),
        "funding": float(-side * inside["rate"].sum()),
        "truncated": truncated,
    }


def period_of(announced: datetime) -> str | None:
    for label, (begin, end) in PERIODS.items():
        if parse_time(f"{begin}T00:00:00Z") <= announced < parse_time(f"{end}T00:00:00Z"):
            return label

    return None


def simulate(store: Store, events: list[dict], instruments: dict, grid: dict,
             fee_roundtrip: float, slippage_bps: float,
             allow_edited: bool) -> tuple[pd.DataFrame, dict]:
    rows = []
    skipped = {"нет контракта": 0, "нет якоря": 0, "нет цены у якоря": 0}
    cost = fee_roundtrip + 2 * slippage_bps / 100

    for event in events:
        inst = instruments.get(event["symbol"])

        if inst is None:
            skipped["нет контракта"] += 1
            continue

        announced = parse_time(event["announced_at_utc"])
        period = period_of(announced)
        days = needed_days(event, grid, allow_edited)
        bars = minutes(store, inst, days)
        months = sorted({d[:7] for d in days})
        funding = funding_rates(store, inst, months)

        for anchor in grid["anchor"]:
            moment = anchor_time(event, anchor, allow_edited)

            if moment is None:
                skipped["нет якоря"] += 1
                continue

            for delay, hold, direction in itertools.product(
                grid["delay_min"], grid["hold_min"], grid["direction"][event["event_type"]],
            ):
                side = 1 if direction == "long" else -1
                result = trade(bars, funding, to_ms(moment), delay, hold, side)

                if result is None:
                    skipped["нет цены у якоря"] += 1
                    continue

                net = 100 * (result["gross"] + result["funding"]) - cost
                rows.append({
                    "event_id": event["event_id"], "symbol": event["symbol"],
                    "instrument": inst, "event_type": event["event_type"],
                    "article_code": event["article_code"], "period": period,
                    "announced_at_utc": event["announced_at_utc"],
                    "day": announced.date().isoformat(),
                    "anchor": anchor, "delay_min": delay, "hold_min": hold,
                    "direction": direction, **result,
                    "gross_pct": 100 * result["gross"],
                    "funding_pct": 100 * result["funding"], "net_pct": net,
                })

    return pd.DataFrame(rows), skipped


def day_t(trades: pd.DataFrame) -> float:
    """t среднего по дням: анонсы выходят пачками, сделки дня зависимы."""
    daily = trades.groupby("day")["net_pct"].mean()

    if len(daily) < 2 or daily.std() == 0:
        return float("nan")

    return float(daily.mean() / (daily.std() / math.sqrt(len(daily))))


def without_top(net: pd.Series, k: int = TOP_EXCLUDED) -> pd.Series:
    return net.sort_values().iloc[:-k] if len(net) > k else net.iloc[:0]


CELL = ["event_type", "direction", "anchor", "delay_min", "hold_min", "period"]


def summarize(trades: pd.DataFrame) -> pd.DataFrame:
    rows = []

    for key, part in trades.groupby(CELL):
        net = part["net_pct"]
        rest = without_top(net)
        rows.append({
            **dict(zip(CELL, key)),
            "сделок": len(part),
            "дней": part["day"].nunique(),
            "среднее %": net.mean(),
            "медиана %": net.median(),
            "плюсовых %": 100 * (net > 0).mean(),
            "t по дням": day_t(part),
            "сумма %": net.sum(),
            "среднее без топ-3 %": rest.mean() if len(rest) else float("nan"),
            "сумма без топ-3 %": rest.sum(),
            "обрезано": int(part["truncated"].sum()),
        })

    return pd.DataFrame(rows)


def plateau(summary: pd.DataFrame) -> pd.DataFrame:
    """По типу × направлению × периоду: какая доля клеток сетки в плюсе."""
    group = summary.groupby(["event_type", "direction", "period"])
    return pd.DataFrame({
        "клеток": group.size(),
        "в плюсе %": 100 * group["среднее %"].apply(lambda s: (s > 0).mean()),
        "в плюсе без топ-3 %": 100 * group["среднее без топ-3 %"].apply(lambda s: (s > 0).mean()),
        "медиана t": group["t по дням"].median(),
        "сделок в клетке": group["сделок"].median(),
    }).reset_index()


def verdict(table: pd.DataFrame) -> pd.DataFrame:
    """Решение по каждой гипотезе «тип × направление» (раздел 25)."""
    rows = []

    for (event_type, direction), part in table.groupby(["event_type", "direction"]):
        checks = []

        for label in PERIODS:
            row = part[part["period"] == label]

            if row.empty:
                checks.append(False)
                continue

            row = row.iloc[0]
            checks.append(bool(
                row["в плюсе %"] >= 100 * MIN_SHARE_POSITIVE
                and row["в плюсе без топ-3 %"] >= 100 * MIN_SHARE_ROBUST
                and row["медиана t"] > MIN_MEDIAN_T
                and row["сделок в клетке"] >= MIN_MEDIAN_TRADES
            ))

        rows.append({"event_type": event_type, "direction": direction,
                     **{label: ok for label, ok in zip(PERIODS, checks)},
                     "решение": "ПРОХОДИТ" if all(checks) else "REJECTED"})

    return pd.DataFrame(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--events", default="/data/events/events.csv")
    parser.add_argument("--root", default="/data/funding",
                        help="зеркало data.binance.vision (минутки и фандинг)")
    parser.add_argument("--out", required=True, help="префикс файлов результата")
    parser.add_argument("--start", default=None, help="публикация не раньше, YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="публикация раньше, YYYY-MM-DD")
    parser.add_argument("--limit", type=int, default=None,
                        help="не больше N событий, свежие первыми")
    parser.add_argument("--fee-roundtrip", type=float, default=FEE_ROUNDTRIP_PERCENT,
                        help="комиссия за круг, %%")
    parser.add_argument("--slippage-bps", type=float, default=SLIPPAGE_BPS,
                        help="проскальзывание на каждую сторону, б.п.")
    parser.add_argument("--grid", default=None, help="JSON-файл или строка поверх сетки")
    parser.add_argument("--allow-edited", action="store_true",
                        help="считать якорь effective и у правленых статей")
    parser.add_argument("--smoke", action="store_true",
                        help=f"{SMOKE_EVENTS} событий и короткая сетка")
    args = parser.parse_args()

    grid = load_grid(args.grid, args.smoke)
    limit, end = args.limit, args.end

    if args.smoke:
        limit = limit or SMOKE_EVENTS
        end = end or (datetime.now(timezone.utc) - timedelta(days=SMOKE_LAG_DAYS)).date().isoformat()

    events = select_events(read_events(Path(args.events)), args.start, end, limit, grid)
    store = Store(Path(args.root))
    print(f"событий: {len(events)}, сетка: {json.dumps(grid, ensure_ascii=False)}", flush=True)

    instruments = asyncio.run(resolve_instruments(store, events, grid, args.allow_edited))
    keys = []

    for event in events:
        inst = instruments.get(event["symbol"])

        if inst:
            days = needed_days(event, grid, args.allow_edited)
            keys += [MINUTE_KEY.format(inst=inst, day=d) for d in days]
            keys += [FUNDING_KEY.format(inst=inst, month=m) for m in sorted({d[:7] for d in days})]

    asyncio.run(store.fetch(keys))
    trades, skipped = simulate(store, events, instruments, grid,
                               args.fee_roundtrip, args.slippage_bps, args.allow_edited)
    print(f"сделок: {len(trades)}, пропуски: {skipped}", flush=True)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    trades.to_csv(f"{out}_trades.csv.gz", index=False)

    if trades.empty:
        print("сделок нет — сводки не будет")
        return

    summary = summarize(trades)
    summary.to_csv(f"{out}.csv", index=False)
    table = plateau(summary)
    table.to_csv(f"{out}_plateau.csv", index=False)
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)
    pd.set_option("display.float_format", lambda v: f"{v:+.2f}")
    print(f"\nИздержки: {args.fee_roundtrip}% за круг + {args.slippage_bps} б.п. "
          f"на сторону. Плато по типу × направлению:")
    print(table.to_string(index=False))
    decision = verdict(table)
    decision.to_csv(f"{out}_verdict.csv", index=False)
    print(f"\nКритерий раздела 25: в каждом периоде ≥ {MIN_SHARE_POSITIVE:.0%} клеток "
          f"в плюсе и столько же без топ-3, медиана t > {MIN_MEDIAN_T}, медиана "
          f"сделок в клетке ≥ {MIN_MEDIAN_TRADES}:")
    print(decision.to_string(index=False))


if __name__ == "__main__":
    main()
