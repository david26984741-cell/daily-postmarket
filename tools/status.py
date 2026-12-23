#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""daily.yml 的「今天還需要跑嗎?」判斷 —— 給每小時的補位班次用, 不連網、只讀 repo 內檔案。

為什麼需要 (2026/11/10):GitHub 的排程是「盡力而為」, 11/09 15:35、21:35 兩個班次都沒有準時觸發,
晚了 4~15 小時才來;11/10 的 15:35 班次到 23 點都沒出現。只靠兩個固定班次, 運氣不好整天沒資料、沒信。
所以在 15:35~23:35 之間每小時多排一個補位班次, 但資料已經齊全就直接結束 (不抓、不 commit、不部署),
不會因為班次變多而重複抓取或重複寄信。

目標日期規則與 scrape.py 相同:台北 14:00 前觸發 → 前一個平日 (排程被延遲跨過午夜時)。
輸出 (GITHUB_OUTPUT 格式):
  target=YYYY/MM/DD
  done=true|false     true = 非交易日, 或該日資料已齊全 → 補位班次可以略過
                      (齊全 = 信件會標「⚠缺」的項目都有了, 而且 scrape 沒有留下「待重抓」標記)
  reason=...
"""
import os, sys, json

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "tools"))

import scrape            # noqa: E402  (只用 now_taipei / is_trading_day, 不會連網)
import report            # noqa: E402  (data_gaps: 與信件標題「⚠缺」同一套判斷)


def target_date():
    return scrape.target_date(quiet=True)


def main():
    t = target_date()
    ok, why = scrape.is_trading_day(t)
    if not ok:
        done, reason = True, f"{t} 非交易日 ({why})"
    else:
        try:
            rk = json.load(open(os.path.join(scrape.DATA, "rank.json"), encoding="utf-8"))
            have = rk.get("date", "")
        except Exception:
            have = ""
        if have != t:
            done, reason = False, f"資料日期 {have or '無'} ≠ {t}"
        else:
            gaps = report.data_gaps()
            # scrape.run 在「這次沒抓齊、晚點再抓會更完整」時, 會在當日狀態留下 retry
            # (期交所大額交易人還是初版、上市或上櫃行情沒拿到、股期日K沒拿到…)
            try:
                idx = json.load(open(os.path.join(scrape.DATA, "index.json"), encoding="utf-8"))
                retry = ((idx.get("status_log") or {}).get(t) or {}).get("retry", "")
            except Exception:
                retry = ""
            done = not gaps and not retry
            if done:
                reason = f"{t} 資料齊全"
            else:
                reason = f"{t} " + "; ".join(x for x in (
                    ("仍缺: " + "、".join(gaps)) if gaps else "",
                    ("待重抓: " + retry) if retry else "") if x)
    print(f"target={t}")
    print(f"done={'true' if done else 'false'}")
    print(f"reason={reason}")


if __name__ == "__main__":
    main()
