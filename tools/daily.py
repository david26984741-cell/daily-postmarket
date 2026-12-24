#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日排程入口 (daily.yml) — 主抓取 scrape.run 與盤後快報 flash.collect「同時」進行。

舊流程是三個步驟排隊: scrape.py (約 220 秒, 其中 190 秒在等櫃買中心逾時) → 策略追蹤 (20 秒) →
快報 (31 秒)。現在:
  · 兩邊所有對外請求一開始就全部送出, 同一網站的限流交給 net.py 的車道;
  · 兩邊都會用到的回應 (證交所三大法人、全市場行情、期交所全部契約行情) 只連線一次;
  · 策略追蹤改在部署時產生 (tools/build_site.py), 不佔用抓取時間。
平常日整支約 8~10 秒。

快報只有在主抓取「確認當天有資料」之後才寫入 — 臨時休市 (颱風假) 那天不能在 flash.json 留下空的日期。
主抓取與快報互不拖累: 任何一邊出例外, 另一邊照樣完成並寫入自己的檔案。

回頭補前幾天 (catch_up): 抓今天之前, 先看最近 LOOKBACK 個交易日有沒有「整天沒抓到」或「沒抓齊」的日子,
有就用同一條抓取流程 (scrape.run) 補抓 — 等於自動替你做「Run workflow 指定日期」。
為什麼需要: 破洞一旦過了當天就沒有人會回頭補 (2026/12 盤點出 129 天, 都是這樣留下來的);
GitHub 排程整天沒來 (2026/07/09)、來源當天一直連不上, 以前都要人發現了手動補。
只在例行執行 (沒有指定 --date) 時做; 更久以前的破洞用 tools/repair.py。

用法:
    python tools/daily.py                     # 今天 (台北 14:00 前執行 → 前一個平日)
    python tools/daily.py --date 2026/12/23   # 指定日期
    python tools/daily.py --no-retry          # 期交所還沒公布時不等
"""
import os, sys, time, json, argparse, datetime, threading, traceback

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "tools"))

import net            # noqa: E402
import datastore      # noqa: E402
import scrape         # noqa: E402
import flash          # noqa: E402


def _step_summary(text):
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        try:
            with open(p, "a", encoding="utf-8") as f:
                f.write(text + "\n")
        except OSError:
            pass


LOOKBACK = 10        # 回頭看幾個交易日
CATCHUP_MAX = 3      # 一次執行最多重抓幾天 (其餘留給下一班; 一天約 2~20 秒, 櫃買卡住時約 95 秒)
CATCHUP_BUDGET = 240 # 回頭補已經花了這麼多秒就不再開始新的一天 (今天的抓取排在它後面)
_BAD = ("資料未更新", "partial", "no-data", "error")


def _lacking(st):
    """一天的狀態裡還沒抓齊的項目 (狀態不是 ok 的, 加上 scrape 留下的 retry 標記)。"""
    bad = [k for k, v in (st or {}).items() if k != "retry" and str(v).startswith(_BAD)]
    return bad + [x for x in str((st or {}).get("retry") or "").split(",") if x and x not in bad]


def pending_days(D):
    """D 之前最近 LOOKBACK 個交易日裡還沒抓齊的日子 → [(日期, 原因)], 由新到舊。只讀、不連線。

      整天沒有資料   那天的排程完全沒跑到 (或是 holidays.txt 沒列到的休市日 — catch_up 會先問期交所)
      未抓齊: 項目   當天最後一班還是有東西沒拿到 (初版、上市或上櫃行情、外資現貨、台指期收盤…)

    只看得出「狀態有記下來」的問題。舊程式把缺一半的現股日K照樣記成 ok —— 那種要靠 tools/repair.py 的盤點 (比筆數)。
    """
    idx = scrape.load_json(os.path.join(scrape.DATA, "index.json"), {})
    have = set(idx.get("dates") or [])
    if not have:
        return []                        # 全新的資料夾: 沒有「之前」可言
    first, slog, out, seen = min(have), idx.get("status_log") or {}, [], 0
    d = datetime.datetime.strptime(D, "%Y/%m/%d").date()
    for _ in range(LOOKBACK * 5):        # 連假再長也夠用; 不用 while, 免得意外繞不出來
        d -= datetime.timedelta(days=1)
        ds = d.strftime("%Y/%m/%d")
        if ds < first or seen >= LOOKBACK:
            break
        if not scrape.is_trading_day(ds)[0]:
            continue
        seen += 1
        if ds not in have:
            out.append((ds, "整天沒有資料"))
        elif _lacking(slog.get(ds)):
            out.append((ds, "未抓齊: " + "、".join(_lacking(slog.get(ds)))))
    return out


def catch_up(todo):
    """補抓 pending_days() 列出的日子, 由新到舊。回傳 ([(日期, 原因, 結果, 有沒有寫入)], 留給下一班的天數)。

    · 「整天沒有資料」的日子先用一個很小的請求問期交所那天有沒有開盤; 沒有 (颱風假、holidays.txt 還沒列的假日)
      就略過 —— 這種確認不占名額, 否則一個長連假就會把名額占滿、真正缺的日子永遠輪不到。
    · 真的要重抓的, 一次執行最多 CATCHUP_MAX 天、最多花 CATCHUP_BUDGET 秒, 其餘留給下一班。
    · 用的是同一條 scrape.run: 來源回什麼就寫什麼 (與 21:35 備援班次重抓當天相同), 來源沒有回的東西不會被刪掉。
    · 任何一天失敗都不影響其他天, 也不影響今天的主抓取。"""
    out, left, n, t0 = [], 0, 0, time.time()
    for ds, why in todo:
        whole = why.startswith("整天")
        full = n >= CATCHUP_MAX or time.time() - t0 > CATCHUP_BUDGET
        if full and not whole:
            left += 1
            continue
        res, wrote = "", False
        try:
            if whole and not scrape.csv_date_ok(scrape.fetch_taifex_csv("futContracts", ds), ds):
                res = "期交所沒有這一天的資料 (休市日), 略過"
            elif full:
                left += 1
                continue
            else:
                n += 1
                scrape.log(f"--- 回頭補 {ds} ({why}) ---")
                scrape.run(ds, no_retry=True, keep_retry=True)
                lr = scrape.LAST_RUN
                if lr.get("date") == ds and lr.get("wrote"):
                    lack = _lacking(lr.get("status"))
                    res, wrote = ("已補齊" if not lack else "仍缺 " + "、".join(lack) + ", 下一班再試"), True
                else:
                    res = "來源沒有回這一天的資料, 下一班再試"
        except Exception as e:           # noqa: BLE001
            res = f"失敗 ({type(e).__name__}: {e}), 下一班再試"
            traceback.print_exc()
        scrape.log(f"--- 回頭補 {ds} ({why}): {res} ---")
        out.append((ds, why, res, wrote))
    if left:
        scrape.log(f"回頭補: 還有 {left} 天留給下一班 (一次最多重抓 {CATCHUP_MAX} 天)")
    return out, left


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="YYYY/MM/DD, 預設今天")
    ap.add_argument("--no-retry", action="store_true", help="期交所還沒公布時不等")
    a = ap.parse_args()

    t0 = time.time()
    net.CACHE = True                    # 同一次執行內相同的請求只連線一次 (scrape 與 flash 共用)
    D = scrape.target_date(a.date)
    trading, why = scrape.is_trading_day(D)

    # 例行執行 (沒有指定日期) 才回頭看前幾天; 指定日期 = 有人在補特定的一天, 不要順手動到別天
    todo = []
    if not a.date:
        try:
            todo = pending_days(D)
        except Exception as e:           # noqa: BLE001 — 檢查本身出錯不能擋住今天的抓取
            scrape.log(f"⚠ 檢查前幾天的資料時出錯 ({type(e).__name__}: {e}), 這次不回頭補")

    # 精簡 checkout (daily.yml) 下, 一次向 git 要齊這次會讀寫到的檔: 近 4 個月的日檔 + 當年的兩個年度檔
    if trading or todo:
        years = sorted({D[:4]} | {ds[:4] for ds, _ in todo[:CATCHUP_MAX]})
        try:
            datastore.prepare(D, months=4, extra=[f"/data/{sub}/{y}.json" for y in years
                                                  for sub in ("large_fut_index", "txk")])
        except Exception as e:           # 取不到不致命: 之後讀到哪個檔缺, datastore 會個別再要
            scrape.log(f"⚠ 預先取出日檔失敗 ({e}), 改為用到時再取")

    scrape_done = threading.Event()
    flash_state = {"saved": False, "sec": None, "err": None}

    def confirmed():
        scrape_done.wait()
        if scrape.LAST_RUN.get("date") == D and scrape.LAST_RUN.get("wrote"):
            return True
        idx = scrape.load_json(os.path.join(scrape.DATA, "index.json"), {})
        return D in (idx.get("dates") or [])        # 這次沒寫成, 但稍早的班次寫過 → 是交易日

    def run_flash():
        t = time.time()
        try:
            flash_state["saved"] = bool(flash.collect(D, confirm=confirmed))
        except Exception as e:                       # 快報失敗不影響主抓取
            flash_state["err"] = f"{type(e).__name__}: {e}"
            scrape.log(f"⚠ 盤後籌碼快報失敗: {flash_state['err']}")
            traceback.print_exc()
        flash_state["sec"] = time.time() - t

    th = None
    if trading:
        th = threading.Thread(target=run_flash, name="flash", daemon=True)
        th.start()

    # 先補前幾天, 再抓今天: 今天的「初版」判定與排行的前一日增減, 都要拿前一個交易日來比
    caught, left = catch_up(todo) if todo else ([], 0)
    t_catch = time.time() - t0 if caught else 0.0
    t1 = time.time()

    rc, err = 0, None
    try:
        rc = scrape.run(D, no_retry=a.no_retry)
    except Exception as e:
        rc, err = 1, f"{type(e).__name__}: {e}"
        scrape.log(f"✗ 主抓取發生例外: {err}")
        traceback.print_exc()
    finally:
        scrape_done.set()
    t_scrape = time.time() - t1
    if th is not None:
        th.join()

    # 目標日不是交易日 / 當天沒有資料: 照舊替「最新的資料日」更新一次快報
    # (證交所晚上才修正的三大法人數字、晚公布的櫃買指數, 就是靠這樣補進去的)
    latest = flash.latest_date()
    if not flash_state["saved"] and flash_state["err"] is None and latest != D:
        try:
            t = time.time()
            flash_state["saved"] = bool(flash.collect(latest))
            flash_state["sec"] = time.time() - t
        except Exception as e:
            flash_state["err"] = f"{type(e).__name__}: {e}"
            scrape.log(f"⚠ 盤後籌碼快報失敗: {flash_state['err']}")

    total = time.time() - t0
    status = dict(scrape.LAST_RUN.get("status") or {})
    wrote = bool(scrape.LAST_RUN.get("wrote"))
    # 補了前幾天、但今天的主抓取這次沒有寫入 (例: 今天的資料還沒公布) → 排行沒有被重建,
    # 而它的「前一日增減 / 近 30 日收盤 / 近 5 日成交金額」可能用到剛補的日子 → 在這裡重建一次。
    if any(w for *_, w in caught) and not (wrote and scrape.LAST_RUN.get("date") == D):
        try:
            idx = scrape.load_json(os.path.join(scrape.DATA, "index.json"), {})
            latest = idx.get("latest_date")
            if latest:
                scrape.update_index(latest, (idx.get("status_log") or {}).get(latest) or {},
                                    scrape.load_json(os.path.join(scrape.DATA, "stock_map.json"), {}), changed=True)
        except Exception as e:           # noqa: BLE001
            scrape.log(f"⚠ 補完前幾天後重建排行失敗: {type(e).__name__}: {e}")
    what = ("沒有寫入" if not wrote else
            "資料有更新" if scrape.LAST_RUN.get("changed") else "內容與現有的相同, 沒有檔案變動")
    print(flush=True)
    print(net.summary(), flush=True)
    fs = flash_state
    for ds, why, res, _w in caught:
        print(f"[daily] 回頭補 {ds} ({why}) → {res}", flush=True)
    print(f"[daily] {D}  " + (f"回頭補 {t_catch:.1f}s · " if caught else "") + f"主抓取 {t_scrape:.1f}s ({what})"
          f" · 快報 {('%.1fs' % fs['sec']) if fs['sec'] is not None else '未執行'}"
          f"{'' if fs['err'] is None else ' (失敗)'} · 合計 {total:.1f}s", flush=True)

    md = [f"### 每日抓取 {D}", "",
          f"- 合計 **{total:.1f} 秒** (" + (f"回頭補 {t_catch:.1f} 秒、" if caught else "") + f"主抓取 {t_scrape:.1f} 秒"
          + (f"、快報 {fs['sec']:.1f} 秒" if fs["sec"] is not None else "") + ", 兩者同時進行)",
          f"- 交易日: {'是' if trading else '否 (' + why + ')'} · 主抓取: {what}"
          + (f" · ⚠ 主抓取例外: {err}" if err else "")
          + (f" · ⚠ 快報失敗: {fs['err']}" if fs["err"] else "")]
    if caught or left:
        md += ["", f"**回頭補前幾天** (最近 {LOOKBACK} 個交易日)" + (f", 另有 {left} 天留給下一班" if left else "") + ":", ""]
        md += [f"- {ds} ({why}) → {res}" for ds, why, res, _w in caught]
    if status:
        md += ["", "| 來源 | 狀態 |", "|---|---|"] + [f"| {k} | {v} |" for k, v in status.items()]
    ns = net.summary(markdown=True)
    if ns:
        md += ["", "<details><summary>各請求耗時</summary>", "", ns, "", "</details>"]
    _step_summary("\n".join(md))

    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"date={D}\nwrote={'true' if wrote or any(w for *_, w in caught) else 'false'}\n"
                    f"retry={status.get('retry', '')}\nseconds={total:.1f}\n")
    return rc


if __name__ == "__main__":
    sys.exit(main())
