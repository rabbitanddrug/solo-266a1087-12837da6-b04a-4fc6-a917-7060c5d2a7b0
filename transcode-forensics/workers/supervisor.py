#!/usr/bin/env python3
"""看护两个样例转码进程，并执行两路共用的自动拉起限额。

看护规则（与需求逐条对应）：

1. **共用滚动窗口限额**：任意连续 ``RESTART_WINDOW`` 秒内，两路样例进程的
   自动拉起尝试合计最多 ``RESTART_LIMIT`` 次（``RESTART_LIMIT`` 至少为 2）。
   每次自动拉起即计一次；新实例在首帧前退出也照计。看护脚本启动时的首次
   拉起不计入限额，之后所有因进程退出而发生的重新拉起都计入。
2. **公平分配**：两路都在等待名额时，空出的名额优先给“本次故障后尚未重试”
   的一路；其次给窗口内尝试次数较少的一路，最后按等待开始时间先到先得。
   这样一路反复退出不会把另一路的恢复机会抢光。
3. **保留策略**：只有一路在等待、另一路仍在转码（已跑出首帧）时，
   ``RESERVE_FOR_RUNNING=0``（默认）允许用完余量；``=1`` 时至少为仍在转码的
   一路保留 1 次名额。
4. **首帧才算恢复**：每次拉起都会生成新的 ``instance_id``。只有状态文件里的
   ``instance_id`` 与本次实例一致、且 ``frames_done >= 1``（已转出首帧）时，
   才把该路标记为恢复；上一实例留下的状态文件永远不算数（拉起时还会删除旧
   状态文件，读取时也要求 instance_id 匹配）。

看护状态以原子替换方式写入 ``$FORENSICS_DATA_DIR/supervision.json``，供网页
展示窗口内已用次数、各路等待原因与首帧前退出注入余量。首帧前退出注入由页面
写入 ``$FORENSICS_DATA_DIR/<name>.crash_before_first_frame``，本脚本每次拉起
该路时读取并在成功启动后原子减一。
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from typing import Optional

DATA_DIR = os.environ.get("FORENSICS_DATA_DIR", "/data")
WORKER_NAMES = os.environ.get("WORKER_NAMES", "worker1 worker2").split()
WORKER_SCRIPT = os.environ.get("WORKER_SCRIPT", "/opt/workers/sample_worker.py")
WORKER_INTERVAL = os.environ.get("WORKER_INTERVAL", "0.2")

TICK_SECONDS = 0.2
MAX_EVENTS = 200


def _read_env_number(name: str, default: float, cast=float) -> float:
    try:
        return cast(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _read_env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "1" if default else "0").strip().lower()
    return raw in {"1", "true", "yes", "on"}


RESTART_LIMIT = int(_read_env_number("RESTART_LIMIT", 3, int))
RESTART_WINDOW = _read_env_number("RESTART_WINDOW", 8.0, float)
RESERVE_FOR_RUNNING = _read_env_bool("RESERVE_FOR_RUNNING", False)

# 配置下限：N 至少为 2；窗口至少 1 秒。非法配置按边界值处理并记录事件。
if RESTART_LIMIT < 2:
    RESTART_LIMIT = 2
    _CONFIG_WARNINGS = ["RESTART_LIMIT 低于下限 2，已按 2 处理"]
else:
    _CONFIG_WARNINGS = []
if RESTART_WINDOW < 1.0:
    RESTART_WINDOW = 1.0
    _CONFIG_WARNINGS.append("RESTART_WINDOW 低于下限 1s，已按 1s 处理")

SUPERVISION_PATH = os.path.join(DATA_DIR, "supervision.json")
# 拉起脚本：容器内为 /opt/workers/sample_worker.py；本机联调由 run-local.sh 注入
if not os.path.isfile(WORKER_SCRIPT):
    _here = os.path.dirname(os.path.abspath(__file__))
    WORKER_SCRIPT = os.path.join(_here, "sample_worker.py")

_running = True


# --------------------------------------------------------------------------- #
# 文件与进程工具
# --------------------------------------------------------------------------- #
def _pid_file(name: str) -> str:
    return os.path.join(DATA_DIR, f"{name}.pid")


def _state_file(name: str) -> str:
    return os.path.join(DATA_DIR, f"{name}.json")


def _injection_file(name: str) -> str:
    return os.path.join(DATA_DIR, f"{name}.crash_before_first_frame")


def atomic_write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path) or DATA_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".supervisor-", dir=os.path.dirname(path) or DATA_DIR)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: str) -> Optional[dict]:
    try:
        with open(path, "r") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_injection(name: str) -> int:
    try:
        with open(_injection_file(name), "r") as fh:
            return max(0, int(fh.read().strip() or "0"))
    except (OSError, ValueError):
        return 0


def decrement_injection(name: str) -> None:
    """成功拉起一个实例后原子减一；页面可随时重新覆盖该文件。"""
    try:
        current = read_injection(name)
        if current > 0:
            atomic_write(_injection_file(name), f"{current - 1}\n")
    except OSError:
        pass


def process_state(pid: Optional[int]) -> str:
    """返回 running / stopped / exited；僵尸进程视同退出。"""
    if pid is None:
        return "exited"
    try:
        with open(f"/proc/{pid}/stat", "r") as fh:
            stat = fh.read()
    except OSError:
        return "exited"
    rest = stat[stat.rfind(")") + 2:].split()
    if not rest:
        return "exited"
    if rest[0] == "T":
        return "stopped"
    if rest[0] == "Z":
        return "exited"
    return "running"


# --------------------------------------------------------------------------- #
# 看护状态
# --------------------------------------------------------------------------- #
@dataclass
class Worker:
    name: str
    proc: Optional[subprocess.Popen] = None
    pid: Optional[int] = None
    phase: str = "waiting"          # running / starting / waiting
    instance_id: Optional[str] = None
    spawn_mono: Optional[float] = None
    spawn_wall: Optional[float] = None
    spawn_counted: bool = False          # 本次实例拉起是否计入共用限额
    # 当前这次“故障”自首次崩溃起持续到新实例跑出首帧为止
    fault_active: bool = False
    retried_since_fault: bool = False
    waiting_since: Optional[float] = None
    first_frame_at: Optional[float] = None   # epoch 秒
    last_exit_code: Optional[int] = None
    exit_before_first_frame_total: int = 0
    waiting_reason: str = ""
    attempts_in_window: int = 0


WORKERS: dict[str, Worker] = {n: Worker(name=n) for n in WORKER_NAMES}
# 每次自动拉起尝试：mono 用于滚动窗口，wall/name 用于页面展示
ATTEMPTS: list[dict] = []
EVENTS: list[dict] = []


def event(message: str) -> None:
    stamp = time.time()
    EVENTS.append({"at": stamp, "message": message})
    del EVENTS[:-MAX_EVENTS]
    print(time.strftime("%H:%M:%S", time.localtime(stamp)) + " " + message,
          flush=True)


def _instance_has_first_frame(w: Worker) -> bool:
    """仅当状态文件属于本实例且已转出首帧时才为真。"""
    state = read_json(_state_file(w.name))
    if not state or w.instance_id is None or w.pid is None:
        return False
    return (
        state.get("instance_id") == w.instance_id
        and state.get("pid") == w.pid
        and int(state.get("frames_done", 0) or 0) >= 1
    )


def spawn(w: Worker, *, initial: bool) -> bool:
    """拉起一个实例。initial=True 时不计入共用限额。"""
    crash_before_first_frame = read_injection(w.name) > 0
    instance_id = f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"

    # 上一实例留下的状态文件一律作废：新实例只有写出自己的首帧才算恢复
    try:
        os.unlink(_state_file(w.name))
    except FileNotFoundError:
        pass
    except OSError as exc:
        event(f"{w.name} 旧状态文件无法删除：{exc}")

    env = dict(os.environ)
    env["WORKER_NAME"] = w.name
    env["FORENSICS_DATA_DIR"] = DATA_DIR
    env["WORKER_INTERVAL"] = WORKER_INTERVAL
    env["WORKER_INSTANCE_ID"] = instance_id
    if crash_before_first_frame:
        env["WORKER_CRASH_BEFORE_FIRST_FRAME"] = "1"
    else:
        env.pop("WORKER_CRASH_BEFORE_FIRST_FRAME", None)

    try:
        proc = subprocess.Popen(
            [sys.executable, "-u", WORKER_SCRIPT],
            env=env,
        )
    except OSError as exc:
        w.phase = "waiting"
        w.proc = None
        w.pid = None
        w.instance_id = None
        w.waiting_since = w.waiting_since or time.monotonic()
        w.fault_active = True
        if not initial:
            w.retried_since_fault = True
        w.waiting_reason = f"拉起失败：{exc}"
        event(f"{w.name} 拉起失败：{exc}")
        return False

    w.proc = proc
    w.pid = proc.pid
    w.instance_id = instance_id
    w.phase = "starting"
    w.spawn_mono = time.monotonic()
    w.spawn_wall = time.time()
    w.first_frame_at = None
    w.last_exit_code = None
    w.waiting_since = None
    w.waiting_reason = "已拉起，等待新实例转出首帧"
    w.spawn_counted = not initial
    if not initial:
        ATTEMPTS.append({
            "mono": w.spawn_mono,
            "wall": w.spawn_wall,
            "name": w.name,
            "crash_before_first_frame": crash_before_first_frame,
        })
        w.retried_since_fault = True
    else:
        w.fault_active = False
        w.retried_since_fault = False

    # 由看护脚本立即写 pid 文件，页面/健康检查不必等子进程自己落盘
    try:
        atomic_write(_pid_file(w.name), f"{proc.pid}\n")
    except OSError as exc:
        event(f"{w.name} pid 文件写入失败：{exc}")

    if crash_before_first_frame:
        decrement_injection(w.name)
        event(f"{w.name} 拉起新实例 pid={proc.pid}（已排定本次首帧前退出）")
    else:
        event(f"{w.name} 拉起新实例 pid={proc.pid}"
              f"{'（首次启动，不计限额）' if initial else '（计入自动拉起限额）'}")

    return True


def handle_first_frames() -> None:
    for w in WORKERS.values():
        if w.proc is None:
            continue
        if not _instance_has_first_frame(w):
            continue
        first_frame = time.time()
        if w.phase == "starting":
            w.phase = "running"
            w.fault_active = False
            w.retried_since_fault = False
            w.waiting_reason = ""
            event(f"{w.name} 新实例 pid={w.pid} 已转出首帧，判定恢复")
        elif w.first_frame_at is not None:
            continue
        w.first_frame_at = first_frame


def handle_exits() -> None:
    for w in WORKERS.values():
        if w.proc is None:
            continue
        code = w.proc.poll()
        if code is None:
            continue

        old_pid = w.pid
        # 退出瞬间再核对一次状态文件：覆盖“刚写出首帧就退出、看护尚未标记”的窗口
        had_first_frame = (
            w.first_frame_at is not None or _instance_has_first_frame(w)
        )
        counted = w.spawn_counted
        w.proc = None
        w.pid = None
        w.instance_id = None
        w.spawn_mono = None
        w.spawn_counted = False
        w.phase = "waiting"
        w.waiting_since = time.monotonic()
        w.last_exit_code = code
        w.fault_active = True
        w.first_frame_at = None
        if not had_first_frame:
            w.exit_before_first_frame_total += 1
            w.waiting_reason = "新实例首帧前退出，等待名额"
            tried = "已消耗一次自动拉起尝试" if counted else "首次启动不计限额"
            # 首帧前退出时 retried_since_fault 保持原值：
            # 若刚才那次拉起是自动重试，则本次故障已经重试过；首次启动则还没有。
            event(f"{w.name} 新实例 pid={old_pid} 首帧前退出"
                  f"（code={code}，{tried}），本次故障仍未恢复")
        else:
            # 已转出首帧后才退出 → 这是一次新的故障，尚未重试
            w.retried_since_fault = False
            w.waiting_reason = "首帧后退出，等待名额"
            event(f"{w.name} 实例 pid={old_pid} 转出首帧后退出"
                  f"（code={code}），重新记为一次故障")


def prune_attempts(now: float) -> None:
    cutoff = now - RESTART_WINDOW
    ATTEMPTS[:] = [a for a in ATTEMPTS if a["mono"] > cutoff]


def _attempt_counts() -> dict[str, int]:
    counts = {n: 0 for n in WORKER_NAMES}
    for a in ATTEMPTS:
        if a["name"] in counts:
            counts[a["name"]] += 1
    return counts


def _priority_key(w: Worker, counts: dict[str, int]) -> tuple:
    # 本次故障后尚未重试的一路优先；其次窗口内尝试更少；最后等待更久
    return (
        0 if not w.retried_since_fault else 1,
        counts.get(w.name, 0),
        w.waiting_since if w.waiting_since is not None else float("inf"),
    )


def refresh_waiting_reasons(now: float) -> None:
    used = len(ATTEMPTS)
    remaining = max(0, RESTART_LIMIT - used)
    waiting = [w for w in WORKERS.values() if w.phase == "waiting"]
    counts = _attempt_counts()
    running_peers = [w for w in WORKERS.values() if w.phase == "running"]

    if waiting and used >= RESTART_LIMIT:
        release_in = max(0.0, ATTEMPTS[0]["mono"] + RESTART_WINDOW - now)
        base = (f"等待名额：窗口 {RESTART_WINDOW:g}s 内已用满 "
                f"{used}/{RESTART_LIMIT} 次，下一名额约 {release_in:.1f}s 后释放")
    else:
        base = f"等待名额：窗口内已用 {used}/{RESTART_LIMIT} 次，剩余 {remaining} 次"

    ranked = sorted(waiting, key=lambda w: _priority_key(w, counts))
    for idx, w in enumerate(ranked, start=1):
        notes = []
        if not w.retried_since_fault:
            notes.append("本次故障后尚未重试")
        else:
            notes.append("本次故障后已重试过")
        if idx > 1:
            notes.append(f"顺位第 {idx}（按未重试/尝试次数/等待时长排序）")
        w.waiting_reason = base + "；" + "；".join(notes)
        if used >= RESTART_LIMIT:
            continue
        reserve_peer = next(
            (p for p in running_peers if p.name != w.name), None)
        if RESERVE_FOR_RUNNING and reserve_peer is not None and remaining < 2:
            w.waiting_reason = (
                f"等待名额：为仍在转码的 {reserve_peer.name} 保留最后 1 次名额"
                f"（当前剩余 {remaining} 次）")


def schedule(now: float) -> None:
    """在共用限额内按公平优先级拉起等待中的进程。"""
    prune_attempts(now)
    waiting = [w for w in WORKERS.values() if w.phase == "waiting"]
    if not waiting:
        refresh_waiting_reasons(now)
        return

    counts = _attempt_counts()
    while True:
        used = len(ATTEMPTS)
        remaining = RESTART_LIMIT - used
        if remaining <= 0:
            break
        waiting = [w for w in WORKERS.values() if w.phase == "waiting"]
        if not waiting:
            break
        ranked = sorted(waiting, key=lambda w: _priority_key(w, counts))
        candidate = ranked[0]
        running_peers = [w for w in WORKERS.values()
                         if w.phase == "running" and w.name != candidate.name]
        if RESERVE_FOR_RUNNING and running_peers and remaining < 2:
            # 最后 1 次名额留给仍在转码的另一路
            break
        counts = _attempt_counts()
        ok = spawn(candidate, initial=False)
        if not ok:
            # 拉起失败也算一次尝试，避免无休止重试；继续看是否还能拉起另一路
            ATTEMPTS.append({
                "mono": time.monotonic(),
                "wall": time.time(),
                "name": candidate.name,
                "crash_before_first_frame": False,
            })
            candidate.retried_since_fault = True
            candidate.waiting_since = time.monotonic()
        counts = _attempt_counts()

    refresh_waiting_reasons(now)


def worker_snapshot(w: Worker) -> dict:
    proc_state = process_state(w.pid)
    injection = read_injection(w.name)
    attempts_in_window = sum(1 for a in ATTEMPTS if a["name"] == w.name)
    return {
        "name": w.name,
        "pid": w.pid,
        "phase": w.phase,
        "proc_state": proc_state,
        # 本实例已转出首帧（恢复的唯一判据）；上一实例读数不算
        "recovered": w.first_frame_at is not None
                     and process_state(w.pid) not in ("exited",),
        "instance_id": w.instance_id,
        "fault_active": w.fault_active,
        "retried_since_fault": w.retried_since_fault,
        "waiting_reason": w.waiting_reason,
        "waiting_for": (round(time.monotonic() - w.waiting_since, 1)
                        if w.waiting_since is not None else None),
        "first_frame_at": w.first_frame_at,
        "last_exit_code": w.last_exit_code,
        "exit_before_first_frame_total": w.exit_before_first_frame_total,
        "attempts_in_window": attempts_in_window,
        "crash_before_first_frame_remaining": injection,
    }


def write_supervision(now: float, *, stopped: bool = False) -> None:
    # 每次写盘前按单调时钟清理过期尝试，保证窗口统计与“任意连续 T 秒”一致
    prune_attempts(now)
    used = len(ATTEMPTS)
    remaining = max(0, RESTART_LIMIT - used)
    next_release = None
    if used >= RESTART_LIMIT and ATTEMPTS:
        next_release = round(
            max(0.0, ATTEMPTS[0]["mono"] + RESTART_WINDOW - now), 2)
    payload = {
        "updated_at": time.time(),
        "supervisor_pid": os.getpid(),
        "supervisor": "stopped" if stopped else "running",
        "config": {
            "restart_limit": RESTART_LIMIT,
            "restart_window": RESTART_WINDOW,
            "reserve_for_running": RESERVE_FOR_RUNNING,
            "worker_names": WORKER_NAMES,
        },
        "window": {
            "used": used,
            "limit": RESTART_LIMIT,
            "remaining": remaining,
            "seconds": RESTART_WINDOW,
            "next_release_in": next_release,
            "attempts": [
                {"name": a["name"], "age": round(now - a["mono"], 2),
                 "at": a["wall"],
                 "crash_before_first_frame": a["crash_before_first_frame"]}
                for a in ATTEMPTS
            ],
        },
        "workers": {n: worker_snapshot(w) for n, w in WORKERS.items()},
        "events": EVENTS[-60:],
    }
    try:
        atomic_write(SUPERVISION_PATH, json.dumps(payload, ensure_ascii=False, indent=1))
    except OSError as exc:
        print(f"写入看护状态失败：{exc}", file=sys.stderr, flush=True)


def _request_stop(signum, frame) -> None:  # noqa: ARG001
    global _running
    _running = False


def shutdown() -> None:
    print("看护脚本退出：停止两个样例进程", flush=True)
    for w in WORKERS.values():
        if w.proc is None or w.proc.poll() is not None:
            continue
        try:
            os.kill(w.pid, signal.SIGCONT)
        except OSError:
            pass
        try:
            w.proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + 3.0
    for w in WORKERS.values():
        if w.proc is None:
            continue
        try:
            w.proc.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            w.proc.kill()
    write_supervision(time.monotonic(), stopped=True)


def main() -> int:
    os.makedirs(DATA_DIR, exist_ok=True)
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

    print(f"看护启动：workers={WORKER_NAMES} 限额={RESTART_LIMIT} 次/"
          f"{RESTART_WINDOW:g}s 保留策略="
          f"{'为转码中一路留一次' if RESERVE_FOR_RUNNING else '可用完余量'}",
          flush=True)
    for warning in _CONFIG_WARNINGS:
        event(warning)

    for w in WORKERS.values():
        spawn(w, initial=True)

    while _running:
        now = time.monotonic()
        handle_first_frames()
        handle_exits()
        schedule(now)
        write_supervision(now)
        time.sleep(TICK_SECONDS)

    shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
