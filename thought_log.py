"""实时思考字幕的 JSONL 记录与悬浮窗自动拉起。

本模块只依赖标准库。写入失败只记 stderr，绝不影响 MCP 对局工具。
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_LOG_FILENAME = "live_thoughts.jsonl"
OVERLAY_SCRIPT = PROJECT_ROOT / "thought_overlay.py"
OVERLAY_MUTEX_NAME = r"Local\BalatroBotThoughtOverlay"
AUTO_OVERLAY_ENV = "BALATRO_AUTO_OVERLAY"
THOUGHT_LOG_ENV = "BALATRO_THOUGHT_LOG_PATH"

_WRITE_LOCK = threading.Lock()
_AUTO_OVERLAY_LOCK = threading.Lock()
_auto_overlay_attempted = False


def thought_log_path(path: str | os.PathLike[str] | None = None) -> Path:
    """解析思考日志路径；相对路径一律相对项目根目录。"""

    if path is not None:
        candidate = Path(path)
    else:
        raw = os.environ.get(THOUGHT_LOG_ENV, "").strip()
        candidate = Path(raw) if raw else Path(DEFAULT_LOG_FILENAME)
    if candidate.is_absolute():
        return candidate
    return PROJECT_ROOT / candidate


def append_thought(
    action: str,
    thought: str,
    *,
    ante: int | None = None,
    round_num: int | None = None,
    path: str | os.PathLike[str] | None = None,
) -> bool:
    """追加一条思考记录；空内容跳过。任何异常只写 stderr。"""

    if not isinstance(thought, str):
        return False
    text = thought.strip()
    if not text:
        return False

    target: Path | None = None
    try:
        target = thought_log_path(path)
        record: dict[str, Any] = {
            "ts": datetime.now().strftime("%H:%M:%S"),
            "ante": ante,
            "round": round_num,
            "action": action,
            "thought": text,
        }
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        with _WRITE_LOCK:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
                handle.flush()
        return True
    except Exception as exc:  # noqa: BLE001 - 字幕日志绝不允许阻断对局工具
        location = target if target is not None else "<无法解析路径>"
        print(
            f"[thought_log] 无法写入思考日志 {location}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return False


def _mock_mode_enabled(env: dict[str, str] | os._Environ[str]) -> bool:
    raw = env.get("MOCK_MODE", "")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _auto_overlay_allowed(env: dict[str, str] | os._Environ[str]) -> bool:
    if env.get("PYTEST_CURRENT_TEST"):
        return False
    raw = env.get(AUTO_OVERLAY_ENV)
    if raw is not None and raw.strip().lower() in {"0", "false", "off"}:
        return False
    if _mock_mode_enabled(env):
        # Mock 模式下默认不弹窗；只有显式 BALATRO_AUTO_OVERLAY=1 才覆盖。
        if raw is None or raw.strip() != "1":
            return False
    return True


def overlay_python_executable() -> str:
    """优先同目录 pythonw.exe（无控制台），否则回退当前解释器。"""

    executable = Path(sys.executable).resolve()
    candidate = executable.with_name("pythonw.exe")
    if os.name == "nt" and candidate.is_file():
        return str(candidate)
    return sys.executable


def _kernel32() -> Any:
    return ctypes.WinDLL("kernel32", use_last_error=True)


def overlay_instance_exists() -> bool:
    """检查是否已有持有悬浮窗命名互斥量的进程（Windows 单实例探测）。"""

    if os.name != "nt":
        return False
    try:
        kernel32 = _kernel32()
        kernel32.OpenMutexW.argtypes = [
            ctypes.c_uint32,
            ctypes.c_int,
            ctypes.c_wchar_p,
        ]
        kernel32.OpenMutexW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenMutexW(0x00100000, 0, OVERLAY_MUTEX_NAME)
        if handle:
            kernel32.CloseHandle(handle)
            return True
    except Exception:  # noqa: BLE001 - 探测失败按无实例处理，由子进程互斥量兜底
        return False
    return False


def acquire_overlay_mutex() -> object | None:
    """悬浮窗进程调用：成功返回待释放句柄；已有实例返回 None。"""

    if os.name != "nt":
        return object()
    try:
        kernel32 = _kernel32()
        kernel32.CreateMutexW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_wchar_p,
        ]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.CreateMutexW(None, 0, OVERLAY_MUTEX_NAME)
        if not handle:
            return None
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return None
        return int(handle)
    except Exception:  # noqa: BLE001
        return None


def release_overlay_mutex(handle: object | None) -> None:
    if handle is None or os.name != "nt":
        return
    try:
        kernel32 = _kernel32()
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.CloseHandle(int(handle))
    except Exception:  # noqa: BLE001
        pass


def ensure_overlay_running(log_path: str | os.PathLike[str] | None = None) -> bool:
    """自动拉起悬浮窗；每个 MCP 进程最多尝试一次，失败不影响服务。"""

    global _auto_overlay_attempted
    env = os.environ
    if not _auto_overlay_allowed(env):
        return False

    with _AUTO_OVERLAY_LOCK:
        if _auto_overlay_attempted:
            return False
        _auto_overlay_attempted = True
        try:
            if os.name == "nt" and overlay_instance_exists():
                return False
            executable = overlay_python_executable()
            args = [executable, str(OVERLAY_SCRIPT)]
            if log_path is not None:
                args.extend(["--log", str(thought_log_path(log_path))])
            kwargs: dict[str, Any] = {
                "cwd": str(PROJECT_ROOT),
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "close_fds": True,
            }
            if os.name == "nt":
                kwargs["creationflags"] = (
                    getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                    | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                )
            subprocess.Popen(args, **kwargs)
            return True
        except Exception as exc:  # noqa: BLE001 - 自动拉起失败不能影响 MCP 服务
            print(
                f"[thought_log] 无法自动启动悬浮窗: {exc}",
                file=sys.stderr,
                flush=True,
            )
            return False
