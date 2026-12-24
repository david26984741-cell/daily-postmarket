#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每口的股數 / 受益權單位 (scrape.lot_shares) 的離線測試 — 不連線。

    python test_lot_shares.py        (或 pytest)

背景 (2026/12/24): 全站原本只分「名稱開頭是小型 → 100 股, 其餘 → 2,000 股」, 而且這一行在五個地方各寫一次。
期交所官方清單 (scrape.STOCK_LIST 那一頁的「標準型證券股數/受益權單位」欄, 在 GitHub runner 上實測) 是:
    個股期貨 2,000 股、小型個股期貨 100 股、ETF 期貨 10,000 受益權單位、小型 ETF 期貨 1,000。
所以 27 檔 ETF 期貨的金額 / 規模只有實際的 1/5 (小型 ETF 1/10)。現在全站用同一個函式, 由契約名稱判斷。

這裡的名稱與官方單位都是真實資料:
  · 名稱   = 2026/12/23 大額交易人檔的契約名稱 (data/rank.json 的 name)
  · 官方值 = 2026/12/24 清單頁那一欄 (資料稽核 run #13 / #15 印出來的 27 檔)
當天全部 327 檔都用這條規則對過 (不符 0); 這裡收 27 檔 ETF 期貨的全部, 加上幾檔名稱容易誤判的個股。
"""
import os, re, sys, json, shutil, subprocess

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "tools"))
import scrape                                        # noqa: E402
import audit                                         # noqa: E402

# 代號: (契約名稱, 證券代號, 官方的每口股數 / 受益權單位)
REAL = {
    # ---- ETF 期貨 24 檔 (10,000) 與小型 ETF 期貨 3 檔 (1,000): 2026/12/24 官方清單上的全部
    "NY": ("元大台灣50ETF期貨", "0050", 10000),
    "OA": ("富邦上証ETF期貨", "006205", 10000),
    "OB": ("元大上證50ETF期貨", "006206", 10000),
    "OJ": ("國泰中國A50ETF期貨", "00636", 10000),
    "OK": ("富邦深100ETF期貨", "00639", 10000),
    "OO": ("群益深証中小ETF期貨", "00643", 10000),
    "PF": ("元大高股息ETF期貨", "0056", 10000),
    "RI": ("國泰永續高股息ETF期貨", "00878", 10000),
    "RX": ("富邦越南ETF期貨", "00885", 10000),
    "RY": ("群益台ESG低碳50ETF期貨", "00923", 10000),
    "RZ": ("元大美債20年ETF期貨", "00679B", 10000),
    "SG": ("國泰智能電動車ETF期貨", "00893", 10000),
    "SI": ("元大美債1-3ETF期貨", "00719B", 10000),
    "SM": ("群益台灣精選高息ETF期貨", "00919", 10000),
    "SN": ("復華台灣科技優息ETF期貨", "00929", 10000),
    "SQ": ("中信高評級公司債ETF期貨", "00772B", 10000),
    "SR": ("小型元大台灣50ETF期貨", "0050", 1000),
    "SS": ("小型元大高股息ETF期貨", "0056", 1000),
    "SU": ("元大台灣價值高息ETF期貨", "00940", 10000),
    "UJ": ("群益ESG投等債20+ETF期貨", "00937B", 10000),
    "UK": ("國泰20年美債ETF期貨", "00687B", 10000),
    "UR": ("統一FANG+ETF期貨", "00757", 10000),
    "US": ("小型統一FANG+ETF期貨", "00757", 1000),
    "VH": ("富邦科技ETF期貨", "0052", 10000),
    "VW": ("凱基台灣TOP50ETF期貨", "009816", 10000),
    "VX": ("主動統一台股增長ETF期貨", "00981A", 10000),
    "VY": ("主動復華未來50ETF期貨", "00991A", 10000),
    # ---- 個股期貨: 一般 / 小型各幾檔, 挑名稱裡有英文字母、數字、符號, 或長得像基金的
    "CD": ("台積電期貨", "2330", 2000),
    "QF": ("小型台積電期貨", "2330", 100),
    "LX": ("國巨期貨", "2327", 2000),
    "QE": ("小型國巨期貨", "2327", 100),
    "EP": ("亞德客-KY期貨", "1590", 2000),
    "JN": ("TPK-KY期貨", "3673", 2000),
    "UM": ("世芯-KY期貨", "3661", 2000),
    "UO": ("小型世芯-KY期貨", "3661", 100),
    "LR": ("凱基金期貨", "2883", 2000),               # 「基金」兩個字, 但它是金控
    "CA": ("南亞期貨", "1303", 2000),
}


# ----------------------------------------------------------------------------- 規則本身
def test_rule_matches_official_units():
    """27 檔 ETF 期貨全部 + 幾檔個股: 規則算出來的值 = 官方清單的值。"""
    assert sum(1 for v in REAL.values() if v[2] in (10000, 1000)) == 27
    for code, (name, _sid, official) in REAL.items():
        assert scrape.lot_shares(name) == official, f"{code} {name}: 規則 {scrape.lot_shares(name)} / 官方 {official}"


def test_four_kinds():
    assert scrape.LOT_SHARES == {(False, False): 2000, (True, False): 100, (False, True): 10000, (True, True): 1000}
    assert scrape.lot_shares("台積電期貨") == 2000
    assert scrape.lot_shares("小型台積電期貨") == 100
    assert scrape.lot_shares("元大台灣50ETF期貨") == 10000
    assert scrape.lot_shares("小型元大台灣50ETF期貨") == 1000


def test_name_forms():
    """名稱的幾種寫法: stock_map 的 short (沒有「期貨」兩個字)、官方清單的簡稱、大小寫、空的。"""
    assert scrape.lot_shares("元大台灣50ETF") == 10000           # stock_map 的 short / 官方清單的簡稱
    assert scrape.lot_shares("統一FANG+ETF") == 10000
    assert scrape.lot_shares("元大台灣50etf期貨") == 10000        # 大小寫不該影響
    assert scrape.lot_shares("") == 2000 and scrape.lot_shares(None) == 2000
    assert scrape.lot_shares("CD") == 2000                       # _rank_row 找不到名稱時拿代號當名稱
    assert scrape.is_etf_fut("主動復華未來50ETF期貨") and not scrape.is_etf_fut("凱基金期貨")
    assert scrape.is_mini_fut("小型國巨期貨") and not scrape.is_mini_fut("國巨期貨")
    assert not scrape.is_mini_fut("台灣大小型期貨")               # 「小型」要在開頭才算


def test_mini_override():
    """mini= 指定當成小型 / 一般契約來算 (策略追蹤的口數、研究程式把小型折算成本尊的口數)。"""
    assert scrape.lot_shares("元大台灣50ETF期貨", mini=True) == 1000      # 有小型契約的標的, 口數一律用小型算
    assert scrape.lot_shares("台積電期貨", mini=True) == 100
    assert scrape.lot_shares("小型元大台灣50ETF期貨", mini=False) == 10000  # 小型契約的本尊
    assert scrape.lot_shares("小型台積電期貨", mini=False) == 2000
    # 研究程式 (tools/analyze.py) 的折算權重 = 自己的單位 ÷ 本尊的單位
    w = lambda n: scrape.lot_shares(n) / scrape.lot_shares(n, mini=False)
    assert w("小型台積電期貨") == 0.05 and w("小型元大台灣50ETF期貨") == 0.1
    assert w("台積電期貨") == 1.0 and w("元大台灣50ETF期貨") == 1.0


# ----------------------------------------------------------------------------- 用到它的地方
def _doc(code, name, sid):
    row = lambda t, b5, s5, b10, s10, oi: {"month": "999999", "type": t, "top5_buy": b5, "top5_sell": s5,
                                           "top10_buy": b10, "top10_sell": s10, "market_oi": oi}
    return {"code": code, "name": name, "sid": sid, "records": {
        "2026/12/22": [row("0", 10, 4, 20, 9, 100), row("1", 1, 2, 3, 4, 100)],
        "2026/12/23": [row("0", 11, 4, 22, 9, 120), row("1", 1, 2, 3, 4, 120)]}}


def test_rank_row_shares():
    """rank.json 每一列的 shares (rank / screener / strategy 三頁與每日報告的金額都用它) 來自同一條規則。"""
    for code, (name, sid, official) in REAL.items():
        r = scrape._rank_row(_doc(code, name, sid), "2026/12/23", {}, spot={}, fk={})
        assert r["shares"] == official, f"{code} {name}: {r['shares']} / 官方 {official}"
        assert r["mini"] == name.startswith("小型")
        assert (r["main"], r["moi"], r["moi_prev"]) == (13, 120, 100)       # 其餘欄位不受影響
    # 日檔裡沒有名稱時退回 stock_map 的 short (ETF 的 short 一樣帶「ETF」)
    r = scrape._rank_row(dict(_doc("NY", "", "0050")), "2026/12/23", {"NY": {"short": "元大台灣50ETF"}}, spot={}, fk={})
    assert r["shares"] == 10000 and r["name"] == "元大台灣50ETF"


def test_audit_reports_rule_and_file_separately():
    """稽核第 1 段: 「程式的規則」與「rank.json 裡存的值」分開講 —— 規則剛改、rank.json 還沒重產時不會被看成規則有錯。"""
    off = {c: {"short": n[:-2].replace("小型", ""), "sid": sid, "full": "", "shares": sh} for c, (n, sid, sh) in REAL.items()}
    local = {c: {"short": o["short"], "sid": o["sid"], "full": ""} for c, o in off.items()}
    stale = {c: {"code": c, "name": n, "shares": 100 if n.startswith("小型") else 2000} for c, (n, _s, _o) in REAL.items()}
    out = audit.list_report(off, "2026/12/17", local, "2026/12/23", stale, "ok")
    line = lambda head: next(l for l in out if l.strip().startswith(head))
    assert line("每口股數 — 程式的規則").endswith(f"{len(REAL)} 檔逐一比對) 與官方不同: 無")
    assert line("每口股數 — rank.json").endswith("與官方不同: 27 檔")
    assert line("官方 10,000 / 存檔 2,000").endswith("— 24 檔:") and line("官方 1,000 / 存檔 100").endswith("— 3 檔:")
    assert sum("規則本身與官方一致" in l for l in out) == 1
    # rank.json 重產之後: 兩行都是「無」, 提示也不見了
    fresh = {c: dict(r, shares=scrape.lot_shares(r["name"])) for c, r in stale.items()}
    out = audit.list_report(off, "2026/12/17", local, "2026/12/23", fresh, "ok")
    assert sum(l.strip().startswith("每口股數") and l.endswith(": 無") for l in out) == 2
    assert not any("規則本身與官方一致" in l or "存檔 " in l for l in out)


def test_no_hardcoded_unit_left():
    """以前的毛病是「小型 100、其餘 2000」在五個地方各寫一次。用到每口單位的檔案都只能經過 lot_shares / lotShares。"""
    old = [r"100\s+if\s+\w+\s+else\s+2000",          # 100 if mini else 2000
           r"\?\s*100\s*:\s*2000",                   # ?100:2000
           r"0\.05\s+if\s+\w+\s+else"]               # 小型折算成本尊: 0.05 if mini else 1.0
    for rel in ("scrape.py", "stocks.html", "tools/strategy610.py", "tools/analyze.py", "tools/backtest/base.py",
                "tools/report.py", "rank.html", "screener.html", "strategy.html"):
        text = open(os.path.join(BASE, rel), encoding="utf-8").read()
        if rel == "stocks.html":
            text = text.replace(_js_function(), "")  # 規則本身就寫在 lotShares() 裡, 那一處不算
        for pat in old:
            assert not re.search(pat, text), f"{rel} 還有寫死的每口股數: /{pat}/"
    for rel in ("tools/strategy610.py", "tools/analyze.py", "tools/backtest/base.py"):
        assert "scrape.lot_shares(" in open(os.path.join(BASE, rel), encoding="utf-8").read(), rel


# ----------------------------------------------------------------------------- 前端那一份規則
def _js_function():
    """stocks.html 裡的 lotShares() 原始碼 (整個函式)。"""
    html = open(os.path.join(BASE, "stocks.html"), encoding="utf-8").read()
    m = re.search(r"function lotShares\(name\)\{.*?\n\s*\}", html, re.S)
    assert m, "stocks.html 裡找不到 function lotShares(name){…}"
    assert "lotShares(s.name)" in html, "stocks.html 沒有用 lotShares() 算金額"
    return m.group(0)


def _known_names():
    """REAL 的名稱 + (有的話) repo 裡歷來全部契約的名稱。"""
    names = [v[0] for v in REAL.values()] + ["", "小型", "ETF", "小型ETF", "元大台灣50etf期貨", "元大台灣50ETF"]
    meta = os.path.join(scrape.DATA, "days", "stocks", "_meta.json")
    if os.path.exists(meta):
        with open(meta, encoding="utf-8") as f:
            names += [str(v.get("name") or "") for v in json.load(f).values()]
    return sorted(set(names))


def test_js_rule_matches_python():
    """網頁 (stocks.html) 與 Python 是同一條規則: 把每個已知的契約名稱丟給兩邊, 答案要一樣。沒有 node 就只檢查原始碼。"""
    js = _js_function()
    for token in ('startsWith("小型")', 'includes("ETF")', "toUpperCase()", "1000", "10000", "100", "2000"):
        assert token in js, f"lotShares() 裡找不到 {token}"
    node = shutil.which("node")
    if not node:
        print("        (沒有 node: 只檢查了 lotShares() 的原始碼, 沒有實際執行)")
        return
    names = _known_names()
    script = js + "\nconst names=JSON.parse(process.argv[1]);\nconsole.log(JSON.stringify(names.map(lotShares)));\n"
    run = subprocess.run([node, "-e", script, json.dumps(names, ensure_ascii=False)],
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout)
    want = [scrape.lot_shares(n) for n in names]
    bad = [(n, g, w) for n, g, w in zip(names, got, want) if g != w]
    assert not bad, f"網頁與 Python 的每口股數不同: {bad[:5]}"
    assert len(names) >= len(REAL)


# ----------------------------------------------------------------------------- 拿 repo 裡的資料交叉核對
def test_etf_names_agree_with_security_codes():
    """獨立的交叉核對 (不靠名稱): ETF 的證券代號都是「00」開頭。歷來每一個契約 —— 名稱判成 ETF 的, 證券代號要是 00 開頭;
    證券代號是 00 開頭的, 名稱要判成 ETF。哪天期交所掛了一檔名稱裡沒有「ETF」的 ETF 期貨, 這裡 (與資料稽核第 1 段) 會先知道。"""
    for code, (name, sid, _sh) in REAL.items():
        assert scrape.is_etf_fut(name) == sid.startswith("00"), f"{code} {name} {sid}"
    meta = os.path.join(scrape.DATA, "days", "stocks", "_meta.json")
    smap = os.path.join(scrape.DATA, "stock_map.json")
    if not (os.path.exists(meta) and os.path.exists(smap)):
        return
    with open(meta, encoding="utf-8") as f:
        meta = json.load(f)
    with open(smap, encoding="utf-8") as f:
        smap = json.load(f)
    checked = 0
    for code, m in meta.items():
        sid = str(m.get("sid") or (smap.get(code) or {}).get("sid") or "")
        if not sid:
            continue                                  # 已下市、證券代號沒補上的: 沒得對
        checked += 1
        assert scrape.is_etf_fut(m.get("name")) == sid.startswith("00"), f"{code} {m.get('name')} 證券代號 {sid}"
    assert checked > 300


# ----------------------------------------------------------------------------- main
if __name__ == "__main__":
    fails = 0
    tests = [(k, v) for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    for name, fn in tests:
        try:
            fn()
            print(f"PASS  {name}")
        except Exception as e:                       # AssertionError 也算
            fails += 1
            print(f"FAIL  {name}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - fails} / {len(tests)} 通過")
    sys.exit(1 if fails else 0)
