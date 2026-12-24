# 裝在 Mac

跟 Windows 用同一份程式（資料夾名稱沿用 `claude-hub-windows`），做的事一樣，差在安裝和指令的寫法。這份只寫不同的地方，每一步的說明看 [README.md](../README.md)。

| | Windows | Mac |
|---|---|---|
| 安裝、更新 | `install.ps1` | `install.sh` |
| 指令 | `%USERPROFILE%\.claude-hub\venv\Scripts\claude-hub.exe` | `~/.claude-hub/venv/bin/claude-hub` |
| token 存在 | Windows 認證管理員 | 鑰匙圈，名稱是 `claude-hub` |
| 自動啟動 | 「啟動」資料夾的捷徑 | `~/Library/LaunchAgents/claude-hub.daemon.plist` |

需要 Claude Code 2.1.234 以上，和 Python 3.9 以上。Mac 沒有 Python 的話，跑 `xcode-select --install`，照跳出的視窗裝完就有。

## 1. 安裝

在這個 repo 的資料夾打開「終端機」：

    bash claude-hub-windows/install.sh

不需要 `sudo`。它會裝到 `~/.claude-hub`、在 `~/.claude/settings.json` 加兩支 hook（先備份），並設定登入時自動在背景執行。系統可能會通知「已加入背景項目」，屬於正常。

之後的指令都用這個變數（每開一個新的終端機視窗要重設一次）：

    hub=~/.claude-hub/venv/bin/claude-hub

README 裡寫 `& $hub …` 的地方，在 Mac 改成 `$hub …`，後面都一樣。

## 2. 登記專案資料夾，確認信送得進 Claude

    $hub inbox add my-site --folder ~/Projects/my-site

完全結束 Claude（Cmd+Q）再打開，在那個資料夾開一個 session，請 Claude 執行 `~/.claude-hub/venv/bin/claude-hub doctor --ping`。對話裡出現「[claude-hub 測試]」就成功；沒看到就先停在這裡，看 README 的「出問題時」。

## 3. 接上 Slack

照 README 第 3 到 6 步。貼 token 時自己在終端機跑：

    $hub slack login

## 4. 週用量上限與自動叫醒（選用）

    bash claude-hub-windows/install.sh --usage-mod

它會在 `~/.claude/settings.json` 的 `env` 加上 `CLAUDE_CODE_PLUGIN_DIRS`。裝完要完全結束 Claude 再打開。

要在每則 Slack 回覆下面帶上本週剩餘用量（頻道裡每個人都看得到），再跑：

    $hub slack usage-line on

## 只有 Mac 會遇到的狀況

| 狀況 | 處理 |
|---|---|
| 跳出「python 想要使用鑰匙圈裡的機密資訊」 | 多半是 Python 更新過。確認是你自己裝的 claude-hub，輸入 Mac 密碼後選「永遠允許」。允許的對象是 Python 本身，用同一個 Python 跑的其他程式可能也讀得到，所以不要用它跑來路不明的程式 |
| 安裝時說「系統沒有接受自動啟動」 | 到「系統設定 → 一般 → 登入項目」，打開 claude-hub 或 python 的背景執行，再跑一次 `install.sh` |
| 安裝時說「已經有別的東西」 | `~/.claude-hub` 有別的程式在用。先設 `export CLAUDE_HUB_HOME=~/claude-hub-data` 再安裝，之後更新和移除也要先設。說明和管理頁裡寫的 `~/.claude-hub`，都要換成這個資料夾 |
| 安裝時說「一個帳號只能裝一份」 | 已經裝在別的位置。兩份會共用鑰匙圈和 hook，要換位置得先移除原本的 |
| 蓋上螢幕後收不到 | Mac 睡著了，背景程式也會停。用雲端分流的話，醒來後會補送 |

## 更新與移除

- 更新：`git pull`，再跑一次 `install.sh`。
- 移除：`bash claude-hub-windows/uninstall.sh`，設定與信件紀錄預設留著；加 `--all` 連資料一起刪。
