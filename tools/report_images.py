#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日報告的 10 張附圖 — 四組產圖程式「同時」跑 (report.yml 用)。

    0     tools/flash.py render       盤後籌碼快報      讀 data/flash.json
    1~4   tools/charts.py             四張籌碼圖        讀 data/*.json
    5~8   tools/shots.py              排行四宮格截圖    headless Chromium 截 rank.html
    9     tools/optchips.py --fetch   選擇權籌碼        即時抓期交所 / 證交所

以前是 report.yml 裡四個步驟一個接一個 (合計 15~24 秒, 其中選擇權籌碼在等網路、截圖在等瀏覽器)。
四組互不相干、各寫各的檔, 同時跑只要等最慢的那一組 (約 4~8 秒)。

每組各自獨立: 一組失敗 (或逾時被終結) 不影響其他組, 信照寄、少的圖由 report.py 在標題標出來。
各組的輸出收在各自的摺疊區塊裡 (Actions 的 log 點開看), 失敗的會另外標成警告。

用法: python tools/report_images.py [--out .shots] [--days 60]
結束碼: 0 = 四組都成功; 1 = 有任何一組失敗 (report.yml 對這一步設 continue-on-error, 不擋寄信)。
"""
import os, sys, time, argparse, threading, subprocess, tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(BASE, "tools")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(BASE, ".shots"))
    ap.add_argument("--days", default="60", help="charts.py 的 --days")
    ap.add_argument("--limit", type=float, default=420.0, help="單一組最多跑幾秒 (超過就終結)")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    py = sys.executable
    gens = [
        ("盤後籌碼快報 (圖 0)",   [py, os.path.join(TOOLS, "flash.py"), "render", "--out", a.out]),
        ("籌碼圖表 (圖 1~4)",     [py, os.path.join(TOOLS, "charts.py"), "--out", a.out, "--days", str(a.days)]),
        ("排行截圖 (圖 5~8)",     [py, os.path.join(TOOLS, "shots.py"), "--out", a.out]),
        ("選擇權籌碼 (圖 9)",     [py, os.path.join(TOOLS, "optchips.py"), "--fetch", "--out", a.out]),
    ]
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    t0 = time.time()
    jobs = []
    for name, cmd in gens:
        log = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
        try:
            p = subprocess.Popen(cmd, cwd=BASE, env=env, stdout=log, stderr=subprocess.STDOUT)
        except OSError as e:
            log.write(f"無法啟動: {e}\n")
            p = None
        jobs.append({"name": name, "p": p, "log": log, "rc": None, "sec": None})

    def wait(j):                         # 每組一個執行緒等它結束, 各自記下花了多久
        p = j["p"]
        if p is None:
            j["rc"], j["sec"] = 127, 0.0
            return
        try:
            j["rc"] = p.wait(timeout=a.limit)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
            j["rc"] = -9
            j["log"].write(f"\n超過 {a.limit:.0f} 秒, 已終結\n")
        j["sec"] = time.time() - t0

    waiters = [threading.Thread(target=wait, args=(j,)) for j in jobs]
    for w in waiters:
        w.start()
    for w in waiters:
        w.join()

    failed = []
    for j in jobs:
        ok = j["rc"] == 0
        j["log"].seek(0)
        text = j["log"].read().rstrip()
        j["log"].close()
        print(f"::group::{'✓' if ok else '✗'} {j['name']} — {j['sec']:.1f}s" + ("" if ok else f" (結束碼 {j['rc']})"))
        print(text or "(沒有輸出)")
        print("::endgroup::")
        if not ok:
            failed.append(j["name"])
            tail = " / ".join(l.strip() for l in text.splitlines()[-2:] if l.strip())[:300]
            print(f"::warning::附圖「{j['name']}」沒有產生: {tail or '結束碼 ' + str(j['rc'])}")

    pngs = sorted(f for f in os.listdir(a.out) if f.lower().endswith(".png"))
    total = time.time() - t0
    print(f"附圖 {len(pngs)} 張, 四組同時進行共 {total:.1f}s (各組加總 {sum(j['sec'] for j in jobs):.1f}s)"
          + (f"; 失敗: {'、'.join(failed)}" if failed else ""))
    for f in pngs:
        print(f"  {f}  ({os.path.getsize(os.path.join(a.out, f)) // 1024} KB)")

    # LINE 群組用的合併圖 (LINE_1~5.jpg)。失敗只是少了合併圖, 不影響 10 張附圖與寄信
    try:
        r = subprocess.run([py, os.path.join(TOOLS, "line_images.py"), "--dir", a.out], cwd=BASE, env=env, timeout=60)
        if r.returncode:
            print("::warning::LINE 合併圖沒有產生")
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"::warning::LINE 合併圖沒有產生: {e}")

    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"count={len(pngs)}\n")
    gh_sum = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh_sum:
        with open(gh_sum, "a", encoding="utf-8") as f:
            f.write("### 報告附圖\n\n| 組別 | 結果 | 耗時 (秒) |\n|---|---|---:|\n")
            for j in jobs:
                f.write(f"| {j['name']} | {'✓' if j['rc'] == 0 else '✗ 結束碼 ' + str(j['rc'])} | {j['sec']:.1f} |\n")
            f.write(f"\n共 {len(pngs)} 張, 歷時 {total:.1f} 秒。\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
