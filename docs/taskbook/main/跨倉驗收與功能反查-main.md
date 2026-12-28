# 功能反查與跨倉驗收 · main

[總任務書](Yuki-多語言重構總任務書-main.md) · [開工順序](任務順序與續作判定-main.md) · [上游核對](上游差異與契約-main.md) · [功能與案例](跨倉驗收與功能反查-main.md) · [測試查詢](測試逐條對照-main.html)

51 條使用路徑對應 86 組驗收。E01–E68 沿用情境編號，按本版條件執行。E69–E86 補本次變動。狀態均為待驗。來源、主責與跨倉協作見 [功能表](audit/public-coverage.json) 和 [案例表](audit/e2e-matrix.json)。

每次用同一組候選，記來源、操作者、初始資料、故障注入點、實際輸出、原操作鍵、前後狀態、外送次數、費用和恢復結果。以去識別化證據保留成功與失敗。真實外部測試須另有授權。無法執行時，記未驗原因和影響的功能。

## 從使用者動作反查

| 編號 | 使用路徑及上游來源 | 要核對的結果 | 主責卡及首驗情境 | 案例 | 協作卡 |
| --- | --- | --- | --- | --- | --- |
| F01 | [首次安裝與升級](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/install.md) | 從空目錄、現有卷和中斷後的舊部署各跑一次。核安裝、同庫升級、持久資料、診斷與重啟。 | EXT-040 · E44 | [E24](#e24)、[E30](#e30)、[E34](#e34)、[E39](#e39)、[E44](#e44)、[E66](#e66) | [EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-042](擴展倉庫-提交級任務書-main.md#ext-042)、[EXT-044](擴展倉庫-提交級任務書-main.md#ext-044)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005) |
| F02 | [成品與隨附操作](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/scripts/build_release_bundle.py) | 兩種包逐項開箱。完整執行初始配對、重新取碼、QQ 管理、環境準備及遷移。 | EXT-082 · E66 | [E66](#e66) | [EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-027](擴展倉庫-提交級任務書-main.md#ext-027)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004) |
| F03 | [個人配對與跨平台身份](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/services/client_link.py) | 私聊連結、首次裝置配對和帳號關聯分案。錯人、錯入口、失效、重用與合併後重連均查原人。 | CORE-073 · E02 | [E02](#e02)、[E10](#e10)、[E21](#e21)、[E22](#e22)、[E63](#e63) | [CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-015](擴展倉庫-提交級任務書-main.md#ext-015)、[EXT-052](擴展倉庫-提交級任務書-main.md#ext-052)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002) |
| F04 | [QQ 與 SnowLuma](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/platform-adapters.md) | 驗收發、原生提及、引用、撤回、開停群、換帳號與反向連線補收。未選網關不影響其他平台。 | CORE-072 · E01 | [E01](#e01)、[E03](#e03)、[E34](#e34)、[E38](#e38)、[E63](#e63) | [CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-081](擴展倉庫-提交級任務書-main.md#ext-081) |
| F05 | [Telegram、飛書與 Lark](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/platform-adapters.md) | 各平台獨立發訊、回覆、撤回或明確報不支援。切換憑據、更新游標、重連與關群不重送。 | EXT-004 · E01 | [E01](#e01)、[E03](#e03)、[E12](#e12)、[E21](#e21)、[E38](#e38)、[E63](#e63) | [EXT-004](擴展倉庫-提交級任務書-main.md#ext-004)、[EXT-068](擴展倉庫-提交級任務書-main.md#ext-068)、[EXT-069](擴展倉庫-提交級任務書-main.md#ext-069)、[EXT-081](擴展倉庫-提交級任務書-main.md#ext-081)、[EXT-062](擴展倉庫-提交級任務書-main.md#ext-062)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072) |
| F06 | [停止舊群聊評分](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/semantic-participation.md) | 沒有本地評分和退役事件。舊包導入前拒絕，更新後再審權。直接呼叫與正常開放群回應仍可用。T1318 對照未授權的 401 與已授權的控制器狀態。啟用、工作執行中和設定錯誤分欄核實。 | EXT-080 · E80 | [E01](#e01)、[E07](#e07)、[E12](#e12)、[E44](#e44)、[E63](#e63)、[E64](#e64)、[E80](#e80) | [CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[CORE-074](核心倉庫-提交級任務書-main.md#core-074)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-054](擴展倉庫-提交級任務書-main.md#ext-054)、[EXT-068](擴展倉庫-提交級任務書-main.md#ext-068)、[EXT-069](擴展倉庫-提交級任務書-main.md#ext-069)、[EXT-080](擴展倉庫-提交級任務書-main.md#ext-080) |
| F07 | [聊天指令與短入口](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/services/commands/help.py) | 使用真實入站和回覆通道核對每個命令，保留現行身份與原事件。未授權的寫入不得生效。 | EXT-039 · E63 | [E63](#e63) | [CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-066](核心倉庫-提交級任務書-main.md#core-066)、[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048) |
| F08 | [操作員與聊天管理](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/admin-api.md) | 按入口核身份、能力、撤權、命令版本和原回條。診斷讀取與正文查看分權，禁止舊管理頁登入。 | EXT-039 · E50 | [E22](#e22)、[E50](#e50)、[E61](#e61)、[E63](#e63)、[E64](#e64) | [EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073) |
| F09 | [環境、設定與變更歷史](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/admin/config_registry.py) | 核啟動設定與運行中覆蓋的優先序、別名、限制、明寫值、歷史、回退及生效時點。 | EXT-039 · E62 | [E44](#e44)、[E62](#e62)、[E64](#e64) | [EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-074](擴展倉庫-提交級任務書-main.md#ext-074) |
| F10 | [角色、頭像與 SOUL](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/operations/soul-deployment-20261022.md) | 新裝使用發版預設，升級保留手改檔案。驗更名、頭像、原文讀寫、重載、撤權和衝突。 | EXT-038 · E30 | [E12](#e12)、[E30](#e30)、[E50](#e50)、[E62](#e62)、[E63](#e63) | [EXT-038](擴展倉庫-提交級任務書-main.md#ext-038)、[EXT-058](擴展倉庫-提交級任務書-main.md#ext-058)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073) |
| F11 | [模型連接與安裝探測](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/model-providers.md) | 逐預設驗四種主協議、能力、首次請求、探測無回應及設定存取。保留已明選的連接。 | EXT-040 · E41 | [E17](#e17)、[E30](#e30)、[E41](#e41)、[E42](#e42)、[E61](#e61) | [CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-030](擴展倉庫-提交級任務書-main.md#ext-030)、[EXT-031](擴展倉庫-提交級任務書-main.md#ext-031) |
| F12 | [訂閱、備用與用量](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/model-providers.md) | 登入、續期、登出、每週額度和備用切換。逐實體嘗試核使用量，結果不明時不再購買。 | CORE-065 · E31 | [E17](#e17)、[E31](#e31)、[E42](#e42)、[E50](#e50)、[E56](#e56) | [CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005) |
| F13 | [原生搜尋與直接讀頁](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/application/modules/web.py) | 搜尋只走具備能力的模型 API。核引用、用量、回條、能力缺失及直接讀頁。Tavily 零派發、零新費用。 | CORE-065 · E05 | [E05](#e05)、[E44](#e44)、[E62](#e62)、[E64](#e64)、[E67](#e67) | [CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-074](擴展倉庫-提交級任務書-main.md#ext-074)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047) |
| F14 | [普通聊天、引用與撤回](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/chat-history.md) | 核原作者、當前群、收件人、事件及分段回條，驗連發次序、已編輯和已撤回內容。 | CORE-072 · E21 | [E01](#e01)、[E03](#e03)、[E18](#e18)、[E21](#e21)、[E38](#e38)、[E55](#e55)、[E67](#e67)、[E73](#e73) | [CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-081](擴展倉庫-提交級任務書-main.md#ext-081) |
| F15 | [工具清單與大結果](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/tool-results.md) | 按配置讀實際工具清單。每項逐動作派發，驗大結果句柄、分頁、過期、權限及未知結果恢復。 | CORE-063 · E67 | [E06](#e06)、[E15](#e15)、[E55](#e55)、[E67](#e67) | [CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-074](核心倉庫-提交級任務書-main.md#core-074)、[EXT-042](擴展倉庫-提交級任務書-main.md#ext-042) |
| F16 | [短記錄與長上下文](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/workspace/short_state.py) | 跨會話讀三個短記錄槽，驗到期和刪除。另驗自動與手動壓縮、已覆蓋範圍、喚醒前綴和重啟。 | CORE-064 · E03 | [E03](#e03)、[E04](#e04)、[E18](#e18)、[E33](#e33)、[E67](#e67) | [CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-066](核心倉庫-提交級任務書-main.md#core-066)、[CORE-067](核心倉庫-提交級任務書-main.md#core-067) |
| F17 | [多工作、插話與任務移動](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/main-agent-runtime.md) | 一訊多目標、補充、引用回答、已讀與未讀插話、跨入口移動、暫停和取消都查原執行與交付位置。 | CORE-064 · E49 | [E07](#e07)、[E25](#e25)、[E26](#e26)、[E27](#e27)、[E49](#e49)、[E53](#e53)、[E67](#e67)、[E73](#e73) | [CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002) |
| F18 | [等待、排程與自動化](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/services/automation_commands.py) | 逐條驗觸發、時區、立即執行、修改、歷史、停用及重啟。到期重驗建立者權限，已付或已送效果不重做。 | CORE-064 · E07 | [E07](#e07)、[E21](#e21)、[E54](#e54)、[E60](#e60)、[E63](#e63)、[E67](#e67) | [CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047) |
| F19 | [SELF、主動私聊與看門狗](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/main-agent-runtime.md) | 驗事故解除、無群、自主喚醒、當前私聊對象授權、目的地限制及失敗工作恢復。 | CORE-071 · E58 | [E07](#e07)、[E53](#e53)、[E54](#e54)、[E58](#e58) | [CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072) |
| F20 | [記憶、偏好與證據](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/memory-v2-retrieval.md) | 寫入後當天能查，查詢跨人物與群仍按權限。直取、修正、偏好、失效、刪除與原證據分別驗。 | CORE-068 · E08 | [E08](#e08)、[E09](#e09)、[E16](#e16)、[E47](#e47)、[E63](#e63)、[E67](#e67) | [CORE-068](核心倉庫-提交級任務書-main.md#core-068)、[CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-070](核心倉庫-提交級任務書-main.md#core-070)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076) |
| F21 | [Dream、自省與發布](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/memory-v2-lifecycle.md) | 有無向量分組，核漏跑、補跑、批次領取、畫像與目錄同步發布。已付續跑不重買，遺忘即時生效。 | EXT-033 · E32 | [E12](#e12)、[E32](#e32)、[E47](#e47)、[E54](#e54)、[E57](#e57)、[E60](#e60)、[E63](#e63)、[E81](#e81) | [EXT-033](擴展倉庫-提交級任務書-main.md#ext-033)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)、[EXT-055](擴展倉庫-提交級任務書-main.md#ext-055)、[EXT-061](擴展倉庫-提交級任務書-main.md#ext-061)、[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079)、[CORE-068](核心倉庫-提交級任務書-main.md#core-068)、[CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075) |
| F22 | [經歷至正式記憶](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/memory-v2.md) | 新經歷按原文核人，輪替處理。單組失敗可越過，提煉與合併共享呼叫額度。發布後水位才前進，已購不重買。 部分話題無效時保留已驗證項待處理。新增事實本身不直接改常駐名單。T4643 新增重要度 5 的事實後，私聊明示規則、群核心及常駐表均不變，未發選擇請求。 | CORE-075 · E81 | [E08](#e08)、[E12](#e12)、[E47](#e47)、[E57](#e57)、[E61](#e61)、[E63](#e63)、[E81](#e81) | [CORE-068](核心倉庫-提交級任務書-main.md#core-068)、[CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-070](核心倉庫-提交級任務書-main.md#core-070)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033)、[EXT-034](擴展倉庫-提交級任務書-main.md#ext-034)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)、[EXT-055](擴展倉庫-提交級任務書-main.md#ext-055)、[EXT-060](擴展倉庫-提交級任務書-main.md#ext-060)、[EXT-061](擴展倉庫-提交級任務書-main.md#ext-061)、[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079) |
| F23 | [圖片、影片、轉寫與表情](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/chat-media-workspace.md) | 核真實原件、引用、MPO、影片與抽幀、語音、表情收藏及已送附件回讀。無像素不宣稱已看。 | EXT-030 · E11 | [E11](#e11)、[E12](#e12)、[E30](#e30)、[E38](#e38)、[E41](#e41)、[E67](#e67) | [EXT-030](擴展倉庫-提交級任務書-main.md#ext-030)、[EXT-031](擴展倉庫-提交級任務書-main.md#ext-031)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032)、[EXT-056](擴展倉庫-提交級任務書-main.md#ext-056)、[EXT-081](擴展倉庫-提交級任務書-main.md#ext-081)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065) |
| F24 | [檔案與工作區](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/chat-media-workspace.md) | 三種來源逐一複製及核摘要。核跨設備、沙箱 PDF 抽字、續傳、撤權、遺忘和故障後原鍵回讀。 | EXT-021 · E59 | [E11](#e11)、[E12](#e12)、[E43](#e43)、[E59](#e59)、[E67](#e67) | [EXT-020](擴展倉庫-提交級任務書-main.md#ext-020)、[EXT-021](擴展倉庫-提交級任務書-main.md#ext-021)、[EXT-031](擴展倉庫-提交級任務書-main.md#ext-031)、[EXT-053](擴展倉庫-提交級任務書-main.md#ext-053)、[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077) |
| F25 | [持久環境與命令](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/operations/persistent-environment.zh-CN.md) | 三檔環境各驗可用能力、持久檔案、PTY、背景程序、重啟政策與清理，區分本人電腦和 Yuki 環境。 | EXT-020 · E43 | [E11](#e11)、[E20](#e20)、[E43](#e43)、[E44](#e44)、[E59](#e59)、[E67](#e67) | [EXT-020](擴展倉庫-提交級任務書-main.md#ext-020)、[EXT-021](擴展倉庫-提交級任務書-main.md#ext-021)、[EXT-053](擴展倉庫-提交級任務書-main.md#ext-053)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)、[EXT-014](擴展倉庫-提交級任務書-main.md#ext-014) |
| F26 | [瀏覽器、畫面與控制](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/operations/persistent-environment.zh-CN.md) | 核分頁、原生畫面、座標、顯示器、控制租約、休眠喚醒、快照及還原。設備不支援時不換目標。 | EXT-076 · E20 | [E20](#e20)、[E40](#e40)、[E43](#e43)、[E67](#e67) | [EXT-022](擴展倉庫-提交級任務書-main.md#ext-022)、[EXT-076](擴展倉庫-提交級任務書-main.md#ext-076)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050)、[EXT-014](擴展倉庫-提交級任務書-main.md#ext-014) |
| F27 | [連接器、代理與多設備](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/packages/yuki-agent-connector/src/yuki_agent_connector/cli.py) | 驗協議 5、舊版連接、新能力、實例探索、插話、模型指定、離線未執行、重啟及同一操作的唯一回條。 | EXT-075 · E23 | [E10](#e10)、[E12](#e12)、[E19](#e19)、[E23](#e23)、[E27](#e27)、[E45](#e45)、[E48](#e48)、[E49](#e49)、[E51](#e51) | [EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-014](擴展倉庫-提交級任務書-main.md#ext-014)、[EXT-051](擴展倉庫-提交級任務書-main.md#ext-051)、[EXT-070](擴展倉庫-提交級任務書-main.md#ext-070)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)、[DESK-003](桌面端倉庫-提交級任務書-main.md#desk-003) |
| F28 | [按人分享與機主批准](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md) | 發布、接收、續接、待批、撤權和原生停止分開測。業務提問只交發起人，撤權後不轉發遲到正文。 | CORE-073 · E28 | [E28](#e28)、[E40](#e40)、[E48](#e48)、[E49](#e49)、[E51](#e51) | [CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005) |
| F29 | [個人端、ACP 與事件流](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md) | 驗個人 SDK、命令列、編輯器 ACP 和多入口 outbox。活動流、歷史分頁、重連和權限失效分案。 | EXT-016 · E29 | [E10](#e10)、[E12](#e12)、[E21](#e21)、[E22](#e22)、[E26](#e26)、[E29](#e29)、[E61](#e61) | [EXT-015](擴展倉庫-提交級任務書-main.md#ext-015)、[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[EXT-018](擴展倉庫-提交級任務書-main.md#ext-018)、[EXT-052](擴展倉庫-提交級任務書-main.md#ext-052)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073) |
| F30 | [HTTP、串流與健康](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/main.py) | 131 個操作逐路由驗成功及適用錯誤。另查三個 GET、三個 WebSocket、別名及公開探針。T1317 核歷史查詢受阻時的公開回應，管理詳情另驗。 | EXT-046 · E22 | [E22](#e22)、[E34](#e34)、[E37](#e37)、[E39](#e39)、[E40](#e40)、[E50](#e50)、[E70](#e70)、[E71](#e71) | [EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)、[EXT-044](擴展倉庫-提交級任務書-main.md#ext-044)、[CORE-047](核心倉庫-提交級任務書-main.md#core-047)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002) |
| F31 | [Plugin API 10.0 與 SDK](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/plugin-development/api-10.0-migration.md) | 驗原導入名、註冊、調用時序、事件資料、授權、回傳與出錯行為。SDK 測試替身另驗。改寫範例、保留舊 Host 或僅有協議表均不合格。逐項驗兩個包入口共 27 個匯出和模組內 16 個公開常數或型別別名。用實包匯入 JsonScalar、JsonValue 與 JsonObject，核遞迴值。 | CORE-074 · E65 | [E06](#e06)、[E09](#e09)、[E12](#e12)、[E46](#e46)、[E60](#e60)、[E65](#e65) | [CORE-054](核心倉庫-提交級任務書-main.md#core-054)、[CORE-074](核心倉庫-提交級任務書-main.md#core-074)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-027](擴展倉庫-提交級任務書-main.md#ext-027)、[EXT-045](擴展倉庫-提交級任務書-main.md#ext-045)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[EXT-066](擴展倉庫-提交級任務書-main.md#ext-066)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)、[EXT-074](擴展倉庫-提交級任務書-main.md#ext-074)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082) |
| F32 | [訂閱監控](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/plugins/subscription-monitor/README.md) | 驗命令、短入口、首次基線與顯式回放、篩選、持久去重、通知對象、停用和故障恢復。 | EXT-027 · E52 | [E07](#e07)、[E12](#e12)、[E52](#e52)、[E63](#e63)、[E65](#e65)、[E66](#e66) | [EXT-027](擴展倉庫-提交級任務書-main.md#ext-027)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[EXT-059](擴展倉庫-提交級任務書-main.md#ext-059) |
| F33 | [桌面安裝與跨版本](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md) | 核 Desktop #124、rev21、按人共享、按安裝端更新、本機與 SSH 託管，回接舊端按能力降級。 | DESK-005 · E24 | [E22](#e22)、[E23](#e23)、[E24](#e24)、[E29](#e29)、[E36](#e36)、[E37](#e37)、[E40](#e40)、[E45](#e45)、[E70](#e70)、[E71](#e71)、[E86](#e86) | [DESK-001](桌面端倉庫-提交級任務書-main.md#desk-001)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[DESK-003](桌面端倉庫-提交級任務書-main.md#desk-003)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[EXT-044](擴展倉庫-提交級任務書-main.md#ext-044)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078) |
| F34 | [遷移、接管與退回](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md) | 逐持有者在一致副本重導兩次，核兩條版本鏈、唯一寫入者、已付回條、原授權及新寫入後回退。 | CORE-062 · E69 | [E12](#e12)、[E34](#e34)、[E35](#e35)、[E39](#e39)、[E44](#e44)、[E69](#e69) | [CORE-041](核心倉庫-提交級任務書-main.md#core-041)、[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[CORE-043](核心倉庫-提交級任務書-main.md#core-043)、[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[EXT-041](擴展倉庫-提交級任務書-main.md#ext-041)、[EXT-051](擴展倉庫-提交級任務書-main.md#ext-051)、[EXT-052](擴展倉庫-提交級任務書-main.md#ext-052)、[EXT-053](擴展倉庫-提交級任務書-main.md#ext-053)、[EXT-054](擴展倉庫-提交級任務書-main.md#ext-054)、[EXT-055](擴展倉庫-提交級任務書-main.md#ext-055)、[EXT-056](擴展倉庫-提交級任務書-main.md#ext-056)、[EXT-057](擴展倉庫-提交級任務書-main.md#ext-057)、[EXT-058](擴展倉庫-提交級任務書-main.md#ext-058)、[EXT-059](擴展倉庫-提交級任務書-main.md#ext-059)、[EXT-060](擴展倉庫-提交級任務書-main.md#ext-060)、[EXT-061](擴展倉庫-提交級任務書-main.md#ext-061)、[EXT-062](擴展倉庫-提交級任務書-main.md#ext-062)、[EXT-066](擴展倉庫-提交級任務書-main.md#ext-066) |
| F35 | [資料清除與歷史讀取](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/memory-v2.md) | 本人清除、卸載與再匯入後，正文和已失效權限不得復活。歷史 Code 只保留上游允許回查的回條。 | CORE-076 · E09 | [E09](#e09)、[E12](#e12)、[E15](#e15)、[E46](#e46)、[E57](#e57) | [CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-041](擴展倉庫-提交級任務書-main.md#ext-041)、[EXT-045](擴展倉庫-提交級任務書-main.md#ext-045)、[EXT-057](擴展倉庫-提交級任務書-main.md#ext-057)、[EXT-074](擴展倉庫-提交級任務書-main.md#ext-074) |
| F36 | [建置與套件交付](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/releases/v4.2.1.md) | 核三倉實際建置、容量、平台、工具鎖及各套件來源。候選與上游使用不同摘要，原包驗證不能替代實裝。 | CORE-059 · E14 | [E14](#e14)、[E36](#e36)、[E65](#e65)、[E66](#e66)、[E79](#e79) | [CORE-059](核心倉庫-提交級任務書-main.md#core-059)、[CORE-060](核心倉庫-提交級任務書-main.md#core-060)、[CORE-061](核心倉庫-提交級任務書-main.md#core-061)、[EXT-071](擴展倉庫-提交級任務書-main.md#ext-071)、[EXT-072](擴展倉庫-提交級任務書-main.md#ext-072)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)、[DESK-001](桌面端倉庫-提交級任務書-main.md#desk-001) |
| F37 | [成本與完整替代判定](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/releases/v4.2.1.md) | 先證同能力與同結果，再計成本。逐項核缺件、失敗、模擬、舊服務與外部待測，分開判定單項與整組。 | CORE-047 · E68 | [E13](#e13)、[E33](#e33)、[E68](#e68) | [CORE-040](核心倉庫-提交級任務書-main.md#core-040)、[CORE-046](核心倉庫-提交級任務書-main.md#core-046)、[CORE-047](核心倉庫-提交級任務書-main.md#core-047)、[EXT-042](擴展倉庫-提交級任務書-main.md#ext-042)、[EXT-044](擴展倉庫-提交級任務書-main.md#ext-044)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005) |
| F38 | [託管更新](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/client_api/http.py) | 每端自行選擇。服務端限超管私聊且已託管。核 sync、claim、result 和原安裝端回條，未知不可當成功或自動重裝。 | EXT-040 · E70 | [E70](#e70) | [CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[EXT-052](擴展倉庫-提交級任務書-main.md#ext-052)、[EXT-070](擴展倉庫-提交級任務書-main.md#ext-070)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082) |
| F39 | [收件與取回](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md) | 只允許指定根內操作。撤銷、禁用、路徑跳脫和無能力設備拒絕。0.10.12 驗收件，.13 起驗取回，.14 驗回條。 | EXT-014 · E71 | [E71](#e71) | [CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[DESK-003](桌面端倉庫-提交級任務書-main.md#desk-003)、[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)、[EXT-014](擴展倉庫-提交級任務書-main.md#ext-014)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078) |
| F40 | [委派、批准、共享取消](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/releases/v4.2.1.md) | 登記先於等待，重連續原單。批准列表只載摘要。未確認取消維持未確認，機主操作回條決定終態。T0787 即使委派資料列已是 cancelled，使用者仍要看見「已要求停止，那台电脑还没确认停下」的含義。 | CORE-064 · E72 | [E72](#e72) | [CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075) |
| F41 | [提問和原入口](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/releases/v4.2.1.md) | 只喚醒對應工作。時間線標示等待與答案，私信優先派活平台。核飛書原生回條。 | CORE-064 · E74 | [E74](#e74) | [CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[EXT-081](擴展倉庫-提交級任務書-main.md#ext-081) |
| F42 | [明示續接與失敗通知](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/main-agent-runtime.md) | 分清被取代、意外終止、完成和未知。只續原工作，按原入口告知，失敗不連鎖取消或再次購買。 本機也支援 on_finish。離線延遲關閉、未綁工作及保留結果未確認分驗，勿套用舊端一律拒絕規則。T4528 保持 waiting 到重連，只關閉原 run 一次。T4529 在 exec 前拒絕無工作歸屬的 close。T4530 驗 unknown、uncertain=true、pending=true。 | CORE-064 · E75 | [E75](#e75) | [CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[EXT-018](擴展倉庫-提交級任務書-main.md#ext-018)、[EXT-020](擴展倉庫-提交級任務書-main.md#ext-020)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075) |
| F43 | [命令私參](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/services/commands/secrets.py) | 只在本機指定操作交付，日誌及落庫輸出遮蔽原值。驗原文入口與私密命令的區別，說明平台和檔案留存風險。核工作身分、原工作與步驟名稱的注入及繼承清理，禁止跨工作殘留。 | EXT-020 · E76 | [E76](#e76) | [CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[EXT-020](擴展倉庫-提交級任務書-main.md#ext-020)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039) |
| F44 | [模型私聊接入](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/services/commands/model_secrets.py) | 缺參回原任務。按明示用途改一項，保存不試投，不按前綴猜測。付費探測須有獨立授權，切換失敗維持舊主備。cancel 與 use 分別驗無暫存和無有效目標的用法提示，均不寫入或試投。另核權限不足及敏感輸入遮蔽。 | EXT-049 · E77 | [E77](#e77) | [CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049) |
| F45 | [生成、改圖與選圖](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_draw_e2e.py) | 一般聊天者可按配置請求。先看後送，慢請求不阻塞。費用按實報，未知不填零、不重畫。 | EXT-032 · E78 | [E78](#e78) | [CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-031](擴展倉庫-提交級任務書-main.md#ext-031)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-056](擴展倉庫-提交級任務書-main.md#ext-056) |
| F46 | [手冊及技能](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/skills/__init__.py) | 辨識版本、退休與恢復。未批只供本人私聊。外部文字先預覽來源和全文再另訊確認，不能把內容當執行權限。 | EXT-048 · E79 | [E79](#e79) | [CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-068](核心倉庫-提交級任務書-main.md#core-068)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082) |
| F47 | [模板、診斷與品質維護](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/memory-v2-retrieval.md) | v2 保留數字，明示 v1 核遮蔽邊界。無權候選不影響排名，FTS 及向量維護不可重新啟動舊歷史重建。 | CORE-070 · E82 | [E82](#e82) | [CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-070](核心倉庫-提交級任務書-main.md#core-070)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)、[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079) |
| F48 | [模型設定與帳戶快照](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md) | 保留該次估額、實報費用和原首選。缺 tools 可啟動聊天，錯誤用途派發前攔下，主備能力都符合才選 text_json。T3818 以兩份範例另注入 utility_structured、conversation_compaction、memory_extraction 及其備援，各名稱只警告一次。合法的結構化 Profile 保留，空備援表省略，下一次授權儲存才變更原檔。 | CORE-065 · E83 | [E83](#e83) | [CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-030](擴展倉庫-提交級任務書-main.md#ext-030)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049) |
| F49 | [管理命令與 148 個設定](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/services/commands/catalog.py) | yuki、聊天、CLI 和 API 對同操作核同一結果。危險操作須本人另訊確認。已存、運行、缺能力分列，退役鍵不可重啟。201 個管理命令分驗 53 項本人當輪、9 項本人當輪且另訊確認及 139 項依一般規則授權的操作。 | EXT-039 · E84 | [E84](#e84) | [CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049) |
| F50 | [多輪圖片窗口](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/chat-media-workspace.md) | 扣除固定圖片，核幀數及位元組兩項餘額。未超限就保留。超限從最新組倒算，新觀察可用全額，已見組按累計量的兩倍判定。整組移出並留回讀提示。核下一請求沿用實際送出版本、快取前綴、引用順序和工具配對。 | CORE-066 · E85 | [E85](#e85) | [CORE-066](核心倉庫-提交級任務書-main.md#core-066)、[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[EXT-031](擴展倉庫-提交級任務書-main.md#ext-031)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032) |
| F51 | [部署與首次環境重建](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md) | 核部署物與安裝端清單，校驗失敗先停。快照成功才重建，工作區和軟體保留，暫存清空且中斷命令不重播。升級後再查 /livez、執行身分與 Manager 的實際狀態。失效 socket 必須失敗，正常查詢只讀狀態，不建立新工作。 | EXT-077 · E86 | [E86](#e86) | [CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-053](擴展倉庫-提交級任務書-main.md#ext-053)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082) |

## 故障注入和通過條件

<a id="e01"></a>

### E01　入站去重與停群恢復

**主責**　CORE-072

同文同秒兩則、雙 Bot、提交前斷線、ACK 遺失、Telegram 游標與飛書分片。停用群後嘗試恢復。

**通過條件**　每則保留原生來源。只觀察的事件不進主迴圈。停用群只接納獲授權的恢復命令。

[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-004](擴展倉庫-提交級任務書-main.md#ext-004)、[EXT-068](擴展倉庫-提交級任務書-main.md#ext-068)、[EXT-069](擴展倉庫-提交級任務書-main.md#ext-069)、[EXT-081](擴展倉庫-提交級任務書-main.md#ext-081)、[EXT-080](擴展倉庫-提交級任務書-main.md#ext-080)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[CORE-063](核心倉庫-提交級任務書-main.md#core-063)　｜　`E01-main.json`

<a id="e02"></a>

### E02　身份、入口與原作者

**主責**　CORE-073

合併人物、轉移綁定、撤銷裝置，再用原入口與新入口重送相同 UUID。依次合併 A、B、C 再撤銷合併，停用操作者，分別接收有、無可信時間的遲到事件。

**通過條件**　原作者與歷史資格不變。原入口同鍵同內容只接納一次，不同內容拒絕。新使用者不得讀舊私聊。

[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-015](擴展倉庫-提交級任務書-main.md#ext-015)、[EXT-052](擴展倉庫-提交級任務書-main.md#ext-052)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048)　｜　`E02-main.json`

<a id="e03"></a>

### E03　操作鍵與根額度

**主責**　CORE-064

同參兩次合法呼叫，送出後失聯，圖片部分成功，再從另一端查證。讀、寫、再讀後，分別在派發前、派發後和回條已落庫時中斷。兩個子項同時爭用最後一筆額度。

**通過條件**　不同呼叫各有一筆。重試查原回條，未知效果不重做，已付金額只計一次。最後一筆額度只能被一方取得。舊讀取不得覆蓋新操作。

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-004](擴展倉庫-提交級任務書-main.md#ext-004)、[EXT-081](擴展倉庫-提交級任務書-main.md#ext-081)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032)　｜　`E03-main.json`

<a id="e04"></a>

### E04　公共前綴與私有尾

**主責**　CORE-066

在工具輪未配對、已配對及包含未知效果時分別壓縮，再以四種協議續接。另驗手動 P、公共壓縮已足夠時跳過 E、已付後連續兩次冷啟，再重置或遺忘。

**通過條件**　保留原操作與工作關係。未配對項不轉換。共用摘要不含私有資料，未覆蓋事件仍可見。P 已達標時 E 零次購買，兩次重啟均不得重演效果。

[CORE-066](核心倉庫-提交級任務書-main.md#core-066)、[CORE-067](核心倉庫-提交級任務書-main.md#core-067)　｜　`E04-main.json`

<a id="e05"></a>

### E05　原生搜尋與讀頁

**主責**　CORE-065

分別給有來源、無來源、無搜尋能力的回應，另以同一網址測讀頁、逾時及撤權。四種協議分驗部分回覆、空回應、簽名、派發後斷線與快取命中或過期。另測預設橋接、明選內聯、明選舊後端、殘留金鑰及插件熱載入。

**通過條件**　搜尋只走模型 API。逐協議查來源、用量與回條。獨立搜尋無來源須報錯且不轉送，讀頁沿 web-fetch。Tavily 零請求、零新費用。舊付費記錄可查，未知結果不重買。T2970 的 14 組參數中保留 12 組模型路徑，另 2 組驗退役。

[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)、[EXT-074](擴展倉庫-提交級任務書-main.md#ext-074)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)　｜　`E05-main.json`

<a id="e06"></a>

### E06　雙向插件協議

**主責**　CORE-074

同一套件測交握、越權、斷線重啟、離線清除與只提供一側 SDK 的候選。驗原 Rust 和新 Python 真包、假冒管理身份、替換句柄、等待後撤權、雙向背壓與錯誤 schema 重握。

**通過條件**　按簽名來源、方向與權限逐方法驗證。缺真實消費者不晉級。未確認的清除義務持續存在。

[CORE-074](核心倉庫-提交級任務書-main.md#core-074)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)、[EXT-074](擴展倉庫-提交級任務書-main.md#ext-074)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-054](核心倉庫-提交級任務書-main.md#core-054)、[CORE-063](核心倉庫-提交級任務書-main.md#core-063)　｜　`E06-main.json`

<a id="e07"></a>

### E07　等待與排程

**主責**　CORE-064

訊號先於等待、重複進度、跨日光節約時間、領取後編輯、委派待批准和無群 SELF。連續十次進度和無關輸入穿插。父項仍有待答批准時嘗試等待同一委派。

**通過條件**　每個 occurrence 只執行一次，進度不重購模型。分清機主批准、父項等待與真人補充。另驗訂閱監控的游標、通知去重及收件人當前權限。

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-027](擴展倉庫-提交級任務書-main.md#ext-027)、[EXT-080](擴展倉庫-提交級任務書-main.md#ext-080)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)　｜　`E07-main.json`

<a id="e08"></a>

### E08　記憶召回與更正

**主責**　CORE-069

混入同鍵事實、無權候選、不同向量模型、繁簡字與晚到的轉寫。刪除分頁末項。混入 500 筆不可見候選和一筆可讀事實。換同維度的向量 Profile，另查引述、單字與繁簡差異。

**通過條件**　先核權再排名。證據不可見時不洩露來源 ID。只更正選中的事實，存量維護只接受已審閱項。不可見資料不影響排序、詞頻和分頁。相同維度不代表可重用原向量。T4638 四組不合格話題保留可核實條目及待處理狀態。T1123 以缺引用觸發修復，九字合法話題能進畫像。

[CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-070](核心倉庫-提交級任務書-main.md#core-070)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)、[EXT-030](擴展倉庫-提交級任務書-main.md#ext-030)、[EXT-034](擴展倉庫-提交級任務書-main.md#ext-034)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048)、[CORE-068](核心倉庫-提交級任務書-main.md#core-068)　｜　`E08-main.json`

<a id="e09"></a>

### E09　忘記與遲到回呼

**主責**　CORE-076

先區分待預覽、待確認與已確認，再於清除期間保留轉寫、摘要、向量、畫像、提煉與診斷等在途操作。離線持有者稍後恢復。在話題、舊畫像和引文中放入可識別的合成標記，回查全部輸出與日誌。

**通過條件**　只預覽、答錯號及他人代答皆不刪除。原請求人另發「确认 N」完成確認後，立即拒讀，待清與已清分列。回呼及快照不能復活正文。保留無內容的效果鍵和無關資料。

[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-041](擴展倉庫-提交級任務書-main.md#ext-041)、[EXT-045](擴展倉庫-提交級任務書-main.md#ext-045)、[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079)、[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)　｜　`E09-main.json`

<a id="e10"></a>

### E10　跨設備接續

**主責**　CORE-064

第二台裝置補充 QQ 原工作。原生事件亂序，插件確認後中斷，再換址、撤銷設備或取消 ACP。先到第 3 號、再到第 2 號事件。在插件已確認而核心尚未通知時終止，再載入 ACP 會話。

**通過條件**　原根、實例和 journal 不變，逐段 ACK 可查。重連只補缺口，私下提問不送回群。游標不得越過缺號，已確認事件只能通知一次。

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[EXT-018](擴展倉庫-提交級任務書-main.md#ext-018)、[EXT-044](擴展倉庫-提交級任務書-main.md#ext-044)、[EXT-070](擴展倉庫-提交級任務書-main.md#ext-070)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[EXT-014](擴展倉庫-提交級任務書-main.md#ext-014)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)、[EXT-015](擴展倉庫-提交級任務書-main.md#ext-015)　｜　`E10-main.json`

<a id="e11"></a>

### E11　環境與媒體

**主責**　EXT-031

大輸出輪轉、啟動中取消、讀取逾時、重啟、交付檔案被替換、截圖撤權、語音慢於文字。另測讀取取消、交付時符號連結改指及授權過期。

**通過條件**　依原位元組游標回讀，缺頁和終態分開。取消不被遲到啟動覆寫。核對 HOME、檔案摘要與文字送達時點。

[EXT-020](擴展倉庫-提交級任務書-main.md#ext-020)、[EXT-021](擴展倉庫-提交級任務書-main.md#ext-021)、[EXT-022](擴展倉庫-提交級任務書-main.md#ext-022)、[EXT-030](擴展倉庫-提交級任務書-main.md#ext-030)、[EXT-031](擴展倉庫-提交級任務書-main.md#ext-031)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032)　｜　`E11-main.json`

<a id="e12"></a>

### E12　匯入與版本切換

**主責**　CORE-041

對 0156、0171、0174、0181、0187 的一致副本各匯入兩次，另測未知版、缺持有者與切換後新寫、付款或忘記。新 Host 載入舊插件，核相容 reader 與持有者的接管範圍。

**通過條件**　原讀取器核對鍵、筆數、引用、付款與遺忘。重入零新增效果。缺來源停在唯讀，已有新寫只允許相容接管或前向修復。按實際前置版本判斷缺檔，保留上游三處合法跳號。

[CORE-041](核心倉庫-提交級任務書-main.md#core-041)、[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[CORE-043](核心倉庫-提交級任務書-main.md#core-043)、[CORE-054](核心倉庫-提交級任務書-main.md#core-054)、[EXT-041](擴展倉庫-提交級任務書-main.md#ext-041)、[EXT-045](擴展倉庫-提交級任務書-main.md#ext-045)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)、[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[EXT-051](擴展倉庫-提交級任務書-main.md#ext-051)、[EXT-052](擴展倉庫-提交級任務書-main.md#ext-052)、[EXT-053](擴展倉庫-提交級任務書-main.md#ext-053)、[EXT-054](擴展倉庫-提交級任務書-main.md#ext-054)、[EXT-055](擴展倉庫-提交級任務書-main.md#ext-055)、[EXT-056](擴展倉庫-提交級任務書-main.md#ext-056)、[EXT-057](擴展倉庫-提交級任務書-main.md#ext-057)、[EXT-058](擴展倉庫-提交級任務書-main.md#ext-058)、[EXT-059](擴展倉庫-提交級任務書-main.md#ext-059)、[EXT-060](擴展倉庫-提交級任務書-main.md#ext-060)、[EXT-061](擴展倉庫-提交級任務書-main.md#ext-061)、[EXT-062](擴展倉庫-提交級任務書-main.md#ext-062)、[EXT-066](擴展倉庫-提交級任務書-main.md#ext-066)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-038](擴展倉庫-提交級任務書-main.md#ext-038)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033)　｜　`E12-main.json`

<a id="e13"></a>

### E13　等價比較與總成本

**主責**　CORE-040

交錯冷暖測試，加入少送一段的快版、背景未收尾、用量缺失與無授權端點。加入固定自動接續、喚醒首請求與前綴滿窗的實驗輸入。

**通過條件**　先判定輸出與投遞等價，再比較延遲與費用。分報失敗、缺口、估算與實測，退役項不算提速。上游離線重放數據與候選實測分列。

[CORE-040](核心倉庫-提交級任務書-main.md#core-040)、[CORE-046](核心倉庫-提交級任務書-main.md#core-046)、[CORE-047](核心倉庫-提交級任務書-main.md#core-047)、[EXT-042](擴展倉庫-提交級任務書-main.md#ext-042)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-066](核心倉庫-提交級任務書-main.md#core-066)　｜　`E13-main.json`

<a id="e14"></a>

### E14　三倉共用建置槽

**主責**　CORE-060

同機搶槽、開場預留不足、超過硬線一個位元組、暫存外逃、中斷、清理計畫過期與單項超過軟參考。在隔離環境模擬 SIGKILL、ENOSPC、未提交變更及仍有引用的工作樹。切換前後核對受保護原件。

**通過條件**　依序保留 pre_stage、post_stage、peak_observed、post_cleanup。總量曾超線即失敗。軟參考不得單獨判失敗。保留使用者工作與唯一證據。軟參考超額單列警示。總量超限、量測缺失或預留不足均阻止通過。

[CORE-059](核心倉庫-提交級任務書-main.md#core-059)、[CORE-060](核心倉庫-提交級任務書-main.md#core-060)、[CORE-061](核心倉庫-提交級任務書-main.md#core-061)、[EXT-071](擴展倉庫-提交級任務書-main.md#ext-071)、[EXT-072](擴展倉庫-提交級任務書-main.md#ext-072)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)、[DESK-001](桌面端倉庫-提交級任務書-main.md#desk-001)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)　｜　`E14-main.json`

<a id="e15"></a>

### E15　工具版本 42 與退役入口

**主責**　CORE-063

混入舊清單、漏掉 yuki 或 draw、更動順序或私參、同時指定兩個目標。匯入已付及結果未知的舊 Code。

**通過條件**　核 29 項完整宣告、權限、實際派發及回讀。拒絕 execute_code，舊效果只查證。插件和能力關閉時另記凍結指紋。

[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-074](核心倉庫-提交級任務書-main.md#core-074)、[EXT-074](擴展倉庫-提交級任務書-main.md#ext-074)、[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[EXT-014](擴展倉庫-提交級任務書-main.md#ext-014)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)　｜　`E15-main.json`

<a id="e16"></a>

### E16　經歷分層、提煉和品質維護

**主責**　CORE-068

用公私話題、本人原話、工作指令與過時預覽交叉測記憶寫入。

**通過條件**　核來源、水位、名單、目錄和版本。不得越權讀取，未審閱的存量候選不得套用。核對自省寫入與 Dream 發布兩個時點。T1034 的未知及重複別名不推進印象索引，合法重試仍可選。另驗 T1160 的常駐選擇上限。

[CORE-068](核心倉庫-提交級任務書-main.md#core-068)、[CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-070](核心倉庫-提交級任務書-main.md#core-070)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)、[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079)、[EXT-034](擴展倉庫-提交級任務書-main.md#ext-034)　｜　`E16-main.json`

<a id="e17"></a>

### E17　備用模型

**主責**　CORE-065

確定未受理、送出後失答、超額、504、錯誤格式，以及鏈中途更改 Profile。

**通過條件**　每跳分開記錄並沿用原根額度。確認整跳未受理才可換跳。私有狀態、已購操作和未知效果不可跨鏈重播。

[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)　｜　`E17-main.json`

<a id="e18"></a>

### E18　事件呈現與工具配對

**主責**　CORE-067

把觸發訊息移入歷史，改名、改時區、使附件失效，再變更摘要覆蓋內外的事件。另驗 0169 舊呈現、引文壓縮、D 重組時存在未知付款及私有回條。

**通過條件**　同一凍結輸入產生相同呈現。自有發言保持 assistant。覆蓋外變動不撤銷有效摘要，配對重組不改付款鍵。

[CORE-066](核心倉庫-提交級任務書-main.md#core-066)、[CORE-067](核心倉庫-提交級任務書-main.md#core-067)　｜　`E18-main.json`

<a id="e19"></a>

### E19　委派與原生權限

**主責**　EXT-012

三種驅動各驗觀察、委派、接管、原生批准、範圍收窄，另測批准後撤權與分離。以無副作用輸入檢查命令分段、非 ASCII 空白、管線、重導、變數和超出原範圍的批准。提問後分別斷開或釋放。

**通過條件**　明示省略範圍的實際預設。續接不擴權，越權零效果。批准只用於原操作，驅動不支援時清楚回報。使用者批准不能擴大委派範圍。每個驅動附上拒絕和恢復證據。T0144 須用真實 Codex 對照範圍內外的包裝命令與實際回報。重開既有 ACP 遺失回條，只將符合原因的未結算項改為 unknown 且 pending=false。watch 與 SDK 分開驗。T0799、T0800、T0801 共九個協議節點須逐組對照。T0144–T0147、T0214、T0299、T0306–T0309 逐一核原生權限與操作回條。

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)　｜　`E19-main.json`

<a id="e20"></a>

### E20　環境、快照與背景視窗

**主責**　EXT-077

在三檔環境間切換、移除視窗或顯示器、中斷快照並嘗試載入含已忘資料的舊副本。按 lite、desktop、headless 順序保留 HOME。缺 runsc 時檢查實際 runtime。

**通過條件**　沿用 HOME，核實實際隔離能力。背景窗失效不得切到前景，舊快照不得回退核心帳或復活私料。T2449 先備妥 Chromium 視窗，再分開驗不存在與最小化，核整屏清單。在可解析執行身分的顯示環境驗 D-Bus、Xvnc、瀏覽器、租約終止、背景進程與重新喚醒。區分會話啟動失敗與產品回報失敗。

[EXT-076](擴展倉庫-提交級任務書-main.md#ext-076)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-014](擴展倉庫-提交級任務書-main.md#ext-014)、[EXT-022](擴展倉庫-提交級任務書-main.md#ext-022)　｜　`E20-main.json`

<a id="e21"></a>

### E21　Client rev21 與跨平台投遞

**主責**　CORE-072

逐圖發送、私聊文件與群文件各用原生定位。切換憑據，撤銷後刪除裝置。分驗私聊的原生訊息鍵與群文件的 file_id。 再測草稿、提交後失聯、同人換入口、漏終態提示與撤權。

**通過條件**　保留原身份與原操作。撤銷前拒絕刪除。逐張圖片與文件結果可查，管理憑據和聊天憑據分開。 各入口出站佇列隔離，原 UUID 對上指紋才續接。watch 重建後不重送，失權即停。

[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)、[EXT-081](擴展倉庫-提交級任務書-main.md#ext-081)、[EXT-044](擴展倉庫-提交級任務書-main.md#ext-044)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048)、[EXT-004](擴展倉庫-提交級任務書-main.md#ext-004)、[EXT-015](擴展倉庫-提交級任務書-main.md#ext-015)、[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016)、[EXT-018](擴展倉庫-提交級任務書-main.md#ext-018)　｜　`E21-main.json`

<a id="e22"></a>

### E22　兩份 OpenAPI 與生成型別

**主責**　EXT-078

交換其中一份契約、修改位元組、漏路由、用過期型別或要求舊單體環境。從錯誤的生產者混入同名文件，另測 rev20 混入 rev21、BOM 與錯誤編碼。

**通過條件**　驗原件、候選清單、生成碼及實際處理端。每個 HTTP 操作有唯一主責卡，Admin 版本獨立。 另核 OpenAPI 外三個 GET 和三個 WebSocket。別名不重複計數。T0546 的 rev21 和 computer_snapshots 分開判定。核對重放、輪替、restore 與閒置休眠的原回條。

[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[EXT-044](擴展倉庫-提交級任務書-main.md#ext-044)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[EXT-015](擴展倉庫-提交級任務書-main.md#ext-015)、[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[EXT-018](擴展倉庫-提交級任務書-main.md#ext-018)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[CORE-047](核心倉庫-提交級任務書-main.md#core-047)、[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)、[DESK-001](桌面端倉庫-提交級任務書-main.md#desk-001)　｜　`E22-main.json`

<a id="e23"></a>

### E23　Connector 封裝與協議

**主責**　EXT-075

試協議 4、5、6，替換原生依賴或簽名，升級後重連並查舊操作。加入錯誤架構、舊快取、配錯來源與簽名後非簽名區域的檔案異動。

**通過條件**　協議只接受 5。基本相容與 0.10.14 的完整能力分列。保留設備、實例、journal 與原登入。拒絕舊快取、錯誤架構、來源混用和未解釋的包內差異。核發行包內 16 個 ACP 登錄項和 Antigravity 的中途發言。

[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)、[DESK-003](桌面端倉庫-提交級任務書-main.md#desk-003)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[EXT-070](擴展倉庫-提交級任務書-main.md#ext-070)、[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)　｜　`E23-main.json`

<a id="e24"></a>

### E24　真實桌面部署

**主責**　DESK-005

本機及 SSH 測中斷重試、手動設定、遺失原生依賴、後端混用和必要測試被跳過。另外核實實際載入的後端、頁面選集和測試退出碼。

**通過條件**　以真實 Rust 核心、已選插件和同組安裝包驗頁面與投遞。既有設定及原卷不重置。漏測的組合不得放行。

[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-044](擴展倉庫-提交級任務書-main.md#ext-044)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[CORE-047](核心倉庫-提交級任務書-main.md#core-047)　｜　`E24-main.json`

<a id="e25"></a>

### E25　多目標與插話

**主責**　CORE-064

一次付費回應建立兩個目標，在工具間插話後重啟，分別回放已讀、未讀、撤回及轉交

**通過條件**　每個獨立目標僅一根。接管只一次，取消不跨目標，已送與已付不重做。本人私聊喚醒和通知只列仍有權讀取的工作。個別依據失效時保留仍可讀的筆記。

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[EXT-018](擴展倉庫-提交級任務書-main.md#ext-018)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[CORE-063](核心倉庫-提交級任務書-main.md#core-063)　｜　`E25-main.json`

<a id="e26"></a>

### E26　跨入口移動

**主責**　CORE-064

本人兩個私聊同時移動同一根，送出已受理時斷線重送。另測群、他人與子項

**通過條件**　原鍵重讀，過期 previous_id 衝突。保留來源、原執行、預算及舊投遞，更新後續交付位置

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)　｜　`E26-main.json`

<a id="e27"></a>

### E27　委派與等待

**主責**　CORE-064

同根並行原生與外部子項，續接後有新結果，原終端仍忙，停機重連

**通過條件**　由續接方接收並讀過結果再結案。全部等待保留批次，三種模型名稱及背景進度各有原始依據。T0667 移轉後舊父項可先完成，P、W 各收到 D 一次。T0787 的 after_result 分別為 0、8、5、0，驗跨頁、續接和晚到進度。T1957 核單工作程序和三工作程序兩種配置下的結果歸屬。

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[CORE-063](核心倉庫-提交級任務書-main.md#core-063)　｜　`E27-main.json`

<a id="e28"></a>

### E28　按人授權與撤銷

**主責**　CORE-073

跨入口委派，機主待批准時撤銷，派發前離線或撤銷後有結果，另測越權續接

**通過條件**　機主批准與業務提問分流。未送出記未執行，晚返正文不外送。終端、畫面和觀察權不外借。只在桌面授權頁開啟時隨 refresh 重讀待批項。撤權與實際停止分開驗。

[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)　｜　`E28-main.json`

<a id="e29"></a>

### E29　事件流與補讀

**主責**　EXT-016

同裝置多流、同人第二設備、長歷史、提交競態、關停與撤權

**通過條件**　每裝置每提交共用同步。只見活動根，終態走分頁，游標不退。撤權立即斷開受影響流。驗 既有版本升至 rev21。命令列 watch 收到 refresh 不重建個人投影。T1661 以 SIGTERM、SIGINT 各驗一次。SIGINT 回 0，SIGTERM 回 0 或 -SIGTERM。進行中的普通請求完整結束、SSE 見 EOF、訂閱清空、資料庫關閉，日誌不含私密探針。

[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-015](擴展倉庫-提交級任務書-main.md#ext-015)、[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)　｜　`E29-main.json`

<a id="e30"></a>

### E30　單 API 安裝與媒體

**主責**　EXT-040

空安裝、保留舊 false、探測無回應、無搜尋來源、看圖及影片支援或拒絕、已發檔案回讀

**通過條件**　安裝可完成。獨立計費、無來源不造引用、原生與抽幀正確分流。保留原人格與明設能力。逐平台回讀原角色的名稱、頭像版本與同步失敗。

[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-030](擴展倉庫-提交級任務書-main.md#ext-030)、[EXT-031](擴展倉庫-提交級任務書-main.md#ext-031)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032)、[EXT-038](擴展倉庫-提交級任務書-main.md#ext-038)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)　｜　`E30-main.json`

<a id="e31"></a>

### E31　訂閱、備用與費用

**主責**　CORE-065

同帳戶多 Profile 達週限，登入失效、私有續接拒絕、串流斷開、工具已付款

**通過條件**　只擋新鏈，重啟不清零。已派發結果不明不重買。分別記邏輯跳、實體派發與未知用量，輸出無秘密

[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)　｜　`E31-main.json`

<a id="e32"></a>

### E32　Dream 發布與忘記

**主責**　EXT-033

無向量跨日補跑、同義新舊事實、同日二改、部分失敗、取消、忘記後重啟

**通過條件**　只補最近時段。事實即查，收尾一次切換版本。撤權即隱藏，合併與畫像／目錄分賬，舊預覽不重購。提交前跨 512 筆分批重讀計畫來源和根身份，來源變更或歸屬不全均不得發布。

[CORE-068](核心倉庫-提交級任務書-main.md#core-068)、[CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-070](核心倉庫-提交級任務書-main.md#core-070)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)、[EXT-055](擴展倉庫-提交級任務書-main.md#ext-055)、[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079)　｜　`E32-main.json`

<a id="e33"></a>

### E33　喚醒與壓縮

**主責**　CORE-066

回條滿窗、舊語音補轉寫、連發插話、P 或 E 或皆無收益、硬容量

**通過條件**　覆蓋外更新保留檢查點。無缺漏與重複，對照下筆請求順序、未讀子項、預算和實際派發次數。驗每個既有會話升級後首次快取重建及其後的重用。T2033 用兩個協議各驗「協議單元相同、原始位元組不同」。另用 T2028 逐位元組核對正式編碼與離線 HTTP 收件內容。T2034 從完整快照找最新回條，再查實際視窗同時保有最近 32 筆與全部未決項，按鍵去重。

[CORE-040](核心倉庫-提交級任務書-main.md#core-040)、[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-066](核心倉庫-提交級任務書-main.md#core-066)、[CORE-067](核心倉庫-提交級任務書-main.md#core-067)　｜　`E33-main.json`

<a id="e34"></a>

### E34　升級與重連

**主責**　CORE-041

0171、0174、0181、0187 各重導兩次，另測 0179 舊授權、錯鏈、SnowLuma 掉線與殘缺群綁定。測反向 WebSocket 兩種尾斜線寫法、未配置、無效憑據、同帳號並發與遲到的斷線。

**通過條件**　來源不改寫。保留原撤銷、位置及發布水位，無新外送與付款。補收按原鍵去重，其他群可用。驗生命週期專用狀態入口的 401、503 和 200。無 token 設定不註冊。重複連線以 1008 provider_conflict 拒絕，原連線及其後繼連線不被誤清。

[CORE-041](核心倉庫-提交級任務書-main.md#core-041)、[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[CORE-043](核心倉庫-提交級任務書-main.md#core-043)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-041](擴展倉庫-提交級任務書-main.md#ext-041)、[EXT-051](擴展倉庫-提交級任務書-main.md#ext-051)、[EXT-052](擴展倉庫-提交級任務書-main.md#ext-052)、[EXT-055](擴展倉庫-提交級任務書-main.md#ext-055)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)、[EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)　｜　`E34-main.json`

<a id="e35"></a>

### E35　兩份 Rust 0073

**主責**　CORE-064

將 Work 與畫像分支的兩份同號 SQL 放入隔離測試庫的遷移清單。另測已套用相異內容的舊庫。

**通過條件**　先拒絕碰號。按主線空號整合後，新裝、從 0072 升級和重開均可讀回兩種資料。錯誤分支不得改寫歷史。

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-041](核心倉庫-提交級任務書-main.md#core-041)、[CORE-043](核心倉庫-提交級任務書-main.md#core-043)　｜　`E35-main.json`

<a id="e36"></a>

### E36　工具鎖與總量限制

**主責**　CORE-059

逐檔核擴展鎖 452b48a 和桌面鎖 d335475 對核心 5e07f08，測錯政策、預留不足和 win 守衛未接入。

**通過條件**　以候選鎖、逐檔摘要、共用硬限和預留順序決定可否啟動。不能僅因提交可達而認定一致。

[CORE-059](核心倉庫-提交級任務書-main.md#core-059)、[CORE-060](核心倉庫-提交級任務書-main.md#core-060)、[CORE-061](核心倉庫-提交級任務書-main.md#core-061)、[EXT-071](擴展倉庫-提交級任務書-main.md#ext-071)、[EXT-072](擴展倉庫-提交級任務書-main.md#ext-072)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)、[DESK-001](桌面端倉庫-提交級任務書-main.md#desk-001)　｜　`E36-main.json`

<a id="e37"></a>

### E37　能力協商與降級

**主責**　CORE-073

同一桌面接 rev19、rev20、rev21 後退回舊端。換設備與連線再測。

**通過條件**　rev19 保持基本分享與檔案，rev20 起按能力開放獨立互傳，rev21 才有託管更新。帳戶、功能和結果快取不跨端。

[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)、[EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[DESK-001](桌面端倉庫-提交級任務書-main.md#desk-001)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[DESK-003](桌面端倉庫-提交級任務書-main.md#desk-003)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[EXT-015](擴展倉庫-提交級任務書-main.md#ext-015)、[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)　｜　`E37-main.json`

<a id="e38"></a>

### E38　圖片意圖到平台回條

**主責**　EXT-032

送出文字後中斷。分別在挑圖前、平台確認前及確認後重連，再送相同子操作。

**通過條件**　意圖、已派發和已送達分列。未知先查證。僅已確認的圖片可產生回聲，相同子操作最多確認一次。

[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[CORE-074](核心倉庫-提交級任務書-main.md#core-074)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032)、[EXT-056](擴展倉庫-提交級任務書-main.md#ext-056)、[EXT-081](擴展倉庫-提交級任務書-main.md#ext-081)、[EXT-042](擴展倉庫-提交級任務書-main.md#ext-042)　｜　`E38-main.json`

<a id="e39"></a>

### E39　單一寫入者與健康

**主責**　CORE-043

同庫第二個寫入者、線上操作與離線工具競爭。持鎖交易取消、關閉未完成或資料庫不可寫。以未設定 QQ 的空庫啟動。

**通過條件**　第二個寫入者拒絕接手。回滾及關閉完成才釋鎖。公開 /livez 回 {"status":"alive"}，/healthz 逐欄核對。另查 Rust 內部 /readyz，存活不代表資料庫或 QQ 已就緒。T1317 分別阻塞 Work 和 Automation 歷史查詢，在放行前完成 /healthz 和 /livez。向量細項、Dream 和自省歷史另測，公開探針不得等候，授權詳情仍須回報正確數據。

[CORE-043](核心倉庫-提交級任務書-main.md#core-043)、[CORE-047](核心倉庫-提交級任務書-main.md#core-047)、[CORE-059](核心倉庫-提交級任務書-main.md#core-059)、[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-044](擴展倉庫-提交級任務書-main.md#ext-044)、[EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)　｜　`E39-main.json`

<a id="e40"></a>

### E40　裝置與畫面的 WebSocket

**主責**　CORE-073

分別測裝置連接及桌面顯示。裝置憑據無效，目錄被新連線替換，畫面票證過期、重用、撤權或服務停止。

**通過條件**　/agents/v1/connect 只認原裝置，落庫後才 ACK。/client/v1/computer/display 限單次票證，機主與管理畫面分權。無權連線不傳畫面或輸入。

[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-022](擴展倉庫-提交級任務書-main.md#ext-022)、[EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)　｜　`E40-main.json`

<a id="e41"></a>

### E41　供應商預設與第一個請求

**主責**　CORE-065

逐一使用 25 個模型預設，從安裝產物送出含 send 的首個請求。另測服務無回應、輸出限制、無搜尋、獨立 Vision 與訂閱不收影片。

**通過條件**　核對協議、能力、參數和真正使用的 Profile。讀頁不產搜尋費，看圖不重複付費。無可驗來源不得產生引用。

[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-030](擴展倉庫-提交級任務書-main.md#ext-030)、[EXT-031](擴展倉庫-提交級任務書-main.md#ext-031)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)　｜　`E41-main.json`

<a id="e42"></a>

### E42　重送、換模型與重排

**主責**　CORE-065

依次注入連線失敗、429 限流、餘額耗盡、401／403、402、504、帶用量的 5xx 與流中斷。對首跳、私有續接和子工作各測一次。

**通過條件**　三種決策分欄。只對確認未受理且符合條件的請求再派發。保留 Retry-After、原根額度、未知用量與工具回條。

[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)　｜　`E42-main.json`

<a id="e43"></a>

### E43　終端與工作收尾

**主責**　EXT-020

在 Yuki 環境分別啟動普通、TTY、明選 wait／keep／close 的命令。驗無 Work、本人設備、讀取取消和晚到的退出事件。

**通過條件**　預設普通命令等待退出，TTY 保留。close 限有歸屬工作。原 run、游標、退出狀態可查，無關工作不受阻。T4193 在 Linux 驗逾時後非零退出、failed 與 timeout 落盤及原先寫檔仍在。本人電腦也執行 T4527 的三組策略。work 完成提交前不得關閉，exec 不帶策略。同一請求改策略拒絕，離線只補原命令一次。

[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[EXT-014](擴展倉庫-提交級任務書-main.md#ext-014)、[EXT-020](擴展倉庫-提交級任務書-main.md#ext-020)、[EXT-021](擴展倉庫-提交級任務書-main.md#ext-021)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)　｜　`E43-main.json`

<a id="e44"></a>

### E44　跨版安裝與復原

**主責**　EXT-040

以 4.0.2、4.1.0、4.2.0 及開發版副本驗升級。故意漏一份 Compose 覆蓋、殘留舊映像、缺 WAL 或命名卷、安裝器等候超時。分驗平台設定兩檔皆無、已有一檔、掛載唯讀、舊路由和環境重建。

**通過條件**　升級前識別缺件並停下。保留原項目、資料庫、服務及卷。Bot、Manager 同步核對，拒絕第二個寫入者。已發操作不因復原而重送。在有未合併交易時必須保全 WAL，乾淨關閉後沒有旁檔須另判。設定遷移不覆蓋既有檔案，重建中斷的命令不得自行重放。以 T2406–T2409 查兩套 Compose 掛載、缺映像、選服務與實際寫檔的差別。T3794 核四種宿主回報、雙映像平台、六卷、遷移、啟動、存活與環境檢查的順序。T3799、T3802 逐一核退出碼 1、2、2 及零寫入、零 Docker 呼叫。成功啟用、重入、停用中斷和升級復原另驗。

[CORE-041](核心倉庫-提交級任務書-main.md#core-041)、[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[CORE-043](核心倉庫-提交級任務書-main.md#core-043)、[CORE-047](核心倉庫-提交級任務書-main.md#core-047)、[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-041](擴展倉庫-提交級任務書-main.md#ext-041)、[EXT-045](擴展倉庫-提交級任務書-main.md#ext-045)、[EXT-053](擴展倉庫-提交級任務書-main.md#ext-053)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)　｜　`E44-main.json`

<a id="e45"></a>

### E45　設備跨版與重啟

**主責**　EXT-075

按協議 4、5 及連接器 0.10.11 至 0.10.14 分組測握手、改址、收件、取回和未確認委派。

**通過條件**　拒絕協議 4。協議 5 仍要核實功能。未完成操作沿原 journal 與裝置身份續查。

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-070](擴展倉庫-提交級任務書-main.md#ext-070)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)、[DESK-003](桌面端倉庫-提交級任務書-main.md#desk-003)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)　｜　`E45-main.json`

<a id="e46"></a>

### E46　插件身份與相容性

**主責**　EXT-047

舊 Host、候選 Host 與新舊消費者交叉。加入 8.x 宣告、空原生 ID、超過 128 字元的原生 ID、接納前事件、撤權與離線清除。

**通過條件**　Plugin API 10.0 和重構 SDK 分別核實。原生 ID 不能代替事件鍵。拒權立即生效，舊承諾保留，新增能力只計已證方法。插件背景恢復、原操作確認和使用者資料清除分開核對。T0005、T0006 逐一核 Echo 匯入與七項權限。另在 Host 跑批准、註冊、啟停及卸載，分開驗設定優先序、原文回覆和兩個獨立計數。

[CORE-074](核心倉庫-提交級任務書-main.md#core-074)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-042](擴展倉庫-提交級任務書-main.md#ext-042)、[EXT-045](擴展倉庫-提交級任務書-main.md#ext-045)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[EXT-074](擴展倉庫-提交級任務書-main.md#ext-074)、[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)　｜　`E46-main.json`

<a id="e47"></a>

### E47　記憶工具與人工維護

**主責**　EXT-079

以同一事實測明確請求和經歷提煉。對常駐集合、畫像、經歷、FTS 和品質維護計畫測過期版本、部分套用、撤權與遲到結果。

**通過條件**　user_requested 不改變權限。只套用已批准且來源未變的項目。人工鎖可控，忘記優先，已付預覽不重買，索引可由可讀資料重建。自省批次須保留原事件與操作回條，與人工維護分別結算。T1139 刪一條事實立即生效，回 /ai memory restore <id>。本人資料清除另走預覽及確認。

[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-068](核心倉庫-提交級任務書-main.md#core-068)、[CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-070](核心倉庫-提交級任務書-main.md#core-070)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033)、[EXT-034](擴展倉庫-提交級任務書-main.md#ext-034)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048)、[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079)　｜　`E47-main.json`

<a id="e48"></a>

### E48　多設備原生 Agent

**主責**　EXT-075

覆核上游 tests/acceptance 的 7 份檔案。兩台裝置、三種驅動、純觀察、共用會話、忙碌拒絕、交接、執行器消失及重啟。

**通過條件**　按驅動核原生 thread、輸入、工作關係與操作次數。觀察不注入，離線不重派。實機、隔離測試端、未取得授權逐格分列。T0344 要逐端對原生人類輸入、雙側操作帳、兩份通知和 observe_only 拒絕。觀察只能 watch、detach，不能代為拒絕。停止觀察保持原生會話運行。T0343–T0351 及 T0955 共十個原生情境須各附實機證據。

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)、[DESK-003](桌面端倉庫-提交級任務書-main.md#desk-003)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)　｜　`E48-main.json`

<a id="e49"></a>

### E49　問題、任務和查詢游標

**主責**　CORE-064

同輪出現兩個輸入、兩個問題及待讀子項。分頁讀取發言與時間線，使用過期位置版本、其他人的事件或錯誤的問題鍵。

**通過條件**　event_id 選定已見委託，question_event_id 只匹配原問題。頁面保留 view，原生用量按讀權提供。未讀交回結果不可結案。看不到的其他工作不得從筆記或自動裝配外洩。

[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[EXT-018](擴展倉庫-提交級任務書-main.md#ext-018)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)　｜　`E49-main.json`

<a id="e50"></a>

### E50　管理入口與命令回讀

**主責**　EXT-039

對相同管理操作分別用獲授權操作員、聊天裝置和已撤權帳戶查詢與提交。途中重啟，帶同一請求重試，改動內容再重送。在隔離實例核對測試模型、設定與原始回條。交叉測停用操作員、已撤權聊天設備、connector、舊 Cookie 與空設定。

**通過條件**　CLI、管理 API 與桌面顯示同一原結果。參數衝突不覆寫。列明設定是否已載入、診斷可見性及實際生效範圍。只有操作員認證回 UNAUTHENTICATED 才驗聊天身份。確認舊管理頁、私聊登入交換及會話建立均已移除，webui-config/ 寫入與重載仍正常。

[CORE-047](核心倉庫-提交級任務書-main.md#core-047)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[CORE-068](核心倉庫-提交級任務書-main.md#core-068)、[CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[CORE-074](核心倉庫-提交級任務書-main.md#core-074)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079)、[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)　｜　`E50-main.json`

<a id="e51"></a>

### E51　原生操作的唯一回條

**主責**　EXT-013

協議 5 握手後中斷確認、切換設備並重連，分別送相同與不同參數。釋放期間插入待批准請求。

**通過條件**　異參衝突，同鍵回原結果。查詢、修改、控制與原生終態各核一次。未確定是否已送出的動作不重派，核恢復設定和資源釋放。T0501 核真實 Claude 拒權及 CLI 退出，不得用替身簽收。

[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)、[DESK-003](桌面端倉庫-提交級任務書-main.md#desk-003)　｜　`E51-main.json`

<a id="e52"></a>

### E52　訂閱源輪詢

**主責**　EXT-027

RSS 2、Atom、JSON Feed 1 與 1.1 各測首次基線與 replay_recent。以單次快照中的大量條目形成待發積壓，另測同鍵異文、缺日期、提交衝突、304、來源換址及送出後失聯。

**通過條件**　預設首次只建基線，明選回放限指定筆數。衝突不推進游標，重啟只交付應發項。跨去重窗口仍不重發，來源已移除的舊文不跨頁回填。核來源順序、原文讀權與重試。

[EXT-027](擴展倉庫-提交級任務書-main.md#ext-027)、[EXT-059](擴展倉庫-提交級任務書-main.md#ext-059)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)　｜　`E52-main.json`

<a id="e53"></a>

### E53　失敗工作與協議物件回收

**主責**　CORE-064

失敗、已完成、已取消和已封存各設根與子工作。恢復和放棄並發，歸檔時插入新引用。

**通過條件**　A1–A7 各缺一項時不放棄。合法放棄只改原版本。仍存活的引用不可回收，已封存不接受新引用，跨頁重啟後持有量和實物一致。

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)　｜　`E53-main.json`

<a id="e54"></a>

### E54　排程領取與前景優先

**主責**　CORE-071

在前景工具等待、靜默期、跨日和排程領取後重啟，插入真人輸入與同時領取。

**通過條件**　同一時段只執行一次。忙碌範圍不擋其他範圍，前景完成重新計時。未派發不消耗執行次數，已付檢查點續原批。

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)　｜　`E54-main.json`

<a id="e55"></a>

### E55　歷史與大結果回讀

**主責**　CORE-063

同批呼叫取兩個不同原結果，跨越分頁、時間窗及很長的多位元文字。途中更正、刪除或換讀者。

**通過條件**　偏移按實際單位，後頁不重複或漏項。各引用回到原版本。分開驗空頁、不可讀、已過期和來源不存在，不觸發再次執行。T0463 所經引用刷新另驗合併等待中的改寫及刪除。帳內目標失效時清空引用文字、分段與附件，帳外快照按原收件保留。

[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016)　｜　`E55-main.json`

<a id="e56"></a>

### E56　登入、續期與週額度

**主責**　EXT-049

登入回呼重入、兩個請求同時刷新、串流前連續兩次拒絕。跨時區切週，各放一條新鏈及一條在途鏈。

**通過條件**　回呼只用一次，並發只輪替一次。第二次拒絕停止並保留兩次記錄。週統計分開列未回報用量，新舊鏈依各自派發事實處理。

[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)　｜　`E56-main.json`

<a id="e57"></a>

### E57　記憶發布與已付續跑

**主責**　CORE-068

提煉後換領取者，畫像首次不合格式，發布前撤權或中斷，於額度用盡時恢復已付款成果。

**通過條件**　過期工作者不得寫入。結構修正樣本最多補一次且兩次均計費。已購成果不重買。未完成發布不得前移水位，失效來源禁止讀取。T1104 以缺 facts 觸發結構修復。再次失敗保留原版和簽名，只更新嘗試時間。T1103 原文不變只更新簽名，重排升版。

[CORE-068](核心倉庫-提交級任務書-main.md#core-068)、[CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)、[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)　｜　`E57-main.json`

<a id="e58"></a>

### E58　看門狗主動私聊

**主責**　CORE-071

待報時解除事故或換入口。各試純讀、目前私聊表情、改目標、一般修改、工作控制。送達前後分別中斷。

**通過條件**　無事故不報。讀取須有權。只可 send 至目前私聊。改目標回 permission_denied，其餘寫入回 report_only_source，工作控制回 work_control_unavailable。未知不重送，沒有成功回條不記已報。

[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)　｜　`E58-main.json`

<a id="e59"></a>

### E59　工作區檔案重放

**主責**　EXT-021

複製確認遺失、原檔換版、快照仍被引用時執行清理。並行上傳、移交與回讀。

**通過條件**　同鍵仍回原件和版本，異參或摘要不符拒絕。傳輸失敗可追到確切階段。保留仍被引用的內容，撤權後不得提供原位元組。

[EXT-020](擴展倉庫-提交級任務書-main.md#ext-020)、[EXT-021](擴展倉庫-提交級任務書-main.md#ext-021)、[EXT-053](擴展倉庫-提交級任務書-main.md#ext-053)、[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016)　｜　`E59-main.json`

<a id="e60"></a>

### E60　插件通知與背景工作恢復

**主責**　EXT-047

發布清單後中斷，變更附件次序、替換相同內容的控制代碼或刪掉子項。鎖住資料庫後重啟背景工作者。

**通過條件**　同內容沿原回條，異序或異摘要回衝突。已刪子項不補送。未知派發只對帳，確知未派發才重試。逐頁保留原工作、用量、通知與結果。

[CORE-054](核心倉庫-提交級任務書-main.md#core-054)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)　｜　`E60-main.json`

<a id="e61"></a>

### E61　逐命令與參數核對

**主責**　EXT-039

按 release-interfaces.json 逐路徑組裝父層與本層參數。驗省略、互斥、缺必填、無效選項、無權、失聯與同鍵重試。

**通過條件**　逐入口記原行為、候選命令、輸出、錯誤碼與副作用。線上命令沿 API，離線操作遵守原鎖。不可用的命令明列差異。父命令選項須在正確層級驗證。個人端、ACP、Connector 與管理 CLI 的輸入來源分案，另驗離線模型遷移。380 項參數與可選值按實際宣告層級及所屬命令分驗，沙箱 Manager 六個內部旗標另歸 E62。

[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-015](擴展倉庫-提交級任務書-main.md#ext-015)、[EXT-018](擴展倉庫-提交級任務書-main.md#ext-018)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)、[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079)　｜　`E61-main.json`

<a id="e62"></a>

### E62　設定來源與升級保留

**主責**　EXT-039

比較範本新裝、缺值、空值、顯式 false 或 0、越界、舊別名及既有設定升級。重載與重啟各驗一次。

**通過條件**　逐鍵交來源、解析與實際生效值、拒絕原因和重啟需求。保留明寫值及私密引用，機密只核存在與來源。Tavily 僅列歷史差異。另核 Compose 覆蓋、程序環境、啟動腳本和自省舊鍵。設定說明不可混入值。預設、自省、Dream 時區逐鍵驗 IANA 名稱。自省時段各項須在 0 至 23，空項、非數字和越界拒絕。T2940 的四鍵各跑四個來源，逐格交 Compose、Bot 與直接啟動讀值。混合組核小寫檔案值與大寫程序值的差別，明示空值不得回填預設。SnowLuma 不繼承代理。另核 SnowLuma 四鍵、沙箱與桌面四鍵及 Manager 六個路徑旗標。工作監督程序三鍵見 E76。

[CORE-043](核心倉庫-提交級任務書-main.md#core-043)、[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[CORE-066](核心倉庫-提交級任務書-main.md#core-066)、[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[CORE-068](核心倉庫-提交級任務書-main.md#core-068)、[CORE-070](核心倉庫-提交級任務書-main.md#core-070)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-015](擴展倉庫-提交級任務書-main.md#ext-015)、[EXT-021](擴展倉庫-提交級任務書-main.md#ext-021)、[EXT-030](擴展倉庫-提交級任務書-main.md#ext-030)、[EXT-031](擴展倉庫-提交級任務書-main.md#ext-031)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[EXT-038](擴展倉庫-提交級任務書-main.md#ext-038)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[EXT-074](擴展倉庫-提交級任務書-main.md#ext-074)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)、[EXT-080](擴展倉庫-提交級任務書-main.md#ext-080)　｜　`E62-main.json`

<a id="e63"></a>

### E63　聊天命令與平台入口

**主責**　EXT-039

按清單逐條測普通人、具權者、撤權、缺參、重複事件、私聊、群聊及停群。覆蓋平台原生提及、短指令與未知命令。

**通過條件**　驗實際聊天回覆、授權和領域讀寫。別名與原命令同效。拒絕不改狀態，重複操作查原回條。CLI 或 HTTP 通過不能代替聊天入口。分驗私聊簽發和認領、群目標、插件直達前綴、回滾種類、自省重試與人物／群搜尋。本人 /ai forgetme 先顯示範圍及編號。去除提及和允許的標點後另訊確認，拒絕他人代答、混入其他文字和錯號。核 253 條入口、26 個短形式。本人私聊補核八個畫像與記憶狀態入口、兩個省略操作的 list 預設。另拒群聊取畫像及代查他人。

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-066](核心倉庫-提交級任務書-main.md#core-066)、[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-004](擴展倉庫-提交級任務書-main.md#ext-004)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033)、[EXT-034](擴展倉庫-提交級任務書-main.md#ext-034)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-068](擴展倉庫-提交級任務書-main.md#ext-068)、[EXT-069](擴展倉庫-提交級任務書-main.md#ext-069)、[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079)、[EXT-080](擴展倉庫-提交級任務書-main.md#ext-080)、[EXT-081](擴展倉庫-提交級任務書-main.md#ext-081)、[EXT-020](擴展倉庫-提交級任務書-main.md#ext-020)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050)、[EXT-038](擴展倉庫-提交級任務書-main.md#ext-038)　｜　`E63-main.json`

<a id="e64"></a>

### E64　運行中設定的讀寫與回退

**主責**　EXT-039

逐鍵驗允許和禁止的作用域、別名、缺值、越界、並行更新、撤銷、撤權及重啟。

**通過條件**　回讀來源、有效值、版本及變更歷史。熱更新、只影響未來、重啟、不可變與私密分列。退役項不得再啟用。ASR 六個協議逐值核正規化及重啟。敏感標記獨立檢查。

[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-074](擴展倉庫-提交級任務書-main.md#ext-074)、[EXT-080](擴展倉庫-提交級任務書-main.md#ext-080)　｜　`E64-main.json`

<a id="e65"></a>

### E65　原版 Python 插件相容性

**主責**　CORE-074

安裝原版範例與隨附插件。逐方法、事件、權限、功能探測核對，加入錯版、未批准、撤權、重啟和停用。

**通過條件**　驗原導入名、註冊、調用時序、事件資料、授權、回傳與出錯行為。SDK 測試替身另驗。改寫範例、保留舊 Host 或僅有協議表均不合格。逐項驗兩個包入口共 27 個匯出和模組內 16 個公開常數或型別別名。用實包匯入 JsonScalar、JsonValue 與 JsonObject，核遞迴值。

[CORE-054](核心倉庫-提交級任務書-main.md#core-054)、[CORE-074](核心倉庫-提交級任務書-main.md#core-074)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-027](擴展倉庫-提交級任務書-main.md#ext-027)、[EXT-045](擴展倉庫-提交級任務書-main.md#ext-045)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[EXT-066](擴展倉庫-提交級任務書-main.md#ext-066)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)、[EXT-074](擴展倉庫-提交級任務書-main.md#ext-074)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)　｜　`E65-main.json`

<a id="e66"></a>

### E66　公開部署包與日常操作

**主責**　EXT-082

依建包程式清單核兩種壓縮包與獨立資產。用原生平台安裝、首次配對、換碼、升級及重啟。遺漏設定、選配腳本或隨附插件各測一次。

**通過條件**　安裝器、範本、設定、預建目錄與插件可用。樣本資料及個人設定不隨包發佈。驗不同效期與用途、服務狀態和操作結果。三倉候選另交自己的摘要。另核 SHA256SUMS 檔本身與已有主人時的重跑。重驗交付包內的兩套 Compose 設定和模型範例。三服務各核 json-file 的 10m 與 5 份上限，實際輪替須交部署記錄。檢查出包的雙映像平台與使用者自備的 SnowLuma 映像。

[CORE-047](核心倉庫-提交級任務書-main.md#core-047)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[EXT-027](擴展倉庫-提交級任務書-main.md#ext-027)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-042](擴展倉庫-提交級任務書-main.md#ext-042)、[EXT-044](擴展倉庫-提交級任務書-main.md#ext-044)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)　｜　`E66-main.json`

<a id="e67"></a>

### E67　逐工具實際派發與回讀

**主責**　CORE-063

29 項各交成功、無權或無效輸入、派發後出錯及重試案例。枚舉逐值測，按支援的裝置與平台組合實測。

**通過條件**　每個工具由真實消費者發起。對照輸入、實際狀態、結果、計費及後續回讀。已送出但狀態未知不得重新購買。定義相同仍須執行。比對 169 個頂層欄位及子結構。分驗等待、記憶目標和結果路徑的非枚舉分支。已派發的分段傳送重入只回讀。逐一驗 12 個工具的 72 個巢狀欄位，包含陣列、互斥分支、必要來源和參照型別。拒絕路徑核零副作用。

[CORE-047](核心倉庫-提交級任務書-main.md#core-047)、[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-070](核心倉庫-提交級任務書-main.md#core-070)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-014](擴展倉庫-提交級任務書-main.md#ext-014)、[EXT-020](擴展倉庫-提交級任務書-main.md#ext-020)、[EXT-021](擴展倉庫-提交級任務書-main.md#ext-021)、[EXT-031](擴展倉庫-提交級任務書-main.md#ext-031)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032)、[EXT-042](擴展倉庫-提交級任務書-main.md#ext-042)、[EXT-076](擴展倉庫-提交級任務書-main.md#ext-076)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)、[EXT-081](擴展倉庫-提交級任務書-main.md#ext-081)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)　｜　`E67-main.json`

<a id="e68"></a>

### E68　整組候選簽收

**主責**　CORE-047

逐一移除一組參數、舊功能、回條或平台。混入原版代答、錯 SHA、舊執行期追蹤、只跑模擬及誤列退役。

**通過條件**　缺一項即報責任卡。按本版清冊核對每項結果、真實執行範圍、參數及其證據。T2970 只將第 10 和 12 組改驗退役。T0144、T0344 等需額外授權的實測保留待驗，不能用其他模型抵算。本次重追的 400 個當前定義按 573 個節點摘要逐項比對。舊項、分工副本與參照結果均不重複計入。缺少子程序退出標記時查原操作、程序終態與外部效果。全表須覆蓋 4,787 個定義、8,173 個參照節點及額外平台節點。21 個原生定義分列回條，缺一即列待驗。

[CORE-046](核心倉庫-提交級任務書-main.md#core-046)、[CORE-047](核心倉庫-提交級任務書-main.md#core-047)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[EXT-042](擴展倉庫-提交級任務書-main.md#ext-042)、[EXT-044](擴展倉庫-提交級任務書-main.md#ext-044)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)　｜　`E68-main.json`

<a id="e69"></a>

### E69　六步資料升級

**主責**　CORE-062

在 0181 副本放入舊重建待辦、正式記憶、Agent 授權、既有用量與 legacy 群。每步中斷再續跑。

**通過條件**　逐版核 0182–0187 的結構和業務資料。重跑零額外效果，不補掃經歷，不回填舊額度，不新增設備授權或更新選擇。

[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-041](核心倉庫-提交級任務書-main.md#core-041)、[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[EXT-060](擴展倉庫-提交級任務書-main.md#ext-060)、[EXT-054](擴展倉庫-提交級任務書-main.md#ext-054)、[EXT-052](擴展倉庫-提交級任務書-main.md#ext-052)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)　｜　`E69-main.json`

<a id="e70"></a>

### E70　託管更新

**主責**　EXT-040

兩人、兩台安裝端、本機、SSH 和 URL。核未開啟、過期清單、並發領取、替換 Bot 後失聯與重複回報。

**通過條件**　每端自行選擇。服務端限超管私聊且已託管。核 sync、claim、result 和原安裝端回條，未知不可當成功或自動重裝。

[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[EXT-052](擴展倉庫-提交級任務書-main.md#ext-052)、[EXT-070](擴展倉庫-提交級任務書-main.md#ext-070)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)　｜　`E70-main.json`

<a id="e71"></a>

### E71　收件與取回

**主責**　EXT-014

僅收件、完整訪問、Agent 分享逐項切換。收兩人同名檔，列出全目錄，取回、複製及送到聊天。

**通過條件**　只允許指定根內操作。撤銷、禁用、路徑跳脫和無能力設備拒絕。0.10.12 驗收件，.13 起驗取回，.14 驗回條。

[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)、[EXT-014](擴展倉庫-提交級任務書-main.md#ext-014)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[DESK-003](桌面端倉庫-提交級任務書-main.md#desk-003)　｜　`E71-main.json`

<a id="e72"></a>

### E72　委派、批准、共享取消

**主責**　CORE-064

首次派活後殺掉主循環，機主離線後先取消再回報。模擬大量進度和空閒觀察。

**通過條件**　登記先於等待，重連續原單。批准列表只載摘要。未確認取消維持未確認，機主操作回條決定終態。T0787 即使委派資料列已是 cancelled，使用者仍要看見「已要求停止，那台电脑还没确认停下」的含義。

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)　｜　`E72-main.json`

<a id="e73"></a>

### E73　編輯記錄與回讀

**主責**　CORE-067

多次編輯大檔案，斷線、重連並取歷史詳情。

**通過條件**　核事件、資料庫增量和回條。不能反覆保存新舊全文，保留可核對的修改摘要和原結果。只在 native.rawInput 有內容時移除 diff 區塊的 oldText 和 newText。否則保留唯一的編輯依據。對照其他內容區塊、重連後原時間和事件順序。

[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)　｜　`E73-main.json`

<a id="e74"></a>

### E74　提問和原入口

**主責**　CORE-064

不同平台提問、不同人引用、同人引用另一問題、原收件人正確引用。

**通過條件**　只喚醒對應工作。時間線標示等待與答案，私信優先派活平台。核飛書原生回條。

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[EXT-081](擴展倉庫-提交級任務書-main.md#ext-081)　｜　`E74-main.json`

<a id="e75"></a>

### E75　明示續接與失敗通知

**主責**　CORE-064

在模型準備中插話、回覆遺失、ACP 中止、Watchdog 通知失敗。原會話說「繼續」，另一會話重試。

**通過條件**　分清被取代、意外終止、完成和未知。只續原工作，按原入口告知，失敗不連鎖取消或再次購買。 本機也支援 on_finish。離線延遲關閉、未綁工作及保留結果未確認分驗，勿套用舊端一律拒絕規則。T4528 保持 waiting 到重連，只關閉原 run 一次。T4529 在 exec 前拒絕無工作歸屬的 close。T4530 驗 unknown、uncertain=true、pending=true。

[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[EXT-018](擴展倉庫-提交級任務書-main.md#ext-018)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)、[EXT-020](擴展倉庫-提交級任務書-main.md#ext-020)　｜　`E75-main.json`

<a id="e76"></a>

### E76　命令私參

**主責**　EXT-020

合成值由本人私聊保存、列名、指定命令使用、刪除。換人、引用、編輯、外部 Agent 和下一條命令再用。

**通過條件**　只在本機指定操作交付，日誌及落庫輸出遮蔽原值。驗原文入口與私密命令的區別，說明平台和檔案留存風險。核工作身分、原工作與步驟名稱的注入及繼承清理，禁止跨工作殘留。

[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[EXT-020](擴展倉庫-提交級任務書-main.md#ext-020)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)　｜　`E76-main.json`

<a id="e77"></a>

### E77　模型私聊接入

**主責**　EXT-049

提供不完整目的地、明示預設、自訂端點、同名連線、引用他人的值及跨任務補充。

**通過條件**　缺參回原任務。按明示用途改一項，保存不試投，不按前綴猜測。付費探測須有獨立授權，切換失敗維持舊主備。cancel 與 use 分別驗無暫存和無有效目標的用法提示，均不寫入或試投。另核權限不足及敏感輸入遮蔽。

[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)　｜　`E77-main.json`

<a id="e78"></a>

### E78　生成、改圖與選圖

**主責**　EXT-032

有無參考圖、不同用途主備、比例及格式、訂閱無畫圖能力、慢請求、付款後失聯。

**通過條件**　一般聊天者可按配置請求。先看後送，慢請求不阻塞。費用按實報，未知不填零、不重畫。

[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-031](擴展倉庫-提交級任務書-main.md#ext-031)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-056](擴展倉庫-提交級任務書-main.md#ext-056)　｜　`E78-main.json`

<a id="e79"></a>

### E79　手冊及技能

**主責**　EXT-048

離線開啟安裝包 79 頁。普通成員教技能、超管批准，導入前改變來源，測 30 個預設席位和自訂值。

**通過條件**　辨識版本、退休與恢復。未批只供本人私聊。外部文字先預覽來源和全文再另訊確認，不能把內容當執行權限。

[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-068](核心倉庫-提交級任務書-main.md#core-068)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)　｜　`E79-main.json`

<a id="e80"></a>

### E80　停止舊群聊評分

**主責**　EXT-080

舊綁定、舊權限、9.x 插件、觀測失敗、關閉、同名 @、開放群、停群及已接納工作。

**通過條件**　沒有本地評分和退役事件。舊包導入前拒絕，更新後再審權。直接呼叫與正常開放群回應仍可用。T1318 對照未授權的 401 與已授權的控制器狀態。啟用、工作執行中和設定錯誤分欄核實。

[CORE-074](核心倉庫-提交級任務書-main.md#core-074)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[EXT-054](擴展倉庫-提交級任務書-main.md#ext-054)、[EXT-080](擴展倉庫-提交級任務書-main.md#ext-080)、[EXT-068](擴展倉庫-提交級任務書-main.md#ext-068)、[EXT-069](擴展倉庫-提交級任務書-main.md#ext-069)　｜　`E80-main.json`

<a id="e81"></a>

### E81　經歷至正式記憶

**主責**　CORE-075

新舊經歷混放，兩個繁忙會話、虛構別名和無效編號。分別測預設 48、顯式 24、無向量及付費後中斷。

**通過條件**　新經歷按原文核人，輪替處理。單組失敗可越過，提煉與合併共享呼叫額度。發布後水位才前進，已購不重買。 部分話題無效時保留已驗證項待處理。新增事實本身不直接改常駐名單。T4643 新增重要度 5 的事實後，私聊明示規則、群核心及常駐表均不變，未發選擇請求。

[CORE-068](核心倉庫-提交級任務書-main.md#core-068)、[CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033)、[EXT-034](擴展倉庫-提交級任務書-main.md#ext-034)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)、[EXT-055](擴展倉庫-提交級任務書-main.md#ext-055)、[EXT-060](擴展倉庫-提交級任務書-main.md#ext-060)、[EXT-061](擴展倉庫-提交級任務書-main.md#ext-061)、[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079)　｜　`E81-main.json`

<a id="e82"></a>

### E82　模板、診斷與品質維護

**主責**　CORE-070

同維度換模板，用日期、金額、訂單號、4、5、20、21 位數字和長查詢驗召回。核 21 個記憶評測情境。

**通過條件**　v2 保留數字，明示 v1 核遮蔽邊界。無權候選不影響排名，FTS 及向量維護不可重新啟動舊歷史重建。

[CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-070](核心倉庫-提交級任務書-main.md#core-070)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)、[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079)　｜　`E82-main.json`

<a id="e83"></a>

### E83　模型設定與帳戶快照

**主責**　CORE-065

串流中觸發訂閱限額，修改用途、模型及帳戶，再讀舊用量。載入 Flash 舊檔、Responses 舊端點及明示搜尋路由。

**通過條件**　保留該次估額、實報費用和原首選。缺 tools 可啟動聊天，錯誤用途派發前攔下，主備能力都符合才選 text_json。T3818 以兩份範例另注入 utility_structured、conversation_compaction、memory_extraction 及其備援，各名稱只警告一次。合法的結構化 Profile 保留，空備援表省略，下一次授權儲存才變更原檔。

[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-030](擴展倉庫-提交級任務書-main.md#ext-030)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)　｜　`E83-main.json`

<a id="e84"></a>

### E84　管理命令與 148 個設定

**主責**　EXT-039

逐命令測本人、超管、撤權、群、私聊、跨任務缺參。逐設定測來源、適用域、修改、撤銷、清除和重啟。

**通過條件**　yuki、聊天、CLI 和 API 對同操作核同一結果。危險操作須本人另訊確認。已存、運行、缺能力分列，退役鍵不可重啟。201 個管理命令分驗 53 項本人當輪、9 項本人當輪且另訊確認及 139 項依一般規則授權的操作。

[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)　｜　`E84-main.json`

<a id="e85"></a>

### E85　多輪圖片窗口

**主責**　CORE-066

依設定低於 20、一般預設 32、anthropic_messages 最高 20 分驗剛達上限、超一幀、位元組先滿，以及一個工具含多張圖。

**通過條件**　扣除固定圖片，核幀數及位元組兩項餘額。未超限就保留。超限從最新組倒算，新觀察可用全額，已見組按累計量的兩倍判定。整組移出並留回讀提示。核下一請求沿用實際送出版本、快取前綴、引用順序和工具配對。

[CORE-066](核心倉庫-提交級任務書-main.md#core-066)、[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[EXT-031](擴展倉庫-提交級任務書-main.md#ext-031)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032)　｜　`E85-main.json`

<a id="e86"></a>

### E86　部署與首次環境重建

**主責**　EXT-077

升級前保留持久檔、已安裝軟體、暫存檔及在跑命令。故意少快照、錯校驗碼或漏更新 Manager。

**通過條件**　核部署物與安裝端清單，校驗失敗先停。快照成功才重建，工作區和軟體保留，暫存清空且中斷命令不重播。升級後再查 /livez、執行身分與 Manager 的實際狀態。失效 socket 必須失敗，正常查詢只讀狀態，不建立新工作。

[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-053](擴展倉庫-提交級任務書-main.md#ext-053)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)　｜　`E86-main.json`
