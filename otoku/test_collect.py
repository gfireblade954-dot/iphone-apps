"""python3 -m unittest discover -s otoku（通信はしない）"""
import json
import tempfile
import unittest
from datetime import date, datetime

import collect as c

TODAY = date(2026, 12, 23)
NOW = datetime(2026, 12, 23, 12, tzinfo=c.JST)


class Response:
    def __init__(self, text, status=200):
        self.content, self.status_code = text.encode(), status


def item(title="祭り", dates=(("2026-12-26", "2026-12-26"),), **extra):
    return {"area": "A市", "kind": "イベント", "title": title, "place": "", "benefit": "", "url": "https://a.example/",
            "dates": [{"start": s, "end": e, "url": "https://a.example/"} for s, e in dates],
            "fetched": "2026-12-23", "certainty": "確認済", "source": "a", **extra}


class DateTest(unittest.TestCase):
    def test_year_is_required(self):
        self.assertEqual(c.parse_date("2026年12月27日（日）"), date(2026, 12, 27))
        self.assertEqual(c.parse_date("令和９年１月１０日"), date(2027, 1, 10))
        self.assertEqual(c.parse_date("2026-12-27"), date(2026, 12, 27))
        self.assertIsNone(c.parse_date("12月27日（日）"))
        self.assertIsNone(c.parse_date("2026年2月30日"))


class RobotsTest(unittest.TestCase):
    def test_rules(self):
        text = "User-agent: *\n# 注\nDisallow: /*?rte\nDisallow: /wp-admin/\nAllow: /wp-admin/admin-ajax.php\n"
        base = "https://a.example"
        self.assertFalse(c.robots_allows(text, base + "/event?rte=2026"))
        self.assertFalse(c.robots_allows(text, base + "/wp-admin/x"))
        self.assertTrue(c.robots_allows(text, base + "/wp-admin/admin-ajax.php"))
        self.assertTrue(c.robots_allows(text, base + "/event"))
        self.assertTrue(c.robots_allows("User-agent: *\nDisallow:\n", base + "/event"))
        self.assertTrue(c.robots_allows("User-agent: Other\nDisallow: /\n", base + "/event"))


class ConsolidateTest(unittest.TestCase):
    def test_ended_items_are_removed_and_today_is_kept(self):
        out = c.consolidate([item("終了", [("2026-12-01", "2026-12-22")]),
                             item("本日", [("2026-12-01", "2026-12-23")])], TODAY)
        self.assertEqual([i["title"] for i in out], ["本日"])

    def test_same_title_becomes_one_item_with_dates(self):
        out = c.consolidate([item("ＳＳ 会", [("2027-02-28", "2027-02-28")]),
                             item("SS会", [("2027-01-31", "2027-01-31")]),
                             item("SS会", [("2027-01-31", "2027-01-31")], place="会場")], TODAY)
        self.assertEqual(len(out), 1)
        self.assertEqual([d["start"] for d in out[0]["dates"]], ["2027-01-31", "2027-02-28"])
        self.assertEqual((out[0]["start"], out[0]["place"]), ("2027-01-31", "会場"))

    def test_sorted_by_end_with_unknown_last(self):
        out = c.consolidate([item("不明", [(None, None)]), item("後", [("2026-12-24", "2027-02-01")]),
                             item("先", [("2026-12-30", "2026-12-30")])], TODAY)
        self.assertEqual([i["title"] for i in out], ["先", "後", "不明"])


class FetcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls, self.sleeps, self.time = [], [], 0.0

    def make(self, pages, last=None):
        def get(url, **_):
            self.calls.append(url)
            return pages[url]

        def sleep(sec):
            self.sleeps.append(sec)
            self.time += sec
        return c.Fetcher(TODAY, self.tmp.name, last, 1, get, sleep, lambda: self.time)

    def test_interval_cache_and_once_a_day(self):
        pages = {"https://a.example/robots.txt": Response("", 404), "https://a.example/e": Response("ok")}
        f = self.make(pages)
        self.assertEqual(f.fetch("https://a.example/e"), "ok")
        self.assertEqual(self.sleeps, [3.0])  # 設定が1秒でも3秒空ける
        again = self.make(pages, f.last_access)
        self.assertEqual(again.fetch("https://a.example/e"), "ok")
        self.assertEqual(len(self.calls), 2)
        with self.assertRaisesRegex(c.SourceError, "収集済み"):
            again.fetch("https://a.example/other")

    def test_refusal_stops_the_site(self):
        f = self.make({"https://a.example/robots.txt": Response("", 429)})
        for _ in range(2):
            with self.assertRaisesRegex(c.SourceError, "拒否"):
                f.fetch("https://a.example/e")
        self.assertEqual(len(self.calls), 1)

    def test_robots_disallow(self):
        f = self.make({"https://a.example/robots.txt": Response("User-agent: *\nDisallow: /e")})
        with self.assertRaisesRegex(c.SourceError, "robots"):
            f.fetch("https://a.example/e")


class CollectTest(unittest.TestCase):
    def test_one_failure_does_not_stop_others_and_keeps_old_data(self):
        class Fake:
            last_access = {}

            def fetch(self, url):
                if "bad" in url:
                    raise c.SourceError("接続を拒否されました（HTTP 403）")
                return json.dumps([{"page_name": "冬まつり2", "url": "https://ok.example/1",
                                    "date_list": [["2027-01-24", "2027-01-24"]], "event": None},
                                   {"page_name": "【中止】行事", "url": "https://ok.example/2",
                                    "date_list": [["2027-01-24", "2027-01-24"]], "event": None}])
        source = {"parser": "smartcms_calendar", "page": "https://x.example/", "exclude_title": "中止"}
        config = {"areas": [{"name": "A市", "sources": [
            {**source, "id": "bad", "name": "失敗", "url": "https://bad.example/"},
            {**source, "id": "ok", "name": "成功", "url": "https://ok.example/"}]}]}
        old = {"items": [item("前回分", source="bad"), item("消えた催し", source="ok"), item("手動", source="search")]}
        data, dropped = c.collect(config, old, Fake(), TODAY, NOW)
        self.assertEqual({i["title"] for i in data["items"]}, {"前回分", "手動", "冬まつり"})
        self.assertEqual([f["source"] for f in data["failures"]], ["失敗"])
        self.assertEqual(dropped, ["【中止】行事"])


class SSPlazaTest(unittest.TestCase):
    LIST = """<div class="js-event-group"><div class="pickup__block"><time>開催日：2026年12月27日</time>
      <h3><a href="/event/1/">演奏会</a></h3></div></div>"""

    def run_with(self, period):
        detail = f"""<table><tr><th>開催日</th><td>2026年12月27日（日）</td></tr><tr><th>開催期間</th><td>{period}</td></tr>
          <tr><th>会　場</th><td>ＳＳプラザせんだい　2階</td></tr><tr><th>料　金</th><td>入場無料</td></tr></table>"""

        class Fake:
            def fetch(self, url):
                return detail if url.endswith("/1/") else SSPlazaTest.LIST
        raw = c.parse_ss_plaza({"url": "https://s.example/event/"}, Fake())[0]
        return c.to_item("A市", {"id": "s"}, raw, TODAY)

    def test_detail(self):
        out = self.run_with("2026年12月27日（日）")
        self.assertEqual((out["benefit"], out["place"], out["certainty"]), ("入場無料", "ＳＳプラザせんだい 2階", "確認済"))

    def test_end_without_year_needs_check(self):
        out = self.run_with("2026年12月27日 ～ 1月3日")
        self.assertIsNone(out["dates"][0]["end"])
        self.assertEqual(out["certainty"], "要確認")


class VoucherTest(unittest.TestCase):
    PAGE = """<p>相談会【終了しました】</p><table>
      <tr><td>1口の販売額</td><td>1口5,000円</td></tr><tr><td>プレミアム率</td><td>30%</td></tr>
      <tr><td>購入上限</td><td>1人あたり最大4口</td></tr>
      <tr><td>販売期間</td><td>令和8年10月1日（木曜日）午前9時から<b>令和8年12月28日</b>まで（先着順）</td></tr>
      <tr><td>利用期間</td><td>令和8年10月1日から{use}まで（注）利用期限を<b>{use}</b>までに延長しました。</td></tr>
      <tr><td>利用店舗</td><td>登録店舗</td></tr></table>
      <table><tr><td>利用店舗</td><td>別の表</td></tr></table>"""
    SOURCE = {"id": "v", "name": "券", "title": "商品券", "parser": "voucher_page", "url": "https://v.example/", "page": "https://v.example/"}

    def collect(self, html, old=None, day=TODAY, **source):
        class Fake:
            last_access = {}

            def fetch(self, url):
                return html
        config = {"areas": [{"name": "A市", "sources": [{**self.SOURCE, **source}]}]}
        return c.collect(config, old or {}, Fake(), day, NOW)[0]

    def test_fields_and_missing_values(self):
        v = self.collect(self.PAGE.format(use="令和9年1月11日"))["vouchers"][0]
        self.assertEqual((v["sale_end"], v["use_end"]), ("2026-12-28", "2027-01-11"))
        self.assertEqual((v["limit"], v["place"], v["premium"]), ("1人あたり最大4口（1口5,000円）", "登録店舗", "30%"))
        self.assertIsNone(v["eligible"])
        self.assertEqual((v["sold_out"], v["first_come"], v["certainty"]), (False, True, "確認済"))

    def test_extension_keeps_old_deadline_once(self):
        first = self.collect(self.PAGE.format(use="令和8年12月31日"))
        second = self.collect(self.PAGE.format(use="令和9年1月11日"), first, date(2026, 12, 24))
        third = self.collect(self.PAGE.format(use="令和9年1月11日"), second, date(2026, 12, 25))
        self.assertEqual(third["vouchers"][0]["history"],
                         [{"field": "use_end", "old": "2026-12-31", "found": "2026-12-24", "note": ""}])

    def test_unreadable_deadline_keeps_previous(self):
        first = self.collect(self.PAGE.format(use="令和9年1月11日"))
        for page in (self.PAGE.format(use="1月20日"), "<p>改装しました</p>"):
            data = self.collect(page, first, date(2026, 12, 24))
            self.assertEqual(data["vouchers"], first["vouchers"])
            self.assertEqual(len(data["failures"]), 1)

    def test_year_is_not_guessed(self):
        v = self.collect(self.PAGE.format(use="1月11日"))["vouchers"][0]
        self.assertEqual((v["use_end"], v["certainty"]), (None, "要確認"))

    def test_expired_voucher_is_kept_and_sold_out_is_found(self):
        v = self.collect("<p>商品券は完売しました</p>" + self.PAGE.format(use="令和9年1月11日"), day=date(2027, 2, 1))["vouchers"][0]
        self.assertTrue(v["sold_out"])
        v = self.collect("<p>売り切れ次第、販売を終了します</p>" + self.PAGE.format(use="令和9年1月11日"))["vouchers"][0]
        self.assertFalse(v["sold_out"])


if __name__ == "__main__":
    unittest.main()
