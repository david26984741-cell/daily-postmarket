#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日盤後資料抓取腳本 (台灣期交所 TAIFEX / 證交所 TWSE)

六大分類:
  1. 外資選擇權       <- callsAndPutsDate  (臺指選擇權 / 外資及陸資 / 未平倉)
  2. 自營選擇權       <- callsAndPutsDate  (臺指選擇權 / 自營商   / 未平倉)
  3. 外資期貨、現貨   <- futContractsDate  (臺股期貨 / 外資 / 未平倉) + TWSE BFI82U (外資現貨買賣差額)
  4. 大額交易人選擇權 <- largeTraderOptQry (臺指買權 / 臺指賣權)
  5. 大額交易人期貨   <- largeTraderFutQry (臺股期貨: 當月 + 所有契約, 不含週)
  6. 大額交易人股票期貨 <- largeTraderFutQry (各個股期貨, 依「契約名稱」對齊, 每檔獨立)

設計重點 (對應需求):
  - 嚴格驗證「來源頁顯示的資料日期 == 今天」, 否則每 45 秒再問一次、最多等 15 分鐘 (可調),
    仍沒有就標註「資料未更新」, 不以舊資料假冒 (之後的補位班次會再抓)。
  - 歷史資料以「日期」為鍵 append, 不覆蓋舊資料 (至少保留一年, 預設無限累積)。
  - 個股期貨一律以「商品代碼 / 契約名稱」對齊, 不用排序位置; 新增/下架自動處理。
  - 休市判斷: 週末 + holidays.txt + 「來源無當日資料」三重保護。

2026/12 改版 (速度):
  - 各來源「同時」抓 (net.Prefetch), 處理仍照原本順序 — 等網路的時間疊在一起, 邏輯沒變。
  - 個股三組資料 (部位 / 現股日K / 股期日K) 改存「一天一檔」(datastore.py),
    每天只新增 3 個小檔, 不再把 1,185 個全史檔案整個重寫。
  - 排行 (rank.json) 只讀最近約 30 個日檔就能算, 不必載入全史。

GitHub Actions 每交易日 15:00 後觸發, 入口是 tools/daily.py (同時跑這支與盤後快報)。
本地測試: python scrape.py --date 2026/06/23 --no-retry
"""

import os, re, sys, json, time, argparse, datetime
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor

import net
import datastore

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = datastore.DATA
# 下面三個是「舊格式」目錄 (一檔股票一個全史 JSON)。2026/12 起資料改存 data/days/ (見 datastore.py),
# 這三個目錄只會出現在部署出去的網站裡 (tools/build_site.py 還原), 程式不再直接讀寫。
STOCKS = os.path.join(DATA, "stocks")

TAIFEX = "https://www.taifex.com.tw/cht/3/"
TWSE_BFI = "https://www.twse.com.tw/rwd/zh/fund/BFI82U"
TWSE_MI  = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
TWSE_MI_OLD = "https://www.twse.com.tw/exchangeReport/MI_INDEX"     # 舊版路徑, 新版失敗時的備援
TPEX_DQ  = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"
# 期交所「股票期貨、選擇權交易標的」— 現行契約的官方清單 (HTML 頁, 不是下載檔)。只有稽核用 (tools/audit.py)。
STOCK_LIST = "https://www.taifex.com.tw/cht/2/stockLists"
KLINE = os.path.join(DATA, "kline")

# 來源 (CSV 下載端點皆為 Big5/MS950 編碼)
SRC = {
    "callsAndPuts": TAIFEX + "callsAndPutsDateDown",
    "futContracts": TAIFEX + "futContractsDateDown",
    "largeOpt":     TAIFEX + "largeTraderOptDown",
    "largeFut":     TAIFEX + "largeTraderFutDown",
}

# 期交所當日資料「還沒公布」時: 每 POLL_WAIT 秒再問一次, 整次執行最多等 POLL_MAX 秒。
# (舊版是一次睡 30 分鐘、最多 6 次。現在有每小時的補位班次會接手, 不必在同一個 job 裡枯等;
#  而且 30 分鐘一跳太粗 — 資料在第 2 分鐘公布也要等到第 30 分鐘才會發現。)
POLL_WAIT = int(os.environ.get("POLL_WAIT", "45"))
POLL_MAX  = int(os.environ.get("POLL_MAX", "900"))
UA = net.UA
# TWSE/TPEx 的 WAF 會間歇性阻擋非瀏覽器 UA (HTTP 307), 對這兩來源一律使用瀏覽器 UA。
BROWSER_UA = net.BROWSER_UA


# ----------------------------------------------------------------------------- helpers
def now_taipei():
    """台北時間 (UTC+8, 台灣無夏令時間)。不依賴 TZ 環境變數 — GitHub runner 實測會忽略它。"""
    utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    return utc + datetime.timedelta(hours=8)


def log(msg):
    # 一次寫出整行 (含換行): 多個來源同時抓的時候, 兩行不會黏在一起
    sys.stdout.write(f"[{now_taipei():%H:%M:%S}] {msg}\n")
    sys.stdout.flush()

def num(s):
    s = (s or "").strip().replace(",", "")
    if s in ("", "-", "--"):
        return 0
    try:
        return int(s)
    except ValueError:
        try:
            return float(s)
        except ValueError:
            return 0

def http_get(url, params=None, big5=False, timeout=40, headers=None, **kw):
    """GET。連線細節 (同站限流、暫時性錯誤快速重試、整體時限、gzip) 都在 net.request;
    kw 可傳 tries / deadline / hedge / fresh / label。
    big5=True 以 cp950 解碼: Big5 超集, 可正確解碼「碁」「堃」等罕字, 避免契約名稱出現亂碼。"""
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    return net.request(url, params=params, big5=big5, timeout=timeout, headers=h, **kw)

def http_post(url, data, big5=False, timeout=90, headers=None, **kw):
    """POST 表單。TAIFEX 部分下載端點只吃 POST (例:每日行情『契約=全部』)。"""
    h = {"User-Agent": BROWSER_UA,
         "Content-Type": "application/x-www-form-urlencoded",
         "Referer": TAIFEX + "futDailyMarketView"}
    if headers:
        h.update(headers)
    kw.setdefault("deadline", max(120, timeout + 30))
    return net.request(url, data=data, big5=big5, timeout=timeout, headers=h, **kw)


def fetch_taifex_csv(key, date_slash, fresh=False):
    """抓 TAIFEX 下載 CSV (Big5), 回傳已解析的列 (list[list[str]])。"""
    txt = http_get(SRC[key], {"queryStartDate": date_slash, "queryEndDate": date_slash}, big5=True,
                   fresh=fresh, label=key)
    rows = []
    for line in txt.splitlines():
        if not line.strip():
            continue
        rows.append([c.strip() for c in line.split(",")])
    return rows  # rows[0] 為標題列

def fetch_txf_range(start_slash, end_slash):
    """台指期 TX 每日「結算價」— 近月連續: 取一般時段中「成交量最大」的月契約
    (結算日會自動換到次月, 與 XQ 期貨近月日線一致); 結算價缺漏時退回收盤價。
    回傳 {date_slash: settle}。TAIFEX futDataDown 單次查詢限一個月內;
    資料至少回溯到 2015/01 (2026/08/22 實測), 非舊註解所稱的「約三年」。"""
    txt = http_get(TAIFEX + "futDataDown",
                   {"down_type": "1", "commodity_id": "TX",
                    "queryStartDate": start_slash, "queryEndDate": end_slash}, big5=True)
    return _parse_txf(txt.splitlines())


def _parse_txf(lines):
    """期貨每日行情 CSV 行 → {date: TX 近月結算價}。規則見 fetch_txf_range。"""
    best = {}          # date -> (vol, value)
    header = None
    i_close = i_vol = i_settle = i_sess = None
    for line in lines:
        if not line.strip():
            continue
        cols = [c.strip() for c in line.split(",")]
        if header is None:
            header = cols
            for i, h in enumerate(header):
                if h == "收盤價":
                    i_close = i
                elif h == "成交量":
                    i_vol = i
                elif h == "結算價":
                    i_settle = i
                elif "交易時段" in h:
                    i_sess = i
            if i_close is None: i_close = 6
            if i_vol is None:   i_vol = 9
            if i_settle is None: i_settle = 10
            continue
        if len(cols) < 7 or cols[1] != "TX":
            continue
        m = cols[2]
        if not (len(m) == 6 and m.isdigit()):
            continue                                   # 排除週契約 (如 202607W2) 與價差組合
        if i_sess is not None and len(cols) > i_sess and cols[i_sess] and cols[i_sess] != "一般":
            continue                                   # 只取一般時段 (日盤)
        settle = num(cols[i_settle]) if len(cols) > i_settle else 0
        value = settle or num(cols[i_close])           # 結算價優先, 缺漏退回收盤價
        if not value:
            continue
        vol = num(cols[i_vol]) if len(cols) > i_vol else 0
        d = cols[0]
        cur = best.get(d)
        if cur is None or vol > cur[0]:                # 成交量最大的月契約
            best[d] = (vol, value)
    return {d: v[1] for d, v in best.items()}


# 指數期貨日K(含夜盤)要抓的商品代碼。TX 台指、TE 電子、TF 金融、XIF 非金電、M1F 中型100。
# 新增商品只要加代碼即可, 抓不到的月份會自動略過。
TXK_PRODUCTS = ["TX", "TE", "TF", "XIF", "M1F"]
TXK = os.path.join(DATA, "txk")


def fetch_txk_range(commodity_id, start_slash, end_slash):
    """指數期貨近月日K(日盤 + 夜盤) — futDataDown, 單次查詢限一個月內。
    回傳 {date: {"month": "YYYYMM", "day": [開,高,低,收,量], "night": [...]|None, "settle": 結算價}}

    ⚠⚠ 夜盤(盤後時段)的「日期歸屬」— 回測對齊的關鍵, 弄錯會整整差一個交易日:

        期交所把「D-1 15:00 → D 05:00」這一段夜盤, 標記為交易日 D。

        實測依據(2026/08/22): 夜盤於 2017/05/15 晚間上線, 而 CSV 中第一筆「盤後」列的
        日期是 2017/05/16, 5/15 當天只有「一般」列。價格也完全連續:
            2017/05/15 日盤收 10028 → 05/16 夜盤開 10023 → 夜盤收 10045 → 05/16 日盤開 10040
        所以時間軸的真實順序是:   D-1 日盤  →  D 夜盤  →  D 日盤
        換句話說 records[D]["night"] 是「D 這根日盤之前的那一夜」, 不是「D 收盤後的那一夜」。
        要取某日收盤後的夜盤, 請看下一個交易日的 night。

    近月定義: 一般時段中成交量最大的月契約(與 fetch_txf_range 相同, 結算日自動換月);
              夜盤取「同一個月契約」的盤後列, 沒有就是 None(如非金電目前無夜盤)。
    夜盤列的結算價與未沖銷契約數在來源即為 "-", 屬正常, 這兩項只有日盤有。
    """
    txt = http_get(TAIFEX + "futDataDown",
                   {"down_type": "1", "commodity_id": commodity_id,
                    "queryStartDate": start_slash, "queryEndDate": end_slash}, big5=True)
    return _parse_txk(txt.splitlines(), commodity_id)


def _parse_txk(lines, commodity_id):
    """期貨每日行情 CSV 行 → {date: {month, day, night, settle}}。規則見 fetch_txk_range。"""
    header, idx = None, {}
    day, night = {}, {}            # (date, month) -> bar ; date -> ...
    for line in lines:
        if not line.strip():
            continue
        cols = [c.strip() for c in line.split(",")]
        if header is None:
            header = cols
            for i, h in enumerate(header):
                for key, want in (("open", "開盤價"), ("high", "最高價"), ("low", "最低價"),
                                  ("close", "收盤價"), ("vol", "成交量"), ("settle", "結算價")):
                    if h == want:
                        idx[key] = i
                if "交易時段" in h:
                    idx["sess"] = i
            # 舊格式沒有標題名稱時的位置備援 (與 fetch_txf_range 一致)
            idx.setdefault("open", 3); idx.setdefault("high", 4); idx.setdefault("low", 5)
            idx.setdefault("close", 6); idx.setdefault("vol", 9); idx.setdefault("settle", 10)
            continue
        if len(cols) <= idx["close"] or cols[1] != commodity_id:
            continue
        m = cols[2]
        if not (len(m) == 6 and m.isdigit()):
            continue                                   # 排除週契約與價差組合
        c = num(cols[idx["close"]])
        if not c:
            continue                                   # 無成交(開高低收皆 "-")
        bar = [num(cols[idx["open"]]), num(cols[idx["high"]]),
               num(cols[idx["low"]]), c, num(cols[idx["vol"]])]
        d = cols[0]
        sess = cols[idx["sess"]] if "sess" in idx and len(cols) > idx["sess"] else "一般"
        if sess == "一般":
            day[(d, m)] = (bar, num(cols[idx["settle"]]) if len(cols) > idx["settle"] else 0)
        else:
            night[(d, m)] = bar

    # 每個日期挑「日盤成交量最大」的月契約, 夜盤取同一月份
    pick = {}
    for (d, m), (bar, settle) in day.items():
        cur = pick.get(d)
        if cur is None or bar[4] > cur[1][4]:
            pick[d] = (m, bar, settle)
    out = {}
    for d, (m, bar, settle) in pick.items():
        out[d] = {"month": m, "day": bar, "night": night.get((d, m)), "settle": settle or bar[3]}
    return out


def append_txk(date_slash, payload):
    """指數期貨日K → data/txk/<西元年>.json;records[日期][商品代碼] = {month, day, night, settle}。
    按年切檔的理由同 append_index_fut: 每日只重寫當年那一檔, 不必背著全史。"""
    path = os.path.join(TXK, f"{date_slash[:4]}.json")
    doc = load_json(path, {"meta": {
        "title": "指數期貨近月日K(含夜盤)",
        "source": "TAIFEX futDataDown · 一般時段成交量最大之月契約",
        "night_note": "night 為「D-1 15:00 → D 05:00」的盤後時段, 即該日日盤之前的那一夜; "
                      "非該日收盤後的夜盤。要取 D 收盤後的夜盤請看下一個交易日的 night。",
        "fields": "day/night = [開, 高, 低, 收, 成交量]; settle 僅日盤有",
    }, "records": {}})
    doc["records"].setdefault(date_slash, {})
    doc["records"][date_slash].update(payload)
    save_json(path, doc)


def _fut_rows_pick(lines, want_code=None):
    """解析期貨每日行情 CSV 行 → {code(不含F): (vol, [o,h,l,c])}
    規則: 月契約(6位數字)、一般時段、成交量最大。"""
    header = None
    i_close = 6; i_vol = 9; i_sess = None
    best = {}
    for line in lines:
        if not line.strip():
            continue
        cols = [c.strip() for c in line.split(",")]
        if header is None:
            header = cols
            for i, h in enumerate(header):
                if h == "收盤價": i_close = i
                elif h == "成交量": i_vol = i
                elif "交易時段" in h: i_sess = i
            continue
        if len(cols) <= i_close:
            continue
        fq = cols[1]
        if not fq.endswith("F") or len(fq) != 3:
            continue                                    # 只要股票期貨 (XXF)
        code = fq[:-1]
        if want_code and code != want_code:
            continue
        m = cols[2]
        if not (len(m) == 6 and m.isdigit()):
            continue                                    # 排除週契約/價差
        if i_sess is not None and len(cols) > i_sess and cols[i_sess] and cols[i_sess] != "一般":
            continue
        o, h_, l, c = (num(cols[3]), num(cols[4]), num(cols[5]), num(cols[i_close]))
        if not c:
            continue
        vol = num(cols[i_vol]) if len(cols) > i_vol else 0
        d = cols[0]
        key = (code, d)
        cur = best.get(key)
        if cur is None or vol > cur[0]:
            best[key] = (vol, [o, h_, l, c])
    return best  # {(code,date): (vol, ohlc)}


def fetch_futall_day(date_slash, fresh=False):
    """期貨每日交易行情「契約=全部」單日下載 → CSV 行 (約 2,100 行, 含所有期貨商品、日盤與夜盤)。
    股期日K (fetch_fkline_day)、台指期結算價 (fetch_txf_day)、指數期貨日K (fetch_txk_day)
    都從這一份解析; 同一次執行內只會真的下載一次 (net 的快取), 舊版是 1 + 1 + 5 = 7 次。"""
    txt = http_post(TAIFEX + "futDataDown", {
        "down_type": "1",
        "commodity_id": "all",            # ← 契約「全部」; 留空只會回標題列
        "commodity_id2": "",
        "queryStartDate": date_slash,
        "queryEndDate": date_slash,
    }, big5=True, fresh=fresh, label="futDataDown 全部契約")
    return [l for l in txt.splitlines() if l.strip()]


def fetch_txf_day(date_slash):
    """當日台指期近月結算價 {date: 值}。先從「全部契約」那份解析; 裡面沒有當日 TX 才退回
    原本的單一商品查詢 (fetch_txf_range) — 兩條路走同一個解析器 (_parse_txf)。"""
    try:
        out = _parse_txf(fetch_futall_day(date_slash))
        if out.get(date_slash):
            return {date_slash: out[date_slash]}
    except Exception as e:
        log(f"  台指期收盤: 全部契約下載失敗 ({e}), 改用單一商品查詢")
    return fetch_txf_range(date_slash, date_slash)


def fetch_txk_day(date_slash, products=None):
    """當日指數期貨近月日K {商品代碼: {month, day, night, settle}}。
    先從「全部契約」那份解析 (_parse_txk, 與 fetch_txk_range 同一個解析器);
    哪個商品在裡面找不到當日資料, 那個商品才退回單一商品查詢。回傳 (結果, 沒資料的商品清單)。"""
    products = list(products or TXK_PRODUCTS)
    got, miss = {}, []
    lines = None
    try:
        lines = fetch_futall_day(date_slash)
    except Exception as e:
        log(f"  指數期貨日K: 全部契約下載失敗 ({e}), 改用單一商品查詢")
    for cid in products:
        r = None
        if lines:
            r = _parse_txk(lines, cid).get(date_slash)
        if not r:
            try:
                r = fetch_txk_range(cid, date_slash, date_slash).get(date_slash)
            except Exception as e:
                log(f"  指數日K {cid} 失敗: {e}")
        if r:
            got[cid] = r
        else:
            miss.append(cid)
    return got, miss


def fetch_fkline_day(date_slash, diag=False):
    """當日全市場股票期貨近月日K — 期交所「期貨每日交易行情下載」契約=全部, 一次請求搞定。
    端點 futDataDown 需 **POST**, 且「全部」是 commodity_id=all。
    (頁面上選單叫 commodity_idt/commodity_id2t, 送出前由 JS 複製到 commodity_id/commodity_id2;
     實測 commodity_id=all → 2,113 列全市場; 留空只會回標題列 1 行。)
    回傳 {code: [o,h,l,c]}; 拿不到當日資料則回空 dict (由呼叫端決定是否走退路)。

    歷史備註: 舊版走 Dailydownload 的 Daily_*.zip, 但那是「逐筆成交明細」(單日 135 萬列,
    只有成交價/量、沒有開高低收), 解析必然 0 筆 — 每日排程的股期日K 因此從上線起就沒成功過。"""
    lines = fetch_futall_day(date_slash)
    best = _fut_rows_pick(lines)
    # 第5欄 = 成交量(口)。與現股 kline 的 [開,高,低,收,成交股數] 對齊。
    # 舊資料只有 4 欄, 讀取端一律位置索引 0~3, 故加欄不影響既有頁面。
    out = {code: v[1] + [v[0]] for (code, d), v in best.items() if d == date_slash}
    if diag and not out:
        seen = sorted({d for (_c, d) in best})
        log(f"    診斷: 回傳 {len(lines)} 行, 解析 {len(best)} 筆; 內含日期={seen[:3] or '無'}"
            f"{'…' if len(seen) > 3 else ''} (要找 {date_slash})")
    return out


def fetch_fkline_by_code(date_slash, codes, sleep=0.0):
    """退路: 逐檔以 futDataDown 查當日股期日K (與 tools/backfill_fkline.py 同一路徑)。
    每檔一次請求, 僅在「每日行情(全部)」拿不到當日資料時使用。
    同時查幾檔由 net 的期交所車道決定 (預設 4), 300 檔約 1~2 分鐘 (舊版逐檔循序約 5 分鐘)。"""
    out = {}
    fails = 0

    def one(code):
        if sleep:
            time.sleep(sleep)
        return fetch_fkline_range(code, date_slash, date_slash).get(date_slash)

    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [(code, ex.submit(one, code)) for code in sorted(codes)]
        for code, fut in futs:
            try:
                bar = fut.result()
                if bar:
                    out[code] = bar
            except Exception as e:
                fails += 1
                if fails <= 3:                       # 只印前幾筆, 避免洗版
                    log(f"    {code}: {e}")
    if fails:
        log(f"    (共 {fails} 檔查詢失敗)")
    return out


def fetch_fkline_range(code, start_slash, end_slash):
    """單一股期(2碼代號)區間日K — futDataDown 逐月查詢用。回傳 {date: [o,h,l,c,vol]}。"""
    txt = http_get(TAIFEX + "futDataDown",
                   {"down_type": "1", "commodity_id": code + "F",
                    "queryStartDate": start_slash, "queryEndDate": end_slash}, big5=True)
    best = _fut_rows_pick(txt.splitlines(), want_code=code)
    return {d: v[1] + [v[0]] for (c, d), v in best.items()}


FKLINE = os.path.join(DATA, "fkline")

def append_fkline(code, date_slash, bar, book=None):
    """bar = [開,高,低,收] 或 [開,高,低,收,成交量(口)]。
    2026/08 起新增第5欄成交量; 舊記錄維持 4 欄, 讀取端一律位置索引 0~3 故相容。
    若新資料缺成交量而舊記錄已有, 保留舊值以免回填被覆蓋掉 (在 datastore.Book.put_fkline)。
    book: 一次要寫很多筆時傳同一個 datastore.Book, 最後自己 flush(); 不傳就立刻寫入。"""
    b = book or datastore.Book()
    b.put_fkline(date_slash, code, bar)
    if book is None:
        b.flush()


def csv_date_ok(rows, date_slash):
    """確認 CSV 內第一筆資料列的日期 == 目標日期。"""
    for r in rows[1:]:
        if r and r[0]:
            return r[0].strip() == date_slash
    return False


# ----------------------------------------------------------------------------- parsers
def parse_options(rows, identity_keyword):
    """callsAndPuts: 取臺指選擇權, 指定身份別, 只取未平倉。回傳 {call:{...}, put:{...}} 或 None。"""
    out = {}
    for r in rows[1:]:
        if len(r) < 16:
            continue
        product, cp, ident = r[1], r[2], r[3]
        if product != "臺指選擇權":
            continue
        if identity_keyword not in ident:
            continue
        rec = {
            "buy_oi_lots": num(r[10]), "buy_oi_amt": num(r[11]),
            "sell_oi_lots": num(r[12]), "sell_oi_amt": num(r[13]),
            "diff_oi_lots": num(r[14]), "diff_oi_amt": num(r[15]),
            "identity": ident,
        }
        if cp.upper().startswith("C") or "買權" in cp or cp == "CALL":
            out["call"] = rec
        else:
            out["put"] = rec
    return out or None


def parse_foreign_fut(rows):
    """futContracts: 臺股期貨 / 外資及陸資 / 未平倉。"""
    for r in rows[1:]:
        if len(r) < 15:
            continue
        if r[1] != "臺股期貨":
            continue
        if "外資" not in r[2]:
            continue
        return {
            "long_oi_lots": num(r[9]),  "long_oi_amt": num(r[10]),
            "short_oi_lots": num(r[11]), "short_oi_amt": num(r[12]),
            "net_oi_lots": num(r[13]),   "net_oi_amt": num(r[14]),
            "identity": r[2],
        }
    return None


def _num_price(s):
    s = (str(s) if s is not None else "").strip().replace(",", "")
    if s in ("", "--", "-", "—") or "除" in s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


TWSE_HDR = {"User-Agent": BROWSER_UA,
            "Referer": "https://www.twse.com.tw/zh/trading/historical/mi-index.html",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "zh-TW,zh;q=0.9",
            "X-Requested-With": "XMLHttpRequest"}
TPEX_HDR = {"User-Agent": BROWSER_UA,
            "Referer": "https://www.tpex.org.tw/zh-tw/mainboard/trading/info/pricing.html",
            "Accept": "application/json"}


def fetch_twse_quotes(date_yyyymmdd):
    """上市全市場當日行情 (TWSE MI_INDEX, 一次請求)。
    回傳 (行情, 名稱對照, 狀態):
      行情     {證券代號: [開, 高, 低, 收, 成交股數]}
      名稱對照 {正規化名稱: 證券代號}  — 新掛牌股期補證券代號用 (見 fetch_name_sid_map)
      狀態     "ok"    有這一天的行情
               "none"  證交所有回應, 但沒有這一天 (非交易日 / 尚未公布)
               "error" 連不上, 或回應看不懂 (重試、換舊版端點後仍失敗)
    為什麼要分 none / error: 舊版把「連不上」也當成沒資料, 只寫入上櫃那 50 檔就當作成功 —
    2017~2026 的現股日K因此留下 112 天「缺上市」的破洞 (2026/12 盤點; tools/repair.py 可補)。"""
    params = {"response": "json", "date": date_yyyymmdd, "type": "ALLBUT0999"}
    obj = None
    # 瞬斷/被擋 (防火牆回 HTML) 時重試; 第 3 次改打舊版端點路徑作為備援
    for i, base in enumerate((TWSE_MI, TWSE_MI, TWSE_MI_OLD)):
        try:
            obj = json.loads(http_get(base, params, headers=TWSE_HDR, timeout=30, fresh=(i > 0),
                                      label="MI_INDEX 全市場行情"))
            break
        except Exception as e:
            log(f"  TWSE 行情錯誤(第{i+1}/3次): {e}")
    if obj is None:
        return {}, {}, "error"
    out, names = {}, {}
    for tb in obj.get("tables", []):
        f = tb.get("fields") or []
        if "證券代號" in f and "證券名稱" in f:
            si, ni = f.index("證券代號"), f.index("證券名稱")
            for row in tb.get("data", []):
                names[_norm_name(row[ni])] = str(row[si]).strip()
    if not (obj.get("stat") == "OK" and str(obj.get("date", "")) == date_yyyymmdd):
        return {}, names, "none"
    found = False
    for tb in obj.get("tables", []):
        title = tb.get("title") or ""
        f = tb.get("fields") or []
        if "每日收盤行情" in title and "證券代號" in f:
            found = True
            idx = {k: f.index(k) for k in ("證券代號", "開盤價", "最高價", "最低價", "收盤價", "成交股數")}
            for row in tb.get("data", []):
                sid = str(row[idx["證券代號"]]).strip()
                o, h, l, c = (_num_price(row[idx["開盤價"]]), _num_price(row[idx["最高價"]]),
                              _num_price(row[idx["最低價"]]), _num_price(row[idx["收盤價"]]))
                if c is not None:
                    out[sid] = [o, h, l, c, num(row[idx["成交股數"]])]
            break
    if not found or not out:
        # 說是當日、也說 OK, 卻找不到「每日收盤行情」表 → 格式變了或回應不完整, 不能當成「沒資料」
        log("  TWSE 行情: 回應為當日但找不到每日收盤行情表")
        return {}, names, "error"
    return out, names, "ok"


def fetch_tpex_quotes(date_yyyymmdd):
    """上櫃全市場當日行情 (TPEx dailyQuotes, 民國年日期)。回傳格式同 fetch_twse_quotes。

    櫃買中心常常卡住 (2026/12 的 22 次執行有 10 次遇到, 一卡 45~120 秒, 舊版循序重試最長等 190 秒)。
    2026/12/23 21:28 在 GitHub runner 實測 (tools/netprobe.py): 連續 6 次請求有 3 次不成 ——
    2 次連上了但 30 秒等不到回應、1 次下載到一半停住; 成功的 6 次花 4.7~15.3 秒 (多數 5 秒上下);
    同時發 3 份則 3 份都在 6 秒內回來。卡住的是「那一條連線」, 不是整個網站。
    所以用「避險請求」: 一開始就發 2 份, 之後每 4 秒還沒有結果再加發一份, 最多同時 6 份,
    誰先完整回來用誰; 整體最多 90 秒。

    為什麼不換小一點的查法 (同日真機逐檔比對, tools/netprobe.py --variants):
    這張表連權證都回 (1 萬多列, 約 2 MB), 而 afterTrading/otc?type=EW 只有 1 千列 ——
    兩者的開高低收每一檔都相同, 但成交股數不同 (otc 不含零股與盤後定價)。現有資料的成交量是這張表的口徑, 所以不能換。
    這張表本身不吃 type / id 參數 (帶了照樣整包回)。"""
    roc = f"{int(date_yyyymmdd[:4])-1911}/{date_yyyymmdd[4:6]}/{date_yyyymmdd[6:]}"
    obj = None
    for i in range(2):
        try:
            obj = json.loads(http_get(TPEX_DQ, {"date": roc, "response": "json"}, headers=TPEX_HDR,
                                      timeout=45, deadline=90 if i == 0 else 30, hedge=(4, 6, 2),
                                      fresh=(i > 0), label="櫃買 全市場行情"))
            break
        except Exception as e:
            log(f"  TPEx 行情錯誤(第{i+1}/2次): {e}")
    if obj is None:
        return {}, {}, "error"
    return parse_tpex_quotes(obj, date_yyyymmdd)


def parse_tpex_quotes(obj, date_yyyymmdd):
    """櫃買行情回應 (JSON 物件) → (行情, 名稱對照, 狀態)。與抓取分開, tools/netprobe.py 比較不同查法時共用。"""
    out, names = {}, {}
    rd = str(obj.get("date") or "")
    if len(rd) == 8 and rd.isdigit() and rd != date_yyyymmdd:
        log(f"  TPEx 行情: 回傳日期 {rd} 不是 {date_yyyymmdd}, 不採用")
        return {}, {}, "none"
    for tb in (obj.get("tables") or [])[:1]:
        f = [str(x).strip() for x in (tb.get("fields") or [])]     # 有些表的欄名前後帶空白 (例: "收盤 ")
        if "代號" in f and "名稱" in f:
            si, ni = f.index("代號"), f.index("名稱")
            for row in tb.get("data", []):
                names.setdefault(_norm_name(row[ni]), str(row[si]).strip())
        need = ("代號", "開盤", "最高", "最低", "收盤", "成交股數")
        if not all(k in f for k in need):
            continue
        idx = {k: f.index(k) for k in need}
        for row in tb.get("data", []):
            sid = str(row[idx["代號"]]).strip()
            o, h, l, c = (_num_price(row[idx["開盤"]]), _num_price(row[idx["最高"]]),
                          _num_price(row[idx["最低"]]), _num_price(row[idx["收盤"]]))
            if c is not None and sid not in out:
                out[sid] = [o, h, l, c, num(row[idx["成交股數"]])]
    return out, names, ("ok" if out else "none")


def merge_quotes(tw, tp):
    """上市 + 上櫃 合併 (同代號以上市為準, 與舊版相同)。tw / tp = fetch_*_quotes 的回傳值。"""
    out = dict(tw[0])
    for sid, bar in tp[0].items():
        if sid not in out:
            out[sid] = bar
    return out


def fetch_quotes(date_yyyymmdd):
    """上市與上櫃同時抓。回傳 (行情 {證券代號: [開,高,低,收,成交股數]}, {"上市": 狀態, "上櫃": 狀態})。"""
    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(fetch_twse_quotes, date_yyyymmdd)
        f2 = ex.submit(fetch_tpex_quotes, date_yyyymmdd)
        tw, tp = f1.result(), f2.result()
    return merge_quotes(tw, tp), {"上市": tw[2], "上櫃": tp[2]}


def fetch_kline_maps(date_yyyymmdd):
    """個股現貨日K: 上市 (TWSE MI_INDEX) + 上櫃 (TPEx dailyQuotes) 合併。
       回傳 {證券代號: [開, 高, 低, 收, 成交股數]}; 非交易日/來源無資料時回傳空 dict。
       ⚠ 只回行情、不回狀態 — 其中一邊連不上時拿到的是「半套」。會寫進歷史的程式請改用
         fetch_quotes(), 確認兩邊都 ok 才寫。"""
    return fetch_quotes(date_yyyymmdd)[0]


def fetch_name_sid_map(date_yyyymmdd, tw=None, tp=None):
    """當日「證券名稱 → 證券代號」對照 (上市 TWSE + 上櫃 TPEx)。
    用途:新掛牌股期只在大額 CSV 有「商品代號+名稱」、沒有證券代號,
         故用當日現貨行情的名稱反查代號, 自動補上 sid (含既有漏補的檔)。
    回傳 {正規化名稱: 代號};任一步失敗都不影響主流程 (回什麼算什麼)。
    名稱正規化(_norm_name):去空白 + 破折號統一為半形 '-',
    因 KY 股在期貨/現貨兩邊可能用全形'－'或半形'-',不統一會對不上。
    tw / tp: 已經抓好的行情 (fetch_*_quotes 的回傳值) — 有給就不再連線。"""
    m = {}
    try:
        m.update((tw or fetch_twse_quotes(date_yyyymmdd))[1])
    except Exception as e:
        log(f"  名稱對照(TWSE)錯誤: {e}")
    try:
        for k, v in (tp or fetch_tpex_quotes(date_yyyymmdd))[1].items():
            m.setdefault(k, v)
    except Exception as e:
        log(f"  名稱對照(TPEx)錯誤: {e}")
    return m


def _norm_name(s):
    """名稱正規化: 去所有空白 + 破折號統一半形 (KY 股常有全形/半形差異)
    + 剝除簡稱的 '*' 註記與跳脫用的 '\\'。
    星號是交易所加在證券簡稱後的註記 (智通*、國巨*、寶雅*), 期交所商品名稱不帶,
    兩邊都剝掉才對得上 — 2026/08 新掛牌的 VL 智通 就是卡在這裡, sid 一直補不上。"""
    s = "".join(str(s).split()).replace("－", "-").replace("–", "-").replace("—", "-")
    return s.replace("\\", "").replace("*", "")


def resolve_sid(short, name2sid, stock_map):
    """由股期簡稱推證券代號:小型契約先繼承本尊, 否則以現貨名稱反查。查不到回空字串。
    ETF 期貨簡稱帶「ETF」尾綴 (如「統一FANG+ETF」), 現貨名稱不帶 (「統一FANG+」)
    → 對不上時去掉尾綴再查一次。"""
    base = short[2:] if short.startswith("小型") else short
    if short.startswith("小型"):                 # 小型 → 繼承本尊 (本尊多半已有 sid)
        for v in stock_map.values():
            if v.get("short") == base and v.get("sid"):
                return v["sid"]
    cands = [base, short]
    if base.endswith("ETF"):
        cands.append(base[:-3])                  # 去「ETF」尾綴
    for c in cands:
        sid = name2sid.get(_norm_name(c))
        if sid:
            return sid
    return ""


# ----------------------------------------------------------------------------- HTML 表格 (標準庫)
class _TableGrabber(HTMLParser):
    """把 HTML 裡每個 <table> 攤平成「列 → 儲存格」。巢狀表格各自成一張表 (外層儲存格不含內層的字)。
    沒寫結束標籤的 <tr> / <td> 也收得起來 (下一個開始標籤出現時自動收尾)。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self._open = []          # 還沒遇到 </table> 的表, 最內層在最後: {"table", "row", "cell"}
        self._mute = 0           # 在 <script> / <style> 裡面: 內容不是給人看的字

    def _end_cell(self, fr):
        c = fr["cell"]
        if c is not None:
            c["text"] = " ".join("".join(c["text"]).split())
            fr["row"].append(c)
            fr["cell"] = None

    def _end_row(self, fr):
        self._end_cell(fr)
        if fr["row"] is not None:
            fr["table"]["rows"].append(fr["row"])
            fr["row"] = None

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._mute += 1
        if tag == "table":
            t = {"attrs": dict(attrs), "rows": []}
            self.tables.append(t)
            self._open.append({"table": t, "row": None, "cell": None})
            return
        if not self._open:
            return
        fr = self._open[-1]
        if tag == "tr":
            self._end_row(fr)
            fr["row"] = []
        elif tag in ("td", "th"):
            self._end_cell(fr)
            if fr["row"] is None:
                fr["row"] = []
            a = dict(attrs)

            def span(k):
                try:
                    return max(1, int(a.get(k) or 1))
                except ValueError:
                    return 1
            fr["cell"] = {"text": [], "th": tag == "th", "colspan": span("colspan"), "rowspan": span("rowspan")}
        elif tag == "br" and fr["cell"] is not None:
            fr["cell"]["text"].append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._mute = max(0, self._mute - 1)
        if not self._open:
            return
        fr = self._open[-1]
        if tag in ("td", "th"):
            self._end_cell(fr)
        elif tag == "tr":
            self._end_row(fr)
        elif tag == "table":
            self._end_row(fr)
            self._open.pop()

    def handle_data(self, data):
        if self._open and not self._mute and self._open[-1]["cell"] is not None:
            self._open[-1]["cell"]["text"].append(data)

    def close(self):
        super().close()
        while self._open:                # 整份文件結束還沒收尾的表
            self._end_row(self._open.pop())


def html_tables(html):
    """HTML 文字 → [表, ...] (依出現順序)。
    表 = {"attrs": <table> 的屬性, "rows": [[儲存格, ...], ...]};
    儲存格 = {"text": 文字 (頭尾與連續空白已收掉), "th": 是不是 <th>, "colspan", "rowspan"}。"""
    g = _TableGrabber()
    g.feed(html)
    g.close()
    return g.tables


# ----------------------------------------------------------------------------- 期交所官方的股票期貨清單
def parse_stock_list(html):
    """期交所「股票期貨、選擇權交易標的」頁 (STOCK_LIST) → 現行股票期貨契約的官方清單:
        {期貨商品代號: {"short": 標的證券簡稱, "sid": 證券代號, "full": 標的證券全名, "shares": 每口股數}}
    前三個欄位的名稱與 data/stock_map.json 相同; shares 與 data/rank.json 的 shares 同一個意思。

    頁面格式 — 2026/12/24 在 GitHub runner 上用 `tools/audit.py --probe-list` 實際看過 (不是推測):
      · UTF-8。整張表直接寫在 HTML 裡 (<table id="myTable">), 沒有分頁, 也不是 JavaScript 載入
        (頁面上的「類型」下拉選單只是在瀏覽器裡篩選已經載入的列)。
      · 一列表頭 (14 個 <th>, 文字用 <br> 斷行) + 每個契約一列 (14 個 <td>) + 最後一列「標的合計數」。
      · 欄位依序: 商品代碼 | 標的證券 (全名) | 證券代號 | 標的證券簡稱 | 是否為股票期貨標的 | 是否為股票選擇權標的
        | 是否為股票選擇權週契約標的 | 上市普通股 | 上櫃普通股 | 上市ETF | 上櫃ETF | 標準型證券股數/受益權單位
        | 一般交易時段 | 盤後交易時段。「是否為…」那幾欄有打勾的格子裡是「●」加一段給報讀軟體的字, 沒打勾是空的。
      · **小型契約沒有自己的名稱**: 簡稱與本尊相同 (CD、QF 都是「台積電」), 只能從股數那一欄分辨 ——
        一般 2,000 股 / 小型 100 股; ETF 期貨 10,000 受益權單位 / 小型 ETF 期貨 1,000。
      · 簡稱照交易所的寫法: 帶星號 (「國巨*」)、KY 股用半形連字號 (「亞德客-KY」)、ETF 帶「ETF」尾綴。
        要跟別處的名稱比對請先過 _norm_name()。

    欄位用表頭文字找, 不寫死第幾欄。這張表也列股票選擇權的標的, 所以只收「是股票期貨標的」的列。
    看不懂的時候 (找不到表、少了欄位、同一個代號出現兩次、沒有合計列、解析出的檔數與頁面自己寫的合計不符)
    一律丟 ValueError —— 寧可讓稽核印「無法取得官方清單」, 也不要拿一份殘缺的清單去比。
    離線測試: test_stock_list.py (用的是真實頁面的一小段)。"""
    def key(s):
        return "".join(s.split())            # 表頭的 <br> 攤平後是空白, 去掉才好比

    for tb in html_tables(html):
        rows = tb["rows"]
        hi = next((i for i, r in enumerate(rows)
                   if any(key(c["text"]).endswith("商品代碼") for c in r)
                   and any(key(c["text"]) == "證券代號" for c in r)), None)
        if hi is None:
            continue
        hdr = [key(c["text"]) for c in rows[hi]]

        def col(what, test):
            hit = [i for i, h in enumerate(hdr) if test(h)]
            if len(hit) != 1:
                raise ValueError(f"清單表的「{what}」欄{'找不到' if not hit else '不只一個'} (表頭: {' | '.join(hdr)})")
            return hit[0]

        c_code = col("商品代碼", lambda h: h.endswith("商品代碼"))
        c_full = col("標的證券", lambda h: h == "標的證券")
        c_sid = col("證券代號", lambda h: h == "證券代號")
        c_short = col("標的證券簡稱", lambda h: h.endswith("簡稱"))
        c_fut = col("是否為股票期貨標的", lambda h: h == "是否為股票期貨標的")
        c_shares = col("股數", lambda h: "股數" in h)

        out, total = {}, None
        for r in rows[hi + 1:]:
            if len(r) != len(hdr):
                continue                     # 欄數不對的列不猜; 真的漏了會被下面的合計檢查抓到
            cells = [c["text"] for c in r]
            code = cells[c_code]
            if not code:
                if any("合計" in x for x in cells) and cells[c_fut].isdigit():
                    total = int(cells[c_fut])            # 最後一列: 頁面自己數的股票期貨標的檔數
                continue
            if not cells[c_fut]:
                continue                     # 只是股票選擇權的標的, 沒有期貨
            if code in out:
                raise ValueError(f"清單表裡代號 {code} 出現兩次")
            out[code] = {"short": cells[c_short], "sid": cells[c_sid], "full": cells[c_full],
                         "shares": num(cells[c_shares])}
        if not out:
            raise ValueError("清單表裡一檔股票期貨都沒有解析到")
        if total is None:
            # 合計列在表格最後面: 回應若在中途被截斷, 它會跟著不見 —— 所以「沒有合計列」不能放行
            raise ValueError(f"清單表解析出 {len(out)} 檔, 但找不到最後的「標的合計數」列, 無法確認清單完整")
        if total != len(out):
            raise ValueError(f"清單表解析出 {len(out)} 檔, 但頁面的「標的合計數」寫 {total} 檔")
        return out
    raise ValueError("找不到清單表 (表頭要同時有「商品代碼」與「證券代號」)")


def stock_list_asof(html):
    """清單頁表格下方註記的「最新更新(生效)日期」→ "YYYY/MM/DD"; 找不到回空字串 (只是附註, 不影響清單)。"""
    m = re.search(r"最新更新\s*[(（]\s*生效\s*[)）]\s*日期\s*[:：]\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", html)
    return f"{m.group(1)}/{int(m.group(2)):02d}/{int(m.group(3)):02d}" if m else ""


def append_kline(sid, date_slash, ohlcv, book=None):
    """現股日K 一筆。book 的用法見 append_fkline。"""
    b = book or datastore.Book()
    b.put("kline", date_slash, sid, ohlcv)
    if book is None:
        b.flush()


def parse_twse_spot(date_yyyymmdd):
    """TWSE BFI82U: 外資及陸資(不含外資自營商) 買賣差額 (現貨)。
       TWSE 的 rwd 端點對非台灣 IP / 無 Referer 的請求可能拒絕, 故加上 Referer 並重試。"""
    hdr = {"User-Agent": BROWSER_UA,
           "Referer": "https://www.twse.com.tw/zh/trading/foreign/bfi82u.html",
           "Accept": "application/json, text/javascript, */*; q=0.01",
           "X-Requested-With": "XMLHttpRequest"}
    obj = None
    # 連線層面的暫時性錯誤由 net 重試; 這裡只處理「回來的不是 JSON」(防火牆的擋駕頁)。
    # stat != OK = 還沒公布, 再問也一樣 → 不重試 (舊版會白等 15 秒), 交給之後的補位班次。
    for i in range(2):
        try:
            txt = http_get(TWSE_BFI, {"response": "json", "dayDate": date_yyyymmdd, "date": date_yyyymmdd, "type": "day"},
                           headers=hdr, timeout=30, fresh=(i > 0), label="BFI82U 三大法人")
            obj = json.loads(txt)
            break
        except Exception as e:
            log(f"  TWSE 第 {i+1}/2 次失敗: {e}")
    if not obj or obj.get("stat") != "OK":
        return None, (obj or {}).get("date", "")
    # 確認回傳日期
    ret_date = obj.get("date", "")
    if ret_date and ret_date != date_yyyymmdd:
        return None, ret_date
    for row in obj.get("data", []):
        if row and "外資及陸資" in row[0] and "不含外資自營商" in row[0]:
            return {
                "buy_amt": num(row[1]), "sell_amt": num(row[2]), "net_amt": num(row[3]),
                "unit": row[0],
            }, ret_date
    return None, ret_date


def parse_large_opt(rows):
    """largeTraderOpt: TXO 臺指買權 / 臺指賣權 全部列。"""
    call, put = [], []
    for r in rows[1:]:
        if len(r) < 11:
            continue
        code, name, cp, month, typ = r[1], r[2], r[3], r[4], r[5]
        if code != "TXO":
            continue
        rec = {
            "month": month, "type": typ,
            "top5_buy": num(r[6]), "top5_sell": num(r[7]),
            "top10_buy": num(r[8]), "top10_sell": num(r[9]),
            "market_oi": num(r[10]),
        }
        if "買權" in cp or cp.upper().startswith("C"):
            call.append(rec)
        else:
            put.append(rec)
    if not call and not put:
        return None
    return {"call": call, "put": put}


def _front_month(months):
    """從一組到期月份字串中, 取出『當月』(最小且非 999999/666666 的純數字月份)。"""
    cand = [m for m in months if m.isdigit() and len(m) == 6]
    return min(cand) if cand else None


def parse_large_fut(rows, want_name=None, want_codes=None):
    """largeTraderFut: 回傳 {key: {code,name,rows:[...]}}。
       want_name: 只取該契約名稱 (cat5 臺股期貨)。
       want_codes: 只取這些商品代碼 (cat6 個股)。
       每個契約只保留『當月』與『所有契約(999999)』, 不取週契約。"""
    groups = {}
    for r in rows[1:]:
        if len(r) < 10:
            continue
        code, name, month, typ = r[1], r[2], r[3], r[4]
        if want_name is not None and name != want_name:
            continue
        if want_codes is not None and code not in want_codes:
            continue
        g = groups.setdefault(code, {"code": code, "name": name, "_rows": []})
        g["_rows"].append({
            "month": month, "type": typ,
            "top5_buy": num(r[5]), "top5_sell": num(r[6]),
            "top10_buy": num(r[7]), "top10_sell": num(r[8]),
            "market_oi": num(r[9]),
        })
    # 每組篩選: 當月 + 所有契約
    for code, g in groups.items():
        months = [x["month"] for x in g["_rows"]]
        fm = _front_month(months)
        keep = []
        for x in g["_rows"]:
            if x["month"] == "999999" or x["month"] == fm:
                # 標註語意
                x = dict(x)
                x["scope"] = "所有契約" if x["month"] == "999999" else "當月"
                keep.append(x)
        g["rows"] = keep
        del g["_rows"]
    return groups


NON_STOCK_2CHAR = {"TX", "TE", "TF"}

def is_stock_fut(code, name):
    """大額交易人期貨表裡的這個契約是不是「個股 / ETF 期貨」。
    規則: 商品代碼恰為 2 碼; 例外排除 (1) 指數期貨 TX/TE/TF (其名稱亦帶括號合計公式, 雙重保險)
                                      (2) 3 碼代碼 = 指數/匯率/商品期貨 (TXF、GDF、BRF、XIF …)
    是 → 寫進個股期貨部位 (cat6); 不是 → 寫進指數期貨大額 (cat5b)。兩邊用同一個函式, 一定互為補集。"""
    return len(code) == 2 and code not in NON_STOCK_2CHAR and "(" not in (name or "")


# 每口的股數 / 受益權單位 (期交所契約規格), 鍵 = (是不是小型, 是不是 ETF 期貨)。
# 2026/12/24 對期交所「股票期貨、選擇權交易標的」清單頁的「標準型證券股數/受益權單位」欄實測:
#   個股期貨 2,000 股 (250 檔)、小型個股期貨 100 股 (50 檔)、ETF 期貨 10,000 受益權單位 (24 檔)、小型 ETF 期貨 1,000 (3 檔)。
LOT_SHARES = {(False, False): 2000, (True, False): 100, (False, True): 10000, (True, True): 1000}


def is_mini_fut(name):
    """契約名稱開頭是「小型」= 小型契約 (「小型台積電期貨」「小型元大台灣50ETF期貨」)。"""
    return str(name or "").startswith("小型")


def is_etf_fut(name):
    """契約名稱裡有「ETF」= ETF 期貨。期交所的 ETF 期貨都叫「<ETF 簡稱>ETF期貨」(「元大台灣50ETF期貨」「統一FANG+ETF期貨」)。
    2026/12/24 用證券代號交叉核對 (ETF 的證券代號是 00 開頭), 實測: 歷來 444 個契約裡名稱有「ETF」的 29 個,
    查得到證券代號的 28 個全部是 00 開頭; 名稱沒有「ETF」的, 沒有一個的證券代號是 00 開頭。"""
    return "ETF" in str(name or "").upper()


def lot_shares(name, mini=None):
    """由契約名稱得到每口的股數 / 受益權單位 —— 全站的金額與規模 (口數 × 價格 × 這個數) 都用它。

    name = 大額交易人檔的契約名稱 (「台積電期貨」「小型元大台灣50ETF期貨」), 或 stock_map 的 short。
    mini = 指定「當成小型 / 當成一般契約」來算 (策略追蹤算口數時, 有小型契約的標的一律用小型; 研究程式把小型
           折算成本尊的口數時要本尊的單位); 不給就看名稱。

    為什麼看名稱、不查官方清單頁: 每日抓取不該多依賴一個網頁 (它掛了排行就算不出來), 已下市的契約那一頁也沒有。
    看名稱對不對, 由「資料稽核」第 1 段每次拿這個函式跟官方清單逐檔比 (不符會列出來)。
    2026/12/24 實測: 現行 327 檔逐檔相同。已下市的 ETF 期貨 (NZ 元大寶滬深、OC FH滬深) 沒有官方清單可以對,
    照 ETF 期貨算 10,000 (推測: 當時的契約規格沒有查到)。
    前端有一份同樣的規則: stocks.html 裡的 lotShares() —— 改這裡要一起改, test_lot_shares.py 會拿兩邊逐個名稱比對。
    其餘頁面 (rank / screener / strategy) 與每日報告不自己算, 讀 rank.json 每一列的 shares (_rank_row 用這個函式寫的)。"""
    if mini is None:
        mini = is_mini_fut(name)
    return LOT_SHARES[(bool(mini), is_etf_fut(name))]


# ----------------------------------------------------------------------------- storage
def load_json(path, default):
    # sparse checkout 下「有進版控但這次沒取出來」的檔, 先向 git 要 (datastore.ensure_file)。
    # 少了這一步會把它當成不存在 → 回 default → 呼叫端寫回去 → 整個檔的歷史被洗掉。
    if os.path.exists(path) or datastore.ensure_file(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default

CHANGED = []        # 這次執行裡內容真的有變的檔 (save_json 登記); run() 開頭清空

def save_json(path, obj):
    """寫 JSON (indent=1, 與既有檔案格式相同)。回傳 True = 內容有變並已寫入; False = 與現有檔相同, 沒有動。
    先寫暫存檔再改名: 行程被砍在一半也不會留下半個檔。"""
    text = json.dumps(obj, ensure_ascii=False, indent=1)
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == text:
                return False
    except (OSError, UnicodeDecodeError):
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    CHANGED.append(path)
    return True

def append_record(filename, meta, date_slash, record):
    path = os.path.join(DATA, filename)
    doc = load_json(path, {"meta": meta, "records": {}})
    doc["meta"] = meta
    doc["records"][date_slash] = record   # 以日期為鍵 append (覆蓋同日, 不動其它日)
    save_json(path, doc)

def append_stock(code, name, sid, date_slash, rows, book=None):
    """個股期貨大額交易人 一筆 (一天的 4 列)。名稱一律更新、證券代號有值才更新 (與舊版相同)。
    book 的用法見 append_fkline。"""
    b = book or datastore.Book()
    old = datastore.meta("stocks").get(code)
    if old is None:
        fields = {"name": name or code, "sid": sid or ""}
    else:
        fields = {"name": name or old.get("name", code)}
        if sid:
            fields["sid"] = sid
    b.put("stocks", date_slash, code, rows, **fields)
    if book is None:
        b.flush()


INDEX_FUT = os.path.join(DATA, "large_fut_index")

def append_index_fut(date_slash, payload):
    """大額交易人指數期貨 → data/large_fut_index/<西元年>.json。

    刻意「按年切檔」而非全史單一檔:
      本表回補後會涵蓋 2004~今 約 5,400 個交易日, 每日約 15 個契約。
      若全部放同一個檔, 該檔會長到約 40 MB, 而且每天的排程都要把它整個重寫一次 —
      git 的儲存成本是按「被改動的檔案」計算的, 等於每天多背 40 MB。
      切成一年一檔後, 每日只重寫當年那一檔(約 2 MB), 往年檔案寫完就永不變動。
    讀取端要取某日資料時, 用日期前四碼決定要載入哪一檔。
    """
    path = os.path.join(INDEX_FUT, f"{date_slash[:4]}.json")
    doc = load_json(path, {"meta": {"title": "大額交易人指數期貨",
                                    "source": "台指期/電子/金融/非金電/中型100 等非個股契約 當月+所有契約"},
                           "records": {}})
    earlier = [d for d in doc["records"] if d < date_slash]
    prev_codes = set(doc["records"][max(earlier)]) if earlier else None
    doc["records"][date_slash] = payload
    save_json(path, doc)
    return prev_codes        # 前一個交易日有哪些契約 (None = 今年還沒有更早的記錄); 判斷「初版」用


# ----------------------------------------------------------------------------- trading-day
def load_holidays():
    path = os.path.join(DATA, "holidays.txt")
    hol = set()
    if os.path.exists(path):
        for ln in open(path, encoding="utf-8"):
            ln = ln.strip()
            if ln and not ln.startswith("#"):
                parts = ln.replace("-", "/").split()   # 只取日期, 允許行尾備註 (如「颱風假」)
                if parts:
                    hol.add(parts[0])
    return hol

def is_trading_day(date_slash):
    d = datetime.datetime.strptime(date_slash, "%Y/%m/%d").date()
    if d.weekday() >= 5:           # 六、日
        return False, "週末"
    if date_slash in load_holidays():
        return False, "休市日(holidays.txt)"
    return True, ""


# ----------------------------------------------------------------------------- main flow
_poll = {"deadline": None, "waited": False}     # 本次執行「等期交所公布」的共同期限 / 是否真的等過


def fetch_with_retry(key, date_slash, no_retry=False):
    """抓取並驗證當日資料; 還沒公布就每 POLL_WAIT 秒再問一次, 直到本次執行的共同期限。
    回傳 (rows | None)。no_retry=True 時只問一輪 (回補用)。"""
    t0 = time.monotonic()
    deadline = _poll["deadline"]
    if deadline is None:
        deadline = t0 + POLL_MAX
    i = 0
    while True:
        i += 1
        try:
            rows = fetch_taifex_csv(key, date_slash, fresh=(i > 1))
            if csv_date_ok(rows, date_slash):
                waited = f", 等了 {time.monotonic() - t0:.0f} 秒" if i > 1 else ""
                log(f"  {key}: 已確認當日資料 ({len(rows)-1} 列{waited})")
                return rows
            why = "資料尚非當日"
        except Exception as e:
            why = f"抓取錯誤 {e}"
        left = deadline - time.monotonic()
        if no_retry or left < POLL_WAIT:
            log(f"  {key}: {why} (第 {i} 次), 本次不再等")
            return None
        if i == 1 or i % 4 == 0:
            log(f"  {key}: {why} — 每 {POLL_WAIT} 秒再問一次, 最多再等 {left / 60:.0f} 分鐘")
        _poll["waited"] = True
        time.sleep(POLL_WAIT)


# 「初版」判定: 期交所大額交易人約 15:15 先出一版 (缺 ETF 期貨與 16:15 才收盤的指數商品, 共 20 多檔),
# 16:16~17:21 之間才換成完整版 (2026/12/15~23 每天實測)。與前一交易日相比少了 PRELIM_MIN 檔以上、
# 且現在還在當天的 PRELIM_UNTIL 之前 → 視為初版, 在狀態裡標 retry, 讓補位班次晚點再抓一次。
# 誤判 (真的一天下市 5 檔以上) 的代價只是多抓幾次, 資料不會錯。
PRELIM_MIN = 5
PRELIM_UNTIL = (18, 30)

LAST_RUN = {}       # 最近一次 run() 的結果 {"date", "wrote", "status"}; tools/daily.py 用它決定快報要不要寫入


def _is_live(date_slash):
    """date_slash 是「今天」而且還沒過定版時間。"""
    now = now_taipei()
    return date_slash == now.strftime("%Y/%m/%d") and (now.hour, now.minute) < PRELIM_UNTIL


def _prev_index_codes(date_slash):
    """去年最後一個交易日的指數契約清單 (今年第一個交易日判斷初版用)。"""
    doc = load_json(os.path.join(INDEX_FUT, f"{int(date_slash[:4]) - 1}.json"), {})
    ds = [d for d in doc.get("records", {}) if d < date_slash]
    return set(doc["records"][max(ds)]) if ds else set()


def run(date_slash, no_retry=False, skip_kline=False, force_day=False, keep_retry=False):
    """skip_kline: 部位回補時略過日K (日K有專屬回補工具, 併跑徒增請求)。
    force_day:  不檢查「是不是交易日」(週末 / holidays.txt)。只給 tools/repair.py 補早年的補行交易日 (補班週六) 用,
                它只對「其他資料已證實有開盤」的日子這樣呼叫。每日排程與一般回補都不傳 → 行為不變。
    keep_retry: no_retry=True 時也照樣留下 retry 標記。只給 tools/daily.py「回頭補前幾天」用:
                過去的日子不必等期交所公布 (no_retry), 但這次若還是沒抓齊, 下一班要知道再試。"""
    yyyymmdd = date_slash.replace("/", "")
    status = {}
    retry = []            # 這次沒抓齊、值得補位班次再抓的項目
    fk_codes = set()      # 當日實際有部位的股期代碼; 供「來源 7」股期日K退路使用
    LAST_RUN.clear()
    LAST_RUN.update(date=date_slash, wrote=False, status=status)
    del CHANGED[:]

    trading, why = is_trading_day(date_slash)
    if not trading and not force_day:
        log(f"{date_slash} 非交易日 ({why}), 結束。")
        return 0

    datastore.ensure_migrated(log)      # 舊格式個股檔 → 一天一檔 (只有合併後第一次會真的搬)
    log(f"=== 開始抓取 {date_slash} ===")
    stock_map = load_json(os.path.join(DATA, "stock_map.json"), {})
    book = datastore.Book()             # 個股三組資料先累積, 最後一次落地

    # --- 所有來源同時送出; 下面照原本的順序取結果、處理 ---
    _poll["deadline"] = time.monotonic() + (0 if no_retry else POLL_MAX)
    _poll["waited"] = False
    pf = net.Prefetch()
    for key in ("callsAndPuts", "futContracts", "largeOpt", "largeFut"):
        pf.start(key, fetch_with_retry, key, date_slash, no_retry)
    pf.start("spot", parse_twse_spot, yyyymmdd)
    if not skip_kline:
        pf.start("twse_q", fetch_twse_quotes, yyyymmdd)
        pf.start("tpex_q", fetch_tpex_quotes, yyyymmdd)
        pf.start("fkline", fetch_fkline_day, date_slash, True)     # ← 這三項共用同一份
        pf.start("txf", fetch_txf_day, date_slash)                 #    「全部契約」下載
        pf.start("txk", fetch_txk_day, date_slash)                 #    (只連線一次)

    def take(name, empty=lambda r: not r):
        """取預抓結果。若開跑時期交所還沒公布 (代表其他來源可能也太早問) 而這項是空的, 現在再問一次。"""
        try:
            r = pf.get(name)
            if not (_poll["waited"] and empty(r)):
                return r
        except Exception:
            if not _poll["waited"]:
                raise
        log(f"  {name}: 開跑時尚無資料, 期交所公布後再抓一次")
        return pf.redo(name)

    # --- 來源 1: callsAndPuts (cat1, cat2) ---
    cp_rows = pf.get("callsAndPuts")
    if cp_rows:
        c1 = parse_options(cp_rows, "外資")
        c2 = parse_options(cp_rows, "自營商")
        if c1: append_record("options_foreign.json", {"title": "外資選擇權", "source": "臺指選擇權-買賣權分計-未平倉"}, date_slash, c1)
        if c2: append_record("options_dealer.json",  {"title": "自營選擇權", "source": "臺指選擇權-買賣權分計-未平倉"}, date_slash, c2)
        status["options_foreign"] = "ok" if c1 else "no-data"
        status["options_dealer"]  = "ok" if c2 else "no-data"
    else:
        status["options_foreign"] = status["options_dealer"] = "資料未更新"

    # --- 來源 2: futContracts + TWSE (cat3) ---
    fut_rows = pf.get("futContracts")
    fut = parse_foreign_fut(fut_rows) if fut_rows else None
    try:
        spot, _ = take("spot", empty=lambda r: r[0] is None)
    except Exception as e:
        log(f"  TWSE 抓取錯誤: {e}"); spot = None
    if spot is None:
        # 回補/重抓舊日期時 TWSE 常無歷史資料 — 保留該日既有的現貨值, 不以 null 覆蓋
        _old = load_json(os.path.join(DATA, "foreign_fut_spot.json"), {}).get("records", {}).get(date_slash)
        if _old and _old.get("spot"):
            spot = _old["spot"]
            log("  TWSE 無資料, 保留該日既有現貨值")
    if fut or spot:
        append_record("foreign_fut_spot.json",
                      {"title": "外資期貨、現貨", "source": "臺股期貨外資未平倉 + TWSE外資現貨買賣差額"},
                      date_slash, {"fut": fut, "spot": spot})
        status["foreign_fut_spot"] = "ok" if (fut and spot) else "partial"
    else:
        status["foreign_fut_spot"] = "資料未更新"

    # --- 來源 3: largeTraderOpt (cat4) ---
    lo_rows = pf.get("largeOpt")
    lo = parse_large_opt(lo_rows) if lo_rows else None
    if lo:
        append_record("large_opt.json", {"title": "大額交易人選擇權", "source": "臺指買權/臺指賣權"}, date_slash, lo)
        status["large_opt"] = "ok"
    else:
        status["large_opt"] = "資料未更新"

    # 現股行情 (來源 5 用; 來源 4 補證券代號時也用同一份, 不另外連線)
    tw = tp = None
    if not skip_kline:
        tw = take("twse_q", empty=lambda r: r[2] != "ok")
        tp = take("tpex_q", empty=lambda r: r[2] != "ok")

    # --- 來源 4: largeTraderFut (cat5 + cat6) ---
    lf_rows = pf.get("largeFut")
    if lf_rows:
        # cat5: 臺股期貨 (大額交易人期貨檔以「商品代碼 TXF」為鍵, 與選擇權 TXO 對應; 名稱備援)
        txf = parse_large_fut(lf_rows, want_codes={"TXF", "TX"}) or parse_large_fut(lf_rows, want_name="臺股期貨")
        if txf:
            g = list(txf.values())[0]
            append_record("large_fut_txf.json", {"title": "大額交易人期貨", "source": "臺股期貨 當月+所有契約"},
                          date_slash, {"code": g["code"], "name": g["name"], "rows": g["rows"]})
            status["large_fut_txf"] = "ok"
        else:
            status["large_fut_txf"] = "no-data"
        # cat6: 個股期貨 — 自動辨識, 新掛牌契約 (含小型) 免維護即納入。判斷規則見 is_stock_fut()。
        stocks = parse_large_fut(lf_rows)
        n = 0
        new_codes = []
        map_dirty = False
        _name2sid = None            # 當日名稱→代號對照 (只在有缺 sid 時才建一次)
        for code, g in stocks.items():
            name = g["name"] or ""
            if not is_stock_fut(code, name):
                continue
            info = stock_map.get(code)
            if info is None:
                short = name[:-2] if name.endswith("期貨") else (name or code)
                info = {"short": short, "sid": "", "full": ""}
                stock_map[code] = info
                new_codes.append(f"{code} {name}")
                map_dirty = True
            # 補證券代號: 新掛牌 + 既有漏補的檔都會被治好 (見 fetch_name_sid_map 說明)。
            # 名稱對照只在確實缺 sid 時才建, 一天最多一次;正常日完全不觸發。
            if not info.get("sid"):
                if _name2sid is None:
                    _name2sid = fetch_name_sid_map(yyyymmdd, tw, tp)
                sid = resolve_sid(info["short"], _name2sid, stock_map)
                if sid:
                    info["sid"] = sid
                    map_dirty = True
                    log(f"  補證券代號: {code} {info['short']} → {sid}")
            append_stock(code, name or info.get("short", code), info.get("sid", ""), date_slash, g["rows"], book)
            fk_codes.add(code)          # 當日實際有部位資料的股期 → 股期日K 退路只查這些
            n += 1
        if map_dirty:
            save_json(os.path.join(DATA, "stock_map.json"), stock_map)
        if new_codes:
            log("  新增個股期貨對照: " + "、".join(new_codes))
        status["stocks"] = f"ok ({n} 檔)"
        log(f"  個股期貨: 寫入 {n} 檔")

        # cat5b: 指數/商品期貨大額交易人 — 台指期(TX)、電子(TE)、金融(TF)、非金電(XIF)、
        #   中型100(M1F)、櫃買(GTF)、黃金(GDF)、布蘭特原油(BRF) 等。
        #   收錄規則刻意寫成 cat6 那個 if 的「嚴格補集」: 凡不被 cat6 收為個股/ETF 期貨的契約
        #   一律收進來。兩邊條件互為反面, 所以不會有契約重複計入或整個漏掉,
        #   新掛牌的指數契約也免維護即自動納入。
        #   寫入 data/large_fut_index/<年>.json, records[日期][商品代碼] = {name, rows}。
        #   註: 期交所本表自 2004/07/01 起提供; 早年只有 CPF/GBF/T5F/TE/TF/TX 六種。
        idx_rows = {}
        idx_prev = None
        for code, g in stocks.items():
            name = g["name"] or ""
            if is_stock_fut(code, name):
                continue                     # 個股/ETF 期貨 — 已由 cat6 寫入
            idx_rows[code] = {"name": name, "rows": g["rows"]}
        if idx_rows:
            idx_prev = append_index_fut(date_slash, idx_rows)
            status["large_fut_index"] = f"ok ({len(idx_rows)} 契約)"
            log(f"  指數期貨大額: 寫入 {len(idx_rows)} 契約 ({'、'.join(sorted(idx_rows))})")
        else:
            status["large_fut_index"] = "no-data"

        # 初版判定 (說明見 PRELIM_MIN): 與前一交易日相比少了一批 → 期交所還沒給完整版
        if _is_live(date_slash) and not no_retry:
            earlier = [d for d in datastore.dates("stocks") if d < date_slash]
            prev_s = set(datastore.read_day("stocks", earlier[-1], raw=True) or {}) if earlier else set()
            if idx_rows and idx_prev is None:
                idx_prev = _prev_index_codes(date_slash)
            gone_s = sorted(prev_s - fk_codes) if n else []
            gone_i = sorted((idx_prev or set()) - set(idx_rows)) if idx_rows else []
            if len(gone_s) + len(gone_i) >= PRELIM_MIN:
                if gone_s:
                    status["stocks"] += f" · 初版, 另 {len(gone_s)} 檔未更新"
                if gone_i:
                    status["large_fut_index"] += f" · 初版, 另 {len(gone_i)} 契約未更新"
                retry.append("large_trader")
                log(f"  ⚠ 期交所大額交易人為初版: 比前一交易日少 個股 {len(gone_s)} 檔"
                    f"({','.join(gone_s[:8])}{'…' if len(gone_s) > 8 else ''})、"
                    f"指數 {len(gone_i)} 契約({','.join(gone_i)}) → 補位班次會再抓")
    else:
        status["large_fut_txf"] = status["stocks"] = status["large_fut_index"] = "資料未更新"
        retry.append("large_trader")

    # --- 來源 5: 個股現貨日K (上市 + 上櫃, 各一次呼叫涵蓋全市場) ---
    kmap = {} if skip_kline else merge_quotes(tw, tp)
    if kmap:
        sids = sorted({v.get("sid") for v in stock_map.values() if v.get("sid")})
        kn = 0
        for sid in sids:
            if sid in kmap:
                append_kline(sid, date_slash, kmap[sid], book); kn += 1
        # 上市 / 上櫃 有一邊沒拿到 → 明講缺哪邊, 並標 retry (舊版照樣寫 "ok", 破洞就這樣留下來)
        lack = [nm for nm, r in (("上市", tw), ("上櫃", tp)) if r[2] != "ok"]
        status["kline"] = f"ok ({kn} 檔)" + (f" · {'、'.join(lack)}未更新" if lack else "")
        if lack:
            retry.append("kline")
        log(f"  日K: 寫入 {kn} 檔" + (f"  ⚠ {'、'.join(lack)}沒拿到 → 補位班次會再抓" if lack else ""))
    elif skip_kline:
        pass   # 部位回補模式: 不標註 kline 狀態
    else:
        status["kline"] = "資料未更新"
        retry.append("kline")

    # --- 來源 7: 股票期貨近月日K (供個股頁K棒/規模計算) ---
    # 主路徑: 每日行情「契約=全部」單次 POST, 一次拿回全市場 (約 2,100 列)。
    # 退路: 若主路徑空手, 改用 futDataDown 逐檔查詢 (慢, 但與回補工具同一條已驗證路徑)。
    # 少了退路, 每日排程會靜靜地留下 "no-data", 資料就永遠缺一天 (2026/07 發生過)。
    if not skip_kline:
        fk, src = {}, ""
        try:
            fk = take("fkline")
            if fk:
                src = "每日行情(全部)"
        except Exception as e:
            log(f"  股期日K: 每日行情(全部) 取得失敗 ({e})")
        if not fk and fk_codes:
            # 以當日大額交易人資料實際出現的股期代碼為準 (新掛牌也涵蓋)。
            # 大額交易人本身都還沒有當日資料時 (fk_codes 空) 不走退路 — 多半是期交所整個還沒公布,
            # 逐檔去問 400 多次也是空的 (舊版會這樣白問好幾分鐘)。
            codes = sorted(fk_codes)
            log(f"  股期日K: 主路徑無當日資料 → 改用 futDataDown 逐檔查詢 ({len(codes)} 檔, 約 1~2 分鐘)…")
            try:
                fk = fetch_fkline_by_code(date_slash, codes)
                if fk:
                    src = "futDataDown逐檔"
            except Exception as e:
                log(f"  股期日K: 退路亦失敗 ({e})")
        # 「全部」會一併含 BRF/GDF 等 3 碼商品期貨 → 只留當日確實有部位的股票期貨
        if fk_codes:
            drop = [c for c in fk if c not in fk_codes]
            for c in drop:
                fk.pop(c, None)
            if drop:
                log(f"  股期日K: 濾除非個股契約 {len(drop)} 檔 ({','.join(sorted(drop)[:6])}…)")
        for code, ohlc in fk.items():
            append_fkline(code, date_slash, ohlc, book)
        status["fkline"] = f"ok ({len(fk)} 檔 · {src})" if fk else "資料未更新"
        if not fk:
            retry.append("fkline")
        log(f"  股期日K: 寫入 {len(fk)} 檔" + (f" (來源 {src})" if src else " ← 兩種來源都沒拿到"))

    # --- 來源 6: 台指期近月收盤 (供外資/自營選擇權歷史趨勢疊圖) ---
    if not skip_kline:
        try:
            tx = take("txf", empty=lambda x: not x.get(date_slash))
            if tx.get(date_slash):
                tpath = os.path.join(DATA, "txf.json")
                tdoc = load_json(tpath, {"meta": {"source": "TAIFEX futDataDown · TX 近月月契約一般時段收盤"}, "records": {}})
                tdoc["records"][date_slash] = tx[date_slash]
                save_json(tpath, tdoc)
                status["txf"] = "ok"
                log(f"  台指期收盤: {tx[date_slash]}")
            else:
                status["txf"] = "no-data"
        except Exception as e:
            status["txf"] = f"error"
            log(f"  台指期收盤失敗: {e}")
        if status["txf"] != "ok":
            retry.append("txf")

    # --- 來源 8: 指數期貨近月日K, 含夜盤 (供回測用) ---
    # 與來源 6 的差別: 來源 6 只存日盤結算價一個數字, 供選擇權趨勢圖疊線;
    # 這裡存開高低收量, 而且日盤與夜盤分開。夜盤的日期歸屬見 fetch_txk_range 的說明。
    if not skip_kline:
        try:
            got, miss = take("txk", empty=lambda x: not x[0])
        except Exception as e:
            got, miss = {}, list(TXK_PRODUCTS)
            log(f"  指數期貨日K 失敗: {e}")
        if got:
            append_txk(date_slash, got)
            n_night = sum(1 for v in got.values() if v.get("night"))
            status["txk"] = f"ok ({len(got)} 商品, {n_night} 含夜盤)"
            log(f"  指數期貨日K: {'、'.join(got)}" + (f"  (無資料: {'、'.join(miss)})" if miss else ""))
        else:
            status["txk"] = "no-data"
            retry.append("txk")
    pf.close()

    # --- 臨時休市保護 (颱風假等「平日但全市場無資料」的情況) ---
    # 所有來源皆無當日資料時, 不把該日寫進索引, 避免個股清單/最新日期被清空。
    wrote_any = any(str(v).startswith("ok") or v == "partial" for v in status.values())
    if not wrote_any:
        log(f"=== {date_slash} 全部來源皆無當日資料 (可能臨時休市, 如颱風假), 不更新索引 ===")
        return 0

    n_days = book.flush()               # 個股三組資料落地 (每組一個日檔); 內容沒變的不會重寫
    LAST_RUN["wrote"] = True
    # retry: 給 tools/status.py 看的「這一天還有東西沒抓齊」清單 — 補位班次看到就會再跑一次。
    # 只在例行抓當天、或每日排程回頭補前幾天 (keep_retry) 時標; 一般回補舊日期不標。
    if retry and (keep_retry or not no_retry):
        status["retry"] = ",".join(retry)

    # --- 更新 index.json (供前端讀取) ---
    changed = bool(n_days) or bool(CHANGED)
    changed = update_index(date_slash, status, stock_map, changed=changed) or changed
    LAST_RUN["changed"] = changed
    log(f"=== 完成 {date_slash} ===  {status}" + ("" if changed else "  (內容與上一次相同, 沒有任何檔案變動)"))
    return 0


# ----------------------------------------------------------------------------- 排行 (rank.json)
def _last_two(recs_map, latest):
    """(latest 當日收盤, 更早最近一筆有效收盤)"""
    p = pp = None
    k = recs_map.get(latest)
    if k and k[3] is not None:
        p = k[3]
    for d in sorted((d for d in recs_map if d < latest), reverse=True):
        kk = recs_map.get(d)
        if kk and kk[3] is not None:
            pp = kk[3]; break
    return p, pp


def _last_closes(recs_map, latest, n=30):
    # 近 n 個交易日收盤 (由舊到新, 供篩選器「近X日漲跌」用)
    ds = sorted(d for d in recs_map if d <= latest)
    out = [recs_map[d][3] for d in ds[-n:] if recs_map[d] and recs_map[d][3] is not None]
    return out


def _spot_turnover(recs_map, latest, n=5):
    """現貨成交金額 (元): 近 n 個交易日的 成交量(股)×收盤價 平均。
    kline 每列 = [開,高,低,收,成交量(股)]。用均值而非當日: 單日易被法說會/除權息/
    突發事件放大或縮小, 均值較能代表常態承接能力 (股期規模是存量, 分母用流量均值較對稱)。"""
    ds = sorted(d for d in recs_map if d <= latest)
    vals = []
    for d in reversed(ds):
        r = recs_map.get(d)
        if r and len(r) >= 5 and r[3] and r[4]:
            vals.append(r[3] * r[4])
            if len(vals) >= n:
                break
    return round(sum(vals) / len(vals)) if vals else None


def _rank_row(doc, latest, stock_map, spot=None, fk=None):
    """單一個股期貨的排行原始資料 (口數與前一日口數, 以及現股收盤價/每口股數)。

    doc  = {"code","name","sid","records":{日期: 4 列}} — 至少要有 latest 與它之前最近的一天
    spot = 現股日K {日期: [開,高,低,收,量]}; fk = 股期日K。只需要 latest 往回約 30 筆
           (_rank_all 會剛好準備這麼多); 不給就自己去讀該檔全史 (單檔查詢用, 慢)。"""
    recs = doc.get("records", {})
    rec = recs.get(latest) or []
    pdates = [x for x in recs if x < latest]
    prev = max(pdates) if pdates else None
    prec = recs.get(prev) or []
    def pick(rows, t, near=False):
        """near=False → 所有契約合計 (month 999999);near=True → 當月(近月)契約。"""
        for x in rows:
            if (x.get("month") != "999999") == near and x.get("type") == t:
                return x
        return None
    net = lambda r: (r["top10_buy"] - r["top10_sell"]) if r else None
    net5 = lambda r: (r["top5_buy"] - r["top5_sell"]) if r else None
    a0, a1, b0, b1 = pick(rec, "0"), pick(rec, "1"), pick(prec, "0"), pick(prec, "1")
    # 近月(當月)契約 — 策略頁篩選器的③持有/④變化/⑤OI 變化 都可切「全部/近月」。
    # 欄位一律加後綴 m;與全部契約那組同結構, 前端只換讀取的鍵。
    n0, n1 = pick(rec, "0", near=True), pick(rec, "1", near=True)
    m0, m1 = pick(prec, "0", near=True), pick(prec, "1", near=True)
    code = doc.get("code")
    info = stock_map.get(code, {})
    name = doc.get("name") or info.get("short") or code
    mini = is_mini_fut(name)
    sid = doc.get("sid") or info.get("sid", "")

    if spot is None:
        spot = ((datastore.doc("kline", sid) or {}).get("records", {})) if sid else {}
    if fk is None:
        fk = (datastore.doc("fkline", code) or {}).get("records", {})

    price = price_prev = None
    if spot:
        price, price_prev = _last_two(spot, latest)
    # 股期近月價 (期交所行情) — 優先供規模/金額/漲跌幅使用, 缺漏退回現股價
    fprice = fprice_prev = None
    if fk:
        fprice, fprice_prev = _last_two(fk, latest)
    # phist: 近日收盤序列 (現股, 全史完整; 缺漏退回股期) — 篩選器判斷近X日漲跌
    phist = _last_closes(spot, latest) or _last_closes(fk, latest)
    # samt5: 現貨近五日均成交金額 (元) — 策略頁篩選器「股期規模 ÷ 現貨成交金額」的分母
    samt5 = _spot_turnover(spot, latest) if spot else None
    return {"code": code, "name": name, "sid": sid, "mini": mini,
            "shares": lot_shares(name), "price": price, "price_prev": price_prev,
            "fprice": fprice, "fprice_prev": fprice_prev, "prev_date": prev,
            "main": net(a0), "main_prev": net(b0),
            "inst": net(a1), "inst_prev": net(b1),
            "main5": net5(a0), "main5_prev": net5(b0),
            "inst5": net5(a1), "inst5_prev": net5(b1),
            "moi": (a0 or {}).get("market_oi"), "moi_prev": (b0 or {}).get("market_oi"),
            # ---- 近月(當月)契約 同結構 ----
            "mainm": net(n0), "mainm_prev": net(m0),
            "instm": net(n1), "instm_prev": net(m1),
            "main5m": net5(n0), "main5m_prev": net5(m0),
            "inst5m": net5(n1), "inst5m_prev": net5(m1),
            "moim": (n0 or {}).get("market_oi"), "moim_prev": (m0 or {}).get("market_oi"),
            # 近月是「哪一個月份」的契約。結算日換月後今昨兩天的近月不是同一口契約,
            # 「近月變化」類數字就沒有意義(例:2026/08/19 聯電 202608→202609, OI 看起來 +211%,
            # 其實只是換約)。前端比對這兩個欄位, 不同就把變化類顯示為無資料。
            "nmon": (n0 or {}).get("month"), "nmon_prev": (m0 or {}).get("month"),
            "phist": phist, "samt5": samt5}


RANK_HIST = 30      # phist 要的收盤筆數
RANK_TURN = 5       # samt5 要的有效成交金額筆數


def _rank_all(latest, stock_map):
    """某一天 (通常是最新交易日) 的個股清單與排行原始資料。回傳 (stocks, rank_rows)。

    舊版把 388 個部位檔 + 每檔對應的現股/股期日K 全史檔整個讀進來 (約 3.9 秒, 而且 checkout 得帶 520 MB)。
    其實每檔只需要: 當日與前一筆部位、現股最近 30 筆、股期最近 1~2 筆 —
    用 datastore.tail() 由 latest 往回讀日檔, 讀到每檔都「夠了」就停 (通常 30 個日檔, 約 0.1 秒)。
    結果與舊版逐欄位相同 (tests: 全史每 5 個交易日抽驗)。"""
    today = datastore.read_day("stocks", latest)
    if not today:
        return [], []
    meta = datastore.meta("stocks")
    codes = sorted(today, key=lambda c: c + ".json")          # 與舊版「依檔名排序」同序
    prevs = datastore.tail("stocks", codes, lambda c, recs: True, before=latest)
    docs = {}
    for c in codes:
        e = meta.get(c) or {}
        recs = {latest: today[c]}
        if prevs.get(c):
            d, rows = prevs[c][0]
            recs[d] = rows
        docs[c] = {"code": c, "name": e.get("name", c), "sid": e.get("sid", ""), "records": recs}
    sid_of = {c: (docs[c]["sid"] or (stock_map.get(c) or {}).get("sid", "")) for c in codes}

    def valid(r):
        return bool(r) and r[3] is not None

    # 現股: 30 筆 (phist) + 5 筆有效成交金額 (samt5) + 1 筆 latest 之前的有效收盤 (price_prev)
    st = {}
    def enough_spot(sid, recs):
        d, r = recs[-1]
        s = st.setdefault(sid, [0, 0, False])
        s[0] += 1
        if r and len(r) >= 5 and r[3] and r[4]:
            s[1] += 1
        if d < latest and valid(r):
            s[2] = True
        return s[0] >= RANK_HIST and s[1] >= RANK_TURN and s[2]
    sids = sorted({s for s in sid_of.values() if s})
    spots = {s: dict(v) for s, v in datastore.tail("kline", sids, enough_spot, upto=latest).items()}

    # 股期: latest 之前的一筆有效收盤 (fprice_prev); 現股沒有可用收盤的檔還要 30 筆 (phist 退路)
    need_hist = {c for c in codes if not _last_closes(spots.get(sid_of[c]) or {}, latest)}
    sf = {}
    def enough_fk(code, recs):
        d, r = recs[-1]
        s = sf.setdefault(code, [0, False])
        s[0] += 1
        if d < latest and valid(r):
            s[1] = True
        return s[1] and (code not in need_hist or s[0] >= RANK_HIST)
    fks = {c: dict(v) for c, v in datastore.tail("fkline", codes, enough_fk, upto=latest).items()}

    stocks, rows = [], []
    for c in codes:
        d = docs[c]
        stocks.append({"code": d["code"], "name": d["name"], "sid": d["sid"]})
        rows.append(_rank_row(d, latest, stock_map, spots.get(sid_of[c]) or {}, fks.get(c) or {}))
    return stocks, rows


def update_index(date_slash, status, stock_map=None, changed=True):
    """更新 index.json 與 rank.json。回傳 True = 有檔案內容變動。

    changed: 這次執行有沒有任何資料檔變動。False 而且索引/排行算出來也與現有的相同時,
             「更新時間」維持原值 — 同一份資料重抓一遍 (補位班次、備援班次) 就不會只因為時間戳
             而多一個 commit、多部署一次網站。"""
    idx_path = os.path.join(DATA, "index.json")
    idx = load_json(idx_path, {"dates": [], "status_log": {}})
    before = json.dumps({k: v for k, v in idx.items() if k != "updated_at"}, ensure_ascii=False, sort_keys=True)
    stamp_old = idx.get("updated_at")
    dates = set(idx.get("dates", []))
    dates.add(date_slash)
    idx["dates"] = sorted(dates, reverse=True)
    idx["latest_date"] = latest = idx["dates"][0]
    # 蒐集所有個股 (一律以「最新交易日」為準)。
    # 只有「寫入的正是最新交易日」才重建; 回補舊日期時沿用既有清單。
    stocks = idx.get("stocks", [])
    rank_rows = []
    if date_slash == latest:
        stocks, rank_rows = _rank_all(latest, stock_map or {})
    idx["updated_at"] = now_taipei().isoformat(timespec="seconds") + "+08:00"
    if stocks or not idx.get("stocks"):
        idx["stocks"] = stocks   # 保險: 重建結果為空時保留既有清單, 避免臨時休市把個股列表清空
    idx["categories"] = [
        {"id": "options_foreign", "title": "外資選擇權",       "file": "options_foreign.json"},
        {"id": "options_dealer",  "title": "自營選擇權",       "file": "options_dealer.json"},
        {"id": "foreign_fut_spot","title": "外資期貨、現貨",   "file": "foreign_fut_spot.json"},
        {"id": "large_opt",       "title": "大額交易人選擇權", "file": "large_opt.json"},
        {"id": "large_fut_txf",   "title": "大額交易人期貨",   "file": "large_fut_txf.json"},
        {"id": "stocks",          "title": "大額交易人股票期貨","file": None},
        {"id": "rank",            "title": "股期增減排行",      "file": "rank.json"},
    ]
    idx.setdefault("status_log", {})[date_slash] = status
    # 排行資料只在「寫入的正是最新交易日」時重建 (回補舊日期不會動到)
    if date_slash == latest and rank_rows:
        if save_json(os.path.join(DATA, "rank.json"), {"date": latest, "rows": rank_rows}):
            changed = True
        log(f"  排行資料: {len(rank_rows)} 檔")
    after = json.dumps({k: v for k, v in idx.items() if k != "updated_at"}, ensure_ascii=False, sort_keys=True)
    if not changed and after == before and stamp_old:
        idx["updated_at"] = stamp_old            # 什麼都沒變 → 更新時間不動
    else:
        changed = True
    save_json(idx_path, idx)
    return changed


def target_date(arg=None, quiet=False):
    """這次要抓哪一天。有指定就用指定的; 否則今天 —
    但排程若被 GitHub 延遲跨過午夜才觸發, 「今天」盤後資料根本尚未公布:
    台北時間凌晨~14:00 執行且未指定日期時, 改抓前一個平日。
    注意: 一律以 UTC+8 明確計算, runner 的 TZ 環境變數不可信。
    (tools/status.py 與 tools/daily.py 都用這一個函式, 三處的目標日期不會各算各的。)"""
    if arg:
        return arg
    now = now_taipei()
    d = now.date()
    if now.hour < 14:
        d -= datetime.timedelta(days=1)
        while d.weekday() >= 5:
            d -= datetime.timedelta(days=1)
        if not quiet:
            log(f"排程於台北 {now:%H:%M} 觸發 (盤後資料未公布), 改抓前一平日 {d:%Y/%m/%d}")
    return d.strftime("%Y/%m/%d")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="YYYY/MM/DD, 預設今天")
    ap.add_argument("--no-retry", action="store_true", help="期交所還沒公布時不等 (測試/回補用)")
    a = ap.parse_args()
    rc = run(target_date(a.date), no_retry=a.no_retry)
    print(net.summary(), flush=True)
    sys.exit(rc)
