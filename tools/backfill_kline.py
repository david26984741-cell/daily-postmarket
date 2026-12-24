#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
回補個股現貨日K — 只抓股價 (上市 MI_INDEX + 上櫃 dailyQuotes), 不動大額交易人資料。

用法:
    python tools/backfill_kline.py --start 2017/07/10 --end 2025/07/08 --sleep 1.0

行為:
  - 只抓 stock_map.json 中有證券代號的標的 (股期對應之現股)
  - 逐日抓取全市場行情 (每日僅 2 個請求, 上市與上櫃同時送出); 每 40 個交易日落盤一次
  - 自動略過週日與無行情日; 同日重跑僅覆蓋當日 (同一天其他代號原樣保留)
  - 週六只在「期交所那天有開盤」(補行交易日, 依已有的股期日K日期判斷) 時才問

⚠ 上市與上櫃有一邊沒拿到時 (連線失敗) 仍會寫入拿到的那一邊 — 寫入是逐代號覆蓋, 不會弄丟既有資料 —
  但那一天會列在最後的「不完整」清單, 並以 exit code 2 結束 (workflow 顯示失敗, 資料仍會 commit)。
  舊版在這種情況下不吭聲, 2017~2026 因此留下 112 天「只有上櫃 50 檔」的破洞。
  補洞請用: python tools/repair.py kline --fix
"""
import os, sys, time, argparse, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import scrape
import datastore


def daterange(a, b):
    d = datetime.datetime.strptime(a, "%Y/%m/%d").date()
    e = datetime.datetime.strptime(b, "%Y/%m/%d").date()
    if e < d:
        raise SystemExit("結束日期不可早於起始日期")
    while d <= e:
        yield d.strftime("%Y/%m/%d")
        d += datetime.timedelta(days=1)


def fetch_day(d, sids, book):
    """抓一天、寫進 book。回傳 (寫入檔數, {"上市": 狀態, "上櫃": 狀態})。"""
    kmap, state = scrape.fetch_quotes(d.replace("/", ""))
    n = 0
    for sid in sids:
        if sid in kmap:
            book.put("kline", d, sid, kmap[sid]); n += 1
    return n, state


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--sleep", type=float, default=1.0)
    a = ap.parse_args()

    stock_map = scrape.load_json(os.path.join(scrape.DATA, "stock_map.json"), {})
    sids = sorted({v.get("sid") for v in stock_map.values() if v.get("sid")})
    print(f"標的數 (有證券代號): {len(sids)}")
    book = datastore.Book()
    fut_days = set(datastore.dates("fkline"))       # 期交所有開盤的日子 (判斷補行交易的週六)

    days, empty, partial = 0, 0, []
    for d in daterange(a.start, a.end):
        wd = datetime.datetime.strptime(d, "%Y/%m/%d").date().weekday()
        if wd == 6 or (wd == 5 and d not in fut_days):
            continue
        n, state = fetch_day(d, sids, book)
        bad = [k for k, v in state.items() if v != "ok"]
        if not n:
            if any(v == "error" for v in state.values()):
                partial.append((d, state))
                print(f"[失敗] {d} 連線失敗 {state}")
            else:
                empty += 1
                print(f"[略過] {d} 無行情(可能休市)")
            time.sleep(a.sleep); continue
        days += 1
        if bad:
            partial.append((d, state))
        print(f"{d} 日K {n} 檔" + (f"  ⚠ 不完整: {state}" if bad else ""), flush=True)
        if days % 40 == 0:      # 定期落盤: 逾時/中斷最多只損失最後一批
            book.flush()
            print(f"[寫檔] 已處理 {days} 個交易日, 落盤完成", flush=True)
        time.sleep(a.sleep)

    book.flush()
    print(f"完成: {days} 個交易日, 略過 {empty} 天")
    if partial:
        print(f"⚠ 不完整 {len(partial)} 天 (上市或上櫃沒拿到) — 請重跑這些日期, 或用 tools/repair.py kline --fix:")
        for d, st in partial:
            print(f"   {d}  {st}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
