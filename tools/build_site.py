#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""組出要部署到 GitHub Pages 的網站目錄 (deploy.yml 用) — 全站唯一的「網站裡有什麼」清單。

為什麼需要這支:
  個股部位 / 現股日K / 股期日K 在 repo 裡改成「一天一檔」(data/days/, 見 datastore.py),
  每天只新增三個小檔, 不再重寫 455 MB。但網頁 (stocks.html / stock.html) 讀的是
  「一個代號一個檔」(data/stocks/CD.json …)。所以部署時在這裡把日檔還原成網頁要的樣子 —
  只存在於部署出去的網站, 不進版控。策略追蹤 data/strategy610.json 也改在這裡產生。

網站內容:
  · repo 根目錄所有 *.html、assets/、.nojekyll   (新增頁面不必再去改任何 workflow 的 cp 清單)
  · data/ 底下除了 days/ 以外的全部
  · data/stocks/<代號>.json、data/kline/<證券代號>.json、data/fkline/<代號>.json   ← 由日檔還原
  · data/strategy610.json                                                          ← tools/strategy610.py
  · build.json  (這次部署是哪個 commit、資料到哪一天、花多久)

用法:
    python tools/build_site.py --out _site
    python tools/build_site.py --out _site --strategy-fallback https://<帳號>.github.io/<倉庫>/data/strategy610.json

結束碼: 0 = 可以部署; 1 = 內容檢查沒過 (不要部署, 線上維持上一版)。
"""
import os, gc, sys, json, time, shutil, argparse, subprocess, datetime
import multiprocessing as mp

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import datastore            # noqa: E402

KINDS = datastore.KINDS
SKIP_DATA = set(KINDS) | {"days", "strategy610.json"}     # 這幾項不直接複製, 由下面產生
T0 = time.time()


def log(msg):
    print(f"[build_site {time.time() - T0:5.1f}s] {msg}", flush=True)


def _b(obj):
    """→ 精簡 JSON bytes (與 datastore 同一套序列化)。"""
    if datastore._oj is not None:
        return datastore._oj.dumps(obj)
    return datastore._dumps(obj).encode("utf-8")


# ------------------------------------------------------------------ 日檔 → 每個代號一個檔
def _chunk(job):
    """一個工作 = 某一種資料的一段日期。回傳 {代號: b'"日期":值,"日期":值…'} 與筆數。"""
    kind, days = job
    frag, n = {}, 0
    for d in days:
        key = _b(d) + b":"
        for code, v in datastore.read_day(kind, d).items():
            lst = frag.get(code)
            if lst is None:
                lst = frag[code] = []
            lst.append(key + _b(v))
            n += 1
    return kind, days[0], {c: b",".join(v) for c, v in frag.items()}, n


def _jobs(kind):
    by_year = {}
    for d in datastore.dates(kind):
        by_year.setdefault(d[:4], []).append(d)
    return [(kind, by_year[y]) for y in sorted(by_year)]


def materialize(out_data, workers):
    """把三種日檔還原成每個代號一個檔, 寫到 out_data/<種類>/。回傳 {種類: (檔數, 筆數, 位元組)}。"""
    stats, fast = {}, []
    for kind in KINDS:
        if datastore.classic_present(kind):
            # 搬遷前 (或搬到一半) 的狀態: 走通用路徑, 新舊兩邊聯集, 舊檔優先 — 慢一點但一定對
            n, size = datastore.export_classic(kind, os.path.join(out_data, kind))
            stats[kind] = (n, None, size)
            log(f"{kind}: 舊格式檔仍在, 以相容模式輸出 {n} 檔")
        else:
            fast.append(kind)
    if not fast:
        return stats

    jobs = [j for k in fast for j in _jobs(k)]
    jobs.sort(key=lambda j: -len(j[1]) * (4 if j[0] == "stocks" else 1))     # 大的先做
    parts = {k: {} for k in fast}            # 種類 → {這段的第一天: {代號: 片段}}
    count = {k: 0 for k in fast}
    if workers > 1 and len(jobs) > 1:
        with mp.get_context("fork").Pool(workers) as pool:
            results = pool.imap_unordered(_chunk, jobs)
            for kind, first, frag, n in results:
                parts[kind][first] = frag
                count[kind] += n
    else:
        for kind, first, frag, n in map(_chunk, jobs):
            parts[kind][first] = frag
            count[kind] += n

    for kind in fast:
        outdir = os.path.join(out_data, kind)
        os.makedirs(outdir, exist_ok=True)
        heads = datastore.heads(kind)
        order = sorted(parts[kind])                           # 由舊到新
        codes = set(heads)
        for first in order:
            codes.update(parts[kind][first])
        size = 0
        for code in sorted(codes):
            head = _b(heads.get(code) or {datastore.KEYNAME[kind]: code})
            body = b",".join(parts[kind][f][code] for f in order if code in parts[kind][f])
            blob = head[:-1] + b',"records":{' + body + b"}}"
            with open(os.path.join(outdir, f"{code}.json"), "wb") as f:
                f.write(blob)
            size += len(blob)
        stats[kind] = (len(codes), count[kind], size)
        log(f"{kind}: {len(codes)} 檔 / {count[kind]:,} 筆 / {size / 1e6:.0f} MB")
    return stats


# ------------------------------------------------------------------ 策略追蹤
def start_strategy(py, out_path):
    cmd = [py, os.path.join(BASE, "tools", "strategy610.py"), "--out", out_path]
    try:
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    except OSError as e:
        log(f"⚠ 策略追蹤無法啟動: {e}")
        return None


def finish_strategy(proc, out_path, fallback_url, timeout=600):
    """回傳這份 strategy610.json 的來源: "fresh" / "repo" / "live" / None。"""
    ok = False
    if proc is not None:
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
            out = (out or "") + "\n(逾時, 已中止)"
        ok = proc.returncode == 0 and _valid_json(out_path)
        tail = "\n".join((out or "").strip().splitlines()[-(3 if ok else 25):])
        if tail:
            print(tail, flush=True)
    if ok:
        return "fresh"
    log("⚠ 策略追蹤這次沒有算出來 → 沿用上一份 (網站其餘部分照常部署)")
    if os.path.exists(out_path):
        os.remove(out_path)
    repo_copy = os.path.join(datastore.DATA, "strategy610.json")
    if _valid_json(repo_copy):
        shutil.copyfile(repo_copy, out_path)
        return "repo"
    if fallback_url:
        import urllib.request
        for i in range(2):
            try:
                req = urllib.request.Request(fallback_url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=20) as r:
                    raw = r.read()
                json.loads(raw.decode("utf-8"))
                with open(out_path, "wb") as f:
                    f.write(raw)
                return "live"
            except Exception as e:          # noqa: BLE001
                log(f"  線上舊檔下載失敗 ({i + 1}/2): {e}")
    return None


def _valid_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return bool(json.load(f))
    except Exception:                        # noqa: BLE001
        return False


# ------------------------------------------------------------------ 靜態檔
def copy_static(out):
    pages = sorted(f for f in os.listdir(BASE) if f.endswith(".html"))
    for f in pages:
        shutil.copy2(os.path.join(BASE, f), os.path.join(out, f))
    if os.path.isdir(os.path.join(BASE, "assets")):
        shutil.copytree(os.path.join(BASE, "assets"), os.path.join(out, "assets"))
    open(os.path.join(out, ".nojekyll"), "w").close()        # 沒有它 Pages 會跑 Jekyll (慢, 且略過底線開頭的檔)
    n = 0
    out_data = os.path.join(out, "data")
    os.makedirs(out_data, exist_ok=True)
    for name in sorted(os.listdir(datastore.DATA)):
        if name in SKIP_DATA or name.startswith("."):
            continue
        src, dst = os.path.join(datastore.DATA, name), os.path.join(out_data, name)
        if os.path.isdir(src):
            shutil.copytree(src, dst)
            n += sum(len(fs) for _, _, fs in os.walk(dst))
        else:
            shutil.copy2(src, dst)
            n += 1
    log(f"靜態檔: {len(pages)} 頁 + assets + data 其餘 {n} 檔")
    return pages


# ------------------------------------------------------------------ 檢查
def check(out, stats):
    """部署前的內容檢查。回傳 (問題清單, 最新資料日); 清單空 = 通過。"""
    bad = []
    out_data = os.path.join(out, "data")
    try:
        idx = json.load(open(os.path.join(out_data, "index.json"), encoding="utf-8"))
    except Exception as e:                   # noqa: BLE001
        return [f"index.json 讀不到: {e}"], ""
    latest = idx.get("latest_date") or max(idx.get("dates") or [""])
    stocks = idx.get("stocks") or []
    if not os.path.exists(os.path.join(out, "index.html")):
        bad.append("缺 index.html")
    miss = [s["code"] for s in stocks
            if not os.path.exists(os.path.join(out_data, "stocks", f"{s['code']}.json"))]
    if miss:
        bad.append(f"index.json 列出的 {len(stocks)} 檔股期中, {len(miss)} 檔沒有對應的 stocks/<代號>.json "
                   f"(例: {', '.join(miss[:5])})")
    for kind in KINDS:
        n = stats.get(kind, (0,))[0]
        if not n:
            bad.append(f"{kind}: 一個檔都沒有產生")
    # 抽一檔完整讀回來: 最新日期要在裡面, 格式要是網頁認得的樣子
    try:
        rk = json.load(open(os.path.join(out_data, "rank.json"), encoding="utf-8"))
        rows = rk.get("rows") or []
        probe = next((r for r in rows if r.get("sid")), None)
    except Exception:                        # noqa: BLE001
        probe = None
    if probe:
        code, sid, day = probe["code"], str(probe["sid"]), rk.get("date")
        try:
            doc = json.load(open(os.path.join(out_data, "stocks", f"{code}.json"), encoding="utf-8"))
            recs = doc["records"]
            row = recs[day][0]
            if not {"month", "type", "top5_buy", "top5_sell", "top10_buy", "top10_sell",
                    "market_oi", "scope"} <= set(row):
                bad.append(f"stocks/{code}.json 的欄位不對: {sorted(row)}")
            if list(recs) != sorted(recs):
                bad.append(f"stocks/{code}.json 日期沒有照順序")
        except Exception as e:               # noqa: BLE001
            bad.append(f"stocks/{code}.json 讀不到 {day} 的資料: {type(e).__name__}: {e}")
        p = os.path.join(out_data, "kline", f"{sid}.json")
        if os.path.exists(p):
            try:
                k = json.load(open(p, encoding="utf-8"))
                assert k["sid"] == sid and isinstance(next(iter(k["records"].values())), list)
            except Exception as e:           # noqa: BLE001
                bad.append(f"kline/{sid}.json 格式不對: {type(e).__name__}: {e}")
    return bad, latest


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, help="輸出目錄 (會先清空)")
    ap.add_argument("--jobs", type=int, default=0, help="平行行程數 (預設 = CPU 數)")
    ap.add_argument("--py", default=sys.executable, help="跑 strategy610.py 用的 python (需要 pandas/numpy)")
    ap.add_argument("--no-strategy", action="store_true", help="不產生 strategy610.json (測試用)")
    ap.add_argument("--strategy-fallback", default="", help="策略追蹤算不出來時, 沿用這個網址的上一份")
    a = ap.parse_args()
    gc.disable()        # 一次性的批次工作 (子行程也繼承): 幾百萬個 JSON 物件不必讓循環垃圾回收一掃再掃

    out = os.path.abspath(a.out)
    if os.path.isdir(out):
        shutil.rmtree(out)
    os.makedirs(os.path.join(out, "data"))
    workers = a.jobs or (os.cpu_count() or 2)

    spath = os.path.join(out, "data", "strategy610.json")
    proc = None if a.no_strategy else start_strategy(a.py, spath)      # 最花時間, 最先開始, 與下面同時進行

    copy_static(out)
    stats = materialize(os.path.join(out, "data"), max(1, workers - (0 if proc is None else 1)))
    t_mat = time.time() - T0

    src = None
    if not a.no_strategy:
        src = finish_strategy(proc, spath, a.strategy_fallback)
        log({"fresh": "策略追蹤: 已重新計算", "repo": "策略追蹤: 沿用 repo 內的上一份",
             "live": "策略追蹤: 沿用線上的上一份", None: "⚠ 策略追蹤: 沒有可用的檔 (strategy.html 會顯示載入失敗)"}[src])
        if src != "fresh" and os.environ.get("GITHUB_ACTIONS"):      # 在 Actions 頁面標出來, 不必翻 log
            print("::warning title=策略追蹤沒有更新::strategy610.json 這次沒有重新計算 ("
                  + {"repo": "沿用 repo 內的上一份", "live": "沿用線上的上一份", None: "沒有可用的檔"}[src]
                  + "), strategy.html 的數字停在上一次。原因見本步驟的輸出。", flush=True)

    bad, latest = check(out, stats)
    total = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(out) for f in fs)
    nfiles = sum(len(fs) for _, _, fs in os.walk(out))
    sha = os.environ.get("GITHUB_SHA", "")
    if not sha:
        try:
            sha = subprocess.run(["git", "-C", BASE, "rev-parse", "HEAD"], capture_output=True,
                                 text=True, timeout=10).stdout.strip()
        except Exception:                    # noqa: BLE001
            sha = ""
    info = {
        "built_at": (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8))
        .strftime("%Y/%m/%d %H:%M:%S") + " (台北)",
        "commit": sha, "latest": latest, "seconds": round(time.time() - T0, 1),
        "files": nfiles, "bytes": total, "strategy": src,
        "kinds": {k: {"files": v[0], "records": v[1], "bytes": v[2]} for k, v in stats.items()},
    }
    with open(os.path.join(out, "build.json"), "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=1)

    log(f"完成: {nfiles} 檔 / {total / 1e6:.0f} MB, 資料到 {latest} "
        f"(還原每檔 JSON {t_mat:.1f}s, 合計 {time.time() - T0:.1f}s)")
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as f:
            f.write(f"### 網站內容\n\n- 資料到 **{latest}** · {nfiles} 檔 / {total / 1e6:.0f} MB · "
                    f"建置 {time.time() - T0:.1f} 秒\n"
                    + "".join(f"- {k}: {v[0]} 檔" + (f" / {v[1]:,} 筆" if v[1] else "") + "\n"
                              for k, v in stats.items())
                    + (f"- 策略追蹤: {src or '⚠ 沒有可用的檔'}\n" if not a.no_strategy else "")
                    + "".join(f"- ✗ {b}\n" for b in bad))
    if bad:
        for b in bad:
            log(f"✗ {b}")
            if os.environ.get("GITHUB_ACTIONS"):
                print(f"::error title=網站內容檢查沒過::{b}", flush=True)
        log("內容檢查沒過 → 不部署 (線上維持上一版)")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
