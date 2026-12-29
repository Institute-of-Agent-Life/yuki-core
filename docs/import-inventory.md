# v4 owner 快照盤點

`python baseline/inventory.py --snapshot <唯讀快照> --out <快照外的新檔案>`
從 `snapshot.json` 選指定來源。實例清單和報表由原 owner 在授權本地保存。
`fixtures/v4-0156/create.py` 可建立完整的合成輸入。

先由各 owner 停寫並記下同一 barrier 和隱私水位，或用 SQLite backup
在相關 owner 的凍結窗取一致副本。每個 DB 宣告主檔與已取 WAL 的
SHA-256，沒有 WAL 時明寫 null。盤點器把相符的主檔及 WAL 複製到獨立暫存目錄，
僅在副本開 SQLite。遺漏一份已宣告的 WAL 會退出失敗。

報表列出原表筆數、主鍵集合摘要、外鍵異常、不可讀索引、缺失物件、
原作用域及水位。每一列的 target 為 null，effect_delta 為零。
主庫 revision 取自 alembic_version；Connector 版本取自 dist-info METADATA；
映像 manifest 另與部署摘要核對。README、CHANGELOG 的文字只記入 documents。

參與庫、插件庫、Connector journal 和 workspace manifest 各自保留 owner。
Manager HOME、媒體、原生 protocol 及工具物件由宣告的去識別子目錄盤點。
憑據只接受 namespace 名稱。檔案根只可指向已去識別且不含祕密的 owner 資料。
原 Work 的原鍵及資料仍留在來源快照。真部署尚待授權快照，合成盤點不授予切換資格。

## 0187 停寫副本的歷史移交

在隔離環境先由原 owner 完成 checkpoint，將 SQLite 主檔、SHA-256 與隱私水位一起交接。
先核對已遺忘的人物清冊。每個人物各傳一次 `--forgotten`，傳入原 canonical person ID。
例如合成副本可使用以下命令。

```sh
yuki-core --data "$DEST" import-history --snapshot "$SNAPSHOT" --sha256 "$SHA256" --watermark 7 --forgotten erased
```

命令取得目的端寫鎖，拒絕尚有 WAL、SHM 或 rollback journal 的副本。它在目的端的
`handoff.sqlite` 保存受限歷史與對賬狀態，按原表、命名空間、原鍵定位，回條只列筆數與摘要。
相同水位下的不同副本會遭拒。較高水位可原子替換歷史，重導保留既有遮蔽清單。
來源先後兩次摘要不符、缺主要身分欄或帳號無對照時，整次匯入失敗。
原系統發生新遺忘時應先停用歷史副本讀取，重導完整遮蔽清單後再行核對。

`history` 的 `disposition` 記錄歸屬和續接限制。缺作者、證據或序號不可信的資料會隔離。
插件舊批准不會寫入授權表。Work 的已送、未知與已付結果保留查證索引，
需要原回條和相容 reader 才能另行處置。這一步不啟動模型、插件或排程，
也不授予正式切換資格。0187 之前的副本仍需具備可核對的身分欄位。
