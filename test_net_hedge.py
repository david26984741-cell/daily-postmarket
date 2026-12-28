#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
net._hedged 的 live 模式 (同時最多幾份、卡死的到時間放掉、一直補新的) 的離線測試。不連線, 幾秒跑完。
執行:  pytest -v test_net_hedge.py      或      python test_net_hedge.py
"""
import os, sys, time, threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import net


def run(plan, n=24, first=2, live=6, delay=0.05, deadline=2.0):
    """plan(i) → (幾秒後, 結果或例外)。回傳 (結果或例外, 秒數, 發了幾份, 同時最多幾份, 各份起跑時刻)。"""
    lock, st = threading.Lock(), {"i": 0, "now": 0, "peak": 0, "at": []}
    t0 = time.monotonic()

    def fn():
        with lock:
            st["i"] += 1
            i = st["i"]
            st["now"] += 1
            st["peak"] = max(st["peak"], st["now"])
            st["at"].append(time.monotonic() - t0)
        sec, val = plan(i)
        time.sleep(sec)
        with lock:
            st["now"] -= 1
        if isinstance(val, Exception):
            raise val
        return val

    cnt = [0]
    try:
        r = net._hedged(fn, delay, n, t0 + deadline, first, cnt, live)[0]
    except Exception as e:
        r = e
    return r, time.monotonic() - t0, cnt[0], st["peak"], st["at"]


def test_quick_success_sends_only_first():
    r, sec, n, peak, _ = run(lambda i: (0.01, "ok"))
    assert r == "ok" and n == 2 and sec < 0.05


def test_stuck_ones_are_replaced():
    """2026/12/28 15:20 的樣子: 前 6 份全卡死。放掉之後補的新連線成功, 不必等到時限。"""
    r, sec, n, peak, _ = run(lambda i: (0.4, TimeoutError("卡死")) if i <= 6 else (0.02, "ok"))
    assert r == "ok" and sec < 0.8 and peak <= 6, (r, sec, n, peak)


def test_never_more_than_live():
    r, sec, n, peak, _ = run(lambda i: (0.3, TimeoutError("x")), n=100)
    assert isinstance(r, TimeoutError) and peak == 6 and 1.9 < sec < 2.3, (r, sec, n, peak)


def test_total_cap_ends_early():
    r, sec, n, peak, _ = run(lambda i: (0.01, TimeoutError("x")), n=5)
    assert isinstance(r, TimeoutError) and n == 5 and sec < 1


def test_fast_failures_are_paced():
    r, sec, n, peak, at = run(lambda i: (0, ConnectionError("x")), n=100, delay=5.0, deadline=3.3)
    assert isinstance(r, ConnectionError) and n <= 6, (n, at)       # 約每秒一份, 不是狂發


def test_not_retryable_stops_at_once():
    r, sec, n, peak, _ = run(lambda i: (0, ValueError("x")))
    assert isinstance(r, ValueError) and sec < 0.1


def test_old_mode_unchanged():
    r, sec, n, peak, _ = run(lambda i: (0.5, TimeoutError("x")) if i < 6 else (0.02, "ok"), n=6, live=None)
    assert r == "ok" and n == 6 and sec < 0.35, (r, sec, n)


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
