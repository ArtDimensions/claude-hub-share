# slack-router：Slack 訊息的雲端分流

一個 Slack 機器人，多台電腦。Slack 把訊息送到這裡，再由這裡交給負責該頻道的那台電腦；電腦關機時訊息會排隊。

    Slack ──▶ 雲端（驗簽章、去重、選電腦、排隊）◀── 主動連出 ── Mac／Windows 的 claude-hub
    Slack 討論串 ◀────────────── 各台用機器人 token 直接回覆 ──────────────┘

## 訊息分給誰

**在管理頁設定過的頻道，只看管理頁**：指定哪台就給哪台，訊息裡寫 `mac:`、`pc:` 不影響。換電腦時，舊討論串和排隊中的訊息會一起移過去。

沒在管理頁設定過的，由上而下，先符合先用。只會分給有登記該頻道的電腦。

1. @ 機器人後面接 `mac:` 或 `pc:`（電腦名稱加冒號，全形也可以）→ 指定那台。
2. 同一個討論串 → 上次處理的那台。
3. 最早登記這個頻道的那台。

這種頻道不用在雲端設定：每台電腦連上時會回報自己開著哪些頻道。

## 管理頁（選用）

`admin/` 是另一個 Worker：登入後左邊是每台電腦開著的 session，右邊是 Slack 頻道。把 session 拖進頻道（或在頻道裡選）就換好了；誰能 @、開關、暫停電腦、週用量上限也在這裡。

- **對應**：一個頻道裡的一個機器人只有一格，只放得下一個 session；同一個 session 可以放進很多頻道。
- **頻道自動出現**：機器人被加進頻道，一分鐘左右就會出現，設定好誰可以 @ 才開始收。Slack App 要有 `groups:read`（私人頻道）和 `channels:read`（公開頻道），少的話管理頁會提示；沒有也能貼連結新增。
- **session 自動出現**：電腦 1.5 以上，新開的幾秒內會出現。標示「還不能指定」的，在那個 session 傳一句話就好。
- **換 session 只動那個頻道**：session 本來就在收某個收件匣就沿用，沒有的話電腦會幫它建一個專用的（`s-` 開頭）。關掉再開同一個 session 會自己接回。

- 頻道設定存在雲端，跟著每則訊息送到電腦，電腦再照這份名單檢查。排隊期間改過名單，補送時照新的。
- session 只能從電腦回報的清單選，指不到任意資料夾。1.4 以前的電腦只回報收件匣，要多一個得先在那台登記收件匣。
- 電腦回報的是 session 名稱、機器人所在的頻道、待處理數量、Slack 成員名單、週用量，不含訊息內容和資料夾路徑。
- 🔒 能進這頁的人就能決定誰可以指揮 Claude。要同時通過 Cloudflare Access 登入和 `ADMIN_EMAILS` 名單才進得去；沒開 Access 或名單沒設，一律擋掉。登入用的帳號要開兩步驟驗證。
- 移除頻道會一起刪掉它還在排隊的訊息。只是暫時不收，用開關就好：關閉期間的新訊息不收，關閉前已經在排隊的等打開再送。
- 接手電腦自己登記的頻道後再移除，不會退回電腦上的舊名單，那個頻道就是不收了。要再用就重新新增。
- 電腦要裝 1.2 以上的版本，才會回報 session，也才能接管理頁設定的頻道；1.3 以上才看得到版本。

### 給 AI 用的指令

電腦上的 Claude 用 `claude-hub board` 看和改管理頁的內容，不用操作網頁；`claude-hub board help` 有全部用法。

| 能直接做 | 只能提出，要你在管理頁按同意 |
|---|---|
| 把頻道換給同一台電腦的另一個 session | 誰可以 @ |
| 開關頻道 | 新增、移除頻道 |
| 暫停或恢復電腦、改一台電腦的週用量上限 | 把頻道換到另一台電腦 |

- 移除不能跟其他修改一起提出；每台電腦最多 10 項等著同意。同意時才會去動那台電腦。
- ⚠️ 電腦自己登記的頻道（`claude-hub slack channel add`）不經過這裡，會直接開始收。管理頁「電腦自己登記的頻道」會列出是哪台在收；在管理頁設定過或移除過的頻道不受影響。
- 🔒 AI 會讀 Slack 訊息，可能被訊息騙去加人，所以名單不讓它直接改。換到另一台電腦也要同意，是怕一把電腦金鑰外流就能把訊息都轉走。接上新電腦完全不開放。
- 提出的內容照資料顯示，附上頻道 ID、機器人與 Slack 使用者 ID。名字是電腦報的，同名、各台報的不一樣、或從沒在名單上的人會另外標出來；「AI 寫的原因」只是它的說法，不是依據。
- 修改紀錄會寫明是哪台電腦的 AI 做的。

### 電腦

電腦只能送出申請，要不要接上由管理頁決定。

- **接上**：管理頁按「接上電腦」，複製那一行到電腦上跑（`claude-hub slack cloud join <管理頁網址> <邀請碼>`）。它會顯示比對碼並打開管理頁，比對碼一樣才按「允許」。邀請碼最多一小時有效、只能用一次，沒有它的申請一律不收。
- **接上之後**：交給管理頁管理的頻道要另外指定給它；它自己登記過、還沒交給管理頁的頻道，會直接開始收。
- **暫停**：連線留著，它的訊息在雲端排隊，恢復後補送，不會改給別台。
- **移除**：金鑰立刻作廢、斷線。交給它的頻道先排隊，等改給別台。要再接上就重新申請，會是一台新的電腦，頻道要重新指定。
- **取代**：重灌或換過金鑰的電腦，允許時選「取代」，頻道照舊交給它。
- **版本**：每台回報版本號與程式檔案的指紋，跟 `admin/releases.json` 比對，顯示最新版、可更新或被改過。這是電腦自己報的，用來抓「忘了更新」和「改了沒推回來」，不能當成安全檢查。
- **這台電腦**：由上面那行指令打開管理頁時，瀏覽器會記住是哪一台。只影響標示，不影響權限。

改了 Windows 或 Mac 的程式：改版本號 → `python3 tools/release.py` → 部署管理頁。順序反了，更新好的電腦會被標成「比管理頁還新」。

## 保證與限制

- 訊息先進佇列才回覆 Slack；電腦處理成功才從雲端刪除，沒成功每 5 分鐘再送一次。
- 沒人領的留 7 天。過期的會在那台電腦連上時告知少了幾則，寫進它的紀錄。
- 電腦離線時不在討論串發提示，看有沒有 👀。
- 還沒有電腦登記的頻道，訊息先留一小時，等到有電腦登記就送過去；一小時後丟掉。
- 極少數情況同一則會送兩次（例如處理到一半當機），電腦端會用頻道加時間去重。
- 週用量上限每台電腦各設各的，跟著下一則訊息送到那台才生效。沒在管理頁設過的，照電腦自己的（預設 97%）；1.4 以前設過的共用上限會繼續用，直到那台另外設定。
- 名單、用量上限、暫停名單都在各台電腦檢查。名單外的人 @ 的訊息也會經過佇列，由電腦擋下。
- 紀錄只有頻道、時間、結果，沒有訊息內容。

## 金鑰

| 項目 | 放哪裡 |
|---|---|
| Slack Signing Secret | Cloudflare secret，自己輸入；每個 Slack App 各一把 |
| 每台電腦的金鑰 | 只在那台電腦的系統金鑰庫。雲端只有它的 SHA-256，不是機密。在管理頁允許的存在雲端；也可以寫在 `wrangler.jsonc` 的 `MACHINES` |
| Slack 機器人 token | 只在各台電腦，雲端沒有 |

撤銷一台電腦：在管理頁移除，連線會立刻斷開，`MACHINES` 裡就算還寫著也不再有效。沒用管理頁的話，從 `MACHINES` 拿掉那一行，重新部署。沒在管理頁設定過的頻道，留給它的訊息會改給其他登記同一頻道的電腦。

## 部署

標「自己」的步驟要本人操作，其餘可以交給 Claude。先在這個資料夾跑 `npm ci`（需要 Node.js 22 以上）。

1. **自己**：準備 Cloudflare 帳號，免費方案就夠。已經有帳號在跑正式服務的話，另開一個免費帳號（後台 Accounts → Create Account），額度才不會互相影響。
2. **自己**：在這個資料夾登入，瀏覽器出現時只勾要用的那個帳號。之後在這個資料夾下的指令都只會用這個帳號，不影響其他專案：

       npx wrangler auth create claude-hub
       npx wrangler auth activate claude-hub .

3. 把這個帳號的 ID（`npx wrangler whoami` 看得到）填進 `wrangler.jsonc` 的 `account_id`，才不會部署到別的帳號。
4. 要用管理頁的話跳過這步，之後用 `slack cloud join` 接電腦。不用的話，在要接的電腦上跑 `claude-hub slack cloud key`，把印出來的識別碼填進 `MACHINES`，例如 `"MACHINES": { "pc": "…" }`。
5. **自己**：Slack App → Basic Information → Signing Secret，用下面這行貼上。問要不要建立新的 Worker 時選 `y`：

       npx wrangler secret put SLACK_SIGNING_SECRET

6. `npm run deploy`，得到 `https://slack-router.你的子網域.workers.dev`。全新的帳號會先請你取子網域名稱。
7. **自己**：Slack App 設定 → Event Subscriptions 的 Request URL 填 `https://slack-router.你的子網域.workers.dev/slack/events`，出現 Verified 後存檔 → Socket Mode 關掉。
8. 要用管理頁的話，先做完下一節，再到管理頁按「接上電腦」，照那一行跑。不用的話，在電腦上跑 `claude-hub slack cloud on wss://slack-router.你的子網域.workers.dev/connect`，再 `claude-hub stop`、`claude-hub start`。`status` 顯示 connected 就完成。

### 管理頁

先完成上面的部署（第 1 到 7 步），電腦也都更新到 1.3 以上。

1. 把 `account_id` 也填進 `admin/wrangler.jsonc`。
2. 建一個暫存檔 `secrets.json`，內容是 `{"ADMIN_EMAILS":"你的 email"}`，好幾個用逗號隔開。用 Cloudflare 帳號登入的話，要填那個帳號的 email。
3. `npm run deploy`，再 `npm run deploy:admin -- --secrets-file secrets.json`，完成後刪掉暫存檔。這時打開網址會顯示「不能開啟」，是正常的，因為還沒有登入保護。
4. **自己**：後台 → Zero Trust → 開始使用，選免費方案。會要付款資料，應付金額要是 $0。
5. 後台 → Workers 和 Pages → `claude-hub-admin` → 網路安全 → 啟用存取。範圍改成「所有 Traffic」（預設只保護預覽），政策選「Cloudflare 帳戶」，套用。
   - ⚠️ 不要開 Workers 總覽頁右側「整個帳戶」的 Cloudflare Access，那會連 `slack-router` 一起擋，Slack 和電腦都連不上。
   - ⚠️ 不要選「電子郵件網域」填 gmail.com，那等於所有 Gmail 使用者都過得了第一關。
6. 打開 `https://claude-hub-admin.你的子網域.workers.dev`，登入後看得到頁面就完成。用無痕視窗再開一次，確認沒登入的人只看得到登入頁。

### 再加一個機器人（Slack App）

雲端和電腦都要 1.4 以上，先更新雲端再更新電腦。第一個 App 不用動。

1. **自己**：新的 Slack App → Basic Information，看 App ID（`A` 開頭）和 Signing Secret。用下面這行貼上 Signing Secret，名稱最後換成它的 App ID：

       npx wrangler secret put SLACK_SIGNING_SECRET_A0XXXXXXXXX

2. **自己**：Event Subscriptions 的 Request URL 填同一個網址（`…/slack/events`）→ Socket Mode 關掉。
3. **自己**：在要用它回覆的電腦加上它的 `xoxb-` token，再重開收信程式。Windows 是 `claude-hub slack bot add`；Mac 是 `relay.py bot add`。它要有 `users:read` 權限，程式才認得出是哪個 App。
4. 管理頁「新增頻道」會多一個「哪個機器人」。同一個頻道有兩個機器人時，各自新增一次，名單、開關、session 都分開。

- 頻道在雲端的名稱：第一個 App 就是頻道 ID，其他的是 `App ID:頻道 ID`。電腦上則是主要機器人用頻道 ID。回覆指令裡看到這種寫法是正常的，照貼就好。
- 🔒 一把 Signing Secret 只能代表自己的 App。電腦沒有某個機器人的 token，就收不到它的訊息；訊息先留在雲端。有哪些 token 是電腦自己報的，所以只允許信任的電腦接上。
- 🔒 `SLACK_SIGNING_SECRET` 是哪個 App，雲端收到第一則 @ 就記住，之後不能換成別的 App：換了會全部被擋（log 有 `wrong app`）。要換機器人，請用上面的步驟多加一個。
- 雲端還沒收過第一個 App 的 @ 時，如果電腦上有兩個機器人都沒設密鑰，會請你先在 Slack @ 它一次。
- 收不到信、Slack 卻顯示 Verified：多半是密鑰名稱裡的 App ID 打錯，看 log 的 `wrong app`。
- 退回 1.4：先退管理頁，再退雲端。新管理頁配舊雲端會打不開。
- 雲端要退回 1.3 以前：先在管理頁把其他機器人的頻道移除（連同排隊中的訊息），再退。舊版不分機器人，會用錯名單。只有一個機器人就不用。更新過的電腦可以留著，收信照常。

退回：Slack App 把 Socket Mode 打開，電腦上跑 `claude-hub slack cloud off` 再重開。直接連 Slack 需要 `xapp-` token，切換前先確認那把還在。

## 開發

    npm install
    npm run check
    pip install websocket-client
    python tests/test_all.py        # 整段測試，在本機跑，不會連到 Cloudflare 或 Slack；可以分組同時跑，組名寫在檔案開頭

`client/cloud_link.py` 是各台電腦共用的連線程式。改這裡，再複製到 `claude-hub-windows/claude_hub/`，兩份要一模一樣。
