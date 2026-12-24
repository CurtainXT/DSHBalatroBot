from __future__ import annotations

import os
from typing import Any, Iterator

import pytest


@pytest.fixture(scope="session")
def qt_app() -> Iterator[Any]:
    """整个测试进程共享一个离屏 QApplication，悬浮窗测试各自创建并关闭窗口。"""

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    font_dir = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    if os.path.isdir(font_dir):
        os.environ.setdefault("QT_QPA_FONTDIR", font_dir)
    try:
        from PySide6.QtWidgets import QApplication
    except Exception as exc:  # pragma: no cover - 无 Qt 安装环境
        pytest.skip(f"PySide6 不可用: {exc}")
        return
    app = QApplication.instance()
    owned = app is None
    if app is None:
        app = QApplication(["pytest"])
    app.setQuitOnLastWindowClosed(False)
    try:
        yield app
    finally:
        if owned:  # pragma: no cover - 进程退出路径
            for widget in app.topLevelWidgets():
                widget.close()
            app.processEvents()
            app.quit()
