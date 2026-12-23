#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回補股票期貨近月日K (資料經 datastore 寫入 data/days/fkline/, 一天一檔)。
futDataDown 需逐檔(代號+F)逐月查詢; 依 stock_map.json 全部代號跑。
同一檔的各個月份同時查 (同時幾個由 net 的期交所車道決定, 預設 4)。
用法: python tools/backfill_fkline.py --start 2024/01/01 --end 2026/07/17 [--sleep 0.3] [--codes CD,QF]

大量歷史回補建議改用 tools/backfill_fvol.py --redo (一天一次請求拿全市場), 這支適合補個別檔案。
"""
import os, sys, time, datetime, argparse
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import scrape
import datastore


def month_ranges(start, end):
    cur = start.replace(day=1)
    while cur <= end:
        nxt = (cur.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
        yield max(cur, start), min(end, nxt - datetime.timedelta(days=1))
        cur = nxt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--sleep", type=float, default=0.3)
    ap.add_argument("--codes", default="", help="逗號分隔, 留空=全部")
    args = ap.parse_args()
    s = datetime.datetime.strptime(args.start, "%Y/%m/%d").date()
    e = datetime.datetime.strptime(args.end, "%Y/%m/%d").date()

    smap = scrape.load_json(os.path.join(scrape.DATA, "stock_map.json"), {})
    codes = [c.strip().upper() for c in args.codes.split(",") if c.strip()] or sorted(smap.keys())
    months = list(month_ranges(s, e))
    scrape.log(f"回補股期日K: {len(codes)} 檔 × {len(months)} 個月")
    book = datastore.Book()
    fails = 0

    def one(code, a, b):
        time.sleep(args.sleep)
        return scrape.fetch_fkline_range(code, a.strftime("%Y/%m/%d"), b.strftime("%Y/%m/%d"))

    with ThreadPoolExecutor(max_workers=4) as ex:
        for ci, code in enumerate(codes, 1):
            futs = [(a, b, ex.submit(one, code, a, b)) for a, b in months]
            n = 0
            for a, b, fut in futs:
                try:
                    for d, bar in fut.result().items():
                        book.put_fkline(d, code, bar); n += 1
                except Exception as exn:
                    fails += 1
                    scrape.log(f"  {code} {a}~{b}: 失敗 {exn}")
            if ci % 20 == 0:        # 定期落盤: 逾時/中斷最多只損失最後一批
                book.flush()
            scrape.log(f"[{ci}/{len(codes)}] {code}: 取得 {n} 日")
    book.flush()
    scrape.log("完成" + (f" (有 {fails} 個 檔×月 查詢失敗, 見上方)" if fails else ""))
    return 2 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
