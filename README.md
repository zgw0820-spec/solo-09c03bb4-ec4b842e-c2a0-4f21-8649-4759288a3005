# MPI_Ibarrier / MPI_Wait 调用计划卡点演练与中断恢复规划服务

MPI 作业上线前，用本服务读入**通信组成员表**和**每个 rank 的调用顺序文件**，
按 MPI 非阻塞语义做一次离线演练，定位计划第一次无法再推进时：

- 卡在哪个 rank 的**哪一文件行**、哪个**通信组**、哪个**轮次**；
- **互等环**（等待图上的强连通分量，标注是否跨组）；
- 已经执行完自身计划、却缺席该轮发起的成员；
- 以及**实际读取的调用条数** `calls_read`。

MPI 作业中断后，值班员可调用**恢复规划 API**（`POST /api/recovery/plan`），
在沿用原 JSON 的通信组和调用计划之外，再附各 rank 已落盘的快照位置
（以已执行的调用数表示），服务为每个 rank 选出**能一起恢复的最晚快照**，
并生成可直接提交给原分析 API 的**续跑请求**。

## 语义模型

| 规则 | 实现方式 |
| --- | --- |
| 句柄只在本 rank 内有效 | 每个 rank 独立维护 `handle -> (group, round)` 表；同名句柄在不同 rank 互不影响；跨 rank 引用直接 422 |
| 同组按各成员发起次序配对 | rank 对组 `G` 第 *k* 次发起 `IBARRIER`，即与其他成员对 `G` 的第 *k* 次发起同属第 *k* 轮，与全局到达顺序无关 |
| 发起后可继续执行 | `IBARRIER` 不阻塞，rank 一路执行到下一条 `WAIT` 或计划结束 |
| 等待句柄须等齐同轮成员 | 某轮 `G` 的全部组成员都已发起时，该轮 barrier 完成，所有等待它的 `WAIT` 同时唤醒 |
| 推进到无法再走 | 主循环“发起 → 完成判定 → 唤醒”一轮无任何进展即停止；仍有 rank 在等待即为 `deadlock` |

## 文件格式

成员表 `groups.txt`（`#` 起始为注释）：

```text
G0: r0, r1
G1: r1, r2
```

每个 rank 一个文件，文件名必须是 `rank_<id>.txt`：

```text
IBARRIER G0 h0     # 别名 MPI_Ibarrier；参数：通信组、本 rank 内的句柄名
WAIT h0            # 别名 MPI_Wait；参数：先前发起得到的句柄
```

物理行号从 1 开始，报告中的 `line` 即 `WAIT` 在该文件中的物理行号；
空行和纯注释行不计入调用条数。

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://localhost:8000 ，样例数据挂在容器 /data/samples
curl http://localhost:8000/health
```

容器内置健康检查；`./samples` 以只读方式挂载到 `/data/samples`，
目录入口只能访问环境变量 `MPI_DATA_ROOT`（默认 `/data`）下的路径，越界访问返回 400。
恢复规划演示请求位于 `samples/recovery-demo/`，随镜像与挂载一并提供。

## API

| 方法/路径 | 入口形式 |
| --- | --- |
| `POST /api/analyze` | JSON：直接提交成员表与各 rank 调用数组（数组下标即行号） |
| `POST /api/analyze/files` | multipart：上传 `groups.txt` 与若干 `rank_<id>.txt` |
| `POST /api/analyze/dir` | 表单 `path=<子目录>`：读取 `MPI_DATA_ROOT` 下目录中的文件 |
| `POST /api/recovery/plan` | JSON：原分析请求体 + `snapshots`（各 rank 已落盘快照位置） |
| `GET /health` | 健康检查 |

交互式文档：`http://localhost:8000/docs`。

### 样例 1：正常推进（completed）

```bash
curl -s -X POST http://localhost:8000/api/analyze/dir -F path=samples/normal
```

实测响应（节选）：

```json
{
  "status": "completed",
  "calls_read": 8,
  "blocked": [],
  "cycles": [],
  "absent_finished": []
}
```

等价 JSON 调用：

```bash
curl -s -X POST http://localhost:8000/api/analyze \
  -H 'Content-Type: application/json' \
  -d '{"groups": {"G0": ["r0", "r1"]},
       "plans": {
         "r0": [{"type": "IBARRIER", "group": "G0", "handle": "h0"},
                {"type": "WAIT", "handle": "h0"}],
         "r1": [{"type": "MPI_Ibarrier", "group": "G0", "handle": "h0"},
                {"type": "MPI_Wait", "handle": "h0"}]}}'
```

### 样例 2：跨组互等环（deadlock）

三个组 `G0(r0,r1)`、`G1(r1,r2)`、`G2(r2,r0)`，每个 rank 发起一轮后等待下一个人，
形成 `r0 -> r1 -> r2 -> r0` 的跨组环。

```bash
curl -s -X POST http://localhost:8000/api/analyze/files \
  -F groups_file=@samples/cross-group/groups.txt \
  -F rank_files=@samples/cross-group/rank_r0.txt \
  -F rank_files=@samples/cross-group/rank_r1.txt \
  -F rank_files=@samples/cross-group/rank_r2.txt
```

实测响应（节选，完整字段见 `samples/` 与 `scripts/selfcheck.py` 输出）：

```json
{
  "status": "deadlock",
  "calls_read": 12,
  "blocked": [
    {"rank": "r0", "line": 3, "handle": "h0", "group": "G0", "round": 1,
     "missing_members": ["r1"], "missing_waiting": ["r1"], "missing_finished": []},
    {"rank": "r1", "line": 3, "handle": "h0", "group": "G1", "round": 1,
     "missing_members": ["r2"], "missing_waiting": ["r2"], "missing_finished": []},
    {"rank": "r2", "line": 3, "handle": "h0", "group": "G2", "round": 1,
     "missing_members": ["r0"], "missing_waiting": ["r0"], "missing_finished": []}
  ],
  "cycles": [{
    "nodes": ["r0", "r1", "r2"],
    "edges": [
      {"from_rank": "r0", "to_rank": "r1", "group": "G0", "round": 1},
      {"from_rank": "r1", "to_rank": "r2", "group": "G1", "round": 1},
      {"from_rank": "r2", "to_rank": "r0", "group": "G2", "round": 1}
    ],
    "cross_group": true
  }],
  "absent_finished": []
}
```

### 样例 3：遗漏发起（deadlock，无环）

`G0(r0,r1)`，r1 计划为空：它一启动就“执行完计划”，永远不会发起第 1 轮，
r0 在第 2 行 `WAIT h0` 永久等待。

```bash
curl -s -X POST http://localhost:8000/api/analyze/dir -F path=samples/missing-initiator
```

实测响应（节选）：

```json
{
  "status": "deadlock",
  "calls_read": 2,
  "blocked": [{
    "rank": "r0", "line": 2, "handle": "h0", "group": "G0", "round": 1,
    "missing_members": ["r1"], "missing_waiting": [], "missing_finished": ["r1"]
  }],
  "cycles": [],
  "absent_finished": [{"group": "G0", "round": 1, "members": ["r1"]}]
}
```

输入错误（未知组、非组成员发起、重复/未定义句柄、非法调用等）返回
`HTTP 422`，并在 `detail` 中带 `rank` 与物理 `line`，例如：

```json
{"detail": {"error": "WAIT 引用了本 rank 未定义的句柄 'ghost'",
             "source": "json rank r0", "rank": "r0", "line": 1}}
```

## 响应字段说明

| 字段 | 含义 |
| --- | --- |
| `status` | `completed`（全部 rank 跑完）或 `deadlock`（存在无法推进的 WAIT） |
| `calls_read` | 实际读取并解析的调用条数（IBARRIER+WAIT，空行/注释不计） |
| `blocked[]` | 每个卡住的 rank：文件行 `line`、句柄、组 `group`、轮次 `round`、缺席成员及其分类 |
| `wait_for_edges[]` | 等待图边：等待者 -> 同样在等待中的缺席成员 |
| `cycles[]` | 互等环（Tarjan SCC，节点数 ≥2），`cross_group=true` 表示跨组互等 |
| `absent_finished[]` | 已执行完自身计划却缺席某轮发起的成员，按组/轮次聚合 |
| `barriers[]` | 每个已发起轮次的发起人、成员名单与是否完成 |
| `ranks[]` | 每个 rank 的调用总数、已执行条数、状态与卡点信息 |

## 中断恢复规划：`POST /api/recovery/plan`

### 规划规则

| 规则 | 实现方式 |
| --- | --- |
| 快照以已执行调用数表示 | `snapshots` 给出每个 rank 可用的计划前缀长度（0 = 从头恢复）；位置 0 永远合法 |
| 快照前发起的请求必须都已等完 | 前缀中每个 `IBARRIER` 句柄的 `WAIT` 也必须在前缀内，否则该位置判为非法（存在在途请求），记入 `invalid_snapshots` 且不参与选择；越界/负值同样按非法位置处理 |
| 同组轮数必须一致 | 合法快照前对组 G 的 `IBARRIER` 发起数即该 rank 在 G 上完成的轮数；同组所有成员该计数必须相等 |
| 选能一起恢复的最晚快照 | 共享通信组把 rank 连成连通分量；各 rank 从最新可用快照出发，反复把超过“组共同轮数上限”的成员回退到满足所有相邻组上限的最新快照，直到全分量达成一致。该不动点是分量级最大可行点，已执行调用总数最大（随机用例与暴力枚举对照验证） |
| 续跑只跑未完成部分 | 续跑计划取快照后的调用后缀；后缀 `WAIT` 若引用快照前已等完的句柄（恢复后是空等），从续跑计划剔除并在 `dropped_waits` 中标注原行号 |
| 无解只报受影响方 | 找不到共同恢复点时仅返回 `affected_ranks` / `affected_groups` 及原因，不返回快照与续跑计划 |
| 输入错误仍为 422 | 原计划本身非法（未知组、坏句柄等）沿用原校验链，返回带 `rank`/`line` 的 422；快照引用了不存在的 rank 同样 422 |

### 请求体

在原 `/api/analyze` 请求体（`groups` + `plans`）之外增加 `snapshots`：

```json
{
  "groups": {"G0": ["r0", "r1"], "G1": ["r1", "r2"]},
  "plans": { "r0": [ ... 原计划，数组下标即行号 ... ] },
  "snapshots": {"r0": [2], "r1": [4, 8], "r2": [2, 4]}
}
```

单个 rank 可以有上千个快照位置：预处理对计划做一次 O(n) 扫描得到各前缀的
合法性与组轮数向量，回退时用二分查找落点，整体开销与快照数量近似线性。

### 成功响应（`status="recoverable"`）

| 字段 | 含义 |
| --- | --- |
| `selected_snapshots[rank].executed_calls` | 选中的快照位置（已执行调用数） |
| `selected_snapshots[rank].completed_rounds` | 快照前在各通信组完成的轮数 |
| `continuation` | 与 `/api/analyze` 请求体同构，可直接 POST；每条调用额外带原行号 `line`（分析入口自动忽略额外字段） |
| `dropped_waits[rank][]` | 被剔除的空等 `WAIT`：原行号、句柄、组/轮次与原因 |
| `fallback_trace[]` | 每一步回退：rank、触发组、`from_snapshot -> to_snapshot` 与原因 |
| `invalid_snapshots[rank][]` | 被判非法的快照位置及原因（在途请求、越界、负值） |
| `summary` | rank 数、续跑调用总数、剔除 WAIT 数、回退步数 |

### 无解响应（`status="no_recovery_point"`）

只含 `affected_ranks`（rank + 原因，并附该 rank 实际可用的快照与轮数向量）、
`affected_groups`（受牵连的通信组 + 原因）与 `invalid_snapshots`。

### 演示（`samples/recovery-demo/`，脚本 `scripts/recovery_demo.sh`）

```bash
# 服务启动后：
bash scripts/recovery_demo.sh
```

1. **跨组级联回退** `cross-group-fallback.json`：`G0(r0,r1)`、`G1(r1,r2)`，
   r0 只能停在 G0 第 1 轮后；r1 先随 G0 从快照 8 回退到 4，再沿 G1 把 r2
   从 4 拉回到 2。脚本会把返回的 `continuation` 直接回提 `/api/analyze`，
   实测 `status=completed`、`calls_read=8`。
2. **无解** `no-recovery-point.json`：r0 只有第 1 轮后的快照，r1 只落盘了
   两轮全完成的快照且没有可回退的中间点，返回受影响 rank r1 与组 G0。
3. **非法快照 + 空等 WAIT 剔除** `dropped-wait.json`：位置 4 的快照有在途
   请求被判非法；后缀第 4 行重复 `WAIT h0`（h0 快照前已等完）被剔除。

## 本地开发与自测（无 Docker 时）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt   # 若系统缺 pip，可先用 get-pip.py 引导
.venv/bin/python -m pytest tests/ -v             # 25 个用例：演练引擎、恢复规划、API 入口与错误路径
.venv/bin/python scripts/selfcheck.py            # 不依赖 pytest，直接演练 3 个分析场景 + 3 个恢复场景
MPI_DATA_ROOT=. .venv/bin/python -m uvicorn app.main:app --port 8000
# 此时目录入口的 path 与容器内一致，使用 samples/normal、samples/cross-group 等
```

## 目录结构

```text
app/engine.py        纯 Python 演练引擎（解析、推进、Tarjan 互等环、报告）
app/recovery.py      恢复规划引擎（快照合法性、组轮次对齐、最晚快照回退、续跑裁剪）
app/main.py          FastAPI：JSON / multipart / 数据目录三个分析入口 + 恢复规划入口
samples/             三类分析场景 + recovery-demo/ 三个恢复规划演示请求
tests/               pytest 自测（25 用例，含恢复规划的随机暴力对照与上千快照规模用例）
scripts/selfcheck.py 独立自检脚本（分析 + 恢复共 6 个场景）
scripts/recovery_demo.sh 恢复规划 API 演示（跨组回退、无解、空等 WAIT 剔除）
Dockerfile, docker-compose.yml, requirements*.txt
```
