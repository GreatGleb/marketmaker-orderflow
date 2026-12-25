"""Анонсы Binance: выгрузка, кэш и разбор в таблицу событий.

Запускается руками, в `supervisord.conf` не добавляется. Источник —
публичный CMS-эндпоинт сайта Binance (тот же, что рисует страницу
анонсов). Каталоги (`CATALOGS`): 48 — листинги, 161 — делистинги, 49 —
новости (там изменения плеча, лимитов и фандинга).

Кэш вне Git (`/data/` в `.gitignore`), по умолчанию `/data/events`:

* `lists/<каталог>.json` — все заголовки каталога (перекачиваются
  целиком при каждом `--fetch`: список дешёвый, ~150 запросов);
* `articles/<code>.json` — сырой ответ детальной страницы, качается
  один раз; повторный запуск берёт из кэша;
* `events.csv` — одна строка на пару «статья × символ».

Поля `events.csv`: `event_id` (sha1 от code|symbol|event_type),
`symbol` (база без USDT), `event_type`, `announced_at_utc` (время
публикации), `effective_at_utc` (первое время с меткой UTC в тексте не
раньше публикации; пусто, если не нашлось), `updated_at_utc` (последняя
правка статьи), `sha256` (от заголовка и текста — меняется, если статью
правили), `article_code`, `title`.

Последние поля (`DELISTING_FIELDS`) заполняются только у
`futures_delisting`, у каждого символа свои — в одной статье сроки бывают
разные (`delisting_terms`): `no_open_at_utc` — с какого момента обычному
счёту нельзя открывать новые позиции, `settle_at_utc` — автоматический
расчёт и снятие, `leverage_change_at_utc` и плечо с лимитом позиции до и
после, если в статье есть таблица ступеней. Пусто — в тексте этого нет.
`effective_at_utc` остался прежним: одно время на статью.

`updated_at_utc` пуст не только у нетронутых статей: анонс о переносе
OMG (2024-12-14) дополнен более поздней датой, а `lastUpdateTime` у него
ноль. Пустое поле не доказывает, что текст не меняли.

Почему `updated_at_utc` важен: время вступления в силу берётся из
**текущей** версии текста. Если статью правили после публикации, оно
могло появиться или поменяться позже — бэктест такие события по якорю
`effective` по умолчанию пропускает (`event_backtest.py`).

Типы (`classify`): `spot_listing`, `futures_listing`, `spot_delisting`,
`futures_delisting`, `leverage_change` (плечо и ступени маржи),
`funding_change` (интервал, частота, потолок ставки). Спотовый листинг —
и «Binance Will List», и HODLer Airdrops / Launchpool / Megadrop. TradFi,
bStocks, индексные контракты, маржа, Earn, Alpha-удаления — вне счёта;
листинг фьючерса с акциями в тексте (`STOCK_MARKERS`) — тоже.

    docker run --rm --entrypoint python \\
      -v $PWD/data/events:/data/events \\
      -v $PWD/general:/opt/services/app/src \\
      -w /opt/services/app/src marketmaker-orderflow-general \\
      -m app.scripts.binance_announcements --fetch --start 2022-01-01
"""
import argparse
import asyncio
import csv
import hashlib
import html
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import httpx

LIST_URL = "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query"
DETAIL_URL = "https://www.binance.com/bapi/composite/v1/public/cms/article/detail/query"
CATALOGS = (48, 161, 49)
PAGE_SIZE = 50                      # 100 эндпоинт уже не отдаёт
CONCURRENCY = 2
PAUSE_SECONDS = 1.0
RETRIES = 6
BACKOFF_429_SECONDS = 30
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}

EVENT_FIELDS = [
    "event_id", "symbol", "event_type", "announced_at_utc", "effective_at_utc",
    "updated_at_utc", "sha256", "article_code", "title",
]
DELISTING_FIELDS = [
    "no_open_at_utc", "settle_at_utc", "leverage_change_at_utc",
    "max_leverage_before", "max_leverage_after",
    "position_limit_before", "position_limit_after",
]
EVENT_FIELDS += DELISTING_FIELDS
EVENT_TYPES = (
    "spot_listing", "futures_listing", "spot_delisting", "futures_delisting",
    "leverage_change", "funding_change",
)

EXCLUDED = re.compile(
    r"tradfi|bstocks|composite index|dividend|options|binance alpha will remove"
    r"|portfolio margin pro|copy trading|coin-m(?! and)|usdc-m",
    re.IGNORECASE,
)
RULES = [
    ("futures_delisting", re.compile(
        r"futures will delist|delist(?:ing of)? usdⓈ-m|will delist .*perpetual",
        re.IGNORECASE)),
    ("spot_delisting", re.compile(r"^binance will delist ", re.IGNORECASE)),
    ("futures_listing", re.compile(
        r"futures will launch .*perpetual|available on binance alpha and binance futures",
        re.IGNORECASE)),
    ("spot_listing", re.compile(
        r"^binance will list |^introducing .*\([A-Z0-9]{2,15}\) on binance"
        r" (?:hodler airdrops|launchpool|megadrop)", re.IGNORECASE)),
    ("funding_change", re.compile(
        r"funding rate (?:settlement )?(?:frequency|interval)|funding (?:interval|frequency)"
        r"|capped funding rate", re.IGNORECASE)),
    ("leverage_change", re.compile(r"leverage|margin tiers", re.IGNORECASE)),
]
# «Binance Will Delist ... on Margin» — это маржа, не спот.
SPOT_DELIST_EXCLUDED = re.compile(r"margin|futures|alpha|loans", re.IGNORECASE)
# Перпетуалы на акции без слова TradFi в заголовке узнаются по тексту.
STOCK_MARKERS = re.compile(r"\b(?:equity|equities|stocks?|quanto|nasdaq|nyse)\b",
                           re.IGNORECASE)
# Время вступления в силу ищется рядом с этими словами, иначе — первое
# время после публикации (у Launchpool первым идёт старт фарминга).
EFFECTIVE_KEYWORDS = {
    "spot_listing": re.compile(r"\blist|open trading", re.IGNORECASE),
    "futures_listing": re.compile(r"launch", re.IGNORECASE),
    "spot_delisting": re.compile(r"delist|cease", re.IGNORECASE),
    "futures_delisting": re.compile(r"delist|close|settle", re.IGNORECASE),
}
KEYWORD_WINDOW = 150
LEVERAGE_REQUIRED = re.compile(r"update|increase|decrease|adjust|change", re.IGNORECASE)

TICKER = r"[A-Z0-9]{2,15}"
NOT_TICKERS = {"UTC", "USDT", "USDC", "BUSD", "FDUSD", "TRY", "EUR", "BRL",
               "BNB", "USD", "ETF", "API", "VIP", "AND", "THE"}
DATETIME_PATTERNS = [
    # 2024-05-01 12:00 (UTC), 2024/05/01 at 12:00 UTC
    re.compile(r"(20\d\d)[-/.](\d\d)[-/.](\d\d)\s*(?:,|at)?\s*(\d{1,2}):(\d\d)"
               r"(?::\d\d)?\s*\(?UTC"),
    # 12:00 (UTC) on 2024-05-01
    re.compile(r"(\d{1,2}):(\d\d)(?::\d\d)?\s*\(?UTC\)?\s*(?:on\s+)?"
               r"(20\d\d)[-/.](\d\d)[-/.](\d\d)"),
]


# Куски статьи о делистинге фьючерса: расчёт, запрет новых позиций, плечо.
SETTLE_SECTION = re.compile(
    r"Binance Futures will (?:close all|conduct an automatic|(?:further )?postpone)"
    r".*?(?=will be (?:delisted|removed) after|delist th(?:is|ese) contract"
    r"|We will conduct|Please Note|$)", re.IGNORECASE)
# После «market makers» идут сроки для маркет-мейкеров, нам они не подходят;
# после «At 20…» — закрытие арбитражного бота Binance.
NO_OPEN_SECTION = re.compile(
    r"not (?:be )?(?:allowed|able) to (?:open|place) new .*?"
    r"(?=market makers|In order to protect|During the final hour"
    r"|At 20\d\d|$)", re.IGNORECASE)
LEVERAGE_SECTION = re.compile(
    r"(?:will adjust|has adjusted) the leverage and margin tiers"
    r".*?(?=Existing positions|$)", re.IGNORECASE)
STAMP = re.compile(r"(20\d\d-\d\d-\d\d) (\d\d:\d\d)(?: ?\(UTC\))?( ?:)?")
TIER_HEADER = "Previous Leverage and Margin Tiers"
TIER_CELL = re.compile(
    r"\bNA\b|(?:\d+ - )?(\d+)x [\d,]+ < Position ≤ ([\d,]+) [\d.]+%")


def classify(title: str) -> str | None:
    if EXCLUDED.search(title):
        return None

    for event_type, rule in RULES:
        if not rule.search(title):
            continue

        if event_type == "spot_delisting" and SPOT_DELIST_EXCLUDED.search(title):
            return None

        if event_type == "leverage_change" and (
            not LEVERAGE_REQUIRED.search(title) or re.search("launch", title, re.I)
        ):
            return None

        return event_type

    return None


def body_text(body: str) -> str:
    """Текст из JSON-дерева тела статьи (узлы `text`)."""
    try:
        tree = json.loads(body)
    except (TypeError, ValueError):
        return html.unescape(re.sub(r"<[^>]+>", " ", body or ""))

    parts: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("node") == "text":
                parts.append(node.get("text", ""))

            for child in node.get("child", []) or []:
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(tree)
    return re.sub(r"\s+", " ", html.unescape(" ".join(parts))).strip()


def split_tickers(chunk: str) -> list[str]:
    return [t for t in re.split(r"\s*(?:,|&|\band\b)\s*", chunk.strip())
            if re.fullmatch(TICKER, t)]


def base_symbol(token: str) -> str | None:
    """`PEPEUSDT` → `PEPE`, `PEPE` → `PEPE`; не-USDT — None."""
    if token.endswith("USDT"):
        token = token[:-4]
    elif re.search(r"(USDC|BUSD|FDUSD)$", token):
        return None

    if not re.fullmatch(TICKER, token) or token in NOT_TICKERS or token.isdigit():
        return None

    return token


def symbols_from(title: str, text: str, event_type: str) -> list[str]:
    found: list[str] = []
    found += re.findall(rf"\b({TICKER}USDT)\b", title)
    found += re.findall(rf"\(({TICKER})\)", title)

    for pattern in (rf"USDⓈ-M(?:argined)?\s+((?:{TICKER}(?:\s*,\s*|\s*&\s*|\s+and\s+)?)+)"
                    r"\s+(?:TradFi\s+)?Perpetual",
                    rf"Will Delist\s+((?:{TICKER}(?:\s*,\s*|\s*&\s*|\s+and\s+)?)+)\s+on"):
        for chunk in re.findall(pattern, title):
            found += split_tickers(chunk)

    if not found and event_type in ("leverage_change", "funding_change",
                                    "futures_delisting", "futures_listing"):
        found = re.findall(rf"\b({TICKER}USDT)\b", text)

    out = []

    for token in found:
        base = base_symbol(token)

        if base and base not in out:
            out.append(base)

    return out


def effective_time(text: str, announced: datetime,
                   event_type: str | None = None) -> datetime | None:
    """Время с меткой UTC в тексте не раньше публикации.

    Сначала — первое, перед которым в `KEYWORD_WINDOW` символах стоит
    ключевое слово типа (`EFFECTIVE_KEYWORDS`), иначе — первое вообще.
    """
    hits = []

    for number, pattern in enumerate(DATETIME_PATTERNS):
        for match in pattern.finditer(text):
            g = match.groups()

            if number == 0:
                year, month, day, hour, minute = g
            else:
                hour, minute, year, month, day = g

            try:
                moment = datetime(int(year), int(month), int(day), int(hour),
                                  int(minute), tzinfo=timezone.utc)
            except ValueError:
                continue

            hits.append((match.start(), moment))

    floor = announced.replace(second=0, microsecond=0)
    hits = [(position, moment) for position, moment in sorted(hits) if moment >= floor]
    keyword = EFFECTIVE_KEYWORDS.get(event_type)

    if keyword is not None:
        for position, moment in hits:
            if keyword.search(text[max(0, position - KEYWORD_WINDOW):position]):
                return moment

    return hits[0][1] if hits else None


def mentions(chunk: str, symbol: str) -> bool:
    return re.search(rf"(?<![A-Z0-9]){symbol}(?:USDT)?(?![A-Z0-9])", chunk) is not None


def section_time(section: re.Match | None, symbol: str) -> datetime | None:
    """Время символа в куске статьи.

    Три записи: «время : список» построчно, «список at время, and список at
    время», «A and B at время1 and время2 respectively». Если время одно,
    оно относится ко всем. Не разобрали — None, а не чужое время.
    """
    if section is None:
        return None

    text = section.group(0)
    stamps = [(m.start(), m.end(), bool(m.group(3)),
               datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M")
               .replace(tzinfo=timezone.utc))
              for m in STAMP.finditer(text)]

    if not stamps:
        return None

    if len({s[3] for s in stamps}) == 1:
        return stamps[0][3]

    if "respectively" in text:
        order = re.findall(rf"\b({TICKER})USDT\b", text[:stamps[0][0]])

        if len(order) == len(stamps) and symbol in order:
            return stamps[order.index(symbol)][3]

        return None

    for i, (start, end, listed_after, moment) in enumerate(stamps):
        if listed_after:
            stop = stamps[i + 1][0] if i + 1 < len(stamps) else len(text)
            chunk = text[end:stop]
        else:
            chunk = text[stamps[i - 1][1] if i else 0:start]

        if mentions(chunk, symbol):
            return moment

    return None


def tier_limits(text: str, symbol: str) -> dict:
    """Наибольшее плечо и лимит позиции (USDT) до и после из таблицы символа."""
    parts = text.split(TIER_HEADER)

    for before, table in zip(parts, parts[1:]):
        # Название таблицы — хвост текста после последней ячейки прежней.
        heading = re.split(r"%|Tiers:", before)[-1]
        # Единственная таблица бывает без названия (REEF, 2025-01-15).
        unnamed = len(parts) == 2 and "USDT" not in heading

        if not unnamed and not mentions(heading, symbol):
            continue

        cells = list(TIER_CELL.finditer(table))
        out = {}

        for label, column in (("before", cells[0::2]), ("after", cells[1::2])):
            filled = [c for c in column if c.group(1)]

            if filled:
                # «11 - 20x» — диапазон, нужна верхняя граница.
                out[f"max_leverage_{label}"] = max(int(c.group(1)) for c in filled)
                out[f"position_limit_{label}"] = max(
                    int(c.group(2).replace(",", "")) for c in filled)

        return out

    return {}


def delisting_terms(text: str, symbol: str) -> dict:
    """`DELISTING_FIELDS` одного символа статьи `futures_delisting`."""
    leverage = LEVERAGE_SECTION.search(text)

    if leverage and not mentions(leverage.group(0), symbol):
        leverage = None                 # плечо меняют не всем символам статьи

    return {
        "no_open_at_utc": iso(section_time(NO_OPEN_SECTION.search(text), symbol)),
        "settle_at_utc": iso(section_time(SETTLE_SECTION.search(text), symbol)),
        "leverage_change_at_utc": iso(section_time(leverage, symbol)),
        **tier_limits(text, symbol),
    }


def from_ms(value) -> datetime:
    return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)


def iso(moment: datetime | None) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ") if moment else ""


def events_from_article(detail: dict, announced_ms: int) -> list[dict]:
    """Строки `events.csv` из детального ответа одной статьи."""
    title = detail.get("title", "")
    event_type = classify(title)

    if event_type is None:
        return []

    text = body_text(detail.get("body", ""))

    if event_type == "futures_listing" and STOCK_MARKERS.search(text):
        return []

    announced = from_ms(announced_ms)
    updated = from_ms(detail["lastUpdateTime"]) if detail.get("lastUpdateTime") else None
    digest = hashlib.sha256((title + "\n" + text).encode()).hexdigest()
    effective = effective_time(text, announced, event_type)
    code = detail.get("code", "")
    rows = []

    for symbol in symbols_from(title, text, event_type):
        rows.append({
            "event_id": hashlib.sha1(f"{code}|{symbol}|{event_type}".encode()).hexdigest()[:16],
            "symbol": symbol,
            "event_type": event_type,
            "announced_at_utc": iso(announced),
            "effective_at_utc": iso(effective),
            "updated_at_utc": iso(updated),
            "sha256": digest,
            "article_code": code,
            "title": title,
            **dict.fromkeys(DELISTING_FIELDS, ""),
            **(delisting_terms(text, symbol) if event_type == "futures_delisting" else {}),
        })

    return rows


async def get_json(client: httpx.AsyncClient, url: str, params: dict) -> dict:
    for attempt in range(1, RETRIES + 1):
        try:
            response = await client.get(url, params=params, headers=HEADERS, timeout=30)

            if response.status_code == 429:
                # Сайт режет частые запросы; ждём дольше обычного повтора.
                wait = float(response.headers.get("Retry-After") or BACKOFF_429_SECONDS)
                await asyncio.sleep(wait * attempt)
                continue

            response.raise_for_status()
            payload = response.json()

            if not payload.get("success", True) or payload.get("data") is None:
                raise ValueError(f"пустой ответ: {payload.get('message')}")

            return payload["data"]
        except Exception:
            if attempt == RETRIES:
                raise

            await asyncio.sleep(2 * attempt)

    raise RuntimeError(f"{url}: лимит запросов не отпустил за {RETRIES} попыток")


async def fetch_lists(client, root: Path, start: str) -> list[dict]:
    """Заголовки каталогов не старше `start`: code, title, releaseDate, catalog.

    Страницы идут от новых к старым — листаем, пока не перешли `start`.
    """
    begin_ms = int(datetime.fromisoformat(start).replace(tzinfo=timezone.utc).timestamp() * 1000)
    articles = []

    for catalog in CATALOGS:
        rows, page = [], 1

        while True:
            data = await get_json(client, LIST_URL, {
                "type": 1, "catalogId": catalog, "pageNo": page, "pageSize": PAGE_SIZE,
            })
            batch = data["catalogs"][0]["articles"]
            rows += [{"code": a["code"], "title": a["title"],
                      "releaseDate": a["releaseDate"], "catalog": catalog}
                     for a in batch]

            if len(batch) < PAGE_SIZE or min(a["releaseDate"] for a in batch) < begin_ms:
                break

            page += 1
            await asyncio.sleep(PAUSE_SECONDS)

        (root / "lists").mkdir(parents=True, exist_ok=True)
        (root / "lists" / f"{catalog}.json").write_text(json.dumps(rows))
        print(f"каталог {catalog}: {len(rows)} статей", flush=True)
        articles += rows

    return articles


def cached_lists(root: Path) -> list[dict]:
    rows = []

    for path in sorted((root / "lists").glob("*.json")):
        rows += json.loads(path.read_text())

    return rows


async def fetch_details(client, root: Path, wanted: list[dict]) -> None:
    folder = root / "articles"
    folder.mkdir(parents=True, exist_ok=True)
    missing = [a for a in wanted if not (folder / f"{a['code']}.json").exists()]
    print(f"статей к разбору {len(wanted)}, докачать {len(missing)}", flush=True)
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(article):
        async with gate:
            data = await get_json(client, DETAIL_URL, {"articleCode": article["code"]})
            (folder / f"{article['code']}.json").write_text(json.dumps(data))
            await asyncio.sleep(PAUSE_SECONDS)

    for start in range(0, len(missing), 200):
        await asyncio.gather(*(one(a) for a in missing[start:start + 200]))
        print(f"  {min(start + 200, len(missing))}/{len(missing)}", flush=True)


def select(articles: list[dict], start: str, end: str | None,
           limit: int | None) -> list[dict]:
    """Статьи нужных типов в окне дат, свежие первыми, без повторов."""
    begin = datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
    stop = datetime.fromisoformat(end).replace(tzinfo=timezone.utc) if end else None
    seen, out = set(), []

    for article in sorted(articles, key=lambda a: -a["releaseDate"]):
        moment = from_ms(article["releaseDate"])

        if article["code"] in seen or moment < begin or (stop and moment >= stop):
            continue

        if classify(article["title"]) is None:
            continue

        seen.add(article["code"])
        out.append(article)

    return out[:limit] if limit else out


def build_events(root: Path, articles: list[dict]) -> list[dict]:
    rows = []

    for article in articles:
        path = root / "articles" / f"{article['code']}.json"

        if path.exists():
            rows += events_from_article(json.loads(path.read_text()),
                                        article["releaseDate"])

    rows.sort(key=lambda r: (r["announced_at_utc"], r["symbol"]))
    return rows


def write_events(path: Path, rows: list[dict]) -> None:
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=EVENT_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def read_events(path: Path) -> list[dict]:
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


async def run(root: Path, fetch: bool, start: str, end: str | None,
              limit: int | None) -> list[dict]:
    async with httpx.AsyncClient(limits=httpx.Limits(max_connections=CONCURRENCY)) as client:
        articles = await fetch_lists(client, root, start) if fetch else cached_lists(root)
        wanted = select(articles, start, end, limit)

        if fetch:
            await fetch_details(client, root, wanted)

    return build_events(root, wanted)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default="/data/events", help="каталог кэша")
    parser.add_argument("--fetch", action="store_true",
                        help="перекачать списки и докачать новые статьи")
    parser.add_argument("--start", default="2022-01-01")
    parser.add_argument("--end", default=None)
    parser.add_argument("--limit", type=int, default=None,
                        help="не больше N статей, свежие первыми")
    args = parser.parse_args()
    root = Path(args.root)
    root.mkdir(parents=True, exist_ok=True)
    rows = asyncio.run(run(root, args.fetch, args.start, args.end, args.limit))
    write_events(root / "events.csv", rows)
    counts: dict[str, int] = {}

    for row in rows:
        counts[row["event_type"]] = counts.get(row["event_type"], 0) + 1

    with_effective = sum(bool(r["effective_at_utc"]) for r in rows)
    print(f"событий {len(rows)}, с временем вступления {with_effective}: {counts}")


if __name__ == "__main__":
    main()
