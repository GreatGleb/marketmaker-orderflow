"""Трендовые пробойные системы на 1h/4h: Дончиан и расширение волатильности.

Запускается руками, в `supervisord.conf` не добавляется. ТЗ трейдера с
правилом решения и закрытыми развилками записано до счёта в разделе 20
плана (`.ai/docs/test-bots/15-orderflow-plan.md`); параметры здесь —
константы модуля, в аргументах их нет намеренно.

Сетка (`CONFIGS`) — 24 конфигурации: таймфрейм × модель входа × N × k.

* **Вход A, Дончиан** — закрытие выше максимума (ниже минимума)
  предыдущих N свечей;
* **вход B, волатильность** — закрытие выше EMA(N) + 2·ATR(N) (ниже
  EMA(N) − 2·ATR(N));
* **выход** — Chandelier: стоп на k·ATR(N) от экстремума закрытий с
  момента входа, только подтягивается. Тейка нет, противоположный сигнал
  позицию не разворачивает.

Исполнение (`simulate`): сигнал по закрытию свечи, вход по открытию
следующей. Стоп проверяется по high/low каждой свечи, начиная со свечи
входа; свеча, открывшаяся за стопом, закрывает позицию по открытию.
Издержки `COST_PERCENT` за круг пополам на вход и выход. Фандинг —
реальные начисления: лонг платит ставку, шорт получает, по цене закрытия
свечи, в которую попало начисление.

Портфель: риск `RISK_PER_TRADE` капитала до начального стопа, не больше
`MAX_POSITION_LEVERAGE` капитала на позицию, `MAX_GROSS_LEVERAGE` на
портфель и `MAX_POSITIONS` позиций. Вселенная — топ-`TOP_N` USDT-
контрактов по обороту **предыдущих** UTC-суток, делистнутые включены;
сигналы одной свечи — ликвидные первыми.

Данные — `data.binance.vision`, тот же каталог, что у `funding_carry.py`
(фандинг и дневные свечи всех пар уже там). `--fetch` по дневным свечам
находит пары, хоть раз бывшие в топ-`TOP_N`, и докачивает им часовые.
4h собирается из 1h.

    docker run --rm \\
      -v $PWD/data/binance/funding:/data/funding \\
      -v $PWD/data/binance/analysis:/data/analysis \\
      -v $PWD/general:/opt/services/app/src \\
      -w /opt/services/app/src marketmaker-orderflow-general \\
      python -m app.scripts.trend_breakout --fetch \\
        --root /data/funding --out /data/analysis/trend_breakout
"""
import argparse
import asyncio
import itertools
import multiprocessing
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

TIMEFRAMES = ("1h", "4h")
MODELS = ("donchian", "volatility")
LOOKBACKS = (20, 40, 60)
STOP_ATR = (2.5, 3.5)
BAND_ATR = 2.0
CONFIGS = list(itertools.product(TIMEFRAMES, MODELS, LOOKBACKS, STOP_ATR))

COST_PERCENT = 0.20
RISK_PER_TRADE = 0.01
MAX_POSITION_LEVERAGE = 1.0
MAX_GROSS_LEVERAGE = 3.0
MAX_POSITIONS = 10
TOP_N = 50

PERIODS = {
    "2022–2024": ("2022-01-01", "2025-01-01"),
    "2025–2026": ("2025-01-01", "2026-11-01"),
}
# Разогрев: 60 свечей 4h — 10 суток, берётся с запасом.
WARMUP_DAYS = 20

MIN_PASSING_CONFIGS = 16
MIN_MEDIAN_SHARPE = 0.5

FETCH_FROM_MONTH = "2021-12"
LAST_MONTH = "2026-10"
KLINE_COLUMNS = [
    "open_time", "open", "high", "low", "close", "volume",
    "close_time", "quote_volume",
]
FUTURES_KLINES_1H = "data/futures/um/monthly/klines/{symbol}/1h/"
STABLE_BASES = ("USDC", "FDUSD", "TUSD", "BUSD", "USDP", "DAI", "USDE")
EXCLUDED = {"BTCDOMUSDT"}


def tradable(symbol: str) -> bool:
    """USDT-контракт на актив, а не на индекс или стейблкоин."""
    return (
        symbol.endswith("USDT") and symbol not in EXCLUDED
        and symbol[:-4] not in STABLE_BASES
    )


def daily_volumes(root: Path) -> pd.DataFrame:
    """Оборот по дням для всех пар: day, symbol, quote_volume."""
    rows = []

    for path in sorted((root / "data/futures/um/monthly/klines").glob("*/1d/*.zip")):
        symbol = path.parent.parent.name

        if not tradable(symbol):
            continue

        frame = read_csv_zip(path, KLINE_COLUMNS)
        rows.append(pd.DataFrame({
            "day": pd.to_datetime(frame["open_time"].astype(np.int64), unit="ms"),
            "symbol": symbol,
            "quote_volume": frame["quote_volume"].astype(float),
        }))

    return pd.concat(rows, ignore_index=True)


def eligible_days(volumes: pd.DataFrame) -> pd.DataFrame:
    """Допуск пары на день: топ-`TOP_N` по обороту предыдущих суток.

    Колонки: day (день допуска), symbol, rank.
    """
    frame = volumes.copy()
    frame["day"] = frame["day"].dt.normalize() + pd.Timedelta(days=1)
    frame = frame.sort_values(["day", "quote_volume"], ascending=[True, False])
    frame["rank"] = frame.groupby("day").cumcount() + 1
    return frame[frame["rank"] <= TOP_N][["day", "symbol", "rank"]]


async def fetch(root: Path) -> None:
    eligible = eligible_days(daily_volumes(root))
    symbols = sorted(set(eligible["symbol"]))
    wanted = set(month_range(FETCH_FROM_MONTH, LAST_MONTH))
    print(f"пар, бывавших в топ-{TOP_N}: {len(symbols)}", flush=True)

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
            keys.extend(k for k in listing if month_of_key(k) in wanted)

        await asyncio.gather(*(catalog(s) for s in symbols))
        missing = [k for k in keys if not (root / k).exists()]
        print(f"часовых файлов {len(keys)}, докачать {len(missing)}", flush=True)

        async def one(key: str):
            async with gate:
                await download(client, root, key, 0)

        for start in range(0, len(missing), 2000):
            await asyncio.gather(*(one(k) for k in missing[start:start + 2000]))
            print(f"  {min(start + 2000, len(missing))}/{len(missing)}", flush=True)


def load_hourly(root: Path, symbols: list[str]) -> dict[str, pd.DataFrame]:
    """Широкие таблицы open/high/low/close по часам, колонки — пары."""
    parts = {name: [] for name in ("open", "high", "low", "close")}

    for symbol in symbols:
        files = sorted((root / FUTURES_KLINES_1H.format(symbol=symbol)).glob("*.zip"))

        if not files:
            continue

        frame = pd.concat(
            [read_csv_zip(path, KLINE_COLUMNS) for path in files],
            ignore_index=True,
        )
        index = pd.to_datetime(frame["open_time"].astype(np.int64), unit="ms")

        for name in parts:
            series = pd.Series(frame[name].astype(float).to_numpy(),
                               index=index, name=symbol)
            parts[name].append(series[~series.index.duplicated()])

    return {
        name: pd.concat(series, axis=1).sort_index()
        for name, series in parts.items()
    }


def resample(bars: dict[str, pd.DataFrame], timeframe: str) -> dict[str, pd.DataFrame]:
    if timeframe == "1h":
        return bars

    return {
        "open": bars["open"].resample(timeframe).first(),
        "high": bars["high"].resample(timeframe).max(),
        "low": bars["low"].resample(timeframe).min(),
        "close": bars["close"].resample(timeframe).last(),
    }


def wilder_atr(bars: dict[str, pd.DataFrame], period: int) -> pd.DataFrame:
    high, low = bars["high"].to_numpy(), bars["low"].to_numpy()
    previous = bars["close"].shift(1).to_numpy()
    # fmax пропускает NaN: у первой свечи пары нет прошлого закрытия.
    values = np.fmax(high - low, np.fmax(np.abs(high - previous),
                                         np.abs(low - previous)))
    true_range = pd.DataFrame(values, index=bars["close"].index,
                              columns=bars["close"].columns)
    return true_range.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def signals(bars: dict[str, pd.DataFrame], model: str, period: int,
            atr: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """Лонг- и шорт-сигналы по закрытию свечи (bool, свечи × пары)."""
    close = bars["close"]

    if model == "donchian":
        upper = bars["high"].rolling(period, min_periods=period).max().shift(1)
        lower = bars["low"].rolling(period, min_periods=period).min().shift(1)
    else:
        ema = close.ewm(span=period, adjust=False, min_periods=period).mean()
        upper = ema + BAND_ATR * atr
        lower = ema - BAND_ATR * atr

    long_ = (close > upper).to_numpy()
    short = (close < lower).to_numpy()
    return long_, short


def funding_matrix(funding: pd.DataFrame, index: pd.DatetimeIndex,
                   columns: list[str]) -> np.ndarray:
    """Сумма ставок, начисленных внутри каждой свечи (свечи × пары)."""
    frame = funding[funding["symbol"].isin(columns)]
    position = np.searchsorted(index.to_numpy(), frame["time"].to_numpy(),
                               side="right") - 1
    inside = position >= 0
    frame = frame[inside].assign(bar=index[position[inside]])
    table = frame.pivot_table(index="bar", columns="symbol", values="rate",
                              aggfunc="sum")
    return table.reindex(index=index, columns=columns).fillna(0).to_numpy()


def simulate(open_, high, low, close, atr, long_sig, short_sig, allowed, rank,
             funding, stop_atr, start):
    """Портфельный прогон с бара `start`. Возвращает (капитал по барам, сделки).

    Все массивы — свечи × пары. `allowed` — допуск по топу на свечу,
    `rank` — место по обороту прошлых суток (меньше — ликвиднее).
    Капитал начинается с 1.0.
    """
    bars, _ = close.shape
    realized = 1.0
    positions: dict[int, dict] = {}
    pending: list[tuple[int, int, float, float]] = []
    equity = np.full(bars, np.nan)
    trades = []
    half_cost = COST_PERCENT / 2 / 100

    def close_position(column, price, bar):
        nonlocal realized
        p = positions.pop(column)
        gross = p["qty"] * (price - p["entry"])
        cost = abs(p["qty"]) * price * half_cost
        realized += gross - cost
        trades.append((column, p["side"], p["bar"], bar, p["entry"], price,
                       gross, p["cost"] + cost, p["funding"]))

    for bar in range(start, bars):
        # Входы по открытию, решённые на закрытии прошлой свечи.
        for column, side, size, stop in pending:
            price = open_[bar, column]

            if not np.isfinite(price) or price <= 0:
                continue

            qty = side * size / price
            cost = size * half_cost
            realized -= cost
            positions[column] = {
                "side": side, "qty": qty, "entry": price, "stop": stop,
                "extreme": price, "bar": bar, "cost": cost, "funding": 0.0,
            }

        pending = []

        for column in list(positions):
            p = positions[column]
            o, h, l, c = (open_[bar, column], high[bar, column],
                          low[bar, column], close[bar, column])

            if not np.isfinite(c):
                # Свечей больше нет — делистинг: выход по последней цене.
                last = close[:bar, column]
                last = last[np.isfinite(last)]
                close_position(column, last[-1] if last.size else p["entry"], bar)
                continue

            if p["side"] > 0:
                if o <= p["stop"]:
                    close_position(column, o, bar)
                    continue
                if l <= p["stop"]:
                    close_position(column, p["stop"], bar)
                    continue
            else:
                if o >= p["stop"]:
                    close_position(column, o, bar)
                    continue
                if h >= p["stop"]:
                    close_position(column, p["stop"], bar)
                    continue

            paid = p["qty"] * c * funding[bar, column]
            realized -= paid
            p["funding"] -= paid
            distance = stop_atr * atr[bar, column]

            if p["side"] > 0:
                p["extreme"] = max(p["extreme"], c)
                if np.isfinite(distance):
                    p["stop"] = max(p["stop"], p["extreme"] - distance)
            else:
                p["extreme"] = min(p["extreme"], c)
                if np.isfinite(distance):
                    p["stop"] = min(p["stop"], p["extreme"] + distance)

        marks = sum(
            p["qty"] * (close[bar, column] - p["entry"])
            for column, p in positions.items()
        )
        value = realized + marks
        equity[bar] = value

        if value <= 0:
            equity[bar:] = value
            break

        gross = sum(abs(p["qty"]) * close[bar, column]
                    for column, p in positions.items())
        fired = np.flatnonzero(
            allowed[bar] & (long_sig[bar] | short_sig[bar])
            & np.isfinite(atr[bar]) & (atr[bar] > 0)
        )

        for column in sorted(fired, key=lambda c: rank[bar, c]):
            if len(positions) + len(pending) >= MAX_POSITIONS:
                break

            if column in positions:
                continue

            side = 1 if long_sig[bar, column] else -1
            price = close[bar, column]
            distance = stop_atr * atr[bar, column]
            size = RISK_PER_TRADE * value / (distance / price)
            size = min(size, MAX_POSITION_LEVERAGE * value,
                       MAX_GROSS_LEVERAGE * value - gross)

            if size <= 0:
                break

            gross += size
            pending.append((column, side, size, price - side * distance))

    return equity, trades


def metrics(equity: pd.Series, trades: pd.DataFrame) -> dict:
    daily = equity.resample("1D").last().dropna()
    returns = daily.pct_change().dropna()
    years = max((daily.index[-1] - daily.index[0]).days / 365.25, 1e-9)
    total = daily.iloc[-1] / daily.iloc[0] - 1
    peak = daily.cummax()
    net = trades["gross"] - trades["cost"] + trades["funding"]
    wins, losses = net[net > 0].sum(), -net[net < 0].sum()

    return {
        "доходность %": 100 * total,
        "CAGR %": 100 * ((1 + total) ** (1 / years) - 1) if total > -1 else -100.0,
        "Sharpe": (returns.mean() / returns.std() * np.sqrt(365)
                   if returns.std() > 0 else np.nan),
        "MaxDD %": 100 * (daily / peak - 1).min(),
        "PF": wins / losses if losses > 0 else np.nan,
        "сделок": len(trades),
        "винрейт %": 100 * (net > 0).mean() if len(trades) else np.nan,
        "издержки %": 100 * trades["cost"].sum(),
        "фандинг %": 100 * trades["funding"].sum(),
    }


DATA: dict = {}


def run_config(task):
    timeframe, model, period, stop_atr, label = task
    data = DATA[timeframe]
    begin, end = PERIODS[label]
    index = data["index"]
    start = int(np.searchsorted(index, np.datetime64(pd.Timestamp(begin))))
    stop = int(np.searchsorted(index, np.datetime64(pd.Timestamp(end))))
    atr = data["atr"][period]
    long_sig, short_sig = data["signals"][(model, period)]
    rows = slice(0, stop)
    equity, trades = simulate(
        data["open"][rows], data["high"][rows], data["low"][rows],
        data["close"][rows], atr[rows], long_sig[rows], short_sig[rows],
        data["allowed"][rows], data["rank"][rows], data["funding"][rows],
        stop_atr, start,
    )
    equity = pd.Series(equity[start:], index=index[start:stop])
    trades = pd.DataFrame(trades, columns=[
        "column", "side", "entry_bar", "exit_bar", "entry", "exit",
        "gross", "cost", "funding",
    ])
    trades["symbol"] = [data["columns"][c] for c in trades["column"]]
    result = {"таймфрейм": timeframe, "модель": model, "N": period,
              "k": stop_atr, "период": label, **metrics(equity, trades)}
    return result, trades.drop(columns="column").assign(
        timeframe=timeframe, model=model, N=period, k=stop_atr, period=label,
    )


def prepare(root: Path) -> None:
    from app.scripts.funding_carry import load as load_funding_data

    volumes = daily_volumes(root)
    eligible = eligible_days(volumes)
    symbols = sorted(set(eligible["symbol"]))
    hourly = load_hourly(root, symbols)
    funding = load_funding_data(root)[0]
    print(f"пар с часовыми свечами: {hourly['close'].shape[1]}, часов "
          f"{hourly['close'].shape[0]}", flush=True)

    for timeframe in TIMEFRAMES:
        bars = resample(hourly, timeframe)
        index = bars["close"].index
        columns = list(bars["close"].columns)
        day = index.normalize()
        table = eligible.pivot_table(index="day", columns="symbol",
                                     values="rank", aggfunc="min")
        table = table.reindex(index=day, columns=columns)
        table.index = index
        allowed = table.notna().to_numpy()
        rank = table.fillna(np.inf).to_numpy()
        atr = {n: wilder_atr(bars, n) for n in LOOKBACKS}
        DATA[timeframe] = {
            "index": index.to_numpy(),
            "columns": columns,
            "open": bars["open"].to_numpy(),
            "high": bars["high"].to_numpy(),
            "low": bars["low"].to_numpy(),
            "close": bars["close"].to_numpy(),
            "atr": {n: a.to_numpy() for n, a in atr.items()},
            "signals": {
                (model, n): signals(bars, model, n, atr[n])
                for model in MODELS for n in LOOKBACKS
            },
            "allowed": allowed,
            "rank": rank,
            "funding": funding_matrix(funding, index, columns),
        }


def btc_hold(label: str) -> dict:
    data = DATA["1h"]
    begin, end = PERIODS[label]
    index = pd.DatetimeIndex(data["index"])
    column = data["columns"].index("BTCUSDT")
    series = pd.Series(data["close"][:, column], index=index)
    series = series[(index >= begin) & (index < end)].dropna()
    empty = pd.DataFrame(columns=["gross", "cost", "funding"], dtype=float)
    return {"таймфрейм": "—", "модель": "держать BTC", "N": "—", "k": "—",
            "период": label, **metrics(series / series.iloc[0], empty)}


def verdict(table: pd.DataFrame) -> list[str]:
    lines = []
    passed_all = True

    for label in PERIODS:
        part = table[table["период"] == label]
        passing = ((part["доходность %"] > 0) & (part["PF"] > 1)).sum()
        sharpe = part["Sharpe"].median()
        ok = passing >= MIN_PASSING_CONFIGS and sharpe > MIN_MEDIAN_SHARPE
        passed_all &= ok
        lines.append(
            f"  {label}: в плюсе с PF > 1 — {passing}/{len(part)} "
            f"(нужно ≥ {MIN_PASSING_CONFIGS}), медианный Sharpe {sharpe:+.2f} "
            f"(нужно > {MIN_MEDIAN_SHARPE}) — {'ПРОХОДИТ' if ok else 'нет'}"
        )

    lines.append("Критерий раздела 20.3: "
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

    if args.fetch:
        asyncio.run(fetch(root))

    # Данные готовятся до пула: воркеры получают их копией при fork.
    prepare(root)
    tasks = [(*config, label) for config in CONFIGS for label in PERIODS]
    results, all_trades = [], []

    context = multiprocessing.get_context("fork")

    with ProcessPoolExecutor(args.workers, mp_context=context) as pool:
        for done, (result, trades) in enumerate(pool.map(run_config, tasks), 1):
            results.append(result)
            all_trades.append(trades)
            print(f"  {done}/{len(tasks)} {result['таймфрейм']} {result['модель']} "
                  f"N={result['N']} k={result['k']} {result['период']}: "
                  f"{result['доходность %']:+.1f}%, Sharpe {result['Sharpe']:+.2f}",
                  flush=True)

    table = pd.DataFrame(results)
    benchmark = pd.DataFrame([btc_hold(label) for label in PERIODS])
    out = args.out
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    table.to_csv(f"{out}.csv", index=False)
    pd.concat(all_trades, ignore_index=True).to_csv(
        f"{out}_trades.csv.gz", index=False,
    )

    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)
    pd.set_option("display.float_format", lambda v: f"{v:+.2f}")

    for label in PERIODS:
        print(f"\n{label}, издержки {COST_PERCENT}% за круг, фандинг учтён, "
              f"риск {RISK_PER_TRADE:.0%} на сделку, топ-{TOP_N}:")
        part = table[table["период"] == label].drop(columns="период")
        print(part.to_string(index=False))
        print(benchmark[benchmark["период"] == label]
              .drop(columns="период").to_string(index=False))

    print("\nВердикт по разделу 20.3:")
    print("\n".join(verdict(table)))


if __name__ == "__main__":
    main()
