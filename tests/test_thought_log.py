from __future__ import annotations

import json
import re
import struct
import subprocess
import sys
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QPoint, QPointF, QRect, Qt

import balatro_mcp
import thought_log
import thought_overlay
import thought_tts


PROJECT_ROOT = Path(__file__).resolve().parents[1]
TIME_RE = re.compile(r"^\d{2}:\d{2}:\d{2}$")


def _read_records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _overlay_thought_texts(overlay: Any) -> list[str]:
    return list(overlay._visible_thought_texts)


def _solid_png(width: int, height: int, rgba: tuple[int, int, int, int]) -> bytes:
    """生成纯色 PNG，避免测试依赖本机 Tk 的 PNG 写入实现（偶发原生异常）。"""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return (
            struct.pack(">I", len(data))
            + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    raw = b"".join(
        b"\x00" + bytes(rgba) * width for _ in range(height)
    )
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


@pytest.fixture
def overlay_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """重置一次性开关与相关环境变量。

    pytest 会在每个测试阶段重新写入 PYTEST_CURRENT_TEST，因此需要验证真实自动拉起
    分支的用例要在测试函数体内调用 monkeypatch.delenv。
    """

    monkeypatch.setattr(thought_log, "_auto_overlay_attempted", False)
    monkeypatch.delenv("MOCK_MODE", raising=False)
    monkeypatch.delenv("BALATRO_AUTO_OVERLAY", raising=False)


@pytest.fixture(autouse=True)
def disable_real_tts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """测试套件不得联网或真实发声；语音路径用显式替身验证。"""

    monkeypatch.setenv("BALATRO_TTS_ENABLED", "0")
    monkeypatch.setenv("BALATRO_TYPEWRITER_MS", "0")
    monkeypatch.setenv("BALATRO_IDLE_ANIMATION", "0")
    monkeypatch.setenv(
        "BALATRO_MASCOT_PATH", str(tmp_path / "__no_mascot__.png")
    )
    monkeypatch.setenv("BALATRO_MASCOT_SIZE", "112")
    monkeypatch.setattr(
        thought_overlay,
        "overlay_state_path",
        lambda: tmp_path / "overlay_state.json",
    )
    monkeypatch.delenv("BALATRO_IDLE_QUIP_SECONDS", raising=False)
    monkeypatch.delenv("FISH_API_KEY", raising=False)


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
    assert (
        thought_overlay.format_meta(
            {"ts": "01:22:15", "ante": 3, "round": 6}
        )
        == "A3·R6 · 01:22:15"
    )
    assert thought_overlay.format_meta({}) == "A?·R? · --:--:--"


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


def _wait_until_qt(qt_app: Any, predicate: Any, timeout: float = 2.5) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    qt_app.processEvents()
    raise AssertionError("等待 Qt 条件超时")


class _FakeScreen:
    def __init__(self, available: QRect) -> None:
        self._available = QRect(available)

    def availableGeometry(self) -> QRect:
        return QRect(self._available)


def _click_control(overlay: Any, qt_app: Any, key: str) -> None:
    overlay._show_controls()
    qt_app.processEvents()
    box = overlay._control_boxes[key]
    event = SimpleNamespace(
        x=box.center().x(),
        y=box.center().y(),
        x_root=0,
        y_root=0,
    )
    assert overlay._on_press(event) == "break"
    qt_app.processEvents()


def test_thought_overlay_qt_smoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt_app: Any
) -> None:
    path = tmp_path / "live_thoughts.jsonl"
    overlay = thought_overlay.ThoughtOverlay(qt_app, path)
    try:
        overlay.show()
        qt_app.processEvents()

        flags = overlay.windowFlags()
        assert flags & Qt.WindowType.FramelessWindowHint
        assert flags & Qt.WindowType.WindowStaysOnTopHint
        assert flags & Qt.WindowType.Tool
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert overlay._window_opacity == pytest.approx(1.0)
        assert overlay.windowOpacity() == pytest.approx(1.0)
        assert thought_overlay.ThoughtOverlay.ALPHA_LEVELS == (1.0, 0.92, 0.80)
        assert overlay._mascot_pixmap is None
        assert overlay._mascot_photo is None
        assert overlay.display_mode == "collapsed"
        assert "等待第一句思路" in overlay.visible_text()
        assert overlay._layout_mode == "placeholder"
        assert overlay._width == overlay.WIDTH == 420
        assert overlay.MIN_HEIGHT <= overlay._height <= overlay.COLLAPSED_MAX_HEIGHT
        assert overlay._y + overlay._height == overlay._anchor_bottom
        assert overlay._y >= 0
        assert overlay.OUTER_MARGIN >= 14
        assert overlay.OUTLINE_WIDTH == pytest.approx(3.0)

        image = overlay.grab().toImage()
        assert image.hasAlphaChannel()
        assert image.pixelColor(0, 0).alpha() == 0
        body = overlay._body_rect()
        opaque = image.pixelColor(int(body.center().x()), int(body.center().y()))
        assert opaque.alpha() == 255

        overlay.cycle_alpha()
        assert overlay._window_opacity == pytest.approx(0.92)
        assert overlay.windowOpacity() == pytest.approx(0.92, abs=0.01)
        overlay.cycle_alpha()
        assert overlay._window_opacity == pytest.approx(0.80)
        overlay.cycle_alpha()
        assert overlay._window_opacity == pytest.approx(1.0)

        overlay.toggle_topmost()
        assert overlay._topmost is False
        assert not (overlay.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        assert overlay.isVisible()
        overlay.toggle_topmost()
        assert overlay._topmost is True
        assert overlay.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
        assert overlay.isVisible()

        overlay.increase_font()
        assert overlay._font_size == overlay.BASE_FONT_SIZE + 1
        overlay.decrease_font()
        overlay.decrease_font()
        assert overlay._font_size == overlay.BASE_FONT_SIZE - 1
        for _ in range(30):
            overlay.increase_font()
        assert overlay._font_size == overlay.MAX_FONT_SIZE == 18
        for _ in range(30):
            overlay.decrease_font()
        assert overlay._font_size == overlay.MIN_FONT_SIZE == 9
        overlay._set_font_size(overlay.BASE_FONT_SIZE)
        assert overlay._font_size == overlay.BASE_FONT_SIZE == 11

        assert overlay._controls_visible is False
        overlay._show_controls()
        qt_app.processEvents()
        assert overlay._controls_visible is True
        assert overlay._control_labels == {
            "pin": "置顶",
            "alpha": "透明",
            "sync": "同步A",
            "mode": "展开",
            "voice": "静音",
            "volume_down": "音-",
            "volume_up": "音+",
            "minus": "A-",
            "plus": "A+",
            "clear": "清空",
            "close": "×",
        }
        assert set(overlay._control_boxes) == set(overlay._control_labels)
        assert overlay._control_bar_rect.right() <= overlay._width - overlay.OUTER_MARGIN
        ordered_boxes = [
            overlay._control_boxes[key] for key in overlay._control_labels
        ]
        assert all(
            box.left() >= overlay._control_bar_rect.left()
            and box.right() <= overlay._control_bar_rect.right()
            for box in ordered_boxes
        )
        assert all(
            left.right() < right.left()
            for left, right in zip(ordered_boxes, ordered_boxes[1:])
        )
        assert overlay._control_foreground("pin") == thought_overlay.CONTROL_ACTIVE
        assert overlay._control_foreground("minus") == thought_overlay.CONTROL_FG

        monkeypatch.setattr(overlay, "_cursor_global_pos", lambda: QPoint(0, 0))
        overlay._hide_timer.start(overlay.HIDE_DELAY_MS)
        assert overlay._hide_timer.isActive()
        _wait_until_qt(qt_app, lambda: not overlay._controls_visible, timeout=2.0)
        assert overlay._hide_timer.isActive() is False

        monkeypatch.setattr(
            overlay,
            "_cursor_global_pos",
            lambda: QPoint(overlay._x + 20, overlay._y + 20),
        )
        overlay._show_controls()
        overlay._schedule_hide_controls()
        overlay._hide_controls_if_outside()
        assert overlay._controls_visible is True
        overlay._cancel_hide_job()
        assert overlay._hide_timer.isActive() is False

        assert thought_log.append_thought(
            "shop_action", "买下优惠券", ante=2, round_num=4, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        content = overlay.visible_text()
        assert "A2·R4 · " in content
        assert _overlay_thought_texts(overlay) == ["买下优惠券"]
        assert ("商店", thought_overlay.ACTION_COLORS["shop"]) in overlay._visible_badges
        assert overlay.display_mode == "collapsed"

        assert thought_log.append_thought(
            "discard_cards", "换掉两张杂牌", ante=2, round_num=4, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        assert _overlay_thought_texts(overlay) == ["换掉两张杂牌"]
        assert "买下优惠券" not in overlay.visible_text()
        collapsed_height = overlay._height
        collapsed_y = overlay._y
        collapsed_bottom = overlay._y + overlay._height
        assert collapsed_bottom == overlay._anchor_bottom
        assert collapsed_height <= overlay.COLLAPSED_MAX_HEIGHT

        _click_control(overlay, qt_app, "mode")
        assert overlay.display_mode == "expanded"
        assert _overlay_thought_texts(overlay) == ["买下优惠券", "换掉两张杂牌"]
        expanded_y = overlay._y
        assert overlay._y + overlay._height == collapsed_bottom
        assert overlay._height == overlay.EXPANDED_HEIGHT
        assert expanded_y < collapsed_y
        assert overlay._control_labels["mode"] == "收起"
        assert "买下优惠券" in overlay.visible_text()
        assert "换掉两张杂牌" in overlay.visible_text()

        _click_control(overlay, qt_app, "mode")
        assert overlay.display_mode == "collapsed"
        assert overlay._y + overlay._height == collapsed_bottom
        assert overlay._y > expanded_y
        assert _overlay_thought_texts(overlay) == ["换掉两张杂牌"]
        assert overlay._control_labels["mode"] == "展开"

        collapsed_y = overlay._y
        overlay._show_controls()
        qt_app.processEvents()
        event = SimpleNamespace(x=100, y=55, x_root=0, y_root=0)
        assert overlay._control_at(100, 55) is None
        assert overlay._in_grip(100, 55) is False
        assert overlay._on_double_click(event) == "break"
        qt_app.processEvents()
        assert overlay.display_mode == "expanded"
        assert overlay._y + overlay._height == collapsed_bottom
        assert overlay._y < collapsed_y
        overlay._show_controls()
        qt_app.processEvents()
        assert overlay._on_double_click(event) == "break"
        qt_app.processEvents()
        assert overlay.display_mode == "collapsed"
        assert overlay._y + overlay._height == collapsed_bottom

        overlay._show_controls()
        qt_app.processEvents()
        alpha_box = overlay._control_boxes["alpha"]
        overlay._on_double_click(
            SimpleNamespace(
                x=alpha_box.center().x(),
                y=alpha_box.center().y(),
                x_root=0,
                y_root=0,
            )
        )
        assert overlay._window_opacity == pytest.approx(1.0)  # 双击按钮不得重复触发

        _click_control(overlay, qt_app, "clear")
        assert "等待第一句思路" in overlay.visible_text()
        assert len(overlay._records) == 0
        assert overlay.display_mode == "collapsed"
        # “清空”只清屏幕，不删除日志文件；重新轮询不会复活旧记录。
        overlay._poll_log()
        qt_app.processEvents()
        assert _overlay_thought_texts(overlay) == []
    finally:
        if not overlay._closed:
            overlay.close()


def test_thought_overlay_qt_expands_within_current_screen_and_preserves_bottom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt_app: Any
) -> None:
    path = tmp_path / "live_thoughts.jsonl"
    overlay = thought_overlay.ThoughtOverlay(qt_app, path)
    try:
        overlay.show()
        qt_app.processEvents()
        assert thought_log.append_thought(
            "play_cards", "第一句", ante=3, round_num=8, path=path
        )
        assert thought_log.append_thought(
            "shop_action", "第二句", ante=3, round_num=8, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        overlay._show_controls()
        qt_app.processEvents()

        desktop = QRect(-1920, -300, 5760, 1440)
        monkeypatch.setattr(
            thought_overlay, "virtual_desktop_rect", lambda: QRect(desktop)
        )
        overlay._x = 2400
        overlay._anchor_bottom = 960
        overlay._apply_geometry()
        qt_app.processEvents()
        assert overlay._y + overlay._height == 960

        right_screen = _FakeScreen(QRect(1920, 40, 1920, 1000))
        screen_calls: list[tuple[float, float]] = []

        def fake_screen_at(point: QPoint) -> _FakeScreen:
            screen_calls.append((float(point.x()), float(point.y())))
            return right_screen

        monkeypatch.setattr(overlay, "_screen_at", fake_screen_at)
        overlay.toggle_mode()
        qt_app.processEvents()
        assert overlay.display_mode == "expanded"
        assert overlay._height == overlay.EXPANDED_HEIGHT
        assert overlay._y + overlay._height == 960
        assert overlay._y >= 40
        assert overlay._x == 2400
        assert screen_calls
        assert screen_calls[0][0] == overlay._x + overlay._width // 2
        assert screen_calls[0][1] == 959

        overlay.toggle_mode()
        qt_app.processEvents()
        assert overlay.display_mode == "collapsed"

        left_screen = _FakeScreen(QRect(-1920, -300, 1920, 1040))
        monkeypatch.setattr(overlay, "_screen_at", lambda point: left_screen)
        overlay._x = -1600
        overlay._anchor_bottom = -180
        overlay._apply_geometry()
        qt_app.processEvents()
        overlay.toggle_mode()
        qt_app.processEvents()
        assert overlay.display_mode == "expanded"
        assert overlay._x == -1600
        assert overlay._y == -300
        assert overlay._height == 120
        assert overlay._y + overlay._height == -180
    finally:
        if not overlay._closed:
            overlay.close()


def test_thought_overlay_qt_history_caps_at_50_and_scrolls_smoothly(
    tmp_path: Path, qt_app: Any
) -> None:
    path = tmp_path / "live_thoughts.jsonl"
    for index in range(55):
        assert thought_log.append_thought(
            "shop_action", f"批次 {index}", ante=1, round_num=1, path=path
        )
    overlay = thought_overlay.ThoughtOverlay(qt_app, path)
    try:
        overlay.show()
        overlay._poll_log()
        qt_app.processEvents()
        assert len(overlay._records) == 50
        assert overlay._records[0]["thought"] == "批次 5"
        assert _overlay_thought_texts(overlay) == ["批次 54"]

        _click_control(overlay, qt_app, "mode")
        assert overlay.display_mode == "expanded"
        assert overlay._history_max_scroll > 0
        assert overlay._history_scroll == pytest.approx(overlay._history_max_scroll)
        before_scroll = float(overlay._history_scroll or 0.0)
        before_texts = list(overlay._visible_thought_texts)
        assert "批次 54" in before_texts
        assert "批次 5" not in before_texts

        assert overlay._on_mousewheel(SimpleNamespace(delta=120)) == "break"
        assert overlay._scroll_timer.isActive()
        _wait_until_qt(qt_app, lambda: not overlay._scroll_timer.isActive())
        assert overlay._history_scroll == pytest.approx(before_scroll - 48.0)
        assert overlay._visible_thought_texts != before_texts

        assert overlay._on_mousewheel(SimpleNamespace(delta=-120)) == "break"
        _wait_until_qt(qt_app, lambda: not overlay._scroll_timer.isActive())
        assert overlay._history_scroll == pytest.approx(before_scroll)
        assert overlay._visible_thought_texts == before_texts
    finally:
        if not overlay._closed:
            overlay.close()


def test_thought_overlay_qt_mascot_and_width_resize(
    tmp_path: Path, qt_app: Any
) -> None:
    path = tmp_path / "live_thoughts.jsonl"
    mascot_path = tmp_path / "mascot.png"
    mascot_path.write_bytes(_solid_png(16, 16, (34, 197, 94, 255)))
    overlay = thought_overlay.ThoughtOverlay(qt_app, path, mascot=mascot_path)
    try:
        overlay.show()
        qt_app.processEvents()
        assert overlay._mascot_pixmap is not None, overlay._mascot_load_error
        assert overlay._mascot_pixmap.isNull() is False
        assert overlay._mascot_photo is overlay._mascot_pixmap
        assert overlay._mascot_path == mascot_path
        mascot_rect = overlay._mascot_rect()
        assert mascot_rect is not None
        assert mascot_rect.right() <= overlay._width - overlay.OUTER_MARGIN
        start_width = overlay._width

        overlay._show_controls()
        qt_app.processEvents()
        grip = overlay._grip_rect
        assert not grip.isEmpty()
        press = SimpleNamespace(
            x=grip.center().x(), y=grip.center().y(), x_root=500, y_root=300
        )
        assert overlay._on_press(press) == "break"
        assert overlay._drag_mode == "resize"
        assert overlay._on_drag(SimpleNamespace(x_root=460, y_root=300)) == "break"
        qt_app.processEvents()
        assert overlay._width == max(overlay.MIN_WIDTH, start_width - 40)
        assert overlay._mascot_pixmap is not None
        resized_rect = overlay._mascot_rect()
        assert resized_rect is not None
        assert resized_rect.right() <= overlay._width - overlay.OUTER_MARGIN
        overlay._on_release(SimpleNamespace())
        assert overlay._drag_mode is None
    finally:
        if not overlay._closed:
            overlay.close()


def test_thought_overlay_qt_drag_supports_negative_and_right_monitor_coordinates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt_app: Any
) -> None:
    path = tmp_path / "live_thoughts.jsonl"
    overlay = thought_overlay.ThoughtOverlay(qt_app, path)
    try:
        overlay.show()
        qt_app.processEvents()
        desktop = QRect(-1920, -1080, 5760, 2160)
        monkeypatch.setattr(
            thought_overlay, "virtual_desktop_rect", lambda: QRect(desktop)
        )

        def drag_to(target_x: int, target_y: int) -> None:
            press_x = overlay._x + 80
            press_y = overlay._y + 40
            press = SimpleNamespace(
                x=80, y=40, x_root=press_x, y_root=press_y
            )
            assert overlay._on_press(press) == "break"
            assert overlay._drag_mode == "move"
            drag = SimpleNamespace(
                x_root=target_x + overlay._move_dx,
                y_root=target_y + overlay._move_dy,
            )
            assert overlay._on_drag(drag) == "break"
            qt_app.processEvents()
            assert overlay._on_release(SimpleNamespace()) == "break"
            assert (overlay._x, overlay._y) == (target_x, target_y)
            assert overlay.geometry().x() == target_x
            assert overlay.geometry().y() == target_y
            assert overlay._y + overlay._height == overlay._anchor_bottom

        drag_to(-600, -50)
        assert overlay._x < 0 and overlay._y < 0
        drag_to(2150, 400)
        assert overlay._x > 1920
        assert overlay.geometry().x() == 2150

        press_x = overlay._x + 80
        press_y = overlay._y + 40
        assert overlay._on_press(
            SimpleNamespace(x=80, y=40, x_root=press_x, y_root=press_y)
        ) == "break"
        assert overlay._on_drag(
            SimpleNamespace(x_root=-10000, y_root=10000)
        ) == "break"
        assert overlay._on_release(SimpleNamespace()) == "break"
        assert overlay._x == desktop.x() - overlay._width + overlay.MIN_VISIBLE_WIDTH
        assert overlay._y == desktop.y() + desktop.height() - overlay.MIN_VISIBLE_HEIGHT
        assert overlay._x < 0
    finally:
        if not overlay._closed:
            overlay.close()


class _TokenFakeTTS:
    """可控语音替身：不联网、不发声；记录 token 并由测试触发两回调。"""

    def __init__(self, *, enabled: bool = True, volume: int = 80) -> None:
        self.enabled = enabled
        self.volume = volume
        self.spoken: list[str] = []
        self.tokens: list[Any] = []
        self.toggles = 0
        self.volume_adjustments: list[int] = []
        self.closed = 0
        self.on_playback_start: Any = None
        self.on_playback_done: Any = None

    def speak(self, text: str, token: Any = None) -> None:
        self.spoken.append(text)
        self.tokens.append(token)

    def toggle(self) -> bool:
        self.enabled = not self.enabled
        self.toggles += 1
        return self.enabled

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)

    def set_volume(self, value: int) -> int:
        self.volume = max(0, min(100, int(value)))
        return self.volume

    def adjust_volume(self, delta: int) -> int:
        self.volume_adjustments.append(int(delta))
        return self.set_volume(self.volume + int(delta))

    def close(self) -> None:
        self.closed += 1
        self.enabled = False


def test_thought_overlay_qt_voice_only_speaks_new_records_and_button_mutes(
    tmp_path: Path, qt_app: Any
) -> None:
    path = tmp_path / "live_thoughts.jsonl"
    tts = _TokenFakeTTS()
    assert thought_log.append_thought(
        "select_blind", "历史旧句", ante=1, round_num=1, path=path
    )
    overlay = thought_overlay.ThoughtOverlay(qt_app, path, tts=tts)
    try:
        overlay.show()
        overlay._poll_log()
        qt_app.processEvents()
        assert tts.spoken == []
        assert _overlay_thought_texts(overlay) == ["历史旧句"]

        assert thought_log.append_thought(
            "play_cards", "新一句", ante=2, round_num=3, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        assert tts.spoken == ["新一句"]
        new_token = tts.tokens[-1]
        assert overlay._token_for_record(overlay._records[-1]) == new_token
        assert _overlay_thought_texts(overlay) == ["历史旧句"]

        # 回调必须带同一条记录的 token；逐字机关闭时开播即显示全文。
        tts.on_playback_start(new_token, "新一句", 1200)
        qt_app.processEvents()
        assert _overlay_thought_texts(overlay) == ["新一句"]
        assert overlay._active_token == new_token

        overlay._show_controls()
        qt_app.processEvents()
        assert overlay._control_foreground("voice") == thought_overlay.CONTROL_ACTIVE
        assert overlay._control_labels["voice"] == "语音80%"
        _click_control(overlay, qt_app, "voice")
        assert tts.enabled is False
        assert tts.toggles == 1
        assert overlay._control_foreground("voice") == thought_overlay.CONTROL_FG
        assert overlay._control_labels["voice"] == "静音"
        _click_control(overlay, qt_app, "voice")
        assert tts.enabled is True
        assert tts.toggles == 2
        assert overlay._control_foreground("voice") == thought_overlay.CONTROL_ACTIVE
        assert overlay._control_labels["voice"] == "语音80%"

        overlay.close()
        assert tts.closed == 1
        assert tts.enabled is False
    finally:
        if not overlay._closed:
            overlay.close()


def test_thought_overlay_qt_volume_controls_labels_mute_and_voice_wheel(
    tmp_path: Path, qt_app: Any
) -> None:
    path = tmp_path / "live_thoughts.jsonl"
    for index in range(24):
        assert thought_log.append_thought(
            "shop_action", f"历史条目 {index}", ante=1, round_num=1, path=path
        )
    tts = _TokenFakeTTS(volume=95)
    overlay = thought_overlay.ThoughtOverlay(qt_app, path, tts=tts)
    try:
        overlay.show()
        overlay._poll_log()
        qt_app.processEvents()
        overlay._show_controls()
        qt_app.processEvents()
        assert overlay._control_labels["voice"] == "语音95%"

        _click_control(overlay, qt_app, "volume_up")
        assert tts.volume == 100
        assert overlay._control_labels["voice"] == "语音100%"
        _click_control(overlay, qt_app, "volume_down")
        assert tts.volume == 90
        assert overlay._control_labels["voice"] == "语音90%"

        tts.volume = 10
        overlay._show_controls()
        qt_app.processEvents()
        assert overlay._control_labels["voice"] == "语音10%"
        _click_control(overlay, qt_app, "volume_down")
        assert tts.volume == 0
        assert overlay._control_labels["voice"] == "语音0%"
        _click_control(overlay, qt_app, "volume_down")
        assert tts.volume == 0

        _click_control(overlay, qt_app, "voice")
        assert tts.enabled is False
        assert overlay._control_labels["voice"] == "静音"
        assert overlay._control_foreground("voice") == thought_overlay.CONTROL_FG
        _click_control(overlay, qt_app, "volume_up")
        assert tts.enabled is False, "调大音量只改数值，不得覆盖手动静音状态"
        assert tts.volume == 10
        assert overlay._control_labels["voice"] == "静音"
        _click_control(overlay, qt_app, "voice")
        assert tts.enabled is True
        assert overlay._control_labels["voice"] == "语音10%"

        _click_control(overlay, qt_app, "mode")
        assert overlay.display_mode == "expanded"
        assert overlay._history_max_scroll > 0
        before_scroll = float(overlay._history_scroll or 0.0)

        voice_rect = overlay._control_boxes["voice"]
        voice_point = voice_rect.center()
        assert (
            overlay._on_mousewheel(
                SimpleNamespace(x=voice_point.x(), y=voice_point.y(), delta=120)
            )
            == "break"
        )
        assert tts.volume == 20
        assert tts.volume_adjustments[-1] == 10
        assert overlay._control_labels["voice"] == "语音20%"
        assert overlay._history_scroll == pytest.approx(before_scroll)
        assert not overlay._scroll_timer.isActive()

        history_point = overlay._history_viewport.center()
        assert (
            overlay._on_mousewheel(
                SimpleNamespace(x=history_point.x(), y=history_point.y(), delta=120)
            )
            == "break"
        )
        assert tts.volume == 20, "在历史区域滚动不得误调音量"
        assert overlay._history_target_scroll == pytest.approx(
            before_scroll - overlay.SCROLL_STEP_PX
        )
        _wait_until_qt(qt_app, lambda: not overlay._scroll_timer.isActive())
        assert overlay._history_scroll == pytest.approx(
            before_scroll - overlay.SCROLL_STEP_PX
        )

        after_animation_scroll = float(overlay._history_scroll or 0.0)
        overlay._show_controls()
        qt_app.processEvents()
        assert overlay._control_labels["voice"] == "语音20%"
        voice_point = overlay._control_boxes["voice"].center()
        assert (
            overlay._on_mousewheel(
                SimpleNamespace(x=voice_point.x(), y=voice_point.y(), delta=-120)
            )
            == "break"
        )
        assert tts.volume == 10
        assert overlay._control_labels["voice"] == "语音10%"
        assert overlay._history_scroll == pytest.approx(after_animation_scroll)
        assert not overlay._scroll_timer.isActive()
    finally:
        if not overlay._closed:
            overlay.close()


def test_typewriter_env_parsing_defaults_zero_and_invalid(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert thought_overlay.DEFAULT_TYPEWRITER_MS == 65
    assert thought_overlay.typewriter_ms_from_env({}) == 65
    assert thought_overlay.typewriter_ms_from_env(
        {"BALATRO_TYPEWRITER_MS": "0"}
    ) == 0
    assert thought_overlay.typewriter_ms_from_env(
        {"BALATRO_TYPEWRITER_MS": " 20 "}
    ) == 20
    assert thought_overlay.typewriter_ms_from_env(
        {"BALATRO_TYPEWRITER_MS": "150"}
    ) == 150
    for bad in ("abc", "-1", "1.5"):
        assert thought_overlay.typewriter_ms_from_env(
            {"BALATRO_TYPEWRITER_MS": bad}
        ) == 65
    error_output = capsys.readouterr().err
    assert error_output.count("BALATRO_TYPEWRITER_MS") == 3


def test_thought_overlay_qt_voice_disabled_presents_latest_immediately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt_app: Any,
) -> None:
    monkeypatch.setenv("BALATRO_TYPEWRITER_MS", "20")
    path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        "select_blind", "历史旧句", ante=1, round_num=1, path=path
    )
    overlay = thought_overlay.ThoughtOverlay(qt_app, path)
    try:
        assert overlay._tts.enabled is False
        overlay.show()
        overlay.start()
        qt_app.processEvents()
        assert _overlay_thought_texts(overlay) == ["历史旧句"]

        thought = "甲，乙丙"
        assert thought_log.append_thought(
            "play_cards", thought, ante=1, round_num=2, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        # 静音时不受语音控制：立刻切到最新一条全文，不启动等待或打字动画。
        assert _overlay_thought_texts(overlay) == [thought]
        assert overlay._typewriter_active is False
        assert overlay._typewriter_waiting is False
        assert not overlay._typewriter_timer.isActive()
        assert not overlay._typewriter_fallback_timer.isActive()
    finally:
        if not overlay._closed:
            overlay.close()


def test_typewriter_callback_types_adaptively_and_falls_back_to_env_delay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt_app: Any,
) -> None:
    monkeypatch.setenv("BALATRO_TYPEWRITER_MS", "20")
    path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        "select_blind", "历史旧句", ante=1, round_num=1, path=path
    )
    tts = _TokenFakeTTS(enabled=True)
    overlay = thought_overlay.ThoughtOverlay(qt_app, path, tts=tts)
    try:
        overlay.show()
        overlay.start()
        qt_app.processEvents()

        # 无 duration：使用 BALATRO_TYPEWRITER_MS；标点后暂停 44ms。
        thought = "甲，乙丙"
        assert thought_log.append_thought(
            "play_cards", thought, ante=1, round_num=2, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        assert tts.spoken == [thought]
        token = tts.tokens[-1]
        assert overlay._token_for_record(overlay._records[-1]) == token
        assert _overlay_thought_texts(overlay) == ["历史旧句"]
        assert overlay._typewriter_waiting is False, "已有气泡时不得先显示旧句……"
        tts.on_playback_start(token, thought, None)
        qt_app.processEvents()
        assert overlay._active_token == token
        assert _overlay_thought_texts(overlay) == [thought[:1]]
        assert overlay._typewriter_active is True
        assert overlay._typewriter_base_delay == pytest.approx(20.0)
        assert overlay._typewriter_timer.interval() == 20

        _wait_until_qt(
            qt_app,
            lambda: _overlay_thought_texts(overlay) == [thought[:2]],
            timeout=1.0,
        )
        assert overlay._typewriter_timer.interval() == 44
        assert overlay._typewriter_delay_after("，", 150.0) == 260.0
        assert overlay._typewriter_delay_after("A", 150.0) == 150.0
        _wait_until_qt(
            qt_app,
            lambda: _overlay_thought_texts(overlay) == [thought],
            timeout=1.5,
        )
        assert overlay._typewriter_active is False
        assert not overlay._typewriter_timer.isActive()
        assert overlay._bubble_text_override is None

        # 极短音频：自适应间隔被钳制到 30ms。
        second = "十个字符长句测试一下"
        assert len(second) == 10
        assert thought_log.append_thought(
            "shop_action", second, ante=1, round_num=2, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        token2 = tts.tokens[-1]
        tts.on_playback_start(token2, second, 100)
        qt_app.processEvents()
        assert overlay._typewriter_base_delay == pytest.approx(30.0)
        assert _overlay_thought_texts(overlay) == [second[:1]]
        _wait_until_qt(
            qt_app,
            lambda: _overlay_thought_texts(overlay) == [second],
            timeout=2.0,
        )
    finally:
        if not overlay._closed:
            overlay.close()


def test_thought_overlay_qt_voice_driver_keeps_bubble_on_spoken_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt_app: Any,
) -> None:
    monkeypatch.setenv("BALATRO_TYPEWRITER_MS", "20")
    path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        "select_blind", "历史旧句", ante=1, round_num=1, path=path
    )
    tts = _TokenFakeTTS(enabled=True)
    overlay = thought_overlay.ThoughtOverlay(qt_app, path, tts=tts)
    try:
        overlay.show()
        overlay.start()
        qt_app.processEvents()
        assert _overlay_thought_texts(overlay) == ["历史旧句"]

        first = "第一句正在被朗读"
        assert thought_log.append_thought(
            "play_cards", first, ante=2, round_num=3, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        t1 = tts.tokens[-1]
        assert tts.spoken == [first]
        assert overlay._token_for_record(overlay._records[-1]) == t1
        assert _overlay_thought_texts(overlay) == ["历史旧句"]
        tts.on_playback_start(t1, first, 4000)
        qt_app.processEvents()
        assert overlay._active_token == t1
        assert overlay._typewriter_active is True
        current = _overlay_thought_texts(overlay)
        assert len(current) == 1 and first.startswith(current[0])

        second = "第二句应该只排队"
        assert thought_log.append_thought(
            "discard_cards", second, ante=2, round_num=3, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        t2 = tts.tokens[-1]
        current = _overlay_thought_texts(overlay)
        assert len(current) == 1 and first.startswith(current[0])
        assert second not in current

        third = "第三句最终播报并驱动字幕"
        assert thought_log.append_thought(
            "shop_action", third, ante=2, round_num=3, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        t3 = tts.tokens[-1]
        # 模拟真实 ThoughtTTS：第三条覆盖仍在 pending 的第二条。
        tts.on_playback_done(t2, "superseded")
        qt_app.processEvents()
        current = _overlay_thought_texts(overlay)
        assert len(current) == 1 and first.startswith(current[0])
        assert second not in current and third not in current
        assert overlay._active_token == t1
        assert overlay._tts_inflight == {t1, t3}

        # 展开历史仍实时包含全部记录，不因语音驱动而延迟。
        overlay.toggle_mode()
        qt_app.processEvents()
        assert overlay.display_mode == "expanded"
        items = _overlay_thought_texts(overlay)
        for expected in ("历史旧句", first, second, third):
            assert expected in items
        overlay.toggle_mode()
        qt_app.processEvents()
        assert overlay.display_mode == "collapsed"
        assert _overlay_thought_texts(overlay) == [first]

        # 第一句自然播完：气泡仍停在刚念完的完整第一句。
        tts.on_playback_done(t1, "completed")
        qt_app.processEvents()
        assert overlay._active_token == t1
        assert _overlay_thought_texts(overlay) == [first]

        # 第三句开播：此刻才切换标题/胶囊/正文并按第三句时长打字。
        expected_delay = max(30.0, min(140.0, 3000 / len(third) * 0.92))
        tts.on_playback_start(t3, third, 3000)
        qt_app.processEvents()
        assert overlay._active_token == t3
        assert overlay._display_record is overlay._records[-1]
        assert _overlay_thought_texts(overlay) == [third[:1]]
        assert overlay._typewriter_active is True
        assert overlay._typewriter_base_delay == pytest.approx(expected_delay)
        _wait_until_qt(
            qt_app,
            lambda: _overlay_thought_texts(overlay) == [third],
            timeout=2.0,
        )
        assert second not in _overlay_thought_texts(overlay)
    finally:
        if not overlay._closed:
            overlay.close()


def test_thought_overlay_qt_mute_during_playback_reveals_latest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt_app: Any,
) -> None:
    monkeypatch.setenv("BALATRO_TYPEWRITER_MS", "20")
    path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        "select_blind", "历史旧句", ante=1, round_num=1, path=path
    )
    tts = _TokenFakeTTS(enabled=True)
    overlay = thought_overlay.ThoughtOverlay(qt_app, path, tts=tts)
    try:
        overlay.show()
        overlay.start()
        qt_app.processEvents()
        first = "第一句还在播放"
        assert thought_log.append_thought(
            "play_cards", first, ante=1, round_num=2, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        t1 = tts.tokens[-1]
        tts.on_playback_start(t1, first, 4000)
        qt_app.processEvents()
        assert overlay._typewriter_active is True

        second = "第二句等待播放时被静音追平"
        assert thought_log.append_thought(
            "discard_cards", second, ante=1, round_num=2, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        t2 = tts.tokens[-1]
        assert overlay._active_token == t1
        assert first.startswith(_overlay_thought_texts(overlay)[0])
        assert overlay._tts_inflight == {t1, t2}

        overlay._show_controls()
        qt_app.processEvents()
        _click_control(overlay, qt_app, "voice")
        qt_app.processEvents()
        assert tts.enabled is False
        assert overlay._control_labels["voice"] == "静音"
        assert _overlay_thought_texts(overlay) == [second]
        assert overlay._active_token == t2
        assert overlay._typewriter_active is False
        assert overlay._typewriter_waiting is False
        assert not overlay._typewriter_timer.isActive()
        assert not overlay._typewriter_fallback_timer.isActive()
        assert overlay._tts_inflight == set()

        # 延迟到达的旧回调必须被忽略，不得把气泡拉回旧句。
        tts.on_playback_start(t1, first, 4000)
        tts.on_playback_done(t1, "stopped")
        tts.on_playback_done(t2, "stopped")
        qt_app.processEvents()
        assert _overlay_thought_texts(overlay) == [second]

        third = "静音时新句立即显示全文"
        spoken_before = list(tts.spoken)
        assert thought_log.append_thought(
            "shop_action", third, ante=1, round_num=2, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        assert tts.spoken == spoken_before, "静音状态不得再调用 TTS"
        assert _overlay_thought_texts(overlay) == [third]
        assert overlay._active_token == overlay._token_for_record(overlay._records[-1])
    finally:
        if not overlay._closed:
            overlay.close()


def test_thought_overlay_qt_error_done_reveals_latest_and_clears_waiting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt_app: Any,
) -> None:
    monkeypatch.setenv("BALATRO_TYPEWRITER_MS", "20")
    path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        "select_blind", "历史旧句", ante=1, round_num=1, path=path
    )
    tts = _TokenFakeTTS(enabled=True)
    overlay = thought_overlay.ThoughtOverlay(qt_app, path, tts=tts)
    try:
        overlay.show()
        overlay.start()
        qt_app.processEvents()
        first = "第一句正常开播"
        assert thought_log.append_thought(
            "play_cards", first, ante=1, round_num=2, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        t1 = tts.tokens[-1]
        tts.on_playback_start(t1, first, 4000)
        qt_app.processEvents()
        _wait_until_qt(
            qt_app,
            lambda: _overlay_thought_texts(overlay) == [first],
            timeout=2.0,
        )

        second = "第二句合成失败时的兜底"
        assert thought_log.append_thought(
            "discard_cards", second, ante=1, round_num=2, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        t2 = tts.tokens[-1]
        assert overlay._active_token == t1
        assert second not in _overlay_thought_texts(overlay)

        tts.on_playback_done(t1, "completed")
        qt_app.processEvents()
        assert overlay._active_token == t1
        assert _overlay_thought_texts(overlay) == [first]

        tts.on_playback_done(t2, "error")
        qt_app.processEvents()
        assert _overlay_thought_texts(overlay) == [second]
        assert overlay._active_token == t2
        assert overlay._display_record is overlay._records[-1]
        assert overlay._typewriter_active is False
        assert overlay._typewriter_waiting is False
        assert not overlay._typewriter_fallback_timer.isActive()

        # 空/等待态下首句合成报错：也必须从 …… 兜底切到完整最新句。
        overlay.clear_view()
        qt_app.processEvents()
        third = "首句合成超时也必须兜底显示"
        assert thought_log.append_thought(
            "shop_action", third, ante=1, round_num=2, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        t3 = tts.tokens[-1]
        assert overlay._typewriter_waiting is True
        assert "……" in overlay.visible_text()
        assert overlay._typewriter_fallback_timer.isActive()
        tts.on_playback_done(t3, "error")
        qt_app.processEvents()
        assert _overlay_thought_texts(overlay) == [third]
        assert overlay._active_token == t3
        assert overlay._typewriter_waiting is False
        assert not overlay._typewriter_fallback_timer.isActive()
    finally:
        if not overlay._closed:
            overlay.close()


def test_typewriter_waiting_placeholder_fallback_reveals_latest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt_app: Any,
) -> None:
    monkeypatch.setenv("BALATRO_TYPEWRITER_MS", "12")
    path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        "select_blind", "历史旧句", ante=1, round_num=1, path=path
    )
    tts = _TokenFakeTTS(enabled=True)
    overlay = thought_overlay.ThoughtOverlay(qt_app, path, tts=tts)
    assert overlay.TYPEWRITER_FALLBACK_MS == 2000
    overlay.TYPEWRITER_FALLBACK_MS = 90
    try:
        overlay.show()
        overlay.start()
        qt_app.processEvents()
        overlay.clear_view()
        overlay._poll_log()
        qt_app.processEvents()

        thought = "语音一直没开播时等待兜底"
        assert thought_log.append_thought(
            "play_cards", thought, ante=2, round_num=3, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        assert tts.spoken == [thought]
        assert overlay._typewriter_waiting is True
        assert overlay._typewriter_active is False
        assert "……" in overlay.visible_text()
        assert overlay._typewriter_fallback_timer.isActive()
        assert overlay._typewriter_fallback_timer.interval() == 90
        started = time.monotonic()

        _wait_until_qt(
            qt_app,
            lambda: _overlay_thought_texts(overlay) == [thought],
            timeout=1.2,
        )
        elapsed = time.monotonic() - started
        assert elapsed >= 0.075, f"兜底过早触发（{elapsed:.3f}s）"
        assert overlay._typewriter_waiting is False
        assert overlay._typewriter_active is False
        assert not overlay._typewriter_fallback_timer.isActive()
        assert overlay._active_token == tts.tokens[-1]
    finally:
        if not overlay._closed:
            overlay.close()


def test_typewriter_zero_disables_animation_when_voice_starts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt_app: Any,
) -> None:
    monkeypatch.setenv("BALATRO_TYPEWRITER_MS", "0")
    path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        "select_blind", "历史旧句", ante=1, round_num=1, path=path
    )
    tts = _TokenFakeTTS(enabled=True)
    overlay = thought_overlay.ThoughtOverlay(qt_app, path, tts=tts)
    try:
        assert overlay.typewriter_ms == 0
        overlay.show()
        overlay.start()
        qt_app.processEvents()
        thought = "语音开启但打字机关闭"
        assert thought_log.append_thought(
            "shop_action", thought, ante=1, round_num=2, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        token = tts.tokens[-1]
        assert _overlay_thought_texts(overlay) == ["历史旧句"]
        tts.on_playback_start(token, thought, 3000)
        qt_app.processEvents()
        assert _overlay_thought_texts(overlay) == [thought]
        assert overlay._active_token == token
        assert overlay._typewriter_active is False
        assert overlay._typewriter_waiting is False
        assert not overlay._typewriter_timer.isActive()
        assert not overlay._typewriter_fallback_timer.isActive()
    finally:
        if not overlay._closed:
            overlay.close()


def test_typewriter_expand_collapse_clear_and_close_cancel_animation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt_app: Any,
) -> None:
    monkeypatch.setenv("BALATRO_TYPEWRITER_MS", "20")
    path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        "select_blind", "历史一句", ante=1, round_num=1, path=path
    )
    tts = _TokenFakeTTS(enabled=True)
    overlay = thought_overlay.ThoughtOverlay(qt_app, path, tts=tts)
    try:
        overlay.show()
        overlay.start()
        qt_app.processEvents()

        first = "这是一句会触发逐字显示的较长文字"
        assert thought_log.append_thought(
            "play_cards", first, ante=1, round_num=2, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        t1 = tts.tokens[-1]
        tts.on_playback_start(t1, first, 4000)
        qt_app.processEvents()
        assert overlay._typewriter_active is True
        assert overlay._typewriter_timer.isActive()

        overlay.toggle_mode()
        assert overlay.display_mode == "expanded"
        assert overlay._typewriter_active is False
        assert overlay._typewriter_waiting is False
        assert not overlay._typewriter_timer.isActive()
        assert not overlay._typewriter_fallback_timer.isActive()
        assert first in _overlay_thought_texts(overlay)

        # 展开状态下收到新句：话术仍入语音槽，历史立即完整显示，不起逐字/等待。
        while_expanded = "展开时到达的新句"
        assert thought_log.append_thought(
            "shop_action", while_expanded, ante=1, round_num=2, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        assert overlay.display_mode == "expanded"
        assert while_expanded in _overlay_thought_texts(overlay)
        assert overlay._typewriter_waiting is False
        assert not overlay._typewriter_timer.isActive()
        assert not overlay._typewriter_fallback_timer.isActive()

        overlay.toggle_mode()
        assert overlay.display_mode == "collapsed"
        # 收起态仍优先当前正在念的第一句；后续开播回调才切到新句。
        assert _overlay_thought_texts(overlay) == [first]
        assert not overlay._typewriter_timer.isActive()
        assert overlay._typewriter_active is False
        t2 = tts.tokens[-1]
        tts.on_playback_start(t2, while_expanded, 4000)
        qt_app.processEvents()
        assert _overlay_thought_texts(overlay) == [while_expanded[:1]]
        assert overlay._typewriter_active is True
        assert overlay._typewriter_timer.isActive()

        overlay.clear_view()
        assert len(overlay._records) == 0
        assert overlay._layout_mode == "placeholder"
        assert "等待第一句思路" in overlay.visible_text()
        assert overlay._typewriter_active is False
        assert overlay._typewriter_waiting is False
        assert not overlay._typewriter_timer.isActive()
        assert not overlay._typewriter_fallback_timer.isActive()
        assert overlay._bubble_text_override is None
        assert len(overlay._token_to_record) == 0
        assert len(overlay._record_tokens) == 0

        third = "第三段会关闭窗口"
        assert thought_log.append_thought(
            "play_cards", third, ante=1, round_num=2, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        t3 = tts.tokens[-1]
        tts.on_playback_start(t3, third, 4000)
        qt_app.processEvents()
        assert overlay._typewriter_active is True
        overlay.close()
        assert overlay._closed is True
        assert overlay._typewriter_active is False
        assert not overlay._typewriter_timer.isActive()
        assert not overlay._typewriter_fallback_timer.isActive()
    finally:
        if not overlay._closed:
            overlay.close()


def test_thought_overlay_qt_token_map_rolls_with_record_window(
    tmp_path: Path, qt_app: Any
) -> None:
    path = tmp_path / "live_thoughts.jsonl"
    for index in range(55):
        assert thought_log.append_thought(
            "shop_action", f"批次 {index}", ante=1, round_num=1, path=path
        )
    overlay = thought_overlay.ThoughtOverlay(qt_app, path)
    try:
        overlay.show()
        overlay._poll_log()
        qt_app.processEvents()
        assert len(overlay._records) == 50
        assert set(overlay._token_to_record) == set(range(6, 56))
        assert set(overlay._record_tokens.values()) == set(range(6, 56))
        assert overlay._next_token == 56
        assert overlay._active_token == 55
        assert overlay._token_for_record(overlay._records[-1]) == 55

        assert thought_log.append_thought(
            "play_cards", "第 56 条", ante=1, round_num=2, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        assert len(overlay._records) == 50
        assert set(overlay._token_to_record) == set(range(7, 57))
        assert overlay._token_for_record(overlay._records[-1]) == 56
        assert overlay._active_token == 56
        assert _overlay_thought_texts(overlay) == ["第 56 条"]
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


def test_idle_env_parsing_defaults_and_invalid(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert thought_overlay.DEFAULT_IDLE_ANIMATION is True
    assert thought_overlay.DEFAULT_IDLE_QUIP_SECONDS == 8.0
    assert thought_overlay.idle_settings_from_env({}) == (True, 8.0)
    for raw in ("0", "false", " OFF "):
        assert thought_overlay.idle_settings_from_env(
            {"BALATRO_IDLE_ANIMATION": raw}
        ) == (False, 8.0)
    for raw in ("1", "true", "yes", "on", "unexpected"):
        assert thought_overlay.idle_settings_from_env(
            {"BALATRO_IDLE_ANIMATION": raw}
        )[0] is True

    assert thought_overlay.idle_settings_from_env(
        {"BALATRO_IDLE_QUIP_SECONDS": "0"}
    ) == (True, 0.0)
    assert thought_overlay.idle_settings_from_env(
        {"BALATRO_IDLE_QUIP_SECONDS": " 12.5 "}
    ) == (True, 12.5)
    assert thought_overlay.idle_settings_from_env(
        {"BALATRO_IDLE_QUIP_SECONDS": "  "}
    ) == (True, 8.0)
    assert capsys.readouterr().err == ""

    for bad in ("abc", "-1", "nan", "inf"):
        assert thought_overlay.idle_settings_from_env(
            {"BALATRO_IDLE_QUIP_SECONDS": bad}
        ) == (True, 8.0)
    error_output = capsys.readouterr().err
    assert error_output.count("BALATRO_IDLE_QUIP_SECONDS") == 4


@pytest.mark.parametrize(
    ("action", "pool_key"),
    [
        ("play_cards", "play_discard"),
        ("discard_cards", "play_discard"),
        ("shop_action", "shop"),
        ("select_blind", "general"),
        ("start_run", "general"),
    ],
)
def test_idle_quip_pool_follows_latest_action(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt_app: Any,
    action: str,
    pool_key: str,
) -> None:
    monkeypatch.setenv("BALATRO_IDLE_ANIMATION", "1")
    monkeypatch.setenv("BALATRO_IDLE_QUIP_SECONDS", "8.0")
    clock = [1000.0]
    monkeypatch.setattr(
        thought_overlay,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0]),
    )
    path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        action, "先做一步判断", ante=2, round_num=4, path=path
    )
    overlay = thought_overlay.ThoughtOverlay(qt_app, path)
    try:
        overlay.show()
        overlay.start()
        qt_app.processEvents()
        clock[0] += 8.0
        overlay._idle_tick()
        qt_app.processEvents()
        assert overlay._idle_stage == 2
        assert overlay._idle_pool_key() == pool_key
        assert overlay._idle_quip_text in thought_overlay.IDLE_QUIP_POOLS[pool_key]
        assert overlay._visible_thought_texts == [overlay._idle_quip_text]
        assert overlay._visible_badges == [
            ("思考", thought_overlay.IDLE_BADGE_COLOR)
        ]
    finally:
        if not overlay._closed:
            overlay.close()


def test_idle_three_stages_are_local_and_never_pollute_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt_app: Any,
) -> None:
    monkeypatch.setenv("BALATRO_IDLE_ANIMATION", "1")
    monkeypatch.setenv("BALATRO_IDLE_QUIP_SECONDS", "8.0")
    clock = [1000.0]
    monkeypatch.setattr(
        thought_overlay,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0]),
    )
    path = tmp_path / "live_thoughts.jsonl"
    real_thought = "先打一对探探路"
    assert thought_log.append_thought(
        "play_cards", real_thought, ante=3, round_num=5, path=path
    )
    before_bytes = path.read_bytes()
    overlay = thought_overlay.ThoughtOverlay(qt_app, path)
    overlay._idle_rng = thought_overlay.random.Random(7)
    try:
        overlay.show()
        overlay.start()
        qt_app.processEvents()
        assert overlay._idle_stage == 0

        clock[0] = 1000.0 + 2.9
        overlay._idle_tick()
        qt_app.processEvents()
        assert overlay._idle_stage == 0
        assert overlay._idle_tail_scales() == (1.0, 1.0)
        assert _overlay_thought_texts(overlay) == [real_thought]
        assert "思考中" not in overlay._visible_texts[1]

        clock[0] = 1000.0 + 3.0
        overlay._idle_tick()
        qt_app.processEvents()
        assert overlay._idle_stage == 1
        assert overlay._visible_badges == [
            ("出牌", thought_overlay.ACTION_COLORS["play"])
        ]
        assert _overlay_thought_texts(overlay) == [real_thought]
        assert "思考中" in overlay._visible_texts[1]
        assert overlay._idle_tail_scales() != (1.0, 1.0)
        meta_at_3s = overlay._visible_texts[1]

        clock[0] = 1000.0 + 3.4
        overlay._idle_tick()
        qt_app.processEvents()
        assert overlay._visible_texts[1].endswith("思考中...")
        assert overlay._visible_texts[1] != meta_at_3s

        clock[0] = 1000.0 + 8.0
        overlay._idle_tick()
        qt_app.processEvents()
        assert overlay._idle_stage == 2
        first_quip = overlay._idle_quip_text
        assert first_quip in thought_overlay.IDLE_QUIP_POOLS["play_discard"]
        assert overlay._visible_badges == [
            ("思考", thought_overlay.IDLE_BADGE_COLOR)
        ]
        assert _overlay_thought_texts(overlay) == [first_quip]
        assert "思考中" in overlay._visible_texts[1]
        assert len(overlay._records) == 1
        assert overlay._records[-1]["thought"] == real_thought
        assert path.read_bytes() == before_bytes

        clock[0] = 1000.0 + 17.0
        overlay._idle_tick()
        qt_app.processEvents()
        second_quip = overlay._idle_quip_text
        assert second_quip != first_quip
        assert second_quip in thought_overlay.IDLE_QUIP_POOLS["play_discard"]
        assert overlay._idle_quip_bucket == 1
        assert _overlay_thought_texts(overlay) == [second_quip]
        assert path.read_bytes() == before_bytes

        clock[0] = 1000.0 + 25.0
        overlay._idle_tick()
        qt_app.processEvents()
        assert overlay._idle_stage == 3
        assert overlay._visible_texts[1] == "长思考 / 压缩中 · 已等待 25s"
        assert overlay._visible_badges == [
            ("思考", thought_overlay.IDLE_BADGE_COLOR)
        ]
        assert len(overlay._records) == 1
        assert path.read_bytes() == before_bytes

        clock[0] = 1000.0 + 26.2
        overlay._idle_tick()
        qt_app.processEvents()
        assert overlay._visible_texts[1] == "长思考 / 压缩中 · 已等待 26s"
        period = 1.6 if overlay._idle_stage >= 2 else 2.8
        assert overlay._idle_mascot_offset() == pytest.approx(
            thought_overlay.IDLE_MASCOT_BOB_PX
            * __import__("math").sin(2.0 * __import__("math").pi * 26.2 / period),
            abs=1e-9,
        )
    finally:
        if not overlay._closed:
            overlay.close()


def test_idle_resets_immediately_on_new_thought(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt_app: Any,
) -> None:
    monkeypatch.setenv("BALATRO_IDLE_ANIMATION", "1")
    monkeypatch.setenv("BALATRO_IDLE_QUIP_SECONDS", "8.0")
    clock = [2000.0]
    monkeypatch.setattr(
        thought_overlay,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0]),
    )
    path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        "shop_action", "先买一张小丑牌", ante=2, round_num=3, path=path
    )
    overlay = thought_overlay.ThoughtOverlay(qt_app, path)
    try:
        overlay.show()
        overlay.start()
        qt_app.processEvents()
        clock[0] += 9.0
        overlay._idle_tick()
        qt_app.processEvents()
        assert overlay._idle_stage == 2
        assert overlay._idle_quip_text is not None

        new_thought = "新的判断：先留下这张牌"
        assert thought_log.append_thought(
            "play_cards", new_thought, ante=2, round_num=4, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        assert overlay._idle_stage == 0
        assert overlay._idle_elapsed == 0.0
        assert overlay._idle_quip_text is None
        assert overlay._idle_timer.isActive()
        assert _overlay_thought_texts(overlay) == [new_thought]
        assert "思考中" not in overlay._visible_texts[1]
        assert overlay._visible_badges == [
            ("出牌", thought_overlay.ACTION_COLORS["play"])
        ]
        assert len(overlay._records) == 2

        clock[0] += 3.0
        overlay._idle_tick()
        qt_app.processEvents()
        assert overlay._idle_stage == 1
        assert _overlay_thought_texts(overlay) == [new_thought]
        assert "思考中" in overlay._visible_texts[1]
    finally:
        if not overlay._closed:
            overlay.close()


def test_idle_waits_for_voice_and_pauses_while_expanded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt_app: Any,
) -> None:
    monkeypatch.setenv("BALATRO_IDLE_ANIMATION", "1")
    monkeypatch.setenv("BALATRO_IDLE_QUIP_SECONDS", "8.0")
    clock = [3000.0]
    monkeypatch.setattr(
        thought_overlay,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0]),
    )
    path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        "select_blind", "先看盲注再决定", ante=1, round_num=1, path=path
    )
    tts = _TokenFakeTTS()
    overlay = thought_overlay.ThoughtOverlay(qt_app, path, tts=tts)
    try:
        overlay.show()
        overlay.start()
        qt_app.processEvents()

        spoken = "正在播报的新句"
        assert thought_log.append_thought(
            "play_cards", spoken, ante=1, round_num=2, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        assert tts.spoken == [spoken]
        token = tts.tokens[-1]
        assert overlay._tts_busy is True
        assert _overlay_thought_texts(overlay) == ["先看盲注再决定"]

        clock[0] += 30.0
        overlay._idle_tick()
        qt_app.processEvents()
        assert overlay._idle_stage == 0
        assert not overlay._idle_timer.isActive()
        assert _overlay_thought_texts(overlay) == ["先看盲注再决定"]
        assert "思考中" not in overlay._visible_texts[1]

        tts.on_playback_start(token, spoken, 1200)
        qt_app.processEvents()
        assert _overlay_thought_texts(overlay) == [spoken]
        clock[0] += 30.0
        overlay._idle_tick()
        qt_app.processEvents()
        assert overlay._idle_stage == 0
        assert not overlay._idle_timer.isActive()
        assert _overlay_thought_texts(overlay) == [spoken]

        tts.on_playback_done(token, "completed")
        qt_app.processEvents()
        assert overlay._tts_busy is False
        clock[0] += 3.0
        overlay._idle_tick()
        qt_app.processEvents()
        assert overlay._idle_stage == 1
        assert "思考中" in overlay._visible_texts[1]
        assert _overlay_thought_texts(overlay) == [spoken]

        overlay._show_controls()
        qt_app.processEvents()
        _click_control(overlay, qt_app, "mode")
        assert overlay.display_mode == "expanded"
        assert overlay._layout_mode == "history"
        assert overlay._idle_stage == 0
        assert not overlay._idle_timer.isActive()
        assert set(_overlay_thought_texts(overlay)) == {
            "先看盲注再决定",
            spoken,
        }

        clock[0] += 20.0
        overlay._idle_tick()
        qt_app.processEvents()
        assert overlay._idle_stage == 0
        assert not overlay._idle_timer.isActive()
        assert overlay._layout_mode == "history"

        overlay._show_controls()
        qt_app.processEvents()
        _click_control(overlay, qt_app, "mode")
        assert overlay.display_mode == "collapsed"
        assert overlay._idle_stage >= 1
        assert overlay._idle_timer.isActive()
        assert _overlay_thought_texts(overlay) == [spoken]
    finally:
        if not overlay._closed:
            overlay.close()


def test_idle_animation_disabled_and_quip_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt_app: Any,
) -> None:
    clock = [4000.0]
    monkeypatch.setattr(
        thought_overlay,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0]),
    )
    path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        "shop_action", "买下这张小丑牌", ante=4, round_num=7, path=path
    )
    real_thought = "买下这张小丑牌"

    monkeypatch.setenv("BALATRO_IDLE_ANIMATION", "0")
    disabled = thought_overlay.ThoughtOverlay(qt_app, path)
    try:
        disabled.show()
        disabled.start()
        qt_app.processEvents()
        clock[0] += 30.0
        disabled._idle_tick()
        qt_app.processEvents()
        assert disabled._idle_stage == 0
        assert disabled._idle_elapsed == 0.0
        assert not disabled._idle_timer.isActive()
        assert disabled._idle_tail_scales() == (1.0, 1.0)
        assert _overlay_thought_texts(disabled) == [real_thought]
        assert "思考中" not in disabled._visible_texts[1]
    finally:
        if not disabled._closed:
            disabled.close()

    monkeypatch.setenv("BALATRO_IDLE_ANIMATION", "1")
    monkeypatch.setenv("BALATRO_IDLE_QUIP_SECONDS", "0")
    clock[0] = 5000.0
    no_quip = thought_overlay.ThoughtOverlay(qt_app, path)
    try:
        no_quip.show()
        no_quip.start()
        qt_app.processEvents()
        assert no_quip.idle_quip_seconds == 0.0
        clock[0] += 3.0
        no_quip._idle_tick()
        qt_app.processEvents()
        assert no_quip._idle_stage == 1
        assert "思考中" in no_quip._visible_texts[1]
        assert _overlay_thought_texts(no_quip) == [real_thought]

        clock[0] += 5.0
        no_quip._idle_tick()
        qt_app.processEvents()
        assert no_quip._idle_stage == 1
        assert no_quip._idle_quip_text is None
        assert _overlay_thought_texts(no_quip) == [real_thought]

        clock[0] += 17.0
        no_quip._idle_tick()
        qt_app.processEvents()
        assert no_quip._idle_stage == 3
        assert no_quip._visible_texts[1] == "长思考 / 压缩中 · 已等待 25s"
        assert _overlay_thought_texts(no_quip) == [real_thought]
        assert no_quip._visible_badges == [
            ("商店", thought_overlay.ACTION_COLORS["shop"])
        ]
    finally:
        if not no_quip._closed:
            no_quip.close()


# ------------------------------------------------------------------ 小鲸鱼挂件
WHALE_ASSET = PROJECT_ROOT / "assets" / "whale_mascot.png"


def _whale_mouse(
    x: float, y: float, global_x: float, global_y: float
) -> SimpleNamespace:
    return SimpleNamespace(
        x=float(x),
        y=float(y),
        x_root=float(global_x),
        y_root=float(global_y),
    )


class _RightClickEvent:
    def __init__(self, global_x: float, global_y: float) -> None:
        self._global_x = global_x
        self._global_y = global_y
        self.accepted = False

    def button(self) -> Qt.MouseButton:
        return Qt.MouseButton.RightButton

    def globalPosition(self) -> QPointF:
        return QPointF(self._global_x, self._global_y)

    def accept(self) -> None:
        self.accepted = True


def test_whale_mascot_env_config_defaults_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert thought_overlay.DEFAULT_MASCOT_PATH == (
        PROJECT_ROOT / "assets" / "whale_mascot.png"
    )
    assert WHALE_ASSET.is_file(), "缺少本地小鲸鱼素材 assets/whale_mascot.png"
    assert thought_overlay.DEFAULT_MASCOT_SIZE == 112
    assert thought_overlay.MIN_MASCOT_SIZE == 64
    assert thought_overlay.MAX_MASCOT_SIZE == 220

    assert thought_overlay.mascot_path_from_env(None, {}) == (
        thought_overlay.DEFAULT_MASCOT_PATH
    )
    assert thought_overlay.mascot_path_from_env(
        None, {"BALATRO_MASCOT_PATH": "assets/custom.png"}
    ) == (PROJECT_ROOT / "assets" / "custom.png")
    absolute = tmp_path / "custom.png"
    assert thought_overlay.mascot_path_from_env(
        None, {"BALATRO_MASCOT_PATH": str(absolute)}
    ) == absolute
    explicit = tmp_path / "explicit.png"
    assert thought_overlay.mascot_path_from_env(
        explicit, {"BALATRO_MASCOT_PATH": str(absolute)}
    ) == explicit
    assert thought_overlay.mascot_path_from_env(
        None, {"BALATRO_MASCOT_PATH": "   "}
    ) == thought_overlay.DEFAULT_MASCOT_PATH

    assert thought_overlay.mascot_size_from_env({}) == 112
    assert thought_overlay.mascot_size_from_env(
        {"BALATRO_MASCOT_SIZE": "0"}
    ) == 0
    assert thought_overlay.mascot_size_from_env(
        {"BALATRO_MASCOT_SIZE": "1"}
    ) == 64
    assert thought_overlay.mascot_size_from_env(
        {"BALATRO_MASCOT_SIZE": " 120 "}
    ) == 120
    assert thought_overlay.mascot_size_from_env(
        {"BALATRO_MASCOT_SIZE": "9999"}
    ) == 220
    capsys.readouterr()
    for invalid in ("not-a-number", "-3"):
        assert thought_overlay.mascot_size_from_env(
            {"BALATRO_MASCOT_SIZE": invalid}
        ) == 112
    error = capsys.readouterr().err
    assert "BALATRO_MASCOT_SIZE" in error

def test_whale_widget_default_layout_mirror_and_graceful_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt_app: Any,
) -> None:
    monkeypatch.delenv("BALATRO_MASCOT_PATH", raising=False)
    monkeypatch.delenv("BALATRO_MASCOT_SIZE", raising=False)
    log_path = tmp_path / "live_thoughts.jsonl"
    overlay = thought_overlay.ThoughtOverlay(
        qt_app, log_path, state_path=tmp_path / "state.json"
    )
    try:
        overlay.show()
        overlay._poll_log()
        qt_app.processEvents()
        assert overlay._has_mascot()
        assert overlay._mascot_path == thought_overlay.DEFAULT_MASCOT_PATH
        assert overlay._mascot_pixmap is not None
        assert overlay._mascot_pixmap.hasAlphaChannel()
        assert overlay._mascot_pixmap.height() == 112
        assert overlay._mascot_pixmap.width() <= overlay.MAX_MASCOT_SIZE
        assert overlay._bubble_height >= overlay.MIN_HEIGHT
        assert overlay._height == (
            overlay._bubble_height + overlay._mascot_area_height()
        )
        mascot_rect = overlay._mascot_rect()
        assert mascot_rect is not None
        assert mascot_rect.bottom() == pytest.approx(overlay._height)
        assert mascot_rect.right() == pytest.approx(
            overlay._width - overlay.OUTER_MARGIN
        )
        assert overlay._mirrored is False

        available = overlay._available_geometry_for_window()
        anchor_before = overlay._anchor_bottom
        overlay._x = int(available.x() + 10)
        overlay._anchor_bottom = anchor_before
        overlay._apply_geometry()
        assert overlay._mirrored is True
        left_rect = overlay._mascot_rect()
        assert left_rect is not None
        assert left_rect.left() == pytest.approx(overlay.OUTER_MARGIN)
        assert overlay._y + overlay._height == anchor_before

        assert thought_log.append_thought(
            "play_cards", "鲸鱼读取新思路测试", ante=2, round_num=3, path=log_path
        )
        overlay._poll_log()
        qt_app.processEvents()
        assert overlay._layout_mode == "bubble"
        assert overlay._height == (
            overlay._bubble_height + overlay._mascot_area_height()
        )
        anchored = overlay._mascot_rect()
        assert anchored is not None and anchored.bottom() == pytest.approx(
            overlay._height
        )
        assert overlay._y + overlay._height == anchor_before
    finally:
        if not overlay._closed:
            overlay.close()

    # 缺失文件优雅回退纯气泡，不留空白占位。
    monkeypatch.setenv(
        "BALATRO_MASCOT_PATH", str(tmp_path / "missing-mascot.png")
    )
    missing = thought_overlay.ThoughtOverlay(
        qt_app, tmp_path / "missing.jsonl", state_path=tmp_path / "missing.json"
    )
    try:
        missing.show()
        qt_app.processEvents()
        assert not missing._has_mascot()
        assert missing._mascot_pixmap is None
        assert missing._height == missing._bubble_height
        assert missing._height <= missing.COLLAPSED_MAX_HEIGHT
        assert missing._layout_mode == "placeholder"
    finally:
        if not missing._closed:
            missing.close()

    # BALATRO_MASCOT_SIZE=0 隐藏立绘并退回纯气泡。
    monkeypatch.setenv("BALATRO_MASCOT_PATH", str(WHALE_ASSET))
    monkeypatch.setenv("BALATRO_MASCOT_SIZE", "0")
    hidden = thought_overlay.ThoughtOverlay(
        qt_app, tmp_path / "hidden.jsonl", state_path=tmp_path / "hidden.json"
    )
    try:
        hidden.show()
        qt_app.processEvents()
        assert not hidden._has_mascot()
        assert hidden._height == hidden._bubble_height
        assert hidden._height <= hidden.COLLAPSED_MAX_HEIGHT
    finally:
        if not hidden._closed:
            hidden.close()


def test_whale_controls_fit_sync_toggle_and_context_menu(
    tmp_path: Path, qt_app: Any
) -> None:
    path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        "shop_action", "先看看商店里有什么能补强", ante=3, round_num=6, path=path
    )
    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(enabled=False, fish_api_key="")
    )
    overlay = thought_overlay.ThoughtOverlay(
        qt_app,
        path,
        mascot=WHALE_ASSET,
        tts=tts,
        state_path=tmp_path / "state.json",
    )
    try:
        overlay.show()
        overlay.start()
        qt_app.processEvents()
        overlay._show_controls()
        qt_app.processEvents()
        assert list(overlay._control_labels) == [
            "pin",
            "alpha",
            "sync",
            "mode",
            "voice",
            "volume_down",
            "volume_up",
            "minus",
            "plus",
            "clear",
            "close",
        ]
        assert overlay._control_labels["sync"] == "同步A"
        bar = overlay._control_bar_rect
        boxes = [overlay._control_boxes[key] for key in overlay._control_labels]
        assert bar.left() >= overlay.OUTER_MARGIN
        assert bar.right() <= overlay._width - overlay.OUTER_MARGIN
        assert all(
            box.left() >= bar.left() and box.right() <= bar.right()
            for box in boxes
        )
        assert all(
            left.right() < right.left() for left, right in zip(boxes, boxes[1:])
        )
        assert boxes[-1].right() <= overlay._width - overlay.OUTER_MARGIN

        assert tts.settings.interrupt is False
        overlay._invoke_control("sync")
        assert tts.settings.interrupt is True
        assert overlay._interrupt_enabled() is True
        assert overlay._control_labels["sync"] == "同步B"
        assert overlay._control_foreground("sync") == thought_overlay.CONTROL_ACTIVE
        overlay._invoke_control("sync")
        assert tts.settings.interrupt is False
        assert overlay._control_labels["sync"] == "同步A"
        assert overlay._control_foreground("sync") == thought_overlay.CONTROL_FG

        menu = overlay._build_context_menu()
        actions = [action for action in menu.actions() if not action.isSeparator()]
        texts = [action.text() for action in actions]
        assert "开启语音" in texts
        assert "隐藏气泡" in texts
        assert "展开历史" in texts
        assert any("同步模式" in text and "B" in text for text in texts)
        assert texts[-1] == "关闭悬浮窗"
        sync_action = next(action for action in actions if "同步模式" in action.text())
        sync_action.trigger()
        qt_app.processEvents()
        assert tts.settings.interrupt is True
        assert overlay._control_labels["sync"] == "同步B"
        sync_action.trigger()
        qt_app.processEvents()
        assert tts.settings.interrupt is False

        hide_action = next(action for action in actions if action.text() == "隐藏气泡")
        hide_action.trigger()
        qt_app.processEvents()
        assert overlay._bubble_hidden is True
        assert overlay._layout_mode == "hidden"
        assert overlay._height == overlay._mascot_area_height()
        menu2 = overlay._build_context_menu()
        actions2 = [action for action in menu2.actions() if not action.isSeparator()]
        show_action = next(action for action in actions2 if action.text() == "显示气泡")
        show_action.trigger()
        qt_app.processEvents()
        assert overlay._bubble_hidden is False

        menu3 = overlay._build_context_menu()
        expand_action = next(
            action
            for action in menu3.actions()
            if not action.isSeparator() and action.text() == "展开历史"
        )
        expand_action.trigger()
        qt_app.processEvents()
        assert overlay._expanded is True
        assert overlay._layout_mode == "history"
    finally:
        if not overlay._closed:
            overlay.close()


def test_whale_right_click_opens_context_menu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt_app: Any
) -> None:
    overlay = thought_overlay.ThoughtOverlay(
        qt_app,
        tmp_path / "live_thoughts.jsonl",
        mascot=WHALE_ASSET,
        state_path=tmp_path / "state.json",
    )
    try:
        overlay.show()
        qt_app.processEvents()
        captured: list[Any] = []
        monkeypatch.setattr(
            overlay, "_show_context_menu", lambda pos=None: captured.append(pos)
        )
        event = _RightClickEvent(overlay._x + 50, overlay._y + 60)
        overlay.mousePressEvent(event)
        assert event.accepted is True
        assert len(captured) == 1
        assert isinstance(captured[0], QPoint)
        assert (captured[0].x(), captured[0].y()) == (
            overlay._x + 50,
            overlay._y + 60,
        )
    finally:
        if not overlay._closed:
            overlay.close()


def test_whale_click_double_click_hide_and_drag_threshold(
    tmp_path: Path, qt_app: Any
) -> None:
    path = tmp_path / "live_thoughts.jsonl"
    state_path = tmp_path / "state.json"
    overlay = thought_overlay.ThoughtOverlay(
        qt_app, path, mascot=WHALE_ASSET, state_path=state_path
    )
    try:
        overlay.show()
        overlay.start()
        qt_app.processEvents()
        anchor = overlay._anchor_bottom
        mascot = overlay._mascot_rect()
        assert mascot is not None
        cx, cy = mascot.center().x(), mascot.center().y()
        gx, gy = overlay._x + cx, overlay._y + cy

        overlay._on_press(_whale_mouse(cx, cy, gx, gy))
        assert overlay._drag_mode == "move"
        assert overlay._press_mascot is True
        assert overlay._bounce_started_at is not None
        assert overlay._mascot_anim_timer.isActive()
        overlay._on_release(SimpleNamespace())
        # 单击不立即切换，先给双击留出判定窗口。
        assert overlay._pending_mascot_click is True
        assert overlay._mascot_click_timer.isActive()
        assert overlay._bubble_hidden is False
        overlay._finish_mascot_click()
        qt_app.processEvents()
        assert overlay._bubble_hidden is True
        assert overlay._layout_mode == "hidden"
        assert overlay._height == overlay._mascot_area_height()
        assert overlay._y + overlay._height == anchor
        assert overlay._controls_visible is False
        hidden_mascot = overlay._mascot_rect()
        assert hidden_mascot is not None
        assert overlay._is_in_bubble(
            hidden_mascot.center().x(), hidden_mascot.center().y()
        ) is False

        cx, cy = hidden_mascot.center().x(), hidden_mascot.center().y()
        overlay._on_press(
            _whale_mouse(cx, cy, overlay._x + cx, overlay._y + cy)
        )
        overlay._on_release(SimpleNamespace())
        overlay._finish_mascot_click()
        qt_app.processEvents()
        assert overlay._bubble_hidden is False
        assert overlay._layout_mode == "placeholder"
        assert overlay._height == (
            overlay._bubble_height + overlay._mascot_area_height()
        )
        assert overlay._y + overlay._height == anchor

        assert thought_log.append_thought(
            "play_cards", "双击小鲸鱼展开历史", ante=2, round_num=4, path=path
        )
        overlay._poll_log()
        qt_app.processEvents()
        assert overlay._layout_mode == "bubble"
        mascot = overlay._mascot_rect()
        assert mascot is not None
        cx, cy = mascot.center().x(), mascot.center().y()
        ev = _whale_mouse(cx, cy, overlay._x + cx, overlay._y + cy)
        overlay._on_double_click(ev)
        qt_app.processEvents()
        assert overlay._expanded is True
        assert overlay._layout_mode == "history"
        assert overlay._y + overlay._height == anchor
        mascot = overlay._mascot_rect()
        assert mascot is not None
        cx, cy = mascot.center().x(), mascot.center().y()
        ev = _whale_mouse(cx, cy, overlay._x + cx, overlay._y + cy)
        overlay._on_double_click(ev)
        qt_app.processEvents()
        assert overlay._expanded is False
        assert overlay._layout_mode == "bubble"
        assert overlay._y + overlay._height == anchor

        # 4px 拖动视为点击；达到阈值才真正移动。
        mascot = overlay._mascot_rect()
        assert mascot is not None
        cx, cy = mascot.center().x(), mascot.center().y()
        gx, gy = overlay._x + cx, overlay._y + cy
        start_x = overlay._x
        overlay._on_press(_whale_mouse(cx, cy, gx, gy))
        overlay._on_drag(_whale_mouse(cx, cy, gx + 4, gy))
        assert overlay._drag_moved is False
        overlay._on_release(SimpleNamespace())
        assert overlay._pending_mascot_click is True
        assert overlay._bubble_hidden is False
        overlay._cancel_pending_mascot_click()
        assert overlay._pending_mascot_click is False

        overlay._x = start_x
        overlay._anchor_bottom = anchor
        overlay._apply_geometry()
        overlay._on_press(_whale_mouse(cx, cy, gx, gy))
        overlay._on_drag(_whale_mouse(cx, cy, gx + 32, gy))
        assert overlay._drag_moved is True
        overlay._on_release(SimpleNamespace())
        assert overlay._pending_mascot_click is False
        assert overlay._bubble_hidden is False
        assert overlay._x != start_x
        assert state_path.exists()
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        assert saved["x"] == overlay._x
        assert saved["anchor_bottom"] == overlay._anchor_bottom

        # 隐藏气泡时双击小鲸鱼：恢复气泡并直接展开历史。
        overlay.toggle_bubble_visibility()
        assert overlay._bubble_hidden is True
        hidden_mascot = overlay._mascot_rect()
        assert hidden_mascot is not None
        cx, cy = hidden_mascot.center().x(), hidden_mascot.center().y()
        overlay._on_double_click(
            _whale_mouse(cx, cy, overlay._x + cx, overlay._y + cy)
        )
        qt_app.processEvents()
        assert overlay._bubble_hidden is False
        assert overlay._expanded is True
        assert overlay._layout_mode == "history"
    finally:
        if not overlay._closed:
            overlay.close()


def test_whale_snap_position_memory_and_negative_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt_app: Any
) -> None:
    state_path = tmp_path / "whale_state.json"
    overlay = thought_overlay.ThoughtOverlay(
        qt_app,
        tmp_path / "live_thoughts.jsonl",
        mascot=WHALE_ASSET,
        state_path=state_path,
    )
    try:
        overlay.show()
        qt_app.processEvents()
        available = overlay._available_geometry_for_window()
        right = available.x() + available.width()
        bottom = available.y() + available.height()
        overlay._x = right - overlay._width - 12
        overlay._anchor_bottom = bottom - 12
        overlay._apply_geometry()
        assert overlay._snap_to_screen_edges() is True
        assert overlay._x == right - overlay._width
        assert overlay._anchor_bottom == bottom
        assert overlay._y + overlay._height == bottom
        overlay._save_position_state()
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        assert saved == {"x": overlay._x, "anchor_bottom": bottom}
    finally:
        if not overlay._closed:
            overlay.close()

    restored = thought_overlay.ThoughtOverlay(
        qt_app,
        tmp_path / "live_thoughts.jsonl",
        mascot=WHALE_ASSET,
        state_path=state_path,
    )
    try:
        restored.show()
        qt_app.processEvents()
        assert restored._x == saved["x"]
        assert restored._anchor_bottom == saved["anchor_bottom"]
        assert restored._y + restored._height == saved["anchor_bottom"]

        monkeypatch.setattr(
            thought_overlay, "virtual_desktop_rect", lambda: QRect(-1920, 0, 3840, 1080)
        )
        monkeypatch.setattr(
            restored,
            "_available_geometry_for_window",
            lambda: QRect(-1920, 0, 1920, 1080),
        )
        restored._x = -1920 + 14
        restored._anchor_bottom = 1080 - 12
        restored._apply_geometry()
        assert restored._snap_to_screen_edges() is True
        assert restored._x == -1920
        assert restored._anchor_bottom == 1080
        assert restored._y + restored._height == 1080
        assert restored._mirrored is True
        left_rect = restored._mascot_rect()
        assert left_rect is not None
        assert left_rect.left() == pytest.approx(restored.OUTER_MARGIN)

        restored._x = 1920 + 200
        restored._anchor_bottom = 1080
        restored._apply_geometry()
        assert restored._mirrored is False
        right_rect = restored._mascot_rect()
        assert right_rect is not None
        assert right_rect.right() == pytest.approx(
            restored._width - restored.OUTER_MARGIN
        )
    finally:
        if not restored._closed:
            restored.close()


def test_whale_jump_on_playback_start_and_idle_bob_tilt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt_app: Any
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(
        thought_overlay, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    monkeypatch.setenv("BALATRO_IDLE_ANIMATION", "1")
    monkeypatch.setenv("BALATRO_IDLE_QUIP_SECONDS", "8.0")
    path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        "play_cards", "开心小跳后进入待机呼吸", ante=2, round_num=4, path=path
    )
    overlay = thought_overlay.ThoughtOverlay(
        qt_app,
        path,
        mascot=WHALE_ASSET,
        state_path=tmp_path / "state.json",
    )
    try:
        overlay.show()
        overlay.start()
        qt_app.processEvents()
        token = overlay._token_for_record(overlay._records[-1])
        assert token is not None
        overlay._tts_inflight.add(token)
        overlay._voice_enabled = lambda: True  # type: ignore[method-assign]
        overlay._on_tts_playback_started(
            token, overlay._records[-1]["thought"], 1800
        )
        assert overlay._jump_started_at == pytest.approx(1000.0)
        assert overlay._mascot_anim_timer.isActive()
        clock[0] = 1000.17
        assert overlay._mascot_jump_offset() == pytest.approx(
            -overlay.MASCOT_JUMP_PX, abs=0.3
        )
        clock[0] = 1000.34
        assert overlay._mascot_jump_offset() == pytest.approx(0.0, abs=1e-6)
        overlay._mascot_anim_tick()
        assert overlay._jump_started_at is None
        assert overlay._mascot_anim_timer.isActive() is False
        overlay._tts_inflight.clear()
        overlay._tts_busy = False

        # 进入待机阶段一（≥3s）：2px 正弦呼吸、尚无歪头。
        overlay._reset_idle_state()
        clock[0] = 2000.0
        overlay._update_idle_state()
        clock[0] = 2003.0
        overlay._update_idle_state(advance=True)
        assert overlay._idle_stage == 1
        assert overlay._idle_mascot_tilt() == pytest.approx(0.0)
        assert overlay._idle_mascot_offset() == pytest.approx(
            overlay.IDLE_MASCOT_BOB_PX
            * __import__("math").sin(2.0 * __import__("math").pi * 3.0 / 2.8)
        )
        assert overlay._mascot_draw_offset_y() == pytest.approx(
            overlay._idle_mascot_offset()
        )

        # 阶段二（≥8s）：呼吸周期变轻快，并出现 ±2° 内歪头摆动。
        clock[0] = 2008.4
        overlay._update_idle_state(advance=True)
        assert overlay._idle_stage == 2
        expected_tilt = overlay.MASCOT_TILT_DEGREES * __import__("math").sin(
            2.0 * __import__("math").pi * 8.4 / 2.1
        )
        assert overlay._idle_mascot_tilt() == pytest.approx(expected_tilt)
        assert abs(overlay._idle_mascot_tilt()) <= overlay.MASCOT_TILT_DEGREES
    finally:
        if not overlay._closed:
            overlay.close()


def test_whale_wheel_resizes_keeps_bottom_anchor_and_clamps(
    tmp_path: Path, qt_app: Any
) -> None:
    overlay = thought_overlay.ThoughtOverlay(
        qt_app,
        tmp_path / "live_thoughts.jsonl",
        mascot=WHALE_ASSET,
        state_path=tmp_path / "state.json",
    )

    def wheel(delta: int) -> None:
        assert overlay._mascot_pixmap is not None
        rect = overlay._mascot_rect()
        assert rect is not None
        event = SimpleNamespace(
            x=rect.center().x(), y=rect.center().y(), delta=delta
        )
        assert overlay._on_mousewheel(event) == "break"
        qt_app.processEvents()

    try:
        overlay.show()
        qt_app.processEvents()
        assert overlay._mascot_pixmap is not None
        assert overlay._mascot_pixmap.height() == 112
        anchor = overlay._anchor_bottom
        initial_x = overlay._x

        wheel(120)
        assert overlay._mascot_target_size == 120
        assert overlay._mascot_pixmap is not None
        assert overlay._mascot_pixmap.height() == 120
        assert overlay._anchor_bottom == anchor
        assert overlay._y + overlay._height == anchor
        assert overlay._x == initial_x

        wheel(-120)
        wheel(-120)
        assert overlay._mascot_target_size == 104
        assert overlay._mascot_pixmap is not None
        assert overlay._mascot_pixmap.height() == 104
        assert overlay._y + overlay._height == anchor

        for _ in range(20):
            wheel(-120)
        assert overlay._mascot_target_size == overlay.MIN_MASCOT_SIZE == 64
        assert overlay._mascot_pixmap is not None
        assert overlay._mascot_pixmap.height() == 64
        assert overlay._y + overlay._height == anchor

        for _ in range(30):
            wheel(120)
        assert overlay._mascot_target_size == overlay.MAX_MASCOT_SIZE == 220
        assert overlay._mascot_pixmap is not None
        assert overlay._mascot_pixmap.height() == 220
        assert overlay._y + overlay._height == anchor
    finally:
        if not overlay._closed:
            overlay.close()
