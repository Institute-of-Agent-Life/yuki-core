# 上游差異與契約 · main

[總任務書](Yuki-多語言重構總任務書-main.md) · [開工順序](任務順序與續作判定-main.md) · [上游核對](上游差異與契約-main.md) · [功能與案例](跨倉驗收與功能反查-main.md) · [測試查詢](測試逐條對照-main.html)

[比較固定提交](https://github.com/YuanYeYouTao/Yuki/compare/9abc77ad5269ed2bb5a2bb41790bd749acef9252...704dd0bb48d25cd2997aa7cb1deb61aa456221d8)。從 v4.2.0 到本次 main，沿第一父提交分成 25 次合併，涵蓋 88 個可達新增提交。按 Git 重新命名偵測合計 706 個路徑變動，含新增 204、刪除 35、更名 1、修改 466。逐檔舊新 blob、經過的合併及責任卡在 [變更表](audit/upstream-diff.json)。[來源表](audit/upstream-sources.json) 鎖 3,278 個追蹤項。

同一功能以最終樹為準。例如 #963 的試探和 #964 的批量切換後來改為明示目的地、按用途設定。#960 除了續接，還涵蓋管理、畫圖、手冊、技能及命令密鑰。

## 從測試追到產品行為

| 原入口 | 候選必須另交的結果 |
| --- | --- |
| [Echo](audit/runtime-36.md#t0005) | 原包經 Host 批准、註冊及卸載，核權限與回呼計數。 |
| [工作喚醒](audit/runtime-36.md#t2033) | 保留正規化後看不出的原始編碼差異，從同一筆完整快照核最近 32 筆和全部未決鍵。 |
| [Compose 與 SnowLuma](audit/runtime-36.md#t2408) | 分別記錄服務清單、Bot 收到的 profiles、OneBot 檔案、執行卷方向與停用失敗點。 |
| [代理來源](audit/runtime-36.md#t2940) | 混合組的 Compose 讀小寫檔案值，直接啟動保留已有的大寫程序值，明示空值也有效。 |
| [安裝](audit/runtime-36.md#t3794) | 區分腳本命令、公開存活、環境狀態和目標平台結果。拒絕分支核退出碼、寫入與 Docker 呼叫。 |
| [設定退役](audit/runtime-36.md#t3818) | utility_structured、conversation_compaction、memory_extraction 的路由與同名備援一併忽略，合法的結構化 Profile 保留。 |

## 合併逐項裁決

| 合併 | 主題 | 提交數 | 本輪條件 | 相關卡 |
| --- | --- | --- | --- | --- |
| [#939](https://github.com/YuanYeYouTao/Yuki/commit/f584ecafe8f4464be0ccc39c7a6d3fc5be00710c) | 圖片視窗 | 2 | 影像預設 32 幀，anthropic_messages 另限 20。幀數或位元組超限時整組處理，新圖和已見圖分用全額及半額門檻，核下一請求的快取前綴。 | [CORE-066](核心倉庫-提交級任務書-main.md#core-066)、[EXT-031](擴展倉庫-提交級任務書-main.md#ext-031)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032) |
| [#940](https://github.com/YuanYeYouTao/Yuki/commit/e6056a5fcdb222fb06e2174e8d0d522f8c9df89e) | 工具邊界 | 2 | 核對工作區檔案、命令結束原因、短參數和 Agent 結束狀態。錯誤回條能讓下一輪繼續。 | [CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[EXT-020](擴展倉庫-提交級任務書-main.md#ext-020)、[EXT-021](擴展倉庫-提交級任務書-main.md#ext-021) |
| [#683](https://github.com/YuanYeYouTao/Yuki/commit/58ab37797472e2082090ba122106e99ffc5fd2d5) | 記憶評測 | 2 | 將失敗案例納入召回、來源、遺忘和品質評估。文件變更不產生新的常駐服務。 | [CORE-070](核心倉庫-提交級任務書-main.md#core-070)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033) |
| [#941](https://github.com/YuanYeYouTao/Yuki/commit/8a7223429abad6f5aaaa0ab045441e19957f4ef5) | 從經歷提煉 | 4 | 0182 清除舊抽取與歷史重建，保留正式記憶。從新經歷引用原話，分批提煉、合併與發布。查詢、模板和來源驗證分開測。 | [CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-068](核心倉庫-提交級任務書-main.md#core-068)、[CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-070](核心倉庫-提交級任務書-main.md#core-070)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)、[CORE-076](核心倉庫-提交級任務書-main.md#core-076)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033)、[EXT-034](擴展倉庫-提交級任務書-main.md#ext-034)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)、[EXT-060](擴展倉庫-提交級任務書-main.md#ext-060)、[EXT-061](擴展倉庫-提交級任務書-main.md#ext-061) |
| [#942](https://github.com/YuanYeYouTao/Yuki/commit/2b26694c75b45e50aa3ee3676cd11333106eb408) | 拒絕虛構別名 | 5 | 別名須能回到本人證據。模型猜測、他人轉述和無效來源不得改寫畫像。 單組無效記憶編號不得阻塞後續批次或隔夜整理。 | [CORE-069](核心倉庫-提交級任務書-main.md#core-069)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033) |
| [#943](https://github.com/YuanYeYouTao/Yuki/commit/5555032e0b8b82d70d8d2fa125c5b1a0840e4885) | 操作員授權 | 2 | 讀取舊 control.memory.rebuild 不得阻止啟動，退役授權不得再生效。 | [CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039) |
| [#944](https://github.com/YuanYeYouTao/Yuki/commit/15fee1b5b9b0c85b469330387643ca718f05fdee) | 串流中的訂閱限額 | 2 | 辨認串流內的限額訊號，區分用盡、暫時失敗與已輸出，保留原模型和用量。 | [CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049) |
| [#945](https://github.com/YuanYeYouTao/Yuki/commit/3a3a65ae1f62cf65be470cdd3d63e896a405c418) | 準備中被打斷 | 2 | 分清被新訊息取代、已送出及失去回覆的請求。原操作不能重做。 | [CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016) |
| [#946](https://github.com/YuanYeYouTao/Yuki/commit/45c76b5eb962dfb87324d12b00c206bbbb51b3ce) | 收件及直接委派 | 5 | 0183 不繼承 Agent 權限。裝置收件限指定目錄，首次委派即登記。斷線和接管要能續查。 | [CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-014](擴展倉庫-提交級任務書-main.md#ext-014)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[DESK-003](桌面端倉庫-提交級任務書-main.md#desk-003) |
| [#948](https://github.com/YuanYeYouTao/Yuki/commit/2f3c03925ecfcd2ddc093445117349b5eb6573f3) | 批准列表 | 2 | 分頁查批准摘要，大量進度留待明細取回。覆蓋多個並行待批請求和授權變更。 | [CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050) |
| [#947](https://github.com/YuanYeYouTao/Yuki/commit/ceb364e84143139d428b5cea6c5ded7e36406980) | 夜間剩餘經歷 | 3 | 輪替繁忙會話，失敗組不阻塞其他組。預設 48 組，提煉與合併共享 48 次模型呼叫，保留明示覆蓋。 | [CORE-075](核心倉庫-提交級任務書-main.md#core-075)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033)、[EXT-034](擴展倉庫-提交級任務書-main.md#ext-034) |
| [#949](https://github.com/YuanYeYouTao/Yuki/commit/32759fcfe86167cbe154b0a0816679036da85ab8) | 共享 Agent 取消 | 2 | 送到機主，等待實際回條。未確認、已取消、已完成分開顯示，其他共享工作不受影響。 | [CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075) |
| [#950](https://github.com/YuanYeYouTao/Yuki/commit/83504b6838654f9520a11552c0eb9fc3ab70fc28) | 檔案修改回條 | 2 | 限制持久化修改副本與事件大小。歷史摘要、重連和原結果仍可查。 | [CORE-067](核心倉庫-提交級任務書-main.md#core-067)、[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016)、[EXT-037](擴展倉庫-提交級任務書-main.md#ext-037)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075) |
| [#951](https://github.com/YuanYeYouTao/Yuki/commit/b9496dafd0f8705e70ca01c8229abbc421a842e1) | 工作恢復和失敗通知 | 5 | 內部失敗不能順帶撤回外部工作。看門狗按發起人主動入口通知，記錄失敗原因與投遞狀態。 | [CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017) |
| [#952](https://github.com/YuanYeYouTao/Yuki/commit/e260d14a94e714ddecf97c828cda2494f8fa5649) | 取回共享檔案 | 3 | 只收文件授權可讀整個收件目錄。列出、複製給 Yuki、發到聊天分別測。握手當下可識別能力。 | [CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-014](擴展倉庫-提交級任務書-main.md#ext-014)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[DESK-003](桌面端倉庫-提交級任務書-main.md#desk-003) |
| [#953](https://github.com/YuanYeYouTao/Yuki/commit/c156d844905378804449b4d5b28365a259146f42) | 回答與投遞 | 4 | 引用原問題回答才喚醒相應等待。私信優先原派活平台，撤銷與取消各有回條。 | [CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[CORE-072](核心倉庫-提交級任務書-main.md#core-072)、[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075) |
| [#954](https://github.com/YuanYeYouTao/Yuki/commit/d1d0c13fcbca4c7624211dc6812d30663783b799) | 子任務事實 | 3 | 重連時回讀原委派進度與狀態。觀察到空閒不能自行推定外部任務完成。 | [CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-016](擴展倉庫-提交級任務書-main.md#ext-016) |
| [#960](https://github.com/YuanYeYouTao/Yuki/commit/f87cb69458d6fb6eac18db2f1d6070bc5716ea3a) | 明示續接 | 14 | 強退遺失回覆後只在原會話明確要求繼續時接回。已完成和效果未知的操作不得再發。 同時核定統一管理、畫圖與改圖、技能版本、個人命令密鑰及手冊隨包。 | [CORE-064](核心倉庫-提交級任務書-main.md#core-064)、[EXT-012](擴展倉庫-提交級任務書-main.md#ext-012)、[EXT-018](擴展倉庫-提交級任務書-main.md#ext-018)、[EXT-017](擴展倉庫-提交級任務書-main.md#ext-017)、[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-032](擴展倉庫-提交級任務書-main.md#ext-032)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048)、[EXT-020](擴展倉庫-提交級任務書-main.md#ext-020)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082) |
| [#962](https://github.com/YuanYeYouTao/Yuki/commit/7ec7961a680d9b6645b73adac59d8752404f7221) | 聊天修改執行設定 | 2 | 核可管理的新增 45 項、作用域、已保存與執行值、清除和撤銷。另核技能目錄席位。 | [CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-071](核心倉庫-提交級任務書-main.md#core-071)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049) |
| [#961](https://github.com/YuanYeYouTao/Yuki/commit/b2c0655094c9c47360f8e2f52848a15de605f214) | 聊天模型管理 | 5 | 依用途和具名連線調整主備、能力與思考選項。調整單一用途不動其他用途，在途請求沿原序。 | [CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049) |
| [#963](https://github.com/YuanYeYouTao/Yuki/commit/4080850d283dbe689315584bf035b262f578e752) | 新增供應商 | 2 | 分清保存、探索與付費測試。最終按 #965 的明示選擇驗收，禁止靠密鑰前綴猜測。 | [CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049) |
| [#964](https://github.com/YuanYeYouTao/Yuki/commit/255011e5de2bf31e9510637517e21e441d4b8de9) | 私聊密鑰 | 2 | 區分個人命令密鑰、模型設定和一般聊天。按本人、目的地、指定命令限制解析與遮罩。 | [CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[EXT-020](擴展倉庫-提交級任務書-main.md#ext-020)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049) |
| [#965](https://github.com/YuanYeYouTao/Yuki/commit/ef12bb1d4d880793d3a48290a8fdcc92e17ee0fb) | 權限與群聊退役 | 3 | 缺參續問限原任務。單用途選擇與確認分離。移除本地自主評分及 SDK 訊號，語義觀測失敗不回退。 | [CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[CORE-074](核心倉庫-提交級任務書-main.md#core-074)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-080](擴展倉庫-提交級任務書-main.md#ext-080) |
| [#966](https://github.com/YuanYeYouTao/Yuki/commit/5c4e1bb933e05f0fc7ded94387aaade1c3d13089) | 舊模型設定升級 | 2 | 保留 Responses 標記、搜尋覆蓋、已明示值。舊 Flash 缺 tools 時聊天可啟動，記憶用途派發前攔截。離線遷移舊語音。 | [CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-030](擴展倉庫-提交級任務書-main.md#ext-030)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049) |
| [#967](https://github.com/YuanYeYouTao/Yuki/commit/704dd0bb48d25cd2997aa7cb1deb61aa456221d8) | 更新、發行及回歸 | 8 | 0187、rev21、Connector 0.10.14 和部署清單。核每個安裝端選擇、領取與回報，並覆驗快取探測、命令範例與飛書回條。 | [CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-063](核心倉庫-提交級任務書-main.md#core-063)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-039](擴展倉庫-提交級任務書-main.md#ext-039)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049)、[EXT-069](擴展倉庫-提交級任務書-main.md#ext-069)、[EXT-075](擴展倉庫-提交級任務書-main.md#ext-075)、[EXT-078](擴展倉庫-提交級任務書-main.md#ext-078)、[EXT-082](擴展倉庫-提交級任務書-main.md#ext-082)、[DESK-001](桌面端倉庫-提交級任務書-main.md#desk-001)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[DESK-003](桌面端倉庫-提交級任務書-main.md#desk-003)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)、[DESK-005](桌面端倉庫-提交級任務書-main.md#desk-005) |

## 資料庫

[完整父鏈](audit/alembic-chain.json) 從 0048 到 0187 共 137 個節點。按 down_revision 走，缺號 0065、0125、0146 不補造。Rust 自己的版本號獨立。舊同號遷移只按真實來源和表結構對應。[0157 起的 31 筆語義與失敗條件](audit/migration-map.json) 用於驗證各版實際升級，前版產生的中間狀態要繼續套用後繼遷移。

| 版本 | 變更 | 反例或不變條件 | 責任卡 |
| --- | --- | --- | --- |
| [0182](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/migrations/versions/0182_memory_distill.py) | 退役按小時抽取與歷史重建，新經歷隊列從空開始。 | 舊表、memory.rebuild_* 覆蓋與舊任務不能復活。保留聊天與正式記憶。舊 memory_extraction 路由跳過，下次儲存移除。 | [CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)、[EXT-033](擴展倉庫-提交級任務書-main.md#ext-033)、[EXT-034](擴展倉庫-提交級任務書-main.md#ext-034)、[EXT-035](擴展倉庫-提交級任務書-main.md#ext-035)、[EXT-060](擴展倉庫-提交級任務書-main.md#ext-060) |
| [0183](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/migrations/versions/0183_client_device_grants.py) | 按人建立設備訪問授權表。 | 原 Agent 已獲准、設備未獲准時仍拒絕。撤銷與重新配對不得複製權限。 | [CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[EXT-011](擴展倉庫-提交級任務書-main.md#ext-011)、[EXT-014](擴展倉庫-提交級任務書-main.md#ext-014)、[EXT-050](擴展倉庫-提交級任務書-main.md#ext-050)、[EXT-052](擴展倉庫-提交級任務書-main.md#ext-052) |
| [0184](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/migrations/versions/0184_skills.py) | 技能、版本、安裝、發布目錄、記憶寫入時間索引、模型首選路由與上游費用。 | 未批技能不得跨人。原首選不同於實際選擇時兩者都保留，費用缺值不能填零。 | [CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[CORE-068](核心倉庫-提交級任務書-main.md#core-068)、[CORE-075](核心倉庫-提交級任務書-main.md#core-075)、[EXT-048](擴展倉庫-提交級任務書-main.md#ext-048)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049) |
| [0185](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/migrations/versions/0185_plan_usage.py) | 新請求凍結訂閱帳戶及估計額度。 | 重命名、刪除與改費率後不回刷。舊請求不可按今日價格補值。 | [CORE-042](核心倉庫-提交級任務書-main.md#core-042)、[CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-065](核心倉庫-提交級任務書-main.md#core-065)、[EXT-049](擴展倉庫-提交級任務書-main.md#ext-049) |
| [0186](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/migrations/versions/0186_retire_group_scoring.py) | legacy 轉 off，清除閾值、批量與在場覆蓋。 | 保留群開關、語義開關、已接納工作及原回條。舊批准不再生效，停用不回退。 | [CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-074](核心倉庫-提交級任務書-main.md#core-074)、[EXT-047](擴展倉庫-提交級任務書-main.md#ext-047)、[EXT-054](擴展倉庫-提交級任務書-main.md#ext-054)、[EXT-080](擴展倉庫-提交級任務書-main.md#ext-080) |
| [0187](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/migrations/versions/0187_managed_updates.py) | 儲存原安裝端更新清單、選擇、領取與回條。 | 升級不自動開啟。雙端競領、失聯和重啟先對原安裝端查證，未知不重試。 | [CORE-062](核心倉庫-提交級任務書-main.md#core-062)、[CORE-073](核心倉庫-提交級任務書-main.md#core-073)、[DESK-002](桌面端倉庫-提交級任務書-main.md#desk-002)、[DESK-004](桌面端倉庫-提交級任務書-main.md#desk-004)、[EXT-040](擴展倉庫-提交級任務書-main.md#ext-040)、[EXT-046](擴展倉庫-提交級任務書-main.md#ext-046)、[EXT-052](擴展倉庫-提交級任務書-main.md#ext-052) |

## Client、Admin 與桌面

從固定樹的 [Client 匯出器](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/client_api/openapi.py) 和 [Admin 路由](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/admin_api/http.py) 離線產生 OpenAPI，逐個比對 [Desktop #124 原件](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/tree/4157b0bb6064b39faffda2aa4323ae7b02a28c27/contracts)。76 個 Client 操作、191 個 schema，55 個 Admin 操作、100 個 schema。Admin 的修訂獨立。額外三個 GET 和三個 WebSocket 單列，尾斜線別名也要試。

**發現一處原件差異。** Client 的 SHA-256 一致。Admin 只在 `ModelDocument.properties.search_backend.anyOf[0].enum` 的 `model` 與 `tavily` 排列相反。已保留兩個檔案摘要。對照時按集合核此處，任何其他位元組差異均須另查。候選將舊選項標成退役或拒絕，測零出站。不得把上游仍有該選項當成需求。

| 契約 | Desktop 原件 SHA-256 | 本次離線匯出 SHA-256 |
| --- | --- | --- |
| client | cfcfefa451b4802388c3d5a6600bd941cd2c3fd09eba4ea5b71bb12be8008141 | cfcfefa451b4802388c3d5a6600bd941cd2c3fd09eba4ea5b71bb12be8008141 |
| admin | 549c96987a3259434fb15533a1f8cd32c0a90ee4ddaede0fe36a6dfe625acf2d | 5995b464b8e50e767e5f500036433c80a3bb9de847266f0fbe9b352ec3e53eac |

新增六個操作如下。完整方法、處理端行號、回應碼和摘要見 [API 對照](audit/api-operations.json)。[桌面來源鎖](audit/desktop-integration-lock.json) 只固定對照物，候選端需另交來源與封裝結果。

| 方法 | 路由 | Server | 主責 |
| --- | --- | --- | --- |
| GET | `/client/v1/computer-access` | [處理端](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/client_api/http.py#L706) | [EXT-050](擴展倉庫-提交級任務書-main.md#ext-050) |
| POST | `/client/v1/computer-access` | [處理端](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/client_api/http.py#L710) | [EXT-050](擴展倉庫-提交級任務書-main.md#ext-050) |
| POST | `/client/v1/computer-access/{identity}/revoke` | [處理端](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/client_api/http.py#L714) | [EXT-050](擴展倉庫-提交級任務書-main.md#ext-050) |
| POST | `/client/v1/updates/claim` | [處理端](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/client_api/http.py#L286) | [EXT-040](擴展倉庫-提交級任務書-main.md#ext-040) |
| POST | `/client/v1/updates/result` | [處理端](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/client_api/http.py#L290) | [EXT-040](擴展倉庫-提交級任務書-main.md#ext-040) |
| POST | `/client/v1/updates/sync` | [處理端](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/client_api/http.py#L282) | [EXT-040](擴展倉庫-提交級任務書-main.md#ext-040) |

## 內建工具、命令和設定

[主代理宣告版本 42](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/services/main_agent_contract.py) 在啟用記憶修改、網路目錄、結果讀取、自動化和管理工具且不含額外插件時有 29 項。共 169 個頂層參數欄位，另按完整宣告路徑核 72 個巢狀欄位。按原宣告次序保存 schema，以下摘要是逐項比對值，不能代替實際執行時的整體指紋。

| 工具 | 欄位數 | 主責 | 宣告 SHA-256 前 16 碼 |
| --- | --- | --- | --- |
| `browser` | 6 | [EXT-076](擴展倉庫-提交級任務書-main.md#ext-076) | 0faf84c5a75c5fb8 |
| `computer` | 16 | [EXT-076](擴展倉庫-提交級任務書-main.md#ext-076) | c09d65e94ba70f05 |
| `control_command` | 3 | [EXT-020](擴展倉庫-提交級任務書-main.md#ext-020) | 751e9f1f3ab7b8c4 |
| `copy_file` | 7 | [EXT-021](擴展倉庫-提交級任務書-main.md#ext-021) | 4f74672cac560288 |
| `draw` | 4 | [EXT-032](擴展倉庫-提交級任務書-main.md#ext-032) | 6b910c577adf4707 |
| `edit_memory` | 7 | [CORE-069](核心倉庫-提交級任務書-main.md#core-069) | f7e41df81ff08041 |
| `find_contacts` | 7 | [CORE-073](核心倉庫-提交級任務書-main.md#core-073) | 110392a37f3977f5 |
| `get_environment` | 1 | [EXT-077](擴展倉庫-提交級任務書-main.md#ext-077) | 70f61915cd278bab |
| `get_members` | 3 | [CORE-073](核心倉庫-提交級任務書-main.md#core-073) | ab998578e38af022 |
| `get_schedules` | 4 | [CORE-071](核心倉庫-提交級任務書-main.md#core-071) | bca155d7f1bd60f8 |
| `get_tasks` | 9 | [CORE-064](核心倉庫-提交級任務書-main.md#core-064) | f4941fabc8336c3a |
| `manage_schedule` | 6 | [CORE-071](核心倉庫-提交級任務書-main.md#core-071) | b8303591c75ccfb9 |
| `manage_task` | 9 | [CORE-064](核心倉庫-提交級任務書-main.md#core-064) | b4fb397a69e71c1e |
| `message_task` | 6 | [CORE-064](核心倉庫-提交級任務書-main.md#core-064) | 5be7d8e800400386 |
| `read_chat` | 13 | [CORE-067](核心倉庫-提交級任務書-main.md#core-067) | 6c4b70ef7f61ecec |
| `read_command` | 3 | [EXT-020](擴展倉庫-提交級任務書-main.md#ext-020) | 69bc3b13dd8cfdce |
| `read_result` | 6 | [CORE-063](核心倉庫-提交級任務書-main.md#core-063) | 21438ee1a32a242e |
| `read_webpage` | 2 | [CORE-065](核心倉庫-提交級任務書-main.md#core-065) | 52919307c51e7aee |
| `recall_message` | 1 | [CORE-072](核心倉庫-提交級任務書-main.md#core-072) | 5ddc5326e94a8ba5 |
| `run_command` | 7 | [EXT-020](擴展倉庫-提交級任務書-main.md#ext-020) | 3139071bbfcb8a7c |
| `save_memory` | 9 | [CORE-069](核心倉庫-提交級任務書-main.md#core-069) | 9fbd0c8ed6bbecb7 |
| `search_memory` | 6 | [CORE-070](核心倉庫-提交級任務書-main.md#core-070) | 30f97289ff698842 |
| `send` | 6 | [CORE-072](核心倉庫-提交級任務書-main.md#core-072) | 2db12b378ed346ec |
| `set_short_note` | 2 | [CORE-064](核心倉庫-提交級任務書-main.md#core-064) | b7d8d4655aef0dfc |
| `start_subtask` | 11 | [EXT-012](擴展倉庫-提交級任務書-main.md#ext-012) | a36f3ead57305748 |
| `view_file` | 6 | [EXT-031](擴展倉庫-提交級任務書-main.md#ext-031) | 42cb99ab1a67bd2c |
| `wait` | 3 | [CORE-064](核心倉庫-提交級任務書-main.md#core-064) | 67cb776eef8c742c |
| `web_search` | 5 | [CORE-065](核心倉庫-提交級任務書-main.md#core-065) | 8b00e6105d05796f |
| `yuki` | 1 | [EXT-039](擴展倉庫-提交級任務書-main.md#ext-039) | 77f15fd239345d89 |

[使用介面](audit/public-coverage.json) 保存 32 個管理命令家族、201 個目錄項。連同自助、秘密、確認及查詢入口，共 253 條命令、26 個縮寫或別名。群目標先於操作。53 個管理項目要求本人當輪發訊，另 9 項還要本人另訊確認。其餘 139 項仍按身分與場景驗權。本人記憶的八個直接入口與管理入口分驗。CLI 按 [命令樹](audit/release-interfaces.json) 的 172 個節點、144 個葉節點逐項驗，設定範本與欄位別名共 248 個環境鍵。另見[逐項覆核](audit/source-review.md)的 11 個程序環境鍵和 6 個 Manager 內部旗標。採集時未啟動 Bot，也沒送出任何模型請求。

執行設定由 114 項變成 **148 項**。新增 46 項，包括開放的 45 項和 `memory.skill_directory_seats`。刪除以下 12 項。主線仍提供的舊搜尋密鑰只驗退役。完整鍵、別名、型別、可用範圍和生效模式保留於機讀介面。

| 類別 | 核對鍵 |
| --- | --- |
| 新增 | `agent.recent_history_tool_limit`、`agent.subagent_concurrency`、`agent.subagents_enabled`、`conversation.history_around_context`、`diagnostics.model_stats_recent_error_limit`、`memory.dream_evidence_excerpt_characters`、`memory.dream_evidence_per_fact`、`memory.dream_max_cluster_size`、`memory.dream_max_input_characters`、`memory.dream_max_output_tokens`、`memory.dream_poll_seconds`、`memory.dream_timezone`、`memory.embedding_http_concurrency`、`memory.embedding_max_text_characters`、`memory.embedding_query_cache_max_entries`、`memory.embedding_query_cache_ttl_seconds`、`memory.embedding_request_timeout_seconds`、`memory.embedding_retry_initial_seconds`、`memory.embedding_worker_claim_limit`、`memory.embedding_worker_enabled`、`memory.embedding_worker_interval_seconds`、`memory.resident_max_selections_per_run`、`memory.self_reflection_character_threshold`、`memory.self_reflection_event_threshold`、`memory.self_reflection_max_batches_per_run`、`memory.self_reflection_max_characters`、`memory.self_reflection_max_daily_calls`、`memory.self_reflection_max_events`、`memory.self_reflection_max_output_tokens`、`memory.self_reflection_max_wait_seconds`、`memory.self_reflection_poll_seconds`、`memory.self_reflection_quiet_seconds`、`memory.self_reflection_schedule_hours`、`memory.self_reflection_timeout_seconds`、`memory.self_reflection_timezone`、`memory.self_reflection_tool_receipt_characters`、`memory.self_reflection_tool_receipt_retention_days`、`memory.skill_directory_seats`、`plugins.ai_session_max_history_messages`、`vision.max_dimension`、`vision.max_download_bytes`、`vision.max_pixels`、`vision.max_prepared_bytes`、`web.max_retries`、`web.search_depth`、`web.timeout_seconds` |
| 移除 | `conversation.autonomous_admission_threshold`、`conversation.autonomous_batch_limit`、`conversation.autonomous_presence_window_seconds`、`memory.rebuild_commit_batch_size`、`memory.rebuild_context_event_limit`、`memory.rebuild_enabled`、`memory.rebuild_extraction_concurrency`、`memory.rebuild_retry_initial_seconds`、`memory.rebuild_review_page_size`、`memory.rebuild_scan_batch_size`、`memory.rebuild_source_excerpt_characters`、`memory.rebuild_worker_interval_seconds` |

## 外掛與部署

依 [API 10.0 遷移指南](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docs/plugin-development/api-10.0-migration.md) 及本次 SDK 公開 AST，核 271 項類別、函式、方法與屬性，另核 27 個套件匯出、16 個公開全域（含三個 type 別名）、44 個權限、8 個功能探測及 8 個事件。移除 admission.signal.register、admission.signal.v1、turn.autonomous_declined 及舊訊號型別和註冊方法。核真實套件的拒載、再次發現、逐權批准與啟用。

按 [部署選檔程式](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/scripts/build_release_bundle.py) 取得 31 個檔案、10 個目錄。正式帶 revision 的打包流程另核 `yuki-release.json` 及 `SHA256SUMS`。前者列七個資產摘要，後者還包含清單本身。這是要求驗收的輸出，並未推定已經發布。驗 wheel 安裝後可離線讀取全部 79 頁手冊及相同版本變更記錄。

## 測試異動

同檔同名保留 T 編號，新定義從 T4486 起。對照函式從首個裝飾器到結尾的原始位元組。程式本體相同仍可能改用新的 helper、fixture、設定或回呼。新增 417，內容修改 143，原文相同 4,227，原位置不再存在 115。按路徑和名稱計算，更名可能同時列為消失及新增。

[前次執行期追蹤轉換](audit/trace-transition.json) 的 397 項中，有 381 項原文相同、13 項改寫、3 項已無原定義。[本輪重追](audit/runtime-397.md) 收集 400 個當前定義、573 組參數。571 組上游通過。T0144、T0344 保留待原生驗證。下表依新定義派工，舊編號不重複計入。

| 舊項 | 新核對入口 | 調整 |
| --- | --- | --- |
| T1118 | T4638 | 部分話題不合格時，已驗條目保持待處理。 |
| T1152 | T4643 | 新事實本身不直接改常駐選擇。 |
| T1752 | T4527–T4530 | 電腦支援 on_finish，核斷線後延遲關閉、無工作拒絕、結果未知。 |

六個 Tavily 專屬定義 T2563、T2966、T4248、T4885、T4886、T4894 改驗退役。混合測試 T1208、T1525、T2970 保留全部分支。T2970 依原始碼順序僅第 10、12 組驗退役，第 14 組驗原生設定。其餘測試中若原文出現舊後端，仍須核對實際路由、權限、錯誤、查詢和用量。

## 從呼叫路徑補入的條件

這些連結指向固定的 main。執行時看見函式進入後，再按實作另列需要驗的分支。測試未觸發的分支不計為通過。

| 來源 | 核對重點 | 卡與情境 |
| --- | --- | --- |
| [轉交後的父工作](audit/runtime-397.md#t0667) · [委派結果](audit/runtime-397.md#t0787) | 分開查所有權、等待權、實收游標及機主電腦的停止確認。 | CORE-064、EXT-012、DESK-002 · E27、E72 |
| [本人設備](audit/runtime-397.md#t4527) · [原請求及策略](audit/runtime-397.md#t1751) | wait、keep、close 各查工作提交、裝置回條和離線補送。 | EXT-020、EXT-075 · E43、E75 |
| [話題驗證](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/memory/profiles.py#L202) · [常駐選擇](audit/runtime-397.md#t4643) | 分清可修復的結構錯誤、應保留條目的話題錯誤及尚未發布的事實。 | CORE-068、CORE-069、CORE-070 · E08、E16、E57、E81 |
| [確認訊息](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/services/commands/confirmation.py#L37-L78) · [測試輔助程式](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/support/memory_resident_scene.py#L516-L521) | 本人先預覽、另訊確認。單條事實另走刪除和還原。 | CORE-076、EXT-039、EXT-048 · E09、E47、E63 |
| [工作模型](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/services/agent_runner.py#L246-L249) · [引用刷新](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/services/processor.py#L953-L967) | 續接讀原工作路由。等待後重新核對帳內被引事件及附件。 | CORE-065、CORE-067 · E42、E55 |
| [幀上限](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/llm/request_media.py#L53-L55) · [容量計算](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/llm/request_media.py#L272-L334) | 每個協議分驗幀數、位元組、同組多圖、新舊觀察與下一輪回放。 | CORE-066、EXT-031 · E85 |
| [原生編輯](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/external_agents/repository.py#L71-L91) · [遺失回條](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/external_agents/repository.py#L990-L1025) · [原因範圍](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/external_agents/delegation.py#L1249-L1275) | 沒有原始輸入時保留唯一差異。僅 ACP 指定遺失原因可結束未知運行。 | EXT-075、EXT-018、EXT-012 · E73、E19 |
| [計畫來源](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/memory/dream/repository.py#L597-L638) · [排程時段](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/settings_domains.py#L207-L212) · [時區](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/config.py#L353-L365) | 提交前重查身份和來源。排程逐設定驗時區與時段。 | EXT-033、EXT-035、EXT-039 · E32、E62 |
| [桌面服務](audit/runtime-397.md#t2449) · [串流關停](audit/runtime-397.md#t1661) · [安裝腳本](audit/runtime-397.md#t3794) | 共用視窗、訊號結束、平台選擇與實際安裝分開交證。 | EXT-022、EXT-077、EXT-016、EXT-040 · E20、E29、E44 |
