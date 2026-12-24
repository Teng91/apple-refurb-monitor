#!/usr/bin/env python3
"""Monitor Apple Taiwan's refurbished store and notify changes via Telegram."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import Request, urlopen


BASE_URL = "https://www.apple.com"
REFURB_PATH = "/tw/shop/refurbished"
# Categories are read from the refurbished landing page every run, so new ones are picked up
# and removed ones drop out. These are used when the landing page cannot be read, and as the
# categories a new installation must be able to read before its baseline is saved.
DEFAULT_CATEGORIES = ("mac", "ipad", "homepod", "appletv", "accessories")
# Links on the landing page that are not product categories
NON_CATEGORY_PAGES = frozenset({"about"})
CATEGORY_LINK = re.compile(r'href="' + REFURB_PATH + r'/([a-z0-9-]+)"')
BOOTSTRAP_MARKER = "window.REFURB_GRID_BOOTSTRAP = "
USER_AGENT = "AppleRefurbMonitor"
# Taiwan has no daylight saving time: a fixed UTC+8 avoids needing the tzdata package on Windows
TAIPEI = timezone(timedelta(hours=8), "Asia/Taipei")
# Apple's servers do not always agree: one may leave out a product, or answer with an empty page,
# while another still lists it. Re-read a category this often before reporting anything as removed.
MISSING_PRODUCT_REREADS = 2
MISSING_PRODUCT_REREAD_SECONDS = 20
# A category with at least this many products never sold out all at once (the most that ever
# disappeared in one run is 7), so when it is suddenly empty the page is wrong, not the stock.
SUDDENLY_EMPTY_MIN_PRODUCTS = 10
# Telegram's 429 answer says how long to wait; never wait longer than this per attempt.
TELEGRAM_MAX_RETRY_SECONDS = 30
TELEGRAM_TOKEN = re.compile(r"[A-Za-z0-9_:-]+")

Product = dict[str, Any]
Products = dict[str, Product]
Notifier = Callable[[str], None]
CategoryFetcher = Callable[[str], "CategoryPage | None"]
Logger = Callable[[str], None]
CategoryDiscoverer = Callable[[], "tuple[str, ...]"]


# --------------------------------------------------------------------------- settings


def env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes"}


@dataclass(frozen=True)
class TelegramConfig:
    token: str = ""
    chat_id: str = ""

    @classmethod
    def from_env(cls) -> "TelegramConfig":
        return cls(os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), os.getenv("TELEGRAM_CHAT_ID", "").strip())


@dataclass(frozen=True)
class Settings:
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    state_file: Path = Path("data/state.json")
    health_check: bool = False
    # Print Telegram messages instead of sending them and leave the state file untouched
    dry_run: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            telegram=TelegramConfig.from_env(),
            state_file=Path(os.getenv("STATE_FILE", "data/state.json")),
            health_check=env_flag("HEALTH_CHECK"),
            dry_run=env_flag("DRY_RUN"),
        )


# --------------------------------------------------------------------------- Apple store


class PageNotFound(RuntimeError):
    """The page answered 404: retrying will not help."""


class NoProductGrid(ValueError):
    """The page has no product data at all: a changed format, or not a category page."""


@dataclass(frozen=True)
class CategoryPage:
    products: Products
    # Tiles that could not be parsed: how many, and the SKUs of those that at least had one
    skipped: int = 0
    skipped_skus: tuple[str, ...] = ()


def fetch(url: str, attempts: int = 3) -> str:
    error: Exception | None = None
    for attempt in range(attempts):
        try:
            request = Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "zh-TW,zh;q=0.9"})
            with urlopen(request, timeout=30) as response:
                return response.read().decode("utf-8")
        except HTTPError as exc:
            exc.close()  # release the error response's connection
            if exc.code == 404:
                raise PageNotFound(f"找不到頁面 {url}") from exc
            error = exc
        # OSError covers URLError, timeouts and connection resets; HTTPException covers
        # a response cut off half-way (IncompleteRead) and other protocol hiccups.
        except (OSError, HTTPException) as exc:
            error = exc
        if attempt + 1 < attempts:
            time.sleep(2**attempt)
    raise RuntimeError(f"無法讀取 {url}: {error!r}")


def parse_bootstrap(page: str) -> dict[str, Any]:
    start = page.find(BOOTSTRAP_MARKER)
    if start < 0:
        raise NoProductGrid("找不到 REFURB_GRID_BOOTSTRAP，Apple 頁面結構可能已變更")
    start += len(BOOTSTRAP_MARKER)
    payload, _ = json.JSONDecoder().raw_decode(page[start:].lstrip())
    if not isinstance(payload, dict):
        raise ValueError("Apple 商品資料格式不符")
    # An empty category has "tiles": null; without the key at all the format has changed
    if "tiles" not in payload or not isinstance(payload["tiles"], (list, type(None))):
        raise ValueError("Apple 商品資料的 tiles 缺少或格式不符，Apple 頁面結構可能已變更")
    return payload


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def tile_sku(tile: Any) -> str:
    return str(_as_dict(tile).get("partNumber") or "").strip().upper()


def parse_tile(tile: Any, category: str) -> Product | None:
    """One product, or None when the tile is missing a field we need."""
    tile = _as_dict(tile)
    sku = tile_sku(tile)
    title = " ".join(str(tile.get("title") or "").split())
    raw_price = _as_dict(_as_dict(tile.get("price")).get("currentPrice")).get("raw_amount")
    path = str(tile.get("productDetailsUrl") or "").split("?", 1)[0]
    try:
        price = int(float(raw_price))
    except (TypeError, ValueError, OverflowError):  # OverflowError: an infinite price
        return None
    if not sku or not title or not path:
        return None
    return {"sku": sku, "title": title, "price": price, "url": urljoin(BASE_URL, path), "category": category}


def parse_category_page(page: str, category: str) -> CategoryPage:
    tiles = parse_bootstrap(page)["tiles"] or []
    products: Products = {}
    broken: list[Any] = []
    for tile in tiles:
        product = parse_tile(tile, category)
        if product is None:
            broken.append(tile)
        else:
            products[product["sku"]] = product
    if tiles and not products:
        # Every single tile broken means Apple changed the format, not that the category is empty
        raise ValueError(f"{len(tiles)} 個商品都無法解析，Apple 頁面結構可能已變更")
    return CategoryPage(products, len(broken), tuple(sku for sku in map(tile_sku, broken) if sku))


def parse_categories(page: str) -> tuple[str, ...]:
    """Category slugs linked from the refurbished landing page, in page order."""
    found = CATEGORY_LINK.findall(page)
    return tuple(dict.fromkeys(slug for slug in found if slug not in NON_CATEGORY_PAGES))


def discover_categories() -> tuple[str, ...]:
    return parse_categories(fetch(BASE_URL + REFURB_PATH))


def categories_to_check(
    previous: Products | None, discover: CategoryDiscoverer, log: Logger = print
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Every category on the landing page, plus the ones that still had products last run.

    The previous run's categories are always re-checked, so a link briefly missing from the
    landing page never reports its products as removed; a category Apple really removed answers
    404, its products are reported as removed once, and it is no longer checked after that.
    """
    problems: list[str] = []
    try:
        discovered = discover()
    except Exception as exc:
        discovered = ()
        problems.append(f"讀不到整修品首頁，改用預設分類（{str(exc)[:200]}）")
    else:
        if not discovered:
            problems.append("整修品首頁找不到任何分類連結，Apple 頁面結構可能已變更，改用預設分類")
    known = discovered or DEFAULT_CATEGORIES
    from_previous = (p.get("category") for p in (previous or {}).values())
    categories = tuple(dict.fromkeys([*known, *(c for c in from_previous if isinstance(c, str) and c)]))
    log(f"檢查分類：{', '.join(categories)}")
    return categories, tuple(problems)


def fetch_category(category: str) -> CategoryPage | None:
    """One category page, or None when Apple has no page for it (404)."""
    try:
        # Apple caches a page for two minutes per address. The unused parameter gets past that:
        # without it, re-reading a category would only return the same copy again.
        page = fetch(f"{BASE_URL}{REFURB_PATH}/{category}?t={time.time_ns()}")
    except PageNotFound:
        return None
    return parse_category_page(page, category)


def merge_reads(first: CategoryPage | None, second: CategoryPage | None) -> CategoryPage | None:
    """Everything either read listed; the second one wins where both have the same product."""
    if first is None or second is None:
        return first or second
    return CategoryPage(
        {**first.products, **second.products},
        max(first.skipped, second.skipped),
        tuple(dict.fromkeys([*first.skipped_skus, *second.skipped_skus])),
    )


def read_category(
    category: str, expected: set[str], fetcher: CategoryFetcher, log: Logger = print
) -> tuple[CategoryPage | None, set[str]]:
    """Read a category, and again while any of the expected SKUs is missing from it.

    A product only counts as gone when none of the reads lists it. If a re-read fails, what was
    read before it still counts, and the SKUs it should have confirmed as gone are returned too.
    """
    page = fetcher(category)
    for _ in range(MISSING_PRODUCT_REREADS):
        missing = expected - ({*page.products, *page.skipped_skus} if page else set())
        if not missing:
            break
        log(f"{category}: 上次的 {len(missing)} 項商品不見了，{MISSING_PRODUCT_REREAD_SECONDS} 秒後重新讀取確認")
        time.sleep(MISSING_PRODUCT_REREAD_SECONDS)
        try:
            page = merge_reads(page, fetcher(category))
        except Exception as exc:
            log(f"{category}: 重新讀取失敗（{str(exc)[:200]}）")
            return page, missing
    return page, set()


@dataclass(frozen=True)
class CollectResult:
    products: Products
    problems: tuple[str, ...] = ()
    # Categories that could not be read; their products are the previous run's
    failed: tuple[str, ...] = ()


def collect(
    categories: tuple[str, ...],
    previous: Products | None = None,
    fetcher: CategoryFetcher = fetch_category,
    log: Logger = print,
) -> CollectResult:
    """Read every category; problems on Apple's side never fail the run.

    - Apple removed the page (404): the category counts as empty, e.g. AirPods in November 2026.
    - Any other error (network, page format): its products from the previous run are kept,
      so nothing is reported as removed or added because of it.
    - A category that had many products suddenly has none (empty page or 404): kept as well. The
      check for the whole store below does not cover this, as nearly all products are Macs.
    - A listed product whose data is incomplete (e.g. no price): kept from the previous run too.
    - A page without product data that is not a known category and never had products: probably
      an information page linked from the landing page, so it does not count as failed.
    - Not a single product found anywhere: almost certainly an Apple outage, not a sell-out,
      so the previous run's products are kept as they are.
    Problems are returned for the daily Health notice instead of being raised.
    """
    previous = previous or {}
    fresh: Products = {}
    kept: Products = {}  # previous run's products of categories or tiles that could not be read
    problems: list[str] = []
    failed: list[str] = []
    for category in categories:
        old_products = {sku: p for sku, p in previous.items() if p.get("category") == category}
        try:
            # Products already read under another category this run are not missing
            page, unconfirmed = read_category(category, old_products.keys() - fresh.keys(), fetcher, log)
        except Exception as exc:
            if isinstance(exc, NoProductGrid) and not old_products and category not in DEFAULT_CATEGORIES:
                problems.append(f"{category}：頁面沒有商品資料，可能不是商品分類，已略過")
                continue
            problems.append(f"{category}：讀取失敗，沿用上次的 {len(old_products)} 項商品（{str(exc)[:200]}）")
            failed.append(category)
            kept.update(old_products)
            continue
        if unconfirmed:
            problems.append(f"{category}：重新讀取失敗，{len(unconfirmed)} 項不見的商品先沿用上次資料，下次再確認")
            kept.update({sku: old_products[sku] for sku in unconfirmed})
        elif not (page and page.products):
            vanished = {sku: p for sku, p in old_products.items() if sku not in fresh}
            if len(vanished) >= SUDDENLY_EMPTY_MIN_PRODUCTS:
                problems.append(f"{category}：{len(vanished)} 項商品一次全部消失，可能是 Apple 網站異常，沿用上次資料")
                kept.update(vanished)
                continue
        if page is None:
            log(f"{category}: Apple 沒有這個分類的頁面（404），當作 0 項")
            continue
        log(f"{category}: {len(page.products)} 項")
        if page.skipped:
            problems.append(f"{category}：{page.skipped} 個商品資料不完整，已略過（上次有的沿用上次資料）")
            kept.update({sku: previous[sku] for sku in page.skipped_skus if sku in previous})
        # Apple lists some products in two categories (e.g. a HomePod accessory under both
        # homepod and accessories). Keyed by SKU it is still one product, notified once; its
        # stored category is the first one read, so the landing page's order decides it.
        for sku, product in page.products.items():
            fresh.setdefault(sku, product)
    if not fresh and previous:
        problems.append("所有分類都讀不到商品，可能是 Apple 網站暫時異常，這次沿用上次的資料、不通知變化")
        return CollectResult(dict(previous), tuple(problems), tuple(categories))
    # What was read this run always wins over what was kept from the previous run
    return CollectResult({**kept, **fresh}, tuple(problems), tuple(failed))


# --------------------------------------------------------------------------- state


def _is_product(value: Any) -> bool:
    """Whether a stored product has the fields comparing and notifying cannot do without."""
    product = _as_dict(value)
    return isinstance(product.get("price"), int) and all(isinstance(product.get(k), str) for k in ("title", "url"))


def load_state(path: Path) -> Products | None:
    if not path.exists():
        return None

    def damaged(reason: str) -> ValueError:
        return ValueError(f"商品快照 {path} 損壞（{reason}）。請刪掉這個檔案，再手動執行一次重新建立基準資料")

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:  # not JSON, or not even UTF-8 text
        raise damaged(f"不是有效的 JSON：{exc}") from exc
    products = _as_dict(data).get("products")
    if not isinstance(products, dict):
        raise damaged("缺少商品清單")
    broken = [sku for sku, product in products.items() if not _is_product(product)]
    if broken:
        raise damaged(f"{len(broken)} 項商品資料不完整，例如 {broken[0]}")
    return products


def save_state(path: Path, products: Products) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "product_count": len(products),
        "products": dict(sorted(products.items())),
    }
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- changes and messages


@dataclass(frozen=True)
class Change:
    kind: str
    product: Product
    old_price: int | None = None


def compare(old: Products, new: Products) -> list[Change]:
    changes: list[Change] = []
    for sku in sorted(new.keys() - old.keys()):
        changes.append(Change("added", new[sku]))
    for sku in sorted(old.keys() & new.keys()):
        before, after = old[sku]["price"], new[sku]["price"]
        if before != after:
            changes.append(Change("decreased" if after < before else "increased", new[sku], before))
    for sku in sorted(old.keys() - new.keys()):
        changes.append(Change("removed", old[sku]))
    return changes


def format_change(change: Change) -> str:
    product = change.product
    price = product["price"]
    if change.kind == "removed":
        price_line = f"原價 NT${price:,}"
    elif change.kind in {"decreased", "increased"}:
        price_line = f"NT${change.old_price:,} → NT${price:,}"
    else:
        price_line = f"NT${price:,}"
    return f"{product['title']}\n{price_line}\n{product['url']}"


def chunks(changes: list[Change], limit: int = 3900) -> list[str]:
    groups = (
        ("added", "🆕 新上架"),
        ("removed", "❌ 已下架"),
        ("decreased", "📉 降價"),
        ("increased", "📈 漲價"),
    )
    grouped = {kind: [change for change in changes if change.kind == kind] for kind, _ in groups}
    counts = "｜".join(f"{label} {len(grouped[kind])}" for kind, label in groups)
    header = f"🍎 Apple 台灣整修品更新\n{counts}\n\n"

    result: list[str] = []
    current = header
    for kind, label in groups:
        if not grouped[kind]:
            continue
        section_heading = f"{label}（{len(grouped[kind])}）\n"
        for index, change in enumerate(grouped[kind]):
            addition = (section_heading if index == 0 else "") + format_change(change) + "\n\n"
            # Never split off a message that only has the header: a single oversized
            # change (unusual, titles and URLs are short) is kept whole instead.
            if len(current) + len(addition) > limit and current != header:
                result.append(current.rstrip())
                current = f"🍎 Apple 台灣整修品更新（續）\n{counts}\n\n{section_heading}"
                addition = format_change(change) + "\n\n"
            current += addition
    if current != header:
        result.append(current.rstrip())
    return result


def health_message(
    checked_at: datetime, product_count: int | None, problems: tuple[str, ...] | list[str] = ()
) -> str:
    """The daily notice; product_count is None while there is no baseline to compare with yet."""
    if problems:
        status = "本次商品檢查完成，但有分類需要留意："
        status += "".join(f"\n⚠️ {problem}" for problem in problems)
    else:
        status = "本次商品檢查成功"
    tracked = "尚未開始（基準資料還沒建立）" if product_count is None else f"{product_count} 項商品"
    return (
        "💚 Apple 整修品監控 Health\n"
        f"{status}\n"
        f"檢查時間：{checked_at.astimezone(TAIPEI):%Y-%m-%d %H:%M:%S}（台北）\n"
        f"目前追蹤：{tracked}\n"
        "商品有異動時會另外通知。"
    )


# --------------------------------------------------------------------------- Telegram


def _telegram_error(exc: HTTPError) -> tuple[str, Any]:
    """Telegram's own explanation (e.g. "Bad Request: chat not found") and its retry_after."""
    try:
        with exc:
            body = json.loads(exc.read().decode("utf-8"))
    except Exception:
        return str(exc.reason or ""), None
    retry_after = _as_dict(_as_dict(body).get("parameters")).get("retry_after")
    return str(_as_dict(body).get("description") or exc.reason), retry_after


def telegram_send(text: str, config: TelegramConfig, attempts: int = 3) -> None:
    if not config.token or not config.chat_id:
        raise RuntimeError("缺少 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID")
    if not TELEGRAM_TOKEN.fullmatch(config.token):
        # Checked here because urlopen's own error would print the URL, token included
        raise RuntimeError("TELEGRAM_BOT_TOKEN 格式不對（中間有空白或其他多餘的字元），請重新貼上")
    endpoint = f"https://api.telegram.org/bot{config.token}/sendMessage"
    body = json.dumps({"chat_id": config.chat_id, "text": text, "disable_web_page_preview": True}).encode()
    error = ""
    for attempt in range(attempts):
        wait: float = 2**attempt
        try:
            request = Request(endpoint, data=body, headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(request, timeout=30) as response:
                result = json.loads(response.read().decode("utf-8"))
            if not isinstance(result, dict):
                raise ValueError("回應格式不符")
            if result.get("ok"):
                return
            raise RuntimeError(f"Telegram 傳送失敗: {result.get('description', result)}")
        except HTTPError as exc:
            description, retry_after = _telegram_error(exc)
            error = f"Telegram 傳送失敗（HTTP {exc.code}）：{description}"
            # 4xx other than 429 (wrong chat id, bot blocked, bad token) will not fix itself
            if exc.code != 429 and exc.code < 500:
                raise RuntimeError(error) from None
            if isinstance(retry_after, (int, float)) and retry_after > 0:
                wait = min(float(retry_after), TELEGRAM_MAX_RETRY_SECONDS)
        # ValueError: the answer is not Telegram's JSON, e.g. an error page from a proxy
        except (OSError, HTTPException, ValueError) as exc:
            error = f"Telegram 傳送失敗: {exc!r}"
        if attempt + 1 < attempts:
            time.sleep(wait)
    raise RuntimeError(error)


def make_notifier(config: TelegramConfig, dry_run: bool) -> Notifier:
    if dry_run:
        return lambda text: print(f"[DRY RUN Telegram]\n{text}")
    return lambda text: telegram_send(text, config)


# --------------------------------------------------------------------------- run


def report_failure(message: str, notify: Notifier) -> int:
    print(f"錯誤: {message}", file=sys.stderr)
    try:
        notify(f"⚠️ Apple 整修品監控執行失敗\n{message[:3500]}")
    except Exception as notify_exc:
        print(f"錯誤通知也傳送失敗: {notify_exc}", file=sys.stderr)
    return 1


def run(
    settings: Settings,
    notify: Notifier,
    fetcher: CategoryFetcher = fetch_category,
    discover: CategoryDiscoverer = discover_categories,
) -> int:
    def persist(products: Products) -> None:
        if settings.dry_run:
            print(f"[DRY RUN] 不寫入 {settings.state_file}")
        else:
            save_state(settings.state_file, products)

    previous = load_state(settings.state_file)
    categories, discovery_problems = categories_to_check(previous, discover)
    result = collect(categories, previous, fetcher)
    problems = [*discovery_problems, *result.problems]
    current = result.products
    messages: list[str] = []
    no_baseline = previous is None and (result.failed or not current)

    if no_baseline:
        # A baseline without these categories would report all their products as new next time
        problems.append("第一次建立基準資料時有分類讀取失敗或讀不到商品，這次先不建立，下次執行會再試")
    elif previous is None:
        persist(current)
        print(f"建立基準資料，共 {len(current)} 項")
        messages.append(f"✅ Apple 整修品監控已啟動\n目前追蹤 {len(current)} 項商品。")
    else:
        changes = compare(previous, current)
        if current != previous:
            # Also when nothing is worth a message, e.g. a product moved to another category: a
            # stale category makes every later run re-read the old one and may report a false removal.
            persist(current)
        messages.extend(chunks(changes))
        print(f"{len(changes)} 項變化，目前追蹤 {len(current)} 項商品")

    for problem in problems:
        # GitHub Actions shows ::warning:: lines as yellow annotations on a green run
        print(f"::warning::{problem}")
    if settings.health_check:
        # Daily health notice (Apps Script dispatches it around midnight Taipei time).
        # It proves the whole chain still works; problems on Apple's side, which never fail
        # the run, are listed here once a day instead of in an error message every run.
        # Sent first: if it failed after the changes were sent, they would all be sent again.
        tracked = None if no_baseline else len(current)
        messages.insert(0, health_message(datetime.now(timezone.utc), tracked, problems))
    # The snapshot is written before sending: if any message fails, the run fails, the workflow
    # does not commit the snapshot, and the next run sends the changes again (repeat, never lose).
    for message in messages:
        notify(message)
    if messages:
        print(f"已傳送 {len(messages)} 則通知")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--report-failure"]:
        # Used by the workflow when a later step (pushing the snapshot) fails
        notify = make_notifier(TelegramConfig.from_env(), env_flag("DRY_RUN"))
        return report_failure(" ".join(argv[1:]) or "未知錯誤", notify)
    settings = Settings.from_env()
    notify = make_notifier(settings.telegram, settings.dry_run)
    try:
        return run(settings, notify)
    except Exception as exc:
        return report_failure(str(exc), notify)


if __name__ == "__main__":
    raise SystemExit(main())
