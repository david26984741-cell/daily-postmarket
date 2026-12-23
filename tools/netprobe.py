#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
連線診斷 — 各資料來源「連不連得上、卡在哪一段」。只讀, 不寫任何檔。

每日抓取變慢時 (最常見: 櫃買中心第一條連線卡住), 用它在 GitHub runner 上看清楚是哪一段在等:
  1. DNS 解析出哪些位址
  2. 對每個位址各連幾次, 分段計時: 連線 (TCP) → TLS → 等第一個位元組 → 下載
  3. 同時發幾份, 看「同時多條」會不會被擋

用法:
    python tools/netprobe.py                       # 三個來源都測
    python tools/netprobe.py --host tpex --rounds 4
    python tools/netprobe.py --date 2026/12/22     # 查詢用的日期 (預設 = 資料庫最新日)
在 GitHub 上: 「資料稽核」workflow 的 probe_net 填 yes。
"""
import os, sys, ssl, json, time, socket, argparse, threading
from urllib.parse import urlsplit, urlencode

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
import net            # noqa: E402
import scrape         # noqa: E402

CTX = ssl.create_default_context()
PHASES = ("連線", "TLS", "等回應", "下載")


def targets(date_slash):
    ymd = date_slash.replace("/", "")
    roc = f"{int(ymd[:4]) - 1911}/{ymd[4:6]}/{ymd[6:]}"
    return {
        "tpex": ("櫃買 全市場行情", scrape.TPEX_DQ + "?" + urlencode({"date": roc, "response": "json"}),
                 scrape.TPEX_HDR),
        "twse": ("證交所 三大法人", scrape.TWSE_BFI + "?" + urlencode(
            {"response": "json", "dayDate": ymd, "date": ymd, "type": "day"}), scrape.TWSE_HDR),
        "taifex": ("期交所 PC ratio 頁", "https://www.taifex.com.tw/cht/3/pcRatio", {"User-Agent": net.UA}),
    }


def once(host, family, addr, path, headers, limits=(10, 10, 30, 40)):
    """連一次, 分段計時。回傳 {"t": [連線, TLS, 等回應, 下載] (沒走到的是 None), "status", "size", "err", "at"}。"""
    out = {"t": [None] * 4, "status": "", "size": 0, "err": "", "at": ""}
    s = socket.socket(family, socket.SOCK_STREAM)
    ph = 0
    t = time.monotonic()
    try:
        s.settimeout(limits[0])
        s.connect(addr)
        now = time.monotonic(); out["t"][0] = now - t; t = now
        ph = 1
        s.settimeout(limits[1])
        s = CTX.wrap_socket(s, server_hostname=host)
        now = time.monotonic(); out["t"][1] = now - t; t = now
        ph = 2
        req = f"GET {path} HTTP/1.1\r\nHost: {host}\r\n"
        req += "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        req += "Accept-Encoding: gzip\r\nConnection: close\r\n\r\n"
        s.sendall(req.encode("latin1"))
        s.settimeout(limits[2])
        b = s.recv(65536)
        now = time.monotonic(); out["t"][2] = now - t; t = now
        if not b:
            raise ConnectionError("對方沒回任何東西就關閉連線")
        out["status"] = b.split(b"\r\n", 1)[0].decode("latin1")[:32]
        ph = 3
        n = len(b)
        end = time.monotonic() + limits[3]
        s.settimeout(limits[3])
        while True:
            c = s.recv(65536)
            if not c:
                break
            n += len(c)
            if time.monotonic() > end:
                raise TimeoutError("下載超過時限")
        out["t"][3] = time.monotonic() - t
        out["size"] = n
    except Exception as e:      # noqa: BLE001
        out["err"] = f"{type(e).__name__}: {e}"[:70]
        out["at"] = PHASES[ph]
        out["t"][ph] = time.monotonic() - t
    finally:
        try:
            s.close()
        except Exception:       # noqa: BLE001
            pass
    return out


def fmt(r):
    cells = []
    for i, v in enumerate(r["t"]):
        cells.append("   —  " if v is None else f"{v:6.2f}")
    total = sum(v for v in r["t"] if v is not None)
    if r["err"]:
        res = f"✗ 卡在「{r['at']}」: {r['err']}"
    else:
        res = f"{r['status']}  {r['size'] // 1024} KB"
    return "  ".join(cells) + f"  {total:6.2f}  {res}"


def probe(key, title, url, headers, rounds, burst, max_addrs=3):
    u = urlsplit(url)
    host = u.hostname
    path = u.path + ("?" + u.query if u.query else "")
    print(f"\n== {title}  {host} ==")
    t = time.monotonic()
    try:
        infos = socket.getaddrinfo(host, u.port or 443, type=socket.SOCK_STREAM)
    except Exception as e:      # noqa: BLE001
        print(f"  DNS 解析失敗: {e}")
        return {"host": host, "ok": 0, "bad": 0, "addrs": 0, "note": "DNS 解析失敗"}
    addrs = []
    for fam, _, _, _, sa in infos:
        if (fam, sa) not in addrs:
            addrs.append((fam, sa))
    print(f"  DNS ({time.monotonic() - t:.2f}s) 解析出 {len(addrs)} 個位址: "
          + ", ".join(f"{sa[0]} ({'IPv6' if fam == socket.AF_INET6 else 'IPv4'})" for fam, sa in addrs))
    if max_addrs and len(addrs) > max_addrs:
        print(f"  (只測前 {max_addrs} 個, 不要一次對人家發太多請求)")
        addrs = addrs[:max_addrs]
    print(f"  {'位址':<40}{'次':>2}  {'連線':>4}  {' TLS':>5}  {'等回應':>4}  {'下載':>4}  {'合計':>4}  結果")
    ok = bad = 0
    stuck = {}
    results = {a: [None] * rounds for a in addrs}

    def run_addr(fam, sa):
        for i in range(rounds):
            results[(fam, sa)][i] = once(host, fam, sa, path, headers)
            time.sleep(0.5)

    ths = [threading.Thread(target=run_addr, args=a, daemon=True) for a in addrs]
    for th in ths:
        th.start()
    for th in ths:
        th.join()
    for fam, sa in addrs:
        for i, r in enumerate(results[(fam, sa)]):
            print(f"  {sa[0]:<40}{i + 1:>2}  {fmt(r)}")
            if r["err"]:
                bad += 1
                stuck[r["at"]] = stuck.get(r["at"], 0) + 1
            else:
                ok += 1
    if burst and addrs:
        fam, sa = next((a for a in addrs if a[0] == socket.AF_INET), addrs[0])
        res = [None] * burst

        def one(i):
            res[i] = once(host, fam, sa, path, headers)

        ths = [threading.Thread(target=one, args=(i,), daemon=True) for i in range(burst)]
        for th in ths:
            th.start()
        for th in ths:
            th.join()
        print(f"  同時 {burst} 份 → {sa[0]}:")
        for i, r in enumerate(res):
            print(f"  {'':<40}{i + 1:>2}  {fmt(r)}")
            if r["err"]:
                bad += 1
                stuck[r["at"]] = stuck.get(r["at"], 0) + 1
            else:
                ok += 1
    note = "全部成功" if not bad else "失敗的卡在: " + "、".join(f"{k} {v} 次" for k, v in stuck.items())
    print(f"  → 成功 {ok} 次, 失敗 {bad} 次。{note}")
    return {"host": host, "ok": ok, "bad": bad, "addrs": len(addrs), "note": note}


def tpex_variants(dates):
    """櫃買行情的幾種查法比一比: 回應多大、等多久、我們要的那幾檔的值是不是一樣。只讀。
    起因 (2026/12/23): 現行查法連權證都回 (約 1 萬列, 傳輸 355 KB), 而櫃買每條連線的下載速度只有每秒幾十 KB。"""
    sm = scrape.load_json("stock_map.json", {})
    need = {str(e.get("sid")) for e in sm.values() if isinstance(e, dict) and e.get("sid")}
    host = urlsplit(scrape.TPEX_DQ).hostname
    base = "https://" + host
    cands = [
        ("dailyQuotes (現行)",     scrape.TPEX_DQ, {}),
        ("dailyQuotes type=EW",    scrape.TPEX_DQ, {"type": "EW"}),
        ("dailyQuotes type=EW id", scrape.TPEX_DQ, {"type": "EW", "id": ""}),
        ("otc type=EW",            base + "/www/zh-tw/afterTrading/otc", {"type": "EW"}),
        ("otc (不帶 type)",        base + "/www/zh-tw/afterTrading/otc", {}),
    ]
    try:
        fam, sa = next((f, a) for f, _, _, _, a in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
                       if f == socket.AF_INET)
    except Exception as e:      # noqa: BLE001
        print(f"  DNS 解析失敗: {e}")
        return
    print(f"\n== 櫃買行情: 幾種查法比較 (我們用得到的證券代號共 {len(need)} 個, 含上市) ==")
    for d in dates:
        ymd = d.replace("/", "")
        roc = f"{int(ymd[:4]) - 1911}/{ymd[4:6]}/{ymd[6:]}"
        print(f"\n  --- {d} ---")
        print(f"  {'查法':<26}{'傳輸':>8}{'等回應':>7}{'下載':>7}{'解開後':>9}{'列數':>7}{'用得到':>6}  與現行查法比")
        ref = None
        for name, url, extra in cands:
            q = dict({"date": roc}, **extra, response="json")
            u = urlsplit(url)
            # 計時: 同時發 2 份, 取先完成的 (單一連線常卡住, 見 probe)
            res = [None, None]

            def one(i, path=u.path + "?" + urlencode(q)):
                res[i] = once(host, fam, sa, path, scrape.TPEX_HDR)

            ths = [threading.Thread(target=one, args=(i,), daemon=True) for i in range(2)]
            for th in ths:
                th.start()
            for th in ths:
                th.join()
            good = sorted((r for r in res if r and not r["err"]), key=lambda r: sum(v for v in r["t"] if v))
            tm = (f"{good[0]['size'] // 1024:>6} KB{good[0]['t'][2]:>8.2f}{good[0]['t'][3]:>8.2f}" if good
                  else f"{'(2 份都卡住)':>24}")
            # 內容: 走正式的連線層
            try:
                txt = net.request(url, params=q, headers=dict({"User-Agent": scrape.BROWSER_UA}, **scrape.TPEX_HDR),
                                  timeout=45, deadline=75, hedge=(4, 6, 2), cache=False, label="櫃買 查法比較")
                obj = json.loads(txt)
            except Exception as e:      # noqa: BLE001
                print(f"  {name:<26}{tm}  內容取不到: {type(e).__name__}: {str(e)[:60]}")
                continue
            tbs = obj.get("tables") if isinstance(obj, dict) else None
            rows = len((tbs or [{}])[0].get("data") or []) if tbs else 0
            out, names, st = scrape.parse_tpex_quotes(obj, ymd) if isinstance(obj, dict) else ({}, {}, "?")
            mine = {k: v for k, v in out.items() if k in need}
            if ref is None:
                ref = mine
                cmp_ = f"(基準) 狀態 {st}"
            else:
                diff = [k for k in sorted(set(ref) | set(mine)) if ref.get(k) != mine.get(k)]
                cmp_ = ("完全相同" if not diff else f"不同 {len(diff)} 檔: " + " ".join(
                    f"{k}:{ref.get(k)}→{mine.get(k)}" for k in diff[:3])) + f" · 狀態 {st}"
            print(f"  {name:<26}{tm}{len(txt) // 1024:>8} KB{rows:>7}{len(mine):>6}  {cmp_}")
            if tbs and not out:
                print(f"      欄位: {(tbs[0].get('fields') or [])[:12]}")
            time.sleep(0.5)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", choices=["tpex", "twse", "taifex", "all"], default="all")
    ap.add_argument("--rounds", type=int, default=3, help="每個位址連幾次 (預設 3)")
    ap.add_argument("--burst", type=int, default=3, help="同時發幾份 (預設 3; 0 = 不測)")
    ap.add_argument("--max-addrs", type=int, default=3, help="每個網站最多測幾個位址 (預設 3; 0 = 全部)")
    ap.add_argument("--date", help="查詢用的日期 YYYY/MM/DD (預設 = 資料庫最新日)")
    ap.add_argument("--no-variants", action="store_true", help="不做「櫃買行情幾種查法比較」")
    ap.add_argument("--variants-only", action="store_true", help="只做「櫃買行情幾種查法比較」")
    ap.add_argument("--old-date", default="2018/12/24", help="查法比較時另外比一個舊日期 (預設 2018/12/24)")
    a = ap.parse_args()
    date = a.date
    if not date:
        try:
            with open(os.path.join(scrape.DATA, "index.json"), encoding="utf-8") as f:
                date = json.load(f).get("latest_date")
        except Exception:       # noqa: BLE001
            date = None
    date = date or scrape.now_taipei().strftime("%Y/%m/%d")
    print(f"連線診斷 (查詢日期 {date}; 台北 {scrape.now_taipei():%Y/%m/%d %H:%M:%S})")
    tg = targets(date)
    rows = []
    for key in ([] if a.variants_only else tg if a.host == "all" else [a.host]):
        title, url, headers = tg[key]
        rows.append((title, probe(key, title, url, headers, max(1, a.rounds), max(0, a.burst), max(0, a.max_addrs))))
    if a.variants_only or (not a.no_variants and a.host in ("tpex", "all")):
        tpex_variants([date] + ([a.old_date] if a.old_date and a.old_date != date else []))
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ and rows:
        with open(summ, "a", encoding="utf-8") as f:
            f.write("### 連線診斷\n\n| 來源 | 網站 | 位址數 | 成功 | 失敗 | 說明 |\n|---|---|---:|---:|---:|---|\n")
            for title, r in rows:
                f.write(f"| {title} | {r['host']} | {r['addrs']} | {r['ok']} | {r['bad']} | {r['note']} |\n")
            f.write("\n每一次連線的分段時間見 log。\n\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
