# 給 AI 的指引

先看使用者要什麼：

- **還沒裝、要安裝或更新** → 照這份做。
- **已經裝好，要收信、回信、換設定、查問題** → 讀 [claude-hub-windows/docs/AI操作說明.md](claude-hub-windows/docs/AI操作說明.md)，不用看這份。

claude-hub 分成兩個部分：

| 部分 | 資料夾 | 要不要裝 |
|---|---|---|
| 電腦上的收信程式：檢查名單、把信送進 session、送出回覆 | `claude-hub-windows` | 一定要 |
| 雲端 Worker：關機時排隊、分給多台電腦、管理頁 | `slack-router`，管理頁在裡面的 `admin` | 選用，部署到使用者自己的 Cloudflare |

安裝時，你的任務是幫使用者把 claude-hub 裝在這台電腦，讓 Slack 頻道裡 @ 機器人的訊息送進指定的 Claude Code session。使用者多半不是工程師：能自己做的直接做，一次只請對方做一件事，講清楚要按哪裡、完成後會看到什麼。

**先看這台是什麼系統。** Windows 照下面做；Mac 先讀 `claude-hub-windows/docs/Mac.md`，這份的 `install.ps1` 換成 `install.sh`、PowerShell 換成「終端機」，其餘步驟一樣。

細節以 `claude-hub-windows/README.md` 為準，走雲端分流再讀 `slack-router/README.md`。先讀完再動手。

## 不能做的事

- 不要讀取、顯示 token、Signing Secret 或金鑰，也不要請使用者貼進對話。它們只由使用者自己貼在 PowerShell 或終端機視窗。
- 不要打開或截圖 Slack App 的 Basic Information、OAuth & Permissions、Install App 頁，上面有密鑰。
- 不要替使用者按授權的「允許」，也不要替對方決定名單要放誰。
- 在 Windows 上不要用 WSL 安裝。Claude Code 和這套程式都要直接跑在 Windows 上。
- Mac 的 `~/.claude-hub` 已經有東西、又不是這套裝的，不要刪也不要蓋過去，先問使用者。
- 不要和別台電腦共用同一組 Slack token；兩台同時直接連線，訊息會隨機分給其中一台。

## 1. 先問清楚

一次問完：

1. 哪個專案資料夾的 Claude 要收信？
2. 用哪個 Slack 頻道？建議先開一個只有自己的私人頻道測試。
3. 電腦關機時的訊息要不要留著、開機後補送？會不會有第二台電腦共用同一個機器人？
4. 要不要一個網頁管理頁，用拖拉的方式決定哪個頻道交給哪個 session？
5. Slack 裡的人怎麼稱呼使用者？（用在信的開頭）

第 3、4 題都是否 → **直接連 Slack**，不需要 Cloudflare，步驟少。有一題是 → **雲端分流**，要一個免費的 Cloudflare 帳號。

兩種方式的實測狀況不同，要如實告訴使用者：雲端分流和管理頁已在 Windows 11 實際收發過（2026-12-24）；直接連 Slack 只通過自動測試，還沒有實際收發過。Mac 測過安裝、更新、移除，和把信送進收訊口，還沒有用真的 Slack 收發過。

## 2. 安裝程式

1. 確認 `claude --version` 是 2.1.234 以上。Python：Windows 要 3.10 以上，缺的用 winget 裝；Mac 要 3.9 以上，沒有就跑 `xcode-select --install`，請使用者在跳出的視窗按「安裝」。
2. Windows 執行 `powershell -ExecutionPolicy Bypass -File .\claude-hub-windows\install.ps1`；Mac 執行 `bash claude-hub-windows/install.sh`。
3. 之後的指令，下面都用 `$hub` 代表：Windows 是 `%USERPROFILE%\.claude-hub\venv\Scripts\claude-hub.exe`，Mac 是 `~/.claude-hub/venv/bin/claude-hub`。
4. 跑測試：在 `claude-hub-windows` 資料夾用同一個 `venv` 裡的 `python`（Windows 是 `Scripts\python.exe`，Mac 是 `bin/python`）跑 `-m unittest discover -s tests`，應該全部通過。

## 3. 先確認信送得進 Claude

1. `$hub inbox add <小寫英文名稱> --folder "<專案資料夾>"`
2. 請使用者完全關掉 Claude 再重開，在**那個專案資料夾**開 session，貼上：「讀 <這個 repo 的完整路徑>/AGENTS.md，從第 3 節第 3 步接著做。」你目前的 session 到這裡結束。
3. 在新的 session 跑 `$hub doctor --ping`，對話裡要真的出現「[claude-hub 測試]」那則訊息。Slack 的項目還是 `[X]`，屬於正常。

**沒看到測試訊息就停在這裡**，照 `claude-hub-windows/README.md` 的「出問題時」處理，不要先去設定 Slack。

## 4. Slack App（使用者操作，你帶路）

1. https://api.slack.com/apps → Create New App → From a manifest → 選 workspace → 貼上 `claude-hub-windows/slack/manifest.json` 的內容。公司的 workspace 可能要管理員核准。
2. **只有直接連 Slack 要做**：Basic Information → App-Level Tokens → Generate，權限選 `connections:write`，得到 `xapp-` token。
3. Install App → 安裝，得到 `xoxb-` token。
4. 請使用者自己開 PowerShell 執行 `& "$env:USERPROFILE\.claude-hub\venv\Scripts\claude-hub.exe" slack login`；Mac 是開「終端機」執行 `~/.claude-hub/venv/bin/claude-hub slack login`。第一次問 `xapp-`（雲端分流按 Enter 跳過），第二次問 `xoxb-`。貼上時畫面不顯示，屬於正常。

## 5. 雲端分流（選了才做）

照 `slack-router/README.md` 的「部署」做，順序不要換。你要做的重點：

- `slack-router/wrangler.jsonc` 的 `account_id` 換成使用者自己的。
- 接電腦有兩種做法，選一種：
  - **要管理頁**：`MACHINES` 留空，照「管理頁」一節部署，再由使用者在管理頁按「接上電腦」，複製那一行到自己的 PowerShell 或終端機跑，比對碼一樣才由使用者按「允許」。之後第 6 節的第 1、4 步不用跑，改成把機器人加進頻道後，由使用者在管理頁設名單、選 session。
  - **不要管理頁**：`MACHINES` 填 `{ "pc": "<$hub slack cloud key 印出的識別碼>" }`。識別碼不是密碼，可以顯示。
- 登入 Cloudflare 和貼 Signing Secret 由使用者操作。
- 部署前先跟使用者說會部署到哪個帳號，得到同意再跑 `npm run deploy`。
- 部署後確認沒帶簽章的請求會被擋：對 `/slack/events` 送 POST 應該得到 401。
- Slack App 的 Request URL 顯示 Verified 並存檔後，再把 Socket Mode 關掉。
- 不要管理頁的，最後跑 `$hub slack cloud on wss://<網址>/connect`，然後 `$hub stop`、`$hub start`。

## 6. 登記頻道並測試

1. `$hub slack channel add <C 開頭的頻道 ID> --name <頻道名> --inbox <收件匣名稱> --allow <使用者自己的 U 開頭 ID>`。ID 的找法在 `claude-hub-windows/README.md` 第 4 步。
2. 把使用者資料夾裡 `.claude-hub` 的 `slack.json` 的 `owner_name` 改成使用者的稱呼，再 `$hub stop`、`$hub start`。
3. 請使用者在頻道輸入 `/invite @機器人名稱`。
4. `$hub status` 顯示「Slack：connected」後，在專案資料夾的 session 跑 `$hub handover`。
5. 請使用者 @ 機器人說一句話。要看到三件事才算成功：那則有 👀、你收到信、你照信末的指令回到原討論串。
6. 雲端分流再測離線：`$hub stop`，請使用者發兩則，再 `$hub start`，確認兩則依序送到、沒有重複。

## 7. 收尾

1. 和使用者一起把 `claude-hub-windows/docs/CLAUDE.md範本.md` 填好，放進專案的 `CLAUDE.md`：哪些事頻道裡的人可以直接要求，哪些要先問使用者。這決定別人能叫你做什麼，內容要由使用者拍板。
2. 問使用者要不要裝自動叫醒：有人 @、session 沒開時，自動請 Claude App 打開它。要的話，Windows 跑 `install.ps1 -UsageMod`，Mac 跑 `install.sh --usage-mod`。它會多設一個環境變數，裝完要完全關掉 Claude 再重開。
   裝了之後，再問要不要讓每則 Slack 回覆下面自動帶上本週剩餘用量。**頻道裡每個人都看得到**，使用者說要才跑 `$hub slack usage-line on`。
3. 在同一節 `CLAUDE.md` 加一行：「收信、回信、換設定照 <這個 repo 的完整路徑>/claude-hub-windows/docs/AI操作說明.md」，之後的 session 才找得到。
4. 提醒使用者：名單上的人都能指揮這台電腦的 Claude。要加人，有管理頁就在管理頁加，沒有就用 `--allow` 重新登記。
5. 告訴使用者怎麼暫停：`$hub slack off`，或管理頁上的開關。
6. 用這個格式回報：版本、測試通過幾項、`doctor --ping` 結果、Slack 測試結果、還沒驗證的事。

## 更新

`git pull` 後重跑 `install.ps1`（Mac 是 `install.sh`）。`wrangler.jsonc` 有自己的設定，拉取衝突時保留使用者的 `account_id` 和 `MACHINES`。雲端程式有改才需要重新部署，部署前先問。
