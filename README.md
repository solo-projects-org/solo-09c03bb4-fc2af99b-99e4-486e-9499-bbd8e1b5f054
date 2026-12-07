# 货运站码互换服务（FastAPI + SQLite）

旧货运数仓按**站码**关联运单。本服务在旧库的硬约束下，编排整批货站的站码互换，
并保证中断后可按单号安全续做。

## 1. 旧库约束与处理规则

1. **一次只改一个站**：每个 API 步骤在一个 SQLite 事务里只更新一个站的
   `stations.station_code` 及该站名下全部运单的 `waybills.station_code`。
2. **只借一个空闲码**：旧库 `free_code_state` 表保存当前空闲码；搬运期间置空，
   循环结束后原码归还。多个不相交循环顺序执行、复用同一个空闲码。
3. **运单仍归原站**：运单的 `station_id` 永不变更，只改冗余的 `station_code`，
   运单始终跟随所属货站；同一运单被改两次（借码、还码）就计两笔。
4. **先排方案、后动旧库**：接单时先在内存排出完整步骤并测算总笔数，
   超过 `rewrite_cap`（或映射非法、无空闲码）则整单 `REJECTED`，旧库一个字节不动。
5. **同一时间只执行一张换码单**：进度库只允许存在一张 `RUNNING` 单，
   进程内互斥锁 + 数据库状态双重保证；部署固定单 uvicorn worker。
6. **中断续做**：每步“旧库事务提交后、进度落账前”崩溃也不会乱——重启后
   按单号把旧库实际站码/空闲码与方案的各前缀逐一比对，认出已生效的步数，
   从下一步继续，返回**实际累计改写笔数**（崩溃那步的笔数按旧库实况补记，不重不漏）。
7. **额度快检与快照复核（本次优化）**：一张单可含几组互不相交的两站对调
   （`{A:B,B:A,C:D,D:C}`）。快路径**只数参与站的运单**（`station_id IN (...)`
   走 `idx_waybills_station_id`），并流式逐张计数；每数一张就更新“所有借码站
   组合的最优总笔数下界” `Σ(cx+cy+min(cx,cy))` 的部分计数版本，一旦下界超过
   上限立即停止数票，退回原因给出**已证实的下界**与实际数过的票数。额度够用时
   用同一份快照的准确票数走原规划器排单，响应格式不变。计数与排单在同一个
   SQLite 只读快照事务内；旧库新增 `legacy_meta.revision`（触发器维护，任何
   站/运单/空闲码写入都递增，含服务外直接补录）。登记 `RUNNING` 单前再以
   `BEGIN IMMEDIATE` 复核版本指纹：快照后旧库若有提交，就用新快照重判（最多 3 轮）；
   持续竞争则返回 409 提示重试，且**不登记任何单据、不留执行中的单**。
   非纯两站对调（3 站循环、单向映射等）自动回退原全仓计数 + 通用规划路径。

### 搬运算法（循环分解）

目标码必须取自现有站码集合且一一对应，即一个置换。对长度 k≥2 的循环
`s1→s2→…→sk→s1`，借助空闲码 F：

```
s1 → F（借码），sk → s1，s{k-1} → sk，…，s2 → s3，F → s2（还码）
```

共 k+1 步，枢轴站 s1 改两次、其余站各一次。实现中**自动选循环内运单数最少的站
做枢轴**，把总改写笔数降到最低。例：A(3 单)↔B(4 单) 的总笔数 = 3×2 + 4 = 10。

## 2. 目录结构

```
app/
  config.py     环境变量配置（库路径、故障注入开关）
  database.py   两个 SQLite 库的 schema、连接、演示种子数据、重置；
                旧库 legacy_meta 版本表 + 变更触发器
  planner.py    置换校验、循环分解、搬运步骤生成、额度测算（通用路径）
  quota.py      两站对调快路径：形状识别、参与站流式计数、超额早退、
                已证实下界、快照版本指纹与登记前复核
  service.py    接单（快照评估/重判循环/登记）、单步事务提交、
                旧库对账、续做、并发互斥
  schemas.py    Pydantic 模型
  main.py       FastAPI 路由
tests/          21 个 pytest 场景用例（12 个原场景 + 9 个快额度专项）
demo/
  requests.http        可直接发的 API 请求集合（含早退/边界/多组对调）
  demo.sh              端到端演示（含真实进程退出 + 重启续做）
  fast_quota_demo.sh   快额度演示：超额早退（下界 51）与 cap=11 边界刚好够用
Dockerfile, docker-compose.yml, requirements.txt
```

### 数据布局

- 旧库 `legacy_warehouse.db`：`stations`、`waybills`、`free_code_state`，
  以及 `legacy_meta(revision)` + 9 个变更触发器（接单前的提交检测）
- 进度库 `swap_progress.db`：`swap_orders`（单主表，状态机
  `RUNNING/COMPLETED/REJECTED`）、`swap_progress`（已应用步数、每步实际笔数）

## 3. 启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 服务监听 http://localhost:8000，数据持久化在 swap-data 卷
# 开放 /docs Swagger 文档；compose 已开启故障注入开关用于演示
```

### 本地 Python（无 Docker 时）

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --port 8000
# 演示中断需要额外环境变量：
#   SWAP_ENABLE_FAULT_INJECTION=true SWAP_CRASH_MODE=exit
```

一键端到端演示（自动起停本地服务）：

```bash
.venv/bin/python -m pip install httpx pytest   # 演示/测试依赖
demo/demo.sh
```

快速额度专项演示（超额早退 + 额度刚好够用，脚本内带断言；
默认用仓库 `.venv` 起本地服务，`MODE=docker` 则走 Docker Compose
并在容器内直接补录旧库）：

```bash
demo/fast_quota_demo.sh
MODE=docker demo/fast_quota_demo.sh
```

## 4. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/api/swap-orders` | 提交换码单（同步执行） |
| POST | `/api/swap-orders/{order_no}/resume` | 重启后按单号续做 |
| GET | `/api/swap-orders/{order_no}` | 查单（状态、方案、进度、累计笔数） |
| GET | `/api/orders` | 全部单据 |
| GET | `/api/legacy` | 旧库只读视图（空闲码、各站、运单明细） |
| POST | `/api/admin/reseed` | 重置演示数据 |

### 提交换码单

```bash
curl -X POST http://localhost:8000/api/swap-orders \
  -H 'Content-Type: application/json' \
  -d '{"order_no":"SO-001",
       "target_codes":{"A001":"B002","B002":"A001"},
       "rewrite_cap":50}'
```

响应关键字段：`status`、`plan`（每步 from/to、笔数、借码/搬站/还码类型）、
`planned_total`（测算总笔数）、`actual_rewrites`（实际累计笔数）。
超额度早退时响应结构不变，已证实的改写笔数下界与“数了多少张参与站运单”
写在 `reject_reason` 文案中，例如：

```
额度检查超额早退：本单含 1 组互不相交的两站对调，仅清点参与站运单 51 张
即停止数票；……已证实任何借码站组合的总改写笔数下界为 51，
该下界已超过本单上限 50，整单退回，旧库保持原样
```

登记前若旧库在快照之后又有提交，服务会自动按新数据重判；连续 3 轮仍竞争时
返回 `409`，`detail` 提示重试，且进度库中不会出现该单号。

### 中断续做演示

```bash
# 第 1 步旧库提交后、进度落账前进程直接 os._exit(88)
curl -X POST http://localhost:8000/api/swap-orders -H 'Content-Type: application/json' -d '{
  "order_no":"SO-CRASH",
  "target_codes":{"A001":"B002","B002":"A001"},
  "rewrite_cap":50, "crash_after_step":1}'

# 重启容器/进程后（compose restart: unless-stopped 会自动拉起）：
curl -X POST http://localhost:8000/api/swap-orders/SO-CRASH/resume
# -> status=COMPLETED, resumed=true, actual_rewrites=10, steps_applied=3
```

## 5. 实测结果（本仓库环境，2026-12-07）

本沙箱**没有 docker CLI / 守护进程**（`docker info` 不可用、无容器运行时），
因此 Docker Compose 未能在此实际 `up`；`docker-compose.yml` 已通过 YAML 解析，
Dockerfile 构建上下文会原样拷贝 `app/`（含新增 `quota.py`），数据卷仍为
`swap-data:/data` 未改。所有功能实测使用本机 venv（Python 3.11.2，
FastAPI 0.165.2，Pydantic 2.14.4，pytest 9.2.0），并以真实 uvicorn 进程跑了演示脚本。

- **测试**：`pytest -q` → **21 passed**（原 12 个场景全部保持通过，
  新增 `tests/test_fast_quota.py` 9 个用例 + `tests/conftest.py` 共享夹具）。
  新增覆盖：形状识别（合法多组对调 / 3 循环 / 单向 / 自环 / 不闭合）、
  快路径与通用回退的分派、`cap==准确值` 接受且 `planned_total` 准确、
  `cap==准确值-1` 退回且原因含已证实下界、500 张补录下数 51 张即早退
  （下界 51 是真实最优 511 的保守下界）、**计数事务期间另一连接直接补录
  不被快照读到**、**登记前补录触发第二轮重判并按新票数执行（A=8/B=4 → 16 笔）**、
  **每轮复核都有新提交时 409 且进度库无该单/无 RUNNING**。
- **性能对照**（临时库脚本 `/tmp/swap-scratch/bench_quota.py`，可复现思路）：
  - 192,010 张运单 / 52 个站、本单只涉 A(3)/B(4)：旧实现全仓
    `GROUP BY station_id` 约 **17 ms**；新快路径（cap=9 早退，数 7 张）
    约 **0.9 ms**；cap=10 准确排单（数完参与站 7 张）约 **0.9 ms**。
  - 极端库（A 站补到 200,003 张、全库约 39.2 万票）、cap=100：旧全仓聚合
    约 **43 ms**；新早退路径约 **1.7 ms**，只扫描 **101** 张参与站运单
    即给出下界 101 并停止。早退扫描量上界约为 `cap+1`，与全仓运单量无关。
- **新演示脚本** `demo/fast_quota_demo.sh`（真实 uvicorn，脚本内断言全部通过，
  退出码 0）：
  - 补录 2000 张 A 票（A=2003）后 `cap=50`：`SO-FAST-EARLY` 返回
    `REJECTED`，`reject_reason` 明示“仅清点参与站运单 **51** 张即停止…
    已证实…下界为 **51**…超过本单上限 50”；随后 `GET /api/legacy` 确认
    空闲码仍 `F000`、A 站仍 `A001` 且 2003 票，服务未做换码写入。
  - 重置后给 D 补 6 张（C=2、D=7，准确 11 笔）：`cap=10` 的
    `SO-FAST-EDGE-NO` 返回 `REJECTED` 且下界 **11**；`cap=11` 的
    `SO-FAST-EDGE-OK` 返回 `201 COMPLETED`，`planned_total=actual_rewrites=11`，
    计划为 C 借码 2 → D 搬站 7 → C 还码 2；换后 C=`D004`、D=`C003`、
    空闲码归还 `F000`，全部运单 `station_code` 与所属站一致。
- **原端到端演示** `demo/demo.sh` 重跑退出码 0：真实 `os._exit(88)` 崩溃后
  重启 `resume` 仍 `COMPLETED`、`resumed=true`、实际 **10 笔**；
  cap=9 的额度退回现在走快路径早退（数 7 张、下界 10）；3 站循环仍 **11 笔 4 步**；
  并发双提交 `[201, 409]` 等原行为不变。
- 服务日志无 error/traceback；无新增 API 路径，OpenAPI 仍为 7 个路径，
  响应模型 `SwapOrderOut` 字段未变（下界信息在 `reject_reason` 文案中）。

## 6. 设计取舍与待完成项

- **Docker Compose 未在本环境实跑**：沙箱无 docker 二进制/守护进程；
  已核对 compose 卷与构建文件、YAML 可解析，并用等价的本地 venv + 真实
  SQLite/uvicorn 完成全部功能与演示验证。在有 Docker 的环境执行
  `docker compose up --build` 与 `MODE=docker demo/fast_quota_demo.sh`
  即可复现容器内演示；首次启动新代码会在既有 `swap-data` 卷的旧库上
  `CREATE TABLE/TRIGGER IF NOT EXISTS` 自动补上 `legacy_meta`。
- **`legacy_meta` 是对旧库的轻量 schema 扩展**：9 个触发器随任何 DML 维护
  单调版本号，是“快照后是否有提交”的权威廉价标记；若旧库由外部严格管控
  schema，需要 DBA 确认，或改用内容指纹/外部版本表（`quota.legacy_state_fingerprint`
  已集中在一处，替换成本低）。若有人主动 DROP 触发器/版本表或直接替换 DB
  文件，版本检测会失效，这类人工破坏仍由执行期前置校验与对账（409 人工介入）兜底。
- **重判窗口覆盖到登记前**：快照评估 → `BEGIN IMMEDIATE` 版本复核 →
  写进度库登记，期间持旧库写锁，外部提交会被 `busy_timeout` 串行化；
  登记之后的执行期若再发生服务外补录，`planned_total` 仍是快照测算值，
  但每步 `actual_rewrites` 按 `UPDATE ... rowcount` 如实累计。若要求执行期
  也硬性守额度，可在每步前追加票数复核。
- **单机/单 worker 部署**：互斥锁是进程内锁，水平扩容需换分布式锁或把
  “活跃单”约束下沉为数据库事务（SQLite 写锁串行化可兜底，但多容器访问同一
  文件卷本身不推荐）。
- **对账基于站码快照**：能精确定位“已提交未落账”的步骤；若旧库被本服务之外的
  人工改动破坏到任何方案前缀都不匹配，接口返回 409 并提示人工介入，不会强行续做。
- **故障注入是演示能力**：`SWAP_ENABLE_FAULT_INJECTION` 默认关闭；
  生产环境不要打开。`crash_after_step` 在关闭时提交会被 409 拒绝。
- **退回语义**：所有可预期失败（超额度、非法置换、无空闲码、空变更）都在动旧库
  之前拦截；执行期异常保留 `RUNNING` 现场，走 resume 路径而不是自动回滚，
  避免与“旧库一步一提交”的约束冲突。
- 待完善：接入结构化日志与请求追踪（把早退轮数、扫描票数、下界、重判次数
  写成指标/日志）；`/api/admin/reseed` 增加鉴权/仅非生产可用；
  若旧库换成其他数据库，需把 `BEGIN IMMEDIATE`、`changes()`、触发器版本号等
  SQLite 方言适配掉。
