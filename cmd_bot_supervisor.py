"""cmd_bot 守护进程。

cmd_bot.py 在 2026-12-05 04:59 网络抖动后静默退出（pythonw 无 stderr，日志无退出记录），
之后微信端就再也收不到回复。本脚本常驻，负责：

- 拉起 cmd_bot.py；
- 无论正常退出还是崩溃，10 秒后重启；
- 启动/退出/重启次数写入 cmd_bot_supervisor.log。

由 start_cmd_bot.vbs（含开机启动项）用 pythonw 拉起，不弹窗。
"""
from __future__ import annotations

import msvcrt
import subprocess
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PY = ROOT / ".venv" / "Scripts" / "pythonw.exe"
BOT = ROOT / "cmd_bot.py"
LOG = ROOT / "cmd_bot_supervisor.log"
LOCK = ROOT / "cmd_bot_supervisor.lock"
RESTART_DELAY = 10


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%m-%d %H:%M:%S')}] {msg}"
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def acquire_single_instance() -> object | None:
    """单实例锁：同一时刻只允许一个守护。

    之前开机启动项和手工启动各拉了一个守护，于是两个 cmd_bot 并行长轮询
    同一个 updates_buf，会出现重复回复和丢消息。这里用 msvcrt 文件锁，
    进程退出（含崩溃）时由操作系统释放，不会留死锁。
    """
    fh = open(LOCK, "a+b")
    try:
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        fh.close()
        return None
    return fh


def main() -> int:
    holder = acquire_single_instance()
    if holder is None:
        log("已有守护实例在跑，本实例退出")
        return 0
    log("守护进程启动")
    while True:
        started = time.time()
        try:
            proc = subprocess.Popen(
                [str(PY), str(BOT)],
                cwd=str(ROOT),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=0x08000000,  # CREATE_NO_WINDOW
            )
            log(f"已拉起 cmd_bot pid={proc.pid}")
            rc = proc.wait()
            log(f"cmd_bot 退出 rc={rc}，运行 {int(time.time() - started)} 秒")
        except Exception:
            log("拉起失败:\n" + traceback.format_exc())
        time.sleep(RESTART_DELAY)


if __name__ == "__main__":
    raise SystemExit(main())
