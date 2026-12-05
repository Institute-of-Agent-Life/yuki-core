# 給 GPT Pro 的任務指令｜基於現有進度撰寫 Yuki v4.0 任務書套件

> **給 GPT Pro 的首要閱讀指引**：本壓縮包包含截至 **2026-12-05** 的全部第一手事實現況（既有 `v3.2` 全套任務書、`yuki-core` 與 `yuki-extensions` 最新 `main` 進度與配置、上游 `YuanYeYouTao/Yuki` 自舊基線 `329ca7c` 至最新 `b4d04bf93715` 的 159 個提交差異與架構索引，以及本地磁碟膨脹實測報告）。請先解壓並核對包內原件，**以包內原件及遠端最新倉庫為準，嚴禁臆造或推倒重來**。

---

## 零、壓縮包檔案地圖（請先讀取以下核心檔案）

| 目錄／檔案 | 內容與用途 |
|---|---|
| `00-PROMPT-FOR-GPTPRO.md` | 本提示詞與最終交付要求 |
| `MANIFEST.json` / `SHA256SUMS.txt` | 本交接包全檔清單、位元組數與 SHA-256 校驗值 |
| `taskbook-v3.2/` | 既有 `v3.2` 全套四份任務書＋審計說明（延續風格、卡片 ID 體系與 `K00`–`K15` 合同） |
| `yuki-core-current/` | `Institute-of-Agent-Life/yuki-core` 最新 `main`（`c440e69af09a`，PR #156）之進度台帳、`Cargo.toml`、`deploy-core.Dockerfile`、`ci-check.py`、`ci-checks.json`、`protocol-method-index.json`、檔案樹、近期 50 提交與全部 GitHub Release 資產大小 |
| `yuki-extensions-current/` | `Institute-of-Agent-Life/yuki-extensions` 最新 `main`（`9388cc1599ff`，PR #121）之進度台帳、`catalog-verified.json`、`unit-manifests.txt`（全部插件 `Cargo.toml` 與 `connector/pyproject.toml`）、單元與測試案例清單、readiness 快照與全部 GitHub Release 資產大小 |
| `upstream-yuki-delta/` | `YuanYeYouTao/Yuki` 從 `329ca7c` 到最新 `HEAD`（`b4d04bf93715`）的 159 個提交與變更檔案清單、`docs-architecture-README.md`、`README.md`、`pyproject.toml`、`connector-pyproject.toml`、`tool-kernel.md`、遷移 `0150`–`0171` 與模組清單 |
| `diagnostics/disk-bloat-report-2026-12-05.md` | 本地兩倉合計 **287 GB** 編譯與驗證產物膨脹的實測明細、根因分析與 `K16`（3 GB 硬控）的數據依據 |

---

## 一、角色與總目標

你現在擔任 **Yuki 多語言重構專案的首席架構師與工程任務書作者**。請沿用 `taskbook-v3.2/` 的「證據先行、先寫失敗時序、提交級可審查、跨倉不可變交接、禁止憑空承諾」工程紀律，**在我目前的實作進度之上**，撰寫下一階段可執行的 **`v4.0` 任務書套件**。

---

## 二、已核實現況摘要（詳見包內對應原件）

1. **遠端上游參考版本（`https://github.com/YuanYeYouTao/Yuki`）**：
   - `v3.2` 舊基線：`329ca7c487414d2f54ddd98ff4727446ed2446cd`（2026-11-03，遷移 `0156`，Plugin API `9.0`，Client API `rev 9`，Connector `0.4.3`，含 Code Mode／Monty）。
   - **最新 HEAD（2026-12-05）**：`b4d04bf93715`（`#756`，遷移 **`0171`**，Client API **`rev 15`**，Connector **`0.10.1`**，Plugin API `9.0`），**超前 159 個提交**（見 `upstream-yuki-delta/compare-329ca7c-to-HEAD.json` 與 `docs-architecture-README.md`）。
   - **關鍵架構變動**：
     - **徹底刪除 Code Mode（Monty）**（`#573` / `#717`、遷移 `0167`）；
     - **27 工具面一次切換＋單鍵 `target`＋統一 `copy_file`**（`#576`, `#579`, `#580`, `#583`, `#600`，見 `upstream-yuki-delta/tool-kernel.md`）；
     - **普通執行連續性、私聊 Host 接納 Work 與刪除段機制**（`#577`, `#616`）；
     - **記憶分層 P1–P4 與 P2.1**（遷移 `0162`–`0166`：常駐段進 system 穩定前綴、公共／私人人物畫像 `memory_profiles`、經歷目錄 `memory_episode_indexes`、提取收緊 v8、畫像可查話題＋CJK 1/2/3 字組與候選池 IDF 詞法排序、`search_memory(fact_id)` 證據回查）；
     - **模型與 Compact 與純函數事件呈現**（遷移 `0161`, `0169`–`0171`：用途級顯式模型 fallback 鏈 `#713`、刪 `utility_structured` `#745`、額度耗盡不按限流重試 `#748`、輪中越線先走公共壓縮 P `#746`、已配對 Work 喚醒方案 D 重組至當前公共前綴 `#750`、非 ASCII 1-token 估值 `#702`、事件呈現純函數化並刪 `model_context_selections` `#756`；註：`#749` 已由 `#752` 遷移 `0170` 撤回）；
     - **看門狗主動私聊、超管放棄 failed Work、統一 SELF（不限群內＋預設關閉定時喚醒）**（遷移 `0160`, `0168`、`#664`–`#676`, `#726`, `#729`, `#734`, `#736`）；
     - **統一 Computer Use / Browser Use（含背景視窗操控）＋三檔沙箱／Compose 一鍵安裝／代理放行／整機快照回滾休眠**（`#567`, `#595`–`#607`, `#620`–`#624`, `#661`, `#719`, `#753`）；
     - **外部 Agent 委派二期併入子任務工具＋連接器 `0.4.3 → 0.10.1`**（遷移 `0159`、`#637`, `#639`, `#643`–`#662`, `#704`–`#727`, `#742`：含 `observe`/`delegate`/`takeover`、組合命令 `&&`/`||`/`;` 範圍判定、本機 ACP Agent 自動掃描如 `agy acp`）；
     - **平台與 Client API `rev 15`**（遷移 `0157`：QQ 官方 Bot、憑據單一來源熱切換、圖片全平台單獨成條發送 `#738`、私聊文件 `send_private_msg`、刪除已撤銷聊天設備 `#735`）。

2. **核心倉庫現況（`https://github.com/Institute-of-Agent-Life/yuki-core`）**：
   - `main`：`c440e69af09a`（PR #156），Rust `1.96.0`（edition `2024`），234 個 Rust 源檔，SQLite schema reader `63`。
   - **正式進度：51／58 卡完成**（`CORE-001`–`039`、`044`–`045`、`048`–`053`、`055`–`058`；`ci-checks.json` 註冊 52 卡）。
   - **已正式發布**：`handshake-preview-dd694a0db605`、`plugin-base-v1.0.0`～**`1.4.0`**（附 Rust／Python SDK `1.4.0`）。
   - **剩餘 7 張舊卡**：`CORE-040`（部分證據）、`CORE-041`、`CORE-042`、`CORE-043`、`CORE-046`、`CORE-047`、`CORE-054`。

3. **擴展倉庫現況（`https://github.com/Institute-of-Agent-Life/yuki-extensions`）**：
   - `main`：`9388cc1599ff`（PR #121）。
   - **正式進度：17／68 卡完成**（請核對 `yuki-extensions-current/implementation-progress.md` 與 `readiness-snapshots.json` 並修正台帳計數口徑）。
   - **已正式發布**：`plugin/telegram/v0.1.0`、`plugin/feishu/v0.1.0`、`plugin/memory-maintenance/v0.1.0`、`plugin/participation/v0.1.0` & `v0.2.0`、`plugin/web-fetch/v0.1.0`。
   - **已確認退出範圍**：`EXT-029`（Tavily 已改走模型原生 `web_search`）；Code Mode（`EXT-023`/`024`/`064`）因上游 `#573`/`#717` 刪除亦應正式退役。
   - **既有痛點**：見 `yuki-extensions-current/unit-manifests.txt`，13 個插件＋`yuki-setup` 全被拆成各自獨立的 Rust crate，重複編譯重型依賴且難以跟進上游。

4. **本地磁碟與編譯產物膨脹現況（見 `diagnostics/disk-bloat-report-2026-12-05.md`）**：
   - 兩倉本地合計已膨脹至 **~287 GB**（`yuki-core` 188 GB＋`yuki-extensions` 99 GB）。
   - 五大根因：無 `[profile.release]` strip/LTO 與 dev/CI `debug=0` 設定（單執行檔 32–40 MB，歷史達 65 MB）、單卡重複建置 4 套 Cargo profile 導致 `incremental/` 4–17 GiB、擴展倉 14 份獨立 Rust `target/`、每個 PR 囤積 1.2–2.9 GB 二進位與 6 MB 原始 dump、數十個永久遺留的 git worktree（35 GB＋97 GB）。

---

## 三、兩大不可妥協的核心約束

### 約束 A：大部分核心程式碼用 Rust，其餘部分依功能特性選用最適配語言
1. **Rust 核心邊界**：
   - `yuki-core` 絕大部分核心程式碼繼續使用 Rust（完整繼承已完成 51/58 卡）：SQLite 單寫入者／鎖／WAL、身份與權限 ACL、入站與 QQ（OneBot＋官方 Bot 評估）、Main／Work／排程迴圈、四模型協議＋顯式 fallback 鏈、Compact P/E 與純函數事件呈現、記憶分層資料與混合檢索、媒體句柄與隱私擦除閉包、雙向 stdio JSON-RPC 2.0 Plugin Host、Operator CLI、以及雙語言 SDK 生成。
   - 已正式發布且輕量（單壓縮包 0.4–1.5 MB）的 Rust 插件資產（`telegram`、`feishu`、`web-fetch`、`yuki-setup` 等）原則上保留不推倒重寫；並對 `participation` / `memory-maintenance` 在同步上游新功能（如記憶分層 P1–P4、統一 SELF）時評估「續留 Rust 還是拆為輕量 Python 插件」。
2. **其他模組依功能特性選用最適配語言**（透過已凍結的 Plugin Base `1.4.0+` JSON-RPC 2.0＋雙語言 SDK 解耦）：
   - **Python 3.12**：本機連接器 `connector`（升級對齊 `0.10.1`，含 Codex／Claude／ACP 自動掃描與委派範圍、本人電腦 Computer Use／Browser Use）、媒體解析與轉碼編排 `media`／`sticker`（PDF／影片／ASR／FFmpeg）、沙箱與環境編排 `env`（封裝既有 Manager／execd／gVisor／Chromium／VNC／整機快照）、重 LLM 提示詞與工作流編排的維護／訂閱／診斷／角色等插件（`memory-maintenance` 擴充、`subscription-monitor`、`trace`、`character`）。
   - **TypeScript／Web（靜態前端＋薄 API）**：`admin-web` 管理介面、`client` 與 Electron/TS `Yuki-Desktop`（Client API `rev 15`）對接與必要瀏覽器／CDP 適配層。
   - **既有原生工具直接復用（Go／C）**：`execd`、OpenCC、FFmpeg 等，不重複造輪子。
3. **強制產出「全系統語言選型與既有資產處置矩陣」**：每一模組與卡片須寫明實作語言、工程理由、IPC／協議邊界，以及對既有 Rust/Python 程式碼的處置方式（保留／合併入 Workspace／遷移／退役）。

### 約束 B：所有任務的編譯產物大小嚴格控制在 3 GB 左右（新增核心合同 `K16`）
必須將「編譯產物總大小嚴控在 3 GB 左右」寫成**可量測、可稽核、CI 自動紅燈攔截的一級硬合同 `K16`**，涵蓋：
1. **精確的 3.0 GiB 容量預算表**（硬上限 `3.0 GiB = 3,221,225,472 bytes`，警戒線 `2.5 GiB`）：
   - 拆解至每一項：`yuki-core` 單一共享 `CARGO_TARGET_DIR`（含 stripped release 執行檔）、`yuki-extensions` **單一共享 Rust Workspace `target/`**（僅容納保留的 Rust 插件，消滅 14 份獨立 `target/`）、非 Rust 語言編譯／打包產物（Python wheels／venv 建置產物、TS/Web `dist/`）、活躍打包交付物（單一滾動 `latest` 候選）與精簡化結構化 `artifacts/` 證據。
   - **誠實界定口徑**：明確寫出哪些計入 3.0 GiB 硬上限（兩倉編譯中間檔 `target/`、編譯執行檔／庫／wheel／前端 dist、打包 ZIP、CI 驗證產物與暫存快取），以及哪些外部系統級元件屬於預算外獨立控管（例如可選的 Linux gVisor／Chrome 有頭桌面 OCI 基礎映像、使用者實際資料目錄、外部模型權重），並對可選 OCI 建置層同樣制定獨立上限與自動清理規則。
2. **Rust 編譯體積硬規範**：
   - 強制於 `Cargo.toml` 落地 `[profile.release]`（`strip = "symbols"`, `lto = "thin"`, `opt-level = "s"` 或 `"z"` 視基準裁決, `codegen-units = 1` 或 `4`, `panic = "abort"` 視相容性）與 `[profile.ci]`／`[profile.dev]`（`debug = 0` 或 `"line-tables-only"`, `CARGO_INCREMENTAL=0`）。
   - 重構 `ci/check.py`：禁止每張卡重複建置 4 套編譯圖（`clippy`+`test`+`debug`+`release`）；統一單一測試建置產物複用，`--release` 僅在打包／效能基準／發布卡執行；任務完成後自動清理過期 fingerprint。
3. **零囤積（Zero-Hoarding）的 Worktree 與 Artifacts 規則**：
   - 廢除每 PR／每卡永久保留獨立 git worktree 的做法，改採單一可複用工作樹或用完即刪槽位池。
   - `artifacts/<ID>/<attempt>/` 禁止存入 30–80 MB 執行檔或 ZIP，只留 KB～低 MB 級結構化回執（`manifest.json`、assertions、SHA-256、壓縮或抽樣後的關鍵 wire）；二進位候選僅保留單一滾動 `latest` 槽位，正式發布後以 GitHub Release 託管並刪除本地重複副本。
4. **強制包含 Phase 0 存量瘦身卡與自動化 CI 門禁**：
   - 在核心倉與擴展倉各排入 Phase 0 前置治理卡：安全盤點並清理現有 287 GB 歷史膨脹至 ≤ 3 GB 穩態（保留已發布雜湊台帳與核心回執），同時完成 Cargo Workspace／Profile／CI 容量守衛改造。
   - 此後每張工作卡的 `manifest.json` 必須記錄 `build_artifacts_bytes` 分項統計，**超過 3.0 GiB 直接判 CI FAIL**。

---

## 四、要求交付的 `v4.0` 任務書套件（五份結構化 Markdown 文件）

請輸出以下五份文件（若單輪回覆受長度限制，請先完整交付「關鍵裁決總覽＋文件 1、2、5 全文＋文件 3、4 完整卡片索引與 Phase 0／核心高優先卡片」，並標註清晰的分卷續寫切點，切勿略寫或敷衍）：

1. **`Yuki-多語言重構總任務書-v4.0.md`**：進度繼承總覽、上游 `0156 → 0171` 升級摘要、語言選型憲法、`K00`–`K15` 增量修訂點、以及全新 **`K16`（3 GB 編譯產物與零囤積硬預算合同）**。
2. **`上游差異與重構裁決表-v4.0.md`**：覆蓋 `329ca7c..b4d04bf93715` 全部 159 個提交與遷移 `0157`–`0171` 的分組裁決（核心 Rust 增量／擴展與選型語言／退役刪除／延後），及對舊 v3.2 全部 126 張卡的狀態重標（DONE／RETIRED／UPDATED／REASSIGNED-LANG）。
3. **`核心倉庫-提交級任務書-v4.0.md`**：鎖定已完成 51 張卡（含 `CORE-034` 退役清理）、Phase 0 容量與建置治理卡、上游對齊增量卡、以及更新後的剩餘 7 張收尾卡（`CORE-040`–`043`, `046`–`047`, `054`）。
4. **`擴展倉庫-提交級任務書-v4.0.md`**：鎖定已完成 17 張卡與已退役卡（Code Mode / Tavily）、Phase 0 單一 Rust Workspace＋多語言範本＋清理 97 GB 治理卡、以及逐卡標明「實作語言」的剩餘與新增增量卡（涵蓋 Connector `0.10.1`、Computer/Browser Use、外部 Agent 委派二期、三檔沙箱與快照、Client API `rev 15`、記憶分層維護等）。
5. **`跨倉庫依賴、語言選型與3GB產物預算矩陣-v4.0.md`**：全系統語言選型總表、3.0 GiB 逐項配額與 CI 門禁公式、從目前進度出發的剩餘拓撲波次圖、以及更新後的 E2E 與向後相容矩陣。

---

## 五、寫作與核實紀律
- 每張新卡／更新卡固定欄位：`卡號與標題`、`所屬倉庫與語言`、`前置依賴（僅列未完成先決）`、`變更面`、`先設失敗驗收（K00）`、`實作與提交邊界`、`編譯產物預算與清理檢查（K16）`、`重現命令`、`具名輕量產物`、`遷移／相容／回退`。
- 嚴格區分「包內已核實事實」「上游現行源碼合同」「v4.0 新增規劃」「待實測項目」，絕不臆造未核實的檔名、SHA 或效能數字；若某個上游細節不在本壓縮包內且無法直接查閱遠端倉庫，請明標 `[待從上游源碼核實]`。
- 開頭請先給一張簡潔的 **「v3.2 → v4.0 關鍵裁決一覽表」**（包含：退役清單、語言轉向清單、3.0 GiB 配額分配表），再展開正文。
