# 擴展倉庫提交級任務書 · main

[總任務書](Yuki-多語言重構總任務書-main.md) · [開工順序](任務順序與續作判定-main.md) · [上游核對](上游差異與契約-main.md) · [功能與案例](跨倉驗收與功能反查-main.md) · [測試查詢](測試逐條對照-main.html)

依 [Yuki main 固定原件](https://github.com/YuanYeYouTao/Yuki/tree/704dd0bb48d25cd2997aa7cb1deb61aa456221d8) 執行。此倉從 [fe56f05eda5e](https://github.com/Institute-of-Agent-Life/yuki-extensions/tree/fe56f05eda5ef9336841310fd557437b4ea7422b) 盤點。每張卡須先比已合入內容與未合工作，再補差額。全部待驗。測例路徑是該倉的既有或待建入口。

使用 [測試索引](測試逐條對照-main.html) 查該卡的定義、行號、參數及斷言。按 [驗收表](跨倉驗收與功能反查-main.md) 逐個觸發失敗及恢復，連同具名證據存入同組候選。全程遵守 [建置限制](Yuki-多語言重構總任務書-main.md#budget)。

<a id="ext-071"></a>

## EXT-071　核對擴展工具鎖與核心現值

W01 · Python 3.12 治理 · 在 #127 上複核 · 待驗

前置卡　[CORE-059](核心倉庫-提交級任務書-main.md#core-059)、[CORE-060](核心倉庫-提交級任務書-main.md#core-060)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

以 #127 鎖的 452b48a 和本次核心起點逐檔比對。更新工具引用、測例讀取與預算守衛，保留原測試目的。

**驗收**　舊 roots、政策摘要不一、取錯卡冊或漏 win 守衛，必須在建置前失敗。通過後才鎖同一候選的工具位元組。

入口　`tests/cases/EXT-071.py`　｜　以跨倉情境和本倉實測驗收

案例　[E14](跨倉驗收與功能反查-main.md#e14)、[E36](跨倉驗收與功能反查-main.md#e36)

功能　F36

證據　core-tools.json、tool-lock-negative.json、retention-delta.json

失敗處理　停用不完整的新工具組，保留原鎖、既有發行物與未提交檔案。不能核實政策時暫停建置。

<a id="ext-072"></a>

## EXT-072　覆核 Rust 工作區及各發行包

W02 · Rust 1.96.0 · 在 #128 上複核 · 待驗

前置卡　[EXT-071](擴展倉庫-提交級任務書-main.md#ext-071)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

從 #128 的六個成員起步。核 Rust 工具鏈、feature、依賴閉包、實際套件、啟動和自檢。

**驗收**　缺一成員、舊鎖或錯架構不能用原快取簽收。單包及工作區冷暖實績分列。

入口　`tests/cases/EXT-072.py`　｜　以跨倉情境和本倉實測驗收

案例　[E14](跨倉驗收與功能反查-main.md#e14)、[E36](跨倉驗收與功能反查-main.md#e36)

功能　F36

證據　workspace-members.json、dependency-graph-bytes.json、published-plugin-parity.json

失敗處理　未通過的成員保留上一組可驗原包，不修改其他成員的發行來源。

<a id="ext-073"></a>

## EXT-073　Python 建置與後端發行清單

W02 · Python 3.12 建置與驗收 · 保留未合工作，複核 #126 · 待驗

前置卡　[EXT-071](擴展倉庫-提交級任務書-main.md#ext-071)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

保留既有未合工作。以 Python 3.12、現有 uv 鎖、乾淨隔離環境及真實 stdio 消費者核安裝、握手、重啟和清理。

**驗收**　只在源目錄可跑、漏手冊、錯連接器、漏依賴或容量記錄中斷均拒絕。輸出逐包摘要與版本。

入口　`tests/cases/EXT-073.py`　｜　以跨倉情境和本倉實測驗收

案例　[E06](跨倉驗收與功能反查-main.md#e06)、[E14](跨倉驗收與功能反查-main.md#e14)、[E36](跨倉驗收與功能反查-main.md#e36)、[E50](跨倉驗收與功能反查-main.md#e50)、[E65](跨倉驗收與功能反查-main.md#e65)

功能　F31、F36

證據　polyglot-template-parity.json、language-locks.json、cache-root-audit.json、phase0-calibration.json、server-package-contents.json、server-runtime-allowlist.json

失敗處理　回到原可驗套件及工具組。保留部署現況，未核實的政策不可放行新建置。

<a id="ext-078"></a>

## EXT-078　固定 Client 21 和 Admin 兩份 OpenAPI

W03 · Python 3.12 服務端，Yuki-Desktop TypeScript DTO 對拍 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/client_api/openapi.py)　｜　相關合併 #967

使用本次 Yuki 原始碼離線匯出，與 Desktop #124 鎖逐檔比對。發布候選來源、原件摘要、131 個 operation、schema 和生成型別。

**驗收**　調換來源、同版本錯修訂、少一條、參照丟失都阻擋。列舉順序差異另列，不能捨棄原始雜湊或放寬其他陣列。

舊卡複核　EXT-019

入口　`tests/cases/EXT-078.py`　｜　以跨倉情境和本倉實測驗收

案例　[E21](跨倉驗收與功能反查-main.md#e21)、[E22](跨倉驗收與功能反查-main.md#e22)、[E29](跨倉驗收與功能反查-main.md#e29)、[E31](跨倉驗收與功能反查-main.md#e31)、[E37](跨倉驗收與功能反查-main.md#e37)、[E40](跨倉驗收與功能反查-main.md#e40)、[E61](跨倉驗收與功能反查-main.md#e61)、[E70](跨倉驗收與功能反查-main.md#e70)、[E71](跨倉驗收與功能反查-main.md#e71)

功能　F30、F33、F38、F39

證據　client-rev21-route-inventory.json、desktop-consumer-lock.json、generated-dto-diff.json、contract-bundle.json、contract-bundle.sha256

失敗處理　停止替換，保留原件、操作鍵與故障證據。未新增寫入可退回整組已驗版本，有新寫依 CORE-043 查證和復原。

<a id="ext-082"></a>

## EXT-082　核發行清單、手冊與雙語言消費者

W03 · Python 3.12 發布驗證，Rust/Python 後端發行工件 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-074](核心倉庫-提交級任務書-main.md#core-074)、[EXT-072](擴展倉庫-提交級任務書-main.md#ext-072)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/scripts/build_release_bundle.py)　｜　相關合併 #960、#967

按實際發行流程裝 Rust 與 Python 套件、部署物、插件、直接讀頁及 79 頁手冊。對照更新清單、變更記錄與實際安裝包。

**驗收**　離線從安裝包逐頁讀取，驗權限說明及來源。漏頁、錯平台、錯摘要、來源不符或需舊服務才能執行均拒收。

舊卡複核　CORE-039、CORE-045、EXT-001、EXT-002、EXT-028、EXT-043、EXT-067

**後續呼叫與驗收**　[T2406](audit/runtime-36.md#t2406)、[T3794](audit/runtime-36.md#t3794)、[T3818](audit/runtime-36.md#t3818)

- 以實際交付包再查 Compose 本機覆蓋、啟動與 SnowLuma 腳本、兩份模型設定範例。展開的掛載、雙映像平台及可解析路由要與 EXT-040、EXT-049 相符。模板缺失或失效時不能僅靠檔名和摘要放行。

**全表覆核**　[逐項來源](audit/source-review.md)

- 安裝發行包後從消費者實際呼叫 read_webpage，核依賴、入口及結果。工具契約、讀取、計費與錯誤歸 CORE-065。

入口　`tests/cases/EXT-082.py`　｜　[4 個主責定義](測試逐條對照-main.html#EXT-082)

案例　[E05](跨倉驗收與功能反查-main.md#e05)、[E06](跨倉驗收與功能反查-main.md#e06)、[E12](跨倉驗收與功能反查-main.md#e12)、[E36](跨倉驗收與功能反查-main.md#e36)、[E41](跨倉驗收與功能反查-main.md#e41)、[E46](跨倉驗收與功能反查-main.md#e46)、[E65](跨倉驗收與功能反查-main.md#e65)、[E66](跨倉驗收與功能反查-main.md#e66)、[E67](跨倉驗收與功能反查-main.md#e67)、[E68](跨倉驗收與功能反查-main.md#e68)、[E70](跨倉驗收與功能反查-main.md#e70)、[E79](跨倉驗收與功能反查-main.md#e79)、[E86](跨倉驗收與功能反查-main.md#e86)

功能　F02、F13、F31、F36、F37、F38、F46、F51

證據　polyglot-release-schema.json、immutable-consumer-witness.json、release-retention-receipt.json、base-consumer-witness.json、b0-witness-history-index.json

失敗處理　不改舊Release，無發布權限只交候選與待執行發布命令，不填published=true。現場部署及外倉PR另有明確授權，不在本次寫任務書時操作。

<a id="ext-020"></a>

## EXT-020　持久終端、PTY 與個人命令密鑰

W04 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/tool-results.md)　｜　相關合併 #940、#960、#964

Yuki 自己電腦的指定命令才可使用本人私聊保存的具名值。區分 HOME、TTY、命令私參、終止原因及持久化輸出。

**驗收**　日誌和回條遮蔽原值。外部 Agent、其他人或下一條命令不得取得值。說明檔案和編碼後輸出的限制，測試只用合成資料。

**保留的回歸條件**

- Python只封裝原Manager/execd協議，保PTY、原run、byte cursor和HOME。三檔/快照另由EXT-077，不能在此用docker exec示範命令替代原持久execd驗收。
- 沿已驗證目錄寫執行規格及回收輸出，保留原 Manager 回條。交互終端收尾與父項分離。
- 首次登記 Yuki 環境或本人電腦命令時確定 on_finish。普通命令預設 wait，tty=true 預設 keep。keep 與 close 記在 progress_json.terminal_on_finish，不阻塞本項與祖先收尾。keep 仍可沿原鍵讀寫，close 要等所屬工作真正提交 completed 後才由命令對賬關閉。另驗無歸屬不能 close、顯式等待、本人設備、原生委派、舊執行與晚到退出。
- 超過視窗輸出分頁可連接，輪轉報缺口。取消 read 不終端。Bot 重啟原命令仍在，非零退出不否定已寫文件。無後端只讓 env 不可用。 測工作目錄改變、輸出失效和互動終端等輸入。終端不得誤佔已結束的工作。 啟動途中取消後遲到的 running 不得覆回。讀取逾時或取消後再查終態，仍須按所請游標回應，分清未讀輸出、缺頁與結束。

**上游呼叫追蹤**　[13 個定義、21 組節點](audit/runtime-397.md#ext-020)。逐條核對表內條件和本卡的候選證據。

- T1751、T4527–T4530 同時核對 Host 持久化和實際 Connector。原鍵改策略回冪等衝突，Manager RPC、裝置 exec 都不帶 on_finish。wait 先進 waiting_external，退出後回 queued。keep 允許工作完成後再讀運行。close 僅在完成提交後關閉所屬命令。
- 離線保持 waiting，重連只補一次 close，無關運行不受影響。無所屬工作時明示 close 在 exec 前拒絕，不留 run。另在 Linux 驗 T4193 的逾時、退出、落盤和原檔。

**全表覆核**　[逐項來源](audit/source-review.md)

- 只把 /ai secret set 送到個人命令密鑰儲存。分開驗監督程序指派的 YUKI_JOB_ID 及清除繼承後再按本次環境設置的 YUKI_WORK_ID、YUKI_STEP_LABEL，連續兩個工作不可互帶身分。

入口　`tests/cases/EXT-020.py`　｜　[42 個主責定義](測試逐條對照-main.html#EXT-020)

案例　[E11](跨倉驗收與功能反查-main.md#e11)、[E43](跨倉驗收與功能反查-main.md#e43)、[E59](跨倉驗收與功能反查-main.md#e59)、[E63](跨倉驗收與功能反查-main.md#e63)、[E67](跨倉驗收與功能反查-main.md#e67)、[E75](跨倉驗收與功能反查-main.md#e75)、[E76](跨倉驗收與功能反查-main.md#e76)

功能　F24、F25、F42、F43

證據　env-terminal-log.json

失敗處理　停止新派發。查原 Manager 的 run、游標、退出與取消紀錄，原 HOME 及工作卷維持不變。

<a id="ext-030"></a>

## EXT-030　語音轉寫與舊連線遷移

W04 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/model-providers.md)　｜　相關合併 #966

先識別舊聊天連線兼作語音的設定，首次啟動前離線遷移。保留獨立語音檔案、原媒體身份、費用與補讀位置。

**驗收**　超時、已付未回、轉寫晚到或原發言遭忘記，不能重購、復活資料或改寫聊天主備。

**保留的回歸條件**

- Python轉碼編排直接呼叫固定FFmpeg，不用Rust重新包codec。獨立 ASR 依原 Profile 及已付檢查點核帳，禁止沿用聊天備用鏈。只有真的需要語音的輸入等候，文字不排隊。
- 首次安裝如同一 API 提供轉寫才配置。引用語音優先使用原事件已保存的轉寫。
- 分驗 chat_completions、audio_transcriptions、deepseek、minimax、xai、gemini 的預設、媒體格式與轉寫回應。獨立 URL 與密鑰成對設定，借用 Qwen 時不受 vision_enabled 影響。驗預設 60 秒、10 MiB、180 秒、並行 2、待處理上限 8 與超限拒絕。
- 與 EXT-039 一起核 `asr.protocol` 六種協議。chat_completions、audio_transcriptions、deepseek、minimax、xai、gemini 各交對應請求格式、有效回覆、錯誤與保密證據。分驗當前與被引用的語音，保留 segment_index。設定可保存後須重啟驗實際派發。
- 普通文字不等慢 ASR。原語音重投不重購已存回應。forget 後遲到結果不索引。服務故障不假裝聽見。 同一語音被多次引用只讀原結果，撤權後不得用快取繞過讀權。

舊卡複核　CORE-050

入口　`tests/cases/EXT-030.py`　｜　[10 個主責定義](測試逐條對照-main.html#EXT-030)

案例　[E08](跨倉驗收與功能反查-main.md#e08)、[E11](跨倉驗收與功能反查-main.md#e11)、[E30](跨倉驗收與功能反查-main.md#e30)、[E41](跨倉驗收與功能反查-main.md#e41)、[E62](跨倉驗收與功能反查-main.md#e62)、[E83](跨倉驗收與功能反查-main.md#e83)

功能　F11、F23、F48

證據　asr-source.json

失敗處理　停止該筆轉寫，保留原購買識別與撤權。晚到結果按原權限處理，不額外付費。

<a id="ext-031"></a>

## EXT-031　影片、圖片視窗及附件回讀

W04 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/chat-media-workspace.md)　｜　相關合併 #939

依模型原生影片、抽幀與看圖能力轉換，保存來源、順序、大小限制和已送定位。

**驗收**　超大媒體、長循環、多圖淘汰、跨權限回讀，核設定值低於 20、一般預設 32 與 anthropic_messages 最高 20 的邊界及事件可追溯性。

**保留的回歸條件**

- 用獨立媒體候選包和測試文件驗按需解碼。ASR 與影片共用 manifest 時重測。PDF 另驗沙箱讀取。
- Python按需解析原handle。wheel依賴及解碼暫存同樣計K16。FFmpeg為已安裝固定原生工具但任務另下載/複製的版本必計入。不把解析依賴全塞OCI逃預算。
- 對已選 handle 依 Profile 的 video_input 與協議決定是否送完整影片。保留時間點、音軌支援與派發費用。不支援或明確拒絕時提供抽幀，未知回應不得重送。訂閱僅走抽幀。取消時清理暫存與上傳資源。支援已送附件取回、MPO 照片及 PDF 文字。
- 安裝用 3 秒純色影片確認能力。未驗出或未宣告 video_input 時按設定抽幀，驗單段與每輪預設各 16 幀。另測使用者已明寫能力、明確拒收、派發後失聯和按時間點讀回結果。
- 僅讀第二附件時第一份不被解碼。損壞文件返回未讀。原件到期不重抓。抽幀不額外叫 vision。 並列原生成功、不支援、拒絕、結果未知及取消。舊圖失效不拖垮本輪。已送附件必須按原版本及 ACL 取回。

舊卡複核　CORE-025、CORE-038

**上游呼叫追蹤**　[3 個定義、3 組節點](audit/runtime-397.md#ext-031)。逐條核對表內條件和本卡的候選證據。

- 沿 T2039 的請求組裝另造幀數仍足、位元組先超限的例子。不可拆散同一工具的圖片組。來源已失效與單純超量要回不同提示，兩種情況都不能靜默重送原圖。

入口　`tests/cases/EXT-031.py`　｜　[97 個主責定義](測試逐條對照-main.html#EXT-031)

案例　[E11](跨倉驗收與功能反查-main.md#e11)、[E30](跨倉驗收與功能反查-main.md#e30)、[E41](跨倉驗收與功能反查-main.md#e41)、[E62](跨倉驗收與功能反查-main.md#e62)、[E67](跨倉驗收與功能反查-main.md#e67)、[E78](跨倉驗收與功能反查-main.md#e78)、[E85](跨倉驗收與功能反查-main.md#e85)

功能　F11、F23、F24、F45、F50

證據　media-inspection.json、native-video-fallback.json

失敗處理　原生影片不可用時按能力選擇抽幀。已派發結果不明時先查證，不再購買另一種處理。

<a id="ext-047"></a>

## EXT-047　以 Plugin API 10.0 實包驗相容性

W04 · Python 3.12 對賬／測試，Rust/Python 後端實包與正式 Desktop · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/plugin-development/api-10.0-migration.md)　｜　相關合併 #965

對照 SDK 公開宣告、事件、特徵與權限。以未改寫的當前 Echo 和 Subscription Monitor 驗生命週期、註冊、回傳和通知。

**驗收**　9.x 包在導入前拒絕。只改版號也要重審。禁止殘留評分回呼或事件，重新啟用後保留授權範圍內的配置。

資料版次　0186

**上游呼叫追蹤**　[2 個定義、2 組節點](audit/runtime-397.md#ext-047)。逐條核對表內條件和本卡的候選證據。

**後續呼叫與驗收**　[T0005](audit/runtime-36.md#t0005)、[T0006](audit/runtime-36.md#t0006)

- T0005 只限制隨包 Echo。逐一解析 import 和 from，根名稱限 __future__、typing、pydantic、yuki_plugin_sdk。T0006 查 manifest，應有 tool.register、command.register、event.subscribe、prompt.context.register、plugin.config.read、plugin.config.write、storage.private，不得要求 network.http.allowlisted、network.http.unrestricted 或 onebot.mutate。
- 再跑 T0003 的 Host 合約和 T0004 的離線回呼。核批准、註冊、啟停、卸載及命令回傳原文。提示片段註冊在 PLUGIN_CONTEXT。前綴依全域、本人、群依次覆蓋，工具呼叫與 reply_sent 分別累計一次。把範例靜態檢查、測試上下文及候選 Host 載入結果分開交。

**全表覆核**　[逐項來源](audit/source-review.md)

- 用未改匯入路徑的插件實包驗 JsonScalar、JsonValue、JsonObject 的模組來源，傳遞混合陣列、巢狀物件及空值，核公開事件的觀察資料。

入口　`tests/cases/EXT-047.py`　｜　[111 個主責定義](測試逐條對照-main.html#EXT-047)

案例　[E05](跨倉驗收與功能反查-main.md#e05)、[E06](跨倉驗收與功能反查-main.md#e06)、[E46](跨倉驗收與功能反查-main.md#e46)、[E50](跨倉驗收與功能反查-main.md#e50)、[E52](跨倉驗收與功能反查-main.md#e52)、[E54](跨倉驗收與功能反查-main.md#e54)、[E60](跨倉驗收與功能反查-main.md#e60)、[E61](跨倉驗收與功能反查-main.md#e61)、[E62](跨倉驗收與功能反查-main.md#e62)、[E63](跨倉驗收與功能反查-main.md#e63)、[E65](跨倉驗收與功能反查-main.md#e65)、[E80](跨倉驗收與功能反查-main.md#e80)

功能　F06、F07、F13、F18、F31、F32

證據　external-consumer-ledger.json

失敗處理　停止替換，保留原件、操作鍵與故障證據。未新增寫入可退回整組已驗版本，有新寫依 CORE-043 查證和復原。

<a id="ext-074"></a>

## EXT-074　維持 Code 與 Tavily 退役

W04 · Python 3.12 治理，刪 Rust codemode 生產入口 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/tool-kernel.md)

掃描設定、部署、搜尋、插件、後備、CLI、歷史資料和計費。舊資料只供解讀，直讀網頁保留。搜尋只允許實際支援的模型原生能力。

**驗收**　有舊鍵、明選舊後端、混合模式或缺能力時均不得向 Tavily 出站。逐參數拆分混合測試，其他斷言保留。

資料版次　0167

舊卡複核　EXT-023、EXT-024、EXT-029、EXT-064

入口　`tests/cases/EXT-074.py`　｜　[6 個主責定義](測試逐條對照-main.html#EXT-074)

案例　[E05](跨倉驗收與功能反查-main.md#e05)、[E06](跨倉驗收與功能反查-main.md#e06)、[E15](跨倉驗收與功能反查-main.md#e15)、[E46](跨倉驗收與功能反查-main.md#e46)、[E62](跨倉驗收與功能反查-main.md#e62)、[E64](跨倉驗收與功能反查-main.md#e64)、[E65](跨倉驗收與功能反查-main.md#e65)

功能　F09、F13、F31、F35

證據　retired-capabilities.json、legacy-code-readonly.json、dependency-removal.json

失敗處理　舊服務可用與新服務無Code是明示產品範圍變動。不允許新host自動執行舊腳本。任務書歷史原文不重寫成從未做過。 舊Code使用者保留原已發組或明示退出，不把功能拒絕當向後相容成功。新v4部署不再啟用VM。

<a id="ext-004"></a>

## EXT-004　Telegram 原 Bot 出站與撤回

W05 · Rust 1.96.0 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-072](擴展倉庫-提交級任務書-main.md#ext-072)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/platform-adapters.md)

保留訊息及附件原生定位、typing、回覆和逐項發送。

**驗收**　換 Bot、重送或撤銷半途失敗僅查原鍵，不能將不同 Bot 的同號訊息合併。

**保留的回歸條件**

- 保留各 Bot 原生鍵及話題，回傳每段實際型別、目標與投遞結果。
- 多段發送第二段超時不重送。群話題內引用正確，改 Bot 取原件不被接受。typing 失敗不影響成功回執。 部分成功後以原回條補讀，不能重送已確認的段落。

舊卡複核　EXT-003

入口　`tests/cases/EXT-004.py`　｜　[8 個主責定義](測試逐條對照-main.html#EXT-004)

案例　[E01](跨倉驗收與功能反查-main.md#e01)、[E03](跨倉驗收與功能反查-main.md#e03)、[E21](跨倉驗收與功能反查-main.md#e21)、[E63](跨倉驗收與功能反查-main.md#e63)

功能　F05

證據　telegram-delivery.json

失敗處理　停用新投遞計畫，已受理的分段沿原 Bot 查證。未知項不交其他 Bot 重送。

<a id="ext-021"></a>

## EXT-021　服務重啟與工作區檔案

W05 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-020](擴展倉庫-提交級任務書-main.md#ext-020)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/tool-results.md)　｜　相關合併 #940

按服務 restart 政策與原操作鍵續查。區分檔案版本、目標位置、收件副本與實際交付。

**驗收**　中斷寫入、同名衝突、服務重啟與重播，不能覆寫未授權內容或重放中斷的命令。

**保留的回歸條件**

- 補瀏覽器按需重啟、DNS就緒後補裝與服務restore語義。Manager升級保resolver。文件橋要保版本，不能把現場volume當編譯清理根。

入口　`tests/cases/EXT-021.py`　｜　[38 個主責定義](測試逐條對照-main.html#EXT-021)

案例　[E11](跨倉驗收與功能反查-main.md#e11)、[E43](跨倉驗收與功能反查-main.md#e43)、[E59](跨倉驗收與功能反查-main.md#e59)、[E62](跨倉驗收與功能反查-main.md#e62)、[E67](跨倉驗收與功能反查-main.md#e67)

功能　F24、F25

證據　environment-isolation.json

失敗處理　暫停自動重啟，按原服務政策和已交付的檔案版本復原。保留使用者在 HOME 的修改。

<a id="ext-032"></a>

## EXT-032　畫圖、改圖、表情選用及送達

W05 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/chat-media-workspace.md)　｜　相關合併 #939、#960

接 draw 的生成和編輯模型、參考圖、比例、格式、結果檢視、選圖後投遞和費用。保留既有表情收藏與歷史回讀。

**驗收**　一般聊天者可依能力使用。訂閱單獨不足、結果未知、投遞失敗與上游未報價分開處理，慢任務不阻塞別人，未知不重畫。

**保留的回歸條件**

- 表情與插件的圖像分析優先由有能力的主模型承接，否則使用 Vision。排隊、並發和讀取限制共用，費用記實際模型。
- 續用 `library.py` 和 `delivery.py`。用 CORE-072 的 selected_image 原操作做真實交接，讓圖片在文字送達後失敗，再重連。以平台圖片回條核對零次或一次實際送達。插件自行回報的成功不足以通過。
- 主對話當前或引用圖片缺少原生能力時回報未讀，拒圖後不偷偷改送獨立模型。表情首藏或插件 VISION_ANALYZE 才按能力改走獨立分析。驗停用、取消、Qwen 逾時與 429，使用本地索引挑圖時模型請求數為零。
- 服務重啟不複製同收藏。已送補圖不觸發無窮補圖。原暫存到期收藏仍可用，forget 依原範圍處理。未送不冒稱已補。 選圖不增加分析次數。主模型能看圖時，不得同時再派一筆 Vision。

**上游呼叫追蹤**　[19 個定義、29 組節點](audit/runtime-397.md#ext-032)。逐條核對表內條件和本卡的候選證據。

**全表覆核**　[逐項來源](audit/source-review.md)

- draw.references 逐件驗必填 what 與 path、artifact_id、event_id、attachment 四個來源欄位。對照缺件、無權、來源衝突及成功時實際採用的素材和回條。

入口　`tests/cases/EXT-032.py`　｜　[180 個主責定義](測試逐條對照-main.html#EXT-032)

案例　[E03](跨倉驗收與功能反查-main.md#e03)、[E11](跨倉驗收與功能反查-main.md#e11)、[E15](跨倉驗收與功能反查-main.md#e15)、[E30](跨倉驗收與功能反查-main.md#e30)、[E38](跨倉驗收與功能反查-main.md#e38)、[E41](跨倉驗收與功能反查-main.md#e41)、[E67](跨倉驗收與功能反查-main.md#e67)、[E78](跨倉驗收與功能反查-main.md#e78)、[E85](跨倉驗收與功能反查-main.md#e85)

功能　F23、F45、F50

證據　sticker-effects.json

失敗處理　停用自動配圖，保留收藏原件與原操作鍵。未知圖片回條禁止再次補發。

<a id="ext-069"></a>

## EXT-069　飛書與 Lark 的入口和回條

W05 · Rust 1.96.0 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-072](擴展倉庫-提交級任務書-main.md#ext-072)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/platform-adapters.md)　｜　相關合併 #967

保留平台、租戶、原群、分片、原生訊息定位和逐件交付結果。核 #967 的回條變更。

**驗收**　斷線補收、部分失敗、停群及跨租戶同號，按原鍵查證，不漏回條或重發。

**保留的回歸條件**

- 兩租戶出現相似 ID 時各查原應用。分片重送只入帳一次。分開驗已入帳、明確忽略與入帳失敗時的確認行為。卡片互動不屬於聊天事件。新啟用可接下一普通訊息，先前的管理命令不觸發 Main。 正文中的標籤不得額外觸發對他人的提及。

舊卡複核　EXT-005

**上游呼叫追蹤**　[1 個定義、1 組節點](audit/runtime-397.md#ext-069)。逐條核對表內條件和本卡的候選證據。

入口　`tests/cases/EXT-069.py`　｜　[48 個主責定義](測試逐條對照-main.html#EXT-069)

案例　[E01](跨倉驗收與功能反查-main.md#e01)、[E63](跨倉驗收與功能反查-main.md#e63)、[E80](跨倉驗收與功能反查-main.md#e80)

功能　F05、F06

證據　group-recovery-lark.json

失敗處理　核對原租戶、應用與事件 ACK 後才恢復接入。不得以另一租戶的設定重試停群事件。

<a id="ext-015"></a>

## EXT-015　多設備共用 App 入口

W06 · Python 3.12 服務端 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)

依本人、原設備與請求 UUID 共享個人入口，區分呈現裝置和實際執行端。

**驗收**　同人多端、相同鍵不同正文及離線重連，已送內容和原路由可查，授權與草稿不得跨人混用。

**保留的回歸條件**

- 改Python 3.12薄API，透過Rust領域方法完成UUID/entry/ACK，不另建身份／事件DB。client_input外部名稱與核心授權origin=user_message映射要有來源，不能讓模型自填。
- GET /client/v1/meta 公布 api_revision=21、connector_protocol=5、server_revision 與實際 capabilities。無建置標記時 server_revision 為 null。
- 公開 GET /client/v1/meta 查 api_revision、server_version、server_revision、connector_protocol、character、min_client、capabilities。版本相同仍須按能力和協議分流。
- Python PersonalClient 與 yuki client 全程走 HTTP。X-Yuki-Entry 選原入口，ACP 另驗 X-Yuki-Conversation。每個入口獨立 outbox，POSIX 權限 0600，綁伺服器與原 App 來源 Person，保存實際 Binding 和 Conversation。憑據不進參數或 outbox。--draft 只落本地，依事實轉 draft、submitted、accepted、result。失聯先依原 UUID 查 operation、target 與 payload_hash。對 [operation, target, normalized payload] 以排序鍵、ASCII 轉義、緊湊 JSON 計算 SHA-256。已接納或狀態未明不得再次派發。
- 個人 CLI 的 `--url`、`--token-env`、`--entry-binding` 和 `--state` 屬於父命令，放在具體動作前驗解析。分驗 YUKI_CLIENT_URL、YUKI_CLIENT_ENTRY_BINDING、YUKI_CLIENT_STATE 與預設 YUKI_CLIENT_TOKEN。匯出 OpenAPI 不要求裝置憑據，pair 另讀 `--code-env`（預設 YUKI_CLIENT_CODE）。其他受保護操作缺裝置憑據時拒絕。HTTP 入口按上游 `trust_env=False` 驗出站。
- 手機與桌面共用來源 UUID 重放只有一條。相同人不同原入口不碰撞。不同內容同號 conflict。碼用過不能取回 secret。停用入口不等於撤設備。 用產品版本代填建置 SHA 或把 capability 當作執行授權必須失敗。

[逐路由責任](audit/api-operations.json)　9 項。

**全表覆核**　[逐項來源](audit/source-review.md)

- 逐條核 yuki client 命令與參數，對照實際本人、裝置權限、輸出和拒絕。openapi 匯出由 EXT-078 負責。

入口　`tests/cases/EXT-015.py`　｜　[84 個主責定義](測試逐條對照-main.html#EXT-015)

案例　[E02](跨倉驗收與功能反查-main.md#e02)、[E10](跨倉驗收與功能反查-main.md#e10)、[E21](跨倉驗收與功能反查-main.md#e21)、[E22](跨倉驗收與功能反查-main.md#e22)、[E29](跨倉驗收與功能反查-main.md#e29)、[E37](跨倉驗收與功能反查-main.md#e37)、[E61](跨倉驗收與功能反查-main.md#e61)、[E62](跨倉驗收與功能反查-main.md#e62)

功能　F03、F29

證據　personal-entries.json

失敗處理　停用新配對流程，已撤裝置維持失效。原入口與已接納訊息按原 UUID 讀回。

<a id="ext-022"></a>

## EXT-022　遠端桌面控制移交

W06 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-021](擴展倉庫-提交級任務書-main.md#ext-021)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)

畫面和輸入需獨立授權。人接管、歸還、切換和超時均同步鎖狀態。

**驗收**　斷線及撤權時停止輸入，Agent 不和人搶控制。僅持收件權者不得連畫面或使用鍵鼠。

**保留的回歸條件**

- TS viewer 只放正式 Desktop，租約仍在原Manager。Python env負責短票ticket。快照/恢復/休眠請求要明示目標為Yuki自己的機器，本人機器不共用控制租約。
- 觀察者不能注入按鍵。持有人撤權/斷線時原租約按 owner 歸還。丟最後一條 UI 提示亦收斂。畫面不可用不使聊天失敗。

**上游呼叫追蹤**　[11 個定義、11 組節點](audit/runtime-397.md#ext-022)。逐條核對表內條件和本卡的候選證據。

- T2463 用真實有頭服務檢查 RFB、Unicode、JPEG、下載目錄與子進程退出。T2448、T2449 共用的 Chromium 視窗要保留到最小化及遺失兩種狀態驗完。無有效輸入租約時只讀。

入口　`tests/cases/EXT-022.py`　｜　[34 個主責定義](測試逐條對照-main.html#EXT-022)

案例　[E11](跨倉驗收與功能反查-main.md#e11)、[E20](跨倉驗收與功能反查-main.md#e20)、[E40](跨倉驗收與功能反查-main.md#e40)

功能　F26

證據　desktop-control-trace.json

失敗處理　撤銷失配的畫面票證與輸入租約，確認原控制權釋放後才允許重連。

<a id="ext-027"></a>

## EXT-027　訂閱監控插件

W06 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/control-plane-foundation.md)

按 API 10.0 遷移隨附插件，保留輪詢、首次基準、去重、可見來源及授權通知。

**驗收**　私有源、重啟、重複條目和批准撤銷時，不擴大全站讀權或再次送達。

**保留的回歸條件**

- 保原subscription游標與notification key，移植到Python而不新增LLM feed摘要熱路。ask_agent授權沿既有公開notification方法。定時關閉／群停用後停止新通知，未發義務按原鍵處理。
- 入口離線時只選同一收件人仍有權使用的私聊入口，通知顯示部署本地時間。
- 重抓同一 feed 只通知一次。同內容不同訂閱依真 ID 區分。撤權後不再發。無維護 grant 的 history.page 被拒。 重連與改走備用入口交錯時不重複投遞，不借插件本身身分取得設備權。

舊卡複核　CORE-058

入口　`tests/cases/EXT-027.py`　｜　[15 個主責定義](測試逐條對照-main.html#EXT-027)

案例　[E07](跨倉驗收與功能反查-main.md#e07)、[E52](跨倉驗收與功能反查-main.md#e52)、[E65](跨倉驗收與功能反查-main.md#e65)、[E66](跨倉驗收與功能反查-main.md#e66)

功能　F02、F31、F32

證據　subscription-deliveries.json

失敗處理　停止計時器，保留 feed 游標、通知鍵與已送結果。先對賬再恢復輪詢。

<a id="ext-037"></a>

## EXT-037　執行時間線與可見性

W06 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/execution-trace.md)　｜　相關合併 #950

顯示原模型首選、實際路由、工具、待回答、取消與被新訊息取代狀態。大型編輯按摘要回查。

**驗收**　跨人、撤權、未知費用與已刪除媒體，檢查詳情和導出不暴露密鑰、私參或整份修改前後檔。

**保留的回歸條件**

- 需匯出版本化檔案時走既有工具結果/artifact 讀取，不借用媒體 codec。管理讀權與 trace 事件來源是 CORE-037。
- Python trace是可丟診斷投影而非效果真源。納request_kind、chain、Work/physical attempt與quota分類，不把raw大dump永久放artifacts。壓縮合成wire與真私料去識別、TTL分開，不把hash當授權。
- 區分工具執行、拒絕、回讀、逐段結果與一次性 wait。保留未送正文的狀態，不寫入明文、登入資料或已撤授權的內容。
- EXECUTION_TRACE_RETENTION_DAYS 缺省為 14 天。舊部署明設 30 天要保留。分驗資料過期、讀權撤銷、已忘內容及歷史診斷最小欄位，不能從追蹤保留期推算完整帳單。
- /ai status 回當前會話和平台狀態。/ai admin model stats 依現行資格和範圍查原模型用量。按 turn、work 和 event 查管理追蹤，metadata 與 content 分權。禁止經聊天拼出未公開的匯出操作。
- 背壓故意丟事件仍可查原核心效果。無全文權限看不到 body。已排隊 trace 在 forget 後不能復活。不登記 /ai trace export。用 yuki admin trace 及管理 API 核對可見範圍，沒有正文讀權不能回傳正文。 日誌與診斷匯出不得帶入模型秘密或平台正文，移除已退役的停滯告警。

資料版次　0161

**上游呼叫追蹤**　[3 個定義、5 組節點](audit/runtime-397.md#ext-037)。逐條核對表內條件和本卡的候選證據。

入口　`tests/cases/EXT-037.py`　｜　[26 個主責定義](測試逐條對照-main.html#EXT-037)

案例　[E07](跨倉驗收與功能反查-main.md#e07)、[E09](跨倉驗收與功能反查-main.md#e09)、[E31](跨倉驗收與功能反查-main.md#e31)、[E42](跨倉驗收與功能反查-main.md#e42)、[E44](跨倉驗收與功能反查-main.md#e44)、[E50](跨倉驗收與功能反查-main.md#e50)、[E58](跨倉驗收與功能反查-main.md#e58)、[E61](跨倉驗收與功能反查-main.md#e61)、[E62](跨倉驗收與功能反查-main.md#e62)、[E63](跨倉驗收與功能反查-main.md#e63)、[E64](跨倉驗收與功能反查-main.md#e64)、[E73](跨倉驗收與功能反查-main.md#e73)、[E76](跨倉驗收與功能反查-main.md#e76)

功能　F07、F08、F12、F19、F43

證據　trace-erasure.json

失敗處理　停止收集正文，維持原有效期及清除義務。不得以診斷備份覆寫業務回條。

<a id="ext-068"></a>

## EXT-068　Telegram 群入口與停用恢復

W06 · Rust 1.96.0 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-004](擴展倉庫-提交級任務書-main.md#ext-004)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/platform-adapters.md)

按原 Bot 和群認定直接呼叫、群控制命令、授權恢復及引用。銜接語義參與。

**驗收**　跨平台同名、同秒多則、停群、群重開及重連，保留原身份和撤回能力，不回落舊評分。

**保留的回歸條件**

- 群停用時只允許原已授權啟用控制事件，其他plugin command/send維持拒絕。不能把轉貼管理正文當原群訊息。
- 重投 update 且 topic 不同。管理者的私人轉貼不是該群控制事件。新啟用可接下一普通訊息，先前的管理命令不觸發 Main。

**上游呼叫追蹤**　[1 個定義、1 組節點](audit/runtime-397.md#ext-068)。逐條核對表內條件和本卡的候選證據。

入口　`tests/cases/EXT-068.py`　｜　[22 個主責定義](測試逐條對照-main.html#EXT-068)

案例　[E01](跨倉驗收與功能反查-main.md#e01)、[E63](跨倉驗收與功能反查-main.md#e63)、[E80](跨倉驗收與功能反查-main.md#e80)

功能　F05、F06

證據　group-recovery-telegram.json

失敗處理　沿原 Bot、群及 topic 保留停用結果與 update_id。只恢復已授權入口。

<a id="ext-075"></a>

## EXT-075　整合 Connector 0.10.14 與協議 5

W06 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/packages/yuki-agent-connector/pyproject.toml)　｜　相關合併 #946、#949、#950、#952、#953、#967

從擴展現有包核實際依賴、握手、設備、Agent、ACP、收件、取回和執行回條。逐項對照 0.10.12、.13、.14 能力。

**驗收**　舊設備可按能力降級，不能只看協議號。中斷、重啟、共享取消、機主未確認、空閒及改址均續原 journal。

舊卡複核　EXT-007、EXT-008、EXT-009、EXT-010

**上游呼叫追蹤**　[48 個定義、85 組節點，含 2 組待原生驗證](audit/runtime-397.md#ext-075)。逐條核對表內條件和本卡的候選證據。

- T0497、T2736 經 without_file_copies。僅當 native.rawInput 有內容才刪除 diff 區塊的 oldText、newText。沒有原始輸入時，兩份文字可能是唯一編輯依據，要留下。其他區塊與原生時間不變。
- 共驗 EXT-020 的 T4527–T4530，回報按原 run 查證。T0144 需真實 Codex。T0344 需兩個真實終端和獨立人類輸入。未具備條件時保持待驗，不以模擬、DeepSeek 或其他服務代簽。

**全表覆核**　[逐項來源](audit/source-review.md)

- 原生證據覆蓋本卡 20 個定義。E19 核 T0144–T0147、T0214、T0299、T0306–T0309，E48 核 T0343–T0351、T0955。逐項依 Codex、Claude、ACP 或混合情境比對權限、操作和終態。另與 EXT-013 核 T0501。未獲允許不啟動實機或付費代理。

入口　`tests/cases/EXT-075.py`　｜　[275 個主責定義](測試逐條對照-main.html#EXT-075)

案例　[E10](跨倉驗收與功能反查-main.md#e10)、[E19](跨倉驗收與功能反查-main.md#e19)、[E23](跨倉驗收與功能反查-main.md#e23)、[E27](跨倉驗收與功能反查-main.md#e27)、[E40](跨倉驗收與功能反查-main.md#e40)、[E45](跨倉驗收與功能反查-main.md#e45)、[E48](跨倉驗收與功能反查-main.md#e48)、[E51](跨倉驗收與功能反查-main.md#e51)、[E61](跨倉驗收與功能反查-main.md#e61)、[E71](跨倉驗收與功能反查-main.md#e71)、[E72](跨倉驗收與功能反查-main.md#e72)、[E73](跨倉驗收與功能反查-main.md#e73)、[E75](跨倉驗收與功能反查-main.md#e75)

功能　F27、F39、F40、F42

證據　connector-01014-source-diff.json、native-driver-parity.json、acp-discovery-handshake.json、wheel-lock.json、desktop-connector-producer-manifest.json、connector-wire5-compat.json

失敗處理　不得刪本機journal或重新登入帳號。發行版本字串不等wire版本。真Codex/Claude/agy未授權場景列待實測，離線mock不充真端點。

<a id="ext-077"></a>

## EXT-077　環境、代理、快照及休眠

W06 · Python 3.12 env，原 Manager／execd／gVisor／Chromium · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-021](擴展倉庫-提交級任務書-main.md#ext-021)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

維持三檔環境、代理實際生效、整機快照、休眠及升級重建。保存軟體和工作區並標出臨時檔生命期。

**驗收**　快照失敗須阻擋破壞性步驟。還原後驗工作檔、已裝工具、暫存清空及中斷命令未重發。

**保留的回歸條件**

- 驗整機快照及還原在操作當下的權限。重啟後核對 HOME、rootFS 與沙箱外的效果帳本。
- 按 lite、headless、desktop 分別驗終端與檔案、無頭瀏覽器、可接管桌面，切換規格要保留原環境。對照部署的持久工作區和工具，包括 Pillow、openpyxl 及 pypdf。實際把獲授權 PDF 複製到沙箱再抽字，核頁碼、加密或無正文時的報告。
- 明示 YUKI_SANDBOX_IMAGE 時使用該映像，否則從 YUKI_ENVIRONMENT_IMAGE 和有效 browser_mode 推導。明示 YUKI_SANDBOX_BROWSER_MODE 時覆蓋檔位預設，none 使用基礎映像，其餘追加 `-desktop`。對環境與本人設備分別驗 get_environment 的 browser_tabs 與 browser.tabs。設備在線清單由 get_tasks 的 agents={} 提供。
- lite仍宣告browser但回browser_unavailable，headless的computer回display_unavailable。關Chrome只重啟browser而非整桌面。快照restore不得回放已發訊息。代理只開指定端點不放整個私網。 以原 Manager 及封裝層重放 EXT-020 的游標與啟動取消反例，明列故障在哪一層。缺失原生能力時不得回報可用。

**上游呼叫追蹤**　[2 個定義、2 組節點](audit/runtime-397.md#ext-077)。逐條核對表內條件和本卡的候選證據。

- T0683、T0684 分驗實際顯示休眠、重醒、背景程序與 headless 不啟動桌面。容器測試先查執行 UID 可解析、D-Bus、Xvnc 和瀏覽器會話。環境未啟動須記錄失敗，不可直接跳過。

**全表覆核**　[逐項來源](audit/source-review.md)

- 核 YUKI_SANDBOX_PROJECT、YUKI_ENVIRONMENT_SOURCE、YUKI_COMPUTER_RUNTIME 與 YUKI_DESKTOP_WORKSPACE。Manager 的 --root、--workspace、--socket、--code、--snapshots、--media-cache 分驗預設及明示路徑、掛載、讀寫權和重啟後實際選址。

入口　`tests/cases/EXT-077.py`　｜　[61 個主責定義](測試逐條對照-main.html#EXT-077)

案例　[E11](跨倉驗收與功能反查-main.md#e11)、[E20](跨倉驗收與功能反查-main.md#e20)、[E34](跨倉驗收與功能反查-main.md#e34)、[E43](跨倉驗收與功能反查-main.md#e43)、[E44](跨倉驗收與功能反查-main.md#e44)、[E62](跨倉驗收與功能反查-main.md#e62)、[E66](跨倉驗收與功能反查-main.md#e66)、[E67](跨倉驗收與功能反查-main.md#e67)、[E86](跨倉驗收與功能反查-main.md#e86)

功能　F02、F24、F25、F26、F51

證據　sandbox-tier-matrix.json、snapshot-restore-effects.json、proxy-effective-state.json、oci-budget.json

失敗處理　可選OCI與使用者卷獨立限額，不從3GiB偷搬Rust/Python/buildkit暫存。三檔資源是配置初值非性能保證。Docker Desktop防火牆差異需原生驗，不能跨OS假認證。

<a id="ext-080"></a>

## EXT-080　群聊自主接話只走語義控制器

W06 · Rust 1.96.0 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-072](擴展倉庫-提交級任務書-main.md#ext-072)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/semantic-participation.md)　｜　相關合併 #965

保留直接呼叫、同名提及選擇、開放群正常回應、停群恢復與已接納工作。自主接話只接受已啟用的語義控制器提議。

**驗收**　觀測失敗、超時、關閉、legacy 或舊插件送訊號，一律不回退本地評分。驗停群期間插件和舊代次。

資料版次　0160、0168、0186

舊卡複核　CORE-036、EXT-025、EXT-026

**上游呼叫追蹤**　[6 個定義、6 組節點](audit/runtime-397.md#ext-080)。逐條核對表內條件和本卡的候選證據。

**後續呼叫與驗收**　[T3794](audit/runtime-36.md#t3794)

- T1318 由語義接話控制器交出真實狀態。未授權查 /admin/v1/health 回 401，授權後逐欄對照 semantic_participation 的啟用、執行中及模型設定錯誤。公開健康查詢的延遲與歷史隔離另由 EXT-046 在 E39 驗收。

入口　`tests/cases/EXT-080.py`　｜　[146 個主責定義](測試逐條對照-main.html#EXT-080)

案例　[E01](跨倉驗收與功能反查-main.md#e01)、[E07](跨倉驗收與功能反查-main.md#e07)、[E62](跨倉驗收與功能反查-main.md#e62)、[E63](跨倉驗收與功能反查-main.md#e63)、[E64](跨倉驗收與功能反查-main.md#e64)、[E80](跨倉驗收與功能反查-main.md#e80)

功能　F06

證據　participation-v4-delta.json、self-route-delivery.json、group-off-propagation.json

失敗處理　停自主接話，保留直接入口及已接納工作，不恢復本地評分。

<a id="ext-011"></a>

## EXT-011　設備登記、協議與權限目錄

W07 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)　｜　相關合併 #946

按協議 5 握手建立能力快照，裝置、Agent 實例與安裝端各自綁定。

**驗收**　版本不合拒絕，功能缺失不可推定。剛重連即按新握手識別收件與取回。

**保留的回歸條件**

- 把未發布Rust local-agent alpha橋遷為Python，WSS wire 5與設備撤權留同原語義。本機connector仍原Python獨立程序。Server橋可持自己的pending事件journal，但不得複製核心Person/ACL或本機登入。
- 在 /agents/v1/devices 公開 min_connector_protocol 與 connector_protocol，兩值皆為 5。握手檢查整數範圍。保存 instance、owner、grantee、grant、原請求與撤銷鍵。派發前重核核心 Person 與實例。
- CORE-073 提供受權身份與位置。分享和裝置狀態由本插件持有，EXT-050 負責 HTTP 投影。服務先接入撤銷、遲到與失聯的對賬，再驗各端可見結果。
- /agents/v1/connect 先核裝置，再驗首則 hello 和協議。憑據無效關閉碼 4401，握手違規 1008。新連線替換舊連線後僅當前連線可確認 catalog_ack。事件持久接納和對外 ACK 的時序交 EXT-013 驗。斷線保留裝置，撤銷另驗。
- chat token 被拒。A→B 合併不改 namespace。帳號換人不轉設備。舊連線晚到 catalog 不覆新。無 instance 的設備仍在目錄。 協議 4 或 6 拒絕並回 1008 unsupported_connector_protocol。未寫出前離線記 executed=false，已寫出失聯保留 unknown。重連只認當前連線。

[逐路由責任](audit/api-operations.json)　1 項。

資料版次　0179、0183

**上游呼叫追蹤**　[2 個定義、2 組節點](audit/runtime-397.md#ext-011)。逐條核對表內條件和本卡的候選證據。

入口　`tests/cases/EXT-011.py`　｜　[21 個主責定義](測試逐條對照-main.html#EXT-011)

案例　[E09](跨倉驗收與功能反查-main.md#e09)、[E10](跨倉驗收與功能反查-main.md#e10)、[E22](跨倉驗收與功能反查-main.md#e22)、[E23](跨倉驗收與功能反查-main.md#e23)、[E28](跨倉驗收與功能反查-main.md#e28)、[E40](跨倉驗收與功能反查-main.md#e40)、[E45](跨倉驗收與功能反查-main.md#e45)、[E48](跨倉驗收與功能反查-main.md#e48)、[E51](跨倉驗收與功能反查-main.md#e51)、[E71](跨倉驗收與功能反查-main.md#e71)

功能　F27、F28、F39

證據　device-catalog.json、agent-grants.json、protocol-range.json

失敗處理　保留後端與設備原資料，按本版 wire 5 握手，不覆寫原 journal、卷或登入。先用原資料副本演練。退回已釘相容驅動/後端，若已產生新格式事實則只前向修復。

<a id="ext-016"></a>

## EXT-016　事件流、待回答工作與歷史補讀

W07 · Python 3.12 服務端 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-015](擴展倉庫-提交級任務書-main.md#ext-015)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)　｜　相關合併 #945、#950、#953、#954

活動根顯示等待對象、子任務事實及被取代原因，歷史用游標補讀。大編輯存摘要與原結果位置。

**驗收**　斷流、同設備多流、遺漏終態、撤銷或跨頁期間有新事件，核對無重複、倒退和全文洩露。

**保留的回歸條件**

- GET /client/v1/stream 只同步活動根 Work，先排除終態再聚合。舊 works=active 參數可忽略，沒有全量流。由 EXT-017 的 GET /client/v1/works?group=ended 分頁查終態，home 未加 works=active 時保留完整可見視圖。快照按設備和提交共用。先結束 SSE，再完成在途 HTTP。

[逐路由責任](audit/api-operations.json)　8 項。

**上游呼叫追蹤**　[3 個定義、4 組節點](audit/runtime-397.md#ext-016)。逐條核對表內條件和本卡的候選證據。

- T1661 在 SSE 已訂閱且普通 HTTP 尚未完成時分送 SIGTERM 與 SIGINT。SIGINT 須以 0 結束，SIGTERM 可回 0 或 -SIGTERM。普通請求回完整結果，串流見 EOF，訂閱歸零、資料庫擁有者關閉，偵錯日誌不含探針正文。以退出碼和關閉回條驗收，不能用追蹤器的退出標記替代。

入口　`tests/cases/EXT-016.py`　｜　[33 個主責定義](測試逐條對照-main.html#EXT-016)

案例　[E21](跨倉驗收與功能反查-main.md#e21)、[E22](跨倉驗收與功能反查-main.md#e22)、[E29](跨倉驗收與功能反查-main.md#e29)、[E37](跨倉驗收與功能反查-main.md#e37)、[E55](跨倉驗收與功能反查-main.md#e55)、[E59](跨倉驗收與功能反查-main.md#e59)、[E73](跨倉驗收與功能反查-main.md#e73)、[E74](跨倉驗收與功能反查-main.md#e74)

功能　F24、F29、F41

證據　client-resync.json、sse-active-root-sync.json

失敗處理　停止異常串流，憑原游標及當前讀權以分頁補讀。清除失效私有快取，不自動換發憑據。

<a id="ext-017"></a>

## EXT-017　跨入口補充、引用回答與取消

W07 · Python 3.12 服務端 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-015](擴展倉庫-提交級任務書-main.md#ext-015)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/main-agent-runtime.md)　｜　相關合併 #949、#951、#953、#960

區別原會話明示續接、派活者補充、被問者引用回答、移動和取消。按原工作與機主傳遞請求。

**驗收**　錯人引用、過期問題、群中同名或未確認停止均不得喚醒錯根。原生工作成功須優先顯示已核實終態。

**保留的回歸條件**

- 以兩台設備及同一原 entry 跑 Work.input。不依賴 SSE 離線同步的實作，讀回用原請求/Work 收件證據。
- Host自行接納Work的旗標要反映在聊天UI，原QQ工作補充不新增App主輪。維持input無新CAS前提、cancel原expected_revision。這兩者不可為了統一HTTP形狀而混成一個接口。
- 在 /client/v1/works/{id} 下分設 inputs、move 和 cancel。move 用 request_id、conversation_id、previous_id，初次位置版本為空，後續帶最近 move.id。回傳原 source、move、result_delivery 和 move_id 變動，保留已接受的原投遞。
- 斷線重送同一輸入僅一次。換設備仍讀原 ID。另一群友不可見私參數。原 QQ 目標不變。已終態不復活。 單純補充不改交付位置。測兩端同時移動、回應丟失後原鍵重讀、過期移動、群任務、子項與本人以外入口。

[逐路由責任](audit/api-operations.json)　8 項。

資料版次　0176、0178

入口　`tests/cases/EXT-017.py`　｜　[31 個主責定義](測試逐條對照-main.html#EXT-017)

案例　[E10](跨倉驗收與功能反查-main.md#e10)、[E22](跨倉驗收與功能反查-main.md#e22)、[E25](跨倉驗收與功能反查-main.md#e25)、[E26](跨倉驗收與功能反查-main.md#e26)、[E49](跨倉驗收與功能反查-main.md#e49)、[E53](跨倉驗收與功能反查-main.md#e53)、[E72](跨倉驗收與功能反查-main.md#e72)、[E74](跨倉驗收與功能反查-main.md#e74)、[E75](跨倉驗收與功能反查-main.md#e75)

功能　F17、F29、F40、F41、F42

證據　cross-entry-input.json、private-work-move.json

失敗處理　位置衝突時重讀原工作和最新位置。保留相同 request_id 的結果，不反向覆蓋已接納投遞。

<a id="ext-038"></a>

## EXT-038　角色、SOUL 與平台資料

W07 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/chat-media-workspace.md)

統一同一角色的名稱、頭像版本與平台狀態，區分顯示名、本人身份及 SELF。

**驗收**　同名呼叫、改名、平台設定失效及離線恢復，不能把別人寫為角色或重置原狀態。

**保留的回歸條件**

- 發布頭像資產走 CORE-038 受權檔案橋。套用角色與平台能力走 CORE-037/基礎 Gateway。
- 空 SOUL 合法。保存成功但重載失敗分兩欄。兩平台一成功一不支持，不覆蓋共用原圖。普通人看公開角色但不能改。 升級後比對部署者原檔雜湊，已存在的空檔也不自行填入。

**上游呼叫追蹤**　[2 個定義、2 組節點](audit/runtime-397.md#ext-038)。逐條核對表內條件和本卡的候選證據。

入口　`tests/cases/EXT-038.py`　｜　[41 個主責定義](測試逐條對照-main.html#EXT-038)

案例　[E12](跨倉驗收與功能反查-main.md#e12)、[E30](跨倉驗收與功能反查-main.md#e30)、[E62](跨倉驗收與功能反查-main.md#e62)、[E63](跨倉驗收與功能反查-main.md#e63)

功能　F10

證據　character-application.json

失敗處理　保留已生效的 SOUL、頭像版本和各平台結果。部分失敗只查原操作，不重發已成功項。

<a id="ext-040"></a>

## EXT-040　安裝、升級、還原及託管更新

W07 · Rust 1.96.0 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)、[CORE-062](核心倉庫-提交級任務書-main.md#core-062)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)　｜　相關合併 #966、#967

核公開部署清單與摘要、一致備份、Bot 和 Manager 同升。第一次升級先快照沙箱，保留工作區和軟體，清空 /tmp，不重播中斷命令。

**驗收**　缺卷、舊語音設定、過時清單或無法核實上次安裝結果均停止盲試。只允許已開啟的本機或 SSH 託管服務端更新。

[逐路由責任](audit/api-operations.json)　3 項。

資料版次　0187

**上游呼叫追蹤**　[20 個定義、56 組節點](audit/runtime-397.md#ext-040)。逐條核對表內條件和本卡的候選證據。

**後續呼叫與驗收**　[T2406](audit/runtime-36.md#t2406)、[T2407](audit/runtime-36.md#t2407)、[T2408](audit/runtime-36.md#t2408)、[T2409](audit/runtime-36.md#t2409)、[T2940](audit/runtime-36.md#t2940)、[T3794](audit/runtime-36.md#t3794)、[T3799](audit/runtime-36.md#t3799)、[T3802](audit/runtime-36.md#t3802)

- T2406–T2409 在基礎檔及疊加 docker-compose.local.yml 兩種組合展開。預設只有 Bot 和 Manager，Bot 的 /app/webui-config 可寫，啟動時交給執行身分。選 snowluma 卻缺自備映像時 config 須失敗並指出服務和 image。三個服務各驗 json-file，選項只含 max-size=10m、max-file=5。另在部署上查實際輪替。
- 分開核對 Compose 選服務和 Bot 寫檔。單傳 --profile snowluma 能列出服務，Bot 的 COMPOSE_PROFILES 仍可為空。start.sh 只在逗號清單含完整 snowluma 且 SNOWLUMA_CONFIG_OUTPUT 非空時渲染 OneBot。檢查 UID、GID 非數字時拒絕。共享資料在 Bot 掛 /app/snowluma-data，在 SnowLuma 掛 /app/data。另驗 snowluma-runtime 卷由 Bot 寫入，SnowLuma 唯讀。執行目錄存在就要產出啟動檔，與 OneBot 開關分開。
- T2940 按 HTTP_PROXY、HTTPS_PROXY、ALL_PROXY、NO_PROXY 各跑檔案、Shell、混合、明示空值。Compose 小寫優先，檔案小寫可蓋過 Shell 大寫，空字串有效。Bot 收到兩種拼法且有 host.docker.internal:host-gateway，SnowLuma 不繼承。兩種 NO_PROXY 都缺時另核 localhost,127.0.0.1,::1,bot,snowluma。直接啟動若程序已有任一拼法就保留，否則從檔案優先讀小寫，只補大寫。分驗 Bot 初始化前、管理 CLI 及 setup 的部署根目錄，不匯出無關設定。
- T3794 依 Docker 的 Linux 宿主判平台。amd64、x86_64 對應 linux/amd64，arm64、aarch64 對應 linux/arm64。非 Linux 或未知架構須先拒絕。Bot 與環境映像先查本機，缺少才按平台取回。查六個持久卷，缺卷才建立。保留自訂 .env 和覆蓋檔，更新版本，不可擅自覆寫角色名。既有部署不重跑嚮導，已記錄主人時不再配對。
- 從 install.ps1 補驗未顯式選規格且無舊設定時的預設。Docker 記憶體低於 2048 MiB 選 lite，2048 至未滿 4096 選 headless，4096 以上選 desktop。後兩者的環境映像加 -desktop。已有 runtime 就沿用，缺值時僅在 runsc 設有 --overlay2=none 時選用，否則用 runc。
- 升級先以一次性 Bot 的 0:0 執行 setup platforms-migrate --deployment-root /deploy，再 compose up -d --pull missing --remove-orphans。等 /livez 成功才用 Bot 執行身分（預設 10001:10001）執行 setup environment-check。核 UID、產物目錄與鎖的可寫性，透過 Unix socket 讀 environment_status（7 秒），要求 ready=true 且 workspace=/workspace。分驗失效 socket、拒絕連線和環境未就緒，狀態查詢不建立工作。四組受控升級命令另附目標平台實裝、啟動與復原結果。
- 遷移或啟動失敗立即停止。PowerShell 就緒探測每輪先以 3 秒逾時查 /livez，成功才查環境，失敗隔 5 秒再試。從第 0 輪到第 120 輪仍未就緒，取 Manager、Bot 尾端各 40 行後報錯。首次配對中斷若仍有 YUKI_OWNER_NAME 而無 YUKI_OWNER_PERSON_ID，要沿用已記錄的 YUKI_OWNER_REQUEST_ID，缺少才生成。回覆遺失重跑不可重建 Person 或重複授權。
- T3799 無終端且未給 --yes，install.sh 提示確認方式並退出 1，不建目標目錄、不探測 Docker。T3802 分別省略映像及傳空字串，deploy/snowluma.sh 向標準錯誤印用法、退出 2，.env 原位元組不變，無 Docker 呼叫。
- 有效映像先執行 setup snowluma 再 up -d bot snowluma。重入保留憑據、其他 profiles 和 QQ 資料。停用依次驗 setup snowluma --disable、stop snowluma、rm -f snowluma、up -d --no-deps bot，每步失敗即停。舊版不支援 --disable 時不可先停 QQ。核記憶體上限預設 4g、明示 0 解除上限，軟門檻與定期重啟預設都為 0。

入口　`tests/cases/EXT-040.py`　｜　[91 個主責定義](測試逐條對照-main.html#EXT-040)

案例　[E05](跨倉驗收與功能反查-main.md#e05)、[E20](跨倉驗收與功能反查-main.md#e20)、[E24](跨倉驗收與功能反查-main.md#e24)、[E30](跨倉驗收與功能反查-main.md#e30)、[E34](跨倉驗收與功能反查-main.md#e34)、[E39](跨倉驗收與功能反查-main.md#e39)、[E41](跨倉驗收與功能反查-main.md#e41)、[E44](跨倉驗收與功能反查-main.md#e44)、[E50](跨倉驗收與功能反查-main.md#e50)、[E61](跨倉驗收與功能反查-main.md#e61)、[E62](跨倉驗收與功能反查-main.md#e62)、[E63](跨倉驗收與功能反查-main.md#e63)、[E64](跨倉驗收與功能反查-main.md#e64)、[E66](跨倉驗收與功能反查-main.md#e66)、[E69](跨倉驗收與功能反查-main.md#e69)、[E70](跨倉驗收與功能反查-main.md#e70)、[E83](跨倉驗收與功能反查-main.md#e83)、[E86](跨倉驗收與功能反查-main.md#e86)

功能　F01、F02、F04、F09、F11、F38、F48、F51

證據　setup-install.json、deployment-bundle.json、desktop-deploy-consumer-contract.json、single-api-setup.json、upgrade-0187.json

失敗處理　回到上一組已驗安裝器及映像。保留人工設定、登入目錄、掛載與資料卷，涉及新寫依 CORE-043 處理。

<a id="ext-049"></a>

## EXT-049　聊天設定模型、連線與用量

W07 · Python 3.12 服務端 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-015](擴展倉庫-提交級任務書-main.md#ext-015)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/admin-api.md)　｜　相關合併 #944、#960、#962、#961、#963、#964、#965、#966、#967

接 inventory、discover、options、effort、圖像主備、逐用途選擇、訂閱和帳戶用量。只按明示預設或端點與型號保存，具名目的地換鑰。

**驗收**　不得猜供應商、逐家試投、批量改用途或保存即付費。核私聊原文來源、切換失敗保留原選擇、缺能力診斷及在途順序不變。

**保留的回歸條件**

- 顯式fallback鏈、connect_timeout與使用量physical_attempt/unknown來源按實際DTO呈現。移除 utility_structured、conversation_compaction、memory_extraction 三種用途，保留其他有效的結構化 Profile。變更route不改已付Work。
- GET /admin/v1/models/oauth 列狀態，POST /admin/v1/models/oauth/{label} 下分 login、complete、logout。檢查 operator 讀寫資格、回呼一次消費、並行續期、登出及週額度投影。使用原設定 revision 和受保護儲存。
- 先驗 yuki admin model oauth login 對應操作員流程，保留訂閱使用條件提示。回呼過期、取消或第二次提交不得覆寫現有授權。分開驗派發前認證更新一次與派發後的中斷。對照跨週重置、不同 Profile 共用帳戶及已在途工作。日誌與交接包不得含憑據。
- 單改 Profile／路由且執行器已備妥時驗 hot_reload。embedding、vision、asr、search 連接或有效金鑰變更須回 restart，同批路由一併等待。以 matches_loaded 比對磁碟與運行中設定。在途請求保留原連接。
- 保留舊 model_profiles.toml 的其他設定及密鑰引用。讀到 utility_structured、conversation_compaction、memory_extraction 任一舊用途或同名備援鏈時略過並提示，直到下一次已授權的管理儲存才移除。另驗舊設定的離線 migrate-legacy、原地再次執行與未變更的合法路由。
- 安裝、Admin API、CLI、載入和熱更新共用 CORE-065 的連接選擇。分驗主、備及用途專用 Profile。模式、密鑰和非聊天連接的改動標明須重啟，生效前保留舊快照。不得從環境殘留的金鑰啟用退役後端。模型 OAuth 的本機回呼與管理 API 的 Bearer 身份分開驗。
- 語義觀測與聊天 Profile 分開。逐一驗 jev、tencent_jev、aliyun_decision、custom 的已存模型與地址。yuki admin model semantic use 連同憑據引用一起保存，保存時零上游請求。更新其他模型時省略 semantic_observation 要保留舊段，明確清空才回用原環境來源。
- `yuki admin model migrate-legacy` 在主入口提前分派，走離線遷移而非線上管理請求。分驗省略 revision 採用讀到的版本、明示版本衝突、重入及無付費請求。`model apply` 的 .json 與 TOML 輸入分開驗，密鑰更新讀指定環境變數。
- 一般設備和 connector token 不得改 route。已提交後斷網可查同一操作。變更配置後舊已付 Work 仍封存原 Profile。舊端省略必要版本參數收到原校驗錯，不製造新預設。 個人聊天憑據不能取得管理權。過期或重複回呼、錯誤帳戶、週限及未報用量各自給明確結果。DTO、日誌與安裝包不得保存令牌。 個人聊天憑據不得登入模型管理路由。核對 OAuth 取消、失效、登出、額度耗盡、設定未載入與用量未回報，不得把狀態混為成功或零。

[逐路由責任](audit/api-operations.json)　10 項。

資料版次　0161、0184、0185

舊卡複核　CORE-048

**上游呼叫追蹤**　[6 個定義、6 組節點](audit/runtime-397.md#ext-049)。逐條核對表內條件和本卡的候選證據。

**後續呼叫與驗收**　[T3818](audit/runtime-36.md#t3818)

- T3818 原測試只搜尋兩個名稱。config/model_profiles.example.toml 和 config/model_profiles.providers.example.toml 都要經真實解析器及管理正規化。分別注入三條退役路由和同名備援，每一名稱在一次正規化只警告一次，最後一項移除後省略空 fallbacks 表。驗合法的結構化 Profile、其他備援順序及環境引用不變，未知備援用途仍報錯。

**全表覆核**　[逐項來源](audit/source-review.md)

- 分驗 /ai secret 的 auto、model、provider、connection、semantic、embedding 六種模型入口。cancel 核身分後回覆無暫存，use 走敏感輸入處理，未授權拒絕，通過身分和權限檢查後仍只回用法。兩者都不能寫入、切換或試投，核遮蔽與提醒撤回。
- 模型密鑰的六個寫入入口均需超管本人私聊。對引文移除敏感原文與附件，對編輯事件只遮蔽，不將其當作新密鑰提交。

入口　`tests/cases/EXT-049.py`　｜　[109 個主責定義](測試逐條對照-main.html#EXT-049)

案例　[E05](跨倉驗收與功能反查-main.md#e05)、[E17](跨倉驗收與功能反查-main.md#e17)、[E22](跨倉驗收與功能反查-main.md#e22)、[E31](跨倉驗收與功能反查-main.md#e31)、[E41](跨倉驗收與功能反查-main.md#e41)、[E42](跨倉驗收與功能反查-main.md#e42)、[E44](跨倉驗收與功能反查-main.md#e44)、[E50](跨倉驗收與功能反查-main.md#e50)、[E56](跨倉驗收與功能反查-main.md#e56)、[E61](跨倉驗收與功能反查-main.md#e61)、[E63](跨倉驗收與功能反查-main.md#e63)、[E64](跨倉驗收與功能反查-main.md#e64)、[E77](跨倉驗收與功能反查-main.md#e77)、[E78](跨倉驗收與功能反查-main.md#e78)、[E83](跨倉驗收與功能反查-main.md#e83)、[E84](跨倉驗收與功能反查-main.md#e84)

功能　F06、F08、F09、F11、F12、F13、F44、F45、F48、F49

證據　desktop-admin-dto.json、model-oauth-admin.json

失敗處理　保留既有付款鏈、原設定版本與登出紀錄。重試登入不得再次消費已用回呼。

<a id="ext-081"></a>

## EXT-081　逐圖投遞、平台引用及原生回條

W07 · Rust 1.96.0 Telegram／Feishu · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[EXT-004](擴展倉庫-提交級任務書-main.md#ext-004)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/platform-adapters.md)

逐個驗 Telegram、飛書與 Lark 的圖片、文件、回覆、撤回和版本相容。

**驗收**　部分成功、引用不可見或調換 Bot 時，保存原平台及原生鍵。飛書回條須能交回原操作查證。

**保留的回歸條件**

- 按核心的逐段計畫分別驗 QQ、Telegram、飛書與 Lark。圖片單獨成條，caption 不得把兩段合成一段。核實原 Bot 的 file_id、應用租戶、媒體權限、引用和實際寄件人。EXT-004 提供 Telegram 原包的成功與拒絕回條。
- 統一輸出每段的原生定位、來源、類型、確認狀態與撤回結果。平台超時或只收到部分回條時保留未知項，不重送已成功的圖片。
- 圖片夾文字時實收順序與逐段鍵一致。TG topic與Feishu tenant不交叉引用。中段超時重啟不補送已未知部分。撤權後typing不續。

資料版次　0157

舊卡複核　CORE-032、EXT-006

入口　`tests/cases/EXT-081.py`　｜　[21 個主責定義](測試逐條對照-main.html#EXT-081)

案例　[E01](跨倉驗收與功能反查-main.md#e01)、[E03](跨倉驗收與功能反查-main.md#e03)、[E21](跨倉驗收與功能反查-main.md#e21)、[E38](跨倉驗收與功能反查-main.md#e38)、[E63](跨倉驗收與功能反查-main.md#e63)、[E67](跨倉驗收與功能反查-main.md#e67)、[E74](跨倉驗收與功能反查-main.md#e74)

功能　F04、F05、F14、F23、F41

證據　gateway-image-split-parity.json、native-reply-file-map.json、published-delta-replay.json

失敗處理　原版本原包仍可重現。新能力失敗回鎖原tuple，不把新逐段effects壓成一筆舊send而重派。

<a id="ext-012"></a>

## EXT-012　首次委派、批准與安全續接

W08 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/main-agent-runtime.md)　｜　相關合併 #946、#948、#949、#951、#954、#960

登記外部任務、觀察或接管方式、原生會話、機主批准和取消結果。待批列表只取摘要，詳情才讀進度。

**驗收**　多請求並列、大進度、接管失聯及 Yuki 自身故障不得吞掉原工作、複製副本或誤判完成。

**保留的回歸條件**

- 機主按實例授權 Person。新建與接續分開核 scope。接續取同一原生會話最近一次 Yuki 輸入的範圍，缺紀錄依上游預設，受授人只能收窄。permission 交機主，question 交委派人。續接方可等下一個結果。只把 Claude 的選型套到主會話。
- 指定 executor.model 時 model_scope 預設 main。只有明選 all 且實例宣告 model_all 才可擴到其他調用。單有 model_scope 而缺模型須拒絕。分開記錄請求、驅動接納與實際回報。分享者撤權後不得用舊目錄或原會話擴權。

資料版次　0159、0175、0180

**上游呼叫追蹤**　[40 個定義、50 組節點](audit/runtime-397.md#ext-012)。逐條核對表內條件和本卡的候選證據。

- T0637–T0639、T0643、T0786、T0787 由委派端驗答覆剩餘數、未知結果、跨頁游標、各方公開內容和背景任務。取消回條與原生停止分列。T0809、T0813、T0814、T0816、T0817、T0819 驗釋放重試不可錯用別的會話、阻塞重連或傷及新持有人。
- T0344 觀察限定既有會話，不能借授權或指定模型。只允許 watch 與 detach。輸入、回答、代拒和控制均不得派發。停止觀察只解除關係，保留人類終端。與 EXT-075 分別交原生證據。

**全表覆核**　[逐項來源](audit/source-review.md)

- start_subtask.executor 須含 agent，另核 device、model、model_scope。scope 分開核 write_paths、network、commands 和省略預設。T0799、T0800、T0801 各在 chat_completions、claude_messages、openai_responses 收集三組，逐一驗前綴穩定、觀察通知和兩次委派逆序完成。

入口　`tests/cases/EXT-012.py`　｜　[140 個主責定義](測試逐條對照-main.html#EXT-012)

案例　[E07](跨倉驗收與功能反查-main.md#e07)、[E19](跨倉驗收與功能反查-main.md#e19)、[E27](跨倉驗收與功能反查-main.md#e27)、[E28](跨倉驗收與功能反查-main.md#e28)、[E48](跨倉驗收與功能反查-main.md#e48)、[E49](跨倉驗收與功能反查-main.md#e49)、[E51](跨倉驗收與功能反查-main.md#e51)、[E63](跨倉驗收與功能反查-main.md#e63)、[E67](跨倉驗收與功能反查-main.md#e67)、[E72](跨倉驗收與功能反查-main.md#e72)、[E75](跨倉驗收與功能反查-main.md#e75)

功能　F27、F28、F40、F42

證據　native-operations.json、share-scope-revocation.json

失敗處理　暫停新委派。已受理的操作按舊會話與 journal 查證，保留撤權與待批准狀態。

<a id="ext-014"></a>

## EXT-014　本人電腦和收件目錄的獨立授權

W08 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)　｜　相關合併 #946、#952

無 Agent 也可操作本人已授權電腦。受限分享只覆蓋 ~/Yuki-Received 內所有檔案，含他人放入的檔案，支援列出、取回、複製和送聊。

**驗收**　同名保留兩份。路徑跳脫、範圍外連結、命令與畫面拒絕。撤銷或關閉完整訪問後立即停止互傳。

**保留的回歸條件**

- 此卡只接本人terminal/files及普通localfull_access，GUI由EXT-076。固定device來源與copy_file to_device目的地。不能以已裝Agent或superuser身分取代本機授權。
- 區分查詢失敗與原命令失敗，read/control 依原 run ID 查本人設備或 Manager。
- 關閉開關後舊 run 可查/定向停止，不可新命令或 stdin。撤設備後只讀伺服器既存收據。傳輸中斷查原 key 不覆寫別檔。 分享 Agent 不開啟本機檔案及 Shell。未知 run 回可辨識原因，不能重新發一條命令。

資料版次　0183

**上游呼叫追蹤**　[8 個定義、12 組節點](audit/runtime-397.md#ext-014)。逐條核對表內條件和本卡的候選證據。

入口　`tests/cases/EXT-014.py`　｜　[59 個主責定義](測試逐條對照-main.html#EXT-014)

案例　[E10](跨倉驗收與功能反查-main.md#e10)、[E15](跨倉驗收與功能反查-main.md#e15)、[E20](跨倉驗收與功能反查-main.md#e20)、[E43](跨倉驗收與功能反查-main.md#e43)、[E67](跨倉驗收與功能反查-main.md#e67)、[E71](跨倉驗收與功能反查-main.md#e71)

功能　F25、F26、F27、F39

證據　computer-byte-cursors.json

失敗處理　撤銷新控制資格，保留原 run 的授權查詢與精確取消。禁止自動重開終端。

<a id="ext-018"></a>

## EXT-018　ACP 編輯器會話與遺失回合

W08 · Python 3.12 服務端 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)　｜　相關合併 #960

維持 ACP A 的能力交握、會話身份、工具事件與取消。失去回答後依原會話查工作。

**驗收**　重連、換客戶端、重用識別碼或回合中斷時不新建重覆效果，不能向編輯器帶出其他會話私料。

**保留的回歸條件**

- ACP A與本機driver ACP B是兩個方向。本卡是Python 3.12 stdio→Yuki個人HTTP的薄adapter。不引入第二個agent loop，也不因上游ACP掃描改用未批准v2。
- 原 prompt 的多根結果讀 works，僅單根時另兼容 work。處理 input_disposition 的 open、sending、closed、withdrawn。按 0177 的原範圍取消。
- ACP 使用個人 URL、權杖來源與入口綁定，狀態目錄由 `--state-dir` 覆蓋 YUKI_ACP_STATE。獨立驗未提供裝置憑據時以失敗狀態退出，啟動錯誤與日誌只進 stderr，不混入 stdio 協議。結束時關閉原 Agent。
- 同設備開兩 session 歷史不串。load 物理模型請求為零。斷 stdio 不取消。unsupported MCP/方法明示，不代啟任意 server。 同內容兩次 RPC 仍是兩個請求。取消後重連只讀原 affected 集合，不新增或取消旁支工作。

[逐路由責任](audit/api-operations.json)　3 項。

資料版次　0177

**上游呼叫追蹤**　[4 個定義、5 組節點](audit/runtime-397.md#ext-018)。逐條核對表內條件和本卡的候選證據。

- 與 EXT-012 共驗 T0590、T0497 經過的既存遺失回條處理。僅 ACP 驅動、原回條為 unknown 且原因屬 _ACP_TURN_LOST 時，終結仍待結算的非 watch 運行。保持結果 unknown、pending=false 和原原因。已結算、觀察、SDK 原生會話不得套用此規則或重發。

入口　`tests/cases/EXT-018.py`　｜　[73 個主責定義](測試逐條對照-main.html#EXT-018)

案例　[E10](跨倉驗收與功能反查-main.md#e10)、[E21](跨倉驗收與功能反查-main.md#e21)、[E22](跨倉驗收與功能反查-main.md#e22)、[E25](跨倉驗收與功能反查-main.md#e25)、[E49](跨倉驗收與功能反查-main.md#e49)、[E61](跨倉驗收與功能反查-main.md#e61)、[E75](跨倉驗收與功能反查-main.md#e75)

功能　F29、F42

證據　editor-acp-load.json、acp-prompt-ownership.json

失敗處理　暫停新的 ACP session。載入時依原帳本重放可讀結果，不重新提交已接納的 prompt。

<a id="ext-048"></a>

## EXT-048　本人記憶、偏好、安排及文字技能

W08 · Python 3.12 服務端 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[EXT-015](擴展倉庫-提交級任務書-main.md#ext-015)、[EXT-038](擴展倉庫-提交級任務書-main.md#ext-038)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/skills/__init__.py)　｜　相關合併 #960

驗桌面事實維護和聊天入口下的版本技能、退休、恢復、發布、匯出。一般成員未獲批前只供本人私聊。

**驗收**　公開連結先預覽全文和來源，另訊確認。來源變更、舊版覆寫、越權發布、席位不足及撤銷時核目錄可見性。

**保留的回歸條件**

- 沿 CORE-035 已公開的具作用域 fact 讀寫，接 CORE-033 的本人 scope 與 CORE-026 領域。不以背景維護 grant 代本人。排程沿 CORE-018，角色資產用 EXT-038。
- 本人 /ai memory 和 /ai preference 與管理員指名操作分開測。核記憶證據、解釋、衝突、更正、失效和恢復。偏好 list、set、delete 交實際讀回。本人入口冒用 user 參數不得切換目標，禁止把管理診斷操作放到本人路徑。
- 兩設備同 UUID 重試更正只寫一次。舊 revision 明確衝突。他人共同群事實可讀但不可改。積壓的個人更正不喚起 Main。刪掉資料後不能重放舊內容。

[逐路由責任](audit/api-operations.json)　15 項。

資料版次　0184

**跨卡核對**　[上游執行期對照](audit/runtime-397.md)

- T1139 刪單一事實立即生效，回覆提供 /ai memory restore <id>。刪整個人物使用預覽加另訊確認，清理後查群核心仍在、本人私聊事實不再可見。

**全表覆核**　[逐項來源](audit/source-review.md)

- 本人私聊直接用 /ai memory profile show、history、diff、rollback、lock、unlock，另有 resident status 與 episodes status。後兩者不帶多餘參數。/ai memory 和 /ai preference 省略操作時各自列出 list。
- 畫像必選 private 或 public。history 可多帶一個版本，diff 要兩個，rollback 要一個，版本限正整數。驗群聊、冒用他人、錯版、並發更新與多餘參數。回滾核跳過失效依據的數量、前後版本、鎖定狀態、撤回提示及下次夜間整理後生效。
- 本人入口的八個畫像與狀態操作不接受 user 加 Person ID，即使填自己的 ID 也要拒絕。memory list 不接受 all 或指定他人。另測 memory conflicts 的顯式目標，由領域服務核同一人或現任超管。不可把管理端參數直接套到所有自助入口。

入口　`tests/cases/EXT-048.py`　｜　[29 個主責定義](測試逐條對照-main.html#EXT-048)

案例　[E02](跨倉驗收與功能反查-main.md#e02)、[E08](跨倉驗收與功能反查-main.md#e08)、[E21](跨倉驗收與功能反查-main.md#e21)、[E22](跨倉驗收與功能反查-main.md#e22)、[E47](跨倉驗收與功能反查-main.md#e47)、[E63](跨倉驗收與功能反查-main.md#e63)、[E79](跨倉驗收與功能反查-main.md#e79)、[E84](跨倉驗收與功能反查-main.md#e84)

功能　F07、F18、F20、F46、F49

證據　desktop-personal-mutations.json

失敗處理　更正或排程衝突時以原事實及最新版本重讀，既有更正與已領取的排程不倒退。

<a id="ext-070"></a>

## EXT-070　伺服器改址後沿用設備記錄

W08 · Python 3.12（原 connector） · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)

同安裝端與同服務身分沿用 journal、在途請求、領取與回報。換服務或換人時重新判斷授權。

**驗收**　改址後回條遲到、雙端競領、未知結果及重啟，不能重派或把舊授權轉給另一個端點。

**保留的回歸條件**

- 以 wire 5 測改址，wire 4 舊資料只用於命名空間回讀及不相容負例。
- 同一 device 改 URL 查舊 operation。別的 device 不可認領。離線未知不變成功，不自啟動原本停止的服務。

入口　`tests/cases/EXT-070.py`　｜　[5 個主責定義](測試逐條對照-main.html#EXT-070)

案例　[E10](跨倉驗收與功能反查-main.md#e10)、[E23](跨倉驗收與功能反查-main.md#e23)、[E45](跨倉驗收與功能反查-main.md#e45)、[E70](跨倉驗收與功能反查-main.md#e70)

功能　F27、F38

證據　connector-address-continuity.json

失敗處理　原安裝保留全部回執及本機設定。舊 reader 若不能讀新表示拒絕降級。可回原 URL，不改 device、不清庫。

<a id="ext-079"></a>

## EXT-079　分開 Rust 記憶維護與 Python 工作流

W08 · Python 3.12 workflow，保留已發Rust hygiene · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-073](擴展倉庫-提交級任務書-main.md#ext-073)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/memory-v2.md)

Rust 持有權限、版本、證據、品質整理及正式寫入。Python 協調自省、提煉、Dream、向量和預算。保留 hygiene 與 FTS 維護。

**驗收**　資料競寫、來源撤回、過期預覽與重試，拒絕第二寫入者。維護索引不觸發舊聊天歷史重建。

**保留的回歸條件**

- MEMORY_DREAM_ENABLED 預設 true，按 Asia/Shanghai 每日 05 時及輪詢 60 秒測排程。無向量配置仍可執行。明寫 false 不補跑。輸出預設 16384，保留舊部署明寫的 4096。驗自省批次上限新舊環境變數的優先順序。
- `/ai admin memory search` 分開驗 `person <Person ID> <query>` 與 `group <Space ID> <query>`，缺目標、缺查詢及撤權不可擴大範圍。CLI 的 resident show、set 可指定 --space 或 --self，兩者互斥且必須選一個。unlock、select 只接受 --space，不能向 SELF 開放。
- 同一維護操作不能被兩插件各認領。模型已付/未套用重啟不重購。profile來源在生成與套用間被忘，apply應拒。群前5與人物私有內容不交叉。

資料版次　0162、0164、0165

舊卡複核　CORE-035、EXT-036

入口　`tests/cases/EXT-079.py`　｜　[15 個主責定義](測試逐條對照-main.html#EXT-079)

案例　[E09](跨倉驗收與功能反查-main.md#e09)、[E16](跨倉驗收與功能反查-main.md#e16)、[E32](跨倉驗收與功能反查-main.md#e32)、[E46](跨倉驗收與功能反查-main.md#e46)、[E47](跨倉驗收與功能反查-main.md#e47)、[E50](跨倉驗收與功能反查-main.md#e50)、[E57](跨倉驗收與功能反查-main.md#e57)、[E61](跨倉驗收與功能反查-main.md#e61)、[E63](跨倉驗收與功能反查-main.md#e63)、[E81](跨倉驗收與功能反查-main.md#e81)、[E82](跨倉驗收與功能反查-main.md#e82)

功能　F21、F22、F47

證據　maintenance-role-split.json、resident-profile-workflow.json、workflow-language-parity.json

失敗處理　新workflow驗證前不替換既有部署。Rust hygiene0.1.0仍獨立可裝。搬私庫需EXT-055/060/061，不把新程式裝好當資料已導。

<a id="ext-013"></a>

## EXT-013　插件 ACK 與原工作通知

W09 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/main-agent-runtime.md)

持久化 ACK、原 Work、回覆因果鍵、目標與交付回條。重啟後按原鍵查證。

**驗收**　在 ACK 前後、停用、原工作已終止或通知成功後中斷，驗不錯投、不重送及可清除。

**保留的回歸條件**

- 加入control receipt與Work control input同交易、permission問答remaining、turn_end送達與native事件亂序。確定未啟動才failed。送出未知不以事件缺號猜未執行。
- ACP 中途發言綁抵達時的執行。分開投影最近三則發言、最新動作、本輪結果、後續活動及背景工作，詳情反序分頁。每個受撤銷影響的在途委派只通知原父項一次。
- 以本人與受授人分別驗最近三則公開發言、最新動作、進行中預覽及原生用量。ACP 交錯兩輪插話，回傳游標不得把較晚活動誤作原輪最終結果。
- 以 Antigravity 的 ACP 回合驗中途發言，與 Codex、Claude Code 分開記錄。交錯兩次委派後，最近三則發言、最新動作、已交回結果及後續背景活動都要歸回原執行。
- 3 先於 2。在插件 commit/網路 ACK/核心 commit/清 pending 間逐個 kill。問題及終態各一次、進度可合併。終態 Work 不公開 late private。 回合外進度不復活會話。撤銷後才到的結果只結算原操作，正文不得再交父項。關停時不擅自取消在途委派。

資料版次　0159

**跨卡核對**　[上游執行期對照](audit/runtime-397.md)

- 插件端只負責驗原工作通知和 ACK。委派端的答覆、進度及釋放由 EXT-012 主驗。交叉檢查 T0787 的晚到結果，通知重試不能補發已交付的結果。

**全表覆核**　[逐項來源](audit/source-review.md)

- T0501 要有真實 Claude 權限請求遭拒及 CLI 退出的原生回條。交叉核 EXT-075 的釋放紀錄和原工作關係。缺權限時保留待驗。

入口　`tests/cases/EXT-013.py`　｜　[78 個主責定義](測試逐條對照-main.html#EXT-013)

案例　[E07](跨倉驗收與功能反查-main.md#e07)、[E10](跨倉驗收與功能反查-main.md#e10)、[E19](跨倉驗收與功能反查-main.md#e19)、[E23](跨倉驗收與功能反查-main.md#e23)、[E27](跨倉驗收與功能反查-main.md#e27)、[E28](跨倉驗收與功能反查-main.md#e28)、[E40](跨倉驗收與功能反查-main.md#e40)、[E45](跨倉驗收與功能反查-main.md#e45)、[E48](跨倉驗收與功能反查-main.md#e48)、[E49](跨倉驗收與功能反查-main.md#e49)、[E51](跨倉驗收與功能反查-main.md#e51)、[E60](跨倉驗收與功能反查-main.md#e60)、[E63](跨倉驗收與功能反查-main.md#e63)、[E65](跨倉驗收與功能反查-main.md#e65)

功能　F17、F27、F28、F31

證據　relay-barriers.json、delegation-progress-late.json

失敗處理　保留未交事件與原 ACK 水位。恢復後只補未確認的事件，不重啟原生任務。

<a id="ext-033"></a>

## EXT-033　Dream 輪替、合併與發布

W09 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/memory-v2.md)　｜　相關合併 #683、#941、#942、#947

無向量仍能整理。按時區、會話、未讀經歷輪替，預設每夜 48 組，提煉與合併共享 48 次呼叫，畫像及目錄收尾另計。

**驗收**　保留原明示預算。壞 ID、單組失敗、滿額與重啟不得卡住其他會話或重購，核按實際發布水位續處理。

**保留的回歸條件**

- 僅 completed 或 partial_failed 的正式收尾（含零簇）可在同一交易寫 published_state_event_id 和 published_at。水位取當時最大事實狀態審計鍵，不能改用訊息時間或 snapshot_max_fact_id。重試、取消、終態重入不發布，併入已發布舊事實的替換關係同樣等候。
- 預設啟用 Dream。明寫 MEMORY_DREAM_ENABLED=false 須跳過補跑，既有輸出上限不能由新範本覆蓋。
- 管理聊天入口 `/ai admin memory dream rollback` 另收 `operation <id>` 或 `run <id>`。單操作與整批復原各查影響範圍及回覆，驗不存在的 ID、其他批次不變和重複操作。只給任務 ID 不得當成整批還原。
- 模型已付後插件重啟不重購。來源改但筆數相同不能套。未知 commit 先查原操作。滿額允許合法 DB 收尾。 跨日休眠、同時啟動、文字分組、發表前兩次改寫、部分失敗與收尾後崩潰逐一回放。校驗發布版本、補跑次數、費用與當前可見性。

資料版次　0181、0182

**上游呼叫追蹤**　[6 個定義、6 組節點](audit/runtime-397.md#ext-033)。逐條核對表內條件和本卡的候選證據。

- T0982、T0984、T0988 所經 _check_plan_sources 在提交前分批重讀來源。跨 512 筆邊界加入刪除、修訂、合併人物和群可見範圍變更。核對當前根身份，來源不符或歸屬不全時停止該次提交，不得推前發布水位。

入口　`tests/cases/EXT-033.py`　｜　[58 個主責定義](測試逐條對照-main.html#EXT-033)

案例　[E12](跨倉驗收與功能反查-main.md#e12)、[E32](跨倉驗收與功能反查-main.md#e32)、[E47](跨倉驗收與功能反查-main.md#e47)、[E57](跨倉驗收與功能反查-main.md#e57)、[E62](跨倉驗收與功能反查-main.md#e62)、[E63](跨倉驗收與功能反查-main.md#e63)、[E81](跨倉驗收與功能反查-main.md#e81)

功能　F21、F22

證據　dream-preview.json、dream-no-embedding.json、dream-publish-recovery.json

失敗處理　中斷時保留前一份已發布畫像與目錄。只續跑同一計畫未結項，已付步驟不重買。

<a id="ext-035"></a>

## EXT-035　自省寫入經歷與 SELF

W09 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/self-reflection.md)　｜　相關合併 #941

以真實事件和工具回條形成經歷，保留原話、本人、群、批次與斷點。遵守時區、靜默窗、批量及每日預算。

**驗收**　失權、原話刪除、遲到回條及重啟後不得重寫同一批次或繞過 Dream 直接補提煉舊聊天。

**保留的回歸條件**

- 用輔助模型與維護 grant，驗原 tool evidence。不以 Dream 流程代產自省 checkpoint。
- 同一段SELF活動只寫一條經歷，維持事件／工具來源及私有可見。P2.1壓縮不是定期重買全庫敘事。保存原付費checkpoint，週期費用未知分欄。Rustalpha現有前臺退讓與context fixture要移植。
- 自省途中啟動 Dream，既有自省可繼續。拆分記錄自省、整理和聊天各自的排程與用量。
- `MEMORY_SELF_REFLECTION_MAX_BATCHES_PER_RUN` 缺值才沿同來源舊鍵 `MEMORY_SELF_REFLECTION_MAX_SESSIONS_PER_RUN`，兩者均缺時預設 32。管理聊天的 `self-reflection retry` 只接受數字批次編號。`status [run_id] [頁碼]` 預設第 1 頁，拒絕非正頁碼。對 run、retry、status 驗小寫子命令，不把外層的大小寫正規化擴及這三個字串。
- 私聊證據不能外溢到 global。額滿後可套已付 checkpoint。無事可寫正常。撤權/遺忘後晚返不得回填。

資料版次　0163、0165、0182

**跨卡核對**　[上游執行期對照](audit/runtime-397.md)

- T1022、T1025 從自省輸出直接追到經歷，保留原話和標題，日間不得提早改已發布索引。核 memory_self_reflection_schedule_hours 每個逗號分項都在 0 至 23，含空項、越界或非數字要報錯。

入口　`tests/cases/EXT-035.py`　｜　[32 個主責定義](測試逐條對照-main.html#EXT-035)

案例　[E32](跨倉驗收與功能反查-main.md#e32)、[E47](跨倉驗收與功能反查-main.md#e47)、[E54](跨倉驗收與功能反查-main.md#e54)、[E57](跨倉驗收與功能反查-main.md#e57)、[E60](跨倉驗收與功能反查-main.md#e60)、[E62](跨倉驗收與功能反查-main.md#e62)、[E63](跨倉驗收與功能反查-main.md#e63)、[E81](跨倉驗收與功能反查-main.md#e81)

功能　F19、F21、F22

證據　reflection-scope.json

失敗處理　保留原批次、費用與工具紀錄。只續接未完成項，不重複建立 SELF 經歷。

<a id="ext-057"></a>

## EXT-057　限制移交診斷內容

W09 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-041](核心倉庫-提交級任務書-main.md#core-041)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

只導仍有權保留的事件和診斷摘要，按原保留期刪除，標記已清及待清。

**驗收**　密鑰、命令私參、重複編輯全文或已忘記片段出現在匯出物即拒絕。

**保留的回歸條件**

- Rustalpha私trace→Python只搬未過期、仍有scope之內容。期滿或已忘原件不可因移植重新TTL。沒有trace不判成effect未發。
- 已到期/已忘/缺 trace 三例。匯出不能讀 canary，沒有 trace 不代表操作未執行。

入口　`tests/cases/EXT-057.py`　｜　以跨倉情境和本倉實測驗收

案例　[E12](跨倉驗收與功能反查-main.md#e12)

功能　F34、F35

證據　trace-import.json

失敗處理　保留期限、讀權與清除紀錄無法對賬時，停止接管並保留原件。新寫或遺忘後按 CORE-043 前向修復，不回灌舊快照。

<a id="ext-058"></a>

## EXT-058　移交頭像與平台狀態

W09 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-041](核心倉庫-提交級任務書-main.md#core-041)、[EXT-038](擴展倉庫-提交級任務書-main.md#ext-038)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

保存每個角色頭像原件、版本、平台定位和上一次發布狀態。

**驗收**　版本落後、來源缺失或平台暫停時，不重設其他平台資料或重新發布。

**保留的回歸條件**

- Python角色工作流保原SOUL及頭像版本引用，renderer設定hash同步但不改歷史聊天。素材存在不能推定已套每個平台。
- 兩版頭像、過期引用、磁碟與活躍設定不同。重新導入不發平台請求、不以圖片存在推定平台已套用。

入口　`tests/cases/EXT-058.py`　｜　以跨倉情境和本倉實測驗收

案例　[E12](跨倉驗收與功能反查-main.md#e12)

功能　F10、F34

證據　character-import.json

失敗處理　頭像版本及平台操作無法對賬時，停止接管並保留原件。新寫或遺忘後按 CORE-043 前向修復，不回灌舊快照。

<a id="ext-062"></a>

## EXT-062　接回 Telegram 的原 Bot 游標

W09 · Rust 1.96.0 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-041](核心倉庫-提交級任務書-main.md#core-041)、[EXT-004](擴展倉庫-提交級任務書-main.md#ext-004)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

分 Bot 保存原群、更新鍵、最後確認位置和已交付回條。

**驗收**　切換 Bot、未確認頁重送及停群恢復，不能跳號、越權或形成第二次出站。

**保留的回歸條件**

- Rust Telegram沿原Bot update_id連續前綴，不從message_id或最大事件ID推斷offset。已公開EXT-003接納不替代真實舊卷游標採樣。
- 同 chat 兩個 Bot、一次 commit 前崩潰。導入兩次不新 ACK，保原能證前綴及合法重投。

入口　`tests/cases/EXT-062.py`　｜　以跨倉情境和本倉實測驗收

案例　[E12](跨倉驗收與功能反查-main.md#e12)

功能　F05、F34

證據　telegram-import.json

失敗處理　原 Bot 的 update_id 和接納前綴無法對賬時，停止接管並保留原件。新寫或遺忘後按 CORE-043 前向修復，不回灌舊快照。

<a id="ext-076"></a>

## EXT-076　本人設備和環境的 Computer 與 Browser

W09 · Python 3.12，原生系統介面／CDP 適配 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-014](擴展倉庫-提交級任務書-main.md#ext-014)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)

按設備實際能力操作標籤、節點、輸入、畫面、視窗與檔案。分開本人和伺服器環境。

**驗收**　過期節點、錯視窗、接管、收件權限或撤權不允許控制。重試不得重做已確認輸入。

**保留的回歸條件**

- 鎖display/window/geometry/scale與原裝置，按macOS AX／Win32 UIA等平台現有能力運作。route/hit/zoom、修飾鍵、三擊、中鍵、重複鍵與落點回顯按上游schema。取圖用專用尺寸上限與原版hash，browser CDP執行由正確owner。不能捏造所有平台皆支持背景輸入。sleep/wake/snapshot/restore/paste之機器生命週期僅Yuki自己環境，不映成本人機器破壞性操作。
- 允許按實際權限列已開分頁。顯示器熱插拔重新取目錄及幾何資訊，失效目標停止操作。
- 指定背景窗被擋、換Space、視窗消失、顯示器拔除各回確切unsupported／失效定位，不退到前臺全桌面。撤權後新鍵盤輸入零。Browser及Computer不能偷走shell來繞授權。

**上游呼叫追蹤**　[2 個定義、2 組節點](audit/runtime-397.md#ext-076)。逐條核對表內條件和本卡的候選證據。

入口　`tests/cases/EXT-076.py`　｜　[46 個主責定義](測試逐條對照-main.html#EXT-076)

案例　[E20](跨倉驗收與功能反查-main.md#e20)、[E67](跨倉驗收與功能反查-main.md#e67)

功能　F26

證據　computer-browser-capabilities.json、background-window-negative-matrix.json、display-removal.json

失敗處理　全局能力不支持時不加高權限fallback。平台實測逐欄分開，未測Windows不能拿Mac輸出填PASS。

<a id="ext-034"></a>

## EXT-034　經歷提煉工作流取代歷史重建

W10 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-079](擴展倉庫-提交級任務書-main.md#ext-079)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_memory_distill_e2e.py)　｜　相關合併 #941、#947

按 0182 後新增經歷收集引用原話、分組、向模型請求、驗來源並提交候選。將存量品質維護和按經歷提煉分開。

**驗收**　升級前歷史不補掃，退役命令、路由、權限和排程均不可觸發。故障重領須續用原付款與去重鍵，無效組隔離。

資料版次　0182

入口　`tests/cases/EXT-034.py`　｜　[9 個主責定義](測試逐條對照-main.html#EXT-034)

案例　[E08](跨倉驗收與功能反查-main.md#e08)、[E16](跨倉驗收與功能反查-main.md#e16)、[E47](跨倉驗收與功能反查-main.md#e47)、[E63](跨倉驗收與功能反查-main.md#e63)、[E81](跨倉驗收與功能反查-main.md#e81)

功能　F22

證據　episode-workflow.json

失敗處理　隔離出錯組，保留原付款與來源鍵，從最後有效水位續處理。

<a id="ext-050"></a>

## EXT-050　電腦權限、機主批准與共享操作

W10 · Python 3.12 服務端 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)、[EXT-015](擴展倉庫-提交級任務書-main.md#ext-015)、[EXT-022](擴展倉庫-提交級任務書-main.md#ext-022)、[EXT-076](擴展倉庫-提交級任務書-main.md#ext-076)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)　｜　相關合併 #946、#948、#952

分開管理本人電腦、伺服器環境、Agent 實例及收件分享。按人建立、列出和撤銷，查核握手、分享範圍及機主回條。

**驗收**　僅收件者不能借 Agent、看畫面或執行命令。共享對象能讀目錄內其他人放入的檔案，授權前提示。撤銷立即生效。

**保留的回歸條件**

- GET /client/v1/agent-shares 回 published、received、instances、candidates。POST 同路徑以 request_id、instance_id、grantee_person_id、label 建立。另接 /{identity}/revoke、/{identity}/stop、/requests 及 /requests/{permission_id}/answer。操作轉交 EXT-011–013。
- 分別經 /client/v1/computer/display-tickets 與 /client/v1/computer/snowluma/display-tickets 取得單次票證。核對反向代理前綴和 /client/v1/computer/display。測 60 秒到期、重用、撤權與控制權變更。無效票證關閉碼 1008，停止服務時拒接為 1012。QQ 畫面與控制各核原授權。
- candidates 只供選擇器參考。依已啟用 Person 及合併目標授權，不能因不在候選清單拒絕。改名或短時離線不撤權。實例移除與設備撤銷回各自狀態。撤銷阻止新輸入，stop 僅請求取消，依原操作回條判定停止。業務提問由發起人處理，機主只見待批准的資源操作。

[逐路由責任](audit/api-operations.json)　31 項。

資料版次　0180、0183

**上游呼叫追蹤**　[10 個定義、11 組節點](audit/runtime-397.md#ext-050)。逐條核對表內條件和本卡的候選證據。

- T0546 分開讀 /client/v1/meta 的 api_revision=21、computer_snapshots 和 connector_protocol=5。參照環境另驗 server_revision 為空。重用 request_id 不建第二份，核忙碌、原標記還原、輪替、閒置停止與再喚醒。

入口　`tests/cases/EXT-050.py`　｜　[18 個主責定義](測試逐條對照-main.html#EXT-050)

案例　[E22](跨倉驗收與功能反查-main.md#e22)、[E28](跨倉驗收與功能反查-main.md#e28)、[E37](跨倉驗收與功能反查-main.md#e37)、[E40](跨倉驗收與功能反查-main.md#e40)、[E63](跨倉驗收與功能反查-main.md#e63)、[E71](跨倉驗收與功能反查-main.md#e71)、[E72](跨倉驗收與功能反查-main.md#e72)

功能　F26、F28、F39、F40

證據　desktop-computer-routes.json、agent-shares-routes.json

失敗處理　停止新增控制與授權，保留撤銷紀錄、待批准操作和原機狀態。禁止把請求改送另一台電腦。

<a id="ext-051"></a>

## EXT-051　移交原生操作和未交事件

W10 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[EXT-013](擴展倉庫-提交級任務書-main.md#ext-013)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

只接伺服器側可移交的事件、取消、終態和送達鍵。機主端保有實際執行記錄。

**驗收**　原生執行已結束但未報、舊世代回來或重導，查原鍵，禁止二次派活及誤報完成。

**保留的回歸條件**

- Python server 橋接回原 pending/ACK journal、授權、實例與撤銷事實。本機connector帳戶、native session與credential始終原機持有。scope/relationship版本需列，舊無證範圍不能默認無限制接管。
- 0175 舊呼叫者無據時保空。0179 逐列核 grant ID、機主、受授人、原請求與撤銷鍵後按 0180 解碼，輸出授權影響差異。
- 先讓事件在插件已落庫未交核心的時點停機。兩次匯入後有一份未交義務、零新 prompt。未證連續的序號不能推高水位。 撤銷授權重導兩次仍然撤銷。未核實授權不得默認啟用。

資料版次　0159、0175、0179、0180

入口　`tests/cases/EXT-051.py`　｜　以跨倉情境和本倉實測驗收

案例　[E12](跨倉驗收與功能反查-main.md#e12)、[E34](跨倉驗收與功能反查-main.md#e34)

功能　F27、F34

證據　native-import.json

失敗處理　實例、原操作及未交事件無法對賬時，停止接管並保留原件。新寫或遺忘後按 CORE-043 前向修復，不回灌舊快照。

<a id="ext-052"></a>

## EXT-052　移交 App、ACP 與設備狀態

W10 · Python 3.12 服務端 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[EXT-018](擴展倉庫-提交級任務書-main.md#ext-018)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

依本人、安裝端、設備和會話保存游標、授權、撤銷與更新進度，不重發憑據。

**驗收**　多端重登、失聯後回報、跨主機匯入，禁止自動啟用更新或把 Agent 授權當設備權限。

**保留的回歸條件**

- 保留原 prompt 與輸入處置、取消集合及移動回條引用，不重新產生位置或請求 ID。
- 兩台設備同入口＋一個已撤設備。原已接納 input 不再入隊，兩個 ACP thread 不合併。瀏覽回執不復活 token。

資料版次　0177、0183、0187

入口　`tests/cases/EXT-052.py`　｜　以跨倉情境和本倉實測驗收

案例　[E02](跨倉驗收與功能反查-main.md#e02)、[E12](跨倉驗收與功能反查-main.md#e12)、[E34](跨倉驗收與功能反查-main.md#e34)、[E69](跨倉驗收與功能反查-main.md#e69)、[E70](跨倉驗收與功能反查-main.md#e70)

功能　F03、F29、F34、F38

證據　client-entry-import.json

失敗處理　入口、設備撤銷與 ACP 請求無法對賬時，停止接管並保留原件。新寫或遺忘後按 CORE-043 前向修復，不回灌舊快照。

<a id="ext-053"></a>

## EXT-053　移交 Manager 作業及持久卷

W10 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[EXT-077](擴展倉庫-提交級任務書-main.md#ext-077)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

綁定工作目錄、快照、已安裝軟體、原服務與交付版本。分開列已完成、運行中及結果未知。

**驗收**　升級造成的命令中斷不能重播。缺原卷或快照時停止，不能用空環境覆蓋。

**保留的回歸條件**

- 加三檔配置/observed差異、整機世代與一份snapshot清冊。機器restore不回退Core已付/已送帳本，快照內過期私料按forget遮蔽或不可掛載。
- 改寫同名檔後導入。可讀舊版本及原 byte cursor/exit，原 PTY 未被重新 exec。缺卷不能以空 HOME 報完成。

入口　`tests/cases/EXT-053.py`　｜　以跨倉情境和本倉實測驗收

案例　[E12](跨倉驗收與功能反查-main.md#e12)、[E44](跨倉驗收與功能反查-main.md#e44)、[E59](跨倉驗收與功能反查-main.md#e59)、[E86](跨倉驗收與功能反查-main.md#e86)

功能　F24、F25、F34、F51

證據　env-volume-import.json

失敗處理　作業、持久卷與檔案摘要無法對賬時，停止接管並保留原件。新寫或遺忘後按 CORE-043 前向修復，不回灌舊快照。

<a id="ext-054"></a>

## EXT-054　移交群參與並停用 legacy

W10 · Rust 1.96.0 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[EXT-080](擴展倉庫-提交級任務書-main.md#ext-080)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

0186 將 legacy 轉 off，保留群總開關、語義選擇、原代次、已接納工作、歷史提議及回條。

**驗收**　停用群、舊世代回來和觀測失敗均不恢復評分，舊閾值、批量和在場覆蓋不再生效。

**保留的回歸條件**

- 保持Rust participation原generation/seed/accepted proposal，新SELF無群可存在。不將無群舊行擅造group ID。不因預設定時關閉丟棄既有已接納Work。
- 相鄰兩代、已失效來源與已接納提案同時存在。兩次導入不增加 Jev/Main/SELF，原世代快照不滲到新群。

資料版次　0168、0186

入口　`tests/cases/EXT-054.py`　｜　以跨倉情境和本倉實測驗收

案例　[E12](跨倉驗收與功能反查-main.md#e12)、[E69](跨倉驗收與功能反查-main.md#e69)、[E80](跨倉驗收與功能反查-main.md#e80)

功能　F06、F34

證據　participation-import.json

失敗處理　群代次、提案與參與快照無法對賬時，停止接管並保留原件。新寫或遺忘後按 CORE-043 前向修復，不回灌舊快照。

<a id="ext-055"></a>

## EXT-055　移交 Dream 發布與結算

W10 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

移交已付預覽、原水位、會話未讀經歷、失敗分組和對應版本，區分合併與收尾用量。

**驗收**　重導、中斷、原證據失效或已忘記，不提前發布、不重購、不補跑舊歷史。

**保留的回歸條件**

- Rustalpha→Python Dream資料只轉可證的preview與原paid/apply鍵，P1–P4衍生候選不重買。該preview舊來源失效只能記失效結果。
- 已套用空 actions、已付未套用、已忘來源三種同時匯入。不發模型或二次改 fact。 導入中斷的 Dream 不得提前發布，重導不得把空操作判為需重買。

資料版次　0181

入口　`tests/cases/EXT-055.py`　｜　以跨倉情境和本倉實測驗收

案例　[E12](跨倉驗收與功能反查-main.md#e12)、[E32](跨倉驗收與功能反查-main.md#e32)、[E34](跨倉驗收與功能反查-main.md#e34)、[E81](跨倉驗收與功能反查-main.md#e81)

功能　F21、F22、F34

證據　dream-import.json

失敗處理　已付預覽與發布水位無法對賬時，停止接管並保留原件。新寫或遺忘後按 CORE-043 前向修復，不回灌舊快照。

<a id="ext-056"></a>

## EXT-056　移交收藏與畫圖交付鍵

W10 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

保留授權原件、收藏、表情、畫圖和編輯結果的檔案定位、費用及逐項送達鍵。

**驗收**　缺原圖、撤權、未知付款與只發一半，逐件記錄，不重新生成或重發。

**保留的回歸條件**

- 原圖二進位不寫入JSON證據。原集合仍有授權時可讀，不足原圖列missing。新Python收藏庫沿原source key，不另生成一套已發補圖事件。
- 同一原圖獲准兩處收藏、一處已忘。匯入不自動補發或重買描述，仍有授權的原件可讀。

入口　`tests/cases/EXT-056.py`　｜　以跨倉情境和本倉實測驗收

案例　[E12](跨倉驗收與功能反查-main.md#e12)、[E38](跨倉驗收與功能反查-main.md#e38)、[E78](跨倉驗收與功能反查-main.md#e78)

功能　F23、F34、F45

證據　sticker-import.json

失敗處理　收藏原件和既有圖片投遞無法對賬時，停止接管並保留原件。新寫或遺忘後按 CORE-043 前向修復，不回灌舊快照。

<a id="ext-059"></a>

## EXT-059　移交訂閱游標與已發通知

W10 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[EXT-027](擴展倉庫-提交級任務書-main.md#ext-027)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

對每個已批准來源接回最後確認游標、去重鍵和在途通知。

**驗收**　撤權、停用、來源改址和交付後失聯，先核舊結果，不重推歷史。

**保留的回歸條件**

- Python訂閱游標接回原source。不補歷史更新、不推高未證水位。timer保持關閉直到原授權和效果對賬通過。
- 同一 feed 回傳舊項、一次未知通知。匯入及重啟查舊鍵均無第二次通知，無游標不能標全量銜接。

入口　`tests/cases/EXT-059.py`　｜　以跨倉情境和本倉實測驗收

案例　[E12](跨倉驗收與功能反查-main.md#e12)、[E52](跨倉驗收與功能反查-main.md#e52)

功能　F32、F34

證據　subscription-import.json

失敗處理　原訂閱游標與通知鍵無法對賬時，停止接管並保留原件。新寫或遺忘後按 CORE-043 前向修復，不回灌舊快照。

<a id="ext-061"></a>

## EXT-061　接回自省批次和經歷引用

W10 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)　｜　相關合併 #941

保留原事件區間、工具回條、已用預算、經歷寫入與維護位置。

**驗收**　批次已付未提交、來源被清除、重啟後繼續，不能產生重複經歷或越過未完成範圍。

**保留的回歸條件**

- Python Reflection保存原批次與週期額度，Rust hygiene保自己的已發角色。不同owner不重複認領同一maintenance job。一段活動一經歷不可通過重生成舊歷史來達成。
- 已付 checkpoint、來源後來已忘、歷史統計無逐筆鍵三種資料，前者可讀，已忘不寫 SELF，未證保持未知。

入口　`tests/cases/EXT-061.py`　｜　以跨倉情境和本倉實測驗收

案例　[E12](跨倉驗收與功能反查-main.md#e12)、[E81](跨倉驗收與功能反查-main.md#e81)

功能　F21、F22、F34

證據　reflection-import.json

失敗處理　自省批次、原費用和維護進度無法對賬時，停止接管並保留原件。新寫或遺忘後按 CORE-043 前向修復，不回灌舊快照。

<a id="ext-039"></a>

## EXT-039　yuki 管理工具、設定與權限

W11 · Python 3.12 薄 API，Rust 核驗權限與操作 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-034](擴展倉庫-提交級任務書-main.md#ext-034)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)、[CORE-063](核心倉庫-提交級任務書-main.md#core-063)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/services/management_tool.py)　｜　相關合併 #943、#960、#962、#961、#963、#964、#965、#967

統一聊天目錄、管理 API、CLI 及工具的授權與操作。核 148 項設定的作用域、別名、熱載入或重啟、變更記錄及撤銷。分辨私聊原文與秘密入口。

**驗收**　刪人或轉移帳號須本人另發確認，缺參只在原任務續問。舊 control.memory.rebuild 不阻啟動也不授權。錯人、錯域及舊操作鍵拒絕。

[逐路由責任](audit/api-operations.json)　45 項。

舊卡複核　CORE-037

**上游呼叫追蹤**　[12 個定義、12 組節點](audit/runtime-397.md#ext-039)。逐條核對表內條件和本卡的候選證據。

- 沿 T1006、T1139 的確認流程回讀原請求人與操作。去除提及和允許的首尾標點後只能有「确认」及 1 至 18 位數字，夾帶其他文句不得誤觸。另驗預設、自省、Dream 三個時區去空白後各自按 IANA 規則驗證，錯誤指向原設定鍵。

**全表覆核**　[逐項來源](audit/source-review.md)

- 核 253 條聊天命令和 26 個短入口。管理目錄 201 項逐一按解析結果驗權。53 項 message_only 要本人當輪發訊，另 9 項 irreversible 還要本人另訊確認。定時工作不能執行這 62 項。其餘 139 項仍核主體、角色、群聊與私聊限制。
- 每個命令核實所屬解析器及選項層級。以 172 個 CLI 節點、144 個葉節點和 380 條參數或選項值逐一定位，另列 Manager 內部啟動參數。

入口　`tests/cases/EXT-039.py`　｜　[156 個主責定義](測試逐條對照-main.html#EXT-039)

案例　[E15](跨倉驗收與功能反查-main.md#e15)、[E21](跨倉驗收與功能反查-main.md#e21)、[E22](跨倉驗收與功能反查-main.md#e22)、[E44](跨倉驗收與功能反查-main.md#e44)、[E50](跨倉驗收與功能反查-main.md#e50)、[E61](跨倉驗收與功能反查-main.md#e61)、[E62](跨倉驗收與功能反查-main.md#e62)、[E63](跨倉驗收與功能反查-main.md#e63)、[E64](跨倉驗收與功能反查-main.md#e64)、[E67](跨倉驗收與功能反查-main.md#e67)、[E76](跨倉驗收與功能反查-main.md#e76)、[E77](跨倉驗收與功能反查-main.md#e77)、[E79](跨倉驗收與功能反查-main.md#e79)、[E84](跨倉驗收與功能反查-main.md#e84)

功能　F07、F08、F09、F10、F43、F44、F46、F49

證據　admin-bearer.json、admin-command-replay.json、owner-disposition.json

失敗處理　停用失配入口。依原操作鍵查回條，回退後重驗現行權限。已撤銷的憑據與舊瀏覽器會話保持失效。

<a id="ext-060"></a>

## EXT-060　封存退役重建狀態並接新提煉水位

W11 · Python 3.12 · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[EXT-034](擴展倉庫-提交級任務書-main.md#ext-034)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/migrations/versions/0182_memory_distill.py)　｜　相關合併 #941

核清 0182 升級前後正式記憶與聊天仍在。移除抽取佇列、歷史重建表和覆蓋。僅接收當前版合法的新經歷與提煉進度。

**驗收**　放入舊待批、已付款及失敗重建。升級後不得再領取、寫入或付費。核新隊列起點及第二次導入冪等。

資料版次　0182

入口　`tests/cases/EXT-060.py`　｜　[2 個主責定義](測試逐條對照-main.html#EXT-060)

案例　[E12](跨倉驗收與功能反查-main.md#e12)、[E69](跨倉驗收與功能反查-main.md#e69)、[E81](跨倉驗收與功能反查-main.md#e81)

功能　F22、F34

證據　retired-queue-check.json

失敗處理　停止移交，保留原件和差異清冊。禁止重開已退役工作。

<a id="ext-066"></a>

## EXT-066　由原插件移交私有資料

W11 · Python 3.12 對賬／測試，Rust/Python 後端實包與正式 Desktop · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-054](核心倉庫-提交級任務書-main.md#core-054)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

按插件身份、清單和原 namespace 對接私有設定、會話引用、權限、操作鍵及清除狀態。

**驗收**　無當前授權只保留隔離資料。錯包及舊權限不得讀入。新批准也不重放舊操作。

**保留的回歸條件**

- 新增Python插件只有自己的資料命名空間。未知第三方不是confirmed unavailable，而是待其reader/來源核對。已退役Code不是新可執行namespace。
- 同名 session / 不同 namespace。回讀原有權會話、不得跨插件或寫 Main。未知第三方仍列未移轉。

入口　`tests/cases/EXT-066.py`　｜　以跨倉情境和本倉實測驗收

案例　[E12](跨倉驗收與功能反查-main.md#e12)、[E65](跨倉驗收與功能反查-main.md#e65)

功能　F31、F34

證據　plugin-namespace-import.json

失敗處理　插件自己的 namespace、設定與授權引用無法對賬時，停止接管並保留原件。新寫或遺忘後按 CORE-043 前向修復，不回灌舊快照。

<a id="ext-041"></a>

## EXT-041　彙整唯讀移交清冊

W12 · Python 3.12 對賬／測試，Rust/Python 後端實包與正式 Desktop · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-031](擴展倉庫-提交級任務書-main.md#ext-031)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-051](擴展倉庫-提交級任務書-main.md#ext-051)、[EXT-052](擴展倉庫-提交級任務書-main.md#ext-052)、[EXT-053](擴展倉庫-提交級任務書-main.md#ext-053)、[EXT-054](擴展倉庫-提交級任務書-main.md#ext-054)、[EXT-055](擴展倉庫-提交級任務書-main.md#ext-055)、[EXT-056](擴展倉庫-提交級任務書-main.md#ext-056)、[EXT-057](擴展倉庫-提交級任務書-main.md#ext-057)、[EXT-058](擴展倉庫-提交級任務書-main.md#ext-058)、[EXT-059](擴展倉庫-提交級任務書-main.md#ext-059)、[EXT-060](擴展倉庫-提交級任務書-main.md#ext-060)、[EXT-061](擴展倉庫-提交級任務書-main.md#ext-061)、[EXT-062](擴展倉庫-提交級任務書-main.md#ext-062)、[EXT-066](擴展倉庫-提交級任務書-main.md#ext-066)、[EXT-074](擴展倉庫-提交級任務書-main.md#ext-074)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/upgrade-4.2.1.md)

按各持有者、版本和同一水位收齊帳目，列出原鍵、筆數、已付、未知、待清、已退役與新資料。

**驗收**　缺持有者、切點不一和重導差異阻止接管。歷史重建與舊評分列為退役，不要求恢復寫入。

**保留的回歸條件**

- 同一批次故意缺卷、交換兩個 snapshot、漏計一個 unknown、重複認領同一 effect、復活已忘來源。各自在對應 owner 清單報錯。未安裝且無歷史持有資料不構成缺件。 任何一類缺 owner、來源版本或原鍵都分列，不能以其他類別的筆數抵銷。

舊卡複核　CORE-003

入口　`tests/cases/EXT-041.py`　｜　以跨倉情境和本倉實測驗收

案例　[E09](跨倉驗收與功能反查-main.md#e09)、[E12](跨倉驗收與功能反查-main.md#e12)、[E34](跨倉驗收與功能反查-main.md#e34)、[E44](跨倉驗收與功能反查-main.md#e44)

功能　F34、F35

證據　extension-import-diff.json

失敗處理　中止接管，逐持有者報缺件。原庫維持唯讀，禁止由彙總器代寫或補造插件回條。

<a id="ext-046"></a>

## EXT-046　實測 131 項 HTTP 操作與額外入口

W12 · Python 3.12 服務端 · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-018](擴展倉庫-提交級任務書-main.md#ext-018)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)　｜　相關合併 #967

以同一候選核 76 個 Client、55 個 Admin、3 個額外 GET 和 3 個 WebSocket。驗新增授權、更新 sync、claim、result 與串流。

**驗收**　逐項核路由、授權、成功與適用錯誤、撤銷、重送及實際資料回讀。管理、聊天、設備和安裝端憑據不得互換。

**保留的回歸條件**

- 以 audit/api-operations.json 為清單，由 EXT-015–018、039、048–050 的實際處理端註冊路由。核對 /client/v1、/agents/v1、/admin/v1 的方法、參數、狀態碼、錯誤和授權。記錄每個操作的實際處理端與測例。完整模式不能漏路由，選裝模式要驗能力缺失時的明確回應。
- 比對 EXT-078 的候選和實際服務輸出。逐項驗合法身份、錯誤憑據、撤權及有副作用請求的原鍵重送。另測代理子路徑、WebSocket 升級、SSE 斷線及重連後補讀。代理不得記錄憑據。將已核對的來源、靜態資源與服務摘要交 EXT-042。
- 由相同 TLS 位址，用舊客户端完成資料更正、管理、電腦查詢。錯用途 token 拒，未安裝 env 不影響其餘路由。強制關閉一個後端不出現第二次效果。

資料版次　0187

**後續呼叫與驗收**　[T3794](audit/runtime-36.md#t3794)

- 按 T1317 分別卡住 Work 的歷史健康查詢和 Automation 計數。經真正 ASGI 路由，在放行前 /healthz 就須完成且不進入歷史查詢，/livez 仍回 200。核資料庫讀寫、工作執行緒、錯誤分類及分階段耗時。安裝器收到存活回覆後仍須另查環境。
- 對照 T1313、T1315、T4668，公開探針不掃描向量細項，也不等授權詳情或 Dream 歷史。另驗 T1314 的自省管理詳情能列當日次數、最近結果及用量，不再執行已廢棄的每日排程彙總查詢。

入口　`tests/cases/EXT-046.py`　｜　[5 個主責定義](測試逐條對照-main.html#EXT-046)

案例　[E21](跨倉驗收與功能反查-main.md#e21)、[E22](跨倉驗收與功能反查-main.md#e22)、[E34](跨倉驗收與功能反查-main.md#e34)、[E37](跨倉驗收與功能反查-main.md#e37)、[E39](跨倉驗收與功能反查-main.md#e39)、[E40](跨倉驗收與功能反查-main.md#e40)、[E50](跨倉驗收與功能反查-main.md#e50)、[E61](跨倉驗收與功能反查-main.md#e61)、[E62](跨倉驗收與功能反查-main.md#e62)、[E70](跨倉驗收與功能反查-main.md#e70)

功能　F08、F30、F38

證據　desktop-route-contracts.json

失敗處理　路由或驗權漂移時停用該組入口，保留原綁定與操作鍵。禁止以管理通道代轉個人請求。

<a id="ext-042"></a>

## EXT-042　後端實包及能力組合

W13 · Python 3.12 對賬／測試，Rust/Python 後端實包與正式 Desktop · 先盤點現有實作，再補差額 · 待驗

前置卡　[EXT-027](擴展倉庫-提交級任務書-main.md#ext-027)、[EXT-030](擴展倉庫-提交級任務書-main.md#ext-030)、[EXT-031](擴展倉庫-提交級任務書-main.md#ext-031)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[EXT-068](擴展倉庫-提交級任務書-main.md#ext-068)、[EXT-069](擴展倉庫-提交級任務書-main.md#ext-069)、[EXT-074](擴展倉庫-提交級任務書-main.md#ext-074)、[EXT-080](擴展倉庫-提交級任務書-main.md#ext-080)、[EXT-081](擴展倉庫-提交級任務書-main.md#ext-081)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/releases/v4.2.1.md)

使用同組核心、擴展、實際插件和契約，核管理、聊天、記憶、跨端、搜尋及媒體。

**驗收**　預設、按需及失敗組合分列。公開能力不能靠舊服務代答或未啟用插件取得通過。

**保留的回歸條件**

- 鎖定核心、雙 SDK、Rust 與 Python 插件、靜態資源、Connector 與路由清單，以實際程序跑 QQ 進件、個人 HTTP 補充、外部 Agent 提問與答覆、授權檔案交付及逐圖回覆。上游平台可用隔離測試端，逐一記明。故障注入覆蓋備用模型、壓縮、忘記、中斷與重連。
- 最小、常用、完整、無向量與訂閱配置分列必需能力，按清單測實際啟動與結果。此卡驗後端，EXT-044 提供桌面測試資料，DESK-005 才驗 Electron 與安裝包。
- 選配組合可單獨驗收。申請全功能簽收時，要在同一候選版本分別啟用每項上游選配功能。逐項移除舊單體、舊 Host 和外部測試替身後，合法操作仍須在候選鏈成功。上游本來互斥的配置分開驗。
- 移除某條必要 RPC 必須在使用它的真插件失敗。斷在 notify 前原任務仍能恢復。只有假 peer 或無 worker 的情況不能宣告已驗。 只測能握手或只有模型文字輸出，不得標記完整組合通過。

入口　`tests/cases/EXT-042.py`　｜　以跨倉情境和本倉實測驗收

案例　[E13](跨倉驗收與功能反查-main.md#e13)、[E38](跨倉驗收與功能反查-main.md#e38)、[E46](跨倉驗收與功能反查-main.md#e46)、[E66](跨倉驗收與功能反查-main.md#e66)、[E67](跨倉驗收與功能反查-main.md#e67)、[E68](跨倉驗收與功能反查-main.md#e68)

功能　F01、F15、F37

證據　consumer-transcripts.json

失敗處理　標記未通過的部署組合，保留單插件已驗資料與原候選摘要。不得拼接不同來源的成功項。

<a id="ext-044"></a>

## EXT-044　交付桌面可用的真後端

W14 · Python 3.12 契約／後端驗證，TypeScript 僅 Desktop 測試接線 · 先盤點現有實作，再補差額 · 待驗

前置卡　[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[DESK-003](桌面端倉庫-提交級任務書-main.md#desk-003)、[EXT-042](擴展倉庫-提交級任務書-main.md#ext-042)、[EXT-070](擴展倉庫-提交級任務書-main.md#ext-070)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/releases/v4.2.1.md)

提供可追到 SHA 的服務包、兩份 OpenAPI、連接器、升級副本、故障注入位置和按原鍵查證入口。

**驗收**　以真 Desktop 接入，錯來源、缺能力、缺管理權限與回條中斷皆能辨認。只交 mock 不可簽收。

**保留的回歸條件**

- 接收 EXT-042 的真實後端及 DESK-002、003 核對的契約和連接器。對照實作、參照與候選三組來源。建立一次性隔離資料，提供程序清冊、就緒判斷、故障控制和原操作讀取入口。
- 交付 backend-readiness.json、desktop-wiring-smoke.json 和逐頁處理端對照表。以同組 Host、Python 服務、Connector 和真 Electron 做最小接線，沿原 request_id 讀回事件、Work 和授權操作。供 DESK-005 重用啟動入口與故障注入，不等待其最終結論，也不重複計為兩次完整驗收。
- 把聊天命令、管理 API、插件事件、調度器、裝置及模型請求串到同一候選版本。每項標明真實組件與模擬邊界。驗收包需能從原始輸入查到最後一個可見副作用，並揭露仍依賴上游單體的路徑。
- 缺管理路由、啟動了舊單體、只開監聽埠、來源摘要不同或無法回查原操作時，應指出缺哪一項並停止交接。

入口　`tests/cases/EXT-044.py`　｜　以跨倉情境和本倉實測驗收

案例　[E10](跨倉驗收與功能反查-main.md#e10)、[E21](跨倉驗收與功能反查-main.md#e21)、[E22](跨倉驗收與功能反查-main.md#e22)、[E24](跨倉驗收與功能反查-main.md#e24)、[E39](跨倉驗收與功能反查-main.md#e39)、[E66](跨倉驗收與功能反查-main.md#e66)、[E68](跨倉驗收與功能反查-main.md#e68)

功能　F01、F30、F33、F37

證據　backend-readiness.json、desktop-wiring-smoke.json、desktop-case-provider-map.json

失敗處理　關閉本次啟動的隔離服務，保留故障時點與原鍵，禁止連到正式服務補測。

<a id="ext-045"></a>

## EXT-045　插件安裝、卸載與私料清除

W14 · Python 3.12 對賬／測試，Rust/Python 後端實包與正式 Desktop · 先盤點現有實作，再補差額 · 待驗

前置卡　[CORE-043](核心倉庫-提交級任務書-main.md#core-043)、[EXT-042](擴展倉庫-提交級任務書-main.md#ext-042)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/releases/v4.2.1.md)

驗按需安裝、發現、核權、啟用、停用、卸載、再安裝及原效果查證。

**驗收**　清單改動或 API 不合不沿用批准。移除後阻止新效果，留最小查證鍵和已清、待清狀態。

**保留的回歸條件**

- 卸載Python工作流、Rust hygiene、Python thin API分別看owner義務。關程序不等刪私庫。更改worktree/target清理不能碰用戶運行卷。每個OS串行原包見證，停機後保reader與最小效果回條。
- 停止插件中有 pending forget 必須列待清再對賬。刪包不等刪資料。少載入任一實際能力不得算等價。回退後不重買或重送。

**上游呼叫追蹤**　[2 個定義、3 組節點](audit/runtime-397.md#ext-045)。逐條核對表內條件和本卡的候選證據。

入口　`tests/cases/EXT-045.py`　｜　[6 個主責定義](測試逐條對照-main.html#EXT-045)

案例　[E09](跨倉驗收與功能反查-main.md#e09)、[E12](跨倉驗收與功能反查-main.md#e12)、[E44](跨倉驗收與功能反查-main.md#e44)、[E46](跨倉驗收與功能反查-main.md#e46)、[E65](跨倉驗收與功能反查-main.md#e65)

功能　F31、F35

證據　install-restore-matrix.json

失敗處理　停止新安裝或卸載。保留已付結果的讀取器與離線清除通道，核對完義務才恢復服務。
