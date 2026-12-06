# 跨倉庫依賴、語言選型與3GB產物預算矩陣 v4.1

日期：2026-12-05。從已完成的歷史進度出發，不重啟已發布B0。**DAG只列未完成工作；BOM仍包含所需的已完成發行物。** soft_guidance、波次與新增E2E為規劃；產品實測值由指定卡產出。

## 1. 全系統語言與既有資產處置

| 模組 | 實作語言 | 工程理由／唯一owner | IPC／協議邊界 | 舊資產處置 | 主要卡 |
|---|---|---|---|---|---|
| SQLite／身份／ACL／QQ入站 | Rust | 唯一writer與授權交易不能跨語言複製 | 核心內部型別；平台以Host gateway受理 | 保留51卡投資；新官方QQ與credentials增量 | CORE-072、041 |
| Main／Work／排程／SELF | Rust | 效果、回條、根預算及有效租約在同一交易邊界 | Host受權Work／personal／participation方法 | 保留；刪段，補外部委派與watchdog | CORE-064、071、EXT-080 |
| 四模型／fallback／Compact／呈現 | Rust | 已付請求與provider continuation由原owner持有 | 模型HTTP／SDK adapter，Host輔助模型方法 | 增量；P/E/D與0171純呈現；不重放舊請求 | CORE-065、066、067 |
| Memory主資料／profile／索引／檢索 | Rust | 來源與ACL先於排序，單一truth及forget閉包 | Host維護preview/apply及受權搜尋 | 保留，新增P1/P2.1/P4、CJK詞法及v8 | CORE-068、069、070、075、076 |
| Plugin Host／Operator／雙SDK | Rust主體；Python SDK生成 | 主權限面單一schema；舊發布不可變 | 雙向stdio JSON-RPC2.0；Rust/Python SDK | 沿1.4增量，不新增MCP或第三個SDK | CORE-074、EXT-082 |
| telegram | Rust | 已有輕量正式原包與真接納證據 | gateway/媒體/控制callback，原Bot HTTP | 合併單workspace；保0.1.0，補004/停群/當期圖像 | EXT-004、062、068、072、081 |
| feishu／Lark | Rust | 已發雙tenant／原native效果不可重造 | gateway、原REST/WS及媒體方法 | 合併workspace，保0.1.0與006成果 | EXT-069、072、081 |
| web-fetch | Rust | 已發正文取件小包；HTTP緩存不需重寫 | 受權tool.call＋原handle/result page | 合併workspace；仍與模型原生web_search分工 | EXT-072、082 |
| participation | Rust | 已發真人與SELF原包、狀態精簡 | participation/qualification受權方法 | 保0.1/0.2與seed/generation；新增無群SELF | EXT-054、072、080 |
| memory-maintenance既發hygiene | Rust | 已發audit/repair/reembed，不應為提示詞變動重寫 | Host維護方法及原持料清除 | 保0.1.0；合workspace；不再拓成全部LLM工作流 | EXT-072、082 |
| memory-maintenance-workflows（規劃） | Python3.12 | Dream/Rebuild/Reflection與提示詞迭代頻繁 | Host preview/apply、輔助模型及forget | 從未發Rustalpha遷有用fixtures/journal；獨立manifest/grant；Rusthygiene不重複認領 | EXT-033、034、035、055、060、061、079 |
| connector本機程序 | Python3.12，保原實作 | 原CLI/SDK、登入、nativejournal已在原機 | server WSS wire4；Codex/Claude/ACP原協議 | 從現快照0.4.4.dev1增量到上游0.10.1，不假裝本來0.4.3 | EXT-075、070 |
| local-agent伺服器橋 | Python3.12 | 薄適配高變動native事件，無重複核心狀態 | Host RPC ↔ connector WSS；原ACK/journal | 未發Rustalpha遷Python；保事件義務與operation | EXT-011、012、013、051 |
| Computer／Browser本人設備 | Python3.12＋既有CDP/OS API | 沿原connector設備/window能力，不複製GUI驅動 | 原wire4；固定device/window/geometry | 保既有；補背景窗/monitor移除及能力如實拒絕 | EXT-014、050、076 |
| env／持久電腦編排 | Python3.12 | 重用既有Manager/execd與運行卷 | Host受權環境方法 ↔ Manager/execd原協議 | 未發Rust包裝改派Python；三檔/快照/代理不重寫內核 | EXT-020、021、022、053、077 |
| media | Python3.12＋原FFmpeg/解析器 | 解碼及ASR編排；第三方原生工具直接重用 | Host受權handle、原用途模型、解析結果 | 遷未發Rustalpha編排與真codec fixtures；不把依賴全部常駐 | EXT-030、031 |
| sticker | Python3.12 | 圖片收藏與跨平台效果是工作流；包內無獨立Rustcrate可刪 | Host原圖/媒體handle、send及forget | 新Python生產包，接既有partial證據及原收藏資料 | EXT-032、056 |
| subscription-monitor | Python3.12 | 解析feed／游標／通知的高變動邊界 | 原feed HTTP＋Host notification，非直接send | 遷未發Rustalpha；不新增每次feed都問LLM | EXT-027、059 |
| trace | Python3.12 | 診斷是有TTL投影，不是效果真源 | Host受權觀察/查詢與forget | 遷alpha；保來源/TTL，限額／不存大rawdump | EXT-037、057 |
| character | Python3.12 | SOUL／頭像與平台套用是編排 | Host設定/角色/媒體；原平台應用 | 遷alpha；身份真源留Rust，renderer改動顯式通知 | EXT-038、058 |
| client薄API與路由 | Python3.12 | HTTP/SSE/WSS膠水，Rust保領域與授權；可直接復用既有極薄axum | 既有/client/v1、/admin/v1、/agents/v1、WSS | 遷未發Rust表達層，不改URL、不設第二身份庫 | EXT-015、016、017、046、048、049、052、078 |
| admin-web | Python3.12後端＋TypeScript純靜態前端 | 管理UI不持另一份權限／模型設定 | 同Rust管理服務、原token及生成DTO | 遷未發RustUI邊界；靜態可發CDN但私資料不長留 | EXT-039、049 |
| ACP A：Yuki提供給編輯器 | Python3.12薄adapter | 和Desktop/API配套，不是本機外部Agent driver | ACP stdio ↔ 原個人HTTP/session | 舊未完卡改派，保load/cancel/本人授權 | EXT-018 |
| Yuki-Desktop | 既有Electron42/React19/TypeScript5.9 | 正式第三倉main `8db78d3bac1f7454b5227dfe3840e82a058c7a1e`；不重寫 | Client rev15／connector wire4／部署bundle | 保main/preload/UI、簽名及原journal；三倉總H計入 | DESK-001–005；EXT-044/075/078/040 |
| yuki-setup | Rust | 原alpha.6已有簽署包安裝與三端部分驗收 | Release manifest／Compose／本地配對入口 | 合workspace，保現有；完整SnowLuma/真入口仍待驗 | EXT-040、072、077 |
| execd／OpenCC／FFmpeg | 既有Go／C原工具 | 直接用成熟工具，避免重寫PTY/繁簡/codec | 原子程序或原socket ABI；版本/digest在BOM | 保原工具；新下載構建副本計K16 | EXT-020、030、031及CORE-070 |
| gVisor／Chromium／VNC | 原系統工具／選配OCI | 按部署能力選，不綁核心編譯 | Manager管理原環境；core無Docker socket | 選配獨立控管，三檔不等三套重複源碼 | EXT-077 |
| Code Mode／Monty | 退役，不新增生產語言 | 上游最終已退出；避免維護無caller VM | 無新執行入口；必要歷史reader只讀 | CORE034歷史完成、EXT023/024/064退出；刪專用依賴／索引 | CORE-063、EXT-074、CORE-042 |
| Tavily | 退役；保模型原生搜尋 | 已有批准替代，無新增服務需要 | 核心模型原生web_search；web-fetch讀頁 | EXT029現行退役；舊私料按owner對賬，不冒稱無資料 | EXT-074、CORE-063 |

服務端執行時僅Rust1.96.0＋Python3.12。擴展可持自己的workflow journal，不得寫核心SQLite；個人／管理路由由Python轉原領域方法，不增Node伺服器。原生工具不重寫，新增下載／打包副本仍算容量。

### 每種工件的建置邊界

Rust只在core及擴展兩個target建；保留Rust workspace有五個插件加setup，遷語言的alpha停止列為生產member，但來源、fixtures及唯讀資料解碼可留檔。Python一份受控構建環境按鎖定依賴建立wheel，不開每卡永久venv；生產私資料不在build env。admin-web TS僅純靜態前端，用原lockfile建dist後清暫存；正式Desktop保原Electron主進程/React與Node客戶端工具鏈。三倉同機互斥建置與合計計量，不以Browser demo取代真Electron。原包再驗按同SHA直接取單latest，不能每卡重編既發輕量插件。

## 2. 總硬線與軟參考

| 計量鍵 | 計入內容 | soft_guidance 初值 MiB | bytes |
|---|---|---:|---:|
| `core_target` | 核心活躍target（ci／必要release） | 1,536 | 1,610,612,736 |
| `ext_target` | 擴展保留Rust共享Workspace target | 640 | 671,088,640 |
| `python_build` | venv、wheel、build隔離環境 | 256 | 268,435,456 |
| `web_build` | admin-web純靜態建置暫存依賴及dist；不含Electron | 64 | 67,108,864 |
| `latest` | 本機單一候選集合：當期Host/SDK/插件＋至多一個OS/arch的Desktop候選 | 256 | 268,435,456 |
| `evidence` | 全部本機薄證據 | 64 | 67,108,864 |
| `shared_cache_and_temp` | 三倉Cargo/uv/pip/npm/Electron/Playwright共用cache、下載與暫存 | 512 | 536,870,912 |
| `desktop_build` | Desktop node_modules/out/connector runtime/unpacked/安裝測試副本與打包暫存（同機計入） | 1,024 | 1,073,741,824 |

本機三倉合計H=3,221,225,472bytes，W=2,684,354,560bytes；八分類僅soft_guidance、合計4352MiB不作可同時用盡的保留配額。Desktop node_modules/out/dist、可攜runtime、下載/簽名/unpacked/安裝副本均在總H內。CORE-061/EXT-072/EXT-073/DESK-001冷暖初測，DESK-005補完整打包峰值；policy尚pending。

單機三倉一把鎖、單活躍slot；backend前清不用Desktop產物，desktop前清inactive Rust target只保latest真執行tuple；每次一OS/arch及一種安裝包。逐stage精確記pre_stage/post_stage/peak_observed/post_cleanup，含六個必要cache/temp變數及Electron/Playwright/Windows別名。殘留worktree/sparseimage或觀測超H即紅，清理後不翻綠；不能先建立邏輯超H的sparseimage再刪。OS quota選配、不設跨機lease，有限觀測不冒稱連續硬峰值已證。

OCI/真運行快照維持獨立原限額，禁止藏編譯與Desktop產物。唯一證據保原件或驗可重取後再清，不用hash文字取代原件。完整profiles、計量口徑與回條schema見[總書K16](Yuki-多語言重構總任務書-v4.1.md)。

## 3. 跨倉候選與發布順序

每次交接記一個不可變tuple，不用「最新版」取代hash：

```text
upstream_ref + core_source + host_digest + schema_hash + stable_parent_digest
+ rust_sdk_digest + python_sdk_digest + plugin_manifest/grant_revision
+ 各consumer_source/package_digest + data_reader + declared_capabilities
+ connector_version/wire + Desktop_source/package + OS/arch
+ golden_fixture_hash + executed_case_manifest + K16_receipt_hash
```

不使用的consumer欄記not_applicable及原因；真需要但尚未取得者記pending，不能用null簽支持。主核新能力先產候選；下游固定包、交正反與重啟見證；沿CORE-053既有工具晉級有證據的方法，原stable不變。新卡CORE-074與EXT-082更新source lock、生成器與混語言見證，不重新等CORE-044/B0。外部API9、Plugin Base1.x、Client rev15、Connector wire4、SQLite reader是獨立版本軸。

**破壞性退役不得偽裝minor。** 先核1.4實際stable profile，未晉級Code面可從候選刪；若已承諾方法會被刪、改義或由成功變永久拒絕，必須明示major／部署profile切換。新v4不再執行VM；已發舊組保持不可變，必要歷史reader保留，但不將舊Code使用者的拒絕算成向後相容通過。

| 切片 | producer | consumer | 不可省見證 | 缺口出口 |
|---|---|---|---|---|
| 核心工具／純呈現 | CORE-063/067/072 | EXT-004/074/081 | 合同41、native locator、純事件golden；來源變動與forget前後 | 只停相應新能力，舊tuple不改 |
| Work／委派 | CORE-064/074 | EXT-012/013/075 | 原控制交易、scope、lease、三驅動native事件 | 沒有consumer witness不宣稱真native委派可替代 |
| Memory分層 | CORE-068/069/070/075/076 | EXT-079及033/034/035 | 來源／ACL／preview/apply、paid、forget；Rusthygiene回歸 | 同job僅一owner，新workflow未證不接原隊列 |
| Client15／管理 | CORE-073 | EXT-078/015/017/049/044 | 真DTO、原token、SSE、Work接納標誌、原頁面操作 | DESK-002驗契約、DESK-005驗真包；缺見證不宣稱整組完成 |
| 環境／Computer | 原Manager/execd；CORE受權接口 | EXT-020/022/076/077/040 | 固定OS/arch、三檔、原HOME、觀測資源、窗口、snapshot | 缺平台實機只阻該平台認證，不偷轉前臺 |
| Host／SDK增量 | CORE-074 | EXT-073/082/047（067歷史併082） | 前一stable＋候選交叉矩陣；Rust/Python同IDLhash | 破壞面另版；整組未完成不擋獨立小插件發行 |


| Desktop交接 | producer | consumer | 固定來源／驗收 |
|---|---|---|---|
| 雙契約包 | EXT-078 | DESK-002 | core+extensions共同tuple，兩JSON各自hash與版本；source oracle930292c7/client rev15 |
| connector | EXT-075 | DESK-003 | 0.10.1/wire4、OS/arch、manifest內容、平台簽名與實際extensions來源 |
| 部署 | EXT-040 | DESK-004 | yuki-setup installer/Compose/選裝plugin/OCI digest，無舊單體默認image |
| 接線與完整驗收 | DESK-002/003＋擴展領域卡 → EXT-044 | DESK-005 | EXT-044後端ready與最小真Electron接線；DESK-005逐頁＋安裝包＋本機/SSH，CORE-046/047最終消費 |

以上是交接所有權，不額外加入冗餘DAG邊；候選生產不等消費最終驗收。詳細manifest規格與舊source.json共存規則見桌面書§3及audit/desktop-integration-lock.json。該lock是規劃與來源pin，candidate全為pending，不是假release。

## 4. 從現況出發的精確拓撲

CORE-059後CORE-060/062在W1並行；W2 DESK-001與EXT-071獨立開工；三倉清理達標後CORE-061冷測。CORE-041不等040，040等063–067與相關切片閉包。EXT-067歷史併082；DESK-005依EXT-044/ DESK-004，最終CORE-047經CORE-046依賴DESK-005，不另列冗餘直接邊。

原v4.0圖271邊/111冗餘已重現；前版兩倉v4.1為178邊。本次加入三倉語義並補齊EXT-046對EXT-016（聊天歷史／SSE／附件）直接依賴後共193邊，歸約去5條成188條，冗餘0、可達關係一致。90節點、18波，波是可開工前沿，不是整波屏障；同機build/clean互斥，不同主機可並行。

| 波次 | 可開工卡 | 張數 |
|---|---|---:|
| W0 | CORE-059 | 1 |
| W1 | CORE-060, CORE-062 | 2 |
| W2 | DESK-001, EXT-071 | 2 |
| W3 | CORE-061 | 1 |
| W4 | CORE-063, CORE-074, EXT-072 | 3 |
| W5 | CORE-064, CORE-065, CORE-068, CORE-072, EXT-073 | 5 |
| W6 | CORE-066, CORE-069, CORE-071, EXT-004, EXT-020, EXT-030, EXT-031, EXT-032, EXT-069, EXT-074, EXT-075, EXT-082 | 12 |
| W7 | CORE-067, CORE-070, CORE-073, CORE-075, DESK-003, EXT-011, EXT-021, EXT-027, EXT-037, EXT-047, EXT-068, EXT-080 | 12 |
| W8 | CORE-040, CORE-076, EXT-012, EXT-014, EXT-022, EXT-038, EXT-070, EXT-077, EXT-078, EXT-079, EXT-081 | 11 |
| W9 | CORE-041, DESK-002, EXT-013, EXT-015, EXT-033, EXT-034, EXT-035, EXT-040, EXT-076 | 9 |
| W10 | CORE-042, DESK-004, EXT-016, EXT-017, EXT-039, EXT-048, EXT-049, EXT-050, EXT-057, EXT-058, EXT-062 | 11 |
| W11 | CORE-054, EXT-018, EXT-046, EXT-051, EXT-053, EXT-054, EXT-055, EXT-056, EXT-059, EXT-060, EXT-061 | 11 |
| W12 | EXT-042, EXT-044, EXT-052, EXT-066 | 4 |
| W13 | DESK-005, EXT-041 | 2 |
| W14 | CORE-043 | 1 |
| W15 | EXT-045 | 1 |
| W16 | CORE-046 | 1 |
| W17 | CORE-047 | 1 |

```mermaid
flowchart TD
  A[CORE-059 鎖來源] --> G[CORE-060 守衛]
  A --> O[CORE-062 唯讀DDL]
  G --> X[EXT-071 清理]
  G --> D1[DESK-001 對齊與清理]
  X --> C[CORE-061 冷建置]
  D1 --> C
  C --> F[核心及擴展功能增量]
  O --> F
  F --> P[EXT-078/075/040 產契約與部署候選]
  P --> D[DESK-002/003/004 消費交接]
  D --> R[EXT-044 後端ready與接線]
  R --> D5[DESK-005 真Electron與打包]
  F --> I[CORE-041 導入]
  F --> B[CORE-040 功能切片效能]
  I --> T[CORE-046 全組TCO]
  B --> T
  D5 --> T
  T --> Z[CORE-047 版本裁決]
```

圖只示主路，唯一完整直接先決如下；已完成先決在BOM而不重排執行。

| 卡號 | 狀態 / 語言 | 直接先決 | 波次 |
|---|---|---|---|
| CORE-040 | UPDATED / Rust 1.96.0；Python 3.12 僅驗證／離線對賬 | CORE-067, CORE-070, CORE-071, CORE-075 | W8 |
| CORE-041 | UPDATED / Rust 1.96.0；Python 3.12 僅驗證／離線對賬 | CORE-076 | W9 |
| CORE-042 | UPDATED / Rust 1.96.0；Python 3.12 僅驗證／離線對賬 | CORE-041 | W10 |
| CORE-043 | UPDATED / Rust 1.96.0；Python 3.12 僅驗證／離線對賬 | EXT-041 | W14 |
| CORE-046 | UPDATED / Rust 1.96.0；Python 3.12 僅驗證／離線對賬 | CORE-040, DESK-005, EXT-045 | W16 |
| CORE-047 | UPDATED / Rust 1.96.0；Python 3.12 僅驗證／離線對賬 | CORE-046 | W17 |
| CORE-054 | UPDATED / Rust 1.96.0；Python 3.12 僅驗證／離線對賬 | CORE-042 | W11 |
| CORE-059 | NEW / Rust 核心倉；Python 3.12 盤點 | 無 | W0 |
| CORE-060 | NEW / Python 3.12 守衛；Rust 主程式不改 | CORE-059 | W1 |
| CORE-061 | NEW / Rust 1.96.0；Python 3.12 CI | DESK-001, EXT-071 | W3 |
| CORE-062 | NEW / Rust 核心倉；Python 3.12 比對 | CORE-059 | W1 |
| CORE-063 | NEW / Rust 1.96.0 | CORE-061, CORE-062 | W4 |
| CORE-064 | NEW / Rust 1.96.0 | CORE-063, CORE-074 | W5 |
| CORE-065 | NEW / Rust 1.96.0 | CORE-074 | W5 |
| CORE-066 | NEW / Rust 1.96.0 | CORE-064, CORE-065 | W6 |
| CORE-067 | NEW / Rust 1.96.0 | CORE-066, CORE-072 | W7 |
| CORE-068 | NEW / Rust 1.96.0 | CORE-074 | W5 |
| CORE-069 | NEW / Rust 1.96.0 | CORE-068 | W6 |
| CORE-070 | NEW / Rust 1.96.0 | CORE-069 | W7 |
| CORE-071 | NEW / Rust 1.96.0 | CORE-064 | W6 |
| CORE-072 | NEW / Rust 1.96.0 | CORE-063, CORE-074 | W5 |
| CORE-073 | NEW / Rust 1.96.0 | CORE-071, CORE-072 | W7 |
| CORE-074 | NEW / Rust／Python SDK；Rust Host | CORE-061, CORE-062 | W4 |
| CORE-075 | NEW / Rust 1.96.0；Python 3.12 離線驗證 | CORE-065, CORE-069 | W7 |
| CORE-076 | NEW / Rust 1.96.0 | CORE-067, CORE-070, CORE-075 | W8 |
| DESK-001 | NEW / Electron 42／React 19／TypeScript 5.9 客戶端；Python 3.12 共用容量工具 | CORE-060 | W2 |
| DESK-002 | NEW / Electron 42／React 19／TypeScript 5.9 客戶端；Python 3.12 共用容量工具 | EXT-078 | W9 |
| DESK-003 | NEW / Electron 42／React 19／TypeScript 5.9 客戶端；Python 3.12 共用容量工具 | EXT-075 | W7 |
| DESK-004 | NEW / Electron 42／React 19／TypeScript 5.9 客戶端；Python 3.12 共用容量工具 | EXT-040 | W10 |
| DESK-005 | NEW / Electron 42／React 19／TypeScript 5.9 客戶端；Python 3.12 共用容量工具 | DESK-004, EXT-044 | W13 |
| EXT-004 | UPDATED / Rust 1.96.0 | CORE-072, EXT-072 | W6 |
| EXT-011 | REASSIGNED-LANG / Python 3.12 | EXT-075 | W7 |
| EXT-012 | REASSIGNED-LANG / Python 3.12 | EXT-011 | W8 |
| EXT-013 | REASSIGNED-LANG / Python 3.12 | EXT-012 | W9 |
| EXT-014 | REASSIGNED-LANG / Python 3.12 | EXT-011 | W8 |
| EXT-015 | REASSIGNED-LANG / Python 3.12 服務端 | EXT-078 | W9 |
| EXT-016 | REASSIGNED-LANG / Python 3.12 服務端 | EXT-015 | W10 |
| EXT-017 | REASSIGNED-LANG / Python 3.12 服務端 | EXT-015 | W10 |
| EXT-018 | REASSIGNED-LANG / Python 3.12 服務端 | EXT-016, EXT-017 | W11 |
| EXT-020 | REASSIGNED-LANG / Python 3.12 | CORE-063, EXT-073 | W6 |
| EXT-021 | REASSIGNED-LANG / Python 3.12 | EXT-020 | W7 |
| EXT-022 | REASSIGNED-LANG / Python 3.12 | EXT-021 | W8 |
| EXT-027 | REASSIGNED-LANG / Python 3.12 | CORE-071, EXT-073 | W7 |
| EXT-030 | REASSIGNED-LANG / Python 3.12 | CORE-065, EXT-073 | W6 |
| EXT-031 | REASSIGNED-LANG / Python 3.12 | CORE-063, EXT-073 | W6 |
| EXT-032 | REASSIGNED-LANG / Python 3.12 | CORE-072, EXT-073 | W6 |
| EXT-033 | REASSIGNED-LANG / Python 3.12 | EXT-079 | W9 |
| EXT-034 | REASSIGNED-LANG / Python 3.12 | EXT-079 | W9 |
| EXT-035 | REASSIGNED-LANG / Python 3.12 | EXT-079 | W9 |
| EXT-037 | REASSIGNED-LANG / Python 3.12 | CORE-065, CORE-071, EXT-073 | W7 |
| EXT-038 | REASSIGNED-LANG / Python 3.12 | CORE-067, EXT-073 | W8 |
| EXT-039 | REASSIGNED-LANG / Python 3.12 服務端；TypeScript 僅瀏覽器靜態前端 | EXT-034, EXT-078 | W10 |
| EXT-040 | UPDATED / Rust 1.96.0 | EXT-077, EXT-078, EXT-082 | W9 |
| EXT-041 | UPDATED / Python 3.12 對賬／測試；Rust/Python 後端實包、靜態Web與正式Desktop | EXT-031, EXT-039, EXT-051, EXT-052, EXT-053, EXT-054, EXT-055, EXT-056, EXT-057, EXT-058, EXT-059, EXT-060, EXT-061, EXT-062, EXT-066, EXT-074 | W13 |
| EXT-042 | UPDATED / Python 3.12 對賬／測試；Rust/Python 後端實包、靜態Web與正式Desktop | EXT-018, EXT-027, EXT-030, EXT-031, EXT-032, EXT-033, EXT-035, EXT-037, EXT-039, EXT-040, EXT-046, EXT-047, EXT-068, EXT-069, EXT-074, EXT-080, EXT-081 | W12 |
| EXT-044 | UPDATED / Python 3.12 契約／後端驗證；TypeScript 僅 Desktop 測試接線 | DESK-002, DESK-003, EXT-017, EXT-039, EXT-046, EXT-070 | W12 |
| EXT-045 | UPDATED / Python 3.12 對賬／測試；Rust/Python 後端實包、靜態Web與正式Desktop | CORE-043, EXT-042 | W15 |
| EXT-046 | UPDATED / Python 3.12 服務端 | EXT-016, EXT-048, EXT-049, EXT-050 | W11 |
| EXT-047 | UPDATED / Python 3.12 對賬／測試；Rust/Python 後端實包、靜態Web與正式Desktop | EXT-082 | W7 |
| EXT-048 | REASSIGNED-LANG / Python 3.12 服務端 | CORE-069, EXT-015, EXT-038 | W10 |
| EXT-049 | REASSIGNED-LANG / Python 3.12 服務端 | CORE-065, EXT-015 | W10 |
| EXT-050 | REASSIGNED-LANG / Python 3.12 服務端 | EXT-013, EXT-015, EXT-022, EXT-076, EXT-077 | W10 |
| EXT-051 | REASSIGNED-LANG / Python 3.12 | CORE-042, EXT-013 | W11 |
| EXT-052 | REASSIGNED-LANG / Python 3.12 服務端 | CORE-042, EXT-018 | W12 |
| EXT-053 | REASSIGNED-LANG / Python 3.12 | CORE-042, EXT-077 | W11 |
| EXT-054 | UPDATED / Rust 1.96.0 | CORE-042, EXT-080 | W11 |
| EXT-055 | REASSIGNED-LANG / Python 3.12 | CORE-042, EXT-033 | W11 |
| EXT-056 | REASSIGNED-LANG / Python 3.12 | CORE-042, EXT-032 | W11 |
| EXT-057 | REASSIGNED-LANG / Python 3.12 | CORE-041, EXT-037 | W10 |
| EXT-058 | REASSIGNED-LANG / Python 3.12 | CORE-041, EXT-038 | W10 |
| EXT-059 | REASSIGNED-LANG / Python 3.12 | CORE-042, EXT-027 | W11 |
| EXT-060 | REASSIGNED-LANG / Python 3.12 | CORE-042, EXT-034 | W11 |
| EXT-061 | REASSIGNED-LANG / Python 3.12 | CORE-042, EXT-035 | W11 |
| EXT-062 | UPDATED / Rust 1.96.0 | CORE-041, EXT-004 | W10 |
| EXT-066 | UPDATED / Python 3.12 對賬／測試；Rust/Python 後端實包、靜態Web與正式Desktop | CORE-054, EXT-047 | W12 |
| EXT-068 | UPDATED / Rust 1.96.0 | EXT-004 | W7 |
| EXT-069 | UPDATED / Rust 1.96.0 | CORE-072, EXT-072 | W6 |
| EXT-070 | UPDATED / Python 3.12（原 connector） | EXT-011 | W8 |
| EXT-071 | NEW / Python 3.12 治理 | CORE-060 | W2 |
| EXT-072 | NEW / Rust 1.96.0 | CORE-061 | W4 |
| EXT-073 | NEW / Python 3.12；TypeScript 僅靜態前端建置 | EXT-072 | W5 |
| EXT-074 | NEW / Python 3.12 治理；刪 Rust codemode 生產入口 | CORE-063, EXT-073 | W6 |
| EXT-075 | NEW / Python 3.12 | CORE-064, EXT-073 | W6 |
| EXT-076 | NEW / Python 3.12；原生系統介面／CDP 適配 | EXT-014 | W9 |
| EXT-077 | NEW / Python 3.12 env；原 Manager／execd／gVisor／Chromium | EXT-021 | W8 |
| EXT-078 | NEW / Python 3.12 服務端；Yuki-Desktop TypeScript DTO 對拍 | CORE-073, EXT-073 | W8 |
| EXT-079 | NEW / Python 3.12 workflow；保留已發Rust hygiene | CORE-075, EXT-073 | W8 |
| EXT-080 | NEW / Rust 1.96.0 | CORE-071, CORE-072, EXT-072 | W7 |
| EXT-081 | NEW / Rust 1.96.0 Telegram／Feishu | CORE-067, EXT-004 | W8 |
| EXT-082 | NEW / Python 3.12 發布驗證；Rust/Python 後端與靜態Web工件 | CORE-074, EXT-073 | W6 |

## 5. E2E完整矩陣：保E01–E21並補三倉E22–E24

| ID | 場景 | 失敗注入／時點 | 必須斷言 | 所有者卡 | 專屬產物 |
|---|---|---|---|---|---|
| E01 | 入站／原群恢復 | 同文同秒兩條、雙Bot先後、commit前斷與ACK丟；TG offset/飛書碎片；停群enable窄事件 | 真消息各一來源；observe不升Main；群off不放行普通命令 | CORE-072 EXT-004 EXT-068 EXT-069 EXT-081 | native-ingress-v4.json |
| E02 | 身份與來源 | A→B→C再反合併；停用actor；帳號轉移；跨設備撤權；遲到有/無可信時間 | 歷史作者／operation不改；不借新owner讀舊私聊或做超管 | CORE-072 CORE-073 EXT-015 EXT-052 | identity-v4.json |
| E03 | 效果／根額度 | read/write/read；逐片發前/發後/存回條後kill；兩child搶最後額；逐圖單條 | 外部實收與confirmed/unknown逐一對應；samekey不同payload衝突；root不雙花 | CORE-064 CORE-072 EXT-004 EXT-081 | effects-v4.json |
| E04 | Compact原回歸 | 輪中P→E、手動P、P成功E不該派；paid後兩次冷啟，加reset/forget | 下一正常Main真wire配對；已存不重買，公開零私尾；native不是一律阻P | CORE-066 CORE-067 | compact-next-main-v4.json |
| E05 | 模型／搜尋 | 四wire partial/空/簽名；原生搜尋無真引用；已發後斷線；cache命中/到期 | physical attempts、server tool及unknown usage分列；不暗切、不造引用 | CORE-065 EXT-082 | model-search-v4.json |
| E06 | 插件雙向協議 | 偽admin/換handle/await撤權；雙向塞滿；重握錯schema；舊Rust＋新Python真包 | stdout純protocol；真義務不丟；無跨租戶；舊direct/code同義測改為retired入口不可達測 | CORE-074 CORE-076 EXT-073 EXT-074 EXT-082 | plugin-boundary-v4.json |
| E07 | Work／排程，替換舊VM劇本 | wait前signal、無關輸入/10進度；DST/已領後編輯；委派permission未答時父wait | 私收/occurrence唯一；父可部分完成；run_waiting_for_you避免自鎖；VM執行部分退役移至E15唯讀 | CORE-064 CORE-071 EXT-012 EXT-013 | work-schedule-v4.json |
| E08 | Memory原回歸 | 同key兩facts、引述、500無權/1有權、同維換Profile、繁簡單字/ASR、刪頁尾 | 授權結果ID/排序/coverage正確；fact evidence_hidden合法且不洩隱藏ID；更正單fact | CORE-069 CORE-070 CORE-075 EXT-030 | memory-original-v4.json |
| E09 | 不可逆forget | 在途模型/媒體/embedding/摘要/Rebuild/trace；offline owner回線；profile/topic/quote canary | 邏輯拒讀與物理待清分列；去內容效果鍵保留；無關資料不刪、備份不可復活 | CORE-076 EXT-041 EXT-045 EXT-079 | forget-v4.json |
| E10 | Desktop與本機 | QQ原Work由第二設備補；ACPload/cancel；native3先2；插件ACK後notify前kill；改址撤設備 | 同Work/root；private問題不回群；三程序各自ACK；native不重跑；原journal不換 | CORE-064 CORE-073 EXT-017 EXT-018 EXT-044 EXT-070 EXT-075 DESK-005 | cross-device-v4.json |
| E11 | 環境／媒體 | 大輸出/輪轉/read取消/環境重啟；交付時換symlink；截圖撤權；慢ASR與文字並行 | byte cursor、缺頁、exit與原file hash；HOME持久；不越宿主/私網；慢音頻不阻純文字 | EXT-020 EXT-021 EXT-022 EXT-030 EXT-031 EXT-077 | environment-media-v4.json |
| E12 | 匯入與版本切換 | 一致副本漏owner；重導兩次；cutover後新寫/付費/forget再退；舊插件對新Host | 全類對賬；不重送不重買；新資料不減；不支持格不偽裝綠；ready不是交接完 | CORE-041 CORE-042 CORE-043 CORE-054 EXT-041 EXT-045 EXT-082 | migration-release-v4.json |
| E13 | 等價比較／總成本 | A1/B1/C1冷暖交錯；慢插件長Work；假快版跳最後一片；缺usage/未授權端點 | 等價先決、全部失敗保留；成本含失敗；未知與假設分列；Code退役不算Rust收益 | CORE-040 CORE-046 CORE-047 EXT-042 | tco-v4.json |
| E14 | 3GiB本機stage門禁／零囤積 | 合成總量H+1、同機三倉搶鎖、SIGKILL/ENOSPC、有效環境cache/temp外逃、dirty或殘留worktree、過期計畫；切target先清非活躍倉；軟分項超參考正控；Desktop/npm/Electron快取外逃、已知超H sparseimage、雙平台打包與未卸載映像 | pre_stage/post_stage/peak_observed/post_cleanup完整、總H門禁；軟分項不誤FAIL；無OS quota常規可PASS；不同主機不共lease；Desktop也在同機三倉總H；單槽切換回收inactive target；無殘留sparseimage；無Node後端 | CORE-059 CORE-060 CORE-061 EXT-071 EXT-072 EXT-073 DESK-001 DESK-005 | k16-adversarial.json |
| E15 | 27工具與退役 | 工具清單增回execute_code、舊工具alias、doubletarget；舊Code paid/unknown匯入 | 恰27內置；typed caller不繞權；歷史可讀但零VM執行；stable破壞不可假minor | CORE-063 CORE-074 EXT-074 CORE-042 | tool-retirement-v4.json |
| E16 | P1／P2.1／P4／v8 | 第16經歷離池、重寫同episode、lock後apply、群成員變動、私有topic查詢、任務命令抽取 | 水位/來源版本原子；印象上限；ACL先於IDF；一段SELF一經歷；有審閱才清存量 | CORE-068 CORE-069 CORE-070 CORE-075 EXT-079 | layered-memory-v4.json |
| E17 | 顯式fallback | 連接前確定未受理、發出後失答、quota、非法schema；中途profile配置變更 | 只允許既定未受理鏈；原Profile/revision凍結；physical attempts全入額度；quota不迴圈 | CORE-065 EXT-049 | fallback-v4.json |
| E18 | 純呈現與配對D | trigger變history；quote壓縮/附件cache失效；改名/時區；0169資料；D時unknown paid | immutable事件同bytes；tail材料不凍結；assistant最終；D不改原效果鍵；0171不改paid journal | CORE-066 CORE-067 | pure-d-prefix-v4.json |
| E19 | 委派二期與native scope | 三驅動observe/delegate/takeover；&&/／／/;越界；非ASCII空白、pipe/$；ask後detach/release；allow大於scope | scope省略明示原native full-access；窄scope逐段核；越權零效果；permission時效逐驅動成立 | CORE-064 EXT-012 EXT-013 EXT-075 | delegation-native-v4.json |
| E20 | 三檔／快照／背景窗 | lite→desktop→headless原HOME；runsc缺；快照中斷；window消失/monitor移除；restore含已忘物 | 聲明不變但實際能力如實；不轉前臺；不回退Core帳；失效資料不可掛；OCI另限額 | EXT-076 EXT-077 EXT-040 | computer-tiers-v4.json |
| E21 | Client15／平台新合同 | 逐圖send、一個file含nativeID、group file按file_id；revoke後delete設備；credential熱切換 | 原事件與身份保留；已撤才刪；每圖/文件原效果鍵；舊secret不寫wire證據；DTO與真頁一致 | CORE-072 CORE-073 EXT-078 EXT-081 EXT-044 DESK-005 | client15-platform-v4.json |
| E22 | 三倉雙OpenAPI不可變來源與生成型別 | 兩API來自不同tuple、bytes被改、rev非15、舊gen.ts、舊Python exporter被當必需；刪一個required路由 | producer原輸出hash→bundle→Desktop雙gen.ts一致，admin版本獨立，真服務語義不只schema綠 | EXT-078 DESK-002 EXT-044 DESK-005 | contract-trirepo-v41.json |
| E23 | 可攜connector 0.10.1來源與平台簽名 | 舊.cache滯留、錯arch/wire、runtime來源與contract tuple混搭、簽後非簽名檔變更、原journal被重建 | 版本/OS/arch/hash/簽名鏈完整；一機一Yuki與原原生操作不重送；平台未測不充PASS | EXT-075 DESK-003 DESK-005 | connector-trirepo-v41.json |
| E24 | 真Electron本機/SSH部署與逐頁交付 | 舊單體image殘留、SSH斷線、人工設定被覆蓋、假reference server、required測試skip、打包後失去原生依賴 | 安裝真Rust核心及所選Python插件；原資料不重置；聊天/Work/Agent/電腦/模型/裝置/部署同tuple；逐平台原包smoke與K16 | EXT-040 EXT-044 DESK-004 DESK-005 CORE-047 | desktop-trirepo-v41.json |

原E01–E13來源保於audit/source/taskbook-v3.2/跨倉庫依賴與驗收矩陣.md；E14–E21原增量保留，E22–E24新規劃。所有產品格本輪均未跑。真Electron/新Rust核心/Python服務不可被mock reference server或Vite頁代替；外部模型假端點與真平台格分列，缺授權記pending，required場景被skip不能PASS。

## 6. 向後相容與資料不回退矩陣

| 組合／資料 | 必要見證 | 通過條件 | 不通過／回退 |
|---|---|---|---|
| H1.4＋既發Rust插件 | 原release hash正控，不用main包替換 | 舊組既有功能必過；新的0171能力不宣稱已支援 | 舊組不動，可繼續用原功能 |
| Hcandidate＋既發Rust插件 | 同原資料／manifest；撤權、重啟及舊decoder | 舊承諾面須保持；新增cap不能默默授予 | 失敗不晉級；Code穩定面若破壞另major/profile |
| H1.4＋新Python後端／靜態Web consumer | Python按SDK鎖；瀏覽器靜態TS／正式Desktop走原HTTP；握手required capability | 所需能力具備才成功；不具備局部明示拒絕不是支持PASS | 保原已驗consumer；不自動掉到未授權路由 |
| Hcandidate＋新consumer | 同一tuple四維交叉normal/deny/restart/forget | 雙SDK生成一致；真worker而非mock代替；新功能才可宣稱 | 候選不覆蓋stable，正式發布逐方法 |
| 上游0156輸入→Rust新reader | 原schema、來源ID/效果/私庫一致副本 | A0原資料可對賬；不假造0157–0171新事實 | 有新寫/forget後禁舊快照回灌 |
| 上游0171輸入→Rust新reader | 逐15遷移語義map，不把63+15當新schema | 失效projection可重建；paid/unknown/原sender不改 | 不識新欄位的舊reader禁止寫，前向修復 |
| 中間0169/0170投影資料 | 來源schema可證，最終assistant；純形重建 | 不把#749 user變成現行feature；不重送消息 | 只改衍生窗口，不變原事件與已付鏈 |
| 歷史Code paid/unknown | 唯讀legacy reader＋原回條／artifact索引 | 零VM執行、零自動新工具計畫、unknown不轉未派發 | 舊執行能力退休明示，保必要歷史而非新版重播 |
| 舊Memory/Rustalpha→Python workflow | 原preview/apply/paid key與命名空間 | 相同job一次owner、source fingerprint仍有效 | 新寫後只相容reader或前向修復，非重購歷史 |
| connector0.4.x→0.10.1，wire4 | 原設備ID/journal/credentials、改址、重連、permission | 版本號不等wire升級；Codex/Claude/ACP各自能力驗 | 舊本機journal不重建，無能力保持舊組/只觀察 |
| Desktop原rev15→新後端rev15 tuple | 固定Desktop `8db78d3bac1f7454b5227dfe3840e82a058c7a1e`、原oracle930292c7及新三倉包，逐頁/原操作/DTO | DESK-002/003/004交接，DESK-005真Electron與打包通過；原rev9只屬歷史相容格 | 缺真平台/SSH保pending，不強升原使用者組、不冒稱實測 |
| 三檔環境／snapshot restore | 原Manager/execd版本及HOME；effective/observed分欄 | mode變不重建任務效果；snapshot不回滾Core帳本 | 快照不復活忘記私料；無安全版本保留原環境 |
| 卸載／離線owner／forget | 持料清冊、pending watermark、回線ACK | 停用即拒新讀，實體待清不冒充已清 | 保可清理reader直到義務關閉，不用卸載藏責任 |
| 三OS分發／缺平台機器 | Linux/Mac/Windows每格原包＋真正OS runtime | 沒有機器是待採；確認API不支持才不支持 | 可發布已證profile，不把skip當全面支持 |

## 7. 原發布工件體積：量測起點，不是縮減承諾

下列是包內GitHub release資產元資料的精確bytes，非本輪下載重測。MB/MiB分開；zip小不代表compiler target小。yuki-setup未在此表列正式版本，不能照摘要認作已正式發布。

| 原tag | 資產 | bytes | MiB | 原release source |
|---|---|---|---|---|
| plugin-base-v1.4.0 | yuki-plugin-base-1.4.0-support.zip | 1415929 | 1.350 | 3b68f6ee53ff9245bd37082dd0f8fbc07160aaac |
| plugin-base-v1.4.0 | yuki-plugin-base-1.4.0.zip | 128359057 | 122.413 | 3b68f6ee53ff9245bd37082dd0f8fbc07160aaac |
| plugin/web-fetch/v0.1.0 | yuki-web-fetch-0.1.0-darwin-arm64.zip | 651714 | 0.622 | 2d74781a9b45cace1123a72fd918670207582153 |
| plugin/web-fetch/v0.1.0 | yuki-web-fetch-0.1.0-linux-arm64.zip | 715962 | 0.683 | 2d74781a9b45cace1123a72fd918670207582153 |
| plugin/web-fetch/v0.1.0 | yuki-web-fetch-0.1.0-windows-x86_64.zip | 583473 | 0.556 | 2d74781a9b45cace1123a72fd918670207582153 |
| plugin/participation/v0.2.0 | yuki-participation-0.2.0-darwin-arm64.zip | 486150 | 0.464 | 80183cf45a6a4b05cbb1f00876dce66a1c897f17 |
| plugin/participation/v0.2.0 | yuki-participation-0.2.0-linux-arm64.zip | 518565 | 0.495 | 80183cf45a6a4b05cbb1f00876dce66a1c897f17 |
| plugin/participation/v0.2.0 | yuki-participation-0.2.0-windows-x86_64.zip | 399974 | 0.381 | 80183cf45a6a4b05cbb1f00876dce66a1c897f17 |
| plugin/participation/v0.1.0 | yuki-participation-0.1.0-linux.zip | 468352 | 0.447 | e03b6e660f5a6689241e4e7e875c0945d4a5cfa6 |
| plugin/participation/v0.1.0 | yuki-participation-0.1.0-macos.zip | 440307 | 0.420 | e03b6e660f5a6689241e4e7e875c0945d4a5cfa6 |
| plugin/participation/v0.1.0 | yuki-participation-0.1.0-windows.zip | 361175 | 0.344 | e03b6e660f5a6689241e4e7e875c0945d4a5cfa6 |
| plugin/memory-maintenance/v0.1.0 | yuki-memory-maintenance-0.1.0-linux.zip | 960830 | 0.916 | b5010e9bd5f62848c7a4fedd810afd284ba7b551 |
| plugin/memory-maintenance/v0.1.0 | yuki-memory-maintenance-0.1.0-macos.zip | 861433 | 0.822 | b5010e9bd5f62848c7a4fedd810afd284ba7b551 |
| plugin/memory-maintenance/v0.1.0 | yuki-memory-maintenance-0.1.0-windows.zip | 785744 | 0.749 | b5010e9bd5f62848c7a4fedd810afd284ba7b551 |
| plugin/feishu/v0.1.0 | yuki-feishu-0.1.0-linux.zip | 921077 | 0.878 | 66a593a47cb87b7fbaf00cf1cc6f0fc022f21572 |
| plugin/feishu/v0.1.0 | yuki-feishu-0.1.0-macos.zip | 858038 | 0.818 | 66a593a47cb87b7fbaf00cf1cc6f0fc022f21572 |
| plugin/feishu/v0.1.0 | yuki-feishu-0.1.0-windows.zip | 1479837 | 1.411 | 66a593a47cb87b7fbaf00cf1cc6f0fc022f21572 |
| plugin/telegram/v0.1.0 | telegram-0.1.0-darwin-arm64.zip | 481778 | 0.459 | e9e012d761da06548ecdd7ae2f39deeaf2b4b33d |
| plugin/telegram/v0.1.0 | telegram-0.1.0-linux-arm64.zip | 516894 | 0.493 | e9e012d761da06548ecdd7ae2f39deeaf2b4b33d |
| plugin/telegram/v0.1.0 | telegram-0.1.0-windows-x86_64.zip | 1099355 | 1.048 | e9e012d761da06548ecdd7ae2f39deeaf2b4b33d |

來源：`audit/source/yuki-core-current/releases.json`及`audit/source/yuki-extensions-current/releases.json`。Rust core正式1.4主ZIP是128,359,057bytes，不把它寫成128MiB；新的strip/LTO後binary10–15MB是原診斷推估，本書不採為驗收預先答案。配額能否容納完整冷建置、混語言依賴與純靜態前端產物（Electron同機三倉合計），由Phase 0真量測裁決；不夠則FAIL與調整配置，不刪功能求過。


Desktop beta.8的以下數值沿使用者已核報告，不是本輪下載重測：macOS .dmg 320,322,027bytes（305.483MiB），Linux .AppImage 353,261,463bytes（336.896MiB）。本輪API核到2026-10-29 pre-release且immutable=false；實際使用需固定asset digest/簽名，不只tag。單安裝包已有這個尺寸，不能把所有依賴/暫存塞成256MiB硬格；實際完整峰值仍由DESK-005量測，不預承諾。

## 8. 開工與關閉的最小操作順序

先CORE-059固定原件與三實作倉來源，CORE-060落實守衛；DESK-001與EXT-071在各自根安全清理，保dirty/唯一原件，不把使用者報告當已刪量。全機三倉受控根回到H內再跑冷建置。Desktop基線fetch若變，先記diff/更新統一lock，不直接把浮動main混入已驗tuple。

核心producer→擴展producer→Desktop消費→真Electron同tuple見證，不反向鎖死候選生產。CORE-046/047須消費DESK-005結果；實作後交實際branch、完整commit、變更、已跑格及pending格。本套件沒有實際產品commit、冷建置或現場清理紀錄。

隨包離線驗證器（不是待實作的產品CI）：

```sh
python audit/validate.py --self-test --out audit/validation-report.json
```

檢查六份文檔、159/15/126覆蓋、90完整卡/900固定欄位、零冗餘DAG、35來源hash、路徑/語言、三倉pin與交接、容量回條規格及負例；不執行Yuki、不付費、不聯網、不修改原倉。簽PASS只限此範圍。
