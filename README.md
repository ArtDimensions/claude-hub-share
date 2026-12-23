# claude-hub

在 Slack 頻道 @ 機器人，訊息就送進你 Windows 電腦上的 Claude Code；Claude 做完，再由機器人回到原討論串。

非官方工具，和 Anthropic、Slack、Cloudflare 沒有關係。採 [MIT 授權](LICENSE)，不提供保固。

## 最快的裝法：交給你的 Claude

1. 裝 Git，裝完重開 PowerShell：

       winget install Git.Git

2. 下載：

       git clone https://github.com/ArtDimensions/claude-hub-share C:\Projects\claude-hub

3. 在 `C:\Projects\claude-hub` 開 Claude Code，貼上這句：

       讀 AGENTS.md，照裡面的步驟幫我裝好，能自己做的直接做。

不想裝 Git，也可以在 GitHub 頁面按 Code → Download ZIP，解壓縮到 `C:\Projects\claude-hub`，再做第 3 步。

中途有幾步一定要你自己操作：建立 Slack App、貼上 token、把機器人加進頻道。**token 只貼在 PowerShell 視窗，不要貼進和 Claude 的對話。**

## 裝之前要知道

- 名單上的人可以從 Slack 指揮你電腦上的 Claude。一開始名單只放自己，試順了再加人。
- Slack App 和 Cloudflare 都用你自己的帳號，訊息不會經過這個 repo 的作者。
- 它會在你的電腦上動四個地方：`%USERPROFILE%\.claude-hub`、Claude 的 `settings.json`（加兩支 hook，會先備份）、「啟動」資料夾的捷徑、Windows 認證管理員。移除方式在 [claude-hub-windows](claude-hub-windows/README.md) 最下面。

## 內容

| 位置 | 內容 |
|---|---|
| [AGENTS.md](AGENTS.md) | 給 AI 看的安裝步驟 |
| [claude-hub-windows](claude-hub-windows/README.md) | 裝在 Windows 上的收件程式 |
| [slack-router](slack-router/README.md) | 選用的雲端分流：關機時排隊，或一個機器人分給多台電腦 |

## 更新

在這個資料夾請 Claude「更新 claude-hub」，或自己跑：

    git pull
    powershell -ExecutionPolicy Bypass -File .\claude-hub-windows\install.ps1

設定、名單、信件紀錄都會保留。想改成自己的版本，在 GitHub 頁面按 Use this template 另開一份。填了自己的帳號設定，建議選 Private。
