# Click Lake Erasure API

面向广告数据分析的点击数据湖服务：按日追加上传点击 CSV、本地 Parquet 存储、按日下载，
并支持 GDPR 风格的用户数据清除（erasure）——受理后立即拦截该用户的新数据，后台重写
受影响文件，完成后永久拦截。

内置**会话物化**用于广告归因：按用户与 UTC 时间跨日归并已入湖点击，相邻点击间隔超过
30 分钟才切分会话，物化结果版本化落盘，供查询接口读取。

技术栈：**FastAPI + PyArrow + SQLite**（SQLite 作为状态库，Parquet 作为数据湖格式）。

## 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
```

服务监听 `http://localhost:8000`，交互式文档见 `http://localhost:8000/docs`。
数据与状态持久化在命名卷 `clicklake-data` 中。

### 本地开发

```bash
pip install -r requirements-dev.txt
export DATA_DIR=./data STATE_DIR=./state
uvicorn --factory app.main:create_app --reload
```

### 运行测试

```bash
python -m pytest tests/ -q
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/upload/{date}` | 上传当日点击 CSV（multipart 文件字段 `file`），返回接收/拦截/入库行数 |
| `GET` | `/dates` | 列出所有日期（文件数、行数、是否受限） |
| `GET` | `/dates/{date}/download?format=csv\|parquet` | 按日下载；日期受限时返回 `409` |
| `GET` | `/users/{user_id}/sessions` | 查询该用户当前版本的物化会话；无会话（含已清除用户）返回 `404` |
| `POST` | `/erasure` | 提交清除请求 `{"user_id": "..."}`（幂等，重复提交返回同一任务） |
| `GET` | `/erasure/{task_id}` | 查询清除进度 |
| `GET` | `/erasure?user_id=...` | 列出清除任务 |
| `GET` | `/health` | 健康检查 |

### 上传 CSV 格式

表头必须包含 `user_id,page,timestamp`（额外列被忽略）。时间戳支持 ISO-8601
（建议带 `Z` 或时区偏移）与 Unix 秒，统一归一化为 UTC 存储。

```bash
curl -X POST -F "file=@clicks.csv" http://localhost:8000/upload/2026-11-01
# {"date":"2026-11-01","received":4,"invalid":0,"blocked":1,"stored":3,"file_id":"..."}
```

- `received`：CSV 数据行总数；`invalid`：格式非法被跳过的行数
- `blocked`：因清除请求被拦截（未写入）的行数；`stored`：实际入库行数

### 清除流程

```bash
curl -X POST -H "Content-Type: application/json" \
     -d '{"user_id":"alice"}' http://localhost:8000/erasure
# 201 Created（重复提交返回 200 与同一 task_id）

curl http://localhost:8000/erasure/<task_id>
# {"status":"processing","files_total":2,"files_done":1,"restricted_dates":["2026-11-01"],...}
```

任务状态机：`pending → processing → completed`，失败时为 `failed`（自动重试，重启后继续）。

## 会话物化（广告归因）

判断落地页与后续页面是否属于同一次访问：每次上传入库成功后，服务按用户把**所有已入湖
点击**（跨日、按 UTC 时间排序）归并为会话并物化落盘；相邻点击间隔**超过 30 分钟**才
开启新会话（恰好 30 分钟仍属同一会话）。同刻点击与完全重复的点击都保留在页面序列中。

```bash
curl http://localhost:8000/users/alice/sessions
# {"user_id":"alice","version":2,"sessions":[
#   {"start":"2026-11-01T10:00:00+00:00","end":"2026-11-01T10:50:00+00:00",
#    "pages":["/landing","/pricing","/checkout"],"clicks":3}]}
```

语义保证：

- **迟到点击合并会话**：迟到点击成功上传后，原本分开的会话可能被并入同一次访问；
  版本号随每次重建递增。
- **单版本可见**：每个用户在 SQLite 中只登记一个当前版本，会话文件按版本命名
  （`sessions-v<N>.json`）。查询永远只读到某一版的完整会话，不会旧段、新段并存。
- **失败不变**：物化写盘或登记失败时，已发布版本保持不动（上传本身不受影响，点击
  仍在湖中）；该用户被标记为待重建，重启后自动补齐，使会话与实际入湖数据重新一致。
- **清除联动**：受理用户清除的同一事务内即隐藏其全部会话（查询返回 `404`），并删除
  物化文件；该用户被永久拦截，后续上传不会重建其会话。其他用户的会话与按日下载不受
  影响。
- **重启一致**：启动时清理孤儿会话文件，并重放所有"已入湖但物化未提交"的用户。

## 清除语义（保证）

- **立即拦截**：请求受理的同一事务内，该用户即进入拦截集合；之后提交的上传直接丢弃其记录。
- **在途上传不写回**：上传的"过滤 → 写 Parquet → 提交状态"与"受理清除"在同一把提交锁下
  完成，两种操作的临界区不会交错，因此在途上传不可能把被清除用户的数据写回。
- **下载限制**：含该用户的日期在任务完成前暂停新下载（旧链接同样 `409`）；已开始的下载
  在日期锁保护下读取完数据后再响应，可正常结束；其他日期的导入与下载不受影响。
- **完成标准**：后台逐个重写受影响文件（tmp + fsync + 原子 rename），删除含目标数据的旧
  文件后才标记完成；其他用户记录完整保留。
- **交错安全**：单一后台 worker 顺序处理任务；文件被重写时，其他任务的待处理记录在
  同一事务内被重定向到新文件，多个清除与导入交错不会漏删、复活或丢失他人记录。
  完成前还有一次全量校验扫描作为兜底。
- **失败与重启**：写盘失败时任务进入 `failed` 并自动重试，期间拦截与日期限制保持有效；
  进程重启后恢复所有未完成任务，并清理临时文件、孤儿文件与未完成的删除。
- **幂等与永久拦截**：每个用户终生对应同一任务（`user_id` 唯一约束），重复提交返回同一
  任务；任务行永不删除，因此完成后该用户被永久拦截。

## 数据布局

```
data/
  date=2026-11-01/
    part-<file_id>.parquet      # 每次上传追加一个 part 文件
  sessions/
    u-<sha256(user_id)>/
      sessions-v<N>.json        # 某用户第 N 版的物化会话（仅当前版本被登记）
state/
  erasure.db                    # SQLite：文件清单、任务、限制日期、用户-日期索引、会话版本登记
```

Parquet schema：`user_id: string, page: string, ts: timestamp[us, tz=UTC]`。

## 配置（环境变量）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | `./data` | Parquet 数据目录 |
| `STATE_DIR` | `./state` | SQLite 状态目录 |
| `ERASURE_RETRY_DELAY` | `5` | 失败任务重试间隔（秒） |
| `ERASURE_WORKER_POLL` | `0.2` | 后台 worker 轮询间隔（秒） |
