#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""某一個交易日的資料「重抓前 vs 重抓後」逐項比對 (只讀, 不改任何資料)。

用途: 確認一次抓取 (或改版後的抓取程式) 產生的內容, 與原本存在 repo 裡的是否相同。
daily.yml 手動觸發時填 dry_run=yes 就會用到: 先記下現有資料 → 照常抓取 → 比對 → 不 commit。

    python tools/daycheck.py snapshot [--date YYYY/MM/DD] --out before.json     # 抓取之前
    python tools/daycheck.py compare  --snap before.json                        # 抓取之後

比對的項目 (全部只看那一天):
    stocks / kline / fkline          個股期貨部位、現股日K、股期日K — 每個代號一筆
    options_foreign 等六個單檔       records[日期]
    large_fut_index/<年>、txk/<年>   records[日期] — 每個契約 / 商品一筆
    flash                            盤後籌碼快報 days[日期] — 每個區塊一筆
    rank                             排行原始資料 (只有那一天是最新交易日時) — 每個代號一筆
    status                           index.json 裡那一天的來源狀態

結果印成一張表; 在 GitHub Actions 裡另外標成 notice (不必翻 log 就看得到)。
結束碼一律 0 — 「不同」不一定是錯 (來源在盤後會修正數字、補上晚公布的項目), 要由人判讀。
"""
import os, sys, json, argparse

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
import datastore        # noqa: E402
import scrape           # noqa: E402

SINGLES = ["options_foreign", "options_dealer", "foreign_fut_spot", "large_opt", "large_fut_txf", "txf"]


def _load(path):
    """讀 JSON; 不存在回 None。sparse checkout 沒取出的檔會先向 git 要 (scrape.load_json)。"""
    return scrape.load_json(path, None)


def collect(date_slash):
    """那一天的所有資料 → {項目: {鍵: 值}} (值都是可以直接比較的 JSON 物件)。"""
    D = date_slash
    data = scrape.DATA
    out = {}
    for kind in datastore.KINDS:
        if datastore.classic_present(kind):          # 還沒搬成一天一檔 (或搬到一半)
            allrec = datastore.load_kind(kind, start=D, end=D)
            out[kind] = {c: r[D] for c, r in allrec.items() if D in r}
        else:
            out[kind] = datastore.read_day(kind, D) or {}
    for name in SINGLES:
        doc = _load(os.path.join(data, f"{name}.json")) or {}
        rec = (doc.get("records") or {}).get(D)
        out[name] = {} if rec is None else (rec if isinstance(rec, dict) else {"value": rec})
    for name, sub in (("large_fut_index", "large_fut_index"), ("txk", "txk")):
        doc = _load(os.path.join(data, sub, f"{D[:4]}.json")) or {}
        out[name] = (doc.get("records") or {}).get(D) or {}
    flash = _load(os.path.join(data, "flash.json")) or {}
    out["flash"] = (flash.get("days") or {}).get(D) or {}
    rank = _load(os.path.join(data, "rank.json")) or {}
    out["rank"] = {r["code"]: r for r in rank.get("rows", [])} if rank.get("date") == D else {}
    idx = _load(os.path.join(data, "index.json")) or {}
    out["status"] = (idx.get("status_log") or {}).get(D) or {}
    return out


def _short(v, n=110):
    s = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    return s if len(s) <= n else s[:n] + "…"


def _where(a, b, path=""):
    """兩個值第一處不同的地方 (給人看的簡短描述)。"""
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b), key=str):
            if k not in a:
                return f"{path}.{k}: (無) → {_short(b[k], 50)}"
            if k not in b:
                return f"{path}.{k}: {_short(a[k], 50)} → (無)"
            if a[k] != b[k]:
                return _where(a[k], b[k], f"{path}.{k}")
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            if x != y:
                return _where(x, y, f"{path}[{i}]")
    return f"{path or '值'}: {_short(a, 50)} → {_short(b, 50)}"


def compare(before, after):
    """回傳 [(項目, 之前筆數, 之後筆數, 相同, 不同[], 新增[], 消失[])]"""
    rows = []
    for item in sorted(set(before) | set(after), key=lambda k: (k == "status", k)):
        a, b = before.get(item) or {}, after.get(item) or {}
        same = [k for k in a if k in b and a[k] == b[k]]
        diff = sorted(k for k in a if k in b and a[k] != b[k])
        add = sorted(k for k in b if k not in a)
        gone = sorted(k for k in a if k not in b)
        rows.append((item, len(a), len(b), len(same), diff, add, gone))
    return rows


def report(D, before, after):
    rows = compare(before, after)
    notice = []
    print(f"=== {D} 重抓前後比對 ===")
    print(f"{'項目':<18}{'之前':>6}{'之後':>6}{'相同':>6}{'不同':>6}{'新增':>6}{'消失':>6}")
    for item, na, nb, ns, diff, add, gone in rows:
        print(f"{item:<20}{na:>6}{nb:>6}{ns:>6}{len(diff):>6}{len(add):>6}{len(gone):>6}")
        if diff or add or gone:
            notice.append(f"{item}: 相同 {ns} / 不同 {len(diff)} / 新增 {len(add)} / 消失 {len(gone)}")
    for item, na, nb, ns, diff, add, gone in rows:
        a, b = before.get(item) or {}, after.get(item) or {}
        for k in diff[:6]:
            print(f"  [{item}] {k} 不同 — {_where(a[k], b[k])}")
        if len(diff) > 6:
            print(f"  [{item}] … 另有 {len(diff) - 6} 筆不同: {' '.join(map(str, diff[6:40]))}")
        if add:
            print(f"  [{item}] 新增 {len(add)}: {' '.join(map(str, add[:40]))}")
        if gone:
            print(f"  [{item}] 消失 {len(gone)}: {' '.join(map(str, gone[:40]))}")
    total = sum(r[3] for r in rows)
    if not notice:
        msg = f"{D}: 重抓結果與原本完全相同 ({total} 筆逐項比對)"
    else:
        msg = f"{D}: 重抓後有差異 — " + "; ".join(notice) + f" (其餘 {total} 筆相同)"
    print(msg)
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::notice title=重抓比對 {D}::{msg[:900]}")
        for item, na, nb, ns, diff, add, gone in rows:
            a, b = before.get(item) or {}, after.get(item) or {}
            ex = [f"{k} {_where(a[k], b[k])}" for k in diff[:4]]
            if add:
                ex.append("新增 " + " ".join(map(str, add[:25])))
            if gone:
                ex.append("消失 " + " ".join(map(str, gone[:25])))
            if ex:
                print(f"::notice title=重抓比對 {item}::" + (" | ".join(ex))[:900])
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as f:
            f.write(f"### {D} 重抓前後比對\n\n| 項目 | 之前 | 之後 | 相同 | 不同 | 新增 | 消失 |\n|---|---:|---:|---:|---:|---:|---:|\n")
            for item, na, nb, ns, diff, add, gone in rows:
                f.write(f"| {item} | {na} | {nb} | {ns} | {len(diff)} | {len(add)} | {len(gone)} |\n")
            f.write(f"\n{msg}\n")
    return bool(notice)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["snapshot", "compare"])
    ap.add_argument("--date", help="YYYY/MM/DD (snapshot 用; 留空 = 與每日抓取相同的目標日)")
    ap.add_argument("--out", help="snapshot 輸出檔")
    ap.add_argument("--snap", help="compare 用: snapshot 產生的檔")
    a = ap.parse_args()
    if a.mode == "snapshot":
        D = scrape.target_date(a.date, quiet=True)
        snap = {"date": D, "items": collect(D)}
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
        print(f"已記下 {D} 的現有資料: " + ", ".join(f"{k} {len(v)}" for k, v in snap["items"].items()))
        return 0
    with open(a.snap, encoding="utf-8") as f:
        snap = json.load(f)
    D = snap["date"]
    report(D, snap["items"], json.loads(json.dumps(collect(D))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
