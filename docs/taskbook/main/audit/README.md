# 交付證據核對

[回主冊](../Yuki-多語言重構總任務書-main.md)

`source-map.json` 保存靜態核對項。`inventory.py` 按卡、案例、API、使用介面、設定、資料、工具、SDK 和原始測試重新推導。`expected` 表示應交狀態。`dimensions` 依裝飾器源碼順序，`null` 表示宣告本身無法直接計數。`collected-nodes.json` 收錄完整參照摘要，遠端須另交收集與執行記錄。查 ID、補列項和適用限制見[全表覆核](source-review.md)。此表不會自行產生通過紀錄。

在 main 任務書目錄使用 Python 3.12 執行。

```sh
python3.12 -B audit/validate.py
python3.12 -B audit/validate.py --source /path/to/Yuki
python3.12 -B audit/source_review.py --added
python3.12 -B audit/check_results.py --list
python3.12 -B audit/check_results.py /path/to/results.json
```

`--source` 只讀指定 Git 物件，不切分支，不匯入產品。倉庫需含本輪比較區間。契約的匯出來源是 `client_openapi()`、`attach_admin_api`、`_registered_specs()`、`FAMILIES`、`Settings.model_fields`、三個命令入口及 `select_bundle_files`。檔案核對不會重跑匯出器或產品。

## 結果格式

結果、收集紀錄與去識別化回條另存於受控證據目錄。檔案引用使用相對結果檔的 `file` 和對應 `sha256`，不得引用結果檔本身或目錄外路徑。每個 JSON 物件的鍵必須唯一。

- 頂層 `upstream` 是本次 Yuki 完整提交。`candidate` 是由 `CORE`、`EXT`、`DESK` 三個完整提交組成的物件。來源還須由審閱者核真實套件、簽章、平台及來源鎖。
- `budget` 附檔案引用，列 `project_peak_bytes`、`slot_peak_bytes`、`continuous`、`hard_enforced` 和 `max_gap_seconds`。查看全程記錄、限額實作、跨進程鎖及收尾狀態，不以單一峰值截圖認定合格。
- `collection` 指向當前收集清冊。清冊包含 `upstream`、`nodes`。每個 T 編號對應完整、唯一的實際節點名稱陣列。腳本及歷史樣本若不在 pytest 自動收集範圍，明列其獨立入口及核實方式。候選測試逐組對回上游。另存實際收集命令、原始輸出、fixture 展開與人工核對差異。
- `results` 以靜態 ID 為鍵。每筆含 `upstream`、`candidate`、`owner`、`status` 和證據的 `file`、`sha256`。結果須符合清冊的 `expected`。測試另交 `variants`，鍵與收集節點相同，每組附 `status` 和檔案引用。混合項須逐組證明保留與退役分支，T2970 的 `retirement_indices` 為 `[10,12]`。清冊中帶 `native_agent` 的 [21 個原生定義](source-review.md#native) 另交 `native_agent_verified` 和相應原生證據，未獲授權不得聲稱完成。
- 逐項證據需含原輸入、操作主體、執行環境、實際與預期、錯誤、前後狀態、回條、外部效果及金額來源。多項共用檔案時用 ID 定位。審閱者另查原件是否真實、涵蓋行為及費用是否一致。未測、失敗、缺證或無權時保留原因，不得填預期狀態湊數。

## 參照測試與候選節點

[36 組後續呼叫與驗收](runtime-36.md) 可按主責卡、情境和節點查證。`runtime-36.json` 的 `items` 用「T 號-原收集序號」對回 `runtime-397.json`。`supporting` 是另一次上游測試，`consumers` 是受控輸入，`runtime-follow-paths.json` 使用獨立符號表。只在同一次記錄內還原呼叫棧。腳本命令、Compose 展開值和退出碼請用 `--facts` 讀取。從任務書目錄執行下列命令。

```sh
python3.12 -B audit/runtime_follow.py --check
python3.12 -B audit/runtime_follow.py T2940 --variant 10 --facts
python3.12 -B audit/runtime_follow.py T2034 --paths --contains effect_window
```

兩個參數軸的 44 個節點保留原序號，依原始碼參數值重建節點摘要。T2003、T2940、T3801、T4051 的 `parameters` 對應 `axis_order`，不可用展開後的 `indices` 直接充當軸內位置。檢查器只讀已記錄的證據。完整性通過不會改動候選狀態。

[397 項逐條結果](runtime-397.md) 包含讀取命令、平台、缺口及責任卡。`runtime-397.json` 每個 `items[T]` 列當前來源、舊號及各節點。`reference_passed` 僅適用上游，`pending_native` 只有收集與來源。`trace-transition.json` 的 `owner`、`previous_variants` 是前次資料，`current_owners`、`current_ids` 和 `current_variants` 是本次資料。`previous_variants` 統計前次已執行數，兩個原生項為零。

原始測試節點使用相對 Yuki 根目錄的 pytest `nodeid`，保留完整參數後綴和大小寫。`reference_nodes` 覆蓋 4,787 個定義的 8,173 個唯一節點，各取原字串的 UTF-8 SHA-256。前批 400 個定義的 573 組已包含在內。清冊必須含每一組，校驗同時保留原本的數量、主責、原生及退役分支要求。平台另收集的節點仍要交結果。不能將這份上游記錄用作候選的結果檔。

`runtime-paths.json` 中的 `symbols`、`stacks`、各 `runs[T]` 及對照表的 `compared_names` 均使用 JSON、gzip、Base64，讀取器按需解碼。函式表自 1 編號，保存路徑、定義行和限定名。棧表自 1 編號，保存上一層、函式、上層呼叫行及中間的外部 Python 幀數，0 表示無上層。`runs[T]` 按組別、程序、setup／call／teardown 保存棧編號序列。`thread` 是每個階段自 0 起算的切換位置。`process=0` 是主程序，子程序編號只在原批次有效。`origin` 留存啟動來源，`complete=false` 表示未收尾。`launches`、`resources` 記錄啟動和首次開檔的位置。`compared_names` 的名稱表自 0 編號，每個 T 號對應本次才觀察及本次未觀察到的兩組名稱索引。

執行環境的 Linux 映像摘要為 `sha256:4b269ef29aa442811ef4d2ff10f21a7894f79c54fcc5e2748bf8e66cc9379bc3`。容器未接入外網。使用映像內現成的 Vec1，載入前比對 `vec1.c`、`sqlite3.h`、`sqlite3ext.h` 及庫的 SHA-256 `e5d70cec620c7bbb058e77dd7bb41872d9b78452117984cb9a67a0b3e023cec0`。本次原始碼來自固定的 main。`validate.py --source` 在記憶體解析 Git 物件、核對實際函式定位，不執行上游或簽發產品結果。

`runtime-397.json` 的 `exit_recheck` 來自獨立補跑。採用父程序收到的 `asyncio.BaseSubprocessTransport._process_exited` 回報。每筆以同一次執行的程序 ID 與子程序啟動摘要核實歸屬，交付件只留節點摘要、階段、退出值、追蹤結尾狀態、進入數和 pytest 三階段結果。原測試端的結尾標記和父程序回報分開保存。
