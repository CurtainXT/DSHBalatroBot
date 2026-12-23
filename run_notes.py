"""跨局笔记的本地持久化。

默认写入项目根目录的 ``memory.json``；可用 ``BALATRO_MEMORY_PATH`` 覆盖。
笔记按追加顺序保存，每条带 UTC 时间戳。写入使用进程内锁和同目录临时文件
原子替换；读取到损坏的 JSON 时只报错，不覆盖原文件。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping


PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_MEMORY_PATH = PROJECT_ROOT / "memory.json"
ENV_MEMORY_PATH = "BALATRO_MEMORY_PATH"
MAX_NOTE_LENGTH = 4000

_LOCK = threading.Lock()


class RunNotesError(Exception):
    """笔记读写失败；``to_dict`` 可直接作为 MCP 错误对象。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hint:
            payload["hint"] = self.hint
        return payload


def memory_path(environ: Mapping[str, str] | None = None) -> Path:
    """返回当前配置的 memory.json 路径。

    默认固定在项目根目录，而不是启动进程时的 cwd。设置
    ``BALATRO_MEMORY_PATH`` 时使用该路径；相对路径同样相对项目根目录。
    """

    env = os.environ if environ is None else environ
    raw = env.get(ENV_MEMORY_PATH, "").strip()
    if not raw:
        return DEFAULT_MEMORY_PATH
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path


def _resolve_path(path: str | os.PathLike[str] | None) -> Path:
    if path is None:
        return memory_path()
    return Path(path).expanduser()


def _now_utc() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _load_notes_unlocked(target: Path) -> list[dict[str, Any]]:
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except UnicodeDecodeError as exc:
        raise RunNotesError(
            "MEMORY_CORRUPT",
            f"笔记文件不是有效 UTF-8: {target}",
            hint="请先备份并修复或移走损坏的 memory.json；服务不会覆盖它。",
        ) from exc
    except OSError as exc:
        raise RunNotesError(
            "MEMORY_READ_ERROR",
            f"无法读取笔记文件 {target}: {exc}",
            hint="请检查 BALATRO_MEMORY_PATH 和文件权限。",
        ) from exc

    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RunNotesError(
            "MEMORY_CORRUPT",
            f"笔记文件不是有效 JSON: {target}（{exc.msg}，第 {exc.lineno} 行）",
            hint="请先备份并修复或移走损坏的 memory.json；服务不会覆盖它。",
        ) from exc

    if not isinstance(document, dict) or not isinstance(
        document.get("notes"), list
    ):
        raise RunNotesError(
            "MEMORY_CORRUPT",
            f"笔记文件结构无效: {target}（期望对象且含 notes 列表）",
            hint="请先备份并修复或移走损坏的 memory.json；服务不会覆盖它。",
        )

    notes: list[dict[str, Any]] = []
    for index, entry in enumerate(document["notes"]):
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("note"), str)
            or not entry["note"].strip()
            or not isinstance(entry.get("created_at"), str)
            or not entry["created_at"].strip()
        ):
            raise RunNotesError(
                "MEMORY_CORRUPT",
                f"笔记文件第 {index + 1} 条记录缺少有效的 note/created_at",
                hint="请先备份并修复或移走损坏的 memory.json；服务不会覆盖它。",
            )
        notes.append(dict(entry))
    return notes


def _write_notes_unlocked(target: Path, notes: list[dict[str, Any]]) -> None:
    temp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(target.parent),
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(
                    {"notes": notes},
                    handle,
                    ensure_ascii=False,
                    indent=2,
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            # fdopen 成功时 with 会负责关闭 fd；若 fdopen 本身失败则手工关闭。
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.replace(temp_path, target)
    except OSError as exc:
        raise RunNotesError(
            "MEMORY_WRITE_ERROR",
            f"无法写入笔记文件 {target}: {exc}",
            hint="请检查目标目录是否存在、是否有写权限以及磁盘空间。",
        ) from exc
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def read_notes(
    path: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """读取全部笔记；文件不存在时返回空列表，损坏时抛 RunNotesError。"""

    target = _resolve_path(path)
    with _LOCK:
        return _load_notes_unlocked(target)


def append_note(
    note: str,
    path: str | os.PathLike[str] | None = None,
) -> tuple[dict[str, str], int]:
    """追加一条笔记并原子写回；返回 ``(新记录, 总条数)``。

    首尾空白会被去除；空白笔记或超过 ``MAX_NOTE_LENGTH`` 的笔记会被拒绝。
    """

    if not isinstance(note, str):
        raise RunNotesError("INVALID_NOTE", "note 必须是字符串")
    cleaned = note.strip()
    if not cleaned:
        raise RunNotesError("INVALID_NOTE", "note 不能为空或只有空白")
    if len(cleaned) > MAX_NOTE_LENGTH:
        raise RunNotesError(
            "INVALID_NOTE",
            f"note 过长（{len(cleaned)} 字符，上限 {MAX_NOTE_LENGTH}）",
        )

    target = _resolve_path(path)
    entry = {"created_at": _now_utc(), "note": cleaned}
    with _LOCK:
        notes = _load_notes_unlocked(target)
        notes.append(entry)
        _write_notes_unlocked(target, notes)
    return dict(entry), len(notes)


__all__ = [
    "DEFAULT_MEMORY_PATH",
    "ENV_MEMORY_PATH",
    "MAX_NOTE_LENGTH",
    "PROJECT_ROOT",
    "RunNotesError",
    "append_note",
    "memory_path",
    "read_notes",
]
