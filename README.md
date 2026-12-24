# Apple 台灣整修品 Telegram 監控器

每 30 分鐘檢查一次 [Apple 台灣官方整修品商店](https://www.apple.com/tw/shop/refurbished)的全部商品，有新上架、下架、降價或漲價就傳 Telegram 通知你；每天午夜另外傳一則健康通知，讓你知道它還在運作。

不需要伺服器、全部免費：Google Apps Script 負責排程，GitHub Actions 負責檢查，Telegram Bot 負責通知。

**需要準備**：GitHub 帳號、Google 帳號、Telegram。照著下面的[設定](#設定)做大約 15 分鐘，不需要會寫程式。想讓 AI 助理（例如 Claude Code）幫你做，見 [docs/ai-setup.md](docs/ai-setup.md)。

## 會收到哪些通知

| 通知 | 什麼時候 |
|---|---|
| 🍎 整修品更新 | 有新上架、下架、降價或漲價時，同一次的變化彙總在一起；變化很多時會分成幾則，後面的標題有「（續）」 |
| 💚 Health | 每天台北時間 00:00 左右，附上目前追蹤幾項商品；Apple 網站的讀取異常或商品資料不完整會用 ⚠️ 列出來 |
| ⚠️ 執行失敗 | 只有我們這邊的問題才會報錯：`data/state.json` 損壞、Telegram 傳不出去，或通知已傳出但快照沒能存回 repository。Apple 網站讀不到、分類被拿掉都**不會**報錯 |
| ✅ 已啟動 | 第一次執行、建立基準資料時 |

**哪天午夜沒收到 Health 通知，就代表有地方壞了**，見[疑難排解](#疑難排解)。

## 設定

### 1. 建立 Telegram Bot

1. 在 Telegram 聯絡 `@BotFather`，輸入 `/newbot`，取得 Bot Token。
2. 開啟自己的 Bot 並按 **Start**。
3. 用瀏覽器開啟下面的網址（`bot` 和 Token 中間沒有空格、不用 `<>`），回傳資料裡的 `message.chat.id` 就是 Chat ID：

   ```text
   https://api.telegram.org/bot<你的 BOT TOKEN>/getUpdates
   ```

   看到 `{"ok":true,"result":[]}` 的話，再傳一則訊息給 Bot、重新整理即可。

<details>
<summary>想傳到群組或頻道</summary>

- **群組**：把 Bot 加進群組，在群組傳 `/start@你的Bot帳號`（Bot 看不到一般訊息），再開一次 `getUpdates` 找 `message.chat.id`。群組的 Chat ID 是負數（例如 `-1001234567890`），**負號要一起填**。
- **頻道**：把 Bot 設成頻道管理員，發一則貼文，到 `getUpdates` 找 `channel_post.chat.id`。

</details>

> Bot Token 不要寫進程式或貼到公開的地方；萬一曝光，到 BotFather 撤銷重發。

### 2. 設定 GitHub

1. 按右上角 **Fork**，再到你 fork 的 **Actions** 頁面按啟用（fork 預設停用 Actions）。fork 一定是公開的；想要私人 repository，改用 [github.com/new/import](https://github.com/new/import) 匯入並選 **Private**（會用到 Actions 免費分鐘數，每月約 1,500–1,700 分鐘，免費額度 2,000）。
2. **刪掉 `data/state.json`**（網頁上點開檔案 → 🗑️ → Commit）。那是原作者的商品快照，留著會收到一堆無關的變化通知。
3. **Settings → Secrets and variables → Actions → Secrets**，新增 `TELEGRAM_BOT_TOKEN` 與 `TELEGRAM_CHAT_ID`。
4. **Actions → Apple Refurbished Monitor → Run workflow** 手動執行一次，應該會收到「✅ 已啟動」。勾選 `health_check` 再跑一次，可以看 Health 通知的樣子。

> **之後不要按「Sync fork」**：會把原作者的 `data/state.json` 帶回來。新版本和更新內容發布在 [Releases](https://github.com/Teng91/apple-refurb-monitor/releases)；要更新程式，手動複製 `apple_refurb_monitor.py`（和有改到的 `.github/workflows/`、`Code.gs`）就好。不小心同步了，就再刪一次 `data/state.json` 並手動執行一次。

### 3. 設定 Google Apps Script 排程

1. 到 [script.google.com](https://script.google.com) 建立專案，貼上 `google_apps_script/Code.gs` 的全部內容，**把開頭的 `GITHUB_REPOSITORY` 改成你的 `帳號/repository名稱`**。
2. 建立 GitHub token：**Settings → Developer settings → Personal access tokens → Fine-grained tokens**，只選這個 repository，權限只給 **Actions: Read and write**。到期日設一年內，**並在行事曆記下到期日**：token 過期的唯一症狀是午夜不再收到 Health 通知。
3. Apps Script 的 **專案設定 → 指令碼屬性**，新增 `GITHUB_TOKEN`，值貼上剛才的 token。
4. 函式選單選 `triggerAppleRefurbMonitor` → **執行**，到 GitHub Actions 頁面確認多了一次執行。第一次會要求授權，看到「Google 尚未驗證這個應用程式」是正常的（腳本是你自己建的），點 **進階 → 前往（不安全）→ 允許**。
5. 執行 `installMonitorTrigger`，建立「每 30 分鐘檢查」和「每天 00:00 健康檢查」兩個觸發器。

<details>
<summary><code>Code.gs</code> 開頭的其他設定</summary>

| 設定 | 預設 | 說明 |
|---|---|---|
| `GITHUB_REF` | `main` | 在哪個分支上執行 workflow |
| `MONITOR_INTERVAL_MINUTES` | `30` | 幾分鐘檢查一次（只接受 1、5、10、15、30；私人 repository 設得比 30 短會超過免費分鐘數） |
| `HEALTH_HOUR` | `0` | 每天台北時間幾點傳健康通知（0–23） |
| `DISPATCH_RETRY_DELAYS_SECONDS` | `[10, 30, 60]` | GitHub 暫時錯誤時，每次重試前等幾秒 |

改完要再執行一次 `installMonitorTrigger`。真正在跑的是 Apps Script 裡那份，repository 裡的 `Code.gs` 只是副本。

</details>

## 追蹤哪些商品

整修品商店的**全部商品**都會追蹤，沒有篩選。每次執行會先讀[整修品首頁](https://www.apple.com/tw/shop/refurbished)找出所有分類，所以 Apple 新增分類會自動加入，拿掉的分類會自動不再檢查（裡面的商品會通知一次「已下架」）。例外是原本有 10 項以上商品的分類突然全空：通常是 Apple 網站異常，所以會先沿用上次的資料，見[疑難排解](#疑難排解)。

## 疑難排解

**午夜沒收到 Health 通知**：到 GitHub 的 **Actions** 頁面看 00:00 左右有沒有執行。

- **沒有執行**：到 Apps Script 的「執行項目」看錯誤，最常見是 `GITHUB_TOKEN` 過期（401），重新產生後更新指令碼屬性。
- **有，但失敗**：點進那次執行看 log。Telegram 傳不出去時，log 會寫 Telegram 給的原因，例如 `chat not found`（Chat ID 錯，或群組少了負號）、`bot was blocked by the user`（Bot 被封鎖）、`Unauthorized`（Bot Token 錯或被撤銷）。寫「TELEGRAM_BOT_TOKEN 格式不對」的話，是貼上時多了空白或其他字元，重新貼一次。
- **有，而且成功**：檢查兩個 Telegram Secrets、Bot 有沒有被封鎖；群組的話確認 Chat ID 有負號、Bot 還在群組裡。

想馬上測整條流程，在 Apps Script 執行 `triggerDailyHealthCheck` 即可。

**同樣的變化通知收到兩次**：上一次執行在傳到一半時失敗（會另外收到「執行失敗」），下一次會把整批變化重傳一次。寧可重複也不會漏掉。

**同一個商品先通知「已下架」，下一次又通知「新上架」**：可能是真的賣掉後又補貨，也可能是 Apple 的伺服器資料暫時不一致。商品不見時會先重新讀取兩次，都沒有才通知下架，所以誤報很少，但無法完全避免。

**「執行失敗」說商品快照損壞**：`data/state.json` 的內容壞了，通常是手動編輯或合併衝突造成的，修好之前每次檢查都會失敗並通知。刪掉 `data/state.json`，再到 **Actions → Apple Refurbished Monitor → Run workflow** 手動執行一次，會重新建立基準資料並傳「✅ 已啟動」。損壞期間的商品變化不會補通知。

**「執行失敗」說快照沒能 push 回 repository**：通知已經傳出去，但 `data/state.json` 沒存回去，修好之前每次檢查都可能重複收到同樣的變化。點訊息裡的連結看 log，常見原因是有人在執行期間手動改了 `data/state.json` 造成衝突，或 `main` 分支設了保護規則（**Settings → Rules** 或 **Branches**），不讓機器人直接 push。

**Health 通知出現「讀取失敗，沿用上次的 N 項商品」或「重新讀取失敗」**：偶爾一次是暫時的網路問題；連續幾天都有，可能是 Apple 改了頁面結構，需要更新程式。

**Health 通知出現「所有分類都讀不到商品」或「讀不到整修品首頁」**：Apple 網站暫時異常，這段時間會沿用上次的資料、不會誤報下架，網站恢復後自動回到正常。連續幾天都有，可能是 Apple 改了頁面結構，需要更新程式。

**Health 通知出現「N 項商品一次全部消失」**：原本有 10 項以上商品的分類突然變成 0 項，幾乎都是 Apple 網站異常，所以先沿用上次的資料、不通知下架，網站恢復後自動回到正常。如果到 Apple 網站上看，那個分類真的已經清空或被拿掉，就刪掉 `data/state.json` 再手動執行一次，重新建立基準資料。

**Health 通知出現「商品資料不完整」**：Apple 頁面上有商品暫時缺價格之類的資料。原本就在追蹤的會沿用上次的資料，不會誤報下架；新商品等資料補齊後才會通知。

**Health 通知出現「可能不是商品分類，已略過」**：Apple 在整修品首頁放了不是商品分類的連結，不影響其他分類的檢查，可以忽略。

**手動執行後一直沒收到「✅ 已啟動」，Health 通知寫「這次先不建立」**：第一次建立基準資料時有分類讀不到，或完全沒有讀到商品，下次檢查會自動再試。

---

運作細節、安全性說明、本機測試：見 [docs/development.md](docs/development.md)。

授權條款：[MIT](LICENSE)，可以自由使用、修改和散布。
