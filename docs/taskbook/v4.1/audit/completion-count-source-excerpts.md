# 擴展原計數行（逐字摘錄）

原文件：[yuki-extensions-current/implementation-progress.md](audit/source/yuki-extensions-current/implementation-progress.md)

## L1

**EXT-028 整卡驗收通過。** [#121](https://github.com/Institute-of-Agent-Life/yuki-extensions/pull/121)。正式 web-fetch 0.1.0、Host／SDK 1.0.0。Mac、Linux 和 Windows 各從原包驗 26 組讀頁與回放，另核對同包七項 Rust 網路檢查及 owner disposition，付費呼叫為零。擴展整卡 17／68。驗收回條 [fetch-source.json](../artifacts/EXT-028/published-01/fetch-source.json) SHA-256 `74058cd70b7eef11102397e815f988683f470771a67c31979ad082568e6e3b41`。現場舊卷待 EXT-041 逐筆對賬。[正式插件](https://github.com/Institute-of-Agent-Life/yuki-extensions/releases/tag/plugin/web-fetch/v0.1.0) · [Windows CI](https://github.com/Institute-of-Agent-Life/yuki-extensions/actions/runs/43690007873)

## L3

**EXT-026 整卡驗收通過。** [#119](https://github.com/Institute-of-Agent-Life/yuki-extensions/pull/119) 合入 `6e12e1188e60`。Mac、Linux 和 Windows 均使用 GitHub 下載的 participation 0.2.0、核心 Host／SDK 1.4.0 與 reader 63。明選 SELF、原來源、失回應冷啟、原送達時間與普通參與均通過，付費呼叫為零。擴展整卡 16／68。驗收回條 [self-tick-diff.json](../artifacts/EXT-026/01/self-tick-diff.json) SHA-256 `3a45365176576ee24da7376ddb021229801f2051df5d902f01d24d001970970d`。[正式插件](https://github.com/Institute-of-Agent-Life/yuki-extensions/releases/tag/plugin/participation/v0.2.0) · [Windows CI](https://github.com/Institute-of-Agent-Life/yuki-extensions/actions/runs/43689096433)

## L25

**EXT-025 整卡驗收通過。** 分支 `codex/ext-025-published-install`，[#112](https://github.com/Institute-of-Agent-Life/yuki-extensions/pull/112)。使用已發布的 participation 0.1.0、Host／SDK 1.3.0 和 reader 63。Mac、Linux 本地及 Windows Actions 各通過九筆真人接納、十筆 Main 實體請求和十六筆回環 Jev。原生提及、原引用及無引用續聊、quiet 或語義修正、冷啟、撤權和來源清除均有原線路，付費呼叫為零。驗收回條 [ordinary-replay.json](../artifacts/EXT-025/01/ordinary-replay.json) SHA-256 `b201c17c52a512519161ac554de9a0772c722c4bb1f15455e0fe4c984c9205aa`。擴展整卡 15／68，下一張 EXT-026 需要原機會模型和 SELF 反饋重放。[Windows CI](https://github.com/Institute-of-Agent-Life/yuki-extensions/actions/runs/43671008127)

## L53

**EXT-036 已完成。** [#95](https://github.com/Institute-of-Agent-Life/yuki-extensions/pull/95) 核對正式 Host；[#96](https://github.com/Institute-of-Agent-Life/yuki-extensions/pull/96) 的 `b5010e9bd5f6` 建置 SDK 1.2.0 獨立版本；[#97](https://github.com/Institute-of-Agent-Life/yuki-extensions/pull/97) 合入 `ab2c43e1ef89`。Mac、Linux 本地與 Windows Actions 各從已發布原包通過 23 組，掃描、指定修復、未知請求續查及冷啟擦除均通過，付費呼叫為零。擴展整卡為 14／68。[驗收回條](../artifacts/EXT-036/01/hygiene-report.json) · [維護插件 0.1.0](https://github.com/Institute-of-Agent-Life/yuki-extensions/releases/tag/plugin/memory-maintenance/v0.1.0)

## L93

**EXT-006 開發驗收完成。** 分支 `codex/ext-006-published-rest`。Mac、Linux、HJW Windows 各以 GitHub 下載的飛書 0.1.0 原包和正式 Host／SDK 1.1.0 通過 30 組文字／撤回、32 組上傳、22 組提及、三組話題與雙租戶入站。原包另在隔離線路驗兩域取件、token 續期、錯租戶拒絕、失回應及清除中斷。保留 HJW 先前原取件進入 Main 的證據，以及固定舊版 55 項核對、合成舊資料和空私庫清冊。三端逐次回條與 SHA-256 在 [lark-rest-receipts.json](../artifacts/EXT-006/published-rest-01/lark-rest-receipts.json)，總索引 SHA-256 `bfea4c760a5f907fddab0cbf5c1892e731026c0d2dc5567f4d2738e41cf98084`。核心來源 `09bdd7382de4`，擴展原包來源 `66a593a47cb8`，付費呼叫為零。現場企業連線及實例映射由 EXT-041 接續。此卡合入後，擴展完成 13／68。EXT-069 需核心提供受權的原群恢復接口，EXT-031 繼續三端附件重放。

## L99

**EXT-040 獨立 Rust 安裝器。** 分支 `codex/ext-040-standalone-installer`，yuki-setup alpha.3。Rust 程序直接驗證原 Ed25519 簽署、SHA-256 與包清冊，再安裝到新目錄。三端使用空 `PATH` 驗公開基底、原開發包和離線 `init`／`doctor`。Windows 的兩種原 web-fetch 選裝均完成握手。Mac 另以固定 Linux ARM64 映像通過 22 項 Compose 驗證。Linux 首次輸出遇到外接盤 AppleDouble 權限，改由容器內完成驗證，再封存回條。三端安裝器與來源清冊見 [setup-install.json](../artifacts/EXT-040/rust-installer-01/setup-install.json)，SHA-256 `a2c6ba351a07573eedb5f7635e68f12edd04eba19ee0979052e23cd10e53c703`。SWE-2 Max 核對原合同。此為未發布候選，完整卡仍需同架構 SnowLuma 的實際就緒驗證。正式總數 12／68。

## L103

**EXT-040 Compose 安裝已通過本地三端驗證。** [#65](https://github.com/Institute-of-Agent-Life/yuki-extensions/pull/65) 合併 `edfadf86fcc3`，分支 `codex/ext-040-compose-install`，yuki-setup alpha.2。Mac、Linux、HJW 分別完成 7、7、8 項原生基底 1.0 安裝驗證。Mac 另用固定 Linux ARM64 映像完成 22 項 Compose 操作。兩個同名安裝擁有獨立資料卷，重建後各自保有資料。明選的外部入口只在既有代理網路提供 `/readyz`，未設定的 QQ 路由回傳 404。未發布三端包、來源雜湊與原回條在 `artifacts/EXT-040/compose-entry-04/setup-install.json`，SHA-256 `d2923d6926a053e13352962b2065e72c38cf760f0217c81ca9f7054edfb890b3`。完整卡仍需 SnowLuma 的同架構原映像、啟動就緒及 QQ 登入驗收，正式總數 12／68。

## L107

原包、來源快照、雜湊與回條位於 `artifacts/EXT-006/original-mentions-02/original-mentions.json`，SHA-256 `0e7764a1340037607a182eb0bba9406dd757196d0f715687ea2a136def660d7f`。三端該輪自建 target 已清理。此為未發布開發候選，整卡待擴充公開合同驗收，正式完成數維持 12／68。

## L113

附件上傳 #62 的本地提交 `890d695a0def` 已合併 main `a5d126f8bdc5`，合併回條見 `artifacts/ci/local-pr/62/receipt.json`。全部為未發布開發候選，實際部署的 tenant 綁定、secret 引用、私庫盤點與 CORE-041 映射留待實例核對。正式總數維持 12／68，下一步完成核心原 account 提及與飛書消費者。

## L117

三端包雜湊為 Mac `f2273eb2aece656acfabef5fb98506bc188d1998426a70195b4757b0d24f2623`、Linux `1910aab1e690e761e7f8f8871b40a8f338e3dd9beed8450a046f293796ab8db6`、Windows `5f1814d205c0dfb8e1425e2e514fc69609b1629a4a598d9388788750f486c001`。本輪原包均為未發布開發候選，平台和模型均用回環，付費呼叫為零。三端 gate 自建 target 已清理，另清理兩個已完成 SDK20 的 Mac 預驗 target，共 942,468,338 bytes，2,437 個保留檔案校驗相符，回條在 `artifacts/ci/cleanup-20261107/rest20-preflight/`。完整 EXT-006 保持進行中，正式總數維持 12／68，接續結構化提及與 owner-disposition。

## L121

本輪修正 Windows curl 7.79.1 長配置行遺失正文／授權的故障，REST 使用 curl 8.3 以上的 binary stdin 與子程序環境展開，HJW 明選現有 Git curl 8.17.0。獨立重現與修正對照見 `artifacts/EXT-006/curl-compatibility/`。另修正取消驗收對 Windows TCP reset 的判讀。前兩輪失敗詳 `original-rest-22/previous-attempts.json`，本輪三端編譯 target 已清理。全部候選尚未發布，正式總數維持 12／68，接續原生附件上傳、結構化提及與 owner-disposition。

## L123

**EXT-006 原話題定位三端通過。** 分支 `codex/ext-006-original-delivery`，#60 的飛書 alpha.5 鎖定核心 #113 三端候選 `e6e4972a76911` 與 Rust SDK alpha.18。Mac、Linux、HJW 各完成三種話題情境、同安裝 alpha.4 → alpha.5 → alpha.4 回讀及原 app／tenant 媒體回歸。原 `thread_id` 保持事件去重鍵，原 `topic_root` 由首次接納獨立保存，舊事件重投沒有補填。601 個快照檔案與三端原包經核對，EXT-001／002／019 基線的 47 個輸入保持相同，完整證據在 `artifacts/EXT-006/original-topic-18/`。所有平台端點使用回環，付費呼叫為零。正式任務總數維持 12／68，原生投遞、上傳分步與 owner-disposition 繼續實作。

## L133

**Telegram 0.1.0 已正式發布。** 分支 `codex/telegram-published-receipt` 補存發布、五個附件回取驗 SHA 及舊工作流停用回條。來源 `e9e012d761da`、SDK 1.0.0。Linux arm64 需 glibc 2.39 以上與 curl，已在 glibc 2.41 的本地鏡像重放。本次文件提交沿用 #58 的三端各 22 例，全部 556 個執行／測試／依賴輸入逐檔相同，另核對核心 #110 三端各 51 張檢查。具體版本與完整 SHA-256 在 `artifacts/EXT-043/published-0.1.0/`。此處補記既有 EXT-043 的發布狀態，正式完成數仍 12／68。