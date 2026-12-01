# Device Heartbeat Online Migration API

设备心跳周期从**整秒**迁移到**毫秒**的在线迁移服务。旧版配置器（v1，秒）和新版配置器（v2，毫秒）在整个迁移期间同时可读写；迁移按批进行、可查剩余条数、重启后续迁。另提供**设备心跳上报**与**失联巡检**接口，供值班员按连续漏报次数查出未按时报心跳的设备。

技术栈：FastAPI + SQLite（WAL 模式），Docker Compose 一键启动。

---

## 1. 数据模型与迁移思路

旧库（见 `sample/legacy_devices.db`，只按秒存）：

```text
devices(id, name UNIQUE, heartbeat_period INTEGER /* 秒 */, enabled, revision)
```

服务启动时做**只增不改**的在线升级：

```text
devices(..., heartbeat_period INTEGER, heartbeat_period_ms INTEGER NULL, enabled, revision,
          last_heartbeat_at_ms INTEGER NULL, last_heartbeat_seq INTEGER NULL)
migration_state(id CHECK(id=1), last_migrated_id, updated_at)
```

- `heartbeat_period_ms` 为 NULL 表示该行尚未回填，是迁移的唯一判据；
- `migration_state.last_migrated_id` 是高水位检查点，与每批转换在**同一事务**提交，重启后从下一行继续；
- 回填 SQL 只更新 `heartbeat_period_ms`，**不碰 `revision`**——纯单位换算不是配置修改；
- 回填条件带 `heartbeat_period_ms IS NULL`，任何已保存（v1/v2 写入）的周期都不会被覆盖。

两列始终同步维护：v2 写毫秒时，秒列写 `ceil(ms/1000)`；v1 写秒时，毫秒列写 `秒*1000`。因此迁移完成后旧版 API 照常可用。

心跳状态是**只增列**：`last_heartbeat_at_ms` 是服务收到最后一次**有效**上报的时刻，`last_heartbeat_seq` 是那次的设备序号；从未上报的设备两列为 NULL。它们不参与迁移判据，也不影响 `revision`。

### 心跳与失联判定

| 规则 | 实现 |
|---|---|
| 设备号 | 上报用 `device_no`，即 `devices.name`（唯一）。未登记的设备号返回 404，不会隐式建设备 |
| 序号 | 设备重启后序号接着递增；服务只接受**严格大于**已接受序号的报告 |
| 重复/更小序号 | 整条忽略（`accepted=false`），**沿用原接收时刻与序号**；不刷新计时 |
| 计时基准 | 服务收到有效上报的时刻（毫秒），**不使用**设备自报的任何时间 |
| 服务重启 | 接收时刻已落库，重启后从原时刻继续计时 |
| 巡检范围 | 只看 `enabled=1` **且**报过心跳的设备；禁用或从未上报的设备不参与 |
| 到期时刻 | `最后有效接收时刻 + 实际周期 * 漏报次数`，`漏报次数` 由调用方指定 2 或 3 |
| 返回顺序 | 按到期时刻升序，同一时刻按 id 升序稳定排序；`limit` 由调用方指定（受 `MAX_PATROL_LIMIT` 上限） |
| 改配 | 两版改配提交后立即生效：启用/停用和周期都按**新值**参与下一次巡检 |
| 纯单位回填 | 回填前后周期数值等价（`秒 * 1000`），到期时刻不变 |
| 单次快照 | 巡检只取一次 `as_of_ms`，并在一条只读语句里完成；期间新到的心跳、改配在巡检提交快照后仍然照常写入 |
| 写入范围 | 上报只 `UPDATE` 本台设备的心跳两列，不碰周期/启用/修订号 |
| 查询方式 | 巡检查询的过滤与排序都用 `last_heartbeat_at_ms + COALESCE(heartbeat_period_ms, heartbeat_period*1000) * 漏报次数`，并为其建立对应的部分表达式索引（`enabled=1 AND last_heartbeat_at_ms IS NOT NULL`），直接定位到期行，不逐台扫描在线设备 |

到期判据为 `到期时刻 <= as_of_ms`（到点即算超时）。

## 2. 并发与修订号规则

| 规则 | 实现 |
|---|---|
| 两版保存都必须带所见 `revision` | PUT body 必填 `revision`；与库内不一致整笔拒绝，返回 `409`，一行都不改 |
| 回填不得覆盖已保存配置 | 回填只选 `heartbeat_period_ms IS NULL` 的行，UPDATE 同样带该条件 |
| 纯转换不改修订号 | 回填 UPDATE 列表中没有 `revision` |
| 旧版读到向上取整的秒数 | v1 读取统一 `ceil(ms/1000)` |
| 旧版原样回存（秒数没变） | 只更新 `enabled`，保留真实毫秒周期，**不 bump revision** |
| 旧版改了秒数 | 秒→毫秒覆盖真实周期，revision +1 |
| 新版按毫秒读写 | v2 以 `heartbeat_period_ms` 为权威值，revision +1 |
| 迁移期间两版照常读写 | 所有读写与回填互不阻塞（SQLite WAL + 行级条件更新 + 乐观锁） |

## 3. API 一览

### v1 旧版配置器（秒）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/devices` | 列表，周期为向上取整的秒 |
| GET | `/api/v1/devices/{id}` | 单台 |
| POST | `/api/v1/devices` | 新建：`{name, heartbeat_period(秒), enabled}` |
| PUT | `/api/v1/devices/{id}` | 保存：`{revision, heartbeat_period(秒), enabled}`，revision 过期 → 409 |

### v2 新版配置器（毫秒）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v2/devices` | 列表，周期为毫秒（未回填行读取时即时换算，不落库） |
| GET | `/api/v2/devices/{id}` | 单台 |
| POST | `/api/v2/devices` | 新建：`{name, heartbeat_period_ms, enabled}` |
| PUT | `/api/v2/devices/{id}` | 保存：`{revision, heartbeat_period_ms, enabled}`，revision 过期 → 409 |

### 心跳上报与失联巡检

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/heartbeats` | 上报：`{device_no, seq}`。未知设备号 → 404；重复/更小序号 → `accepted=false` 且沿用原计时；有效 → 201 |
| GET | `/api/patrol/offline?missed=2&limit=20` | 失联巡检。`missed` 只能 2 或 3，`limit` 必填且受 `MAX_PATROL_LIMIT` 限制，超出 → 422 |

巡检响应：

```json
{
  "as_of_ms": 1796138976198,
  "missed": 2,
  "limit": 20,
  "overdue_count": 2,
  "truncated": false,
  "devices": [
    {"device_no": "camera-door", "due_at_ms": 1796138975121},
    {"device_no": "sensor-hall-1", "due_at_ms": 1796138976000}
  ]
}
```

- `as_of_ms`：本次巡检使用的唯一时刻；
- `devices`：按 `due_at_ms` 升序（同刻按 id），最多 `limit` 条；
- `truncated`：还有更多超时设备未在本页返回（本次多查 1 条判断，无需二次扫描）；

### 运维迁移接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/migration/status` | 总数、已迁、剩余、高水位、是否完成 |
| GET | `/admin/migration/remaining` | 仅返回 `{remaining_rows, done}`，便于轮询 |
| POST | `/admin/migration/run` | body `{"batch_limit": N}`，本批最多迁 N 条；省略时用 `DEFAULT_BATCH_LIMIT`；超过 `MAX_BATCH_LIMIT` 返回 422 |

另：`GET /health` 健康检查；`GET /docs` Swagger UI。

## 4. Docker Compose 启动

```bash
docker compose up --build
# 首次启动自动把镜像内的旧库样例复制到命名卷 device_data，再执行在线升级
```

服务监听 `http://localhost:8000`。重启容器会复用卷中的库，回填从检查点继续；想从头演示可执行 `docker compose down -v` 后再 up。

可用环境变量：`DB_PATH`、`DEFAULT_BATCH_LIMIT`（默认 3，便于观察分批）、`MAX_BATCH_LIMIT`（默认 10000）、`DEFAULT_PATROL_LIMIT`（默认 100）、`MAX_PATROL_LIMIT`（默认 1000）。

## 5. API 演示

容器（或本地服务）启动后：

```bash
./scripts/demo.sh                      # 默认 http://localhost:8000
BASE_URL=http://127.0.0.1:8000 ./scripts/demo.sh
```

演示覆盖：两版读取 → 分批回填与剩余条数 → v2 毫秒编辑与 409 冲突 → v1 原样回存只改启停 → v1 改秒覆盖周期 → 完成回填且已保存值不被覆盖 → 心跳上报与重复序号忽略 → 等待后按 2/3 次漏报分别巡检 → v2 改周期后巡检立即按新周期判断 → 改配后旧序号心跳被忽略 → 停用后不再出现在巡检结果中。

## 6. 本地开发与自测

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt

python scripts/create_sample_db.py sample/legacy_devices.db   # 重新生成旧库样例
python -m pytest -q                                          # 48 个自测用例

# 本地起服务（不依赖 Docker）
DB_PATH=/tmp/devices.db python -m uvicorn app.main:app --reload
```

## 7. 目录结构

```text
app/
  config.py              # 环境变量配置
  clock.py               # 服务时钟（测试可替换）
  database.py            # 连接、在线 DDL、两版读写、乐观锁、分批回填、心跳写入与巡检查询
  schemas.py             # 请求/响应模型与校验
  routers/
    devices_v1.py        # 旧版 API（秒，向上取整）
    devices_v2.py        # 新版 API（毫秒）
    heartbeats.py        # 心跳上报与失联巡检
    migration.py         # 运维迁移接口
  main.py                # 应用工厂，启动时幂等升级库结构
sample/legacy_devices.db # 只按秒存的旧库样例（10 台设备，无 ms 列）
scripts/create_sample_db.py
scripts/demo.sh
tests/                   # pytest：迁移机制 / v1 / v2 / 并发冲突 / 心跳巡检，共 48 例
docker/entrypoint.sh     # 首次启动播种旧库样例，之后复用现有库
Dockerfile, docker-compose.yml
```

## 8. 交付说明

**已实现**：上述全部接口与规则；在线只增式 DDL；分批回填 + 检查点续迁 + 剩余条数查询；两版乐观锁（409 整笔拒绝）；v1 向上取整读取、原样回存只改启停、改秒才覆盖周期；回填不覆盖已存值且不改 revision；WAL 并发；心跳上报（严格递增序号、重复/回退忽略并沿用原接收时刻、只更新本台设备、不动 revision）；失联巡检（2/3 次漏报、limit、到期升序、单快照单时刻、启用且报过心跳、表达式索引直达到期行）；两版改配即时影响巡检、纯回填不改到期时刻；Compose 与演示脚本；旧库样例。

**已验证**：`pytest` 48/48 通过（原有 21 例全部保留，并新增 27 例心跳/巡检：接收时刻计时、重复与更小序号沿用原计时、未知设备 404、只更新本台设备且不动 revision、按设备独立序号、禁用与从未上报排除、到期边界、2 次 vs 3 次、到期排序与 limit/truncated、改配立即生效、停用/启用、纯回填前后到期时刻一致、服务重启续用原接收时刻、巡检快照期间心跳照常写入、改配后旧心跳被忽略且仍用新周期、参数校验、查询计划命中表达式索引、空库、多设备上报与配置写入及巡检并发）。本地真实 uvicorn 进程验证：重启后计时延续、v2 改周期后旧心跳被忽略、纯回填到期时刻不变；`demo.sh` 全流程跑通（含 11 秒等待后的 2/3 次漏报对比）。核对过 `git diff` 与 compose/shell 语法。

**未完成/未验证**：当前环境没有 Docker 守护进程，`docker compose build/up` 未实际构建运行（Dockerfile/compose 已编写并通过 YAML 与脚本语法检查，依赖版本与本地验证一致）；未做鉴权，上报与巡检默认仅限内网暴露；没有自动定时回填或定时巡检推送，需要由运维或外部调度周期调用 `/admin/migration/run`、`/api/patrol/offline`；巡检未分页游标（只返回最多 `limit` 条，`truncated=true` 表示还有更多），如需翻页可后续增加 `before_due_ms` 游标。
