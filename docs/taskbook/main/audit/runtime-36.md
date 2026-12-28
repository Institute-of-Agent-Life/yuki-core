# 36 組測試的後續呼叫與驗收

[總任務書](../Yuki-多語言重構總任務書-main.md) · [397 項總表](runtime-397.md) · [逐組記錄](runtime-36.json) · [呼叫序列](runtime-follow-paths.json) · [讀取器](runtime_follow.py)

**36 組原測試逐一重跑通過。** 對照 [Yuki main 704dd0b](https://github.com/YuanYeYouTao/Yuki/commit/704dd0bb48d25cd2997aa7cb1deb61aa456221d8)。原始節點的 SHA-256 與原清冊逐一相符。另跑 38 組現行關聯測試，全部通過，並以 24 次離線檢查核對設定和啟動程序。這些數字分開統計，原 573 組的分母及候選狀態不變。

| 原測試 | 組數 | 往下核到的結果 |
| --- | ---: | --- |
| T0005、T0006 | 2 | Echo 匯入及權限、Host 合約、啟停與回呼 |
| T2033、T2034 | 3 | 兩個供應商協議的序列化、離線 HTTP 收件、工作樹快照和回放 |
| T2406–T2409 | 7 | 實際 Compose 展開、啟動條件、共用目錄、OneBot 寫檔和日誌設定 |
| T2940 | 16 | 四個代理鍵乘四個來源，逐組驗 Bot、SnowLuma 與直接啟動 |
| T3794、T3799、T3802 | 7 | 安裝器行號和呼叫次序、非互動拒絕、缺少映像時的零寫入 |
| T3818 | 1 | 兩個實際 TOML 範例、載入、正規化與三種舊路由 |

**閱讀表格時，請分開原測試與關聯測試。** 原測試欄只記錄該節點。後續證據列出獨立測試與另外執行的輸入，不把它們拼成單一呼叫棧。點各節測試編號開啟固定提交的測試原文。每條分支的輸入、退出碼、工具輸出摘要和來源都能用組號查詢。

```sh
python3.12 -B audit/runtime_follow.py T2940 --variant 10 --facts
python3.12 -B audit/runtime_follow.py T3794 --variant 3 --facts
python3.12 -B audit/runtime_follow.py T2034 --paths --contains effect_window
python3.12 -B audit/runtime_follow.py T0006 --events --contains _effective_config
python3.12 -B audit/runtime_follow.py --check
```

## 這次改動的 11 張卡

| 變更 | 卡片 | 跨倉驗收 |
| --- | --- | --- |
| Echo 原包、權限及生命週期 | [EXT-047](../擴展倉庫-提交級任務書-main.md#ext-047)、[CORE-074](../核心倉庫-提交級任務書-main.md#core-074) | [E46](../跨倉驗收與功能反查-main.md#e46) |
| 首次喚醒、序列化與回條視窗 | [CORE-066](../核心倉庫-提交級任務書-main.md#core-066) | [E33](../跨倉驗收與功能反查-main.md#e33) |
| 部署、設定來源、QQ、原機升級 | [EXT-040](../擴展倉庫-提交級任務書-main.md#ext-040)、[CORE-072](../核心倉庫-提交級任務書-main.md#core-072)、[EXT-082](../擴展倉庫-提交級任務書-main.md#ext-082) | [E44](../跨倉驗收與功能反查-main.md#e44)、[E62](../跨倉驗收與功能反查-main.md#e62)、[E66](../跨倉驗收與功能反查-main.md#e66)、[E86](../跨倉驗收與功能反查-main.md#e86) |
| 公開探針與授權健康詳情 | [EXT-046](../擴展倉庫-提交級任務書-main.md#ext-046)、[EXT-080](../擴展倉庫-提交級任務書-main.md#ext-080) | [E39](../跨倉驗收與功能反查-main.md#e39)、[E80](../跨倉驗收與功能反查-main.md#e80) |
| 模型範本、退役路由和備援 | [EXT-049](../擴展倉庫-提交級任務書-main.md#ext-049)、[CORE-065](../核心倉庫-提交級任務書-main.md#core-065) | [E44](../跨倉驗收與功能反查-main.md#e44)、[E83](../跨倉驗收與功能反查-main.md#e83) |
| 依節點摘要及每軸座標簽收 | [CORE-047](../核心倉庫-提交級任務書-main.md#core-047) | [E44](../跨倉驗收與功能反查-main.md#e44)、[E66](../跨倉驗收與功能反查-main.md#e66) |

## 執行環境和證據範圍

- macOS arm64 上用 Docker Compose v2.40.3-desktop.1 實際執行 `config --format json`。這次未啟動正式部署。兩個範本另以明示啟用值重做控制組。初次觀察器誤把 pytest 的整體編號用作雙軸座標，已依完整節點身分修正並重跑。
- Linux arm64 斷網容器內跑原測試及 PowerShell 7.7.1。PowerShell 記錄 install.ps1 行號及上游函式代收的 Docker 命令。POSIX 兩個拒絕分支使用 sh -x，只留執行步驟、檔案摘要與退出碼。另用上游測試核設定遷移、真實 ASGI 處理函式及臨時 Unix socket，未實際拉映像或安裝到 Windows。
- 16 次代理檢查用真實 Compose 展開值與直接啟動對照。6 次啟動腳本檢查以臨時命令記錄目錄、權限及服務啟動請求，沒有實際更改系統目錄或切換身分。兩個啟用例再呼叫正式渲染器。另 2 次用合成環境值載入範例並核對舊設定。全程未發送模型 API 請求。
- 上游 40 個定義共 74 組。喚醒套件及健康檢查所在批次各有一則 pytest 警告，未計為失敗。工作喚醒報告的 141 個內部判定均通過，無缺項。本頁的原測試、關聯測試和離線檢查共記錄 3,251,328 次專案 Python 函式進入。第三方工具只記錄命令、輸出與可觀察的效果。未覆蓋的產品環境包括真實 QQ 登入、容器日誌輪替、正式映像拉取與部署。三倉候選仍待獨立驗收。

<a id="t0005"></a>

## [T0005](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/examples/plugins/com.example.echo/tests/test_echo_plugin.py#L127-L142)　Echo 匯入

[EXT-047](../擴展倉庫-提交級任務書-main.md#ext-047) · [E46](../跨倉驗收與功能反查-main.md#e46) · [回原測試](runtime-397.md#t0005)

讀 echo_plugin.py → ast.parse → ast.walk 兩類匯入 → 取根名稱比對。另由 SDK 契約測試核 manifest、授權、註冊、啟動、停止與卸載。範例的匯入清單只約束 Echo。

來源　[echo_plugin.py L3-L28](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/examples/plugins/com.example.echo/echo_plugin.py#L3-L28)、[contract.py L20-L63](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki_plugin_sdk/testing/contract.py#L20-L63)、[loader.py L38-L86](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/plugin_host/loader.py#L38-L86)

獨立測試　[T0003](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/examples/plugins/com.example.echo/tests/test_echo_plugin.py#L73-L83)、[T0004](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/examples/plugins/com.example.echo/tests/test_echo_plugin.py#L86-L124)

| 原測試組號 | 座標 | 輸入 | 核對結果（含後續證據） |
| --- | --- | --- | --- |
| <a id="t0005-1"></a>T0005-1 | – | 原始碼匯入 | 四個匯入根符合範例限制。Host 契約的六個檢查點皆通過。 |

<a id="t0006"></a>

## [T0006](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/examples/plugins/com.example.echo/tests/test_echo_plugin.py#L145-L154)　Echo 權限

[EXT-047](../擴展倉庫-提交級任務書-main.md#ext-047) · [E46](../跨倉驗收與功能反查-main.md#e46) · [回原測試](runtime-397.md#t0006)

讀 plugin.toml → tomllib.loads → permissions 取交集。獨立跑 load_manifest、批准、綁定 registrar、載入並呼叫 EchoPlugin。FakePluginContext 測群優先於本人及全域，工具與回覆事件分別計一次，命令回原文。

來源　[plugin.toml L1-L23](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/examples/plugins/com.example.echo/plugin.toml#L1-L23)、[contract.py L20-L63](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki_plugin_sdk/testing/contract.py#L20-L63)、[echo_plugin.py L51-L161](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/examples/plugins/com.example.echo/echo_plugin.py#L51-L161)

獨立測試　[T0003](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/examples/plugins/com.example.echo/tests/test_echo_plugin.py#L73-L83)、[T0004](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/examples/plugins/com.example.echo/tests/test_echo_plugin.py#L86-L124)

| 原測試組號 | 座標 | 輸入 | 核對結果（含後續證據） |
| --- | --- | --- | --- |
| <a id="t0006-1"></a>T0006-1 | – | manifest 及回呼 | 七項權限不含三項禁用能力。群設定優先。工具和 reply_sent 各記一次。 |

<a id="t2033"></a>

## [T2033](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_cache_layout_e2e.py#L2585-L2602)　請求位元組

[CORE-066](../核心倉庫-提交級任務書-main.md#core-066) · [E33](../跨倉驗收與功能反查-main.md#e33) · [回原測試](runtime-397.md#t2033)

json.dumps 的原始編碼與 _wire_units 分開量。後者用 _strip 遞迴移除三種快取標記，再按協議拆單元及排序鍵。T2028 的 _review 以 httpx 重建請求比對 Story.raw。T2029 查相同快照冷重放，T2030 查未配對工具只在原鏈追加。這些量測不能推算供應商實際快取命中或費用。

來源　[test_work_wake_cache_layout_e2e.py L950-L973](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_cache_layout_e2e.py#L950-L973)、[test_work_wake_rebase_e2e.py L70-L70](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_rebase_e2e.py#L70-L70)、[test_work_wake_rebase_e2e.py L103-L108](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_rebase_e2e.py#L103-L108)、[test_work_wake_cache_layout_e2e.py L1820-L1826](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_cache_layout_e2e.py#L1820-L1826)、[gemini.py L211-L227](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/llm/gemini.py#L211-L227)、[openai_responses.py L92-L118](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/llm/openai_responses.py#L92-L118)、[deepseek_responses.py L77-L95](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/llm/deepseek_responses.py#L77-L95)

獨立測試　[T2028](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_cache_layout_e2e.py#L2131-L2357)、[T2029](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_cache_layout_e2e.py#L2381-L2439)、[T2030](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_cache_layout_e2e.py#L2442-L2507)、[T2032](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_cache_layout_e2e.py#L2556-L2582)

| 原測試組號 | 座標 | 輸入 | 核對結果（含後續證據） |
| --- | --- | --- | --- |
| <a id="t2033-1"></a>T2033-1 | 1 | Gemini | 反例的原始本文不同、單元相同。正式轉接器的離線編碼與測試端收件逐位元組一致。 |
| <a id="t2033-2"></a>T2033-2 | 2 | Responses | 反例的原始本文不同、單元相同。正式轉接器的離線編碼與測試端收件逐位元組一致。 |

<a id="t2034"></a>

## [T2034](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_cache_layout_e2e.py#L2605-L2614)　視窗外回條

[CORE-066](../核心倉庫-提交級任務書-main.md#core-066) · [E33](../跨倉驗收與功能反查-main.md#e33) · [回原測試](runtime-397.md#t2034)

_latest 直接從完整 times 求最大值，_losses 核最新與未決鍵。另跑 WorkSession.execution_evidence → WorkRepository.effect_window → 同一讀交易兩次 _read_effect_evidence → 合併未決鍵 → _r6 重建視窗。切勿用已裁切清單自證完整。

來源　[test_work_wake_cache_layout_e2e.py L1100-L1103](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_cache_layout_e2e.py#L1100-L1103)、[test_work_wake_cache_layout_e2e.py L1243-L1255](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_cache_layout_e2e.py#L1243-L1255)、[test_work_wake_cache_layout_e2e.py L1955-L1976](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_cache_layout_e2e.py#L1955-L1976)、[work_session.py L839-L844](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/runtime/work_session.py#L839-L844)、[work_repository.py L2472-L2542](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/runtime/work_repository.py#L2472-L2542)

獨立測試　[T2028](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_cache_layout_e2e.py#L2131-L2357)、[T2031](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_cache_layout_e2e.py#L2517-L2549)、[T2035](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_work_wake_cache_layout_e2e.py#L2617-L2654)

| 原測試組號 | 座標 | 輸入 | 核對結果（含後續證據） |
| --- | --- | --- | --- |
| <a id="t2034-1"></a>T2034-1 | – | 視窗只有 k1、k2 | 完整快照選出 k3。兩協議另驗最近 32 筆加全部未決回條，按原鍵去重。 |

<a id="t2406"></a>

## [T2406](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_compose_template.py#L34-L46)　新裝基礎服務

[EXT-040](../擴展倉庫-提交級任務書-main.md#ext-040) · [E44](../跨倉驗收與功能反查-main.md#e44) · [回原測試](runtime-397.md#t2406)

_render 複製兩份 Compose 和 .env.example → 指定檔案組合 → config --format json → 核 Bot 的掛載目標與服務清單。再把實際設定交給 start.sh，記錄目錄與執行身分交接命令。另核設定寫入與遷移。

來源　[test_compose_template.py L15-L46](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_compose_template.py#L15-L46)、[docker-compose.yml L54-L65](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docker-compose.yml#L54-L65)、[docker-compose.local.yml L1-L25](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docker-compose.local.yml#L1-L25)、[start.sh L4-L16](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/scripts/start.sh#L4-L16)

獨立測試　[T2543](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_deployment_setup.py#L179-L240)、[T2544](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_deployment_setup.py#L243-L275)

| 原測試組號 | 座標 | 輸入 | 核對結果（含後續證據） |
| --- | --- | --- | --- |
| <a id="t2406-1"></a>T2406-1 | 1 | 基礎檔 | WebUI 目錄可寫，只有 Bot、Manager。啟動腳本要求交接目錄，未要求輸出 OneBot。 |
| <a id="t2406-2"></a>T2406-2 | 2 | 基礎＋本機覆蓋 | WebUI 目錄可寫，只有 Bot、Manager。啟動腳本要求交接目錄，未要求輸出 OneBot。 |

<a id="t2407"></a>

## [T2407](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_compose_template.py#L49-L54)　未提供 SnowLuma 映像

[EXT-040](../擴展倉庫-提交級任務書-main.md#ext-040) · [E44](../跨倉驗收與功能反查-main.md#e44) · [回原測試](runtime-397.md#t2407)

_render → --profile snowluma → 檢查 config 的非零退出與診斷。另由 setup 驗新裝及啟用缺少映像均拒絕。這個失敗點早於容器啟動。

來源　[test_compose_template.py L49-L54](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_compose_template.py#L49-L54)、[docker-compose.yml L127-L144](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docker-compose.yml#L127-L144)、[test_deployment_setup.py L107-L177](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_deployment_setup.py#L107-L177)

獨立測試　[T2540](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_deployment_setup.py#L107-L119)、[T2542](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_deployment_setup.py#L165-L176)

| 原測試組號 | 座標 | 輸入 | 核對結果（含後續證據） |
| --- | --- | --- | --- |
| <a id="t2407-1"></a>T2407-1 | – | 啟用但未給映像 | config 回 1，診斷同時指出 snowluma 與 image，沒有建立服務。 |

<a id="t2408"></a>

## [T2408](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_compose_template.py#L57-L79)　共用資料與啟動條件

[EXT-040](../擴展倉庫-提交級任務書-main.md#ext-040) · [E44](../跨倉驗收與功能反查-main.md#e44) · [回原測試](runtime-397.md#t2408)

_render → 同一資料來源分別掛入 Bot /app/snowluma-data、SnowLuma /app/data。以同一輸入再明設 COMPOSE_PROFILES=snowluma。start.sh 在清單含 snowluma 且輸出路徑非空時才呼叫 render-snowluma-config。另在臨時目錄實跑寫檔、合併、錯誤保留。與 snowluma-runtime 的讀寫方向分開。未啟動真實 QQ。

來源　[test_compose_template.py L57-L79](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_compose_template.py#L57-L79)、[docker-compose.yml L22-L45](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docker-compose.yml#L22-L45)、[docker-compose.yml L169-L175](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docker-compose.yml#L169-L175)、[start.sh L18-L39](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/scripts/start.sh#L18-L39)、[cli.py L145-L209](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/cli.py#L145-L209)、[service.py L270-L300](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/deployment_setup/service.py#L270-L300)

獨立測試　[T1609](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_snowluma_lifecycle_e2e.py#L1035-L1222)、[T2538](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_deployment_setup.py#L68-L77)、[T2541](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_deployment_setup.py#L122-L162)、[T2569](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_deployment_setup.py#L851-L883)

| 原測試組號 | 座標 | 輸入 | 核對結果（含後續證據） |
| --- | --- | --- | --- |
| <a id="t2408-1"></a>T2408-1 | 1 | 基礎檔 | 兩端掛載同源。僅 CLI profile 未觸發寫檔，另傳入 snowluma 才要求輸出。實測合併後只有一筆 yuki，保留其他設定。 |
| <a id="t2408-2"></a>T2408-2 | 2 | 基礎＋本機覆蓋 | 兩端掛載同源。僅 CLI profile 未觸發寫檔，另傳入 snowluma 才要求輸出。實測合併後只有一筆 yuki，保留其他設定。 |

<a id="t2409"></a>

## [T2409](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_compose_template.py#L85-L108)　容器日誌輪替

[EXT-040](../擴展倉庫-提交級任務書-main.md#ext-040) · [E44](../跨倉驗收與功能反查-main.md#e44) · [回原測試](runtime-397.md#t2409)

_render → Compose 合併 logging 錨點 → 各服務檢查 driver 及 options。原測試只核選項名稱，補查渲染值。這裡量到的是設定，實際輪替仍待部署驗證。

來源　[test_compose_template.py L85-L108](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_compose_template.py#L85-L108)、[docker-compose.yml L3-L8](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docker-compose.yml#L3-L8)、[docker-compose.local.yml L1-L25](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docker-compose.local.yml#L1-L25)

獨立測試　[T1609](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_snowluma_lifecycle_e2e.py#L1035-L1222)

| 原測試組號 | 座標 | 輸入 | 核對結果（含後續證據） |
| --- | --- | --- | --- |
| <a id="t2409-1"></a>T2409-1 | 1 | 基礎檔 | 三個服務均為 json-file，max-size 為 10m，max-file 為 5。 |
| <a id="t2409-2"></a>T2409-2 | 2 | 基礎＋本機覆蓋 | 三個服務均為 json-file，max-size 為 10m，max-file 為 5。 |

<a id="t2940"></a>

## [T2940](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_http_environment.py#L113-L170)　四種代理來源

[EXT-040](../擴展倉庫-提交級任務書-main.md#ext-040) · [E44](../跨倉驗收與功能反查-main.md#e44) · [回原測試](runtime-397.md#t2940)

臨時 .env 與程序變數 → Compose 插值優先小寫，包含空值 → Bot 同時取得大小寫別名，SnowLuma 不繼承這對代理鍵。用實際展開的兩個值再跑 load_http_environment，對照跳過 Compose 的直接啟動。直接啟動只要程序已有任一大小寫就保留，否則才讀檔案並設定大寫。另驗 Bot、CLI 和 setup 的載入根與時點。

來源　[test_http_environment.py L113-L170](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_http_environment.py#L113-L170)、[docker-compose.yml L16-L30](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/docker-compose.yml#L16-L30)、[http_environment.py L32-L51](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/http_environment.py#L32-L51)、[command.py L155-L160](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/deployment_setup/command.py#L155-L160)

獨立測試　[T2937](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_http_environment.py#L18-L39)、[T2938](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_http_environment.py#L42-L66)、[T2939](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_http_environment.py#L69-L98)

| 原測試組號 | 座標 | 輸入 | 核對結果（含後續證據） |
| --- | --- | --- | --- |
| <a id="t2940-1"></a>T2940-1 | 1,1 | HTTP_PROXY · file | Bot 大小寫均為 `file-value`，SnowLuma 無該鍵。直接啟動時大寫為 `file-value`，未另設小寫。 |
| <a id="t2940-2"></a>T2940-2 | 2,1 | HTTPS_PROXY · file | Bot 大小寫均為 `file-value`，SnowLuma 無該鍵。直接啟動時大寫為 `file-value`，未另設小寫。 |
| <a id="t2940-3"></a>T2940-3 | 3,1 | ALL_PROXY · file | Bot 大小寫均為 `file-value`，SnowLuma 無該鍵。直接啟動時大寫為 `file-value`，未另設小寫。 |
| <a id="t2940-4"></a>T2940-4 | 4,1 | NO_PROXY · file | Bot 大小寫均為 `file-value`，SnowLuma 無該鍵。直接啟動時大寫為 `file-value`，未另設小寫。 |
| <a id="t2940-5"></a>T2940-5 | 1,2 | HTTP_PROXY · shell | Bot 大小寫均為 `shell-value`，SnowLuma 無該鍵。直接啟動時大寫為 `shell-value`，未另設小寫。 |
| <a id="t2940-6"></a>T2940-6 | 2,2 | HTTPS_PROXY · shell | Bot 大小寫均為 `shell-value`，SnowLuma 無該鍵。直接啟動時大寫為 `shell-value`，未另設小寫。 |
| <a id="t2940-7"></a>T2940-7 | 3,2 | ALL_PROXY · shell | Bot 大小寫均為 `shell-value`，SnowLuma 無該鍵。直接啟動時大寫為 `shell-value`，未另設小寫。 |
| <a id="t2940-8"></a>T2940-8 | 4,2 | NO_PROXY · shell | Bot 大小寫均為 `shell-value`，SnowLuma 無該鍵。直接啟動時大寫為 `shell-value`，未另設小寫。 |
| <a id="t2940-9"></a>T2940-9 | 1,3 | HTTP_PROXY · mixed | Bot 大小寫均為 `file-lower`，SnowLuma 無該鍵。直接啟動時大寫為 `shell-upper`，未另設小寫。 |
| <a id="t2940-10"></a>T2940-10 | 2,3 | HTTPS_PROXY · mixed | Bot 大小寫均為 `file-lower`，SnowLuma 無該鍵。直接啟動時大寫為 `shell-upper`，未另設小寫。 |
| <a id="t2940-11"></a>T2940-11 | 3,3 | ALL_PROXY · mixed | Bot 大小寫均為 `file-lower`，SnowLuma 無該鍵。直接啟動時大寫為 `shell-upper`，未另設小寫。 |
| <a id="t2940-12"></a>T2940-12 | 4,3 | NO_PROXY · mixed | Bot 大小寫均為 `file-lower`，SnowLuma 無該鍵。直接啟動時大寫為 `shell-upper`，未另設小寫。 |
| <a id="t2940-13"></a>T2940-13 | 1,4 | HTTP_PROXY · empty | Bot 大小寫均為空字串，SnowLuma 無該鍵。直接啟動時大寫為空字串，未另設小寫。 |
| <a id="t2940-14"></a>T2940-14 | 2,4 | HTTPS_PROXY · empty | Bot 大小寫均為空字串，SnowLuma 無該鍵。直接啟動時大寫為空字串，未另設小寫。 |
| <a id="t2940-15"></a>T2940-15 | 3,4 | ALL_PROXY · empty | Bot 大小寫均為空字串，SnowLuma 無該鍵。直接啟動時大寫為空字串，未另設小寫。 |
| <a id="t2940-16"></a>T2940-16 | 4,4 | NO_PROXY · empty | Bot 大小寫均為空字串，SnowLuma 無該鍵。直接啟動時大寫為空字串，未另設小寫。 |

<a id="t3794"></a>

## [T3794](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_release_platforms.py#L106-L152)　PowerShell 既有部署升級

[EXT-040](../擴展倉庫-提交級任務書-main.md#ext-040) · [E44](../跨倉驗收與功能反查-main.md#e44) · [回原測試](runtime-397.md#t3794)

_deployment、_bundle → PowerShell 上游 harness → install.ps1 → docker info → 依 Linux 宿主選平台 → 升級包與既有設定合併 → 拉 Bot、查六卷、拉環境映像 → platforms-migrate → compose up → /livez → environment-check → _assert_upgrade。PowerShell 真執行，Docker 為上游測試函式。T1317 另驗 ASGI 回應，T3020、T3021 另驗 Unix socket。未連正式 Docker Engine。

四組皆為既有部署、指定 desktop、首次探測成功。另按腳本補入記憶體分檔、runsc 選擇、重試耗盡與首次配對復原條件。這些分支只核原始碼，未算入四組成功結果。受控雙映像使用上游測試版號，不能作為實際部署版本。

來源　[test_release_platforms.py L21-L104](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_release_platforms.py#L21-L104)、[test_release_platforms.py L106-L152](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_release_platforms.py#L106-L152)、[install.ps1 L25-L41](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/install.ps1#L25-L41)、[install.ps1 L115-L125](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/install.ps1#L115-L125)、[install.ps1 L155-L244](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/install.ps1#L155-L244)、[command.py L155-L207](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/deployment_setup/command.py#L155-L207)、[main.py L36-L48](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/main.py#L36-L48)、[deployment_check.py L27-L70](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/sandbox/deployment_check.py#L27-L70)

獨立測試　[T2544](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_deployment_setup.py#L243-L275)、[T2569](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_deployment_setup.py#L851-L883)、[T1317](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_participation_latency_health_runtime.py#L482-L569)、[T3020](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_manager_deployment.py#L15-L26)、[T3021](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_manager_deployment.py#L29-L51)

| 原測試組號 | 座標 | 輸入 | 核對結果（含後續證據） |
| --- | --- | --- | --- |
| <a id="t3794-1"></a>T3794-1 | 1 | amd64 → linux/amd64 | 退出 0。兩次 pull 同平台。保留 .env 和覆蓋檔，先遷移、再啟動與雙重探測，沒有重新配對。 |
| <a id="t3794-2"></a>T3794-2 | 2 | x86_64 → linux/amd64 | 退出 0。兩次 pull 同平台。保留 .env 和覆蓋檔，先遷移、再啟動與雙重探測，沒有重新配對。 |
| <a id="t3794-3"></a>T3794-3 | 3 | arm64 → linux/arm64 | 退出 0。兩次 pull 同平台。保留 .env 和覆蓋檔，先遷移、再啟動與雙重探測，沒有重新配對。 |
| <a id="t3794-4"></a>T3794-4 | 4 | aarch64 → linux/arm64 | 退出 0。兩次 pull 同平台。保留 .env 和覆蓋檔，先遷移、再啟動與雙重探測，沒有重新配對。 |

<a id="t3799"></a>

## [T3799](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_release_platforms.py#L494-L505)　非互動安裝拒絕

[EXT-040](../擴展倉庫-提交級任務書-main.md#ext-040) · [E44](../跨倉驗收與功能反查-main.md#e44) · [回原測試](runtime-397.md#t3799)

stdin 接 DEVNULL → sh install.sh --dir → 解析與校驗 → 互動檢查 → fail → exit 1。核實目標目錄未建立。此例到拒絕即為完整預期路徑。

來源　[test_release_platforms.py L494-L505](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_release_platforms.py#L494-L505)、[install.sh L40-L77](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/install.sh#L40-L77)

| 原測試組號 | 座標 | 輸入 | 核對結果（含後續證據） |
| --- | --- | --- | --- |
| <a id="t3799-1"></a>T3799-1 | – | 未確認、無終端 | 退出 1，提示 --yes。沒有建立目錄，未呼叫 Docker。 |

<a id="t3802"></a>

## [T3802](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_release_platforms.py#L603-L613)　未給映像及空字串

[EXT-040](../擴展倉庫-提交級任務書-main.md#ext-040) · [E44](../跨倉驗收與功能反查-main.md#e44) · [回原測試](runtime-397.md#t3802)

_snowluma_deployment → _run_snowluma → sh deploy/snowluma.sh → 先查引數數量，再視需要查空字串 → usage → exit 2。有效映像、重入和停用由獨立測試承接，拒絕分支不進入 Docker。

來源　[test_release_platforms.py L561-L613](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_release_platforms.py#L561-L613)、[snowluma.sh L1-L42](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/deploy/snowluma.sh#L1-L42)、[command.py L160-L170](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/deployment_setup/command.py#L160-L170)

獨立測試　[T3803](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_release_platforms.py#L616-L652)、[T3804](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_release_platforms.py#L655-L666)、[T1609](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/integration/test_snowluma_lifecycle_e2e.py#L1035-L1222)

| 原測試組號 | 座標 | 輸入 | 核對結果（含後續證據） |
| --- | --- | --- | --- |
| <a id="t3802-1"></a>T3802-1 | 1 | 未傳引數 | 退出 2，列出用法，.env 逐位元組相同，Docker 呼叫記錄為空。 |
| <a id="t3802-2"></a>T3802-2 | 2 | 傳入空字串 | 退出 2，列出用法，.env 逐位元組相同，Docker 呼叫記錄為空。 |

<a id="t3818"></a>

## [T3818](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_retired_model_profile_route.py#L40-L44)　兩份模型設定範例

[EXT-049](../擴展倉庫-提交級任務書-main.md#ext-049) · [E44](../跨倉驗收與功能反查-main.md#e44) · [回原測試](runtime-397.md#t3818)

檔案字串檢查後另走 load_model_profile_catalog → parse_model_profile_catalog → normalize_model_profile_document → 建立現行路由。兩個範例各注入三個舊名稱及其備援鏈，驗同名只警告一次、空備援表省略。此步只做離線解析，未呼叫任何供應商。

來源　[model_profiles.example.toml L67-L71](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/config/model_profiles.example.toml#L67-L71)、[model_profiles.providers.example.toml L96-L100](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/config/model_profiles.providers.example.toml#L96-L100)、[profiles.py L231-L305](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/model_runtime/profiles.py#L231-L305)、[profiles.py L311-L357](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/model_runtime/profiles.py#L311-L357)、[models.py L19-L30](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/src/yuki/model_runtime/models.py#L19-L30)

獨立測試　[T3816](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_retired_model_profile_route.py#L19-L25)、[T3817](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_retired_model_profile_route.py#L28-L37)、[T3819](https://github.com/YuanYeYouTao/Yuki/blob/704dd0bb48d25cd2997aa7cb1deb61aa456221d8/tests/unit/test_retired_model_profile_route.py#L47-L59)

| 原測試組號 | 座標 | 輸入 | 核對結果（含後續證據） |
| --- | --- | --- | --- |
| <a id="t3818-1"></a>T3818-1 | – | 基本版與供應商版 | 兩份都載入四項必要路由。加回三個舊名稱後，各警告一次，現行路由保留，空備援表省略。 |

## 安裝後的健康檢查

[EXT-040](../擴展倉庫-提交級任務書-main.md#ext-040) 在 [T3794](#t3794) 等待 /livez，隨後以執行身分檢查環境。公開探針交 [EXT-046](../擴展倉庫-提交級任務書-main.md#ext-046) 與 [E39](../跨倉驗收與功能反查-main.md#e39) 核對。T1317 的 Work、Automation 兩組在本次 38 組關聯測試內，經 ASGI 實際回應。這兩組會暫停歷史查詢，驗 /healthz 不必等待、/livez 仍回 200。安裝器呼叫 Docker 的記錄與這兩個獨立請求分開保存。

同時查閱相鄰測試的原始碼，將 T1313、T1314、T1315、T4668 的公開探針或授權詳情歸入 E39。T1318 的授權管理狀態由 [EXT-080](../擴展倉庫-提交級任務書-main.md#ext-080) 在 [E80](../跨倉驗收與功能反查-main.md#e80) 對照語義接話控制器。這五個定義只更正歸屬，未納入本次通過數。

## 參數座標勘誤

雙層參數化時，這次 pytest 收集結果在兩個欄位都填入展開後的序號。原始 `indices` 照存。現在用原始碼裝飾器的參數次序與實際 nodeid 摘要逐筆核對 `coordinate`。座標從 1 起算，第 1 軸先變動。共更正四份雙軸對照，涵蓋 44 筆，其中 40 筆顯示值改變。

| 編號 | 依原始碼由上而下 | 展開 |
| --- | --- | --- |
| [T2003](runtime-397.md#t2003) | ending、restart | 8 × 2 |
| [T2940](#t2940) | name、source | 4 × 4 |
| [T3801](runtime-397.md#t3801) | platform、mismatch | 2 × 4 |
| [T4051](runtime-397.md#t4051) | replace_original、cache_ready | 2 × 2 |
