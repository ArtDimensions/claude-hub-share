# slack-router：Slack 訊息的雲端分流

一個 Slack 機器人，多台電腦。Slack 把訊息送到這裡，再由這裡交給負責該頻道的那台電腦；電腦關機時訊息會排隊。

    Slack ──▶ 雲端（驗簽章、去重、選電腦、排隊）◀── 主動連出 ── Mac／Windows 的 claude-hub
    Slack 討論串 ◀────────────── 各台用機器人 token 直接回覆 ──────────────┘

## 訊息分給誰

由上而下，先符合先用。只會分給有登記該頻道的電腦。

1. @ 機器人後面接 `mac:` 或 `pc:`（電腦名稱加冒號，全形也可以）→ 指定那台。
2. 同一個討論串 → 上次處理的那台。
3. 最早登記這個頻道的那台。

不用在雲端設定頻道。每台電腦連上時會回報自己開著哪些頻道，把頻道從 Mac 搬到 Windows，就是在 Mac 停用、在 Windows 登記。

## 保證與限制

- 訊息先進佇列才回覆 Slack；電腦處理成功才從雲端刪除，沒成功每 5 分鐘再送一次。
- 沒人領的留 7 天。過期的會在那台電腦連上時告知少了幾則，寫進它的紀錄。
- 電腦離線時不在討論串發提示，看有沒有 👀。
- 還沒有電腦登記的頻道，訊息先留一小時，等到有電腦登記就送過去；一小時後丟掉。
- 極少數情況同一則會送兩次（例如處理到一半當機），電腦端會用頻道加時間去重。
- 名單、用量上限、暫停名單都在各台電腦檢查，雲端不存名單。名單外的人 @ 的訊息也會經過佇列，由電腦擋下。
- 紀錄只有頻道、時間、結果，沒有訊息內容。

## 金鑰

| 項目 | 放哪裡 |
|---|---|
| Slack Signing Secret | Cloudflare secret，自己輸入 |
| 每台電腦的金鑰 | 只在那台電腦的系統金鑰庫。雲端只有它的 SHA-256，寫在 `wrangler.jsonc` 的 `MACHINES`，不是機密 |
| Slack 機器人 token | 只在各台電腦，雲端沒有 |

撤銷一台電腦：從 `MACHINES` 拿掉那一行，重新部署，連線會立刻斷開。留給它的訊息會改給其他登記同一頻道的電腦。

## 部署

標「自己」的步驟要本人操作，其餘可以交給 Claude。先在這個資料夾跑 `npm ci`（需要 Node.js 22 以上）。

1. **自己**：準備 Cloudflare 帳號，免費方案就夠。已經有帳號在跑正式服務的話，另開一個免費帳號（後台 Accounts → Create Account），額度才不會互相影響。
2. **自己**：在這個資料夾登入，瀏覽器出現時只勾要用的那個帳號。之後在這個資料夾下的指令都只會用這個帳號，不影響其他專案：

       npx wrangler auth create claude-hub
       npx wrangler auth activate claude-hub .

3. 把這個帳號的 ID（`npx wrangler whoami` 看得到）填進 `wrangler.jsonc` 的 `account_id`，才不會部署到別的帳號。
4. 在要接的電腦上跑 `claude-hub slack cloud key`，把印出來的識別碼填進 `MACHINES`，例如 `"MACHINES": { "pc": "…" }`。
5. **自己**：Slack App → Basic Information → Signing Secret，用下面這行貼上。問要不要建立新的 Worker 時選 `y`：

       npx wrangler secret put SLACK_SIGNING_SECRET

6. `npm run deploy`，得到 `https://slack-router.你的子網域.workers.dev`。全新的帳號會先請你取子網域名稱。
7. **自己**：Slack App 設定 → Event Subscriptions 的 Request URL 填 `https://slack-router.你的子網域.workers.dev/slack/events`，出現 Verified 後存檔 → Socket Mode 關掉。
8. 在電腦上跑 `claude-hub slack cloud on wss://slack-router.你的子網域.workers.dev/connect`，再 `claude-hub stop`、`claude-hub start`。`status` 顯示 connected 就完成。

退回：Slack App 把 Socket Mode 打開，電腦上跑 `claude-hub slack cloud off` 再重開。直接連 Slack 需要 `xapp-` token，切換前先確認那把還在。

## 開發

    npm install
    npm run check
    pip install websocket-client
    python tests/test_all.py        # 整段測試，在本機跑，不會連到 Cloudflare 或 Slack

`client/cloud_link.py` 是各台電腦共用的連線程式。改這裡，再複製到 `claude-hub-windows/claude_hub/`，兩份要一模一樣。
