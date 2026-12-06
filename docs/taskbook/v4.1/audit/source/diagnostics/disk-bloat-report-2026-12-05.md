# 本地磁碟與編譯產物膨脹實測診斷報告（2026-12-05）

本報告為 `yuki-core` 與 `yuki-extensions` 本地工作目錄的實際磁碟佔用測量結果，供 GPT Pro 制定 **`K16`（所有任務編譯產物嚴格控制在 ~3 GB 左右）** 與 Phase 0 清理／重構任務卡作為一手數據依據。

---

## 一、總體佔用快照（合計 ~287 GB）

| 倉庫／位置 | 總佔用 | 主要構成 |
|---|---:|---|
| `/Volumes/huawei/項目實戰/yuki-core` | **~188 GB** | `artifacts/` **124 GB**＋`.cache/` **64 GB** |
| `/Volumes/huawei/項目實戰/yuki-extensions` | **~99 GB** | `.ci-transfer/` **97 GB**＋`artifacts/` 121 MB＋源碼 < 100 MB |
| **兩倉合計** | **~287 GB** | 目標上限：**~3.0 GiB（約壓縮 95 倍）** |

---

## 二、`yuki-core` 細項實測（188 GB）

### 1. `artifacts/`（124 GB）
- `artifacts/ci/local-pr/`：**88 GB**（幾乎每個 PR 均保留 1.2–2.9 GB 的三端完整驗證副本）
  - 單一 PR 示例：
    - `artifacts/ci/local-pr/130`：2.9 GB
    - `artifacts/ci/local-pr/118`：2.8 GB
    - `artifacts/ci/local-pr/127`：2.5 GB
    - `artifacts/ci/local-pr/156`：1.2 GB（`windows/` 425 MB ＋ `macos/` 420 MB ＋ `linux/` 419 MB）
  - 單一 PR（#156）內部最大檔案：
    - 未 strip 原生執行檔 ×3：`yuki-core.exe`（40 MB）、Linux `yuki-core`（36 MB）、macOS `yuki-core`（32 MB）
    - 候選簽署壓縮包 ×3：各 14–15 MB（共 ~43 MB）
    - 巨大重複原始 wire dump：`mention-dense-observed.json` ×6（每份 5.8–6.0 MB，共 ~35 MB）
    - 52 張卡每卡各存一份 `CORE-NNN/`（單卡 7–29 MB，三端合計數百 MB）
- `artifacts/CORE-*`（按卡歷史 attempt 累計）：**~36 GB**
  - `CORE-053` 5.1 GB、`CORE-038` 2.2 GB、`CORE-026` 2.2 GB、`CORE-050` 2.1 GB、`CORE-033` 1.9 GB、`CORE-037` 1.8 GB、`CORE-035` 1.8 GB、`CORE-013` 1.7 GB、`CORE-039` 1.4 GB、`CORE-044` 1.0 GB 等。
  - 內含大量歷史預覽壓縮包（每份 69–86 MB）與 65 MB 單檔 `yuki-core` 執行檔。

### 2. `.cache/`（64 GB）
- `.cache/worktrees/`：**35 GB**（超過 60 個未回收的歷史 git worktree）
- `.cache/local-ci-checkouts/`：**8.9 GB**
- `.cache/pstack-yuki-20261112/`：**4.6 GB**
- 各歷史預驗目錄（`.cache/core040-*`, `.cache/core026-*`, `.cache/telegram-*`, `.cache/mention-paging` 等，每個 200–563 MB，數十份累計 > 10 GB）
- `.cache/cargo/`：281 MB（下載的 crate 原始快取本身其實很小！）

### 3. 編譯器 `target/` 膨脹紀錄（引自 `implementation-progress.md` 既有清理紀錄）
- 先前五個閒置 `incremental/` 目錄即佔 **17.61 GiB**；
- 單一 `#99` 專用編譯中間檔在 Mac 佔 **8.32 GiB**、Windows 佔 **1.75 GiB**；
- 單一原話題預驗快取佔 **6.89 GB**；受限 Host 預驗快取佔 **4.49 GB**；Linux PR #120 閒置 target 佔 **4.45 GB**。

---

## 三、`yuki-extensions` 細項實測（99 GB）

- `.ci-transfer/`：**97 GB**
  - `.ci-transfer/local-gate`：8.2 GB
  - `.ci-transfer/ext040-published-minors-20261114`：2.8 GB
  - 超過 60 個 `work-*` 按任務複製的工作目錄（如 `work-feishu` 2.0 GB、`work-ext030-native-audio-20261113` 2.0 GB、`work-feishu-rest` 1.4 GB、以及大量各佔 **1.1 GB** 的 `work-ext035-*`、`work-ext028-*`、`work-subscription-*` 等）。
- 源碼本體實際極輕量：`plugins/` 27 MB、`connector/` 15 MB、`tests/` 11 MB、`images/` 11 MB、`compat/` 10 MB。

---

## 四、已正式發布 Release 壓縮包體積對照

| 發布套件 | 單壓縮包大小 | 觀察 |
|---|---:|---|
| `yuki-core` `yuki-plugin-base-1.4.0.zip` | **128.4 MB** | 包含三平台未最佳化／未 strip 二進位與支援檔，有巨大壓縮空間 |
| `yuki-web-fetch` `0.1.0`（各平台 ZIP） | 0.58–0.72 MB | 輕量 Rust 插件，體積極小 |
| `yuki-participation` `0.2.0`（各平台 ZIP） | 0.40–0.52 MB | 輕量 Rust 插件 |
| `yuki-memory-maintenance` `0.1.0`（各平台 ZIP） | 0.79–0.96 MB | 輕量 Rust 插件 |
| `yuki-feishu` `0.1.0`（各平台 ZIP） | 0.86–1.48 MB | 輕量 Rust 插件 |
| `yuki-telegram` `0.1.0`（各平台 ZIP） | 0.48–1.10 MB | 輕量 Rust 插件 |

> **關鍵結論**：最終編譯出的輕量二進位本身並不大（核心經 strip/LTO 後單端預期 ~10–15 MB，單個 Rust 插件僅 0.5–1.5 MB），真正吃掉 **287 GB** 的是：
> 1. 缺乏 `[profile.release]` / `[profile.ci]` 體積與 `debug=0` / `CARGO_INCREMENTAL=0` 控制；
> 2. 單卡重複建置 `clippy` + `test` + `debug` + `release` 四套產物圖；
> 3. 擴展倉 14 個獨立 Rust crate 各自持有獨立 `Cargo.lock` 與 `target/`；
> 4. 無限囤積數十個歷史 git worktree 與 100+ 個歷史 PR 的三端二進位／ZIP／6 MB 原始 wire dump。
>
> 只要實施「核心 Rust＋其餘依功能特性採 Python/TS＋剩餘 Rust 合併單一 Workspace＋單一共享 `CARGO_TARGET_DIR`＋Profile 瘦身＋零囤積 Artifacts／Worktree 政策＋CI 3.0 GiB 自動門禁」，將所有任務的總編譯產物嚴格壓在 **~3 GB（≤ 3.0 GiB）** 完全可行且具工程確定性。
