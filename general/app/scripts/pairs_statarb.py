"""Парный арбитраж (stat arb) на 1h/4h по фиксированному списку пар.

Запускается руками, в `supervisord.conf` не добавляется. ТЗ трейдера с
закрытыми развилками записано до счёта в разделе 21 плана
(`.ai/docs/test-bots/15-orderflow-plan.md`); параметры здесь —
константы модуля, в аргументах их нет намеренно.

Спред (`rolling_fit`): скользящий OLS по `W` свечам, включая текущую,
ln A = α + β·ln B; Z — остаток текущей свечи в единицах σ остатков
окна. Вход при |Z| > Z_entry, если ADF с одним лагом на остатках окна
(`adf_t`) ниже критического значения Энгла–Грейнджера `EG_CRITICAL_5`.
Выход — Z пересёк ноль, |Z| > `STOP_Z` или удержание `W/2` свечей.
Решения по закрытию, исполнение по открытию следующей свечи.

Позиция B = β × позиция A, размер — риск `RISK_PER_PAIR` капитала до
стопа по Z; издержки `LEG_COST_PERCENT` за круг на каждую ногу,
фандинг — реальные начисления по обеим ногам.

Данные — часовые свечи и фандинг из каталога `funding_carry.py` /
`trend_breakout.py` (`data/binance/funding`), 4h собирается из 1h.

    docker run --rm \\
      -v $PWD/data/binance/funding:/data/funding:ro \\
      -v $PWD/data/binance/analysis:/data/analysis \\
      -v $PWD/general:/opt/services/app/src \\
      -w /opt/services/app/src marketmaker-orderflow-general \\
      python -m app.scripts.pairs_statarb \\
        --root /data/funding --out /data/analysis/pairs_statarb
"""
import argparse
import itertools
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from app.scripts.funding_carry import FUNDING_PREFIX, read_csv_zip
from app.scripts.trend_breakout import PERIODS, load_hourly, metrics, resample

# POL — склейка MATICUSDT и POLUSDT (`splice_pol`).
POL = "POL"
PAIRS = (
    ("ETHUSDT", "SOLUSDT"), ("SOLUSDT", "AVAXUSDT"), ("AVAXUSDT", "NEARUSDT"),
    ("NEARUSDT", "APTUSDT"), ("APTUSDT", "SUIUSDT"), ("ADAUSDT", "DOTUSDT"),
    ("DOTUSDT", "ATOMUSDT"), ("ARBUSDT", "OPUSDT"), (POL, "ARBUSDT"),
    ("UNIUSDT", "AAVEUSDT"), ("LINKUSDT", "DOTUSDT"),
    ("DOGEUSDT", "1000SHIBUSDT"), ("1000PEPEUSDT", "WIFUSDT"),
)
TIMEFRAMES = ("1h", "4h")
WINDOWS = (100, 200, 400)
ENTRY_Z = (2.0, 2.5)
CONFIGS = list(itertools.product(TIMEFRAMES, WINDOWS, ENTRY_Z))

STOP_Z = 4.0
# Энгл–Грейнджер, две переменные с константой, 5% (MacKinnon).
EG_CRITICAL_5 = -3.34

LEG_COST_PERCENT = 0.15
RISK_PER_PAIR = 0.01
MAX_PAIR_LEVERAGE = 1.0
MAX_GROSS_LEVERAGE = 3.0
MAX_PAIRS = 5

MIN_PASSING_CONFIGS = 9
MIN_MEDIAN_SHARPE = 0.5


def splice_pol(close: pd.DataFrame) -> pd.Series:
    """MATIC до последней свечи, дальше POL: обмен шёл 1:1."""
    matic = close["MATICUSDT"].dropna()
    pol = close["POLUSDT"].dropna()
    pol = pol[pol.index > matic.index[-1]]
    return pd.concat([matic, pol]).reindex(close.index)


def rolling_fit(y: np.ndarray, x: np.ndarray, window: int):
    """Скользящий OLS y = α + βx по `window` точкам, включая текущую.

    Возвращает (α, β, σ остатков, Z текущей точки). Окно с NaN — NaN.
    """
    frame = pd.DataFrame({"x": x, "y": y, "xx": x * x, "xy": x * y, "yy": y * y})
    mean = frame.rolling(window, min_periods=window).mean()
    var_x = mean["xx"] - mean["x"] ** 2
    cov = mean["xy"] - mean["x"] * mean["y"]
    var_y = mean["yy"] - mean["y"] ** 2
    beta = cov / var_x
    alpha = mean["y"] - beta * mean["x"]
    residual_var = (var_y - beta * cov).clip(lower=0) * window / (window - 2)
    sigma = np.sqrt(residual_var)
    z = (y - alpha - beta * x) / sigma
    return alpha.to_numpy(), beta.to_numpy(), sigma.to_numpy(), z.to_numpy()


def adf_t(residuals: np.ndarray) -> float:
    """t-статистика γ в Δe_t = γ·e_{t−1} + φ·Δe_{t−1} + ε, без константы.

    Остатки OLS с константой центрированы, поэтому константы в тесте нет,
    а критические значения — Энгла–Грейнджера, не обычного ADF.
    """
    diff = np.diff(residuals)
    target = diff[1:]
    design = np.column_stack([residuals[1:-1], diff[:-1]])
    coef, *_ = np.linalg.lstsq(design, target, rcond=None)
    error = target - design @ coef
    dof = target.size - design.shape[1]
    s2 = error @ error / dof
    cov = s2 * np.linalg.inv(design.T @ design)
    return float(coef[0] / np.sqrt(cov[0, 0]))


def simulate(close_a, close_b, open_a, open_b, fund_a, fund_b,
             alpha, beta, sigma, z, window, entry_z, start, stop):
    """Портфель по всем парам. Массивы — свечи × пары. Капитал с 1.0.

    Возвращает (капитал по свечам, сделки, (кандидатов, отсеяно ADF)).
    """
    bars, pairs = close_a.shape
    log_a, log_b = np.log(close_a), np.log(close_b)
    realized = 1.0
    positions: dict[int, dict] = {}
    pending_open: list[tuple[int, int, float]] = []
    pending_close: list[int] = []
    equity = np.full(bars, np.nan)
    trades = []
    half = LEG_COST_PERCENT / 2 / 100
    max_hold = window // 2
    candidates = rejected = 0

    def exit_pair(pair, price_a, price_b, bar):
        nonlocal realized
        p = positions.pop(pair)
        gross = (p["qa"] * (price_a - p["ea"]) + p["qb"] * (price_b - p["eb"]))
        cost = (abs(p["qa"]) * price_a + abs(p["qb"]) * price_b) * half
        realized += gross - cost
        trades.append((pair, p["side"], p["bar"], bar, gross,
                       p["cost"] + cost, p["funding"]))

    def last_price(series, bar):
        values = series[:bar]
        values = values[np.isfinite(values)]
        return values[-1]

    for bar in range(start, stop):
        for pair in pending_close:
            if pair in positions:
                a, b = open_a[bar, pair], open_b[bar, pair]
                if np.isfinite(a) and np.isfinite(b):
                    exit_pair(pair, a, b, bar)
                else:
                    exit_pair(pair, last_price(close_a[:, pair], bar),
                              last_price(close_b[:, pair], bar), bar)

        for pair, side, size_a in pending_open:
            a, b = open_a[bar, pair], open_b[bar, pair]

            if not (np.isfinite(a) and np.isfinite(b)):
                continue

            size_b = beta[bar - 1, pair] * size_a
            cost = (size_a + size_b) * half
            realized -= cost
            positions[pair] = {
                "side": side, "qa": side * size_a / a, "qb": -side * size_b / b,
                "ea": a, "eb": b, "bar": bar, "cost": cost, "funding": 0.0,
            }

        pending_open, pending_close = [], []

        for pair in list(positions):
            p = positions[pair]
            a, b = close_a[bar, pair], close_b[bar, pair]

            if not (np.isfinite(a) and np.isfinite(b)):
                exit_pair(pair, last_price(close_a[:, pair], bar),
                          last_price(close_b[:, pair], bar), bar)
                continue

            paid = (p["qa"] * a * fund_a[bar, pair]
                    + p["qb"] * b * fund_b[bar, pair])
            realized -= paid
            p["funding"] -= paid
            current = z[bar, pair]
            crossed = np.isfinite(current) and current * p["side"] >= 0
            stopped = np.isfinite(current) and abs(current) > STOP_Z
            expired = bar - p["bar"] + 1 >= max_hold

            if crossed or stopped or expired or not np.isfinite(current):
                pending_close.append(pair)

        value = realized + sum(
            p["qa"] * (close_a[bar, pair] - p["ea"])
            + p["qb"] * (close_b[bar, pair] - p["eb"])
            for pair, p in positions.items()
        )
        equity[bar] = value

        if value <= 0:
            equity[bar:stop] = value
            break

        gross = sum(abs(p["qa"]) * close_a[bar, pair]
                    + abs(p["qb"]) * close_b[bar, pair]
                    for pair, p in positions.items())
        row = z[bar]
        fired = np.flatnonzero(np.isfinite(row) & (np.abs(row) > entry_z)
                               & (np.abs(row) < STOP_Z) & (beta[bar] > 0))
        busy = len(positions) - len(pending_close)

        for pair in sorted(fired, key=lambda c: -abs(row[c])):
            if pair in positions:
                continue

            if busy + len(pending_open) >= MAX_PAIRS:
                break

            candidates += 1
            residuals = (log_a[bar - window + 1:bar + 1, pair]
                         - alpha[bar, pair]
                         - beta[bar, pair] * log_b[bar - window + 1:bar + 1, pair])

            if adf_t(residuals) >= EG_CRITICAL_5:
                rejected += 1
                continue

            distance = (STOP_Z - abs(row[pair])) * sigma[bar, pair]
            size_a = RISK_PER_PAIR * value / distance
            legs = 1 + beta[bar, pair]
            size_a = min(size_a, MAX_PAIR_LEVERAGE * value / legs,
                         (MAX_GROSS_LEVERAGE * value - gross) / legs)

            if size_a <= 0:
                break

            gross += size_a * legs
            side = 1 if row[pair] < 0 else -1
            pending_open.append((pair, side, size_a))

    return equity, trades, (candidates, rejected)


def funding_frame(root: Path, symbols) -> pd.DataFrame:
    parts = []

    for symbol in symbols:
        for path in sorted((root / FUNDING_PREFIX / symbol).glob("*.zip")):
            frame = read_csv_zip(path, ["calc_time", "interval", "rate"])
            parts.append(pd.DataFrame({
                "symbol": symbol,
                "time": pd.to_datetime(frame["calc_time"].astype(np.int64),
                                       unit="ms"),
                "rate": frame["rate"].astype(float),
            }))

    return pd.concat(parts, ignore_index=True)


def per_bar_funding(funding: pd.DataFrame, symbol: str,
                    index: pd.DatetimeIndex) -> np.ndarray:
    rows = funding[funding["symbol"] == symbol]
    position = np.searchsorted(index.to_numpy(), rows["time"].to_numpy(),
                               side="right") - 1
    out = np.zeros(len(index))
    inside = position >= 0
    np.add.at(out, position[inside], rows["rate"].to_numpy()[inside])
    return out


DATA: dict = {}


def prepare(root: Path) -> None:
    symbols = sorted({s for pair in PAIRS for s in pair if s != POL}
                     | {"MATICUSDT", "POLUSDT"})
    hourly = load_hourly(root, symbols)
    funding = funding_frame(root, symbols)

    for timeframe in TIMEFRAMES:
        bars = resample(hourly, timeframe)
        index = bars["close"].index
        close = {s: bars["close"][s] for s in bars["close"].columns}
        open_ = {s: bars["open"][s] for s in bars["open"].columns}
        close[POL] = splice_pol(bars["close"])
        open_[POL] = splice_pol(bars["open"])
        rates = {s: per_bar_funding(funding, s, index) for s in symbols}
        matic_end = bars["close"]["MATICUSDT"].last_valid_index()
        rates[POL] = np.where(index <= matic_end, rates["MATICUSDT"],
                              rates["POLUSDT"])
        stack = lambda source, leg: np.column_stack(
            [np.asarray(source[pair[leg]], dtype=float) for pair in PAIRS]
        )
        DATA[timeframe] = {
            "index": index,
            "close_a": stack(close, 0), "close_b": stack(close, 1),
            "open_a": stack(open_, 0), "open_b": stack(open_, 1),
            "fund_a": stack(rates, 0), "fund_b": stack(rates, 1),
        }


def run_config(task):
    timeframe, window, entry_z, label = task
    data = DATA[timeframe]
    index = data["index"]
    begin, end = PERIODS[label]
    start = int(index.searchsorted(pd.Timestamp(begin)))
    stop = int(index.searchsorted(pd.Timestamp(end)))
    fits = [rolling_fit(np.log(data["close_a"][:, i]),
                        np.log(data["close_b"][:, i]), window)
            for i in range(len(PAIRS))]
    alpha, beta, sigma, z = (np.column_stack([f[k] for f in fits])
                             for k in range(4))
    equity, trades, (candidates, rejected) = simulate(
        data["close_a"], data["close_b"], data["open_a"], data["open_b"],
        data["fund_a"], data["fund_b"], alpha, beta, sigma, z,
        window, entry_z, start, stop,
    )
    series = pd.Series(equity[start:stop], index=index[start:stop])
    trades = pd.DataFrame(trades, columns=[
        "pair", "side", "entry_bar", "exit_bar", "gross", "cost", "funding",
    ])
    trades["pair"] = ["/".join(PAIRS[i]) for i in trades["pair"]]
    result = {
        "таймфрейм": timeframe, "W": window, "Z": entry_z, "период": label,
        **metrics(series, trades),
        "отсеяно ADF %": 100 * rejected / candidates if candidates else np.nan,
    }
    return result, trades.assign(timeframe=timeframe, W=window, Z=entry_z,
                                 period=label)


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
            f"  {label}: в плюсе с PF > 1 — {passing}/{len(part)} (нужно ≥ "
            f"{MIN_PASSING_CONFIGS}), медианный Sharpe {sharpe:+.2f} (нужно > "
            f"{MIN_MEDIAN_SHARPE}) — {'ПРОХОДИТ' if ok else 'нет'}"
        )

    lines.append("Критерий раздела 21.4: "
                 + ("выполнен" if passed_all else "НЕ выполнен — REJECTED"))
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True, help="каталог выгрузки")
    parser.add_argument("--out", required=True, help="префикс файлов результата")
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()

    prepare(Path(args.root))
    tasks = [(*config, label) for config in CONFIGS for label in PERIODS]
    results, all_trades = [], []
    context = multiprocessing.get_context("fork")

    with ProcessPoolExecutor(args.workers, mp_context=context) as pool:
        for result, trades in pool.map(run_config, tasks):
            results.append(result)
            all_trades.append(trades)
            print(f"  {result['таймфрейм']} W={result['W']} Z={result['Z']} "
                  f"{result['период']}: {result['доходность %']:+.1f}%, "
                  f"Sharpe {result['Sharpe']:+.2f}", flush=True)

    table = pd.DataFrame(results)
    trades = pd.concat(all_trades, ignore_index=True)
    out = args.out
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    table.to_csv(f"{out}.csv", index=False)
    trades.to_csv(f"{out}_trades.csv.gz", index=False)

    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)
    pd.set_option("display.float_format", lambda v: f"{v:+.2f}")

    for label in PERIODS:
        print(f"\n{label}, издержки {LEG_COST_PERCENT}% за круг на ногу, "
              f"фандинг учтён, риск {RISK_PER_PAIR:.0%} на пару:")
        print(table[table["период"] == label].drop(columns="период")
              .to_string(index=False))

    trades["net"] = trades["gross"] - trades["cost"] + trades["funding"]
    print("\nПо парам, все конфигурации и периоды (нетто, доли капитала):")
    print(trades.groupby("pair")["net"].agg(["count", "sum", "mean"])
          .sort_values("sum").to_string())
    print("\nВердикт по разделу 21.4:")
    print("\n".join(verdict(table)))


if __name__ == "__main__":
    main()
