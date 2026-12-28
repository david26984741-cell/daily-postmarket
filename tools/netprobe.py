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
    """櫃買行情的兩種查法比一比: 回應多大、等多久、每一檔的值是不是一樣。只讀。
    起因 (2026/12/23 實測): 現行的「上櫃股票行情」(dailyQuotes) 連權證都回 —— 1 萬多列、約 2 MB,
    而櫃買每條連線的下載速度常常只有每秒幾十 KB; 「每日收盤行情 (不含定價)」(otc, type=EW) 只有 1 千列上下。
    兩張表的口徑不一定相同 (後者不含盤後定價), 所以要逐檔比過才知道能不能換。

    結論 (2026/12/23 真機, 5 個日期 2018~2026, 每天 762~982 檔): 開高低收每一檔都相同, 但成交股數幾乎每一檔都不同 ——
    otc 那張只算整張 (不含零股與盤後定價), 例 00679B 7,509,239 vs 7,393,000。現有資料的成交量是 dailyQuotes 的口徑,
    所以**不能換** (換了成交量會與歷史資料對不起來)。只需要價格的場合才可以用 otc。這個比較留著, 來源改版時可以重比。"""
    sm = scrape.load_json(os.path.join(scrape.DATA, "stock_map.json"), {})
    need = {str(e.get("sid")) for e in sm.values() if isinstance(e, dict) and e.get("sid")}
    host = urlsplit(scrape.TPEX_DQ).hostname
    cands = [
        ("dailyQuotes (現行)", scrape.TPEX_DQ, {}),
        ("otc type=EW",        "https://" + host + "/www/zh-tw/afterTrading/otc", {"type": "EW"}),
    ]
    try:
        fam, sa = next((f, a) for f, _, _, _, a in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
                       if f == socket.AF_INET)
    except Exception as e:      # noqa: BLE001
        print(f"  DNS 解析失敗: {e}")
        return
    print(f"\n== 櫃買行情: 兩種查法比較 (位址 {sa[0]}; 我們用得到的證券代號共 {len(need)} 個, 含上市) ==")
    for di, d in enumerate(dates):
        ymd = d.replace("/", "")
        roc = f"{int(ymd[:4]) - 1911}/{ymd[4:6]}/{ymd[6:]}"
        print(f"\n  --- {d} ---")
        ref = None
        for name, url, extra in cands:
            q = dict({"date": roc}, **extra, response="json")
            u = urlsplit(url)
            tm = ""
            if di == 0:             # 分段計時只做第一個日期 (少打一點): 同時發 2 份, 看先完成的那一份
                res = [None, None]

                def one(i, path=u.path + "?" + urlencode(q)):
                    res[i] = once(host, fam, sa, path, scrape.TPEX_HDR)

                ths = [threading.Thread(target=one, args=(i,), daemon=True) for i in range(2)]
                for th in ths:
                    th.start()
                for th in ths:
                    th.join()
                good = sorted((r for r in res if r and not r["err"]), key=lambda r: sum(v for v in r["t"] if v))
                tm = (f"傳輸 {good[0]['size'] // 1024} KB, 等回應 {good[0]['t'][2]:.2f}s, 下載 {good[0]['t'][3]:.2f}s; "
                      if good else "分段計時: 2 份都卡住; ")
            t0 = time.monotonic()
            try:                    # 內容: 走正式的連線層
                txt = net.request(url, params=q, headers=scrape.TPEX_HDR, timeout=45, deadline=75,
                                  hedge=(4, 6, 2), cache=False, label="櫃買 查法比較")
                obj = json.loads(txt)
            except Exception as e:      # noqa: BLE001
                print(f"  {name:<20} {tm}內容取不到: {type(e).__name__}: {str(e)[:60]}")
                continue
            el = time.monotonic() - t0
            tbs = obj.get("tables") if isinstance(obj, dict) else None
            rows = len((tbs or [{}])[0].get("data") or []) if tbs else 0
            out, _, st = scrape.parse_tpex_quotes(obj, ymd) if isinstance(obj, dict) else ({}, {}, "?")
            print(f"  {name:<20} {tm}解開後 {len(txt) // 1024} KB, {rows} 列, 有行情 {len(out)} 檔, "
                  f"其中我們用得到 {len(set(out) & need)} 檔 (狀態 {st}, 正式連線層 {el:.1f}s)")
            if tbs and not out:
                print(f"      欄位: {(tbs[0].get('fields') or [])[:12]}")
            if ref is None:
                ref = out
                continue
            both = sorted(set(ref) & set(out))
            px = [k for k in both if ref[k][:4] != out[k][:4]]
            vol = [k for k in both if ref[k][4] != out[k][4]]
            mine = sorted((set(ref) | set(out)) & need)
            bad = [k for k in mine if ref.get(k) != out.get(k)]
            print(f"      兩邊都有 {len(both)} 檔: 開高低收不同 {len(px)} 檔, 成交股數不同 {len(vol)} 檔; "
                  f"只有現行查法有 {len(set(ref) - set(out))} 檔, 只有這個查法有 {len(set(out) - set(ref))} 檔")
            print(f"      我們用得到的 {len(mine)} 檔: " + ("每一檔五個值都相同" if not bad else f"不同 {len(bad)} 檔"))
            for k in (bad + [k for k in px + vol if k not in bad])[:8]:
                print(f"        {k}: 現行 {ref.get(k)}  這個查法 {out.get(k)}")
            time.sleep(0.5)


RACE = {"舊": dict(timeout=45, deadline=90, hedge=(4, 6, 2)),
        "新": dict(timeout=15, deadline=90, hedge=(4, 24, 2, 6))}


def tpex_race(date_slash, rounds):
    """櫃買行情: 兩種避險請求的參數輪流抓同一份資料, 比誰快。只讀。
    每一輪兩種各抓一次 (先後順序輪流對調), 並記下每一條連線什麼時候開、多久後成功 / 失敗。"""
    _, url, headers = targets(date_slash)["tpex"]
    print(f"\n== 櫃買行情: 舊 / 新 兩種抓法比較, {rounds} 輪 ==")
    real, took = net._once, {k: [] for k in RACE}
    for i in range(rounds):
        for name in (list(RACE) if i % 2 == 0 else list(RACE)[::-1]):
            conns, t0 = [], time.monotonic()

            def traced(*a, _c=conns, _t0=t0):
                c = [time.monotonic() - _t0, None, "未完"]
                _c.append(c)
                try:
                    r = real(*a)
                    c[2] = "成功"
                    return r
                except Exception as e:      # noqa: BLE001
                    c[2] = str(e)[:30]
                    raise
                finally:
                    c[1] = time.monotonic() - _t0 - c[0]

            net._once = traced
            try:
                n = len(net.request(url, headers=headers, cache=False, label=f"race {name}", **RACE[name]))
                res = f"成功 {n // 1024} KB"
            except Exception as e:          # noqa: BLE001
                res = f"失敗 {str(e)[:40]}"
            finally:
                net._once = real
            el = time.monotonic() - t0
            took[name].append((el, res[:2] == "成功"))
            print(f"  {scrape.now_taipei():%H:%M:%S} 第{i + 1:>2}輪 {name} {el:6.1f}s  {res}  連線: "
                  + "; ".join(f"@{a:.0f}s→" + (f"{b:.1f}s {s}" if b is not None else s) for a, b, s in conns))
            time.sleep(2)
    for k, v in took.items():
        ts = sorted(x for x, _ in v)
        print(f"  {k}: 成功 {sum(ok for _, ok in v)}/{len(v)}, 中位 {ts[len(ts) // 2]:.1f}s, 最久 {ts[-1]:.1f}s, "
              f"平均 {sum(ts) / len(ts):.1f}s, 超過 25 秒 {sum(x > 25 for x in ts)} 次")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", choices=["tpex", "twse", "taifex", "all"], default="all")
    ap.add_argument("--rounds", type=int, default=3, help="每個位址連幾次 (預設 3)")
    ap.add_argument("--burst", type=int, default=3, help="同時發幾份 (預設 3; 0 = 不測)")
    ap.add_argument("--max-addrs", type=int, default=3, help="每個網站最多測幾個位址 (預設 3; 0 = 全部)")
    ap.add_argument("--date", help="查詢用的日期 YYYY/MM/DD (預設 = 資料庫最新日)")
    ap.add_argument("--variants", action="store_true", help="另外做「櫃買行情兩種查法比較」(平常不必, 結論見 CLAUDE.md)")
    ap.add_argument("--variants-only", action="store_true", help="只做「櫃買行情兩種查法比較」")
    ap.add_argument("--race", type=int, default=0, help="只做「櫃買行情舊 / 新抓法比較」, 填幾輪")
    ap.add_argument("--old-date", default="2026/03/17,2024/08/05,2021/05/12,2018/12/24",
                    help="查法比較時另外比的舊日期, 逗號分隔")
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
    if a.race:
        tpex_race(date, a.race)
        return 0
    tg = targets(date)
    rows = []
    for key in ([] if a.variants_only else tg if a.host == "all" else [a.host]):
        title, url, headers = tg[key]
        rows.append((title, probe(key, title, url, headers, max(1, a.rounds), max(0, a.burst), max(0, a.max_addrs))))
    if a.variants_only or a.variants:
        tpex_variants([date] + [x for x in (a.old_date or "").split(",") if x and x != date])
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
