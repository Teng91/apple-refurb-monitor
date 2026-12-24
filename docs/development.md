# 給開發者

只是要使用的話不用看這份文件，回到 [README](../README.md)。

## 運作流程

```mermaid
flowchart LR
  gas["Google Apps Script<br/>每 30 分鐘・每天 00:00"] -->|workflow_dispatch| gha["GitHub Actions<br/>monitor.yml"]
  gha --> py["apple_refurb_monitor.py<br/>讀取各分類頁面"]
  py --> cmp{"和 data/state.json<br/>比對"}
  cmp -->|有變化| tg["Telegram 通知"]
  cmp -->|資料有任何不同| save["機器人 commit<br/>新的 state.json"]
  py -->|健康檢查那一次| health["💚 Health 通知"]
```

1. Apps Script 每 30 分鐘呼叫 GitHub 的 `workflow_dispatch`，啟動 `monitor.yml`。
2. `apple_refurb_monitor.py` 先讀整修品首頁找出所有分類（再加上上次快照裡出現過的分類），然後讀取各分類頁面裡的商品資料（`REFURB_GRID_BOOTSTRAP`）。全部商品都追蹤，沒有篩選。
3. 和上一次存下來的 `data/state.json` 比對：有上架、下架或價格變化才傳 Telegram，並由 GitHub Actions 機器人把新的快照 commit 回 repository。只有分類、名稱或網址不同時，會更新快照但不通知；完全相同就什麼都不做。
4. 每天台北時間 00:00 左右，Apps Script 另外觸發一次「健康檢查」：一樣完整檢查一次商品，檢查完先傳一則 Health 通知，有變化的話接著照常通知。

不用 GitHub 原生的 `schedule`：它常常延遲好幾個小時、尖峰時段甚至會整次跳過；Apps Script 的觸發器準時得多（誤差約 15 分鐘內，但不保證固定在哪一分鐘）。兩種同時用會重複觸發。

## Apple 網站出問題時

Apple 那邊的任何問題都不會讓執行失敗，其他分類照常檢查、照常通知：

| 狀況 | 怎麼處理 |
|---|---|
| 整修品首頁讀不到，或找不到分類連結 | 改用預設分類（`mac,ipad,homepod,appletv,accessories`）加上上次快照裡的分類 |
| 首頁暫時少了某個分類的連結 | 上次快照裡有商品的分類一定會再檢查，不會誤報下架 |
| Apple 拿掉了這個分類的頁面（404） | 當作 0 項，不算問題，裡面的商品通知一次「已下架」，之後不再檢查。上次還有商品的話，會先照下面「上次有的商品不見了」的方式確認 |
| 讀取失敗（網路逾時、Apple 改了頁面結構等） | 沿用上次的商品，不會誤報下架或上架。網路錯誤會先重試 3 次 |
| 少數商品資料不完整（例如缺價格） | 上次有的商品（用 SKU 比對）沿用上次的資料，不會誤報下架；新商品先略過，資料補齊後才通知。整頁的商品都無法解析才當作讀取失敗 |
| 首頁連到沒有商品資料的頁面，而且不是預設分類、上次也沒有商品 | 視為說明頁之類的非分類連結，略過；不會擋住第一次建立基準資料。確定不是分類的話，可以加進 `NON_CATEGORY_PAGES` |
| 同一個商品出現在兩個分類（例如 homepod 和 accessories） | 用 SKU 判斷是同一項，只通知一次；記在首頁上排比較前面的分類。某個分類讀取失敗時，這次有讀到的價格優先於上次的資料 |
| 上次有的商品不見了（少一項，或整個分類變成 0 項） | Apple 的伺服器資料有時不一致，幾秒內可能有的列出、有的沒列出。隔 20 秒重新讀取該分類，最多兩次，每次都沒有才算下架；所以有商品下架的那次執行會多花約 40 秒。重新讀取失敗的話，已經讀到的新商品和價格照常通知，不見的商品留到下次再確認 |
| 原本有 10 項以上商品的分類突然變成 0 項（空白頁或 404），重新讀取兩次都一樣 | 視為 Apple 異常：沿用上次的商品並警告，其他分類照常更新。下一列的保護要「所有」分類都是 0 項才會啟動，但商品幾乎都在 mac，只有 mac 變空時擋不住。真的清空的話，要刪掉 `data/state.json` 重建基準；門檻是 `SUDDENLY_EMPTY_MIN_PRODUCTS`，過去單次最多只少 7 項 |
| 所有分類都讀不到商品（整個網站掛掉、全部 404 或全部 0 項） | 視為 Apple 暫時異常：沿用上次的快照、不通知變化，不會把全部商品誤報成下架 |

這些狀況不會每次檢查都傳 Telegram：GitHub Actions 的執行仍是綠色 ✅，但會有黃色警告；午夜那次檢查時問題還在的話，Health 通知裡會用 ⚠️ 列出來。

第一次建立基準資料時有分類讀取失敗，或所有分類都沒有商品，這次不建立基準（同樣不報錯，只記警告），下次執行再試；否則下一次會把那個分類的商品全部誤報為新上架。

分類頁的網址會加上每次不同的 `?t=` 參數，因為 Apple 的 CDN 對同一個網址會快取 2 分鐘，不加的話重新讀取只會拿到同一份資料。

每個頁面最多等約 1.5 分鐘（逾時 30 秒 × 3 次）才放棄，所以 `monitor.yml` 的 `timeout-minutes` 要留給所有分類足夠的時間：被它中止的執行不會傳任何通知，只能看 log；`PYTHONUNBUFFERED` 讓 log 逐行寫出，否則中止時整份 log 會是空的。

## 通知與快照的順序

程式先寫入 `data/state.json`、再傳 Telegram，最後由 workflow commit 回 repository。

- Telegram 遇到網路錯誤、5xx、429（太頻繁）或看不懂的回應會重試；429 會照 Telegram 指定的秒數等待。4xx（Chat ID 錯、Bot 被封鎖）不重試，錯誤訊息會附上 Telegram 給的原因（例如 `chat not found`）。
- 分段訊息傳到一半失敗：整次執行失敗、快照不會 commit，下一次會把整批重傳一次。寧可重複，不會漏掉。
- Health 通知排在變化通知前面：如果排在後面又剛好傳送失敗，已經傳出的變化下一次會全部重傳。
- 兩次執行重疊時會排隊（`concurrency`），checkout 用 `ref: ${{ github.ref }}` 讀取**開始執行當下**最新的快照。預設讀的是觸發當下的 commit，排隊的那次會拿舊快照比對，重複通知而且 push 必定衝突。`queue: max` 讓多次執行都能排隊；預設只留一個，新的會取消舊的，每天一次的健康檢查可能因此被擠掉。
- 快照 push 失敗（重試 3 次，衝突時會先 `git rebase --abort`）：通知已經傳出，workflow 會再傳一則「執行失敗」並附上執行紀錄的連結，因為修好之前每次執行都可能重複通知。

## 公開 repository 的安全性

- 程式碼、`data/state.json`、commit 紀錄（包含作者 email）與 Actions 執行紀錄任何人都看得到。
- Bot Token、Chat ID 存在 GitHub Secrets，不會公開；就算出現在執行紀錄裡也會自動遮蔽。觸發用的 GitHub token 只存在 Apps Script 的指令碼屬性，不在 repository 裡。
- workflow 只接受 `workflow_dispatch`：只有對 repository 有寫入權限的人（或持有 token 的 Apps Script）能觸發。別人 fork 或開 PR 都不會執行這個 workflow，也拿不到你的 Secrets。
- Apps Script 用的 token 只給這一個 repository 的 **Actions: Read and write**，就算外洩也只能觸發或取消 workflow，改不了程式碼。
- 建議到 **Settings → Advanced Security**（舊版介面叫 Code security）開啟 Secret scanning 與 Push protection（公開 repository 免費）。

## 檔案

| 檔案 | 說明 |
|---|---|
| `apple_refurb_monitor.py` | 找出分類、讀取商品、比對、組 Telegram 訊息（只用 Python 標準函式庫）。`run()` 是主流程，通知函式和分類讀取函式都由參數傳入，測試不需要真的連網 |
| `tests/test_monitor.py` | 單元測試：解析、找分類、比對、訊息分段、商品不見時重新讀取、單一分類或商品出錯不中斷、快照讀寫、Telegram 重試與錯誤原因、Health 與錯誤通知 |
| `data/state.json` | 最新的商品快照；內容有不同時由 GitHub Actions 機器人 commit。`checked_at` 是最後一次更新快照的時間，不是最後一次檢查的時間 |
| `.github/workflows/monitor.yml` | GitHub Actions：執行檢查、把快照 commit 回來；`health_check` 參數決定要不要傳 Health 通知 |
| `.github/workflows/test.yml` | GitHub Actions：推上 `.py` 檔或開 PR 時自動跑單元測試 |
| `google_apps_script/Code.gs` | Apps Script 排程的原始碼副本：每 30 分鐘觸發一次、每天午夜觸發一次健康檢查 |
| `docs/ai-setup.md` | 給 AI 助理照著做的設定步驟 |

## 本機測試

只用 Python 標準函式庫（GitHub Actions 上是 Python 3.12），不需要安裝任何套件。

macOS / Linux / Git Bash：

```bash
python3 -m unittest discover -s tests -v
DRY_RUN=true python3 apple_refurb_monitor.py                     # 實際讀取 Apple 頁面，Telegram 訊息只印出來
DRY_RUN=true HEALTH_CHECK=true python3 apple_refurb_monitor.py   # 連 Health 通知一起看
```

Windows PowerShell：

```powershell
python -m unittest discover -s tests -v
$env:DRY_RUN = "true"; python apple_refurb_monitor.py
$env:HEALTH_CHECK = "true"; python apple_refurb_monitor.py   # 連 Health 通知一起看
Remove-Item Env:DRY_RUN, Env:HEALTH_CHECK                    # PowerShell 的環境變數會留在整個視窗，用完記得清掉
```

`DRY_RUN` 會照樣讀取 Apple、和 `data/state.json` 比對，但 Telegram 訊息只印出來，也**不會寫入** `data/state.json`，所以不會影響正式執行的比對結果。

程式讀取的環境變數：

| 環境變數 | 預設 | 說明 |
|---|---|---|
| `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID` | （無） | Telegram 傳送用；`DRY_RUN` 時不需要 |
| `STATE_FILE` | `data/state.json` | 快照檔位置 |
| `HEALTH_CHECK` | `false` | 檢查完多傳一則 Health 通知 |
| `DRY_RUN` | `false` | Telegram 訊息只印出來，不真的傳，也不寫入快照檔 |
