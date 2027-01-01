# yuki-core

Rust core rewrite, implemented card by card against the fixed Yuki baseline
`329ca7c487414d2f54ddd98ff4727446ed2446cd`.

The Rust executable provides data-directory ownership, additive SQLite migration,
live/ready/health endpoints, and private local operator commands. Rust 1.96.0 is
pinned in `rust-toolchain.toml`; SQLite has foreign keys, WAL and FTS5 enabled.

```text
cargo fetch --locked
cargo build --locked --offline
target/debug/yuki-core --data ./data init --memory-mode lexical-only
target/debug/yuki-core --data ./data run
```

`init` creates a config and copies the baseline persona into the data directory as
an editable `SOUL.md`. Existing files are preserved. An empty SOUL supplies
only the character's name. `run`, `migrate` and `doctor` read the existing configuration.
A configured `[main]` section runs Chat Completions on accepted inputs. For a local
HTTP peer, add these settings to the data directory's `yuki.toml`.

```toml
[main]
endpoint = "http://127.0.0.1:8081/v1/chat/completions"
model = "local-chat"
name = "Yuki"
merge_ms = 450
root_slots = 6
max_input_units = 100000
max_output = 128
```

`root_slots` bounds logical model requests. The shared unit ceiling covers
estimated input plus the maximum output for each reserved request. Main uses the
UTF-8 request length as a conservative input estimate. Recorded provider usage
and unknown charges remain on their physical attempts. A remote profile requires
an explicit HTTP or HTTPS endpoint and `allow_remote = true`. An optional `key_env` names
the environment variable containing its credential.

Set `protocol` to `openai_responses`, `deepseek_responses_legacy`, or
`deepseek_responses` with the corresponding Responses endpoint to replay ordered
items locally. The legacy DeepSeek adapter omits `tool_choice`. The documented
DeepSeek dialect can express a named function. The OpenAI dialect requests encrypted
reasoning with storage disabled. The offline comparison records the native HTTP
bodies in `responses-dialect.json`. The baseline and official references are in
`fixtures/providers/responses/`.

The operator uses a mode-0600 Unix socket or a Windows named pipe whose protected
DACL permits the current OS user and SYSTEM. For example:

```text
target/debug/yuki-core --data ./data operator database-info
target/debug/yuki-core --data ./data operator set-label "local instance"
target/debug/yuki-core --data ./data operator shutdown
```

## Main intake

The [current taskbook](docs/taskbook/main/Yuki-多語言重構總任務書-main.md)
pins upstream main at `704dd0bb48d25cd2997aa7cb1deb61aa456221d8`. Keep the three
implementation baselines separate from the candidate. After fetching the four
repositories, check the pinned objects and record worktree differences from
a checkout containing this taskbook.

```sh
python3.12 -B ci/v4/intake_main.py --workspace /path/to/workspace --out artifacts/ci/main-intake-01
```

## Core CI

From the Mac, run the whole suite in Docker on `ssh win`. This is the sole PR
check for yuki-core. The launcher uses the pinned Python 3.12 and Rust 1.96.0
toolchain on the remote Linux/amd64 engine. It streams a snapshot of Git-tracked
files, checks the file hashes in the container and returns the evidence to a new
directory. The launcher streams the locked Plugin Base 1.4 and plugin archives
from GitHub through memory. The container checks their signatures and hashes
before running the Linux binaries. Stage new source files before a development
run. No local build is needed.

```sh
python3.12 -B ci/win_docker.py --out artifacts/ci/win-01
```

The Yuki Rust refactor has one **60 GB budget** (60,000,000,000 bytes)
across core, extensions, Desktop and their worktrees. It covers retained build
outputs, complete worktrees, exported evidence and the CI image layers.
The launcher reserves an upper bound for unattributed builder cache. It
refuses a second container using the CI images. The 3 GiB scratch filesystem
warns at 2.5 GiB. Sample intervals use the monotonic clock. Shared
layers and hard links count once. Other projects and services are excluded.

The launcher uses the installed image matching the Dockerfile and compatibility
lock, with pulls disabled. It stops if that image is missing because this shared
builder cannot enforce a project quota on a cold pull. Cargo uses rsproxy in
the container. All Rust writes run under the independent 3 GiB K16 slot on
a size-limited tmpfs. Docker releases the slot at exit. Each attempt records
in-flight usage in `rust-usage.json`. The launcher keeps the peak across runs
in `~/.yuki-v41/yuki-rust-usage.jsonl` and never prunes other projects.

For a PR, fetch `refs/pull/NUMBER/merge` and use a clean detached checkout of
that exact commit. From that checkout run the command above, then verify it with

```sh
python3.12 -B ci/local_matrix.py NUMBER --win-docker artifacts/ci/win-01 --out artifacts/ci/receipt-01.json
```

The gate checks the SSH Docker receipt, K16 stage, source, every registered
card, assertion and artifact against the current merge. A change to the base or
head requires a fresh run. Verification alone does not post anything. When
authorized, `--publish` posts just `local-ci/win-docker` and `--merge` also merges
a verified main PR. Native checks and hosted candidate builds remain optional.

Run extension and Desktop checks through the same guarded win Docker slot.
Retain each attempt in a new directory, including unsuccessful attempts.
See [evidence](docs/evidence.md) and the [acceptance index](docs/taskbook/main/audit/README.md).

## Private operator

The private operator can create accountless persons, merge them, and manage
their current enablement and administrative grants. For example,
`yuki-core --data ./data operator person get <original-uuid>` shows the original
ID, current root and family. Device origins remain bound to the original ID.
Schema 2 adds `persons` and `device_origins` to a schema 1 database through the
numbered migration. Reader version 2 understands both tables.

Schema 3 records account assignments in their original platform and tenant/app
namespace. The `operator account` commands open, pause, transfer and resolve
stages. Their integer timestamps are UTC milliseconds. A proven occurrence
time selects a half-open ownership interval. Ambiguous undated input returns
only the account. `operator entry` creates private and group entries, and
checks current private read/send eligibility. Transferring either endpoint
closes its old private entry while retaining its original key and history.

Schema 4 separates observed events from accepted sources. The protected
`operator ingress record` command takes a normalized JSON frame. `--accept`
requests ordinary admission after the writer rechecks the original actor,
receiving bot, scope, and segment type. `operator ingress pending` lists
accepted sources without an execution. `operator ingress claim <event>`
returns the same execution on retry, together with the retained envelope
and ordered native mentions after checking current authority.

The stdio handshake preview ships an independently installable Rust crate,
Python wheel, JSON Schema, method index and portable conformance peer. Build
and compare it with `python ci/check.py CORE-031 --out artifacts/CORE-031/local`.
See the [handshake contract](protocol/plugin/README.md).

Schema 6 binds each model activation to its execution and frozen profile
contract. The root reserves one request slot and the input estimate plus
the output allowance in the transaction admitting a logical request.
Reservations remain conservative across physical retries, cancellation and
Work attachment. Actual usage and its field-level coverage are reported
separately from those estimates. A missing charge stays unknown.

The `operator model` boundary persists the original request bytes, grants a
single physical dispatch, saves the returned body and ordered tool intents
before pairing them, and recovers the original receipt on restart. A fresh
owner treats dispatched attempts without a response as unknown. Only an
explicit one-retry policy with a documented unbilled pre-model rejection can
grant another attempt on the same logical request. Cancellation or an unknown
attempt cannot create that permission.

The offline example explicitly selects lexical-only memory. A standard `init` selects hybrid. Configure the embedding provider, model, base URL, dimensions and optional credential environment name in `[memory.embedding]` before starting the owner. Existing configurations without a memory mode resolve to hybrid and are checked by `doctor`.
