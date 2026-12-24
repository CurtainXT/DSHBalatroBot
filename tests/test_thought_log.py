from __future__ import annotations

import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

import balatro_mcp
import thought_log
import thought_overlay


PROJECT_ROOT = Path(__file__).resolve().parents[1]
TIME_RE = re.compile(r"^\d{2}:\d{2}:\d{2}$")


def _read_records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def overlay_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """重置一次性开关与相关环境变量。

    pytest 会在每个测试阶段重新写入 PYTEST_CURRENT_TEST，因此需要验证真实自动拉起
    分支的用例要在测试函数体内调用 monkeypatch.delenv。
    """

    monkeypatch.setattr(thought_log, "_auto_overlay_attempted", False)
    monkeypatch.delenv("MOCK_MODE", raising=False)
    monkeypatch.delenv("BALATRO_AUTO_OVERLAY", raising=False)


def test_thought_log_path_uses_default_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BALATRO_THOUGHT_LOG_PATH", raising=False)
    assert thought_log.thought_log_path() == PROJECT_ROOT / "live_thoughts.jsonl"

    monkeypatch.setenv("BALATRO_THOUGHT_LOG_PATH", "logs/custom.jsonl")
    assert thought_log.thought_log_path() == PROJECT_ROOT / "logs" / "custom.jsonl"

    absolute = tmp_path / "isolated" / "thoughts.jsonl"
    monkeypatch.setenv("BALATRO_THOUGHT_LOG_PATH", str(absolute))
    assert thought_log.thought_log_path() == absolute
    assert not absolute.exists(), "解析路径不应创建文件或目录"


def test_append_thought_writes_expected_jsonl(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        "play_cards",
        "  保留黑桃同花，先打低点数牌  ",
        ante=3,
        round_num=6,
        path=path,
    )
    assert thought_log.append_thought(
        "shop:buy", "买下优惠券", ante=3, round_num=6, path=path
    )

    records = _read_records(path)
    assert len(records) == 2
    assert records[0]["action"] == "play_cards"
    assert records[0]["thought"] == "保留黑桃同花，先打低点数牌"
    assert records[0]["ante"] == 3
    assert records[0]["round"] == 6
    assert TIME_RE.match(records[0]["ts"])
    assert records[1] == {
        "ts": records[1]["ts"],
        "ante": 3,
        "round": 6,
        "action": "shop:buy",
        "thought": "买下优惠券",
    }
    raw = path.read_bytes()
    assert raw.startswith(b"{") and raw.endswith(b"\n") and not raw.startswith(b"\xef\xbb\xbf")


def test_append_thought_skips_empty_thought_without_creating_file(tmp_path: Path) -> None:
    path = tmp_path / "live_thoughts.jsonl"
    for text in ("", "   ", "\n\t  "):
        assert thought_log.append_thought("play_cards", text, path=path) is False
    assert not path.exists()
    assert not path.parent.joinpath("nested").exists()


def test_append_thought_accepts_optional_ante_and_round(tmp_path: Path) -> None:
    path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought("start_run", "开局", path=path)
    record = _read_records(path)[0]
    assert record["ante"] is None
    assert record["round"] is None
    assert record["action"] == "start_run"


def test_append_thought_concurrent_writes_keep_lines_intact(tmp_path: Path) -> None:
    path = tmp_path / "concurrent.jsonl"

    def write_one(index: int) -> bool:
        return thought_log.append_thought(
            "play_cards",
            f"并发写入-{index}",
            ante=2,
            round_num=4,
            path=path,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(write_one, range(64)))

    assert all(results)
    records = _read_records(path)
    assert len(records) == 64
    assert {record["thought"] for record in records} == {
        f"并发写入-{index}" for index in range(64)
    }


def test_append_thought_write_failure_only_goes_to_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    blocker = tmp_path / "not_a_directory"
    blocker.write_text("x", encoding="utf-8")
    path = blocker / "live_thoughts.jsonl"

    assert thought_log.append_thought("play_cards", "失败不影响对局", path=path) is False
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[thought_log] 无法写入思考日志" in captured.err
    assert str(path) in captured.err


def test_append_thought_honors_env_override_in_tmp_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "env_override.jsonl"
    monkeypatch.setenv("BALATRO_THOUGHT_LOG_PATH", str(path))
    assert thought_log.append_thought("select_blind", "先看小盲", path=None)
    assert _read_records(path)[0]["thought"] == "先看小盲"


def test_overlay_python_executable_prefers_pythonw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts = tmp_path / "Scripts"
    scripts.mkdir()
    python = scripts / "python.exe"
    pythonw = scripts / "pythonw.exe"
    python.write_bytes(b"")
    pythonw.write_bytes(b"")
    monkeypatch.setattr(thought_log.sys, "executable", str(python))
    monkeypatch.setattr(thought_log.os, "name", "nt")

    assert Path(thought_log.overlay_python_executable()) == pythonw.resolve()
    pythonw.unlink()
    assert thought_log.overlay_python_executable() == str(python)


def test_ensure_overlay_running_launches_detached_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overlay_env: None
) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_popen(args: list[str], **kwargs: Any) -> object:
        calls.append((list(args), dict(kwargs)))
        return object()

    monkeypatch.setattr(thought_log, "overlay_instance_exists", lambda: False)
    monkeypatch.setattr(
        thought_log, "overlay_python_executable", lambda: r"C:\fake\pythonw.exe"
    )
    monkeypatch.setattr(thought_log.subprocess, "Popen", fake_popen)
    log_path = tmp_path / "live_thoughts.jsonl"

    assert thought_log.ensure_overlay_running(log_path) is True
    assert thought_log.ensure_overlay_running(log_path) is False
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == [
        r"C:\fake\pythonw.exe",
        str(thought_log.OVERLAY_SCRIPT),
        "--log",
        str(log_path),
    ]
    assert kwargs["cwd"] == str(PROJECT_ROOT)
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["close_fds"] is True
    expected_flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    )
    if thought_log.os.name == "nt":
        assert kwargs["creationflags"] == expected_flags


def test_ensure_overlay_running_without_explicit_log(
    monkeypatch: pytest.MonkeyPatch, overlay_env: None
) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    calls: list[list[str]] = []
    monkeypatch.setattr(thought_log, "overlay_instance_exists", lambda: False)
    monkeypatch.setattr(
        thought_log, "overlay_python_executable", lambda: r"C:\fake\pythonw.exe"
    )
    monkeypatch.setattr(
        thought_log.subprocess,
        "Popen",
        lambda args, **kwargs: calls.append(list(args)) or object(),
    )
    assert thought_log.ensure_overlay_running() is True
    assert calls == [
        [
            r"C:\fake\pythonw.exe",
            str(thought_log.OVERLAY_SCRIPT),
        ]
    ]


def test_ensure_overlay_running_skips_existing_instance_and_does_not_retry(
    monkeypatch: pytest.MonkeyPatch, overlay_env: None
) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    popen_called = False

    def fake_popen(args: list[str], **kwargs: Any) -> object:
        nonlocal popen_called
        popen_called = True
        return object()

    monkeypatch.setattr(thought_log, "overlay_instance_exists", lambda: True)
    monkeypatch.setattr(thought_log.subprocess, "Popen", fake_popen)
    assert thought_log.ensure_overlay_running() is False
    assert popen_called is False
    assert thought_log._auto_overlay_attempted is True

    monkeypatch.setattr(thought_log, "overlay_instance_exists", lambda: False)
    assert thought_log.ensure_overlay_running() is False
    assert popen_called is False


def test_ensure_overlay_running_pytest_and_mock_branches(
    monkeypatch: pytest.MonkeyPatch, overlay_env: None
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(thought_log, "overlay_instance_exists", lambda: False)
    monkeypatch.setattr(
        thought_log, "overlay_python_executable", lambda: r"C:\fake\pythonw.exe"
    )
    monkeypatch.setattr(
        thought_log.subprocess,
        "Popen",
        lambda args, **kwargs: calls.append(list(args)) or object(),
    )

    # pytest 环境即使显式设置了自动拉起也必须跳过，且不消耗“只尝试一次”的机会。
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_thought_log.py::case")
    monkeypatch.setenv("BALATRO_AUTO_OVERLAY", "1")
    assert thought_log.ensure_overlay_running() is False
    assert calls == []
    assert thought_log._auto_overlay_attempted is False
    monkeypatch.delenv("PYTEST_CURRENT_TEST")

    # 非 Mock 模式下，显式关闭。
    monkeypatch.setenv("BALATRO_AUTO_OVERLAY", "off")
    assert thought_log.ensure_overlay_running() is False
    assert calls == []
    assert thought_log._auto_overlay_attempted is False
    monkeypatch.delenv("BALATRO_AUTO_OVERLAY")

    # Mock 模式默认不弹窗；只有显式 =1 才覆盖。
    monkeypatch.setenv("MOCK_MODE", "1")
    assert thought_log.ensure_overlay_running() is False
    assert calls == []
    assert thought_log._auto_overlay_attempted is False
    monkeypatch.setenv("BALATRO_AUTO_OVERLAY", "1")
    assert thought_log.ensure_overlay_running() is True
    assert len(calls) == 1
    assert thought_log.ensure_overlay_running() is False
    assert len(calls) == 1


def test_ensure_overlay_running_spawn_failure_only_logs_stderr(
    monkeypatch: pytest.MonkeyPatch,
    overlay_env: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    calls = 0

    def failing_popen(args: list[str], **kwargs: Any) -> object:
        nonlocal calls
        calls += 1
        raise OSError("CreateProcess denied")

    monkeypatch.setattr(thought_log, "overlay_instance_exists", lambda: False)
    monkeypatch.setattr(
        thought_log, "overlay_python_executable", lambda: r"C:\fake\pythonw.exe"
    )
    monkeypatch.setattr(thought_log.subprocess, "Popen", failing_popen)
    assert thought_log.ensure_overlay_running() is False
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "无法自动启动悬浮窗" in captured.err
    assert "CreateProcess denied" in captured.err
    assert thought_log.ensure_overlay_running() is False
    assert calls == 1


def test_format_thought_and_action_labels() -> None:
    cases = {
        "play_cards": ("出牌", "play"),
        "discard_cards": ("弃牌", "discard"),
        "shop:buy": ("商店", "shop"),
        "shop:next_round": ("商店", "shop"),
        "reorder_jokers": ("重排", "reorder"),
        "reorder_hand": ("重排", "reorder"),
        "select_blind": ("选盲", "select"),
        "start_run": ("开局", "select"),
        "other": ("other", "other"),
    }
    for action, expected in cases.items():
        assert thought_overlay.action_label(action) == expected
    assert thought_overlay.action_label(None) == ("动作", "other")
    text = thought_overlay.format_thought(
        {
            "ts": "01:22:15",
            "ante": 3,
            "round": 6,
            "action": "play_cards",
            "thought": "手牌已有黑桃同花，\n直接打出",
        }
    )
    assert text == "[01:22:15 A3·R6 出牌] 手牌已有黑桃同花， 直接打出"
    assert "A?·R?" in thought_overlay.format_thought({"action": "shop:buy", "thought": "x"})


def test_log_tail_incremental_partial_reset_and_missing(tmp_path: Path) -> None:
    path = tmp_path / "live_thoughts.jsonl"
    tail = thought_overlay.LogTail(path)
    assert tail.poll() == ([], False, False)

    assert thought_log.append_thought(
        "play_cards", "第一条", ante=1, round_num=2, path=path
    )
    records, reset, exists = tail.poll()
    assert exists is True and reset is False
    assert [record["thought"] for record in records] == ["第一条"]
    assert tail.poll() == ([], False, True)

    with path.open("ab") as handle:
        handle.write(
            '{"ts":"00:00:00","action":"play_cards","thought":"半行'.encode(
                "utf-8"
            )
        )
    assert tail.poll() == ([], False, True)
    with path.open("ab") as handle:
        handle.write(b'","ante":1,"round":2}\n')
    records, reset, exists = tail.poll()
    assert exists is True and reset is False
    assert [record["thought"] for record in records] == ["半行"]

    with path.open("ab") as handle:
        handle.write(b"not-json\n")
        handle.write(b"\n")
    assert tail.poll() == ([], False, True)

    path.write_text(
        json.dumps(
            {"ts": "01:00:00", "ante": 2, "round": 3, "action": "shop:buy", "thought": "新"},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    records, reset, exists = tail.poll()
    assert exists is True and reset is True
    assert [record["thought"] for record in records] == ["新"]
    assert tail.poll() == ([], False, True)

    path.unlink()
    assert tail.poll() == ([], True, False)
    path.write_text(
        json.dumps(
            {"ts": "02:00:00", "ante": 2, "round": 4, "action": "discard_cards", "thought": "重生"},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    records, reset, exists = tail.poll()
    assert exists is True and reset is False
    assert [record["thought"] for record in records] == ["重生"]


def test_thought_overlay_tk_smoke(tmp_path: Path) -> None:
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError as exc:  # pragma: no cover - 无图形显示环境
        pytest.skip(f"Tk 不可用: {exc}")
        return
    root.withdraw()
    path = tmp_path / "live_thoughts.jsonl"
    overlay = thought_overlay.ThoughtOverlay(root, path)
    try:
        root.update_idletasks()
        assert root.overrideredirect()
        assert root.attributes("-topmost") == 1
        assert float(root.attributes("-alpha")) == pytest.approx(0.84)
        overlay.cycle_alpha()
        assert float(root.attributes("-alpha")) == pytest.approx(0.92)
        overlay.toggle_topmost()
        assert root.attributes("-topmost") == 0
        overlay.toggle_topmost()
        assert root.attributes("-topmost") == 1
        overlay.increase_font()
        overlay.decrease_font()
        overlay.decrease_font()
        overlay.clear_view()
        assert "屏幕已清空" in overlay.text.get("1.0", "end")

        assert thought_log.append_thought(
            "shop:buy", "买下优惠券", ante=2, round_num=4, path=path
        )
        overlay._poll_log()
        root.update_idletasks()
        content = overlay.text.get("1.0", "end")
        assert "A2·R4 商店" in content
        assert "买下优惠券" in content
    finally:
        if not overlay._closed:
            overlay.close()


def test_main_does_not_ensure_overlay_and_runs_stdio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[Any] = []

    class FakeServer:
        def run(self, **kwargs: Any) -> None:
            events.append(("run", kwargs))

    monkeypatch.setattr(
        balatro_mcp,
        "ensure_overlay_running",
        lambda: events.append("ensure_overlay_running"),
    )
    monkeypatch.setattr(balatro_mcp, "create_server", lambda: FakeServer())
    balatro_mcp.main()
    assert events == [("run", {"transport": "stdio", "show_banner": False})]
