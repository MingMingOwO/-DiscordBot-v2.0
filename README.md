# Discord Bot 網站管理控制中心 v2.0

> **前端網頁技術實務 · 期末專題**  
> 參考 **MEE6 Dashboard** 概念，整合 `FastAPI`、`Bootstrap 5`、`Chart.js`、`discord.py 2.x`、`Google Gemini API` 與 `SQLite (WAL)`，打造一套**視覺化網頁管理後台 × 全功能 AI Discord 機器人**的雙端即時連動系統。

---

## 目錄

- [專案簡介與設計方向](#專案簡介與設計方向)
- [系統架構](#系統架構)
- [核心功能總覽](#核心功能總覽)
- [資安與穩定性設計](#資安與穩定性設計)
- [專案目錄結構](#專案目錄結構)
- [環境需求與快速啟動](#環境需求與快速啟動)
- [環境變數設定（.env）](#環境變數設定env)
- [Discord Developer Portal 設定](#discord-developer-portal-設定)
- [跨電腦搬移指南](#跨電腦搬移指南)
- [Discord 斜線指令一覽](#discord-斜線指令一覽)
- [關於部署到 GitHub Pages](#關於部署到-github-pages)
- [常見問題排查（Troubleshooting）](#常見問題排查troubleshooting)
- [小組分工說明](#小組分工說明)
- [資安提醒](#資安提醒)

---

## 專案簡介與設計方向

傳統 Discord 機器人多半依賴管理員背誦指令或直接修改程式碼來調整設定，不僅門檻高，也難以追蹤群內意見回饋與客服工單。本專案旨在提供一套**免改程式碼、雙端即時同步、重啟不失憶**的管理方案：

- **Discord 原生深色 UI**：延續 Discord 桌面版深色風格（`#1e1f22` 背景、`#111214` 導覽列、`#2b2d31` 卡片、`#5865f2` 主色、`#23a559` 在線綠燈／`#da373c` 離線紅燈），降低操作切換時的認知落差。
- **RWD 響應式版面**：KPI 卡片採彈性網格（`col-6 col-md-4 col-xl-2`），表格包覆 `table-responsive`，頂部分頁列支援水平捲動，兼顧桌機與行動裝置。
- **從 v1.0 升級至 v2.0**：將早期單檔雛形重構為三層解耦架構，全面改採 SQLite 持久化儲存、新增 7 大網頁管理分頁與 Discord OAuth2 權限驗證，預設 AI 模型亦由 `gemini-2.5-flash` 更新為 `gemini-3.5-flash-lite`。

---

## 系統架構

專案採用**三層解耦架構**，網頁後台（Uvicorn ASGI）與機器人（`discord.py` 事件迴圈）為兩個獨立 Python 行程，透過共用 `db.py` 讀寫同一份啟用 **WAL 模式**的 `bot_data.db`，無需額外架設 Redis 或訊息佇列。

```text
[ 瀏覽器管理後台 ]  <── HTTP / AJAX / OAuth2 ──>  [ FastAPI: web_admin.py ]
 (Bootstrap 5 + Chart.js + 原生 JS)                         │
                                              (共用 db.py / WAL 並行讀寫)
                                                            ▼
                                                   [ SQLite: bot_data.db ]
                                                 (9 張資料表 · 6 個索引 · 任務佇列)
                                                            ▲
                                              (15s 心跳 + 3s 輪詢任務佇列)
                                                            │
[ Discord 伺服器 ]  <── Gateway / UI Views ──>  [ discord.py: main.py ] <──> [ Gemini API ]
```

### 資料庫設計（9 張資料表 · 6 個索引）

啟動時會自動執行建表與欄位遷移（`PRAGMA table_info` + `ALTER TABLE`），舊版資料庫覆蓋程式後可直接沿用、免刪除資料：

| 資料表 | 用途說明 |
| :--- | :--- |
| `guild_settings` | 儲存各伺服器的歡迎／退出、Auto-Role、動態語音、AI 參數與工單設定 |
| `feedback_logs` | 意見回饋紀錄（類別、內容、處理狀態、管理員備註與時間） |
| `operation_logs` | 全系統操作稽核紀錄（整合網頁後台、Discord 指令／按鈕／表單與系統事件） |
| `tickets` | 客服工單狀態、類別、認領人員與完整對話紀錄（Transcript） |
| `temp_voice_channels` | 活躍動態語音房與房主／鎖定／隱藏狀態（重啟自動接管與清理空房） |
| `ai_chat_history` | 各頻道多輪 AI 對話記憶（結構化寫入 DB，重啟不遺失） |
| `ai_usage_logs` | AI 呼叫次數、是否含圖片、回應延遲（ms）與成功狀態統計 |
| `bot_heartbeat` | 機器人每 15 秒更新的在線心跳、伺服器數與 WebSocket 延遲 |
| `bot_tasks` | 網頁後台派發給機器人執行的非同步遠端任務佇列 |

### 主要相依套件（10 項）

`discord.py`、`google-genai`、`aiosqlite`、`python-dotenv`、`fastapi`、`uvicorn`、`python-multipart`、`jinja2`、`itsdangerous`、`aiohttp`

---

## 核心功能總覽

### 網頁管理控制中心（`web_admin.py` · 7 大分頁）

| 分頁 | 主要功能 |
| :--- | :--- |
| **總覽與統計** | 6 張 KPI 指標卡、3 張 Chart.js 4.4.1 圖表（近 7 天 AI／操作趨勢折線圖、回饋類別分布甜甜圈圖、回饋處理狀態長條圖）、最新 6 筆操作紀錄、近 5 筆任務狀態與頂部即時心跳燈號（逾 45 秒未回報轉紅燈） |
| **進入退出與歡迎** | 進入／退出各自獨立開關、頻道、邊條色票與模板（支援 `{user}` `{mention}` `{name}` `{server}` `{count}`）、Auto-Role 自動身分組、仿 Discord Embed **所見即所得即時預覽**與一鍵發送測試卡片 |
| **AI 聊天設定** | 功能開關、指定免 `@機器人` 專屬頻道、模型版本切換、**5 組一鍵個性模板**（友善全能助理、嚴謹工程助教、幽默群聊夥伴、傲嬌貓娘管家、英文對話教練）、創意溫度滑桿（`0.0`～`1.5`）、記憶輪數（`1`～`20`）、冷卻秒數（`0`～`60`）、效能統計與一鍵清除記憶 |
| **語音與遠端工具** | 動態語音母頻道／房名模板／預設人數上限、工單分類與客服身分組設定、活躍動態語音房檢視與強制關閉、遠端發送服務面板與發布自訂色票公告 Embed |
| **回饋單整理** | 類別快速統計與多條件篩選（類別／狀態／關鍵字）、Bootstrap Modal 處理狀態（`待處理` / `已審閱` / `已解決`）與填寫備註、勾選透過 Discord 私訊通知提交者、刪除與 Excel 相容 CSV 匯出 |
| **工單歸檔** | 檢視開啟中與已關閉工單、網頁遠端強制關閉並存檔、AJAX `fetch` 彈窗線上閱讀全文與下載 `.txt` 對話紀錄 |
| **操作 Log 表** | 跨端稽核紀錄表，支援來源／日期／關鍵字篩選、分頁（每頁 30 筆）、清空紀錄與 CSV 匯出 |

### 遠端任務佇列（`bot_tasks` · 7 種指令）

網頁寫入任務後，機器人每 **3 秒** 輪詢領取（每批最多 10 筆）並回寫執行結果（`done` / `failed`）：

`send_panel`（發送服務面板）、`send_announcement`（發布公告）、`test_welcome`（測試歡迎卡）、`test_goodbye`（測試退出卡）、`dm_feedback_update`（回饋更新私訊通知）、`close_vc`（強制關閉語音房）、`close_ticket`（關閉並存檔工單）

### Discord 機器人（`main.py`）

- **歡迎／退出與自動身分組**：監聽 `on_member_join` / `on_member_remove`，搭配 `SafeDict` 防止變數打錯造成程式崩潰。
- **多模態 Gemini AI 聊天**：在指定 AI 頻道發言免標註即回覆（任意頻道亦可 `@機器人` 觸發）；支援文字＋**最多 3 張圖片辨識**（單張上限 8 MB）；對話記憶以結構化 `types.Content` 組合（合併連續同角色訊息）避免角色順序錯誤；含個人冷卻防洗版與每 **1900 字**自動分段。
- **動態語音房（Join-to-Create）**：成員加入母頻道即自動開房並移動過去，同步在語音文字室發送持久化控制面板（上鎖／解鎖、隱藏／顯示、人數上限、更改房名、認領房主）；無人使用時自動刪除，重啟後自動接管並清理遺留空房。
- **客服開單與意見回饋**：持久化 `SupportPanelView` 提供類別下拉選單（一般諮詢、Bug 回報、檢舉申訴、合作洽談）、快速開單按鈕與意見回饋彈窗（Modal）；防重複開單、專員認領，關單前自動彙整最多 **500 則訊息**存檔並私訊 `.txt` 副本給開單者。

---

## 資安與穩定性設計

- **持久化 UI 與防超時**：所有按鈕與下拉選單均設定固定 `custom_id` 與 `timeout=None`，重啟時於 `setup_hook()` 重新註冊；開單按鈕與選單優先呼叫 `defer(ephemeral=True)`，避免超過 Discord 3 秒互動回應限制。
- **Discord OAuth2 與權限驗證**：使用隨機 `state` 防止 CSRF，驗證登入者具備 `owner`、`0x8`（管理者）或 `0x20`（管理伺服器）權限；所有寫入表單、API 與匯出端點皆經 `check_guild_access()` 二次檢查。未填寫 Client ID / Secret 時自動降級為本機開發模式提示。
- **注入與 XSS 防護**：Jinja2 啟用 `select_autoescape(["html", "xml"])`、前端對話紀錄採 `.textContent` 渲染、`^#[0-9a-fA-F]{6}$` 正則驗證色碼、SQL 全面參數化與 `ALLOWED_SETTING_COLS` 欄位白名單。
- **安全 CSV 匯出**：採 `utf-8-sig` 編碼解決 Excel 中文亂碼，並透過 `csv_safe()` 在 `= + - @` 等開頭字元前加上單引號以防公式注入。
- **API 快取與錯誤攔截**：Discord REST API 頻道／身分組／成員數快取 **45 秒**（附手動重整按鈕）降低限流風險；機器人端透過 `@bot.tree.error` 統一攔截斜線指令錯誤。

---

## 專案目錄結構

```text
discord_bot_dashboard/
├── db.py                # 共用 SQLite (WAL) 資料存取層與自動遷移
├── main.py              # Discord 機器人主程式（事件、多模態 AI、9 個斜線指令、排程）
├── web_admin.py         # FastAPI 網頁管理控制中心（7 大分頁、OAuth2、API 與匯出）
├── start.bat            # Windows 一鍵快速啟動腳本（選用，自動檢查 venv 與套件）
├── requirements.txt     # Python 相依套件清單（10 項）
├── .env.example         # 環境變數範本檔（複製為 .env 使用）
├── .env                 # 本機金鑰設定（已列入 .gitignore，勿上傳）
├── .gitignore           # Git 忽略清單
├── bot_data.db          # SQLite 資料庫（啟動後自動建立，已列入 .gitignore）
└── README.md            # 專案說明文件
```

---

## 環境需求與快速啟動

- **Python 版本**：建議 **Python 3.11 或 3.12**（需 3.10 以上）。
- **路徑建議**：請將專案放在一般本機目錄（例如 `C:\Projects\discord_bot_dashboard`），**避免放在 OneDrive 等雲端同步資料夾**，以免同步程序鎖住 `bot_data.db` 或造成 `venv` 套件遺失。

### 方式一：Windows 一鍵啟動（推薦）

確認資料夾內已放好 `.env` 與 `start.bat` 後，直接雙擊 **`start.bat`**：
- 自動檢查並修復損毀的 `venv`（若電腦尚未安裝 Python 會提示安裝指令）。
- 自動檢查並補齊 `requirements.txt` 內缺漏套件。
- 同時開啟「Discord Bot」與「Web Admin」兩個獨立終端機視窗，並自動於瀏覽器打開 `http://127.0.0.1:8000`。
- 欲停止運作時，關閉這兩個視窗或在視窗內按 `Ctrl + C` 即可。

### 方式二：手動建置與啟動

1. **建立並啟動虛擬環境**
   ```powershell
   python -m venv venv
   # Windows (CMD / PowerShell)：
   venv\Scripts\activate
   # macOS / Linux：
   # source venv/bin/activate
   ```

2. **安裝相依套件**
   ```powershell
   python -m pip install --upgrade pip
   python -m pip install -r requirements.txt
   ```

3. **設定 `.env`**（詳見下一節 [環境變數設定](#環境變數設定env)）

4. **開啟兩個終端機視窗同時啟動雙端**（皆須先啟動 `venv`）
   - 終端機 1（Discord 機器人）：
     ```powershell
     python main.py
     ```
   - 終端機 2（網頁管理後台）：
     ```powershell
     python web_admin.py
     ```

5. **開啟瀏覽器**前往 **`http://127.0.0.1:8000`**。機器人上線後約 15 秒內，右上角狀態燈會轉為綠燈並顯示延遲 ms。

---

## 環境變數設定（`.env`）

將 `.env.example` 複製並重新命名為 `.env`（確認不是 `.env.txt`），依需求填入以下欄位（等號前後請勿加空格或引號）：

| 變數名稱 | 必填 | 說明 |
| :--- | :---: | :--- |
| `DISCORD_TOKEN` | 是 | Discord Bot Token（於 Developer Portal → **Bot** 頁面取得，三段式字串，**勿**誤填 Public Key） |
| `GEMINI_API_KEY` | 是 | Google Gemini API 金鑰（於 [Google AI Studio](https://aistudio.google.com/apikey) 建立） |
| `GEMINI_MODEL` | 否 | 預設 AI 模型名稱（預設為 `gemini-3.5-flash-lite`） |
| `DISCORD_CLIENT_ID` | 否 | Discord OAuth2 Client ID（填入後自動啟用後台登入保護） |
| `DISCORD_CLIENT_SECRET` | 否 | Discord OAuth2 Client Secret（留空則以本機免登入模式啟動） |
| `DISCORD_REDIRECT_URI` | 否 | 預設 `http://127.0.0.1:8000/auth/callback` |
| `SESSION_SECRET` | 否 | Session 加密用固定隨機字串，避免重啟即登出；可用 `python -c "import secrets; print(secrets.token_hex(32))"` 產生 |

---

## Discord Developer Portal 設定

1. **開啟 Privileged Gateway Intents**：進入 [Discord Developer Portal](https://discord.com/developers/applications) → 你的應用程式 → **Bot**，開啟以下三項並儲存：
   - `PRESENCE INTENT`
   - `SERVER MEMBERS INTENT`
   - `MESSAGE CONTENT INTENT`
2. **邀請機器人與調整權限**：至 **OAuth2 → URL Generator** 勾選 `bot`、`applications.commands` 與 `Administrator`。若已進群，可至「伺服器設定 → 身分組」開啟機器人身分組的**管理者**權限，並將其拖曳至一般成員身分組上方，以確保建立語音房、移動成員與私密開單皆正常運作。
3. **啟用網頁後台 OAuth2 登入（選填）**：至 **OAuth2 → Redirects** 新增 `http://127.0.0.1:8000/auth/callback` 並按 **Save Changes**，再將 Client ID / Secret 補入 `.env` 後重啟 `web_admin.py`。

---

## 跨電腦搬移指南

換到新電腦執行時，**不必**重新邀請機器人或修改 Developer Portal 設定：

1. **先關閉舊電腦**上的 `main.py` 與 `web_admin.py`（同一組 `DISCORD_TOKEN` 勿同時在兩台電腦啟動，否則會重複回覆）。
2. **複製必要檔案**：`db.py`、`main.py`、`web_admin.py`、`requirements.txt`、`start.bat`、`.env`（若要保留歷史設定、回饋與工單紀錄，請連同 `bot_data.db` 與可能存在的 `-wal` / `-shm` 一併複製）。
3. **切勿複製 `venv/` 與 `__pycache__/`**：虛擬環境內寫死了舊電腦路徑，搬過去必定失敗。
4. 在新電腦安裝 Python 3.12（Windows 可執行 `winget install -e --id Python.Python.3.12`，並確認關閉 Microsoft Store 應用程式執行別名），接著執行 `start.bat` 或手動重建 `venv` 與安裝套件即可。

---

## Discord 斜線指令一覽

| 指令名稱 | 權限需求 | 功能說明 |
| :--- | :--- | :--- |
| `/setup_welcome <channel>` | 管理員 | 設定新成員進入的歡迎訊息頻道 |
| `/setup_goodbye <channel>` | 管理員 | 設定成員離開的再見訊息頻道 |
| `/setup_voice_hub <channel>` | 管理員 | 設定動態建立語音房的母頻道 |
| `/setup_ai_channel <channel>` | 管理員 | 設定專屬 AI 聊天母頻道（免 `@機器人` 自動回覆、支援圖片） |
| `/ai_persona <prompt>` | 管理員 | 快速修改 AI 系統提示詞（人設） |
| `/ai_clear` | 管理訊息 | 清除目前頻道的 AI 對話記憶 |
| `/send_panel` | 管理員 | 在目前頻道發送開單類別選單與意見回饋表單互動面板 |
| `/vc_limit <0~99>` | 房主／管理頻道 | 調整目前所在動態語音房的人數上限（`0` 為無限制） |
| `/bot_status` | 所有成員 | 查看機器人延遲（Ping）、AI 模型與各模組統計數據 |

---

## 關於部署到 GitHub Pages

本專案**無法直接部署在 GitHub Pages 上**，原因如下：
- GitHub Pages 僅支援靜態網頁（HTML/CSS/JS），無法運行 `FastAPI` 後端與 `Jinja2` 模板渲染。
- `web_admin.py` 須與 `main.py` 共用同一個 `bot_data.db` 檔案，且 `DISCORD_TOKEN`、`GEMINI_API_KEY`、`DISCORD_CLIENT_SECRET` 等金鑰絕不能暴露於前端。

**可行替代方式**：
- **課堂 DEMO／臨時展示**：本機執行並搭配 Cloudflare Quick Tunnel 將本機 `8000` 埠轉發為 HTTPS 網址（須同步更新 OAuth2 Redirect URI）。
- **24 小時雲端運作**：程式碼推上 GitHub（排除 `.env` 與 `bot_data.db`），改用支援容器與持久 Volume 的平台（如 Railway 或 Fly.io），於同一容器內啟動雙行程共用 SQLite Volume。
- **作品集展示**：另外製作純靜態 HTML 介紹頁放上 GitHub Pages，搭配截圖或展示影片。

---

## 常見問題排查（Troubleshooting）

- **`Python was not found ... Microsoft Store`**：代表新電腦尚未安裝 Python，或被 Windows 執行別名攔截。請先安裝 Python 3.12（勾選 `Add python.exe to PATH` 或用 `winget install -e --id Python.Python.3.12`），若仍跳出商店提示，至 **設定 → 應用程式 → 進階應用程式設定 → 應用程式執行別名** 關閉 `python.exe` 與 `python3.exe