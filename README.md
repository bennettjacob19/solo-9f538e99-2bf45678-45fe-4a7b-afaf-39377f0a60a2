# 地图瓦片缩略图出图与发版打包服务（对冲调度 + 虚拟 ZIP）

地图发版前需要看整批瓦片的预览图。一个慢任务会拖住出图，本服务用
**FastAPI + 固定数量子进程槽位（默认 2 个）+ Pillow** 实现对冲（hedging）调度：
每个瓦片先跑原任务，满足条件时最多加跑一次副本，谁先出图就交付谁。

发版人员在 `/docs` 先看预览图、再挑几张下载：提交一组作业号即可建 **ZIP 包**，
包内 PNG 以作业号命名；归档不落盘、只存元数据，下载时直接读取现有 PNG，
并支持整包与单段 HTTP Range（含后缀范围）。

## 调度规则

| # | 规则 | 实现位置 |
|---|------|----------|
| 1 | 固定 2 个子进程槽，**进程实际退出（reap 到 returncode）后槽位才释放**；终止中的进程仍占槽 | `manager.py` `_reap` / `_occupied_slots` |
| 2 | 原任务运行**超过该作业设定的对冲阈值仍未出图**、**有空槽**、且**没有排队等待的原任务**时，才加跑一次副本（每块最多一次） | `manager.py` `_plan_duplicate_launches` |
| 3 | 同一块瓦片**只交付首份成功成品**，落盘为作业级唯一文件 `<job_id>.png`，并终止同块其余在跑进程 | `manager.py` `_deliver_first_success` |
| 4 | **所有已启动的尝试都结束仍无成品**才判定作业失败；原任务在阈值前就失败则不会加跑副本 | `manager.py` `_mark_terminal_jobs` |
| 5 | 有新瓦片排队等槽时，**撤掉“原进程仍在运行”的副本**让位（只撤副本，不撤原任务） | `manager.py` `_plan_preemption` |

调度在单一 asyncio 循环、每 100ms 一个 tick 内完成；所有状态变更在
`asyncio.Lock` 保护下进行，子进程创建/信号发送放在锁外。

## 目录结构

```
app/
  tiles.py    # 内置 3x3 地图图块（Pillow 生成 256x256 PNG）
  worker.py   # 子进程入口：sleep 模拟耗时 + Pillow 生成 64x64 缩略图
  manager.py  # 槽位 / 对冲 / 让位 / 首份交付 的调度核心 + 受理时点成品快照
  packages.py # 虚拟 ZIP：STORED 布局元数据、段式读取、单段 Range
  main.py     # FastAPI 路由与 /docs
scripts/
  selftest.py # 端到端自测（标准库，自动拉起 uvicorn）
Dockerfile, docker-compose.yml, requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

环境变量（compose 中可改）：

| 变量 | 默认 | 说明 |
|------|------|------|
| `MAX_SLOTS` | 2 | 子进程槽位数 |
| `HEDGE_THRESHOLD` | 2.0 | 默认对冲阈值（秒），提交时可按瓦片覆盖 |
| `TICK_INTERVAL` | 0.1 | 调度 tick 间隔（秒） |
| `STATIC_DIR` / `OUT_DIR` | /data/static、/data/output | 内置图块与成品目录（compose 卷） |

## API（/docs 可直接操作）

- `GET  /tiles` — 内置图块 ID 列表（tile-0-0 … tile-2-2）
- `GET  /tiles/{tile_id}` — 查看原图
- `POST /jobs` — **提交一批瓦片**，每块可分别设置原任务/副本耗时、模拟失败、对冲阈值
- `GET  /jobs` — 全部作业与每次尝试（original/duplicate）的状态、退出码、耗时、终止原因
- `GET  /jobs/{job_id}` — 单作业详情
- `GET  /jobs/{job_id}/thumbnail` — **下载成品**（仅 succeeded 可下载）
- `POST /packages` — **提交作业号建 ZIP 包**（自动去重；只收录受理时已有的成品）
- `GET  /packages` — 列出本次运行内的所有包（内存态，重启清空）
- `GET  /packages/{package_id}` — 包元数据与条目（预览包内有哪些图）
- `GET  /packages/{package_id}/archive` — **下载 ZIP**，支持 `Range` 单段请求
- `GET  /health`

提交示例：

```bash
curl -X POST http://localhost:8000/jobs -H 'Content-Type: application/json' -d '{
  "tiles": [
    {"tile_id": "tile-0-0", "original_duration": 5, "original_fail": true,
     "duplicate_duration": 1, "hedge_threshold": 2},
    {"tile_id": "tile-1-0", "original_duration": 0.5}
  ]
}'
```

尝试状态：`running / stopping / succeeded / failed / killed`；
作业状态：`pending / running / succeeded / failed`。

## 发版打包（虚拟 ZIP + Range）

发版流程：先在 `GET /jobs`（或 `/jobs/{id}/thumbnail`）确认哪些作业已出图，
再调 `POST /packages` 提交作业号。

```bash
curl -X POST http://localhost:8000/packages -H 'Content-Type: application/json' \
  -d '{"job_ids": ["<job_id_a>", "<job_id_b>"]}'
# 返回 package_id、条目（file_name=<job_id>.png、size、crc32、header_offset）、
# not_ready（受理时尚无成品的作业）与 unknown_job_ids
```

| 规则 | 实现方式 |
|------|----------|
| 只收录**受理时已有**的成品；尚无成品提示未就绪 | `JobManager.product_snapshot` 在调度锁内定案快照；一个成品都没有时返回 **409**，不建空包；部分就绪则正常建包并在 `not_ready` 列出其余 |
| 晚到成品可另建包收录 | 包是不可变快照，作业稍后出图后再次 `POST /packages` 即生成新包，旧包字节不变 |
| 包内 PNG 以作业号命名 | 条目名固定为 `<job_id>.png` |
| 同一包地址在本次运行内对应同一份字节 | 包只存内存元数据；成品 PNG 由调度器原子改名交付且之后不再改写，每次下载按同一布局重建，字节确定（自测 T7.8 校验） |
| ZIP 不压缩 | 全部条目 `compress_type=STORED`（压缩方式字段为 0） |
| 归档只存元数据、直接读现有 PNG | `packages.py` 只记录 PNG 路径/大小/CRC32/偏移，**不复制 PNG、不落盘 zip**；输出目录里只有 PNG |
| 整包与单段 Range（含后缀范围） | `GET /packages/{id}/archive`：无 Range 返回 200 整包；`bytes=a-b`、`bytes=a-`、`bytes=-N` 返回 206 与 `Content-Range`；越界/多段/非 bytes 单位返回 416 |
| 范围请求只读覆盖到的 PNG 字节 | 归档按“段”布局（内存头尾段 + PNG 文件段），读取时只对覆盖区间内的文件段 `open/seek/read`，区间外字节不触碰 |
| 建包期间出图与单图下载照常 | 快照在锁内只做字典定案，CRC/布局计算经 `asyncio.to_thread` 在锁外执行，不阻塞调度 tick |

Range 试用（`/docs` 的 archive 接口可直接填 `Range` 请求头）：

```bash
BASE=http://localhost:8000/packages/<package_id>/archive
curl -H 'Range: bytes=0-99'      -i "$BASE"   # 前缀
curl -H 'Range: bytes=100-'      -i "$BASE"   # 开放范围
curl -H 'Range: bytes=-200'      -i "$BASE"   # 后缀范围（末尾中央目录/EOCD）
curl -H 'Range: bytes=3700-3760' -i "$BASE"   # 跨条目读取
```

## 本地自测（无 Docker 时）

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python scripts/selftest.py
```

## 设计说明 / 边界行为

- worker 先 sleep 模拟处理、再用 Pillow 出图；`--fail` 时以退出码 2 结束且不写文件。
- 成品先写临时文件再 `os.replace` 原子改名；首份成功后，其他尝试即便也写了文件也会被清理。
- 被终止的进程进入 `stopping`，**只有 reap 到实际退出才变为 `killed` 并释放槽位**。
- 若一个 tick 内同时存在排队作业和可撤副本：先让位、再启动排队原任务、最后才评估副本，
  因此队列非空时永远不会启动新副本。
- 包为**本次服务运行内的内存态**：重启后包注册表清空（PNG 成品仍在输出卷里，可重新建包）。
- ZIP 固定 DOS 时间戳、无 extra/comment 字段，布局完全由快照内容决定，保证同包字节确定。
- 建包时会顺序读一遍收录的 PNG 以核算 CRC32/大小（仅一次、不缓存内容）；真正下载时
  全量/范围读取都直接作用于现有 PNG，归档本身不占磁盘。
- 若下载时源 PNG 已被外部删除，返回 410 并列出缺失文件（正常调度流程不会发生）。
- 单段限制：多段 `Range`（含逗号）按 416 处理，不做 multipart/byteranges 响应。
