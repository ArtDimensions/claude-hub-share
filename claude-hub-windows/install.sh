#!/bin/bash
# claude-hub 安裝／更新（Mac）。可以重複執行：設定與信件紀錄都會保留。
#   bash install.sh
#   加 --usage-mod：另外裝外掛：用量快滿時自動擋 Slack，以及有人 @ 時自動叫醒沒開的 session（裝過的話，之後更新會自動一起換）
set -euo pipefail
umask 077            # 🔒 信件與通行碼只給本人讀
fail() { printf '%s\n' "$@" >&2; exit 1; }

[ "$(uname)" = Darwin ] || fail '這支是給 Mac 用的；Windows 請用 install.ps1'
[ "$(id -u)" != 0 ] || fail '不要用 sudo 執行，直接用自己的帳號跑'
mod=
case "${1:-}" in '') ;; --usage-mod) mod=1 ;; *) fail '用法：bash install.sh [--usage-mod]' ;; esac

here=$(cd "$(dirname "$0")" && pwd -P)
home=${CLAUDE_HUB_HOME:-$HOME/.claude-hub}
home=${home%/}       # 按 Tab 補完路徑會多一個斜線，之後比對位置會不一樣
case "$home" in /*) ;; *) fail 'CLAUDE_HUB_HOME 要寫完整路徑' ;; esac
venv=$home/venv
exe=$venv/bin/claude-hub
# 🔒 同名資料夾可能是別的程式在用：不是空的、又沒有我們留的記號，就不裝進去
mark=$home/.claude-hub-app
if [ ! -e "$mark" ] && [ -n "$(ls -A "$home" 2>/dev/null)" ]; then
  fail "$home 已經有別的東西，沒有動它。" '要裝在別的地方，先設 CLAUDE_HUB_HOME 指到另一個資料夾。'
fi

# 🔒 兩份會共用鑰匙圈和 hook，移除其中一份會弄壞另一份
agent=$HOME/Library/LaunchAgents/claude-hub.daemon.plist
other=
[ ! -e "$agent" ] || other=$(/usr/libexec/PlistBuddy -c 'Print :ProgramArguments:0' "$agent" 2>/dev/null || true)
if [ -x "$other" ] && [ "$other" != "$venv/bin/claude-hubw" ]; then
  fail "這個帳號已經裝了一份 claude-hub，一個帳號只能裝一份：$other" '要換位置，先用原本的 uninstall.sh 移除。'
fi

# 原本那份的資料夾已經被直接刪掉，留下的登記沒有用了，清掉才能裝新的
if [ -n "$other" ] && [ ! -e "$other" ]; then rm -f "$agent"; fi

# 1. 找 Python 3.9 以上。先用 Apple 內建的：它更新後鑰匙圈仍認得，Homebrew 的每次更新都會再問一次。
#    ⚠️ 沒裝命令列工具時，/usr/bin/python3 只會跳出安裝視窗，所以先用 xcode-select 確認
python=
xcode-select -p >/dev/null 2>&1 && apple=/usr/bin/python3 || apple=
for p in $apple $(command -v python3 || true) /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  [ -z "$apple" ] && [ "$p" = /usr/bin/python3 ] && continue
  if [ -x "$p" ] && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then python=$p; break; fi
done
[ -n "$python" ] || fail '找不到 Python 3.9 以上。先執行下面這行，照畫面裝完再重跑：' '    xcode-select --install'
echo "Python：$python"

# 2. 更新時先停掉正在跑的
mkdir -p "$home"
chmod 700 "$home"
: > "$mark"
src=$(mktemp -d)
stopped=
finish() {
  code=$?
  rm -rf "$src"
  # 🎯 更新到一半失敗（例如斷網），不能就這樣不收信了
  if [ "$code" != 0 ] && [ -n "$stopped" ]; then
    if "$exe" start; then echo '更新沒有完成，已重新開始收信。照上面的訊息處理後再跑一次。' >&2
    else echo '更新沒有完成，現在沒有在收信。照上面的訊息處理後再跑一次。' >&2; fi
  fi
}
trap finish EXIT
trap 'exit 1' HUP INT TERM      # 更新途中關掉視窗也要收尾
if [ -x "$exe" ] && "$venv/bin/python" -c '' 2>/dev/null; then
  "$exe" stop || fail '背景程式停不下來。登出 Mac 再登入後重跑'
  stopped=1
fi

# 3. 裝進獨立環境，不動系統的 Python。原本的 Python 被移除時，環境會壞掉，重建一個
"$venv/bin/python" -c 'import pip' 2>/dev/null || "$python" -m venv --clear "$venv"
echo '安裝套件（slack_sdk、keyring）…'
# 🔧 先複製出來再裝：打包會在來源資料夾留下 build/，下次更新可能把舊檔一起裝進去
cp -R "$here/pyproject.toml" "$here/README.md" "$here/claude_hub" "$src/"
"$venv/bin/python" -m pip install --quiet --disable-pip-version-check --upgrade "$src"
[ -x "$exe" ] || fail "裝完找不到 $exe"

# 4. Claude Code 的兩支 hook（會先備份 settings.json）
"$exe" install-hooks

# 5. 週用量與自動叫醒外掛（選用；裝過就跟著更新）
if [ -n "$mod" ]; then "$exe" mod on "$here/usage-mod"
elif [ -e "$home/usage-mod/hooks/register.ts" ]; then "$exe" mod update "$here/usage-mod"; fi

# 6. 登入時自動啟動，並現在就啟動。系統不接受時至少先在背景跑起來
# 自己關掉過的，更新時不要又打開
if [ ! -e "$home/no-autostart" ]; then "$exe" autostart on || true; fi
"$exe" start
"$exe" status
echo
echo '安裝完成。接下來照 docs/Mac.md 的第 2 步。指令的完整路徑：'
echo "    $exe help"
