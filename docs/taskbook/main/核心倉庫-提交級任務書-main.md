# 核心倉庫提交級任務書 · main

[總任務書](Yuki-多語言重構總任務書-main.md) · [開工順序](任務順序與續作判定-main.md) · [上游核對](上游差異與契約-main.md) · [功能與案例](跨倉驗收與功能反查-main.md) · [測試查詢](測試逐條對照-main.html)

依 [Yuki main 固定原件](https://github.com/YuanYeYouTao/Yuki/tree/704dd0bb48d25cd2997aa7cb1deb61aa456221d8) 執行。此倉從 [5e07f0850b0a](https://github.com/Institute-of-Agent-Life/yuki-core/tree/5e07f0850b0ae61b7816e14f51831fcf483618e1) 盤點。每張卡須先比已合入內容與未合工作，再補差額。全部待驗。測例路徑是該倉的既有或待建入口。

使用 [測試索引](測試逐條對照-main.html) 查該卡的定義、行號、參數及斷言。按 [驗收表](跨倉驗收與功能反查-main.md) 逐個觸發失敗及恢復，連同具名證據存入同組候選。全程遵守 [建置限制](Yuki-多語言重構總任務書-main.md#budget)。

<a id="core-059"></a>

## CORE-059　鎖定 Yuki main 與三倉實作起點

W00 · Rust 核心倉，Python 3.12 盤點 · 重驗舊合併 #158 · 待驗

前置卡　無　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

記錄上游分支、完整 SHA、Git tree、來源時間、工具和資料版本。獨立核對三個遠端 main、待合變更及候選。同步替換舊任務索引與 CI 受理資料。

**驗收**　用本機分支、舊 tag、缺檔或錯倉 SHA 代入須拒收。發現上游移動先列差異，整批更新前保持同一快照。

入口　`tests/cases/CORE-059.py`　｜　以跨倉情境和本倉實測驗收

案例　[E14](跨倉驗收與功能反查-main.md#e14)、[E36](跨倉驗收與功能反查-main.md#e36)、[E39](跨倉驗收與功能反查-main.md#e39)

功能　F36

證據　source-snapshot.json、ledger-reconciliation.json、protected-items.json

失敗處理　停止替換，保留原件、操作鍵與故障證據。未新增寫入可退回整組已驗版本，有新寫依 CORE-043 查證和復原。

<a id="core-060"></a>

## CORE-060　跨三倉硬限 60 GB，單槽維持 3 GiB

W00 · Python 3.12 守衛，Rust 主程式不改 · 核 #173 的舊版基礎及差額 · 待驗

前置卡　無　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/pyproject.toml)

複核 #173 的 win 守衛。把映像、層、快取、暫存和遠端殘留都納入同一上限。按總冊的計量與限寫規則測試預留、互斥與清理。

**驗收**　同時搶槽、恰達上限、超 1 byte、瞬間突增、失聯、重試和重啟。未能確保硬限時在拉映像前拒絕，不能只靠輪詢。

入口　`tests/cases/CORE-060.py`　｜　以跨倉情境和本倉實測驗收

案例　[E14](跨倉驗收與功能反查-main.md#e14)、[E36](跨倉驗收與功能反查-main.md#e36)

功能　F36

證據　budget-guard-tests.json、cleanup-before-after.json、protected-paths.json、budget-policy.json、three-repo-slot-transitions.json

失敗處理　拒絕新建置，保留鎖持有人與超額紀錄。只釋放本次持有的租約。

<a id="core-061"></a>

## CORE-061　核 Rust 建置鍵與 win 上完整 Docker CI

W01 · Rust 1.96.0，Python 3.12 CI · 重驗舊合併 #161 · 待驗

前置卡　[CORE-060](核心倉庫-提交級任務書-main.md#core-060)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/.github/workflows/release.yml)

核對 runner 支援的實際架構、工具鏈、鎖、來源、政策與測例清單。取同候選冷暖結果，逐一變更鍵測失效。

**驗收**　快取跨主機、架構不符、漏測、跳過、取錯工作樹或容器外編譯一律拒收。每階段交付用量和退出碼。

入口　`tests/cases/CORE-061.py`　｜　以跨倉情境和本倉實測驗收

案例　[E14](跨倉驗收與功能反查-main.md#e14)、[E36](跨倉驗收與功能反查-main.md#e36)

功能　F36

證據　profile-matrix.json、prepared-reuse.json、build-key.json、cold-warm-footprint.json

失敗處理　停用失配的重用項，以乾淨受控位置重建同一提交，保留失敗紀錄。

<a id="core-062"></a>

## CORE-062　將 Python 資料對照鏈延伸至 0187

W01 · Rust 核心倉，Python 3.12 比對 · 核 #173 的舊版基礎及差額 · 待驗

前置卡　[CORE-059](核心倉庫-提交級任務書-main.md#core-059)、[CORE-060](核心倉庫-提交級任務書-main.md#core-060)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)　｜　相關合併 #941、#946、#960、#965、#967

在 #173 的 0181 鎖與檢查器旁建立獨立 0187 對照，校驗 0048 起的實際鏈。空庫、既有庫、重跑和中斷續跑均對照真實 Alembic 的結構、資料及索引。

**驗收**　逐版執行 0182–0187 反例。錯前置、跨鏈同號、缺原件和意外回填須阻擋。保留 0171 和 0181 作升級輸入。

資料版次　0157、0158、0159、0160、0161、0162、0163、0164、0165、0166、0167、0168、0169、0170、0171、0172、0173、0174、0175、0176、0177、0178、0179、0180、0181、0182、0183、0184、0185、0186、0187

舊卡複核　CORE-001

**上游呼叫追蹤**　[4 個定義、4 組節點](audit/runtime-397.md#core-062)。逐條核對表內條件和本卡的候選證據。

入口　`tests/cases/CORE-062.py`　｜　[14 個主責定義](測試逐條對照-main.html#CORE-062)

案例　[E06](跨倉驗收與功能反查-main.md#e06)、[E12](跨倉驗收與功能反查-main.md#e12)、[E13](跨倉驗收與功能反查-main.md#e13)、[E15](跨倉驗收與功能反查-main.md#e15)、[E39](跨倉驗收與功能反查-main.md#e39)、[E44](跨倉驗收與功能反查-main.md#e44)、[E50](跨倉驗收與功能反查-main.md#e50)、[E69](跨倉驗收與功能反查-main.md#e69)、[E86](跨倉驗收與功能反查-main.md#e86)

功能　F34、F51

證據　delta-oracle-index.json、migration-semantic-map.json、feature-parity-baseline.json、source-coverage.json

失敗處理　停止替換，保留原件、操作鍵與故障證據。未新增寫入可退回整組已驗版本，有新寫依 CORE-043 查證和復原。

<a id="core-074"></a>

## CORE-074　Plugin API 10.0 與重構 Host 契約

W02 · Rust／Python SDK，Rust Host · 重驗舊合併 #162 · 待驗

前置卡　[CORE-059](核心倉庫-提交級任務書-main.md#core-059)、[CORE-061](核心倉庫-提交級任務書-main.md#core-061)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/plugin-development/api-10.0-migration.md)　｜　相關合併 #965

分別維護上游 Python SDK 與重構 Plugin Base 方法、方向和權限表。刪除 admission signal 型別、註冊、特徵、權限和 autonomous_declined 事件。

**驗收**　舊 9.x 及以前在 import 前拒絕，標 invalid。清單變更後重新發現、逐權待批及啟用，歷史批准不能代簽。

資料版次　0186

舊卡複核　CORE-031、CORE-044、CORE-053

**後續呼叫與驗收**　[T0005](audit/runtime-36.md#t0005)、[T0006](audit/runtime-36.md#t0006)

- 與 EXT-047 共用同一份 Echo 原包。按 manifest 審批與綁定 registrar，驗命令、工具、提示上下文和事件回呼，再停用卸載。核插件私有計數與分層設定，Echo 的匯入限制僅適用這個範例。

**全表覆核**　[逐項來源](audit/source-review.md)

- SDK 公開全域共 16 項。納入 Python 3.12 的 type 宣告，核 models.JsonScalar 的五種值、JsonValue 的遞迴陣列與字串鍵物件、observation.JsonObject 的字串鍵和值型別。分開核模組直接匯入和套件入口匯出。

入口　`tests/cases/CORE-074.py`　｜　[2 個主責定義](測試逐條對照-main.html#CORE-074)

案例　[E06](跨倉驗收與功能反查-main.md#e06)、[E15](跨倉驗收與功能反查-main.md#e15)、[E38](跨倉驗收與功能反查-main.md#e38)、[E46](跨倉驗收與功能反查-main.md#e46)、[E50](跨倉驗收與功能反查-main.md#e50)、[E65](跨倉驗收與功能反查-main.md#e65)、[E80](跨倉驗收與功能反查-main.md#e80)

功能　F06、F15、F31

證據　stable-1.4-contract-lock.json、sdk-generated-diff.json、capability-handoff-schema.json

失敗處理　停止替換，保留原件、操作鍵與故障證據。未新增寫入可退回整組已驗版本，有新寫依 CORE-043 查證和復原。

<a id="core-063"></a>

## CORE-063　按版本 42 凍結、派發與核帳 29 個內建工具

W03 · Rust 1.96.0 · 核 #173 的舊版基礎及差額 · 待驗

前置卡　[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-074](核心倉庫-提交級任務書-main.md#core-074)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/services/main_agent_contract.py)　｜　相關合併 #940、#960、#962、#961、#964、#965、#967

核對完整宣告、順序、schema、命名空間、效果、快取、參數及回傳。接上 yuki、draw 和個人命令輸入。按運行時實際可用性與插件另算指紋。

**驗收**　混入舊 Code、重名、假回條、未授權私參或重用非快取效果須失敗。以真 provider 請求和同一 dispatcher 逐工具看副作用及回讀。

資料版次　0167

舊卡複核　CORE-015、CORE-034

**上游呼叫追蹤**　[3 個定義、3 組節點](audit/runtime-397.md#core-063)。逐條核對表內條件和本卡的候選證據。

**全表覆核**　[逐項來源](audit/source-review.md)

- 核契約 42 的 29 個工具、169 個頂層欄位與 12 個工具內的 72 個巢狀欄位。依原路徑解析陣列、oneOf 及 $defs。保留原宣告次序、必填、互斥、範圍與額外欄位規則。每條路徑交可用輸入與適用反例，區分宣告、解析和執行時拒絕。

入口　`tests/cases/CORE-063.py`　｜　[86 個主責定義](測試逐條對照-main.html#CORE-063)

案例　[E01](跨倉驗收與功能反查-main.md#e01)、[E06](跨倉驗收與功能反查-main.md#e06)、[E15](跨倉驗收與功能反查-main.md#e15)、[E25](跨倉驗收與功能反查-main.md#e25)、[E27](跨倉驗收與功能反查-main.md#e27)、[E43](跨倉驗收與功能反查-main.md#e43)、[E47](跨倉驗收與功能反查-main.md#e47)、[E49](跨倉驗收與功能反查-main.md#e49)、[E55](跨倉驗收與功能反查-main.md#e55)、[E62](跨倉驗收與功能反查-main.md#e62)、[E67](跨倉驗收與功能反查-main.md#e67)、[E76](跨倉驗收與功能反查-main.md#e76)、[E78](跨倉驗收與功能反查-main.md#e78)、[E79](跨倉驗收與功能反查-main.md#e79)、[E84](跨倉驗收與功能反查-main.md#e84)

功能　F14、F15、F43、F45、F46、F49

證據　tool-contract-42.json、tool-name-retirement.json、copy-direction-cases.json、domain-source-review.json、tool-definition-delta.json

失敗處理　舊工具名稱僅供解讀歷史。未決 Code 操作保持唯讀或未知，不可映射成現行工具重跑。交 CORE-074 核對插件公開介面的相容性。

<a id="core-065"></a>

## CORE-065　模型用途、訂閱快照與 API 原生搜尋

W03 · Rust 1.96.0 · 重驗舊合併 #168 · 待驗

前置卡　[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-074](核心倉庫-提交級任務書-main.md#core-074)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/model-providers.md)　｜　相關合併 #944、#960、#961、#963、#965、#966

按請求凍結原首選、主備、能力、訂閱帳戶、費率、逐跳用量和供應商報價。處理串流中額度耗盡及舊 structured Profile。搜尋走已聲明的原生能力，直接讀頁獨立。

**驗收**　測模型改名、費率變動、舊記錄無估額、未知費用、部分已送和取消。無原生能力要報不可用，不能借其他密鑰或回落 Tavily。

**保留的回歸條件**

- 既有 fallback 測例保留。補查 ASR 的原始請求、用途、版本與計費狀態。若缺可用的查詢方法，將所需最小方法交 CORE-074 審查，未核實的購買維持 unknown。
- 同一 Profile 按 max_retries 限制額外嘗試。連線失敗、連線逾時、代理拒絕 CONNECT、等連線池逾時與未報正用量的非 504 類 5xx 才可重試。帶 native_tools 的本跳只派發一次。一般 4xx 不做傳輸重試。連線上限預設 10 秒且不超過請求逾時，僅調此值不換 revision。測 503 未報用量後又報正用量，第二次即停，第一筆仍列未知。
- 跨 Profile 只在 ModelTask 的有序備用鏈啟用。每個實體嘗試均未受理才可換跳，含上述連線類、非 504 類 5xx、401、403、429，任何正用量都阻止切換。已配置鏈的缺金鑰情形記零次物理派發。402、其他 4xx、容量不足、格式錯誤、空答與截斷不換。檢查鏈內重複、用途、結構化能力及協議。備用跳缺本次能力或容量可略過，鏈首不行。新鏈總從首項開始，保留各跳原因、總次數和最後實際派發的錯誤。
- 重排 Work 時分開驗一般限流、暫時不可用與額度用盡。前兩類須核對 physical_request_count 和 not_accepted_request_count 相等，按 2、10、30 秒退避，且不早於 Retry-After。額度耗盡的 429 與驗證失敗一般不重排。私有續接僅發原 Profile，明確未受理且該用途有其他備用時，根 Work 才能另排一次激活開公共鏈。子 Work 不複製此例外。504、讀逾時、中途斷線或已報正用量一律保留原派發證據，不自動重買。
- 聊天與插件各用自己的主 Profile 所綁的搜尋連接。舊 deepseek_anthropic 以升級讀取器保留原網址、模型和密鑰來源。自訂閘道不得按供應商品牌把密鑰送往別處。明確指定卻無效的連接回設定錯誤。read_webpage 可直接讀獲授權的歷史連結，無須本輪先搜尋。
- 明確連接前未受理可轉下一profile。送出後斷線／付費不明不得切。quota_exhausted不得當ratelimit反覆重試。Gemini STOP無parts與其他協議完成空回應合法。 模擬 401、週限、串流半斷、私有續接被拒及已執行工具。檢查原帳戶與每跳次數。管理輸出、日誌及回條不得含憑據。

資料版次　0161、0184、0185

舊卡複核　CORE-011、CORE-019、CORE-024、CORE-049

**上游呼叫追蹤**　[1 個定義、1 組節點](audit/runtime-397.md#core-065)。逐條核對表內條件和本卡的候選證據。

- 按 AgentRunner.pin_models 的路徑驗 T0359、T4259 所在工作。控制物件未持有 model_route 才從 WorkJournal 載入。已選路由在接續時沿用，另驗設定熱更、無工作及新工作。原生搜尋維持既定限制。

**後續呼叫與驗收**　[T3818](audit/runtime-36.md#t3818)

- 與 EXT-049 用兩份範例核 chat_agent、plugin_agent_session、memory_self_reflection、memory_dream，另驗可選的 image_generation。忽略 utility_structured、conversation_compaction、memory_extraction 及同名備援，不派發這三種舊用途。現有 Work 保留既定路由快照。

**全表覆核**　[逐項來源](audit/source-review.md)

- 負責 read_webpage 的 url 必填、question 選填、拒絕額外鍵、實際讀取與回條。分開驗直接讀頁與 API 原生搜尋，搜尋不可用時不轉接其他搜尋服務。EXT-082 驗打包後能從真實入口使用。

入口　`tests/cases/CORE-065.py`　｜　[225 個主責定義](測試逐條對照-main.html#CORE-065)

案例　[E03](跨倉驗收與功能反查-main.md#e03)、[E05](跨倉驗收與功能反查-main.md#e05)、[E17](跨倉驗收與功能反查-main.md#e17)、[E30](跨倉驗收與功能反查-main.md#e30)、[E31](跨倉驗收與功能反查-main.md#e31)、[E41](跨倉驗收與功能反查-main.md#e41)、[E42](跨倉驗收與功能反查-main.md#e42)、[E50](跨倉驗收與功能反查-main.md#e50)、[E56](跨倉驗收與功能反查-main.md#e56)、[E62](跨倉驗收與功能反查-main.md#e62)、[E64](跨倉驗收與功能反查-main.md#e64)、[E67](跨倉驗收與功能反查-main.md#e67)、[E77](跨倉驗收與功能反查-main.md#e77)、[E78](跨倉驗收與功能反查-main.md#e78)、[E83](跨倉驗收與功能反查-main.md#e83)

功能　F09、F11、F12、F13、F23、F44、F45、F48

證據　fallback-physical-attempts.json、quota-empty-wire.json、request-kind-coverage.json、domain-source-review.json、subscription-usage-fallback.json、profile-capabilities.json

失敗處理　配置無fallback保持原行為。已付Work凍結舊route，不從新settings重算鏈。既有unknown費用仍unknown，連接timeout不冒充整體timeout。

<a id="core-068"></a>

## CORE-068　常駐前綴與新經歷目錄

W03 · Rust 1.96.0 · 重驗舊合併 #165 · 待驗

前置卡　[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-074](核心倉庫-提交級任務書-main.md#core-074)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/memory-v2.md)　｜　相關合併 #941

保留 P1、P2.1 的權限與穩定排序。經歷接自省批次、引用原話、受眾和發布水位。為夜間提煉提供可核對的未讀切片。

**驗收**　新舊經歷混排、同時間戳、群切換及撤權後不得補掃升級前經歷，未發布內容不得提前進前綴。

**保留的回歸條件**

- P1常駐段置system穩定尾。P2.1每受眾維持最近15、至多10印象及月份計數，已歸檔不重新競爭。水位後內容放current inputs。保存來源與版本，在唯一writer原子更新集合。episodes show/set/lock/unlock/generate/apply沿owner/revision查驗。0162/0163/0165語義映射，supersedes與已忘來源聯動，UTC pending時間。不要把舊可選開關重新引回。

資料版次　0162、0163、0165、0181、0184

**上游呼叫追蹤**　[49 個定義、52 組節點](audit/runtime-397.md#core-068)。逐條核對表內條件和本卡的候選證據。

- T1022、T1025 驗自省可寫空標題，已存標題待 Dream 才進目錄。T1034 遇未知或重複別名，整批印象不動，各記一次原因，合法重試可再選。常駐選擇另驗 T1160 的 11 項拒收。
- T4643 在兩次 Dream 之間只加入重要度 5 的事實。私聊明示規則、群核心和常駐表逐值相同，選擇請求為零。T1006、T1051、T1139、T1149 在本人分訊確認後回查索引、印象和身分合併結果。

入口　`tests/cases/CORE-068.py`　｜　[117 個主責定義](測試逐條對照-main.html#CORE-068)

案例　[E08](跨倉驗收與功能反查-main.md#e08)、[E16](跨倉驗收與功能反查-main.md#e16)、[E32](跨倉驗收與功能反查-main.md#e32)、[E47](跨倉驗收與功能反查-main.md#e47)、[E50](跨倉驗收與功能反查-main.md#e50)、[E57](跨倉驗收與功能反查-main.md#e57)、[E62](跨倉驗收與功能反查-main.md#e62)、[E79](跨倉驗收與功能反查-main.md#e79)、[E81](跨倉驗收與功能反查-main.md#e81)

功能　F20、F21、F22、F46

證據　resident-prefix-by-audience.json、episode-index-state-machine.json、memory-migration-counts.json、domain-source-review.json、dream-publication-boundary.json

失敗處理　衍生目錄可從有權來源重建，原fact/episode ID不變。不能還原已忘內容。升級後舊不識字段reader不得寫。

<a id="core-064"></a>

## CORE-064　續接多根工作、被打斷的回覆和外部委派

W04 · Rust 1.96.0 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-063](核心倉庫-提交級任務書-main.md#core-063)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/main-agent-runtime.md)　｜　相關合併 #940、#945、#946、#948、#949、#951、#953、#954、#960

首次派活即落子任務事實與原鍵。區分準備遭取代、送達、待回答、完成、失聯未知。強退後依原對話明確「繼續」接回，保留原進度及既付結果。

**驗收**　兩根並行、跨人錯引、取消尚未確認和下游先完成時不誤喚醒。主迴圈失敗不能撤銷已派工作，外部空閒不能當完成。

**保留的回歸條件**

- manage_task 的 event_id 只能選本輪已見的原委託。移動要核對可見的 conversation_id 和位置版本，首移省略 previous_id。以兩則不同輸入、同名任務、重送和交錯移動驗原控制鍵。查詢 summary、messages、timeline 逐頁保留 view，依權限回傳 native_usage。
- 主項先用 send 把問題送達，再用 wait 的正整數 question_event_id 指向該事件。另驗觀察下一則訊息及子項 message_task(ask=true) 等父項回答。註冊前已到的信號不得漏掉。取代等待要取消舊綁定，同呼叫鍵不延長等待。晚到結果只更新原步驟。
- 交接中斷的插話時核對原執行的 open_event_ids、最多 400 字元的參數及完整性標記。接手者只看目前有權讀取的最近 32 筆相關回條。已做操作沿 effect_key 或 run_id 查證，不按相同文字推斷重複。
- RUNTIME_WORK_ENABLED 只管一般對話與 Host 接納新 Work。發行範本為 true，Settings 缺值為 false。各測有設定、缺值及明寫 false。關閉時已接納工作仍排程、查詢、恢復並收尾。SUBAGENTS_ENABLED 預設 true，SUBAGENT_CONCURRENCY 預設 2。關閉新委派不得抹掉既有委派或取消責任。驗 AUTOMATION_ENABLED 預設 true、輪詢 2 秒、租約 120 秒和升級保留 false。
- /ai stop 依當前會話取消可中斷工作和請求，不延伸至其他會話。另驗 /ai admin work 的分頁、指定 ID、取消與恢復，保留原版本和執行者。wait 分驗命令或子任務、同會話訊息、引用特定問題的有效回答、時間與 plugin_event。未引用的訊息不滿足指定問題。

資料版次　0158、0159、0173、0174、0175、0176、0177、0178

舊卡複核　CORE-008、CORE-012、CORE-016、CORE-017

**上游呼叫追蹤**　[28 個定義、54 組節點](audit/runtime-397.md#core-064)。逐條核對表內條件和本卡的候選證據。

- T0667 的委派記錄轉給 W 後，原父項 P 的 live 不再列 subtasks。P 可先完成，D 的結果分別送到 P 與 W 各一次。拒絕續接時還原原記錄和等待權，單純加入等待不移轉所有權。
- T0787 以父項實收結果定錨 after_result。驗首讀 0、跨頁 8、跟進 5、再續接 0。時間線只標原結果一次，晚到幀不補發，不新建操作。

**全表覆核**　[逐項來源](audit/source-review.md)

- get_tasks 核 agents 的 device、agent、session。manage_task 的 note 分 facts、unresolved 和 next_steps，每條 SourcedFact 要有 text 和非空 refs。wait 的 for 陣列逐項驗 run、message、question_event_id、seconds、at、plugin_event 六支，插件事件要有 plugin_id 和 event_type，另核可選 source。
- T1957 分 one-worker、three-workers 兩組。核巢狀本機工作與外部結果分別交回原持有人，不得跨工作領取或重複結算。

入口　`tests/cases/CORE-064.py`　｜　[640 個主責定義](測試逐條對照-main.html#CORE-064)

案例　[E03](跨倉驗收與功能反查-main.md#e03)、[E07](跨倉驗收與功能反查-main.md#e07)、[E10](跨倉驗收與功能反查-main.md#e10)、[E19](跨倉驗收與功能反查-main.md#e19)、[E25](跨倉驗收與功能反查-main.md#e25)、[E26](跨倉驗收與功能反查-main.md#e26)、[E27](跨倉驗收與功能反查-main.md#e27)、[E33](跨倉驗收與功能反查-main.md#e33)、[E35](跨倉驗收與功能反查-main.md#e35)、[E39](跨倉驗收與功能反查-main.md#e39)、[E43](跨倉驗收與功能反查-main.md#e43)、[E45](跨倉驗收與功能反查-main.md#e45)、[E48](跨倉驗收與功能反查-main.md#e48)、[E49](跨倉驗收與功能反查-main.md#e49)、[E53](跨倉驗收與功能反查-main.md#e53)、[E54](跨倉驗收與功能反查-main.md#e54)、[E62](跨倉驗收與功能反查-main.md#e62)、[E63](跨倉驗收與功能反查-main.md#e63)、[E67](跨倉驗收與功能反查-main.md#e67)、[E72](跨倉驗收與功能反查-main.md#e72)、[E74](跨倉驗收與功能反查-main.md#e74)、[E75](跨倉驗收與功能反查-main.md#e75)

功能　F07、F16、F17、F18、F40、F41、F42

證據　work-continuity.json、delegation-host-contract.json、control-commit-barriers.json、protocol-ref-gc.json、domain-source-review.json、foreground-ownership.json、delegation-review.json、prompt-cancel-move.json

失敗處理　0156 與 0158/0159 類舊資料依來源版本解碼。在途無法證明接管的native會話留原owner，unknown不當failed。新代碼 rollback 要保控制回條原鍵。

<a id="core-072"></a>

## CORE-072　QQ 路由、原平台私信與逐件出站

W04 · Rust 1.96.0 · 重驗舊合併 #171 · 待驗

前置卡　[CORE-063](核心倉庫-提交級任務書-main.md#core-063)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/platform-adapters.md)　｜　相關合併 #951、#953

依原 Bot、原生訊息及群位置處理官方和 OneBot。派活後私信優先原平台，保留引用問題、逐張圖和逐件檔案回條。

**驗收**　同人跨平台、憑據熱換、停群、第一件成功後斷線和重試。核對真實可達入口，不能複製先前成功的效果。

**保留的回歸條件**

- 憑據由單一配置owner供路由，hot swap先核新連線身份後換generation，原在途回條仍原Bot。0157官方原生定位依來源命名空間接入，未具備官方平台真樣本只留該分支待實測而保OneBot。所有平台圖片單獨成條，序列號/引用/附件handle不靠caption合併。私聊文件send_private_msg取原message_id。群file_id留在原事件，供CORE-067純呈現引用。
- OneBot 在確定帳號前核權。重連補收依原鍵、時間窗、代次及當前資格去重。隔離無群號綁定，檔案缺 URL 只回原會話補查。按平台處理整詞 @all、官方 Bot 標籤及分段上限。
- 單驗 GET /onebot/v11/snowluma/lifecycle-state 的專用 Bearer 憑據。未配置或不相符都回 401，已授權但監視器未備妥回 503，正常回 200 及當前生命週期狀態。重連追趕、失聯和有在途工作分開驗，日誌不得輸出憑據。
- SnowLuma 的反向 WebSocket 單獨驗。只有設定 ONEBOT_ACCESS_TOKEN 才註冊。/onebot/v11/snowluma/ws 有無尾斜線都通到同一入口。認證後才可占用 x-self-id。重複占用以 1008、provider_conflict 拒絕新連線，舊連線繼續服務。斷線只釋放本次連線，遲到的舊斷線不得清除新連線。補收上限預設 3600 秒，測邊界與重複事件。
- /ai off、/ai on 只在無額外參數時縮寫為本群停用和啟用。停群後只讓符合條件的真人超管在原平台、現行 Presence、原群執行 current enable。拒絕機器人、自發訊息、錯群、舊連線及本機客戶端冒充。核對重啟、重送及恢復後首條訊息，停群期間不補派。Presence 註冊、解綁、轉移、接入資格與啟停各按對應能力驗。
- 另驗 deploy/snowluma.sh 的映像名稱簡寫與 enable、start、stop、restart、disable、status、logs。啟用要檢查 Bot 與網關接入。單獨起停不能重啟其他服務，停用後保留 QQ 資料，日誌行數預設 200。
- SnowLuma 的設定檔輸出位置和反向連線網址由啟動程序交付。外部畫面服務分驗 `SNOWLUMA_VNC_HOST`、`SNOWLUMA_VNC_PORT`，未指定埠使用 5900。內建部署與外部閘道分開驗。
- 同Bot憑據更換不接納舊連線晚到事件。官方Bot與OneBot相似ID不碰撞。文字/圖片/文字拆3個效果，中圖unknown不得整包重送。停用群後插件命令/新發送也拒。 重連補收與實時訊息相遇只接納一次。群成員探測無答覆保留未知。長文本不得把溢出全部塞入最後一段。 文字送達、圖片未送不得同報成功。重接後依子操作查實，已確認圖片不重發，未確認圖片不生成回聲。

[逐路由責任](audit/api-operations.json)　2 項。

資料版次　0157

舊卡複核　CORE-004、CORE-009、CORE-013、CORE-056

**上游呼叫追蹤**　[5 個定義、7 組節點](audit/runtime-397.md#core-072)。逐條核對表內條件和本卡的候選證據。

**後續呼叫與驗收**　[T2408](audit/runtime-36.md#t2408)、[T3802](audit/runtime-36.md#t3802)

- 與 EXT-040 驗 OneBot 寫檔。networks.wsClients 只替換首個名為 yuki 的客戶端並刪除同名重複項，沒有時追加，保留其他項目與設定。預設目標 ws://bot:8080/onebot/v11/snowluma/ws，重連間隔缺值、空白或解析失敗用 5000 毫秒，整數下限 1000。無效 JSON 或層級型別錯誤不得覆寫。核臨時檔替換、POSIX 0600、設定目錄歸屬和失敗清理，再用獨立連線驗服務。

**全表覆核**　[逐項來源](audit/source-review.md)

- send 按 target 核人、空間、對話及綁定。file 分驗 path、artifact_id、device、name，sticker 核必填 goal 與可選 emotion。核對實際收件人、檔案來源、失敗與重送回條。
- 逐一核 SnowLuma 的資料根、QQ 執行檔、Hook 執行目錄與 WebUI 容器埠。分開記錄預設、覆蓋、缺檔、容器埠與宿主映射結果。

入口　`tests/cases/CORE-072.py`　｜　[252 個主責定義](測試逐條對照-main.html#CORE-072)

案例　[E01](跨倉驗收與功能反查-main.md#e01)、[E02](跨倉驗收與功能反查-main.md#e02)、[E03](跨倉驗收與功能反查-main.md#e03)、[E21](跨倉驗收與功能反查-main.md#e21)、[E22](跨倉驗收與功能反查-main.md#e22)、[E34](跨倉驗收與功能反查-main.md#e34)、[E38](跨倉驗收與功能反查-main.md#e38)、[E58](跨倉驗收與功能反查-main.md#e58)、[E61](跨倉驗收與功能反查-main.md#e61)、[E62](跨倉驗收與功能反查-main.md#e62)、[E63](跨倉驗收與功能反查-main.md#e63)、[E64](跨倉驗收與功能反查-main.md#e64)、[E66](跨倉驗收與功能反查-main.md#e66)、[E67](跨倉驗收與功能反查-main.md#e67)、[E74](跨倉驗收與功能反查-main.md#e74)、[E78](跨倉驗收與功能反查-main.md#e78)

功能　F04、F05、F06、F07、F14、F19、F41、F45

證據　credential-switch-races.json、qq-native-namespace.json、image-part-effects.json、disabled-group-denials.json、domain-source-review.json、snowluma-reconnect.json

失敗處理　保既有雙Bot designated-ingress裁決，不猜跨Bot指紋。失敗換鍵不漂移原sender。新秘密不能進artifact。相容舊payload需按固定schema識別而非靜默改參數。

<a id="core-066"></a>

## CORE-066　前綴壓縮與多模態窗口

W05 · Rust 1.96.0 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/conversation-compact.md)　｜　相關合併 #939

在同鏈用量和 P、E 預檢上保留已配對工具尾。影像幀數預設 32，anthropic_messages 取設定值與 20 的較小值。扣除固定輸入，再按觀察組核幀數和位元組。

**驗收**　測剛好到限、加一、多輪看圖、未配對結果與硬上限。回放時和下一筆模型請求比對順序、估值與剩餘預算。

**保留的回歸條件**

- 同鏈用上筆 Main 實際輸入量加本地估值變化判定軟觸發，無用量改用本地估值。P 的切點不得越過未覆蓋事件或觸發訊息。先算 P 後下一請求大小，含可移植的私有尾。無法降到觸發值以下就評估 E。兩者都不行且仍可容納，繼續本輪。手動和硬容量不套用此軟預檢。
- 重組 D 只接已配對且可安全轉換的工作。保留最近工具鍵、原回條、未結束的子項 ID 與預算。穩定材料沿上次前綴，動態結果保留實際時間。回條滿窗仍能復用前綴。未配對或已付未知先復原，不改寫原請求。比較下一次正常 Main 實際送出的內容。
- /ai compact 可附使用者指定的壓縮重點。分驗手動與自動觸發、群內拒權、失敗及沒有可壓內容。核覆蓋水位、原文可追溯及下一次組裝，命令本身不得造成重複送出。
- 三組軟觸發分別只能買 P、只能買 E、兩者都不買。另測手動、硬容量、原生續接、回條滿窗、早到插話與已付未知。不得跨激活沿用舊估值或跳過硬容量。

資料版次　0172

舊卡複核　CORE-020、CORE-021、CORE-022、CORE-023

**上游呼叫追蹤**　[6 個定義、7 組節點](audit/runtime-397.md#core-066)。逐條核對表內條件和本卡的候選證據。

- T2039、T0359 經 request_image_limit 和 _excess。只要兩項容量都夠就不移圖。超限從最新整組往回累計，新觀察可用全額，已見組以兩倍累計量比對餘額。任一項超限就用回讀提示取代該組，保留配對及引用，下一輪沿實際送出的版本接續。

**後續呼叫與驗收**　[T2033](audit/runtime-36.md#t2033)、[T2034](audit/runtime-36.md#t2034)

- T2033 的 Gemini、Responses 反例都要保留。改變鍵順序及間距，Gemini 在 parts 加 cache_control，Responses 在頂層加 prompt_cache_key。兩份請求去快取標記及排序後的協議單元相同，原始位元組仍不同。另按 T2028 經正式序列化器，以獨立編碼逐位元組核對離線 HTTP 收件內容，分開驗首次差異、同快照冷回放與未配對工具僅在原鏈追加。不得據此推算供應商快取命中或費用。
- T2034 從完整 Work 樹快照按 (updated, effect_key) 取最新回條，樣本視窗只有 k1、k2 仍要找出 k3。再核 execution_evidence → effect_window 在同一讀交易驗租約、取最近 32 筆及所有未決項，按 effect_key 去重，另回未決鍵集合。用前後兩次更新之間到達的回條驗快照互不污染。

入口　`tests/cases/CORE-066.py`　｜　[163 個主責定義](測試逐條對照-main.html#CORE-066)

案例　[E04](跨倉驗收與功能反查-main.md#e04)、[E13](跨倉驗收與功能反查-main.md#e13)、[E18](跨倉驗收與功能反查-main.md#e18)、[E33](跨倉驗收與功能反查-main.md#e33)、[E62](跨倉驗收與功能反查-main.md#e62)、[E63](跨倉驗收與功能反查-main.md#e63)、[E85](跨倉驗收與功能反查-main.md#e85)

功能　F07、F16、F50

證據　compact-p-first.json、work-d-rebase.json、next-main-prefix.json、capacity-estimator.json、domain-source-review.json

失敗處理　不重簽舊compact receipts或已付請求。未符合D前件保原continuation。D不回放工具、不把隱私尾放公共前綴。

<a id="core-069"></a>

## CORE-069　人物畫像、事實及證據鏈

W05 · Rust 1.96.0 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-068](核心倉庫-提交級任務書-main.md#core-068)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/memory-v2.md)　｜　相關合併 #941、#942

分離公私畫像、話題版本、fact_id 和原文引用。逐條判定明確要求記住、修正與人工鎖。處理具名本人、群成員和 SELF。

**驗收**　第三人代言、猜測別名、無效 ID 或失權原話不可產生本人事實。單組出錯不能抹掉其他組或既有正式記憶。

**保留的回歸條件**

- 保存發布前畫像版本、名單和順序。替代事實在發布前不能借舊 ID 提前顯示。只保留當前有權查看的證據。
- 畫像可並行開發。整合時先讀 CORE-064 實際落地的版本，若已占用 0073，僅將未發布的畫像遷移及關聯測例移至下一個空號，預期為 0074。測試庫如已套用不同內容的同號遷移，先拒絕並另立前向修復，禁止改寫歷史。
- `save_memory.target` 分別只給 `person_id`、`space_id` 或 `self=true`。拒絕空物件、多個目標、未知欄位及 self=false。自主 SELF 寫入只限自己的記憶，核對原證據與 quote。`edit_memory.invalidate` 使事實失效並保留記錄，與實體刪除及忘記本人分案。

資料版次　0164、0166、0181

舊卡複核　CORE-026

**上游呼叫追蹤**　[21 個定義、24 組節點](audit/runtime-397.md#core-069)。逐條核對表內條件和本卡的候選證據。

- T1103 驗錯誤只推進嘗試時間、同內容只換簽名、重排升版。T1104、T1123 用缺 facts 引用觸發 schema_validation，附帶缺項只修一次。兩次都要計入呼叫，再錯保留既有內容、版本和簽名。九字話題可正常發布。
- T4638 的未知別名、引用別名、重複和空白話題各跑一次。一次公開請求後，保留已核實條目且問題話題不落庫，更新 attempted_at、considered_signature 仍為空，留待後續處理，不登記整份畫像拒絕。

**全表覆核**　[逐項來源](audit/source-review.md)

- save_memory 的 target 要且只能命中 person_id、space_id、self 其中一支。分驗未指定、衝突及越權，回讀時核歸屬與寫入次數。

入口　`tests/cases/CORE-069.py`　｜　[91 個主責定義](測試逐條對照-main.html#CORE-069)

案例　[E08](跨倉驗收與功能反查-main.md#e08)、[E16](跨倉驗收與功能反查-main.md#e16)、[E32](跨倉驗收與功能反查-main.md#e32)、[E35](跨倉驗收與功能反查-main.md#e35)、[E47](跨倉驗收與功能反查-main.md#e47)、[E50](跨倉驗收與功能反查-main.md#e50)、[E57](跨倉驗收與功能反查-main.md#e57)、[E67](跨倉驗收與功能反查-main.md#e67)、[E81](跨倉驗收與功能反查-main.md#e81)、[E82](跨倉驗收與功能反查-main.md#e82)

功能　F20、F21、F22、F47

證據　profile-visibility.json、profile-history-topics.json、fact-evidence-redaction.json、domain-source-review.json

失敗處理　0164/0166語義轉換不把private畫像擴成public。舊人物核心集只做可查來源，不能由名字猜owner。

<a id="core-071"></a>

## CORE-071　SELF、排程與意外中止通知

W05 · Rust 1.96.0 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-064](核心倉庫-提交級任務書-main.md#core-064)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/main-agent-runtime.md)　｜　相關合併 #951、#962

按本人和操作權限制管理工具。保留看門狗唯讀檢查、主動私聊與故障通知，區分正常等待、被取代、容量事件和意外失敗。

**驗收**　無可用入口、已通知、重啟、失權、通知自身失敗不得循環派發或越權補發。查時間線和接收者回條。

**保留的回歸條件**

- 0160/0168分開遷移，選擇主動私聊目的地時沿用既有路由，執行時核收件人權限。看門狗唯讀探測不購買模型。主動私聊報告輪只准有權讀取及向目前私聊 send，可含表情。改送其他目標回 permission_denied，其他寫入回 report_only_source，工作控制回 work_control_unavailable。不得自動取消工作。failed→cancelled固定superuser_abandoned。逐一核對七項條件，A1原actor與root均啟用且當前超管。A2 principal_kind=person、origin=user_message、trigger_event_id非空。A3本人private同人族。A4 Main且lease.work_id及current均空。A5 target仍failed且動作cancel。A6當前lease有效。A7先比較observed revision（未讀過用writer現讀revision）再核failed，競態回version_conflict。只在原local路徑找不到目標時走此分支，writer內再核A1/A5/A6/A7，不新增目標owner限制。新SELF不限群。角色名呼叫與@沿同授權鏈，關閉普通參與停止無consumer維護。
- 私聊插件通知與自主喚醒以當前私聊對方的有效權限執行。區分一般排程、子任務預設與 SELF 週期喚醒。一次性安排在暫停中結束後不得再跑，預檢被阻不增加 max_runs。移除誤報的協議清理告警。
- WATCHDOG_CHECK_INTERVAL_SECONDS 預設 300 秒，0 表示關閉檢查。只向已核准主動入口的對象報告。以未設、明設 0、自訂間隔和 SELF 獨立開關交叉驗證。
- 逐一驗 after、once、daily、weekly、interval。核秒數、帶時區的絕對時間、時分、週一到週日、次數上限和重新啟動。建立或修改要有完整目標與觸發器，收到 id 和 confirmation=persisted 才確認保存。建立不提前執行，到期以建立者當前權限重驗。工具的完整定義限建立者或超管，聊天 automation 只操作本人任務。completed 和 archive 讀相同歷史。
- 建立和修改排程都須有完整 goal 與 trigger。`after`、`interval` 驗秒數，`once` 驗含 UTC 偏移的絕對時間，`daily` 和 `weekly` 驗時分及每週的 1–7 星期值。更新時 name、max_runs 省略表示保留，明示 null 分別清除名稱、解除次數限制。上限按累計次數算。建立當下不先執行，回讀 id 及 `confirmation=persisted` 才認定保存。
- 無群SELF仍可明選。SELF 週期喚醒預設零派發。同故障不重報。工具失敗僅成結果不毀輪。非本人直接私聊、非當前超管、舊revision任一條不符均不能跨範圍放棄failed。 禁止借通知取得超管特權或變更 A1–A7。真人重投不得打斷已在執行的同一輪。

資料版次　0160、0168

舊卡複核　CORE-018

**上游呼叫追蹤**　[13 個定義、15 組節點](audit/runtime-397.md#core-071)。逐條核對表內條件和本卡的候選證據。

**全表覆核**　[逐項來源](audit/source-review.md)

- manage_schedule 按 trigger 核五種形狀。after 與 interval 的 seconds 至少 1，once 的 local_datetime 帶時差，daily 與 weekly 核時分和可選時區，weekly 還需非空 weekdays 且每項為 1 至 7。越界、缺欄或混入另一支的欄位不得新增排程。

入口　`tests/cases/CORE-071.py`　｜　[218 個主責定義](測試逐條對照-main.html#CORE-071)

案例　[E07](跨倉驗收與功能反查-main.md#e07)、[E15](跨倉驗收與功能反查-main.md#e15)、[E44](跨倉驗收與功能反查-main.md#e44)、[E50](跨倉驗收與功能反查-main.md#e50)、[E53](跨倉驗收與功能反查-main.md#e53)、[E54](跨倉驗收與功能反查-main.md#e54)、[E57](跨倉驗收與功能反查-main.md#e57)、[E58](跨倉驗收與功能反查-main.md#e58)、[E62](跨倉驗收與功能反查-main.md#e62)、[E63](跨倉驗收與功能反查-main.md#e63)、[E67](跨倉驗收與功能反查-main.md#e67)、[E75](跨倉驗收與功能反查-main.md#e75)、[E84](跨倉驗收與功能反查-main.md#e84)

功能　F18、F19、F42、F49

證據　self-and-watchdog.json、abandon-seven-facts.json、proactive-delivery-dedup.json、domain-source-review.json

失敗處理　不自動補喚醒停機期間時鐘。不把failed當可重跑。存量watchdog只按上游初始化規則記首次通知，不洗掉原Work。

<a id="core-073"></a>

## CORE-073　Client rev21 的身份、設備授權與安裝端

W05 · Rust 1.96.0 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)　｜　相關合併 #943、#946、#952、#967

按人、裝置、安裝端、任務與入口分離驗權。加入 computer-access 與 updates 三態操作。完整訪問、收件目錄、Agent 分享及安裝端更新分別核准。

**驗收**　換人、換裝置、撤銷、過期領取及普通成員要求更新服務端均驗拒絕。原生憑據和安裝命令留在安裝端。

**保留的回歸條件**

- 提供由 Rust writer 核對的身份、事件、入口、裝置、角色及設定方法。保留來源 UUID、原子 ACK、自行接納旗標與已撤銷裝置刪除規則。管理資格不得代替本人授權，超管身分不隨人物合併轉授。
- 將 0178 移動限制在同人有效私聊的個人根。previous_id 比對位置版本，原 source、已接納發送和指定目標不變。輸入、移動、取消三種命令各保原比較條件。
- 跨倉明定 0180 實例、機主、受授 Person 及 grant ID 的關係。核心提供 Person、會話與 Work 驗權和清除義務。EXT-011 持實例、分享授權及派發前複核。群內候選只供選擇。實際核准、撤銷、晚到及衝突由原 owner 回條證明。
- 分開驗公開資料、本人操作與管理。SOUL 原文讀寫和重載、角色資料與頭像修改、SELF 安排清單及伺服器電腦詳情只給目前有資格的超管。本人安排仍按原建立者，不能用管理身份接管他人權利。
- /ai whoami 只能查發送人且不帶參數。私聊 /ai link 簽發 10 分鐘一次性綁定碼，帶碼時核原平台、真人帳號與連線快照。另驗安裝器和 deploy/pair.sh 的 24 小時 Desktop 配對碼，不能混用兩種流程。人物、Binding、Presence 分開核授權。人物更名、合併、停用、授撤超管以及綁定移交後重讀實際身份。
- `/ai link` 不帶碼和帶一個碼使用不同分支。核原生私聊、當前 Bot 連線、原發送者和交易寫入前的再次核權。多個參數回用法，群聊、其他 Bot 及已失效的接收身份不得簽發或認領。對 `/ai whoami` 另驗不接受代查參數。
- 只刪已撤銷chat device。刪後原event/receipt仍可查且不能恢復token。connector token不可用chat route，管理資格不得借用本人電腦控制權。requestUUID重投只一input。 移到他人或群聊、移動子項、舊 previous_id、同鍵改參數、借管理身分操作共享畫面，均須拒絕。

資料版次　0178、0179、0180、0183、0187

舊卡複核　CORE-006、CORE-007、CORE-033

**上游呼叫追蹤**　[7 個定義、24 組節點](audit/runtime-397.md#core-073)。逐條核對表內條件和本卡的候選證據。

**全表覆核**　[逐項來源](audit/source-review.md)

- find_contacts 的 target 逐項驗 person_id、space_id、conversation_id、binding_id。get_members 核後三項。對照兩者的可見資料、群資格、拒權及無相符結果。

入口　`tests/cases/CORE-073.py`　｜　[148 個主責定義](測試逐條對照-main.html#CORE-073)

案例　[E01](跨倉驗收與功能反查-main.md#e01)、[E02](跨倉驗收與功能反查-main.md#e02)、[E07](跨倉驗收與功能反查-main.md#e07)、[E10](跨倉驗收與功能反查-main.md#e10)、[E12](跨倉驗收與功能反查-main.md#e12)、[E21](跨倉驗收與功能反查-main.md#e21)、[E26](跨倉驗收與功能反查-main.md#e26)、[E28](跨倉驗收與功能反查-main.md#e28)、[E29](跨倉驗收與功能反查-main.md#e29)、[E37](跨倉驗收與功能反查-main.md#e37)、[E40](跨倉驗收與功能反查-main.md#e40)、[E45](跨倉驗收與功能反查-main.md#e45)、[E48](跨倉驗收與功能反查-main.md#e48)、[E49](跨倉驗收與功能反查-main.md#e49)、[E50](跨倉驗收與功能反查-main.md#e50)、[E63](跨倉驗收與功能反查-main.md#e63)、[E66](跨倉驗收與功能反查-main.md#e66)、[E67](跨倉驗收與功能反查-main.md#e67)、[E70](跨倉驗收與功能反查-main.md#e70)、[E71](跨倉驗收與功能反查-main.md#e71)

功能　F03、F07、F08、F10、F14、F28、F29、F38、F39

證據　client-rev21-domain-contract.json、device-delete-history.json、credential-purpose-matrix.json、domain-source-review.json、move-grant-authority.json

失敗處理　停止替換，保留原件、操作鍵與故障證據。未新增寫入可退回整組已驗版本，有新寫依 CORE-043 查證和復原。

<a id="core-067"></a>

## CORE-067　事件、摘要、編輯和回覆歸因

W06 · Rust 1.96.0 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-066](核心倉庫-提交級任務書-main.md#core-066)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/conversation-compact.md)　｜　相關合併 #945、#950

保留單一事件來源、插話順序和摘要覆蓋邊界。標示新訊息取代的準備中回答，檔案修改事件只保存必要內容與取回位置。

**驗收**　大型多次修改、事件重播、答案引用及已送失聯不得複製整份新舊檔、重送或漏掉未讀內容。

**保留的回歸條件**

- 覆蓋內事件、轉寫及歸屬改變才撤銷相應檢查點。越過覆蓋點後補讀，連發時有新訊息插入也按會話順序發布。單純提及按普通訊息渲染。
- /ai new 在當前會話切換歷史窗口，原聊天帳本與長期記憶仍在。群內 new 和 compact 須複核超管。read_chat 無篩選預設當前會話，有篩選才查獲准範圍。until 不含端點，around 只取指定內部事件與鄰文，不混游標、排序或其他篩選。合併轉發只展第一層。
- `read_chat` 的跨會話篩選只計 query、author、has、platform、scope、since、until。分開驗只改排序、頁長與上下文。`around` 定位單筆內部事件，不接受同時指定其他篩選、cursor 或 order，修改 limit 不增加命中。合併轉發只展開第一層，附件用外層事件和 attachment 序號回讀。時間範圍含起點、不含終點。

資料版次　0169、0170、0171、0172

舊卡複核　CORE-014

**上游呼叫追蹤**　[6 個定義、6 組節點](audit/runtime-397.md#core-067)。逐條核對表內條件和本卡的候選證據。

- T0463 所經 _current_reply 在合併等待結束後按同一對話重讀被引事件。若已失效，清除引用文字、分段和附件。沒有帳內引用 ID 時保留入站快照。另驗等待期間編輯、遺忘和跨對話同名事件。

**全表覆核**　[逐項來源](audit/source-review.md)

- read_chat 分驗 target 的 person_id、space_id、conversation_id、binding_id 和 operation_id。核各種定位的實際讀取範圍、衝突及拒權，不得靠換定位讀取別人的紀錄。

入口　`tests/cases/CORE-067.py`　｜　[254 個主責定義](測試逐條對照-main.html#CORE-067)

案例　[E04](跨倉驗收與功能反查-main.md#e04)、[E18](跨倉驗收與功能反查-main.md#e18)、[E33](跨倉驗收與功能反查-main.md#e33)、[E55](跨倉驗收與功能反查-main.md#e55)、[E62](跨倉驗收與功能反查-main.md#e62)、[E63](跨倉驗收與功能反查-main.md#e63)、[E67](跨倉驗收與功能反查-main.md#e67)、[E73](跨倉驗收與功能反查-main.md#e73)、[E75](跨倉驗收與功能反查-main.md#e75)、[E85](跨倉驗收與功能反查-main.md#e85)

功能　F07、F14、F16、F42、F50

證據　pure-event-bytes.json、projection-invalidation.json、file-quote-identity.json、paid-journal-invariance.json、domain-source-review.json

失敗處理　回退 0171 只會建立空表，不能還原刪除的選擇。已有新寫時需使用相容的讀取器或向前修復，呈現規則變動要使受影響的快取失效。

<a id="core-070"></a>

## CORE-070　可讀候選、長查詢與向量模板

W06 · Rust 1.96.0 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-069](核心倉庫-提交級任務書-main.md#core-069)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/memory-v2-retrieval.md)　｜　相關合併 #683、#941

先核讀權再做 CJK、詞頻、IDF 和向量融合。保留長查詢、單字及版本話題回查。模板 v2 保留數字，明示 v1 遮蔽 5 至 20 位數字。

**驗收**　以日期、金額、訂單號與無權噪音比排序。模板或模型切換隔離舊向量，不重複索引，無向量時仍可用文字。

**保留的回歸條件**

- 沿當期上游的查詢側1/2/3字組、候選池IDF、字段權重及人名候選。刪舊向量分檔，不建立常駐倒排或另引詞典服務。先按授權形成候選再算詞法統計，保既有embedding、freshness、exact來源。具體公式/常數由本卡釘源碼轉錄並對拍，CORE-062僅供頂層能力與通用fixture，不自編新排名。移除生產專用離線評估腳本及舊short-query fallback開關不等於刪測試。
- 無 embedding 時支援以 memory_key 與正文詞項餘弦提供 Dream 同分區鄰居。與混合搜尋分開驗證。
- `search_memory` 未指定 target 時查所有獲准範圍，當前群或提及不自動縮小範圍。明示 `person_id`、`space_id`、`self=true` 分開測，只接受單一目標。對同一資料核關鍵詞、時間邊界與 fact_id 讀權，撤權後不可從續頁或證據繞過。
- 短中文精確詞不能被向量分檔壓沒。私有候選不得進IDF母數。只改候選順序不改tie結果。空query列舉與fact_id回查不誤走相似排序。 向量未啟用或連接未配置仍可分組。同義舊事實可入簇，跨私域同文資料不可入簇。

資料版次　0166

舊卡複核　CORE-028、CORE-029

**跨卡核對**　[上游執行期對照](audit/runtime-397.md)

- 與 CORE-069 共驗 T4638、T1123。召回只讀當前可見的已驗證條目和已接受話題。問題話題不參與排名，九字合法話題不能按舊長度例子丟棄。

**全表覆核**　[逐項來源](audit/source-review.md)

- search_memory 省略 target 時搜尋可讀範圍，不按當前群或提及自動縮小。有指定時逐一驗 person_id、space_id、self=true 的互斥限制，核可見範圍、空結果及錯誤。對照與 save_memory 使用同一目標時的回讀。

入口　`tests/cases/CORE-070.py`　｜　[52 個主責定義](測試逐條對照-main.html#CORE-070)

案例　[E08](跨倉驗收與功能反查-main.md#e08)、[E16](跨倉驗收與功能反查-main.md#e16)、[E32](跨倉驗收與功能反查-main.md#e32)、[E47](跨倉驗收與功能反查-main.md#e47)、[E62](跨倉驗收與功能反查-main.md#e62)、[E67](跨倉驗收與功能反查-main.md#e67)、[E82](跨倉驗收與功能反查-main.md#e82)

功能　F20、F22、F47

證據　cjk-ranking-oracle.json、candidate-acl-idf.json、retrieval-resource-delta.json、domain-source-review.json

失敗處理　可回退排序演算法，讀權不能回退。保留已付提煉與向量結果，按原鍵查證。

<a id="core-075"></a>

## CORE-075　從經歷及原話提煉長期記憶

W06 · Rust 1.96.0，Python 3.12 離線驗證 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[CORE-069](核心倉庫-提交級任務書-main.md#core-069)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/migrations/versions/0182_memory_distill.py)　｜　相關合併 #683、#941、#942、#947

把原抽取卡改為經歷提煉的 Rust 校驗、來源鎖、去重、寫入和存量品質審閱。與自省、Dream 共享引用和發布語義，保護明示記憶。

**驗收**　無本人原話、來源哈希改變、撤權、過期寫入者或虛構編號拒寫。驗 dry-run 與逐項套用，移除按小時抽取、歷史補掃與舊重建路由。

資料版次　0182、0184

舊卡複核　CORE-027

入口　`tests/cases/CORE-075.py`　｜　[15 個主責定義](測試逐條對照-main.html#CORE-075)

案例　[E08](跨倉驗收與功能反查-main.md#e08)、[E16](跨倉驗收與功能反查-main.md#e16)、[E47](跨倉驗收與功能反查-main.md#e47)、[E57](跨倉驗收與功能反查-main.md#e57)、[E81](跨倉驗收與功能反查-main.md#e81)、[E82](跨倉驗收與功能反查-main.md#e82)

功能　F21、F22、F47

證據　episode-distill-parity.json、reviewed-quality-plan.json、schema-retry-bounds.json

失敗處理　隔離無效候選與來源，保留正式記憶和原結算。

<a id="core-040"></a>

## CORE-040　核對 Rust 核心切片的正確性與成本

W07 · Rust 1.96.0，Python 3.12 僅驗證／離線對賬 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[CORE-070](核心倉庫-提交級任務書-main.md#core-070)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/releases/v4.2.1.md)

以本次上游 SHA 作 A1，同樹單一差分作 B1，Rust 切片作 C1。固定資料、時間、能力、故障和預算。逐項比對 29 工具、記憶、喚醒與路由。

**驗收**　先驗可見輸出、權限、狀態、外送及費用。任何缺能力、漏回條、以舊服務代答的樣本不得計入速度優勢。

舊卡複核　CORE-002

入口　`tests/cases/CORE-040.py`　｜　以跨倉情境和本倉實測驗收

案例　[E13](跨倉驗收與功能反查-main.md#e13)、[E33](跨倉驗收與功能反查-main.md#e33)

功能　F37

證據　slice-decision.json

失敗處理　撤下不可比的結果，保留原始樣本、失敗和計量，補齊輸出才重測。

<a id="core-076"></a>

## CORE-076　遺忘涵蓋經歷、技能、裝置和晚到結果

W07 · Rust 1.96.0 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[CORE-070](核心倉庫-提交級任務書-main.md#core-070)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/memory-v2-lifecycle.md)　｜　相關合併 #941

盤點各資料持有者、索引、畫像、工作區參照、個人命令設定及插件資料，按原可刪範圍傳遞清除並阻斷遲到寫入。

**驗收**　離線持有者、過期快照及已購預覽重現時先拒讀再清除，分列不可由本端刪除的外部副本，保留無正文效果鍵。

**保留的回歸條件**

- 沿已完成CORE-030/052補來源依賴，不再建平行隱私框架。先核source epoch再寫衍生層。投影、向量、profile/topic/index/quote及插件暫存逐owner對賬。共享blob分邏輯拒讀與最後有權引用後實體回收。歷史hash回條去內容保留，不拿不可逆hash當可讀私料。
- 補入待發布的舊標題、畫像版本、群名單、移動位置、分享引用、撤銷後回呼、裝置流和影片暫存。授權紀錄由 EXT-011 清除並回覆。
- 本人無參數執行 /ai forgetme 先取得範圍和編號。原請求人另發「确认 N」匹配後才執行。核刪除人物、記憶、成員關係與可歸屬事件，回覆不重新入帳。另驗管理者指名刪除的獨立能力、晚到外部結果及匯入不能復活已清資料。
- 以唯一合成canary放進private profile/topic/episode index/quote/排隊trace。forget後各reader與延後apply都不得再讀。離線owner不回ACK必顯待清，不能總體PASS。 在發布、移動與撤權交錯時執行 forget。重啟和舊快照查詢都不能讀回敏感內容。

資料版次　0171、0173、0180、0181

舊卡複核　CORE-030、CORE-052

**跨卡核對**　[上游執行期對照](audit/runtime-397.md)

- T1006、T1051、T1139、T1149 的 ResidentScene.forget 都先取預覽，再由同一人發確認。分驗只預覽、錯號、他人確認、同訊夾帶指令、合法確認及晚到回呼。未確認前不得清除資料或停止工作。

入口　`tests/cases/CORE-076.py`　｜　[41 個主責定義](測試逐條對照-main.html#CORE-076)

案例　[E06](跨倉驗收與功能反查-main.md#e06)、[E09](跨倉驗收與功能反查-main.md#e09)、[E28](跨倉驗收與功能反查-main.md#e28)、[E32](跨倉驗收與功能反查-main.md#e32)、[E46](跨倉驗收與功能反查-main.md#e46)、[E47](跨倉驗收與功能反查-main.md#e47)、[E53](跨倉驗收與功能反查-main.md#e53)、[E57](跨倉驗收與功能反查-main.md#e57)、[E63](跨倉驗收與功能反查-main.md#e63)、[E65](跨倉驗收與功能反查-main.md#e65)、[E81](跨倉驗收與功能反查-main.md#e81)

功能　F07、F20、F22、F28、F31、F35

證據　v4-erasure-closure.json、late-callback-denials.json、offline-owner-obligations.json

失敗處理　forget不可回滾復活。舊reader必接遮蔽層或停止提供。未連線是待確認，不宣稱已不存在。

<a id="core-041"></a>

## CORE-041　按原版讀取身份、會話、經歷及正式記憶

W08 · Rust 1.96.0，Python 3.12 僅驗證／離線對賬 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-076](核心倉庫-提交級任務書-main.md#core-076)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

對一致副本依真實 revision 匯入，保留時間、原鍵、人物綁定、群、受眾、遺忘與引用。核 0182 邊界與 0184 技能版本。

**驗收**　重導不新增，孤立引用單列。舊抽取、重建資料和舊群評分禁止重新入隊或取得寫權。

資料版次　0157、0162、0164、0169、0170、0172、0173、0181

舊卡複核　CORE-057

**上游呼叫追蹤**　[27 個定義、34 組節點](audit/runtime-397.md#core-041)。逐條核對表內條件和本卡的候選證據。

入口　`tests/cases/CORE-041.py`　｜　[61 個主責定義](測試逐條對照-main.html#CORE-041)

案例　[E12](跨倉驗收與功能反查-main.md#e12)、[E34](跨倉驗收與功能反查-main.md#e34)、[E35](跨倉驗收與功能反查-main.md#e35)、[E44](跨倉驗收與功能反查-main.md#e44)、[E69](跨倉驗收與功能反查-main.md#e69)

功能　F34

證據　import-identity-diff.json、schema-0187-reconciliation.json

失敗處理　原庫唯讀。缺少身分對照或遮蔽失效時，凍結該次映射及其所有下游匯入。

<a id="core-042"></a>

## CORE-042　移交 Work、付費與未決效果

W09 · Rust 1.96.0，Python 3.12 僅驗證／離線對賬 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-041](核心倉庫-提交級任務書-main.md#core-041)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

按原操作鍵移交工作樹、等待、外部委派、已付預覽、訂閱帳戶快照、安裝端領取與未知結果。

**驗收**　送出後斷線、已付未落帳、撤權及遲到回條，先查原結果。不得重購、重畫、重派或盲目重裝。

**保留的回歸條件**

- 冷恢復按派發的 metadata.input_ids 結清已送入的 staged 輸入，晚到交辦另開新鏈。單有舊喚醒、完成通知或缺輸入鍵的殘缺日誌，不足以重新購買。分驗 work_response_not_persisted、work_journal_corrupt 和未證實的暫存記錄取消。
- 原 paid response 有兼容 reader 才可接純 DB 收尾。舊不透明未知不被當待執行。已確認 1/3 部分送不重送。指紋無法證明列未接管。 同一事件兩根工作各有已付工具。取消其一後重導兩次，另一根、已受理投遞和未知帳單必須相同。

資料版次　0158、0167、0174、0175、0176、0178、0185

舊卡複核　CORE-010

入口　`tests/cases/CORE-042.py`　｜　[2 個主責定義](測試逐條對照-main.html#CORE-042)

案例　[E12](跨倉驗收與功能反查-main.md#e12)、[E15](跨倉驗收與功能反查-main.md#e15)、[E34](跨倉驗收與功能反查-main.md#e34)、[E42](跨倉驗收與功能反查-main.md#e42)、[E44](跨倉驗收與功能反查-main.md#e44)、[E69](跨倉驗收與功能反查-main.md#e69)

功能　F34

證據　import-execution-diff.json、work-ownership-import.json

失敗處理　停止有疑義的續接，保留每跳預算和去內容回條。未知與已付款均不得重發。

<a id="core-054"></a>

## CORE-054　插件私有會話與核准邊界

W10 · Rust 1.96.0，Python 3.12 僅驗證／離線對賬 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-042](核心倉庫-提交級任務書-main.md#core-042)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

核對每個插件 namespace、原序號、訊息身份、隔離存儲、會話和權限。區分可讀歷史及允許新執行的清單。

**驗收**　舊批准、已失效 API、亂序或跨插件存取都不能取得新執行權。發現新版後核原設定和審計。

**保留的回歸條件**

- 兩插件有同外顯號、含已忘作者。連跑兩次不多一條、不呼叫模型。缺原 owner 或原操作只列不可認領。

舊卡複核　CORE-051

入口　`tests/cases/CORE-054.py`　｜　[15 個主責定義](測試逐條對照-main.html#CORE-054)

案例　[E06](跨倉驗收與功能反查-main.md#e06)、[E12](跨倉驗收與功能反查-main.md#e12)、[E60](跨倉驗收與功能反查-main.md#e60)、[E65](跨倉驗收與功能反查-main.md#e65)

功能　F31

證據　isolated-session-import.json

失敗處理　無法確認 namespace 或讀權時隔離該會話，保留原序號與撤銷狀態，不回灌主會話。

<a id="core-043"></a>

## CORE-043　單一寫入者接管與復原

W13 · Rust 1.96.0，Python 3.12 僅驗證／離線對賬 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-041](擴展倉庫-提交級任務書-main.md#ext-041)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

按同一切點凍結舊寫入者，核三倉鎖、資料水位、插件和環境後交接。先演練失敗回退，再覆蓋切換後已有新寫的情況。

**驗收**　缺 WAL、第二個寫入者、遺忘或新付款阻止盲回滾。保留增量及查證鍵，驗向前修復或可讀新格式的接管端。

**保留的回歸條件**

- 在隔離副本驗一次有未合併 WAL 的資料庫。先停原寫入者，再保存同一時點的庫、實際存在的 WAL／SHM、設定及卷，核最後交易、完整性與外鍵。缺失仍有未合併提交的 WAL 應中止。乾淨關閉後無旁檔須另判。演練遷移超時、接管後有新訊息、遺忘和已付效果，回退不得使舊終態失效。
- 切換中斷、舊程序自啟、重跑導入、切換後兩筆消息/一個 unknown。外部假台計數不增、新資料與刪除均不逆轉，舊端不得拿同一 writer。 在包含有效授權的 0180 以上資料上嘗試退回 0179 必須阻止。斷線或部分切換時不得同時派發。

舊卡複核　CORE-005

**上游呼叫追蹤**　[4 個定義、5 組節點](audit/runtime-397.md#core-043)。逐條核對表內條件和本卡的候選證據。

入口　`tests/cases/CORE-043.py`　｜　[55 個主責定義](測試逐條對照-main.html#CORE-043)

案例　[E12](跨倉驗收與功能反查-main.md#e12)、[E34](跨倉驗收與功能反查-main.md#e34)、[E35](跨倉驗收與功能反查-main.md#e35)、[E39](跨倉驗收與功能反查-main.md#e39)、[E44](跨倉驗收與功能反查-main.md#e44)、[E62](跨倉驗收與功能反查-main.md#e62)

功能　F34

證據　handoff-rehearsal.json

失敗處理　無新寫才可交還舊寫入者。已有新寫、付款、授權變更或遺忘時只用已驗相容讀取器或前向修復。

<a id="core-046"></a>

## CORE-046　同能力、同結果的跨倉成本

W16 · Rust 1.96.0，Python 3.12 僅驗證／離線對賬 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-040](核心倉庫-提交級任務書-main.md#core-040)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[EXT-045](擴展倉庫-提交級任務書-main.md#ext-045)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/releases/v4.2.1.md)

對同一候選組按能力和用例分層計冷暖耗時、資源、成功交付、外部請求及實際或未知成本。

**驗收**　故障、模擬、舊服務代答、跳過付費或平台項分開報告，空白價格不算零。任何結果不等價即停止宣稱替代。

舊卡複核　CORE-055

入口　`tests/cases/CORE-046.py`　｜　以跨倉情境和本倉實測驗收

案例　[E13](跨倉驗收與功能反查-main.md#e13)、[E68](跨倉驗收與功能反查-main.md#e68)

功能　F37

證據　tco-report.json

失敗處理　缺少同等能力或費用覆蓋時撤下節省結論，按原版本保留失敗組與原始量測。

<a id="core-047"></a>

## CORE-047　依完整證據決定可否切換

W17 · Rust 1.96.0，Python 3.12 僅驗證／離線對賬 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-046](核心倉庫-提交級任務書-main.md#core-046)、[CORE-043](核心倉庫-提交級任務書-main.md#core-043)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/releases/v4.2.1.md)

對齊三倉 SHA、二進位、設定、契約、測試參數、資料切點、升退版與 60 GB 連續記錄。輸出可交付清單和缺項主責。

**驗收**　任一缺證、過時快照、未核對的真實入口或未結算風險皆保留阻擋。簽收只適用同組候選，不自動部署。

[逐路由責任](audit/api-operations.json)　2 項。

**跨卡核對**　[上游執行期對照](audit/runtime-397.md)

- 核對上游 397 項轉入的 400 個定義及 573 組節點。舊編號、別名和跨卡共驗均不另計。以目前三倉候選重驗效果和回條。T0144、T0344 保留原生實測缺口，禁止挪用上游結果或替換模型。

**後續呼叫與驗收**　[T2940](audit/runtime-36.md#t2940)、[T2033](audit/runtime-36.md#t2033)、[T3794](audit/runtime-36.md#t3794)

- 將 36 組原節點、38 組獨立關聯測試及 24 次受控檢查分開留證，禁止合併成同一次呼叫或重複計入原 573 組。T2003、T2940、T3801、T4051 按節點摘要和各軸參數值交證，勿把 pytest 的整體序號填入每一軸。腳本退出、實際設定值及後續服務回條分欄驗。

**全表覆核**　[逐項來源](audit/source-review.md)

- 同一組三倉候選逐筆交 7,912 項結果。原 7,808 個 ID 一個也不能少。對照 4,787 個定義、8,173 個上游節點摘要及平台額外節點，逐組核回條。21 個原生代理定義各自要實測證據。缺允許的環境就標待驗，禁止以跳過、離線替身或上游通過補數。

入口　`tests/cases/CORE-047.py`　｜　以跨倉情境和本倉實測驗收

案例　[E13](跨倉驗收與功能反查-main.md#e13)、[E22](跨倉驗收與功能反查-main.md#e22)、[E24](跨倉驗收與功能反查-main.md#e24)、[E39](跨倉驗收與功能反查-main.md#e39)、[E44](跨倉驗收與功能反查-main.md#e44)、[E50](跨倉驗收與功能反查-main.md#e50)、[E66](跨倉驗收與功能反查-main.md#e66)、[E67](跨倉驗收與功能反查-main.md#e67)、[E68](跨倉驗收與功能反查-main.md#e68)

功能　F30、F37

證據　release-decision.json 另交 `public-feature-results.json` 和 `full-feature-verdict.json`。

失敗處理　撤回未驗證組合的切換建議，保留可查的舊摘要。已有新寫的實例按 CORE-043 復原。
