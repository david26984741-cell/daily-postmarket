#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日股期報告 → Email (內文只有日期與附圖清單, 內容在 10 張附圖)。

2026/12/28 使用者決定拿掉內文的四張篩選表 (主力 / 法人持有比率 前高前低);
要看名單 → 網站的篩選器 screener.html。舊的篩選程式在 git 歷史裡。

環境變數:
  MAIL_USER  寄件 Gmail 帳號
  MAIL_PASS  Gmail 應用程式密碼 (16碼)
  MAIL_TO    收件者, 逗號分隔可多筆
  DRY_RUN=1  只印出結果不寄信 (本地驗證用)

注意: 本站 repo 為公開, 報告內容一律不寫入檔案/不 commit, 僅在記憶體處理後寄出。
"""
import os, sys, json, html, smtplib

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(BASE, "data")
SITE = "https://david26984741-cell.github.io/daily-postmarket"


# ---------------------------------------------------------------- 信件內文
MUT, WARN, LINK = "#9aa7b4", "#ffb454", "#7cc4ff"


def shot_title(fn):
    """「5_前十大_主力增減.png」→「前十大 主力增減」"""
    return os.path.splitext(fn)[0].split("_", 1)[-1].replace("_", " ")


def build_html(date, names, gaps):
    li = "".join(f"<li>{html.escape(shot_title(fn))}</li>" for fn in names)
    shots = (f'<div style="font-size:14px;margin-top:14px">附圖 {len(names)} 張</div>'
             f'<ol style="font-size:14px;line-height:1.8;margin:4px 0 0;padding-left:24px">{li}</ol>') if names else ""
    warn = (f'<div style="color:{WARN};font-size:13px;margin-top:8px">⚠ 缺:{html.escape("、".join(gaps))}'
            f'(補齊後會再寄一封完整版)</div>') if gaps else ""
    return f"""<div style="background:#0f1620;padding:20px;font-family:-apple-system,'Segoe UI','Microsoft JhengHei',sans-serif;color:#e6edf3">
  <div style="font-size:18px;font-weight:700;margin-bottom:4px">每日股期報告</div>
  <div style="color:{MUT};font-size:13px">資料日期 <b style="color:#e6edf3">{date}</b></div>
  {warn}
  {shots}
  <div style="color:{MUT};font-size:12px;margin-top:16px;line-height:1.7">
    <a href="{SITE}/" style="color:{LINK};text-decoration:none">開啟網站</a>
    ・<a href="{SITE}/screener.html" style="color:{LINK};text-decoration:none">股期篩選器</a><br>
    資料來源:臺灣期貨交易所、臺灣證券交易所、證券櫃檯買賣中心。本報告僅供參考,不構成投資建議。
  </div>
</div>"""


def build_text(date, names, gaps):
    lines = [f"每日股期報告 — 資料日期 {date}"]
    if gaps:
        lines.append(f"⚠ 缺:{'、'.join(gaps)}(補齊後會再寄一封完整版)")
    if names:
        lines += ["", f"附圖 {len(names)} 張:"] + [f"  {i}. {shot_title(fn)}" for i, fn in enumerate(names, 1)]
    lines += ["", f"網站:{SITE}/", f"股期篩選器:{SITE}/screener.html"]
    return "\n".join(lines)


# ---------------------------------------------------------------- 附圖
# tools/shots.py 產生的每日截圖; 目錄不進版控 (repo 公開), 僅作為 email 附件。
SHOTS_DIR = os.environ.get("SHOTS_DIR", os.path.join(BASE, ".shots"))


def collect_shots(ext=".png"):
    """回傳 [(檔名, bytes), ...],依檔名排序 (1_…5_ 前綴決定順序)。無圖則回空清單。
    .png = 10 張附圖; .jpg = LINE 群組用的合併圖 (tools/line_images.py)。"""
    if not os.path.isdir(SHOTS_DIR):
        return []
    out = []
    for fn in sorted(os.listdir(SHOTS_DIR)):
        if not fn.lower().endswith(ext):
            continue
        path = os.path.join(SHOTS_DIR, fn)
        try:
            with open(path, "rb") as f:
                out.append((fn, f.read()))
        except OSError as e:
            print(f"  略過附圖 {fn}: {e}")
    return out


# 一封完整的信應該有這 10 張圖 (檔名前綴 → 中文簡稱)。少了哪張會標在信件標題上,
# report.yml 也用 --missing-shots 判斷「這封算不算完整」:不完整就不記成已寄, 下一班次會再試。
# 2026/11/24 事故:安裝步驟失敗只附了 4 張圖, 標題卻沒有任何標記, 也被當成「今天寄過了」不再補寄。
EXPECTED_SHOTS = [("0_", "快報"), ("1_", "外資選擇權"), ("2_", "自營選擇權"), ("3_", "外資期現貨"),
                  ("4_", "大額期貨"), ("5_", "前十大主力"), ("6_", "6-10大主力"),
                  ("7_", "6-10大自然人"), ("8_", "6-10大法人"), ("9_", "選擇權籌碼")]


def shots_missing():
    """該有而沒有的附圖 (中文簡稱清單); 全到齊 → 空清單。只看檔名前綴與檔案非空。"""
    have = []
    if os.path.isdir(SHOTS_DIR):
        for fn in os.listdir(SHOTS_DIR):
            path = os.path.join(SHOTS_DIR, fn)
            if fn.lower().endswith(".png") and os.path.getsize(path) > 0:
                have.append(fn)
    return [label for pre, label in EXPECTED_SHOTS if not any(fn.startswith(pre) for fn in have)]


# ---------------------------------------------------------------- 寄信
def send(subject, body, text, shots=None):
    user = os.environ.get("MAIL_USER", "").strip()
    pwd = os.environ.get("MAIL_PASS", "").replace(" ", "").strip()
    to = [x.strip() for x in os.environ.get("MAIL_TO", "").split(",") if x.strip()]
    if not (user and pwd and to):
        print("缺少 MAIL_USER / MAIL_PASS / MAIL_TO,略過寄信")
        return False
    from email.message import EmailMessage
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = ", ".join(to)
    msg.set_content(text)
    msg.add_alternative(body, subtype="html")
    for fn, data in (shots or []):
        msg.add_attachment(data, maintype="image", subtype="jpeg" if fn.endswith(".jpg") else "png", filename=fn)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=120) as s:
        s.login(user, pwd)
        s.send_message(msg)
    print(f"已寄出給 {len(to)} 位收件者" + (f",附圖 {len(shots)} 張" if shots else ""))
    return True


# 影響信件內容的資料檔:①~④ 附圖由 charts.py 讀這四個, ⑤~⑧ 排行圖與資料日期讀 rank.json。
# (⑨ 選擇權籌碼是 runner 即時抓、不進 repo, 無法納入指紋, 也不影響「資料補齊要重寄」的判斷。)
SIG_FILES = ["foreign_fut_spot.json", "options_foreign.json",
             "options_dealer.json", "large_fut_txf.json"]


def content_sig():
    """當日資料的「**完整度**指紋」— 給 report.yml 當防重複快取的一部分。

    為什麼需要:防重複若只看「資料日期」, 15:35 主班次抓不到證交所現貨
    (BFI82U 公布得比 15:35 晚)就先寄了一封缺圖的信, 備援班次補到資料後
    因為「今天寄過了」而不再寄 —— 網站是對的、信卻永遠是錯的。

    **只看「該有的東西到齊了沒」, 不看數值。** 這點很重要 ——
    2026/08/29 踩過:原本對「內容」做雜湊, 結果每天都重寄, 因為每天都有東西在變:
      · 證交所現貨 15:0x 給的是初版, 之後會更新(例:買 3906→4003 億、淨 415.9→417.5 億)
      · rank.json 主班次 306 檔 → 備援 320 檔(多出的 14 檔全是 ETF 期貨)
    這些變動讓使用者每天多收一封幾乎相同的信。改看完整度後:
      資料到齊 → 指紋固定 → 只寄一封;真的缺了再補齊 → 指紋變 → 補寄一封。

    只取「當日那一筆」而非整檔, 歷史回補不會誤觸重寄。
    """
    import hashlib
    parts = []
    try:
        rk = json.load(open(os.path.join(DATA, "rank.json"), encoding="utf-8"))
        date = rk.get("date", "")
        parts.append("date=" + date)
    except Exception:
        return "nodata"
    for fn in SIG_FILES:
        rec = None
        try:
            d = json.load(open(os.path.join(DATA, fn), encoding="utf-8"))
            rec = (d.get("records") or {}).get(date)
        except Exception:
            pass
        if not rec:
            parts.append(fn + "=none")
        elif fn == "foreign_fut_spot.json":
            # 這一項最常出包, 兩個子項目要分開看(常見:期貨有、現貨還沒公布)
            parts.append(fn + "=" + ("fut" if rec.get("fut") else "-")
                              + "/" + ("spot" if rec.get("spot") else "-"))
        else:
            parts.append(fn + "=ok")
    # ⓪ 盤後籌碼快報 (data/flash.json, 結構是 days 而非 records):逐項看當日有沒有到齊
    parts.append("flash=" + ",".join(flash_gaps(date)))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]


def data_gaps():
    """當日還缺哪些資料 — 標在信件標題上。

    修好防重複之後, 資料不齊的日子會收到兩封信(先殘缺、補齊後再一封)。
    沒有標記的話兩封長得一樣, 分不出哪封才是完整的。
    """
    try:
        rk = json.load(open(os.path.join(DATA, "rank.json"), encoding="utf-8"))
        date = rk.get("date", "")
    except Exception:
        return ["排行資料"]
    gaps = []
    for fn, label in [("foreign_fut_spot.json", "外資期貨現貨"),
                      ("options_foreign.json", "外資選擇權"),
                      ("options_dealer.json", "自營選擇權"),
                      ("large_fut_txf.json", "大額交易人期貨")]:
        try:
            rec = (json.load(open(os.path.join(DATA, fn), encoding="utf-8"))
                   .get("records") or {}).get(date)
        except Exception:
            rec = None
        if not rec:
            gaps.append(label)
        elif fn == "foreign_fut_spot.json":
            # 這一項最常出包:證交所 BFI82U 公布得比 15:35 主班次晚, 期貨有、現貨還沒有
            if not rec.get("spot"):
                gaps.append("外資現貨")
            if not rec.get("fut"):
                gaps.append("外資期貨")
    fg = flash_gaps(date)
    if fg:
        gaps.append("快報(" + "/".join(fg) + ")")
    return gaps


def flash_gaps(date):
    """盤後籌碼快報當日缺的項目 (中文名稱清單); flash.json 不存在 → ["全部"]。"""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from flash import missing_parts
        doc = json.load(open(os.path.join(DATA, "flash.json"), encoding="utf-8"))
        return missing_parts(doc, date)
    except Exception:
        return ["全部"]


def main():
    if "--sig" in sys.argv:          # 給 workflow 取指紋用, 不做其他事
        print(content_sig())
        return
    if "--missing-shots" in sys.argv:   # 給 workflow 判斷附圖是否到齊, 只印缺的張數
        print(len(shots_missing()))
        return
    rank = json.load(open(os.path.join(DATA, "rank.json"), encoding="utf-8"))
    date = rank.get("date", "")
    shots = collect_shots()
    names = [fn for fn, _ in shots]
    # 資料補齊後會再寄一封, 標題沒有「⚠缺」的那封才是完整版
    # 附圖沒到齊 (安裝/繪圖/截圖失敗) 也標出來 —— 與「資料缺」分開算, 不影響 status.py 的補位判斷
    gaps = data_gaps()
    miss = shots_missing()
    if miss:
        gaps = gaps + [f"附圖{len(miss)}張(" + "/".join(miss) + ")"]
    subject = f"[股期報告] {date}" + (("　⚠缺:" + "、".join(gaps)) if gaps else "")
    text = build_text(date, names, gaps)
    print(subject + "\n\n" + text)
    if os.environ.get("DRY_RUN") == "1":
        print("\n[DRY_RUN] 不寄信")
        return
    send(subject, build_html(date, names, gaps), text, shots + collect_shots(".jpg"))


if __name__ == "__main__":
    main()
