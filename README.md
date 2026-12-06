# 镜像下线客户端拉取查询系统

镜像下线前，发布工程师需要从各机房的镜像拉取日志中找出**仍在拉取待下线镜像的客户端**。
本系统用 FastAPI 实现一个查询协调端，两个机房的日志分片各由一个本地分片服务提供。

夜间分批核对待下线镜像时，发布工程师还可以为**已登记的清单预约生效时段**（UTC，半开区间
`[start_at, end_at)`），并可随时取消；多个预约重叠时以**最后登记成功**的清单为准。

## 架构

```
                         ┌──────────────────────────────────────┐
                         │ registry 清单注册表 :8000             │
                         │  版本化清单 + 常规版本指针 CURRENT    │
                         │  预约 reservations.json（原子落盘）  │
                         │  /schedule：生效版本 + 下一次换版    │
                         └──────────────┬───────────────────────┘
                                        │ 查询开始时固定生效版本（拉取整份摘要）
┌──────────────┐    并发扇出     ┌──────┴───────────────────────┐
│ coordinator  │ ──────────────▶ │ shard-dc1:8010 / shard-dc2:8011 │
│ 协调端 :8020 │ ◀────────────── │ 各持一份日志分片 + 同版布隆过滤器 │
└──────────────┘   候选行+统计   └────────────────────────────────┘
        │
        └── 按原清单精确匹配，剔除布隆误判，输出命中日志与各分片实际回传行数
```

### 预约生效时段的选版规则（与需求逐条对应）

1. **预约对象是已存在清单**：时段用 UTC，含起点、不含终点 `[start_at, end_at)`。
2. **常规版本与生效版本分离**：原激活入口 `POST /manifests/{v}/activate` 只更新常规版本指针；
   存在有效预约时生效版本由预约决定，**只在没有有效预约时才用常规版本**。
3. **重叠时最后登记优先**：同一时刻有多个有效预约，取登记时间最晚者；同刻登记由存储层分配的
   严格递增 `sequence` 裁决，结果确定可复现。
4. **结束或取消后回退**：预约到期（终点不含）或被取消后，选仍有效的预约；都没有则回常规版本。
5. **查询版本固定**：未指定版本的新协调查询按**当时生效**的清单查；已开始的查询在开始瞬间固定
   版本，途中换版/换预约不影响本次查询；显式 `version` 永远固定该版本。
6. **版本视图 API**：`GET /schedule` 返回当前生效版本，以及**下一次实际换版**的时间与版本；
   若交接前后是同一版本（同版交接）则跳过，不报告无意义的“换版”。
7. **保存失败沿用上次安排**：预约登记/取消都先原子落盘再提交，落盘失败返回 503 且内存/磁盘
   均保持上次安排；可通过环境变量 `RESERVATION_SIMULATE_SAVE_FAILURE=1` 演练。
8. **重启恢复**：预约写入 `reservations.json`，registry 重启后加载已保存预约并按当前时间重新选版。

### 原有查询语义（保持不变）

1. **提交待下线镜像摘要清单**：`POST /manifests`，清单按版本不可变存储，重复提交返回 409。
2. **查询开始时固定版本**：协调端在查询开始瞬间从注册表取当前版本（或用请求里显式指定的版本），
   拿到该版本完整摘要后再扇出；**途中换版不影响本次查询**，已开始的查询始终按原版查完。
3. **同版布隆过滤器先筛再回传**：分片按 `(分片, 清单版本)` 维度构建布隆过滤器。
   ready 时只把布隆候选行回传；`not_ready / building / failed` 一律**全量扫描回传，保证不漏**。
4. **协调端精确匹配**：分片（尤其 bloom 模式可能有误判候选）回传后，协调端用原清单集合做
   精确匹配，最终命中行 100% 属于原清单，并记录剔除的误判行数。
5. **返回命中日志和各分片实际回传行数**：每个分片返回 `rows_scanned / rows_returned / mode / bloom_state`。
6. **过滤器延迟/失败可演示**：构建是后台任务，延迟由 `BLOOM_BUILD_DELAY` 控制，
   `simulate_failure: true` 可模拟构建失败。

## 目录

```
app/
  bloom.py        零依赖位数组布隆过滤器（双哈希、自动定参、原子落盘/恢复）
  schemas.py      Pydantic 请求/响应模型
  scheduling.py   预约核心：半开区间选版、最后登记优先、同版交接跳过、原子持久化
  registry.py     清单注册表服务（常规指针 + 预约 CRUD + /schedule 版本视图）
  shard.py        日志分片服务（布隆构建、全量兜底、查询）
  coordinator.py  查询协调端（版本固定、并发扇出、精确匹配、透传版本视图）
scripts/
  generate_data.py      确定性造数：v1/v2 两版清单 + 两机房各 1500 行日志
  demo.py               查询链路端到端演示（6 个场景，仅用标准库）
  demo_reservations.py  预约真实 HTTP 实测（重叠/取消/保存失败/重启，25 项断言）
  run_local.sh          无 Docker 时的本地启停脚本
tests/                  29 项测试（布隆单测 + 预约纯逻辑单测 + in-process 集成测试）
docker-compose.yml
Dockerfile              三服务共用镜像，command 区分入口
```

## 用 Docker Compose 启动

```bash
docker compose up -d --build
docker compose ps          # data-init 完成后四个服务健康
# 查询链路演示（默认连 compose 暴露的宿主机端口）
python3 scripts/demo.py
# 预约生效时段实测（真实时间窗口，约 1 分钟跑完，无需额外依赖）
python3 scripts/demo_reservations.py
# 交互式文档
open http://localhost:8020/docs
```

端口：registry `8000`、shard-dc1 `8010`、shard-dc2 `8012`（容器内 8011）、coordinator `8020`。

无 Docker 时（本机自测方式）：

```bash
BLOOM_BUILD_DELAY=3 ./scripts/run_local.sh start
SHARD2_URL=http://localhost:8011 python3 scripts/demo.py
python3 scripts/demo_reservations.py     # 预约实测（真实时间窗口）
./scripts/run_local.sh stop
```

## 预约生效时段的 API 用法

所有时间均为 **UTC、ISO-8601 且必须带时区**（用 `Z` 表示 UTC）；区间为半开 `[start_at, end_at)`，
即含起点、不含终点。

### 1. 为已有清单预约一个生效时段

```bash
curl -s -X POST http://localhost:8000/reservations \
  -H 'Content-Type: application/json' \
  -d '{
        "version": "v2",
        "start_at": "2026-12-07T22:00:00Z",
        "end_at":   "2026-12-08T02:00:00Z",
        "reason": "夜间批次-机房A待下线核对"
      }'
# => 201，返回 reservation_id、sequence（登记序号）、state=scheduled
# 校验：清单不存在 -> 404；end_at<=start_at 或时间不带时区 -> 422
```

### 2. 查看当前版本与下一次实际换版（同版交接已跳过）

```bash
curl -s http://localhost:8000/schedule | jq
# {
#   "now": "...", "regular_version": "v1",
#   "effective_version": "v1",            # 当前真正生效的版本
#   "effective_source": "regular",        # regular | reservation
#   "active_reservation_id": null,
#   "next_switch_at": "2026-12-07T22:00:00Z",
#   "next_switch_version": "v2"           # 没有未来换版时两个字段都是 null
# }
# 协调端透传同一视图：curl -s http://localhost:8020/schedule | jq
```

### 3. 重叠预约：最后登记成功的清单生效；取消后回退

```bash
# r1 先登记：v2 覆盖 22:00-24:00
curl -s -X POST http://localhost:8000/reservations -H 'Content-Type: application/json' \
  -d '{"version":"v2","start_at":"2026-12-07T22:00:00Z","end_at":"2026-12-08T00:00:00Z"}'
# r2 后登记并与 r1 重叠：r2 在其窗口内覆盖 r1（sequence 更大）
curl -s -X POST http://localhost:8000/reservations -H 'Content-Type: application/json' \
  -d '{"version":"v1","start_at":"2026-12-07T23:00:00Z","end_at":"2026-12-07T23:30:00Z"}'

curl -s http://localhost:8000/reservations | jq '[.[]|{reservation_id,version,state,sequence}]'

# 取消 r2：立即回到仍有效的 r1；r1 到期后回常规版本
curl -s -X POST http://localhost:8000/reservations/<r2 的 reservation_id>/cancel -d ''
# 重复取消 -> 409；未知 id -> 404
```

### 4. 协调查询跟随生效版本，显式版本固定

```bash
# 不带 version：按查询开始瞬间的生效清单锁定，响应带 effective_source/active_reservation_id
curl -s -X POST http://localhost:8020/queries -H 'Content-Type: application/json' -d '{}' \
  | jq '{version, effective_source, active_reservation_id, status}'
# 显式 version：无视任何预约，始终固定该版本查完（途中换版/换预约不影响）
curl -s -X POST http://localhost:8020/queries -H 'Content-Type: application/json' \
  -d '{"version":"v1"}' | jq '.version'
```

### 5. 原激活入口只动常规版本；保存失败演练

```bash
# 常规指针更新后，若存在有效预约，生效版本仍由预约决定；无预约时才用常规版
curl -s -X POST http://localhost:8000/manifests/v2/activate -d ''
curl -s http://localhost:8000/current-version     # 常规版本（原语义不变）
curl -s http://localhost:8000/manifests/regular   # 常规清单（不看预约）

# 演练“保存失败沿用上次安排”：给 registry 加环境变量 RESERVATION_SIMULATE_SAVE_FAILURE=1
# 此时登记/取消一律 503，且内存与磁盘都维持上次已保存安排；去掉变量重启即恢复
```

## 演示“过滤器延迟构建”的 API 用法

### 1. 过滤器未就绪时查询 —— 自动全量，不漏数据

```bash
curl -s -X POST http://localhost:8020/queries \
  -H 'Content-Type: application/json' -d '{}' | jq '{version, total_rows_returned, shards: [.shards[]|{shard_id,mode,bloom_state,rows_returned}]}'
# => 两个分片 mode=full, bloom_state=not_ready，各回传 1500 行
```

### 2. 触发延迟构建（后台任务，BLOOM_BUILD_DELAY 秒内状态为 building）

```bash
DIGESTS=$(curl -s http://localhost:8000/manifests/current | jq '.image_digests')
for port in 8010 8012; do
  curl -s -X POST http://localhost:$port/bloom/filters \
    -H 'Content-Type: application/json' \
    -d "{\"version\":\"v1\",\"image_digests\":$DIGESTS}"
done
# 构建期间立即查询 => 分片 bloom_state=building，仍自动走 full
curl http://localhost:8010/bloom/filters/v1     # 轮询直到 state=ready
```

### 3. ready 后再查 —— bloom 先筛，回传量大幅下降，命中结果与全量一致

```bash
curl -s -X POST http://localhost:8020/queries -H 'Content-Type: application/json' -d '{}' | jq '.'
# 实测：回传 3000 行 -> 1261 行；协调端剔除 7 行布隆误判后，命中 1254 行，与全量模式完全一致
```

### 4. 途中换版，查询按固定版本执行

```bash
curl -s -X POST http://localhost:8000/manifests/v2/activate -d ''
curl -s -X POST http://localhost:8020/queries -H 'Content-Type: application/json' -d '{}' | jq '.version'          # => v2
curl -s -X POST http://localhost:8020/queries -H 'Content-Type: application/json' -d '{"version":"v1"}' | jq '.version'  # => v1 原版查完
```

### 5. 模拟构建失败 —— 状态 failed，查询自动降级全量

```bash
curl -s -X POST http://localhost:8010/bloom/filters -H 'Content-Type: application/json' \
  -d "{\"version\":\"v2\",\"image_digests\":$DIGESTS,\"simulate_failure\":true}"
curl http://localhost:8010/bloom/filters/v2     # => state=failed, error 含失败原因
```

## API 一览

| 服务 | 方法/路径 | 说明 |
| --- | --- | --- |
| registry | `POST /manifests` | 提交版本化清单（不可变，409 冲突） |
| registry | `GET /manifests/current` | 取当前**生效**清单（有效预约优先，否则常规版） |
| registry | `GET /manifests/regular`、`GET /manifests/{version}` | 取常规清单 / 指定版本清单 |
| registry | `POST /manifests/{version}/activate` | 更新**常规版本**指针（不影响有效预约） |
| registry | `GET /current-version` | 常规版本指针（原语义不变） |
| registry | `POST /reservations` | 登记预约（UTC 半开时段；保存失败 503 且沿用上次安排） |
| registry | `GET /reservations`、`GET /reservations/{id}` | 列出/查看预约（含 scheduled/active/expired/cancelled 状态） |
| registry | `POST /reservations/{id}/cancel` | 取消预约（重复取消 409，未知 id 404，保存失败 503） |
| registry | `GET /schedule` | 当前生效版本 + 下一次实际换版时间与版本（同版交接跳过） |
| shard | `POST /bloom/filters` | 后台构建某版本过滤器（支持 `simulate_failure`） |
| shard | `GET /bloom/filters/{version}` | 构建状态：not_ready/building/ready/failed |
| shard | `POST /query` | 分片查询，ready 走 bloom，否则全量 |
| coordinator | `POST /queries` | 发起协调查询（无版本按生效清单；可带 `version` 固定） |
| coordinator | `GET /schedule` | 透传 registry 的版本视图 |
| coordinator | `GET /queries/{id}`、`GET /queries` | 任务回查（内存存储） |
| 全部 | `GET /health`、`GET /docs` | 健康检查 / OpenAPI |

## 自测

```bash
pip install -r requirements.txt
pytest                          # 29 项：布隆 + 预约纯逻辑 + 全链路 in-process 集成
python3 scripts/demo.py         # 查询链路真实 HTTP 演示（需先起服务）
python3 scripts/demo_reservations.py  # 预约 25 项真实 HTTP 断言（重叠/取消/失败/重启）
```

## 设计说明与余项

- 预约选版逻辑集中在无 FastAPI 依赖的 `app/scheduling.py`：半开区间判定、最后登记优先
  （`registered_at` + 严格递增 `sequence` 两级裁决）、下一次实际换版的事件推演（同版交接跳过），
  均可脱离服务单测。
- 预约持久化为单个 `reservations.json`，临时文件 + `os.replace` 原子改名；登记/取消都是
  “落盘成功才提交”，失败即在锁内回滚，保证保存失败沿用上次安排；损坏文件不阻断启动，
  备份为 `reservations.corrupt-*.json` 后退回空集合。
- 选版是按需计算（无后台定时器）：每次请求依据当前时间与已保存预约即时推导，因此不存在
  时钟漂移或错过换版时刻的问题，重启后天然按当前时间选版。
- 布隆过滤器零第三方依赖（sha256 双哈希），按 n/p 自动计算位数与哈希数；位图 + 元数据
  原子落盘，分片重启自动恢复 ready；损坏文件不阻断启动，退回 not_ready 可重建。
- 协调端任务记录为进程内内存存储，重启清空；生产可换 Redis/数据库。
- 当前全量模式分片回传全部分片行由协调端精确匹配，数据量大时可下沉为分片侧精确匹配后只回传命中行
  （保留 bloom 误判统计字段即可），本次按“协调端按原清单精确匹配”的要求实现。
- 鉴权、TLS、分页/限流未纳入本演示范围。
- 预约集合为单文件全量读写、单 registry 实例下的线程安全设计；多实例横向扩展时需换成
  带事务的共享存储（如数据库行级锁/乐观锁）。预约不做历史清理，过期记录保留供审计，
  数据量大时可加归档任务。
