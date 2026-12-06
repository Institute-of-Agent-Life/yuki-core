# Yuki Rust 重写交接记录

核对日期为 2026-11-08，America/Los_Angeles。GitHub 状态、两仓工作树、测试日志及磁盘空间均在本轮重新读取。本文件是本地交接快照。

**正式验收完成数为核心 51／58，扩展 12／68。** 核心剩 7 张，扩展剩 56 张，其中已有多张完成部分实现和重放。核心 CI 当前注册 52 项检查，逐卡正式验收按任务书证据单独统计。当前优先事项是修好核心 #118 的 Windows 验证，再交付新候选给飞书消费者。

**#118 已推送，尚未合并。** 已提交版本的 Mac、Linux 完整 CI 通过，Windows debug 密集提及场景失败。后续本地补修已使 Windows 的密集提及原案例通过，但最后的遗忘场景在重新启动后的入站命令阶段失败。该补修仍未提交，Windows 整轮验收尚未通过。

**仓库和分支位置如下。** 根工作目录与实际开发 worktree 分开使用，接续修改应进入对应 worktree。

| 用途 | 完整工作目录 | 分支与当前 HEAD | 当前状态 |
|---|---|---|---|
| 核心根目录 | `/Volumes/huawei/項目實戰/yuki-core` | `codex/native-search-handoff-progress`，`952bbffec22811db1e4084427b44dcdeeb121c3a` | 原跟踪内容干净，本轮新增此交接文件 |
| 核心 #118 补修 | `/Volumes/huawei/項目實戰/yuki-core/.cache/worktrees/mention-paging` | `codex/core-025-mention-paging`，`8a849d306d87e44525ee9e53be3afbdae21f2fe8` | 5 个文件有未提交补修 |
| 核心 1.1 选面准备 | `/Volumes/huawei/項目實戰/yuki-core/.cache/worktrees/native-gateway-surface` | `codex/core-053-native-gateway`，`77cec16d84817864567e687a208b13ffa600b5bd` | `tests/peers/base/joint.py` 有未提交修改 |
| 扩展根目录 | `/Volumes/huawei/項目實戰/yuki-extensions` | `codex/ext-023-codemode`，`5ea1d55fc99590f8b54883885948d0d813e83518` | 保留用户的 4 个 Codemode 未跟踪源文件 |
| 飞书 alpha.8 开发 | `/Volumes/huawei/項目實戰/yuki-extensions/.ci-transfer/work-feishu-mentions` | `codex/ext-006-native-mentions`，`b106b7a58a5834810c5c0ad3a4eb02f17f5f2181` | 实现、依赖锁、测试和证据尚未提交 |

核心远端 main 为 `77cec16d84817864567e687a208b13ffa600b5bd`，扩展远端 main 为 `b106b7a58a5834810c5c0ad3a4eb02f17f5f2181`。核心开放 PR 为 [#118](https://github.com/Institute-of-Agent-Life/yuki-core/pull/118)，扩展当前没有开放 PR。扩展根目录的用户文件为 `plugins/codemode/src/catalog.rs`、`compose.rs`、`main.rs`、`rpc.rs`，请保留。

**最近已完成的工作。** 核心 #117 已合并，加入原 account 提及、原来源授权及 `gateway.read_mentions` 分页，SDK 为 Rust `1.0.0-alpha.21`／Python `1.0.0a21`，数据库 reader 为 56。三端各完成 52 项注册检查和 42 项原生选面断言。完整回条在 [#117 本地矩阵回条](/Volumes/huawei/項目實戰/yuki-core/artifacts/ci/local-pr/117/receipt.json)，SHA-256 为 `8fa065a48d37b238b5bc5f08fcaf17cf7be6a0e24f890cc7f7f90b71cfa0bacc`。

飞书已合并的子项包括原文字、引用、撤回、原附件上载、话题定位、跨版回读和 owner-disposition。附件子项的三端各 32 个上载案例、30 个文字／撤回案例及回读已通过。owner-disposition 使用固定旧版 oracle 的 55 个案例，并保留原 SQLite 和两笔原回执。完整 EXT-006 仍在进行，结构化提及的三端复验及公开合同验收待完成。

当前正式 GitHub Release 为核心 `plugin-base-v1.0.0` 和扩展 `plugin/telegram/v0.1.0`，核心另有握手预发布 `handshake-preview-dd694a0db605`。用户指定的 EXT-029 已走模型原生 `web_search`，Tavily 插件已退出当前任务范围。

**#118 的已提交版本与本地补修需要分别接续。** 已提交 `8a849d306d87e44525ee9e53be3afbdae21f2fe8` 通过 SQLite JSONB 减少整份註记解析，并复用当前 Session 已接纳的原摘要。原呼叫期限为 12 秒，每页上限为 12,288 bytes。

该版本受测合并树为 `be16233f14c9263a80c68745f5ba7ad1bf66758a`，来源树 SHA-256 为 `e8754507a6d1a622ce9ce49fb4f8547ff354f2387c333b9b072a1359c007802a`。

| 已提交版本完整 CI | 已观察结果 |
|---|---|
| macOS | 52／52 注册检查及原生选面验证通过 |
| Linux | 52／52 注册检查及原生选面验证通过 |
| HJW Windows | CORE-032 的 `mention-dense original result` 失败，后续 11 项尚未执行完毕 |

原始目录为 [#118 首轮完整矩阵](/Volumes/huawei/項目實戰/yuki-core/artifacts/ci/local-pr/118/118-be16233f14c9-ad62be)。GitHub `local-ci/windows` 已标记 failure，#118 保持 OPEN。

本地补修把相异的 account／native／assignment／source 在接纳时写入原 `host_calls.args` 的私有 `_mention_identities` 字段，沿原事务与擦除逻辑处理。每页仍检查当前授权，旧数据缺少该字段时从原註记推导。新增回归覆盖身份去重、旧数据读取相同原页及外部摘要注入拒绝。

5 个未提交文件位于核心 #118 worktree 内，分别为 `src/host/gateway_mentions.rs`、`src/host/gateway_text.rs`、`src/social/native_content.rs`、`tests/harness/gateway_mentions.py` 和 `docs/mention-paging-sequences.md`。本地 `git diff --check` 已通过。

| 本地补修预验 | 已观察结果与原件 |
|---|---|
| Mac debug | 13 个情境、172 个断言通过，见 [preflight-10](/Volumes/huawei/項目實戰/yuki-core/.cache/worktrees/mention-paging/artifacts/CORE-032/mention-paging-preflight-10) |
| Mac release | 13 个情境、172 个断言通过，格式、Clippy、原 JSON bytes 单测通过，见 [preflight-11](/Volumes/huawei/項目實戰/yuki-core/.cache/worktrees/mention-paging/artifacts/CORE-032/mention-paging-preflight-11) |
| Windows debug | 165 个已记录断言通过，密集提及的 9 个物理分段全部 confirmed；在最后 `mention-erased` 情境的入站探针等待处失败，整轮 FAIL |
| Windows 最新原件 | [windows-result-04.zip](/Volumes/huawei/項目實戰/yuki-core/.cache/mention-paging/windows-result-04.zip)，SHA-256 `54f9eb7f76c74a5106eff4b57c05191876c08ae8c9f2fbd9cb45da9c21d747b4` |

Windows 最新失败发生在 `gateway_mentions.py` 的 `incoming()` → `probe()`，等待 `probed.json` 超时。日志最后出现 `held / runner_failed`。原 wire 显示新插件已完成 initialize，随后未观察到该入站探针请求。具体原因待查。现场目录为 `D:/yuki-core-validation-20261104/MENTION-PAGING-PREFLIGHT-04/artifacts/preflight/core/work`，当前 mode 为 `mention-erased`。核心预验失败后，脚本安排的三次真飞书消费者重放尚未执行。

该 Windows 快照的基准 commit 为 `8a849d306d87e44525ee9e53be3afbdae21f2fe8`，dirty=true，来源树 SHA-256 为 `3458c73e9bcba384ef1b12a657613fe53b669faec2a62270dac75a7abe196a17`。完整来源绑定在 [source-04.json](/Volumes/huawei/項目實戰/yuki-core/.cache/mention-paging/source-04.json)。Mac 后续对 SQL 排版和单测作过小幅修改，正式提交后必须重新建立一致的三端受测快照。

先前 `windows-result-03.zip` 曾以早一版补丁通过 release 核心回归和飞书／Lark／飞书三次原插件重放，每次 11,000 个提及、323 页註记。它属于早一版源码，接续以最新补修的完整验证结果为准。相关诊断和运行脚本集中在 [mention-paging 工作目录](/Volumes/huawei/項目實戰/yuki-core/.cache/mention-paging)。

**飞书 alpha.8 的交接状态。** 实现已包含结构化提及、完整 UTF-8 范围、原 account／app／namespace 绑定、文字→提及顺序分读、原段边界、原摘要校验、遗忘取消与晚到页隔离。固定旧版原生内容 oracle 已对拍。

首轮三端使用核心 #117 候选与扩展来源快照 `a173898f757e1e3ecd337d77ecc6cccba942fb1d7275c910b1c139848d000bd4`。Mac、Linux 完整 gate 通过。Windows 在 30 个文字和 32 个上载案例之后，结构化提及的长文分段案例逾时。保留证据及脚本位于 [飞书 mentions gate](/Volumes/huawei/項目實戰/yuki-extensions/.ci-transfer/local-gate/feishu-mentions)。完整 EXT-006 继续标记 `NATIVE_IMPLEMENTATION_VERIFIED_PUBLIC_CONTRACT_PENDING`，正式完成数维持 12／68。

核心 #118 合并后，需更新该目录中的 `pin_mentions.py`、`prepare_mentions.py`、`run_mentions.py`、`collect_mentions.py`、`merge_mentions.py`，使其消费新核心 PR 的三个原候选。采用新的 attempt 编号，保存现有 `mentions-01` 失败记录。新 gate 覆盖每端 30 个文字、32 个上载、22 个提及、3 个话题，以及 reader、media／forget 和 owner-disposition 验证。通过后在扩展仓提交、推送并合并。

**目前可定位的开发候选。** 核心 #117 的三端候选为未发布开发包，来源 `39e71aadf9f3535ed700bd8c88e3b5d6de7fa8cd`，reader 56、SDK alpha.21。完整可读路径、签名与版本绑定位于 [候选索引](/Volumes/huawei/項目實戰/yuki-core/artifacts/CORE-039/pr117-native-mentions/verified-candidates.json)。Windows 密集提及问题由本次补修接续处理。

| 平台 | 原 ZIP SHA-256 |
|---|---|
| windows/x86_64 | `58608a39abc46ab31c8db6193681d197145df27f10dd2dd2fd879b28de3e0875` |
| linux/arm64 | `c3ddf2c1515773063b3d5bf43407ef507c474a65704eddb799061d578343a2f8` |
| darwin/arm64 | `518f9823543be9676dc5ae71e0f1474fec91088e698f9890d8d47cdb09219b37` |

#118 尚无已完成三端验证的可交付新候选。

**公开合同 1.1 的准备状态。** 工作目录为 [native-gateway-surface](/Volumes/huawei/項目實戰/yuki-core/.cache/worktrees/native-gateway-surface)，运行原件为 [native-gateway-release-01](/Volumes/huawei/項目實戰/yuki-core/.cache/native-gateway-release-01)。计划新增 `gateway.media`、`gateway.recall`、`gateway.prepare_part`、`gateway.read_text`、`gateway.read_mentions`、`media.open`、`forget.request`，以及 `gateway.inbound.topic_root`。计划由原已发布 1.0 表面增量生成。

三端选面 Host 和两套 SDK 1.1.0 已完成本地构建，但来源仍为有密集分页问题的 `77cec16d84817864567e687a208b13ffa600b5bd`，应在修正后重建。当前均未发布。`joint.py` 的未提交修改用于让旧 Telegram／web-fetch 消费者在扩充的 Host 表面核验原行为。原已发布 1.0 包的 Mac 七种情境全部通过，见 [原 1.0 消费者回归](/Volumes/huawei/項目實戰/yuki-core/.cache/native-gateway-release-01/original-1.0-macos-regression-03/regression.json)，SHA-256 `a8d1b7dad0fd4a29a5c5ae1be1309233bddfea7d382ff2432de15899cea0b077`。

后续仍需固定来源的三端 Host、两套 SDK、旧消费者三端相容重放，以及飞书对每个新增方法和字段的真实 wire 见证。现有部分 media／forget 检查使用模拟 Host，稳定选面资格还需补真实 Host 证据。新的正式 Release 在版本、附件和验收准备齐全后单独请求发布授权。

**任务书剩余核心链路如下。**

| 任务 | 接续条件 |
|---|---|
| CORE-040 | 补齐同一安装的设备／工作区、普通事件与 Work 终端、external_agent、读网页和模型原生搜索能力及授权回执，再做可比的 A／B／C 重放 |
| CORE-041 → 042 → 054 | 在 CORE-040 的可比安装与映射证据满足后继续迁移和最终验收 |
| CORE-043 | 消费 EXT-041 的 `extension-import-diff.json` 和相关实物证据 |
| CORE-046 → 047 | 消费 EXT-044 的 `desktop-package-matrix.json`、EXT-045 的 `install-restore-matrix.json`、EXT-042 的实物逐字稿，再继续分发及验收 |

核心已验范围为 CORE-001–039、044–045、048–053、055–058。扩展 12／68 包含按用户指定模型原生范围验收的 EXT-029。扩展工作台上的部分实现应继续按当前前置逐张补验，较早 readiness 中的细项分级已有后续实现，需结合最新原件核对。

任务依据在 [核心提交卡](/Volumes/huawei/項目實戰/yuki-core/.cache/worktrees/mention-paging/docs/taskbook/v3.2/核心倉庫-提交級任務書.md)、[跨仓依赖与验收矩阵](/Volumes/huawei/項目實戰/yuki-core/.cache/worktrees/mention-paging/docs/taskbook/v3.2/跨倉庫依賴與驗收矩陣.md) 和两仓既有 implementation-progress。沿用已完成的文档核对，从实际前置选择下一张卡。

**清理和运行环境已核对。** Mac 内置盘当前约 38 GiB 可用，外置 `/Volumes/huawei` 约 768 GiB；HJW C 盘约 12.7 GiB、D 盘约 95.7 GiB。先前已清理闲置 Docker build layers、合成 benchmark 数据库、Windows 同雜湊重复测试 ZIP 和旧编译 target，后续插件 gate 也清理了自建编译目录。来源、候选原包、验收记录和 QQ 已保留。

主清理回条为 [cleanup-index.json](/Volumes/huawei/項目實戰/yuki-core/artifacts/ci/cleanup-20261107/cleanup-index.json)，SHA-256 `552dde586f7994e795d600ed4474a80e302e8ffb18ad16e09a962e72bc498457`。该回条中的可用空间是当时快照，当前空间见上一段。交接时 Mac／HJW 未观察到 cargo、rustc、yuki-core、yuki-feishu 验证进程，Docker 没有运行中的测试容器。

| 环境 | 接续入口及要保留的内容 |
|---|---|
| Mac | Cargo 在 `/Users/huangjiawei/.cargo/bin`；依赖缓存 `/Volumes/huawei/項目實戰/yuki-core/.cache/cargo`；共享编译目录 `/Volumes/huawei/項目實戰/yuki-core/.cache/active-native-ci/macos/target`；互斥锁 `/Volumes/huawei/項目實戰/yuki-core/.cache/local-ci-macos.lock` |
| Linux | Docker context `desktop-linux`；共享 volume `yuki-core-039-native-validation-20261104`；核心镜像 `sha256:3668e80e411d173fd09120481df76baa4c50e2c2e3620f192cffdc49a0623e96` |
| Windows | SSH 别名 `hjw`；工具配置 `C:/Users/Hilbert/yuki-core-tooling/environment.json`；工作区 `D:/yuki-core-validation-20261104`；共享 target 为 `D:/yuki-core-validation-20261104/codex-native-cargo-cache-01/target`，同时使用本地 Windows 锁与远端 `exclusive.lock` |
| 飞书 Windows fixture | 选择 `C:/Program Files/Git/mingw64/bin/curl.exe`；依赖 wheels 位于 `D:/yuki-extension-tests/feishu-mentions-20261107-01/mentions-01/wheels` |

`.cache/worktrees` 和扩展 `.ci-transfer/work-feishu-mentions` 存有本轮实际源码与未提交工作，清理时须保留。共享编译目录需核对整条验证生命周期和锁后处理。Git 在外置卷会输出 `non-monotonic index .../._pack-*.idx`，目前仅从日志中过滤该已知噪声，未删除 `.git` 内容。

**接手后的执行顺序。**

1. 进入核心 #118 worktree，核对 5 个未提交文件及 Windows `MENTION-PAGING-PREFLIGHT-04` 现场。先诊断最后 `mention-erased` 场景为何完成 initialize 后未消费入站 probe，保留这次失败原件。
2. 用新的 attempt 目录重跑受影响预验。验证通过后，更新具名证据和进度，形成单独补修 commit 并推到同一 #118。当前 12 秒期限和原故障用例继续作为验收边界。
3. 对最新已推送 HEAD 执行完整本地三端矩阵及原生打包。现有 dispatcher 为 `/Volumes/huawei/項目實戰/yuki-core/.cache/local-ci-dispatch-package-surface.py`，从核心根目录调用，参数依次为 `118`、最新 HEAD、`--handoff mention-paging --merge`。它验证 GitHub 当前合并树及三端回条，通过后写状态、普通合并并产出候选。先前 source 的通过记录只用于它所绑定的源码。
4. 用新候选索引更新飞书 pin，运行新的完整三端 gate，通过后把 alpha.8 子项提交到扩展仓并合并。
5. 在已修正核心上重建稳定 1.1 选面，完成真实新旧消费者与两套 SDK 见证。准备完整发布附件后申请该版本 Release 授权。
6. 按真实前置推进 CORE-040 和扩展 Work／终端、迁移、桌面安装链路，每张完成卡独立提交、推送，三端通过后合并。

用户已授权两仓本地实现、每张完成卡推送，以及本地 Mac／Linux／Windows CI 通过后合并 main。云端自动 CI 已收敛为本地流程。新发布、部署和付费操作依具体授权处理；此前握手、核心 1.0 和 Telegram 0.1.0 的发布授权已分别执行。

旧仓 `/Volumes/huawei/項目實戰/Yuki` 保持只读，固定行为基线为 `329ca7c487414d2f54ddd98ff4727446ed2446cd`。隔离 oracle 位于 `/Users/huangjiawei/.cache/yuki-core/329ca7c487414d2f54ddd98ff4727446ed2446cd`。原任务书 ZIP SHA-256 为 `79dfd2ba5a8b96f22dea4c5f72a94ca761b15f2e354e33b36c7ecdbedc3ec3ee`，K05 的逻辑请求原子预留、物理 attempt 分别记账、重试不重扣原预留补正已在工作副本落实，原 ZIP 保留。

最近这批验证的模型与平台端点使用回环，付费调用为零。QQ 环境保留在 HJW，当前飞书重放没有建立真实 QQ 端到端验收结论。
