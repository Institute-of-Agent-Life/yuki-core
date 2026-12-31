# CORE-032：原 Work 的終端 run 授權

EXT-020 的 Manager 以 request_id 接納命令，回傳自己的 run_id。原版從工具呼叫的來源注入 YUKI_WORK_ID。擴展擁有 Manager、execd、PTY 及 stdout；核心只認原呼叫、Work、執行與安裝的對應。

正常：管理者為終端安裝授予 terminal.work 及 tool.call。Main 已接受 Work，然後明選 terminal_exec。寫入操作時，核心將 Host handle 固定至該次執行的 work_runs、原安裝部署與版本。插件只持該 handle 調 terminal.scope，從宿主取得 Work 和 request_id，才向 Manager 發起請求。收到實際 run_id 後，以 terminal.bind 提交該請求回條；同鍵同 run 冪等。terminal_read/control 從自己的新呼叫取得 scope，只有該 Work 原安裝已綁定的 run 能通過。原安裝的後續執行若仍在同一 Work，可續讀；取消一次觀察不會取消 Manager 的 run。

故障：無關工具、偽造 Work 或裝置、跨 Work／安裝猜 run、來源被忘記、Work 已換、部署更換或權限已撤，均不得取得調用權。已派發而失去連線的 exec 保留 unknown；同一部署重啟後原 handle 只提供 reconcile（以原 request_id 查回），絕不重新授權實體啟動。只在原註冊上記下回條，不用它把 unknown 自動變成 confirmed。

## 沒有 Work 的普通輪次

沒有 Work 的命令綁定原執行、發起人、會話條目與來源。terminal.scope 此時回傳的 work_id 等於 execution，插件據此不向 Manager 傳 YUKI_WORK_ID。同一人的後續輪次或 Work 可以讀取和控制這個 run；別人得到 `run_not_found`，請求不會到 Manager。後續輪次讀取後會依賴原訊息，原訊息被忘記時一併失效。兩個不同 Work 之間仍不能互讀對方的 run。

## 結束與 on_finish

Host 每 2 秒讀一次 Manager 的完成記錄，先寫入資料庫再 ack，重啟後接著讀。沒有設定 `YUKI_ENV_MANAGER_SOCKET` 或 `SANDBOX_SOCKET` 時不讀，Work 也不等命令退出。

- `wait`（普通命令默認）：Work 已接受的完成要等命令退出才提交，不再請求模型。
- `keep`（tty 默認）：Work 照常完成，命令繼續運行。
- `close`：Work 完成後由 Host 關閉命令。沒有 Work 時拒絕，錯誤為 `close_on_finish_requires_work`。

Work 被取消或失敗時，Host 取消它的命令。取消沒有 Work 的輪次不影響已啟動的命令。沒有 Work 的命令退出時不喚醒任何輪次。

## 本人密鑰

帶 `secrets` 的命令由 Host 直接送到 Manager 的 `terminal_exec_private`，值不經過插件，也不寫入 host_calls、日誌或模型請求。只有本人自己寫的訊息，或本人的定時任務，可以使用本人的密鑰；插件、委派、子任務和觀察任務都不行。輸出由 Manager 遮蓋。

## 忘記

忘記訊息或人時，Host 清除 run、退出結果與密鑰檔裡屬於該人的條目。Manager 的 job 與日誌、共用環境裡的檔案和仍在運行的程序都保留，與原版相同。
