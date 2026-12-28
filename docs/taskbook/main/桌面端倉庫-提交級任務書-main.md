# 桌面端倉庫提交級任務書 · main

[總任務書](Yuki-多語言重構總任務書-main.md) · [開工順序](任務順序與續作判定-main.md) · [上游核對](上游差異與契約-main.md) · [功能與案例](跨倉驗收與功能反查-main.md) · [測試查詢](測試逐條對照-main.html)

依 [Yuki main 固定原件](https://github.com/YuanYeYouTao/Yuki/tree/704dd0bb48d25cd2997aa7cb1deb61aa456221d8) 執行。此倉從 [4157b0bb6064](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/tree/4157b0bb6064b39faffda2aa4323ae7b02a28c27) 盤點。每張卡須先比已合入內容與未合工作，再補差額。全部待驗。測例路徑是該倉的既有或待建入口。

使用 [測試索引](測試逐條對照-main.html) 查該卡的定義、行號、參數及斷言。按 [驗收表](跨倉驗收與功能反查-main.md) 逐個觸發失敗及恢復，連同具名證據存入同組候選。全程遵守 [建置限制](Yuki-多語言重構總任務書-main.md#budget)。

<a id="desk-001"></a>

## DESK-001　以 Desktop #124 的 rev21 建置

W01 · Electron 42／React 19／TypeScript 5.9 客戶端，Python 3.12 共用容量工具 · 以 #124 實包差距為準 · 待驗

前置卡　[CORE-059](核心倉庫-提交級任務書-main.md#core-059)、[CORE-060](核心倉庫-提交級任務書-main.md#core-060)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)　｜　相關合併 #967

讀 contracts/source.json、兩份原始契約與 connector.json，鎖實際 Electron、React、TypeScript、套件與候選後端。修正舊 core-tools 鎖。

**驗收**　錯誤 SHA、混入 rev19 或 rev20 契約、錯型別、原生依賴錯架構時拒建。既有未合工作逐項覆核。

入口　`build-tools/v41/DESK-001.py`　｜　以跨倉情境和本倉實測驗收

案例　[E14](跨倉驗收與功能反查-main.md#e14)、[E22](跨倉驗收與功能反查-main.md#e22)、[E36](跨倉驗收與功能反查-main.md#e36)、[E37](跨倉驗收與功能反查-main.md#e37)

功能　F33、F36

證據　desktop-source-roles.json、desktop-tool-lock-diff.json、desktop-build-footprint.json

失敗處理　停止替換，保留原件、操作鍵與故障證據。未新增寫入可退回整組已驗版本，有新寫依 CORE-043 查證和復原。

<a id="desk-002"></a>

## DESK-002　驗證 rev21 的授權、任務和更新介面

W04 · Electron 42／React 19／TypeScript 5.9 客戶端，Python 3.12 共用容量工具 · 以 #124 實包差距為準 · 待驗

前置卡　[DESK-001](桌面端倉庫-提交級任務書-main.md#desk-001)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)　｜　相關合併 #946、#952、#967

在真 UI 驗登入、工作移動、待回答、原生回條、按人共享、收件範圍和按連線啟用託管更新。

**驗收**　依 rev19、20、21 和實際能力切換。舊端不能發不支援的請求，換人或換連線不繼承選擇、快取或批准。

資料版次　0187

**跨卡核對**　[上游執行期對照](audit/runtime-397.md)

- T0787 驗取消後要求停止的提示。機主電腦未確認時保留待確認語義，即使委派記錄已是 cancelled。T4530 保留命令的投影為 unknown、uncertain=true、pending=true。不能由 keep 設定推論仍在執行。

入口　`build-tools/v41/DESK-002.py`　｜　[5 個主責定義](測試逐條對照-main.html#DESK-002)

案例　[E22](跨倉驗收與功能反查-main.md#e22)、[E25](跨倉驗收與功能反查-main.md#e25)、[E26](跨倉驗收與功能反查-main.md#e26)、[E27](跨倉驗收與功能反查-main.md#e27)、[E28](跨倉驗收與功能反查-main.md#e28)、[E29](跨倉驗收與功能反查-main.md#e29)、[E31](跨倉驗收與功能反查-main.md#e31)、[E37](跨倉驗收與功能反查-main.md#e37)、[E40](跨倉驗收與功能反查-main.md#e40)、[E49](跨倉驗收與功能反查-main.md#e49)、[E50](跨倉驗收與功能反查-main.md#e50)、[E56](跨倉驗收與功能反查-main.md#e56)、[E70](跨倉驗收與功能反查-main.md#e70)、[E71](跨倉驗收與功能反查-main.md#e71)

功能　F03、F12、F17、F30、F33、F38、F39

證據　contract-bundle-consumer-lock.json、contract-source-parity.json、generated-types-parity.json、contract-negative-cases.json、desktop-consumer-route-diff.json

失敗處理　停止替換，保留原件、操作鍵與故障證據。未新增寫入可退回整組已驗版本，有新寫依 CORE-043 查證和復原。

<a id="desk-003"></a>

## DESK-003　封裝 Connector 0.10.14 與原機升級

W07 · Electron 42／React 19／TypeScript 5.9 客戶端，Python 3.12 共用容量工具 · 以 #124 實包差距為準 · 待驗

前置卡　[DESK-001](桌面端倉庫-提交級任務書-main.md#desk-001)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)　｜　相關合併 #946、#952、#967

以擴展候選替換對照包，核協議 5、執行檔、原生依賴、簽章、首次握手、原 journal 和收發能力。

**驗收**　測已配對設備、改址、取件、取消被延遲和更新後重連。缺機主確認不得報成功，舊快取與錯平台包拒用。

入口　`build-tools/v41/DESK-003.py`　｜　[34 個主責定義](測試逐條對照-main.html#DESK-003)

案例　[E23](跨倉驗收與功能反查-main.md#e23)、[E37](跨倉驗收與功能反查-main.md#e37)、[E45](跨倉驗收與功能反查-main.md#e45)、[E48](跨倉驗收與功能反查-main.md#e48)、[E51](跨倉驗收與功能反查-main.md#e51)、[E71](跨倉驗收與功能反查-main.md#e71)

功能　F27、F33、F39

證據　connector-source-lock.json、connector-runtime-manifest.json、connector-signature-chain.json、connector-01014-preserved-journal.json

失敗處理　停止替換，保留原件、操作鍵與故障證據。未新增寫入可退回整組已驗版本，有新寫依 CORE-043 查證和復原。

<a id="desk-004"></a>

## DESK-004　本機、SSH 及按安裝端託管更新

W08 · Electron 42／React 19／TypeScript 5.9 客戶端，Python 3.12 共用容量工具 · 以 #124 實包差距為準 · 待驗

前置卡　[DESK-001](桌面端倉庫-提交級任務書-main.md#desk-001)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)　｜　相關合併 #967

本機或 SSH 管理的服務端限超級管理員私聊且逐連線開啟。設備分別選擇更新項目。核清單、備份、領取、重連和結果。

**驗收**　純網址連線不升服務端。未開啟、簽名不適用、過期領取、重複回報或結果未知時不重裝。命令與憑據不回傳。

資料版次　0187

入口　`build-tools/v41/DESK-004.py`　｜　[4 個主責定義](測試逐條對照-main.html#DESK-004)

案例　[E24](跨倉驗收與功能反查-main.md#e24)、[E30](跨倉驗收與功能反查-main.md#e30)、[E34](跨倉驗收與功能反查-main.md#e34)、[E37](跨倉驗收與功能反查-main.md#e37)、[E39](跨倉驗收與功能反查-main.md#e39)、[E41](跨倉驗收與功能反查-main.md#e41)、[E44](跨倉驗收與功能反查-main.md#e44)、[E66](跨倉驗收與功能反查-main.md#e66)、[E70](跨倉驗收與功能反查-main.md#e70)、[E86](跨倉驗收與功能反查-main.md#e86)

功能　F01、F02、F33、F38、F51

證據　deployment-consumer-lock.json、local-install-receipt.json、ssh-install-receipt.json、install-retry-preserves-state.json

失敗處理　停止替換，保留原件、操作鍵與故障證據。未新增寫入可退回整組已驗版本，有新寫依 CORE-043 查證和復原。

<a id="desk-005"></a>

## DESK-005　真實 Electron 和已安裝包簽收

W15 · Electron 42／React 19／TypeScript 5.9 客戶端，Python 3.12 共用容量工具 · 以 #124 實包差距為準 · 待驗

前置卡　[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)、[EXT-044](擴展倉庫-提交級任務書-main.md#ext-044)　｜　[上游原件](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/architecture/client-api.md)　｜　相關合併 #967

同組後端驗首次安裝、舊版升級、故障恢復、控制權、分享、畫面、檔案、待回答、每日使用及託管更新。

**驗收**　核實際系統、包格式、簽名和回條。Linux Docker 無法驗證的平台保留待驗，不能以型別測試或畫面快照代替。

**跨卡核對**　[上游執行期對照](audit/runtime-397.md)

- 在實際安裝包重驗 T0546 的快照與還原、T0787 的停止待確認、T4530 的未知命令，以及 T1661 的關停和再連線。對照後端回條與畫面，保留裝置及版本資料。

入口　`build-tools/v41/DESK-005.py`　｜　[8 個主責定義](測試逐條對照-main.html#DESK-005)

案例　[E10](跨倉驗收與功能反查-main.md#e10)、[E13](跨倉驗收與功能反查-main.md#e13)、[E14](跨倉驗收與功能反查-main.md#e14)、[E21](跨倉驗收與功能反查-main.md#e21)、[E22](跨倉驗收與功能反查-main.md#e22)、[E23](跨倉驗收與功能反查-main.md#e23)、[E24](跨倉驗收與功能反查-main.md#e24)、[E25](跨倉驗收與功能反查-main.md#e25)、[E26](跨倉驗收與功能反查-main.md#e26)、[E27](跨倉驗收與功能反查-main.md#e27)、[E28](跨倉驗收與功能反查-main.md#e28)、[E29](跨倉驗收與功能反查-main.md#e29)、[E30](跨倉驗收與功能反查-main.md#e30)、[E31](跨倉驗收與功能反查-main.md#e31)、[E37](跨倉驗收與功能反查-main.md#e37)、[E40](跨倉驗收與功能反查-main.md#e40)、[E42](跨倉驗收與功能反查-main.md#e42)、[E44](跨倉驗收與功能反查-main.md#e44)、[E45](跨倉驗收與功能反查-main.md#e45)、[E48](跨倉驗收與功能反查-main.md#e48)、[E49](跨倉驗收與功能反查-main.md#e49)、[E50](跨倉驗收與功能反查-main.md#e50)、[E66](跨倉驗收與功能反查-main.md#e66)、[E68](跨倉驗收與功能反查-main.md#e68)、[E70](跨倉驗收與功能反查-main.md#e70)

功能　F01、F12、F28、F33、F37、F38

證據　trirepo-e2e-matrix.json、trirepo-source-package-lock.json、desktop-packaged-smoke.json、desktop-signature-receipt.json、desktop-packaging-footprint.json、desktop-cleanup-receipt.json、desktop-main-journeys.json

失敗處理　停止替換，保留原件、操作鍵與故障證據。未新增寫入可退回整組已驗版本，有新寫依 CORE-043 查證和復原。
