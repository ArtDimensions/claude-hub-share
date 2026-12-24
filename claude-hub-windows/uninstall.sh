#!/bin/bash
# 移除 claude-hub（Mac）。信件紀錄與設定預設保留；加 --all 連資料一起刪。
set -euo pipefail
fail() { printf '%s\n' "$@" >&2; exit 1; }
case "${1:-}" in ''|--all) ;; *) fail '用法：bash uninstall.sh [--all]' ;; esac
home=${CLAUDE_HUB_HOME:-$HOME/.claude-hub}
home=${home%/}
exe=$home/venv/bin/claude-hub
# 🔒 沒有安裝時留的記號，就不是這套程式的資料夾
[ -e "$home/.claude-hub-app" ] || fail "$home 不是這套程式裝的，沒有動它。"
if [ -x "$exe" ]; then
  # Python 被移除過的話，程式跑不起來，設定和 token 也就清不掉
  "$home/venv/bin/python" -c '' 2>/dev/null || fail '原本用的 Python 不見了。先重跑一次 install.sh，再移除。'
  "$exe" stop || fail '背景程式停不下來。登出 Mac 再登入後重跑'
  "$exe" autostart off || true          # 登入時啟動的是另一份時不動它
  "$exe" mod off
  "$exe" uninstall-hooks
  "$exe" slack logout
fi
rm -rf "$home/venv" "$home/usage-mod"
if [ "${1:-}" = --all ]; then
  read -r -p "會刪掉 $home 裡的所有信件紀錄與設定，無法復原。輸入 yes 繼續：" answer || answer=
  if [ "$answer" = yes ]; then rm -rf "$home"; echo '已全部刪除'
  else echo; echo "程式已移除，資料沒有刪，還在 $home"; fi
else
  echo "已移除程式。設定與信件紀錄還在 $home"
fi
