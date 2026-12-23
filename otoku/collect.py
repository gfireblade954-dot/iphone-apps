#!/usr/bin/env python3
"""areas.yaml の情報源から振興券と催しを集め、items.json を更新する。

使い方: python3 otoku/collect.py
同じサイトの収集は1日1回まで（日本時間）。同じ日の再実行では保存済みの応答だけを使う。
"""
import hashlib
import json
import re
import sys
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
import yaml
from bs4 import BeautifulSoup

HERE = Path(__file__).resolve().parent
JST = timezone(timedelta(hours=9))
USER_AGENT = "otoku-collector/1.0"
MIN_INTERVAL = 3.0
CHALLENGE = re.compile(r"Vercel Security Checkpoint|Incapsula incident ID|Just a moment\.\.\.")


# 「売り切れ次第終了」のような予告は含めず、終わったと書かれたものだけを拾う
SOLD_OUT = re.compile(r"完売(?:しました|いたしました|しています|しております|御礼|のため)|売り?切れました"
                      r"|販売(?:は|を)?終了(?:しました|いたしました|しています|しております)|【(?:完売|販売終了)】")


class SourceError(Exception):
    """この情報源の収集をやめる理由。"""


# ---------- 取得 ----------

def robots_allows(text, url):
    """robots.txt の「User-agent: *」の規則で判定する（* と $ に対応、長い規則を優先）。"""
    rules, agents, in_rules = [], [], False
    for line in text.splitlines():
        key, sep, value = line.split("#", 1)[0].partition(":")
        if not sep:
            continue
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if in_rules:
                agents, in_rules = [], False
            agents.append(value.lower())
        elif key in ("allow", "disallow"):
            in_rules = True
            if value and "*" in agents:
                rules.append((key == "allow", value))
    parts = urlsplit(url)
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    best = (-1, True)
    for allow, pattern in rules:
        anchored = pattern.endswith("$")
        regex = ".*".join(re.escape(p) for p in pattern.rstrip("$").split("*"))
        if re.match(regex + ("$" if anchored else ""), target):
            best = max(best, (len(pattern), allow))
    return best[1]


class Fetcher:
    """robots.txt・アクセス間隔・1日1回・拒否時の停止を守って取得する。"""

    def __init__(self, today, cache_dir, last_access=None, interval=MIN_INTERVAL,
                 get=None, sleep=time.sleep, clock=time.monotonic):
        self.today = today.isoformat()
        self.cache = Path(cache_dir) / self.today
        self.last_access = dict(last_access or {})
        self.done_today = {h for h, d in self.last_access.items() if d == self.today}
        self.interval = max(MIN_INTERVAL, float(interval))
        self.get = get or requests.get
        self.sleep, self.clock = sleep, clock
        self.previous, self.blocked = {}, {}

    def _load(self, url):
        host = urlsplit(url).netloc
        path = self.cache / (hashlib.sha256(url.encode()).hexdigest()[:24] + ".json")
        if path.exists():
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.last_access[host] = self.today
            return saved["status"], saved["text"]
        if host in self.blocked:
            raise SourceError(self.blocked[host])
        if host in self.done_today:
            raise SourceError("本日は収集済みのため、アクセスしませんでした")
        if host in self.previous:
            self.sleep(max(0.0, self.previous[host] + self.interval - self.clock()))
        self.last_access[host] = self.today
        try:
            res = self.get(url, headers={"User-Agent": USER_AGENT}, timeout=30, allow_redirects=False)
        except requests.RequestException as e:
            self.blocked[host] = f"接続できませんでした（{type(e).__name__}）"
            raise SourceError(self.blocked[host]) from e
        finally:
            self.previous[host] = self.clock()
        text = res.content.decode("utf-8", "replace")
        if res.status_code in (401, 403, 407, 429) or CHALLENGE.search(text):
            self.blocked[host] = f"接続を拒否されました（HTTP {res.status_code}）"
            raise SourceError(self.blocked[host])
        self.cache.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"url": url, "status": res.status_code, "text": text},
                                   ensure_ascii=False), encoding="utf-8")
        return res.status_code, text

    def fetch(self, url):
        status, robots = self._load(urljoin(url, "/robots.txt"))
        if status == 200:
            if not robots_allows(robots, url):
                raise SourceError(f"robots.txtで禁止されています: {url}")
        elif not 400 <= status < 500:
            raise SourceError(f"robots.txtを確認できませんでした（HTTP {status}）")
        status, text = self._load(url)
        if status != 200:
            raise SourceError(f"HTTP {status}: {url}")
        return text


# ---------- 日付 ----------

def parse_date(text):
    """年の記載がある日付だけを返す。年がなければ推測せず None。"""
    text = unicodedata.normalize("NFKC", text or "")
    m = re.search(r"(?:(令和)\s*(\d+|元)|(\d{4}))\s*(?:年|[-/.])\s*(\d{1,2})\s*(?:月|[-/.])\s*(\d{1,2})", text)
    if not m:
        return None
    year = int(m[3]) if m[3] else 2018 + (1 if m[2] == "元" else int(m[2]))
    try:
        return date(year, int(m[4]), int(m[5]))
    except ValueError:
        return None


# ---------- 情報源ごとの読み取り ----------

def parse_smartcms_calendar(source, fetcher):
    found = []
    for page in json.loads(fetcher.fetch(source["url"])):
        event = page.get("event") or {}
        dates = []
        for pair in page.get("date_list") or []:
            start = parse_date(pair[0])
            dates.append((start, (parse_date(pair[1]) if len(pair) > 1 else None) or start))
        # カレンダーは同名の催しを「入来神舞2」のように末尾の1桁で区別しているので外す
        title = re.sub(r"(?<=[^\d\s])\d$", "", page["page_name"].strip())
        found.append({"title": title, "dates": dates or [(None, None)],
                      "place": event.get("event_place") or "", "url": page["url"]})
    return found


def parse_ss_plaza(source, fetcher):
    listing = BeautifulSoup(fetcher.fetch(source["url"]), "html.parser")
    blocks = listing.select(".js-event-group .pickup__block")
    if not blocks:
        # 催しがない月でも枠は残る。枠ごと無ければページの作りが変わっている
        if not listing.select(".js-event-group"):
            raise SourceError("ページの作りが変わったため読み取れませんでした")
        return []
    found, seen = [], set()
    for block in blocks:
        link, stamp = block.select_one("h3 a"), block.select_one("time")
        url = urljoin(source["url"], link["href"])
        if url in seen:
            continue
        seen.add(url)
        detail = BeautifulSoup(fetcher.fetch(url), "html.parser")
        rows = {}
        for tr in detail.select("tr"):
            if tr.th and tr.td:
                rows[re.sub(r"\s", "", tr.th.get_text())] = " ".join(tr.td.get_text(" ").split())
        listed = parse_date(stamp.get_text()) if stamp else None
        period = re.split(r"[~〜～]", rows.get("開催期間", ""), maxsplit=1)
        start = parse_date(rows.get("開催日")) or parse_date(period[0])
        end = parse_date(period[1]) if len(period) > 1 else start
        place = rows.get("会場", "")
        if "SSプラザ" not in unicodedata.normalize("NFKC", place):
            place = f"SSプラザせんだい {place}".strip()
        found.append({
            "title": " ".join(link.get_text().split()), "dates": [(start, end)],
            "place": " ".join(place.split()), "url": url,
            "benefit": " ".join(rows.get("料金", "").split())[:60],
            # 一覧と詳細の日付が食い違う、または期間の終わりに年がないときは要確認
            "certain": bool(start and end and start == listed),
        })
    return found


def parse_period(text):
    """「AからBまで」を (開始, 終了, 確かか) にする。年のない日付は None。"""
    text = unicodedata.normalize("NFKC", text or "")
    parts = re.split(r"から|[~〜]", text, maxsplit=1)
    head, tail = parts if len(parts) == 2 else ("", text if "まで" in text else "")
    # 「(注)…までに延長しました」のような併記も含めて読み、食い違えば要確認にする
    ends = {parse_date(m) for m in re.findall(r"(?:令和\s*(?:\d+|元)年\s*|\d{4}年\s*)?\d{1,2}月\s*\d{1,2}日", tail)}
    start, end = parse_date(head), ends.pop() if len(ends) == 1 else None
    return start, end, end is not None and (start is not None or not head)


def parse_voucher_page(source, fetcher):
    """商品券の概要が表で書かれたページから1件読み取る。書かれていない項目は None。"""
    page = BeautifulSoup(fetcher.fetch(source["url"]), "html.parser")
    tables = []
    for table in page.select("table"):
        rows = {}
        for tr in table.select("tr"):
            cells = [" ".join(td.get_text(" ").split()) for td in tr.select("th, td")]
            if len(cells) == 2:
                rows[re.sub(r"\s", "", cells[0])] = re.sub(r" (?=[）（])|(?<=[（）]) ", "", cells[1])
        tables.append(rows)
    main = next((r for r in tables if "利用期間" in r and "販売期間" in r), None)
    if main is None:
        raise SourceError("商品券の表が見つからず、読み取れませんでした")
    sale_start, sale_end, sale_ok = parse_period(main["販売期間"])
    use_start, use_end, use_ok = parse_period(main["利用期間"])
    limit = main.get("購入上限")
    if limit and main.get("1口の販売額"):
        limit += f"（{main['1口の販売額']}）"
    points = next((r for r in tables if "還元率" in r and "還元ポイント利用期間" in r), None)
    benefit = ""
    if points:
        until = parse_date(re.split(r"から", points["還元ポイント利用期間"])[-1])
        benefit = f"ポイント還元：{points['還元率']}" + (
            f"。ポイントの利用は{until.year}年{until.month}月{until.day}日まで" if until else "")
    text = page.get_text()
    sold_out = bool(re.search(SOLD_OUT, text))
    return {
        "title": source["title"], "place": main.get("利用店舗"), "premium": main.get("プレミアム率"),
        "limit": limit, "eligible": main.get("購入対象者") or main.get("対象者"),
        "sale_start": sale_start, "sale_end": sale_end, "use_start": use_start, "use_end": use_end,
        "sold_out": sold_out, "first_come": "先着" in main["販売期間"],
        "benefit": benefit, "certain": sale_ok and use_ok,
    }


VOUCHER_PARSERS = {"voucher_page": parse_voucher_page}
PARSERS = {"smartcms_calendar": parse_smartcms_calendar, "ss_plaza": parse_ss_plaza}


# ---------- 整形 ----------

def title_key(title):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", title)).lower()


def to_item(area, source, raw, today):
    municipal = source.get("municipal_title")
    dates = [{"start": s.isoformat() if s else None, "end": e.isoformat() if e else None,
              "url": raw["url"]} for s, e in raw["dates"]]
    certain = raw.get("certain", True) and all(d["start"] and d["end"] for d in dates)
    return {
        "area": area, "kind": raw.get("kind") or (
            "自治体" if municipal and re.search(municipal, raw["title"]) else source.get("kind", "イベント")),
        "title": raw["title"], "dates": dates, "place": raw["place"],
        "benefit": raw.get("benefit", ""), "url": raw["url"], "fetched": today.isoformat(),
        "certainty": "確認済" if certain else "要確認", "source": source["id"],
    }


def to_voucher(area, source, raw, old, today):
    """前回の内容と比べ、期限が変わっていれば旧期限を history に残す。"""
    day = lambda d: d.isoformat() if d else None
    voucher = {
        "id": source["id"], "area": area, "kind": "振興券", "title": raw["title"], "place": raw["place"],
        **{k: day(raw[k]) for k in ("sale_start", "sale_end", "use_start", "use_end")},
        **{k: raw[k] for k in ("premium", "limit", "eligible", "sold_out", "first_come", "benefit")},
        "url": source["page"], "checked": today.isoformat(),
        "certainty": "確認済" if raw["certain"] else "要確認", "source": source["id"],
    }
    history = list((old or {}).get("history", []))
    for known in source.get("known_history", []):
        entry = {"field": known["field"], "old": str(known["old"]), "found": None, "note": known["note"]}
        if entry not in history:
            history.append(entry)
    for field in ("sale_end", "use_end"):
        before = (old or {}).get(field)
        if before and not voucher[field]:
            raise SourceError("前回あった期限を読み取れなかったため、前回の内容を残しました")
        if before and before != voucher[field]:
            history.append({"field": field, "old": before, "found": today.isoformat(), "note": ""})
    voucher["history"] = history
    return voucher


def excluded(source, raw):
    title, place = source.get("exclude_title"), source.get("exclude_place")
    return bool((title and re.search(title, raw["title"])) or (place and re.search(place, raw["place"])))


def consolidate(items, today):
    """終了分を外し、同じ地域・同名の催しを1件にまとめて、終了が近い順に並べる。"""
    merged = {}
    for item in items:
        # 終了日が不明なものは、終わったと決めつけずに残す
        dates = [d for d in item["dates"] if not d["end"] or d["end"] >= today.isoformat()]
        if not dates:
            continue
        key = (item["area"], title_key(item["title"]))
        if key not in merged:
            merged[key] = {**item, "dates": dates}
            continue
        kept = merged[key]
        starts = {d["start"] for d in kept["dates"]}
        for d in dates:
            if d["start"] not in starts:
                starts.add(d["start"])
                kept["dates"].append(d)
        for field in ("place", "benefit"):
            kept[field] = kept[field] or item[field]
        if item["certainty"] == "要確認":
            kept["certainty"] = "要確認"
    result = []
    for (area, key), item in merged.items():
        dates = sorted(item["dates"], key=lambda d: (d["end"] or "9999", d["start"] or "9999"))
        result.append({
            "id": hashlib.sha256(f"{area}|{key}".encode()).hexdigest()[:12],
            **{k: item[k] for k in ("area", "kind", "title")},
            "start": dates[0]["start"], "end": dates[0]["end"], "dates": dates,
            **{k: item[k] for k in ("place", "benefit")}, "url": dates[0]["url"],
            **{k: item[k] for k in ("fetched", "certainty", "source")},
        })
    return sorted(result, key=lambda i: (i["end"] or "9999", i["start"] or "9999", i["title"]))


def collect(config, previous, fetcher, today, now):
    fresh, vouchers, failures, dropped, succeeded = [], [], [], [], set()
    old_vouchers = {v["source"]: v for v in previous.get("vouchers", [])}
    for area in config["areas"]:
        for source in area.get("sources", []):
            try:
                if source["parser"] in VOUCHER_PARSERS:
                    raw = VOUCHER_PARSERS[source["parser"]](source, fetcher)
                    vouchers.append(to_voucher(area["name"], source, raw, old_vouchers.get(source["id"]), today))
                    succeeded.add(source["id"])
                    continue
                raws = PARSERS[source["parser"]](source, fetcher)
                rows = []
                for raw in raws:
                    if excluded(source, raw):
                        if any(not e or e >= today for _, e in raw["dates"]):
                            dropped.append(raw["title"])
                    else:
                        rows.append(to_item(area["name"], source, raw, today))
                fresh += rows
                succeeded.add(source["id"])
            except SourceError as e:
                failures.append({"source": source["name"], "url": source["page"], "reason": str(e)})
            except Exception as e:  # 1サイトの不具合で全体を止めない
                failures.append({"source": source["name"], "url": source["page"],
                                 "reason": f"読み取りに失敗しました（{type(e).__name__}: {e}）"})
    # 失敗したサイトと、/otoku で追加した分は前回のデータを残す
    kept = [i for i in previous.get("items", []) if i["source"] not in succeeded]
    # 振興券は、終了後に延長されることもあるため期限が過ぎても残す
    vouchers += [v for v in old_vouchers.values() if v["source"] not in succeeded]
    data = {
        "updated_at": now.isoformat(timespec="seconds"),
        "last_access": dict(sorted(fetcher.last_access.items())),
        "areas": [{"name": a["name"], "links": a.get("links", [])} for a in config["areas"]],
        "failures": failures,
        "vouchers": sorted(vouchers, key=lambda v: (v["use_end"] or "9999", v["title"])),
        "items": consolidate(fresh + kept, today),
    }
    if not succeeded:
        data["updated_at"] = previous.get("updated_at", data["updated_at"])
    return data, dropped


def main():
    now = datetime.now(JST)
    today = now.date()
    config = yaml.safe_load((HERE / "areas.yaml").read_text(encoding="utf-8"))
    path = HERE / "items.json"
    previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    fetcher = Fetcher(today, HERE / ".cache", previous.get("last_access"),
                      config["defaults"]["interval_seconds"])
    data, dropped = collect(config, previous, fetcher, today, now)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    print(f"振興券{len(data['vouchers'])}件、催し{len(data['items'])}件を保存しました")
    for v in data["vouchers"]:
        print(f"  {v['title']}: 販売期限 {v['sale_end'] or '記載なし'}／利用期限 {v['use_end'] or '記載なし'}（{v['certainty']}）")
        for h in v["history"]:
            label = {"sale_end": "販売期限", "use_end": "利用期限"}[h["field"]]
            print(f"    旧{label} {h['old']}（{h['note'] or h['found'] + 'に変更を確認'}）")
    for kind in ("イベント", "セール", "自治体", "還元"):
        print(f"  {kind}: {sum(i['kind'] == kind for i in data['items'])}件")
    print(f"  うち要確認: {sum(i['certainty'] == '要確認' for i in data['items'])}件")
    if dropped:
        print("設定により除外: " + "、".join(dropped))
    print("失敗した情報源:" + ("" if data["failures"] else " なし"))
    for f in data["failures"]:
        print(f"  {f['source']}: {f['reason']}")
    return 1 if data["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
