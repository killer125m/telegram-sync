# Telegram 雙向同步（tg_sync）

把電腦的一個資料夾跟 Telegram 私人頻道「MUSE同步」互相同步：
資料夾丟檔案進去自動上傳頻道，頻道有新檔自動下載回資料夾。
空間近乎無限，單檔上限 2GB。

自己寫的程式（Python + Telethon），不是 Teldrive 等第三方專案，
檔案存在你自己的 Telegram 帳號私人頻道裡。

## 下載

到 GitHub Releases 的 **Latest build** 下載 `telegram-sync.exe`，
放到一個專屬資料夾（例如 `D:\tg-sync\`），雙擊執行，不用安裝。

> ⚠️ exe 所在資料夾之後會產生 `config.json`（含 api_hash）和
> `tg_sync.session`（等同 Telegram 帳號鑰匙）。
> **不要把這個資料夾分享、壓縮傳給任何人，也不要放進同步資料夾裡。**

## 第一次設定（只做一次）

1. 雙擊 `telegram-sync.exe`。
2. 輸入 **api_id** 和 **api_hash**：
   在 [my.telegram.org](https://my.telegram.org) → API development tools，
   就是之前建 `muse-intake` app 那頁顯示的值。api_hash 輸入時不顯示。
3. 同步資料夾路徑：直接按 Enter 用預設（exe 同目錄的 `sync\`），
   或輸入自己想要的路徑。
4. 輸入手機號（含國碼，例如 +8869xxxxxxxx），
   再輸入 Telegram App 收到的登入碼。
5. 若帳號開了兩步驟驗證，再輸入兩步驟密碼（不顯示、不存檔）。
6. 程式自動建立私人頻道「MUSE同步」並開始同步。
   之後雙擊 exe 就直接同步，不用再登入。

## 同步規則

- 每 30 秒掃一次（可在 `config.json` 改 `interval_seconds`）。
- 本機新檔／改檔（用 sha256 比對內容）→ 上傳頻道。
- 頻道新檔 → 下載回資料夾對應路徑；子資料夾會一起建立。
  用手機手動傳進「MUSE同步」頻道的檔案也會下載回電腦。
- **刪除不跟著刪**：電腦刪掉檔案，頻道那份保留；
  頻道刪掉訊息，電腦那份保留。防誤刪整包。
  想真的清掉，兩邊分別手動刪。
- **衝突**：同一檔案電腦和頻道都改過 → 頻道版下載成
  「檔名 (衝突 日期).副檔名」副本，不覆蓋電腦版；
  電腦版照常上傳。兩份都在，自己決定留哪份。
- 跳過暫存檔：`*.tmp`、`~$*`、`*.part`、`desktop.ini`、`Thumbs.db`。
- **單檔超過 2GB 跳過並警告**（Telegram 免費帳號上限，v1 不切片）。
- 斷線自動重連；按 Ctrl+C 乾淨結束。

## 進階用法（命令列）

```
telegram-sync.exe --once     跑一輪同步就結束
telegram-sync.exe --status   看索引裡有哪些檔案
telegram-sync.exe --setup    重新跑第一次設定
```

## 手機空間

檔案本體在 Telegram 雲端，電腦同步上傳不會自動塞進手機。
手機只要關掉自動下載就不吃空間：
Telegram「設定 → 資料與儲存空間 → 自動下載媒體」，
Wi-Fi 與行動數據都關閉「影片、檔案」；
「儲存空間使用量」可設保留媒體 3 天與最大快取上限。
同步頻道建議封存＋靜音，不要在手機點開大檔預覽。

## 注意

- 這是同步不是備份的唯一一份：重要檔案請另有備份。
- 不要同時在兩台電腦跑同一個同步資料夾改同一檔案，容易衝突
  （衝突副本機制會保住兩份，但要手動整理）。
- `config.json`、`tg_sync.session`、`sync_index.db` 不要刪、
  不要分享；刪了 session 下次要重新登入。
