#!/usr/bin/env python3
"""model_proxy 守护：定期检查服务是否在跑，没在跑就 restart。

设计边界
--------
**不接管启停**。服务正常时静默退出（不写日志），所以日常仍用
`model_proxy_cli.sh on/off/restart` 控制；只有「进程意外消失」这一种情况会被拉起。
与 launchd 的 KeepAlive 不是一回事，两者不冲突。

人工停服（off）前先 `guard.py pause`，否则下一个周期（≤10 分钟）会被拉起。

为什么是 Python 而不是 shell
---------------------------
macOS 对 ~/Documents 有 TCC 保护，且授权按**被执行的可执行文件**生效。
实测（launchd 子进程读同一份 Documents 文件）：

    /opt/homebrew/bin/python3   可读
    /bin/bash, /bin/sh          Operation not permitted

本仓库在 Documents 下，shell 脚本一旦由 launchd 拉起就读不到自己。
改用 python3 作为启动器，与已有的 `com.mtsso.keeper` 一致（那条一直正常）。

用法
----
    guard.py run     守护一次（launchd 调这个）
    guard.py pause   暂停守护（人工停服前执行）
    guard.py resume  恢复守护
    guard.py status  查看守护状态与最近记录
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / ".runtime"
PAUSE_FILE = RUNTIME / "guard-paused"
LOG_FILE = RUNTIME / "guard.log"
CLI = ROOT / "model_proxy_cli.sh"

LOG_MAX_BYTES = 1024 * 1024
LOG_KEEP_LINES = 500
CLI_TIMEOUT = 300


def log(msg: str) -> None:
    try:
        RUNTIME.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


def rotate() -> None:
    """日志超过 1MB 时只留最后 500 行；失败不影响守护逻辑。"""
    try:
        if LOG_FILE.stat().st_size < LOG_MAX_BYTES:
            return
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        LOG_FILE.write_text("\n".join(lines[-LOG_KEEP_LINES:]) + "\n", encoding="utf-8")
    except OSError:
        pass


def run_cli(*args: str) -> tuple[int, str]:
    try:
        r = subprocess.run([str(CLI), *args], capture_output=True, text=True,
                           timeout=CLI_TIMEOUT)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except OSError as exc:
        return 125, f"{type(exc).__name__}: {exc}"


def cmd_run() -> int:
    if PAUSE_FILE.exists():
        return 0
    rc, _ = run_cli("status")
    if rc == 0:
        return 0                      # 正常：静默，不写日志
    rotate()
    log("status failed; restarting")
    rc, out = run_cli("restart")
    out = " ".join(out.split())[:240]
    log(f"restart ok: {out}" if rc == 0 else f"restart failed rc={rc}: {out}")
    return 0


def cmd_pause() -> int:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    PAUSE_FILE.touch()
    log("paused by operator")
    print("guard: paused（off 期间不会被自动拉起）")
    return 0


def cmd_resume() -> int:
    try:
        PAUSE_FILE.unlink()
    except FileNotFoundError:
        pass
    log("resumed by operator")
    print("guard: active")
    return 0


def cmd_status() -> int:
    print("guard: paused" if PAUSE_FILE.exists() else "guard: active")
    if LOG_FILE.exists():
        print("--- 最近记录 ---")
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        print("\n".join(lines[-10:]))
    else:
        print("（尚无记录：每次检查都正常，只为异常写日志）")
    return 0


COMMANDS = {"run": cmd_run, "pause": cmd_pause, "resume": cmd_resume, "status": cmd_status}


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "run"
    fn = COMMANDS.get(cmd)
    if fn is None:
        print(f"usage: {os.path.basename(sys.argv[0])} [run|pause|resume|status]", file=sys.stderr)
        return 2
    return fn()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
