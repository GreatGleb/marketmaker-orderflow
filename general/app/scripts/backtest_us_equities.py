"""Акции США: Turn-of-the-Month и откат RSI(2) в аптренде на индексных ETF.

Запускается руками, к ботам и базе отношения не имеет. Критерии, сетка и
закрытые развилки записаны до счёта в
`.ai/docs/test-bots/21-us-equities-backtest.md`; параметры здесь — константы
модуля, в аргументах их нет намеренно.

    docker run --rm --entrypoint python \\
      -v $PWD/data/us_equities:/data/us_equities \\
      -v $PWD/general:/opt/services/app/src -w /opt/services/app/src \\
      marketmaker-orderflow-general \\
      -m app.scripts.backtest_us_equities --root /data/us_equities --fetch

`--fetch` докачивает сырые файлы; без него счёт идёт по уже скачанным.
"""
import argparse
import itertools
import json
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
from pandas.tseries.holiday import (
    AbstractHolidayCalendar,
    GoodFriday,
    Holiday,
    USLaborDay,
    USMartinLutherKingJr,
    USMemorialDay,
    USPresidentsDay,
    USThanksgivingDay,
    nearest_workday,
    sunday_to_monday,
)

from app.scripts.backtest_gold import HEADERS, alpha_t, get, t_stat

TICKERS = ("SPY", "QQQ", "IWM")
RISK_FREE = "SHY"
WARMUP_FROM, END = "2014-01-01", "2026-12-25"
PERIODS = {
    "train": ("2015-01-01", "2022-01-01"),
    "OOS": ("2022-01-01", END),
    "весь ряд": ("2015-01-01", END),
}
COSTS = (0.04 / 100, 0.10 / 100)

TOM_GRID = list(itertools.product((2, 3, 4), (2, 3, 4)))
RSI_THRESHOLDS = (5, 10, 15)
SMA_TREND, SMA_EXIT, RSI_PERIOD, MAX_HOLD = 200, 5, 2, 7

ANNUAL = 252
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart"


# --- календарь XNYS ---------------------------------------------------------

class NyseHolidays(AbstractHolidayCalendar):
    rules = [
        # 1 января в субботу биржа не переносит на пятницу.
        Holiday("New Year", month=1, day=1, observance=sunday_to_monday),
        USMartinLutherKingJr, USPresidentsDay, GoodFriday, USMemorialDay,
        Holiday("Juneteenth", month=6, day=19, start_date="2022-01-01",
                observance=nearest_workday),
        Holiday("Independence", month=7, day=4, observance=nearest_workday),
        USLaborDay, USThanksgivingDay,
        Holiday("Christmas", month=12, day=25, observance=nearest_workday),
    ]


# Траур по Дж. Бушу-старшему и Дж. Картеру — правилами не выводятся.
SPECIAL_CLOSURES = pd.to_datetime(["2018-12-05", "2025-01-09"])


def nyse_sessions(start: str, end: str) -> pd.DatetimeIndex:
    """Торговые дни NYSE, обе границы включительно."""
    closed = NyseHolidays().holidays(start, end).union(SPECIAL_CLOSURES)
    return pd.bdate_range(start, end).difference(closed)


# --- данные -----------------------------------------------------------------

def fetch(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)

    with httpx.Client(headers=HEADERS) as client:
        for ticker in (*TICKERS, RISK_FREE):
            path = root / f"{ticker}_1d.json"

            if not path.exists():
                path.write_text(get(client, f"{YAHOO}/{ticker}", params={
                    "period1": int(pd.Timestamp(WARMUP_FROM).timestamp()),
                    "period2": int(pd.Timestamp(END).timestamp()),
                    "interval": "1d", "events": "div,splits",
                }).text)


def load(root: Path, ticker: str) -> pd.DataFrame:
    """Дневной ряд; `close` — для сигналов, `adj` — для доходностей."""
    raw = json.loads((root / f"{ticker}_1d.json").read_text())
    raw = raw["chart"]["result"][0]

    def days(stamps):
        stamps = pd.to_datetime(list(stamps), unit="s", utc=True)
        return stamps.tz_convert("America/New_York").tz_localize(
            None).normalize()

    events = raw.get("events", {})
    assert not events.get("splits"), f"{ticker}: в ряде есть сплит"
    paid = list(events.get("dividends", {}).values())
    dividend = pd.Series([d["amount"] for d in paid],
                         index=days(d["date"] for d in paid), dtype=float)
    frame = pd.DataFrame({
        "open": raw["indicators"]["quote"][0]["open"],
        "close": raw["indicators"]["quote"][0]["close"],
        "adj": raw["indicators"]["adjclose"][0]["adjclose"],
    }, index=days(raw["timestamp"]), dtype=float)
    frame["dividend"] = dividend.groupby(level=0).sum()
    frame["dividend"] = frame["dividend"].fillna(0.0)
    return frame[frame.index < END]


def check(ticker: str, frame: pd.DataFrame) -> None:
    """Ряд совпадает с календарём, а Adj Close — с дивидендами."""
    expected = nyse_sessions(WARMUP_FROM, str(frame.index[-1].date()))
    odd = frame.index.symmetric_difference(expected)
    assert odd.empty, f"{ticker}: расхождение с XNYS {list(odd)}"
    assert not frame.isna().any().any(), f"{ticker}: пропуски в ряде"
    previous = frame["close"].shift(1)
    # Способ Yahoo: прошлые цены умножаются на 1 − дивиденд / цена накануне.
    total = frame["close"] / (previous - frame["dividend"]) - 1
    gap = (total - frame["adj"].pct_change()).abs().max()
    print(f"{ticker}: {len(frame)} дней, {frame.index[0]:%Y-%m-%d}…"
          f"{frame.index[-1]:%Y-%m-%d}, дивидендов "
          f"{(frame['dividend'] > 0).sum()}, макс. расхождение дневной "
          f"доходности Adj Close с пересчётом {100 * gap:.4f}%, крупнейший "
          f"дневной ход {100 * frame['close'].pct_change().abs().max():.1f}%")
    assert gap < 1e-4, f"{ticker}: Adj Close не сходится с дивидендами"


# --- правила: списки (номер дня входа, номер дня выхода) --------------------

def tom_trades(index: pd.DatetimeIndex, k: int, m: int) -> list[tuple]:
    """Дни месяца считаются по календарю биржи, а не по концу ряда."""
    after = (index[-1] + pd.offsets.MonthEnd(2)).strftime("%Y-%m-%d")
    begin = index[0].replace(day=1).strftime("%Y-%m-%d")
    sessions = pd.Series(nyse_sessions(begin, after))
    months = [g.tolist() for _, g in sessions.groupby(
        sessions.dt.to_period("M"))]
    place = {day: i for i, day in enumerate(index)}
    trades = []

    for month, following in zip(months, months[1:]):
        enter, leave = month[-1 - k], following[m - 1]
        if enter in place and leave in place:
            trades.append((place[enter], place[leave]))

    return trades


def rsi(close: pd.Series, period: int = RSI_PERIOD) -> pd.Series:
    change = close.diff()
    up, down = (part.ewm(alpha=1 / period, adjust=False,
                         min_periods=period).mean()
                for part in (change.clip(lower=0), -change.clip(upper=0)))
    return 100 * up / (up + down)


def reversion_trades(close: pd.Series, threshold: float) -> list[tuple]:
    enter = ((close > close.rolling(SMA_TREND).mean())
             & (rsi(close) < threshold)).to_numpy()
    leave = (close > close.rolling(SMA_EXIT).mean()).to_numpy()
    trades, begin = [], None

    for i in range(len(close)):
        if begin is None:
            if enter[i]:
                begin = i
        elif leave[i] or i - begin == MAX_HOLD:
            trades.append((begin, i))
            begin = None

    return trades


# --- исполнение и метрики ---------------------------------------------------

def trade_nets(prices: np.ndarray, trades: list, cost: float) -> np.ndarray:
    return np.array([prices[j] / prices[i] * (1 - cost / 2) ** 2 - 1
                     for i, j in trades])


def position_days(trades: list, size: int) -> np.ndarray:
    """1 в дни, чья доходность досталась позиции: вход + 1 … выход."""
    held = np.zeros(size)
    for i, j in trades:
        assert not held[i + 1:j + 1].any(), "позиции перекрылись"
        held[i + 1:j + 1] = 1
    return held


def strategy_returns(asset: np.ndarray, trades: list,
                     cost: float) -> np.ndarray:
    """Дневные доходности; половина издержек в день входа и в день выхода."""
    factor = 1 + position_days(trades, len(asset)) * asset
    for i, j in trades:
        factor[i] *= 1 - cost / 2
        factor[j] *= 1 - cost / 2
    return factor - 1


def curve_metrics(returns: np.ndarray, excess: np.ndarray) -> dict:
    values = np.r_[1.0, np.cumprod(1 + returns)]
    cagr = values[-1] ** (ANNUAL / len(returns)) - 1
    drawdown = (values / np.maximum.accumulate(values) - 1).min()
    deviation = excess.std(ddof=1)
    return {
        "доход %": 100 * (values[-1] - 1), "CAGR %": 100 * cagr,
        "MaxDD %": 100 * drawdown,
        "Sharpe": (excess.mean() / deviation * np.sqrt(ANNUAL)
                   if deviation > 0 else np.nan),
        "Calmar": cagr / -drawdown if drawdown < 0 else np.nan,
    }


def shift_p(held: np.ndarray, excess: np.ndarray) -> float:
    """Доля круговых сдвигов расписания, которые не хуже настоящего."""
    actual = held @ excess
    others = np.array([np.roll(held, s) @ excess
                       for s in range(1, len(held))])
    return (1 + (others >= actual - 1e-12).sum()) / len(held)


def trade_metrics(net: np.ndarray) -> dict:
    return {
        "сделок": len(net),
        "среднее %": 100 * net.mean() if len(net) else np.nan,
        "без топ-3 %": (100 * np.sort(net)[:-3].mean()
                        if len(net) > 3 else np.nan),
        "t": t_stat(net),
    }


def cell_passes(rows: dict[str, dict]) -> bool:
    """Критерий 1.6; ключи — периоды."""
    parts = [rows[p] for p in PERIODS]
    return bool(
        all(r["среднее %"] > 0 for r in parts[:2])
        and rows["весь ряд"]["t"] > 2
        and all(r["без топ-3 %"] > 0 for r in parts)
    )


def has_edge(rows: dict[str, dict], hold: dict[str, dict]) -> bool:
    """Критерий 1.7: край в OOS сверх роста рынка."""
    oos, base = rows["OOS"], hold["OOS"]
    return bool(
        cell_passes(rows) and oos["t"] > 2
        and oos["Sharpe"] > base["Sharpe"] and oos["Calmar"] > base["Calmar"]
        and oos["t альфы"] > 2 and oos["p сдвига"] < 0.05
    )


# --- прогон -----------------------------------------------------------------

def cells(frame: pd.DataFrame) -> list[tuple]:
    found = [("ToM", f"k={k} m={m}", tom_trades(frame.index, k, m))
             for k, m in TOM_GRID]
    return found + [("откат", f"RSI2<{x}", reversion_trades(frame["close"], x))
                    for x in RSI_THRESHOLDS]


def run(frames: dict, safe: pd.Series) -> tuple[pd.DataFrame, pd.DataFrame]:
    records, log = [], []

    for ticker, frame in frames.items():
        index = frame.index
        asset = frame["adj"].pct_change().fillna(0).to_numpy()
        free = safe.reindex(index).pct_change().fillna(0).to_numpy()
        adj = frame["adj"].to_numpy()
        opens = (frame["open"] * frame["adj"] / frame["close"]).to_numpy()
        found = cells(frame)

        for cost, (period, (begin, end)) in itertools.product(
                COSTS, PERIODS.items()):
            a, b = index.searchsorted(pd.Timestamp(begin)), index.searchsorted(
                pd.Timestamp(end))
            key = {"издержки": f"{100 * cost:.2f}%", "период": period,
                   "тикер": ticker}
            r, rf = asset[a:b], free[a:b]
            hold = r.copy()
            hold[0] = (1 + hold[0]) * (1 - cost / 2) - 1
            hold[-1] = (1 + hold[-1]) * (1 - cost / 2) - 1
            records.append({**key, "гипотеза": "B&H", "клетка": "держать",
                            "сделок": 1, "в рынке %": 100.0,
                            **curve_metrics(hold, hold - rf)})

            for hypothesis, label, trades in found:
                inside = [(i, j) for i, j in trades if a <= i and j < b]
                local = [(i - a, j - a) for i, j in inside]
                net = trade_nets(adj, inside, cost)
                held = position_days(local, b - a)
                mine = strategy_returns(r, local, cost)
                excess = mine - held * rf
                alpha, t_alpha = alpha_t(excess, r - rf)
                share = held.mean()
                # Последний сигнал может не иметь следующего открытия.
                late = [(i + 1, j + 1) for i, j in inside if j + 1 < len(adj)]
                late = trade_metrics(trade_nets(opens, late, cost))
                records.append({
                    **key, "гипотеза": hypothesis, "клетка": label,
                    **trade_metrics(net), "в рынке %": 100 * share,
                    **curve_metrics(mine, excess),
                    "MaxDD B&H×доля %": curve_metrics(
                        share * r, share * r)["MaxDD %"],
                    "альфа %/год": 100 * alpha, "t альфы": t_alpha,
                    "p сдвига": shift_p(held, r - rf),
                    "след. откр. %": late["среднее %"],
                    "след. откр. t": late["t"],
                })

                if period == "весь ряд":
                    log.append(pd.DataFrame({
                        "вход": index[[i for i, _ in inside]],
                        "выход": index[[j for _, j in inside]], "нетто": net,
                    }).assign(**key, гипотеза=hypothesis, клетка=label))

    return pd.DataFrame(records), pd.concat(log, ignore_index=True)


def verdicts(table: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Клетки с отметками «проходит» и «край» и сводка по гипотезам."""
    marks = []

    for (cost, ticker), part in table.groupby(["издержки", "тикер"],
                                              sort=False):
        by_cell = {key: {r["период"]: r for r in rows.to_dict("records")}
                   for key, rows in part.groupby(["гипотеза", "клетка"],
                                                 sort=False)}
        hold = by_cell.pop(("B&H", "держать"))
        for (hypothesis, label), rows in by_cell.items():
            marks.append({"издержки": cost, "гипотеза": hypothesis,
                          "тикер": ticker, "клетка": label,
                          "проходит": cell_passes(rows),
                          "край": has_edge(rows, hold)})

    marks = pd.DataFrame(marks)
    total = marks.groupby(["издержки", "гипотеза"], sort=False).agg(
        клеток=("проходит", "size"), прошло=("проходит", "sum"),
        край_OOS=("край", "sum")).reset_index()
    total["вердикт"] = np.where(total["прошло"] * 2 >= total["клеток"],
                                "ПРОХОДИТ", "REJECTED")
    return marks, total


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True,
                        help="каталог data/us_equities")
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--fetch-only", action="store_true",
                        help="скачать, проверить данные и выйти без счёта")
    args = parser.parse_args()
    root = Path(args.root)

    if args.fetch or args.fetch_only:
        fetch(root)

    frames = {t: load(root, t) for t in (*TICKERS, RISK_FREE)}

    for ticker, frame in frames.items():
        check(ticker, frame)
        frame.to_csv(root / f"{ticker}_1d.csv")

    if args.fetch_only:
        return

    safe = frames.pop(RISK_FREE)["adj"]
    table, log = run(frames, safe)
    marks, total = verdicts(table)
    table = table.merge(marks, how="left",
                        on=["издержки", "гипотеза", "тикер", "клетка"])
    table.to_csv(root / "backtest_us_equities.csv", index=False)
    log.to_csv(root / "backtest_us_equities_trades.csv", index=False)

    pd.set_option("display.width", 260)
    pd.set_option("display.max_columns", 40)

    for (cost, period), part in table.groupby(["издержки", "период"],
                                              sort=False):
        print(f"\n=== {cost} за круг, {period} ===")
        print(part.drop(columns=["издержки", "период"]).to_string(
            index=False, float_format=lambda v: f"{v:.2f}", na_rep="—"))

    print("\nВердикт по разделам 1.6 и 1.7:")
    print(total.to_string(index=False))


if __name__ == "__main__":
    main()
