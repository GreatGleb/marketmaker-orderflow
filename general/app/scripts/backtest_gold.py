"""Золото: медленный тренд 1D и пробой азиатского диапазона в Лондоне.

Запускается руками, к ботам и базе отношения не имеет. Критерии, сетка и
закрытые развилки записаны до счёта в
`.ai/docs/test-bots/20-gold-backtest.md`; параметры здесь — константы
модуля, в аргументах их нет намеренно.

    docker run --rm --memory 3g \\
      -v $PWD/data/gold:/data/gold -v $PWD/general:/opt/services/app/src \\
      -w /opt/services/app/src marketmaker-orderflow-general \\
      python -m app.scripts.backtest_gold --root /data/gold --fetch

`--fetch` докачивает сырые файлы; без него счёт идёт по уже скачанным.
"""
import argparse
import io
import itertools
import json
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

WARMUP_FROM = "2017-01-01"
PERIODS = {
    "train": ("2018-01-01", "2023-01-01"),
    "OOS": ("2023-01-01", "2026-12-24"),
    "весь ряд": ("2018-01-01", "2026-12-24"),
}
SIDES = ("long", "long+short")

ENTRIES = [("donchian", n) for n in (20, 40, 60)] + [
    ("ema", n) for n in (20, 50, 100)
]
STOPS = (None, 3.0)
ATR_PERIOD = 20

ASIA_END, LONDON_END, EXIT_HOUR = 7, 16, 20
MIN_ASIA_BARS = 6
SESSION_CONFIGS = list(itertools.product(("touch", "close"), (True, False)))

ECN_COST, BINANCE_COST = 0.005 / 100, 0.10 / 100
SWAP_MARKUP = 2.5 / 100
FUNDING_HOURS = 4
FUNDING_FROM = "2026-01-01"

ANNUAL = 252
HAC_LAGS = 10

DUKASCOPY = "https://freeserv.dukascopy.com/2.0/index.php"
VISION = "https://data.binance.vision/data/futures/um"
FAPI = "https://fapi.binance.com/fapi/v1"
HEADERS = {"User-Agent": "Mozilla/5.0"}


# --- выгрузка ---------------------------------------------------------------

def get(client: httpx.Client, url: str, **kwargs) -> httpx.Response:
    """GET с паузой между попытками; 404 отдаётся вызывающему."""
    for attempt in range(4):
        try:
            response = client.get(url, timeout=20, **kwargs)

            if response.status_code == 404:
                return response

            response.raise_for_status()
            return response
        except httpx.HTTPError:
            if attempt == 3:
                raise
            time.sleep(2 * (attempt + 1))


def fetch_dukascopy(root: Path, side: str) -> None:
    """Часовые свечи одной стороны; страницы последовательно, с паузой."""
    path = root / f"xauusd_1h_{'bid' if side == 'B' else 'ask'}.csv.gz"

    if path.exists():
        return

    cursor = int(pd.Timestamp(WARMUP_FROM).timestamp() * 1000)
    end = int(pd.Timestamp(PERIODS["OOS"][1]).timestamp() * 1000)
    rows = []
    headers = {"Referer": "https://freeserv.dukascopy.com/2.0/?path=chart/index"}

    with httpx.Client(headers={**HEADERS, **headers}) as client:
        while cursor < end:
            text = get(client, DUKASCOPY, params={
                "path": "chart/json3", "instrument": "XAU/USD",
                "offer_side": side, "interval": "1HOUR", "splits": "true",
                "stocks": "true", "limit": 5000, "time_direction": "N",
                "timestamp": cursor, "jsonp": "cb",
            }).text
            page = json.loads(text[text.index("(") + 1:text.rindex(")")])
            page = [row for row in page if row[0] >= cursor]

            if not page:
                break

            rows += page
            cursor = page[-1][0] + 1
            time.sleep(0.5)

    frame = pd.DataFrame(rows, columns=["time", "open", "high", "low",
                                        "close", "volume"])
    frame.drop_duplicates("time").to_csv(path, index=False)


def fetch_yahoo(root: Path) -> None:
    path = root / "gc_f_1d.json"

    if not path.exists():
        with httpx.Client(headers=HEADERS) as client:
            path.write_text(get(
                client, "https://query1.finance.yahoo.com/v8/finance/chart/GC=F",
                params={"period1": 1483228800, "period2": 1798156800,
                        "interval": "1d"},
            ).text)


def fetch_dff(root: Path) -> None:
    path = root / "dff.csv"

    if not path.exists():
        # С браузерным User-Agent FRED не отвечает до таймаута.
        with httpx.Client() as client:
            path.write_text(get(
                client, "https://fred.stlouisfed.org/graph/fredgraph.csv",
                params={"id": "DFF", "cosd": WARMUP_FROM},
            ).text)


def fetch_binance(root: Path) -> None:
    folder = root / "binance_1m"
    folder.mkdir(exist_ok=True)
    months = pd.period_range("2025-12", "2026-11", freq="M")
    days = pd.date_range("2026-12-01", "2026-12-23")
    names = [("monthly", f"XAUUSDT-1m-{m}.zip") for m in months]
    names += [("daily", f"XAUUSDT-1m-{d:%Y-%m-%d}.zip") for d in days]

    with httpx.Client(headers=HEADERS) as client:
        def one(item):
            kind, name = item

            if (folder / name).exists():
                return

            response = get(client, f"{VISION}/{kind}/klines/XAUUSDT/1m/{name}")

            if response.status_code == 404:
                print(f"  нет в архиве: {name}")
            else:
                (folder / name).write_bytes(response.content)

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(one, names))

        path = root / "xauusdt_funding.json"

        if not path.exists():
            rows, cursor = [], 1764547200000

            while True:
                page = get(client, f"{FAPI}/fundingRate", params={
                    "symbol": "XAUUSDT", "startTime": cursor, "limit": 1000,
                }).json()
                rows += page

                if len(page) < 1000:
                    break

                cursor = page[-1]["fundingTime"] + 1

            path.write_text(json.dumps(rows))


def fetch(root: Path) -> None:
    jobs = [
        lambda: (fetch_dukascopy(root, "B"), fetch_dukascopy(root, "A")),
        lambda: fetch_yahoo(root), lambda: fetch_dff(root),
        lambda: fetch_binance(root),
    ]

    with ThreadPoolExecutor(len(jobs)) as pool:
        for job in [pool.submit(j) for j in jobs]:
            job.result()


# --- загрузка ---------------------------------------------------------------

def load_hourly(path: Path) -> pd.DataFrame:
    frame = pd.read_csv(path)
    frame.index = pd.to_datetime(frame.pop("time"), unit="ms")
    frame = frame[frame["volume"] > 0].sort_index()
    return frame[frame.index < PERIODS["OOS"][1]]


def load_binance_hourly(root: Path) -> pd.DataFrame:
    parts = []

    for path in sorted((root / "binance_1m").glob("*.zip")):
        with zipfile.ZipFile(path) as archive:
            raw = archive.read(archive.namelist()[0])
        head = 0 if raw[:4] == b"open" else None
        parts.append(pd.read_csv(io.BytesIO(raw), header=head).iloc[:, :6])
        parts[-1].columns = ["time", "open", "high", "low", "close", "volume"]

    frame = pd.concat(parts).drop_duplicates("time").sort_values("time")
    frame.index = pd.to_datetime(frame.pop("time"), unit="ms")
    return frame.resample("1h").agg({
        "open": "first", "high": "max", "low": "min", "close": "last",
        "volume": "sum",
    }).dropna()


def load_funding(root: Path) -> pd.Series:
    rows = json.loads((root / "xauusdt_funding.json").read_text())
    index = pd.to_datetime([r["fundingTime"] for r in rows], unit="ms")
    rates = pd.Series([float(r["fundingRate"]) for r in rows], index=index)
    return rates[rates.index < PERIODS["OOS"][1]]


def gold_days(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """Торговые сутки золота: 17:00 Нью-Йорка начинает следующий день."""
    local = index.tz_localize("UTC").tz_convert("America/New_York")
    return (local.tz_localize(None) + pd.Timedelta(hours=7)).normalize()


def daily_bars(hourly: pd.DataFrame) -> pd.DataFrame:
    return hourly.groupby(gold_days(hourly.index)).agg({
        "open": "first", "high": "max", "low": "min", "close": "last",
    })


# --- тренд 1D ---------------------------------------------------------------

def wilder_atr(bars: pd.DataFrame, period: int = ATR_PERIOD) -> pd.Series:
    previous = bars["close"].shift(1)
    true_range = pd.concat([
        bars["high"] - bars["low"], (bars["high"] - previous).abs(),
        (bars["low"] - previous).abs(),
    ], axis=1).max(axis=1)
    return true_range.ewm(alpha=1 / period, adjust=False,
                          min_periods=period).mean()


def trend_signals(bars: pd.DataFrame, model: str, period: int) -> np.ndarray:
    """+1 / −1 / 0 по закрытию дня; день сигнала в канал не входит."""
    close = bars["close"]

    if model == "donchian":
        up = close > bars["high"].rolling(period).max().shift(1)
        down = close < bars["low"].rolling(period).min().shift(1)
    else:
        ema = close.ewm(span=period, adjust=False, min_periods=period).mean()
        above, below = close > ema, close < ema
        up = above & below.shift(1, fill_value=False)
        down = below & above.shift(1, fill_value=False)

    return up.to_numpy().astype(int) - down.to_numpy().astype(int)


def simulate_trend(bars, atr, signal, start, end, side, stop_atr, cost,
                   long_carry, short_carry):
    """Прогон по дням `start:end`. Возвращает (сделки, капитал по дням).

    `long_carry` / `short_carry` — доля позиции за календарную ночь после
    дня i, плюс — платим. Позиция — 1× капитала на входе.
    """
    open_, high, low, close = (bars[k].to_numpy()
                               for k in ("open", "high", "low", "close"))
    days = bars.index
    capital, position, pending = 1.0, None, 0
    trades, equity = [], np.ones(end - start)

    def net(price):
        p = position
        return p["side"] * (price / p["entry"] - 1) - cost - p["carry"]

    def leave(price, i):
        nonlocal capital, position
        p = position
        trades.append((days[p["bar"]], days[i], p["side"], p["entry"], price,
                       p["side"] * (price / p["entry"] - 1), p["carry"],
                       net(price)))
        capital *= 1 + net(price)
        position = None

    for i in range(start, end):
        if pending:
            if position:
                leave(open_[i], i)
            if pending > 0 or side == "long+short":
                position = {"side": pending, "entry": open_[i], "bar": i,
                            "carry": 0.0, "extreme": close[i - 1],
                            "stop": None}
                if stop_atr:
                    position["stop"] = (close[i - 1]
                                        - pending * stop_atr * atr[i - 1])
            pending = 0

        if position and position["stop"] is not None:
            s, stop = position["side"], position["stop"]
            worst = low[i] if s > 0 else high[i]
            if s * (open_[i] - stop) <= 0:
                leave(open_[i], i)
            elif s * (worst - stop) <= 0:
                leave(stop, i)

        if position and i == end - 1:
            leave(close[i], i)

        equity[i - start] = capital * (1 + net(close[i]) if position else 1)

        if i == end - 1:
            break

        if position:
            s = position["side"]
            nights = (days[i + 1] - days[i]).days
            rate = long_carry[i] if s > 0 else short_carry[i]
            position["carry"] += rate * nights * close[i] / position["entry"]
            if stop_atr:
                position["extreme"] = s * max(s * position["extreme"],
                                              s * close[i])
                moved = position["extreme"] - s * stop_atr * atr[i]
                position["stop"] = s * max(s * position["stop"], s * moved)

        wanted = signal[i]
        ready = not stop_atr or np.isfinite(atr[i])

        if wanted and ready and wanted != (position["side"] if position else 0):
            if position or wanted > 0 or side == "long+short":
                pending = int(wanted)

    return trades, pd.Series(equity, index=days[start:end])


# --- London Open ------------------------------------------------------------

def session_days(hourly: pd.DataFrame) -> list[tuple]:
    """(дата, часы, массив OHLC) на каждые сутки UTC."""
    values = hourly[["open", "high", "low", "close"]].to_numpy()
    dates = hourly.index.normalize()
    hours = hourly.index.hour.to_numpy()
    edges = np.flatnonzero(np.r_[True, dates[1:] != dates[:-1], True])
    return [(dates[a], hours[a:b], values[a:b])
            for a, b in zip(edges[:-1], edges[1:])]


def session_trade(hours, bars, entry_mode, use_stop, side):
    """Сделка суток: (направление, час входа, час выхода, вход, выход)."""
    asia = bars[hours < ASIA_END]

    if len(asia) < MIN_ASIA_BARS:
        return None

    top, bottom = asia[:, 1].max(), asia[:, 2].min()
    # Выход — открытие свечи 20:00; на коротком дне — последнее закрытие.
    late = np.flatnonzero(hours >= EXIT_HOUR)
    last = late[0] if late.size else len(hours)
    exit_price = bars[last, 0] if late.size else bars[-1, 3]
    exit_hour = EXIT_HOUR if late.size else int(hours[-1]) + 1

    def finish(direction, k, entry):
        stop = bottom if direction > 0 else top

        if use_stop:
            for j in range(k, last):
                if j > k or entry_mode == "close":
                    if direction * (bars[j, 0] - stop) <= 0:
                        return (direction, int(hours[k]), int(hours[j]),
                                entry, bars[j, 0])
                worst = bars[j, 2] if direction > 0 else bars[j, 1]
                if direction * (worst - stop) <= 0:
                    return direction, int(hours[k]), int(hours[j]), entry, stop

        return direction, int(hours[k]), exit_hour, entry, exit_price

    for k in range(last):
        if not ASIA_END <= hours[k] < LONDON_END:
            continue

        if entry_mode == "touch":
            up, down = bars[k, 1] >= top, bars[k, 2] <= bottom
        else:
            up, down = bars[k, 3] > top, bars[k, 3] < bottom

        down = down and side == "long+short"

        if not (up or down):
            continue

        if entry_mode == "close":
            if k + 1 >= last or hours[k + 1] >= LONDON_END:
                return None
            return finish(1 if up else -1, k + 1, bars[k + 1, 0])

        options = []
        if up:
            options.append(finish(1, k, max(bars[k, 0], top)))
        if down:
            options.append(finish(-1, k, min(bars[k, 0], bottom)))
        # Задеты обе границы, порядок неизвестен — берётся худший исход.
        return min(options, key=lambda t: t[0] * (t[4] / t[3] - 1))

    return None


def funding_marks(entry_hour: int, exit_hour: int) -> int:
    """Начислений строго после часа входа и не позже выхода."""
    return exit_hour // FUNDING_HOURS - entry_hour // FUNDING_HOURS


def simulate_session(days, entry_mode, use_stop, side, cost, funding=0.0):
    trades = []

    for date, hours, bars in days:
        found = session_trade(hours, bars, entry_mode, use_stop, side)

        if found:
            direction, begin, end, entry, exit_ = found
            gross = direction * (exit_ / entry - 1)
            carry = direction * funding * funding_marks(begin, end)
            trades.append((date, date, direction, entry, exit_, gross, carry,
                           gross - cost - carry))

    return trades


# --- метрики ----------------------------------------------------------------

TRADE_COLUMNS = ["entry_day", "exit_day", "side", "entry", "exit", "gross",
                 "carry", "net"]


def t_stat(values: np.ndarray) -> float:
    if len(values) < 3 or values.std(ddof=1) == 0:
        return np.nan
    return values.mean() / values.std(ddof=1) * np.sqrt(len(values))


def alpha_t(strategy: np.ndarray, hold: np.ndarray) -> tuple[float, float]:
    """Годовая альфа к удержанию и её t с поправкой Ньюи–Уэста."""
    x = np.column_stack([np.ones(len(hold)), hold])
    inverse = np.linalg.inv(x.T @ x)
    beta = inverse @ x.T @ strategy
    scores = x * (strategy - x @ beta)[:, None]
    middle = scores.T @ scores

    for lag in range(1, HAC_LAGS + 1):
        cross = scores[lag:].T @ scores[:-lag]
        middle += (1 - lag / (HAC_LAGS + 1)) * (cross + cross.T)

    error = np.sqrt((inverse @ middle @ inverse)[0, 0])
    return beta[0] * ANNUAL, beta[0] / error if error > 0 else np.nan


def daily_returns(equity: pd.Series) -> np.ndarray:
    values = np.r_[1.0, equity.to_numpy()]
    return values[1:] / values[:-1] - 1


def curve_metrics(equity: pd.Series) -> dict:
    returns = daily_returns(equity)
    values = np.r_[1.0, equity.to_numpy()]
    deviation = returns.std(ddof=1)
    return {
        "доход %": 100 * (values[-1] - 1),
        "MaxDD %": 100 * (values / np.maximum.accumulate(values) - 1).min(),
        "Sharpe": (returns.mean() / deviation * np.sqrt(ANNUAL)
                   if deviation > 0 else np.nan),
    }


def describe(trades: list, equity: pd.Series, hold: pd.Series) -> dict:
    net = np.array([t[-1] for t in trades])
    alpha, t_alpha = alpha_t(daily_returns(equity), daily_returns(hold))
    return {
        "сделок": len(net),
        "среднее %": 100 * net.mean() if len(net) else np.nan,
        "без топ-3 %": (100 * np.sort(net)[:-3].mean()
                        if len(net) > 3 else np.nan),
        "t": t_stat(net), **curve_metrics(equity),
        "альфа %/год": 100 * alpha, "t альфы": t_alpha,
    }


def cell_passes(rows: dict[str, dict]) -> bool:
    """Критерий 1.6 для одной клетки; ключи — периоды."""
    train, oos, full = rows["train"], rows["OOS"], rows["весь ряд"]
    positive = train["среднее %"] > 0 and oos["среднее %"] > 0
    strong = train["t"] > 2 and oos["t"] > 2
    joint = train["t"] > 1 and oos["t"] > 1 and full["t"] > 2
    robust = all(r["без топ-3 %"] > 0 for r in (train, oos, full))
    return bool(positive and (strong or joint) and robust)


def beats_hold(rows: dict[str, dict], hold: dict[str, dict]) -> bool:
    return bool(
        all(rows[p]["Sharpe"] > hold[p]["Sharpe"] for p in ("train", "OOS"))
        and rows["весь ряд"]["t альфы"] > 2
    )


# --- прогон -----------------------------------------------------------------

def session_equity(trades, index):
    net = pd.Series({t[0]: t[-1] for t in trades}, dtype=float)
    outside = net.index.difference(index)
    assert outside.empty, f"сделки вне торговых дней: {list(outside)[:3]}"
    return (1 + net.reindex(index).fillna(0)).cumprod()


def run(hourly, regimes):
    """Все клетки по режимам издержек. Возвращает таблицу и сделки."""
    bars = daily_bars(hourly)
    index = bars.index
    atr = wilder_atr(bars).to_numpy()
    signals = {e: trend_signals(bars, *e) for e in ENTRIES}
    sessions = session_days(hourly)
    always = np.zeros(len(bars), dtype=int)
    records, all_trades = [], []

    for name, regime in regimes.items():
        carry = regime["long"], regime["short"]

        for period, (begin, end) in PERIODS.items():
            a, b = index.searchsorted(pd.Timestamp(begin)), index.searchsorted(
                pd.Timestamp(end))
            enter = always.copy()
            enter[a - 1:a + 1] = 1
            # Удержание — тот же симулятор: лонг с первого дня до последнего.
            _, hold = simulate_trend(bars, atr, enter, a - 1, b, "long", None,
                                     regime["cost"], *carry)
            hold = hold.iloc[1:]
            records.append({"издержки": name, "период": period,
                            "гипотеза": "B&H", "клетка": "держать золото",
                            "стороны": "long", "сделок": 1,
                            **curve_metrics(hold)})
            window = [d for d in sessions
                      if pd.Timestamp(begin) <= d[0] < pd.Timestamp(end)]
            jobs = []

            for side in SIDES:
                for (model, n), stop in itertools.product(ENTRIES, STOPS):
                    label = f"{model} {n}, {'ATR-стоп' if stop else 'реверс'}"
                    jobs.append(("тренд 1D", label, side, simulate_trend(
                        bars, atr, signals[(model, n)], a, b, side, stop,
                        regime["cost"], *carry)))

                for mode, stop in SESSION_CONFIGS:
                    label = (f"{'касание' if mode == 'touch' else 'закрытие'}, "
                             f"{'стоп' if stop else 'без стопа'}")
                    trades = simulate_session(window, mode, stop, side,
                                              regime["cost"],
                                              regime["intraday"])
                    jobs.append(("London", label, side, (
                        trades, session_equity(trades, index[a:b]))))

            for hypothesis, label, side, (trades, equity) in jobs:
                key = {"издержки": name, "период": period,
                       "гипотеза": hypothesis, "клетка": label,
                       "стороны": side}
                records.append({**key, **describe(trades, equity, hold)})
                all_trades.append(pd.DataFrame(
                    trades, columns=TRADE_COLUMNS).assign(**key))

    return pd.DataFrame(records), pd.concat(all_trades, ignore_index=True)


def verdicts(table: pd.DataFrame) -> pd.DataFrame:
    rows = []

    for (cost, hypothesis, side), part in table[
            table["гипотеза"] != "B&H"].groupby(
                ["издержки", "гипотеза", "стороны"], sort=False):
        hold = table[(table["гипотеза"] == "B&H") & (table["издержки"] == cost)]
        hold = {r["период"]: r for r in hold.to_dict("records")}
        passed, edge = [], []

        for label, cell in part.groupby("клетка", sort=False):
            periods = {r["период"]: r for r in cell.to_dict("records")}
            if cell_passes(periods):
                passed.append(label)
                if beats_hold(periods, hold):
                    edge.append(label)

        total = part["клетка"].nunique()
        rows.append({
            "издержки": cost, "гипотеза": hypothesis, "стороны": side,
            "прошло": f"{len(passed)}/{total}", "и лучше B&H": len(edge),
            "вердикт": "ПРОХОДИТ" if len(passed) * 2 >= total else "REJECTED",
            "клетки": "; ".join(passed) or "—",
        })

    return pd.DataFrame(rows)


def cost_check(hourly, ask, binance, funding):
    """Реальные издержки: спред, фандинг и расхождение XAUUSDT со спотом."""
    spread = ((ask["close"] - hourly["close"]) / hourly["close"]).dropna()
    print("\nСпред Dukascopy, % цены, медиана по годам:")
    print((100 * spread.groupby(spread.index.year).median()).round(4).to_string())

    year = funding[funding.index >= FUNDING_FROM]
    print(f"\nФандинг XAUUSDT: начислений {len(funding)}, "
          f"с {funding.index[0]:%Y-%m-%d %H:%M}; интервалы, ч: "
          f"{pd.Series(funding.index.round('h')).diff().dt.total_seconds().div(3600).value_counts().to_dict()}")
    print(f"2026: сумма {100 * year.sum():+.2f}%, доля > 0 — "
          f"{(year > 0).mean():.0%}; по кварталам, %: "
          f"{(100 * year.groupby(year.index.quarter).sum()).round(2).to_dict()}")

    both = hourly.join(binance, rsuffix="_b", how="inner")
    both = both[both.index >= FUNDING_FROM]
    basis = both["close_b"] / both["close"] - 1
    corr = both["close_b"].pct_change().corr(both["close"].pct_change())
    print(f"Общих часов {len(both)}, базис к споту: медиана "
          f"{100 * basis.median():+.3f}%, 5–95%: {100 * basis.quantile(.05):+.3f}"
          f"…{100 * basis.quantile(.95):+.3f}%, корреляция часовых "
          f"доходностей {corr:.3f}")

    # Те же сутки и часы на обеих площадках, валовая разница сделок.
    names = ["open", "high", "low", "close"]
    spot = session_days(both[names])
    perp = session_days(both[[f"{n}_b" for n in names]].set_axis(names, axis=1))
    print("London 2026, валовое среднее на сделку, % (спот / XAUUSDT):")

    for (mode, stop), side in itertools.product(SESSION_CONFIGS, SIDES):
        one, two = (np.array([t[5] for t in simulate_session(
            days, mode, stop, side, 0)]) for days in (spot, perp))
        print(f"  {mode:5} стоп={stop!s:5} {side:10} {100 * one.mean():+.4f} "
              f"({len(one)}) / {100 * two.mean():+.4f} ({len(two)})")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True, help="каталог data/gold")
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--fetch-only", action="store_true",
                        help="скачать, проверить данные и выйти без счёта")
    args = parser.parse_args()
    root = Path(args.root)

    if args.fetch or args.fetch_only:
        fetch(root)

    hourly = load_hourly(root / "xauusd_1h_bid.csv.gz")
    ask = load_hourly(root / "xauusd_1h_ask.csv.gz")
    binance, funding = load_binance_hourly(root), load_funding(root)
    bars = daily_bars(hourly)

    yahoo = json.loads((root / "gc_f_1d.json").read_text())["chart"]["result"][0]
    gc = pd.Series(
        yahoo["indicators"]["quote"][0]["close"],
        index=pd.to_datetime(yahoo["timestamp"], unit="s").normalize(),
        dtype=float,
    ).dropna()
    pair = pd.concat([bars["close"], gc[~gc.index.duplicated()]], axis=1,
                     join="inner", keys=["spot", "gc"])
    print(f"Часов {len(hourly)}, дней {len(bars)}: {bars.index[0]:%Y-%m-%d}…"
          f"{bars.index[-1]:%Y-%m-%d}; дней в выходные "
          f"{(bars.index.dayofweek > 4).sum()}, макс. разрыв "
          f"{pd.Series(bars.index).diff().dt.days.max():.0f} дн., "
          f"дней по годам {bars.groupby(bars.index.year).size().to_dict()}")
    print(f"Сверка с GC=F: общих дней {len(pair)}, корреляция дневных "
          f"доходностей {pair.pct_change().corr().iloc[0, 1]:.3f}, медианное "
          f"отношение {(pair['gc'] / pair['spot']).median():.4f}")
    cost_check(hourly, ask, binance, funding)

    if args.fetch_only:
        return

    dff = pd.read_csv(root / "dff.csv", index_col=0, parse_dates=True).iloc[:, 0]
    # Ставка публикуется на следующий день — берём вчерашнюю.
    dff = dff.shift(1).reindex(bars.index, method="ffill").to_numpy() / 100
    year = funding[funding.index >= FUNDING_FROM]
    span = (pd.Timestamp(PERIODS["OOS"][1]) - pd.Timestamp(FUNDING_FROM)).days
    per_day = year.sum() / span
    flat = np.full(len(bars), per_day)
    spread = ((ask["close"] - hourly["close"]) / hourly["close"]).median()
    swap = {"long": (dff + SWAP_MARKUP) / 360, "short": -(dff - SWAP_MARKUP) / 360,
            "intraday": 0.0}
    zero = np.zeros(len(bars))
    regimes = {
        "ECN": {"cost": ECN_COST, **swap},
        "Binance": {"cost": BINANCE_COST, "long": flat, "short": -flat,
                    "intraday": per_day * FUNDING_HOURS / 24},
        "ECN+спред (справочно)": {"cost": ECN_COST + spread, **swap},
        "без издержек (справочно)": {"cost": 0.0, "long": zero, "short": zero,
                                     "intraday": 0.0},
    }
    print(f"\nФандинг в модели: {100 * per_day * 365:+.2f}% годовых за лонг; "
          f"спред в справочной строке {100 * spread:.4f}%")
    table, trades = run(hourly, regimes)
    table.to_csv(root / "backtest_gold.csv", index=False)
    trades.to_csv(root / "backtest_gold_trades.csv.gz", index=False)

    pd.set_option("display.width", 220)
    pd.set_option("display.max_columns", 30)
    pd.set_option("display.max_colwidth", 90)

    for (cost, period), part in table.groupby(["издержки", "период"], sort=False):
        print(f"\n=== {cost}, {period} ===")
        print(part.drop(columns=["издержки", "период"]).to_string(
            index=False, float_format=lambda v: f"{v:.3f}", na_rep="—"))

    print("\nВердикт по разделу 1.6:")
    print(verdicts(table).to_string(index=False))


if __name__ == "__main__":
    main()
