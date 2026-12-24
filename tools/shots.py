#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日報告用截圖 — 負責「增減排行四宮格」四張。

  5_前十大_主力增減.png        前十大 · 主力      (原本就有的那張)
  6_第六到十大_主力增減.png     第六~十大 · 主力
  7_第六到十大_自然人增減.png   第六~十大 · 自然人
  8_第六到十大_特定法人增減.png 第六~十大 · 特定法人

每張都是 rank.html 的四宮格 (增加/減少 口數 + 增加/減少 金額),差別只在口徑。
版面完全相同, 所以 rank.html 在帶 URL 參數時會多渲染一行標題(.rank-cap),
否則信箱裡四張圖分不出誰是誰。

口徑由 rank.html 的**隱藏 URL 參數**驅動:`?rk=5|6|10&metric=main|t0|inst|nat|moi`。
網站工具列刻意不放「第六~十大」按鈕(使用者要求 UI 不變), rk=6 只有這條路徑到得了。

其餘四張(外資/自營選擇權、外資期現貨、大額交易人期貨)已改由 tools/charts.py
直接讀 data/*.json 自己畫, 不再截網頁 — 不受版面限制、也不必等部署。

作法:在 runner 本機起 http server 直接讀 repo 內的檔案 → headless Chromium 截圖,
不依賴 GitHub Pages 是否已部署完成 (快且不會截到舊版)。

注意:
  - 輸出目錄預設 .shots/ (已列入 .gitignore) — 本 repo 公開, 圖片一律不進版控。
  - 中文字型:runner 需先裝 fonts-noto-cjk, 否則全部變成豆腐方塊。
  - 只截 .rank-grid 這個元素, 不含頁首/說明/工具列。
  - 四張共用同一個瀏覽器實例, 各開一個分頁「同時載入」, 都就緒後再依序截圖
    (2026/12 改; 以前是一張截完才載入下一張, 6 秒多 → 約 3 秒。輸出的圖與舊作法逐像素相同)。

用法: python tools/shots.py [--out .shots]
"""
import os, sys, time, argparse, threading, functools, http.server

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEL = ".rank-grid"
# (檔名, rank.html 的查詢字串) — 檔名前綴決定信件裡的附圖順序
RANK_SHOTS = [
    ("5_前十大_主力增減",        "rk=10&metric=main"),
    ("6_第六到十大_主力增減",     "rk=6&metric=main"),
    ("7_第六到十大_自然人增減",   "rk=6&metric=nat"),
    ("8_第六到十大_特定法人增減", "rk=6&metric=inst"),
]


def serve(root):
    """背景起一個只讀的 http server (綁 127.0.0.1, 隨機埠)。回傳 server 物件。
    用多執行緒版: 四個分頁會同時來要檔案, 單執行緒版一次只能服務一個連線。"""
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=root)
    handler.log_message = lambda *a, **k: None
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(BASE, ".shots"))
    a = ap.parse_args()

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("需要 playwright:  pip install playwright && playwright install chromium")
        return 1

    os.makedirs(a.out, exist_ok=True)
    try:
        httpd = serve(BASE)
    except OSError as e:
        print(f"本機 http server 啟動失敗: {e}")
        return 1
    origin = f"http://127.0.0.1:{httpd.server_address[1]}"
    print(f"本機站台: {origin}")

    done, failed = [], []
    t0 = time.time()
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--force-color-profile=srgb"])
        # ① 四個分頁先全部送出去載入 (goto 只等到「開始收到回應」就返回, 不等載完)
        pages = []
        for fname, qs in RANK_SHOTS:
            url = f"{origin}/rank.html?{qs}"
            print(f"載入 {fname} … {url}")
            try:
                # 寬度要夠, 四宮格才會是 2 欄 (rank.html 在 900px 以下會塌成 1 欄)
                page = browser.new_page(viewport={"width": 1500, "height": 1400},
                                        device_scale_factor=2)   # 2x = 文字銳利
                page.goto(url, wait_until="commit", timeout=60000)
                pages.append((fname, page))
            except Exception as e:      # 單張失敗不影響其他張(信件本來就容忍缺圖)
                print(f"  失敗: {fname} — {type(e).__name__}: {e}")
                failed.append(fname)
        # ② 逐一確認就緒 (條件與以前相同: 網路靜止 + 表格有列 + 截圖模式的標題有出現)
        ready = []
        for fname, page in pages:
            try:
                page.wait_for_load_state("networkidle", timeout=60000)
                page.wait_for_selector(f"{SEL} table tr", timeout=30000)
                # 標題是截圖模式才長出來的, 沒出現就代表 URL 參數沒被吃到 → 當作失敗
                page.wait_for_selector(".rank-cap:not([style*='display: none'])", timeout=10000)
                ready.append((fname, page))
            except Exception as e:
                print(f"  失敗: {fname} — {type(e).__name__}: {e}")
                failed.append(fname)
        # ③ 全部就緒後再等 0.5 秒讓版面定下來 (以前每張各等一次), 然後依序截圖 (只截 SEL 這個元素)
        if ready:
            ready[-1][1].wait_for_timeout(500)
        for fname, page in ready:
            out = os.path.join(a.out, fname + ".png")
            try:
                page.locator(SEL).screenshot(path=out)
                print(f"  完成: {out}  ({os.path.getsize(out)//1024} KB)")
                done.append(fname)
            except Exception as e:
                print(f"  失敗: {fname} — {type(e).__name__}: {e}")
                failed.append(fname)
        browser.close()

    httpd.shutdown()
    print(f"\n完成 {len(done)}/{len(RANK_SHOTS)} 張 ({time.time() - t0:.1f}s)"
          + (f";失敗: {', '.join(failed)}" if failed else ""))
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main())
