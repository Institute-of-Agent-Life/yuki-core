# Yuki 多語言重構總任務書 v4.1

日期：2026-12-05。**這是可執行的下一階段任務書，不是實作完成報告。** 保留既有正式產物、原鍵、原 owner 與已驗行為；只為上游差異、尚未完成收尾及存量建置治理新增工作。

## v4.0 → v4.1 修訂核對表

| 修訂 | 本版已落入規格的變更 | 本次檢查結果與實測邊界 |
|---|---|---|
| 1．正式Desktop | 覆核8db78d3bac1f完整SHA、保原Electron；新增DESK-001–005、雙契約/connector/部署/E2E交接 | 關鍵源碼實讀；三倉pin及消費依賴由validate重算；未跑產品 |
| 2．K16三倉容量 | H=3.0GiB、W=2.5GiB不變；分項soft_guidance；Desktop納同機總額，單活躍槽互斥回收 | 本機門禁、npm/cache外逃、殘留sparseimage正反例驗證；OS quota選配；冷建置待採集 |
| 3．雙語後端 | 11張服務端卡Python3.12；核心Rust1.96.0；TS僅Desktop客戶端與靜態前端 | runtime/路徑檢查及Node服務端注入負例；Electron客戶端不誤拒 |
| 4．排程 | CORE-041不等040；040等功能；062在W1；DESK-001與EXT-071於W2並行；067併082 | 90張卡（25＋60＋5）、18波；最終CORE-047可達DESK-005；無循環 |
| 5．歸約與去重 | 保原111條冗餘重現；三倉語義修改並補齊EXT-046→EXT-016後193→188邊；34卡雙行新舊路徑；共用規約集中§2 | 冗餘0、可達性一致；900個固定欄位，卡片與索引/矩陣同源同步 |
| 6．瑕疵與檢查器 | 花括號展開、CORE-064版本修正及原12負例全部保留；新增Desktop來源/依賴/容量負例 | 具體實跑項與結果見audit/validation-report.json，資料未採不填零 |
| 7．完整交付 | 六份v4.1主文檔、完整audit、原件、DELIVERY-MANIFEST與SHA256SUMS | 重新封裝、解壓後重跑檢查；封裝驗證報告另列實際結果 |

本輪交付是**三倉聯合修訂版**，取代上一份同名兩倉v4.1套件；以DELIVERY-MANIFEST的edition及hash區分，不以文件名判斷內容。v4.0的16唯一擴展完成卡、0171／沙箱三檔／A1–A7、#749/#752、#657/#660及Rust hygiene＋Python workflow裁決完整保留。原件及原核讀紀錄不改。

## v3.2 → v4.0 保留裁決與v4.1更新

| 範圍 | v4.0 裁決 |
|---|---|
| 核心完成歷史 | 51 張已完成全部留證；CORE-034 歷史完成但現行 scope 退役，50 張為活躍 DONE；剩餘7張更新，不重做已發 Host。 |
| 擴展完成口徑 | 原摘要17；逐卡可證16個不同ID，其中EXT-029為已驗模型原生搜尋替代、現退役原Tavily範圍；活躍DONE15。EXT-028重複增計1，不補造第17卡。 |
| 退役 | CORE-034、EXT-023/024/064 Code Mode；EXT-029 Tavily。只退出新執行，不刪已付／unknown／必要唯讀歷史。 |
| Rust續留 | 核心主體；telegram、feishu、web-fetch、participation、已發memory-maintenance衛生子集及yuki-setup。 |
| Python轉向 | connector原路升級；local-agent、env、media/sticker、記憶工作流、subscription、trace、character，以及client/admin服務端與ACP A。保原fixtures，不重寫原生工具。 |
| 服務端／Web邊界 | 服務端僅Rust1.96.0＋Python3.12；client/admin薄API與ACP A改Python。TS僅admin-web靜態前端與正式Desktop，Rust仍持身份／事件／ACL真源。 |
| 最新上游 | 0156→0171；合同41內置27工具；Client rev15；connector0.10.1、wire4；Plugin API9與Plugin Base1.x分開。#749的user投影已由#752撤回。 |
| 3.0GiB總硬線 | H/W不變；八分類均soft_guidance；Phase0校準，三倉切槽互斥回收inactive target/dist；Electron計同機總H。 |
| 第一優先 | Phase 0盤點、保證據、安全清理、固定profiles與本機stage門禁。三倉受控根未達本機穩態之前不啟動業務建置。 |

## 1. 依據、基線與事實邊界

| 倉庫／版本面 | 本輪鎖定值 | 查證狀態 |
|---|---|---|
| 上游舊基線 | `329ca7c487414d2f54ddd98ff4727446ed2446cd` | 包內固定基線 |
| 上游 main | `b4d04bf937150fa0b4e724acd1dfb365338e1faf` | v4.0遠端查讀與包內一致；v4.1沿用pin |
| yuki-core main | `c440e69af09a09baa2409f5a6f0b261593891d3a` | v4.0遠端查讀與包內一致；v4.1沿用pin |
| yuki-extensions main | `9388cc1599ff4d96cdb09950fc861b73fe4a8e2c` | v4.0遠端查讀與包內一致；v4.1沿用pin |
| 正式Yuki-Desktop main | `8db78d3bac1f7454b5227dfe3840e82a058c7a1e` | 本輪GitHub只讀覆核；1.0.0-beta.9，AGPL-3.0-only |
| Desktop契約oracle | `930292c762b8746b8c80baa3be3af9691b406e25` | client rev15、serverVersion4.0.2；與b4d04bf9分別鎖定 |
| 已發Plugin Base | `1.0.0` 至 `1.4.0` | 原包release清單；本輪未重下載所有資產 |
| Rust／現行reader | `1.96.0`／`63` | 包內工具鏈與進度，不等於上游migration0171 |
| 上游接口 | 工具合同41內置27項；Client rev15；Plugin API9.0；connector0.10.1/wire4 | 包內當期合同與清單 |


[包內已核實] 原包是快照、進度／診斷與部分合同，不是完整源碼checkout。35件原件的大小與SHA-256均已逐一重算；`audit/source/`保留原件與原MANIFEST。`audit/input-validation.json`記錄檢查。原v4.0讀過上游、core、extensions；本輪核心/擴展/上游沿舊pin，不重稱最新。新增Desktop正式main則已重新覆核，與下列完整SHA一致。

[包內已核實] 159個commit條目完整且各SHA不同；變更檔案摘要只有300列，**本書不把它當成全量changed-files清單或完整源碼審查**。每個提交的分類是本輪裁決，不等於159個diff均已逐行驗證。CORE-062只補15份DDL、頂層能力與通用fixture；CORE-063–073在本領域開工前就地核producer／consumer／測試及細部diff。

[上游現行源碼合同] v4.0已完整讀取包內Tool Kernel合同及架構索引、直接查讀0171遷移並核對沙箱三檔、超管failed Work A1–A7釘版文檔；v4.1原樣保留這些核實，不另聲稱本輪重新訪問遠端。文檔內舊「未合併」狀態不可蓋過同pin已包含的merge／revert。來源與覆蓋限制見文件2。

[延續v4.0、v4.1修訂規劃] 全部新卡、新檔名、profile、容量數值分配及命令擴充都是規格，沒有假裝已在倉庫落地。本文沒有修改遠端倉庫、建立分支／PR、刪除本機287GB資料、編譯三端產品或進行付費模型測試。新分支／commit訊息在卡片內都是建議，沒有新commit SHA。

[Desktop核讀] 已直接讀取AGENTS、開發約束、package/source manifest、契約/connector/部署打包器、簽名hook及部分E2E fixture。source manifest聲明的OpenAPI SHA256與目錄bytes已查證，但未重新hash正文；本機28GB與兩個發行物體積沿使用者報告，未冒稱本輪量測。完整清單見`audit/desktop-remote-observations.json`。

[待實測] 3GiB能否承載每個完整冷建置、最終binary大小、冷暖耗時、三平台Computer背景視窗、真native Agent、實例資料移交與實際帳單均由指定卡採集。診斷的287GB是其觀測時點量，不是本次容器量；不能聲稱已清掉或會必然縮至某個MB。

## 2. 進度繼承與計數規則

核心歷史已完成集合為CORE-001–039、044–045、048–053、055–058，共51。CORE-034現行標RETIRED但其歷史驗收仍在；7張未完成舊卡為040、041、042、043、046、047、054。`ci-checks.json`註冊52卡是51加部分CORE-040，不是第52張完成卡。

擴展計數鏈：初始7張001、002、007、008、009、010、019；之後043→8、003→9、005→10、028→11、029模型原生替代→12、006→13、036→14、025→15、026→16。最新EXT-028原發布包驗收增強同卡證據，不再+1。EXT-004、040與067的partial／signed candidate不得作為補足17的假完成。證據鏈逐項列於文件2，CORE-059及EXT-071負責台帳更正。

DONE只代表**原驗收合同**完成。新0171差異在新卡驗，不把51／16張舊卡全體重新打回待辦，也不聲稱舊包已支援新合同。舊卡126張完整保留，編號缺口EXT-063／065不補號。新卡使用CORE-059起、EXT-071起；本版另有DESK-001–005，不重號、不改舊完成數。

正式Plugin Base1.0–1.4與雙SDK歷史不重發、不改tag。根`protocol-method-index.json`只有舊preview的initialize，擴展`contracts.lock`也有早期preview；它們不是已發1.4的全量方法面。main的alpha crate與發行source.commit不同，取依賴必按具體release manifest／source lock，不能批量字串升版。

## 3. 語言與所有權憲法

Rust負責不可分割的正確性邊界：SQLite唯一writer、OS鎖／WAL、原身份與ACL、接納／效果／預算、Main／Work／排程、模型四協議與fallback、Compact與純呈現、Memory主資料／檢索、句柄及forget、Plugin Host、Operator與SDK生成。效能未證不隨意把它搬走，也不把「統一語言」當新需求。

Python3.12負責原生服務適配與高變動工作流。connector沿原實作與原登入／journal；env包裝原Manager／execd；media/sticker呼叫原FFmpeg／解析器；Dream等透過Host獲准preview/apply。Python可持自己的有命名空間之工作流journal，**不能再持一份核心Person、ACL或Memory權威庫**。

服務端執行時嚴格只有Rust1.96.0與Python3.12。client HTTP/SSE/WSS薄API、admin-web後端、ACP A預設Python；既有極薄axum邊界可直接復用，不為改語言再套一層路由。Rust仍唯一持有授權與領域交易，不能新增Python身份server。TypeScript保正式Yuki-Desktop的Electron/React客戶端及admin-web純靜態dist。Electron主進程內建Node及原工具鏈正常保留；只禁止新增Yuki Node服務端，靜態建置後清暫存依賴。外部原生Agent CLI依既有協議沿用，不為此增加Yuki的Node服務。

Client rev15仍是原HTTP/WSS邊界，不造第三Plugin SDK或第二主Agent。正式Desktop main已鎖`8db78d3bac1f7454b5227dfe3840e82a058c7a1e`，原契約指向930292c7/rev15。DESK-002/003/004改接新契約、connector、部署包；DESK-005真Electron驗收。Electron所有本機編譯/打包/測試副本計同一H，不另開預算。

已發且輕量Rust插件保留。participation續留Rust；memory-maintenance正式0.1.0的衛生／修復／重嵌入角色保留Rust，新增Python`memory-maintenance-workflows`只持Dream/Rebuild/Reflection及P1–P4編排角色。分離manifest/grant/operation namespace，任何同一工作不能有兩個同時啟用的owner。未發Rustalpha的工作流實作先保來源、fixture與回條，再以等價Python替換，不因遷語言丟已付preview。

原execd、OpenCC、FFmpeg、Chromium、gVisor等按已存在原生工具重用。工具版本／授權／實際capability均入BOM；本任務新下載或複製的建置工具算K16，不能把每個新依賴都叫「系統預裝」以排除。

## 4. K00–K15 修訂後的共同合同

以下是當期執行合同；原v3.2全文作歷史來源保留於`audit/source/taskbook-v3.2/`。有衝突時以本節及各卡明示增量為準，不能把舊Code、rev9或native阻P條文重新拿來擋已批准工作。

### K00：先設失敗驗收，證據不替代產品

每卡先加入可辨認的反例，保存失敗assertion與源碼身份，再做最小實作；沒有case、只mock本來應是真worker、被skip的OS、網路未授權、空白log均不能PASS。離線fixture、真程式＋假外部端、真平台／真模型與現場資料四種範圍分欄。具名回條記來源SHA、依賴／工具鏈hash、執行命令、assertions、已執行範圍與K16，不以「命令可跑」或HTTP200代表正確。

完成與部分候選分開；缺當期樣本記待採集，查證真的缺檔才記missing，不能用not_tested冒充unavailable。核心/擴展新卡在`ci/checks.json`與真case registry登記；DESK卡在薄wrapper對應原Playwright/release case registry登記；不是建立空目錄就算實作。

### K01：唯一寫入者與生命週期

同資料根僅一位owner持OS鎖到交易、關閉與回退真正完成；未知關閉不釋放第二writer資格。在線Operator走受權控制面，離線工具需取得同鎖。ready只表示核心可接納，不要求QQ已登入；無QQ新裝不得卡死。插件自有庫只有其owner寫，不可直接開核心SQLite。WAL／backup與停機界線實測，不能拷貝live主檔冒充一致快照。

### K02：身份、原作者、來源入口不改寫

Person／Account／assignment stage／entry／conversation有穩定ID；合併不改作者、歷史資格、來源指紋、原設備namespace。轉移只改未來，缺可信時間保未知，不依暱稱推人。QQ官方／OneBot／TG／tenant／topic／Bot原生定位有完整命名空間；雙Bot只有可信共鍵才去重，否則保已選designated ingress，禁止同文同秒指紋合併。

### K03：觀察、接納、ACK與控制事件

observe-only不能恢復成Main；接納事件、Work/input、原回條在單交易決定，commit前ACK禁止。重投查同鍵，payload改動衝突。停群後原受權enable是窄控制事件，不送Main；群off同時停止插件命令與新send。普通私聊可由Host接納原Work並標來源，但不得另造一個App聊天輪。

### K04：效果身份與 unknown

Event、Work、execution、occurrence、physical attempt、operation、provider call、RPC request各有原身份，不能互代。效果維持intent／dispatched／confirmed／failed／unknown與逐片回條；unknown只查原件，不授予重試資格。同參數兩個真操作不合併；舊讀取結果不可覆蓋新操作。刪Code專用VM機制不刪通用parent／ordinal／效果追溯；既有Code已付／未知只讀，不編譯新工具重跑。

### K05：單一 Main、根預算與固定工具合同

一個主循環；root共享預算在派發處原子預留及核銷，logical請求與physical attempt分開；重啟不重置。讀完模型完整回應、驗固定schema才派工具，文字假工具不執行，最終正文不自動投遞。合同41內置27項固定於部署，執行時每次核當前actor/grant/lease，不按人另造模型工具清單；已批准插件附加工具與27內置數分開。只讀並行依原`parallel_safe`，有副作用／控制為屏障，回條按原call次序。

### K06：P／E／D與可見性

公共P與執行E不互相代作；手動P與自動輪中P有可查原因。**取消舊native continuation一律阻P的限制**：越線先嘗試一次公共P，按現成portable轉換續接；E只有可降到觸發值以下才派。D只為已配對且可重組Work，把公共部分重基到當前公共前綴；原call/effect/預算、私尾、待呈現工具回條不變。未完成paid／unknown先恢復原請求，不任意重組或重購。

一個事件的文字僅依其不可變事實及renderer設定。trigger凍結純形，current_inputs才帶本輪引用／附件／語音；reply只記事件ID，帳外quote存原快照並納forget。改名／時區顯式失效重建；刪selected representations不動已付journals。自有發言最終為assistant。驗證入口是下一個正常Main實際provider wire，不是手工組裝範例。

### K07：資料讀權與操作權分開

ACL先於候選／IDF／profile渲染；讀到公共fact不代表可讀其私人證據，也不代表可修改。fact_id回查只給本會話可見`{event_id, excerpt}`與合同規定`evidence_hidden`計數，禁止隱藏證據原文／ID。管理者不自動取得本人的電腦權限。對來源、原人物及當前root有效性、entry、插件grant及目標域逐次核，不能只信模型自報actor。

### K08：Work、外部委派、wait與排程

私有mailbox、parent/child、根預算與any/all等待沿原鍵；等待permission由父回答時，父不得再wait此委派而自鎖。observe／delegate／takeover按真native能力區分；控制回條及發起Work的control input同交易；release deny回收懸掛請求，已終態Work不能掛新protocol refs。主迴圈不等待外部coding任務長時間完成才返回。

排程按原creator當前權限，DST／fold等保既定策略，不因語言變更重定義。SELF可無群，定時喚醒預設關閉；不補發停機期間所有機會。watchdog只讀探測不買模型、報告可用獲准工具但不自動放棄failed。超管跨範圍放棄只限本人private直接輸入、Main不在Work、當前超管、有效lease、failed、revision等A1–A7，固定`superuser_abandoned`；不是新的泛管理繞過。

### K09：模型、fallback、費用與凍結合同

四協議按原wire保持call／signature／cache邊界與已付請求。Profile按用途、revision與能力凍結；顯式fallback預設空，只有確定未受理才沿既定次序切換，物理嘗試均入同root帳。quota耗盡不是可反覆重試的ratelimit；unknown不可切另一模型再買。request_kind／chain為可查事實，缺usage保未知。Gemini STOP無parts等完成空回應合法，無caller utility_structured路由退役不表示禁用全部structured輸出。真付費probe預設關閉，需明示授權。

### K10：句柄、來源與不可逆 forget

檔案／媒體handle綁來源、owner、版本、hash、TTL與用途，讀取／派發前再驗，不能用path存在代替權限。forget閉包擴及profile、topic、episode索引、resident、投影、帳外quote、向量、插件journal與延後回調；資料刪除不可透過回退恢復。離線owner保清除義務至ACK，待清不能說已清。共享byte需區分邏輯拒讀與最後有權引用回收；去內容效果metadata只保恢復必需部分，不能保私文在log中。

### K11：Memory 分工與分層

fact寫入、來源抽取、embedding、整理／維護、主動記憶檢索分開計時／計費／授權，不能每訊息都串全部。核心持主資料與ACL；Python只編排。P1常駐進system穩定尾；P2.1是每受眾最近15＋至多10長期印象＋月份計數，離池才比較、重寫不變新經歷；P4人物public/private畫像及版本、來源／話題同ACL；群前5活躍成員各前5公開條目按Dream收尾凍結。

v8抽取不收當次任務命令，P1–P3不重引舊開關。存量品質處理要審閱具來源簽名計畫，不以年齡全刪。CJK查詢側1/2/3字組與候選池IDF／字段權重沿上游對拍，去舊向量分檔，保混合檢索；不新增詞典或常駐倒排服務。資料清理、已付preview、DB apply及重嵌入是不同操作。

### K12：Host／SDK 與不可變跨倉交接

插件仍雙向stdio JSON-RPC2.0，**不是MCP**；stdio stdout僅protocol、stderr有界。來源身份由可信channel綁定；effective權限是manifest、grant、actor、scope、budget交集，await後再核，禁用立即生效。schema及provider聲明凍結，不動已付鏈；新能力需要真consumer才加入公開面。

已發1.4是穩定起點，不是允許所有插件自動升SDK。每條新增能力交付producer source、候選hash、雙SDK、方法方向／schema／grant、normal/deny/restart見證；先候選後真consumer再正式minor，不等全組才發一個小功能。只讀舊Code結果不保留可執行Code SDK。新Python與既有Rust逐方法互通；靜態TS頁面及正式Desktop消費HTTP；Python後端沿雙語SDK，不衍生另一Host協議。退役Code先核實際1.4 stable profile：未晉級候選可直接移除；已承諾方法若刪除、改義或由成功變永久拒絕，須明示破壞性major／部署profile切換，不能偽裝相容minor。舊發行物不改，唯讀歷史reader不等於保留舊執行能力。

### K13：Client／Connector／環境分權

chat、connector、operator credential用途分離，原requestUUID及entry保冪等；SSE只提示，不當完成回條。Client rev15的設備刪除只對已撤銷設備，原事件不改。connector維持wire4與原本機journal，版本0.10.1不是wire10。

普通本人terminal/files的localfull_access只讀本機開關；**外部Agent委派省略scope時按上游已批准的native full-access預設，必明示，不擅改成早期禁止方案**。收窄scope依逐段commands與write_paths判斷，使用者allow不能擴大；Codex/Claude/ACP特有許可時效／detach／release各驗，不能宣稱三驅動天然同能力。

Computer／Browser固定device/window/geometry，背景窗不支持或消失不得轉前臺；無可用能力回確切原因。三檔lite/headless/desktop與none/headless/headed按實裝及observed報，工具聲明不因低配刪掉。Manager/execd沿原持久工作、PTY、HOME；Docker socket不給core／插件／工作環境。機器snapshot/restore不回滾效果帳本；gVisor缺時明示runc。受控proxy只放指定端點，不開整片私網。

### K14：移交、相容 reader、回退

先辨資料owner與一致snapshot，再唯讀導入；舊ID優先原值，無法原值則一對一映射、來源／未明時間保留。0156與0171兩種輸入各有decoder；Rust reader63是另一版本序列。來源無法定位、待採樣、確認missing、legacy-readonly、blocked、可接管分列；未知第三方不宣稱不存在。

Core只導自己的身份／事件／Memory／效果；各插件各寫自己的匯入器，EXT-041只聚合對賬，不能新增通用SQL解碼所有庫。原native登入與本機journal留在原機。導入零新外送／零付費；unknown／已付不變新待辦。切換前停原owner與憑據派發，無永久雙寫；有新寫或forget後禁止覆蓋舊快照，只有相容reader可回切，否則前向修復。退役VM保必要唯讀，不移植可執行checkpoint。

### K15：功能等價先於速度與總成本

A0舊基線只作歷史；當期A1=0171、B1同源最小patch、C1多語言候選按同feature manifest／資料／資源／外部效果比。Code/Tavily退出是已選範圍變更，不算語言性能收益。fixture對拍先過，再冷暖交錯、留全部失敗／unknown、量p50/p95與樣本／環境；前臺及長Work分開。

成本納全流程模型、Embedding、搜尋、CPU/RSS、磁碟、服務與第三方，真帳單／模擬／價格情境分開；失敗費用不能丟，未知不補零；成功分母與用量coverage明列。沒有真的換主機規格不報現金節省。CORE-040只裁當期切片及剩餘投資，CORE-046才做完整能力TCO，最終可交hold或retain原組，不強迫部署。

## 5. K16：本機三倉合計3.0GiB與零囤積

### 5.1 唯一硬紅線、軟參考與校準

**H = 3.0 GiB = 3,221,225,472 bytes；W = 2.5 GiB = 2,684,354,560 bytes。** 同一主機上的yuki-core、yuki-extensions、Yuki-Desktop及任務使用的共享cache/temp合計，不是每倉各3GiB，也不把Electron放到預算外。H是唯一建置容量硬線；W只預警/回收，分項超soft_guidance不單獨FAIL。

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

八項軟參考合計4352MiB，**不是可同時佔用的保留配額**，也不要求加總等於H。Desktop參考1024MiB是待測初值，不是已證600–900MiB能打包的結論；latest參考256MiB亦非限制正式305.5MiB安裝包的分項硬額。

CORE-061測core，EXT-072測Rust Workspace，EXT-073測Python/靜態前端，DESK-001測Desktop npm ci/build冷暖。各機完成後把source/toolchain/OS/arch/roots/依賴鎖、stage量測及切槽策略鎖到唯一真源`yuki-core/ci/v4/budget-policy.json`（擴展與桌面以`YUKI_V4_POLICY_PATH`／`YUKI_V4_ROOTS_PATH`或按hash唯讀對齊，不各自維護分叉副本）；`DESK-001`內部分兩段，A段於W2與`EXT-071`並行清理，B段於三倉合計達H內後跑冷建置並順做單OS/arch打包體積摸底，提早檢核3.0GiB可行性。四卡未齊保持calibration_pending。DESK-005在connector/deploy tuple就緒後補完整打包/E2E峰值與修訂policy，不能為等完整安裝包讓DESK-001反依賴DESK-002–005。未測平台仍pending；新依賴/工具鏈/打包模式改動重測受影響stage。校準後分項仍是軟值，不暗升分項硬門檻。

```text
B_host(t) = core_target + ext_target + python_build + web_build
          + desktop_build + latest + evidence + shared_cache_and_temp
合同：本機任意時刻 B_host(t) <= H
K16_PASS = 本機互斥有效 AND 根完整 AND 子程序環境無外逃
         AND pre_stage/post_stage/peak_observed/post_cleanup完整
         AND 每次觀測total <= H AND 無殘留worktree/sparseimage
         AND 清理完成 AND 只一個活躍建置槽
```

peak_observed是同次完整觀測總量的最大值，不把不同時間分類峰值相加。常規門禁證明已執行的檢查，不冒稱有限採樣能證明所有未觀測瞬間。可加stage內觀測；任何已觀測超H都FAIL，清到線下不翻綠。OS quota不必需，沒有它仍可常規PASS，不強制降為sampled_only；也不拿PASS宣稱硬體強制拒寫已成立。

### 5.2 受控根、同機實際位元組與例外

計入三倉target、test/release執行檔、中間檔、venv/wheel/隔離環境、node_modules/out/dist、Electron與Playwright下載、connector runtime/下載、簽前簽後/解壓/unpacked/安裝測試副本、trace/log/假HOME/測試DB及latest。包內副本與外部原件並存時各計，普通拷貝不可去重。共用根canonical化去重；硬連結同device/inode一次，reflink/壓縮/sparse不能隱藏邏輯產物。

逐根記logical bytes及可取得的allocated bytes，以較大值入帳；平台無allocated則記logical且說明。掃描失權、不完整或邊界仍有寫者不可填零，先停寫重掃或FAIL。`roots.json`列owner/分類/排除理由，stage邊界精確掃描，分類不重疊。已核定唯讀工具鏈本體、原source/.git、真使用者資料/模型權重可獨立登帳；**新下載的npm、Electron、Cargo、pip等依賴不是可任意排除的系統工具鏈**。不建立永久PR/worktree存量。

選配運行OCI原獨立12GiB（8基礎＋4環境cache，10警戒）及運行快照初始20GiB（16警戒、預設1份、保使用者明選）保持；不允許把Rust target、Desktop安裝包或E2E副本搬進容器/外接盤/另一倉逃出H。Docker裡的編譯層也計建置總額。按digest及明確owner清理，不全機prune、不刪原卷。

### 5.3 Active-Build-Slot Mutual Eviction

每台主機一把三倉build/clean本機鎖，單倉工作也取同一把；slot只可core、extensions、desktop之一，切換前等原子程序結束/解除reader。Mac/Linux/Windows獨立執行及交回條，不使用跨機lease，不讓另一主機的PASS代替本機驗證。唯讀diff/DDL可並行；落小證據沿短本機鎖，不新建大型target。

1. pre_stage：驗canonical roots、活躍PID/槽及子程序有效環境。CARGO_TARGET_DIR、CARGO_HOME、UV_CACHE_DIR、PIP_CACHE_DIR、npm_config_cache、TMPDIR必在白名單；Windows TEMP/TMP、ELECTRON_CACHE、ELECTRON_BUILDER_CACHE、PLAYWRIGHT_BROWSERS_PATH、YUKI_E2E_OUTPUT同樣查實際落點。守衛為六個必要變數統一配置受控根，未用工具也保留明確落點；平台別名按該平台核實，不能靠未設變數走預設HOME快取。核worktree及掛載清冊。
2. backend槽：先清未使用的Desktop dist/out、connector-runtime/downloads、node_modules及打包暫存；保唯一已簽當期候選或可依digest取得的Release參考。Rust切倉先回收非活躍target完整過期build-key世代；不在cargo運行中刪fingerprint。
3. desktop槽：先清非活躍Rust中間檔/過期profiles及不用的Python隔離構建環境，必要時亦可先回收可重下載之`CARGO_HOME`／`uv`／`pip`快取以確保不超H；保全局latest中本輪真Host/SDK/必要插件。只打包一個OS/arch及一種目標安裝包；嚴格分三微階段串行：(1)source Electron E2E、(2)單平台打包並立即移安裝包進latest同時回收unpacked與connector-runtime暫存、(3)安裝副本smoke並於取證後卸載清理，不能同留全平台產物。
4. post_stage與post_cleanup：等子程序退出，記同次總量與峰值；>=W先回收再安排下一stage，>H當輪FAIL。卸載測試掛載後清本次sparseimage/舊unpacked、無用依賴與工作槽；finally處理，SIGKILL則下輪取得鎖先回收孤兒並補掃描，上一輪interrupted不可記PASS。檢查無殘留worktree/sparseimage。

**sparseimage不得先超額再補刪。** 現有11/6/5.4GB邏輯映像即使實占少，也超本文口徑；打包前核electron-builder實際暫存策略。需以已測可行的stage/小暫存策略完成真安裝包，不能用--dir代替平台打包驗收。若單一必要stage仍超H，保FAIL與量測，調整實作/依賴/打包流程再跑，不升H、不藏產物、不刪功能。此可行性尚待DESK-005實測。

bootstrap允許在歷史超額現場只讀盤點、保證據與安全清理，但不能簽穩態PASS。CORE-060、EXT-071、DESK-001可分倉清理，不必等全波；三倉受控根合計已低於H才啟動任何冷建置。不可把本機報告28GB或原287GB直接寫成本輪已刪量。

OS級容量卷/quota是optional hardened mode，可附拒寫probe及容量證據，不是常規CI前置。H+1負例可用合成計數或小容量測試根，不要求每台主機實填3GiB。

### 5.4 固定 Rust profiles 與準備產物複用

兩倉只各有一個target根。擴展workspace納保留Rust單元；profile放workspace根，不散落member。Rust1.96.0維持原鎖定，以下為v4預設：

```toml
[profile.dev]
debug = 0
incremental = false

[profile.test]
debug = 0
incremental = false

[profile.ci]
inherits = "dev"
debug = 0
incremental = false

[profile.release]
strip = "symbols"
debug = 0
incremental = false
lto = "thin"
opt-level = "s"
codegen-units = 1
panic = "unwind"
```

`panic="abort"`不是無條件體積捷徑。先驗catch_unwind／FFI／清理／writer關閉語義才可另改；tests與某些build單元不照production panic配置。`opt-level="z"`、codegen4只作有實測的policy候選，不先承諾一定較小。Cargo官方Profiles與Build Cache文檔是設定語義依據；本工程尺寸／速度仍只以釘Rust1.96的測量為準。

**診斷更正：** 已有`run_card(args, prepared=None)`及同批成功回條複用，不能重做成另一套cache服務。現行standalone為fmt、clippy、test、build；只有CORE-039/044/045標release。clippy、測試harness與production binary並非同一編譯單元；即使同profile也不能聲稱完全只有一張compiler graph。

新準備鍵至少包括source tree hash／dirty狀態、Cargo.lock、rustc完整版本、target triple、features、profile、RUSTFLAGS、build-script輸入與SDK來源hash。相同鍵在同job只準備一次，後續每卡仍執行自己的業務assertions；改任一鍵不得reuse。test executable不能當服務binary交付，release smoke不能只驗ci binary。

建議prepare階段（由CI編排，不要求使用者手動依序輸入）：

```sh
cargo fmt --all -- --check
cargo clippy --locked --offline --profile ci --all-targets -- -D warnings
cargo test --locked --offline --profile ci --no-run --message-format=json
cargo build --locked --offline --profile ci
```

必須再執行編出的單測／相關真case，`--no-run`本身不算通過。release僅於打包／基準／發布stage執行，釋放不再需要的ci世代後才編；需要同時保留兩者須仍在本機總H內。清理完整過期build-key世代，不在cargo運行中逐個刪`.fingerprint`。CI原`clean_environment()`需明確允許受控target/cache環境，否則設定外部變數也會被清掉。

### 5.5 零囤積與不可替代證據

每倉一個可複用主工作樹；臨時審查槽使用完即刪，不永久留每PR worktree。清理前核dirty/untracked/未合併commit/active process與原發行物可重取性，先dry-run計畫及hash，再apply前重核；路徑轉義、symlink外逃、過期計畫均拒。禁止用`git worktree remove --force`抹使用者變更。

artifacts只留manifest、assertions、hash與有界合成wire，不存執行檔／wheel／ZIP／整個target。沿v4.0保留單attempt約2MiB、關閉卡索引約64KiB的瘦身指引，但它們與evidence總參考64MiB均非額外硬配額；唯一總容量紅線仍是H。需移出完整回條時先證不可變儲存與按hash可重取，無證則保原件並標清理阻塞。

本機三倉只保**一個滾動latest**候選槽，容納當期測試tuple所需Host/SDK/插件、至多一個OS/arch的Desktop候選與小BOM；同時多份Host如為相容對拍必需也計總H，測後只留當期集合。已發布二進位以已核digest的原Release為來源，刪本地重複副本，不改遠端tag或發行hash。各主機自己的latest不需透過跨機lease交接。

### 5.6 Manifest與命令合同

下列只示意schema，null表示尚未採集，不是零；PASS要求所有應有量測完整。`peak_observed`只接受同一觀測樣本，不把獨立分類峰值相加。`budget-policy.json`隨實測來源鎖定，不能暗改H。

```json
{
  "format_version": 4,
  "card": "<CORE-NNN|EXT-NNN|DESK-NNN>",
  "source": {"commit": "<full-sha>", "tree_hash": "<sha256>", "dirty": false},
  "contract_lock_sha256": "<sha256>",
  "build_key_sha256": "<sha256>",
  "status": "not_run",
  "k16": {
    "mode": "local_stage_gate",
    "host_id": "<local-host>",
    "lock_owner": "<pid/start-time>",
    "policy_sha256": "<sha256>",
    "roots_manifest_sha256": "<sha256>",
    "hard_limit_bytes": 3221225472,
    "warning_bytes": 2684354560,
    "measurement_complete": false,
    "effective_env_check": "not_run",
    "residual_worktree_check": "not_run",
    "residual_sparseimage_check": "not_run",
    "active_build_slot": "not_run",
    "stages": [{"stage": "<name>", "pre_stage": null, "post_stage": null}],
    "peak_observed": null,
    "post_cleanup": null,
    "measurement_fields": ["timestamp", "logical_bytes", "allocated_bytes", "build_artifacts_bytes", "total"],
    "optional_hardened_mode": false,
    "os_quota_evidence": null,
    "cleanup": "not_run"
  }
}
```

每個實際measurement中的`build_artifacts_bytes`列八個分類，`total`等於同次樣本分類和；計量根不重疊、例外獨立登帳。`os_quota_evidence`在常規模式可空，不是失敗原因。`peak_observed`不能為空、其他應測欄不能以未知量簽PASS。

Phase 0要落地的CLI（尚非本套件提供的產品程式）：

```text
python ci/v4/inventory.py --roots ci/v4/roots.json --out <new-dir>
python ci/v4/clean.py --plan <plan.json> --dry-run --out <new-dir>
python ci/v4/clean.py --plan <plan.json> --apply --expected-plan-sha256 <hash> --out <new-dir>
python ci/v4/budget.py --policy ci/v4/budget-policy.json --check --out <new-dir>
```

不新增另一套runner。既有`ci/check.py`內部執行本機lock、stage hooks與清理；CORE-059/060、EXT-071及唯讀CORE-062用治理／採證case，禁止先觸發完整Rust prepare。清理退出碼0=完成、2=計畫或前置不符、3=受保護項阻塞、4=量測或刪除失敗；非0不簽正常CI PASS。沒有硬掛載卷本身不屬失敗原因。

## 6. 執行順序與交付判準

CORE-059鎖版；W1 CORE-060守衛與CORE-062只讀DDL並行。W2 DESK-001與EXT-071分別清理/盤點，兩者不互等；總量合規後才冷建置。CORE-061承接二者，之後EXT-072/073校準；核心功能按直接先決開工，不等待無關整波結束。

CORE-041不等CORE-040；040在063–067及相關切片就緒後作公平效能對拍。EXT-078/075/040分別產契約、connector、部署候選，DESK-002/003/004消費。EXT-044交後端ready與真Electron最小接線，DESK-005完成逐頁及打包，CORE-046/047使用該最終見證。producer不等待consumer最終綠燈才產候選，避免成環；EXT-067只留歷史，不排第二份B0任務。

最終90張完整卡（25核心、60擴展、5桌面）、188條直接先決、18個可開工前沿，零冗餘邊。原v4.0的111條冗餘仍由原圖重算；在前版v4.1的178邊基礎加入明示三倉語義並補齊`EXT-046`→`EXT-016`（聊天歷史／SSE／附件）後，193邊再歸約為188，不把不同圖的邊數混算。完整DAG與E01–E24見矩陣及audit JSON。

產品關閉要求實際source/package tuple、等價assertion、原效果/owner對賬、各選定平台真回條與本機K16。未採集保持pending；有失敗就hold/保原組，不憑任務書PASS宣稱已完成產品或磁碟清理。部署profile未滿足所需Desktop或SSH見證不可擴稱整組可切換。

## 7. 套件入口與檢查範圍

| 文件 | 角色 |
|---|---|
| [Yuki-多語言重構總任務書-v4.1.md](Yuki-多語言重構總任務書-v4.1.md) | 共同合同、七項修訂及三倉K16 |
| [上游差異與重構裁決表-v4.1.md](上游差異與重構裁決表-v4.1.md) | 159提交／15遷移／126舊卡與Desktop耦合裁決 |
| [核心倉庫-提交級任務書-v4.1.md](核心倉庫-提交級任務書-v4.1.md) | 25張核心完整卡 |
| [擴展倉庫-提交級任務書-v4.1.md](擴展倉庫-提交級任務書-v4.1.md) | 60張擴展完整卡 |
| [桌面端倉庫-提交級任務書-v4.1.md](桌面端倉庫-提交級任務書-v4.1.md) | 5張桌面完整卡及實讀來源邊界 |
| [跨倉庫依賴、語言選型與3GB產物預算矩陣-v4.1.md](跨倉庫依賴、語言選型與3GB產物預算矩陣-v4.1.md) | 三倉語言/預算/依賴/E2E/相容矩陣 |

`audit/validate.py --self-test`只驗離線文檔、來源保留、DAG、路徑、語言、三倉pin與容量回條規格，不執行產品。原件35份與原遠端證據完整保留；桌面新來源讀取範圍另列。六份正文可獨立閱讀，需要追溯時查audit。
