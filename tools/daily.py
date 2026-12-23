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

用法:
    python tools/daily.py                     # 今天 (台北 14:00 前執行 → 前一個平日)
    python tools/daily.py --date 2026/12/23   # 指定日期
    python tools/daily.py --no-retry          # 期交所還沒公布時不等
"""
import os, sys, time, json, argparse, threading, traceback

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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="YYYY/MM/DD, 預設今天")
    ap.add_argument("--no-retry", action="store_true", help="期交所還沒公布時不等")
    a = ap.parse_args()

    t0 = time.time()
    net.CACHE = True                    # 同一次執行內相同的請求只連線一次 (scrape 與 flash 共用)
    D = scrape.target_date(a.date)
    trading, why = scrape.is_trading_day(D)

    # 精簡 checkout (daily.yml) 下, 一次向 git 要齊這次會讀寫到的檔: 近 4 個月的日檔 + 當年的兩個年度檔
    if trading:
        try:
            datastore.prepare(D, months=4, extra=[f"/data/large_fut_index/{D[:4]}.json",
                                                  f"/data/txk/{D[:4]}.json"])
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

    rc, err = 0, None
    try:
        rc = scrape.run(D, no_retry=a.no_retry)
    except Exception as e:
        rc, err = 1, f"{type(e).__name__}: {e}"
        scrape.log(f"✗ 主抓取發生例外: {err}")
        traceback.print_exc()
    finally:
        scrape_done.set()
    t_scrape = time.time() - t0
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
    what = ("沒有寫入" if not wrote else
            "資料有更新" if scrape.LAST_RUN.get("changed") else "內容與現有的相同, 沒有檔案變動")
    print(flush=True)
    print(net.summary(), flush=True)
    fs = flash_state
    print(f"[daily] {D}  主抓取 {t_scrape:.1f}s ({what})"
          f" · 快報 {('%.1fs' % fs['sec']) if fs['sec'] is not None else '未執行'}"
          f"{'' if fs['err'] is None else ' (失敗)'} · 合計 {total:.1f}s", flush=True)

    md = [f"### 每日抓取 {D}", "",
          f"- 合計 **{total:.1f} 秒** (主抓取 {t_scrape:.1f} 秒"
          + (f"、快報 {fs['sec']:.1f} 秒" if fs["sec"] is not None else "") + ", 兩者同時進行)",
          f"- 交易日: {'是' if trading else '否 (' + why + ')'} · 主抓取: {what}"
          + (f" · ⚠ 主抓取例外: {err}" if err else "")
          + (f" · ⚠ 快報失敗: {fs['err']}" if fs["err"] else "")]
    if status:
        md += ["", "| 來源 | 狀態 |", "|---|---|"] + [f"| {k} | {v} |" for k, v in status.items()]
    ns = net.summary(markdown=True)
    if ns:
        md += ["", "<details><summary>各請求耗時</summary>", "", ns, "", "</details>"]
    _step_summary("\n".join(md))

    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"date={D}\nwrote={'true' if wrote else 'false'}\n"
                    f"retry={status.get('retry', '')}\nseconds={total:.1f}\n")
    return rc


if __name__ == "__main__":
    sys.exit(main())
