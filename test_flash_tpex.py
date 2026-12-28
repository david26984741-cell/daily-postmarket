#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
快報「櫃買指數」抓取 (tools/flash.fetch_tpex) 的離線測試 (不連線)。

把 net._once (真正連線的那一步) 換成假的, 其餘 —— 避險請求、逾時、時限、主來源與備援的先後 —— 都走真的程式。
時間常數縮成 1/20, 整份約幾秒跑完。

執行:  pytest -v test_flash_tpex.py      或      python test_flash_tpex.py
"""
import io, os, sys, json, time, threading, urllib.error

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "tools"))
import net
import flash

YMD = "20261103"
WANT = [345.52, round(-23.72 / (345.52 + 23.72) * 100, 4)]     # 11/03 兩支 API 的實際值
SCALE = 20.0
flash.TPEX_HEDGE = (5 / SCALE, 8, 2)
flash.TPEX_TIMEOUT = 15 / SCALE
flash.TPEX_MAX = 45 / SCALE
flash.TPEX_RETRY = 3 / SCALE
flash.TPEX_BACKUP_AFTER = 12 / SCALE
net.LANES["www.tpex.org.tw"].gap /= SCALE


def sect(date=YMD, stat="ok"):
    return {"stat": stat, "date": date, "tables": [{"fields": ["指數", "收市", "漲跌"],
            "data": [["其他", "1.0", "0.1"], ["櫃買指數", "345.52", "-23.72"]]}]}


def high(date=YMD, stat="ok"):
    return {"stat": stat, "date": date, "tables": [{"fields": ["收市指數", "指數漲跌"], "data": [["345.52", "-23.72"]]}]}


def run(sectinx, highlight):
    """sectinx / highlight: 第幾次連線 (1 起算) → 要回的物件 | 例外 | "hang" (卡到逾時)。
    回傳 (結果或例外, 花了幾秒 — 換算回真實秒數, 各連線了幾次)。"""
    n, lock = {"s": 0, "h": 0}, threading.Lock()

    def once(url, body, headers, timeout, t_end):
        k, fn = ("s", sectinx) if url == flash.TPEX_SECTINX else ("h", highlight)
        with lock:
            n[k] += 1
            i = n[k]
        v = fn(i)
        if v == "hang":
            time.sleep(max(0, min(flash.TPEX_TIMEOUT, t_end - time.monotonic())))
            raise TimeoutError("The read operation timed out")
        if isinstance(v, Exception):
            raise v
        return json.dumps(v).encode("utf-8")

    old, old_log = net._once, flash.log
    net._once, flash.log = once, lambda *a: None
    net.clear_cache()
    t0 = time.monotonic()
    try:
        r = flash.fetch_tpex(YMD)
    except Exception as e:
        r = e
    finally:
        sec = (time.monotonic() - t0) * SCALE
        with lock:
            cnt = dict(n)
        time.sleep(0.05)
        net._once, flash.log = old, old_log
    return r, sec, cnt


hang = lambda i: "hang"


def test_normal_uses_main_only():
    r, sec, n = run(lambda i: sect(), lambda i: high())
    assert r == WANT and sec < 5 and n["h"] == 0


def test_first_connections_stuck_later_ones_fine():
    """2026/12/23、12/28 遇到的樣子: 頭兩條卡死, 晚一點新開的就好了。"""
    r, sec, n = run(lambda i: "hang" if i <= 2 else sect(), hang)
    assert r == WANT and sec < 10, (r, sec, n)


def test_main_stuck_backup_answers():
    r, sec, n = run(hang, lambda i: high())
    assert r == WANT and 10 < sec < 18, (r, sec, n)


def test_main_not_published_goes_to_backup_at_once():
    for bad in (sect(date="20261102"), sect(stat="查無資料")):
        r, sec, n = run(lambda i: bad, lambda i: high())
        assert r == WANT and sec < 5, (r, sec, n)


def test_both_not_published_is_none():
    r, sec, n = run(lambda i: sect(stat="查無資料"), lambda i: high(stat="查無資料"))
    assert r is None and sec < 5
    r, sec, n = run(lambda i: sect(date="20261102"), lambda i: high(date="20261102"))
    assert r is None, "前一天的數字不能當成今天的"


def test_main_wins_while_backup_is_stuck():
    r, sec, n = run(lambda i: "hang" if i <= 5 else sect(), hang)
    assert r == WANT and sec < 40, (r, sec, n)


def test_everything_stuck_is_bounded():
    r, sec, n = run(hang, hang)
    assert isinstance(r, Exception) and sec < 60, (r, sec, n)      # 改之前: 165 秒


def test_burst_of_5xx_is_retried():
    err = lambda: urllib.error.HTTPError(flash.TPEX_SECTINX, 525, "x", {}, io.BytesIO())
    r, sec, n = run(lambda i: err() if i <= 9 else sect(), lambda i: err())
    assert r == WANT and sec < 20, (r, sec, n)


if __name__ == "__main__":
    bad = 0
    for k, f in sorted(globals().copy().items()):
        if k.startswith("test_") and callable(f):
            try:
                f()
                print("PASS", k)
            except AssertionError as e:
                bad += 1
                print("FAIL", k, e)
    sys.exit(1 if bad else 0)
