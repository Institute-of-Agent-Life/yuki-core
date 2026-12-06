# v4.1 三倉聯合套件稽核附件

日期：2026-12-05。上一層六份主文檔。edition=`v4.1-three-repository-2026-12-05`，取代此前同名兩倉v4.1 ZIP；以DELIVERY-MANIFEST與hash識別。保留原v4.0及上一輪修訂，新增正式Desktop、三倉共用K16與七項核對。

## 本次實際執行範圍

離線檢查通過：90張完整卡（25核心、60擴展、5桌面）、900固定欄位、188條直接先決、18個可開工前沿、零循環／冗餘。原v4.0圖271邊中的111冗餘重現；前版v4.1為178邊，新增三倉語義並補齊EXT-046→EXT-016後193邊再歸約刪5成188，可達性不變。舊126卡＋30張v4.0增量＋5張DESK共161行台帳；歷史51／16唯一完成數不變，EXT-067不重排。

**73項負例（含本地勘誤新增之EXT-016漏邊與舊TS後端殘留文案2項負例）、15項正例全部逐項檢查通過。** 原12負例名稱/目的保留，每負例必觸發指定錯誤碼，不靠其他同步錯誤湊拒絕。前版「Desktop在預算外」兩個測試依最新明示要求換成納入總H；舊結果/原檢查器另存歷史。新增檢查涵蓋雙契約source/hash/rev、producer→consumer可達、connector0.10.1/wire4、最終發布未跳過DESK-005、required E2E不可skip、Node不可變服務端、Desktop安裝副本/快取納帳、單槽/單OS/arch及sparseimage。

容量回條使用**合成規格測試資料**，不是實機量測。H=3,221,225,472bytes、W=2,684,354,560bytes；八分類soft_guidance合計4352MiB不是保留額度。CORE-061/EXT-072/EXT-073/DESK-001冷暖量測未跑，完整打包由DESK-005補測；policy和候選lock維持pending。有限peak_observed不冒稱連續瞬間上限已證，OS quota只選配。

35件原MANIFEST來源的大小及SHA-256已重算；含原索引/遠端紀錄等42件保留檔位元組不變。四處花括號缺陷仍展開16條、全對包內快照；目前path-review有388列，Desktop只核對實際讀過的固定來源檔，不假裝全倉樹。

## 新Desktop來源核讀

main已實際只讀查詢並釘`8db78d3bac1f7454b5227dfe3840e82a058c7a1e`。15筆檔案讀取記錄含完整或部分源碼，以及兩份OpenAPI僅元資料；每筆coverage分列。讀到舊Python exporter、舊connector子目錄、舊部署打包器、簽名commit綁定與舊reference server接線，分派到DESK卡。

OpenAPI SHA256是釘版source.json的聲明，bytes由目錄API核實；未重新取得完整正文重算hash。beta.8 release元資料查到pre-release且immutable=false；21資產/兩個尺寸及本機28GB沿使用者報告，未下載驗簽所有二進位、未連使用者電腦清理。舊core/extensions/upstream本輪沿已知pin，不把舊查詢冒稱新main。

## 主要附件

| 檔案 | 用途 |
|---|---|
| source/、input-validation.json、source-index.json | 35來源原件、原MANIFEST/checksum與大小/行數索引，保原bytes |
| remote-observations.json | 原v4.0固定上游/core/extensions查讀紀錄，不重新解釋成Desktop |
| desktop-remote-observations.json、desktop-paths.json | 本輪Desktop遠端SHA、讀取範圍/限制、已查路徑；Git blob SHA1不冒充內容SHA256 |
| desktop-user-request.txt | 本輪完整七項修訂輸入 |
| desktop-integration-lock.json | 三實作倉及獨立oracle來源pin、契約/connector/部署/E2E交接計畫；candidate尚pending，非已發布lock |
| desktop-upstream-tail.json | 930292c7後至b4d04bf9的10個提交元資料，非十份diff已全讀 |
| commit-dispositions.json、migration-map.json | 完整159提交、15份遷移；原標題/日期/SHA保留 |
| card-registry.json、execution-cards.json、superseded-cards.json | 161行總台帳、90張完整執行卡、EXT-067完整歷史及合併定位 |
| dependency-waves.json、dependency-reduction.json | 188直接邊、18前沿；193→188歸約及原111冗餘可重現 |
| dependency-v4.0-reference.json | 原圖歷史參照，不能恢復成當期排程 |
| path_tools.py、path-review.json、path-review-delta.json | 花括號解析、原快照/新遠端路徑核查及四缺陷16路徑 |
| budget-policy.json | 三倉同機H/W、互斥槽/回收/環境規則、soft_guidance與pending校準 |
| e2e-matrix.json | E01–E24產品驗收計畫，本輪均planned_not_run |
| document-map.json、validate.py、validation-report.json | 六份文檔映射、標準庫離線檢查器與本輪實跑報告 |
| preservation-report.json、revision-report.json | 42原件保留憑據、七項要求對照、精準變更卡清單與行數比較 |
| archive/previous-two-repo-v41/ | 前版兩倉v4.1的實跑結果/修訂報告/驗證器（已移入子目錄歸檔，僅歷史追溯） |
| v4.0-baseline-validation.json、v4.0-sha256-check.txt、validate-v4.0-reference.py.txt | 原v4.0實跑及原12負例完整歷史，不適用舊硬分項規則 |

## 重現

解壓至套件根，Python僅需標準庫。輸出新檔，不覆寫交付報告：

```sh
python -B audit/validate.py --self-test --out audit/validation-rerun.json
sha256sum -c SHA256SUMS.txt
```

macOS可用`shasum -a 256 -c SHA256SUMS.txt`。根SHA256SUMS涵蓋交付檔及DELIVERY-MANIFEST（不涵蓋自身）；manifest列其他全部payload（不自含，也不含根checksum，避免循環）。重跑產生的新檔不在原交付清單。ZIP封裝後另行解壓驗CRC、檢查器、全部checksum與manifest；封裝後報告在ZIP外另交，避免將ZIP自身hash寫回ZIP。

## 實作界線

本輪未編譯產品、未執行真Electron/SSH/平台E2E、未清理使用者287GB或Desktop28GB、未發版或修改遠端倉。卡內branch/ci/v4/新wrapper命令均是待實作規格，本輪沒有產品branch或commit。只有本文audit程式及文檔檢查確實執行。資料尚待採集與確定不支持分列，不能把缺測寫成不存在。
