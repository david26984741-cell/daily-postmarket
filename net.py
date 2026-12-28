#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
net.py — 對 期交所 / 證交所 / 櫃買中心 的共用連線層 (純標準庫)。

原本每支程式各寫一套 urllib 呼叫, 而且是「一個抓完才抓下一個」:
  · 櫃買中心在 15:15~15:50 常常一卡就是 45~120 秒, 整個排程跟著停在那裡等;
  · 快報 (tools/flash.py) 與主抓取 (scrape.py) 會各自把同一份證交所行情再抓一次;
  · 失敗後的重試間隔寫死 5 / 15 / 30 秒, 甚至 30 分鐘。
這裡把它們收斂成一個 request():

  同站限流    每個網站一條「車道」: 同時連線數上限 + 相鄰請求的最小間隔。
              不同網站互不相等, 可以放心同時抓; 同一網站不會因為平行而被當成攻擊。
              證交所的防火牆最嚴 (短時間多次請求會回 307 並擋一陣子) → 一次一個、間隔 2.5 秒。
  快速重試    逾時 / 連線中斷 / 429 / 5xx 等暫時性錯誤 → 1、3、6 秒後重試, 不再一等就是半分鐘。
  整體時限    除了每次 socket 讀取的 timeout, 另有「這個請求總共最多花多久」— 對方慢慢吐資料也卡不住。
  避險請求    hedge=(秒, 次數): 等了幾秒還沒回來就「再發一個」, 誰先回來用誰 (專治櫃買中心偶發的卡死)。
  本次快取    同一次執行內, 相同的請求只會真的發出去一次 (scrape 與 flash 共用同一份回應)。
              預設關閉 (回補工具一跑幾千個請求, 全留在記憶體會爆); 每日排程入口 tools/daily.py 才打開。
  gzip        一律告訴對方可以壓縮, 大檔 (證交所全市場行情約 2 MB) 傳輸時間少一半以上。
  耗時紀錄    每個請求花多久、重試幾次都記下來, 結束時印成一張表 — 哪個來源慢一眼看得出來。

所有函式都可以從多個執行緒同時呼叫。
"""
import os, time, gzip, zlib, queue, socket, threading, http.client
import urllib.request, urllib.error
from urllib.parse import urlencode, urlsplit
from concurrent.futures import ThreadPoolExecutor

UA = "Mozilla/5.0 (compatible; daily-postmarket-bot/1.0)"
# TWSE/TPEx 的 WAF 會間歇性阻擋非瀏覽器 UA (HTTP 307), 對這兩來源一律使用瀏覽器 UA。
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

# 值得重試的 HTTP 狀態: 對方暫時性的毛病 (含 Cloudflare 52x、證交所防火牆的 307、期交所偶發的 403)。
# 其餘 4xx (404 等) 重試沒有意義, 直接拋出。
RETRY_CODES = {307, 403, 408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 526}
BACKOFF = (1.0, 3.0, 6.0, 10.0)


class Lane:
    """一個網站的車道: 同時最多 limit 個請求, 相鄰兩個請求的「起跑」至少相隔 gap 秒。"""

    def __init__(self, limit, gap=0.0):
        self.limit, self.gap = limit, gap
        self._sem = threading.BoundedSemaphore(limit)
        self._lock = threading.Lock()
        self._next = 0.0

    def __enter__(self):
        self._sem.acquire()
        if self.gap > 0:
            with self._lock:
                now = time.monotonic()
                wait = self._next - now
                self._next = max(now, self._next) + self.gap
            if wait > 0:
                time.sleep(wait)
        return self

    def __exit__(self, *exc):
        self._sem.release()
        return False


def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


LANES = {
    "www.taifex.com.tw":   Lane(int(_env_float("NET_TAIFEX_PARALLEL", 6)), 0.0),
    "www.twse.com.tw":     Lane(1, _env_float("NET_TWSE_GAP", 2.5)),
    "openapi.twse.com.tw": Lane(1, 0.5),
    "www.tpex.org.tw":     Lane(4, 0.2),
}
_DEFAULT_LANE = Lane(2, 0.2)
_lanes_lock = threading.Lock()


def lane_for(url):
    host = urlsplit(url).netloc.lower()
    with _lanes_lock:
        ln = LANES.get(host)
        if ln is None:
            ln = LANES[host] = Lane(_DEFAULT_LANE.limit, _DEFAULT_LANE.gap)
        return ln


# ----------------------------------------------------------------------------- 耗時紀錄
STATS = []
_stats_lock = threading.Lock()
_T0 = time.monotonic()


def _note(url, label, t_start, tries, ok, size=0, err="", cached=False, queued=0.0):
    """t_start = 真正開始連線的時刻 (排隊等車道的時間另記在 queued)。"""
    u = urlsplit(url)
    with _stats_lock:
        STATS.append({"host": u.netloc, "label": label or u.path.rsplit("/", 1)[-1] or u.path,
                      "at": round(t_start - _T0, 2), "sec": round(time.monotonic() - t_start, 2),
                      "queued": round(queued, 2),
                      "tries": tries, "ok": ok, "bytes": size, "err": err, "cached": cached})


def summary(markdown=False):
    """本次執行所有請求的耗時表 (依起跑時間排序)。"""
    with _stats_lock:
        rows = sorted((s for s in STATS if not s["cached"]), key=lambda s: s["at"])
        hits = sum(1 for s in STATS if s["cached"])
    if not rows:
        return ""
    out = []
    if markdown:
        out.append("| 起跑(秒) | 網站 | 請求 | 排隊(秒) | 耗時(秒) | 次數 | 大小 | 結果 |")
        out.append("|---:|---|---|---:|---:|---:|---:|---|")
        for s in rows:
            out.append(f"| {s['at']:.1f} | {s['host']} | {s['label']} | {s['queued']:.1f} | {s['sec']:.1f} | "
                       f"{s['tries']} | {s['bytes'] / 1024:.0f} KB | {'✓' if s['ok'] else '✗ ' + s['err']} |")
    else:
        for s in rows:
            out.append(f"  {s['at']:6.1f}s  {s['host']:<20} {s['label']:<28} 排隊{s['queued']:5.1f}s  "
                       f"{s['sec']:6.1f}s  x{s['tries']}  "
                       f"{s['bytes'] / 1024:7.0f} KB  {'ok' if s['ok'] else '失敗 ' + s['err']}")
    total = max((s["at"] + s["sec"]) for s in rows) - min(s["at"] - s["queued"] for s in rows)
    serial = sum(s["sec"] for s in rows)
    tail = (f"共 {len(rows)} 個請求 (另 {hits} 個直接用本次快取), 各自耗時加總 {serial:.1f} 秒, "
            f"平行後實際歷時 {total:.1f} 秒")
    out.append(("\n" + tail) if markdown else "  " + tail)
    return "\n".join(out)


# ----------------------------------------------------------------------------- 單次請求
class NetError(RuntimeError):
    pass


_TRANSIENT = (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError,
              http.client.HTTPException, EOFError, zlib.error, OSError)


def _once(url, body, headers, timeout, t_end):
    req = urllib.request.Request(url, data=body, headers=headers)
    left = t_end - time.monotonic()
    if left <= 0:
        raise TimeoutError("超過整體時限")
    with urllib.request.urlopen(req, timeout=max(1.0, min(timeout, left))) as r:
        chunks = []
        while True:
            if time.monotonic() > t_end:
                raise TimeoutError("超過整體時限 (對方回應過慢)")
            b = r.read1(65536)                  # read1: 有多少先拿多少, 才能在兩段之間檢查整體時限
            if not b:
                break
            chunks.append(b)
        raw = b"".join(chunks)
        enc = (r.headers.get("Content-Encoding") or "").lower()
    if "gzip" in enc:
        raw = gzip.decompress(raw)
    elif "deflate" in enc:
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            raw = zlib.decompress(raw, -zlib.MAX_WBITS)
    return raw


def _retryable(e):
    if isinstance(e, urllib.error.HTTPError):
        return e.code in RETRY_CODES
    return isinstance(e, _TRANSIENT)


def _brief(e):
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    s = str(getattr(e, "reason", "") or e) or type(e).__name__
    return s[:80]


def _hedged(fn, delay, n, t_end, first=1, count=None, live=None):
    """同一個請求最多同時發 n 份: 一開始先發 first 份, 之後每等 delay 秒還沒有結果就再發一份;
    某一份失敗也立刻補發。第一個成功的就用; 全部失敗或超過時限才算失敗。回傳 (結果, 發了幾份)。

    live = 同時最多幾份 (n 變成「總共」最多幾份)。搭配短的 timeout: 卡死的那幾份到時間就放掉、空出名額,
    所以可以一直開新的 —— 沒有 live 時 n 份都卡住就只能乾等到時限。兩份之間至少隔 1 秒 (對方連續回 5xx 時不會狂發)。"""
    q = queue.Queue()

    def worker():
        try:
            q.put((True, fn()))
        except BaseException as e:      # noqa: BLE001
            q.put((False, e))

    started = finished = 0
    last = None
    t_last = 0.0

    def launch():
        nonlocal started, t_last
        started += 1
        t_last = time.monotonic()
        if count is not None:
            count[0] = started          # 失敗時呼叫端也看得到總共發了幾份
        threading.Thread(target=worker, daemon=True).start()

    for _ in range(max(1, min(int(first), n))):
        launch()
    if live:
        t_next = t_last + delay
        while True:
            now = time.monotonic()
            if now >= t_end:
                raise last or TimeoutError("超過整體時限")
            room = started < n and started - finished < live
            if room and now >= t_next:
                launch()
                t_next = t_last + delay
                continue
            if not room and started == finished:
                raise last
            try:
                ok, val = q.get(timeout=max(0.001, min(t_end, t_next if room else t_end) - now))
            except queue.Empty:
                continue
            finished += 1
            if ok:
                return val, started
            last = val
            if not _retryable(val):
                raise val
            t_next = min(t_next, t_last + min(1.0, delay))      # 有一份失敗: 不必等滿 delay 就補發
    while True:
        left = t_end - time.monotonic()
        if left <= 0:
            raise last or TimeoutError("超過整體時限")
        try:
            ok, val = q.get(timeout=min(delay, left) if started < n else left)
        except queue.Empty:
            if started < n:
                launch()
            continue
        finished += 1
        if ok:
            return val, started
        last = val
        if not _retryable(val):
            raise val
        if started < n:
            launch()
        elif finished >= started:
            raise last


# ----------------------------------------------------------------------------- 快取 (本次執行)
CACHE = False          # request(cache=None) 時的預設; 每日排程入口設為 True
_cache = {}
_cache_lock = threading.Lock()
_tls = threading.local()


class _Slot:
    __slots__ = ("ev", "val", "err")

    def __init__(self):
        self.ev = threading.Event()
        self.val = self.err = None


def clear_cache():
    with _cache_lock:
        _cache.clear()


def request(url, params=None, data=None, headers=None, big5=False, timeout=30, tries=3,
            deadline=90, hedge=None, cache=None, fresh=False, label=None, ua=None):
    """GET (data=None) 或 POST 表單 (data=dict)。回傳解碼後的文字。

    timeout   每次 socket 動作 (連線 / 讀一段) 的上限秒數
    deadline  這個請求「含重試」總共最多花幾秒 (從輪到它開始算, 排隊等車道的時間不計)
    tries     暫時性錯誤最多試幾次 (hedge 模式下 = 最多同時發幾份由 hedge 決定, tries 不用)
    hedge     (幾秒沒回應就加發一份, 最多幾份[, 一開始先發幾份 — 預設 1[, 同時最多幾份 — 見 _hedged]])
    cache     同一次執行內相同請求直接重用回應 (None = 依 net.CACHE);
              fresh=True 表示這次一定要重新發 (輪詢「公布了沒」用)
    big5      以 cp950 解碼 (期交所下載檔; cp950 是 Big5 超集, 「碁」「堃」等罕字才不會變亂碼)
    """
    # 快取鍵: 參數排序後再比 — scrape 與 flash 對同一支 API 的參數順序不同, 仍應視為同一個請求
    key = (url, tuple(sorted((str(k), str(v)) for k, v in params.items())) if params else (),
           tuple(sorted((str(k), str(v)) for k, v in data.items())) if data is not None else None,
           bool(big5))
    if params:
        url = url + ("&" if "?" in url else "?") + urlencode(params)
    body = urlencode(data).encode("utf-8") if data is not None else None
    h = {"User-Agent": ua or UA, "Accept-Encoding": "gzip"}
    if body is not None:
        h["Content-Type"] = "application/x-www-form-urlencoded"
    if headers:
        h.update(headers)

    slot = None
    if cache is None:
        cache = CACHE
    fresh = fresh or getattr(_tls, "fresh", False)
    if cache:
        with _cache_lock:
            slot = _cache.get(key)
            if slot is None or fresh or (slot.ev.is_set() and slot.err is not None):
                slot = _cache[key] = _Slot()
                owner = True
            else:
                owner = False
        if not owner:
            t0 = time.monotonic()
            slot.ev.wait()
            if slot.err is not None:
                raise slot.err
            _note(url, label, t0, 0, True, cached=True)
            return slot.val

    t_q = t0 = time.monotonic()
    n_try = 0
    try:
        with lane_for(url):
            t0 = time.monotonic()                # 輪到了: 耗時與整體時限從這裡起算
            t_end = t0 + deadline
            if hedge:
                cnt = [0]
                try:
                    raw, _ = _hedged(lambda: _once(url, body, h, timeout, t_end), hedge[0], hedge[1], t_end,
                                     hedge[2] if len(hedge) > 2 else 1, cnt,
                                     hedge[3] if len(hedge) > 3 else None)
                finally:
                    n_try = cnt[0]
            else:
                last = None
                raw = None
                for i in range(max(1, tries)):
                    n_try = i + 1
                    try:
                        raw = _once(url, body, h, timeout, t_end)
                        break
                    except Exception as e:       # noqa: BLE001
                        last = e
                        if not _retryable(e) or i >= tries - 1:
                            raise
                        wait = BACKOFF[min(i, len(BACKOFF) - 1)]
                        if time.monotonic() + wait >= t_end:
                            raise
                        time.sleep(wait)
                if raw is None:
                    raise last or NetError("沒有回應")
        text = raw.decode("cp950", errors="replace") if big5 else raw.decode("utf-8", errors="replace")
    except BaseException as e:                   # noqa: BLE001
        _note(url, label, t0, n_try, False, err=_brief(e), queued=t0 - t_q)
        if slot is not None:
            slot.err = e
            slot.ev.set()
        raise
    _note(url, label, t0, n_try, True, size=len(raw), queued=t0 - t_q)
    if slot is not None:
        slot.val = text
        slot.ev.set()
    return text


# ----------------------------------------------------------------------------- 平行預抓
class Prefetch:
    """把一批互相獨立的抓取同時送出去, 之後照原本的順序一個一個取結果。

    用法:
        pf = Prefetch()
        pf.start("largeFut", fetch_with_retry, "largeFut", date)
        ...
        rows = pf.get("largeFut")        # 還沒抓完會在這裡等; 抓取時丟的例外也會在這裡重新丟出
    處理邏輯維持循序 (好讀、行為與舊版相同), 只有「等網路」這件事變成同時進行。"""

    def __init__(self, workers=16):
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fetch")
        self._jobs = {}

    def start(self, name, fn, *args, **kw):
        self._jobs[name] = (self._pool.submit(fn, *args, **kw), fn, args, kw)
        return self

    def has(self, name):
        return name in self._jobs

    def get(self, name):
        return self._jobs[name][0].result()

    def redo(self, name):
        """重新抓一次 (同步, 不用快取)。用在「開跑時來源還沒公布、等到公布後要再問一次」。"""
        _, fn, args, kw = self._jobs[name]

        def call():
            _tls.fresh = True
            try:
                return fn(*args, **kw)
            finally:
                _tls.fresh = False

        fut = self._pool.submit(call)
        self._jobs[name] = (fut, fn, args, kw)
        return fut.result()

    def close(self):
        self._pool.shutdown(wait=False, cancel_futures=True)
