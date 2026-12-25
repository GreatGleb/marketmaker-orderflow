"""Премия за волатильность на Deribit: DVOL против реализованной.

Запускается руками, в `supervisord.conf` не добавляется. Это **оценка**,
а не бэктест: опционы здесь не торгуются, цен bid/ask нет, издержек нет.
Критерий для бэктеста — раздел 26 плана.

Данные — публичный API Deribit, без ключа, меньше 5 МБ:

* `get_volatility_index_data` — DVOL, дневные свечи: ожидаемая рынком
  волатильность на 30 дней вперёд, % годовых;
* `get_tradingview_chart_data` — часовые свечи BTC/ETH-PERPETUAL.

**Запрет заглядывания вперёд:** подразумеваемая — открытие DVOL в
00:00 UTC дня входа, реализованная — только по ценам после этого
момента. Среднее у доходностей не вычитается, год — 365 дней.

Два среза:

* `months` — календарные месяцы, окна не пересекаются; по ним среднее,
  доля положительных и t;
* `daily` — вход каждый день на 30 дней; окна перекрываются почти
  целиком, поэтому только хвосты и зависимость от дня входа, без t.

`payoff` — выплата продавца вариационного свопа в пунктах волатильности:
`(IV² − RV²) / (2·IV)`. Он ближе к результату продажи опционов, чем
простая разница: убыток растёт как квадрат реализованной.

    docker run --rm --entrypoint python \\
      -v $PWD/data/deribit:/data/deribit \\
      -v $PWD/general:/opt/services/app/src \\
      -w /opt/services/app/src marketmaker-orderflow-general \\
      -m app.scripts.vrp_estimate --out /data/deribit
"""
import argparse
import asyncio
from datetime import datetime, timezone
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

BASE_URL = "https://www.deribit.com/api/v2/public"
CURRENCIES = ("BTC", "ETH")
HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
CHUNK_HOURS = 4000                 # API отдаёт не больше ~5000 свечей
HORIZON_DAYS = 30                  # горизонт DVOL
YEAR_DAYS = 365
MIN_COVERAGE = 0.99                # доля часов окна, где есть цена
PERIODS = {
    "2022-2024": ("2022-01-01", "2025-01-01"),
    "2025-2026": ("2025-01-01", "2027-01-01"),
    "2022-2026": ("2022-01-01", "2027-01-01"),
}


def to_ms(day: str) -> int:
    return int(datetime.fromisoformat(day)
               .replace(tzinfo=timezone.utc).timestamp() * 1000)


async def call(client: httpx.AsyncClient, method: str, **params) -> dict:
    for attempt in range(5):
        response = await client.get(f"{BASE_URL}/{method}", params=params)
        if response.status_code == 200:
            return response.json()["result"]
        await asyncio.sleep(1 + attempt)
    response.raise_for_status()
    raise RuntimeError(f"{method}: статус {response.status_code}")


async def fetch_dvol(client, currency: str, start: int, end: int):
    rows, cursor = [], end
    while cursor and cursor >= start:
        page = await call(client, "get_volatility_index_data",
                          currency=currency, start_timestamp=start,
                          end_timestamp=cursor, resolution="1D")
        rows += page["data"]
        cursor = page.get("continuation")
    frame = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close"])
    return frame.drop_duplicates("ts").set_index("ts").sort_index()


async def fetch_hours(client, currency: str, start: int, end: int):
    step = CHUNK_HOURS * HOUR_MS
    pages = await asyncio.gather(*(
        call(client, "get_tradingview_chart_data",
             instrument_name=f"{currency}-PERPETUAL", start_timestamp=s,
             end_timestamp=min(s + step, end), resolution="60")
        for s in range(start, end, step)))
    frame = pd.concat([pd.DataFrame({"ts": p["ticks"], "open": p["open"],
                                     "close": p["close"]}) for p in pages])
    return frame.drop_duplicates("ts").set_index("ts").sort_index()


def boundary_prices(hours: pd.DataFrame, end: int) -> pd.Series:
    """Цена на начало каждого часа; последняя точка — закрытие ряда."""
    prices = hours["open"].copy()
    last = int(hours.index[-1])
    if last + HOUR_MS <= end:
        prices.loc[last + HOUR_MS] = hours["close"].iloc[-1]
    return prices


def realized(prices: pd.Series, start: int, end: int, step: int):
    """Реализованная волатильность на [start, end], % годовых.

    `None`, если окно не закрыто данными: неполный месяц занизил бы её.
    """
    grid = np.arange(start, end + 1, step)
    window = prices.reindex(grid)
    if pd.isna(window.iloc[0]) or pd.isna(window.iloc[-1]):
        return None
    if window.notna().mean() < MIN_COVERAGE:
        return None
    returns = np.diff(np.log(window.dropna().to_numpy()))
    years = (end - start) / DAY_MS / YEAR_DAYS
    return float(np.sqrt((returns ** 2).sum() / years) * 100)


def window_row(dvol: pd.DataFrame, prices: pd.Series, start: int, end: int):
    if start not in dvol.index:
        return None
    rv = realized(prices, start, end, HOUR_MS)
    if rv is None:
        return None
    iv = float(dvol.at[start, "open"])
    inside = dvol.loc[start:end - 1]
    return {
        "date": pd.Timestamp(start, unit="ms"), "iv": iv, "rv": rv,
        "rv_daily": realized(prices, start, end, DAY_MS),
        "spread": iv - rv, "payoff": (iv ** 2 - rv ** 2) / (2 * iv),
        "dvol_rise": float(inside["high"].max()) - iv,
        "move": (prices[end] / prices[start] - 1) * 100,
    }


def month_windows(dvol, prices, first: str, last: str) -> pd.DataFrame:
    starts = pd.date_range(first, last, freq="MS")
    rows = [window_row(dvol, prices, to_ms(str(a.date())),
                       to_ms(str((a + pd.offsets.MonthBegin(1)).date())))
            for a in starts]
    return pd.DataFrame([r for r in rows if r])


def daily_windows(dvol, prices, first: str) -> pd.DataFrame:
    span = HORIZON_DAYS * DAY_MS
    rows = [window_row(dvol, prices, int(s), int(s) + span)
            for s in dvol.index if s >= to_ms(first)]
    return pd.DataFrame([r for r in rows if r])


def in_period(frame: pd.DataFrame, name: str) -> pd.DataFrame:
    first, last = PERIODS[name]
    return frame[(frame["date"] >= first) & (frame["date"] < last)]


def drawdown(values: pd.Series) -> float:
    total = np.concatenate([[0.0], values.cumsum().to_numpy()])
    return float((total - np.maximum.accumulate(total)).min())


def summarize(months: pd.DataFrame, daily: pd.DataFrame) -> dict:
    spread, payoff = months["spread"], months["payoff"]
    n = len(months)
    tail = daily["payoff"].quantile(0.05)
    by_day = daily.groupby(daily["date"].dt.day)["payoff"]
    return {
        "months": n, "iv": months["iv"].mean(), "rv": months["rv"].mean(),
        "spread_mean": spread.mean(), "spread_median": spread.median(),
        "spread_mean_rv_daily": (months["iv"] - months["rv_daily"]).mean(),
        "positive_pct": (spread > 0).mean() * 100,
        "spread_t": spread.mean() / spread.std(ddof=1) * n ** 0.5,
        "payoff_mean": payoff.mean(), "payoff_median": payoff.median(),
        "payoff_t": payoff.mean() / payoff.std(ddof=1) * n ** 0.5,
        "payoff_worst": payoff.min(), "payoff_drawdown": drawdown(payoff),
        "payoff_no_worst3": payoff.sort_values().iloc[3:].mean(),
        "daily_positive_pct": (daily["spread"] > 0).mean() * 100,
        "daily_payoff_p5": tail,
        "daily_payoff_cvar5":
            daily.loc[daily["payoff"] <= tail, "payoff"].mean(),
        "daily_payoff_worst": daily["payoff"].min(),
        "entry_day_payoff_min": by_day.mean().min(),
        "entry_day_payoff_max": by_day.mean().max(),
        "dvol_rise_p95": daily["dvol_rise"].quantile(0.95),
        "dvol_rise_max": daily["dvol_rise"].max(),
    }


async def load(first: str, now: int):
    start = to_ms(first)
    async with httpx.AsyncClient(timeout=60) as client:
        jobs = [f(client, c, start, now) for c in CURRENCIES
                for f in (fetch_dvol, fetch_hours)]
        parts = await asyncio.gather(*jobs)
    return {c: (parts[2 * i], parts[2 * i + 1])
            for i, c in enumerate(CURRENCIES)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--start", default="2022-01-01")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    now -= now % HOUR_MS
    today = str(pd.Timestamp(now, unit="ms").date())
    summary = []
    for currency, (dvol, hours) in asyncio.run(load(args.start, now)).items():
        # Текущий час ещё не закрыт: его закрытие — цена не на границе.
        hours = hours[hours.index < now]
        dvol.to_csv(args.out / f"dvol_{currency}_1d.csv")
        hours.to_csv(args.out / f"perp_{currency}_1h.csv")
        prices = boundary_prices(hours, now)
        months = month_windows(dvol, prices, args.start, today)
        daily = daily_windows(dvol, prices, args.start)
        months.to_csv(args.out / f"vrp_months_{currency}.csv", index=False)
        daily.to_csv(args.out / f"vrp_daily_{currency}.csv", index=False)
        print(f"\n{currency}: DVOL {len(dvol)} дн., часов {len(hours)}, "
              f"месяцев {len(months)}, дневных окон {len(daily)}")
        print("худшие месяцы:")
        print(months.nsmallest(6, "payoff").round(1).to_string(index=False))
        for name in PERIODS:
            summary.append({"currency": currency, "period": name,
                            **summarize(in_period(months, name),
                                        in_period(daily, name))})
    table = pd.DataFrame(summary)
    table.to_csv(args.out / "vrp_summary.csv", index=False)
    print("\n" + table.set_index(["currency", "period"]).T.round(2).to_string())


if __name__ == "__main__":
    main()
