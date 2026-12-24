#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
期交所「股票期貨、選擇權交易標的」清單頁的離線測試 (不連線):
  · scrape.parse_stock_list / stock_list_asof —— 頁面解析
  · tools/audit.list_report / rule_report      —— 「資料稽核」第 1 段要印的內容
    (含「每口單位的判斷規則」contracts.lot_size 跟官方清單的逐檔比對; 規則本身的測試在 test_contracts.py)

PAGE 是真實頁面的一小段, 不是照想像寫的:
2026/12/24 在 GitHub runner 上用 `tools/audit.py --probe-list` 把 https://www.taifex.com.tw/cht/2/stockLists
的原始 HTML 印出來 (「資料稽核」run #10、#11), 原樣貼在這裡 (連縮排的 tab 都沒動) ——
篩選用的小表、清單表的開頭與表頭列、327 個契約列裡的 11 列、最後的「標的合計數」列、表格後面的生效日期註記。
整頁解壓後有 31 萬位元組, 沒有進版控。

挑這 11 列的理由 (都是容易解析錯的):
  CA 南亞                  頁面第一列
  CD 台積電                期貨 / 選擇權 / 週選擇權三個標記都有, 有盤後交易時段
  EP 亞德客-KY             簡稱有「-KY」(半形連字號)
  LX 國巨*                 簡稱帶星號
  MY 精華                  上櫃普通股
  NY 元大台灣50ETF         ETF 期貨 (每口 10,000 受益權單位); 證券代號 0050 開頭的 0 不能掉
  QE 國巨*                 小型契約 (100 股) + 星號。頁面上沒有「小型」兩個字, 只能看股數
  SR 元大台灣50ETF         小型 ETF 期貨 (1,000 受益權單位)
  UJ 群益ESG投等債20+ETF   上櫃 ETF; 簡稱有「+」, 證券代號 00937B 帶英文字, 全名中間有空白
  UR 統一FANG+ETF
  VY 主動復華未來50ETF     頁面最後一列; 證券代號 00991A

執行:  pytest -v test_stock_list.py      或      python test_stock_list.py
期交所改版、解析失敗時: 先跑 --probe-list (workflow「資料稽核」probe_list=yes) 看新的格式,
改 scrape.parse_stock_list, 再把這裡的 PAGE 換成新的片段。
"""
import os, sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "tools"))
import scrape
import audit

N_PAGE = 11          # PAGE 裡的契約列數
N_REAL = 327         # 真實頁面當天的檔數 —— PAGE 的「標的合計數」列寫的是這個數字

PAGE = """<table width="250" border="0" cellpadding="0" cellspacing="0"
								class="table_b">
								<tr>
									<td align="right"><label for="mysearch">類型：</label></td>
									<td align="left"><select id="mysearch">
											<option value="ALL">全部</option>
											<option value="FUT2000">個股期貨(2,000股)</option>
											 <option value="FUT100">小型個股期貨(100股)</option> 
											<option value="FUT10000">ETF期貨(10,000受益權單位)</option>
											<option value="ETF1000">小型ETF期貨(1,000受益權單位)</option>
									<option value="OPT2000">個股選擇權(2,000股)</option>
									<!--<option value="OPT100">小型個股選擇權(100股)</option>-->
											<option value="OPT10000">ETF選擇權</option>
											<option value="OPTWEEKLY">個股選擇權週契約</option>
									</select></td>
								</tr>
							</table>

							<!--表格自動滾動,高度限制600px w-full:大網時滿版 m-1000:小網時寬度1000px -->
							<div class="overflow-x-auto" style="max-height: 600px">
								<!-- JS套件 表格head固定 class.fancyTable -->
								<!-- 								<div class="fht-table-wrapper fht-default"> -->
								<!-- 									<div class="fht-thead"> -->
								<table class="fancyTable w-1000" style="width: 1180px;" cellpadding="0" cellspacing="0"
									id="myTable">
									<thead>
										<tr>
											<th>股票期貨、<br>選擇權<br>商品代碼
												<div class="fht-cell" style="width: 67px;"></div>
											</th>
											<th width="200px">標的證券
												<div class="fht-cell" style="width: 200px;"></div>
											</th>
											<th>證券代號
												<div class="fht-cell" style="width: 54px;"></div>
											</th>
											<th>標的證券<br>簡稱
												<div class="fht-cell" style="width: 100px;"></div>
											</th>
											<th>是否為<br>股票期貨<br>標的
												<div class="fht-cell" style="width: 54px;"></div>
											</th>
											<th>是否為<br>股票選擇權<br>標的
												<div class="fht-cell" style="width: 54px;"></div>
											</th>
											<th>是否為<br>股票選擇權週契約<br>標的
												<div class="fht-cell" style="width: 54px;"></div>
											</th>
											<th>上市普通股<br>標的證券
												<div class="fht-cell" style="width: 54px;"></div>
											</th>
											<th>上櫃普通股<br>標的證券
												<div class="fht-cell" style="width: 54px;"></div>
											</th>
											<th>上市ETF<br>標的證券
												<div class="fht-cell" style="width: 54px;"></div>
											</th>
											<th>上櫃ETF<br>標的證券
												<div class="fht-cell" style="width: 54px;"></div>
											</th>
											<th style="padding-right: 17px;">標準型證<br>券股數/<br>受益權單位
												<div class="fht-cell" style="width: 41px;"></div>
											</th>
											<th style="padding-right: 17px;">一般交易時段<br>交易時間<br>(期貨、選擇權契約)
												<div class="fht-cell" style="width: 41px;"></div>
											</th>
											<th style="padding-right: 17px;">盤後交易時段<br>交易時間<br>(期貨契約)
												<div class="fht-cell" style="width: 65px;"></div>
											</th>
											
										</tr>
									</thead>
									<tbody>
										<tr>
												<td align="center">CA</td>
												<td style="text-align: left">南亞塑膠工業股份有限公司</td>
												<td align="center">1303</td>
												<td style="text-align: left">南亞</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票期貨標的</span>
														</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票選擇權標的</span>
														</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票選擇權週契約標的</span>
														</td>	
												<td align="center"><font size="5" aria-hidden="true">◎</font>
															<span class="sr-only">是上市普通股標的證券</span>
														</td>
												<td align="center"></td>
												<td align="center"></td>
												<td align="center"></td>
												<td style="text-align: right">2,000</td>
												<td align="center" >8:45~13:45</td>
												<td align="center" >-</td>
											</tr>
										<tr>
												<td align="center">CD</td>
												<td style="text-align: left">台灣積體電路製造股份有限公司</td>
												<td align="center">2330</td>
												<td style="text-align: left">台積電</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票期貨標的</span>
														</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票選擇權標的</span>
														</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票選擇權週契約標的</span>
														</td>	
												<td align="center"><font size="5" aria-hidden="true">◎</font>
															<span class="sr-only">是上市普通股標的證券</span>
														</td>
												<td align="center"></td>
												<td align="center"></td>
												<td align="center"></td>
												<td style="text-align: right">2,000</td>
												<td align="center" >8:45~13:45</td>
												<td align="center" >17:25~次日05:00</td>
											</tr>
										<tr>
												<td align="center">EP</td>
												<td style="text-align: left">亞德客國際集團</td>
												<td align="center">1590</td>
												<td style="text-align: left">亞德客-KY</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票期貨標的</span>
														</td>
												<td align="center"></td>
												<td align="center"></td>	
												<td align="center"><font size="5" aria-hidden="true">◎</font>
															<span class="sr-only">是上市普通股標的證券</span>
														</td>
												<td align="center"></td>
												<td align="center"></td>
												<td align="center"></td>
												<td style="text-align: right">2,000</td>
												<td align="center" >8:45~13:45</td>
												<td align="center" >-</td>
											</tr>
										<tr>
												<td align="center">LX</td>
												<td style="text-align: left">國巨股份有限公司</td>
												<td align="center">2327</td>
												<td style="text-align: left">國巨*</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票期貨標的</span>
														</td>
												<td align="center"></td>
												<td align="center"></td>	
												<td align="center"><font size="5" aria-hidden="true">◎</font>
															<span class="sr-only">是上市普通股標的證券</span>
														</td>
												<td align="center"></td>
												<td align="center"></td>
												<td align="center"></td>
												<td style="text-align: right">2,000</td>
												<td align="center" >8:45~13:45</td>
												<td align="center" >-</td>
											</tr>
										<tr>
												<td align="center">MY</td>
												<td style="text-align: left">精華光學股份有限公司</td>
												<td align="center">1565</td>
												<td style="text-align: left">精華</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票期貨標的</span>
														</td>
												<td align="center"></td>
												<td align="center"></td>	
												<td align="center"></td>
												<td align="center"><font size="5" aria-hidden="true">◎</font>
															<span class="sr-only">是上櫃普通股標的證券</span>
														</td>
												<td align="center"></td>
												<td align="center"></td>
												<td style="text-align: right">2,000</td>
												<td align="center" >8:45~13:45</td>
												<td align="center" >-</td>
											</tr>
										<tr>
												<td align="center">NY</td>
												<td style="text-align: left">元大台灣卓越50證券投資信託基金</td>
												<td align="center">0050</td>
												<td style="text-align: left">元大台灣50ETF</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票期貨標的</span>
														</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票選擇權標的</span>
														</td>
												<td align="center"></td>	
												<td align="center"></td>
												<td align="center"></td>
												<td align="center"><font size="5" aria-hidden="true">◎</font>
															<span class="sr-only">是上市ETF標的證券</span>
														</td>
												<td align="center"></td>
												<td style="text-align: right">10,000</td>
												<td align="center" >8:45~13:45</td>
												<td align="center" >17:25~次日05:00</td>
											</tr>
										<tr>
												<td align="center">QE</td>
												<td style="text-align: left">國巨股份有限公司</td>
												<td align="center">2327</td>
												<td style="text-align: left">國巨*</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票期貨標的</span>
														</td>
												<td align="center"></td>
												<td align="center"></td>	
												<td align="center"><font size="5" aria-hidden="true">◎</font>
															<span class="sr-only">是上市普通股標的證券</span>
														</td>
												<td align="center"></td>
												<td align="center"></td>
												<td align="center"></td>
												<td style="text-align: right">100</td>
												<td align="center" >8:45~13:45</td>
												<td align="center" >-</td>
											</tr>
										<tr>
												<td align="center">SR</td>
												<td style="text-align: left">元大台灣卓越50證券投資信託基金</td>
												<td align="center">0050</td>
												<td style="text-align: left">元大台灣50ETF</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票期貨標的</span>
														</td>
												<td align="center"></td>
												<td align="center"></td>	
												<td align="center"></td>
												<td align="center"></td>
												<td align="center"><font size="5" aria-hidden="true">◎</font>
															<span class="sr-only">是上市ETF標的證券</span>
														</td>
												<td align="center"></td>
												<td style="text-align: right">1,000</td>
												<td align="center" >8:45~13:45</td>
												<td align="center" >17:25~次日05:00</td>
											</tr>
										<tr>
												<td align="center">UJ</td>
												<td style="text-align: left">群益ESG 20年期以上BBB投資等級公司債ETF證券投資信託基金</td>
												<td align="center">00937B</td>
												<td style="text-align: left">群益ESG投等債20+ETF</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票期貨標的</span>
														</td>
												<td align="center"></td>
												<td align="center"></td>	
												<td align="center"></td>
												<td align="center"></td>
												<td align="center"></td>
												<td align="center"><font size="5" aria-hidden="true">◎</font>
															<span class="sr-only">是上櫃ETF標的證券</span>
														</td>
												<td style="text-align: right">10,000</td>
												<td align="center" >8:45~16:15</td>
												<td align="center" >-</td>
											</tr>
										<tr>
												<td align="center">UR</td>
												<td style="text-align: left">統一NYSE FANG+ ETF證券投資信託基金</td>
												<td align="center">00757</td>
												<td style="text-align: left">統一FANG+ETF</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票期貨標的</span>
														</td>
												<td align="center"></td>
												<td align="center"></td>	
												<td align="center"></td>
												<td align="center"></td>
												<td align="center"><font size="5" aria-hidden="true">◎</font>
															<span class="sr-only">是上市ETF標的證券</span>
														</td>
												<td align="center"></td>
												<td style="text-align: right">10,000</td>
												<td align="center" >8:45~16:15</td>
												<td align="center" >-</td>
											</tr>
										<tr>
												<td align="center">VY</td>
												<td style="text-align: left">復華台灣未來50主動式ETF證券投資信託基金</td>
												<td align="center">00991A</td>
												<td style="text-align: left">主動復華未來50ETF</td>
												<td align="center"><font size="5" aria-hidden="true">●</font>
															<span class="sr-only">是股票期貨標的</span>
														</td>
												<td align="center"></td>
												<td align="center"></td>	
												<td align="center"></td>
												<td align="center"></td>
												<td align="center"><font size="5" aria-hidden="true">◎</font>
															<span class="sr-only">是上市ETF標的證券</span>
														</td>
												<td align="center"></td>
												<td style="text-align: right">10,000</td>
												<td align="center" >8:45~13:45</td>
												<td align="center" >-</td>
											</tr>
										<tr>
											<td align="center"></td>
											<td align="right">標的合計數：</td>
											<td align="center"></td>
											<td></td>
											<td align="center">327</td>
											<td align="center">32</td>
											<td align="center">7</td>
											<td align="center">239</td>
											<td align="center">61</td>
											<td align="center">22</td>
											<td align="center">5</td>
											<td></td>
											<td></td>
											<td></td>
										</tr>

									</tbody>
								</table>
								<!-- 									</div> -->
								<!-- 								</div> -->
							</div>

							<P style="MARGIN-TOP: 0px; MARGIN-BOTTOM: 0px">
								註：最新更新(生效)日期：2026年12月17日。</P>
							<br>
"""

# 每一列的正確答案: 對著上面的原始 HTML 一格一格讀出來的 (不是拿解析器的輸出貼回來)
EXPECT = {
    "CA": {"short": "南亞", "sid": "1303", "full": "南亞塑膠工業股份有限公司", "shares": 2000},
    "CD": {"short": "台積電", "sid": "2330", "full": "台灣積體電路製造股份有限公司", "shares": 2000},
    "EP": {"short": "亞德客-KY", "sid": "1590", "full": "亞德客國際集團", "shares": 2000},
    "LX": {"short": "國巨*", "sid": "2327", "full": "國巨股份有限公司", "shares": 2000},
    "MY": {"short": "精華", "sid": "1565", "full": "精華光學股份有限公司", "shares": 2000},
    "NY": {"short": "元大台灣50ETF", "sid": "0050", "full": "元大台灣卓越50證券投資信託基金", "shares": 10000},
    "QE": {"short": "國巨*", "sid": "2327", "full": "國巨股份有限公司", "shares": 100},
    "SR": {"short": "元大台灣50ETF", "sid": "0050", "full": "元大台灣卓越50證券投資信託基金", "shares": 1000},
    "UJ": {"short": "群益ESG投等債20+ETF", "sid": "00937B",
           "full": "群益ESG 20年期以上BBB投資等級公司債ETF證券投資信託基金", "shares": 10000},
    "UR": {"short": "統一FANG+ETF", "sid": "00757", "full": "統一NYSE FANG+ ETF證券投資信託基金", "shares": 10000},
    "VY": {"short": "主動復華未來50ETF", "sid": "00991A", "full": "復華台灣未來50主動式ETF證券投資信託基金", "shares": 10000},
}


# ----------------------------------------------------------------------------- 小工具
def _page(n=N_PAGE):
    """PAGE, 但把合計列的股票期貨檔數改成 n (真實頁面寫 327; 這個片段只有 11 列)。"""
    old = f'<td align="center">{N_REAL}</td>'
    assert PAGE.count(old) == 1
    return PAGE.replace(old, f'<td align="center">{n}</td>')


def _row(code):
    """PAGE 裡某個代號那一列的原始 HTML (<tr>…</tr>)。"""
    at = PAGE.index(f'<td align="center">{code}</td>')
    return PAGE[PAGE.rindex("<tr>", 0, at):PAGE.index("</tr>", at) + len("</tr>")]


def _raises(fn, *needles):
    """fn() 一定要丟 ValueError, 而且訊息裡要有 needles 的每一段。"""
    try:
        fn()
    except ValueError as e:
        for n in needles:
            assert n in str(e), f"錯誤訊息裡沒有「{n}」: {e}"
        return str(e)
    raise AssertionError("應該要丟 ValueError, 卻照常回傳了")


def _line(lines, head):
    """報告裡以 head 開頭 (不計縮排) 的那一行; 要剛好一行。"""
    hit = [l for l in lines if l.strip().startswith(head)]
    assert len(hit) == 1, f"以「{head}」開頭的行有 {len(hit)} 行:\n" + "\n".join(lines)
    return hit[0]


# ----------------------------------------------------------------------------- 解析: 真實片段
def test_fragment_is_what_we_think():
    """先確認片段本身: 兩張表 (篩選小表 + 清單表)、清單表 = 表頭 + 11 列 + 合計列, 每列 14 格。"""
    tables = scrape.html_tables(PAGE)
    assert [t["attrs"].get("class") for t in tables] == ["table_b", "fancyTable w-1000"]
    assert tables[1]["attrs"].get("id") == "myTable"
    rows = tables[1]["rows"]
    assert len(rows) == 1 + N_PAGE + 1
    assert {len(r) for r in rows} == {14}
    assert all(c["th"] for c in rows[0]) and not any(c["th"] for r in rows[1:] for c in r)
    # 表頭的 <br> 要變成空白 (不能把兩行字黏在一起, 也不能把 <div class="fht-cell"> 當成字)
    assert [c["text"] for c in rows[0]][:5] == ["股票期貨、 選擇權 商品代碼", "標的證券", "證券代號", "標的證券 簡稱",
                                                "是否為 股票期貨 標的"]
    assert [c["text"] for c in rows[-1]][:5] == ["", "標的合計數：", "", "", str(N_REAL)]


def test_parse_real_rows():
    got = scrape.parse_stock_list(_page())
    assert list(got) == list(EXPECT)              # 順序照頁面 (頁面本身照代號排)
    for code, want in EXPECT.items():
        assert got[code] == want, (code, got[code])


def test_field_names_match_stock_map():
    """稽核直接拿兩邊的 short / sid / full 來比 —— 欄位名稱要跟 data/stock_map.json 一樣。"""
    for v in scrape.parse_stock_list(_page()).values():
        assert {"short", "sid", "full"} <= set(v)
        assert isinstance(v["sid"], str) and isinstance(v["shares"], int)


def test_small_contracts_only_differ_by_shares():
    """頁面不寫「小型」: 一般與小型契約的簡稱、證券代號、全名都相同, 只有股數不同。"""
    got = scrape.parse_stock_list(_page())
    for big, small, n_big, n_small in (("LX", "QE", 2000, 100), ("NY", "SR", 10000, 1000)):
        a, b = dict(got[big]), dict(got[small])
        assert (a.pop("shares"), b.pop("shares")) == (n_big, n_small)
        assert a == b
    assert "小型" not in PAGE.split('id="myTable"')[1]          # 清單表裡真的沒有這兩個字
    assert audit._off_name(got["QE"]) == "小型國巨*" and audit._off_name(got["LX"]) == "國巨*"
    assert audit._off_name(got["SR"]) == "小型元大台灣50ETF" and audit._off_name(got["NY"]) == "元大台灣50ETF"


def test_names_match_local_after_normalising():
    """官方簡稱與我們從大額交易人 CSV 得到的名稱寫法不同 (星號、「小型」、「期貨」尾綴),
    過 scrape._norm_name() 之後要對得起來 —— 2026/08/15「智通*」就是在這裡出過事。"""
    got = scrape.parse_stock_list(_page())
    assert scrape._norm_name(got["LX"]["short"]) == scrape._norm_name("國巨")
    assert scrape._norm_name(got["EP"]["short"]) == scrape._norm_name("亞德客－KY")       # 全形連字號
    assert scrape._norm_name(got["UR"]["short"]) == scrape._norm_name("統一FANG+ETF")


def test_asof():
    assert scrape.stock_list_asof(PAGE) == "2026/12/17"
    assert scrape.stock_list_asof("<p>註:最新更新（生效）日期: 2027 年 1 月 4 日</p>") == "2027/01/04"
    assert scrape.stock_list_asof("<p>沒有這段註記</p>") == ""


# ----------------------------------------------------------------------------- 解析: 殘缺 / 改版的頁面一律不收
def test_partial_page_rejected():
    """片段原樣 = 只有 11 列、合計列卻寫 327 —— 跟「只拿到一部分」是同一種情況, 一定要擋下來。
    (2026/08/15 用 web_fetch 讀這一頁就被截斷過, 只到 UJ。)"""
    _raises(lambda: scrape.parse_stock_list(PAGE), "11 檔", "327 檔")
    _raises(lambda: scrape.parse_stock_list(_page(N_PAGE + 1)), "11 檔", "12 檔")


def test_cut_off_page_rejected():
    """下載到一半斷掉: 表格沒有結尾, 最後的合計列也跟著不見 —— 不能因為「沒有合計可比」就放行。"""
    for code, n in (("MY", 4), ("VY", 10)):
        cut = PAGE[:PAGE.index(f'<td align="center">{code}</td>')]
        _raises(lambda: scrape.parse_stock_list(cut), f"{n} 檔", "找不到最後的「標的合計數」列")
    # 合計列只下載到一半 (數字那一格還沒到)
    cut = _page()[:_page().index(f'<td align="center">{N_PAGE}</td>')]
    _raises(lambda: scrape.parse_stock_list(cut), f"{N_PAGE} 檔", "找不到最後的「標的合計數」列")


def test_changed_page_rejected():
    _raises(lambda: scrape.parse_stock_list(""), "找不到清單表")
    _raises(lambda: scrape.parse_stock_list("<html><body><table><tr><td>查無資料</td></tr></table></body></html>"),
            "找不到清單表")
    # 只有篩選小表 (清單表整張不見)
    _raises(lambda: scrape.parse_stock_list(PAGE[:PAGE.index("<!--表格自動滾動")]), "找不到清單表")
    # 欄位改名: 要講得出是哪一欄
    _raises(lambda: scrape.parse_stock_list(_page().replace("標的證券<br>簡稱", "標的<br>名稱")), "標的證券簡稱", "找不到")
    _raises(lambda: scrape.parse_stock_list(_page().replace("是否為<br>股票期貨<br>標的", "股票期貨")), "是否為股票期貨標的")
    # 某一列少了一格 (欄位會對不齊): 不猜 —— 那一列不收, 於是檔數與合計對不上, 整份不收
    row = _row("MY")
    short_row = row.replace('<td align="center" >-</td>', "")
    assert short_row != row
    _raises(lambda: scrape.parse_stock_list(_page().replace(row, short_row)), "10 檔", "11 檔")
    # 同一個代號出現兩次
    twice = _page().replace('<td align="center">CD</td>', '<td align="center">CA</td>')
    _raises(lambda: scrape.parse_stock_list(twice), "CA", "兩次")
    # 表頭與合計列都在, 但一個契約列都沒有
    empty = _page(0)
    for code in EXPECT:
        empty = empty.replace(_row(code), "")
    _raises(lambda: scrape.parse_stock_list(empty), "一檔股票期貨都沒有")


def test_option_only_rows_skipped():
    """這張表也列股票選擇權的標的。2026/12/24 那天 327 列剛好全部都有期貨 (合計列: 期貨 327 / 選擇權 32),
    真實頁面上沒有「只有選擇權」的列 —— 這裡把 NY 那一列的期貨標記拿掉來模擬 (那一格改成真實頁面的空格子寫法)。"""
    row = _row("NY")
    a = row.index('<td align="center"><font size="5" aria-hidden="true">●</font>')
    b = row.index("</td>", row.index("是股票期貨標的", a)) + len("</td>")
    assert "是股票選擇權標的" not in row[a:b]              # 只動到期貨那一格
    page = _page(N_PAGE - 1).replace(row, row[:a] + '<td align="center"></td>' + row[b:])
    got = scrape.parse_stock_list(page)
    assert "NY" not in got and len(got) == N_PAGE - 1 and got["SR"] == EXPECT["SR"]


# ----------------------------------------------------------------------------- html_tables: 一般行為 (自編的小段落)
def test_html_tables_basics():
    tables = scrape.html_tables(
        "<table id=a><tr><th>甲<br>乙<th colspan=2>丙"                      # 沒寫結束標籤
        "<tr><td>1 <b>2</b>\n 3</td><td><table class=in><tr><td>內層</td></tr></table>外層</td>"
        "<td><script>var x = '<td>不是字</td>';</script>&amp;&#65;</td></tr></table>")
    assert [t["attrs"] for t in tables] == [{"id": "a"}, {"class": "in"}]
    outer, inner = tables
    assert [[c["text"] for c in r] for r in outer["rows"]] == [["甲 乙", "丙"], ["1 2 3", "外層", "&A"]]
    assert outer["rows"][0][1]["colspan"] == 2 and outer["rows"][0][0]["th"]
    assert [[c["text"] for c in r] for r in inner["rows"]] == [["內層"]]
    assert scrape.html_tables("沒有表格") == []
    # 文件在表格中間結束 (下載到一半): 已經讀到的儲存格要留著
    cut = scrape.html_tables("<table><tr><td>甲</td><td>乙")
    assert [[c["text"] for c in r] for r in cut[0]["rows"]] == [["甲", "乙"]]


# ----------------------------------------------------------------------------- 稽核第 1 段的內容
def _official():
    return scrape.parse_stock_list(_page())


def _same_local(off):
    return {c: {"short": o["short"], "sid": o["sid"], "full": o["full"]} for c, o in off.items()}


def _same_rank(off):
    return {c: {"code": c, "name": audit._off_name(o) + "期貨", "sid": o["sid"], "shares": o["shares"]}
            for c, o in off.items()}


def test_report_all_match():
    off = _official()
    out = audit.list_report(off, "2026/12/17", _same_local(off), "2026/12/23", _same_rank(off), "ok (11 檔)")
    assert out[0] == "[1] 官方標的 11 檔 / 本地清單 11 檔"
    assert "清單生效日 2026/12/17" in out[1] and "data/rank.json 2026/12/23, 11 檔" in out[1]
    for head in ("官方有、本地清單沒有", "官方有、最新排行沒有", "最新排行有、官方沒有",
                 "證券代號 (11 檔逐一比對) 與官方不同", "本地清單缺證券代號、官方有", "每口股數"):
        assert _line(out, head).endswith(": 無"), _line(out, head)
    assert _line(out, "本地清單有、官方沒有").endswith("0 檔 — 其中已下市 (最新排行也沒有) 0 檔")
    assert _line(out, "每口單位的判斷規則").endswith("— 11 檔逐一比對, 與官方不同: 無")
    assert _line(out, "只看名稱").endswith(": 無") and _line(out, "只看證券代號").endswith(": 無")
    assert not any("※" in l for l in out)


def test_report_differences():
    off = _official()
    local = _same_local(off)
    del local["VY"]                                              # 新掛牌, 還沒抓到過
    local["HV"] = {"short": "京城銀", "sid": "2809", "full": ""}    # 已下市
    local["RM"] = {"short": "富邦媒", "sid": "8454", "full": ""}    # 官方沒列, 但今天還有部位
    local["CD"]["sid"] = "2331"                                  # 證券代號記錯
    local["CA"]["sid"] = ""                                      # 證券代號沒補上
    rank = _same_rank(off)
    del rank["VY"], rank["UJ"], rank["UR"]                       # 初版: ETF 期貨還沒進來
    rank["RM"] = {"code": "RM", "name": "富邦媒期貨", "shares": 2000}
    rank["NY"]["shares"], rank["SR"]["shares"] = 2000, 100       # 2026/12/24 以前的算法 (只分 2000 / 100) 留在 rank.json 裡的值
    out = audit.list_report(off, "2026/12/24", local, "2026/12/23", rank, "ok (9 檔) · 初版, 另 2 檔未更新")

    assert out[0] == "[1] 官方標的 11 檔 / 本地清單 12 檔"
    assert _line(out, "官方有、本地清單沒有").endswith(": VY=主動復華未來50ETF(00991A)")
    assert _line(out, "官方有、最新排行沒有").endswith("漏抓的訊號): 3 檔")
    text = "\n".join(out)
    for item in ("UJ=群益ESG投等債20+ETF(00937B)", "UR=統一FANG+ETF(00757)", "VY=主動復華未來50ETF(00991A)"):
        assert text.count(item) >= 1
    assert sum("※" in l for l in out) == 2                       # 初版 + 清單生效日比排行新
    assert "初版" in _line(out, "※ 2026/12/23 的大額交易人還是初版")
    assert _line(out, "※ 官方清單生效日 2026/12/24")
    assert _line(out, "最新排行有、官方沒有").endswith(": RM=富邦媒")
    assert _line(out, "本地清單有、官方沒有").endswith("2 檔 — 其中已下市 (最新排行也沒有) 1 檔:")
    assert out[out.index(_line(out, "本地清單有、官方沒有")) + 1].strip() == "HV=京城銀"
    # 兩邊都有的 10 檔 (VY 本地沒有): 證券代號
    assert _line(out, "證券代號 (10 檔逐一比對) 與官方不同").endswith(": CD=台積電 本地 2331 / 官方 2330")
    assert _line(out, "本地清單缺證券代號、官方有").endswith(": CA=南亞→1303")
    # 每口股數
    assert _line(out, "每口股數").endswith(": 2 檔")
    i = out.index(_line(out, "官方 10,000 / 本地 2,000"))
    assert out[i].endswith("— 1 檔:") and out[i + 1].strip() == "NY=元大台灣50ETF"
    i = out.index(_line(out, "官方 1,000 / 本地 100"))
    assert out[i].endswith("— 1 檔:") and out[i + 1].strip() == "SR=小型元大台灣50ETF"
    # 判斷規則那一行比的是「名稱 / 證券代號 → 每口單位」, 跟 rank.json 裡存的 shares 是新是舊無關:
    # 上面 NY / SR 的 shares 還是舊值, 規則照樣全部吻合; 最新排行沒有的 3 檔改用官方的簡稱與證券代號
    assert _line(out, "每口單位的判斷規則").endswith("— 11 檔逐一比對, 與官方不同: 無")
    assert _line(out, "(其中 3 檔最新排行沒有").endswith("用的是官方的簡稱與證券代號)")


def test_rule_report():
    """「每口單位的判斷規則」那幾行: 規則 (contracts.lot_size) 對官方的每口單位, 逐檔比。"""
    off = _official()
    rank = _same_rank(off)
    ok = audit.rule_report(off, rank)
    assert len(ok) == 3 and ok[0].endswith("— 11 檔逐一比對, 與官方不同: 無")
    assert audit.list_report(off, "", _same_local(off), "2026/12/23", rank)[-3:] == ok      # 接在第 1 段最後

    # 名稱那一條失靈 (名稱沒有 ETF 尾綴), 證券代號那一條補上 → 整條規則仍然對, 但看得到名稱那一條出事了
    rank = _same_rank(off)
    rank["NY"]["name"] = "元大台灣50期貨"
    out = audit.rule_report(off, rank)
    assert out[0].endswith("與官方不同: 無")
    assert _line(out, "只看名稱").endswith(": 1 檔") and _line(out, "只看證券代號").endswith(": 無")
    assert out[out.index(_line(out, "只看名稱")) + 1].strip() == "NY=元大台灣50期貨(0050)"

    # 證券代號那一條失靈 (還沒反查到), 名稱那一條補上
    rank = _same_rank(off)
    rank["UJ"]["sid"] = ""
    out = audit.rule_report(off, rank)
    assert out[0].endswith("與官方不同: 無")
    assert _line(out, "只看名稱").endswith(": 無") and _line(out, "只看證券代號").endswith(": 1 檔")
    assert out[out.index(_line(out, "只看證券代號")) + 1].strip() == "UJ=群益ESG投等債20+ETF期貨(沒有證券代號)"

    # 兩條都失靈 → 整條規則錯: 要列出是哪一檔、官方多少、規則算成多少
    rank = _same_rank(off)
    rank["NY"]["name"], rank["NY"]["sid"] = "元大台灣50期貨", ""
    rank["SR"]["name"] = "元大台灣50ETF期貨"                    # 小型的名稱少了「小型」
    rank["QE"]["name"] = "國巨期貨"
    out = audit.rule_report(off, rank)
    assert out[0].endswith("— 11 檔逐一比對, 與官方不同: 3 檔")
    for head, item in (("官方 10,000 / 規則 2,000", "NY=元大台灣50期貨(沒有證券代號)"),
                       ("官方 1,000 / 規則 10,000", "SR=元大台灣50ETF期貨(0050)"),
                       ("官方 100 / 規則 2,000", "QE=國巨期貨(2327)")):
        i = out.index(_line(out, head))
        assert out[i].endswith("— 1 檔:") and out[i + 1].strip() == item
    assert sum("※" in l for l in out) == 1 and "contracts.py" in _line(out, "※")

    # 官方出現規則不認得的規格 (假設某檔改成每口 5,000): 一定要被列出來
    off2 = {c: dict(o) for c, o in off.items()}
    off2["MY"]["shares"] = 5000
    out = audit.rule_report(off2, _same_rank(off))
    assert out[0].endswith("與官方不同: 1 檔") and _line(out, "官方 5,000 / 規則 2,000")

    # 讀不到 rank.json: 全部用官方自己的簡稱與證券代號 (至少驗到「是不是 ETF 期貨」那一半), 並講明
    out = audit.rule_report(off, {})
    assert out[0].endswith("與官方不同: 無") and _line(out, "(其中 11 檔最新排行沒有")


def test_report_without_official_or_rank():
    off = _official()
    # 官方清單拿不到: 只印檔數那一行 (警告由 main() 另外印), 不拿空清單去比出一長串「本地有、官方沒有」
    assert audit.list_report({}, "", _same_local(off), "2026/12/23", _same_rank(off)) == ["[1] 官方標的 0 檔 / 本地清單 11 檔"]
    # 沒有排行檔: 講明略過, 而且不印「每口股數 … 無」(沒得比不等於沒問題)
    out = audit.list_report(off, "", _same_local(off), "", {})
    assert _line(out, "官方有、最新排行沒有").endswith("(讀不到 data/rank.json, 略過)")
    assert not any(l.strip().startswith(("每口股數", "最新排行有、官方沒有")) for l in out)
    assert "清單生效日" not in out[1] and "最新排行 =" not in out[1]


def test_wrap_keeps_every_item():
    items = [f"{chr(65 + i % 26)}{chr(65 + i // 26)}=名稱{'長' * (i % 7)}" for i in range(120)]
    lines = audit._wrap(items, width=60, indent="  ")
    assert ", ".join(l.strip() for l in lines).split(", ") == items
    assert all(l.startswith("  ") and not l.startswith("   ") for l in lines) and len(lines) > 10
    assert audit._wrap([]) == []
    assert audit._wrap(["一個超過寬度的項目" * 20], width=10) == ["        " + "一個超過寬度的項目" * 20]


def test_load_rank_reads_repo_file():
    """repo 裡有 data/rank.json 的話, load_rank() 要讀得出東西 (格式改了這裡會先知道)。"""
    if not os.path.exists(os.path.join(scrape.DATA, "rank.json")):
        return
    date, rank = audit.load_rank()
    assert len(date) == 10 and date[4] == "/" and rank
    row = next(iter(rank.values()))
    assert {"code", "shares"} <= set(row)


# ----------------------------------------------------------------------------- main
if __name__ == "__main__":
    fails = 0
    tests = [(k, v) for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    for name, fn in tests:
        try:
            fn()
            print(f"PASS  {name}")
        except Exception as e:                       # AssertionError 也算
            fails += 1
            print(f"FAIL  {name}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - fails} / {len(tests)} 通過")
    sys.exit(1 if fails else 0)
