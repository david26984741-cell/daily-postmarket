#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
datastore.py — 個股三組資料(部位 / 現股日K / 股期日K)的儲存層。2026/12 起取代「一檔股票一個全史 JSON」。

為什麼換
--------
舊格式 data/stocks/CD.json、data/kline/2330.json、data/fkline/CD.json 各裝該檔的「全部歷史」,
每天只多一個日期, 卻要把 1,185 個檔、共 520 MB 整個重寫一遍:
  寫檔 17~23 秒、git push 25 MB (約 30 秒)、checkout 400 MB (約 56 秒)、repo 每年長 5 GB 以上。

新格式: 一個交易日一個檔, 寫完就不再動。
  data/days/stocks/2026/12/20261223.json  個股期貨大額交易人 (原 data/stocks/<代號>.json)
  data/days/kline/2026/12/20261223.json   現股日K            (原 data/kline/<證券代號>.json)
  data/days/fkline/2026/12/20261223.json  股期近月日K        (原 data/fkline/<代號>.json)
  data/days/<種類>/_meta.json             每個代號的固定欄位 (名稱 / 證券代號 / 第一筆日期)
每天只新增 3 個小檔 (合計約 60 KB)。目錄切到「月」是為了讓每日排程只取最近幾個月 (見下方 sparse checkout)。

網站不受影響: stocks.html 等頁面讀的 data/stocks/CD.json 那種「一檔一份」檔案,
改由 tools/build_site.py 在部署時從日檔還原出來 (內容與舊檔逐筆相同), 不再進版控。

日檔長相 (一個代號一行, 代號已排序, 方便 diff 與人工檢視):
  {"date":"2026/12/23","cols":["month","type","top5_buy",...],"rows":{
  "CA":[["202701","0",7320,7722,9203,9197,11167],[...],[...],[...]],
  "CB":[...]
  }}
  · stocks: 每列 = cols 那 7 欄; scope 由 month 推得 (999999=所有契約, 其餘=當月), 讀回時自動補上。
            形狀不合標準的列 (目前全史 243 萬列裡沒有) 原樣存成物件, 不會丟資料。
  · kline / fkline: [開, 高, 低, 收, 量]; fkline 早期可能只有 4 欄。

讀取端一律走這裡 (不要自己去開 data/days 底下的檔):
  docs(kind)                 逐一給出「舊格式長相」的文件 {"code"/"sid", ..., "records": {日期: 值}}
  load_kind(kind)            {代號: {日期: 值}} 全史
  read_day(kind, date)       {代號: 值} 單日
  tail(kind, codes, enough)  由新到舊找每個代號最近幾筆 (排行用, 只讀需要的幾個日檔)
寫入端:
  Book()                     累積當次要寫的資料, flush() 一次落地 (同日已有的其他代號會保留)

sparse checkout (每日排程只取最近幾個月的日檔, 其餘留在 GitHub 上不下載)
  · 讀: 檔案「有進版控、但這次沒取出來」時, 這裡會自動向 git 要 (git sparse-checkout add, 一次補一整年),
        不會把它當成不存在。scrape.load_json 也共用這道保護 —
        否則「讀不到 → 當成空的 → 寫回去」會把整個檔的歷史洗掉。
  · 寫: 要寫的目錄若不在取出範圍內, 先把它加進範圍, 否則 git add 會跳過這個新檔 (資料就不會進版控)。

搬遷
  第一次由寫入端 (每日排程 / 回補) 執行時自動把舊格式搬成新格式, 逐筆驗證無誤後才刪舊檔。
  手動: python3 datastore.py migrate      其他: info / verify / export --out <目錄>
"""
import os, gc, sys, json, time, glob, functools, subprocess

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("DPM_DATA") or os.path.join(BASE, "data")
DAYS = os.path.join(DATA, "days")

KINDS = ("stocks", "kline", "fkline")
KEYNAME = {"stocks": "code", "kline": "sid", "fkline": "code"}        # 舊格式文件裡代號那一欄的名字
POS_COLS = ["month", "type", "top5_buy", "top5_sell", "top10_buy", "top10_sell", "market_oi"]
BAR_COLS = ["open", "high", "low", "close", "volume"]
COLS = {"stocks": POS_COLS, "kline": BAR_COLS, "fkline": BAR_COLS}
_POS_KEYS = tuple(POS_COLS) + ("scope",)

try:                                    # orjson 有裝就用 (解析快 5 倍以上); 沒裝退回標準庫, 結果相同
    import orjson as _oj
except Exception:                       # noqa: BLE001
    _oj = None


def _log(msg):
    print(f"[datastore] {msg}", flush=True)


def _nogc(fn):
    """大量載入期間暫停 Python 的「循環垃圾回收」, 結束後恢復原狀。

    全史有一百七十萬筆、幾百萬個 list / dict; 回收器每隔一陣子就把它們全部掃一遍找循環參照,
    而 JSON 資料不可能有循環 —— 白掃。實測 (2026/12/23) 策略追蹤全史計算 11.8 → 8.3 秒、
    舊格式 18.4 → 10.7 秒, 結果逐位元組相同, 記憶體用量不變 (一般的參照計數照常釋放)。"""
    @functools.wraps(fn)
    def wrap(*a, **kw):
        was = gc.isenabled()
        gc.disable()
        try:
            return fn(*a, **kw)
        finally:
            if was:
                gc.enable()
    return wrap


# ----------------------------------------------------------------------------- JSON / 檔案
def _loads(b):
    return _oj.loads(b) if _oj is not None else json.loads(b)


def _load_file(path):
    with open(path, "rb") as f:
        return _loads(f.read())


def _dumps(obj):
    """緊湊 JSON 字串。NaN / Infinity 不是合法 JSON, 直接報錯, 不讓它寫進檔案。"""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def write_text(path, text):
    """原子寫入: 先寫暫存檔再改名 — 行程被砍在一半也不會留下半個檔。內容沒變就不動檔案。"""
    data = text.encode("utf-8")
    try:
        with open(path, "rb") as f:
            if f.read() == data:
                return False
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return True


# ----------------------------------------------------------------------------- git / sparse checkout
_git_state = {"sparse": None, "skip": None}


def _git(*args, check=True):
    r = subprocess.run(["git", "-C", BASE, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失敗: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout.decode("utf-8", "replace")


def _rel(path):
    """repo 相對路徑 (正斜線)。不在 repo 裡回 None。"""
    try:
        rel = os.path.relpath(os.path.abspath(path), BASE)
    except ValueError:
        return None
    if rel.startswith(".."):
        return None
    return rel.replace(os.sep, "/")


def is_sparse():
    """這個工作目錄是不是 sparse checkout (只取出部分檔案)。"""
    st = _git_state
    if st["sparse"] is None:
        st["sparse"] = False
        if _rel(DATA) is not None and os.path.exists(os.path.join(BASE, ".git")):
            try:
                st["sparse"] = _git("config", "--bool", "--get", "core.sparseCheckout",
                                    check=False).strip() == "true"
            except Exception:                       # noqa: BLE001  (沒裝 git)
                st["sparse"] = False
    return st["sparse"]


def _skip_set():
    """有進版控、但這次 sparse checkout 沒取出來的檔案 (git 的 skip-worktree 標記)。"""
    st = _git_state
    if st["skip"] is None:
        st["skip"] = set()
        if is_sparse():
            out = _git("ls-files", "-t", "-z", "--", _rel(DATA))
            st["skip"] = {e[2:] for e in out.split("\0") if e.startswith("S ")}
    return st["skip"]


def absent_tracked(path):
    """檔案不在磁碟上, 但 git 有 (sparse 沒取出)。這種檔不能當成『不存在』。"""
    if os.path.exists(path) or not is_sparse():
        return False
    rel = _rel(path)
    return rel is not None and rel in _skip_set()


def materialize(patterns):
    """把 sparse checkout 沒取出的檔案/目錄補取出來。patterns 例: ["/data/days/kline/2024/"]"""
    if not patterns or not is_sparse():
        return
    t0 = time.time()
    _git("sparse-checkout", "add", *patterns)
    _git_state["skip"] = None
    _log(f"sparse checkout 補取 {' '.join(patterns)} ({time.time() - t0:.1f}s)")


def prepare(date_slash, months=4, extra=()):
    """每日抓取開跑前呼叫 (sparse checkout 才有事做): 一次把 date_slash 當月與前 months-1 個月的
    日檔取出來, 連同 extra 指定的其他路徑。

    為什麼是 4 個月: 算排行要往回找現股近 30 筆收盤、近 5 筆成交金額 (實測最深約 7 週前),
    4 個月綽綽有餘; 真的不夠時 read_day 會自己再向 git 要 (整年一次), 只是多花一兩秒。
    還不存在的目錄 (新的月份) 也先登記進範圍, 之後寫進去的新檔 git add 才收得到。"""
    if not is_sparse():
        return
    root = _rel(DAYS)
    if root is None:
        return
    y, m = int(date_slash[:4]), int(date_slash[5:7])
    pats = []
    for _ in range(max(1, months)):
        pats += [f"/{root}/{k}/{y:04d}/{m:02d}/" for k in KINDS]
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    have = _sparse_patterns()
    pats = [p for p in pats + list(extra) if p not in have]
    if "/*" in have or f"/{root}/" in have:
        pats = [p for p in pats if not p.startswith(f"/{root}/")]
    materialize(pats)


def ensure_file(path):
    """讀一個檔之前呼叫: 若它是『有進版控但沒取出』, 先向 git 要。"""
    if absent_tracked(path):
        materialize(["/" + _rel(path)])
    return os.path.exists(path)


def _sparse_patterns():
    try:
        gitdir = _git("rev-parse", "--git-dir").strip()
        if not os.path.isabs(gitdir):
            gitdir = os.path.join(BASE, gitdir)
        with open(os.path.join(gitdir, "info", "sparse-checkout"), encoding="utf-8") as f:
            return {ln.strip() for ln in f if ln.strip() and not ln.startswith("#")}
    except Exception:                               # noqa: BLE001
        return set()


_writable = set()


def ensure_writable(path):
    """要新增一個檔之前呼叫 (sparse checkout 才有事做)。

    git add 會跳過「不在取出範圍內」的新檔 — 不報錯, 檔案就這樣留在 runner 上沒進版控。
    所以寫入前先確認這個目錄在範圍內, 不在就加進去。"""
    if not is_sparse() or os.path.exists(path):
        return
    d = os.path.dirname(os.path.abspath(path))
    if d in _writable:
        return
    _writable.add(d)
    rel = _rel(d)
    if rel is None:
        return
    pats = _sparse_patterns()
    if "/" + _rel(path) in pats:                     # 這個檔本身已被指名 (例: /data/txk/2027.json)
        return
    parts = rel.split("/")
    cands = set()
    for i in range(1, len(parts) + 1):               # 本身或任何上層目錄已在範圍內
        cands.add("/" + "/".join(parts[:i]) + "/")
        if i >= 3:                                   # workflow 用的萬用寫法: /data/days/*/2026/12/
            cands.add("/" + "/".join(parts[:2] + ["*"] + parts[3:i]) + "/")
    if "/*" in pats or cands & pats:
        return
    materialize([f"/{rel}/"])


# ----------------------------------------------------------------------------- 編碼 (stocks 列 ↔ 陣列)
def _scope(month):
    return "所有契約" if month == "999999" else "當月"


def _enc(kind, value):
    if kind != "stocks" or not isinstance(value, list):
        return value
    out = []
    for r in value:
        if isinstance(r, dict) and tuple(r) == _POS_KEYS and r["scope"] == _scope(r["month"]):
            out.append([r[k] for k in POS_COLS])
        else:
            out.append(r)                # 非標準形狀: 原樣保存
    return out


def _dec(kind, value):
    if kind != "stocks" or not isinstance(value, list):
        return value
    out = []
    for r in value:
        if isinstance(r, list) and len(r) == len(POS_COLS):
            d = dict(zip(POS_COLS, r))
            d["scope"] = _scope(r[0])
            out.append(d)
        else:
            out.append(r)
    return out


def pos_row(r):
    """一列部位 (raw 模式的陣列, 或非標準形狀時原樣保存的物件) → 依 POS_COLS 順序的序列:
    [month, type, top5_buy, top5_sell, top10_buy, top10_sell, market_oi]。
    要掃全史的程式用 raw=True 讀再用這個取值, 比還原成物件快 3 倍以上。"""
    if isinstance(r, list):
        return r
    return [r.get(k) for k in POS_COLS]


def _same(a, b):
    """嚴格相等: 型別也要一樣 (1 與 1.0、True 不算相等)。搬遷驗證用。"""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return len(a) == len(b) and list(a) == list(b) and all(_same(v, b[k]) for k, v in a.items())
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    return a == b


# ----------------------------------------------------------------------------- 日檔
def day_path(kind, date_slash):
    return os.path.join(DAYS, kind, date_slash[:4], date_slash[5:7], date_slash.replace("/", "") + ".json")


def _date_of(fn):
    b = os.path.basename(fn)
    return f"{b[:4]}/{b[4:6]}/{b[6:8]}"


def _is_day_file(name):
    return len(name) == 13 and name.endswith(".json") and name[:8].isdigit()


def _day_text(kind, date_slash, enc_json):
    """enc_json: {代號: 已序列化的 JSON 字串}"""
    head = _dumps({"date": date_slash, "cols": COLS[kind]})[:-1] + ',"rows":{\n'
    body = ",\n".join(f"{_dumps(c)}:{enc_json[c]}" for c in sorted(enc_json))
    return head + body + "\n}}\n"


def dates(kind):
    """這個種類所有有資料的日期 (由舊到新)。含 sparse checkout 沒取出的。"""
    out = set()
    root = os.path.join(DAYS, kind)
    if os.path.isdir(root):
        for y in os.listdir(root):
            if not (len(y) == 4 and y.isdigit()):
                continue
            yd = os.path.join(root, y)
            for mth in (os.listdir(yd) if os.path.isdir(yd) else ()):
                md = os.path.join(yd, mth)
                if len(mth) == 2 and mth.isdigit() and os.path.isdir(md):
                    for fn in os.listdir(md):
                        if _is_day_file(fn):
                            out.add(_date_of(fn))
    if is_sparse():
        pre = _rel(root) + "/"
        for p in _skip_set():
            if p.startswith(pre) and _is_day_file(p.rsplit("/", 1)[-1]):
                out.add(_date_of(p))
    return sorted(out)


def _ensure_day(kind, date_slash):
    p = day_path(kind, date_slash)
    if not os.path.exists(p) and absent_tracked(p):
        year_dir = os.path.dirname(os.path.dirname(p))
        materialize([f"/{_rel(year_dir)}/"])                # 一次補取整年, 之後往回找不必再問
    return p


def read_day(kind, date_slash, raw=False):
    """單日 {代號: 值}; 沒有這一天回 None。raw=True 時 stocks 的列維持陣列 (不還原成物件)。"""
    p = _ensure_day(kind, date_slash)
    if not os.path.exists(p):
        return None
    rows = _load_file(p).get("rows") or {}
    if raw or kind != "stocks":
        return rows
    return {c: _dec(kind, v) for c, v in rows.items()}


def write_day(kind, date_slash, rows, encoded=False):
    """整日覆寫。rows: {代號: 值}。空的就不寫 (已存在的檔留著不動)。"""
    if not rows:
        return False
    enc = {c: _dumps(v if encoded else _enc(kind, v)) for c, v in rows.items()}
    p = day_path(kind, date_slash)
    ensure_writable(p)
    return write_text(p, _day_text(kind, date_slash, enc))


# ----------------------------------------------------------------------------- meta (每個代號的固定欄位)
_meta = {}          # kind -> {"data": {...}, "dirty": bool}


def _meta_path(kind):
    return os.path.join(DAYS, kind, "_meta.json")


def meta(kind):
    """{代號: {"first": 第一筆日期, (stocks 另有) "name", "sid"}}。回傳的是快取本體, 改完要 save_meta。"""
    m = _meta.get(kind)
    if m is None:
        p = _meta_path(kind)
        ensure_file(p)
        m = _meta[kind] = {"data": _load_file(p) if os.path.exists(p) else {}, "dirty": False}
    return m["data"]


def note(kind, code, date_slash=None, **fields):
    """登記代號: 更新固定欄位 (name / sid), 並把 first 往前推到 date_slash。"""
    m = meta(kind)
    e = m.get(code)
    if e is None:
        e = m[code] = {}
        if kind == "stocks":
            e["name"] = code
            e["sid"] = ""
        e["first"] = None
        _meta[kind]["dirty"] = True
    for k, v in fields.items():
        if e.get(k) != v:
            e[k] = v
            _meta[kind]["dirty"] = True
    if date_slash and (e.get("first") is None or date_slash < e["first"]):
        e["first"] = date_slash
        _meta[kind]["dirty"] = True
    if "first" in e and list(e)[-1] != "first":          # first 一律排最後, 檔案比較好讀
        e["first"] = e.pop("first")


def save_meta(kind=None):
    for k in ([kind] if kind else list(_meta)):
        m = _meta.get(k)
        if not m or not m["dirty"]:
            continue
        d = m["data"]
        text = "{\n" + ",\n".join(f"{_dumps(c)}:{_dumps(d[c])}" for c in sorted(d)) + "\n}\n"
        write_text(_meta_path(k), text)
        m["dirty"] = False


# ----------------------------------------------------------------------------- 舊格式 (搬遷前 / 相容)
def classic_dir(kind):
    return os.path.join(DATA, kind)


def classic_files(kind):
    d = classic_dir(kind)
    return sorted(glob.glob(os.path.join(d, "*.json"))) if os.path.isdir(d) else []


def classic_present(kind):
    """這個種類還有舊格式檔案嗎 (磁碟上有, 或 sparse 沒取出但 git 裡有)。"""
    if classic_files(kind):
        return True
    if is_sparse():
        pre = _rel(classic_dir(kind)) + "/"
        return any(p.startswith(pre) and p.endswith(".json") and p.count("/") == pre.count("/")
                   for p in _skip_set())
    return False


def _ensure_classic(kind):
    if is_sparse():
        pre = _rel(classic_dir(kind)) + "/"
        if any(p.startswith(pre) for p in _skip_set()):
            materialize(["/" + pre])


# ----------------------------------------------------------------------------- 讀取: 全史 / 文件
# 讀取端同時認兩種格式, 兩邊都有時「聯集、日檔的值優先」— 與 migrate() 合併的結果一致:
#   只有舊格式        合併後、機器人還沒跑第一次之前
#   只有日檔          正常狀態
#   兩邊都有          搬遷做到一半被砍 (日檔只寫了一部分, 兩邊同源) → 聯集 = 完整的舊資料;
#                     或搬完之後才冒出來的舊檔 (比日檔舊) → 只補日檔沒有的
@_nogc
def _classic_docs(kind):
    """舊格式檔 → [(代號, 文件)]。沒有舊檔回空 list。"""
    if not classic_present(kind):
        return []
    _ensure_classic(kind)
    out = []
    for fn in classic_files(kind):
        d = _load_file(fn)
        out.append((d.get(KEYNAME[kind]) or os.path.basename(fn)[:-5], d))
    return out


@_nogc
def load_kind(kind, start=None, end=None, raw=False):
    """全史 {代號: {日期: 值}} (日期由舊到新)。start/end 為含端點的日期字串。"""
    out = {}
    for d in dates(kind):
        if (start and d < start) or (end and d > end):
            continue
        rows = read_day(kind, d, raw=True)
        for c, v in rows.items():
            r = out.get(c)
            if r is None:
                r = out[c] = {}
            r[d] = v if raw else _dec(kind, v)
    old = _classic_docs(kind)
    if old:
        for code, doc in old:
            recs = doc.get("records") or {}
            r = out.setdefault(code, {})
            for d, v in recs.items():
                if d not in r and (not start or d >= start) and (not end or d <= end):
                    r[d] = _enc(kind, v) if raw else v
        out = {c: {d: r[d] for d in sorted(r)} for c, r in out.items()}
    return out


def _head(kind, code, m):
    if kind == "stocks":
        e = m.get(code) or {}
        return {"code": code, "name": e.get("name", code), "sid": e.get("sid", "")}
    return {KEYNAME[kind]: code}


def heads(kind):
    """{代號: 文件的固定欄位} — stocks 為 {"code","name","sid"}, 其餘只有代號本身。"""
    m = meta(kind)
    out = {c: _head(kind, c, m) for c in m}
    for code, doc in _classic_docs(kind):
        if code not in out:
            out[code] = {k: v for k, v in doc.items() if k != "records"}
    return out


def docs(kind, raw=False):
    """逐一給出舊格式長相的文件 (依代號排序), 供原本「掃 data/<種類>/*.json」的程式改接。
    記錄一律由舊到新。"""
    allrec = load_kind(kind, raw=raw)
    hd = heads(kind)
    for code in sorted(set(hd) | set(allrec)):
        doc = dict(hd.get(code) or {KEYNAME[kind]: code})
        doc["records"] = allrec.get(code, {})
        yield doc


def doc(kind, code, raw=False):
    """單一代號的舊格式文件 (全史)。少量使用可以; 要掃全部請用 docs()。沒有這個代號回 None。"""
    m = meta(kind)
    recs = {}
    first = (m.get(code) or {}).get("first")
    if first:
        for d in dates(kind):
            if d < first:
                continue
            rows = read_day(kind, d, raw=True)
            if code in rows:
                recs[d] = rows[code] if raw else _dec(kind, rows[code])
    out = _head(kind, code, m) if code in m else None
    if classic_present(kind):
        _ensure_classic(kind)
        p = os.path.join(classic_dir(kind), f"{code}.json")
        if os.path.exists(p):
            old = _load_file(p)
            if out is None:
                out = {k: v for k, v in old.items() if k != "records"}
            for d, v in (old.get("records") or {}).items():
                if d not in recs:
                    recs[d] = _enc(kind, v) if raw else v
            recs = {d: recs[d] for d in sorted(recs)}
    if out is None:
        return None
    out["records"] = recs
    return out


# ----------------------------------------------------------------------------- 讀取: 由某日往回找
def tail(kind, codes, enough, upto=None, before=None, raw=False):
    """由新到舊逐日讀日檔, 蒐集 codes 裡每個代號最近的記錄, 每個代號「夠了」就不再找。

    upto / before   只看 <= upto / < before 的日期 (都不給 = 從最新的開始)
    enough(code, recs) -> bool   recs = [(日期, 值), ...] 由新到舊, 每多一筆呼叫一次; True = 這個代號夠了
    某代號讀到它的第一筆日期 (meta.first) 之前也會停 — 新掛牌的標的不會害整個歷史被掃一遍。
    回傳 {代號: [(日期, 值), ...]} (由新到舊)。只會打開實際需要的那幾個日檔。"""
    out = {c: [] for c in codes}
    if not out:
        return out
    if classic_present(kind):
        # 還有舊格式檔 (尚未搬遷): 沒有日檔可以往回翻 → 整個種類載入後照同樣的規則挑 (慢, 但結果相同)
        allrec = load_kind(kind, end=upto, raw=raw)
        for c in out:
            for d in sorted(allrec.get(c) or {}, reverse=True):
                if before is not None and d >= before:
                    continue
                out[c].append((d, allrec[c][d]))
                if enough(c, out[c]):
                    break
        return out
    m = meta(kind)
    first = {c: (m.get(c) or {}).get("first") for c in out}
    pending = {c for c in out if first[c] is not None}       # meta 沒登記 = 從未寫過, 不必找
    ds = [d for d in dates(kind) if (upto is None or d <= upto) and (before is None or d < before)]
    for d in reversed(ds):
        pending = {c for c in pending if first[c] <= d}
        if not pending:
            break
        rows = read_day(kind, d, raw=True) or {}
        TAIL_READS[kind] = TAIL_READS.get(kind, 0) + 1
        done = set()
        for c in pending:
            if c in rows:
                out[c].append((d, rows[c] if raw else _dec(kind, rows[c])))
                if enough(c, out[c]):
                    done.add(c)
        pending -= done
    return out


TAIL_READS = {}         # 各種類在 tail() 裡讀了幾個日檔 (診斷用: 數字暴增代表有代號一路找回很久以前)


# ----------------------------------------------------------------------------- 寫入
class Book:
    """累積這次要寫的資料, flush() 時每個日檔讀一次、合併、寫一次。

    合併語意與舊的 append_* 相同: 以「日期 + 代號」為鍵覆蓋, 同一天其他代號原樣保留。"""

    def __init__(self):
        ensure_migrated()        # 還有舊格式檔就先搬 — 不允許「舊檔還在卻往日檔寫」的雙頭狀態
        self._days = {}          # (kind, date) -> {代號: 已編碼值}   (含既有內容)
        self._dirty = set()

    def _day(self, kind, date_slash):
        k = (kind, date_slash)
        d = self._days.get(k)
        if d is None:
            d = self._days[k] = read_day(kind, date_slash, raw=True) or {}
        return d

    def get(self, kind, date_slash, code):
        """目前 (含尚未 flush 的) 值; stocks 回物件列。沒有回 None。"""
        v = self._day(kind, date_slash).get(code)
        return _dec(kind, v) if v is not None else None

    def put(self, kind, date_slash, code, value, **fields):
        """寫一筆。fields 為要一併更新的固定欄位 (stocks 的 name / sid)。"""
        self._day(kind, date_slash)[code] = _enc(kind, value)
        self._dirty.add((kind, date_slash))
        note(kind, code, date_slash, **fields)

    def put_fkline(self, date_slash, code, bar):
        """股期日K: 新資料缺成交量而舊記錄已有時, 保留舊量 (回補的成交量不會被 4 欄資料洗掉)。"""
        old = self._day("fkline", date_slash).get(code)
        if len(bar) < 5 and old and len(old) > 4:
            bar = list(bar) + [old[4]]
        self.put("fkline", date_slash, code, bar)

    def flush(self):
        n = 0
        for kind, date_slash in sorted(self._dirty):
            if write_day(kind, date_slash, self._days[(kind, date_slash)], encoded=True):
                n += 1
        self._dirty.clear()
        save_meta()
        return n


# ----------------------------------------------------------------------------- 搬遷 (舊格式 → 日檔)
class MigrationError(RuntimeError):
    pass


@_nogc
def migrate(kinds=None, remove=True, log=_log):
    """把舊格式檔案併入日檔, 逐筆驗證後刪除舊檔。可重複執行; 沒有舊檔就什麼都不做。

    合併規則: 同一個 (代號, 日期) 兩邊都有 → **以日檔為準**, 舊檔只補日檔沒有的。
      · 首次搬遷: 還沒有日檔, 舊檔全部搬過去。
      · 搬到一半被砍再重跑: 已寫的日檔本來就是從同一批舊檔來的, 兩邊相同, 誰為準都一樣。
      · 搬完之後才又冒出來的舊檔 (例: 合併了舊分支、把匯出的檔放回 data/): 它比日檔舊,
        不能蓋掉之後每天更新、修補過的內容。
    驗證兩層:
      1. 每筆記錄「編碼後再解碼」必須與原值嚴格相等 (型別也要一樣)。
      2. 寫完把動到的日檔全部重讀, 每個代號的內容都要與預期逐字相同, 不多不少;
         首次搬遷還要確認日檔的日期集合就是舊檔的日期集合。
    任何一筆不符 → 丟 MigrationError, 舊檔一個都不刪。"""
    done = []
    for kind in (kinds or KINDS):
        if not classic_present(kind):
            continue
        t0 = time.time()
        _ensure_classic(kind)
        if is_sparse() and f"/{_rel(DAYS)}/" not in _sparse_patterns():
            materialize([f"/{_rel(DAYS)}/"])     # 新日檔遍佈所有年月, 一次把整個目錄納入取出範圍
        files = classic_files(kind)
        had = set(dates(kind))                   # 搬之前就有的日檔
        by_date = {}                             # 日期 -> {代號: JSON 字串}  (來自舊檔)
        heads = {}
        nrec = 0
        for fn in files:
            d = _load_file(fn)
            code = d.get(KEYNAME[kind])
            if not code or code != os.path.basename(fn)[:-5]:
                raise MigrationError(f"{fn}: 檔名與內容的代號不一致 ({code!r})")
            heads[code] = {k: v for k, v in d.items() if k != "records"}
            extra = {k: v for k, v in heads[code].items() if k != KEYNAME[kind]}
            if kind == "stocks":
                if list(heads[code]) != ["code", "name", "sid"]:
                    raise MigrationError(f"{kind}/{code}: 文件欄位不是 code/name/sid ({list(heads[code])})")
            elif extra:
                raise MigrationError(f"{kind}/{code}: 有未預期的欄位 {list(extra)}")
            for date_slash, v in (d.get("records") or {}).items():
                if not (len(date_slash) == 10 and date_slash[4] == "/" and date_slash[7] == "/"
                        and date_slash.replace("/", "").isdigit()):
                    raise MigrationError(f"{fn}: 日期格式不對 {date_slash!r}")
                enc = _enc(kind, v)
                if not _same(_dec(kind, enc), v):
                    raise MigrationError(f"{fn} {date_slash}: 編碼後無法還原")
                by_date.setdefault(date_slash, {})[code] = _dumps(enc)
                nrec += 1
        # 寫日檔。final = 每個動到的日期最後應該長什麼樣 (驗證用)
        final, added, differ = {}, 0, 0
        for date_slash, enc in by_date.items():
            if date_slash in had:
                cur = {c: _dumps(v) for c, v in (read_day(kind, date_slash, raw=True) or {}).items()}
                differ += sum(1 for c, t in enc.items() if c in cur and cur[c] != t)
                added += sum(1 for c in enc if c not in cur)
                merged = dict(enc)
                merged.update(cur)               # 日檔已有的值優先
            else:
                merged = enc
                added += len(enc)
            final[date_slash] = merged
            write_text(day_path(kind, date_slash), _day_text(kind, date_slash, merged))
        # meta: 已登記過的代號只把 first 往前推; 新代號才採用舊檔的名稱 / 證券代號
        m = meta(kind)
        known = set(m)
        firsts = {}
        for date_slash, enc in by_date.items():
            for code in enc:
                if code not in firsts or date_slash < firsts[code]:
                    firsts[code] = date_slash
        for code, h in heads.items():
            if code in known:
                note(kind, code, firsts.get(code))
            else:
                note(kind, code, firsts.get(code), **{k: v for k, v in h.items() if k != KEYNAME[kind]})
        save_meta(kind)
        # 驗證: 重讀動到的日檔, 逐字比對
        seen = 0
        for date_slash, exp in final.items():
            rows = read_day(kind, date_slash, raw=True)
            if rows is None or set(rows) != set(exp):
                raise MigrationError(f"{kind} {date_slash}: 代號集合不符")
            for code, text in exp.items():
                if _dumps(rows[code]) != text:
                    raise MigrationError(f"{kind} {date_slash} {code}: 寫入後內容不符")
            seen += sum(1 for c in by_date[date_slash] if _dumps(rows[c]) == by_date[date_slash][c])
        if seen != nrec - differ:
            raise MigrationError(f"{kind}: 筆數不符 (舊 {nrec} 筆, 其中與日檔不同 {differ} 筆, 驗證到 {seen} 筆)")
        if not had and set(dates(kind)) != set(by_date):
            raise MigrationError(f"{kind}: 日檔的日期集合與舊檔不符")
        _meta.pop(kind, None)                    # 從磁碟重讀 meta 再比一次
        m = meta(kind)
        for code, h in heads.items():
            if code not in m:
                raise MigrationError(f"{kind}/{code}: meta 沒有登記到")
            if code not in known and _head(kind, code, m) != h:
                raise MigrationError(f"{kind}/{code}: meta 不符")
            f = firsts.get(code)
            if f and (m[code].get("first") is None or m[code]["first"] > f):
                raise MigrationError(f"{kind}/{code}: meta.first 不符")
        if remove:
            for fn in files:
                os.remove(fn)
            try:
                os.rmdir(classic_dir(kind))
            except OSError:
                pass
        done.append(kind)
        msg = (f"搬遷 {kind}: {len(files)} 檔 / {nrec} 筆 → {len(by_date)} 個日檔, 驗證通過 "
               f"({time.time() - t0:.1f}s){'' if remove else ' (舊檔保留)'}")
        if had:
            msg += f"; 原本已有日檔 → 補進 {added} 筆, 另 {differ} 筆與日檔不同 (以日檔為準)"
        log(msg)
    return done


def ensure_migrated(log=_log):
    """寫入端開工前呼叫。還有舊格式檔案就先搬 (只有合併後第一次會真的做事)。"""
    if not any(classic_present(k) for k in KINDS):
        return False
    log("偵測到舊格式的個股檔 → 先搬成一天一檔 (只會發生一次)")
    migrate(log=log)
    # 策略追蹤 JSON 改由部署時產生 (tools/build_site.py), 不再進版控; 留著只會是過期資料
    old = os.path.join(DATA, "strategy610.json")
    if os.path.exists(old):
        os.remove(old)
        log("移除 data/strategy610.json (改由部署時產生)")
    return True


# ----------------------------------------------------------------------------- 匯出 (日檔 → 一檔一份)
@_nogc
def export_classic(kind, outdir, indent=None):
    """還原成舊格式 (一個代號一個檔) 寫到 outdir/<代號>.json。回傳 (檔數, 位元組)。
    網站部署 (tools/build_site.py) 與需要舊格式的本機工具用。"""
    os.makedirs(outdir, exist_ok=True)
    n = size = 0
    for d in docs(kind):
        if indent is None and _oj is not None:
            b = _oj.dumps(d)
        elif indent is None:
            b = _dumps(d).encode("utf-8")
        else:
            b = json.dumps(d, ensure_ascii=False, indent=indent).encode("utf-8")
        with open(os.path.join(outdir, f"{d[KEYNAME[kind]]}.json"), "wb") as f:
            f.write(b)
        n += 1
        size += len(b)
    return n, size


# ----------------------------------------------------------------------------- 自我檢查
@_nogc
def verify(log=_log):
    """日檔一致性檢查 (只讀): 檔名與內容日期一致、代號已排序、meta.first 正確、stocks 列可還原。
    回傳問題清單 (空 = 沒問題)。"""
    bad = []
    for kind in KINDS:
        if classic_present(kind):
            bad.append(f"{kind}: 尚有舊格式檔案 (未搬遷)")
            continue
        firsts, n = {}, 0
        for d in dates(kind):
            p = _ensure_day(kind, d)
            docu = _load_file(p)
            if docu.get("date") != d:
                bad.append(f"{kind} {d}: 檔內日期是 {docu.get('date')!r}")
            if docu.get("cols") != COLS[kind]:
                bad.append(f"{kind} {d}: cols 不符")
            rows = docu.get("rows") or {}
            if list(rows) != sorted(rows):
                bad.append(f"{kind} {d}: 代號未排序")
            if not rows:
                bad.append(f"{kind} {d}: 空的日檔")
            for c, v in rows.items():
                n += 1
                if c not in firsts:
                    firsts[c] = d
                if kind == "stocks":
                    if not isinstance(v, list) or any(not (isinstance(r, list) and len(r) == 7) for r in v):
                        bad.append(f"{kind} {d} {c}: 非標準列")
                elif not (isinstance(v, list) and len(v) in (4, 5)):
                    bad.append(f"{kind} {d} {c}: 不是 4~5 欄的陣列")
        m = meta(kind)
        for c, f in firsts.items():
            if c not in m:
                bad.append(f"{kind}/{c}: meta 沒有這個代號")
            elif m[c].get("first") != f:
                bad.append(f"{kind}/{c}: meta.first={m[c].get('first')} 實際第一筆={f}")
        for c in m:
            if c not in firsts and m[c].get("first") is not None:
                bad.append(f"{kind}/{c}: meta.first={m[c].get('first')} 但日檔裡沒有任何記錄")
        log(f"{kind}: {len(dates(kind))} 個日檔 / {n} 筆 / {len(m)} 個代號")
    return bad


def info():
    for kind in KINDS:
        if classic_present(kind):
            print(f"{kind}: 舊格式 ({len(classic_files(kind))} 檔在磁碟上)")
        else:
            ds = dates(kind)
            print(f"{kind}: {len(ds)} 個日檔" + (f"  {ds[0]} ~ {ds[-1]}" if ds else "") +
                  f"  代號 {len(meta(kind))} 個")
    print(f"sparse checkout: {is_sparse()}  orjson: {_oj is not None}  DATA: {DATA}")


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="個股資料儲存層工具")
    sub = ap.add_subparsers(dest="cmd", required=True)
    mg = sub.add_parser("migrate", help="舊格式 → 一天一檔 (驗證後刪舊檔)")
    mg.add_argument("--keep", action="store_true", help="驗證後保留舊檔 (試跑用)")
    sub.add_parser("info", help="目前狀態")
    sub.add_parser("verify", help="日檔一致性檢查 (只讀)")
    ex = sub.add_parser("export", help="還原成一檔一份的舊格式")
    ex.add_argument("--out", required=True, help="輸出目錄 (底下會有 stocks/ kline/ fkline/)")
    ex.add_argument("--indent", type=int, default=None)
    a = ap.parse_args(argv)
    if a.cmd == "migrate":
        done = migrate(remove=not a.keep)
        print("已搬遷:", "、".join(done) if done else "(沒有舊格式檔案, 不需搬遷)")
    elif a.cmd == "info":
        info()
    elif a.cmd == "verify":
        bad = verify()
        for b in bad[:200]:
            print("✗", b)
        print("檢查結果:", f"{len(bad)} 個問題" if bad else "全部正常")
        return 1 if bad else 0
    elif a.cmd == "export":
        for kind in KINDS:
            t0 = time.time()
            n, size = export_classic(kind, os.path.join(a.out, kind), a.indent)
            print(f"{kind}: {n} 檔, {size / 1e6:.1f} MB ({time.time() - t0:.1f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
