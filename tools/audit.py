#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
資料稽核 — 回答三件事:
  1. 期交所官方的股票期貨清單 (scrape.STOCK_LIST) 有幾檔?跟我們手上的兩份清單比:
       · data/rank.json  (最新一天實際抓到部位的契約) — 官方有、這裡沒有 = 漏抓的訊號
       · data/stock_map.json (歷來抓到過的契約, 含已下市) — 官方沒有的 = 已下市
     並核對證券代號、每口股數 (rank.json 的 shares), 以及「每口單位的判斷規則」(contracts.lot_size ——
     每日抓取不讀這張清單頁, 每口單位是從名稱 / 證券代號推出來的, 這裡拿官方的值逐檔對一遍)。
  2. 當日 largeTraderFut CSV 裡有哪些商品代碼「不在」個股清單中?(確認沒有個股被誤刪)
  3. 個股期貨部位 每檔的歷史涵蓋:首筆日期、末筆日期、筆數。
     並列出「完整」(等於全期間交易日數) 與「不完整」(中途才掛牌或曾停牌) 的檔數與清單。

用法: python tools/audit.py [--date 2026/07/08]
      python tools/audit.py --probe-list      # 第 1 段印「無法取得官方清單」時: 看清單頁現在的實際格式
"""
import os, sys, json, argparse
from collections import Counter

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
import net
import scrape
import contracts


def probe_fkline_zip(date_slash):
    """探測期交所「每日行情 zip」的實際欄位格式。
    scrape.fetch_fkline_day 依賴此格式; 期交所若改版, 解析會靜靜地回 0 筆
    (2026/07 就發生過 — 每日排程的股期日K 從上線起就沒成功過)。
    印出:壓縮檔內檔名、標題列(含索引)、股期樣本列, 以及現行解析器實際命中幾筆。"""
    import io, zipfile
    ymd = date_slash.replace("/", "_")
    url = f"https://www.taifex.com.tw/file/taifex/Dailydownload/DailydownloadCSV/Daily_{ymd}.zip"
    print(f"\n[Z] 每日行情 zip 格式探測  {date_slash}\n    {url}")
    try:
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": scrape.UA})
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
    except Exception as e:
        print(f"    下載失敗: {e}")
        return
    print(f"    下載 {len(raw)//1024} KB")
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except Exception as e:
        print(f"    不是有效的 zip: {e}  (前 80 bytes: {raw[:80]!r})")
        return
    print(f"    內含檔案: {zf.namelist()}")
    txt = zf.read(zf.namelist()[0]).decode("cp950", errors="replace")
    lines = [l for l in txt.splitlines() if l.strip()]
    print(f"    總行數: {len(lines)}")
    if not lines:
        return

    hdr = [c.strip() for c in lines[0].split(",")]
    print("    標題列:")
    for i, h in enumerate(hdr):
        print(f"       [{i:2}] {h}")

    # 現行解析器命中數 (期望: 股票期貨應有數百列)
    hit = scrape._fut_rows_pick(lines)
    print(f"    現行 _fut_rows_pick 命中: {len(hit)} 筆" + ("  ← 0 筆代表格式不符!" if not hit else ""))

    # 找出看起來像股票期貨的列 (任一欄位是 2~3 碼英數且像契約代號)
    print("    前 3 筆資料列 (逐欄):")
    for ln in lines[1:4]:
        cols = [c.strip() for c in ln.split(",")]
        print("       " + " | ".join(f"{i}:{c}" for i, c in enumerate(cols[:12])))


def probe_futdatadown_all(date_slash):
    """探測 futDataDown 在「不指定商品代號」時, 能否一次取回全市場當日日K。
    若可行 → 每日抓股期日K 只需 1 次請求, 不必逐檔查 300+ 次 (現行退路約 5 分鐘)。"""
    print(f"\n[D] futDataDown 全市場單次查詢探測  {date_slash}")
    for label, params in [
        ("commodity_id 留空", {"down_type": "1", "commodity_id": "",
                               "queryStartDate": date_slash, "queryEndDate": date_slash}),
        ("不帶 commodity_id", {"down_type": "1",
                               "queryStartDate": date_slash, "queryEndDate": date_slash}),
    ]:
        try:
            txt = scrape.http_get(scrape.TAIFEX + "futDataDown", params, big5=True)
        except Exception as e:
            print(f"    {label}: 請求失敗 {e}")
            continue
        lines = [l for l in txt.splitlines() if l.strip()]
        hit = scrape._fut_rows_pick(lines)
        stock_hits = {c for (c, d) in hit if d == date_slash}
        print(f"    {label}: 回傳 {len(lines)} 行 | 解析命中 {len(hit)} 筆 | "
              f"當日股期 {len(stock_hits)} 檔"
              + ("  ← 可用!" if len(stock_hits) > 100 else ""))
        if lines:
            print(f"       標題: {lines[0][:120]}")
            if len(lines) > 1:
                print(f"       首列: {lines[1][:120]}")


def probe_daily_all(date_slash):
    """探測「單日 × 全部商品」的日K下載端點。
    已知 futDailyMarketView 可產生含全部商品的年度CSV (2026/07 回補 2017~2022 用的就是它),
    若有單日版本 → 每日只需 1 次請求即可取得全市場股期日K。"""
    ymd = date_slash.replace("/", "/")
    print(f"\n[V] 單日全商品日K 端點探測  {date_slash}")
    cands = [
        ("futDailyMarketReport",     {"queryDate": ymd, "down_type": "1"}),
        ("futDailyMarketReportDown", {"queryDate": ymd, "down_type": "1"}),
        ("futDailyMarketView",       {"queryDate": ymd, "down_type": "1"}),
        ("futDailyMarketViewDown",   {"queryDate": ymd, "down_type": "1"}),
        ("dlFutDailyMarketView",     {"queryDate": ymd, "down_type": "1"}),
    ]
    for name, params in cands:
        try:
            txt = scrape.http_get(scrape.TAIFEX + name, params, big5=True, timeout=90)
        except Exception as e:
            print(f"    {name:26} 失敗: {str(e)[:60]}")
            continue
        lines = [l for l in txt.splitlines() if l.strip()]
        if lines and lines[0].lstrip().lower().startswith("<"):
            print(f"    {name:26} 回傳 HTML (非 CSV), {len(lines)} 行")
            continue
        hit = scrape._fut_rows_pick(lines)
        got = {c for (c, d) in hit if d == date_slash}
        mark = "  ← 可用!" if len(got) > 100 else ""
        print(f"    {name:26} {len(lines)} 行 | 命中 {len(hit)} | 當日股期 {len(got)} 檔{mark}")
        if lines:
            print(f"         標題: {lines[0][:110]}")


def _raw_get(url, headers, timeout=40):
    """直接用 urllib 抓一次 (不經 net.request): 探測要看的是 HTTP 狀態、回應標頭與「還沒解碼」的位元組,
    連線層只回解碼後的文字。回傳 (狀態碼, 最後落在哪個網址, 標頭, 解壓後的位元組, 傳輸時的大小)。"""
    import gzip, zlib, urllib.request, urllib.error
    req = urllib.request.Request(url, headers=headers)
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        r = e                                    # 4xx / 5xx 也有內容可以看 (擋駕頁長什麼樣)
    with r:
        raw = r.read()
        status = getattr(r, "status", None) or getattr(r, "code", 0)
        final, hdr = r.geturl(), r.headers
    wire = len(raw)
    enc = (hdr.get("Content-Encoding") or "").lower()
    if "gzip" in enc:
        raw = gzip.decompress(raw)
    elif "deflate" in enc:
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            raw = zlib.decompress(raw, -zlib.MAX_WBITS)
    return status, final, hdr, raw, wire


def _table_spans(html):
    """每個 <table> 在原始 HTML 裡的 (起, 迄) 位置, 順序與 scrape.html_tables() 相同 (依開始標籤出現的先後)。"""
    import re
    spans, stack = [], []
    for m in re.finditer(r"<table\b|</table\s*>", html, re.I):
        if m.group(0)[1] != "/":
            spans.append([m.start(), len(html)])
            stack.append(len(spans) - 1)
        elif stack:
            spans[stack.pop()][1] = m.end()
    return spans


def probe_stock_list():
    """探測期交所「股票期貨、選擇權交易標的」頁 (scrape.STOCK_LIST) 現在實際長什麼樣。只讀, 不寫任何檔。

    第 1 段的「官方清單」就是從這一頁解析出來的。期交所改版 → 解析落空 → 第 1 段只剩一行警告;
    這時用這個旗標看清楚: HTTP 狀態、編碼、有幾張表、每張表幾列幾欄、表頭、前幾列的原始 HTML
    (用 repr 印, 換行與空白原樣看得到), 以及頁面是不是改成分頁 / 用 JavaScript 載入
    (那樣 HTML 裡不會有整張表, 要另外找它實際呼叫的資料位址)。
    在 GitHub 上: 「資料稽核」workflow 的 probe_list 填 yes。"""
    import re
    url = scrape.STOCK_LIST
    print(f"\n[L] 期交所股票期貨標的清單頁 格式探測\n    {url}")

    def show(s, cap=2600):
        r = repr(s)
        return r if len(r) <= cap else r[:cap] + f" …(共 {len(r)} 字, 以下省略)"

    # ---- 1. 回應本身 ----
    try:
        status, final, hdr, raw, wire = _raw_get(url, {"User-Agent": scrape.BROWSER_UA,
                                                       "Accept-Encoding": "gzip",
                                                       "Accept-Language": "zh-TW,zh;q=0.9"})
    except Exception as e:
        print(f"    連線失敗: {type(e).__name__}: {e}")
        return 1
    print(f"    HTTP {status}" + (f"  (轉址後: {final})" if final != url else ""))
    for k in ("Content-Type", "Content-Encoding", "Content-Length", "Last-Modified", "Cache-Control", "Server"):
        if hdr.get(k):
            print(f"    {k}: {hdr.get(k)}")
    print(f"    傳輸 {wire:,} bytes → 解壓後 {len(raw):,} bytes")

    # ---- 2. 編碼 ----
    m1 = re.search(r"charset=([\w-]+)", hdr.get("Content-Type") or "", re.I)
    m2 = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", raw[:8192], re.I)
    print(f"    編碼: 標頭宣告 {m1.group(1) if m1 else '(沒寫)'} / <meta> 宣告 "
          f"{m2.group(1).decode('ascii', 'replace') if m2 else '(沒寫)'}")
    okenc = []
    for enc in ("utf-8", "cp950"):
        try:
            raw.decode(enc)
            okenc.append(enc)
            print(f"    以 {enc} 嚴格解碼: 成功")
        except UnicodeDecodeError as e:
            print(f"    以 {enc} 嚴格解碼: 失敗 (第 {e.start} 個位元組起 {raw[e.start:e.start + 8]!r})")
    use = "utf-8" if "utf-8" in okenc or not okenc else okenc[0]
    html = raw.decode(use, errors="replace")
    print(f"    以下用 {use} 解碼, 共 {len(html):,} 字")

    # ---- 3. 頁面結構 ----
    t = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    print(f"\n    <title>: {' '.join(t.group(1).split()) if t else '(無)'}")
    counts = []
    for k in ("table", "thead", "tbody", "tr", "th", "td", "form", "select", "iframe", "script"):
        n = len(re.findall("<" + k + r"\b", html, re.I))
        counts.append(f"<{k}> {n}")
    print("    標籤數: " + "  ".join(counts))
    for m in re.finditer(r"<iframe\b[^>]*>", html, re.I):
        print(f"    iframe: {show(m.group(0), 300)}")
    for m in re.finditer(r"<form\b[^>]*>", html, re.I):
        print(f"    form: {show(m.group(0), 300)}")
    names = re.findall(r"<(?:input|select)\b[^>]*\bname=[\"']?([\w.\-\[\]]+)", html, re.I)
    if names:
        print(f"    表單欄位 name: {', '.join(dict.fromkeys(names))}")
    srcs = re.findall(r"<script\b[^>]*\bsrc=[\"']?([^\"'\s>]+)", html, re.I)
    print(f"    外部 script {len(srcs)} 個: {', '.join(srcs[:20])}")
    hints = []
    for m in re.finditer(r"ajax|fetch\(|getJSON|XMLHttpRequest|\.json|DataTable|pageSize|pagination|"
                         r"下一頁|上一頁|window\.location|document\.write", html, re.I):
        a, b = max(0, m.start() - 110), min(len(html), m.end() + 150)
        hints.append((m.group(0), " ".join(html[a:b].split())))
    print(f"    JavaScript 載入 / 分頁 的跡象: {len(hints)} 處" + ("" if hints else " (整張表應該就在 HTML 裡)"))
    for k, ctx in hints[:12]:
        print(f"      [{k}] …{ctx}…")
    links = re.findall(r"href=[\"']?([^\"'\s>]+)", html, re.I)
    dl = [h for h in dict.fromkeys(links) if re.search(r"\.(csv|xlsx?|ods|json|zip|txt)\b|down", h, re.I)]
    print(f"    看起來像下載檔的連結 {len(dl)} 個: {', '.join(dl[:20])}")

    # ---- 4. 每張表 ----
    tables = scrape.html_tables(html)
    spans = _table_spans(html)
    print(f"\n    <table> 共 {len(tables)} 張")
    if not tables:
        body = re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S | re.I)
        body = " ".join(re.sub(r"<[^>]+>", " ", body).split())
        print(f"    沒有表格。頁面文字前 1500 字: {body[:1500]}")
        return 1
    for i, tb in enumerate(tables):
        rows = tb["rows"]
        widths = Counter(len(r) for r in rows)
        first = " | ".join(c["text"] for c in rows[0])[:200] if rows else ""
        print(f"    表 {i}: 屬性 {tb['attrs']}  {len(rows)} 列  每列儲存格數 {dict(widths)}")
        print(f"         第一列: {first}")

    mi = max(range(len(tables)), key=lambda i: len(tables[i]["rows"]))
    rows = tables[mi]["rows"]
    a, b = spans[mi] if mi < len(spans) else (0, len(html))
    seg = html[a:b]
    trs = [m.group(0) for m in re.finditer(r"<tr\b.*?(?=<tr\b|</table\s*>|\Z)", seg, re.S | re.I)]
    print(f"\n    列數最多的是表 {mi} ({len(rows)} 列; 原始 HTML 裡切出 {len(trs)} 個 <tr>)")
    print(f"    表格開始標籤前 400 字: {show(html[max(0, a - 400):a], 900)}")
    print(f"    表格開頭 (到第一個 <tr> 之前): {show(seg[:seg.lower().find('<tr')] if '<tr' in seg.lower() else seg[:300], 900)}")
    print(f"    表格結束後 400 字: {show(html[b:b + 400], 900)}")

    heads = [r for r in rows if r and all(c["th"] for c in r)]
    data = [r for r in rows if r and not all(c["th"] for c in r)]
    print(f"\n    表頭列 (整列都是 <th>) {len(heads)} 列, 資料列 {len(data)} 列")
    for r in heads[:4]:
        print("      表頭: " + " | ".join(
            c["text"] + (f" [colspan={c['colspan']}]" if c["colspan"] > 1 else "")
            + (f" [rowspan={c['rowspan']}]" if c["rowspan"] > 1 else "") for c in r))
    width = Counter(len(r) for r in data).most_common(1)[0][0] if data else 0
    print(f"    資料列最常見的欄數: {width}")
    for j in range(width):
        vals = Counter(r[j]["text"] for r in data if len(r) == width)
        top = vals.most_common(8)
        if len(vals) <= 8:
            desc = "  ".join(f"{v!r}×{n}" for v, n in top)
        else:
            lens = sorted(len(v) for v in vals)
            desc = (f"{len(vals)} 種不同的值, 長度 {lens[0]}~{lens[-1]}; 例: "
                    + "  ".join(repr(v) for v, _ in top[:5]))
        print(f"      欄 {j}: {desc}")

    print("\n    原始 HTML — 表頭列與前 5 列:")
    for s in trs[:6]:
        print(f"      {show(s)}")
    print("    原始 HTML — 最後 3 個 <tr>:")
    for s in trs[-3:]:
        print(f"      {show(s)}")
    # 容易讓名稱 / 證券代號對不上、或讓每口股數算錯的幾種列, 各印一個原樣 (0 個也是資訊: 例如這一頁從來不寫「小型」)
    for what, mark in (("寫了「小型」", "小型"), ("簡稱帶星號", "*"), ("KY 股", "KY"), ("ETF", "ETF</td>"),
                       ("每口 100 (小型)", ">100</td>"), ("每口 1,000 (小型 ETF)", ">1,000</td>"),
                       ("上櫃普通股", "是上櫃普通股"), ("上櫃 ETF", "是上櫃ETF")):
        hit = [s for s in trs if mark in s]
        print(f"    {what}的列共 {len(hit)} 個" + (", 第 1 個:" if hit else ""))
        for s in hit[:1]:
            print(f"      {show(s)}")
    for i, tb in enumerate(tables):
        if i != mi and i < len(spans):
            print(f"    表 {i} 的原始 HTML: {show(html[spans[i][0]:spans[i][1]])}")

    # ---- 現行解析器吃不吃得下 ----
    try:
        off = scrape.parse_stock_list(html)
        kinds = Counter(v["shares"] for v in off.values())
        print(f"\n    現行 scrape.parse_stock_list 命中: {len(off)} 檔 "
              f"(每口股數 / 受益權單位: {', '.join(f'{k:,} × {n}' for k, n in sorted(kinds.items()))})")
        print(f"    清單生效日期 (scrape.stock_list_asof): {scrape.stock_list_asof(html) or '(頁面上找不到)'}")
    except Exception as e:
        print(f"\n    現行 scrape.parse_stock_list 解析失敗: {e}   ← 頁面格式與解析器對不上, 依上面的實際格式修改")

    # ---- 5. 整張表 (解析後), 供離線比對 ----
    print(f"\n    表 {mi} 全部資料列 (儲存格以 | 分隔):")
    for r in data:
        print("      " + " | ".join(c["text"] for c in r))

    # ---- 6. 正式路徑: 稽核實際走的共用連線層, 拿到的是不是同一份 ----
    try:
        txt = fetch_stock_list_html()
        same = "與上面完全相同" if txt == html else f"與上面不同 (長度 {len(txt):,} vs {len(html):,})"
        print(f"\n    走 net.request 再抓一次: {len(txt):,} 字, {same}")
    except Exception as e:
        print(f"\n    走 net.request 再抓一次: 失敗 {type(e).__name__}: {e}")
    return 0


def fetch_stock_list_html():
    """期交所官方清單頁的 HTML (走共用連線層; 這一頁要瀏覽器 UA)。"""
    return net.request(scrape.STOCK_LIST, ua=scrape.BROWSER_UA, timeout=40, label="股票期貨標的清單")


def load_rank():
    """最新排行 data/rank.json → (資料日期, {代號: 那一列})。讀不到回 ("", {})。"""
    doc = scrape.load_json(os.path.join(scrape.DATA, "rank.json"), {})
    return doc.get("date", ""), {r["code"]: r for r in doc.get("rows", []) if r.get("code")}


def _off_name(o):
    """官方清單的一列 → 顯示用的名稱。官方的簡稱不分一般 / 小型 (都寫標的證券的簡稱),
    小型要靠每口股數認: 100 股、ETF 1,000 受益權單位。"""
    return ("小型" if o.get("shares") in (100, 1000) else "") + o["short"]


def _wrap(items, width=112, indent="        "):
    """一長串「代號=名稱」折行: 每行大約 width 個半形字寬 (中文字算兩格)。"""
    lines, cur, used = [], [], 0
    for it in items:
        w = sum(2 if ord(ch) > 0x2E7F else 1 for ch in it) + 2
        if cur and used + w > width:
            lines.append(indent + ", ".join(cur))
            cur, used = [], 0
        cur.append(it)
        used += w
    if cur:
        lines.append(indent + ", ".join(cur))
    return lines


def list_report(official, asof, local, rank_date, rank, day_status=""):
    """第 1 段要印的每一行 (只比對, 不連線、不讀檔 — 離線測試直接餵資料)。

    official    scrape.parse_stock_list() 的結果 (拿不到時是空的)    asof  官方清單的生效日期
    local       data/stock_map.json — 歷來抓到過的契約, **含已下市**, 所以「本地有、官方沒有」一定很長
    rank        data/rank.json 的列 {代號: 列} — 最新一天 (rank_date) 實際有大額部位的契約
    day_status  index.json 裡 rank_date 那天「個股期貨」的狀態字串 (看是不是初版)

    真正代表「漏抓」的是「官方有、最新排行沒有」; 「本地有、官方沒有」多半只是已下市, 兩者分開印。"""
    out = [f"[1] 官方標的 {len(official)} 檔 / 本地清單 {len(local)} 檔"]
    if not official:
        return out
    out.append("    官方 = 期交所現行契約" + (f" (清單生效日 {asof})" if asof else "")
               + "; 本地清單 = data/stock_map.json (歷來抓到過的, 含已下市)"
               + (f"; 最新排行 = data/rank.json {rank_date}, {len(rank)} 檔" if rank else ""))

    def names(codes):
        return [f"{c}={_off_name(official[c])}({official[c]['sid']})" for c in codes]

    # 官方有、我們沒有
    only_off = sorted(set(official) - set(local))
    out.append("    官方有、本地清單沒有 (從來沒抓到過 — 新掛牌或漏抓): " + (", ".join(names(only_off)) if only_off else "無"))
    if rank:
        miss = sorted(set(official) - set(rank))
        out.append(f"    官方有、最新排行沒有 ({rank_date} 沒有這檔的大額部位 — 漏抓的訊號): "
                   + (f"{len(miss)} 檔" if miss else "無"))
        out += _wrap(names(miss))
        if miss and "初版" in day_status:
            out.append(f"        ※ {rank_date} 的大額交易人還是初版 (狀態: {day_status}) — "
                       "期交所傍晚才補齊 ETF 期貨等契約, 等補位班次抓到完整版再看")
        if miss and asof and rank_date and asof > rank_date:
            out.append(f"        ※ 官方清單生效日 {asof} 比排行的資料日期新 — 可能是剛掛牌, 等下一次每日抓取再看")
    else:
        out.append("    官方有、最新排行沒有: (讀不到 data/rank.json, 略過)")

    # 我們有、官方沒有: 「還有部位」的 (要看) 與已下市的 (正常, 只是很長) 分開
    def lname(c):
        return f"{c}={(local.get(c) or {}).get('short') or (rank.get(c) or {}).get('name') or c}"
    alive = sorted(set(rank) - set(official))
    if rank:
        out.append("    最新排行有、官方沒有 (還有部位, 官方清單卻沒列 — 剛下市, 或代號被誤收成個股): "
                   + (", ".join(lname(c) for c in alive) if alive else "無"))
    gone = sorted(set(local) - set(official))
    dead = [c for c in gone if c not in rank]
    out.append(f"    本地清單有、官方沒有: {len(gone)} 檔 — 其中已下市 (最新排行也沒有) {len(dead)} 檔"
               + (":" if dead else ""))
    out += _wrap([lname(c) for c in dead])

    # 兩邊都有的: 證券代號 / 每口股數 對不對
    both = sorted(set(official) & set(local))
    diff, blank = [], []
    for c in both:
        mine, theirs = str(local[c].get("sid") or "").strip(), official[c]["sid"]
        if not mine:
            blank.append(f"{c}={_off_name(official[c])}→{theirs}")
        elif mine != theirs:
            diff.append(f"{c}={_off_name(official[c])} 本地 {mine} / 官方 {theirs}")
    out.append(f"    證券代號 ({len(both)} 檔逐一比對) 與官方不同: " + (", ".join(diff) if diff else "無"))
    out.append("    本地清單缺證券代號、官方有 (可照官方補): " + (", ".join(blank) if blank else "無"))

    if rank:
        groups = {}
        for c in sorted(set(official) & set(rank)):
            mine = rank[c].get("shares")
            if mine is not None and mine != official[c]["shares"]:
                groups.setdefault((official[c]["shares"], mine), []).append(f"{c}={_off_name(official[c])}")
        n = sum(len(v) for v in groups.values())
        out.append("    每口股數 (rank.json 的 shares; 金額 / 規模用它算) 與官方不同: " + (f"{n} 檔" if n else "無"))
        for (theirs, mine), items in sorted(groups.items(), reverse=True):
            out.append(f"      官方 {theirs:,} / 本地 {mine:,} — {len(items)} 檔:")
            out += _wrap(items)
    out += rule_report(official, rank)
    return out


def rule_report(official, rank):
    """「每口單位的判斷規則」跟官方清單逐檔比對要印的幾行。

    每日抓取不讀官方清單頁: rank.json 的 shares (以及個股頁、策略追蹤、回測用的每口單位) 是 contracts.lot_size()
    從商品名稱與證券代號推出來的。這裡餵給規則的是**我們自己手上的**名稱與證券代號 —— 最新排行那一列
    (scrape._rank_row 算 shares 用的就是這兩個), 所以連「名稱開頭是不是小型」也一起驗到;
    最新排行沒有的契約 (剛掛牌、還沒抓到) 才退回官方的簡稱與證券代號。

    規則是「名稱那一條 或 證券代號那一條」; 兩條各自單獨用對不對也印出來 ——
    其中一條開始出錯 (只剩另一條撐著) 的時候, 在整條規則出錯之前就看得到。"""
    def lot(etf, mini):
        return ((contracts.ETF_MINI_LOT if mini else contracts.ETF_LOT) if etf
                else (contracts.STOCK_MINI_LOT if mini else contracts.STOCK_LOT))

    wrong, by_name, by_sid, borrowed = {}, [], [], 0
    for c in sorted(official):
        r = rank.get(c) or {}
        if r.get("name"):
            name, sid = str(r["name"]), str(r.get("sid") or "")
        else:
            name, sid, borrowed = _off_name(official[c]) + "期貨", official[c]["sid"], borrowed + 1
        theirs = official[c]["shares"]
        tag = f"{c}={name}({sid or '沒有證券代號'})"
        mine = contracts.lot_size(name, sid)
        if mine != theirs:
            wrong.setdefault((theirs, mine), []).append(tag)
        mini = contracts.is_mini(name)
        if lot(contracts.etf_by_name(name), mini) != theirs:
            by_name.append(tag)
        if lot(contracts.etf_by_sid(sid), mini) != theirs:
            by_sid.append(tag)

    n = sum(len(v) for v in wrong.values())
    out = [f"    每口單位的判斷規則 (contracts.lot_size: 由名稱 / 證券代號推, 每日抓取靠它、不讀這張清單) — "
           f"{len(official)} 檔逐一比對, 與官方不同: " + (f"{n} 檔" if n else "無")]
    for (theirs, mine), items in sorted(wrong.items(), reverse=True):
        out.append(f"      官方 {theirs:,} / 規則 {mine:,} — {len(items)} 檔:")
        out += _wrap(items)
    if n:
        out.append("        ※ 規則認不得的契約規格 → 改 contracts.py 與 stocks.html 的 lotSize() (contracts.py 檔頭有說明), 之後的每日抓取會重建 rank.json")
    for label, items in (("只看名稱 (…ETF期貨)", by_name), ("只看證券代號 (00 開頭)", by_sid)):
        out.append(f"      {label} 會判錯的: " + (f"{len(items)} 檔" if items else "無"))
        out += _wrap(items)
    if borrowed:
        out.append(f"      (其中 {borrowed} 檔最新排行沒有, 用的是官方的簡稱與證券代號)")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None, help="用來檢查 CSV 的日期 YYYY/MM/DD (預設: index.json 最新日)")
    ap.add_argument("--probe-zip", action="store_true",
                    help="只探測每日行情 zip 的欄位格式 (診斷股期日K抓取用)")
    ap.add_argument("--probe-list", action="store_true",
                    help="只探測期交所股票期貨標的清單頁的格式 (診斷第 1 段清單比對用)")
    a = ap.parse_args()

    if a.probe_list:
        return probe_stock_list()

    if a.probe_zip:
        idx = scrape.load_json(os.path.join(scrape.DATA, "index.json"), {})
        ds = sorted(idx.get("dates", []))
        d = a.date or (ds[-1] if ds else "")
        probe_fkline_zip(d)
        probe_futdatadown_all(d)
        probe_daily_all(d)
        return 0

    idx = scrape.load_json(os.path.join(scrape.DATA, "index.json"), {})
    all_dates = sorted(idx.get("dates", []))
    date = a.date or (all_dates[-1] if all_dates else None)
    print(f"===== 資料稽核  (檢查日 {date}) =====\n")

    # ---- 1. 官方標的清單 vs 本地清單 / 最新排行 ----
    local = scrape.load_json(os.path.join(scrape.DATA, "stock_map.json"), {})
    official, asof = {}, ""
    try:
        html = fetch_stock_list_html()
        official = scrape.parse_stock_list(html)
        asof = scrape.stock_list_asof(html)
    except Exception as e:
        print(f"[警告] 無法取得官方清單: {e}")
        print("        連得上卻解析不了 = 頁面格式變了 → python tools/audit.py --probe-list"
              " (workflow: probe_list=yes) 看它現在長什麼樣")
    rank_date, rank = load_rank()
    day_status = str(((idx.get("status_log") or {}).get(rank_date) or {}).get("stocks", ""))
    print("\n".join(list_report(official, asof, local, rank_date, rank, day_status)))

    # ---- 2. CSV 中不屬於個股清單的代碼 ----
    if date:
        try:
            rows = scrape.fetch_taifex_csv("largeFut", date)
            codes = {}
            for r in rows[1:]:
                if len(r) >= 10:
                    codes[r[1]] = r[2]
            # 個股清單 = 官方 (現行) ∪ 本地 (含已下市): 只用官方的話, --date 指定舊日期時
            # 當時還在、現在已下市的個股期貨會被列成「非個股」。
            keys = set(official) | set(local)
            others = {c: n for c, n in codes.items() if c not in keys}
            print(f"\n[2] {date} CSV 共 {len(codes)} 種商品;其中非個股 {len(others)} 種:")
            for c, n in sorted(others.items()):
                print(f"    {c:<5} {n}")
        except Exception as e:
            print(f"\n[2] CSV 檢查失敗: {e}")

    # ---- 3. 每檔歷史涵蓋 ----
    print(f"\n[3] 個股歷史涵蓋 (資料庫共 {len(all_dates)} 個交易日: {all_dates[0] if all_dates else '-'} ~ {all_dates[-1] if all_dates else '-'})")
    full, partial = [], []
    import datastore                                  # 個股部位改存一天一檔, 經 datastore 讀 (新舊兩種存放格式都能讀)
    span = {}                                         # 代號 -> [首筆, 末筆, 筆數]
    for code, recs in datastore.load_kind("stocks", raw=True).items():
        if recs:
            ds = sorted(recs)
            span[code] = [ds[0], ds[-1], len(ds)]
    heads = datastore.heads("stocks")
    for code in sorted(span):
        f, l, k = span[code]
        h = heads.get(code) or {}
        item = (code, h.get("name"), h.get("sid", ""), f, l, k)
        (full if k == len(all_dates) else partial).append(item)

    print(f"    完整 {len(full)} 檔 · 不完整 {len(partial)} 檔\n")
    if partial:
        print("    以下各檔歷史較短 (多為期間內才掛牌 / 曾暫停交易):")
        print(f"    {'代碼':<6}{'名稱':<20}{'證券代號':<10}{'首筆':<12}{'末筆':<12}{'筆數'}")
        for c, n, s, f, l, k in sorted(partial, key=lambda x: x[5]):
            print(f"    {c:<6}{n:<20}{s:<10}{f:<12}{l:<12}{k}")

    # 末筆不是最新交易日 → 可能已下市/停止交易
    if all_dates:
        stale = [p for p in partial if p[4] != all_dates[-1]]
        print(f"\n    其中『末筆不是最新交易日』(可能已下市或當日無資料) 共 {len(stale)} 檔:")
        for c, n, s, f, l, k in sorted(stale, key=lambda x: x[4]):
            print(f"    {c:<6}{n:<20}{s:<10}末筆 {l}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
