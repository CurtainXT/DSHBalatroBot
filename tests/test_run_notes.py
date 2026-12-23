"""run_notes.py 的持久化、并发、错误处理与隔离测试。"""

from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest

import run_notes
from run_notes import (
    DEFAULT_MEMORY_PATH,
    ENV_MEMORY_PATH,
    MAX_NOTE_LENGTH,
    PROJECT_ROOT,
    RunNotesError,
    append_note,
    memory_path,
    read_notes,
)

TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


@pytest.fixture(autouse=True)
def memory_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把所有未显式传 path 的读写隔离到 tmp_path。"""

    path = tmp_path / "memory.json"
    monkeypatch.setenv(ENV_MEMORY_PATH, str(path))
    return path


def _temp_files(target: Path) -> list[Path]:
    return list(target.parent.glob(f".{target.name}.*.tmp"))


def test_memory_path_uses_env_override_and_project_default(
    memory_file: Path,
) -> None:
    assert memory_path() == memory_file
    assert memory_path({}) == DEFAULT_MEMORY_PATH
    assert memory_path({ENV_MEMORY_PATH: "   "}) == DEFAULT_MEMORY_PATH
    assert (
        memory_path({ENV_MEMORY_PATH: "relative/notes.json"})
        == PROJECT_ROOT / "relative" / "notes.json"
    )


def test_append_and_read_preserve_order_with_utc_timestamps(
    memory_file: Path,
) -> None:
    before = datetime.now(timezone.utc)
    assert read_notes() == []

    first, count = append_note("  第一条：Boss 前保留弃牌次数  ")
    assert count == 1
    assert first["note"] == "第一条：Boss 前保留弃牌次数"
    assert TIMESTAMP_RE.fullmatch(first["created_at"])
    first_time = datetime.strptime(
        first["created_at"], "%Y-%m-%dT%H:%M:%SZ"
    ).replace(tzinfo=timezone.utc)

    second, count = append_note("第二条\n第二行保留换行")
    after = datetime.now(timezone.utc)
    assert count == 2
    assert TIMESTAMP_RE.fullmatch(second["created_at"])
    assert before.replace(microsecond=0) <= first_time <= after

    entries = read_notes()
    assert entries == [first, second]
    assert [entry["note"] for entry in entries] == [
        "第一条：Boss 前保留弃牌次数",
        "第二条\n第二行保留换行",
    ]
    document = json.loads(memory_file.read_text(encoding="utf-8"))
    assert document == {"notes": [first, second]}
    # ensure_ascii=False，中文应原样落盘。
    assert "第一条：Boss 前保留弃牌次数" in memory_file.read_text(encoding="utf-8")
    assert _temp_files(memory_file) == []


def test_concurrent_appends_are_serialized_without_loss(
    memory_file: Path,
) -> None:
    total = 16

    def worker(index: int) -> int:
        _, count = append_note(f"parallel-note-{index:02d}")
        return count

    with ThreadPoolExecutor(max_workers=8) as pool:
        counts = list(pool.map(worker, range(total)))

    assert sorted(counts) == list(range(1, total + 1))
    entries = read_notes()
    assert len(entries) == total
    assert {entry["note"] for entry in entries} == {
        f"parallel-note-{index:02d}" for index in range(total)
    }
    assert all(TIMESTAMP_RE.fullmatch(entry["created_at"]) for entry in entries)
    assert len(json.loads(memory_file.read_text(encoding="utf-8"))["notes"]) == total
    assert _temp_files(memory_file) == []


def test_invalid_notes_are_rejected_without_changing_file(
    memory_file: Path,
) -> None:
    append_note("保留的旧笔记")
    original = memory_file.read_bytes()

    for bad_note, reason in [
        ("", "空"),
        (" \t\r\n ", "纯空白"),
        ("字" * (MAX_NOTE_LENGTH + 1), "过长"),
    ]:
        with pytest.raises(RunNotesError) as excinfo:
            append_note(bad_note)
        assert excinfo.value.code == "INVALID_NOTE", reason
        assert memory_file.read_bytes() == original
        assert _temp_files(memory_file) == []

    boundary, count = append_note("x" * MAX_NOTE_LENGTH)
    assert len(boundary["note"]) == MAX_NOTE_LENGTH
    assert count == 2
    assert len(read_notes()) == 2


@pytest.mark.parametrize(
    "original",
    [
        b'{"notes": [',
        b"[]",
        b'{"notes": [{"note": "missing timestamp"}]}',
        b"\xff\xfe\x00invalid-utf8",
    ],
    ids=["invalid_json", "wrong_shape", "bad_entry", "invalid_utf8"],
)
def test_corrupt_memory_is_reported_and_never_overwritten(
    memory_file: Path,
    original: bytes,
) -> None:
    memory_file.write_bytes(original)

    with pytest.raises(RunNotesError) as read_error:
        read_notes()
    assert read_error.value.code == "MEMORY_CORRUPT"

    with pytest.raises(RunNotesError) as append_error:
        append_note("绝不能覆盖损坏文件")
    assert append_error.value.code == "MEMORY_CORRUPT"

    assert memory_file.read_bytes() == original
    assert _temp_files(memory_file) == []


def test_temp_file_is_created_next_to_target_and_cleaned(
    memory_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_sources: list[Path] = []
    real_replace = os.replace

    def record_replace(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
        captured_sources.append(Path(source))
        real_replace(source, target)

    monkeypatch.setattr(run_notes.os, "replace", record_replace)

    append_note("检查同目录临时文件")

    assert len(captured_sources) == 1
    temp_source = captured_sources[0]
    assert temp_source.parent == memory_file.parent
    assert temp_source.name != memory_file.name
    assert temp_source.name.startswith(f".{memory_file.name}.")
    assert not temp_source.exists()
    assert _temp_files(memory_file) == []
    assert read_notes()[0]["note"] == "检查同目录临时文件"


def test_replace_failure_maps_to_memory_write_error_and_cleans_temp(
    memory_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    append_note("旧内容")
    original = memory_file.read_bytes()

    def fail_replace(
        source: str | os.PathLike[str], target: str | os.PathLike[str]
    ) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(run_notes.os, "replace", fail_replace)

    with pytest.raises(RunNotesError) as excinfo:
        append_note("这次写入应当失败")

    error = excinfo.value
    assert error.code == "MEMORY_WRITE_ERROR"
    assert "无法写入笔记文件" in error.message
    assert str(memory_file) in error.message
    assert "检查目标目录" in (error.hint or "")
    assert error.to_dict()["code"] == "MEMORY_WRITE_ERROR"
    assert memory_file.read_bytes() == original
    assert _temp_files(memory_file) == []

    # 写失败后读取到的仍是此前完整内容。
    assert [entry["note"] for entry in read_notes()] == ["旧内容"]


def test_parent_path_is_file_maps_to_memory_write_error(
    tmp_path: Path,
) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("occupied", encoding="utf-8")
    target = blocker / "memory.json"

    with pytest.raises(RunNotesError) as excinfo:
        append_note("写入不可达路径", path=target)

    assert excinfo.value.code == "MEMORY_WRITE_ERROR"
    assert str(target) in excinfo.value.message
    assert not target.exists()
    assert _temp_files(target) == []


def test_fdopen_failure_closes_descriptor_once_and_cleans_temp(
    memory_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_close = os.close
    closed_fds: list[int] = []
    real_fdopen = os.fdopen

    def fail_fdopen(*args: object, **kwargs: object) -> object:
        raise OSError("simulated fdopen failure")

    def tracking_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    monkeypatch.setattr(run_notes.os, "fdopen", fail_fdopen)
    monkeypatch.setattr(run_notes.os, "close", tracking_close)

    with pytest.raises(RunNotesError) as excinfo:
        append_note("fdopen 失败")

    assert excinfo.value.code == "MEMORY_WRITE_ERROR"
    assert len(closed_fds) == 1
    assert not memory_file.exists()
    assert _temp_files(memory_file) == []

    # 恢复真实 fdopen/close，确认没有影响后续正常写入。
    monkeypatch.setattr(run_notes.os, "fdopen", real_fdopen)
    monkeypatch.setattr(run_notes.os, "close", real_close)
    _, count = append_note("后续正常写入")
    assert count == 1
