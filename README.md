# claude-hub

**在 Slack @ 機器人，你電腦上的 Claude Code 就開工；做完，回到原本的討論串。**

![管理頁：左邊是開著的 session，右邊是 Slack 頻道，拖過去就由它收信](管理頁.png)

（畫面是示範資料）

Claude 用的是你電腦上原本的專案資料夾、記憶和工具，不是另外開一個什麼都不知道的機器人。團隊不用碰你的電腦，在頻道講一聲就好。

## 它會做什麼

- **一個頻道交給一個 session**：把 session 拖到頻道上就換好。一個 session 可以收很多頻道。
- **session 關著也沒關係**：有人 @，會自動請 Claude App 把它打開再送進去（選裝的外掛）。
- **電腦關機也不漏信**：訊息在雲端排隊，最多 7 天，開機後照順序補送。
- **多台電腦、多個機器人**：每個頻道各自指定給哪台電腦的哪個 session。
- **名單以外的人叫不動**：每個頻道各有名單，也可以單獨暫停一個人。
- **做完不會忘記回**：收了信還沒回，Claude 收工前會被擋下來。
- **額度不會被用光**：週用量到上限，機器人先回覆，不叫醒 Claude。也可以讓每則回覆自動帶上本週剩餘用量，預設是關的。
- **AI 也能操作**：Claude 用指令看狀態、換 session。加人、換電腦這類權限只能提出，由你按同意。

## 分成兩個部分

```mermaid
flowchart TB
    S["Slack 頻道"] -->|"@ 機器人"| W["雲端 Worker<br>驗證、排隊、分給哪台"]
    W <-->|"電腦主動連出去"| P["電腦上的收信程式<br>檢查名單、送進 session"]
    P --> C["Claude Code session"]
    C -->|"回到原討論串"| S
    A["管理頁"] --> W
```

| | 電腦上的收信程式 | 雲端 Worker |
|---|---|---|
| 要不要裝 | 一定要 | 選用 |
| 跑在哪裡 | 你的 Windows 或 Mac | 你自己的 Cloudflare 帳號，免費方案就夠 |
| 做什麼 | 檢查名單、送進 session、送出回覆 | 關機時排隊、分給多台電腦、管理頁 |
| 說明 | [claude-hub-windows](claude-hub-windows/README.md) | [slack-router](slack-router/README.md) |

只有一台電腦、關機時漏信也沒關係，只裝收信程式就能用。要有上面那個管理頁，兩個都要裝。

## 安裝：交給你的 Claude

1. 裝 Git。

   Windows，在 PowerShell 跑，裝完重開 PowerShell：

       winget install Git.Git

   Mac，在「終端機」跑，照跳出的視窗按「安裝」：

       xcode-select --install

2. 下載。

   Windows：

       git clone https://github.com/ArtDimensions/claude-hub-share C:\Projects\claude-hub

   Mac：

       git clone https://github.com/ArtDimensions/claude-hub-share ~/Projects/claude-hub

3. 在剛下載的 `claude-hub` 資料夾開 Claude Code，貼上這句：

       讀 AGENTS.md，照裡面的步驟幫我裝好，能自己做的直接做。

不想裝 Git，也可以在 GitHub 頁面按 Code → Download ZIP，解壓縮到同一個位置，再做第 3 步。Mac 還是要做第 1 步，因為需要裡面附的 Python。

中途有幾步一定要你自己操作：建立 Slack App、貼上 token、把機器人加進頻道；要裝雲端的話，還有登入 Cloudflare。**token 只貼在 PowerShell 或終端機視窗，不要貼進和 Claude 的對話。**

裝好之後，平常怎麼收信、回信、換設定，AI 看 [AI操作說明](claude-hub-windows/docs/AI操作說明.md) 就會。

## 裝之前要知道

- **名單上的人可以從 Slack 指揮你電腦上的 Claude。** 一開始名單只放自己，試順了再加人。哪些事可以直接做、哪些要先問你，寫在專案的 `CLAUDE.md`，有[範本](claude-hub-windows/docs/CLAUDE.md範本.md)。
- Slack App 和 Cloudflare 都用你自己的帳號，訊息不會經過這個 repo 的作者。
- 雲端會暫存還沒送達的訊息，送達就刪。它沒有機器人的 token，不能替你發文。
- 它會在你的電腦上動這些地方：使用者資料夾裡的 `.claude-hub`、Claude 的 `settings.json`（加兩支 hook，會先備份）、登入時自動啟動的項目、系統的金鑰庫；裝自動叫醒時，再加一個環境變數。移除方式在 [Windows](claude-hub-windows/README.md) 和 [Mac](claude-hub-windows/docs/Mac.md) 說明的最下面。

## 測過哪些

| 項目 | Windows | Mac |
|---|---|---|
| 在全新的電腦上安裝、更新、移除 | 測過 | 測過 |
| 雲端分流、管理頁、多個機器人 | 在 Windows 11 實際收發過 | 還沒用這一版實際收發過 |
| 關機後補送 | 在 Windows 11 實際測過 | 還沒 |
| 自動叫醒 | 在 Windows 11 實際測過，那次從 @ 到送進 session 約 8 秒 | 還沒 |
| 回覆自動帶剩餘用量 | 在 Windows 11 實際測過 | 還沒 |
| 不裝雲端、直接連 Slack | 只通過自動測試 | 只通過自動測試 |

自動叫醒和送信用到 Claude Code 沒有正式公開的介面，Claude Code 改版後可能要跟著修。

## 更新

在這個資料夾請 Claude「更新 claude-hub」，或自己跑：

    git pull
    powershell -ExecutionPolicy Bypass -File .\claude-hub-windows\install.ps1

Mac 的第二行換成 `bash claude-hub-windows/install.sh`。設定、名單、信件紀錄都會保留。想改成自己的版本，在 GitHub 頁面按 Use this template 另開一份。填了自己的帳號設定，建議選 Private。

## 授權

非官方工具，和 Anthropic、Slack、Cloudflare 沒有關係。採 [MIT 授權](LICENSE)，不提供保固。
