#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把報告附圖由上往下疊成 LINE 群組用的照片 (LINE_1.jpg … LINE_5.jpg)。

LINE 官方帳號一次免費回覆最多 5 則訊息, 所以 10 張附圖合併成 5 張。
由 report_images.py 在附圖產生後呼叫; report.py 把結果一起附在信裡, LINE 轉發程式只取 LINE_ 開頭的檔。
分組要改就改 GROUPS (最多 5 組)。少哪張圖就跳過那張; 整組都沒有就不產生那個檔。

用法: python tools/line_images.py [--dir .shots]
"""
import os, sys, argparse

GROUPS = ["0", "12", "34", "5678", "9"]   # 數字 = 附圖檔名的前綴
WIDTH, GAP, BG = 1700, 16, (43, 49, 58)


def build(folder):
    from PIL import Image
    names = sorted(os.listdir(folder))
    for fn in names:                      # 先清掉舊的, 不讓前一次的合併圖混進來
        if fn.startswith("LINE_"):
            os.remove(os.path.join(folder, fn))
    out = []
    for k, group in enumerate(GROUPS, 1):
        parts = []
        for digit in group:
            for fn in names:
                if fn.startswith(digit + "_") and fn.lower().endswith(".png"):
                    im = Image.open(os.path.join(folder, fn)).convert("RGB")
                    parts.append(im.resize((WIDTH, round(im.height * WIDTH / im.width)), Image.LANCZOS))
        if not parts:
            continue
        sheet = Image.new("RGB", (WIDTH, sum(p.height for p in parts) + GAP * (len(parts) - 1)), BG)
        y = 0
        for p in parts:
            sheet.paste(p, (0, y))
            y += p.height + GAP
        out.append((f"LINE_{k}.jpg", sheet))
    for fn, sheet in out:                 # 全部疊好才寫檔: 中途失敗就一張都不留
        sheet.save(os.path.join(folder, fn), quality=88)
        print(f"  {fn}  {sheet.width}×{sheet.height}  ({os.path.getsize(os.path.join(folder, fn)) // 1024} KB)")
    return len(out)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=".shots")
    sys.exit(0 if build(ap.parse_args().dir) else 1)
