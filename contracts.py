#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
契約規格: 一口股票期貨 = 幾股 (ETF 期貨 = 幾個受益權單位)。
全站把口數換算成「金額 / 規模」時乘的那個數字, 一律由這裡的 lot_size() 決定。

期交所官方清單 (https://www.taifex.com.tw/cht/2/stockLists 的「標準型證券股數/受益權單位」欄) 有四種
(2026/12/24 實測, 327 檔):

    個股期貨        2,000 股          (250 檔)        小型個股期貨      100 股            (50 檔)
    ETF 期貨       10,000 受益權單位   (24 檔)         小型 ETF 期貨   1,000 受益權單位    (3 檔)

2026/12/24 以前全站只分「小型 100 / 其餘 2,000」, 27 檔 ETF 期貨的金額因此只有官方算法的 1/5 (小型 1/10)。

為什麼不直接讀官方清單: 每日抓取不該為了這件事多依賴一個網頁 (多一個來源就多一個會壞的地方),
而且已下市的契約不在那張清單上, 歷史資料與回測卻要用到。所以用兩條「從既有資料就能判斷」的規則:

    小型       商品名稱開頭是「小型」                       (名稱來自期交所大額交易人 CSV, 例「小型元大台灣50ETF期貨」)
    ETF 期貨   商品名稱去掉「期貨」之後以「ETF」結尾,
               或 標的證券代號以「00」開頭                  (兩條任一成立就算)

兩條一起用的理由: 名稱一定有 (跟著部位資料來), 證券代號要另外反查 —— 新掛牌頭一兩天、已下市的契約可能是空的
(例: 已下市的 OC「FH滬深ETF期貨」沒有證券代號, 只有名稱那一條認得出來)。
反過來, 名稱哪天換了寫法, 還有證券代號那一條 (台股 ETF 的代號都以 00 開頭: 0050、006208、00679B、00981A;
上市櫃普通股的代號沒有 00 開頭的)。

誰在用:
  · scrape._rank_row           → data/rank.json 每一列的 shares (rank / screener / strategy 頁與 tools/report.py 讀這一欄)
  · stocks.html 的 lotSize()   → 同一條規則的 JavaScript 版 (個股頁自己算, 不讀 rank.json)。**兩邊要一起改**
  · tools/strategy610.py       → 策略追蹤的池子規模、口數與名目
  · tools/backtest/base.py     → 因子回測的股期規模
  · tools/analyze.py           → 小型契約換算成本尊的口數 (個股 0.05 口、ETF 期貨 0.1 口)

驗證:
  · 真機: 「資料稽核」workflow 第 1 段每次都會拿這條規則跟官方清單逐檔比對 (tools/audit.py 的 rule_report),
    印「每口單位的判斷規則 … 與官方不同: 無 / N 檔」(2026/12/24 run #20: 327 檔, 無)。
    **期交所推出新的契約規格 (例如別種單位的 ETF 期貨、「微型」個股期貨) 時規則不會自己知道** ——
    那一行會列出對不上的契約, 屆時改這個檔與 stocks.html 的 lotSize()。
  · 離線: test_contracts.py (python test_contracts.py) —— 含「這個檔 vs stocks.html 的 JavaScript 版」逐檔比對 (要有 node)。
"""

STOCK_LOT = 2000          # 個股期貨: 每口 2,000 股
STOCK_MINI_LOT = 100      # 小型個股期貨: 每口 100 股
ETF_LOT = 10000           # ETF 期貨: 每口 10,000 受益權單位
ETF_MINI_LOT = 1000       # 小型 ETF 期貨: 每口 1,000 受益權單位

LOT_SIZES = (STOCK_LOT, STOCK_MINI_LOT, ETF_LOT, ETF_MINI_LOT)


def is_mini(name):
    """小型契約 = 商品名稱開頭是「小型」。"""
    return str(name or "").strip().startswith("小型")


def etf_by_name(name):
    """只看名稱: 去掉尾綴「期貨」(與可能的星號) 之後以「ETF」結尾。"""
    b = str(name or "").strip()
    if b.endswith("期貨"):
        b = b[:-2]
    return b.rstrip("*＊ ").upper().endswith("ETF")


def etf_by_sid(sid):
    """只看標的證券代號: 以「00」開頭 (0050、006208、00679B …)。"""
    return str(sid or "").strip().startswith("00")


def is_etf_fut(name, sid=""):
    """是不是 ETF 期貨: 名稱那一條或證券代號那一條, 任一成立就算。"""
    return etf_by_name(name) or etf_by_sid(sid)


def lot_size(name, sid="", mini=None):
    """一口是幾股 / 幾個受益權單位。

    name  商品名稱 (「台積電期貨」「小型元大台灣50ETF期貨」; 有沒有「期貨」尾綴都可以)
    sid   標的證券代號 (可以是空的)
    mini  不給 = 由名稱判斷; 給 True / False = 指定用小型 / 一般契約的規格
          (策略追蹤算口數時「有小型契約的標的一律用小型算」, 分析把小型換算成本尊的口數, 都用得到)"""
    if mini is None:
        mini = is_mini(name)
    if is_etf_fut(name, sid):
        return ETF_MINI_LOT if mini else ETF_LOT
    return STOCK_MINI_LOT if mini else STOCK_LOT
