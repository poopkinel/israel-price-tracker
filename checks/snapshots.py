"""Compare what our data says with what a buyer saw: look up archived copies of long-discounted
product pages in the Wayback Machine and check whether the price and the "before" price recorded
for that day appear on the saved page.

Read-only: prints a table to the job log (and to the GitHub job summary); writes nothing to data/.
It talks only to web.archive.org, never to the stores. Run it from the manual workflow
"check archived snapshots" or locally:  python -m checks.snapshots [per_store] [store ...] [day]
Store ids after the number limit the check to those stores (a large sample of one store fits in
the workflow's 30 minutes; a large sample of all of them does not). A day (2026-12-25) among them
limits it to discounts that began on that day, for looking at one bulk restart.

How to read the result
  both     the price and the "before" price of that day are both on the saved page
  price    the price is there, the "before" price is not (the buyer may not have been shown it)
  before   the "before" price is there, the price is not
  neither  neither number is on the page (page built by scripts, or the data differs from the page)
  none     no good saved copy found although we submitted the page; the last column then lists
           whatever copies exist (date:HTTP status) and what the archive says about our last request
  A "?" after the result: the "before" number is on the page but not next to a currency sign or a
  price label, so it may be something else.
A number is searched as text in the page source, in the usual ways of writing it (1,299 / 1299.00 /
129900 agorot). A match is evidence, not proof: short prices can also belong to another product on
the same page. The context printed next to each "before" match is there for a human to judge.

A second mode looks for copies from days on which, by our data, a discount was switched off and the
full price charged (the days between a bulk end and a bulk restart):
    python -m checks.snapshots break <store> <first day> <last day> [; <store> <first> <last> ...] [pages]
It takes every product that was on sale before the first day and at full price on every day of the
range, asks the archive's index once per store for all copies of the store's pages made in those
days by anyone, and reads up to [pages] of the copies found (default 20). When that lookup fails or
lists no page of the store at all, which has happened for days with known copies, up to 60 of the
products' pages are looked up one by one instead, those we sent in these days first:
  full     the full price of that day is on the saved page and the earlier sale price is not
  sale     the earlier sale price is on the saved page next to a currency sign or a price label:
           at that moment the page still (or again) showed the discount
  neither  neither number is on the page
  A "?" marks a weaker reading: the number found is not next to a currency sign or a price label.
A copy made on the first or last day of the range can be from before or after the store's change
that day (the collection sees each store once a day); copies from the days in between are the
clear ones. The time of each copy is printed (UTC).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import statistics
import sys
import time
from urllib.parse import unquote, urlparse

import requests

from tracker.common import ARCHIVE_LOG, CURRENT, HISTORY, RUNS, USER_AGENT, load_stores, read_csv

CDX = "https://web.archive.org/cdx/search/cdx"
DELAY = 4.0  # seconds between requests to web.archive.org


def number_forms(value: str) -> list[str]:
    """The ways a price such as '1299.00' is written in a page: 1299, 1,299, 1299.00, 1,299.00, 129900."""
    v = round(float(value), 2)
    whole, cents = int(v), int(round(v * 100)) % 100
    w = [str(whole)] + ([f"{whole:,}"] if whole >= 1000 else [])
    forms = [f"{x}.{cents:02d}" for x in w]
    if cents == 0:
        forms += w
    elif cents % 10 == 0:
        forms += [f"{x}.{cents // 10}" for x in w]
    forms.append(str(int(round(v * 100))))  # agorot, as Shopify writes prices inside its scripts
    return forms


NEAR_PRICE = re.compile(r"₪|&#8362;|ILS|NIS|price|compare", re.I)


def find_number(html: str, value: str) -> tuple[str, bool]:
    """(up to 60 characters around a place the price appears as a whole number, whether a currency
    sign or the word price/compare is next to it). Prefers such a place; ('', False) if none at all."""
    weak = ""
    for form in number_forms(value):
        for m in re.finditer(r"(?<![\w.,-])" + re.escape(form) + r"(?![\w]|[.,]\d)", html):
            ctx = " ".join(html[max(0, m.start() - 30):m.end() + 30].split())
            if NEAR_PRICE.search(ctx):
                return ctx, True
            weak = weak or ctx
    return weak, False


def verdict(html: str, price: str, before: str) -> tuple[str, str]:
    """('both' | 'price' | 'before' | 'neither', context of the "before" match).

    'both?' / 'before?' when the "before" number is on the page but not next to a currency sign
    or a price label, so it may be something else (a size, a style rule)."""
    (p, _), (b, strong) = find_number(html, price), find_number(html, before)
    res = "both" if p and b else "price" if p else "before" if b else "neither"
    return res + ("?" if b and not strong else ""), b


def price_on(history: list[dict], product_id: str, day: str) -> tuple[str, str]:
    """(price, before price) our data held for this product on that day; ('', '') if none yet."""
    out = ("", "")
    for r in history:  # history is appended in date order
        if r["product_id"] == product_id and r["date"] <= day:
            out = (r["price"], r["compare_at"])
    return out


def pick_sample(per_store: int, first_day: str, last_day: str, only: set[str] | None = None,
                began: str | None = None) -> list[dict]:
    """Per store, the products on sale since the first day of tracking and still seen on the last
    one, whose page we submitted at least once.

    A store that has no such product (its discounts all ended and restarted, as at Deal Cosmetics)
    is sampled by its longest-running discounts instead: those whose page we submitted since the
    discount began, oldest discount first. Their rows carry `since`, the day the discount began;
    a copy older than that would show another price.

    The choice is fixed (by a hash of the URL), so two runs check the same pages. `only` limits the
    sample to the named stores. `began` limits it to discounts that began on that day and whose page
    we submitted since; their rows carry `since` too."""
    submitted: dict[str, tuple[str, str]] = {}  # url -> (day, job id) of the last accepted request
    for f in sorted(ARCHIVE_LOG.glob("*.csv")):
        for r in read_csv(f):
            if r["result"] in ("submitted", "saved", "recent"):
                submitted[r["url"]] = (r["date"], r.get("job_id", ""))
    shuffle = lambda r: hashlib.md5(r["url"].encode()).hexdigest()
    out = []
    for s in load_stores():
        if only and s["id"] not in only:
            continue
        live = [r for r in read_csv(CURRENT / f"{s['id']}.csv")
                if r["on_sale"] == "1" and r["last_seen"] == last_day and r["url"] in submitted]
        if began:
            rows = sorted((dict(r, since=began) for r in live
                           if r["sale_since"] == began and submitted[r["url"]][0] >= began), key=shuffle)
        else:
            rows = sorted((r for r in live if r["sale_since"] == first_day), key=shuffle)
        if not rows and not began:
            rows = sorted((dict(r, since=r["sale_since"]) for r in live
                           if r["sale_since"] and submitted[r["url"]][0] >= r["sale_since"]),
                          key=lambda r: (r["sale_since"], shuffle(r)))
        out += [dict(r, store=s["id"], submitted=submitted[r["url"]][0], job_id=submitted[r["url"]][1]) for r in rows[:per_store]]
    return out


RETRY_WAITS = (20, 60)  # seconds to wait before asking again when the archive is busy
RETRY_BUDGET = 600  # seconds of such waiting in one run; after that a busy answer is a failure at once
waited = 0


def fetch(session, url: str, **kw):
    """GET from web.archive.org; when it answers that it is busy (429 or a server error), wait and
    ask again, twice at most and for ten minutes in all per run. The last answer is returned or raised as an HTTPError."""
    global waited
    for wait in RETRY_WAITS + (None,):
        r = session.get(url, **kw)
        if wait is None or waited + wait > RETRY_BUDGET or not (r.status_code == 429 or r.status_code >= 500):
            break
        waited += wait
        time.sleep(wait)
    r.raise_for_status()
    return r


def failure(e: Exception) -> str:
    """'failed:HTTP 503' for an error answer, otherwise 'failed:<kind of error>'."""
    code = getattr(getattr(e, "response", None), "status_code", None)
    return f"failed:HTTP {code}" if code else f"failed:{type(e).__name__}"


def latest_snapshot(session, url: str, since: str) -> tuple[str, int]:
    """(timestamp YYYYMMDDhhmmss, stored size in bytes) of the newest good saved copy since that
    day, or ('', 0). The size is the archive's own `length`: the page's HTML as stored, compressed,
    without the images and scripts fetched with it."""
    r = fetch(session, CDX, params={"url": url, "output": "json", "fl": "timestamp,length", "from": since.replace("-", ""),
                                    "filter": "statuscode:200", "limit": "-1"}, timeout=60)
    rows = r.json() if r.text.strip() else []
    if len(rows) < 2:
        return "", 0
    ts, length = rows[-1][0], rows[-1][1] if len(rows[-1]) > 1 else ""
    return ts, int(length) if str(length).isdigit() else 0


def unweighed_pages(per_store: int, weighed: set[str], only: set[str] | None = None) -> list[dict]:
    """Per store that has no weighed copy yet (no product on sale since the first day, or none of
    them saved): some on-sale pages, in the same fixed order, to weigh whatever copy exists."""
    out = []
    for s in load_stores():
        if s["id"] in weighed or (only and s["id"] not in only):
            continue
        rows = [r for r in read_csv(CURRENT / f"{s['id']}.csv") if r["on_sale"] == "1" and r.get("url")]
        rows.sort(key=lambda r: hashlib.md5(r["url"].encode()).hexdigest())
        out += [dict(r, store=s["id"]) for r in rows[:per_store]]
    return out


def weight_lines(sizes: dict[str, list[int]]) -> list[str]:
    """A table of the median and largest stored size of the saved copies per store, heaviest first."""
    out = ["| store | copies weighed | median KB | largest KB |", "|---|---|---|---|"]
    for store, v in sorted(sizes.items(), key=lambda kv: -statistics.median(kv[1])):
        out.append(f"| {store} | {len(v)} | {statistics.median(v) / 1024:.0f} | {max(v) / 1024:.0f} |")
    return out


def request_state(j: dict) -> str:
    """What the archive says about a request of ours. This check has no account keys, and the
    archive tells the outcome only to the account that asked: its "you need to be logged in" is
    about this check, not about the request (use the capture check for outcomes)."""
    said = " ".join(str(j.get(k, "")) for k in ("status", "status_ext", "message") if j.get(k))[:120]
    if "logged in" in said.lower():
        return "outcome not shown to a check without the account's keys"
    return said


def why_none(session, t: dict) -> str:
    """For a page with no good copy: the copies that do exist, and the state of our last request."""
    out = []
    try:
        r = session.get(CDX, params={"url": t["url"], "output": "json", "fl": "timestamp,statuscode", "limit": "-3"}, timeout=60)
        rows = r.json()[1:] if r.ok and r.text.strip() else []
        out.append("copies: " + (" ".join(f"{ts[:8]}:{code}" for ts, code in rows) or "none at all"))
        time.sleep(DELAY)
        if t.get("job_id"):
            j = session.get(f"https://web.archive.org/save/status/{t['job_id']}", headers={"Accept": "application/json"}, timeout=60).json()
            out.append(f"last request ({t['submitted']}): " + request_state(j))
            time.sleep(DELAY)
    except (requests.RequestException, ValueError) as e:
        out.append(f"lookup failed: {type(e).__name__}")
    return "; ".join(out)


# ---------------------------------------------------------------- days at full price
def on_sale(row: dict) -> bool:
    """The same rule as the collector's: a "before" price more than 1% above the price."""
    try:
        return float(row["compare_at"]) > float(row["price"]) * 1.01
    except (KeyError, TypeError, ValueError):
        return False


def full_price_periods(history: list[dict], first: str, last: str) -> dict[str, dict]:
    """Products that were on sale just before `first` and at full price on every day from `first`
    to `last`, by the history rows (one row per change, in date order).

    product id -> {"sale": the sale price before, "before": its "before" price,
                   "back": the day the discount came back, or ""}."""
    rows_of: dict[str, list[dict]] = {}
    for r in history:
        rows_of.setdefault(r["product_id"], []).append(r)
    out = {}
    for pid, rows in rows_of.items():
        earlier = [r for r in rows if r["date"] < first]
        inside = [r for r in rows if first <= r["date"] <= last]
        later = [r for r in rows if r["date"] > last]
        if not earlier or not on_sale(earlier[-1]):
            continue
        if not inside or inside[0]["date"] != first or any(on_sale(r) for r in inside):
            continue
        back = later[0]["date"] if later and on_sale(later[0]) else ""
        out[pid] = {"sale": earlier[-1]["price"], "before": earlier[-1]["compare_at"], "back": back}
    return out


def url_key(url: str) -> str:
    """A page address reduced to what identifies the page, so that our address and the archive's
    spelling of it compare equal: no scheme, no www, no port, no query, no trailing slash."""
    u = urlparse(unquote(url.strip()) if "://" in url else "http://" + unquote(url.strip()))
    host = (u.hostname or "").lower()
    return (host[4:] if host.startswith("www.") else host) + u.path.rstrip("/").lower()


def store_prefix(store: dict) -> str:
    """The address all product pages of the store start with, for one index lookup per store."""
    host = urlparse(store["base"]).netloc
    return host + ("/products/" if store["platform"] == "shopify" else "/")


COPIES_LIMIT = 20000  # rows asked from the index in one lookup


def copies_between(session, prefix: str, first: str, last: str) -> tuple[dict[str, list[tuple[str, str]]], bool]:
    """Every good copy of a page under `prefix` made from `first` to `last` (UTC days) by anyone:
    ({url_key: [(timestamp, address as the archive spells it), ...] oldest first}, whether the
    index cut the answer short)."""
    r = fetch(session, CDX, params={"url": prefix, "matchType": "prefix", "output": "json", "fl": "timestamp,original",
                                    "from": first.replace("-", ""), "to": last.replace("-", ""),
                                    "filter": "statuscode:200", "limit": str(COPIES_LIMIT)}, timeout=120)
    rows = r.json()[1:] if r.text.strip() else []
    out: dict[str, list[tuple[str, str]]] = {}
    for ts, original in rows:
        out.setdefault(url_key(original), []).append((ts, original))
    for v in out.values():
        v.sort()
    return out, len(rows) >= COPIES_LIMIT


PAGE_LOOKUPS = 60  # at most this many pages are looked up one by one when the store-wide lookup fails or lists nothing


def sent_between(store: str, first: str, last: str) -> set[str]:
    """Addresses of the store's pages for which the archive accepted a request of ours on one of
    these UTC days. The log files are named by the Israeli day, so the neighbouring files are read too."""
    day = dt.date.fromisoformat
    names = {(day(first) + dt.timedelta(days=n)).isoformat() for n in range(-1, (day(last) - day(first)).days + 2)}
    return {r["url"] for name in sorted(names) if (ARCHIVE_LOG / f"{name}.csv").exists()
            for r in read_csv(ARCHIVE_LOG / f"{name}.csv")
            if r.get("store") == store and r.get("result") in ("submitted", "saved")
            and first <= (r.get("submitted_at") or "")[:10] <= last}


def lookup_order(listed: list[str], sent: set[str]) -> list[str]:
    """The pages to look up one by one: those we sent in these days first (a copy of them is the
    likeliest to exist), each group in a fixed order, so that two runs ask about the same pages."""
    return sorted(listed, key=lambda u: (u not in sent, hashlib.md5(u.encode()).hexdigest()))


def copies_of_pages(session, urls: list[str], first: str, last: str) -> dict[str, list[tuple[str, str]]]:
    """The same as `copies_between` for a short list of pages, with one index lookup per page: the
    way round a store whose store-wide lookup the index does not answer. Finds copies of the page's
    own address only (no ?variant= copies). A page whose lookup fails is left out."""
    out: dict[str, list[tuple[str, str]]] = {}
    for url in urls:
        try:
            r = fetch(session, CDX, params={"url": url, "output": "json", "fl": "timestamp,original",
                                            "from": first.replace("-", ""), "to": last.replace("-", ""),
                                            "filter": "statuscode:200"}, timeout=60)
            rows = r.json()[1:] if r.text.strip() else []
        except (requests.RequestException, ValueError):
            rows = None
        time.sleep(DELAY)
        if rows is None:
            continue
        out.setdefault(url_key(url), [])
        out[url_key(url)] += sorted((ts, original) for ts, original in rows)
    return out


def plain_copies(copies: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The copies of the page's own address, without a query (?variant=..., ?section_id=...), when
    there are any: a copy of another variant can show another price. All of them otherwise."""
    return [c for c in copies if "?" not in c[1]] or copies


def middle_copy(copies: list[tuple[str, str]], first: str, last: str) -> tuple[str, str]:
    """The copy made nearest the middle of the range: the least likely to be from before the
    store's change on the first day or after its change on the last."""
    day = lambda d: dt.datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
    mid = day(first) + (day(last) + dt.timedelta(days=1) - day(first)) / 2
    at = lambda ts: dt.datetime.strptime(ts, "%Y%m%d%H%M%S").replace(tzinfo=dt.timezone.utc)
    return min(copies, key=lambda c: abs(at(c[0]) - mid))


def same_price(a: str, b: str) -> bool:
    try:
        return abs(float(a) - float(b)) < 0.005
    except (TypeError, ValueError):
        return False


def break_verdict(html: str, full: str, sale: str, before: str = "") -> tuple[str, str]:
    """('full' | 'full?' | 'sale' | 'sale?' | 'neither', the place the deciding number appears).

    Usually a discount ends with the price rising, and the copy is told apart by which price it
    shows. When the price stayed and only the "before" price went (Factory 54, 11 and 14 Dec 2026),
    `full` equals `sale`; the copy then shows the discount ('sale') if the earlier "before" price is
    still on it next to a currency sign or a price label, and the price alone ('full') if not."""
    if before and same_price(full, sale) and not same_price(before, full):
        (b, b_strong), (p, p_strong) = find_number(html, before), find_number(html, full)
        if b and b_strong:
            return "sale", b
        if p:
            return "full" + ("" if p_strong and not b else "?"), p
        return ("sale?", b) if b else ("neither", "")
    (f, f_strong), (s, s_strong) = find_number(html, full), find_number(html, sale)
    if s and s_strong:
        return "sale", s
    if f:
        return "full" + ("" if f_strong and not s else "?"), f
    return ("sale?", s) if s else ("neither", "")


def parse_periods(args: list[str]) -> tuple[list[tuple[str, str, str]], int]:
    """(['foxhome', '2026-12-02', '2026-12-06;', 'betili', ...] and an optional last number)
    -> ([(store, first day, last day), ...], pages to read per period)."""
    pages = 20
    if args and args[-1].isdigit():
        pages, args = int(args[-1]), args[:-1]
    periods = []
    for part in " ".join(args).split(";"):
        words = part.split()
        if not words:
            continue
        if len(words) != 3 or not all(re.fullmatch(r"\d{4}-\d\d-\d\d", w) for w in words[1:]) or words[1] > words[2]:
            raise SystemExit(f"cannot read {part.strip()!r}: expected <store> <first day> <last day>")
        periods.append((words[0], words[1], words[2]))
    if not periods:
        raise SystemExit("no period given: break <store> <first day> <last day> [; ...] [pages]")
    return periods, pages


def break_main(args: list[str]) -> int:
    periods, pages = parse_periods(args)
    stores = {s["id"]: s for s in load_stores()}
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    text = ["## Copies from days at full price", ""]
    for store, first, last in periods:
        if store not in stores:
            raise SystemExit(f"unknown store {store!r}")
        history = read_csv(HISTORY / f"{store}.csv")
        products = full_price_periods(history, first, last)
        urls = {r["product_id"]: r["url"] for r in read_csv(CURRENT / f"{store}.csv") if r.get("url")}
        back = sum(1 for p in products.values() if p["back"])
        head = f"{store}, {first} to {last}: {len(products)} products at full price on every one of these days after a discount ({back} discounted again later)"
        # An empty store-wide answer is not trusted: on 30 Dec 2026 the index listed no Deal Cosmetics
        # page for 27 Dec, a day from which 16 copies had been read two days before. So an empty
        # answer, like a failed one, is followed by lookups of single pages.
        try:
            copies, cut = copies_between(s, store_prefix(stores[store]), first, last)
            doubt = "" if copies else "listed no copy of any page of the store"
        except (requests.RequestException, ValueError) as e:
            copies, cut, doubt = {}, False, f"was not answered ({failure(e)})"
        time.sleep(DELAY)
        one_by_one = None
        if doubt:
            listed = [urls[pid] for pid in products if urls.get(pid)]
            sent = sent_between(store, first, last)
            ask = lookup_order(listed, sent)[:PAGE_LOOKUPS]
            asked = copies_of_pages(s, ask, first, last)
            if not asked:
                text += [f"### {head}", "", f"The store-wide lookup {doubt}"
                         + (f", and none of {len(ask)} lookups of single pages was answered" if ask else "")
                         + "; nothing is known for this period.", ""]
                print("\n".join(text[-4:]), flush=True)
                continue
            copies = {k: v for k, v in asked.items() if v}
            one_by_one = (len(asked), len(ask), doubt, len(listed), sum(1 for u in ask if u in sent))
        found = sorted((pid for pid in products if url_key(urls.get(pid, "")) in copies),
                       key=lambda pid: hashlib.md5(urls[pid].encode()).hexdigest())
        if one_by_one:
            first_line = (f"The store-wide lookup {one_by_one[2]}, so {one_by_one[1]} of the {one_by_one[3]} pages of these products "
                          f"were looked up one by one ({one_by_one[4]} of them pages we sent in these days, asked first): "
                          f"the index answered for {one_by_one[0]}, and {len(found)} have a copy from these days. "
                          f"Reading {min(pages, len(found))}.")
        else:
            first_line = (f"The archive holds copies of {len(copies)} of the store's pages from these days"
                          + (" (the index cut its answer short, so there may be more)" if cut else "")
                          + f"; {len(found)} of them are pages of these products. Reading {min(pages, len(found))}.")
        block = [f"### {head}", "", first_line, ""]
        print("\n".join(block), flush=True)
        rows, totals = [], {}
        for pid in found[:pages]:
            ts, original = middle_copy(plain_copies(copies[url_key(urls[pid])]), first, last)
            query = ("?" + original.split("?", 1)[1][:60]) if "?" in original else ""
            day = dt.datetime.strptime(ts, "%Y%m%d%H%M%S").date().isoformat()
            full = price_on(history, pid, day)[0]
            try:
                page = fetch(s, f"https://web.archive.org/web/{ts}id_/{original}", timeout=90)
                res, ctx = break_verdict(page.text, full, products[pid]["sale"], products[pid]["before"])
                if res.startswith("full") and same_price(full, products[pid]["sale"]):
                    # the label went and the price stayed: show more of the page around the price
                    whole = " ".join(page.text.split())
                    at = whole.find(ctx)
                    if at >= 0:
                        ctx = whole[max(0, at - 60):at + len(ctx) + 180]
            except (requests.RequestException, ValueError) as e:
                res, ctx = failure(e), ""
            time.sleep(DELAY)
            totals[res.split(":")[0]] = totals.get(res.split(":")[0], 0) + 1
            n = len(copies[url_key(urls[pid])])
            line = (f"| {urls[pid]}{query} | {ts[:8]} {ts[8:10]}:{ts[10:12]} | {n} | {full} | {products[pid]['sale']} | {products[pid]['before']} | {products[pid]['back']} | {res} | {ctx.replace('|', '/')[:300]} |")
            print(line, flush=True)
            rows.append(line)
        if rows:
            block += ["| page | copy made (UTC) | copies in these days | full price in the data | sale price before | 'before' price then | discount back on | result | where the number appears |",
                      "|---|---|---|---|---|---|---|---|---|"] + rows + [""]
        summary = "Result: " + (", ".join(f"{k} {v}" for k, v in sorted(totals.items())) or "no copy to read") + "."
        print(summary, flush=True)
        text += block + [summary, ""]
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write("\n".join(text) + "\n")
    return 0


def main(argv: list[str]) -> int:
    if argv and argv[0] == "break":
        return break_main(argv[1:])
    per_store = int(argv[0]) if argv else 4
    is_day = re.compile(r"\d{4}-\d{2}-\d{2}$").match
    began = next((a for a in argv[1:] if is_day(a)), None)
    only = {a for a in argv[1:] if not is_day(a)} or None
    unknown = (only or set()) - {s["id"] for s in load_stores()}
    if unknown:
        print("unknown store id: " + ", ".join(sorted(unknown)), flush=True)
        return 2
    days = sorted(f.stem for f in RUNS.glob("*.json"))  # the days a collection ran
    first_day = days[0]
    sample = pick_sample(per_store, first_day, days[-1], only, began)
    print(f"{len(sample)} pages to check: on sale every day from {began or first_day} to {days[-1]}", flush=True)
    younger = {t["store"]: min(x["since"] for x in sample if x["store"] == t["store"]) for t in sample if t.get("since")}
    note = ((f"Only discounts that began on {began}, with a page submitted since: " if began else
             "Stores with no discount running since the first day, sampled by their longest-running discounts: ")
            + ", ".join(f"{k} (since {v})" for k, v in younger.items()) + ".") if younger else ""
    if note:
        print(note, flush=True)
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    histories: dict[str, list[dict]] = {}
    lines, totals, sizes = [], {}, {}
    for t in sample:
        res, ctx, ts, price, before = "none", "", "", "", ""
        try:
            ts, size = latest_snapshot(s, t["url"], t.get("since", first_day))
            time.sleep(DELAY)
            if size:
                sizes.setdefault(t["store"], []).append(size)
            if ts:
                day = dt.datetime.strptime(ts, "%Y%m%d%H%M%S").date().isoformat()
                hist = histories.setdefault(t["store"], read_csv(HISTORY / f"{t['store']}.csv"))
                price, before = price_on(hist, t["product_id"], day)
                page = fetch(s, f"https://web.archive.org/web/{ts}id_/{t['url']}", timeout=90)
                time.sleep(DELAY)
                res, ctx = verdict(page.text, price, before) if price and before else ("no-data", "")
            else:
                ctx = why_none(s, t)
        except (requests.RequestException, ValueError) as e:
            res = failure(e)
        totals.setdefault(t["store"], {}).setdefault(res.split(":")[0], 0)
        totals[t["store"]][res.split(":")[0]] += 1
        line = f"| {t['store']} | {t['url']} | {ts[:8]} | {price} | {before} | {res} | {ctx.replace('|', '/')[:300]} |"
        print(line, flush=True)
        lines.append(line)
    head = ["| store | page | saved on | price | before | result | where the before price appears, or why there is no copy |", "|---|---|---|---|---|---|---|"]
    summary = ["| store | " + " | ".join(k for k in ("both", "both?", "price", "before", "before?", "neither", "none", "no-data", "failed")) + " |", "|---|---|---|---|---|---|---|---|---|---|"]
    for store, c in totals.items():
        summary.append(f"| {store} | " + " | ".join(str(c.get(k, 0)) for k in ("both", "both?", "price", "before", "before?", "neither", "none", "no-data", "failed")) + " |")
    text = "\n".join(["## Archived snapshots against the data", ""] + summary + [""] + ([note, ""] if note else []) + head + lines) + "\n"
    for t in unweighed_pages(per_store, set(sizes), only):  # stores the sample above could not weigh
        try:
            _, size = latest_snapshot(s, t["url"], first_day)
            if size:
                sizes.setdefault(t["store"], []).append(size)
        except (requests.RequestException, ValueError):
            pass
        time.sleep(DELAY)
    weights = ["## Weight of the saved pages", "",
               "Stored size of the page's HTML in the archive (compressed, without images and scripts): it compares",
               "the stores with each other; it is not the bandwidth one capture uses.", ""] + weight_lines(sizes)
    text += "\n" + "\n".join(weights) + "\n"
    print("\n".join(summary), flush=True)
    print("\n".join(weights), flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
