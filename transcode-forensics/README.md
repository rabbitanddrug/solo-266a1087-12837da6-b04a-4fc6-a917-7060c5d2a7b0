# 转码工作进程取证台（Flask + Docker Compose）

转码队列卡住时，值班员用本页面核对两个工作进程的现场（任务号 / 已转帧数）。
两个样例工作进程随 Docker Compose 启动，持续更新各自的 JSON 状态文件；
页面通过 SIGSTOP/SIGCONT 暂停/恢复进程，完成一轮“停稳后取证”。

## 采集规则（实现语义）

1. **一次只采一轮**：服务端全局轮次锁，进行中的轮次未结束前再次发起返回 409。
2. **计时起点**：从本轮第一条暂停指令发出的时刻 `t0` 起计时，停顿上限覆盖整个轮次。
   本轮开始前就已暂停的进程不重复发 SIGSTOP，其停顿区间从 `t0` 起算。
3. **只采信停稳读数**：两路采集并发、各带独立延时；仅当某路读取瞬间该进程
   在内核中处于 stopped（T 态）时读数才有效，否则该轮判失败、报告作废。
4. **超时即失败**：到达停顿上限立刻判失败并进入恢复流程，**不等待仍在 sleep
   的慢采集线程返回**，迟到结果直接丢弃。
5. **进程退出即失败**：预检、停稳确认、采集验收三个环节均检查存活与 PID 一致性；
   样例由看护脚本自动重新拉起，PID 变更同样判退出，本轮报告作废。
6. **轮末恢复**：无论成败，立即对“本轮亲手暂停且仍存活（PID 未变）”的进程发
   SIGCONT；本轮前就暂停的进程保持暂停。
7. **实际停顿时长**：按进程在本轮时间窗内处于 stopped 的区间求和，页面逐进程展示。

## 自动拉起限额（两路共用）

看护脚本（`workers/supervisor.py`，`entrypoint.sh` 转发）同时看护两路样例进程，
自动拉起遵循以下规则：

1. **共用滚动窗口**：任意连续 `T=RESTART_WINDOW` 秒内，两路合计最多尝试
   `N=RESTART_LIMIT` 次自动拉起；`N` 至少为 2（配置更小会按 2 并记一条配置事件）。
   看护启动时的首次拉起不计入；此后每次因退出而重新拉起都计一次，
   新实例在转出首帧前退出也照计。
2. **公平分配**：两路都在等待名额时，空出的名额优先给“本次故障后尚未重试”
   的一路，其次给窗口内尝试次数更少、等待更久的一路；一路反复退出不会挤掉
   另一路的恢复机会。
3. **只有一路在等**：另一路仍在转码（本实例已转出首帧）时，
   `RESERVE_FOR_RUNNING=0`（默认）可用完余量；`RESERVE_FOR_RUNNING=1` 则至少为
   仍在转码的一路保留最后 1 次名额。
4. **首帧才算恢复**：每次拉起生成新的 `instance_id`，并先删除上一实例的状态
   文件；只有状态文件的 `instance_id` 与当前实例一致、`pid` 一致且
   `frames_done >= 1` 时才判为恢复。上一实例留下的读数永远不算（页面与
   `/api/supervision` 都会注明）。
5. **可观测**：看护状态原子写入 `/data/supervision.json`；页面顶部展示窗口内
   已用次数 / 剩余次数 / 下一名额释放倒计时、每路等待原因（未重试/已重试、
   顺位、保留策略）、首帧判定与首帧前退出累计。
6. **首帧前退出自测**：页面可指定某一路“接下来几次启动都在首帧前退出”
   （写入 `/data/<name>.crash_before_first_frame`，每次拉起原子减一）。

## 目录结构

```
transcode-forensics/
├── docker-compose.yml        # workers + web 两服务，共享 PID 命名空间与数据卷
├── Dockerfile                # 两服务共用镜像
├── web/
│   ├── app.py                # Flask 取证服务（信号、轮次锁、采集/超时/恢复）
│   ├── requirements.txt
│   └── templates/index.html  # 取证页面（原生 JS，700ms 轮询）
├── workers/
│   ├── sample_worker.py      # 样例转码进程：持续写任务号/已转帧数、instance_id
│   ├── supervisor.py         # 两路看护 + 共用自动拉起限额 + 首帧恢复判定
│   └── entrypoint.sh         # 看护入口（转发到 supervisor.py）
├── tests/
│   └── test_supervisor.py    # 看护限额/公平/首帧恢复回归自测（无需 Docker）
└── run-local.sh              # 无 Docker 环境的本机联调入口
```

## Docker Compose 运行

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- `workers` 服务运行两个样例进程，状态与 pid 文件写入共享卷 `/data`。
- `web` 服务通过 `pid: "service:workers"` 共享 PID 命名空间，才能对样例进程
  发 SIGSTOP/SIGCONT；同样挂载 `/data` 读取状态与 pid 文件。
- 页面“模拟进程退出”按钮对样例进程发 SIGKILL，看护脚本在限额内自动拉起，
  用于失败路径演练。
- 限额可用环境变量调整（Compose 已透传）：

```bash
RESTART_LIMIT=3 RESTART_WINDOW=8 RESERVE_FOR_RUNNING=0 docker compose up --build
```

- 看护自测（不依赖 Docker/Flask）：

```bash
python3 tests/test_supervisor.py
```

## 本机无 Docker 联调

```bash
./run-local.sh /tmp/forensics-data   # 默认 8000 端口，PORT 可改
```

## 页面操作

- 每个进程卡片可**暂停 / 恢复 / 模拟进程退出**；轮次进行中手动暂停/恢复会被拒绝。
- 配置**本轮停顿上限**与**两路采集延时**（各自独立，秒）。
- 点击“开始本轮采集”后页面轮询展示：预检状态、读数（仅成功轮）、各进程本轮
  实际停顿时长、轮末恢复动作、带相对时间戳的完整事件流。
- “自动拉起限额”面板展示窗口内已用/剩余次数、下一名额释放倒计时，以及每路
  等待原因、首帧判定（恢复只认本实例首帧）、首帧前退出累计与注入余量；
  可指定某一路接下来几次启动在首帧前退出，配合“模拟进程退出”演练限额。

## API 摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/status` | 两进程现场 + 最近一轮报告 + 看护限额视图 |
| GET | `/api/supervision` | 看护限额、等待原因、首帧恢复判定 |
| POST | `/api/workers/<name>/crash-before-first-frame` | 注入首帧前退出（body: `count`，0 取消） |
| POST | `/api/workers/<name>/pause` `/resume` `/kill` | 手动控制（kill=SIGKILL 演练） |
| POST | `/api/rounds` | 发起一轮（body: `pause_limit`, `delays`） |
| GET | `/api/rounds/<id>` | 查询单轮报告 |
