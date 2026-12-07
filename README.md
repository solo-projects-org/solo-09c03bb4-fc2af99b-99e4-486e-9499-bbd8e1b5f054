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
  database.py   两个 SQLite 库的 schema、连接、演示种子数据、重置
  planner.py    置换校验、循环分解、搬运步骤生成、额度测算
  service.py    接单、单步事务提交、旧库对账、续做、并发互斥
  schemas.py    Pydantic 模型
  main.py       FastAPI 路由
tests/          12 个 pytest 场景用例
demo/
  requests.http 可直接发的 API 请求集合
  demo.sh       端到端演示（含真实进程退出 + 重启续做）
Dockerfile, docker-compose.yml, requirements.txt
```

### 数据布局

- 旧库 `legacy_warehouse.db`：`stations`、`waybills`、`free_code_state`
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

环境无 Docker 守护进程，容器文件已通过 YAML 解析与构建文件核对，
实际试跑使用本机 venv（Python 3.11，FastAPI 0.165.2，Pydantic 2.14.4）。

- **单元/场景测试**：`pytest -q` → **12 passed**，覆盖
  两站互换全流程、超额度退回且旧库不变、第一步后崩溃→重启续做、
  续做幂等、活跃单互斥（含并发双提交 201/409）、3 站循环选最小枢轴、
  双不相交循环共用空闲码、无空闲码退回、非法映射退回、未知单号 404、重号 409。
- **真实进程中断演练**（`demo/demo.sh`，`os._exit` 真退出后重启）：
  - 崩溃后旧库：A 站已挂 `F000`、其 3 张运单同步为 `F000`、空闲码位为空；
    进度库仍为 0 步、单据 `RUNNING`。
  - 重启后 `resume`：服务对账识别第 1 步已生效，补记 3 笔后从第 2 步续做，
    最终 `COMPLETED`，`resumed=true`，实际累计 **10 笔**，空闲码原样归还，
    全部运单 `station_id` 归属不变、`station_code` 与所属站一致。
- **额度退回**：上限 9 < 测算 10，返回 `REJECTED` 并附原因，旧库快照前后完全一致。
- **3 站循环** A→B→C→A：最小站 C（2 单）做枢轴，4 步共 **11 笔**（2×2+3+4）。
- 服务日志无 error/traceback；OpenAPI schema 正常生成（7 个路径）。

## 6. 设计取舍与待完成项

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
- 待完善：接入结构化日志与请求追踪；`/api/admin/reseed` 增加鉴权/仅非生产可用；
  若旧库换成其他数据库，需把 `BEGIN IMMEDIATE`、`changes()` 等 SQLite 方言适配掉。
