# YTDL Telegram Bot

把 YouTube（以及其他 yt-dlp 支援網站）的影片、音樂、播放清單，直接傳到 Telegram 的自架 Bot。

你只要把網址貼給 Bot；它會下載、依 Telegram 限制切檔、上傳，最後清掉暫存檔。也能訂閱頻道，在有新影片或直播時自動處理。

> [!IMPORTANT]
> 這是私人下載工具。請只下載你有權觀看、保存或分享的內容，並遵守來源平台與 Telegram 的規範。

## 先看這裡：最短上手流程

1. 到 [@BotFather](https://t.me/BotFather) 建立 Bot，取得 `BOT_TOKEN`。
2. 到 [my.telegram.org](https://my.telegram.org/) 的 **API development tools** 建立 application，取得 `TELEGRAM_API_ID` 與 `TELEGRAM_API_HASH`。
3. 選擇其中一條設定路線：

   - **路線 A（推薦）— 設定精靈**：執行 `./setup.sh`，依序回答 WARP／Cookie 選項並輸入 Telegram 憑證。
   - **路線 B — 手動設定**：複製 `.env.example` 成 `.env`，自行填入 Telegram 憑證與選用設定。

   兩條路線的完整操作都在下方「第一次安裝」說明。

4. 建置並啟動：

   ```bash
   docker build -t ghcr.io/treehd/ytdl:latest .
   docker-compose up -d --build --force-recreate
   docker-compose logs -f ytdl-bot
   ```

5. 在 Telegram 對 Bot 輸入 `/start`，或直接貼一個影片網址。

如果日誌最後出現 `Bot is running...`，就完成了。按 `Ctrl+C` 只會停止看日誌，不會停止容器。

## 它是怎麼運作的？

```mermaid
flowchart LR
    U[你在 Telegram 貼網址或輸入指令] --> H[handlers.py<br/>檢查權限、建立一則狀態訊息]
    H --> Q[下載佇列<br/>request_queue / playlist_queue]
    Q --> P[queue_processor.py<br/>依序下載、切檔、清理]
    P --> D[downloader.py<br/>yt-dlp + Cookie + Proxy]
    D --> S[(來源網站)]
    D --> F[downloads/<br/>暫存媒體檔]
    F --> UP[uploader.py<br/>裁縮圖、切檔、上傳]
    UP --> T[Telegram]
    T --> U

    M[subscription.py<br/>定期檢查訂閱頻道] --> H
    D -.遇到 geo 限制就換下一個 proxy.-> W[PROXY_LIST]
    W -.可選.-> WP[warp-proxy]
```

用白話說：

1. Bot 先回覆一則進度訊息，例如「正在分析網址」。
2. 任務排進佇列，避免多個大檔同時塞滿記憶體和硬碟。
3. yt-dlp 下載媒體；必要時會使用 Cookie 或依序換 proxy。
4. 檔案過大時，FFmpeg 會先切成 Telegram 能接受的大小。
5. Bot 上傳完成後刪除暫存檔，只保留訂閱資料庫與你放的 Cookie。

### 一般影片、播放清單與直播的差異

| 類型 | Bot 會做什麼 |
|---|---|
| 一般影片／音樂 | 排進一般佇列，下載後上傳。 |
| 播放清單 | 排進播放清單佇列，逐部下載，避免大量檔案同時佔空間。 |
| 訂閱新影片 | 依 `SUBSCRIPTION_CHECK_INTERVAL`（預設 300 秒）檢查頻道，有新片就自動排入佇列。 |
| 訂閱直播 | YouTube 開台時由 Streamlink 即時錄影。若直播可以回溯，yt-dlp 同步下載影像與音訊，FFmpeg 合流後切成約一分鐘的分段。已關閉的分段通過 ffprobe 驗證並持續穩定十分鐘後，Bot 才停止即時備份，並保留已錄好的檔案直到主檔通過驗證並上傳。Twitch 使用 Streamlink 即時錄影。 |

直播錄影遇到 Proxy／WARP 中斷時不會直接判定下播。Bot 會輪替所有設定的代理、以退避方式重試，並透過 YouTube metadata 連續兩次確認同一支影片已不在直播，才會上傳為 `(End)`。預設 30 分鐘內仍無法恢復時，會上傳已錄到的片段並標記 `(Proxy interrupted)`，保留狀態訊息說明直播結束尚未確認。

ffprobe 會檢查影音封包、時間戳記及兩軌涵蓋的時段，並在上傳前再檢查 MP4。狀態訊息會顯示實際解析度、音訊編碼與平均位元率。從頭錄製遇到代理故障時，Bot 依序嘗試下一個代理；若已經錄到部分內容，必須對上最後一個已驗證分段的影音封包才能接續。無法銜接時保留已有分段，並使用即時錄影。

確認同一場 YouTube 直播結束後，Bot 會檢查當下可下載的公開回放。從頭錄製不完整時會嘗試下載完整回放；若已成功交付完整封存，只有片長更長、解析度更高或同解析度位元率更高時才採用回放。公開回放也須通過影音、影片 ID 和片長驗證。尚在處理、未公開或無法驗證時，Bot 交付已錄好的片段。手動停止或代理逾時時，直接處理已錄好的檔案。

直播錄製流程

```mermaid
flowchart TD
    A[偵測到直播] --> B[Streamlink 即時錄影]
    A --> C{YouTube 可回溯？}
    C -->|可回溯| D[yt-dlp 同步下載影音]
    D --> E[FFmpeg 切段並以 ffprobe 驗證]
    E -->|持續通過十分鐘| F[停止即時備份並保留已錄檔案]
    E -->|中斷| B
    C -->|無法回溯| B
    B --> G[封裝並交付即時錄影]
    F --> H[驗證並交付從頭錄製檔案]
    G --> I[YouTube 確認下播後檢查公開回放]
    H --> I
```

封裝或 Telegram 上傳失敗會更新同一則狀態訊息；Telegram 暫時性錯誤會保留分段並排程重試。舊的 Twitch 純數字訂閱無法還原頻道名稱，`/subscriptions` 會列出無效項目；用 `/unsubscribe <舊數字ID>` 移除後，以 Twitch 頻道網址重新訂閱。

## 需要準備什麼？

- 一台可執行 Docker Compose 的 Linux、NAS、VPS 或電腦。
- Docker Engine 與 Docker Compose。
- 一個 Telegram Bot token。
- 若要使用內建 Local Bot API（建議）：Telegram API ID 與 API Hash。
- 建議預留足夠磁碟空間；影片會先下載到硬碟，再上傳到 Telegram。

先確認 Docker 可用：

```bash
docker --version
docker-compose --version
```

## 第一次安裝：照著做就好

### 1. 取得程式碼

```bash
git clone <你的-repository-url> YTDL
cd YTDL
```

如果你已經有這個資料夾，直接進入即可：

```bash
cd /mnt/HDD/YTDL
```

### 2. 建立 Telegram Bot

1. 打開 [@BotFather](https://t.me/BotFather)。
2. 輸入 `/newbot`，照指示設定名稱與 username。
3. 複製 BotFather 給你的 token。
4. 不要把 token 貼到公開聊天室、README、Git commit 或截圖。

### 3. 取得 Telegram API ID 與 API Hash

1. 開啟 [my.telegram.org](https://my.telegram.org/) 並用你的 Telegram 帳號登入。
2. 點選 **API development tools**。
3. 建立 application。
4. 複製 `api_id` 與 `api_hash`。

這兩個值供本專案的 Local Bot API Server 使用，讓 Bot 能處理接近 2GB 的檔案。

### 4. 設定 `.env`（二選一）

請只選擇以下其中一條路線執行。

#### 路線 A（推薦）：使用設定精靈

```bash
chmod +x setup.sh
./setup.sh
```

設定精靈會自動產生 `.env`，並將檔案權限設為 `600`。如果原本已有 `.env`，會先建立帶時間戳的備份再重建。

精靈中的三個 Telegram 欄位來源如下：

- `BOT_TOKEN`：開啟 [@BotFather](https://t.me/BotFather)，輸入 `/newbot`，依指示建立 Bot 後複製 token。不要把 token 貼到公開聊天室、README、Git commit 或截圖。
- `TELEGRAM_API_ID` 與 `TELEGRAM_API_HASH`：登入 [my.telegram.org](https://my.telegram.org/)，進入 **API development tools**，建立 application 後複製 `api_id` 與 `api_hash`。
- Cloudflare WARP：選擇使用時，精靈會設定內建 `warp-proxy` 的 proxy；不使用時會將 `PROXY_LIST` 留空。
- Cookie：選擇使用時，請先從瀏覽器匯出 yt-dlp 支援的 Netscape 格式 `cookies.txt`，再放到 `data/cookies.txt`：

  ```bash
  cp /你的/cookies.txt data/cookies.txt
  chmod 600 data/cookies.txt
  ```

`TELEGRAM_API_ID` 與 `TELEGRAM_API_HASH` 是 Local Telegram Bot API Server 使用的資料，搭配本專案預設的 `API_URL` 可支援接近 2GB 的檔案。

#### 路線 B：手動設定 `.env`

不想使用設定精靈時，依下列步驟手動建立配置。

```bash
cp .env.example .env
chmod 600 .env
```

用任何文字編輯器打開 `.env`：

```env
# 必填：BOT_TOKEN 從 @BotFather 的 /newbot 取得
BOT_TOKEN=123456789:AAExampleReplaceThisWithYourRealToken

# Local Telegram Bot API 必填：從 my.telegram.org → API development tools 取得
API_URL=http://host.docker.internal:8081/bot
TELEGRAM_API_ID=12345678
TELEGRAM_API_HASH=請貼上_api_hash

# 建議：只讓自己或指定群組使用。留空代表任何人都能用。
ALLOWED_CHAT_IDS=123456789

# 內建 WARP proxy；不需要 proxy 可把 PROXY_LIST 留空。
PROXY_LIST=socks5://warpuser:warppass@warp-proxy:1080

# 暫存下載檔預估可使用的硬碟上限（GB）。0 表示不檢查。
MAX_DISK_GB=10
```

手動設定時的選用項目：

- 不使用 Cloudflare WARP：將 `PROXY_LIST` 改為空值：`PROXY_LIST=`。
- 使用 Cookie：從瀏覽器匯出 yt-dlp 支援的 Netscape 格式 `cookies.txt`，並放到 `data/cookies.txt`：

  ```bash
  mkdir -p data
  cp /你的/cookies.txt data/cookies.txt
  chmod 600 data/cookies.txt
  ```

- `ALLOWED_CHAT_IDS` 留空時，任何人都能使用 Bot；建議填入自己的 chat ID。可使用可信的查詢 Bot 取得自己的 ID，群組 ID 通常是負數。多個 ID 以逗號分隔：

```env
ALLOWED_CHAT_IDS=123456789,-1001234567890
```

### 5. 建置並啟動

這份 `docker-compose.yml` 使用已命名的 image `ghcr.io/treehd/ytdl:latest`。因此你**有修改本機 Python 程式碼時**，必須先執行第一行，否則 Docker 可能仍跑舊 image。

```bash
docker build -t ghcr.io/treehd/ytdl:latest .
docker-compose up -d --build --force-recreate
docker-compose ps
docker-compose logs -f ytdl-bot
```

確認服務應包含：

| 容器 | 用途 |
|---|---|
| `ytdl-bot` | 接收 Telegram 指令、下載、上傳。 |
| `telegram-bot-api` | 本機 Telegram Bot API，支援大檔上傳。 |
| `warp-proxy` | 可選的 Cloudflare WARP proxy。 |
| `autoheal` | 偵測到 Local Bot API 不健康時自動重啟它。 |

### 6. 設定 BotFather 的指令選單

在 [@BotFather](https://t.me/BotFather) 輸入 `/setcommands`，選擇你的 Bot 後，把下面整段直接貼上。**每行開頭不要加 `/`**：

```text
start - 使用說明
help - 顯示使用說明
download - 下載影片（預設 1080p）
1080 - 下載 1080p 影片
720 - 下載 720p 影片
480 - 下載 480p 影片
360 - 下載 360p 影片
240 - 下載 240p 影片
music - 下載 M4A 音訊
mp3 - 下載 MP3 音訊
playlist - 下載播放清單
settings - 設定預設格式與解析度
subscribe - 訂閱頻道新影片
sublive - 訂閱頻道直播
unsubscribe - 取消新影片訂閱
unsublive - 取消直播訂閱
subscriptions - 查看所有訂閱
upgrade - 更新 yt-dlp
```

`/subvideo`、`/unsubvideo`、`/subs` 也仍可使用；它們是相容用別名，因此不放進指令選單。

## 日常怎麼用？

### 最簡單：直接貼網址

直接傳送網址給 Bot，會依 `/settings` 的設定下載。預設是 1080p 影片。

```text
https://www.youtube.com/watch?v=example
```

### 指令速查表

| 指令 | 怎麼用 | 結果 |
|---|---|---|
| `/download <網址>` | `/download https://…` | 用 1080p 下載影片。 |
| `/1080`、`/720`、`/480`、`/360`、`/240` | `/720 https://…` | 指定影片最高解析度。 |
| `/music <網址>` | `/music https://…` | 下載 M4A 音訊。 |
| `/mp3 <網址>` | `/mp3 https://…` | 下載 MP3 音訊。 |
| `/playlist <網址> [畫質]` | `/playlist https://… 720` | 逐部下載播放清單。 |
| `/settings` | `/settings` | 按按鈕設定直接貼網址時的預設格式與畫質。 |
| `/subscribe <頻道網址> [畫質]` | `/subscribe https://youtube.com/@example 1080` | 訂閱新影片；Twitch 頻道會自動改為訂閱開台。 |
| `/sublive <頻道網址> [畫質]` | `/sublive https://youtube.com/@example 720` | 訂閱直播並自動錄製。 |
| `/unsubscribe <頻道網址>` | `/unsubscribe https://youtube.com/@example` | 取消新影片訂閱。 |
| `/unsublive <頻道網址>` | `/unsublive https://youtube.com/@example` | 取消直播訂閱。 |
| `/subscriptions` | `/subscriptions` | 列出目前所有訂閱。 |
| `/upgrade` | `/upgrade` | 手動更新 yt-dlp nightly；有下載任務時會拒絕執行。 |

Twitch 頻道離線時也可以直接用 `/subscribe https://www.twitch.tv/<channel>` 建立訂閱；Bot 依 `SUBSCRIPTION_CHECK_INTERVAL` 輪詢，偵測到開台後才開始錄製與上傳。

直播進度訊息會有兩個按鈕：

- **Stop & Upload**：停止兩條錄製線，將目前收到的片段上傳。
- **Cancel**：取消錄製並清掉未完成的暫存資料。

## 設定說明

`.env.example` 是完整範本。下表是最常會調整的項目。

| 變數 | 要不要填 | 預設／範例 | 用途 |
|---|---:|---|---|
| `BOT_TOKEN` | 必填 | `123:ABC…` | BotFather 給的 token。 |
| `TELEGRAM_API_ID` | Local Bot API 必填 | `12345678` | 從 my.telegram.org 取得。 |
| `TELEGRAM_API_HASH` | Local Bot API 必填 | `abcdef…` | 從 my.telegram.org 取得。 |
| `API_URL` | 建議保持範例值 | `http://host.docker.internal:8081/bot` | 指向本機 Telegram Bot API。若改為官方 API，檔案上傳限制會降到約 49MB。 |
| `ALLOWED_CHAT_IDS` | 強烈建議 | `123456789,-100…` | 白名單；留空代表所有人都能使用。 |
| `PROXY` | 選填 | `socks5://host:1080` | 單一 proxy，優先使用。 |
| `PROXY_LIST` | 選填 | `proxy1,proxy2` | 以逗號分隔的 proxy 清單；geo 限制會直接嘗試下一個。 |
| `WARP_USERNAME` / `WARP_PASSWORD` | 使用內建 WARP 時 | `warpuser` / `warppass` | 必須和 `PROXY_LIST` 中的帳密相同。 |
| `MAX_DISK_GB` | 建議填 | `10` | 一般下載前的暫存空間預估上限；`0` 為不檢查。 |
| `SUBSCRIPTION_CHECK_INTERVAL` | 選填 | `300` | 訂閱頻道輪詢秒數。`300` 是 5 分鐘。 |
| `YTDLP_AUTO_UPDATE` | 選填 | `true` | 容器啟動時更新 yt-dlp nightly。 |
| `YTDLP_DAILY_UPDATE` | 選填 | `true` | 每天自動更新 yt-dlp。 |
| `YTDLP_UPDATE_TIME` | 選填 | `04:00` | 每日更新時間。 |
| `YTDLP_UPDATE_TIMEZONE` | 選填 | `Asia/Taipei` | 每日更新的時區。 |
| `LIVE_PROXY_RECOVERY_WINDOW_SECONDS` | 選填 | `1800` | 直播 Proxy 故障後的最大復原時間；到期會安全上傳已有片段。 |
| `LIVE_PROXY_RETRY_INITIAL_SECONDS` / `LIVE_PROXY_RETRY_MAX_SECONDS` | 選填 | `3` / `60` | 直播重連指數退避的初始與最大等待秒數。 |
| `LIVE_WARP_RESTART_COOLDOWN_SECONDS` | 選填 | `60` | WARP restart 的最短間隔，避免反覆重啟。 |
| `LIVE_END_CONFIRMATIONS` / `LIVE_END_CONFIRMATION_INTERVAL_SECONDS` | 選填 | `2` / `15` | 判定直播真正結束所需的成功確認次數與間隔。 |

### Proxy 與 WARP

不需要 proxy：

```env
PROXY=
PROXY_LIST=
```

使用多個 proxy：

```env
PROXY_LIST=socks5://proxy-a:1080,http://proxy-b:8080
```

使用內建 WARP：

```env
PROXY_LIST=socks5://warpuser:warppass@warp-proxy:1080
WARP_USERNAME=warpuser
WARP_PASSWORD=warppass
```

遇到明確的地區限制（geo block）時，Bot 只會換下一個 proxy，不會重建 WARP IP。bot 偵測、403、timeout 等其他可重試錯誤，在正在使用 `warp-proxy` 時才可能要求 WARP rotation。

### 透過 Telegram 更新 cookies

1. 在 `.env` 設定 `COOKIE_ADMIN_IDS=你的Telegram使用者ID`，多位管理者以逗號分隔。空白或格式錯誤會停用上傳；這與下載用的 `ALLOWED_CHAT_IDS` 分開。
2. 套用設定並重建／重建容器後，用該帳號**私訊 bot**，直接傳送 `cookie.txt` 或 `cookies.txt` 檔案。
3. 檔案須為 Netscape 格式、非空且不超過 1 MiB。格式錯誤或全部已到期時，保留原有檔案。
4. 成功後存到 `data/cookies.txt`（權限 600），後續下載自動載入，更新 cookies 不需重啟。進行中的下載使用自己的副本。

這是全 bot 共用的登入憑證，因此只允許明確指定的管理者在私訊中更新，不接受群組上傳。不要把 cookies 傳給其他人或提交到 Git。

上傳成功只代表格式與到期時間通過檢查，**不保證登入有效**：網站可能提前撤銷 cookies，或帳號沒有私人／年齡限制影片的權限。傳送目標影片網址即可實測。

錯誤訊息會區分網站明確回報 cookies 失效、登入／權限不足、地區限制、proxy 驗證與網路連線問題。明確的 cookies 撤銷或格式錯誤不會觸發 WARP 重啟；一般登入／權限提示仍會依序嘗試其他 proxy；機器人驗證、403、429 仍可嘗試其他出口，但會標示 cookies、IP 或限流皆有可能，不再統稱「所有 proxy 故障」。

使用 Local Bot API 時，`API_URL` 也會用於檔案下載。Compose 已將 Bot API 檔案目錄唯讀掛載給 bot，支援 `getFile` 回傳本機絕對路徑；外部 Local API 若啟用 local 模式，也需要在 bot 容器提供相同路徑。

### YouTube Cookie：遇到 403、bot 偵測時再加

1. 將瀏覽器中已登入 YouTube 的 Cookie 匯出成 **Netscape cookies.txt** 格式。
2. 放到專案中的 `data/cookies.txt`：

   ```text
   YTDL/
   └── data/
       └── cookies.txt
   ```

3. 重建／重啟 Bot：

   ```bash
   docker-compose up -d --build --force-recreate
   ```

Cookie 等同登入憑證，絕對不要傳給別人，也不要提交到 Git。`.gitignore` 已排除 `data/`。

## 部署、更新與維護

### 修改程式碼後部署（最重要）

```bash
cd /mnt/HDD/YTDL
docker build -t ghcr.io/treehd/ytdl:latest .
docker-compose up -d --build --force-recreate
docker-compose logs -f ytdl-bot
```

### 只更新已發布的容器 image

如果你沒有改本機程式碼、只想取得 registry 的新版本：

```bash
docker-compose pull
docker-compose up -d --force-recreate
```

### 常用維護指令

```bash
# 查看容器是否正常
docker-compose ps

# 持續看 Bot 日誌
docker-compose logs -f ytdl-bot

# 看 Local Bot API 日誌
docker-compose logs -f telegram-bot-api

# 重啟服務，不刪資料
docker-compose restart

# 停止服務，不刪資料庫或 Cookie
docker-compose down
```

### 備份什麼？

| 路徑 | 是否要備份 | 原因 |
|---|---:|---|
| `.env` | 是 | Bot token、Telegram API 資訊與設定。 |
| `data/subscriptions.db` | 是 | 所有頻道訂閱。 |
| `data/cookies.txt` | 視需要 | YouTube Cookie；請加密保存。 |
| `downloads/` | 通常不用 | 暫存下載檔，啟動時會清空。 |

> [!WARNING]
> Bot 啟動時會清空 `downloads/`。不要把唯一的一份重要檔案放在這個目錄，也不要在下載進行中任意重建容器。

## 專案結構

```text
YTDL/
├── bot.py                 # 啟動 Bot、註冊指令、啟動背景任務
├── handlers.py            # 指令、按鈕、權限與網址解析入口
├── queue_processor.py     # 下載佇列、直播錄製、切檔、清理
├── downloader.py          # yt-dlp、Cookie、proxy 與 WARP rotation 判斷
├── uploader.py            # 上傳 Telegram、縮圖裁切、檔案切割
├── subscription.py        # 頻道新片／直播監控
├── database.py            # SQLite 訂閱資料
├── config.py              # .env 設定讀取與空間檢查
├── upgrader.py            # yt-dlp nightly 更新排程
├── telegram_utils.py      # Telegram API 重試與 flood-control 處理
├── setup.sh                # 互動式建立 .env 的設定精靈
├── docker-compose.yml     # 四個容器的編排
├── Dockerfile             # ytdl-bot 本機 image 建置方式
├── .env.example           # 可複製的設定範本
├── data/                  # 訂閱資料庫與選用 Cookie（不進 Git）
└── downloads/             # 暫存下載檔（不進 Git）
```

## 常見問題

### 中文檔名、VPS 語系與 `Deleting original file`

上傳到 Telegram 時，影片與音訊的檔名會使用影片標題，檔名主體最多 70 字（不含副檔名），分段會附上 ` (Part 1)` 等編號並計入上限。中文與 emoji 保留，路徑分隔符、控制字元及常見不合法字元會替換成 `_`；完整檔名也限制在 255 UTF-8 bytes 內。一般 API 與 Local Bot API 使用相同規則，只修改上傳檔名，不重新命名磁碟上的 ID 暫存檔。

容器固定使用 Debian 的 `C.UTF-8`，並啟用 Python UTF-8 模式；入口程式會覆蓋 `.env` 或宿主傳入的語系，並檢查實際編碼。中文、其他語言與 emoji 的標題仍保留在 Telegram caption／音訊 title。無須把 VPS 改成 Big5；Big5 無法表示所有語言與 emoji。

`downloads/` 的暫存檔刻意使用影片 ID（例如 `f_78K8u7QIU.mp4`），避免長標題造成檔案系統限制。這不是中文標題遺失。yt-dlp 的 `Deleting original file ...webm (pass -k to keep)` 表示轉檔完成後刪除來源檔；程式會確認最終媒體檔存在且非空才回報成功。UTF-8 無法修復不支援 Unicode 的特殊掛載磁碟，遇到這種情況請改用 VPS 的一般 Linux 磁碟作為 `downloads/` volume。

套用更新需重新建置 image 並重建容器：

```bash
docker build -t ghcr.io/treehd/ytdl:latest .
docker-compose up -d --build --force-recreate
docker-compose logs -f ytdl-bot
```

### Bot 沒反應

```bash
docker-compose ps
docker-compose logs --tail=100 ytdl-bot
```

最常見原因：`BOT_TOKEN` 打錯、容器沒有啟動、或 `ALLOWED_CHAT_IDS` 沒有包含你的 chat ID。

### 影片只能傳約 49MB

通常代表 Bot 正在使用官方 Telegram API，而不是 Local Bot API。檢查 `.env`：

```env
API_URL=http://host.docker.internal:8081/bot
TELEGRAM_API_ID=你的值
TELEGRAM_API_HASH=你的值
```

再確認 Local Bot API 正常：

```bash
docker-compose ps telegram-bot-api
docker-compose logs --tail=100 telegram-bot-api
```

### 出現 YouTube 403、要求登入，或說你是 bot

先確認 yt-dlp 是最新版本：

```text
/upgrade
```

仍然失敗時，可由管理者私訊上傳 `cookie.txt`，或更新 `data/cookies.txt`；後續下載自動載入，不需重啟。Cookie 必須是 Netscape 格式。

### Geo block／這個地區不能看

在 `.env` 放入一個或多個適合地區的 proxy：

```env
PROXY_LIST=socks5://taiwan-proxy:1080,socks5://japan-proxy:1080
```

Bot 會依順序嘗試。Geo block 不會重啟 WARP，只會跳下一個 proxy。

### 我改了 Python，重啟後卻完全沒變

這是最常見的部署問題。`docker-compose.yml` 指定的是 image，不會自動把工作目錄裡的 Python 檔塞進容器。請重新 build 本機 image 後再重建容器：

```bash
docker build -t ghcr.io/treehd/ytdl:latest .
docker-compose up -d --build --force-recreate
```

### 硬碟快滿了

1. 先停止 Bot：`docker-compose down`
2. 查看 `downloads/` 與 Docker 使用空間：

   ```bash
   du -sh downloads data
   docker system df
   ```

3. 確認沒有仍要保留的檔案後，再手動清理 `downloads/` 的舊暫存檔。

## 測試

若要在主機上跑測試，先建立 Python 虛擬環境：

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python3 -m unittest discover -s tests
```

## 使用的開源專案

- [yt-dlp](https://github.com/yt-dlp/yt-dlp)
- [streamlink](https://github.com/streamlink/streamlink)
- [python-telegram-bot](https://github.com/python-telegram-bot/python-telegram-bot)
- [FFmpeg](https://ffmpeg.org/)
- [Telegram Bot API Server](https://github.com/tdlib/telegram-bot-api)


### Download storage retention

The bot runs download garbage collection on startup and every 5 minutes by default.
Interrupted live files and failed uploads are retained for up to 24 hours; other
inactive files are retained for 1 hour (file TTLs use modification time, retry TTLs
start at the first failed upload). Active recording/download/upload files are protected.
When disk or MAX_DISK_GB usage reaches 85%, the oldest inactive files are reclaimed first;
idle upload retries may be invalidated with a Telegram notice if more space is needed.
At 95%, new downloads are refused and active downloads/live recordings are asked to stop.
Final remuxing/uploads may still require disk space; this is best-effort protection,
not a filesystem quota. During ordinary downloads, shared ID-based filenames are
conservatively protected as a group, so cleanup may be delayed until idle.

Settings: DOWNLOAD_GC_INTERVAL_SECONDS (300), DOWNLOAD_LIVE_TTL_SECONDS (86400),
DOWNLOAD_ORPHAN_TTL_SECONDS (3600), DOWNLOAD_UPLOAD_TTL_SECONDS (86400),
DOWNLOAD_DISK_SOFT_PERCENT (85), DOWNLOAD_DISK_HARD_PERCENT (95).
MAX_DISK_GB remains an optional separate limit (0 disables the size quota).
