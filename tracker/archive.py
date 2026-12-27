"""Ask the Wayback Machine to save discounted product pages, so each one is archived every 3 days.

Today's share = products currently on sale whose URL falls in today's bucket (hash(url) % 3).
Products discounted for the longest time go first. A product whose discount just ended is saved
once more, at full price, before them (see todays_targets). Several runs per day continue where the
previous one stopped (URLs already logged today are skipped).

When the Wayback Machine answers that crawling one store's site is paused, that store's pages are
set aside for a while and the run goes on with the other stores; when the pause is over they take
their place in the order again (see HostPauses and submit_all).

The archive can also accept a request and only then find the site paused: the request gets a job
number, and the capture fails a moment later. So the run asks about each accepted request about a
minute afterwards (Saver.outcome) and treats such a late failure as the same pause; likewise when
the capture failed because the store's site refused the archive's crawler (403). A site that was
paused gets one page at a time for the rest of the run, each waiting for the outcome of the one
before: three pages a minute is what the stores' sites refuse, and a new run starts afresh.

When the Wayback Machine itself cannot be reached (connection refused or timed out), the run does
not give up: it waits 5, 10, 20, then 30 minutes and tries one page each time, and goes on as
before once an answer arrives (see unreachable and submit_all). The same when it answers "you need
to be logged in" to the account's keys, which it does for some minutes now and then.

When the Wayback Machine answers that the account's daily limit is used up, the run does not end
either: it waits 30 minutes at a time and tries one page, until the archive takes pages again or
the run's time is over. The job log gets the archive's answer in full. The limit met so far (5 and
8 Dec 2026, after about 2,000 captures in the UTC day) is one on bandwidth, "max-daily-bandwidth":
the bytes the archive downloads for our captures, not their number (the account's status showed
1,967 captures of 30,000 allowed). It was lifted between 23:40 and 01:09 UTC.

Environment:
  IA_ACCESS_KEY / IA_SECRET_KEY  archive.org S3 keys (optional; higher limits when set)
  MAX_SAVES                      max pages sent this run (default 2500); pages passed over because
                                 their site is paused do not count
  TIME_BUDGET_MIN                stop after this many minutes (default 330)
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import shutil
from pathlib import Path
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import requests

from .common import ARCHIVE_LOG, CURRENT, HISTORY, USER_AGENT, append_csv, load_stores, read_csv

def log_path(day: str):
    """Where this run appends its log. ARCHIVE_LOG_DIR (outside the repo) lets the workflow copy and
    commit the log every few minutes without racing the writer; it starts from the repo's copy."""
    d = os.environ.get("ARCHIVE_LOG_DIR")
    if not d:
        return ARCHIVE_LOG / f"{day}.csv"
    p = Path(d) / f"{day}.csv"
    src = ARCHIVE_LOG / f"{day}.csv"
    if not p.exists() and src.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, p)
    return p


LOG_FIELDS = ["date", "store", "product_id", "url", "sale_since", "result", "job_id", "submitted_at"]


def merge_logs(run_dir, repo_dir=ARCHIVE_LOG) -> int:
    """Append to the repo's logs the rows of this run's logs that are not there yet; returns how many.

    The repo's copy can hold rows this run never saw (another run pushed them after this run's
    checkout), so the run's file must never simply replace it. Existing rows are left untouched."""
    added = 0
    for src in sorted(Path(run_dir).glob("*.csv")):
        dst = Path(repo_dir) / src.name
        have = {tuple(r.get(f, "") for f in LOG_FIELDS) for r in read_csv(dst)}
        new = []
        for r in read_csv(src):
            k = tuple(r.get(f, "") for f in LOG_FIELDS)
            if k not in have:
                have.add(k)
                new.append(r)
        append_csv(dst, new, LOG_FIELDS)
        added += len(new)
    return added
SAVE = "https://web.archive.org/save"


def bucket(url: str) -> int:
    return int(hashlib.md5(url.encode()).hexdigest(), 16) % 3


ENDED_DAYS = 3  # a discount that ended is due once more: on its bucket's day among the ENDED_DAYS days from its end


def _sale(row: dict) -> bool:
    """The rule of collect.is_on_sale, applied to a history row."""
    try:
        return float(row["compare_at"]) > float(row["price"]) * 1.01
    except (KeyError, ValueError):
        return False


def ended_discounts(store_id: str, day: str) -> dict[str, str]:
    """Products of one store whose last discount ended in the ENDED_DAYS days up to `day`: id -> end date.

    The end date is the date of the first history row after the product's last on-sale row."""
    first = (dt.date.fromisoformat(day) - dt.timedelta(days=ENDED_DAYS - 1)).isoformat()
    last_sale, ended = {}, {}
    for r in read_csv(HISTORY / f"{store_id}.csv"):
        pid = r["product_id"]
        if _sale(r):
            last_sale[pid] = r["date"]
            ended.pop(pid, None)
        elif pid in last_sale and pid not in ended:
            ended[pid] = r["date"]
    return {pid: d for pid, d in ended.items() if first <= d <= day}


def todays_targets(day: str) -> list[dict]:
    """Pages due today: on-sale products in today's bucket, and products whose discount just ended.

    A product whose discount ended is due once, without a discount, on its bucket's day within
    ENDED_DAYS days of the end: a copy of the page at full price is the evidence that the "before"
    price was charged. Such rows have an empty sale_since and go first, since they cannot be made up
    later; then the on-sale pages, every store getting the same share of its pages due."""
    b = dt.date.fromisoformat(day).toordinal() % 3
    done = {r["url"] for r in read_csv(ARCHIVE_LOG / f"{day}.csv") if r["result"] in ("submitted", "saved", "recent")}
    out, ended_out = [], []
    for s in load_stores():
        ended = ended_discounts(s["id"], day)
        due = []
        for r in read_csv(CURRENT / f"{s['id']}.csv"):
            if not r["url"]:
                continue
            # only products seen in the last 2 days (skip ones that disappeared)
            if (dt.date.fromisoformat(day) - dt.date.fromisoformat(r["last_seen"])).days > 1:
                continue
            if bucket(r["url"]) != b:
                continue
            t = {"store": s["id"], "product_id": r["product_id"], "url": r["url"], "sale_since": r["sale_since"]}
            if r["on_sale"] == "1":
                due.append(t)
            elif r["product_id"] in ended and r["url"] not in done:
                ended_out.append((ended[r["product_id"]], _shuffle_key(r["url"]), dict(t, sale_since="")))
        # inside a store: longest discounts first, discounts of the same age in a fixed shuffle (by URL hash)
        due.sort(key=lambda r: (r["sale_since"] or "9999", _shuffle_key(r["url"])))
        # a page's place is how far down its own store's list it stands (0 to 1), counted over all the
        # store's pages of the day, also those already sent, so the order is the same in every run of the day
        for i, r in enumerate(due):
            if r["url"] not in done:
                out.append(((i + 0.5) / len(due), _shuffle_key(r["url"]), r))
    # every store gets the same share of its on-sale pages due today, whatever the age of its discounts:
    # when a run stops, about the same fraction of each store's list has been sent
    out.sort(key=lambda t: t[:2])
    # ended discounts go before all of them, earliest end first
    ended_out.sort(key=lambda e: e[:2])
    return [t for _, _, t in ended_out] + [r for _, _, r in out]


def _shuffle_key(url: str) -> str:
    return hashlib.md5(url.encode()).hexdigest()[8:]


HOST_BLOCKS = "blocks access"  # in the reply "the target server blocks access to <page>. (http status=403)"
HOST_PAUSED = "host is paused"  # in the Wayback Machine's reply "crawling this host is paused because ..."
HOST_PAUSE_MIN = 15  # the first pause; each further one in a row is twice as long, up to HOST_PAUSE_MAX_MIN
HOST_PAUSE_MAX_MIN = 60
# what Saver.save returns when no answer came from the Wayback Machine at all (the name of the requests exception)
NO_ANSWER = {"ConnectTimeout", "ConnectionError", "ReadTimeout", "Timeout", "SSLError", "ProxyError", "ChunkedEncodingError"}
DOWN_WAIT_MIN = 5  # the first wait when the archive cannot be reached; each further one in a row is twice as long
DOWN_WAIT_MAX_MIN = 30
DAILY_LIMIT = "daily-limit"  # what Saver.save returns when the archive says the account's allowance for the day (bandwidth or captures) is used up
DAILY_LIMIT_WAIT_MIN = 30  # then nothing is sent for this long, and one page is tried


NOT_LOGGED_IN = "you need to be logged in"  # the archive's sign-in service fails now and then and it answers this to valid keys


SERVER_ERROR = re.compile(r"http-5\d\d")  # Saver.save's result when the archive answered four times with a server error page


def unreachable(result: str) -> bool:
    """True when the result of a request means the Wayback Machine did not answer at all,
    answered that it does not know the account (seen for six minutes on 6 Dec 2026), or answered
    with a server error of its own (503 for four minutes on 8 Dec 2026)."""
    if SERVER_ERROR.fullmatch(result):
        return True
    return result.startswith("error:") and (result[6:] in NO_ANSWER or result[6:].startswith(NOT_LOGGED_IN))


OUTCOME_AFTER = 45  # seconds after a request is accepted before asking what became of it
OUTCOME_AGAIN = 30  # seconds before asking again while the capture is still running
OUTCOME_TRIES = 4


class HostPauses:
    """Store sites the Wayback Machine has stopped crawling for the moment.

    The reply "crawling this host is paused" is about one site, not about our account. Its pages
    are left alone for HOST_PAUSE_MIN minutes (not submitted, not logged, so they stay due) while
    the other stores' pages go on. After that the site is on trial: one page at a time is sent, so
    a site that is still paused costs one request, not a burst. The trial ends when accepted() is
    called; submit_all does that only when it cannot ask what became of a request.

    A site that is paused again and again waits longer each time (15, 30, then 60 minutes), until
    one of its pages is taken or saved."""

    def __init__(self, minutes: float = HOST_PAUSE_MIN, max_minutes: float = HOST_PAUSE_MAX_MIN):
        self.seconds = 60 * minutes
        self.max_seconds = max(60 * max_minutes, self.seconds)
        self.until: dict[str, float] = {}
        self.trial: set[str] = set()
        self.strikes: dict[str, int] = {}  # pauses in a row, per site
        self.lock = threading.Lock()

    def pause(self, url: str) -> float:
        """Pause the site; returns for how many seconds. Answers that arrive while the site is
        already paused (pages sent before the pause) do not make the pause longer."""
        host = urlparse(url).netloc
        with self.lock:
            if self.until.get(host, 0) > time.time():
                return self.until[host] - time.time()
            self.strikes[host] = self.strikes.get(host, 0) + 1
            wait = min(self.seconds * 2 ** (self.strikes[host] - 1), self.max_seconds)
            self.until[host] = time.time() + wait
            self.trial.add(host)
            return wait

    def saved(self, url: str) -> None:
        """A page of this site was saved: the next pause starts short again. The site stays on trial."""
        with self.lock:
            self.strikes.pop(urlparse(url).netloc, None)

    def accepted(self, url: str) -> None:
        """The archive took a page of this site, so the site is no longer on trial."""
        with self.lock:
            self.trial.discard(urlparse(url).netloc)
            self.strikes.pop(urlparse(url).netloc, None)

    def on_trial(self, url: str) -> bool:
        with self.lock:
            return urlparse(url).netloc in self.trial

    def paused(self, url: str) -> bool:
        with self.lock:
            return self.until.get(urlparse(url).netloc, 0) > time.time()

    def seconds_left(self, urls) -> float:
        """How long until the first of these pages' sites may be tried again (0 if one already may)."""
        with self.lock:
            return max(0.0, min((self.until.get(urlparse(u).netloc, 0) for u in urls), default=0) - time.time())


class Saver:
    def __init__(self):
        self.key = os.environ.get("IA_ACCESS_KEY")
        self.secret = os.environ.get("IA_SECRET_KEY")
        self.s = requests.Session()
        self.s.headers["User-Agent"] = USER_AGENT
        if self.key and self.secret:
            self.s.headers.update({"Accept": "application/json", "Authorization": f"LOW {self.key}:{self.secret}"})
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.pause_until = 0.0
        self._status_at = 0.0
        self._available = 0
        self._told: set[str] = set()
        self.why: dict[str, str] = {}  # job number -> why its capture failed, for the job log only
        self.account: dict = {}  # the archive's last answer about the account (/save/status/user), for the job log only

    @property
    def authed(self) -> bool:
        return bool(self.key and self.secret)

    def _wait_capacity(self, max_wait: float = 900) -> None:
        """Authenticated only: wait until the account has a free capture slot (SPN2 /save/status/user)."""
        t_end = time.time() + max_wait
        while not self.stop.is_set() and time.time() < t_end:
            with self.lock:
                if time.time() - self._status_at > 3:
                    try:
                        j = self.s.get(SAVE + "/status/user", timeout=30).json()
                        self._available = int(j.get("available", 1))
                        self.account = j if isinstance(j, dict) else {}
                        if j.get("daily_captures_limit") and j.get("daily_captures", 0) >= j["daily_captures_limit"]:
                            print(f"stopping: the account's status shows the day's captures used up: {j}", flush=True)
                            self.stop.set()
                    except (requests.RequestException, ValueError, TypeError):
                        self._available = 1  # status endpoint unavailable: fall back to trying
                    self._status_at = time.time()
                if self._available > 0:
                    self._available -= 1
                    return
            time.sleep(4)

    def _throttle(self):
        while True:
            with self.lock:
                wait = self.pause_until - time.time()
            if wait <= 0:
                return
            time.sleep(min(wait, 10))

    def _pause(self, seconds: float):
        with self.lock:
            self.pause_until = max(self.pause_until, time.time() + seconds)

    def save(self, url: str) -> tuple[str, str]:
        """Returns (result, job_id)."""
        last = "error"
        for attempt in range(4):
            if self.stop.is_set():
                return "skipped", ""
            self._throttle()
            try:
                if self.authed:
                    self._wait_capacity()
                    if self.stop.is_set():
                        return "skipped", ""
                    r = self.s.post(SAVE, data={"url": url, "if_not_archived_within": "2d", "skip_first_archive": "1"}, timeout=60)
                else:
                    r = self.s.get(f"{SAVE}/{url}", timeout=180)
            except requests.RequestException as e:
                time.sleep(15 * (attempt + 1))
                last = f"error:{type(e).__name__}"
                continue
            if r.status_code == 429:
                self._pause(60 * (attempt + 1))
                last = "rate-limited"
                continue
            if self.authed:
                try:
                    j = r.json()
                except ValueError:
                    last = f"http-{r.status_code}"
                    time.sleep(10)
                    continue
                if j.get("job_id"):
                    return "submitted", j["job_id"]
                msg = (j.get("message") or j.get("status_ext") or "").lower()
                if ("daily" in msg and "limit" in msg) or "per day" in msg or "max-daily" in str(j.get("status_ext") or "").lower():
                    # submit_all waits and tries again later; the job log gets the whole answer once
                    if DAILY_LIMIT not in self._told:
                        self._told.add(DAILY_LIMIT)
                        print(f"archive answered for {url}: {j}; the account's status: {self.account or 'not known'}", flush=True)
                    return DAILY_LIMIT, ""
                if "active" in msg or "concurrent" in msg or "session" in msg:
                    self._pause(30)
                    last = "busy"
                    continue
                if "already" in msg or "within" in msg or "same snapshot" in msg:
                    host = "recent:" + urlparse(url).netloc
                    if host not in self._told:
                        # once per site and run: the answer says how old the copy is that the archive has
                        self._told.add(host)
                        print(f"archive answered for {url}: {j}", flush=True)
                    return "recent", ""
                if msg[:60] not in self._told:
                    # the log keeps 60 characters; the job log gets the whole answer once
                    self._told.add(msg[:60])
                    print(f"archive answered for {url}: {msg or r.status_code}", flush=True)
                return f"error:{msg[:60] or r.status_code}", ""
            # anonymous: success is a redirect/200 to the snapshot
            if r.status_code in (200, 301, 302):
                return "saved", ""
            if r.status_code in (520, 523, 403):
                return f"error:http-{r.status_code}", ""
            last = f"http-{r.status_code}"
            time.sleep(15)
        return last, ""


    def outcome(self, job_id: str) -> str:
        """What became of an accepted request: 'saved', 'paused' (the store's site was paused after
        all, so nothing was saved), 'blocked' (the store's site refused the archive's crawler),
        'failed' (any other reason) or 'pending' (not known yet)."""
        try:
            j = self.s.get(f"{SAVE}/status/{job_id}", timeout=30).json()
        except (requests.RequestException, ValueError):
            return "pending"
        status = str(j.get("status") or "").lower() if isinstance(j, dict) else ""
        if status == "success":
            if str(j.get("http_status") or "200")[:1] in "23":
                return "saved"
            self.why[job_id] = f"the store answered {j.get('http_status')}"  # that answer was saved, not the page
            return "failed"
        if status == "error":
            why = f"{j.get('status_ext') or ''} {j.get('message') or ''}".lower()
            if HOST_PAUSED in why:
                return "paused"
            if HOST_BLOCKS in why:
                return "blocked"
            said = f"{j.get('status_ext') or j.get('exception') or ''} {j.get('message') or ''}".strip()
            self.why[job_id] = re.sub(r"https?://\S+", "the page", said)[:100] or "no reason given"  # one reason, whatever the page
            return "failed"
        return "pending"


def submit_all(batch: list[dict], saver, logfile, day: str, deadline: float, workers: int, hosts: HostPauses | None = None, limit: int | None = None) -> dict[str, int]:
    """Submit the pages in order and log every answer; returns how many of each result.

    limit is the most requests this run may send (MAX_SAVES). It counts pages actually sent, so
    the pages of a paused site, which are passed over, do not use it up: when thousands of pages
    at the head of the order belong to paused sites, the run still reaches the pages after them.

    Each worker takes the first page in the order whose site is not paused. So a paused site's
    pages are passed over, and once the pause is over they are next again (first a single page,
    then the rest), without waiting for the other stores' pages to finish. Whatever is not logged
    stays due for the next run.

    If the saver can tell what became of an accepted request (Saver.outcome), the workers also ask
    about each one a little later. A capture that failed because the site was paused pauses the
    site here too, and from then on the site stays on trial until the run ends: one page at a
    time, the next one only when the outcome of the last is known. The log is not touched by
    this: the row of an accepted request stays "submitted".

    When the Wayback Machine itself does not answer, or answers with a server error (unreachable), nothing is sent for 5 minutes,
    then one page is tried; while it still does not answer the waits double up to 30 minutes, until
    the run's time is over. Such failures are logged as before but do not count towards giving up:
    an outage of an hour should cost the run that hour, not the hours after it.

    When the Wayback Machine answers that the account's captures for the day are used up
    (DAILY_LIMIT), nothing is sent for 30 minutes, then one page is tried, and so on until a page
    is taken again or the run's time is over: a run that meets the limit keeps the hours that
    come after the limit is lifted. Each try is logged; the pages stay due."""
    hosts = hosts or HostPauses()
    ask = getattr(saver, "outcome", None) if saver.authed else None
    watch: list[list] = []  # [when to ask, times asked, page, is this its site's trial page]
    outcomes: dict[str, dict[str, int]] = {}  # store -> outcome -> how many, for the job log
    reasons: dict[str, dict[str, int]] = {}  # store -> why a capture failed -> how many, for the job log
    lock = threading.Lock()  # guards the log, the counters and the list of pages left
    counts: dict[str, int] = {}
    fails = [0]  # consecutive failures; a long streak means the archive stopped accepting us
    pending = list(batch)
    trying: set[str] = set()  # sites on trial that have their one page out right now
    sent = [0]  # pages taken for sending, against limit
    # the archive itself not answering, or the account's day used up ("limited"): wait, then one page
    down = {"until": 0.0, "strikes": 0, "probe": False, "limited": False}

    def spent() -> bool:
        return limit is not None and sent[0] >= limit

    def take():
        """The next page to submit, or None when every page left belongs to a paused site
        (or the run has sent as many as it may)."""
        with lock:
            if spent() or down["until"] > time.time() or (down["strikes"] and down["probe"]):
                return None
            for i, t in enumerate(pending):
                if hosts.paused(t["url"]):
                    continue
                if hosts.on_trial(t["url"]):
                    host = urlparse(t["url"]).netloc
                    if host in trying:
                        continue
                    trying.add(host)
                sent[0] += 1
                down["probe"] = bool(down["strikes"])  # after an outage: this page shows whether the archive is back
                return pending.pop(i)
        return None

    def total_outcomes() -> dict[str, int]:
        out: dict[str, int] = {}
        for by in outcomes.values():
            for k, v in by.items():
                out[k] = out.get(k, 0) + v
        return out

    def check_outcomes():
        """Ask about the accepted requests whose time has come (a few at most, then back to submitting)."""
        for _ in range(3):
            with lock:
                due = next((w for w in watch if w[0] <= time.time()), None)
                if due is None:
                    return
                watch.remove(due)
            _, asked, t, trial = due
            res = ask(t["job_id"])
            with lock:
                if res == "pending" and asked + 1 < OUTCOME_TRIES:
                    watch.append([time.time() + OUTCOME_AGAIN, asked + 1, t, trial])
                    continue
                by = outcomes.setdefault(t["store"], {})
                by[res] = by.get(res, 0) + 1
                if res in ("paused", "blocked"):
                    # either way the store's site is turning the archive away: stop sending its pages for a while
                    new = not hosts.paused(t["url"])
                    wait = hosts.pause(t["url"])
                    if new:
                        said = "crawling is paused" if res == "paused" else "the site refused the archive's crawler"
                        print(f"{urlparse(t['url']).netloc}: a capture failed because {said}; its pages wait {wait / 60:.0f} minutes", flush=True)
                elif res == "saved":
                    hosts.saved(t["url"])
                elif res == "failed":
                    why = getattr(saver, "why", {}).pop(t["job_id"], "") or "no reason given"
                    reasons.setdefault(t["store"], {}).setdefault(why, 0)
                    reasons[t["store"]][why] += 1
                if trial:
                    trying.discard(urlparse(t["url"]).netloc)

    def submit(t) -> bool:
        """Returns True when the page is its site's trial page and its outcome is still awaited."""
        res, job = saver.save(t["url"])
        if res == "skipped":
            return False  # not logged, so the page stays due for the next run
        held = False
        row = dict(t, date=day, result=res, job_id=job, submitted_at=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"))
        with lock:
            append_csv(logfile, [row], LOG_FIELDS)
            counts[res.split(":")[0]] = counts.get(res.split(":")[0], 0) + 1
            down["probe"] = False
            limited = res == DAILY_LIMIT
            if down["strikes"] and not unreachable(res) and not limited:
                print("the Wayback Machine takes pages again" if down["limited"] else "the Wayback Machine answers again", flush=True)
                down["strikes"], down["limited"] = 0, False
            if unreachable(res):
                # the archive itself is not answering: wait and try one page, instead of counting towards giving up
                if down["until"] <= time.time():
                    down["strikes"] += 1
                    wait = 60 * min(DOWN_WAIT_MIN * 2 ** (down["strikes"] - 1), DOWN_WAIT_MAX_MIN)
                    down["until"] = time.time() + wait
                    print(f"the Wayback Machine does not answer ({res}); nothing is sent for {wait / 60:.0f} minutes, then one page", flush=True)
            elif limited:
                # the account's captures for the day are used up: wait and try one page, instead of ending the run
                if down["until"] <= time.time():
                    down["strikes"] += 1
                    down["limited"] = True
                    down["until"] = time.time() + 60 * DAILY_LIMIT_WAIT_MIN
                    print(f"the Wayback Machine says the account's daily limit is reached; nothing is sent for {DAILY_LIMIT_WAIT_MIN} minutes, then one page", flush=True)
            elif HOST_PAUSED in res:
                # one site's problem: set the site aside, and do not count it towards giving up
                new = not hosts.paused(t["url"])
                wait = hosts.pause(t["url"])
                if new:
                    print(f"{urlparse(t['url']).netloc}: crawling paused by the Wayback Machine; its pages wait {wait / 60:.0f} minutes", flush=True)
            else:
                fails[0] = 0 if res in ("submitted", "saved", "recent") else fails[0] + 1
                if ask and job:
                    # accepted is not saved yet: ask later, and keep a site on trial waiting for the answer
                    held = urlparse(t["url"]).netloc in trying
                    watch.append([time.time() + OUTCOME_AFTER, 0, dict(t, job_id=job), held])
                elif fails[0] == 0 and not ask:
                    hosts.accepted(t["url"])  # without outcomes to ask about, accepted is the best we know
            if fails[0] >= 25 and not saver.stop.is_set():
                print(f"stopping: {fails[0]} failures in a row (last: {res}); the rest stays due for the next run", flush=True)
                saver.stop.set()
            n = sum(counts.values())
            if n % 100 == 0:
                print(n, counts, "outcomes so far:", total_outcomes(), flush=True)
        if saver.authed:
            time.sleep(1)
        return held

    def worker():
        while not saver.stop.is_set():
            if time.time() > deadline:
                saver.stop.set()
                return
            if ask:
                check_outcomes()
            t = take()
            if t is not None:
                held = False
                try:
                    held = submit(t)
                finally:
                    if not held:
                        with lock:
                            trying.discard(urlparse(t["url"]).netloc)
                continue
            with lock:
                left = [p["url"] for p in pending]
                out = down["until"] - time.time()
            if not left or spent():
                return
            wait = max(hosts.seconds_left(left), out)
            if time.time() + wait > deadline:
                return  # the pages of paused sites, or all of them if the archive is down, stay due for the next run
            # 0 = a site on trial has its one page out right now; with outcomes to ask about, wake sooner
            time.sleep(min(wait, 10 if watch else 30) or 2)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for f in [ex.submit(worker) for _ in range(workers)]:
            f.result()
    if pending and spent():
        print(f"sent the {limit} pages this run may send; {len(pending)} more stay due", flush=True)
    elif pending and down["strikes"] and down["limited"]:
        print(f"the account's daily limit was not lifted before the run's time was over; {len(pending)} pages stay due", flush=True)
    elif pending and down["strikes"]:
        print(f"the Wayback Machine did not answer until the run's time was over; {len(pending)} pages stay due", flush=True)
    elif pending and down["until"] > time.time():
        # a page sent before the stop was answered meanwhile, so the strikes are back at zero, but the stop still ran
        print(f"the run's time was over during a stop after the Wayback Machine did not answer; {len(pending)} pages stay due", flush=True)
    elif pending and not saver.stop.is_set():
        print(f"{len(pending)} pages of paused sites were not submitted; they stay due", flush=True)
    if outcomes:
        print("what became of the accepted requests we asked about (the rest were not asked before the run ended):", flush=True)
        for store, by in outcomes.items():
            print(f"  {store}: " + ", ".join(f"{k} {v}" for k, v in sorted(by.items())), flush=True)
    if reasons:
        print("why captures failed (other than a paused site):", flush=True)
        for store, by in reasons.items():
            print(f"  {store}: " + ", ".join(f"{k} {v}" for k, v in sorted(by.items(), key=lambda kv: -kv[1])), flush=True)
    return counts


LATE_START_MIN = 30  # a run that starts this close to midnight works on the next day's share


def run_day(now: dt.datetime | None = None) -> str:
    """The day whose share this run works on, fixed when the run starts.

    Normally today (Israel time, as in common.today). The night run is started by GitHub around
    midnight Israel time, sometimes a few minutes before it; such a run would spend its five hours
    on a day that is over and whose pages are mostly done, while the new day's share waits. So a
    run that starts in the last LATE_START_MIN minutes of a day counts for the next day."""
    il = dt.timezone(dt.timedelta(hours=int(os.environ.get("TZ_OFFSET_HOURS", "2"))))
    now = (now or dt.datetime.now(il)).astimezone(il)
    return (now + dt.timedelta(minutes=LATE_START_MIN)).date().isoformat()


def main() -> int:
    day = run_day()
    targets = todays_targets(day)
    max_saves = int(os.environ.get("MAX_SAVES", "2500"))
    deadline = time.time() + 60 * float(os.environ.get("TIME_BUDGET_MIN", "330"))
    saver = Saver()
    workers = 6 if saver.authed else 3
    print(f"{day}: {len(targets)} pages due today; submitting up to {max_saves} ({'authenticated' if saver.authed else 'anonymous'}, {workers} workers)", flush=True)
    counts = submit_all(targets, saver, log_path(day), day, deadline, workers, limit=max_saves)
    print("done:", counts, f"remaining today: {len(targets) - sum(v for k, v in counts.items() if k in ('submitted', 'saved', 'recent'))}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--merge-log":
        print("archive log: merged", merge_logs(sys.argv[2]), "new rows", flush=True)
        sys.exit(0)
    sys.exit(main())
