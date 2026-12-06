#!/usr/bin/env python3
"""看护逻辑回归自测（无需 Docker）。

用法：python3 tests/test_supervisor.py

做法：在临时数据目录里把看护脚本拉起来（真实子进程），通过读写
supervision.json / pid 文件核对以下语义：

1. 共用滚动窗口：两路自动拉起合计不超过 N 次；首帧前退出也计一次。
2. 一轮连续首帧前退出用尽名额后，该路等待；名额释放后恢复。
3. 两路都在等时，名额释放优先给“本次故障后尚未重试”的一路。
4. 只有新实例转出首帧才算恢复；上一实例留下的读数不算。
5. RESERVE_FOR_RUNNING=1 时，为仍在转码的一路保留最后 1 次名额。
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKER_SCRIPT = os.path.join(ROOT, "workers", "sample_worker.py")
SUPERVISOR = os.path.join(ROOT, "workers", "supervisor.py")


def wait_for(predicate, timeout=25.0, interval=0.1, what="条件"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    raise AssertionError(f"等待超时：{what}")


class Supervisor:
    def __init__(self, data_dir: str, *, limit: int, window: float,
                 reserve: bool = False, interval: float = 0.4) -> None:
        self.data_dir = data_dir
        self.env = dict(os.environ)
        self.env.update({
            "FORENSICS_DATA_DIR": data_dir,
            "WORKER_NAMES": "worker1 worker2",
            "WORKER_INTERVAL": str(interval),
            "WORKER_SCRIPT": WORKER_SCRIPT,
            "RESTART_LIMIT": str(limit),
            "RESTART_WINDOW": str(window),
            "RESERVE_FOR_RUNNING": "1" if reserve else "0",
        })
        self.proc = None

    def start(self) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-u", SUPERVISOR],
            env=self.env, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE)

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def state(self):
        try:
            with open(os.path.join(self.data_dir, "supervision.json")) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {"window": {"used": 0}, "workers": {}}

    def pid(self, name: str):
        try:
            with open(os.path.join(self.data_dir, f"{name}.pid")) as fh:
                return int(fh.read().strip())
        except (OSError, ValueError):
            return None

    def inject(self, name: str, count: int) -> None:
        path = os.path.join(self.data_dir, f"{name}.crash_before_first_frame")
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            fh.write(f"{count}\n")
        os.replace(tmp, path)

    def kill(self, name: str) -> None:
        pid = self.pid(name)
        if pid:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def worker(self, name: str) -> dict:
        return self.state()["workers"].get(name, {})

    def window(self) -> dict:
        return self.state()["window"]


def scenario_limit_and_recovery() -> None:
    """限额、首帧前退出计数、等待与名额释放后的恢复。"""
    data_dir = tempfile.mkdtemp(prefix="sup-a-")
    sup = Supervisor(data_dir, limit=3, window=5.0)
    try:
        sup.start()
        wait_for(lambda: sup.worker("worker1").get("recovered")
                 and sup.worker("worker2").get("recovered"),
                 what="两路首次转出首帧")
        sup.inject("worker1", 3)
        sup.kill("worker1")

        wait_for(lambda: sup.window()["used"] == 3 and
                 sup.worker("worker1")["phase"] == "waiting",
                 what="worker1 用满窗口名额后等待")
        assert sup.worker("worker1")["exit_before_first_frame_total"] == 3, \
            "三次首帧前退出都应计入"
        assert sup.worker("worker1")["recovered"] is False
        reason = sup.worker("worker1")["waiting_reason"]
        assert "已用满 3/3" in reason, reason
        assert "尚未" not in reason  # 本次故障已重试过

        wait_for(lambda: sup.worker("worker1")["phase"] == "running"
                 and sup.worker("worker1")["recovered"],
                 timeout=30, what="名额释放后 worker1 转出首帧恢复")
        assert sup.worker("worker1")["instance_id"] is not None
        print("OK  限额 / 首帧前退出计数 / 名额释放后恢复")
    finally:
        sup.stop()
        shutil.rmtree(data_dir, ignore_errors=True)


def scenario_fair_priority() -> None:
    """两路都在等时，名额先给本次故障后尚未重试的一路。"""
    data_dir = tempfile.mkdtemp(prefix="sup-b-")
    sup = Supervisor(data_dir, limit=3, window=5.0, interval=0.6)
    try:
        sup.start()
        wait_for(lambda: sup.worker("worker1").get("recovered")
                 and sup.worker("worker2").get("recovered"),
                 what="两路首次转出首帧")
        # worker1 连续首帧前退出，耗尽名额后进入等待（已重试过）
        sup.inject("worker1", 3)
        sup.kill("worker1")
        wait_for(lambda: sup.worker("worker1")["phase"] == "waiting"
                 and sup.window()["used"] >= 3,
                 what="worker1 耗尽名额")
        # worker2 此时才退出，本次故障尚未重试
        sup.kill("worker2")
        wait_for(lambda: sup.worker("worker2")["phase"] == "waiting",
                 what="worker2 进入等待")
        w1 = sup.worker("worker1")
        w2 = sup.worker("worker2")
        assert w1["retried_since_fault"] is True
        assert w2["retried_since_fault"] is False
        assert "顺位第 2" in w1["waiting_reason"]
        assert "顺位" not in w2["waiting_reason"]

        before_w2_pid = sup.pid("worker2")
        wait_for(lambda: sup.worker("worker2")["phase"] != "waiting",
                 timeout=20, what="名额释放后先拉起 worker2")
        assert sup.worker("worker1")["phase"] == "waiting", \
            "首个释放的名额应给尚未重试的 worker2"
        wait_for(lambda: sup.worker("worker2")["recovered"],
                 what="worker2 转出首帧")
        print("OK  两路同时等待时优先未重试的一路")
    finally:
        sup.stop()
        shutil.rmtree(data_dir, ignore_errors=True)


def scenario_stale_reading_not_recovery() -> None:
    """上一实例留下的状态文件（即使帧数很大）不算恢复。"""
    data_dir = tempfile.mkdtemp(prefix="sup-c-")
    sup = Supervisor(data_dir, limit=3, window=8.0)
    try:
        sup.start()
        wait_for(lambda: sup.worker("worker1").get("recovered"),
                 what="worker1 首次转出首帧")
        state_path = os.path.join(data_dir, "worker1.json")
        payload = {
            "worker": "worker1", "pid": 99999, "instance_id": "stale",
            "task_id": 7, "frames_done": 11,
            "updated_at": time.time(),
        }
        with open(state_path, "w") as fh:
            json.dump(payload, fh)
        sup.kill("worker1")
        wait_for(lambda: sup.worker("worker1")["phase"] == "starting",
                 what="worker1 被重新拉起")
        assert sup.worker("worker1")["recovered"] is False, \
            "新实例首帧前，上一实例读数不能算恢复"
        wait_for(lambda: sup.worker("worker1")["recovered"],
                 what="新实例转出首帧后才恢复")
        print("OK  上一实例读数不算恢复")
    finally:
        sup.stop()
        shutil.rmtree(data_dir, ignore_errors=True)


def scenario_reserve() -> None:
    """只有一路在等时，可为仍在转码的一路保留最后 1 次名额。"""
    data_dir = tempfile.mkdtemp(prefix="sup-d-")
    sup = Supervisor(data_dir, limit=2, window=6.0, reserve=True, interval=0.3)
    try:
        sup.start()
        wait_for(lambda: sup.worker("worker1").get("recovered")
                 and sup.worker("worker2").get("recovered"),
                 what="两路首次转出首帧")
        sup.kill("worker1")
        wait_for(lambda: sup.window()["used"] == 1
                 and sup.worker("worker1").get("recovered"),
                 what="worker1 用掉第 1 次名额并恢复")
        sup.kill("worker2")
        wait_for(lambda: sup.worker("worker2")["phase"] == "waiting",
                 what="worker2 等待")
        reason = sup.worker("worker2")["waiting_reason"]
        assert "保留最后 1 次" in reason, reason
        assert sup.window()["used"] == 1, "保留策略下不应动用最后 1 次"
        assert sup.worker("worker1")["recovered"] is True
        print("OK  为仍在转码的一路保留最后 1 次名额")
    finally:
        sup.stop()
        shutil.rmtree(data_dir, ignore_errors=True)


def main() -> int:
    for scenario in (scenario_limit_and_recovery, scenario_fair_priority,
                     scenario_stale_reading_not_recovery, scenario_reserve):
        print(f"== {scenario.__name__} ==")
        scenario()
    print("全部看护自测通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
