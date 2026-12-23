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


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", choices=["tpex", "twse", "taifex", "all"], default="all")
    ap.add_argument("--rounds", type=int, default=3, help="每個位址連幾次 (預設 3)")
    ap.add_argument("--burst", type=int, default=3, help="同時發幾份 (預設 3; 0 = 不測)")
    ap.add_argument("--max-addrs", type=int, default=3, help="每個網站最多測幾個位址 (預設 3; 0 = 全部)")
    ap.add_argument("--date", help="查詢用的日期 YYYY/MM/DD (預設 = 資料庫最新日)")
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
    for key in (tg if a.host == "all" else [a.host]):
        title, url, headers = tg[key]
        rows.append((title, probe(key, title, url, headers, max(1, a.rounds), max(0, a.burst), max(0, a.max_addrs))))
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as f:
            f.write("### 連線診斷\n\n| 來源 | 網站 | 位址數 | 成功 | 失敗 | 說明 |\n|---|---|---:|---:|---:|---|\n")
            for title, r in rows:
                f.write(f"| {title} | {r['host']} | {r['addrs']} | {r['ok']} | {r['bad']} | {r['note']} |\n")
            f.write("\n每一次連線的分段時間見 log。\n\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
