# Local Git Merge Queue（容量 2 的合并队列）

给**本地 Git 仓库**使用的两席位合并队列。FastAPI 接收待合入的提交 SHA，
按入队顺序生成**真实的双父合并提交**：

- 队首候选 `C1 = merge(main, SHA1)`，基线是当前 `main`；
- 次项候选 `C2 = merge(C1, SHA2)`，叠在队首候选上，因此可以**提前送测**；
- CI 通过 `GET /ci/tasks` 取「送测编号 `test_id` + 候选 SHA」，回报时两者必须配对；
- 次项的成败先存着，**等队首有结果后才采用**；队首通过并落 main 后，
  若次项此前已报绿，直接把 `main` 推进到**当初测过的那个候选提交**，不再重测；
- 队首测不过 / 合并冲突 → 退回；剩余项从**现行 main** 重新合并、领取新编号并重新送测；
- 次项若与队首候选冲突 → 状态 `waiting_head`，先等队首结果，不立即判死；
- 合入使用 `git update-ref refs/heads/main <candidate> <base_sha>` 的
  **旧值比较交换（CAS）**：只有 main 仍指向该候选基线时才推进，且只推进到
  测试通过的候选 SHA 本身；
- 一旦发现 main 被外部推进，所有在队候选立即作废、按新基线重建并发放新
  `test_id`；任何针对作废候选（旧编号 / 旧 SHA）的回报一律 `409 stale_candidate`，
  不会再生效；
- **合入中断可恢复**：落 main 的 `update-ref` 是持久化的、队列 JSON 在其后写入。
  若进程在两者之间退出，重启（或任意一次惰性 `/sync`）会区分「自己刚推进的候选」
  与「外部改指」：main 仍停在队列候选链上的某个候选时，对应已合入队项**沿用原
  送测编号和候选 SHA 记入历史、不再送测**，CI 重送这些回报按幂等成功处理且不再
  推进分支；只有当 main 指向链外的无关提交时才按外部推进重建，绝不覆盖外部提交；
- 队列状态持久化到 JSON，重启后自动恢复；停机期间 main 若被外部推进，
  重启时同样会检测并重建。

服务**单容器、单 uvicorn worker 进程**；另有一个守护线程轮询外部 main 移动
（与所有 API 共用同一把锁，API 调用本身也会惰性同步）。

---

## 目录

```
app/
  config.py    # 环境变量配置
  models.py    # pydantic 状态/API 模型与状态枚举
  gitrepo.py   # git plumbing 封装：merge-tree/commit-tree/update-ref CAS
  queue.py     # 队列状态机、持久化、作废/重建/采用逻辑
  main.py      # FastAPI 路由、错误码、watcher lifespan
scripts/
  create_sample_repo.sh   # 生成样例仓库（干净特性/冲突对/外部推进分支）
  demo_ci.py               # 纯标准库：对真实运行服务模拟 CI 回报的完整演示
  reproduce_crash.py       # 纯标准库：复现「合入后、写状态前退出」并验证恢复
  run_selftest.sh          # 一键自测（缺依赖时自建 .venv）
requests/
  merge-queue.http         # 可直接发送的 API 请求 + 模拟 CI 回报
tests/
  selftest.py              # 16 个关键流程 / 162 个断言（TestClient + 真实 git 仓库）
Dockerfile
docker-compose.yml
entrypoint.sh              # 空目录自动播种样例仓库，然后单进程启动 uvicorn
requirements.txt
```

样例仓库已生成在 `./sample-repo/`（内含 `QUEUE_SHAS.txt` 与各演示分支）。
重建：

```bash
scripts/create_sample_repo.sh ./sample-repo
```

---

## 用 Docker Compose 启动（推荐）

```bash
# 可选：重建样例仓库（entrypoint 发现 /data/repo 没有 .git 时也会自动播种）
scripts/create_sample_repo.sh ./sample-repo

docker compose up --build
# API:  http://127.0.0.1:8000
# 文档: http://127.0.0.1:8000/docs
```

Compose 只有一个 `merge-queue` 服务，显式 `--workers 1`；
`./sample-repo` 挂载为 `/data/repo`，队列状态放在命名卷 `mq-state`。
容器内开启了 `MQ_SYNC_WORKTREE=1`：因为 `/data/repo` 是一次性样例检出，
每次落 main 后会 `git reset --hard` 同步工作区，方便直接 `git log` 查看。
**默认（非 Docker）该选项关闭**，以免在真实仓库上清掉未提交的跟踪文件改动。

模拟 CI 回报（另开终端，纯标准库脚本）：

```bash
python3 scripts/demo_ci.py
```

或按 `requests/merge-queue.http` 逐个发请求。

---

## 不用 Docker 的本地运行 / 自测

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

# 启动真实服务（指向样例仓库，状态写到 .mq-data/）
MQ_REPO_PATH=./sample-repo \
MQ_STATE_PATH=./.mq-data/demo.json \
MQ_SYNC_WORKTREE=1 \
.venv/bin/uvicorn app.main:app --port 8000 --workers 1

# 另一个终端
python3 scripts/demo_ci.py --base-url http://127.0.0.1:8000
```

一键关键流程自测（全部使用 `/tmp` 下新建的一次性真实 git 仓库，不碰当前仓库）：

```bash
scripts/run_selftest.sh
# 或：python3 tests/selftest.py
```

---

## HTTP / CI 协议

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/enqueue` | body `{"sha": "<commit-ish>"}`；容量 2，满了 `409 queue_full` |
| `GET` | `/queue` | 队列 + 最近历史；调用时惰性检测外部 main 移动并自愈 |
| `POST` | `/sync` | 显式触发外部 main 检测 / 候选重建 |
| `GET` | `/ci/tasks?pending=true` | CI 查询当前送测对：`test_id` + `candidate_sha`（含基线、位置） |
| `GET` | `/ci/tasks/{test_id}` | 查询单个送测 |
| `POST` | `/ci/report` | body `{"test_id","candidate_sha","result":"success|failure","note?"}` |
| `GET` | `/entries/{id}` | 单条目（含全部候选尝试与作废原因） |
| `GET` | `/health` | 仓库 / main 是否就绪 |

错误码（HTTP 状态 + `detail.code`）：

- `404 unknown_test_id`
- `409 sha_mismatch`：编号存在但候选 SHA 不配对
- `409 stale_candidate`：候选已作废（基线外部移动 / 队首被退回后的连锁重建）
- `409 result_already_recorded`：同一编号先报了相反结果
- `409 queue_full` / `duplicate_entry` / `already_merged` / `repo_not_ready`
- `422 invalid_commit`：SHA 在仓库中无法解析

相同结果的重复回报按**幂等**处理（`duplicate: true`），不会触发第二次状态迁移。

### 一次完整的提前送测时序

```text
main=M0
POST /enqueue SHA1        -> C1=merge-tree(M0,SHA1)  T1
POST /enqueue SHA2        -> C2=merge-tree(C1,SHA2)  T2
CI GET /ci/tasks          -> (T1,C1), (T2,C2)
POST /ci/report T2 C2 ok  -> E2=passed_waiting（main 仍 M0）
POST /ci/report T1 C1 ok  -> CAS main: M0 -> C1 成功
                             CAS main: C1 -> C2 成功（采用已测候选，无新提交/无重测）
```

---

## 实现要点：为什么「无须重测」是安全的

落 main 不是重新跑一遍 `git merge`，而是 `update-ref main C2 C1`：
当队首候选 `C1` 通过并以 CAS 落 main 后，`main == C1`，恰好就是 `C2` 的第一父基线；
于是直接把 main 推进到 `C2`——它就是 CI 已经测过的那棵树 / 那个提交。
如果这期间 main 被任何外部进程移动，CAS 旧值校验失败，整个候选链作废并按新基线重建。

所有合并都走 plumbing（`merge-tree --write-tree` + `commit-tree`），
不 checkout、不碰索引和工作区，因此可以安全地管理正在使用的本地仓库。

---

## 合入中断后的恢复（crash between landing and state persistence）

### 问题窗口

合入一个报绿队项时，服务按顺序做两件事：

1. `git update-ref refs/heads/main <candidate> <base>` —— **先**让 main 持久化地
   推进到测过的候选（CAS，旧值必须等于候选基线）；
2. 把新队列状态原子写入 JSON。

若进程在 1 成功后、2 完成前退出，磁盘上就会出现：`main` 已经指向合入候选，
而 JSON 里该队项仍是 `testing`、`known_main_sha` 还停在旧基线。旧版本把这种 ref
分歧一律当作「外部推进 main」，于是作废全部候选、发放新 `test_id` 重新送测；
CI 用原编号重送回报只会收到 `409 stale_candidate`。

### 修复后的判定（重启构造函数内的 sync，或任意一次惰性 `/sync`）

发现 `main != known_main_sha` 时，先尝试**中断恢复**而不是直接重建：

- 沿当前在队候选链从前向后比对：候选未作废、状态为 testing/success，且每个候选的
  `base_sha` 恰好等于上一个 tip（链起点等于持久化的 `known_main_sha`）；
- 若 `main` 正好等于链上某个候选 SHA，则该前缀**确实已由本队列合入**：这些队项以
  `merged` 移入历史，**保留原 `test_id` 与原候选 SHA**，`landed_sha` 记为该候选，
  不重建、不发新编号、不再出现在 `/ci/tasks`；
- 崩溃时内存里那条绿回报可能随进程丢失（候选仍为 testing）。恢复时补一条带说明的
  success 记录，使 CI 对原 `(test_id, candidate_sha)` 的重送回报走**幂等 duplicate**
  路径：返回 200、`duplicate: true`，且不会再次推进 main；
- 链上未合入的幸存次项**原样保留**：原编号、原候选、已有回报都不动。它此前已报绿
  （`passed_waiting`）则在同一次 settle 里继续合入**原候选**；尚未报绿则继续以原
  编号等待 CI；
- 若退出时根本没推进 main（基线未变），什么都不会重建，CI 直接用原回报重试，
  **只有真正的 CAS 推进成功**才会把队项记为 merged；
- 只要链对不上（main 指向链外提交、基线不连续、候选已作废/报红等），就仍按
  「main 被外部改指」处理：作废重建、发放新编号，**外部提交永不被覆盖**，旧编号
  回报依旧 `409 stale_candidate`。

### 如何复现中断

最可靠的复现是直接构造崩溃后的磁盘状态（服务自身无法从外部被精确杀在两条命令
之间）。`scripts/reproduce_crash.py` 用与服务完全相同的 `git update-ref` CAS 原语
造出该状态，再通过真实 HTTP 接口验证三种情形（双方都已合入 / 只合入队首 /
main 被外部改指）：

```bash
# 终端 1：起一个指向一次性仓库的服务（仓库不存在时 entrypoint 会自动播种）
rm -rf /tmp/mq-crash-repo /tmp/mq-crash-state.json
MQ_REPO_PATH=/tmp/mq-crash-repo \
MQ_STATE_PATH=/tmp/mq-crash-state.json \
MQ_SYNC_WORKTREE=1 MQ_WATCH_INTERVAL=0 \
uvicorn app.main:app --port 8000 --workers 1

# 终端 2：复现 + 断言（纯标准库，可对容器内服务直接跑）
python3 scripts/reproduce_crash.py \
  --base-url http://127.0.0.1:8000 --repo /tmp/mq-crash-repo
```

Docker Compose 下同样适用：先 `docker compose up --build`，再执行
`python3 scripts/reproduce_crash.py --repo ./sample-repo`（脚本会重建该一次性仓库；
状态卷若要清零可 `docker compose down -v` 后重新启动）。

### 等价的手动 API 调用

```bash
# 1) 两个干净提交入队，记下 GET /ci/tasks 的 (test_id, candidate_sha, base_sha)
curl -sS -X POST localhost:8000/enqueue -H 'Content-Type: application/json' \
  -d '{"sha":"<feature-a-sha>"}'
curl -sS -X POST localhost:8000/enqueue -H 'Content-Type: application/json' \
  -d '{"sha":"<feature-b-sha>"}'
curl -sS localhost:8000/ci/tasks

# 2) 制造崩溃状态：main 用相同 CAS 直接推进到候选，JSON 保持旧状态
git -C <repo> update-ref refs/heads/main <C1> <base>
git -C <repo> update-ref refs/heads/main <C2> <C1>

# 3) 触发恢复（重启服务亦可；watch 轮询开启时也会自动触发）
curl -sS -X POST localhost:8000/sync
#    actions 含 "interrupted_landing_recovered"；两项在 history 中为 merged，
#    且 current_test_id / landed_sha 仍是原编号与原候选，active_count 为 0

# 4) CI 重送原回报：200 且 duplicate=true，main 不再变化
curl -sS -X POST localhost:8000/ci/report -H 'Content-Type: application/json' \
  -d '{"test_id":"<T1>","candidate_sha":"<C1>","result":"success"}'
```

---

## 已做成什么

- FastAPI 服务 + 上述全部接口，pydantic 校验，统一错误码。
- 两席位状态机：`queued / testing / passed_waiting / failed_waiting /
  waiting_head / merged / rejected_ci / rejected_conflict`，候选带
  `testing/success/failure/invalidated` 状态与完整审计列表。
- 真实双父合并提交（自测用 `rev-list --parents` 校验父提交顺序）。
- 测试编号自增且**每次重建都换新号**，状态原子写 JSON，重启恢复。
- 外部 main 推进的三重检测：每次 API 调用惰性同步、`POST /sync`、
  进程内 2s 守护轮询（间隔可用 `MQ_WATCH_INTERVAL` 调整/置 0 关闭）。
- Dockerfile + docker-compose（单进程单 worker、healthcheck、状态命名卷、
  空目录自动播种样例仓库、safe.directory 处理绑定挂载 UID 差异）。
- 样例仓库生成脚本、`.http` 请求集、纯标准库可运行的 CI 模拟脚本。

## 验过什么

在本环境实际执行（系统 Python 无 fastapi/pip，故用 `get-pip.py --target` 把依赖装到
`/tmp/pylibs` 并以 `PYTHONPATH=/tmp/pylibs` 运行；Docker CLI / daemon 在本环境不存在，
**容器路径未能实际启动**）：

1. `tests/selftest.py`：**16 个场景、162 个断言全部通过**，覆盖原有 11 个场景
   （编号 T1–T11 行为不变）以及本次新增的 5 个合入中断场景：
   - **T12a** 双项都在崩溃前合入：重启后两项以原 `test_id`/候选 SHA 记入历史、
     状态 merged、各只有一次候选尝试（无重测），`/ci/tasks` 为空；CI 重送原回报
     返回 `duplicate=true` 且 main 不动，相反结果的重送被 `result_already_recorded` 拒绝；
   - **T12b** 只合入队首：未报绿的次项保留原编号/原候选继续等测，报绿后合入原候选；
     已提前报绿的次项在重启 settle 时继续合入**原候选**，全程只有一次候选尝试；
   - **T12c** 退出时尚未推进 main 且基线未变：不发新编号，CI 用原回报重试，
     只有真实 CAS 推进成功才记 merged；
   - **T12d** main 被外部改指链外提交：照旧作废重建、发新编号，外部提交不被覆盖，
     旧编号回报仍为 `409 stale_candidate`；
   - **T12e** 只合入队首的两个边界：次项处于 `waiting_head`（投机冲突）时重启后
     基于已落 main 判为 `rejected_conflict`；次项此前已报红时重启后采用红结果
     `rejected_ci`，红候选永不落 main，队首原回报仍幂等。
2. 用真实 `uvicorn`（非 TestClient）起服务，跑通 `scripts/demo_ci.py`
   的 happy + rebuild 两套演示；并用 `scripts/reproduce_crash.py` 对**真实运行服务**
   跑通 A/B/C 三种中断情形，全部断言通过。
3. **真实进程重启验证**：先用 `git update-ref` 造出 `main=C2` 而 JSON 仍是 testing 的
   崩溃状态，`pkill` 掉 uvicorn 后启动一个全新进程——启动日志出现
   `recovered interrupted landing ...`，新进程 `/queue` 显示两项 merged、原编号与候选
   不变、无待送测任务，CI 重送回报为幂等 duplicate，main 始终停在 C2。
4. **修复前后对照**：把修复前的 `app/` 从 git 历史取出到独立目录，对同一份崩溃状态
   运行旧引擎——旧引擎日志为 `main moved externally ... rebuilding`，两个已合入队项
   被重新发放 `T0003/T0004` 送测，原 `T0001/T0002` 回报收到 `409 stale_candidate`，
   与缺陷描述一致；新引擎则恢复为 merged 且接受幂等重送。
5. 实测后台 watcher：入队后从仓库外部移动 main，**未发任何请求**，
   约 1s 后日志出现 `main moved externally ... rebuilding`，
   CI 编号从 `T0006` 自动换成基于新 main 的 `T0007`。
6. `bash -n` 校验 shell 脚本、`py_compile` 校验全部 Python、
   YAML 解析校验 `docker-compose.yml` 结构。

## 还缺什么 / 已知限制

- **Docker 镜像构建与 `docker compose up` 未在本环境实跑**（没有 docker CLI/daemon）；
  已做 Dockerfile/compose/YAML/脚本静态校验，容器内启动命令等价于已实测的
  uvicorn 命令，且恢复路径只依赖已实测的同一套 sync 逻辑，但首次构建仍建议在有
  Docker 的机器上按上文「如何复现中断」验证一次。
- 没有鉴权 / 多租户 / HTTPS；默认信任能访问端口的调用方（CI 回报也不验签），
  面向本机或内网演示。生产化需要加 token 或 mTLS。
- 只跟踪 `MQ_BASE_BRANCH`（默认 main）；没有远程 push / PR 集成，
  「合入」即更新本地 ref。需要推远端时应在 CAS 成功后自行 `git push`
  （注意 push 也可能被远端拒绝，需要类似的失败重建处理）。
- 状态持久化是单文件 JSON + 进程内锁，设计前提就是需求要求的**单进程**；
  不能多 worker / 多副本共享。
- 冲突文件解析依赖当前 git（开发机为 2.39）`merge-tree --write-tree` 的输出格式；
  更老的 git（< 2.38）不支持该模式。
- 没有做 CI 超时回收 / 自动重测调度；当前模型里 CI 何时回报完全由外部驱动，
  服务只负责状态与候选。
