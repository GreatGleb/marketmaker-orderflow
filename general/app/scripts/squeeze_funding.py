"""Лонг монет в сквизе ради отрицательного фандинга.

Запускается руками, в `supervisord.conf` не добавляется. Гипотеза и
критерий записаны до счёта в разделе 23 плана
(`.ai/docs/test-bots/15-orderflow-plan.md`); параметры — константы
модуля, в аргументах их нет намеренно.

Сетка (`CONFIGS`) — 18 конфигураций: порог θ × удержание H × плечо.

* ставка начисления приводится к суточной: `rate × 24 / интервал`;
* **вход** — начисление с суточной ставкой ≤ −θ, лонг по открытию
  свечи, следующей за часом начисления;
* **выход** — первое начисление после входа со ставкой > −θ/2 (по
  открытию следующей свечи), через H часов или по последнему закрытию
  перед дырой в свечах;
* при плече 3 свеча с low ≤ `LIQUIDATION_LEVEL` от входа ликвидирует
  позицию: потеряна вся маржа;
* фандинг — реальные начисления строго после часа входа и строго до
  часа выхода, по открытию свечи начисления.

Счёт в два шага. `candidates` для каждого сигнального начисления пары
считает сделку «как если бы вошли» — в долях номинала, с дневной
переоценкой. `portfolio` идёт по сигналам во времени и берёт сделку,
если пара свободна и позиций меньше `MAX_POSITIONS`; размер — от
реализованного капитала, с потолком по обороту.

Данные — тот же каталог, что у `funding_carry.py` и `trend_breakout.py`.
`--fetch` докачивает часовые свечи парам с сигналом, у которых их нет.

    docker run --rm --memory 3g --entrypoint python \\
      -v $PWD/data/binance/funding:/data/funding \\
      -v $PWD/data/binance/analysis:/data/analysis \\
      -v $PWD/general:/opt/services/app/src \\
      -w /opt/services/app/src marketmaker-orderflow-general \\
      -m app.scripts.squeeze_funding --fetch \\
        --root /data/funding --out /data/analysis/squeeze_funding
"""
import argparse
import asyncio
import heapq
import itertools
import multiprocessing
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

from app.scripts.fetch_binance_history import download, list_prefix
from app.scripts.funding_carry import (
    CONCURRENCY,
    FUNDING_PREFIX,
    month_of_key,
    month_range,
    read_csv_zip,
)
from app.scripts.trend_breakout import (
    FUTURES_KLINES_1H,
    KLINE_COLUMNS,
    tradable,
)

THRESHOLDS = (0.003, 0.01, 0.03)        # суточная ставка, доли
HOLD_HOURS = (24, 72, 168)
LEVERAGES = (1, 3)
CONFIGS = list(itertools.product(THRESHOLDS, HOLD_HOURS, LEVERAGES))

EXIT_FRACTION = 0.5                     # выход, когда ставка > −θ/2
MAINTENANCE_MARGIN = 0.05
CAPITAL_USD = 100_000.0
MARGIN_SHARE = 0.10
MAX_POSITIONS = 10
VOLUME_SHARE = 0.01                     # потолок номинала от оборота 24 ч
COST_PERCENT = 0.30                     # на вход и на выход отдельно
COST_PERCENT_LOW = 0.15                 # описательно

PERIODS = {
    "2022–2024": ("2022-01-01", "2025-01-01"),
    "2025–2026": ("2025-01-01", "2026-11-01"),
}
FETCH_FROM_MONTH = "2021-12"
LAST_MONTH = "2026-10"

MIN_PASSING_CONFIGS = 12
MIN_MEDIAN_SHARPE = 0.5
MIN_MEDIAN_TRADES = 50
TOP_EXCLUDED = 3

HOUR = np.timedelta64(1, "h")


def liquidation_level(leverage: int) -> float:
    """Доля цены входа, на которой ликвидируют лонг; 0 — никогда."""
    if leverage <= 1:
        return 0.0

    return 1 - 1 / leverage + MAINTENANCE_MARGIN


def load_funding(root: Path) -> pd.DataFrame:
    """Все начисления: symbol, hour (час начисления), rate, daily."""
    rows = []

    for path in sorted((root / FUNDING_PREFIX).glob("*/*.zip")):
        if not tradable(path.parent.name):
            continue

        frame = read_csv_zip(path, ["calc_time", "interval", "rate"])
        time = pd.to_datetime(frame["calc_time"].astype(np.int64), unit="ms")
        rate = frame["rate"].astype(float).to_numpy()
        rows.append(pd.DataFrame({
            "symbol": path.parent.name,
            "hour": time.dt.floor("h"),
            "rate": rate,
            "daily": rate * 24 / frame["interval"].astype(float).to_numpy(),
        }))

    funding = pd.concat(rows, ignore_index=True)
    return funding.drop_duplicates(["symbol", "hour"]).sort_values(
        ["symbol", "hour"], ignore_index=True,
    )


def signal_symbols(funding: pd.DataFrame) -> list[str]:
    return sorted(set(funding.loc[funding["daily"] <= -min(THRESHOLDS), "symbol"]))


async def fetch(root: Path, symbols: list[str]) -> None:
    wanted = set(month_range(FETCH_FROM_MONTH, LAST_MONTH))

    async with httpx.AsyncClient(
        limits=httpx.Limits(max_connections=CONCURRENCY),
    ) as client:
        gate = asyncio.Semaphore(CONCURRENCY)
        keys: list[str] = []

        async def catalog(symbol: str):
            async with gate:
                listing = await list_prefix(
                    client, FUTURES_KLINES_1H.format(symbol=symbol),
                )
            keys.extend(k for k in listing
                        if k.endswith(".zip") and month_of_key(k) in wanted)

        await asyncio.gather(*(catalog(s) for s in symbols))
        missing = [k for k in keys if not (root / k).exists()]
        print(f"часовых файлов {len(keys)}, докачать {len(missing)}", flush=True)

        async def one(key: str):
            async with gate:
                await download(client, root, key, 0)

        for start in range(0, len(missing), 2000):
            await asyncio.gather(*(one(k) for k in missing[start:start + 2000]))
            print(f"  {min(start + 2000, len(missing))}/{len(missing)}", flush=True)


def load_symbol(root: Path, symbol: str) -> dict | None:
    """Часовые свечи пары: hour (datetime64[h]), open, low, close, volume."""
    files = sorted((root / FUTURES_KLINES_1H.format(symbol=symbol)).glob("*.zip"))

    if not files:
        return None

    frame = pd.concat([read_csv_zip(p, KLINE_COLUMNS) for p in files],
                      ignore_index=True)
    hour = pd.to_datetime(frame["open_time"].astype(np.int64), unit="ms")
    frame = frame.assign(hour=hour).drop_duplicates("hour").sort_values("hour")
    return {
        "hour": frame["hour"].to_numpy().astype("datetime64[h]"),
        **{name: frame[name].astype(float).to_numpy()
           for name in ("open", "low", "close", "quote_volume")},
    }


def candidates(bars: dict, settlements: pd.DataFrame, threshold: float,
               hold: int, leverage: int) -> list[dict]:
    """Сделка на каждый сигнал пары, в долях номинала, без издержек.

    `settlements` — начисления одной пары (hour, rate, daily) по времени.
    Возвращает словари: entry (час входа), exit (час выхода), daily
    (ставка сигнала), cap (потолок номинала, $), path — список
    (день, переоценка на конец дня), value — итог на выходе, funding —
    его часть от фандинга, liquidated.
    """
    hours = bars["hour"]
    position = {h: i for i, h in enumerate(hours.astype(np.int64))}
    s_hour = settlements["hour"].to_numpy().astype("datetime64[h]")
    s_rate = settlements["rate"].to_numpy()
    s_daily = settlements["daily"].to_numpy()
    level = liquidation_level(leverage)
    volume = np.concatenate([[0.0], np.cumsum(bars["quote_volume"])])
    out = []

    for k in np.flatnonzero(s_daily <= -threshold):
        entry_hour = s_hour[k] + HOUR
        e = position.get(int(entry_hour.astype(np.int64)))

        if e is None:
            continue

        # Выход: H часов, ставка выше −θ/2 или дыра в свечах.
        exit_hour = entry_hour + hold * HOUR
        after = np.flatnonzero((s_hour > entry_hour) & (s_hour < exit_hour)
                               & (s_daily > -threshold * EXIT_FRACTION))

        if len(after):
            exit_hour = min(exit_hour, s_hour[after[0]] + HOUR)

        last = e + int((exit_hour - entry_hour) / HOUR)
        last = min(last, len(hours))
        span = hours[e:last]
        contiguous = np.flatnonzero(span != entry_hour + np.arange(len(span)) * HOUR)
        x = e + (contiguous[0] if len(contiguous) else len(span))

        if x == e:
            continue

        entry_price = bars["open"][e]
        complete = x < len(hours) and hours[x] == exit_hour

        # Фандинг строго внутри (entry_hour, exit_hour).
        end_hour = hours[x] if complete else hours[x - 1] + HOUR
        inside = np.flatnonzero((s_hour > entry_hour) & (s_hour < end_hour))
        funding_value = np.zeros(x - e)

        for j in inside:
            bar = position.get(int(s_hour[j].astype(np.int64)))

            if bar is not None and e <= bar < x:
                funding_value[bar - e] += -s_rate[j] * bars["open"][bar] / entry_price

        cumulative = np.cumsum(funding_value)
        marks = bars["close"][e:x] / entry_price - 1 + cumulative
        liquidated = False

        if level > 0:
            hit = np.flatnonzero(bars["low"][e:x] <= entry_price * level)

            if len(hit):
                x_liq = e + hit[0]
                marks = marks[:hit[0] + 1].copy()
                marks[-1] = -1 / leverage
                cumulative = cumulative[:hit[0] + 1]
                x = x_liq + 1
                liquidated = True
                exit_hour = hours[x_liq] + HOUR

        if liquidated:
            value = -1 / leverage
            funding_total = float(cumulative[-1])
        elif complete:
            value = bars["open"][x] / entry_price - 1 + cumulative[-1]
            funding_total = float(cumulative[-1])
        else:
            value = marks[-1]
            funding_total = float(cumulative[-1])
            exit_hour = hours[x - 1] + HOUR

        days = hours[e:e + len(marks)].astype("datetime64[D]")
        path_days, last_index = np.unique(days[::-1], return_index=True)
        path_marks = marks[::-1][last_index]
        path = list(zip(path_days, path_marks))
        exit_day = (exit_hour - HOUR).astype("datetime64[D]")
        path = [(d, m) for d, m in path if d < exit_day] + [(exit_day, value)]
        start = max(e - 24, 0)
        out.append({
            "entry": entry_hour,
            "exit": exit_hour,
            "daily": float(s_daily[k]),
            "cap": VOLUME_SHARE * (volume[e] - volume[start]) if e >= 24 else 0.0,
            "path": path,
            "value": float(value),
            "funding": funding_total,
            "liquidated": liquidated,
        })

    return out


def portfolio(events: list[tuple], leverage: int, cost_percent: float,
              begin: np.datetime64, end: np.datetime64):
    """Портфельный прогон по сигналам.

    `events` — (entry, daily, symbol, сделка) по всем парам. Возвращает
    (капитал по дням, сделки).
    """
    cost = cost_percent / 100
    realized = CAPITAL_USD
    open_symbols: dict[str, np.datetime64] = {}
    closing: list = []
    pnl_by_day: dict = defaultdict(float)
    trades = []

    for entry, daily, symbol, trade in sorted(
        (e for e in events if begin <= e[0] < end), key=lambda e: (e[0], e[1]),
    ):
        while closing and closing[0][0] <= entry:
            _, _, pnl, name = heapq.heappop(closing)
            realized += pnl
            open_symbols.pop(name, None)

        if symbol in open_symbols or len(open_symbols) >= MAX_POSITIONS:
            continue

        if realized <= 0:
            break

        notional = min(leverage * MARGIN_SHARE * realized, trade["cap"])

        if notional <= 0:
            continue

        entry_cost = notional * cost
        exit_cost = 0.0 if trade["liquidated"] else notional * (1 + trade["value"]) * cost
        previous = 0.0

        for day, mark in trade["path"]:
            pnl_by_day[day] += notional * (mark - previous)
            previous = mark

        entry_day = trade["entry"].astype("datetime64[D]")
        exit_day = trade["path"][-1][0]
        pnl_by_day[entry_day] -= entry_cost
        pnl_by_day[exit_day] -= exit_cost
        pnl = notional * trade["value"] - entry_cost - exit_cost
        heapq.heappush(closing, (trade["exit"], len(trades), pnl, symbol))
        open_symbols[symbol] = trade["exit"]
        trades.append({
            "symbol": symbol, "entry": trade["entry"], "exit": trade["exit"],
            "daily_rate": daily, "notional": notional,
            "pnl": pnl, "price": notional * (trade["value"] - trade["funding"]),
            "funding": notional * trade["funding"],
            "cost": entry_cost + exit_cost, "liquidated": trade["liquidated"],
        })

    days = pd.date_range(pd.Timestamp(begin), pd.Timestamp(end) - pd.Timedelta(days=1))

    if pnl_by_day:
        days = days.union(pd.DatetimeIndex(list(pnl_by_day)))

    daily_pnl = pd.Series(pnl_by_day, dtype=float)
    daily_pnl.index = pd.DatetimeIndex(daily_pnl.index)
    equity = CAPITAL_USD + daily_pnl.reindex(days, fill_value=0.0).cumsum()
    return equity, pd.DataFrame(trades)


def metrics(equity: pd.Series, trades: pd.DataFrame) -> dict:
    returns = equity.pct_change().dropna()
    total = equity.iloc[-1] / CAPITAL_USD - 1
    peak = np.maximum(equity.cummax(), CAPITAL_USD)

    if len(trades):
        by_symbol = trades.groupby("symbol")["pnl"].sum().sort_values()
        without_top = by_symbol.iloc[:-TOP_EXCLUDED].sum() if len(by_symbol) > TOP_EXCLUDED else 0.0
        top = ", ".join(by_symbol.index[-TOP_EXCLUDED:][::-1])
    else:
        without_top, top = 0.0, ""

    return {
        "доходность %": 100 * total,
        "Sharpe": (returns.mean() / returns.std() * np.sqrt(365)
                   if returns.std() > 0 else np.nan),
        "MaxDD %": 100 * (equity / peak - 1).min(),
        "сделок": len(trades),
        "пар": trades["symbol"].nunique() if len(trades) else 0,
        "ликвидаций": int(trades["liquidated"].sum()) if len(trades) else 0,
        "цена %": 100 * trades["price"].sum() / CAPITAL_USD if len(trades) else 0.0,
        "фандинг %": 100 * trades["funding"].sum() / CAPITAL_USD if len(trades) else 0.0,
        "издержки %": 100 * trades["cost"].sum() / CAPITAL_USD if len(trades) else 0.0,
        "без топ-3 %": 100 * without_top / CAPITAL_USD,
        "топ-3": top,
    }


DATA: dict = {}


def run_config(config):
    threshold, hold, leverage = config
    events = []

    for symbol, bars in DATA["bars"].items():
        settlements = DATA["funding"].get(symbol)

        if settlements is None:
            continue

        for trade in candidates(bars, settlements, threshold, hold, leverage):
            events.append((trade["entry"], trade["daily"], symbol, trade))

    rows, all_trades = [], []

    for label, (begin, end) in PERIODS.items():
        bounds = np.datetime64(begin, "h"), np.datetime64(end, "h")

        for cost in (COST_PERCENT, COST_PERCENT_LOW):
            equity, trades = portfolio(events, leverage, cost, *bounds)
            rows.append({"θ %": 100 * threshold, "H": hold, "плечо": leverage,
                         "издержки": cost, "период": label,
                         **metrics(equity, trades)})

            if cost == COST_PERCENT and len(trades):
                all_trades.append(trades.assign(
                    threshold=threshold, hold=hold, leverage=leverage, period=label,
                ))

    return rows, all_trades


def prepare(root: Path, symbols: list[str], funding: pd.DataFrame) -> None:
    bars = {}

    for symbol in symbols:
        loaded = load_symbol(root, symbol)

        if loaded is not None:
            bars[symbol] = loaded

    DATA["bars"] = bars
    DATA["funding"] = {
        symbol: frame[["hour", "rate", "daily"]].reset_index(drop=True)
        for symbol, frame in funding[funding["symbol"].isin(bars)].groupby("symbol")
    }
    print(f"пар с сигналом: {len(symbols)}, с часовыми свечами: {len(bars)}",
          flush=True)


def verdict(table: pd.DataFrame) -> list[str]:
    lines = []
    passed_all = True
    main_cost = table[table["издержки"] == COST_PERCENT]

    for label in PERIODS:
        part = main_cost[main_cost["период"] == label]
        passing = (part["доходность %"] > 0).sum()
        robust = (part["без топ-3 %"] > 0).sum()
        sharpe = part["Sharpe"].median()
        trades = part["сделок"].median()
        ok = (passing >= MIN_PASSING_CONFIGS and robust >= MIN_PASSING_CONFIGS
              and sharpe > MIN_MEDIAN_SHARPE and trades >= MIN_MEDIAN_TRADES)
        passed_all &= ok
        lines.append(
            f"  {label}: в плюсе {passing}/{len(part)}, без топ-3 пар в плюсе "
            f"{robust}/{len(part)} (нужно ≥ {MIN_PASSING_CONFIGS}), медианный "
            f"Sharpe {sharpe:+.2f} (нужно > {MIN_MEDIAN_SHARPE}), медиана "
            f"сделок {trades:.0f} (нужно ≥ {MIN_MEDIAN_TRADES}) — "
            f"{'ПРОХОДИТ' if ok else 'нет'}"
        )

    lines.append("Критерий раздела 23.4: "
                 + ("выполнен" if passed_all else "НЕ выполнен — REJECTED"))
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True, help="каталог выгрузки")
    parser.add_argument("--out", required=True, help="префикс файлов результата")
    parser.add_argument("--fetch", action="store_true",
                        help="докачать часовые свечи перед счётом")
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()
    root = Path(args.root)

    funding = load_funding(root)
    symbols = signal_symbols(funding)

    if args.fetch:
        asyncio.run(fetch(root, symbols))

    # Данные готовятся до пула: воркеры получают их копией при fork.
    prepare(root, symbols, funding)
    del funding
    rows, all_trades = [], []
    context = multiprocessing.get_context("fork")

    with ProcessPoolExecutor(args.workers, mp_context=context) as pool:
        for done, (result, trades) in enumerate(pool.map(run_config, CONFIGS), 1):
            rows.extend(result)
            all_trades.extend(trades)
            head = result[0]
            print(f"  {done}/{len(CONFIGS)} θ={head['θ %']:.1f}% H={head['H']} "
                  f"плечо {head['плечо']}: " + "; ".join(
                      f"{r['период']} {r['доходность %']:+.1f}%"
                      for r in result if r["издержки"] == COST_PERCENT),
                  flush=True)

    table = pd.DataFrame(rows)
    out = args.out
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    table.to_csv(f"{out}.csv", index=False)

    if all_trades:
        pd.concat(all_trades, ignore_index=True).to_csv(
            f"{out}_trades.csv.gz", index=False,
        )

    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)
    pd.set_option("display.float_format", lambda v: f"{v:+.2f}")

    for cost in (COST_PERCENT, COST_PERCENT_LOW):
        for label in PERIODS:
            print(f"\n{label}, издержки {cost}% на вход и на выход:")
            part = table[(table["период"] == label) & (table["издержки"] == cost)]
            print(part.drop(columns=["период", "издержки"]).to_string(index=False))

    print("\nВердикт по разделу 23.4:")
    print("\n".join(verdict(table)))


if __name__ == "__main__":
    main()
