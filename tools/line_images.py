#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把報告附圖合併成 LINE 群組用的照片 (LINE_1.jpg … LINE_5.jpg)。

LINE 官方帳號一次免費回覆最多 5 則訊息, 所以 10 張附圖合併成 5 張。
由 report_images.py 在附圖產生後呼叫; report.py 把結果一起附在信裡, LINE 轉發程式只取 LINE_ 開頭的檔。
分組要改就改 GROUPS (最多 5 組)。少哪張圖就跳過那張; 整組都沒有就不產生那個檔。

用法: python tools/line_images.py [--dir .shots]
"""
import os, sys, argparse

GROUPS = ["0", "1/2", "3/4", "56/78", "9"]   # 數字 = 附圖檔名的前綴; 斜線 = 換到下一排 (56/78 = 上排 5、6, 下排 7、8)
WIDTH, GAP, BG = 1700, 16, (43, 49, 58)        # 單欄: 圖寬、間隔、間隔顏色
WIDE, WIDE_GAP, WIDE_BG = 1400, 36, (255, 255, 255)   # 並排: 每格寬、間隔 (白色粗線, 使用者要求, 才分得清楚四張表)


def build(folder):
    from PIL import Image
    names = sorted(os.listdir(folder))
    for fn in names:                      # 先清掉舊的, 不讓前一次的合併圖混進來
        if fn.startswith("LINE_"):
            os.remove(os.path.join(folder, fn))
    out = []
    for k, group in enumerate(GROUPS, 1):
        rows = []
        for digits in group.split("/"):
            row = [Image.open(os.path.join(folder, fn)).convert("RGB") for d in digits for fn in names
                   if fn.startswith(d + "_") and fn.lower().endswith(".png")]
            if row:
                rows.append(row)
        if not rows:
            continue
        cols = max(len(r) for r in rows)
        cell, gap, bg = (WIDTH, GAP, BG) if cols == 1 else (WIDE, WIDE_GAP, WIDE_BG)
        width = cell * cols + gap * (cols - 1)
        rows = [[im.resize((cell, round(im.height * cell / im.width)), Image.LANCZOS) for im in r] for r in rows]
        heights = [max(im.height for im in r) for r in rows]
        sheet = Image.new("RGB", (width, sum(heights) + gap * (len(rows) - 1)), bg)
        y = 0
        for r, h in zip(rows, heights):
            for i, im in enumerate(r):
                sheet.paste(im, (i * (cell + gap), y))
            y += h + gap
        out.append((f"LINE_{k}.jpg", sheet))
    for fn, sheet in out:                 # 全部疊好才寫檔: 中途失敗就一張都不留
        sheet.save(os.path.join(folder, fn), quality=88)
        print(f"  {fn}  {sheet.width}×{sheet.height}  ({os.path.getsize(os.path.join(folder, fn)) // 1024} KB)")
    return len(out)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=".shots")
    sys.exit(0 if build(ap.parse_args().dir) else 1)
