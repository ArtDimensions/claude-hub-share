# claude-hub：電腦上的收信程式

在 Slack 頻道 @ 機器人，訊息就送進你電腦上指定的那個 Claude Code session；Claude 做完，再由機器人回到原討論串。

運作原理和設定檔寫在 [docs/運作說明.md](docs/運作說明.md)。裝好之後 Claude 平常怎麼收信、回信、換設定，寫在 [docs/AI操作說明.md](docs/AI操作說明.md)。

這份用 Windows 的指令寫。**Mac 先看 [docs/Mac.md](docs/Mac.md)**，裡面列出跟 Windows 不同的地方。

## 裝之前先知道

- **直接連 Slack 時，一定要另外開一個 Slack App，不能和別台電腦共用同一組 token。** 同一個 App 有兩台電腦連線時，Slack 會把每則訊息隨機分給其中一台，兩邊都會漏信。要兩台共用一個機器人，得改用雲端分流（看下面「改用雲端分流」）。
- **在 Windows 上，Claude 要跑在 Windows 本身，不能在 WSL 裡。** Claude Code 需要 2.1.234 以上（`claude --version`）。
- 需要 Python 3.10 以上。沒有的話：`winget install Python.Python.3.12`
- 已在 Windows 11 實測：本機訊息送得進 Claude，用雲端分流收發 Slack、關機期間排隊補送都正常（2026-12-24）。**直接連 Slack 的方式還沒在 Windows 上實測**，只有自動測試通過。
- 第 2 步先確認信送得進 Claude，再設定 Slack。

可以把整個資料夾交給 Windows 上的 Claude，請它照這份做第 1、2、4、6 步。第 3 步要你自己來，token 不要貼給 Claude。

## 1. 安裝

在這個資料夾開 PowerShell：

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

它會做這些事：

- 裝到 `%USERPROFILE%\.claude-hub`，使用獨立的 Python 環境。
- 在 `%USERPROFILE%\.claude\settings.json` 加兩支 hook，改之前先備份。
- 在「啟動」資料夾放一個捷徑，登入 Windows 時自動在背景執行。

不需要系統管理員權限。之後的指令都用這個變數（每開一個新的 PowerShell 視窗要重設一次）：

```powershell
$hub = "$env:USERPROFILE\.claude-hub\venv\Scripts\claude-hub.exe"
```

## 2. 登記專案資料夾，確認信送得進 Claude

收件匣名稱用小寫英文，自己取：

```powershell
& $hub inbox add my-site --folder "C:\Projects\my-site"
```

然後**完全關掉 Claude 再重開**，在那個資料夾開一個 session，請 Claude 執行：

    claude-hub.exe 的完整路徑 doctor --ping

（路徑是 `C:/Users/你的帳號/.claude-hub/venv/Scripts/claude-hub.exe`）

成功的話，對話裡會出現一則「[claude-hub 測試] 這則是從本機收件匣送進來的測試訊息」。這時 Slack 那兩項還是 `[X]`，屬於正常。

**沒看到測試訊息就先停在這裡**，看下面的「出問題時」。

## 3. 建立 Slack App（自己操作）

1. 開 https://api.slack.com/apps → Create New App → From a manifest，選你的 workspace，貼上 `slack\manifest.json` 的內容。機器人名稱預設是 `claude-windows`，可以先改。
2. Basic Information → App-Level Tokens → Generate，權限選 `connections:write`，得到 `xapp-` 開頭的 token。
3. Install App → 安裝到 workspace，得到 `xoxb-` 開頭的 token。
4. 在 PowerShell 執行下面這行，依序貼上兩把 token。貼上時畫面不會顯示，token 會存進 Windows 認證管理員：

```powershell
& $hub slack login
```

一分鐘內會自己連上，用 `& $hub status` 看到「Slack：connected」就是好了。

## 4. 登記頻道

需要兩種 ID：

- 頻道 ID（C 開頭）：頻道名稱 → 頻道詳細資料，最下面。
- 使用者 ID（U 開頭）：點那個人的個人檔案 → ⋮ → 複製成員 ID。

```powershell
& $hub slack channel add C0XXXXXXX --name 頻道名 --inbox my-site --allow U0AAAAAAA,U0BBBBBBB
```

只有 `--allow` 列出的人 @ 機器人才會送進來，記得把自己也列進去。最後在 Slack 把機器人加進頻道（在頻道裡輸入 `/invite @claude-windows`）。

## 5. 試一次

在頻道 @ 機器人說一句話，應該依序看到：

1. 那則訊息被按上 👀（代表已送進 Claude）。
2. Claude 的 session 收到信。
3. 機器人在同一個討論串回覆。

第一次回覆時，Claude 會問能不能執行 `claude-hub.exe reply`，允許並選擇之後不再詢問，不然每次都會停下來等你。

## 6. 寫好授權規則

在專案的 `CLAUDE.md` 加一節，寫清楚頻道裡的人可以直接要求什麼、什麼要先問你。範本在 [docs/CLAUDE.md範本.md](docs/CLAUDE.md範本.md)。沒寫的話，Claude 會一直回頭找你授權，或做了你沒打算開放的事。

## 7. 週用量上限與自動叫醒（選用）

裝一個外掛，多兩個功能：

- 週用量到 97% 時由機器人直接回「已達上限」，不叫醒 Claude。
- 有人 @、收信的 session 沒開時，自動請 Claude App 打開它。封存的不會被叫醒；同一個 session 一小時最多叫 3 次。

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -UsageMod
```

裝完要完全關掉 Claude 再重開。門檻可以改：`& $hub slack threshold 95`。不裝也能正常收信，只是不會自動擋，session 沒開時信會排隊，管理頁會顯示叫醒失敗。

裝了外掛後，也可以在每則 Slack 回覆的最下面自動帶一行「Claude 本週用量剩 57%，12/30（三）14:00 重置」。這行由程式加，不花額度；數字太舊時不顯示。頻道裡每個人都看得到，所以預設是關的：

```powershell
& $hub slack usage-line on
```

## 平常會用到的指令

| 想做的事 | 指令 |
|---|---|
| 看全部狀態 | `& $hub status` |
| 換另一個 session 收件 | 在那個 session 請 Claude 跑 `claude-hub.exe handover`。開在別的資料夾也可以，後面加收件匣名稱；之後重開會自己接回來 |
| 暫停或恢復一個頻道 | `& $hub slack channel off C0XXXXXXX`（`on` 恢復） |
| 暫停或恢復全部 Slack | `& $hub slack off`（`on` 恢復） |
| 暫停一個人，不讓對方看到提示 | `& $hub slack mute C0XXXXXXX U0XXXXXXX`（`unmute` 恢復） |
| 看哪些討論串還沒回完 | `& $hub threads my-site` |
| 看紀錄（不含訊息內容） | `& $hub logs` |
| 停止、啟動背景程式 | `& $hub stop`、`& $hub start` |

暫停期間的訊息不會補送，恢復後要請對方重新 @。

## 改用雲端分流（選用）

Slack 先把訊息送到雲端，再分給負責該頻道的電腦，關機時會排隊。雲端程式與完整步驟在另一個資料夾 `slack-router`。

有部署管理頁的話，在管理頁按「接上電腦」，複製給你的那一行來跑，長得像這樣：

```powershell
& $hub slack cloud join https://claude-hub-admin.你的子網域.workers.dev 邀請碼
```

它會顯示比對碼並打開管理頁，確認比對碼一樣再按「允許」，這台就會改由雲端收信。原本直接連 Slack 的電腦只會登記，不會改收信方式，因為 Slack App 要一起切換。

沒有管理頁的話：

```powershell
& $hub slack cloud key
```

印出來的識別碼交給部署雲端的人。它不是密碼，金鑰本身留在認證管理員。雲端部署好、Slack App 切換過去之後：

```powershell
& $hub slack cloud on wss://雲端網址/connect
& $hub stop
& $hub start
```

`& $hub status` 看到「Slack：connected」就是好了。用雲端分流不需要 `xapp-` token，`slack login` 問到時按 Enter 跳過。

這台要用好幾個機器人時，自己在 PowerShell 跑 `& $hub slack bot add` 貼上另一個的 `xoxb-` token，再 `& $hub stop`、`& $hub start`。`& $hub slack bot` 列出目前有哪些。雲端那邊的設定看 `slack-router/README.md` 的「再加一個機器人」。

有部署管理頁的話，頻道、名單、開關、用量上限都在那裡改，這台不用登記收件匣：新開的 session 會自己出現在管理頁，拖到頻道就開始收。Claude 要看或改時用 `claude-hub board`（`& $hub board help` 看用法），名單、新增與移除頻道、換電腦只能提出，要你在管理頁同意。在管理頁設定過的頻道會自動記進這台的 `slack.json`，這裡的指令不能改它。

## 出問題時

先請 Claude 在專案資料夾跑 `claude-hub.exe doctor --ping`，每一項 `[X]` 下面都有處理方式。

| 狀況 | 原因與處理 |
|---|---|
| 「session 有收訊口與通行碼」是 `[X]` | Claude Code 太舊，或 session 開在 WSL 裡 |
| 「找得到 session 登記卡」是 `[X]` | 這版 Claude Code 的登記方式可能改了。看 `%USERPROFILE%\.claude\sessions` 裡有沒有 `.json`，把檔案的欄位名稱（不用內容）交給 Claude，請它對照 `claude_hub/inbox.py` 的 `resolve` 修正 |
| 測試訊息顯示已送進，但對話裡沒出現 | 訊息送到了但 Claude 沒收下。記下 `claude --version`，再看 Claude 有沒有跳出要你核准的訊息 |
| 有 @ 但沒有 👀 | `& $hub status` 看那個收件匣是不是「可送達」。session 沒開時信會排隊，開了才送達、才按 👀 |
| `& $hub logs` 有 `not_allowed` | 那個人不在名單 |
| `& $hub logs` 有 `unregistered` | 頻道 ID 沒登記或打錯 |
| `& $hub logs` 完全沒有那則 | 機器人沒加進頻道，或 @ 到別的機器人 |
| status 顯示 `cloud_unauthorized` | 雲端不認得這台。重跑 `slack cloud key`，確認識別碼和雲端設定的一樣 |
| status 顯示 `cloud_replaced` | 另一台電腦或另一支程式用了同一把金鑰 |
| 背景程式起不來 | 看 `%USERPROFILE%\.claude-hub\serve.err` |
| 裝完找不到 `claude-hub.exe` | 被防毒軟體隔離，到隔離區還原 |

想確認程式本身在你的 Windows 上正常，可以跑測試，約 10 秒，不會連 Slack：

```powershell
& "$env:USERPROFILE\.claude-hub\venv\Scripts\python.exe" -m unittest discover -s tests
```

其中 `test_wire_format` 會真的開一個 Windows 具名管道來收發，是最值得看的一項。

## 更新與移除

- 更新：在 repo 資料夾 `git pull`，再重跑 `install.ps1`，設定與紀錄會保留。裝過第 7 節的外掛會一起更新，更新後要完全關掉 Claude 再重開。
- 移除：`powershell -ExecutionPolicy Bypass -File .\uninstall.ps1`，設定與信件紀錄預設留著；加 `-All` 連資料一起刪。
