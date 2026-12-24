#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每口單位判斷規則 (contracts.py) 的離線測試 (不連線)。

規則:  小型 = 名稱開頭「小型」;  ETF 期貨 = 名稱去掉「期貨」後以「ETF」結尾, 或證券代號以「00」開頭。
官方的四種每口單位: 個股 2,000 / 小型個股 100 / ETF 10,000 / 小型 ETF 1,000。

正確答案從哪裡來 (都不是拿規則自己的輸出貼回來):
  · test_stock_list.EXPECT —— 期交所清單頁真實 HTML 的 11 列, 每口單位是對著原始 HTML 讀出來的。
  · ETF_FUTS —— 2026/12/24 官方清單上的 27 檔 ETF 期貨。哪 27 檔、各是 10,000 還是 1,000:
    「資料稽核」在 GitHub runner 上拿官方清單跟 rank.json 逐檔比對印出來的 (run #13、#15: 「每口股數 … 與官方不同: 27 檔」
    的兩組名單 —— 官方 10,000 的 24 檔、官方 1,000 的 3 檔); 名稱與證券代號是我們自己資料裡的寫法 (rank.json 2026/12/23)。
  官方清單全部 327 檔的逐檔比對不在這裡 (整張清單沒有進版控) —— 那是「資料稽核」第 1 段每次在真機上做的事
  (tools/audit.rule_report; 它要印的內容的測試在 test_stock_list.py)。

另外兩件事也在這裡看:
  · 用到每口單位的地方都接到這條規則了沒 (scrape._rank_row 寫進 rank.json 的 shares、策略追蹤、回測、分析)。
  · stocks.html 裡同一條規則的 JavaScript 版 (lotSize) 跟 Python 版逐檔比對 —— 要有 node; 沒有就略過並講明。

執行:  pytest -v test_contracts.py      或      python test_contracts.py
"""
import os, re, sys, json, shutil, subprocess

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "tools"))
import contracts
import test_stock_list as tsl

# (期貨代號, 我們資料裡的商品名稱, 證券代號, 官方每口受益權單位) —— 2026/12/24 官方清單上全部的 ETF 期貨
ETF_FUTS = [
    ("NY", "元大台灣50ETF期貨", "0050", 10000),
    ("OA", "富邦上証ETF期貨", "006205", 10000),
    ("OB", "元大上證50ETF期貨", "006206", 10000),
    ("OJ", "國泰中國A50ETF期貨", "00636", 10000),
    ("OK", "富邦深100ETF期貨", "00639", 10000),
    ("OO", "群益深証中小ETF期貨", "00643", 10000),
    ("PF", "元大高股息ETF期貨", "0056", 10000),
    ("RI", "國泰永續高股息ETF期貨", "00878", 10000),
    ("RX", "富邦越南ETF期貨", "00885", 10000),
    ("RY", "群益台ESG低碳50ETF期貨", "00923", 10000),
    ("RZ", "元大美債20年ETF期貨", "00679B", 10000),
    ("SG", "國泰智能電動車ETF期貨", "00893", 10000),
    ("SI", "元大美債1-3ETF期貨", "00719B", 10000),
    ("SM", "群益台灣精選高息ETF期貨", "00919", 10000),
    ("SN", "復華台灣科技優息ETF期貨", "00929", 10000),
    ("SQ", "中信高評級公司債ETF期貨", "00772B", 10000),
    ("SU", "元大台灣價值高息ETF期貨", "00940", 10000),
    ("UJ", "群益ESG投等債20+ETF期貨", "00937B", 10000),
    ("UK", "國泰20年美債ETF期貨", "00687B", 10000),
    ("UR", "統一FANG+ETF期貨", "00757", 10000),
    ("VH", "富邦科技ETF期貨", "0052", 10000),
    ("VW", "凱基台灣TOP50ETF期貨", "009816", 10000),
    ("VX", "主動統一台股增長ETF期貨", "00981A", 10000),
    ("VY", "主動復華未來50ETF期貨", "00991A", 10000),
    ("SR", "小型元大台灣50ETF期貨", "0050", 1000),
    ("SS", "小型元大高股息ETF期貨", "0056", 1000),
    ("US", "小型統一FANG+ETF期貨", "00757", 1000),
]

# 個股期貨: 名稱裡有英文字、數字、連字號、星號的幾種寫法 (都不能被當成 ETF 期貨)
STOCK_FUTS = [
    ("台積電期貨", "2330", 2000), ("小型台積電期貨", "2330", 100),
    ("南亞期貨", "1303", 2000), ("亞德客-KY期貨", "1590", 2000), ("國巨期貨", "2327", 2000),
    ("小型國巨期貨", "2327", 100), ("精華期貨", "1565", 2000), ("F-TPK期貨", "3673", 2000),
    ("台灣50成分股期貨", "9999", 2000),          # 自編: 名稱裡有「50」但不是 ETF
    ("ETF概念股期貨", "8888", 2000),             # 自編: 「ETF」在開頭不在結尾
    ("智通期貨", "8932", 2000), ("世界先進期貨", "5347", 2000), ("小型大立光期貨", "3008", 100),
]


def test_four_lot_sizes():
    assert (contracts.STOCK_LOT, contracts.STOCK_MINI_LOT, contracts.ETF_LOT, contracts.ETF_MINI_LOT) \
        == (2000, 100, 10000, 1000)
    assert set(contracts.LOT_SIZES) == {2000, 100, 10000, 1000}


def test_official_page_rows():
    """期交所清單頁真實 HTML 的 11 列: 每口單位是對著原始 HTML 讀出來的 (test_stock_list.EXPECT)。
    官方的簡稱不分一般 / 小型 —— 我們資料裡的名稱是「小型X期貨」, 這裡照那個寫法組回去。"""
    seen = set()
    for code, o in tsl.EXPECT.items():
        small = o["shares"] in (100, 1000)
        name = ("小型" if small else "") + o["short"] + "期貨"
        assert contracts.lot_size(name, o["sid"]) == o["shares"], (code, name)
        assert contracts.lot_size(name, "") == o["shares"], (code, name, "只看名稱")
        assert contracts.lot_size(o["short"], o["sid"], mini=small) == o["shares"], (code, "官方簡稱")
        seen.add(o["shares"])
    assert seen == {2000, 100, 10000, 1000}            # 四種規格這 11 列都有


def test_etf_futures_on_official_list():
    assert len(ETF_FUTS) == 27 and len({c for c, *_ in ETF_FUTS}) == 27
    assert sum(u == 10000 for *_, u in ETF_FUTS) == 24 and sum(u == 1000 for *_, u in ETF_FUTS) == 3
    for code, name, sid, unit in ETF_FUTS:
        assert contracts.lot_size(name, sid) == unit, (code, name, sid)
        assert contracts.etf_by_name(name) and contracts.etf_by_sid(sid), (code, "兩條規則都要認得")
        assert contracts.is_mini(name) == (unit == 1000), code


def test_each_rule_alone_is_enough():
    """兩條規則任一成立就算: 證券代號還沒反查到 (空的) 靠名稱; 名稱少了 ETF 尾綴靠證券代號。"""
    for code, name, sid, unit in ETF_FUTS:
        assert contracts.lot_size(name, "") == unit, (code, "沒有證券代號")
        assert contracts.lot_size(name, None) == unit, (code, "證券代號是 None")
        bare = name.replace("ETF期貨", "期貨")
        assert not contracts.etf_by_name(bare)
        assert contracts.lot_size(bare, sid) == unit, (code, "名稱沒有 ETF 尾綴")
    # 已下市的 OC「FH滬深ETF期貨」在我們的資料裡沒有證券代號 (實測) —— 只有名稱那一條認得
    assert contracts.lot_size("FH滬深ETF期貨", "") == 10000
    assert contracts.lot_size("元大寶滬深ETF期貨", "0061") == 10000


def test_stock_futures_are_not_etf():
    for name, sid, unit in STOCK_FUTS:
        assert not contracts.is_etf_fut(name, sid), name
        assert contracts.lot_size(name, sid) == unit, name
        assert contracts.lot_size(name, "") == unit, name
    # 名稱與證券代號都沒有: 當成一般個股期貨 (沒有更好的猜法; 稽核會列出對不上官方的)
    assert contracts.lot_size("", "") == 2000 and contracts.lot_size(None, None) == 2000


def test_name_spellings():
    """有沒有「期貨」尾綴、前後空白、星號、大小寫: 都要認得。"""
    for name in ("元大台灣50ETF期貨", "元大台灣50ETF", " 元大台灣50ETF期貨 ", "元大台灣50ETF*", "元大台灣50etf期貨"):
        assert contracts.etf_by_name(name), repr(name)
        assert contracts.lot_size(name) == 10000, repr(name)
    assert contracts.lot_size("小型元大台灣50ETF") == 1000 and contracts.lot_size(" 小型元大台灣50ETF期貨") == 1000
    assert contracts.is_mini("小型台積電期貨") and not contracts.is_mini("台積電期貨") and not contracts.is_mini(None)
    assert not contracts.is_mini("大小型期貨")                       # 「小型」要在開頭
    # 證券代號: 只認「00」開頭 (0050、006208、00679B、00981A); 數字型別也不能出錯
    for sid in ("0050", "0056", "006208", "00679B", "00981A", " 00878"):
        assert contracts.etf_by_sid(sid), sid
    for sid in ("2330", "1303", "5347", "8932", "9105", "020000", "", None, 2330, 50):
        assert not contracts.etf_by_sid(sid), repr(sid)


def test_mini_override():
    """mini= 指定規格 (策略追蹤「有小型契約的標的一律用小型算」、分析把小型換算成本尊的口數)。"""
    assert contracts.lot_size("台積電期貨", "2330", mini=True) == 100
    assert contracts.lot_size("小型台積電期貨", "2330", mini=False) == 2000
    assert contracts.lot_size("元大台灣50ETF期貨", "0050", mini=True) == 1000
    assert contracts.lot_size("小型元大台灣50ETF期貨", "0050", mini=False) == 10000
    # 小型相當於幾口本尊: 個股 100/2000 = 0.05, ETF 1000/10000 = 0.1
    assert contracts.lot_size("小型台積電期貨", "2330") / contracts.lot_size("小型台積電期貨", "2330", mini=False) == 0.05
    assert contracts.lot_size("小型元大台灣50ETF期貨", "0050") / contracts.lot_size("小型元大台灣50ETF期貨", "0050", mini=False) == 0.1


def _known_contracts():
    """repo 裡現有資料認得的每一個契約 → {代號: (名稱, 證券代號)}。資料不在 (例如 sparse checkout) 就回空的。"""
    out = {}
    try:
        with open(os.path.join(BASE, "data", "stock_map.json"), encoding="utf-8") as f:
            for c, v in json.load(f).items():
                out[c] = (str(v.get("short") or ""), str(v.get("sid") or ""))
    except (OSError, ValueError):
        pass
    try:
        import datastore
        for c, m in datastore.meta("stocks").items():
            out[c] = (str(m.get("name") or ""), str(m.get("sid") or (out.get(c) or ("", ""))[1]))
    except Exception:
        pass
    try:
        with open(os.path.join(BASE, "data", "rank.json"), encoding="utf-8") as f:
            for r in json.load(f).get("rows", []):
                out[r["code"]] = (str(r.get("name") or ""), str(r.get("sid") or ""))
    except (OSError, ValueError):
        pass
    return out


def test_repo_data_is_consistent_with_rule():
    """拿 repo 現有的每一個契約 (含已下市) 過一遍: 兩條規則不能互相矛盾, 27 檔 ETF 期貨的名稱 / 代號沒有變。
    (資料每天在變, 所以這裡不檢查檔數; 這個測試失敗 = 有契約的名稱或證券代號出現規則沒想過的寫法, 值得看一眼。)"""
    known = _known_contracts()
    if not known:
        return
    for code, (name, sid) in sorted(known.items()):
        assert contracts.lot_size(name, sid) in contracts.LOT_SIZES
        if name and sid:
            assert contracts.etf_by_name(name) == contracts.etf_by_sid(sid), \
                f"{code} {name} ({sid}): 名稱那一條與證券代號那一條的判斷不一樣"
    for code, name, sid, unit in ETF_FUTS:
        if code in known:
            assert contracts.lot_size(*known[code]) == unit, (code, known[code])


# ----------------------------------------------------------------------------- 用到規則的地方
def test_rank_row_writes_official_lot_size():
    """scrape._rank_row 寫進 rank.json 的 shares (rank / screener / strategy 頁與報告算金額用的那一欄)。"""
    import scrape
    day, prev = "2026/12/23", "2026/12/22"
    rec = [{"month": "999999", "type": "0", "top5_buy": 10, "top5_sell": 4, "top10_buy": 20, "top10_sell": 9, "market_oi": 100},
           {"month": "999999", "type": "1", "top5_buy": 3, "top5_sell": 1, "top10_buy": 6, "top10_sell": 2, "market_oi": 100}]
    smap = {"OC": {"short": "FH滬深ETF", "sid": "", "full": ""}, "ZZ": {"short": "小型測試ETF", "sid": "00999", "full": ""}}
    for code, name, sid, want, mini in (
            ("CD", "台積電期貨", "2330", 2000, False), ("QF", "小型台積電期貨", "2330", 100, True),
            ("NY", "元大台灣50ETF期貨", "0050", 10000, False), ("SR", "小型元大台灣50ETF期貨", "0050", 1000, True),
            ("OC", "FH滬深ETF期貨", "", 10000, False),          # 沒有證券代號: 靠名稱
            ("NY", "元大台灣50期貨", "0050", 10000, False),     # 名稱沒有 ETF 尾綴: 靠證券代號 (證券代號要有傳給規則)
            ("SR", "小型元大台灣50期貨", "0050", 1000, True),
            ("ZZ", "", "", 1000, True)):                        # 資料裡沒有名稱與代號: 退回 stock_map 的 short / sid
        doc = {"code": code, "name": name, "sid": sid, "records": {prev: rec, day: rec}}
        row = scrape._rank_row(doc, day, smap, spot={}, fk={})
        assert row["shares"] == want and row["mini"] is mini, (code, row["shares"], row["mini"])
        assert row["moi"] == 100 and row["main"] == 11 and row["inst"] == 4        # 其餘欄位照舊


def test_every_user_goes_through_the_rule():
    """算金額 / 規模的每一處都要呼叫 contracts.lot_size (stocks.html 是同一條規則的 JS 版), 不能再各寫各的 2000 / 100。"""
    def src(*parts):
        with open(os.path.join(BASE, *parts), encoding="utf-8") as f:
            return f.read()
    for parts in (("scrape.py",), ("tools", "strategy610.py"), ("tools", "backtest", "base.py"), ("tools", "analyze.py")):
        text = src(*parts)
        assert "import contracts" in text and "contracts.lot_size(" in text, parts
        for old in ("100 if mini else 2000", '.startswith("小型") else 2000', "0.05 if mini else 1.0", "(100 if um else 2000)"):
            assert old not in text, (parts, old)
    html = src("stocks.html")
    assert "shares=lotSize(" in html and '.startsWith("小型")?100:2000' not in html


def _js_rule():
    """stocks.html 裡 /*lotSize:begin*/ … /*lotSize:end*/ 之間的原始碼。"""
    with open(os.path.join(BASE, "stocks.html"), encoding="utf-8") as f:
        m = re.search(r"/\*lotSize:begin\*/(.*?)/\*lotSize:end\*/", f.read(), re.S)
    assert m, "stocks.html 裡找不到 /*lotSize:begin*/ … /*lotSize:end*/"
    return m.group(1)


def test_js_rule_matches_python():
    """個股頁 (stocks.html) 自己算每口單位, 用的是同一條規則的 JavaScript 版 —— 拿真的 JS 跑一遍, 跟 Python 版逐檔比對。"""
    js = _js_rule()
    assert "function lotSize(name, sid)" in js
    cases = [[name, sid] for _, name, sid, _ in ETF_FUTS] + [[name, sid] for name, sid, _ in STOCK_FUTS]
    cases += [[name, ""] for _, name, _, _ in ETF_FUTS]                       # 沒有證券代號
    cases += [[name.replace("ETF期貨", "期貨"), sid] for _, name, sid, _ in ETF_FUTS]     # 名稱沒有 ETF 尾綴
    cases += [list(v) for v in _known_contracts().values()]                   # repo 裡現有的每一個契約 (含已下市)
    cases += [["", ""], [None, None], ["元大台灣50ETF", "0050"], [" 元大台灣50ETF期貨 ", " 0050 "], ["元大台灣50ETF*", ""],
              ["元大台灣50etf期貨", ""], ["小型元大台灣50ETF", ""], ["大小型期貨", "1234"], ["ETF概念股期貨", "8888"],
              ["台積電期貨", 2330], ["測試期貨", 50], ["測試期貨", "020000"], ["期貨", ""], ["小型", ""], ["ETF", ""]]
    node = shutil.which("node")
    if not node:
        print("        (略過: 這台機器沒有 node, 沒辦法執行 stocks.html 的 lotSize —— 在有 node 的地方再跑一次)")
        return
    prog = js + ";const cs=JSON.parse(require('fs').readFileSync(0,'utf8'));" \
                "process.stdout.write(JSON.stringify(cs.map(c=>lotSize(c[0],c[1]))));"
    out = subprocess.run([node, "-e", prog], input=json.dumps(cases), capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert len(got) == len(cases)
    for (name, sid), js_lot in zip(cases, got):
        assert js_lot == contracts.lot_size(name, sid), f"{name!r} / {sid!r}: JS {js_lot}, Python {contracts.lot_size(name, sid)}"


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
