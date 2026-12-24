#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""資料修補 — 盤點個股三組資料的破洞, 並向來源補抓。

    stocks   個股期貨部位 (期交所大額交易人)
    kline    現股日K       (證交所 + 櫃買)
    fkline   股期近月日K   (期交所每日行情)

用法:
    python tools/repair.py                        盤點 (只讀、不連線): 每一組缺了哪些日子、各缺幾筆
    python tools/repair.py --fix kline            補現股日K   (一天兩個請求: 證交所、櫃買)
    python tools/repair.py --fix fkline           補股期日K   (一天一個請求: 期交所「全部契約」)
    python tools/repair.py --fix stocks           補部位      (與 tools/backfill.py 同一條路: scrape.run)
    python tools/repair.py --fix all              三組都補
    python tools/repair.py --verify kline --sample 30     抽查: 隨機挑 30 天, 把現有的每一筆跟來源比對 (只讀, 不寫)
    python tools/repair.py --verify all --start 2026/12/01 --end 2026/12/23       指定期間逐日比對
  選項:
    --start / --end   只處理這段日期 (YYYY/MM/DD)
    --limit N         最多處理 N 天 (預設不限; 由最近的日子往回補)
    --sleep S         每天之間停幾秒 (預設 1.0)
    --minor           連「零星缺」(只缺幾筆) 的日子也去問來源 (預設只處理整天缺 / 大量缺)
    --overwrite       kline / fkline: 來源的值與現有的不同時, 改用來源的值 (預設只補缺的, 既有的值不動)
    --recheck         已經向來源確認過的日子也重新處理
    --sample N        抽查時隨機挑 N 天 (不給 = 期間內每一天); --seed 可重現同一批日子

怎麼判斷「缺」:
  · 行事曆 = 任何一組資料有記錄的日子 (指數期貨大額交易人 2004 年起每個交易日都有, 最完整)。
    行事曆上有、這一組卻整天沒有 → 「整天缺」。
  · 某代號在這一天的前 5 個交易日與後 5 個交易日都出現過, 這一天卻沒有 → 算缺一筆。
    一天缺很多筆 → 「大量缺」(例: 現股日K 抓到上櫃、沒抓到上市, 一次少 190~290 檔);
    只缺幾筆 → 「零星缺」(多半是真的: 暫停交易、當天沒成交)。
  · 最新一天不在這裡判斷 — 它由每日排程自己負責 (index.json 的 status / retry)。

補的時候只補「前後都有、當天沒有」的代號 (不會替晚掛牌的標的憑空生出早年的孤立記錄)。
向來源確認過、來源也沒有的, 記在 data/days/<組>/_checked.json, 之後盤點不再列為待補。

這支會寫 data/ — 請由 workflow「資料修補」執行 (跑完自動 commit、部署、重算還原因子),
不要在自己電腦上跑完再手動 commit (data/ 是排程機器人的地盤, 見 CLAUDE.md)。
"""
import os, sys, json, time, random, argparse

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
import net              # noqa: E402
import datastore        # noqa: E402
import scrape           # noqa: E402

W = 5                                   # 前後各看幾個交易日
TITLE = {"stocks": "個股期貨部位", "kline": "現股日K", "fkline": "股期近月日K"}
# 一天缺幾筆以上算「大量缺」: (至少幾筆, 至少占應有的比例)
# 股期日K 只列當天有成交的契約, 冷門契約本來就時有時無 → 門檻拉高, 免得把正常情況當破洞。
MAJOR = {"stocks": (5, 0.0), "kline": (5, 0.0), "fkline": (10, 0.15)}
ISLAND_GAP = 20                         # 連續缺這麼多個交易日 → 視為「之前是零星的早期資料」, 不算破洞


def log(msg):
    print(msg, flush=True)


# ------------------------------------------------------------------ 讀
def calendar():
    """確定有開盤的日子: 指數期貨大額交易人 + 指數期貨日K 有記錄的日期。"""
    days = set()
    for sub in ("large_fut_index", "txk"):
        root = os.path.join(scrape.DATA, sub)
        for fn in (sorted(os.listdir(root)) if os.path.isdir(root) else ()):
            if fn.endswith(".json") and fn[:4].isdigit():
                days.update(scrape.load_json(os.path.join(root, fn), {}).get("records") or {})
    return days


def presence(kind):
    """{日期: set(代號)} — 這一組資料每天有哪些代號 (新舊兩種存放格式都能讀)。"""
    if datastore.classic_present(kind):
        out = {}
        for code, recs in datastore.load_kind(kind, raw=True).items():
            for d in recs:
                out.setdefault(d, set()).add(code)
        return out
    return {d: set(datastore.read_day(kind, d, raw=True) or {}) for d in datastore.dates(kind)}


def rows_on(kind, days):
    """{日期: {代號: 值 (與日檔相同的存放格式)}} — 只取指定的那幾天。新舊兩種存放格式都能讀
    (兩邊都有同一筆時以日檔為準, 與 datastore.load_kind 的規則相同)。"""
    have = set(datastore.dates(kind))
    out = {d: dict(datastore.read_day(kind, d, raw=True) or {}) if d in have else {} for d in days}
    want = set(days)
    for code, doc in datastore._classic_docs(kind):
        recs = doc.get("records") or {}
        for d in want & recs.keys():
            out[d].setdefault(code, datastore._enc(kind, recs[d]))
    return out


def checked_path(kind):
    return os.path.join(datastore.DAYS, kind, "_checked.json")


def load_checked(kind):
    return scrape.load_json(checked_path(kind), {})


def save_checked(kind, doc):
    text = "{\n" + ",\n".join(f"{json.dumps(d)}:{json.dumps(doc[d], ensure_ascii=False, separators=(',', ':'))}"
                              for d in sorted(doc)) + "\n}\n"
    datastore.write_text(checked_path(kind), text)


# ------------------------------------------------------------------ 盤點
def survey(kind, cal, pres=None):
    """回傳 dict:
         days     這一組「應該有」的每一天 (連續區間內, 由舊到新)
         island   連續區間之前的零星早期日子 (不檢查)
         gaps     {日期: {"exp": 應有的代號, "miss": 缺的代號, "whole": 是否整天缺, "level": "whole"|"major"|"minor"}}
    """
    pres = presence(kind) if pres is None else pres
    if not pres:
        return {"days": [], "island": [], "gaps": {}, "pres": pres}
    first = min(pres)
    days = sorted(d for d in (set(pres) | cal) if d >= first)
    # 連續區間的起點: 最後一段「連續 ISLAND_GAP 個交易日以上都沒資料」之後的第一天
    start_i, run = 0, 0
    for i, d in enumerate(days):
        if d in pres:
            if run >= ISLAND_GAP:
                start_i = i
            run = 0
        else:
            run += 1
    island = [d for d in days[:start_i] if d in pres]
    days = days[start_i:]
    if days and days[-1] not in pres:
        days = days[:-1]                # 行事曆上最新的那一天還沒進來 → 那是每日排程的事, 不算破洞
    # 前後各 W 個「有資料的日子」當基準 (中間隔著整天缺的日子也照樣往外找)
    has = [d for d in days if d in pres]
    pos = {d: i for i, d in enumerate(has)}
    lo, pct = MAJOR[kind]
    gaps = {}
    nb = 0                              # 目前這一天之前, 有資料的日子有幾個
    for d in days:
        whole = d not in pres
        before_days = has[max(0, nb - W):nb]
        after_days = has[nb:nb + W] if whole else has[pos[d] + 1:pos[d] + 1 + W]
        before = set().union(*(pres[x] for x in before_days)) if before_days else set()
        after = set().union(*(pres[x] for x in after_days)) if after_days else set()
        if len(before_days) < W:
            exp = after                 # 最前面幾天沒有足夠的「之前」可比 → 以之後為準
        elif not after_days:
            exp = before if whole else set()     # 最後面: 整天缺的以之前為準; 有資料的最新一天不判斷
        else:
            exp = before & after
        if not whole:
            nb += 1
        miss = exp - pres.get(d, set())
        if not (miss or whole):
            continue
        if whole:
            level = "whole"
        elif len(miss) >= lo and len(miss) >= pct * max(1, len(exp)):
            level = "major"
        else:
            level = "minor"
        gaps[d] = {"exp": exp, "miss": miss, "whole": whole, "level": level}
    return {"days": days, "island": island, "gaps": gaps, "pres": pres}


def todo(sv, checked, minor=False, recheck=False, start=None, end=None):
    """要去問來源的日子 (由新到舊)。"""
    out = []
    for d, g in sv["gaps"].items():
        if (start and d < start) or (end and d > end):
            continue
        if g["level"] == "minor" and not minor:
            continue
        c = checked.get(d)
        if c and not recheck and len(g["miss"]) <= c.get("left", 0):
            continue                    # 問過了, 來源也沒有
        out.append(d)
    return sorted(out, reverse=True)


def _span(ds, n=8):
    ds = sorted(ds)
    return "、".join(ds[:n]) + (f" … 等 {len(ds)} 天" if len(ds) > n else "")


def audit(kinds, cal, a):
    """印出盤點結果。回傳 {kind: survey}。"""
    out = {}
    rows = []
    for kind in kinds:
        sv = out[kind] = survey(kind, cal)
        days, gaps = sv["days"], sv["gaps"]
        if not days:
            log(f"=== {TITLE[kind]} ({kind}): 沒有資料 ===")
            continue
        checked = load_checked(kind)
        lv = {k: sorted(d for d, g in gaps.items() if g["level"] == k) for k in ("whole", "major", "minor")}
        nmiss = {k: sum(len(gaps[d]["miss"]) for d in lv[k]) for k in lv}
        pend = todo(sv, checked, minor=a.minor, recheck=a.recheck, start=a.start, end=a.end)
        done = [d for d in gaps if d in checked]
        log(f"=== {TITLE[kind]} ({kind}): {days[0]} ~ {days[-1]}, 應有 {len(days)} 個交易日, "
            f"實有 {sum(1 for d in days if d in sv['pres'])} 天 ===")
        if sv["island"]:
            log(f"  (另有 {len(sv['island'])} 天零星的早期資料 {_span(sv['island'], 4)}, 不在連續區間內, 不檢查)")
        if lv["whole"]:
            log(f"  整天缺 {len(lv['whole'])} 天 (應有約 {nmiss['whole']} 筆): {_span(lv['whole'])}")
        if lv["major"]:
            log(f"  大量缺 {len(lv['major'])} 天 (共 {nmiss['major']} 筆): "
                + "、".join(f"{d}(缺{len(gaps[d]['miss'])}/{len(gaps[d]['exp'])})" for d in lv["major"][:6])
                + (f" … 等 {len(lv['major'])} 天" if len(lv["major"]) > 6 else ""))
            by_year = {}
            for d in lv["major"]:
                by_year[d[:4]] = by_year.get(d[:4], 0) + 1
            log("    各年天數: " + "  ".join(f"{y}:{n}" for y, n in sorted(by_year.items())))
        if lv["minor"]:
            log(f"  零星缺 {len(lv['minor'])} 天 (共 {nmiss['minor']} 筆; 多半是當天暫停交易或沒有成交)")
        if not gaps:
            log("  沒有發現破洞")
        if done:
            log(f"  其中 {len(done)} 天已向來源確認過 (來源也沒有 → 不再列為待補)")
        log(f"  → 待補 {len(pend)} 天" + (f": {_span(pend)}" if pend else ""))
        rows.append((kind, len(days), len(lv["whole"]), len(lv["major"]), nmiss["whole"] + nmiss["major"],
                     len(lv["minor"]), nmiss["minor"], len(done), len(pend)))
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ and rows:
        with open(summ, "a", encoding="utf-8") as f:
            f.write("### 資料盤點\n\n| 資料 | 交易日 | 整天缺 | 大量缺 (天) | 共缺 (筆) | 零星缺 (天) | 零星 (筆) | 已確認 | 待補 (天) |\n"
                    "|---|---:|---:|---:|---:|---:|---:|---:|---:|\n")
            for r in rows:
                f.write(f"| {TITLE[r[0]]} | " + " | ".join(str(x) for x in r[1:]) + " |\n")
            f.write("\n")
    return out


# ------------------------------------------------------------------ 補
def _same(cur, new):
    """兩筆日K 是否相同。數值相等即可 (12 與 12.0 視為相同); 舊的股期日K 只有 4 欄 (沒有成交量),
    所以只比兩邊都有的欄位。"""
    n = min(len(cur), len(new))
    return all(x == y for x, y in zip(cur[:n], new[:n]))


def _fill_bars(kind, d, g, got, a, book):
    """把來源的 got {代號: 日K} 補進這一天。回傳 (補了幾筆, 改了幾筆, 與來源不同的 [(代號, 現有, 來源)], 來源也沒有的代號)。"""
    cur = datastore.read_day(kind, d, raw=True) or {}
    add = sorted(c for c in g["miss"] if c in got and c not in cur)
    diff = sorted((c, cur[c], got[c]) for c in cur if c in got and not _same(cur[c], got[c]))
    left = sorted(c for c in g["miss"] if c not in got)
    for c in add:
        if kind == "fkline":
            book.put_fkline(d, c, got[c])
        else:
            book.put(kind, d, c, got[c])
    nfix = 0
    if a.overwrite:
        for c, _old, new in diff:
            if kind == "fkline":
                book.put_fkline(d, c, new)
            else:
                book.put(kind, d, c, new)
            nfix += 1
    return len(add), nfix, diff, left


def fix_kline(d, g, a, book):
    """回傳 (補了幾筆, 來源是否完整回答, 說明)。"""
    kmap, st = scrape.fetch_quotes(d.replace("/", ""))
    bad = [k for k, v in st.items() if v != "ok"]
    nadd, nfix, diff, left = _fill_bars("kline", d, g, kmap, a, book)
    note = []
    if bad:
        note.append("、".join(f"{k}{'沒有這一天' if st[k] == 'none' else '連不上'}" for k in bad))
    if diff:
        note.append(f"另有 {len(diff)} 筆現有的值與來源不同" + (", 已改用來源的值" if a.overwrite else " (沒有動)")
                    + ": " + "; ".join(f"{c} {o[:4]}→{n[:4]}" for c, o, n in diff[:3]))
    if left and not bad:
        note.append(f"來源也沒有 {len(left)} 檔 ({' '.join(left[:8])}{'…' if len(left) > 8 else ''})")
    return nadd + nfix, not bad, "; ".join(note), len(left)


def fix_fkline(d, g, a, book):
    fk = scrape.fetch_fkline_day(d)
    if not fk:
        return 0, False, "期交所沒有回這一天的行情", len(g["miss"])
    nadd, nfix, diff, left = _fill_bars("fkline", d, g, fk, a, book)
    note = []
    if diff:
        note.append(f"另有 {len(diff)} 筆現有的值與來源不同" + (", 已改用來源的值" if a.overwrite else " (沒有動)")
                    + ": " + "; ".join(f"{c} {o[:4]}→{n[:4]}" for c, o, n in diff[:3]))
    if left:
        note.append(f"來源也沒有 {len(left)} 檔 (當天沒有成交)")
    return nadd + nfix, True, "; ".join(note), len(left)


def fix_stocks(d, g, a):
    """重抓這一天的期交所資料 (scrape.run, 與 tools/backfill.py 同一條路)。來源的值會覆蓋現有的。"""
    before = datastore.read_day("stocks", d, raw=True) or {}
    ident = {c: (e.get("name"), e.get("sid")) for c, e in datastore.meta("stocks").items()}
    trading, _why = scrape.is_trading_day(d)
    scrape.run(d, no_retry=True, skip_kline=True, force_day=not trading)
    # 舊日子的 CSV 帶的是「當年」的商品名稱 → 既有代號的名稱 / 證券代號一律維持現在的 (只有全新的代號才用它的)。
    # 例外: 原本沒有證券代號、這次靠當年的現股名稱查到了 (多半是已下市的股期) → 留下查到的,
    # 與 stock_map.json 一致 (scrape.run 會把它寫進 stock_map)。
    m = datastore.meta("stocks")
    for c, (name, sid) in ident.items():
        if c not in m:
            continue
        keep_sid = sid or m[c].get("sid") or ""
        if (m[c].get("name"), m[c].get("sid") or "") != (name, keep_sid):
            datastore.note("stocks", c, name=name, sid=keep_sid)
    datastore.save_meta("stocks")
    st = str((scrape.LAST_RUN.get("status") or {}).get("stocks", ""))
    after = datastore.read_day("stocks", d, raw=True) or {}
    add = sorted(c for c in after if c not in before)
    chg = sorted(c for c in after if c in before and after[c] != before[c])
    ok = st.startswith("ok")
    left = sorted(c for c in g["miss"] if c not in after)
    note = []
    if not ok:
        note.append(f"期交所沒有回這一天的大額交易人資料 ({st or '無狀態'})")
    if chg:
        note.append(f"另有 {len(chg)} 檔的值與原本不同, 已改用來源的值 ({' '.join(chg[:8])}{'…' if len(chg) > 8 else ''})")
    if left and ok:
        note.append(f"來源也沒有 {len(left)} 檔 ({' '.join(left[:8])}{'…' if len(left) > 8 else ''})")
    return len(add) + len(chg), ok, "; ".join(note), len(left)


def fix(kind, sv, a):
    """補一組資料。回傳 (處理幾天, 補了幾筆, 來源沒回答的天數)。"""
    checked = load_checked(kind)
    days = todo(sv, checked, minor=a.minor, recheck=a.recheck, start=a.start, end=a.end)
    if a.limit and len(days) > a.limit:
        log(f"  待補 {len(days)} 天, 這次只處理最近的 {a.limit} 天 (--limit)")
        days = days[:a.limit]
    if not days:
        log(f"  {TITLE[kind]}: 沒有待補的日子")
        return 0, 0, 0
    log(f"--- 補 {TITLE[kind]}: {len(days)} 天 ({days[-1]} ~ {days[0]}) ---")
    today = scrape.now_taipei().strftime("%Y/%m/%d")
    ndone = nrec = nfail = 0
    for i, d in enumerate(days):
        g = sv["gaps"][d]
        t0 = time.time()
        try:
            if kind == "stocks":
                n, ok, note, left = fix_stocks(d, g, a)
            else:
                book = datastore.Book()
                n, ok, note, left = (fix_kline if kind == "kline" else fix_fkline)(d, g, a, book)
                book.flush()            # 一天落地一次: 中途被取消, 已補的也留得住
        except Exception as e:          # noqa: BLE001 — 一天失敗不擋其他天
            n, ok, note, left = 0, False, f"失敗: {type(e).__name__}: {e}", len(g["miss"])
        ndone += 1
        nrec += n
        if ok:
            checked[d] = {"at": today, "left": left}
            save_checked(kind, checked)
        else:
            nfail += 1
        head = "整天缺" if g["whole"] else f"缺 {len(g['miss'])}/{len(g['exp'])}"
        log(f"  [{i + 1}/{len(days)}] {d} ({head}) → 補 {n} 筆" + ("" if ok else "  ⚠ 來源沒有完整回答, 下次再試")
            + (f"  · {note}" if note else "") + f"  ({time.time() - t0:.1f}s)")
        if a.sleep and i + 1 < len(days):
            time.sleep(a.sleep)
    return ndone, nrec, nfail


# ------------------------------------------------------------------ 抽查 (與來源逐筆比對, 不寫入)
def source_day(kind, d):
    """向來源要這一天的資料。回傳 ({代號: 值 (與日檔相同的存放格式)}, 問題說明 或 None)。"""
    if kind == "kline":
        kmap, st = scrape.fetch_quotes(d.replace("/", ""))
        bad = [f"{k}{'沒有這一天' if v == 'none' else '連不上'}" for k, v in st.items() if v != "ok"]
        return kmap, ("、".join(bad) or None)
    if kind == "fkline":
        fk = scrape.fetch_fkline_day(d)
        return fk, (None if fk else "期交所沒有回這一天的行情")
    rows = scrape.fetch_taifex_csv("largeFut", d)
    if not scrape.csv_date_ok(rows, d):
        return {}, "期交所沒有回這一天的大額交易人資料"
    out = {}
    for code, g in scrape.parse_large_fut(rows).items():
        if scrape.is_stock_fut(code, g["name"] or ""):
            out[code] = datastore._enc("stocks", g["rows"])
    return out, None


def verify(kinds, a):
    """把現有資料跟來源逐筆比對。只讀。回傳有差異的筆數。"""
    rng = random.Random(a.seed)
    total_diff = 0
    table = []
    for kind in kinds:
        days = sorted(d for d in presence(kind) if (not a.start or d >= a.start) and (not a.end or d <= a.end))
        if a.sample and len(days) > a.sample:
            days = sorted(rng.sample(days, a.sample))
        if not days:
            log(f"--- 抽查 {TITLE[kind]}: 期間內沒有資料 ---")
            continue
        log(f"--- 抽查 {TITLE[kind]}: {len(days)} 天 ({days[0]} ~ {days[-1]}) ---")
        stored = rows_on(kind, days)
        nday = nsame = ndiff = nonly = nsrc = nfail = 0
        for i, d in enumerate(days):
            cur = stored[d]
            try:
                src, why = source_day(kind, d)
            except Exception as e:      # noqa: BLE001
                src, why = {}, f"失敗: {type(e).__name__}: {e}"
            if why:
                nfail += 1
                log(f"  {d}: ⚠ {why} — 這一天沒辦法比")
            else:
                nday += 1
                if kind == "stocks":
                    diff = sorted(c for c in cur if c in src and cur[c] != src[c])
                else:
                    diff = sorted(c for c in cur if c in src and not _same(cur[c], src[c]))
                only = sorted(c for c in cur if c not in src)           # 我們有、來源沒有
                # 來源有、我們沒有: 只有部位表有意義 (來源的清單就是當天全部的股期);
                # 現股行情是全市場、股期行情含指數與商品期貨, 多出來是正常的, 不計。
                extra = sorted(c for c in src if c not in cur) if kind == "stocks" else []
                nsame += len(cur) - len(diff) - len(only)
                ndiff += len(diff)
                nonly += len(only)
                nsrc += len(extra)
                if diff or only or extra:
                    msg = f"  {d}: 相同 {len(cur) - len(diff) - len(only)}"
                    if diff:
                        ex = "; ".join(f"{c} 現有 {json.dumps(cur[c], ensure_ascii=False)[:60]} 來源 "
                                       f"{json.dumps(src[c], ensure_ascii=False)[:60]}" for c in diff[:2])
                        msg += f" / 不同 {len(diff)} ({ex})"
                    if only:
                        msg += f" / 來源沒有 {len(only)} ({' '.join(only[:6])})"
                    if extra:
                        msg += f" / 來源有而我們沒有 {len(extra)} ({' '.join(extra[:6])})"
                    log(msg)
            if a.sleep and i + 1 < len(days):
                time.sleep(a.sleep)
        log(f"  {TITLE[kind]}: 比了 {nday} 天 — 相同 {nsame} 筆, 不同 {ndiff} 筆, 我們有而來源沒有 {nonly} 筆"
            + (f", 來源有而我們沒有 {nsrc} 筆" if kind == "stocks" else "")
            + (f"; {nfail} 天來源沒回答" if nfail else ""))
        total_diff += ndiff + nonly + nsrc
        table.append((kind, nday, nsame, ndiff, nonly, nsrc if kind == "stocks" else "—", nfail))
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ and table:
        with open(summ, "a", encoding="utf-8") as f:
            f.write("### 抽查 (現有資料 vs 來源)\n\n| 資料 | 比了幾天 | 相同 (筆) | 不同 (筆) | 我們有、來源沒有 | 來源有、我們沒有 | 來源沒回答 (天) |\n"
                    "|---|---:|---:|---:|---:|---:|---:|\n")
            for r in table:
                f.write(f"| {TITLE[r[0]]} | " + " | ".join(str(x) for x in r[1:]) + " |\n")
            f.write(f"\n隨機種子 {a.seed} (帶 --seed {a.seed} 可重現同一批日子)。\n\n")
    return total_diff


def refresh_index(changed):
    """補完後重建最新一天的排行 (近 30 日收盤 / 近 5 日成交金額可能用到剛補的日子)。"""
    idx = scrape.load_json(os.path.join(scrape.DATA, "index.json"), {})
    latest = idx.get("latest_date")
    if not latest:
        return
    status = (idx.get("status_log") or {}).get(latest) or {}
    stock_map = scrape.load_json(os.path.join(scrape.DATA, "stock_map.json"), {})
    scrape.update_index(latest, status, stock_map, changed=changed)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fix", choices=["kline", "fkline", "stocks", "all"], help="向來源補抓 (不給 = 只盤點)")
    ap.add_argument("--verify", choices=["kline", "fkline", "stocks", "all"], help="抽查: 現有資料與來源逐筆比對 (只讀)")
    ap.add_argument("--sample", type=int, default=0, help="抽查時隨機挑幾天 (0 = 期間內每一天)")
    ap.add_argument("--seed", type=int, default=None, help="抽查的隨機種子 (預設每次不同, 會印出來)")
    ap.add_argument("--kind", choices=list(datastore.KINDS), help="只盤點這一組 (預設三組都看)")
    ap.add_argument("--start", help="YYYY/MM/DD")
    ap.add_argument("--end", help="YYYY/MM/DD")
    ap.add_argument("--limit", type=int, default=0, help="每一組最多處理幾天 (0 = 不限)")
    ap.add_argument("--sleep", type=float, default=1.0, help="每天之間停幾秒")
    ap.add_argument("--minor", action="store_true", help="零星缺的日子也處理")
    ap.add_argument("--overwrite", action="store_true", help="kline/fkline: 與來源不同的既有值改用來源的")
    ap.add_argument("--recheck", action="store_true", help="已確認過的日子也重新處理")
    ap.add_argument("--strict", action="store_true",
                    help="--fix 時: 有日子來源沒有完整回答 → 結束碼 3 (每週排程用, 讓那次執行顯示失敗、GitHub 寄通知)")
    a = ap.parse_args()

    if a.fix and a.verify:
        ap.error("--fix 與 --verify 請分開執行")
    if datastore.is_sparse():           # 盤點要看全部歷史 → 精簡 checkout 時把 data/ 補齊
        datastore.materialize(["/data/"])
    if a.verify:
        if a.seed is None:
            a.seed = int(time.time()) % 100000
        kinds = list(datastore.KINDS) if a.verify == "all" else [a.verify]
        log(f"抽查: 隨機種子 {a.seed}")
        n = verify(kinds, a)
        log(net.summary())
        log(f"=== 抽查完成: {'沒有發現差異' if not n else f'有 {n} 筆與來源不一致, 見上面各行'} ===")
        return 0
    if a.fix:
        datastore.ensure_migrated(log)  # 寫入一律寫日檔; 還是舊格式就先搬 (只會發生一次)
    kinds = [a.fix] if a.fix in datastore.KINDS else ([a.kind] if a.kind and not a.fix else list(datastore.KINDS))
    cal = calendar()
    log(f"行事曆: {len(cal)} 個交易日 ({min(cal)} ~ {max(cal)})" if cal else "行事曆: 沒有資料")
    svs = audit(kinds, cal, a)
    if not a.fix:
        return 0

    del scrape.CHANGED[:]
    total = {"days": 0, "recs": 0, "fail": 0}
    for kind in kinds:
        nd, nr, nf = fix(kind, svs[kind], a)
        total["days"] += nd
        total["recs"] += nr
        total["fail"] += nf
    if total["recs"]:
        refresh_index(changed=True)
    log(f"=== 修補完成: 處理 {total['days']} 天, 補/改 {total['recs']} 筆"
        + (f", {total['fail']} 天來源沒有完整回答 (再跑一次會重試)" if total["fail"] else "") + " ===")
    log(net.summary())
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as f:
            f.write(f"### 修補結果\n\n處理 {total['days']} 天, 補/改 {total['recs']} 筆"
                    + (f", {total['fail']} 天來源沒有完整回答 (再跑一次會重試)" if total["fail"] else "")
                    + "。上面是修補前的盤點, 下面是修補後。\n\n")
    if total["days"]:
        log("--- 補完後重新盤點 ---")
        audit(kinds, cal, a)
    if a.strict and total["fail"]:
        log(f"✗ {total['fail']} 天來源沒有完整回答 → 結束碼 3 (已補到的照樣保留; 再跑一次會重試)")
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
