#!/usr/bin/env bash
# 把 data/ 的變更 commit 並推上 main — 所有會寫資料的 workflow 共用這一支 (以前每個 workflow 各抄一份)。
#
# 用法:  bash tools/commit_data.sh "<commit 訊息>" [要先終結的 python 檔名 ...]
#        第二個以後的參數: 逾時被取消時那些程式可能還在寫檔, 先 kill 掉再收 (例: backfill_kline.py)。
# 環境變數:
#        PUSH_BRANCH   推到哪個分支 (預設 main; 只有測試時才會改)
#        COMMIT_PATHS  要收的路徑 (預設 data/; 空白分隔)
#        NO_PUSH=1     只做到 commit 為止, 不推 (daily.yml 的 dry_run 用: 在真機上確認「收得進去、安全檢查會過」,
#                      並量出推的時候要傳多少)。commit 只留在那台機器上。
#
# 做的事與順序:
#   1. git add 全部資料變更 (--sparse: 精簡 checkout 下, 新月份/新年度的檔在原本的範圍之外也要收得進去)
#   2. 安全檢查 —— 任何一項不過就「不 commit」並以失敗結束, 寧可這班沒有資料也不要推壞資料:
#        · data/ 底下不該有檔案被刪 (唯一例外: 搬成一天一檔時, 舊的 stocks/kline/fkline 每檔 JSON 與 strategy610.json)
#        · data/ 底下不該還有沒被收進去的變更
#   3. commit → 直接 push; 被拒 (這段時間 main 有別的 commit) 才 fetch + rebase 再推, 最多 5 次
#      (不用 force push; 平常 main 沒有動, 一次就成功, 省掉每次都 fetch 的時間)
#
# 結束碼: 0 = 已推上去, 或本來就沒有變更;  1 = 安全檢查沒過 / 推不上去。
set -u
MSG="${1:?用法: commit_data.sh <commit 訊息> [要終結的程式...]}"
shift
BR="${PUSH_BRANCH:-main}"
PATHS="${COMMIT_PATHS:-data/}"

# 逾時被取消後, 抓取程式可能還活著、還在寫檔 → 先終結, 否則收到一半的檔、工作目錄也永遠不乾淨。
# 不能直接 pkill -f <檔名>: 這支腳本自己的命令列裡就有那個檔名 (它是參數), 會把自己也殺掉。
if [ "$#" -gt 0 ]; then
  for p in "$@"; do
    for pid in $(pgrep -f -- "$p" 2>/dev/null || true); do
      if [ "$pid" = "$$" ] || [ "$pid" = "$PPID" ]; then continue; fi
      [ -r "/proc/$pid/cmdline" ] || continue        # 已經不在了 (例: 剛剛那個 pgrep 的子行程)
      if tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "commit_data\.sh"; then continue; fi
      if kill -9 "$pid" 2>/dev/null; then echo "已終結還在執行的 $p (pid $pid)"; fi
    done
  done
  sleep 2
fi

git config user.name  "github-actions[bot]"
git config user.email "github-actions[bot]@users.noreply.github.com"

stage() {
  # shellcheck disable=SC2086
  git add --sparse -A -- $PATHS 2>/dev/null || git add -A -- $PATHS
}

check() {
  local del left
  # 被刪掉的檔: 只允許「搬遷」刪掉的舊格式檔, 而且對應的日檔目錄必須已經存在
  # --no-renames: 不做「改名」判斷 —— 否則被刪的檔若剛好與某個新檔內容相同, 會被當成改名而不在刪除清單裡
  del=$(git diff --cached --no-renames --name-only --diff-filter=D -- data/ || true)
  if [ -n "$del" ]; then
    local bad
    bad=$(printf '%s\n' "$del" | grep -Ev '^data/(stocks|kline|fkline)/[^/]+\.json$|^data/strategy610\.json$' || true)
    for k in stocks kline fkline; do
      if printf '%s\n' "$del" | grep -q "^data/$k/" && [ ! -s "data/days/$k/_meta.json" ]; then
        bad="$bad"$'\n'"data/$k/* 被刪除, 但 data/days/$k/_meta.json 不存在 (不是搬遷)"
      fi
    done
    if [ -n "$(printf '%s' "$bad" | tr -d '[:space:]')" ]; then
      echo "::error::安全檢查: data/ 底下有不該被刪除的檔案, 這次不 commit"
      printf '%s\n' "$bad" | head -20
      return 1
    fi
    echo "搬遷: 移除舊格式檔 $(printf '%s\n' "$del" | wc -l) 個 (內容已在 data/days/)"
  fi
  # shellcheck disable=SC2086
  left=$(git status --porcelain --untracked-files=all -- $PATHS | grep -Ev '^[MADRCT]  ' || true)
  if [ -n "$left" ]; then
    echo "::error::安全檢查: 還有變更沒被收進 commit (git add 沒有收到), 這次不 commit"
    printf '%s\n' "$left" | head -20
    return 1
  fi
  return 0
}

stage
check || { git reset -q; exit 1; }
if git diff --cached --quiet; then
  echo "無資料變更"
  exit 0
fi
git commit -q -m "$MSG"
echo "commit: $(git log -1 --format='%h %s')  ($(git show --no-renames --shortstat --format= HEAD | sed 's/^ *//'))"

if [ "${NO_PUSH:-}" = "1" ]; then
  # 推的時候要傳的量 (不含 --thin, 所以是上限; 精簡 checkout 下也不必向遠端要任何東西)
  T0=$(date +%s)
  SZ=$(printf 'HEAD\n^HEAD~1\n' | git pack-objects --stdout --revs -q | wc -c)
  echo "NO_PUSH=1: 只 commit 在這台機器上, 沒有推。若要推: 約 $((SZ / 1024)) KB (打包 $(( $(date +%s) - T0 )) 秒)"
  exit 0
fi

for i in 1 2 3 4 5; do
  # 有程式在 commit 之後又寫了檔 (逾時取消的情況) → 補收
  stage
  if ! git diff --cached --quiet; then
    check || { git reset -q; exit 1; }
    git commit -q -m "$MSG (補收)"
  fi
  if [ "${NO_PUSH:-}" = "1" ]; then exit 0; fi       # 第二道: 不管怎麼走到這裡, NO_PUSH 就是不推
  if git push -q origin "HEAD:$BR"; then
    echo "已推上 $BR: $(git rev-parse --short HEAD)"
    exit 0
  fi
  echo "push 沒成功 → 取回 $BR 的新 commit, 接在後面再推 ($i/5)"
  git checkout -q -- . 2>/dev/null || true          # data/ 以外不該有改動; 有的話丟掉, 否則 rebase 會拒絕
  if git fetch -q origin "$BR"; then
    if git rebase -q "origin/$BR"; then
      continue                                      # 接上了 → 馬上再推
    fi
    git rebase --abort 2>/dev/null || true
    echo "::error::與 $BR 上的新 commit 改到同一個檔的同一段, 無法自動接上 (本次資料沒有推上去, 重跑即可)"
    git diff --name-only "HEAD...origin/$BR" 2>/dev/null | head -10
    exit 1
  fi
  sleep $((i * 5))                                  # 連 fetch 都失敗 = 網路問題, 等一下再試
done
echo "::error::推不上 $BR (試了 5 次)"
exit 1
