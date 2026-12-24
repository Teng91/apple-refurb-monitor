import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from apple_refurb_monitor import (
    BOOTSTRAP_MARKER,
    DEFAULT_CATEGORIES,
    SUDDENLY_EMPTY_MIN_PRODUCTS,
    Change,
    PageNotFound,
    Settings,
    TelegramConfig,
    chunks,
    collect,
    compare,
    discover_categories,
    fetch,
    fetch_category,
    health_message,
    load_state,
    categories_to_check,
    main,
    parse_categories,
    parse_category_page,
    run,
    save_state,
    telegram_send,
)


def page_with(tiles):
    return f"<html><script>{BOOTSTRAP_MARKER}{json.dumps({'tiles': tiles})};</script></html>"


def tile(sku="FTESTTA/A", title="MacBook Pro (整修品)", price="39900.00"):
    return {
        "partNumber": sku,
        "title": title,
        "productDetailsUrl": "/tw/shop/product/ftestta/a/test?fnode=abc",
        "price": {"currentPrice": {"raw_amount": price}},
    }


def product(sku="FTESTTA/A", title="MacBook Pro (整修品)", price=39900, category="mac"):
    # Same URL as tile(), so product() equals what is parsed from tile()
    url = "https://www.apple.com/tw/shop/product/ftestta/a/test"
    return {"sku": sku, "title": title, "price": price, "url": url, "category": category}


def fake_fetcher(pages_by_category, calls=None):
    """Category fetcher reading pages in order, repeating the last one.

    An Exception instance is raised, None means 404.
    """

    def fetch_category(category):
        if calls is not None:
            calls.append(category)
        pages = pages_by_category[category]
        page = pages.pop(0) if len(pages) > 1 else pages[0]
        if isinstance(page, Exception):
            raise page
        return None if page is None else parse_category_page(page, category)

    return fetch_category


def http_error(code, body=b"", url="https://example.com"):
    return HTTPError(url, code, "Error", None, io.BytesIO(body))


def response(payload):
    mock = MagicMock()
    mock.__enter__.return_value.read.return_value = json.dumps(payload).encode()
    return mock


class ParseTests(unittest.TestCase):
    def test_parse_category_page(self):
        products = parse_category_page(page_with([tile()]), "mac").products
        self.assertEqual(products["FTESTTA/A"]["price"], 39900)
        self.assertEqual(products["FTESTTA/A"]["url"], "https://www.apple.com/tw/shop/product/ftestta/a/test")

    def test_legitimate_empty_category(self):
        empty_page = f"<script>{BOOTSTRAP_MARKER}{json.dumps({'tiles': None})};</script>"
        self.assertEqual(parse_category_page(empty_page, "airpods").products, {})

    def test_missing_or_odd_tiles_is_a_format_change_not_an_empty_category(self):
        for payload in ({"items": []}, {"tiles": {}}):
            with self.assertRaises(ValueError):
                parse_category_page(f"<script>{BOOTSTRAP_MARKER}{json.dumps(payload)};</script>", "mac")

    def test_one_malformed_tile_is_skipped_not_the_whole_category(self):
        broken = {"partNumber": "BAD", "title": "Broken", "productDetailsUrl": "/x", "price": None}
        page = parse_category_page(page_with([tile(), broken, "not a dict"]), "mac")
        self.assertEqual(set(page.products), {"FTESTTA/A"})
        self.assertEqual((page.skipped, page.skipped_skus), (2, ("BAD",)))

    def test_infinite_price_skips_only_that_product(self):
        page = parse_category_page(page_with([tile(), tile(sku="BAD", price="1e999")]), "mac")
        self.assertEqual((set(page.products), page.skipped_skus), ({"FTESTTA/A"}, ("BAD",)))

    def test_every_tile_malformed_is_a_format_change(self):
        with self.assertRaises(ValueError):
            parse_category_page(page_with([tile(price="n/a")]), "mac")


class CategoryTests(unittest.TestCase):
    landing = (
        '<a href="/tw/shop/refurbished/mac">Mac</a><a href="/tw/shop/refurbished/ipad">iPad</a>'
        '<a href="/tw/shop/refurbished/mac">Mac</a><a href="/tw/shop/refurbished/about">關於</a>'
        '<a href="/tw/shop/refurbished/vision-pro">Vision Pro</a><a href="/tw/shop/bag">購物袋</a>'
    )

    def test_parse_categories_keeps_page_order_without_duplicates_or_non_category_pages(self):
        self.assertEqual(parse_categories(self.landing), ("mac", "ipad", "vision-pro"))

    def test_categories_from_landing_page_plus_previous_run(self):
        previous = {"OLD": product("OLD", "AirPods", 1, "airpods"), "M": product("M", category="mac")}
        categories, problems = categories_to_check(previous, lambda: ("mac", "ipad"), log=lambda _: None)
        self.assertEqual(categories, ("mac", "ipad", "airpods"))
        self.assertEqual(problems, ())

    def test_unreadable_landing_page_falls_back_to_defaults_without_failing(self):
        def broken():
            raise RuntimeError("無法讀取首頁")

        for discover in (broken, lambda: ()):
            categories, problems = categories_to_check(None, discover, log=lambda _: None)
            self.assertEqual(categories, DEFAULT_CATEGORIES)
            self.assertEqual(len(problems), 1)
            self.assertIn("改用預設分類", problems[0])


class StorePageTests(unittest.TestCase):
    def test_fetch_category_reads_the_category_page(self):
        with patch("apple_refurb_monitor.fetch", return_value=page_with([tile()])) as fetch_page:
            page = fetch_category("mac")
            fetch_category("mac")
        self.assertEqual(page.products["FTESTTA/A"]["category"], "mac")
        first, second = (call.args[0] for call in fetch_page.call_args_list)
        self.assertTrue(first.startswith("https://www.apple.com/tw/shop/refurbished/mac?"))
        self.assertNotEqual(first, second)  # the same address would return Apple's cached copy

    def test_fetch_category_is_none_only_when_the_page_does_not_exist(self):
        with patch("apple_refurb_monitor.fetch", side_effect=PageNotFound("404")):
            self.assertIsNone(fetch_category("airpods"))
        with patch("apple_refurb_monitor.fetch", side_effect=RuntimeError("down")), self.assertRaises(RuntimeError):
            fetch_category("mac")

    def test_discover_categories_reads_the_landing_page(self):
        with patch("apple_refurb_monitor.fetch", return_value=CategoryTests.landing) as fetch_page:
            self.assertEqual(discover_categories(), ("mac", "ipad", "vision-pro"))
        fetch_page.assert_called_once_with("https://www.apple.com/tw/shop/refurbished")


class SettingsTests(unittest.TestCase):
    def test_health_setting_comes_from_environment(self):
        with patch.dict("os.environ", {"HEALTH_CHECK": "true"}):
            self.assertTrue(Settings.from_env().health_check)
        with patch.dict("os.environ", {"HEALTH_CHECK": "false"}):
            self.assertFalse(Settings.from_env().health_check)


class CompareAndMessageTests(unittest.TestCase):
    def test_compare_all_change_types(self):
        old = {
            "DOWN": {"sku": "DOWN", "title": "Cheaper", "price": 100, "url": "down"},
            "UP": {"sku": "UP", "title": "Costlier", "price": 100, "url": "up"},
            "GONE": {"sku": "GONE", "title": "Gone", "price": 2000, "url": "u"},
        }
        new = {
            "DOWN": {"sku": "DOWN", "title": "Cheaper", "price": 80, "url": "down"},
            "UP": {"sku": "UP", "title": "Costlier", "price": 120, "url": "up"},
            "NEW": {"sku": "NEW", "title": "New", "price": 300, "url": "u"},
        }
        changes = compare(old, new)
        self.assertEqual([change.kind for change in changes], ["added", "decreased", "increased", "removed"])
        self.assertEqual(changes[1].old_price, 100)
        self.assertEqual(changes[2].old_price, 100)

        output = "\n".join(chunks(changes))
        self.assertIn("🆕 新上架 1", output)
        self.assertIn("❌ 已下架 1", output)
        self.assertIn("📉 降價 1", output)
        self.assertIn("📈 漲價 1", output)
        self.assertIn("NT$100 → NT$80", output)
        self.assertIn("NT$100 → NT$120", output)
        self.assertIn("Gone\n原價 NT$2,000", output)

    def test_chunks_returns_no_message_without_changes(self):
        self.assertEqual(chunks([]), [])

    def test_chunks_splits_long_updates_without_header_only_messages(self):
        changes = [
            Change("added", {"sku": f"S{i}", "title": f"MacBook Pro {i}", "price": 1000, "url": "u" * 40})
            for i in range(30)
        ]
        messages = chunks(changes, limit=300)
        self.assertGreater(len(messages), 1)
        self.assertTrue(messages[1].startswith("🍎 Apple 台灣整修品更新（續）"))
        for message in messages:
            self.assertIn("NT$1,000", message)
        joined = "\n".join(messages)
        for i in range(30):
            self.assertIn(f"MacBook Pro {i}\n", joined)

    def test_chunks_keeps_single_oversized_change_whole(self):
        change = Change("added", {"sku": "BIG", "title": "X" * 500, "price": 1, "url": "u"})
        messages = chunks([change], limit=100)
        self.assertEqual(len(messages), 1)
        self.assertIn("X" * 500, messages[0])

    def test_health_message_converts_to_taipei_time(self):
        text = health_message(datetime(2026, 11, 16, 16, 3, 9, tzinfo=timezone.utc), 43)
        self.assertIn("檢查時間：2026-11-17 00:03:09（台北）", text)
        self.assertIn("目前追蹤：43 項商品", text)
        self.assertIn("本次商品檢查成功", text)


class CollectTests(unittest.TestCase):
    def collect_with_pages(self, pages_by_category, previous=None):
        calls = []
        with patch("apple_refurb_monitor.time.sleep") as sleep:
            result = collect(
                tuple(pages_by_category), previous, fake_fetcher(pages_by_category, calls), log=lambda _: None
            )
        return result, calls, sleep

    def test_empty_category_is_reread_when_it_had_products(self):
        previous = {"AIR": product("AIR", "AirPods", 1, "airpods")}
        result, calls, sleep = self.collect_with_pages(
            {"mac": [page_with([tile()])], "airpods": [page_with([]), page_with([tile(sku="AIR", title="AirPods")])]},
            previous,
        )
        self.assertEqual(calls, ["mac", "airpods", "airpods"])
        self.assertIn("AIR", result.products)
        self.assertEqual(sleep.call_count, 1)

    def test_category_still_empty_after_rereads_is_accepted(self):
        empty = page_with([])
        previous = {"OLD": product("OLD", "AirPods", 1, "airpods")}
        result, calls, _ = self.collect_with_pages(
            {"mac": [page_with([tile()])], "airpods": [empty, empty, empty]}, previous
        )
        self.assertEqual(calls.count("airpods"), 3)
        self.assertEqual(set(result.products), {"FTESTTA/A"})

    def test_large_category_suddenly_empty_keeps_its_products(self):
        macs = {f"M{i}": product(f"M{i}") for i in range(SUDDENLY_EMPTY_MIN_PRODUCTS)}
        previous = {**macs, "PAD": product("PAD", category="ipad")}
        ipad = page_with([tile(sku="PAD", price="100")])
        for empty in (None, page_with([])):
            result, calls, _ = self.collect_with_pages({"mac": [empty], "ipad": [ipad]}, previous)
            self.assertEqual(calls.count("mac"), 3)
            self.assertEqual({sku: result.products[sku] for sku in macs}, macs)
            self.assertEqual(result.products["PAD"]["price"], 100)  # other categories are still updated
            self.assertEqual(len(result.problems), 1)
            self.assertIn("mac：10 項商品一次全部消失", result.problems[0])

    def test_small_category_that_becomes_empty_is_accepted(self):
        previous = {f"M{i}": product(f"M{i}") for i in range(SUDDENLY_EMPTY_MIN_PRODUCTS - 1)}
        result, _, _ = self.collect_with_pages(
            {"mac": [page_with([])], "ipad": [page_with([tile(sku="PAD")])]}, previous
        )
        self.assertEqual(set(result.products), {"PAD"})
        self.assertEqual(result.problems, ())

    def test_large_category_moved_to_another_one_is_not_suddenly_empty(self):
        skus = [f"M{i}" for i in range(SUDDENLY_EMPTY_MIN_PRODUCTS)]
        previous = {sku: product(sku) for sku in skus}
        result, calls, _ = self.collect_with_pages(
            {"laptops": [page_with([tile(sku=sku) for sku in skus])], "mac": [None]}, previous
        )
        self.assertEqual({p["category"] for p in result.products.values()}, {"laptops"})
        self.assertEqual((calls, result.problems), (["laptops", "mac"], ()))

    def test_product_missing_from_one_read_only_is_not_removed(self):
        previous = {"FTESTTA/A": product(), "AIR": product("AIR")}
        result, calls, sleep = self.collect_with_pages(
            {"mac": [page_with([tile()]), page_with([tile(), tile(sku="AIR")])]}, previous
        )
        self.assertEqual(set(result.products), {"FTESTTA/A", "AIR"})
        self.assertEqual((len(calls), sleep.call_count), (2, 1))

    def test_product_missing_from_every_read_is_removed(self):
        previous = {"FTESTTA/A": product(), "SOLD": product("SOLD")}
        result, calls, sleep = self.collect_with_pages({"mac": [page_with([tile()])]}, previous)
        self.assertEqual(set(result.products), {"FTESTTA/A"})
        self.assertEqual((len(calls), sleep.call_count), (3, 2))

    def test_reads_that_each_miss_something_are_combined_with_the_latest_price(self):
        previous = {sku: product(sku) for sku in ("A", "B", "C")}
        result, calls, _ = self.collect_with_pages(
            {"mac": [page_with([tile(sku="A", price="100"), tile(sku="NEW")]),
                     page_with([tile(sku="A", price="90"), tile(sku="B")]),
                     None]},
            previous,
        )
        self.assertEqual(set(result.products), {"A", "B", "NEW"})
        self.assertEqual(result.products["A"]["price"], 90)
        self.assertEqual(len(calls), 3)

    def test_failed_reread_keeps_what_was_read_and_does_not_remove_anything(self):
        previous = {"FTESTTA/A": product(price=50000), "GONE": product("GONE")}
        result, calls, _ = self.collect_with_pages(
            {"mac": [page_with([tile(), tile(sku="NEW")]), RuntimeError("down")]}, previous
        )
        self.assertEqual(set(result.products), {"FTESTTA/A", "NEW", "GONE"})
        self.assertEqual(result.products["FTESTTA/A"]["price"], 39900)
        self.assertEqual(len(calls), 2)
        self.assertIn("mac：重新讀取失敗，1 項不見的商品", result.problems[0])

    def test_failed_reread_of_a_missing_or_empty_page_keeps_its_products(self):
        previous = {"FTESTTA/A": product(), "AIR": product("AIR", "AirPods", 1, "airpods")}
        for first in (None, page_with([])):
            result, _, _ = self.collect_with_pages(
                {"mac": [page_with([tile()])], "airpods": [first, RuntimeError("down")]}, previous
            )
            self.assertEqual(result.products, previous)
            self.assertEqual(len(result.problems), 1)

    def test_nothing_is_reread_when_no_product_is_missing(self):
        previous = {"FTESTTA/A": product(), "HUB": product("HUB", category="accessories"), "BAD": product("BAD")}
        _, calls, sleep = self.collect_with_pages(
            {"mac": [page_with([tile(), tile(sku="HUB"), tile(sku="NEW"), tile(sku="BAD", price=None)])],
             "accessories": [page_with([])]},
            previous,
        )
        self.assertEqual(calls, ["mac", "accessories"])
        sleep.assert_not_called()

    def test_missing_page_is_reread_when_it_had_products(self):
        previous = {"AIR": product("AIR", "AirPods", 1, "airpods")}
        result, calls, _ = self.collect_with_pages(
            {"mac": [page_with([tile()])], "airpods": [None, page_with([tile(sku="AIR", title="AirPods")])]},
            previous,
        )
        self.assertEqual(calls, ["mac", "airpods", "airpods"])
        self.assertIn("AIR", result.products)
        self.assertEqual(result.problems, ())

    def test_empty_category_without_previous_products_is_not_reread(self):
        _, calls, sleep = self.collect_with_pages({"mac": [page_with([tile()])], "airpods": [page_with([])]})
        self.assertEqual(calls, ["mac", "airpods"])
        sleep.assert_not_called()

    def test_missing_category_page_is_treated_as_empty_without_a_problem(self):
        result, calls, _ = self.collect_with_pages(
            {"mac": [page_with([tile()])], "airpods": [None], "ipad": [page_with([])]}
        )
        self.assertEqual(set(result.products), {"FTESTTA/A"})
        self.assertEqual(calls, ["mac", "airpods", "ipad"])
        self.assertEqual(result.problems, ())
        self.assertEqual(result.failed, ())

    def test_removed_category_reports_its_products_as_gone(self):
        previous = {"OLD": product("OLD", "AirPods", 1, "airpods"), "FTESTTA/A": product()}
        result, _, _ = self.collect_with_pages(
            {"mac": [page_with([tile()])], "airpods": [None, None, None]}, previous
        )
        self.assertEqual(set(result.products), {"FTESTTA/A"})
        self.assertEqual(result.problems, ())

    def test_every_category_missing_on_first_run_does_not_raise(self):
        result, _, _ = self.collect_with_pages({"mac": [None], "ipad": [None]})
        self.assertEqual(result.products, {})

    def test_broken_category_keeps_previous_products_without_failing(self):
        previous = {"OLDIPAD": product("OLDIPAD", "iPad", 1, "ipad"), "FTESTTA/A": product()}
        result, _, _ = self.collect_with_pages(
            {"mac": [page_with([tile()])], "ipad": [RuntimeError("無法讀取 ipad: timed out")]}, previous
        )
        self.assertEqual(set(result.products), {"FTESTTA/A", "OLDIPAD"})
        self.assertEqual(len(result.problems), 1)
        self.assertIn("ipad：讀取失敗，沿用上次的 1 項商品", result.problems[0])
        self.assertEqual(result.failed, ("ipad",))

    def test_category_with_changed_page_format_keeps_previous_products(self):
        previous = {"OLDIPAD": product("OLDIPAD", "iPad", 1, "ipad")}
        result, _, _ = self.collect_with_pages(
            {"mac": [page_with([tile()])], "ipad": ["<html>new design</html>"]}, previous
        )
        self.assertIn("OLDIPAD", result.products)
        self.assertIn("REFURB_GRID_BOOTSTRAP", result.problems[0])

    def test_product_with_incomplete_data_keeps_its_previous_data(self):
        previous = {"FTESTTA/A": product(), "NOPRICE": product("NOPRICE", "iMac", 500), "SOLD": product("SOLD")}
        result, _, _ = self.collect_with_pages(
            {"mac": [page_with([tile(), tile(sku="NOPRICE", price=None), tile(sku="NEW", price=None)])]}, previous
        )
        self.assertEqual(set(result.products), {"FTESTTA/A", "NOPRICE"})
        self.assertEqual(result.products["NOPRICE"], previous["NOPRICE"])
        self.assertEqual(result.failed, ())
        self.assertIn("mac：2 個商品資料不完整", result.problems[0])

    def test_unknown_page_without_product_data_does_not_count_as_failed(self):
        no_grid = "<html>常見問題</html>"
        result, _, _ = self.collect_with_pages({"mac": [page_with([tile()])], "faq": [no_grid]})
        self.assertEqual(result.failed, ())
        self.assertIn("faq：頁面沒有商品資料", result.problems[0])
        # A known category, or one that had products, really is unreadable
        result, _, _ = self.collect_with_pages({"mac": [page_with([tile()])], "ipad": [no_grid]})
        self.assertEqual(result.failed, ("ipad",))
        previous = {"V": product("V", "Vision Pro", 1, "vision-pro")}
        result, _, _ = self.collect_with_pages({"mac": [page_with([tile()])], "vision-pro": [no_grid]}, previous)
        self.assertEqual(result.failed, ("vision-pro",))
        self.assertIn("V", result.products)

    def test_product_listed_in_two_categories_is_one_product_from_the_first(self):
        result, _, _ = self.collect_with_pages(
            {"homepod": [page_with([tile(sku="DUP", title="Cable")])],
             "accessories": [page_with([tile(sku="DUP", title="Cable")])]}
        )
        self.assertEqual(list(result.products), ["DUP"])
        self.assertEqual(result.products["DUP"]["category"], "homepod")

    def test_freshly_read_product_wins_over_one_kept_from_a_broken_category(self):
        previous = {"DUP": product("DUP", "Cable", 1000, "accessories")}
        result, _, _ = self.collect_with_pages(
            {"accessories": [RuntimeError("down")], "homepod": [page_with([tile(sku="DUP", title="Cable", price="800")])]},
            previous,
        )
        self.assertEqual(result.products["DUP"]["price"], 800)

    def test_whole_store_unreadable_keeps_previous_products_without_raising(self):
        previous = {"OLD": product("OLD", "Mac", 1, "mac")}
        for pages in ({"mac": [RuntimeError("down")], "ipad": [RuntimeError("down")]},
                      {"mac": [None, None, None], "ipad": [None]},
                      {"mac": [page_with([])] * 3, "ipad": [page_with([])]}):
            result, _, _ = self.collect_with_pages(pages, previous)
            self.assertEqual(result.products, previous)
            self.assertIn("所有分類都讀不到商品", result.problems[-1])


class FetchTests(unittest.TestCase):
    def test_fetch_does_not_retry_404(self):
        with patch("apple_refurb_monitor.urlopen", side_effect=http_error(404)) as opener, \
             patch("apple_refurb_monitor.time.sleep") as sleep:
            with self.assertRaises(PageNotFound):
                fetch("https://www.apple.com/x")
        self.assertEqual(opener.call_count, 1)
        sleep.assert_not_called()

    def test_fetch_retries_server_errors(self):
        with patch("apple_refurb_monitor.urlopen", side_effect=http_error(503)) as opener, \
             patch("apple_refurb_monitor.time.sleep"):
            with self.assertRaises(RuntimeError) as raised:
                fetch("https://www.apple.com/x")
        self.assertNotIsInstance(raised.exception, PageNotFound)
        self.assertEqual(opener.call_count, 3)

    def test_fetch_retries_connection_resets_and_cut_off_responses(self):
        ok = MagicMock()
        ok.__enter__.return_value.read.return_value = b"page"
        with patch("apple_refurb_monitor.urlopen", side_effect=[ConnectionResetError(), IncompleteRead(b""), ok]), \
             patch("apple_refurb_monitor.time.sleep"):
            self.assertEqual(fetch("https://www.apple.com/x"), "page")


class StateTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "nested" / "state.json"

    def test_save_and_load_round_trip(self):
        self.assertIsNone(load_state(self.path))
        products = {"B": product("B"), "A": product("A")}
        save_state(self.path, products)
        self.assertEqual(load_state(self.path), products)
        document = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(document["product_count"], 2)
        self.assertEqual(list(document["products"]), ["A", "B"])
        self.assertIn("整修品", self.path.read_text(encoding="utf-8"))

    def test_broken_state_file_is_reported(self):
        self.path.parent.mkdir(parents=True)
        no_price = json.dumps({"products": {"A": product("A"), "B": {**product("B"), "price": None}}})
        for content, reason in (
            (b"{not json", "不是有效的 JSON"),
            (b"\xff\xfe{}", "不是有效的 JSON"),
            (b'{"products": []}', "缺少商品清單"),
            (b"[]", "缺少商品清單"),
            (b'{"products": {"A": "text"}}', "1 項商品資料不完整，例如 A"),
            (no_price.encode(), "1 項商品資料不完整，例如 B"),
        ):
            self.path.write_bytes(content)
            with self.subTest(content), self.assertRaises(ValueError) as raised:
                load_state(self.path)
            self.assertIn(reason, str(raised.exception))
            self.assertIn("請刪掉這個檔案", str(raised.exception))


class TelegramTests(unittest.TestCase):
    config = TelegramConfig("token", "chat")

    def test_missing_credentials(self):
        with self.assertRaises(RuntimeError) as raised:
            telegram_send("hi", TelegramConfig())
        self.assertIn("TELEGRAM_BOT_TOKEN", str(raised.exception))

    def test_malformed_token_is_reported_without_printing_it(self):
        for token in ("123:SECRET PART", "123:SECRET\nPART", "123:SECRET\u3000PART", "<123:SECRET>"):
            with patch("apple_refurb_monitor.urlopen") as opener, self.assertRaises(RuntimeError) as raised:
                telegram_send("hi", TelegramConfig(token, "chat"))
            opener.assert_not_called()
            self.assertIn("TELEGRAM_BOT_TOKEN 格式不對", str(raised.exception))
            self.assertNotIn("SECRET", str(raised.exception))

    def test_sends_message(self):
        with patch("apple_refurb_monitor.urlopen", return_value=response({"ok": True})) as opener:
            telegram_send("hi", self.config)
        body = json.loads(opener.call_args.args[0].data)
        self.assertEqual((body["chat_id"], body["text"]), ("chat", "hi"))

    def test_not_ok_answer_fails(self):
        with patch("apple_refurb_monitor.urlopen", return_value=response({"ok": False, "description": "nope"})):
            with self.assertRaises(RuntimeError) as raised:
                telegram_send("hi", self.config)
        self.assertIn("nope", str(raised.exception))

    def test_answer_that_is_not_telegram_json_is_retried(self):
        html = MagicMock()
        html.__enter__.return_value.read.return_value = b"<html>"
        for odd in (html, response([])):
            with patch("apple_refurb_monitor.urlopen", side_effect=[odd, response({"ok": True})]) as opener, \
                 patch("apple_refurb_monitor.time.sleep"):
                telegram_send("hi", self.config)
            self.assertEqual(opener.call_count, 2)

    def test_client_error_shows_telegram_reason_without_retrying(self):
        error = http_error(400, b'{"ok":false,"description":"Bad Request: chat not found"}')
        with patch("apple_refurb_monitor.urlopen", side_effect=error) as opener, \
             patch("apple_refurb_monitor.time.sleep"):
            with self.assertRaises(RuntimeError) as raised:
                telegram_send("hi", self.config)
        self.assertIn("chat not found", str(raised.exception))
        self.assertNotIn("token", str(raised.exception))
        self.assertEqual(opener.call_count, 1)

    def test_rate_limit_waits_retry_after_then_succeeds(self):
        limited = http_error(429, b'{"ok":false,"description":"Too Many Requests","parameters":{"retry_after":7}}')
        with patch("apple_refurb_monitor.urlopen", side_effect=[limited, response({"ok": True})]), \
             patch("apple_refurb_monitor.time.sleep") as sleep:
            telegram_send("hi", self.config)
        sleep.assert_called_once_with(7.0)

    def test_odd_retry_after_falls_back_to_normal_backoff(self):
        limited = http_error(429, b'{"ok":false,"parameters":{"retry_after":"soon"}}')
        with patch("apple_refurb_monitor.urlopen", side_effect=[limited, response({"ok": True})]), \
             patch("apple_refurb_monitor.time.sleep") as sleep:
            telegram_send("hi", self.config)
        sleep.assert_called_once_with(1)

    def test_network_errors_are_retried_then_reported(self):
        with patch("apple_refurb_monitor.urlopen", side_effect=ConnectionResetError()) as opener, \
             patch("apple_refurb_monitor.time.sleep"):
            with self.assertRaises(RuntimeError):
                telegram_send("hi", self.config)
        self.assertEqual(opener.call_count, 3)


class RunTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.state = Path(self.dir.name) / "state.json"
        self.messages = []

    def run_monitor(self, pages, **overrides):
        settings = Settings(state_file=self.state, **overrides)
        with patch("apple_refurb_monitor.time.sleep"):
            return run(settings, self.messages.append, fake_fetcher(pages), discover=lambda: tuple(pages))

    def test_first_run_saves_baseline_and_says_it_started(self):
        self.assertEqual(self.run_monitor({"mac": [page_with([tile()])]}), 0)
        self.assertEqual(set(load_state(self.state)), {"FTESTTA/A"})
        self.assertEqual(len(self.messages), 1)
        self.assertIn("已啟動\n目前追蹤 1 項商品", self.messages[0])

    def test_first_run_with_broken_category_does_not_save_baseline_or_fail(self):
        result = self.run_monitor({"mac": [page_with([tile()])], "ipad": [RuntimeError("down")]}, health_check=True)
        self.assertEqual(result, 0)
        self.assertFalse(self.state.exists())
        self.assertEqual(len(self.messages), 1)
        self.assertIn("這次先不建立", self.messages[0])
        self.assertIn("目前追蹤：尚未開始", self.messages[0])

    def test_changes_are_saved_and_sent(self):
        save_state(self.state, {"GONE": product("GONE", "Old Mac", 1000)})
        self.run_monitor({"mac": [page_with([tile()])]})
        self.assertEqual(set(load_state(self.state)), {"FTESTTA/A"})
        self.assertEqual(len(self.messages), 1)
        self.assertIn("🆕 新上架 1｜❌ 已下架 1", self.messages[0])

    def test_regular_run_stays_silent_without_changes(self):
        save_state(self.state, {"FTESTTA/A": product()})
        before = self.state.read_text(encoding="utf-8")
        self.assertEqual(self.run_monitor({"mac": [page_with([tile()])]}), 0)
        self.assertEqual(self.messages, [])
        self.assertEqual(self.state.read_text(encoding="utf-8"), before)

    def test_product_moved_to_another_category_is_saved_without_a_message(self):
        save_state(self.state, {"FTESTTA/A": product(), "HUB": product("HUB", "Hub", 100, "homepod")})
        moved = {"mac": [page_with([tile()])], "homepod": [page_with([])] * 3,
                 "accessories": [page_with([tile(sku="HUB", title="Hub", price="100")])]}
        self.assertEqual(self.run_monitor(moved), 0)
        self.assertEqual(self.messages, [])
        self.assertEqual(load_state(self.state)["HUB"]["category"], "accessories")

    def test_product_missing_for_a_moment_sends_no_message(self):
        save_state(self.state, {"FTESTTA/A": product(), "AIR": product("AIR")})
        self.run_monitor({"mac": [page_with([tile()]), page_with([tile(), tile(sku="AIR")])]})
        self.assertEqual(self.messages, [])

    def test_every_product_is_tracked(self):
        self.run_monitor({"mac": [page_with([tile(), tile(sku="AIR", title="MacBook Air", price="99999")])]})
        self.assertEqual(set(load_state(self.state)), {"FTESTTA/A", "AIR"})

    def test_whole_store_down_sends_nothing_and_keeps_the_snapshot(self):
        save_state(self.state, {"FTESTTA/A": product()})
        before = self.state.read_text(encoding="utf-8")
        self.assertEqual(self.run_monitor({"mac": [RuntimeError("down")]}), 0)
        self.assertEqual(self.messages, [])
        self.assertEqual(self.state.read_text(encoding="utf-8"), before)

    def test_dry_run_leaves_state_file_untouched(self):
        save_state(self.state, {"GONE": product("GONE")})
        before = self.state.read_text(encoding="utf-8")
        self.run_monitor({"mac": [page_with([tile()])]}, dry_run=True)
        self.assertEqual(self.state.read_text(encoding="utf-8"), before)
        self.assertEqual(len(self.messages), 1)

    def test_health_sent_without_product_changes(self):
        save_state(self.state, {"FTESTTA/A": product()})
        self.run_monitor({"mac": [page_with([tile()])]}, health_check=True)
        self.assertEqual(len(self.messages), 1)
        self.assertIn("Health", self.messages[0])
        self.assertIn("目前追蹤：1 項商品", self.messages[0])
        self.assertIn("（台北）", self.messages[0])

    def test_health_is_sent_before_the_changes(self):
        # A failing Health message must not make already sent changes go out again next time
        save_state(self.state, {"GONE": product("GONE")})
        self.run_monitor({"mac": [page_with([tile()])]}, health_check=True)
        self.assertEqual(len(self.messages), 2)
        self.assertIn("Health", self.messages[0])
        self.assertIn("整修品更新", self.messages[1])

    def test_first_run_also_sends_requested_health(self):
        self.run_monitor({"mac": [page_with([tile()])]}, health_check=True)
        self.assertEqual(len(self.messages), 2)
        self.assertIn("Health", self.messages[0])
        self.assertIn("目前追蹤：1 項商品", self.messages[0])
        self.assertIn("已啟動", self.messages[1])

    def test_health_lists_category_problems_without_failing_the_run(self):
        save_state(self.state, {"FTESTTA/A": product()})
        result = self.run_monitor({"mac": [page_with([tile()])], "ipad": [RuntimeError("timed out")]}, health_check=True)
        self.assertEqual(result, 0)
        self.assertEqual(len(self.messages), 1)
        self.assertIn("有分類需要留意", self.messages[0])
        self.assertIn("⚠️ ipad：讀取失敗", self.messages[0])
        self.assertNotIn("本次商品檢查成功", self.messages[0])

    def test_category_problems_alone_send_no_message(self):
        save_state(self.state, {"FTESTTA/A": product()})
        self.assertEqual(self.run_monitor({"mac": [page_with([tile()])], "ipad": [RuntimeError("down")]}), 0)
        self.assertEqual(self.messages, [])


class MainTests(unittest.TestCase):
    def test_failed_check_sends_error_message_and_never_health(self):
        env = {"HEALTH_CHECK": "true", "TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "chat", "DRY_RUN": "false"}
        with patch.dict("os.environ", env), \
             patch("apple_refurb_monitor.run", side_effect=ValueError("store unavailable")), \
             patch("apple_refurb_monitor.telegram_send") as send:
            self.assertEqual(main([]), 1)
        self.assertEqual(send.call_count, 1)
        self.assertIn("執行失敗\nstore unavailable", send.call_args.args[0])
        self.assertNotIn("Health", send.call_args.args[0])

    def test_report_failure_command_for_the_workflow(self):
        env = {"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "chat", "DRY_RUN": "false"}
        with patch.dict("os.environ", env), patch("apple_refurb_monitor.telegram_send") as send:
            self.assertEqual(main(["--report-failure", "push failed"]), 1)
        self.assertIn("執行失敗\npush failed", send.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
