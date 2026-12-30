"""Offline tests with fake store responses. Run: python -m unittest discover tests"""
import contextlib
import io
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tracker import archive, collect, common, report

# These tests are offline. A test that forgets to fake a request would otherwise ask the real
# Wayback Machine or a store, and the code under test swallows the connection error, so nobody
# would notice. Every attempt to connect is refused and named when the module is done.
_connections: list[str] = []
_real_connect = socket.socket.connect


def setUpModule():
    def refuse(self, address):
        _connections.append(str(address))
        raise OSError("the tests are offline")
    socket.socket.connect = refuse


def tearDownModule():
    socket.socket.connect = _real_connect
    if _connections:
        raise AssertionError(f"a test tried to reach the network: {sorted(set(_connections))}")


class FakeResp:
    def __init__(self, data, status=200, headers=None):
        self._d, self.status_code, self.headers = data, status, headers or {}

    def json(self):
        return self._d

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class FakeHttp:
    def __init__(self, routes):
        self.routes = routes

    def allowed(self, url):
        return True

    def get(self, url, **kw):
        for k, v in self.routes.items():
            if k in url:
                return v(url) if callable(v) else v
        return FakeResp([], 404)

    def post(self, url, json=None, **kw):
        return self.routes["graphql"](json["query"])


class TrackerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for name in ("CURRENT", "HISTORY", "RUNS", "ARCHIVE_LOG"):
            p = self.tmp / name.lower()
            for mod in (common, collect, archive, report):
                if hasattr(mod, name):
                    mock.patch.object(mod, name, p).start()
        mock.patch.object(report, "ROOT", self.tmp).start()

    def tearDown(self):
        mock.patch.stopall()

    def test_shopify_fetch(self):
        page1 = {"products": [
            {"id": 1, "title": "A", "handle": "a", "variants": [{"price": "100.00", "compare_at_price": "200.00"}, {"price": "120.00", "compare_at_price": None}]},
            {"id": 2, "title": "B", "handle": "b", "variants": [{"price": "50.00", "compare_at_price": None}]}]}
        http = FakeHttp({"page=1": FakeResp(page1), "page=2": FakeResp({"products": []})})
        out = collect.fetch_shopify(http, "https://x.co.il")
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0], {"product_id": "1", "title": "A", "url": "https://x.co.il/products/a", "price": 100.0, "compare_at": 200.0})
        self.assertIsNone(out[1]["compare_at"])

    def test_woocommerce_fetch(self):
        p = [{"id": 7, "name": "W", "permalink": "https://w/p/7", "prices": {"price": "8990", "regular_price": "12990", "currency_minor_unit": 2}}]
        http = FakeHttp({"page=1": FakeResp(p, headers={"X-WP-TotalPages": "1"})})
        out = collect.fetch_woocommerce(http, "https://w")
        self.assertEqual(out[0]["price"], 89.9)
        self.assertEqual(out[0]["compare_at"], 129.9)

    def test_answer_that_is_not_json_is_named_in_the_error(self):
        # Nammal, 13 Dec 2026: a 200 answer that was not JSON; the run log said only "Expecting value".
        import requests
        r = requests.Response()
        r.status_code = 200
        r.headers["Content-Type"] = "text/html; charset=UTF-8"
        r._content = "<html>\n <title>Site under   maintenance</title></html>".encode()
        for fetch in (collect.fetch_woocommerce, collect.fetch_shopify):
            with self.assertRaises(RuntimeError) as cm:
                fetch(FakeHttp({"page=1": r}), "https://w")
            msg = str(cm.exception)
            self.assertIn("not JSON: HTTP 200, text/html; charset=UTF-8", msg)
            self.assertIn("<title>Site under maintenance</title>", msg)
        with self.assertRaises(RuntimeError) as cm:
            collect.fetch_magento(FakeHttp({"graphql": lambda q: r}), "https://m")
        self.assertIn("not JSON: HTTP 200", str(cm.exception))

    def test_magento_fetch_with_suffix_fallback(self):
        calls = []

        def gql(q):
            calls.append(q)
            if "url_suffix" in q:
                return FakeResp({"errors": [{"message": "Cannot query field url_suffix"}]})
            return FakeResp({"data": {"products": {"page_info": {"total_pages": 1}, "items": [
                {"sku": "S1", "name": "M", "url_key": "m",
                 "price_range": {"minimum_price": {"regular_price": {"value": 670}, "final_price": {"value": 339}}}}]}}})
        out = collect.fetch_magento(FakeHttp({"graphql": gql}), "https://m")
        self.assertEqual(out[0]["url"], "https://m/m.html")
        self.assertEqual((out[0]["price"], out[0]["compare_at"]), (339, 670))
        self.assertEqual(len(calls), 2)

    def test_sale_streak_and_history(self):
        p = lambda price, cmp_: [{"product_id": "1", "title": "A", "url": "https://x/a", "price": price, "compare_at": cmp_}]
        collect.merge("s", p(100, 200), "2026-01-01")
        collect.merge("s", p(100, 200), "2026-01-02")   # same -> no history row
        collect.merge("s", p(90, 200), "2026-01-05")    # price change, still on sale
        cur = common.read_csv(collect.CURRENT / "s.csv")[0]
        self.assertEqual(cur["sale_since"], "2026-01-01")
        self.assertEqual(cur["last_full_price_seen"], "")
        self.assertEqual(cur["discount_pct"], "55")
        hist = common.read_csv(collect.HISTORY / "s.csv")
        self.assertEqual([h["date"] for h in hist], ["2026-01-01", "2026-01-05"])
        collect.merge("s", p(200, 200), "2026-01-06")   # back to full price
        collect.merge("s", p(150, 200), "2026-01-07")   # new sale -> streak restarts
        cur = common.read_csv(collect.CURRENT / "s.csv")[0]
        self.assertEqual(cur["sale_since"], "2026-01-07")
        self.assertEqual(cur["last_full_price_seen"], "2026-01-06")

    def test_missing_product_keeps_state(self):
        collect.merge("s", [{"product_id": "1", "title": "A", "url": "u", "price": 1, "compare_at": 2}], "2026-01-01")
        collect.merge("s", [{"product_id": "2", "title": "B", "url": "v", "price": 1, "compare_at": None}], "2026-01-02")
        rows = {r["product_id"]: r for r in common.read_csv(collect.CURRENT / "s.csv")}
        self.assertEqual(rows["1"]["last_seen"], "2026-01-01")
        self.assertEqual(rows["1"]["sale_since"], "2026-01-01")

    def test_archive_buckets_cover_every_product_in_3_days(self):
        prods = [{"product_id": str(i), "title": "", "url": f"https://x/p{i}", "price": 10, "compare_at": 20} for i in range(300)]
        stores = [{"id": "s", "name": "S", "category": "c", "platform": "shopify", "base": "https://x"}]
        with mock.patch.object(archive, "load_stores", return_value=stores):
            seen = []
            for d in ("2026-01-01", "2026-01-02", "2026-01-03"):
                collect.merge("s", prods, d)
                seen += [t["url"] for t in archive.todays_targets(d)]
        self.assertEqual(sorted(seen), sorted(p["url"] for p in prods))  # each exactly once
        self.assertEqual(len(seen), len(set(seen)))

    def test_archive_skips_done_today(self):
        stores = [{"id": "s", "name": "S", "category": "c", "platform": "shopify", "base": "https://x"}]
        prods = [{"product_id": str(i), "title": "", "url": f"https://x/p{i}", "price": 10, "compare_at": 20} for i in range(30)]
        collect.merge("s", prods, "2026-01-01")
        with mock.patch.object(archive, "load_stores", return_value=stores):
            t = archive.todays_targets("2026-01-01")
            common.append_csv(archive.ARCHIVE_LOG / "2026-01-01.csv", [dict(t[0], date="2026-01-01", result="submitted", job_id="j", submitted_at="")], archive.LOG_FIELDS)
            t2 = archive.todays_targets("2026-01-01")
        self.assertEqual(len(t2), len(t) - 1)

    def test_store_that_worked_before_is_asked_again_in_the_same_run(self):
        # Betili, 18 Dec 2026: HTTP 571 in the day's only collection, so the day is missing for it.
        stores = [{"id": i, "platform": "shopify", "base": "https://" + i} for i in ("was-ok", "never", "robots", "still-down", "fine")]
        for i in ("was-ok", "robots", "still-down", "fine"):
            collect.merge(i, [{"product_id": "1", "title": "A", "url": "u", "price": 1, "compare_at": 2}], "2026-01-01")
        calls, waits = [], []

        def fetch(http, base):
            calls.append(base)
            if base == "https://robots":
                raise PermissionError("robots.txt disallows /products.json")
            if base in ("https://never", "https://still-down") or (base == "https://was-ok" and calls.count(base) == 1):
                raise RuntimeError("571")
            return [{"product_id": "1", "title": "A", "url": "u", "price": 1, "compare_at": 2}]

        with mock.patch.dict(collect.FETCHERS, {"shopify": fetch}), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            results = [collect.run_store(s, "2026-01-02") for s in stores]
            out = collect.retry_failed(stores, results, "2026-01-02", waits=(5, 15), sleep=waits.append)
        self.assertEqual(waits, [300, 900])
        by = {r["id"]: r for r in out}
        self.assertEqual([r["id"] for r in out], [s["id"] for s in stores])  # the order of stores.json is kept
        self.assertEqual((by["was-ok"]["status"], by["was-ok"]["tries"], by["was-ok"]["first_error"]), ("ok", 2, "RuntimeError: 571"))
        self.assertEqual(common.read_csv(collect.CURRENT / "was-ok.csv")[0]["last_seen"], "2026-01-02")
        self.assertEqual((by["still-down"]["status"], by["still-down"]["tries"]), ("error", 3))
        self.assertEqual(calls.count("https://never"), 1)   # never gave data: not asked again
        self.assertEqual(calls.count("https://robots"), 1)  # refused by robots.txt: not asked again
        self.assertEqual(calls.count("https://fine"), 1)
        self.assertNotIn("tries", by["fine"])

    def test_nothing_failed_means_no_wait(self):
        waits = []
        out = collect.retry_failed([{"id": "s"}], [{"id": "s", "status": "ok"}], "2026-01-02", sleep=waits.append)
        self.assertEqual((out, waits), ([{"id": "s", "status": "ok"}], []))

    def test_report_runs(self):
        stores = [{"id": "s", "name": "S", "category": "c", "platform": "shopify", "base": "https://x", "note": "n"}]
        collect.merge("s", [{"product_id": "1", "title": "A", "url": "u", "price": 1, "compare_at": 2}], common.today())
        collect.RUNS.mkdir(parents=True, exist_ok=True)
        (collect.RUNS / f"{common.today()}.json").write_text(json.dumps([{"id": "s", "status": "ok"}]))
        with mock.patch.object(report, "load_stores", return_value=stores):
            report.main()
        text = (self.tmp / "REPORT.md").read_text(encoding="utf-8")
        self.assertIn("| S | c | ✅ | 1 | 1 | 100% | 1 | 0 | 0 | 0 | 0 |", text)  # on sale since the first day
        self.assertNotIn(report.ARCHIVE_LEGEND, text)  # no archive log yet, so no archive table

    def test_report_explains_archive_results(self):
        stores = [{"id": "s", "name": "S", "category": "c", "platform": "shopify", "base": "https://x"}]
        common.append_csv(archive.ARCHIVE_LOG / "2026-01-01.csv", [{"date": "2026-01-01", "store": "s", "result": "submitted"}], archive.LOG_FIELDS)
        with mock.patch.object(report, "load_stores", return_value=stores):
            report.main()
        text = (self.tmp / "REPORT.md").read_text(encoding="utf-8")
        self.assertIn("| 2026-01-01 | submitted: 1 |", text)
        self.assertIn(report.ARCHIVE_LEGEND, text)  # "submitted" is not proof of a saved copy


class TodaysTargetsTest(unittest.TestCase):
    """Which pages are due for archiving today, and in what order."""

    DAY = "2026-11-24"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.current, self.log = self.tmp / "current", self.tmp / "archive"
        mock.patch.object(archive, "CURRENT", self.current).start()
        mock.patch.object(archive, "ARCHIVE_LOG", self.log).start()
        mock.patch.object(archive, "load_stores", lambda: [{"id": "a"}, {"id": "b"}]).start()
        self.addCleanup(mock.patch.stopall)
        import datetime as dt
        self.today_bucket = dt.date.fromisoformat(self.DAY).toordinal() % 3

    def url(self, store, n, due=True):
        """A product URL whose bucket is (or is not) today's."""
        i = 0
        while True:
            u = f"https://{store}.co.il/p/{n}-{i}"
            if (archive.bucket(u) == self.today_bucket) == due:
                return u
            i += 1

    def row(self, pid, url, on_sale="1", last_seen=None, sale_since="2026-11-01"):
        return {"product_id": pid, "title": "t", "url": url, "price": "80.00", "compare_at": "100.00",
                "on_sale": on_sale, "discount_pct": "20", "first_seen": "2026-10-27",
                "last_seen": last_seen or self.DAY, "sale_since": sale_since if on_sale == "1" else "",
                "last_full_price_seen": ""}

    def write(self, store, rows):
        common.write_csv(self.current / f"{store}.csv", rows, common.CURRENT_FIELDS)

    def test_only_on_sale_products_in_todays_bucket(self):
        due, other_day, full_price = self.url("a", 1), self.url("a", 2, due=False), self.url("a", 3)
        self.write("a", [self.row("1", due), self.row("2", other_day), self.row("3", full_price, on_sale="0"),
                         self.row("4", "")])
        out = archive.todays_targets(self.DAY)
        self.assertEqual(out, [{"store": "a", "product_id": "1", "url": due, "sale_since": "2026-11-01"}])

    def test_every_url_is_due_exactly_one_day_in_three(self):
        urls = [f"https://a.co.il/p/{i}" for i in range(60)]
        seen = []
        for day in ("2026-11-24", "2026-11-25", "2026-11-26"):
            self.write("a", [self.row(str(i), u, last_seen=day) for i, u in enumerate(urls)])
            seen += [t["url"] for t in archive.todays_targets(day)]
        self.assertEqual(sorted(seen), sorted(urls))

    def test_products_not_seen_for_two_days_are_skipped(self):
        yesterday, stale = self.url("a", 1), self.url("a", 2)
        self.write("a", [self.row("1", yesterday, last_seen="2026-11-23"), self.row("2", stale, last_seen="2026-11-22")])
        self.assertEqual([t["product_id"] for t in archive.todays_targets(self.DAY)], ["1"])

    def test_longest_discounts_first_inside_a_store(self):
        self.write("a", [self.row("1", self.url("a", 1), sale_since="2026-11-20"),
                         self.row("2", self.url("a", 2), sale_since="2026-10-27"),
                         self.row("3", self.url("a", 3), sale_since="2026-11-05")])
        self.assertEqual([t["product_id"] for t in archive.todays_targets(self.DAY)], ["2", "3", "1"])

    def test_a_store_with_young_discounts_gets_the_same_share_as_one_with_old_discounts(self):
        # store a: 90 pages discounted since the first day; store b: 30 pages discounted since last week
        self.write("a", [self.row(f"a{k}", self.url("a", 2000 + k), sale_since="2026-10-27") for k in range(90)])
        self.write("b", [self.row(f"b{k}", self.url("b", 2000 + k), sale_since="2026-11-20") for k in range(30)])
        order = [t["store"] for t in archive.todays_targets(self.DAY)]
        self.assertEqual(len(order), 120)
        for n in (40, 80):  # wherever a run stops, each store has had the same fraction of its pages sent
            self.assertAlmostEqual(order[:n].count("a") / 90, order[:n].count("b") / 30, delta=0.05)

    def test_pages_sent_earlier_today_do_not_change_the_order_of_the_rest(self):
        self.write("a", [self.row(f"a{k}", self.url("a", 3000 + k), sale_since="2026-10-27") for k in range(30)])
        self.write("b", [self.row(f"b{k}", self.url("b", 3000 + k), sale_since="2026-11-20") for k in range(30)])
        before = archive.todays_targets(self.DAY)
        common.append_csv(self.log / f"{self.DAY}.csv",
                          [{"date": self.DAY, "store": t["store"], "product_id": t["product_id"], "url": t["url"],
                            "sale_since": t["sale_since"], "result": "submitted", "job_id": "", "submitted_at": ""}
                           for t in before[:20]], archive.LOG_FIELDS)
        self.assertEqual(archive.todays_targets(self.DAY), before[20:])

    def test_same_age_discounts_are_spread_over_stores(self):
        # many pages each, all discounted since the same day: the first store must not come entirely first
        for st in ("a", "b"):
            self.write(st, [self.row(f"{st}{k}", self.url(st, 1000 + k), sale_since="2026-10-27") for k in range(40)])
        order = [t["store"] for t in archive.todays_targets(self.DAY)]
        self.assertEqual(len(order), 80)
        self.assertGreater(order[:40].count("b"), 10)
        self.assertGreater(order[:40].count("a"), 10)
        self.assertEqual(order, [t["store"] for t in archive.todays_targets(self.DAY)])  # same order every run

    def test_a_run_before_the_days_collection_finds_pages_due(self):
        # a night run starts before the day's collection, so the products were last seen the day before
        self.write("a", [self.row("1", self.url("a", 1), last_seen="2026-11-23")])
        self.assertEqual([t["product_id"] for t in archive.todays_targets(self.DAY)], ["1"])

    def test_pages_already_handled_today_are_skipped_but_errors_stay_due(self):
        urls = {k: self.url("a", k) for k in ("submitted", "recent", "saved", "error:paused", "rate-limited")}
        self.write("a", [self.row(str(i), u) for i, u in enumerate(urls.values())])
        common.append_csv(self.log / f"{self.DAY}.csv",
                          [{"date": self.DAY, "store": "a", "product_id": str(i), "url": u, "sale_since": "2026-11-01",
                            "result": res, "job_id": "", "submitted_at": ""} for i, (res, u) in enumerate(urls.items())],
                          archive.LOG_FIELDS)
        # yesterday's log must not count for today
        common.append_csv(self.log / "2026-11-23.csv",
                          [{"date": "2026-11-23", "store": "a", "product_id": "3", "url": urls["error:paused"],
                            "sale_since": "2026-11-01", "result": "submitted", "job_id": "", "submitted_at": ""}],
                          archive.LOG_FIELDS)
        left = archive.todays_targets(self.DAY)
        self.assertEqual(sorted(t["url"] for t in left), sorted([urls["error:paused"], urls["rate-limited"]]))


class MergeLogsTest(unittest.TestCase):
    def row(self, url, at):
        return {"date": "2026-11-22", "store": "fox", "product_id": "1", "url": url, "sale_since": "2026-11-01",
                "result": "submitted", "job_id": "j" + at, "submitted_at": at}

    def test_keeps_rows_pushed_by_another_run_and_adds_only_new_ones(self):
        with tempfile.TemporaryDirectory() as d:
            repo, run = Path(d) / "repo", Path(d) / "run"
            a, b, c = self.row("u/a", "t1"), self.row("u/b", "t2"), self.row("u/c", "t3")
            # the run started from a checkout that had only row a; meanwhile another run pushed b
            common.append_csv(repo / "2026-11-22.csv", [a, b], archive.LOG_FIELDS)
            common.append_csv(run / "2026-11-22.csv", [a, c], archive.LOG_FIELDS)
            before = (repo / "2026-11-22.csv").read_bytes()
            self.assertEqual(archive.merge_logs(run, repo), 1)
            after = (repo / "2026-11-22.csv").read_bytes()
            self.assertTrue(after.startswith(before))  # existing rows untouched
            self.assertEqual([r["url"] for r in common.read_csv(repo / "2026-11-22.csv")], ["u/a", "u/b", "u/c"])
            self.assertEqual(archive.merge_logs(run, repo), 0)  # repeating the sync adds nothing
            self.assertEqual((repo / "2026-11-22.csv").read_bytes(), after)

    def test_creates_the_log_when_the_repo_has_none(self):
        with tempfile.TemporaryDirectory() as d:
            repo, run = Path(d) / "repo", Path(d) / "run"
            common.append_csv(run / "2026-11-23.csv", [self.row("u/a", "t1")], archive.LOG_FIELDS)
            self.assertEqual(archive.merge_logs(run, repo), 1)
            self.assertEqual(len(common.read_csv(repo / "2026-11-23.csv")), 1)


class SaverTest(unittest.TestCase):
    @mock.patch.object(archive.Saver, "_wait_capacity")  # asks the archive for the account's status; tested below
    def test_authed_responses(self, _capacity):
        with mock.patch.dict("os.environ", {"IA_ACCESS_KEY": "a", "IA_SECRET_KEY": "b"}):
            s = archive.Saver()
        seq = [FakeResp({"message": "You have already reached the limit of active sessions"}),
               FakeResp({"url": "u", "job_id": "spn2-1"})]
        with mock.patch.object(s.s, "post", side_effect=seq), mock.patch.object(archive.time, "sleep"), \
             mock.patch.object(s, "_throttle"):
            self.assertEqual(s.save("https://x/a"), ("submitted", "spn2-1"))
        with mock.patch.object(s.s, "post", return_value=FakeResp({"message": "You cannot make more than 100000 captures per day"})), \
             mock.patch.object(s, "_throttle"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(s.save("https://x/b"), ("daily-limit", ""))
                self.assertEqual(s.save("https://x/b2"), ("daily-limit", ""))
        self.assertFalse(s.stop.is_set())  # submit_all decides what to do: wait and try again later
        self.assertEqual(out.getvalue().count("100000 captures per day"), 1)  # the whole answer, once per run
        # the archive's real answer of 8 Dec 2026: a limit on bandwidth, not on the number of captures
        real = {"status": "error", "status_ext": "error:max-daily-bandwidth",
                "message": 'You have reached your daily bandwidth limit. Please email us at "info@archive.org" if you would like to discuss this more.'}
        with mock.patch.dict("os.environ", {"IA_ACCESS_KEY": "a", "IA_SECRET_KEY": "b"}):
            s2 = archive.Saver()
        for answer in (real, {"status": "error", "status_ext": "error:max-daily-bandwidth"}):
            with mock.patch.object(s2.s, "post", return_value=FakeResp(answer)), mock.patch.object(s2, "_throttle"), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(s2.save("https://x/d"), ("daily-limit", ""))
        msg = {"message": "The same snapshot had been made 69 hours, 47 minutes ago. You can make new capture of this URL after 72 hours."}
        out = io.StringIO()
        with mock.patch.object(s.s, "post", return_value=FakeResp(msg)), mock.patch.object(s, "_throttle"), \
             contextlib.redirect_stdout(out):
            self.assertEqual(s.save("https://x/c"), ("recent", ""))
            self.assertEqual(s.save("https://x/c2"), ("recent", ""))
            self.assertEqual(s.save("https://y/c"), ("recent", ""))
        # the job log gets the archive's whole answer once per site, to show how old the existing copy is
        self.assertEqual(out.getvalue().count("69 hours, 47 minutes"), 2)
        self.assertIn("archive answered for https://x/c:", out.getvalue())


    def test_full_error_answer_goes_to_the_job_log_once(self):
        with mock.patch.dict("os.environ", {"IA_ACCESS_KEY": "a", "IA_SECRET_KEY": "b"}):
            s = archive.Saver()
        text = "Please try again in ~1 min. Crawling this host is paused because of a long reason that the log cuts off."
        with mock.patch.object(s.s, "post", return_value=FakeResp({"message": text})), mock.patch.object(s, "_throttle"), \
                mock.patch.object(s, "_wait_capacity"), mock.patch("builtins.print") as out:
            first = s.save("https://x/a")
            self.assertEqual(s.save("https://x/b"), first)
        self.assertEqual(first, ("error:" + text.lower()[:60], ""))
        self.assertEqual(out.call_count, 1)
        self.assertIn("cuts off", out.call_args[0][0])


class SaverCapacityTest(unittest.TestCase):
    def test_waits_for_free_slot_and_stops_at_daily_limit(self):
        with mock.patch.dict("os.environ", {"IA_ACCESS_KEY": "a", "IA_SECRET_KEY": "b"}):
            s = archive.Saver()
        statuses = [FakeResp({"available": 0}), FakeResp({"available": 2, "daily_captures": 5, "daily_captures_limit": 100000})]
        with mock.patch.object(s.s, "get", side_effect=statuses), mock.patch.object(archive.time, "sleep"), \
             mock.patch.object(archive.time, "time", side_effect=__import__("itertools").count(0, 5)):
            s._wait_capacity()
        self.assertFalse(s.stop.is_set())
        s._status_at = 0
        with mock.patch.object(s.s, "get", return_value=FakeResp({"available": 3, "daily_captures": 100000, "daily_captures_limit": 100000})):
            s._wait_capacity()
        self.assertTrue(s.stop.is_set())

    def test_log_path_starts_from_repo_copy(self):
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(archive, "ARCHIVE_LOG", tmp / "repo"):
            common.append_csv(tmp / "repo" / "2026-01-01.csv", [{"date": "2026-01-01", "url": "u", "result": "submitted"}], archive.LOG_FIELDS)
            with mock.patch.dict("os.environ", {"ARCHIVE_LOG_DIR": str(tmp / "run")}):
                p = archive.log_path("2026-01-01")
        self.assertEqual(p, tmp / "run" / "2026-01-01.csv")
        self.assertEqual(len(common.read_csv(p)), 1)


class FakeSaver:
    """Answers like archive.Saver.save, from a function of (url, how many times it was asked)."""
    authed = False

    def __init__(self, answer):
        self.stop = archive.threading.Event()
        self.answer, self.asked = answer, []

    def save(self, url):
        self.asked.append(url)
        return self.answer(url, self.asked.count(url))


PAUSED = "error:please try again in ~1 min. crawling this host is paused bec"


class PausedHostTest(unittest.TestCase):
    """The Wayback Machine sometimes stops crawling one store's site; the run must go on with the others."""

    def setUp(self):
        self.log = Path(tempfile.mkdtemp()) / "2026-01-01.csv"
        self.batch = [{"store": "a", "product_id": str(i), "url": f"https://a.co.il/p{i}", "sale_since": "2025-12-01"} for i in range(40)]
        self.batch += [{"store": "b", "product_id": str(i), "url": f"https://b.co.il/p{i}", "sale_since": "2025-12-02"} for i in range(5)]

    def run_batch(self, saver, deadline=float("inf")):
        with mock.patch.object(archive.time, "sleep"):
            return archive.submit_all(self.batch, saver, self.log, "2026-01-01", deadline, workers=1)

    def test_other_stores_go_on_while_one_site_is_paused(self):
        saver = FakeSaver(lambda url, n: (PAUSED, "") if "a.co.il" in url else ("submitted", "j"))
        counts = self.run_batch(saver, deadline=archive.time.time() + 60)
        self.assertFalse(saver.stop.is_set())  # 40 pages of a paused site did not end the run
        self.assertEqual(counts, {"error": 1, "submitted": 5})
        rows = common.read_csv(self.log)
        self.assertEqual([r["store"] for r in rows], ["a"] + ["b"] * 5)  # the paused site's other pages are not logged
        self.assertEqual(len(saver.asked), 6)  # and were not sent to the Wayback Machine either

    def run_with_clock(self, saver, seconds_per_page=20, minutes=float("inf")):
        """Runs the batch on a fake clock: every request takes seconds_per_page, sleeping moves the clock."""
        now = [1000.0]
        answer = saver.answer

        def timed(url, n):
            now[0] += seconds_per_page
            return answer(url, n)

        saver.answer = timed
        with mock.patch.object(archive.time, "time", lambda: now[0]), \
                mock.patch.object(archive.time, "sleep", lambda s: now.__setitem__(0, now[0] + s)):
            return archive.submit_all(self.batch, saver, self.log, "2026-01-01", 1000.0 + 60 * minutes, workers=1)

    def test_paused_pages_are_tried_again_after_the_pause(self):
        saver = FakeSaver(lambda url, n: (PAUSED, "") if url.endswith("a.co.il/p0") and n == 1 else ("submitted", "j"))
        counts = self.run_with_clock(saver)
        self.assertEqual(counts, {"error": 1, "submitted": 44})
        rows = common.read_csv(self.log)
        self.assertEqual(sum(r["result"] == "submitted" for r in rows), 44)
        # the page that got the error stays due: todays_targets only skips submitted pages
        self.assertNotIn("https://a.co.il/p0", {r["url"] for r in rows if r["result"] == "submitted"})

    def test_paused_site_rejoins_before_the_other_stores_finish(self):
        # 300 pages of store b take 100 minutes; store a's pause lasts 15
        self.batch += [{"store": "b", "product_id": f"x{i}", "url": f"https://b.co.il/x{i}", "sale_since": "2025-12-03"} for i in range(300)]
        saver = FakeSaver(lambda url, n: (PAUSED, "") if url.endswith("a.co.il/p0") else ("submitted", "j"))
        self.run_with_clock(saver)
        stores = [r["store"] for r in common.read_csv(self.log) if r["result"] == "submitted"]
        self.assertEqual(stores.count("a"), 39)
        last_a = max(i for i, s in enumerate(stores) if s == "a")
        self.assertLess(last_a, 150)  # not after all 305 pages of b, as before

    def test_site_still_paused_costs_one_request_per_retry(self):
        self.batch += [{"store": "b", "product_id": f"x{i}", "url": f"https://b.co.il/x{i}", "sale_since": "2025-12-03"} for i in range(300)]
        saver = FakeSaver(lambda url, n: (PAUSED, "") if "a.co.il" in url else ("submitted", "j"))
        counts = self.run_with_clock(saver, minutes=110)
        asked_a = [u for u in saver.asked if "a.co.il" in u]
        self.assertEqual(counts["submitted"], 305)
        self.assertEqual(len(asked_a), len(set(asked_a)))  # an error is not repeated for the same page in this run
        self.assertGreaterEqual(len(asked_a), 4)  # tried again about every 15 minutes over 100 minutes
        self.assertLessEqual(len(asked_a), 9)  # one page each time, not the whole store

    def test_the_runs_limit_counts_pages_sent_not_pages_of_a_paused_site(self):
        # 40 pages of a paused site head the order; a limit of 4 must still reach store b behind them
        saver = FakeSaver(lambda url, n: (PAUSED, "") if "a.co.il" in url else ("submitted", "j"))
        with mock.patch.object(archive.time, "sleep"):
            counts = archive.submit_all(self.batch, saver, self.log, "2026-01-01", archive.time.time() + 60, workers=1, limit=4)
        self.assertEqual(counts, {"error": 1, "submitted": 3})
        self.assertEqual([r["store"] for r in common.read_csv(self.log)], ["a", "b", "b", "b"])
        self.assertEqual(len(saver.asked), 4)  # never more requests than the limit

    def test_main_does_not_cut_the_days_pages_before_the_run_knows_which_sites_are_paused(self):
        targets = [{"store": "a", "product_id": str(i), "url": f"https://a.co.il/p{i}", "sale_since": "2025-12-01"} for i in range(10)]
        with mock.patch.object(archive, "todays_targets", return_value=targets), \
                mock.patch.object(archive, "submit_all", return_value={}) as sub, \
                mock.patch.dict(archive.os.environ, {"MAX_SAVES": "3"}):
            archive.main()
        self.assertEqual(len(sub.call_args.args[0]), 10)
        self.assertEqual(sub.call_args.kwargs["limit"], 3)

    def test_run_still_stops_when_every_answer_is_an_error(self):
        saver = FakeSaver(lambda url, n: ("error:http-502", ""))
        counts = self.run_batch(saver)
        self.assertTrue(saver.stop.is_set())
        self.assertEqual(counts, {"error": 25})

    def test_archive_that_does_not_answer_is_waited_for_instead_of_ending_the_run(self):
        # as on 4 Dec 2026: no connection for the first hour of a five-hour run
        now = [1000.0]
        saver = FakeSaver(lambda url, n: ("error:ConnectTimeout", "") if now[0] < 1000.0 + 3600 else ("submitted", "j"))
        answer = saver.answer

        def timed(url, n):
            now[0] += 20
            return answer(url, n)

        saver.answer = timed
        with mock.patch.object(archive.time, "time", lambda: now[0]), \
                mock.patch.object(archive.time, "sleep", lambda s: now.__setitem__(0, now[0] + s)):
            counts = archive.submit_all(self.batch, saver, self.log, "2026-01-01", 1000.0 + 300 * 60, workers=1)
        self.assertFalse(saver.stop.is_set())
        self.assertEqual(counts["submitted"], 41)  # every page but the ones that got no answer, which stay due
        self.assertEqual(counts["error"], 4)  # one page after waits of 5, 10 and 20 minutes, not a stream of them
        self.assertEqual(len(saver.asked), 45)

    def test_archive_that_does_not_know_the_account_for_a_while_is_waited_for(self):
        # as on 6 Dec 2026: "you need to be logged in" to valid keys for six minutes, 17 pages lost
        now = [1000.0]
        said = "error:you need to be logged in to use save page now."
        saver = FakeSaver(lambda url, n: (said, "") if now[0] < 1000.0 + 360 else ("submitted", "j"))
        answer = saver.answer

        def timed(url, n):
            now[0] += 20
            return answer(url, n)

        saver.answer = timed
        with mock.patch.object(archive.time, "time", lambda: now[0]), \
                mock.patch.object(archive.time, "sleep", lambda s: now.__setitem__(0, now[0] + s)):
            counts = archive.submit_all(self.batch, saver, self.log, "2026-01-01", 1000.0 + 300 * 60, workers=1)
        self.assertFalse(saver.stop.is_set())
        self.assertLessEqual(counts["error"], 2)  # one page, a wait of 5 minutes, one more
        self.assertEqual(counts["submitted"] + counts["error"], len(saver.asked))
        self.assertFalse(archive.unreachable("error:http-502"))  # an answer that is an error still counts towards giving up

    def test_archive_that_answers_with_a_server_error_for_a_while_is_waited_for(self):
        # as on 8 Dec 2026: 503 for four minutes, 15 pages in a row lost (each asked four times); 25 would have ended the run
        now = [1000.0]
        saver = FakeSaver(lambda url, n: ("http-503", "") if now[0] < 1000.0 + 600 else ("submitted", "j"))
        answer = saver.answer

        def timed(url, n):
            now[0] += 20
            return answer(url, n)

        saver.answer = timed
        with mock.patch.object(archive.time, "time", lambda: now[0]), \
                mock.patch.object(archive.time, "sleep", lambda s: now.__setitem__(0, now[0] + s)):
            counts = archive.submit_all(self.batch, saver, self.log, "2026-01-01", 1000.0 + 300 * 60, workers=1)
        self.assertFalse(saver.stop.is_set())
        self.assertLessEqual(counts["http-503"], 2)  # one page, a wait of 5 minutes, one more
        self.assertEqual(counts["submitted"] + counts["http-503"], len(saver.asked))
        self.assertTrue(archive.unreachable("http-502"))
        self.assertFalse(archive.unreachable("http-403"))  # a refusal is an answer and still counts towards giving up
        self.assertFalse(archive.unreachable("rate-limited"))

    def test_run_that_ends_during_a_stop_does_not_blame_paused_sites(self):
        # as on 25 Dec 2026: a 503, then a page sent before it is taken ("answers again"), and the run's
        # time ends inside the 5-minute stop; the job log said "5907 pages of paused sites were not submitted"
        both = archive.threading.Barrier(2, timeout=5)

        def answer(url, n):
            if len(saver.asked) <= 2:
                both.wait()
            if url.endswith("/p0"):
                return ("http-503", "")
            for _ in range(500):  # answered only after the 503 is logged
                if self.log.exists() and "http-503" in self.log.read_text():
                    break
                archive.threading.Event().wait(0.01)
            return ("submitted", "j")

        saver = FakeSaver(answer)
        out = io.StringIO()
        with mock.patch.object(archive.time, "time", lambda: 1000.0), contextlib.redirect_stdout(out), \
                mock.patch.object(archive.time, "sleep"):
            counts = archive.submit_all(self.batch, saver, self.log, "2026-01-01", 1000.0 + 60, workers=2)
        self.assertEqual(counts, {"http-503": 1, "submitted": 1})
        self.assertIn("answers again", out.getvalue())
        self.assertIn("the run's time was over during a stop", out.getvalue())
        self.assertIn("43 pages stay due", out.getvalue())
        self.assertNotIn("paused sites", out.getvalue())

    def test_archive_that_never_answers_costs_a_few_requests_and_ends_with_the_runs_time(self):
        saver = FakeSaver(lambda url, n: ("error:ConnectionError", ""))
        counts = self.run_with_clock(saver, minutes=300)
        self.assertFalse(saver.stop.is_set())
        self.assertLessEqual(counts["error"], 13)  # 5, 10, 20 minutes, then every 30
        self.assertEqual(len(common.read_csv(self.log)), counts["error"])  # each try is logged, as before

    def test_daily_limit_is_waited_out_instead_of_ending_the_run(self):
        # as on 5 Dec 2026: the limit met in the evening; here it is lifted two hours into a five-hour run
        now = [1000.0]

        def answer(url, n):
            now[0] += 20
            return ("daily-limit", "") if now[0] < 1000.0 + 7200 else ("submitted", "j")

        saver = FakeSaver(answer)
        out = io.StringIO()
        with mock.patch.object(archive.time, "time", lambda: now[0]), contextlib.redirect_stdout(out), \
                mock.patch.object(archive.time, "sleep", lambda s: now.__setitem__(0, now[0] + s)):
            counts = archive.submit_all(self.batch, saver, self.log, "2026-01-01", 1000.0 + 300 * 60, workers=1)
        self.assertFalse(saver.stop.is_set())
        self.assertEqual(counts["daily-limit"], 4)  # one page every 30 minutes, not a stream of them
        self.assertEqual(counts["submitted"], 41)  # the rest, once the archive takes pages again
        self.assertIn("takes pages again", out.getvalue())
        self.assertEqual(sum(r["result"] == "daily-limit" for r in common.read_csv(self.log)), 4)  # logged, so still due

    def test_daily_limit_that_is_not_lifted_costs_a_request_every_half_hour(self):
        saver = FakeSaver(lambda url, n: ("daily-limit", ""))
        counts = self.run_with_clock(saver, minutes=300)
        self.assertFalse(saver.stop.is_set())
        self.assertEqual(counts, {"daily-limit": 10})

    def test_host_pause_expires(self):
        hosts = archive.HostPauses(minutes=15)
        with mock.patch.object(archive.time, "time", return_value=1000.0):
            hosts.pause("https://a.co.il/p1")
            self.assertTrue(hosts.paused("https://a.co.il/p2"))
            self.assertFalse(hosts.paused("https://b.co.il/p1"))
            self.assertEqual(hosts.seconds_left(["https://a.co.il/p3"]), 900.0)
        with mock.patch.object(archive.time, "time", return_value=1901.0):
            self.assertFalse(hosts.paused("https://a.co.il/p2"))
            self.assertEqual(hosts.seconds_left(["https://a.co.il/p3"]), 0.0)

    def test_pauses_in_a_row_get_longer_until_a_page_is_saved(self):
        hosts = archive.HostPauses(minutes=15, max_minutes=60)
        now = [1000.0]
        with mock.patch.object(archive.time, "time", lambda: now[0]):
            waits = []
            for _ in range(4):
                waits.append(hosts.pause("https://a.co.il/p1"))
                self.assertLess(hosts.pause("https://a.co.il/p2"), waits[-1] + 1)  # a second answer during the pause changes nothing
                now[0] += waits[-1] + 1
            self.assertEqual(waits, [900, 1800, 3600, 3600])
            self.assertEqual(hosts.pause("https://b.co.il/p1"), 900)  # every site has its own count
            now[0] += 5000
            hosts.saved("https://a.co.il/p1")
            self.assertTrue(hosts.on_trial("https://a.co.il/p1"))  # still one page at a time
            self.assertEqual(hosts.pause("https://a.co.il/p3"), 900)


class LateFailureTest(unittest.TestCase):
    """The archive can accept a page and fail the capture a moment later because the site is paused.
    The run asks what became of accepted requests and treats that as a pause too."""

    setUp = PausedHostTest.setUp  # the same batch: 40 pages of store a, then 5 of store b
    run_with_clock = PausedHostTest.run_with_clock

    def saver(self, outcome):
        s = FakeSaver(lambda url, n: ("submitted", "job:" + url))
        s.authed, s.asked_jobs = True, []

        def ask(job):
            s.asked_jobs.append(job)
            return outcome(job[4:], s.asked_jobs.count(job))

        s.outcome = ask
        return s

    def more_of_b(self):
        self.batch += [{"store": "b", "product_id": f"x{i}", "url": f"https://b.co.il/x{i}", "sale_since": "2025-12-03"} for i in range(300)]

    def test_site_whose_captures_fail_gets_one_page_per_pause(self):
        self.more_of_b()
        saver = self.saver(lambda url, n: "paused" if "a.co.il" in url else "saved")
        counts = self.run_with_clock(saver, minutes=110)
        asked_a = [u for u in saver.asked if "a.co.il" in u]
        self.assertEqual(sum("b.co.il" in u for u in saver.asked), 305)  # the other store is not held up
        self.assertLessEqual(len(asked_a), 12)  # a few before the first answer, then one per 15 minutes; not all 40
        self.assertGreaterEqual(len(asked_a), 5)
        # the log is left as it was: every accepted request is a "submitted" row
        self.assertEqual(counts, {"submitted": 305 + len(asked_a)})
        self.assertEqual({r["result"] for r in common.read_csv(self.log)}, {"submitted"})

    def test_site_that_was_paused_stays_at_one_page_at_a_time_when_captures_are_saved_again(self):
        self.more_of_b()
        failing = {f"https://a.co.il/p{i}" for i in range(6)}
        saver = self.saver(lambda url, n: "paused" if url in failing else "saved")
        self.run_with_clock(saver)
        stores = [r["store"] for r in common.read_csv(self.log)]
        self.assertEqual(stores.count("a"), 40)  # every page of the site is sent in the end
        last_b = max(i for i, s in enumerate(stores) if s == "b")
        after = "".join(stores[stores.index("b"):last_b])  # from the first pause on, while the other store has pages
        self.assertNotIn("aa", after)  # never two pages of the site in a row: each waits for the one before
        self.assertIn("bbbbb", after)  # the store that was never paused is not slowed

    def test_trial_page_waits_for_its_answer_and_a_slow_answer_is_given_up(self):
        self.batch = self.batch[:40]  # store a only
        saver = self.saver(lambda url, n: "paused" if url.endswith("/p0") else "pending")
        self.run_with_clock(saver, minutes=60)
        asked_a = saver.asked
        # after the pause: one page, its answer awaited up to OUTCOME_TRIES times, then the next page
        self.assertLessEqual(len(asked_a), 4 + 45 * 60 // (archive.OUTCOME_AFTER + (archive.OUTCOME_TRIES - 1) * archive.OUTCOME_AGAIN))
        self.assertGreaterEqual(len(asked_a), 10)  # but the site is not stuck for good
        self.assertTrue(all(saver.asked_jobs.count(j) <= archive.OUTCOME_TRIES for j in set(saver.asked_jobs)))

    def test_saver_reads_the_archives_answer_about_a_job(self):
        with mock.patch.dict("os.environ", {"IA_ACCESS_KEY": "a", "IA_SECRET_KEY": "b"}):
            s = archive.Saver()
        late = {"status": "error", "message": "Job failed.",
                "status_ext": "please try again in ~10 min. crawling this host is paused because they notified us that they are overloaded right now. (http status=429)"}
        for answer, want in ((late, "paused"), ({"status": "success", "http_status": 200}, "saved"), ({"status": "success"}, "saved"),
                             ({"status": "success", "http_status": 429}, "failed"), ({"status": "pending"}, "pending"),
                             ({"status": "error", "status_ext": "error:not-found"}, "failed"), ({}, "pending"), ([], "pending")):
            with mock.patch.object(s.s, "get", return_value=FakeResp(answer)) as get:
                self.assertEqual(s.outcome("spn2-1"), want, answer)
            self.assertEqual(get.call_args[0][0], "https://web.archive.org/save/status/spn2-1")
        with mock.patch.object(s.s, "get", side_effect=archive.requests.ConnectionError()):
            self.assertEqual(s.outcome("spn2-1"), "pending")

    def test_site_that_refuses_the_archives_crawler_is_set_aside_like_a_paused_one(self):
        with mock.patch.dict("os.environ", {"IA_ACCESS_KEY": "a", "IA_SECRET_KEY": "b"}):
            s = archive.Saver()
        refused = {"status": "error", "status_ext": "error:no-request",
                   "message": "The target server blocks access to https://a.co.il/p1. (HTTP status=403)"}
        with mock.patch.object(s.s, "get", return_value=FakeResp(refused)):
            self.assertEqual(s.outcome("spn2-1"), "blocked")

        self.more_of_b()
        saver = self.saver(lambda url, n: "blocked" if "a.co.il" in url else "saved")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            counts = self.run_with_clock(saver, minutes=110)
        asked_a = [u for u in saver.asked if "a.co.il" in u]
        self.assertEqual(sum("b.co.il" in u for u in saver.asked), 305)  # the other store is not held up
        self.assertLessEqual(len(asked_a), 12)  # a few before the first answer, then one per wait; not all 40
        self.assertGreaterEqual(len(asked_a), 5)
        self.assertEqual(counts, {"submitted": 305 + len(asked_a)})  # the data log is left as it was
        self.assertIn("a.co.il: a capture failed because the site refused the archive's crawler; its pages wait 15 minutes", out.getvalue())
        self.assertRegex(out.getvalue(), r"\n  a: blocked \d+\n")  # counted by its own name in the job log

    def test_job_log_says_why_captures_failed(self):
        with mock.patch.dict("os.environ", {"IA_ACCESS_KEY": "a", "IA_SECRET_KEY": "b"}):
            s = archive.Saver()
        for job, answer, why in (("j1", {"status": "success", "http_status": 404}, "the store answered 404"),
                                 ("j2", {"status": "error", "status_ext": "error:not-found", "message": "Nothing at https://a.co.il/p1 now"}, "error:not-found Nothing at the page now"),
                                 ("j3", {"status": "error"}, "no reason given")):
            with mock.patch.object(s.s, "get", return_value=FakeResp(answer)):
                self.assertEqual(s.outcome(job), "failed")
            self.assertEqual(s.why[job], why)
        paused = {"status": "error", "status_ext": "crawling this host is paused because they are overloaded"}
        with mock.patch.object(s.s, "get", return_value=FakeResp(paused)):
            self.assertEqual(s.outcome("j4"), "paused")
        self.assertNotIn("j4", s.why)  # a paused site is counted on its own

        saver = self.saver(lambda url, n: "failed")  # 40 pages of store a, then 5 of store b
        saver.why = {"job:" + t["url"]: "the store answered 404" for t in self.batch[:30]}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_with_clock(saver)
        self.assertIn("why captures failed (other than a paused site):\n  a: the store answered 404 30, no reason given 10\n", out.getvalue())
        self.assertEqual(saver.why, {})
        self.assertEqual({r["result"] for r in common.read_csv(self.log)}, {"submitted"})  # the data log is unchanged


class SnapshotCheckTest(unittest.TestCase):
    """checks/snapshots.py: the parts that need no network."""

    def test_price_is_found_however_it_is_written(self):
        from checks import snapshots
        for html in ("<s>4,258.00 ₪</s>", "was 4258 nis", '"compare_at_price":425800,', "<b>4258.00</b>"):
            self.assertTrue(snapshots.find_number(html, "4258.00")[0], html)
        self.assertTrue(snapshots.find_number("now 29.9!", "29.90")[0])

    def test_price_inside_a_longer_number_is_not_a_match(self):
        from checks import snapshots
        for html in ("sku 142580", "14258", "4258.50", "4,258,000", "id=9425800", "b7b8-4258-9cb5", "max-width: 4258px"):
            self.assertEqual(snapshots.find_number(html, "4258.00")[0], "", html)

    def test_number_next_to_a_currency_sign_is_preferred_and_a_bare_one_is_marked(self):
        from checks import snapshots
        html = "font-weight:300;" + " " * 80 + "<del>&#8362;300</del>" + " " * 80 + "<b>99 ₪</b>"
        ctx, strong = snapshots.find_number(html, "300.00")
        self.assertTrue(strong)
        self.assertIn("&#8362;300", ctx)
        self.assertEqual(snapshots.verdict(html, "99.00", "300.00")[0], "both")
        self.assertEqual(snapshots.verdict("font-weight:300;" + " " * 80 + "<b>99 ₪</b>", "99.00", "300.00")[0], "both?")

    def test_a_keyless_question_about_a_request_is_not_reported_as_a_refusal(self):
        from checks import snapshots
        said = snapshots.request_state({"status": "error", "message": "You need to be logged in to use Save Page Now."})
        self.assertNotIn("logged in", said)
        self.assertIn("keys", said)
        self.assertEqual(snapshots.request_state({"status": "error", "status_ext": "error:host-crawling-paused"}), "error error:host-crawling-paused")

    def test_verdict_names_which_prices_are_on_the_page(self):
        from checks import snapshots
        self.assertEqual(snapshots.verdict("<s>64.90 ₪</s> <b>19.90 ₪</b>", "19.90", "64.90")[0], "both")
        self.assertEqual(snapshots.verdict("<b>19.90</b>", "19.90", "64.90")[0], "price")
        self.assertEqual(snapshots.verdict("<s>₪64.90</s>", "19.90", "64.90")[0], "before")
        self.assertEqual(snapshots.verdict("<div id=app></div>", "19.90", "64.90")[0], "neither")

    def test_price_on_a_day_is_the_last_change_up_to_that_day(self):
        from checks import snapshots
        hist = [{"date": "2026-10-27", "product_id": "a", "price": "10.00", "compare_at": "20.00"},
                {"date": "2026-11-05", "product_id": "b", "price": "1.00", "compare_at": ""},
                {"date": "2026-11-10", "product_id": "a", "price": "12.00", "compare_at": "20.00"}]
        self.assertEqual(snapshots.price_on(hist, "a", "2026-11-09"), ("10.00", "20.00"))
        self.assertEqual(snapshots.price_on(hist, "a", "2026-11-10"), ("12.00", "20.00"))
        self.assertEqual(snapshots.price_on(hist, "a", "2026-10-26"), ("", ""))

    def test_sample_is_long_discounts_with_a_submitted_page(self):
        from checks import snapshots
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            row = dict(title="", price="5.00", compare_at="9.00", on_sale="1", discount_pct="44",
                       first_seen="2026-10-27", last_seen="2026-11-25", sale_since="2026-10-27", last_full_price_seen="")
            cur = [dict(row, product_id="1", url="https://s/1"),
                   dict(row, product_id="2", url="https://s/2", sale_since="2026-11-16"),   # restarted
                   dict(row, product_id="3", url="https://s/3"),                             # never submitted
                   dict(row, product_id="4", url="https://s/4", last_seen="2026-11-09"),     # gone
                   dict(row, product_id="5", url="https://s/5")]
            common.write_csv(d / "cur" / "s.csv", cur, common.CURRENT_FIELDS)
            log = [dict(date="2026-11-20", store="s", product_id=p, url=f"https://s/{p}", sale_since="", result=r,
                        job_id="", submitted_at="") for p, r in (("1", "submitted"), ("2", "submitted"), ("3", "error:x"),
                                                                 ("4", "submitted"), ("5", "submitted"))]
            common.write_csv(d / "log" / "2026-11-20.csv", log, archive.LOG_FIELDS)
            with mock.patch.object(snapshots, "CURRENT", d / "cur"), mock.patch.object(snapshots, "ARCHIVE_LOG", d / "log"), \
                    mock.patch.object(snapshots, "load_stores", lambda: [{"id": "s"}]):
                got = snapshots.pick_sample(5, "2026-10-27", "2026-11-25")
                self.assertEqual(sorted(t["product_id"] for t in got), ["1", "5"])
                self.assertEqual(len(snapshots.pick_sample(1, "2026-10-27", "2026-11-25")), 1)

    def test_store_without_a_day_one_discount_is_sampled_by_its_longest_discounts(self):
        from checks import snapshots
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            row = dict(title="", price="5.00", compare_at="9.00", on_sale="1", discount_pct="44",
                       first_seen="2026-10-27", last_seen="2026-12-20", sale_since="2026-12-13", last_full_price_seen="")
            cur = [dict(row, product_id="1", url="https://s/1"),
                   dict(row, product_id="2", url="https://s/2", sale_since="2026-12-01"),   # the longest
                   dict(row, product_id="3", url="https://s/3", sale_since="2026-12-01"),   # submitted before this discount began
                   dict(row, product_id="4", url="https://s/4", sale_since="2026-11-02"),   # never submitted
                   dict(row, product_id="5", url="https://s/5", sale_since="2026-11-02", on_sale="0"),
                   dict(row, product_id="6", url="https://s/6", sale_since="2026-12-04")]
            common.write_csv(d / "cur" / "s.csv", cur, common.CURRENT_FIELDS)
            log = lambda day, ids: common.write_csv(d / "log" / f"{day}.csv", [dict(
                date=day, store="s", product_id=p, url=f"https://s/{p}", sale_since="", result="submitted", job_id="j" + p,
                submitted_at="") for p in ids], archive.LOG_FIELDS)
            log("2026-11-20", "35")
            log("2026-12-19", "126")
            with mock.patch.object(snapshots, "CURRENT", d / "cur"), mock.patch.object(snapshots, "ARCHIVE_LOG", d / "log"), \
                    mock.patch.object(snapshots, "load_stores", lambda: [{"id": "s"}]):
                got = snapshots.pick_sample(2, "2026-10-27", "2026-12-20")
                self.assertEqual([t["product_id"] for t in got], ["2", "6"])
                self.assertEqual([t["since"] for t in got], ["2026-12-01", "2026-12-04"])
                self.assertEqual(got[0]["job_id"], "j2")
                # one day-one discount with a submitted page is enough for the store to be sampled the usual way
                cur.append(dict(row, product_id="7", url="https://s/7", sale_since="2026-10-27"))
                common.write_csv(d / "cur" / "s.csv", cur, common.CURRENT_FIELDS)
                log("2026-12-20", "7")
                got = snapshots.pick_sample(2, "2026-10-27", "2026-12-20")
                self.assertEqual([t["product_id"] for t in got], ["7"])
                self.assertNotIn("since", got[0])
                # store ids given after the number limit the sample to those stores
                self.assertEqual(len(snapshots.pick_sample(2, "2026-10-27", "2026-12-20", {"s"})), 1)
                self.assertEqual(snapshots.pick_sample(2, "2026-10-27", "2026-12-20", {"other"}), [])
                # a day limits the sample to discounts that began on it and were submitted since,
                # even when the store has day-one discounts
                got = snapshots.pick_sample(5, "2026-10-27", "2026-12-20", None, "2026-12-01")
                self.assertEqual([(t["product_id"], t["since"]) for t in got], [("2", "2026-12-01")])
                self.assertEqual(snapshots.pick_sample(5, "2026-10-27", "2026-12-20", None, "2026-12-02"), [])

    def test_newest_copy_comes_with_its_stored_size(self):
        from checks import snapshots

        class Answer:
            status_code = 200

            def __init__(self, rows):
                self.text, self.rows = "x" if rows else "", rows

            def raise_for_status(self):
                pass

            def json(self):
                return self.rows

        class Session:
            def __init__(self, rows):
                self.rows, self.params = rows, None

            def get(self, url, params=None, timeout=None):
                self.params = params
                return Answer(self.rows)

        s = Session([["timestamp", "length"], ["20261101000000", "900"], ["20261208101500", "412345"]])
        self.assertEqual(snapshots.latest_snapshot(s, "https://s/1", "2026-10-27"), ("20261208101500", 412345))
        self.assertEqual(s.params["filter"], "statuscode:200")  # only good copies are weighed
        self.assertEqual(snapshots.latest_snapshot(Session([]), "https://s/1", "2026-10-27"), ("", 0))
        self.assertEqual(snapshots.latest_snapshot(Session([["timestamp", "length"], ["20261208101500", "-"]]), "u", "2026-10-27"),
                         ("20261208101500", 0))  # a copy without a size is still a copy

    def test_a_busy_archive_is_asked_again_and_a_failure_names_the_answer(self):
        import requests
        from checks import snapshots

        class Answer:
            def __init__(self, code):
                self.status_code = code

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise requests.HTTPError(response=self)

        class Session:
            def __init__(self, codes):
                self.codes, self.asked = list(codes), 0

            def get(self, url, **kw):
                self.asked += 1
                return Answer(self.codes.pop(0))

        waits = []
        with mock.patch.object(snapshots.time, "sleep", waits.append), mock.patch.object(snapshots, "waited", 0):
            s = Session([503, 429, 200])
            self.assertEqual(snapshots.fetch(s, "u").status_code, 200)
            self.assertEqual((s.asked, waits), (3, [20, 60]))
            s = Session([503, 503, 503, 200])
            with self.assertRaises(requests.HTTPError) as c:
                snapshots.fetch(s, "u")
            self.assertEqual(s.asked, 3)  # twice more, then give up
            self.assertEqual(snapshots.failure(c.exception), "failed:HTTP 503")
            s = Session([404, 200])
            with self.assertRaises(requests.HTTPError) as c:
                snapshots.fetch(s, "u")
            self.assertEqual(s.asked, 1)  # a real "no" is not asked again
            with mock.patch.object(snapshots, "waited", snapshots.RETRY_BUDGET):  # the run's waiting is used up
                s = Session([503, 200])
                with self.assertRaises(requests.HTTPError):
                    snapshots.fetch(s, "u")
                self.assertEqual(s.asked, 1)
        self.assertEqual(snapshots.failure(requests.ConnectionError()), "failed:ConnectionError")

    def test_weights_are_medians_per_store_heaviest_first(self):
        from checks import snapshots
        got = snapshots.weight_lines({"light": [2048, 4096, 1024], "heavy": [1024 * 400, 1024 * 600]})
        self.assertEqual(got[2:], ["| heavy | 2 | 500 | 600 |", "| light | 3 | 2 | 4 |"])

    def test_stores_without_a_weighed_copy_get_other_on_sale_pages(self):
        from checks import snapshots
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            row = dict(title="", price="5.00", compare_at="9.00", on_sale="1", discount_pct="44",
                       first_seen="2026-10-27", last_seen="2026-11-25", sale_since="2026-11-30", last_full_price_seen="")
            for store in ("a", "b"):
                common.write_csv(d / f"{store}.csv", [dict(row, product_id="1", url=f"https://{store}/1"),
                                                      dict(row, product_id="2", url=f"https://{store}/2"),
                                                      dict(row, product_id="3", url=f"https://{store}/3", on_sale="0")],
                                 common.CURRENT_FIELDS)
            with mock.patch.object(snapshots, "CURRENT", d), \
                    mock.patch.object(snapshots, "load_stores", lambda: [{"id": "a"}, {"id": "b"}, {"id": "never-collected"}]):
                got = snapshots.unweighed_pages(5, {"a"})
                self.assertEqual(sorted(t["url"] for t in got), ["https://b/1", "https://b/2"])
                self.assertEqual({t["store"] for t in snapshots.unweighed_pages(5, set(), {"a"})}, {"a"})
                self.assertEqual(len(snapshots.unweighed_pages(1, set())), 2)


class FullPriceDaysTest(unittest.TestCase):
    """checks/snapshots.py, mode "break": copies from days between a bulk end and a restart."""

    H = lambda self, *rows: [dict(zip(("date", "product_id", "price", "compare_at"), r)) for r in rows]

    def test_only_products_at_full_price_on_every_day_of_the_range_are_taken(self):
        from checks import snapshots
        hist = self.H(
            ("2026-10-27", "back", "80.00", "100.00"), ("2026-12-02", "back", "100.00", ""), ("2026-12-07", "back", "80.00", "100.00"),
            ("2026-10-27", "gone", "80.00", "100.00"), ("2026-12-02", "gone", "100.00", "100.00"),
            ("2026-10-27", "late", "80.00", "100.00"), ("2026-12-03", "late", "100.00", ""),      # still on sale on the first day
            ("2026-10-27", "early", "80.00", "100.00"), ("2026-12-02", "early", "100.00", ""), ("2026-12-05", "early", "70.00", "100.00"),
            ("2026-10-27", "never", "100.00", ""), ("2026-12-02", "never", "110.00", ""),         # was not on sale before
            ("2026-12-02", "new", "100.00", ""),                                                  # first seen in the range
        )
        got = snapshots.full_price_periods(hist, "2026-12-02", "2026-12-06")
        self.assertEqual(got, {"back": {"sale": "80.00", "before": "100.00", "back": "2026-12-07"},
                               "gone": {"sale": "80.00", "before": "100.00", "back": ""}})

    def test_our_address_and_the_archives_spelling_of_it_compare_equal(self):
        from checks import snapshots
        ours = "https://www.fox.co.il/products/גרביון-1"
        for theirs in ("http://fox.co.il:80/products/%D7%92%D7%A8%D7%91%D7%99%D7%95%D7%9F-1/?variant=3",
                       "https://WWW.FOX.co.il/products/גרביון-1#x", "fox.co.il/products/גרביון-1"):
            self.assertEqual(snapshots.url_key(theirs), snapshots.url_key(ours), theirs)
        self.assertNotEqual(snapshots.url_key("https://fox.co.il/products/גרביון-12"), snapshots.url_key(ours))
        self.assertEqual(snapshots.store_prefix({"platform": "shopify", "base": "https://www.fox.co.il"}), "www.fox.co.il/products/")
        self.assertEqual(snapshots.store_prefix({"platform": "magento", "base": "https://www.betili-shop.com"}), "www.betili-shop.com/")

    def test_the_copy_nearest_the_middle_of_the_range_is_read(self):
        from checks import snapshots
        copies = [("20261202031500", "a"), ("20261204120000", "b"), ("20261206230000", "c")]
        self.assertEqual(snapshots.middle_copy(copies, "2026-12-02", "2026-12-06"), ("20261204120000", "b"))
        self.assertEqual(snapshots.middle_copy(copies[:1], "2026-12-02", "2026-12-06"), copies[0])

    def test_verdict_for_a_copy_from_a_day_at_full_price(self):
        from checks import snapshots
        v = lambda html: snapshots.break_verdict(html, "100.00", "80.00")[0]
        self.assertEqual(v('<span class="price">₪100.00</span>'), "full")
        self.assertEqual(v('<s>₪100.00</s> <b>₪80.00</b>'), "sale")
        self.assertEqual(v('<span class="price">₪100.00</span>' + " " * 80 + "margin: 80;"), "full?")
        self.assertEqual(v("x 100 y"), "full?")
        self.assertEqual(v("margin: 80;"), "sale?")
        self.assertEqual(v("<html></html>"), "neither")

    def test_verdict_when_the_before_price_went_and_the_price_stayed(self):
        # Factory 54, 11 and 14 Dec 2026: the price charged is unchanged, only the label is gone,
        # so the copy is told apart by whether the earlier "before" price is still on it.
        from checks import snapshots
        v = lambda html: snapshots.break_verdict(html, "279.90", "279.90", "299.90")[0]
        self.assertEqual(v('<span class="price">₪279.90</span>'), "full")
        self.assertEqual(v('<s class="compare">₪299.90</s> <b>₪279.90</b>'), "sale")
        self.assertEqual(v('"price":27990,"compare_at_price":29990'), "sale")
        self.assertEqual(v('"price":27990,"compare_at_price":27990'), "full")
        self.assertEqual(v('<span class="price">₪279.90</span>' + " " * 80 + "width: 299.9;"), "full?")
        self.assertEqual(v("<html></html>"), "neither")
        # a price that rose to the "before" price is judged as before, whatever the third number
        self.assertEqual(snapshots.break_verdict('<b>₪80.00</b>', "100.00", "80.00", "100.00")[0], "sale")
        self.assertEqual(snapshots.break_verdict('<b>₪100.00</b>', "100.00", "80.00", "100.00")[0], "full")

    def test_a_copy_of_the_page_itself_is_preferred_to_a_copy_of_a_variant(self):
        from checks import snapshots
        page, variant = ("20261214190000", "https://x.co.il/products/a"), ("20261215120000", "https://x.co.il/products/a?variant=7")
        self.assertEqual(snapshots.plain_copies([page, variant]), [page])
        self.assertEqual(snapshots.plain_copies([variant]), [variant])

    def test_periods_are_read_from_the_command_line(self):
        from checks import snapshots
        self.assertEqual(snapshots.parse_periods("foxhome 2026-12-02 2026-12-06; betili 2026-12-01 2026-12-03 5".split()),
                         ([("foxhome", "2026-12-02", "2026-12-06"), ("betili", "2026-12-01", "2026-12-03")], 5))
        self.assertEqual(snapshots.parse_periods(["fox", "2026-11-08", "2026-11-15"]), ([("fox", "2026-11-08", "2026-11-15")], 20))
        for bad in (["fox", "2026-11-08"], ["fox", "2026-11-15", "2026-11-08"], ["fox", "8.11", "15.11"], []):
            with self.assertRaises(SystemExit):
                snapshots.parse_periods(bad)

    def test_copies_made_by_anyone_are_found_with_one_index_lookup_per_store(self):
        from checks import snapshots
        asked = []

        class R:
            status_code, text = 200, "x"
            def __init__(self, rows): self.rows = rows
            def json(self): return self.rows
            def raise_for_status(self): pass

        class S:
            def get(self, url, **kw):
                asked.append(kw["params"])
                return R([["timestamp", "original"],
                          ["20261204101010", "https://www.foxhome.co.il/products/a?variant=1"],
                          ["20261203101010", "http://foxhome.co.il/products/a"],
                          ["20261204101010", "https://www.foxhome.co.il/products/b"]])
        copies, cut = snapshots.copies_between(S(), "www.foxhome.co.il/products/", "2026-12-02", "2026-12-06")
        self.assertEqual(len(asked), 1)
        self.assertEqual((asked[0]["matchType"], asked[0]["from"], asked[0]["to"], asked[0]["filter"]),
                         ("prefix", "20261202", "20261206", "statuscode:200"))
        self.assertEqual([ts for ts, _ in copies["foxhome.co.il/products/a"]], ["20261203101010", "20261204101010"])
        self.assertEqual(len(copies["foxhome.co.il/products/b"]), 1)
        self.assertFalse(cut)

    def test_a_short_list_of_pages_is_looked_up_one_by_one(self):
        from checks import snapshots
        asked = []

        class R:
            status_code, text = 200, "x"
            def __init__(self, rows, code=200): self.rows, self.status_code = rows, code
            def json(self): return self.rows
            def raise_for_status(self):
                if self.status_code >= 400:
                    raise snapshots.requests.HTTPError(response=self)

        class S:
            def get(self, url, **kw):
                asked.append(kw["params"])
                page = kw["params"]["url"]
                if page.endswith("/c"):
                    return R([], 404)
                if page.endswith("/b"):
                    return R([["timestamp", "original"]])
                return R([["timestamp", "original"], ["20261216101010", "https://www.megasport.co.il/products/a"],
                          ["20261215101010", "https://www.megasport.co.il/products/a"]])
        with mock.patch.object(snapshots.time, "sleep"):
            copies = snapshots.copies_of_pages(S(), ["https://www.megasport.co.il/products/" + x for x in "abc"],
                                               "2026-12-15", "2026-12-17")
        self.assertEqual(len(asked), 3)
        self.assertNotIn("matchType", asked[0])
        self.assertEqual((asked[0]["from"], asked[0]["to"], asked[0]["filter"]), ("20261215", "20261217", "statuscode:200"))
        self.assertEqual([ts for ts, _ in copies["megasport.co.il/products/a"]], ["20261215101010", "20261216101010"])
        self.assertEqual(copies["megasport.co.il/products/b"], [])   # answered: no copy
        self.assertNotIn("megasport.co.il/products/c", copies)        # not answered: left out

    def test_an_empty_store_wide_answer_is_followed_by_lookups_of_single_pages(self):
        from checks import snapshots
        asked, out = [], []

        class R:
            status_code = 200
            def __init__(self, rows=None, text="x"): self.rows, self.text = rows, text
            def json(self): return self.rows
            def raise_for_status(self): pass

        class S:
            headers = {}
            def get(self, url, **kw):
                params = kw.get("params")
                if params is None:   # the saved page itself
                    return R(text='<span class="price">₪100.00</span>')
                asked.append(params)
                if params.get("matchType") == "prefix":
                    return R([["timestamp", "original"]])   # the index lists nothing for the store
                if params["url"].endswith("/sent"):
                    return R([["timestamp", "original"], ["20261228003000", "https://shop.example/products/sent"]])
                return R([["timestamp", "original"]])

        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            hist = [("2026-12-20", pid, "80.00", "100.00") for pid in ("1", "2", "3")] + \
                   [("2026-12-28", pid, "100.00", "") for pid in ("1", "2", "3")]
            common.append_csv(d / "hist" / "shop.csv", [dict(zip(("date", "product_id", "price", "compare_at"), r)) for r in hist],
                              ["date", "product_id", "price", "compare_at"])
            common.append_csv(d / "cur" / "shop.csv", [{"product_id": pid, "url": f"https://shop.example/products/{name}"}
                                                       for pid, name in (("1", "a"), ("2", "sent"), ("3", "b"))], ["product_id", "url"])
            common.append_csv(d / "log" / "2026-12-27.csv", [   # the Israeli day before; sent after midnight UTC
                {"date": "2026-12-27", "store": "shop", "url": "https://shop.example/products/sent", "result": "submitted",
                 "submitted_at": "2026-12-28T00:20:00"},
                {"date": "2026-12-27", "store": "shop", "url": "https://shop.example/products/a", "result": "submitted",
                 "submitted_at": "2026-12-27T23:50:00"}], archive.LOG_FIELDS)
            with mock.patch.object(snapshots, "CURRENT", d / "cur"), mock.patch.object(snapshots, "HISTORY", d / "hist"), \
                 mock.patch.object(snapshots, "ARCHIVE_LOG", d / "log"), mock.patch.object(snapshots.time, "sleep"), \
                 mock.patch.object(snapshots, "load_stores", return_value=[{"id": "shop", "platform": "shopify", "base": "https://shop.example"}]), \
                 mock.patch.object(snapshots.requests, "Session", S), mock.patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": ""}), \
                 mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
                self.assertEqual(snapshots.sent_between("shop", "2026-12-28", "2026-12-28"), {"https://shop.example/products/sent"})
                self.assertEqual(snapshots.break_main(["shop", "2026-12-28", "2026-12-28"]), 0)
        self.assertEqual(asked[0]["matchType"], "prefix")
        self.assertEqual(asked[1]["url"], "https://shop.example/products/sent")   # the page we sent that day is asked first
        self.assertEqual(len(asked), 4)
        text = "\n".join(out)
        self.assertIn("listed no copy of any page of the store, so 3 of the 3 pages", text)
        self.assertIn("(1 of them pages we sent in these days, asked first)", text)
        self.assertIn("the index answered for 3, and 1 have a copy", text)
        self.assertNotIn("The archive holds copies of 0", text)
        self.assertIn("Result: full 1.", text)


class CaptureCheckTest(unittest.TestCase):
    """checks/captures.py: the parts that need no network."""

    def test_outcome_names_what_the_archive_answered(self):
        from checks import captures
        self.assertEqual(captures.outcome({"status": "success", "http_status": 200}), "saved")
        self.assertEqual(captures.outcome({"status": "success"}), "saved")
        self.assertEqual(captures.outcome({"status": "success", "http_status": 429}), "saved:429")
        self.assertEqual(captures.outcome({"status": "pending", "resources": []}), "pending")
        self.assertEqual(captures.outcome({"status": "error", "status_ext": "error:service-unavailable", "message": "x"}), "error:service-unavailable")
        self.assertEqual(captures.outcome({"status": "error", "exception": "Timeout"}), "error:Timeout")
        self.assertEqual(captures.outcome({"status": "error"}), "error:no reason given")
        self.assertEqual(captures.outcome({"message": "job not found"}), "unknown")
        self.assertEqual(captures.outcome({}), "unknown")

    def test_jobs_are_accepted_requests_and_the_same_ones_every_time(self):
        from checks import captures
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            row = dict(date="2026-11-27", product_id="1", sale_since="2026-10-27", submitted_at="2026-11-27T01:00:00")
            rows = [dict(row, store="a", url=f"https://a/{i}", result="submitted", job_id=f"spn2-{i}") for i in range(5)]
            rows += [dict(row, store="a", url="https://a/e", result="error:host is paused", job_id=""),
                     dict(row, store="a", url="https://a/r", result="recent", job_id=""),
                     dict(row, store="b", url="https://b/1", result="submitted", job_id="spn2-b")]
            common.append_csv(d / "2026-11-27.csv", rows, archive.LOG_FIELDS)
            common.append_csv(d / "2026-11-28.csv", [dict(row, date="2026-11-28", store="a", url="https://a/9", result="submitted", job_id="spn2-9")], archive.LOG_FIELDS)
            with mock.patch.object(captures, "ARCHIVE_LOG", d):
                got = captures.pick_jobs(["2026-11-27", "2026-11-28", "2026-11-29"], 2)
                again = captures.pick_jobs(["2026-11-27", "2026-11-28", "2026-11-29"], 2)
        self.assertEqual(got, again)
        self.assertEqual([(r["date"], r["store"]) for r in got], [("2026-11-27", "a")] * 2 + [("2026-11-27", "b"), ("2026-11-28", "a")])
        self.assertTrue(all(r["result"] == "submitted" and r["job_id"] for r in got))

    def test_weight_of_saved_pages_per_store(self):
        from checks import captures
        self.assertEqual(captures.weight({"status": "success", "content_length": 210705, "resources": ["a", "b", "c"]}), (210705, 3))
        self.assertEqual(captures.weight({"status": "success"}), (0, 0))
        self.assertIsNone(captures.weight({"status": "error", "content_length": 5}))
        self.assertIsNone(captures.weight({"status": "pending", "resources": []}))
        got = captures.weight_table({"a": [(2048, 10), (4096, 30), (1024, 20)], "b": []})
        self.assertEqual(got[2:], ["| a | 3 | 2 | 20 | 4 |"])

    def test_table_has_a_column_for_every_outcome_seen(self):
        from checks import captures
        lines = captures.table({"fox": {"saved": 3, "error:x": 1}, "betili": {"saved": 4}}, "store")
        self.assertEqual(lines[0], "| store | asked | saved | error:x |")
        self.assertEqual(lines[2:], ["| fox | 4 | 3 | 1 |", "| betili | 4 | 4 | 0 |"])


class RunDayTest(unittest.TestCase):
    """Which day's share an archive run works on."""

    @staticmethod
    def utc(text):
        import datetime as dt
        return dt.datetime.fromisoformat(text).replace(tzinfo=dt.timezone.utc)

    def test_run_counts_for_the_israeli_day_it_starts_in(self):
        self.assertEqual(archive.run_day(self.utc("2026-11-30T12:01:00")), "2026-11-30")
        self.assertEqual(archive.run_day(self.utc("2026-11-30T17:25:00")), "2026-11-30")
        self.assertEqual(archive.run_day(self.utc("2026-11-30T21:29:00")), "2026-11-30")  # 23:29 in Israel
        self.assertEqual(archive.run_day(self.utc("2026-11-30T22:01:00")), "2026-12-01")  # 00:01 in Israel

    def test_run_started_minutes_before_midnight_counts_for_the_new_day(self):
        # the night run of 30 Nov 2026 started at 23:57 Israel time and worked five hours on 30 Nov
        self.assertEqual(archive.run_day(self.utc("2026-11-30T21:57:41")), "2026-12-01")
        self.assertEqual(archive.run_day(self.utc("2026-11-30T21:30:00")), "2026-12-01")


if __name__ == "__main__":
    unittest.main()
